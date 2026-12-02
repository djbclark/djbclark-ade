# Kobo E-Ink Web UI & Cross-Compile Toolchains Reference

## 1. `QtWebKit` (`4.x`) + E-Ink Picklist Web Pattern

Firmware `4.x` Nickel's built-in browser uses **Qt5 `QtWebKit`** (and `6.x` uses Chromium). Write the UI so it works cleanly with **zero JS** first, then lightly enhance with strict ES5:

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
    .btn-alt { background: #fff; color: #000; }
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
  <script type="text/javascript">
    /* ES5 ONLY (var, function, XMLHttpRequest) — no const/let/arrows/fetch for FW 4.x QtWebKit */
  </script>
</body>
</html>
```

**Design checklist:**
- No `position: sticky`, CSS Grid, flexbox `gap`, transitions, or background dithering (`#ccc`/`rgba`) that ghost on Kaleido 3.
- Require explicit `POST` **Submit** (never auto-submit on tap or preselect a destructive default) and reject stale/duplicate `request_id`/`revision` tokens on the server.
- Optional `NickelMenu` CSS injection hides browser nav chrome while keeping `modal:` close affordance (verify per firmware before hiding controls).

## 2. Host Paseo Bridge (`djbclark-ade`)

Reuse `~/src/djbclark-ade/bin/ade_paseo_client.py` (`PaseoClient`, `McpClient`, `WsClient`) and `~/src/djbclark-ade/bin/ade_send_guard.py` rather than hand-rolling daemon socket discovery or auth headers:
- `PaseoClient().list_agents(...)`, `list_pending_permissions(...)`, `respond_to_permission(...)` (with automatic `/ws` fallback on local-credential MCP 401), and `McpClient.send_agent_prompt(...)` / `PaseoClient().mcp.send_agent_prompt(...)` (note `mcp` is a property; MCP prompt sending requires `http://`/`unix://` `/mcp/agents` and fails on `ws://`-only targets or `local-credential`-only auth without `/ws` fallback, so prefer `paseo send --json --no-wait` or `ade_send_guard.py` when sending guarded peer/prompt replies).
- Check `~/ops/site-public-djbclark/registry/ports.yml` before binding any persistent HTTP port, or use `paseo.json` on-demand `type: "service"` scripts (`${HOST:-127.0.0.1}:${PASEO_PORT}`) per `~/src/djbclark-ade/docs/paseo-workspace-setup.md`. When the service listens only on `127.0.0.1:${PASEO_PORT}`, expose it to the Kobo via `ssh -N -R 127.0.0.1:<kobo-port>:127.0.0.1:${PASEO_PORT} root@<kobo-ip>` or Tailscale Serve / an authenticated LAN proxy.
- Companion reference repository: [`frdminc/kobo-linux-ai-skill`](https://github.com/frdminc/kobo-linux-ai-skill).

## 3. Native & KOReader Cross-Compilation Targets

| Stack | Target / Command | Notes |
|---|---|---|
| **Go (static ARMv7hf)** | `CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 go build -ldflags="-s -w"` | Needs `/etc/ssl/certs/ca-certificates.crt` on device for HTTPS |
| **Rust (musl ARMv7hf)** | `cross build --release --target armv7-unknown-linux-musleabihf` | Pair with `fbink-rs` if drawing to `/dev/fb0` |
| **C / Qt5 Nickel (`4.x`)** | `ghcr.io/pgaskin/nickeltc:1` (`arm-nickel-linux-gnueabihf-gcc`, `qmake`) | Flags: `-march=armv7-a -mtune=cortex-a8 -mfpu=neon -mfloat-abi=hard -mthumb` |
| **C / Qt6 Nickel (`6.x`)** | Ubuntu 22.04 + GCC 11.5 + Qt 6.5.2 + `glibc <= 2.35` sysroot | `libnickel.so` uses `PT_GNU_RELRO` + `DT_BIND_NOW`; see `nicoverbruggen/NickelMenu` `qt6-support` / `open-source-arena/Nickelite` |
| **`FBInk` CLI / lib** | `NiLuJe/FBInk` (`make kobo` or standalone binary) | Renders text/images/progress bars + `fbink_input_scan`; pause Nickel before full-screen takeover |
| **`NickelDBus` (`qndb`)** | `shermp/NickelDBus` (`com.github.shermp.nickeldbus` `/nickeldbus`) | Control Nickel views, Wi-Fi, toast/dialogs, and listen for `pfmDoneProcessing` via D-Bus/CLI |
| **`KOReader` plugin** | `.adds/koreader/plugins/<name>.koplugin/{_meta.lua,main.lua}` | Runs LuaJIT; extend `WidgetContainer`, register in `MainMenu`, use `NetworkMgr` + `UIManager` |
