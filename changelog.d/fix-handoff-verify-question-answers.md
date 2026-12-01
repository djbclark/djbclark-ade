### Fixed

- `bin/ade-handoff-verify`: verified `[ruling]` quotes against operator answer spans extracted from completed interactive question tool calls (`AskUserQuestion`, `ask_question`, `request_user_input`, `clarify`) in `paseo logs --json`, requiring exact prompt anchoring (`AskUserQuestion`), strict sequential `A1:`..`A{N}:` line matching against `detail.input.questions` (`ask_question`), and fail-closed error/cancel/decline gating (#1156).
