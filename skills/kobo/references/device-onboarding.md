# Kobo Device Onboarding & Firmware 6.0+ Connection Reference

Copyable host/device procedures strictly for Rakuten Kobo e-readers running **Firmware `6.0+` (`6.0.279225+`, e.g., Clara Colour `kobo12`)**. Workarounds or installers for `< 6.0` (`4.x` / `5.x`) are prohibited — upgrade any pre-`6.0` unit forward to `6.0.279225+` **after** making a USB backup first. Never commit device IPs, passwords, or Tailscale auth keys to git — store credentials in `sudo-secretspec`.

## 1. USB Backup First, Then Upgrade to `6.0.279225+` (`KOBOeReader`)

1. Connect via a data-capable USB cable and tap **Connect** on the Kobo screen. Wait for `/Volumes/KOBOeReader` to mount.
2. **Back up `.kobo` and `.adds` off-device FIRST** (before changing or upgrading anything):
   ```sh
   mkdir -p "$HOME/kobo-backups/$(date +%Y%m%d)"
   rsync -a /Volumes/KOBOeReader/.kobo /Volumes/KOBOeReader/.adds "$HOME/kobo-backups/$(date +%Y%m%d)/"
   ```
3. Inspect the current build string in `/Volumes/KOBOeReader/.kobo/version` (or `More > Settings > Device information`, or `/etc/kobo-version` over SSH).
4. **If `< 6.0.279225`, upgrade forward to `6.0.279225+`:** Use `More > Settings > Device information > Check for updates`, or while `/Volumes/KOBOeReader` is mounted over USB, **extract the official `6.0+` firmware ZIP on the host and copy its unzipped contents into `/Volumes/KOBOeReader/.kobo/`** (never copy the raw `.zip` file itself into `.kobo/`), safely eject to let the Kobo reboot and install `6.0.279225+`, and then reconnect to re-back up `.kobo/`. Legacy Kobo models whose official firmware line ended below `6.0` are outside the scope of this skill.
   - **Data-loss rule:** On `5.18.270971` or `6.0.274403`, never roll back, factory reset, or **sign out** if sideloaded books vanished — upgrade directly forward to `6.0.279225+` ([Kobo support](https://help.kobo.com/hc/en-us/articles/43753873356055-Missing-books-reading-stats-or-notes-after-Kobo-software-update)).
5. Ensure `.kobo/Kobo/Kobo eReader.conf` uses Unix **LF** line endings and contains:
   ```ini
   [FeatureSettings]
   ExcludeSyncFolders=(\\.(?!kobo|adobe).+|([^.][^/]*/)+\\..+)

   [DeveloperSettings]
   AutoUsbGadget=true
   ```
   - Optional for desk testing: `[DeveloperSettings] ForceWifiOn=true` (heavy battery impact).
   - **Avoid** `[FeatureSettings] FullScreenBrowser=true` (traps UI without close chrome until reboot).
   - Search `devmodeon` (Annotations) only for temporary CFA/syslog diagnostics (`devmodeoff` hides it).
6. Always safely eject before disconnecting:
   ```sh
   diskutil eject /Volumes/KOBOeReader
   ```

## 2. Stock OpenSSH (`6.0+` Port `22` Only)

> **Prohibited legacy SSH:** Do not install `< 6.0` KOReader Dropbear SSH (`:2222`) or one-click `4.x` bundles — KOReader's built-in SSH server is unsupported on `5.x`/`6.x`. Use stock OpenSSH on port `22`.

1. With USB mounted, create an empty `/Volumes/KOBOeReader/.kobo/ssh-enabled` file (renaming `ssh-disabled` if present), safely eject, and reboot.
2. Connect interactively once to set the `root` password (store in `sudo-secretspec`) and verify `6.0.279225+` build identity:
   ```sh
   ssh root@<kobo-ip>
   ```
3. **Work around `ForceCommand /etc/ssh/initial_ssh_setup.sh` and `HOME=/`:**
   - Do **not** run `ssh root@<ip> "cmd"`, `scp`, `sftp`, or `ssh-copy-id` against port `22`; pipe commands via stdin and write public keys to **`/.ssh/authorized_keys`**:
   ```sh
   # Verify 6.0+ build & storage over non-interactive stdin SSH
   printf '%s\n' 'uname -a; cat /etc/kobo-version 2>/dev/null || cat /mnt/onboard/.kobo/version' | ssh root@<kobo-ip>

   # Install SSH public key to /.ssh/authorized_keys (root home is /)
   PUBKEY="$(cat ~/.ssh/id_ed25519.pub)"
   printf 'mkdir -p /.ssh && chmod 700 /.ssh && printf "%%s\n" %q >> /.ssh/authorized_keys && chmod 600 /.ssh/authorized_keys && sort -u /.ssh/authorized_keys -o /.ssh/authorized_keys\n' "$PUBKEY" | ssh root@<kobo-ip>

   # Transfer a binary/archive over stdin SSH: store persistent copy in FAT32 /mnt/onboard/.adds/
   # and stage executable onto ext4 /opt/bin/ with chmod 755 (FAT32 ignores Unix mode bits)
   python3 -c '
   import base64, pathlib, shlex, sys
   add_dst = "/mnt/onboard/.adds/my-bin/my-tool"
   exec_dst = "/opt/bin/my-tool"
   b64 = base64.b64encode(pathlib.Path(sys.argv[1]).read_bytes()).decode("ascii")
   q_add, q_add_dir = shlex.quote(add_dst), shlex.quote(str(pathlib.Path(add_dst).parent))
   q_exec, q_exec_dir = shlex.quote(exec_dst), shlex.quote(str(pathlib.Path(exec_dst).parent))
   print(f"mkdir -p {q_add_dir} {q_exec_dir}\nbase64 -d <<\x27EOF\x27 > {q_add}\n{b64}\nEOF\ncp -f {q_add} {q_exec} && chmod 755 {q_exec}\nsync")
   ' ./local-bin | ssh root@<kobo-ip>
   ```
4. **Harden SSH to key-only authentication once `/.ssh/authorized_keys` works:**
   - Community reports note firmware/mod states where `root` has an empty or cleared password. Once `ssh -o BatchMode=yes root@<kobo-ip>` succeeds over stdin, disable password logins in `/etc/ssh/sshd_config` (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`), verify config and effective root settings (`sshd -t` and `sshd -T`), and reload `sshd` while keeping a test shell open.
   - **OTA reset note:** `6.0+` OTAs replace the full `rootfs.img`, wiping `/.ssh/authorized_keys` alongside `/etc/ssh/sshd_config` (while `.kobo/ssh-enabled` and `/mnt/onboard/.adds/` persist). Keep a backup of your public key under `/mnt/onboard/.adds/` and restore `/.ssh/authorized_keys` (`chmod 700 /.ssh && chmod 600 /.ssh/authorized_keys`) **before** restoring hardened `/etc/ssh/sshd_config` (`PasswordAuthentication no`) after every OTA so SSH never locks out.

## 3. Install `Nickelite` & `NickelModManager` (`6.0+` `.kobo/Kobo.tgz` Only)

> **Prohibited legacy installers:** Never generate or install `.kobo/KoboRoot.tgz`, `pgaskin/NickelMenu` `v0.6.0` (Qt 5), upstream `shermp/NickelDBus` `v0.2.0` (Qt 5 / `KoboRoot.tgz`), or `kobopatch`.

1. Download the release ZIP + `SHA256SUMS` from [`open-source-arena/Nickelite`](https://github.com/open-source-arena/Nickelite) matching your **exact** `.kobo/version` / `/etc/kobo-version` build (e.g., `6.0.279225`), and verify SHA-256 (`shasum -a 256 -c SHA256SUMS`).
2. Copy `Kobo.tgz` (exact filename — `6.0+` ignores `KoboRoot.tgz`) to `/Volumes/KOBOeReader/.kobo/Kobo.tgz` without unpacking it.
   - **Never** stage `.kobo/Kobo.tgz` and `.kobo/update.tar` (optional stage1 `KFMon`) in `.kobo/` at the same time.
   - **Qt 6 `/usr/local/Kobo/imageformats/` rule:** Never leave backup `.so` files, failsafe copies, or half-written shared libraries inside `/usr/local/Kobo/imageformats/`; Qt 6 auto-loads every `.so` there. Failsafe copies go one directory up in `/usr/local/Kobo/` (e.g., `/usr/local/Kobo/libnm.so.failsafe`).
3. Safely eject, unplug, and let the Kobo install and reboot. Confirm the **Nickelite** tab appears on the Home screen and opens **Nickelite Settings** (menu configs persist across OTAs under `/mnt/onboard/.adds/nm/`).
4. **Optional Mod Lifecycle & OTA Restore (`NickelModManager`):** Installing [`nicoverbruggen/NickelModManager`](https://github.com/nicoverbruggen/NickelModManager) (`Kobo.tgz`) adds **More > Manage Mods**, stores mod backups under `/mnt/onboard/.adds/`, guards failed boots (3-second Home failsafe), and restores enabled mods automatically after `6.0+` `rootfs.img` OTAs.

### Expose Loopback Paseo Picklists & Configure `/mnt/onboard/.adds/nm/paseo`

1. Expose your Mac loopback Paseo picklist service (`127.0.0.1:${PASEO_PORT}`) safely without opening unauthenticated LAN access:
   ```sh
   ssh -N -R 127.0.0.1:8787:127.0.0.1:${PASEO_PORT} root@<kobo-ip>
   ```
   (Or use Tailscale Serve / an authenticated reverse proxy bound to a port registered in `ports.yml`.)
2. Create `/Volumes/KOBOeReader/.adds/nm/paseo` (Unix LF line endings):
   ```text
   menu_item :main    :Paseo Picklists :nickel_wifi:autoconnect
     chain_success                      :nickel_browser:modal:http://127.0.0.1:8787/
   menu_item :browser :Reload          :nickel_browser:modal:http://127.0.0.1:8787/
   menu_item :browser :Quit Browser    :nickel_misc:home
   ```
   - `nickel_wifi:autoconnect` starts connecting asynchronously without waiting for DHCP/association; if Wi-Fi was asleep, wait briefly and tap `Reload`.
   - Optional `Nickelite` `1.5.0+` short-tap bottom-tab override (`.adds/nickelite/tab.ini`, one action only; press-and-hold keeps opening the menu): see [`open-source-arena/Nickelite` tab override docs](https://github.com/open-source-arena/Nickelite/blob/main/docs/tab-override.md).
3. **Uninstall / recovery:** Create empty `.adds/nm/uninstall` and reboot, or power off within 20 seconds of boot. Read runtime diagnostics with `logread` over SSH.

## 4. Tailscale, TLS CAs, Static Linux Userland & MTK `6.0+` Notes

1. **Install CA bundle on Kobo rootfs** (stock Kobo lacks `/etc/ssl/certs/ca-certificates.crt`, breaking TLS in static Go/Rust tools and `tailscaled`): copy Mozilla `cacert.pem` to `/etc/ssl/certs/ca-certificates.crt` over stdin SSH (`base64`) and `sync`.
2. **Understand all three storage tiers for Tailscale & boot persistence:**
   - **FAT32 `/mnt/onboard/.adds/`:** Survives every reboot and `6.0+` OTA, but does not support Unix sockets or POSIX mode bits, and is readable by any USB-connected host (`KOBOeReader`). Store static `tailscale`/`tailscaled` binaries, CA bundles, public keys, `rcS` snippets, and your post-OTA re-seed script here.
   - **`tmpfs` (`/var/lib`, `/var/log`, `/var/run`):** Wiped every reboot; bind runtime sockets such as `/var/run/tailscale/tailscaled.sock` here or on ext4.
   - **ext4 rootfs (`/.ssh/`, `/etc/`, `/opt/`, `/usr/local/`):** Supports Unix permissions and private state files (e.g., `/.ssh/authorized_keys` and `/opt/tailscale/tailscaled.state`), **but is wiped on every `6.0+` full-`rootfs.img` OTA**. Because OTAs wipe `/.ssh/`, `/etc/`, `/opt/`, and `/etc/init.d/rcS` (while `.kobo/ssh-enabled` and `/mnt/onboard/.adds/` survive), after an OTA bootstrap your re-seed script once via interactive SSH (temporary password login if key auth was wiped) or a `Nickelite` `cmd_spawn` menu entry, restoring `/.ssh/authorized_keys` (`chmod 700 /.ssh && chmod 600 /.ssh/authorized_keys`) **before** hardened `/etc/ssh/sshd_config`, `/etc/ssl/certs/ca-certificates.crt`, and `/etc/init.d/rcS`. For Tailscale node identity: **prefer re-authenticating after OTAs with an auth key from `sudo-secretspec`** (copying `tailscaled.state` to FAT32 `/mnt/onboard/.adds/` exposes the node's private WireGuard key to any USB host, so only use state backup if you explicitly accept that trade-off). Run **`tailscale set --accept-dns=false`** so Tailscale does not clobber `/etc/resolv.conf`. Start boot daemons with `nohup setsid ... </dev/null &` and `sync` before rebooting.
3. **Static userland tools (`KoboStuff`, `efbpad`) on `6.0+`:** Upstream [`KoboStuff`](https://www.mobileread.com/forums/showthread.php?t=254214) and [`enthdegree/efbpad`](https://github.com/enthdegree/efbpad) distribute legacy `KoboRoot.tgz` archives. Never copy `KoboRoot.tgz` into `.kobo/` on `6.0+`; extract the static `armv7l` binaries (`rsync`, `htop`, `tmux`, `curl`, `jq`, `fbgrab`, `fbink`, `efbpad`) on your host first, place persistent copies under `/mnt/onboard/.adds/`, and stage executables with `chmod 755` into `/opt/bin/`. BLE keyboards can pair via `bluetoothctl` for `/dev/input/event*` terminal sessions.
4. **KOReader (`koreader-kobov5`), Wi-Fi & bootcount traps:** Install `koreader-kobov5-*.zip` (`v2026.07+`) into `/mnt/onboard/.adds/koreader` (includes Terminal emulator and works with MTK `hotspot.koplugin`; note KOReader built-in SSH is unsupported on `6.0+`, and on `6.0.279225` exit KOReader via **`Exit -> Reboot device`** rather than `Exit -> Exit`). Ensure Nickel toggles Wi-Fi at least once after boot so `wmt_loader`/`wmt_launcher` initialize the radio (`koreader#16222`), and do not suspend Nickel while plugged into a charger. On direct non-Nickel custom boots, run `bootcount-ctl reset` within 4 boots or `Mount` shows a factory-reset prompt whose tap wipes `/mnt/onboard` and userdata.
