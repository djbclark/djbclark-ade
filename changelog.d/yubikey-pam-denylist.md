### Changed
- The approval-window denylist mirror now also holds `/usr/local/lib/security` (third-party PAM modules), `u2f_mappings` (FIDO key map) and the programs `sc_auth` and `pamu2fcfg`, matching `roles/sudo_ask_grant` in `site-public-djbclark`, so an open window cannot be used to add a second sudo factor or swap a PAM module (`bin/ade_approval_window.py`, `docs/queue.md` item 148) (#1389).
