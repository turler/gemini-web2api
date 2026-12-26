"""HTTP server: OpenAI-compatible API endpoints."""
import json
import threading
import time
import uuid
import re
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import unquote

from .accounts import AccountPool, NoAccountAvailable
from .config import CONFIG, resolve_dynamic_default_model, validate_multi_account_config
from .cookiesrc import AuthError, CdpCookieSource, FileCookieSource
from .models import MODELS, resolve_model
from .gemini import (
    UpstreamAuthError,
    UpstreamRateLimited,
    generate,
    generate_stream,
    log,
    visible_len,
)
from .session import AccountSession, EmailMismatch
from .tools import messages_to_prompt, google_contents_to_prompt
from .tool_bridge import (
    InvalidToolCall,
    build_prompt,
    forced_tool_name,
    google_tools,
    normalize_tools,
    render_google_history,
    render_history,
    run_bridge,
    tool_choice_mode,
)
from .multimodal import detect_image_mime, fetch_image_bytes, upload_image
from . import __version__

from .catalog import (
    AccountCatalogs,
    CatalogModel,
    ModelSelectionError,
    Route,
    parse_thinking,
    resolve as resolve_catalog_model,
)

_STREAM_DONE = object()


class _PooledResponseSent(Exception):
    """Internal sentinel raised when an upstream HTTP error response was already sent."""


class MultiAccountRuntime:
    """Holds the account pool, per-account sessions, and background refresh loop."""

    def __init__(
        self,
        pool: AccountPool,
        sessions: dict[str, AccountSession],
        *,
        max_failover: int = 1,
        refresh_sec: float = 300.0,
        cookie_source_label: str = "cdp",
        catalogs: AccountCatalogs | None = None,
        model_catalog: str | None = None,
        default_model: str | None = None,
    ) -> None:
        self.pool = pool
        self.sessions = dict(sessions)
        self.max_failover = max(0, int(max_failover))
        self.refresh_sec = float(refresh_sec)
        self.cookie_source_label = cookie_source_label
        self.catalogs = catalogs
        self.model_catalog = model_catalog or ("dynamic" if catalogs is not None else "static")
        self.is_dynamic = self.model_catalog == "dynamic" and self.catalogs is not None
        self.default_model = default_model or (
            "gemini-auto" if self.is_dynamic else CONFIG["default_model"]
        )
        self._stop_event = threading.Event()
        self._refresh_thread: threading.Thread | None = None

    @classmethod
    def from_config(cls, cfg: dict, *, accounts=None, http_post=None) -> "MultiAccountRuntime":
        if accounts is None:
            accounts = validate_multi_account_config(cfg)
        if not accounts:
            raise ValueError("accounts must be configured for multi-account mode")

        refresh_sec = float(cfg.get("cookie_refresh_sec", 300))
        source_kind = cfg.get("cookie_source", "file")
        if source_kind == "cdp":
            cdp_url = cfg.get("cdp_url") or "http://127.0.0.1:19222"
            cookie_source = CdpCookieSource(cdp_url, refresh_sec=refresh_sec)
            label = f"cdp ({cdp_url})"
        else:
            cookie_file = cfg.get("cookie_file") or ""
            cookie_source = FileCookieSource(cookie_file)
            label = f"file ({cookie_file or 'unset'})"

        pool = AccountPool(
            accounts,
            max_concurrency=int(cfg.get("account_max_concurrency", 2)),
            cooldown_sec=float(cfg.get("account_cooldown_sec", 60)),
            acquire_timeout_sec=float(cfg.get("acquire_timeout_sec", 120)),
        )
        sessions = {
            acct.email: AccountSession(acct, cookie_source, max_age_sec=refresh_sec)
            for acct in accounts
        }
        model_catalog = cfg.get("model_catalog", "dynamic")
        if model_catalog == "dynamic":
            catalogs = AccountCatalogs(
                http_post=http_post,
                ttl_sec=float(cfg.get("model_catalog_ttl_sec", 900)),
            )
            default_model = resolve_dynamic_default_model(cfg)
        else:
            catalogs = None
            default_model = cfg.get("default_model", CONFIG["default_model"])
        return cls(
            pool,
            sessions,
            max_failover=int(cfg.get("max_failover", 1)),
            refresh_sec=refresh_sec,
            cookie_source_label=label,
            catalogs=catalogs,
            model_catalog=model_catalog,
            default_model=default_model,
        )

    def _refresh_loop(self) -> None:
        interval = max(0.1, self.refresh_sec)
        if self.is_dynamic and not self._stop_event.is_set():
            self.refresh_once()
        while not self._stop_event.wait(interval):
            self.refresh_once()

    def start_refresh_thread(self) -> None:
        if self._refresh_thread is not None and self._refresh_thread.is_alive():
            return
        self._stop_event.clear()
        self._refresh_thread = threading.Thread(
            target=self._refresh_loop,
            name="gemini-account-refresh",
            daemon=True,
        )
        self._refresh_thread.start()

    def refresh_once(self) -> None:
        status_by_email = {row["email"]: row["status"] for row in self.pool.snapshot()}
        for email, sess in self.sessions.items():
            current_status = status_by_email.get(email)
            try:
                sinfo = sess.info(force=True)
            except EmailMismatch as e:
                self.pool.mark_invalid(email, str(e))
                log(f"Account refresh mismatch for {email}: {e}")
            except Exception as e:
                log(f"Account refresh warning for {email}: {type(e).__name__}")
            else:
                session_rejected = False
                if self.is_dynamic:
                    try:
                        self.catalogs.refresh(email, sinfo)
                    except Exception as e:
                        safe_err = f"{type(e).__name__}: {e}"
                        log(f"Catalog refresh failed for {email}: {safe_err}")
                        if getattr(e, "session_rejected", False):
                            session_rejected = True
                            self.pool.mark_invalid(email, safe_err)
                if not session_rejected and current_status == "invalid":
                    self.pool.mark_ok(email)

        if self.is_dynamic:
            union = self.catalogs.union()
            if union:
                try:
                    resolve_catalog_model(self.default_model, union)
                except ModelSelectionError as e:
                    log(
                        f"Configured default_model {self.default_model!r} is not in discovered catalog: {e}"
                    )

    def stop(self) -> None:
        self._stop_event.set()
        if self._refresh_thread is not None and self._refresh_thread.is_alive():
            self._refresh_thread.join(timeout=5)


def _strip_legacy_think_suffix(raw_model: str) -> str:
    if "@think=" in raw_model:
        base, _suffix = raw_model.rsplit("@think=", 1)
        log(f"Ignoring legacy @think suffix on model {raw_model!r} in dynamic catalog mode")
        return base
    return raw_model


def _parse_google_thinking_budget(req: dict) -> int:
    gen_cfg = req.get("generationConfig")
    if not isinstance(gen_cfg, dict):
        return parse_thinking(None)
    think_cfg = gen_cfg.get("thinkingConfig")
    if not isinstance(think_cfg, dict):
        return parse_thinking(None)
    budget = think_cfg.get("thinkingBudget")
    if budget is None:
        return parse_thinking(None)
    if isinstance(budget, bool) or not isinstance(budget, int):
        raise ValueError(f"invalid thinkingBudget: {budget!r} (expected integer)")
    if budget <= 0:
        return parse_thinking("low")
    if budget <= 8192:
        return parse_thinking("medium")
    return parse_thinking("high")


def _extract_responses_effort(req: dict):
    if "reasoning_effort" in req and req["reasoning_effort"] is not None:
        return req["reasoning_effort"]
    reasoning = req.get("reasoning")
    if isinstance(reasoning, dict):
        return reasoning.get("effort")
    return None


def _format_account_state(rt: MultiAccountRuntime, email: str) -> str:
    for row in rt.pool.snapshot():
        if row["email"] == email:
            parts = [f"{email}: status={row['status']}"]
            if row["status"] == "cooldown":
                parts.append(f"cooldown_remaining={row['cooldown_remaining_sec']}s")
            if row.get("last_error"):
                parts.append(f"last_error={row['last_error']}")
            return " ".join(parts)
    return f"{email}: unavailable"


def _usage(prompt: str, text: str) -> dict:
    p = visible_len(prompt) // 4
    c = visible_len(text) // 4
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _upload_images(images: list, *, session=None) -> list:
    """Upload images and return list of file references. Returns None if no images."""
    if not images:
        return None
    file_refs = []
    for item in images:
        if not (isinstance(item, tuple) and len(item) == 2):
            continue
        data, mime = item
        if isinstance(data, str):
            data = fetch_image_bytes(data)
            mime = mime or "image/png"
        if not data:
            raise RuntimeError("image fetch failed")
        mime = detect_image_mime(data, mime or "image/png")
        try:
            if session is not None:
                ref = upload_image(data, "image.png", mime or "image/png", session=session)
            else:
                ref = upload_image(data, "image.png", mime or "image/png")
            file_refs.append(ref)
        except (UpstreamAuthError, UpstreamRateLimited):
            raise
        except Exception as e:
            raise RuntimeError(f"image upload failed: {e}") from e
    return file_refs if file_refs else None


class GeminiHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        client_ip = self.client_address[0] if self.client_address else "-"
        log(f"{client_ip} {fmt % args}")

    def send_json(self, data, status=200, extra_headers: dict | None = None):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _start_sse(self, extra_headers: dict | None = None):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _extract_pin(self, req: dict) -> str | None:
        body_pin = req.pop("account", None)
        if isinstance(body_pin, str) and body_pin.strip():
            return body_pin.strip()
        hdr_pin = self.headers.get("X-Gemini-Account")
        if isinstance(hdr_pin, str) and hdr_pin.strip():
            return hdr_pin.strip()
        return None

    def _send_pinned_unavailable(self, rt: MultiAccountRuntime, email: str) -> None:
        state = _format_account_state(rt, email)
        self.send_json(
            {"error": {"code": "no_account_available", "message": f"pinned account unavailable: {state}"}},
            503,
            extra_headers={"X-Gemini-Account": email},
        )

    def _prepare_dynamic_request(
        self,
        rt: MultiAccountRuntime,
        raw_model,
        *,
        effort=None,
        thinking_budget_req: dict | None = None,
    ) -> tuple[str, int] | None:
        if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
            raw_model = rt.default_model
        if not isinstance(raw_model, str):
            self.send_json(
                {"error": {"code": "invalid_request", "message": "model must be a string"}},
                400,
            )
            return None
        requested_name = _strip_legacy_think_suffix(raw_model)
        try:
            if thinking_budget_req is not None:
                thinking = _parse_google_thinking_budget(thinking_budget_req)
            else:
                thinking = parse_thinking(effort)
        except ValueError as e:
            self.send_json(
                {"error": {"code": "invalid_request", "message": str(e)}},
                400,
            )
            return None
        try:
            resolve_catalog_model(requested_name, rt.catalogs.union())
        except ModelSelectionError as e:
            if e.unavailable:
                self.send_json(
                    {"error": {"code": "models_unavailable", "message": str(e)}},
                    503,
                )
            else:
                self.send_json(
                    {"error": {"code": "invalid_request", "message": str(e)}},
                    400,
                )
            return None
        return requested_name, thinking

    def _execute_pooled(
        self,
        pin: str | None,
        action,
        *,
        requested_model: str | None = None,
        thinking: int | None = None,
        pinned_route: Route | None = None,
    ):
        rt: MultiAccountRuntime = self.server.runtime
        dynamic = rt.is_dynamic and (requested_model is not None or pinned_route is not None)
        excluded: set[str] = set()
        max_upstream_attempts = 1 if pin else 1 + rt.max_failover
        upstream_attempts = 0
        model_skips = 0
        max_model_skips = len(rt.sessions)
        last_err: Exception | None = None
        last_email: str | None = None

        while upstream_attempts < max_upstream_attempts:
            try:
                lease_cm = rt.pool.lease(pin=pin, exclude=frozenset(excluded))
            except ValueError as e:
                self.send_json({"error": {"code": "invalid_request", "message": str(e)}}, 400)
                return None
            except NoAccountAvailable as e:
                extra = {"X-Gemini-Account": last_email} if last_email else None
                self.send_json(
                    {"error": {"code": "no_account_available", "message": str(e)}},
                    503,
                    extra_headers=extra,
                )
                return None

            with lease_cm as lease:
                email = lease.account.email
                route = None
                canonical_name = None
                if dynamic:
                    if pinned_route is not None:
                        route = pinned_route
                        canonical_name = pinned_route.model.name
                    else:
                        try:
                            acct_model = resolve_catalog_model(
                                requested_model, rt.catalogs.models(email)
                            )
                        except ModelSelectionError:
                            if pin:
                                self.send_json(
                                    {
                                        "error": {
                                            "code": "invalid_request",
                                            "message": f"model {requested_model!r} not available on pinned account {email}",
                                        }
                                    },
                                    400,
                                    extra_headers={"X-Gemini-Account": email},
                                )
                                return None
                            excluded.add(email)
                            model_skips += 1
                            if model_skips > max_model_skips:
                                self.send_json(
                                    {
                                        "error": {
                                            "code": "no_account_available",
                                            "message": f"no account currently supports model {requested_model!r}",
                                        }
                                    },
                                    503,
                                )
                                return None
                            continue
                        route = Route(model=acct_model, thinking=thinking if thinking is not None else 1)
                        canonical_name = acct_model.name

                upstream_attempts += 1
                last_email = email
                sess = rt.sessions[email]
                try:
                    sinfo = sess.info()
                    result = (
                        action(sinfo, sess.merge_set_cookies, route)
                        if dynamic
                        else action(sinfo, sess.merge_set_cookies)
                    )
                    return (result, email, canonical_name) if dynamic else (result, email)
                except EmailMismatch as e:
                    lease.fail("auth", str(e))
                    excluded.add(email)
                    last_err = e
                    if pin:
                        self._send_pinned_unavailable(rt, email)
                        return None
                    continue
                except (AuthError, UpstreamAuthError) as e:
                    try:
                        sinfo = sess.info(force=True)
                        result = (
                            action(sinfo, sess.merge_set_cookies, route)
                            if dynamic
                            else action(sinfo, sess.merge_set_cookies)
                        )
                        return (result, email, canonical_name) if dynamic else (result, email)
                    except (EmailMismatch, AuthError, UpstreamAuthError) as e2:
                        lease.fail("auth", str(e2))
                        excluded.add(email)
                        last_err = e2
                        if pin:
                            self._send_pinned_unavailable(rt, email)
                            return None
                        continue
                    except UpstreamRateLimited as e2:
                        lease.fail("rate", str(e2))
                        excluded.add(email)
                        last_err = e2
                        if pin:
                            self._send_pinned_unavailable(rt, email)
                            return None
                        continue
                    except Exception as e2:
                        lease.fail("upstream", str(e2))
                        self.send_json(
                            {"error": {"message": f"upstream error: {e2}"}},
                            502,
                            extra_headers={"X-Gemini-Account": email},
                        )
                        return None
                except UpstreamRateLimited as e:
                    lease.fail("rate", str(e))
                    excluded.add(email)
                    last_err = e
                    if pin:
                        self._send_pinned_unavailable(rt, email)
                        return None
                    continue
                except Exception as e:
                    lease.fail("upstream", str(e))
                    self.send_json(
                        {"error": {"message": f"upstream error: {e}"}},
                        502,
                        extra_headers={"X-Gemini-Account": email},
                    )
                    return None

        extra = {"X-Gemini-Account": last_email} if last_email else None
        self.send_json(
            {"error": {"message": f"upstream error: {last_err}"}},
            502,
            extra_headers=extra,
        )
        return None

    def _stream_pooled(
        self,
        pin: str | None,
        make_stream,
        emit_stream,
        *,
        requested_model: str | None = None,
        thinking: int | None = None,
    ):
        rt: MultiAccountRuntime = self.server.runtime
        dynamic = rt.is_dynamic and requested_model is not None
        excluded: set[str] = set()
        max_upstream_attempts = 1 if pin else 1 + rt.max_failover
        upstream_attempts = 0
        model_skips = 0
        max_model_skips = len(rt.sessions)
        last_err: Exception | None = None
        last_email: str | None = None

        while upstream_attempts < max_upstream_attempts:
            try:
                lease_cm = rt.pool.lease(pin=pin, exclude=frozenset(excluded))
            except ValueError as e:
                self.send_json({"error": {"code": "invalid_request", "message": str(e)}}, 400)
                return
            except NoAccountAvailable as e:
                extra = {"X-Gemini-Account": last_email} if last_email else None
                self.send_json(
                    {"error": {"code": "no_account_available", "message": str(e)}},
                    503,
                    extra_headers=extra,
                )
                return

            with lease_cm as lease:
                email = lease.account.email
                route = None
                canonical_name = None
                if dynamic:
                    try:
                        acct_model = resolve_catalog_model(
                            requested_model, rt.catalogs.models(email)
                        )
                    except ModelSelectionError:
                        if pin:
                            self.send_json(
                                {
                                    "error": {
                                        "code": "invalid_request",
                                        "message": f"model {requested_model!r} not available on pinned account {email}",
                                    }
                                },
                                400,
                                extra_headers={"X-Gemini-Account": email},
                            )
                            return
                        excluded.add(email)
                        model_skips += 1
                        if model_skips > max_model_skips:
                            self.send_json(
                                {
                                    "error": {
                                        "code": "no_account_available",
                                        "message": f"no account currently supports model {requested_model!r}",
                                    }
                                },
                                503,
                            )
                            return
                        continue
                    route = Route(model=acct_model, thinking=thinking if thinking is not None else 1)
                    canonical_name = acct_model.name

                upstream_attempts += 1
                last_email = email
                sess = rt.sessions[email]

                def _prime(force: bool = False):
                    sinfo = sess.info(force=force)
                    gen = (
                        make_stream(sinfo, sess.merge_set_cookies, route)
                        if dynamic
                        else make_stream(sinfo, sess.merge_set_cookies)
                    )
                    first_delta = next(gen, _STREAM_DONE)
                    return first_delta, gen

                try:
                    first_delta, gen = _prime(force=False)
                except EmailMismatch as e:
                    lease.fail("auth", str(e))
                    excluded.add(email)
                    last_err = e
                    if pin:
                        self._send_pinned_unavailable(rt, email)
                        return
                    continue
                except (AuthError, UpstreamAuthError) as e:
                    try:
                        first_delta, gen = _prime(force=True)
                    except (EmailMismatch, AuthError, UpstreamAuthError) as e2:
                        lease.fail("auth", str(e2))
                        excluded.add(email)
                        last_err = e2
                        if pin:
                            self._send_pinned_unavailable(rt, email)
                            return
                        continue
                    except UpstreamRateLimited as e2:
                        lease.fail("rate", str(e2))
                        excluded.add(email)
                        last_err = e2
                        if pin:
                            self._send_pinned_unavailable(rt, email)
                            return
                        continue
                    except Exception as e2:
                        lease.fail("upstream", str(e2))
                        self.send_json(
                            {"error": {"message": f"upstream error: {e2}"}},
                            502,
                            extra_headers={"X-Gemini-Account": email},
                        )
                        return
                except UpstreamRateLimited as e:
                    lease.fail("rate", str(e))
                    excluded.add(email)
                    last_err = e
                    if pin:
                        self._send_pinned_unavailable(rt, email)
                        return
                    continue
                except Exception as e:
                    lease.fail("upstream", str(e))
                    self.send_json(
                        {"error": {"message": f"upstream error: {e}"}},
                        502,
                        extra_headers={"X-Gemini-Account": email},
                    )
                    return

                try:
                    self._start_sse(extra_headers={"X-Gemini-Account": email})
                    if dynamic:
                        emit_stream(first_delta, gen, canonical_name)
                    else:
                        emit_stream(first_delta, gen)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except UpstreamRateLimited as e:
                    lease.fail("rate", str(e))
                    log(f"Stream error: {e}")
                except (EmailMismatch, AuthError, UpstreamAuthError) as e:
                    lease.fail("auth", str(e))
                    log(f"Stream error: {e}")
                except Exception as e:
                    lease.fail("upstream", str(e))
                    log(f"Stream error: {e}")
                return

        extra = {"X-Gemini-Account": last_email} if last_email else None
        self.send_json(
            {"error": {"message": f"upstream error: {last_err}"}},
            502,
            extra_headers=extra,
        )

    def _run_tool_bridge(
        self,
        *,
        rt,
        pin,
        is_dynamic,
        requested_model,
        thinking,
        model_name,
        model_id,
        think_mode,
        extra_fields,
        prompt,
        images,
        tools,
        mode,
        forced,
        google_error: bool = False,
    ):
        chosen_account: str | None = None
        chosen_route: Route | None = None
        resolved_model = model_name
        cached_file_refs: dict[str | None, list | None] = {}

        def _get_file_refs(key, session=None):
            if key not in cached_file_refs:
                cached_file_refs[key] = _upload_images(images, session=session)
            return cached_file_refs[key]

        def generate_once(cur_prompt: str) -> str:
            nonlocal chosen_account, chosen_route, resolved_model
            if rt is not None:
                attempt_pin = chosen_account if chosen_account is not None else pin
                if is_dynamic:
                    attempt_route: Route | None = None

                    def _run(sinfo, on_set_cookie, route):
                        nonlocal attempt_route
                        attempt_route = route
                        file_refs = _get_file_refs(sinfo.account.email, session=sinfo)
                        return generate(
                            cur_prompt,
                            route.model.number,
                            route.thinking,
                            file_refs,
                            None,
                            session=sinfo,
                            on_set_cookie=on_set_cookie,
                            route=route,
                        )

                    pooled = self._execute_pooled(
                        attempt_pin,
                        _run,
                        requested_model=requested_model,
                        thinking=thinking,
                        pinned_route=chosen_route,
                    )
                    if pooled is None:
                        raise _PooledResponseSent()
                    text, email, canonical_name = pooled
                    chosen_account = email
                    if chosen_route is None and attempt_route is not None:
                        chosen_route = attempt_route
                    resolved_model = canonical_name
                    return text

                def _run(sinfo, on_set_cookie):
                    file_refs = _get_file_refs(sinfo.account.email, session=sinfo)
                    return generate(
                        cur_prompt,
                        model_id,
                        think_mode,
                        file_refs,
                        extra_fields,
                        session=sinfo,
                        on_set_cookie=on_set_cookie,
                    )

                pooled = self._execute_pooled(attempt_pin, _run)
                if pooled is None:
                    raise _PooledResponseSent()
                text, email = pooled
                chosen_account = email
                return text

            try:
                file_refs = _get_file_refs(None, session=None)
                return generate(cur_prompt, model_id, think_mode, file_refs, extra_fields)
            except Exception as e:
                self.send_json({"error": {"message": f"upstream error: {e}"}}, 502)
                raise _PooledResponseSent()

        try:
            calls, content = run_bridge(generate_once, prompt, tools, mode, forced)
        except _PooledResponseSent:
            return None
        except InvalidToolCall as e:
            extra = {"X-Gemini-Account": chosen_account} if chosen_account else None
            if google_error:
                self.send_json(
                    {"error": {"code": 502, "message": str(e), "status": "UNAVAILABLE"}},
                    502,
                    extra_headers=extra,
                )
            else:
                self.send_json(
                    {"error": {"message": str(e), "type": "api_error"}},
                    502,
                    extra_headers=extra,
                )
            return None

        extra_headers = {"X-Gemini-Account": chosen_account} if chosen_account else None
        return calls, content, resolved_model, extra_headers

    def _parse_body(self, body: bytes) -> dict:
        try:
            return json.loads(body)
        except (json.JSONDecodeError, ValueError):
            return None

    def _read_request_body(self) -> bytes:
        transfer_encoding = self.headers.get("Transfer-Encoding", "")
        if "chunked" in transfer_encoding.lower():
            chunks = []
            while True:
                size_line = self.rfile.readline()
                if not size_line:
                    break
                size_text = size_line.split(b";", 1)[0].strip()
                try:
                    size = int(size_text, 16)
                except ValueError:
                    raise ValueError("invalid chunked request body")
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)

        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length) if length else b""

    def _authorized(self):
        keys = CONFIG.get("api_keys") or []
        if not keys:
            return True
        # Authorization: Bearer <key>
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and auth[7:] in keys:
            return True
        # header keys (OpenAI x-api-key / Google x-goog-api-key)
        for h in ("x-api-key", "x-goog-api-key"):
            if self.headers.get(h, "") in keys:
                return True
        # query param ?key= (Gemini CLI native style)
        if "?" in self.path:
            for pair in self.path.split("?", 1)[1].split("&"):
                if pair.startswith("key=") and pair[4:] in keys:
                    return True
        return False

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_GET(self):
        try:
            path_no_query = self.path.split("?", 1)[0]
            rt = getattr(self.server, "runtime", None)
            if path_no_query == "/healthz":
                if rt is None:
                    self.send_json({"ok": True}, 200)
                else:
                    n = sum(1 for row in rt.pool.snapshot() if row["status"] == "ok")
                    self.send_json({"ok": n >= 1, "accounts_ok": n}, 200 if n >= 1 else 503)
                return
            if self.path.startswith("/v1") and not self._authorized():
                self.send_json({"error": {"message": "invalid api key"}}, 401)
                return
            if path_no_query == "/v1/accounts":
                if rt is None:
                    self.send_json({"error": "not found"}, 404)
                else:
                    rows = rt.pool.snapshot()
                    if rt.is_dynamic:
                        cat_snap = rt.catalogs.snapshot()
                        enriched = []
                        for row in rows:
                            cat_info = cat_snap.get(row["email"], {})
                            item = dict(row)
                            item["models"] = cat_info.get("count", 0)
                            item["catalog_age_sec"] = cat_info.get("age")
                            item["catalog_error"] = cat_info.get("last_error")
                            enriched.append(item)
                        rows = enriched
                    self.send_json({"object": "list", "data": rows}, 200)
            elif path_no_query == "/v1/models":
                if rt is not None and rt.is_dynamic:
                    self.send_json({"object": "list", "data": [
                        {
                            "id": m.name,
                            "object": "model",
                            "created": 1700000000,
                            "owned_by": "google",
                            "display_name": m.display,
                            "description": m.category,
                        }
                        for m in rt.catalogs.union()
                    ]})
                else:
                    self.send_json({"object": "list", "data": [
                        {"id": n, "object": "model", "created": 1700000000,
                         "owned_by": "google", "description": c["desc"]}
                        for n, c in MODELS.items()
                    ]})
            elif path_no_query.startswith("/v1beta/models"):
                if rt is not None and rt.is_dynamic:
                    self.send_json({"models": [
                        {
                            "name": f"models/{m.name}",
                            "displayName": m.display,
                            "description": m.category,
                            "supportedGenerationMethods": ["generateContent", "streamGenerateContent"],
                        }
                        for m in rt.catalogs.union()
                    ]})
                else:
                    self.send_json({"models": [
                        {"name": f"models/{n}", "displayName": n, "description": c["desc"],
                         "supportedGenerationMethods": ["generateContent", "streamGenerateContent"]}
                        for n, c in MODELS.items()
                    ]})
            elif path_no_query == "/":
                if rt is not None and rt.is_dynamic:
                    self.send_json({
                        "status": "ok",
                        "version": __version__,
                        "models": [m.name for m in rt.catalogs.union()],
                    })
                else:
                    self.send_json({"status": "ok", "version": __version__, "models": list(MODELS.keys())})
            else:
                self.send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        try:
            if self.path.startswith("/v1") and not self._authorized():
                self.send_json({"error": {"message": "invalid api key"}}, 401)
                return
            body = self._read_request_body()
            if self.path == "/v1/chat/completions":
                self._handle_chat(body)
            elif self.path == "/v1/responses":
                self._handle_responses(body)
            elif ":streamGenerateContent" in self.path:
                self._handle_google_generate(body, stream=True)
            elif ":generateContent" in self.path:
                self._handle_google_generate(body, stream=False)
            else:
                self.send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log(f"POST error: {e}")
            try:
                self.send_json({"error": {"message": str(e)}}, 500)
            except:
                pass

    # ─── /v1/chat/completions ─────────────────────────────────────────────────

    def _handle_chat(self, body: bytes):
        req = self._parse_body(body)
        if req is None:
            self.send_json({"error": {"message": "invalid JSON"}}, 400)
            return
        rt = getattr(self.server, "runtime", None)
        pin = self._extract_pin(req) if rt is not None else None
        is_dynamic = rt is not None and rt.is_dynamic
        requested_model = None
        thinking = None
        model_name = None
        model_id = None
        think_mode = None
        extra_fields = None

        if is_dynamic:
            prep = self._prepare_dynamic_request(
                rt, req.get("model"), effort=req.get("reasoning_effort")
            )
            if prep is None:
                return
            requested_model, thinking = prep
        else:
            default_model = rt.default_model if rt is not None else CONFIG["default_model"]
            model_name, model_id, think_mode, err, extra_fields = resolve_model(
                req.get("model", default_model)
            )
            if err:
                self.send_json({"error": {"message": err}}, 400)
                return

        norm_tools = normalize_tools(req.get("tools"))
        mode = tool_choice_mode(req.get("tool_choice", "auto"))
        forced = forced_tool_name(req.get("tool_choice", "auto"))
        use_bridge = bool(norm_tools) and mode != "none"

        stream = req.get("stream", False)
        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        extra_headers = None

        if use_bridge:
            history, images = render_history(req.get("messages", []))
            if not history.strip():
                self.send_json({"error": {"message": "empty prompt"}}, 400)
                return
            prompt = build_prompt(norm_tools, mode, forced, history)
            res = self._run_tool_bridge(
                rt=rt,
                pin=pin,
                is_dynamic=is_dynamic,
                requested_model=requested_model,
                thinking=thinking,
                model_name=model_name,
                model_id=model_id,
                think_mode=think_mode,
                extra_fields=extra_fields,
                prompt=prompt,
                images=images,
                tools=norm_tools,
                mode=mode,
                forced=forced,
                google_error=False,
            )
            if res is None:
                return
            tool_calls, text, model_name, extra_headers = res

            msg = {"role": "assistant", "content": text or None}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            finish = "tool_calls" if tool_calls else "stop"

            if stream:
                self._start_sse(extra_headers=extra_headers)
                if tool_calls:
                    for idx, tc in enumerate(tool_calls):
                        delta = {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": tc["id"],
                                    "type": "function",
                                    "function": {
                                        "name": tc["function"]["name"],
                                        "arguments": tc["function"]["arguments"],
                                    },
                                }
                            ]
                        }
                        if idx == 0:
                            delta["role"] = "assistant"
                        chunk = {
                            "id": cid,
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": model_name,
                            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                        }
                        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                    end = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model_name,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                    self.wfile.write(f"data: {json.dumps(end, ensure_ascii=False)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                else:
                    chunk = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model_name,
                        "choices": [{
                            "index": 0,
                            "delta": {"role": "assistant", "content": text or ""},
                            "finish_reason": "stop",
                        }],
                    }
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
            else:
                self.send_json({
                    "id": cid, "object": "chat.completion", "created": int(time.time()),
                    "model": model_name,
                    "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                    "usage": {"prompt_tokens": visible_len(prompt)//4, "completion_tokens": visible_len(text)//4,
                              "total_tokens": (visible_len(prompt)+visible_len(text))//4},
                }, extra_headers=extra_headers)
            return

        prompt, images = messages_to_prompt(req.get("messages", []))
        if not prompt.strip():
            self.send_json({"error": {"message": "empty prompt"}}, 400)
            return

        if rt is not None:
            if stream:
                if is_dynamic:
                    def _make_chat_stream(sinfo, on_set_cookie, route):
                        file_refs = _upload_images(images, session=sinfo)
                        return generate_stream(
                            prompt,
                            route.model.number,
                            route.thinking,
                            file_refs,
                            None,
                            session=sinfo,
                            on_set_cookie=on_set_cookie,
                            route=route,
                        )

                    def _emit_chat_stream(first_delta, gen, resolved_model_name):
                        first_chunk = {
                            "id": cid,
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": resolved_model_name,
                            "choices": [{
                                "index": 0,
                                "delta": {"role": "assistant"},
                                "finish_reason": None,
                            }],
                        }
                        self.wfile.write(f"data: {json.dumps(first_chunk)}\n\n".encode())
                        self.wfile.flush()
                        if first_delta is not _STREAM_DONE:
                            chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                     "model": resolved_model_name, "choices": [{"index": 0, "delta": {"content": first_delta}, "finish_reason": None}]}
                            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                            self.wfile.flush()
                            for delta in gen:
                                chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                         "model": resolved_model_name, "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}]}
                                self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                                self.wfile.flush()
                        end = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                               "model": resolved_model_name, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                        self.wfile.write(f"data: {json.dumps(end)}\n\n".encode())
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()

                    self._stream_pooled(
                        pin,
                        _make_chat_stream,
                        _emit_chat_stream,
                        requested_model=requested_model,
                        thinking=thinking,
                    )
                    return

                def _make_chat_stream(sinfo, on_set_cookie):
                    file_refs = _upload_images(images, session=sinfo)
                    return generate_stream(
                        prompt,
                        model_id,
                        think_mode,
                        file_refs,
                        extra_fields,
                        session=sinfo,
                        on_set_cookie=on_set_cookie,
                    )

                def _emit_chat_stream(first_delta, gen):
                    first_chunk = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model_name,
                        "choices": [{
                            "index": 0,
                            "delta": {"role": "assistant"},
                            "finish_reason": None,
                        }],
                    }
                    self.wfile.write(f"data: {json.dumps(first_chunk)}\n\n".encode())
                    self.wfile.flush()
                    if first_delta is not _STREAM_DONE:
                        chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                 "model": model_name, "choices": [{"index": 0, "delta": {"content": first_delta}, "finish_reason": None}]}
                        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                        self.wfile.flush()
                        for delta in gen:
                            chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                     "model": model_name, "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}]}
                            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                            self.wfile.flush()
                    end = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                           "model": model_name, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                    self.wfile.write(f"data: {json.dumps(end)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()

                self._stream_pooled(pin, _make_chat_stream, _emit_chat_stream)
                return

            if is_dynamic:
                def _run_chat(sinfo, on_set_cookie, route):
                    file_refs = _upload_images(images, session=sinfo)
                    return generate(
                        prompt,
                        route.model.number,
                        route.thinking,
                        file_refs,
                        None,
                        session=sinfo,
                        on_set_cookie=on_set_cookie,
                        route=route,
                    )

                pooled = self._execute_pooled(
                    pin,
                    _run_chat,
                    requested_model=requested_model,
                    thinking=thinking,
                )
                if pooled is None:
                    return
                text, account_email, model_name = pooled
                extra_headers = {"X-Gemini-Account": account_email}
            else:
                def _run_chat(sinfo, on_set_cookie):
                    file_refs = _upload_images(images, session=sinfo)
                    return generate(
                        prompt,
                        model_id,
                        think_mode,
                        file_refs,
                        extra_fields,
                        session=sinfo,
                        on_set_cookie=on_set_cookie,
                    )

                pooled = self._execute_pooled(pin, _run_chat)
                if pooled is None:
                    return
                text, account_email = pooled
                extra_headers = {"X-Gemini-Account": account_email}
        else:
            try:
                file_refs = _upload_images(images)
            except RuntimeError as e:
                self.send_json({"error": {"message": f"upstream error: {e}"}}, 502)
                return

            if stream:
                try:
                    self._start_sse()
                    first_chunk = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model_name,
                        "choices": [{
                            "index": 0,
                            "delta": {"role": "assistant"},
                            "finish_reason": None,
                        }],
                    }
                    self.wfile.write(f"data: {json.dumps(first_chunk)}\n\n".encode())
                    self.wfile.flush()
                    for delta in generate_stream(prompt, model_id, think_mode, file_refs, extra_fields):
                        chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                 "model": model_name, "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}]}
                        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                        self.wfile.flush()
                    end = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                           "model": model_name, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                    self.wfile.write(f"data: {json.dumps(end)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    log(f"Stream error: {e}")
                return

            try:
                text = generate(prompt, model_id, think_mode, file_refs, extra_fields)
            except Exception as e:
                self.send_json({"error": {"message": f"upstream error: {e}"}}, 502)
                return

        msg = {"role": "assistant", "content": text or None}
        self.send_json({
            "id": cid, "object": "chat.completion", "created": int(time.time()),
            "model": model_name,
            "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": visible_len(prompt)//4, "completion_tokens": visible_len(text)//4,
                      "total_tokens": (visible_len(prompt)+visible_len(text))//4},
        }, extra_headers=extra_headers)

    # ─── /v1/responses (Codex CLI) ───────────────────────────────────────────

    def _handle_responses(self, body: bytes):
        req = self._parse_body(body)
        if req is None:
            self.send_json({"error": {"message": "invalid JSON"}}, 400)
            return
        rt = getattr(self.server, "runtime", None)
        pin = self._extract_pin(req) if rt is not None else None
        is_dynamic = rt is not None and rt.is_dynamic
        requested_model = None
        thinking = None
        model_name = None
        model_id = None
        think_mode = None
        extra_fields = None

        if is_dynamic:
            prep = self._prepare_dynamic_request(
                rt, req.get("model"), effort=_extract_responses_effort(req)
            )
            if prep is None:
                return
            requested_model, thinking = prep
        else:
            default_model = rt.default_model if rt is not None else CONFIG["default_model"]
            model_name, model_id, think_mode, err, extra_fields = resolve_model(
                req.get("model", default_model)
            )
            if err:
                self.send_json({"error": {"message": err}}, 400)
                return

        input_items = req.get("input", [])
        tools = req.get("tools")
        messages = []
        if req.get("instructions"):
            messages.append({"role": "system", "content": req["instructions"]})
        if isinstance(input_items, str):
            messages.append({"role": "user", "content": input_items})
        elif isinstance(input_items, list):
            for item in input_items:
                if isinstance(item, str):
                    messages.append({"role": "user", "content": item})
                elif isinstance(item, dict):
                    if item.get("type") == "function_call_output":
                        messages.append({"role": "tool", "tool_call_id": item.get("call_id", ""),
                                         "name": item.get("name", ""), "content": item.get("output", "")})
                    elif item.get("type") == "function_call":
                        messages.append({
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": item.get("call_id", item.get("id", "")),
                                    "type": "function",
                                    "function": {
                                        "name": item.get("name", ""),
                                        "arguments": item.get("arguments", "{}"),
                                    },
                                }
                            ],
                        })
                    elif item.get("type") in ("input_text", "input_image", "image"):
                        messages.append({"role": "user", "content": [item]})
                    elif item.get("role") == "assistant" or (item.get("type") == "message" and item.get("role") == "assistant"):
                        cp = item.get("content", [])
                        text_acc, tc_list = "", []
                        if isinstance(cp, list):
                            for c in cp:
                                if isinstance(c, dict):
                                    if c.get("type") == "output_text":
                                        text_acc += c.get("text", "")
                                    elif c.get("type") == "function_call":
                                        tc_list.append(c)
                        elif isinstance(cp, str):
                            text_acc = cp
                        m = {"role": "assistant", "content": text_acc or None}
                        if tc_list:
                            m["tool_calls"] = [{"id": tc.get("call_id", f"call_{i}"), "type": "function",
                                                "function": {"name": tc.get("name",""), "arguments": tc.get("arguments","{}")}}
                                               for i, tc in enumerate(tc_list)]
                        messages.append(m)
                    else:
                        role = item.get("role", "user")
                        messages.append({"role": role, "content": item.get("content", "")})

        norm_tools = normalize_tools(tools)
        mode = tool_choice_mode(req.get("tool_choice", "auto"))
        forced = forced_tool_name(req.get("tool_choice", "auto"))
        use_bridge = bool(norm_tools) and mode != "none"

        extra_headers = None
        tool_calls = None
        if use_bridge:
            history, images = render_history(messages)
            if not history.strip():
                self.send_json({"error": {"message": "empty input"}}, 400)
                return
            prompt = build_prompt(norm_tools, mode, forced, history)
            res = self._run_tool_bridge(
                rt=rt,
                pin=pin,
                is_dynamic=is_dynamic,
                requested_model=requested_model,
                thinking=thinking,
                model_name=model_name,
                model_id=model_id,
                think_mode=think_mode,
                extra_fields=extra_fields,
                prompt=prompt,
                images=images,
                tools=norm_tools,
                mode=mode,
                forced=forced,
                google_error=False,
            )
            if res is None:
                return
            tool_calls, text, model_name, extra_headers = res
        else:
            prompt, images = messages_to_prompt(messages)
            if not prompt.strip():
                self.send_json({"error": {"message": "empty input"}}, 400)
                return

            if rt is not None:
                if is_dynamic:
                    def _run_responses(sinfo, on_set_cookie, route):
                        file_refs = _upload_images(images, session=sinfo)
                        return generate(
                            prompt,
                            route.model.number,
                            route.thinking,
                            file_refs,
                            None,
                            session=sinfo,
                            on_set_cookie=on_set_cookie,
                            route=route,
                        )

                    pooled = self._execute_pooled(
                        pin,
                        _run_responses,
                        requested_model=requested_model,
                        thinking=thinking,
                    )
                    if pooled is None:
                        return
                    text, account_email, model_name = pooled
                    extra_headers = {"X-Gemini-Account": account_email}
                else:
                    def _run_responses(sinfo, on_set_cookie):
                        file_refs = _upload_images(images, session=sinfo)
                        return generate(
                            prompt,
                            model_id,
                            think_mode,
                            file_refs,
                            extra_fields,
                            session=sinfo,
                            on_set_cookie=on_set_cookie,
                        )

                    pooled = self._execute_pooled(pin, _run_responses)
                    if pooled is None:
                        return
                    text, account_email = pooled
                    extra_headers = {"X-Gemini-Account": account_email}
            else:
                try:
                    file_refs = _upload_images(images)
                    text = generate(prompt, model_id, think_mode, file_refs, extra_fields)
                except Exception as e:
                    self.send_json({"error": {"message": f"upstream error: {e}"}}, 502)
                    return

        rid = f"resp_{uuid.uuid4().hex[:16]}"
        mid = f"msg_{uuid.uuid4().hex[:12]}"
        output = []
        if tool_calls:
            for tc in tool_calls:
                output.append({"type": "function_call", "id": tc["id"], "call_id": tc["id"],
                               "name": tc["function"]["name"], "arguments": tc["function"]["arguments"], "status": "completed"})
        if text or not tool_calls:
            output.append({"type": "message", "id": mid, "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "text": text or "", "annotations": []}]})

        if req.get("stream"):
            self._start_sse(extra_headers=extra_headers)
            sequence_number = 0

            def emit(event_type, **fields):
                nonlocal sequence_number
                sequence_number += 1
                event = {
                    "type": event_type,
                    "sequence_number": sequence_number,
                    **fields,
                }
                self.wfile.write(
                    f"event: {event_type}\ndata: {json.dumps(event)}\n\n".encode()
                )

            usage = {
                "input_tokens": visible_len(prompt) // 4,
                "output_tokens": visible_len(text) // 4,
                "total_tokens": (visible_len(prompt) + visible_len(text)) // 4,
            }
            base_response = {
                "id": rid,
                "object": "response",
                "created_at": int(time.time()),
                "model": model_name,
            }
            emit(
                "response.created",
                response={
                    **base_response,
                    "status": "in_progress",
                    "output": [],
                    "usage": None,
                },
            )
            emit(
                "response.in_progress",
                response={
                    **base_response,
                    "status": "in_progress",
                    "output": [],
                    "usage": None,
                },
            )
            for output_index, item in enumerate(output):
                if item["type"] == "function_call":
                    pending_item = {
                        "type": "function_call",
                        "id": item["id"],
                        "call_id": item["call_id"],
                        "name": item["name"],
                        "arguments": "",
                        "status": "in_progress",
                    }
                    emit(
                        "response.output_item.added",
                        output_index=output_index,
                        item=pending_item,
                    )
                    emit(
                        "response.function_call_arguments.delta",
                        item_id=item["id"],
                        output_index=output_index,
                        delta=item["arguments"],
                    )
                    emit(
                        "response.function_call_arguments.done",
                        item_id=item["id"],
                        output_index=output_index,
                        arguments=item["arguments"],
                    )
                    emit(
                        "response.output_item.done",
                        output_index=output_index,
                        item=item,
                    )
                elif item["type"] == "message":
                    pending_item = {
                        "type": "message",
                        "id": item["id"],
                        "role": "assistant",
                        "status": "in_progress",
                        "content": [],
                    }
                    emit(
                        "response.output_item.added",
                        output_index=output_index,
                        item=pending_item,
                    )
                    for content_index, content_part in enumerate(item["content"]):
                        event_fields = {
                            "item_id": item["id"],
                            "output_index": output_index,
                            "content_index": content_index,
                        }
                        emit(
                            "response.content_part.added",
                            **event_fields,
                            part={
                                "type": "output_text",
                                "text": "",
                                "annotations": [],
                            },
                        )
                        emit(
                            "response.output_text.delta",
                            **event_fields,
                            delta=content_part["text"],
                        )
                        emit(
                            "response.output_text.done",
                            **event_fields,
                            text=content_part["text"],
                        )
                        emit(
                            "response.content_part.done",
                            **event_fields,
                            part=content_part,
                        )
                    emit(
                        "response.output_item.done",
                        output_index=output_index,
                        item=item,
                    )
            emit(
                "response.completed",
                response={
                    **base_response,
                    "status": "completed",
                    "output": output,
                    "usage": usage,
                },
            )
            self.wfile.flush()
        else:
            self.send_json({"id": rid, "object": "response", "created_at": int(time.time()), "status": "completed",
                            "model": model_name, "output": output,
                            "usage": {"input_tokens": visible_len(prompt)//4, "output_tokens": visible_len(text)//4, "total_tokens": (visible_len(prompt)+visible_len(text))//4}},
                           extra_headers=extra_headers)

    # ─── /v1beta/models (Google Gemini CLI) ──────────────────────────────────

    def _handle_google_generate(self, body: bytes, stream: bool):
        req = self._parse_body(body)
        if req is None:
            self.send_json({"error": {"message": "invalid JSON"}}, 400)
            return
        rt = getattr(self.server, "runtime", None)
        pin = self._extract_pin(req) if rt is not None else None
        is_dynamic = rt is not None and rt.is_dynamic
        m = re.match(r'/v1beta/models/([^:?]+)', self.path)
        raw_model = unquote(m.group(1)) if m else None
        requested_model = None
        thinking = None
        model_name = None
        model_id = None
        think_mode = None
        extra_fields = None

        if is_dynamic:
            prep = self._prepare_dynamic_request(rt, raw_model, thinking_budget_req=req)
            if prep is None:
                return
            requested_model, thinking = prep
        else:
            default_model = rt.default_model if rt is not None else CONFIG["default_model"]
            model_name, model_id, think_mode, err, extra_fields = resolve_model(
                raw_model or default_model
            )
            if err:
                self.send_json({"error": {"message": err}}, 400)
                return

        g_tools, g_mode, g_allowed = google_tools(req)
        has_tools = bool(g_tools) and g_mode != "none"
        g_forced = g_allowed[0] if g_mode == "function" and len(g_allowed) == 1 else ""
        log_model = requested_model if is_dynamic else model_name
        extra_headers = None
        tool_calls = None

        if has_tools:
            history, images = render_google_history(req)
            if not history.strip():
                self.send_json({"error": {"message": "empty content"}}, 400)
                return
            prompt = build_prompt(g_tools, g_mode, g_forced, history)
            log(f"Google API: model={log_model} stream={stream} tools={has_tools} prompt_len={visible_len(prompt)}")
            res = self._run_tool_bridge(
                rt=rt,
                pin=pin,
                is_dynamic=is_dynamic,
                requested_model=requested_model,
                thinking=thinking,
                model_name=model_name,
                model_id=model_id,
                think_mode=think_mode,
                extra_fields=extra_fields,
                prompt=prompt,
                images=images,
                tools=g_tools,
                mode=g_mode,
                forced=g_forced,
                google_error=True,
            )
            if res is None:
                return
            tool_calls, text, model_name, extra_headers = res
        else:
            prompt, images = google_contents_to_prompt(req)
            if not prompt.strip():
                self.send_json({"error": {"message": "empty content"}}, 400)
                return

            log(f"Google API: model={log_model} stream={stream} tools={has_tools} prompt_len={visible_len(prompt)}")

            if rt is not None:
                if stream:
                    if is_dynamic:
                        def _make_google_stream(sinfo, on_set_cookie, route):
                            file_refs = _upload_images(images, session=sinfo)
                            return generate_stream(
                                prompt,
                                route.model.number,
                                route.thinking,
                                file_refs,
                                None,
                                session=sinfo,
                                on_set_cookie=on_set_cookie,
                                route=route,
                            )

                        def _emit_google_stream(first_delta, gen, resolved_model_name):
                            full_text = ""

                            def _write_delta(delta):
                                nonlocal full_text
                                if not delta:
                                    return
                                full_text += delta
                                chunk_obj = {
                                    "candidates": [{"content": {"parts": [{"text": delta}], "role": "model"}, "index": 0}],
                                    "modelVersion": resolved_model_name,
                                }
                                self.wfile.write(f"data: {json.dumps(chunk_obj, ensure_ascii=False)}\n\n".encode())
                                self.wfile.flush()

                            if first_delta is not _STREAM_DONE:
                                _write_delta(first_delta)
                                for delta in gen:
                                    _write_delta(delta)
                            final_chunk = {
                                "candidates": [{"finishReason": "STOP", "index": 0}],
                                "usageMetadata": {
                                    "promptTokenCount": visible_len(prompt) // 4,
                                    "candidatesTokenCount": visible_len(full_text) // 4,
                                    "totalTokenCount": (visible_len(prompt) + visible_len(full_text)) // 4,
                                },
                                "modelVersion": resolved_model_name,
                            }
                            self.wfile.write(f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n".encode())
                            self.wfile.flush()

                        self._stream_pooled(
                            pin,
                            _make_google_stream,
                            _emit_google_stream,
                            requested_model=requested_model,
                            thinking=thinking,
                        )
                        return

                    def _make_google_stream(sinfo, on_set_cookie):
                        file_refs = _upload_images(images, session=sinfo)
                        return generate_stream(
                            prompt,
                            model_id,
                            think_mode,
                            file_refs,
                            extra_fields,
                            session=sinfo,
                            on_set_cookie=on_set_cookie,
                        )

                    def _emit_google_stream(first_delta, gen):
                        full_text = ""

                        def _write_delta(delta):
                            nonlocal full_text
                            if not delta:
                                return
                            full_text += delta
                            chunk_obj = {
                                "candidates": [{"content": {"parts": [{"text": delta}], "role": "model"}, "index": 0}],
                                "modelVersion": model_name,
                            }
                            self.wfile.write(f"data: {json.dumps(chunk_obj, ensure_ascii=False)}\n\n".encode())
                            self.wfile.flush()

                        if first_delta is not _STREAM_DONE:
                            _write_delta(first_delta)
                            for delta in gen:
                                _write_delta(delta)
                        final_chunk = {
                            "candidates": [{"finishReason": "STOP", "index": 0}],
                            "usageMetadata": {
                                "promptTokenCount": visible_len(prompt) // 4,
                                "candidatesTokenCount": visible_len(full_text) // 4,
                                "totalTokenCount": (visible_len(prompt) + visible_len(full_text)) // 4,
                            },
                            "modelVersion": model_name,
                        }
                        self.wfile.write(f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n".encode())
                        self.wfile.flush()

                    self._stream_pooled(pin, _make_google_stream, _emit_google_stream)
                    return

                if is_dynamic:
                    def _run_google(sinfo, on_set_cookie, route):
                        file_refs = _upload_images(images, session=sinfo)
                        return generate(
                            prompt,
                            route.model.number,
                            route.thinking,
                            file_refs,
                            None,
                            session=sinfo,
                            on_set_cookie=on_set_cookie,
                            route=route,
                        )

                    pooled = self._execute_pooled(
                        pin,
                        _run_google,
                        requested_model=requested_model,
                        thinking=thinking,
                    )
                    if pooled is None:
                        return
                    text, account_email, model_name = pooled
                    extra_headers = {"X-Gemini-Account": account_email}
                else:
                    def _run_google(sinfo, on_set_cookie):
                        file_refs = _upload_images(images, session=sinfo)
                        return generate(
                            prompt,
                            model_id,
                            think_mode,
                            file_refs,
                            extra_fields,
                            session=sinfo,
                            on_set_cookie=on_set_cookie,
                        )

                    pooled = self._execute_pooled(pin, _run_google)
                    if pooled is None:
                        return
                    text, account_email = pooled
                    extra_headers = {"X-Gemini-Account": account_email}
            else:
                try:
                    file_refs = _upload_images(images)
                except RuntimeError as e:
                    self.send_json({"error": {"message": f"upstream error: {e}"}}, 502)
                    return

                if stream:
                    try:
                        self._start_sse()
                        full_text = ""
                        for delta in generate_stream(prompt, model_id, think_mode, file_refs, extra_fields):
                            if not delta:
                                continue
                            full_text += delta
                            chunk_obj = {
                                "candidates": [{"content": {"parts": [{"text": delta}], "role": "model"}, "index": 0}],
                                "modelVersion": model_name,
                            }
                            self.wfile.write(f"data: {json.dumps(chunk_obj, ensure_ascii=False)}\n\n".encode())
                            self.wfile.flush()
                        final_chunk = {
                            "candidates": [{"finishReason": "STOP", "index": 0}],
                            "usageMetadata": {
                                "promptTokenCount": visible_len(prompt) // 4,
                                "candidatesTokenCount": visible_len(full_text) // 4,
                                "totalTokenCount": (visible_len(prompt) + visible_len(full_text)) // 4,
                            },
                            "modelVersion": model_name,
                        }
                        self.wfile.write(f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n".encode())
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    except Exception as e:
                        log(f"Google stream error: {e}")
                    return

                try:
                    text = generate(prompt, model_id, think_mode, file_refs, extra_fields)
                except Exception as e:
                    self.send_json({"error": {"message": f"upstream error: {e}"}}, 502)
                    return

        if not text and not tool_calls:
            log("Warning: empty response from Gemini")

        response_parts = []
        if tool_calls:
            for tc in tool_calls:
                response_parts.append({
                    "functionCall": {
                        "name": tc["function"]["name"],
                        "args": json.loads(tc["function"]["arguments"]),
                    }
                })
        else:
            response_parts.append({"text": text or "I apologize, but I was unable to generate a response. Please try again."})

        candidate = {
            "content": {"parts": response_parts, "role": "model"},
            "finishReason": "STOP",
            "index": 0,
        }
        usage = {
            "promptTokenCount": visible_len(prompt) // 4,
            "candidatesTokenCount": visible_len(text) // 4,
            "totalTokenCount": (visible_len(prompt) + visible_len(text)) // 4,
        }
        response_obj = {
            "candidates": [candidate],
            "usageMetadata": usage,
            "modelVersion": model_name,
        }

        if stream:
            self._start_sse(extra_headers=extra_headers)
            self.wfile.write(f"data: {json.dumps(response_obj, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()
        else:
            self.send_json(response_obj, extra_headers=extra_headers)


class ThreadedServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, *, runtime: MultiAccountRuntime | None = None):
        self.runtime = runtime
        super().__init__(server_address, RequestHandlerClass)
