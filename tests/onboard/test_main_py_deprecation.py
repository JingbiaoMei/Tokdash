"""`python3 main.py` is deprecated: a one-line notice on stderr, otherwise `-m tokdash serve`.

main.py has always put `serve` in front of its arguments, so the replacement it
names -- `python -m tokdash serve <same flags>` -- must behave identically for
every form main.py accepts: the same serve() call, the same stdout byte for byte,
the same exit code, and the same stderr once the notice and the program name are
set aside. A bare `python -m tokdash` is NOT the replacement: it starts nothing.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

import tokdash.cli as cli

REPO = Path(__file__).resolve().parents[2]
MAIN_PY = REPO / "main.py"
OLD_PROG = "python3 main.py"


@pytest.fixture(scope="module")
def main_py():
    spec = importlib.util.spec_from_file_location("tokdash_source_main", MAIN_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def served(monkeypatch):
    """Record every serve() call and run the real one with uvicorn stubbed out.

    The real serve() runs so its startup lines reach stdout: the comparison then
    covers what a user actually sees, not just the parsed arguments.
    """
    calls = []
    real_serve = cli.serve

    def recording_serve(*args, **kwargs):
        calls.append((args, kwargs))
        return real_serve(*args, **kwargs)

    monkeypatch.setattr(cli, "serve", recording_serve)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_has_display", lambda: False)
    # serve() starts these as process-wide daemons; mark them running so no test
    # leaves a real thread behind (same guard as test_cli_serve.py).
    monkeypatch.setattr(cli, "_DB_WATCH_THREAD_STARTED", True)
    monkeypatch.setattr(cli, "_QUOTA_POLL_THREAD_STARTED", True)
    for name in (
        "TOKDASH_PORT",
        "TOKDASH_HOST",
        "TOKDASH_LOG_LEVEL",
        "TOKDASH_ACCESS_TOKEN",
        "TOKDASH_ACCESS_TOKEN_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    # main() puts the checkout's src/ on sys.path; keep that out of later tests.
    monkeypatch.setattr(sys, "path", list(sys.path))
    return calls


def _run(entry, argv, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc:
        entry()
    out, err = capsys.readouterr()
    return exc.value.code, out, err


def _split_notice(err: str, notice: str) -> str:
    first, sep, rest = err.partition("\n")
    assert first == notice and sep, f"stderr must open with the notice, got {err!r}"
    assert notice not in rest, "the notice is printed once"
    return rest


ACCEPTED = [
    pytest.param([], id="no-args"),
    pytest.param(["--bind", "0.0.0.0", "--port", "56001"], id="bind-port"),
    pytest.param(["--host", "::", "--port", "56002", "--no-open", "--log-level", "warning"], id="host-alias"),
    pytest.param(["--no-open", "--dev-fixture", "dense", "--dev-seed", "17"], id="dev-fixture"),
    pytest.param(["--version"], id="version"),
    pytest.param(["--help"], id="help"),
]

REJECTED = [
    pytest.param(["--port", "0"], id="bad-port"),
    pytest.param(["--dev-seed", "17"], id="seed-without-fixture"),
    # main.py forces `serve`, so a verb lands in the db_action slot and is refused.
    # The replacement refuses `serve export` the same way.
    pytest.param(["export", "--json"], id="verb-export"),
    pytest.param(["serve"], id="verb-serve"),
]


@pytest.mark.parametrize("args", ACCEPTED + REJECTED)
def test_main_py_matches_module_serve(args, main_py, served, monkeypatch, capsys):
    old_code, old_out, old_err = _run(main_py.main, ["main.py", *args], monkeypatch, capsys)
    old_calls = list(served)
    served.clear()
    new_code, new_out, new_err = _run(cli.main, ["tokdash", "serve", *args], monkeypatch, capsys)

    assert old_code == new_code
    assert old_calls == served
    # Only argparse's usage/help/error lines name the program; nothing else differs.
    assert old_out.replace(OLD_PROG, "tokdash") == new_out
    assert _split_notice(old_err, main_py.DEPRECATION_NOTICE).replace(OLD_PROG, "tokdash") == new_err


@pytest.mark.parametrize("args", ACCEPTED[:4])
def test_accepted_forms_serve_once(args, main_py, served, monkeypatch, capsys):
    code, out, err = _run(main_py.main, ["main.py", *args], monkeypatch, capsys)
    assert code == 0 and len(served) == 1
    assert "Starting Tokdash" in out
    assert main_py.DEPRECATION_NOTICE not in out
    # The notice opens stderr once; whatever serve() itself warns about (a wildcard
    # bind with no access token, say) follows it and is compared against
    # `-m tokdash serve` in test_main_py_matches_module_serve.
    _split_notice(err, main_py.DEPRECATION_NOTICE)


@pytest.mark.parametrize("args", REJECTED)
def test_rejected_forms_keep_stdout_empty(args, main_py, served, monkeypatch, capsys):
    code, out, err = _run(main_py.main, ["main.py", *args], monkeypatch, capsys)
    assert code == 2 and served == []
    assert out == ""
    assert f"{OLD_PROG}: error:" in _split_notice(err, main_py.DEPRECATION_NOTICE)


def test_bare_module_is_not_the_replacement(served, monkeypatch, capsys):
    # Why the docs say `-m tokdash serve`: without the verb nothing is started,
    # where `python3 main.py` with no arguments starts the dashboard.
    code, out, _err = _run(cli.main, ["tokdash"], monkeypatch, capsys)
    assert code == 0 and served == []
    assert "nothing was started" in out


def test_notice_names_the_replacement(main_py):
    notice = main_py.DEPRECATION_NOTICE
    assert "\n" not in notice
    assert notice.isascii()  # a cp1252 console must print it as-is
    assert "PYTHONPATH=src python3 -m tokdash serve" in notice
    assert "`tokdash serve`" in notice


def test_notice_without_a_stderr_is_silent(main_py, monkeypatch, capsys):
    # pythonw on Windows runs with sys.stderr None; the notice must not crash the
    # launch or fall through to stdout.
    monkeypatch.setattr(sys, "stderr", None)
    main_py._warn_deprecated()
    assert capsys.readouterr().out == ""


def _child_env(tmp_path, *, pythonpath: bool) -> dict:
    env = dict(os.environ)
    env["TOKDASH_DATA_DIR"] = str(tmp_path / "data")
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONPATH", None)
    if pythonpath:
        env["PYTHONPATH"] = str(REPO / "src")
    return env


@pytest.mark.parametrize("args", [["--version"], ["--port", "0"]], ids=["version", "bad-port"])
def test_script_entry_against_module_entry(args, main_py, tmp_path):
    """The real interpreter entry points, end to end: `python main.py` needs no
    PYTHONPATH, prints the notice as its single first stderr line, and otherwise
    matches `PYTHONPATH=src python -m tokdash serve`."""
    run = dict(cwd=REPO, capture_output=True, text=True, encoding="utf-8", timeout=120)
    old = subprocess.run([sys.executable, str(MAIN_PY), *args], env=_child_env(tmp_path, pythonpath=False), **run)
    new = subprocess.run(
        [sys.executable, "-m", "tokdash", "serve", *args], env=_child_env(tmp_path, pythonpath=True), **run
    )

    assert old.returncode == new.returncode
    assert old.stdout == new.stdout
    rest = _split_notice(old.stderr, main_py.DEPRECATION_NOTICE)
    assert rest.replace(OLD_PROG, "tokdash") == new.stderr
    assert main_py.DEPRECATION_NOTICE not in new.stderr
