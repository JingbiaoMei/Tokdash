"""Seeded synthetic payloads for visual dashboard development.

These fixtures deliberately live above the persistence layer.  They exercise the
real dashboard renderers without reading or writing local usage history, credentials,
pricing overrides, or quota snapshots. A fixture seed adds organic variation between
server starts while keeping every request stable and reproducible within one run.
"""

from __future__ import annotations

import calendar
import hashlib
import math
import random
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .compute import cache_hit_rate, contribution_streaks
from .habits import HABITS_SCHEMA_VERSION, fold_habits
from .insights import (
    INSIGHTS_SCHEMA_VERSION,
    _fold_daily,
    _fold_tool_days,
    _fold_replay,
    _fold_replay_groups,
    _fold_replay_projects,
    _fold_heatmap,
    _fold_hourly,
    _fold_weekday,
    _ranked,
    _rounded,
    parse_facets,
)
from .sessions import SESSION_TOOLS, _include_codex_review_sessions
from .model_normalization import normalize_model_name
from .usage_buckets import local_hour_keys
from .usage_store import model_cost_rank_key, model_rank_key

# Usage sources (Overview, /api/tools) and session tools (Session Explorer,
# Active Time) are genuinely different sets in production: `cursor` and
# `gemini_cli` report token usage but expose no session transcripts, so they
# appear in TOOL_SPECS and not in SESSION_LABELS. The fixture mirrors that split
# rather than hiding it -- SESSION_LABELS is pinned to the real
# `sessions.SESSION_TOOLS` by test_dense_fixture_session_tools_match_production.
TOOL_SPECS = (
    ("codex", "Codex", ("openai/gpt-5.6-sol", "openai/gpt-5.5", "openai/o4-mini")),
    (
        "claude",
        "Claude Code",
        (
            "anthropic/claude-opus-4.1",
            "anthropic/claude-sonnet-4",
            "anthropic/claude-haiku-3.5",
        ),
    ),
    (
        "cursor",
        "Cursor",
        ("cursor/composer-2", "anthropic/claude-sonnet-4", "openai/gpt-5.5"),
    ),
    (
        "gemini_cli",
        "Gemini CLI",
        ("google/gemini-3-pro", "google/gemini-3-flash", "google/gemini-2.5-pro"),
    ),
    (
        "opencode",
        "OpenCode",
        ("openai/gpt-5.5", "anthropic/claude-sonnet-4", "google/gemini-3-flash"),
    ),
    (
        "kimi",
        "Kimi CLI",
        ("moonshot/kimi-k2.6", "moonshot/kimi-k2.5", "moonshot/kimi-code"),
    ),
    ("grok", "Grok Build", ("xai/grok-code-fast-1", "xai/grok-4.1", "xai/grok-4-mini")),
    (
        "cline",
        "Cline",
        ("anthropic/claude-sonnet-4", "openai/gpt-5.5", "google/gemini-3-pro"),
    ),
    (
        "qoder",
        "Qoder IDE",
        ("qoder/quest-pro", "qoder/quest-fast", "anthropic/claude-sonnet-4"),
    ),
    ("zcode", "ZCode", ("zai/glm-5", "zai/glm-4.7", "zai/glm-4.6")),
    (
        "workbuddy",
        "WorkBuddy",
        ("alibaba/qwen3-coder", "alibaba/qwen3-max", "openai/gpt-5.5"),
    ),
    (
        "reasonix",
        "Reasonix",
        ("minimax/minimax-m3", "deepseek/deepseek-v3.2", "moonshot/kimi-k2.6"),
    ),
)

SESSION_LABELS = {
    "codex": "Codex",
    "claude": "Claude Code",
    "opencode": "OpenCode",
    "pi_agent": "Pi",
    "omp": "omp",
    "mimo": "Mimo",
    "kimi": "Kimi",
    "dsh": "DeepSeek Harness",
    "reasonix": "Reasonix",
    "zcode": "ZCode",
    "kilocode": "Kilo Code",
    "grok": "Grok Build",
    "hermes": "Hermes",
    "antigravity_cli": "Antigravity CLI",
    "cline": "Cline",
    "workbuddy": "WorkBuddy",
    "qoder": "Qoder IDE",
    "qwen_code": "Qwen Code",
    "openclaw": "OpenClaw",
    # distinct from the "qoder" IDE row above; the two are separate keys
    "qoder_cli": "Qoder CLI",
    "minimax": "MiniMax Code",
}

SESSION_MODELS = (
    "gpt-5.6-sol",
    "claude-opus-4.1",
    "gemini-3-pro",
    "kimi-k2.6",
    "glm-5",
    "qwen3-coder",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _rng(seed: int, namespace: str) -> random.Random:
    """Return an order-independent RNG for one fixture surface."""
    digest = hashlib.blake2b(f"{seed}:{namespace}".encode(), digest_size=8).digest()
    return random.Random(int.from_bytes(digest, "big"))


def _days_in_range(range_info: Mapping[str, Any]) -> int:
    try:
        return max(1, int(range_info.get("days", 1)))
    except (TypeError, ValueError):
        return 1


def _model_row(name: str, tokens: int, seed: int) -> dict[str, Any]:
    input_tokens = int(tokens * (0.10 + (seed % 4) * 0.008))
    cache_tokens = int(tokens * (0.68 + (seed % 5) * 0.025))
    output_tokens = max(1, tokens - input_tokens - cache_tokens)
    messages = max(1, tokens // (72_000 + (seed % 7) * 9_000))
    cost = round(
        input_tokens * 0.0000025
        + output_tokens * 0.0000105
        + cache_tokens * 0.00000025,
        6,
    )
    return {
        "name": name,
        "tokens": tokens,
        "tokens_in": input_tokens,
        "tokens_out": output_tokens,
        "tokens_cache": cache_tokens,
        "cost": cost,
        "messages": messages,
        "cache_hit_rate": cache_hit_rate(input_tokens, cache_tokens),
    }


def _dense_sparkline(range_info: Mapping[str, Any], models: list[dict], agent_ms: int | None = None) -> dict | None:
    try:
        days = (date.fromisoformat(str(range_info["to"])) - date.fromisoformat(str(range_info["from"]))).days + 1
    except (KeyError, TypeError, ValueError):
        days = _days_in_range(range_info)
    if days > 366:
        return None
    start, end = _effective_span(range_info)
    now = datetime.now().astimezone()
    if days == 1:
        granularity = "hour"
        clock_keys = local_hour_keys(datetime.combine(start, datetime.min.time()).astimezone())
        through = f"{end.isoformat()}T{now.hour:02d}" if end == now.date() else f"{end.isoformat()}T23"
        keys = [key for key in clock_keys if key <= through]
    elif days <= 31:
        granularity = "day"
        keys = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    else:
        granularity = "month"
        cursor = start.replace(day=1)
        keys = []
        while cursor <= end:
            keys.append(cursor.strftime("%Y-%m"))
            year, month = divmod(cursor.year * 12 + cursor.month, 12)
            cursor = date(year, month + 1, 1)
    weights = [1 + math.sin(i * 1.3) ** 2 * 4 for i in range(len(keys))]
    metadata = {"keys": clock_keys} if days == 1 else {}
    if agent_ms is not None:
        return {"granularity": granularity, **metadata,
                "buckets": [{"key": key, "agent_ms": value} for key, value in zip(keys, _split_int(agent_ms, weights))]}
    weight_total = sum(weights)
    rows = [{"key": key, "tokens": 0, "cost": 0.0, "messages": 0, "input": 0, "cache": 0, "models": {}} for key in keys]
    for model in models:
        amounts = {field: _split_int(int(model.get(field, 0)), weights)
                   for field in ("tokens", "messages", "tokens_in", "tokens_cache")}
        for i, row in enumerate(rows):
            canonical = normalize_model_name(model["name"])
            row["models"][canonical] = row["models"].get(canonical, 0) + amounts["tokens"][i]
            row["tokens"] += amounts["tokens"][i]
            row["messages"] += amounts["messages"][i]
            row["input"] += amounts["tokens_in"][i]
            row["cache"] += amounts["tokens_cache"][i]
            row["cost"] += float(model["cost"]) * weights[i] / weight_total
    return {"granularity": granularity, "buckets": rows, **metadata}


def dense_usage(range_info: Mapping[str, Any], seed: int = 0) -> dict[str, Any]:
    """Return a crowded but internally consistent Overview payload."""
    days = _days_in_range(range_info)
    day_scale = max(1.0, min(days, 366) ** 0.82)
    usage_rng = _rng(
        seed, f"usage:{range_info.get('period_resolved', 'custom')}:{days}"
    )
    apps: dict[str, dict[str, Any]] = {}
    coding_models: list[dict[str, Any]] = []

    for tool_index, (tool, _label, model_names) in enumerate(TOOL_SPECS):
        tool_base = int(
            (154_000_000 - tool_index * 7_400_000)
            * day_scale
            * usage_rng.uniform(0.92, 1.08)
        )
        raw_shares = [
            base * usage_rng.uniform(0.95, 1.05) for base in (0.54, 0.29, 0.17)
        ]
        share_total = sum(raw_shares)
        shares = [share / share_total for share in raw_shares]
        models = [
            _model_row(
                model_name,
                max(1, int(tool_base * shares[model_index])),
                tool_index * 5 + model_index,
            )
            for model_index, model_name in enumerate(model_names)
        ]
        models.sort(key=model_rank_key)
        tokens = sum(row["tokens"] for row in models)
        tokens_in = sum(row["tokens_in"] for row in models)
        tokens_out = sum(row["tokens_out"] for row in models)
        tokens_cache = sum(row["tokens_cache"] for row in models)
        app_row = {
            "tokens": tokens,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "tokens_cache": tokens_cache,
            "tokens_reasoning": sum(row.get("tokens_reasoning", 0) for row in models),
            "cost": round(sum(row["cost"] for row in models), 6),
            "messages": sum(row["messages"] for row in models),
            "models": models,
            "cache_hit_rate": cache_hit_rate(tokens_in, tokens_cache),
        }
        apps[tool] = app_row
        coding_models.extend({"source": tool, **row} for row in models)

    # API.md documents coding_models as token-ranked, and the real producer gets
    # that by filtering an already-sorted all_models. Built per tool, this list
    # came out grouped by tool instead.
    coding_models.sort(key=model_rank_key)

    openclaw_models = [
        _model_row(
            "openai/gpt-5.5",
            int(72_000_000 * day_scale * usage_rng.uniform(0.92, 1.08)),
            101,
        ),
        _model_row(
            "anthropic/claude-sonnet-4",
            int(49_000_000 * day_scale * usage_rng.uniform(0.92, 1.08)),
            102,
        ),
        _model_row(
            "google/gemini-3-flash",
            int(37_000_000 * day_scale * usage_rng.uniform(0.92, 1.08)),
            103,
        ),
    ]

    combined: dict[str, dict[str, Any]] = {}
    for row in [*coding_models, *openclaw_models]:
        name = str(row["name"]).split("/")[-1]
        target = combined.setdefault(
            name,
            {
                "name": name,
                "tokens": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_cache": 0,
                "cost": 0.0,
                "messages": 0,
            },
        )
        for key in ("tokens", "tokens_in", "tokens_out", "tokens_cache", "messages"):
            target[key] += int(row[key])
        target["cost"] += float(row["cost"])

    combined_models = []
    for row in combined.values():
        row["cost"] = round(row["cost"], 6)
        row["cache_hit_rate"] = cache_hit_rate(row["tokens_in"], row["tokens_cache"])
        combined_models.append(row)
    # Imported, not re-derived: a fixture whose ordering can drift from the
    # server's is the one place the drift would go unnoticed.
    combined_models.sort(key=model_rank_key)

    by_tool = {
        tool: {
            "tokens": row["tokens"],
            "tokens_in": row["tokens_in"],
            "tokens_cache": row["tokens_cache"],
            "cost": row["cost"],
            "cache_hit_rate": row["cache_hit_rate"],
        }
        for tool, row in apps.items()
    }
    openclaw_total = sum(row["tokens"] for row in openclaw_models)
    openclaw_input = sum(row["tokens_in"] for row in openclaw_models)
    openclaw_cache = sum(row["tokens_cache"] for row in openclaw_models)
    by_tool["openclaw"] = {
        "tokens": openclaw_total,
        "tokens_in": openclaw_input,
        "tokens_cache": openclaw_cache,
        "cost": round(sum(row["cost"] for row in openclaw_models), 6),
        "cache_hit_rate": cache_hit_rate(openclaw_input, openclaw_cache),
    }

    total_tokens = sum(row["tokens"] for row in by_tool.values())
    total_cost = round(sum(row["cost"] for row in by_tool.values()), 2)
    total_messages = sum(row["messages"] for row in apps.values()) + sum(
        row["messages"] for row in openclaw_models
    )
    previous_factor = usage_rng.uniform(0.86, 1.06)
    return {
        "period": range_info.get("period_resolved", "custom"),
        "range": dict(range_info),
        "timestamp": _now_iso(),
        "total_tokens": total_tokens,
        "sparkline": _dense_sparkline(range_info, combined_models),
        "total_cost": total_cost,
        "total_messages": total_messages,
        "tokens_in": sum(row["tokens_in"] for row in by_tool.values()),
        "tokens_cache": sum(row["tokens_cache"] for row in by_tool.values()),
        "cache_hit_rate": cache_hit_rate(
            sum(row["tokens_in"] for row in by_tool.values()),
            sum(row["tokens_cache"] for row in by_tool.values()),
        ),
        "apps": apps,
        "coding_apps": apps,
        "by_tool": by_tool,
        "coding_models": coding_models,
        "openclaw_models": openclaw_models,
        "combined_models": combined_models,
        "top_models": combined_models[:5],
        "top_models_by_cost": sorted(combined_models, key=model_cost_rank_key)[:5],
        "comparison": {
            "tokens_prev": int(total_tokens * previous_factor),
            "cost_prev": round(total_cost * previous_factor, 2),
            "messages_prev": int(total_messages * previous_factor),
            "tokens_pct": round((1 / previous_factor - 1) * 100, 1),
            "cost_pct": round((1 / previous_factor - 1) * 100, 1),
            "messages_pct": round((1 / previous_factor - 1) * 100, 1),
        },
        "response_cache": {
            "served_from_cache": False,
            "age_seconds": 0.0,
            "status": "fixture",
        },
        "source_errors": [],
        "fixture": {"name": "dense", "seed": seed},
    }


def dense_tools(range_info: Mapping[str, Any], seed: int = 0) -> dict[str, Any]:
    """Coding-tool usage in `parse_entries_json` shape, plus the route's envelope.

    Derived from the same seeded draw as :func:`dense_usage` so Overview and
    /api/tools never disagree about the same window.
    """
    usage = dense_usage(range_info, seed=seed)
    all_models = usage["coding_models"]
    return {
        "total_cost": round(sum(row["cost"] for row in all_models), 6),
        "total_tokens": sum(row["tokens"] for row in all_models),
        "total_messages": sum(row["messages"] for row in all_models),
        "cache_hit_rate": cache_hit_rate(
            sum(row["tokens_in"] for row in all_models),
            sum(row["tokens_cache"] for row in all_models),
        ),
        "apps": usage["apps"],
        "all_models": all_models,
        "source_errors": [],
        "period": usage["period"],
        "range": dict(range_info),
        "timestamp": _now_iso(),
    }


def dense_openclaw(range_info: Mapping[str, Any], seed: int = 0) -> dict[str, Any]:
    """OpenClaw usage in `sources.openclaw.get_session_usage` shape.

    Note `models` is a mapping keyed by model name with no ``name`` field -- that
    is the real producer's shape, and it differs from every other model list.
    """
    usage = dense_usage(range_info, seed=seed)
    rows = usage["openclaw_models"]
    total_in = sum(row["tokens_in"] for row in rows)
    total_cache = sum(row["tokens_cache"] for row in rows)
    return {
        "total_tokens": sum(row["tokens"] for row in rows),
        "total_cost": round(sum(row["cost"] for row in rows), 6),
        "total_messages": sum(row["messages"] for row in rows),
        "total_tokens_in": total_in,
        "total_tokens_cache": total_cache,
        "cache_hit_rate": cache_hit_rate(total_in, total_cache),
        "models": {
            row["name"]: {key: value for key, value in row.items() if key != "name"}
            for row in rows
        },
        "contributions": _openclaw_contributions(range_info, seed, rows),
        "period": usage["period"],
        "range": dict(range_info),
        "timestamp": _now_iso(),
    }


def _effective_span(range_info: Mapping[str, Any]) -> tuple[date, date]:
    """The part of the requested window that has actually happened.

    A window can run past today -- a custom range with a future `date_to`, or
    the calendar month -- and production has no events out there, so nothing
    scaled by the window may reach into it either.
    """
    today = datetime.now().astimezone().date()
    try:
        end = min(date.fromisoformat(str(range_info.get("to"))), today)
    except (TypeError, ValueError):
        end = today
    try:
        start = date.fromisoformat(str(range_info.get("from")))
    except (TypeError, ValueError):
        start = end - timedelta(days=max(0, _days_in_range(range_info) - 1))
    return min(start, end), end


def _split_int(total: int, weights: list[float]) -> list[int]:
    """Split `total` across `weights`; the parts always add back to `total`."""
    if not weights:
        raise ValueError("cannot split a total across no weights")
    weight_total = sum(weights)
    if total == 0 or weight_total <= 0:
        parts = [0] * len(weights)
        parts[0] = total
        return parts
    exact = [total * weight / weight_total for weight in weights]
    # math.floor, not int(): int() truncates toward zero, which would leak a
    # negative total away instead of distributing it.
    parts = [math.floor(value) for value in exact]
    order = sorted(range(len(weights)), key=lambda i: exact[i] - parts[i], reverse=True)
    for offset in range(total - sum(parts)):
        parts[order[offset % len(order)]] += 1
    return parts


def _openclaw_contributions(
    range_info: Mapping[str, Any], seed: int, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Per-day OpenClaw rows over the requested window, never past today.

    Spread from `rows` -- the same model draw behind the header totals and
    /api/usage's openclaw slice -- so the grid and the totals above it cannot
    describe different windows. The real producer gets that for free by folding
    one window-filtered pass of entries into both, and the store-backed path
    reads both out of a single snapshot for the same reason; drawing the days
    from their own RNG stream put a header and a chart 40-60% apart.
    """
    start, end = _effective_span(range_info)
    span = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    active = [
        day
        for day in span
        if _rng(seed, f"openclaw-day:{day.isoformat()}").random() >= 0.12
    ]
    # Every token in the header has to land on some day.
    active = active or span[-1:]

    per_day: dict[date, list[dict[str, Any]]] = {day: [] for day in active}
    for row in rows:
        model = str(row["name"])
        row_rng = _rng(seed, f"openclaw-spread:{model}")
        weights = [row_rng.triangular(0.2, 1.0, 0.55) for _ in active]
        shares = {
            key: _split_int(int(row[key]), weights)
            for key in ("tokens_in", "tokens_out", "tokens_cache", "messages")
        }
        # Cost is split in micro-dollars, so the days add back to the row
        # instead of drifting by a rounding step each.
        shares["cost"] = _split_int(round(float(row["cost"]) * 1_000_000), weights)
        for index, day in enumerate(active):
            tokens_in = shares["tokens_in"][index]
            tokens_out = shares["tokens_out"][index]
            tokens_cache = shares["tokens_cache"][index]
            messages = shares["messages"][index]
            cost_micros = shares["cost"][index]
            if not (tokens_in or tokens_out or tokens_cache or messages or cost_micros):
                continue
            per_day[day].append(
                {
                    "source": "openclaw",
                    "modelId": model,
                    "providerId": model.split("/")[0] if "/" in model else "unknown",
                    "tokens": {
                        "input": tokens_in,
                        "output": tokens_out,
                        "cacheRead": tokens_cache,
                        "cacheWrite": 0,
                        "reasoning": 0,
                    },
                    "cost": round(cost_micros / 1_000_000, 6),
                    "messages": messages,
                }
            )

    days: list[dict[str, Any]] = []
    for day in active:
        sources = per_day[day]
        if not sources:
            continue
        tokens_in = sum(row["tokens"]["input"] for row in sources)
        tokens_out = sum(row["tokens"]["output"] for row in sources)
        tokens_cache = sum(row["tokens"]["cacheRead"] for row in sources)
        days.append(
            {
                "date": day.isoformat(),
                "totals": {
                    "tokens": tokens_in + tokens_out + tokens_cache,
                    "cost": round(sum(row["cost"] for row in sources), 6),
                    "messages": sum(row["messages"] for row in sources),
                },
                "intensity": 0,
                "tokenBreakdown": {
                    "input": tokens_in,
                    "output": tokens_out,
                    "cacheRead": tokens_cache,
                    "cacheWrite": 0,
                    "reasoning": 0,
                },
                "sources": sources,
            }
        )
    return days


def _session_row(tool: str, index: int, seed: int = 0) -> dict[str, Any]:
    row_rng = _rng(seed, f"session:{tool}:{index}")
    now = datetime.now(timezone.utc)
    model = SESSION_MODELS[(index + len(tool)) % len(SESSION_MODELS)]
    tokens = int(
        (18_400_000 + (index * 4_719_137) + (len(tool) * 817_000))
        * row_rng.uniform(0.90, 1.10)
    )
    tokens_in = int(
        tokens * (0.10 + (index % 3) * 0.015 + row_rng.uniform(-0.006, 0.006))
    )
    tokens_cache = int(
        tokens * (0.70 + (index % 4) * 0.03 + row_rng.uniform(-0.01, 0.01))
    )
    tokens_out = max(1, tokens - tokens_in - tokens_cache)
    last_seen = now - timedelta(minutes=index * 17 + len(tool) + row_rng.randint(0, 9))
    started = last_seen - timedelta(minutes=23 + index * 7 + row_rng.randint(0, 12))
    return {
        "tool": tool,
        "session_id": f"{tool}-dense-{index + 1:02d}",
        "display_name": (
            "Investigate cross-provider cache reconciliation and responsive table overflow"
            if index % 4 == 0
            else f"Dense fixture session {index + 1}: verify model and token breakdown"
        ),
        "project": (
            "customer-analytics-platform-with-an-intentionally-long-project-name"
            if index % 5 == 0
            else ("tokdash-design-lab" if index % 2 else "agent-runtime-integration")
        ),
        "is_review_session": tool == "codex" and index % 7 == 0,
        "model": model,
        "token_events": 84 + index * 31,
        "tokens_in": tokens_in,
        "tokens_cache": tokens_cache,
        "tokens_out": tokens_out,
        "tokens_reasoning": int(tokens_out * 0.31),
        "tokens": tokens,
        "cache_ratio": round(tokens_cache / tokens, 4),
        "cache_hit_rate": cache_hit_rate(tokens_in, tokens_cache),
        "cost": round(
            tokens_in * 0.0000025 + tokens_out * 0.0000105 + tokens_cache * 0.00000025,
            6,
        ),
        "started_at": started.isoformat(),
        "last_seen_at": last_seen.isoformat(),
        "span_ms": int((last_seen - started).total_seconds() * 1000),
        "active_ms": (19 + index * 3) * 60_000,
        "active_ms_sum": (27 + index * 5) * 60_000,
    }


SESSION_ROWS_PER_TOOL = 18


def dense_sessions(
    tool: str, include_review_sessions: bool | None = None, seed: int = 0
) -> dict[str, Any]:
    # Same rejection as `sessions.get_sessions_data`, so an unsupported tool still
    # renders the dashboard's error state instead of a fabricated session list.
    key = str(tool or "").strip().lower()
    if key not in SESSION_TOOLS:
        raise ValueError(f"Unsupported session tool: {tool}")

    # The real route resolves an unset flag through the configured default rather
    # than treating None as False -- and the response has to report what was
    # actually applied, or the payload contradicts the rows it ships.
    include_review = _include_codex_review_sessions(include_review_sessions)
    rows = [_session_row(key, index, seed) for index in range(SESSION_ROWS_PER_TOOL)]
    if key == "codex" and not include_review:
        rows = [row for row in rows if not row["is_review_session"]]
    return {
        "tool": key,
        "tool_label": SESSION_LABELS.get(key, key.replace("_", " ").title()),
        "period": "fixture",
        "include_review_sessions": include_review,
        "latest_session": rows[0] if rows else None,
        "sessions": rows,
        "summary": {
            "session_count": len(rows),
            "tokens": sum(row["tokens"] for row in rows),
            "cost": round(sum(row["cost"] for row in rows), 6),
            "active_ms": sum(row["active_ms"] for row in rows),
            "active_ms_sum": sum(row["active_ms_sum"] for row in rows),
            "span_ms": sum(row["span_ms"] for row in rows),
            "active_gap_cap_ms": 300_000,
            "active_time_estimated": True,
            "active_time_method": "capped-inter-event-gap",
        },
        "timestamp": _now_iso(),
    }


def dense_session_detail(tool: str, session_id: str, seed: int = 0) -> dict[str, Any]:
    key = str(tool or "").strip().lower()
    if key not in SESSION_TOOLS:
        raise ValueError(f"Unsupported session tool: {tool}")

    # Only ids this fixture actually generates resolve. Fabricating a session for
    # any string meant /api/session could never 404, so the dashboard's
    # "session not found" path was unreachable -- one of the states the fixture
    # exists to exercise.
    known = {
        _session_row(key, index, seed)["session_id"]: index
        for index in range(SESSION_ROWS_PER_TOOL)
    }
    index = known.get(str(session_id))
    if index is None:
        raise FileNotFoundError(
            f"{SESSION_LABELS.get(key, key.title())} session not found: {session_id}"
        )

    detail_rng = _rng(seed, f"detail:{key}:{session_id}")
    session = _session_row(key, index, seed)
    start = datetime.fromisoformat(session["started_at"])
    turns = []
    for index in range(48):
        tokens = int(
            (84_000 + (index * 37_913) % 710_000) * detail_rng.uniform(0.90, 1.10)
        )
        row = _model_row(SESSION_MODELS[index % len(SESSION_MODELS)], tokens, index)
        model_name = row.pop("name")
        turns.append(
            {
                **row,
                "model": model_name,
                "tokens_reasoning": int(row["tokens_out"] * 0.28),
                "turn_index": index + 1,
                "timestamp": (
                    start + timedelta(minutes=index * 3, seconds=index * 7)
                ).isoformat(),
            }
        )
    return {"session": session, "turns": turns, "timestamp": _now_iso()}


def _window_ms(range_info: Mapping[str, Any]) -> int:
    """Wall clock the window covers, never counting time that has not happened.

    Production windows are whole local days, but the intervals inside one come
    from logged events, so a window reaching today or beyond runs only as far
    as today has.
    """
    start, end = _effective_span(range_info)
    now_local = datetime.now().astimezone()
    whole_days = (end - start).days
    if end < now_local.date():
        return max(1, (whole_days + 1) * 86_400_000)
    midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed_today_ms = int((now_local - midnight).total_seconds() * 1000)
    return max(1, whole_days * 86_400_000 + elapsed_today_ms)


def _active_duty(index: int, days: int, row_rng: random.Random) -> float:
    """Fraction of the window one tool spent working.

    Falls off with window length because nobody runs an agent two thirds of a
    year, and rises for the tools the fixture puts at the top of the list.
    """
    base = max(0.004, 0.085 - index * 0.0035)
    return base * days**-0.25 * row_rng.uniform(0.9, 1.1)


def dense_active_time(
    range_info: Mapping[str, Any],
    include_review_sessions: bool | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    """Cross-tool active time, scaled to the window and bounded by it.

    Every magnitude here is a fraction of the requested window. Production
    merges intervals that were clipped to `[since_ms, until_ms)`, so `active_ms`
    can never exceed the span asked for; per-tool constants made this KPI read
    103h for a one-day range and the same 103h for a year, which is both
    unreachable and unresponsive -- a range bug in the Overview card would have
    looked exactly like the fixture working.
    """
    include_review = _include_codex_review_sessions(include_review_sessions)
    days = _days_in_range(range_info)
    window_ms = _window_ms(range_info)

    by_tool: dict[str, dict[str, Any]] = {}
    duties: list[float] = []
    for index, (tool, label) in enumerate(SESSION_LABELS.items()):
        row_rng = _rng(seed, f"active:{tool}")
        duty = _active_duty(index, days, row_rng)
        session_count = 16 + row_rng.randint(0, 5)
        concurrency = row_rng.uniform(1.35, 1.72)
        if tool == "codex" and not include_review:
            # Review sessions are Codex-only, and dropping them drops their
            # intervals too: the KPI has to move when the toggle does.
            duty *= 0.82
            session_count -= 3
        duties.append(duty)
        active_ms = int(window_ms * duty)
        by_tool[tool] = {
            "tool_label": label,
            "session_count": session_count,
            "active_ms": active_ms,
            "active_ms_sum": int(active_ms * concurrency),
        }

    # The union of the tools' intervals, not their sum: adding them is
    # `active_ms_sum` arithmetic and overruns the window once enough tools
    # report. Treating the tools as independent keeps the result between the
    # busiest single tool and their total, which is where a real union lands.
    idle = 1.0
    for duty in duties:
        idle *= 1.0 - duty
    active_ms = int(window_ms * (1.0 - idle))
    active_ms_sum = sum(row["active_ms_sum"] for row in by_tool.values())

    return {
        "period": range_info.get("period_resolved", "custom"),
        "range": dict(range_info),
        "active_ms": active_ms,
        "active_ms_sum": active_ms_sum,
        "sparkline": _dense_sparkline(range_info, [], agent_ms=active_ms_sum),
        "comparison": {
            "active_ms_prev": int(active_ms * 0.88),
            "active_ms_sum_prev": int(active_ms_sum * 0.91),
            "active_ms_pct": 13.6,
            "active_ms_sum_pct": 9.9,
        },
        "by_tool": by_tool,
        "unavailable_tools": [],
        "active_gap_cap_ms": 300_000,
        "active_time_estimated": True,
        "active_time_method": "capped-inter-event-gap",
        "include_review_sessions": include_review,
        "timestamp": _now_iso(),
    }


# Per session tool: the models its sessions run, with the window the harness
# records for each (None: none recorded), and the share of prompt tokens its
# cache reads cover. Chosen so every state the Report's habits panel can show
# is on one screen: a measured model with sessions near its window, models with
# no recorded window, a harness below the cache threshold, and one that records
# no cache reads at all. Tools not listed run one model with no window.
_HABIT_SPECS: dict[str, tuple[tuple[tuple[str, int | None], ...], float]] = {
    "codex": ((("gpt-5.6-sol", 272_000), ("gpt-5.5", 400_000)), 0.91),
    "claude": ((("claude-opus-4.1", None), ("claude-sonnet-4", None)), 0.94),
    "opencode": ((("gpt-5.5", None), ("claude-sonnet-4", None)), 0.82),
    "kimi": ((("kimi-k2.6", None),), 0.31),
    "cline": ((("claude-sonnet-4", None),), 0.74),
    "reasonix": ((("deepseek-v3.2", None),), 0.0),
    "qwen_code": ((("qwen3-coder", None),), 0.66),
}


def _habit_fact(
    tool: str,
    models: tuple[tuple[str, int | None], ...],
    cache_share: float,
    days: list[str],
    row_rng: random.Random,
    long_session: bool = False,
) -> dict[str, Any]:
    calls = max(1, int(row_rng.lognormvariate(3.1, 0.95)))
    if long_session:
        # A long-running session in every tool, so the near-limit state is on screen.
        calls = row_rng.randint(120, 220)
    elif row_rng.random() < 0.08:
        calls = 1
    start = row_rng.randrange(len(days))
    touched = days[start : start + (2 if row_rng.random() < 0.12 else 1)]
    per_call = row_rng.uniform(28_000, 95_000)
    prompt_tokens = int(calls * per_call)
    fact_models: dict[str, dict[str, Any]] = {}
    split = [1.0] if len(models) == 1 or row_rng.random() < 0.75 else [0.7, 0.3]
    chosen = models if len(split) == 2 else (models[0 if row_rng.random() < 0.7 else -1],)
    for (model, window), weight in zip(chosen, split):
        model_prompt = int(prompt_tokens * weight)
        peak_share = None
        if window:
            # Longer sessions carry more history, so their largest prompt sits
            # nearer the window; a one-call session peaks at its only prompt.
            reach = 0.15 + min(0.84, calls / 120) * row_rng.uniform(0.85, 1.25)
            peak_share = round(min(0.985, reach), 4)
        fact_models[model] = {
            "prompt_tokens": model_prompt,
            "cache_read_tokens": int(model_prompt * cache_share * row_rng.uniform(0.94, 1.04)),
            "peak_share": peak_share,
            "window": window,
        }
    return {
        "tool": tool,
        "calls": calls,
        "active_ms": int(calls * row_rng.uniform(18_000, 75_000)),
        "days": touched,
        "prompt_tokens": sum(entry["prompt_tokens"] for entry in fact_models.values()),
        "cache_read_tokens": sum(entry["cache_read_tokens"] for entry in fact_models.values()),
        "models": fact_models,
    }


def dense_habits(
    range_info: Mapping[str, Any],
    include_review_sessions: bool | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    """Synthetic `/api/habits` payload, folded by the production fold.

    The sessions are invented; `habits.fold_habits` is the real one, so the
    fixture cannot drift from the shape the Report renders. Real session history
    is never read while a fixture is active.
    """
    include_review = _include_codex_review_sessions(include_review_sessions)
    start, end = _effective_span(range_info)
    days = [(start + timedelta(days=offset)).isoformat() for offset in range((end - start).days + 1)]
    # Production counts the sessions /api/active-time counts, so the fixture takes
    # its per-tool counts from that fixture: the hero's session figure and this
    # panel's agree, review toggle included.
    active = dense_active_time(range_info, include_review, seed=seed)["by_tool"]
    facts: list[dict[str, Any]] = []
    for position, tool in enumerate(SESSION_LABELS):
        tool_rng = _rng(seed, f"habits:{tool}")
        models, cache_share = _HABIT_SPECS.get(
            tool,
            (((SESSION_MODELS[position % len(SESSION_MODELS)], None),), round(tool_rng.uniform(0.6, 0.95), 2)),
        )
        # Not every day is a working day for every tool.
        working = [day for day in days if tool_rng.random() < 0.72] or days[-1:]
        count = int(active.get(tool, {}).get("session_count", 0) or 0)
        for index in range(count):
            facts.append(
                _habit_fact(
                    tool, models, cache_share, working, _rng(seed, f"habits:{tool}:{index}"),
                    long_session=index % 10 == 0,
                )
            )
    return {
        "schema_version": HABITS_SCHEMA_VERSION,
        "range": dict(range_info),
        "timezone": str(datetime.now().astimezone().tzinfo),
        "include_review_sessions": include_review,
        **fold_habits(facts),
        "unavailable_tools": [],
        "timestamp": _now_iso(),
        "fixture": {"name": "dense", "seed": seed},
    }


# Fictional repository names. A report podium needs real-looking rows to be
# demoable, and borrowing a live repository's name would put a real project
# into a screenshot that leaves the machine.
FIXTURE_PROJECTS = (
    ("atlas-gateway", 0.235),
    ("beacon-console", 0.186),
    ("cinder-ops", 0.104),
    ("delta-api", 0.092),
    ("ember-notes", 0.071),
    ("fjord-index", 0.055),
    ("granite-cli", 0.041),
    ("harbor-web", 0.032),
)

# Share of the window project attribution cannot see. OpenClaw and the live-only
# sources keep their own stores, so their rows carry no transcript path and no
# project. Production always has this gap; a fixture without it would hide the
# one reconciliation rule the report exists to honour.
FIXTURE_PROJECT_GAP = 0.13
FIXTURE_UNATTRIBUTED_SHARE = 0.011

# Hour-of-day mass, weekday working shape. Night hours stay non-zero so the
# night-owl index has something to measure.
_HOUR_BASE = (
    0.5, 0.35, 0.25, 0.2, 0.25, 0.4, 1.0, 2.3, 3.9, 5.5,
    6.9, 6.3, 4.5, 5.1, 6.7, 7.3, 6.5, 5.3, 3.9, 3.1,
    3.5, 4.3, 3.7, 2.3,
)
# One representative hour per four-hour slot, so a window of any length puts
# mass in every hour bucket instead of only the mid-morning peak.
_HOUR_SLOTS = ((0, 4), (4, 8), (8, 12), (12, 16), (16, 20), (20, 24))


def _insight_sources(usage: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(tool, model_row) pairs whose shares drive the synthetic rows."""
    sources = [
        (tool, model_row)
        for tool, app in usage["apps"].items()
        for model_row in app["models"]
    ]
    sources.extend(("openclaw", row) for row in usage["openclaw_models"])
    return sources


def _insight_rows(
    range_info: Mapping[str, Any], usage: Mapping[str, Any], seed: int
) -> list[dict[str, Any]]:
    """Rows in the shape `insights._fold_*` consume, summed to the usage totals.

    Drawn from `dense_usage` rather than its own RNG stream, the same way
    `dense_tools` and `_openclaw_contributions` are: facets and header totals
    that describe different windows are the failure this file exists to prevent.
    """
    start, end = _effective_span(range_info)
    if end < start:
        return []
    days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]

    day_rng = _rng(seed, "insights:days")
    weights: list[float] = []
    for day in days:
        # Roughly one day in eight is dark, so streaks and "n of N days active"
        # have something honest to report.
        if day_rng.random() < 0.11:
            weights.append(0.0)
            continue
        weekend = day.weekday() >= 5
        weights.append((0.33 if weekend else 1.0) * day_rng.triangular(0.25, 2.1, 0.9))

    active = [index for index, weight in enumerate(weights) if weight > 0]
    if not active:
        # `dense_usage` never reports a zero-total window, so the day draw must
        # not be able to paint itself into one: on a short custom range every day
        # can come up dark, and then there is nowhere to put the tokens. Hand the
        # window's own last day the weight rather than returning empty rows,
        # which would break the sums-to-the-header-totals rule this file exists
        # to keep.
        weights[-1] = 1.0
        active = [len(days) - 1]
    split = _split_int(int(usage["total_tokens"]), [weights[i] for i in active])
    day_tokens = [0] * len(days)
    for index, value in zip(active, split):
        day_tokens[index] = value
    msg_split = _split_int(int(usage["total_messages"]), [weights[i] for i in active])
    day_messages = [0] * len(days)
    for index, value in zip(active, msg_split):
        day_messages[index] = value

    sources = _insight_sources(usage)
    source_share_total = sum(row["tokens"] for _tool, row in sources) or 1
    rows: list[dict[str, Any]] = []
    for day, tokens, messages in zip(days, day_tokens, day_messages):
        if tokens <= 0:
            continue
        local = _rng(seed, f"insights:day:{day.isoformat()}")
        slot_hours = [
            max(range(lo, hi), key=lambda hour: _HOUR_BASE[hour] * local.uniform(0.5, 1.5))
            for lo, hi in _HOUR_SLOTS
        ]
        hour_weights = [
            _HOUR_BASE[hour] * (1.0 if index % 3 else local.uniform(0.7, 1.4))
            for index, hour in enumerate(slot_hours)
        ]
        per_hour = _split_int(tokens, hour_weights)
        per_hour_messages = _split_int(messages, hour_weights)
        for hour, hour_tokens, hour_messages in zip(slot_hours, per_hour, per_hour_messages):
            if hour_tokens <= 0:
                continue
            shares = [
                row["tokens"] / source_share_total * local.uniform(0.75, 1.25)
                for _tool, row in sources
            ]
            hour_parts = _split_int(hour_tokens, shares)
            hour_msg_parts = _split_int(hour_messages, shares)
            for (tool, model_row), part, part_messages in zip(sources, hour_parts, hour_msg_parts):
                if part <= 0:
                    continue
                per_token_cost = model_row["cost"] / model_row["tokens"] if model_row["tokens"] else 0.0
                rows.append(
                    {
                        "day": day.isoformat(),
                        "hour": hour,
                        "source": tool,
                        "model": str(model_row["name"]),
                        "tokens": part,
                        "prompt": int(part * .85),
                        "cached": int(part * .60),
                        "cost": per_token_cost * part,
                        "messages": part_messages,
                        "entries": max(1, round(part_messages / 6)) if part_messages else 1,
                    }
                )
    return rows


def _dense_projects(total_tokens: int, total_cost: float, total_messages: int, include_names: bool) -> dict[str, Any]:
    """A project ranking with the same reconciliation gap production has."""
    attributed_share = 1.0 - FIXTURE_PROJECT_GAP - FIXTURE_UNATTRIBUTED_SHARE
    visible = int(total_tokens * attributed_share)
    unattributed_tokens = int(total_tokens * FIXTURE_UNATTRIBUTED_SHARE)
    shares = [share for _name, share in FIXTURE_PROJECTS]
    parts = _split_int(visible, shares)
    # Cost is split the same three ways the tokens are. Handing the ranked rows
    # the whole window's cost while they hold 86% of its tokens put a sixth too
    # much money on the podium's "Top project" tile, which is the one figure a
    # fixture screenshot is read for.
    unattributed_cost = total_cost * FIXTURE_UNATTRIBUTED_SHARE
    cost_parts = _split_int(int(round(total_cost * attributed_share * 1_000_000)), shares)
    projects = [
        {
            "project": name,
            "tokens": part,
            "cost": round(cost / 1_000_000, 6),
            "messages": max(1, round(part / max(1, total_tokens) * total_messages)) if part else 0,
            "entries": max(1, round(part / 4_000_000)) if part else 0,
        }
        for (name, _share), part, cost in zip(FIXTURE_PROJECTS, parts, cost_parts)
    ]
    if not include_names:
        for index, entry in enumerate(projects, start=1):
            entry["project"] = f"project-{index}"
    return {
        "projects": _ranked({row["project"]: row for row in projects}, "project"),
        "unattributed": {
            "tokens": unattributed_tokens,
            "cost": round(unattributed_cost, 6),
            "messages": max(1, round(unattributed_tokens / max(1, total_tokens) * total_messages)) if total_tokens else 0,
            "entries": 0,
        },
        "attributed_project_count": len(projects),
        "names_included": bool(include_names),
    }


def dense_insights(
    range_info: Mapping[str, Any],
    facets: str | None = None,
    include_project_names: bool = True,
    seed: int = 0,
) -> dict[str, Any]:
    """Synthetic `/api/insights` payload, folded by the production fold functions.

    The rows are invented; the folds are not. That is what keeps this from
    drifting out of the shape contract `tests/api/test_insights_api.py` pins, which
    is the reason the route used to refuse rather than improvise. Real usage
    history is never read while a fixture is active.
    """
    selected = parse_facets(facets)
    usage = dense_usage(range_info, seed=seed)
    rows = _insight_rows(range_info, usage, seed)

    result: dict[str, Any] = {
        "schema_version": INSIGHTS_SCHEMA_VERSION,
        "range": dict(range_info),
        "facets": list(selected),
        "timezone": str(datetime.now().astimezone().tzinfo),
        "coverage": {
            "stored_sources": sorted({tool for tool, _row in _insight_sources(usage) if tool != "openclaw"}),
            "live_sources": ["openclaw"] if any(row["source"] == "openclaw" for row in rows) else [],
            "group_count": len(rows),
        },
        "totals": _rounded(
            {
                "tokens": sum(row["tokens"] for row in rows),
                "cost": sum(row["cost"] for row in rows),
                "messages": sum(row["messages"] for row in rows),
                "entries": sum(row["entries"] for row in rows),
            }
        ),
        "timestamp": _now_iso(),
        "fixture": {"name": "dense", "seed": seed},
    }

    if "hourly" in selected:
        result["hourly"] = _fold_hourly(rows)
    if "weekday" in selected:
        result["weekday"] = _fold_weekday(rows)
    if "heatmap" in selected:
        result["heatmap"] = _fold_heatmap(rows)
    if "daily" in selected:
        result["daily"] = _fold_daily(rows)
    if "tool_days" in selected:
        result["tool_days"] = _fold_tool_days(rows)
    if "replay_entries" in selected or "replay_groups" in selected:
        # Each synthetic group stands in for one uniquely addressable entry.
        # IDs stay the same whether project attribution is requested or not.
        rng = _rng(seed, "insights:replay-projects")
        refs = range(len(FIXTURE_PROJECTS) + 1)
        weights = [FIXTURE_PROJECT_GAP + FIXTURE_UNATTRIBUTED_SHARE]
        weights.extend(share for _, share in FIXTURE_PROJECTS)
        names = [None, *(name for name, _ in FIXTURE_PROJECTS)]
        entries = []
        for index, row in enumerate(rows):
            ref = rng.choices(refs, weights)[0] if "projects" in selected else 0
            entries.append(
                dict(
                    row,
                    entry_key=f"{seed}:{row['day']}:{index}",
                    project_ref=ref,
                    project=names[ref],
                    entries=1,
                )
            )
        if "replay_entries" in selected:
            result["replay_entries"] = _fold_replay(entries, per_entry=True)
        if "replay_groups" in selected:
            result["replay_groups"] = _fold_replay_groups(entries)
        if "projects" in selected and include_project_names:
            result["replay_projects"] = _fold_replay_projects(entries)
    if "replay" in selected:
        result["replay"] = _fold_replay(rows)

    if "models" in selected or "tools" in selected:
        models: dict[str, dict[str, Any]] = {}
        tools: dict[str, dict[str, Any]] = {}
        for row in rows:
            for bucket, name in ((models, row["model"]), (tools, row["source"])):
                entry = bucket.setdefault(name, {"tokens": 0, "cost": 0.0, "messages": 0, "entries": 0})
                entry["tokens"] += row["tokens"]
                entry["cost"] += row["cost"]
                entry["messages"] += row["messages"]
                entry["entries"] += row["entries"]
        if "models" in selected:
            ranked = _ranked(models, "model")
            result["models"] = {
                "ranked": ranked,
                "most_used": ranked[0]["model"] if ranked else None,
                "highest_cost": max(ranked, key=lambda row: row["cost"])["model"] if ranked else None,
            }
        if "tools" in selected:
            result["tools"] = {"ranked": _ranked(tools, "tool")}

    active_days = sorted({row["day"] for row in rows if row["tokens"]})
    if "streaks" in selected:
        current, longest = contribution_streaks([{"date": day} for day in active_days])
        span = 0
        if active_days:
            first = date.fromisoformat(active_days[0])
            last = date.fromisoformat(active_days[-1])
            span = (last - first).days + 1
        result["streaks"] = {
            "current_streak": current,
            "longest_streak": longest,
            "active_days": len(active_days),
            "total_days": span,
        }
    if "firsts" in selected:
        per_day: dict[str, int] = {}
        for row in rows:
            per_day[row["day"]] = per_day.get(row["day"], 0) + row["tokens"]
        busiest = max(per_day.items(), key=lambda item: item[1]) if per_day else None
        hourly = result.get("hourly") or _fold_hourly(rows)
        result["firsts"] = {
            "first_active_day": active_days[0] if active_days else None,
            "last_active_day": active_days[-1] if active_days else None,
            "busiest_day": busiest[0] if busiest else None,
            "busiest_day_tokens": busiest[1] if busiest else 0,
            "peak_hour": hourly.get("peak_hour"),
        }

    if "projects" in selected:
        result["projects"] = _dense_projects(
            int(usage["total_tokens"]),
            float(usage["total_cost"]),
            int(usage["total_messages"]),
            include_project_names,
        )

    return result


def _contribution(day: date, seed: int = 0) -> dict[str, Any]:
    day_rng = _rng(seed, f"stats:{day.isoformat()}")
    active = day_rng.random() > 0.16
    tokens = (
        0
        if not active
        else int(day_rng.triangular(22_000_000, 1_390_000_000, 310_000_000))
    )
    if active and day_rng.random() < 0.018:
        tokens += day_rng.randint(800_000_000, 1_180_000_000)
    input_tokens = int(tokens * day_rng.uniform(0.105, 0.125))
    cache_tokens = int(tokens * day_rng.uniform(0.715, 0.755))
    output_tokens = max(0, tokens - input_tokens - cache_tokens)
    messages = 0 if not active else day_rng.randint(47, 826)
    cost = round(
        input_tokens * 0.0000025
        + output_tokens * 0.0000105
        + cache_tokens * 0.00000025,
        6,
    )
    sources = []
    if active:
        for source_index in range(5):
            source_tokens = int(
                tokens * (0.33 - source_index * 0.045) * day_rng.uniform(0.94, 1.06)
            )
            sources.append(
                {
                    "source": TOOL_SPECS[
                        (day.toordinal() + source_index) % len(TOOL_SPECS)
                    ][0],
                    "modelId": SESSION_MODELS[
                        (day.toordinal() + source_index) % len(SESSION_MODELS)
                    ],
                    "providerId": ("openai", "anthropic", "google", "moonshot", "zai")[
                        source_index
                    ],
                    "tokens": {
                        "input": int(source_tokens * 0.12),
                        "output": int(source_tokens * 0.15),
                        "cacheRead": int(source_tokens * 0.73),
                        "cacheWrite": 0,
                        "reasoning": int(source_tokens * 0.025),
                    },
                    "cost": round(cost * (0.31 - source_index * 0.035), 6),
                    "messages": max(1, int(messages * (0.30 - source_index * 0.03))),
                }
            )
    return {
        "date": day.isoformat(),
        "totals": {"tokens": tokens, "cost": cost, "messages": messages},
        "intensity": 0
        if not active
        else min(7, 1 + int(math.log10(max(1, tokens / 10_000_000)) * 2)),
        "tokenBreakdown": {
            "input": input_tokens,
            "output": output_tokens,
            "cacheRead": cache_tokens,
            "cacheWrite": 0,
            "reasoning": int(output_tokens * 0.26),
        },
        "sources": sources,
    }


def dense_stats(year: int | None = None, seed: int = 0) -> dict[str, Any]:
    today = datetime.now().astimezone().date()
    if year is None:
        end = today
        start = end - timedelta(days=419)
    else:
        start = date(year, 1, 1)
        # Never past today: real `compute_stats` builds the contribution list from
        # dates that actually carry usage, so it cannot emit a future day. Asking
        # the year selector for the current year used to fill the graph through
        # December with fabricated activity.
        end = min(date(year, 12, 31), today)
    contributions = [
        _contribution(start + timedelta(days=index), seed)
        for index in range((end - start).days + 1)
    ]
    active = [row for row in contributions if row["totals"]["tokens"] > 0]
    total_tokens = sum(row["totals"]["tokens"] for row in active)
    total_cost = round(sum(row["totals"]["cost"] for row in active), 6)
    messages = sum(row["totals"]["messages"] for row in active)
    return {
        "stats": {
            "favorite_model": "gpt-5.6-sol",
            "most_used_model": "gpt-5.6-sol",
            "highest_cost_model": "claude-opus-4.1",
            "total_tokens": total_tokens,
            "messages": messages,
            "sessions": messages,
            "current_streak": 6,
            "longest_streak": 37,
            "active_days": len(active),
            "total_days": len(contributions),
        },
        "summary": {
            "totalTokens": total_tokens,
            "totalCost": total_cost,
            "activeDays": len(active),
            "totalDays": len(contributions),
        },
        "contributions": contributions,
        "meta": {"source": "dev-fixture", "synthetic": True, "seed": seed},
        "timestamp": _now_iso(),
    }


def dense_activity_insights(seed: int = 0) -> dict[str, Any]:
    insights_rng = _rng(seed, "activity-insights")
    tool_names = (
        "exec",
        "exec_command",
        "node_repl/js",
        "apply_patch",
        "browser/search",
        "browser/open",
        "write_stdin",
        "wait_agent",
        "request_user_input",
        "send_message",
        "view_image",
        "open_in_codex",
        "automation_update",
        "read_thread",
        "list_threads",
        "create_thread",
        "web/search_query",
        "web/open",
    )
    base_counts = [
        48_931,
        22_481,
        11_307,
        7_942,
        5_319,
        4_877,
        3_115,
        2_487,
        1_936,
        1_507,
        1_103,
        894,
        629,
        474,
        319,
        207,
        188,
        147,
    ]
    counts = [int(value * insights_rng.uniform(0.93, 1.07)) for value in base_counts]
    total_calls = sum(counts)
    distribution = [
        {"name": name, "count": count, "share": round(count / total_calls, 6)}
        for name, count in zip(tool_names, counts)
    ]
    reasoning_counts = {
        "xhigh": int(5_712 * insights_rng.uniform(0.94, 1.06)),
        "high": int(3_841 * insights_rng.uniform(0.94, 1.06)),
        "medium": int(1_936 * insights_rng.uniform(0.94, 1.06)),
        "low": int(812 * insights_rng.uniform(0.94, 1.06)),
        "ultra": int(307 * insights_rng.uniform(0.94, 1.06)),
    }
    reasoning_total = sum(reasoning_counts.values())
    reasoning_distribution = [
        {"effort": effort, "count": count, "share": round(count / reasoning_total, 6)}
        for effort, count in reasoning_counts.items()
    ]
    return {
        "scope": {
            "tool": "codex",
            "local": True,
            "primary_only": True,
            "synthetic": True,
        },
        "recorded_chats": {
            "value": int(1_284 * insights_rng.uniform(0.96, 1.04)),
            "coverage": {
                "primary_files": 1_516,
                "files_with_session_id": 1_493,
                "legacy_unavailable_records": 23,
            },
        },
        "reasoning": {
            "most_used": reasoning_distribution[0],
            "distribution": reasoning_distribution,
            "coverage": {
                "identified_turns": reasoning_total,
                "known_effort_turns": reasoning_total,
                "ambiguous_turns": 0,
                "excluded_records": 11,
            },
        },
        "tools": {
            "total_calls": total_calls,
            "most_used": distribution[0],
            "distribution": distribution,
            "coverage": {
                "named_calls": total_calls,
                "ambiguous_name_calls": 0,
                "excluded_records": 37,
            },
        },
        "timestamp": _now_iso(),
    }


def dense_quota(seed: int = 0) -> dict[str, Any]:
    now = int(datetime.now(timezone.utc).timestamp())
    provider_specs = (
        ("codex", "Pro", (("5h", "5-hour window", 78.4), ("7d", "7-day window", 63.7))),
        (
            "claude",
            "Max",
            (("session", "5-hour session", 91.2), ("weekly", "Weekly", 72.9)),
        ),
        (
            "antigravity",
            "AI Pro",
            (("pro", "Pro models", 54.3), ("flash", "Flash models", 26.8)),
        ),
        (
            "minimax",
            "Coding Plan",
            (("5h", "5-hour window", 18.6), ("weekly", "Weekly", 44.1)),
        ),
        (
            "kimi",
            "Allegretto",
            (("5h", "5-hour window", 37.5), ("plan", "Weekly", 81.3)),
        ),
        (
            "grok",
            "SuperGrok",
            (("2h", "2-hour window", 69.7), ("monthly", "Monthly", 33.4)),
        ),
        (
            "zai",
            "GLM Coding Pro",
            (("5h", "5-hour window", 47.8), ("monthly", "Monthly", 58.9)),
        ),
    )
    providers = {}
    for provider_index, (provider, plan, bucket_specs) in enumerate(provider_specs):
        provider_rng = _rng(seed, f"quota:{provider}")
        buckets = []
        for bucket_index, (bucket, label, used) in enumerate(bucket_specs):
            varied_used = round(
                min(97.0, max(3.0, used + provider_rng.uniform(-4.8, 4.8))), 1
            )
            buckets.append(
                {
                    "account": "default",
                    "bucket": bucket,
                    "bucket_label": label,
                    "used_percent": varied_used,
                    "remaining_percent": round(100 - varied_used, 1),
                    "resets_at": now
                    + (bucket_index + 1) * 18_000
                    + provider_index * 2_100,
                    "captured_at": now - provider_index * 71,
                    "source": f"{provider}_api",
                    "status": "ok",
                    "unlimited": False,
                }
            )
        providers[provider] = {
            "provider": provider,
            "network_enabled": True,
            "plan": plan,
            "buckets": buckets,
            "status": "ok" if provider_index not in {3, 5} else "stale",
            "status_detail": None
            if provider_index not in {3, 5}
            else "Last provider response is older than the configured poll interval.",
            "status_at": now - provider_index * 71,
            "updated_at": now - provider_index * 71,
            "sources": [f"{provider}_api"],
            "estimated": provider == "codex",
            "detected": True,
        }
    return {
        "providers": providers,
        "consent": {
            "credential_scan": False,
            **{f"{provider}_api": False for provider in providers},
        },
        "enabled": True,
        "poll": {
            "enabled": True,
            "network_enabled": False,
            "interval": 1800,
            "interval_source": "dev-fixture",
            "interval_minutes": 30,
            "interval_choices": [15, 30, 60, 120],
            "last_run": now,
            "kill_switch": True,
        },
        "timestamp": now,
    }


def dense_quota_history(granularity: str = "hour", seed: int = 0) -> dict[str, Any]:
    now = int(datetime.now(timezone.utc).timestamp())
    step = 3600 if granularity == "hour" else 86_400
    series = []
    for provider_index, (provider, _plan, bucket_specs) in enumerate(
        (
            ("codex", "Pro", (("5h", "5-hour window", 0), ("7d", "7-day window", 0))),
            (
                "claude",
                "Max",
                (("session", "5-hour session", 0), ("weekly", "Weekly", 0)),
            ),
            (
                "antigravity",
                "AI Pro",
                (("pro", "Pro models", 0), ("flash", "Flash models", 0)),
            ),
            ("kimi", "Allegretto", (("5h", "5-hour window", 0), ("plan", "Weekly", 0))),
        )
    ):
        for bucket_index, (bucket, label, _value) in enumerate(bucket_specs):
            series_rng = _rng(seed, f"quota-history:{granularity}:{provider}:{bucket}")
            phase = series_rng.uniform(0, 17)
            slope = series_rng.uniform(3.35, 4.05)
            points = []
            consumption = []
            for point_index in range(72):
                captured_at = now - (71 - point_index) * step
                used = round(
                    (
                        provider_index * 13
                        + bucket_index * 19
                        + phase
                        + point_index * slope
                    )
                    % 96,
                    1,
                )
                points.append({"captured_at": captured_at, "used_percent": used})
                consumption.append(
                    {
                        "period_start": captured_at,
                        "consumed_percent": round(
                            1.2 + (point_index * 1.7 + phase / 3) % 11,
                            1,
                        ),
                    }
                )
            series.append(
                {
                    "provider": provider,
                    "account": "default",
                    "bucket": bucket,
                    "bucket_label": label,
                    "points": points,
                    "consumption": consumption,
                    "estimated": provider == "codex",
                }
            )
    return {"granularity": granularity, "series": series, "any_estimated": True}


def fixture_year_days(year: int) -> int:
    """Small public helper used by tests to pin leap-year fixture coverage."""
    return 366 if calendar.isleap(year) else 365
