### Fixed
- The coord runtime bundle now carries `claude/hooks/archived_send_gate.py`, `claude/hooks/adversary_marker_gate.py` and `libexec/git-hooks/`, so the bundled `paseo` and `gh` shims' guards no longer silently fail open for enrolled agents; CI proves the imports resolve from the extracted bundle and a unit test checks the tar list (#1085).
