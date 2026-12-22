"""Tests for quota network requests and provider API collectors.

Covers HTTP error handling, retries, and response parsing for Antigravity,
Claude, Codex, Grok, Kimi, MiniMax, and ZAI quota APIs.
"""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from tokdash.sources.quota import antigravity, claude, codex, grok, kimi, minimax, zai
from tokdash.usage_store import _codex_window_used_percent_from_raw

_FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "quota"


def test_zai_api_collects_credit_windows_from_zcode_config(monkeypatch, tmp_path):
    home = tmp_path / ".zcode"
    config_path = home / "v2" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "builtin:zai-coding-plan": {
                        "enabled": True,
                        "options": {
                            "apiKey": "zai-test-key",
                            "baseURL": "https://api.z.ai/api/anthropic",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(zai.clientpaths, "zcode_home", lambda: home)
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.delenv("Z_AI_API_KEY", raising=False)

    payload = {
        "success": True,
        "code": 200,
        "data": {
            "level": "lite",
            "limits": [
                {
                    "type": "CREDIT_LIMIT",
                    "unit": 3,
                    "percentage": 3,
                    "currentValue": 73,
                    "usage": 2000,
                    "remaining": 1926,
                    "nextResetTime": 1_787_923_589_759,
                },
                {
                    "type": "CREDIT_LIMIT",
                    "unit": 6,
                    "percentage": 38,
                    "currentValue": 3803,
                    "usage": 10000,
                    "remaining": 6196,
                    "nextResetTime": 1_787_951_928_998,
                },
            ],
        },
    }

    def opener(request, timeout=0):
        assert request.full_url == "https://api.z.ai/api/monitor/usage/quota/limit"
        assert request.get_header("Authorization") == "zai-test-key"
        return FakeResponse(payload)

    snapshots = zai.collect_zai_api_snapshots(opener=opener, now=1_787_900_000)

    assert [(item.bucket, item.used_percent) for item in snapshots] == [("5h", 3.0), ("7d", 38.0)]
    assert [item.resets_at for item in snapshots] == [1_787_923_589, 1_787_951_928]
    assert all(item.provider == "zai" and item.plan == "Lite" and item.source == "zai_api" for item in snapshots)


def test_zai_api_parses_legacy_token_and_mcp_limits(monkeypatch, tmp_path):
    monkeypatch.setattr(zai.clientpaths, "zcode_home", lambda: tmp_path / "missing")
    monkeypatch.setenv("ZAI_API_KEY", "zai-test-key")
    payload = {
        "success": True,
        "data": {
            "limits": [
                {"type": "TOKENS_LIMIT", "percentage": 12, "nextResetTime": 1_787_923_589_759},
                {"type": "TIME_LIMIT", "percentage": 4, "nextResetTime": 1_790_000_000_000},
            ]
        },
    }

    snapshots = zai.collect_zai_api_snapshots(opener=lambda request, timeout=0: FakeResponse(payload), now=1)

    assert [(item.bucket, item.bucket_label) for item in snapshots] == [
        ("5h", "5-hour window"),
        ("mcp_monthly", "MCP monthly"),
    ]


def test_zai_api_uses_anthropic_environment_token_only_for_supported_zai_url(monkeypatch, tmp_path):
    monkeypatch.setattr(zai.clientpaths, "zcode_home", lambda: tmp_path / "missing")
    monkeypatch.setattr(zai.quota_config, "credential_scan_enabled", lambda: False)
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.delenv("Z_AI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "zai-anthropic-token")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.z.ai/api/anthropic")

    def opener(request, timeout=0):
        assert request.get_header("Authorization") == "zai-anthropic-token"
        return FakeResponse({"success": True, "data": {"limits": []}})

    snapshots = zai.collect_zai_api_snapshots(opener=opener, now=1)

    assert snapshots[0].raw["credential_source"] == "ANTHROPIC_AUTH_TOKEN"


@pytest.mark.parametrize(
    "base_url",
    (
        "https://proxy.example/api.z.ai/v1",
        "http://api.z.ai/api/anthropic",
        "https://api.z.ai/v1",
        "https://api.z.ai/api/anthropicevil",
    ),
)
def test_zai_api_rejects_anthropic_environment_token_for_unapproved_url(monkeypatch, tmp_path, base_url):
    monkeypatch.setattr(zai.clientpaths, "zcode_home", lambda: tmp_path / "missing")
    monkeypatch.setattr(zai.quota_config, "credential_scan_enabled", lambda: False)
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.delenv("Z_AI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "proxy-token")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", base_url)

    snapshots = zai.collect_zai_api_snapshots(
        opener=lambda request, timeout=0: (_ for _ in ()).throw(AssertionError("request must not be sent")), now=1
    )

    assert snapshots[0].status == "unavailable"
    assert snapshots[0].raw["error"] == "credentials_not_found"


def test_zai_api_marks_rejected_key_stale(monkeypatch, tmp_path):
    monkeypatch.setattr(zai.clientpaths, "zcode_home", lambda: tmp_path / "missing")
    monkeypatch.setenv("ZAI_API_KEY", "bad-key")

    snapshots = zai.collect_zai_api_snapshots(
        opener=lambda request, timeout=0: FakeResponse({"success": False, "code": 1001, "msg": "unauthorized"}),
        now=123,
    )

    assert len(snapshots) == 1
    assert snapshots[0].bucket == "api"
    assert snapshots[0].status == "stale_token"


class FakeResponse:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


def _jwt(payload: dict) -> str:
    def part(obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{part({'alg':'none'})}.{part(payload)}.sig"


def _header(req, name: str) -> str | None:
    for key, value in req.header_items():
        if key.lower() == name.lower():
            return value
    return None


def test_minimax_api_collects_global_short_and_weekly_windows(monkeypatch, tmp_path):
    mmx_home = tmp_path / ".mmx"
    mmx_home.mkdir()
    (mmx_home / "config.json").write_text(
        json.dumps({"api_key": "sk-token-plan", "region": "global"}), encoding="utf-8"
    )
    monkeypatch.setenv("MMX_CONFIG_DIR", str(mmx_home))
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_TOKEN_PLAN_GLOBAL_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_TOKEN_PLAN_CN_KEY", raising=False)

    def opener(req, timeout=15):
        assert req.full_url == "https://api.minimax.io/v1/token_plan/remains"
        assert _header(req, "Authorization") == "Bearer sk-token-plan"
        return FakeResponse(
            {
                "model_remains": [
                    {
                        "model_name": "general",
                        "end_time": 1_782_925_200_000,
                        "weekly_end_time": 1_783_530_000_000,
                        "current_interval_remaining_percent": 75,
                        "current_weekly_remaining_percent": 40,
                        "current_interval_status": 1,
                        "current_weekly_status": 1,
                    }
                ],
                "base_resp": {"status_code": 0},
            }
        )

    snapshots = minimax.collect_minimax_api_snapshots(opener=opener, now=1_782_907_200)

    assert [s.bucket for s in snapshots] == ["global_general_5h", "global_general_7d"]
    assert [s.bucket_label for s in snapshots] == ["5-hour", "Weekly"]
    assert [s.used_percent for s in snapshots] == [25.0, 60.0]
    assert all(s.account == "global" and s.source == "minimax_api" for s in snapshots)


def test_minimax_api_marks_expired_oauth_read_only(monkeypatch, tmp_path):
    mmx_home = tmp_path / ".mmx"
    mmx_home.mkdir()
    (mmx_home / "config.json").write_text(
        json.dumps(
            {
                "oauth": {
                    "access_token": "expired",
                    "refresh_token": "must-not-be-used",
                    "expires_at": "2026-07-01T00:00:00Z",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MMX_CONFIG_DIR", str(mmx_home))
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_TOKEN_PLAN_GLOBAL_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_TOKEN_PLAN_CN_KEY", raising=False)

    snapshots = minimax.collect_minimax_api_snapshots(
        opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network called")),
        now=1_782_907_200,
    )

    assert len(snapshots) == 1
    assert snapshots[0].status == "stale_token"


def test_minimax_uses_explicit_bounded_remaining_percent_only():
    assert minimax._percent(90) == 10.0
    assert minimax._percent(75) == 25.0
    assert minimax._percent(120) == 0.0
    assert minimax._percent(None) is None
    assert minimax._quota_url("https://api.minimax.io/v1") == "https://api.minimax.io/v1/token_plan/remains"


def test_minimax_keeps_unused_finite_weekly_allowance():
    credential = minimax._Credential("token", "global", "https://api.minimax.io", "test")
    snapshots = minimax._snapshots_from_payload(
        {
            "model_remains": [
                {
                    "model_name": "general",
                    "current_interval_status": 1,
                    "current_interval_remaining_percent": 100,
                    "current_weekly_status": 1,
                    "current_weekly_remaining_percent": 100,
                    "current_weekly_usage_count": 1000,
                    "current_weekly_total_count": 1000,
                    "weekly_end_time": 1_785_081_600_000,
                }
            ]
        },
        credential,
        1_785_030_000,
    )

    assert [(s.bucket, s.bucket_label, s.used_percent) for s in snapshots] == [
        ("global_general_5h", "5-hour", 0.0),
        ("global_general_7d", "Weekly", 0.0),
    ]


def test_minimax_preserves_unlimited_weekly_as_non_numeric_allowance():
    credential = minimax._Credential("token", "cn", "https://api.minimaxi.com", "test")
    snapshots = minimax._snapshots_from_payload(
        {
            "model_remains": [
                {
                    "model_name": "general",
                    "current_interval_status": 1,
                    "current_interval_remaining_percent": 91,
                    "end_time": 1_785_067_200_000,
                    "current_weekly_status": 3,
                    "current_weekly_remaining_percent": 100,
                    "current_weekly_usage_count": 0,
                    "current_weekly_total_count": 0,
                    "weekly_end_time": 1_785_081_600_000,
                }
            ]
        },
        credential,
        1_785_030_000,
    )

    assert [(s.bucket, s.bucket_label, s.used_percent) for s in snapshots] == [
        ("cn_general_5h", "5-hour", 9.0),
        ("cn_general_7d", "Weekly", None),
    ]
    assert snapshots[1].raw["unlimited"] is True


@pytest.mark.parametrize("include_zero_totals", [False, True])
def test_minimax_suppresses_model_absent_from_plan(include_zero_totals):
    credential = minimax._Credential("token", "global", "https://api.minimax.io", "test")
    item = {
        "model_name": "video",
        "current_interval_status": 3,
        "current_weekly_status": 3,
    }
    if include_zero_totals:
        item.update(
            {
                "current_interval_total_count": 0,
                "current_weekly_total_count": 0,
            }
        )
    snapshots = minimax._snapshots_from_payload(
        {"model_remains": [item]},
        credential,
        1_785_030_000,
    )

    assert snapshots == []


def test_minimax_tracks_global_and_mainland_china_plans_separately(monkeypatch, tmp_path):
    monkeypatch.setenv("MMX_CONFIG_DIR", str(tmp_path / "missing-mmx"))
    monkeypatch.setenv("MINIMAX_TOKEN_PLAN_GLOBAL_KEY", "global-plan-key")
    monkeypatch.setenv("MINIMAX_TOKEN_PLAN_CN_KEY", "cn-plan-key")
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    calls = []

    def opener(req, timeout=15):
        calls.append((req.full_url, _header(req, "Authorization")))
        return FakeResponse(
            {
                "model_remains": [
                    {
                        "model_name": "general",
                        "current_interval_remaining_percent": 80,
                        "end_time": "2026-07-20T15:00:00Z",
                        "current_weekly_status": 3,
                    }
                ],
                "base_resp": {"status_code": 0},
            }
        )

    snapshots = minimax.collect_minimax_api_snapshots(opener=opener, now=1_782_907_200)

    assert calls == [
        ("https://api.minimax.io/v1/token_plan/remains", "Bearer global-plan-key"),
        ("https://api.minimaxi.com/v1/token_plan/remains", "Bearer cn-plan-key"),
    ]
    assert [(snapshot.account, snapshot.bucket) for snapshot in snapshots] == [
        ("global", "global_general_5h"),
        ("cn", "cn_general_5h"),
    ]
    assert [snapshot.bucket_label for snapshot in snapshots] == [
        "5-hour",
        "5-hour",
    ]


def test_minimax_live_shape_trusts_percent_when_counts_are_zero():
    credential = minimax._Credential("token", "cn", "https://api.minimaxi.com", "evidence")
    snapshots = minimax._snapshots_from_payload(
        {
            "model_remains": [
                {
                    "start_time": 1_785_049_200_000,
                    "end_time": 1_785_067_200_000,
                    "current_interval_total_count": 0,
                    "current_interval_usage_count": 0,
                    "model_name": "general",
                    "current_weekly_total_count": 0,
                    "current_weekly_usage_count": 0,
                    "weekly_start_time": 1_784_476_800_000,
                    "weekly_end_time": 1_785_081_600_000,
                    "current_interval_status": 1,
                    "current_interval_remaining_percent": 69,
                    "current_weekly_status": 3,
                    "current_weekly_remaining_percent": 100,
                }
            ]
        },
        credential,
        1_785_056_659,
    )

    assert [(s.bucket, s.used_percent, s.raw.get("unlimited")) for s in snapshots] == [
        ("cn_general_5h", 31.0, None),
        ("cn_general_7d", None, True),
    ]


@pytest.mark.parametrize(
    ("region", "level", "expected"),
    [
        ("REGION_CN", "LEVEL_BASIC", "Andante"),
        ("REGION_GLOBAL", "LEVEL_BASIC", "Moderato"),
        ("REGION_CN", "LEVEL_STANDARD", "Moderato"),
        ("REGION_CN", "LEVEL_INTERMEDIATE", "Allegretto"),
        ("REGION_CN", "LEVEL_ADVANCED", "Allegro"),
        ("REGION_GLOBAL", "LEVEL_PREMIUM", "Vivace"),
    ],
)
def test_kimi_maps_internal_membership_levels_to_public_plan_names(region, level, expected):
    assert kimi._membership_plan(
        {"region": region, "membership": {"level": level}}
    ) == expected


def test_kimi_api_key_collects_membership_windows(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi-code")
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    monkeypatch.delenv("KIMI_SHARE_DIR", raising=False)

    def opener(req, timeout=15):
        assert req.full_url == "https://api.kimi.com/coding/v1/usages"
        assert _header(req, "Authorization") == "Bearer sk-kimi-code"
        return FakeResponse(
            {
                "limits": [
                    {
                        "window": {"duration": 300, "timeUnit": "MINUTE"},
                        "detail": {"limit": "100", "remaining": "70", "resetTime": "2026-07-20T15:00:00Z"},
                    },
                    {
                        "window": {"duration": 7, "timeUnit": "DAY"},
                        "detail": {"limit": "1000", "remaining": "600", "resetTime": "2026-07-25T00:00:00Z"},
                    },
                ],
                "usage": {"limit": "1000", "remaining": "600", "resetTime": "2026-07-25T00:00:00Z"},
                "user": {"membership": {"level": "LEVEL_ALLEGRO"}},
            }
        )

    snapshots = kimi.collect_kimi_api_snapshots(opener=opener, now=1_782_907_200)

    assert [s.bucket for s in snapshots] == ["5h", "7d"]
    assert [s.used_percent for s in snapshots] == [30.0, 40.0]
    assert all(s.plan == "Allegro" and s.source == "kimi_api" for s in snapshots)


def test_kimi_monthly_usages_and_precise_five_hour_ratio():
    snapshots = kimi._snapshots_from_payload(
        {
            "limits": [{
                "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                "detail": {"limit": "100", "used": "9", "resetTime": "2026-12-18T12:51:16.525672Z"},
            }],
            "usages": {
                "limit_5h": {"used_ratio": 0.0892, "reset_time": "2026-12-18T12:51:16Z"},
                "limit_month_total": {"used_ratio": 0.4811, "reset_time": "2027-01-12T00:00:00Z"},
                "limit_month_code": {"used_ratio": 0.3729, "reset_time": "2027-01-12T00:00:00Z"},
            },
            "user": {"membership": None},
        },
        captured_at=1_797_590_000,
    )
    assert [(s.bucket, s.used_percent, s.resets_at) for s in snapshots] == [
        ("5h", 8.92, 1_797_598_276),
        ("monthly", 48.11, 1_799_712_000),
        ("monthly_code", 37.29, 1_799_712_000),
    ]
    assert all(s.plan is None for s in snapshots)


def test_kimi_usages_only_keeps_distinct_zero_balances():
    snapshots = kimi._snapshots_from_payload(
        {"usages": {key: {"used_ratio": 0} for key in ("limit_5h", "limit_month_total", "limit_month_code")}},
        captured_at=1,
    )
    assert [(s.bucket, s.used_percent) for s in snapshots] == [("5h", 0), ("monthly", 0), ("monthly_code", 0)]


def test_kimi_ratio_without_reset_keeps_limit_reset():
    snapshots = kimi._snapshots_from_payload(
        {
            "limits": [{"duration": 18000, "limit": 100, "used": 9, "resetTime": 1_797_598_276}],
            "usages": {"limit_5h": {"used_ratio": 0.0892}},
        },
        captured_at=1,
    )
    assert [(s.bucket, s.used_percent, s.resets_at) for s in snapshots] == [("5h", 8.92, 1_797_598_276)]


def test_kimi_invalid_ratios_preserve_legacy_windows():
    snapshots = kimi._snapshots_from_payload(
        {
            "limits": [{"duration": 18000, "limit": 100, "used": 9}],
            "usage": {"limit": 100, "used": 40},
            "usages": {
                "limit_5h": {"used_ratio": "NaN"},
                "limit_month_total": None,
                "limit_month_code": {"used_ratio": False},
            },
        },
        captured_at=1,
    )
    assert [(s.bucket, s.used_percent) for s in snapshots] == [("5h", 9), ("plan", 40)]


def test_kimi_distinct_top_level_usage_surfaces_as_weekly(monkeypatch, tmp_path):
    # First live reset observation in the saved seven-day sequence; the next captured
    # top-level reset was 2026-07-30T16:45:50Z.
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi-code")
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    monkeypatch.delenv("KIMI_SHARE_DIR", raising=False)

    def opener(req, timeout=15):
        return FakeResponse(
            {
                "limits": [
                    {
                        "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                        "detail": {"limit": "100", "remaining": "100", "resetTime": "2026-07-23T08:45:50Z"},
                    },
                ],
                "usage": {"limit": "100", "used": "87", "remaining": "13", "resetTime": "2026-07-23T16:45:50Z"},
                "user": {
                    "region": "REGION_CN",
                    "membership": {"level": "LEVEL_INTERMEDIATE"},
                },
            }
        )

    snapshots = kimi.collect_kimi_api_snapshots(opener=opener, now=1_784_800_000)

    assert [(s.bucket, s.bucket_label, s.used_percent) for s in snapshots] == [
        ("5h", "5-hour window", 0.0),
        ("plan", "Weekly", 87.0),
    ]
    assert all(s.plan == "Allegretto" for s in snapshots)


def test_kimi_keeps_distinct_explicit_and_plan_weekly_windows():
    snapshots = kimi._snapshots_from_payload(
        {
            "limits": [
                {
                    "window": {"duration": 300, "timeUnit": "MINUTE"},
                    "detail": {"limit": 100, "used": 10, "resetTime": "2026-07-26T11:45:50Z"},
                },
                {
                    "window": {"duration": 7, "timeUnit": "DAY"},
                    "detail": {"limit": 100, "used": 20, "resetTime": "2026-07-30T00:00:00Z"},
                },
            ],
            "usage": {"limit": 100, "used": 30, "resetTime": "2026-07-30T16:45:50Z"},
        },
        1_785_056_659,
    )

    assert [(s.bucket, s.used_percent, s.resets_at) for s in snapshots] == [
        ("5h", 10.0, 1_785_066_350),
        ("7d", 20.0, 1_785_369_600),
        ("plan", 30.0, 1_785_429_950),
    ]


def test_kimi_static_config_api_key_works(monkeypatch, tmp_path):
    root = tmp_path / ".kimi-code"
    root.mkdir()
    (root / "config.toml").write_text(
        '[providers.kimi-for-coding]\ntype = "kimi"\nbase_url = "https://api.kimi.com/coding/v1"\napi_key = "sk-static"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("KIMI_CODE_HOME", str(root))
    monkeypatch.setenv("KIMI_SHARE_DIR", str(tmp_path / ".kimi"))
    monkeypatch.delenv("KIMI_API_KEY", raising=False)

    def opener(req, timeout=15):
        assert _header(req, "Authorization") == "Bearer sk-static"
        return FakeResponse({"usage": {"limit": 10, "used": 2}})

    snapshots = kimi.collect_kimi_api_snapshots(opener=opener, now=1_782_907_200)
    assert len(snapshots) == 1
    assert snapshots[0].bucket == "plan"
    assert snapshots[0].bucket_label == "Weekly"
    assert snapshots[0].used_percent == 20.0


def test_kimi_rejects_open_platform_payg_endpoint_without_network(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("KIMI_API_KEY", "payg-key")
    monkeypatch.setenv("KIMI_BASE_URL", "https://api.moonshot.ai/v1")
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    monkeypatch.delenv("KIMI_SHARE_DIR", raising=False)

    snapshots = kimi.collect_kimi_api_snapshots(
        opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network called")),
        now=1_782_907_200,
    )

    assert len(snapshots) == 1
    assert snapshots[0].status == "unavailable"
    assert snapshots[0].raw["error"] == "not_kimi_code_endpoint"


def test_grok_oauth_collects_build_billing(monkeypatch, tmp_path):
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(
        json.dumps(
            {
                "https://auth.x.ai::client": {
                    "key": "oauth-access",
                    "auth_mode": "oidc",
                    "oidc_issuer": "https://auth.x.ai",
                    "user_id": "user-42",
                    "email": "user@example.com",
                    "expires_at": "2030-01-01T00:00:00Z",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))

    def opener(req, timeout=15):
        assert req.full_url == grok.GROK_BILLING_URL
        assert _header(req, "Authorization") == "Bearer oauth-access"
        assert _header(req, "X-XAI-Token-Auth") == "xai-grok-cli"
        assert _header(req, "x-userid") == "user-42"
        return FakeResponse(
            {
                "config": {
                    "creditUsagePercent": 32.5,
                    "currentPeriod": {
                        "type": "USAGE_PERIOD_TYPE_WEEKLY",
                        "start": "2026-07-18T00:00:00Z",
                        "end": "2026-07-25T00:00:00Z",
                    },
                },
                "subscriptionTier": "SuperGrok Heavy",
            }
        )

    snapshots = grok.collect_grok_api_snapshots(opener=opener, now=1_782_907_200)

    assert len(snapshots) == 1
    assert snapshots[0].bucket == "7d"
    assert snapshots[0].used_percent == 32.5
    assert snapshots[0].plan == "SuperGrok Heavy"
    assert snapshots[0].account == "user-42"
    assert "user@example.com" not in json.dumps(snapshots[0].raw)


def _grok_auth(tmp_path, monkeypatch):
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(
        json.dumps(
            {
                "https://auth.x.ai::client": {
                    "key": "oauth-access",
                    "auth_mode": "oidc",
                    "oidc_issuer": "https://auth.x.ai",
                    "user_id": "user-7",
                    "expires_at": "2030-01-01T00:00:00Z",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))


def test_grok_absent_credit_percent_is_zero_not_missing(monkeypatch, tmp_path):
    # Real endpoint shape (verified 2026-07-23 against cli-chat-proxy.grok.com and openusage):
    # the credits response is proto3-JSON, which OMITS zero-valued fields. An absent
    # creditUsagePercent means 0% used this week — the card must render at 0%, not vanish as
    # "no_usage". Validity keys off currentPeriod, which is always present.
    _grok_auth(tmp_path, monkeypatch)

    def opener(req, timeout=15):
        return FakeResponse(
            {
                "config": {
                    "currentPeriod": {
                        "type": "USAGE_PERIOD_TYPE_WEEKLY",
                        "start": "2026-07-22T00:00:00+00:00",
                        "end": "2026-07-29T00:00:00+00:00",
                    },
                    "onDemandCap": {"val": 0},
                    "isUnifiedBillingUser": True,
                }
            }
        )

    snapshots = grok.collect_grok_api_snapshots(opener=opener, now=1_782_907_200)

    assert len(snapshots) == 1
    assert snapshots[0].status == "ok"
    assert snapshots[0].bucket == "7d"
    assert snapshots[0].used_percent == 0.0


def test_grok_non_numeric_credit_percent_is_schema_drift_not_zero(monkeypatch, tmp_path):
    # A present-but-non-numeric percent is real drift, not an idle 0 — it must not render a
    # bogus card; the parser reports no_usage so the mismatch is visible.
    _grok_auth(tmp_path, monkeypatch)

    def opener(req, timeout=15):
        return FakeResponse(
            {
                "config": {
                    "creditUsagePercent": "lots",
                    "currentPeriod": {
                        "type": "USAGE_PERIOD_TYPE_WEEKLY",
                        "start": "2026-07-22T00:00:00+00:00",
                        "end": "2026-07-29T00:00:00+00:00",
                    },
                }
            }
        )

    snapshots = grok.collect_grok_api_snapshots(opener=opener, now=1_782_907_200)

    assert len(snapshots) == 1
    assert snapshots[0].status == "unavailable"
    assert snapshots[0].raw.get("error") == "no_usage"


def test_grok_error_snapshot_does_not_persist_email(monkeypatch, tmp_path):
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(
        json.dumps({
            "https://auth.x.ai::client": {
                "key": "expired",
                "auth_mode": "oidc",
                "oidc_issuer": "https://auth.x.ai",
                "user_id": "user-42",
                "email": "user@example.com",
                "expires_at": "2020-01-01T00:00:00Z",
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))

    snapshots = grok.collect_grok_api_snapshots(
        opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network called")),
        now=1_782_907_200,
    )

    assert snapshots[0].status == "stale_token"
    assert "email" not in json.dumps(snapshots[0].raw).lower()
    assert "user@example.com" not in json.dumps(snapshots[0].raw)


def test_grok_plain_api_key_does_not_query_subscription_billing(monkeypatch, tmp_path):
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(
        json.dumps({"xai::api_key": {"key": "xai-payg", "auth_mode": "api_key", "user_id": "user-42"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))

    snapshots = grok.collect_grok_api_snapshots(
        opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network called")),
        now=1_782_907_200,
    )

    assert len(snapshots) == 1
    assert snapshots[0].status == "unavailable"
    assert snapshots[0].raw["error"] == "xai_oauth_not_found"


def test_codex_api_collects_usage_and_reset_credits(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000, "https://api.openai.com/auth": {"chatgpt_account_id": "acct_123"}})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    urls = []
    account_headers = []

    def opener(req, timeout=15):
        urls.append(req.full_url)
        account_headers.append(_header(req, "ChatGPT-Account-Id"))
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "pro",
                    "rate_limit": {"used_percent": 25, "resets_at": "2026-07-01T13:00:00Z"},
                    "additional_rate_limits": [
                        {"used_percent": 40, "resets_at": 1783467600, "window_minutes": 10080},
                    ],
                }
            )
        return FakeResponse(
            {
                "available_count": 2,
                "credits": [
                    {"id": "credit-a", "expires_at": "2026-07-04T00:00:00Z"},
                    {"id": "credit-b", "expires_at": 1783296000},
                ],
            }
        )

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    assert {s.bucket for s in snapshots} == {"5h", "7d", "reset_credits"}
    assert [s.used_percent for s in snapshots if s.bucket == "5h"] == [25.0]
    assert [s.used_percent for s in snapshots if s.bucket == "reset_credits"] == [2.0]
    assert all(s.account == "acct_123" for s in snapshots)
    assert urls == [
        "https://chatgpt.com/backend-api/wham/usage",
        "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits",
    ]
    assert account_headers == ["acct_123", "acct_123"]


def test_codex_api_unwraps_nested_additional_rate_limits(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000, "https://api.openai.com/auth": {"chatgpt_account_id": "acct_123"}})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "pro",
                    "rate_limit": {"used_percent": 25, "resets_at": "2026-07-01T13:00:00Z"},
                    "additional_rate_limits": [
                        {
                            "name": "weekly",
                            "rate_limit": {
                                "used_percent": 40,
                                "resets_at": 1783467600,
                                "window_minutes": 10080,
                            },
                        }
                    ],
                }
            )
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    assert [s.used_percent for s in snapshots if s.bucket == "7d"] == [40.0]


def test_codex_api_resets_at_only_one_percent_is_not_scaled_to_full(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "prolite",
                    "rate_limit": {"used_percent": 1, "resets_at": "2026-07-10T13:10:55Z"},
                }
            )
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_783_674_889)

    primary = next(s for s in snapshots if s.bucket == "5h")
    assert primary.used_percent == 1.0


def test_codex_api_omits_account_header_when_account_unresolved(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    account_headers = []

    def opener(req, timeout=15):
        account_headers.append(_header(req, "ChatGPT-Account-Id"))
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse({"rate_limit": {"used_percent": 10, "resets_at": 1_782_910_800}})
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    assert any(s.bucket == "5h" and s.account == "default" for s in snapshots)
    assert account_headers == [None, None]


def test_codex_api_uses_tokens_account_id_fallback(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(
        json.dumps({"tokens": {"access_token": token, "account_id": "acct_from_tokens"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    account_headers = []

    def opener(req, timeout=15):
        account_headers.append(_header(req, "ChatGPT-Account-Id"))
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse({"rate_limit": {"used_percent": 10, "resets_at": 1_782_910_800}})
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    assert all(s.account == "acct_from_tokens" for s in snapshots)
    assert account_headers == ["acct_from_tokens", "acct_from_tokens"]


def test_codex_api_expired_token_still_attempts_call_and_401_yields_stale_snapshot(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text(
        json.dumps({"tokens": {"access_token": _jwt({"exp": 10, "https://api.openai.com/auth.chatgpt_account_id": "acct"})}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    calls = {"n": 0}

    def opener(_req, timeout=15):
        calls["n"] += 1
        raise HTTPError("https://chatgpt.com/backend-api/wham/usage", 401, "Unauthorized", {}, None)

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1000)

    assert calls["n"] == 1  # the call is attempted despite a locally-expired exp claim
    assert len(snapshots) == 1
    assert snapshots[0].status == "stale_token"
    assert snapshots[0].bucket == "api"


def test_claude_api_parses_limits_shape(monkeypatch, tmp_path):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "token",
                    "expiresAt": 4_000_000_000_000,
                    "subscriptionType": "max",
                    "rateLimitTier": "default_claude_max_5x",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    def opener(req, timeout=15):
        assert req.full_url == "https://api.anthropic.com/api/oauth/usage?cedar_ember=1"
        return FakeResponse(
            {
                "limits": [
                    {"kind": "session", "percent": 75, "resets_at": "2026-07-01T15:00:00Z", "is_active": True},
                    {
                        "kind": "weekly_scoped",
                        "percent": 0.5,
                        "resets_at": 1783467600,
                        "scope": {"model": {"display_name": "Opus"}},
                    },
                ]
            }
        )

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=1_782_907_200)

    assert [(s.bucket, s.bucket_label, s.used_percent) for s in snapshots] == [
        ("session", "Session", 75.0),
        ("weekly_scoped_opus", "Opus", 50.0),
    ]
    assert all(s.plan == "max/default_claude_max_5x" for s in snapshots)


def test_claude_api_integer_percent_one_is_one_percent_not_exhausted(monkeypatch, tmp_path):
    # Live oauth/usage (2026-09-24): session.percent is the integer 1 with severity
    # "normal". Scaling the closed unit interval turned that into 100% used / 0 remaining.
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "token",
                    "expiresAt": 4_000_000_000_000,
                    "subscriptionType": "max",
                    "rateLimitTier": "default_claude_max_20x",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    def opener(req, timeout=15):
        return FakeResponse(
            {
                "limits": [
                    {
                        "kind": "session",
                        "percent": 1,
                        "group": "session",
                        "is_active": True,
                        "severity": "normal",
                        "resets_at": "2026-09-24T11:50:00.295678+00:00",
                    },
                    {
                        "kind": "weekly_all",
                        "percent": 0,
                        "group": "weekly",
                        "is_active": True,
                        "severity": "normal",
                        "resets_at": "2026-09-28T18:00:00.295700+00:00",
                    },
                ]
            }
        )

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=1_790_237_408)
    by_bucket = {s.bucket: s.used_percent for s in snapshots if s.status == "ok"}
    assert by_bucket["session"] == 1.0
    assert by_bucket["weekly_all"] == 0.0


def test_antigravity_api_normalizes_model_quota(monkeypatch, tmp_path):
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (ag_dir / "antigravity-oauth-token").write_text(
        json.dumps(
            {
                "auth_method": "oauth",
                "token": {
                    "access_token": "ya29.token",
                    "refresh_token": "secret-refresh",
                    "expiry": "2096-10-02T07:06:40Z",
                },
                "email": "h@example.com",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)
    authorizations = []

    def opener(req, timeout=15):
        authorizations.append(_header(req, "Authorization"))
        if req.full_url.endswith(":loadCodeAssist"):
            return FakeResponse({"projectId": "project-1"})
        assert req.full_url.endswith(":fetchAvailableModels")
        return FakeResponse(
            {
                "models": {
                    "gemini-3-pro": {
                        "name": "models/gemini-3-pro",
                        "displayName": "Gemini 3 Pro",
                        "quotaInfo": {"remainingFraction": 0.2, "resetTime": "2026-07-02T00:00:00Z"},
                    }
                }
            }
        )

    snapshots = antigravity.collect_antigravity_api_snapshots(opener=opener, now=1_782_907_200)

    assert len(snapshots) == 1
    assert authorizations == ["Bearer ya29.token", "Bearer ya29.token"]
    assert snapshots[0].account == "h@example.com"
    assert snapshots[0].bucket == "models/gemini-3-pro"
    assert snapshots[0].bucket_label == "Gemini 3 Pro"
    assert snapshots[0].used_percent == 80.0
    assert "secret-refresh" not in json.dumps(snapshots[0].raw)
    assert "ya29.token" not in json.dumps(snapshots[0].raw)


def test_antigravity_prefers_current_token_path_and_reads_email_from_id_token(monkeypatch, tmp_path):
    gemini_root = tmp_path / ".gemini"
    ag_dir = gemini_root / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (gemini_root / "jetski-standalone-oauth-token").write_text(
        json.dumps(
            {
                "token": {"access_token": "current-token", "refresh_token": "current-refresh"},
                "id_token": _jwt({"email": "current@example.com"}),
            }
        ),
        encoding="utf-8",
    )
    (ag_dir / "antigravity-oauth-token").write_text(
        json.dumps({"access_token": "legacy-token", "email": "legacy@example.com"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)

    token, meta = antigravity._read_token()

    assert token == "current-token"
    assert meta["email"] == "current@example.com"
    assert meta["path"] == str(gemini_root / "jetski-standalone-oauth-token")
    assert "current-refresh" not in json.dumps(meta)


def test_antigravity_falls_back_to_legacy_token_path(monkeypatch, tmp_path):
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    legacy_path = ag_dir / "antigravity-oauth-token"
    legacy_path.write_text(json.dumps({"access_token": "legacy-token"}), encoding="utf-8")
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)

    token, meta = antigravity._read_token()

    assert token == "legacy-token"
    assert meta["path"] == str(legacy_path)


def test_antigravity_api_null_remaining_with_reset_is_exhausted_window(monkeypatch, tmp_path):
    # When the weekly limit is hit, fetchAvailableModels returns remainingFraction: null
    # alongside a weekly resetTime. The collector must NOT skip these (else the stored
    # snapshot goes stale and the dashboard keeps showing the old 5-hour window) - it
    # treats null remaining as 0% remaining (100% used) so the binding weekly window is
    # still surfaced. Observed live 2026-08-05: gemini-* models return this shape.
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (ag_dir / "antigravity-oauth-token").write_text(
        json.dumps({"access_token": "ya29.token", "email": "h@example.com"}), encoding="utf-8"
    )
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)

    def opener(req, timeout=15):
        if req.full_url.endswith(":loadCodeAssist"):
            return FakeResponse({"projectId": "project-1"})
        return FakeResponse(
            {
                "models": {
                    "gemini-3-pro": {
                        "name": "models/gemini-3-pro",
                        "displayName": "Gemini 3 Pro",
                        "quotaInfo": {"remainingFraction": None, "resetTime": "2026-08-09T07:00:00Z"},
                    },
                    "chat-internal": {
                        "name": "models/chat-internal",
                        "displayName": "Chat Internal",
                        "quotaInfo": {"remainingFraction": 1},
                    },
                }
            }
        )

    snapshots = antigravity.collect_antigravity_api_snapshots(opener=opener, now=1_782_907_200)

    by_bucket = {s.bucket: s for s in snapshots}
    # Exhausted weekly window: null remaining + reset -> 100% used, weekly reset preserved.
    gemini = by_bucket["models/gemini-3-pro"]
    assert gemini.used_percent == 100.0
    assert gemini.resets_at == 1_786_258_800  # 2026-08-09T07:00:00Z
    # Idle model (remainingFraction=1, no reset) is still captured at 0% used.
    assert by_bucket["models/chat-internal"].used_percent == 0.0


def test_antigravity_api_null_remaining_without_reset_is_skipped(monkeypatch, tmp_path):
    # null remainingFraction AND no resetTime carries no quota signal (truly idle/untracked);
    # skip it rather than fabricating 100% used.
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (ag_dir / "antigravity-oauth-token").write_text(
        json.dumps({"access_token": "ya29.token"}), encoding="utf-8"
    )
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)

    def opener(req, timeout=15):
        if req.full_url.endswith(":loadCodeAssist"):
            return FakeResponse({"projectId": "project-1"})
        return FakeResponse(
            {"models": {"mystery": {"name": "models/mystery", "quotaInfo": {"remainingFraction": None}}}}
        )

    snapshots = antigravity.collect_antigravity_api_snapshots(opener=opener, now=1_782_907_200)
    assert snapshots[0].status == "unavailable"
    assert snapshots[0].raw.get("error") == "no_models"


def test_antigravity_api_non_dict_quota_info_does_not_crash(monkeypatch, tmp_path):
    # Schema drift: if quota_info is present but not a dict (and quotaInfo is absent), the
    # collector must skip the model without raising AttributeError. The reset-time lookup is
    # hoisted outside the try, so a non-dict fallback would 500 the whole refresh otherwise.
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (ag_dir / "antigravity-oauth-token").write_text(
        json.dumps({"access_token": "ya29.token"}), encoding="utf-8"
    )
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)

    def opener(req, timeout=15):
        if req.full_url.endswith(":loadCodeAssist"):
            return FakeResponse({"projectId": "project-1"})
        return FakeResponse(
            {
                "models": {
                    "drift": {"name": "models/drift", "quota_info": "not-a-dict"},
                    "ok": {"name": "models/ok", "quotaInfo": {"remainingFraction": 0.5}},
                }
            }
        )

    snapshots = antigravity.collect_antigravity_api_snapshots(opener=opener, now=1_782_907_200)
    # The malformed model is skipped; the well-formed one still parses.
    buckets = {s.bucket for s in snapshots if s.status == "ok"}
    assert "models/ok" in buckets
    assert "models/drift" not in buckets


def test_antigravity_nested_expired_token_still_attempts_call_and_401_is_stale_without_secret_raw(monkeypatch, tmp_path):
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (ag_dir / "antigravity-oauth-token").write_text(
        json.dumps(
            {
                "auth_method": "oauth",
                "token": {
                    "access_token": "ya29.token",
                    "refresh_token": "secret-refresh",
                    "expiry": "2020-01-01T00:00:00Z",
                },
                "email": "h@example.com",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)
    calls = {"n": 0}

    def opener(_req, timeout=15):
        calls["n"] += 1
        raise HTTPError("https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist", 401, "Unauthorized", {}, None)

    snapshots = antigravity.collect_antigravity_api_snapshots(opener=opener, now=1_782_907_200)

    assert calls["n"] == 1
    assert snapshots[0].status == "stale_token"
    assert snapshots[0].account == "h@example.com"
    raw = json.dumps(snapshots[0].raw)
    assert "secret-refresh" not in raw
    assert "ya29.token" not in raw


def test_antigravity_http_401_is_stale_token(monkeypatch, tmp_path):
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (ag_dir / "antigravity-oauth-token").write_text(json.dumps({"access_token": "ya29.token"}), encoding="utf-8")
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)

    def opener(_req, timeout=15):
        raise HTTPError("https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist", 401, "Unauthorized", {}, None)

    snapshots = antigravity.collect_antigravity_api_snapshots(opener=opener, now=1_782_907_200)

    assert snapshots[0].status == "stale_token"


def test_codex_http_403_is_stale_token(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000, "https://api.openai.com/auth.chatgpt_account_id": "acct_123"})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(_req, timeout=15):
        raise HTTPError("https://chatgpt.com/backend-api/wham/usage", 403, "Forbidden", {}, None)

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    assert snapshots[0].status == "stale_token"


def test_codex_retries_transient_http_error_once(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000, "https://api.openai.com/auth.chatgpt_account_id": "acct_123"})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    calls = {"usage": 0}

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            calls["usage"] += 1
            if calls["usage"] == 1:
                raise HTTPError(req.full_url, 500, "Server Error", {}, None)
            return FakeResponse({"rate_limits": {"primary": {"used_percent": 10, "resets_at": 1_782_910_800, "limit_window_seconds": 18000}}})
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    assert calls["usage"] == 2
    assert any(s.bucket == "5h" and s.status == "ok" for s in snapshots)


def test_antigravity_does_not_retry_rate_limit(monkeypatch, tmp_path):
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (ag_dir / "antigravity-oauth-token").write_text(json.dumps({"access_token": "ya29.token"}), encoding="utf-8")
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)
    calls = {"load": 0}

    def opener(req, timeout=15):
        if req.full_url.endswith(":loadCodeAssist"):
            calls["load"] += 1
            raise HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        return FakeResponse(
            {
                "models": [
                    {
                        "name": "models/gemini-3-pro",
                        "displayName": "Gemini 3 Pro",
                        "quotaInfo": {"remainingFraction": 0.2, "resetTime": "2026-07-02T00:00:00Z"},
                    }
                ]
            }
        )

    snapshots = antigravity.collect_antigravity_api_snapshots(opener=opener, now=1_782_907_200)

    assert calls["load"] == 1
    assert snapshots[0].status == "fetch_error"


def _load_quota_fixture(name: str) -> dict:
    path = _FIXTURE_DIR / name
    if not path.exists():
        pytest.skip(f"frozen fixture {path} not present (run scripts/probe_quota_endpoints.py)")
    return json.loads(path.read_text(encoding="utf-8"))


def test_codex_usage_frozen_fixture_parses(monkeypatch, tmp_path):
    usage = _load_quota_fixture("codex_usage.json")
    credits = _load_quota_fixture("codex_reset_credits.json")
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        return FakeResponse(usage if req.full_url.endswith("/wham/usage") else credits)

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    by_bucket = {s.bucket: s for s in snapshots if s.bucket in {"5h", "7d"}}
    assert by_bucket["5h"].used_percent == 99.0
    assert by_bucket["7d"].used_percent == 40.0
    assert all(s.plan == "prolite" for s in snapshots if s.bucket in {"5h", "7d"})
    spark_5h = next(s for s in snapshots if s.bucket == "codex_bengalfox_5h")
    assert spark_5h.bucket_label == "GPT-5.3-Codex-Spark · 5-hour"
    assert spark_5h.used_percent == 6.0
    spark_7d = next(s for s in snapshots if s.bucket == "codex_bengalfox_7d")
    assert spark_7d.bucket_label == "GPT-5.3-Codex-Spark · 7-day"
    assert spark_7d.used_percent == 2.0
    reset = next(s for s in snapshots if s.bucket == "reset_credits")
    assert reset.used_percent == 3.0
    assert all(s.status != "fetch_error" for s in snapshots)


def test_codex_usage_nested_primary_secondary_windows_parse_inline(monkeypatch, tmp_path):
    """Pins the real wham/usage nested-window parsing contract independent of the fixture file."""
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "pro",
                    "rate_limit": {
                        "allowed": True,
                        "limit_reached": False,
                        "primary_window": {
                            "limit_window_seconds": 18000,
                            "reset_after_seconds": 100,
                            "reset_at": 1_782_910_800,
                            "used_percent": 55,
                        },
                        "secondary_window": {
                            "limit_window_seconds": 604800,
                            "reset_after_seconds": 200,
                            "reset_at": 1_783_467_600,
                            "used_percent": 33,
                        },
                    },
                }
            )
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    by_bucket = {s.bucket: s for s in snapshots if s.bucket in {"5h", "7d"}}
    assert by_bucket["5h"].used_percent == 55.0
    assert by_bucket["5h"].resets_at == 1_782_910_800
    assert by_bucket["7d"].used_percent == 33.0
    assert by_bucket["7d"].resets_at == 1_783_467_600
    assert all(s.plan == "pro" for s in by_bucket.values())


def test_codex_usage_classifies_single_weekly_primary_by_duration(monkeypatch, tmp_path):
    """A temporary weekly-only response must not synthesize or mislabel a 5h window."""
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "prolite",
                    "rate_limit": {
                        "primary_window": {
                            "limit_window_seconds": 604800,
                            "reset_at": 1_784_365_006,
                            "used_percent": 61,
                        },
                        "secondary_window": None,
                    },
                    "additional_rate_limits": [
                        {
                            "limit_name": "GPT-5.3-Codex-Spark",
                            "metered_feature": "codex_bengalfox",
                            "rate_limit": {
                                "primary_window": {
                                    "limit_window_seconds": 604800,
                                    "reset_at": 1_784_399_038,
                                    "used_percent": 32,
                                },
                                "secondary_window": None,
                            },
                        }
                    ],
                }
            )
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_783_880_575)
    by_bucket = {snapshot.bucket: snapshot for snapshot in snapshots}

    assert "5h" not in by_bucket
    assert by_bucket["7d"].used_percent == 61.0
    assert by_bucket["7d"].resets_at == 1_784_365_006
    assert "codex_bengalfox_5h" not in by_bucket
    assert by_bucket["codex_bengalfox_7d"].used_percent == 32.0
    assert by_bucket["codex_bengalfox_7d"].resets_at == 1_784_399_038


@pytest.mark.parametrize("with_duration", [False, True])
def test_codex_usage_plural_single_primary_is_weekly(monkeypatch, tmp_path, with_duration):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    weekly = {"used_percent": 61, "resets_at": 1_784_365_006}
    if with_duration:
        weekly["limit_window_seconds"] = 604800

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse({"plan_type": "prolite", "rate_limits": {"primary": weekly}})
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_783_880_575)
    by_bucket = {snapshot.bucket: snapshot for snapshot in snapshots}

    assert "5h" not in by_bucket
    assert by_bucket["7d"].used_percent == 61.0


def test_codex_metered_single_primary_without_duration_is_weekly(monkeypatch, tmp_path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "prolite",
                    "rate_limit": {"used_percent": 5, "resets_at": 1_783_898_575},
                    "additional_rate_limits": [
                        {
                            "limit_name": "GPT-5.3-Codex-Spark",
                            "metered_feature": "codex_bengalfox",
                            "rate_limit": {
                                "primary_window": {"used_percent": 32, "resets_at": 1_784_399_038},
                                "secondary_window": None,
                            },
                        }
                    ],
                }
            )
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_783_880_575)
    by_bucket = {snapshot.bucket: snapshot for snapshot in snapshots}

    assert by_bucket["5h"].used_percent == 5.0
    assert "codex_bengalfox_5h" not in by_bucket
    assert by_bucket["codex_bengalfox_7d"].used_percent == 32.0


def test_codex_usage_nested_one_percent_is_not_scaled_to_full(monkeypatch, tmp_path):
    """Real wham/usage uses a 0-100 percent scale; 1 means 1%, not a unit fraction."""
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "prolite",
                    "rate_limit": {
                        "primary_window": {
                            "limit_window_seconds": 18000,
                            "reset_after_seconds": 13975,
                            "reset_at": 1_783_689_055,
                            "used_percent": 1,
                        },
                        "secondary_window": {
                            "limit_window_seconds": 604800,
                            "reset_after_seconds": 600775,
                            "reset_at": 1_784_275_855,
                            "used_percent": 0,
                        },
                    },
                }
            )
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_783_674_889)

    primary = next(s for s in snapshots if s.bucket == "5h")
    assert primary.used_percent == 1.0


def test_codex_usage_zero_percent_started_window_keeps_reset(monkeypatch, tmp_path):
    """A window reading 0% keeps its reset once its timer has started.

    The weekly window mirrors a live 2026-12-18 reading: 0% used, but
    ``reset_after_seconds`` was a day short of the full week and counting down, so the
    reset was real. The 5-hour window is idle (``reset_after_seconds`` equals the window),
    so its reset is a placeholder and stays nulled. The countdown, not ``reset_at - now``,
    decides: this machine's clock runs 10 minutes ahead here, which would otherwise make
    the idle window's placeholder look like a started one.
    """
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    server_now = 1_797_585_518
    local_now = server_now + 600

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "plus",
                    "rate_limit": {
                        "primary_window": {
                            "limit_window_seconds": 18000,
                            "reset_after_seconds": 18000,
                            "reset_at": server_now + 18000,
                            "used_percent": 0,
                        },
                        "secondary_window": {
                            "limit_window_seconds": 604800,
                            "reset_after_seconds": 505678,
                            "reset_at": server_now + 505678,
                            "used_percent": 0,
                        },
                    },
                }
            )
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=local_now)
    by_bucket = {snapshot.bucket: snapshot for snapshot in snapshots}

    assert by_bucket["7d"].used_percent == 0.0
    assert by_bucket["7d"].resets_at == server_now + 505678
    assert by_bucket["5h"].used_percent == 0.0
    assert by_bucket["5h"].resets_at is None


def test_antigravity_models_frozen_fixture_parses(monkeypatch, tmp_path):
    assist = _load_quota_fixture("antigravity_loadcodeassist.json")
    models = _load_quota_fixture("antigravity_models.json")
    ag_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_dir.mkdir(parents=True)
    (ag_dir / "antigravity-oauth-token").write_text(json.dumps({"access_token": "ya29.token"}), encoding="utf-8")
    monkeypatch.setattr(antigravity.clientpaths, "antigravity_cli_dir", lambda: ag_dir)

    def opener(req, timeout=15):
        return FakeResponse(assist if req.full_url.endswith(":loadCodeAssist") else models)

    snapshots = antigravity.collect_antigravity_api_snapshots(opener=opener, now=1_782_907_200)

    assert snapshots
    assert all(s.status != "fetch_error" for s in snapshots)
    # The recorded exhausted-weekly entry (remainingFraction: null + resetTime) must be
    # captured as 100% used with its weekly reset, not skipped - pinning the inference to
    # the frozen fixture, not just the hand-written mock in test_antigravity_api_null_*.
    exhausted = next(
        s for s in snapshots if s.bucket == "gemini-2.5-pro-weekly-exhausted"
    )
    assert exhausted.used_percent == 100.0
    assert exhausted.resets_at == 1_786_258_800  # 2026-08-09T07:00:00Z


def test_claude_plan_label_normalized(monkeypatch, tmp_path):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    cases = [
        ({"subscriptionType": "max", "rateLimitTier": "default_claude_max_5x"}, "Max 5x"),
        ({"subscriptionType": "max", "rateLimitTier": "default_claude_max_20x"}, "Max 20x"),
        ({"subscriptionType": "pro"}, "Pro"),
    ]
    for oauth, expected in cases:
        (claude_dir / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "token", **oauth}}), encoding="utf-8"
        )
        assert claude.read_claude_plan()["plan"] == expected, expected


def test_claude_api_tolerates_non_dict_scope(monkeypatch, tmp_path):
    # Regression: a string (or otherwise non-dict) scope must not raise AttributeError and
    # escape the collector as a 500 — the entry falls back to its kind label and other
    # well-formed limits still parse.
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "token", "subscriptionType": "max"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    def opener(req, timeout=15):
        return FakeResponse(
            {
                "limits": [
                    {"kind": "session", "percent": 60, "scope": "everything"},  # scope is a str
                    {"kind": "weekly", "percent": 20, "scope": {"model": "not-a-dict"}},
                ]
            }
        )

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=1_782_907_200)

    assert [(s.bucket, s.used_percent) for s in snapshots] == [("session", 60.0), ("weekly", 20.0)]


# 2026-09-23T12:00Z: inside the captured grant's window (starts 09-22 16:00Z, ends 10-22 16:00Z).
_RESETS_NOW = 1_790_164_800
_RESETS_ENDS_AT = 1_792_684_800
_CLAUDE_WINDOWS = {"limits": [{"kind": "session", "percent": 6, "resets_at": "2026-09-23T15:40:00Z"}]}


def _claude_install(tmp_path, monkeypatch, name: str = ".claude"):
    claude_dir = tmp_path / name
    claude_dir.mkdir()
    (claude_dir / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "token",
                    "expiresAt": 4_000_000_000_000,
                    "subscriptionType": "team",
                    "rateLimitTier": "default_claude_max_5x",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    return claude_dir


def test_claude_api_requests_limit_resets_as_the_cli_surface(monkeypatch, tmp_path):
    # Anthropic keys the reset program's surface on the User-Agent: Python's default one is
    # answered `ineligible_reason: "surface"` with no grants. The request has to carry the
    # CLI's prefix, and still names tokdash after it.
    _claude_install(tmp_path, monkeypatch)
    seen = []

    def opener(req, timeout=15):
        seen.append(req)
        return FakeResponse(_CLAUDE_WINDOWS)

    claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    assert [req.full_url for req in seen] == ["https://api.anthropic.com/api/oauth/usage?cedar_ember=1"]
    user_agent = _header(seen[0], "User-Agent")
    assert user_agent.startswith("claude-cli/")
    assert "(external, cli)" in user_agent
    assert "tokdash/" in user_agent
    assert "skip_spend" not in seen[0].full_url


def test_claude_api_stores_captured_limit_resets_block(monkeypatch, tmp_path):
    block = _load_quota_fixture("claude_limit_resets.json")
    _claude_install(tmp_path, monkeypatch)

    def opener(req, timeout=15):
        return FakeResponse({**_CLAUDE_WINDOWS, "cedar_ember": block})

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    assert [s.bucket for s in snapshots] == ["session", "reset_credits"]
    reset = snapshots[-1]
    assert (reset.provider, reset.account, reset.source, reset.status) == ("claude", "default", "claude_api", "ok")
    assert reset.used_percent == 1.0  # a COUNT of resets, the Codex convention
    assert reset.resets_at is None
    assert reset.plan == "team/default_claude_max_5x"
    assert reset.raw == {"limit_resets": block}


def test_summarize_limit_resets_maps_the_captured_grant():
    block = _load_quota_fixture("claude_limit_resets.json")

    assert claude.summarize_limit_resets(block, now=_RESETS_NOW) == {
        "available_count": 1,
        "credits": [
            {
                "id": "<redacted>",
                "title": "Claude Opus 5.5 launch: one usage-limit reset for Team members",
                "expires_at": _RESETS_ENDS_AT,
                "resets_left": 1,
                "clears": ["five_hour", "seven_day", "seven_day_overage_included"],
                "status": "available",
            }
        ],
    }
    # Past `ends_at` the grant is no longer offered, even from a stored row.
    assert claude.summarize_limit_resets(block, now=_RESETS_ENDS_AT) == {"available_count": 0, "credits": []}


def test_summarize_limit_resets_counts_only_spendable_grants():
    def grant(grant_id, **fields):
        return {"id": grant_id, "label": "", "resets_left": 1, **fields}

    block = {
        "eligible": True,
        "grants": [
            grant("late", resets_left=2, ends_at="2026-10-30T00:00:00Z"),
            grant("soon", ends_at="2026-09-30T00:00:00Z"),
            grant("paused", paused=True),
            grant("spent", resets_left=0),
            grant("future", starts_at="2026-10-01T00:00:00Z"),
            grant("expired", ends_at="2026-09-01T00:00:00Z"),
            grant("junk", resets_left="many"),
            "not-a-grant",
        ],
    }

    summary = claude.summarize_limit_resets(block, now=_RESETS_NOW)

    assert summary["available_count"] == 3
    # Soonest expiry first; an empty label is left for the renderer's own fallback.
    assert [(c["id"], c["title"]) for c in summary["credits"]] == [("soon", None), ("late", None)]


def test_an_absurd_reset_count_does_not_kill_the_poll(monkeypatch, tmp_path):
    # `json.loads` builds a 400-digit integer happily; its float() is an OverflowError that
    # would escape `collect_network_snapshots` and cost every provider the cycle.
    _claude_install(tmp_path, monkeypatch)
    block = {"eligible": True, "grants": [{"id": "junk", "resets_left": int("9" * 400)}, {"id": "ok", "resets_left": 1}]}

    def opener(req, timeout=15):
        return FakeResponse({**_CLAUDE_WINDOWS, "cedar_ember": block})

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    assert [(s.bucket, s.used_percent) for s in snapshots] == [("session", 6.0), ("reset_credits", 1.0)]


@pytest.mark.parametrize("block", [None, "surface", ["grants"]])
def test_summarize_limit_resets_ignores_non_blocks(block):
    assert claude.summarize_limit_resets(block, now=_RESETS_NOW) is None


@pytest.mark.parametrize("extra", [{}, {"cedar_ember": None}])
def test_claude_api_writes_no_reset_row_without_a_block(monkeypatch, tmp_path, extra):
    _claude_install(tmp_path, monkeypatch)

    def opener(req, timeout=15):
        return FakeResponse({**_CLAUDE_WINDOWS, **extra})

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    assert [s.bucket for s in snapshots] == ["session"]


def test_claude_api_writes_zero_reset_row_for_an_ineligible_account(monkeypatch, tmp_path):
    # The block most installs get. Its zero-count row is how a withdrawn batch stops
    # looking current; `quota_state` shows nothing for it.
    _claude_install(tmp_path, monkeypatch)
    block = {"eligible": False, "ineligible_reason": "surface", "grants": [], "event_props": None}

    def opener(req, timeout=15):
        return FakeResponse({**_CLAUDE_WINDOWS, "cedar_ember": block})

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    reset = next(s for s in snapshots if s.bucket == "reset_credits")
    assert reset.used_percent == 0.0


def test_claude_api_keeps_no_limits_status_beside_the_reset_row(monkeypatch, tmp_path):
    _claude_install(tmp_path, monkeypatch)
    block = _load_quota_fixture("claude_limit_resets.json")

    def opener(req, timeout=15):
        return FakeResponse({"cedar_ember": block})

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    assert [(s.bucket, s.status) for s in snapshots] == [("api", "unavailable"), ("reset_credits", "ok")]


def test_claude_api_retries_plain_url_once_when_the_flag_is_rejected(monkeypatch, tmp_path):
    _claude_install(tmp_path, monkeypatch)
    urls = []

    def opener(req, timeout=15):
        urls.append(req.full_url)
        if "cedar_ember" in req.full_url:
            raise HTTPError(req.full_url, 400, "Bad Request", {}, None)
        return FakeResponse(_CLAUDE_WINDOWS)

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    assert urls == [claude.CLAUDE_USAGE_URL_WITH_RESETS, claude.CLAUDE_USAGE_URL]
    assert [(s.bucket, s.status) for s in snapshots] == [("session", "ok")]


@pytest.mark.parametrize(("code", "status"), [(401, "stale_token"), (403, "stale_token"), (429, "fetch_error")])
def test_claude_api_does_not_retry_plain_url_for_auth_or_rate_limit(monkeypatch, tmp_path, code, status):
    # 401/403 are the sign-in, not the flag. 429 is Anthropic asking for less traffic, so a
    # second request would be exactly the wrong answer.
    _claude_install(tmp_path, monkeypatch)
    urls = []

    def opener(req, timeout=15):
        urls.append(req.full_url)
        raise HTTPError(req.full_url, code, "nope", {}, None)

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    assert urls == [claude.CLAUDE_USAGE_URL_WITH_RESETS]
    assert [(s.bucket, s.status) for s in snapshots] == [("api", status)]


def _anthropic_http_error(url, code, reason, body):
    return HTTPError(url, code, reason, {}, io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode()))


@pytest.mark.parametrize(
    ("code", "body", "status", "error"),
    [
        # The network, not the sign-in: the body Anthropic sends a request from a network it
        # refuses, captured 2026-11-21 on a direct connection whose token worked by proxy.
        (
            403,
            {"error": {"type": "forbidden", "message": "Request not allowed"}},
            "network_blocked",
            "HTTP 403: Request not allowed",
        ),
        # The documented token failures still ask the user to sign in again.
        (
            403,
            {"type": "error", "error": {"type": "permission_error", "message": "OAuth token does not meet scope requirement user:profile"}},
            "stale_token",
            "HTTP 403: OAuth token does not meet scope requirement user:profile",
        ),
        (
            401,
            {"type": "error", "error": {"type": "authentication_error", "message": "OAuth token has expired."}},
            "stale_token",
            "HTTP 401: OAuth token has expired.",
        ),
        # A 401 is the sign-in whatever its body says.
        (401, {"error": {"type": "forbidden", "message": "Request not allowed"}}, "stale_token", "HTTP 401: Request not allowed"),
        # A body that is not Anthropic's shape leaves the status code to decide, as before.
        (403, b"<html><body>403 Forbidden</body></html>", "stale_token", "HTTP 403: Forbidden"),
        (403, {"error": "forbidden"}, "stale_token", "HTTP 403: Forbidden"),
        (500, {"error": {"type": "api_error", "message": "Internal server error"}}, "fetch_error", "HTTP 500: Internal server error"),
    ],
)
def test_claude_api_403_from_a_refused_network_is_not_an_expired_sign_in(monkeypatch, tmp_path, code, body, status, error):
    _claude_install(tmp_path, monkeypatch)
    monkeypatch.setattr(claude.time, "sleep", lambda _seconds: None)
    urls = []

    def opener(req, timeout=15):
        urls.append(req.full_url)
        raise _anthropic_http_error(req.full_url, code, "Forbidden" if code == 403 else "nope", body)

    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW)

    assert [(s.bucket, s.status, s.raw["error"]) for s in snapshots] == [("api", status, error)]
    # A refused network is not the reset flag either, so it costs no second URL.
    assert set(urls) == {claude.CLAUDE_USAGE_URL_WITH_RESETS}


def test_claude_api_reset_row_is_unprefixed_for_a_sibling_install(monkeypatch, tmp_path):
    # Windows are prefixed per install so two subscriptions never share a chart series; an
    # inventory row is in no series, and the `reset_credits` guards match that exact id.
    sibling = _claude_install(tmp_path, monkeypatch, ".claude-academic")
    block = _load_quota_fixture("claude_limit_resets.json")

    def opener(req, timeout=15):
        return FakeResponse({**_CLAUDE_WINDOWS, "cedar_ember": block})

    profile = claude.ClaudeProfile("academic", sibling)
    snapshots = claude.collect_claude_api_snapshots(opener=opener, now=_RESETS_NOW, profiles=[profile])

    assert [(s.account, s.bucket) for s in snapshots] == [
        ("academic", "academic_session"),
        ("academic", "reset_credits"),
    ]


def test_codex_api_keeps_windows_when_reset_credits_fails(monkeypatch, tmp_path):
    # Regression: a failing reset-credits call must NOT discard the usage windows already
    # fetched. The cycle degrades to "no reset_credits snapshot", keeping 5h/7d.
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000, "https://api.openai.com/auth": {"chatgpt_account_id": "acct_123"}})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(
                {
                    "plan_type": "pro",
                    "rate_limits": {
                        "primary": {"used_percent": 25, "resets_at": 1_783_024_796},
                        "secondary": {"used_percent": 50, "resets_at": 1_783_421_214},
                    },
                }
            )
        raise HTTPError(req.full_url, 500, "Server Error", {}, None)

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    buckets = {s.bucket for s in snapshots}
    assert "5h" in buckets and "7d" in buckets  # windows preserved despite credits failure
    assert "reset_credits" not in buckets


_CODEX_W5H = {"used_percent": 11, "resets_at": 1_782_910_800, "limit_window_seconds": 18000}
_CODEX_W7D = {"used_percent": 61, "resets_at": 1_784_365_006, "limit_window_seconds": 604800}
_CODEX_W5H_ND = {"used_percent": 12, "resets_at": 1_782_910_800}
_CODEX_WEIRD = {"used_percent": 33, "resets_at": 1_782_910_800, "limit_window_seconds": 99999}


def _codex_api_window_roundtrip_cases() -> list:
    def usage(rate_limit_fields: dict) -> dict:
        return {"plan_type": "pro", **rate_limit_fields}

    return [
        pytest.param(
            usage({"rate_limits": {"primary": dict(_CODEX_W5H), "secondary": dict(_CODEX_W7D)}}),
            id="plural_both_normal",
        ),
        pytest.param(
            usage({"rate_limits": {"primary": dict(_CODEX_W7D), "secondary": dict(_CODEX_W5H)}}),
            id="plural_both_swapped_by_duration",
        ),
        pytest.param(
            usage({"rate_limits": {"primary": dict(_CODEX_W5H)}}),
            id="plural_single_primary_5h_duration",
        ),
        pytest.param(
            usage({"rate_limits": {"primary": dict(_CODEX_W5H_ND)}}),
            id="plural_single_primary_no_duration",
        ),
        pytest.param(
            usage({"rate_limits": {"secondary": dict(_CODEX_W7D)}}),
            id="plural_single_secondary_7d",
        ),
        pytest.param(
            usage({"rate_limits": {"primary": dict(_CODEX_W5H), "secondary": dict(_CODEX_WEIRD)}}),
            id="plural_one_recognized_one_unknown_duration",
        ),
        pytest.param(
            usage({"rate_limit": {"primary_window": dict(_CODEX_W5H), "secondary_window": dict(_CODEX_W7D)}}),
            id="nested_single_both",
        ),
        pytest.param(
            usage({"rate_limit": {"primary_window": dict(_CODEX_W5H_ND)}}),
            id="nested_single_primary_only_no_duration",
        ),
        pytest.param(
            usage({"rate_limit": {"used_percent": 7, "resets_at": 1_782_910_800}}),
            id="flat_legacy_rate_limit",
        ),
        pytest.param(
            usage(
                {
                    "rate_limit": {"used_percent": 5, "resets_at": 1_783_898_575},
                    "additional_rate_limits": [
                        {
                            "limit_name": "Spark",
                            "metered_feature": "codex_bengalfox",
                            "rate_limit": {
                                "primary_window": dict(_CODEX_W5H),
                                "secondary_window": dict(_CODEX_W7D),
                            },
                        }
                    ],
                }
            ),
            id="metered_both",
        ),
        pytest.param(
            usage(
                {
                    "rate_limit": {"used_percent": 5, "resets_at": 1_783_898_575},
                    "additional_rate_limits": [
                        {
                            "limit_name": "Spark",
                            "metered_feature": "codex_bengalfox",
                            "rate_limit": {
                                "primary_window": dict(_CODEX_W5H_ND),
                                "secondary_window": None,
                            },
                        }
                    ],
                }
            ),
            id="metered_single_primary_no_duration",
        ),
        pytest.param(
            usage(
                {
                    "rate_limit": {"used_percent": 5, "resets_at": 1_783_898_575},
                    "additional_rate_limits": [
                        {
                            "limit_name": "Spark",
                            "metered_feature": "codex_bengalfox",
                            "rate_limit": {
                                "primary_window": dict(_CODEX_W5H),
                                "secondary_window": None,
                            },
                        }
                    ],
                }
            ),
            id="metered_single_primary_5h",
        ),
    ]


@pytest.mark.parametrize("usage_payload", _codex_api_window_roundtrip_cases())
def test_codex_api_window_used_percent_round_trips_from_raw(monkeypatch, tmp_path, usage_payload):
    """The WRITE path (collect_codex_api_snapshots) and the RE-DERIVE path
    (_codex_window_used_percent_from_raw) must classify every live-usage window into the
    same bucket. If they disagree, a store re-derive after replay would silently diverge
    from what was written, which is exactly the shape of bug that causes double-counting.

    NOTE: deliberately excludes the "legacy unsuffixed additional_rate_limits" shape (a
    metered item with a top-level used_percent and no primary_window/secondary_window).
    That shape synthesizes the main "7d" bucket's value from additional_rate_limits, which
    usage_store.py documents as NOT re-derivable from a snapshot's own raw ("A 7d row's
    value came from additional_rate_limits, so it cannot be re-derived from here"). Asserting
    round-trip equality there would fail on that intended, documented behavior rather than a
    real bug, so it is left out of this parametrization on purpose.
    """
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    token = _jwt({"exp": 4_000_000_000})
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def opener(req, timeout=15):
        if req.full_url.endswith("/wham/usage"):
            return FakeResponse(usage_payload)
        return FakeResponse({"available_count": 0, "credits": []})

    snapshots = codex.collect_codex_api_snapshots(opener=opener, now=1_782_907_200)

    saw = 0
    for snap in snapshots:
        if snap.source != "codex_api" or snap.status != "ok" or snap.bucket == "reset_credits":
            continue
        if snap.used_percent is None:
            continue
        assert _codex_window_used_percent_from_raw(snap.bucket, json.dumps(snap.raw)) == snap.used_percent
        saw += 1

    # Guards against a future refactor that silently stops producing snapshots (e.g. an
    # opener/bucket-filter mismatch) making this test vacuously pass with zero assertions.
    assert saw >= 1


def test_kimi_rejects_token_exfil_host_without_network(monkeypatch, tmp_path):
    # Regression (#2): a base_url whose HOST isn't exactly api.kimi.com must not receive the
    # bearer token, even when the path embeds "api.kimi.com/coding".
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi")
    monkeypatch.setenv("KIMI_BASE_URL", "https://evil.example/api.kimi.com/coding/v1")
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    monkeypatch.delenv("KIMI_SHARE_DIR", raising=False)

    snaps = kimi.collect_kimi_api_snapshots(
        opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network called")),
        now=1_782_907_200,
    )
    assert len(snaps) == 1
    assert snaps[0].status == "unavailable"
    assert snaps[0].raw["error"] == "not_kimi_code_endpoint"


def test_minimax_rejects_untrusted_host_without_network(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("MINIMAX_API_KEY", "mm-key")
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://evil.example/v1")

    snaps = minimax.collect_minimax_api_snapshots(
        opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network called")),
        now=1_782_907_200,
    )
    assert any(s.status == "unavailable" and s.raw.get("error") == "untrusted_endpoint" for s in snaps)
