# Multi-Account Pool with Brave CDP Cookies — Implementation Plan Index

This plan is split into per-phase files under [`docs/superpowers/plans/2026-11-27-multi-account-pool/`](2026-11-27-multi-account-pool/README.md):

- **Overview, Architecture, Global Constraints & Self-Chosen Values:** [`2026-11-27-multi-account-pool/README.md`](2026-11-27-multi-account-pool/README.md)
- **Research Notes:** [`notes.md`](notes.md)
- **Phase 1a — Stream S1 (accounts + pool, parallel wave 1):** [`2026-11-27-multi-account-pool/phase-1a.md`](2026-11-27-multi-account-pool/phase-1a.md) (AC-2, AC-3)
- **Phase 1b — Stream S2 (cookiesrc + session, parallel wave 1):** [`2026-11-27-multi-account-pool/phase-1b.md`](2026-11-27-multi-account-pool/phase-1b.md) (AC-4, AC-5)
- **Phase 2a — Stream S3 part 1 (config + gemini + multimodal, wave 2):** [`2026-11-27-multi-account-pool/phase-2a.md`](2026-11-27-multi-account-pool/phase-2a.md) (AC-1, AC-6 client layer)
- **Phase 2b — Stream S3 part 2 (server + CLI + docs + deploy, wave 2):** [`2026-11-27-multi-account-pool/phase-2b.md`](2026-11-27-multi-account-pool/phase-2b.md) (AC-6, AC-7, AC-8, AC-9, AC-10, AC-11, AC-12)

Gate command for every stream and main (system `python3` 3.10, stdlib only, no network):
```bash
python3 -m unittest discover -s tests
```
