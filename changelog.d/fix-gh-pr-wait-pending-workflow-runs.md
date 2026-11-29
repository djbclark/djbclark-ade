### Fixed

- Cross-check active GitHub Actions workflow runs (`actions/runs?head_sha=<head>`) in `bin/gh-pr-wait --for checks` before declaring `checks_passed`, failing closed on active runs or API errors so in-flight workflows not yet in `statusCheckRollup` cannot cause premature green exits (#1047)
