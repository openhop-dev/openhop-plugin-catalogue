"""Per-PR failures must not suppress unrelated decisions or merge attempts."""

import json

import pytest
from test_policy_auto_merge import MergeAPI, setup_auto
from test_policy_orchestration import FakeAPI
from test_policy_prepare_failures import configure_prepare, http_error
from test_publishing_policy import p

assert p is not None


@pytest.mark.parametrize("approved", [True, False])
def test_ordinary_review_gate_survives_other_pr_errors(monkeypatch, tmp_path, approved):
    reader, app, output = configure_prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(reader, "pages", lambda _: [{"number": n} for n in (13, 14, 12)])
    reader.fail_next_pr = http_error()
    p.run("prepare")
    targets = output.read_text().removeprefix("targets=")
    assert [t["number"] for t in json.loads(targets)] == [14, 12]
    output.unlink()

    api = FakeAPI(manual=True)
    if not approved:
        api.reviews = []
    pr = api.pr

    def fetch(number):
        if number == 14:
            raise http_error(500)
        return pr(number)

    monkeypatch.setattr(api, "pr", fetch)
    monkeypatch.setattr(p, "API", lambda token=None: api if token is None else app)
    monkeypatch.setenv("TARGETS", targets)
    p.run("verify")
    receipts = output.read_text().removeprefix("receipts=")
    assert [r["number"] for r in json.loads(receipts)] == ([12] if approved else [])
    output.unlink()
    monkeypatch.setenv("RECEIPTS", receipts)
    p.run("finalize")
    assert app.checks[1]["conclusion"] == "failure"
    assert app.checks[2]["conclusion"] == ("success" if approved else "failure")
    assert output.read_text().strip() == "certified=[]"


@pytest.mark.parametrize("stage", ["deny", "confirm", "revoke", "identity"])
def test_finalize_keeps_only_confirmed_siblings(monkeypatch, tmp_path, capsys, stage):
    reader, app, output = configure_prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(reader, "pages", lambda _: [{"number": n} for n in (12, 13, 14)])
    p.run("prepare")
    targets = json.loads(output.read_text().removeprefix("targets="))
    output.unlink()
    receipts = [
        {"number": t["number"], "head": t["head"], "base": t["base"], "certified": True}
        for t in targets if stage != "deny" or t["number"] != 13
    ]
    monkeypatch.setenv("TARGETS", json.dumps(targets))
    monkeypatch.setenv("RECEIPTS", json.dumps(receipts))
    repo = app.repo
    evaluations = []

    def evaluate(api, number, receipt):
        evaluations.append(number)
        if stage == "revoke" and number == 13 and evaluations.count(13) == 2:
            raise http_error()
        return receipt

    def fail_middle(path, method="GET", data=None):
        if path == "/check-runs/2":
            if stage == "identity":
                app.checks[2]["head_sha"] = "f" * 40
            if method == "PATCH" and data and data["conclusion"] == "failure":
                if stage in ("deny", "revoke"):
                    raise http_error()
            if stage == "confirm" and method == "GET" and app.checks[2].get("conclusion") == "success":
                # Lost first read after a successful write. Revocation can still work.
                monkeypatch.setattr(app, "repo", repo)
                raise http_error()
        return repo(path, method, data)

    monkeypatch.setattr(p, "evaluate", evaluate)
    monkeypatch.setattr(app, "repo", fail_middle)
    p.run("finalize")
    assert json.loads(output.read_text().removeprefix("certified=")) == [receipts[0], receipts[-1]]
    assert all(app.checks[i]["conclusion"] == "success" for i in (1, 3))
    assert evaluations.count(12) == evaluations.count(14) == 2
    if stage == "confirm":
        assert app.checks[2]["conclusion"] == "failure"
    if stage == "identity":
        assert not any(m == "PATCH" and i == 2 for m, i, _ in app.writes)
    captured = capsys.readouterr()
    assert "pr=13" in captured.err and "check_id=2" in captured.err
    assert "untrusted-secret-marker" not in captured.out + captured.err


def test_auto_reports_error_only_after_attempting_other_certified_prs(monkeypatch, capsys):
    receipt, target = setup_auto(monkeypatch)
    api = MergeAPI()
    monkeypatch.setattr(p, "API", lambda: api)
    first = dict(target, number=13, check_id=2, head="e" * 40)
    manual = dict(target, number=14, check_id=3, head="f" * 40)
    monkeypatch.setenv("TARGETS", json.dumps([first, manual, dict(target, number=15)]))
    monkeypatch.setenv("RECEIPTS", json.dumps([dict(receipt, number=13, head=first["head"]), receipt]))
    repo = api.repo
    reads = []
    error = http_error()

    def fail_first(path, **kwargs):
        if path == "/check-runs/2":
            reads.append(path)
            raise error
        return repo(path, **kwargs)

    monkeypatch.setattr(api, "repo", fail_first)
    with pytest.raises(type(error)) as raised:
        p.run("auto")
    assert raised.value is error
    assert reads == ["/check-runs/2"]
    assert api.writes == [("/pulls/15/merge", {"sha": "a" * 40, "merge_method": "squash"})]
    captured = capsys.readouterr()
    assert "pr=13" in captured.err and "check_id=2" in captured.err
    assert "untrusted-secret-marker" not in captured.out + captured.err
