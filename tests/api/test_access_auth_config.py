"""access_auth without a server: where the token comes from, and what the cookie holds."""
from __future__ import annotations

import os
import re

import pytest

from tokdash import access_auth
from tokdash.access_page import render_login_page

TOKEN = "s3cret-token-for-tests-0123456789"


def _file(tmp_path, text, mode=0o600, name="token"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


# --- resolution ---------------------------------------------------------------------------


def test_nothing_configured_means_no_gate():
    assert access_auth.server_config(environ={}) is None
    assert access_auth.server_config(environ={access_auth.TOKEN_ENV: ""}) is None
    assert access_auth.server_config(environ={access_auth.TOKEN_ENV: "  ", access_auth.TOKEN_FILE_ENV: ""}) is None
    assert access_auth.client_token(environ={}) is None


def test_precedence_is_flag_then_file_variable_then_inline(tmp_path):
    flag = _file(tmp_path, "flag-token-0123456789abcdef\n", name="flag")
    env_file = _file(tmp_path, "file-token-0123456789abcdef", name="envfile")
    env = {access_auth.TOKEN_FILE_ENV: str(env_file), access_auth.TOKEN_ENV: "inline-token-0123456789abc"}
    assert access_auth.server_config(token_file=str(flag), environ=env).token == "flag-token-0123456789abcdef"
    cfg = access_auth.server_config(environ=env)
    assert cfg.token == "file-token-0123456789abcdef" and cfg.source == f"file {env_file}"
    cfg = access_auth.server_config(environ={access_auth.TOKEN_ENV: "inline-token-0123456789abc"})
    assert cfg.token == "inline-token-0123456789abc" and cfg.source == access_auth.TOKEN_ENV
    assert access_auth.client_token(token_file=str(flag), environ=env) == "flag-token-0123456789abcdef"


@pytest.mark.parametrize("value, message", [
    ("q7Zr", "shorter than 16"),
    ("has a space in the middle!!", "printable ASCII"),
    ("line-one-0123456789\nline-two-0123456789", "printable ASCII"),
    ("tökén-with-non-ascii-chars", "printable ASCII"),
    ("x" * 600, "longer than 512"),
])
def test_unusable_tokens_are_refused_without_echoing_them(value, message, tmp_path):
    with pytest.raises(access_auth.AccessTokenError, match=message) as inline:
        access_auth.server_config(environ={access_auth.TOKEN_ENV: value})
    with pytest.raises(access_auth.AccessTokenError, match=message) as from_file:
        access_auth.server_config(environ={access_auth.TOKEN_FILE_ENV: str(_file(tmp_path, value))})
    for exc in (inline, from_file):
        assert value.strip() not in str(exc.value)


def test_a_missing_or_odd_file_fails_closed(tmp_path):
    with pytest.raises(access_auth.AccessTokenError, match="cannot read"):
        access_auth.server_config(environ={access_auth.TOKEN_FILE_ENV: str(tmp_path / "nope")})
    with pytest.raises(access_auth.AccessTokenError, match="not a regular file"):
        access_auth.server_config(environ={access_auth.TOKEN_FILE_ENV: str(tmp_path)})
    with pytest.raises(access_auth.AccessTokenError, match="empty"):
        access_auth.server_config(environ={access_auth.TOKEN_FILE_ENV: str(_file(tmp_path, "\n"))})
    with pytest.raises(access_auth.AccessTokenError, match="empty path"):
        access_auth.server_config(token_file="  ", environ={})


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_a_file_others_can_read_is_flagged(tmp_path):
    cfg = access_auth.server_config(environ={access_auth.TOKEN_FILE_ENV: str(_file(tmp_path, TOKEN, mode=0o644))})
    assert cfg.token == TOKEN and any("chmod 600" in w for w in cfg.warnings)
    quiet = access_auth.server_config(environ={access_auth.TOKEN_FILE_ENV: str(_file(tmp_path, TOKEN, name="t2"))})
    assert quiet.warnings == ()


def test_loopback_setting():
    base = {access_auth.TOKEN_ENV: TOKEN}
    assert access_auth.server_config(environ=base).loopback_exempt is True
    assert access_auth.server_config(environ={**base, access_auth.LOOPBACK_ENV: "exempt"}).loopback_exempt is True
    assert access_auth.server_config(environ={**base, access_auth.LOOPBACK_ENV: "Require"}).loopback_exempt is False
    with pytest.raises(access_auth.AccessTokenError, match="exempt' or 'require"):
        access_auth.server_config(environ={**base, access_auth.LOOPBACK_ENV: "0"})
    # Asking for a gate on loopback with no token is a configuration error, not an open server.
    with pytest.raises(access_auth.AccessTokenError, match="no access token"):
        access_auth.server_config(environ={access_auth.LOOPBACK_ENV: "require"})
    # A client does not care how the server treats loopback.
    assert access_auth.client_token(environ={**base, access_auth.LOOPBACK_ENV: "junk"}) == TOKEN


def test_the_config_never_prints_its_token():
    cfg = access_auth.AccessConfig(token=TOKEN, source="test")
    assert TOKEN not in repr(cfg) and TOKEN not in str(cfg)


# --- comparison, bearer, cookie -------------------------------------------------------------


def test_token_matches():
    assert access_auth.token_matches(TOKEN, TOKEN)
    for wrong in ("", None, TOKEN[:-1], TOKEN + "x", "\ud800" * 3, TOKEN.upper()):
        assert not access_auth.token_matches(wrong, TOKEN), wrong


def test_bearer_parsing():
    assert access_auth.bearer_token({}) is None
    assert access_auth.bearer_token({"authorization": "Basic abc"}) is None
    assert access_auth.bearer_token({"authorization": "Bearer abc"}) == "abc"
    assert access_auth.bearer_token({"authorization": "BEARER  abc "}) == "abc"
    assert access_auth.bearer_token({"authorization": "Bearer"}) == ""


def test_cookie_holds_a_signed_expiry_not_the_token():
    value, expires_at = access_auth.mint_cookie(TOKEN, now=1_000_000)
    assert TOKEN not in value
    assert re.fullmatch(r"v1\.\d+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", value)
    assert expires_at == 1_000_000 + access_auth.COOKIE_TTL_SECONDS
    assert access_auth.verify_cookie(TOKEN, value, now=1_000_001)
    assert not access_auth.verify_cookie(TOKEN, value, now=expires_at)
    assert not access_auth.verify_cookie("another-token-0123456789", value, now=1_000_001)
    version, exp, nonce, sig = value.split(".")
    assert not access_auth.verify_cookie(TOKEN, f"{version}.{int(exp) + 1}.{nonce}.{sig}", now=1_000_001)
    assert not access_auth.verify_cookie(TOKEN, f"{version}.{exp}.{nonce}x.{sig}", now=1_000_001)


def test_only_a_genuine_cookie_can_be_revoked():
    value, _ = access_auth.mint_cookie(TOKEN)
    assert not access_auth.revoke_cookie(TOKEN, "v1.1.x.y")
    assert access_auth.verify_cookie(TOKEN, value)
    assert access_auth.revoke_cookie(TOKEN, value)
    assert not access_auth.verify_cookie(TOKEN, value)


# --- the sign-in page -----------------------------------------------------------------------


def test_sign_in_page_is_self_contained_and_nonce_locked():
    html, csp = render_login_page("/tokdash", "zh")
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    assert html.count("<script") == 1 and f'<script nonce="{nonce}">' in html
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert not re.search(r"""(src|href)=["']https?://""", html)  # nothing loaded from anywhere
    assert 'const configured = "/tokdash";' in html
    assert 'type="password"' in html and 'method="post"' in html
    assert render_login_page()[1] != csp  # a fresh nonce per response


def test_sign_in_page_cannot_be_broken_out_of():
    html, _ = render_login_page('</script><script>alert(1)</script>"', '"-alert(2)-"')
    # One script element, opened and closed once: the values stay inside string literals.
    assert html.count("<script") == 1 and html.count("</script>") == 1
    assert 'const configured = "\\u003c/script\\u003e\\u003cscript\\u003ealert(1)' in html
    assert '("\\"-alert(2)-\\"" ||' in html
