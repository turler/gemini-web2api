"""Unit tests for gemini_web2api.tool_bridge (Go tool-bridge port)."""
import base64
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


if __name__ == "__main__":
    unittest.main()
