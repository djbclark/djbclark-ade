---
name: clipboard-history
description: Retrieve older macOS clipboard items from CopyClip or OctoClip when explicitly requested, using metadata-first lookup and fail-closed secret guards so clipboard history and credential values never leak into transcripts.
---

# Clipboard History (CopyClip & OctoClip)

Use this skill **only when the user explicitly asks to retrieve an older clipboard item** from CopyClip or OctoClip on macOS.

## Installed Stores (Verified Read-Only Paths)

- **CopyClip (`com.fiplab.clipboard`):** recent clipboard items (~80 entries) in `~/Library/Containers/com.fiplab.clipboard/Data/Library/Application Support/CopyClip/copyclip.sqlite` (read-only SQLite `ZCLIPPING` + `ZSOURCEAPP`).
- **OctoClip (`app.octoclip.v1`):** deep clipboard history in `~/Library/Containers/app.octoclip.v1/Data/Library/Application Support/app.octoclip.v1/clips.db` (`history_index`, `clips`, `clip_apps`) with UTF-8 payloads in `assets/clips/<id>.clipbundle/items/`. Never read OctoClip's `secrets/` directory.

## Mandatory Secret-Handling & Transcript Rules

1. **Never dump clipboard history into chat or transcripts.** Start with metadata-only `list` or `find`, which report only `{source, id, timestamp_utc, source_app, kind, byte_size, looks_secret}` and **never print entry text**.
2. **Retrieve only the single intended entry.** Every `get` or `restore` call requires an explicit `--source` and single `--id`.
3. **Never print credentials or secret-looking values into transcripts.**
   - `get` **fails closed (exit 3, empty stdout)** whenever the selected entry matches credential, API key, token, auth header, or private-key patterns.
   - To recover a sensitive entry or put an older entry back on the live clipboard without printing it, use `restore --to-clipboard` (pipes directly to `~/ops/site-private-djbclark/bin/clip` / `pbcopy` with `LC_CTYPE=UTF-8`) or `restore --to-file PATH` (atomic `0600` regular file, symlinks refused).
   - For enrolling or using credentials, follow `/secretspec` (`sudo-secretspec`); never echo secret values.

## Usage (`scripts/clipboard_history.py`)

```bash
# 1. Inspect recent entries (metadata ONLY — zero clipboard text printed)
python3 ~/src/djbclark-ade/skills/clipboard-history/scripts/clipboard_history.py \
  list --source auto --limit 15

# 2. Locate a specific older entry by substring or regex (metadata ONLY — zero text printed)
python3 ~/src/djbclark-ade/skills/clipboard-history/scripts/clipboard_history.py \
  find --source octoclip --contains "https://example.com" --limit 10

# 3. Restore a single entry to the live clipboard (zero stdout content; safe for secrets)
python3 ~/src/djbclark-ade/skills/clipboard-history/scripts/clipboard_history.py \
  restore --source copyclip --id 42 --to-clipboard

# 4. Restore a single entry to a 0600 file (zero stdout content; refuses symlinks)
python3 ~/src/djbclark-ade/skills/clipboard-history/scripts/clipboard_history.py \
  restore --source octoclip --id <64-hex-id> --to-file /tmp/recovered.txt

# 5. Read a single NON-SECRET entry to stdout (refuses exit 3 if looks_secret)
python3 ~/src/djbclark-ade/skills/clipboard-history/scripts/clipboard_history.py \
  get --source copyclip --id 42
```

## Exit Codes

- `0`: success
- `2`: invalid arguments, missing database/store, or unsafe path/ID
- `3`: refused by fail-closed secret guard (`get` matched a credential/secret pattern — use `restore` instead)
- `4`: entry not found or non-text / unreadable payload
