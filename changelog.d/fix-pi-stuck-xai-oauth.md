### Fixed

- Mapped `grok:default` to `xai-oauth` in `bin/ade-pi-stuck` so live Pi Grok (`pi/xai-oauth/*`) agents are judged against the shared `grok:default` `aiuse` subscription pool instead of reporting unmapped in `ade-supervisor-scan` (#1030).
