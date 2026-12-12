"""HTTP diagnostics identify API operations without exposing API payloads."""
import io
import urllib.error
from email.message import Message

import pytest
from test_publishing_policy import p

assert p is not None


@pytest.mark.parametrize("method,path,route,resource", [
    ("POST", f"/repos/{p.REPOSITORY}/check-runs?token=untrusted-secret-marker", "check-runs", "-"),
    ("GET", f"/repos/{p.REPOSITORY}/check-runs/123?token=untrusted-secret-marker", "check-runs", "123"),
    ("GET", f"/repos/{p.REPOSITORY}/pulls/78?token=untrusted-secret-marker", "pulls", "78"),
    ("GET", f"/repos/{p.REPOSITORY}/actions/runs/123", "actions", "-"),
    ("POST", "/graphql?token=untrusted-secret-marker", "graphql", "-"),
    ("GET", "/repos/untrusted-secret-marker/private/untrusted-secret-marker", "other", "-"),
])
@pytest.mark.parametrize("status", [403, 422, 500])
def test_http_failure_has_safe_request_context(
    monkeypatch, capsys, method, path, route, resource, status
):
    error = urllib.error.HTTPError(
        "https://api.github.com/untrusted-secret-marker?secret=untrusted-secret-marker",
        status,
        "untrusted-secret-marker",
        Message(),
        io.BytesIO(b"untrusted-secret-marker"),
    )
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            raise error

    monkeypatch.setattr(p.urllib.request, "build_opener", lambda *_: Opener())
    client = p.API("synthetic-secret-token")
    with pytest.raises(urllib.error.HTTPError) as raised:
        client.call(path, method=method, data={"secret": "untrusted-secret-marker"})
    assert raised.value is error
    assert len(calls) == 1  # No write or read replay on unknown API errors.
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"method={method} route={route} resource={resource} status={status}" in captured.err
    assert "untrusted-secret-marker" not in captured.err
    assert "synthetic-secret-token" not in captured.err
    assert "https://" not in captured.err


def test_diagnostics_bound_unrecognized_values(monkeypatch, capsys):
    error = urllib.error.HTTPError(
        "https://api.github.com/untrusted-secret-marker",
        "untrusted-secret-marker", "untrusted-secret-marker", Message(), None,
    )

    class Opener:
        def open(self, request, timeout):
            raise error

    monkeypatch.setattr(p.urllib.request, "build_opener", lambda *_: Opener())
    client = p.API("synthetic-secret-token")
    with pytest.raises(urllib.error.HTTPError):
        client.call(
            f"/repos/{p.REPOSITORY}/check-runs/" + "1" * 100,
            method="UNTRUSTEDMARKER",
        )
    captured = capsys.readouterr()
    assert "method=other route=check-runs resource=- status=0" in captured.err
    assert "untrusted-secret-marker" not in captured.err
    assert "UNTRUSTEDMARKER" not in captured.err
    assert len(captured.err) < 150


def test_successful_api_read_remains_quiet(monkeypatch, capsys):
    calls = []

    class Response(io.BytesIO):
        def __init__(self):
            payload = b'{"ok": true}'
            super().__init__(payload)
            self.headers = Message()
            self.headers["Content-Length"] = str(len(payload))

    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            return Response()

    monkeypatch.setattr(p.urllib.request, "build_opener", lambda *_: Opener())
    assert p.API("synthetic-secret-token").call("/graphql") == {"ok": True}
    assert len(calls) == 1
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
