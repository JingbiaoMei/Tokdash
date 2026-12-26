from __future__ import annotations

import inspect
import json
import logging
import os
import re
import sqlite3
import threading
import hashlib
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import clientpaths
from .codex_quota_windows import classify_codex_api_windows
from .filelock import process_lock
from .pricing import PricingDatabase
from .usage_buckets import add_bucket, sql_bucket_expression, sql_bucket_key, sql_monthly_query

logger = logging.getLogger(__name__)


SCHEMA_VERSION = 14
SIGNATURE_VERSION = 3


class UsageDatabaseSchemaTooNewError(RuntimeError):
    """The usage database was written by a newer Tokdash than this build.

    Terminal for this process, not a transient cache fault: migrations only run
    forward, so no amount of retrying makes a newer database readable. Every
    cache fallback re-raises this before degrading to the source-log parsers —
    treating it as "the cache is sick, reread the logs" turns one stale process
    into a full-history reparse on *every* request, which is how a single
    version skew pinned a live server at multi-GB RSS until it was restarted.

    Carries the operator-actionable facts: which database, what it holds, and
    what this build supports.
    """

    def __init__(self, *, path: Any, found: int, supported: int) -> None:
        self.path = Path(str(path))
        self.found = int(found)
        self.supported = int(supported)
        super().__init__(
            f"usage database schema {self.found} at {self.path} is newer than "
            f"this Tokdash supports (<= {self.supported}); run `tokdash update` "
            "and restart any other Tokdash processes using this data directory"
        )


def read_stored_schema_version(conn: sqlite3.Connection) -> Optional[int]:
    """Schema version recorded in ``meta``, or None if this DB predates it.

    None covers both a brand-new (tableless) file and a legacy database with no
    ``schema_version`` row; both are migrated forward normally.
    """
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone() is None:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        return None
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return None


class UsageDatabaseNeedsMigrationError(RuntimeError):
    """The usage database is on an older layout that this build migrates forward.

    The mirror of :class:`UsageDatabaseSchemaTooNewError`, and deliberately the
    opposite signal: a newer database never becomes readable by this build, while
    an older one does as soon as the migration chain has run. A read-only route
    must not be the thing that runs it -- ``read_connection`` carries no DDL by
    design -- so the honest answer is "not yet, retry after the next sync", not
    SQLite's ``no such column`` dressed up as an unexpected server fault.
    """

    def __init__(self, *, path: Any, found: Optional[int], supported: int) -> None:
        self.path = Path(str(path))
        self.found = found
        self.supported = int(supported)
        super().__init__(
            f"usage database at {self.path} is on schema "
            f"{found if found is not None else 'unknown'} and this Tokdash is "
            f"still migrating it to schema {supported}; the next sync finishes "
            "the migration, so retry shortly"
        )


#: Columns a stored-timing read touches. They arrive with SCHEMA_VERSION 10, so a
#: database a previous build wrote is valid, readable, and missing every one of
#: them. Probe the columns rather than trusting the number in ``meta``: a
#: half-finished migration, or a database rebuilt by hand, both look current in
#: ``meta`` and still fail the SELECT.
SPEED_COLUMNS = (
    "speed_tokens",
    "speed_ms",
    "speed_calls",
    "speed_kind",
    "speed_token_basis",
    "speed_status",
)


def speed_columns_present(conn: sqlite3.Connection) -> bool:
    """True when ``usage_entries`` carries every stored-timing column.

    One ``PRAGMA table_info``, so it is cheap enough to run per request. It reads
    the catalog the connection is already pinned to, which is exactly the layout
    the next SELECT in the same transaction will face.
    """
    try:
        names = {str(row[1]) for row in conn.execute("PRAGMA table_info(usage_entries)")}
    except sqlite3.Error:
        return False
    return all(column in names for column in SPEED_COLUMNS)


def raise_if_usage_db_incompatible(db_path: Optional[Path] = None) -> None:
    """Cheap pre-flight: refuse a too-new database before any source discovery.

    The full ``_connect`` path already rejects one, but callers reach it only
    after enumerating their source files — a recursive scan of thousands of
    session logs. Since the failure is deliberately not cached, every request
    would repeat that scan and hold a compute slot just to fail again. This runs
    first: a read-only open and one ``meta`` lookup, no DDL and no migration.

    Silent on anything else. A missing, corrupt or unopenable file is not this
    function's call to make — the normal connect path reports it, and the
    ordinary cache fallbacks still cover it.
    """
    path = Path(db_path) if db_path is not None else usage_db_path()
    if not path.exists():
        return
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except (sqlite3.Error, ValueError, OSError):
        return
    try:
        conn.row_factory = sqlite3.Row
        found = read_stored_schema_version(conn)
    except sqlite3.Error:
        return
    finally:
        conn.close()
    if found is not None and found > SCHEMA_VERSION:
        raise UsageDatabaseSchemaTooNewError(
            path=path, found=found, supported=SCHEMA_VERSION
        )

# What a persistent usage row must carry to be priceable without rereading its
# source log: the `_billing` provenance record built by the parsers below and
# stored in usage_entries.billing_json. Every persistent usage-parser signature
# folds this in, so a change to the stored billing shape rebuilds those rows
# exactly like a parser-version bump. Bump ONLY when the billing record's own
# format changes — not when a parser changes what it puts in one.
USAGE_ENTRY_FORMAT_VERSION = 1

#: meta key holding the monotonic measurement generation. It advances with every
#: committed change to the stored timing statistics, so a comparison cache can
#: key on "has any timing moved?" for the price of one indexed meta lookup
#: instead of a whole-corpus scan. See UsageEntryStore.measurement_generation().
MEASUREMENT_GENERATION_META_KEY = "measurement_generation_v1"

#: Entry key under which a parser hands back its output-speed measurement, and
#: used only by opt-in derived-cache readers. Private for the same reason as
#: ``_billing``: the timing statistics belong to the row, but not to the public
#: usage payload, so ``public_usage_entry`` strips it and existing payloads keep
#: their exact current shape.
SPEED_ENTRY_KEY = "_speed"

# Private keys stripped from a stored row before it is serialized into
# raw_json, so /api/usage, /api/tools, `tokdash export` and query_entries()
# never see them. Billing provenance lives in its own column instead, and
# output-speed timing lives in a separate disposable database. Deduplication
# metadata remains in the per-file candidate table.
PRIVATE_ENTRY_KEYS = ("_billing", SPEED_ENTRY_KEY, "_session_id", "_dedup")

#: The six flat fields a parser may hand in instead of the nested private key.
#: Read by :func:`_speed_for_storage`, then removed from the stored blob.
SPEED_ENTRY_FIELDS = (
    "speed_tokens",
    "speed_ms",
    "speed_calls",
    "speed_kind",
    "speed_token_basis",
    "speed_status",
)


class UsageFileVanished(FileNotFoundError):
    """The file a parser was handed to parse disappeared between enumeration and open.

    Discovery and parsing are not atomic: ``_file_signatures()`` enumerates a
    path, the client deletes it, and the per-file callback then opens a path
    that is gone. A parser must NOT translate that into an empty entry list —
    under ``file_replace`` an empty list means "this file now has zero
    entries", so the sync's commit would delete every stored row for the path,
    durable mode included (``keep_missing`` only rescues files absent from the
    *enumerated set*, never a file enumerated-then-vanished).

    The signal is deliberately narrow: a parser raises it only for the open of
    the exact file the caller handed it (``filename`` records that path), never
    for an auxiliary ``FileNotFoundError`` from deeper code. ``sync_files``
    re-verifies ``exc.filename`` against the signature before honoring it, and
    every other exception keeps its current behavior of failing the sync, so a
    real parser bug can never be swallowed into stale rows behind a green sync.
    """

    def __init__(self, path: str):
        super().__init__(2, "No such file or directory", str(path))
        self.filename = str(path)


class UsageTailSliceIncomplete(RuntimeError):
    """A parser could not make sense of the SLICE the store handed it.

    Tail append hands a parser the bytes after the stored offset and stores what
    comes back. Parsers whose rows are self-contained cannot tell a slice from a
    file and must not try. A parser that pairs records ACROSS lines can, and has to:
    a bracket that opens before the offset, or a duration that arrives for a row an
    earlier append already stored, is not evidence that the call had no timing -- it
    is evidence that the slice was too short. Reading only the tail in that case
    would leave the row unmeasured forever, because nothing ever revisits it.

    Raising this asks for the conservative path: ``sync_files`` already falls back
    to a whole-file parse when a tail parse cannot deliver, so a timing that
    straddles an append boundary arrives late instead of being lost, and the
    incremental path stays available for every append where the records do fit.
    """

# quota_history consumption: reset times within this many seconds are treated as the same
# physical window, absorbing the ±1s poll-to-poll jitter (and Codex start-of-window
# splinters) that would otherwise split one window into two epochs and double/under-count.
# Genuinely distinct windows are far larger than this (>= ~1h in real data), so they are
# never merged.
RESET_JITTER_SECONDS = 5
QUOTA_RECOVERY_EPSILON_PERCENT = 0.5

# quota_history consumption/points: at a window rollover, providers can return the OLD
# window's near-max used_percent stamped with the NEW window's resets_at for one ~15-minute
# sample, then revert. Two shapes, opposite effects: an interior lone peak (0 -> 100 -> 2)
# over-counts consumption by the spike; a leading carry-over (100 -> 2 as the first reading
# of a new epoch) under-counts by becoming the running-high baseline and masking the whole
# window. Both are physically impossible within one window (used_percent only rises until
# reset), so a same-epoch reversion of at least this many percentage points is dropped as a
# torn read before points/consumption are derived. See `_drop_torn_reads`.
QUOTA_TORN_READ_MIN_PERCENT = 40.0

# Ceiling on how many promotion-blocked keys the survivor reparse will name in
# one DELETE. Past it the sync fails instead of guessing, which is the
# conservative outcome the unconditional abort used to produce.
_UNRESOLVED_KEY_LIMIT = 4000

_WRITE_LOCK = threading.RLock()
_SCHEMA_LOCK = threading.RLock()
_SCHEMA_READY: set[str] = set()


class UsageFileUnreadable(RuntimeError):
    """The enumerated file is present but its contents could not be decoded.

    The sibling of :class:`UsageFileVanished`, and the same sync consequence is
    the entire point: under ``file_replace`` an empty entry list means "this file
    now has zero entries", so a commit would delete every row stored for a file
    that merely went unreadable — corrupt frame, a header format this build does
    not read, a file held without share-read. The rows are the user's history and
    the file is still on disk, so a failed read must not answer "zero".

    Parsers raise it instead of returning ``[]``; ``sync_files`` keeps the file's
    rows AND its prior signature, so a later sync reparses it once it reads
    again. Recovery is automatic: the rows return when the file does.

    ``reason`` is the parser's own classifier, for the log line only.
    """

    def __init__(self, path: str, reason: str = ""):
        super().__init__(f"{path}: {reason}" if reason else str(path))
        self.filename = str(path)
        self.reason = reason


class _SyncFlight:
    """One source's in-process sync gate: a lock, and how many syncs completed."""

    __slots__ = ("lock", "completed")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.completed = 0


_sync_flights: dict[tuple[str, str], _SyncFlight] = {}
_sync_flights_guard = threading.Lock()


def _single_flight_sync(db_path: Path, kind: str, name: str, run: Callable[[], bool]) -> bool:
    """Run ``run`` unless an identical sync finished while this caller waited for it.

    Parsing happens outside the store's process lock on purpose, so before this
    gate every request thread that found a source changed parsed it on its own:
    a dashboard refresh fans out to several routes, each of which syncs Codex and
    Claude, and a live multi-hundred-MB rollout was parsed once per thread, at
    the same moment, for the same rows. Serialising per (database, source) and
    letting a waiter skip when the holder's sync completed keeps one parse per
    change. A waiter that arrived while nothing was in flight -- or whose holder
    raised -- still syncs, so sequential callers see exactly what they did before.
    The result the skipper serves is at most one sync older than its own would
    have been, the same window a request already accepts between its scan and
    its read. Cross-process callers are unaffected; ``usage_db_process_lock``
    still covers the write.
    """
    key = (str(db_path), f"{kind}:{name}")
    with _sync_flights_guard:
        flight = _sync_flights.get(key)
        if flight is None:
            flight = _sync_flights[key] = _SyncFlight()
        seen = flight.completed
    with flight.lock:
        if flight.completed != seen:
            return False
        changed = run()
        flight.completed += 1
        return changed
_CODEX_PERCENT_SCALE_REPAIR_META_KEY = "quota_codex_percent_scale_repair_v2"
_CODEX_PERCENT_SCALE_REPAIR_DONE = "done"
_GROK_EMAIL_REPAIR_META_KEY = "quota_grok_email_scrub_v1"
# Identity of the pricing data+implementation the stored usage costs were
# computed under. Advanced only by a committed repricing transaction.
_PRICING_IDENTITY_META_KEY = "usage_pricing_identity_v1"

# The Stats contribution fetch. Shared verbatim by contribution_days() and
# contribution_day_rows(), so OpenClaw can read it inside its own snapshot
# rather than opening a second one that could straddle a racing write.
_CONTRIBUTION_DAYS_SQL = """
            SELECT
                date(timestamp / 1000, 'unixepoch', 'localtime') AS day,
                source,
                model,
                provider,
                SUM(input) AS input_sum,
                SUM(output) AS output_sum,
                SUM(cache_read) AS cache_read_sum,
                SUM(cache_write) AS cache_write_sum,
                SUM(reasoning) AS reasoning_sum,
                COUNT(*) AS row_count,
                SUM(CASE WHEN cost > 0 THEN cost ELSE 0 END) AS cost_priced_sum,
                SUM(CASE WHEN cost <= 0 AND cost_authoritative = 0 THEN input ELSE 0 END) AS input_unpriced,
                SUM(CASE WHEN cost <= 0 AND cost_authoritative = 0 THEN output ELSE 0 END) AS output_unpriced,
                SUM(CASE WHEN cost <= 0 AND cost_authoritative = 0 THEN cache_read ELSE 0 END) AS cache_read_unpriced,
                SUM(CASE WHEN cost <= 0 AND cost_authoritative = 0 THEN cache_write ELSE 0 END) AS cache_write_unpriced
            FROM usage_entries
        """


# The /api/insights fetch. One scan grouped finely enough to fold into every
# time-shaped facet (hour-of-day, weekday, weekday x hour, daily, models, tools)
# without going back to the database per facet. Grouping is sparse in practice --
# a year of heavy multi-tool use lands around 7.5k groups -- so the fold stays
# cheap no matter how many facets a caller asks for.
#
# Deliberately NOT grouped by file_path: that is one group per file per hour and
# explodes the row count. The projects facet gets its own coarser scan below.
_INSIGHT_ROWS_SQL = """
            SELECT
                date(timestamp / 1000, 'unixepoch', 'localtime') AS day,
                CAST(strftime('%H', timestamp / 1000, 'unixepoch', 'localtime') AS INTEGER) AS hour,
                source,
                model,
                provider,
                SUM(input + cache_write + cache_read) AS prompt_sum,
                SUM(cache_read) AS cached_sum,
                SUM(input + output + cache_read + cache_write + reasoning) AS tokens_sum,
                SUM(cost) AS cost_sum,
                SUM(message_count) AS message_count_sum,
                COUNT(*) AS row_count
            FROM usage_entries
        """

# The projects facet. Grouped by file_path only, which the caller joins to
# session_records to recover a project name. usage_entries has no project column,
# but file_path is populated for every file-backed source and is the same path
# session_records indexes, so the attribution is a lookup rather than a migration.
_INSIGHT_PROJECT_SQL = """
            SELECT
                file_path,
                SUM(input + output + cache_read + cache_write + reasoning) AS tokens_sum,
                SUM(cost) AS cost_sum,
                SUM(message_count) AS message_count_sum
            FROM usage_entries
        """


# The folder Claude Code checks a subagent's worktree out to: agent-<agentId>,
# the same name as the subagent's own log.
_CLAUDE_AGENT_WORKTREE_NAME = re.compile(r"agent-[0-9a-f]{17}")


def _claude_worktree_subagent_parent(path: str, project: str) -> Optional[str]:
    """The parent transcript of a Claude subagent stored under an agent worktree's name.

    Claude parsers before v5 named a subagent run in
    ``<repo>/.claude/worktrees/agent-<id>`` after that folder: its own worktree
    (``isolation: "worktree"``), or another agent's its parent session had moved
    into. A reparse corrects the row, but not one whose log is gone (Claude deletes
    transcripts after ``cleanupPeriodDays``, 30 by default) and that the durable
    store still holds. Its parent ``<session>.jsonl`` record still names the repo,
    and is the project the Sessions view already shows for the merged session.
    """
    if not _CLAUDE_AGENT_WORKTREE_NAME.fullmatch(project):
        return None
    head, name = os.path.split(path)
    session_dir, folder = os.path.split(head)
    if not name.endswith(".jsonl") or folder != "subagents" or not os.path.basename(session_dir):
        return None
    return session_dir + ".jsonl"


def model_rank_key(row: dict[str, Any]) -> tuple[int, float, str]:
    """Ordering for every model list the API returns: most tokens first.

    These lists used to be sorted by cost, which ranked an expensive model above
    the one that actually did the work -- ``top_models`` is documented as "top N
    models by token usage" and did not behave that way. The two orderings agree
    over short windows, which is why the mismatch stayed invisible until a year
    of data pulled them apart. Cost breaks ties, then name, so the order does not
    depend on which source happened to be folded in first.
    """
    return (
        -int(row.get("tokens", 0) or 0),
        -float(row.get("cost", 0.0) or 0.0),
        str(row.get("name", "")),
    )


def model_cost_rank_key(row: dict[str, Any]) -> tuple[float, int, str]:
    """Ordering for the spend view: most expensive first.

    The mirror of :func:`model_rank_key`, for the one surface that genuinely
    ranks by money -- the dashboard's "Top Models by Cost" panel. Tokens break a
    tie. Kept beside the token key so the two cannot drift apart.
    """
    return (
        -float(row.get("cost", 0.0) or 0.0),
        -int(row.get("tokens", 0) or 0),
        str(row.get("name", "")),
    )


def _as_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _dict_or_none(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _codex_window_used_percent_from_raw(bucket: str, raw_json: str | None) -> float | None:
    try:
        raw = json.loads(raw_json or "{}")
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    usage = _dict_or_none(raw.get("usage"))
    if usage is None:
        return None

    if bucket in {"5h", "7d"}:
        # Mirror _usage_rate_limits precedence: an explicit rate_limits.primary/secondary
        # wins; rate_limit windows only fill the gaps.
        rate_limits = _dict_or_none(usage.get("rate_limits"))
        if rate_limits is not None:
            windows = classify_codex_api_windows(
                _dict_or_none(rate_limits.get("primary")),
                _dict_or_none(rate_limits.get("secondary")),
            )
            window = windows.get(bucket)
            if window is not None:
                return _as_float(window.get("used_percent"))
        rate_limit = _dict_or_none(usage.get("rate_limit"))
        if rate_limit is not None:
            primary = _dict_or_none(rate_limit.get("primary_window"))
            secondary = _dict_or_none(rate_limit.get("secondary_window"))
            if primary is None and secondary is None:
                # Flat legacy shape: "rate_limit" IS the 5h window. A 7d row's value came
                # from additional_rate_limits, so it cannot be re-derived from here.
                return _as_float(rate_limit.get("used_percent")) if bucket == "5h" else None
            window = classify_codex_api_windows(primary, secondary).get(bucket)
            return _as_float(window.get("used_percent")) if window is not None else None
        return None

    item = _dict_or_none(raw.get("additional_rate_limit"))
    if item is None:
        return None
    feature = str(item.get("metered_feature") or "")
    if not feature:
        return None
    nested = _dict_or_none(item.get("rate_limit")) or item
    primary = _dict_or_none(nested.get("primary_window"))
    secondary = _dict_or_none(nested.get("secondary_window"))
    if bucket in {f"{feature}_5h", f"{feature}_7d"}:
        suffix = "7d" if bucket.endswith("_7d") else "5h"
        window = classify_codex_api_windows(primary, secondary).get(suffix)
        return _as_float(window.get("used_percent")) if window is not None else None
    if bucket == feature and primary is None and secondary is None:
        # Legacy single-window shape keeps the unsuffixed bucket id (see codex.py).
        return _as_float(nested.get("used_percent"))
    return None


def _repair_codex_api_percent_scale_rows(conn: sqlite3.Connection) -> int:
    """Rewrite codex_api rows whose used_percent was fraction-scaled by the old parser.

    A corrupted row is provable from its own raw payload: the API value sits in (0, 1]
    (percent scale, so at most 1% used) while the stored value equals value*100. The scan
    is incremental — the meta key holds the highest row id already checked, so rows a
    stale old-parser process writes after the initial sweep still get repaired on a later
    open. Once a scan over newly written rows finds nothing to repair (every writer is on
    the fixed parser), the key flips to "done" and the scan never runs again.
    """
    state_row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (_CODEX_PERCENT_SCALE_REPAIR_META_KEY,)
    ).fetchone()
    state = str(state_row["value"]) if state_row is not None else ""
    if state == _CODEX_PERCENT_SCALE_REPAIR_DONE:
        return 0
    try:
        watermark = int(state)
    except ValueError:
        watermark = 0
    rows = conn.execute(
        """
        SELECT id, bucket, used_percent, raw_json
        FROM quota_snapshots
        WHERE id > ?
          AND provider = 'codex'
          AND source = 'codex_api'
          AND status = 'ok'
          AND used_percent > 0
          AND raw_json IS NOT NULL
        """,
        (watermark,),
    ).fetchall()
    updates: list[tuple[float, int]] = []
    max_id = watermark
    for row in rows:
        max_id = max(max_id, int(row["id"]))
        stored = _as_float(row["used_percent"])
        if stored is None:
            continue
        raw_used = _codex_window_used_percent_from_raw(str(row["bucket"]), row["raw_json"])
        if raw_used is None or not (0.0 < raw_used <= 1.0):
            continue
        scaled = round(raw_used * 100.0, 4)
        if abs(stored - scaled) <= 0.0001 and abs(stored - raw_used) > 0.0001:
            updates.append((round(raw_used, 4), int(row["id"])))
    if updates:
        conn.executemany("UPDATE quota_snapshots SET used_percent = ? WHERE id = ?", updates)
    # An empty scan range proves nothing about the writer fleet, so only a non-empty
    # clean scan may declare the repair finished.
    next_state = _CODEX_PERCENT_SCALE_REPAIR_DONE if (rows and not updates) else str(max_id)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
        (_CODEX_PERCENT_SCALE_REPAIR_META_KEY, next_state),
    )
    return len(updates)


def _scrub_json_key(value: Any, key_to_remove: str) -> Any:
    if isinstance(value, dict):
        return {
            key: _scrub_json_key(child, key_to_remove)
            for key, child in value.items()
            if key.lower() != key_to_remove.lower()
        }
    if isinstance(value, list):
        return [_scrub_json_key(child, key_to_remove) for child in value]
    return value


def _repair_grok_snapshot_email_rows(conn: sqlite3.Connection) -> int:
    """Remove email fields persisted by the early Grok error-snapshot parser."""
    done = conn.execute(
        "SELECT 1 FROM meta WHERE key = ?", (_GROK_EMAIL_REPAIR_META_KEY,)
    ).fetchone()
    if done is not None:
        return 0
    rows = conn.execute(
        "SELECT id, raw_json FROM quota_snapshots WHERE provider = 'grok' AND raw_json LIKE '%\"email\"%'"
    ).fetchall()
    updates: list[tuple[str, int]] = []
    for row in rows:
        try:
            raw = json.loads(row["raw_json"] or "{}")
        except Exception:
            continue
        scrubbed = _scrub_json_key(raw, "email")
        updates.append((json.dumps(scrubbed, separators=(",", ":"), sort_keys=True), int(row["id"])))
    if updates:
        conn.executemany("UPDATE quota_snapshots SET raw_json = ? WHERE id = ?", updates)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, 'done')",
        (_GROK_EMAIL_REPAIR_META_KEY,),
    )
    return len(updates)


def _quota_history_uses_adjacent_deltas(provider: str, bucket: str, resets_at: Any) -> bool:
    """Whether quota consumption should count adjacent positive deltas.

    Fixed-window limits are better handled by the running-high path below: a reset advances
    ``resets_at`` and starts a new baseline, while transient dips inside one reset epoch do
    not inflate usage. Codex's primary and suffixed feature weekly buckets are rolling
    7-day windows, so usage can age out while ``resets_at`` stays stable. Rows without a
    reset timestamp have the same ambiguity: a reset is visible only as a drop.

    Legacy Codex metered-feature buckets without a ``_7d`` suffix are not distinguishable
    here without parsing raw JSON for every history row; those keep fixed-window semantics
    unless ``resets_at`` is missing.
    """
    if resets_at is None:
        return True
    if provider == "codex" and (bucket == "7d" or bucket.endswith("_7d")):
        return True
    return False


def _quota_adjacent_consumed_delta(prev: float, pct: float, prior_high: float | None) -> float:
    """Positive adjacent delta, with transient recovery to a prior high suppressed.

    Rolling/unknown-reset windows need adjacent deltas so real usage after an age-out/drop
    still counts. The hard ambiguous case is a low outlier that simply recovers to the
    previous high. Treat recovery to within a small band around that prior high as noise;
    if it rises clearly above the old high, count only the excess above the old high.
    """
    if pct <= prev:
        return 0.0
    delta = pct - prev
    if prior_high is not None and prev < prior_high and pct >= prior_high - QUOTA_RECOVERY_EPSILON_PERCENT:
        delta = max(0.0, pct - prior_high)
    return 0.0 if delta <= QUOTA_RECOVERY_EPSILON_PERCENT else delta


def _drop_torn_reads(
    ordered: list[tuple[int, float, Any]], reset_epoch: dict[Any, Any]
) -> list[tuple[int, float, Any]]:
    """Drop reset-boundary torn-read samples from a per-series ordered reading list.

    Display/derivation-only: this filters the list used to build `points` and
    `consumption`; it never touches raw DB rows. A reading is dropped when it is
    >= QUOTA_TORN_READ_MIN_PERCENT above the *immediate next* reading in the same epoch,
    and either it is that epoch's first reading (leading carry-over) or it is also
    >= QUOTA_TORN_READ_MIN_PERCENT above the *immediate previous* reading in the same epoch
    (interior lone peak). Neighbours in a different epoch (or missing) count as absent, so a
    reversion that can't be confirmed within the same window is never dropped.
    """

    def epoch(resets_at: Any) -> Any:
        return reset_epoch.get(resets_at, resets_at)

    keep = [True] * len(ordered)
    for i, (_ts, pct, rst) in enumerate(ordered):
        e = epoch(rst)
        nxt = (
            ordered[i + 1][1]
            if i + 1 < len(ordered) and epoch(ordered[i + 1][2]) == e
            else None
        )
        if nxt is None or pct - nxt < QUOTA_TORN_READ_MIN_PERCENT:
            continue
        prv = (
            ordered[i - 1][1]
            if i - 1 >= 0 and epoch(ordered[i - 1][2]) == e
            else None
        )
        if prv is None or pct - prv >= QUOTA_TORN_READ_MIN_PERCENT:  # leading OR interior peak
            keep[i] = False
    return [row for k, row in zip(keep, ordered) if k]


def persistent_usage_db_enabled() -> bool:
    value = os.environ.get("TOKDASH_USAGE_DB", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def usage_db_path() -> Path:
    """Delegates to :func:`tokdash.clientpaths.usage_db_path` (Tier 0 seams refactor)."""
    return clientpaths.usage_db_path()


@contextmanager
def usage_db_process_lock(db_path: Optional[Path] = None):
    """Serialize DB writes/resyncs across Tokdash processes when supported.

    Thin wrapper delegating to :func:`tokdash.filelock.process_lock` (Tier 0 seams
    refactor) so this module's lock contract — and the additional process-local
    ``_WRITE_LOCK`` serialization below — stays exactly as it was for callers.
    """
    path = db_path or usage_db_path()
    with _WRITE_LOCK:
        with process_lock(Path(str(path) + ".lock")):
            yield


def durable_usage_db_enabled() -> bool:
    value = os.environ.get("TOKDASH_USAGE_DB_DURABLE", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, set):
        return sorted(value)
    return str(value)


def stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=_json_default)


# Parser source content hashes, cached on (mtime_ns, size) so repeated API
# requests do not re-hash the same unchanged file.
_parser_hash_cache: dict[str, tuple[tuple[int, int], str]] = {}
_parser_hash_cache_guard = threading.Lock()


def _parser_file_content_hash(path: Path, stat_result: os.stat_result) -> str:
    key = str(path)
    file_sig = (int(stat_result.st_mtime_ns), int(stat_result.st_size))
    with _parser_hash_cache_guard:
        cached = _parser_hash_cache.get(key)
        if cached is not None and cached[0] == file_sig:
            return cached[1]
    digest = hashlib.sha1(path.read_bytes()).hexdigest()
    with _parser_hash_cache_guard:
        _parser_hash_cache[key] = (file_sig, digest)
    return digest


def parser_code_signature(obj: Any) -> dict[str, Any]:
    """Return a cheap content signature for an implementation module.

    NOT the usage-cache parse identity any more. Every coding-tool parser lives
    in one module, so one hash of it was shared by all of them and editing a
    single parser invalidated every persistently stored source. Usage parsers
    now declare an explicit ``persistent_parser_version`` instead — see
    ``BaseParser.persistent_parser_signature`` and
    docs/development/technical-notes/USAGE_CACHE_IDENTITY.md.

    Still used where a whole module's content genuinely IS the identity: the
    pricing implementation below, and a handful of single-purpose helpers in
    ``sessions.py``. The signature is content-based (NOT path/mtime-based) so a
    reinstall that leaves the code byte-identical — e.g. ``pipx upgrade``
    restamping every installed file's mtime — does not invalidate anything.
    """
    try:
        obj = getattr(obj, "__wrapped__", obj)
        if inspect.isclass(obj):
            label = f"{obj.__module__}.{obj.__name__}"
            path = inspect.getsourcefile(obj)
        elif inspect.isfunction(obj):
            label = f"{obj.__module__}.{obj.__name__}"
            path = inspect.getsourcefile(obj)
        else:
            cls = obj.__class__
            label = f"{cls.__module__}.{cls.__name__}"
            path = inspect.getsourcefile(cls)
        if not path:
            return {"object": label}
        file_path = Path(path)
        stat = file_path.stat()
        return {
            "object": label,
            "content_sha1": _parser_file_content_hash(file_path, stat),
        }
    except Exception:
        return {"object": obj.__class__.__name__}


def persistent_pricing_signature(pricing_db: PricingDatabase) -> dict[str, Any]:
    """Identify effective pricing data and the code that interprets it.

    This is the *pricing* identity, and it is deliberately kept OUT of every
    parse signature. Persistent rows carry the billing inputs they were priced
    from, so a change here is applied by :meth:`UsageEntryStore.apply_pricing`
    — recomputing stored costs in one transaction — rather than by marking
    unchanged source logs as changed. Both components are content-based so
    reinstall paths and mtimes do not affect the identity.
    """
    try:
        content = tuple(pricing_db.content_signature())
    except (OSError, AttributeError, ValueError, TypeError):
        content = ("pricing-content-v1", "missing", 0, "")
    return {
        "content": content,
        "implementation": parser_code_signature(PricingDatabase),
    }


# ---------------------------------------------------------------------------
# Billing provenance
#
# A persistent usage row stores WHAT it was billed on, not only what it cost.
# Two kinds:
#
#   pricing  the row's cost is Tokdash's own, computed from these token counts
#            against the named model candidates (tried in order, first non-zero
#            wins — that is how a parser with a provider-qualified fallback
#            prices today). `fallback` is an optional source-reported cost used
#            only when no candidate resolves, which is how OpenClaw bills.
#   fixed    the cost the source itself reported. Tokdash never recomputes it,
#            so a pricing edit can never move a provider-reported number.
#
# The counts here are the arguments the parser passes to get_cost, which are
# NOT always the displayed token buckets: sources fold reasoning into output,
# subtract inclusive cache reads, or bill cache writes at the input rate. Store
# what was billed; display what was parsed.
# ---------------------------------------------------------------------------


def usage_billing_pricing(
    models: Iterable[Any],
    *,
    input_tokens: Any = 0,
    output_tokens: Any = 0,
    cache_read: Any = 0,
    cache_write: Any = 0,
    fallback: Any = None,
) -> dict[str, Any]:
    """Billing inputs for a row Tokdash prices itself."""
    record: dict[str, Any] = {
        "kind": "pricing",
        "models": [str(model or "") for model in models],
        "input": int(input_tokens or 0),
        "output": int(output_tokens or 0),
        "cache_read": int(cache_read or 0),
        "cache_write": int(cache_write or 0),
    }
    if fallback is not None:
        record["fallback"] = float(fallback)
    return record


def usage_billing_fixed(cost: Any) -> dict[str, Any]:
    """Billing record for a cost the source reported; never repriced."""
    try:
        return {"kind": "fixed", "cost": float(cost or 0.0)}
    except (TypeError, ValueError):
        return {"kind": "fixed", "cost": 0.0}


def usage_entry_cost(billing: Any, pricing_db: PricingDatabase) -> float:
    """Cost of one stored row under *pricing_db*, from its billing record.

    Mirrors the live parsers exactly: candidates are tried in order and the
    first non-zero result wins, so a provider-qualified key still shadows the
    bare model name and an unresolved model still costs nothing.
    """
    if not isinstance(billing, dict):
        return 0.0
    kind = str(billing.get("kind") or "")
    if kind == "fixed":
        try:
            return float(billing.get("cost") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    if kind != "pricing":
        return 0.0
    models = billing.get("models")
    cost = 0.0
    try:
        for model in models if isinstance(models, list) else []:
            cost = float(
                pricing_db.get_cost(
                    str(model or ""),
                    int(billing.get("input") or 0),
                    int(billing.get("output") or 0),
                    int(billing.get("cache_read") or 0),
                    int(billing.get("cache_write") or 0),
                )
            )
            if cost > 0:
                return cost
    except (TypeError, ValueError, KeyError):
        return 0.0
    if cost <= 0 and billing.get("fallback") is not None:
        try:
            return float(billing.get("fallback") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    return cost


def usage_billing_json_fixed(cost: Any) -> str:
    return stable_json(usage_billing_fixed(cost))


def public_usage_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """The row as every consumer sees it, minus Tokdash-private provenance."""
    if not any(key in entry for key in PRIVATE_ENTRY_KEYS):
        return entry
    return {key: value for key, value in entry.items() if key not in PRIVATE_ENTRY_KEYS}


def build_source_signature(*, files: Any, pricing: Any = None, parser: Any = None, extra: Any = None) -> str:
    """Serialize one cache identity.

    ``pricing`` is retained for the session-record callers and for tests; the
    usage-entry paths no longer pass it, because pricing changes reprice stored
    rows instead of invalidating their parse (see ``apply_pricing``).
    """
    return stable_json(
        {
            "signature_version": SIGNATURE_VERSION,
            "files": files,
            "pricing": pricing,
            "parser": parser,
            "extra": extra,
        }
    )


def _timestamp_ms(value: Any) -> int:
    try:
        if isinstance(value, datetime):
            dt = value
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.astimezone(timezone.utc).timestamp() * 1000)
        return int(value or 0)
    except Exception:
        return 0


def _int_field(entry: dict[str, Any], key: str) -> int:
    try:
        return int(entry.get(key, 0) or 0)
    except Exception:
        return 0


def _float_field(entry: dict[str, Any], key: str) -> float:
    try:
        return float(entry.get(key, 0.0) or 0.0)
    except Exception:
        return 0.0


def entry_message_count(entry: dict[str, Any]) -> int:
    """How many messages one entry stands for.

    A parser that has no count for a row is describing a single message, so an
    absent messageCount means one. An explicit zero is different: it is a parser
    that knows the real count and put it somewhere else -- Hermes folds an
    N-message session into one entry and marks the sibling rows it emits for the
    other models with zero -- so it has to survive here rather than become one.
    """
    value = entry.get("messageCount")
    if value is None or value == "":
        return 1
    try:
        return int(value)
    except Exception:
        return 1


def _entry_for_storage(entry: dict[str, Any]) -> Optional[dict[str, Any]]:
    source = str(entry.get("source") or "unknown")
    model = str(entry.get("model") or "unknown")
    provider = str(entry.get("provider") or "")
    timestamp = _timestamp_ms(entry.get("timestamp"))
    if timestamp <= 0:
        return None

    raw = dict(entry)
    raw["source"] = source
    raw["model"] = model
    raw["provider"] = provider
    raw["input"] = _int_field(raw, "input")
    raw["output"] = _int_field(raw, "output")
    raw["cacheRead"] = _int_field(raw, "cacheRead")
    raw["cacheWrite"] = _int_field(raw, "cacheWrite")
    raw["reasoning"] = _int_field(raw, "reasoning")
    raw["cost"] = _float_field(raw, "cost")
    raw["timestamp"] = timestamp
    raw["messageCount"] = entry_message_count(raw)
    raw["entry_key"] = _entry_key(raw)
    raw.pop(SPEED_ENTRY_KEY, None)
    raw.pop('output_speed', None)
    # Timing belongs only to the disposable derived cache.
    for _speed_key in SPEED_ENTRY_FIELDS:
        raw.pop(_speed_key, None)
    if not isinstance(raw.get("_billing"), dict):
        # No provenance: the row keeps whatever cost it arrived with and is
        # never repriced, rather than being guessed at from its public buckets.
        raw.pop("_billing", None)
    return raw


def _speed_for_storage(entry: dict[str, Any]) -> dict[str, Any]:
    """Canonical output-speed statistics for one row.

    A parser may either hand back the six flat fields it took from its source, or
    nothing at all. Absent means unmeasured, and unmeasured is stored as explicit
    zeroes with status 'unknown' so a historical row can never be mistaken for a
    call that measured zero milliseconds.
    """
    from .output_speed import CanonicalSpeed, sanitize_stored, unmeasured

    supplied = entry.get(SPEED_ENTRY_KEY)
    if isinstance(supplied, CanonicalSpeed):
        # The readers hang the association's own verdict on the row, and that
        # verdict has been through every rule below by construction. Re-running
        # them here was a dataclass round-trip on each of the ~14k rows a corpus
        # ingests, which measured larger than the association that made it.
        return supplied
    if isinstance(supplied, dict):
        candidate = dict(supplied)
    else:
        candidate = {
            "speed_tokens": entry.get("speed_tokens"),
            "speed_ms": entry.get("speed_ms"),
            "speed_calls": entry.get("speed_calls"),
            "speed_kind": entry.get("speed_kind"),
            "speed_token_basis": entry.get("speed_token_basis"),
            "speed_status": entry.get("speed_status"),
        }
    if not any(
        candidate.get(key) not in (None, "", 0, 0.0)
        for key in ("speed_tokens", "speed_ms", "speed_calls", "speed_kind", "speed_status")
    ):
        return unmeasured()
    return sanitize_stored(candidate)


def _speed_field(entry: dict[str, Any], name: str, default: Any) -> Any:
    speed = entry.get(SPEED_ENTRY_KEY)
    if not isinstance(speed, dict):
        return default
    value = speed.get(name)
    return default if value is None else value


def _speed_int(entry: dict[str, Any], name: str) -> int:
    try:
        return int(_speed_field(entry, name, 0) or 0)
    except (TypeError, ValueError):
        return 0


def _speed_float(entry: dict[str, Any], name: str) -> float:
    try:
        return float(_speed_field(entry, name, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _speed_str(entry: dict[str, Any], name: str) -> str:
    return str(_speed_field(entry, name, "") or "")


def _speed_row(entry: dict[str, Any]) -> tuple:
    """The six speed column values, in INSERT order."""
    return (
        _speed_int(entry, "speed_tokens"),
        _speed_float(entry, "speed_ms"),
        _speed_int(entry, "speed_calls"),
        _speed_str(entry, "speed_kind"),
        _speed_str(entry, "speed_token_basis"),
        _speed_str(entry, "speed_status") or "unknown",
    )


SPEED_INSERT_SUFFIX = (
    ", speed_tokens, speed_ms, speed_calls, speed_kind, speed_token_basis, speed_status"
)
SPEED_PLACEHOLDERS = ", ?, ?, ?, ?, ?, ?"
SPEED_UPDATE_CLAUSE = (
    "speed_tokens = excluded.speed_tokens,\n"
    "                            speed_ms = excluded.speed_ms,\n"
    "                            speed_calls = excluded.speed_calls,\n"
    "                            speed_kind = excluded.speed_kind,\n"
    "                            speed_token_basis = excluded.speed_token_basis,\n"
    "                            speed_status = excluded.speed_status"
)


def _billing_json(entry: dict[str, Any]) -> str:
    billing = entry.get("_billing")
    return stable_json(billing) if isinstance(billing, dict) else ""


def _billing_json_kind(billing_json: str) -> str:
    try:
        billing = json.loads(billing_json or "")
    except (TypeError, ValueError):
        return ""
    return str(billing.get("kind") or "") if isinstance(billing, dict) else ""


def _entry_cost_authoritative(entry: dict[str, Any]) -> int:
    billing = entry.get("_billing")
    return 1 if isinstance(billing, dict) and billing.get("kind") == "fixed" else 0


def _entry_key(entry: dict[str, Any]) -> str:
    """Stable identity for a row the source did not name itself.

    Deliberately price-free. Cost is derived from the fields already in the
    basis plus whatever pricing file happens to be loaded, so it adds no
    identity — but including it made the key move whenever a row was repriced.
    A repriced row would then no longer collide with the same logical entry
    reparsed out of another file, and one duplicate would be counted twice.
    """
    explicit = entry.get("entry_id") or entry.get("message_id") or entry.get("id")
    if explicit:
        return str(explicit)
    basis = {
        "source": entry.get("source"),
        "model": entry.get("model"),
        "provider": entry.get("provider"),
        "timestamp": entry.get("timestamp"),
        "input": entry.get("input"),
        "output": entry.get("output"),
        "cacheRead": entry.get("cacheRead"),
        "cacheWrite": entry.get("cacheWrite"),
        "reasoning": entry.get("reasoning"),
    }
    digest = hashlib.sha1(stable_json(basis).encode("utf-8")).hexdigest()
    return f"hash:{digest}"


def _normalize_file_signatures(file_signatures: Iterable[Any]) -> tuple[tuple[str, int, int], ...]:
    out: list[tuple[str, int, int]] = []
    for item in file_signatures:
        try:
            path, mtime_ns, size = item[:3]
            out.append((str(path), int(mtime_ns), int(size)))
        except Exception:
            continue
    return tuple(sorted(out))


def _session_record_list(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [raw]
    out: list[dict[str, Any]] = []
    try:
        for item in raw:
            if isinstance(item, dict):
                out.append(item)
    except TypeError:
        return []
    return out


def _session_time_bounds(raw: dict[str, Any]) -> tuple[Optional[int], Optional[int]]:
    timestamps: list[int] = []
    for turn in raw.get("turns", []):
        if not isinstance(turn, dict):
            continue
        try:
            timestamp_ms = int(turn.get("timestamp_ms", 0) or 0)
        except (TypeError, ValueError):
            continue
        if timestamp_ms > 0:
            timestamps.append(timestamp_ms)
    if not timestamps:
        return None, None
    return min(timestamps), max(timestamps)


class UsageEntryStore:
    """SQLite-backed persistent cache for normalized token usage rows.

    A ``usage_entries`` row holds the public entry in ``raw_json`` (what every
    caller sees) and its private billing provenance in ``billing_json`` (how
    its cost was arrived at). Keeping them apart is what lets a pricing change
    be a repricing pass — :meth:`apply_pricing` — instead of a reason to reread
    source logs. See docs/development/technical-notes/USAGE_CACHE_IDENTITY.md.
    """

    def __init__(self, db_path: Optional[Path] = None):
        self.path = db_path or usage_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._pricing_db_cache: Optional[PricingDatabase] = None

    def _pricing_db(self) -> PricingDatabase:
        """Lazily built PricingDatabase for cost recompute fallbacks.

        Constructed on first use (not at store init) so importing this module
        stays cheap and the DB reflects the current override file at read time.
        """
        if self._pricing_db_cache is None:
            self._pricing_db_cache = PricingDatabase()
        return self._pricing_db_cache

    def _connect(self, *, ensure_schema: bool = True) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.row_factory = sqlite3.Row
            if ensure_schema:
                self._ensure_schema_once(conn)
        except BaseException:
            # Schema setup runs before the connection is handed out, so a failure
            # here escapes past every `with closing(self._connect())` and leaks the
            # handle. On a corrupt database that is the common path, and on Windows
            # the leaked handle then blocks renaming the file — which made
            # `tokdash db resync` fail on exactly the broken database it exists to
            # repair, and blame a running server for holding it.
            conn.close()
            raise
        return conn

    def _ensure_schema_once(self, conn: sqlite3.Connection) -> None:
        key = str(self.path.resolve())
        if key in _SCHEMA_READY and self._schema_is_current(conn):
            return
        with _SCHEMA_LOCK:
            if key in _SCHEMA_READY and self._schema_is_current(conn):
                return
            self._ensure_schema(conn)
            _SCHEMA_READY.add(key)

    def _schema_is_current(self, conn: sqlite3.Connection) -> bool:
        """Cache validation: the file under this path still carries the current schema.

        ``_SCHEMA_READY`` lives for the whole process, but the file under a cached
        path can be deleted and recreated: pytest 9's
        ``tmp_path_retention_policy = "failed"`` cleans a passed test's tmp dir
        mid-session, and the next test whose node name truncates to the same base
        is re-allocated the same path (a user can also delete the live DB file
        while the server runs). The empty replacement file has no tables, so a
        cached path must be re-verified before the DDL is skipped.
        """
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone() is None:
            return False
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        return version is not None and int(version["value"]) == SCHEMA_VERSION

    def check_compatible(self) -> None:
        """Public pre-flight guard: see :func:`raise_if_usage_db_incompatible`.

        Call this before enumerating source files, not after.
        """
        raise_if_usage_db_incompatible(self.path)

    def _raise_if_schema_too_new(self, conn: sqlite3.Connection) -> None:
        found = read_stored_schema_version(conn)
        if found is not None and found > SCHEMA_VERSION:
            raise UsageDatabaseSchemaTooNewError(
                path=self.path, found=found, supported=SCHEMA_VERSION
            )

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        # Refuse a newer database BEFORE touching it. Everything below this line
        # mutates: journal_mode flips the file into WAL, the DDL adds tables, and
        # the migration chain rewrites rows. None of that is safe against a layout
        # written by a build we do not know, and none of it is reversible.
        self._raise_if_schema_too_new(conn)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS source_state (
                source TEXT PRIMARY KEY,
                signature TEXT NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                entry_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS file_state (
                source TEXT NOT NULL,
                path TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                safe_offset INTEGER NOT NULL DEFAULT 0,
                missing INTEGER NOT NULL DEFAULT 0,
                signature TEXT NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                entry_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (source, path)
            );
            CREATE TABLE IF NOT EXISTS usage_entries (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                file_path TEXT NOT NULL DEFAULT '',
                entry_key TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT '',
                timestamp INTEGER NOT NULL,
                input INTEGER NOT NULL DEFAULT 0,
                output INTEGER NOT NULL DEFAULT 0,
                cache_read INTEGER NOT NULL DEFAULT 0,
                cache_write INTEGER NOT NULL DEFAULT 0,
                reasoning INTEGER NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0,
                message_count INTEGER NOT NULL DEFAULT 1,
                raw_json TEXT NOT NULL,
                billing_json TEXT NOT NULL DEFAULT '',
                cost_authoritative INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS usage_session_inputs (
                source TEXT NOT NULL, session_id TEXT NOT NULL, file_path TEXT NOT NULL,
                PRIMARY KEY(source, session_id, file_path)
            );
            CREATE TABLE IF NOT EXISTS usage_entry_candidates (
                source TEXT NOT NULL,
                file_path TEXT NOT NULL,
                entry_key TEXT NOT NULL,
                raw_json TEXT NOT NULL,
                PRIMARY KEY (source, file_path, entry_key)
            );
            CREATE INDEX IF NOT EXISTS idx_usage_entry_candidates_key
            ON usage_entry_candidates(source, entry_key, file_path);
            CREATE TABLE IF NOT EXISTS session_records (
                tool TEXT NOT NULL,
                session_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                safe_offset INTEGER NOT NULL DEFAULT 0,
                missing INTEGER NOT NULL DEFAULT 0,
                signature TEXT NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                started_at_ms INTEGER,
                last_seen_at_ms INTEGER,
                raw_json TEXT NOT NULL,
                activity_json TEXT,
                PRIMARY KEY (tool, file_path, session_id)
            );
            CREATE TABLE IF NOT EXISTS quota_snapshots (
                id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL,
                account TEXT NOT NULL DEFAULT 'default',
                bucket TEXT NOT NULL,
                bucket_label TEXT,
                used_percent REAL,
                resets_at INTEGER,
                plan TEXT,
                captured_at INTEGER NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ok',
                raw_json TEXT,
                UNIQUE(provider, account, bucket, source, captured_at)
            );
            CREATE TABLE IF NOT EXISTS quota_file_state (
                source TEXT NOT NULL,
                path TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                safe_offset INTEGER NOT NULL DEFAULT 0,
                updated_at_ms INTEGER NOT NULL,
                PRIMARY KEY (source, path)
            );
            CREATE INDEX IF NOT EXISTS idx_usage_entries_source_time
                ON usage_entries(source, timestamp);
            CREATE INDEX IF NOT EXISTS idx_usage_entries_source_file
                ON usage_entries(source, file_path);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_entries_source_key
                ON usage_entries(source, entry_key)
                WHERE entry_key != '';
            CREATE INDEX IF NOT EXISTS idx_usage_entries_time
                ON usage_entries(timestamp);
            CREATE INDEX IF NOT EXISTS idx_usage_entries_group
                ON usage_entries(source, provider, model, timestamp);
            CREATE INDEX IF NOT EXISTS idx_session_records_tool_session
                ON session_records(tool, session_id);
            CREATE INDEX IF NOT EXISTS idx_quota_snap_lookup
                ON quota_snapshots(provider, bucket, captured_at);
            """
        )
        columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(usage_entries)").fetchall()}
        if "file_path" not in columns:
            conn.execute("ALTER TABLE usage_entries ADD COLUMN file_path TEXT NOT NULL DEFAULT ''")
        if "entry_key" not in columns:
            conn.execute("ALTER TABLE usage_entries ADD COLUMN entry_key TEXT NOT NULL DEFAULT ''")
        if "billing_json" not in columns:
            conn.execute("ALTER TABLE usage_entries ADD COLUMN billing_json TEXT NOT NULL DEFAULT ''")
        if "cost_authoritative" not in columns:
            conn.execute(
                "ALTER TABLE usage_entries ADD COLUMN cost_authoritative INTEGER NOT NULL DEFAULT 0"
            )
        file_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(file_state)").fetchall()}
        if "safe_offset" not in file_columns:
            conn.execute("ALTER TABLE file_state ADD COLUMN safe_offset INTEGER NOT NULL DEFAULT 0")
        if "missing" not in file_columns:
            conn.execute("ALTER TABLE file_state ADD COLUMN missing INTEGER NOT NULL DEFAULT 0")
        session_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(session_records)").fetchall()}
        if "safe_offset" not in session_columns:
            conn.execute("ALTER TABLE session_records ADD COLUMN safe_offset INTEGER NOT NULL DEFAULT 0")
        if "missing" not in session_columns:
            conn.execute("ALTER TABLE session_records ADD COLUMN missing INTEGER NOT NULL DEFAULT 0")
        if "activity_json" not in session_columns:
            conn.execute("ALTER TABLE session_records ADD COLUMN activity_json TEXT")
        if "started_at_ms" not in session_columns:
            conn.execute("ALTER TABLE session_records ADD COLUMN started_at_ms INTEGER")
        if "last_seen_at_ms" not in session_columns:
            conn.execute("ALTER TABLE session_records ADD COLUMN last_seen_at_ms INTEGER")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_session_records_tool_window
            ON session_records(tool, last_seen_at_ms, started_at_ms)
            """
        )
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        current = int(row["value"]) if row else 0
        # Re-checked under the DDL above: another process may have migrated this
        # database forward between our pre-mutation check and here. The DDL is all
        # CREATE ... IF NOT EXISTS / additive ALTERs, so reaching this point on a
        # newer file has not corrupted it — but the migration chain below would.
        if current > SCHEMA_VERSION:
            raise UsageDatabaseSchemaTooNewError(
                path=self.path, found=current, supported=SCHEMA_VERSION
            )
        if current < 8:
            # Legacy rows predate billing provenance. Their cost was computed
            # under pricing this build cannot identify, so it is preserved as a
            # fixed cost rather than guessed at: a row whose source file is
            # still on disk is rebuilt (with real provenance) by the next sync,
            # because the parse signature changed too; a durable row whose file
            # is gone keeps exactly the number it already reported.
            legacy = conn.execute(
                "SELECT id, cost FROM usage_entries WHERE billing_json = ''"
            ).fetchall()
            if legacy:
                conn.executemany(
                    "UPDATE usage_entries SET billing_json = ? WHERE id = ?",
                    [
                        (usage_billing_json_fixed(row["cost"]), int(row["id"]))
                        for row in legacy
                    ],
                )
        if current < 7:
            rows = conn.execute(
                """
                SELECT rowid, raw_json
                FROM session_records
                WHERE started_at_ms IS NULL OR last_seen_at_ms IS NULL
                """
            ).fetchall()
            updates: list[tuple[Optional[int], Optional[int], int]] = []
            for session_row in rows:
                try:
                    raw = json.loads(session_row["raw_json"])
                except Exception:
                    continue
                if not isinstance(raw, dict):
                    continue
                started_at_ms, last_seen_at_ms = _session_time_bounds(raw)
                updates.append((started_at_ms, last_seen_at_ms, int(session_row["rowid"])))
            if updates:
                conn.executemany(
                    """
                    UPDATE session_records
                    SET started_at_ms = ?, last_seen_at_ms = ?
                    WHERE rowid = ?
                    """,
                    updates,
                )
        if current < 9:
            # Fixed-billing rows are provider-reported: Tokdash never
            # reprices one, so the stored cost IS the cost. Mark them
            # authoritative so the aggregate unpriced-bucket recompute
            # (cost <= 0) stops guessing at a deliberately-zero
            # number. This also flips a pre-v9 fixed row with cost = 0
            # from reprice-if-free to authoritative -- deliberate, per
            # the billing.kind == "fixed" contract.
            legacy = conn.execute(
                "SELECT id, billing_json FROM usage_entries WHERE billing_json != ''"
            ).fetchall()
            updates = [
                (int(row["id"]),)
                for row in legacy
                if _billing_json_kind(row["billing_json"]) == "fixed"
            ]
            if updates:
                conn.executemany(
                    "UPDATE usage_entries SET cost_authoritative = 1 WHERE id = ?",
                    updates,
                )
        if any(name in columns for name in SPEED_ENTRY_FIELDS):
            core = "id,source,file_path,entry_key,model,provider,timestamp,input,output,cache_read,cache_write,reasoning,cost,message_count,raw_json,billing_json,cost_authoritative"
            ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='usage_entries'").fetchone()[0]
            core_ddl = ddl[:ddl.index(",\n                speed_tokens")] + "\n            )" if ",\n                speed_tokens" in ddl else None
            if core_ddl is None:
                # Older formatting: use the fresh schema declarations explicitly.
                declarations = [f'"{row["name"]}" {row["type"]}' + (" PRIMARY KEY" if row["pk"] else "") + (" NOT NULL" if row["notnull"] else "") + (f' DEFAULT {row["dflt_value"]}' if row["dflt_value"] is not None else "") for row in conn.execute("PRAGMA table_info(usage_entries)") if row["name"] not in SPEED_ENTRY_FIELDS]
                core_ddl = "CREATE TABLE usage_entries (" + ",".join(declarations) + ")"
            conn.execute(core_ddl.replace("usage_entries", "usage_entries_core", 1))
            conn.execute(f"INSERT INTO usage_entries_core ({core}) SELECT {core} FROM usage_entries")
            conn.execute("DROP TABLE usage_entries")
            conn.execute("ALTER TABLE usage_entries_core RENAME TO usage_entries")
            for name, fields in (("source_time", "source,timestamp"), ("source_file", "source,file_path"), ("time", "timestamp"), ("group", "source,provider,model,timestamp")):
                conn.execute(f"CREATE INDEX idx_usage_entries_{name} ON usage_entries({fields})")
            conn.execute("CREATE UNIQUE INDEX idx_usage_entries_source_key ON usage_entries(source,entry_key) WHERE entry_key != ''")
        if current < 12:
            for row in conn.execute("SELECT rowid,raw_json FROM session_records"):
                raw = json.loads(row["raw_json"])
                changed = False
                for turn in raw.get("turns", []):
                    for key in ("_speed", "output_speed"):
                        if key in turn:
                            del turn[key]
                            changed = True
                if changed:
                    conn.execute("UPDATE session_records SET raw_json=? WHERE rowid=?", (stable_json(raw), row["rowid"]))
        if current < 13:
            # Repair schema-12 caches too, including durable rows whose source
            # logs no longer exist. Transfer at most 256 candidate blobs at once.
            for table in ('usage_entries', 'session_records'):
                predicates = ' OR '.join('raw_json LIKE ?' for _ in range(2+len(SPEED_ENTRY_FIELDS)))
                cursor = conn.execute(f'SELECT rowid AS repair_rowid,raw_json FROM {table} WHERE {predicates}',
                    tuple(f'%"{key}"%' for key in ('_speed','output_speed',*SPEED_ENTRY_FIELDS)))
                while True:
                    batch = cursor.fetchmany(256)
                    if not batch:
                        break
                    updates = []
                    for row in batch:
                        try:
                            raw = json.loads(row['raw_json'])
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(raw, dict):
                            continue
                        objects = [raw] if table=='usage_entries' else [t for t in raw.get('turns',[]) if isinstance(t,dict)]
                        changed = False
                        for obj in objects:
                            for key in ('_speed','output_speed',*SPEED_ENTRY_FIELDS):
                                if key in obj:
                                    del obj[key]; changed = True
                        if changed:
                            updates.append((stable_json(raw),row['repair_rowid']))
                    conn.executemany(f'UPDATE {table} SET raw_json=? WHERE rowid=?',updates)
            conn.execute('CREATE INDEX IF NOT EXISTS idx_usage_session_inputs_file ON usage_session_inputs(source,file_path,session_id)')
        if current < 14:
            # Seed the old canonical Claude rows before per-file candidates
            # exist. In particular, retain durable rows whose logs have gone.
            # The parser version bump rebuilds every surviving file on sync.
            cursor = conn.execute(
                "SELECT source, file_path, entry_key, raw_json, billing_json "
                "FROM usage_entries WHERE source = 'claude' AND file_path != ''"
            )
            while True:
                batch = cursor.fetchmany(256)
                if not batch:
                    break
                candidates = []
                for row in batch:
                    try:
                        entry = json.loads(row["raw_json"])
                        if not isinstance(entry, dict):
                            continue
                        if row["billing_json"]:
                            entry["_billing"] = json.loads(row["billing_json"])
                    except (TypeError, ValueError):
                        continue
                    candidates.append((row["source"], row["file_path"], row["entry_key"], stable_json(entry)))
                conn.executemany(
                    "INSERT OR IGNORE INTO usage_entry_candidates VALUES (?, ?, ?, ?)", candidates
                )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        _repair_codex_api_percent_scale_rows(conn)
        _repair_grok_snapshot_email_rows(conn)
        conn.commit()

    def read_connection(self) -> sqlite3.Connection:
        """A reader's connection on the store's pragmas, with no schema and no migration.

        Read-only routes need the busy timeout and row factory the writers get, but
        not the ensure-schema pass -- the one part of ``_connect`` that writes DDL.
        A GET must never be the thing that migrates a usage database, and SQLite
        does not support read-only DDL. (Opening the file still creates an empty
        one when nothing is there; callers that must distinguish "no database"
        check for the path first, as the comparison route does.) WAL gives this
        connection the same committed snapshot every other reader sees, which is
        what makes a cross-process change visible without shared in-memory state.
        """
        return self._connect(ensure_schema=False)

    def measurement_generation(self) -> int:
        """Monotonic accounting/ownership generation; timing is stored separately.

        This is the cheap answer to "has any measurement moved?", so a comparison
        cache can key on it instead of scanning the corpus. It is a whole-database
        counter on purpose: source-scoped generations only pay off once a
        measurement change is frequent enough to cause real cross-source churn,
        and none of the timing sources append that fast.

        Reads are one indexed `meta` lookup. Cross-process visibility comes for
        free because SQLite's WAL snapshot makes the same commit visible to every
        reader, and the caller reads the rows from that same connection.
        """
        try:
            with closing(self.read_connection()) as conn:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = ?",
                    (MEASUREMENT_GENERATION_META_KEY,),
                ).fetchone()
        except sqlite3.Error:
            # No meta table yet (a database from before meta existed) is the same
            # answer as no generations yet: nothing has moved.
            return 0
        if row is None:
            return 0
        try:
            return int(row["value"])
        except (TypeError, ValueError):
            return 0

    def _bump_measurement_generation(self, conn: sqlite3.Connection) -> None:
        """Advance the generation inside the writer's own transaction.

        Same transaction, not afterwards: a generation that outran its data would
        cache a miss against rows that are not there yet, and one that lagged
        would let a reader cache stale timing under a key it believes is current.
        A single UPSERT per commit is the whole cost.
        """
        conn.execute(
            """
            INSERT INTO meta(key, value)
            VALUES(?, CAST(1 AS TEXT))
            ON CONFLICT(key) DO UPDATE SET
                value = CAST(CAST(meta.value AS INTEGER) + 1 AS TEXT)
            """,
            (MEASUREMENT_GENERATION_META_KEY,),
        )

    def source_signature(self, source: str) -> Optional[str]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT signature FROM source_state WHERE source = ?",
                (source,),
            ).fetchone()
            return str(row["signature"]) if row else None

    def stored_pricing_identity(self) -> Optional[str]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (_PRICING_IDENTITY_META_KEY,)
            ).fetchone()
            return str(row["value"]) if row else None

    def _drop_stale_pricing_identity(self, conn: sqlite3.Connection, pricing_identity: Any) -> bool:
        """Invalidate the stored pricing identity if this write does not match it.

        Called inside every row-writing transaction. Parsing happens outside the
        lock, so a sync can finish under pricing the database has already moved
        past: another process may have repriced everything to P2 while this one
        was still parsing at P1. Committing those P1 costs under a stored
        identity of P2 would be silently permanent — every later P2 request
        short-circuits in :meth:`apply_pricing` and never revisits them.

        So the identity is dropped in the same transaction as the rows. It says
        "some row here was priced under something else"; the next
        :meth:`apply_pricing` therefore runs and rebuilds every cost from the
        stored billing inputs. Nothing is reparsed to recover — that is the
        whole point of keeping provenance on the row.

        Returns True when the identity was dropped. A caller that passes no
        identity does not participate in repricing and is left alone.
        """
        if pricing_identity is None:
            return False
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (_PRICING_IDENTITY_META_KEY,)
        ).fetchone()
        if row is None:
            # Nothing to poison: the next apply_pricing runs regardless.
            return False
        if str(row["value"]) == stable_json(pricing_identity):
            return False
        conn.execute("DELETE FROM meta WHERE key = ?", (_PRICING_IDENTITY_META_KEY,))
        return True

    def apply_pricing(
        self,
        pricing_identity: Any,
        pricing_db: Optional[PricingDatabase] = None,
        *,
        chunk_size: int = 5000,
    ) -> bool:
        """Reprice stored rows from their billing inputs. No parser is called.

        Pricing is not part of any parse signature, so this is the ONLY thing
        that makes a rate edit, an alias change or a newly added model reach a
        cached row. It rewrites both the SQL ``cost`` column (what the SQL
        aggregates read) and ``raw_json``'s public ``cost`` (what query_entries
        returns) in one transaction, and records the new pricing identity in
        that same transaction — so the identity can never advance ahead of the
        rows it claims to describe, and a failure leaves both untouched.

        Fixed (provider-reported) costs and rows with no provenance are read but
        never rewritten. Returns True when the identity moved.
        """
        identity = stable_json(pricing_identity)
        if self.stored_pricing_identity() == identity:
            return False
        database = pricing_db if pricing_db is not None else self._pricing_db()
        with usage_db_process_lock(self.path):
            with closing(self._connect()) as conn:
                return self._reprice_holding_lock(conn, identity, database, chunk_size=chunk_size)

    def _reprice_holding_lock(
        self,
        conn: sqlite3.Connection,
        identity: str,
        database: PricingDatabase,
        *,
        chunk_size: int = 5000,
    ) -> bool:
        """:meth:`apply_pricing`'s body, for a caller that already holds the lock.

        Split out because the process lock is NOT reentrant: POSIX ``flock`` is
        per open file description, so a second acquisition from the same process
        blocks against the first forever. The read path takes the lock itself in
        its last-resort branch and must repair without re-entering it.
        """
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (_PRICING_IDENTITY_META_KEY,)
        ).fetchone()
        if row is not None and str(row["value"]) == identity:
            return False

        conn.execute("BEGIN IMMEDIATE")
        try:
            last_id = 0
            while True:
                rows = conn.execute(
                    """
                    SELECT id, cost, raw_json, billing_json
                    FROM usage_entries
                    WHERE id > ? AND billing_json != ''
                    ORDER BY id
                    LIMIT ?
                    """,
                    (last_id, int(chunk_size)),
                ).fetchall()
                if not rows:
                    break
                last_id = int(rows[-1]["id"])
                updates: list[tuple[float, str, int]] = []
                for entry_row in rows:
                    try:
                        billing = json.loads(entry_row["billing_json"])
                    except (TypeError, ValueError):
                        continue
                    new_cost = usage_entry_cost(billing, database)
                    if new_cost == float(entry_row["cost"] or 0.0):
                        continue
                    try:
                        raw = json.loads(entry_row["raw_json"])
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(raw, dict):
                        continue
                    raw["cost"] = new_cost
                    updates.append((new_cost, stable_json(raw), int(entry_row["id"])))
                if updates:
                    conn.executemany(
                        "UPDATE usage_entries SET cost = ?, raw_json = ? WHERE id = ?",
                        updates,
                    )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (_PRICING_IDENTITY_META_KEY, identity),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return True

    def _read_priced(self, read_fn: Callable[[sqlite3.Connection], Any], *, attempts: int = 3) -> Any:
        """Run *read_fn* against a snapshot whose costs are all one pricing generation.

        A write that lands under superseded pricing commits its rows and drops
        the stored identity in one transaction (see
        ``_drop_stale_pricing_identity``). Between that commit and whoever
        reprices next, the table can hold two pricing generations at once — so a
        reader must not simply read it. Checking the identity and then reading
        would be no better: the write can land in the gap between the two.

        So the check and the read share one deferred transaction, which in WAL
        mode pins a single snapshot: seeing an identity there proves every row in
        that same snapshot was priced under it. An absent identity means a racing
        write got in, so this repairs and retries rather than returning a mixed
        table. The retry is bounded; the final attempt repairs and reads while
        holding the process lock, which writers need, so nothing can interleave.

        Costs one extra indexed ``meta`` lookup per read when nothing raced,
        which is the normal case.
        """
        for _ in range(max(1, attempts)):
            with closing(self._connect()) as conn:
                conn.execute("BEGIN")
                try:
                    row = conn.execute(
                        "SELECT value FROM meta WHERE key = ?", (_PRICING_IDENTITY_META_KEY,)
                    ).fetchone()
                    if row is not None:
                        return read_fn(conn)
                finally:
                    conn.rollback()
            database = self._pricing_db()
            self.apply_pricing(persistent_pricing_signature(database), database)

        with usage_db_process_lock(self.path):
            with closing(self._connect()) as conn:
                database = self._pricing_db()
                self._reprice_holding_lock(
                    conn, stable_json(persistent_pricing_signature(database)), database
                )
                return read_fn(conn)

    def sync_source(
        self,
        source: str,
        signature: str,
        parse_entries: Callable[[], Iterable[dict[str, Any]]],
        *,
        pricing_identity: Any = None,
    ) -> bool:
        """Sync one source if its signature changed.

        Returns True when rows were replaced, False when the stored source was
        already current. Parser exceptions are intentionally allowed to bubble
        so callers can fail open to the live parser path.
        """
        if self.source_signature(source) == signature:
            return False

        rows = [_entry_for_storage(e) for e in parse_entries()]
        entries = [e for e in rows if e is not None]

        with usage_db_process_lock(self.path):
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT signature FROM source_state WHERE source = ?",
                    (source,),
                ).fetchone()
                if row and row["signature"] == signature:
                    return False
                if durable_usage_db_enabled() and not entries:
                    existing_count = int(
                        conn.execute(
                            "SELECT COUNT(*) AS n FROM usage_entries WHERE source = ?",
                            (source,),
                        ).fetchone()["n"]
                    )
                    if existing_count > 0:
                        return False

                conn.execute("BEGIN IMMEDIATE")
                self._drop_stale_pricing_identity(conn, pricing_identity)
                conn.execute("DELETE FROM usage_entries WHERE source = ?", (source,))
                conn.execute("DELETE FROM file_state WHERE source = ?", (source,))
                conn.execute("DELETE FROM usage_entry_candidates WHERE source = ?", (source,))
                conn.executemany(
                    """
                    INSERT INTO usage_entries (
                        source, file_path, entry_key, model, provider, timestamp,
                        input, output, cache_read, cache_write, reasoning,
                        cost, message_count, raw_json, billing_json, cost_authoritative
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            e["source"],
                            "",
                            e["entry_key"],
                            e["model"],
                            e["provider"],
                            e["timestamp"],
                            e["input"],
                            e["output"],
                            e["cacheRead"],
                            e["cacheWrite"],
                            e["reasoning"],
                            e["cost"],
                            e["messageCount"],
                            stable_json(public_usage_entry(e)),
                            _billing_json(e),
                            _entry_cost_authoritative(e),
                        )
                        for e in entries
                    ],
                )
                conn.execute(
                    """
                    INSERT INTO source_state(source, signature, updated_at_ms, entry_count)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(source) DO UPDATE SET
                        signature = excluded.signature,
                        updated_at_ms = excluded.updated_at_ms,
                        entry_count = excluded.entry_count
                    """,
                    (
                        source,
                        signature,
                        int(datetime.now(timezone.utc).timestamp() * 1000),
                        len(entries),
                    ),
                )
                self._bump_measurement_generation(conn)
                conn.commit()
                return True

    def file_contexts(self, source: str, *, paths=None) -> dict[str, Any]:
        """Previously established file metadata, including durable missing files."""
        with closing(self._connect()) as conn:
            if paths is None:
                rows = conn.execute('SELECT path, signature FROM file_state WHERE source=?',(source,)).fetchall()
            else:
                rows = [row for path in paths for row in conn.execute('SELECT path, signature FROM file_state WHERE source=? AND path=?',(source,path))]
        contexts = {}
        for row in rows:
            try:
                context = json.loads(row["signature"]).get("extra", {}).get("context")
            except (ValueError, TypeError, AttributeError):
                continue
            if context is not None:
                contexts[str(row["path"])] = context
        return contexts

    @staticmethod
    def _update_entry_candidates(
        conn: sqlite3.Connection,
        source: str,
        parsed: list[tuple[tuple[str, int, int], list[dict[str, Any]], int, bool]],
        removed_paths: list[str],
        keep_missing: bool,
    ) -> set[str]:
        """Replace file-local candidates and name every key to reconsider."""
        replaced_paths = {sig[0] for sig, _entries, _offset, appended in parsed if not appended}
        if not keep_missing:
            replaced_paths.update(removed_paths)
        affected: set[str] = set()
        paths = sorted(replaced_paths)
        for start in range(0, len(paths), 500):
            batch = paths[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            affected.update(
                str(row[0]) for row in conn.execute(
                    f"SELECT entry_key FROM usage_entry_candidates WHERE source = ? "
                    f"AND file_path IN ({placeholders})", [source, *batch]
                )
            )
            conn.execute(
                f"DELETE FROM usage_entry_candidates WHERE source = ? AND file_path IN ({placeholders})",
                [source, *batch],
            )
        for sig, entries, _offset, _appended in parsed:
            affected.update(entry["entry_key"] for entry in entries)
            conn.executemany(
                "INSERT OR REPLACE INTO usage_entry_candidates VALUES (?, ?, ?, ?)",
                [(source, sig[0], entry["entry_key"], stable_json(entry)) for entry in entries],
            )
        return affected

    def _resolve_entry_candidates(
        self,
        conn: sqlite3.Connection,
        source: str,
        affected: set[str],
        supersedes: Callable[[dict[str, Any], dict[str, Any]], bool],
        insert_sql: str,
        pricing_db: Optional[PricingDatabase],
    ) -> None:
        """Publish the path-ordered fold for changed keys in the same transaction."""
        keys = sorted(affected)
        changed_owners: set[str] = set()
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            key_filter = f"source = ? AND entry_key IN ({placeholders})"
            if "" not in batch:
                # Match the partial unique index instead of scanning the source.
                # Legacy empty keys still use the unfiltered lookup and deletion.
                key_filter += " AND entry_key != ''"
            previous_owners = dict(conn.execute(
                f"SELECT entry_key, file_path FROM usage_entries WHERE {key_filter}", [source, *batch]
            ))
            winners: dict[str, tuple[str, dict[str, Any]]] = {}
            for row in conn.execute(
                f"SELECT entry_key, file_path, raw_json FROM usage_entry_candidates "
                f"WHERE source = ? AND entry_key IN ({placeholders}) ORDER BY entry_key, file_path",
                [source, *batch],
            ):
                entry = _entry_for_storage(json.loads(row["raw_json"]))
                if entry is None:
                    continue
                best = winners.get(row["entry_key"])
                if best is None or supersedes(entry, best[1]):
                    winners[row["entry_key"]] = (row["file_path"], entry)
            for key in batch:
                previous = previous_owners.get(key)
                winner = winners.get(key)
                current = winner[0] if winner is not None else None
                if previous != current:
                    changed_owners.update(path for path in (previous, current) if path is not None)
            conn.execute(
                f"DELETE FROM usage_entries WHERE {key_filter}",
                [source, *batch],
            )
            values = []
            for path, entry in winners.values():
                # Candidates can predate a pricing edit. Reprice the winner's
                # billing inputs on promotion, without reading its source log.
                if isinstance(entry.get("_billing"), dict):
                    entry["cost"] = usage_entry_cost(entry["_billing"], pricing_db or self._pricing_db())
                values.append((
                    entry["source"], path, entry["entry_key"], entry["model"], entry["provider"],
                    entry["timestamp"], entry["input"], entry["output"], entry["cacheRead"],
                    entry["cacheWrite"], entry["reasoning"], entry["cost"], entry["messageCount"],
                    stable_json(public_usage_entry(entry)), _billing_json(entry), _entry_cost_authoritative(entry),
                ))
            conn.executemany(insert_sql, values)
        # A swap can leave both owners' row counts unchanged. Stamp both sides
        # so timing invalidation sees their changed populations without parsing
        # unchanged source logs during accounting. Advance even in one clock tick.
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        conn.executemany(
            "UPDATE file_state SET updated_at_ms = MAX(updated_at_ms + 1, ?) "
            "WHERE source = ? AND path = ?",
            [(now_ms, source, path) for path in sorted(changed_owners)],
        )

    def sync_files(
        self,
        source: str,
        file_signatures: Iterable[Any],
        *,
        parser: Any = None,
        pricing_identity: Any = None,
        pricing_db: Optional[PricingDatabase] = None,
        parse_file_entries: Callable[[tuple[str, int, int]], Iterable[dict[str, Any]]],
        parse_file_tail_entries: Optional[
            Callable[[tuple[str, int, int], int], tuple[Iterable[dict[str, Any]], int]]
        ] = None,
        durable: Optional[bool] = None,
        cross_file_stable_keys: bool = False,
        entry_supersedes: Optional[Callable[[dict[str, Any], dict[str, Any]], bool]] = None,
        file_context: Optional[dict[str, Any]] = None,
    ) -> bool:
        """:meth:`_sync_files_now`, one in flight per source (see ``_single_flight_sync``)."""
        return _single_flight_sync(
            self.path,
            "files",
            source,
            lambda: self._sync_files_now(
                source,
                file_signatures,
                parser=parser,
                pricing_identity=pricing_identity,
                pricing_db=pricing_db,
                parse_file_entries=parse_file_entries,
                parse_file_tail_entries=parse_file_tail_entries,
                durable=durable,
                cross_file_stable_keys=cross_file_stable_keys,
                entry_supersedes=entry_supersedes,
                file_context=file_context,
            ),
        )

    def _sync_files_now(
        self,
        source: str,
        file_signatures: Iterable[Any],
        *,
        parser: Any = None,
        pricing_identity: Any = None,
        pricing_db: Optional[PricingDatabase] = None,
        parse_file_entries: Callable[[tuple[str, int, int]], Iterable[dict[str, Any]]],
        parse_file_tail_entries: Optional[
            Callable[[tuple[str, int, int], int], tuple[Iterable[dict[str, Any]], int]]
        ] = None,
        durable: Optional[bool] = None,
        cross_file_stable_keys: bool = False,
        entry_supersedes: Optional[Callable[[dict[str, Any], dict[str, Any]], bool]] = None,
        file_context: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Sync a file-backed source by replacing only changed files.

        This is the middle tier between agentview-style append ingestion and the
        old whole-source replacement. It keeps correctness simple: a changed file
        is fully reparsed and its previous rows are deleted by (source, path),
        while unchanged files remain indexed and queryable.

        Pricing is deliberately NOT part of a file signature. Rows carry their
        billing inputs (``billing_json``), so a rate edit is applied by
        :meth:`apply_pricing` instead of marking every unchanged file as
        changed. Putting pricing back here would reparse the whole corpus on
        every pricing update.

        ``cross_file_stable_keys`` (from the parser's
        ``SourceSyncCapability``) marks sources whose entry keys can
        legitimately occur in several files: Codex rollout resumption copies
        the stable usage-state keys into the resumed file, Cline forking
        copies the parent's message ids into a new session file, and Muse
        forks copy whole session logs. Such sources keep the *earliest
        position* canonical — position being the ``(timestamp, file_path)``
        pair, with the lexicographically smallest path winning an exact
        millisecond tie, so the winner is identical in the store and in a
        parser's own source-wide dedup no matter which copy parses first
        (entry timestamps are milliseconds, so fork copies stamped less than a
        millisecond apart genuinely tie). The upsert below only moves a key to
        an earlier position; survivor reparses promote a later copy when the
        owner is deleted, drops the key, or moves behind that copy. Ownership
        therefore does not depend on which file parsed last.

        ``file_context`` stores parser-supplied dependencies in each file's
        signature. Its optional integer ``dedup_priority`` precedes the
        timestamp/path ordering (lower wins); Pi uses ancestry depth so an
        original session owns copied billing even if a fork sorts first.
        Previously indexed contexts remain available through ``file_contexts``
        for durable files whose logs have disappeared.

        ``entry_supersedes`` opts into retaining each file's candidates. For
        each affected key, candidates are folded in path order through that
        callback. This supports Claude's largest streaming snapshot and cache
        reclassification rules, which are not an earliest-position ordering.
        Replacing or removing a file then promotes unchanged candidates without
        rereading their logs. Durable missing files keep their candidates.
        """
        files = _normalize_file_signatures(file_signatures)
        # Cross-file metadata can change a file's event identities without
        # changing its bytes. Keep this dependency local to the affected file.
        file_extra = {path: {"mode": "file"} for path, _, _ in files}
        if file_context:
            for path, extra in file_extra.items():
                if path in file_context:
                    extra["context"] = file_context[path]
        file_sig_by_path = {
            path: build_source_signature(
                files=[(path, mtime_ns, size)],
                parser=parser,
                extra=file_extra[path],
            )
            for path, mtime_ns, size in files
        }
        source_signature = build_source_signature(
            files=files,
            parser=parser,
            extra={"mode": "files"},
        )

        keep_missing = durable_usage_db_enabled() if durable is None else durable

        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT path, mtime_ns, size, safe_offset, missing, signature FROM file_state WHERE source = ?",
                (source,),
            ).fetchall()
            stored = {
                str(row["path"]): {
                    "mtime_ns": int(row["mtime_ns"] or 0),
                    "size": int(row["size"] or 0),
                    "safe_offset": int(row["safe_offset"] or row["size"] or 0),
                    "missing": int(row["missing"] or 0),
                    "signature": str(row["signature"]),
                }
                for row in rows
            }

        current_paths = {path for path, _, _ in files}
        removed_paths = sorted(
            path
            for path, state in stored.items()
            if path not in current_paths and (not keep_missing or not int(state.get("missing") or 0))
        )
        changed_files = [
            file_sig
            for file_sig in files
            if stored.get(file_sig[0], {}).get("signature") != file_sig_by_path[file_sig[0]]
            or int(stored.get(file_sig[0], {}).get("missing") or 0)
        ]
        if cross_file_stable_keys and entry_supersedes is None and removed_paths and not keep_missing:
            # Cross-file stable keys (Codex resumed rollouts, Cline forks): a
            # removed file can own a key whose surviving copies live in other
            # files. Reparse the remaining files so one surviving occurrence
            # can take ownership after the canonical rows are deleted. Normal
            # append-only updates remain file-local.
            changed_files = list(files)

        if not removed_paths and not changed_files:
            return False

        parsed: list[tuple[tuple[str, int, int], list[dict[str, Any]], int, bool]] = []
        unreadable_paths: set[str] = set()
        for file_sig in changed_files:
            path, mtime_ns, size = file_sig
            state = stored.get(path)
            appended = False
            safe_offset = int(size)
            if parse_file_tail_entries is not None and state and not state.get("missing"):
                old_size = int(state.get("size") or state.get("safe_offset") or 0)
                old_sig = build_source_signature(
                    files=[(path, int(state.get("mtime_ns") or 0), old_size)],
                    parser=parser,
                    extra=file_extra[path],
                )
                if size > old_size and old_sig == state.get("signature"):
                    try:
                        tail_entries, safe_offset = parse_file_tail_entries(file_sig, old_size)
                        rows = [_entry_for_storage(e) for e in tail_entries]
                        parsed.append((file_sig, [e for e in rows if e is not None], int(safe_offset), True))
                        appended = True
                    except Exception:
                        appended = False
            if not appended:
                try:
                    file_entries = list(parse_file_entries(file_sig))
                except (UsageFileVanished, UsageFileUnreadable) as exc:
                    # Typed-unreadable-file isolation: the enumerated path either
                    # disappeared before the parse opened it, or it opened and
                    # would not decode. Skip this file entirely — keep its stored
                    # rows and its file_state (including its old signature, so a
                    # later sync reparses it if it is back) — and let every other
                    # file commit. Returning [] here would silently delete the
                    # file's rows; any other exception still fails the sync, so the
                    # isolation cannot swallow a real parser bug. The filename check
                    # is the second half of the narrowness rule: a signal raised for
                    # some other path is not this file's race.
                    if exc.filename != path:
                        raise
                    if isinstance(exc, UsageFileUnreadable):
                        unreadable_paths.add(path)
                    continue
                rows = [_entry_for_storage(e) for e in file_entries]
                parsed.append((file_sig, [e for e in rows if e is not None], int(size), False))

        # Keys a replaced file dropped that no surviving copy proved it owns,
        # held back from deletion because an unreadable file could still be their
        # owner. Empty unless the survivor reparse hit an unreadable file, so
        # whether a frame-damaged row survives depends on an unrelated file being
        # unreadable in the same sync -- an accepted wart of key-granular holding.
        unresolved_keys: list[str] = []

        if cross_file_stable_keys and entry_supersedes is None:
            # A full replacement can remove a stable key currently owned by this
            # file while an unchanged copy-bearing file still contains a later
            # copy. Reparse survivors only in that uncommon case so the copy
            # can be promoted after the old canonical row is deleted.
            full_replaced_paths = [
                file_sig[0]
                for file_sig, _entries, _safe_offset, appended in parsed
                if not appended and file_sig[0] in stored
            ]
            owned_keys: dict[str, set[str]] = {}
            owned_timestamps: dict[tuple[str, str], int] = {}
            if full_replaced_paths:
                with closing(self._connect()) as conn:
                    for start in range(0, len(full_replaced_paths), 500):
                        path_batch = full_replaced_paths[start : start + 500]
                        placeholders = ",".join("?" for _ in path_batch)
                        rows = conn.execute(
                            f"""
                            SELECT file_path, entry_key, timestamp
                            FROM usage_entries
                            WHERE source = ?
                              AND entry_key != ''
                              AND file_path IN ({placeholders})
                            """,
                            [source, *path_batch],
                        ).fetchall()
                        for row in rows:
                            owned_keys.setdefault(str(row["file_path"]), set()).add(str(row["entry_key"]))
                            owned_timestamps[(str(row["file_path"]), str(row["entry_key"]))] = int(row["timestamp"])

            replacement_lost_owned_keys = any(
                owned_keys.get(file_sig[0], set())
                - {str(entry.get("entry_key") or "") for entry in entries if entry.get("entry_key")}
                for file_sig, entries, _safe_offset, appended in parsed
                if not appended
            )
            # Mutable snapshots (Crush session.updated_at) can retain a key
            # while moving it behind an unchanged copy. Reconsider survivors
            # then too; stable event timestamps do not incur this reparse.
            replacement_moved_owned_keys = any(
                entry["timestamp"] > owned_timestamps.get((sig[0], entry["entry_key"]), entry["timestamp"])
                for sig, entries, _offset, appended in parsed if not appended
                for entry in entries
            )
            if replacement_lost_owned_keys or replacement_moved_owned_keys:
                # NOTE: a UsageFileVanished here is deliberately NOT caught. A
                # survivor re-parsed here holds none of the rows in question — the
                # old canonical owner does — so skipping it and committing would let
                # the owner lose its key to nothing and delete the only stored copy.
                # UsageFileUnreadable IS caught below, and solves that differently:
                # the skipped file is left out of the commit entirely (so its own
                # rows survive) and the keys whose promotion it blocked keep their
                # last known-good row. See survivor_unreadable.
                # A truly vanished file at this site still aborts the sync (the
                # exception propagates before the write transaction opens); the next
                # sync sees the file out of discovery and handles its real
                # disappearance.
                parsed_paths = {file_sig[0] for file_sig, _entries, _safe_offset, _appended in parsed}
                survivor_unreadable: list[str] = []
                for file_sig in files:
                    if file_sig[0] in parsed_paths:
                        continue
                    if file_sig[0] in unreadable_paths:
                        # Already established unreadable at the main site earlier
                        # in this same sync; decoding it again would only fail
                        # again, and a file that stays broken would be decoded
                        # twice on every sync indefinitely. Count it so the keys it
                        # might hold are still held back.
                        survivor_unreadable.append(str(file_sig[0]))
                        continue
                    try:
                        rows = [_entry_for_storage(e) for e in parse_file_entries(file_sig)]
                    except UsageFileUnreadable as exc:
                        # An unreadable survivor is skipped WITHOUT being added to
                        # `parsed`: adding it with an empty list would run this
                        # file's DELETE in the commit and wipe the very rows the
                        # main site just protected. Not adding it means it keeps
                        # its rows, but it also cannot promote a key the replaced
                        # owner dropped -- and we cannot prove it holds no such key,
                        # because the file is the thing we could not read. So name
                        # exactly those keys and let the commit keep their last
                        # known-good row instead of either aborting the whole source
                        # or deleting the only stored copy. (A vanished survivor is
                        # still NOT caught here: its absence is settled by the next
                        # sync's discovery, as before.)
                        if exc.filename != file_sig[0]:
                            raise
                        survivor_unreadable.append(str(file_sig[0]))
                        continue
                    parsed.append(
                        (
                            file_sig,
                            [e for e in rows if e is not None],
                            int(file_sig[2]),
                            False,
                        )
                    )

                if survivor_unreadable:
                    parsed_keys = {
                        str(entry.get("entry_key") or "")
                        for _sig, entries, _offset, _appended in parsed
                        for entry in entries
                        if entry.get("entry_key")
                    }
                    unresolved_keys = sorted(
                        {
                            key
                            for path in full_replaced_paths
                            for key in owned_keys.get(path, ())
                            if key and key not in parsed_keys
                        }
                    )
                    if len(unresolved_keys) > _UNRESOLVED_KEY_LIMIT:
                        # Too many to name in one statement. Fail the sync rather
                        # than guess: this is the conservative outcome the old
                        # unconditional abort produced, kept as the escape hatch.
                        raise RuntimeError(
                            f"{source}: {len(unresolved_keys)} entry keys could not be "
                            f"reassigned after {len(survivor_unreadable)} unreadable file(s); "
                            "sync aborted so no stored row is lost"
                        )
                    logger.warning(
                        "tokdash %s: %d stored row(s) kept in place because %d file(s) could "
                        "not be read to confirm a new owner (%s)",
                        source,
                        len(unresolved_keys),
                        len(survivor_unreadable),
                        ", ".join(survivor_unreadable[:3]),
                    )

        # An ancestry-aware source can prefer the original session over a copy.
        # Keep archived priorities too: a retained parent's billing must not be
        # overwritten by a newly indexed descendant. Other sources remain at 0
        # and retain the existing (timestamp, path) winner rule.
        priorities = {}
        if file_context:
            for path, context in {**self.file_contexts(source), **file_context}.items():
                if isinstance(context, dict):
                    priorities[path] = int(context.get("dedup_priority", 0))

        with usage_db_process_lock(self.path):
            with closing(self._connect()) as conn:
                conn.create_function("usage_file_priority", 1, lambda path: priorities.get(path, 0))
                conn.execute("BEGIN IMMEDIATE")
                self._drop_stale_pricing_identity(conn, pricing_identity)
                affected_keys = (
                    self._update_entry_candidates(conn, source, parsed, removed_paths, keep_missing)
                    if entry_supersedes is not None else set()
                )
                for path in removed_paths:
                    if keep_missing:
                        conn.execute(
                            "UPDATE file_state SET missing = 1, updated_at_ms = ? WHERE source = ? AND path = ?",
                            (int(datetime.now(timezone.utc).timestamp() * 1000), source, path),
                        )
                    else:
                        if entry_supersedes is None:
                            conn.execute(
                                "DELETE FROM usage_entries WHERE source = ? AND file_path = ?",
                                (source, path),
                            )
                        conn.execute(
                            "DELETE FROM file_state WHERE source = ? AND path = ?",
                            (source, path),
                        )

                total_changed_entries = 0
                if cross_file_stable_keys and entry_supersedes is None:
                    # Earliest (timestamp, file_path) position owns the key:
                    # a copy restamped by a resumed/forked file must not
                    # replace the canonical row, and two copies stamped in
                    # the same millisecond tie-break on path, never on parse
                    # order — that is what makes the store and the parsers'
                    # own by_id dedup pick the same winner under DB=0.
                    insert_sql = """
                        INSERT INTO usage_entries (
                            source, file_path, entry_key, model, provider, timestamp,
                            input, output, cache_read, cache_write, reasoning,
                            cost, message_count, raw_json, billing_json, cost_authoritative
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source, entry_key) WHERE entry_key != ''
                        DO UPDATE SET
                            file_path = excluded.file_path,
                            model = excluded.model,
                            provider = excluded.provider,
                            timestamp = excluded.timestamp,
                            input = excluded.input,
                            output = excluded.output,
                            cache_read = excluded.cache_read,
                            cache_write = excluded.cache_write,
                            reasoning = excluded.reasoning,
                            cost = excluded.cost,
                            message_count = excluded.message_count,
                            raw_json = excluded.raw_json,
                            billing_json = excluded.billing_json,
                            cost_authoritative = excluded.cost_authoritative
                        WHERE usage_file_priority(excluded.file_path) < usage_file_priority(usage_entries.file_path)
                           OR (usage_file_priority(excluded.file_path) = usage_file_priority(usage_entries.file_path)
                               AND (excluded.timestamp < usage_entries.timestamp
                                    OR (excluded.timestamp = usage_entries.timestamp
                                        AND excluded.file_path <= usage_entries.file_path)))
                    """
                else:
                    insert_sql = """
                        INSERT OR REPLACE INTO usage_entries (
                            source, file_path, entry_key, model, provider, timestamp,
                            input, output, cache_read, cache_write, reasoning,
                            cost, message_count, raw_json, billing_json, cost_authoritative
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """
                for (path, mtime_ns, size), entries, safe_offset, appended in parsed:
                    if not appended:
                        conn.execute("DELETE FROM usage_session_inputs WHERE source=? AND file_path=?", (source,path))
                    conn.executemany("INSERT OR IGNORE INTO usage_session_inputs VALUES (?,?,?)",
                                     ((source,str(sid),path) for sid in {e.get('_session_id') for e in entries} if sid))
                    total_changed_entries += len(entries)
                    # Candidate resolution publishes canonical rows once, after
                    # every file's candidates and state are ready. Retain the old
                    # rows until then so it can invalidate their former owners.
                    if not appended and entry_supersedes is None:
                        if unresolved_keys:
                            # Hold, not heal. These keys keep the row they already
                            # had instead of losing it with the replaced owner, and
                            # that is all this does: the owner's new signature is
                            # committed below, so no later sync re-examines it, and
                            # the unreadable file stores no state either. The row
                            # persists -- still attributed to a file that no longer
                            # lists that key -- until that file changes again or the
                            # key is re-established. If the key really was retired,
                            # its usage keeps counting until then. Chosen over both
                            # alternatives: aborting wedges the whole source for as
                            # long as the file stays unreadable, and deleting loses
                            # the only stored copy of a key that an unreadable file
                            # may still legitimately hold.
                            placeholders = ",".join("?" for _ in unresolved_keys)
                            conn.execute(
                                f"DELETE FROM usage_entries "
                                f"WHERE source = ? AND file_path = ? "
                                f"AND entry_key NOT IN ({placeholders})",
                                [source, path, *unresolved_keys],
                            )
                        else:
                            conn.execute(
                                "DELETE FROM usage_entries WHERE source = ? AND file_path = ?",
                                (source, path),
                            )
                    if entry_supersedes is None:
                        conn.executemany(
                            insert_sql,
                            [
                                (
                                    e["source"],
                                    path,
                                    e["entry_key"],
                                    e["model"],
                                    e["provider"],
                                    e["timestamp"],
                                    e["input"],
                                    e["output"],
                                    e["cacheRead"],
                                    e["cacheWrite"],
                                    e["reasoning"],
                                    e["cost"],
                                    e["messageCount"],
                                    stable_json(public_usage_entry(e)),
                                    _billing_json(e),
                                    _entry_cost_authoritative(e),
                                )
                                for e in entries
                            ],
                        )
                    conn.execute(
                        """
                        INSERT INTO file_state(
                            source, path, mtime_ns, size, safe_offset, missing,
                            signature, updated_at_ms, entry_count
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source, path) DO UPDATE SET
                            mtime_ns = excluded.mtime_ns,
                            size = excluded.size,
                            safe_offset = excluded.safe_offset,
                            missing = excluded.missing,
                            signature = excluded.signature,
                            updated_at_ms = MAX(file_state.updated_at_ms + 1, excluded.updated_at_ms),
                            entry_count = excluded.entry_count
                        """,
                        (
                            source,
                            path,
                            mtime_ns,
                            safe_offset,
                            safe_offset,
                            0,
                            build_source_signature(
                                files=[(path, mtime_ns, safe_offset)],
                                parser=parser,
                                extra=file_extra[path],
                            ),
                            int(datetime.now(timezone.utc).timestamp() * 1000),
                            len(entries),
                        ),
                    )

                if entry_supersedes is not None:
                    self._resolve_entry_candidates(conn, source, affected_keys, entry_supersedes, insert_sql, pricing_db)

                conn.execute(
                    """
                    UPDATE file_state
                    SET entry_count = (
                        SELECT COUNT(*)
                        FROM usage_entries
                        WHERE usage_entries.source = file_state.source
                          AND usage_entries.file_path = file_state.path
                    )
                    WHERE source = ?
                    """,
                    (source,),
                )
                conn.execute("DELETE FROM usage_session_inputs WHERE source=? AND file_path NOT IN (SELECT path FROM file_state WHERE source=?)", (source,source))
                total_entries_row = conn.execute(
                    "SELECT COUNT(*) AS n FROM usage_entries WHERE source = ?",
                    (source,),
                ).fetchone()
                total_entries = int(total_entries_row["n"] if total_entries_row else total_changed_entries)
                conn.execute(
                    """
                    INSERT INTO source_state(source, signature, updated_at_ms, entry_count)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(source) DO UPDATE SET
                        signature = excluded.signature,
                        updated_at_ms = excluded.updated_at_ms,
                        entry_count = excluded.entry_count
                    """,
                    (
                        source,
                        source_signature,
                        int(datetime.now(timezone.utc).timestamp() * 1000),
                        total_entries,
                    ),
                )
                # Only a sync that actually moved rows advances the generation. A
                # steady-state sync that found every file unchanged returns before
                # here, so the common request costs zero extra writes.
                self._bump_measurement_generation(conn)
                conn.commit()
                return True

    def query_entries(
        self,
        *,
        sources: Optional[Iterable[str]] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        args: list[Any] = []

        source_list = [s for s in (sources or []) if s]
        if source_list:
            placeholders = ",".join("?" for _ in source_list)
            where.append(f"source IN ({placeholders})")
            args.extend(source_list)

        if since is not None:
            where.append("timestamp >= ?")
            args.append(_timestamp_ms(since))
        if until is not None:
            where.append("timestamp < ?")
            args.append(_timestamp_ms(until))

        # cost_authoritative rides along so migrated rows (v8 -> v9)
        # expose the marker their raw_json lacks; the column is the
        # source of truth for a recorded cost.
        query = "SELECT raw_json, cost_authoritative FROM usage_entries"
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY timestamp ASC, id ASC"

        rows = self._read_priced(lambda conn: conn.execute(query, args).fetchall())

        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                obj = json.loads(row["raw_json"])
            except Exception:
                continue
            if isinstance(obj, dict):
                if row["cost_authoritative"]:
                    obj["costAuthoritative"] = True
                out.append(obj)
        return out

    def aggregate_entries(
        self,
        *,
        sources: Optional[Iterable[str]] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        bucket_granularity: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return parse_entries_json-compatible aggregates using SQL grouping."""
        sources = tuple(sources) if sources is not None else None
        where, args = self._where(sources=sources, since=since, until=until)
        query = """
            SELECT
                source,
                model,
                provider,
                SUM(input) AS input_sum,
                SUM(output) AS output_sum,
                SUM(cache_read) AS cache_read_sum,
                SUM(cache_write) AS cache_write_sum,
                SUM(reasoning) AS reasoning_sum,
                SUM(message_count) AS message_count_sum,
                SUM(CASE WHEN cost > 0 THEN cost ELSE 0 END) AS cost_priced_sum,
                SUM(CASE WHEN cost <= 0 AND cost_authoritative = 0 THEN input ELSE 0 END) AS input_unpriced,
                SUM(CASE WHEN cost <= 0 AND cost_authoritative = 0 THEN output ELSE 0 END) AS output_unpriced,
                SUM(CASE WHEN cost <= 0 AND cost_authoritative = 0 THEN cache_read ELSE 0 END) AS cache_read_unpriced,
                SUM(CASE WHEN cost <= 0 AND cost_authoritative = 0 THEN cache_write ELSE 0 END) AS cache_write_unpriced
            FROM usage_entries
        """
        if bucket_granularity == "month" and since is not None and until is not None:
            source_where, source_args = self._where(sources=sources)
            query, args = sql_monthly_query(query, source_where, source_args, since, until, "source, provider, model")
        else:
            if where:
                query += " WHERE " + " AND ".join(where)
            if bucket_granularity:
                expression = sql_bucket_expression(since, until, bucket_granularity)
                query = query.replace("SELECT", f"SELECT {expression} AS bucket,", 1)
            query += " GROUP BY source, provider, model" + (", bucket" if bucket_granularity else "")

        rows = self._read_priced(lambda conn: conn.execute(query, args).fetchall())

        # Fold the finer groups back into the original model rows. This is still
        # one priced snapshot, with each input row read once, never a separate
        # headline read followed by another scan for buckets.
        buckets: dict[str, dict] = {}
        if bucket_granularity:
            grouped: dict[tuple, dict] = {}
            for raw in rows:
                row = dict(raw)
                key = (row["source"], row["provider"], row["model"])
                if key not in grouped:
                    grouped[key] = row.copy()
                else:
                    for field in row:
                        if field.endswith("_sum") or field.endswith("_unpriced"):
                            grouped[key][field] += row[field] or 0
            # Eligibility belongs to the whole selected model. Recorded fees
            # make a model visible even when it has no token counters in range.
            token_fields = ("input_sum", "output_sum", "cache_read_sum", "cache_write_sum", "reasoning_sum")
            visible = {key for key, row in grouped.items()
                       if sum(int(row[field] or 0) for field in token_fields) != 0
                       or float(row["cost_priced_sum"] or 0.0) > 0}
            for row in rows:
                key = (row["source"], row["provider"], row["model"])
                if key not in visible or str(row["source"]).lower() == "openclaw":
                    continue
                tokens_in = int(row["input_sum"] or 0) + int(row["cache_write_sum"] or 0)
                tokens_cache = int(row["cache_read_sum"] or 0)
                tokens = tokens_in + int(row["output_sum"] or 0) + tokens_cache + int(row["reasoning_sum"] or 0)
                model = f"{row['provider']}/{row['model']}" if row["provider"] else str(row["model"])
                cost = float(row["cost_priced_sum"] or 0)
                unpriced = [int(row[field] or 0) for field in ("input_unpriced", "output_unpriced", "cache_read_unpriced", "cache_write_unpriced")]
                if any(unpriced):
                    cost += self._pricing_db().get_cost(model, *unpriced)
                add_bucket(buckets, sql_bucket_key(row["bucket"], bucket_granularity), tokens=tokens, cost=cost,
                           messages=int(row["message_count_sum"] or 0), tokens_in=tokens_in,
                           tokens_cache=tokens_cache, model=model)
            rows = list(grouped.values())

        apps: dict[str, Any] = {}
        all_models: list[dict[str, Any]] = []
        total_cost = 0.0
        total_tokens = 0
        total_messages = 0
        total_in = 0
        total_cache = 0

        for row in rows:
            source = str(row["source"] or "unknown")
            model = str(row["model"] or "unknown")
            provider = str(row["provider"] or "")
            full_model_name = f"{provider}/{model}" if provider else model
            input_raw = int(row["input_sum"] or 0)
            output = int(row["output_sum"] or 0)
            cache_read = int(row["cache_read_sum"] or 0)
            cache_write = int(row["cache_write_sum"] or 0)
            reasoning = int(row["reasoning_sum"] or 0)
            cost = float(row["cost_priced_sum"] or 0.0)
            messages = int(row["message_count_sum"] or 0)

            tokens_in = input_raw + cache_write
            tokens_cache = cache_read
            tokens = tokens_in + output + tokens_cache + reasoning
            if tokens == 0 and cost <= 0:
                continue

            # Recompute the zero-cost rows' share separately. A parser may store
            # cost=0.0 (historically the Grok parser did so; any model unresolved
            # at ingest also lands here). Grouping mixes priced and unpriced rows
            # for the same model, so checking the summed cost is not enough - a
            # positive priced sum would mask the free rows. Sum the unpriced rows'
            # token fields in SQL and recompute them here, then add to the priced
            # share. get_cost is linear per token dimension, so the grouped recompute
            # equals the sum of per-row recomputes. Mirrors the parse_entries_json
            # fallback so the persistent-store and live paths agree.
            in_unpriced = int(row["input_unpriced"] or 0)
            if in_unpriced or int(row["output_unpriced"] or 0) or int(row["cache_read_unpriced"] or 0) or int(row["cache_write_unpriced"] or 0):
                cost += self._pricing_db().get_cost(
                    full_model_name,
                    in_unpriced,
                    int(row["output_unpriced"] or 0),
                    int(row["cache_read_unpriced"] or 0),
                    int(row["cache_write_unpriced"] or 0),
                )

            app_ref = apps.setdefault(
                source,
                {
                    "tokens": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "tokens_cache": 0,
                    "tokens_reasoning": 0,
                    "cost": 0.0,
                    "messages": 0,
                    "models": [],
                },
            )
            model_ref = {
                "name": full_model_name,
                "tokens": tokens,
                "tokens_in": tokens_in,
                "tokens_out": output,
                "tokens_cache": tokens_cache,
                "tokens_reasoning": reasoning,
                "cost": cost,
                "messages": messages,
                "cache_hit_rate": _cache_hit_rate(tokens_in, tokens_cache),
            }
            app_ref["tokens"] += tokens
            app_ref["tokens_in"] += tokens_in
            app_ref["tokens_out"] += output
            app_ref["tokens_cache"] += tokens_cache
            app_ref.setdefault("tokens_reasoning", 0)
            app_ref["tokens_reasoning"] += reasoning
            app_ref["cost"] += cost
            app_ref["messages"] += messages
            app_ref["models"].append(model_ref)

            all_models.append({"source": source, **model_ref})
            total_cost += cost
            total_tokens += tokens
            total_messages += messages
            total_in += tokens_in
            total_cache += tokens_cache

        for app_ref in apps.values():
            app_ref["models"].sort(key=model_rank_key)
            app_ref["cache_hit_rate"] = _cache_hit_rate(app_ref["tokens_in"], app_ref["tokens_cache"])
        all_models.sort(key=model_rank_key)

        result = {
            "total_cost": total_cost,
            "total_tokens": total_tokens,
            "total_messages": total_messages,
            "cache_hit_rate": _cache_hit_rate(total_in, total_cache),
            "apps": apps,
            "all_models": all_models,
        }
        if bucket_granularity:
            result["sparkline"] = {"granularity": bucket_granularity, "buckets": [buckets[key] for key in sorted(buckets)]}
        return result

    def contribution_days(
        self,
        *,
        sources: Optional[Iterable[str]] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Return Stats-tab contribution rows using SQL date/model grouping."""
        where, args = self._where(sources=sources, since=since, until=until)
        query = _CONTRIBUTION_DAYS_SQL
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " GROUP BY day, source, provider, model ORDER BY day ASC"

        rows = self._read_priced(lambda conn: conn.execute(query, args).fetchall())
        return self._contribution_days_from_rows(rows)

    def contribution_day_rows(
        self,
        conn: sqlite3.Connection,
        *,
        sources: Optional[Iterable[str]] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
    ) -> list[sqlite3.Row]:
        """The contribution fetch, for a caller reading inside its own snapshot."""
        where, args = self._where(sources=sources, since=since, until=until)
        query = _CONTRIBUTION_DAYS_SQL
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " GROUP BY day, source, provider, model ORDER BY day ASC"
        return conn.execute(query, args).fetchall()

    def _contribution_days_from_rows(self, rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
        by_date: dict[str, dict[str, Any]] = {}
        for row in rows:
            date = str(row["day"] or "")
            if not date:
                continue
            input_raw = int(row["input_sum"] or 0)
            cache_write = int(row["cache_write_sum"] or 0)
            input_tokens = input_raw + cache_write
            output = int(row["output_sum"] or 0)
            cache_read = int(row["cache_read_sum"] or 0)
            reasoning = int(row["reasoning_sum"] or 0)
            cost = float(row["cost_priced_sum"] or 0.0)
            messages = int(row["row_count"] or 0)
            tokens = input_tokens + output + cache_read + reasoning

            # Recompute the zero-cost rows' share separately (same reason and
            # linearity argument as aggregate_entries): a group can mix priced
            # and unpriced rows for one model, and a positive priced sum would
            # otherwise mask the free rows. Mirrors parse_entries_json so the
            # Stats contribution grid stays consistent with Overview.
            in_unpriced = int(row["input_unpriced"] or 0)
            if in_unpriced or int(row["output_unpriced"] or 0) or int(row["cache_read_unpriced"] or 0) or int(row["cache_write_unpriced"] or 0):
                full_model_name = (
                    f"{str(row['provider'] or '')}/{str(row['model'] or 'unknown')}"
                    if row["provider"]
                    else str(row["model"] or "unknown")
                )
                cost += self._pricing_db().get_cost(
                    full_model_name,
                    in_unpriced,
                    int(row["output_unpriced"] or 0),
                    int(row["cache_read_unpriced"] or 0),
                    int(row["cache_write_unpriced"] or 0),
                )

            day = by_date.setdefault(
                date,
                {
                    "date": date,
                    "totals": {"tokens": 0, "cost": 0.0, "messages": 0},
                    "intensity": 0,
                    "tokenBreakdown": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "reasoning": 0},
                    "sources": [],
                },
            )
            day["totals"]["tokens"] += tokens
            day["totals"]["cost"] += cost
            day["totals"]["messages"] += messages
            tb = day["tokenBreakdown"]
            tb["input"] += input_tokens
            tb["output"] += output
            tb["cacheRead"] += cache_read
            tb["cacheWrite"] += 0
            tb["reasoning"] += reasoning
            day["sources"].append(
                {
                    "source": str(row["source"] or "unknown"),
                    "modelId": str(row["model"] or "unknown"),
                    "providerId": str(row["provider"] or "") or "unknown",
                    "tokens": {
                        "input": input_tokens,
                        "output": output,
                        "cacheRead": cache_read,
                        "cacheWrite": 0,
                        "reasoning": reasoning,
                    },
                    "cost": cost,
                    "messages": messages,
                }
            )

        return [by_date[k] for k in sorted(by_date)]

    def insight_rows(
        self,
        *,
        sources: Optional[Iterable[str]] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """One (day, hour, source, model) scan feeding every time-shaped facet.

        Costs are read as stored rather than repriced per group: the unpriced-row
        recompute that contribution_days() does exists so the Stats grid agrees
        with Overview to the cent. Insights are ranked and bucketed, never
        reconciled against another surface, so the extra pricing pass would buy
        nothing here and doubles the fold.
        """
        where, args = self._where(sources=sources, since=since, until=until)
        query = _INSIGHT_ROWS_SQL
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " GROUP BY day, hour, source, provider, model"

        rows = self._read_priced(lambda conn: conn.execute(query, args).fetchall())
        return [
            {
                "day": str(row["day"] or ""),
                "hour": int(row["hour"] or 0),
                "prompt": int(row["prompt_sum"] or 0),
                "cached": int(row["cached_sum"] or 0),
                "source": str(row["source"] or "unknown"),
                "model": str(row["model"] or "unknown"),
                "provider": str(row["provider"] or ""),
                "tokens": int(row["tokens_sum"] or 0),
                "cost": float(row["cost_sum"] or 0.0),
                "messages": int(row["message_count_sum"] or 0),
                "entries": int(row["row_count"] or 0),
            }
            for row in rows
            if row["day"]
        ]

    def replay_rows(
        self, *, since: Optional[datetime], until: Optional[datetime], projects: bool
    ) -> list[dict[str, Any]]:
        """One record per usage entry, with its project and a response-local number for it."""
        mapping = self.session_project_map() if projects else {}
        where, args = self._where(since=since, until=until)
        query = """
            SELECT date(timestamp / 1000, 'unixepoch','localtime') AS day,
                   CAST(strftime('%H', timestamp / 1000, 'unixepoch','localtime') AS INTEGER) AS hour,
                   source, model, provider, entry_key, timestamp, file_path,
                   input + cache_write + cache_read AS prompt, cache_read AS cached,
                   input + output + cache_read + cache_write + reasoning AS tokens,
                   cost, message_count AS messages
            FROM usage_entries
        """
        if where:
            query += " WHERE " + " AND ".join(where)

        def read(conn):
            refs: dict[str, int] = {}
            result = []
            for record in conn.execute(query, args):
                row = dict(record)
                project = mapping.get(row.pop("file_path"))
                row["project_ref"] = refs.setdefault(project, len(refs) + 1) if project else 0
                row["project"] = project
                row["entries"] = 1
                if row["day"]:
                    result.append(row)
            return result

        return self._read_priced(read)

    def project_usage_rows(
        self,
        *,
        sources: Optional[Iterable[str]] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        by_day: bool = False,
    ) -> list[dict[str, Any]]:
        """Per-file usage totals, for attribution against session_records."""
        where, args = self._where(sources=sources, since=since, until=until)
        where.append("file_path != ''")
        select = _INSIGHT_PROJECT_SQL
        if by_day:
            select = select.replace("SELECT", "SELECT date(timestamp / 1000, 'unixepoch', 'localtime') AS day,")
        query = select + " WHERE " + " AND ".join(where) + " GROUP BY file_path"
        if by_day:
            query += ", day"

        rows = self._read_priced(lambda conn: conn.execute(query, args).fetchall())
        return [
            {
                "file_path": str(row["file_path"] or ""),
                **({"day": row["day"]} if by_day else {}),
                "tokens": int(row["tokens_sum"] or 0),
                "cost": float(row["cost_sum"] or 0.0),
                "messages": int(row["message_count_sum"] or 0),
            }
            for row in rows
        ]

    def session_project_map(self) -> dict[str, str]:
        """file_path -> project name, read from the stored session records.

        session_records keeps its payload as JSON rather than columns, so the
        project has to be parsed out rather than selected. Only the insights
        projects facet pays this, and only when that facet is asked for.
        """
        rows = self._read_priced(
            lambda conn: conn.execute(
                "SELECT tool, file_path, raw_json FROM session_records"
            ).fetchall()
        )
        mapping: dict[str, str] = {}
        claude_paths: list[str] = []
        for row in rows:
            path = str(row["file_path"] or "")
            if not path or path in mapping:
                continue
            try:
                decoded = json.loads(row["raw_json"] or "null")
            except (TypeError, ValueError):
                continue
            for record in _session_record_list(decoded):
                project = record.get("project") if isinstance(record, dict) else None
                if isinstance(project, str) and project and project != "unknown":
                    mapping[path] = project
                    if row["tool"] == "claude":
                        claude_paths.append(path)
                    break
        for path in claude_paths:
            parent = _claude_worktree_subagent_parent(path, mapping[path])
            if parent is not None and parent in mapping:
                mapping[path] = mapping[parent]
        return mapping

    def sync_session_files(
        self,
        tool: str,
        file_signatures: Iterable[Any],
        *,
        parser: Any = None,
        parse_file_session: Callable[[tuple[str, int, int]], Any],
        signature_compatible: Optional[Callable[[str, str], bool]] = None,
        durable: Optional[bool] = None,
    ) -> bool:
        """:meth:`_sync_session_files_now`, one in flight per tool (see ``_single_flight_sync``)."""
        return _single_flight_sync(
            self.path,
            "sessions",
            tool,
            lambda: self._sync_session_files_now(
                tool,
                file_signatures,
                parser=parser,
                parse_file_session=parse_file_session,
                signature_compatible=signature_compatible,
                durable=durable,
            ),
        )

    def _sync_session_files_now(
        self,
        tool: str,
        file_signatures: Iterable[Any],
        *,
        parser: Any = None,
        parse_file_session: Callable[[tuple[str, int, int]], Any],
        signature_compatible: Optional[Callable[[str, str], bool]] = None,
        durable: Optional[bool] = None,
    ) -> bool:
        files = _normalize_file_signatures(file_signatures)
        keep_missing = durable_usage_db_enabled() if durable is None else durable
        sig_by_path = {
            path: build_source_signature(
                files=[(path, mtime_ns, size)],
                parser=parser,
                extra={"mode": "session-file"},
            )
            for path, mtime_ns, size in files
        }

        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT file_path, signature, missing FROM session_records WHERE tool = ?",
                (tool,),
            ).fetchall()
            stored = {
                str(row["file_path"]): {
                    "signature": str(row["signature"]),
                    "missing": int(row["missing"] or 0),
                }
                for row in rows
            }

        current_paths = {path for path, _, _ in files}
        removed_paths = sorted(
            path
            for path, state in stored.items()
            if path not in current_paths and (not keep_missing or not int(state.get("missing") or 0))
        )
        changed_files: list[tuple[str, int, int]] = []
        resign_files: list[tuple[str, int, int]] = []
        for file_sig in files:
            path = file_sig[0]
            state = stored.get(path, {})
            old_signature = state.get("signature")
            new_signature = sig_by_path[path]
            if old_signature == new_signature and not int(state.get("missing") or 0):
                continue
            if (
                old_signature
                and not int(state.get("missing") or 0)
                and signature_compatible is not None
                and signature_compatible(str(old_signature), new_signature)
            ):
                resign_files.append(file_sig)
            else:
                changed_files.append(file_sig)

        if not removed_paths and not changed_files and not resign_files:
            return False

        parsed: list[tuple[tuple[str, int, int], list[dict[str, Any]]]] = []
        for file_sig in changed_files:
            parsed.append((file_sig, _session_record_list(parse_file_session(file_sig))))

        with usage_db_process_lock(self.path):
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                for path in removed_paths:
                    if keep_missing:
                        conn.execute(
                            "UPDATE session_records SET missing = 1, updated_at_ms = ? WHERE tool = ? AND file_path = ?",
                            (now_ms, tool, path),
                        )
                    else:
                        conn.execute(
                            "DELETE FROM session_records WHERE tool = ? AND file_path = ?",
                            (tool, path),
                        )

                # A cache-signature format upgrade can preserve rows whose parser,
                # source file, and effective pricing content are proven equivalent.
                # Update only their metadata; do not deserialize or reparse the log.
                for path, mtime_ns, size in resign_files:
                    conn.execute(
                        """
                        UPDATE session_records
                        SET mtime_ns = ?, size = ?, safe_offset = ?, missing = 0,
                            signature = ?, updated_at_ms = ?
                        WHERE tool = ? AND file_path = ?
                        """,
                        (
                            mtime_ns,
                            size,
                            size,
                            sig_by_path[path],
                            now_ms,
                            tool,
                            path,
                        ),
                    )

                for (path, mtime_ns, size), records in parsed:
                    conn.execute(
                        "DELETE FROM session_records WHERE tool = ? AND file_path = ?",
                        (tool, path),
                    )
                    for raw in records:
                        session_id = str(raw.get("session_id") or Path(path).stem)
                        activity = raw.get("_activity") if isinstance(raw.get("_activity"), dict) else None
                        session_raw = {key: value for key, value in raw.items() if key != "_activity"}
                        started_at_ms, last_seen_at_ms = _session_time_bounds(session_raw)
                        conn.execute(
                            """
                            INSERT INTO session_records(
                                tool, session_id, file_path, mtime_ns, size, safe_offset,
                                missing, signature, updated_at_ms, started_at_ms,
                                last_seen_at_ms, raw_json, activity_json
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                tool,
                                session_id,
                                path,
                                mtime_ns,
                                size,
                                size,
                                0,
                                sig_by_path[path],
                                now_ms,
                                started_at_ms,
                                last_seen_at_ms,
                                stable_json(session_raw),
                                stable_json(activity) if activity is not None else None,
                            ),
                        )
                conn.commit()
                return True

    def query_session_records(
        self,
        tool: str,
        *,
        since_ms: Optional[int] = None,
        until_ms: Optional[int] = None,
        whole_sessions: bool = False,
    ) -> list[dict[str, Any]]:
        """Return stored session records, optionally limited to a window.

        Rows are per source file, and one session can span several of them (Kimi
        writes one per agent; Codex and Claude write one per resumed log). Pass
        ``whole_sessions`` to return every row of any session that touches the
        window: windowing rows directly can drop the file carrying the session's
        name or cwd, which callers cannot reconstruct. Callers then window the
        turns themselves, as they must anyway to clip partially covered sessions.
        """
        where = ["tool = ?"]
        args: list[Any] = [tool]
        window: list[str] = []
        window_args: list[Any] = []
        if since_ms is not None:
            window.append("last_seen_at_ms >= ?")
            window_args.append(int(since_ms))
        if until_ms is not None:
            window.append("started_at_ms < ?")
            window_args.append(int(until_ms))
        if window and whole_sessions:
            where.append(
                "session_id IN (SELECT session_id FROM session_records"
                f" WHERE tool = ? AND {' AND '.join(window)})"
            )
            args.append(tool)
            args.extend(window_args)
        elif window:
            where.extend(window)
            args.extend(window_args)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT raw_json
                FROM session_records
                WHERE {' AND '.join(where)}
                ORDER BY file_path ASC, session_id ASC
                """,
                args,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                obj = json.loads(row["raw_json"])
            except Exception:
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out

    def query_session_records_by_ids(
        self,
        tool: str,
        session_ids: Iterable[str],
    ) -> list[dict[str, Any]]:
        """Return stored session records for specific session ids, unbounded by time.

        Windowed reads (``query_session_records``) only return sessions touching
        the window; cross-session checks like the Codex thread_spawn replay dedup
        need the parent session even when every one of its files is older than the
        requested window.
        """
        ids = sorted({str(session_id) for session_id in session_ids if session_id})
        if not ids:
            return []
        out: list[dict[str, Any]] = []
        with closing(self._connect()) as conn:
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                placeholders = ",".join("?" for _ in batch)
                # No missing filter: durable rows kept after their file disappeared
                # still prove the session was indexed, and their event keys remain
                # valid for cross-session replay dedup.
                rows = conn.execute(
                    f"""
                    SELECT raw_json FROM session_records
                    WHERE tool = ? AND session_id IN ({placeholders})
                    ORDER BY file_path ASC, session_id ASC
                    """,
                    [tool, *batch],
                ).fetchall()
                for row in rows:
                    try:
                        obj = json.loads(row["raw_json"])
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        out.append(obj)
        return out

    def query_session_signatures(
        self, tool: str
    ) -> list[tuple[str, str, str, Optional[int], Optional[int]]]:
        """Per-row identity and time bounds for a tool, without decoding a session.

        ``(session_id, file_path, signature, started_at_ms, last_seen_at_ms)`` in
        the same order :meth:`query_session_records` returns rows, so a caller can
        group by session and reproduce the window filter without paying the
        ``raw_json`` decode — which is most of what a read of an unchanged tool
        costs. The point is to learn *which* sessions changed before deciding what
        to deserialize.

        No ``missing`` filter, matching the record queries: a row kept after its
        file disappeared still holds that file's content and still belongs to the
        session.
        """
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT session_id, file_path, signature, started_at_ms, last_seen_at_ms
                FROM session_records
                WHERE tool = ?
                ORDER BY file_path ASC, session_id ASC
                """,
                (tool,),
            ).fetchall()
        return [
            (
                str(row["session_id"]),
                str(row["file_path"]),
                str(row["signature"] or ""),
                row["started_at_ms"],
                row["last_seen_at_ms"],
            )
            for row in rows
        ]

    def query_session_activity_records(self, tool: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT session_id, file_path, missing, activity_json
                FROM session_records
                WHERE tool = ?
                ORDER BY file_path ASC, session_id ASC
                """,
                (tool,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            activity = None
            if row["activity_json"]:
                try:
                    parsed = json.loads(row["activity_json"])
                except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
                    parsed = None
                if isinstance(parsed, dict):
                    activity = parsed
            out.append(
                {
                    "session_id": str(row["session_id"]),
                    "file_path": str(row["file_path"]),
                    "missing": bool(row["missing"]),
                    "activity": activity,
                }
            )
        return out

    def quota_meta_get(self, key: str) -> Optional[str]:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def quota_meta_set(self, key: str, value: str) -> None:
        with usage_db_process_lock(self.path), closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (str(key), str(value)),
            )
            conn.commit()

    def quota_file_watermarks(self, source: str) -> dict[str, dict[str, int]]:
        """Return ``{path: {mtime_ns, size, safe_offset}}`` for a quota session source."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT path, mtime_ns, size, safe_offset FROM quota_file_state WHERE source = ?",
                (source,),
            ).fetchall()
        return {
            str(row["path"]): {
                "mtime_ns": int(row["mtime_ns"] or 0),
                "size": int(row["size"] or 0),
                "safe_offset": int(row["safe_offset"] or 0),
            }
            for row in rows
        }

    # Upsert, not IGNORE and not REPLACE. The UNIQUE key IS the observation slot, so writing
    # it twice is the same observation re-taken and the latest write must win: under IGNORE a
    # second collection inside the same wall-clock second was silently dropped, which discards
    # a withdrawal row (a bucket's used_percent set to NULL to retire a stale bar) and leaves
    # the stale bar rendering until a later cycle landed in a different second.
    #
    # REPLACE would also make the latest write win, but it is a DELETE plus an INSERT, so it
    # renumbers the rowid on every write -- and `quota_history` breaks ties on rowid
    # (`ORDER BY captured_at, id`: "the later insert wins"). Session rows are re-inserted every
    # cycle by design (see `poll_quota`), so a REPLACE would let a stale session row leapfrog
    # the newer API row for the same window and win the tiebreak forever. An in-place upsert
    # keeps the rowid stable, so the tiebreak still orders rows by when they were first
    # written while the newest content wins.
    _QUOTA_SNAPSHOT_INSERT_SQL = """
        INSERT INTO quota_snapshots(
            provider, account, bucket, bucket_label, used_percent,
            resets_at, plan, captured_at, source, status, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(provider, account, bucket, source, captured_at) DO UPDATE SET
            bucket_label = excluded.bucket_label,
            used_percent = excluded.used_percent,
            resets_at = excluded.resets_at,
            plan = excluded.plan,
            status = excluded.status,
            raw_json = excluded.raw_json
    """
    _QUOTA_WATERMARK_UPSERT_SQL = """
        INSERT INTO quota_file_state(source, path, mtime_ns, size, safe_offset, updated_at_ms)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, path) DO UPDATE SET
            mtime_ns = excluded.mtime_ns,
            size = excluded.size,
            safe_offset = excluded.safe_offset,
            updated_at_ms = excluded.updated_at_ms
    """

    @staticmethod
    def _quota_snapshot_rows(snapshots: Iterable[Any]) -> list[tuple[Any, ...]]:
        rows: list[tuple[Any, ...]] = []
        for snapshot in snapshots:
            raw = snapshot.as_dict() if hasattr(snapshot, "as_dict") else dict(snapshot)
            rows.append(
                (
                    str(raw.get("provider") or ""),
                    str(raw.get("account") or "default"),
                    str(raw.get("bucket") or ""),
                    raw.get("bucket_label"),
                    raw.get("used_percent"),
                    raw.get("resets_at"),
                    raw.get("plan"),
                    int(raw.get("captured_at") or 0),
                    str(raw.get("source") or ""),
                    str(raw.get("status") or "ok"),
                    stable_json(raw.get("raw") or {}),
                )
            )
        return rows

    def commit_quota_session_batch(
        self,
        snapshots: Iterable[Any],
        source: str,
        updates: Iterable[tuple[str, int, int, int]],
        *,
        backfill_meta_key: Optional[str] = None,
    ) -> int:
        """Insert session snapshots and advance their file watermarks in ONE transaction.

        Watermarks — and the one-time backfill-done flag — must never outrun the snapshot
        rows they cover: if they were committed first and the insert then failed (crash,
        disk full), the skipped bytes would never be re-read and the snapshots lost
        forever (worst case: the whole backfill marked done with nothing stored).
        Committing everything together means a failure rolls the batch back and the next
        cycle simply re-reads the same bytes. Returns the number of rows inserted.
        """
        rows = self._quota_snapshot_rows(snapshots)
        watermark_rows = [
            (source, str(path), int(mtime_ns), int(size), int(safe_offset))
            for path, mtime_ns, size, safe_offset in updates
        ]
        if not rows and not watermark_rows and backfill_meta_key is None:
            return 0
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        with usage_db_process_lock(self.path), closing(self._connect()) as conn:
            before = int(conn.execute("SELECT COUNT(*) AS n FROM quota_snapshots").fetchone()["n"] or 0)
            conn.execute("BEGIN IMMEDIATE")
            if rows:
                conn.executemany(self._QUOTA_SNAPSHOT_INSERT_SQL, rows)
            if watermark_rows:
                conn.executemany(
                    self._QUOTA_WATERMARK_UPSERT_SQL,
                    [(s, p, m, sz, off, now_ms) for (s, p, m, sz, off) in watermark_rows],
                )
            if backfill_meta_key is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES(?, '1')",
                    (str(backfill_meta_key),),
                )
            self._prune_quota_snapshots(conn)
            conn.commit()
            after = int(conn.execute("SELECT COUNT(*) AS n FROM quota_snapshots").fetchone()["n"] or 0)
            return max(0, after - before)

    def insert_quota_snapshots(self, snapshots: Iterable[Any]) -> int:
        rows = self._quota_snapshot_rows(snapshots)
        if not rows:
            return 0

        with usage_db_process_lock(self.path), closing(self._connect()) as conn:
            before = int(conn.execute("SELECT COUNT(*) AS n FROM quota_snapshots").fetchone()["n"] or 0)
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(self._QUOTA_SNAPSHOT_INSERT_SQL, rows)
            self._prune_quota_snapshots(conn)
            conn.commit()
            after = int(conn.execute("SELECT COUNT(*) AS n FROM quota_snapshots").fetchone()["n"] or 0)
            return max(0, after - before)

    def _prune_quota_snapshots(self, conn: sqlite3.Connection) -> None:
        # Retention is OFF by default (snapshots are small and the history charts are the
        # feature); a positive TOKDASH_QUOTA_RETENTION_DAYS opts in to pruning.
        try:
            days = int(os.environ.get("TOKDASH_QUOTA_RETENTION_DAYS", "0") or 0)
        except ValueError:
            days = 0
        if days <= 0:
            return
        cutoff = int(datetime.now(timezone.utc).timestamp()) - days * 86400
        conn.execute("DELETE FROM quota_snapshots WHERE captured_at < ?", (cutoff,))

    def latest_quota_snapshots(self) -> list[dict[str, Any]]:
        query = """
            SELECT q.*
            FROM quota_snapshots q
            JOIN (
                SELECT provider, account, bucket, MAX(captured_at) AS captured_at
                FROM quota_snapshots
                GROUP BY provider, account, bucket
            ) latest
              ON q.provider = latest.provider
             AND q.account = latest.account
             AND q.bucket = latest.bucket
             AND q.captured_at = latest.captured_at
            ORDER BY q.provider, q.account, q.bucket
        """
        with closing(self._connect()) as conn:
            rows = conn.execute(query).fetchall()
        return [self._quota_row_to_dict(row) for row in rows]

    def query_quota_snapshots(
        self,
        *,
        providers: Optional[Iterable[str]] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        args: list[Any] = []
        provider_list = [p for p in (providers or []) if p]
        if provider_list:
            placeholders = ",".join("?" for _ in provider_list)
            where.append(f"provider IN ({placeholders})")
            args.extend(provider_list)
        if start is not None:
            where.append("captured_at >= ?")
            args.append(int(start))
        if end is not None:
            where.append("captured_at <= ?")
            args.append(int(end))
        query = "SELECT * FROM quota_snapshots"
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY provider, account, bucket, captured_at ASC, id ASC"
        with closing(self._connect()) as conn:
            rows = conn.execute(query, args).fetchall()
        return [self._quota_row_to_dict(row) for row in rows]

    def quota_history(
        self,
        *,
        providers: Optional[Iterable[str]] = None,
        granularity: str = "hour",
        start: Optional[int] = None,
        end: Optional[int] = None,
        max_points: int | None = 300,
        network_only_providers: Optional[Iterable[str]] = None,
    ) -> dict[str, Any]:
        if granularity not in {"hour", "day"}:
            raise ValueError("granularity must be 'hour' or 'day'")
        if max_points is not None and max_points <= 0:
            raise ValueError("max_points must be a positive integer")
        period = 3600 if granularity == "hour" else 86400
        # network_only_providers: providers whose caller has opted into live API polling, so
        # the API is the sole oracle for their series — stale/cached session-source rows
        # (currently only `codex_session`; see the module docstring on `_drop_torn_reads` for
        # the reset-boundary issue those rows can compound) are excluded from the series
        # entirely rather than merged in. Providers not in this set fall back to whatever
        # sources they have (session rows included) and are marked `estimated` below.
        network_only = {p for p in (network_only_providers or []) if p}
        where = ["used_percent IS NOT NULL", "bucket NOT IN ('api', 'reset_credits')"]
        args: list[Any] = []
        provider_list = [p for p in (providers or []) if p]
        if provider_list:
            where.append(f"provider IN ({','.join('?' for _ in provider_list)})")
            args.extend(provider_list)
        if "codex" in network_only:
            where.append("NOT (provider = 'codex' AND source = 'codex_session')")
        if start is not None:
            where.append("captured_at >= ?")
            args.append(int(start))
        if end is not None:
            where.append("captured_at <= ?")
            args.append(int(end))
        # Account is intentionally absent from ORDER BY: codex session rows (account
        # "default") and network rows (real account id) describe the SAME window and must
        # merge into one time-ordered series per (provider, bucket). On a timestamp
        # collision the later insert (higher id) wins, mirroring `_freshest_usage_rows`.
        # The single linear pass over sorted rows is what keeps this route fast on
        # 100k-row tables — no per-row dicts, no raw_json parsing.
        query = (
            "SELECT provider, bucket, bucket_label, account, used_percent, resets_at, captured_at"
            " FROM quota_snapshots WHERE " + " AND ".join(where)
            + " ORDER BY provider, bucket, captured_at ASC, id ASC"
        )

        series: list[dict[str, Any]] = []

        def _flush(key: tuple[str, str] | None, ordered: list[tuple[int, float, Any]], label: Any, account: Any) -> None:
            if key is None or not ordered:
                return
            # Consumption per period = how much the window FILLED. Fixed reset windows use a
            # running high per window and count only increases above that window's own high:
            #   * two windows with different reset times that get merged into one bucket
            #     (e.g. two Codex accounts' 7-day windows, days apart) no longer read as
            #     reset+refill on every switch between them — each is measured against its
            #     own high;
            #   * a genuine window rollover is a NEW window that starts a fresh baseline, so
            #     the drop is never counted as usage;
            #   * transient dips (a stray low reading that immediately recovers) never inflate
            #     the total, because a recovery to a value already seen is not a new high.
            #
            # A window is identified by its reset time, but resets_at jitters ±1s poll-to-poll
            # (providers round the wall clock differently each poll — e.g. Claude reports the
            # same 5h window as 13:39:59 then 13:40:00), and Codex adds a few start-of-window
            # splinters. Keying on the *exact* value would split one physical window into two
            # epochs and count the same climb in both (measured: Claude 5h/weekly inflated ~2x).
            # So reset times within RESET_JITTER_SECONDS of each other are chained into one
            # window identity. This never merges genuinely distinct windows: the closest ones
            # in real data are ~1h apart, and the interleaved two-account windows are days apart.
            #
            # Some buckets need adjacent-delta semantics instead; see
            # `_quota_history_uses_adjacent_deltas` for the exact invariant and known limits.
            resets_sorted = sorted({r for _, _, r in ordered if r is not None})
            reset_epoch: dict[Any, Any] = {}
            anchor: Any = None
            for i, value in enumerate(resets_sorted):
                if i == 0 or value - resets_sorted[i - 1] > RESET_JITTER_SECONDS:
                    anchor = value
                reset_epoch[value] = anchor

            # Drop reset-boundary torn reads before deriving EITHER points or consumption from
            # this series, so the chart line and the consumption bars agree. Raw DB rows are
            # untouched — this only filters the in-memory `ordered` list used below.
            ordered = _drop_torn_reads(ordered, reset_epoch)
            points = [{"captured_at": ts, "used_percent": pct} for ts, pct, _ in ordered]

            consumption: dict[int, float] = {}
            epoch_high: dict[Any, float] = {}
            epoch_prev: dict[Any, float] = {}
            for ts, pct, resets in ordered:
                epoch = reset_epoch.get(resets, resets)  # None-reset rows form one epoch (None)
                if _quota_history_uses_adjacent_deltas(key[0], key[1], resets):
                    prev = epoch_prev.get(epoch)
                    high = epoch_high.get(epoch)
                    epoch_prev[epoch] = pct
                    epoch_high[epoch] = pct if high is None else max(high, pct)
                    if prev is None:
                        continue
                    delta = _quota_adjacent_consumed_delta(prev, pct, high)
                    if delta:
                        period_start = ts - (ts % period)
                        consumption[period_start] = round(consumption.get(period_start, 0.0) + delta, 4)
                    continue
                prev = epoch_high.get(epoch)
                if prev is None:
                    epoch_high[epoch] = pct  # first sighting of this window = baseline
                    continue
                if pct > prev:
                    period_start = ts - (ts % period)
                    consumption[period_start] = round(consumption.get(period_start, 0.0) + (pct - prev), 4)
                    epoch_high[epoch] = pct
            consumption_points = [
                {"period_start": k, "consumed_percent": v} for k, v in sorted(consumption.items())
            ]
            # A series is `estimated` when it is NOT covered by API-only mode and can include
            # stale session-source rows. Only codex has a session source today; codex is
            # estimated exactly when the caller has not opted it into network_only_providers
            # (i.e. codex_api polling is off). Claude/Antigravity are always API-only.
            estimated = key[0] == "codex" and "codex" not in network_only
            series.append(
                {
                    "provider": key[0],
                    "account": account,
                    "bucket": key[1],
                    "bucket_label": label or key[1],
                    "points": _downsample_series_points(points, max_points),
                    "consumption": _downsample_series_points(consumption_points, max_points),
                    "estimated": estimated,
                }
            )

        with closing(self._connect()) as conn:
            current_key: tuple[str, str] | None = None
            ordered: list[tuple[int, float, Any]] = []
            label: Any = None
            account: Any = None
            for row in conn.execute(query, args):
                key = (str(row["provider"]), str(row["bucket"]))
                if key != current_key:
                    _flush(current_key, ordered, label, account)
                    current_key, ordered = key, []
                ts = int(row["captured_at"])
                pct = float(row["used_percent"])
                resets = row["resets_at"]
                if ordered and ordered[-1][0] == ts:
                    ordered[-1] = (ts, pct, resets)
                else:
                    ordered.append((ts, pct, resets))
                label = row["bucket_label"]
                account = str(row["account"])
            _flush(current_key, ordered, label, account)
        return {
            "granularity": granularity,
            "series": series,
            "any_estimated": any(s["estimated"] for s in series),
        }

    @staticmethod
    def _quota_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        raw_json = row["raw_json"] or "{}"
        try:
            raw = json.loads(raw_json)
        except Exception:
            raw = {}
        keys = row.keys()
        return {
            "id": int(row["id"]) if "id" in keys and row["id"] is not None else None,
            "provider": str(row["provider"]),
            "account": str(row["account"]),
            "bucket": str(row["bucket"]),
            "bucket_label": row["bucket_label"],
            "used_percent": None if row["used_percent"] is None else float(row["used_percent"]),
            "resets_at": None if row["resets_at"] is None else int(row["resets_at"]),
            "plan": row["plan"],
            "captured_at": int(row["captured_at"]),
            "source": str(row["source"]),
            "status": str(row["status"]),
            "raw": raw,
        }

    def status(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            meta = {str(row["key"]): str(row["value"]) for row in conn.execute("SELECT key, value FROM meta")}
            sources = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT source, entry_count, updated_at_ms
                    FROM source_state
                    ORDER BY source
                    """
                ).fetchall()
            ]
            file_rows = conn.execute(
                """
                SELECT
                    source,
                    COUNT(*) AS files,
                    SUM(CASE WHEN missing != 0 THEN 1 ELSE 0 END) AS missing_files,
                    SUM(entry_count) AS entries
                FROM file_state
                GROUP BY source
                ORDER BY source
                """
            ).fetchall()
            session_rows = conn.execute(
                """
                SELECT
                    tool,
                    COUNT(*) AS records,
                    COUNT(DISTINCT session_id) AS sessions,
                    SUM(CASE WHEN missing != 0 THEN 1 ELSE 0 END) AS missing_records
                FROM session_records
                GROUP BY tool
                ORDER BY tool
                """
            ).fetchall()
            total_entries = conn.execute("SELECT COUNT(*) AS n FROM usage_entries").fetchone()["n"]
            quota_snapshots = conn.execute("SELECT COUNT(*) AS n FROM quota_snapshots").fetchone()["n"]
        return {
            "path": str(self.path),
            "meta": meta,
            "usage_entries": int(total_entries or 0),
            "quota_snapshots": int(quota_snapshots or 0),
            "sources": sources,
            "files": [dict(row) for row in file_rows],
            "sessions": [dict(row) for row in session_rows],
            "durable": durable_usage_db_enabled(),
        }

    def checkpoint(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def repair(self, *, apply: bool = True) -> dict[str, Any]:
        """Check DB health and repair derived counters when safe.

        This does not try to repair physical SQLite corruption. If SQLite's
        integrity check fails, callers should run a full resync.
        """
        actions: list[str] = []
        with closing(self._connect()) as conn:
            quick_rows = conn.execute("PRAGMA quick_check").fetchall()
            quick_check = [str(row[0]) for row in quick_rows] or ["ok"]
            integrity_ok = quick_check == ["ok"]
            total_entries = conn.execute("SELECT COUNT(*) AS n FROM usage_entries").fetchone()["n"]
            total_sessions = conn.execute("SELECT COUNT(*) AS n FROM session_records").fetchone()["n"]

        if integrity_ok and apply:
            with usage_db_process_lock(self.path), closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE file_state
                    SET entry_count = (
                        SELECT COUNT(*)
                        FROM usage_entries
                        WHERE usage_entries.source = file_state.source
                          AND usage_entries.file_path = file_state.path
                    )
                    """
                )
                actions.append("recomputed file_state.entry_count")
                conn.execute(
                    """
                    UPDATE source_state
                    SET entry_count = (
                        SELECT COUNT(*)
                        FROM usage_entries
                        WHERE usage_entries.source = source_state.source
                    )
                    """
                )
                actions.append("recomputed source_state.entry_count")
                conn.execute("COMMIT")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                actions.append("checkpointed WAL")
                total_entries = conn.execute("SELECT COUNT(*) AS n FROM usage_entries").fetchone()["n"]
                total_sessions = conn.execute("SELECT COUNT(*) AS n FROM session_records").fetchone()["n"]
        elif integrity_ok:
            actions.append("dry-run: counters and WAL checkpoint not changed")

        return {
            "ok": bool(integrity_ok),
            "path": str(self.path),
            "quick_check": quick_check,
            "usage_entries": int(total_entries or 0),
            "session_records": int(total_sessions or 0),
            "actions": actions,
            "recommendation": "run `tokdash db resync`" if not integrity_ok else "",
        }

    def _where(
        self,
        *,
        sources: Optional[Iterable[str]] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
    ) -> tuple[list[str], list[Any]]:
        where: list[str] = []
        args: list[Any] = []

        source_list = [s for s in (sources or []) if s]
        if source_list:
            placeholders = ",".join("?" for _ in source_list)
            where.append(f"source IN ({placeholders})")
            args.extend(source_list)

        if since is not None:
            where.append("timestamp >= ?")
            args.append(_timestamp_ms(since))
        if until is not None:
            where.append("timestamp < ?")
            args.append(_timestamp_ms(until))
        return where, args


def _cache_hit_rate(tokens_in: Any, tokens_cache: Any) -> Optional[float]:
    num = int(tokens_cache or 0)
    den = int(tokens_in or 0) + num
    if den <= 0:
        return None
    return round(num / den, 4)


def _downsample_series_points(items: list[dict[str, Any]], max_points: int | None) -> list[dict[str, Any]]:
    """Evenly-spaced downsample; always keeps the most recent (last) item."""
    n = len(items)
    if not max_points or max_points <= 0 or n <= max_points:
        return items
    step = n / max_points
    indices = sorted({min(n - 1, int(i * step)) for i in range(max_points)})
    if indices[-1] != n - 1:
        indices[-1] = n - 1
    return [items[i] for i in indices]
