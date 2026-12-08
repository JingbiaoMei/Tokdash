from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError
import urllib.parse
import urllib.request

from ... import clientpaths
from . import config as quota_config
from .codex import _parse_time
from .credential_sources import discover_external_credentials, endpoint_host_allowed, minimax_code_auth_paths
from .types import QuotaSnapshot

# MiniMax's own global + mainland-China hosts. Exact host + HTTPS is required before the
# bearer token is attached, so a crafted/misconfigured base_url can't exfiltrate it.
_ALLOWED_HOSTS = frozenset(
    {"api.minimax.io", "api.minimaxi.com", "www.minimax.io", "www.minimaxi.com", "platform.minimax.io"}
)
# Which backend a host serves. A credential's region label can be wrong (a key pointed at
# the China host by ``MINIMAX_BASE_URL`` with no region set is labelled ``global``), and
# the MiniMax Code fallback has to know which account a credential actually measured.
_HOST_REGIONS = {
    "api.minimax.io": "global",
    "www.minimax.io": "global",
    "platform.minimax.io": "global",
    "api.minimaxi.com": "cn",
    "www.minimaxi.com": "cn",
}


@dataclass(frozen=True)
class _Credential:
    token: str
    region: str
    base_url: str
    source: str
    expires_at: int | None = None
    coding_plan: bool = False


_REGION_BASE_URLS = {
    "global": "https://api.minimax.io",
    "cn": "https://api.minimaxi.com",
}

# MiniMax Code (`mcode`) signs in with the subscribed account instead of an API key, so
# its own OAuth store is the only credential on that path. The path, query and response
# shape follow MiniMax's public client (MiniMax-AI/minimax-code,
# packages/local-runtime-v2/src/service/subscription-quota/transport.ts). That client's
# production origins are www.minimaxi.com (cn) and platform.minimax.io (en). `cn` uses
# api.minimaxi.com, which answered a production sign-in live; `en` has not been tested
# against any host, so it uses the client's own production origin. Only the production
# build is read: the client sends dev/test/staging sign-ins to a staging origin.
_MCODE_BUILD = "prod"
_MCODE_REGIONS = {"cn": "cn", "en": "global"}
_MCODE_BASE_URLS = {"cn": "https://api.minimaxi.com", "global": "https://platform.minimax.io"}
_MCODE_QUERY = "business=Agent&device_platform=desktop"


def _config_path():
    return clientpaths.minimax_cli_root() / "config.json"


def _read_config() -> dict[str, Any]:
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _oauth_expiry(value: Any) -> int | None:
    return _parse_time(value)


def _host_region(base_url: str) -> str | None:
    try:
        host = urllib.parse.urlsplit(base_url).hostname
    except ValueError:
        return None
    return _HOST_REGIONS.get((host or "").lower())


def _mcode_selected_region(root) -> str | None:
    """The region directory MiniMax Code is signed in to, from ``preferences/mcode-region.json``.

    Switching region signs in to the new region without signing out of the old one, and
    only the selected region's token is refreshed from then on (packages/tui/src/auth/
    application.ts, region-preference.ts). The other directory keeps a token that expired
    and never comes back, so it must not be polled.
    """
    try:
        data = json.loads((root / "preferences" / "mcode-region.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("regions"), dict):
        return None
    selected = data["regions"].get(_MCODE_BUILD)
    return selected if selected in _MCODE_REGIONS else None


def _expiry_seconds(expires_ms: Any) -> int | None:
    if isinstance(expires_ms, bool) or not isinstance(expires_ms, (int, float)):
        return None
    if not math.isfinite(expires_ms) or expires_ms <= 0:
        return None
    return int(expires_ms) // 1000


def _mcode_credentials() -> list[_Credential]:
    """MiniMax Code's own OAuth store, read-only and never refreshed.

    ``<home>/auth/prod/<region>/mcode-public/auth.json`` holds records keyed
    ``service\\0account`` (packages/oauth-core/src/namespace.ts,
    credential-store/file-store.ts). Only the region the client has selected is read when
    it has recorded one. One region is one account to the quota card, so a file holding
    several sign-ins (the account part hashes the auth home's path, so one home reached by
    two paths makes two) contributes its freshest. ``expiresAtMs`` is carried through so
    an expired sign-in is never polled with a dead token.
    """
    root = clientpaths.minimax_code_data_dir()
    selected = _mcode_selected_region(root)
    out: list[_Credential] = []
    for path in minimax_code_auth_paths():
        region_dir = path.parent.parent.name
        region = _MCODE_REGIONS.get(region_dir)
        if region is None or (selected is not None and region_dir != selected):
            continue
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        records = data.get("records") if isinstance(data, dict) else None
        if not isinstance(records, dict):
            continue
        service = f"com.minimax.mcode.oauth.{_MCODE_BUILD}.{region_dir}"
        best: _Credential | None = None
        for key, record in records.items():
            if not isinstance(record, dict) or str(key).split("\0", 1)[0] != service:
                continue
            token = str(record.get("accessToken") or "").strip()
            if not token:
                continue
            expires_at = _expiry_seconds(record.get("expiresAtMs"))
            if best is None or (expires_at or 0) > (best.expires_at or 0):
                best = _Credential(token, region, _MCODE_BASE_URLS[region], str(path), expires_at, True)
        if best is not None:
            out.append(best)
    return out


def _credentials() -> list[_Credential]:
    """Resolve static Token Plan keys first, then the mmx CLI credential, then MiniMax Code.

    MiniMax runs separate global and mainland-China backends. Region-specific
    environment variables may therefore intentionally produce two accounts.
    The generic ``MINIMAX_API_KEY`` follows mmx's selected/configured region.
    MiniMax Code sign-ins are only a per-region fallback; see
    ``collect_minimax_api_snapshots``.
    """
    cfg = _read_config()
    configured_region = str(os.environ.get("MINIMAX_REGION") or cfg.get("region") or "global").lower()
    if configured_region not in _REGION_BASE_URLS:
        configured_region = "global"

    out: list[_Credential] = []
    for region, env_name in (
        ("global", "MINIMAX_TOKEN_PLAN_GLOBAL_KEY"),
        ("cn", "MINIMAX_TOKEN_PLAN_CN_KEY"),
    ):
        token = os.environ.get(env_name, "").strip()
        if token:
            out.append(_Credential(token, region, _REGION_BASE_URLS[region], env_name))

    generic = os.environ.get("MINIMAX_API_KEY", "").strip()
    if generic:
        out.append(
            _Credential(
                generic,
                configured_region,
                str(os.environ.get("MINIMAX_BASE_URL") or cfg.get("base_url") or _REGION_BASE_URLS[configured_region]).rstrip("/"),
                "MINIMAX_API_KEY",
            )
        )

    # Match mmx's file precedence: OAuth before the config-file API key.
    oauth = cfg.get("oauth") if isinstance(cfg.get("oauth"), dict) else {}
    access_token = str(oauth.get("access_token") or "").strip()
    if access_token:
        region = str(oauth.get("region") or configured_region).lower()
        if region not in _REGION_BASE_URLS:
            region = configured_region
        out.append(
            _Credential(
                access_token,
                region,
                str(oauth.get("resource_url") or cfg.get("base_url") or _REGION_BASE_URLS[region]).rstrip("/"),
                str(_config_path()),
                _oauth_expiry(oauth.get("expires_at")),
            )
        )
    else:
        token = str(cfg.get("api_key") or "").strip()
        if token:
            out.append(
                _Credential(
                    token,
                    configured_region,
                    str(cfg.get("base_url") or _REGION_BASE_URLS[configured_region]).rstrip("/"),
                    str(_config_path()),
                )
            )

    out.extend(_mcode_credentials())

    if quota_config.credential_scan_enabled():
        for candidate in discover_external_credentials("minimax"):
            out.append(
                _Credential(
                    candidate.token,
                    candidate.region or configured_region,
                    candidate.base_url,
                    candidate.source_ref,
                )
            )

    deduped: list[_Credential] = []
    seen: set[tuple[str, str]] = set()
    for credential in out:
        key = (credential.token, credential.base_url)
        if key not in seen:
            seen.add(key)
            deduped.append(credential)
    return deduped


def _status_snapshot(status: str, captured_at: int, credential: _Credential | None, raw: dict[str, Any]) -> QuotaSnapshot:
    region = credential.region if credential else "default"
    meta = {
        "region": region,
        "credential_source": credential.source if credential else None,
        **raw,
    }
    return QuotaSnapshot(
        "minimax", region, "api", "MiniMax Token Plan", None, None, None,
        captured_at, "minimax_api", status, meta,
    )


def _percent(remaining: Any) -> float | None:
    # The live endpoint provides an explicit remaining percentage even when both count
    # fields are 0/0. Keep Tokdash's normalized utilization bounded to 0–100; MiniMax's
    # separate weekly_boost_permille presentation is not a second utilization scale.
    try:
        if remaining is not None:
            return round(100.0 - max(0.0, min(100.0, float(remaining))), 4)
    except Exception:
        pass
    return None


def _quota_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    return f"{base}/token_plan/remains" if base.endswith("/v1") else f"{base}/v1/token_plan/remains"


def _coding_plan_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    path = "api/openplatform/coding_plan/remains" if base.endswith("/v1") else "v1/api/openplatform/coding_plan/remains"
    return f"{base}/{path}?{_MCODE_QUERY}"


def _bucket_label(name: str, label: str, window: str) -> str:
    return window if name.strip().lower() == "general" else f"{label} · {window}"


def _snapshots_from_payload(payload: dict[str, Any], credential: _Credential, captured_at: int) -> list[QuotaSnapshot]:
    remains = payload.get("model_remains")
    if not isinstance(remains, list):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        remains = data.get("model_remains")
    if not isinstance(remains, list):
        return []

    plan = payload.get("plan_name") or payload.get("current_subscribe_title")
    out: list[QuotaSnapshot] = []
    for item in remains:
        if not isinstance(item, dict):
            continue
        name = str(item.get("model_name") or "general")
        label = name.replace("_", " ").strip().title() or "General"

        if item.get("current_interval_status") != 3:
            used = _percent(item.get("current_interval_remaining_percent"))
            if used is not None:
                out.append(
                    QuotaSnapshot(
                        "minimax", credential.region, f"{credential.region}_{name}_5h",
                        _bucket_label(name, label, "5-hour"),
                        used, _parse_time(item.get("end_time")), str(plan) if plan else None,
                        captured_at, "minimax_api", "ok", {"model_remain": item, "region": credential.region},
                    )
                )

        interval_status = item.get("current_interval_status")
        weekly_status = item.get("current_weekly_status")
        # Status 3 is weekly-unlimited only alongside an explicit active/exhausted
        # interval status. Both-status-3 is MiniMax's "not in plan" shape; incomplete
        # payloads do not provide enough evidence to invent an unlimited row.
        if weekly_status == 3 and interval_status in {1, 2}:
            out.append(
                QuotaSnapshot(
                    "minimax", credential.region, f"{credential.region}_{name}_7d",
                    _bucket_label(name, label, "Weekly"),
                    None, _parse_time(item.get("weekly_end_time")), str(plan) if plan else None,
                    captured_at, "minimax_api", "ok",
                    {"model_remain": item, "region": credential.region, "unlimited": True},
                )
            )
        elif weekly_status != 3:
            used = _percent(item.get("current_weekly_remaining_percent"))
            if used is not None:
                out.append(
                    QuotaSnapshot(
                        "minimax", credential.region, f"{credential.region}_{name}_7d",
                        _bucket_label(name, label, "Weekly"),
                        used, _parse_time(item.get("weekly_end_time")), str(plan) if plan else None,
                        captured_at, "minimax_api", "ok", {"model_remain": item, "region": credential.region},
                    )
                )
    return out


def _poll(credential: _Credential, captured_at: int, *, opener, timeout: float) -> list[QuotaSnapshot]:
    """One credential's rows: its windows, or a single status row saying why there are none."""
    if credential.expires_at is not None and credential.expires_at <= captured_at:
        return [_status_snapshot("stale_token", captured_at, credential, {"error": "oauth_token_expired"})]
    url = _coding_plan_url(credential.base_url) if credential.coding_plan else _quota_url(credential.base_url)
    if not endpoint_host_allowed(url, _ALLOWED_HOSTS):
        return [_status_snapshot("unavailable", captured_at, credential, {"error": "untrusted_endpoint"})]
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {credential.token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "tokdash/minimax-quota",
        },
    )
    try:
        with opener(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("response is not a JSON object")
        base_resp = payload.get("base_resp") if isinstance(payload.get("base_resp"), dict) else {}
        # The Coding Plan endpoint may report a business error as `statusInfo.code`
        # instead, which MiniMax's own client checks as well.
        status_info = payload.get("statusInfo") if isinstance(payload.get("statusInfo"), dict) else {}
        status_code = int(base_resp.get("status_code") or status_info.get("code") or 0)
        if status_code != 0:
            status = "stale_token" if status_code == 1004 else "fetch_error"
            error = base_resp.get("status_msg") or status_info.get("message") or f"status_code_{status_code}"
            return [_status_snapshot(status, captured_at, credential, {"error": error})]
        snapshots = _snapshots_from_payload(payload, credential, captured_at)
        return snapshots or [_status_snapshot("unavailable", captured_at, credential, {"error": "no_limits"})]
    except HTTPError as exc:
        status = "stale_token" if exc.code in {401, 403} else "fetch_error"
        return [_status_snapshot(status, captured_at, credential, {"error": f"HTTP {exc.code}: {exc.reason}"})]
    except Exception as exc:
        return [_status_snapshot("fetch_error", captured_at, credential, {"error": str(exc)})]


def collect_minimax_api_snapshots(*, opener=urllib.request.urlopen, now: int | None = None, timeout: float = 15.0) -> list[QuotaSnapshot]:
    captured_at = int(now if now is not None else datetime.now(timezone.utc).timestamp())
    credentials = _credentials()
    if not credentials:
        return [_status_snapshot("unavailable", captured_at, None, {"error": "credentials_not_found"})]

    # A MiniMax Code sign-in is a fallback, not a second reading of an account another
    # credential already measures. Its token lives about 1.5 hours and Tokdash never
    # refreshes it, so once `mcode` is closed it sits expired. So it is polled last, and:
    # - for a region another credential answered, not at all. Its expired token would
    #   file a `stale_token` row at the same instant as that credential's windows, and
    #   the card would ask for a new sign-in while its meters read fine.
    # - for a region another credential tried and failed, only its windows are kept. Its
    #   own failure row would share the other credential's storage key and overwrite that
    #   real error (an unpaid plan, a revoked key) with "sign in again".
    # Regions are read off the host a credential actually asked, not its label.
    out: list[QuotaSnapshot] = []
    tried: set[str] = set()
    answered: set[str] = set()
    for credential in sorted(credentials, key=lambda c: c.coding_plan):
        region = _host_region(credential.base_url) or credential.region
        if credential.coding_plan and region in answered:
            continue
        snapshots = _poll(credential, captured_at, opener=opener, timeout=timeout)
        windows = [s for s in snapshots if s.status == "ok"]
        out.extend(windows if credential.coding_plan and region in tried else snapshots)
        tried.add(region)
        if windows:
            answered.add(region)
    return out
