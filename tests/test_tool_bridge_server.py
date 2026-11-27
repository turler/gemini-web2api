"""Server integration tests and non-tool golden tests for the Go tool bridge (S2)."""
import base64
import http.client
import json
import os
import threading
import unittest
from unittest import mock

from gemini_web2api.accounts import Account, AccountPool
from gemini_web2api.config import CONFIG
from gemini_web2api.gemini import UpstreamRateLimited
from gemini_web2api.server import GeminiHandler, MultiAccountRuntime, ThreadedServer
from gemini_web2api.session import SessionInfo
from gemini_web2api.tools import (
    _compress_b64_if_needed,
    _decode_data_url,
    _image_from_part,
    _image_from_url,
    google_contents_to_prompt,
    messages_to_prompt,
)


class NoToolGoldenPromptTests(unittest.TestCase):
    """AC-10: non-tool prompts remain byte-identical to main (eb35020)."""

    def test_no_tools_prompts_byte_identical_golden(self):
        chat_prompt, chat_images = messages_to_prompt([
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"},
            {"role": "user", "content": "How are you?"},
        ])
        self.assertEqual(
            chat_prompt,
            "[System instruction]: Be concise.\n\nHello\n\n[Assistant]: Hi there!\n\nHow are you?",
        )
        self.assertEqual(chat_images, [])

        responses_prompt, responses_images = messages_to_prompt([
            {"role": "system", "content": "Follow rules."},
            {"role": "user", "content": "Summarize."},
        ])
        self.assertEqual(
            responses_prompt,
            "[System instruction]: Follow rules.\n\nSummarize.",
        )
        self.assertEqual(responses_images, [])

        google_prompt, google_images = google_contents_to_prompt({
            "systemInstruction": {"parts": [{"text": "You are helpful."}]},
            "contents": [
                {"role": "user", "parts": [{"text": "Hi"}]},
                {"role": "model", "parts": [{"text": "Hello!"}]},
                {"role": "user", "parts": [{"text": "Bye"}]},
            ],
        })
        self.assertEqual(
            google_prompt,
            "You are helpful.\n\nHi\n\n[Assistant]: Hello!\n\nBye",
        )
        self.assertEqual(google_images, [])

        google_none_prompt, google_none_images = google_contents_to_prompt({
            "systemInstruction": {"parts": [{"text": "Sys."}]},
            "contents": [{"role": "user", "parts": [{"text": "Hi"}]}],
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "get_weather",
                            "description": "Get weather",
                            "parameters": {"type": "object"},
                        }
                    ]
                }
            ],
            "toolConfig": {"functionCallingConfig": {"mode": "NONE"}},
        })
        self.assertEqual(google_none_prompt, "Sys.\n\nHi")
        self.assertEqual(google_none_images, [])

    def test_tools_image_helpers_preserved(self):
        raw = b"fake png bytes"
        b64 = base64.b64encode(raw).decode("ascii")
        self.assertEqual(_compress_b64_if_needed(b64), b64)
        self.assertEqual(_decode_data_url(f"data:image/png;base64,{b64}"), (raw, "image/png"))
        self.assertEqual(
            _image_from_url("https://example.com/pic.png"),
            ("https://example.com/pic.png", "image/png"),
        )
        self.assertEqual(
            _image_from_part({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}),
            (raw, "image/png"),
        )


if __name__ == "__main__":
    unittest.main()
