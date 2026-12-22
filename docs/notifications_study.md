# Study: a broken notification path must never affect the live view or the alerts

Required before enabling phone notifications (plan, 2026-12-21). Question:
if ntfy, the Wi-Fi or the phone is broken, can sending a notification
block or slow the babycam stream, the overlay, the detectors or the alert
state machine?

## 1. Design argument (code review)

| Requirement | Where it holds |
|---|---|
| No sending in the 20 Hz main loop | The loop calls `AlertNotifications.update()` (`bbwatch/notifications.py`): edge detection and rate limits, no I/O. Its only output is `QueuedNotifier.send()`. |
| No sending in the overlay thread | The overlay never sends. It only reads a banner string under its own lock (`OverlayGenerator.set_banner`). |
| `send()` cannot block | `send()` takes a `Condition` lock, appends to a deque, notifies and returns. The delivery thread never holds that lock during network I/O (`QueuedNotifier.step()` pops under the lock, delivers outside it). |
| Bounded queue, oldest dropped, logged | `queue_size` (default 20), drop-oldest. The warning is rate-limited to one line per minute so a flood can't turn into a flood of log writes on the caller's thread. Messages older than `max_age_s` (300 s) are dropped too. |
| Every network call has a timeout | `urlopen(..., timeout=timeout_s)` (5 s) for deliveries and health probes. Name resolution is not covered by that timeout. On the Pi the URL uses the IP address (`RPI_HOST`), so no DNS lookup happens at all. |
| The delivery thread can't die silently | `step()` catches every exception from a transport. `_run()` logs any loop error and continues. Main polls `is_healthy()` (which includes thread liveness) every 10 s. |
| Failures are visible | After 2 consecutive failed deliveries/probes, the overlay banner "PHONE ALERTS NOT DELIVERED", an ERROR log every 10 s, and a recovery log. An idle probe (`GET /v1/health`, every 5 min, on the retry backoff while failing) detects a dead server before an alert needs it. |
| Shutdown is bounded | `stop()` joins for at most 2 s; an in-flight HTTP call is abandoned (daemon thread). |
| Other senders | The stream-health and watchdog threads also only call `send()` on the same queue. |

The alert state machine, detectors, recording and overlay don't depend on
the notifier's result: nothing waits for a delivery.

## 2. Measurements

### 2a. Unit tests with real sockets (`tests/unit/test_notifier.py::TestBrokenServerNeverBlocks`)

200 `send()` calls (a flood) while the server is broken, with a real
delivery thread:

| Failure | Worst `send()` | Queue | Unhealthy reported | `stop()` |
|---|---|---|---|---|
| ntfy stopped (connection refused) | < 20 ms asserted | ≤ 50, ≥ 150 dropped | yes | < 1.5 s |
| ntfy hanging (accepts, never answers) | < 20 ms asserted | same | yes | < 1.5 s |
| DNS failure (`.invalid` host) | < 20 ms asserted | same | yes | < 1.5 s |

These run in CI on every change.

### 2b. 20 Hz loop benchmark (Raspberry Pi 5, 2026-12-22)

A 20 Hz loop calls `AlertNotifications.update()` exactly as `main.py`
does. Alerts toggle every 0.25 s with rate limits off: about 4 messages a
second, far beyond real use (sound is limited to 1 per 2 min). 60 s per
scenario, run in parallel; the "unreachable" address drops packets like a
dead router.

| Scenario | `update()` p50 / p99 / max | Loop period mean / max | CPU (whole process) | Health |
|---|---|---|---|---|
| baseline (notifications off) | 1 / 4 / 22 µs | 50.1 / 54.2 ms | 0.07% | — |
| ntfy stopped | 15 / 165 / 394 µs | 50.1 / 52.9 ms | 0.18% | unhealthy |
| ntfy hanging | 15 / 162 / 297 µs | 50.1 / 54.4 ms | 0.17% | unhealthy |
| DNS failure | 13 / 514 / 1796 µs * | 50.2 / 53.2 ms | 0.22% | unhealthy |
| unreachable (router down) | 15 / 439 / 731 µs * | 50.2 / 55.0 ms | 0.21% | unhealthy |

\* measured before the queue-full log was rate-limited. Stopped and
hanging were measured both ways: the worst case went from about 0.7 ms
to 0.4 ms once rate-limited.

The loop period with any failure stays within the baseline's jitter; the
worst `update()` call uses under 1% of the 50 ms budget. Every failure was
reported as unhealthy, and `stop()` returned immediately in every case.

### 2c. Cases that need no measurement

- **Phone off / out of Wi-Fi:** ntfy accepts the message whatever the
  phones do; the phone gets it from the 24 h cache when it reconnects.
  bbwatch sees a success.
- **Slow disk:** bbwatch writes nothing for notifications. A slow ntfy
  cache write looks to bbwatch like a hanging server (2b).
- **Flood:** covered above; in real use the per-kind rate limits allow
  a few messages an hour.

## 3. On the Pi with the real live view (to do at deploy)

Not done yet: it needs a bbwatch restart with notifications enabled, which
was not done during the night. Procedure, about 10 min per scenario,
babycam watched throughout:

1. Baseline: notifications enabled, ntfy running. Record the babycam frame
   rate (`ffmpeg -rtsp_transport tcp -i rtsp://<PI_IP>:8554/babycam -t 60
   -f null -`), `status.json` heartbeat gaps (sampled every 0.2 s), go2rtc
   and bbwatch CPU.
2. ntfy stopped (`docker compose ... stop ntfy`): same measures; the banner
   must appear within about 10 s of the next delivery or probe failure.
3. ntfy hanging: stop ntfy and run a listener on port 8090 that accepts and
   never answers. Same measures.
4. Start ntfy again: the banner clears; deliveries resume.

Pass: frame rate and heartbeat gaps the same as the baseline, banner shown
and cleared as expected.
