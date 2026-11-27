"""Dynamic Gemini Web model catalog discovery, parsing, resolution, and cache."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .session import SessionInfo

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

    if len(status) > 14 and status[14] is not None and status[14] != 1000:
        raise CatalogError(f"account cannot select models (status={status[14]})")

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
        base_slug = _slug(display or category)
        base = _gemini_prefixed(base_slug) if base_slug else _gemini_prefixed(model_id.lower())
        base_names.append(base)
        counts[base] = counts.get(base, 0) + 1

    models: list[CatalogModel] = []
    for (model_id, category, display, number), base in zip(raw_entries, base_names):
        if counts[base] > 1:
            canonical = f"{base}-{model_id[:8].lower()}"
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
