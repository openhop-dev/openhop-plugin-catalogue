"""InfluxDB writer acceptance: loopback HTTP and owned temporary files only.

This profile exercises the exporter implementation, not arbitrary plugins.
Run it explicitly with scripts/run_influxdb_acceptance.py against a noneditable
wheel installation. Injected I/O faults do not simulate a physical power cut.
"""

import io
import json
import os
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from openhop_influxdb_plugin.config import parse_config
from openhop_influxdb_plugin.lineprotocol import Point
from openhop_influxdb_plugin.spool import Spool
from openhop_influxdb_plugin.state import PersistentState
from openhop_influxdb_plugin.writer import InfluxWriter


@pytest.fixture
def http():
    class State:
        def __init__(self):
            self.code = 503
            self.hold = False
            self.arrived = threading.Event()
            self.release = threading.Event()
            self.bodies = []

    state = State()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state.bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
            state.arrived.set()
            if state.hold:
                state.release.wait(5)
            self.send_response(state.code)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    state.release.set()
    server.shutdown()
    server.server_close()
    t.join(2)


def writer(tmp_path, http, *, enabled=True):
    cfg = parse_config(
        {
            "influx_url": http.url,
            "influx_org": "org",
            "batch_size": 1,
            "flush_interval_seconds": 0.5,
            "request_timeout_seconds": 3,
        }
    )
    return InfluxWriter(cfg, Spool(tmp_path / "spool", 1_000_000 if enabled else 0))


def pts(n):
    return [Point("probe", {"v": i}, {}, i + 1) for i in range(n)]


def test_http_and_real_filesystem_failure_retains_cursor_then_retries(tmp_path, http):
    w = writer(tmp_path, http)
    state = PersistentState(tmp_path / "state.json")
    state.durable = w.durable
    w.submit(pts(2))
    state.set("packets_last_timestamp", 200, after=w.ticket())
    # Real ENOTDIR, independent of effective user/root permissions.
    w.spool.directory.rmdir()
    w.spool.directory.write_text("not a directory")
    w._cycle()
    state.save()
    assert w.durable() == 0 and w.queued() == 1
    assert "packets_last_timestamp" not in json.loads(state.path.read_text())
    assert PersistentState(state.path).get("packets_last_timestamp") is None
    w.spool.directory.unlink()
    w.spool.directory.mkdir()
    w._cycle()
    assert w.durable() == w.ticket() == 2
    assert w.spool.stats()[0] == 2
    http.code = 204
    w._backoff_until = 0
    w._cycle()
    assert w.spool.stats()[0] == 0 and w.lines_written == 2
    state.save()
    assert PersistentState(state.path).get("packets_last_timestamp") == 200
    w.close()


def test_disabled_spool_outage_respects_retry_backoff(tmp_path, http):
    w = writer(tmp_path, http, enabled=False)
    w.submit(pts(20))
    cycles = []
    old = w._cycle

    def count():
        cycles.append(time.monotonic())
        return old()

    w._cycle = count
    w.start()
    try:
        assert http.arrived.wait(2)
        time.sleep(0.2)
        count_ = len(cycles)
        print(f"cycles_in_200ms={count_}; queued={w.queued()}; durable={w.durable()}")
        assert count_ < 100, "writer is spinning despite HTTP backoff and no spool"
    finally:
        w.close(timeout=0.2)


def test_blocked_http_close_can_survive_second_spool_failure(tmp_path, http):
    w = writer(tmp_path, http)
    http.hold = True
    w.submit(pts(2))
    old_put = w.spool.put
    calls = []

    def put(body, timeout=None):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:
            old_put(body)  # shutdown's durable copy succeeds
            http.release.set()  # the older in-flight HTTP now returns 503
            w._thread.join(2)
            assert not w._thread.is_alive()
        elif threading.current_thread().name == "influx-writer":
            raise OSError(28, "No space left on device")
        else:
            old_put(body)  # close can persist the remaining batch

    w.spool.put = put
    w.start()
    assert http.arrived.wait(2)
    # Must not raise or skip remaining queue on the held/inflight ownership race.
    try:
        w.close(timeout=0.3)
    finally:
        http.release.set()
        w._thread.join(2)
    assert w.queued() == 0
    assert w.spool.stats()[0] == 2
    assert w.durable() == w.ticket()


def test_overflow_floor_and_dry_run_preservation(tmp_path, http):
    w = writer(tmp_path, http)
    w.max_queue = 5
    w.submit(pts(7))
    http.code = 204
    w._cycle()
    assert w.durable() == 0 and w.lines_dropped_queue == 2
    w.close()
    spool = Spool(tmp_path / "dry-spool", 1_000_000)
    spool.put(b"persist v=1 1")
    state = PersistentState(tmp_path / "dry-state.json", readonly=True)
    dry = InfluxWriter(w.config, spool, dry_run=True, out=io.StringIO())
    state.durable = dry.durable
    dry.submit(pts(2))
    state.set("cursor", 2, after=dry.ticket())
    dry.close()
    state.save()
    assert not state.path.exists()
    assert Spool(spool.directory, 1_000_000).oldest()[1] == b"persist v=1 1"


def test_spool_fsync_precedes_cursor_file_fsync(tmp_path, http, monkeypatch):
    # Fault-free ordering evidence, not an actual power-cut simulation.
    from openhop_influxdb_plugin import fsutil

    calls = []
    fsync, replace = fsutil.os.fsync, fsutil.os.replace

    def sync(fd):
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        calls.append(("fsync", kind))
        return fsync(fd)

    def rename(src, dest):
        calls.append(("replace", str(dest)))
        return replace(src, dest)

    monkeypatch.setattr(fsutil.os, "fsync", sync)
    monkeypatch.setattr(fsutil.os, "replace", rename)
    w = writer(tmp_path, http)
    state = PersistentState(tmp_path / "state.json")
    state.durable = w.durable
    w.submit(pts(1))
    state.set("cursor", 1, after=w.ticket())
    w._cycle()
    state.save()
    print(f"fsync_order={calls!r}")
    assert [op for op, _ in calls] == [
        "fsync",
        "replace",
        "fsync",
        "fsync",
        "replace",
        "fsync",
    ]
    assert calls[0] == ("fsync", "file")
    assert calls[1][1].endswith(".lp.gz")
    assert calls[2] == ("fsync", "directory")
    assert calls[3] == ("fsync", "file")
    assert calls[4] == ("replace", str(state.path))
    assert calls[5] == ("fsync", "directory")
    assert PersistentState(state.path).get("cursor") == 1
    w.close()


def test_directory_fsync_eio_does_not_authorize_cursor(tmp_path, http, monkeypatch):
    import errno

    from openhop_influxdb_plugin import fsutil

    w = writer(tmp_path, http)
    state = PersistentState(tmp_path / "state.json")
    state.durable = w.durable
    original = fsutil.os.fsync

    def sync(fd):
        if os.path.samestat(os.fstat(fd), w.spool.directory.stat()):
            raise OSError(errno.EIO, "injected directory persistence failure")
        return original(fd)

    monkeypatch.setattr(fsutil.os, "fsync", sync)
    w.submit(pts(1))
    state.set("cursor", 1, after=w.ticket())
    w._cycle()
    state.save()
    print(
        f"after_spool_directory_EIO: durable={w.durable()} ticket={w.ticket()} disk={state.path.read_text()}"
    )
    assert w.durable() == 0, "failed durable-directory flush must not authorize cursor"
    assert PersistentState(state.path).get("cursor") is None


@pytest.mark.parametrize("kind", ["crc", "rrd"])
def test_history_cancellation_does_not_commit_unsubmitted_rows(
    tmp_path, http, monkeypatch, kind
):
    import types

    from openhop_influxdb_plugin.status import Status
    from openhop_influxdb_plugin.streams import history
    from openhop_influxdb_plugin.streams.base import StreamContext

    epoch = int(time.time()) - 100
    rows = [{"timestamp": epoch + i, "count": 1} for i in range(40)]

    def get(path, *args):
        if path == "/api/crc_error_history":
            return {"history": rows}
        if path == "/api/rrd_data":
            return {
                "timestamps": [r["timestamp"] for r in rows],
                "step": 60,
                "metrics": {"rx_count": [1] * len(rows)},
            }
        raise AssertionError(path)

    api = types.SimpleNamespace(get=get)
    w = writer(tmp_path, http)
    w.max_queue = 8
    state = PersistentState(tmp_path / "state.json")
    state.durable = w.durable
    state.set(history.cursor_key("crc_errors"), epoch - 1)
    state.save()
    ctx = StreamContext(w.config, api, w, Status(), state, tmp_path, threading.Event())
    monkeypatch.setattr(
        history,
        "INCREMENTAL",
        (("crc_errors", history.import_crc_errors),) if kind == "crc" else (),
    )
    failures = []

    def poll():
        try:
            history.HistoryStream(ctx).poll()
        except BaseException as exc:  # noqa: BLE001 -- surface worker failures to parent
            failures.append(exc)

    thread = threading.Thread(target=poll)
    thread.start()
    try:
        deadline = time.monotonic() + 2
        while w.queued() < w.max_queue // 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert (
            0 < w.queued() < len(rows)
        )  # import is partial; exact admission size is not its contract
    finally:
        ctx.stop.set()
        thread.join(2)
    assert not thread.is_alive() and not failures
    w.close(timeout=0.1)  # keep first chunks safely spooled; no cursor should jump
    state.save()
    restarted_state = PersistentState(state.path)
    assert restarted_state.get(history.cursor_key("crc_errors")) == epoch - 1
    assert not restarted_state.get(history.RRD_STATE_KEY)
    if kind == "crc":
        # Actual importer on reopened cursor submits all 40, not only the newest row.
        http.code = 204
        w2 = writer(tmp_path, http)
        ctx2 = StreamContext(
            w2.config, api, w2, Status(), restarted_state, tmp_path, threading.Event()
        )
        restarted_state.durable = w2.durable
        count, newest = history.import_crc_errors(
            ctx2, restarted_state.get(history.cursor_key("crc_errors"))
        )
        assert count == 40 and newest == epoch + 39
        w2.close()


def test_backlog_retry_does_not_spin_after_new_batch_fails(tmp_path, http, monkeypatch):
    """A replay slice followed by a fresh-write failure must still wait."""
    import openhop_influxdb_plugin.writer as writer_module

    w = writer(tmp_path, http)
    for i in range(3):
        w.spool.put(f"old v={i} {i + 1}".encode())
    w.submit(pts(1))
    http.code = 204
    real_deliver = w._deliver
    requests = []
    slice_seconds = writer_module.DRAIN_SLICE_SECONDS
    assert 0 < slice_seconds <= 2, (
        "review the timing adapter if the replay slice changes"
    )

    def delayed_first_success_then_outage(*args, **kwargs):
        requests.append(time.monotonic())
        if len(requests) == 1:
            time.sleep(slice_seconds + 0.1)  # explicit injected response latency
        else:
            http.code = 503
        return real_deliver(*args, **kwargs)

    monkeypatch.setattr(w, "_deliver", delayed_first_success_then_outage)
    cycles = []
    original_cycle = w._cycle

    def counted_cycle():
        cycles.append(time.monotonic())
        return original_cycle()

    monkeypatch.setattr(w, "_cycle", counted_cycle)
    w.start()
    try:
        deadline = time.monotonic() + slice_seconds + 2
        while w.write_errors == 0 and time.monotonic() < deadline:
            time.sleep(0.001)
        assert w.write_errors > 0
        time.sleep(0.2)
        observed = len(cycles)
        print(f"backlog_cycles={observed}; http_requests={len(requests)}")
        assert observed < 100, "pending replay backlog must respect HTTP retry backoff"
    finally:
        http.release.set()
        w.close(timeout=0.2)
        w._thread.join(2)
