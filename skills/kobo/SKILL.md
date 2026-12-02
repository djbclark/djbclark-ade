---
name: kobo
description: >-
  Develop, deploy, and debug software for Rakuten Kobo e-readers (Linux/Nickel,
  NickelMenu, e-ink web UIs, KOReader plugins, FBInk, and native ARMv7hf
  binaries), including USB/SSH/Tailscale connection and developer onboarding.
  Use when targeting a Kobo e-reader, enabling Kobo developer mode/SSH/NickelMenu/Tailscale,
  troubleshooting firmware 4.x vs 6.x or e-ink browser quirks, or building Paseo
  and AI agent picklist interfaces for Kobo.
---

# Rakuten Kobo Software Development & Onboarding

Companion repository for prior art, QA harness (`qa/Justfile`), and Paseo e-ink picklist UI: [`frdminc/kobo-linux-ai-skill`](https://github.com/frdminc/kobo-linux-ai-skill).

## 1. Platform & Firmware Check First

1. **Embedded ARMv7hf Linux, NOT Android:** Stock Kobo e-readers (e.g., Clara Colour N367B, Clara BW, Libra Colour on MT8113t + Linux 4.9.77, ~512 MiB RAM, BusyBox + glibc) run Kobo's Qt **Nickel** UI as `root`. There is **no `adb`**, no Shizuku, no Termux, and no Android `AccessibilityService`. Bootloaders are signature-verified (`CONFIG_FIT_SIGNATURE=y`) over soldered eMMC — **never flash boot partitions or attempt Android/custom kernel installs**.
2. **Firmware `4.x` vs `5.x`/`6.x` split:**
   - **Firmware `4.x` (`4.45.x`–`4.46.x`):** Qt5 + `QtWebKit`, `KoboRoot.tgz` incremental installs, official [pgaskin/NickelMenu](https://pgaskin.net/NickelMenu/), mature `KFMon`/`kobopatch`/`KOReader`. **Pin development devices to `4.x` and decline optional `6.0` updates.**
   - **Firmware `5.x`/`6.x` (`6.0.279225+`):** Yocto + Qt 6.5.2 (`glibc 2.35`, `PT_GNU_RELRO` on `libnickel.so`), Chromium WebEngine, Zstd `update.tar` rootfs images, `bootcount-ctl reset` 4-boot counter on direct non-Nickel launchers (exceeding 4 unreset boots displays an on-screen factory-reset prompt whose tap wipes userdata), unofficial Qt6 `NickelMenu` fork (`Kobo.tgz`), and `koreader-kobov5` (KOReader SSH reported unsupported on `5.x`/`6.x`). On **`5.18.270971` or `6.0.274403`**, never roll back, factory reset, or **sign out** if sideloaded books vanished — upgrade forward to `6.0.279225+`.

## 2. Choose the Right Application Stack

1. **`NickelMenu` Modal Browser + Host HTTP Server (default for Paseo & AI agent picklist UIs):**
   - Zero native cross-compile; runs inside stock Nickel alongside reading (`nickel_browser:modal:<url> <css>`).
2. **`KOReader` LuaJIT Plugin (`*.koplugin`):**
   - Best when users live inside `KOReader` (native `ButtonTable`/`UIManager`, built-in `NetworkMgr` + `tailscale.koplugin`).
3. **Static Go / Rust + `FBInk`:**
   - Direct `/dev/fb0` + `libevdev` touch + EPDC waveforms (A2/DU fast, GC16 clean) for standalone full-screen tools or CLI toast overlays (`fbink`). Do not draw directly to `/dev/fb0` while Nickel is actively repainting.
4. **Native Nickel C++/Qt Hooks & D-Bus (`NickelHook`, `NickelDBus` / `qndb`):**
   - Use `NickelTC` (`ghcr.io/pgaskin/nickeltc:1`) for `4.x` Qt5, or Qt 6.5.2 / `glibc <= 2.35` sysroot for `6.x`. Prefer off-the-shelf `NickelMenu` or `qndb` over custom `libnickel.so` hooks unless needed.

## 3. Connecting & Developer Onboarding (Details: [references/device-onboarding.md](references/device-onboarding.md))

1. **USB backup first:** Mount `/Volumes/KOBOeReader` over a data-capable USB cable, back up `.kobo/` and `.adds/` off-device, always write Unix **LF** line endings, and safely eject (`diskutil eject`) before unplugging.
2. **`Kobo eReader.conf` essentials:** Set `[FeatureSettings] ExcludeSyncFolders` so Nickel (`>= 4.17`) does not index `.adds/` into the library; set `[DeveloperSettings] AutoUsbGadget=true`; never set `FullScreenBrowser=true` (traps the UI until reboot). Search `devmodeon` (Annotations) in Nickel only for temporary diagnostics (unauthenticated `telnet` on `4.x`; `devmodeoff` hides it).
3. **Stock OpenSSH quirks (`.kobo/ssh-enabled`) vs KOReader Dropbear (`:2222`):**
   - Stock OpenSSH enforces `ForceCommand /etc/ssh/initial_ssh_setup.sh` for `root`: `ssh root@ip cmd`, `scp`, `sftp`, and `ssh-copy-id` fail. Pipe commands over stdin (`printf '%s\n' 'uname -a' | ssh root@ip`) and transfer files via `base64` heredoc or KOReader SFTP (`sftp -P 2222` / `scp -s -P 2222`).
   - `root`'s home in `/etc/passwd` is `/`, so SSH authorized keys live at **`/.ssh/authorized_keys`** (not `/root/.ssh/authorized_keys`). After verifying key-based login works, harden `/etc/ssh/sshd_config` to disable `PasswordAuthentication` and `KbdInteractiveAuthentication` (some firmware/mod combinations leave or reset `root` to an empty password).
4. **Tailscale, TLS CAs & MTK power quirks:**
   - Stock firmware ships **no root CA bundle**: install `/etc/ssl/certs/ca-certificates.crt` before running static TLS/Tailscale binaries.
   - `/var/lib`, `/var/log`, `/var/run` are `tmpfs`: persist `tailscaled` state under `/etc` or `/opt`, start boot hooks with `nohup setsid`, and run `sync` before rebooting.
   - MTK Kobos drop Wi-Fi on sleep (`Auto restore Wi-Fi` or `nickel_wifi:autoconnect` fixes) and can freeze if suspended while plugged into a charger (`KOReader` blocks suspend on charger).

## 4. E-Ink Web UI & Paseo Picklist Rules (Details: [references/ui-and-toolchains.md](references/ui-and-toolchains.md))

1. **Browser compatibility (`QtWebKit` on `4.x` + Chromium on `6.x`):**
   - Build every core flow on **server-rendered HTML + `<form method="POST">`**. Any client-side enhancement must be **strict ES5** (`XMLHttpRequest`, `var`, `function`) — never require `fetch`, arrow functions, `let`/`const`, ES modules, CSS Grid, CSS animations, or external fonts.
2. **E-ink ergonomics & consent safety:**
   - Stark `#000` on `#fff`, 2–3px solid borders, zero shadows/gradients, >=48px tap targets, paginated lists instead of scrollbars.
   - Escape all agent/PR/prompt strings as inert text, preserve `1. ... (Recommended)` ordering (`steps` convention), **never auto-submit on option tap** (require an explicit **Submit** button + idempotent `requestId`/`decisionRevision` token), and never ask for secrets in picklist forms (`sudo-secretspec` only).
3. **Reuse `djbclark-ade` Paseo primitives:** Connect host bridges through `~/src/djbclark-ade/bin/ade_paseo_client.py` (`PaseoClient`, `PaseoClient().mcp.send_agent_prompt(...)`, `WsClient`) and `~/src/djbclark-ade/bin/ade_send_guard.py`.

## 5. ADE Build, Port & Device QA Discipline

1. **Builds & tests:** Run local checks through `~/ops/site-private-djbclark/bin/bgrun` (`load-watch ci decide` first); run heavy cross-compiles on CI.
2. **Ports & Paseo scripts:** Register persistent ports or `ephemeral_processes` patterns in `~/ops/site-public-djbclark/registry/ports.yml`. Follow `~/src/djbclark-ade/docs/paseo-workspace-setup.md` (on-demand `type: "service"` scripts on `${HOST:-127.0.0.1}:${PASEO_PORT}` only; never `worktree.setup`, `worktree.teardown`, or `worktree.terminals`). When binding `127.0.0.1:${PASEO_PORT}`, expose it to the Kobo only over a reverse SSH tunnel (`ssh -R 127.0.0.1:<kobo-port>:127.0.0.1:${PASEO_PORT} root@<kobo-ip>`) or Tailscale Serve / an authenticated LAN proxy.
3. **Device QA protocol:** Follow `~/src/djbclark-ade/docs/qa-harness.md` (`qa/README.md`, `qa/SETUP.md`, `qa/Justfile` with explicit `<target>`), announce hardware use with `🚨📱🚨 USING — <host> — <why> — ~N min`, and include the full 4-field Paseo designation + interaction venue on HITL turns.
