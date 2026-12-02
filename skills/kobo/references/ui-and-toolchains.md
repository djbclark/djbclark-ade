# Kobo E-Ink Web UI, Firmware 6.0+ & Qt 6 Cross-Compile Reference

Strictly targets **Firmware `6.0+` (`6.0.279225+`, Clara Colour `kobo12`)**. Toolchains, packaging formats, and browser fallbacks for deprecated `< 6.0` (`4.x` / `5.x`) firmware — `QtWebKit` ES5 caps, `KoboRoot.tgz`, `NickelTC`, `kobuild:nickel-qt5`, Qt 5 `NickelMenu`, and `kobopatch` — are prohibited.

## 1. Firmware `6.0+` Target Architecture

| Component | Firmware `6.0+` (`6.0.279225+`, Exclusive Target) |
|---|---|
| **OS & Userland** | ARMv7hf Yocto Linux (`4.9.77` on MT8113t Clara Colour `kobo12`), `glibc 2.35`, BusyBox, `PT_GNU_RELRO` + `DT_BIND_NOW` on `libnickel.so` |
| **GUI & Web Engine** | **Qt 6.5.2** (`CMake` / C++17+, RHI graphics stack) + **Chromium** WebEngine |
| **Update Archive** | **`.kobo/Kobo.tgz`** (extracts into `/usr/local/Kobo/` plugins; full OS updates use Zstd ext4 `update.tar`; `KoboRoot.tgz` prohibited) |
| **OTA Update Behavior** | **Full `rootfs.img` replacement** wipes `/usr/local/Kobo/`, `/etc/`, `/opt/`, while `/mnt/onboard/.adds/` persists |
| **Plugin Auto-Loading** | Qt 6 auto-loads **every `.so`** in `/usr/local/Kobo/imageformats/` — failsafes belong one level up in `/usr/local/Kobo/` |
| **Menu / Mod Manager** | [`open-source-arena/Nickelite`](https://github.com/open-source-arena/Nickelite) + [`nicoverbruggen/NickelModManager`](https://github.com/nicoverbruggen/NickelModManager) |
| **Cross-Compile SDK** | [`nicoverbruggen/kobuild`](https://github.com/nicoverbruggen/kobuild) (`ghcr.io/nicoverbruggen/kobuild:nickel-qt6` / `kobuild:qt6` alias + QEMU ARM harness) |

## 2. E-Ink Picklist Web Pattern (`6.0+` Chromium WebEngine)

Nickel `6.0+` renders `nickel_browser:modal` in Chromium WebEngine. Baseline every interactive view on **server-rendered HTML + `<form method="POST">`** so zero JS is required to read or submit decisions, while enhancing freely with clean standard DOM/Fetch JS supported by Chromium (no `QtWebKit` ES5 fallbacks needed):

```html
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Paseo Picklists</title>
  <style>
    body { margin: 12px; background: #fff; color: #000; font-family: sans-serif; font-size: 20px; line-height: 1.35; }
    .card { border: 3px solid #000; padding: 12px; margin-bottom: 14px; }
    .opt { display: block; border: 2px solid #000; padding: 14px; margin: 10px 0; min-height: 48px; }
    .opt input { width: 24px; height: 24px; vertical-align: middle; margin-right: 10px; }
    .btn { display: inline-block; background: #000; color: #fff; border: 3px solid #000; padding: 14px 22px; font-size: 20px; font-weight: bold; min-height: 48px; }
  </style>
</head>
<body>
  <div class="card">
    <p><strong>1/1</strong> — Choose deployment target (escaped plain text only).</p>
    <form method="POST" action="/submit">
      <input type="hidden" name="request_id" value="req_opaque_id">
      <input type="hidden" name="revision" value="1">
      <label class="opt"><input type="radio" name="choice" value="1"> 1. Option A (Recommended)</label>
      <label class="opt"><input type="radio" name="choice" value="2"> 2. Option B</label>
      <p><button type="submit" class="btn">Submit</button></p>
    </form>
  </div>
</body>
</html>
```

**Design checklist:**
- Pure `#000` on `#fff`, 2–3px solid borders, >=48px tap targets, pagination instead of scrollbars, and zero animations, shadows, or gradients that ghost on Kaleido 3 / e-ink.
- Require explicit `POST` **Submit** (never auto-submit on tap or preselect a destructive default) and reject stale/duplicate `request_id`/`revision` tokens on the server.
- Optional `Nickelite` CSS injection (`nickel_browser:modal:<url> <css>`) hides extraneous browser chrome while preserving the modal close button (verify per firmware build before hiding controls).

## 3. Host Paseo Bridge (`djbclark-ade`)

Reuse `~/src/djbclark-ade/bin/ade_paseo_client.py` (`PaseoClient`, `McpClient`, `WsClient`) and `~/src/djbclark-ade/bin/ade_send_guard.py` rather than hand-rolling daemon socket discovery or auth headers:
- `PaseoClient().list_agents(...)`, `list_pending_permissions(...)`, `respond_to_permission(...)` (with automatic `/ws` fallback on local-credential MCP 401), and `McpClient.send_agent_prompt(...)` / `PaseoClient().mcp.send_agent_prompt(...)` (note `mcp` is a property; MCP prompt sending requires `http://`/`unix://` `/mcp/agents` and fails on `ws://`-only targets or `local-credential`-only auth without `/ws` fallback, so prefer `paseo send --json --no-wait` or `ade_send_guard.py` when sending guarded peer/prompt replies).
- Check `~/ops/site-public-djbclark/registry/ports.yml` before binding any persistent HTTP port, or use `paseo.json` on-demand `type: "service"` scripts (`${HOST:-127.0.0.1}:${PASEO_PORT}`) per `~/src/djbclark-ade/docs/paseo-workspace-setup.md`. When the service listens only on `127.0.0.1:${PASEO_PORT}`, expose it to the Kobo via `ssh -N -R 127.0.0.1:<kobo-port>:127.0.0.1:${PASEO_PORT} root@<kobo-ip>` or Tailscale Serve / an authenticated LAN proxy.
- Companion reference repository: [`frdminc/kobo-linux-ai-skill`](https://github.com/frdminc/kobo-linux-ai-skill).

## 4. `kobuild` Qt 6 SDK & Active `6.0+` Reference Codebases

### Qt 6 Cross-Compilation Workflow (`kobuild:nickel-qt6`)

Pull Nico Verbruggen's maintained OCI SDK container (supports Linux `amd64` and Apple Silicon/`arm64` hosts; produces ARM32 EABI5 binaries for Kobo `6.0+`, plus `kobuild:linux` for headless offscreen UI tests):

```sh
# Pull canonical Qt 6 SDK (ghcr.io/nicoverbruggen/kobuild:qt6 is a compatibility alias)
docker pull ghcr.io/nicoverbruggen/kobuild:nickel-qt6
# Or build locally with Podman: CONTAINER_ENGINE=podman ./build.sh nickel-qt6

# Cross-compile a Qt 6 CMake shared library / NickelHook plugin
docker run --rm -v "$PWD:/work" -w /work ghcr.io/nicoverbruggen/kobuild:nickel-qt6 \
  sh -c 'cmake -S . -B build/nickel-qt6 -G Ninja && cmake --build build/nickel-qt6'

# Verify ARM32 shared-object ABI
file build/nickel-qt6/*.so
# Expected: ELF 32-bit LSB shared object, ARM, EABI5 ...
```

- When deploying Qt 6 plugins via `.kobo/Kobo.tgz`, install the `.so` cleanly into `/usr/local/Kobo/imageformats/` with zero backup/partial `.so` files in that directory, place failsafe markers one directory up in `/usr/local/Kobo/`, and store configs/assets in `/mnt/onboard/.adds/` so `6.0+` `rootfs.img` OTAs do not wipe user data.

### Active `6.0+` Reference Codebases & Targets

| Target / Repo | Purpose & Key Pattern |
|---|---|
| [`nicoverbruggen/kobuild`](https://github.com/nicoverbruggen/kobuild) | Canonical Docker/Podman Qt 6 SDK (`nickel-qt6` / `qt6`, `linux` offscreen Qt test runner, CMake presets) |
| [`open-source-arena/Nickelite`](https://github.com/open-source-arena/Nickelite) | Native Qt 6 `NickelHook` plugin on `6.0.x`: custom soft keyboard integration from Qt 6 widgets, QEMU ARM + VNC simulator tests, and `.kobo/Kobo.tgz` packaging (`nickel_extras` removed on Qt 6) |
| [`nicoverbruggen/NickelModManager`](https://github.com/nicoverbruggen/NickelModManager) & [`nicoverbruggen/kobalt`](https://github.com/nicoverbruggen/kobalt) | Safe Qt 6 `libnickel.so` hooking with hash checks, 3s Home failsafe, **Restore after firmware updates**, and Qt 6 + desktop CMake structure |
| **`KOReader` (`koreader-kobov5`)** | Standalone LuaJIT / framebuffer / input stack in `/mnt/onboard/.adds/koreader` (Terminal emulator, `hotspot.koplugin`; exit via `Reboot device` on `6.0.279225`) |
| **Static Go / Rust + `FBInk` + `efbpad` (`armv7l`)** | `CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 go build -ldflags="-s -w"` or `arm-linux-musleabihf` + [`NiLuJe/FBInk`](https://github.com/NiLuJe/FBInk) (Kaleido 3 RGBA) or [`enthdegree/efbpad`](https://github.com/enthdegree/efbpad) binaries extracted cleanly to `/mnt/onboard/.adds/` (needs `/etc/ssl/certs/ca-certificates.crt` for HTTPS) |
