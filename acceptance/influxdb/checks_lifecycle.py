"""Lifecycle acceptance using loopback HTTP and temporary state/spool files.

Tests gate individual write boundaries; they do not establish physical power-cut
safety, real-Repeater integration, or RF behavior.
"""

import errno
import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from openhop_influxdb_plugin import spool as spool_module
from openhop_influxdb_plugin import state as state_module
from openhop_influxdb_plugin import writer as writer_module
from openhop_influxdb_plugin.config import parse_config
from openhop_influxdb_plugin.lineprotocol import Point
from openhop_influxdb_plugin.spool import Spool
from openhop_influxdb_plugin.state import PersistentState
from openhop_influxdb_plugin.writer import InfluxWriter


@pytest.fixture
def http():
    class Data:
        def __init__(self):
            self.code = 503
            self.delivered = set()
            self.posts = 0

    data = Data()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = gzip.decompress(self.rfile.read(int(self.headers["Content-Length"])))
            data.posts += 1
            if data.code == 204:
                data.delivered.update(
                    int(line.rsplit(b" ", 1)[1]) for line in body.splitlines()
                )
            self.send_response(data.code)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    data.url = f"http://127.0.0.1:{server.server_port}"
    yield data
    server.shutdown()
    server.server_close()
    thread.join(2)


def writer(path, http, batch=1):
    cfg = parse_config(
        {
            "influx_url": http.url,
            "influx_org": "o",
            "batch_size": batch,
            "flush_interval_seconds": 0.5,
            "request_timeout_seconds": 2,
        }
    )
    return InfluxWriter(cfg, Spool(path / "spool", 1_000_000))


def points(start, end):
    return [Point("probe", {"v": n}, {}, n) for n in range(start, end + 1)]


def test_hung_spool_takeover_late_completion_remains_safe(tmp_path, http, monkeypatch):
    w = writer(tmp_path, http)
    state = PersistentState(tmp_path / "state.json")
    state.durable = w.durable
    state.set("cursor", 0)
    assert state.save()
    entered, release = threading.Event(), threading.Event()
    real = spool_module.atomic_write

    def blocked(path, data, *args):
        real(path, data, *args)  # first copy really on disk, but put has not returned
        if threading.current_thread() is w._thread and not entered.is_set():
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(spool_module, "atomic_write", blocked)
    w.submit(points(1, 3))
    state.set("cursor", 3, after=w.ticket())
    w.start()
    try:
        assert entered.wait(2)
        start = time.monotonic()
        w.close(timeout=0.2)
        elapsed = time.monotonic() - start
        assert elapsed < 0.8 and w.durable() == 0
        assert state.save() and PersistentState(state.path).get("cursor") == 0
        # Releasing the former worker may create a real spool file, but must not
        # resolve CLOSE's unsafe takeover result or advance the cursor.
        release.set()
        w._thread.join(2)
        assert not w._thread.is_alive() and w.durable() == 0
        assert not w._held
        assert state.save() and PersistentState(state.path).get("cursor") == 0
        print(
            f"hung_spool: close_elapsed={elapsed:.3f}; durable={w.durable()}; queued={w.queued()}"
        )
    finally:
        release.set()
        w._thread.join(2)
    # New writer replays the actual file, then fetches the complete cursor gap.
    monkeypatch.setattr(spool_module, "atomic_write", real)
    http.code = 204
    reopened = PersistentState(state.path)
    w2 = writer(tmp_path, http)
    w2._cycle()
    w2.submit(points(reopened.get("cursor") + 1, 3))
    w2._cycle()
    assert http.delivered == {1, 2, 3} and w2.durable() == w2.ticket() == 3
    assert w2.spool.stats()[0] == 0
    w2.close()


def test_concurrent_state_save_cannot_be_overtaken(tmp_path, monkeypatch):
    state = PersistentState(tmp_path / "state.json")
    real = state_module.atomic_write
    first_entered, release, second_done = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    errors = []

    def atomic(path, data, *args):
        if threading.current_thread().name == "older-save":
            first_entered.set()
            assert release.wait(3)
        return real(path, data, *args)

    monkeypatch.setattr(state_module, "atomic_write", atomic)

    def save(done=None):
        try:
            state.save()
        except BaseException as exc:  # noqa: BLE001 -- surface worker failures to parent
            errors.append(exc)
        finally:
            if done:
                done.set()

    state.set("cursor", 1)
    old = threading.Thread(target=save, name="older-save")
    new = threading.Thread(target=save, args=(second_done,), name="newer-save")
    old.start()
    assert first_entered.wait(2)
    state.set("cursor", 2)
    new.start()
    second_finished_early = second_done.wait(0.1)
    release.set()
    old.join(2)
    new.join(2)
    assert not old.is_alive() and not new.is_alive() and not errors
    saved = json.loads(state.path.read_text())
    print(
        f"concurrent_saves: second_finished_early={second_finished_early}; disk={saved}"
    )
    assert saved["cursor"] == 2, "older payload overtook a newer completed save"


def test_unreadable_retention_restart_collision_keeps_all(tmp_path, monkeypatch):
    spool = Spool(tmp_path / "spool", 1_000_000)
    spool.put(b"probe v=1 1")
    spool.put(b"probe v=2 2")
    bad = min(spool.directory.glob("*.lp.gz"))
    real = Path.read_bytes

    def read(path):
        if path == bad:
            raise PermissionError(errno.EACCES, "injected permanent read refusal")
        return real(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    item = spool.oldest()
    assert item[1] == b"probe v=2 2"
    spool.remove(item[0])
    assert spool.oldest() is None
    aside = bad.with_name(bad.name + ".unreadable")
    assert aside.exists(), "unreadable data must remain recoverable after restart"
    monkeypatch.setattr(Path, "read_bytes", real)
    # Original target is occupied at the next start: recovery must rename safely.
    bad.write_bytes(gzip.compress(b"probe v=3 3"))
    restarted = Spool(spool.directory, 1_000_000)
    found = []
    while (item := restarted.oldest()) is not None:
        found.append(item[1])
        restarted.remove(item[0])
    assert set(found) == {b"probe v=1 1", b"probe v=3 3"} and len(found) == 2
    assert restarted.stats() == (0, 0)
    print(f"unreadable_restart_collision: recovered={found!r}")


def test_replay_slice_keeps_new_traffic_moving_without_missing_data(
    tmp_path, http, monkeypatch
):
    w = writer(tmp_path, http)
    for n in range(100, 120):
        w.spool.put(f"probe v={n} {n}".encode())
    http.code = 204
    monkeypatch.setattr(writer_module, "DRAIN_SLICE_SECONDS", 0.03, raising=False)
    real = w._deliver

    def slow(*args, **kwargs):
        time.sleep(0.01)
        return real(*args, **kwargs)

    monkeypatch.setattr(w, "_deliver", slow)
    w.submit(points(1, 3))
    w._cycle()
    assert {1, 2, 3} <= http.delivered
    assert w.spool.stats()[0] > 0 and w.durable() == w.ticket() == 3
    count = 0
    while w.spool.stats()[0] and count < 20:
        w._cycle()
        count += 1
    assert http.delivered == {1, 2, 3} | set(range(100, 120))
    assert w.spool.stats()[0] == 0
    print(f"replay_slices: additional_cycles={count}; delivered={len(http.delivered)}")
    w.close()
