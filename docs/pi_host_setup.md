# Pi host setup: everything outside the repo

bbwatch runs on one Raspberry Pi 5. Part of the system is configured on the
Pi itself, outside this repository: the network, go2rtc's installed config,
host services, secrets, and a few OS settings. This page lists all of it, how
to recreate it on a fresh Pi, how to deploy an update, and how to recover.

Fresh install steps (Docker, groups, cloning) are in
[deployment.md](deployment.md); this page is the reference for the running
appliance. `<PI_IP>` is the Pi's LAN address and `<user>` its login user.

## 1. What lives where

| Item | On the Pi | Source in the repo | Needs sudo |
|---|---|---|---|
| go2rtc binary (v1.9.14) | `/usr/local/bin/go2rtc` | — (GitHub release `go2rtc_linux_arm64`) | yes |
| go2rtc config | `/etc/go2rtc.yaml` | `deploy/go2rtc-host.yaml` (copy, see §4) | yes |
| go2rtc unit | `/etc/systemd/system/go2rtc.service` | `deploy/go2rtc.service` | yes |
| Camera clock template | read in place by go2rtc | `deploy/camera-clock.txt` | no |
| babycam audio wrapper | read in place by go2rtc | `deploy/babycam-audio.sh` | no |
| Night image profile | `/etc/systemd/system/bbwatch-camtune.service` | `deploy/bbwatch-camtune.{service,sh}` | yes |
| Google Drive upload (opt-in) | `/etc/systemd/system/bbwatch-upload.{service,timer}`, or `bbwatch-upload-watch.service` for home-watch mode | `deploy/bbwatch-upload*` | yes |
| Monitoring mode (baby/home) | `BBWATCH_MODE` in `docker/.env` | `docker/mode-*.env` | no |
| rclone remote `gdrive:` | `~/.config/rclone/rclone.conf` | — (secret, never in git) | no |
| bbwatch container | Docker, repo bind-mounted at `/app` | `docker/docker-compose.yml`, `docker/Dockerfile.rpi` | no (docker group) |
| Compose settings | `docker/.env` (untracked) | see §5 | no |
| Runtime data | `data/` in the repo checkout (git-ignored) | — | no |
| Wi-Fi profiles | NetworkManager | — (see §3) | yes |
| DHCP reservation | the home router | — (see §3) | — |

The go2rtc config refers to files *inside the repo checkout*
(`/home/<user>/bbwatch/deploy/camera-clock.txt`, `babycam-audio.sh`, the
overlay FIFO under `data/overlays/`). Moving or renaming the checkout breaks
the stream: update the paths in `deploy/go2rtc-host.yaml` first.

## 2. Operating system

- Raspberry Pi OS based on Debian 13 (trixie), 64-bit, Pi 5.
- Time zone `Europe/Paris`, NTP on (`timedatectl`). The camera clock, the
  daily restart (`stream_health.daily_restart_time`) and the overlay all use
  local time.
- Wi-Fi regulatory domain set on the kernel command line:
  `cfg80211.ieee80211_regdom=FR` in `/boot/firmware/cmdline.txt` (needed for
  5 GHz channels).
- `/boot/firmware/config.txt`: stock, plus `dtoverlay=disable-bt` (Bluetooth
  off; bbwatch doesn't use it).
- The journal is kept in RAM (`/var/log/journal` absent, `SystemMaxUse=200M`):
  **a reboot erases go2rtc and camtune logs.** Copy what you need first
  (`journalctl -u go2rtc --since today > file`).
- Fonts: `fonts-dejavu-core` (the camera clock uses
  `/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf`). If missing, babycam's
  ffmpeg fails to start: `sudo apt install fonts-dejavu-core`.
- The Pi's hostname is `raspberrypi` (mDNS `raspberrypi.local` via avahi).
  Other Pis on the LAN with the same name make `.local` ambiguous: use the IP.

## 3. Network (Wi-Fi)

The Pi has no Ethernet cable; it uses Wi-Fi through NetworkManager, with two
profiles for the home network:

| Profile | Band | Autoconnect priority | Role |
|---|---|---|---|
| main | 5 GHz (`802-11-wireless.band a`) | 10 | used normally |
| fallback | 2.4 GHz (`bg`) | 0 | only if 5 GHz is unavailable |

5 GHz is preferred: the 720p stream (about 1.5 Mbit/s per viewer) has more
headroom there and the 2.4 GHz band is crowded. Signal at the Pi's spot:
about 63% on channel 44, link rate about 400 Mbit/s
(`nmcli -f IN-USE,CHAN,RATE,SIGNAL dev wifi list --rescan no`).

Recreate on a fresh Pi (replace `<SSID>`; you'll be asked for the password,
which NetworkManager stores root-only, never in this repo):

```bash
sudo nmcli con add type wifi con-name home-5g ssid "<SSID>" wifi.band a \
     connection.autoconnect-priority 10 wifi-sec.key-mgmt wpa-psk --ask
sudo nmcli con add type wifi con-name home-2g ssid "<SSID>" wifi.band bg \
     connection.autoconnect-priority 0 wifi-sec.key-mgmt wpa-psk --ask
nmcli -t -f NAME,DEVICE con show --active        # home-5g on wlan0
```

**The Pi's address must never change.** It gets it by DHCP, so reserve it in
the router (DHCP reservation for the Pi's Wi-Fi MAC address, shown by
`ip link show wlan0`). Everything else points at it: `RPI_HOST` in
`docker/.env`, the phone's bookmark, alert stream URLs.

Ports the Pi serves on the LAN (go2rtc): `1984` web UI + REST API, `8554`
RTSP, `8555` WebRTC (TCP/UDP). The API on `1984` has **no password** in the
shipped config: anyone on the home network can view the stream or restart
go2rtc. Keep the Pi on a trusted network; never forward these ports to the
internet.

Phone: open `http://<PI_IP>:1984/stream.html?src=babycam` (WebRTC, lowest
latency) on the same Wi-Fi.

## 4. go2rtc

Installed natively (not in Docker) because it needs the camera and the mic
directly. Install or upgrade:

```bash
sudo install -m 755 go2rtc_linux_arm64 /usr/local/bin/go2rtc    # v1.9.14 tested
sudo cp deploy/go2rtc.service /etc/systemd/system/
sudo cp deploy/go2rtc-host.yaml /etc/go2rtc.yaml
sudo systemctl daemon-reload && sudo systemctl enable --now go2rtc
```

`/etc/go2rtc.yaml` is a **copy**: a `git pull` does not change it. After any
change to `deploy/go2rtc-host.yaml`, copy it again and restart go2rtc (§6).
Check the installed copy matches the repo:

```bash
diff /etc/go2rtc.yaml ~/bbwatch/deploy/go2rtc-host.yaml && echo "up to date"
```

What the config does (details in its comments):

- `device_video`: USB camera, MJPEG 1280x720 decoded and re-encoded to
  H.264 at 10 fps. Feeds both `raw_video` (motion detection) and `babycam`.
- `babycam`: what parents watch. One ffmpeg stamps the **camera clock**
  (date/time drawn on each camera frame) and lays bbwatch's overlay (FIFO
  `data/overlays/overlay.pipe`) on top. `eof_action=pass`: if the camera input
  stalls, ffmpeg exits and go2rtc restarts it within seconds, instead of
  repeating the last image forever. Audio comes from `deploy/babycam-audio.sh`.
- `log: exec: debug`: every ffmpeg launch and error goes to the journal.

Logs: `journalctl -u go2rtc -f`. Normal: one `[exec] run rtsp args=...` line
per launch; `method SETUP failed: 461 Unsupported transport` is harmless
(ffmpeg tries UDP before TCP).

Restart without sudo (what bbwatch's daily restart does):

```bash
curl -X POST http://localhost:1984/api/restart
```

## 5. bbwatch container

`docker/.env` (untracked, next to the compose file):

| Key | Meaning |
|---|---|
| `RPI_HOST` | the Pi's LAN IP (§3); compose builds the RTSP and API URLs from it |
| `BBWATCH_DOCKERFILE=Dockerfile.rpi` | ARM64 image |
| `BBWATCH_AUDIO_SOURCE=disabled` | optional: turns cry detection off (leave unset) |

The repo is bind-mounted at `/app`, so code and `config.yaml` changes only
need a container restart, not a rebuild (rebuild the image only after
dependency changes in `pyproject.toml` / `poetry.lock`). Logs: `docker logs -f docker-bbwatch-1`.

## 6. Deploying an update

```bash
cd ~/bbwatch && git pull --ff-only
# then, in this order:
docker compose -f docker/docker-compose.yml restart bbwatch
sudo cp deploy/go2rtc-host.yaml /etc/go2rtc.yaml      # only if it changed
sudo systemctl restart go2rtc
```

Order matters: restart bbwatch **first**, then go2rtc. When bbwatch restarts,
its overlay FIFO closes and babycam carries on without the overlay until
go2rtc restarts. (`make restart` does both in this order.)

Check afterwards:

- One clock at the top-left of the live view, ticking (the camera clock).
- `docker logs docker-bbwatch-1 2>&1 | grep -i "stream health\|camera clock"`
  shows `Stream health started` and `camera clock seen ticking, freeze
  detection armed`.
- `cat data/status.json` shows `"system_status": "ok"`.

## 7. Built-in protections (no action needed)

- **Daily go2rtc restart** at 18:00 (`stream_health.daily_restart_time`):
  about 15 s without picture.
- **Frozen picture**: bbwatch reads the camera clock every 20 s; stopped 3
  times in a row means a red "LIVE PICTURE FROZEN" banner, an ERROR log, a
  notification (if configured) and a go2rtc restart (at most every 15 min).
- **Mic stalls**: `babycam-audio.sh` restarts the audio capture after 5 s of
  silence from the device, without touching the video.
- **No viewers / video bytes stalled**: `StreamWatchdog` logs and notifies.

## 8. Recovery

| Symptom | Do |
|---|---|
| Clock at the top-left not moving | picture frozen: `curl -X POST http://<PI_IP>:1984/api/restart` (bbwatch normally does it within a minute) |
| No clock at all on the live view | camera clock missing: is `/etc/go2rtc.yaml` up to date (§4)? font installed (§2)? |
| Live view without the overlay (no Motion/Audio lines, no graph) | bbwatch restarted after go2rtc: restart go2rtc |
| Live view loads forever | `systemctl status go2rtc`, `journalctl -u go2rtc -n 50`; check the camera is seen: `v4l2-ctl --list-devices` |
| Phone can't reach the Pi | the Pi's IP changed? check the router reservation (§3), `RPI_HOST` |
| After a reboot | everything starts by itself (go2rtc, camtune, upload timer, Docker); journal logs from before the reboot are gone |

## 9. Leftovers on the Pi

- `/etc/systemd/system/diagnose-drift.service`: disabled; its script was
  deleted from the repo. Remove it:
  `sudo rm /etc/systemd/system/diagnose-drift.service && sudo systemctl daemon-reload`.
- `~/bbwatch-night/`: temporary night-recording tools and private recordings
  for the sleep-detector labelling campaign. Outside the repo on purpose;
  never commit anything from it.
