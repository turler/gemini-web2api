"""Go-style tool bridge: prompt builder, history renderers, lenient parser, and retry loop."""
from __future__ import annotations

import base64
import binascii
import json
import re
import uuid

from .tools import _image_from_part

MAX_ATTEMPTS = 3

_AUTOLINK_RE = re.compile(
    r'\[(https?:(?:\\/|/)[^\]\s"]+)\]\((https?:(?:\\/|/)[^)\s"]+)\)'
)
_CODE_FENCE_OPEN_RE = re.compile(r"^```(?:json|JSON)?[ \t]*\r?\n?")
_TOOL_CALLS_KEY_RE = re.compile(r'"tool_calls"\s*:')
_OUTER_BRIDGE_OBJ_RE = re.compile(r'\{\s*"(?:tool_calls|content)"\s*:')
_BRIDGE_KEYS = frozenset(("tool_calls", "content"))
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


class InvalidToolCall(Exception):
    """Raised when Gemini fails to return a valid tool call after MAX_ATTEMPTS."""


def _compact_json(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def normalize_tools(tools: list | None) -> list[dict]:
    """Normalize OpenAI Chat and Responses flat tool specs to [{name, description, parameters}]."""
    if not tools:
        return []
    result: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
            raw_name = fn.get("name") if fn.get("name") is not None else tool.get("name")
            raw_desc = fn.get("description") if fn.get("description") is not None else tool.get("description", "")
            raw_params = fn.get("parameters") if fn.get("parameters") is not None else tool.get("parameters")
        else:
            raw_name = tool.get("name")
            raw_desc = tool.get("description", "")
            raw_params = tool.get("parameters")

        name = str(raw_name).strip() if raw_name is not None else ""
        if not name:
            continue
        description = "" if raw_desc is None else str(raw_desc)
        parameters = {} if raw_params is None else raw_params
        result.append({
            "name": name,
            "description": description,
            "parameters": parameters,
        })
    return result


def forced_tool_name(tool_choice) -> str:
    """Return forced function name, or empty string unless forced."""
    if isinstance(tool_choice, dict):
        fn = tool_choice.get("function")
        if isinstance(fn, dict) and fn.get("name"):
            return str(fn["name"]).strip()
        if tool_choice.get("name"):
            return str(tool_choice["name"]).strip()
    return ""


def tool_choice_mode(tool_choice) -> str:
    """Return one of: 'none' | 'auto' | 'required' | 'function'."""
    if tool_choice is None:
        return "auto"
    if isinstance(tool_choice, str):
        val = tool_choice.strip().lower()
        if val in ("none", "auto", "required"):
            return val
        return "auto"
    if isinstance(tool_choice, dict):
        if forced_tool_name(tool_choice):
            return "function"
        ctype = str(tool_choice.get("type", "")).strip().lower()
        if ctype in ("none", "auto", "required"):
            return ctype
    return "auto"


def _extract_content_and_images(content, images: list) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                if part:
                    text_parts.append(part)
            elif isinstance(part, dict):
                ptype = part.get("type")
                if ptype in ("text", "input_text", "output_text"):
                    text = part.get("text", "")
                    if text:
                        text_parts.append(str(text))
                else:
                    img = _image_from_part(part)
                    if img:
                        images.append(img)
                        text_parts.append("[Image attached]")
        return " ".join(text_parts)
    return str(content)


def render_history(messages: list) -> tuple[str, list]:
    """Render OpenAI/Responses messages in Go format -> (history_text, images)."""
    lines: list[str] = []
    images: list = []

    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "user")).strip().lower()
        text = _extract_content_and_images(msg.get("content"), images)

        if role in ("system", "developer"):
            if text:
                lines.append(f"System: {text}")
        elif role == "assistant":
            parts: list[str] = []
            if text:
                parts.append(text)
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                tc_name = str(fn.get("name") or tc.get("name") or "").strip()
                tc_id = str(tc.get("id") or tc.get("call_id") or "").strip()
                raw_args = fn.get("arguments")
                if raw_args is None:
                    args_str = "{}"
                elif isinstance(raw_args, str):
                    args_str = raw_args
                else:
                    args_str = _compact_json(raw_args)
                parts.append(f"[Call Tool: {tc_name} with ID {tc_id} and Input: {args_str}]")
            if parts:
                lines.append("Model: " + "\n".join(parts))
        elif role == "tool":
            tc_id = str(msg.get("tool_call_id") or msg.get("call_id") or "").strip()
            lines.append(f"User: [Tool Result for ID {tc_id}]: {text}")
        else:
            if text:
                lines.append(f"User: {text}")

    return "\n".join(lines), images


def build_prompt(tools: list[dict], mode: str, forced: str, history: str) -> str:
    """Build verbatim Go tool-bridge prompt."""
    parts = [
        "Task: write the next message of a software agent, as JSON only.\n\n",
        "The agent is a program running on the user's own computer. The program, not you, executes the functions listed below and sends their results back. "
        "Your only job is to read the function list and the conversation, then write the agent's next message as ONE JSON object. You are not asked to run anything yourself.\n\n",
        "Output exactly one of these shapes inside a single ```json code fence, with no text outside the fence:\n",
        '{"tool_calls":[{"name":"<function_name>","arguments":{"<parameter>":<value>}}]}\n',
        '{"content":"<reply text to show the user>"}\n\n',
        "Rules:\n",
        '- Choose "tool_calls" when calling one or more of the functions would help with the latest user message or continue the task; otherwise choose "content".\n',
        "- Use only function names listed below.\n",
        "- arguments must be a JSON object that sets every required parameter of the function's parameters schema.\n",
        '- Escape newlines and double quotes inside JSON strings as \\n and \\".\n',
        "- Earlier calls appear in the conversation as [Call Tool: ...] and their results as [Tool Result for ID ...]; use those results instead of repeating a call.\n",
    ]
    if mode == "function" and forced:
        parts.append(f"- You must return exactly one tool call with name: {forced}\n")
    elif mode == "required":
        parts.append("- You must return at least one tool call.\n")

    parts.append("\nFunctions available to the agent:\n")
    for tool in tools:
        name = tool.get("name", "")
        desc = tool.get("description", "")
        params = tool.get("parameters")
        if params is None:
            params = {}
        parts.append(f"- name: {name} | description: {desc} | parameters: {_compact_json(params)}\n")

    parts.append("\nConversation so far:\n")
    parts.append(history)
    parts.append(
        "\n\n(End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, inside a single ```json code fence and nothing else."
    )
    return "".join(parts)


def google_tools(req: dict) -> tuple[list[dict], str, list[str]]:
    """Extract (tools filtered by allowedFunctionNames, mode, allowed) from a Google API request."""
    tool_config = req.get("toolConfig") if isinstance(req.get("toolConfig"), dict) else {}
    fc_config = (
        tool_config.get("functionCallingConfig")
        if isinstance(tool_config.get("functionCallingConfig"), dict)
        else {}
    )
    raw_mode = str(fc_config.get("mode") or "AUTO").strip().upper()
    raw_allowed = fc_config.get("allowedFunctionNames") or []
    allowed = [str(n).strip() for n in raw_allowed if isinstance(n, str) and n.strip()]

    tools: list[dict] = []
    for group in req.get("tools") or []:
        if not isinstance(group, dict):
            continue
        for fn in group.get("functionDeclarations") or []:
            if not isinstance(fn, dict):
                continue
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            raw_desc = fn.get("description")
            desc = "" if raw_desc is None else str(raw_desc)
            raw_params = fn.get("parameters")
            if raw_params is None:
                raw_params = fn.get("parametersJsonSchema")
            params = {} if raw_params is None else raw_params
            tools.append({
                "name": name,
                "description": desc,
                "parameters": params,
            })

    if allowed:
        allowed_set = set(allowed)
        tools = [t for t in tools if t["name"] in allowed_set]

    if raw_mode == "NONE":
        mode = "none"
    elif raw_mode == "ANY":
        mode = "function" if len(allowed) == 1 else "required"
    else:
        mode = "auto"

    return tools, mode, allowed


def render_google_history(req: dict) -> tuple[str, list]:
    """Render Google systemInstruction and contents in Go bridge format -> (history_text, images)."""
    lines: list[str] = []
    images: list = []

    sys_inst = req.get("systemInstruction")
    if isinstance(sys_inst, dict):
        sys_parts = sys_inst.get("parts") or []
        sys_text = " ".join(
            str(p["text"]) for p in sys_parts if isinstance(p, dict) and p.get("text")
        )
        if sys_text:
            lines.append(f"System: {sys_text}")

    for content in req.get("contents") or []:
        if not isinstance(content, dict):
            continue
        role = str(content.get("role") or "user").strip().lower()
        msg_parts: list[str] = []
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("text"):
                msg_parts.append(str(part["text"]))
            elif isinstance(part.get("inlineData"), dict):
                data = part["inlineData"]
                try:
                    raw_bytes = base64.b64decode(data["data"], validate=True)
                    images.append((raw_bytes, data.get("mimeType", "image/png")))
                    msg_parts.append("[Image attached]")
                except (KeyError, ValueError, TypeError, binascii.Error):
                    pass
            elif isinstance(part.get("functionCall"), dict):
                fc = part["functionCall"]
                fc_name = str(fc.get("name") or "").strip()
                fc_args = fc.get("args")
                if fc_args is None:
                    args_str = "{}"
                elif isinstance(fc_args, str):
                    args_str = fc_args
                else:
                    args_str = _compact_json(fc_args)
                msg_parts.append(f"[Call Tool: {fc_name} with Input: {args_str}]")
            elif isinstance(part.get("functionResponse"), dict):
                fr = part["functionResponse"]
                fr_name = str(fr.get("name") or "").strip()
                fr_resp = fr.get("response")
                if fr_resp is None:
                    resp_str = "{}"
                elif isinstance(fr_resp, str):
                    resp_str = fr_resp
                else:
                    resp_str = _compact_json(fr_resp)
                msg_parts.append(f"[Tool Result for {fr_name}]: {resp_str}")
        if msg_parts:
            prefix = "Model: " if role == "model" else "User: "
            lines.append(prefix + "\n".join(msg_parts))

    return "\n".join(lines), images


def _strip_auto_linked_urls(text: str) -> str:
    def _replace(match: re.Match) -> str:
        label = match.group(1).replace(r"\/", "/")
        href = match.group(2).replace(r"\/", "/")
        return label if label == href else match.group(0)

    return _AUTOLINK_RE.sub(_replace, text)


def _strip_code_fence(text: str) -> str:
    trimmed = text.strip()
    if not trimmed.startswith("```"):
        return trimmed
    trimmed = _CODE_FENCE_OPEN_RE.sub("", trimmed, count=1)
    end = trimmed.rfind("```")
    if end >= 0:
        trimmed = trimmed[:end]
    return trimmed.strip()


def _escape_json_string_control_chars(text: str) -> str:
    out: list[str] = []
    in_string = False
    escaped = False
    n = len(text)
    for i, ch in enumerate(text):
        if not in_string:
            if ch == '"':
                in_string = True
            out.append(ch)
            continue

        if escaped:
            escaped = False
            out.append(ch)
            continue

        if ch == "\\":
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt in ('"', "\\", "/", "b", "f", "n", "r", "t"):
                escaped = True
                out.append(ch)
            elif (
                nxt == "u"
                and i + 5 < n
                and all(c in _HEX_DIGITS for c in text[i + 2 : i + 6])
            ):
                escaped = True
                out.append(ch)
            else:
                out.append("\\\\")
        elif ch == '"':
            in_string = False
            out.append(ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


def _extract_first_json_object(text: str) -> str:
    start = text.find("{")
    if start < 0:
        return ""
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return ""


def _extract_content_string(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return _compact_json(value)
    return str(value)


def _decode_bridge_payload(
    candidate: str, *, strict_keys: bool = False
) -> tuple[dict | None, str]:
    last_err = ""
    candidates = [candidate]
    repaired = _escape_json_string_control_chars(candidate)
    if repaired != candidate:
        candidates.append(repaired)

    for cand in candidates:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError as exc:
            last_err = str(exc)
            continue
        last_err = ""
        if not isinstance(data, dict):
            continue
        if strict_keys and not set(data.keys()).issubset(_BRIDGE_KEYS):
            continue
        if "tool_calls" in data:
            if isinstance(data["tool_calls"], list):
                return data, ""
            last_err = "tool_calls must be a JSON array"
            continue
        if "content" in data and data["content"] is not None:
            content_str = _extract_content_string(data["content"])
            if content_str.strip():
                return data, ""
    return None, last_err


def _normalize_arguments(raw) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        decoded = None
        for cand in (stripped, _escape_json_string_control_chars(stripped)):
            try:
                decoded = json.loads(cand)
                break
            except json.JSONDecodeError:
                continue
        if not isinstance(decoded, dict):
            raise ValueError("arguments must be a JSON object")
        return decoded
    raise ValueError("arguments must be a JSON object")


def _allows_explicit_null(schema) -> bool:
    """Recognize direct nullable types in the strict tool schema, not arbitrary JSON Schema."""
    if not isinstance(schema, dict):
        return False
    ptype = schema.get("type")
    if ptype != "null" and not (isinstance(ptype, list) and "null" in ptype):
        return False
    # Don't manufacture null when other constraints exclude it or need resolution.
    if any(key in schema for key in ("", "", "allOf", "anyOf", "oneOf", "not", "if")):
        return False
    if "enum" in schema and not (isinstance(schema["enum"], list) and None in schema["enum"]):
        return False
    return schema.get("const") is None


def _check_required_arguments(schema, args: dict, prefix: str = "") -> None:
    """Complete omitted strict-nullable fields while checking required arguments."""
    if not isinstance(schema, dict):
        return
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    required_set: set[str] = set()

    for key in required:
        if not isinstance(key, str) or not key:
            continue
        required_set.add(key)
        path = f"{prefix}.{key}" if prefix else key
        prop_schema = props.get(key)
        if key not in args or args[key] is None:
            if not _allows_explicit_null(prop_schema):
                raise ValueError(f'missing required argument "{path}"')
            args.setdefault(key, None)
            continue
        if isinstance(prop_schema, dict):
            val = args[key]
            if isinstance(val, dict):
                _check_required_arguments(prop_schema, val, path)
            elif prop_schema.get("required"):
                raise ValueError(f'argument "{path}" must be a JSON object')

    for key, prop_schema in props.items():
        if key in required_set or key not in args or args[key] is None:
            continue
        if isinstance(prop_schema, dict) and isinstance(args[key], dict):
            path = f"{prefix}.{key}" if prefix else key
            _check_required_arguments(prop_schema, args[key], path)


def parse_reply(text: str, tools: list[dict], forced: str) -> tuple[list[dict], str]:
    """Parse model output -> (calls, content); raises ValueError(reason) on malformed/unusable calls."""
    text = "" if text is None else str(text)
    text = _strip_auto_linked_urls(text)
    cleaned = _strip_code_fence(text)

    payload, err_detail = _decode_bridge_payload(cleaned)
    has_tool_calls_key = bool(_TOOL_CALLS_KEY_RE.search(cleaned))
    # Scan every '{': a valid non-bridge object is skipped past its end; a malformed
    # outer bridge candidate ('{' whose first key is tool_calls/content), or any
    # malformed object wrapping a "tool_calls" key, stops the scan so nothing inside
    # it (e.g. an unescaped nested tool_calls) is ever used. When the text has a
    # "tool_calls" key, the FIRST bridge-key candidate decides: accepted or error,
    # never a later (possibly nested/example) one.
    # A skipped non-bridge prefix object may be a string that closed early
    # ('{"a":"x "}, {"tool_calls":...}, "}'): its real end is a '}' after the
    # candidate, so such a candidate is rejected.
    skipped = False
    pos = cleaned.find("{") if payload is None else -1
    while pos >= 0:
        obj = _extract_first_json_object(cleaned[pos:])
        obj_err = "unterminated JSON object"
        if has_tool_calls_key and _OUTER_BRIDGE_OBJ_RE.match(cleaned, pos):
            if obj:
                payload, obj_err = _decode_bridge_payload(obj, strict_keys=True)
                obj_err = obj_err or "not a valid tool_calls/content object"
                stray = _TOOL_CALLS_KEY_RE.search(cleaned, 0, pos) or (
                    payload is not None
                    and "tool_calls" not in payload
                    and _TOOL_CALLS_KEY_RE.search(cleaned, pos + len(obj))
                ) or (skipped and "}" in cleaned[pos + len(obj):])
                if stray:
                    payload, obj_err = None, "JSON outside the bridge object"
            if payload is None:
                err_detail = err_detail or obj_err
            break
        if obj:
            payload, obj_err = _decode_bridge_payload(obj, strict_keys=True)
            if payload is not None:
                break
            if not obj_err:
                skipped = True
                pos = cleaned.find("{", pos + len(obj))
                continue
        # An unterminated object runs to the end, so it wraps any later "tool_calls".
        if (
            _OUTER_BRIDGE_OBJ_RE.match(cleaned, pos)
            or _TOOL_CALLS_KEY_RE.search(obj)
            or (has_tool_calls_key and not obj)
        ):
            err_detail = err_detail or obj_err
            break
        pos = cleaned.find("{", pos + 1)

    if payload is None:
        if has_tool_calls_key:
            detail = err_detail or "invalid JSON syntax"
            raise ValueError(f"the tool call is not valid JSON ({detail})")
        return [], text.strip()

    content_str = _extract_content_string(payload.get("content"))
    raw_calls = payload.get("tool_calls")
    if isinstance(raw_calls, list) and (len(raw_calls) > 0 or not content_str.strip()):
        tool_map = {t["name"]: t for t in tools if isinstance(t, dict) and t.get("name")}
        valid_calls: list[dict] = []
        for tc in raw_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(tc.get("name") or fn.get("name") or "").strip()
            if not name or name not in tool_map:
                continue
            if forced and name != forced:
                continue

            raw_args = None
            for container in (tc, fn):
                if not container:
                    continue
                for key in ("arguments", "args", "parameters", "input"):
                    if key not in container:
                        continue
                    val = container[key]
                    if val is None:
                        continue
                    if isinstance(val, str) and not val.strip():
                        continue
                    raw_args = val
                    break
                if raw_args is not None:
                    break

            args_obj = _normalize_arguments(raw_args)
            _check_required_arguments(tool_map[name].get("parameters"), args_obj)
            valid_calls.append({
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": _compact_json(args_obj),
                },
            })

        if not valid_calls:
            raise ValueError("no tool call named one of the requested tools")
        return valid_calls, ""

    return [], content_str


def retry_suffix(reason: str) -> str:
    """Return exact Go retry explanation suffix to append to original prompt."""
    return (
        f"\n\nYour previous reply could not be used: {reason}. "
        "Reply again with one JSON object inside a single ```json code fence, "
        "exactly matching the output schema above, and set every required argument."
    )


def run_bridge(generate_once, prompt: str, tools, mode, forced) -> tuple[list[dict], str]:
    """Call generate_once(cur_prompt) up to MAX_ATTEMPTS; return (calls, content) or raise InvalidToolCall."""
    last_reason = "no tool call returned"
    cur_prompt = prompt

    for attempt in range(MAX_ATTEMPTS):
        if attempt > 0:
            cur_prompt = prompt + retry_suffix(last_reason)
        reply = generate_once(cur_prompt)
        try:
            calls, content = parse_reply(reply, tools, forced)
        except ValueError as exc:
            last_reason = str(exc)
            continue

        if calls:
            return calls, ""

        if mode == "function" and forced:
            last_reason = f'expected a tool call for "{forced}", got plain text'
            continue
        if mode in ("required", "function"):
            last_reason = "expected at least one tool call, got plain text"
            continue

        return [], content

    raise InvalidToolCall(
        f"gemini did not return a valid tool call after {MAX_ATTEMPTS} attempts: {last_reason}"
    )
