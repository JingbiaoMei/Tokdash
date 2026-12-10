"""`tokdash serve` / `tui` / `report` and the opt-in access token."""
from __future__ import annotations

import os

import pytest

import tokdash.cli as cli
from tokdash import access_auth
from tokdash.tui import remote

TOKEN = "s3cret-token-for-tests-0123456789"


@pytest.fixture(autouse=True)
def quiet_serve(monkeypatch):
    """serve() with uvicorn, the browser and the background daemons stubbed out."""
    runs: list[object] = []
    monkeypatch.setattr(cli, "_DB_WATCH_THREAD_STARTED", True)
    monkeypatch.setattr(cli, "_QUOTA_POLL_THREAD_STARTED", True)
    monkeypatch.setattr(cli, "_has_display", lambda: False)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **k: runs.append(getattr(cli.app.state, "access_config", "unset")))
    monkeypatch.setenv("TOKDASH_NO_RETENTION_NOTICE", "1")
    yield runs
    cli.app.state.bind = None
    cli.app.state.port = None


@pytest.fixture()
def token_file(tmp_path):
    path = tmp_path / "access-token"
    path.write_text(TOKEN + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def test_wide_bind_without_a_token_warns_once(capsys, quiet_serve):
    cli.serve("0.0.0.0", 55423, "info", open_browser=False)
    err = capsys.readouterr().err
    warning = [line for line in err.splitlines() if "no access token" in line]
    assert len(warning) == 1
    assert "0.0.0.0" in warning[0] and "TOKDASH_ACCESS_TOKEN_FILE" in warning[0] and "--access-token-file" in warning[0]
    assert quiet_serve == [None]  # served, ungated, as before


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_bind_does_not_warn(capsys, host):
    cli.serve(host, 55423, "info", open_browser=False)
    captured = capsys.readouterr()
    assert "access token" not in captured.err and "🔒" not in captured.out


def test_a_token_file_turns_the_gate_on(capsys, quiet_serve, token_file):
    cli.serve("0.0.0.0", 55423, "info", open_browser=False, access_token_file=str(token_file))
    out, err = capsys.readouterr()
    assert f"🔒 Access token required from clients outside this machine (file {token_file})" in out
    assert "no access token" not in err
    assert TOKEN not in out and TOKEN not in err
    [config] = quiet_serve
    assert config.token == TOKEN and config.loopback_exempt is True
    assert not hasattr(cli.app.state, "access_config")  # restored after the run


def test_the_inline_variable_and_require_mode(capsys, quiet_serve, monkeypatch):
    monkeypatch.setenv(access_auth.TOKEN_ENV, TOKEN)
    monkeypatch.setenv(access_auth.LOOPBACK_ENV, "require")
    cli.serve("127.0.0.1", 55423, "info", open_browser=False)
    assert "required from every client (TOKDASH_ACCESS_TOKEN)" in capsys.readouterr().out
    assert quiet_serve[0].loopback_exempt is False


def test_a_token_that_cannot_be_read_stops_the_server(tmp_path, quiet_serve, monkeypatch):
    monkeypatch.setenv(access_auth.TOKEN_FILE_ENV, str(tmp_path / "missing"))
    with pytest.raises(SystemExit) as exc:
        cli.serve("0.0.0.0", 55423, "info", open_browser=False)
    assert "cannot read access token file" in str(exc.value)
    assert quiet_serve == []  # never served open
    assert not hasattr(cli.app.state, "access_config")


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX group/other permission bits; the check is POSIX-only")
def test_world_readable_file_is_flagged(capsys, token_file):
    token_file.chmod(0o644)
    cli.serve("127.0.0.1", 55423, "info", open_browser=False, access_token_file=str(token_file))
    assert "chmod 600" in capsys.readouterr().err


def test_the_cli_passes_the_flag_to_serve(monkeypatch, token_file):
    seen = {}
    monkeypatch.setattr(cli, "serve", lambda *a, **k: seen.update(k))
    assert cli.cli(["serve", "--access-token-file", str(token_file), "--no-open"]) == 0
    assert seen["access_token_file"] == str(token_file)


@pytest.mark.parametrize("verb", ["export", "db", "doctor"])
def test_other_verbs_reject_the_flag(verb, capsys, token_file):
    with pytest.raises(SystemExit) as exc:
        cli.cli([verb, "--access-token-file", str(token_file)])
    assert exc.value.code == 2
    assert "only supported by `serve`, `tui` and `report`" in capsys.readouterr().err


@pytest.mark.parametrize("verb", ["report", "tui"])
def test_tui_and_report_send_the_token(verb, monkeypatch, token_file):
    from tokdash.tui import app as tui_app, report

    seen = []
    monkeypatch.setattr(report, "run_report", lambda args: seen.append(remote._ACCESS_TOKEN) or 0)
    monkeypatch.setattr(tui_app, "run_tui", lambda args: seen.append(remote._ACCESS_TOKEN) or 0)
    monkeypatch.setattr(remote, "_ACCESS_TOKEN", remote._UNSET)
    assert cli.cli([verb, "--access-token-file", str(token_file)]) == 0
    assert seen == [TOKEN]
    monkeypatch.setenv(access_auth.TOKEN_ENV, "from-the-environment-0123456789")
    assert cli.cli([verb]) == 0
    assert seen[-1] == "from-the-environment-0123456789"
    monkeypatch.delenv(access_auth.TOKEN_ENV)
    assert cli.cli([verb]) == 0
    assert seen[-1] is None


def test_tui_refuses_an_unreadable_token_file(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.cli(["report", "--access-token-file", str(tmp_path / "missing")])
    assert exc.value.code == 2
    assert "cannot read access token file" in capsys.readouterr().err
