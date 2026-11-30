### Fixed
- `bin/ade-self-session finish` (`advise_lead_window()` in `bin/ade_self_session.py`) now skips `rename-lead` advice (`state: "skipped"`) when the successor is not the repo's live lead (`not-repo-lead`) or when the successor's workspace already holds another live top-level peer agent (`shared-window`), preventing accidental renames of deliberately-named shared windows (#1095).
