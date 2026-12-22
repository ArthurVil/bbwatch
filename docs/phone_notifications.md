# Phone notifications (local, no internet)

bbwatch can send short **text** messages to the parents' Android phones
through an [ntfy](https://ntfy.sh) server running on the Pi. Everything
stays on the home network: no internet, no cloud account, no Google push
service. Images and sound never leave the Pi this way.

| Message | Priority | Limit | Switch (`notifications.` in config.yaml) |
|---|---|---|---|
| `04:54 Sound alert: possible crying` | high | 1 per 2 min | `sound_alert` |
| `05:10 Sustained movement in the bed` | default | 1 per 10 min | `motion_alert` |
| Live picture frozen / moving again, video stalled / flowing again | high | once per event | `stream_problems` |
| `19:30 Daily test: phone notifications are working` | low | daily at `daily_test_time` | `daily_test_enabled` |
| Last viewer left the live view | default | per event | `viewer_disconnect_alert` (off) |

If messages stop getting through (ntfy down, Wi-Fi problem), the live view
shows **PHONE ALERTS NOT DELIVERED - check ntfy** at the bottom left, and
bbwatch logs `Phone notifications UNHEALTHY` every 10 s. A frozen picture
banner takes precedence. The daily test message is the parents' own check:
no test message at 19:30 means notifications are not working tonight.

A broken notification path cannot slow the live view or the alerts. See
[notifications_study.md](notifications_study.md).

## 1. Start the ntfy server on the Pi (once)

In `docker/.env` (untracked), choose a long random topic name. On ntfy, the
topic acts as the password for reading the messages:

```bash
echo "NTFY_TOPIC=$(head -c 12 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')" >> docker/.env
grep NTFY_TOPIC docker/.env      # note it for the phones
```

Start the server. It comes back by itself after a reboot:

```bash
docker compose -f docker/docker-compose.yml --profile ntfy up -d ntfy
curl -s http://<PI_IP>:8090/v1/health          # {"healthy":true}
```

It listens on the Pi's LAN address only, port 8090 (`NTFY_PORT` in
`docker/.env` changes it). Never forward this port to the internet.
Messages are kept 24 h for phones that were off or away.

## 2. Turn notifications on in bbwatch

Set `notifications.enabled: true` in `config.yaml` and restart bbwatch
(`docker compose -f docker/docker-compose.yml restart bbwatch`). The log
shows `Notifications via ntfy http://<PI_IP>:8090/…`. Send yourself a test:

```bash
curl -d "test from the Pi" http://<PI_IP>:8090/<topic>
```

## 3. Set up each Android phone

1. Install **ntfy** from F-Droid or Google Play.
2. **+** (subscribe) → topic: `<topic>` → enable *Use another server* →
   `http://<PI_IP>:8090` → Subscribe.
3. A permanent "subscription service" notification appears: that is the
   app keeping its connection to the Pi open (*instant delivery*, the only
   mode for a self-hosted server). Leave it on; hiding it can let Android
   stop the app.
4. **Battery:** Android settings → Apps → ntfy → Battery → *Unrestricted*
   (otherwise the phone may cut the connection while it sleeps).
5. **Cry alerts through Do Not Disturb:** in ntfy, Settings → *Channel
   settings* (one channel per priority) → the **high** channel → allow it
   to override Do Not Disturb, sound on. Do the same for **urgent** if you
   raise a priority to `urgent` in config.yaml. Leave **low** (daily test)
   silent if you prefer.
6. Wi-Fi: the phone must be on the home Wi-Fi. Phones sometimes drop a
   Wi-Fi network that has no internet: in the Wi-Fi network's settings,
   keep the connection even without internet.

Check: wait for the 19:30 test message, or ask someone to run the `curl`
test above.

## Tuning

Priorities (`min`, `low`, `default`, `high`, `urgent`), rate limits and
texts are in `NotificationsConfig` (`bbwatch/config.py`), all settable in
`config.yaml` under `notifications:`. Delivery settings: `timeout_s` (5),
`queue_size` (20, oldest dropped when full), `max_age_s` (300: a message
not delivered within 5 min is dropped rather than arriving late and
misleading), `failures_before_banner` (2), `probe_interval_s` (300: the
server is checked while idle so a dead server shows before an alert needs
it).

## Without ntfy

The older `watchdog.notifier: ntfy|webhook` settings still work (same
queue, all messages at default priority) when `notifications.enabled` is
false.
