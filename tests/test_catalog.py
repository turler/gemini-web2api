"""Tests for Gemini Web dynamic model catalog discovery, parsing, resolution, and cache."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from gemini_web2api.catalog import (
    CatalogError,
    CatalogModel,
    CatalogSessionError,
    ModelSelectionError,
    parse_catalog,
    parse_thinking,
    resolve,
)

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


if __name__ == "__main__":
    unittest.main()
