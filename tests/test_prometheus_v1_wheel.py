"""Exercise the trusted Prometheus profile with a portable wheel fixture."""

import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import zipfile

import pytest
from packaging.utils import parse_wheel_filename

from test_approved_apps import nomad_wheel
from test_policy_release import wheel as outpost_wheel
from test_publishing_policy import p


DATA = (
    "openhop_prometheus_plugin-1.0.0.data/data/share/openhop/plugins/"
    "openhop.prometheus/ui/assets/"
)
RECORD = "openhop_prometheus_plugin-1.0.0.dist-info/RECORD"
ASSETS = ("prometheus-logo.svg", "PROMETHEUS-LICENSE", "PROVENANCE.md")
RADIO = "openhop_prometheus_plugin/collectors/radio.py"
# Synthetic package versions, independent of the moving catalogue entry.
VERSIONS = ("1.0.0", "1.1.0", "1.1.1", "9.0.0")


@pytest.fixture(scope="module")
def local_wheel():
    return make_wheel()


def make_wheel(version="1.0.0"):
    prefix = (
        f"openhop_prometheus_plugin-{version}.data/data/share/openhop/plugins/"
        "openhop.prometheus/"
    )
    dist = f"openhop_prometheus_plugin-{version}.dist-info/"
    files = {
        prefix + "openhop-plugin.json": json.dumps({
            "schema": 1, "id": "openhop.prometheus", "version": version,
            "runtime": {"type": "python", "entrypoint": "openhop-prometheus"},
            "ui": {"type": "application", "entry": "ui/index.html"},
        }).encode(),
        prefix + "config.default.json": b"{}",
        prefix + "ui/index.html": b"<html></html>",
        prefix + "ui/app.js": b"",
        prefix + "ui/styles.css": b"",
        dist + "METADATA": f"Name: openhop-prometheus-plugin\nVersion: {version}\n".encode(),
        dist + "WHEEL": b"Wheel-Version: 1.0\n",
        dist + "entry_points.txt": b"[console_scripts]\nopenhop-prometheus = openhop_prometheus_plugin.main:main\n",
        dist + "licenses/LICENSE": b"MIT",
    }
    for name in ("__init__.py", "main.py", "config.py", "metrics.py", "state.py", "manager.py", "model.py", "http_server.py", "actions.py", "runtime_snapshot.py"):
        files["openhop_prometheus_plugin/" + name] = b""
    for name in ("__init__.py", "base.py", "plugin.py", "repeater.py"):
        files["openhop_prometheus_plugin/collectors/" + name] = b""
    for asset in ASSETS:
        files[prefix + "ui/assets/" + asset] = b"bundled asset"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)
    return repack(out.getvalue(), record=dist + "RECORD")


def test_optional_real_build_from_environment():
    path = os.environ.get("PROMETHEUS_V1_WHEEL")
    if not path:
        pytest.skip("set PROMETHEUS_V1_WHEEL to validate an actual built artifact")
    raw = Path(path).read_bytes()
    version = str(parse_wheel_filename(Path(path).name)[1])
    p.verify_wheel(raw, item(raw, version))


def item(raw, version="1.0.0"):
    registration = p.registration("openhop.prometheus")
    assert registration["package_profile"] == "python-service-v1"
    assert registration["release_assets"] == "wheel-and-zip"
    assert registration["source_verification"] == "public-tag"
    return {
        "id": registration["plugin"],
        "repository": registration["artifact_repository"],
        "distribution": registration["distribution"],
        "version": version,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def repack(raw, *, omit=(), extra=None, record=RECORD):
    """Recompute RECORD so negative tests reach the path policy, not the digest gate."""
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        files = {name: archive.read(name) for name in archive.namelist() if name not in omit and name != record}
    if extra is not None:
        files[extra] = b"unauthorized"
    rows = []
    for name, payload in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode().rstrip("=")
        rows.append((name, "sha256=" + digest, str(len(payload))))
    rows.append((record, "", ""))
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    files[record] = buffer.getvalue().encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)
    return output.getvalue()


def test_exact_local_prometheus_v1_wheel(local_wheel):
    p.verify_wheel(local_wheel, item(local_wheel))
    with zipfile.ZipFile(io.BytesIO(local_wheel)) as archive:
        for asset in ASSETS:
            assert DATA + asset in archive.namelist()


@pytest.mark.parametrize("version", VERSIONS)
def test_reviewed_radio_collector_is_accepted(version):
    raw = repack(
        make_wheel(version),
        extra=RADIO,
        record=f"openhop_prometheus_plugin-{version}.dist-info/RECORD",
    )
    p.verify_wheel(raw, item(raw, version))


@pytest.mark.parametrize("version", VERSIONS)
def test_radio_collector_remains_optional_without_a_version_gate(version):
    raw = make_wheel(version)
    p.verify_wheel(raw, item(raw, version))


@pytest.mark.parametrize("collector", ("__init__.py", "base.py", "plugin.py", "repeater.py"))
def test_reviewed_radio_does_not_replace_required_collectors(local_wheel, collector):
    raw = repack(local_wheel, extra=RADIO)
    raw = repack(raw, omit=("openhop_prometheus_plugin/collectors/" + collector,))
    with pytest.raises(p.PolicyError, match="^required wheel member missing$"):
        p.verify_wheel(raw, item(raw))


@pytest.mark.parametrize("asset", ASSETS)
def test_each_artwork_provenance_file_is_required(local_wheel, asset):
    raw = repack(local_wheel, omit=(DATA + asset,))
    with pytest.raises(p.PolicyError, match="required wheel member missing"):
        p.verify_wheel(raw, item(raw))


@pytest.mark.parametrize("include_radio", [False, True])
@pytest.mark.parametrize(
    "extra",
    [
        DATA + "unreviewed.svg",
        DATA + "PROMETHEUS-LICENSE.bak",
        DATA + "nested/PROVENANCE.md",
        "openhop_prometheus_plugin-1.0.0.data/data/share/openhop/plugins/openhop.prometheus/ui/extra.js",
        "unrelated/__init__.py",
        "openhop_prometheus_plugin/collectors/unreviewed.py",
        "openhop_prometheus_plugin/collectors/radio.py.bak",
        "openhop_prometheus_plugin/collectors/radio.json",
        "openhop_prometheus_plugin/collectors/radio/__init__.py",
        "openhop_prometheus_plugin/collectors/nested/radio.py",
        "openhop_prometheus_plugin/other/radio.py",
        "unrelated/collectors/radio.py",
    ],
)
def test_extra_record_covered_files_are_rejected(local_wheel, extra, include_radio):
    if include_radio:
        local_wheel = repack(local_wheel, extra=RADIO)
    raw = repack(local_wheel, extra=extra)
    with pytest.raises(p.PolicyError, match="unexpected wheel member"):
        p.verify_wheel(raw, item(raw))


@pytest.mark.parametrize(
    "plugin,version,build_wheel",
    [
        ("openhop.nomad", "0.1.2", nomad_wheel),
        ("waev.outpost", "1.2.3", outpost_wheel),
    ],
)
@pytest.mark.parametrize("extra", [RADIO, "{package_root}/collectors/radio.py"])
def test_reviewed_radio_is_not_authorized_for_other_registrations(
    plugin, version, build_wheel, extra
):
    registration = p.registration(plugin)
    entry = {
        "id": plugin,
        "repository": registration["artifact_repository"],
        "distribution": registration["distribution"],
        "version": version,
    }
    raw = build_wheel()
    entry["sha256"] = hashlib.sha256(raw).hexdigest()
    p.verify_wheel(raw, entry)

    def add_radio(files):
        files[extra.format(**registration["package_config"])] = b"unreviewed"

    raw = build_wheel(add_radio)
    entry["sha256"] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(p.PolicyError, match="^unexpected wheel member$"):
        p.verify_wheel(raw, entry)
