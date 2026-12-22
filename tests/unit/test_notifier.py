"""Unit tests for bbwatch.notifier: transports and the non-blocking queue.

The key property: a broken notification path (server stopped, hanging,
unreachable, DNS failure, flood) never makes `send()` block, and failures
are visible through `is_healthy()`.
"""

import http.server
import logging
import socket
import threading
import time
from collections.abc import Iterator

import pytest

from bbwatch.notifier import (
    FixedPriority,
    MockTransport,
    NotificationError,
    NtfyTransport,
    QueuedNotifier,
    WebhookTransport,
    make_transport,
)


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make_queue(transport: MockTransport | NtfyTransport, clock: FakeClock, **kw: float) -> QueuedNotifier:
    args = {"queue_size": 5, "max_age_s": 300.0, "retry_max_s": 60.0, "failures_before_unhealthy": 2, "probe_interval_s": 300.0}
    args.update(kw)
    return QueuedNotifier(transport, clock=clock, **args)  # type: ignore[arg-type]


# --- QueuedNotifier logic (step() called directly, no thread) -------------


class TestQueue:
    def test_startup_probe_then_delivery_in_order(self) -> None:
        t, clock = MockTransport(), FakeClock()
        q = make_queue(t, clock)
        assert q.step() is True and t.probes == 1  # probe right after start
        q.send("a", "high")
        q.send("b")
        assert q.step() and q.step()
        assert t.delivered == [("a", "high"), ("b", "default")]
        assert q.step() is False  # nothing due
        assert q.sent == 2 and q.is_healthy()

    def test_full_queue_drops_oldest_and_logs(self, caplog: pytest.LogCaptureFixture) -> None:
        t, clock = MockTransport(), FakeClock()
        q = make_queue(t, clock, queue_size=3)
        for i in range(5):
            q.send(f"m{i}")
        assert q.pending == 3 and q.dropped == 2
        assert sum("queue full" in r.getMessage() for r in caplog.records) == 1  # rate-limited log
        clock.t += 61.0
        q.send("m5")
        assert sum("queue full" in r.getMessage() for r in caplog.records) == 2
        assert "dropped 2 oldest" in caplog.records[-1].getMessage()
        q.step()  # probe
        while q.step():
            pass
        assert [m for m, _ in t.delivered] == ["m3", "m4", "m5"]

    def test_failure_keeps_message_retries_with_backoff_then_delivers(self) -> None:
        t, clock = MockTransport(), FakeClock()
        q = make_queue(t, clock, probe_interval_s=1e6)
        t.fail = ConnectionRefusedError("refused")
        q._last_activity = clock.t  # skip startup probe
        q.send("cry")
        assert q.step() is True  # attempt 1 fails
        assert q.pending == 1 and q.is_healthy()  # one failure: not yet unhealthy
        assert q.step() is False  # backoff 2 s not elapsed
        clock.t += 2.0
        assert q.step() is True  # attempt 2 fails
        assert not q.is_healthy() and "refused" in (q.last_error or "")
        clock.t += 3.9
        assert q.step() is False  # backoff 4 s
        t.fail = None
        clock.t += 0.2
        assert q.step() is True
        assert t.delivered == [("cry", "default")] and q.is_healthy() and q.pending == 0

    def test_backoff_is_capped(self) -> None:
        t, clock = MockTransport(), FakeClock()
        q = make_queue(t, clock, retry_max_s=10.0)
        t.fail = OSError("down")
        q.send("x")
        for _ in range(8):
            clock.t += 10.0
            q.step()
        assert q._retry_at - clock.t <= 10.0

    def test_messages_older_than_max_age_are_dropped(self, caplog: pytest.LogCaptureFixture) -> None:
        t, clock = MockTransport(), FakeClock()
        q = make_queue(t, clock, max_age_s=60.0)
        t.fail = OSError("down")
        q.send("old cry")
        q.step()
        clock.t += 61.0
        t.fail = None
        q.send("new")
        while q.step():
            pass
        assert [m for m, _ in t.delivered] == ["new"]
        assert q.dropped == 1 and any("not delivered within" in r.getMessage() for r in caplog.records)

    def test_idle_probe_failures_make_it_unhealthy_and_recover(self) -> None:
        t, clock = MockTransport(), FakeClock()
        q = make_queue(t, clock, probe_interval_s=300.0)
        q.step()  # startup probe ok
        assert q.step() is False
        t.fail = OSError("server gone")
        clock.t += 300.0
        q.step()
        assert q.is_healthy()  # 1 failure
        clock.t += 2.0  # re-probed on the backoff, not after 5 min
        q.step()
        assert not q.is_healthy()
        t.fail = None
        clock.t += 4.0
        q.step()
        assert q.is_healthy()

    def test_transport_bug_does_not_escape(self) -> None:
        class Buggy(MockTransport):
            def deliver(self, message: str, priority: str) -> None:  # type: ignore[override]
                raise KeyError("bug")

        clock = FakeClock()
        q = make_queue(Buggy(), clock)
        q._last_activity = clock.t
        q.send("x")
        assert q.step() is True
        assert "KeyError" in (q.last_error or "")

    def test_fixed_priority_adapter(self) -> None:
        t, clock = MockTransport(), FakeClock()
        q = make_queue(t, clock)
        q._last_activity = clock.t
        FixedPriority(q, "urgent").send("frozen")
        q.step()
        assert t.delivered == [("frozen", "urgent")]


# --- send() never blocks, with a real thread and real sockets -------------


@pytest.fixture
def hanging_server() -> Iterator[str]:
    """Accepts TCP connections and never answers (ntfy hung, slow disk...)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    conns: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        srv.settimeout(0.1)
        while not stop.is_set():
            try:
                conns.append(srv.accept()[0])
            except OSError:
                pass

    th = threading.Thread(target=accept, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}/topic"
    stop.set()
    th.join(1)
    for c in conns:
        c.close()
    srv.close()


def closed_port_url() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens: connection refused (ntfy stopped)
    return f"http://127.0.0.1:{port}/topic"


def assert_send_never_blocks(url: str, timeout_s: float = 0.3) -> QueuedNotifier:
    q = QueuedNotifier(NtfyTransport(url, timeout_s=timeout_s), queue_size=50, failures_before_unhealthy=2)
    q.start()
    try:
        worst = 0.0
        for i in range(200):  # a flood of alerts while the server is broken
            t0 = time.perf_counter()
            q.send(f"alert {i}", "high")
            worst = max(worst, time.perf_counter() - t0)
            time.sleep(0.002)
        assert worst < 0.02, f"send() took {worst * 1000:.1f} ms"
        assert q.pending <= 50 and q.dropped >= 150
        deadline = time.monotonic() + 10
        while q.is_healthy() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not q.is_healthy(), "repeated failures must show as unhealthy"
    finally:
        t0 = time.perf_counter()
        q.stop(timeout_s=1.0)
        assert time.perf_counter() - t0 < 1.5, "stop() must be bounded"
    return q


@pytest.mark.slow
class TestBrokenServerNeverBlocks:
    def test_server_stopped(self) -> None:
        assert_send_never_blocks(closed_port_url())

    def test_server_hanging(self, hanging_server: str) -> None:
        assert_send_never_blocks(hanging_server)

    def test_dns_failure(self) -> None:
        assert_send_never_blocks("http://bbwatch-ntfy.invalid/topic")


# --- transports against a real local HTTP server --------------------------


class _Recorder(http.server.BaseHTTPRequestHandler):
    requests: list[tuple[str, str, dict[str, str], bytes]] = []
    healthy = True

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Recorder.requests.append(("POST", self.path, dict(self.headers), body))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"healthy":%s}' % (b"true" if _Recorder.healthy else b"false"))

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def http_server() -> Iterator[str]:
    _Recorder.requests = []
    _Recorder.healthy = True
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Recorder)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


class TestTransports:
    def test_ntfy_posts_text_with_title_and_priority(self, http_server: str) -> None:
        NtfyTransport(f"{http_server}/secret-topic", title="bbwatch").deliver("04:54 Sound alert", "high")
        method, path, headers, body = _Recorder.requests[0]
        assert (method, path, body) == ("POST", "/secret-topic", b"04:54 Sound alert")
        assert headers["Title"] == "bbwatch" and headers["Priority"] == "high"

    def test_ntfy_probe(self, http_server: str) -> None:
        t = NtfyTransport(f"{http_server}/topic")
        t.probe()
        _Recorder.healthy = False
        with pytest.raises(NotificationError, match="unhealthy"):
            t.probe()

    def test_ntfy_refused_raises(self) -> None:
        with pytest.raises(NotificationError):
            NtfyTransport(closed_port_url(), timeout_s=0.5).deliver("x", "default")

    def test_logs_never_show_the_topic(self) -> None:
        t = NtfyTransport("http://192.168.1.75:8090/secret-topic")
        assert "secret-topic" not in t.describe()
        with pytest.raises(NotificationError) as e:
            NtfyTransport(closed_port_url().replace("/topic", "/secret-topic"), timeout_s=0.5).deliver("x", "low")
        assert "secret-topic" not in str(e.value)

    def test_webhook_posts_json(self, http_server: str) -> None:
        WebhookTransport(f"{http_server}/hook").deliver("hello", "urgent")
        assert _Recorder.requests[0][3] == b'{"message": "hello", "priority": "urgent"}'

    def test_make_transport_from_legacy_watchdog_settings(self) -> None:
        from bbwatch.config import NotifierType, WatchdogConfig

        assert make_transport(WatchdogConfig()) is None
        assert isinstance(make_transport(WatchdogConfig(notifier=NotifierType.NTFY, ntfy_url="http://h/t")), NtfyTransport)
        assert isinstance(
            make_transport(WatchdogConfig(notifier=NotifierType.WEBHOOK, webhook_url="http://h/w")), WebhookTransport
        )
        assert make_transport(WatchdogConfig(notifier=NotifierType.NTFY, ntfy_url="")) is None


def test_thread_delivers_end_to_end(http_server: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    q = QueuedNotifier(NtfyTransport(f"{http_server}/t", timeout_s=2))
    q.start()
    try:
        q.send("hello", "low")
        deadline = time.monotonic() + 5
        while q.sent < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert q.sent == 1 and q.is_healthy()
    finally:
        q.stop()
