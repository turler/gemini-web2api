"""Gemini StreamGenerate protocol implementation with httpx streaming."""
import base64
import json
import time
import uuid
import re
import urllib.error
import urllib.request
import urllib.parse
import ssl
import os
import hashlib

try:
    import httpx
    HAS_HTTPX = True
except ImportError:
    httpx = None
    HAS_HTTPX = False

from .config import CONFIG

# Keep Auto on its original fast path, including callers using the Lite ID.
_LITE_MODEL_ID = "8c46e95b1a07cecc"
_LEGACY_AUTO_LITE_MODES = {4, 6}
_EXPECTED_LABEL = {
    "gemini-auto": "3.5 Flash-Lite",
    "gemini-everyday-help": "Helium",
    "gemini-deeper-analysis": "Neon",
}
_LABELS = {label.lower(): label for label in _EXPECTED_LABEL.values()}
_METADATA_LABEL = re.compile(r'"[0-9a-f]{16}",null,null,"([^"]{3,30})",true', re.I)


def _is_auto_lite(route, model_id) -> bool:
    if route is None:
        return model_id in _LEGACY_AUTO_LITE_MODES or model_id == _LITE_MODEL_ID
    return route.model.name.lower() in {"gemini-auto", "gemini-flash-lite", "ma_lite"} or (
        route.model.model_id.lower() == _LITE_MODEL_ID
    )


def _observed_labels(line: str) -> set[str]:
    """Read only the known, typed metadata tuple from decoded frames."""
    if '"wrb.fr"' not in line:
        return set()
    try:
        frame = json.loads(line)
        root = json.loads(frame[0][2])
    except (ValueError, IndexError, TypeError, KeyError, RecursionError):
        return set()
    labels: set[str] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if not isinstance(node, list):
            continue
        stack.extend(item for item in node if isinstance(item, list))
        for idx in range(len(node) - 4):
            key, second, third, label, flag = node[idx:idx + 5]
            if not (isinstance(key, str) and second is None and third is None
                    and isinstance(label, str) and flag is True):
                continue
            if _METADATA_LABEL.fullmatch(json.dumps(node[idx:idx + 5], separators=(",", ":"))[1:-1]):
                # Never emit arbitrary strings provided by upstream.
                labels.add(_LABELS.get(label.lower(), "other"))
    return labels


def _warn_observed_mismatch(route, model_id, labels: set[str]) -> None:
    name = route.model.name if route is not None else {4: "gemini-auto", 6: "gemini-flash-lite"}.get(model_id)
    expected = "3.5 Flash-Lite" if _is_auto_lite(route, model_id) else _EXPECTED_LABEL.get(name)
    if name not in _EXPECTED_LABEL and expected == "3.5 Flash-Lite":
        name = "gemini-flash-lite"
    if expected and labels and labels != {expected}:
        log(f"Gemini model mismatch: requested={name} expected={expected} observed={','.join(sorted(labels))}")


class UpstreamError(RuntimeError):
    """Generic Gemini upstream failure."""


class UpstreamAuthError(UpstreamError):
    """HTTP 401/403 or redirect to accounts.google.com."""


class UpstreamRateLimited(UpstreamError):
    """HTTP 429 or BardErrorInfo response."""


def _classify_http_status(status: int) -> UpstreamError:
    if status in (401, 403):
        return UpstreamAuthError(f"HTTP {status}")
    if status == 429:
        return UpstreamRateLimited("HTTP 429")
    return UpstreamError(f"HTTP {status}")


def _check_final_url(url) -> None:
    if isinstance(url, str) and urllib.parse.urlparse(url).hostname == "accounts.google.com":
        raise UpstreamAuthError("redirected to accounts.google.com")


def _extract_set_cookies(headers, *, httpx_mode: bool = False) -> list[str]:
    if headers is None:
        return []
    if httpx_mode:
        get_list = getattr(headers, "get_list", None)
        if callable(get_list):
            sc = get_list("set-cookie")
            return list(sc) if isinstance(sc, (list, tuple)) else []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        sc = get_all("Set-Cookie")
        return list(sc) if isinstance(sc, (list, tuple)) else []
    if isinstance(headers, dict):
        val = headers.get("Set-Cookie") or headers.get("set-cookie")
        return [val] if val else []
    return []

_ssl_ctx = None
_cookie_cache = {"str": "", "sapisid": None, "mtime": 0}
_httpx_client = None


def log(msg: str):
    if CONFIG["log_requests"]:
        import sys
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        sys.stderr.flush()


def _get_ssl_ctx():
    global _ssl_ctx
    if _ssl_ctx is None:
        _ssl_ctx = ssl.create_default_context()
    return _ssl_ctx


def _get_httpx_client():
    global _httpx_client
    if _httpx_client is None and HAS_HTTPX:
        proxy = CONFIG.get("proxy")
        transport = httpx.HTTPTransport(proxy=proxy) if proxy else None
        _httpx_client = httpx.Client(transport=transport, timeout=CONFIG["request_timeout_sec"], verify=True)
    return _httpx_client


def load_cookie() -> tuple:
    """Load cookie from file with mtime-based caching."""
    cookie_file = CONFIG.get("cookie_file")
    if not cookie_file or not os.path.exists(cookie_file):
        return "", None
    try:
        mtime = os.path.getmtime(cookie_file)
        if mtime == _cookie_cache["mtime"] and _cookie_cache["str"]:
            return _cookie_cache["str"], _cookie_cache["sapisid"]
        with open(cookie_file, "r") as f:
            content = f.read().strip()
        if content.startswith("{"):
            data = json.loads(content)
            cookie_str = data.get("cookie", "")
            sapisid = data.get("sapisid", "")
        else:
            cookie_str = content
            pairs = dict(p.split("=", 1) for p in cookie_str.split("; ") if "=" in p)
            sapisid = pairs.get("SAPISID", "")
        _cookie_cache.update({"str": cookie_str, "sapisid": sapisid or None, "mtime": mtime})
        return cookie_str, sapisid if sapisid else None
    except Exception as e:
        log(f"Cookie load error: {e}")
        return _cookie_cache["str"], _cookie_cache["sapisid"]


def make_sapisidhash(sapisid: str) -> str:
    ts = int(time.time())
    h = hashlib.sha1(f"{ts} {sapisid} https://gemini.google.com".encode()).hexdigest()
    return f"SAPISIDHASH {ts}_{h}"


def _account_prefix(session=None) -> str:
    """Return the Gemini account path prefix for non-default Google accounts."""
    if session is not None:
        return f"/u/{session.account.u_index}" if session.account.u_index > 0 else ""
    auth_user = CONFIG.get("auth_user")
    if auth_user is None or auth_user == "":
        return ""
    return f"/u/{auth_user}"


def _build_route_headers(route, gen_id: str, request_id: str) -> dict:
    field = int(route.model.capacity_field)
    off = field - 12
    jspb = [None] * (17 + off)
    jspb[0] = 1
    jspb[4] = route.model.model_id
    jspb[7] = 0
    jspb[8] = [4, 5, 6, 8]
    jspb[field - 1] = route.model.capacity
    jspb[14 + off] = route.model.number
    jspb[15 + off] = route.thinking
    jspb[16 + off] = gen_id
    return {
        "x-goog-ext-525001261-jspb": json.dumps(jspb, separators=(",", ":")),
        "x-goog-ext-525005358-jspb": json.dumps([request_id, 1], separators=(",", ":")),
        "x-goog-ext-73010989-jspb": "[0]",
        "x-goog-ext-73010990-jspb": "[0,0,0]",
    }


def _build_headers(session=None, *, route=None, request_id=None) -> dict:
    account_prefix = _account_prefix(session)
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "https://gemini.google.com",
        "Referer": f"https://gemini.google.com{account_prefix}/app",
        "X-Same-Domain": "1",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    if session is not None:
        if session.account.u_index > 0:
            headers["X-Goog-AuthUser"] = str(session.account.u_index)
        cookie_str = session.cookie_header
        sapisid = session.sapisid
    else:
        if account_prefix:
            headers["X-Goog-AuthUser"] = str(CONFIG["auth_user"])
        cookie_str, sapisid = load_cookie()
    if cookie_str:
        headers["Cookie"] = cookie_str
    if sapisid:
        headers["Authorization"] = make_sapisidhash(sapisid)
    if route is not None:
        gen_id = getattr(session, "gen_id", None)
        if not gen_id:
            raise ValueError("route requires a session with gen_id")
        req_id = request_id or str(uuid.uuid4()).upper()
        headers.update(_build_route_headers(route, gen_id, req_id))
    return headers


def _apply_chat_persistence_flags(inner: list) -> None:
    """Apply Gemini Web persistence flags to an outgoing request payload."""
    if CONFIG.get("temporary_chats", False):
        # Match Gemini Web temporary-chat requests.
        inner[41] = [1]
        inner[45] = 1
    else:
        inner[41] = [2]


def _build_payload(
    prompt: str,
    model_id: int,
    think_mode: int,
    file_refs: list = None,
    extra_fields: dict = None,
    *,
    session=None,
    route=None,
    request_id=None,
) -> str:
    # Callers echo earlier replies back as history; don't send megabytes of base64 upstream.
    prompt = _DATA_IMAGE.sub("[generated image]", prompt)
    inner = [None] * 102
    if file_refs:
        refs = [[None, None, ref] for ref in file_refs]
        inner[0] = [prompt, 0, None, refs, None, None, 0]
    else:
        inner[0] = [prompt, 0, None, None, None, None, 0]
    inner[1] = ["en"]
    inner[2] = ["", "", "", None, None, None, None, None, None, ""]
    inner[6] = [0]
    inner[7] = 1
    inner[10] = 1
    inner[11] = 0
    if route is None:
        inner[17] = [[think_mode]]
    inner[18] = 0
    inner[27] = 1
    inner[30] = [4]
    _apply_chat_persistence_flags(inner)
    inner[53] = 0
    inner[59] = (request_id or str(uuid.uuid4()).upper()) if route is not None else str(uuid.uuid4())
    inner[61] = []
    inner[68] = 1
    if route is not None:
        inner[79] = route.model.number
        inner[80] = route.thinking
    else:
        inner[79] = model_id
        if extra_fields:
            for k, v in extra_fields.items():
                inner[k] = v
    authenticated = route is not None or session is not None or bool(CONFIG.get("xsrf_token"))
    inner[49] = 40 if authenticated and not _is_auto_lite(route, model_id) else None
    outer = [None, json.dumps(inner)]
    params = {"f.req": json.dumps(outer)}
    xsrf = session.xsrf if session is not None else CONFIG.get("xsrf_token")
    if xsrf:
        params["at"] = xsrf
    return urllib.parse.urlencode(params)


def _get_url(session=None) -> str:
    reqid = int(time.time()) % 1000000
    account_prefix = _account_prefix(session)
    bl = session.bl if session is not None else CONFIG["gemini_bl"]
    return (
        f"https://gemini.google.com{account_prefix}/_/BardChatUi/data/"
        "assistant.lamda.BardFrontendService/StreamGenerate"
        f"?bl={bl}&hl=en&_reqid={reqid}&rt=c"
    )


def clean_text(text: str, strip: bool = True) -> str:
    text = re.sub(
        r'```(?:python|javascript|text)\?code_(?:reference|stdout)&code_event_index=\d+\n.*?```\n?',
        '', text, flags=re.DOTALL
    )
    text = re.sub(r'http://googleusercontent\.com/card_content/\d+\n?', '', text)
    return text.strip() if strip else text


def _extract_texts_from_line(line: str) -> list:
    """Parse a single wrb.fr line and return list of text strings found."""
    if '"wrb.fr"' not in line or len(line) < 200:
        return []
    try:
        arr = json.loads(line)
        inner_str = arr[0][2]
        if not inner_str or len(inner_str) < 50:
            return []
        inner = json.loads(inner_str)
        if not (isinstance(inner, list) and len(inner) > 4 and inner[4]):
            return []
        texts = []
        for part in inner[4]:
            if isinstance(part, list) and len(part) > 1 and part[1] and isinstance(part[1], list):
                for t in part[1]:
                    if isinstance(t, str) and t:
                        texts.append(t)
        return texts
    except (json.JSONDecodeError, IndexError, TypeError):
        return []


# Generated images: the reply text only holds a dead placeholder URL. The real one
# sits in the candidate's rich-content block and needs the account cookies to fetch,
# so it is downloaded here and returned inline as a data URL.
# Dead placeholder URL, plus a web-UI widget tag that comes with some image replies.
_IMAGE_PLACEHOLDER = re.compile(
    r'(?:http://googleusercontent\.com/image_generation_content/[\d_]+|<StyleElicitation\s*/>)\n?'
)
_DATA_IMAGE = re.compile(r'!\[generated image\]\(data:image/[^)\s]*\)')
_IMAGE_FAILED = "[Image was generated but could not be downloaded]"
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
# Host-only cookies of other Google apps; once flattened into one header they make
# the image host answer 403.
_IMAGE_SKIP_COOKIES = {"OSID", "__Secure-OSID", "COMPASS"}


def visible_len(text: str) -> int:
    """Length without inline image payloads (for usage estimates)."""
    return len(_DATA_IMAGE.sub("[generated image]", text or ""))


def _extract_image_urls_from_line(line: str) -> list:
    if '"wrb.fr"' not in line or "googleusercontent" not in line:
        return []
    try:
        candidates = json.loads(json.loads(line)[0][2])[4]
    except (ValueError, IndexError, TypeError, KeyError):
        return []
    for cand in candidates or []:
        try:
            rich = cand[12]
            if isinstance(rich, list) and len(rich) > 7 and rich[7]:
                entries = rich[7][0]
            else:  # sparse form: field 7 is keyed "8" in a trailing dict
                sparse = rich if isinstance(rich, dict) else rich[-1]
                entries = sparse["8"][0]
        except (IndexError, TypeError, KeyError):
            continue
        urls = []
        for entry in entries:
            try:
                url = entry[0][3][3]
            except (IndexError, TypeError, KeyError):
                continue
            if isinstance(url, str) and url.startswith("https://"):
                urls.append(url)
        if urls:
            return urls
    return []


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _open_once(url: str, headers: dict) -> tuple:
    """One GET without following redirects: (status, headers, body)."""
    handlers = [_NoRedirect(), urllib.request.HTTPSHandler(context=_get_ssl_ctx())]
    proxy = CONFIG.get("proxy")
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=60) as resp:
            return resp.status, resp.headers, resp.read(_MAX_IMAGE_BYTES + 1)
    except urllib.error.HTTPError as e:
        return e.code, e.headers, b""


def _download_image(url: str, session=None) -> str:
    """Fetch a generated image with the account cookies; return a data URL."""
    if session is not None:
        cookie_str, authuser = session.cookie_header, session.account.u_index
    else:
        cookie_str, authuser = load_cookie()[0], CONFIG.get("auth_user") or 0
    cookie_str = "; ".join(
        part for part in cookie_str.split("; ")
        if part.split("=", 1)[0] not in _IMAGE_SKIP_COOKIES
    )
    url = f"{url}=s2048-rj?authuser={authuser}"
    for _ in range(6):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not host.endswith((".google.com", ".googleusercontent.com")):
            raise UpstreamError("unexpected image host")
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        if cookie_str and host.endswith(".google.com"):
            headers["Cookie"] = cookie_str
        status, resp_headers, body = _open_once(url, headers)
        location = resp_headers.get("Location")
        if 300 <= status < 400 and location:
            url = urllib.parse.urljoin(url, location)
            continue
        mime = (resp_headers.get("Content-Type") or "").split(";")[0].strip()
        if status != 200 or not mime.startswith("image/") or len(body) > _MAX_IMAGE_BYTES:
            raise UpstreamError(f"image download failed: HTTP {status}")
        return f"data:{mime};base64,{base64.b64encode(body).decode()}"
    raise UpstreamError("image download failed: too many redirects")


def _render_images(urls: list, session=None) -> str:
    parts = []
    for url in urls:
        try:
            parts.append(f"![generated image]({_download_image(url, session)})")
        except Exception as e:
            log(f"Generated image error: {type(e).__name__}: {e}")
            parts.append(_IMAGE_FAILED)
    return "\n\n".join(parts)


def extract_response_text(raw: str) -> str:
    """Parse full response to get final text."""
    bard_err = re.search(r'BardErrorInfo\s*\[(\d+)\]', raw)
    if bard_err:
        raise UpstreamRateLimited(
            f"Gemini upstream rejected request: BardErrorInfo [{bard_err.group(1)}]"
        )
    last_text = ""
    for line in raw.split("\n"):
        for t in _extract_texts_from_line(line):
            if len(t) > len(last_text):
                last_text = t
    return clean_text(last_text)


def generate(
    prompt: str,
    model_id: int,
    think_mode: int,
    file_refs: list = None,
    extra_fields: dict = None,
    *,
    session=None,
    on_set_cookie=None,
    route=None,
) -> str:
    """Non-streaming generation with retry."""
    url = _get_url(session)
    if route is None:
        body = _build_payload(
            prompt, model_id, think_mode, file_refs, extra_fields, session=session
        ).encode()
        headers = _build_headers(session)
    else:
        body = None
        headers = None
    ctx = _get_ssl_ctx()
    proxy = CONFIG.get("proxy")

    last_err = None
    last_cause = None
    attempts = max(1, int(CONFIG["retry_attempts"]))
    for attempt in range(attempts):
        if route is not None:
            request_id = str(uuid.uuid4()).upper()
            body = _build_payload(
                prompt,
                model_id,
                think_mode,
                file_refs,
                extra_fields,
                session=session,
                route=route,
                request_id=request_id,
            ).encode()
            headers = _build_headers(session, route=route, request_id=request_id)
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            if proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
                    urllib.request.HTTPSHandler(context=ctx)
                )
                resp = opener.open(req, timeout=CONFIG["request_timeout_sec"])
            else:
                resp = urllib.request.urlopen(req, context=ctx, timeout=CONFIG["request_timeout_sec"])
            _check_final_url(resp.geturl() if hasattr(resp, "geturl") else None)
            sc = _extract_set_cookies(getattr(resp, "headers", None))
            if on_set_cookie and sc:
                on_set_cookie(sc)
            raw = resp.read().decode("utf-8", errors="replace")
            text = extract_response_text(raw)
            labels: set[str] = set()
            image_urls: list = []
            for line in raw.splitlines():
                labels.update(_observed_labels(line))
                image_urls = _extract_image_urls_from_line(line) or image_urls
            _warn_observed_mismatch(route, model_id, labels)
            if image_urls:
                text = _IMAGE_PLACEHOLDER.sub("", text).strip()
                text = "\n\n".join(filter(None, [text, _render_images(image_urls, session)]))
            return text
        except (UpstreamAuthError, UpstreamRateLimited):
            raise
        except urllib.error.HTTPError as e:
            classified = _classify_http_status(e.code)
            if isinstance(classified, (UpstreamAuthError, UpstreamRateLimited)):
                raise classified from e
            last_err = classified
            last_cause = e
        except Exception as e:
            last_err = e
            last_cause = e
        if attempt < attempts - 1:
            log(f"Retry {attempt+1}/{attempts}: {last_err}")
            time.sleep(CONFIG["retry_delay_sec"])
    if isinstance(last_err, UpstreamError):
        raise last_err from last_cause
    raise UpstreamError(str(last_err)) from last_err


def generate_stream(
    prompt: str,
    model_id: int,
    think_mode: int,
    file_refs: list = None,
    extra_fields: dict = None,
    *,
    session=None,
    on_set_cookie=None,
    route=None,
):
    """Streaming generation via httpx with retry on connection failure."""
    if not HAS_HTTPX:
        kwargs = {
            "session": session,
            "on_set_cookie": on_set_cookie,
        }
        if route is not None:
            kwargs["route"] = route
        text = generate(
            prompt,
            model_id,
            think_mode,
            file_refs,
            extra_fields,
            **kwargs,
        )
        if text:
            yield text
        return

    url = _get_url(session)
    if route is None:
        body = _build_payload(
            prompt, model_id, think_mode, file_refs, extra_fields, session=session
        )
        headers = _build_headers(session)
    else:
        body = None
        headers = None
    client = _get_httpx_client()

    last_err = None
    last_cause = None
    emitted_raw_text = ""
    attempts = max(1, int(CONFIG["retry_attempts"]))
    httpx_status_err = (httpx.HTTPStatusError,) if httpx is not None else ()
    for attempt in range(attempts):
        if route is not None:
            request_id = str(uuid.uuid4()).upper()
            body = _build_payload(
                prompt,
                model_id,
                think_mode,
                file_refs,
                extra_fields,
                session=session,
                route=route,
                request_id=request_id,
            )
            headers = _build_headers(session, route=route, request_id=request_id)
        try:
            with client.stream("POST", url, content=body, headers=headers) as resp:
                _check_final_url(str(resp.url))
                status_code = getattr(resp, "status_code", 200)
                if isinstance(status_code, int) and status_code >= 400:
                    raise _classify_http_status(status_code)
                resp.raise_for_status()
                sc = _extract_set_cookies(resp.headers, httpx_mode=True)
                if on_set_cookie and sc:
                    on_set_cookie(sc)
                buf = ""
                labels: set[str] = set()
                image_urls: list = []
                for chunk in resp.iter_text():
                    buf += chunk
                    if "BardErrorInfo" in buf:
                        bard_err = re.search(r'BardErrorInfo\s*\[(\d+)\]', buf)
                        if bard_err:
                            raise UpstreamRateLimited(
                                f"Gemini upstream rejected request: BardErrorInfo [{bard_err.group(1)}]"
                            )
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        labels.update(_observed_labels(line))
                        image_urls = _extract_image_urls_from_line(line) or image_urls
                        for t in _extract_texts_from_line(line):
                            if t == emitted_raw_text or emitted_raw_text.startswith(t):
                                continue
                            if not t.startswith(emitted_raw_text):
                                raise UpstreamError("Gemini stream content changed during retry")
                            delta = clean_text(t[len(emitted_raw_text):], strip=False)
                            emitted_raw_text = t
                            if image_urls:
                                delta = _IMAGE_PLACEHOLDER.sub("", delta)
                            if delta:
                                yield delta
                labels.update(_observed_labels(buf))
                image_urls = _extract_image_urls_from_line(buf) or image_urls
                _warn_observed_mismatch(route, model_id, labels)
                if image_urls:
                    images_md = "\n\n" + _render_images(image_urls, session)
                    # Small deltas: SSE readers often cap line length (Go: 64 KiB).
                    for i in range(0, len(images_md), 16000):
                        yield images_md[i:i + 16000]
            return
        except (UpstreamAuthError, UpstreamRateLimited):
            raise
        except httpx_status_err as e:
            classified = _classify_http_status(e.response.status_code)
            if isinstance(classified, (UpstreamAuthError, UpstreamRateLimited)):
                raise classified from e
            last_err = classified
            last_cause = e
        except Exception as e:
            last_err = e
            last_cause = e
        if attempt < attempts - 1:
            log(f"Stream retry {attempt+1}/{attempts}: {last_err}")
            time.sleep(CONFIG["retry_delay_sec"])
    if isinstance(last_err, UpstreamError):
        raise last_err from last_cause
    raise UpstreamError(str(last_err)) from last_err
