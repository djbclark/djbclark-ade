### Added

- Shared GitHub REST ETag/`If-None-Match` cache, 24h `gh api user` login cache, and passive 20% REST-core rate-limit reserve ledger in `bin/ade_gh_cache.py` to cut shared GitHub REST quota burn (#1448)
- Carried queue item for Phase 2 read-only `frdminc` GitHub App installation token quota isolation (`docs/queue.d/carried/`, `docs/queue.md`) (#1448)

### Changed

- Migrated `bin/ade-merge-ready` `collect` to read check statuses from GraphQL `statusCheckRollup` (eliminating per-PR `gh pr checks` REST calls) and cached `gh_login` for 24h (#1448)
- Wired ETag/`If-None-Match` conditional GETs (and 5-min 404 caching) into `bin/review_bots.py` (`fetch_override_text`) and ETag + 20% REST-core reserve guard into `bin/ade_fork_sync.py` (`discover`) (#1448)
- Added fail-open REST-core quota warnings (<20%) and non-essential polling/REST-read shedding (`--watch` <20%, `rest_read` <5% or `ADE_GH_SHED_REST=1`; never blocking GraphQL, `rate_limit`, `gh event`, or writes) to `bin/ade-gh-guard` (#1448)
