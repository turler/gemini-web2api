"""Go-style tool bridge: prompt builder, history renderers, lenient parser, and retry loop."""
from __future__ import annotations

import base64
import binascii
import json

from .tools import _image_from_part

MAX_ATTEMPTS = 3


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
