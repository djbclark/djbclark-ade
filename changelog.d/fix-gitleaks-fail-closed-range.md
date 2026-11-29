### Fixed

- Tightened `.github/workflows/gitleaks.yml` to fail closed (`exit 1` with `::error::`) when `pull_request` base/head SHAs or a non-zero `push` before SHA cannot be resolved instead of silently substituting a different commit range. (#1074)
