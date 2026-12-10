"""The companion's one write (Server update) and its connection-problem classes.

`COMPANION_API.md` makes a deliberate, narrow exception to the companion being read-only:
Settings -> Server update drives the dashboard's click-to-update API for exactly one
configured server. This file pins that exception from both ends:

* The server side, through the real ASGI app with **native-client-shaped** requests
  (no ``Origin``, an explicit ``Cookie`` header): the local plane takes the per-process
  token, the remote plane takes the pairing session plus CSRF header, inspection never
  writes anything, a start while another update runs attaches to it, and the
  ``client`` label only names the job's trigger. No server guarantee is loosened for
  the companion; these tests prove it uses the chains that already exist.
* The contract layer: the shared fixtures are checked against the payloads the server
  code builds, and the documented state rules are transcribed here and run against
  ``expected/server-update.json`` and ``expected/connection-problems.json`` - the same
  files both native suites assert - so a doc, fixture or expected-file edit that drifts
  fails here before it diverges in two app codebases.

Every test is offline and sandboxed: ``TOKDASH_DATA_DIR`` is a tmp dir and nothing here
starts systemd, pip or the updater (``systemd-run`` is faked).
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("fastapi")

import tokdash.api as api
from tokdash.onboard import update_auth, update_control, update_jobs, updatecheck

ROOT = Path(__file__).resolve().parents[2] / "companion" / "contract"
FIX = ROOT / "fixtures"
EXP = ROOT / "expected"

HOST = "127.0.0.1:55423"
TAILNET_HOST = "wsl.tail76535.ts.net"
TAILNET_ORIGIN = "https://wsl.tail76535.ts.net"


def fx(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def ex(name: str) -> dict:
    return json.loads((EXP / name).read_text(encoding="utf-8"))


# --- sandbox -----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKDASH_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TOKDASH_UPDATE_ORIGIN", raising=False)
    monkeypatch.delenv("TOKDASH_TAILNET_WRITES", raising=False)
    yield tmp_path


@pytest.fixture()
def loopback_app():
    api.app.state.bind = "127.0.0.1"
    api.app.state.port = 55423
    yield
    api.app.state.bind = None
    api.app.state.port = None


@pytest.fixture()
def eligible(monkeypatch):
    """Eligibility and the launch, faked at their seams: what is under test is the API
    wiring and the journal, not systemd. Returns the argv list of every launch."""
    monkeypatch.setattr(
        update_control.update_eligibility, "check_eligibility",
        lambda man=None: {"eligible": True, "reason": None, "manual_command": "tokdash update",
                          "method": "pipx"},
    )
    monkeypatch.setattr(
        update_control.manifest, "read_manifest",
        lambda: {"python_path": "/opt/tokdash/venv/bin/python",
                 "service": {"type": "systemd-user", "name": "tokdash", "marker": "m"}},
    )
    monkeypatch.setattr(updatecheck, "is_enabled", lambda: True)
    monkeypatch.setattr(updatecheck, "check", lambda v, **k: {
        "current": v, "latest": "9.9.9", "update_available": True, "error": None, "cached": False,
    })
    monkeypatch.setattr(update_control.shutil, "which", lambda name: "/usr/bin/systemd-run")
    launches = []

    def fake_run(cmd, **kwargs):
        launches.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(update_control.subprocess, "run", fake_run)
    return launches


def _client():
    from fastapi.testclient import TestClient

    return TestClient(api.app, raise_server_exceptions=False)


def _native(host: str = HOST, **extra) -> dict:
    """Headers a native companion sends: a Host, never an Origin or a Referer."""
    headers = {"host": host}
    headers.update({k.replace("_", "-"): v for k, v in extra.items()})
    return headers


def _state_files(data_dir: Path) -> dict:
    return {
        p.relative_to(data_dir).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
        for p in data_dir.rglob("*") if p.is_file()
    }


# --- fixtures match what the server builds ---------------------------------------------


CAPABILITY_FIXTURES = sorted(p.name for p in FIX.glob("update-capability-*.json"))


def _server_capability_keys() -> set:
    payload = update_control.capability("2.7.8")
    # The API adds the write plane and the session verdict on top of the control payload.
    return set(payload) | {"plane", "enrolled"}


def _public_job_keys(data_dir) -> set:
    job, _ = update_jobs.create_job(
        to_version="9.9.9", from_version="2.7.8", trigger="companion", install_argv=[],
        service_type=None, service_name=None, service_marker=None, python_path="",
    )
    return set(update_jobs.public_view(job))


def _jobs_in(payload: dict):
    for key in ("job", "latest_job"):
        if isinstance(payload.get(key), dict):
            yield payload[key]


def test_capability_fixtures_have_the_servers_shape():
    keys = _server_capability_keys()
    assert CAPABILITY_FIXTURES, "no capability fixtures found"
    for name in CAPABILITY_FIXTURES:
        payload = fx(name)
        want = keys - {"plane"} if name == "update-capability-legacy.json" else keys
        assert set(payload) == want, f"{name}: {sorted(set(payload) ^ want)}"
        assert payload["manual_command"] == "tokdash update", name


def test_job_fixtures_have_the_public_view_shape(data_dir):
    keys = _public_job_keys(data_dir)
    names = sorted(p.name for p in FIX.glob("update-*.json"))
    seen = 0
    for name in names:
        for job in _jobs_in(fx(name)):
            seen += 1
            assert set(job) == keys, f"{name}: {sorted(set(job) ^ keys)}"
            assert job["phase"] in update_jobs.PHASES, name
            assert job["terminal"] == (job["phase"] in update_jobs.TERMINAL_PHASES), name
            assert job["trigger"] in {"cli", "dashboard", "companion"}, name
    assert seen >= 8


def test_start_and_enroll_fixtures_use_only_documented_keys():
    for name in ("update-start-accepted.json", "update-start-attached.json"):
        assert set(fx(name)) == {"job", "attached"}, name
    assert set(fx("update-start-stale-target.json")) == {"detail"}
    assert set(fx("update-start-ineligible.json")) == {"detail", "manual_command"}
    assert set(fx("update-enroll.json")) == {"csrf", "expires_at"}


def test_ineligible_fixture_reason_is_a_real_server_reason():
    # No manifest in the sandbox: the server's own first refusal.
    assert update_control.capability("2.7.8")["reason"] == fx("update-capability-ineligible.json")["reason"]
    status, body = update_control.start_update("9.9.9", current_version="2.7.8")
    assert status == 403
    assert body == fx("update-start-ineligible.json")


def test_stale_target_fixture_is_the_servers_wording(eligible):
    status, body = update_control.start_update("2.7.9", current_version="2.7.8")
    assert status == 400
    assert body["detail"] == "Target v2.7.9 is not the available release (v9.9.9)."
    # The fixture is the same sentence for a different release.
    assert fx("update-start-stale-target.json")["detail"] == "Target v2.7.9 is not the available release (v2.8.0)."


# --- local plane: a native client is a local process ------------------------------------


def test_inspection_is_read_only(loopback_app, data_dir):
    client = _client()
    # The daemon mints its instance id on first start; that is startup, not inspection.
    assert client.get("/health", headers=_native()).status_code == 200
    before = _state_files(data_dir)
    for _ in range(2):
        for path in ("/health", "/api/update/capability"):
            assert client.get(path, headers=_native()).status_code == 200, path
    after = _state_files(data_dir)
    assert after == before, "inspection must not write anything under the data dir"


def test_native_local_client_gets_the_local_plane_and_token(loopback_app):
    client = _client()
    cap = client.get("/api/update/capability", headers=_native())
    assert cap.status_code == 200
    assert cap.json()["plane"] == "local"
    tok = client.get("/api/csrf-token", headers=_native())
    assert tok.status_code == 200
    assert tok.json()["token"] == api._CSRF_TOKEN


def test_native_local_start_needs_the_token(loopback_app, eligible):
    client = _client()
    body = {"version": "9.9.9", "client": "companion"}
    r = client.post("/api/update/start", json=body, headers=_native())
    assert r.status_code == 403 and "manual_command" not in r.json(), "the write gate, not the handler"
    assert eligible == [], "nothing launched without the token"
    r = client.post("/api/update/start", json=body,
                    headers=_native(x_tokdash_token=api._CSRF_TOKEN))
    assert r.status_code == 202, r.text
    job = r.json()["job"]
    assert r.json()["attached"] is False
    assert job["trigger"] == "companion"
    assert len(eligible) == 1 and eligible[0][0] == "systemd-run"


@pytest.mark.parametrize("label, trigger", [
    ("companion", "companion"),
    ("Companion", "companion"),
    (None, "dashboard"),
    ("dashboard", "dashboard"),
    ("cli", "dashboard"),
    ("; rm -rf /", "dashboard"),
])
def test_client_label_only_names_the_trigger(loopback_app, eligible, label, trigger):
    body = {"version": "9.9.9"}
    if label is not None:
        body["client"] = label
    r = _client().post("/api/update/start", json=body,
                       headers=_native(x_tokdash_token=api._CSRF_TOKEN))
    assert r.status_code == 202, r.text
    assert r.json()["job"]["trigger"] == trigger
    # The launch is the same fixed helper whatever the label said.
    assert eligible[-1][-1] == r.json()["job"]["id"]


def test_companion_start_attaches_to_a_running_cli_update(loopback_app, eligible):
    # A `tokdash update` in a terminal holds the job; the companion's click joins it.
    live, created = update_jobs.create_job(
        to_version="9.9.9", from_version="2.7.8", trigger="cli", install_argv=["pipx", "upgrade", "tokdash"],
        service_type="systemd-user", service_name="tokdash", service_marker="m",
        python_path="/opt/tokdash/venv/bin/python",
    )
    assert created
    update_jobs.set_phase(live["id"], "installing")
    r = _client().post("/api/update/start", json={"version": "9.9.9", "client": "companion"},
                       headers=_native(x_tokdash_token=api._CSRF_TOKEN))
    assert r.status_code == 200, r.text
    assert r.json()["attached"] is True
    assert r.json()["job"]["id"] == live["id"]
    assert r.json()["job"]["trigger"] == "cli"
    assert eligible == [], "attaching never launches a second updater"
    # ...and the live job is what capability shows the next inspection.
    cap = _client().get("/api/update/capability", headers=_native()).json()
    assert cap["latest_job"]["id"] == live["id"] and cap["latest_job"]["terminal"] is False


def test_native_status_poll_reads_the_job(loopback_app, eligible):
    client = _client()
    r = client.post("/api/update/start", json={"version": "9.9.9", "client": "companion"},
                    headers=_native(x_tokdash_token=api._CSRF_TOKEN))
    job_id = r.json()["job"]["id"]
    s = client.get(f"/api/update/status?job={job_id}", headers=_native())
    assert s.status_code == 200
    assert s.json()["job"]["id"] == job_id


def test_signed_in_serve_device_is_local_without_an_origin(loopback_app):
    # A companion reaching the daemon through Tailscale Serve from a signed-in user's
    # device: Serve adds the identity header; the native client sends no Origin.
    headers = _native(TAILNET_HOST, tailscale_user_login="owner@example.com")
    client = _client()
    assert client.get("/api/update/capability", headers=headers).json()["plane"] == "local"
    assert client.get("/api/csrf-token", headers=headers).status_code == 200


def test_tagged_serve_device_without_an_origin_pin_is_refused(loopback_app):
    # No identity header and no pinned origin: capability 403 -> the companion's
    # not_allowed state with the `tokdash update` guidance.
    client = _client()
    headers = _native(TAILNET_HOST)
    assert client.get("/api/update/capability", headers=headers).status_code == 403
    assert client.get("/api/csrf-token", headers=headers).status_code == 403
    r = client.post("/api/update/start", json={"version": "9.9.9", "client": "companion"}, headers=headers)
    assert r.status_code == 403


def test_wide_bind_gives_a_native_client_nothing(eligible):
    api.app.state.bind = "0.0.0.0"
    api.app.state.port = 55423
    try:
        client = _client()
        assert client.get("/api/csrf-token", headers=_native()).status_code == 403
        r = client.post("/api/update/start", json={"version": "9.9.9", "client": "companion"},
                        headers=_native(x_tokdash_token=api._CSRF_TOKEN))
        assert r.status_code == 403
        assert eligible == []
    finally:
        api.app.state.bind = None
        api.app.state.port = None


# --- remote plane: pairing, held in the app's memory ---------------------------------


def _enroll_native(client, headers):
    code = update_auth.create_pairing_code()
    r = client.post("/api/update/enroll", json={"code": code}, headers=headers)
    assert r.status_code == 200, r.text
    set_cookie = r.headers["set-cookie"]
    name, rest = set_cookie.split("=", 1)
    assert name == update_auth.SESSION_COOKIE
    return rest.split(";", 1)[0], r.json()["csrf"], set_cookie


def test_native_remote_plane_pairs_and_starts(loopback_app, eligible, monkeypatch):
    monkeypatch.setenv("TOKDASH_UPDATE_ORIGIN", TAILNET_ORIGIN)
    client = _client()
    headers = _native(TAILNET_HOST)  # a tagged device: no identity header, no Origin

    cap = client.get("/api/update/capability", headers=headers).json()
    assert cap["plane"] == "remote" and cap["enrolled"] is False

    token, csrf, set_cookie = _enroll_native(client, headers)
    lowered = set_cookie.lower()
    assert "secure" in lowered and "httponly" in lowered, "same cookie a browser gets"
    cookie = f"{update_auth.SESSION_COOKIE}={token}"

    cap = client.get("/api/update/capability", headers={**headers, "cookie": cookie}).json()
    assert cap["enrolled"] is True

    body = {"version": "9.9.9", "client": "companion"}
    # Cookie without the CSRF header: refused.
    r = client.post("/api/update/start", json=body, headers={**headers, "cookie": cookie})
    assert r.status_code == 403
    # CSRF header without the cookie: refused.
    r = client.post("/api/update/start", json=body, headers={**headers, update_auth.CSRF_HEADER: csrf})
    assert r.status_code == 403
    assert eligible == []
    # Both: admitted.
    r = client.post("/api/update/start", json=body,
                    headers={**headers, "cookie": cookie, update_auth.CSRF_HEADER: csrf})
    assert r.status_code == 202, r.text
    job_id = r.json()["job"]["id"]
    assert r.json()["job"]["trigger"] == "companion"

    # Status needs the session; the job id alone is not a credential.
    assert client.get(f"/api/update/status?job={job_id}", headers=headers).status_code == 403
    s = client.get(f"/api/update/status?job={job_id}", headers={**headers, "cookie": cookie})
    assert s.status_code == 200 and s.json()["job"]["id"] == job_id


def test_remote_plane_never_hands_a_native_client_the_local_token(loopback_app, monkeypatch):
    monkeypatch.setenv("TOKDASH_UPDATE_ORIGIN", TAILNET_ORIGIN)
    client = _client()
    headers = _native(TAILNET_HOST)
    token, _, _ = _enroll_native(client, headers)
    cookie = f"{update_auth.SESSION_COOKIE}={token}"
    # The session authorizes the update plane only: no write token, no other write.
    assert client.get("/api/csrf-token", headers={**headers, "cookie": cookie}).status_code == 403
    r = client.post("/api/update-check/consent", headers={**headers, "cookie": cookie})
    assert r.status_code == 403


def test_wrong_pairing_code_is_consumed(loopback_app, monkeypatch):
    monkeypatch.setenv("TOKDASH_UPDATE_ORIGIN", TAILNET_ORIGIN)
    client = _client()
    headers = _native(TAILNET_HOST)
    code = update_auth.create_pairing_code()
    assert client.post("/api/update/enroll", json={"code": "WRONGCODE"}, headers=headers).status_code == 403
    # The right code no longer works: a guess burns the code (the companion clears the field).
    assert client.post("/api/update/enroll", json={"code": code}, headers=headers).status_code == 403


def test_pairing_is_not_offered_to_a_local_client(loopback_app):
    r = _client().post("/api/update/enroll", json={"code": "X"},
                       headers=_native(x_tokdash_token=api._CSRF_TOKEN))
    assert r.status_code == 403


# --- the documented rules, transcribed ----------------------------------------------------
#
# `COMPANION_API.md` "Server update (the one write)" and "Connection problems". The native
# apps implement these in Swift and C#; this transcription runs them against the expected
# files so the doc, the fixtures and the pinned strings cannot drift apart.

LOOPBACK_HOSTS = {"localhost", "::1"}
STEPS = ("stopping", "backing_up", "installing", "starting")
STEP_LABELS = ("Stopping the service", "Backing up usage data", "Installing v{v}", "Restarting and verifying")
TRIGGER_TEXT = {"cli": "the terminal", "dashboard": "the dashboard", "companion": "another companion"}
OUTAGE = {"not_running", "unreachable", "timed_out", "starting", "malformed"}
MANUAL = "tokdash update"


def is_loopback_host(host: str) -> bool:
    host = (host or "").strip("[]").lower()
    return host in LOOPBACK_HOSTS or host.startswith("127.")


def plane_of(cap: dict, base_url: str) -> str:
    if cap.get("plane") in ("local", "remote"):
        return cap["plane"]
    return "local" if is_loopback_host(urlsplit(base_url).hostname or "") else "remote"


def steps_of(phase: str) -> list:
    phase = "starting" if phase == "ready" else phase
    if phase not in STEPS:
        return []
    i = STEPS.index(phase)
    return ["done" if k < i else "now" if k == i else "todo" for k in range(len(STEPS))]


def phase_text(job: dict) -> str:
    phase = "starting" if job["phase"] == "ready" else job["phase"]
    if phase in STEPS:
        return STEP_LABELS[STEPS.index(phase)].format(v=job["to_version"])
    return "Preparing the update"


def error_code(body: dict | None):
    if not isinstance(body, dict):
        return None
    for key in ("code", "error"):
        if isinstance(body.get(key), str):
            return body[key]
    detail = body.get("detail")
    if isinstance(detail, dict):
        for key in ("code", "error"):
            if isinstance(detail.get(key), str):
                return detail[key]
    return None


def view(state, *, headline=None, detail=None, note=None, action=None, manual=None, steps=(),
         plane=None, attached=None, restarting=None, status=None, code=None) -> dict:
    return {"state": state, "headline": headline, "detail": detail, "note": note, "action": action,
            "manual_command": manual, "steps": list(steps), "plane": plane, "attached": attached,
            "restarting": restarting, "status": status, "code": code}


def running(job: dict, label: str, *, attached: bool, outage: bool = False) -> dict:
    note = f"Joined an update started from {TRIGGER_TEXT.get(job.get('trigger'), 'the dashboard')}." if attached else None
    restarting = outage or job["phase"] in ("stopping", "starting", "ready")
    detail = f"{label} is restarting. Reconnecting…" if outage else phase_text(job)
    return view("running", headline=f"Updating {label} to v{job['to_version']}…", detail=detail, note=note,
                steps=steps_of(job["phase"]), attached=attached, restarting=restarting)


def offer(cap: dict, label: str, plane: str, *, paired: bool, base_url: str) -> dict:
    headline = f"{label} runs v{cap['current']}. v{cap['target']} is available."
    if plane == "remote" and not (paired and cap.get("enrolled")):
        if urlsplit(base_url).scheme != "https":
            # The server pairs only its https origin; a code never goes over plain http.
            return view("needs_pairing", headline=headline, plane=plane, manual=cap["manual_command"],
                        detail=f"Pairing needs {label}'s https address (its TOKDASH_UPDATE_ORIGIN): "
                               "a pairing code is never sent over plain http.")
        return view("needs_pairing", headline=headline, plane=plane,
                    detail=f"Run `tokdash update-enroll` on {label} and enter the code it prints.")
    job = cap.get("latest_job")
    note = None
    if job and job["phase"] == "failed" and job["to_version"] == cap["target"]:
        note = f"Last attempt failed ({job['failed_phase'] or 'failed'}): {job['message'] or ''}"
    return view("available", headline=headline, note=note, plane=plane,
                action=f"Update {label} to v{cap['target']}")


def inspect(case: dict, label: str) -> dict:
    status = case.get("capability_status")
    if status in (404, 405, 410, 501):
        return view("unsupported", headline=f"{label}'s Tokdash is too old to update from the companion.",
                    manual=MANUAL)
    if status == 403:
        return view("not_allowed",
                    headline=f"{label} only accepts updates from its own machine or a paired dashboard.",
                    manual=MANUAL)
    if status == 401:
        body = fx(case["capability_body"]) if case.get("capability_body") else None
        code = error_code(body)
        suffix = f"HTTP 401: {code}" if code else "HTTP 401"
        return view("unauthorized", headline=f"{label} refused the companion ({suffix}).", status=401, code=code)
    assert status is None, f"undocumented capability status {status}"
    cap = fx(case["capability"])
    plane = plane_of(cap, case["base_url"])
    job = cap.get("latest_job")
    if job and not job["terminal"]:
        return running(job, label, attached=True)
    if not cap["eligible"]:
        return view("ineligible", headline=f"{label} can't update itself from here.", detail=cap["reason"],
                    manual=cap["manual_command"])
    if cap.get("target") is None:
        if cap.get("update_check_enabled") is False:
            return view("checks_off",
                        headline=f"{label} runs v{cap['current']}. Update checks are off on this server.",
                        manual=cap["manual_command"])
        return view("up_to_date", headline=f"{label} is up to date (v{cap['current']}).")
    return offer(cap, label, plane, paired=bool(case.get("paired")), base_url=case["base_url"])


def start(case: dict, label: str) -> dict:
    status = case.get("status")
    body = fx(case["body"]) if case.get("body") else None
    if status is None:
        return view("recovering")
    if status in (200, 202) and body and body.get("job", {}).get("id"):
        return running(body["job"], label, attached=bool(body.get("attached")))
    if status == 400:
        return view("failed", headline=f"Update failed (request): {body['detail']}", manual=MANUAL)
    if status == 403 and body and body.get("manual_command"):
        return view("ineligible", headline=f"{label} can't update itself from here.", detail=body["detail"],
                    manual=body["manual_command"])
    if status == 403:
        if case["plane"] == "remote":
            return view("needs_pairing")
        return view("not_allowed",
                    headline=f"{label} only accepts updates from its own machine or a paired dashboard.",
                    manual=MANUAL)
    raise AssertionError(f"start case without a documented rule: {case['name']}")


def poll(case: dict, label: str, started: dict) -> dict:
    if case.get("failure"):
        cls = classify(case["failure"])
        assert cls in OUTAGE or case["failure"] in ("http_502", "http_504"), case["name"]
        return running(started, label, attached=False, outage=True)
    job = fx(case["body"])["job"]
    if job["phase"] == "succeeded":
        return view("succeeded", headline=f"{label} updated to v{job['result_version']}.")
    if job["phase"] == "failed":
        return view("failed", headline=f"Update failed ({job['failed_phase']}): {job['message']}",
                    manual=MANUAL)
    return running(job, label, attached=False)


def assert_matches(got: dict, expected: dict, where: str) -> None:
    for key, want in expected.items():
        if key == "detail_contains":
            text = " ".join(t for t in (got["detail"], got["note"]) if t)
            assert want in text, f"{where}: {want!r} not in {text!r}"
        else:
            assert got.get(key) == want, f"{where}: {key} = {got.get(key)!r}, want {want!r}"


def test_server_update_inspection_cases():
    doc = ex("server-update.json")
    label = doc["server_label"]
    names = []
    for case in doc["expected"]["inspect"]:
        names.append(case["name"])
        assert_matches(inspect(case, label), case["expected"], case["name"])
    assert len(names) == len(set(names))


def test_server_update_start_cases():
    doc = ex("server-update.json")
    for case in doc["expected"]["start"]:
        assert_matches(start(case, doc["server_label"]), case["expected"], case["name"])


def test_server_update_progress_cases():
    doc = ex("server-update.json")
    started = fx("update-start-accepted.json")["job"]
    for case in doc["expected"]["status"]:
        assert_matches(poll(case, doc["server_label"], started), case["expected"], case["name"])


def test_step_labels_mirror_the_dashboard():
    doc = ex("server-update.json")
    assert doc["expected"]["steps"]["labels"] == [s.format(v="2.7.9") for s in STEP_LABELS]
    html = (Path(api.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    for key, text in zip(("phaseStopping", "phaseBackup", "phaseInstall", "phaseVerify"), STEP_LABELS):
        assert f"{key}: '{text.replace('{v}', '{version}')}'" in html, key


def test_request_shapes_are_the_documented_ones():
    req = ex("server-update.json")["expected"]["requests"]
    assert req["inspect"] == ["GET /health", "GET /api/update/capability"]
    assert all(r.startswith("GET ") for r in req["inspect"]), "inspection never writes"
    assert req["start_body"] == {"version": "2.7.9", "client": "companion"}
    assert req["local_write_header"].lower() == "x-tokdash-token"
    assert req["remote_write_header"] == update_auth.CSRF_HEADER
    assert req["remote_cookie"] == update_auth.SESSION_COOKIE
    assert req["start_local"][-1] == req["start_remote"][-1] == "POST /api/update/start"


# Connection problems: the failure token -> class table, and the class -> banner table.

CLASS_OF = {
    "connection_refused": "not_running",
    "host_unreachable": "unreachable",
    "dns": "unreachable",
    "timeout": "timed_out",
    "tls": "tls",
    "http_401": "unauthorized",
    "http_403": "unauthorized",
    "http_503": "starting",
    "http_500": "server_error",
    "http_502": "server_error",
    "http_404": "incompatible",
    "malformed_json": "malformed",
    "html_page": "malformed",
}

BANNER = {
    "not_running": ("Not running", "Tokdash is not running",
                    "Nothing is listening at this address. Start Tokdash (run `tokdash serve`, or start its service), then retry."),
    "unreachable": ("Offline", "Can't reach this server",
                    "The host could not be found or reached. Check the address in Settings and your network or Tailscale connection."),
    "timed_out": ("Offline", "Tokdash is not reachable", "Start Tokdash, or check the server address in Settings."),
    "tls": ("Certificate error", "Secure connection failed",
            "The server's certificate isn't trusted, or this address needs https. Check the address in Settings."),
    "unauthorized": ("Not authorized", "Tokdash refused the companion",
                     "The server, or a proxy in front of it, answered {http}. It may need a sign-in or an access token the companion doesn't have."),
    "starting": ("Busy", "Tokdash is busy - retrying",
                 "Starting up or rebuilding its data; this can take a few minutes after an update. Last data shown below. Backing off automatically."),
    "server_error": ("Server error", "Tokdash returned an error", "The server answered HTTP {status}. Check its log, or restart it."),
    "incompatible": ("Incompatible", "This server doesn't match the companion",
                     "It answered HTTP {status} for an API the companion needs. Update Tokdash on the server (`tokdash update`), or check the address path."),
    "malformed": ("Bad response", "Unexpected response",
                  "The address answered, but not with Tokdash data. It may be a sign-in page or a different app."),
}
GATEWAY_BODY = "A proxy answered HTTP {status}: it couldn't reach Tokdash. Is Tokdash running on that machine?"
AMBER = {"starting", "restarting"}


def classify(failure: str) -> str:
    return CLASS_OF[failure]


def banner(failure: str, body: dict | None) -> dict:
    cls = classify(failure)
    status = int(failure.split("_")[1]) if failure.startswith("http_") else None
    connection, title, text = BANNER[cls]
    code = error_code(body)
    if cls == "unauthorized":
        text = text.format(http=f"HTTP {status} ({code})" if code else f"HTTP {status}")
    elif cls == "server_error" and status in (502, 504):
        text = GATEWAY_BODY.format(status=status)
    elif status is not None:
        text = text.format(status=status)
    return {"kind": cls, "status": status, "code": code, "connection": connection, "title": title, "body": text,
            "dot": "busy" if cls in AMBER else "err", "actions": [] if cls in AMBER else ["Retry", "Settings"]}


def test_connection_problem_cases():
    doc = ex("connection-problems.json")
    failures = [c["failure"] for c in doc["expected"]["cases"]]
    assert sorted(failures) == sorted(CLASS_OF), "every documented failure has exactly one case"
    for case in doc["expected"]["cases"]:
        body = fx(case["body"]) if case.get("body") else None
        got = banner(case["failure"], body)
        for key, want in case["expected"].items():
            if key == "body_contains":
                assert want in got["body"], f"{case['failure']}: {want!r} not in {got['body']!r}"
            else:
                assert got[key] == want, f"{case['failure']}: {key} = {got[key]!r}, want {want!r}"


def test_restarting_and_rebuilding_rows():
    doc = ex("connection-problems.json")
    restarting = doc["expected"]["restarting"]
    for failure in restarting["failures"]:
        cls = classify(failure)
        assert cls in OUTAGE or failure in ("http_502", "http_504"), failure
    exp = restarting["expected"]
    assert exp["kind"] == "restarting" and exp["dot"] == "busy" and exp["actions"] == []
    assert f"v{restarting['target']}" in "The server is installing v{t}. The companion reconnects automatically.".format(
        t=restarting["target"])
    rebuilding = doc["expected"]["rebuilding"]
    assert classify(rebuilding["failure"]) == "starting"
    assert rebuilding["expected"]["dot"] == "busy"


def test_existing_offline_and_busy_cases_still_hold():
    # The generic offline banner is the timed_out class; the busy banner is `starting`.
    offline = ex("offline.json")["expected"]
    assert offline["banner"]["title"] == BANNER["timed_out"][1]
    assert offline["banner"]["body_contains"] in BANNER["timed_out"][2]
    assert offline["connection"] == BANNER["timed_out"][0]
    busy = ex("busy.json")["expected"]
    assert busy["banner"]["title"] == BANNER["starting"][1]
    assert busy["banner"]["body_contains"] in BANNER["starting"][2]


def test_contract_documents_every_class_and_state():
    text = (ROOT / "COMPANION_API.md").read_text(encoding="utf-8")
    for cls in list(BANNER) + ["restarting", "wrong_service"]:
        assert f"`{cls}`" in text, cls
    for state in ("unsupported", "not_allowed", "unauthorized", "unavailable", "running", "ineligible",
                  "checks_off", "up_to_date", "needs_pairing", "available", "failed", "recovering",
                  "succeeded", "outcome_unknown"):
        assert f"`{state}`" in text, state
    assert "is a **read-only client**" in text and "exactly one" in text
