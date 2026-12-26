"""Tests for the insights module and API contracts.

Covers period resolution, contribution streaks and intensity, temporal folds
(hourly, weekday, heatmap, daily), facet selection, and synthetic dev fixtures.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient

import tokdash.compute as compute
import tokdash.dev_fixtures as dev_fixtures
import tokdash.insights as insights
from tokdash import api
from tokdash.usage_store import UsageEntryStore, build_source_signature


# --------------------------------------------------------------------------
# D1 -- period resolution, aliases, and the observable `range` block
# --------------------------------------------------------------------------


def test_short_aliases_resolve_to_their_named_period():
    # "7d" is the token that shipped a century of data labelled as one week.
    assert compute.period_to_days("7d") == 7
    assert compute.period_to_days("2w") == 14
    assert compute.period_to_days("1y") == 365
    assert compute.period_to_days("3m") == 90
    # Case and surrounding whitespace are not a different period.
    assert compute.period_to_days(" 7D ") == 7


def test_unknown_period_still_widens_but_is_flagged():
    # The permissive fallback is retained deliberately: a 400 would break
    # callers that rely on it today. What changes is that it is now visible.
    assert compute.period_to_days("bogus") > 365 * 50
    assert compute.period_is_recognized("bogus") is False
    assert compute.period_is_recognized("week") is True
    assert compute.period_is_recognized("7d") is True
    assert compute.period_is_recognized("30") is True


def test_range_block_reports_resolution_not_the_caller_token():
    block = compute.resolve_period("7d")
    assert block["period_requested"] == "7d"
    assert block["period_resolved"] == "week"
    assert block["recognized"] is True
    assert block["days"] == 7

    unknown = compute.resolve_period("bogus")
    assert unknown["period_requested"] == "bogus"
    assert unknown["period_resolved"] == "all"
    assert unknown["recognized"] is False
    # The substitution is the whole point: a consumer can see it happened.
    assert unknown["days"] > 365 * 50


def test_resolved_period_is_a_value_a_caller_could_send_back():
    for period in ("today", "week", "7d", "2w", "month", "year", "all", "30"):
        resolved = compute.resolve_period(period)["period_resolved"]
        assert compute.period_to_days(resolved) == compute.period_to_days(period)


@pytest.mark.parametrize("period", ["today", "week", "7d", "month", "year", "30"])
def test_range_days_matches_the_inclusive_from_to_span(period):
    # `days` must never disagree with `from`/`to` -- a mismatch would be the
    # same quiet lie the block exists to remove. "month" is the sharp case: a
    # calendar month on the 1st spans one day, not the 30 its mapping implies.
    block = compute.resolve_period(period)
    start = date.fromisoformat(block["from"])
    end = date.fromisoformat(block["to"])
    assert block["days"] == (end - start).days + 1


def test_month_range_starts_on_the_first():
    block = compute.resolve_period("month")
    assert date.fromisoformat(block["from"]).day == 1


def test_custom_date_range_is_reported_as_custom():
    block = compute.resolve_period("today", "2026-01-01", "2026-01-31")
    assert block["period_resolved"] == "custom"
    assert block["from"] == "2026-01-01"
    assert block["to"] == "2026-01-31"
    assert block["days"] == 31


@pytest.mark.parametrize("period", ["today", "week", "all"])
def test_named_insights_include_full_final_day(monkeypatch, tmp_path, period):
    day = date(2026, 10, 31)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            local_now = cls.combine(day, time(12))
            return local_now if tz is None else local_now.astimezone(tz)

    monkeypatch.setattr(compute, "datetime", FrozenDateTime)
    store = UsageEntryStore(tmp_path / "insights.sqlite3")
    rows = [
        {
            "source": "codex",
            "model": "gpt-5.3-codex",
            "provider": "openai",
            "timestamp": int(datetime.combine(when, clock).timestamp() * 1000),
            "input": tokens,
            "output": 0,
            "cost": 0.01,
            "messageCount": 1,
        }
        for when, clock, tokens in (
            (day, time(12), 3),
            (day, time(23, 59, 59, 999000), 7),
            (day + timedelta(days=1), time(0), 100),
        )
    ]
    signature = build_source_signature(files=[["synthetic-insights", 1, 1]], parser={"version": 1})
    store.sync_source("codex", signature, lambda: rows)

    monkeypatch.setattr(insights, "persistent_usage_db_enabled", lambda: True)
    monkeypatch.setattr(insights, "CodingToolsUsageTracker", lambda: None)
    monkeypatch.setattr(insights, "_sync_usage_store", lambda tracker: (store, ["codex"]))
    monkeypatch.setattr(insights, "_live_insight_rows", lambda since, until: ([], []))

    client = TestClient(api.app)
    try:
        params = {"facets": "daily,tools,tool_days,replay", "refresh": "true"}
        named = client.get("/api/insights", params={**params, "period": period})
        window = compute.resolve_period(period)
        explicit = client.get(
            "/api/insights",
            params={**params, "date_from": window["from"], "date_to": window["to"]},
        )
    finally:
        client.close()

    assert explicit.status_code == 200, explicit.text
    assert named.status_code == 200, named.text
    expected = explicit.json()
    actual = named.json()
    assert actual["range"]["from"] == expected["range"]["from"]
    assert actual["range"]["to"] == expected["range"]["to"] == day.isoformat()
    assert expected["totals"]["tokens"] == 10
    assert expected["totals"]["entries"] == 2
    assert actual["tool_days"] == [{"date": day.isoformat(), "tokens_by_tool": {"codex": 10}}]
    assert sum(r[4] for r in actual["replay"]) == sum(r[7] for r in actual["replay"]) == 10
    assert all(r[6] == 0 and len(r) == 9 for r in actual["replay"])
    for key in ("totals", "daily", "tools", "tool_days"):
        assert actual[key] == expected[key]


# --------------------------------------------------------------------------
# D3 -- streaks
# --------------------------------------------------------------------------


def _contribs(days: list[date]) -> list[dict]:
    return [{"date": day.isoformat()} for day in days]


def test_streaks_count_consecutive_days():
    today = datetime.now().astimezone().date()
    run = [today - timedelta(days=offset) for offset in range(4, -1, -1)]
    current, longest = compute.contribution_streaks(_contribs(run))
    assert current == 5
    assert longest == 5


def test_current_streak_survives_a_day_still_in_progress():
    # A streak that ran to yesterday is still current; today may simply not
    # have started yet. Treating that as a break would report 0 every morning.
    today = datetime.now().astimezone().date()
    run = [today - timedelta(days=offset) for offset in range(3, 0, -1)]
    current, longest = compute.contribution_streaks(_contribs(run))
    assert current == 3
    assert longest == 3


def test_lapsed_streak_reports_zero_but_longest_is_kept():
    today = datetime.now().astimezone().date()
    old = [today - timedelta(days=offset) for offset in (10, 9, 8)]
    current, longest = compute.contribution_streaks(_contribs(old))
    assert current == 0
    assert longest == 3


def test_streaks_ignore_gaps_and_unparseable_dates():
    today = datetime.now().astimezone().date()
    days = _contribs([today - timedelta(days=offset) for offset in (7, 6, 5, 2, 1)])
    days.append({"date": "not-a-date"})
    current, longest = compute.contribution_streaks(days)
    assert longest == 3
    assert current == 2


def test_streaks_on_empty_input():
    assert compute.contribution_streaks([]) == (0, 0)


# --------------------------------------------------------------------------
# D5 -- intensity
# --------------------------------------------------------------------------


def test_intensity_spreads_active_days_across_four_ranks():
    days = [{"totals": {"tokens": n}} for n in range(1, 101)]
    compute.assign_contribution_intensity(days)
    ranks = {day["intensity"] for day in days}
    assert ranks == {1, 2, 3, 4}
    # Rank order has to follow volume order.
    assert days[0]["intensity"] == 1
    assert days[-1]["intensity"] == 4


def test_intensity_is_rank_based_not_threshold_based():
    # One enormous day must not flatten every ordinary day into the bottom
    # bucket, which is what an absolute scale would do.
    days = [{"totals": {"tokens": n}} for n in (1, 2, 3, 4, 10_000_000)]
    compute.assign_contribution_intensity(days)
    assert [day["intensity"] for day in days] == [1, 2, 3, 4, 4]


def test_intensity_zero_only_for_days_without_tokens():
    days = [{"totals": {"tokens": 0}}, {"totals": {"tokens": 5}}]
    compute.assign_contribution_intensity(days)
    assert days[0]["intensity"] == 0
    assert days[1]["intensity"] >= 1


def test_intensity_handles_an_all_empty_window():
    days = [{"totals": {"tokens": 0}}, {"totals": {"tokens": 0}}]
    compute.assign_contribution_intensity(days)
    assert [day["intensity"] for day in days] == [0, 0]


# --------------------------------------------------------------------------
# Facet selection
# --------------------------------------------------------------------------


def test_facets_default_to_the_single_scan_set():
    assert insights.parse_facets(None) == insights.DEFAULT_FACETS
    assert insights.parse_facets("  ") == insights.DEFAULT_FACETS
    # The two costly facets are opt-in.
    assert "projects" not in insights.DEFAULT_FACETS
    assert "daily" not in insights.DEFAULT_FACETS


def test_facets_are_parsed_deduped_and_order_preserved():
    assert insights.parse_facets("streaks,hourly,streaks") == ("streaks", "hourly")
    assert insights.parse_facets(" Hourly , HEATMAP ") == ("hourly", "heatmap")


def test_unknown_facet_is_refused_not_dropped():
    # Silently ignoring it renders a blank section labelled as data -- the same
    # failure mode as an unrecognised period.
    with pytest.raises(insights.UnknownFacetError) as excinfo:
        insights.parse_facets("hourly,bogus")
    assert "bogus" in str(excinfo.value)


# --------------------------------------------------------------------------
# Folds
# --------------------------------------------------------------------------


def _row(day: str, hour: int, tokens: int, *, source="codex", model="m") -> dict:
    return {
        "day": day,
        "hour": hour,
        "source": source,
        "model": model,
        "provider": "p",
        "tokens": tokens,
        "cost": 1.0,
        "messages": 2,
        "entries": 1,
    }


def test_hourly_fold_is_dense_and_reports_the_night_share():
    rows = [_row("2026-01-05", 23, 300), _row("2026-01-05", 11, 700)]
    folded = insights._fold_hourly(rows)
    assert len(folded["buckets"]) == 24
    assert folded["peak_hour"] == 11
    # 300 of 1000 tokens land inside 22:00-02:00.
    assert folded["night_share"] == pytest.approx(0.3)


def test_hourly_night_share_is_none_without_data():
    folded = insights._fold_hourly([])
    assert folded["night_share"] is None
    assert folded["peak_hour"] is None


def test_heatmap_is_a_dense_seven_by_twenty_four_grid():
    # 2026-01-05 is a Monday.
    folded = insights._fold_heatmap([_row("2026-01-05", 9, 500)])
    assert len(folded["cells"]) == 168
    assert folded["max_tokens"] == 500
    monday_nine = next(
        cell for cell in folded["cells"] if cell["weekday"] == 0 and cell["hour"] == 9
    )
    assert monday_nine["tokens"] == 500


def test_weekday_fold_uses_monday_as_zero():
    folded = insights._fold_weekday([_row("2026-01-05", 9, 500)])
    assert folded["peak_weekday"] == 0
    assert folded["buckets"][0]["name"] == "Monday"


def test_daily_fold_carries_intensity():
    rows = [_row("2026-01-05", 9, 100), _row("2026-01-06", 9, 900)]
    folded = insights._fold_daily(rows)
    assert [entry["date"] for entry in folded] == ["2026-01-05", "2026-01-06"]
    assert folded[0]["intensity"] < folded[1]["intensity"]


def test_local_day_hour_rejects_unusable_timestamps():
    assert insights._local_day_hour(None) is None
    assert insights._local_day_hour(0) is None
    assert insights._local_day_hour("nonsense") is None
    assert insights._local_day_hour(1767979285610) is not None


# --------------------------------------------------------------------------
# D2 -- the dense dev fixture must not drift from the facet contract
# --------------------------------------------------------------------------


FIXTURE_RANGE = {"period_resolved": "month", "period_requested": "month", "from": "2026-03-02", "to": "2026-03-31", "days": 30}
ALL_FACET_QUERY = ",".join(insights.ALL_FACETS)


@pytest.fixture(scope="module")
def fixture_payload():
    return dev_fixtures.dense_insights(
        FIXTURE_RANGE, facets=ALL_FACET_QUERY, seed=20_260_903
    )


def test_fixture_envelope_carries_every_envelope_key_production_emits():
    payload = dev_fixtures.dense_insights(FIXTURE_RANGE, facets=ALL_FACET_QUERY, seed=1)
    envelope = {
        "schema_version",
        "range",
        "facets",
        "timezone",
        "coverage",
        "totals",
        "timestamp",
    }
    assert envelope <= set(payload), envelope - set(payload)
    assert set(payload["coverage"]) == {"stored_sources", "live_sources", "group_count"}
    assert set(payload["totals"]) == {"tokens", "cost", "messages", "entries"}


def test_fixture_hourly_facet_is_dense_and_serves_the_night_window(fixture_payload):
    hourly = fixture_payload["hourly"]
    assert [bucket["hour"] for bucket in hourly["buckets"]] == list(range(24))
    # The window is served, never assumed by the consumer.
    assert hourly["night_hours"] == sorted(insights.NIGHT_HOURS)
    assert 0 <= hourly["night_share"] <= 1
    assert hourly["peak_hour"] in range(24)


def test_fixture_weekday_and_heatmap_facets_keep_their_shape(fixture_payload):
    weekday = fixture_payload["weekday"]
    assert [bucket["weekday"] for bucket in weekday["buckets"]] == list(range(7))
    assert weekday["buckets"][0]["name"] == "Monday"
    assert len(fixture_payload["heatmap"]["cells"]) == 7 * 24
    assert set(fixture_payload["heatmap"]["cells"][0]) >= {"weekday", "hour", "tokens"}


@pytest.mark.parametrize("days", [1, 2, 3])
def test_a_short_custom_window_always_finds_a_day_to_put_the_tokens_on(days: int):
    """Every fixture day has a chance of coming up dark, so a short custom range
    can draw a window whose days are all dark. The header totals are never zero,
    so the rows have to carry them somewhere: raising was a 500, and an empty row
    set would leave the facets describing nothing while Overview showed tokens.
    """
    start = date(2026, 5, 5)
    span = {
        "period_resolved": "custom",
        "period_requested": "custom",
        "from": start.isoformat(),
        "to": (start + timedelta(days=days - 1)).isoformat(),
        "days": days,
    }
    for seed in range(80):
        payload = dev_fixtures.dense_insights(span, facets=ALL_FACET_QUERY, seed=seed)
        usage = dev_fixtures.dense_usage(span, seed=seed)

        assert payload["totals"]["tokens"] == usage["total_tokens"], (days, seed)
        assert payload["totals"]["messages"] == usage["total_messages"], (days, seed)
        assert payload["daily"], f"{days}-day window at seed {seed} has no rows to show its tokens"
        assert len(payload["daily"]) <= days
        streaks = payload["streaks"]
        assert 1 <= streaks["active_days"] <= days
        assert streaks["longest_streak"] <= streaks["active_days"]


def test_tool_days_preserve_overlap_without_counting_a_tool_twice():
    assert "replay" not in insights.parse_facets(None)
    assert "tool_days" not in insights.parse_facets(None)
    rows = [
        {"day": "2026-03-02", "source": "codex", "tokens": 7},
        {"day": "2026-03-01", "source": "claude", "tokens": 6},
        {"day": "2026-03-02", "source": "claude", "tokens": 2},
        {"day": "2026-03-02", "source": "codex", "tokens": 4},
    ]
    assert insights._fold_tool_days(rows) == [
        {"date": "2026-03-01", "tokens_by_tool": {"claude": 6}},
        {"date": "2026-03-02", "tokens_by_tool": {"claude": 2, "codex": 11}},
    ]


def test_fixture_tool_days_reconcile_with_daily_and_total(fixture_payload):
    assert sum(row[4] for row in fixture_payload["replay"]) == fixture_payload["totals"]["tokens"]
    entries = fixture_payload["replay_entries"]
    assert all(len(row) == 11 and row[8] == 1 and len(row[9]) == 32 for row in entries)
    assert len({row[9] for row in entries}) == len(entries)
    assert any(row[10] > 0 for row in entries)
    assert sum(row[4] for row in entries) == fixture_payload["totals"]["tokens"]
    days = fixture_payload["tool_days"]
    assert [(d["date"], sum(d["tokens_by_tool"].values())) for d in days] == [
        (d["date"], d["tokens"]) for d in fixture_payload["daily"]
    ]
    assert sum(sum(d["tokens_by_tool"].values()) for d in days) == fixture_payload["totals"]["tokens"]


def test_replay_entries_hide_identity_and_keep_partial_mirrors_matchable(tmp_path, monkeypatch):
    store = UsageEntryStore(tmp_path / "replay.sqlite3")
    rows = [
        {
            "source": "codex",
            "model": "model",
            "provider": "provider",
            "timestamp": 1780000000000,
            "input": 10,
            "cost": 0.1,
            "file_path": "/private/chat",
            "entry_id": f"private-id-{i}",
        }
        for i in range(2)
    ]
    store.sync_files("codex", [("/private/chat", 1, 1)], parse_file_entries=lambda _: rows)
    monkeypatch.setattr(store, "session_project_map", lambda: {"/private/chat": "private-project"})
    stored = store.replay_rows(since=None, until=None, projects=True)
    records = insights._fold_replay(stored, per_entry=True)
    assert len(records) == 2
    assert all(len(r) == 11 and len(r[9]) == 32 and r[10] == 1 for r in records)
    assert records[0][9] != records[1][9]
    assert "private" not in str(records)
    assert insights._fold_replay_projects(stored) == {"1": "private-project"}
    assert insights._replay_identity({**stored[0], "cost": 42}) == records[0][9]
    assert "replay_entries" not in insights.DEFAULT_FACETS


def test_replay_groups_sum_entries_and_match_across_machines(fixture_payload):
    row = {
        "day": "2026-03-01", "hour": 9, "source": "codex", "model": "m", "tokens": 10, "cost": 0.5,
        "cached": 2, "prompt": 5, "entries": 1, "project_ref": 1,
    }
    rows = [dict(row, entry_key=str(i)) for i in range(3)] + [dict(row, entry_key="x", project_ref=2)]
    groups = insights._fold_replay_groups(rows)
    assert [g[4:9] + g[10:] for g in groups] == [[30, 1.5, 6, 15, 3, 1], [10, 0.5, 2, 5, 1, 2]]
    assert all(len(g) == 11 and len(g[9]) == 32 for g in groups)
    # Scan order, prices and local project numbers do not change the identity.
    mirror = [dict(r, cost=9, project_ref=7) for r in reversed(rows[:3])]
    assert insights._fold_replay_groups(mirror)[0][9] == groups[0][9]
    assert insights._fold_replay_groups(rows[:2])[0][9] != groups[0][9]
    assert insights._fold_replay_groups([dict(row, tokens=0)]) == []
    assert "replay_groups" not in insights.DEFAULT_FACETS
    assert sum(g[4] for g in fixture_payload["replay_groups"]) == fixture_payload["totals"]["tokens"]


def test_replay_names_projects_unless_anonymised():
    def replay(**options):
        return dev_fixtures.dense_insights(FIXTURE_RANGE, facets="replay_groups,projects", seed=1, **options)

    named = replay()
    refs = {str(row[10]) for row in named["replay_groups"] if row[10]}
    assert set(named["replay_projects"]) == refs
    assert set(named["replay_projects"].values()) <= {name for name, _ in dev_fixtures.FIXTURE_PROJECTS}
    anonymous = replay(include_project_names=False)
    assert "replay_projects" not in anonymous
    assert anonymous["replay_groups"] == named["replay_groups"]
    assert "replay_projects" not in dev_fixtures.dense_insights(FIXTURE_RANGE, facets="replay_groups", seed=1)


def test_live_replay_names_projects_unless_anonymised(monkeypatch):
    row = {
        "day": "2026-03-01", "hour": 9, "source": "codex", "model": "m", "provider": "", "tokens": 10,
        "cost": 0.5, "cached": 2, "prompt": 5, "messages": 1, "entries": 1,
    }

    class Store:
        def replay_rows(self, *, since, until, projects):
            return [
                dict(row, entry_key="a", project_ref=1, project="tokdash"),
                dict(row, entry_key="b", project_ref=2, project="unused", tokens=0),
                dict(row, entry_key="c", project_ref=0, project=None),
            ]

        def session_project_map(self):
            return {}

        def project_usage_rows(self, **_options):
            return []

    monkeypatch.setattr(insights, "persistent_usage_db_enabled", lambda: True)
    monkeypatch.setattr(insights, "CodingToolsUsageTracker", lambda: None)
    monkeypatch.setattr(insights, "_sync_usage_store", lambda _tracker: (Store(), ["codex"]))
    monkeypatch.setattr(insights, "_live_insight_rows", lambda *_args, **_options: ([], []))
    facets = "replay_groups,projects"
    assert insights.compute_insights(facets=facets)["replay_projects"] == {"1": "tokdash"}
    assert "tokdash" not in str(insights.compute_insights(facets=facets, include_project_names=False))
    assert "replay_projects" not in insights.compute_insights(facets="replay_groups")


def test_replay_counts_each_project_date_once_and_hides_names():
    class Store:
        def session_project_map(self):
            return {"a": "private", "b": "private"}

        def project_usage_rows(self, *, since, until, by_day):
            assert by_day
            return [
                {"file_path": "a", "tokens": 1, "day": "2026-12-01"},
                {"file_path": "b", "tokens": 2, "day": "2026-12-01"},
                {"file_path": "a", "tokens": 3, "day": "2026-12-03"},
            ]

    p = insights._fold_projects(Store(), since=None, until=None, include_names=False, by_day=True)
    assert p["projects"][0]["active_days"] == 2
    assert p["projects"][0]["tokens"] == 6
    assert "private" not in str(p)


def test_fixture_daily_facet_is_ordered_and_intensity_ranked(fixture_payload):
    daily = fixture_payload["daily"]
    assert daily, "a 30-day window must not come back empty"
    assert [row["date"] for row in daily] == sorted(row["date"] for row in daily)
    assert all(0 <= row["intensity"] <= 4 for row in daily)
    assert all(row["intensity"] == 0 for row in daily if not row["tokens"])
    assert any(row["intensity"] > 0 for row in daily)


def test_fixture_rankings_are_token_descending_and_add_up(fixture_payload):
    tools = fixture_payload["tools"]["ranked"]
    assert [row["tokens"] for row in tools] == sorted((row["tokens"] for row in tools), reverse=True)
    assert sum(row["tokens"] for row in tools) == fixture_payload["totals"]["tokens"]

    models = fixture_payload["models"]
    assert models["most_used"] == models["ranked"][0]["model"]
    assert models["highest_cost"] == max(models["ranked"], key=lambda row: row["cost"])["model"]


def test_fixture_streaks_and_firsts_agree_with_the_daily_rows(fixture_payload):
    days = sorted(row["date"] for row in fixture_payload["daily"] if row["tokens"])
    streaks = fixture_payload["streaks"]
    firsts = fixture_payload["firsts"]
    assert streaks["active_days"] == len(days)
    assert streaks["longest_streak"] >= streaks["current_streak"] >= 0
    assert firsts["first_active_day"] == days[0]
    assert firsts["last_active_day"] == days[-1]
    busiest = max(fixture_payload["daily"], key=lambda row: row["tokens"])
    assert firsts["busiest_day"] == busiest["date"]
    assert firsts["busiest_day_tokens"] == busiest["tokens"]


def test_fixture_projects_leave_the_reconciliation_gap_the_report_prints(fixture_payload):
    projects = fixture_payload["projects"]
    total = fixture_payload["totals"]["tokens"]
    attributed = sum(row["tokens"] for row in projects["projects"])
    unattributed = projects["unattributed"]["tokens"]
    gap = (total - attributed - unattributed) / total
    # Reporting a facet that covers 100% of the total would demo a rule that
    # never fires. Production never produces that number either.
    assert 0.05 < gap < 0.4
    assert 0 < unattributed < attributed


def test_fixture_projects_follow_the_anonymisation_switch():
    anonymous = dev_fixtures.dense_insights(
        FIXTURE_RANGE, facets="projects", include_project_names=False, seed=1
    )
    names = [row["project"] for row in anonymous["projects"]["projects"]]
    assert names and all(name.startswith("project-") for name in names)
    assert anonymous["projects"]["names_included"] is False


def test_fixture_totals_match_the_usage_payload_they_are_drawn_from():
    """Facets and header totals must describe one window, not two draws."""
    usage = dev_fixtures.dense_usage(FIXTURE_RANGE, seed=5)
    payload = dev_fixtures.dense_insights(FIXTURE_RANGE, facets=ALL_FACET_QUERY, seed=5)
    assert payload["totals"]["tokens"] == usage["total_tokens"]
    assert payload["totals"]["messages"] == usage["total_messages"]
    # Cost is the one figure allowed a rounding drift: each day jitters a
    # model's share of that day, and models have different rates per token, so
    # the folded cost lands near the header cost rather than on it.
    assert payload["totals"]["cost"] == pytest.approx(usage["total_cost"], rel=1e-3)


def test_fixture_is_stable_for_one_seed_and_window():
    first = dev_fixtures.dense_insights(FIXTURE_RANGE, facets="daily,streaks", seed=11)
    second = dev_fixtures.dense_insights(FIXTURE_RANGE, facets="daily,streaks", seed=11)
    assert first["daily"] == second["daily"]
    assert first["streaks"] == second["streaks"]


def test_fixture_window_past_today_invents_nothing():
    future = dict(FIXTURE_RANGE, **{"from": None, "to": None, "days": None})
    today = datetime.now().astimezone().date()
    future["from"] = (today - timedelta(days=3)).isoformat()
    future["to"] = (today + timedelta(days=9)).isoformat()
    future["days"] = 13
    payload = dev_fixtures.dense_insights(future, facets="daily", seed=3)
    assert payload["daily"], "the elapsed part of the window still has rows"
    assert all(row["date"] <= today.isoformat() for row in payload["daily"])
