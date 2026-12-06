"""Run the explicitly selected InfluxDB wheel acceptance profile.

No downloads, installs, live services, catalogue writes or GitHub operations.
Use a disposable environment: a Python venv is not a security sandbox.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECTIONS = ("writer", "lifecycle", "runtime", "streams")
PROVENANCE = r"""
import importlib.metadata as md
import json
from pathlib import Path
import sys
import openhop_influxdb_plugin as plugin

prefix = Path(sys.prefix).resolve()
module = Path(plugin.__file__).resolve()
distribution = md.distribution('openhop-influxdb-plugin')
direct = json.loads(distribution.read_text('direct_url.json') or '{}')
assert sys.prefix != sys.base_prefix, 'use a disposable venv, not the system interpreter'
assert module.is_relative_to(prefix), 'plugin imports must come from this venv'
assert not direct.get('dir_info', {}).get('editable', False), 'install the wheel noneditably'
assert plugin.__version__ == distribution.version, 'runtime and distribution versions differ'
print(json.dumps({'python': sys.version.split()[0], 'version': distribution.version,
                  'distribution': distribution.metadata['Name'], 'module': str(module),
                  'prefix': str(prefix), 'noneditable': True}))
"""


def clean_environment() -> dict[str, str]:
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    for key in ("NO_PROXY", "no_proxy"):
        env[key] = ",".join(filter(None, (env.get(key), "127.0.0.1,localhost,::1")))
    return env


def inspect_environment(python: str, env: dict[str, str]) -> dict:
    process = subprocess.run(
        [python, "-I", "-c", PROVENANCE],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if process.returncode:
        raise ValueError(f"wheel provenance check failed:\n{process.stderr.strip()}")
    return json.loads(process.stdout)


def source_revision(source: Path, env: dict[str, str]) -> str | None:
    git_env = {key: value for key, value in env.items() if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "HEAD"],
            env=git_env,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def junit_summary(path: Path) -> dict[str, int]:
    # Only pytest's owned result file is expected. Bound its size and reject DTDs
    # before stdlib parsing; uploaded/arbitrary XML is not an accepted input.
    with path.open("rb") as handle:
        data = handle.read(8_000_001)
    if len(data) > 8_000_000:
        raise ValueError("JUnit output exceeds the receipt parser limit")
    text = data.decode("utf-8")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("JUnit output must not contain a DTD or entity declaration")
    cases = ET.fromstring(text).findall(".//testcase")
    return {
        "testcases": len(cases),
        "failures": sum(case.find("failure") is not None for case in cases),
        "errors": sum(case.find("error") is not None for case in cases),
        "skipped": sum(case.find("skipped") is not None for case in cases),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python", required=True, help="Python executable in the wheel venv"
    )
    parser.add_argument(
        "--expected-version", required=True, help="Exact release under test"
    )
    parser.add_argument(
        "--repeater-source", type=Path, help="Immutable Repeater checkout/export"
    )
    parser.add_argument(
        "--output", required=True, type=Path, help="New directory outside this repo"
    )
    parser.add_argument(
        "--section", choices=SECTIONS, action="append", help="Repeat to select sections"
    )
    parser.add_argument(
        "--timeout", type=float, default=300, help="Whole pytest budget in seconds"
    )
    args = parser.parse_args(argv)
    if os.name != "posix":
        parser.error(
            "this profile is verified on POSIX/Linux; use a disposable Linux environment"
        )
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    sections = list(dict.fromkeys(args.section or SECTIONS))
    source = (
        args.repeater_source.expanduser().resolve() if args.repeater_source else None
    )
    if "streams" in sections and (
        source is None
        or not (source / "repeater/data_acquisition/sqlite_handler.py").is_file()
    ):
        parser.error(
            "streams requires --repeater-source with repeater/data_acquisition/sqlite_handler.py"
        )
    python = shutil.which(args.python)
    if python is None:
        parser.error("--python must name an existing executable")
    # Preserve the venv executable path; resolving its symlink would bypass the venv.
    python = os.path.abspath(python)
    output = args.output.expanduser().resolve()
    if output.is_relative_to(ROOT):
        parser.error("keep results and temporary data outside the catalogue checkout")
    if output.exists():
        parser.error(
            "--output must be a new directory; previous evidence is never overwritten"
        )
    env = clean_environment()
    if source is not None:
        env["OPENHOP_REPEATER_SOURCE"] = str(source)
    else:
        env.pop("OPENHOP_REPEATER_SOURCE", None)
    try:
        provenance = inspect_environment(python, env)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    if provenance["version"] != args.expected_version:
        parser.error(
            f"expected {args.expected_version}, imported {provenance['version']}"
        )
    output.mkdir(parents=True)
    temporary = tempfile.mkdtemp(prefix="pytest-", dir=output)
    xml_path = output / "pytest.xml"
    command = [
        python,
        "-B",
        "-m",
        "pytest",
        "-o",
        "addopts=",
        "--import-mode=importlib",
        "-q",
        "-rs",
        "--basetemp",
        temporary,
        "--junitxml",
        str(xml_path),
        *[
            str(ROOT / "acceptance/influxdb" / f"checks_{section}.py")
            for section in sections
        ],
    ]
    process = subprocess.Popen(
        command,
        cwd=output,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        log, _ = process.communicate(timeout=args.timeout)
        code = process.returncode
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the owned group finished between timeout delivery and cleanup
        log, _ = process.communicate()
        code = 124 if isinstance(exc, subprocess.TimeoutExpired) else 130
        log += "\nAcceptance run interrupted or exceeded its process-group budget.\n"
    (output / "pytest.log").write_text(log, encoding="utf-8")
    print(log, end="")
    try:
        summary = junit_summary(xml_path)
    except (OSError, ValueError, ET.ParseError):
        summary = {"testcases": 0, "failures": 0, "errors": 1, "skipped": 0}
    accepted = (
        code == 0
        and summary["testcases"] > 0
        and not any(summary[key] for key in ("failures", "errors", "skipped"))
    )
    receipt = {
        "profile": "influxdb",
        "sections": sections,
        "environment": provenance,
        "repeater_revision": source_revision(source, env)
        if source is not None
        else None,
        "pytest_exit_code": code,
        **summary,
        "accepted": accepted,
        "scope": "scratch files and loopback fixtures; not production/RF/power-cut acceptance",
    }
    (output / "receipt.json").write_text(
        json.dumps(receipt, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(receipt, indent=2))
    return 0 if accepted else (code if 0 < code < 256 else 1)


if __name__ == "__main__":
    sys.exit(main())
