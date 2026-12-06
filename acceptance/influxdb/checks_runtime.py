"""Opt-in runtime acceptance for an installed, noneditable plugin wheel.

Run these checks explicitly; checks_*.py is not normal pytest discovery. All
HTTP endpoints are disposable loopback fixtures, all credentials are synthetic,
and CLI subprocesses use this interpreter and pytest-owned temporary data.
Backfill uses a synthetic point importer, not a complete Repeater deployment.
Only its no-progress/retry windows and state-read retry delay are shortened;
these checks do not measure production default timing or physical durability.
"""

import contextlib
import gzip
import hashlib
import json
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from unittest.mock import patch

import openhop_influxdb_plugin
import pytest
from openhop_influxdb_plugin import main as app
from openhop_influxdb_plugin.config import parse_config
from openhop_influxdb_plugin.lineprotocol import Point
from openhop_influxdb_plugin.repeater_api import RepeaterAPI, RepeaterAPIError
from openhop_influxdb_plugin.spool import Spool
from openhop_influxdb_plugin.state import MAX_PENDING_PER_KEY, PersistentState
from openhop_influxdb_plugin.status import Status
from openhop_influxdb_plugin.streams.base import StreamContext
from openhop_influxdb_plugin.streams.packets import PacketStream
from openhop_influxdb_plugin.vendor.prometheus_collectors import (
    CollectorConfig,
    RepeaterCollector,
)
from websocket import WebSocketException


@contextlib.contextmanager
def server(callback):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(3)

        def do_GET(self):
            callback(self)

        def do_POST(self):
            callback(self)

        def log_message(self, format, *args):
            pass

    class FixtureServer(ThreadingHTTPServer):
        daemon_threads = False

    s = FixtureServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(
        target=lambda: s.serve_forever(poll_interval=0.05), daemon=True
    )
    t.start()
    try:
        yield f"http://127.0.0.1:{s.server_port}"
    finally:
        s.shutdown()
        s.server_close()
        t.join(2)
        assert not t.is_alive(), "loopback fixture server did not stop"


def respond(h, status=200, body=b"{}", headers=None):
    h.send_response(status)
    h.send_header("Content-Length", str(len(body)))
    for k, v in (headers or {}).items():
        h.send_header(k, v)
    h.end_headers()
    try:
        h.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


def config(**kwargs):
    return parse_config(
        {
            "repeater_api_token": "synthetic-review-key",
            "influx_url": "http://127.0.0.1:9",
            "influx_org": "scratch",
            "repeater_tag": "scratch",
            "batch_size": 1,
            "flush_interval_seconds": 0.5,
            "request_timeout_seconds": 1,
            **kwargs,
        }
    )


@contextlib.contextmanager
def context(cfg, tmp_path):
    from openhop_influxdb_plugin.writer import InfluxWriter

    api = RepeaterAPI(cfg)
    writer = InfluxWriter(cfg, Spool(tmp_path / "disabled", 0, disabled_reason=None))
    try:
        yield StreamContext(
            cfg,
            api,
            writer,
            Status(),
            PersistentState(tmp_path / "state.json", readonly=True),
            tmp_path,
            threading.Event(),
        )
    finally:
        api.close()
        writer._session.close()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_repeater_credential_redirects_never_reach_target(tmp_path, status):
    hits = []
    origins = []
    with server(lambda h: (hits.append(dict(h.headers)), respond(h))) as target:

        def origin(h):
            origins.append((h.path, h.headers.get("X-API-Key")))
            respond(h, status, headers={"Location": target + "/sink"})

        with server(origin) as source:
            cfg = config(repeater_url=source)
            with context(cfg, tmp_path) as ctx:
                api = ctx.api
                with pytest.raises(RepeaterAPIError):
                    api.get_raw("/api/stats")
                with pytest.raises(RepeaterAPIError):
                    api.stream("/api/logs/stream")
                collector = RepeaterCollector(
                    CollectorConfig(source, cfg.repeater_api_token, True, 1)
                )
                with pytest.raises(RuntimeError):
                    collector._fetch_primary_stats(api.headers())
                assert (
                    collector._fetch_optional_endpoint(api.headers(), "/api/sensors")[2]
                    is False
                )
                # Real WebSocket handshake, not a substituted transport.
                with pytest.raises(
                    (RuntimeError, WebSocketException),
                    match=r"(?i)redirect|handshake status 30[12378]",
                ):
                    PacketStream(ctx).run_once()
            assert len(origins) == 5 and all(
                key == cfg.repeater_api_token for _, key in origins
            ), origins
            assert origins[-1][0] == "/ws/packets"
            assert not hits, (
                "redirect target received request and potentially the API key"
            )


def test_config_url_userinfo_redacted():
    # Distinct, actual synthetic userinfo: never feed already-masked URLs.
    repeater_user = "synthetic-repeater-user"
    repeater_password = "synthetic-repeater-password"
    influx_user = "synthetic-influx-user"
    influx_password = "synthetic-influx-p%40word"
    cfg = config(
        repeater_url=f"http://{repeater_user}:{repeater_password}@[::1]:8000/prefix",
        influx_url=f"https://{influx_user}:{influx_password}@127.0.0.1:1234/base",
    )
    assert repeater_password in cfg.repeater_url
    assert influx_password in cfg.influx_url
    redacted = cfg.redacted()
    rendered = json.dumps(redacted)
    for secret in (
        repeater_user,
        repeater_password,
        influx_user,
        influx_password,
        "synthetic-influx-p@word",
        cfg.repeater_api_token,
    ):
        assert secret not in rendered
    assert redacted["repeater_url"] == "http://***@[::1]:8000/prefix"
    assert redacted["influx_url"] == "https://***@127.0.0.1:1234/base"
    assert redacted["repeater_api_token"] == "***"


def test_cli_bad_config_is_fast_and_does_not_create_runtime(tmp_path):
    (tmp_path / "config.json").write_text("{not-json")
    for args in (["--once"], ["--backfill", "1"], ["--dry-run"]):
        p = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "openhop_influxdb_plugin.main",
                "--data-dir",
                str(tmp_path),
                *args,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=4,
        )
        assert p.returncode == 2, p.stdout + p.stderr
        assert not (tmp_path / "runtime.json").exists()
        assert not (tmp_path / ".lock").exists()


def test_lock_is_interprocess_and_release_allows_once(tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "repeater_tag": "scratch",
                "influx_url": "http://127.0.0.1:9",
                "influx_org": "o",
                **{
                    f"stream_{s}": False
                    for s in ("metrics", "snapshots", "history", "packets", "logs")
                },
            }
        )
    )
    lock, error = app.lock_data_dir(tmp_path)
    assert lock is not None and error is None
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "openhop_influxdb_plugin.main",
        "--data-dir",
        str(tmp_path),
        "--once",
    ]
    try:
        p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=4)
        assert p.returncode == 2 and "another openhop-influxdb" in p.stderr
        assert not (tmp_path / "spool").exists()
    finally:
        lock.close()
    assert (
        subprocess.run(cmd, check=False, capture_output=True, timeout=4).returncode == 0
    )


def test_state_pending_is_bounded_and_never_ahead_of_durable(tmp_path):
    state = PersistentState(tmp_path / "state.json")
    durable = 0
    state.durable = lambda: durable
    for i in range(1, 10001):
        state.set("cursor", i, after=i)
    assert len(state._pending["cursor"]) <= MAX_PENDING_PER_KEY
    for durable in (0, 1, 63, 64, 9999, 10000):
        assert state.save()
        saved = json.loads(state.path.read_text()).get("cursor", 0)
        assert saved <= durable
    assert saved == 10000


def test_state_quarantine_and_readonly_preservation(tmp_path):
    p = tmp_path / "state.json"
    corrupt = b"\xffinvalid-utf8"
    p.write_bytes(corrupt)
    state = PersistentState(p, readonly=True)
    assert state.load_problem and p.read_bytes() == corrupt
    assert state.save() and not list(tmp_path.glob("*.unreadable-*"))
    state = PersistentState(p)
    copies = list(tmp_path.glob("*.unreadable-*"))
    assert state.load_problem and len(copies) == 1 and copies[0].read_bytes() == corrupt
    assert state.save() and copies[0].read_bytes() == corrupt


def test_state_transient_read_error_retries_without_quarantine(tmp_path):
    p = tmp_path / "state.json"
    p.write_text('{"cursor": 42}')
    original = Path.read_text
    count = 0

    def flaky(path, *args, **kwargs):
        nonlocal count
        if path == p:
            count += 1
            if count < 3:
                raise OSError("synthetic transient read fault")
        return original(path, *args, **kwargs)

    # Shorten only retry sleeps, retaining the real read/retry implementation.
    with (
        patch.object(Path, "read_text", flaky),
        patch("openhop_influxdb_plugin.state.READ_RETRY_DELAY", 0.01),
    ):
        state = PersistentState(p)
    assert count == 3 and state.get("cursor") == 42 and state.load_problem is None
    assert not list(tmp_path.glob("*.unreadable-*"))


def digest_tree(path):
    return {
        str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in path.rglob("*")
        if p.is_file()
    }


@pytest.mark.parametrize("mode", ["healthy", "recover", "rejected", "outage", "dryrun"])
def test_backfill_fresh_writer_preserves_service_files_and_reports_delivery(
    tmp_path, monkeypatch, mode
):
    bodies = []
    attempts = []

    def influx(h):
        body = h.rfile.read(int(h.headers.get("Content-Length", 0)))
        attempts.append(time.monotonic())
        if mode == "outage" or (mode == "recover" and len(attempts) == 1):
            respond(h, 503, headers={"Retry-After": "600"})
        elif mode == "rejected":
            respond(h, 422, b"synthetic rejection")
        else:
            bodies.append(gzip.decompress(body))
            respond(h, 204, b"")

    with server(influx) as url:
        (tmp_path / "config.json").write_text(
            json.dumps(
                {
                    "repeater_tag": "scratch",
                    "influx_url": url,
                    "influx_org": "scratch",
                    "batch_size": 1,
                    "request_timeout_seconds": 1,
                    "flush_interval_seconds": 0.5,
                }
            )
        )
        (tmp_path / "state-influxdb.json").write_text('{"saved": "service"}')
        spool = tmp_path / "spool"
        spool.mkdir()
        (spool / "00000000000000000001.lp.gz").write_bytes(gzip.compress(b"old v=1 1"))
        (spool / "stale.lp.gz.tmp").write_bytes(b"preserve")
        lock, error = app.lock_data_dir(tmp_path)
        assert lock is not None and error is None
        before = digest_tree(tmp_path)

        def synthetic_import(ctx, hours, log):
            ctx.writer.submit_when_room([Point("scratch", {"v": 1.0}, {}, 1)], ctx.stop)
            return {"synthetic": 1}

        monkeypatch.setattr(app, "run_backfill", synthetic_import)
        # Shortened laboratory timings, not production timeout acceptance.
        monkeypatch.setattr(app, "BACKFILL_GIVE_UP_SECONDS", 1.5)
        monkeypatch.setattr(app, "BACKFILL_MAX_RETRY_DELAY", 0.1)
        old_handlers = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
        try:
            args = ["--data-dir", str(tmp_path), "--backfill", "1"] + (
                ["--dry-run"] if mode == "dryrun" else []
            )
            started = time.monotonic()
            rc = app.main(args)
            assert time.monotonic() - started < 7
        finally:
            signal.signal(signal.SIGTERM, old_handlers[0])
            signal.signal(signal.SIGINT, old_handlers[1])
            lock.close()
        assert rc == (1 if mode in ("outage", "rejected") else 0)
        assert before == digest_tree(tmp_path), (
            "backfill modified service spool/state/runtime"
        )
        if mode in ("healthy", "recover"):
            assert bodies == [b"scratch,repeater=scratch v=1.0 1"]
        if mode == "recover":
            assert len(attempts) >= 2
        if mode == "dryrun":
            assert not attempts


def test_cli_startup_sigterm_is_nonzero_and_starts_no_writer(tmp_path):
    received = threading.Event()

    def slow(h):
        received.set()
        time.sleep(1.5)
        respond(h, 503)

    with server(slow) as url:
        (tmp_path / "config.json").write_text(
            json.dumps(
                {
                    "repeater_url": url,
                    "influx_url": "http://127.0.0.1:9",
                    "influx_org": "o",
                    "request_timeout_seconds": 1,
                }
            )
        )
        p = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-m",
                "openhop_influxdb_plugin.main",
                "--data-dir",
                str(tmp_path),
                "--once",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert received.wait(3)
            p.send_signal(signal.SIGTERM)
            out, err = p.communicate(timeout=3)
            assert p.returncode == 1, out + err
            assert not (tmp_path / "runtime.json").exists()
            assert not (tmp_path / "state-influxdb.json").exists()
            assert not list((tmp_path / "spool").glob("*.lp.gz"))
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate(timeout=3)


def test_installed_wheel_import_provenance():
    """Reject source shadows, global installs, version drift and editable installs."""
    distribution = metadata.distribution("openhop-influxdb-plugin")
    assert openhop_influxdb_plugin.__version__ == distribution.version
    assert sys.prefix != sys.base_prefix, "run acceptance in an isolated virtualenv"
    prefix = Path(sys.prefix).resolve()
    module_file = Path(openhop_influxdb_plugin.__file__).resolve()
    assert module_file.is_relative_to(prefix), (
        "plugin imported from outside current venv"
    )
    direct_url = json.loads(distribution.read_text("direct_url.json") or "{}")
    assert not direct_url.get("dir_info", {}).get("editable", False), (
        "editable plugin install"
    )
    installed_files = distribution.files
    assert installed_files, "distribution has no installed-file manifest"
    package_entries = [
        entry
        for entry in installed_files
        if entry.as_posix() == "openhop_influxdb_plugin/__init__.py"
    ]
    assert len(package_entries) == 1, (
        "wheel manifest must identify the imported package"
    )
    assert Path(distribution.locate_file(package_entries[0])).resolve() == module_file
