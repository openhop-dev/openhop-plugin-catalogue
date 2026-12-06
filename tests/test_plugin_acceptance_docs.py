"""Catalogue-only checks: no submitted plugin is imported or executed here."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

from scripts import run_influxdb_acceptance as runner

ROOT = Path(__file__).resolve().parents[1]


def test_acceptance_help_needs_no_installed_plugin(capsys):
    with pytest.raises(SystemExit) as exit_info:
        runner.main(["--help"])
    assert exit_info.value.code == 0
    assert "--expected-version" in capsys.readouterr().out


def test_runner_removes_import_overrides_and_unrelated_plugins(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "untrusted-source")
    monkeypatch.setenv("PYTHONHOME", "unexpected-home")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--deselect=selected-check")
    monkeypatch.setenv("PYTEST_PLUGINS", "unrelated_plugin")
    env = runner.clean_environment()
    assert "PYTHONPATH" not in env and "PYTHONHOME" not in env
    assert "PYTEST_ADDOPTS" not in env and "PYTEST_PLUGINS" not in env
    assert env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    assert "127.0.0.1" in env["NO_PROXY"]


def test_junit_summary_counts_actual_testcases(tmp_path):
    path = tmp_path / "results.xml"
    path.write_text(
        '<testsuites><testsuite tests="99">'
        '<testcase name="pass" />'
        '<testcase name="fail"><failure /></testcase>'
        '<testcase name="error"><error /></testcase>'
        '<testcase name="skip"><skipped /></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    assert runner.junit_summary(path) == {
        "testcases": 4,
        "failures": 1,
        "errors": 1,
        "skipped": 1,
    }


@pytest.mark.parametrize(
    "payload",
    [
        '<!DOCTYPE x [<!ENTITY y "data">]><testsuites />',
        '<!ENTITY y "data"><testsuites />',
    ],
)
def test_junit_rejects_declarations(tmp_path, payload):
    path = tmp_path / "results.xml"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError, match="DTD or entity"):
        runner.junit_summary(path)


def test_junit_rejects_oversized_output(tmp_path):
    path = tmp_path / "results.xml"
    path.write_bytes(b" " * 8_000_001)
    with pytest.raises(ValueError, match="limit"):
        runner.junit_summary(path)


def test_runner_will_not_overwrite_evidence(tmp_path, capsys):
    output = tmp_path / "existing"
    output.mkdir()
    with pytest.raises(SystemExit) as exit_info:
        runner.main(
            [
                "--python",
                sys.executable,
                "--expected-version",
                "0.0.0",
                "--section",
                "writer",
                "--output",
                str(output),
            ]
        )
    assert exit_info.value.code == 2
    assert "must be a new directory" in capsys.readouterr().err


def test_full_profile_requires_an_explicit_host(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        runner.main(
            [
                "--python",
                sys.executable,
                "--expected-version",
                "0.0.0",
                "--output",
                str(tmp_path / "results"),
            ]
        )
    assert exit_info.value.code == 2
    assert "streams requires --repeater-source" in capsys.readouterr().err


@pytest.mark.parametrize("timeout", ["0", "-1", "nan", "inf"])
def test_runner_requires_a_bounded_timeout(tmp_path, capsys, timeout):
    with pytest.raises(SystemExit) as exit_info:
        runner.main(
            [
                "--python",
                sys.executable,
                "--expected-version",
                "0.0.0",
                "--section",
                "writer",
                "--output",
                str(tmp_path / "results"),
                "--timeout",
                timeout,
            ]
        )
    assert exit_info.value.code == 2
    assert "finite and positive" in capsys.readouterr().err


def test_wrong_release_is_rejected_before_creating_results(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(runner, "inspect_environment", lambda *_: {"version": "1.2.3"})
    output = tmp_path / "results"
    with pytest.raises(SystemExit) as exit_info:
        runner.main(
            [
                "--python",
                sys.executable,
                "--expected-version",
                "1.2.4",
                "--section",
                "writer",
                "--output",
                str(output),
            ]
        )
    assert exit_info.value.code == 2
    assert "expected 1.2.4, imported 1.2.3" in capsys.readouterr().err
    assert not output.exists()


def test_profile_is_explicit_and_has_no_machine_specific_inputs():
    folder = ROOT / "acceptance/influxdb"
    assert not (folder / "conftest.py").exists()
    modules = sorted(folder.glob("checks_*.py"))
    assert {path.stem.removeprefix("checks_") for path in modules} == set(
        runner.SECTIONS
    )
    for path in modules:
        text = path.read_text(encoding="utf-8")
        ast.parse(text)
        assert "/home/" not in text
        assert "sys.path.insert" not in text
        assert not path.name.startswith("test_")


def test_shared_testing_guide_links_resolve():
    for relative in ("README.md", "docs/third-party-apps.md", "docs/plugin-testing.md"):
        path = ROOT / relative
        text = path.read_text(encoding="utf-8")
        for target in re.findall(r"\]\(([^)]+)\)", text):
            if "://" in target or target.startswith("#"):
                continue
            assert (path.parent / target.split("#", 1)[0]).exists(), (relative, target)
    assert "docs/plugin-testing.md" in (ROOT / "README.md").read_text(encoding="utf-8")
    assert "plugin-testing.md" in (ROOT / "docs/third-party-apps.md").read_text(
        encoding="utf-8"
    )
