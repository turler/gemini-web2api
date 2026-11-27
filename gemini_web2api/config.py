"""Configuration management."""
import json
import math
import os
import sys

from .accounts import parse_accounts

DEFAULT_CONFIG = {
    "port": 8081,
    "host": "0.0.0.0",
    "retry_attempts": 3,
    "retry_delay_sec": 2,
    "request_timeout_sec": 180,
    "gemini_bl": "boq_assistant-bard-web-server_20260716.08_p0",
    "auth_user": None,
    "xsrf_token": None,
    "default_model": "gemini-3.6-flash",
    "model_catalog": "dynamic",
    "model_catalog_ttl_sec": 900,
    "log_requests": True,
    "cookie_file": None,
    "proxy": None,
    "api_keys": [],
    "temporary_chats": False,
    "accounts": None,
    "cookie_source": "file",
    "cdp_url": "http://127.0.0.1:19222",
    "forbidden_accounts": [],
    "account_max_concurrency": 2,
    "account_cooldown_sec": 60,
    "cookie_refresh_sec": 300,
    "acquire_timeout_sec": 120,
    "max_failover": 1,
}

CONFIG = dict(DEFAULT_CONFIG)
_EXPLICIT_CONFIG_KEYS: set[str] = set()


def _default_warn(msg: str) -> None:
    sys.stderr.write(f"Warning: {msg}\n")
    sys.stderr.flush()


def resolve_dynamic_default_model(cfg: dict) -> str:
    """Return default_model for dynamic multi-account mode.

    Defaults to "gemini-auto" unless default_model was explicitly configured.
    """
    val = cfg.get("default_model")
    if cfg is CONFIG and "default_model" in _EXPLICIT_CONFIG_KEYS:
        if isinstance(val, str) and val.strip():
            return val.strip()
    if isinstance(val, str) and val.strip() and val != DEFAULT_CONFIG["default_model"]:
        return val.strip()
    return "gemini-auto"


def validate_multi_account_config(
    cfg: dict,
    *,
    warn=None,
) -> list | None:
    """Return None when accounts is unset (single-account mode).

    When accounts is set:
      - validates cookie_source in {"cdp", "file"} (else ValueError)
      - validates model_catalog in {"dynamic", "static"} (else ValueError)
      - validates model_catalog_ttl_sec is a positive finite number (else ValueError)
      - parses cfg["accounts"] via accounts.parse_accounts (raises ValueError on invalid/forbidden)
      - if auth_user, xsrf_token, or non-default gemini_bl is set, emits ONE warning via warn
      - returns parsed list[Account].
    """
    accounts_spec = cfg.get("accounts")
    if accounts_spec is None:
        return None

    cookie_source = cfg.get("cookie_source", "file")
    if cookie_source not in {"cdp", "file"}:
        raise ValueError(
            f"invalid cookie_source: {cookie_source!r} (expected 'file' or 'cdp')"
        )

    model_catalog = cfg.get("model_catalog", "dynamic")
    if model_catalog not in {"dynamic", "static"}:
        raise ValueError(
            f"invalid model_catalog: {model_catalog!r} (expected 'dynamic' or 'static')"
        )

    ttl = cfg.get("model_catalog_ttl_sec", 900)
    if (
        isinstance(ttl, bool)
        or not isinstance(ttl, (int, float))
        or not math.isfinite(ttl)
        or ttl <= 0
    ):
        raise ValueError(
            f"invalid model_catalog_ttl_sec: {ttl!r} (expected positive number)"
        )

    parsed = parse_accounts(accounts_spec, forbidden=cfg.get("forbidden_accounts"))

    ignored = []
    if cfg.get("auth_user") not in (None, ""):
        ignored.append("auth_user")
    if cfg.get("xsrf_token") not in (None, ""):
        ignored.append("xsrf_token")
    gemini_bl = cfg.get("gemini_bl")
    if gemini_bl is not None and gemini_bl != DEFAULT_CONFIG["gemini_bl"]:
        ignored.append("gemini_bl")
    if ignored:
        emit = warn or _default_warn
        emit(
            "Multi-account mode ignores legacy config keys: " + ", ".join(ignored)
        )

    return parsed


def load_config(path: str = None):
    """Load config from JSON file."""
    if path and os.path.exists(path):
        with open(path) as f:
            loaded = json.load(f)
        _EXPLICIT_CONFIG_KEYS.clear()
        if isinstance(loaded, dict):
            _EXPLICIT_CONFIG_KEYS.update(loaded.keys())
            CONFIG.update(loaded)
    return CONFIG


def find_config():
    """Search for config file in standard locations."""
    for p in ["./config.json", os.path.expanduser("~/.config/gemini-web2api/config.json")]:
        if os.path.exists(p):
            return p
    return None
