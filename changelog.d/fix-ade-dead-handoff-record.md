### Fixed

- `bin/ade-self-session`: allow `accept` to accept fast-forward repository HEAD descendants (recording `accepted_head` and `head_advanced`, matching `finish`), make `reconcile` mark unacknowledged `awaiting-ack` records whose successor is archived or missing as `successor-archived` (restoring `HANDING OFF` titles) so `handoff` can cleanly launch a fresh successor with `abandoned_attempts` history, and add retire-last guidance (`ADE-DEAD-HANDOFF-RECORD`) (#1110)
