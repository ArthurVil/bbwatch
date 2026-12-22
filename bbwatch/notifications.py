"""Which events become phone notifications, and how often.

`AlertNotifications.update()` is called from the 20 Hz main loop. It does no
I/O: it detects rising edges of the sound / motion alert inputs, applies a
per-kind rate limit, schedules the daily test message, and hands messages to
a `Notifier` (in production a `QueuedNotifier`, whose `send()` only queues).
"""

import datetime as dt
import logging
from collections.abc import Callable

from bbwatch.config import NotificationsConfig, NotifyPriority
from bbwatch.daily import next_daily_time
from bbwatch.notifier import Notifier

LOGGER = logging.getLogger(__name__)


class AlertNotifications:
    """Turns alert-state edges and the daily schedule into notifications."""

    def __init__(
        self,
        config: NotificationsConfig,
        notifier: Notifier,
        local_now: Callable[[], dt.datetime] = dt.datetime.now,
    ) -> None:
        self._config = config
        self._notifier = notifier
        self._local_now = local_now
        # Main-loop thread only.
        self._sound_was_hot = False
        self._motion_was_hot = False
        self._last_sent: dict[str, float] = {}
        self._next_test_at = next_daily_time(local_now(), config.daily_test_time)

    def update(self, sound_hot: bool, motion_hot: bool, now: float) -> None:
        """Feed the current alert inputs (monotonic `now`). Never blocks."""
        c = self._config
        if sound_hot and not self._sound_was_hot and c.sound_alert:
            self._send_limited("sound", c.sound_message, c.sound_priority, c.sound_min_interval_s, now)
        if motion_hot and not self._motion_was_hot and c.motion_alert:
            self._send_limited("motion", c.motion_message, c.motion_priority, c.motion_min_interval_s, now)
        self._sound_was_hot = sound_hot
        self._motion_was_hot = motion_hot

        if c.daily_test_enabled:
            local = self._local_now()
            if local >= self._next_test_at:
                self._notifier.send(self._stamp(c.daily_test_message, local), "low")
                self._next_test_at = next_daily_time(local, c.daily_test_time)

    def _send_limited(self, kind: str, message: str, priority: NotifyPriority, min_interval_s: float, now: float) -> None:
        last = self._last_sent.get(kind)
        if last is not None and now - last < min_interval_s:
            LOGGER.debug(f"{kind} notification rate-limited ({now - last:.0f}s < {min_interval_s:.0f}s)")
            return
        self._last_sent[kind] = now
        self._notifier.send(self._stamp(message, self._local_now()), priority)

    @staticmethod
    def _stamp(message: str, local: dt.datetime) -> str:
        return f"{local:%H:%M} {message}"
