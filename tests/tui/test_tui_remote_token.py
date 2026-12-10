"""tokdash.tui.remote sends the service's access token as a bearer header, and nowhere else.

Fake openers only, as in test_tui_remote.py: no socket is opened.
"""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

import pytest

from tokdash import __version__, access_auth
from tokdash.tui import remote

TOKEN = "s3cret-token-for-tests-0123456789"
SVC = remote.RemoteService(base="http://127.0.0.1:55999", version=__version__)


class _Response:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __iter__(self):
        return iter(self._payload.splitlines(keepends=True))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Opener:
    def __init__(self, result):
        self.result = result
        self.targets: list[object] = []

    def open(self, target, timeout=None):
        self.targets.append(target)
        if isinstance(self.result, Exception):
            raise self.result
        return _Response(self.result if isinstance(self.result, bytes) else json.dumps(self.result).encode())


def _install(monkeypatch, result) -> _Opener:
    opener = _Opener(result)
    monkeypatch.setattr(remote, "_get_opener", lambda: opener)
    return opener


@pytest.fixture(autouse=True)
def _token_state(monkeypatch):
    monkeypatch.setattr(remote, "_ACCESS_TOKEN", remote._UNSET)


def _url_and_auth(target):
    if isinstance(target, urllib.request.Request):
        return target.full_url, target.get_header("Authorization")
    return target, None


def test_no_token_sends_a_bare_url(monkeypatch):
    opener = _install(monkeypatch, {"total_tokens": 1})
    remote.set_access_token(None)
    remote.remote_get(SVC, "/api/usage", {"period": "today"})
    assert opener.targets == ["http://127.0.0.1:55999/api/usage?period=today"]


def test_every_request_carries_the_bearer_header(monkeypatch):
    remote.set_access_token(TOKEN)
    opener = _install(monkeypatch, {"total_tokens": 1})
    remote.remote_get(SVC, "/api/usage", {"period": "today"})
    url, auth = _url_and_auth(opener.targets[0])
    assert url == "http://127.0.0.1:55999/api/usage?period=today"
    assert auth == f"Bearer {TOKEN}"
    assert TOKEN not in url  # header only, never the URL

    monkeypatch.delenv(remote.KILL_SWITCH_ENV, raising=False)
    monkeypatch.setattr(remote, "read_manifest", lambda: {"bind": "192.168.1.5", "port": 55999})
    probe = _install(monkeypatch, {"status": "ok", "service": "tokdash", "version": __version__})
    assert remote.probe_service() is not None
    assert _url_and_auth(probe.targets[0]) == ("http://192.168.1.5:55999/health", f"Bearer {TOKEN}")

    events = _install(monkeypatch, b'data: {"state": "ready"}\n')
    assert remote.remote_sse(SVC, "/api/output-speed/jobs/j/events", lambda _status: None) == 1
    assert _url_and_auth(events.targets[0])[1] == f"Bearer {TOKEN}"


def test_without_an_explicit_token_the_environment_is_read(monkeypatch):
    monkeypatch.setenv(access_auth.TOKEN_ENV, TOKEN)
    opener = _install(monkeypatch, {"total_tokens": 1})
    remote.remote_get(SVC, "/api/usage")
    assert _url_and_auth(opener.targets[0])[1] == f"Bearer {TOKEN}"
    # A broken setting is not this module's to report; it just sends nothing.
    monkeypatch.setenv(access_auth.TOKEN_ENV, "short")
    opener = _install(monkeypatch, {"total_tokens": 1})
    remote.remote_get(SVC, "/api/usage")
    assert opener.targets == ["http://127.0.0.1:55999/api/usage"]


@pytest.mark.parametrize("code", [401, 429])
def test_a_refusal_from_the_gate_falls_back_in_process(monkeypatch, code):
    body = json.dumps({"error": "access_token_required"}).encode()
    _install(monkeypatch, urllib.error.HTTPError("http://x/y", code, "no", {}, io.BytesIO(body)))
    with pytest.raises(remote.ServiceGone, match="access token"):
        remote.remote_get(SVC, "/api/usage")


def test_a_probe_the_gate_refuses_finds_no_service(monkeypatch):
    monkeypatch.delenv(remote.KILL_SWITCH_ENV, raising=False)
    monkeypatch.setattr(remote, "read_manifest", lambda: None)
    _install(monkeypatch, urllib.error.HTTPError("http://x/health", 401, "no", {}, io.BytesIO(b"{}")))
    assert remote.probe_service() is None
