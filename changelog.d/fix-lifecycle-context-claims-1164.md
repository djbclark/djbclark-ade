### Fixed

- Add non-Claude Paseo `LastUsage` context probing (`probe_non_claude_context` in `bin/ade_lifecycle.py`, wired into `Service.lifecycle`), distinguish `context-unknown-keep-working` from `healthy-context-keep-working`, and add strict unreadable/corrupt claims detection (`ClaimsUnreadableError` / `strict=True` in `bin/ade_claims.py`) so `Service.lifecycle` deterministically sets `claims_unreadable=True` and blocks `finish_archive` on unreadable or malformed claim files (#1203)
