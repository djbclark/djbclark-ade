# Kobo Device Onboarding & Connection Reference

Copyable host/device procedures for Rakuten Kobo e-readers. Never commit device IPs, passwords, or Tailscale auth keys to git — store credentials in `sudo-secretspec`.

## 1. USB Backup & Configuration (`KOBOeReader`)

1. Connect via a data-capable USB cable and tap **Connect** on the Kobo screen. Wait for `/Volumes/KOBOeReader` to mount.
2. Back up system directories off-device:
   ```sh
   mkdir -p "$HOME/kobo-backups/$(date +%Y%m%d)"
   rsync -a /Volumes/KOBOeReader/.kobo /Volumes/KOBOeReader/.adds "$HOME/kobo-backups/$(date +%Y%m%d)/"
   ```
3. Inspect firmware version in Nickel (`More > Settings > Device information`) or from `/Volumes/KOBOeReader/.kobo/version`.
4. Ensure `.kobo/Kobo/Kobo eReader.conf` uses **LF** line endings and contains:
   ```ini
   [FeatureSettings]
   ExcludeSyncFolders=(\\.(?!kobo|adobe).+|([^.][^/]*/)+\\..+)

   [DeveloperSettings]
   AutoUsbGadget=true
   ```
   - Optional for desk testing: `[DeveloperSettings] ForceWifiOn=true` (heavy battery impact).
   - **Avoid** `[FeatureSettings] FullScreenBrowser=true` (removes exit UI until reboot).
5. Always safely eject before disconnecting:
   ```sh
   diskutil eject /Volumes/KOBOeReader
   ```

## 2. Stock OpenSSH vs KOReader Dropbear SSH

### Stock OpenSSH (MediaTek Kobos: Clara Colour / BW, Libra Colour)

1. Rename `/Volumes/KOBOeReader/.kobo/ssh-disabled` -> `/Volumes/KOBOeReader/.kobo/ssh-enabled`, safely eject, and reboot.
2. Connect interactively once to set the `root` password (save in `sudo-secretspec`):
   ```sh
   ssh root@<kobo-ip>
   ```
3. **Work around `ForceCommand /etc/ssh/initial_ssh_setup.sh` and `HOME=/`:**
   - Do **not** run `ssh root@<ip> "cmd"`, `scp`, `sftp`, or `ssh-copy-id` against port `22`; pipe scripts via stdin and put keys in `/.ssh/authorized_keys`:
   ```sh
   # Run non-interactive commands via stdin
   printf '%s\n' 'uname -a; cat /mnt/onboard/.kobo/version' | ssh root@<kobo-ip>

   # Install SSH public key to /.ssh/authorized_keys (root home is /)
   PUBKEY="$(cat ~/.ssh/id_ed25519.pub)"
   printf 'mkdir -p /.ssh && chmod 700 /.ssh && printf "%%s\n" %q >> /.ssh/authorized_keys && chmod 600 /.ssh/authorized_keys && sort -u /.ssh/authorized_keys -o /.ssh/authorized_keys\n' "$PUBKEY" | ssh root@<kobo-ip>

   # Push a binary/file over stock SSH via base64 heredoc
   python3 -c '
   import base64, pathlib, sys
   b64 = base64.b64encode(pathlib.Path(sys.argv[1]).read_bytes()).decode("ascii")
   print(f"base64 -d <<\x27EOF\x27 > {sys.argv[2]}\n{b64}\nEOF\nchmod 755 {sys.argv[2]}\nsync")
   ' ./local-bin /opt/my-bin | ssh root@<kobo-ip>
   ```
4. **Harden SSH to key-only authentication once `/.ssh/authorized_keys` is verified:**
   - Community reports note firmware/mod states where `root` has an empty or cleared password. Once key-based `ssh -o BatchMode=yes root@<kobo-ip>` succeeds over stdin, disable password logins in `/etc/ssh/sshd_config` (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`), verify the config and effective root settings (`sshd -t` and `sshd -T`), and reload `sshd` while keeping one test shell open.

### KOReader Dropbear SSH (`:2222`, supports `scp -s` and `sftp`)

1. Install [KOReader](https://github.com/koreader/koreader/wiki/Installation-on-Kobo-devices) (MobileRead `t=314220` one-click ZIP on `4.x`, or `koreader-kobov5-*.zip` on `5.x`/`6.x`; note KOReader SSH is reported unsupported on `5.x`/`6.x`).
2. In KOReader: `Tools > Network > SSH server` -> configure key/port (`2222`) -> enable. Standard SFTP works (use `scp -s -P 2222` on modern OpenSSH clients so SCP uses the SFTP subsystem):
   ```sh
   sftp -P 2222 root@<kobo-ip>:/mnt/onboard/.adds/
   scp -s -P 2222 ./artifact root@<kobo-ip>:/mnt/onboard/.adds/
   ```

## 3. `NickelMenu` Install, Modal Browser Config & Failsafe

1. **Firmware `4.x`:** Copy `KoboRoot.tgz` from [pgaskin/NickelMenu](https://github.com/pgaskin/NickelMenu/releases) to `/Volumes/KOBOeReader/.kobo/KoboRoot.tgz`, eject, and wait for reboot.
   **Firmware `5.x`/`6.x`:** Use `Kobo.tgz` from [nicoverbruggen/NickelMenu](https://github.com/nicoverbruggen/NickelMenu/releases) (Qt6 fork) instead.
2. Expose your Mac loopback Paseo picklist service (`127.0.0.1:${PASEO_PORT}`) safely without opening unauthenticated LAN access:
   - **Recommended on USB/SSH/Tailscale:** Open a reverse SSH tunnel from the Mac:
     ```sh
     ssh -N -R 127.0.0.1:8787:127.0.0.1:${PASEO_PORT} root@<kobo-ip>
     ```
     and point `NickelMenu` at `http://127.0.0.1:8787/`. Alternatively use Tailscale Serve or an authenticated reverse proxy bound to a port registered in `ports.yml`.
3. Add `/Volumes/KOBOeReader/.adds/nm/paseo` (LF line endings):
   ```text
   menu_item :main    :Paseo Picklists :nickel_wifi:autoconnect
     chain_success                      :nickel_browser:modal:http://127.0.0.1:8787/
   menu_item :browser :Reload          :nickel_browser:modal:http://127.0.0.1:8787/
   menu_item :browser :Quit Browser    :nickel_misc:home
   ```
   - `nickel_wifi:autoconnect` starts connecting asynchronously and does **not** wait for DHCP/link completion before opening the modal browser; if Wi-Fi was asleep, wait a few seconds and tap `Reload` (or serve a meta-refresh retry page if on LAN/Tailscale).
4. **Uninstall / recovery:** Create empty `/Volumes/KOBOeReader/.adds/nm/uninstall` and reboot, or power off within 20 seconds of boot to trigger `NickelMenu`'s built-in failsafe. Read logs with `logread` over SSH.

## 4. Tailscale & TLS CA Certificates

1. **Install CA bundle on Kobo rootfs** (stock Kobo lacks `/etc/ssl/certs/ca-certificates.crt`, breaking TLS in static Go/Rust tools and `tailscaled`): copy a standard Mozilla `cacert.pem` to `/etc/ssl/certs/ca-certificates.crt` over SSH/SFTP and `sync`.
2. **Persist Tailscale across `tmpfs` reboots:** `/var/*` is wiped every reboot. Point `--statedir` and `--socket` / logs at `/etc/tailscale` or `/opt/tailscale`, launch from `/etc/init.d/rcS` (or KOReader `tailscale.koplugin`), use `nohup setsid ... >/opt/tailscale/daemon.log 2>&1 </dev/null &`, and run `sync` before rebooting. Note OTA firmware updates overwrite `rcS` and `/usr/local`, so keep an idempotent re-install script on host.
3. **MTK Wi-Fi & bootcount traps:** Ensure Nickel enables Wi-Fi at least once after boot so `wmt_loader`/`wmt_launcher` initialize the radio (`koreader#16222`). On `5.x`/`6.x` custom boots, run `bootcount-ctl reset` if Nickel is skipped (`mount-userdata` increments a 4-boot counter and displays an on-screen factory-reset prompt after 4 unreset boots — tapping the prompt wipes `/mnt/onboard` and userdata).
