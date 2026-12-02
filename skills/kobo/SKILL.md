---
name: kobo
description: >-
  Develop, deploy, and debug software for Rakuten Kobo e-readers (Firmware 6.x
  Qt 6 / Chromium / Nickelite / NickelModManager, legacy 4.x Qt5 / NickelMenu,
  e-ink web UIs, kobuild SDK, KOReader plugins, FBInk, and ARMv7hf Linux
  binaries), including USB/SSH/Tailscale onboarding and Paseo picklists. Use
  when targeting a Kobo e-reader (e.g. Clara Colour kobo12), setting up
  devmodeon/SSH/Nickelite/Tailscale, cross-compiling with kobuild:nickel-qt6,
  avoiding 6.x packaging traps, or building Paseo picklists for Kobo.
---

# Rakuten Kobo Software Development & Onboarding

Companion repository for prior art, QA harness (`qa/Justfile`), and Paseo e-ink picklist UI: [`frdminc/kobo-linux-ai-skill`](https://github.com/frdminc/kobo-linux-ai-skill).

## 1. Platform & Firmware Target (`6.x` Primary, `4.x` Legacy)

1. **Embedded ARMv7hf Linux, NOT Android:** Stock Kobo e-readers (e.g., Clara Colour N367B / `kobo12`, Clara BW N365, Libra Colour on MT8113t + Linux 4.9.77, ~512 MiB RAM, BusyBox + glibc) run Kobo's Qt **Nickel** UI as `root`. There is **no `adb`**, no Shizuku, no Termux, and no Android `AccessibilityService`. Bootloaders are signature-verified (`CONFIG_FIT_SIGNATURE=y`) over soldered eMMC — **never flash boot partitions or attempt Android/custom kernel installs**.
2. **Firmware `6.x` (`6.0.279225+`, primary target for Clara Colour `kobo12` & native UI plugins):**
   - **Runtime stack:** Yocto + **Qt 6.5.2** (`CMake` / C++17+, RHI graphics, `glibc 2.35`, `PT_GNU_RELRO` + `DT_BIND_NOW` on `libnickel.so`) and **Chromium** WebEngine.
   - **3 critical `6.x` packaging & runtime traps:**
     1. **Archive name:** `6.x` ignores `KoboRoot.tgz` — installer packages **must** be named **`.kobo/Kobo.tgz`** (extracts into `/usr/local/Kobo/`). Never stage `.kobo/Kobo.tgz` alongside `.kobo/update.tar` (used by optional stage1 `KFMon`).
     2. **Qt 6 `/usr/local/Kobo/imageformats/` auto-load:** Qt 6 loads *every* shared library inside `/usr/local/Kobo/imageformats/`. Never leave backup `.so` files, failsafe copies, or partial binaries there — place failsafes one directory up in `/usr/local/Kobo/` (e.g., `/usr/local/Kobo/libnm.so.failsafe`).
     3. **Full `rootfs.img` OTA wipes:** `6.x` OTAs overwrite `/` and wipe `/usr/local/Kobo/` (and `/etc/ssh/sshd_config` / `/etc/init.d/rcS`), while `/mnt/onboard/.adds/` persists. Keep all binaries, configs, and data in `/mnt/onboard/.adds/` and use `Kobo.tgz` strictly for the thin hook/symlink shim (or pair with `NickelModManager`'s **Restore after firmware updates**).
   - **Boot & data-loss warnings:** On `5.18.270971` or `6.0.274403`, never roll back, factory reset, or **sign out** if sideloaded books vanished — upgrade forward to `6.0.279225+`. Direct non-Nickel custom boots must run `bootcount-ctl reset` within 4 boots or `Mount` shows a factory-reset prompt whose tap wipes userdata.
3. **Firmware `4.x` (`4.45.x`–`4.46.x`, legacy compatibility only):**
   - **Qt5** (`qmake` / C++11, `QtWebKit`), delta updates keeping most `/usr/local/` files, `.kobo/KoboRoot.tgz` extracting to `/`, official [`pgaskin/NickelMenu`](https://pgaskin.net/NickelMenu/), `NickelTC` (`ghcr.io/pgaskin/nickeltc:1`) or `kobuild:nickel-qt5`, and `KFMon`/`kobopatch`.

## 2. Choose the Right Application Stack

1. **`Nickelite` / `NickelMenu` Modal Browser + Host HTTP Server (default for Paseo & AI picklists):**
   - Zero native cross-compile; runs inside stock Nickel alongside reading (`nickel_browser:modal:<url> <css>`). Served via Chromium on `6.x` while staying `<form method="POST">` + ES5-safe for legacy `4.x` `QtWebKit`.
2. **Native Qt 6 C++ Plugins (`kobuild:nickel-qt6` + `NickelHook` / `Nickelite` / `NickelModManager`):**
   - Required when integrating native GUI screens into Kobo `6.x`'s shell; compile with `ghcr.io/nicoverbruggen/kobuild:nickel-qt6` (`kobuild:qt6` alias) + `CMake` + Ninja and keep payload state under `/mnt/onboard/.adds/`.
3. **Headless ARMv7hf Services, CLI Tools, Static Go / Rust + `FBInk`, & `KOReader` (`koreader-kobov5`):**
   - Deploy `armv7l` binaries/LuaJIT plugins into `/mnt/onboard/.adds/` — immune to Qt 5→6 API churn and `6.x` full-rootfs OTA wipes (`koreader-kobov5` for `5.x`/`6.x`; note KOReader built-in SSH is reported unsupported on `5.x`/`6.x`). Do not draw directly to `/dev/fb0` while Nickel is actively repainting.

## 3. Connecting & Developer Onboarding (Details: [references/device-onboarding.md](references/device-onboarding.md))

1. **USB backup first:** Mount `/Volumes/KOBOeReader` over a data-capable USB cable, back up `.kobo/` and `.adds/` off-device, always write Unix **LF** line endings, and safely eject (`diskutil eject`) before unplugging.
2. **`Kobo eReader.conf` essentials:** Set `[FeatureSettings] ExcludeSyncFolders` so Nickel (`>= 4.17`) does not index `.adds/` into the library; set `[DeveloperSettings] AutoUsbGadget=true`; never set `FullScreenBrowser=true` (traps UI until reboot). Search `devmodeon` (Annotations) only for temporary diagnostics (`devmodeoff` hides it; unauthenticated `telnet` on `4.x`).
3. **Stock OpenSSH (`6.x` & MTK `4.x`) vs KOReader Dropbear (`4.x` `:2222`):**
   - Enable stock OpenSSH with `.kobo/ssh-enabled` (rename `ssh-disabled` if present), verify `uname -a` and `/etc/kobo-version` (`/mnt/onboard/.kobo/version`). Stock `ForceCommand /etc/ssh/initial_ssh_setup.sh` breaks `ssh root@ip cmd`, `scp`, `sftp`, and `ssh-copy-id`: pipe commands via stdin (`printf '%s\n' 'uname -a' | ssh root@ip`) and transfer files via `base64` heredoc (or KOReader `sftp -P 2222` / `scp -s -P 2222` on `4.x`).
   - `root`'s home in `/etc/passwd` is `/`, so SSH authorized keys live at **`/.ssh/authorized_keys`** (not `/root/.ssh/authorized_keys`). After verifying key-based login works, harden `/etc/ssh/sshd_config` (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`, `sshd -t` / `sshd -T`), keeping an automated re-apply script because `6.x` OTAs reset `sshd_config`.
4. **Tailscale, TLS CAs & MTK power quirks:**
   - Stock firmware ships **no root CA bundle**: install `/etc/ssl/certs/ca-certificates.crt` before running static TLS/Tailscale binaries.
   - `/var/lib`, `/var/log`, `/var/run` are `tmpfs`: persist `tailscaled` state under `/mnt/onboard/.adds/` or ext4 `/opt`/`/etc` (remember `6.x` `rootfs.img` wipes `/etc` on OTA), start boot hooks with `nohup setsid`, and `sync` before rebooting.
   - MTK Kobos drop Wi-Fi on sleep (`Auto restore Wi-Fi` or `nickel_wifi:autoconnect`) and can freeze if suspended while plugged into a charger (`KOReader` blocks suspend on charger).

## 4. E-Ink Web UI & Paseo Picklist Rules (Details: [references/ui-and-toolchains.md](references/ui-and-toolchains.md))

1. **Browser compatibility (`6.x` Chromium + legacy `4.x` `QtWebKit`):**
   - Build core flows on **server-rendered HTML + `<form method="POST">`**. Keep progressive JS in **strict ES5** (`XMLHttpRequest`, `var`, `function`) and avoid CSS Grid, shadows, transitions, or external fonts so both `6.x` Chromium and `4.x` `QtWebKit` stay crisp on e-ink.
2. **E-ink ergonomics & consent safety:**
   - Stark `#000` on `#fff`, 2–3px solid borders, >=48px tap targets, paginated lists instead of scrollbars.
   - Escape all agent/PR/prompt strings as inert text, preserve `1. ... (Recommended)` ordering (`steps` convention), **never auto-submit on option tap** (require an explicit **Submit** button + idempotent `requestId`/`decisionRevision` token), and never ask for secrets in picklist forms (`sudo-secretspec` only).
3. **Reuse `djbclark-ade` Paseo primitives:** Connect host bridges through `~/src/djbclark-ade/bin/ade_paseo_client.py` (`PaseoClient`, `PaseoClient().mcp.send_agent_prompt(...)`, `WsClient`) and `~/src/djbclark-ade/bin/ade_send_guard.py`.

## 5. ADE Build, Port & Device QA Discipline

1. **Builds & tests:** Run local checks through `~/ops/site-private-djbclark/bin/bgrun` (`load-watch ci decide` first); run heavy container/cross-compile builds on CI.
2. **Ports & Paseo scripts:** Register persistent ports or `ephemeral_processes` patterns in `~/ops/site-public-djbclark/registry/ports.yml`. Follow `~/src/djbclark-ade/docs/paseo-workspace-setup.md` (on-demand `type: "service"` scripts on `${HOST:-127.0.0.1}:${PASEO_PORT}` only; never `worktree.setup`, `worktree.teardown`, or `worktree.terminals`). When binding `127.0.0.1:${PASEO_PORT}`, expose it to the Kobo only over `ssh -N -R 127.0.0.1:<kobo-port>:127.0.0.1:${PASEO_PORT} root@<kobo-ip>`, Tailscale Serve, or an authenticated LAN proxy.
3. **Device QA protocol:** Follow `~/src/djbclark-ade/docs/qa-harness.md` (`qa/README.md`, `qa/SETUP.md`, `qa/Justfile` with explicit `<target>`), announce hardware use with `🚨📱🚨 USING — <host> — <why> — ~N min`, and include the full 4-field Paseo designation + interaction venue on HITL turns.
