### Fixed

- `bin/ade_lead_of.py` & `bin/ade_self_session.py`: guarded `record_repo_lead` with a per-repo flocked `advance_repo_lead` check so a non-lead chain running `ade-self-session finish` no longer overwrites another chain's `repo-leads/<repo>.json` record (saving `repo_lead.status = "skipped-not-repo-lead"` with the current owner instead). (#1042)
