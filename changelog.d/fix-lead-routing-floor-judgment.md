### Fixed
- `bin/ade_lifecycle.py`, `bin/ade_self_session.py`: enforce a `judgment` kind and `high` effort floor for lead roles (`lead`, `*-lead`, `*_lead`, `lead-*`, `lead_*`) in `evaluate_handoff_route()` and inherit `ade.role` from chain records in `handoff()` so a lead handing off under `external_waits` never steps down to `bulk`/`claude/haiku low` while workers may still step down (#1207)
