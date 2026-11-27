import http.client
import base64
from email.message import Message
import io
import json
import threading
import unittest
from unittest import mock
import urllib.error
from urllib.parse import parse_qs

from gemini_web2api.accounts import Account
from gemini_web2api.config import CONFIG, DEFAULT_CONFIG, validate_multi_account_config
from gemini_web2api.gemini import (
    UpstreamAuthError,
    UpstreamError,
    UpstreamRateLimited,
    _build_headers,
    _build_payload,
    _get_url,
    generate,
    generate_stream,
    make_sapisidhash,
)
from gemini_web2api import multimodal
from gemini_web2api.server import GeminiHandler, ThreadedServer
from gemini_web2api.session import SessionInfo
from gemini_web2api.tools import google_contents_to_prompt, messages_to_prompt


def _decode_payload(payload):
    outer = json.loads(parse_qs(payload)["f.req"][0])
    return json.loads(outer[1])


def _decode_sse(body):
    events = []
    for block in body.strip().split("\n\n"):
        lines = block.splitlines()
        event_type = next(
            (line[len("event: "):] for line in lines if line.startswith("event: ")),
            None,
        )
        data = next(
            (line[len("data: "):] for line in lines if line.startswith("data: ")),
            None,
        )
        if event_type and data:
            events.append((event_type, json.loads(data)))
    return events


class PayloadPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.original_config = dict(CONFIG)

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def test_temporary_chats_default_to_disabled(self):
        self.assertIs(DEFAULT_CONFIG["temporary_chats"], False)

    def test_persistent_chat_payload(self):
        CONFIG["temporary_chats"] = False

        inner = _decode_payload(_build_payload("hello", 1, 4))

        self.assertEqual(inner[41], [2])
        self.assertIsNone(inner[45])

    def test_temporary_chat_payload(self):
        CONFIG["temporary_chats"] = True

        inner = _decode_payload(_build_payload("hello", 1, 4))

        self.assertEqual(inner[41], [1])
        self.assertEqual(inner[45], 1)

    def test_payload_includes_uploaded_image_refs(self):
        inner = _decode_payload(_build_payload("describe", 1, 4, ["/uploaded/image-ref"]))

        self.assertEqual(inner[0][0], "describe")
        self.assertEqual(inner[0][3], [[None, None, "/uploaded/image-ref"]])


class MessageParsingTests(unittest.TestCase):
    def test_messages_to_prompt_extracts_openai_image_url_data_url(self):
        image_data = base64.b64encode(b"fake png").decode()

        prompt, images = messages_to_prompt([{
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_data}"}},
            ],
        }])

        self.assertEqual(prompt, "Describe [Image attached]")
        self.assertEqual(images, [(b"fake png", "image/png")])

    def test_messages_to_prompt_extracts_responses_input_image_url(self):
        prompt, images = messages_to_prompt([{
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Describe"},
                {"type": "input_image", "image_url": "https://example.com/image.png"},
            ],
        }])

        self.assertEqual(prompt, "Describe [Image attached]")
        self.assertEqual(images, [("https://example.com/image.png", "image/png")])

    def test_messages_to_prompt_ignores_malformed_image_data_url(self):
        prompt, images = messages_to_prompt([{
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,%%%"}},
            ],
        }])

        self.assertEqual(prompt, "Describe")
        self.assertEqual(images, [])

    def test_google_contents_to_prompt_extracts_inline_image_data(self):
        image_data = base64.b64encode(b"fake png").decode()

        prompt, images = google_contents_to_prompt({
            "contents": [{
                "role": "user",
                "parts": [
                    {"text": "Describe"},
                    {"inlineData": {"mimeType": "image/png", "data": image_data}},
                ],
            }],
        })

        self.assertEqual(prompt, "Describe\n[Image attached]")
        self.assertEqual(images, [(b"fake png", "image/png")])

    def test_google_contents_to_prompt_ignores_malformed_inline_image_data(self):
        prompt, images = google_contents_to_prompt({
            "contents": [{
                "role": "user",
                "parts": [
                    {"text": "Describe"},
                    {"inlineData": {"mimeType": "image/png", "data": "%%%"}},
                ],
            }],
        })

        self.assertEqual(prompt, "Describe")
        self.assertEqual(images, [])


class StreamingEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadedServer(("127.0.0.1", 0), GeminiHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        self.original_config = dict(CONFIG)
        CONFIG["api_keys"] = []
        CONFIG["log_requests"] = False

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def post_json(self, path, payload):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request(
            "POST",
            path,
            body=json.dumps(payload),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        body = response.read().decode()
        headers = dict(response.getheaders())
        connection.close()
        return response.status, headers, body

    def post_chunked_json(self, path, payload):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request(
            "POST",
            path,
            body=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            encode_chunked=True,
        )
        response = connection.getresponse()
        body = response.read().decode()
        headers = dict(response.getheaders())
        connection.close()
        return response.status, headers, body

    @mock.patch("gemini_web2api.server.generate_stream")
    def test_chat_stream_starts_with_assistant_role(self, generate_stream):
        generate_stream.return_value = iter(["hel", "lo"])

        status, headers, body = self.post_json(
            "/v1/chat/completions",
            {
                "model": "gemini-3.6-flash",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": True,
            },
        )

        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/event-stream")
        chunks = [
            json.loads(line[len("data: "):])
            for line in body.splitlines()
            if line.startswith("data: {")
        ]
        self.assertEqual(chunks[0]["choices"][0]["delta"], {"role": "assistant"})
        self.assertEqual(chunks[1]["choices"][0]["delta"], {"content": "hel"})
        self.assertEqual(chunks[2]["choices"][0]["delta"], {"content": "lo"})
        self.assertTrue(body.endswith("data: [DONE]\n\n"))

    @mock.patch("gemini_web2api.server.generate", return_value="chunked ok")
    def test_chat_accepts_chunked_body(self, _generate):
        status, _, body = self.post_chunked_json(
            "/v1/chat/completions",
            {
                "model": "gemini-3.6-flash",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "chunked ok")

    @mock.patch("gemini_web2api.server.upload_image", return_value="/uploaded/image-ref")
    @mock.patch("gemini_web2api.server.generate", return_value="looks good")
    def test_chat_accepts_openai_image_url_data_url(self, generate, upload_image):
        image_data = base64.b64encode(b"fake png").decode()

        status, _, body = self.post_json(
            "/v1/chat/completions",
            {
                "model": "gemini-3.6-flash",
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this image"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/png;base64,{image_data}"
                            },
                        },
                    ],
                }],
            },
        )

        self.assertEqual(status, 200)
        upload_image.assert_called_once_with(b"fake png", "image.png", "image/png")
        self.assertEqual(generate.call_args.args[3], ["/uploaded/image-ref"])
        self.assertIn("[Image attached]", generate.call_args.args[0])
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "looks good")

    @mock.patch("gemini_web2api.server.fetch_image_bytes", return_value=b"\xff\xd8\xffremote jpeg")
    @mock.patch("gemini_web2api.server.upload_image", return_value="/uploaded/remote-ref")
    @mock.patch("gemini_web2api.server.generate", return_value="remote ok")
    def test_responses_accepts_input_image_url(self, generate, upload_image, fetch_image_bytes):
        status, _, _ = self.post_json(
            "/v1/responses",
            {
                "model": "gemini-3.6-flash",
                "input": [{
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "What is shown?"},
                        {
                            "type": "input_image",
                            "image_url": "https://example.com/image.jpg",
                        },
                    ],
                }],
            },
        )

        self.assertEqual(status, 200)
        fetch_image_bytes.assert_called_once_with("https://example.com/image.jpg")
        upload_image.assert_called_once_with(b"\xff\xd8\xffremote jpeg", "image.png", "image/jpeg")
        self.assertEqual(generate.call_args.args[3], ["/uploaded/remote-ref"])
        self.assertIn("[Image attached]", generate.call_args.args[0])

    @mock.patch("gemini_web2api.server.upload_image", return_value="/uploaded/image-ref")
    @mock.patch("gemini_web2api.server.generate", return_value="top-level image ok")
    def test_responses_accepts_top_level_input_image(self, generate, upload_image):
        image_data = base64.b64encode(b"fake png").decode()

        status, _, _ = self.post_json(
            "/v1/responses",
            {
                "model": "gemini-3.6-flash",
                "input": [
                    {"type": "input_text", "text": "What is shown?"},
                    {
                        "type": "input_image",
                        "image_url": f"data:image/png;base64,{image_data}",
                    },
                ],
            },
        )

        self.assertEqual(status, 200)
        upload_image.assert_called_once_with(b"fake png", "image.png", "image/png")
        self.assertEqual(generate.call_args.args[3], ["/uploaded/image-ref"])
        self.assertIn("What is shown?", generate.call_args.args[0])
        self.assertIn("[Image attached]", generate.call_args.args[0])

    @mock.patch("gemini_web2api.server.upload_image", side_effect=RuntimeError("upload denied"))
    def test_google_image_upload_failure_returns_502(self, _upload_image):
        image_data = base64.b64encode(b"fake png").decode()

        status, _, body = self.post_json(
            "/v1beta/models/gemini-3.6-flash:generateContent",
            {
                "contents": [{
                    "role": "user",
                    "parts": [{
                        "inlineData": {
                            "mimeType": "image/png",
                            "data": image_data,
                        },
                    }],
                }],
            },
        )

        self.assertEqual(status, 502)
        self.assertIn("image upload failed: upload denied", json.loads(body)["error"]["message"])

    @mock.patch("gemini_web2api.server.generate_stream", return_value=iter(["streamed"]))
    def test_google_stream_generate_content_uses_sse(self, _generate_stream):
        status, headers, body = self.post_json(
            "/v1beta/models/gemini-3.6-flash:streamGenerateContent",
            {
                "contents": [{
                    "role": "user",
                    "parts": [{"text": "Stream this"}],
                }],
            },
        )

        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/event-stream")
        self.assertIn('"text": "streamed"', body)

    @mock.patch("gemini_web2api.server.generate", return_value="hello")
    def test_responses_text_stream_has_complete_event_sequence(self, _generate):
        status, headers, body = self.post_json(
            "/v1/responses",
            {
                "model": "gemini-3.6-flash",
                "input": "hello",
                "stream": True,
            },
        )

        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/event-stream")
        events = _decode_sse(body)
        self.assertEqual(
            [event_type for event_type, _ in events],
            [
                "response.created",
                "response.in_progress",
                "response.output_item.added",
                "response.content_part.added",
                "response.output_text.delta",
                "response.output_text.done",
                "response.content_part.done",
                "response.output_item.done",
                "response.completed",
            ],
        )
        self.assertEqual(
            [event["sequence_number"] for _, event in events],
            list(range(1, len(events) + 1)),
        )
        self.assertEqual(events[4][1]["delta"], "hello")
        self.assertEqual(events[-1][1]["response"]["status"], "completed")
        self.assertEqual(events[-1][1]["response"]["output"][0]["content"][0]["text"], "hello")

    @mock.patch("gemini_web2api.server.parse_tool_calls")
    @mock.patch("gemini_web2api.server.generate", return_value="tool output")
    def test_responses_function_call_stream_has_complete_event_sequence(
        self, _generate, parse_tool_calls
    ):
        parse_tool_calls.return_value = (
            "",
            [
                {
                    "id": "call_test",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city":"Shanghai"}'},
                }
            ],
        )

        status, _, body = self.post_json(
            "/v1/responses",
            {
                "model": "gemini-3.6-flash",
                "input": "weather",
                "tools": [
                    {
                        "type": "function",
                        "name": "get_weather",
                        "description": "Get weather",
                        "parameters": {"type": "object"},
                    }
                ],
                "stream": True,
            },
        )

        self.assertEqual(status, 200)
        events = _decode_sse(body)
        self.assertEqual(
            [event_type for event_type, _ in events],
            [
                "response.created",
                "response.in_progress",
                "response.output_item.added",
                "response.function_call_arguments.delta",
                "response.function_call_arguments.done",
                "response.output_item.done",
                "response.completed",
            ],
        )
        self.assertEqual(
            [event["sequence_number"] for _, event in events],
            list(range(1, len(events) + 1)),
        )
        self.assertEqual(events[2][1]["output_index"], 0)
        self.assertEqual(events[3][1]["delta"], '{"city":"Shanghai"}')
        self.assertEqual(events[4][1]["arguments"], '{"city":"Shanghai"}')
        self.assertEqual(events[-1][1]["response"]["output"][0]["name"], "get_weather")


class SingleAccountGoldenTests(unittest.TestCase):
    def setUp(self):
        self.original_config = dict(CONFIG)

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def test_authenticated_single_account_request_matches_golden(self):
        CONFIG.update({
            "accounts": None,
            "gemini_bl": DEFAULT_CONFIG["gemini_bl"],
            "auth_user": "1",
            "xsrf_token": "XSRF_GOLDEN",
            "temporary_chats": False,
        })
        with mock.patch("gemini_web2api.gemini.time.time", return_value=1700000123), \
             mock.patch(
                 "gemini_web2api.gemini.uuid.uuid4",
                 return_value="00000000-0000-0000-0000-000000000001",
             ), \
             mock.patch(
                 "gemini_web2api.gemini.load_cookie",
                 return_value=("SID=FAKE_SID; SAPISID=FAKE_SAP", "FAKE_SAP"),
             ):
            self.assertEqual(
                _get_url(),
                "https://gemini.google.com/u/1/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"
                "?bl=boq_assistant-bard-web-server_20260716.08_p0&hl=en&_reqid=123&rt=c",
            )
            self.assertEqual(
                _build_headers(),
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "https://gemini.google.com",
                    "Referer": "https://gemini.google.com/u/1/app",
                    "X-Same-Domain": "1",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "X-Goog-AuthUser": "1",
                    "Cookie": "SID=FAKE_SID; SAPISID=FAKE_SAP",
                    "Authorization": "SAPISIDHASH 1700000123_15cf9264954747e861fac7087a71a1268d7a12ad",
                },
            )
            self.assertEqual(
                _build_payload("hello golden", 1, 4),
                "f.req=%5Bnull%2C+%22%5B%5B%5C%22hello+golden%5C%22%2C+0%2C+null%2C+null%2C+null%2C+null%2C+0%5D%2C+"
                "%5B%5C%22en%5C%22%5D%2C+%5B%5C%22%5C%22%2C+%5C%22%5C%22%2C+%5C%22%5C%22%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+%5C%22%5C%22%5D%2C+null%2C+null%2C+null%2C+%5B0%5D%2C+1%2C+null%2C+null%2C+1%2C+"
                "0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+%5B%5B4%5D%5D%2C+0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+1%2C+null%2C+null%2C+%5B4%5D%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+null%2C+%5B2%5D%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+%5C%2200000000-0000-0000-0000-000000000001%5C%22%2C+"
                "null%2C+%5B%5D%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+1%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+1%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%5D%22%5D&at=XSRF_GOLDEN",
            )

    def test_anonymous_single_account_request_matches_golden(self):
        CONFIG.update({
            "accounts": None,
            "gemini_bl": DEFAULT_CONFIG["gemini_bl"],
            "auth_user": None,
            "xsrf_token": None,
            "temporary_chats": False,
        })
        with mock.patch("gemini_web2api.gemini.time.time", return_value=1700000123), \
             mock.patch(
                 "gemini_web2api.gemini.uuid.uuid4",
                 return_value="00000000-0000-0000-0000-000000000001",
             ), \
             mock.patch(
                 "gemini_web2api.gemini.load_cookie",
                 return_value=("", None),
             ):
            self.assertEqual(
                _get_url(),
                "https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"
                "?bl=boq_assistant-bard-web-server_20260716.08_p0&hl=en&_reqid=123&rt=c",
            )
            self.assertEqual(
                _build_headers(),
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "https://gemini.google.com",
                    "Referer": "https://gemini.google.com/app",
                    "X-Same-Domain": "1",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                },
            )
            self.assertEqual(
                _build_payload("hello golden", 1, 4),
                "f.req=%5Bnull%2C+%22%5B%5B%5C%22hello+golden%5C%22%2C+0%2C+null%2C+null%2C+null%2C+null%2C+0%5D%2C+"
                "%5B%5C%22en%5C%22%5D%2C+%5B%5C%22%5C%22%2C+%5C%22%5C%22%2C+%5C%22%5C%22%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+%5C%22%5C%22%5D%2C+null%2C+null%2C+null%2C+%5B0%5D%2C+1%2C+null%2C+null%2C+1%2C+"
                "0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+%5B%5B4%5D%5D%2C+0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+1%2C+null%2C+null%2C+%5B4%5D%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+null%2C+%5B2%5D%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+%5C%2200000000-0000-0000-0000-000000000001%5C%22%2C+"
                "null%2C+%5B%5D%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+1%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+1%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
                "null%2C+null%2C+null%5D%22%5D",
            )


class MultiAccountConfigTests(unittest.TestCase):
    def test_default_config_has_multi_account_keys_and_accounts_none(self):
        self.assertIsNone(DEFAULT_CONFIG["accounts"])
        self.assertEqual(DEFAULT_CONFIG["cookie_source"], "file")
        self.assertEqual(DEFAULT_CONFIG["cdp_url"], "http://127.0.0.1:19222")
        self.assertEqual(DEFAULT_CONFIG["account_max_concurrency"], 2)
        self.assertEqual(DEFAULT_CONFIG["account_cooldown_sec"], 60)
        self.assertEqual(DEFAULT_CONFIG["cookie_refresh_sec"], 300)
        self.assertEqual(DEFAULT_CONFIG["acquire_timeout_sec"], 120)
        self.assertEqual(DEFAULT_CONFIG["max_failover"], 1)

    def test_validate_returns_none_when_accounts_unset(self):
        warnings = []
        cfg = dict(DEFAULT_CONFIG)
        cfg["auth_user"] = "1"
        self.assertIsNone(validate_multi_account_config(cfg, warn=warnings.append))
        self.assertEqual(warnings, [])

    def test_validate_rejects_invalid_cookie_source_and_invalid_accounts(self):
        bad_source = dict(DEFAULT_CONFIG, accounts="a@gmail.com:4", cookie_source="bad")
        with self.assertRaises(ValueError):
            validate_multi_account_config(bad_source)

        forbidden = dict(
            DEFAULT_CONFIG,
            accounts="blocked-demo@gmail.com:0",
            forbidden_accounts=["blocked-demo@gmail.com"],
            cookie_source="cdp",
        )
        with self.assertRaises(ValueError):
            validate_multi_account_config(forbidden)

    def test_validate_emits_single_warning_when_legacy_keys_set(self):
        warnings = []
        cfg = dict(
            DEFAULT_CONFIG,
            accounts="a@gmail.com:4",
            cookie_source="cdp",
            auth_user="1",
            xsrf_token="tok",
            gemini_bl="custom_bl",
        )
        parsed = validate_multi_account_config(cfg, warn=warnings.append)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].email, "a@gmail.com")
        self.assertEqual(parsed[0].u_index, 4)
        self.assertEqual(len(warnings), 1)
        self.assertIn("auth_user", warnings[0])
        self.assertIn("xsrf_token", warnings[0])
        self.assertIn("gemini_bl", warnings[0])


class GeminiSessionClientTests(unittest.TestCase):
    def setUp(self):
        self.original_config = dict(CONFIG)
        CONFIG["log_requests"] = False
        CONFIG["retry_attempts"] = 3
        CONFIG["retry_delay_sec"] = 0

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def _make_session(self, email="user@gmail.com", u_index=4):
        return SessionInfo(
            account=Account(email=email, u_index=u_index),
            cookie_header="SID=FAKE; SAPISID=SAP_S",
            xsrf="XSRF_S",
            bl="boq_live",
            sapisid="SAP_S",
            fetched_at=100.0,
        )

    def _fake_resp(self, body_str, *, url="https://gemini.google.com/u/4/app", set_cookies=()):
        resp = mock.MagicMock()
        resp.geturl.return_value = url
        headers = Message()
        for sc in set_cookies:
            headers.add_header("Set-Cookie", sc)
        resp.headers = headers
        resp.read.return_value = body_str.encode("utf-8")
        return resp

    def test_session_overrides_url_headers_and_payload(self):
        CONFIG["auth_user"] = "9"
        CONFIG["xsrf_token"] = "XSRF_GLOBAL"
        CONFIG["gemini_bl"] = "boq_global"

        sess4 = self._make_session(u_index=4)
        with mock.patch("gemini_web2api.gemini.time.time", return_value=1700000123), \
             mock.patch("gemini_web2api.gemini.load_cookie", side_effect=AssertionError("must not call load_cookie")):
            url4 = _get_url(sess4)
            hdr4 = _build_headers(sess4)
            body4 = _build_payload("hi", 1, 4, session=sess4)
            expected_auth = make_sapisidhash("SAP_S")

        self.assertIn("/u/4/_/BardChatUi/", url4)
        self.assertIn("bl=boq_live", url4)
        self.assertEqual(hdr4["X-Goog-AuthUser"], "4")
        self.assertEqual(hdr4["Referer"], "https://gemini.google.com/u/4/app")
        self.assertEqual(hdr4["Cookie"], "SID=FAKE; SAPISID=SAP_S")
        self.assertEqual(hdr4["Authorization"], expected_auth)
        self.assertEqual(parse_qs(body4)["at"], ["XSRF_S"])

        sess0 = self._make_session(u_index=0)
        with mock.patch("gemini_web2api.gemini.time.time", return_value=1700000123), \
             mock.patch("gemini_web2api.gemini.load_cookie", side_effect=AssertionError("must not call load_cookie")):
            url0 = _get_url(sess0)
            hdr0 = _build_headers(sess0)

        self.assertNotIn("/u/", url0)
        self.assertNotIn("X-Goog-AuthUser", hdr0)
        self.assertEqual(hdr0["Referer"], "https://gemini.google.com/app")

    def test_generate_invokes_on_set_cookie_callback(self):
        sess = self._make_session(u_index=4)
        inner_payload = json.dumps([None, None, None, None, [[None, ["hello world"]]]])
        wrb_line = json.dumps([["wrb.fr", None, inner_payload]]) + (" " * 200)
        fake_resp = self._fake_resp(
            wrb_line,
            set_cookies=["SIDCC=NEW; Path=/"],
        )
        received = []
        with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", return_value=fake_resp):
            out = generate("hi", 1, 4, session=sess, on_set_cookie=received.append)

        self.assertEqual(out, "hello world")
        self.assertEqual(received, [["SIDCC=NEW; Path=/"]])

    def test_generate_401_403_redirect_raises_upstream_auth_without_retry(self):
        sess = self._make_session()
        for code in (401, 403):
            err = urllib.error.HTTPError(
                "https://gemini.google.com/u/4/app",
                code,
                "Auth",
                Message(),
                io.BytesIO(b""),
            )
            with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", side_effect=err) as urlopen:
                with self.assertRaises(UpstreamAuthError):
                    generate("hi", 1, 4, session=sess)
                self.assertEqual(urlopen.call_count, 1)

        redirect_resp = self._fake_resp("<html>signin</html>", url="https://accounts.google.com/signin")
        with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", return_value=redirect_resp) as urlopen:
            with self.assertRaises(UpstreamAuthError):
                generate("hi", 1, 4, session=sess)
            self.assertEqual(urlopen.call_count, 1)

    def test_generate_429_and_bard_error_info_raise_rate_limited_without_retry(self):
        sess = self._make_session()
        err429 = urllib.error.HTTPError(
            "https://gemini.google.com/u/4/app",
            429,
            "Too Many Requests",
            Message(),
            io.BytesIO(b""),
        )
        with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", side_effect=err429) as urlopen:
            with self.assertRaises(UpstreamRateLimited):
                generate("hi", 1, 4, session=sess)
            self.assertEqual(urlopen.call_count, 1)

        bard_resp = self._fake_resp('["BardErrorInfo [1050]"]')
        with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", return_value=bard_resp) as urlopen:
            with self.assertRaises(UpstreamRateLimited):
                generate("hi", 1, 4, session=sess)
            self.assertEqual(urlopen.call_count, 1)

    def test_generate_500_retries_then_raises_upstream_error(self):
        CONFIG["retry_attempts"] = 2
        CONFIG["retry_delay_sec"] = 0
        sess = self._make_session()
        err500 = urllib.error.HTTPError(
            "https://gemini.google.com/u/4/app",
            500,
            "Server Error",
            Message(),
            io.BytesIO(b""),
        )
        with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", side_effect=err500) as urlopen:
            with self.assertRaises(UpstreamError) as ctx:
                generate("hi", 1, 4, session=sess)
            self.assertNotIsInstance(ctx.exception, UpstreamAuthError)
            self.assertNotIsInstance(ctx.exception, UpstreamRateLimited)
            self.assertEqual(urlopen.call_count, 2)

    def test_generate_stream_fallback_forwards_session_and_callback(self):
        sess = self._make_session()
        cb = mock.MagicMock()
        with mock.patch("gemini_web2api.gemini.HAS_HTTPX", False), \
             mock.patch("gemini_web2api.gemini.generate", return_value="streamed") as gen:
            chunks = list(generate_stream("hi", 1, 4, session=sess, on_set_cookie=cb))

        self.assertEqual(chunks, ["streamed"])
        gen.assert_called_once_with(
            "hi",
            1,
            4,
            None,
            None,
            session=sess,
            on_set_cookie=cb,
        )

    def test_generate_stream_httpx_branch_session_cookies_and_status_errors(self):
        sess = self._make_session(u_index=4)

        class FakeHeaders:
            def __init__(self, set_cookies):
                self._set_cookies = list(set_cookies)

            def get_list(self, name):
                return list(self._set_cookies) if name.lower() == "set-cookie" else []

        class FakeHTTPStatusError(Exception):
            def __init__(self, response):
                super().__init__(f"HTTP {response.status_code}")
                self.response = response

        class FakeStreamResponse:
            def __init__(self, status_code, chunks=(), set_cookies=(), url="https://gemini.google.com/u/4/app"):
                self.status_code = status_code
                self._chunks = list(chunks)
                self.headers = FakeHeaders(set_cookies)
                self.url = url

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise FakeHTTPStatusError(self)

            def iter_text(self):
                for ch in self._chunks:
                    yield ch

        class FakeHttpxClient:
            def __init__(self, response):
                self.response = response
                self.calls = []

            def stream(self, method, url, content=None, headers=None):
                self.calls.append((method, url, content, headers))
                return self.response

        inner1 = json.dumps(["pad" * 10, None, None, None, [[None, ["hel"]]]])
        inner2 = json.dumps(["pad" * 10, None, None, None, [[None, ["hello"]]]])
        line1 = json.dumps([["wrb.fr", None, inner1]]) + (" " * 200) + "\n"
        line2 = json.dumps([["wrb.fr", None, inner2]]) + (" " * 200) + "\n"

        ok_client = FakeHttpxClient(
            FakeStreamResponse(200, chunks=[line1, line2], set_cookies=["SIDCC=NEW_STREAM; Path=/"])
        )
        received = []
        with mock.patch("gemini_web2api.gemini.HAS_HTTPX", True), \
             mock.patch("gemini_web2api.gemini._get_httpx_client", return_value=ok_client), \
             mock.patch("gemini_web2api.gemini.load_cookie", side_effect=AssertionError("must not call load_cookie")):
            deltas = list(generate_stream("hi", 1, 4, session=sess, on_set_cookie=received.append))

        self.assertEqual(deltas, ["hel", "lo"])
        self.assertEqual(len(ok_client.calls), 1)
        method, url, content, hdrs = ok_client.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("/u/4/_/BardChatUi/", url)
        self.assertIn("bl=boq_live", url)
        self.assertEqual(hdrs["X-Goog-AuthUser"], "4")
        self.assertEqual(hdrs["Cookie"], sess.cookie_header)
        self.assertEqual(parse_qs(content)["at"], ["XSRF_S"])
        self.assertEqual(received, [["SIDCC=NEW_STREAM; Path=/"]])

        client_429 = FakeHttpxClient(FakeStreamResponse(429))
        with mock.patch("gemini_web2api.gemini.HAS_HTTPX", True), \
             mock.patch("gemini_web2api.gemini._get_httpx_client", return_value=client_429):
            with self.assertRaises(UpstreamRateLimited):
                list(generate_stream("hi", 1, 4, session=sess))
        self.assertEqual(len(client_429.calls), 1)

        client_401 = FakeHttpxClient(FakeStreamResponse(401))
        with mock.patch("gemini_web2api.gemini.HAS_HTTPX", True), \
             mock.patch("gemini_web2api.gemini._get_httpx_client", return_value=client_401):
            with self.assertRaises(UpstreamAuthError):
                list(generate_stream("hi", 1, 4, session=sess))
        self.assertEqual(len(client_401.calls), 1)


class MultimodalSessionTests(unittest.TestCase):
    def setUp(self):
        self.original_config = dict(CONFIG)
        self.original_global_cache = dict(multimodal._page_tokens_cache)
        CONFIG["log_requests"] = False
        multimodal._page_tokens_cache.clear()
        multimodal._page_tokens_cache.update({"tokens": {}, "ts": 0})
        with multimodal._session_page_tokens_lock:
            multimodal._session_page_tokens_cache.clear()

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.original_config)
        multimodal._page_tokens_cache.clear()
        multimodal._page_tokens_cache.update(self.original_global_cache)
        with multimodal._session_page_tokens_lock:
            multimodal._session_page_tokens_cache.clear()

    def _make_session(self, email, u_index):
        return SessionInfo(
            account=Account(email=email, u_index=u_index),
            cookie_header=f"SID=SID_{u_index}; SAPISID=SAP_{u_index}",
            xsrf=f"XSRF_{u_index}",
            bl="boq_live",
            sapisid=f"SAP_{u_index}",
            fetched_at=100.0,
        )

    def test_cached_page_tokens_isolated_per_session(self):
        sess_a = self._make_session("a@gmail.com", 4)
        sess_b = self._make_session("b@gmail.com", 2)
        seen_urls = []

        def fake_urlopen(req, context=None, timeout=30):
            seen_urls.append(req.full_url)
            resp = mock.MagicMock()
            if "/u/4/app" in req.full_url:
                html = '"qKIAYe":"push_A","Ylro7b":"pctx_A"'
            else:
                html = '"qKIAYe":"push_B","Ylro7b":"pctx_B"'
            resp.read.return_value = html.encode("utf-8")
            return resp

        with mock.patch("gemini_web2api.multimodal.urllib.request.urlopen", side_effect=fake_urlopen), \
             mock.patch("gemini_web2api.multimodal.load_cookie", side_effect=AssertionError("must not call load_cookie")):
            tok_a1 = multimodal._cached_page_tokens(sess_a)
            tok_b1 = multimodal._cached_page_tokens(sess_b)
            tok_a2 = multimodal._cached_page_tokens(sess_a)

        self.assertEqual(tok_a1, {"push_id": "push_A", "pctx": "pctx_A"})
        self.assertEqual(tok_b1, {"push_id": "push_B", "pctx": "pctx_B"})
        self.assertEqual(tok_a2, tok_a1)
        self.assertEqual(
            seen_urls,
            [
                "https://gemini.google.com/u/4/app",
                "https://gemini.google.com/u/2/app",
            ],
        )
        self.assertEqual(multimodal._page_tokens_cache, {"tokens": {}, "ts": 0})

    def test_upload_image_with_session_uses_session_headers_and_classifies_401_429(self):
        sess = self._make_session("a@gmail.com", 4)
        with multimodal._session_page_tokens_lock:
            multimodal._session_page_tokens_cache[("a@gmail.com", 4)] = {
                "tokens": {"push_id": "push_4", "pctx": "pctx_4"},
                "ts": 10**12,
            }

        captured_reqs = []

        def fake_urlopen(req, context=None, timeout=30):
            captured_reqs.append(req)
            resp = mock.MagicMock()
            if req.full_url == "https://content-push.googleapis.com/upload/":
                resp.headers = {"X-Goog-Upload-URL": "https://content-push.googleapis.com/upload/session-1"}
                return resp
            resp.read.return_value = b"/uploaded/ref-4"
            return resp

        with mock.patch("gemini_web2api.multimodal.time.time", return_value=1700000123), \
             mock.patch("gemini_web2api.multimodal.urllib.request.urlopen", side_effect=fake_urlopen), \
             mock.patch("gemini_web2api.multimodal.load_cookie", side_effect=AssertionError("must not call load_cookie")):
            ref = multimodal.upload_image(b"\x89PNG\r\n\x1a\n", "pic.png", "image/png", session=sess)

        self.assertEqual(ref, "/uploaded/ref-4")
        start_headers = dict(captured_reqs[0].header_items())
        self.assertEqual(start_headers["Cookie"], "SID=SID_4; SAPISID=SAP_4")
        self.assertEqual(start_headers["X-goog-authuser"], "4")
        self.assertEqual(start_headers["Push-id"], "push_4")
        self.assertEqual(start_headers["X-client-pctx"], "pctx_4")
        self.assertTrue(start_headers["Authorization"].startswith("SAPISIDHASH "))

        for code, exc_cls in [(401, UpstreamAuthError), (403, UpstreamAuthError), (429, UpstreamRateLimited)]:
            err = urllib.error.HTTPError(
                "https://content-push.googleapis.com/upload/",
                code,
                "Err",
                Message(),
                io.BytesIO(b""),
            )
            with mock.patch("gemini_web2api.multimodal.urllib.request.urlopen", side_effect=err):
                with self.assertRaises(exc_cls):
                    multimodal.upload_image(b"\x89PNG\r\n\x1a\n", "pic.png", "image/png", session=sess)


if __name__ == "__main__":
    unittest.main()


class ForbiddenAccountsConfigTests(unittest.TestCase):
    def test_forbidden_accounts_key_blocks_listed_email(self):
        cfg = dict(
            DEFAULT_CONFIG,
            accounts=["a@gmail.com:1", "never-use@gmail.com:2"],
            forbidden_accounts=["Never-Use@gmail.com"],
            cookie_source="cdp",
        )
        with self.assertRaisesRegex(ValueError, "never-use@gmail.com"):
            validate_multi_account_config(cfg)

    def test_default_config_has_empty_forbidden_accounts(self):
        self.assertEqual(DEFAULT_CONFIG["forbidden_accounts"], [])
