"""Tests for MiniMax Code (`mcode`) quota collection.

MiniMax Code signs in with the subscribed account rather than an API key, so its own
OAuth store under ``~/.minimax`` is the only credential on that path. The documented
Token Plan endpoint rejects that token; the Coding Plan endpoint MiniMax's own client
uses answers it with the same ``model_remains`` shape.
"""
from __future__ import annotations

import json

import tokdash.api as api
from tokdash.sources.quota import minimax
from tokdash.usage_store import UsageEntryStore

NOW = 1_796_696_000

# Live shape captured 2026-12-08 from a real M Plan Go account, timestamps only.
REMAINS = {
    "model_remains": [
        {
            "model_name": "general",
            "start_time": 1796685204093,
            "end_time": 1796703204093,
            "remains_time": 6742005,
            "current_interval_total_count": 0,
            "current_interval_usage_count": 0,
            "current_interval_status": 1,
            "current_interval_remaining_percent": 91,
            "weekly_start_time": 1796546789877,
            "weekly_end_time": 1797151589877,
            "weekly_remains_time": 455127789,
            "current_weekly_total_count": 0,
            "current_weekly_usage_count": 0,
            "current_weekly_status": 1,
            "current_weekly_remaining_percent": 82,
        }
    ],
    "base_resp": {"status_code": 0, "status_msg": "success"},
}


class FakeResponse:
    def __init__(self, payload):
        self.raw = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.raw


def _write_auth(root, *, expires_at_ms, region="cn"):
    path = root / "auth" / "prod" / region / "mcode-public" / "auth.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({
            "schemaVersion": 1,
            "records": {
                f"com.minimax.mcode.oauth.prod.{region}\u0000redacted-account": {
                    "schemaVersion": 1,
                    "accessToken": "redacted-access-token",
                    "refreshToken": "redacted-refresh-token",
                    "tokenType": "Bearer",
                    "clientId": "mcode-public",
                    "expiresAtMs": expires_at_ms,
                }
            },
        }),
        encoding="utf-8",
    )
    return path


def _sign_in(monkeypatch, tmp_path, *, expires_at_ms):
    """A `cn` MiniMax Code sign-in as the only credential on the machine."""
    root = tmp_path / ".minimax"
    _write_auth(root, expires_at_ms=expires_at_ms)
    monkeypatch.setattr(minimax.clientpaths, "minimax_code_data_dir", lambda: root)
    monkeypatch.setattr(minimax.clientpaths, "minimax_cli_root", lambda: tmp_path / "missing-mmx")
    monkeypatch.setattr(minimax, "discover_external_credentials", lambda provider: [])
    for name in ("MINIMAX_API_KEY", "MINIMAX_TOKEN_PLAN_GLOBAL_KEY", "MINIMAX_TOKEN_PLAN_CN_KEY"):
        monkeypatch.delenv(name, raising=False)


def _collect(monkeypatch, tmp_path, *, expires_at_ms, payload=REMAINS):
    _sign_in(monkeypatch, tmp_path, expires_at_ms=expires_at_ms)

    seen: dict[str, str] = {}

    def opener(req, timeout=None):
        seen["url"] = req.full_url
        seen["authorization"] = req.headers.get("Authorization")
        return FakeResponse(payload)

    return minimax.collect_minimax_api_snapshots(opener=opener, now=NOW), seen


def test_minimax_code_sign_in_reads_coding_plan_windows(monkeypatch, tmp_path):
    snapshots, seen = _collect(monkeypatch, tmp_path, expires_at_ms=(NOW + 3600) * 1000)

    assert seen["url"] == (
        "https://api.minimaxi.com/v1/api/openplatform/coding_plan/remains"
        "?business=Agent&device_platform=desktop"
    )
    assert seen["authorization"] == "Bearer redacted-access-token"
    assert [(s.bucket, s.used_percent, s.status) for s in snapshots] == [
        ("cn_general_5h", 9.0, "ok"),
        ("cn_general_7d", 18.0, "ok"),
    ]


def test_expired_minimax_code_sign_in_is_not_polled(monkeypatch, tmp_path):
    snapshots, seen = _collect(monkeypatch, tmp_path, expires_at_ms=(NOW - 10) * 1000)

    assert seen == {}
    assert [(s.status, s.raw.get("error")) for s in snapshots] == [("stale_token", "oauth_token_expired")]


def test_token_plan_key_still_uses_the_documented_endpoint(monkeypatch, tmp_path):
    monkeypatch.setattr(minimax.clientpaths, "minimax_code_data_dir", lambda: tmp_path / "missing-mcode")
    monkeypatch.setattr(minimax.clientpaths, "minimax_cli_root", lambda: tmp_path / "missing-mmx")
    monkeypatch.setattr(minimax, "discover_external_credentials", lambda provider: [])
    monkeypatch.setenv("MINIMAX_TOKEN_PLAN_CN_KEY", "redacted-plan-key")

    seen: dict[str, str] = {}

    def opener(req, timeout=None):
        seen["url"] = req.full_url
        return FakeResponse(REMAINS)

    snapshots = minimax.collect_minimax_api_snapshots(opener=opener, now=NOW)

    assert seen["url"] == "https://api.minimaxi.com/v1/token_plan/remains"
    assert {s.bucket for s in snapshots} == {"cn_general_5h", "cn_general_7d"}


TOKEN_PLAN_CN = "https://api.minimaxi.com/v1/token_plan/remains"
TOKEN_PLAN_GLOBAL = "https://api.minimax.io/v1/token_plan/remains"
CODING_PLAN_CN = (
    "https://api.minimaxi.com/v1/api/openplatform/coding_plan/remains"
    "?business=Agent&device_platform=desktop"
)


def _opener(responses):
    """Answer each URL with its payload and record every URL asked; anything else fails."""
    calls: list[str] = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        if req.full_url not in responses:
            raise AssertionError(f"unexpected request: {req.full_url}")
        return FakeResponse(responses[req.full_url])

    return opener, calls


def test_expired_minimax_code_sign_in_does_not_warn_beside_a_working_key(monkeypatch, tmp_path):
    """The `mcode` token lives ~1.5 h and is never refreshed, so it is expired whenever
    `mcode` is closed. Beside a key that measures the same region it must not file a
    `stale_token` row: that row lands at the same instant as the key's windows, and the
    card would tell the user to sign in again while its meters read fine."""
    _sign_in(monkeypatch, tmp_path, expires_at_ms=(NOW - 10) * 1000)
    monkeypatch.setenv("MINIMAX_TOKEN_PLAN_CN_KEY", "redacted-plan-key")
    opener, calls = _opener({TOKEN_PLAN_CN: REMAINS})

    snapshots = minimax.collect_minimax_api_snapshots(opener=opener, now=NOW)

    assert calls == [TOKEN_PLAN_CN]
    assert [(s.bucket, s.status) for s in snapshots] == [("cn_general_5h", "ok"), ("cn_general_7d", "ok")]
    api._clear_cache()
    UsageEntryStore().insert_quota_snapshots(snapshots)
    card = api.get_quota()["providers"]["minimax"]
    assert card["status"] == "ok"
    assert card["status_detail"] is None


def test_valid_minimax_code_sign_in_is_not_polled_when_a_key_answers_its_region(monkeypatch, tmp_path):
    _sign_in(monkeypatch, tmp_path, expires_at_ms=(NOW + 3600) * 1000)
    monkeypatch.setenv("MINIMAX_TOKEN_PLAN_CN_KEY", "redacted-plan-key")
    opener, calls = _opener({TOKEN_PLAN_CN: REMAINS})

    snapshots = minimax.collect_minimax_api_snapshots(opener=opener, now=NOW)

    assert calls == [TOKEN_PLAN_CN]
    assert [(s.bucket, s.status) for s in snapshots] == [("cn_general_5h", "ok"), ("cn_general_7d", "ok")]


def test_minimax_code_sign_in_answers_when_the_key_for_its_region_fails(monkeypatch, tmp_path):
    _sign_in(monkeypatch, tmp_path, expires_at_ms=(NOW + 3600) * 1000)
    monkeypatch.setenv("MINIMAX_TOKEN_PLAN_CN_KEY", "redacted-plan-key")
    rejected = {"base_resp": {"status_code": 1004, "status_msg": "invalid api key"}}
    opener, calls = _opener({TOKEN_PLAN_CN: rejected, CODING_PLAN_CN: REMAINS})

    snapshots = minimax.collect_minimax_api_snapshots(opener=opener, now=NOW)

    assert calls == [TOKEN_PLAN_CN, CODING_PLAN_CN]
    assert [(s.bucket, s.status) for s in snapshots] == [
        ("api", "stale_token"),
        ("cn_general_5h", "ok"),
        ("cn_general_7d", "ok"),
    ]


def test_a_key_for_another_region_does_not_hide_a_minimax_code_sign_in(monkeypatch, tmp_path):
    _sign_in(monkeypatch, tmp_path, expires_at_ms=(NOW + 3600) * 1000)
    monkeypatch.setenv("MINIMAX_TOKEN_PLAN_GLOBAL_KEY", "redacted-plan-key")
    opener, calls = _opener({TOKEN_PLAN_GLOBAL: REMAINS, CODING_PLAN_CN: REMAINS})

    snapshots = minimax.collect_minimax_api_snapshots(opener=opener, now=NOW)

    assert calls == [TOKEN_PLAN_GLOBAL, CODING_PLAN_CN]
    assert [s.bucket for s in snapshots] == [
        "global_general_5h",
        "global_general_7d",
        "cn_general_5h",
        "cn_general_7d",
    ]
