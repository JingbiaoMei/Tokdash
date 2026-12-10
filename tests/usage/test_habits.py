"""Session habits (issue #97): the fold, the per-session reduction, the route.

The fold is pure, so most of these build session facts by hand and read the
payload back. The reader tests install fake session loaders over
``sessions._raw_sessions_for_tool``, the same seam the active-time tests use,
which is also what lets them check the two endpoints count the same sessions.
The Codex tests write a real rollout and read it through both the stored and
the live session paths, because the recorded context window rides in the turns
those paths build.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException

from tokdash import api, habits, sessions
from tokdash.compute import resolve_period
from tokdash.dev_fixtures import dense_active_time, dense_habits
from tokdash.habits import HABIT_THRESHOLDS, compute_habits, fold_habits, quantile, session_facts
from tokdash.sources.coding_tools import _sig_cache
from tokdash.usage_store import UsageDatabaseSchemaTooNewError

MINUTE = 60_000
# Noon UTC keeps every stamp on one local calendar day in any zone the suite runs in.
NOON = int(datetime(2026, 9, 2, 12, tzinfo=timezone.utc).timestamp() * 1000)


def _fact(tool, calls, *, days=("2026-09-02",), active_ms=0, prompt=0, cache=0, models=None):
    return {
        "tool": tool,
        "calls": calls,
        "active_ms": active_ms,
        "days": list(days),
        "prompt_tokens": prompt,
        "cache_read_tokens": cache,
        "models": models
        if models is not None
        else {"m": {"prompt_tokens": prompt, "cache_read_tokens": cache, "peak_share": None, "window": None}},
    }


def _turn(offset_min, *, model="m", tokens_in=0, tokens_cache=None, window=None, **extra):
    turn = {
        "timestamp_ms": NOON + offset_min * MINUTE,
        "model": model,
        "tokens_in": tokens_in,
        "tokens_out": 10,
        "tokens_reasoning": 0,
        "tokens": tokens_in + (tokens_cache or 0) + 10,
        "cost": 0.0,
        **extra,
    }
    if tokens_cache is not None:
        turn["tokens_cache"] = tokens_cache
    if window is not None:
        turn["_context_window"] = window
    return turn


def _raw(session_id, turns, **extra):
    return {"session_id": session_id, "project": "p", "turns": turns, **extra}


# --- quantiles and the fold -------------------------------------------------


def test_quantile_interpolates_linearly_and_answers_none_for_nothing():
    assert quantile([], 0.5) is None
    assert quantile([7], 0.75) == 7
    assert quantile([1, 2, 3, 4], 0.5) == 2.5
    assert quantile([4, 1, 3, 2], 0.75) == pytest.approx(3.25)


def test_fold_counts_sessions_per_active_day_and_their_spread():
    facts = [
        _fact("codex", 1, days=["2026-09-01"], active_ms=0),
        _fact("codex", 9, days=["2026-09-01", "2026-09-02"], active_ms=6 * MINUTE),
        _fact("claude", 20, days=["2026-09-02"], active_ms=30 * MINUTE),
        _fact("claude", 40, days=["2026-09-03"], active_ms=50 * MINUTE),
    ]
    body = fold_habits(facts)
    overall = body["overall"]
    assert overall["session_count"] == 4
    assert overall["active_days"] == 3
    assert overall["sessions_per_active_day"] == pytest.approx(1.33)
    assert overall["events"] == {"median": 14.5, "p75": 25.0}
    assert overall["single_event_sessions"] == 1
    assert overall["active_ms"] == {"median": 18 * MINUTE, "p75": 35 * MINUTE}
    assert isinstance(overall["active_ms"]["median"], int)

    by_tool = {row["tool"]: row for row in body["by_tool"]}
    assert by_tool["codex"]["active_days"] == 2
    assert by_tool["codex"]["sessions_per_active_day"] == 1.0
    assert by_tool["codex"]["tool_label"] == "Codex"
    assert by_tool["claude"]["events"] == {"median": 30.0, "p75": 35.0}


def test_fold_is_independent_of_the_order_sessions_arrive_in():
    facts = [_fact("codex", n, days=[f"2026-09-0{1 + n % 3}"], prompt=n * 1000, cache=n * 400) for n in range(1, 9)]
    assert fold_habits(facts) == fold_habits(list(reversed(facts)))


def test_an_empty_window_folds_to_counts_of_zero_and_no_spreads():
    body = fold_habits([])
    assert body["overall"]["session_count"] == 0
    assert body["overall"]["sessions_per_active_day"] is None
    assert body["overall"]["events"] is None and body["overall"]["active_ms"] is None
    assert body["overall"]["cache_share"] is None
    assert body["by_tool"] == [] and body["models"] == [] and body["observations"] == []
    assert body["thresholds"] == HABIT_THRESHOLDS


def test_cache_share_is_unavailable_where_no_cache_read_was_recorded():
    facts = [
        _fact("reasonix", 5, prompt=2_000_000, cache=0),
        _fact("kimi", 5, prompt=2_000_000, cache=500_000),
    ]
    body = fold_habits(facts)
    by_tool = {row["tool"]: row for row in body["by_tool"]}
    # No cache reads recorded is not 0% reuse: the source may never split them out.
    assert by_tool["reasonix"]["cache_share"] is None
    assert by_tool["kimi"]["cache_share"] == 0.25
    # ...and so only the harness that records cache reads can raise an observation.
    assert [(item["kind"], item["tool"]) for item in body["observations"]] == [("cache_low", "kimi")]


def test_low_cache_reuse_needs_the_prompt_volume_floor():
    floor = HABIT_THRESHOLDS["cache_min_prompt_tokens"]
    small = fold_habits([_fact("kimi", 3, prompt=floor - 1, cache=10)])
    assert small["observations"] == []
    large = fold_habits([_fact("kimi", 3, prompt=floor, cache=10)])
    assert large["observations"][0] == {
        "kind": "cache_low",
        "tool": "kimi",
        "cache_share": 0.0,
        "prompt_tokens": floor,
        "threshold": HABIT_THRESHOLDS["cache_low_share"],
    }
    at_threshold = fold_habits([_fact("kimi", 3, prompt=floor, cache=floor // 2)])
    assert at_threshold["observations"] == [], "the rule is strictly below the threshold"


def test_context_rows_report_only_recorded_windows():
    def models(peak, window):
        return {"gpt": {"prompt_tokens": 100, "cache_read_tokens": 90, "peak_share": peak, "window": window}}

    facts = [
        _fact("codex", 10, models=models(0.5, 272_000)),
        _fact("codex", 10, models=models(0.85, 272_000)),
        _fact("codex", 10, models=models(0.95, 272_000)),
        # A session parsed before windows were recorded: counted, not measured.
        _fact("codex", 10, models=models(None, None)),
        _fact("claude", 10, models={"opus": {"prompt_tokens": 50, "cache_read_tokens": 0, "peak_share": None, "window": None}}),
    ]
    body = fold_habits(facts)
    rows = {(row["tool"], row["model"]): row for row in body["models"]}

    measured = rows[("codex", "gpt")]
    assert measured["sessions"] == 4
    assert measured["measured_sessions"] == 3
    assert measured["context_window"] == 272_000
    assert measured["peak_share"] == {"median": 0.85, "p75": 0.9, "max": 0.95}
    assert measured["sessions_over_threshold"] == 2

    unknown = rows[("claude", "opus")]
    assert unknown["context_window"] is None
    assert unknown["measured_sessions"] == 0
    assert unknown["peak_share"] is None
    assert unknown["sessions_over_threshold"] is None
    assert unknown["cache_share"] is None

    assert body["observations"] == [
        {
            "kind": "context_high",
            "tool": "codex",
            "model": "gpt",
            "sessions": 2,
            "measured_sessions": 3,
            "threshold": HABIT_THRESHOLDS["context_high_share"],
        }
    ]


def test_a_mixed_window_reports_the_one_most_sessions_ran_at():
    def at(window):
        return {"gpt": {"prompt_tokens": 1, "cache_read_tokens": 0, "peak_share": 0.1, "window": window}}

    body = fold_habits([_fact("codex", 2, models=at(400_000)), _fact("codex", 2, models=at(272_000)), _fact("codex", 2, models=at(272_000))])
    row = body["models"][0]
    assert row["context_window"] == 272_000 and row["context_windows_seen"] == 2


def test_observations_are_capped_and_ordered():
    facts = []
    for index in range(6):
        facts.append(
            _fact(
                f"tool{index}",
                5,
                prompt=5_000_000 + index,
                cache=100,
                models={f"m{index}": {"prompt_tokens": 1, "cache_read_tokens": 0, "peak_share": 0.9, "window": 1000}},
            )
        )
    body = fold_habits(facts)
    kinds = [item["kind"] for item in body["observations"]]
    assert len(kinds) == HABIT_THRESHOLDS["max_observations"]
    # Context first (the one a reader can act on inside a session), then cache.
    assert kinds == ["context_high"] * HABIT_THRESHOLDS["max_observations"]
    tools = [item["tool"] for item in body["observations"]]
    assert tools == sorted(tools)


# --- one session reduced -----------------------------------------------------


def test_session_facts_keep_only_the_window_and_add_prompt_and_cache():
    raw = _raw(
        "s",
        [
            _turn(-90, tokens_in=999, tokens_cache=999),  # before the window
            _turn(0, tokens_in=100, tokens_cache=900),
            _turn(5, tokens_in=50, tokens_cache=1950),
            _turn(600, tokens_in=1, tokens_cache=1),  # after the window
        ],
    )
    since, until = NOON - MINUTE, NOON + 60 * MINUTE
    summary = sessions._summarize_session(raw, since_ms=since, until_ms=until)
    fact = session_facts("claude", raw, summary, since, until)
    assert fact["calls"] == summary["token_events"] == 2
    assert fact["active_ms"] == summary["active_ms"]
    assert fact["prompt_tokens"] == 3000
    assert fact["cache_read_tokens"] == 2850
    assert fact["models"]["m"]["peak_share"] is None


def test_a_session_with_no_cache_fields_reads_as_zero_cache_not_an_error():
    raw = _raw("s", [_turn(0, tokens_in=500)])
    summary = sessions._summarize_session(raw)
    fact = session_facts("reasonix", raw, summary)
    assert fact["calls"] == 1
    assert fact["prompt_tokens"] == 500 and fact["cache_read_tokens"] == 0
    assert fold_habits([fact])["by_tool"][0]["cache_share"] is None


def test_a_single_turn_session_is_measured_from_its_only_prompt():
    raw = _raw("s", [_turn(0, tokens_in=10_000, tokens_cache=126_000, window=272_000)])
    fact = session_facts("codex", raw, sessions._summarize_session(raw))
    assert fact["calls"] == 1
    assert fact["models"]["m"]["peak_share"] == pytest.approx(136_000 / 272_000)
    assert fact["models"]["m"]["window"] == 272_000
    body = fold_habits([fact])
    assert body["overall"]["single_event_sessions"] == 1
    assert body["models"][0]["peak_share"]["max"] == 0.5


def test_peak_share_is_per_model_and_per_turn_window():
    raw = _raw(
        "s",
        [
            _turn(0, model="a", tokens_in=100, tokens_cache=100, window=1000),
            _turn(1, model="a", tokens_in=100, tokens_cache=500, window=1000),
            _turn(2, model="b", tokens_in=900, tokens_cache=0, window=1000),
            _turn(3, model="c", tokens_in=999_999, tokens_cache=0),  # no recorded window
        ],
    )
    fact = session_facts("codex", raw, sessions._summarize_session(raw))
    assert fact["models"]["a"]["peak_share"] == pytest.approx(0.6)
    assert fact["models"]["b"]["peak_share"] == pytest.approx(0.9)
    assert fact["models"]["c"]["peak_share"] is None


@pytest.mark.parametrize("window", [0, -5, True, "272000", 2.5, float("nan"), 10_000_001, None])
def test_a_malformed_recorded_window_is_no_window(window):
    raw = _raw("s", [_turn(0, tokens_in=100, tokens_cache=100)])
    raw["turns"][0]["_context_window"] = window
    fact = session_facts("codex", raw, sessions._summarize_session(raw))
    assert fact["models"]["m"]["peak_share"] is None


def test_a_session_with_no_turn_in_the_window_is_no_session():
    raw = _raw("s", [_turn(0, tokens_in=1)])
    assert session_facts("codex", raw, {"active_ms": 0}, NOON + MINUTE, NOON + 2 * MINUTE) is None


# --- the reader --------------------------------------------------------------


def _install_loaders(monkeypatch, by_tool, *, failing=()):
    def fake(tool, since_ms=None, until_ms=None):
        if tool in failing:
            raise RuntimeError(f"{tool} store unreadable")
        return by_tool.get(tool, {})

    monkeypatch.setattr(sessions, "_raw_sessions_for_tool", fake)
    monkeypatch.setattr(habits, "_raw_sessions_for_tool", fake)


def _fake_sessions():
    return {
        "codex": {
            "a": _raw("a", [_turn(0, tokens_in=10, tokens_cache=90, window=1000), _turn(3, tokens_in=10, tokens_cache=840, window=1000)]),
            "review": _raw("review", [_turn(1, tokens_in=5, tokens_cache=5)], is_review_session=True),
        },
        "claude": {
            "b": _raw("b", [_turn(2, tokens_in=40, tokens_cache=60)]),
            "c": _raw("c", [_turn(4, tokens_in=1, tokens_cache=0), _turn(9, tokens_in=1, tokens_cache=0)]),
        },
    }


def test_compute_habits_counts_the_sessions_active_time_counts(monkeypatch):
    _install_loaders(monkeypatch, _fake_sessions())
    day = "2026-09-02"
    for include in (True, False):
        payload = compute_habits("today", day, day, include_review_sessions=include)
        active = sessions.get_active_time_data("today", day, day, include_review_sessions=include)
        counts = {row["tool"]: row["session_count"] for row in payload["by_tool"]}
        assert counts == {
            tool: row["session_count"] for tool, row in active["by_tool"].items() if row["session_count"]
        }
        assert payload["include_review_sessions"] is include
    payload = compute_habits("today", day, day, include_review_sessions=True)
    assert payload["schema_version"] == habits.HABITS_SCHEMA_VERSION
    assert payload["range"]["from"] == day and payload["range"]["recognized"] is True
    assert payload["overall"]["session_count"] == 4
    assert payload["observations"][0]["kind"] == "context_high"
    assert payload["unavailable_tools"] == []


def test_one_unreadable_tool_is_named_and_the_rest_still_answer(monkeypatch):
    _install_loaders(monkeypatch, _fake_sessions(), failing=("claude",))
    payload = compute_habits("today", "2026-09-02", "2026-09-02", include_review_sessions=True)
    assert payload["unavailable_tools"] == ["claude"]
    assert [row["tool"] for row in payload["by_tool"]] == ["codex"]


def test_a_too_new_database_is_not_swallowed_as_one_unavailable_tool(monkeypatch):
    def too_new(tool, since_ms=None, until_ms=None):
        raise UsageDatabaseSchemaTooNewError(path=Path("x"), found=99, supported=1)

    monkeypatch.setattr(habits, "_raw_sessions_for_tool", too_new)
    with pytest.raises(UsageDatabaseSchemaTooNewError):
        compute_habits("today", "2026-09-02", "2026-09-02")


# --- the route ---------------------------------------------------------------


def test_the_route_caches_per_window_and_review_choice(monkeypatch):
    calls = []

    def fake(period, date_from, date_to, include_review_sessions=None):
        calls.append((period, date_from, date_to, include_review_sessions))
        return {"overall": {"session_count": len(calls)}}

    monkeypatch.setattr(api, "compute_habits", fake)
    api._clear_cache()
    try:
        first = api.get_habits(date_from="2020-01-01", date_to="2020-01-31", include_review_sessions=True)
        again = api.get_habits(date_from="2020-01-01", date_to="2020-01-31", include_review_sessions=True)
        other = api.get_habits(date_from="2020-01-01", date_to="2020-01-31", include_review_sessions=False)
        refreshed = api.get_habits(
            date_from="2020-01-01", date_to="2020-01-31", include_review_sessions=True, refresh=True
        )
    finally:
        api._clear_cache()
    assert first["overall"] == again["overall"] == {"session_count": 1}
    assert other["overall"] == {"session_count": 2}
    assert refreshed["overall"] == {"session_count": 3}
    assert first["response_cache"]["status"] == "recomputed"
    assert again["response_cache"]["served_from_cache"] is True
    # A closed window carries no capture-day stamp; an open one does.
    assert "_asof_" not in api._habits_cache_key("today", "2020-01-01", "2020-01-31", True)
    today = api._local_today().isoformat()
    assert "_asof_" in api._habits_cache_key("today", today, today, True)


def test_the_route_refuses_a_malformed_date():
    with pytest.raises(HTTPException) as caught:
        api.get_habits(date_from="2026-13-01", date_to="2026-13-02")
    assert caught.value.status_code == 400


def test_the_dense_fixture_answers_without_reading_real_sessions(monkeypatch):
    def never(*_args, **_kwargs):
        raise AssertionError("compute_habits ran while a fixture was active")

    monkeypatch.setattr(api, "compute_habits", never)
    had = hasattr(api.app.state, "dev_fixture")
    previous = getattr(api.app.state, "dev_fixture", "")
    api.app.state.dev_fixture = "dense"
    try:
        payload = api.get_habits(date_from="2026-09-01", date_to="2026-09-30", include_review_sessions=True)
    finally:
        if had:
            api.app.state.dev_fixture = previous
        else:
            del api.app.state.dev_fixture
    assert payload["fixture"]["name"] == "dense"
    assert payload["overall"]["session_count"] > 0
    kinds = {item["kind"] for item in payload["observations"]}
    assert kinds == {"context_high", "cache_low"}, payload["observations"]
    # Both context states are on screen: a measured model and an unmeasured one.
    assert any(row["context_window"] for row in payload["models"])
    assert any(row["context_window"] is None for row in payload["models"])
    assert any(row["cache_share"] is None for row in payload["by_tool"])


@pytest.mark.parametrize("include", [True, False])
@pytest.mark.parametrize("window", [("2026-09-01", "2026-09-30"), ("2026-09-07", "2026-09-07")])
def test_the_dense_fixture_counts_the_sessions_its_active_time_counts(include, window):
    """Production reads one set of sessions for both; the fixture must agree too,
    or the hero's session figure and this panel's disagree on the same screen."""
    span = resolve_period("month", *window)
    payload = dense_habits(span, include, seed=3)
    active = dense_active_time(span, include, seed=3)
    assert {row["tool"]: row["session_count"] for row in payload["by_tool"]} == {
        tool: row["session_count"] for tool, row in active["by_tool"].items()
    }
    assert payload["overall"]["session_count"] == sum(
        row["session_count"] for row in active["by_tool"].values()
    )
    assert payload["include_review_sessions"] is include


# --- Codex records its window ------------------------------------------------

CODEX_BASE = datetime(2026, 5, 19, 12, tzinfo=timezone.utc)


def _stamp(seconds):
    return (CODEX_BASE + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _row(seconds, kind, **payload):
    return {"timestamp": _stamp(seconds), "type": kind, "payload": payload}


def _count(seconds, input_tokens, cached, total, window):
    info = {
        "last_token_usage": {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "output_tokens": 20,
            "reasoning_output_tokens": 0,
        },
        "total_token_usage": {
            "input_tokens": total,
            "cached_input_tokens": 0,
            "output_tokens": 20,
            "reasoning_output_tokens": 0,
        },
    }
    if window is not ...:
        info["model_context_window"] = window
    return _row(seconds, "event_msg", type="token_count", info=info)


@pytest.fixture
def codex_home(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    rows = [
        _row(0, "session_meta", id="sess-ctx", cwd="/w", model_provider="openai"),
        _row(1, "turn_context", turn_id="turn-1", model="gpt-ctx-test"),
        _count(2, 100_000, 90_000, 100_000, 272_000),
        _count(3, 230_000, 200_000, 330_000, 272_000),
        _count(4, 5_000, 0, 335_000, "oops"),
        _count(5, 6_000, 0, 341_000, ...),
    ]
    path = tmp_path / ".codex" / "sessions" / "2026" / "05" / "19" / "rollout-ctx.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("stored", [False, True], ids=["live", "stored"])
def test_codex_turns_carry_the_window_codex_recorded(codex_home, monkeypatch, stored):
    monkeypatch.setenv("TOKDASH_USAGE_DB", "1" if stored else "0")
    _sig_cache.clear()
    turns = [turn for raw in sessions._raw_sessions_for_tool("codex").values() for turn in raw["turns"]]
    windows = sorted((turn["tokens_in"] + turn["tokens_cache"], turn.get("_context_window")) for turn in turns)
    assert windows == [(5_000, None), (6_000, None), (100_000, 272_000), (230_000, 272_000)]

    payload = compute_habits("all", include_review_sessions=True)
    row = next(item for item in payload["models"] if item["tool"] == "codex")
    assert row["context_window"] == 272_000
    assert row["measured_sessions"] == 1
    assert row["peak_share"]["max"] == pytest.approx(round(230_000 / 272_000, 4))
    assert row["sessions_over_threshold"] == 1


def test_the_recorded_window_never_reaches_the_session_detail(codex_home, monkeypatch):
    monkeypatch.setenv("TOKDASH_USAGE_DB", "0")
    _sig_cache.clear()
    detail = sessions.get_session_detail("codex", "sess-ctx")
    assert detail["turns"]
    assert all("_context_window" not in turn for turn in detail["turns"])
