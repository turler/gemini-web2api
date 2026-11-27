"""Temporary parallel stub for gemini_web2api.catalog (removed in Phase 3 after s1 merges).

Matches the Frozen Interface in docs/superpowers/plans/2026-11-27-dynamic-model-catalog.md.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import threading
import time
from urllib.parse import urlencode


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
    def __init__(self, message: str, *, unavailable: bool = False) -> None:
        super().__init__(message)
        self.unavailable = bool(unavailable)


class CatalogError(RuntimeError):
    session_rejected: bool = False


class CatalogSessionError(CatalogError):
    session_rejected: bool = True


@dataclass(frozen=True)
class Route:
    model: CatalogModel
    thinking: int


_SLUG_RE = re.compile(r"[^a-z0-9.]+")
_VERSION_RE = re.compile(r"\b(\d+(?:\.\d+)*)\b")


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", (text or "").strip().lower()).strip("-.")


def _gemini_prefixed(s: str) -> str:
    if not s:
        return ""
    if s == "gemini" or s.startswith("gemini-"):
        return s
    return f"gemini-{s}"


def _first_string(val) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        for item in val:
            found = _first_string(item)
            if found:
                return found
    return ""


def _int_set(val) -> set[int]:
    if not isinstance(val, list):
        return set()
    return {x for x in val if isinstance(x, int) and not isinstance(x, bool)}


def _account_capacity(tiers: set[int], caps: set[int]) -> tuple[int, int]:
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


def _collect_records(obj, out: list) -> None:
    if not isinstance(obj, list):
        return
    if len(obj) >= 2 and obj[0] in ("wrb.fr", "er") and obj[1] == "otAQ7b":
        out.append(obj)
        return
    for item in obj:
        if isinstance(item, list):
            _collect_records(item, out)


def _decode_frames(body: str) -> list:
    text = (body or "").lstrip()
    if text.startswith(")]}'"):
        text = text[4:].lstrip()
    frames = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.isdigit():
            continue
        try:
            frames.append(json.loads(s))
        except json.JSONDecodeError:
            continue
    return frames


def parse_catalog(body: str) -> tuple[list[CatalogModel], list[str]]:
    frames = _decode_frames(body)
    records: list = []
    for frame in frames:
        _collect_records(frame, records)
    if not records:
        raise CatalogError("otAQ7b response missing model discovery record")

    status = None
    for rec in records:
        if len(rec) > 5 and isinstance(rec[5], list) and rec[5]:
            code = rec[5][0]
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                raise CatalogSessionError(f"otAQ7b rejected session (code={code})")
        if rec[0] == "er":
            raise CatalogSessionError("otAQ7b rejected session (er record)")
        if len(rec) >= 3 and isinstance(rec[2], str):
            try:
                parsed = json.loads(rec[2])
            except json.JSONDecodeError as e:
                raise CatalogError("otAQ7b payload is not valid JSON") from e
            if isinstance(parsed, list) and parsed:
                status = parsed
                break

    if not isinstance(status, list) or not status:
        raise CatalogError("otAQ7b status list missing or malformed")

    if len(status) > 14 and status[14] is not None and status[14] != 1000:
        raise CatalogError(f"account cannot select models (status={status[14]})")

    if len(status) <= 15 or not isinstance(status[15], list):
        raise CatalogError("otAQ7b status[15] model entries missing")

    tiers = _int_set(status[16] if len(status) > 16 else None)
    caps = _int_set(status[17] if len(status) > 17 else None)
    capacity, capacity_field = _account_capacity(tiers, caps)

    skipped: list[str] = []
    seen_ids: set[str] = set()
    raw_entries: list[tuple[str, str, str, int]] = []

    for idx, entry in enumerate(status[15]):
        if not isinstance(entry, list) or not entry:
            skipped.append(f"entry #{idx}: malformed entry")
            continue
        model_id = _first_string(entry[0])
        if not model_id:
            skipped.append(f"entry #{idx}: missing model id")
            continue
        id_key = model_id.lower()
        if id_key in seen_ids:
            skipped.append(f"entry {model_id}: duplicate model id")
            continue
        seen_ids.add(id_key)

        cat = _first_string(entry[1] if len(entry) > 1 else None) or _first_string(
            entry[10] if len(entry) > 10 else None
        )
        disp = (
            _first_string(entry[11] if len(entry) > 11 else None)
            or _first_string(entry[19] if len(entry) > 19 else None)
            or _first_string(entry[1] if len(entry) > 1 else None)
        )
        if not cat and not disp:
            skipped.append(f"entry {model_id}: missing category and display")
            continue

        num_raw = None
        if len(entry) > 17 and entry[17] is not None:
            num_raw = entry[17]
        elif len(entry) > 9 and entry[9] is not None:
            num_raw = entry[9]
        else:
            num_raw = 1
        if not isinstance(num_raw, int) or isinstance(num_raw, bool) or num_raw <= 0:
            skipped.append(f"entry {model_id}: invalid model number")
            continue

        raw_entries.append((model_id, cat, disp, num_raw))

    if not raw_entries:
        raise CatalogError("otAQ7b returned no valid models")

    base_names: list[str] = []
    counts: dict[str, int] = {}
    for model_id, cat, disp, _num in raw_entries:
        base = _gemini_prefixed(_slug(disp or cat)) or f"gemini-{model_id[:8].lower()}"
        base_names.append(base)
        counts[base] = counts.get(base, 0) + 1

    models: list[CatalogModel] = []
    for (model_id, cat, disp, num), base in zip(raw_entries, base_names):
        canonical = f"{base}-{model_id[:8].lower()}" if counts[base] > 1 else base
        candidates: list[str] = [model_id.lower()]
        if cat:
            cat_slug = _slug(cat)
            candidates.extend([cat.lower(), cat_slug, _gemini_prefixed(cat_slug)])
        if disp:
            disp_slug = _slug(disp)
            candidates.extend([disp.lower(), disp_slug, _gemini_prefixed(disp_slug)])
            m_ver = _VERSION_RE.search(disp)
            if m_ver and cat:
                cat_slug = _slug(cat)
                if cat_slug:
                    candidates.append(f"gemini-{m_ver.group(1)}-{cat_slug}")

        seen_aliases: set[str] = {canonical.lower()}
        aliases: list[str] = []
        for c in candidates:
            c_norm = (c or "").strip().lower()
            if c_norm and c_norm not in seen_aliases:
                seen_aliases.add(c_norm)
                aliases.append(c_norm)

        models.append(
            CatalogModel(
                name=canonical,
                model_id=model_id,
                number=num,
                capacity=capacity,
                capacity_field=capacity_field,
                display=disp,
                category=cat,
                aliases=tuple(aliases),
            )
        )

    return models, skipped


def fetch_catalog(sinfo, *, http_post=None) -> tuple[list[CatalogModel], list[str]]:
    if http_post is None:
        raise CatalogError("otAQ7b http_post not configured in temporary stub")
    u = getattr(getattr(sinfo, "account", None), "u_index", 0) or 0
    prefix = f"/u/{u}" if u > 0 else ""
    source_path = f"{prefix}/app"
    params = [
        ("rpcids", "otAQ7b"),
        ("hl", "en"),
        ("_reqid", "12345"),
        ("rt", "c"),
        ("source-path", source_path),
        ("bl", getattr(sinfo, "bl", "")),
    ]
    sid = getattr(sinfo, "sid", None)
    if sid:
        params.append(("f.sid", sid))
    url = f"https://gemini.google.com{prefix}/_/BardChatUi/data/batchexecute?{urlencode(params)}"
    body = urlencode({"f.req": '[[["otAQ7b","[]",null,"generic"]]]', "at": getattr(sinfo, "xsrf", "")})
    gen_id = getattr(sinfo, "gen_id", "00000000-0000-4000-8000-000000000000")
    jspb = [None] * 17
    jspb[0] = 1
    jspb[8] = [4, 5, 6, 8]
    jspb[16] = gen_id
    headers = {
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "Origin": "https://gemini.google.com",
        "Referer": f"https://gemini.google.com{source_path}",
        "X-Same-Domain": "1",
        "Cookie": getattr(sinfo, "cookie_header", ""),
        "x-goog-ext-525001261-jspb": json.dumps(jspb, separators=(",", ":")),
        "x-goog-ext-73010989-jspb": "[0]",
    }
    if u > 0:
        headers["X-Goog-AuthUser"] = str(u)
    try:
        status, text = http_post(url, headers, body)
    except CatalogError:
        raise
    except Exception as exc:
        raise CatalogError(f"otAQ7b request failed: {type(exc).__name__}") from None
    if status in (401, 403):
        raise CatalogSessionError(f"otAQ7b HTTP {status}")
    if status >= 400:
        raise CatalogError(f"otAQ7b HTTP {status}")
    return parse_catalog(text)


def resolve(requested: str, models: list[CatalogModel]) -> CatalogModel:
    if not models:
        raise ModelSelectionError("no Gemini models are currently available", unavailable=True)
    key = (requested or "").strip().lower()
    direct = [m for m in models if m.name.lower() == key or m.model_id.lower() == key]
    if len(direct) == 1:
        return direct[0]
    if len(direct) > 1:
        names = ", ".join(m.name for m in direct)
        raise ModelSelectionError(f"ambiguous model {requested!r}; matches: {names}", unavailable=False)

    alias_hits = [m for m in models if any(a.lower() == key for a in m.aliases)]
    if len(alias_hits) == 1:
        return alias_hits[0]
    if len(alias_hits) > 1:
        names = ", ".join(m.name for m in alias_hits)
        raise ModelSelectionError(f"ambiguous model {requested!r}; matches: {names}", unavailable=False)

    available = ", ".join(m.name for m in models)
    msg = f"unsupported model {requested!r}; available models: {available}"
    if any(m.name == "gemini-auto" for m in models):
        msg += ". Use 'gemini-auto' (optionally with reasoning_effort) for automatic selection."
    raise ModelSelectionError(msg, unavailable=False)


_THINKING_MAP = {
    "": 1,
    "none": 1,
    "minimal": 1,
    "low": 1,
    "medium": 4,
    "high": 2,
    "xhigh": 2,
}


def parse_thinking(effort: str | None) -> int:
    if effort is None:
        return 1
    if not isinstance(effort, str):
        raise ValueError(
            f"unsupported reasoning_effort: {effort!r} (expected low, medium, high, none, minimal, or xhigh)"
        )
    key = effort.strip().lower()
    if key in _THINKING_MAP:
        return _THINKING_MAP[key]
    raise ValueError(
        f"unsupported reasoning_effort: {effort!r} (expected low, medium, high, none, minimal, or xhigh)"
    )


class AccountCatalogs:
    def __init__(self, *, http_post=None, clock=time.monotonic, ttl_sec: float = 900.0):
        self._http_post = http_post
        self._clock = clock
        self._ttl_sec = float(ttl_sec)
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}

    def refresh(self, email: str, sinfo) -> list[CatalogModel]:
        with self._lock:
            entry = self._entries.setdefault(
                email,
                {"models": [], "fetched_at": None, "last_error": None, "sinfo": sinfo},
            )
            entry["sinfo"] = sinfo
        try:
            models, _skipped = fetch_catalog(sinfo, http_post=self._http_post)
        except Exception as e:
            err_msg = f"{type(e).__name__}: {e}"
            with self._lock:
                entry = self._entries.setdefault(
                    email,
                    {"models": [], "fetched_at": None, "last_error": None, "sinfo": sinfo},
                )
                entry["last_error"] = err_msg
            raise
        now = self._clock()
        with self._lock:
            entry = self._entries.setdefault(
                email,
                {"models": [], "fetched_at": None, "last_error": None, "sinfo": sinfo},
            )
            entry["models"] = list(models)
            entry["fetched_at"] = now
            entry["last_error"] = None
            entry["sinfo"] = sinfo
            return list(models)

    def models(self, email: str) -> list[CatalogModel]:
        with self._lock:
            entry = self._entries.get(email)
            if entry is None:
                return []
            fetched_at = entry["fetched_at"]
            sinfo = entry["sinfo"]
            stale = fetched_at is None or (self._clock() - fetched_at) >= self._ttl_sec
            cached = list(entry["models"])
        if stale and sinfo is not None:
            try:
                return self.refresh(email, sinfo)
            except Exception:
                with self._lock:
                    cur = self._entries.get(email)
                    return list(cur["models"]) if cur is not None else cached
        return cached

    def union(self) -> list[CatalogModel]:
        with self._lock:
            entries = list(self._entries.values())
            seen: set[str] = set()
            result: list[CatalogModel] = []
            for entry in entries:
                for m in entry["models"]:
                    if m.name not in seen:
                        seen.add(m.name)
                        result.append(m)
            return result

    def snapshot(self) -> dict[str, dict]:
        now = self._clock()
        with self._lock:
            out: dict[str, dict] = {}
            for email, entry in self._entries.items():
                fetched_at = entry["fetched_at"]
                age = round(max(0.0, now - fetched_at), 1) if fetched_at is not None else None
                out[email] = {
                    "count": len(entry["models"]),
                    "age": age,
                    "last_error": entry["last_error"],
                }
            return out
