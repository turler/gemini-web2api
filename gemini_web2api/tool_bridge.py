# TEMPORARY S2 STUB (D1) — replaced by S1's real gemini_web2api/tool_bridge.py on Phase 2 merge
"""Temporary D1 stub for gemini_web2api.tool_bridge matching the frozen interface."""
import base64
import binascii
import json
import re
import uuid

from .tools import _image_from_part

MAX_ATTEMPTS = 3


class InvalidToolCall(Exception):
    """Raised when all MAX_ATTEMPTS fail."""


def normalize_tools(tools: list | None) -> list[dict]:
    if not tools or not isinstance(tools, list):
        return []
    out = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = (fn.get("name") or tool.get("name") or "").strip()
        if not name:
            continue
        desc = fn.get("description") if fn.get("description") is not None else tool.get("description", "")
        params = fn.get("parameters")
        if params is None:
            params = tool.get("parameters", {})
        if not isinstance(params, dict):
            params = {}
        out.append({
            "name": name,
            "description": str(desc or ""),
            "parameters": params,
        })
    return out


def tool_choice_mode(tool_choice) -> str:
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
        mode = str(tool_choice.get("type") or "").strip().lower()
        if mode in ("none", "auto", "required"):
            return mode
    return "auto"


def forced_tool_name(tool_choice) -> str:
    if not isinstance(tool_choice, dict):
        return ""
    fn = tool_choice.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"].strip():
        return fn["name"].strip()
    if isinstance(tool_choice.get("name"), str) and tool_choice["name"].strip():
        return tool_choice["name"].strip()
    return ""


def _extract_content_text_and_images(content, images: list) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("text", "input_text", "output_text"):
                text_parts.append(str(part.get("text", "")))
            else:
                img = _image_from_part(part)
                if img:
                    images.append(img)
                    text_parts.append("[Image attached]")
        return " ".join(p for p in text_parts if p)
    return str(content)


def render_history(messages: list) -> tuple[str, list]:
    lines = []
    images = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = (msg.get("role") or "user").lower()
        text = _extract_content_text_and_images(msg.get("content"), images)
        if role in ("system", "developer"):
            if text:
                lines.append(f"System: {text}")
        elif role == "assistant":
            parts = []
            if text:
                parts.append(text)
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tc_name = fn.get("name", "")
                tc_id = tc.get("id", "")
                tc_args = fn.get("arguments", "{}")
                if not isinstance(tc_args, str):
                    tc_args = json.dumps(tc_args, separators=(",", ":"), ensure_ascii=False)
                parts.append(f"[Call Tool: {tc_name} with ID {tc_id} and Input: {tc_args}]")
            if parts:
                lines.append("Model: " + "\n".join(parts))
        elif role == "tool":
            tc_id = msg.get("tool_call_id", "")
            lines.append(f"User: [Tool Result for ID {tc_id}]: {text}")
        else:
            if text:
                lines.append(f"User: {text}")
    return "\n".join(lines), images


def build_prompt(tools: list[dict], mode: str, forced: str, history: str) -> str:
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
    if mode == "required":
        parts.append("- You must return at least one tool call.\n")
    elif mode == "function" and forced:
        parts.append(f"- You must return exactly one tool call with name: {forced}\n")

    parts.append("\nFunctions available to the agent:\n")
    for t in tools:
        schema = json.dumps(t.get("parameters", {}), separators=(",", ":"), ensure_ascii=False)
        parts.append(f"- name: {t['name']} | description: {t.get('description', '')} | parameters: {schema}\n")

    parts.append(f"\nConversation so far:\n{history}\n\n")
    parts.append(
        "(End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, "
        "inside a single ```json code fence and nothing else."
    )
    return "".join(parts)


_AUTOLINK_RE = re.compile(r'\[(https?:(?:\\/|/)[^\]\s"]+)\]\((https?:(?:\\/|/)[^)\s"]+)\)')


def _strip_auto_linked_urls(text: str) -> str:
    def _repl(m):
        label = m.group(1).replace(r"\/", "/")
        href = m.group(2).replace(r"\/", "/")
        return label if label == href else m.group(0)

    return _AUTOLINK_RE.sub(_repl, text)


def _strip_code_fence(text: str) -> str:
    t = text.strip()
    if not t.startswith("```"):
        return t
    t = re.sub(r"^```(?:json|JSON)?[ \t]*\r?\n?", "", t, count=1)
    idx = t.rfind("```")
    if idx >= 0:
        t = t[:idx]
    return t.strip()


def _escape_json_string_control_chars(text: str) -> str:
    out = []
    in_str = False
    escaped = False
    n = len(text)
    for i, ch in enumerate(text):
        if not in_str:
            if ch == '"':
                in_str = True
            out.append(ch)
            continue
        if escaped:
            escaped = False
            out.append(ch)
            continue
        if ch == "\\":
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt in '"\\/bfnrt':
                escaped = True
                out.append(ch)
            elif nxt == "u" and i + 5 < n and all(c in "0123456789abcdefABCDEF" for c in text[i + 2:i + 6]):
                escaped = True
                out.append(ch)
            else:
                out.append("\\\\")
        elif ch == '"':
            in_str = False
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
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return ""


def _decode_bridge_payload(candidate: str) -> tuple[dict | None, str]:
    last_err = ""
    for cand in (candidate, _escape_json_string_control_chars(candidate)):
        try:
            obj = json.loads(cand)
        except Exception as e:
            last_err = str(e)
            continue
        if isinstance(obj, dict):
            has_calls = "tool_calls" in obj and isinstance(obj["tool_calls"], list)
            content = obj.get("content")
            has_content = content is not None and (
                (isinstance(content, str) and bool(content.strip()))
                or isinstance(content, (dict, list))
                or (not isinstance(content, str) and bool(str(content).strip()))
            )
            if has_calls or has_content:
                return obj, ""
    return None, last_err


def _normalize_arguments(raw) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        for cand in (raw, _escape_json_string_control_chars(raw)):
            try:
                parsed = json.loads(cand)
                if isinstance(parsed, dict):
                    return parsed
                raise ValueError("arguments must be a JSON object")
            except ValueError as e:
                if str(e) == "arguments must be a JSON object":
                    raise
                continue
        raise ValueError("arguments must be a JSON object")
    if isinstance(raw, dict):
        return raw
    raise ValueError("arguments must be a JSON object")


def _check_required_arguments(schema, args: dict, prefix: str = "") -> None:
    if not isinstance(schema, dict):
        return
    required = schema.get("required")
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    if isinstance(required, list):
        for key in required:
            if not isinstance(key, str):
                continue
            path = f"{prefix}.{key}" if prefix else key
            if key not in args or args[key] is None:
                raise ValueError(f'missing required argument "{path}"')
            sub_schema = props.get(key)
            if isinstance(sub_schema, dict) and sub_schema.get("type") == "object":
                if not isinstance(args[key], dict):
                    raise ValueError(f'argument "{path}" must be a JSON object')
                _check_required_arguments(sub_schema, args[key], path)
    for key, sub_schema in props.items():
        if key in args and isinstance(args[key], dict) and isinstance(sub_schema, dict):
            path = f"{prefix}.{key}" if prefix else key
            _check_required_arguments(sub_schema, args[key], path)


def parse_reply(text: str, tools: list[dict], forced: str) -> tuple[list[dict], str]:
    text = _strip_auto_linked_urls(text or "")
    cleaned = _strip_code_fence(text)
    payload, last_err = _decode_bridge_payload(cleaned)
    if payload is None:
        idx = cleaned.find("{")
        while idx >= 0 and payload is None:
            obj_str = _extract_first_json_object(cleaned[idx:])
            if obj_str:
                payload, err = _decode_bridge_payload(obj_str)
                if err and not last_err:
                    last_err = err
            idx = cleaned.find("{", idx + 1)

    if payload is None:
        if re.search(r'"tool_calls"\s*:', cleaned):
            raise ValueError(f"the tool call is not valid JSON ({last_err or 'malformed JSON'})")
        return [], text.strip()

    tool_map = {t["name"]: t for t in tools if isinstance(t, dict) and t.get("name")}
    raw_calls = payload.get("tool_calls") if isinstance(payload.get("tool_calls"), list) else None
    raw_content = payload.get("content")
    if isinstance(raw_content, (dict, list)):
        content_str = json.dumps(raw_content, separators=(",", ":"), ensure_ascii=False)
    elif raw_content is None:
        content_str = ""
    else:
        content_str = str(raw_content)

    if raw_calls is not None and (len(raw_calls) > 0 or not content_str.strip()):
        valid_calls = []
        for tc in raw_calls:
            if not isinstance(tc, dict):
                continue
            fn_nested = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = (tc.get("name") or fn_nested.get("name") or "").strip()
            if not name or name not in tool_map:
                continue
            if forced and name != forced:
                continue
            raw_args = None
            for container in (tc, fn_nested):
                for key in ("arguments", "args", "parameters", "input"):
                    val = container.get(key)
                    if val is not None and val != "":
                        raw_args = val
                        break
                if raw_args is not None:
                    break
            args_obj = _normalize_arguments(raw_args)
            _check_required_arguments(tool_map[name].get("parameters"), args_obj)
            compact = json.dumps(args_obj, separators=(",", ":"), ensure_ascii=False)
            valid_calls.append({
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {"name": name, "arguments": compact},
            })
        if not valid_calls:
            raise ValueError("no tool call named one of the requested tools")
        return valid_calls, ""

    return [], content_str


def retry_suffix(reason: str) -> str:
    return (
        f"\n\nYour previous reply could not be used: {reason}. "
        "Reply again with one JSON object inside a single ```json code fence, "
        "exactly matching the output schema above, and set every required argument."
    )


def run_bridge(generate_once, prompt: str, tools, mode, forced) -> tuple[list[dict], str]:
    last_reason = ""
    for attempt in range(MAX_ATTEMPTS):
        cur_prompt = prompt if attempt == 0 else prompt + retry_suffix(last_reason)
        reply = generate_once(cur_prompt)
        try:
            calls, content = parse_reply(reply, tools, forced)
        except ValueError as e:
            last_reason = str(e)
            continue
        if calls:
            return calls, ""
        if mode == "function" and forced:
            last_reason = f'expected a tool call for "{forced}", got plain text'
            continue
        if mode == "required":
            last_reason = "expected at least one tool call, got plain text"
            continue
        return [], content
    raise InvalidToolCall(f"gemini did not return a valid tool call after {MAX_ATTEMPTS} attempts: {last_reason}")


def google_tools(req: dict) -> tuple[list[dict], str, list[str]]:
    tool_cfg = req.get("toolConfig") if isinstance(req.get("toolConfig"), dict) else {}
    fc_cfg = tool_cfg.get("functionCallingConfig") if isinstance(tool_cfg.get("functionCallingConfig"), dict) else {}
    raw_mode = str(fc_cfg.get("mode") or "AUTO").upper()
    allowed = [n for n in (fc_cfg.get("allowedFunctionNames") or []) if isinstance(n, str) and n.strip()]

    if raw_mode == "NONE":
        mode = "none"
    elif raw_mode == "ANY":
        mode = "function" if len(allowed) == 1 else "required"
    else:
        mode = "auto"

    tools = []
    for group in req.get("tools") or []:
        if not isinstance(group, dict):
            continue
        for fn in group.get("functionDeclarations") or []:
            if not isinstance(fn, dict):
                continue
            name = (fn.get("name") or "").strip()
            if not name:
                continue
            if allowed and name not in allowed:
                continue
            params = fn.get("parameters") or fn.get("parametersJsonSchema") or {}
            if not isinstance(params, dict):
                params = {}
            tools.append({
                "name": name,
                "description": str(fn.get("description") or ""),
                "parameters": params,
            })
    return tools, mode, allowed


def render_google_history(req: dict) -> tuple[str, list]:
    lines = []
    images = []
    sys_inst = req.get("systemInstruction")
    if isinstance(sys_inst, dict):
        sys_parts = sys_inst.get("parts") or []
        sys_text = " ".join(p.get("text", "") for p in sys_parts if isinstance(p, dict) and p.get("text"))
        if sys_text:
            lines.append(f"System: {sys_text}")

    for item in req.get("contents") or []:
        if not isinstance(item, dict):
            continue
        role = item.get("role", "user")
        prefix = "Model: " if role == "model" else "User: "
        msg_parts = []
        for p in item.get("parts") or []:
            if not isinstance(p, dict):
                continue
            if p.get("text"):
                msg_parts.append(str(p["text"]))
            elif p.get("inlineData"):
                data = p["inlineData"]
                try:
                    images.append((
                        base64.b64decode(data["data"], validate=True),
                        data.get("mimeType", "image/png"),
                    ))
                    msg_parts.append("[Image attached]")
                except (KeyError, ValueError, TypeError, binascii.Error):
                    pass
            elif p.get("functionCall"):
                fc = p["functionCall"]
                args_str = json.dumps(fc.get("args", {}), separators=(",", ":"), ensure_ascii=False)
                msg_parts.append(f'[Call Tool: {fc.get("name", "")} with Input: {args_str}]')
            elif p.get("functionResponse"):
                fr = p["functionResponse"]
                resp_str = json.dumps(fr.get("response", {}), separators=(",", ":"), ensure_ascii=False)
                msg_parts.append(f'[Tool Result for {fr.get("name", "")}]: {resp_str}')
        if msg_parts:
            lines.append(prefix + "\n".join(msg_parts))
    return "\n".join(lines), images
