### Added

- Added `.github/workflows/gitleaks.yml` (pinned SHA256-verified Gitleaks v8.30.1 CLI commit-range scan on `master` pushes and PRs) and `.github/workflows/gitleaks-mirrors.yml` + `config/gitleaks-mirrors.json` (weekly read-only exact-default-branch-SHA scan covering the 71 untouched upstream mirrors across `djbclark`, `frdminc`, and `djbcsipb` without diverging mirror branches). (#1069)
