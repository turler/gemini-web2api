"""Tests for Gemini Web dynamic model catalog discovery, parsing, resolution, and cache."""
from __future__ import annotations

import io
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.parse

from gemini_web2api.catalog import (
    AccountCatalogs,
    CatalogError,
    CatalogModel,
    CatalogSessionError,
    ModelSelectionError,
    fetch_catalog,
    parse_catalog,
    parse_thinking,
    resolve,
)
from gemini_web2api.session import SessionInfo

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "otAQ7b_answer.txt"

LEGACY_MODEL_NAMES = (
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-thinking",
    "gemini-3.5-flash-thinking-lite",
    "gemini-3.1-pro",
    "gemini-3.1-pro-enhanced",
    "gemini-flash-lite",
)


def _make_entry(
    model_id,
    *,
    category=None,
    cat_alt=None,
    display=None,
    display_alt=None,
    number=None,
    number_alt=None,
) -> list:
    entry = [None] * 20
    entry[0] = model_id
    entry[1] = category
    entry[9] = number_alt
    entry[10] = cat_alt
    entry[11] = display
    entry[17] = number
    entry[19] = display_alt
    return entry


def _make_rpc_body(
    entries,
    *,
    status_code=None,
    tiers=None,
    caps=None,
    record_error=None,
    rpc_kind: str = "wrb.fr",
    length_prefixed: bool = True,
) -> str:
    status = [None] * 25
    status[14] = status_code
    status[15] = entries
    status[16] = tiers
    status[17] = caps
    payload = json.dumps(status) if entries is not None or status_code is not None or tiers is not None or caps is not None else None
    rec = [rpc_kind, "otAQ7b", payload, None, None, record_error, "generic"]
    frame = json.dumps([rec])
    if length_prefixed:
        return f")]}}'\n\n{len(frame)}\n{frame}"
    return f")]}}'\n{frame}\n"


class CatalogParseAndResolveTests(unittest.TestCase):
    def _fixture_models(self) -> tuple[list[CatalogModel], list[str]]:
        return parse_catalog(FIXTURE_PATH.read_text(encoding="utf-8"))

    def test_parse_catalog_fixture_pinned(self):
        models, skipped = self._fixture_models()
        self.assertEqual(skipped, [])
        self.assertEqual(len(models), 4)

        expected = [
            CatalogModel(
                name="gemini-auto",
                model_id="8c46e95b1a07cecc",
                number=6,
                capacity=2,
                capacity_field=12,
                display="Auto",
                category="Auto",
                aliases=("8c46e95b1a07cecc", "auto"),
            ),
            CatalogModel(
                name="gemini-everyday-help",
                model_id="56fdd199312815e2",
                number=1,
                capacity=2,
                capacity_field=12,
                display="Everyday help",
                category="4 Hydrogen",
                aliases=(
                    "56fdd199312815e2",
                    "4 hydrogen",
                    "4-hydrogen",
                    "gemini-4-hydrogen",
                    "everyday help",
                    "everyday-help",
                ),
            ),
            CatalogModel(
                name="gemini-deeper-analysis",
                model_id="e6fa609c3fa255c0",
                number=3,
                capacity=2,
                capacity_field=12,
                display="Deeper analysis",
                category="Neon",
                aliases=(
                    "e6fa609c3fa255c0",
                    "neon",
                    "gemini-neon",
                    "deeper analysis",
                    "deeper-analysis",
                ),
            ),
            CatalogModel(
                name="gemini-code-complex-work",
                model_id="95a4c0abcba24364",
                number=8,
                capacity=2,
                capacity_field=12,
                display="Code & complex work",
                category="Carbon",
                aliases=(
                    "95a4c0abcba24364",
                    "carbon",
                    "gemini-carbon",
                    "code & complex work",
                    "code-complex-work",
                ),
            ),
        ]
        self.assertEqual(models, expected)

    def test_uses_account_model_identity(self):
        entries = [
            _make_entry(
                [["1111222233334444"]],
                category="Thinking",
                display="Gemini 3.0 Fast",
                number=5,
            ),
            _make_entry(
                "5555666677778888",
                category="Pro",
                display="Gemini",
                number=2,
            ),
        ]
        body = _make_rpc_body(entries, tiers=[8])
        models, skipped = parse_catalog(body)
        self.assertEqual(skipped, [])
        self.assertEqual(len(models), 2)

        m0 = models[0]
        self.assertEqual(m0.model_id, "1111222233334444")
        self.assertEqual(m0.name, "gemini-3.0-fast")
        self.assertEqual(m0.number, 5)
        self.assertIn("gemini-3.0-thinking", m0.aliases)
        self.assertIn("thinking", m0.aliases)
        self.assertIn("gemini-thinking", m0.aliases)
        self.assertNotIn("gemini-3.0-fast", m0.aliases)

        m1 = models[1]
        self.assertEqual(m1.name, "gemini")
        self.assertIn("gemini-pro", m1.aliases)

    def test_reads_account_capacity(self):
        cases = [
            # (tiers, caps, expected_capacity, expected_field)
            ([21, 22, 16, 8], [115, 106, 19], 1, 13),
            ([22, 16, 8], [115, 106, 19], 2, 13),
            ([16, 8], [115, 106, 19], 4, 12),
            ([16, 8], [106, 19], 3, 12),
            ([8], [106, 19], 3, 12),
            ([8], [19], 2, 12),
            ([], [19], 2, 12),
            ([0, 38], [1, 2, 3], 1, 12),
            (None, None, 1, 12),
        ]
        for tiers, caps, exp_cap, exp_field in cases:
            with self.subTest(tiers=tiers, caps=caps):
                body = _make_rpc_body(
                    [_make_entry("aaaa1111bbbb2222", category="Auto", display="Auto", number=6)],
                    tiers=tiers,
                    caps=caps,
                )
                models, skipped = parse_catalog(body)
                self.assertEqual(skipped, [])
                self.assertEqual(models[0].capacity, exp_cap)
                self.assertEqual(models[0].capacity_field, exp_field)

    def test_handles_alternate_rpc_fields(self):
        entries = [
            _make_entry(
                "alt1111122223333",
                category=None,
                cat_alt="Alt Category",
                display=None,
                display_alt="Alt Display",
                number=None,
                number_alt=7,
            ),
            _make_entry(
                "alt4444455556666",
                category="Only Cat",
                display=None,
                display_alt=None,
                number=None,
                number_alt=None,
            ),
        ]
        body = _make_rpc_body(entries, length_prefixed=False)
        models, skipped = parse_catalog(body)
        self.assertEqual(skipped, [])
        self.assertEqual(len(models), 2)

        self.assertEqual(models[0].category, "Alt Category")
        self.assertEqual(models[0].display, "Alt Display")
        self.assertEqual(models[0].number, 7)
        self.assertEqual(models[0].name, "gemini-alt-display")

        self.assertEqual(models[1].category, "Only Cat")
        self.assertEqual(models[1].display, "Only Cat")
        self.assertEqual(models[1].number, 1)
        self.assertEqual(models[1].name, "gemini-only-cat")

    def test_rejects_unavailable_sessions(self):
        entry = _make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6)

        # status[14] == 1000 is allowed
        models, _ = parse_catalog(_make_rpc_body([entry], status_code=1000))
        self.assertEqual(len(models), 1)

        # status[14] == 1040 -> CatalogError(session_rejected=False)
        with self.assertRaises(CatalogError) as ctx_1040:
            parse_catalog(_make_rpc_body([entry], status_code=1040))
        self.assertFalse(ctx_1040.exception.session_rejected)
        self.assertNotIsInstance(ctx_1040.exception, CatalogSessionError)

        # record[5] non-zero -> CatalogSessionError(session_rejected=True)
        secret_marker = "SECRET_TOKEN_SHOULD_NOT_APPEAR"
        with self.assertRaises(CatalogSessionError) as ctx_rec5:
            parse_catalog(_make_rpc_body([entry], record_error=[7, secret_marker]))
        self.assertTrue(ctx_rec5.exception.session_rejected)
        self.assertNotIn(secret_marker, str(ctx_rec5.exception))

        # "er" record with non-zero code -> CatalogSessionError(session_rejected=True)
        with self.assertRaises(CatalogSessionError) as ctx_er:
            parse_catalog(_make_rpc_body(None, rpc_kind="er", record_error=[16, secret_marker]))
        self.assertTrue(ctx_er.exception.session_rejected)
        self.assertNotIn(secret_marker, str(ctx_er.exception))

    def test_parse_catalog_status14_invalid_types_do_not_interpolate(self):
        entry = _make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6)
        # Valid int != 1000 formats status code
        with self.assertRaises(CatalogError) as ctx_int:
            parse_catalog(_make_rpc_body([entry], status_code=1040))
        self.assertEqual(str(ctx_int.exception), "account cannot select models (status=1040)")
        self.assertFalse(ctx_int.exception.session_rejected)

        # Non-int or bool values must NOT be interpolated raw
        invalid_values = [
            True,
            False,
            "SECRET_STATUS_TOKEN",
            ["SECRET_LIST_VAL"],
            {"secret": "SECRET_DICT_VAL"},
            1000.0,
        ]
        for bad_val in invalid_values:
            with self.subTest(status14=bad_val):
                with self.assertRaises(CatalogError) as ctx:
                    parse_catalog(_make_rpc_body([entry], status_code=bad_val))
                self.assertEqual(str(ctx.exception), "account cannot select models (invalid status)")
                self.assertFalse(ctx.exception.session_rejected)
                self.assertNotIn("SECRET", str(ctx.exception))

    def test_canonical_name_fallback_and_slugged_collision_suffix(self):
        entries = [
            # Display has no slug chars -> falls back to _slug(category)
            _make_entry("1111aaaa2222bbbb", category="Neon", display="!!!", number=3),
            # Both display and category have no slug chars -> falls back to _slug(model_id)
            _make_entry("ID/1234_ABCD", category="???", display="***", number=4),
            # Colliding canonical base with non-alnum model_ids -> suffix uses _slug(model_id)[:8]
            _make_entry("AA/BB 11223344", category="Pro", display="Pro", number=5),
            _make_entry("CC/DD 55667788", category="Pro", display="Pro", number=6),
        ]
        models, skipped = parse_catalog(_make_rpc_body(entries))
        self.assertEqual(skipped, [])
        self.assertEqual(
            [m.name for m in models],
            [
                "gemini-neon",
                "gemini-id-1234-abcd",
                "gemini-pro-aa-bb-11",
                "gemini-pro-cc-dd-55",
            ],
        )

    def test_rejects_missing_or_malformed_discovery(self):
        bad_bodies = [
            "",
            "   ",
            ")]}'\nnot-json-at-all",
            ")]}'\n\n15\n[[\"wrb.fr\",\"other\",\"[]\"]]",
            ")]}}'\n[[\"wrb.fr\",\"otAQ7b\",\"{\\\"not\\\": \\\"a list\\\"}\"]]",
            ")]}'\n[[\"wrb.fr\",\"otAQ7b\",\"[null]\"]]",
            ")]}'\n[[\"wrb.fr\",\"otAQ7b\",\"not-json\"]]",
            _make_rpc_body("not-a-list"),
            _make_rpc_body([]),
        ]
        for body in bad_bodies:
            with self.subTest(body=body[:40]):
                with self.assertRaises(CatalogError) as ctx:
                    parse_catalog(body)
                self.assertFalse(ctx.exception.session_rejected)

    def test_rejects_invalid_model_numbers(self):
        bad_numbers = [0, -1, "x", True, False, 1.5]
        entries = [
            _make_entry(f"badnum{i:010d}", category="Cat", display=f"Disp {i}", number=val)
            for i, val in enumerate(bad_numbers)
        ]
        # All invalid -> raises CatalogError
        with self.assertRaises(CatalogError):
            parse_catalog(_make_rpc_body(entries))

        # Invalid in [9] when [17] is None is also rejected
        entries_alt = [
            _make_entry("badalt0000000001", category="Cat", display="Bad Alt", number=None, number_alt=0),
            _make_entry("good000000000001", category="Auto", display="Auto", number=6),
        ]
        models, skipped = parse_catalog(_make_rpc_body(entries_alt))
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0].model_id, "good000000000001")
        self.assertEqual(len(skipped), 1)
        self.assertIn("invalid model number", skipped[0].lower())

    def test_reports_skipped_entries(self):
        entries = [
            _make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6),
            "not-a-list-entry",
            _make_entry("", category="Missing ID", display="Missing ID", number=1),
            _make_entry("8C46E95B1A07CECC", category="Auto Dup", display="Auto Dup", number=6),
            _make_entry("emptyname0000001", category="", display="", number=2),
            _make_entry("badnum0000000001", category="Bad", display="Bad", number=-3),
        ]
        models, skipped = parse_catalog(_make_rpc_body(entries))
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0].model_id, "8c46e95b1a07cecc")
        self.assertEqual(len(skipped), 5)

    def test_resolve_never_falls_back_from_pro(self):
        models, _ = parse_catalog(
            _make_rpc_body(
                [
                    _make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6),
                    _make_entry("56fdd199312815e2", category="Fast", display="Everyday help", number=1),
                ]
            )
        )
        with self.assertRaises(ModelSelectionError) as ctx:
            resolve("gemini-pro", models)
        self.assertFalse(ctx.exception.unavailable)
        self.assertIn("gemini-auto", str(ctx.exception))
        self.assertIn("gemini-everyday-help", str(ctx.exception))

    def test_explains_auto_only_accounts(self):
        models, _ = parse_catalog(
            _make_rpc_body(
                [_make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6)]
            )
        )
        with self.assertRaises(ModelSelectionError) as ctx:
            resolve("gemini-pro", models)
        self.assertFalse(ctx.exception.unavailable)
        msg = str(ctx.exception)
        self.assertIn("gemini-auto", msg)
        self.assertIn("reasoning_effort", msg)

    def test_rejects_ambiguous_aliases(self):
        models, skipped = parse_catalog(
            _make_rpc_body(
                [
                    _make_entry("aaaa1111bbbb2222", category="Pro", display="Pro", number=3),
                    _make_entry("cccc3333dddd4444", category="Pro", display="Pro", number=8),
                ]
            )
        )
        self.assertEqual(skipped, [])
        self.assertEqual([m.name for m in models], ["gemini-pro-aaaa1111", "gemini-pro-cccc3333"])

        with self.assertRaises(ModelSelectionError) as ctx:
            resolve("gemini-pro", models)
        self.assertFalse(ctx.exception.unavailable)
        msg = str(ctx.exception)
        self.assertIn("ambiguous", msg.lower())
        self.assertIn("gemini-pro-aaaa1111", msg)
        self.assertIn("gemini-pro-cccc3333", msg)

        self.assertEqual(resolve("gemini-pro-aaaa1111", models).model_id, "aaaa1111bbbb2222")
        self.assertEqual(resolve("gemini-pro-cccc3333", models).model_id, "cccc3333dddd4444")

    def test_prefers_canonical_names_over_display_aliases(self):
        models, skipped = parse_catalog(
            _make_rpc_body(
                [
                    _make_entry("1111aaaa2222bbbb", category="Fast", display="Fast", number=1),
                    _make_entry("3333cccc4444dddd", category="Fast", display="Everyday", number=2),
                ]
            )
        )
        self.assertEqual(skipped, [])
        self.assertEqual(models[0].name, "gemini-fast")
        self.assertEqual(models[1].name, "gemini-everyday")
        self.assertIn("gemini-fast", models[1].aliases)

        chosen = resolve("gemini-fast", models)
        self.assertEqual(chosen.model_id, "1111aaaa2222bbbb")

    def test_does_not_invent_legacy_aliases(self):
        models, _ = self._fixture_models()
        for legacy in LEGACY_MODEL_NAMES:
            with self.subTest(legacy=legacy):
                with self.assertRaises(ModelSelectionError) as ctx:
                    resolve(legacy, models)
                self.assertFalse(ctx.exception.unavailable)

    def test_without_models_is_unavailable(self):
        with self.assertRaises(ModelSelectionError) as ctx:
            resolve("gemini-auto", [])
        self.assertTrue(ctx.exception.unavailable)
        self.assertIn("unavailable", str(ctx.exception).lower())

    def test_resolve_fixture_neon_aliases_and_id(self):
        models, _ = self._fixture_models()
        for query in ("gemini-neon", "e6fa609c3fa255c0", "gemini-deeper-analysis", "  Neon  "):
            with self.subTest(query=query):
                chosen = resolve(query, models)
                self.assertEqual(chosen.model_id, "e6fa609c3fa255c0")
                self.assertEqual(chosen.name, "gemini-deeper-analysis")

    def test_parse_thinking_levels_and_invalid(self):
        for val in (None, "", "   ", "none", "minimal", "low", " LOW ", "None"):
            self.assertEqual(parse_thinking(val), 1, msg=f"effort={val!r}")
        for val in ("medium", "MEDIUM", " medium "):
            self.assertEqual(parse_thinking(val), 4, msg=f"effort={val!r}")
        for val in ("high", "xhigh", "HIGH", "XHigh"):
            self.assertEqual(parse_thinking(val), 2, msg=f"effort={val!r}")
        for bad in ("bogus", "ultra", "max", "2"):
            with self.assertRaises(ValueError):
                parse_thinking(bad)


def _make_session_info(
    *,
    email: str = "acct-a@example.com",
    u_index: int = 4,
    cookie_header: str = "SID=SECRET_SID_VAL; SAPISID=SECRET_SAPISID_VAL",
    xsrf: str = "SECRET_XSRF_TOKEN",
    bl: str = "boq_gemini-web-uiserver_20261127.01_p0",
    sapisid: str | None = "SECRET_SAPISID_VAL",
    sid: str | None = "-9876543210",
    gen_id: str = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE",
) -> SessionInfo:
    return SessionInfo(
        account=SimpleNamespace(email=email, u_index=u_index),
        cookie_header=cookie_header,
        xsrf=xsrf,
        bl=bl,
        sapisid=sapisid,
        fetched_at=100.0,
        sid=sid,
        gen_id=gen_id,
    )


class CatalogFetchAndCacheTests(unittest.TestCase):
    def test_fetch_sends_authenticated_rpc(self):
        fixture_text = FIXTURE_PATH.read_text(encoding="utf-8")
        captured: list[tuple[str, dict[str, str], str]] = []

        def fake_post(url: str, headers: dict[str, str], body: str) -> tuple[int, str]:
            captured.append((url, headers, body))
            return 200, fixture_text

        sinfo4 = _make_session_info(u_index=4, sid="-9876543210")
        models4, skipped4 = fetch_catalog(sinfo4, http_post=fake_post)
        self.assertEqual(len(models4), 4)
        self.assertEqual(skipped4, [])

        url4, hdr4, body4 = captured[0]
        parsed4 = urllib.parse.urlparse(url4)
        self.assertEqual(parsed4.scheme, "https")
        self.assertEqual(parsed4.netloc, "gemini.google.com")
        self.assertEqual(parsed4.path, "/u/4/_/BardChatUi/data/batchexecute")
        qs4 = urllib.parse.parse_qs(parsed4.query)
        self.assertEqual(qs4["rpcids"], ["otAQ7b"])
        self.assertEqual(qs4["hl"], ["en"])
        self.assertEqual(qs4["rt"], ["c"])
        self.assertEqual(qs4["source-path"], ["/u/4/app"])
        self.assertEqual(qs4["bl"], [sinfo4.bl])
        self.assertEqual(qs4["f.sid"], ["-9876543210"])
        self.assertRegex(qs4["_reqid"][0], r"^\d{5}$")

        form4 = urllib.parse.parse_qs(body4)
        self.assertEqual(form4["f.req"], ['[[["otAQ7b","[]",null,"generic"]]]'])
        self.assertEqual(form4["at"], [sinfo4.xsrf])

        self.assertEqual(hdr4["Content-Type"], "application/x-www-form-urlencoded;charset=UTF-8")
        self.assertEqual(hdr4["Origin"], "https://gemini.google.com")
        self.assertEqual(hdr4["Referer"], "https://gemini.google.com/u/4/app")
        self.assertEqual(hdr4["X-Same-Domain"], "1")
        self.assertEqual(hdr4["Cookie"], sinfo4.cookie_header)
        self.assertTrue(hdr4["Authorization"].startswith("SAPISIDHASH "))
        self.assertEqual(hdr4["X-Goog-AuthUser"], "4")
        self.assertEqual(hdr4["x-goog-ext-73010989-jspb"], "[0]")
        ext525 = json.loads(hdr4["x-goog-ext-525001261-jspb"])
        self.assertEqual(len(ext525), 17)
        self.assertEqual(ext525[0], 1)
        self.assertEqual(ext525[8], [4, 5, 6, 8])
        self.assertEqual(ext525[16], sinfo4.gen_id)
        self.assertEqual(
            hdr4["x-goog-ext-525001261-jspb"],
            json.dumps(ext525, separators=(",", ":")),
        )

        # u_index == 0 without sid or sapisid
        sinfo0 = _make_session_info(u_index=0, sid=None, sapisid=None)
        models0, _ = fetch_catalog(sinfo0, http_post=fake_post)
        self.assertEqual(len(models0), 4)
        url0, hdr0, _body0 = captured[1]
        parsed0 = urllib.parse.urlparse(url0)
        self.assertEqual(parsed0.path, "/_/BardChatUi/data/batchexecute")
        qs0 = urllib.parse.parse_qs(parsed0.query)
        self.assertEqual(qs0["source-path"], ["/app"])
        self.assertNotIn("f.sid", qs0)
        self.assertEqual(hdr0["Referer"], "https://gemini.google.com/app")
        self.assertNotIn("X-Goog-AuthUser", hdr0)
        self.assertNotIn("Authorization", hdr0)

    def test_reports_failures_without_session_values(self):
        sinfo = _make_session_info(
            cookie_header="SID=SUPER_SECRET_COOKIE; SAPISID=SUPER_SECRET_SAP",
            xsrf="SUPER_SECRET_AT",
            sapisid="SUPER_SECRET_SAP",
            sid="SUPER_SECRET_FSID",
        )
        secrets = (
            "SUPER_SECRET_COOKIE",
            "SUPER_SECRET_SAP",
            "SUPER_SECRET_AT",
            "SUPER_SECRET_FSID",
            "f.sid=",
            "rpcids=otAQ7b",
        )

        # HTTP 401 and 403 -> CatalogSessionError
        for status in (401, 403):
            with self.subTest(status=status):
                def post_err(url, _h, _b, code=status):
                    return code, f"echo {sinfo.cookie_header} {sinfo.xsrf} {sinfo.sid} {url}"

                with self.assertRaises(CatalogSessionError) as ctx:
                    fetch_catalog(sinfo, http_post=post_err)
                self.assertTrue(ctx.exception.session_rejected)
                msg = str(ctx.exception)
                for secret in secrets:
                    self.assertNotIn(secret, msg)

        # HTTP 500 -> CatalogError (not session_rejected)
        def post_500(url, _h, _b):
            return 500, f"err {sinfo.cookie_header} {sinfo.xsrf} {url}"

        with self.assertRaises(CatalogError) as ctx_500:
            fetch_catalog(sinfo, http_post=post_500)
        self.assertFalse(ctx_500.exception.session_rejected)
        for secret in secrets:
            self.assertNotIn(secret, str(ctx_500.exception))

        # Transport OSError carrying secrets -> wrapped CatalogError without secrets
        def post_oserr(url, _h, _b):
            raise OSError(f"boom {url} {sinfo.cookie_header} {sinfo.xsrf} {sinfo.sid}")

        with self.assertRaises(CatalogError) as ctx_os:
            fetch_catalog(sinfo, http_post=post_oserr)
        self.assertFalse(ctx_os.exception.session_rejected)
        for secret in secrets:
            self.assertNotIn(secret, str(ctx_os.exception))

    def test_default_http_post_enforces_8mib_cap_and_redacts_errors(self):
        sinfo = _make_session_info(sid="SECRET_FSID_123")
        oversized = b"x" * (8 * 1024 * 1024 + 10)

        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        fake_resp.status = 200
        fake_resp.geturl.return_value = "https://gemini.google.com/u/4/_/BardChatUi/data/batchexecute"
        fake_resp.read.side_effect = lambda n=-1: oversized[:n] if n >= 0 else oversized

        with mock.patch("gemini_web2api.catalog.urllib.request.urlopen", return_value=fake_resp):
            with self.assertRaises(CatalogError) as ctx_big:
                fetch_catalog(sinfo)
        self.assertIn("8 MiB", str(ctx_big.exception))
        self.assertFalse(ctx_big.exception.session_rejected)

        # Redirect to accounts.google.com -> CatalogSessionError
        redir_resp = mock.MagicMock()
        redir_resp.__enter__.return_value = redir_resp
        redir_resp.__exit__.return_value = False
        redir_resp.status = 200
        redir_resp.geturl.return_value = "https://accounts.google.com/v3/signin?continue=secret"
        redir_resp.read.return_value = b"<html>signin</html>"

        with mock.patch("gemini_web2api.catalog.urllib.request.urlopen", return_value=redir_resp):
            with self.assertRaises(CatalogSessionError) as ctx_redir:
                fetch_catalog(sinfo)
        self.assertTrue(ctx_redir.exception.session_rejected)

        # URLError carrying query string -> redacted
        url_err = urllib.error.URLError("failed on https://gemini.google.com/?f.sid=SECRET_FSID_123")
        with mock.patch("gemini_web2api.catalog.urllib.request.urlopen", side_effect=url_err):
            with self.assertRaises(CatalogError) as ctx_url:
                fetch_catalog(sinfo)
        self.assertNotIn("SECRET_FSID_123", str(ctx_url.exception))
        self.assertNotIn("f.sid=", str(ctx_url.exception))

    def test_account_catalogs_cache_ttl_failure_keeps_last_good_union_snapshot(self):
        now = [100.0]

        def clock() -> float:
            return now[0]

        body_a = _make_rpc_body(
            [
                _make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6),
                _make_entry("56fdd199312815e2", category="4 Hydrogen", display="Everyday help", number=1),
            ],
            tiers=[8],
        )
        body_b = _make_rpc_body(
            [
                _make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6),
                _make_entry("95a4c0abcba24364", category="Carbon", display="Code & complex work", number=8),
            ],
            tiers=[8],
        )

        fail_a = [False]
        calls: list[str] = []

        def fake_post(url: str, _h: dict[str, str], _b: str) -> tuple[int, str]:
            calls.append(url)
            if "/u/4/" in url:
                if fail_a[0]:
                    return 500, "SECRET_COOKIE_SHOULD_NOT_LEAK"
                return 200, body_a
            return 200, body_b

        sinfo_a = _make_session_info(email="acct-a@example.com", u_index=4)
        sinfo_b = _make_session_info(email="acct-b@example.com", u_index=2)
        catalogs = AccountCatalogs(http_post=fake_post, clock=clock, ttl_sec=60.0)

        # Initial refresh
        res_a = catalogs.refresh("acct-a@example.com", sinfo_a)
        self.assertEqual([m.name for m in res_a], ["gemini-auto", "gemini-everyday-help"])
        self.assertEqual(len(calls), 1)

        # Cached within TTL
        now[0] = 130.0
        self.assertEqual(
            [m.name for m in catalogs.models("acct-a@example.com")],
            ["gemini-auto", "gemini-everyday-help"],
        )
        self.assertEqual(len(calls), 1)

        # Stale (>= ttl_sec) triggers refresh; failure keeps last good list & records safe last_error
        now[0] = 165.0
        fail_a[0] = True
        kept = catalogs.models("acct-a@example.com")
        self.assertEqual(len(calls), 2)
        self.assertEqual([m.name for m in kept], ["gemini-auto", "gemini-everyday-help"])

        snap = catalogs.snapshot()
        self.assertEqual(snap["acct-a@example.com"]["count"], 2)
        self.assertEqual(snap["acct-a@example.com"]["age"], 65.0)
        self.assertIsNotNone(snap["acct-a@example.com"]["last_error"])
        self.assertIn("CatalogError", snap["acct-a@example.com"]["last_error"])
        self.assertNotIn("SECRET_COOKIE_SHOULD_NOT_LEAK", snap["acct-a@example.com"]["last_error"])

        # Direct refresh() re-raises on failure and still preserves last good list
        with self.assertRaises(CatalogError):
            catalogs.refresh("acct-a@example.com", sinfo_a)
        self.assertEqual(len(calls), 3)

        # Second account + union deduplicates preserving first-seen canonical order
        now[0] = 170.0
        catalogs.refresh("acct-b@example.com", sinfo_b)
        union_models = catalogs.union()
        self.assertEqual(
            [m.name for m in union_models],
            ["gemini-auto", "gemini-everyday-help", "gemini-code-complex-work"],
        )

        # Unknown account returns empty list
        self.assertEqual(catalogs.models("missing@example.com"), [])

    def test_default_http_post_closes_http_error(self):
        sinfo = _make_session_info()

        # Regular HTTP 500 HTTPError -> closed in finally
        fp_500 = io.BytesIO(b"upstream error")
        err_500 = urllib.error.HTTPError(
            "https://gemini.google.com/u/4/_/BardChatUi/data/batchexecute",
            500,
            "Internal Server Error",
            hdrs={},
            fp=fp_500,
        )
        with mock.patch("gemini_web2api.catalog.urllib.request.urlopen", side_effect=err_500):
            with self.assertRaises(CatalogError) as ctx_500:
                fetch_catalog(sinfo)
        self.assertFalse(ctx_500.exception.session_rejected)
        self.assertTrue(fp_500.closed)

        # Redirected HTTPError to accounts.google.com -> closed in finally
        fp_redir = io.BytesIO(b"signin")
        err_redir = urllib.error.HTTPError(
            "https://accounts.google.com/v3/signin?continue=secret",
            403,
            "Forbidden",
            hdrs={},
            fp=fp_redir,
        )
        with mock.patch("gemini_web2api.catalog.urllib.request.urlopen", side_effect=err_redir):
            with self.assertRaises(CatalogSessionError) as ctx_redir:
                fetch_catalog(sinfo)
        self.assertTrue(ctx_redir.exception.session_rejected)
        self.assertTrue(fp_redir.closed)

    def test_account_catalogs_retry_backoff_and_coalescing(self):
        now = [100.0]

        def clock() -> float:
            return now[0]

        body_ok = _make_rpc_body(
            [_make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6)],
            tiers=[8],
        )
        sinfo = _make_session_info(email="acct-a@example.com", u_index=4)

        # Case 1: initial discovery fails (fetched_at is None) -> backoff limits models() POSTs
        post_count = [0]

        def always_fail(_url, _h, _b):
            post_count[0] += 1
            return 500, "err"

        catalogs = AccountCatalogs(
            http_post=always_fail, clock=clock, ttl_sec=60.0, retry_backoff_sec=45.0
        )
        with self.assertRaises(CatalogError):
            catalogs.refresh("acct-a@example.com", sinfo)
        self.assertEqual(post_count[0], 1)

        # Repeated models() calls within retry_backoff_sec make 0 additional POSTs
        now[0] = 110.0
        self.assertEqual(catalogs.models("acct-a@example.com"), [])
        now[0] = 144.9
        self.assertEqual(catalogs.models("acct-a@example.com"), [])
        self.assertEqual(post_count[0], 1)

        # Once retry_backoff_sec elapses, models() triggers 1 POST, then backs off again
        now[0] = 145.0
        self.assertEqual(catalogs.models("acct-a@example.com"), [])
        self.assertEqual(post_count[0], 2)
        now[0] = 160.0
        self.assertEqual(catalogs.models("acct-a@example.com"), [])
        self.assertEqual(post_count[0], 2)

        # Explicit refresh() always fetches even within backoff
        with self.assertRaises(CatalogError):
            catalogs.refresh("acct-a@example.com", sinfo)
        self.assertEqual(post_count[0], 3)

        # Case 2: stale refresh fails after prior success -> 1 POST within backoff, 2nd after
        now[0] = 200.0
        fail_mode = [False]
        stale_posts = [0]

        def toggle_post(_url, _h, _b):
            stale_posts[0] += 1
            if fail_mode[0]:
                return 500, "err"
            return 200, body_ok

        catalogs2 = AccountCatalogs(
            http_post=toggle_post, clock=clock, ttl_sec=30.0, retry_backoff_sec=60.0
        )
        catalogs2.refresh("acct-a@example.com", sinfo)
        self.assertEqual(stale_posts[0], 1)

        # Advance past TTL (30s < retry_backoff_sec 60s): prior attempt succeeded so it refreshes!
        now[0] = 235.0
        fail_mode[0] = True
        self.assertEqual([m.name for m in catalogs2.models("acct-a@example.com")], ["gemini-auto"])
        self.assertEqual(stale_posts[0], 2)

        # Repeated models() within 60s backoff -> no new POST
        now[0] = 250.0
        self.assertEqual([m.name for m in catalogs2.models("acct-a@example.com")], ["gemini-auto"])
        now[0] = 294.9
        self.assertEqual([m.name for m in catalogs2.models("acct-a@example.com")], ["gemini-auto"])
        self.assertEqual(stale_posts[0], 2)

        # After 60s backoff -> 2nd POST
        now[0] = 295.0
        self.assertEqual([m.name for m in catalogs2.models("acct-a@example.com")], ["gemini-auto"])
        self.assertEqual(stale_posts[0], 3)

        # Case 3: in-flight coalescing — concurrent models() does not wait or trigger a 2nd POST
        now[0] = 400.0
        entered = threading.Event()
        release = threading.Event()
        coalesce_posts = [0]

        def blocking_post(_url, _h, _b):
            coalesce_posts[0] += 1
            if coalesce_posts[0] == 2:
                entered.set()
                release.wait(timeout=5.0)
            return 200, body_ok

        catalogs3 = AccountCatalogs(
            http_post=blocking_post, clock=clock, ttl_sec=30.0, retry_backoff_sec=60.0
        )
        catalogs3.refresh("acct-a@example.com", sinfo)
        self.assertEqual(coalesce_posts[0], 1)

        now[0] = 440.0
        t1_result: list[list[CatalogModel]] = []

        def worker():
            t1_result.append(catalogs3.models("acct-a@example.com"))

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(entered.wait(timeout=5.0))

        # Concurrent caller returns cached list immediately without waiting or issuing another POST
        concurrent_res = catalogs3.models("acct-a@example.com")
        self.assertEqual([m.name for m in concurrent_res], ["gemini-auto"])
        self.assertEqual(coalesce_posts[0], 2)

        release.set()
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual([m.name for m in t1_result[0]], ["gemini-auto"])
        self.assertEqual(coalesce_posts[0], 2)

    def test_account_catalogs_models_refresh_does_not_clobber_newer_sinfo_or_results(self):
        email = "acct-a@example.com"
        old_sinfo = _make_session_info(email=email, u_index=4, bl="bl_old_1", xsrf="XSRF_OLD")
        newer_sinfo = _make_session_info(email=email, u_index=4, bl="bl_new_2", xsrf="XSRF_NEW")

        body_initial = _make_rpc_body(
            [_make_entry("1111111111111111", category="Auto", display="Auto", number=6)],
            tiers=[8],
        )
        body_stale = _make_rpc_body(
            [_make_entry("2222222222222222", category="Stale", display="Stale Model", number=1)],
            tiers=[8],
        )
        body_newer = _make_rpc_body(
            [_make_entry("3333333333333333", category="Neon", display="Newer Model", number=3)],
            tiers=[8],
        )

        # Subtest A: newer refresh succeeds while models() fetch with old_sinfo is in flight
        with self.subTest("newer_refresh_succeeds_during_stale_models_refresh"):
            now = [100.0]
            raced = [False]
            catalogs_box: list[AccountCatalogs] = []

            def race_post(url, _h, _b):
                if "bl=bl_old_1" in url and now[0] >= 200.0 and not raced[0]:
                    raced[0] = True
                    # Simulate concurrent explicit refresh with newer_sinfo completing first
                    now[0] = 205.0
                    catalogs_box[0].refresh(email, newer_sinfo)
                    # Now the stale models() fetch returns stale models
                    return 200, body_stale
                if "bl=bl_new_2" in url:
                    return 200, body_newer
                return 200, body_initial

            catalogs = AccountCatalogs(
                http_post=race_post, clock=lambda: now[0], ttl_sec=60.0
            )
            catalogs_box.append(catalogs)

            catalogs.refresh(email, old_sinfo)
            now[0] = 200.0
            result = catalogs.models(email)

            self.assertTrue(raced[0])
            self.assertEqual([m.name for m in result], ["gemini-newer-model"])
            self.assertIs(catalogs._entries[email].sinfo, newer_sinfo)
            self.assertIsNone(catalogs.snapshot()[email]["last_error"])
            self.assertEqual(
                [m.name for m in catalogs.models(email)],
                ["gemini-newer-model"],
            )

        # Subtest B: newer refresh FAILS while models() fetch with old_sinfo returns 200 OK
        with self.subTest("newer_refresh_fails_during_stale_models_success"):
            now = [100.0]
            raced = [False]
            catalogs_box = []

            def race_post_fail_new(url, _h, _b):
                if "bl=bl_old_1" in url and now[0] >= 200.0 and not raced[0]:
                    raced[0] = True
                    now[0] = 205.0
                    try:
                        catalogs_box[0].refresh(email, newer_sinfo)
                    except CatalogError:
                        pass
                    return 200, body_stale
                if "bl=bl_new_2" in url:
                    return 500, "err"
                return 200, body_initial

            catalogs = AccountCatalogs(
                http_post=race_post_fail_new, clock=lambda: now[0], ttl_sec=60.0
            )
            catalogs_box.append(catalogs)

            catalogs.refresh(email, old_sinfo)
            now[0] = 200.0
            result = catalogs.models(email)

            self.assertTrue(raced[0])
            self.assertIs(catalogs._entries[email].sinfo, newer_sinfo)
            self.assertEqual([m.name for m in result], ["gemini-auto"])
            snap = catalogs.snapshot()[email]
            self.assertIsNotNone(snap["last_error"])
            self.assertIn("500", snap["last_error"])

        # Subtest C: newer refresh succeeds while models() fetch with old_sinfo FAILS
        with self.subTest("newer_refresh_succeeds_during_stale_models_failure"):
            now = [100.0]
            raced = [False]
            catalogs_box = []

            def race_post_fail_old(url, _h, _b):
                if "bl=bl_old_1" in url and now[0] >= 200.0 and not raced[0]:
                    raced[0] = True
                    now[0] = 205.0
                    catalogs_box[0].refresh(email, newer_sinfo)
                    return 500, "stale error"
                if "bl=bl_new_2" in url:
                    return 200, body_newer
                return 200, body_initial

            catalogs = AccountCatalogs(
                http_post=race_post_fail_old, clock=lambda: now[0], ttl_sec=60.0
            )
            catalogs_box.append(catalogs)

            catalogs.refresh(email, old_sinfo)
            now[0] = 200.0
            result = catalogs.models(email)

            self.assertTrue(raced[0])
            self.assertIs(catalogs._entries[email].sinfo, newer_sinfo)
            self.assertEqual([m.name for m in result], ["gemini-newer-model"])
            self.assertIsNone(catalogs.snapshot()[email]["last_error"])

    def test_account_catalogs_logs_bounded_skipped_notes(self):
        email = "acct-a@example.com"
        sinfo = _make_session_info(
            email=email,
            cookie_header="SID=SUPER_SECRET_COOKIE",
            xsrf="SUPER_SECRET_XSRF",
            sapisid="SUPER_SECRET_SAP",
        )

        # Single skipped entry -> singular "entry"
        body_one = _make_rpc_body(
            [
                _make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6),
                "bad-entry",
            ],
            tiers=[8],
        )
        catalogs_one = AccountCatalogs(http_post=lambda _u, _h, _b: (200, body_one))
        with mock.patch("gemini_web2api.gemini.log") as mock_log:
            catalogs_one.refresh(email, sinfo)
        mock_log.assert_called_once()
        msg_one = mock_log.call_args[0][0]
        self.assertTrue(msg_one.startswith(f"catalog {email}: skipped 1 entry: "))
        self.assertIn("malformed entry", msg_one)
        self.assertLessEqual(len(msg_one), 300)

        # Many skipped entries -> plural "entries" and bounded to 300 chars total, no secrets
        many_entries: list = [
            _make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6)
        ]
        for i in range(25):
            many_entries.append(
                _make_entry(f"badmodelid{i:06d}", category="Cat", display="Disp", number=-1)
            )
        body_many = _make_rpc_body(many_entries, tiers=[8])
        catalogs_many = AccountCatalogs(http_post=lambda _u, _h, _b: (200, body_many))
        with mock.patch("gemini_web2api.gemini.log") as mock_log:
            catalogs_many.refresh(email, sinfo)
        mock_log.assert_called_once()
        msg_many = mock_log.call_args[0][0]
        self.assertTrue(msg_many.startswith(f"catalog {email}: skipped 25 entries: "))
        self.assertLessEqual(len(msg_many), 300)
        self.assertTrue(msg_many.endswith("..."))
        for secret in ("SUPER_SECRET_COOKIE", "SUPER_SECRET_XSRF", "SUPER_SECRET_SAP"):
            self.assertNotIn(secret, msg_many)

        # Clean catalog with 0 skipped entries -> no log call
        body_clean = _make_rpc_body(
            [_make_entry("8c46e95b1a07cecc", category="Auto", display="Auto", number=6)],
            tiers=[8],
        )
        catalogs_clean = AccountCatalogs(http_post=lambda _u, _h, _b: (200, body_clean))
        with mock.patch("gemini_web2api.gemini.log") as mock_log:
            catalogs_clean.refresh(email, sinfo)
        mock_log.assert_not_called()


if __name__ == "__main__":
    unittest.main()
