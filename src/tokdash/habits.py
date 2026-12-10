"""Session habits for the Report tab (issue #97).

Three questions about how sessions are used, answered from the session records
Tokdash already keeps and nothing else -- no new source is read, nothing leaves
the machine, and every figure is a count or a quantile of recorded values:

* session shape: how many token events a session runs, how much active time it
  takes, and how many sessions a working day holds, per harness and overall;
* context use: how close a session's largest prompt came to its model's context
  window, for the turns whose harness recorded that window next to the usage.
  A model with no recorded window has no utilisation figure. There is no table of
  advertised windows here on purpose: a harness can run a model at a different
  window from the one a vendor page lists (a 1M beta, a reduced default), so a
  guessed denominator would put a confident wrong number on the page;
* cache reuse: cache reads as a share of prompt tokens, using the sessions'
  normalised buckets, which is the same ratio the Overview's hit rate prints
  (``tokens_in`` already folds cache writes in, ``tokens_cache`` is cache reads).

A handful of deterministic rules turn those figures into observations. Every
threshold they use lives in ``HABIT_THRESHOLDS`` and travels in the payload, so
the page prints the numbers the rules were judged against rather than a copy.

The work is split so the dev fixture and the tests drive the same fold the route
runs: ``session_facts`` reduces one summarised session to the few numbers the
fold needs, ``fold_habits`` turns a list of those into the payload body, and
``compute_habits`` is the route's reader around both.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Dict, Iterable, Mapping, Optional

from .compute import resolve_period
from .sessions import (
    SESSION_TOOLS,
    TOOL_LABELS,
    _include_codex_review_sessions,
    _raw_sessions_for_tool,
    _summarize_session,
    _window_bounds,
    recorded_context_window,
)
from .usage_store import UsageDatabaseSchemaTooNewError

logger = logging.getLogger(__name__)

HABITS_SCHEMA_VERSION = 1

#: Every rule threshold, in one place. The payload echoes this mapping so the
#: page can print the thresholds next to the observations they produced.
HABIT_THRESHOLDS: Dict[str, Any] = {
    # A session counts as having run close to its context window when its largest
    # prompt reached this share of the window its harness recorded for the model.
    "context_high_share": 0.80,
    # A harness whose cache reads are below this share of its prompt tokens...
    "cache_low_share": 0.50,
    # ...over at least this many prompt tokens, so a handful of short sessions
    # cannot raise an observation on their own.
    "cache_min_prompt_tokens": 1_000_000,
    # The observation list stays short; the tables carry everything else.
    "max_observations": 4,
}

def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _local_day(timestamp_ms: int) -> str:
    """The server-local calendar day of an epoch-ms stamp (same zone as /api/insights)."""
    return date.fromtimestamp(timestamp_ms / 1000).isoformat()


def quantile(values: Iterable[float], q: float) -> Optional[float]:
    """Linear-interpolated quantile (numpy's default method); None when empty."""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    fraction = position - low
    return ordered[low] + (ordered[high] - ordered[low]) * fraction


def _spread(values: list[float], *, digits: int = 1, with_max: bool = False) -> Optional[Dict[str, Any]]:
    if not values:
        return None
    def rounded(value: float) -> float:
        # Durations are whole milliseconds; counts and shares keep their digits.
        return int(round(value)) if digits == 0 else round(value, digits)

    out: Dict[str, Any] = {
        "median": rounded(quantile(values, 0.5) or 0.0),
        "p75": rounded(quantile(values, 0.75) or 0.0),
    }
    if with_max:
        out["max"] = rounded(max(values))
    return out


def _share(numerator: int, denominator: int) -> Optional[float]:
    return round(numerator / denominator, 4) if denominator > 0 else None


def _cache_share(prompt_tokens: int, cache_read_tokens: int) -> Optional[float]:
    """Cache reads over prompt tokens, or None when no cache read was recorded.

    Zero cache reads print as unavailable rather than 0%: several sources never
    record a cache split at all, and "this harness reported no cache reads" is
    not the claim "nothing was reused".
    """
    if cache_read_tokens <= 0:
        return None
    return _share(cache_read_tokens, prompt_tokens)


def session_facts(
    tool: str,
    raw: Mapping[str, Any],
    summary: Mapping[str, Any],
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """One summarised session, reduced to what ``fold_habits`` reads.

    ``summary`` is ``sessions._summarize_session`` for the same window, so the
    event count and the active time are the figures Sessions and Active Time
    print for this session. The turn loop only adds what a summary does not
    keep: the days the session touched, its prompt and cache-read totals, and
    per model the largest prompt as a share of that turn's recorded window.
    """
    models: Dict[str, Dict[str, Any]] = {}
    days: set[str] = set()
    prompt_tokens = 0
    cache_read_tokens = 0
    calls = 0
    for turn in raw.get("turns") or ():
        stamp = _int(turn.get("timestamp_ms"))
        if since_ms is not None and stamp < since_ms:
            continue
        if until_ms is not None and stamp >= until_ms:
            continue
        calls += 1
        if stamp > 0:
            days.add(_local_day(stamp))
        tokens_in = max(0, _int(turn.get("tokens_in")))
        tokens_cache = max(0, _int(turn.get("tokens_cache")))
        prompt = tokens_in + tokens_cache
        prompt_tokens += prompt
        cache_read_tokens += tokens_cache
        model = str(turn.get("model") or "unknown")
        entry = models.get(model)
        if entry is None:
            entry = models[model] = {
                "prompt_tokens": 0,
                "cache_read_tokens": 0,
                "peak_share": None,
                "window": None,
            }
        entry["prompt_tokens"] += prompt
        entry["cache_read_tokens"] += tokens_cache
        window = recorded_context_window(turn.get("_context_window"))
        if window is not None:
            share = prompt / window
            if entry["peak_share"] is None or share > entry["peak_share"]:
                entry["peak_share"] = share
                entry["window"] = window
    if not calls:
        return None
    return {
        "tool": tool,
        "calls": calls,
        "active_ms": max(0, _int(summary.get("active_ms"))),
        "days": sorted(days),
        "prompt_tokens": prompt_tokens,
        "cache_read_tokens": cache_read_tokens,
        "models": models,
    }


def _shape(facts: list[Mapping[str, Any]]) -> Dict[str, Any]:
    """Session counts and spreads for one group of sessions."""
    days: set[str] = set()
    for fact in facts:
        days.update(fact.get("days") or ())
    calls = [float(_int(fact.get("calls"))) for fact in facts]
    active = [float(_int(fact.get("active_ms"))) for fact in facts]
    prompt_tokens = sum(_int(fact.get("prompt_tokens")) for fact in facts)
    cache_read_tokens = sum(_int(fact.get("cache_read_tokens")) for fact in facts)
    return {
        "session_count": len(facts),
        "active_days": len(days),
        "sessions_per_active_day": round(len(facts) / len(days), 2) if days else None,
        "events": _spread(calls),
        "single_event_sessions": sum(1 for value in calls if value <= 1),
        "active_ms": _spread(active, digits=0),
        "prompt_tokens": prompt_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_share": _cache_share(prompt_tokens, cache_read_tokens),
    }


def _context_rows(facts: list[Mapping[str, Any]], high_share: float) -> list[Dict[str, Any]]:
    grouped: Dict[tuple[str, str], Dict[str, Any]] = {}
    for fact in facts:
        tool = str(fact.get("tool") or "unknown")
        for model, entry in (fact.get("models") or {}).items():
            row = grouped.get((tool, model))
            if row is None:
                row = grouped[(tool, model)] = {
                    "sessions": 0,
                    "prompt_tokens": 0,
                    "cache_read_tokens": 0,
                    "peaks": [],
                    "windows": {},
                }
            row["sessions"] += 1
            row["prompt_tokens"] += _int(entry.get("prompt_tokens"))
            row["cache_read_tokens"] += _int(entry.get("cache_read_tokens"))
            peak = entry.get("peak_share")
            window = recorded_context_window(entry.get("window"))
            if peak is not None and window is not None:
                row["peaks"].append(float(peak))
                row["windows"][window] = row["windows"].get(window, 0) + 1

    rows: list[Dict[str, Any]] = []
    for (tool, model), row in grouped.items():
        peaks = row["peaks"]
        windows = row["windows"]
        # The window most measured sessions ran at; ties go to the larger one so
        # the printed denominator never overstates how full the sessions were.
        window = max(windows.items(), key=lambda item: (item[1], item[0]))[0] if windows else None
        rows.append(
            {
                "tool": tool,
                "tool_label": TOOL_LABELS.get(tool, tool.replace("_", " ").title()),
                "model": model,
                "sessions": row["sessions"],
                "prompt_tokens": row["prompt_tokens"],
                "cache_read_tokens": row["cache_read_tokens"],
                "cache_share": _cache_share(row["prompt_tokens"], row["cache_read_tokens"]),
                "context_window": window,
                "context_windows_seen": len(windows),
                "measured_sessions": len(peaks),
                "peak_share": _spread(peaks, digits=4, with_max=True),
                "sessions_over_threshold": (
                    sum(1 for peak in peaks if peak >= high_share) if peaks else None
                ),
            }
        )
    rows.sort(key=lambda item: (-item["sessions"], -item["prompt_tokens"], item["tool"], item["model"]))
    return rows


def _observations(
    by_tool: list[Mapping[str, Any]],
    models: list[Mapping[str, Any]],
    thresholds: Mapping[str, Any],
) -> list[Dict[str, Any]]:
    high = float(thresholds["context_high_share"])
    low = float(thresholds["cache_low_share"])
    floor = int(thresholds["cache_min_prompt_tokens"])

    context = [
        {
            "kind": "context_high",
            "tool": row["tool"],
            "model": row["model"],
            "sessions": row["sessions_over_threshold"],
            "measured_sessions": row["measured_sessions"],
            "threshold": high,
        }
        for row in models
        if row.get("measured_sessions") and _int(row.get("sessions_over_threshold")) > 0
    ]
    context.sort(key=lambda item: (-item["sessions"], item["tool"], item["model"]))

    cache = [
        {
            "kind": "cache_low",
            "tool": row["tool"],
            "cache_share": row["cache_share"],
            "prompt_tokens": row["prompt_tokens"],
            "threshold": low,
        }
        for row in by_tool
        if row.get("cache_share") is not None
        and _int(row.get("prompt_tokens")) >= floor
        and float(row["cache_share"]) < low
    ]
    cache.sort(key=lambda item: (-item["prompt_tokens"], item["tool"]))

    return (context + cache)[: max(0, int(thresholds["max_observations"]))]


def fold_habits(
    facts: Iterable[Mapping[str, Any]],
    *,
    thresholds: Mapping[str, Any] = HABIT_THRESHOLDS,
) -> Dict[str, Any]:
    """The payload body from a list of ``session_facts`` results.

    Pure and order-independent: the same facts in any order fold to the same
    payload, which is what lets the dev fixture feed it invented sessions.
    """
    rows = [fact for fact in facts if fact]
    per_tool: Dict[str, list[Mapping[str, Any]]] = {}
    for fact in rows:
        per_tool.setdefault(str(fact.get("tool") or "unknown"), []).append(fact)

    by_tool = [
        {"tool": tool, "tool_label": TOOL_LABELS.get(tool, tool.replace("_", " ").title()), **_shape(group)}
        for tool, group in per_tool.items()
    ]
    by_tool.sort(key=lambda item: (-item["session_count"], -item["prompt_tokens"], item["tool"]))
    models = _context_rows(rows, float(thresholds["context_high_share"]))
    return {
        "thresholds": dict(thresholds),
        "overall": _shape(rows),
        "by_tool": by_tool,
        "models": models,
        "observations": _observations(by_tool, models, thresholds),
    }


def compute_habits(
    period: str = "today",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_review_sessions: Optional[bool] = None,
) -> Dict[str, Any]:
    """Session habits for one window, across every session tool.

    Reads the same per-tool sessions /api/active-time reads, through the same
    loaders, so the session count here is the one that card counts. One tool
    failing drops that tool, and the payload names it, rather than the figure.
    """
    include_codex_review = _include_codex_review_sessions(include_review_sessions)
    since_ms, until_ms = _window_bounds(period, date_from, date_to)

    facts: list[Dict[str, Any]] = []
    unavailable: Dict[str, str] = {}
    for tool in SESSION_TOOLS:
        try:
            tool_facts: list[Dict[str, Any]] = []
            sessions = _raw_sessions_for_tool(tool, since_ms=since_ms, until_ms=until_ms)
            for raw in sessions.values():
                if tool == "codex" and raw.get("is_review_session") and not include_codex_review:
                    continue
                summary = _summarize_session(raw, since_ms=since_ms, until_ms=until_ms)
                if not summary:
                    continue
                fact = session_facts(tool, raw, summary, since_ms, until_ms)
                if fact:
                    tool_facts.append(fact)
        except UsageDatabaseSchemaTooNewError:
            raise
        except Exception as error:  # noqa: BLE001 - one broken source must not blank the rest
            logger.warning("session habits unavailable for %s: %s", tool, error, exc_info=True)
            unavailable[tool] = str(error) or error.__class__.__name__
            continue
        facts.extend(tool_facts)

    return {
        "schema_version": HABITS_SCHEMA_VERSION,
        "range": resolve_period(period, date_from, date_to),
        "timezone": str(datetime.now().astimezone().tzinfo),
        "include_review_sessions": include_codex_review,
        **fold_habits(facts),
        "unavailable_tools": sorted(unavailable),
        "timestamp": datetime.now().isoformat(),
    }
