### Fixed

- Hardened `bin/review-launch` signal recording by running `notify_operator` in a daemon thread during pause, lowering the polling-loop `descendants()` timeout to 5 s, wrapping signal handler installs/restores with `signal.pthread_sigmask`, isolating stream cleanup in nested `try/finally` blocks, and adding raising `_on_signal` and slow-notifier regression tests (Carried #112) (#1025)
- Preserved `tests/` and `-q` defaults in `bin/pytest` when filter arguments such as `-k` or `-m` are passed without an explicit test path (closes #168) (#1025)
- Documented the local-validation-before-PR rule and focused-suite `load-watch ci decide DIR local WHY` carve-out in `docs/dispatch-footer.md` rule 16 and `skills/fan-out/SKILL.md` (Carried #74) (#1025)
