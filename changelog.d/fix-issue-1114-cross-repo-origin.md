### Fixed

- `bin/ade_claims.py`: resolve empty `repo_origin` on existing claims from the claimed workspace's git config when matching `claims_for_branch`, and auto-populate `repo_origin` from `origin` during `ade_claims.py new` when `--repo-origin` is omitted, preventing a legacy `master`/`main` claim with empty `repo_origin` from blocking fast-forwards and ref updates in unrelated repositories (Issue #1114). (#1115)
