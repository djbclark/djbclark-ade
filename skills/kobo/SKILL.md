---
name: kobo
description: >-
  Develop, deploy, and debug software strictly for Rakuten Kobo Firmware 6.0+
  (6.0.279225+, e.g., Clara Colour kobo12) using Qt 6 / Chromium WebEngine /
  kobuild:nickel-qt6 / Nickelite / NickelModManager / KOReader (koreader-kobov5) /
  FBInk / ARMv7hf Linux binaries, USB/SSH/Tailscale onboarding, and Paseo
  picklists. Use when targeting a Kobo e-reader, upgrading pre-6.0 devices to
  6.0+, configuring OpenSSH/Nickelite/Tailscale, cross-compiling Qt 6 plugins,
  avoiding 6.x packaging traps, or building Paseo e-ink UIs. Firmware < 6.0
  (4.x / 5.x) is strictly prohibited.
---

# Rakuten Kobo Software Development & Onboarding (Firmware `6.0+` Only)

Companion repository for prior art, QA harness (`qa/Justfile`), and Paseo e-ink picklist UI: [`frdminc/kobo-linux-ai-skill`](https://github.com/frdminc/kobo-linux-ai-skill).

## 1. Strict Target Policy (`6.0+` Only — `< 6.0` Prohibited)

1. **Firmware `6.0+` (`6.0.279225+`, Clara Colour `kobo12`) ONLY:**
   - **Prohibited `< 6.0` rule:** Do **not** develop, build, test, package, or maintain fallback code, installers, or docs for deprecated Firmware `4.x` or `5.x`.
   - **Mandatory backup-then-upgrade rule:** First connect over USB and back up `.kobo/` and `.adds/` off-device (§3.1). Then inspect `.kobo/version`: if `< 6.0.279225`, upgrade forward to `6.0.279225+` (`More > Settings > Device information > Check for updates`, or extract the official `6.0+` firmware ZIP on your host and copy its unzipped contents into `/Volumes/KOBOeReader/.kobo/` while mounted over USB — never copy the `.zip` archive itself — then safely eject). On `5.18.270971` or `6.0.274403`, never roll back, factory reset, or **sign out** — upgrade forward directly. Legacy Kobo models whose official firmware line ended below `6.0` are outside the scope of this skill.
   - **Banned legacy artifacts (never produce or stage):** `.kobo/KoboRoot.tgz`, Qt 5 / `qmake` / `NickelTC` / `kobuild:nickel-qt5`, Qt 5 `NickelMenu` `v0.6.0`, upstream `shermp/NickelDBus` `v0.2.0` (`qndb`, Qt 5 `NickelTC` / `KoboRoot.tgz`), `kobopatch` / web patchers, `4.x` KOReader one-click bundles or built-in Dropbear `:2222` SSH, `devmodeon` telnet (`4.x`-only), and `QtWebKit` ES5-only browser fallbacks.
2. **Embedded ARMv7hf Linux, NOT Android:** Stock Kobo e-readers (Clara Colour N367B / `kobo12`, Clara BW `N365`, Libra Colour on MT8113t + Linux 4.9.77, ~512 MiB RAM, BusyBox + glibc) run Kobo's Qt **Nickel** shell as `root`. There is **no `adb`**, no Shizuku, no Termux, and no `AccessibilityService`. InkBox OS and postmarketOS cannot boot on Clara Colour due to MediaTek SoC drivers, soldered eMMC (no internal microSD slot), Kaleido 3 proprietary waveform coupling, and signature-verified boot (`CONFIG_FIT_SIGNATURE=y`) — **never flash boot partitions or attempt custom OS/kernel installs**.
3. **`6.0+` Stack & 3 Critical Packaging Traps:**
   - **Runtime stack:** Yocto + **Qt 6.5.2** (`CMake` / C++17+, RHI graphics, `glibc 2.35`, `PT_GNU_RELRO` + `DT_BIND_NOW` on `libnickel.so`) and **Chromium** WebEngine.
   - **Archive name (`.kobo/Kobo.tgz`):** Firmware `6.0+` ignores `KoboRoot.tgz`. Package hooks strictly as **`.kobo/Kobo.tgz`** (extracts into `/usr/local/Kobo/`), and never stage `.kobo/Kobo.tgz` alongside `.kobo/update.tar` (optional stage1 `KFMon`).
   - **Qt 6 `/usr/local/Kobo/imageformats/` auto-load:** Qt 6 auto-loads *every* shared library inside `/usr/local/Kobo/imageformats/`. Never leave backup `.so` files, failsafe copies, or half-written binaries inside `imageformats/` — failsafes belong one directory up in `/usr/local/Kobo/` (e.g., `/usr/local/Kobo/libnm.so.failsafe`).
   - **Full `rootfs.img` OTA wipes:** `6.0+` OTAs replace `/` wholesale, wiping `/usr/local/Kobo/`, `/etc/`, and `/opt/`, while FAT32 `/mnt/onboard/.adds/` persists. Keep all persistent binaries, configs, backed-up state, and re-seed scripts in `/mnt/onboard/.adds/` (and optionally use `NickelModManager`'s **Restore after firmware updates**). Direct non-Nickel boots must also run `bootcount-ctl reset` within 4 boots or `Mount` shows a factory-reset prompt whose tap wipes userdata.

## 2. Choose the Right `6.0+` Application Stack

1. **`Nickelite` Modal Browser + Host HTTP Server (default for Paseo & AI picklists):**
   - Zero native cross-compile; launches inside stock Nickel alongside reading (`nickel_browser:modal:<url> <css>`) on `6.0+` Chromium WebEngine.
   - Verified `6.0.279225` `Nickelite` capabilities ([feature matrix](https://github.com/open-source-arena/Nickelite/blob/main/docs/feature-matrix.md)): `cmd_spawn`, `cmd_output`, `nickel_browser:modal` (+ CSS injection), `nickel_wifi`, `nickel_setting:dark_mode`, `nickel_screenshot:capture`, `kfmon`, and `.adds/nickelite/tab.ini` short-tap override. Note `nickel_extras` games/sketchpad (`ExtrasPluginLoader::loadPlugin`), old Qt 5 Bluetooth entry points, and Pocket/Reading Life are unsupported/removed on Qt 6.
2. **Native Qt 6 C++ Plugins (`kobuild:nickel-qt6` + `NickelHook` / `Nickelite` / `NickelModManager`):**
   - Required when adding native Qt 6 shell UI hooks on `6.0+`; cross-compile with `ghcr.io/nicoverbruggen/kobuild:nickel-qt6` (`kobuild:qt6` alias) + `CMake` + Ninja and keep persistent state under `/mnt/onboard/.adds/`.
3. **Static ARMv7hf Tools, `FBInk`, Terminal (`efbpad`), & `KOReader` (`koreader-kobov5`):**
   - Store static `armv7l` binaries/plugins under `/mnt/onboard/.adds/` — immune to OTA `rootfs.img` wipes — and copy executables to ext4 (e.g., `/opt/bin/`) with `chmod 755` since FAT32 ignores mode bits. Unpack legacy userland tarballs (e.g., `KoboStuff`, `efbpad`) on your host and copy only static binaries into `/mnt/onboard/.adds/` — **never** drop `KoboRoot.tgz` into `.kobo/`.
   - Use **`koreader-kobov5`** (`v2026.07+`) for `.koplugin` LuaJIT extensions, built-in Terminal emulator, and `hotspot.koplugin`; on `6.0.279225`, exit KOReader via **`Exit -> Reboot device`** (`Exit -> Exit` can freeze on boot animation). Do not draw directly to `/dev/fb0` while Nickel is actively repainting; use `FBInk` Kaleido 3 color RGBA safely only when standalone or when Nickel is paused/stopped.

## 3. Connecting & Developer Onboarding (Details: [references/device-onboarding.md](references/device-onboarding.md))

1. **USB backup first, then upgrade to `6.0.279225+`:** Mount `/Volumes/KOBOeReader` over a data-capable USB cable and back up `.kobo/` and `.adds/` off-device **before** changing or upgrading anything. Check `.kobo/version`, upgrade `< 6.0.279225` units forward to `6.0.279225+`, always write Unix **LF** line endings, and safely eject (`diskutil eject`) before unplugging.
2. **`Kobo eReader.conf` essentials:** Set `[FeatureSettings] ExcludeSyncFolders` so Nickel (`>= 4.17`) skips `.adds/`; set `[DeveloperSettings] AutoUsbGadget=true`; never set `FullScreenBrowser=true` (traps UI until reboot). Search `devmodeon` (Annotations) only for temporary CFA/syslog diagnostics (`devmodeoff` hides it).
3. **Stock OpenSSH (`6.0+` port `22` only):**
   - Create empty `.kobo/ssh-enabled` (rename `ssh-disabled` if present), eject, reboot, set `root` password via interactive `ssh root@<kobo-ip>`, and confirm `uname -a` + `/etc/kobo-version`.
   - `ForceCommand /etc/ssh/initial_ssh_setup.sh` breaks `ssh root@ip cmd`, `scp`, `sftp`, and `ssh-copy-id`: pipe commands via stdin (`printf '%s\n' 'uname -a' | ssh root@ip`) and transfer persistent payloads via `base64` heredoc into `/mnt/onboard/.adds/` (using `mkdir -p`, copying to ext4 `/opt/bin/` + `chmod 755` for execution).
   - `root`'s home in `/etc/passwd` is `/`, so SSH authorized keys live at **`/.ssh/authorized_keys`** (not `/root/.ssh/authorized_keys`). Once key-based stdin SSH succeeds, harden `/etc/ssh/sshd_config` (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`, `sshd -t` / `sshd -T`) and keep a host script to re-apply hardening after `6.0+` OTAs.
4. **Tailscale, TLS CAs & MTK hardware quirks:**
   - Stock firmware ships **no root CA bundle**: copy Mozilla `cacert.pem` to `/etc/ssl/certs/ca-certificates.crt` before running TLS/Tailscale binaries.
   - Storage tiers: `/var/*` is `tmpfs` (wiped each boot; use `/var/run/tailscale/tailscaled.sock`); `/mnt/onboard/.adds/` is FAT32 (persists across OTAs, no Unix sockets/perms); `/etc/`, `/.ssh/`, and `/opt/` are ext4 but wiped on every `6.0+` `rootfs.img` OTA. Copy `tailscaled.state` and your SSH public key backup (`authorized_keys`) into `/mnt/onboard/.adds/` after auth and restore `/.ssh/authorized_keys` **before/alongside** `/etc/ssh/sshd_config` (plus `tailscaled.state`, `/etc/ssl/certs/ca-certificates.crt`, and `/etc/init.d/rcS`) via a post-OTA re-seed script — otherwise disabling password auth or running an OTA locks out SSH / loses Tailscale node identity. Run **`tailscale set --accept-dns=false`** so `/etc/resolv.conf` stays intact, start boot hooks with `nohup setsid`, and `sync` before reboot.
   - MTK Kobos drop Wi-Fi on sleep (`nickel_wifi:autoconnect`), need Nickel to toggle Wi-Fi once after boot (`wmt_loader`/`wmt_launcher`), and can freeze on suspend while plugged into a charger. BLE keyboards can be paired via `bluetoothctl` for `efbpad` (`/dev/input/event*`).

## 4. E-Ink Web UI & Paseo Picklist Rules (Details: [references/ui-and-toolchains.md](references/ui-and-toolchains.md))

1. **Firmware `6.0+` Chromium Baseline (no `< 6.0` workarounds):**
   - Baseline every view in **server-rendered HTML + `<form method="POST">`** so core interactions need zero client JS; progressive JS may target modern `6.0+` Chromium WebEngine cleanly (no `QtWebKit` ES5 compromises).
2. **E-ink ergonomics & consent safety:**
   - Stark `#000` on `#fff`, 2–3px solid borders, >=48px tap targets, pagination instead of scrollbars, zero animations/shadows/hover states that ghost on Kaleido 3.
   - Escape all agent/PR/prompt strings as inert text, preserve `1. ... (Recommended)` ordering (`steps` convention), **never auto-submit on option tap** (require an explicit **Submit** button + idempotent `requestId`/`decisionRevision` token), and never ask for secrets in web forms (`sudo-secretspec` only).
3. **Reuse `djbclark-ade` Paseo primitives:** Connect host bridges through `~/src/djbclark-ade/bin/ade_paseo_client.py` (`PaseoClient`, `PaseoClient().mcp.send_agent_prompt(...)`, `WsClient`) and `~/src/djbclark-ade/bin/ade_send_guard.py`.

## 5. ADE Build, Port & Device QA Discipline

1. **Builds & tests:** Run local checks through `~/ops/site-private-djbclark/bin/bgrun` (`load-watch ci decide` first); run heavy container/cross-compile builds on CI.
2. **Ports & Paseo scripts:** Register persistent ports or `ephemeral_processes` patterns in `~/ops/site-public-djbclark/registry/ports.yml`. Follow `~/src/djbclark-ade/docs/paseo-workspace-setup.md` (on-demand `type: "service"` scripts on `${HOST:-127.0.0.1}:${PASEO_PORT}` only; never `worktree.setup`, `worktree.teardown`, or `worktree.terminals`). When binding `127.0.0.1:${PASEO_PORT}`, expose it to the Kobo only over `ssh -N -R 127.0.0.1:<kobo-port>:127.0.0.1:${PASEO_PORT} root@<kobo-ip>`, Tailscale Serve, or an authenticated LAN proxy.
3. **Device QA protocol:** Follow `~/src/djbclark-ade/docs/qa-harness.md` (`qa/README.md`, `qa/SETUP.md`, `qa/Justfile` with explicit `<target>`), announce hardware use with `🚨📱🚨 USING — <host> — <why> — ~N min`, and include the full 4-field Paseo designation + interaction venue on HITL turns.
