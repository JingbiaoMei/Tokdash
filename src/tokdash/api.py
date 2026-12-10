from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from json import JSONDecodeError
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from . import access_auth
from .access_page import render_login_page
from .assets import (
    CJK_FONT_CSS_PLACEHOLDER,
    NO_CACHE_HEADERS,
    STATIC_DIR,
    SW_CACHE_NAME_PLACEHOLDER,
    VENDOR_CACHE_HEADERS,
    get_static_cache_name,
    local_cjk_font_css,
)
from .compute import (
    compute_stats,
    compute_usage_with_comparison,
    get_openclaw_data,
    get_tools_data,
    resolve_period,
)
from .dateutil import parse_date_range
from .habits import compute_habits
from .insights import UnknownFacetError, compute_insights
from .instance_identity import get_instance_id_async
from .usage_store import SCHEMA_VERSION as USAGE_DB_SCHEMA_VERSION
from .usage_store import (
    MEASUREMENT_GENERATION_META_KEY,
    UsageDatabaseNeedsMigrationError,
    UsageDatabaseSchemaTooNewError,
    UsageEntryStore,
    raise_if_usage_db_incompatible,
    read_stored_schema_version,
    speed_columns_present,
    usage_db_path,
)
from . import speed_report, speed_native
from .sources.coding_tools import _SIG_TTL
from .sessions import (
    SESSION_TOOLS,
    get_active_time_data,
    get_codex_activity_insights,
    get_codex_session_detail,
    get_codex_sessions_data,
    get_session_detail,
    get_sessions_data,
    reload_pricing_db,
    session_source_signature,
)


PRICING_DB_PATH = Path(__file__).parent / "pricing_db.json"
logger = logging.getLogger(__name__)
BASE_PATH_PLACEHOLDER = "__TOKDASH_BASE_PATH__"
SETUP_LANG_PLACEHOLDER = "__TOKDASH_SETUP_LANG__"
SUPPORTED_BASE_PATHS = ("/tokdash",)
ACTIVITY_INSIGHTS_CACHE_KEY = "activity_insights_v1"


def _dev_fixture_mode(app_obj: Optional[FastAPI] = None) -> str:
    """Return the explicitly enabled visual-development fixture, if any."""
    target = app_obj or app
    return str(getattr(target.state, "dev_fixture", "") or "").strip().lower()


def _dev_fixture_seed(app_obj: Optional[FastAPI] = None) -> int:
    """Return the seed pinned for this fixture server process."""
    target = app_obj or app
    try:
        return int(getattr(target.state, "dev_fixture_seed", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _normalize_public_base_path(value: str | None) -> str:
    raw = (value or "").strip()
    if not raw or raw == "/":
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw.rstrip("/")


# Path segments of unreserved URL characters only. The prefix is written verbatim into
# the dashboard's inline script, the service worker and the manifest, so a value a
# request supplies must not be able to carry a quote, a backslash, or a closing tag.
_SAFE_BASE_PATH = re.compile(r"(?:/[A-Za-z0-9._~-]+)+")


def _request_supplied_base_path(value: str | None) -> str:
    """A base path taken from a request (``?base=`` or a forwarding header), or "".

    Anything outside the safe shape is dropped rather than escaped. ``?base=`` arrives in
    a link anyone can send, and ``GET /?base=";…;x="`` used to run that script on the
    dashboard's own origin, which can read the write token.
    """
    normalized = _normalize_public_base_path(value)
    return normalized if normalized and _SAFE_BASE_PATH.fullmatch(normalized) else ""


def _request_base_path(request: Optional[Request]) -> str:
    """Resolve the public URL prefix used for generated browser assets.

    Tailscale Serve's `--set-path=/tokdash` strips the prefix before proxying to
    Tokdash, so the HTML shell usually cannot infer it from the backend request path.
    The dashboard therefore also detects `/tokdash` in `window.location`. Manifest and
    service-worker requests pass `?base=/tokdash` so those generated assets can use the
    same public prefix without requiring service-level environment configuration.
    """
    if request is not None:
        query_base = _request_supplied_base_path(request.query_params.get("base"))
        if query_base:
            return query_base
        header_base = _request_supplied_base_path(
            request.headers.get("x-forwarded-prefix") or request.headers.get("x-script-name")
        )
        if header_base:
            return header_base
    return _normalize_public_base_path(os.environ.get("TOKDASH_PUBLIC_BASE_PATH"))


def _with_base_path(base_path: str, path: str) -> str:
    return f"{base_path}{path}" if base_path else path


def _validate_date_params(date_from: Optional[str], date_to: Optional[str]) -> None:
    """Raise HTTPException(400) if date params are malformed or incomplete."""
    if bool(date_from) != bool(date_to):
        raise HTTPException(status_code=400, detail="Both date_from and date_to are required")
    if date_from and date_to:
        try:
            parse_date_range(date_from, date_to)
        except ValueError as exc:
            detail = str(exc) or "Invalid date format, expected YYYY-MM-DD"
            if "does not match format" in detail:
                detail = "Invalid date format, expected YYYY-MM-DD"
            raise HTTPException(status_code=400, detail=detail)


class NoCacheMiddleware:
    """ASGI middleware that adds no-cache headers to /static/ responses.

    Vendored libraries are the exception: their versioned filenames make them
    safe to cache for good. Only a successful response gets that, so a missing
    file is never remembered as missing after an upgrade adds it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/static/"):
            await self.app(scope, receive, send)
            return
        vendor = scope["path"].startswith("/static/vendor/")

        async def send_with_no_cache(message):
            if message["type"] == "http.response.start":
                headers = dict(message.get("headers", []))
                cacheable = vendor and message.get("status") in (200, 304)
                for k, v in (VENDOR_CACHE_HEADERS if cacheable else NO_CACHE_HEADERS).items():
                    headers[k.lower().encode()] = v.encode()
                message["headers"] = list(headers.items())
            await send(message)

        await self.app(scope, receive, send_with_no_cache)


class BasePathMiddleware:
    """Let the local app answer under known public prefixes such as /tokdash."""

    def __init__(self, app: ASGIApp, base_paths: tuple[str, ...]) -> None:
        self.app = app
        self.base_paths = tuple(p for p in base_paths if p)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        for base_path in self.base_paths:
            if path == base_path or path.startswith(base_path + "/"):
                new_scope = dict(scope)
                stripped = path[len(base_path):] or "/"
                new_scope["path"] = stripped
                # Leave root_path alone. Starlette expects `path` to start with
                # `root_path`; a stripped path under an extended root_path made
                # the /static mount look up static/<file> and 404 every asset.
                await self.app(new_scope, receive, send)
                return
        await self.app(scope, receive, send)


def _tailnet_dns_suffix(hostname: str | None) -> str | None:
    """Return ``<tailnet>.ts.net`` for a Tailscale MagicDNS hostname."""
    labels = (hostname or "").strip().lower().rstrip(".").split(".")
    if len(labels) < 4 or labels[-2:] != ["ts", "net"] or not all(labels):
        return None
    return ".".join(labels[-3:])


def _same_tailnet_https_origin(origin: str, request_host: str) -> bool:
    """Whether an HTTPS browser origin and request Host belong to one tailnet.

    Tailscale Serve preserves the public MagicDNS name in ``Host``. Matching the
    complete tailnet suffix permits cross-machine dashboard reads without opening
    CORS to another ``*.ts.net`` tailnet.
    """
    try:
        origin_url = urlsplit(origin)
        request_url = urlsplit(f"//{request_host}")
        if (
            origin_url.scheme.lower() != "https"
            or not origin_url.hostname
            or origin_url.username is not None
            or origin_url.password is not None
            or request_url.username is not None
            or request_url.password is not None
            or origin_url.path not in ("", "/")
            or origin_url.query
            or origin_url.fragment
        ):
            return False
        # Accessing .port validates malformed and out-of-range port strings.
        origin_url.port
        request_url.port
        origin_suffix = _tailnet_dns_suffix(origin_url.hostname)
        request_suffix = _tailnet_dns_suffix(request_url.hostname)
    except ValueError:
        return False
    return origin_suffix is not None and origin_suffix == request_suffix


class TailnetCORSMiddleware(CORSMiddleware):
    """Add same-tailnet HTTPS origins to the default CORS policy.

    ``CORSMiddleware.is_allowed_origin`` does not receive the request scope. A
    context variable carries the current request Host safely across concurrent
    async requests so the decision can compare both MagicDNS suffixes.
    """

    def __init__(self, app: ASGIApp, *, allow_same_tailnet: bool = False, **kwargs) -> None:
        super().__init__(app, **kwargs)
        self.allow_same_tailnet = allow_same_tailnet
        self._request_host: ContextVar[str] = ContextVar("tokdash_cors_request_host", default="")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.allow_same_tailnet:
            await super().__call__(scope, receive, send)
            return
        token = self._request_host.set(Headers(scope=scope).get("host", ""))
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._request_host.reset(token)

    def is_allowed_origin(self, origin: str) -> bool:
        return super().is_allowed_origin(origin) or (
            self.allow_same_tailnet
            and _same_tailnet_https_origin(origin, self._request_host.get())
        )


class AccessGateMiddleware:
    """Require the opt-in access token from every request that is not from this machine.

    Installed inside the CORS middleware on purpose: a CORS preflight never carries
    credentials, so it must be answered before this gate, and a 401 this gate returns
    goes back out through CORS so a dashboard on another admitted origin can read the
    ``access_token_required`` code instead of an opaque network error. The decision
    itself lives in :func:`_access_check`, which the write guard also calls.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        method, denial = await _access_check(scope, scope.get("path") or "/")
        if denial is not None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await denial(scope, receive, send)
            return
        await self.app({**scope, _ACCESS_SCOPE_KEY: method}, receive, send)


def _local_today() -> date:
    """Today in the machine's local timezone, matching the dashboard's date picker.

    The single clock for both halves of the window rule, so the stamp a key carries and
    the open/closed test that decides whether to stamp it can never disagree.
    """
    return datetime.now().astimezone().date()


def _usage_window_is_open(date_from: Optional[str], date_to: Optional[str]) -> bool:
    """True while the requested window can still gain usage.

    A period-only query ("today", "7", ...) is resolved against the clock on every
    compute, so it is always open. An explicit range stays open until its last day has
    passed. An unparseable date counts as open, so a bad value can only cost a
    recompute and never serves incomplete data.

    The comparison is on parsed dates, not on the strings: ``strptime`` accepts an
    unpadded ``2026-9-1``, which sorts after ``2026-10-01`` lexically and would keep a
    long-closed window recomputing every day.
    """
    if not date_to:
        return True
    try:
        end = datetime.strptime(date_to, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return True
    return end >= _local_today()


def _day_scoped_key(base: str) -> str:
    """Pin a key to the local day it was computed on."""
    return f"{base}_asof_{_local_today().isoformat()}"


def _window_cache_key(base: str, date_from: Optional[str], date_to: Optional[str]) -> str:
    """Pricing-aware cache key that also pins an OPEN window to its capture day.

    A day's usage is only complete once the day is over, and the response cache serves a
    stale entry with no upper bound on its age. The dashboard requests every quick range
    as an explicit date_from/date_to pair, so viewing "Today" on day D and clicking
    "Yesterday" on day D+1 build the same key: without this scope the second request is
    answered from the partial mid-day snapshot the first one left behind, and only the
    Refresh button (force_refresh) recomputes it.

    Stamping the capture day into open-window keys means a key WITHOUT the stamp can only
    have been filled after its window closed. Past ranges are therefore always complete,
    and stay cacheable indefinitely because their inputs no longer change.
    """
    if _usage_window_is_open(date_from, date_to):
        base = _day_scoped_key(base)
    return _pricing_cache_key(base)


# Keep only the latest signature per tool. A revision keeps large transcript
# inventories out of cache keys and logs, without retaining every old inventory.
_session_source_versions: dict[str, tuple[tuple, int]] = {}
_session_source_versions_lock = threading.Lock()
# These sources discover transcript trees; do not walk them in front of every
# response-cache hit. Small fixed database inventories remain checked live.
_SESSION_TREE_SOURCES = frozenset({
    "codex", "claude", "pi_agent", "omp", "kimi", "dsh", "reasonix",
    "grok", "workbuddy", "qwen_code", "openclaw", "qoder_cli", "cline",
    "antigravity_cli", "minimax",
})


def _session_source_revision(
    tool: str, *, force_refresh: bool = False, _startup_warm: bool = False
) -> int:
    if tool in _SESSION_TREE_SOURCES and _SIG_TTL > 0:
        inventory_key = f"session_source_inventory_{tool}"
        warm_event = _begin_startup_warm(inventory_key) if _startup_warm else None
        try:
            signature = get_cached_or_fetch(
                inventory_key,
                lambda: session_source_signature(tool),
                force_refresh=force_refresh,
                ttl=_SIG_TTL,
                _startup_warm=_startup_warm,
            )
        finally:
            if warm_event is not None:
                _finish_startup_warm(inventory_key, warm_event)
    else:
        signature = session_source_signature(tool)
    with _session_source_versions_lock:
        previous = _session_source_versions.get(tool)
        if previous is not None and (previous[0] is signature or previous[0] == signature):
            _session_source_versions[tool] = (signature, previous[1])
            return previous[1]
        revision = 1 if previous is None else previous[1] + 1
        _session_source_versions[tool] = (signature, revision)
        return revision


def _session_response_cache_key(
    tool: str,
    period: str,
    date_from: Optional[str],
    date_to: Optional[str],
    include_review_sessions: Optional[bool],
    *,
    force_refresh: bool = False,
    _startup_warm: bool = False,
) -> Optional[str]:
    tool = tool.strip().lower()
    try:
        revision = _session_source_revision(
            tool, force_refresh=force_refresh, _startup_warm=_startup_warm
        )
    except (OSError, sqlite3.Error):
        # Discovery can race a rotated/deleted file. Let the loader apply its
        # existing degradation rules, but never cache that response against an
        # incomplete inventory (nor let one unavailable tool abort warming).
        logger.warning("tokdash session signature unavailable tool=%s", tool, exc_info=True)
        return None
    return _window_cache_key(
        f"sessions_{tool}_{period}_{date_from}_{date_to}_{include_review_sessions}_source_{revision}",
        date_from,
        date_to,
    )


def _active_time_cache_key(
    period: str,
    date_from: Optional[str],
    date_to: Optional[str],
    include_review_sessions: Optional[bool],
) -> str:
    return _window_cache_key(
        f"active_time_{period}_{date_from}_{date_to}_{include_review_sessions}",
        date_from,
        date_to,
    )


def _active_time_payload(
    period: str,
    date_from: Optional[str],
    date_to: Optional[str],
    include_review_sessions: Optional[bool],
) -> Any:
    """What /api/active-time stores under its key — warmer and route alike.

    The route used to add ``range`` inside a closure no warmer could reach, so a
    warmed key held a payload one field short of the one a request builds. No
    caller reads that field on this endpoint today, which is precisely why the
    divergence would have sat there until one did.
    """
    data = get_active_time_data(
        period, date_from, date_to, include_review_sessions=include_review_sessions
    )
    if isinstance(data, dict):
        data["range"] = resolve_period(period, date_from, date_to)
    return data


def _habits_cache_key(
    period: str,
    date_from: Optional[str],
    date_to: Optional[str],
    include_review_sessions: Optional[bool],
) -> str:
    return _window_cache_key(
        f"habits_{period}_{date_from}_{date_to}_{include_review_sessions}",
        date_from,
        date_to,
    )


def _usage_cache_key(period: str, date_from: Optional[str], date_to: Optional[str]) -> str:
    return _window_cache_key(f"usage_{period}_{date_from}_{date_to}", date_from, date_to)


def _insights_cache_key(
    period: str,
    date_from: Optional[str],
    date_to: Optional[str],
    facets: Optional[str],
    include_project_names: bool,
) -> str:
    return _window_cache_key(
        f"insights_{period}_{date_from}_{date_to}_{facets}_{include_project_names}",
        date_from,
        date_to,
    )


def _warm_caches() -> None:
    """Best-effort background warm so the first user request hits hot caches.

    Populates the parser caches (coding_tools._entry_cache, openclaw._ENTRY_CACHE)
    and the API response cache for the dashboard's initial loads — the exact Overview
    date range, Stats, each Sessions tool panel, and the Report tab's three windows.
    The period-only Today usage key is intentionally not warmed: the dashboard never
    requests it, and computing both forms used to duplicate the largest startup
    aggregation.

    The Report tab's share is the expensive half and goes last. Measured on one
    machine with a year of history: ~5s for the week, ~5s for the month and ~15s
    for the year, so roughly 25s on top of a ~22s base warm. The year window is
    most of it, and it scales with history rather than with the window. That is
    background CPU, but it is not free — it holds the interpreter lock in slices,
    so foreground requests during the warm are slower than they would otherwise
    be. TOKDASH_WARM_ON_START=0 turns the whole warm off.

    A foreground request for the key currently being warmed may join that one fill;
    see ``get_cached_or_fetch``. This keeps the browser's first load from racing the
    warmer into a transient 503 without relaxing the normal backpressure policy.
    Disable with TOKDASH_WARM_ON_START=0.
    Failures are swallowed; warming must never crash `serve`.
    """
    # One clock for the whole list: read twice, a warm straddling local midnight
    # would build the Report keys for a different day than the Overview keys.
    day = _local_today()
    today = day.isoformat()
    # Composed by name, not by slicing _day_warm_targets(): the warm order is the order
    # the dashboard needs these in, and stats belongs second, immediately behind the
    # Overview usage key. Reordering the per-day targets must not silently demote it.
    def warmers():
        yield _usage_warm_target(today)
        yield (_window_cache_key("stats_None", None, None), lambda: compute_stats(None))
        # Discover inventories only after the Overview and Stats have warmed.
        yield from _session_warm_targets(today)
        yield (_day_scoped_key(ACTIVITY_INSIGHTS_CACHE_KEY), get_codex_activity_insights)
        # Last: the heaviest warm, and the Overview is the tab that opens first.
        yield from _report_warm_targets(day)

    _run_warmers(warmers())


def _day_warm_targets(day: str) -> list:
    """Every (key, fetch) pair the dashboard asks for with ``day`` as the whole range."""
    return [_usage_warm_target(day), *_session_warm_targets(day)]


def _usage_warm_target(day: str):
    """The Overview usage pair for ``day``.

    Mirror the dashboard exactly: its date picker sends an explicit date_from/date_to
    pair, not period=today. Building these through the same key helpers the routes use
    is what stops the warmer and the browser from drifting apart.
    """
    return (
        _usage_cache_key("today", day, day),
        lambda: compute_usage_with_comparison("today", day, day),
    )


def _session_warm_targets(day: str) -> list:
    """The per-tool Sessions pairs for ``day``, plus the cross-tool active time."""
    targets: list = []
    for tool in SESSION_TOOLS:
        try:
            cache_key = _session_response_cache_key(
                tool, "today", day, day, None, _startup_warm=True
            )
        except CacheBackpressureError:
            # A foreground fill or a busy pool must not abort the other warmers.
            logger.debug("tokdash inventory warm deferred tool=%s", tool)
            continue
        if cache_key is None:
            continue
        targets.append(
            (
                cache_key,
                lambda tool=tool: get_sessions_data(
                    tool, "today", day, day, include_review_sessions=None
                ),
            )
        )
    targets.append(
        (
            _active_time_cache_key("today", day, day, None),
            lambda: _active_time_payload("today", day, day, None),
        )
    )
    return targets


# The Report tab's facet request, verbatim (USAGE_REPORT_FACETS in index.html).
# The facet string is part of the cache key, so a set listed in a different order
# is a different key: the warm would fill one nobody asks for and the tab would
# still pay the cold scan.
REPORT_FACETS = "daily,streaks,firsts,hourly,weekday,tools,models,projects"


def _report_windows(day: date) -> list[tuple[str, str]]:
    """The Report tab's three calendar-aligned windows, all ending on ``day``.

    Mirrors ``usageReportWindows()`` in index.html, Monday week start included.
    Cheapest first, so the light windows are ready while the year is still going.

    ``day`` is the *server's* local date, because that is what the cache key is
    stamped with. A reader whose browser sits in a different timezone can ask for
    a window a day either side of these and miss the warm entirely. That is
    correct rather than unfortunate — their window really is a different window —
    and it costs them one cold load, not a wrong number.
    """
    return [
        ((day - timedelta(days=day.weekday())).isoformat(), day.isoformat()),
        (day.replace(day=1).isoformat(), day.isoformat()),
        (day.replace(month=1, day=1).isoformat(), day.isoformat()),
    ]


def _report_warm_targets(day: date, *, skip_single_day: bool = False) -> list:
    """The three requests the Report tab issues, for each of its three windows.

    All three periods, because the tab restores the reader's last one from
    localStorage and the server cannot know which that was.

    ``skip_single_day`` drops any window that has collapsed to ``day`` alone —
    the week on a Monday, the month on the 1st. Only the midnight warm passes it;
    see ``_warm_report_windows`` for why the hour is what makes the difference.

    The tab sends no ``period`` parameter, so each key carries the *route's*
    default — "today" for usage and active time, "year" for insights — rather
    than the period the reader picked. Building them through the same helpers
    the routes use is what keeps that subtlety from silently un-warming this.
    Active time is also pinned to include_review_sessions=true here, which is a
    different key from the Overview's, and is why browsing the Overview never
    warmed this tab.
    """
    targets: list = []
    for date_from, date_to in _report_windows(day):
        if skip_single_day and date_from == date_to:
            continue
        targets.append(
            (
                _usage_cache_key("today", date_from, date_to),
                lambda f=date_from, t=date_to: compute_usage_with_comparison("today", f, t),
            )
        )
        targets.append(
            (
                _insights_cache_key("year", date_from, date_to, REPORT_FACETS, True),
                lambda f=date_from, t=date_to: compute_insights(
                    "year", f, t, facets=REPORT_FACETS, include_project_names=True
                ),
            )
        )
        targets.append(
            (
                _active_time_cache_key("today", date_from, date_to, True),
                lambda f=date_from, t=date_to: _active_time_payload("today", f, t, True),
            )
        )
    return targets


def _run_warmers(warmers, *, join_seconds: Optional[float] = None) -> None:
    for key, fetch in warmers:
        warm_event = _begin_startup_warm(key, join_seconds)
        try:
            get_cached_or_fetch(key, fetch, _startup_warm=True)
        except Exception:
            pass
        finally:
            _finish_startup_warm(key, warm_event)


def _warm_previous_day() -> None:
    """Warm the day that just ended, shortly after the local date rolls over.

    Every open-window key goes cold at midnight, and the day that just closed is the
    one the Yesterday button asks for all day. Its numbers are final, so this is
    computed once and then served from cache for the rest of the day. Today is
    deliberately NOT warmed here: at 00:05 it holds almost nothing, and warming it
    would put a near-empty snapshot in front of the morning's first request.
    """
    yesterday = (_local_today() - timedelta(days=1)).isoformat()
    # A shorter join than the startup warm: this one runs while the server is live, so a
    # racing request pays the join before it learns anything. The two waits rarely stack
    # — a joiner that times out re-enters with _startup_waited=True and, while the warm
    # still holds the key lock, is refused immediately as same_key_inflight without ever
    # reaching _acquire_compute_slot; they compound only if the warm released that lock
    # inside the window having stored nothing, i.e. it raised. The join alone is reason
    # enough to shorten it: 10s-to-503 beats 30s-to-503 on a live server.
    _run_warmers(_day_warm_targets(yesterday), join_seconds=DAILY_WARM_JOIN_SECONDS)


def _warm_report_windows() -> None:
    """Warm the Report tab's windows for the day that just started.

    A partial exception to the rule above. These windows end today, so they are
    open and go cold at midnight like every other open key — but a week, month or
    year at 00:05 is *usually* almost entirely days that have already closed, so
    the snapshot is worth having rather than near-empty.

    Usually, not always. On a Monday the week window is today alone, on the 1st
    the month window is, and on 1 January all three are. There the rule above
    applies unchanged: warming it would put the near-empty snapshot the Overview
    refuses to cache in front of the morning's first request, and this tab has no
    auto-refresh, so stale-while-revalidate would show an empty week until the
    reader loaded it a second time. A single-day window is also cheap to compute
    cold (a second or two), so skipping it costs the reader nothing.

    The startup warm keeps them: it runs when someone started the server, not at
    a fixed hour, so there is no near-empty window to protect against.

    Kept separate from ``_warm_previous_day`` rather than folded into it: that
    one warms a closed day and this one warms open windows, and the two docstrings
    would otherwise have to argue with each other.
    """
    targets = _report_warm_targets(_local_today(), skip_single_day=True)
    _run_warmers(targets, join_seconds=DAILY_WARM_JOIN_SECONDS)


def _daily_warm_minute() -> int:
    """Minutes past local midnight for the daily warm, default 5.

    ``0`` is a legitimate setting (warm exactly at midnight), so this cannot use
    ``_positive_int_env``, which would silently turn it back into the default. A value
    outside a day falls back to the default rather than wrapping into an unrelated time.
    """
    minute = _non_negative_int_env("TOKDASH_DAILY_WARM_MINUTE", _DEFAULT_DAILY_WARM_MINUTE)
    return minute if minute < 24 * 60 else _DEFAULT_DAILY_WARM_MINUTE


def _seconds_until_daily_warm(now: Optional[datetime] = None) -> float:
    """Seconds until the next local warm time (default 00:05)."""
    current = now or datetime.now().astimezone()
    minute = _daily_warm_minute()
    target = current.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=minute)
    if target <= current:
        target += timedelta(days=1)
    return max(1.0, (target - current).total_seconds())


def _daily_warm_loop() -> None:
    while True:
        time.sleep(_seconds_until_daily_warm())
        try:
            _warm_previous_day()
        except Exception:  # pragma: no cover - a warm failure must never kill the loop
            logger.debug("tokdash daily warm failed", exc_info=True)
        try:
            _warm_report_windows()
        except Exception:  # pragma: no cover - and neither half may kill the other
            logger.debug("tokdash daily report warm failed", exc_info=True)


async def _warm_instance_identity() -> None:
    """Background identity warm-up, swallowing nothing it could do anything about.

    ``get_instance_id_async`` already never raises for any data-dir problem and answers
    ``None`` instead, so the only thing this has to absorb is a cancellation at shutdown,
    which is normal and must not become a traceback on stderr.
    """
    try:
        await get_instance_id_async()
    except asyncio.CancelledError:  # pragma: no cover - shutdown race
        raise
    except Exception:  # pragma: no cover - defensive, the accessor swallows OSError
        logger.warning("tokdash identity warm-up failed", exc_info=True)


@asynccontextmanager
async def _lifespan(app: "FastAPI"):
    # Fixture mode renders synthetic API payloads and must never start work against
    # real history in the background. Production behavior is unchanged unless the
    # explicit CLI switch set app.state.dev_fixture before uvicorn starts.
    if not _dev_fixture_mode(app) and os.environ.get("TOKDASH_WARM_ON_START", "1") != "0":
        threading.Thread(target=_warm_caches, name="tokdash-warm", daemon=True).start()
    if not _dev_fixture_mode(app) and os.environ.get("TOKDASH_DAILY_WARM", "1") != "0":
        threading.Thread(target=_daily_warm_loop, name="tokdash-daily-warm", daemon=True).start()
    # Warm the daemon identity alongside the other warm-ups, which is to say in the
    # background and never in front of the first request. Awaiting it here was a bug: it
    # made serving wait on the data directory, five seconds on a slow disk and forever on
    # a hung mount, with the process alive the whole time so a supervisor with
    # Restart=on-failure sees nothing wrong. Freeing the event loop is no help when there
    # is nothing yet for it to serve. The task is kept on the app so it cannot be
    # garbage-collected out from under itself, and cancelled on the way out so a daemon
    # shutting down in the first seconds of its life does not close the loop under it.
    app.state.identity_warm = asyncio.create_task(_warm_instance_identity())
    if not _dev_fixture_mode(app):
        # Boot-time reconciliation for the dashboard updater: an in-flight job whose
        # heartbeat went stale can never complete (its helper died with the outage or
        # the host rebooted), so it must not strand the UI in "Updating…" forever.
        # A fresh heartbeat means a live helper (e.g. a CLI update) and is left alone.
        try:
            from .onboard import update_jobs

            update_jobs.reconcile_boot()
        except Exception:
            pass
    try:
        yield
    finally:
        if not app.state.identity_warm.done():
            app.state.identity_warm.cancel()


# No Swagger UI or ReDoc pages. FastAPI loads both from cdn.jsdelivr.net (pinned to a
# major version only, no integrity check), and a script served on this origin can read
# the write token from /api/csrf-token like the dashboard does. /openapi.json stays: it
# is plain JSON with no third-party code, and API.md is the human-readable reference.
app = FastAPI(
    title="Tokdash",
    description="Local token & cost dashboard for AI coding tools",
    version=__version__,
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    contact={"name": "Jingbiao Mei"},
    license_info={"name": "MIT"},
    openapi_tags=[
        {"name": "Pricing", "description": "Pricing database endpoints"},
        {"name": "Usage", "description": "Token usage and cost endpoints"},
        {"name": "Quota", "description": "Quota tracking and polling endpoints"},
        {"name": "Sessions", "description": "Session explorer endpoints"},
        {"name": "System", "description": "Health, version, and system endpoints"},
        {"name": "Updater", "description": "Click-to-update and managed install endpoints"},
    ],
)
# follow_symlink=True: pipx/uv installs the packaged static assets as symlinks into
# the uv cache. Starlette defaults to follow_symlink=False, where lookup_path()
# realpath-resolves each request out of STATIC_DIR, fails the commonpath guard, and
# 404s every /static/** asset. Traversal ("..") is still rejected via abspath.
app.mount("/static", StaticFiles(directory=str(STATIC_DIR), follow_symlink=True), name="static")
app.add_middleware(NoCacheMiddleware)
# Added before CORS so it runs inside it; see AccessGateMiddleware for why that order.
app.add_middleware(AccessGateMiddleware)


# GUARDRAIL (issue #108): /health carries ``instance_id``, the value the dashboard uses
# to tell one daemon behind several URLs from two daemons. Do not widen this policy to
# make that field readable from a page that cannot read it. An unauthenticated
# Access-Control-Allow-Origin would hand any website a durable tracking identifier for
# this user. A route the browser is not allowed to read is shown as blocked instead.
cors_allow_origins = [o.strip() for o in os.environ.get("TOKDASH_ALLOW_ORIGINS", "").split(",") if o.strip()]
cors_allow_origin_regex = os.environ.get("TOKDASH_ALLOW_ORIGIN_REGEX", "").strip() or None
cors_allow_same_tailnet = not cors_allow_origins and cors_allow_origin_regex is None
if cors_allow_same_tailnet:
    cors_allow_origin_regex = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"

app.add_middleware(
    TailnetCORSMiddleware,
    allow_origins=cors_allow_origins,
    allow_origin_regex=cors_allow_origin_regex,
    allow_same_tailnet=cors_allow_same_tailnet,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(BasePathMiddleware, base_paths=SUPPORTED_BASE_PATHS)


# --- Local write protection (Phase 0a) -------------------------------------------
# The local API is unauthenticated, so every state-changing request must clear a gate
# before it reaches a handler: the server must be bound to loopback, the Host (and any
# Origin/Referer) must be a local page's, and a per-process token must match. This
# blocks CSRF from a page the user visits. Two forwards count as local, each because
# something else already authenticated the user: an `ssh -L` forward keeps a loopback
# Host (SSH is the auth layer), and a Tailscale Serve request from a signed-in tailnet
# user is local for its own https://<machine>.<tailnet>.ts.net page (the tailnet is the
# auth layer; see _tailnet_local_origin). It fails closed: an unknown bind is treated
# as non-loopback.
#
# The token is intentionally per-process. With uvicorn --workers, each worker has its own
# token; the dashboard fetches /api/csrf-token immediately before a write and browsers usually
# reuse the same HTTP connection for the following PUT/POST. A client that gets a 403 after a
# worker switch should fetch a new token and retry.
_CSRF_TOKEN = secrets.token_urlsafe(32)
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _is_loopback(addr: str) -> bool:
    addr = (addr or "").strip().lower()
    if addr == "localhost":
        return True
    # Strip brackets from IPv6 literals like "[::1]" before parsing.
    candidate = addr[1:-1] if addr.startswith("[") and addr.endswith("]") else addr
    try:
        # Parse as an IP so only the real 127.0.0.0/8 and ::1 loopback ranges match. A prefix
        # check like addr.startswith("127.") would wrongly accept "127.0.0.1.evil.com".
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _effective_bind() -> str:
    # serve() sets app.state before uvicorn.run; fall back to env, else "" (fail closed).
    return getattr(app.state, "bind", None) or os.environ.get("TOKDASH_HOST", "")


def _effective_port() -> int:
    port = getattr(app.state, "port", None)
    if port:
        return int(port)
    try:
        return int(os.environ.get("TOKDASH_PORT", "55423"))
    except ValueError:
        return 55423


def _host_allowlist(port: int) -> "set[str]":
    # The Host header carries no scheme, so this is netloc-only. The dashboard's own
    # requests always carry the explicit port (127.0.0.1:55423); a bare port-less Host is
    # legitimate ONLY when the server runs on :80 (Tokdash serves plain HTTP on loopback,
    # so :80 is the only implicit-port case). Adding bare forms unconditionally would let a
    # page served at http://localhost (:80) clear the gate (a real CSRF hole).
    allow: "set[str]" = set()
    for host in ("127.0.0.1", "localhost", "[::1]"):
        allow.add(f"{host}:{port}")
        if port == 80:
            allow.add(host)
    return allow


def _origin_allowlist(port: int) -> "set[str]":
    # Origin/Referer carry a scheme, so these are full origins and HTTP-only — comparing
    # netloc alone would accept https://localhost for an HTTP server on :80 (and vice
    # versa). Tokdash never serves TLS, so only http:// origins are same-origin.
    allow: "set[str]" = set()
    for host in ("127.0.0.1", "localhost", "[::1]"):
        allow.add(f"http://{host}:{port}")
        if port == 80:
            allow.add(f"http://{host}")
    return allow


# --- Tailscale Serve counts as local ---------------------------------------------
# A browser that reaches this loopback-bound daemon through Tailscale Serve gets the
# loopback page's write access. Three facts must hold together:
#   * Host is a MagicDNS machine name, <machine>.<tailnet>.ts.net[:port]. Only a local
#     process (already trusted) or tailscaled's Serve proxy can put one on a 127.0.0.1
#     socket, which is why the loopback bind stays mandatory: on 0.0.0.0 anyone on the
#     network could send this Host.
#   * tailscaled vouches for a signed-in tailnet user: Serve sets Tailscale-User-Login
#     and drops any copy the client sent. Funnel requests come from the public internet
#     and never carry it (Funnel also marks them Tailscale-Funnel-Request), and neither
#     do requests from tagged devices, so both stay read-only.
#   * Origin/Referer, when present, are exactly https://<that Host>. The same-tailnet
#     CORS grant for reads (TailnetCORSMiddleware) must not let another machine's
#     dashboard read this daemon's write token.
# TOKDASH_TAILNET_WRITES=0 turns this off and restores the loopback-only gate.
_TAILNET_LOGIN_HEADER = "tailscale-user-login"
_TAILNET_FUNNEL_HEADER = "tailscale-funnel-request"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _tailnet_writes_enabled() -> bool:
    return os.environ.get("TOKDASH_TAILNET_WRITES", "").strip().lower() not in {"0", "false", "no", "off"}


def _tailnet_local_origin(headers) -> Optional[str]:
    """The https origin this Tailscale Serve request is a local page of, or None."""
    if not _tailnet_writes_enabled():
        return None
    if not (headers.get(_TAILNET_LOGIN_HEADER) or "").strip():
        return None
    if headers.get(_TAILNET_FUNNEL_HEADER) is not None:
        return None
    host = (headers.get("host") or "").strip().lower()
    try:
        parts = urlsplit(f"//{host}")
        hostname = parts.hostname
        port = parts.port  # validates malformed and out-of-range ports
    except ValueError:
        return None
    if (
        not hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path
        or parts.query
        or parts.fragment
        or _tailnet_dns_suffix(hostname) is None
        or not all(_DNS_LABEL.fullmatch(label) for label in hostname.split("."))
    ):
        return None
    # Browsers leave the default port out of Origin, whatever the Host spelled.
    return f"https://{hostname}" if port in (None, 443) else f"https://{hostname}:{port}"


def _local_origin_allowlist(headers, port: int) -> Optional["set[str]"]:
    """The Origin/Referer values a local page sends, or None for a non-local Host.

    A loopback Host keeps the http loopback origins; a vouched-for Tailscale Serve Host
    admits only its own https origin.
    """
    host = (headers.get("host") or "").strip().lower()
    if host in _host_allowlist(port):
        return _origin_allowlist(port)
    tailnet_origin = _tailnet_local_origin(headers)
    return {tailnet_origin} if tailnet_origin else None


def _tailnet_page_request(headers) -> bool:
    """A loopback-bound daemon's own Tailscale Serve page, read or write (token aside)."""
    origin = _tailnet_local_origin(headers)
    return (
        origin is not None
        and _is_loopback(_effective_bind())
        and _origin_denied(headers, {origin}) is None
    )


def _origin_value(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        # urlsplit raises ValueError on malformed input (e.g. "http://[" — "Invalid IPv6
        # URL"). A bad Referer must fail CLOSED: return "" so it can't match the allowlist
        # and the gate yields 403, never a 500 bubbling out of the write guard (the gate's
        # "never 500 / fail-closed" invariant). Attacker-reachable on unauthenticated routes.
        return ""
    return f"{parts.scheme}://{parts.netloc}".strip().lower()


def _origin_denied(headers, origin_allow: "set[str]") -> Optional[str]:
    """Reject a cross-origin Origin (or, absent Origin, a cross-origin Referer).

    Scheme-aware: the value must match a full ``scheme://host[:port]`` in the allowlist.
    """
    origin = headers.get("origin")
    if origin and origin.strip().lower() not in origin_allow:
        return "Cross-origin request rejected."
    referer = headers.get("referer")
    if not origin and referer and _origin_value(referer) not in origin_allow:
        return "Cross-origin referer rejected."
    return None


def mutation_denied_reason(
    method: str, headers, *, bind: Optional[str] = None, port: Optional[int] = None
) -> Optional[str]:
    """Return why a state-changing request is denied, or None if allowed.

    Pure and dependency-free (takes a header mapping, not a Request) so it is
    unit-testable without an ASGI client.
    """
    if method.upper() not in _MUTATING_METHODS:
        return None
    bind = bind if bind is not None else _effective_bind()
    if not _is_loopback(bind):
        return "Tokdash is not bound to loopback; write endpoints are disabled. Bind 127.0.0.1 to make changes."
    port = port if port is not None else _effective_port()
    origin_allow = _local_origin_allowlist(headers, port)
    if origin_allow is None:
        return "Host header is not a recognized loopback or tailnet address."
    cross = _origin_denied(headers, origin_allow)
    if cross:
        return cross
    token = headers.get("x-tokdash-token", "")
    try:
        # compare_digest raises TypeError on non-ASCII str operands; a header decoded as
        # latin-1 can carry such bytes. Treat that as a normal mismatch (403), never a 500.
        ok = bool(token) and secrets.compare_digest(token, _CSRF_TOKEN)
    except TypeError:
        ok = False
    if not ok:
        return "Missing or invalid Tokdash write token."
    return None


# --- Dashboard self-update: the ONE remote-authorized exception (§5, proposed §15) ---
# Everything said above about local-only writes still holds for the entire API. The
# exception is exactly two paths — operator enrollment and update start — and it is
# granted only when an EXACT configured HTTPS origin matches Host (and Origin, when the
# browser sent one), plus an enrolled operator session with a per-session CSRF token on
# the update start itself. The browser can never supply shell text, executables, package
# names, indexes, or flags; it can only trigger the fixed self-update of the managed
# installation this server owns (eligibility is re-checked in the handler). Token
# issuance (/api/csrf-token) and every other write endpoint stay on the local gate
# (loopback, ssh -L, or a signed-in Tailscale Serve page).

_UPDATE_ENROLL_PATH = "/api/update/enroll"
_UPDATE_START_PATH = "/api/update/start"


def _request_route_path(request: Request) -> str:
    # Tailscale Serve --set-path strips the prefix before proxying, but a deployment
    # that forwards it intact must still match these exact routes.
    path = request.url.path or "/"
    base = _request_base_path(request)
    if base and path.startswith(base):
        path = path[len(base):] or "/"
    return path


def _update_remote_authorized(request: Request, *, require_session: bool) -> bool:
    """Remote authorization for the update endpoints; fails closed on any doubt.

    Prerequisite (not a detail): the server itself must be bound to loopback. The
    remote plane exists for a Tailscale-serve-proxy in front of a 127.0.0.1 bind, so
    the origin/session/CSRF machinery can assume a direct network attacker never
    reaches this socket. On a 0.0.0.0 bind there is no such assumption left to make,
    so the exception is denied outright — the plane is refused, not merely gated.
    """
    if not _is_loopback(_effective_bind()):
        return False
    try:
        from .onboard import update_auth
    except Exception:
        return False
    origin = update_auth.configured_origin()
    if not origin:
        return False
    if not update_auth.origin_matches(
        origin,
        host_header=request.headers.get("host") or "",
        origin_header=request.headers.get("origin"),
    ):
        return False
    if not require_session:
        return True
    token = request.cookies.get(update_auth.SESSION_COOKIE)
    if not update_auth.validate_session(token):
        return False
    if request.method.upper() in _MUTATING_METHODS:
        # A MISSING header is a mismatch, not a skipped check — pass "" so the
        # comparison fails closed.
        csrf = request.headers.get(update_auth.CSRF_HEADER.lower()) or ""
        if not update_auth.validate_session(token, csrf=csrf):
            return False
    return True


def _request_is_loopback_write(request: Request) -> bool:
    """Whether this request already satisfies the LOCAL write gate (no 403 reason)."""
    return mutation_denied_reason(request.method, request.headers) is None


# --- Opt-in access token for reads (TOKDASH_ACCESS_TOKEN / _FILE) ----------------
# Unset, nothing below does anything and every read is served as before. Set, a
# request must authenticate before it gets the page or any route unless it comes
# from this machine: the peer address is loopback AND the Host names a loopback
# address (or, for a LAN-IP bind, both are this machine's own address), and no
# forwarding header is present. Each part matters. A same-host reverse proxy (Caddy,
# nginx, cloudflared, Tailscale Serve, Funnel) also connects from 127.0.0.1, but the
# header-preserving recipes keep the external Host, most add X-Forwarded-For (which
# uvicorn also turns into the peer address), and a DNS-rebinding page carries its own
# Host. What stays exempt is a local process, an `ssh -L` forward, and Windows'
# localhost forwarding into WSL. A proxy that rewrites Host to loopback and sends no
# forwarding header cannot be told apart from a local client, and neither can a plain
# TCP forwarder on this machine (socat, netsh portproxy, a userspace-mode subnet
# router), which relays a Host the client chose. That is what
# TOKDASH_ACCESS_TOKEN_LOOPBACK=require is for: then nothing is exempt.
#
# The token authenticates READS. It is never consulted by the write gate, the write
# token endpoint, or the update plane: those keep their own rules, and passing this
# gate is required in addition to them, never instead of them.
_ACCESS_SESSION_PATHS = frozenset({"/api/access/login", "/api/access/logout"})
_ACCESS_SCOPE_KEY = "tokdash.access"
_ACCESS_UNSET = object()
_access_env_cache: "dict[tuple, Any]" = {}
_access_misconfig_logged = False
_ACCESS_BODY_LIMIT = 4096


def _access_config() -> "Optional[access_auth.AccessConfig]":
    """The gate's settings: what ``serve`` resolved, else the environment.

    Raises ``access_auth.AccessTokenError`` when a token is configured but unusable;
    callers fail closed on it.
    """
    configured = getattr(app.state, "access_config", _ACCESS_UNSET)
    if configured is not _ACCESS_UNSET:
        return configured
    key = tuple(
        os.environ.get(name)
        for name in (access_auth.TOKEN_ENV, access_auth.TOKEN_FILE_ENV, access_auth.LOOPBACK_ENV)
    )
    if key not in _access_env_cache:
        if len(_access_env_cache) > 16:
            _access_env_cache.clear()
        try:
            _access_env_cache[key] = access_auth.server_config()
        except access_auth.AccessTokenError as exc:
            _access_env_cache[key] = exc
    value = _access_env_cache[key]
    if isinstance(value, access_auth.AccessTokenError):
        raise value
    return value


def _strip_known_base_path(path: str) -> str:
    for base_path in SUPPORTED_BASE_PATHS:
        if path == base_path or path.startswith(base_path + "/"):
            return path[len(base_path):] or "/"
    return path


def _client_address(scope: Scope) -> str:
    client = scope.get("client")
    return str(client[0]) if client else ""


def _client_is_loopback(addr: str) -> bool:
    if _is_loopback(addr):
        return True
    try:
        mapped = ipaddress.ip_address(addr).ipv4_mapped  # ::ffff:127.0.0.1 on a dual-stack bind
    except (ValueError, AttributeError):
        return False
    return bool(mapped and mapped.is_loopback)


def _same_ip(a: str, b: str) -> bool:
    def norm(value: str):
        addr = ipaddress.ip_address(value.strip("[]"))
        mapped = getattr(addr, "ipv4_mapped", None)
        return mapped or addr

    try:
        return bool(a) and bool(b) and norm(a) == norm(b)
    except ValueError:
        return False


# Any of these means something relayed the request, so the peer is not the client.
_FORWARDING_HEADERS = (
    "forwarded", "x-forwarded-for", "x-real-ip", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-prefix",
)


def _request_from_this_machine(scope: Scope, headers) -> bool:
    """A client on this machine talking to it directly. See the section comment.

    Two shapes qualify. A loopback peer with a loopback Host (a local process, ``ssh -L``,
    WSL's localhost forwarding). And a peer whose address IS the address the connection
    arrived on, with that address as Host: `tokdash doctor`, `update` and `tui` probe a
    LAN-IP bind at that IP, and such a connection has this machine on both ends (TCP
    cannot complete a handshake from a spoofed source). A request carrying a forwarding
    header came through a proxy and never qualifies.
    """
    if any(headers.get(name) for name in _FORWARDING_HEADERS):
        return False
    peer = _client_address(scope)
    server = scope.get("server")
    local_addr = str(server[0]) if server else ""
    peer_is_loopback = _client_is_loopback(peer)
    peer_is_self = not peer_is_loopback and _same_ip(peer, local_addr)
    if not (peer_is_loopback or peer_is_self):
        return False
    host = (headers.get("host") or "").strip().lower()
    try:
        parts = urlsplit(f"//{host}")
        hostname = parts.hostname
        parts.port  # validates malformed and out-of-range ports
    except ValueError:
        return False
    if (
        not hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path
        or parts.query
        or parts.fragment
    ):
        return False
    return _is_loopback(hostname) or (peer_is_self and _same_ip(hostname, local_addr))


def _access_error(status: int, code: str, detail: str, *, headers: Optional[dict] = None) -> JSONResponse:
    out = {"Cache-Control": "no-store"}
    if status == 401:
        challenge = 'Bearer realm="tokdash"'
        if code == access_auth.ERROR_INVALID:
            challenge += ', error="invalid_token"'
        out["WWW-Authenticate"] = challenge
    out.update(headers or {})
    return JSONResponse({"error": code, "detail": detail}, status_code=status, headers=out)


def _access_rate_limited(retry_after: float) -> JSONResponse:
    return _access_error(
        429,
        access_auth.ERROR_RATE_LIMITED,
        "Too many wrong access tokens from this address. Wait and try again.",
        headers={"Retry-After": str(int(math.ceil(retry_after)))},
    )


def _access_misconfigured() -> JSONResponse:
    global _access_misconfig_logged
    if not _access_misconfig_logged:
        _access_misconfig_logged = True
        try:
            _access_config()
        except access_auth.AccessTokenError as exc:
            logger.error("tokdash access token is misconfigured, refusing remote requests: %s", exc)
    return _access_error(
        503,
        access_auth.ERROR_MISCONFIGURED,
        "This server's access token is misconfigured, so it is refusing requests. See its log.",
    )


def _access_required() -> JSONResponse:
    return _access_error(
        401,
        access_auth.ERROR_REQUIRED,
        "This Tokdash server requires an access token. Send it as 'Authorization: Bearer <token>', "
        "or sign in from the dashboard page.",
    )


def _login_page_response(scope: Scope) -> HTMLResponse:
    html, csp = render_login_page(_request_base_path(Request(scope)), _setup_language())
    return HTMLResponse(
        html,
        status_code=401,
        headers={
            **NO_CACHE_HEADERS,
            "Cache-Control": "no-store",
            "Content-Security-Policy": csp,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


async def _access_check(scope: Scope, path: str):
    """``(method, None)`` to let a request through, ``(None, response)`` to refuse it.

    ``method`` says why it passed: ``"off"`` (no token configured), ``"public"`` (the
    sign-in and sign-out routes), ``"local"`` (from this machine), ``"bearer"`` or
    ``"cookie"``. A wrong bearer token counts against the client's address and is
    answered only after a short pause; a cookie that fails its signature does not count,
    because a browser whose token was rotated would otherwise lock itself out.
    """
    try:
        cfg = _access_config()
    except access_auth.AccessTokenError:
        return None, _access_misconfigured()
    if cfg is None:
        return "off", None
    if path in _ACCESS_SESSION_PATHS:
        return "public", None
    headers = Headers(scope=scope)
    if cfg.loopback_exempt and _request_from_this_machine(scope, headers):
        return "local", None
    client = _client_address(scope) or "unknown"
    presented = access_auth.bearer_token(headers)
    if presented is not None:
        retry_after = access_auth.LIMITER.retry_after(client)
        if retry_after:
            return None, _access_rate_limited(retry_after)
        if access_auth.token_matches(presented, cfg.token):
            return "bearer", None
        access_auth.LIMITER.record(client)
        await asyncio.sleep(access_auth.FAILURE_DELAY_SECONDS)
        return None, _access_error(401, access_auth.ERROR_INVALID, "The access token was not accepted.")
    cookie = cookie_parser(headers.get("cookie") or "").get(access_auth.COOKIE_NAME)
    if cookie and access_auth.verify_cookie(cfg.token, cookie):
        return "cookie", None
    if path == "/" and scope.get("method") == "GET" and scope["type"] == "http":
        return None, _login_page_response(scope)
    return None, _access_required()


def _request_is_https(request: Request) -> bool:
    """Whether the browser reached us over HTTPS, so the session cookie can be Secure.

    Tokdash never terminates TLS itself; HTTPS here always means a proxy in front.
    uvicorn rewrites the scheme from X-Forwarded-Proto only for a proxy on 127.0.0.1,
    and a browser's Origin names the scheme it used. A client that lies only makes its
    own cookie stricter.
    """
    if request.url.scheme == "https":
        return True
    if (request.headers.get("origin") or "").strip().lower().startswith("https://"):
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def _access_gate_active() -> bool:
    try:
        return _access_config() is not None
    except access_auth.AccessTokenError:
        return True  # misconfigured: _access_check refuses, so let it


@app.middleware("http")
async def _write_guard(request: Request, call_next):
    method = request.method.upper()
    if method in _MUTATING_METHODS and _access_gate_active():
        # With no access token configured none of this runs and the gate below is
        # exactly what it was.
        route = _strip_known_base_path(_request_route_path(request))
        if method == "POST" and route in _ACCESS_SESSION_PATHS:
            # Signing in or out changes no configuration, and a browser outside this
            # machine has to be able to do it. The access gate owns both routes.
            return await call_next(request)
        # Outside this machine a write authenticates before the write gate weighs it,
        # so an unauthenticated caller gets the same 401 here as on every read. Passing
        # only means the gate below still decides; the token never grants a write.
        _, denial = await _access_check(request.scope, route)
        if denial is not None:
            return denial
    # Structured read queries and disposable derived-cache builds have the same
    # authority as their GET equivalents; they cannot modify user configuration.
    if method == 'POST' and _request_route_path(request) in {'/api/session-speeds', '/api/output-speed/ensure'}:
        return await call_next(request)
    if request.method.upper() in _MUTATING_METHODS and _dev_fixture_mode(request.app):
        return JSONResponse(
            {"detail": "Writes are disabled while a synthetic development fixture is active."},
            status_code=409,
        )
    if request.method.upper() in _MUTATING_METHODS:
        route = _request_route_path(request)
        if route == _UPDATE_ENROLL_PATH and _update_remote_authorized(request, require_session=False):
            return await call_next(request)
        if route == _UPDATE_START_PATH and _update_remote_authorized(request, require_session=True):
            return await call_next(request)
    reason = mutation_denied_reason(request.method, request.headers)
    if reason is not None:
        return JSONResponse({"detail": reason}, status_code=403)
    return await call_next(request)


_cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
_cache_guard = threading.Lock()  # protects _cache, _key_locks, _inflight_fills, _force_refresh_join_keys, and _cache_epoch
_key_locks: OrderedDict[str, threading.Lock] = OrderedDict()


class _InflightFill:
    """Completion of the fill holding a key's single-flight lock.

    ``stored`` distinguishes "the fill finished and cached a fresh value" from
    "the fill raised or timed out". Cache freshness alone cannot: a failed fill
    leaves a pre-existing fresh entry in place, and a joiner that trusted
    freshness would report that old value as recomputed.
    """

    __slots__ = ("done", "stored")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.stored = False


# Completion record for the fill holding a key's single-flight lock. The invariant
# is lock held ⇒ record present, so a forced refresh that loses the lock race can
# join the in-flight fill instead of answering from the stale body it replaces.
_inflight_fills: dict[str, _InflightFill] = {}
# Keys with a forced-refresh joiner parked on their fill. One waiter per key, like
# the startup-warm join: a parked join costs an AnyIO worker for up to
# _FORCE_REFRESH_JOIN_SECONDS, and an unbounded count of them could occupy the
# whole worker pool. Excess forced refreshes keep the stale/503 fallback.
_force_refresh_join_keys: set[str] = set()
_cache_epoch = 0
_pricing_sig_guard = threading.Lock()
_pricing_baseline_sig_cache: Optional[tuple[str, tuple[str, int, int]]] = None
_pricing_override_sig_cache: Optional[tuple[str, int, int, str]] = None
_quota_refresh_guard = threading.Lock()
_quota_last_refresh_monotonic = 0.0
_quota_prev_refresh_monotonic = 0.0
_QUOTA_REFRESH_COOLDOWN_SECONDS = 60.0


def _positive_int_env(name: str, default: int) -> int:
    """Read a positive integer env var, falling back on bad or empty values."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# Keep the default comfortably above the dashboard's 5-minute auto-refresh so a
# scheduled refresh does not always land on an expired key and compete for a cold
# parse slot. Operators can still lower it with TOKDASH_CACHE_TTL.
CACHE_TTL = _positive_int_env("TOKDASH_CACHE_TTL", 600)  # seconds
CACHE_MAX_ENTRIES = _positive_int_env("TOKDASH_CACHE_MAX_ENTRIES", 256)
STARTUP_WARM_JOIN_SECONDS = _positive_int_env("TOKDASH_STARTUP_WARM_JOIN_SECONDS", 30)
# The daily rollover warm runs on a live server, so its join budget is deliberately
# shorter than the startup one; see _warm_previous_day.
DAILY_WARM_JOIN_SECONDS = _positive_int_env("TOKDASH_DAILY_WARM_JOIN_SECONDS", 10)
_DEFAULT_DAILY_WARM_MINUTE = 5  # minutes past local midnight

# A startup warmer is the one safe exception to cold-miss fail-fast: the automatic
# browser load is asking for work that is already running on its behalf. Let at most
# one foreground request per key wait for that result so a tab storm still cannot
# occupy the AnyIO worker pool. All ordinary same-key misses retain the old 503 path.
_startup_warm_guard = threading.Lock()
_startup_warm_events: dict[str, tuple[threading.Event, float]] = {}
_startup_warm_waiters: set[str] = set()


class CacheBackpressureError(RuntimeError):
    """Raised when a cold cache fill would block request workers under load."""


@dataclass(frozen=True)
class CacheFetchResult:
    value: Any
    status: str
    age_seconds: Optional[float]

    @property
    def served_from_cache(self) -> bool:
        return self.status in {"hit", "stale"}


def _non_negative_int_env(name: str, default: int) -> int:
    """Read a non-negative integer env var. Unlike ``_positive_int_env`` an explicit
    ``0`` is honoured, so a knob whose whole point is "none" stays reachable."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _bounded_float_env(name: str, default: float, *, maximum: float) -> float:
    """Read a positive, FINITE float env var, clamped to ``maximum``.

    ``float("inf")`` parses, and an unbounded wait would park a worker thread for the
    life of the process — the exact failure the compute cap exists to prevent.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return min(default, maximum)
    try:
        value = float(raw)
    except ValueError:
        return min(default, maximum)
    if not math.isfinite(value) or value <= 0:
        return min(default, maximum)
    return min(value, maximum)


def _parse_cpu_max(path: Path) -> Optional[int]:
    """Whole CPUs from a cgroup v2 ``cpu.max``, or None when unlimited or unreadable."""
    try:
        fields = path.read_text(encoding="utf-8").split()
    except OSError:
        return None
    if not fields or fields[0] == "max":
        return None
    try:
        quota = int(fields[0])
        period = int(fields[1]) if len(fields) > 1 else 100000
    except ValueError:
        return None
    if quota <= 0 or period <= 0:
        return None
    return max(1, quota // period)


def _cgroup_v2_cpu_max_paths(root: Path, proc_self_cgroup: Path) -> list:
    """``cpu.max`` candidates from this process's own cgroup up to the root.

    A container's cgroup is normally namespaced, so the root IS its limit. A systemd
    unit with ``CPUQuota=`` is not: it sits in a sub-cgroup such as
    ``/system.slice/tokdash.service`` whose limit the root's ``cpu.max`` never shows —
    and ``tokdash setup`` installs exactly such a unit. Any ancestor can also cap the
    leaf, so every level between the two is a candidate.
    """
    paths = [root / "cpu.max"]
    try:
        lines = proc_self_cgroup.read_text(encoding="utf-8").splitlines()
    except OSError:
        return paths
    for line in lines:
        parts = line.split(":", 2)
        if len(parts) != 3 or parts[0] != "0":  # only the unified (v2) line
            continue
        relative = parts[2].strip().strip("/")
        if relative:
            current = root
            for segment in relative.split("/"):
                current = current / segment
                paths.append(current / "cpu.max")
        break
    return paths


def _parse_cfs_quota(directory: Path) -> Optional[int]:
    """Whole CPUs from a cgroup v1 cpu controller dir, or None when unlimited."""
    try:
        quota = int((directory / "cpu.cfs_quota_us").read_text(encoding="utf-8").strip())
        period = int((directory / "cpu.cfs_period_us").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if quota <= 0 or period <= 0:  # -1 means unlimited
        return None
    return max(1, quota // period)


def _cgroup_v1_cpu_dirs(base: Path, proc_self_cgroup: Path) -> list:
    """cpu controller dirs from the controller root down to this process's own cgroup.

    v1 has the same sub-cgroup shape as v2 — a systemd unit sits at
    ``/sys/fs/cgroup/cpu/system.slice/<unit>`` — so reading only the root misses
    exactly the ``CPUQuota=`` that the v2 walk was added to catch.
    """
    dirs = [base]
    try:
        lines = proc_self_cgroup.read_text(encoding="utf-8").splitlines()
    except OSError:
        return dirs
    for line in lines:
        parts = line.split(":", 2)
        if len(parts) != 3 or "cpu" not in parts[1].split(","):
            continue
        relative = parts[2].strip().strip("/")
        if relative:
            current = base
            for segment in relative.split("/"):
                current = current / segment
                dirs.append(current)
        break
    return dirs


def _cgroup_cpu_quota(
    root: Path = Path("/sys/fs/cgroup"),
    proc_self_cgroup: Path = Path("/proc/self/cgroup"),
    v1_dir: Optional[Path] = None,
) -> Optional[int]:
    """Whole CPUs a cgroup quota allows, or None when unlimited or unreadable.

    ``docker --cpus=2`` and systemd's ``CPUQuota=`` both set a CFS quota, not an
    affinity mask, so neither ``os.cpu_count()`` nor the affinity mask reflects them.
    The most restrictive level wins. Paths are parameters so this is testable without
    a container.
    """
    quotas = [
        quota
        for quota in (
            _parse_cpu_max(path)
            for path in _cgroup_v2_cpu_max_paths(root, proc_self_cgroup)
        )
        if quota is not None
    ]
    if quotas:
        return min(quotas)
    # cgroup v1 (legacy), which has the same sub-cgroup shape as v2.
    base = (root / "cpu") if v1_dir is None else v1_dir
    v1_quotas = [
        quota
        for quota in (
            _parse_cfs_quota(directory)
            for directory in _cgroup_v1_cpu_dirs(base, proc_self_cgroup)
        )
        if quota is not None
    ]
    return min(v1_quotas) if v1_quotas else None


def _available_cpus() -> int:
    """CPUs this process may actually use.

    ``os.cpu_count()`` reports the whole host, which is wrong in precisely the case
    this scaling protects: a small container on a big machine. Prefer the
    process-aware count (3.13+), then the scheduler affinity mask, and fold in a
    cgroup quota, which neither of those reflects.
    """
    count: Optional[int] = None
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if process_cpu_count is not None:  # Python 3.13+
        count = process_cpu_count()
    if count is None:
        try:
            count = len(os.sched_getaffinity(0))
        except AttributeError:  # not Linux
            count = None
    if count is None:
        count = os.cpu_count()
    quota = _cgroup_cpu_quota()
    if quota is not None:
        count = quota if count is None else min(count, quota)
    return max(1, count or 1)


def _default_compute_concurrency() -> int:
    """Heavy computes allowed at once, scaled to the machine and capped at 8.

    A flat 2 was safe while a cold key almost always had a stale value to serve
    meanwhile. It is not safe against a *cold* fan-out: the Sessions tab issues one
    request per tool, so a range change asks for far more distinct cold keys at once
    than the cap allows. Scaling lets a large host drain that fan-out quickly while a
    small VPS, Pi or CPU-limited container keeps the original ceiling.
    """
    return max(2, min(8, _available_cpus() // 2))


# Bound the number of *heavy* computes (full-history reparses) running at once.
# Without this, a burst of requests for distinct cache keys each grabs an AnyIO
# worker token and runs a multi-second parse; the pool saturates (so even cache
# hits and /health can't get a worker) and RSS balloons. Capping heavy work well
# below the worker pool keeps headroom for cheap requests.
# This is the app-side companion to the uvicorn backpressure knobs in cli.py.
_COMPUTE_CONCURRENCY = _positive_int_env(
    "TOKDASH_COMPUTE_CONCURRENCY", _default_compute_concurrency()
)
_compute_semaphore = threading.BoundedSemaphore(_COMPUTE_CONCURRENCY)

# How long a cold request may WAIT for a compute slot, and how many may wait at once.
# Refusing instantly made sense while a stale value was almost always available to
# serve instead. Once a closed window has to be computed to be correct, a Sessions
# fan-out is N distinct cold keys arriving together, and an instant refusal rejected
# every request past the cap while the slot it needed freed a second later — the
# browser retries only a few times, so panels failed outright. Waiting preserves the
# cap (parser stampede and RSS ceiling are unchanged) and lets the fan-out drain.
# The waiter cap keeps a pathological burst from parking the whole worker pool.
# Computing + parked threads are budgeted TOGETHER against AnyIO's default 40-thread
# pool (nothing in this tree raises that limiter; cli.py bounds connections, not
# threads). Deriving the waiter allowance from the concurrency means raising
# TOKDASH_COMPUTE_CONCURRENCY spends the same budget rather than pushing the total
# past the pool and starving /health and cache hits — the very failure the cap exists
# to prevent. A concurrency at or above the budget leaves no waiters, i.e. the old
# fail-fast behaviour, which is the safe end of the trade.
_COMPUTE_THREAD_BUDGET = _positive_int_env("TOKDASH_COMPUTE_THREAD_BUDGET", 32)


def _default_max_waiters(concurrency: int, budget: Optional[int] = None) -> int:
    """Requests allowed to park while ``concurrency`` are computing.

    The two share one thread budget, so raising the concurrency spends the waiter
    allowance rather than pushing the total past AnyIO's pool. At or above the budget
    this is 0 — the old fail-fast behaviour, which is the safe end of the trade.
    """
    ceiling = _COMPUTE_THREAD_BUDGET if budget is None else budget
    return max(0, ceiling - concurrency)


_COMPUTE_WAIT_SECONDS = _bounded_float_env(
    "TOKDASH_COMPUTE_WAIT_SECONDS", 15.0, maximum=120.0
)
_COMPUTE_MAX_WAITERS = _non_negative_int_env(
    "TOKDASH_COMPUTE_MAX_WAITERS", _default_max_waiters(_COMPUTE_CONCURRENCY)
)
_compute_waiters = 0
_compute_waiters_guard = threading.Lock()

# How long a forced refresh (the Refresh button) may wait for a fill already in
# flight for its key before falling back to the stale body. Bounded like the
# compute-slot wait: an unbounded join would park a request worker for the life
# of a wedged fill.
_FORCE_REFRESH_JOIN_SECONDS = _bounded_float_env(
    "TOKDASH_FORCE_REFRESH_JOIN_SECONDS", 60.0, maximum=300.0
)


def _acquire_compute_slot(*, wait: bool = True) -> Optional[threading.BoundedSemaphore]:
    """Take a heavy-compute slot, optionally waiting briefly for one to free up.

    ``wait=False`` keeps the old instant refusal for callers that have something else
    to serve (a stale value, or an opportunistic background refresh): those must never
    occupy a worker thread waiting when they can answer immediately.

    Returns the semaphore the slot was taken from, or None, and the caller releases
    exactly that one. Re-reading the module global at release time would hand the
    slot to whatever semaphore is bound by then: a refresh thread that outlives a
    rebinding (the tests swap in their own) then releases a slot it never took.
    """
    global _compute_waiters
    semaphore = _compute_semaphore
    if semaphore.acquire(blocking=False):
        return semaphore
    if not wait:
        return None
    with _compute_waiters_guard:
        if _compute_waiters >= _COMPUTE_MAX_WAITERS:
            return None
        _compute_waiters += 1
    try:
        return semaphore if semaphore.acquire(timeout=_COMPUTE_WAIT_SECONDS) else None
    finally:
        with _compute_waiters_guard:
            _compute_waiters -= 1


def _raise_backpressure(
    message: str,
    *,
    key: str,
    reason: str,
    had_stale: bool,
    warn: bool = True,
) -> None:
    log = logger.warning if warn else logger.debug
    log(
        "tokdash cache backpressure key=%s reason=%s had_stale=%s compute_concurrency=%s",
        key,
        reason,
        had_stale,
        _COMPUTE_CONCURRENCY,
    )
    raise CacheBackpressureError(message)


def _begin_startup_warm(
    key: str, join_seconds: Optional[float] = None
) -> threading.Event:
    """Register a warm fill one foreground request may join.

    The join budget is stored per entry: a warm that runs on a live server (the daily
    rollover) must not make a racing request wait the startup allowance on top of its
    own slot wait.
    """
    event = threading.Event()
    budget = STARTUP_WARM_JOIN_SECONDS if join_seconds is None else join_seconds
    with _startup_warm_guard:
        _startup_warm_events[key] = (event, budget)
        _startup_warm_waiters.discard(key)
    return event


def _finish_startup_warm(key: str, event: threading.Event) -> None:
    with _startup_warm_guard:
        entry = _startup_warm_events.get(key)
        if entry is not None and entry[0] is event:
            # Publish completion before removing the registry entry. Otherwise a
            # request arriving in the tiny pop-before-set window would see neither
            # a cached join target nor an unlocked cache key and emit a stray 503.
            event.set()
            _startup_warm_events.pop(key, None)
            _startup_warm_waiters.discard(key)
            return
    event.set()


def _claim_startup_warm_wait(key: str) -> tuple[threading.Event, float] | None:
    """Claim the right to join an in-flight warm, with that warm's join budget."""
    with _startup_warm_guard:
        entry = _startup_warm_events.get(key)
        if entry is None or key in _startup_warm_waiters:
            return None
        _startup_warm_waiters.add(key)
        return entry


def _release_startup_warm_wait(key: str, event: threading.Event) -> None:
    with _startup_warm_guard:
        entry = _startup_warm_events.get(key)
        if entry is not None and entry[0] is event:
            _startup_warm_waiters.discard(key)


def _response_cache_metadata(result: CacheFetchResult) -> Dict[str, Any]:
    return {
        "status": result.status,
        "served_from_cache": result.served_from_cache,
        "age_seconds": result.age_seconds,
    }


def _cached_route(
    route_name: str,
    cache_key: Optional[str],
    fetch_fn,
    *,
    force_refresh: bool = False,
    include_cache_metadata: bool = False,
) -> Any:
    started = time.monotonic()
    try:
        if cache_key is None:
            return fetch_fn()
        result = get_cached_or_fetch(
            cache_key,
            fetch_fn,
            force_refresh=force_refresh,
            return_metadata=include_cache_metadata,
        )
        if not include_cache_metadata:
            return result
        assert isinstance(result, CacheFetchResult)
        if not isinstance(result.value, dict):
            return result.value
        payload = dict(result.value)
        payload["response_cache"] = _response_cache_metadata(result)
        return payload
    finally:
        logger.debug(
            "tokdash route cache fetch route=%s key=%s duration_ms=%.1f",
            route_name,
            cache_key,
            (time.monotonic() - started) * 1000,
        )


def _try_key_lock(key: str) -> tuple[threading.Lock, bool]:
    """Return the key lock and acquire it atomically with registry lookup."""
    with _cache_guard:
        lock = _key_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _key_locks[key] = lock
        _key_locks.move_to_end(key)
        acquired = lock.acquire(blocking=False)
        if acquired:
            # Keep "lock held ⇒ completion record present": this is the same
            # critical section a losing caller reads the registry under, so it
            # can always find the fill to join.
            _inflight_fills[key] = _InflightFill()
        _prune_key_locks_locked(exclude=key)
        return lock, acquired


def _prune_key_locks_locked(*, exclude: Optional[str] = None) -> None:
    """Bound idle per-key locks while preserving every in-flight single flight."""
    if len(_key_locks) <= CACHE_MAX_ENTRIES:
        return
    for candidate, candidate_lock in list(_key_locks.items()):
        if len(_key_locks) <= CACHE_MAX_ENTRIES:
            break
        if candidate == exclude or candidate_lock.locked():
            continue
        _key_locks.pop(candidate, None)
        # An idle lock should have no record left, but pop defensively — set
        # first, so a hypothetical waiter wakes instead of hanging on a leak.
        fill = _inflight_fills.pop(candidate, None)
        if fill is not None:
            fill.done.set()


def _release_key_lock(key: str, lock: threading.Lock) -> None:
    with _cache_guard:
        # Publish completion and drop the record BEFORE releasing the mutex (the
        # set-then-pop ordering of _finish_startup_warm): a joiner either finds
        # the record and waits, or finds it gone because the fill is done — and
        # the fill's _cache_set_if_epoch ran before getting here, so its stored
        # flag is final.
        fill = _inflight_fills.pop(key, None)
        if fill is not None:
            fill.done.set()
        # Keep unlock and registry cleanup atomic with _try_key_lock(). If the
        # mutex were released first, another caller could acquire this lock
        # before we remove it, letting a later caller create a second lock for
        # the same key and run a duplicate fill.
        lock.release()
        # Failed/invalidated fills have no cached value and should leave no lock behind.
        if _key_locks.get(key) is lock and key not in _cache:
            _key_locks.pop(key, None)
        _prune_key_locks_locked()


def _cache_get(key: str) -> Optional[tuple[float, Any]]:
    with _cache_guard:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
        return hit


def _cache_epoch_value() -> int:
    with _cache_guard:
        return _cache_epoch


def _cache_set_if_epoch(key: str, value: Any, epoch: int) -> bool:
    with _cache_guard:
        if epoch != _cache_epoch:
            return False
        if isinstance(value, dict) and any(r.get("status") == "read_failure" for r in value.get("source_status", [])):
            return False
        _cache[key] = (datetime.now().timestamp(), value)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX_ENTRIES:
            _cache.popitem(last=False)
        # A forced refresh may be parked on this key's fill: this store is what
        # entitles that join to report the value as recomputed. Single-flight
        # means the recorded fill is the one this store belongs to.
        fill = _inflight_fills.get(key)
        if fill is not None:
            fill.stored = True
        _prune_key_locks_locked()
        return True


def _clear_cache() -> None:
    """Drop all cached responses (e.g. after the pricing DB is edited).

    Idle locks are cleared with their values. In-flight locks remain until their
    holder exits, and the generation counter prevents those older computes from
    repopulating stale values after this clear.
    """
    global _cache_epoch
    with _cache_guard:
        _cache_epoch += 1
        _cache.clear()
        for key, lock in list(_key_locks.items()):
            if not lock.locked():
                _key_locks.pop(key, None)


def _refresh_stale_in_background(
    key: str,
    fetch_fn,
    lock: threading.Lock,
    epoch: int,
    *,
    wait_for_slot: bool = False,
) -> None:
    """Recompute ``key`` off the request path. Owns ``lock`` and always releases it.

    ``wait_for_slot`` picks which failure is worse when the compute cap is full:

    - False (opportunistic stale-while-revalidate): give up instantly. A value was
      already handed to the caller and the next read schedules another attempt, so
      parking a thread buys nothing.
    - True (the compute-cap handoff below): the caller's own non-blocking acquire
      just failed, and it is returning stale with no compute in flight for this key.
      Refusing again would leave nothing recomputing it, so repeated Refresh clicks
      could never make progress. Waiting here costs a daemon thread, not a request
      worker. ``_acquire_compute_slot`` still enforces ``_COMPUTE_MAX_WAITERS``, so a
      burst cannot park an unbounded number of them — and where that cap is 0 this
      degrades back to an instant deferral rather than overrunning the thread budget.
    """
    slot = None
    try:
        slot = _acquire_compute_slot(wait=wait_for_slot)
        if slot is None:
            logger.debug("tokdash stale refresh deferred key=%s reason=compute_cap", key)
            return
        try:
            fresh = fetch_fn()
        except Exception:
            logger.warning("tokdash stale refresh failed key=%s", key, exc_info=True)
            return
        _cache_set_if_epoch(key, fresh, epoch)
    finally:
        if slot is not None:
            slot.release()
        _release_key_lock(key, lock)


def _schedule_stale_refresh(
    key: str,
    fetch_fn,
    lock: threading.Lock,
    epoch: int,
    *,
    wait_for_slot: bool = False,
) -> bool:
    """Hand ``lock`` to a daemon that recomputes ``key``.

    Returns True when the daemon owns the key lock from here on, False when the
    thread never started and the caller still has to release it. Never releases the
    lock itself: ``_release_key_lock`` raises on an already-unlocked mutex, so a
    single owner at every moment is what keeps the two exits from colliding.
    """
    try:
        threading.Thread(
            target=_refresh_stale_in_background,
            args=(key, fetch_fn, lock, epoch),
            kwargs={"wait_for_slot": wait_for_slot},
            name="tokdash-cache-refresh",
            daemon=True,
        ).start()
        return True
    except Exception:
        logger.warning("tokdash failed to start stale refresh key=%s", key, exc_info=True)
        return False


def get_cached_or_fetch(
    key: str,
    fetch_fn,
    *,
    force_refresh: bool = False,
    return_metadata: bool = False,
    ttl: Optional[float] = None,
    _startup_warm: bool = False,
    _startup_waited: bool = False,
) -> Any:
    """Cache with single-flight, stale-while-revalidate, and a heavy-compute cap.

    - Fresh hit (age < TTL): returned immediately with no locking or worker contention.
      ``force_refresh=True`` skips this fast path so manual refreshes recompute.
    - Stale hit: returned immediately. At most one daemon refreshes the key in the
      background, so no caller pays the recompute latency and parsers do not stampede.
    - Forced refresh losing the single-flight race: the fill in flight IS the
      recompute it asked for, so it joins that fill (bounded by
      TOKDASH_FORCE_REFRESH_JOIN_SECONDS, at most one waiter per key) and serves
      the fresh result. On timeout or fill failure it falls back to the stale
      value, or — for a cold key — the backpressure answer below. Non-forced
      reads never join.
    - Cold miss: one foreground request may join an active startup warm for this key.
      Otherwise, if this key or the global heavy-compute pool is already busy, fail
      fast with ``CacheBackpressureError`` so request workers do not pile up while
      blocked. A later request can retry once the in-flight fill finishes.
    - A global semaphore bounds how many heavy computes run at once across all keys.
    """
    def result(value: Any, status: str, age_seconds: Optional[float]) -> Any:
        cache_result = CacheFetchResult(value=value, status=status, age_seconds=age_seconds)
        return cache_result if return_metadata else value

    cache_ttl = CACHE_TTL if ttl is None else max(0.0, ttl)
    now = datetime.now().timestamp()
    hit = _cache_get(key)
    if hit is not None and now - hit[0] < cache_ttl and not force_refresh:
        return result(hit[1], "hit", now - hit[0])

    if hit is not None and not force_refresh:
        lock, acquired = _try_key_lock(key)
        if acquired:
            # A prior background holder may have refreshed between our first read and
            # acquiring the single-flight lock.
            latest = _cache_get(key)
            locked_now = datetime.now().timestamp()
            if latest is not None and locked_now - latest[0] < cache_ttl:
                _release_key_lock(key, lock)
                return result(latest[1], "hit", locked_now - latest[0])
            epoch = _cache_epoch_value()
            if not _schedule_stale_refresh(key, fetch_fn, lock, epoch):
                _release_key_lock(key, lock)
        return result(hit[1], "stale", now - hit[0])

    lock, acquired = _try_key_lock(key)
    if not acquired:
        # Another thread is already computing this key.
        if force_refresh:
            # The in-flight fill IS the recompute the Refresh button asked for:
            # wait for it (bounded) and serve its result, rather than answering
            # with the stale body it was clicked to replace. The record lookup
            # and the one-waiter claim run under _cache_guard, so lock-busy
            # implies the record is registered; an absent record means the fill
            # already finished. At most one joiner parks per key — the wait
            # holds an AnyIO worker for up to _FORCE_REFRESH_JOIN_SECONDS, and
            # an unbounded count of them could occupy the whole worker pool.
            with _cache_guard:
                fill = _inflight_fills.get(key)
                if fill is not None:
                    if key in _force_refresh_join_keys:
                        fill = None
                    else:
                        _force_refresh_join_keys.add(key)
            if fill is not None:
                try:
                    fill.done.wait(timeout=_FORCE_REFRESH_JOIN_SECONDS)
                finally:
                    with _cache_guard:
                        _force_refresh_join_keys.discard(key)
                # Only a fill that actually stored entitles the join to report
                # fresh data: a failed fill leaves any pre-existing fresh entry
                # in place, and freshness alone cannot tell the two apart.
                if fill.stored:
                    latest = _cache_get(key)
                    if latest is not None:
                        return result(latest[1], "recomputed", 0.0)
            else:
                # The fill finished between the lock failure and this lookup, or
                # another joiner already holds this key's waiter slot; either way
                # a strictly-newer entry is the remaining proof of a stored fill.
                # Anything else falls through, mislabeled at worst as stale for
                # one click — never fresh-when-failed.
                latest = _cache_get(key)
                if latest is not None and (hit is None or latest[0] > hit[0]):
                    return result(latest[1], "recomputed", 0.0)
            # Fill failed, timed out, or stored nothing provably fresh: fall
            # through to the ordinary answers. Join at most once — no
            # re-entering after this.
        if hit is not None:
            # Age against NOW, not the entry-time read: a forced refresh reaching
            # here has already spent up to _FORCE_REFRESH_JOIN_SECONDS waiting.
            return result(hit[1], "stale", datetime.now().timestamp() - hit[0])  # serve cached rather than stampede the parser
        if not force_refresh and not _startup_warm and not _startup_waited:
            claimed = _claim_startup_warm_wait(key)
            if claimed is not None:
                warm_event, join_seconds = claimed
                try:
                    warm_event.wait(timeout=join_seconds)
                finally:
                    _release_startup_warm_wait(key, warm_event)
                # The warmer may have completed successfully, failed, or timed out.
                # Re-enter once: a success is now a hit, a failure can be computed by
                # this request, and a timeout retains the ordinary fail-fast behavior.
                return get_cached_or_fetch(
                    key,
                    fetch_fn,
                    force_refresh=force_refresh,
                    return_metadata=return_metadata,
                    ttl=ttl,
                    _startup_waited=True,
                )
        _raise_backpressure(
            f"Cache fill already in progress for {key}",
            key=key,
            reason="same_key_inflight",
            had_stale=False,
            warn=not _startup_warm,
        )
    handed_off = False
    try:
        # Re-check under the lock: a prior holder may have just stored a fresh value.
        latest = _cache_get(key)
        locked_now = datetime.now().timestamp()
        if latest is not None and locked_now - latest[0] < cache_ttl and not force_refresh:
            return result(latest[1], "hit", locked_now - latest[0])
        epoch = _cache_epoch_value()
        # A stale value beats waiting, so only a cold key with nothing to show parks
        # for a slot. This is what keeps a Sessions fan-out from failing wholesale.
        #
        # NOTE: this waits while still holding the per-key lock, so the window in which
        # a second request for the SAME key is refused as same_key_inflight grows from
        # "the compute" to "the compute plus up to _COMPUTE_WAIT_SECONDS". That is
        # deliberate. A fan-out is distinct keys, so it never collides here; the cost
        # falls on a repeat of one key, where the caller has nothing to be given anyway
        # and a 503 is the honest answer. Releasing the lock to wait would instead let
        # several threads compute the same cold key, which is what single-flight exists
        # to prevent.
        slot = _acquire_compute_slot(wait=latest is None)
        if slot is None:
            if latest is not None:
                # Return the cached value now — a caller holding a value must never
                # park a request worker for a slot — but hand this key's single-flight
                # lock to a background recompute first. Returning bare left NOTHING
                # computing this key and nothing scheduled, so `refresh=1` could be
                # clicked forever and only ever get the same body back. The daemon does
                # the waiting the request refuses to do.
                #
                # This widens the same_key_inflight window the NOTE above weighs, but
                # not for anyone: reaching here requires a cached value, and every
                # concurrent plain read for such a key is served that value off the
                # failed _try_key_lock rather than refused, while a concurrent forced
                # refresh joins this daemon's fill. Only a cold key 503s there, and a
                # cold key cannot reach this branch.
                handed_off = _schedule_stale_refresh(
                    key, fetch_fn, lock, epoch, wait_for_slot=True
                )
                return result(latest[1], "stale", locked_now - latest[0])
            _raise_backpressure(
                "Too many cold requests; retry shortly",
                key=key,
                reason="compute_cap",
                had_stale=False,
                warn=not _startup_warm,
            )
        try:
            fresh = fetch_fn()
        finally:
            slot.release()
        _cache_set_if_epoch(key, fresh, epoch)
        return result(fresh, "recomputed", 0.0)
    finally:
        if not handed_off:
            _release_key_lock(key, lock)


def _format_pricing_db(data: Dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _validate_pricing_db(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="pricing_db.json must be a JSON object")
    if not isinstance(data.get("models"), dict):
        raise HTTPException(status_code=400, detail="pricing_db.json must include a models object")
    aliases = data.get("aliases")
    if aliases is not None and not isinstance(aliases, dict):
        raise HTTPException(status_code=400, detail="pricing_db.json aliases must be an object")
    return data


def _pricing_override_path() -> Path:
    # User edits persist under the data dir (TOKDASH_DATA_DIR), NOT in the packaged file, so
    # they survive `tokdash update` (pip/pipx reinstall) and don't 500 on a read-only install.
    from .onboard import paths

    return paths.pricing_db_override_path()


def _read_pricing_override() -> Optional[Dict[str, Any]]:
    """The user override dict if present AND a valid pricing object, else None.

    None (not {}) means "no usable override" so callers fall back to the baseline rather
    than treating a missing/corrupt override as an empty pricing DB.
    """
    try:
        data = json.loads(_pricing_override_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(data, dict) and isinstance(data.get("models"), dict):
        return data
    return None


def _baseline_version() -> Optional[str]:
    """The packaged baseline's ``version`` string (best-effort, never raises).

    A saved override FULLY REPLACES the baseline, which means it also freezes future bundled
    pricing updates until the user deletes it. Surfacing the baseline version alongside the
    override lets the editor make that trade-off explicit (e.g. "your override was forked from
    baseline vX; the shipped baseline is now vY — delete the override to pick up updates").
    """
    try:
        base = json.loads(PRICING_DB_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    version = base.get("version") if isinstance(base, dict) else None
    return version if isinstance(version, str) else None


def _baseline_pricing_db() -> tuple[Dict[str, Any], str]:
    """The packaged baseline pricing DB. Raises 404/500 only on a broken baseline."""
    try:
        base = _validate_pricing_db(json.loads(PRICING_DB_PATH.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="pricing_db.json not found")
    except JSONDecodeError as e:
        raise HTTPException(status_code=500, detail=f"pricing_db.json is invalid JSON: {e.msg}")
    return base, "baseline"


def _effective_pricing_db() -> tuple[Dict[str, Any], str]:
    """The effective pricing DB and its source: the override (authoritative full replacement)
    when present/valid, else the packaged baseline. Raises 404/500 only on a broken baseline."""
    override = _read_pricing_override()
    if override is not None:
        return override, "override"
    return _baseline_pricing_db()


def _clear_pricing_signature_cache() -> None:
    """Forget pricing-file signatures after an in-process pricing write."""
    global _pricing_baseline_sig_cache, _pricing_override_sig_cache
    with _pricing_sig_guard:
        _pricing_baseline_sig_cache = None
        _pricing_override_sig_cache = None


def _baseline_pricing_signature() -> tuple[str, int, int]:
    """Stable packaged pricing signature for response-cache keys.

    The packaged baseline is not expected to mutate while a process is running. Cache its
    stat result so hot cached API routes do not hit the filesystem on every request. Tests
    that monkeypatch ``PRICING_DB_PATH`` still force a recompute because the path changes.
    """
    global _pricing_baseline_sig_cache
    path = str(PRICING_DB_PATH)
    with _pricing_sig_guard:
        cached = _pricing_baseline_sig_cache
        if cached is not None and cached[0] == path:
            return cached[1]

    try:
        st = PRICING_DB_PATH.stat()
        sig = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (path, 0, 0)

    with _pricing_sig_guard:
        _pricing_baseline_sig_cache = (path, sig)
    return sig


def _override_pricing_signature(override: Path) -> tuple[str, int, int, str]:
    """User override signature for response-cache keys.

    We stat on every pricing-aware route so manual edits or sibling worker writes are noticed,
    but read/hash the override only when its ``(path, mtime_ns, size)`` changes. This keeps the
    hot path cheap while still busting stale cost responses after out-of-band edits.
    """
    global _pricing_override_sig_cache
    path = str(override)
    try:
        st = override.stat()
    except OSError:
        sig = (path, 0, 0, "")
        with _pricing_sig_guard:
            _pricing_override_sig_cache = sig
        return sig

    with _pricing_sig_guard:
        cached = _pricing_override_sig_cache
        if cached is not None and cached[:3] == (path, st.st_mtime_ns, st.st_size):
            return cached

    try:
        raw = override.read_bytes()
        digest = hashlib.blake2b(raw, digest_size=16).hexdigest()
    except OSError:
        sig = (path, 0, 0, "")
    else:
        sig = (path, st.st_mtime_ns, st.st_size, digest)

    with _pricing_sig_guard:
        _pricing_override_sig_cache = sig
    return sig


def _pricing_cache_key(base: str) -> str:
    """Cache key suffix for routes whose response includes pricing-derived costs.

    ``PUT /api/pricing-db`` clears this process's response cache, but a pricing override can
    also change outside that handler: manual edit while serving, or another uvicorn worker
    handling the write. Include the effective pricing files in the key so those routes miss
    stale API responses without relying on cross-process cache invalidation.
    """
    override = _pricing_override_path()
    sig = [_baseline_pricing_signature(), _override_pricing_signature(override)]
    encoded = json.dumps(sig, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.blake2b(encoded.encode("utf-8"), digest_size=12).hexdigest()
    return f"{base}_pricing_{digest}"


@app.get("/api/pricing-db", tags=["Pricing"])
def get_pricing_db() -> Dict[str, Any]:
    """Get the current pricing database snapshot."""
    if _dev_fixture_mode() == "dense":
        # The packaged baseline is part of the install, not user data, so the
        # editor still renders. The override under the data dir is neither read
        # nor disclosed -- its path alone identifies the real user.
        baseline, _ = _baseline_pricing_db()
        return {
            "path": "<dev-fixture: pricing overrides are not read or written>",
            "baseline_path": str(PRICING_DB_PATH),
            "baseline_version": _baseline_version(),
            "source": "dev-fixture",
            "data": baseline,
            "text": _format_pricing_db(baseline),
        }
    data, source = _effective_pricing_db()
    # `path` is where edits PERSIST (the override under the data dir); baseline is read-only.
    # `baseline_version` is the shipped baseline's version even when an override is in effect,
    # so the editor can warn when an override has drifted behind newer bundled pricing.
    return {
        "path": str(_pricing_override_path()),
        "baseline_path": str(PRICING_DB_PATH),
        "baseline_version": _baseline_version(),
        "source": source,
        "data": data,
        "text": _format_pricing_db(data),
    }


@app.put("/api/pricing-db", tags=["Pricing"])
def update_pricing_db(payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if "text" in payload:
            data = json.loads(str(payload["text"]))
        else:
            data = payload.get("data")
    except JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e.msg}")

    data = _validate_pricing_db(data)
    formatted = _format_pricing_db(data)
    # Write to the data-dir override (user-writable, survives `tokdash update`), NOT the
    # packaged file. The override fully replaces the baseline (WYSIWYG editor semantics).
    override = _pricing_override_path()
    tmp_path = override.with_suffix(override.suffix + ".tmp")
    try:
        override.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(formatted, encoding="utf-8")
        tmp_path.replace(override)
    except OSError as e:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise HTTPException(status_code=500, detail=f"Failed to write {override}: {e}")

    reload_pricing_db()
    _clear_pricing_signature_cache()
    _clear_cache()
    return {"path": str(override), "baseline_path": str(PRICING_DB_PATH),
            "baseline_version": _baseline_version(), "source": "override", "data": data, "text": formatted}


@app.get("/api/usage", tags=["Usage"])
def get_usage(
    period: str = "today",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Get aggregated token usage and cost."""
    _validate_date_params(date_from, date_to)
    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_usage

        return dense_usage(
            resolve_period(period, date_from, date_to), seed=_dev_fixture_seed()
        )
    try:
        cache_key = _usage_cache_key(period, date_from, date_to)
        return _cached_route(
            "/api/usage",
            cache_key,
            lambda: compute_usage_with_comparison(period, date_from, date_to),
            force_refresh=refresh,
            include_cache_metadata=True,
        )
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/openclaw", tags=["Usage"])
def get_openclaw(period: str = "today") -> Dict[str, Any]:
    """Get OpenClaw model breakdown."""
    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_openclaw

        return dense_openclaw(resolve_period(period), seed=_dev_fixture_seed())

    def fetch():
        data = get_openclaw_data(period)
        data["period"] = period
        data["range"] = resolve_period(period)
        data["timestamp"] = datetime.now().isoformat()
        return data

    try:
        return _cached_route("/api/openclaw", _window_cache_key(f"openclaw_{period}", None, None), fetch)
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/tools", tags=["Usage"])
def get_tools(period: str = "today") -> Dict[str, Any]:
    """Coding tools usage (local parsers)."""

    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_tools

        return dense_tools(resolve_period(period), seed=_dev_fixture_seed())

    try:
        def fetch():
            data = get_tools_data(period)
            data["period"] = period
            data["range"] = resolve_period(period)
            data["timestamp"] = datetime.now().isoformat()
            return data

        return _cached_route("/api/tools", _window_cache_key(f"tools_{period}", None, None), fetch)
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/quota", tags=["Quota"])
def get_quota() -> Dict[str, Any]:
    """Subscription quota state from local files and stored snapshots.

    M1 is intentionally local-only: this route never performs provider network I/O.
    """

    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_quota

        return dense_quota(seed=_dev_fixture_seed())
    try:
        from .sources.quota import quota_state

        return _cached_route("/api/quota", "quota_state", quota_state)
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/quota/history", tags=["Quota"])
def get_quota_history(
    providers: Optional[str] = None,
    granularity: str = "hour",
    start: Optional[int] = None,
    end: Optional[int] = None,
    max_points: Optional[int] = 300,
) -> Dict[str, Any]:
    """Get quota utilization and consumption history."""
    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_quota_history

        return dense_quota_history(granularity, seed=_dev_fixture_seed())
    try:
        from .sources.quota.config import network_enabled
        from .usage_store import UsageEntryStore

        provider_list = [p.strip() for p in (providers or "").split(",") if p.strip()]
        # When Codex API polling is enabled, the API is the sole oracle for Codex consumption:
        # exclude codex_session rows (stale cached snapshots) so they can't contaminate the
        # chart. See `quota_history`'s `network_only_providers` param.
        network_only_providers = {"codex"} if network_enabled("codex_api") else set()
        return UsageEntryStore().quota_history(
            providers=provider_list or None,
            granularity=granularity,
            start=start,
            end=end,
            max_points=max_points,
            network_only_providers=network_only_providers,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _try_begin_quota_refresh() -> float:
    """Atomically check the refresh cooldown and, if clear, reserve the slot.

    Returns the remaining cooldown seconds: ``> 0`` means blocked (caller should 429);
    ``0.0`` means the slot was reserved under the lock and the caller may proceed. Doing
    the check and the record in one critical section closes the check-then-act race where
    two concurrent refreshes could both pass a separate read-only check before either
    recorded, doubling the provider calls.
    """
    global _quota_last_refresh_monotonic, _quota_prev_refresh_monotonic
    with _quota_refresh_guard:
        now = time.monotonic()
        remaining = _QUOTA_REFRESH_COOLDOWN_SECONDS - (now - _quota_last_refresh_monotonic)
        if remaining > 0:
            return remaining
        _quota_prev_refresh_monotonic = _quota_last_refresh_monotonic
        _quota_last_refresh_monotonic = now
        return 0.0


def _abort_quota_refresh() -> None:
    """Roll back a reservation made by :func:`_try_begin_quota_refresh`.

    Called when the refresh fails after reserving the slot, so an error response does not
    burn the user's cooldown window. Safe because only one caller can hold the reservation
    per window (concurrent attempts 429 until it is released or expires), so restoring the
    previous mark exactly restores the pre-reservation state.
    """
    global _quota_last_refresh_monotonic
    with _quota_refresh_guard:
        _quota_last_refresh_monotonic = _quota_prev_refresh_monotonic


@app.post("/api/quota/consent", tags=["Quota"])
def set_quota_consent(payload: Dict[str, Any]) -> Dict[str, Any]:
    from .sources.quota.config import set_quota_consent as _set_quota_consent

    consent = _set_quota_consent(payload or {})
    _clear_cache()
    return {"consent": consent}


@app.post("/api/quota/settings", tags=["Quota"])
def set_quota_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Persist the quota master switch and poll interval (write-gated).

    Body: ``{"enabled": bool, "poll_interval_minutes": 15|30|60|120}`` (either optional).
    """
    from .sources.quota import config as quota_config

    payload = payload or {}
    if "enabled" in payload:
        quota_config.set_quota_enabled(bool(payload["enabled"]))
    if "poll_interval_minutes" in payload:
        try:
            quota_config.set_poll_interval_minutes(int(payload["poll_interval_minutes"]))
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail=f"poll_interval_minutes must be one of {list(quota_config.POLL_INTERVAL_CHOICES)}",
            )
    _clear_cache()
    interval_seconds, interval_source = quota_config.effective_poll_interval()
    return {
        "enabled": quota_config.quota_tracking_enabled(),
        "config_enabled": quota_config.quota_config_enabled(),
        "poll_interval_minutes": quota_config.read_poll_interval_minutes()
        or quota_config.DEFAULT_POLL_INTERVAL_MINUTES,
        "interval": interval_seconds,
        "interval_source": interval_source,
    }


# Read-only poll (no quota consumed): providers' usage endpoints are read-only, so this is
# intentionally GET, not POST, so it works over Tailscale/WSL/any forward while genuine
# config-write endpoints stay loopback-guarded.
@app.get("/api/quota/refresh", tags=["Quota"])
def refresh_quota() -> Dict[str, Any]:
    """Run an immediate quota poll."""
    if _dev_fixture_mode() == "dense":
        return {
            "snapshots": 14,
            "inserted": 0,
            "fixture": "dense",
            "seed": _dev_fixture_seed(),
        }
    from .sources.quota import config as quota_config

    if not quota_config.quota_tracking_enabled():
        raise HTTPException(status_code=409, detail="Quota tracking is disabled; enable it to refresh.")
    # Atomically reserves the slot if the cooldown is clear (single critical section), so
    # two concurrent refreshes can't both pass and double the provider calls.
    remaining = _try_begin_quota_refresh()
    if remaining > 0:
        raise HTTPException(status_code=429, detail=f"Quota refresh cooldown active for {int(remaining)}s")
    from .sources.quota import collect_enabled_snapshots, remember_current_snapshots
    from .usage_store import UsageEntryStore, persistent_usage_db_enabled

    try:
        store = UsageEntryStore() if persistent_usage_db_enabled() else None
        snapshots = collect_enabled_snapshots(include_network=True, store=store)
        remember_current_snapshots(snapshots)
        inserted = store.insert_quota_snapshots(snapshots) if store is not None else 0
    except UsageDatabaseSchemaTooNewError as e:
        # Release the reservation first (same reason as below), then convert. A bare
        # `raise` reaches FastAPI as a generic 500 whose body is "Internal Server
        # Error", so the dashboard renders "HTTP 500" and the remediation this error
        # exists to carry is lost on exactly the route a user hits when retrying.
        _abort_quota_refresh()
        raise HTTPException(status_code=500, detail=str(e))
    except Exception:
        # A failed refresh must not burn the cooldown slot: release the reservation so
        # the user can retry immediately instead of being locked out for 60 s by a 500.
        _abort_quota_refresh()
        raise
    _clear_cache()
    return {"snapshots": len(snapshots), "inserted": inserted}


@app.get("/api/codex/sessions", tags=["Sessions"])
def get_codex_sessions(
    period: str = "today",
    include_review_sessions: Optional[bool] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """List Codex sessions."""
    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_sessions

        return dense_sessions(
            "codex", include_review_sessions, seed=_dev_fixture_seed()
        )
    try:
        cache_key = _session_response_cache_key(
            "codex", period, None, None, include_review_sessions, force_refresh=refresh
        )
        return _cached_route(
            "/api/codex/sessions",
            cache_key,
            lambda: get_codex_sessions_data(period, include_review_sessions=include_review_sessions),
            force_refresh=refresh,
        )
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/codex/session", tags=["Sessions"])
def get_codex_session(session_id: str) -> Dict[str, Any]:
    """Get a single Codex session."""
    try:
        if _dev_fixture_mode() == "dense":
            from .dev_fixtures import dense_session_detail

            return dense_session_detail(
                "codex", session_id, seed=_dev_fixture_seed()
            )
        return get_codex_session_detail(session_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/sessions", tags=["Sessions"])
def get_sessions(
    tool: str,
    period: str = "today",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_review_sessions: Optional[bool] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """List sessions for a tool."""
    _validate_date_params(date_from, date_to)
    try:
        if _dev_fixture_mode() == "dense":
            from .dev_fixtures import dense_sessions

            return dense_sessions(
                tool, include_review_sessions, seed=_dev_fixture_seed()
            )
        cache_key = _session_response_cache_key(
            tool,
            period,
            date_from,
            date_to,
            include_review_sessions,
            force_refresh=refresh,
        )
        return _cached_route(
            "/api/sessions",
            cache_key,
            lambda: get_sessions_data(
                tool,
                period,
                date_from,
                date_to,
                include_review_sessions=include_review_sessions,
            ),
            force_refresh=refresh,
        )
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/active-time", tags=["Sessions"])
def get_active_time(
    period: str = "today",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_review_sessions: Optional[bool] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Cross-tool active time for the Overview KPI.

    Kept off /api/usage so the Overview's first paint still costs one request:
    this one reads every session tool, so the card fills in when it lands.
    ``refresh`` bypasses the response cache, as /api/usage does, so the dashboard's
    Refresh button can clear a stale figure or one missing a tool that failed.
    """
    _validate_date_params(date_from, date_to)
    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_active_time

        return dense_active_time(
            resolve_period(period, date_from, date_to),
            include_review_sessions,
            seed=_dev_fixture_seed(),
        )

    try:
        cache_key = _active_time_cache_key(period, date_from, date_to, include_review_sessions)
        return _cached_route(
            "/api/active-time",
            cache_key,
            lambda: _active_time_payload(period, date_from, date_to, include_review_sessions),
            force_refresh=refresh,
            # The Report tab decides whether to re-read from these. Without it the
            # decision rode on /api/usage alone — the one of the three that is
            # reliably fast, and so the one least likely to still be stale.
            include_cache_metadata=True,
        )
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/habits", tags=["Sessions"])
def get_habits(
    period: str = "today",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_review_sessions: Optional[bool] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Session habits for the Report tab: shape, context use and cache reuse.

    Its own route rather than a field on /api/active-time, so the Overview's
    runtime card never pays for it: only the Report asks, and only once its own
    summary requests have answered. Not warmed at startup for the same reason;
    it reads the per-tool sessions active time has just read, so on the Report's
    path the session loaders are already warm.
    """
    _validate_date_params(date_from, date_to)
    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_habits

        return dense_habits(
            resolve_period(period, date_from, date_to),
            include_review_sessions,
            seed=_dev_fixture_seed(),
        )
    try:
        cache_key = _habits_cache_key(period, date_from, date_to, include_review_sessions)
        return _cached_route(
            "/api/habits",
            cache_key,
            lambda: compute_habits(
                period, date_from, date_to, include_review_sessions=include_review_sessions
            ),
            force_refresh=refresh,
            include_cache_metadata=True,
        )
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: a database written by a newer build never becomes
        # readable on retry, and 503 is the dashboard's retry signal.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/session", tags=["Sessions"])
def get_session(tool: str, session_id: str) -> Dict[str, Any]:
    """Get detailed turns for a single session."""
    try:
        if _dev_fixture_mode() == "dense":
            from .dev_fixtures import dense_session_detail

            return dense_session_detail(tool, session_id, seed=_dev_fixture_seed())
        return get_session_detail(tool, session_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/output-speed")
def get_output_speed(
    view: str = "across-models",
    period: str = "year",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    source: Optional[str] = None,
    model: Optional[str] = None,
    measurement_kind: Optional[str] = None,
    token_basis: Optional[str] = None,
    bucket: str = "auto",
    refresh: bool = False,
    cache_only: bool = False,
    include_request_windows: bool = True,
) -> Dict[str, Any]:
    """Model output throughput, for the standalone Model output speed page.

    Lazy by design: the report's normal load never calls this, and the dashboard
    only requests it once the page is open. The views share one route so the
    hourly and trend views cannot disagree with the table they summarise -- all
    are built from the same snapshot. ``trend`` lays every comparison key and
    every per-model merge out over ``bucket``-sized periods and the 24 local
    hours, per stream and combined (see speed_trend).

    A rate here is always SUM(matched output tokens) / SUM(matched duration),
    never an average of per-call rates, so one long call counts for the time it
    actually took. Absence is null throughout: an unmeasured model or an empty
    hour has no rate rather than a zero one.
    """
    _validate_date_params(date_from, date_to)
    if view not in ("across-models", "time-of-day", "trend"):
        raise HTTPException(status_code=400, detail="unknown view")
    from .speed_trend import BUCKETS
    if bucket != "auto" and bucket not in BUCKETS:
        raise HTTPException(status_code=400, detail="unknown bucket")
    if _dev_fixture_mode() == "dense":
        return {
            "schema_version": speed_report.SPEED_CACHE_CONTRACT_VERSION,
            "view": view,
            "metric": "output_tok_per_s",
            "aggregation": "sum_tokens_over_sum_duration",
            "range": resolve_period(period, date_from, date_to),
            "rows": [],
            "models": [],
            "series": [],
            "model_series": [],
            "source_status": [],
            "note": "fixture_mode",
            "available_measurement_range": None,
        }
    try:
        if view == "time-of-day":
            error = speed_report.validate_key(source or "", model or "", measurement_kind or "", token_basis or "")
            if error:
                raise HTTPException(status_code=400, detail=error)
        resolved = resolve_period(period, date_from, date_to)
        from .speed_cache import payload
        return payload(str(resolved['from']), str(resolved['to']), view=view,
                       source=source or '', model=model or '', kind=measurement_kind or '',
                       basis=token_basis or '', bucket=bucket, refresh=refresh, cache_only=cache_only,
                       include_request_windows=include_request_windows)
    except UsageDatabaseSchemaTooNewError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except UsageDatabaseNeedsMigrationError as e:
        # 503, unlike the too-new case above: this database does become readable
        # on its own, once the sync that runs the migration chain gets its turn.
        # 503 is the dashboard's retry signal, and fetchJsonWithRetry already
        # backs off on it, so a report opened during a first-run migration fills
        # itself in instead of showing the reader a server error.
        raise HTTPException(status_code=503, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except sqlite3.OperationalError as exc:
        _raise_speed_database_error(exc)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _raise_speed_database_error(exc: sqlite3.OperationalError):
    # A publication writer is temporary backpressure, not a failed timing read.
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is None:
        # Python 3.10 lacks SQLite exception codes and SQLITE_BUSY/LOCKED.
        # Match only SQLite's lock messages; unrelated SQL failures stay 500.
        message = str(exc).strip().lower()
        busy = any(message == prefix or message.startswith(prefix + ':') for prefix in (
            'database is locked', 'database is busy',
            'database table is locked', 'database schema is locked',
        ))
    else:
        # Stable SQLite primary codes: BUSY=5, LOCKED=6, including extended codes.
        busy = (code & 255) in (5, 6)
    if busy:
        raise HTTPException(status_code=503, detail="Timing cache publication is busy; retry shortly.") from exc
    raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/output-speed/jobs/{job_id}")
def get_output_speed_job(job_id: str):
    from .speed_cache import job_status
    try:
        return job_status(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Timing job not found")


@app.get("/api/output-speed/jobs/{job_id}/events")
async def output_speed_job_events(job_id: str, request: Request):
    """Visible-page subscription, independent of the report compute semaphore."""
    import asyncio
    from fastapi.responses import StreamingResponse
    from .speed_cache import job_status
    async def events():
        previous = None
        while not await request.is_disconnected():
            try:
                status = job_status(job_id)
            except KeyError:
                yield 'event: error\ndata: {"state":"error","error":"Timing job not found"}\n\n'
                return
            encoded = json.dumps(status, separators=(',', ':'))
            if encoded != previous:
                yield 'data: ' + encoded + '\n\n'
                previous = encoded
            if status['state'] in ('ready', 'error'):
                return
            await asyncio.sleep(1)
    return StreamingResponse(events(), media_type='text/event-stream',
                             headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})


@app.post("/api/output-speed/ensure")
def ensure_output_speed_sessions(body: Dict[str, Any]):
    from .session_speed import ensure_sessions
    try:
        _validate_date_params(body.get('date_from'),body.get('date_to'))
        if not body.get('date_from') or not body.get('date_to'):
            raise ValueError('date_from and date_to are required')
        return ensure_sessions(body.get('sessions',[]),body['date_from'],body['date_to'],bool(body.get('refresh')))
    except ValueError as exc:
        raise HTTPException(status_code=400,detail=str(exc))
    except sqlite3.OperationalError as exc:
        _raise_speed_database_error(exc)


@app.post("/api/session-speeds")
def get_session_speeds(body: Dict[str, Any]):
    from .session_speed import batch_summaries
    try:
        _validate_date_params(body.get('date_from'), body.get('date_to'))
        if not body.get('date_from') or not body.get('date_to'):
            raise ValueError('date_from and date_to are required')
        return batch_summaries(body.get('sessions', []), body['date_from'], body['date_to'])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except sqlite3.OperationalError as exc:
        _raise_speed_database_error(exc)


@app.get("/api/session-speed")
def get_session_speed(tool: str, session_id: str, date_from: Optional[str] = None,
                      date_to: Optional[str] = None, model: Optional[str] = None,
                      measurement_kind: Optional[str] = None, token_basis: Optional[str] = None,
                      max_points: int = 1000, refresh: bool = False, cache_only: bool = False):
    from .session_speed import timeline
    try:
        _validate_date_params(date_from,date_to)
        return timeline(tool,session_id,date_from=date_from,date_to=date_to,model=model,
                        kind=measurement_kind,basis=token_basis,max_points=max_points,refresh=refresh,cache_only=cache_only)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except sqlite3.OperationalError as exc:
        _raise_speed_database_error(exc)


# NOTE: the handlers below are intentionally ``async def`` so they run on the event
# loop and never need an AnyIO worker token. Under heavy load every worker may be
# busy in a multi-second compute; keeping these (and /health) async means the
# dashboard shell, manifest, service worker, and the liveness probe stay responsive
# regardless. They do only trivial, near-instant file I/O.
def _setup_language() -> str:
    """The language `tokdash setup` saved, or "" (the dashboard then follows the browser)."""
    try:
        from .onboard.setup_i18n import saved_language

        return saved_language() or ""
    except Exception:
        return ""


def _render_dashboard_html(base_path: str) -> str:
    html_path = STATIC_DIR / "index.html"
    if not html_path.exists():
        return "<h1>Dashboard not found</h1><p>Please create static/index.html</p>"
    return (
        html_path.read_text(encoding="utf-8")
        .replace(BASE_PATH_PLACEHOLDER, base_path)
        .replace(CJK_FONT_CSS_PLACEHOLDER, local_cjk_font_css())
        .replace(SETUP_LANG_PLACEHOLDER, _setup_language())
    )


def _render_manifest(base_path: str) -> str:
    path = STATIC_DIR / "manifest.webmanifest"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Manifest not found")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail="Manifest is invalid JSON") from exc
    start = _with_base_path(base_path, "/")
    data["start_url"] = start
    data["scope"] = start
    for icon in data.get("icons", []):
        src = icon.get("src")
        if isinstance(src, str) and src.startswith("/"):
            icon["src"] = _with_base_path(base_path, src)
    return json.dumps(data, separators=(",", ":"))


def _render_service_worker(base_path: str) -> str:
    path = STATIC_DIR / "sw.js"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Service worker not found")
    return (
        path.read_text(encoding="utf-8")
        .replace(SW_CACHE_NAME_PLACEHOLDER, get_static_cache_name())
        .replace(BASE_PATH_PLACEHOLDER, base_path)
    )


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard(request: Request):
    html_path = STATIC_DIR / "index.html"
    if not html_path.exists():
        return HTMLResponse(content=_render_dashboard_html(""), status_code=404)
    return HTMLResponse(content=_render_dashboard_html(_request_base_path(request)), headers=NO_CACHE_HEADERS)


@app.get("/manifest.webmanifest")
async def serve_manifest(request: Request):
    return Response(
        content=_render_manifest(_request_base_path(request)),
        media_type="application/manifest+json",
        headers=NO_CACHE_HEADERS,
    )


@app.get("/sw.js")
async def serve_service_worker(request: Request):
    return Response(
        content=_render_service_worker(_request_base_path(request)),
        media_type="application/javascript",
        headers=NO_CACHE_HEADERS,
    )


@app.get("/api/stats", tags=["Usage"])
def get_stats(year: Optional[int] = None) -> Dict[str, Any]:
    """Get annual stats aggregation."""
    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_stats

        return dense_stats(year, seed=_dev_fixture_seed())
    try:
        cache_key = _window_cache_key(
            f"stats_{year}", None, f"{year}-12-31" if year else None
        )
        return _cached_route("/api/stats", cache_key, lambda: compute_stats(year))
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/insights", tags=["Usage"])
def get_insights(
    period: str = "year",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    facets: Optional[str] = None,
    include_project_names: bool = True,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Facet-selected usage analytics for report-style consumers.

    One request covers every facet a yearly report needs. The alternative -- an
    endpoint per metric -- is the /api/sessions fan-out shape, which serialises
    against the compute semaphore and sheds load at 503; a report would open
    with eight cold round trips instead of one.

    A closed window is cached indefinitely by ``_window_cache_key``, so a past
    year is computed once and every later view is a cache hit.
    """
    _validate_date_params(date_from, date_to)
    if _dev_fixture_mode() == "dense":
        # Synthesized, and folded by the same `insights._fold_*` helpers
        # production uses, so the fixture cannot drift from the facet contract
        # while the route that serves it goes untested. Real usage history is
        # still never read while a fixture is active.
        from .dev_fixtures import dense_insights

        return dense_insights(
            resolve_period(period, date_from, date_to),
            facets=facets,
            include_project_names=include_project_names,
            seed=_dev_fixture_seed(),
        )
    try:
        cache_key = _insights_cache_key(
            period, date_from, date_to, facets, include_project_names
        )
        return _cached_route(
            "/api/insights",
            cache_key,
            lambda: compute_insights(
                period,
                date_from,
                date_to,
                facets=facets,
                include_project_names=include_project_names,
            ),
            force_refresh=refresh,
            # See /api/active-time: this is the other slow half of the Report tab,
            # and it carries most of the page.
            include_cache_metadata=True,
        )
    except UnknownFacetError as e:
        # Refused rather than ignored: a dropped facet renders as a blank
        # section labelled as data, which is the D1 failure mode in a new place.
        raise HTTPException(status_code=400, detail=str(e))
    except UsageDatabaseSchemaTooNewError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/activity-insights", tags=["Usage"])
def get_activity_insights(refresh: bool = False) -> dict[str, Any]:
    """Get Codex activity insights."""
    if _dev_fixture_mode() == "dense":
        from .dev_fixtures import dense_activity_insights

        return dense_activity_insights(seed=_dev_fixture_seed())
    try:
        return _cached_route(
            "/api/activity-insights",
            _day_scoped_key(ACTIVITY_INSIGHTS_CACHE_KEY),
            get_codex_activity_insights,
            force_refresh=refresh,
        )
    except UsageDatabaseSchemaTooNewError as e:
        # 500, not 503: 503 is the dashboard retry signal, and a database
        # written by a newer build never becomes readable on retry. Fail fast
        # and carry the remediation in the detail.
        raise HTTPException(status_code=500, detail=str(e))
    except CacheBackpressureError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:  # noqa: BLE001 - isolate parser/index failures from other routes
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/health", tags=["System"])
async def health_check():
    # async so the liveness probe answers even when every worker thread is busy in a
    # heavy compute — this is what makes an external /health watchdog reliable (P4).
    # The service/version fields are a distinctive fingerprint so a port probe can tell
    # "this is Tokdash" instead of trusting a generic {"status":"ok"} any app could return.
    payload = {"status": "ok", "service": "tokdash", "version": __version__}
    # instance_id lets a dashboard that reaches this daemon over two URLs recognise it as
    # one host instead of counting its tokens twice. Omitted, never guessed, when the id
    # cannot be read or written: a daemon on an unwritable state dir says nothing rather
    # than claiming something wrong. Readers test ``service`` only, and both companions
    # decode a fixed shape, so the extra key is additive.
    #
    # The async accessor is what keeps this handler's promise: a settled answer comes
    # back inline, and the first uncached lookup -- mkdir, write, fsync, link, and up to
    # two retries on a file a sibling is still filling -- runs in a worker thread instead
    # of stalling the loop this route exists to keep free.
    instance_id = await get_instance_id_async()
    if instance_id:
        payload["instance_id"] = instance_id
    return payload


def _read_install_manifest() -> Dict[str, Any]:
    """Best-effort read of the setup manifest; always returns a dict, never raises.

    Delegates to ``onboard.manifest.read_manifest`` (the single guarded reader) so that a
    present-but-non-dict ``install.json`` — valid JSON like ``[1,2,3]`` or ``"x"`` — yields
    ``{}`` instead of crashing version reporting with an AttributeError (HTTP 500).
    """
    try:
        from .onboard import manifest as _manifest

        return _manifest.read_manifest() or {}
    except Exception:
        return {}


@app.get("/api/version", tags=["System"])
async def get_version() -> Dict[str, Any]:
    # Local-only version info; async to stay responsive like /health. Provenance
    # fields come from the setup manifest when present (Phase 1+), else None.
    if _dev_fixture_mode() == "dense":
        return {
            "service": "tokdash",
            "runtime_version": __version__,
            "install_method": "dev-fixture",
            "update_check_enabled": False,
            "usage_db_schema_supported": USAGE_DB_SCHEMA_VERSION,
            "fixture_seed": _dev_fixture_seed(),
        }
    manifest = _read_install_manifest()
    return {
        "service": "tokdash",
        "runtime_version": __version__,
        "install_method": manifest.get("install_method"),
        "update_check_enabled": _update_check_enabled(),
        # The usage-DB schema this build can read. A constant, not a DB read, so
        # this route stays as cheap as /health — comparing it against another
        # process's value is how a version skew is spotted without opening the
        # database. `tokdash doctor` reports what the file on disk actually holds.
        "usage_db_schema_supported": USAGE_DB_SCHEMA_VERSION,
    }


def _update_check_enabled() -> bool:
    try:
        from .onboard import updatecheck

        return updatecheck.is_enabled()
    except Exception:
        return False


@app.post("/api/update-check/consent", tags=["System"])
async def update_check_consent() -> Dict[str, Any]:
    # Write-gated by _write_guard (loopback + Host/Origin + token). One-time opt-in that
    # persists consent to config.json so the dashboard can offer update checks (§14).
    from .onboard import updatecheck

    updatecheck.enable()
    return {"enabled": True}


# Read-only poll (PyPI read + in-memory cache only, no disk write): intentionally GET, not
# POST, so it works over Tailscale/WSL/any forward while the CONSENT endpoint above (which
# writes config.json) stays loopback-guarded. Opt-in still applies: it only ever *reports*
# availability when the user has enabled update checks — never an automatic/background call
# (§14). An upgrade is still never a web-triggered shell: the one web-traversable apply
# (the §15 amendment) is the authenticated /api/update/* family below, which runs only the
# fixed self-update of a verified managed installation through the independent helper.
@app.get("/api/update-check", tags=["System"])
async def run_update_check() -> Dict[str, Any]:
    from .onboard import updatecheck

    if not updatecheck.is_enabled():
        return {"enabled": False, "update_available": False}
    return {"enabled": True, **updatecheck.check(__version__)}


@app.get("/api/csrf-token", tags=["System"])
async def get_csrf_token(request: Request) -> Dict[str, str]:
    # The dashboard fetches this right before a write and echoes it back as
    # X-Tokdash-Token. The default CORS regex permits any localhost *port*, so we cannot
    # rely on same-origin policy alone to keep the token secret — we apply the same
    # Host + Origin allowlist as the write gate, plus require a loopback bind. A page on
    # another localhost port, another tailnet machine, or a non-loopback exposure
    # therefore cannot read it.
    origin_allow = _local_origin_allowlist(request.headers, _effective_port())
    if (
        not _is_loopback(_effective_bind())
        or origin_allow is None
        or _origin_denied(request.headers, origin_allow)
    ):
        raise HTTPException(status_code=403, detail="unavailable")
    return {"token": _CSRF_TOKEN}


# --- Access token sign-in (browsers) ------------------------------------------------
# A browser cannot attach a bearer header to a page load, so it trades the token once
# for a cookie. The cookie is HttpOnly (no script reads it), SameSite=Strict (no other
# site's page sends it), host-only, and Secure whenever the page came over HTTPS. It
# carries a signed expiry, never the token. Both routes demand a JSON body: an HTML form
# on another site cannot send one without a CORS preflight, so it cannot sign a browser
# out (or in) behind the user's back.


def _json_content_type(request: Request) -> bool:
    return (request.headers.get("content-type") or "").split(";")[0].strip().lower() == "application/json"


async def _read_small_json(request: Request) -> Any:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _ACCESS_BODY_LIMIT:
            return None
    try:
        return json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        return None


@app.post("/api/access/login", tags=["System"])
async def access_login(request: Request) -> JSONResponse:
    try:
        cfg = _access_config()
    except access_auth.AccessTokenError:
        return _access_misconfigured()
    if cfg is None:
        return _access_error(404, access_auth.ERROR_NOT_CONFIGURED, "This server has no access token to sign in with.")
    if not _json_content_type(request):
        return _access_error(415, "unsupported_media_type", 'Send the token as JSON: {"token": "..."}.')
    client = _client_address(request.scope) or "unknown"
    retry_after = access_auth.LIMITER.retry_after(client)
    if retry_after:
        return _access_rate_limited(retry_after)
    payload = await _read_small_json(request)
    presented = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(presented, str) or not presented:
        return _access_error(400, "bad_request", 'Send the token as JSON: {"token": "..."}.')
    if not access_auth.token_matches(presented, cfg.token):
        access_auth.LIMITER.record(client)
        await asyncio.sleep(access_auth.FAILURE_DELAY_SECONDS)
        return _access_error(401, access_auth.ERROR_INVALID, "The access token was not accepted.")
    value, expires_at = access_auth.mint_cookie(cfg.token)
    response = JSONResponse({"ok": True, "expires_at": expires_at}, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        access_auth.COOKIE_NAME,
        value,
        max_age=access_auth.COOKIE_TTL_SECONDS,
        path="/",
        secure=_request_is_https(request),
        httponly=True,
        samesite="strict",
    )
    return response


@app.post("/api/access/logout", tags=["System"])
async def access_logout(request: Request) -> JSONResponse:
    if not _json_content_type(request):
        return _access_error(415, "unsupported_media_type", "Send an empty JSON body: {}.")
    try:
        cfg = _access_config()
    except access_auth.AccessTokenError:
        cfg = None
    cookie = request.cookies.get(access_auth.COOKIE_NAME)
    if cfg is not None and cookie:
        access_auth.revoke_cookie(cfg.token, cookie)
    response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    response.delete_cookie(
        access_auth.COOKIE_NAME,
        path="/",
        secure=_request_is_https(request),
        httponly=True,
        samesite="strict",
    )
    return response


@app.get("/api/access/status", tags=["System"])
async def access_status(request: Request) -> Dict[str, Any]:
    """How this request got past the access gate. Behind the gate like every route,
    so an unauthenticated caller learns only what the 401 already told it."""
    try:
        cfg = _access_config()
    except access_auth.AccessTokenError:
        return {"required": True, "method": None}
    if cfg is None:
        return {"required": False, "method": "off"}
    return {
        "required": True,
        "method": request.scope.get(_ACCESS_SCOPE_KEY),
        "loopback_exempt": cfg.loopback_exempt,
    }


# --- Dashboard self-update API (feasibility §5/§6) ---------------------------------
# capability + status are reads; enroll + start are the two mutations the remote
# exception above exists for. Every handler re-checks its own authorization because the
# middleware grant is the transport decision, not proof of what the handler may do.


def _update_request_class(request: Request) -> str:
    """Classify the caller: ``local`` (loopback plane), ``remote`` (reaches us through
    the configured dashboard origin), or ``other``. Mutations must additionally clear
    the local write gate to count as ``local``."""
    from .onboard import update_auth

    host = (request.headers.get("host") or "").strip().lower()
    port = _effective_port()
    if host in _host_allowlist(port) or _tailnet_page_request(request.headers):
        # Same physical machine, an ssh -L forward (which by design keeps the loopback
        # Host), or a signed-in tailnet user through Tailscale Serve. Writes still need
        # the token via the write gate.
        if request.method.upper() not in _MUTATING_METHODS or _request_is_loopback_write(request):
            return "local"
        return "other"
    if (
        _is_loopback(_effective_bind())
        and update_auth.origin_matches(
            update_auth.configured_origin(),
            host_header=host,
            origin_header=request.headers.get("origin"),
        )
    ):
        return "remote"
    return "other"


# Sync handlers on purpose: capability/start/status run systemctl subprocesses
# (5-10s timeouts), a PyPI check (3s), systemd-run (30s), and lock waits. As
# coroutines those would block the event loop — stalling every other request
# including /health, which the browser recovery loop itself polls. Plain ``def``
# routes run in Starlette's threadpool instead.
@app.get("/api/update/capability", tags=["Updater"])
def update_capability(request: Request, want_csrf: bool = False) -> Dict[str, Any]:
    """Get managed update capability."""
    from .onboard import update_auth, update_control

    plane = _update_request_class(request)
    if plane == "other":
        raise HTTPException(status_code=403, detail="unavailable")
    payload = update_control.capability(__version__)
    # The page cannot tell from its own hostname whether Serve vouched for it, so the
    # server says which write path it will accept: the loopback token or enrollment.
    payload["plane"] = plane
    token = request.cookies.get(update_auth.SESSION_COOKIE)
    payload["enrolled"] = bool(update_auth.validate_session(token))
    # The plane classification is Host/Origin-based, and those headers belong to
    # the client: anyone who can guess the configured origin reads the
    # unauthenticated shape of this payload. Eligibility and the target version
    # are public facts (the same numbers the badge shows), but latest_job carries
    # the host name and raw failure text with paths and pids — that is job detail,
    # and /api/update/status gates the very same record behind a session. Remote
    # callers without one get the payload WITHOUT it.
    if plane == "remote" and not payload["enrolled"]:
        payload["latest_job"] = None
    # CSRF recovery (feasibility §5): the session cookie survives a page reload, the
    # in-memory token does not. An enrolled remote caller explicitly asks, and gets a
    # fresh token in this same-origin response body — the double-submit property holds
    # because a cross-site page cannot read it.
    if want_csrf and plane == "remote" and payload["enrolled"]:
        fresh = update_auth.rotate_csrf(token)
        if fresh:
            payload["csrf"] = fresh
    return payload


@app.post("/api/update/enroll", tags=["Updater"])
def update_enroll(request: Request, payload: Dict[str, Any] = None) -> JSONResponse:
    from .onboard import update_auth

    plane = _update_request_class(request)
    # Enroll makes sense only for the remote plane: a localhost browser already holds
    # the per-process write token. Local and other callers get a flat 403 (a local CLI
    # mints codes via `tokdash update-enroll`, not via this route).
    if plane != "remote":
        raise HTTPException(status_code=403, detail="unavailable")
    if update_auth.enrollment_locked():
        raise HTTPException(status_code=429, detail="Too many enrollment attempts. Wait a few minutes.")
    code = str((payload or {}).get("code") or "")
    if not update_auth.redeem_pairing_code(code):
        raise HTTPException(status_code=403, detail="Invalid or expired pairing code.")
    session = update_auth.create_session()
    if not session:
        raise HTTPException(status_code=403, detail="Remote updates are not configured on this host.")
    response = JSONResponse({"csrf": session["csrf"], "expires_at": session["expires_at"]})
    # Host-only (no Domain), Secure (the only real remote path is the HTTPS Serve route),
    # HttpOnly, SameSite=Lax: the cookie authenticates THIS origin's pages only, and no
    # script or localStorage ever sees it. State lives server-side and survives restart.
    response.set_cookie(
        update_auth.SESSION_COOKIE,
        session["token"],
        max_age=update_auth.SESSION_TTL_SECONDS,
        secure=True,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return response


@app.post("/api/update/start", tags=["Updater"])
def update_start(request: Request, payload: Dict[str, Any] = None) -> JSONResponse:
    from .onboard import update_control

    plane = _update_request_class(request)
    if plane == "local":
        ok = True
    elif plane == "remote":
        ok = _update_remote_authorized(request, require_session=True)
    else:
        ok = False
    if not ok:
        raise HTTPException(status_code=403, detail="unavailable")
    version = str((payload or {}).get("version") or "").strip()
    # Attribution only, recorded as the job's trigger so a client that attaches to a
    # running job can say who started it. It never reaches a decision or a command:
    # anything but the native companion's own label reads as the dashboard.
    client = str((payload or {}).get("client") or "").strip().lower()
    trigger = "companion" if client == "companion" else "dashboard"
    status, body = update_control.start_update(version, current_version=__version__, trigger=trigger)
    return JSONResponse(body, status_code=status)


@app.get("/api/update/status", tags=["Updater"])
def update_status(request: Request, job: Optional[str] = None) -> Dict[str, Any]:
    """Get managed update status."""
    from .onboard import update_auth, update_jobs

    plane = _update_request_class(request)
    if plane == "other":
        raise HTTPException(status_code=403, detail="unavailable")
    if plane == "remote":
        # Status is a read, but it is a remote read of a control-plane endpoint: the
        # enrolled session (cookie + exact origin) is required, CSRF is not (no state
        # changes on GET).
        if not _update_remote_authorized(request, require_session=True):
            raise HTTPException(status_code=403, detail="unavailable")
    if job:
        record = update_jobs.get_job(job)
    else:
        record = update_jobs.latest_job()
    return {"job": update_jobs.public_view(record)}
