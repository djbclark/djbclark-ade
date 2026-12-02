### Security

- Exclude `fiefd` and `tendcf` consent prompts, CLI invocations (`tendcf`, `tendcf-validate`, `tendcf-agent`, `fiefd`, `fief`, `python -m`, package runners), and baseline/generation state directories (`~/.local/state/{fiefd,tendcf}`, `~/.cfagent`, `/var/db/{tendcf,fiefd}`) from `bin/ade-approval-window` and `claude/hooks/approval_window_permit.py` auto-approvals (`docs/tendcf-module-readiness.md` P6) (#1202)
