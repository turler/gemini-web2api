"""Generated-image output: extraction, authenticated download, history stripping."""
import base64
import json
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gemini_web2api import gemini

RAW = (Path(__file__).parent / "fixtures" / "image_generation_response.txt").read_text()
URL = "https://lh3.googleusercontent.com/gg-dl/REDACTED"
PNG = b"\x89PNG fake"
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode()
SESSION = SimpleNamespace(
    cookie_header="SID=a; OSID=b; __Secure-OSID=c; COMPASS=d",
    account=SimpleNamespace(u_index=6),
)


def fake_host(seen):
    """Mimic the live chain: lh3 -> work.fife (needs cookies) -> lh3 bytes."""
    def open_once(url, headers):
        seen.append((url, headers.get("Cookie")))
        if len(seen) == 1:
            return 302, {"Location": "https://work.fife.usercontent.google.com/rd"}, b""
        if len(seen) == 2:
            return 302, {"Location": "https://lh3.googleusercontent.com/rd"}, b""
        return 200, {"Content-Type": "image/png"}, PNG
    return open_once


class ImageOutputTests(unittest.TestCase):
    def test_extracts_real_url(self):
        line = RAW.split("\n")[2]
        self.assertEqual(gemini._extract_image_urls_from_line(line), [URL])

    def test_extracts_sparse_form(self):
        arr = json.loads(RAW.split("\n")[2])
        inner = json.loads(arr[0][2])
        inner[4][0][12] = [None, {"8": inner[4][0][12][7]}]
        arr[0][2] = json.dumps(inner)
        self.assertEqual(gemini._extract_image_urls_from_line(json.dumps(arr)), [URL])

    def test_download_authuser_and_cookie_scope(self):
        seen = []
        with mock.patch.object(gemini, "_open_once", fake_host(seen)):
            self.assertEqual(gemini._download_image(URL, SESSION), DATA_URL)
        query = urllib.parse.urlparse(seen[0][0]).query
        self.assertEqual(seen[0][0].split("?")[0], URL + "=s2048-rj")
        self.assertEqual(query, "authuser=6")
        # Cookies only to *.google.com, without the other-app cookies.
        self.assertEqual([c for _, c in seen], [None, "SID=a", None])

    def test_download_rejects_foreign_redirect(self):
        hop = lambda url, headers: (302, {"Location": "https://evil.example/x"}, b"")
        with mock.patch.object(gemini, "_open_once", hop):
            with self.assertRaises(gemini.UpstreamError):
                gemini._download_image(URL, SESSION)

    def _generate(self, open_once):
        resp = mock.Mock(headers={})
        resp.read.return_value = RAW.encode()
        resp.geturl.return_value = "https://gemini.google.com/x"
        with mock.patch.object(gemini.urllib.request, "urlopen", return_value=resp), \
                mock.patch.object(gemini, "_get_url", return_value="https://gemini.google.com/x"), \
                mock.patch.object(gemini, "_build_headers", return_value={}), \
                mock.patch.object(gemini, "_build_payload", return_value=""), \
                mock.patch.dict(gemini.CONFIG, {"proxy": None}), \
                mock.patch.object(gemini, "_open_once", open_once):
            return gemini.generate("draw", 1, 0, session=SESSION)

    def test_generate_replaces_placeholder(self):
        self.assertEqual(self._generate(fake_host([])), f"![generated image]({DATA_URL})")

    def test_generate_download_failure_is_not_an_error(self):
        text = self._generate(lambda url, headers: (403, {}, b""))
        self.assertEqual(text, gemini._IMAGE_FAILED)

    @unittest.skipUnless(gemini.HAS_HTTPX, "httpx not installed")
    def test_stream_emits_image_in_small_chunks(self):
        resp = mock.MagicMock(status_code=200, headers={}, url="https://gemini.google.com/x")
        resp.iter_text.return_value = iter([RAW])
        client = mock.MagicMock()
        client.stream.return_value.__enter__.return_value = resp
        big = "data:image/jpeg;base64," + "A" * 50000
        with mock.patch.object(gemini, "_get_httpx_client", return_value=client), \
                mock.patch.object(gemini, "_get_url", return_value="u"), \
                mock.patch.object(gemini, "_build_headers", return_value={}), \
                mock.patch.object(gemini, "_build_payload", return_value=""), \
                mock.patch.object(gemini, "_download_image", return_value=big):
            deltas = list(gemini.generate_stream("draw", 1, 0, session=SESSION))
        self.assertLessEqual(max(map(len, deltas)), 16000)
        self.assertEqual("".join(deltas).strip(), f"![generated image]({big})")

    def test_history_image_not_resent_upstream(self):
        body = gemini._build_payload(f"before ![generated image]({DATA_URL}) after", 1, 0)
        self.assertNotIn("base64", urllib.parse.unquote_plus(body))
        self.assertEqual(gemini.visible_len(f"![generated image]({DATA_URL})"), len("[generated image]"))


if __name__ == "__main__":
    unittest.main()
