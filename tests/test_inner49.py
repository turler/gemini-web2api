import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

from gemini_web2api.gemini import _build_payload, _observed_labels, _warn_observed_mismatch


def route(name, selector="e6fa609c3fa255c0"):
    return SimpleNamespace(model=SimpleNamespace(name=name, model_id=selector, number=3), thinking=1)


class Inner49Tests(unittest.TestCase):
    def test_dynamic_models_by_alias_and_selector(self):
        for name, selector, expected in (
            ("gemini-auto", "different", None),
            ("other-alias", "8c46e95b1a07cecc", None),
            ("MA_LITE", "different", None),
            ("gemini-deeper-analysis", "e6fa609c3fa255c0", 40),
            ("gemini-everyday-help", "another", 40),
            ("another-paid-mode", "another", 40),
        ):
            form = parse_qs(_build_payload("probe", None, None, route=route(name, selector)))
            self.assertEqual(json.loads(json.loads(form["f.req"][0])[1])[49], expected)

    def test_metadata_and_missing(self):
        for label in ("3.5 Flash-Lite", "Helium", "Neon"):
            row = ["e6fa609c3fa255c0", None, None, label, True]
            frame = json.dumps([["wrb.fr", None, json.dumps([[row]])]])
            self.assertEqual(_observed_labels(frame), {label})
        self.assertEqual(_observed_labels(json.dumps([["wrb.fr", None, "[]"]])), set())
        self.assertEqual(_observed_labels("unfinished"), set())

    @patch("gemini_web2api.gemini.log")
    def test_warning_is_advisory_and_uses_only_known_fields(self, log):
        model = route("gemini-deeper-analysis")
        _warn_observed_mismatch(model, None, set())
        _warn_observed_mismatch(model, None, {"Neon"})
        log.assert_not_called()
        _warn_observed_mismatch(model, None, {"3.5 Flash-Lite"})
        log.assert_called_once_with(
            "Gemini model mismatch: requested=gemini-deeper-analysis expected=Neon observed=3.5 Flash-Lite"
        )
