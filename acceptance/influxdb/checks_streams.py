"""Opt-in stream acceptance against the installed plugin, without live services.

Packet SQL checks extract the unique get_filtered_packets method unchanged from
OPENHOP_REPEATER_SOURCE/repeater/data_acquisition/sqlite_handler.py. Supply an
immutable local Repeater checkout: no checkout is guessed, fetched or modified.
The real method executes real temporary SQLite; row decoding is identity and
HTTP/writer ports are synthetic. Missing source skips only SQL-backed checks;
an explicitly supplied invalid source fails rather than silently falling back.

History pages use synthetic, source-confirmed producer shapes; those checks are
not execution of the host history endpoints. FastStop records real requested
retry delays without sleeping. The concurrency check uses the real writer queue
with a synthetic batch consumer, not HTTP or an InfluxDB service.
"""

import ast
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from openhop_influxdb_plugin.config import parse_config
from openhop_influxdb_plugin.repeater_api import RepeaterAPIError
from openhop_influxdb_plugin.state import PersistentState
from openhop_influxdb_plugin.status import Status
from openhop_influxdb_plugin.streams import base as b
from openhop_influxdb_plugin.streams import history as h
from openhop_influxdb_plugin.streams import packets as p


@pytest.fixture(scope="module")
def host_packet_method():
    source = os.environ.get("OPENHOP_REPEATER_SOURCE")
    if source is None:
        pytest.skip(
            "SQL acceptance requires OPENHOP_REPEATER_SOURCE pointing to an "
            "immutable local Repeater source checkout; no network fetch is performed"
        )
    if not source.strip():
        pytest.fail("OPENHOP_REPEATER_SOURCE is set but empty")
    root = Path(source).expanduser().resolve()
    host = root / "repeater" / "data_acquisition" / "sqlite_handler.py"
    if not root.is_dir() or not host.is_file():
        pytest.fail(
            f"OPENHOP_REPEATER_SOURCE must contain repeater/data_acquisition/sqlite_handler.py: {root}"
        )
    try:
        tree = ast.parse(host.read_text(encoding="utf-8"), filename=str(host))
    except (OSError, SyntaxError, UnicodeError) as error:
        pytest.fail(f"Cannot parse supplied Repeater source: {error}")
    matches = [
        (cls, method)
        for cls in tree.body
        if isinstance(cls, ast.ClassDef)
        for method in cls.body
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
        and method.name == "get_filtered_packets"
    ]
    assert len(matches) == 1, (
        "expected exactly one host class method get_filtered_packets"
    )
    cls, method = matches[0]
    assert cls.name == "SQLiteHandler", (
        "get_filtered_packets must belong to SQLiteHandler"
    )
    assert isinstance(method, ast.FunctionDef), (
        "expected synchronous SQL producer method"
    )
    namespace = {"sqlite3": sqlite3, "logger": logging.getLogger("acceptance.producer")}
    # Compile the original AST method itself: no local SQL implementation copy.
    extracted = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__", names=[ast.alias(name="annotations")], level=0
            ),
            method,
        ],
        type_ignores=[],
    )
    # Explicit opt-in trusted local source; never download or execute a whole host.
    exec(compile(ast.fix_missing_locations(extracted), str(host), "exec"), namespace)  # noqa: S102
    return namespace["get_filtered_packets"]


class FastStop:
    def __init__(self):
        self.waits = []
        self.stopped = False

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, delay):
        self.waits.append(delay)
        return self.stopped


class Capture:
    max_queue = 10000

    def __init__(self):
        self.points = []

    def queued(self):
        return 0

    def submit(self, points):
        self.points.extend(points)
        return len(points)

    def submit_when_room(self, points, stop):
        return self.submit(points)

    def ticket(self):
        return len(self.points)


class Producer:
    _decode_packet_row = staticmethod(lambda row: row)

    def __init__(self, path, method):
        self.get_filtered_packets = method.__get__(self, type(self))
        self.path = path
        self.calls = []
        self.errors = {}
        self.empty = set()
        columns = [
            "id",
            "timestamp",
            "type",
            "route",
            "length",
            "rssi",
            "snr",
            "score",
            "transmitted",
            "is_duplicate",
            "drop_reason",
            "src_hash",
            "dst_hash",
            "path_hash",
            "upstream_hash",
            "upstream_hash_size",
            "transport_codes",
            "payload",
            "payload_length",
            "tx_delay_ms",
            "rx_radio_id",
            "tx_radio_id",
            "tx_radio_ids",
            "packet_hash",
            "original_path",
            "forwarded_path",
            "lbt_attempts",
            "lbt_channel_busy",
        ]
        with self._connect() as c:
            c.execute(
                "CREATE TABLE packets ("
                + ",".join(
                    x
                    + (
                        " REAL"
                        if x == "timestamp"
                        else " TEXT"
                        if x == "packet_hash"
                        else ""
                    )
                    for x in columns
                )
                + ")"
            )
            c.execute("CREATE INDEX idx_packets_timestamp ON packets(timestamp)")

    @contextmanager
    def _connect(self):
        # sqlite3's transaction context alone does not close its connection.
        with closing(sqlite3.connect(self.path)) as connection, connection:
            yield connection

    def add(self, ts, name):
        with self._connect() as c:
            c.execute(
                "INSERT INTO packets(timestamp,packet_hash) VALUES (?,?)", (ts, name)
            )

    def get(self, path, params):
        self.calls.append(dict(params))
        n = len(self.calls)
        if n in self.errors:
            raise RepeaterAPIError("injected HTTP failure", 500)
        if n in self.empty:
            return []
        return self.get_filtered_packets(**params)


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "BACKFILL_PAGE", 3)
    ctx = b.StreamContext(
        parse_config({}),
        SimpleNamespace(),
        Capture(),
        Status(),
        PersistentState(tmp_path / "state.json"),
        tmp_path,
        FastStop(),
    )
    ctx.state.set(p.STATE_KEY, 1.0)
    try:
        yield ctx
    finally:
        ctx.stop.set()


@pytest.fixture
def sql_context(c, host_packet_method):
    c.api = Producer(c.data_dir / "packets.db", host_packet_method)
    return c


def hashes(c):
    return {x.fields["packet_hash"] for x in c.writer.points}


def test_real_sqlite_tied_boundaries_lose_no_packets(sql_context):
    c = sql_context
    for i, ts in enumerate([10] * 7 + [9] * 4 + [8, 7, 6]):
        c.api.add(ts, str(i))
    s = p.PacketStream(c)
    s.backfill()
    assert hashes(c) == {str(i) for i in range(14)}
    assert s.last_ts == 10


def test_empty_first_page_recovers_through_final_reread(sql_context):
    c = sql_context
    c.api.add(5, "stored")
    c.api.empty = {1, 2, 3}
    s = p.PacketStream(c)
    s.backfill()
    assert hashes(c) == {"stored"}
    assert s.last_ts == 5
    assert c.stop.waits[:3] == [0.5, 1, 2]


def test_no_cursor_advance_when_previous_page_cannot_be_corroborated(sql_context):
    c = sql_context
    for ts in range(2, 9):
        c.api.add(ts, str(ts))
    # First full page succeeds, all subsequent database reads return empty.
    c.api.empty = set(range(2, 40))
    s = p.PacketStream(c)
    with pytest.raises(RepeaterAPIError):
        s.backfill()
    assert s.last_ts == 1
    assert c.state.get(p.STATE_KEY) == 1


def test_resume_after_http_failure_includes_concurrent_arrivals(sql_context):
    c = sql_context
    for ts in range(2, 12):
        c.api.add(ts, str(ts))
    c.api.errors = {3: True}
    s = p.PacketStream(c)
    with pytest.raises(RepeaterAPIError):
        s.backfill()
    assert s.last_ts == 1
    c.api.add(12, "new")
    s.backfill()
    assert hashes(c) == {str(ts) for ts in range(2, 12)} | {"new"}
    assert s.last_ts == 12


def test_manual_retry_only_failed_source_with_404_and_unexpected_data(c, monkeypatch):
    assert h.BackfillRequestWorker.MAX_ATTEMPTS == 5
    c.config = SimpleNamespace(backfill_hours=None, backfill_request_id="review")
    counts = {"ok": 0, "missing": 0, "bad": 0}

    def ok(ctx, since):
        counts["ok"] += 1
        return 7, 9

    def missing(ctx, since):
        counts["missing"] += 1
        raise RepeaterAPIError("missing", 404)

    def bad(ctx, since):
        counts["bad"] += 1
        raise ValueError("unexpected producer data")

    monkeypatch.setattr(
        h, "INCREMENTAL", (("ok", ok), ("missing", missing), ("bad", bad))
    )
    monkeypatch.setattr(p.PacketStream, "backfill", lambda self, since=None: 0)
    monkeypatch.setattr(h, "import_rrd", lambda *args: 0)
    worker = h.BackfillRequestWorker(c, logging.getLogger("manual"))
    worker.run()
    assert counts == {"ok": 1, "missing": 1, "bad": 5}
    assert c.state.get(worker.STATE_KEY) == "review"
    assert (
        "gave up on bad after 5 attempts"
        in c.status.snapshot()["streams"]["backfill"]["last_error"]
    )


def test_resume_recovers_even_after_catchup_also_fails(sql_context):
    c = sql_context
    for ts in range(2, 12):
        c.api.add(ts, str(ts))
    c.api.errors = {3: True}
    s = p.PacketStream(c)
    with pytest.raises(RepeaterAPIError):
        s.backfill()
    c.api.add(12, "new1")
    original = c.api.get
    fail_once = [True]

    def get(path, params):
        if params["start_timestamp"] == 11 and fail_once[0]:
            fail_once[0] = False
            raise RepeaterAPIError("catchup failed", 500)
        return original(path, params)

    c.api.get = get
    with pytest.raises(RepeaterAPIError):
        s.backfill()
    assert s.last_ts == 1
    c.api.add(13, "new2")
    s.backfill()
    assert hashes(c) == {str(ts) for ts in range(2, 12)} | {"new1", "new2"}
    assert s.last_ts == 13


def test_queue_admission_concurrent_imports(c):
    from openhop_influxdb_plugin.lineprotocol import Point
    from openhop_influxdb_plugin.spool import Spool
    from openhop_influxdb_plugin.writer import WORKER, InfluxWriter

    w = InfluxWriter(
        parse_config({"batch_size": 250}), Spool(c.data_dir / "spool", 1024 * 1024)
    )
    c.writer = w
    errors = []

    def import_points(k):
        try:
            assert (
                b.submit_in_chunks(
                    c,
                    [
                        Point("m", {"v": float(i)}, {"worker": str(k)}, i + 1)
                        for i in range(6000)
                    ],
                )
                == 6000
            )
        except BaseException as e:  # noqa: BLE001 - surface every child-thread failure
            errors.append(e)

    workers = [threading.Thread(target=import_points, args=(k,)) for k in range(3)]
    maximum = 0
    started = []
    try:
        for worker in workers:
            worker.daemon = True  # Failure cannot hang interpreter shutdown.
            worker.start()
            started.append(worker)
        deadline = time.monotonic() + 5
        while any(t.is_alive() for t in started) and time.monotonic() < deadline:
            maximum = max(maximum, w.queued())
            batch = w._claim(WORKER)
            if batch:
                try:
                    pass  # Synthetic successful consumer; no HTTP writer starts.
                finally:
                    w._release(batch, WORKER, resolved=True, retry=False)
            else:
                time.sleep(0.001)
    finally:
        c.stop.set()
        for worker in started:
            worker.join(2)
        w._session.close()
    assert not errors, errors
    assert not any(t.is_alive() for t in started), "importer threads did not stop"
    assert maximum <= w.max_queue and w.lines_dropped_queue == 0
    assert w.ticket() == 18000


def test_fifth_failed_window_reports_skip_and_allows_live_cursor(sql_context):
    c = sql_context
    assert p.MAX_WINDOW_FAILURES == 5
    c.api.errors = {n: True for n in range(1, 6)}
    s = p.PacketStream(c)
    for _ in range(4):
        with pytest.raises(RepeaterAPIError):
            s.backfill()
    assert s.backfill() == 0
    assert s.last_ts == 1
    error = c.status.snapshot()["streams"]["packets"]["last_error"]
    assert (
        "skipped stored packets" in error
        and "after 5 failed imports" in error
        and "backfill_request_id" in error
    )
    s._emit([{"timestamp": 20, "packet_hash": "live"}])
    assert s.last_ts == 20 and "live" in hashes(c)


@pytest.mark.parametrize("name", ["noise_floor", "crc_errors", "adverts"])
def test_history_transient_empty_uses_producer_shaped_pages(c, monkeypatch, name):
    # Production endpoint shape and ascending order within each descending SQL
    # noise-floor page; API transport is synthetic.
    now = int(time.time())
    rows = [
        {
            "timestamp": now - i,
            "noise_floor_dbm": -110,
            "count": 1,
            "pubkey": str(i),
            "contact_type": "Repeater",
        }
        for i in range(7)
    ]
    calls = []
    first = [True]

    def get(path, params):
        calls.append((path, dict(params)))
        if first[0]:
            first[0] = False
            return [] if name == "adverts" else {"history": []}
        offset = params.get("offset", 0)
        chosen = rows[offset : offset + params["limit"]]
        if name == "noise_floor":
            chosen = list(reversed(chosen))
        return chosen if name == "adverts" else {"history": chosen}

    c.api.get = get
    c.api.get_raw = lambda path: {"neighbors": {"id": {"contact_type": "Repeater"}}}
    monkeypatch.setattr(h, "NOISE_PAGE", 3)
    monkeypatch.setattr(h, "ADVERT_PAGE", 3)
    importer = {
        "noise_floor": h.import_noise_floor,
        "crc_errors": h.import_crc_errors,
        "adverts": h.import_adverts,
    }[name]
    count, newest = importer(c, 0)
    assert count == 7 and newest == now
    assert {x.time_ns for x in c.writer.points} == {
        int(x["timestamp"] * 1_000_000_000) for x in rows
    }
