"""Text notifications, and the queue that keeps them off every hot path.

Two layers:

- A **transport** (`NtfyTransport`, `WebhookTransport`) does one blocking
  HTTP call with a timeout and raises `NotificationError` on failure.
- `QueuedNotifier` is what the rest of bbwatch calls. `send()` only appends
  to a bounded in-memory queue (oldest dropped first, logged) and returns
  at once; one background thread delivers, retries with backoff, drops
  messages older than `max_age_s`, and probes the server while idle.
  `is_healthy()` turns false after repeated failures so the main loop can
  show it on the overlay.

So a dead, hanging or unreachable notification server can delay or lose
notifications, but can never block the 20 Hz main loop, the overlay, the
detectors or the live view. Text only: no images or sound ever leave the Pi
this way (see .claude/rules/reliability.md).
"""

import collections
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from bbwatch.config import NotifierType, NotifyPriority, WatchdogConfig

LOGGER = logging.getLogger(__name__)


class NotificationError(Exception):
    """A notification could not be delivered."""


class Notifier(Protocol):
    """What components call to send a text notification. Never blocks, never raises."""

    def send(self, message: str, priority: NotifyPriority = "default") -> None:
        """Send (or queue) message."""
        ...


class Transport(Protocol):
    """One blocking delivery attempt. Used only by QueuedNotifier's thread."""

    def deliver(self, message: str, priority: NotifyPriority) -> None:
        """Deliver message, raising NotificationError on any failure."""
        ...

    def probe(self) -> None:
        """Check the server is reachable, raising NotificationError if not."""
        ...

    def describe(self) -> str:
        """Short description for logs (no secrets)."""
        ...


def _redact(url: str) -> str:
    """URL without credentials or path (the topic acts as a password on ntfy)."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or "?"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}/…"


class NtfyTransport:
    """POSTs to an ntfy topic URL (self-hosted on the Pi)."""

    def __init__(self, url: str, timeout_s: float = 5.0, title: str = "bbwatch") -> None:
        self.url = url
        self.timeout_s = timeout_s
        self.title = title
        parts = urllib.parse.urlsplit(url)
        self._health_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/v1/health", "", ""))

    def deliver(self, message: str, priority: NotifyPriority) -> None:
        req = urllib.request.Request(
            self.url,
            data=message.encode(),
            headers={"Title": self.title, "Priority": priority},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                resp.read(4096)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise NotificationError(f"ntfy {_redact(self.url)}: {e}") from e

    def probe(self) -> None:
        try:
            with urllib.request.urlopen(self._health_url, timeout=self.timeout_s) as resp:
                body = resp.read(4096)
            if not json.loads(body).get("healthy", False):
                raise NotificationError(f"ntfy {_redact(self.url)} reports unhealthy")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise NotificationError(f"ntfy {_redact(self.url)} health check: {e}") from e

    def describe(self) -> str:
        return f"ntfy {_redact(self.url)}"


class WebhookTransport:
    """POSTs {"message", "priority"} as JSON to a webhook URL."""

    def __init__(self, url: str, timeout_s: float = 5.0) -> None:
        self.url = url
        self.timeout_s = timeout_s

    def deliver(self, message: str, priority: NotifyPriority) -> None:
        payload = json.dumps({"message": message, "priority": priority}).encode()
        req = urllib.request.Request(
            self.url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                resp.read(4096)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise NotificationError(f"webhook {_redact(self.url)}: {e}") from e

    def probe(self) -> None:
        """No generic health endpoint for webhooks: health comes from deliveries only."""

    def describe(self) -> str:
        return f"webhook {_redact(self.url)}"


class NullNotifier:
    """No-op notifier when notifications are disabled."""

    def send(self, message: str, priority: NotifyPriority = "default") -> None:
        pass

    def is_healthy(self) -> bool:
        return True


class FixedPriority:
    """Sends every message with one priority (e.g. stream problems)."""

    def __init__(self, inner: Notifier, priority: NotifyPriority) -> None:
        self._inner = inner
        self._priority = priority

    def send(self, message: str, priority: NotifyPriority = "default") -> None:
        self._inner.send(message, self._priority)


class MockTransport:
    """Records deliveries; can be told to fail. For tests and --fake-hardware."""

    def __init__(self) -> None:
        self.delivered: list[tuple[str, NotifyPriority]] = []
        self.probes = 0
        self.fail: Exception | None = None

    def deliver(self, message: str, priority: NotifyPriority) -> None:
        if self.fail is not None:
            raise NotificationError(str(self.fail))
        self.delivered.append((message, priority))

    def probe(self) -> None:
        self.probes += 1
        if self.fail is not None:
            raise NotificationError(str(self.fail))

    def describe(self) -> str:
        return "mock"


@dataclass
class _Pending:
    message: str
    priority: NotifyPriority
    queued_at: float
    attempts: int = 0


class QueuedNotifier:
    """Non-blocking notifier: bounded queue + one delivery thread.

    Shared state (deque, counters, retry time) is guarded by `_cond`; the
    delivery thread never holds it during network I/O, so `send()` waits
    at most for a deque append.
    """

    def __init__(
        self,
        transport: Transport,
        queue_size: int = 20,
        max_age_s: float = 300.0,
        retry_max_s: float = 60.0,
        failures_before_unhealthy: int = 2,
        probe_interval_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._queue: collections.deque[_Pending] = collections.deque()
        self._queue_size = queue_size
        self._max_age_s = max_age_s
        self._retry_max_s = retry_max_s
        self._failures_before_unhealthy = failures_before_unhealthy
        self._probe_interval_s = probe_interval_s
        self._clock = clock
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Guarded by _cond.
        self._retry_at = 0.0
        self._last_activity = clock() - probe_interval_s  # probe right after start
        self._consecutive_failures = 0
        self._last_error: str | None = None
        self.sent = 0
        self.dropped = 0
        self._drops_unlogged = 0
        self._drop_logged_at = float("-inf")

    # --- caller side (any thread) -------------------------------------

    def send(self, message: str, priority: NotifyPriority = "default") -> None:
        """Queue message and return immediately (drops the oldest when full)."""
        with self._cond:
            now = self._clock()
            log_drop = None
            if len(self._queue) >= self._queue_size:
                old = self._queue.popleft()
                self.dropped += 1
                self._drops_unlogged += 1
                # At most one log line a minute: a flood must not turn into
                # a flood of log writes on the caller's (main loop) thread.
                if now - self._drop_logged_at >= 60.0:
                    log_drop = (self._drops_unlogged, old.message)
                    self._drops_unlogged = 0
                    self._drop_logged_at = now
            self._queue.append(_Pending(message, priority, now))
            self._cond.notify()
        if log_drop is not None:
            LOGGER.warning(
                f"Notification queue full ({self._queue_size}): dropped {log_drop[0]} oldest, last {log_drop[1]!r}"
            )

    def is_healthy(self) -> bool:
        """False when the thread died or deliveries/probes keep failing."""
        alive = self._thread is None or self._thread.is_alive()
        with self._cond:
            return alive and self._consecutive_failures < self._failures_before_unhealthy

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def last_error(self) -> str | None:
        with self._cond:
            return self._last_error

    @property
    def pending(self) -> int:
        with self._cond:
            return len(self._queue)

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="Notifier", daemon=True)
        self._thread.start()
        LOGGER.info(f"Notifications via {self._transport.describe()} (queue {self._queue_size})")

    def stop(self, timeout_s: float = 2.0) -> None:
        """Stop the thread. Bounded: an in-flight HTTP call is abandoned (daemon thread)."""
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            if self._thread.is_alive():
                LOGGER.warning("Notifier thread still in a network call at shutdown; abandoned")
        if self.pending:
            LOGGER.warning(f"{self.pending} notification(s) not sent at shutdown")

    # --- delivery thread ----------------------------------------------

    def step(self) -> bool:
        """One delivery or probe attempt if one is due. Returns True if it did something.

        Called in a loop by the thread; tests call it directly.
        """
        now = self._clock()
        with self._cond:
            self._drop_stale(now)
            item = None
            if self._queue and now >= self._retry_at:
                item = self._queue.popleft()
            if item is None and not self._probe_due(now):
                return False
            self._last_activity = now
        try:
            if item is not None:
                self._transport.deliver(item.message, item.priority)
            else:
                self._transport.probe()
        except NotificationError as e:
            self._on_failure(item, str(e))
            return True
        except Exception as e:  # a transport bug must not kill the thread
            self._on_failure(item, f"unexpected {type(e).__name__}: {e}")
            return True
        with self._cond:
            if self._consecutive_failures:
                LOGGER.info(f"Notifications delivered again after {self._consecutive_failures} failure(s)")
            self._consecutive_failures = 0
            self._last_error = None
            self._retry_at = 0.0
            if item is not None:
                self.sent += 1
        if item is not None:
            LOGGER.info(f"Notification sent: {item.message!r}")
        return True

    def _probe_due(self, now: float) -> bool:
        """Caller holds _cond. While failing, re-probe on the retry backoff."""
        if self._consecutive_failures:
            return now >= self._retry_at
        return now - self._last_activity >= self._probe_interval_s

    def _next_due(self, now: float) -> float:
        """Caller holds _cond. Seconds until step() has something to do."""
        if self._queue or self._consecutive_failures:
            return max(0.0, self._retry_at - now)
        return self._probe_interval_s - (now - self._last_activity)

    def _drop_stale(self, now: float) -> None:
        """Caller holds _cond."""
        while self._queue and now - self._queue[0].queued_at > self._max_age_s:
            old = self._queue.popleft()
            self.dropped += 1
            LOGGER.warning(f"Notification dropped, not delivered within {self._max_age_s:.0f} s: {old.message!r}")

    def _on_failure(self, item: _Pending | None, error: str) -> None:
        with self._cond:
            self._consecutive_failures += 1
            self._last_error = error
            failures = self._consecutive_failures
            if item is not None:
                item.attempts += 1
                self._queue.appendleft(item)  # keep order; retried first
                while len(self._queue) > self._queue_size:
                    self._queue.popleft()
                    self.dropped += 1
            backoff = min(self._retry_max_s, 2.0 ** min(failures, 16))
            self._retry_at = self._clock() + backoff
        what = "delivery" if item is not None else "health check"
        LOGGER.error(f"Notification {what} failed ({failures} in a row, retry in {backoff:.0f} s): {error}")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self.step():
                    continue
            except Exception as e:  # never die silently (reliability rules)
                LOGGER.exception(f"Notifier loop error: {e}")
            with self._cond:
                if self._stop.is_set():
                    break
                wait = self._next_due(self._clock())
                self._cond.wait(timeout=max(0.05, min(wait, 1.0)))


def make_transport(config: WatchdogConfig, timeout_s: float = 5.0) -> Transport | None:
    """Transport from the legacy watchdog notifier settings, or None."""
    if config.notifier == NotifierType.NTFY and config.ntfy_url:
        return NtfyTransport(config.ntfy_url, timeout_s=timeout_s)
    if config.notifier == NotifierType.WEBHOOK and config.webhook_url:
        return WebhookTransport(config.webhook_url, timeout_s=timeout_s)
    return None


def make_notifier(config: WatchdogConfig) -> Notifier:
    """Started QueuedNotifier from the watchdog settings, or a no-op."""
    transport = make_transport(config)
    if transport is None:
        return NullNotifier()
    queued = QueuedNotifier(transport)
    queued.start()
    return queued
