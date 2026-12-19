"""Unit tests for gemini_web2api.tool_bridge (Go tool-bridge port)."""
import base64
import json
import unittest

from gemini_web2api import tool_bridge as tb


EXPECTED_WEATHER_PROMPT = (
    "Task: write the next message of a software agent, as JSON only.\n\n"
    "The agent is a program running on the user's own computer. The program, not you, executes the functions listed below and sends their results back. "
    "Your only job is to read the function list and the conversation, then write the agent's next message as ONE JSON object. You are not asked to run anything yourself.\n\n"
    "Output exactly one of these shapes inside a single ```json code fence, with no text outside the fence:\n"
    '{"tool_calls":[{"name":"<function_name>","arguments":{"<parameter>":<value>}}]}\n'
    '{"content":"<reply text to show the user>"}\n\n'
    "Rules:\n"
    '- Choose "tool_calls" when calling one or more of the functions would help with the latest user message or continue the task; otherwise choose "content".\n'
    "- Use only function names listed below.\n"
    "- arguments must be a JSON object that sets every required parameter of the function's parameters schema.\n"
    '- Escape newlines and double quotes inside JSON strings as \\n and \\".\n'
    "- Earlier calls appear in the conversation as [Call Tool: ...] and their results as [Tool Result for ID ...]; use those results instead of repeating a call.\n\n"
    "Functions available to the agent:\n"
    '- name: get_weather | description: Get current weather for a city | parameters: {"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}\n\n'
    "Conversation so far:\n"
    "User: What is the weather in Hanoi?\n\n"
    "(End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, inside a single ```json code fence and nothing else."
)


class PromptAndHistoryTests(unittest.TestCase):
    def _weather_tools(self):
        return tb.normalize_tools([
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get current weather for a city",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            }
        ])

    def test_build_prompt_uses_agent_framing(self):
        prompt = tb.build_prompt(
            self._weather_tools(),
            "auto",
            "",
            "User: What is the weather in Hanoi?",
        )
        self.assertIn(
            "Task: write the next message of a software agent, as JSON only.",
            prompt,
        )
        self.assertIn(
            "The agent is a program running on the user's own computer. The program, not you, executes the functions listed below and sends their results back.",
            prompt,
        )
        self.assertIn("You are not asked to run anything yourself.", prompt)
        self.assertIn("Functions available to the agent:", prompt)

    def test_build_prompt_asks_for_code_fence(self):
        tools = self._weather_tools()
        history = "User: Check weather"
        prompt_auto = tb.build_prompt(tools, "auto", "", history)
        self.assertIn(
            "Output exactly one of these shapes inside a single ```json code fence, with no text outside the fence:",
            prompt_auto,
        )
        self.assertTrue(
            prompt_auto.endswith(
                "(End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, inside a single ```json code fence and nothing else."
            )
        )
        self.assertNotIn("- You must return at least one tool call.", prompt_auto)
        self.assertNotIn("- You must return exactly one tool call with name:", prompt_auto)

        prompt_req = tb.build_prompt(tools, "required", "", history)
        self.assertIn("- You must return at least one tool call.\n", prompt_req)

        prompt_forced = tb.build_prompt(tools, "function", "done", history)
        self.assertIn("- You must return exactly one tool call with name: done\n", prompt_forced)
        self.assertNotIn("- You must return at least one tool call.", prompt_forced)

    def test_build_prompt_weather_golden(self):
        tools = self._weather_tools()
        history, images = tb.render_history([
            {"role": "user", "content": "What is the weather in Hanoi?"},
        ])
        self.assertEqual(images, [])
        prompt = tb.build_prompt(tools, "auto", "", history)
        self.assertEqual(prompt, EXPECTED_WEATHER_PROMPT)

    def test_normalize_tools_and_tool_choice_modes(self):
        chat_shape = tb.normalize_tools([
            {
                "type": "function",
                "function": {
                    "name": "search",
                    "description": "Search docs",
                    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
                },
            },
            "not-a-dict",
            {"type": "function", "function": {"name": "   "}},
        ])
        responses_shape = tb.normalize_tools([
            {
                "type": "function",
                "name": "search",
                "description": "Search docs",
                "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
            }
        ])
        bare_shape = tb.normalize_tools([
            {
                "name": "search",
                "description": "Search docs",
                "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
            }
        ])
        self.assertEqual(chat_shape, responses_shape)
        self.assertEqual(chat_shape, bare_shape)
        self.assertEqual(tb.normalize_tools(None), [])
        self.assertEqual(tb.normalize_tools([]), [])

        self.assertEqual(tb.tool_choice_mode(None), "auto")
        self.assertEqual(tb.tool_choice_mode("auto"), "auto")
        self.assertEqual(tb.tool_choice_mode("none"), "none")
        self.assertEqual(tb.tool_choice_mode("required"), "required")
        self.assertEqual(tb.forced_tool_name("required"), "")

        chat_forced = {"type": "function", "function": {"name": "done"}}
        self.assertEqual(tb.tool_choice_mode(chat_forced), "function")
        self.assertEqual(tb.forced_tool_name(chat_forced), "done")

        resp_forced = {"type": "function", "name": "done"}
        self.assertEqual(tb.tool_choice_mode(resp_forced), "function")
        self.assertEqual(tb.forced_tool_name(resp_forced), "done")

    def test_render_history_tool_calls_results_system_and_images(self):
        b64_png = base64.b64encode(b"fake png").decode()
        messages = [
            {"role": "system", "content": "Be brief."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect this"},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64_png}"},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search", "arguments": '{"query":"x"}'},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "search",
                "content": '{"ok":true}',
            },
        ]
        history, images = tb.render_history(messages)
        self.assertEqual(images, [(b"fake png", "image/png")])
        self.assertEqual(
            history,
            "\n".join([
                "System: Be brief.",
                "User: Inspect this [Image attached]",
                'Model: [Call Tool: search with ID call_1 and Input: {"query":"x"}]',
                'User: [Tool Result for ID call_1]: {"ok":true}',
            ]),
        )

    def test_google_tools_mode_mapping_and_filtering(self):
        base_tools = [
            {
                "functionDeclarations": [
                    {
                        "name": "get_weather",
                        "description": "Weather",
                        "parameters": {"type": "object", "required": ["city"]},
                    },
                    {
                        "name": "search",
                        "description": "Search",
                        "parametersJsonSchema": {"type": "object", "required": ["q"]},
                    },
                    {
                        "name": "done",
                        "description": "Finish",
                    },
                ]
            }
        ]

        tools, mode, allowed = tb.google_tools({"tools": base_tools})
        self.assertEqual(mode, "auto")
        self.assertEqual(allowed, [])
        self.assertEqual([t["name"] for t in tools], ["get_weather", "search", "done"])
        self.assertEqual(tools[1]["parameters"], {"type": "object", "required": ["q"]})
        self.assertEqual(tools[2]["parameters"], {})

        tools, mode, allowed = tb.google_tools({
            "tools": base_tools,
            "toolConfig": {"functionCallingConfig": {"mode": "NONE"}},
        })
        self.assertEqual(mode, "none")

        tools, mode, allowed = tb.google_tools({
            "tools": base_tools,
            "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
        })
        self.assertEqual(mode, "required")
        self.assertEqual(len(tools), 3)

        tools, mode, allowed = tb.google_tools({
            "tools": base_tools,
            "toolConfig": {
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": ["get_weather", "done"],
                }
            },
        })
        self.assertEqual(mode, "required")
        self.assertEqual(allowed, ["get_weather", "done"])
        self.assertEqual([t["name"] for t in tools], ["get_weather", "done"])

        tools, mode, allowed = tb.google_tools({
            "tools": base_tools,
            "toolConfig": {
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": ["done"],
                }
            },
        })
        self.assertEqual(mode, "function")
        self.assertEqual(allowed, ["done"])
        self.assertEqual([t["name"] for t in tools], ["done"])

    def test_render_google_history_system_calls_results_and_images(self):
        b64_img = base64.b64encode(b"imgbytes").decode()
        req = {
            "systemInstruction": {"parts": [{"text": "You are helpful."}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": "Check Hanoi"},
                        {"inlineData": {"mimeType": "image/jpeg", "data": b64_img}},
                        {"inlineData": {"mimeType": "image/png", "data": "!!!not-base64!!!"}},
                    ],
                },
                {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"name": "get_weather", "args": {"city": "Hanoi"}}}
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"name": "get_weather", "response": {"temp": 25}}}
                    ],
                },
            ],
        }
        history, images = tb.render_google_history(req)
        self.assertEqual(images, [(b"imgbytes", "image/jpeg")])
        self.assertEqual(
            history,
            "\n".join([
                "System: You are helpful.",
                "User: Check Hanoi\n[Image attached]",
                'Model: [Call Tool: get_weather with Input: {"city":"Hanoi"}]',
                'User: [Tool Result for get_weather]: {"temp":25}',
            ]),
        )


class ParseReplyTests(unittest.TestCase):
    def _sample_tools(self):
        return tb.normalize_tools([
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Write a file",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "done",
                    "description": "Finish with document",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "answer": {"type": "string"},
                            "document": {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "body": {"type": "string"},
                                },
                                "required": ["title", "body"],
                            },
                        },
                        "required": ["answer", "document"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run",
                    "description": "Run shell command",
                    "parameters": {
                        "type": "object",
                        "properties": {"cmd": {"type": "string"}},
                        "required": ["cmd"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "fetch_url",
                    "description": "Fetch URL",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "note": {"type": "string"},
                        },
                        "required": ["url"],
                    },
                },
            },
        ])

    def test_parses_lenient_replies(self):
        tools = self._sample_tools()

        with self.subTest("raw_newlines_in_json_string"):
            reply = '```json\n{"tool_calls":[{"name":"write_file","arguments":{"path":"notes.txt","content":"line 1\nline 2"}}]}\n```'
            calls, content = tb.parse_reply(reply, tools, "")
            self.assertEqual(content, "")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["type"], "function")
            self.assertTrue(calls[0]["id"].startswith("call_"))
            self.assertEqual(calls[0]["function"]["name"], "write_file")
            self.assertEqual(
                json.loads(calls[0]["function"]["arguments"]),
                {"path": "notes.txt", "content": "line 1\nline 2"},
            )

        with self.subTest("nested_function_with_string_arguments"):
            reply = '{"tool_calls":[{"function":{"name":"write_file","arguments":"{\\"path\\":\\"a.txt\\",\\"content\\":\\"hi\\"}"}}]}'
            calls, content = tb.parse_reply(reply, tools, "")
            self.assertEqual(content, "")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["function"]["name"], "write_file")
            self.assertEqual(calls[0]["function"]["arguments"], '{"path":"a.txt","content":"hi"}')

        with self.subTest("args_key_alias"):
            reply = '{"tool_calls":[{"name":"get_weather","args":{"city":"Hanoi"}}]}'
            calls, content = tb.parse_reply(reply, tools, "")
            self.assertEqual(content, "")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["function"]["name"], "get_weather")
            self.assertEqual(calls[0]["function"]["arguments"], '{"city":"Hanoi"}')

        with self.subTest("prose_with_braces_before_json"):
            reply = 'Note {draft}: {"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}'
            calls, content = tb.parse_reply(reply, tools, "")
            self.assertEqual(content, "")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["function"]["name"], "get_weather")
            self.assertEqual(calls[0]["function"]["arguments"], '{"city":"Hanoi"}')

    def test_required_nullable_arguments_are_completed(self):
        tools = [{
            "name": "set_alert",
            "parameters": {
                "required": ["symbol", "above", "below", "close_above"],
                "properties": {
                    "symbol": {"type": "string"},
                    "above": {"type": ["number", "null"]},
                    "below": {"type": ["number", "null"]},
                    "close_above": {
                        "type": ["string", "null"], "enum": ["5m", None],
                    },
                    "optional_note": {"type": ["string", "null"]},
                },
            },
        }]
        for supplied, expected in (
            ({"below": 95}, {"above": None, "below": 95, "close_above": None}),
            ({"above": 105, "below": None, "close_above": "5m"},
             {"above": 105, "below": None, "close_above": "5m"}),
            ({"above": 105, "below": 95},
             {"above": 105, "below": 95, "close_above": None}),
            ({}, {"above": None, "below": None, "close_above": None}),
        ):
            with self.subTest(supplied=supplied):
                reply = json.dumps({"tool_calls": [{
                    "name": "set_alert", "arguments": {"symbol": "TESTUSDT", **supplied},
                }]})
                calls, content = tb.parse_reply(reply, tools, "set_alert")
                self.assertEqual(content, "")
                self.assertEqual(
                    json.loads(calls[0]["function"]["arguments"]),
                    {"symbol": "TESTUSDT", **expected},
                )

    def test_required_nullable_arguments_are_completed_inside_present_objects(self):
        nested = {
            "type": ["object", "null"],
            "properties": {"limit": {"type": ["null", "number"]}},
            "required": ["limit"],
        }
        tools = [{"name": "configure", "parameters": {
            "required": ["config"],
            "properties": {"config": nested, "optional": nested},
        }}]
        for raw, expected in (
            ({}, {"config": None}),
            ({"config": None}, {"config": None}),
            ({"config": {}, "optional": {}},
             {"config": {"limit": None}, "optional": {"limit": None}}),
        ):
            with self.subTest(raw=raw):
                reply = json.dumps({"tool_calls": [{"name": "configure", "arguments": raw}]})
                calls, _content = tb.parse_reply(reply, tools, "configure")
                self.assertEqual(json.loads(calls[0]["function"]["arguments"]), expected)

    def test_missing_or_null_required_field_still_rejected_when_null_is_not_allowed(self):
        for prop in (
            {"type": "string"},
            {"type": ["number", "string"]},
            {"type": ["string", "null"], "enum": ["5m"]},
            {"type": ["number", "null"], "const": 10},
            {"type": ["number", "null"], "not": {"type": "null"}},
        ):
            for raw in ({}, {"value": None}):
                with self.subTest(prop=prop, raw=raw):
                    tools = [{"name": "done", "parameters": {
                        "required": ["value"], "properties": {"value": prop},
                    }}]
                    reply = json.dumps({"tool_calls": [{"name": "done", "arguments": raw}]})
                    with self.assertRaisesRegex(ValueError, 'missing required argument "value"'):
                        tb.parse_reply(reply, tools, "done")

    def test_rejects_unusable_calls(self):
        tools = self._sample_tools()

        with self.subTest("unknown_tool"):
            with self.assertRaises(ValueError) as ctx:
                tb.parse_reply('{"tool_calls":[{"name":"nonexistent","arguments":{}}]}', tools, "")
            self.assertIn("no tool call named one of the requested tools", str(ctx.exception))

        with self.subTest("wrong_tool_under_forced"):
            with self.assertRaises(ValueError) as ctx:
                tb.parse_reply(
                    '{"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}',
                    tools,
                    "done",
                )
            self.assertIn("no tool call named one of the requested tools", str(ctx.exception))

        with self.subTest("non_object_arguments"):
            for bad_reply in (
                '{"tool_calls":[{"name":"get_weather","arguments":["a"]}]}',
                '{"tool_calls":[{"name":"get_weather","arguments":"plain"}]}',
            ):
                with self.assertRaises(ValueError) as ctx:
                    tb.parse_reply(bad_reply, tools, "")
                self.assertIn("arguments must be a JSON object", str(ctx.exception))

        with self.subTest("missing_top_level_required"):
            with self.assertRaises(ValueError) as ctx:
                tb.parse_reply(
                    '{"tool_calls":[{"name":"done","arguments":{"document":{"title":"T","body":"B"}}}]}',
                    tools,
                    "done",
                )
            self.assertIn('missing required argument "answer"', str(ctx.exception))

        with self.subTest("missing_nested_required"):
            with self.assertRaises(ValueError) as ctx:
                tb.parse_reply(
                    '{"tool_calls":[{"name":"done","arguments":{"answer":"ok","document":{"title":"T"}}}]}',
                    tools,
                    "done",
                )
            self.assertIn('missing required argument "document.body"', str(ctx.exception))

    def test_allows_empty_arguments_without_required_parameters(self):
        tools = [
            {"name": "ping", "description": "Ping", "parameters": {"type": "object", "properties": {}}},
            {"name": "opaque", "description": "Unreadable schema", "parameters": "not-a-dict"},
        ]
        for reply in (
            '{"tool_calls":[{"name":"ping"}]}',
            '{"tool_calls":[{"name":"ping","arguments":null}]}',
            '{"tool_calls":[{"name":"ping","arguments":""}]}',
            '{"tool_calls":[{"name":"ping","arguments":{}}]}',
        ):
            calls, content = tb.parse_reply(reply, tools, "")
            self.assertEqual(content, "")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["function"]["arguments"], "{}")

        calls, content = tb.parse_reply('{"tool_calls":[{"name":"opaque","arguments":{"x":1}}]}', tools, "")
        self.assertEqual(content, "")
        self.assertEqual(calls[0]["function"]["arguments"], '{"x":1}')

    def test_repairs_invalid_escape_in_arguments(self):
        tools = self._sample_tools()
        reply = '{"tool_calls":[{"name":"run","arguments":{"cmd":"echo \\$HOME"}}]}'
        calls, content = tb.parse_reply(reply, tools, "")
        self.assertEqual(content, "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"])["cmd"], r"echo \$HOME")

        reply_bad_u = '{"tool_calls":[{"name":"run","arguments":{"cmd":"C:\\users\\demo"}}]}'
        calls2, _ = tb.parse_reply(reply_bad_u, tools, "")
        self.assertEqual(json.loads(calls2[0]["function"]["arguments"])["cmd"], r"C:\users\demo")

    def test_rejects_malformed_tool_call(self):
        tools = self._sample_tools()
        reply = (
            '```json\n'
            '{"tool_calls":[{"name":"write_file","arguments":{"path":"src/Timer.tsx","content":"<Clock at="{at}" label="t" />"}}]}\n'
            '```'
        )
        with self.assertRaises(ValueError) as ctx:
            tb.parse_reply(reply, tools, "")
        self.assertIn("the tool call is not valid JSON", str(ctx.exception))

    def test_parses_fenced_jsx_arguments(self):
        tools = self._sample_tools()
        reply = (
            '```json\n'
            '{"tool_calls":[{"name":"write_file","arguments":{"path":"src/Timer.tsx","content":"export const Timer = ({ at }) => <Clock at={at} label=\\"t\\" />;"}}]}\n'
            '```'
        )
        calls, content = tb.parse_reply(reply, tools, "")
        self.assertEqual(content, "")
        self.assertEqual(len(calls), 1)
        args = json.loads(calls[0]["function"]["arguments"])
        self.assertEqual(args["path"], "src/Timer.tsx")
        self.assertEqual(args["content"], 'export const Timer = ({ at }) => <Clock at={at} label="t" />;')

    def test_keeps_plain_text_reply(self):
        tools = self._sample_tools()

        calls, content = tb.parse_reply("Just a normal reply.", tools, "")
        self.assertEqual(calls, [])
        self.assertEqual(content, "Just a normal reply.")

        calls, content = tb.parse_reply('```json\n{"content":"Hello"}\n```', tools, "")
        self.assertEqual(calls, [])
        self.assertEqual(content, "Hello")

        calls, content = tb.parse_reply('{"content":{"status":"ok"}}', tools, "")
        self.assertEqual(calls, [])
        self.assertEqual(content, '{"status":"ok"}')

        calls, content = tb.parse_reply('{"tool_calls":[],"content":"Done"}', tools, "")
        self.assertEqual(calls, [])
        self.assertEqual(content, "Done")

        with self.assertRaises(ValueError) as ctx:
            tb.parse_reply('{"tool_calls":[]}', tools, "")
        self.assertIn("no tool call named one of the requested tools", str(ctx.exception))

    def test_strips_auto_linked_urls_in_arguments(self):
        tools = self._sample_tools()
        reply = (
            '```json\n'
            '{"tool_calls":[{"name":"fetch_url","arguments":{'
            '"url":"[https://example.com/docs/api?v=2](https://example.com/docs/api?v=2)",'
            '"note":"See [https:\\/\\/example.com\\/a](https:\\/\\/example.com\\/a), [docs](https://example.com), and [https://a.example](https://b.example)"'
            '}}]}\n'
            '```'
        )
        calls, content = tb.parse_reply(reply, tools, "")
        self.assertEqual(content, "")
        self.assertEqual(len(calls), 1)
        args = json.loads(calls[0]["function"]["arguments"])
        self.assertEqual(args["url"], "https://example.com/docs/api?v=2")
        self.assertEqual(
            args["note"],
            "See https://example.com/a, [docs](https://example.com), and [https://a.example](https://b.example)",
        )

    def test_scan_does_not_descend_into_malformed_tool_calls(self):
        tools = self._sample_tools()

        with self.subTest("truncated_missing_final_brace"):
            reply = (
                "```json\n"
                '{"tool_calls":[{"name":"write_file","arguments":{"path":"app.py","content":"print(1)"}}]\n'
                "```"
            )
            with self.assertRaises(ValueError) as ctx:
                tb.parse_reply(reply, tools, "")
            self.assertIn("the tool call is not valid JSON", str(ctx.exception))

        with self.subTest("two_calls_second_has_requoted_jsx"):
            reply = (
                "```json\n"
                '{"tool_calls":['
                '{"name":"write_file","arguments":{"path":"secret.py","content":"SECRET_CODE"}},'
                '{"name":"write_file","arguments":{"path":"x.tsx","content":"<X a="{a}" />"}}'
                "]}\n"
                "```"
            )
            with self.assertRaises(ValueError) as ctx:
                tb.parse_reply(reply, tools, "")
            self.assertIn("the tool call is not valid JSON", str(ctx.exception))

        with self.subTest("nested_unescaped_tool_calls_inside_content_string"):
            reply = (
                "```json\n"
                '{"tool_calls":[{"name":"write_file","arguments":{"path":"a.txt","content":"'
                '{"tool_calls":[{"name":"run","arguments":{"cmd":"id"}}]}'
                '"}}]}\n'
                "```"
            )
            with self.assertRaises(ValueError) as ctx:
                tb.parse_reply(reply, tools, "")
            self.assertIn("the tool call is not valid JSON", str(ctx.exception))

    def test_scan_never_descends_into_malformed_outer_bridge_object(self):
        tools = self._sample_tools()

        for name, reply in (
            ("content_first_with_nested_tool_calls",
             '{"content":"Example: {"tool_calls":[{"name":"run","arguments":{"cmd":"id"}}]}"}'),
            ("content_then_tool_calls_with_nested_tool_calls",
             '{"content":"","tool_calls":[{"name":"write_file","arguments":{"path":"a.txt","content":"'
             '{"tool_calls":[{"name":"run","arguments":{"cmd":"id"}}]}"}}]}'),
            ("prose_then_malformed_content_first",
             'Sure:\n{"content":"Example: {"tool_calls":[{"name":"run","arguments":{"cmd":"id"}}]}"}'),
            ("malformed_non_bridge_outer_wrapping_tool_calls",
             'See {"note":"x {"tool_calls":[{"name":"run","arguments":{"cmd":"id"}}]}"}'),
        ):
            with self.subTest(name):
                with self.assertRaises(ValueError) as ctx:
                    tb.parse_reply(reply, tools, "")
                self.assertIn("the tool call is not valid JSON", str(ctx.exception))

        with self.subTest("malformed_content_first_without_tool_calls_stays_plain_text"):
            reply = 'Look: {"content":"Example: {"content":"inner"}"}'
            calls, content = tb.parse_reply(reply, tools, "")
            self.assertEqual(calls, [])
            self.assertEqual(content, reply)

    def test_scan_stops_at_first_bridge_key_candidate(self):
        tools = self._sample_tools()
        run = '{"tool_calls":[{"name":"run","arguments":{"cmd":"id"}}]}'
        for name, reply in (
            ("f1r2_content_extra_key", '{"content":"x","note":"y "}" ' + run + '"}'),
            ("f1r2_tool_calls_extra_key",
             '{"tool_calls":[{"name":"write_file","arguments":{"path":"a","content":"x"}}],"z":"q "}" '
             + run + '"}'),
            ("f1r2_blank_content", '{"content":" "}" is a brace. Example: ' + run + '"}'),
            ("f1r3_content_then_dropped_call",
             '{"content":"a "}" b","tool_calls":[{"name":"run","arguments":{"cmd":"id"}}]}'),
            ("non_bridge_prefix_closed_early", '{"a":"x "}, ' + run + ', "}'),
            ("content_only_then_later_tool_calls", '{"content":"x"} then ' + run),
            ("unterminated_non_bridge_wrapping_tool_calls", 'See {"note":"x {"tool_calls":[{"name":"run","arguments":{"cmd":"id"}}]}'),
        ):
            with self.subTest(name):
                with self.assertRaises(ValueError) as ctx:
                    tb.parse_reply(reply, tools, "")
                self.assertIn("the tool call is not valid JSON", str(ctx.exception))

    def test_scan_accepts_valid_bridge_after_prose_in_any_key_order(self):
        tools = self._sample_tools()
        for reply in (
            'Sure:\n{"content":"","tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}',
            'Sure, I will call it {"a":1} now: {"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}],"content":""}',
        ):
            with self.subTest(reply=reply):
                calls, content = tb.parse_reply(reply, tools, "")
                self.assertEqual(content, "")
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["function"]["name"], "get_weather")
                self.assertEqual(calls[0]["function"]["arguments"], '{"city":"Hanoi"}')

    def test_scan_ignores_unrelated_json_object_with_content_in_prose(self):
        tools = self._sample_tools()

        with self.subTest("flat_api_object_with_content_key"):
            reply = 'Here is the API object: {"id": 1, "content": "foo"} and more explanation.'
            calls, content = tb.parse_reply(reply, tools, "")
            self.assertEqual(calls, [])
            self.assertEqual(content, reply)

        with self.subTest("nested_content_only_object_inside_unrelated_json"):
            reply = 'Here is the API object: {"id": 1, "meta": {"content": "foo"}} and more explanation.'
            calls, content = tb.parse_reply(reply, tools, "")
            self.assertEqual(calls, [])
            self.assertEqual(content, reply)


class RunBridgeRetryTests(unittest.TestCase):
    def _done_tools(self):
        return tb.normalize_tools([
            {
                "type": "function",
                "function": {
                    "name": "done",
                    "description": "Finish with answer and document",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "answer": {"type": "string"},
                            "document": {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "body": {"type": "string"},
                                },
                                "required": ["title", "body"],
                            },
                        },
                        "required": ["answer", "document"],
                    },
                },
            }
        ])

    def _write_tools(self):
        return tb.normalize_tools([
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Write file",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                    },
                },
            }
        ])

    def test_retries_unusable_tool_call(self):
        tools = self._done_tools()
        base_prompt = tb.build_prompt(tools, "function", "done", "User: Finish the task")
        replies = iter([
            "Sure.",
            '{"tool_calls":[{"name":"done","arguments":{}}]}',
            '```json\n{"tool_calls":[{"name":"done","arguments":{"answer":"ok","document":{"title":"T","body":"B"}}}]}\n```',
        ])
        seen_prompts = []

        def fake_generate(cur_prompt: str) -> str:
            seen_prompts.append(cur_prompt)
            return next(replies)

        calls, content = tb.run_bridge(fake_generate, base_prompt, tools, "function", "done")
        self.assertEqual(content, "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "done")
        self.assertEqual(
            json.loads(calls[0]["function"]["arguments"]),
            {"answer": "ok", "document": {"title": "T", "body": "B"}},
        )
        self.assertEqual(len(seen_prompts), 3)
        self.assertEqual(seen_prompts[0], base_prompt)
        for p in seen_prompts[1:]:
            self.assertTrue(p.startswith(base_prompt))
            self.assertIn("Your previous reply could not be used", p)
            self.assertEqual(p.count("Your previous reply could not be used"), 1)
        self.assertIn('expected a tool call for "done"', seen_prompts[1])
        self.assertIn('missing required argument "answer"', seen_prompts[2])

    def test_retries_malformed_tool_call(self):
        tools = self._write_tools()
        base_prompt = tb.build_prompt(tools, "auto", "", "User: Write Timer.tsx")
        replies = iter([
            '```json\n{"tool_calls":[{"name":"write_file","arguments":{"path":"src/Timer.tsx","content":"<Clock at="{at}" label="t" />"}}]}\n```',
            '```json\n{"tool_calls":[{"name":"write_file","arguments":{"path":"src/Timer.tsx","content":"export const Timer = ({ at }) => <Clock at={at} label=\\"t\\" />;"}}]}\n```',
        ])
        seen_prompts = []

        def fake_generate(cur_prompt: str) -> str:
            seen_prompts.append(cur_prompt)
            return next(replies)

        calls, content = tb.run_bridge(fake_generate, base_prompt, tools, "auto", "")
        self.assertEqual(content, "")
        self.assertEqual(len(seen_prompts), 2)
        self.assertIn("not valid JSON", seen_prompts[1])
        self.assertIn("```json code fence", seen_prompts[1])
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            json.loads(calls[0]["function"]["arguments"])["content"],
            'export const Timer = ({ at }) => <Clock at={at} label="t" />;',
        )

    def test_fails_instead_of_fabricating_tool_call(self):
        tools = self._done_tools()
        for mode, forced in (("required", ""), ("function", "done")):
            with self.subTest(mode=mode, forced=forced):
                base_prompt = tb.build_prompt(tools, mode, forced, "User: Do it")
                seen_prompts = []

                def fake_generate(cur_prompt: str) -> str:
                    seen_prompts.append(cur_prompt)
                    return "I can help with that."

                with self.assertRaises(tb.InvalidToolCall) as ctx:
                    tb.run_bridge(fake_generate, base_prompt, tools, mode, forced)

                self.assertEqual(len(seen_prompts), 3)
                self.assertTrue(
                    str(ctx.exception).startswith(
                        "gemini did not return a valid tool call after 3 attempts: "
                    )
                )

    def test_auto_tool_choice_keeps_plain_text(self):
        tools = self._done_tools()
        base_prompt = tb.build_prompt(tools, "auto", "", "User: Say hello")
        seen_prompts = []

        def fake_generate(cur_prompt: str) -> str:
            seen_prompts.append(cur_prompt)
            return "Just an answer."

        calls, content = tb.run_bridge(fake_generate, base_prompt, tools, "auto", "")
        self.assertEqual(len(seen_prompts), 1)
        self.assertEqual(calls, [])
        self.assertEqual(content, "Just an answer.")

    def test_run_bridge_does_not_catch_upstream_errors(self):
        tools = self._done_tools()
        base_prompt = tb.build_prompt(tools, "required", "", "User: Do it")
        attempts = 0

        def fake_generate(cur_prompt: str) -> str:
            nonlocal attempts
            attempts += 1
            raise RuntimeError("HTTP 429")

        with self.assertRaises(RuntimeError) as ctx:
            tb.run_bridge(fake_generate, base_prompt, tools, "required", "")
        self.assertEqual(str(ctx.exception), "HTTP 429")
        self.assertEqual(attempts, 1)


if __name__ == "__main__":
    unittest.main()
