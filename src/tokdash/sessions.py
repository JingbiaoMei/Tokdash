from __future__ import annotations

import glob
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, Callable, Collection, Dict, Iterable, Optional
from urllib.parse import unquote

from . import clientpaths
from .activity_insights import (
    ACTIVITY_SCHEMA_VERSION,
    build_activity_insights,
    canonical_mcp_tool_name,
    new_activity_record,
    record_reasoning_turn,
    record_structured_tool_call,
)
from .compute import cache_hit_rate, pct_change, period_to_days, previous_period_range
from .output_speed import (
    STATUS_INCOMPLETE,
    KimiStepAssociation,
    kimi_usage_record_key,
    omp_message_timing,
    public_turn_speed,
    turn_measurement_summary,
    unmeasured,
)
from .output_speed_readers import CodexResponseAssociation, request_window_timing, native_message_timing
from .speed_mode import timing_enabled, collect_timings
from .dateutil import local_midnight, parse_date_range
from .usage_buckets import bucket_granularity, merged_interval_buckets, local_hour_keys
from .pricing import PricingDatabase
from .sources.coding_tools import (
    CODEX_DEFAULT_MODEL,
    AntigravityCLIParser,
    CodexCompactionTracker,
    HermesParser,
    KimiParser,
    MiniMaxCodeParser,
    QoderIdeParser,
    WorkBuddyParser,
    ZCodeSnapshotError,
    _opencode_message_table,
    _opencode_model_identity,
    antigravity_db_signatures,
    claude_usage_supersedes,
    cline_message_file_signatures,
    codex_compaction_event_key,
    codex_fork_ancestry,
    codex_replay_key_session_id,
    codex_token_event_key,
    connect_sqlite_readonly,
    codex_rollout_lines,
    open_codex_rollout,
    hermes_group_id,
    hermes_group_timestamp_ms,
    hermes_model_usage_groups,
    hermes_timestamp_ms,
    hermes_price_candidates,
    hermes_sorted_usage_groups,
    hermes_usage_parts,
    HERMES_PART_RECORDED,
    iter_grok_usage_rows,
    parse_cline_message_file,
    qoder_cli_effective_rate,
    qoder_cli_file_candidates,
    qoder_cli_file_signatures,
    qoder_cli_merged_entry,
    qoder_cli_runtime_signature,
    qwen_file_signatures,
    qwen_session_file,
    search_dir_claim_key,
    workbuddy_file_signatures,
    zcode_snapshot,
    zcode_snapshot_signatures,
)
from .sources import dsh_log
from .sources import pi_forks
from .sources import openclaw as openclaw_source
from .sources.dsh_log import (
    decode_dsh_session_file,
    dsh_file_signatures,
    dsh_sample_entry_id,
    fold_dsh_usage_samples,
)
from .store_logging import log_store_failure
from .usage_store import (
    UsageDatabaseSchemaTooNewError,
    UsageEntryStore,
    _entry_key,
    parser_code_signature,
    persistent_usage_db_enabled,
    raise_if_usage_db_incompatible,
    usage_billing_pricing,
)


SESSION_TOOLS = ("codex", "claude", "opencode", "pi_agent", "omp", "mimo", "kimi", "dsh", "reasonix", "zcode", "kilocode", "grok", "hermes", "antigravity_cli", "cline", "workbuddy", "qoder", "qwen_code", "openclaw", "qoder_cli", "minimax")
logger = logging.getLogger(__name__)
TOOL_LABELS = {
    "codex": "Codex",
    "claude": "Claude Code",
    "opencode": "OpenCode",
    "pi_agent": "Pi",
    "mimo": "Mimo",
    "kimi": "Kimi",
    "dsh": "DeepSeek Harness",
    "reasonix": "Reasonix",
    "zcode": "ZCode",
    "kilocode": "Kilo Code",
    "omp": "omp",
    "grok": "Grok Build",
    "hermes": "Hermes",
    "antigravity_cli": "Antigravity CLI",
    "cline": "Cline",
    "workbuddy": "WorkBuddy",
    "qoder": "Qoder IDE",
    "qwen_code": "Qwen Code",
    "openclaw": "OpenClaw",
    "qoder_cli": "Qoder CLI",
    "minimax": "MiniMax Code",
}

_PRICING_DB = PricingDatabase()
DISPLAY_NAME_MAX_CHARS = 96

# Explicit versions for the persistent session-file parsers. Unlike
# parser_code_signature, these tokens do not change when unrelated helpers in
# sessions.py are edited. Bump only the affected version when that parser's
# stored output changes.
_SESSION_FILE_PARSER_VERSIONS = {
    # 2: thread_spawn replay turns are keyed to the parent session (incl. the 0.146+
    #    single-meta fork shape) and raws carry _subagent_parent_id for cross-session
    #    replay dedup; stored v1 keys/rows predate both.
    # 3: response-owned speed measurements from the shared usage reader.
    # 4: a compaction request no token_count carries is its own turn (issue #222).
    # 5: stream compressed archives with the same fallback session identity.
    # 6: turns carry _prompt_ms, so a session's first turn is timed from its prompt.
    #    Turns may also carry _context_window (the request's recorded
    #    model_context_window). That field is additive and optional -- a row
    #    without it reads as "no recorded window" -- so it rides on version 6
    #    rather than forcing every stored Codex session to be reparsed: rows
    #    gain it as their files are next parsed.
    "_parse_codex_session_file": 6,
    # 2: turns carry _stream_id so subagents are timed separately from the main agent.
    # 3: streaming snapshots collapse per claude_usage_supersedes rather than
    #    keeping the first write, for role-bearing rows too; stored v2 turns
    #    kept the partial, and its cache split.
    # 4: turns carry _prompt_ms, so each stream's first turn is timed from its prompt.
    # 5: a cwd under <repo>/.claude/worktrees/<name> (worktree-isolated subagents,
    #    claude --worktree) is attributed to <repo>, not to the worktree's name.
    "_parse_claude_session_file": 5,
    # 2: turns carry _stream_id so concurrent agents are timed separately.
    # 3: usage.record turns carry _speed, the paired step.end decode window, so
    #    stored turns can answer Output tok/s without re-reading the log.
    # 4: turns carry _prompt_ms, so each agent's first turn is timed from its prompt.
    "_parse_kimi_session_file": 4,
    # 2: clean-stream speed measurements from the shared usage fold.
    # 3: turns carry _prompt_ms, so a session's first turn is timed from its prompt.
    "_parse_dsh_session_file": 3,
    # 4: turns carry _work_ms, so active time is the measured step duration
    #    rather than the capped gap to the next turn. 3 moved the timestamp to
    #    the end of that work; 2 stamped its start. None shipped; rows rebuild.
    "_parse_reasonix_session_file": 4,
}
# Version 1 of the two original parsers is serialized as the exact parser token
# v1.5.9 produced, so upgrading reuses those valid rows without a full-corpus
# reparse. Parsers added later have no such history and use the plain shape.
_V159_COMPAT_PARSERS = frozenset({"_parse_codex_session_file", "_parse_claude_session_file"})
_SESSION_FILE_PARSER_V1_COMPAT_TOKEN = "422eaad7926b4c5362a3c6d7cbcad86dc8244cb8"


class _SessionFileUnavailable(Exception):
    """A session file could not be opened on this attempt (lock / AV / indexer).

    Raised rather than returning None so the parser's cache never memoizes a
    transient failure. ``lru_cache`` stores return values, not exceptions, and
    the parser key is (path, mtime_ns, size) — which for a finished session file
    never changes again. A cached None would therefore hide that session for the
    life of the process, turning a one-request file lock into a permanent gap.
    """


def _cached_session_parser(maxsize: int = 512):
    """``lru_cache`` for a session-file parser, minus transient-failure caching.

    Identical to ``lru_cache(maxsize)`` except that a :class:`_SessionFileUnavailable`
    raised by the parser becomes None for the caller *without* being stored, so the
    next request retries the file. A genuine parse result — including a None for a
    file that is readable but unusable — caches as before.
    """

    def decorate(func):
        @lru_cache(maxsize=maxsize)
        def cached(enabled, *args, **kwargs):
            with collect_timings(enabled):
                return func(*args, **kwargs)

        @wraps(func)
        def raising(*args, **kwargs):
            return cached(timing_enabled(), *args, **kwargs)

        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return raising(*args, **kwargs)
            except _SessionFileUnavailable:
                return None

        wrapper.cache_clear = cached.cache_clear
        wrapper.cache_info = cached.cache_info
        # The same cached parser, still raising _SessionFileUnavailable instead of
        # flattening it to None. Aggregate loaders call this so they can tell a
        # transient miss apart from a file that genuinely parsed to nothing; every
        # other caller wants the plain None.
        wrapper.raising = raising
        return wrapper

    return decorate


class _PartialSessionView(Exception):
    """An aggregate built while at least one file was transiently unreadable.

    Carries the partial result in ``value``: the caller still gets every session
    that *could* be read, but the aggregate is not memoized against a signature
    that will not change again.
    """

    def __init__(self, value):
        super().__init__("partial session view")
        self.value = value


def _parse_session_file(parser, path_str: str, mtime_ns: int, size: int, pricing_sig: tuple, *extra):
    """Call a session-file parser, preferring the variant that reports a transient miss.

    ``_cached_session_parser`` hangs the raising variant off the wrapper it returns,
    but the module attribute a loader reaches it through can be replaced: test
    instrumentation and any other decorator may substitute a plain compatible
    callable. Requiring ``.raising`` would turn that into an AttributeError and crash
    the whole view, so a parser without it falls back to the ordinary call — a
    transient miss then reads as an empty parse, exactly as it did before the retry
    existed. Degraded, not broken.

    ``*extra`` carries parser-specific key material past the shared four-argument
    contract (qoder_cli forwards its context window and its window table); it
    must be in BOTH call branches or a patched plain callable loses it.
    """
    raising = getattr(parser, "raising", None)
    if raising is None:
        return parser(path_str, mtime_ns, size, pricing_sig, *extra)
    return raising(path_str, mtime_ns, size, pricing_sig, *extra)


def _cached_session_aggregate(maxsize: int = 8):
    """``lru_cache`` for a per-tool loader, minus transient-failure caching.

    Fixing only the file parser is not enough: these loaders are themselves keyed
    on the file signature, so a result assembled while one file was locked would
    be memoized with that session missing, and the retry inside the parser would
    never be reached. A loader signals that case by raising
    :class:`_PartialSessionView`; ``lru_cache`` does not store exceptions, so the
    partial view reaches the caller and the next request rebuilds it.

    The cache is kept rather than dropped because these loaders do the expensive
    per-request work (the session merge fold, the codex subagent replay pass);
    only a genuinely partial result skips it.
    """

    def decorate(func):
        @lru_cache(maxsize=maxsize)
        def cached(enabled, *args, **kwargs):
            with collect_timings(enabled):
                return func(*args, **kwargs)

        @wraps(func)
        def raising(*args, **kwargs):
            return cached(timing_enabled(), *args, **kwargs)

        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return raising(*args, **kwargs)
            except _PartialSessionView as partial:
                return partial.value

        wrapper.cache_clear = cached.cache_clear
        wrapper.cache_info = cached.cache_info
        return wrapper

    return decorate
# Stored session rows hold each turn's billing inputs and are priced by whoever
# reads them, so pricing is not part of their source signature. Editing a rate no
# longer marks unchanged logs as changed, and two servers running different
# pricing files can share one database instead of rewriting each other's rows.
# Bump this only if what a row must carry to be priceable changes; that is a
# storage-format change and rows written under the old value are reparsed.
_SESSION_COST_BASIS = "priced-on-read-v1"


def _codex_cost_basis() -> str:
    """Codex rows must also carry the provider-qualified model they billed under.

    Its bill names openai/gpt-5.5 while the row stores the bare gpt-5.5, so a row
    holding only totals cannot say which pricing entry applies (see
    _codex_session_signature_compatible). Rows written before the billing inputs
    existed — including any already resigned onto the plain basis without them —
    fail this comparison and are rebuilt once.
    """
    return f"{_SESSION_COST_BASIS}+qualified-model"


_V159_BASELINE_PRICING_CONTENT_SIGNATURE = (
    "pricing-content-v1",
    "baseline",
    63321,
    "be7be7ec40f29e7e264f3ab572f24446",
)
_V159_BASELINE_PRICING_RAW_SIZE = 84983


def _session_file_parser_signature(name: str) -> dict[str, Any]:
    version = _SESSION_FILE_PARSER_VERSIONS[name]
    if version == 1 and name in _V159_COMPAT_PARSERS:
        # Compatibility shape: parser_code_signature() in v1.5.9 produced this
        # object from the then-current sessions.py module. Freezing it makes it
        # an explicit version token while retaining existing row signatures.
        return {
            "object": f"{__name__}.{name}",
            "content_sha1": _SESSION_FILE_PARSER_V1_COMPAT_TOKEN,
        }
    return {"object": f"{__name__}.{name}", "version": version}


def _legacy_pricing_signature_matches_content(legacy: Any, content: Any) -> bool:
    """Accept only v1.5.9 pricing stats proven equivalent to new content IDs."""
    if not isinstance(legacy, list) or len(legacy) != 2:
        return False
    if not isinstance(content, list) or len(content) != 4:
        return False
    baseline, override = legacy
    if not isinstance(baseline, list) or len(baseline) != 3:
        return False
    if not isinstance(override, list) or len(override) != 3:
        return False

    try:
        if content == list(_V159_BASELINE_PRICING_CONTENT_SIGNATURE):
            return (
                Path(str(baseline[0])).name == "pricing_db.json"
                and int(baseline[2] or 0) == _V159_BASELINE_PRICING_RAW_SIZE
                and int(override[1] or 0) == 0
                and str(override[2] or "") == ""
            )

        if content[:2] == ["pricing-content-v1", "override"]:
            return (
                int(override[1] or 0) == int(content[2] or 0)
                and str(override[2] or "") == str(content[3] or "")
            )
    except (TypeError, ValueError):
        return False
    return False


def _session_signature_compatible(
    old_signature: str,
    new_signature: str,
    *,
    allow_legacy_migration: bool = True,
) -> bool:
    """Whether a stored row can be resigned instead of reparsed.

    Two shapes qualify. A row written when pricing was part of the signature can
    move to the price-neutral shape: its cost is recomputed on read from the
    billing inputs it carries (or, for rows predating those, reconstructed from
    its stored totals — see _legacy_bill), so whichever rates it was written
    under no longer matter. And a v1.5.9 stat-shaped pricing signature can move
    to the content-shaped one when the two are proven to describe the same
    pricing bytes. Everything else — a different parser, file or extraction — is
    a real change and reparses.

    allow_legacy_migration=False withholds only the first of those, for a source
    whose stored totals cannot reconstruct what it was billed as. Such rows are
    reparsed once and carry their billing inputs from then on.
    """
    try:
        old = json.loads(old_signature)
        new = json.loads(new_signature)
    except (TypeError, ValueError):
        return False
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    if {key: value for key, value in old.items() if key != "parser"} != {
        key: value for key, value in new.items() if key != "parser"
    }:
        return False
    old_parser = old.get("parser")
    new_parser = new.get("parser")
    if not isinstance(old_parser, dict) or not isinstance(new_parser, dict):
        return False
    ignored = {"pricing", "cost_basis"}
    if {key: value for key, value in old_parser.items() if key not in ignored} != {
        key: value for key, value in new_parser.items() if key not in ignored
    }:
        return False

    old_basis = old_parser.get("cost_basis")
    new_basis = new_parser.get("cost_basis")
    if new_basis is not None:
        if old_basis == new_basis:
            # Same storage format.
            return True
        # The one-way move onto it from a priced row.
        return allow_legacy_migration and old_basis is None and "pricing" in old_parser
    if old_basis is not None:
        # Downgrade to a build that prices at parse time: those rows must be
        # rebuilt, since this one's costs came from another process's rates.
        return False
    return _legacy_pricing_signature_matches_content(
        old_parser.get("pricing"), new_parser.get("pricing")
    )


def _codex_session_signature_compatible(old_signature: str, new_signature: str) -> bool:
    """Codex rows do not get the free migration onto priced-on-read.

    Every other cached source bills a turn under the model name it stores, so a
    row predating _bill reprices to the same number from its totals. Codex bills
    under provider/model ("openai/gpt-5.5") and stores the bare name, and the
    pricing file keys 16 aliases by provider — so a legacy row cannot prove which
    entry priced it, and a later provider-specific rate would silently reprice it
    at the bare one. Those rows are reparsed once instead, after which they carry
    the qualified model themselves. A durable row whose log is gone cannot be, and
    keeps the bare-name limitation (see docs/reference/API.md).
    """
    return _session_signature_compatible(
        old_signature, new_signature, allow_legacy_migration=False
    )

# Signature of the pricing files the singleton was last loaded from. Sessions cost is computed
# via the long-lived _PRICING_DB singleton, whose in-memory rates are refreshed only by
# reload_pricing_db() (the dashboard PUT). If the data-dir override changes by ANY other path
# (a manual edit while serving, or a sibling/--workers process that handled the PUT), the
# read path must reload the singleton so costs match the cache key — _pricing_signature() does
# that when this drifts. Initialized to the signature loaded at import.
try:
    _pricing_last_loaded_sig: tuple = _PRICING_DB.signature()
except (OSError, AttributeError):
    _pricing_last_loaded_sig = ()


def reload_pricing_db() -> None:
    """Reload session pricing and clear parsed session caches."""
    global _pricing_last_loaded_sig
    _PRICING_DB.load()
    try:
        _pricing_last_loaded_sig = _PRICING_DB.signature()
    except (OSError, AttributeError):
        _pricing_last_loaded_sig = ()
    _parse_codex_session_file.cache_clear()
    _load_codex_sessions.cache_clear()
    _load_codex_activity_records.cache_clear()
    _load_codex_title_map.cache_clear()
    _parse_claude_session_file.cache_clear()
    _load_claude_sessions.cache_clear()
    _load_opencode_sessions.cache_clear()
    _parse_pi_session_file.cache_clear()
    _load_pi_sessions.cache_clear()
    _parse_omp_session_file.cache_clear()
    _load_omp_sessions.cache_clear()
    _parse_kimi_session_file.cache_clear()
    _load_kimi_sessions.cache_clear()
    _parse_dsh_session_file.cache_clear()
    _load_dsh_sessions.cache_clear()
    _parse_reasonix_session_file.cache_clear()
    _load_reasonix_sessions.cache_clear()
    _load_mimo_sessions.cache_clear()
    _load_kilocode_sessions.cache_clear()
    _load_grok_sessions.cache_clear()
    _load_hermes_sessions.cache_clear()
    _load_antigravity_sessions.cache_clear()
    _load_antigravity_summaries.cache_clear()
    _parse_cline_message_file.cache_clear()
    _load_cline_sessions.cache_clear()
    _parse_workbuddy_session_file.cache_clear()
    _load_workbuddy_sessions.cache_clear()
    # pricing_sig is already in both qwen keys and _pricing_signature() moves
    # with the pricing file, so an edit misses on its own and no stale cost is
    # ever served. The clear frees the memory the discarded pricing
    # generation was holding and keeps this harness on the list every other
    # harness is on.
    _parse_qwen_code_session_file.cache_clear()
    _load_qwen_code_sessions.cache_clear()
    # Same rationale as qwen above: pricing_sig is already in this key and
    # _pricing_signature() moves with the pricing file, so an edit misses on
    # its own — the clear is memory, not staleness, and it matters here more
    # than anywhere: this aggregate holds the 62 MB of billed turn dicts, and
    # two LRU slots are exactly what would otherwise pin the previous
    # pricing generation. NOT openclaw._ENTRY_CACHE: its rows carry raw
    # buckets and no cost (pricing happens afterwards, in _normalized_entry
    # and in the turn), so clearing it would throw away a 6.3 s parse on
    # every pricing edit for nothing.
    _load_openclaw_sessions.cache_clear()
    # Same rationale as qwen above: pricing_sig is already in this key and
    # _pricing_signature() moves with the pricing file, so an edit misses on
    # its own and a stale cost is never served — the clear buys memory (the
    # discarded pricing generation's parsed candidates) and consistency with
    # the list every other harness is on. _parse_qoder_cli_session_file is
    # the pricing-independent one (candidate buckets, no cost — pricing
    # happens at merge time through qoder_cli_merged_entry in the aggregate);
    # it is on the list for the second reason only.
    _parse_qoder_cli_session_file.cache_clear()
    _qoder_cli_prompt_times.cache_clear()
    _load_qoder_cli_sessions.cache_clear()
    _parse_minimax_session_file.cache_clear()
    _load_minimax_sessions.cache_clear()
    _minimax_session_meta.cache_clear()
    # New rates change every token in the assembly token, so the entries were
    # already unreachable; dropping them frees the budget they were holding.
    _SESSION_ASSEMBLY.clear()


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _short_session_id(session_id: Any) -> str:
    raw = str(session_id or "").strip()
    return raw[:8] if raw else "unknown"


def _clean_display_name(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ("text", "content", "value", "name", "title"):
            cleaned = _clean_display_name(value.get(key))
            if cleaned:
                return cleaned
        return ""
    if isinstance(value, list):
        parts = [_clean_display_name(item) for item in value]
        text = " ".join(part for part in parts if part)
    else:
        text = str(value)
    text = " ".join(text.split())
    if not text:
        return ""
    return text[: DISPLAY_NAME_MAX_CHARS - 1].rstrip() + "…" if len(text) > DISPLAY_NAME_MAX_CHARS else text


def _fallback_display_name(session_id: Any, project: Any = "") -> str:
    project_name = _clean_display_name(project)
    if project_name and project_name != "unknown":
        return project_name
    return _short_session_id(session_id)


def _is_codex_guardian_session(meta_payload: Dict[str, Any]) -> bool:
    source = meta_payload.get("source")
    if not isinstance(source, dict):
        return False
    subagent = source.get("subagent")
    return isinstance(subagent, dict) and subagent.get("other") == "guardian"


# A recorded context window outside this range is a corrupt value, not a model.
_MAX_RECORDED_CONTEXT_WINDOW = 10_000_000


def recorded_context_window(value: Any) -> Optional[int]:
    """A harness-recorded context window as a positive int, or None.

    Only a window the harness wrote next to the usage counts (Codex's
    ``model_context_window``); nothing here looks a model up. Bools, strings,
    zero, negatives, fractions and implausibly large values are refused, so a
    malformed line reads as "no recorded window" rather than a denominator.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if value != value or not value.is_integer():  # NaN or fractional
            return None
        value = int(value)
    if not 0 < value <= _MAX_RECORDED_CONTEXT_WINDOW:
        return None
    return int(value)


def _include_codex_review_sessions(include_review_sessions: Optional[bool]) -> bool:
    if include_review_sessions is not None:
        return bool(include_review_sessions)
    return _truthy_env("TOKDASH_INCLUDE_CODEX_GUARDIAN")


def _message_text_preview(message: Dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return _clean_display_name(content)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in {"text", "input_text"}:
                text = _clean_display_name(item.get("text") or item.get("content"))
                if text:
                    parts.append(text)
            else:
                text = _clean_display_name(item)
                if text:
                    parts.append(text)
        return _clean_display_name(parts)
    return _clean_display_name(content)


def _period_to_days(period: str) -> int:
    """Delegate to the canonical mapping in ``compute`` so that ``/api/sessions``
    and ``/api/usage`` agree on what named periods mean. Previously this had its
    own copy that mapped ``year``/``all``/unknown to 1 (today), so e.g.
    ``/api/sessions?period=all`` silently behaved like today while
    ``/api/usage?period=all`` spanned all-time."""
    return period_to_days(period)


def _period_range(period: str) -> tuple[int, int]:
    """Return [since_ms, until_ms) in local time.

    Both ends are built from their date and resolved once, so each boundary
    carries the offset that *that* date has. Anchoring them to today's offset
    (now_local.replace(...)) or adding a day after converting to UTC both made
    this tab's window differ from Overview's, and the first hour of a month was
    counted on one tab and not the other (#145).
    """
    now_local = datetime.now().astimezone()
    today = now_local.date()

    if period == "month":
        start_date = today.replace(day=1)
    else:
        days = _period_to_days(period)
        start_date = today - timedelta(days=days - 1)
    end_date = today + timedelta(days=1)

    since = local_midnight(datetime.combine(start_date, datetime.min.time()))
    until = local_midnight(datetime.combine(end_date, datetime.min.time()))
    return _dt_to_ms(since.astimezone(timezone.utc)), _dt_to_ms(until.astimezone(timezone.utc))


def _dt_to_ms(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def _parse_iso_to_ms(value: Any) -> Optional[int]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
    return _dt_to_ms(dt.astimezone(timezone.utc))


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except Exception:
        return 0


def _project_from_repo_or_path(repo_url: Optional[str], path: Optional[str]) -> str:
    if repo_url:
        name = repo_url.rstrip("/").split("/")[-1]
        if name.endswith(".git"):
            name = name[:-4]
        if name:
            return name
    if path:
        # A Windows cwd read through WSL/drvfs still carries backslashes,
        # which a POSIX Path would treat as one giant name.
        name = Path(str(path).replace("\\", "/")).name
        if name:
            return name
    return "unknown"


def _claude_worktree_repo_path(path: str) -> str:
    """The repo a Claude Code worktree checkout belongs to, else ``path`` itself.

    Claude Code checks worktrees out at ``<repo>/.claude/worktrees/<name>``: for
    ``claude --worktree``, for EnterWorktree, and for every subagent spawned with
    ``isolation: "worktree"``. Named by their own folder, each such session became
    a project of its own (``agent-a02d9e84596d52d4f``) rather than part of the repo.
    """
    parts = str(path).replace("\\", "/").split("/")
    # The last match wins: a repo that itself lives under a .claude/worktrees
    # folder still names the innermost checkout's repo.
    for index in range(len(parts) - 3, 0, -1):
        if parts[index] == ".claude" and parts[index + 1] == "worktrees" and parts[index + 2]:
            repo = "/".join(parts[:index])
            if Path(repo).name:
                return repo
            break
    return path


# Active time is the wall-clock span minus idle. On every supported tool a token
# event is emitted per assistant request, so events during real work land seconds
# apart (p50 7-15s, p90 21-107s across codex/claude/opencode/pi/mimo) while breaks
# jump to tens of minutes (p99 16-60min). A gap longer than the cap therefore
# contributes only the cap and the remainder is treated as idle.
ACTIVE_GAP_CAP_MS_DEFAULT = 5 * 60 * 1000
_ACTIVE_GAP_CAP_MS_MIN = 1_000
_ACTIVE_GAP_CAP_MS_MAX = 6 * 60 * 60 * 1000


def active_gap_cap_ms() -> int:
    """Idle threshold in ms; override with ``TOKDASH_ACTIVE_GAP_CAP_SECONDS``."""
    raw = os.environ.get("TOKDASH_ACTIVE_GAP_CAP_SECONDS", "").strip()
    if not raw:
        return ACTIVE_GAP_CAP_MS_DEFAULT
    try:
        seconds = float(raw)
    except ValueError:
        return ACTIVE_GAP_CAP_MS_DEFAULT
    # nan/inf parse as floats but blow up on int(); nan also defeats the <= 0 test.
    if not math.isfinite(seconds) or seconds <= 0:
        return ACTIVE_GAP_CAP_MS_DEFAULT
    return max(_ACTIVE_GAP_CAP_MS_MIN, min(_ACTIVE_GAP_CAP_MS_MAX, int(seconds * 1000)))


def _active_intervals(timestamps_ms: Iterable[int], cap_ms: int) -> list[tuple[int, int]]:
    """Working interval ending at each event: the capped gap since the previous one.

    An event's own generation time is part of the gap that ends at it, so the only
    unmeasurable slice is a session's first event — nothing precedes it. Sessions
    with a single event therefore have no measurable active time.
    """
    ordered = sorted(int(value or 0) for value in timestamps_ms)
    intervals: list[tuple[int, int]] = []
    for previous, current in zip(ordered, ordered[1:]):
        gap = current - previous
        if gap <= 0:
            continue
        intervals.append((current - min(gap, cap_ms), current))
    return intervals


def _measured_intervals(
    events: Iterable[tuple[int, Optional[int]]],
    cap_ms: int,
) -> list[tuple[int, int]]:
    """Working intervals for events that may carry their own measured duration.

    The capped-gap rule in _active_intervals is a heuristic for sources that log
    only completion instants: it cannot tell a model thinking for four minutes
    from a human idling for four minutes, so it treats anything past the cap as
    idle and accepts the first event as unmeasurable. A source that records how
    long each step actually took needs none of that — its interval is exactly
    that long and ends at the event, so idle between steps is excluded rather
    than capped, and the first step counts like any other.

    Measured durations are deliberately not capped: the cap exists to strip idle
    out of an inferred gap, and there is no idle inside a duration the source
    timed itself. Events without one fall back to the gap rule, and a measured
    event still anchors the gap for whatever follows it, so the two mix safely
    within one stream.
    """
    ordered = sorted(events, key=lambda event: int(event[0] or 0))
    intervals: list[tuple[int, int]] = []
    previous: Optional[int] = None
    for raw_ts, raw_work in ordered:
        current = int(raw_ts or 0)
        work_ms = None if raw_work is None else int(raw_work or 0)
        if work_ms is not None and work_ms > 0:
            intervals.append((current - work_ms, current))
        elif previous is not None:
            gap = current - previous
            if gap > 0:
                intervals.append((current - min(gap, cap_ms), current))
        previous = current
    return intervals


def _clip_intervals(
    intervals: Iterable[tuple[int, int]],
    since_ms: Optional[int],
    until_ms: Optional[int],
) -> list[tuple[int, int]]:
    """Trim intervals to the window, dropping the ones left empty."""
    clipped: list[tuple[int, int]] = []
    since_ms = int(since_ms) if since_ms is not None else None
    until_ms = int(until_ms) if until_ms is not None else None
    for start, end in intervals:
        if since_ms is not None and start < since_ms:
            start = since_ms
        if until_ms is not None and end > until_ms:
            end = until_ms
        if end > start:
            clipped.append((start, end))
    return clipped


def _stamp_prompt_anchors(
    turns: Iterable[Dict[str, Any]],
    prompts: Iterable[tuple[Any, Optional[int]]],
) -> None:
    """Stamp ``_prompt_ms`` on each turn a user prompt directly started.

    ``prompts`` are ``(stream_id, prompt_ms)`` pairs, matched against each
    turn's ``_stream_id`` (None for a single-stream log), so a subagent's first
    turn is anchored by its own prompt and never by the main agent's. A turn
    takes the latest prompt after the previous turn of its stream; a turn with
    no prompt since the one before it is a continuation and gets nothing.

    Every such turn is stamped, not only the first, because a session can be
    assembled from several files and windowed after parsing: which turn ends
    up first in its stream is not known here. _session_active_intervals reads
    the anchor of each stream's earliest turn only.
    """
    by_stream: Dict[Any, list[int]] = {}
    for stream_id, prompt_ms in prompts:
        if prompt_ms:
            by_stream.setdefault(stream_id, []).append(int(prompt_ms))
    if not by_stream:
        return
    turns_by_stream: Dict[Any, list[Dict[str, Any]]] = {}
    for turn in turns:
        turns_by_stream.setdefault(turn.get("_stream_id"), []).append(turn)
    for stream_id, stream_turns in turns_by_stream.items():
        stream_prompts = sorted(by_stream.get(stream_id, ()))
        if not stream_prompts:
            continue
        index = 0
        for turn in sorted(stream_turns, key=lambda item: int(item.get("timestamp_ms", 0) or 0)):
            ts_ms = int(turn.get("timestamp_ms", 0) or 0)
            latest: Optional[int] = None
            while index < len(stream_prompts) and stream_prompts[index] < ts_ms:
                latest = stream_prompts[index]
                index += 1
            if latest is not None:
                turn["_prompt_ms"] = latest


def _session_active_intervals(
    raw: Dict[str, Any],
    cap_ms: int,
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> list[tuple[int, int]]:
    """Working intervals for a session, per concurrent stream, clipped to the window.

    Two rules matter here. Events are grouped by ``_stream_id`` first, because a
    session can run several agents at once and interleaving them into a single
    timeline would read one agent's event as the end of another's work. And
    intervals are built from the session's whole history *before* clipping: the
    work leading into the first in-window event started before the window opened,
    so filtering events first would silently drop it (a 23:59-00:01 stretch would
    report nothing for the new day).

    A stream's first turn has no event before it, so the gap rule alone cannot
    time it and a one-turn session would read zero. When the parser stamped
    that turn's ``_prompt_ms`` (the user prompt that started it, see
    _stamp_prompt_anchors), the prompt stands in as the preceding event, capped
    like any other gap. A turn's event instant is its ``_done_ms`` when the
    source stamps turns at their start and records the finish separately.
    """
    streams: Dict[Any, list[tuple[int, Optional[int]]]] = {}
    # Per stream, the earliest turn's (timestamp, _prompt_ms): the prompt that
    # started a stream's first turn is the only one consumed below.
    first_turns: Dict[Any, tuple[int, Optional[int]]] = {}
    for turn in raw.get("turns", []):
        # _work_ms is how long this turn's own work took, when the source
        # measured it (Reasonix and ZCode do). Turns without one keep the
        # capped-gap heuristic, which is all a completion-instant log can
        # support.
        work_ms = turn.get("_work_ms")
        stream_id = turn.get("_stream_id")
        ts_ms = int(turn.get("timestamp_ms", 0) or 0)
        # The gap rule reads each event as the instant its work finished. A
        # source that stamps turns at their start (OpenCode, MiniMax) supplies
        # the finish separately as _done_ms; timestamp_ms stays the start so
        # the turn buckets on the same day as its Overview entry.
        done_ms = _to_int(turn.get("_done_ms"))
        prompt_ms = turn.get("_prompt_ms")
        if done_ms > ts_ms:
            # The turn's own start is a lower bound on when its work began, so
            # it anchors a first turn that no logged prompt preceded.
            if prompt_ms is None:
                prompt_ms = ts_ms
            ts_ms = done_ms
        streams.setdefault(stream_id, []).append(
            (ts_ms, None if work_ms is None else int(work_ms or 0))
        )
        first = first_turns.get(stream_id)
        if first is None or ts_ms < first[0] or (ts_ms == first[0] and first[1] is None):
            first_turns[stream_id] = (ts_ms, None if prompt_ms is None else int(prompt_ms))
    # Activity events: moments the agent was working that are not token
    # turns, as (timestamp_ms, work_ms or None) pairs. ZCode sets them for
    # turns that billed nothing (tool-only or error turns); Hermes, whose
    # turns are per-model aggregates, for its assistant and tool messages.
    # No other tool sets them. (The bare name _activity is taken by Codex
    # for unrelated per-file metadata.)
    for raw_ts, raw_work in raw.get("_activity_events") or []:
        streams.setdefault(None, []).append(
            (int(raw_ts or 0), None if raw_work is None else int(raw_work or 0))
        )

    # Two kinds of loader supply a boundary event. The ones that window at the
    # source (SQLite-backed) pass the events they held back on either edge, so a
    # session continuing across a boundary keeps the stretch that spans it. A
    # parser may also set _prior_event_ms to the instant its first turn's work
    # began (Reasonix does, from the user message that prompted it), which is
    # what makes that first turn's duration measurable at all. When the source
    # measured the boundary turn's own duration (ZCode's _prior_work_ms /
    # _next_work_ms), it is kept: the next boundary's work interval can overlap
    # the window even though the event itself is outside it.
    prior_event_ms = raw.get("_prior_event_ms")
    next_event_ms = raw.get("_next_event_ms")
    prior_work_ms = raw.get("_prior_work_ms")
    next_work_ms = raw.get("_next_work_ms")
    if not streams and (prior_event_ms is not None or next_event_ms is not None):
        # A raw with no turns or activity events but with boundary
        # events (a ZCode activity-only session) still needs a stream
        # for the stamps to land in.
        streams.setdefault(None, [])
    intervals: list[tuple[int, int]] = []
    for stream_id, stamps in streams.items():
        if prior_event_ms is not None:
            prior_work = None if prior_work_ms is None else int(prior_work_ms)
            stamps = [(int(prior_event_ms), prior_work), *stamps]
        else:
            # No event precedes the stream's first turn, so the gap rule has
            # nothing to measure it from and a one-turn stream would read zero.
            # The prompt that started that turn is where its work began. Only
            # when it precedes every stamp in the stream: a later prompt is
            # mid-stream, and anchoring there would invent work.
            first = first_turns.get(stream_id)
            if first is not None and first[1] is not None and stamps and first[1] < min(
                stamp for stamp, _ in stamps
            ):
                stamps = [(first[1], None), *stamps]
        if next_event_ms is not None:
            next_work = None if next_work_ms is None else int(next_work_ms)
            stamps = [*stamps, (int(next_event_ms), next_work)]
        intervals.extend(_measured_intervals(stamps, cap_ms))
    return _clip_intervals(intervals, since_ms, until_ms)


def _activity_only_intervals(
    raw: Dict[str, Any], since_ms: Optional[int], until_ms: Optional[int]
) -> list[tuple[int, int]]:
    """Work in the window from a session none of whose token turns is in it.

    ZCode precomputes these as ``_activity_intervals`` (its loader windows at
    the source). Hermes bills per-model aggregates stamped at each group's
    first message, so a session's later days carry activity events but no
    turn: they are measured from the whole history and clipped to the window,
    exactly as a listed session's would be, so per-day totals add up to the
    range's.
    """
    if "_activity_intervals" in raw:
        return list(raw.get("_activity_intervals") or [])
    if raw.get("_activity_events"):
        return _session_active_intervals(raw, active_gap_cap_ms(), since_ms, until_ms)
    return []


def _merged_interval_ms(intervals: Iterable[tuple[int, int]], *, presorted: bool = False) -> int:
    """Wall-clock covered by the intervals, counting overlap once."""
    ordered = iter(intervals if presorted else sorted(intervals))
    first = next(ordered, None)
    if first is None:
        return 0
    start, end = first
    total = 0
    for interval_start, interval_end in ordered:
        if interval_start > end:
            total += end - start
            start, end = interval_start, interval_end
        elif interval_end > end:
            end = interval_end
    return total + end - start


# How each source's raw token counts map onto PricingDatabase.get_cost. Kept as
# data on the turn so a stored row can be repriced later without rereading the
# log: the rule names the mapping, the bill carries the counts it consumes.
#
#   fresh-input            cache writes are not billed separately (Codex logs
#                          none; the field stays 0)
#   input-plus-cache-write cache writes bill at the input rate, which is how
#                          Claude, Kimi, OpenCode and Mimo are priced today
#   split-cache-write      cache writes bill at their own rate (Pi)
#   split-cache-write-payload
#                          split cache write, and when the pricing DB resolves
#                          nothing the cost the SOURCE recorded on the message
#                          is the fallback (OpenClaw)
#   split-cache-write-candidates
#                          split cache write, with the model tried under the
#                          ordered bill["models"] list -- first non-zero wins.
#                          Hermes prices provider/model before the bare name,
#                          so the list has to travel with the row rather than
#                          one already-resolved name: a pricing file that adds
#                          the qualified key later has to shadow the bare one
#                          on the reprice too. Mirrors the models list of
#                          usage_billing_pricing (usage_store.py).
#
# Changing a rule changes what stored rows cost, deliberately and without a
# reparse. Changing which counts a parser *extracts* is a parser change and must
# bump that parser's version in _SESSION_FILE_PARSER_VERSIONS.
_BILLING_RULES: dict[str, Callable[[Any, Dict[str, Any]], float]] = {
    "fresh-input": lambda db, bill: db.get_cost(
        bill["model"], bill["input"], bill["output"], bill["cache_read"], 0
    ),
    "input-plus-cache-write": lambda db, bill: db.get_cost(
        bill["model"], bill["input"] + bill["cache_write"], bill["output"], bill["cache_read"], 0
    ),
    "split-cache-write": lambda db, bill: db.get_cost(
        bill["model"], bill["input"], bill["output"], bill["cache_read"], bill["cache_write"]
    ),
    # Known duplication with usage_billing_pricing(..., fallback=payload_cost)
    # (usage_store.py, used by the OpenClaw source at openclaw.py). Duplicate
    # ON PURPOSE: repricing runs through _BILLING_RULES via _repriced_turns,
    # which cannot call the source-side helper. Do not "consolidate" them —
    # that breaks repricing, which is the whole reason the rule exists.
    "split-cache-write-payload": lambda db, bill: db.get_cost(
        bill["model"], bill["input"], bill["output"], bill["cache_read"], bill["cache_write"]
    ) or float(bill.get("payload_fallback") or 0.0),
    "split-cache-write-candidates": lambda db, bill: next(
        (
            cost
            for cost in (
                db.get_cost(
                    str(model or ""),
                    bill["input"], bill["output"], bill["cache_read"], bill["cache_write"],
                )
                for model in (bill.get("models") or [bill["model"]])
            )
            if cost > 0
        ),
        0.0,
    ),
}


def _billing_record(
    model: str,
    rule: str,
    *,
    models: Optional[list] = None,
    input_tokens: Any = 0,
    output_tokens: Any = 0,
    cache_read: Any = 0,
    cache_write: Any = 0,
    fixed_cost: Any = None,
    payload_fallback: Any = None,
) -> Dict[str, Any]:
    """The billing inputs for one turn, enough to price it under any rates."""
    bill = {
        "model": str(model or "unknown"),
        "rule": rule,
        "input": int(input_tokens or 0),
        "output": int(output_tokens or 0),
        "cache_read": int(cache_read or 0),
        "cache_write": int(cache_write or 0),
    }
    # A cost the source itself reported (OpenCode, Pi). It is the provider's own
    # number, not something Tokdash may recompute from rates.
    if fixed_cost is not None:
        bill["fixed"] = float(fixed_cost)
    # NOT the same thing: a fallback for rules that price from the DB first and
    # only use the source's number when the model resolves to nothing (the
    # "split-cache-write-payload" rule), so a later rate edit reprices the turn
    # and retires the fallback.
    if payload_fallback is not None:
        bill["payload_fallback"] = float(payload_fallback)
    # Rules that resolve the model itself (Hermes) price from this ordered list
    # and ignore the single "model", which stays the display/first candidate.
    if models is not None:
        bill["models"] = [str(item or "") for item in models]
    return bill


def _hermes_turn_bill(
    candidates: list[str],
    part: Dict[str, Any],
) -> Dict[str, Any]:
    """The bill for one half of a Hermes per-model group.

    A recorded charge rides as ``fixed`` and no rate edit moves it; the tokens
    Tokdash prices carry their ordered candidate models, so a reprice keeps
    pricing ``provider/model`` before the bare name exactly as the row Overview
    priced did.
    """
    if part["name"] == HERMES_PART_RECORDED:
        return _billing_record(
            candidates[0],
            "split-cache-write",
            input_tokens=part["input"],
            output_tokens=part["output"],
            cache_read=part["cache_read"],
            cache_write=part["cache_write"],
            fixed_cost=part["cost"],
        )
    return _billing_record(
        candidates[0],
        "split-cache-write-candidates",
        models=candidates,
        input_tokens=part["input"],
        output_tokens=part["output"],
        cache_read=part["cache_read"],
        cache_write=part["cache_write"],
    )


def _turn_cost(bill: Dict[str, Any], pricing: Any = None) -> float:
    fixed = bill.get("fixed")
    if fixed is not None:
        try:
            return float(fixed)
        except (TypeError, ValueError):
            return 0.0
    rule = _BILLING_RULES.get(str(bill.get("rule") or ""))
    if rule is None:
        return 0.0
    try:
        return float(rule(pricing or _PRICING_DB, bill))
    except (TypeError, ValueError, KeyError):
        return 0.0


def _build_turn(
    turn_index: int,
    timestamp_ms: int,
    model: str,
    tokens_in: int,
    tokens_cache: int,
    tokens_out: int,
    tokens_reasoning: int,
    bill: Optional[Dict[str, Any]] = None,
    bills: Optional[list] = None,
) -> Dict[str, Any]:
    total_tokens = tokens_in + tokens_cache + tokens_out + tokens_reasoning
    # ZCode passes one billing record per (turn, model) group because a
    # multi-model turn must not be priced as one model: the cost is the
    # sum and the repricing input is the list (_bills). Every other tool
    # passes a single bill and keeps the _bill shape.
    if bills:
        cost = sum(_turn_cost(b) for b in bills)
        private: Dict[str, Any] = {"_bills": bills}
    else:
        cost = _turn_cost(bill)
        private = {"_bill": bill}
    return {
        "turn_index": turn_index,
        "timestamp_ms": int(timestamp_ms),
        "model": model or "unknown",
        "tokens_in": int(tokens_in),
        "tokens_cache": int(tokens_cache),
        "tokens_out": int(tokens_out),
        "tokens_reasoning": int(tokens_reasoning),
        "tokens": int(total_tokens),
        "cache_hit_rate": cache_hit_rate(tokens_in, tokens_cache),
        "cost": cost,
        # Private: stripped from API output, kept in stored rows so a pricing
        # edit reprices from here instead of rereading the source log.
        **private,
    }


def _legacy_bill(turn: Dict[str, Any]) -> Dict[str, Any]:
    """Billing inputs for a row written before turns carried them.

    Codex, Claude and Kimi all priced a turn as get_cost(model, tokens_in,
    tokens_out, tokens_cache, 0) — Claude and Kimi having already folded cache
    writes into tokens_in, Codex having no cache writes to fold. Those three
    fields are still on the row, so such a row reprices exactly rather than
    needing its log reread. What it cannot do is separate a Claude or Kimi cache
    write from fresh input again, so a future rule that prices them apart would
    need those files reparsed (see docs/reference/API.md).
    """
    return _billing_record(
        str(turn.get("model") or "unknown"),
        "fresh-input",
        input_tokens=turn.get("tokens_in"),
        output_tokens=turn.get("tokens_out"),
        cache_read=turn.get("tokens_cache"),
        fixed_cost=None,
    )


def _repriced_turns(turns: Iterable[Dict[str, Any]], pricing: Any = None) -> list[Dict[str, Any]]:
    """Copies of the turns, costed with the caller's own rates."""
    out: list[Dict[str, Any]] = []
    for turn in turns:
        row = dict(turn)
        bills = row.get("_bills")
        if isinstance(bills, list) and bills:
            row["cost"] = sum(_turn_cost(b, pricing) for b in bills)
            out.append(row)
            continue
        bill = row.get("_bill")
        if not isinstance(bill, dict):
            bill = _legacy_bill(row)
            row["_bill"] = bill
        row["cost"] = _turn_cost(bill, pricing)
        out.append(row)
    return out


def _turn_identity_key(turn: Dict[str, Any]) -> tuple[Any, ...]:
    event_key = str(turn.get("_event_key") or "").strip()
    if event_key:
        return ("event", event_key)
    # Claude has no per-event id, so identity falls back to the fields. The
    # stream belongs in that identity: two agents working the same second can
    # report the same usage, and without it the merge would drop one of them and
    # with it that stream's activity.
    return (
        "fields",
        str(turn.get("_stream_id") or ""),
        int(turn.get("timestamp_ms", 0) or 0),
        str(turn.get("model") or "unknown"),
        int(turn.get("tokens_in", 0) or 0),
        int(turn.get("tokens_cache", 0) or 0),
        int(turn.get("tokens_out", 0) or 0),
        int(turn.get("tokens_reasoning", 0) or 0),
        int(turn.get("tokens", 0) or 0),
        round(float(turn.get("cost", 0.0) or 0.0), 8),
    )


def _summarize_session(
    raw: Dict[str, Any],
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    turns = []
    for turn in raw.get("turns", []):
        ts_ms = int(turn.get("timestamp_ms", 0) or 0)
        if since_ms is not None and ts_ms < since_ms:
            continue
        if until_ms is not None and ts_ms >= until_ms:
            continue
        turns.append(turn)

    if not turns:
        return None

    turns.sort(key=lambda item: int(item.get("timestamp_ms", 0) or 0))
    tokens_in = sum(int(turn.get("tokens_in", 0) or 0) for turn in turns)
    tokens_cache = sum(int(turn.get("tokens_cache", 0) or 0) for turn in turns)
    tokens_out = sum(int(turn.get("tokens_out", 0) or 0) for turn in turns)
    tokens_reasoning = sum(int(turn.get("tokens_reasoning", 0) or 0) for turn in turns)
    total_tokens = sum(int(turn.get("tokens", 0) or 0) for turn in turns)
    total_cost = sum(float(turn.get("cost", 0.0) or 0.0) for turn in turns)

    per_model_tokens: Dict[str, int] = {}
    for turn in turns:
        model = str(turn.get("model") or "unknown")
        per_model_tokens[model] = per_model_tokens.get(model, 0) + int(turn.get("tokens", 0) or 0)
    top_model = max(per_model_tokens.items(), key=lambda item: item[1])[0] if per_model_tokens else "unknown"

    started_at_ms = int(turns[0].get("timestamp_ms", 0) or 0)
    last_seen_at_ms = int(turns[-1].get("timestamp_ms", 0) or 0)
    intervals = _session_active_intervals(raw, active_gap_cap_ms(), since_ms, until_ms)

    res = {
        "tool": raw.get("tool", "unknown"),
        "session_id": raw.get("session_id", "unknown"),
        "display_name": raw.get("display_name")
        or _fallback_display_name(raw.get("session_id", "unknown"), raw.get("project", "unknown")),
        "project": raw.get("project", "unknown"),
        "is_review_session": bool(raw.get("is_review_session", False)),
        "model": top_model,
        "token_events": len(turns),
        "tokens_in": tokens_in,
        "tokens_cache": tokens_cache,
        "tokens_out": tokens_out,
        "tokens_reasoning": tokens_reasoning,
        "tokens": total_tokens,
        # cache_ratio = cacheRead / ALL tokens (incl. output) — a cache SHARE, kept for
        # back-compat. cache_hit_rate is the faithful prompt hit rate: cacheRead over
        # prompt input only (tokens_in already folds cacheWrite into billable input).
        "cache_ratio": (tokens_cache / total_tokens) if total_tokens > 0 else 0.0,
        "cache_hit_rate": cache_hit_rate(tokens_in, tokens_cache),
        "cost": total_cost,
        "started_at": _ms_to_iso(started_at_ms),
        "last_seen_at": _ms_to_iso(last_seen_at_ms),
        # span_ms is first-to-last event wall-clock (idle included); active_ms
        # subtracts the idle. Both are clipped to the requested window. Where a
        # session runs concurrent agents, active_ms counts the overlap once
        # (clock time) and active_ms_sum adds the agents up (agent time).
        "span_ms": max(0, last_seen_at_ms - started_at_ms),
        "active_ms": _merged_interval_ms(intervals),
        "active_ms_sum": sum(end - start for start, end in intervals),
        "_active_intervals": intervals,
    }
    if "tool_call_count" in raw:
        res["tool_call_count"] = raw["tool_call_count"]
    if "message_count" in raw:
        res["message_count"] = raw["message_count"]
    if "git_branch" in raw:
        res["git_branch"] = raw["git_branch"]
    if "profile_name" in raw:
        res["profile_name"] = raw["profile_name"]
    return res


def _public_turns(turns: Iterable[Dict[str, Any]]) -> list[Dict[str, Any]]:
    result = []
    for turn in turns:
        row = dict(turn)
        speed = row.pop("_speed", None)
        event_key = row.pop("_event_key", None)
        if event_key:
            from .speed_mode import canonical_turn_key
            key = canonical_turn_key(str(row.get('_tool') or ''),str(event_key))
            # The source-specific normalization is applied in get_session_detail.
            row['turn_key'] = key if '/' not in key and '\\' not in key else None
        row["stream_id"] = row.pop("_stream_id", "main")
        row.pop("_prompt_ms", None)
        row.pop("_context_window", None)
        row.pop("_done_ms", None)
        row.pop("_tool", None)
        row.pop("_bill", None)
        row.pop("_bills", None)
        row["timestamp"] = _ms_to_iso(int(row.pop("timestamp_ms", 0) or 0))
        # None, not an empty object: an unmeasured turn has no rate, and a
        # zero-valued one would read as a measurement of zero.
        row["output_speed"] = public_turn_speed(speed) if isinstance(speed, dict) else None
        result.append(row)
    return result


def _has_explicit_display_name(raw: Dict[str, Any]) -> bool:
    marker = raw.get("_display_name_explicit")
    if marker is not None:
        return bool(marker)
    display_name = _clean_display_name(raw.get("display_name"))
    fallback = _fallback_display_name(raw.get("session_id"), raw.get("project"))
    return bool(display_name and display_name != fallback)


def _merge_raw_session(existing: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    existing_name = _clean_display_name(existing.get("display_name"))
    new_name = _clean_display_name(new.get("display_name"))
    existing_name_is_explicit = _has_explicit_display_name(existing)
    new_name_is_explicit = _has_explicit_display_name(new)
    if new_name_is_explicit:
        display_name = new_name
    elif existing_name_is_explicit:
        display_name = existing_name
    else:
        display_name = existing_name or new_name

    merged = {
        "tool": existing.get("tool") or new.get("tool") or "unknown",
        "session_id": existing.get("session_id") or new.get("session_id") or "unknown",
        "project": existing.get("project") if existing.get("project") != "unknown" else new.get("project", "unknown"),
        "display_name": display_name,
        "is_review_session": bool(existing.get("is_review_session") or new.get("is_review_session")),
        "turns": [],
    }
    if (
        merged["tool"] == "codex"
        or "_display_name_explicit" in existing
        or "_display_name_explicit" in new
    ):
        merged["_display_name_explicit"] = existing_name_is_explicit or new_name_is_explicit
    subagent_parent = existing.get("_subagent_parent_id") or new.get("_subagent_parent_id")
    if subagent_parent:
        merged["_subagent_parent_id"] = subagent_parent

    merged_by_key: dict[tuple[Any, ...], Dict[str, Any]] = {}
    for turn in list(existing.get("turns", [])) + list(new.get("turns", [])):
        key = _turn_identity_key(turn)
        prior = merged_by_key.get(key)
        if prior is None or int(turn.get("timestamp_ms", 0) or 0) < int(prior.get("timestamp_ms", 0) or 0):
            merged_by_key[key] = dict(turn)

    merged_turns = list(merged_by_key.values())
    merged_turns.sort(key=lambda item: (int(item.get("timestamp_ms", 0) or 0), int(item.get("turn_index", 0) or 0)))
    for index, turn in enumerate(merged_turns, start=1):
        turn["turn_index"] = index

    merged["turns"] = merged_turns
    if not merged["display_name"]:
        merged["display_name"] = _fallback_display_name(merged["session_id"], merged["project"])
    return merged


def _drop_codex_subagent_replay_turns(
    sessions: Dict[str, Dict[str, Any]],
    external_parent_keys: Optional[Dict[str, set]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Remove replayed parent-prefix turns from thread_spawn child sessions.

    A single-meta fork file (Codex 0.146+, ``forked_from_id``) keeps its own session
    id, so it never merges with the parent's session, and its replayed prefix turns
    — keyed to the parent session id by ``_parse_codex_session_file`` — would count
    twice across sessions. Drop the child turns whose event key the parent session
    already owns, and drop the child session entirely if nothing else remains. When
    the parent was never indexed (archived or deleted), the child keeps the prefix
    so the usage is counted once instead of lost. Only Codex raws carry the marker.

    ``external_parent_keys`` supplies event keys for parent sessions absent from
    ``sessions`` — a windowed stored read can exclude every parent file while the
    child's restamped replay turns fall inside the window (see
    ``_stored_sessions_for_tool``).

    When the parent is not indexed anywhere, sibling forks of the same parent
    would each retain an identical parent-scoped copy of the replay prefix. The
    earliest sibling (by first turn timestamp, then session id) keeps it; later
    siblings drop turns whose event key an earlier sibling already retained —
    the same single-survivor rule Overview's global event-key index applies.

    Neither ``sessions`` nor the session dicts inside it are modified: a trimmed
    session is a shallow copy in the returned mapping. Callers hand this the
    output of a merge they own today, but the sessions a merge produces are
    cacheable, and trimming one in place would strip turns from every later read
    of a different window.
    """
    result = dict(sessions)
    keys_by_session = {
        session_id: {
            str(turn.get("_event_key"))
            for turn in session.get("turns", [])
            if turn.get("_event_key")
        }
        for session_id, session in sessions.items()
    }
    orphan_children: list[tuple[int, str, Dict[str, Any]]] = []
    for session_id, session in list(sessions.items()):
        parent_id = str(session.get("_subagent_parent_id") or "")
        if not parent_id or parent_id == session_id:
            continue
        parent_keys = keys_by_session.get(parent_id)
        if parent_keys is None and external_parent_keys:
            parent_keys = external_parent_keys.get(parent_id)
        if not parent_keys:
            orphan_children.append((parent_id, session_id, session))
            continue
        turns = session.get("turns", [])
        kept = [
            turn
            for turn in turns
            if not turn.get("_event_key") or str(turn.get("_event_key")) not in parent_keys
        ]
        if not kept:
            result.pop(session_id, None)
            keys_by_session.pop(session_id, None)
        elif len(kept) != len(turns):
            result[session_id] = {**session, "turns": kept}
            keys_by_session[session_id] = {
                str(turn.get("_event_key")) for turn in kept if turn.get("_event_key")
            }

    orphans_by_parent: Dict[str, list] = {}
    for parent_id, session_id, session in orphan_children:
        orphans_by_parent.setdefault(parent_id, []).append((session_id, session))
    for siblings in orphans_by_parent.values():
        if len(siblings) < 2:
            continue
        siblings.sort(
            key=lambda item: (
                min((int(t.get("timestamp_ms", 0) or 0) for t in item[1].get("turns", [])), default=0),
                item[0],
            )
        )
        retained_keys: set = set()
        for session_id, session in siblings:
            turns = session.get("turns", [])
            kept = []
            for turn in turns:
                event_key = str(turn.get("_event_key") or "")
                if event_key and event_key in retained_keys:
                    continue
                kept.append(turn)
                if event_key:
                    retained_keys.add(event_key)
            if not kept:
                result.pop(session_id, None)
                keys_by_session.pop(session_id, None)
            elif len(kept) != len(turns):
                result[session_id] = {**session, "turns": kept}
    return result


def _codex_unwindowed_parent_keys(
    store: "UsageEntryStore",
    sessions: Dict[str, Dict[str, Any]],
    tokens: Optional[Dict[str, tuple]] = None,
) -> Dict[str, set]:
    """Event keys of fork-parent sessions that a windowed read excluded.

    A windowed read only loads sessions touching the window. A forked subagent
    file keeps its own session id while its replayed prefix turns are restamped
    into the window, so the parent session can be absent from the result while
    present in the store. Fetch those parents unbounded by time so the replay
    dedup is window-independent. A parent with no stored rows yields no keys and
    the child keeps the prefix (counted once, never dropped).

    ``tokens`` lets the parents come from the same assembly cache the windowed
    sessions use. Without it this was a second uncached deserialization of the
    same rows on every request; with it a parent is assembled once and is then
    already in hand for any later window that does include it.
    """
    missing = {
        str(session["_subagent_parent_id"])
        for session in sessions.values()
        if session.get("_subagent_parent_id")
    } - set(sessions)
    if not missing:
        return {}
    tokens = tokens or {}
    parents: Dict[str, Dict[str, Any]] = {}
    stale: list[str] = []
    for session_id in sorted(missing):
        token = tokens.get(session_id)
        cached = _SESSION_ASSEMBLY.get("codex", session_id, token) if token else None
        if cached is None:
            stale.append(session_id)
        else:
            parents[session_id] = cached
    if stale:
        rebuilt = _raw_sessions_from_records(
            "codex", store.query_session_records_by_ids("codex", stale)
        )
        admit: list[tuple[str, Any, Dict[str, Any]]] = []
        for session_id, session in rebuilt.items():
            token = tokens.get(session_id)
            if token:
                admit.append((session_id, token, session))
            parents[session_id] = session
        _SESSION_ASSEMBLY.putall("codex", admit)
    return {
        session_id: {
            str(turn["_event_key"])
            for turn in session.get("turns", [])
            if turn.get("_event_key")
        }
        for session_id, session in parents.items()
    }
def _merge_raw_session_sequence(raws: list[Dict[str, Any]]) -> Dict[str, Any]:
    """Left-fold ``raws`` exactly as repeated :func:`_merge_raw_session` would.

    The pairwise fold rebuilds the whole accumulated session on every record: it
    recomputes an identity key and takes a fresh copy for every turn already
    merged. A session split across K files therefore costs O(K^2), and Claude
    splits one session across every subagent transcript it spawned — hundreds of
    files for a single session id, which is what made a cold Overview read spend
    minutes re-keying the same turns.

    This keeps that to one key and one copy per turn while reproducing the fold's
    output verbatim, including the per-record sort: each pairwise merge renumbered
    ``turn_index`` before the next one ran, and the next sort tie-breaks on that
    renumbering, so the sort stays inside the loop.
    """
    if len(raws) == 1:
        return raws[0]

    # Metadata never reads turns, so fold it with the pairwise merge itself. That
    # keeps title/project/review precedence — and the keys the merge drops —
    # identical to the original without touching a single turn.
    meta = {key: value for key, value in raws[0].items() if key != "turns"}
    meta["turns"] = []
    for raw in raws[1:]:
        stub = {key: value for key, value in raw.items() if key != "turns"}
        stub["turns"] = []
        meta = _merge_raw_session(meta, stub)

    ordered: list[Dict[str, Any]] = []
    keys: list[tuple[Any, ...]] = []
    # The sort inputs are carried alongside the turns rather than read back out of
    # them per comparison: sorting tuples costs no Python-level key callback, and
    # that callback was most of what remained after the re-keying went away.
    stamps: list[int] = []
    indices: list[int] = []
    position: dict[tuple[Any, ...], int] = {}
    for record_index, raw in enumerate(raws):
        for turn in raw.get("turns", []):
            key = _turn_identity_key(turn)
            stamp = int(turn.get("timestamp_ms", 0) or 0)
            at = position.get(key)
            if at is None:
                position[key] = len(ordered)
                ordered.append(dict(turn))
                keys.append(key)
                stamps.append(stamp)
                indices.append(int(turn.get("turn_index", 0) or 0))
            elif stamp < stamps[at]:
                # A later file carrying an earlier stamp for the same event wins,
                # and keeps the position the first sighting claimed.
                ordered[at] = dict(turn)
                stamps[at] = stamp
                indices[at] = int(turn.get("turn_index", 0) or 0)
        if not record_index:
            # The first record is the accumulator the fold starts from; it is not
            # merged with itself, so it is neither sorted nor renumbered yet.
            continue
        order = sorted(zip(stamps, indices, range(len(ordered))))
        ordered = [ordered[at] for _stamp, _index, at in order]
        keys = [keys[at] for _stamp, _index, at in order]
        stamps = [stamp for stamp, _index, _at in order]
        indices = list(range(1, len(ordered) + 1))
        for index, turn in enumerate(ordered, start=1):
            turn["turn_index"] = index
        position = {key: index for index, key in enumerate(keys)}

    meta["turns"] = ordered
    if not meta["display_name"]:
        meta["display_name"] = _fallback_display_name(meta["session_id"], meta["project"])
    return meta


def _merge_grouped_raw_sessions(
    grouped: Dict[str, list[Dict[str, Any]]]
) -> Dict[str, Dict[str, Any]]:
    """Collapse per-session raw lists into one merged session each.

    Loaders accumulate raws per session id and merge here rather than folding as
    they go: the pairwise fold rebuilds the whole accumulated session on every
    file, so a session split across K files costs O(K^2). That is the shape
    subagent fan-out produces on every tool that can attribute several transcripts
    to one session id, not just the ones large enough to have hit it yet.
    """
    return {
        session_id: _merge_raw_session_sequence(raws)
        for session_id, raws in grouped.items()
    }


SESSION_CACHE_TURNS_DEFAULT = 500_000


@lru_cache(maxsize=4)
def _parse_turn_budget(raw: str) -> int:
    if not raw:
        return SESSION_CACHE_TURNS_DEFAULT
    try:
        return max(0, int(raw))
    except ValueError:
        return SESSION_CACHE_TURNS_DEFAULT


def _session_cache_turn_budget() -> int:
    """Turns the assembly cache may hold; override with ``TOKDASH_SESSION_CACHE_TURNS``.

    Turns rather than sessions because that is what varies by orders of magnitude
    between installs: one long-running session can outweigh a thousand short ones,
    and it is bytes the budget exists to bound. Zero empties the cache and keeps
    it empty.

    Read once per store, not once per session: a cold read of a large tool calls
    this a thousand times, and the parse behind it never changes between them.
    """
    return _parse_turn_budget(os.environ.get("TOKDASH_SESSION_CACHE_TURNS", "").strip())


class _SessionAssemblyCache:
    """Merged sessions kept between requests, keyed by the files behind each one.

    The expensive half of a session read is assembly — deserializing each of a
    session's rows and merging them — and it repeats in full on every request
    because nothing above it is keyed on content. The obvious memo, one keyed on
    the window, does not help: the windows a reader opens end today, so a stored
    entry is only ever reused inside one route's response-cache TTL, which
    already absorbs those repeats. A key with no dates in it does help, and is
    reusable across every window and every period at once.

    Entries are invalidated by token, not by time: the token is the set of files
    behind the session plus the pricing signature, so an appended log invalidates
    exactly the one session it belongs to instead of the whole tool.

    Cached sessions are handed out by reference and read by several requests at
    once, so nothing downstream may modify one. That is already true of the live
    loaders, whose own memo shares its result the same way.
    """

    def __init__(self) -> None:
        self._entries: "OrderedDict[tuple[str, str], tuple[Any, Any, int]]" = OrderedDict()
        self._turns = 0
        self._lock = threading.Lock()

    def get(self, tool: str, session_id: str, token: Any) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._entries.get((tool, session_id))
            if entry is None or entry[0] != token:
                return None
            self._entries.move_to_end((tool, session_id))
            return entry[1]

    def putall(
        self, tool: str, items: Iterable[tuple[str, Any, Dict[str, Any]]]
    ) -> None:
        """Admit a batch of ``(session_id, token, session)``, then evict to budget.

        A batch rather than one call per session so the budget is read once per
        read of a tool, not once per session in it.
        """
        budget = _session_cache_turn_budget()
        with self._lock:
            if budget <= 0:
                # Off. Drop whatever a previous budget admitted rather than leave
                # it resident: a process that starts at zero never fills the cache
                # at all, so this only matters when the setting changes under a
                # running server.
                self._entries.clear()
                self._turns = 0
                return
            for session_id, token, session in items:
                key = (tool, session_id)
                prior = self._entries.pop(key, None)
                if prior is not None:
                    self._turns -= prior[2]
                weight = len(session.get("turns") or ())
                self._entries[key] = (token, session, weight)
                self._turns += weight
            # One session over budget on its own still stays: evicting it would
            # leave the cache permanently empty and re-merge it every request.
            while self._turns > budget and len(self._entries) > 1:
                _key, evicted = self._entries.popitem(last=False)
                self._turns -= evicted[2]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._turns = 0

    def stats(self) -> tuple[int, int]:
        """``(sessions, turns)`` currently held — for tests and diagnostics."""
        with self._lock:
            return len(self._entries), self._turns


_SESSION_ASSEMBLY = _SessionAssemblyCache()


def _assembly_token(file_signatures: Iterable[Any], pricing_sig: tuple) -> tuple:
    """Identity of the inputs behind one merged session.

    The sorted file set itself rather than a hash of it: it cannot collide, and
    being set-shaped it catches a file *disappearing* as surely as one changing.
    Pricing rides along because assembly prices every turn, so a rate edit has to
    invalidate what a rate edit changes.

    A stored row marked missing keeps its signature and its content, so it
    correctly does not invalidate; a row deleted outright leaves the set.
    """
    return (pricing_sig, tuple(sorted(file_signatures)))


def _assemble_raw_sessions(
    tool: str,
    pricing_sig: tuple,
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]],
) -> Dict[str, Dict[str, Any]]:
    """Merge each session's raws, reusing the ones whose files did not change.

    ``grouped`` maps a session id to ``(file_signature, raw)`` pairs in merge
    order. The signatures are what the token is built from, so a loader only has
    to carry the same triple it already iterates.
    """
    sessions: Dict[str, Dict[str, Any]] = {}
    merged: list[tuple[str, Any, Dict[str, Any]]] = []
    for session_id, entries in grouped.items():
        token = _assembly_token((signature for signature, _raw in entries), pricing_sig)
        session = _SESSION_ASSEMBLY.get(tool, session_id, token)
        if session is None:
            session = _merge_raw_session_sequence([raw for _signature, raw in entries])
            merged.append((session_id, token, session))
        sessions[session_id] = session
    _SESSION_ASSEMBLY.putall(tool, merged)
    return sessions


def _file_signature(path: Path) -> tuple[str, int, int]:
    stat = path.stat()
    return str(path), int(stat.st_mtime_ns), int(stat.st_size)


def _iter_file_signatures(root: Path, pattern: str = "*.jsonl") -> tuple[tuple[str, int, int], ...]:
    if not root.exists():
        return ()
    items = []
    try:
        for path in root.rglob(pattern):
            try:
                items.append(_file_signature(path))
            except OSError:
                continue
    except OSError:
        # pathlib's recursive selector only swallows PermissionError; a different
        # OSError from a mid-walk is_dir()/scandir (e.g. a cloud-file placeholder on
        # Windows) would otherwise propagate and error the whole source. Keep the
        # partial walk, matching the PermissionError behavior.
        pass
    items.sort(key=lambda item: item[0])
    return tuple(items)


def _codex_file_signatures() -> tuple[tuple[str, int, int], ...]:
    """Signatures from each account’s Codex rollout roots (``sessions/`` and
    ``archived_sessions/``). Archived files keep their content, so the stable
    event key collapses any overlap instead of double-counting."""
    items = [
        sig
        for root in clientpaths.codex_rollout_dirs(
            clientpaths.codex_sessions_dir(), clientpaths.codex_archived_sessions_dir()
        )
        for pattern in ("*.jsonl", "*.jsonl.zst")
        for sig in _iter_file_signatures(root, pattern)
    ]
    items.sort(key=lambda item: item[0])
    return tuple(items)


def _pricing_signature() -> tuple:
    # Cover baseline AND the data-dir override so session caches bust when either changes
    # (a dashboard pricing edit writes only the override). Also reload the singleton's
    # in-memory rates here when the signature drifts, so a cache MISS re-parses with the
    # CURRENT pricing even when the change didn't come through reload_pricing_db() (manual
    # edit / sibling process) — otherwise the new cache entry would be filled with stale costs.
    global _pricing_last_loaded_sig
    try:
        sig = _PRICING_DB.signature()
    except (OSError, AttributeError):
        return ()
    if sig != _pricing_last_loaded_sig:
        try:
            _PRICING_DB.load()
            _pricing_last_loaded_sig = sig
        except Exception:
            pass
    return sig


def _session_pricing_content_signature() -> tuple:
    """Content identity of the effective pricing data.

    Session rows no longer fold this into their signature — they are priced when
    read. It remains the input to the v1.5.9 equivalence proof in
    _legacy_pricing_signature_matches_content, which decides whether a row that
    version wrote describes the same pricing bytes.
    """
    try:
        return _PRICING_DB.content_signature()
    except (OSError, AttributeError, ValueError, TypeError):
        return ("pricing-content-v1", "missing", 0, "")


def _codex_state_db_path() -> Path:
    return clientpaths.codex_state_db_path()


def _codex_state_paths() -> list[Path]:
    roots = clientpaths.codex_rollout_dirs(
        clientpaths.codex_sessions_dir(), clientpaths.codex_archived_sessions_dir()
    )
    paths = [_codex_state_db_path()]
    for root in roots[2:]:
        db = root.parent / "state_5.sqlite"
        if db not in paths and not db.is_symlink():
            paths.append(db)
    return paths


def _codex_state_signature() -> tuple:
    parts: list[tuple[str, int, int]] = []
    for db in _codex_state_paths():
        for path in (db, Path(str(db) + "-wal")):
            try:
                stat = path.stat()
            except OSError:
                continue
            parts.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(parts)


@lru_cache(maxsize=8)
def _load_codex_title_map(_state_sig: tuple = ()) -> Dict[str, str]:
    titles: Dict[str, str] = {}
    for db in _codex_state_paths():
        for session_id, title in _read_codex_titles(db).items():
            titles.setdefault(session_id, title)
    return titles


def _read_codex_titles(db_path: Path) -> Dict[str, str]:
    if not db_path.exists():
        return {}
    titles: Dict[str, str] = {}
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
    except (sqlite3.Error, OSError, ValueError):
        # OSError from resolve(), ValueError from as_uri() — both raise before the
        # connection exists, so sqlite3.Error alone would not cover them.
        return {}
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 50")
        cols = _sqlite_columns(conn, "threads")
        if "id" not in cols:
            return {}
        preferred = [name for name in ("title", "preview", "first_user_message") if name in cols]
        if not preferred:
            return {}
        select_cols = ", ".join(["id", *preferred])
        where_clause = " OR ".join(f"COALESCE({name}, '') <> ''" for name in preferred)
        for row in conn.execute(f"SELECT {select_cols} FROM threads WHERE {where_clause}"):
            session_id = str(row[0] or "")
            if not session_id:
                continue
            for value in row[1:]:
                title = _clean_display_name(value)
                if title:
                    titles[session_id] = title
                    break
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return titles


def _apply_codex_title_map(sessions: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    titles = _load_codex_title_map(_codex_state_signature())
    copied = {session_id: dict(session) for session_id, session in sessions.items()}
    for session_id, session in sessions.items():
        title = titles.get(str(session_id))
        if title:
            copied[session_id]["display_name"] = title
    return copied


@_cached_session_parser()
def _parse_codex_session_file(path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()) -> Optional[Dict[str, Any]]:
    session_path = Path(path_str)
    if not session_path.exists():
        return None

    session_id = session_path.name.removesuffix(".zst").removesuffix(".jsonl")
    own_session_id = None
    subagent_parent_id = None
    is_subagent_file = False
    current_model: Optional[str] = None
    current_provider = "openai"
    first_model_seen: Optional[str] = None
    first_provider_seen: Optional[str] = None
    cwd = ""
    repo_url = ""
    thread_name = ""
    is_review_session = False
    turns = []
    prompts: list[tuple[Any, Optional[int]]] = []
    association = CodexResponseAssociation() if timing_enabled() else None
    pending_speed = []
    turn_index = 0
    seen_event_keys: set[str] = set()
    saw_session_meta = False
    saw_turn_context = False
    compactions = CodexCompactionTracker()
    activity = new_activity_record(is_primary=True, has_explicit_session_id=False)

    try:
        handle = open_codex_rollout(session_path)
    except OSError as exc:
        # A file held without share-read (the client itself, AV, a search indexer)
        # raises PermissionError on Windows; drop this file rather than erroring
        # the whole tool's session view. Raised, not returned, so the failure is
        # not cached against a signature that will never change again.
        raise _SessionFileUnavailable(path_str) from exc
    with handle:
        for line_no, line in enumerate(codex_rollout_lines(handle), start=1):
            try:
                obj = json.loads(line)
            except Exception:
                continue

            if association is not None:
                association.observe(obj)
            if association is not None and obj.get("type") == "event_msg" and (obj.get("payload") or {}).get("type") == "token_count":
                association.register(str(line_no), (obj.get("payload") or {}).get("info") or {})
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            obj_type = obj.get("type")
            payload_type = payload.get("type")

            compaction = compactions.observe(obj)
            if compaction is not None:
                # Whether it bills is only known at EOF, but the key scope and
                # model are those of the line it was logged on.
                compaction["key_scope"] = codex_replay_key_session_id(
                    is_subagent_file or subagent_parent_id is not None,
                    own_session_id,
                    session_id,
                    subagent_parent_id,
                    saw_turn_context,
                )
                compaction["model"] = compaction["model"] or current_model
                compaction["provider"] = current_provider
                compaction["line_no"] = line_no

            if obj_type == "session_meta":
                meta_id = payload.get("id")
                explicit_meta_id = meta_id.strip() if isinstance(meta_id, str) else ""
                if explicit_meta_id:
                    activity["has_explicit_session_id"] = True
                is_guardian_meta = _is_codex_guardian_session(payload)
                if is_guardian_meta:
                    is_review_session = True
                    activity["is_primary"] = False
                if not saw_session_meta:
                    saw_session_meta = True
                    # thread_spawn drives activity classification; any declared
                    # ancestry (thread_spawn parent, forked_from_id, top-level
                    # parent_thread_id) drives replay keying.
                    is_thread_spawn, subagent_parent_id = codex_fork_ancestry(payload)
                    is_subagent_file = is_thread_spawn
                    activity["is_primary"] = not is_subagent_file and not is_guardian_meta
                if explicit_meta_id:
                    session_id = explicit_meta_id      # current (last-seen) session id
                    if own_session_id is None:
                        own_session_id = session_id
                cwd = str(payload.get("cwd") or cwd)
                repo_url = str(((payload.get("git") or {}).get("repository_url")) or repo_url)
                if payload.get("model_provider"):
                    current_provider = str(payload.get("model_provider"))
                if not saw_turn_context:
                    # Issue #23 reported the selected model nested under
                    # base_instructions.provenance. Unconfirmed: no real log
                    # through Codex 0.147.0 carries that key, but the lookup is
                    # harmless and keeps the reporter's case covered.
                    base = payload.get("base_instructions") if isinstance(payload.get("base_instructions"), dict) else {}
                    provenance = base.get("provenance") if isinstance(base.get("provenance"), dict) else {}
                    if provenance.get("model"):
                        current_model = str(provenance.get("model"))
                        if first_model_seen is None:
                            first_model_seen = current_model
                            first_provider_seen = current_provider
                continue

            if obj_type == "turn_context":
                saw_turn_context = True
                if payload.get("model"):
                    current_model = str(payload.get("model"))
                    if first_model_seen is None:
                        first_model_seen = current_model
                        first_provider_seen = current_provider
                cwd = str(payload.get("cwd") or cwd)
                record_reasoning_turn(
                    activity,
                    turn_id=payload.get("turn_id"),
                    effort=payload.get("effort"),
                )
                continue

            if (
                not saw_turn_context
                and obj_type == "event_msg"
                and payload_type == "thread_settings_applied"
            ):
                # Newer Codex applies the thread settings before the first
                # turn_context; an authoritative early model source. Once a
                # turn_context exists it owns per-turn attribution.
                settings = payload.get("thread_settings") if isinstance(payload.get("thread_settings"), dict) else {}
                if settings.get("model"):
                    current_model = str(settings.get("model"))
                    if settings.get("model_provider_id"):
                        current_provider = str(settings.get("model_provider_id"))
                    if first_model_seen is None:
                        first_model_seen = current_model
                        first_provider_seen = current_provider
                continue

            if payload_type == "thread_name_updated":
                thread_name = _clean_display_name(payload.get("thread_name")) or thread_name
                continue

            if obj_type == "response_item" and payload_type in {
                "function_call",
                "custom_tool_call",
                "tool_search_call",
                "web_search_call",
            }:
                fixed_name = {
                    "tool_search_call": "tool_search",
                    "web_search_call": "web_search",
                }.get(str(payload_type))
                record_structured_tool_call(
                    activity,
                    call_id=payload.get("call_id") or payload.get("id"),
                    name=fixed_name or payload.get("name"),
                    specificity="top_level",
                )
            elif obj_type == "event_msg" and payload_type == "mcp_tool_call_end":
                record_structured_tool_call(
                    activity,
                    call_id=payload.get("call_id") or payload.get("id"),
                    name=canonical_mcp_tool_name(payload.get("invocation")),
                    specificity="mcp",
                )

            if (obj_type == "event_msg" and payload_type in {"task_started", "user_message"}) or (
                obj_type == "response_item" and payload_type == "message" and payload.get("role") == "user"
            ):
                # Where a turn's work began: task_started opens it, and the user
                # message (an event in some builds, a response item in others)
                # follows within milliseconds.
                prompts.append((None, _parse_iso_to_ms(obj.get("timestamp"))))
                continue

            if obj_type != "event_msg" or payload.get("type") != "token_count":
                continue

            timestamp_ms = _parse_iso_to_ms(obj.get("timestamp"))
            if timestamp_ms is None:
                continue

            info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
            usage = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
            if not usage:
                continue

            # Key fork replay segments to the parent session so the stable
            # event key collapses them against the parent file (shared with
            # CodexParser._parse_all; see CODEX_USAGE_COUNTING.md). The source-shape
            # skip fires only for rows without the cumulative state a key needs.
            key_session_id, replay_fallback = codex_replay_key_session_id(
                is_subagent_file or subagent_parent_id is not None,
                own_session_id,
                session_id,
                subagent_parent_id,
                saw_turn_context,
            )

            event_key = codex_token_event_key(key_session_id, info)
            if replay_fallback and event_key is None:
                continue
            if event_key and event_key in seen_event_keys:
                continue
            if event_key:
                seen_event_keys.add(event_key)

            input_total = int(usage.get("input_tokens", 0) or 0)
            cache_read = int(usage.get("cached_input_tokens", 0) or 0)
            output_tokens = int(usage.get("output_tokens", 0) or 0)
            reasoning_tokens = int(usage.get("reasoning_output_tokens", 0) or 0)
            input_tokens = max(0, input_total - cache_read)
            total_tokens = input_tokens + cache_read + output_tokens + reasoning_tokens
            if total_tokens == 0:
                continue

            turn_model = current_model or CODEX_DEFAULT_MODEL
            full_model_name = f"{current_provider}/{turn_model}" if current_provider else turn_model
            turn_index += 1
            turn = _build_turn(
                turn_index=turn_index,
                timestamp_ms=timestamp_ms,
                model=turn_model,
                tokens_in=input_tokens,
                tokens_cache=cache_read,
                tokens_out=output_tokens,
                tokens_reasoning=reasoning_tokens,
                # Reasoning output is reported separately and is not billed on
                # top of output_tokens, so it stays out of the bill.
                bill=_billing_record(
                    full_model_name,
                    "fresh-input",
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read=cache_read,
                ),
            )
            if current_model is None:
                # Placeholder, not an explicit gpt-5.3-codex selection — only
                # these rows may be backfilled to the file's first real model.
                turn["_model_placeholder"] = True
            # The window Codex itself ran this request against, kept beside the
            # usage it qualifies so the Report's context-use figure divides by a
            # recorded number rather than an advertised one. Private: stripped
            # from /api/session output with the other underscore fields.
            context_window = recorded_context_window(info.get("model_context_window"))
            if context_window is not None:
                turn["_context_window"] = context_window
            turn["_event_key"] = event_key or f"{session_path}:{line_no}"
            turns.append(turn)
            if association is not None:
                pending_speed.append((turn, str(line_no)))

    timings = association.resolve() if association is not None else {}
    for turn, identity in pending_speed:
        turn["_speed"] = timings[identity]

    added_compaction = False
    for compaction in compactions.uncarried():
        # No token_count billed this request (issue #222), so it is a turn of
        # its own, keyed like CodexParser's row so Overview and Sessions agree.
        record = compaction["record"]
        key_session_id, replay_fallback = compaction["key_scope"]
        event_key = codex_compaction_event_key(key_session_id, record)
        if replay_fallback and event_key is None:
            continue
        if event_key and event_key in seen_event_keys:
            continue
        if event_key:
            seen_event_keys.add(event_key)
        usage = record["usage"]
        cache_read = int(usage.get("cached_input_tokens", 0) or 0)
        input_tokens = max(0, int(usage.get("input_tokens", 0) or 0) - cache_read)
        output_tokens = int(usage.get("output_tokens", 0) or 0)
        reasoning_tokens = int(usage.get("reasoning_output_tokens", 0) or 0)
        if input_tokens + cache_read + output_tokens + reasoning_tokens == 0:
            continue
        turn_model = compaction["model"] or CODEX_DEFAULT_MODEL
        turn_index += 1
        turn = _build_turn(
            turn_index=turn_index,
            timestamp_ms=compaction["timestamp"],
            model=turn_model,
            tokens_in=input_tokens,
            tokens_cache=cache_read,
            tokens_out=output_tokens,
            tokens_reasoning=reasoning_tokens,
            bill=_billing_record(
                f"{compaction['provider']}/{turn_model}" if compaction["provider"] else turn_model,
                "fresh-input",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read=cache_read,
            ),
        )
        if compaction["model"] is None:
            turn["_model_placeholder"] = True
        turn["_event_key"] = event_key or f"{session_path}:{compaction['line_no']}"
        if association is not None:
            # Compaction is incomplete to the speed reader, never measured.
            turn["_speed"] = unmeasured(STATUS_INCOMPLETE)
        turns.append(turn)
        added_compaction = True
    if added_compaction:
        # Back to log order: the request sits where Codex wrote it.
        turns.sort(key=lambda t: t["timestamp_ms"])
        for index, turn in enumerate(turns, start=1):
            turn["turn_index"] = index

    if not turns and not activity["is_primary"]:
        return None
    _stamp_prompt_anchors(turns, prompts)

    if first_model_seen:
        # Turns written before the file's first model signal (a fork's replayed
        # parent prefix that outlives an unindexed parent, or old formats) would
        # otherwise bill under the placeholder default. Only flagged placeholder
        # turns move: an explicit CODEX_DEFAULT_MODEL selection is real data and
        # must survive even when the file switches models mid-stream.
        qualified = (
            f"{first_provider_seen}/{first_model_seen}" if first_provider_seen else first_model_seen
        )
        for turn in turns:
            if not turn.pop("_model_placeholder", False):
                continue
            turn["model"] = first_model_seen
            bill = turn.get("_bill")
            if isinstance(bill, dict):
                bill["model"] = qualified
                turn["cost"] = _turn_cost(bill)
    else:
        # No model signal anywhere in the file: label the turns explicitly
        # unknown (issue #23) instead of billing them under a default model that
        # never ran. Unknown models keep token counts but price to $0.
        for turn in turns:
            if not turn.pop("_model_placeholder", False):
                continue
            turn["model"] = "unknown"
            bill = turn.get("_bill")
            if isinstance(bill, dict):
                bill["model"] = "unknown"
                turn["cost"] = _turn_cost(bill)

    project = _project_from_repo_or_path(repo_url or None, cwd or None)
    raw = {
        "tool": "codex",
        "session_id": session_id,
        "display_name": thread_name or _fallback_display_name(session_id, project),
        "_display_name_explicit": bool(thread_name),
        "project": project,
        "is_review_session": is_review_session,
        "turns": turns,
        "_activity": activity,
    }
    if subagent_parent_id:
        # Lets the cross-session merge drop this file's replayed parent-prefix
        # turns when the parent session is present (fork files never merge with
        # the parent on their own). Set for any declared ancestry, not only
        # thread_spawn.
        raw["_subagent_parent_id"] = subagent_parent_id
    return raw


@_cached_session_aggregate()
def _load_codex_sessions(signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    transient_miss = False
    for path_str, mtime_ns, size in signature:
        try:
            raw = _parse_session_file(
                _parse_codex_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if raw and raw.get("turns"):
            raw = {key: value for key, value in raw.items() if key != "_activity"}
            grouped.setdefault(str(raw["session_id"]), []).append(
                ((path_str, mtime_ns, size), raw)
            )
    result = _drop_codex_subagent_replay_turns(
        _assemble_raw_sessions("codex", pricing_sig, grouped)
    )
    if transient_miss:
        raise _PartialSessionView(result)
    return result


def _codex_sessions() -> Dict[str, Dict[str, Any]]:
    return _apply_codex_title_map(_load_codex_sessions(_codex_file_signatures(), _pricing_signature()))


@_cached_session_aggregate()
def _load_codex_activity_records(
    signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()
) -> tuple[dict[str, Any], ...]:
    records: list[dict[str, Any]] = []
    transient_miss = False
    for path_str, mtime_ns, size in signature:
        try:
            raw = _parse_session_file(
                _parse_codex_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if not raw:
            continue
        records.append(
            {
                "session_id": str(raw.get("session_id") or Path(path_str).stem),
                "file_path": path_str,
                "missing": False,
                "activity": raw.get("_activity"),
            }
        )
    if transient_miss:
        raise _PartialSessionView(tuple(records))
    return tuple(records)


def _codex_session_parser_signature() -> dict[str, Any]:
    return {
        "parser": _session_file_parser_signature("_parse_codex_session_file"),
        "event_key": parser_code_signature(codex_token_event_key),
        "activity": parser_code_signature(build_activity_insights),
        "activity_schema": ACTIVITY_SCHEMA_VERSION,
        # Deliberately no pricing: see _SESSION_COST_BASIS.
        "cost_basis": _codex_cost_basis(),
    }


def get_codex_activity_insights() -> dict[str, Any]:
    # Ahead of _codex_file_signatures(): that walk is the expensive half of this
    # call, and a too-new database throws its result away.
    if persistent_usage_db_enabled():
        raise_if_usage_db_incompatible()
    signatures = _codex_file_signatures()
    pricing_sig = _pricing_signature()
    if not persistent_usage_db_enabled():
        return build_activity_insights(
            _load_codex_activity_records(signatures, pricing_sig)
        )

    store = UsageEntryStore()
    store.sync_session_files(
        "codex",
        signatures,
        parser=_codex_session_parser_signature(),
        parse_file_session=lambda file_sig: _parse_codex_session_file(
            *file_sig, pricing_sig
        ),
        signature_compatible=_codex_session_signature_compatible,
    )
    return build_activity_insights(store.query_session_activity_records("codex"))


def _claude_is_tool_result(message: Dict[str, Any]) -> bool:
    """A user-role message that only returns tool output, which is not a prompt."""
    content = message.get("content")
    if not isinstance(content, list) or not content:
        return False
    return all(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)


@_cached_session_parser()
def _parse_claude_session_file(path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()) -> Optional[Dict[str, Any]]:
    session_path = Path(path_str)
    if not session_path.exists():
        return None

    session_id = session_path.stem
    project = "unknown"
    custom_title = ""
    ai_title = ""
    agent_name = ""
    turns = []
    prompts: list[tuple[Any, Optional[int]]] = []
    # One assistant turn is rewritten once per streamed content block, every
    # write sharing the message id and carrying cumulative usage. Which write is
    # authoritative is claude_usage_supersedes' call, shared with
    # ClaudeParser._parse_all so the two cannot disagree; `message.role` says
    # nothing about whether more writes follow.
    best_turns_by_message_id: dict[str, tuple[int, tuple[int, int, int, int], Dict[str, Any]]] = {}

    try:
        handle = session_path.open("r", encoding="utf-8")
    except OSError as exc:
        # A file held without share-read (the client itself, AV, a search indexer)
        # raises PermissionError on Windows; drop this file rather than erroring
        # the whole tool's session view. Raised, not returned, so the failure is
        # not cached against a signature that will never change again.
        raise _SessionFileUnavailable(path_str) from exc
    with handle:
        for line in handle:
            try:
                obj = json.loads(line)
            except Exception:
                continue

            obj_type = obj.get("type")
            session_id = str(obj.get("sessionId") or session_id)
            if project == "unknown" and obj.get("cwd"):
                project = _project_from_repo_or_path(
                    None, _claude_worktree_repo_path(str(obj.get("cwd")))
                )

            if obj_type == "custom-title":
                custom_title = _clean_display_name(obj.get("customTitle")) or custom_title
                continue
            if obj_type == "ai-title":
                ai_title = _clean_display_name(obj.get("aiTitle")) or ai_title
                continue
            if obj_type == "agent-name":
                agent_name = _clean_display_name(obj.get("agentName")) or agent_name
                continue

            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            role = message.get("role")
            if obj_type == "user" and role == "user" and not _claude_is_tool_result(message):
                # A prompt, not a tool result (also role "user"): where the work of
                # the turn it starts began. Same stream key as the turns below.
                prompts.append((
                    str(obj.get("agentId") or "").strip() or "main",
                    _parse_iso_to_ms(obj.get("timestamp")),
                ))
                continue
            is_top_level_assistant = role is None and obj_type == "assistant"
            if role != "assistant" and not is_top_level_assistant:
                continue

            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            if not usage:
                continue

            message_id = str(message.get("id") or obj.get("uuid") or "")
            timestamp_ms = _parse_iso_to_ms(obj.get("timestamp"))
            if timestamp_ms is None:
                continue

            model = str(message.get("model") or "unknown")
            fresh_input = int(usage.get("input_tokens", usage.get("input", 0)) or 0)
            cache_read = int(usage.get("cache_read_input_tokens", usage.get("cache_read_tokens", 0)) or 0)
            cache_write = int(usage.get("cache_creation_input_tokens", usage.get("cache_write_tokens", 0)) or 0)
            input_tokens = fresh_input + cache_write
            output_tokens = int(usage.get("output_tokens", usage.get("output", 0)) or 0)
            total_tokens = input_tokens + cache_read + output_tokens
            if total_tokens == 0:
                continue

            # A write that cannot supersede this id's best is not worth pricing,
            # so bail before building the turn.
            buckets = (fresh_input, output_tokens, cache_read, cache_write)
            if message_id:
                best = best_turns_by_message_id.get(message_id)
                if best is not None and not claude_usage_supersedes(
                    total_tokens, buckets, best[0], best[1]
                ):
                    continue

            turn = _build_turn(
                turn_index=0,
                timestamp_ms=timestamp_ms,
                model=model,
                tokens_in=input_tokens,
                tokens_cache=cache_read,
                tokens_out=output_tokens,
                tokens_reasoning=0,
                bill=_billing_record(
                    model,
                    "input-plus-cache-write",
                    input_tokens=fresh_input,
                    output_tokens=output_tokens,
                    cache_read=cache_read,
                    cache_write=cache_write,
                ),
            )
            # Subagents log to subagents/agent-*.jsonl under the parent session id,
            # each row tagged with its agentId. They run concurrently with the main
            # agent, so each is timed as its own stream rather than interleaved
            # into one timeline. Top-level rows carry no agentId.
            turn["_stream_id"] = str(obj.get("agentId") or "").strip() or "main"
            if not message_id:
                turns.append(turn)
                continue

            best_turns_by_message_id[message_id] = (total_tokens, buckets, turn)

    turns.extend(turn for _, _, turn in best_turns_by_message_id.values())
    turns.sort(key=lambda item: int(item.get("timestamp_ms", 0) or 0))
    for turn_index, turn in enumerate(turns, start=1):
        turn["turn_index"] = turn_index

    if not turns:
        return None
    _stamp_prompt_anchors(turns, prompts)

    return {
        "tool": "claude",
        "session_id": session_id,
        "display_name": custom_title or ai_title or agent_name or _fallback_display_name(session_id, project),
        "project": project,
        "turns": turns,
    }


@_cached_session_aggregate()
def _load_claude_sessions(signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    transient_miss = False
    for path_str, mtime_ns, size in signature:
        try:
            raw = _parse_session_file(
                _parse_claude_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if raw:
            grouped.setdefault(str(raw["session_id"]), []).append(
                ((path_str, mtime_ns, size), raw)
            )
    sessions = _assemble_raw_sessions("claude", pricing_sig, grouped)
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _claude_sessions() -> Dict[str, Dict[str, Any]]:
    all_sigs: list[tuple[str, int, int]] = []
    for projects_dir in clientpaths.claude_project_dirs():
        all_sigs.extend(_iter_file_signatures(projects_dir))
    all_sigs.sort(key=lambda item: item[0])
    return _load_claude_sessions(tuple(all_sigs), _pricing_signature())


def _opencode_db_signature() -> tuple[tuple[str, int, int], ...]:
    db_path = clientpaths.opencode_db_path()
    if not db_path.exists():
        return ()
    signatures: list[tuple[str, int, int]] = []
    for candidate in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
        try:
            signatures.append(_file_signature(candidate))
        except OSError:
            continue
    return tuple(signatures)


@lru_cache(maxsize=8)
def _load_opencode_sessions(
    signature: tuple[tuple[str, int, int], ...],
    _pricing_sig: tuple = (),
) -> Dict[str, Dict[str, Any]]:
    """Every session in the database, unwindowed and cached on content alone.

    The window used to be part of this cache key, which meant the three periods a
    reader opens took three entries out of eight and a rate edit took all of them
    — a memo keyed on something the reader changes constantly is not much of a
    memo. Reading unwindowed costs about what the widest window cost anyway
    (windowing is a scan filter here, not an index seek), and ``_summarize_session``
    already clips turns to the window it is asked for, which is how every
    store-backed tool has always worked.

    Loading everything is also what makes the boundary events unnecessary: the
    event just outside a window is now simply one of the turns in hand.
    """
    if not signature:
        return {}
    db_path = Path(signature[0][0])
    if not db_path.exists():
        return {}

    try:
        return _load_opencode_sessions_scalar(db_path)
    except sqlite3.Error:
        return _load_opencode_sessions_raw_json(db_path)


def _opencode_window_clause(since_ms: Optional[int], until_ms: Optional[int]) -> tuple[str, list[int]]:
    where: list[str] = []
    args: list[int] = []
    if since_ms is not None:
        where.append("m.time_created >= ?")
        args.append(int(since_ms))
    if until_ms is not None:
        where.append("m.time_created < ?")
        args.append(int(until_ms))
    return (" WHERE " + " AND ".join(where)) if where else "", args


def _opencode_and_clause(window_clause: str, clause: str) -> str:
    """AND a predicate onto the window's WHERE (or start one when unwindowed)."""
    if not clause:
        return window_clause
    return f"{window_clause} AND {clause}" if window_clause else f" WHERE {clause}"


def _opencode_session_table(conn: sqlite3.Connection, message_table: str) -> str:
    """The session table matching the resolved message table.

    ``session_v2`` is joined only while v2 is the active message table: in
    the pre-switch state the legacy ``session`` rows are the ones the
    messages reference, and joining an empty (or stale) ``session_v2`` would
    blank the titles/directories. ``session_v2`` stays the fallback for a v2
    database with no legacy ``session`` table left.
    """
    if message_table == "session_message" and _sqlite_table_exists(conn, "session_v2"):
        return "session_v2"
    if _sqlite_table_exists(conn, "session"):
        return "session"
    return "session_v2" if _sqlite_table_exists(conn, "session_v2") else "session"


def _opencode_role_clause(message_table: str) -> str:
    """SQL predicate keeping assistant rows on the JSON1 (scalar) path.

    Both branches require valid JSON: the SELECTs ``json_extract`` every row
    that passes, and one malformed payload would otherwise raise "malformed
    JSON" and push the whole database through the raw fallback. The raw loader
    has its own JSON-free type clause.
    """
    if message_table == "session_message":
        return "json_valid(m.data) AND m.type = 'assistant'"
    return "json_valid(m.data) AND json_extract(m.data, '$.role') = 'assistant'"


def _opencode_role_expr(message_table: str) -> str:
    """The row's role as a SELECT column, from where each table keeps it."""
    if message_table == "session_message":
        return "m.type"
    return "json_extract(m.data, '$.role')"


def _opencode_turn_or_prompt_clause(message_table: str) -> str:
    """Assistant rows (the turns) and user rows (the prompts), in one pass.

    Reading the prompts in a second query decoded every message row's JSON a
    second time on each load, which on a 1 GB OpenCode database cost 0.2 s a
    load. Same valid-JSON guard as _opencode_role_clause.
    """
    return f"json_valid(m.data) AND {_opencode_role_expr(message_table)} IN ('assistant', 'user')"


# Flat (v1) field first, then nested (v2), with '' treated as missing: matches
# ``_opencode_model_identity`` for every shape either schema writes (both
# fields are always strings, so the helper's extra falsy cases cannot occur).
_OPENCODE_MODEL_EXPR = (
    "COALESCE(NULLIF(json_extract(m.data, '$.modelID'), ''), json_extract(m.data, '$.model.id'))"
)
_OPENCODE_PROVIDER_EXPR = (
    "COALESCE(NULLIF(json_extract(m.data, '$.providerID'), ''), json_extract(m.data, '$.model.providerID'))"
)


def _boundary_edge_clauses(before: bool, extra_clause: str) -> list[str]:
    """Rows on the far side of a window edge, before any role filtering."""
    clauses = [f"m.time_created {'<' if before else '>='} ?"]
    if extra_clause:
        clauses.append(extra_clause)
    return clauses


def _sql_boundary_event_ms(
    conn: sqlite3.Connection,
    bound_ms: Optional[int],
    *,
    before: bool,
    extra_clause: str = "",
    message_table: str = "message",
) -> Dict[str, int]:
    """Nearest assistant event per session on the far side of a window edge.

    For a caller that windows in SQL: a session continuing across an edge would
    otherwise lose the stretch spanning it, because the first in-window event
    looks like the start of its stream and the last one like the end. Only the
    nearest event outside matters — anything further away yields the same capped
    interval, whose clipped part is identical either way.

    The dashboard's read path no longer asks these loaders for a window (see
    :func:`_load_opencode_sessions`), so nothing there needs a boundary event:
    the row outside a window is simply another turn in hand. This stays for
    callers that do pass one.

    ``message_table`` defaults to the legacy table so Mimo keeps today's
    behavior; the OpenCode loader passes the table its database actually has.
    """
    if bound_ms is None:
        return {}
    clauses = _boundary_edge_clauses(before, extra_clause)
    clauses.append(_opencode_role_clause(message_table))
    try:
        rows = conn.execute(
            f"""
            SELECT m.session_id, {'MAX' if before else 'MIN'}(m.time_created)
            FROM {message_table} m
            WHERE {' AND '.join(clauses)}
            GROUP BY m.session_id
            """,
            [int(bound_ms)],
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(row[0]): int(row[1]) for row in rows if row[0] is not None and row[1] is not None}


def _raw_boundary_event_ms(
    conn: sqlite3.Connection,
    bound_ms: Optional[int],
    session_ids: Iterable[str],
    *,
    before: bool,
    extra_clause: str = "",
    exclude_ids: Collection[str] = (),
    message_table: str = "message",
    prompts_out: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """The same lookup for loaders that cannot filter roles in SQL.

    Without JSON1 the role is only readable after parsing, so walk outwards from
    the edge and stop at each session's first assistant row. Taking the nearest
    row of any role would turn a user message just outside the window into a
    token event that never happened, inventing activity the scalar loader
    correctly reports as none. Rows the caller excludes are skipped the same way,
    for the same reason: their ids come from a list this path cannot expand in
    SQL either.

    The v2 ``session_message`` table carries the role as a plain ``type``
    column, so there the predicate stays in SQL and no Python role check is
    needed. ``message_table`` defaults to the legacy table for Mimo.
    """
    pending = {str(session_id) for session_id in session_ids}
    if bound_ms is None or not pending:
        return {}
    excluded = set(exclude_ids)
    clauses = _boundary_edge_clauses(before, extra_clause)
    is_v2 = message_table == "session_message"
    if is_v2:
        clauses.append("m.type = 'assistant'")
    try:
        cursor = conn.execute(
            f"""
            SELECT m.session_id, m.time_created, m.data, m.id
            FROM {message_table} m
            WHERE {' AND '.join(clauses)}
            ORDER BY m.time_created {'DESC' if before else 'ASC'}
            """,
            [int(bound_ms)],
        )
    except sqlite3.Error:
        return {}
    found: Dict[str, int] = {}
    try:
        for session_id, created_ms, data_json, message_id in cursor:
            key = str(session_id)
            if key not in pending or created_ms is None:
                continue
            if excluded and str(message_id) in excluded:
                continue
            if not is_v2:
                try:
                    data = json.loads(data_json)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                role = data.get("role")
                if role != "assistant":
                    # The nearest user row passed on the way out is the prompt
                    # of the window's first turn (the legacy table only; v2
                    # reads its prompts unwindowed in SQL).
                    if role == "user" and prompts_out is not None:
                        prompts_out.setdefault(key, int(created_ms))
                    continue
            found[key] = int(created_ms)
            pending.discard(key)
            if not pending:
                break
    except sqlite3.Error:
        return found
    return found


def _attach_window_context(
    conn: sqlite3.Connection,
    sessions: Dict[str, Dict[str, Any]],
    since_ms: Optional[int],
    until_ms: Optional[int],
    *,
    role_filtered: bool,
    extra_clause: str = "",
    exclude_ids: Collection[str] = (),
    message_table: str = "message",
    prompts_out: Optional[Dict[str, int]] = None,
) -> None:
    """Hand the summarizer the events just outside the window it asked for.

    ``prompts_out`` (raw path only) also collects each session's nearest user
    row before the window: the windowed query never returns it, and without
    JSON1 it is only found by the same walk.
    """
    for key, bound_ms, before in (
        ("_prior_event_ms", since_ms, True),
        ("_next_event_ms", until_ms, False),
    ):
        if role_filtered:
            boundary = _sql_boundary_event_ms(
                conn,
                bound_ms,
                before=before,
                extra_clause=extra_clause,
                message_table=message_table,
            )
        else:
            boundary = _raw_boundary_event_ms(
                conn,
                bound_ms,
                sessions.keys(),
                before=before,
                extra_clause=extra_clause,
                exclude_ids=exclude_ids,
                message_table=message_table,
                prompts_out=prompts_out if before else None,
            )
        for session_id, session in sessions.items():
            event_ms = boundary.get(str(session_id))
            if event_ms is not None:
                session[key] = event_ms


def _opencode_project_path(directory: Any, worktree: Any, cwd: Any = "", root: Any = "") -> str:
    project_path = str(worktree or "")
    if not project_path or project_path == "/":
        project_path = str(directory or "")
    if not project_path or project_path == "/":
        project_path = str(cwd or root or "")
    return project_path


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        cur = conn.cursor()
        cur.execute(f"PRAGMA table_info({table})")
        return {str(row[1]) for row in cur.fetchall()}
    except sqlite3.Error:
        return set()


def _sqlite_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
        return cur.fetchone() is not None
    except sqlite3.Error:
        return False


def _mimo_imported_message_ids(conn: sqlite3.Connection) -> set[str]:
    """The same exclusion as the clause below, resolved without JSON1.

    The raw-JSON loaders exist because SQLite may have no JSON functions at all,
    so the fallback cannot reach for json_each to expand these id lists — it
    reads them whole and parses them here.
    """
    ids: set[str] = set()
    for table in ("external_import", "claude_import"):
        if not _sqlite_table_exists(conn, table):
            continue
        try:
            rows = conn.execute(
                f"SELECT message_ids FROM {table} WHERE message_ids IS NOT NULL"
            ).fetchall()
        except sqlite3.Error:
            continue
        for (blob,) in rows:
            try:
                parsed = json.loads(blob)
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, list):
                ids.update(str(value) for value in parsed)
    return ids


def _mimo_import_exclusion_clause(conn: sqlite3.Connection) -> str:
    clauses: list[str] = []
    for table in ("external_import", "claude_import"):
        if not _sqlite_table_exists(conn, table):
            continue
        clauses.append(
            f"""
            m.id NOT IN (
                SELECT value
                FROM {table}, json_each({table}.message_ids)
                WHERE {table}.message_ids IS NOT NULL
            )
            """
        )
    return " AND ".join(clauses)


def _append_opencode_turn(
    sessions: Dict[str, Dict[str, Any]],
    turn_index_by_session: Dict[str, int],
    *,
    tool: str = "opencode",
    session_id: Any,
    directory: Any,
    worktree: Any,
    created_ms: Any,
    model: Any,
    provider: Any,
    fresh_input: Any,
    cache_write: Any,
    cache_read: Any,
    output_tokens: Any,
    reasoning_tokens: Any,
    cwd: Any = "",
    root: Any = "",
    title: Any = "",
    slug: Any = "",
    recorded_cost: Any = None,
    billing_rule: str = "input-plus-cache-write",
    speed: Optional[dict] = None,
    message_id: Any = None,
    completed_ms: Any = None,
) -> None:
    fresh_input = int(fresh_input or 0)
    cache_write = int(cache_write or 0)
    cache_read = int(cache_read or 0)
    output_tokens = int(output_tokens or 0)
    reasoning_tokens = int(reasoning_tokens or 0)
    input_tokens = fresh_input + cache_write
    total_tokens = input_tokens + cache_read + output_tokens + reasoning_tokens
    if total_tokens == 0:
        return

    model = str(model or "unknown")
    provider = str(provider or "")
    full_model_name = f"{provider}/{model}" if provider else model
    try:
        data_cost = float(recorded_cost or 0.0)
    except (TypeError, ValueError):
        data_cost = 0.0
    bill = _billing_record(
        full_model_name,
        billing_rule,
        input_tokens=fresh_input,
        output_tokens=output_tokens,
        cache_read=cache_read,
        cache_write=cache_write,
        fixed_cost=data_cost if data_cost > 0 else None,
    )
    project_path = _opencode_project_path(directory, worktree, cwd, root)
    sid = str(session_id)
    project = _project_from_repo_or_path(None, project_path or None)
    display_name = _clean_display_name(title) or _clean_display_name(slug) or _fallback_display_name(sid, project)

    raw = sessions.setdefault(
        sid,
        {
            "tool": tool,
            "session_id": sid,
            "display_name": display_name,
            "project": project,
            "turns": [],
        },
    )
    if raw.get("project") == "unknown":
        raw["project"] = _project_from_repo_or_path(None, project_path or None)
    if not raw.get("display_name"):
        raw["display_name"] = display_name

    turn_index = turn_index_by_session.get(sid, 0) + 1
    turn_index_by_session[sid] = turn_index
    raw["turns"].append(
        _build_turn(
            turn_index=turn_index,
            timestamp_ms=int(created_ms or 0),
            model=model,
            tokens_in=input_tokens,
            tokens_cache=cache_read,
            tokens_out=output_tokens,
            tokens_reasoning=reasoning_tokens,
            bill=bill,
        )
    )

    if message_id is not None:
        raw["turns"][-1]["_event_key"] = str(message_id)
    if speed is not None:
        raw["turns"][-1]["_speed"] = speed
    # The row is stamped when the message was created; time.completed is when
    # its work finished, which is the instant active time measures to.
    done_ms = _to_int(completed_ms)
    if done_ms > int(created_ms or 0):
        raw["turns"][-1]["_done_ms"] = done_ms


_OPENCODE_PROMPT_ID_CHUNK = 500


def _opencode_prompt_times(
    conn: sqlite3.Connection,
    message_table: str,
    *,
    json_ok: bool,
    session_ids: Iterable[Any],
    until_ms: Optional[int] = None,
    extra_clause: str = "",
) -> Optional[Dict[str, list[int]]]:
    """User-message creation times for the loaded sessions, or None when SQL cannot pick them.

    The v2 table keeps the role in a plain column; the legacy table needs JSON1,
    so the raw loader (which exists for builds without it) collects them from
    the rows it already decodes instead.

    Only the sessions the window loaded are read, and only up to the window's
    end: _stamp_prompt_anchors takes a prompt only when it precedes a turn, and
    every loaded turn is before ``until_ms``. Unscoped, this query decoded every
    message row in the database on each load (0.2 s per call on a 1 GB OpenCode
    database, three calls per /api/active-time).
    """
    if message_table == "session_message":
        clause = "m.type = 'user'"
    elif json_ok:
        clause = "json_valid(m.data) AND json_extract(m.data, '$.role') = 'user'"
    else:
        return None
    if extra_clause:
        clause = f"{clause} AND {extra_clause}"
    bound_args: list[int] = []
    if until_ms is not None:
        clause = f"{clause} AND m.time_created < ?"
        bound_args.append(int(until_ms))
    ids = sorted({str(session_id) for session_id in session_ids})
    times: Dict[str, list[int]] = {}
    for start in range(0, len(ids), _OPENCODE_PROMPT_ID_CHUNK):
        chunk = ids[start : start + _OPENCODE_PROMPT_ID_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        for session_id, created_ms in conn.execute(
            f"SELECT m.session_id, m.time_created FROM {message_table} m "
            f"WHERE m.session_id IN ({placeholders}) AND {clause}",
            [*chunk, *bound_args],
        ):
            if created_ms:
                times.setdefault(str(session_id), []).append(int(created_ms))
    return times


def _stamp_opencode_prompts(
    sessions: Dict[str, Dict[str, Any]], prompt_times: Dict[str, list[int]]
) -> None:
    for session_id, raw in sessions.items():
        times = prompt_times.get(str(session_id))
        if times:
            _stamp_prompt_anchors(raw["turns"], [(None, ms) for ms in times])


def _load_opencode_sessions_scalar(
    db_path: Path,
    *,
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
    tool: str = "opencode",
    use_recorded_cost: bool = True,
    billing_rule: str = "input-plus-cache-write",
) -> Dict[str, Dict[str, Any]]:
    window_clause, args = _opencode_window_clause(since_ms, until_ms)

    sessions: Dict[str, Dict[str, Any]] = {}
    conn = connect_sqlite_readonly(db_path)
    try:
        message_table = _opencode_message_table(conn)
        session_table = _opencode_session_table(conn, message_table)
        where_clause = _opencode_and_clause(
            window_clause, _opencode_turn_or_prompt_clause(message_table)
        )

        session_cols = _sqlite_columns(conn, session_table)
        title_expr = "COALESCE(s.title, '')" if "title" in session_cols else "''"
        slug_expr = "COALESCE(s.slug, '')" if "slug" in session_cols else "''"
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT
              {_opencode_role_expr(message_table)},
              m.id,
              COALESCE(s.id, m.session_id),
              COALESCE(s.directory, ''),
              {title_expr},
              {slug_expr},
              COALESCE(p.worktree, ''),
              m.time_created,
              json_extract(m.data, '$.tokens.input'),
              json_extract(m.data, '$.tokens.cache.write'),
              json_extract(m.data, '$.tokens.cache.read'),
              json_extract(m.data, '$.tokens.output'),
              json_extract(m.data, '$.tokens.reasoning'),
              {_OPENCODE_MODEL_EXPR},
              {_OPENCODE_PROVIDER_EXPR},
              json_extract(m.data, '$.path.cwd'),
              json_extract(m.data, '$.path.root'),
              json_extract(m.data, '$.cost'),
              {"json_extract(m.data, '$.time.created')" if timing_enabled() else 'NULL'},
              json_extract(m.data, '$.time.completed'),
              {"json_extract(m.data, '$.error')" if timing_enabled() else 'NULL'},
              {"json_extract(m.data, '$.finish')" if timing_enabled() else 'NULL'}
            FROM {message_table} m
            LEFT JOIN {session_table} s ON m.session_id = s.id
            LEFT JOIN project p ON s.project_id = p.id
            {where_clause}
            ORDER BY m.time_created ASC
            """,
            args,
        )
        # LEFT JOIN is deliberate: a message whose session row was deleted must
        # still produce a turn (the token parser bills it — parity, rule 3 of
        # docs/local/20260825_sessions_logging_harness/SPEC_kilocode.md).
        turn_index_by_session: Dict[str, int] = {}
        prompt_times: Dict[str, list[int]] = {}
        for (
            role,
            message_id,
            session_id,
            directory,
            title,
            slug,
            worktree,
            created_ms,
            fresh_input,
            cache_write,
            cache_read,
            output_tokens,
            reasoning_tokens,
            model,
            provider,
            cwd,
            root,
            recorded_cost,
            request_created, request_completed, request_error, request_finish,
        ) in cur.fetchall():
            if role == "user":
                if created_ms:
                    prompt_times.setdefault(str(session_id), []).append(int(created_ms))
                continue
            _append_opencode_turn(
                sessions,
                turn_index_by_session,
                tool=tool,
                session_id=session_id,
                message_id=message_id,
                directory=directory,
                worktree=worktree,
                created_ms=created_ms,
                model=model,
                provider=provider,
                fresh_input=fresh_input,
                cache_write=cache_write,
                cache_read=cache_read,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning_tokens,
                cwd=cwd,
                root=root,
                title=title,
                slug=slug,
                speed=request_window_timing(output_tokens, reasoning_tokens, request_created, request_completed, request_error, request_finish) if timing_enabled() else None,
                recorded_cost=recorded_cost if use_recorded_cost else None,
                billing_rule=billing_rule,
                completed_ms=request_completed,
            )
        if since_ms is not None:
            # A windowed read has the prompts inside the window from the pass
            # above; the one that started a session's first in-window turn can
            # sit before it. Dashboard reads are unwindowed and skip this.
            earlier = _opencode_prompt_times(
                conn, message_table, json_ok=True, session_ids=sessions, until_ms=since_ms
            )
            for session_id, times in (earlier or {}).items():
                prompt_times.setdefault(session_id, []).extend(times)
        _stamp_opencode_prompts(sessions, prompt_times)
        _attach_window_context(
            conn, sessions, since_ms, until_ms, role_filtered=True, message_table=message_table
        )
    finally:
        conn.close()

    return sessions


def _load_opencode_sessions_raw_json(
    db_path: Path,
    *,
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
    tool: str = "opencode",
    use_recorded_cost: bool = True,
    billing_rule: str = "input-plus-cache-write",
) -> Dict[str, Dict[str, Any]]:
    window_clause, args = _opencode_window_clause(since_ms, until_ms)

    sessions: Dict[str, Dict[str, Any]] = {}
    conn = connect_sqlite_readonly(db_path)
    try:
        message_table = _opencode_message_table(conn)
        session_table = _opencode_session_table(conn, message_table)
        is_v2 = message_table == "session_message"
        # v2 keeps the role in a plain column, so this loader can still filter
        # in SQL without reaching for JSON functions (which it exists precisely
        # because the SQLite build may not have).
        type_clause = "m.type = 'assistant'" if is_v2 else ""
        where_clause = _opencode_and_clause(window_clause, type_clause)

        session_cols = _sqlite_columns(conn, session_table)
        title_expr = "COALESCE(s.title, '')" if "title" in session_cols else "''"
        slug_expr = "COALESCE(s.slug, '')" if "slug" in session_cols else "''"
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT
              m.id,
              COALESCE(s.id, m.session_id),
              COALESCE(s.directory, ''),
              {title_expr},
              {slug_expr},
              COALESCE(p.worktree, ''),
              m.time_created,
              m.data
            FROM {message_table} m
            LEFT JOIN {session_table} s ON m.session_id = s.id
            LEFT JOIN project p ON s.project_id = p.id
            {where_clause}
            ORDER BY m.time_created ASC
            """,
            args,
        )
        turn_index_by_session: Dict[str, int] = {}
        # The legacy table is read unfiltered here, so its user rows arrive in
        # this same pass; v2 filters to assistant rows and asks separately once
        # the pass has said which sessions the window holds.
        prompt_times: Dict[str, list[int]] = {}
        for message_id, session_id, directory, title, slug, worktree, created_ms, data_json in cur.fetchall():
            try:
                data = json.loads(data_json)
            except Exception:
                continue
            # Valid JSON is not necessarily an object; anything else has
            # nothing to bill and must not raise out of the loader.
            if not isinstance(data, dict):
                continue

            if not is_v2 and data.get("role") == "user":
                if created_ms:
                    prompt_times.setdefault(str(session_id), []).append(int(created_ms))
                continue
            if not is_v2 and data.get("role") != "assistant":
                continue

            tokens = data.get("tokens")
            if not isinstance(tokens, dict):
                continue

            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            path_info = data.get("path") if isinstance(data.get("path"), dict) else {}
            model, provider = _opencode_model_identity(data)
            _append_opencode_turn(
                sessions,
                turn_index_by_session,
                tool=tool,
                session_id=session_id,
                message_id=message_id,
                directory=directory,
                worktree=worktree,
                created_ms=created_ms,
                model=model,
                provider=provider,
                fresh_input=tokens.get("input", 0),
                cache_write=cache.get("write", 0),
                cache_read=cache.get("read", 0),
                output_tokens=tokens.get("output", 0),
                reasoning_tokens=tokens.get("reasoning", 0),
                cwd=path_info.get("cwd"),
                root=path_info.get("root"),
                title=title,
                slug=slug,
                speed=native_message_timing(data) if timing_enabled() else None,
                recorded_cost=data.get("cost") if use_recorded_cost else None,
                billing_rule=billing_rule,
                completed_ms=(data.get("time") or {}).get("completed")
                if isinstance(data.get("time"), dict)
                else None,
            )
        v2_prompts = _opencode_prompt_times(
            conn, message_table, json_ok=False, session_ids=sessions, until_ms=until_ms
        )
        for session_id, times in (v2_prompts or {}).items():
            prompt_times.setdefault(session_id, []).extend(times)
        edge_prompts: Dict[str, int] = {}
        _attach_window_context(
            conn,
            sessions,
            since_ms,
            until_ms,
            role_filtered=False,
            message_table=message_table,
            prompts_out=edge_prompts,
        )
        for session_id, prompt_ms in edge_prompts.items():
            prompt_times.setdefault(session_id, []).append(prompt_ms)
        _stamp_opencode_prompts(sessions, prompt_times)
    finally:
        conn.close()

    return sessions


def _opencode_sessions() -> Dict[str, Dict[str, Any]]:
    signature = _opencode_db_signature()
    if not signature:
        return {}
    return _load_opencode_sessions(signature, _pricing_signature())


def _pi_session_roots() -> list[Path]:
    return clientpaths.pi_agent_search_dirs()


def _pi_session_signatures() -> tuple[tuple[str, int, int], ...]:
    signatures: list[tuple[str, int, int]] = []
    for root in _pi_session_roots():
        if root.is_file() and root.suffix == ".jsonl":
            try:
                signatures.append(_file_signature(root))
            except OSError:
                continue
        else:
            signatures.extend(_iter_file_signatures(root))
    signatures.sort(key=lambda item: item[0])
    return tuple(signatures)


def _pi_session_id_from_path(path: Path) -> str:
    return pi_forks.session_id_from_path(str(path))


def _parse_pi_family_session_file(
    path_str: str,
    _mtime_ns: int,
    _size: int,
    _pricing_sig: tuple = (),
    *,
    tool: str,
    use_recorded_cost: bool,
    title_row: str,
    split_model_change: bool,
) -> Optional[Dict[str, Any]]:
    """Shared core for the pi_agent and omp session files (one JSONL format).

    ``title_row`` selects the display-name row: pi reads
    ``type:"session_info"`` / ``name``, omp reads ``type:"title"`` / ``title``
    (still accepting a pi-style ``session_info`` row). ``split_model_change``
    applies omp's O3 split of a provider-qualified ``model`` field; pi's
    bare-``modelId`` path stays verbatim. ``use_recorded_cost`` keeps pi's
    "recorded cost wins" semantics; omp prices from the pricing DB (O6).
    """
    session_path = Path(path_str)
    if not session_path.exists():
        return None

    session_id = _pi_session_id_from_path(session_path)
    cwd = ""
    session_name = ""
    first_user_preview = ""
    current_model = ""
    current_provider = ""
    turns: list[Dict[str, Any]] = []
    prompts: list[tuple[Any, Optional[int]]] = []
    call_starts: list[tuple[Dict[str, Any], int]] = []
    seen_ids: set[str] = set()
    turn_index = 0

    try:
        handle = session_path.open("r", encoding="utf-8")
    except OSError as exc:
        # A file held without share-read (the client itself, AV, a search indexer)
        # raises PermissionError on Windows; drop this file rather than erroring
        # the whole tool's session view. Raised, not returned, so the failure is
        # not cached against a signature that will never change again.
        raise _SessionFileUnavailable(path_str) from exc
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            obj_type = obj.get("type")
            if obj_type == "session":
                session_id = str(obj.get("id") or session_id)
                cwd = str(obj.get("cwd") or cwd)
                continue
            if obj_type == "session_info":
                session_name = _clean_display_name(obj.get("name")) or session_name
                cwd = str(obj.get("cwd") or cwd)
                continue
            if title_row != "session_info" and obj_type == title_row:
                session_name = _clean_display_name(obj.get(title_row)) or session_name
                continue
            if obj_type == "model_change":
                if split_model_change:
                    # O3: omp writes a provider-qualified model ("provider/model")
                    # where pi writes a bare modelId; split only that form so the
                    # pricing lookup sees the bare model id.
                    model_id = obj.get("modelId")
                    raw_model = obj.get("model")
                    if isinstance(raw_model, str) and raw_model and "/" in raw_model and not model_id:
                        prefix, _, suffix = raw_model.partition("/")
                        current_provider = str(obj.get("provider") or prefix or current_provider)
                        current_model = suffix or current_model
                    else:
                        current_provider = str(obj.get("provider") or current_provider)
                        if isinstance(model_id, str) and model_id:
                            current_model = model_id
                        elif isinstance(raw_model, str) and raw_model:
                            current_model = raw_model
                else:
                    current_provider = str(obj.get("provider") or current_provider)
                    current_model = str(obj.get("modelId") or current_model)
                continue
            if obj_type != "message":
                continue

            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            if message.get("role") == "user":
                if not first_user_preview:
                    first_user_preview = _message_text_preview(message)
                # The envelope stamp, the same clock the assistant turns use.
                prompts.append((None, _parse_iso_to_ms(obj.get("timestamp"))))
                continue
            if message.get("role") != "assistant":
                continue
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            if not usage:
                continue

            entry_id = str(obj.get("id") or "")
            if entry_id and entry_id in seen_ids:
                continue
            if entry_id:
                seen_ids.add(entry_id)

            timestamp_ms = _parse_iso_to_ms(obj.get("timestamp"))
            if timestamp_ms is None:
                continue

            model = str(message.get("model") or current_model or "unknown")
            provider = str(message.get("provider") or current_provider or "")
            fresh_input = _to_int(usage.get("input"))
            output_tokens = _to_int(usage.get("output"))
            cache_read = _to_int(usage.get("cacheRead"))
            cache_write = _to_int(usage.get("cacheWrite"))
            total_tokens = _to_int(usage.get("totalTokens"))
            if fresh_input == 0 and output_tokens == 0 and cache_read == 0 and cache_write == 0 and total_tokens > 0:
                output_tokens = total_tokens
            if fresh_input == 0 and output_tokens == 0 and cache_read == 0 and cache_write == 0:
                continue

            cost_obj = usage.get("cost") if isinstance(usage.get("cost"), dict) else {}
            try:
                cost_total = float(cost_obj.get("total") or 0.0)
            except Exception:
                cost_total = 0.0
            full_model_name = f"{provider}/{model}" if provider else model
            bill = _billing_record(
                full_model_name,
                "split-cache-write",
                input_tokens=fresh_input,
                output_tokens=output_tokens,
                cache_read=cache_read,
                cache_write=cache_write,
                fixed_cost=(cost_total if cost_total > 0 else None) if use_recorded_cost else None,
            )
            turn_index += 1
            turn = _build_turn(
                turn_index=turn_index,
                timestamp_ms=timestamp_ms,
                model=model,
                tokens_in=fresh_input + cache_write,
                tokens_cache=cache_read,
                tokens_out=output_tokens,
                tokens_reasoning=0,
                bill=bill,
            )
            # omp: a resume continuation re-logs rows into a second file under
            # the same session UUID with the same outer id; the cross-file
            # merge collapses by that id (Reconciliation rule 4). Pi carries
            # corroborated event identities for its fork-family assembly pass.
            if entry_id and tool == "omp":
                turn["_event_key"] = f"omp:{session_id}:{entry_id}"
                # Same record, so no association is inferred. pi_agent shares this
                # parser but writes no duration, and inherits nothing.
                if timing_enabled():
                    turn["_speed"] = omp_message_timing(message)
            elif tool == "omp":
                # Same accounting record; reuse the primary deterministic key for
                # legacy records without an outer ID, never timestamp matching.
                turn['_event_key'] = _entry_key(dict(source=tool,model=model,provider=provider,
                    timestamp=timestamp_ms,input=fresh_input,output=output_tokens,
                    cacheRead=cache_read,cacheWrite=cache_write,reasoning=0))
                if timing_enabled():
                    turn['_speed'] = omp_message_timing(message)
            elif tool == "pi_agent":
                turn["_event_key"] = pi_forks.event_identity(obj)
            # The entry is stamped when the finished message was appended; the
            # message's own timestamp is when the call started. Kept aside as the
            # fallback anchor for a turn no user message preceded (a session
            # opened by an injected custom_message, for one).
            call_start_ms = _to_int(message.get("timestamp"))
            if 0 < call_start_ms < timestamp_ms:
                call_starts.append((turn, call_start_ms))
            turns.append(turn)

    if not turns:
        return None
    _stamp_prompt_anchors(turns, prompts)
    for turn, call_start_ms in call_starts:
        turn.setdefault("_prompt_ms", call_start_ms)

    project = _project_from_repo_or_path(None, cwd or None)
    return {
        "tool": tool,
        "session_id": session_id,
        "display_name": session_name or first_user_preview or _fallback_display_name(session_id, project),
        "project": project,
        "turns": turns,
    }


@_cached_session_parser()
def _parse_pi_session_file(path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()) -> Optional[Dict[str, Any]]:
    return _parse_pi_family_session_file(
        path_str, _mtime_ns, _size, _pricing_sig,
        tool="pi_agent",
        use_recorded_cost=True,
        title_row="session_info",
        split_model_change=False,
    )


@_cached_session_parser()
def _parse_omp_session_file(path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()) -> Optional[Dict[str, Any]]:
    return _parse_pi_family_session_file(
        path_str, _mtime_ns, _size, _pricing_sig,
        tool="omp",
        use_recorded_cost=False,
        title_row="title",
        split_model_change=True,
    )


@_cached_session_aggregate()
def _load_pi_sessions(
    signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = (), ancestry: tuple = (),
) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    previous = {path: {"session_id": sid, "parent_id": parent} for path, sid, parent in ancestry}
    contexts = pi_forks.fork_contexts(signature, previous)
    families = {}
    first_path = {}
    transient_miss = False
    for path_str, mtime_ns, size in signature:
        try:
            raw = _parse_session_file(
                _parse_pi_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if not raw:
            continue
        families[str(raw["session_id"])] = contexts[path_str]
        sid = str(raw["session_id"])
        first_path[sid] = min(first_path.get(sid, path_str), path_str)
        grouped.setdefault(str(raw["session_id"]), []).append(
            ((path_str, mtime_ns, size), raw)
        )
    sessions = _assemble_raw_sessions("pi_agent", pricing_sig, grouped)
    # Parents own copied events before descendants. When a parent is absent,
    # the shallowest surviving fork (then file path) retains one copy, matching
    # the live parser and usage store, including the recorded billing. Resolve
    # the whole family before filtering dates, and never mutate cached raws.
    seen = set()
    result = {}
    for sid in sorted(sessions, key=lambda sid: (families[sid]["dedup_priority"], first_path[sid])):
        raw = sessions[sid]
        turns = []
        for turn in raw["turns"]:
            key = pi_forks.event_key(families[sid]["family"], str(turn.get("_event_key") or ""))
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            turns.append(turn)
        if turns:
            result[sid] = {**raw, "turns": turns}
    sessions = result
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _pi_sessions() -> Dict[str, Dict[str, Any]]:
    ancestry = ()
    if persistent_usage_db_enabled():
        try:
            contexts = UsageEntryStore().file_contexts("pi_agent")
            ancestry = tuple(sorted(
                (path, ctx["session_id"], ctx.get("parent_id", ""))
                for path, ctx in contexts.items()
                if isinstance(ctx, dict) and ctx.get("session_id")
            ))
        except UsageDatabaseSchemaTooNewError:
            raise
        except Exception:
            logger.debug("Pi stored ancestry unavailable; using source files", exc_info=True)
    return _load_pi_sessions(_pi_session_signatures(), _pricing_signature(), ancestry)


def _hermes_db_paths() -> list[Path]:
    """Each existing <dir>/state.db, in search-dir order, MINUS any dir
    pi_agent or omp claims.

    HermesParser is registered after pi_agent/omp in CodingToolsUsageTracker,
    so _claim_search_dirs drops a dir those own from its search list (the
    usage store never dedups across sources). The harness must drop the same
    dirs or the Sessions tab counts tokens Overview counted under another
    tool; search_dir_claim_key keeps the ownership key shared.
    """
    claimed = set()
    for dirs in (clientpaths.pi_agent_search_dirs(), clientpaths.omp_agent_search_dirs()):
        claimed.update(search_dir_claim_key(d) for d in dirs)
    paths: list[Path] = []
    for d in clientpaths.hermes_search_dirs():
        if search_dir_claim_key(d) in claimed:
            continue
        db = d / "state.db"
        if db.exists():
            paths.append(db)
    return paths


def _hermes_db_signature() -> tuple[tuple[str, int, int], ...]:
    """state.db plus its WAL sidecars (the parser stats the DB alone; the
    sidecars only add invalidation, never parity)."""
    signatures: list[tuple[str, int, int]] = []
    for db_path in _hermes_db_paths():
        for candidate in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
            try:
                st = candidate.stat()
                signatures.append((str(candidate), st.st_mtime_ns, st.st_size))
            except OSError:
                continue
    return tuple(signatures)


def _hermes_user_preview(conn: sqlite3.Connection, session_id: str) -> str:
    """First user-message text for title-less sessions; failure-tolerant."""
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
            "ORDER BY id LIMIT 1",
            (session_id,),
        )
        row = cur.fetchone()
    except sqlite3.Error:
        return ""
    if not row:
        return ""
    return _message_text_preview({"role": "user", "content": row[0]})


def _hermes_message_times(conn: sqlite3.Connection) -> Dict[str, tuple[list[int], list[int]]]:
    """``{session_id: (prompt instants, assistant/tool instants)}`` from messages.

    Hermes bills per model group, so its turns are one or two aggregates per
    session and their gaps say nothing about how long the agent worked. The
    messages table is per message: assistant and tool rows are the events the
    gap rule needs, user rows the prompts that start them. {} when the table
    or its columns are missing, which leaves active time as it was.
    """
    times: Dict[str, tuple[list[int], list[int]]] = {}
    try:
        rows = conn.execute("SELECT session_id, role, timestamp FROM messages").fetchall()
    except sqlite3.Error:
        return times
    for session_id, role, stamp in rows:
        ms = hermes_timestamp_ms(stamp)
        if ms <= 0:
            continue
        prompts, events = times.setdefault(str(session_id), ([], []))
        if role == "user":
            prompts.append(ms)
        elif role in ("assistant", "tool"):
            events.append(ms)
    return times


def _attach_hermes_timing(
    raw: Dict[str, Any], timing: Optional[tuple[list[int], list[int]]]
) -> None:
    if not timing:
        return
    prompts, events = timing
    if events:
        raw["_activity_events"] = [(ms, None) for ms in sorted(events)]
    # The aggregate turns hold no per-message stamp, so the earliest event the
    # anchor has to precede is an activity event as often as a turn; the check
    # in _session_active_intervals covers both.
    _stamp_prompt_anchors(raw["turns"], [(None, ms) for ms in prompts])


@lru_cache(maxsize=8)
def _load_hermes_sessions(signature: tuple[tuple[str, int, int], ...], _pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    sessions: Dict[str, Dict[str, Any]] = {}
    # Claimed ids, mirroring the parser's seen_ids: claimed at first sight,
    # before the zero-row skip, so a zero row in an earlier dir suppresses a
    # later dir's real row on both sides (parity).
    claimed: set = set()
    for path_str, _mtime_ns, _size in signature:
        if path_str.endswith(("-wal", "-shm")):
            continue
        db_path = Path(path_str)
        if not db_path.exists():
            continue
        try:
            conn = connect_sqlite_readonly(db_path)
        except (OSError, sqlite3.Error):
            continue
        try:
            try:
                cols = set(_sqlite_columns(conn, "sessions"))
                has_title = "title" in cols
                has_cwd = "cwd" in cols
                has_repo = "git_repo_root" in cols
                has_branch = "git_branch" in cols
                has_tools = "tool_call_count" in cols
                has_msgs = "message_count" in cols
                has_profile = "profile_name" in cols

                cur = conn.cursor()

                query = f"""
                    SELECT id, model, billing_provider, started_at,
                           input_tokens, output_tokens,
                           cache_read_tokens, cache_write_tokens,
                           reasoning_tokens, estimated_cost_usd, actual_cost_usd,
                           { 'title' if has_title else "''" } as title_col,
                           { 'cwd' if has_cwd else "''" } as cwd_col,
                           { 'git_repo_root' if has_repo else "''" } as repo_col,
                           { 'git_branch' if has_branch else "''" } as branch_col,
                           { 'tool_call_count' if has_tools else "0" } as tools_col,
                           { 'message_count' if has_msgs else "0" } as msgs_col,
                           { 'profile_name' if has_profile else "'default'" } as profile_col
                    FROM sessions
                """
                cur.execute(query)
                rows = cur.fetchall()
                # Shared with HermesParser: the same groups on both sides.
                usage = hermes_model_usage_groups(conn)
                message_times = _hermes_message_times(conn)
            except (OSError, sqlite3.Error):
                # Corrupt/foreign DB: the parser skips it per-DB, so the
                # harness does too (parity), and the remaining DBs still serve.
                rows = None
            if rows is not None:
                def _build_hermes_turns(sid: str, groups: Dict[Tuple[str, str], Dict[str, Any]], base_ts: int) -> List[Dict[str, Any]]:
                    """One turn per (model, provider) group of the session.

                    Same groups Overview prices into usage entries; the billing
                    shape is Sessions' own. A group whose source reported a
                    charge and whose rows Tokdash also prices carries both as a
                    bill list, which is what _repriced_turns sums -- one fixed
                    part that no rate edit moves, one that reprices on its own.
                    """
                    turns: List[Dict[str, Any]] = []
                    turn_idx = 1
                    for group in hermes_sorted_usage_groups(groups):
                        parts = hermes_usage_parts(group)
                        if not parts:
                            continue
                        candidates = hermes_price_candidates(group["model"], group["provider"])
                        bills = [_hermes_turn_bill(candidates, part) for part in parts]
                        totals = {
                            key: sum(part[key] for part in parts)
                            for key in ("input", "output", "cache_read", "cache_write", "reasoning")
                        }
                        turn = _build_turn(
                            turn_index=turn_idx,
                            timestamp_ms=hermes_group_timestamp_ms(group, base_ts),
                            model=group["model"],
                            tokens_in=totals["input"] + totals["cache_write"],
                            tokens_cache=totals["cache_read"],
                            tokens_out=totals["output"],
                            tokens_reasoning=totals["reasoning"],
                            bill=bills[0] if len(bills) == 1 else None,
                            bills=bills if len(bills) > 1 else None,
                        )
                        turn["_event_key"] = hermes_group_id(sid, group)
                        turns.append(turn)
                        turn_idx += 1
                    return turns

                for row in rows:
                    try:
                        (
                            row_id, model, billing_provider, started_at,
                            input_t, output_t,
                            cache_r, cache_w, reasoning,
                            estimated_cost, actual_cost, title_raw,
                            cwd_val, repo_val, branch_val,
                            tool_calls_cnt, msg_cnt, profile_val,
                        ) = row
                        sid = str(row_id)
                        # Dedup across state.db files: first search-dir wins.
                        if sid in claimed:
                            continue
                        claimed.add(sid)

                        # Verbatim parser expression: seconds, or ms if > 1e12.
                        try:
                            sa = float(started_at or 0.0)
                        except (ValueError, TypeError):
                            sa = 0.0
                        ts_ms = int(sa * 1000) if sa < 1e12 else int(sa)

                        if usage is not None and sid in usage:
                            turns = _build_hermes_turns(sid, usage[sid], ts_ms)
                            if not turns:
                                continue
                        else:
                            input_t = _to_int(input_t)
                            output_t = _to_int(output_t)
                            cache_r = _to_int(cache_r)
                            cache_w = _to_int(cache_w)
                            reasoning = _to_int(reasoning)
                            actual_f = float(actual_cost or 0.0)
                            estimated_f = float(estimated_cost or 0.0)
                            # The parser keeps exactly the rows with tokens or a
                            # positive recorded cost.
                            if (input_t + output_t + cache_r + cache_w + reasoning) <= 0 and not (
                                actual_f > 0 or estimated_f > 0
                            ):
                                continue

                            model = str(model or "unknown")
                            provider = (
                                str(billing_provider or "").strip()
                                or HermesParser._infer_provider(model)
                            )
                            full_model = f"{provider}/{model}" if provider else model
                            bill = _billing_record(
                                full_model,
                                "split-cache-write",
                                input_tokens=input_t,
                                output_tokens=output_t,
                                cache_read=cache_r,
                                cache_write=cache_w,
                                # Cost precedence, parser 2990-3013: a recorded
                                # positive cost is never repriced; a recorded zero
                                # falls through to the pricing DB.
                                fixed_cost=(
                                    actual_f if actual_f > 0
                                    else estimated_f if estimated_f > 0
                                    else None
                                ),
                            )
                            turn = _build_turn(
                                turn_index=1,
                                timestamp_ms=ts_ms,
                                model=model,
                                tokens_in=input_t + cache_w,
                                tokens_cache=cache_r,
                                tokens_out=output_t,
                                tokens_reasoning=reasoning,
                                bill=bill,
                            )
                            turn["_event_key"] = f"hermes:{sid}"
                            turns = [turn]

                        # Extract project name from git_repo_root or cwd
                        proj_path = repo_val or cwd_val or ""
                        if proj_path:
                            try:
                                p = Path(proj_path)
                                if p.resolve() == Path.home().resolve():
                                    project = "~"
                                else:
                                    project = p.name or "unknown"
                            except Exception:
                                project = "unknown"
                        else:
                            project = "unknown"

                        # One extra query per title-less session; fine at
                        # current hermes scale, revisit if histories grow.
                        title = _clean_display_name(title_raw) or _hermes_user_preview(conn, sid)
                        raw: Dict[str, Any] = {
                            "tool": "hermes",
                            "session_id": sid,
                            "project": project,
                            "git_branch": str(branch_val or ""),
                            "tool_call_count": _to_int(tool_calls_cnt),
                            "message_count": _to_int(msg_cnt),
                            "profile_name": str(profile_val or "default"),
                            "turns": turns,
                        }
                        if title:
                            raw["display_name"] = title
                            raw["_display_name_explicit"] = True
                        _attach_hermes_timing(raw, message_times.get(sid))
                        sessions[sid] = raw
                    except (ValueError, TypeError, OverflowError):
                        continue

                # Orphan session_model_usage rows whose session_id wasn't in sessions
                if usage:
                    for orphan_sid, m_dict in usage.items():
                        if orphan_sid in claimed:
                            continue
                        claimed.add(orphan_sid)
                        turns = _build_hermes_turns(orphan_sid, m_dict, 0)
                        if not turns:
                            continue
                        title = _hermes_user_preview(conn, orphan_sid)
                        raw: Dict[str, Any] = {
                            "tool": "hermes",
                            "session_id": orphan_sid,
                            "project": "unknown",
                            "git_branch": "",
                            "tool_call_count": 0,
                            "message_count": 0,
                            "profile_name": "default",
                            "turns": turns,
                        }
                        if title:
                            raw["display_name"] = title
                            raw["_display_name_explicit"] = True
                        _attach_hermes_timing(raw, message_times.get(orphan_sid))
                        sessions[orphan_sid] = raw
        finally:
            conn.close()
    return sessions


def _hermes_sessions() -> Dict[str, Dict[str, Any]]:
    signature = _hermes_db_signature()
    if not signature:
        return {}
    return _load_hermes_sessions(signature, _pricing_signature())


def _antigravity_db_signatures() -> tuple[tuple[str, int, int], ...]:
    """Same tuples as AntigravityCLIParser._file_signatures -- literally the
    same call, so Overview and Sessions cannot scan different files."""
    return antigravity_db_signatures()


def _antigravity_summary_signatures() -> tuple[tuple[str, int, int], ...]:
    """Every conversation_summaries.db + WAL sidecars, extra key material for
    _load_antigravity_sessions. The summary read is already invalidated
    by its own signature (see _antigravity_summaries), but a summary-only
    edit must also invalidate the sessions aggregate, or stale
    titles/projects persist until some conversation DB changes.

    Empty when no product home has one: the ACP kernel writes conversations
    without summaries, so titles and projects fall back to the DB stem."""
    out: list[tuple[str, int, int]] = []
    for db_path in clientpaths.antigravity_summary_db_paths():
        for candidate in (
            db_path,
            Path(str(db_path) + "-wal"),
            Path(str(db_path) + "-shm"),
        ):
            try:
                st = candidate.stat()
                out.append((str(candidate), st.st_mtime_ns, st.st_size))
            except (FileNotFoundError, OSError):
                continue
    return tuple(out)


@lru_cache(maxsize=4)
def _load_antigravity_summaries(db_sig: tuple) -> Dict[str, Dict[str, str]]:
    """conversation_id -> {"title", "project"}, merged across every product
    home that has a summaries DB; missing/corrupt ones contribute nothing.

    Conversation ids are disjoint across homes, so the first-wins merge only
    matters if a DB is shared by symlink -- matching the stem precedence in
    antigravity_db_signatures."""
    out: Dict[str, Dict[str, str]] = {}
    for summaries_path in clientpaths.antigravity_summary_db_paths():
        try:
            conn = connect_sqlite_readonly(summaries_path)
        except (OSError, sqlite3.Error):
            continue
        try:
            try:
                rows = conn.execute(
                    "SELECT conversation_id, title, workspace_uris FROM conversation_summaries"
                ).fetchall()
            except sqlite3.Error:
                continue
        finally:
            conn.close()
        for conversation_id, title, workspace_uris in rows:
            key = str(conversation_id)
            if key in out:
                continue
            project = "unknown"
            try:
                uris = json.loads(workspace_uris) if workspace_uris else []
            except (TypeError, ValueError):
                uris = []
            if isinstance(uris, list):
                for uri in uris:
                    if isinstance(uri, str) and uri.startswith("file://"):
                        project = _project_from_repo_or_path(
                            None, unquote(uri[len("file://"):]) or None
                        )
                        break
            out[key] = {
                "title": _clean_display_name(title),
                "project": project,
            }
    return out


def _antigravity_summaries() -> Dict[str, Dict[str, str]]:
    sig = _antigravity_summary_signatures()
    if not sig:
        return {}
    return _load_antigravity_summaries(sig)


@lru_cache(maxsize=8)
def _load_antigravity_sessions(
    signature: tuple[tuple[str, int, int], ...],
    _pricing_sig: tuple = (),
    summary_sig: tuple = (),
) -> Dict[str, Dict[str, Any]]:
    summaries = _antigravity_summaries()
    sessions: Dict[str, Dict[str, Any]] = {}
    for path_str, _mtime, _size in signature:
        db_path = Path(path_str)
        rows = None
        step_times: Dict[int, int] = {}
        # The parser's dual opener (Reconciliation rule 6): RO first, plain
        # connect only if recovery needs a writable connection. A DB that
        # fails both contributes nothing to Overview and Sessions alike.
        for opener in (connect_sqlite_readonly, lambda p: sqlite3.connect(str(p))):
            try:
                conn = opener(db_path)
            except (sqlite3.Error, OSError):
                continue
            try:
                rows = conn.execute(
                    "SELECT idx, data FROM gen_metadata ORDER BY idx"
                ).fetchall()
                step_times = AntigravityCLIParser._step_times(conn)
                break
            except (sqlite3.Error, OSError):
                pass
            finally:
                try:
                    conn.close()
                except (sqlite3.Error, OSError):
                    pass
        if rows is None:
            continue
        sid = db_path.stem
        turns: list[Dict[str, Any]] = []
        for idx, data in rows:
            try:
                # One decoder, shared with the parser (rule 3): zero drift.
                decoded = AntigravityCLIParser._decode_row(data)
                if decoded is None:
                    continue
                if not decoded.get("timestamp"):
                    # The parser's own fallback: agy 1.2.x writes no 1.9.4, so the
                    # row is dated from the steps it references. Without it the
                    # turn sat at epoch 0, outside every window, while Overview
                    # counted the same row on its real day.
                    referenced = [
                        step_times[ref] for ref in decoded.get("stepRefs") or [] if ref in step_times
                    ]
                    if referenced:
                        decoded["timestamp"] = max(referenced)
                input_t = _to_int(decoded.get("input"))
                output_t = _to_int(decoded.get("output"))
                cache_r = _to_int(decoded.get("cacheRead"))
                cache_w = _to_int(decoded.get("cacheWrite"))
                reasoning = _to_int(decoded.get("reasoning"))
                # The parser's guard verbatim (rule 4): the zero-check covers
                # only input/output/cacheRead, so a reasoning-only row AND a
                # pure cacheWrite-only row are both dropped, on both sides.
                if input_t == 0 and output_t == 0 and cache_r == 0:
                    continue
                model = str(decoded.get("model") or "unknown")
                bill = _billing_record(
                    model,
                    "split-cache-write",
                    input_tokens=input_t,
                    output_tokens=output_t,
                    cache_read=cache_r,
                    cache_write=cache_w,
                )
                turn = _build_turn(
                    turn_index=len(turns) + 1,
                    timestamp_ms=_to_int(decoded.get("timestamp")),
                    model=model,
                    tokens_in=input_t + cache_w,
                    tokens_cache=cache_r,
                    tokens_out=output_t,
                    tokens_reasoning=reasoning,
                    bill=bill,
                )
                turn["_event_key"] = f"antigravity_cli:{sid}:{_to_int(idx)}"
                turns.append(turn)
            except (ValueError, TypeError, OverflowError):
                continue
        if not turns:
            continue
        if step_times:
            # The conversation's first step is the user's input; it precedes the
            # first generation, which references the steps after it.
            _stamp_prompt_anchors(turns, [(None, min(step_times.values()))])
        raw: Dict[str, Any] = {
            "tool": "antigravity_cli",
            "session_id": sid,
            "project": "unknown",
            "is_review_session": False,
            "turns": turns,
        }
        # agy titles are machine-generated: no _display_name_explicit marker.
        summary = summaries.get(sid)
        if summary:
            if summary.get("title"):
                raw["display_name"] = summary["title"]
            if summary.get("project") and summary["project"] != "unknown":
                raw["project"] = summary["project"]
        sessions[sid] = raw
    return sessions


def _antigravity_sessions() -> Dict[str, Dict[str, Any]]:
    signature = _antigravity_db_signatures()
    if not signature:
        return {}
    return _load_antigravity_sessions(
        signature, _pricing_signature(), _antigravity_summary_signatures()
    )


def _omp_session_roots() -> list[Path]:
    """omp_agent_search_dirs() minus the dirs pi_agent claims.

    Overview assigns each tree-scanned dir to exactly one parser in
    registration order (pi_agent precedes omp, coding_tools
    _claim_search_dirs); the usage store never dedups across sources, so a
    shared dir would count its tokens twice. The Sessions tab must agree with
    where Overview counts: a dir pi claims (e.g. PI_CODING_AGENT_DIR pointed
    at an omp tree) shows under pi_agent only. search_dir_claim_key is the one
    shared ownership key so the two implementations cannot drift.
    """
    claimed = {search_dir_claim_key(d) for d in clientpaths.pi_agent_search_dirs()}
    return [
        d for d in clientpaths.omp_agent_search_dirs()
        if search_dir_claim_key(d) not in claimed
    ]


def _omp_session_signatures() -> tuple[tuple[str, int, int], ...]:
    signatures: list[tuple[str, int, int]] = []
    for root in _omp_session_roots():
        signatures.extend(_iter_file_signatures(root))
    signatures.sort(key=lambda item: item[0])
    return tuple(signatures)


@_cached_session_aggregate()
def _load_omp_sessions(signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    transient_miss = False
    for path_str, mtime_ns, size in signature:
        try:
            raw = _parse_session_file(
                _parse_omp_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if not raw:
            continue
        grouped.setdefault(str(raw["session_id"]), []).append(
            ((path_str, mtime_ns, size), raw)
        )
    sessions = _assemble_raw_sessions("omp", pricing_sig, grouped)
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _omp_sessions() -> Dict[str, Dict[str, Any]]:
    return _load_omp_sessions(_omp_session_signatures(), _pricing_signature())


# Kimi Code names each workspace dir ``wd_<slug>_<12 hex>``; the slug is a
# lowercased/sanitized basename, not an encoded cwd, so it is only a fallback
# for sessions whose wire file never recorded a real cwd.
_KIMI_WORKSPACE_DIR_RE = re.compile(r"^wd_(?P<slug>.+)_[0-9a-f]{12}$")


def _kimi_session_signatures() -> tuple[tuple[str, int, int], ...]:
    signatures: list[tuple[str, int, int]] = []
    for root in clientpaths.kimi_roots():
        sessions_dir = root / "sessions"
        if not sessions_dir.is_dir():
            continue
        # Legacy Kimi CLI (<0.26) and Kimi Code (>=0.26) layouts, respectively.
        for pattern in ("*/*/wire.jsonl", "*/*/agents/*/wire.jsonl"):
            for path in sessions_dir.glob(pattern):
                try:
                    signatures.append(_file_signature(path))
                except OSError:
                    continue
    return tuple(sorted(set(signatures)))


def _kimi_session_id_from_path(path: Path) -> str:
    # Kimi Code: sessions/<workspace>/<sessionId>/agents/<agent>/wire.jsonl.
    if path.parent.parent.name == "agents":
        return path.parents[2].name
    # Legacy: sessions/<userId>/<sessionId>/wire.jsonl.
    return path.parent.name


def _kimi_stream_id_from_path(path: Path) -> str:
    """Name the concurrent event stream a wire file represents.

    Kimi Code runs several agents at once inside one session, one file each; the
    legacy layout has a single file per session, hence a single stream. Only
    within-session uniqueness matters — intervals are computed per session.
    """
    return path.parent.name if path.parent.parent.name == "agents" else "main"


def _kimi_workspace_project(path: Path) -> str:
    if path.parent.parent.name != "agents":
        return "unknown"
    match = _KIMI_WORKSPACE_DIR_RE.match(path.parents[3].name)
    return match.group("slug") if match else "unknown"


def _kimi_workspaces_signature() -> tuple[tuple[str, int, int], ...]:
    parts: list[tuple[str, int, int]] = []
    for root in clientpaths.kimi_roots():
        path = root / "workspaces.json"
        try:
            stat = path.stat()
        except OSError:
            continue
        parts.append((str(path), int(stat.st_mtime_ns), int(stat.st_size)))
    return tuple(parts)


@lru_cache(maxsize=8)
def _load_kimi_workspace_projects(signature: tuple[tuple[str, int, int], ...]) -> Dict[str, str]:
    """Map each ``wd_<slug>_<hash>`` dir to the project name of its real root.

    Most wire files never record a cwd, so without this two sessions in the same
    workspace can land under different project names — the true basename for the
    few that do, the lowercased dir slug for the rest. workspaces.json is
    authoritative and carries its own signature, so it is read outside the
    per-file parse cache, which is keyed on the wire file's mtime/size alone.
    """
    projects: Dict[str, str] = {}
    for path_str, _mtime_ns, _size in signature:
        try:
            payload = json.loads(Path(path_str).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        workspaces = payload.get("workspaces")
        if not isinstance(workspaces, dict):
            continue
        for workspace_id, meta in workspaces.items():
            if not isinstance(meta, dict):
                continue
            project = _project_from_repo_or_path(None, str(meta.get("root") or "") or None)
            if project == "unknown":
                project = _clean_display_name(meta.get("name"))
            if project and project != "unknown":
                projects[str(workspace_id)] = project
    return projects


def _apply_kimi_workspace_projects(
    sessions: Dict[str, Dict[str, Any]],
    signature: tuple[tuple[str, int, int], ...],
) -> Dict[str, Dict[str, Any]]:
    projects = _load_kimi_workspace_projects(_kimi_workspaces_signature())
    if not projects:
        return sessions

    workspace_by_session: Dict[str, str] = {}
    for path_str, _mtime_ns, _size in signature:
        path = Path(path_str)
        if path.parent.parent.name != "agents":
            continue
        workspace_by_session[_kimi_session_id_from_path(path)] = path.parents[3].name

    copied = {session_id: dict(session) for session_id, session in sessions.items()}
    for session_id, session in sessions.items():
        project = projects.get(workspace_by_session.get(session_id, ""))
        if not project or project == session.get("project"):
            continue
        copied[session_id]["project"] = project
        # A name that was only a stand-in for the old project has to follow it.
        if session.get("display_name") == _fallback_display_name(session_id, session.get("project")):
            copied[session_id]["display_name"] = _fallback_display_name(session_id, project)
    return copied


def _kimi_usage_record_key(path_str: str, ts_ms: int, model: str, usage: Dict[str, Any]) -> str:
    # One shared key with KimiParser._entry_from_usage_record and the timing
    # reader, so usage rows, session turns and their durations agree on identity.
    return kimi_usage_record_key(path_str, ts_ms, model, usage)


@_cached_session_parser()
def _parse_kimi_session_file(path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()) -> Optional[Dict[str, Any]]:
    session_path = Path(path_str)
    if not session_path.exists():
        return None

    session_id = _kimi_session_id_from_path(session_path)
    stream_id = _kimi_stream_id_from_path(session_path)
    # Built from the whole file before the row loop: a usage.record and its
    # step.end are two records, so the association cannot be streamed. Keys are
    # the same _event_key the rows below are deduped by.
    cwd = ""
    first_user_preview = ""
    turns: list[Dict[str, Any]] = []
    # One agent per wire file, so every prompt here belongs to this file's stream.
    prompts: list[tuple[Any, Optional[int]]] = []
    seen_keys: set[str] = set()
    turn_index = 0

    try:
        handle = session_path.open("r", encoding="utf-8")
    except OSError as exc:
        # A file held without share-read (the client itself, AV, a search indexer)
        # raises PermissionError on Windows; drop this file rather than erroring
        # the whole tool's session view. Raised, not returned, so the failure is
        # not cached against a signature that will never change again.
        raise _SessionFileUnavailable(path_str) from exc
    with handle:
        # The step brackets are collected in the pass that builds the turns, not in
        # a second pass over the same file: a usage.record and the step.end that
        # closes it are two records, so the association is decided after the loop,
        # but nothing about it needs the file read twice. The rows are registered
        # under the same key the turns below are deduped by, so a duration can only
        # land on the row that billed the tokens.
        association = KimiStepAssociation() if timing_enabled() else None
        pending_speed: list[tuple[Dict[str, Any], str]] = []
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if association is not None:
                association.observe(obj)

            # Kimi Code records the workspace cwd on config.update rows only.
            if not cwd and obj.get("cwd"):
                cwd = str(obj.get("cwd"))

            obj_type = obj.get("type")
            if obj_type == "turn.prompt":
                if not first_user_preview:
                    first_user_preview = _message_text_preview({"content": obj.get("input")})
                prompts.append((stream_id, _to_int(obj.get("time")) or None))
                continue

            if obj_type == "usage.record":
                usage = obj.get("usage")
                if not isinstance(usage, dict):
                    continue
                # No usageScope filter: "session"-scoped rows (compaction) are real usage.
                timestamp_ms = _to_int(obj.get("time"))
                if timestamp_ms <= 0:
                    continue
                model = KimiParser._model_for_wire_name(obj.get("model"))
                event_key = _kimi_usage_record_key(path_str, timestamp_ms, model, usage)
                if event_key in seen_keys:
                    continue
                seen_keys.add(event_key)
                if association is not None:
                    association.register_usage(
                        agent=obj.get("agentId"), timestamp_ms=timestamp_ms,
                        usage=usage, identity=event_key,
                    )
                fresh_input = _to_int(usage.get("inputOther"))
                output_tokens = _to_int(usage.get("output"))
                cache_read = _to_int(usage.get("inputCacheRead"))
                cache_write = _to_int(usage.get("inputCacheCreation"))
            else:
                message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                message_type = message.get("type")
                if message_type == "TurnBegin":
                    if not first_user_preview:
                        payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
                        first_user_preview = _message_text_preview({"content": payload.get("user_input")})
                    try:
                        begin_s = float(obj.get("timestamp"))
                    except (TypeError, ValueError):
                        begin_s = None
                    if begin_s is not None and math.isfinite(begin_s) and begin_s > 0:
                        prompts.append((stream_id, int(begin_s * 1000)))
                    continue
                if message_type != "StatusUpdate":
                    continue
                payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
                usage = payload.get("token_usage")
                if not isinstance(usage, dict):
                    continue
                event_key = str(payload.get("message_id") or "")
                if not event_key or event_key in seen_keys:
                    continue
                seen_keys.add(event_key)
                try:
                    timestamp = datetime.fromtimestamp(float(obj.get("timestamp")), timezone.utc)
                except (TypeError, ValueError, OSError):
                    continue
                timestamp_ms = _dt_to_ms(timestamp)
                # The legacy schema never records the resolved model.
                model = KimiParser._default_model_for_timestamp(timestamp)
                fresh_input = _to_int(usage.get("input_other"))
                output_tokens = _to_int(usage.get("output"))
                cache_read = _to_int(usage.get("input_cache_read"))
                cache_write = _to_int(usage.get("input_cache_creation"))

            if fresh_input == 0 and output_tokens == 0 and cache_read == 0 and cache_write == 0:
                continue

            tokens_in = fresh_input + cache_write
            turn_index += 1
            turn = _build_turn(
                turn_index=turn_index,
                timestamp_ms=timestamp_ms,
                model=model,
                tokens_in=tokens_in,
                tokens_cache=cache_read,
                tokens_out=output_tokens,
                tokens_reasoning=0,
                bill=_billing_record(
                    model,
                    "input-plus-cache-write",
                    input_tokens=fresh_input,
                    output_tokens=output_tokens,
                    cache_read=cache_read,
                    cache_write=cache_write,
                ),
            )
            turn["_event_key"] = event_key
            # Legacy StatusUpdate rows have no duration at all; they are never
            # registered above, so they find no entry and simply stay unmeasured.
            if association is not None:
                pending_speed.append((turn, event_key))
            # Agents inside one session run concurrently, so their events are
            # separate streams: merging them into one timeline would read a
            # subagent's event as the end of the main agent's work.
            turn["_stream_id"] = stream_id
            turns.append(turn)

        # Resolved once the whole file has been seen, then hung on the turns that
        # were built on the way through.
        step_timings = association.resolve() if association is not None else {}
        for turn, event_key in pending_speed:
            speed = step_timings.get(event_key)
            if speed is not None:
                # Not copied: the verdict is immutable, so turns that share a
                # status share one dict instead of minting their own.
                turn["_speed"] = speed

    if not turns:
        return None
    _stamp_prompt_anchors(turns, prompts)

    project = _project_from_repo_or_path(None, cwd or None)
    if project == "unknown":
        project = _kimi_workspace_project(session_path)
    return {
        "tool": "kimi",
        "session_id": session_id,
        "display_name": first_user_preview or _fallback_display_name(session_id, project),
        "project": project,
        "turns": turns,
    }


@_cached_session_aggregate()
def _load_kimi_sessions(signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    transient_miss = False
    for path_str, mtime_ns, size in signature:
        try:
            raw = _parse_session_file(
                _parse_kimi_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if not raw:
            continue
        grouped.setdefault(str(raw["session_id"]), []).append(
            ((path_str, mtime_ns, size), raw)
        )
    sessions = _assemble_raw_sessions("kimi", pricing_sig, grouped)
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _kimi_session_parser_signature() -> dict[str, Any]:
    return {
        "parser": _session_file_parser_signature("_parse_kimi_session_file"),
        # KimiParser carries the wire-model map that decides each turn's model;
        # its module hash busts cached rows when that map changes.
        "model_map": parser_code_signature(KimiParser),
        "cost_basis": _SESSION_COST_BASIS,
    }


def _claude_session_parser_signature() -> dict[str, Any]:
    return {
        "parser": _session_file_parser_signature("_parse_claude_session_file"),
        "cost_basis": _SESSION_COST_BASIS,
    }


def _kimi_sessions() -> Dict[str, Dict[str, Any]]:
    signature = _kimi_session_signatures()
    return _apply_kimi_workspace_projects(
        _load_kimi_sessions(signature, _pricing_signature()), signature
    )


def _mimo_db_signature() -> tuple[tuple[str, int, int], ...]:
    db_path = clientpaths.mimocode_db_path()
    if not db_path.exists():
        return ()
    signatures: list[tuple[str, int, int]] = []
    for candidate in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
        try:
            signatures.append(_file_signature(candidate))
        except OSError:
            continue
    return tuple(signatures)


@lru_cache(maxsize=8)
def _load_mimo_sessions(
    signature: tuple[tuple[str, int, int], ...],
    _pricing_sig: tuple = (),
) -> Dict[str, Dict[str, Any]]:
    """Unwindowed and cached on content alone — see :func:`_load_opencode_sessions`."""
    if not signature:
        return {}
    db_path = Path(signature[0][0])
    if not db_path.exists():
        return {}

    try:
        return _load_mimo_sessions_scalar(db_path)
    except sqlite3.Error:
        return _load_mimo_sessions_raw_json(db_path)


def _load_mimo_sessions_scalar(
    db_path: Path,
    *,
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    window_clause, args = _opencode_window_clause(since_ms, until_ms)

    sessions: Dict[str, Dict[str, Any]] = {}
    conn = connect_sqlite_readonly(db_path)
    try:
        role_clause = "json_valid(m.data) AND json_extract(m.data, '$.role') = 'assistant'"
        import_clause = _mimo_import_exclusion_clause(conn)
        if window_clause:
            where_clause = f"{window_clause} AND {role_clause}"
        else:
            where_clause = f" WHERE {role_clause}"
        if import_clause:
            where_clause = f"{where_clause} AND {import_clause}"

        session_cols = _sqlite_columns(conn, "session")
        title_expr = "COALESCE(s.title, '')" if "title" in session_cols else "''"
        slug_expr = "COALESCE(s.slug, '')" if "slug" in session_cols else "''"
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT
              m.id,
              COALESCE(s.id, m.session_id),
              COALESCE(s.directory, ''),
              {title_expr},
              {slug_expr},
              COALESCE(p.worktree, ''),
              m.time_created,
              json_extract(m.data, '$.tokens.input'),
              json_extract(m.data, '$.tokens.cache.write'),
              json_extract(m.data, '$.tokens.cache.read'),
              json_extract(m.data, '$.tokens.output'),
              json_extract(m.data, '$.tokens.reasoning'),
              json_extract(m.data, '$.modelID'),
              json_extract(m.data, '$.providerID'),
              json_extract(m.data, '$.path.cwd'),
              json_extract(m.data, '$.path.root'),
              json_extract(m.data, '$.cost'),
              {"json_extract(m.data, '$.time.created')" if timing_enabled() else 'NULL'},
              json_extract(m.data, '$.time.completed'),
              {"json_extract(m.data, '$.error')" if timing_enabled() else 'NULL'},
              {"json_extract(m.data, '$.finish')" if timing_enabled() else 'NULL'},
              {"json_extract(m.data, '$.agent')" if timing_enabled() else 'NULL'},
              {"json_extract(m.data, '$.mode')" if timing_enabled() else 'NULL'}
            FROM message m
            LEFT JOIN session s ON m.session_id = s.id
            LEFT JOIN project p ON s.project_id = p.id
            {where_clause}
            ORDER BY m.time_created ASC
            """,
            args,
        )
        # LEFT JOIN is deliberate: a message whose session row was deleted must
        # still produce a turn (the token parser bills it — parity, rule 3 of
        # docs/local/20260825_sessions_logging_harness/SPEC_kilocode.md).
        turn_index_by_session: Dict[str, int] = {}
        for (
            message_id,
            session_id,
            directory,
            title,
            slug,
            worktree,
            created_ms,
            fresh_input,
            cache_write,
            cache_read,
            output_tokens,
            reasoning_tokens,
            model,
            provider,
            cwd,
            root,
            recorded_cost,
            request_created, request_completed, request_error, request_finish, request_agent, request_mode,
        ) in cur.fetchall():
            _append_opencode_turn(
                sessions,
                turn_index_by_session,
                tool="mimo",
                session_id=session_id,
                message_id=message_id,
                directory=directory,
                worktree=worktree,
                created_ms=created_ms,
                model=model,
                provider=provider,
                fresh_input=fresh_input,
                cache_write=cache_write,
                cache_read=cache_read,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning_tokens,
                cwd=cwd,
                root=root,
                title=title,
                slug=slug,
                speed=request_window_timing(output_tokens, reasoning_tokens, request_created, request_completed, request_error, request_finish,
                    ensemble=request_agent == 'max' or request_mode == 'max') if timing_enabled() else None,
                recorded_cost=recorded_cost,
                completed_ms=request_completed,
            )
        # Imported rows stay out of the prompts too: an imported prompt could
        # otherwise anchor a native session's first turn.
        _stamp_opencode_prompts(
            sessions,
            _opencode_prompt_times(
                conn,
                "message",
                json_ok=True,
                session_ids=sessions,
                until_ms=until_ms,
                extra_clause=import_clause,
            )
            or {},
        )
        _attach_window_context(conn, sessions, since_ms, until_ms, role_filtered=True, extra_clause=import_clause)
    finally:
        conn.close()

    return sessions


def _load_mimo_sessions_raw_json(
    db_path: Path,
    *,
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    window_clause, args = _opencode_window_clause(since_ms, until_ms)

    sessions: Dict[str, Dict[str, Any]] = {}
    conn = connect_sqlite_readonly(db_path)
    try:
        # This loader runs when SQLite has no JSON functions, so the imported ids
        # are read whole and matched in Python rather than through json_each.
        imported_ids = _mimo_imported_message_ids(conn)
        where_clause = window_clause

        session_cols = _sqlite_columns(conn, "session")
        title_expr = "COALESCE(s.title, '')" if "title" in session_cols else "''"
        slug_expr = "COALESCE(s.slug, '')" if "slug" in session_cols else "''"
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT
              m.id,
              COALESCE(s.id, m.session_id),
              COALESCE(s.directory, ''),
              {title_expr},
              {slug_expr},
              COALESCE(p.worktree, ''),
              m.time_created,
              m.data
            FROM message m
            LEFT JOIN session s ON m.session_id = s.id
            LEFT JOIN project p ON s.project_id = p.id
            {where_clause}
            ORDER BY m.time_created ASC
            """,
            args,
        )
        # LEFT JOIN is deliberate: a message whose session row was deleted must
        # still produce a turn (the token parser bills it — parity, rule 3 of
        # docs/local/20260825_sessions_logging_harness/SPEC_kilocode.md).
        turn_index_by_session: Dict[str, int] = {}
        prompt_times: Dict[str, list[int]] = {}
        for message_id, session_id, directory, title, slug, worktree, created_ms, data_json in cur.fetchall():
            if imported_ids and str(message_id) in imported_ids:
                continue
            try:
                data = json.loads(data_json)
            except Exception:
                continue

            if not isinstance(data, dict):
                continue
            if data.get("role") == "user":
                if created_ms:
                    prompt_times.setdefault(str(session_id), []).append(int(created_ms))
                continue
            if data.get("role") != "assistant":
                continue

            tokens = data.get("tokens")
            if not isinstance(tokens, dict):
                continue

            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            path_info = data.get("path") if isinstance(data.get("path"), dict) else {}
            _append_opencode_turn(
                sessions,
                turn_index_by_session,
                tool="mimo",
                session_id=session_id,
                message_id=message_id,
                directory=directory,
                worktree=worktree,
                created_ms=created_ms,
                model=data.get("modelID"),
                provider=data.get("providerID"),
                fresh_input=tokens.get("input", 0),
                cache_write=cache.get("write", 0),
                cache_read=cache.get("read", 0),
                output_tokens=tokens.get("output", 0),
                reasoning_tokens=tokens.get("reasoning", 0),
                cwd=path_info.get("cwd"),
                root=path_info.get("root"),
                title=title,
                slug=slug,
                speed=native_message_timing(data, source="mimo") if timing_enabled() else None,
                recorded_cost=data.get("cost"),
                completed_ms=(data.get("time") or {}).get("completed")
                if isinstance(data.get("time"), dict)
                else None,
            )
        edge_prompts: Dict[str, int] = {}
        _attach_window_context(
            conn,
            sessions,
            since_ms,
            until_ms,
            role_filtered=False,
            exclude_ids=imported_ids,
            prompts_out=edge_prompts,
        )
        for session_id, prompt_ms in edge_prompts.items():
            prompt_times.setdefault(session_id, []).append(prompt_ms)
        _stamp_opencode_prompts(sessions, prompt_times)
    finally:
        conn.close()

    return sessions


def _mimo_sessions() -> Dict[str, Dict[str, Any]]:
    signature = _mimo_db_signature()
    if not signature:
        return {}
    return _load_mimo_sessions(signature, _pricing_signature())


def _kilocode_db_signature() -> tuple[tuple[str, int, int], ...]:
    """Same shape as KiloCodeParser._file_signatures (the parity test compares)."""
    signatures: list[tuple[str, int, int]] = []
    for path in clientpaths.kilo_db_paths():
        if not path.exists():
            continue
        for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
            try:
                st = candidate.stat()
                signatures.append((str(candidate), st.st_mtime_ns, st.st_size))
            except OSError:
                continue
    return tuple(signatures)


def _kilocode_db_signatures(
    signature: tuple[tuple[str, int, int], ...]
) -> Dict[str, tuple[tuple[str, int, int], ...]]:
    """Regroup a flat kilocode signature into one entry per database.

    The inverse of what :func:`_kilocode_db_signature` flattened: each database
    gets back the ``-wal`` and ``-shm`` siblings recorded alongside it. Those
    siblings are why the signature covers them at all — a SQLite write can land
    in the WAL and leave the main file's mtime and size untouched (measured at
    18 of 40 appends; see ``_advance_mtime`` in the kilocode tests), so a token
    built from the main file alone would call a changed database unchanged.

    Which sessions a WAL write touched is not knowable without reading it, so
    invalidation here is per database rather than per session. That costs
    nothing: a session lives in exactly one channel DB.
    """
    grouped: Dict[str, list[tuple[str, int, int]]] = {}
    for entry in signature:
        path_str = entry[0]
        for suffix in ("-wal", "-shm"):
            if path_str.endswith(suffix):
                path_str = path_str[: -len(suffix)]
                break
        grouped.setdefault(path_str, []).append(entry)
    return {path_str: tuple(entries) for path_str, entries in grouped.items()}


@lru_cache(maxsize=8)
def _load_kilocode_sessions(
    signature: tuple[tuple[str, int, int], ...],
    pricing_sig: tuple = (),
) -> Dict[str, Dict[str, Any]]:
    """Unwindowed and cached on content alone — see :func:`_load_opencode_sessions`.

    Dropping the window is also what lets the merge reuse the assembly cache: a
    session's raws are now fixed by the databases behind it, so the token is
    exact. While the window was in the key, the same files could yield different
    sessions and a cached merge would have served one window's turns to another.
    """
    if not signature:
        return {}
    # One session lives in exactly one channel DB; the cross-DB merge is
    # defensive (dedupes turns by identity key, keeps the earlier duplicate).
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    for path_str, db_signature in _kilocode_db_signatures(signature).items():
        db_path = Path(path_str)
        if not db_path.exists():
            continue
        try:
            db_sessions = _load_opencode_sessions_scalar(
                db_path,
                tool="kilocode",
                use_recorded_cost=False,
                billing_rule="split-cache-write",
            )
        except sqlite3.Error:
            try:
                db_sessions = _load_opencode_sessions_raw_json(
                    db_path,
                    tool="kilocode",
                    use_recorded_cost=False,
                    billing_rule="split-cache-write",
                )
            except sqlite3.Error:
                logger.warning(
                    "tokdash kilocode db %s unreadable; skipped", db_path, exc_info=True
                )
                continue
        for sid, raw in db_sessions.items():
            grouped.setdefault(sid, []).append((db_signature, raw))
    return _assemble_raw_sessions("kilocode", pricing_sig, grouped)


def _kilocode_sessions() -> Dict[str, Dict[str, Any]]:
    return _load_kilocode_sessions(_kilocode_db_signature(), _pricing_signature())


def _dsh_session_signatures() -> tuple[tuple[str, int, int], ...]:
    return dsh_file_signatures(clientpaths.dsh_sessions_dir())


@lru_cache(maxsize=512)
def _parse_dsh_session_file(path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()) -> Optional[Dict[str, Any]]:
    session_path = Path(path_str)
    if not session_path.exists():
        return None

    try:
        decoded = decode_dsh_session_file(session_path)
    except Exception:
        return None
    # Same rule as the usage parser, through the same reporter: skipping is fine,
    # silence is not. A skipped or seed-unprovable session simply vanishes from
    # the panel otherwise, with the Overview still showing its rows or not
    # depending on which surface read last.
    dsh_log.report_dsh_decode(path_str, decoded)
    if decoded.skip_reason is not None or decoded.header is None:
        return None

    header = decoded.header
    # The header id is authoritative; the project directory name is lossy by
    # design and the session directory name is only a fallback.
    session_id = str(header.get("id") or session_path.parent.name)
    cwd = str(header.get("cwd") or "")

    title = ""
    first_user_preview = ""
    prompts: list[tuple[Any, Optional[int]]] = []
    for event in decoded.events:
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if event.get("type") == "session/title":
            title = _clean_display_name(data.get("title")) or title
        elif event.get("type") == "user/message":
            if not first_user_preview:
                first_user_preview = _message_text_preview(data)
            prompts.append((None, _to_int(event.get("time")) or None))

    turns: list[Dict[str, Any]] = []
    turn_index = 0
    for sample in fold_dsh_usage_samples(header, decoded.events):
        model = sample["model"]
        fresh_input = sample["input"]
        output_tokens = sample["output"]
        cache_read = sample["cache_read"]
        cache_write = sample["cache_write"]
        bill = _billing_record(
            model,
            "split-cache-write",
            input_tokens=fresh_input,
            output_tokens=output_tokens,
            cache_read=cache_read,
            cache_write=cache_write,
        )
        turn_index += 1
        turn = _build_turn(
            turn_index=turn_index,
            timestamp_ms=sample["timestamp_ms"],
            model=model,
            tokens_in=fresh_input + cache_write,
            tokens_cache=cache_read,
            tokens_out=output_tokens,
            tokens_reasoning=0,
            bill=bill,
        )
        turn["_event_key"] = dsh_sample_entry_id(session_id, sample)
        if "_speed" in sample:
            turn["_speed"] = sample["_speed"]
        turns.append(turn)

    if not turns:
        return None
    _stamp_prompt_anchors(turns, prompts)

    project = _project_from_repo_or_path(None, cwd or None)
    return {
        "tool": "dsh",
        "session_id": session_id,
        "display_name": title or first_user_preview or _fallback_display_name(session_id, project),
        "project": project,
        "is_review_session": False,
        "turns": turns,
    }


@lru_cache(maxsize=8)
def _load_dsh_sessions(signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    for path_str, mtime_ns, size in signature:
        raw = _parse_dsh_session_file(path_str, mtime_ns, size, pricing_sig)
        if not raw:
            continue
        # Duplicate physical files for one header id merge; the stable
        # per-sample event keys dedup the turns.
        grouped.setdefault(str(raw["session_id"]), []).append(
            ((path_str, mtime_ns, size), raw)
        )
    return _assemble_raw_sessions("dsh", pricing_sig, grouped)


def _dsh_session_parser_signature() -> dict[str, Any]:
    return {
        "parser": _session_file_parser_signature("_parse_dsh_session_file"),
        # The shared decoder owns framing and the usage-fold semantics, so its
        # versions bust stored rows when those change even if the parser
        # version above did not. Read through the module (not a from-imported
        # binding) so a bump — or a test patching dsh_log — takes effect here.
        "decoder": {
            "object": "tokdash.sources.dsh_log",
            "version": dsh_log.DSH_DECODER_VERSION,
            "accounting": dsh_log.DSH_ACCOUNTING_VERSION,
        },
        "cost_basis": _SESSION_COST_BASIS,
    }


def _dsh_sessions() -> Dict[str, Dict[str, Any]]:
    return _load_dsh_sessions(_dsh_session_signatures(), _pricing_signature())


def _grok_log_path() -> Path:
    return clientpaths.grok_home() / "logs" / "unified.jsonl"


def _grok_log_signature() -> tuple[tuple[str, int, int], ...]:
    """The unified log plus every summary.json: one append to the log changes
    its size, any summary touch changes its title/project inputs."""
    signatures: list[tuple[str, int, int]] = []
    log = _grok_log_path()
    try:
        st = log.stat()
        signatures.append((str(log), st.st_mtime_ns, st.st_size))
    except OSError:
        pass
    sessions_dir = clientpaths.grok_sessions_dir()
    if sessions_dir.is_dir():
        for path in sorted(sessions_dir.rglob("summary.json")):
            try:
                st = path.stat()
                signatures.append((str(path), st.st_mtime_ns, st.st_size))
            except OSError:
                continue
    return tuple(signatures)


def _grok_summaries() -> Dict[str, Dict[str, Any]]:
    """``info.id`` -> summary.json contents, first match wins.

    The URL-encoded cwd dir name is only a discovery key; the id inside the
    summary is the session identity (it equals the log's sid).
    """
    out: Dict[str, Dict[str, Any]] = {}
    sessions_dir = clientpaths.grok_sessions_dir()
    if not sessions_dir.is_dir():
        return out
    for path in sorted(sessions_dir.rglob("summary.json")):
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        sid = str(info.get("id") or "").strip()
        if not sid or sid in out:
            continue
        out[sid] = data
    return out


@lru_cache(maxsize=8)
def _load_grok_sessions(signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    log = _grok_log_path()
    if not log.is_file():
        return {}
    # The rows are GrokParser's own survivor set (iter_grok_usage_rows), so
    # the harness and Overview price the same rows and cannot drift.
    by_session: Dict[str, Dict[str, Any]] = {}
    for row in iter_grok_usage_rows(log):
        sid = str(row["sid"] or "").strip() or "grok:unattributed"
        raw = by_session.setdefault(
            sid,
            {
                "tool": "grok",
                "session_id": sid,
                "project": "unknown",
                "turns": [],
            },
        )
        bill = _billing_record(
            row["model"],
            "fresh-input",
            input_tokens=row["input_tokens"],
            output_tokens=row["output"],
            cache_read=row["cache_read"],
            cache_write=0,
        )
        turn = _build_turn(
            turn_index=len(raw["turns"]) + 1,
            timestamp_ms=row["timestamp_ms"],
            model=row["model"],
            tokens_in=row["input_tokens"],
            tokens_cache=row["cache_read"],
            tokens_out=row["output"],
            tokens_reasoning=0,
            bill=bill,
        )
        turn["_event_key"] = row["entry_id"]
        # Grok logs how long the turn had been running when this inference
        # finished, which places the prompt that started it exactly.
        if row.get("turn_start_ms"):
            turn["_prompt_ms"] = int(row["turn_start_ms"])
        raw["turns"].append(turn)

    summaries = _grok_summaries()
    for sid, raw in by_session.items():
        summary = summaries.get(sid)
        if not isinstance(summary, dict):
            continue
        info = summary.get("info") if isinstance(summary.get("info"), dict) else {}
        cwd = str(info.get("cwd") or "")
        if cwd:
            raw["project"] = _project_from_repo_or_path(None, cwd)
        title = _clean_display_name(summary.get("generated_title")) or _clean_display_name(
            summary.get("session_summary")
        )
        if title:
            raw["display_name"] = title
            raw["_display_name_explicit"] = True
    return by_session


def _grok_sessions() -> Dict[str, Dict[str, Any]]:
    return _load_grok_sessions(_grok_log_signature(), _pricing_signature())


def _reasonix_session_signatures() -> tuple[tuple[str, int, int], ...]:
    """Signatures for every Reasonix conversation log, sidecar metadata included.

    The parser reads two files per session — ``<id>.jsonl`` and its
    ``<id>.jsonl.meta`` — so both must drive change detection or a metadata-only
    edit (preview, model, revision) is never picked up by the caches or the
    persistent store. The sidecar is folded into the conversation log's slot:
    mtime takes the later of the two, size their sum. Both values are only ever
    hashed for change detection, never read back as file stats.
    """
    projects_dir = clientpaths.reasonix_projects_dir()
    if not projects_dir.exists():
        return ()
    sigs: list[tuple[str, int, int]] = []
    for path in projects_dir.glob("*/sessions/*.jsonl"):
        if path.name.endswith(".events.jsonl"):
            continue
        try:
            st = path.stat()
        except (FileNotFoundError, OSError):
            continue
        mtime_ns, size = st.st_mtime_ns, st.st_size
        try:
            meta_st = path.with_name(path.name + ".meta").stat()
        except (FileNotFoundError, OSError):
            pass
        else:
            mtime_ns = max(mtime_ns, meta_st.st_mtime_ns)
            size += meta_st.st_size
        sigs.append((str(path), mtime_ns, size))
    sigs.sort(key=lambda s: s[0])
    return tuple(sigs)


# Highest ``.meta`` schema Reasonix has written that this parser was read
# against. A newer file may move or rename the fields below, so it is skipped
# rather than parsed blind into wrong sessions.
_REASONIX_META_SCHEMA_MAX = 2


@lru_cache(maxsize=512)
def _parse_reasonix_session_file(path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()) -> Optional[Dict[str, Any]]:
    """One Reasonix session from ``<id>.jsonl`` plus its ``<id>.jsonl.meta``.

    Turns carry **zero tokens by design**. Nothing in the session file cluster
    records usage — the conversation log, the events log and the indexes were
    all inspected — and the daily stats log that does carries neither a session
    nor a turn id, so no non-heuristic join exists. Session Explorer therefore
    shows Reasonix structure (turns, timing, project, title) while Overview and
    Stats carry its real token totals from ReasonixParser.

    Turn timing is wall clock, not tokens. A turn's timestamp is the instant its
    work *finished*, which is what _active_intervals assumes ("an event's own
    generation time is part of the gap that ends at it"), so the cursor advances
    by each assistant step's ``workDurationMs`` before the turn is stamped. The
    user message that prompted the first turn is handed back as
    ``_prior_event_ms``; without it that first step's duration would fall off
    the front of the session, exactly as it does for tools that only log
    completion instants.
    """
    session_path = Path(path_str)
    if not session_path.exists():
        return None

    meta_path = session_path.with_name(session_path.name + ".meta")
    meta: Dict[str, Any] = {}
    if meta_path.exists():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            loaded = None
        if isinstance(loaded, dict):
            meta = loaded

    schema_version = meta.get("schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, (int, float)):
        schema_version = None
    if schema_version is not None and int(schema_version) > _REASONIX_META_SCHEMA_MAX:
        return None

    session_id = str(meta.get("id") or session_path.stem)
    default_model = str(meta.get("model") or "unknown")
    if "/" in default_model:
        _, default_model = default_model.split("/", 1)

    messages = []
    try:
        with session_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    messages.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return None

    cwd = ""
    first_user_preview = str(meta.get("preview") or "")
    turns: list[Dict[str, Any]] = []
    turn_index = 0
    # Wall-clock cursor: moved forward by each user message, then advanced past
    # every assistant step's own work so consecutive steps are timed apart by
    # exactly the work between them.
    cursor_ms: Optional[int] = None
    # The instant the first turn's work began, handed to the active-time model
    # so that turn's duration is not lost to the no-predecessor rule.
    first_work_start_ms: Optional[int] = None

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "system":
            content = str(msg.get("content") or "")
            match = re.search(r'Current workspace:\s*"([^"]+)"', content)
            if match:
                cwd = match.group(1)
        elif role == "user":
            if not first_user_preview:
                first_user_preview = str(msg.get("raw_content") or msg.get("content") or "").strip()
            created = _to_int(msg.get("createdAt")) or _parse_iso_to_ms(msg.get("createdAt"))
            # Only ever move the clock forward: a stale or malformed createdAt
            # must not rewind the session behind work already timed.
            if created and (cursor_ms is None or int(created) > cursor_ms):
                cursor_ms = int(created)
        elif role == "assistant":
            turn_index += 1
            if cursor_ms is None:
                cursor_ms = int(_mtime_ns // 1_000_000)
            if first_work_start_ms is None:
                first_work_start_ms = cursor_ms
            work_ms = _to_int(msg.get("workDurationMs"))
            if work_ms > 0:
                cursor_ms += work_ms
            bill = _billing_record(
                default_model,
                "split-cache-write",
                input_tokens=0,
                output_tokens=0,
                cache_read=0,
                cache_write=0,
            )
            turn = _build_turn(
                turn_index=turn_index,
                timestamp_ms=cursor_ms,
                model=default_model,
                tokens_in=0,
                tokens_cache=0,
                tokens_out=0,
                tokens_reasoning=0,
                bill=bill,
            )
            turn["_event_key"] = f"reasonix:{session_id}:{turn_index}"
            # Reasonix times each step itself, so active time can use the real
            # duration instead of inferring one from the gap to the next turn —
            # which would fold the user's thinking time in with the agent's work.
            if work_ms > 0:
                turn["_work_ms"] = work_ms
            turns.append(turn)

    if not turns:
        return None

    project = _project_from_repo_or_path(None, cwd or None)
    raw: Dict[str, Any] = {
        "tool": "reasonix",
        "session_id": session_id,
        "display_name": first_user_preview or _fallback_display_name(session_id, project),
        "project": project,
        "is_review_session": False,
        "turns": turns,
    }
    # Only when it precedes the first turn: an equal value would add a zero-length
    # interval, and a later one would invent work that never happened.
    if first_work_start_ms is not None and first_work_start_ms < turns[0]["timestamp_ms"]:
        raw["_prior_event_ms"] = first_work_start_ms
    return raw


@lru_cache(maxsize=8)
def _load_reasonix_sessions(signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    for path_str, mtime_ns, size in signature:
        raw = _parse_reasonix_session_file(path_str, mtime_ns, size, pricing_sig)
        if not raw:
            continue
        grouped.setdefault(str(raw["session_id"]), []).append(
            ((path_str, mtime_ns, size), raw)
        )
    return _assemble_raw_sessions("reasonix", pricing_sig, grouped)


def _reasonix_session_parser_signature() -> dict[str, Any]:
    return {
        "parser": _session_file_parser_signature("_parse_reasonix_session_file"),
        "cost_basis": _SESSION_COST_BASIS,
    }


def _reasonix_sessions() -> Dict[str, Dict[str, Any]]:
    return _load_reasonix_sessions(_reasonix_session_signatures(), _pricing_signature())


# ======================================================================
# WorkBuddy sessions: append-only transcripts, one file per session
#
# The same transcript set as WorkBuddyParser (the shared
# workbuddy_file_signatures scan), with per-row normalization delegated to
# the parser itself, so a vendor schema drift skips rows on both sides.
# ======================================================================


@_cached_session_parser()
def _parse_workbuddy_session_file(path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()) -> Optional[Dict[str, Any]]:
    """One transcript -> one raw session (file stem = session id).

    Raises _SessionFileUnavailable on open failure (mirror the claude file
    parser's raise) so a locked file is retried, not cached; None when no
    usage rows survive. One turn per billed model call (including function-call rows): an
    N-step tool loop yields N turns, matching the N entries the parser
    bills.
    """
    session_path = Path(path_str)
    session_id = session_path.stem
    project = "unknown"
    ai_title = ""
    turns = []
    prompts: list[tuple[Any, Optional[int]]] = []
    seen_call_ids: set = set()
    # Throwaway parser per file parse (one env read + list build, amortized
    # by the per-file lru_cache), so WORKBUDDY_DATA_DIR changes and test
    # monkeypatching always take effect.
    parser = WorkBuddyParser(_PRICING_DB)

    try:
        handle = session_path.open("r", encoding="utf-8")
    except OSError as exc:
        # A file held without share-read (the app itself, an AV, an indexer)
        # raises PermissionError on Windows; drop this file rather than
        # erroring the whole tool's session view. Raised, not returned, so
        # the failure is not cached against a signature that will never
        # change again.
        raise _SessionFileUnavailable(path_str) from exc
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except Exception:
                continue
            if not isinstance(record, dict):
                continue
            row_session = str(record.get("sessionId") or "").strip()
            if row_session:
                session_id = row_session
            # The project comes from the first row that carries a sessionId;
            # file-history-snapshot rows carry a coarser cwd and must not be
            # used.
            if project == "unknown" and row_session and record.get("cwd"):
                project = _project_from_repo_or_path(None, str(record.get("cwd")))
            if record.get("type") == "ai-title":
                title = _clean_display_name(record.get("aiTitle"))
                if title:
                    ai_title = title
                continue
            entry = parser._entry_from_row(record, seen_call_ids)
            if entry is None:
                # A user message is a prompt unless it billed (some builds put
                # usage on any row type, and those are calls, not prompts).
                if record.get("type") == "message" and record.get("role") == "user":
                    prompts.append((None, _to_int(record.get("timestamp")) or None))
                continue
            model = str(entry.get("model") or "unknown")
            fresh = int(entry.get("input", 0) or 0)
            cached = int(entry.get("cacheRead", 0) or 0)
            output = int(entry.get("output", 0) or 0)
            reasoning = int(entry.get("reasoning", 0) or 0)
            # The bill's output is the FULL completion (reasoning is billed
            # at the output rate); the displayed tokens_out excludes it.
            turn = _build_turn(
                turn_index=0,
                timestamp_ms=entry["timestamp"],
                model=model,
                tokens_in=fresh,
                tokens_cache=cached,
                tokens_out=output,
                tokens_reasoning=reasoning,
                bill=_billing_record(
                    model,
                    "fresh-input",
                    input_tokens=fresh,
                    output_tokens=output + reasoning,
                    cache_read=cached,
                    cache_write=0,
                ),
            )
            turn["_event_key"] = str(entry.get("entry_id") or "")
            turns.append(turn)

    turns.sort(key=lambda item: int(item.get("timestamp_ms", 0) or 0))
    for turn_index, turn in enumerate(turns, start=1):
        turn["turn_index"] = turn_index

    if not turns:
        return None
    _stamp_prompt_anchors(turns, prompts)

    return {
        "tool": "workbuddy",
        "session_id": session_id,
        "display_name": ai_title or _fallback_display_name(session_id, project),
        "project": project,
        "turns": turns,
    }


@_cached_session_aggregate()
def _load_workbuddy_sessions(signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()) -> Dict[str, Dict[str, Any]]:
    """Mirror _load_claude_sessions: per-file _parse_session_file, merge per
    session_id with _merge_raw_session; transient misses raise
    _PartialSessionView so the partial view is returned but never cached."""
    grouped: Dict[str, list[tuple[Any, Dict[str, Any]]]] = {}
    transient_miss = False
    for path_str, mtime_ns, size in signature:
        try:
            raw = _parse_session_file(
                _parse_workbuddy_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if raw:
            grouped.setdefault(str(raw["session_id"]), []).append(
                ((path_str, mtime_ns, size), raw)
            )
    sessions = _assemble_raw_sessions("workbuddy", pricing_sig, grouped)
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _workbuddy_sessions() -> Dict[str, Dict[str, Any]]:
    return _load_workbuddy_sessions(
        workbuddy_file_signatures(clientpaths.workbuddy_roots()),
        _pricing_signature(),
    )


# ======================================================================
# Qwen Code sessions (round 2): the append-only chat JSONL
#
# Same files, same record rules, same source-global uuid fold as the
# Overview parser: both sides scan through qwen_file_signatures (one TTL
# key) and read through qwen_row_from_record, so a record Overview skips
# cannot appear here and the bucket math cannot drift. Both halves use the
# same half-open window, so parity is exact, not approximate.
#
# /branch forks copy a session's records — uuids included — into the fork's
# file. The fold (earliest timestamp wins, STRICT less-than, so an
# equal-stamp copy keeps the first-discovered winner) runs globally BEFORE
# any grouping, matching QwenCodeParser._parse_all; the winner map carries
# (turn, meta, index) — the shape cline's by_id settled on — so a winning
# turn is attributed to the file its OWN copy came from, not whichever file
# was iterated last. Consequence: the fork's panel shows only the turns it
# newly generated; totals stay right either way and per-session attribution
# follows the store's rule, which is the point.
#
# Live-parse only, on purpose: qwen declares cross_file_stable_keys, and
# the store's earliest-timestamp ownership is a second fork-ownership rule.
# Implementing the dedupe twice — once in SQL, once in Python — is how
# Overview and Sessions would start disagreeing.
# ======================================================================


@_cached_session_parser()
def _parse_qwen_code_session_file(
    path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()
) -> Optional[tuple[list[Dict[str, Any]], Dict[str, Any]]]:
    """One chat file -> (turns, meta). Raises _SessionFileUnavailable so a
    transient miss is retried, never cached; None (from the wrapper) means the
    file was unreadable this attempt.

    The rows arrive unpriced (the shared reader is cost-free by design), so
    the "fresh-input" rule priced here is the ONLY price this path computes,
    and _pricing_sig in the cache key is what makes that safe after a pricing
    edit. Display mapping: Qwen's builder hardcodes cacheWrite to 0, so there
    is nothing to fold into tokens_in — unlike cline. Do not "fix" this to
    look like the other harnesses; there is no mapping choice to get wrong.
    """
    rows, meta = qwen_session_file(path_str, unavailable=_SessionFileUnavailable)
    turns: list[Dict[str, Any]] = []
    for entry_id, row in rows:
        turn = _build_turn(
            turn_index=0,
            timestamp_ms=row["timestamp"],
            model=row["model"],
            tokens_in=row["input"],
            tokens_cache=row["cacheRead"],
            tokens_out=row["output"],
            tokens_reasoning=row["reasoning"],
            bill=_billing_record(
                row["model"],
                "fresh-input",
                input_tokens=row["input"],
                output_tokens=row["output"],
                cache_read=row["cacheRead"],
                cache_write=0,
            ),
        )
        if "_speed" in row:
            turn["_speed"] = row["_speed"]
        turn['_event_key'] = entry_id or _entry_key(dict(row,source='qwen_code'))
        turns.append(turn)
    _stamp_prompt_anchors(turns, [(None, ms) for ms in meta.get("prompts") or ()])
    return turns, meta


@_cached_session_aggregate()
def _load_qwen_code_sessions(
    signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()
) -> Dict[str, Dict[str, Any]]:
    # (1) Global fold first (Reconciliation 3): one winner per "qwen:<uuid>"
    #     across the whole corpus, earliest timestamp, strict < — ties keep
    #     the first-encountered copy, settling on discovery order (the shared
    #     signature order, then row order within the file). Anonymous records
    #     (no uuid) append unconditionally, counted once per occurrence, as
    #     Overview does. Grouping before this fold would count forked history
    #     twice.
    winners: Dict[str, tuple] = {}   # entry_id -> (turn, meta, index)
    anonymous: list[tuple] = []      # (turn, meta, index)
    transient_miss = False
    for path_str, mtime_ns, size in signature:
        try:
            parsed = _parse_session_file(
                _parse_qwen_code_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if not parsed:
            continue
        turns, meta = parsed
        for index, turn in enumerate(turns):
            triple = (turn, meta, index)
            event_key = str(turn.get("_event_key") or "")
            if not event_key:
                anonymous.append(triple)
                continue
            prev = winners.get(event_key)
            if prev is None or int(turn["timestamp_ms"]) < int(prev[0]["timestamp_ms"]):
                winners[event_key] = triple

    # (2) Group the RETAINED winners by their own file's session_id. The
    #     map's insertion order is preserved deliberately: Overview returns
    #     list(by_id.values()) + anonymous off an insertion-ordered dict, and
    #     turn order inside a merged session inherits that.
    per_session: Dict[str, list[tuple]] = {}
    for triple in list(winners.values()) + anonymous:
        session_id = str(triple[1].get("session_id") or "unknown")
        per_session.setdefault(session_id, []).append(triple)

    sessions: Dict[str, Dict[str, Any]] = {}
    for session_id, triples in per_session.items():
        # One raw per file, merged through _merge_raw_session for the rare
        # session spanning several files (the reset flow); fold order decides
        # which file's preview names a merged session.
        per_file: Dict[int, Dict[str, Any]] = {}
        for turn, meta, _index in triples:
            file_raw = per_file.get(id(meta))
            if file_raw is None:
                project = _project_from_repo_or_path(None, meta.get("cwd") or None)
                preview = _clean_display_name(meta.get("preview"))
                file_raw = {
                    "tool": "qwen_code",
                    "session_id": session_id,
                    "display_name": preview or _fallback_display_name(session_id, project),
                    "project": project,
                    "turns": [],
                }
                per_file[id(meta)] = file_raw
            file_raw["turns"].append(turn)
        raw: Optional[Dict[str, Any]] = None
        for file_raw in per_file.values():
            file_raw["turns"].sort(
                key=lambda item: int(item.get("timestamp_ms", 0) or 0)
            )
            for turn_index, turn in enumerate(file_raw["turns"], start=1):
                turn["turn_index"] = turn_index
            raw = file_raw if raw is None else _merge_raw_session(raw, file_raw)
        if raw is not None:
            sessions[session_id] = raw
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _qwen_code_sessions() -> Dict[str, Dict[str, Any]]:
    # The shared TTL wrapper, not qwen_chat_file_signatures: one scan and one
    # invalidation clock for Overview and Sessions together.
    return _load_qwen_code_sessions(
        qwen_file_signatures(clientpaths.qwen_runtime_base()),
        _pricing_signature(),
    )


# ======================================================================
# minimax sessions
# ======================================================================
# MiniMax Code (mcode) keeps one dated directory per session: an append-only
# messages.jsonl beside a manifest.json that names the session. Turns are
# MiniMaxCodeParser's own assistant rows (_entry_from_row), folded across
# files by message_id the way its _parse_all folds them, so the Sessions tab
# and Overview price and date the same calls.
#
# Timing. Each row is appended when its message completes, but an assistant
# row's message.timestamp is stamped when the call *started* (the user row
# before it is typically ~100 ms earlier). The turn keeps that start, so it
# buckets on the same day as its Overview entry, and carries the finish as
# _done_ms: the toolResult row that follows it (stamped as the tool returns),
# or, for the transcript's final row, the file's mtime -- the moment that row
# was appended. A final answer followed by another prompt has no recorded
# finish and falls back to the gap rule.

# The harness writes the session's cwd into its system prompt and nowhere
# else on disk; llm-call.json is the request capture that carries it.
_MINIMAX_WORKDIR_RE = re.compile(r"working directory: ([^\r\n]+)")
# Beside each transcript: the session id is the manifest's, the project comes
# from the captured system prompt. Either can change without a transcript
# append, so both are part of the source signature.
_MINIMAX_META_FILES = ("manifest.json", "llm-call.json")


def _minimax_session_signatures() -> tuple[tuple[str, int, int], ...]:
    """MiniMaxCodeParser._file_signatures' transcripts, each followed by the
    metadata files of its session dir that exist."""
    signatures: list[tuple[str, int, int]] = []
    for path in clientpaths.minimax_code_session_files():
        try:
            st = path.stat()
        except OSError:
            continue
        signatures.append((str(path), int(st.st_mtime_ns), int(st.st_size)))
        for name in _MINIMAX_META_FILES:
            meta_path = path.parent / name
            try:
                meta_st = meta_path.stat()
            except OSError:
                continue
            signatures.append((str(meta_path), int(meta_st.st_mtime_ns), int(meta_st.st_size)))
    return tuple(signatures)


@lru_cache(maxsize=1024)
def _minimax_session_meta(session_dir: str, _meta_sig: tuple = ()) -> Dict[str, str]:
    """Session id (manifest) and cwd (system prompt) from beside the transcript.

    Keyed on the metadata files' signature, so a rewrite is picked up without a
    transcript append; callers copy the result rather than mutate it.
    """
    directory = Path(session_dir)
    session_id = ""
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    if isinstance(manifest, dict):
        session_id = str(manifest.get("sessionId") or "").strip()
    cwd = ""
    # Search the decoded prompt: in the raw JSON a Windows path's backslashes
    # are escaped, and a pattern stopping at them would read "C:".
    try:
        capture = json.loads((directory / "llm-call.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        capture = None
    system_prompt = capture.get("systemPrompt") if isinstance(capture, dict) else None
    if isinstance(system_prompt, str):
        match = _MINIMAX_WORKDIR_RE.search(system_prompt)
        if match:
            cwd = match.group(1).strip()
    return {"session_id": session_id or directory.name, "cwd": cwd}


def _minimax_prompt_text(message: Dict[str, Any]) -> str:
    """The user's own words: ``canonicalTextRange`` over the joined text blocks.

    The harness prepends system reminders to the prompt's text and records
    where the typed prompt sits inside it; without the range the preview
    would be the reminder.
    """
    content = message.get("content")
    texts = (
        [block.get("text") for block in content if isinstance(block, dict) and block.get("type") == "text"]
        if isinstance(content, list)
        else []
    )
    joined = "".join(text for text in texts if isinstance(text, str))
    span = message.get("canonicalTextRange")
    if isinstance(span, dict):
        start, end = _to_int(span.get("startOffset")), _to_int(span.get("endOffset"))
        # mcode is a Node app, so the offsets index UTF-16 code units: an
        # emoji counts twice. Identical to code points for BMP-only text.
        # surrogatepass: JSON.stringify writes a string cut mid-emoji as a
        # lone surrogate escape, which json.loads keeps and the strict codec
        # refuses; the decode below then drops the stray half.
        units = joined.encode("utf-16-le", "surrogatepass")
        if 0 <= start < end <= len(units) // 2:
            return units[2 * start : 2 * end].decode("utf-16-le", errors="ignore").strip()
    return _message_text_preview(message)


@_cached_session_parser()
def _parse_minimax_session_file(
    path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple = ()
) -> Optional[tuple[list[Dict[str, Any]], Dict[str, str]]]:
    """One messages.jsonl -> (turns, meta). Raises _SessionFileUnavailable on
    open failure so a locked file is retried rather than cached empty."""
    session_path = Path(path_str)
    parser = MiniMaxCodeParser(_PRICING_DB)
    # Overview's pass already warns once when the buckets stop being disjoint;
    # a second warning per transcript here would only repeat it.
    parser._drift_warned = True
    turns: list[Dict[str, Any]] = []
    prompts: list[tuple[Any, Optional[int]]] = []
    preview = ""
    # The newest assistant turn, until the row after it says when it finished.
    pending: Optional[Dict[str, Any]] = None
    try:
        handle = session_path.open("r", encoding="utf-8")
    except OSError as exc:
        raise _SessionFileUnavailable(path_str) from exc
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            stamp = _to_int(message.get("timestamp"))
            if pending is not None:
                if role == "toolResult" and stamp > pending["timestamp_ms"]:
                    pending["_done_ms"] = stamp
                pending = None
            if role == "user":
                if stamp > 0:
                    prompts.append((None, stamp))
                if not preview:
                    preview = _minimax_prompt_text(message)
                continue
            if role != "assistant":
                continue
            entry = parser._entry_from_row(record)
            if entry is None:
                continue
            input_t = int(entry["input"])
            cache_w = int(entry["cacheWrite"])
            turn = _build_turn(
                turn_index=len(turns) + 1,
                timestamp_ms=int(entry["timestamp"]),
                model=str(entry["model"]),
                tokens_in=input_t + cache_w,
                tokens_cache=int(entry["cacheRead"]),
                tokens_out=int(entry["output"]),
                tokens_reasoning=0,
                bill=_billing_record(
                    str(entry["model"]),
                    "split-cache-write",
                    input_tokens=input_t,
                    output_tokens=int(entry["output"]),
                    cache_read=int(entry["cacheRead"]),
                    cache_write=cache_w,
                ),
            )
            if entry["entry_id"]:
                turn["_event_key"] = entry["entry_id"]
            turns.append(turn)
            pending = turn
    if pending is not None:
        # The transcript ends on this call, so the file was last written when
        # it finished. Bounded by the idle cap: a later touch of the file (a
        # copy, a sync) must not stretch the call by hours.
        finished_ms = int(_mtime_ns) // 1_000_000
        if 0 < finished_ms - pending["timestamp_ms"] <= active_gap_cap_ms():
            pending["_done_ms"] = finished_ms
    if not turns:
        return None
    _stamp_prompt_anchors(turns, prompts)
    return turns, {"preview": preview}


@_cached_session_aggregate()
def _load_minimax_sessions(
    signature: tuple[tuple[str, int, int], ...], pricing_sig: tuple = ()
) -> Dict[str, Dict[str, Any]]:
    # One winner per message_id across every transcript, earliest timestamp,
    # ties to the first file in sorted-path order: MiniMaxCodeParser._parse_all's
    # fold, so a copied fork row is owned by the same session on both surfaces.
    winners: Dict[str, tuple] = {}
    anonymous: list[tuple] = []
    transient_miss = False
    transcripts: list[tuple[str, int, int]] = []
    meta_sigs: Dict[str, list[tuple[str, int, int]]] = {}
    for entry in signature:
        entry_path = Path(entry[0])
        if entry_path.name in _MINIMAX_META_FILES:
            meta_sigs.setdefault(str(entry_path.parent), []).append(tuple(entry))
        else:
            transcripts.append(entry)
    for path_str, mtime_ns, size in transcripts:
        try:
            parsed = _parse_session_file(
                _parse_minimax_session_file, path_str, mtime_ns, size, pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if not parsed:
            continue
        turns, file_meta = parsed
        session_dir = str(Path(path_str).parent)
        # One dict per transcript: the grouping below keys a file by its
        # meta's identity.
        meta = {
            **_minimax_session_meta(session_dir, tuple(meta_sigs.get(session_dir, ()))),
            "preview": file_meta.get("preview") or "",
        }
        for turn in turns:
            pair = (turn, meta)
            event_key = str(turn.get("_event_key") or "")
            if not event_key:
                anonymous.append(pair)
                continue
            prev = winners.get(event_key)
            if prev is None or int(turn["timestamp_ms"]) < int(prev[0]["timestamp_ms"]):
                winners[event_key] = pair

    per_file: Dict[str, Dict[int, Dict[str, Any]]] = {}
    for turn, meta in list(winners.values()) + anonymous:
        session_id = str(meta.get("session_id") or "unknown")
        files = per_file.setdefault(session_id, {})
        file_raw = files.get(id(meta))
        if file_raw is None:
            project = _project_from_repo_or_path(None, meta.get("cwd") or None)
            preview = _clean_display_name(meta.get("preview"))
            file_raw = files[id(meta)] = {
                "tool": "minimax",
                "session_id": session_id,
                "display_name": preview or _fallback_display_name(session_id, project),
                "project": project,
                "turns": [],
            }
        file_raw["turns"].append(turn)

    sessions: Dict[str, Dict[str, Any]] = {}
    for session_id, files in per_file.items():
        raw: Optional[Dict[str, Any]] = None
        for file_raw in files.values():
            file_raw["turns"].sort(key=lambda item: int(item.get("timestamp_ms", 0) or 0))
            for turn_index, turn in enumerate(file_raw["turns"], start=1):
                turn["turn_index"] = turn_index
            raw = file_raw if raw is None else _merge_raw_session(raw, file_raw)
        if raw is not None:
            sessions[session_id] = raw
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _minimax_sessions() -> Dict[str, Dict[str, Any]]:
    return _load_minimax_sessions(_minimax_session_signatures(), _pricing_signature())


# ======================================================================
# openclaw sessions
# ======================================================================
# OpenClaw is the odd one: it shares Overview's parse through the source's own
# signature-keyed corpus cache (openclaw.collect_session_corpus), so one cold
# pass per corpus change serves both tabs and the same global message-id
# dedupe decides the winner set in both. There is deliberately no per-file
# session parser and no second cache here; the build is split from the caching
# (build_openclaw_sessions is pure) because a corpus with an unreadable file
# must deliver a partial panel, and _SessionFileUnavailable escaping an
# aggregate would 500 the route (the aggregate decorator catches
# _PartialSessionView alone and the route guard catches only OSError and
# sqlite3.Error).


class _CorpusEvicted(Exception):
    """The corpus snapshot behind an aggregate cache key left openclaw._ENTRY_CACHE.

    A private sentinel, never a shared failure class: lru_cache stores values,
    not exceptions, so it cannot be memoized, and the try is local to
    _openclaw_sessions(), so it never reaches the route guard that turned a
    raised unavailable-error into a 500 for every other harness.
    """


def build_openclaw_sessions(
    snapshot, pricing_sig: tuple = ()
) -> Dict[str, Dict[str, Any]]:
    """Raw sessions from an OpenClaw corpus snapshot. Pure: no cache, no I/O,
    no exceptions for a partial corpus — both jobs belong to its callers.

    Groups the ALREADY globally-deduped rows by ``meta[row["file"]]``
    session_id, so the winner set is shared with Overview rather than
    recomputed. Display mapping matches Overview's own (openclaw.py:
    ``tokens_in = input_raw + cache_write``); the bill keeps cache_write
    separate so pricing keeps the split — a harness passing tokens_in =
    input_raw would price correctly while displaying fewer tokens than
    Overview, which is exactly what the parity gate catches. ``pricing_sig``
    is the cached wrapper's key, carried for symmetry; cost is computed from
    the live pricing DB at build time.
    """
    per_session: Dict[str, list] = {}
    for row in snapshot.rows:
        meta = snapshot.meta[row["file"]]  # collect() guarantees the key
        turn = _build_turn(
            turn_index=0,
            timestamp_ms=int(row["msg_dt"].timestamp() * 1000),
            model=row["model"],
            tokens_in=row["input_raw"] + row["cache_write"],
            tokens_cache=row["cache_read"],
            tokens_out=row["output"],
            tokens_reasoning=0,
            bill=_billing_record(
                row["model"],
                "split-cache-write-payload",
                input_tokens=row["input_raw"],
                output_tokens=row["output"],
                cache_read=row["cache_read"],
                cache_write=row["cache_write"],
                payload_fallback=row.get("payload_cost"),
            ),
        )
        entry_id = str(row.get("entry_id") or "")
        if entry_id:
            turn["_event_key"] = entry_id
        done_ms = _to_int(row.get("done_ms"))
        if done_ms > turn["timestamp_ms"]:
            turn["_done_ms"] = done_ms
        per_session.setdefault(str(meta.get("session_id") or ""), []).append(
            (turn, meta)
        )

    sessions: Dict[str, Dict[str, Any]] = {}
    for session_id, pairs in per_session.items():
        # One raw per file, merged through _merge_raw_session for the rare
        # session spanning several files (the reset flow); fold order is scan
        # order, so the FIRST file's preview names a merged session.
        per_file: Dict[int, Dict[str, Any]] = {}
        for turn, meta in pairs:
            file_raw = per_file.get(id(meta))
            if file_raw is None:
                # Deliberate deviation from every other harness: project is
                # the AGENT from the path, not the cwd — 5,611 of 5,632 files
                # on this corpus record the same cwd, so cwd grouping would
                # collapse the panel into one project. cwd is the fallback
                # only when the path has no agents segment.
                project = meta.get("agent") or _project_from_repo_or_path(
                    None, meta.get("cwd") or None
                )
                # The group's FIRST file names the session; later files carry
                # no name of their own, so _merge_raw_session's "existing or
                # new" can never pick a reset archive's preview over the
                # live file's (and with no preview anywhere, the fallback
                # still names it).
                preview = _clean_display_name(meta.get("preview")) if not per_file else ""
                file_raw = {
                    "tool": "openclaw",
                    "session_id": session_id,
                    "display_name": preview or (
                        _fallback_display_name(session_id, project) if len(per_file) == 0 else ""
                    ),
                    "project": project,
                    "turns": [],
                }
                per_file[id(meta)] = file_raw
            file_raw["turns"].append(turn)
        raw: Optional[Dict[str, Any]] = None
        metas = {id(meta): meta for _, meta in pairs}
        for meta_id, file_raw in per_file.items():
            file_raw["turns"].sort(
                key=lambda item: int(item.get("timestamp_ms", 0) or 0)
            )
            for turn_index, turn in enumerate(file_raw["turns"], start=1):
                turn["turn_index"] = turn_index
            # A file's prompts time only that file's turns.
            _stamp_prompt_anchors(
                file_raw["turns"],
                [(None, ms) for ms in metas[meta_id].get("prompts") or ()],
            )
            raw = file_raw if raw is None else _merge_raw_session(raw, file_raw)
        if raw is not None:
            sessions[session_id] = raw
    return sessions


@_cached_session_aggregate(maxsize=2)
def _load_openclaw_sessions(
    corpus_signature: tuple, pricing_sig: tuple = ()
) -> Dict[str, Dict[str, Any]]:
    """The caching wrapper over build_openclaw_sessions.

    Resolves the corpus by bare _ENTRY_CACHE lookup — no glob, no stat, no
    second collection: a glob plus stat is 60-67 ms and a warm collect is
    75 ms on this corpus, so re-collecting here would pay the tree walk on
    every aggregate miss and make the cache key's claim a lie. The lookup
    cannot miss in the normal case (the snapshot was cached under this exact
    signature microseconds earlier); when _ENTRY_CACHE_MAX evicts between the
    two calls, raise the private sentinel rather than recollect — recollecting
    inside the wrapper would cache the CURRENT corpus under the OLD signature,
    a wrong-key entry that outlives the eviction and answers future requests
    for a corpus that no longer exists. maxsize=2, not the default 8: 68k
    billed turn dicts measured 62 MB, so eight stale corpus signatures would
    pin close to half a gigabyte.
    """
    snapshot = openclaw_source.corpus_for_signature(corpus_signature)
    if snapshot is None:
        raise _CorpusEvicted()
    return build_openclaw_sessions(snapshot, pricing_sig)


def _openclaw_sessions() -> Dict[str, Dict[str, Any]]:
    # Exactly one collection per request either way, shared with Overview's
    # live path through openclaw._ENTRY_CACHE.
    snapshot = openclaw_source.collect_session_corpus(
        glob.glob(clientpaths.openclaw_agent_sessions_glob())
    )
    if snapshot.failed:
        # Partial panel, uncached by design: never memoize a view built over
        # an incomplete corpus, never raise from here (Integration 2a is why
        # raising from the aggregate path 500s instead of degrading). A
        # partial response sits in the ROUTE cache for up to CACHE_TTL like
        # every _PartialSessionView does — shared behavior, pinned by test.
        return build_openclaw_sessions(snapshot, _pricing_signature())
    try:
        return _load_openclaw_sessions(snapshot.signature, _pricing_signature())
    except _CorpusEvicted:
        # The fresh snapshot is already in hand: build once, uncached, and
        # nothing else.
        return build_openclaw_sessions(snapshot, _pricing_signature())


# ======================================================================
# qoder_cli sessions
# ======================================================================
# Qoder CLI bills one request across two streams (transcripts carry the
# credits, segment logs carry the token buckets, joined on request_id), so
# this harness re-derives NOTHING about the merge: candidate builders, the
# global first-write-wins fold, the segment-wins-token rule and the
# credits-vs-pricing billing split all live in the shared module functions
# of sources/coding_tools.py. The fold below iterates the shared signature
# in discovery order — the same order the Overview parser folds in — so
# both sides resolve a duplicate request id to the same winner. The failure
# handling is deliberately asymmetric with Overview: the token path aborts
# the whole source on one unreadable file because sync_source computes every
# row before deleting the stored corpus, while here a locked file becomes a
# per-file _SessionFileUnavailable and the rest of the panel still renders.


@_cached_session_parser()
def _parse_qoder_cli_session_file(
    path_str: str,
    _mtime_ns: int,
    _size: int,
    _pricing_sig: tuple,
    window: Optional[int],
    windows_sig: tuple,
) -> Optional[list[Dict[str, Any]]]:
    """One stream file -> its candidate list, through the shared builder.

    The window belongs in THIS key, not just the aggregate's:
    QODER_CLI_CONTEXT_WINDOW changes the candidate buckets themselves
    (context_usage_ratio recovers zero input at it), and an aggregate-only
    invalidation would serve pre-change candidates from the per-file cache
    until someone flipped the env on a warm process. ``windows_sig`` is the
    same story for run-log evidence: it keys the per-file cache as a sorted
    tuple and is turned back into a dict here, so Overview and this loader
    resolve a model's window identically or not at all. It carries no
    default: an omitted table is a real behavior change (every per-model
    window unread), so a caller that forgets it must fail loudly rather than
    cache empty candidates under a key that claims the table was consulted. Candidates carry no
    cost — pricing happens at merge time in the aggregate — so this parser
    is the pricing-independent one; its reload_pricing_db clear is memory
    and consistency, not staleness. OSError is translated to
    _SessionFileUnavailable HERE, at the Sessions boundary, not in the
    source (whose _parse_all must keep aborting whole-source).
    """
    try:
        return qoder_cli_file_candidates(Path(path_str), window, dict(windows_sig))
    except OSError as exc:
        raise _SessionFileUnavailable(path_str) from exc


@_cached_session_parser()
def _qoder_cli_prompt_times(path_str: str, _mtime_ns: int, _size: int) -> tuple[str, tuple[int, ...]]:
    """(session id, prompt instants) for one stream file.

    Separate from the candidate builder, which keeps billing records only: a
    transcript's ``user`` records (tool results excluded) and a segment's
    ``turn.started`` events are where each turn's work began. The session id
    is derived from the path exactly as the candidates derive it.
    """
    path = Path(path_str)
    is_segment = "segments" in path.parts
    session_id = path.parent.parent.name if is_segment else path.stem
    marker = '"turn.started"' if is_segment else '"user"'
    times: list[int] = []
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError as exc:
        raise _SessionFileUnavailable(path_str) from exc
    with handle:
        for line in handle:
            if marker not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if is_segment:
                if obj.get("type") == "turn.started":
                    stamp = _parse_iso_to_ms(obj.get("ts"))
                else:
                    continue
            else:
                message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                if obj.get("type") != "user" or _claude_is_tool_result(message):
                    continue
                stamp = _parse_iso_to_ms(obj.get("timestamp"))
            if stamp:
                times.append(int(stamp))
    return session_id, tuple(times)


@_cached_session_aggregate()
def _load_qoder_cli_sessions(
    file_sig: tuple,
    runtime_sig: tuple,
    pricing_sig: tuple = (),
) -> Dict[str, Dict[str, Any]]:
    # (1) The global fold, in file_sig order = _discovered_files order (the
    #     shared signer keeps it verbatim, which is what first-write-wins
    #     depends on). One winner per rid per candidate type across ALL
    #     roots, exactly as _parse_all does it; a per-session or per-root
    #     dedupe would change which candidate wins and the tokens.
    rate_override, window, windows_sig = runtime_sig
    effective_rate = qoder_cli_effective_rate(rate_override)
    transcript_cands: Dict[str, Dict[str, Any]] = {}
    segment_cands: Dict[str, Dict[str, Any]] = {}
    # rid -> (session_id, project, family): when a rid appears in both
    # families the transcript's attribution wins; a disagreement is a Qoder
    # rename, not a reason to split the entry.
    provenance: Dict[str, tuple] = {}
    transient_miss = False
    for path_str, mtime_ns, size in file_sig:
        try:
            # Through the helper, never .raising directly: a replaced plain
            # callable must degrade to the ordinary call, not crash the view.
            cands = _parse_session_file(
                _parse_qoder_cli_session_file, path_str, mtime_ns, size,
                pricing_sig, window, windows_sig,
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if not cands:
            continue
        for cand in cands:
            rid = cand["rid"]
            prev = provenance.get(rid)
            if cand["family"] == "segment":
                if rid not in segment_cands:
                    segment_cands[rid] = cand["cand"]
                    if prev is None or prev[2] != "transcript":
                        provenance[rid] = (
                            cand["session_id"], cand["project"], "segment",
                        )
            elif rid not in transcript_cands:
                transcript_cands[rid] = cand["cand"]
                if prev is not None and prev[2] == "segment" and prev[0] != cand["session_id"]:
                    logger.debug(
                        "tokdash qoder_cli: rid %s disagrees on session (%s vs %s); "
                        "keeping the transcript's",
                        rid, prev[0], cand["session_id"],
                    )
                provenance[rid] = (cand["session_id"], cand["project"], "transcript")

    # (2) Merge through the shared resolver, in the parser's own order
    #     (transcript rids first, each consuming its segment twin, then the
    #     segment-only tail) so the entry sequence — and therefore the
    #     display order inside a session — cannot drift either.
    per_session: Dict[str, list] = {}
    session_project: Dict[str, str] = {}

    def _collect(rid: str, entry: Optional[Dict[str, Any]]) -> None:
        if entry is None:
            return
        session_id, project, _family = provenance[rid]
        bill = _billing_record(
            entry["model"],
            "split-cache-write",
            input_tokens=entry["input"],
            output_tokens=entry["output"],
            cache_read=entry["cacheRead"],
            cache_write=entry["cacheWrite"],
            # Credit rows carry the provider's own figure: _turn_cost returns
            # `fixed` without consulting the rule, so a pricing-file edit
            # cannot move them — the same fixed-vs-pricing split Overview's
            # usage_billing_fixed/usage_billing_pricing pair already makes.
            fixed_cost=entry["cost"] if entry["costAuthoritative"] else None,
        )
        turn = _build_turn(
            turn_index=0,
            timestamp_ms=entry["timestamp"],
            model=entry["model"],
            # Display map: _build_turn has no cacheWrite field, and Qoder
            # segments DO carry cache writes, so tokens_in folds them in —
            # passing tokens_in = input would price correctly while
            # displaying fewer tokens than Overview.
            tokens_in=entry["input"] + entry["cacheWrite"],
            tokens_cache=entry["cacheRead"],
            tokens_out=entry["output"],
            tokens_reasoning=0,
            bill=bill,
        )
        turn["_event_key"] = entry["entry_id"]
        per_session.setdefault(session_id, []).append(turn)
        session_project.setdefault(session_id, project)

    remaining = dict(segment_cands)
    for rid, tcand in transcript_cands.items():
        _collect(rid, qoder_cli_merged_entry(
            _PRICING_DB, "qoder_cli", rid, tcand, remaining.pop(rid, None), effective_rate
        ))
    for rid, scand in remaining.items():
        _collect(rid, qoder_cli_merged_entry(
            _PRICING_DB, "qoder_cli", rid, None, scand, effective_rate
        ))

    prompts_by_session: Dict[str, list[tuple[Any, Optional[int]]]] = {}
    for path_str, mtime_ns, size in file_sig:
        found = _qoder_cli_prompt_times(path_str, mtime_ns, size)
        if found is None:
            continue
        prompt_session, times = found
        prompts_by_session.setdefault(prompt_session, []).extend((None, ms) for ms in times)

    sessions: Dict[str, Dict[str, Any]] = {}
    for session_id, turns in per_session.items():
        turns.sort(key=lambda item: int(item.get("timestamp_ms", 0) or 0))
        for turn_index, turn in enumerate(turns, start=1):
            turn["turn_index"] = turn_index
        _stamp_prompt_anchors(turns, prompts_by_session.get(session_id, ()))
        sessions[session_id] = {
            "tool": "qoder_cli",
            "session_id": session_id,
            # Deliberate deviation from the majority convention: Qoder CLI
            # persists no title in either stream, and _fallback_display_name
            # returns the project when given one — so the conventional call
            # would print the sanitized project directory as the NAME of
            # every session on this machine. With an empty project the short
            # id discriminates, and the project already has its own column.
            "display_name": _fallback_display_name(session_id, ""),
            # Verbatim: the segment project dir is a sanitized cwd, the
            # mapping is not injective, and any separator inserted by a
            # guessed inverse names a path that never existed.
            "project": session_project.get(session_id, ""),
            "turns": turns,
        }
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _qoder_cli_sessions() -> Dict[str, Dict[str, Any]]:
    roots = clientpaths.qoder_cli_roots()
    return _load_qoder_cli_sessions(
        qoder_cli_file_signatures(roots),
        qoder_cli_runtime_signature(roots),
        _pricing_signature(),
    )


# ======================================================================
# ZCode sessions (phase 2): the live native-DB group
#
# Reads the same WAL-mode SQLite DB as the usage parser, through the
# shared zcode_snapshot context manager - never the source file.
# turn_usage rows are the candidate turns; a candidate becomes a token
# turn only when one of its model_usage rows survives the phase-1
# token-presence guard, otherwise it is an activity event (measured
# work without billable tokens). Read failures raise ZCodeReadError
# instead of returning {}, so no layer (warmer, /api/sessions response
# cache, /api/session 404s, active time) can cache a broken read as an
# empty one; a legitimate empty (no DB, or no turn_usage table) IS
# cached - the file signature changes when the DB appears.
# ======================================================================


class ZCodeReadError(RuntimeError):
    """A transient failure reading the live ZCode database."""


# Max (window) entries kept in the loader result cache, mirroring the
# phase-1 parser cache cap.
_ZCODE_SESSIONS_CACHE_MAX = 32

_zcode_sessions_cache: Dict[tuple, Dict[str, Dict[str, Any]]] = {}
_zcode_sessions_cache_sig: tuple = ()
_zcode_sessions_cache_lock = threading.Lock()


def _zcode_db_signature() -> tuple:
    # db + -wal + -shm: the invalidation signature must see checkpoints
    # (they rewrite the -shm) even though the snapshot copies only db +
    # -wal, mirroring ZCodeParser._file_signatures.
    db_path = clientpaths.zcode_db_path()
    if not db_path.exists():
        return ()
    out: list[tuple[str, int, int]] = []
    for candidate in (
        db_path,
        Path(str(db_path) + "-wal"),
        Path(str(db_path) + "-shm"),
    ):
        try:
            st = candidate.stat()
            out.append((str(candidate), st.st_mtime_ns, st.st_size))
        except (FileNotFoundError, OSError):
            continue
    return tuple(out)


def _zcode_turn_event_ms(row: sqlite3.Row) -> int:
    # The turn's single event timestamp: the completion instant, or the
    # start for a turn that has not completed. SQL windowing, ordering,
    # boundary lookups and the emitted timestamp_ms all use it, so the
    # loader's window and _summarize_session's re-filter agree by
    # construction.
    return int(row["completed_at"] if row["completed_at"] is not None else row["started_at"])


def _zcode_row_buckets(row: sqlite3.Row) -> Optional[tuple]:
    # The phase-1 per-row accounting (ZCodeParser._build_entry), shared
    # so sessions and Overview can never drift: input_tokens is
    # inclusive of the cached slice (subtract once), and output_tokens
    # includes reasoning (z.ai bills reasoning at the output rate, so
    # cost uses the full output while display keeps a disjoint
    # output/reasoning split). Returns
    # (model_id, input_t, cache_read, cache_write, billed_output,
    # display_output, reasoning); None for a row with no billable
    # tokens or no model, matching the parser's guard.
    model = str(row["model_id"] or "").strip()
    if not model:
        return None
    input_total = int(row["input_tokens"] or 0)
    cache_r = int(row["cache_read_input_tokens"] or 0)
    cache_w = int(row["cache_creation_input_tokens"] or 0)
    output_total = int(row["output_tokens"] or 0)
    reasoning = int(row["reasoning_tokens"] or 0)
    if input_total == 0 and output_total == 0 and cache_r == 0 and cache_w == 0 and reasoning == 0:
        return None
    input_t = max(0, input_total - cache_r)
    if reasoning > output_total:
        # The subset assumption is broken for this row: treat the two
        # as disjoint for BOTH display and billing.
        billed_output = output_total + reasoning
        display_output = output_total
    else:
        billed_output = output_total
        display_output = output_total - reasoning
    return (model, input_t, cache_r, cache_w, billed_output, display_output, reasoning)


def _zcode_load_sessions(
    conn: sqlite3.Connection,
    since_ms: Optional[int],
    until_ms: Optional[int],
) -> Dict[str, Dict[str, Any]]:
    lo = 0 if since_ms is None else int(since_ms)
    hi = 9999999999999 if until_ms is None else int(until_ms)
    cur = conn.cursor()

    # Query 1 - every in-window top-level turn row (set A). The token
    # vs activity split happens in Python once the model rows are in
    # hand, so zero-token turns are not lost before billing is known.
    cur.execute(
        """
        SELECT s.id AS session_id, s.title, s.directory,
               t.turn_id, t.status, t.started_at, t.completed_at,
               t.duration_ms, t.model_request_count, t.model_retry_count,
               t.tool_call_count, t.error_type, t.error_code
        FROM turn_usage t
        JOIN session s ON s.id = t.session_id
        WHERE s.parent_id IS NULL
          AND COALESCE(t.completed_at, t.started_at) >= ?
          AND COALESCE(t.completed_at, t.started_at) < ?
        ORDER BY COALESCE(t.completed_at, t.started_at), t.started_at
        """,
        (lo, hi),
    )
    turn_rows = cur.fetchall()

    sessions: Dict[str, Dict[str, Any]] = {}

    def _ensure(session_id: str, title: Any, directory: Any) -> Dict[str, Any]:
        raw = sessions.get(session_id)
        if raw is None:
            raw = {
                "tool": "zcode",
                "session_id": session_id,
                "display_name": _clean_display_name(title),
                "project": _project_from_repo_or_path(None, directory),
                "is_review_session": False,
                "turns": [],
                "_activity_events": [],
            }
            sessions[session_id] = raw
        return raw

    # Query 2 - the selected turns' model rows, by (session_id,
    # turn_id) rather than a second date window: a retry belonging to a
    # selected turn can cross the window edge, and the turn is billed
    # atomically. Chunked to stay under SQLite's bind-parameter limit.
    model_by_key: Dict[tuple, list] = {}
    if turn_rows:
        pairs = [(str(r["session_id"]), str(r["turn_id"])) for r in turn_rows]
        for start in range(0, len(pairs), 400):
            chunk = pairs[start : start + 400]
            cur.execute(
                f"""
                SELECT session_id, turn_id, model_id,
                       input_tokens, output_tokens, reasoning_tokens,
                       cache_read_input_tokens, cache_creation_input_tokens
                FROM model_usage
                WHERE (session_id, turn_id) IN ({", ".join("(?, ?)" for _ in chunk)})
                """,
                [value for pair in chunk for value in pair],
            )
            for row in cur.fetchall():
                model_by_key.setdefault(
                    (str(row["session_id"]), str(row["turn_id"])), []
                ).append(row)

    for row in turn_rows:
        session_id = str(row["session_id"])
        raw = _ensure(session_id, row["title"], row["directory"])
        e_ms = _zcode_turn_event_ms(row)
        duration_ms = row["duration_ms"]
        buckets = [
            b
            for b in (
                _zcode_row_buckets(m)
                for m in model_by_key.get((session_id, str(row["turn_id"])), [])
            )
            if b is not None
        ]
        if not buckets:
            # No billable model row: an activity event, not a token
            # event. Its measured work still counts in active time.
            work = None if duration_ms is None else int(duration_ms or 0)
            raw["_activity_events"].append((e_ms, work))
            continue

        groups: Dict[str, list] = {}
        for b in buckets:
            groups.setdefault(b[0], []).append(b)

        tokens_in = tokens_cache = tokens_out = tokens_reasoning = 0
        bills: list = []
        group_totals: Dict[str, int] = {}
        for model_id, rows in groups.items():
            input_t = sum(r[1] for r in rows)
            cache_r = sum(r[2] for r in rows)
            cache_w = sum(r[3] for r in rows)
            billed = sum(r[4] for r in rows)
            display = sum(r[5] for r in rows)
            reasoning = sum(r[6] for r in rows)
            # split-cache-write bills get_cost(model, input, output,
            # cache_read, cache_write) - phase 1's cost expression,
            # with reasoning billed inside the full output.
            bills.append(
                _billing_record(
                    model_id,
                    "split-cache-write",
                    input_tokens=input_t,
                    output_tokens=billed,
                    cache_read=cache_r,
                    cache_write=cache_w,
                )
            )
            # Displayed input includes the cache write (the Overview
            # display convention); billing input stays input_t with
            # cache_write passed separately to the rule.
            tokens_in += input_t + cache_w
            tokens_cache += cache_r
            tokens_out += display
            tokens_reasoning += reasoning
            group_totals[model_id] = input_t + cache_w + cache_r + display + reasoning

        turn = _build_turn(
            turn_index=len(raw["turns"]) + 1,
            timestamp_ms=e_ms,
            model=max(group_totals.items(), key=lambda kv: kv[1])[0],
            tokens_in=tokens_in,
            tokens_cache=tokens_cache,
            tokens_out=tokens_out,
            tokens_reasoning=tokens_reasoning,
            bills=bills,
        )
        turn["_event_key"] = f"zcode:{session_id}:{row['turn_id']}"
        if duration_ms is not None and int(duration_ms or 0) > 0:
            turn["_work_ms"] = int(duration_ms)
        # Turn-level status/counts/error fields, exposed on the API
        # response; the v1 modal renders the standard token fields only.
        turn["status"] = str(row["status"] or "")
        turn["model_request_count"] = int(row["model_request_count"] or 0)
        turn["model_retry_count"] = int(row["model_retry_count"] or 0)
        turn["tool_call_count"] = int(row["tool_call_count"] or 0)
        turn["error_type"] = row["error_type"]
        turn["error_code"] = row["error_code"]
        raw["turns"].append(turn)

    # True set-A: the sessions Query 1 selected. Snapshot before Query 3
    # because it adds set-B sessions to the dict.
    set_a = list(sessions)

    # Query 3 - next boundary: the nearest FINALIZED turn per top-level
    # session at/after until_ms, selected in SQL. The ROW_NUMBER window
    # scans the qualifying rows once and returns exactly one row per
    # session (a correlated MIN would rescan a long session's turns per
    # outer row). The tie order resolves equal completion instants to
    # the longest positive duration_ms - all tied intervals share the
    # same end, so the longest subsumes its twins and a zero-duration
    # row cannot hide a measured boundary - with turn_id as a final
    # determinism key. A still-running turn has no measurable work yet.
    # For a session with in-window turns (set A) this is the gap anchor
    # (plus its measured work when recorded); for a session without any
    # (set B) it enters the raw dict (activity-only) iff its measured
    # work overlaps the window. The nearest next turn is the only one
    # that can matter: later same-session turns start after it
    # completes, so their clipped in-window part is empty.
    if until_ms is not None:
        cur.execute(
            """
            SELECT session_id, title, directory, completed_at, duration_ms
            FROM (
                SELECT t.session_id, s.title, s.directory,
                       t.completed_at, t.duration_ms,
                       ROW_NUMBER() OVER (
                           PARTITION BY t.session_id
                           ORDER BY t.completed_at,
                                    CASE WHEN t.duration_ms > 0
                                         THEN t.duration_ms ELSE -1 END DESC,
                                    t.turn_id
                       ) AS rn
                FROM turn_usage t
                JOIN session s ON s.id = t.session_id
                WHERE s.parent_id IS NULL
                  AND t.completed_at >= ?
            )
            WHERE rn = 1
            ORDER BY session_id
            """,
            (hi,),
        )
        for row in cur.fetchall():
            session_id = str(row["session_id"])
            e_ms = int(row["completed_at"])
            work = None if row["duration_ms"] is None else int(row["duration_ms"] or 0)
            raw = sessions.get(session_id)
            if raw is None:
                # Set B: no in-window turns. A lone UNMEASURED boundary
                # event measures no interval (the contract every other
                # tool has), so only a measured overlap earns a raw
                # session.
                if not work or e_ms - work >= hi:
                    continue
                raw = _ensure(session_id, row["title"], row["directory"])
            raw["_next_event_ms"] = e_ms
            if work:
                raw["_next_work_ms"] = work

    # Query 4 - prior boundary, set-A sessions only (a set-B session's
    # prior work ends before the window and clips to empty). E < lo is
    # exact (E < lo implies started_at < lo). The IN list restricts the
    # scan to set-A sessions, and the ROW_NUMBER window picks each
    # session's latest prior turn in SQL - one row per session, so a
    # long-lived session does not re-materialize its history on every
    # request. Same tie order as Query 3. Chunked like Query 2 for the
    # bind limit.
    if since_ms is not None and set_a:
        for start in range(0, len(set_a), 400):
            chunk = set_a[start : start + 400]
            cur.execute(
                f"""
                SELECT session_id, started_at, completed_at, duration_ms
                FROM (
                    SELECT t.session_id, t.started_at, t.completed_at,
                           t.duration_ms,
                           ROW_NUMBER() OVER (
                               PARTITION BY t.session_id
                               ORDER BY COALESCE(t.completed_at, t.started_at) DESC,
                                        CASE WHEN t.duration_ms > 0
                                             THEN t.duration_ms ELSE -1 END DESC,
                                        t.turn_id
                           ) AS rn
                    FROM turn_usage t
                    WHERE t.session_id IN ({", ".join("?" * len(chunk))})
                      AND COALESCE(t.completed_at, t.started_at) < ?
                )
                WHERE rn = 1
                """,
                (*chunk, lo),
            )
            for row in cur.fetchall():
                raw = sessions[str(row["session_id"])]
                e_ms = int(
                    row["completed_at"]
                    if row["completed_at"] is not None
                    else row["started_at"]
                )
                raw["_prior_event_ms"] = e_ms
                if row["duration_ms"] is not None and int(row["duration_ms"] or 0) > 0:
                    raw["_prior_work_ms"] = int(row["duration_ms"])

    # Activity-only sessions (no token turns): precompute their
    # intervals so get_sessions_data and _active_time_window can count
    # their work even though _summarize_session returns None for them.
    cap_ms = active_gap_cap_ms()
    for raw in sessions.values():
        if not raw["turns"]:
            raw["_activity_intervals"] = _session_active_intervals(
                raw, cap_ms, since_ms, until_ms
            )

    return sessions


def _zcode_sessions(
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    global _zcode_sessions_cache_sig
    sig = (_zcode_db_signature(), _pricing_signature())
    key = (since_ms, until_ms)
    # Signature validation and the cache lookup are one critical
    # section (the phase-1 algorithm): a concurrent collector must not
    # clear and repopulate the cache between them.
    with _zcode_sessions_cache_lock:
        if sig != _zcode_sessions_cache_sig:
            _zcode_sessions_cache.clear()
            _zcode_sessions_cache_sig = sig
        cached = _zcode_sessions_cache.get(key)
    if cached is not None:
        return cached

    db_path = clientpaths.zcode_db_path()
    if not db_path.exists():
        # Legitimate empty: no ZCode DB on this machine. Cached; the
        # signature changes when the DB appears.
        return _zcode_store(sig, key, {})

    raw_sessions: Dict[str, Dict[str, Any]]
    try:
        with zcode_snapshot(db_path) as snap:
            conn = snap.conn
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            # Tri-state probe over BOTH required tables: an absent (or
            # partially migrated) schema is a legitimate empty success,
            # a probe error is a failed read (never an "absent table").
            cur.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name IN ('turn_usage', 'model_usage')"
            )
            tables = {row[0] for row in cur.fetchall()}
            if tables != {"turn_usage", "model_usage"}:
                raw_sessions = {}
            else:
                raw_sessions = _zcode_load_sessions(conn, since_ms, until_ms)
    except (ZCodeSnapshotError, sqlite3.Error) as error:
        # A transient failure: a restored permission or cleared SQLite
        # error may not change the file signatures, so the result must
        # not be cached - and it must not be mistaken for an empty
        # result at any layer, so raise.
        raise ZCodeReadError(f"ZCode session read failed: {error}") from error

    if snap.close_failed:
        # The read completed but the snapshot could not be closed:
        # return the data, never cache it (the phase-1 close-failure
        # contract, shared with the usage parser).
        return raw_sessions
    return _zcode_store(sig, key, raw_sessions)


def _zcode_store(
    sig: tuple, key: tuple, raw_sessions: Dict[str, Dict[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    global _zcode_sessions_cache, _zcode_sessions_cache_sig
    # Recheck under the lock: if a concurrent call advanced the
    # signature while we were reading, this result belongs to the old
    # signature and must not be stored under the new one (it is still
    # returned for this request).
    with _zcode_sessions_cache_lock:
        if sig == _zcode_sessions_cache_sig:
            if len(_zcode_sessions_cache) >= _ZCODE_SESSIONS_CACHE_MAX:
                _zcode_sessions_cache.clear()
            _zcode_sessions_cache[key] = raw_sessions
    return raw_sessions


# ---------------------------------------------------------------------------
# Qoder IDE (live SQLite DB, single file; zcode_snapshot read path)
#
# Reads the same local.db as QoderIdeParser through the shared
# zcode_snapshot - never the source file. One chat_message row is one
# model call; the row guard/clamp/model logic lives in
# QoderIdeParser._row_buckets, so Overview and Sessions cannot drift.
# Read failures raise QoderReadError instead of returning {} (the
# ZCode contract): no layer can cache a broken read as an empty one,
# and /api/sessions surfaces it as a 500 the next poll retries. A
# legitimate empty (no DB, or no chat_message table) IS cached - the
# signature changes when the DB appears.
# ---------------------------------------------------------------------------


class QoderReadError(RuntimeError):
    """A transient failure reading the live Qoder IDE database."""


# Max (window) entries kept in the loader result cache, mirroring ZCode.
_QODER_SESSIONS_CACHE_MAX = 32

_qoder_sessions_cache: Dict[tuple, Dict[str, Dict[str, Any]]] = {}
_qoder_sessions_cache_sig: tuple = ()
_qoder_sessions_cache_lock = threading.Lock()


def _qoder_db_signature() -> tuple:
    # The exact signature set QoderIdeParser._file_signatures signs:
    # db + -wal, the live -shm excluded on purpose.
    db_path = clientpaths.qoder_ide_db_path()
    if db_path is None or not db_path.exists():
        return ()
    return zcode_snapshot_signatures(db_path)


def _qoder_load_sessions(
    conn: sqlite3.Connection,
    since_ms: Optional[int],
    until_ms: Optional[int],
) -> Dict[str, Dict[str, Any]]:
    """One query: in-window chat_message rows with their session title and
    project. Half-open window on gmt_create; the bind defaults copy
    _zcode_load_sessions (the "all" window arrives as (None, None))."""
    lo = 0 if since_ms is None else int(since_ms)
    hi = 9999999999999 if until_ms is None else int(until_ms)
    cur = conn.cursor()
    # chat_session is the optional side of the join: the parser never
    # needs it, so a DB that has only chat_message is a legitimate shape
    # and names fall back (the parser-side rows still all count).
    cur.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type='table' AND name='chat_session'"
    )
    has_session_table = cur.fetchone() is not None
    title_cols = ("s.session_title, s.project_uri" if has_session_table
                  else "NULL AS session_title, NULL AS project_uri")
    join_clause = ("LEFT JOIN chat_session s ON s.session_id = m.session_id "
                   if has_session_table else "")
    cur.execute(
        f"""
        SELECT m.id, m.session_id, m.model_info, m.token_info, m.gmt_create,
               {title_cols}
        FROM chat_message m
        {join_clause}
        WHERE length(m.token_info) > 2
          AND m.gmt_create >= ?
          AND m.gmt_create < ?
        ORDER BY m.gmt_create
        """,
        (lo, hi),
    )

    sessions: Dict[str, Dict[str, Any]] = {}
    # One throwaway parser for the shared row rule (its __init__ only
    # resolves the DB path, which this loader already holds open).
    buckets_of = QoderIdeParser(_PRICING_DB)._row_buckets
    for row in cur.fetchall():
        buckets = buckets_of(row)
        if buckets is None:
            continue
        model, input_t, cached, output = buckets
        session_id = str(row["session_id"] or "").strip()
        orphan_name = ""
        if not session_id:
            # QoderIdeParser bills every row whose token_info parses,
            # session or not. Dropping a session-less row here would count
            # it in Overview and hide it in Sessions, so each one becomes
            # its own synthetic session: parity holds, and no grouping is
            # invented that the DB does not record. chat_message.id is the
            # primary key, so the key is unique and stable.
            session_id = f"qoder-orphan:{row['id']}"
            # Every synthetic id shares those first 8 characters, so the
            # short-id fallback would render each orphan as "qoder-or".
            # Name them by the row that produced them instead.
            orphan_name = _short_session_id(row["id"])
        raw = sessions.get(session_id)
        if raw is None:
            raw = {
                "tool": "qoder",
                "session_id": session_id,
                "display_name": _clean_display_name(row["session_title"]) or orphan_name,
                "project": _project_from_repo_or_path(None, row["project_uri"]),
                "is_review_session": False,
                "turns": [],
            }
            sessions[session_id] = raw
        # fresh-input = get_cost(model, input, output, cache_read, 0) -
        # the parser's exact per-row cost expression.
        turn = _build_turn(
            turn_index=len(raw["turns"]) + 1,
            timestamp_ms=int(row["gmt_create"] or 0),
            model=model,
            tokens_in=input_t,
            tokens_cache=cached,
            tokens_out=output,
            tokens_reasoning=0,
            bill=_billing_record(
                model,
                "fresh-input",
                input_tokens=input_t,
                output_tokens=output,
                cache_read=cached,
            ),
        )
        turn["_event_key"] = f"qoder:{row['id']}"
        raw["turns"].append(turn)
    return sessions


def _qoder_sessions(
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    global _qoder_sessions_cache_sig
    sig = (_qoder_db_signature(), _pricing_signature())
    key = (since_ms, until_ms)
    # Signature validation and the cache lookup are one critical
    # section (the ZCode algorithm): a concurrent collector must not
    # clear and repopulate the cache between them.
    with _qoder_sessions_cache_lock:
        if sig != _qoder_sessions_cache_sig:
            _qoder_sessions_cache.clear()
            _qoder_sessions_cache_sig = sig
        cached = _qoder_sessions_cache.get(key)
    if cached is not None:
        return cached

    db_path = clientpaths.qoder_ide_db_path()
    if db_path is None or not db_path.exists():
        # Legitimate empty: no Qoder IDE DB on this machine. Cached; the
        # signature changes when the DB appears.
        return _qoder_store(sig, key, {})

    raw_sessions: Dict[str, Dict[str, Any]]
    try:
        with zcode_snapshot(db_path) as snap:
            conn = snap.conn
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            # An absent table is a legitimate empty success; a probe
            # error is a failed read (never an "absent table").
            cur.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='chat_message'"
            )
            if cur.fetchone() is None:
                raw_sessions = {}
            else:
                raw_sessions = _qoder_load_sessions(conn, since_ms, until_ms)
    except (ZCodeSnapshotError, sqlite3.Error) as error:
        # A transient failure: a restored permission or cleared SQLite
        # error may not change the file signatures, so the result must
        # not be cached - and it must not be mistaken for an empty
        # result at any layer, so raise.
        raise QoderReadError(f"Qoder IDE session read failed: {error}") from error

    if snap.close_failed:
        # The read completed but the snapshot could not be closed:
        # return the data, never cache it.
        return raw_sessions
    return _qoder_store(sig, key, raw_sessions)


def _qoder_store(
    sig: tuple, key: tuple, raw_sessions: Dict[str, Dict[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    global _qoder_sessions_cache, _qoder_sessions_cache_sig
    # Recheck under the lock: if a concurrent call advanced the
    # signature while we were reading, this result belongs to the old
    # signature and must not be stored under the new one (it is still
    # returned for this request).
    with _qoder_sessions_cache_lock:
        if sig == _qoder_sessions_cache_sig:
            if len(_qoder_sessions_cache) >= _QODER_SESSIONS_CACHE_MAX:
                _qoder_sessions_cache.clear()
            _qoder_sessions_cache[key] = raw_sessions
    return raw_sessions


# ---------------------------------------------------------------------------
# Cline (sessions/*/*.messages.json files + db/sessions.db metadata)
# ---------------------------------------------------------------------------

_CLINE_USER_INPUT_RE = re.compile(r"^<user_input[^>]*>(.*)</user_input>\s*$", re.DOTALL)


def _cline_prompt_text(prompt: Any) -> Optional[str]:
    """Prompt text with the <user_input …> wrapper stripped, or None."""
    if not isinstance(prompt, str):
        return None
    stripped = prompt.strip()
    if not stripped:
        return None
    match = _CLINE_USER_INPUT_RE.match(stripped)
    text = (match.group(1) if match else stripped).strip()
    return text or None


def _cline_file_signatures() -> tuple:
    return cline_message_file_signatures(clientpaths.cline_data_dir())


def _cline_db_path() -> Path:
    return clientpaths.cline_data_dir() / "db" / "sessions.db"


def _cline_db_signature() -> tuple:
    # db + -wal + -shm: a live Cline DB keeps rows in -wal until it
    # checkpoints, and checkpoints rewrite -shm, so the signature must
    # see all three (mirror _zcode_db_signature).
    db_path = _cline_db_path()
    if not db_path.exists():
        return ()
    out: list[tuple[str, int, int]] = []
    for candidate in (
        db_path,
        Path(str(db_path) + "-wal"),
        Path(str(db_path) + "-shm"),
    ):
        try:
            st = candidate.stat()
            out.append((str(candidate), st.st_mtime_ns, st.st_size))
        except (FileNotFoundError, OSError):
            continue
    return tuple(out)


def _cline_record_file_signatures() -> tuple:
    """(path, mtime_ns, size) of every per-directory record file
    (<dir>/<dir>.json), the title/project fallback read by
    _load_cline_sessions. They must ride in the aggregate key: a record
    edit has to invalidate a cached view even when no message file and
    the DB stay put. Message files are excluded — already signed."""
    sessions_root = clientpaths.cline_data_dir() / "sessions"
    if not sessions_root.is_dir():
        return ()
    sigs: list[tuple[str, int, int]] = []
    for path in sessions_root.glob("*/*.json"):
        if not path.is_file() or path.name.endswith(".messages.json"):
            continue
        try:
            s = path.stat()
            sigs.append((str(path), s.st_mtime_ns, s.st_size))
        except OSError:
            continue
    return tuple(sorted(sigs))


@_cached_session_parser()
def _parse_cline_message_file(
    path_str: str, _mtime_ns: int, _size: int, _pricing_sig: tuple
) -> list[dict]:
    """One .messages.json -> its surviving assistant rows, annotated with
    the session directory and (for agent_* files) the stream id.

    A transient open failure (lock/AV/indexer) raises
    _SessionFileUnavailable instead of caching []: a finished file's
    signature never changes again, so a cached empty parse would hide
    the session for the life of the process.

    A non-empty file that yields no rows is either corrupt JSON or a
    session with no assistant model call; classify so the warning is
    true in the first case and silent in the second.
    """
    prompts: list[int] = []
    rows = parse_cline_message_file(
        path_str, unavailable=_SessionFileUnavailable, prompts_out=prompts
    )
    if not rows and _size > 0:
        try:
            with open(path_str, "r", encoding="utf-8") as f:
                json.load(f)
        except (OSError, ValueError):
            logger.warning("tokdash cline message file unreadable, skipped: %s", path_str)
    if not rows:
        return []
    path = Path(path_str)
    # agent_<agentId>.messages.json -> stream id agent_<agentId>.
    stem = path.stem
    stream_id = (
        stem[: -len(".messages")]
        if stem.startswith("agent_") and stem.endswith(".messages")
        else None
    )
    # The file's prompts ride on each of its rows: the global fold below can
    # move a row's ownership between files, but a prompt only ever times the
    # stream of the file it was written in.
    prompt_times = tuple(prompts)
    return [
        {**row, "_session_dir": path.parent.name, "_stream_id": stream_id, "_prompts": prompt_times}
        for row in rows
    ]


def _cline_metadata_map(db_sig: tuple, dir_ids: list[str]) -> Dict[str, Dict[str, Optional[str]]]:
    """session_id -> {"title", "project"} from db/sessions.db.

    Metadata only: title is metadata_json.title, else the prompt with its
    wrapper stripped; project is workspace_root, else cwd. Any failure
    degrades to {} (record-file fallback) and never touches tokens.
    """
    if not db_sig or not dir_ids:
        return {}
    try:
        conn = connect_sqlite_readonly(_cline_db_path())
    except (OSError, sqlite3.Error):
        logger.warning(
            "tokdash cline sessions.db unreadable; falling back to record files",
            exc_info=True,
        )
        return {}
    out: Dict[str, Dict[str, Optional[str]]] = {}
    try:
        cur = conn.cursor()
        for start in range(0, len(dir_ids), 400):
            chunk = dir_ids[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            try:
                cur.execute(
                    "SELECT session_id, prompt, cwd, workspace_root, metadata_json "
                    "FROM sessions WHERE session_id IN (" + placeholders + ")",
                    chunk,
                )
            except sqlite3.Error:
                # Absent/partial schema in a fresh store: metadata empty,
                # turns unaffected.
                logger.warning(
                    "tokdash cline sessions.db query failed; falling back to record files",
                    exc_info=True,
                )
                return {}
            for session_id, prompt, cwd, workspace_root, metadata_json in cur.fetchall():
                title = None
                if metadata_json:
                    try:
                        metadata = json.loads(metadata_json)
                    except ValueError:
                        metadata = None
                    if isinstance(metadata, dict):
                        raw_title = metadata.get("title")
                        if isinstance(raw_title, str) and raw_title.strip():
                            title = _clean_display_name(raw_title)
                if not title:
                    title = _clean_display_name(_cline_prompt_text(prompt))
                project = _project_from_repo_or_path(
                    None, workspace_root or cwd or None
                )
                out[str(session_id)] = {"title": title, "project": project}
    finally:
        conn.close()
    return out


def _cline_record_fallbacks(record: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """(title, project) from the <id>.json record file, after the DB."""
    if not record:
        return None, None
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    title = None
    raw_title = metadata.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        title = _clean_display_name(raw_title)
    if not title:
        title = _clean_display_name(_cline_prompt_text(metadata.get("prompt")))
    if not title:
        title = _clean_display_name(_cline_prompt_text(record.get("prompt")))
    project = None
    cwd = record.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        project = _project_from_repo_or_path(None, cwd)
    return title, project


def _cline_record_file(session_dir: str) -> Dict[str, Any]:
    path = clientpaths.cline_data_dir() / "sessions" / session_dir / f"{session_dir}.json"
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


@_cached_session_aggregate()
def _load_cline_sessions(
    file_sigs: tuple, db_sig: tuple, _pricing_sig: tuple, _record_sig: tuple = ()
) -> Dict[str, Dict[str, Any]]:
    # (1) Global fold (C7): dedup by cline:<msg id>, earliest ts wins,
    #     tie -> the lexicographically earlier file (sorted iteration).
    #     The surviving copy's directory owns the turn.
    by_id: Dict[str, tuple[str, Optional[str], dict]] = {}
    anonymous: list[tuple[str, Optional[str], dict]] = []
    transient_miss = False
    for path_str, mtime_ns, size in file_sigs:
        try:
            rows = _parse_session_file(
                _parse_cline_message_file, path_str, mtime_ns, size, _pricing_sig
            )
        except _SessionFileUnavailable:
            transient_miss = True
            continue
        if not rows:
            continue
        for row in rows:
            key = row["entry_id"]
            if not key:
                anonymous.append((row["_session_dir"], row["_stream_id"], row))
                continue
            prev = by_id.get(key)
            if prev is None or row["ts"] < prev[2]["ts"]:
                by_id[key] = (row["_session_dir"], row["_stream_id"], row)

    # Bucket the surviving turns by directory once; scanning every row per
    # directory made step (3) O(dirs x turns).
    spec_by_dir: Dict[str, list[tuple[int, Optional[str], dict]]] = {}
    for d, stream_id, row in by_id.values():
        spec_by_dir.setdefault(d, []).append((row["ts"], stream_id, row))
    for d, stream_id, row in anonymous:
        spec_by_dir.setdefault(d, []).append((row["ts"], stream_id, row))
    # directory -> (stream, prompt) pairs from the files its turns came from.
    prompts_by_dir: Dict[str, set[tuple[Optional[str], int]]] = {}
    for d, stream_id, row in [*by_id.values(), *anonymous]:
        prompts_by_dir.setdefault(d, set()).update(
            (stream_id or None, ms) for ms in row.get("_prompts") or ()
        )
    if not spec_by_dir:
        if transient_miss:
            raise _PartialSessionView({})
        return {}

    # (2) Metadata for the directories with surviving turns.
    meta = _cline_metadata_map(db_sig, sorted(spec_by_dir))

    # (3) Raw sessions: one per directory, turns ts-sorted, turn_index 1-based.
    sessions: Dict[str, Dict[str, Any]] = {}
    for session_dir, spec in sorted(spec_by_dir.items()):
        spec.sort(key=lambda item: item[0])

        turns: list[Dict[str, Any]] = []
        for ts, stream_id, row in spec:
            bill = _billing_record(
                row["model"],
                "split-cache-write",
                input_tokens=row["input"],
                output_tokens=row["output"],
                cache_read=row["cacheRead"],
                cache_write=row["cacheWrite"],
            )
            turn = _build_turn(
                turn_index=len(turns) + 1,
                timestamp_ms=row["ts"],
                model=row["model"],
                tokens_in=row["input"] + row["cacheWrite"],
                tokens_cache=row["cacheRead"],
                tokens_out=row["output"],
                tokens_reasoning=0,
                bill=bill,
            )
            if row["entry_id"]:
                turn["_event_key"] = row["entry_id"]
            if stream_id:
                turn["_stream_id"] = stream_id
            turns.append(turn)
        _stamp_prompt_anchors(turns, prompts_by_dir.get(session_dir, ()))

        info = meta.get(session_dir) or {}
        title = info.get("title")
        project = info.get("project")
        project_needs_fallback = not project or project == "unknown"
        if not title or project_needs_fallback:
            r_title, r_project = _cline_record_fallbacks(
                _cline_record_file(session_dir)
            )
            title = title or r_title
            if project_needs_fallback:
                project = r_project or project

        raw: Dict[str, Any] = {
            "tool": "cline",
            "session_id": session_dir,
            "project": project or "unknown",
            "is_review_session": False,
            "turns": turns,
        }
        if title:
            raw["display_name"] = title
        sessions[session_dir] = raw
    if transient_miss:
        raise _PartialSessionView(sessions)
    return sessions


def _cline_sessions() -> Dict[str, Dict[str, Any]]:
    return _load_cline_sessions(
        _cline_file_signatures(),
        _cline_db_signature(),
        _pricing_signature(),
        _cline_record_file_signatures(),
    )


def session_source_signature(tool: str) -> tuple:
    """Stat session inputs without parsing them, for response-cache freshness.

    Reuse the loaders' discovery rules, including SQLite WAL sidecars and
    metadata files that can change independently of the token history.
    """
    if tool == "codex":
        return (_codex_file_signatures(), _codex_state_signature())
    if tool == "claude":
        return tuple(sorted(
            sig
            for root in clientpaths.claude_project_dirs()
            for sig in _iter_file_signatures(root)
        ))
    if tool == "kimi":
        return (_kimi_session_signatures(), _kimi_workspaces_signature())
    if tool == "antigravity_cli":
        return (_antigravity_db_signatures(), _antigravity_summary_signatures())
    if tool == "cline":
        return (_cline_file_signatures(), _cline_db_signature(), _cline_record_file_signatures())
    if tool == "workbuddy":
        return workbuddy_file_signatures(clientpaths.workbuddy_roots())
    if tool == "qwen_code":
        return qwen_file_signatures(clientpaths.qwen_runtime_base())
    if tool == "minimax":
        return _minimax_session_signatures()
    if tool == "qoder_cli":
        roots = clientpaths.qoder_cli_roots()
        return (qoder_cli_file_signatures(roots), qoder_cli_runtime_signature(roots))
    if tool == "openclaw":
        dirs = glob.glob(clientpaths.openclaw_agent_sessions_glob())
        return openclaw_source._signature(openclaw_source._session_files(dirs))
    loaders = {
        "hermes": _hermes_db_signature,
        "opencode": _opencode_db_signature,
        "pi_agent": _pi_session_signatures,
        "omp": _omp_session_signatures,
        "mimo": _mimo_db_signature,
        "dsh": _dsh_session_signatures,
        "reasonix": _reasonix_session_signatures,
        "zcode": _zcode_db_signature,
        "kilocode": _kilocode_db_signature,
        "grok": _grok_log_signature,
        "qoder": _qoder_db_signature,
    }
    if tool not in loaders:
        raise ValueError(f"Unsupported session tool: {tool}")
    return loaders[tool]()


def _raw_sessions_for_tool(
    tool: str,
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    key = str(tool or "").strip().lower()
    if key in {"codex", "claude", "kimi", "dsh", "reasonix"} and persistent_usage_db_enabled():
        try:
            return _stored_sessions_for_tool(key, since_ms=since_ms, until_ms=until_ms)
        except UsageDatabaseSchemaTooNewError:
            # Terminal, not transient. Falling back would reparse every source log
            # on every request for as long as the version skew lasts, which is
            # vastly worse than surfacing the error once.
            raise
        except Exception as exc:
            # Reported once per tool for the life of the process rather than on
            # every request. One Overview refresh asks for sessions across five
            # tools and reads each more than once, so with the database broken
            # this site alone put 45 tracebacks in the journal per refresh. The
            # tool is part of `site` rather than left to the message, so the five
            # unreadable stores stay five lines.
            log_store_failure(
                logger,
                f"tokdash persistent session cache failed tool={key}; falling back to source files",
                exc,
                site=f"sessions._raw_sessions_for_tool:{key}",
            )
    try:
        if key == "codex":
            return _codex_sessions()
        if key == "claude":
            return _claude_sessions()
        if key == "opencode":
            return _opencode_sessions()
        if key == "kilocode":
            return _kilocode_sessions()
        if key == "pi_agent":
            return _pi_sessions()
        if key == "omp":
            return _omp_sessions()
        if key == "mimo":
            return _mimo_sessions()
        if key == "kimi":
            return _kimi_sessions()
        if key == "dsh":
            return _dsh_sessions()
        if key == "reasonix":
            return _reasonix_sessions()
        if key == "zcode":
            return _zcode_sessions(since_ms=since_ms, until_ms=until_ms)
        if key == "grok":
            return _grok_sessions()
        if key == "hermes":
            return _hermes_sessions()
        if key == "antigravity_cli":
            return _antigravity_sessions()
        if key == "cline":
            return _cline_sessions()
        if key == "workbuddy":
            return _workbuddy_sessions()
        if key == "qoder":
            return _qoder_sessions(since_ms=since_ms, until_ms=until_ms)
        if key == "qwen_code":
            return _qwen_code_sessions()
        if key == "minimax":
            return _minimax_sessions()
        if key == "openclaw":
            return _openclaw_sessions()
        if key == "qoder_cli":
            return _qoder_cli_sessions()
    except (OSError, sqlite3.Error):
        # A live-parse failure (locked dir, unreadable file, corrupt DB) degrades
        # to an empty view instead of erroring the whole tool's session endpoint.
        # Deliberately narrow: a TypeError/KeyError/ValueError here is a bug in the
        # loader, not file semantics — and an empty view would hide it as "you have
        # no sessions", which is the silent-empty failure this guard exists to
        # prevent.
        logger.warning("tokdash session source failed tool=%s; returning empty view", key, exc_info=True)
        return {}
    raise ValueError(f"Unsupported session tool: {tool}")


def _raw_sessions_from_records(tool: str, records: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Merge the per-file rows of each session into one raw session.

    Every live loader that can see one session in several files (codex, claude,
    pi_agent, kimi) groups its raws and merges them with the same helper, so the
    cached path is not a second set of rules. That merge is what prefers an
    explicit title over a fallback and dedups turns by event identity; rebuilding
    it differently here is exactly how a cached read starts disagreeing with a
    live one.

    Nothing here reads across sessions, which is what makes the result cacheable
    a session at a time. The Codex replay dedup does read across them, so it runs
    after this and not inside it.
    """
    grouped: Dict[str, list[Dict[str, Any]]] = {}
    for record in records:
        session_id = str(record.get("session_id") or "")
        if not session_id or not record.get("turns"):
            continue
        raw = {key: value for key, value in record.items() if key != "_activity"}
        # Stored rows are price-neutral: they carry the billing inputs, not a
        # cost this process has to agree with. Pricing them here is what lets a
        # rate change skip the logs, and lets two servers on different pricing
        # files share one database without rewriting each other's rows.
        raw["turns"] = _repriced_turns(record.get("turns") or [])
        raw["tool"] = raw.get("tool") or tool
        raw["session_id"] = session_id
        # Rows written by older versions may carry a falsy project; the merge
        # only defers to a sibling row's project when this one reads "unknown".
        raw["project"] = raw.get("project") or "unknown"
        grouped.setdefault(session_id, []).append(raw)

    sessions = _merge_grouped_raw_sessions(grouped)
    for session in sessions.values():
        session.setdefault("display_name", _fallback_display_name(session.get("session_id"), session.get("project")))
        session["is_review_session"] = bool(session.get("is_review_session", False))
    return sessions


def _session_records_to_raw_sessions(tool: str, records: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Rebuild raw sessions from the per-file rows held in the persistent store."""
    sessions = _raw_sessions_from_records(tool, records)
    if tool == "codex":
        # Codex-only pass; skip the keys_by_session build for every other tool.
        sessions = _drop_codex_subagent_replay_turns(sessions)
    return sessions


def _row_touches_window(
    started_at_ms: Optional[int],
    last_seen_at_ms: Optional[int],
    since_ms: Optional[int],
    until_ms: Optional[int],
) -> bool:
    """The ``last_seen_at_ms >= ? AND started_at_ms < ?`` filter, in Python.

    Per row, not per session: a session qualifies when *some* row of it clears
    both bounds, which is not the same as its widest row doing so. A NULL bound
    fails the test, matching SQL comparison against NULL.
    """
    if since_ms is not None and (last_seen_at_ms is None or last_seen_at_ms < since_ms):
        return False
    if until_ms is not None and (started_at_ms is None or started_at_ms >= until_ms):
        return False
    return True


def _stored_session_assembly(
    store: "UsageEntryStore",
    tool: str,
    since_ms: Optional[int],
    until_ms: Optional[int],
) -> tuple[Dict[str, Dict[str, Any]], Dict[str, tuple]]:
    """Merged sessions for the window, plus the token of every session in the store.

    Reads the cheap columns first and deserializes only the sessions the assembly
    cache does not already hold at the right token. On an unchanged tool that is
    no ``raw_json`` decode and no merge at all — which together are nearly the
    whole cost of a stored read.

    The tokens cover every session, not just the windowed ones, because the Codex
    replay dedup reaches outside the window for fork parents and wants the same
    cache.
    """
    pricing_sig = _pricing_signature()
    file_signatures: Dict[str, list[tuple[str, str]]] = {}
    touched: set[str] = set()
    for session_id, file_path, signature, started_at_ms, last_seen_at_ms in store.query_session_signatures(tool):
        if not session_id:
            continue
        file_signatures.setdefault(session_id, []).append((file_path, signature))
        if session_id not in touched and _row_touches_window(
            started_at_ms, last_seen_at_ms, since_ms, until_ms
        ):
            touched.add(session_id)

    tokens = {
        session_id: _assembly_token(signatures, pricing_sig)
        for session_id, signatures in file_signatures.items()
    }

    # Ordered by the signature query, which orders rows the same way the record
    # query does, so sessions come out in the order the uncached rebuild produced
    # them. Cache misses hold their place until the rebuild fills them in.
    windowed = [session_id for session_id in file_signatures if session_id in touched]
    cached = {
        session_id: _SESSION_ASSEMBLY.get(tool, session_id, tokens[session_id])
        for session_id in windowed
    }
    stale = [session_id for session_id, session in cached.items() if session is None]
    if stale:
        rebuilt = _raw_sessions_from_records(
            tool, store.query_session_records_by_ids(tool, stale)
        )
        admit: list[tuple[str, Any, Dict[str, Any]]] = []
        for session_id in stale:
            session = rebuilt.get(session_id)
            # A session missing here held no turns in any row, or its rows went
            # away between the two queries. Either way there is nothing to cache.
            if session is not None:
                admit.append((session_id, tokens[session_id], session))
                cached[session_id] = session
        _SESSION_ASSEMBLY.putall(tool, admit)

    sessions = {
        session_id: session
        for session_id, session in cached.items()
        if session is not None
    }
    return sessions, tokens


_store_sync_state = threading.local()


class _store_sync_suppressed:
    """Inside the block, stored-session reads on this thread skip the source sync.

    A request that reads two windows -- the Overview's active time and its
    comparison period -- synced every stored tool twice, and while a large
    rollout was being appended to, the second sync found it changed again and
    parsed it a second time. The second window only needs what the first sync
    stored. Thread-local rather than a parameter so the fake loaders tests
    install over ``_raw_sessions_for_tool`` keep their signature.
    """

    def __enter__(self) -> None:
        self._previous = getattr(_store_sync_state, "suppressed", False)
        _store_sync_state.suppressed = True

    def __exit__(self, *_exc: Any) -> None:
        _store_sync_state.suppressed = self._previous


def _store_sync_wanted() -> bool:
    return not getattr(_store_sync_state, "suppressed", False)


def _skip_session_sync(*_args: Any, **_kwargs: Any) -> bool:
    return False


def _stored_sessions_for_tool(
    tool: str,
    *,
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    store = UsageEntryStore()
    # Before any signature scan: every branch below enumerates that tool's whole
    # session tree, and on a too-new database all of it is wasted.
    store.check_compatible()
    sync = _store_sync_wanted()
    sync_files = store.sync_session_files if sync else _skip_session_sync
    if tool == "codex":
        signatures = _codex_file_signatures() if sync else ()
        pricing_sig = _pricing_signature()
        sync_files(
            "codex",
            signatures,
            parser=_codex_session_parser_signature(),
            parse_file_session=lambda file_sig: _parse_codex_session_file(
                *file_sig, pricing_sig
            ),
            signature_compatible=_codex_session_signature_compatible,
        )
    elif tool == "claude":
        all_sigs: list[tuple[str, int, int]] = []
        # The walk over every project dir is the expensive half of this branch
        # and only feeds the sync.
        for projects_dir in clientpaths.claude_project_dirs() if sync else ():
            all_sigs.extend(_iter_file_signatures(projects_dir))
        all_sigs.sort(key=lambda item: item[0])
        pricing_sig = _pricing_signature()
        sync_files(
            "claude",
            tuple(all_sigs),
            parser=_claude_session_parser_signature(),
            parse_file_session=lambda file_sig: _parse_claude_session_file(
                *file_sig, pricing_sig
            ),
            signature_compatible=_session_signature_compatible,
        )
    elif tool == "kimi":
        signatures = _kimi_session_signatures()
        pricing_sig = _pricing_signature()
        sync_files(
            "kimi",
            signatures,
            parser=_kimi_session_parser_signature(),
            parse_file_session=lambda file_sig: _parse_kimi_session_file(
                *file_sig, pricing_sig
            ),
            signature_compatible=_session_signature_compatible,
        )
    elif tool == "dsh":
        signatures = _dsh_session_signatures()
        pricing_sig = _pricing_signature()
        sync_files(
            "dsh",
            signatures,
            parser=_dsh_session_parser_signature(),
            parse_file_session=lambda file_sig: _parse_dsh_session_file(
                *file_sig, pricing_sig
            ),
            signature_compatible=_session_signature_compatible,
        )
    elif tool == "reasonix":
        signatures = _reasonix_session_signatures()
        pricing_sig = _pricing_signature()
        sync_files(
            "reasonix",
            signatures,
            parser=_reasonix_session_parser_signature(),
            parse_file_session=lambda file_sig: _parse_reasonix_session_file(
                *file_sig, pricing_sig
            ),
            signature_compatible=_session_signature_compatible,
        )
    else:
        raise ValueError(f"Unsupported stored session tool: {tool}")

    sessions, tokens = _stored_session_assembly(store, tool, since_ms, until_ms)
    if tool == "codex":
        sessions = _drop_codex_subagent_replay_turns(
            sessions,
            external_parent_keys=_codex_unwindowed_parent_keys(store, sessions, tokens),
        )
        return _apply_codex_title_map(sessions)
    if tool == "kimi":
        # Applied on read, not baked into the rows: workspaces.json changes
        # independently of the wire files the cached rows are signed against.
        return _apply_kimi_workspace_projects(sessions, signatures)
    return sessions


def _window_bounds(
    period: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> tuple[Optional[int], Optional[int]]:
    """Epoch-ms window for a request, dates winning over the named period."""
    if date_from and date_to:
        since_dt, until_dt = parse_date_range(date_from, date_to)
        return int(since_dt.timestamp() * 1000), int(until_dt.timestamp() * 1000)
    return _period_range(period)


def get_sessions_data(
    tool: str,
    period: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: Optional[int] = None,
    include_review_sessions: Optional[bool] = None,
) -> Dict[str, Any]:
    key = str(tool or "").strip().lower()
    if key not in SESSION_TOOLS:
        raise ValueError(f"Unsupported session tool: {tool}")

    since_ms, until_ms = _window_bounds(period, date_from, date_to)

    sessions = []
    active_intervals: list[tuple[int, int]] = []
    activity_agent_ms = 0
    include_codex_review = _include_codex_review_sessions(include_review_sessions)
    for raw in _raw_sessions_for_tool(key, since_ms=since_ms, until_ms=until_ms).values():
        if key == "codex" and raw.get("is_review_session") and not include_codex_review:
            continue
        summary = _summarize_session(raw, since_ms=since_ms, until_ms=until_ms)
        if summary:
            active_intervals.extend(summary.pop("_active_intervals", []))
            sessions.append(summary)
        else:
            # Activity-only session (no token turns in the window, but
            # measured work: ZCode's zero-token or boundary turns, a Hermes
            # session's later days): nothing to list, but the work still
            # counts in the tool's active time.
            act = _activity_only_intervals(raw, since_ms, until_ms)
            active_intervals.extend(act)
            activity_agent_ms += sum(end - start for start, end in act)

    sessions.sort(key=lambda row: (row.get("last_seen_at") or "", row.get("tokens") or 0), reverse=True)
    latest_session = sessions[0] if sessions else None
    visible_sessions = sessions if limit is None else sessions[: max(0, int(limit))]

    return {
        "tool": key,
        "tool_label": TOOL_LABELS.get(key, key.title()),
        "period": period,
        "latest_session": latest_session,
        "sessions": visible_sessions,
        "summary": {
            "session_count": len(sessions),
            "tokens": sum(int(row.get("tokens", 0) or 0) for row in sessions),
            "cost": sum(float(row.get("cost", 0.0) or 0.0) for row in sessions),
            # active_ms is deduplicated wall-clock: sessions running in parallel
            # (the common case here) overlap and are counted once. active_ms_sum
            # adds them up instead, i.e. agent-hours rather than clock time.
            "active_ms": _merged_interval_ms(active_intervals),
            "active_ms_sum": sum(int(row.get("active_ms_sum", 0) or 0) for row in sessions)
            + activity_agent_ms,
            "span_ms": sum(int(row.get("span_ms", 0) or 0) for row in sessions),
            "active_gap_cap_ms": active_gap_cap_ms(),
            # Inter-event gaps cannot separate a short pause from work, and long
            # single operations are truncated at the cap. A stream's first event is
            # timed from its prompt where the source logs one (_prompt_ms).
            "active_time_estimated": True,
            "active_time_method": "capped-inter-event-gap",
        },
        # Echo the effective review-session default (param, else TOKDASH_INCLUDE_CODEX_GUARDIAN)
        # so the dashboard toggle can reflect the server default before the user opts in.
        "include_review_sessions": include_codex_review,
        "timestamp": datetime.now().isoformat(),
    }


def _active_time_window(
    since_ms: Optional[int],
    until_ms: Optional[int],
    *,
    include_codex_review: bool,
) -> tuple[Dict[str, Dict[str, Any]], Dict[str, str], list[tuple[int, int]]]:
    """Per-tool runtime for one window, plus every interval behind it.

    The intervals come back raw because the caller merges them across tools: two
    tools working the same minute is one minute of clock time, and that can only
    be seen with the whole set in hand.
    """

    def tool_active_time(key: str) -> tuple[list[tuple[int, int]], int, int]:
        intervals: list[tuple[int, int]] = []
        agent_ms = 0
        session_count = 0
        for raw in _raw_sessions_for_tool(key, since_ms=since_ms, until_ms=until_ms).values():
            if key == "codex" and raw.get("is_review_session") and not include_codex_review:
                continue
            summary = _summarize_session(raw, since_ms=since_ms, until_ms=until_ms)
            if summary:
                session_count += 1
                intervals.extend(summary.get("_active_intervals", []))
                agent_ms += int(summary.get("active_ms_sum", 0) or 0)
            else:
                # Activity-only session (ZCode, a Hermes session's later
                # days): no token events to summarize, but the measured work
                # still counts.
                act = _activity_only_intervals(raw, since_ms, until_ms)
                intervals.extend(act)
                agent_ms += sum(end - start for start, end in act)
        return intervals, agent_ms, session_count

    by_tool: Dict[str, Dict[str, Any]] = {}
    unavailable: Dict[str, str] = {}
    all_intervals: list[tuple[int, int]] = []
    for key in SESSION_TOOLS:
        try:
            intervals, agent_ms, session_count = tool_active_time(key)
        except Exception as error:  # noqa: BLE001 - one broken source must not blank the rest
            logger.warning("active time unavailable for %s: %s", key, error, exc_info=True)
            unavailable[key] = str(error) or error.__class__.__name__
            continue
        all_intervals.extend(intervals)
        by_tool[key] = {
            "tool_label": TOOL_LABELS.get(key, key.title()),
            "session_count": session_count,
            "active_ms": _merged_interval_ms(intervals),
            "active_ms_sum": agent_ms,
        }
    return by_tool, unavailable, all_intervals


def _previous_window_bounds(
    period: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> tuple[Optional[int], Optional[int]]:
    """The window the Overview compares against, matching /api/usage's choice.

    An explicit range is compared with the range of equal length ending where it
    begins; a named period defers to compute, so the runtime delta and the token,
    cost and message deltas beside it always mean the same "previous period".
    """
    if date_from and date_to:
        since_dt, until_dt = parse_date_range(date_from, date_to)
        return _dt_to_ms(since_dt - (until_dt - since_dt)), _dt_to_ms(since_dt)
    since_dt, until_dt = previous_period_range(period)
    return _dt_to_ms(since_dt), _dt_to_ms(until_dt)


def _active_time_comparison(
    period: str,
    date_from: Optional[str],
    date_to: Optional[str],
    *,
    include_codex_review: bool,
    active_ms: int,
    active_ms_sum: int,
) -> Optional[Dict[str, Any]]:
    """The same figures for the previous window, or None if it cannot be read.

    Aggregating a second window is the cost of the delta; the route caches its
    response, so it is paid once per window rather than per request. A failure
    here drops the comparison rather than the runtime the card exists to show.
    """
    try:
        # The current window already synced every stored tool; read that.
        with _store_sync_suppressed():
            prev_by_tool, _, prev_intervals = _active_time_window(
                *_previous_window_bounds(period, date_from, date_to),
                include_codex_review=include_codex_review,
            )
    except Exception as error:  # noqa: BLE001 - the current window is what matters
        logger.warning("active time comparison unavailable: %s", error, exc_info=True)
        return None
    prev_active_ms = _merged_interval_ms(prev_intervals)
    prev_active_ms_sum = sum(int(row["active_ms_sum"]) for row in prev_by_tool.values())
    return {
        "active_ms_prev": prev_active_ms,
        "active_ms_sum_prev": prev_active_ms_sum,
        "active_ms_pct": pct_change(active_ms, prev_active_ms),
        "active_ms_sum_pct": pct_change(active_ms_sum, prev_active_ms_sum),
    }


def get_active_time_data(
    period: str = "today",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_review_sessions: Optional[bool] = None,
) -> Dict[str, Any]:
    """Active time across every session tool, merged into one clock.

    The per-tool payloads cannot answer the Overview's question — how long was
    *any* agent working — because adding their `active_ms` counts the minutes two
    tools ran at once twice over. Here the whole interval set is in hand, so the
    union is real: `active_ms` is clock time across all tools, `active_ms_sum`
    stays the additive agent time.

    One tool failing drops that tool rather than the whole figure, and the payload
    names the ones it could not read. Reading and summarizing are covered alike: a
    single unparseable timestamp in one stored session would otherwise take the
    whole Overview KPI down with it.
    """
    include_codex_review = _include_codex_review_sessions(include_review_sessions)
    cap_ms = active_gap_cap_ms()

    since_ms, until_ms = _window_bounds(period, date_from, date_to)
    by_tool, unavailable, all_intervals = _active_time_window(
        since_ms, until_ms, include_codex_review=include_codex_review
    )
    granularity = bucket_granularity(
        datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=since_ms) if since_ms is not None else None,
        datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=until_ms) if until_ms is not None else None,
    )
    ordered = sorted(all_intervals)
    if granularity:
        active_ms, sparkline = merged_interval_buckets(ordered, granularity, (since_ms, until_ms))
    else:
        active_ms, sparkline = _merged_interval_ms(ordered, presorted=True), None
    active_ms_sum = sum(int(row["active_ms_sum"]) for row in by_tool.values())
    if granularity == "hour":
        sparkline["keys"] = local_hour_keys(datetime.fromtimestamp(since_ms / 1000).astimezone())

    # The previous window allocates its own clipped intervals. Release the
    # current window first to reduce the live heap and GC work on annual ranges.
    del ordered, all_intervals

    return {
        "period": period,
        "active_ms": active_ms,
        "active_ms_sum": active_ms_sum,
        "sparkline": sparkline,
        "comparison": _active_time_comparison(
            period,
            date_from,
            date_to,
            include_codex_review=include_codex_review,
            active_ms=active_ms,
            active_ms_sum=active_ms_sum,
        ),
        "by_tool": by_tool,
        "unavailable_tools": sorted(unavailable),
        "active_gap_cap_ms": cap_ms,
        "active_time_estimated": True,
        "active_time_method": "capped-inter-event-gap",
        "include_review_sessions": include_codex_review,
        "timestamp": datetime.now().isoformat(),
    }


def _hermes_rich_session_detail(session_id: str, raw: Dict[str, Any], session: Dict[str, Any]) -> Dict[str, Any]:
    detail_data: Dict[str, Any] = {
        "messages": [],
        "tool_executions": [],
        "model_usages": [],
        "metadata": {
            "project": session.get("project", "hermes"),
            "git_branch": raw.get("git_branch", ""),
            "profile_name": raw.get("profile_name", "default"),
            "tool_call_count": raw.get("tool_call_count", 0),
            "message_count": raw.get("message_count", 0),
            "is_live": False,
        },
    }
    for db_path in _hermes_db_paths():
        if not db_path.exists():
            continue
        try:
            conn = connect_sqlite_readonly(db_path)
        except Exception:
            continue
        try:
            cur = conn.cursor()
            cols = set(_sqlite_columns(conn, "sessions"))
            has_ended = "ended_at" in cols
            has_last_act = "last_activity_at" in cols
            has_cwd = "cwd" in cols
            has_branch = "git_branch" in cols
            has_profile = "profile_name" in cols
            has_tools = "tool_call_count" in cols
            has_msgs = "message_count" in cols

            query = f"""
                SELECT id, started_at,
                       { 'ended_at' if has_ended else 'NULL' },
                       { 'last_activity_at' if has_last_act else 'NULL' },
                       { 'cwd' if has_cwd else "''" },
                       { 'git_branch' if has_branch else "''" },
                       { 'profile_name' if has_profile else "'default'" },
                       { 'tool_call_count' if has_tools else "0" },
                       { 'message_count' if has_msgs else "0" }
                FROM sessions WHERE id = ?
            """
            cur.execute(query, (session_id,))
            s_row = cur.fetchone()
            if not s_row:
                continue

            tables = set(r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())

            if "messages" in tables:
                try:
                    cur.execute(
                        """
                        SELECT id, role, content, tool_name, tool_call_id, tool_calls, reasoning, token_count, finish_reason, timestamp
                        FROM messages
                        WHERE session_id = ?
                        ORDER BY id ASC
                        """,
                        (session_id,),
                    )
                    msg_rows = cur.fetchall()
                    parsed_messages = []
                    tool_calls_map: Dict[str, Dict[str, Any]] = {}
                    for mr in msg_rows:
                        mid, role, content, tool_name, tool_call_id, tool_calls_raw, reasoning, token_count, finish_reason, ts = mr
                        parsed_tc = []
                        if tool_calls_raw:
                            try:
                                parsed_tc = json.loads(tool_calls_raw) if isinstance(tool_calls_raw, str) else tool_calls_raw
                            except Exception:
                                parsed_tc = []

                        msg_item = {
                            "id": mid,
                            "role": role,
                            # Transcript text is intentionally NOT exposed over the
                            # API (privacy): only per-message metadata ships.
                            "content_chars": len(content or ""),
                            "content_tokens": token_count,
                            "tool_name": tool_name or "",
                            "tool_call_id": tool_call_id or "",
                            "has_tool_calls": bool(parsed_tc),
                            "has_reasoning": bool(reasoning),
                            "token_count": token_count,
                            "finish_reason": finish_reason,
                            "timestamp": ts,
                        }
                        parsed_messages.append(msg_item)

                        for tc in (parsed_tc or []):
                            if isinstance(tc, dict):
                                cid = tc.get("id") or tc.get("call_id")
                                fn = tc.get("function", {}) if isinstance(tc.get("function"), dict) else {}
                                if cid:
                                    t_name = fn.get("name") or tc.get("name", "tool")
                                    tool_calls_map[cid] = {
                                        "id": cid,
                                        "name": t_name,
                                        "tool_name": t_name,
                                        "status": "executed",
                                        "timestamp": ts,
                                    }

                        if role == "tool" and tool_call_id:
                            if tool_call_id in tool_calls_map:
                                if tool_name:
                                    tool_calls_map[tool_call_id]["name"] = tool_name
                                    tool_calls_map[tool_call_id]["tool_name"] = tool_name
                            else:
                                tool_calls_map[tool_call_id] = {
                                    "id": tool_call_id,
                                    "name": tool_name or "tool",
                                    "tool_name": tool_name or "tool",
                                    "status": "executed",
                                    "timestamp": ts,
                                }

                    detail_data["messages"] = parsed_messages
                    detail_data["tool_executions"] = list(tool_calls_map.values())
                    detail_data["tool_calls"] = list(tool_calls_map.values())
                except Exception:
                    pass

            ended_at = s_row[2]
            last_activity = s_row[3]
            now_sec = time.time()
            is_live = ended_at is None and last_activity and (now_sec - float(last_activity) < 900)
            detail_data["metadata"]["is_live"] = bool(is_live)
            break
        except (OSError, sqlite3.Error, ValueError):
            # Corrupt/foreign DB (or junk last_activity values): skip this file
            # and keep scanning, mirroring the listing loader's per-DB guard.
            # Without this, a foreign state.db scanned before the session's own
            # database raised out of the loop and killed detail lookup for every
            # valid session living in a later DB.
            continue
        finally:
            conn.close()
    return detail_data


def _antigravity_rich_session_detail(session_id: str, raw: Dict[str, Any], session: Dict[str, Any]) -> Dict[str, Any]:
    detail_data: Dict[str, Any] = {
        "messages": [],
        "tool_executions": [],
        "tool_calls": [],
        "model_usages": [],
        "metadata": {
            "project": session.get("project", "antigravity"),
            "tool_call_count": 0,
            "message_count": 0,
            "is_live": False,
        },
    }
    from . import clientpaths
    for base in clientpaths.antigravity_product_dirs():
        brain_log = base / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl"
        if not brain_log.exists():
            continue
        try:
            with open(brain_log, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        step = json.loads(line)
                    except Exception:
                        continue
                    src = step.get("source", "")
                    styp = step.get("type", "")
                    role = "user" if (src == "USER_EXPLICIT" or styp == "USER_INPUT") else "assistant"
                    content = step.get("content", "") or ""
                    thinking = step.get("thinking", "") or ""
                    t_calls = step.get("tool_calls") or []
                    created_at = step.get("created_at", "")

                    if content or thinking or t_calls:
                        detail_data["messages"].append({
                            "role": role,
                            # Transcript text is intentionally NOT exposed over the
                            # API (privacy): only per-message metadata ships.
                            "content_chars": len(content or ""),
                            "has_reasoning": bool(thinking),
                            "has_tool_calls": bool(t_calls),
                            "timestamp": created_at,
                        })
                    for tc in t_calls:
                        tool_item = {
                            "tool_name": tc.get("name", "tool"),
                            "name": tc.get("name", "tool"),
                            "has_args": bool(tc.get("args")),
                            "timestamp": created_at,
                        }
                        detail_data["tool_executions"].append(tool_item)
                        detail_data["tool_calls"].append(tool_item)
            detail_data["metadata"]["tool_call_count"] = len(detail_data["tool_calls"])
            detail_data["metadata"]["message_count"] = len(detail_data["messages"])
            break
        except Exception as e:
            logger.warning(f"Error loading antigravity session transcript: {e}")

    turns = raw.get("turns", [])
    model_counts: Dict[str, Dict[str, Any]] = {}
    for t in turns:
        m_name = t.get("model") or "unknown"
        if m_name not in model_counts:
            model_counts[m_name] = {
                "model": m_name,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "reasoning_tokens": 0,
                "cost": 0.0,
            }
        model_counts[m_name]["input_tokens"] += t.get("tokens_in", 0)
        model_counts[m_name]["output_tokens"] += t.get("tokens_out", 0)
        model_counts[m_name]["cache_read_tokens"] += t.get("tokens_cache", 0)
        model_counts[m_name]["reasoning_tokens"] += t.get("tokens_reasoning", 0)
        model_counts[m_name]["cost"] += float(t.get("cost", 0.0))
    detail_data["model_usages"] = list(model_counts.values())

    return detail_data


def _opencode_rich_session_detail(session_id: str, raw: Dict[str, Any], session: Dict[str, Any]) -> Dict[str, Any]:
    """Return privacy-filtered message/tool metadata from OpenCode's local DB."""
    def valid_ms(value: Any) -> Optional[str]:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if (isinstance(value, float) and (not math.isfinite(value) or not value.is_integer())) or value < 0:
            return None
        try:
            return _ms_to_iso(int(value))
        except (OverflowError, OSError, ValueError):
            return None

    def text_length(value: Any) -> int:
        return len(value) if isinstance(value, str) else 0

    def safe_string(value: Any) -> Optional[str]:
        return value if isinstance(value, str) else None

    def token_value(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        if (isinstance(value, float) and (not math.isfinite(value) or not value.is_integer())) or value < 0:
            return 0
        return int(value)

    # Do not use connect_sqlite_readonly here: its RW fallback can create a missing DB.
    db_path = clientpaths.opencode_db_path()
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute("BEGIN")
        table = _opencode_message_table(conn)
        if table == "session_message":
            rows = conn.execute(
                "SELECT id,type,seq,time_created,data FROM session_message "
                "WHERE session_id=? AND type IN ('user','assistant','system') ORDER BY seq,id",
                (session_id,),
            ).fetchall()
            parsed = []
            for row in rows:
                mid, role, _seq, created, encoded = row
                try:
                    data = json.loads(encoded) if isinstance(encoded, str) else encoded
                    if not isinstance(data, dict):
                        raise ValueError
                except (ValueError, TypeError, json.JSONDecodeError):
                    logger.warning("OpenCode detail: malformed message row id=%s", mid)
                    continue
                parsed.append((mid, role, created, data))
        else:
            rows = conn.execute(
                "SELECT id,time_created,data FROM message WHERE session_id=? ORDER BY time_created,id",
                (session_id,),
            ).fetchall()
            parsed = []
            for row in rows:
                mid, created, encoded = row
                try:
                    data = json.loads(encoded) if isinstance(encoded, str) else encoded
                    if not isinstance(data, dict):
                        raise ValueError
                except (ValueError, TypeError, json.JSONDecodeError):
                    logger.warning("OpenCode detail: malformed message row id=%s", mid)
                    continue
                role = data.get("role")
                if role in ("user", "assistant", "system"):
                    parsed.append((mid, role, created, data))

        needs_parts = any(
            (role == "assistant" and not isinstance(data.get("content"), list))
            or (role in ("user", "system") and not isinstance(data.get("text"), str))
            for _mid, role, _created, data in parsed
        )
        parts_by_message: Dict[Any, list] = {}
        if needs_parts:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "part" in tables:
                for part_id, message_id, part_created, encoded in conn.execute(
                    "SELECT id,message_id,time_created,data FROM part WHERE session_id=? ORDER BY time_created,id",
                    (session_id,),
                ).fetchall():
                    try:
                        part_data = json.loads(encoded) if isinstance(encoded, str) else encoded
                        if not isinstance(part_data, dict):
                            raise ValueError
                    except (ValueError, TypeError, json.JSONDecodeError):
                        logger.warning("OpenCode detail: malformed part row id=%s", part_id)
                        continue
                    parts_by_message.setdefault(message_id, []).append((part_id, part_created, part_data))

        messages = []
        tool_calls = []
        for mid, role, created, data in parsed:
            message_id = safe_string(mid)
            if message_id is None:
                logger.warning("OpenCode detail: malformed message row id=%s", mid)
                continue
            row_timestamp = valid_ms(created)
            item = {
                "id": message_id,
                "role": role,
                "content_chars": 0,
                "has_reasoning": False,
                "has_tool_calls": False,
            }
            if row_timestamp is not None:
                item["timestamp"] = row_timestamp
            source = []
            inline = data.get("content")
            if role == "assistant" and isinstance(inline, list):
                source = [(entry, None, None, index) for index, entry in enumerate(inline) if isinstance(entry, dict)]
            elif role == "assistant":
                source = [(part, part_id, part_created, index) for index, (part_id, part_created, part) in enumerate(parts_by_message.get(mid, []))]
            elif role in ("user", "system") and not isinstance(data.get("text"), str):
                source = [(part, part_id, part_created, index) for index, (part_id, part_created, part) in enumerate(parts_by_message.get(mid, []))]

            if role in ("user", "system"):
                if isinstance(data.get("text"), str):
                    item["content_chars"] = len(data["text"])
                else:
                    item["content_chars"] = sum(text_length(entry.get("text")) for entry, _pid, _pt, _index in source if entry.get("type") == "text")
            else:
                item["content_chars"] = sum(text_length(entry.get("text")) for entry, _pid, _pt, _index in source if entry.get("type") == "text")
            item["has_reasoning"] = any(entry.get("type") == "reasoning" for entry, _pid, _pt, _index in source)
            tools = [(entry, index, part_id, part_created) for entry, part_id, part_created, index in source if entry.get("type") == "tool"]
            item["has_tool_calls"] = bool(tools)

            if role == "assistant":
                identity = {}
                for key in ("modelID", "providerID"):
                    value = safe_string(data.get(key))
                    if value:
                        identity[key] = value
                nested = data.get("model")
                if isinstance(nested, dict):
                    clean_nested = {key: value for key in ("id", "providerID") if (value := safe_string(nested.get(key)))}
                    if clean_nested:
                        identity["model"] = clean_nested
                model_id = identity.get("modelID") or (identity.get("model", {}).get("id"))
                if model_id:
                    model, _provider = _opencode_model_identity(identity)
                    item["model"] = model
                tokens = data.get("tokens")
                if isinstance(tokens, dict):
                    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                    item["token_count"] = sum(token_value(tokens.get(key)) for key in ("input", "output")) + sum(token_value(cache.get(key)) for key in ("read", "write"))

            for entry, index, part_id, part_created in tools:
                state = entry.get("state") if isinstance(entry.get("state"), dict) else {}
                if part_id is None:
                    tool_id = safe_string(entry.get("id")) or f"{message_id}:tool:{index}"
                    name = safe_string(entry.get("name")) or "tool"
                    status = safe_string(state.get("status")) or "unknown"
                    time_obj = entry.get("time") if isinstance(entry.get("time"), dict) else {}
                    timestamp = valid_ms(time_obj.get("created")) or row_timestamp
                else:
                    tool_id = safe_string(entry.get("callID")) or safe_string(part_id) or f"{message_id}:tool:{index}"
                    name = safe_string(entry.get("tool")) or "tool"
                    status = safe_string(state.get("status")) or "unknown"
                    state_time = state.get("time") if isinstance(state.get("time"), dict) else {}
                    timestamp = valid_ms(state_time.get("start")) or valid_ms(part_created)
                tool = {"id": tool_id, "name": name, "tool_name": name, "status": status, "has_args": "input" in state and state.get("input") is not None}
                if timestamp is not None:
                    tool["timestamp"] = timestamp
                tool_calls.append(tool)
            messages.append(item)
        result = {"messages": messages, "tool_calls": tool_calls, "tool_executions": list(tool_calls)}
    except BaseException:
        try:
            conn.rollback()
        except BaseException:
            pass
        try:
            conn.close()
        except BaseException:
            pass
        raise
    try:
        conn.rollback()
    finally:
        conn.close()
    return result


def get_session_detail(tool: str, session_id: str) -> Dict[str, Any]:
    key = str(tool or "").strip().lower()
    if key not in SESSION_TOOLS:
        raise ValueError(f"Unsupported session tool: {tool}")

    raw = _raw_sessions_for_tool(key).get(str(session_id))
    if not raw:
        raise FileNotFoundError(f"{TOOL_LABELS.get(key, key.title())} session not found: {session_id}")

    session = _summarize_session(raw)
    if session is None:
        raise FileNotFoundError(f"{TOOL_LABELS.get(key, key.title())} session not found: {session_id}")
    session.pop("_active_intervals", None)

    turns = [dict(t, _tool=key) for t in raw.get("turns", [])]
    res = {
        "session": session,
        "turns": _public_turns(turns),
        "timestamp": datetime.now().isoformat(),
    }
    # Detail-only: how much of what is on screen actually carries a duration.
    # Never added to session-list payloads, where this would cost a scan per row.
    res["speed_measurement"] = turn_measurement_summary(
        [t.get("_speed") for t in turns]
    )
    if key == "hermes":
        res.update(_hermes_rich_session_detail(str(session_id), raw, session))
    elif key in ("antigravity_cli", "antigravity"):
        res.update(_antigravity_rich_session_detail(str(session_id), raw, session))
    elif key == "opencode":
        # The session and turns above come from the cached loader; this is a fresh
        # read of OpenCode's store on every open. If it fails, return the session
        # without its message timeline instead of failing the whole detail, as the
        # Hermes and Antigravity readers do.
        try:
            res.update(_opencode_rich_session_detail(str(session_id), raw, session))
        except (OSError, sqlite3.Error, ValueError) as error:
            logger.warning("OpenCode detail: message metadata unavailable for session %s: %s", session_id, error)
            res.update({"messages": [], "tool_calls": [], "tool_executions": []})
    return res


def get_codex_sessions_data(
    period: str,
    limit: Optional[int] = None,
    include_review_sessions: Optional[bool] = None,
) -> Dict[str, Any]:
    return get_sessions_data("codex", period, limit=limit, include_review_sessions=include_review_sessions)


def get_codex_session_detail(session_id: str) -> Dict[str, Any]:
    return get_session_detail("codex", session_id)
