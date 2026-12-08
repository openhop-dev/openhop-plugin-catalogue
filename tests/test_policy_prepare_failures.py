"""Prepare owns every check it creates, including failed first readback."""
import copy
import json
import urllib.error
from email.message import Message

import pytest
from test_publishing_policy import fixtures, p

assert p is not None


def http_error():
    return urllib.error.HTTPError(
        "https://api.github.com/private?token=untrusted-secret-marker",
        403,
        "untrusted-secret-marker",
        Message(),
        None,
    )


class ReadAPI:
    def __init__(self):
        self.pull = fixtures()[2]
        self.fail_next_pr: BaseException | None = None

    def main(self):
        return "d" * 40

    def pages(self, path):
        assert path == f"/repos/{p.REPOSITORY}/pulls?state=open&base=main"
        return [{"number": 12}, {"number": 13}]

    def pr(self, number):
        if number == 13 and self.fail_next_pr:
            raise self.fail_next_pr
        pr = copy.deepcopy(self.pull)
        pr["number"] = number
        pr["head"]["sha"] = ("c" if number == 12 else "e") * 40
        return pr


class CheckAPI:
    def __init__(self):
        self.checks = {}
        self.writes = []
        self.fail_first_read: BaseException | None = None
        self.fail_next_post: BaseException | None = None

    def repo(self, path, method="GET", data: dict | None = None):
        if method == "POST":
            assert path == "/check-runs"
            assert data is not None
            if self.checks and self.fail_next_post:
                raise self.fail_next_post
            number = len(self.checks) + 1
            check = {
                "id": number,
                "app": {"id": p.POLICY_APP_ID, "slug": p.POLICY_APP_SLUG},
                **copy.deepcopy(data),
            }
            self.checks[number] = check
            self.writes.append((method, number, copy.deepcopy(data)))
            return copy.deepcopy(check)
        number = int(path.removeprefix("/check-runs/"))
        if method == "GET" and self.fail_first_read:
            error, self.fail_first_read = self.fail_first_read, None
            raise error
        if method == "PATCH":
            assert data is not None
            self.writes.append((method, number, copy.deepcopy(data)))
            self.checks[number].update(copy.deepcopy(data))
        return copy.deepcopy(self.checks[number])


def configure_prepare(monkeypatch, tmp_path):
    reader, app = ReadAPI(), CheckAPI()
    monkeypatch.setattr(p, "API", lambda token=None: reader if token is None else app)
    monkeypatch.setenv("GITHUB_REPOSITORY", p.REPOSITORY)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("POLICY_CODE_SHA", reader.main())
    monkeypatch.setenv("POLICY_TOKEN", "synthetic-policy-token")
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    return reader, app, output


def test_first_readback_failure_does_not_orphan_created_check(monkeypatch, tmp_path):
    _, app, output = configure_prepare(monkeypatch, tmp_path)
    original = app.fail_first_read = http_error()

    with pytest.raises(urllib.error.HTTPError) as raised:
        p.run("prepare")

    assert raised.value is original
    assert app.checks[1]["status"] == "completed"
    assert app.checks[1]["conclusion"] == "failure"
    assert [method for method, _, _ in app.writes] == ["POST", "PATCH"]
    assert not output.exists()


@pytest.mark.parametrize("bad_id", [None, True, 0, -1, "untrusted-secret-marker"])
def test_unusable_created_check_id_is_rejected(monkeypatch, tmp_path, bad_id):
    _, app, _ = configure_prepare(monkeypatch, tmp_path)
    original = app.repo

    def malformed(path, method="GET", data=None):
        if method == "GET":
            return copy.deepcopy(app.checks[1])
        result = original(path, method, data)
        result["id"] = bad_id
        return result

    monkeypatch.setattr(app, "repo", malformed)
    with pytest.raises(p.PolicyError, match="^invalid check ID$"):
        p.create_pending(app, fixtures()[2], "d" * 40)


@pytest.mark.parametrize("stage", ["next_pr", "next_post", "output"])
def test_later_prepare_failure_fails_all_known_checks(monkeypatch, tmp_path, stage):
    reader, app, output = configure_prepare(monkeypatch, tmp_path)
    original = http_error()
    if stage == "next_pr":
        reader.fail_next_pr = original
    elif stage == "next_post":
        app.fail_next_post = original
    else:
        def fail_output(*_):
            raise original
        monkeypatch.setattr(p, "output", fail_output)

    with pytest.raises(urllib.error.HTTPError) as raised:
        p.run("prepare")

    assert raised.value is original
    assert len(app.checks) == (2 if stage == "output" else 1)
    assert all(c["status"] == "completed" and c["conclusion"] == "failure"
               for c in app.checks.values())
    assert all(data["conclusion"] == "failure"
               for method, _, data in app.writes if method == "PATCH")
    assert not output.exists()


def test_normal_prepare_emits_exact_pending_targets(monkeypatch, tmp_path):
    _, app, output = configure_prepare(monkeypatch, tmp_path)
    p.run("prepare")
    targets = json.loads(output.read_text().removeprefix("targets="))
    assert [(t["number"], t["check_id"]) for t in targets] == [(12, 1), (13, 2)]
    assert all(t["base"] == "d" * 40 for t in targets)
    assert [m for m, _, _ in app.writes] == ["POST", "POST"]
    assert all(c["status"] == "in_progress" for c in app.checks.values())


@pytest.mark.parametrize("wrong_identity", [
    {"app": {"id": 15368, "slug": p.POLICY_APP_SLUG}},
    {"app": {"id": p.POLICY_APP_ID, "slug": "untrusted-secret-marker"}},
    {"name": "untrusted-secret-marker"},
    {"head_sha": "f" * 40},
    {"external_id": "untrusted-secret-marker"},
])
def test_prepare_cleanup_never_modifies_a_wrong_identity(
    monkeypatch, tmp_path, capsys, wrong_identity
):
    _, app, output = configure_prepare(monkeypatch, tmp_path)
    original = app.repo

    def wrong(path, method="GET", data=None):
        result = original(path, method, data)
        if method == "GET":
            result.update(copy.deepcopy(wrong_identity))
        return result

    monkeypatch.setattr(app, "repo", wrong)
    with pytest.raises(p.PolicyError):
        p.run("prepare")
    assert [m for m, _, _ in app.writes] == ["POST"]
    assert not output.exists()
    captured = capsys.readouterr()
    assert "Prepare cleanup failed: pr=12 check_id=1 (PolicyError)" in captured.err
    assert "untrusted-secret-marker" not in captured.out + captured.err


def test_cleanup_failure_does_not_mask_original_or_abandon_other_checks(
    monkeypatch, tmp_path, capsys
):
    _, app, output = configure_prepare(monkeypatch, tmp_path)
    original = http_error()
    failed_output = False
    repo = app.repo

    def fail_output(*_):
        nonlocal failed_output
        failed_output = True
        raise original

    def cleanup_outage(path, method="GET", data=None):
        if failed_output and path == "/check-runs/1":
            raise OSError("untrusted-secret-marker")
        return repo(path, method, data)

    monkeypatch.setattr(p, "output", fail_output)
    monkeypatch.setattr(app, "repo", cleanup_outage)
    with pytest.raises(urllib.error.HTTPError) as raised:
        p.run("prepare")
    assert raised.value is original
    assert app.checks[1]["status"] == "in_progress"  # API outage: no false guarantee.
    assert app.checks[2]["status"] == "completed"
    assert app.checks[2]["conclusion"] == "failure"
    assert [number for method, number, _ in app.writes if method == "PATCH"] == [2]
    assert not output.exists()
    captured = capsys.readouterr()
    assert "Prepare cleanup failed: pr=12 check_id=1 (OSError)" in captured.err
    assert "untrusted-secret-marker" not in captured.out + captured.err


def test_unknown_post_outcome_is_not_retried_or_guessed(monkeypatch, tmp_path):
    _, app, output = configure_prepare(monkeypatch, tmp_path)
    original = http_error()
    repo = app.repo

    def lost_response(path, method="GET", data=None):
        result = repo(path, method, data)
        if method == "POST" and len(app.checks) == 2:
            raise original  # Provider accepted it, but never returned a usable ID.
        return result

    monkeypatch.setattr(app, "repo", lost_response)
    with pytest.raises(urllib.error.HTTPError) as raised:
        p.run("prepare")
    assert raised.value is original
    assert [m for m, _, _ in app.writes] == ["POST", "POST", "PATCH"]
    assert app.checks[1]["conclusion"] == "failure"
    assert app.checks[2]["status"] == "in_progress"
    assert not output.exists()


def test_cli_preserves_failure_and_does_not_echo_exception_payload(
    monkeypatch, tmp_path, capsys
):
    _, app, _ = configure_prepare(monkeypatch, tmp_path)
    app.fail_first_read = http_error()
    monkeypatch.setattr(p.sys, "argv", ["publishing_policy.py", "prepare"])
    assert p.main() == 1
    assert app.checks[1]["conclusion"] == "failure"
    captured = capsys.readouterr()
    assert "Publishing policy failed closed (HTTPError)." in captured.err
    assert "untrusted-secret-marker" not in captured.out + captured.err
