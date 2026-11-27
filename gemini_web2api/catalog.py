"""Dynamic Gemini Web model catalog discovery, parsing, resolution, and cache."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import random
import re
import threading
import time
from typing import TYPE_CHECKING, Callable
import urllib.error
import urllib.parse
import urllib.request

from . import gemini
from .config import CONFIG

if TYPE_CHECKING:
    from .session import SessionInfo

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_DEFAULT_TIMEOUT_SEC = 30
_SLUG_RE = re.compile(r"[^a-z0-9.]+")
_VERSION_RE = re.compile(r"\b\d+(?:\.\d+)*\b")
_THINKING_LEVELS: dict[str, int] = {
    "none": 1,
    "minimal": 1,
    "low": 1,
    "medium": 4,
    "high": 2,
    "xhigh": 2,
}


@dataclass(frozen=True)
class CatalogModel:
    name: str
    model_id: str
    number: int
    capacity: int
    capacity_field: int
    display: str
    category: str
    aliases: tuple[str, ...]


class ModelSelectionError(ValueError):
    """Raised when a requested model cannot be selected from the catalog."""

    def __init__(self, message: str, *, unavailable: bool = False) -> None:
        super().__init__(message)
        self.unavailable = unavailable


class CatalogError(RuntimeError):
    """Raised when otAQ7b catalog discovery fails or returns malformed data."""

    session_rejected: bool = False


class CatalogSessionError(CatalogError):
    """Raised when otAQ7b rejects the account session (auth/session invalid)."""

    session_rejected: bool = True


@dataclass(frozen=True)
class Route:
    model: CatalogModel
    thinking: int


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", text.strip().lower()).strip("-")


def _gemini_prefixed(slug_text: str) -> str:
    if not slug_text:
        return ""
    if slug_text == "gemini" or slug_text.startswith("gemini-"):
        return slug_text
    return f"gemini-{slug_text}"


def _decode_frames(body: str) -> list:
    text = body.lstrip()
    if text.startswith(")]}'"):
        text = text[4:]
    decoder = json.JSONDecoder()
    frames: list = []
    pos = 0
    length = len(text)
    while pos < length:
        while pos < length and text[pos] in " \t\r\n":
            pos += 1
        if pos >= length:
            break
        if text[pos].isdigit():
            nl = text.find("\n", pos)
            if nl != -1 and text[pos:nl].strip().isdigit():
                pos = nl + 1
                continue
        try:
            obj, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            nl = text.find("\n", pos)
            if nl == -1:
                break
            pos = nl + 1
            continue
        frames.append(obj)
        pos = end
    return frames


def _collect_records(node, out: list[list]) -> None:
    if not isinstance(node, list):
        return
    if len(node) >= 2 and node[0] in ("wrb.fr", "er") and node[1] == "otAQ7b":
        out.append(node)
        return
    for item in node:
        _collect_records(item, out)


def _extract_int_set(value) -> set[int]:
    if not isinstance(value, list):
        return set()
    return {v for v in value if isinstance(v, int) and not isinstance(v, bool)}


def _account_capacity(status: list) -> tuple[int, int]:
    tiers = _extract_int_set(status[16]) if len(status) > 16 else set()
    caps = _extract_int_set(status[17]) if len(status) > 17 else set()
    if 21 in tiers:
        return 1, 13
    if 22 in tiers:
        return 2, 13
    if 115 in caps:
        return 4, 12
    if 16 in tiers or 106 in caps:
        return 3, 12
    if 8 in tiers or 19 in caps:
        return 2, 12
    return 1, 12


def _first_string(val) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        for item in val:
            found = _first_string(item)
            if found:
                return found
    return ""


def _entry_str(entry: list, idx: int) -> str:
    if len(entry) > idx and isinstance(entry[idx], str):
        return entry[idx].strip()
    return ""


def _build_aliases(
    canonical: str,
    model_id: str,
    category: str,
    display: str,
) -> tuple[str, ...]:
    aliases: list[str] = []
    seen: set[str] = {canonical}

    def add(value: str) -> None:
        v = value.strip().lower()
        if v and v not in seen:
            seen.add(v)
            aliases.append(v)

    add(model_id)

    cat_slug = ""
    if category:
        add(category)
        cat_slug = _slug(category)
        add(cat_slug)
        add(_gemini_prefixed(cat_slug))

    if display:
        add(display)
        disp_slug = _slug(display)
        add(disp_slug)
        add(_gemini_prefixed(disp_slug))
        ver_m = _VERSION_RE.search(display)
        if ver_m and cat_slug:
            add(f"gemini-{ver_m.group(0)}-{cat_slug}")

    return tuple(aliases)


def parse_catalog(body: str) -> tuple[list[CatalogModel], list[str]]:
    """Parse a Gemini Web otAQ7b batchexecute response into CatalogModels and skip notes."""
    if not isinstance(body, str) or not body.strip():
        raise CatalogError("empty otAQ7b response")

    frames = _decode_frames(body)
    records: list[list] = []
    for frame in frames:
        _collect_records(frame, records)

    if not records:
        raise CatalogError("otAQ7b discovery record missing")

    for rec in records:
        if len(rec) > 5 and isinstance(rec[5], list) and rec[5]:
            code = rec[5][0]
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                raise CatalogSessionError(f"otAQ7b rejected session (code={code})")

    payload_str: str | None = None
    for rec in records:
        if rec[0] == "wrb.fr" and len(rec) > 2 and isinstance(rec[2], str):
            payload_str = rec[2]
            break

    if payload_str is None:
        raise CatalogError("otAQ7b discovery payload missing")

    try:
        status = json.loads(payload_str)
    except json.JSONDecodeError as exc:
        raise CatalogError("malformed otAQ7b status JSON") from exc

    if not isinstance(status, list) or not status:
        raise CatalogError("malformed otAQ7b status payload")

    if len(status) > 14 and status[14] is not None:
        status_code = status[14]
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            if status_code != 1000:
                raise CatalogError(f"account cannot select models (status={status_code})")
        else:
            raise CatalogError("account cannot select models (invalid status)")

    if len(status) <= 15 or not isinstance(status[15], list):
        raise CatalogError("otAQ7b missing model entries list")

    capacity, capacity_field = _account_capacity(status)

    raw_entries: list[tuple[str, str, str, int]] = []
    skipped: list[str] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(status[15]):
        if not isinstance(entry, list) or not entry:
            skipped.append(f"entry[{idx}]: malformed entry")
            continue

        model_id = _first_string(entry[0])
        if not model_id:
            skipped.append(f"entry[{idx}]: missing model id")
            continue

        id_key = model_id.lower()
        if id_key in seen_ids:
            skipped.append(f"entry {model_id}: duplicate model id")
            continue

        category = _entry_str(entry, 1) or _entry_str(entry, 10)
        display = _entry_str(entry, 11) or _entry_str(entry, 19) or _entry_str(entry, 1)
        if not category and not display:
            skipped.append(f"entry {model_id}: missing category and display")
            continue

        raw_num = None
        if len(entry) > 17 and entry[17] is not None:
            raw_num = entry[17]
        elif len(entry) > 9 and entry[9] is not None:
            raw_num = entry[9]

        if raw_num is None:
            number = 1
        elif isinstance(raw_num, int) and not isinstance(raw_num, bool) and raw_num > 0:
            number = raw_num
        else:
            skipped.append(f"entry {model_id}: invalid model number")
            continue

        seen_ids.add(id_key)
        raw_entries.append((model_id, category, display, number))

    if not raw_entries:
        raise CatalogError("otAQ7b returned no valid models")

    base_names: list[str] = []
    counts: dict[str, int] = {}
    for model_id, category, display, _number in raw_entries:
        base_slug = _slug(display) or _slug(category) or _slug(model_id)
        base = _gemini_prefixed(base_slug) if base_slug else _gemini_prefixed(model_id.lower())
        base_names.append(base)
        counts[base] = counts.get(base, 0) + 1

    models: list[CatalogModel] = []
    for (model_id, category, display, number), base in zip(raw_entries, base_names):
        if counts[base] > 1:
            suffix = _slug(model_id)[:8] or model_id[:8].lower()
            canonical = f"{base}-{suffix}"
        else:
            canonical = base
        aliases = _build_aliases(canonical, model_id, category, display)
        models.append(
            CatalogModel(
                name=canonical,
                model_id=model_id,
                number=number,
                capacity=capacity,
                capacity_field=capacity_field,
                display=display,
                category=category,
                aliases=aliases,
            )
        )

    return models, skipped


def resolve(requested: str, models: list[CatalogModel]) -> CatalogModel:
    """Resolve a requested model name, id, or alias against an account's catalog."""
    if not models:
        raise ModelSelectionError(
            "Gemini model catalog is unavailable (no models available)",
            unavailable=True,
        )

    key = (requested or "").strip().lower()

    direct = [m for m in models if m.name.lower() == key or m.model_id.lower() == key]
    if len(direct) == 1:
        return direct[0]
    if len(direct) > 1:
        candidates = ", ".join(m.name for m in direct)
        raise ModelSelectionError(
            f"ambiguous model {requested!r}; matches: {candidates}",
            unavailable=False,
        )

    aliased = [m for m in models if key in m.aliases]
    if len(aliased) == 1:
        return aliased[0]
    if len(aliased) > 1:
        candidates = ", ".join(m.name for m in aliased)
        raise ModelSelectionError(
            f"ambiguous model alias {requested!r}; matches: {candidates}",
            unavailable=False,
        )

    available = ", ".join(m.name for m in models)
    msg = f"unsupported model {requested!r}; available models: {available}"
    if any(m.name == "gemini-auto" for m in models):
        msg += ". Use 'gemini-auto' (optionally with reasoning_effort) for automatic selection."
    raise ModelSelectionError(msg, unavailable=False)


def parse_thinking(effort: str | None) -> int:
    """Map an OpenAI/Google thinking effort string to Gemini's numeric thinking level."""
    if effort is None:
        return 1
    if not isinstance(effort, str):
        raise ValueError(
            f"unsupported reasoning_effort: {effort!r} "
            "(expected low, medium, high, none, minimal, or xhigh)"
        )
    key = effort.strip().lower()
    if not key:
        return 1
    level = _THINKING_LEVELS.get(key)
    if level is None:
        raise ValueError(
            f"unsupported reasoning_effort: {effort!r} "
            "(expected low, medium, high, none, minimal, or xhigh)"
        )
    return level


def _default_http_post(url: str, headers: dict[str, str], body: str) -> tuple[int, str]:
    ctx = gemini._get_ssl_ctx()
    proxy = CONFIG.get("proxy")
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
                urllib.request.HTTPSHandler(context=ctx),
            )
            resp_ctx = opener.open(req, timeout=_DEFAULT_TIMEOUT_SEC)
        else:
            resp_ctx = urllib.request.urlopen(
                req, timeout=_DEFAULT_TIMEOUT_SEC, context=ctx
            )
        with resp_ctx as resp:
            final_url = resp.geturl() if hasattr(resp, "geturl") else ""
            if (
                isinstance(final_url, str)
                and urllib.parse.urlparse(final_url).hostname == "accounts.google.com"
            ):
                raise CatalogSessionError("otAQ7b redirected to accounts.google.com")
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise CatalogError("otAQ7b response exceeded 8 MiB limit")
            status = getattr(resp, "status", 200)
            return status, raw.decode("utf-8", errors="replace")
    except CatalogError:
        raise
    except urllib.error.HTTPError as exc:
        try:
            final_url = exc.geturl() if hasattr(exc, "geturl") else ""
            if (
                isinstance(final_url, str)
                and urllib.parse.urlparse(final_url).hostname == "accounts.google.com"
            ):
                raise CatalogSessionError("otAQ7b redirected to accounts.google.com") from None
            return exc.code, ""
        finally:
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CatalogError(f"otAQ7b request failed: {type(exc).__name__}") from None


def fetch_catalog(
    sinfo: SessionInfo,
    *,
    http_post: Callable[[str, dict[str, str], str], tuple[int, str]] | None = None,
) -> tuple[list[CatalogModel], list[str]]:
    """Fetch and parse an account's Gemini Web model catalog via RPC otAQ7b."""
    u = sinfo.account.u_index
    prefix = f"/u/{u}" if u > 0 else ""
    source_path = f"{prefix}/app"

    query_params: list[tuple[str, str]] = [
        ("rpcids", "otAQ7b"),
        ("hl", "en"),
        ("_reqid", str(random.randint(10000, 99999))),
        ("rt", "c"),
        ("source-path", source_path),
        ("bl", sinfo.bl),
    ]
    if sinfo.sid:
        query_params.append(("f.sid", sinfo.sid))

    url = (
        f"https://gemini.google.com{prefix}/_/BardChatUi/data/batchexecute?"
        f"{urllib.parse.urlencode(query_params)}"
    )

    ext_525: list = [None] * 17
    ext_525[0] = 1
    ext_525[8] = [4, 5, 6, 8]
    ext_525[16] = sinfo.gen_id

    headers: dict[str, str] = {
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "Origin": "https://gemini.google.com",
        "Referer": f"https://gemini.google.com{prefix}/app",
        "X-Same-Domain": "1",
        "User-Agent": _USER_AGENT,
        "x-goog-ext-525001261-jspb": json.dumps(ext_525, separators=(",", ":")),
        "x-goog-ext-73010989-jspb": "[0]",
    }
    if sinfo.cookie_header:
        headers["Cookie"] = sinfo.cookie_header
    if sinfo.sapisid:
        headers["Authorization"] = gemini.make_sapisidhash(sinfo.sapisid)
    if u > 0:
        headers["X-Goog-AuthUser"] = str(u)

    body = urllib.parse.urlencode(
        {
            "f.req": '[[["otAQ7b","[]",null,"generic"]]]',
            "at": sinfo.xsrf,
        }
    )

    post_fn = http_post or _default_http_post
    try:
        status, text = post_fn(url, headers, body)
    except CatalogError:
        raise
    except Exception as exc:
        raise CatalogError(f"otAQ7b request failed: {type(exc).__name__}") from None

    if status in (401, 403):
        raise CatalogSessionError(f"otAQ7b HTTP {status}")
    if status >= 400:
        raise CatalogError(f"otAQ7b HTTP {status}")

    return parse_catalog(text)


def _log_skipped(email: str, skipped: list[str]) -> None:
    if not skipped:
        return
    from . import gemini as _gemini

    n = len(skipped)
    noun = "entry" if n == 1 else "entries"
    notes = "; ".join(note.replace("\r", " ").replace("\n", " ") for note in skipped)
    msg = f"catalog {email}: skipped {n} {noun}: {notes}"
    if len(msg) > 300:
        msg = msg[:297] + "..."
    _gemini.log(msg)


@dataclass
class _AccountCatalogState:
    models: list[CatalogModel] = field(default_factory=list)
    fetched_at: float | None = None
    last_error: str | None = None
    sinfo: SessionInfo | None = None
    generation: int = 0
    in_flight: int = 0
    last_attempt_at: float | None = None


class AccountCatalogs:
    """Thread-safe per-account Gemini Web model catalog cache."""

    def __init__(
        self,
        *,
        http_post: Callable[[str, dict[str, str], str], tuple[int, str]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        ttl_sec: float = 900.0,
        retry_backoff_sec: float = 60.0,
    ) -> None:
        self._http_post = http_post
        self._clock = clock
        self._ttl_sec = float(ttl_sec)
        self._retry_backoff_sec = float(retry_backoff_sec)
        self._lock = threading.Lock()
        self._entries: dict[str, _AccountCatalogState] = {}

    def _fetch_and_apply(
        self,
        email: str,
        sinfo: SessionInfo,
        expected_gen: int,
        *,
        reraise: bool,
    ) -> list[CatalogModel]:
        models: list[CatalogModel] | None = None
        skipped: list[str] = []
        err_text: str | None = None
        exc_to_raise: Exception | None = None
        applied = False
        try:
            models, skipped = fetch_catalog(sinfo, http_post=self._http_post)
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {exc}"
            exc_to_raise = exc
        finally:
            now = self._clock()
            with self._lock:
                entry = self._entries.get(email)
                if entry is not None:
                    entry.in_flight = max(0, entry.in_flight - 1)
                    if entry.generation == expected_gen:
                        if exc_to_raise is None and models is not None:
                            entry.models = list(models)
                            entry.fetched_at = now
                            entry.last_error = None
                            entry.last_attempt_at = now
                            applied = True
                        elif err_text is not None:
                            entry.last_error = err_text
                            entry.last_attempt_at = now
                    result = list(entry.models)
                else:
                    result = []

        if applied and skipped:
            _log_skipped(email, skipped)
        if exc_to_raise is not None and reraise:
            raise exc_to_raise
        return result

    def refresh(self, email: str, sinfo: SessionInfo) -> list[CatalogModel]:
        with self._lock:
            entry = self._entries.get(email)
            if entry is None:
                entry = _AccountCatalogState()
                self._entries[email] = entry
            entry.sinfo = sinfo
            entry.generation += 1
            expected_gen = entry.generation
            entry.in_flight += 1

        return self._fetch_and_apply(email, sinfo, expected_gen, reraise=True)

    def models(self, email: str) -> list[CatalogModel]:
        refresh_sinfo: SessionInfo | None = None
        expected_gen = 0
        with self._lock:
            entry = self._entries.get(email)
            if entry is None:
                return []
            now = self._clock()
            is_stale = (
                entry.fetched_at is None
                or (now - entry.fetched_at) >= self._ttl_sec
            )
            in_backoff = (
                entry.last_error is not None
                and entry.last_attempt_at is not None
                and (now - entry.last_attempt_at) < self._retry_backoff_sec
            )
            if (
                is_stale
                and entry.sinfo is not None
                and entry.in_flight == 0
                and not in_backoff
            ):
                refresh_sinfo = entry.sinfo
                expected_gen = entry.generation
                entry.in_flight += 1
            else:
                return list(entry.models)

        return self._fetch_and_apply(email, refresh_sinfo, expected_gen, reraise=False)

    def union(self) -> list[CatalogModel]:
        with self._lock:
            result: list[CatalogModel] = []
            seen: set[str] = set()
            for entry in self._entries.values():
                for model in entry.models:
                    if model.name not in seen:
                        seen.add(model.name)
                        result.append(model)
            return result

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            now = self._clock()
            out: dict[str, dict] = {}
            for email, entry in self._entries.items():
                age = (
                    round(max(0.0, now - entry.fetched_at), 1)
                    if entry.fetched_at is not None
                    else None
                )
                out[email] = {
                    "count": len(entry.models),
                    "age": age,
                    "last_error": entry.last_error,
                }
            return out
