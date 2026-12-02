# Kobo Device Onboarding & Firmware 6.x Connection Reference

Copyable host/device procedures for Rakuten Kobo e-readers targeting **Firmware `6.x` (`6.0.279225+`, e.g., Clara Colour `kobo12`)**, with legacy `4.x` notes where behavior differs. Never commit device IPs, passwords, or Tailscale auth keys to git — store credentials in `sudo-secretspec`.

## 1. Firmware Upgrade, USB Backup & Configuration (`KOBOeReader`)

1. **Update to Firmware `6.0.279225+` first** (`More > Settings > Device information > Check for updates`, or sideload the device's `6.0+` ZIP into `.kobo/`).
   - **Data-loss rule:** On `5.18.270971` or `6.0.274403`, never roll back, factory reset, or **sign out** if sideloaded books vanished — upgrade directly to `6.0.279225+`.
2. Connect via a data-capable USB cable and tap **Connect** on the Kobo screen. Wait for `/Volumes/KOBOeReader` to mount.
3. Back up `.kobo` and `.adds` off-device before changing anything:
   ```sh
   mkdir -p "$HOME/kobo-backups/$(date +%Y%m%d)"
   rsync -a /Volumes/KOBOeReader/.kobo /Volumes/KOBOeReader/.adds "$HOME/kobo-backups/$(date +%Y%m%d)/"
   ```
4. Inspect exact build string in Nickel (`More > Settings > Device information`) or `/Volumes/KOBOeReader/.kobo/version` (and `/etc/kobo-version` over SSH).
5. Ensure `.kobo/Kobo/Kobo eReader.conf` uses Unix **LF** line endings and contains:
   ```ini
   [FeatureSettings]
   ExcludeSyncFolders=(\\.(?!kobo|adobe).+|([^.][^/]*/)+\\..+)

   [DeveloperSettings]
   AutoUsbGadget=true
   ```
   - Optional for desk testing: `[DeveloperSettings] ForceWifiOn=true` (heavy battery impact).
   - **Avoid** `[FeatureSettings] FullScreenBrowser=true` (removes exit UI until reboot).
6. Always safely eject before disconnecting:
   ```sh
   diskutil eject /Volumes/KOBOeReader
   ```

## 2. Stock OpenSSH (`6.x` & MTK `4.x`) vs KOReader Dropbear (`4.x`)

### Stock OpenSSH (Clara Colour `kobo12` / MediaTek Kobos on `6.x` & `4.x`)

1. With USB mounted, create an empty `/Volumes/KOBOeReader/.kobo/ssh-enabled` file (renaming `ssh-disabled` if present), safely eject, and reboot.
2. Connect interactively once to set the `root` password (store in `sudo-secretspec`) and verify `6.x` build identity:
   ```sh
   ssh root@<kobo-ip>
   ```
3. **Work around `ForceCommand /etc/ssh/initial_ssh_setup.sh` and `HOME=/`:**
   - Do **not** run `ssh root@<ip> "cmd"`, `scp`, `sftp`, or `ssh-copy-id` against port `22`; pipe commands via stdin and write public keys to **`/.ssh/authorized_keys`**:
   ```sh
   # Verify 6.x build & storage over non-interactive stdin SSH
   printf '%s\n' 'uname -a; cat /etc/kobo-version 2>/dev/null || cat /mnt/onboard/.kobo/version' | ssh root@<kobo-ip>

   # Install SSH public key to /.ssh/authorized_keys (root home is /)
   PUBKEY="$(cat ~/.ssh/id_ed25519.pub)"
   printf 'mkdir -p /.ssh && chmod 700 /.ssh && printf "%%s\n" %q >> /.ssh/authorized_keys && chmod 600 /.ssh/authorized_keys && sort -u /.ssh/authorized_keys -o /.ssh/authorized_keys\n' "$PUBKEY" | ssh root@<kobo-ip>

   # Transfer a binary/archive over stock SSH into /mnt/onboard/.adds/ via base64 heredoc
   python3 -c '
   import base64, pathlib, sys
   b64 = base64.b64encode(pathlib.Path(sys.argv[1]).read_bytes()).decode("ascii")
   print(f"base64 -d <<\x27EOF\x27 > {sys.argv[2]}\n{b64}\nEOF\nchmod 755 {sys.argv[2]}\nsync")
   ' ./local-bin /mnt/onboard/.adds/my-bin/my-tool | ssh root@<kobo-ip>
   ```
4. **Harden SSH to key-only authentication once `/.ssh/authorized_keys` works:**
   - Community reports note firmware/mod states where `root` has an empty or cleared password. Once `ssh -o BatchMode=yes root@<kobo-ip>` succeeds over stdin, disable password logins in `/etc/ssh/sshd_config` (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`), verify config and effective root settings (`sshd -t` and `sshd -T`), and reload `sshd` while keeping a test shell open.
   - **6.x OTA note:** Because `6.x` OTA updates replace the full `rootfs.img`, `/etc/ssh/sshd_config` resets on OTA (whereas `.kobo/ssh-enabled` and `/mnt/onboard/.adds/` survive — re-run key hardening after OS updates).

### KOReader Dropbear SSH (Legacy `4.x` `:2222`; unsupported on `5.x`/`6.x`)

1. Install [KOReader](https://github.com/koreader/koreader/wiki/Installation-on-Kobo-devices) (MobileRead `t=314220` one-click ZIP on `4.x`; `koreader-kobov5-*.zip` on `5.x`/`6.x`). Note KOReader's built-in SSH server is reported unsupported on `5.x`/`6.x` — use stock OpenSSH on `6.x`.
2. On `4.x` in KOReader: `Tools > Network > SSH server` -> configure key/port (`2222`) -> enable. Use SFTP subsystem (`sftp -P 2222` or `scp -s -P 2222`):
   ```sh
   sftp -P 2222 root@<kobo-ip>:/mnt/onboard/.adds/
   scp -s -P 2222 ./artifact root@<kobo-ip>:/mnt/onboard/.adds/
   ```

## 3. `Nickelite` (`6.x`), `NickelModManager`, & Legacy `NickelMenu` (`4.x`)

### Install `Nickelite` (Recommended Qt 6 Menu & Action Launcher for `6.x`)

1. Download the release ZIP + `SHA256SUMS` from [`open-source-arena/Nickelite`](https://github.com/open-source-arena/Nickelite) matching your **exact** `.kobo/version` / `/etc/kobo-version` build (e.g., `6.0.279225`), and verify SHA-256 (`shasum -a 256 -c SHA256SUMS`).
2. Copy `Kobo.tgz` (exact filename — `6.x` ignores `KoboRoot.tgz`!) to `/Volumes/KOBOeReader/.kobo/Kobo.tgz` without unpacking it.
   - **Never** stage `.kobo/Kobo.tgz` and `.kobo/update.tar` (used by optional stage1 `KFMon`) in `.kobo/` at the same time.
   - **Qt 6 `/usr/local/Kobo/imageformats/` rule:** Never leave backup `.so` files, failsafe copies, or half-written shared libraries inside `/usr/local/Kobo/imageformats/`; Qt 6 auto-loads every `.so` there. Failsafe copies go one directory up in `/usr/local/Kobo/` (e.g., `/usr/local/Kobo/libnm.so.failsafe`).
3. Safely eject, unplug, and let the Kobo install and reboot. Confirm the **Nickelite** tab appears on the Home screen and opens **Nickelite Settings** (menu configs persist safely across OTAs under `/mnt/onboard/.adds/nm/`).
4. **Optional Mod Lifecycle & OTA Restore (`NickelModManager`):** Installing [`nicoverbruggen/NickelModManager`](https://github.com/nicoverbruggen/NickelModManager) (`Kobo.tgz` on `6.x`) adds **More > Manage Mods**, stores mod backups under `/mnt/onboard/.adds/`, guards failed boots (3-second Home failsafe), and can restore enabled mods automatically after `6.x` `rootfs.img` OTAs.
5. **Legacy `4.x` (`NickelMenu`):** Copy `KoboRoot.tgz` from [`pgaskin/NickelMenu`](https://github.com/pgaskin/NickelMenu/releases) to `/Volumes/KOBOeReader/.kobo/KoboRoot.tgz`, eject, and reboot.

### Expose Loopback Paseo Picklists & Configure `/mnt/onboard/.adds/nm/paseo`

1. Expose your Mac loopback Paseo picklist service (`127.0.0.1:${PASEO_PORT}`) safely without opening unauthenticated LAN access:
   ```sh
   ssh -N -R 127.0.0.1:8787:127.0.0.1:${PASEO_PORT} root@<kobo-ip>
   ```
   (Or use Tailscale Serve / an authenticated reverse proxy bound to a port registered in `ports.yml`.)
2. Create `/Volumes/KOBOeReader/.adds/nm/paseo` (LF line endings; shared format for `Nickelite` `6.x` and `NickelMenu` `4.x`):
   ```text
   menu_item :main    :Paseo Picklists :nickel_wifi:autoconnect
     chain_success                      :nickel_browser:modal:http://127.0.0.1:8787/
   menu_item :browser :Reload          :nickel_browser:modal:http://127.0.0.1:8787/
   menu_item :browser :Quit Browser    :nickel_misc:home
   ```
   - `nickel_wifi:autoconnect` starts connecting asynchronously without waiting for DHCP/association; if Wi-Fi was asleep, wait briefly and tap `Reload`.
   - Optional `Nickelite` `1.5.0+` short-tap bottom-tab override (`.adds/nickelite/tab.ini`, one action only; press-and-hold keeps opening the menu): see [`open-source-arena/Nickelite` tab override docs](https://github.com/open-source-arena/Nickelite/blob/main/docs/tab-override.md).
3. **Uninstall / recovery:** Create empty `.adds/nm/uninstall` and reboot, or power off within 20 seconds of boot. Read runtime diagnostics with `logread` over SSH.

## 4. Tailscale, TLS CAs & `6.x` Persistence

1. **Install CA bundle on Kobo rootfs** (stock Kobo lacks `/etc/ssl/certs/ca-certificates.crt`, breaking TLS in static Go/Rust tools and `tailscaled`): copy Mozilla `cacert.pem` to `/etc/ssl/certs/ca-certificates.crt` over stdin SSH (`base64`) and `sync`.
2. **Persist binaries & state under `/mnt/onboard/.adds/`:** `/var/*` is ephemeral `tmpfs` (wiped every reboot) and `6.x` OTAs replace the entire rootfs (`rootfs.img`, wiping `/usr/local/`, `/etc/`, `/opt/`). Keep custom binaries, configs, and scripts inside `/mnt/onboard/.adds/` (note `tailscaled` runtime state requiring Unix sockets cannot live on FAT32 `/mnt/onboard`, so place socket/ext4 state on `/etc` or `/opt` with a script under `/mnt/onboard/.adds/` that re-provisions `/etc/init.d/rcS` / CA certs after OTAs). Start boot daemons with `nohup setsid ... </dev/null &` and run `sync` before rebooting.
3. **MTK Wi-Fi & bootcount traps:** Ensure Nickel toggles Wi-Fi at least once after boot so `wmt_loader`/`wmt_launcher` initialize the radio (`koreader#16222`). On `5.x`/`6.x` direct custom boots skipping Nickel, call `bootcount-ctl reset` within 4 boots or `Mount` shows a factory-reset prompt whose tap wipes `/mnt/onboard` and userdata.
