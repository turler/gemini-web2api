import json
import os
import tempfile
import unittest

from gemini_web2api.config import (
    CONFIG,
    DEFAULT_CONFIG,
    load_config,
    validate_multi_account_config,
)


class DynamicCatalogConfigTests(unittest.TestCase):
    def setUp(self):
        self.original_config = dict(CONFIG)
        CONFIG.clear()
        CONFIG.update(DEFAULT_CONFIG)

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def _write_temp_config(self, data: dict) -> str:
        fd, path = tempfile.mkstemp(suffix=".json")
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def test_config_defaults_and_validation_for_model_catalog_and_ttl(self):
        self.assertEqual(DEFAULT_CONFIG["model_catalog"], "dynamic")
        self.assertEqual(DEFAULT_CONFIG["model_catalog_ttl_sec"], 900)
        self.assertEqual(DEFAULT_CONFIG["default_model"], "gemini-3.6-flash")

        # Valid dynamic and static configs
        parsed_dyn = validate_multi_account_config({
            "accounts": ["acct-a@example.com:4"],
            "model_catalog": "dynamic",
            "model_catalog_ttl_sec": 900,
        })
        self.assertEqual(len(parsed_dyn), 1)

        parsed_static = validate_multi_account_config({
            "accounts": ["acct-a@example.com:4"],
            "model_catalog": "static",
            "model_catalog_ttl_sec": 0.5,
        })
        self.assertEqual(len(parsed_static), 1)

        # Invalid model_catalog
        with self.assertRaises(ValueError):
            validate_multi_account_config({
                "accounts": ["acct-a@example.com:4"],
                "model_catalog": "bogus",
            })

        # Invalid model_catalog_ttl_sec values
        for bad_ttl in (0, -1, True, False, "900", None):
            with self.subTest(bad_ttl=bad_ttl):
                with self.assertRaises(ValueError):
                    validate_multi_account_config({
                        "accounts": ["acct-a@example.com:4"],
                        "model_catalog_ttl_sec": bad_ttl,
                    })

    def test_dynamic_default_model_defaults_to_gemini_auto_and_honors_explicit_override(self):
        from gemini_web2api.config import resolve_dynamic_default_model

        # Omitted default_model -> gemini-auto
        self.assertEqual(
            resolve_dynamic_default_model({"accounts": ["acct-a@example.com:4"]}),
            "gemini-auto",
        )
        # Default copy with legacy default_model -> gemini-auto
        self.assertEqual(
            resolve_dynamic_default_model(dict(DEFAULT_CONFIG, accounts=["acct-a@example.com:4"])),
            "gemini-auto",
        )
        # Explicit non-default override -> honored
        self.assertEqual(
            resolve_dynamic_default_model({
                "accounts": ["acct-a@example.com:4"],
                "default_model": "gemini-neon",
            }),
            "gemini-neon",
        )
        # Loaded via load_config WITH explicit legacy default_model -> honored
        cfg_path = self._write_temp_config({
            "accounts": ["acct-a@example.com:4"],
            "default_model": "gemini-3.6-flash",
        })
        load_config(cfg_path)
        self.assertEqual(resolve_dynamic_default_model(CONFIG), "gemini-3.6-flash")

        # Loaded via load_config WITHOUT default_model -> resets to gemini-auto
        CONFIG.clear()
        CONFIG.update(DEFAULT_CONFIG)
        cfg_path2 = self._write_temp_config({
            "accounts": ["acct-a@example.com:4"],
        })
        load_config(cfg_path2)
        self.assertEqual(resolve_dynamic_default_model(CONFIG), "gemini-auto")


if __name__ == "__main__":
    unittest.main()
