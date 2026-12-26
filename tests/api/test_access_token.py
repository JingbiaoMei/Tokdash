"""The opt-in access token: who must present it, how, and what it does not unlock.

Requests go through the real app (every middleware, the routing, the handlers) as raw
ASGI calls with a chosen client address, the way test_write_protection.py drives it:
TestClient cannot set the peer address per request, and it deadlocks on this repo's sync
handlers. Only async routes are allowed to answer 200 here.
"""
from __future__ import annotations

import asyncio
import hmac
import time
from http.cookies import SimpleCookie

import pytest

pytest.importorskip("fastapi")

import tokdash.api as api
from tokdash import access_auth

TOKEN = "s3cret-token-for-tests-0123456789"
OTHER = "a-different-token-abcdefghijklmn"
LAN = ("192.168.1.50", 50000)
LOOP = ("127.0.0.1", 50000)
LAN_HOST = "192.168.1.5:55423"
LOOP_HOST = "127.0.0.1:55423"


@pytest.fixture(autouse=True)
def _app_state(monkeypatch):
    """A wide bind by default (the case the token exists for), no serve()-resolved config,
    so the gate reads the environment, and no pause after a failed attempt."""
    had = hasattr(api.app.state, "access_config")
    previous = getattr(api.app.state, "access_config", None)
    if had:
        del api.app.state.access_config
    api.app.state.bind = "0.0.0.0"
    api.app.state.port = 55423
    monkeypatch.setattr(access_auth, "FAILURE_DELAY_SECONDS", 0)
    api._access_env_cache.clear()
    yield
    api.app.state.bind = None
    api.app.state.port = None
    api._access_env_cache.clear()
    if had:
        api.app.state.access_config = previous
    elif hasattr(api.app.state, "access_config"):
        del api.app.state.access_config


@pytest.fixture()
def gate(monkeypatch):
    monkeypatch.setenv(access_auth.TOKEN_ENV, TOKEN)


class Reply:
    def __init__(self, status, headers, body):
        self.status = status
        self.header_list = headers
        self.headers = {k: v for k, v in headers}
        self.body = body

    def json(self):
        import json

        return json.loads(self.body)

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    def cookies(self):
        return [v for k, v in self.header_list if k == "set-cookie"]


def call(method, path, headers=None, *, client=LAN, body=b"", query=b"", scheme="http",
         server=("192.168.1.5", 55423)):
    sent = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()],
        "client": client,
        "server": server,
        "scheme": scheme,
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(api.app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    data = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    headers_out = [(k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in start["headers"]]
    return Reply(start["status"], headers_out, data)


def remote(**extra):
    return {"host": LAN_HOST, **extra}


def bearer(token=TOKEN, **extra):
    return remote(authorization=f"Bearer {token}", **extra)


def login(token=TOKEN, *, headers=None, client=LAN):
    import json

    return call(
        "POST",
        "/api/access/login",
        {**remote(), "content-type": "application/json", **(headers or {})},
        client=client,
        body=json.dumps({"token": token}).encode(),
    )


def cookie_of(reply) -> str:
    jar = SimpleCookie()
    jar.load(reply.cookies()[0])
    return jar[access_auth.COOKIE_NAME].value


# --- unset: behaviour exactly as before -----------------------------------------------


def test_without_a_token_nothing_is_gated():
    assert call("GET", "/health", remote()).status == 200
    page = call("GET", "/", remote())
    assert page.status == 200 and "serverSettingsList" in page.text
    # The write gate is untouched: a wide bind still refuses writes with its own 403.
    assert call("PUT", "/api/pricing-db", remote(**{"content-type": "application/json"})).status == 403
    # The sign-in routes are inert: there is nothing to sign in to, so no cookie.
    reply = login()
    assert reply.status == 403 and not reply.cookies()


def test_without_a_token_status_says_so():
    assert call("GET", "/api/access/status", remote()).json() == {"required": False, "method": "off"}


# --- who must authenticate ---------------------------------------------------------------


def test_remote_reads_need_the_token(gate):
    for path in ("/health", "/api/usage", "/api/version", "/api/csrf-token", "/static/themes.css",
                 "/sw.js", "/manifest.webmanifest", "/openapi.json", "/tokdash/health"):
        reply = call("GET", path, remote())
        assert reply.status == 401, path
        assert reply.json()["error"] == access_auth.ERROR_REQUIRED, path
        assert reply.headers["www-authenticate"] == 'Bearer realm="tokdash"', path
        assert reply.headers["cache-control"] == "no-store", path


def test_a_browser_gets_the_sign_in_page_not_the_dashboard(gate):
    for path in ("/", "/tokdash/", "/tokdash"):
        page = call("GET", path, remote())
        assert page.status == 401, path
        assert page.headers["content-type"].startswith("text/html")
        assert "/api/access/login" in page.text
        assert "serverSettingsList" not in page.text  # no dashboard shell, no data
        csp = page.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp and "connect-src 'self'" in csp
        nonce = csp.split("'nonce-")[1].split("'")[0]
        assert f'<script nonce="{nonce}">' in page.text


def test_this_machine_is_exempt_by_default(gate):
    for client, host in (
        (LOOP, LOOP_HOST),
        (LOOP, "localhost:55423"),
        (("::1", 1), "[::1]:55423"),
        (("::ffff:127.0.0.1", 1), "127.0.0.1:55423"),  # dual-stack bind
        (LOOP, "127.0.0.1:9000"),  # ssh -L to another local port
    ):
        assert call("GET", "/health", {"host": host}, client=client).status == 200, (client, host)
    status = call("GET", "/api/access/status", {"host": LOOP_HOST}, client=LOOP).json()
    assert status == {"required": True, "method": "local", "loopback_exempt": True}


def test_loopback_peer_with_a_foreign_host_is_not_exempt(gate):
    # A same-host proxy that keeps the external Host (every recipe in the guide), Tailscale
    # Serve and Funnel, and a DNS-rebinding page all connect from 127.0.0.1.
    for host in ("dash.example.com", "wsl.tail76535.ts.net", "evil.example:55423", "", "127.0.0.1.evil.com"):
        assert call("GET", "/health", {"host": host}, client=LOOP).status == 401, host
    serve = {"host": "wsl.tail76535.ts.net", "tailscale-user-login": "owner@example.com"}
    assert call("GET", "/health", serve, client=LOOP).status == 401


def test_this_machine_through_its_own_lan_address_is_exempt(gate):
    # `tokdash doctor` / `update` / `tui` probe a LAN-IP bind at that IP: the connection
    # has this machine's address on both ends.
    me = ("192.168.1.5", 41000)
    assert call("GET", "/health", {"host": LAN_HOST}, client=me).status == 200
    assert call("GET", "/health", {"host": "192.168.1.5"}, client=me).status == 200
    v6 = ("fe80::5", 1)
    assert call("GET", "/health", {"host": "[fe80::5]:55423"}, client=v6, server=("fe80::5", 55423)).status == 200
    # ...but not with a name a proxy kept, nor from another address, nor proxied.
    assert call("GET", "/health", {"host": "dash.example.com"}, client=me).status == 401
    assert call("GET", "/health", {"host": "192.168.1.6:55423"}, client=me).status == 401
    assert call("GET", "/health", {"host": LAN_HOST}, client=("192.168.1.6", 1)).status == 401
    assert call("GET", "/health", {"host": LAN_HOST, "x-forwarded-for": "203.0.113.9"}, client=me).status == 401


@pytest.mark.parametrize("header", ["x-forwarded-for", "forwarded", "x-real-ip", "x-forwarded-host", "x-forwarded-proto"])
def test_a_forwarded_request_is_never_local(gate, header):
    # Whatever the peer address says, a relayed request came from somewhere else.
    reply = call("GET", "/health", {"host": LOOP_HOST, header: "x"}, client=LOOP, server=("127.0.0.1", 55423))
    assert reply.status == 401


def test_a_loopback_host_from_the_network_is_not_exempt(gate):
    assert call("GET", "/health", {"host": LOOP_HOST}, client=LAN).status == 401
    assert call("GET", "/health", {"host": LOOP_HOST}, client=None).status == 401


def test_require_mode_gates_loopback_too(gate, monkeypatch):
    monkeypatch.setenv(access_auth.LOOPBACK_ENV, "require")
    assert call("GET", "/health", {"host": LOOP_HOST}, client=LOOP).status == 401
    assert call("GET", "/health", {"host": LOOP_HOST, "authorization": f"Bearer {TOKEN}"}, client=LOOP).status == 200


# --- bearer -------------------------------------------------------------------------------


def test_bearer_token(gate):
    assert call("GET", "/health", bearer()).status == 200
    assert call("GET", "/health", remote(authorization=f"bearer   {TOKEN}  ")).status == 200
    wrong = call("GET", "/health", bearer(OTHER))
    assert wrong.status == 401
    assert wrong.json()["error"] == access_auth.ERROR_INVALID
    assert 'error="invalid_token"' in wrong.headers["www-authenticate"]
    assert TOKEN not in wrong.text and OTHER not in wrong.text
    status = call("GET", "/api/access/status", bearer()).json()
    assert status["method"] == "bearer"


def test_other_authorization_schemes_are_ignored_not_counted(gate, monkeypatch):
    # A basic-auth proxy in front may pass its own header through.
    monkeypatch.setattr(access_auth, "MAX_FAILURES", 2)
    for _ in range(5):
        reply = call("GET", "/health", remote(authorization="Basic dXNlcjpwYXNz"))
        assert reply.json()["error"] == access_auth.ERROR_REQUIRED
    assert call("GET", "/health", bearer()).status == 200


def test_the_token_is_never_read_from_a_url(gate):
    for query in (f"access_token={TOKEN}".encode(), f"token={TOKEN}".encode()):
        assert call("GET", "/health", remote(), query=query).status == 401


def test_comparison_is_constant_time(gate, monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr(access_auth.hmac, "compare_digest", spy)
    assert call("GET", "/health", bearer()).status == 200
    assert call("GET", "/health", bearer("short")).status == 401
    assert login(OTHER).status == 401
    # Digests, not raw strings: equal lengths whatever was presented.
    assert len(calls) >= 3 and all(a == b == 32 for a, b in calls)


def test_a_failed_attempt_is_answered_after_a_pause(gate, monkeypatch):
    monkeypatch.setattr(access_auth, "FAILURE_DELAY_SECONDS", 0.2)
    # asyncio may end a sleep one clock step early, and a step is about 16 ms on Windows.
    step = time.get_clock_info("monotonic").resolution
    started = time.monotonic()
    assert call("GET", "/health", bearer(OTHER)).status == 401
    assert time.monotonic() - started >= 0.2 - step
    started = time.monotonic()
    assert call("GET", "/health", bearer()).status == 200
    assert time.monotonic() - started < 0.2


def test_repeated_failures_lock_that_address_out(gate, monkeypatch):
    monkeypatch.setattr(access_auth, "MAX_FAILURES", 3)
    for _ in range(3):
        assert call("GET", "/health", bearer(OTHER)).status == 401
    locked = call("GET", "/health", bearer())  # even the right token, during the lockout
    assert locked.status == 429
    assert locked.json()["error"] == access_auth.ERROR_RATE_LIMITED
    assert int(locked.headers["retry-after"]) > 0
    assert login().status == 429
    # Another address is unaffected.
    assert call("GET", "/health", bearer(), client=("192.168.1.77", 1)).status == 200


def test_failures_age_out_of_the_window(gate, monkeypatch):
    monkeypatch.setattr(access_auth, "MAX_FAILURES", 2)
    clock = [1000.0]
    monkeypatch.setattr(access_auth, "LIMITER", access_auth.FailureLimiter(clock=lambda: clock[0]))
    for _ in range(2):
        call("GET", "/health", bearer(OTHER))
    assert call("GET", "/health", bearer()).status == 429
    clock[0] += access_auth.FAILURE_WINDOW_SECONDS + 1
    assert call("GET", "/health", bearer()).status == 200


# --- browser sign-in ------------------------------------------------------------------------


def test_sign_in_sets_a_strict_http_only_cookie(gate):
    reply = login()
    assert reply.status == 200
    assert reply.headers["cache-control"] == "no-store"
    [raw] = reply.cookies()
    attrs = {part.strip().split("=")[0].lower() for part in raw.split(";")}
    assert {"httponly", "path", "max-age", "samesite"} <= attrs
    assert "samesite=strict" in raw.lower()
    assert "secure" not in attrs  # plain HTTP: a Secure cookie would never come back
    assert "domain" not in attrs  # host-only
    value = cookie_of(reply)
    assert TOKEN not in value and TOKEN not in reply.text
    signed_in = call("GET", "/health", remote(cookie=f"{access_auth.COOKIE_NAME}={value}"))
    assert signed_in.status == 200
    page = call("GET", "/", remote(cookie=f"{access_auth.COOKIE_NAME}={value}"))
    assert page.status == 200 and "serverSettingsList" in page.text
    status = call("GET", "/api/access/status", remote(cookie=f"{access_auth.COOKIE_NAME}={value}")).json()
    assert status["method"] == "cookie"


@pytest.mark.parametrize("extra", [
    {"origin": "https://dash.example.com"},
    {"x-forwarded-proto": "https"},
])
def test_sign_in_over_https_marks_the_cookie_secure(gate, extra):
    [raw] = login(headers=extra).cookies()
    assert "secure" in {part.strip().lower() for part in raw.split(";")}


def test_sign_in_through_the_tokdash_prefix(gate):
    import json

    reply = call(
        "POST", "/tokdash/api/access/login", {**remote(), "content-type": "application/json"},
        body=json.dumps({"token": TOKEN}).encode(),
    )
    assert reply.status == 200 and reply.cookies()


def test_wrong_token_sets_no_cookie(gate):
    reply = login(OTHER)
    assert reply.status == 401
    assert reply.json()["error"] == access_auth.ERROR_INVALID
    assert not reply.cookies()


def test_sign_in_only_takes_json(gate):
    # An HTML form on another site cannot send JSON without a preflight.
    reply = call("POST", "/api/access/login", remote(**{"content-type": "application/x-www-form-urlencoded"}),
                 body=f"token={TOKEN}".encode())
    assert reply.status == 415 and not reply.cookies()
    assert call("POST", "/api/access/login", remote(**{"content-type": "application/json"}), body=b"nope").status == 400
    assert call("POST", "/api/access/login", remote(**{"content-type": "application/json"}),
                body=b'{"token": "' + b"x" * 5000 + b'"}').status == 400


def test_sign_out_clears_and_revokes_the_cookie(gate):
    value = cookie_of(login())
    jar = remote(cookie=f"{access_auth.COOKIE_NAME}={value}")
    assert call("POST", "/api/access/logout", jar, body=b"{}").status == 415  # form-post CSRF
    out = call("POST", "/api/access/logout", {**jar, "content-type": "application/json"}, body=b"{}")
    assert out.status == 200
    [raw] = out.cookies()
    assert raw.startswith(f"{access_auth.COOKIE_NAME}=") and ("max-age=0" in raw.lower() or "expires=" in raw.lower())
    # A copy of the old cookie no longer works either.
    assert call("GET", "/health", jar).status == 401


def test_rotating_the_token_signs_every_browser_out(gate, monkeypatch):
    value = cookie_of(login())
    monkeypatch.setenv(access_auth.TOKEN_ENV, OTHER)
    assert call("GET", "/health", remote(cookie=f"{access_auth.COOKIE_NAME}={value}")).status == 401


def test_forged_or_expired_cookies_are_refused(gate):
    value, _ = access_auth.mint_cookie(TOKEN, now=time.time() - access_auth.COOKIE_TTL_SECONDS - 10)
    forged, _ = access_auth.mint_cookie(OTHER)
    for bad in (value, forged, "v1.9999999999.x.y", "garbage", value.replace("v1.", "v2.", 1)):
        assert call("GET", "/health", remote(cookie=f"{access_auth.COOKIE_NAME}={bad}")).status == 401, bad


# --- the token unlocks reads only -------------------------------------------------------------


def test_a_valid_token_never_unlocks_a_write(gate):
    pricing = {"content-type": "application/json"}
    # Wide bind: the write gate refuses whatever the token says.
    assert call("PUT", "/api/pricing-db", bearer(**pricing)).status == 403
    assert call("POST", "/api/quota/consent", bearer(**pricing)).status == 403
    assert call("POST", "/api/update-check/consent", bearer(**pricing)).status == 403
    # Loopback bind, request through a same-host proxy that keeps the external Host.
    api.app.state.bind = "127.0.0.1"
    proxied = {"host": "dash.example.com", "authorization": f"Bearer {TOKEN}", **pricing}
    assert call("PUT", "/api/pricing-db", proxied, client=LOOP).status == 403
    # No write token for a reader either.
    assert call("GET", "/api/csrf-token", proxied, client=LOOP).status == 403
    assert call("GET", "/api/csrf-token", bearer()).status == 403


def test_an_unauthenticated_write_gets_the_same_401(gate):
    reply = call("PUT", "/api/pricing-db", remote(**{"content-type": "application/json"}))
    assert reply.status == 401
    assert reply.json()["error"] == access_auth.ERROR_REQUIRED


def test_local_writes_need_both_the_sign_in_and_the_write_token(gate, monkeypatch):
    monkeypatch.setenv(access_auth.LOOPBACK_ENV, "require")
    monkeypatch.delenv("TOKDASH_UPDATE_CHECK", raising=False)
    api.app.state.bind = "127.0.0.1"
    local = {"host": LOOP_HOST, "content-type": "application/json"}
    assert call("POST", "/api/update-check/consent", {**local, "x-tokdash-token": api._CSRF_TOKEN}, client=LOOP).status == 401
    value = cookie_of(login(client=LOOP, headers={"host": LOOP_HOST}))
    signed_in = {**local, "cookie": f"{access_auth.COOKIE_NAME}={value}"}
    assert call("POST", "/api/update-check/consent", signed_in, client=LOOP).status == 403
    assert call("POST", "/api/update-check/consent", {**signed_in, "x-tokdash-token": api._CSRF_TOKEN}, client=LOOP).status == 200


def test_the_update_plane_needs_the_token_as_well_as_pairing(gate, monkeypatch):
    monkeypatch.setenv("TOKDASH_UPDATE_ORIGIN", "https://wsl.tail76535.ts.net")
    api.app.state.bind = "127.0.0.1"
    enroll = {"host": "wsl.tail76535.ts.net", "origin": "https://wsl.tail76535.ts.net",
              "content-type": "application/json"}
    reply = call("POST", "/api/update/enroll", enroll, client=LOOP, body=b'{"code": "ABCDEFGH"}')
    assert reply.status == 401 and reply.json()["error"] == access_auth.ERROR_REQUIRED
    # With the token, pairing still decides (and refuses a made-up code).
    with_token = {**enroll, "authorization": f"Bearer {TOKEN}"}
    assert call("POST", "/api/update/enroll", with_token, client=LOOP, body=b'{"code": "ABCDEFGH"}').status == 403


# --- CORS ------------------------------------------------------------------------------------


def test_cors_never_allows_credentials(gate):
    origin = {"origin": "http://localhost:3000"}
    denied = call("GET", "/api/usage", remote(**origin))
    assert denied.status == 401
    # The code is readable cross-origin, so another dashboard can say "needs a token".
    assert denied.headers["access-control-allow-origin"] == "http://localhost:3000"
    for reply in (
        denied,
        call("GET", "/health", bearer(**origin)),
        call("GET", "/health", remote(cookie=f"{access_auth.COOKIE_NAME}={cookie_of(login())}", **origin)),
        call("OPTIONS", "/api/usage", remote(**origin, **{"access-control-request-method": "GET",
                                                           "access-control-request-headers": "authorization"})),
    ):
        assert "access-control-allow-credentials" not in reply.headers


def test_preflight_admits_the_authorization_header_only_for_admitted_origins(gate):
    pre = {"access-control-request-method": "GET", "access-control-request-headers": "authorization"}
    ok = call("OPTIONS", "/api/usage", remote(origin="https://box.tail76535.ts.net", **pre)
              | {"host": "wsl.tail76535.ts.net"})
    assert ok.status == 200
    assert "authorization" in ok.headers["access-control-allow-headers"].lower()
    foreign = call("OPTIONS", "/api/usage", remote(origin="https://evil.example", **pre))
    assert "access-control-allow-origin" not in foreign.headers


# --- misconfiguration fails closed ---------------------------------------------------------------


def test_an_unreadable_token_file_refuses_everyone(monkeypatch, tmp_path):
    monkeypatch.setenv(access_auth.TOKEN_FILE_ENV, str(tmp_path / "missing"))
    for client, host in ((LAN, LAN_HOST), (LOOP, LOOP_HOST)):
        reply = call("GET", "/health", {"host": host}, client=client)
        assert reply.status == 503
        assert reply.json()["error"] == access_auth.ERROR_MISCONFIGURED


def test_serve_resolved_config_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv(access_auth.TOKEN_ENV, TOKEN)
    api.app.state.access_config = None  # what serve() stores when nothing is configured
    assert call("GET", "/health", remote()).status == 200
    api.app.state.access_config = access_auth.AccessConfig(token=OTHER, source="test")
    assert call("GET", "/health", bearer(OTHER)).status == 200
    assert call("GET", "/health", bearer(TOKEN)).status == 401
