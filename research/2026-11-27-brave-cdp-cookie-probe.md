# Probe: Google cookies from Brave over CDP → Gemini Web StreamGenerate (2026-11-27)

Measured by the owner's assistant on wiink-1 (WSL), against the owner's Windows Brave through the
existing `brave-cdp-tunnel.service` (`127.0.0.1:19222` → Windows `127.0.0.1:9222`). Read-only on
Brave: `Storage.getCookies` only, nothing written back. Script: `research/probe_cdp_cookies.py`
(prints cookie NAMES and booleans, never values).

## Facts

| Step | Observation |
|---|---|
| `Storage.getCookies` (browser-level, no target) | 107 cookies on `*.google.com`; `__Secure-1PSID`, `__Secure-1PSIDTS`, `SAPISID`, `__Secure-1PAPISID`, `SID` all present |
| Cookie header | built from cookies whose domain is `.google.com`, `google.com`, `gemini.google.com` or `.gemini.google.com` (name=value joined by `; `) |
| `GET https://gemini.google.com/u/N/app?hl=en` with that header | 200 in ~0.9 s for N = 4, 2, 6, 8; no redirect to accounts.google.com |
| xsrf token | regex `"SNlM0e":"([^"]+)"` matched on all four pages |
| build label `bl` | regex `"cfb2h":"([^"]+)"` → `boq_gemini-web-uiserver_20261125.05_p0` (the repo default `boq_assistant-bard-web-server_20260716.08_p0` is stale and a different server name) |
| account check | each page contains exactly one `@gmail.com` address and it is the expected account for that `/u/N` |
| `Set-Cookie` on the app page | `COMPASS`, `SIDCC`, `__Secure-1PSIDCC`, `__Secure-3PSIDCC` (no new `__Secure-1PSIDTS`) |
| `POST .../u/4/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate?bl=<live bl>&hl=en&_reqid=<n>&rt=c` | 200 in 3.4 s, body 16,801 chars, contained the requested reply, no `BardErrorInfo`. Body = `f.req` built exactly like `gemini.py::_build_payload` (temporary chat flags `inner[41]=[1]`, `inner[45]=1`, model id 1, think 4) plus `at=<SNlM0e>`. Headers: `Content-Type: application/x-www-form-urlencoded;charset=UTF-8`, `Origin: https://gemini.google.com`, `Referer: https://gemini.google.com/u/4/app`, `X-Same-Domain: 1`, `X-Goog-AuthUser: 4`, browser-like `User-Agent` |

## Context

- All four accounts are signed in to ONE Brave profile, so they share ONE cookie jar; the account is
  selected only by `/u/N` in the URL plus `X-Goog-AuthUser: N`.
- Brave keeps its own session alive and rotates `__Secure-1PSIDTS` itself. A second party calling
  `accounts.google.com/RotateCookies` with the same `__Secure-1PSID` forks the session; if Google
  revokes it, all four accounts sign out together. Hence: this service never rotates cookies and
  never writes to Brave; it re-reads Brave's jar instead.
- The `/u/N` index changes when the owner signs out/in, so the expected email must be re-checked on
  every bootstrap (same rule as the sibling `flow2api` service).

## NOT established

- Per-account rate limits / quotas of Gemini Web for chat (no load test was run).
- The `BardErrorInfo` codes Gemini returns for rate limiting vs. auth failure (none were seen).
- How long a cookie header read from Brave stays usable if Brave is closed.
- Behaviour of the image upload path (`content-push.googleapis.com`) with `X-Goog-AuthUser` != 0.
