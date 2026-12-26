# Tokdash API Reference

Tokdash exposes a local HTTP API (FastAPI) for querying token usage, costs, and session data across Claude Code, Codex, OpenClaw, and other supported tools.

- **Default bind:** `127.0.0.1:55423`
- **Start:** `tokdash serve --bind 127.0.0.1 --port 55423`
- **OpenAPI schema:** `GET /openapi.json` (feed it to any OpenAPI viewer or client generator)
- **Interactive docs:** none. Tokdash doesn't serve `/docs` (Swagger UI) or `/redoc`, because
  both load their scripts from a third-party CDN onto the dashboard's origin. This page is
  the reference.

All endpoints return JSON. The API is unauthenticated by default and intended to bind to
loopback only; an opt-in [access token](#access-token-opt-in) can require one from every
client outside this machine. **State-changing requests are gated** (loopback bind +
Host/Origin allowlist + per-session token); see [`docs/SECURITY.md`](../SECURITY.md) and
`PUT /api/pricing-db` below.

---

## Endpoint Summary

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness probe (with a Tokdash fingerprint) |
| `GET` | `/api/version` | Runtime version + setup install method |
| `GET` | `/api/csrf-token` | Per-session write token (local pages only: loopback or a signed-in Tailscale Serve page) |
| `POST` | `/api/access/login` | Trade the access token for a browser sign-in cookie (only with an access token configured) |
| `POST` | `/api/access/logout` | Clear and revoke that cookie |
| `GET` | `/api/access/status` | How this request passed the access gate |
| `GET` | `/api/update-check` | Opt-in cached PyPI version check (read-only) |
| `POST` | `/api/update-check/consent` | Persist one-time update-check consent (write-gated) |
| `GET` | `/api/update/capability` | Click-to-update eligibility, target, and write plane (live job details require a local page or a session) |
| `POST` | `/api/update/enroll` | Redeem a host-minted pairing code for a remote session |
| `POST` | `/api/update/start` | Admit/attach one update job and launch the isolated updater |
| `GET` | `/api/update/status` | Job progress for the click-to-update flow (session-gated when remote) |
| `GET` | `/api/usage` | Aggregated token usage and cost across all tools |
| `GET` | `/api/tools` | Per-tool usage breakdown (coding apps only) |
| `GET` | `/api/quota` | Current subscription quota state from local snapshots |
| `GET` | `/api/quota/history` | Quota utilization and derived consumption history |
| `POST` | `/api/quota/consent` | Persist per-provider quota API consent (write-gated) |
| `POST` | `/api/quota/settings` | Persist the quota master switch and poll interval (write-gated) |
| `GET` | `/api/quota/refresh` | Run an immediate consented quota API poll (read-only, cooldown) |
| `GET` | `/api/sessions` | List sessions for a given tool |
| `GET` | `/api/session` | Detailed turns for a single session |
| `GET` | `/api/active-time` | Estimated active time across every session tool |
| `GET` | `/api/habits` | Session habits for the Report: session shape, context-window use, cache reuse |
| `GET` | `/api/output-speed` | Measured model throughput (per stream and combined), its trend over time, and within-model hour-of-day comparison |
| `POST` | `/api/session-speeds` | Cache-only, selected-range speed summaries for up to 50 sessions |
| `GET` | `/api/session-speed` | One session's response timeline and model-specific aggregates |
| `POST` | `/api/output-speed/ensure` | Request timing builds for a bounded batch of sessions |
| `GET` | `/api/output-speed/jobs/{job_id}` | Read one timing build's state and progress |
| `GET` | `/api/output-speed/jobs/{job_id}/events` | Observe that timing build through server-sent events |
| `GET` | `/api/codex/sessions` | Convenience wrapper: Codex sessions |
| `GET` | `/api/codex/session` | Convenience wrapper: single Codex session |
| `GET` | `/api/openclaw` | OpenClaw model breakdown |
| `GET` | `/api/stats` | Annual stats aggregation |
| `GET` | `/api/insights` | Fine-grained analytics (hour-of-day, weekday, heatmap, projects, streaks) |
| `GET` | `/api/pricing-db` | Current pricing database snapshot |
| `PUT` | `/api/pricing-db` | Update the pricing database (write-gated, requires token) |
| `GET` | `/api/activity-insights` | Codex activity insights |
| `GET` | `/manifest.webmanifest` | PWA web manifest |
| `GET` | `/sw.js` | Service worker JavaScript |
| `GET` | `/` | Web dashboard (HTML) |

---

## Period parameter

Most endpoints accept a `period` query parameter. Supported values:

| Value | Meaning |
|---|---|
| `today` (default) | Current day (00:00 local time → now) |
| `3days` | Last 3 days |
| `week` | Last 7 days |
| `14days` | Last 14 days |
| `month` | Current calendar month (1st → today) |
| `year` | Last 365 days |
| `all` | All recorded history |
| `<integer>` | Last N days (e.g. `"30"` for 30 days) |
| `<integer><unit>` | Shorthand, where unit is `d`/`w`/`m`/`y` (e.g. `7d`, `2w`, `3m`, `1y`) |

For arbitrary ranges, use `date_from` and `date_to` (format `YYYY-MM-DD`) where supported.

### Unrecognised periods, and the `range` block

A `period` that matches none of the above resolves to **all time**, and the response is
still `200`. On its own the echoed `period` field cannot show this, because it repeats the
caller's own token back — so a consumer that sent a typo receives a century of data under
its own label.

Every period-taking response therefore carries a `range` block describing the window that
was actually queried. One route is the exception: `GET /api/sessions` answers with `tool`,
`tool_label` and the echoed `period` and carries **no `range` block**, so a session list
keeps the bounds the caller validated and sends them alongside the rows it displayed:

```json
"range": {
  "period_requested": "7d",
  "period_resolved": "week",
  "from": "2026-08-26",
  "to": "2026-09-01",
  "days": 7,
  "recognized": true
}
```

`period_resolved` is always a value you could have sent yourself to get the same window
(`custom` when `date_from`/`date_to` were used). **Check `recognized`:** when it is `false`
the period was not understood and `from`/`to` show the all-time window that was substituted.
`days` reflects the window actually queried, not the nominal mapping — `month` on the 1st of
the month is 1 day, not 30.

---

## `GET /health`

Liveness check. Carries a distinctive `service`/`version` fingerprint so a port probe can
tell "this is Tokdash" rather than trusting a generic `{"status":"ok"}` any app could return.
With an [access token](#access-token-opt-in) configured it is gated like every other route,
so a probe from another machine without the token gets `401 access_token_required`, which
also tells it something answers there.

`instance_id` identifies this daemon, so a dashboard that reaches one machine over
several URLs (loopback, Serve name, SSH forward) can recognise it as one server instead
of counting its tokens twice. It is a random UUID4 created on first start and kept in
`<data_dir>/instance.json`: it survives a restart, two daemons sharing a data directory
agree on it because they read the same session logs, and two daemons in two directories
differ even on one machine. The field is omitted rather than guessed when the file can be
neither written nor read, and the daemon logs one warning naming that file. A file it
cannot parse is left exactly as it is and is not re-read until the daemon starts again, so
clearing that up means deleting the file and restarting Tokdash.

It is a durable identifier for this machine, so it is covered by the same origin policy as
everything else on this route, and that policy must not be widened to make it readable
from a page that cannot already read the daemon.

**Response**
```json
{
  "status": "ok",
  "service": "tokdash",
  "version": "1.0.7",
  "instance_id": "6c1f2b0e-9a4d-4c37-8f1e-2d0b5a7c9e11"
}
```

---

## `GET /api/version`

Local version/provenance. `install_method` is read from the setup manifest
(`<data_dir>/install.json`) when present, else `null`.

`usage_db_schema_supported` is the usage-database schema version this build can
read — a compile-time constant, not a read of the database, so this route stays
as cheap as `/health`. Comparing it across two Tokdash processes that share a
data directory is how a version skew is spotted without opening the file;
migrations run forward only, so the older build cannot read a database the newer
one has migrated. `tokdash doctor` reports the schema actually stored on disk.

**Response**
```json
{
  "service": "tokdash",
  "runtime_version": "1.0.7",
  "install_method": "pipx",
  "update_check_enabled": false,
  "usage_db_schema_supported": 9
}
```

---

## `GET /api/csrf-token`

Issues the per-session write token the dashboard echoes back as `X-Tokdash-Token` on
mutating requests. Returns `403` unless the server is loopback-bound and the request comes
from a local page: a loopback `Host`/`Origin`, or a Tailscale Serve request from a signed-in
user whose `Origin` is that Serve page itself (so a page on another localhost port or another
tailnet machine cannot read it).

**Response**
```json
{ "token": "<per-session-token>" }
```

The [access token](#access-token-opt-in) never unlocks this route: it answers only the local
pages above, and from outside this machine they must also have passed the access gate.

---

## Access token (opt-in)

With `TOKDASH_ACCESS_TOKEN` or `TOKDASH_ACCESS_TOKEN_FILE` set (see
[`CONFIG.md`](CONFIG.md#server--cache)), every route in this reference, `/` and the static
files included, requires the token from any request that does not come from this machine:
a loopback peer with a loopback `Host`, or a local tool connecting to a LAN-IP bind at that
address, with no forwarding header (`X-Forwarded-For` and friends). With
`TOKDASH_ACCESS_TOKEN_LOOPBACK=require`, from every request. Unset, nothing changes.

Send it as a header; it is never read from a URL:

```bash
printf 'header = "Authorization: Bearer %s"\n' "$(cat ~/.tokdash/access-token)" |
  curl -s -K - "http://<host>:55423/api/usage?period=today"
```

(Passing it with `-H` works too, but puts it in curl's arguments, where other local users can
see it.) Browsers sign in through `POST /api/access/login` below instead.

The token grants **reads only**: it is not an input to the write gate, `/api/csrf-token` or the
update plane, and from outside this machine those still apply their own rules on top of it.

**Refusals**

| Status | `error` | Meaning |
|---|---|---|
| `401` | `access_token_required` | No token, or no valid sign-in cookie. `WWW-Authenticate: Bearer realm="tokdash"`. A browser asking for `/` gets the HTML sign-in page with this status instead of JSON. |
| `401` | `access_token_invalid` | A bearer token (or a login token) that does not match. Answered after a one-second pause; counts toward the lockout. `WWW-Authenticate` adds `error="invalid_token"`. |
| `429` | `access_token_rate_limited` | 20 wrong tokens from this address in 10 minutes. `Retry-After` gives the seconds left. The right token is refused too until then. |
| `503` | `access_token_misconfigured` | A token is configured but cannot be used (for example a missing file) and the app was not started by `tokdash serve`, which would have refused to start. |

Each body also carries a human-readable `detail`:

```json
{ "error": "access_token_required", "detail": "This Tokdash server requires an access token. ..." }
```

A `401` passes through the CORS middleware like any response, so a page on an admitted origin
can read the code. `Access-Control-Allow-Credentials` is never sent.

### `POST /api/access/login`

Trades the token for a browser session. Body: JSON only (`Content-Type: application/json`),
at most 4 KiB.

```json
{ "token": "<access token>" }
```

**Response** `200`:

```json
{ "ok": true, "expires_at": 1767225600 }
```

with `Set-Cookie: tokdash_access=<signed value>; HttpOnly; SameSite=strict; Path=/;
Max-Age=2592000`, plus `Secure` when the request came over HTTPS (per `X-Forwarded-Proto`
from a trusted proxy or the browser's `Origin`). The cookie holds a signed expiry and nonce,
not the token, and stops working when the token changes. Errors: `401
access_token_invalid`, `429 access_token_rate_limited`, `400 bad_request` (no `token`
string), `415 unsupported_media_type` (not JSON), `404 access_token_not_configured` (the
server has no token; on a non-loopback bind the write gate answers `403` first).

### `POST /api/access/logout`

Clears the cookie (`Max-Age=0`) and revokes the one sent with the request until the server
restarts. Body: `{}` with `Content-Type: application/json` (`415` otherwise). Always `200
{"ok": true}`.

### `GET /api/access/status`

Behind the gate like everything else, so it only answers requests that already passed it.

```json
{ "required": true, "method": "cookie", "loopback_exempt": true }
```

`method` is `local`, `bearer` or `cookie`. With no token configured: `{"required": false,
"method": "off"}`.

---

## `GET /api/update-check`

Opt-in, default-off PyPI version check (see `docs/guides/ONBOARDING.md` → Update checks). **Read-only**
— PyPI read plus an in-memory cache, no disk write — so it is served as `GET` and is **not**
write-gated; it works over Tailscale/WSL/any forward like `GET /api/quota/refresh` (see
`docs/SECURITY.md`). No-op unless update checks are enabled (`TOKDASH_UPDATE_CHECK=1` or saved
consent). Result is cached for hours; never an automatic/background call, and this endpoint
itself only *reports*. Starting an upgrade is a separate, gated flow — the eligible managed
install's dashboard `POST /api/update/start` (see the update endpoints above and
`docs/guides/ONBOARDING.md` → "Dashboard updates"), or `tokdash update` from a terminal.

**Response (enabled)**
```json
{ "enabled": true, "current": "1.0.7", "latest": "1.0.8", "update_available": true, "error": null, "cached": false }
```
**Response (disabled)**
```json
{ "enabled": false, "update_available": false }
```

---

## `POST /api/update-check/consent`

Persists one-time consent (`update_check: true`) to `<data_dir>/config.json` so update checks are
enabled. **Write-gated** like all mutations. `TOKDASH_UPDATE_CHECK=0` remains a hard kill switch that
overrides saved consent.

**Response**
```json
{ "enabled": true }
```

---

## Update endpoints (`/api/update/*`)

The click-to-update control plane used by the dashboard's update popover and by the native
companion's Settings -> Server update (`companion/contract/COMPANION_API.md`). Eligibility,
the shared update lock, the isolated helper and the journal are described in
[`ONBOARDING.md`](../guides/ONBOARDING.md#dashboard-updates-click-to-update); the
authorization chains in [`SECURITY.md`](../SECURITY.md#the-one-authenticated-write-exception-dashboard-click-to-update).
A server older than these endpoints answers `404`; clients then offer `tokdash update`.

**`GET /api/update/capability`** - read-only. `403` unless the caller is on the local plane
(loopback, `ssh -L`, or a signed-in Tailscale Serve page) or reaches the pinned
`TOKDASH_UPDATE_ORIGIN`.

```json
{
  "eligible": true, "reason": null, "method": "pipx",
  "current": "2.7.8", "target": "2.7.9",
  "update_check_enabled": true, "remote_updates_enabled": false,
  "manual_command": "tokdash update",
  "latest_job": null,
  "plane": "local", "enrolled": false
}
```

`target` is `null` when update checks are off or nothing newer exists. `plane` is `local`
(write with `X-Tokdash-Token`) or `remote` (write with the paired session + CSRF header).
`latest_job` is `null` for a remote caller without a session. `?want_csrf=1` from an
enrolled remote caller rotates and returns a fresh `csrf`, which changes server state; the
companion never sends it.

**`POST /api/update/enroll`** - remote plane only. Body `{"code": "<pairing code>"}` from
`tokdash update-enroll`. `200 {"csrf", "expires_at"}` plus a `Secure`, `HttpOnly`,
`SameSite=Lax` `tokdash_update_session` cookie; `403` for a wrong or expired code (the code
is consumed either way), `429` while enrollment is rate-limited.

**`POST /api/update/start`** - body `{"version": "<target>", "client": "companion"}`.
`version` must equal the current `target`. `client` is optional and only labels the job's
`trigger`: `"companion"` records `companion`, anything else `dashboard` (the CLI records
`cli`). Local plane: write gate plus `X-Tokdash-Token`. Remote plane: session cookie plus
`X-Tokdash-Csrf`.

| Status | Body | Meaning |
|---|---|---|
| `202` | `{"job": {...}, "attached": false}` | job admitted, updater launched |
| `200` | `{"job": {...}, "attached": true}` | an update was already running (CLI, dashboard or companion); this request joined it |
| `400` | `{"detail"}` | target missing, not newer, or not the available release |
| `403` | `{"detail", "manual_command"}` | this installation is not eligible (`manual_command` is `tokdash update`) |
| `403` | `{"detail": "unavailable"}` or a write-gate reason | the caller is not authorized |
| `500` | `{"detail", "manual_command"}` | the updater could not be launched; nothing was changed |

The accepted update stops this server moments later, so the response can be lost; the job is
durable and `GET /api/update/capability` reports it as `latest_job`.

**`GET /api/update/status?job=<id>`** - `{"job": {...}}` (or `{"job": null}` for an unknown id;
without `job`, the newest job). Remote callers need the session cookie.

A job (`latest_job`, `job`) is the sanitized journal record:

```json
{
  "id": "20261210091500-a1b2c3", "host": "wsl", "trigger": "companion",
  "from_version": "2.7.8", "to_version": "2.7.9",
  "phase": "installing", "failed_phase": null, "message": null, "result_version": null,
  "created_at": "2026-12-10T09:15:00Z", "updated_at": "2026-12-10T09:15:20Z",
  "terminal": false
}
```

`phase` runs `accepted` -> `preflight` -> `stopping` -> `backing_up` -> `installing` ->
`starting` -> `ready` -> `succeeded`, or ends in `failed` with `failed_phase` and `message`.
A job whose heartbeat stops is reconciled to `failed` (`failed_phase: "interrupted"`).

---

## `GET /api/quota`

Returns current subscription quota state. This route never performs provider network I/O; it reads the local `quota_snapshots` table (and local plan/tier metadata). Session files are not scanned here — the background poller ingests them. Provider API polling is default-off and happens only through `GET /api/quota/refresh`, the background poller after consent, or `tokdash quota poll`.

`enabled` is the quota master switch (`config.json` `quota.enabled`, default `true`, forced `false` by the `TOKDASH_QUOTA_POLL=0` kill switch). When it is `false` the dashboard renders an *enable quota tracking* card instead of provider data. `poll.interval` is the **effective** interval in seconds and `poll.interval_source` is one of `env` / `config` / `default`.

**Response shape**
```json
{
  "providers": {
    "codex": {
      "network_enabled": false,
      "plan": "pro",
      "buckets": [
        {"bucket": "5h", "bucket_label": "5-hour window", "used_percent": 25.0, "resets_at": 1782910800}
      ]
    },
    "claude": {
      "network_enabled": true,
      "plan": "Max 5x",
      "buckets": [
        {"account": "default", "bucket": "session", "bucket_label": "Session", "used_percent": 40.0, "resets_at": 1782910800},
        {"account": "academic", "bucket": "academic_session", "bucket_label": "Session", "used_percent": 12.0, "resets_at": 1782910800}
      ],
      "accounts": [
        {"account": "default", "plan": "Max 5x", "tier": "default_claude_max_5x", "status": "ok", "credential_path": "/home/me/.claude/.credentials.json", "status_detail": null, "status_at": null, "updated_at": 1782910800},
        {"account": "academic", "plan": "Pro", "tier": "default_claude_pro", "status": "ok", "credential_path": "/home/me/.claude-academic/.credentials.json", "status_detail": "stale_token", "status_at": 1782910800, "updated_at": 1782910800}
      ]
    }
  },
  "consent": {
    "credential_scan": false,
    "codex_api": false,
    "claude_api": false,
    "antigravity_api": false,
    "minimax_api": false,
    "kimi_api": false,
    "grok_api": false
  },
  "enabled": true,
  "poll": {
    "enabled": true,
    "network_enabled": false,
    "interval": 1800,
    "interval_source": "default",
    "interval_minutes": 30,
    "interval_choices": [15, 30, 60, 120],
    "last_run": null,
    "kill_switch": false
  }
}
```

Every bucket row carries the `account` it belongs to.

**`accounts`** is additive and lists the accounts a card measures separately: Claude Code
installs (`~/.claude`, plus every `~/.claude-<profile>` sibling with its own
`.credentials.json`) and MiniMax regions. It appears only once a card measures more than one
account, so a single-account card's payload is unchanged, and only for those two providers —
everywhere else the stored account id is a placeholder or a rotating id, and the card measures
one account. The two extra fields `tier` and `credential_path` are Claude's own. Claude's whole
list needs `credential_scan` consent, because which installs exist, and each one's plan, comes
off the filesystem: with consent withheld the stored rows still render, unnamed.

`status` and `status_detail` name the **newest error any of the provider's accounts is still
carrying**, with `status_at` dating it. A card speaks for every credential behind it, so one
broken credential keeps warning about the provider (see
`companion/contract/COMPANION_API.md`); `accounts` is what says whose error it is, and a card
that can read the list prints the notice under that account rather than over the whole card.
Errors clear per account: an account's own newer success retires its error, a success on
another account does not silence it, and a recovered account stops warning the card.
The synthetic account a credential-less failure is filed under is the one exception: nothing
it was asked about ever answered, so it cannot recover by its own answer, and a newer success
on any of the provider's real accounts retires it. Otherwise a credential file missing for one
poll cycle keeps the card reading "couldn't refresh" after the provider recovered. That
exception is decided by whether the account has ever reported a successful API observation,
not by its name: an account named `default` because the credential carried no id of its own
(an Antigravity sign-in with no email on its ID token, every Kimi, Z.ai, OpenCode Go and
Command Code account) is a real account, and its error keeps warning the card until it
answers again.

`status_account` ships beside `accounts` and names which entry the card's `status_detail`
belongs to, or is `null` when it belongs to none of them — a provider whose credentials could
not be read at all records that failure under a synthetic account that is not a credential and
is not listed. It is there because "does any account carry an error" is a different question
with a different answer: a card that cannot read its credentials *and* holds an older
per-account failure would otherwise read as attributed, and an unreadable provider would count
as working. Absent on a single-account card, where the card's error is that account's by
construction.

`plan` stays provider-wide. `providers.claude.plan`, `tier` and `credential_path` describe the
default install where there is one and the measured install where there is not, so an existing
consumer sees what it always did — the per-install plans are in `accounts[].plan`.

**`reset_credits`** is the reset inventory, in one shape for both providers that have it:
`{"available_count": 1, "credits": [{"id": "...", "title": "...", "expires_at": ...}]}`.
Codex's comes from `wham/rate-limit-reset-credits` and passes its credits through as the
server sent them (`expires_at` an ISO string). Claude Code's limit resets come from the same
usage request as its windows (`?cedar_ember=1`). Each credit there is a grant that can be
spent now, with `expires_at` in epoch seconds, `resets_left`, `clears` (the limit types it
refills) and `status: "available"`, soonest expiry first. A Claude account appears only while
it holds at least one reset, and only while those resets came from its newest successful poll:
a poll that answered without the reset block hides them rather than leaving an old count up.
`providers.claude.reset_credits` belongs to the card's primary install (the default install, or
the first install when there is no default), and never falls back to another install's the way
`plan` can. Each install's own copy is on its `accounts[]` entry. That key is absent, not null,
on an install without resets.

A Claude install leaves both `buckets` and `accounts` when it can no longer be polled, which
happens two ways.

**Its config directory is observed to be gone** — a renamed or deleted install, a
`~/.claude-<profile>` sibling or `~/.claude` itself once the sign-in has moved to a sibling.
Absence has to be observed: the test is whether the listing that names the installs (the home
directory, or the paths in `TOKDASH_CLAUDE_PROFILES`) could be read, named at least one
install, and did not name this one.

This is about what this machine holds, not whether the subscription still works. A sign-in
whose token Anthropic has stopped accepting is still a sign-in we have: the install is
polled, it keeps its windows and its `stale_token` warning, and the card says so. Only a
sign-in that is no longer on this machine stops being reported.

**Its sign-in is observed to be gone.** `claude logout` deletes a sibling's
`.credentials.json` and leaves the directory, so the listing still names the install — but a
sibling is only polled while it has that file, so from the logout on nothing refreshes its
window rows and nothing supersedes the error it last recorded, `stale_token` included. A card
that kept those rows would quote numbers that can never be corrected again, and give advice
about refreshing a sign-in that is not there. The default install is exempt: it is polled
whether or not it has a credential, so its own `unavailable` row is what names its state, and
its rows are what drive the consent and "not detected" card.

An install that is present and **merely unreadable right now** keeps its data — a permissions
error on the file, an install directory that cannot be searched. Either can clear on its own,
and the path still holds a file, so the install is still polled; only the two triggers above
stop it. "No sign-in" is asked in the polling rule's own terms, which demand a regular file, so
a directory left where `.credentials.json` was counts as absent: nothing could poll it either.
What neither covers is a credential that vanishes and comes back — an unlink-then-relink, a
dangling symlink, an atomic rename caught mid-flight — which reads as absent and blanks that
install's bars for one poll cycle. Nothing is deleted, so the next cycle restores them.

Nor is anything retired when the answer is unavailable rather than negative: the listing could
not be read, it named no install at all (an unmounted or still-locked home, which is not the
news that every subscription was deleted), or `quota.credential_scan` consent is off.

Neither rule deletes anything. Retirement hides stored rows from the current card, so an
install that signs in again, or reappears, has its windows back on the next poll; history is
unaffected either way.

What membership measures is directory presence, not the name a directory is given on this run.
`CLAUDE_CONFIG_DIR` reassigns account names around whichever install it points at — aim it at
`~/.claude-academic` and that install becomes `default` while `~/.claude` becomes `claude` — so
an install is recognised under every name it could have been stored under, and changing the
variable does not retire the install it renamed.

Row age is deliberately not part of any of this: it cannot tell a removed install from a
provider nothing has polled lately, and since Claude API polling is opt-in the second case is
the common one.

## `GET /api/quota/history`

Returns stored quota utilization points and derived consumption deltas.

**Query parameters**

| Name | Type | Required | Default | Description |
|---|---|---|---|---|
| `providers` | comma-separated string | no | all | Filter providers, e.g. `codex,claude` |
| `granularity` | `hour` or `day` | no | `hour` | Period used to aggregate consumption deltas |
| `start` | integer epoch seconds | no | – | Inclusive lower bound |
| `end` | integer epoch seconds | no | – | Inclusive upper bound |
| `max_points` | integer | no | `300` | Max points per series; series longer than this are evenly downsampled, always keeping the most recent point. Must be a positive integer. |

History series are unified per `(provider, bucket)`: a Codex session row (account `default`) and an API row (real account id) for the same window merge into one series, keeping the freshest point on a timestamp collision. MiniMax uses region-qualified bucket IDs so global and mainland-China Token Plans remain separate series, and a `~/.claude-<profile>` install qualifies its windows the same way (`academic_session`) so two Claude subscriptions stay two series. Series are always bounded by `max_points` (points and consumption deltas are downsampled independently).

## `POST /api/quota/consent`

Persists the separate local-credential-read consent (`credential_scan`) and per-provider quota API **network** consent to `<data_dir>/config.json`. Network polling requires both `credential_scan=true` and the matching provider flag. **Write-gated** like all mutations. `TOKDASH_QUOTA_POLL=0` remains a hard kill switch.

**Request**
```json
{"credential_scan": true, "codex_api": true, "minimax_api": true, "kimi_api": true, "grok_api": true, "commandcode_api": true}
```

**Response**
```json
{"consent": {"credential_scan": true, "codex_api": true, "claude_api": false, "antigravity_api": false, "minimax_api": true, "kimi_api": true, "grok_api": true, "commandcode_api": true}}
```

## `POST /api/quota/settings`

Persists the quota master switch and background poll interval to `<data_dir>/config.json` (`quota.enabled` and `quota.poll_interval_minutes`). Both fields are optional. **Write-gated** like all mutations. A `poll_interval_minutes` outside `[15, 30, 60, 120]` returns `400`.

**Request**
```json
{"enabled": true, "poll_interval_minutes": 30}
```

**Response**
```json
{"enabled": true, "config_enabled": true, "poll_interval_minutes": 30, "interval": 1800, "interval_source": "config"}
```

## `GET /api/quota/refresh`

Runs an immediate network poll for consented providers and stores snapshots in the local usage DB. This only reads providers' usage endpoints (no quota is consumed), so it is served as `GET`, not write-gated, and works over Tailscale Serve/WSL/any forward — see [`SECURITY.md`](../SECURITY.md#quota-refresh-and-update-check-are-read-only-gets). It is still rate-limited with a 60 second cooldown (`429`). It never refreshes provider tokens; expired tokens produce stale-token snapshots. Returns `409` when quota tracking is disabled (master switch off or `TOKDASH_QUOTA_POLL=0`).

**Response**
```json
{"snapshots": 3, "inserted": 3}
```

---

## `GET /api/usage`

Aggregated token usage and cost across all configured tools.

**Query parameters**

| Name | Type | Required | Default | Description |
|---|---|---|---|---|
| `period` | string | no | `"today"` | See [Period parameter](#period-parameter) |
| `date_from` | string | no | – | Start date (`YYYY-MM-DD`). Overrides `period` when paired with `date_to`. |
| `date_to` | string | no | – | End date (`YYYY-MM-DD`). |

**Response fields**

| Field | Type | Description |
|---|---|---|
| `period` | string | Period that was queried |
| `total_tokens` | int | Total tokens across all tools |
| `total_cost` | float | Total cost in USD |
| `total_messages` | int | Total assistant/user message count |
| `sparkline` | object\|null | Matching local-time buckets from the same aggregation as the totals; hourly for one calendar day, daily for 2–31 days, monthly for 32–366 days, `null` for longer or unsupported windows |
| `by_tool` | object | Per-tool aggregates: `{ tool_name: { tokens, cost } }` |
| `apps` | object | Per-app detailed breakdown (includes `tokens_in`, `tokens_out`, `tokens_cache`, `cost`, `messages`, `models[]`) |
| `coding_apps` | object | Same shape as `apps`, filtered to coding tools (excludes browser/research tools) |
| `coding_models` | array | Flat list of models from coding apps, each tagged with `source` |
| `top_models` | array | First five entries of `combined_models` |
| `top_models_by_cost` | array | The five costliest models, ranked by cost |
| `openclaw_models` | array | OpenClaw-specific model breakdown |
| `combined_models` | array | All models from all sources, merged |
| `comparison` | object | Comparison vs previous period: `tokens_prev`, `cost_prev`, `messages_prev`, `tokens_pct`, `cost_pct`, `messages_pct`. For an explicit `date_from`/`date_to` the prior period is the equal-length range ending the day before `date_from`, which can land wholly or partly before the first recorded session; a `tokens_pct` over +1000% usually means exactly that, so a consumer printing a delta should bound what it prints |
| `timestamp` | string | ISO 8601 timestamp when the response was generated |

**Model ordering**

Every model array in this response -- `coding_models`, `top_models`,
`openclaw_models`, `combined_models`, and each `apps[].models` -- is ordered by
**total tokens, descending**, with cost and then name breaking ties. `/api/insights`
uses the same ordering for its `models` facet.

`top_models_by_cost` is the one exception: it is ordered by **cost, descending**,
with tokens and then name breaking ties. It is served rather than left to the
caller because it cannot be derived from `top_models` -- the five biggest models
need not contain the five costliest, so a client holding only the token podium
has no way to compute the spend one. Both podiums are drawn from the same
`combined_models` list.

These arrays were ordered by cost in earlier versions, against what this table
said. Tokens and cost usually rank models the same way over a week or a month,
which is why the mismatch was easy to miss; over a year, where a cheaper model
can out-work a pricier one, they diverge. For the spend ranking beyond the top
five, sort `combined_models` client-side.

`sparkline` has `{granularity: "hour"|"day"|"month", buckets: [...]}`. Each sparse bucket
contains `key` (`YYYY-MM-DDTHH`, `YYYY-MM-DD`, or `YYYY-MM`), `tokens`, unrounded `cost`,
`messages`, `input` (including cache writes), `cache` (cache reads), and `models`
(canonical model name to tokens). It uses the headline's pricing and message
counting rules. Model visibility is evaluated across the selected range: a
tokenless bucket retains its fees and messages when that model has visible
token usage elsewhere in the range. A missing bucket at or before `timestamp`
means zero recorded usage; a future bucket is unknown. Hourly responses also provide `keys` listing
the clock hours that exist on that date. Repeated hours are combined; an hour
skipped by a clock change is unavailable. Cache rate is `cache / (input + cache)`;
no prompt input is unavailable. The Overview's hourly cache-rate sparkline draws
smooth dashed bridges across one or two known zero-prompt hours between measured
anchors. This only changes the drawing: those hours remain unavailable, measured
counts and the token-weighted headline stay unchanged, and unknown coverage,
skipped clock hours, longer gaps and future hours remain blank.
Monthly buckets contain only the selected portion
of each local calendar month; a 366-day window has at most 13 buckets. The
current month is partial, and leap days and clock changes retain real elapsed
time for agent durations.
The Overview fixes the Top Model for the whole range and plots that model's
bucket tokens. These buckets do not depend on the annual Stats snapshot, and
travel in the existing cached response without another API call or source scan.
Displayed range costs use decimal half-even cent rounding after an eight-decimal
normalization of binary summation noise. Model and bucket costs stay unrounded;
changing the grouping resolution cannot flip an exact half-cent total.

**Per-app object shape**

```jsonc
{
  "tokens": 45990135,        // total tokens
  "tokens_in": 7786995,      // input tokens (non-cache)
  "tokens_out": 375005,      // output tokens
  "tokens_cache": 37828135,  // cache READ tokens only
  "cost": 39.52,             // USD
  "messages": 566,
  // cache WRITE tokens are billable input, so they are inside `tokens_in`
  // above (compute.py: `tokens_in = input_raw + cacheWrite`,
  // `tokens_cache = cacheRead`). `cache_hit_rate` divides `tokens_cache` by
  // `tokens_in + tokens_cache` for that reason.
  "models": [
    {
      "name": "anthropic/claude-opus-4-7",
      "tokens": 23980934,
      "tokens_in": 1468105,
      "tokens_out": 233771,
      "tokens_cache": 22279058,
      "cost": 26.15,
      "messages": 196
    }
  ]
}
```

**Example**
```bash
curl -s http://127.0.0.1:55423/api/usage?period=today | jq '{total_tokens, total_cost}'
# { "total_tokens": 71091234, "total_cost": 56.4 }
```

---

## `GET /api/tools`

Per-tool breakdown limited to coding apps (excludes auxiliary tools like browser/research).

**Query parameters**

| Name | Type | Required | Default |
|---|---|---|---|
| `period` | string | no | `"today"` |

**Response fields**

| Field | Type | Description |
|---|---|---|
| `total_tokens` | int | Sum across coding tools |
| `total_cost` | float | Sum in USD |
| `total_messages` | int | Message count |
| `apps` | object | Same per-app shape as `/api/usage` `apps` field |

---

## `GET /api/sessions`

List of sessions for a specific tool.

**Query parameters**

| Name | Type | Required | Default | Description |
|---|---|---|---|---|
| `tool` | string | **yes** | – | Session tool name. Accepted values are the ones registered in `SESSION_TOOLS` (`src/tokdash/sessions.py`) -- the enumeration lives with the code, not here |
| `period` | string | no | `"today"` | See [Period parameter](#period-parameter) |
| `date_from` | string | no | – | Start date (`YYYY-MM-DD`) |
| `date_to` | string | no | – | End date (`YYYY-MM-DD`) |
| `include_review_sessions` | boolean | no | `false` | Include Codex review / auto-permission sessions (hidden by default) |
| `refresh` | boolean | no | `false` | Bypass the response cache |

Session responses are invalidated when source file signatures change, including SQLite WAL sidecars. Fixed database inventories (including Hermes) are checked on each request. Transcript-tree inventories reuse their last successful scan for `TOKDASH_SIG_TTL` (default 5 seconds), then refresh in the background; the next request after a changed inventory is published fetches fresh session data. `refresh=true` checks the inventory immediately. Unchanged inputs continue to use the response cache.

**Response fields**

| Field | Type | Description |
|---|---|---|
| `tool` | string | Echo of tool param |
| `tool_label` | string | Human-readable name (e.g. `"Claude Code"`) |
| `period` | string | Period queried |
| `latest_session` | object | Most recent session (same shape as items in `sessions[]`) |
| `sessions` | array | All sessions in the period, sorted by `last_seen_at` desc |

**Costs**

`cost` is calculated when the response is built, from the billing inputs stored
per turn (model, fresh input, cache reads, cache writes, output) and the pricing
database this process has loaded. Two Tokdash builds sharing one usage database
each report under their own pricing.

Editing a rate reprices `codex`, `claude` and `kimi` without rereading any
source log: those are the tools whose parsed sessions are cached in the usage
database, and pricing is no longer part of the signature that invalidates a
cached row. `opencode`, `pi_agent` and `mimo` are read live from their own
databases and logs on each cold request, keyed on the pricing signature among
others, so a rate edit does make them reread.

Non-zero provider-reported costs from OpenCode, Pi and Mimo are kept verbatim —
Pi from `usage.cost.total`, the other two from the message's `cost`. They are the
provider's own figures, so no rate edit moves them. Zero means the provider
reported nothing (plan and subscription accounts), and those turns are estimated
from rates like any other. Qoder CLI credit rows behave the same way in Sessions:
their cost is the transcript's credits at the estimated `QODER_USD_PER_CREDIT`
rate, fixed at parse time and never repriced; token-only qoder_cli turns price
from the DB like everyone else's.

Rows written before turns carried billing inputs — including rows kept by
`TOKDASH_USAGE_DB_DURABLE` after their source log disappeared — are priced from
their stored totals instead. That reproduces the same number under any rates,
because every cached source billed a turn as
`get_cost(model, tokens_in, tokens_out, tokens_cache, 0)`, but it cannot separate
a Claude or Kimi cache write from fresh input again. If a provider ever prices
those apart, only reparsing those logs restores the distinction; a durable row
whose log is gone keeps the combined figure.

Codex is the exception: it bills under `provider/model` and stores the bare
name, and the pricing file keys some aliases by provider, so its rows from
before that change are reparsed once rather than reused. A durable Codex row
whose log is already gone cannot be, and prices under the bare model name — if
that name later gets a provider-specific rate, that row keeps the unqualified
one.

**Session object shape**

```jsonc
{
  "tool": "claude",
  "session_id": "5a8aafce-67f6-4e08-8963-c01eebf9f520",
  "project": "howard",
  "model": "claude-opus-4-7",
  "token_events": 14,         // number of recorded API calls
  "tokens_in": 72528,
  "tokens_cache": 1136969,
  "tokens_out": 6161,
  "tokens_reasoning": 0,
  "tokens": 1215658,           // sum of in + cache + out + reasoning
  "cache_ratio": 0.9353,       // tokens_cache / tokens (0.0–1.0)
  "cost": 1.085,
  "started_at": "2026-05-21T20:41:54.357000+00:00",
  "last_seen_at": "2026-05-21T20:44:22.891000+00:00"
}
```

---

## `GET /api/output-speed`

Reads the separate disposable `output_speed.sqlite3` timing cache. A cold or stale
request queues a resource-bounded worker process and returns immediately with
build metadata and any last-good rows. Native SQLite inputs remain read-only. It serves the standalone
**Model output speed** page under **Intelligence**, using the dashboard's top date
range controls. Opening Overview or Usage Report does not request this endpoint.

| Parameter | Default | Description |
|---|---|---|
| `view` | `across-models` | `across-models`, `trend` or `time-of-day` |
| `period` | `year` | Standard period resolver, unless explicit dates are provided |
| `date_from`, `date_to` | — | Inclusive date range; supply both as `YYYY-MM-DD` |
| `source` | — | Optional comparison filter; required for `time-of-day` |
| `model`, `measurement_kind`, `token_basis` | — | Required with `source` for `time-of-day` |
| `bucket` | `auto` | `trend` only: `auto`, `hour`, `day`, `week`, `month` or `quarter`. A size the window does not offer falls back to `auto` |
| `refresh` | `false` | Queue a lightweight usage/ownership synchronization followed by a timing build; avoids full usage-report aggregation |
| `cache_only` | `false` | Read the published snapshot without queuing work, even if inputs changed; takes precedence over `refresh` |
| `include_request_windows` | `true` | Include measurements containing the initial wait. The dashboard sends `false` by default; its Settings toggle opts in. Applies to all speed views and combined totals. The API default preserves existing clients. |

Across-model responses contain `rows`, grouped by source, normalized model, measurement kind
and token basis, and `source_status` for tools with usage but no measured speed.
Each measured row includes additive `speed_tokens`, `speed_ms`, `speed_calls`,
`output_tok_per_s`, `eligible_calls`, `coverage`, measured timestamps and day counts.
The rate is `1000 * SUM(speed_tokens) / SUM(speed_ms)`. Rates from individual calls
are never averaged. Unmeasured throughput is absent or `null`, and empty hours are
`null`, rather than zero.

The dashboard defaults to **generation windows** (响应窗口): `server_decode`,
`post_first_token`, and `response_window`. These omit the initial wait, though
their clocks differ: a provider decode clock, a duration minus TTFT, and recorded
model-output clocks remain separate measurement kinds. In Settings, **Include
whole-request measurements** also shows `request_window`, which includes the
initial wait, and reveals timing labels. This preference is saved in the browser.
Filtering happens before combined busy-time unions and trend aggregation;
eligible-call counts still include all eligible responses, so coverage does not
increase merely because a measurement kind is hidden. A harness with only
whole-request timing has no default speed row; enabling the setting reveals it.
Across-model payloads list filtered measurements in `hidden_request_windows`
(`source`, `model`, `speed_calls`), separately from missing-timing statuses. The
dashboard retains their harness pills and offers a localized settings action
when those hidden measurements explain an empty view.

That rate is **per stream**: each response contributes its own duration, so responses
running at the same time never add up. Every row also carries the **combined** rate,
the output per wall-clock second while at least one of the row's responses was in
flight: `busy_ms` is the union of the responses' intervals, `combined_tok_per_s` is
`1000 * SUM(speed_tokens) / busy_ms`, `parallelism` is `SUM(speed_ms) / busy_ms` (so
combined = per stream × parallelism), and `peak_in_flight` is the most responses
running at one moment. A response's interval comes from its stored timestamp and
duration: OpenCode, KiloCode and mimo store the start of their window, the other
readers the end. Claude Code stores a request's first content-block write, which
is neither end of a multi-block window, so it also records where each window
opened and its interval is exact. `models` merges each normalized model across every harness that
measured it, with `sources`, `measurement_kinds` and `token_bases`, summed
`speed_tokens`/`speed_ms`/`speed_calls`, `eligible_calls` and `coverage`, and busy time
taken over all of those harnesses at once. It has no pooled per-stream rate, because
its harnesses may time responses in different ways.

Trend responses lay the same responses out over time. `offered_buckets` lists the
sizes the window supports, each with its bucket count: a size is offered when the
window holds at least two buckets of it, no more than its cap (hourly 36, daily 45,
weekly 40, monthly 36, quarterly 24) and at least its minimum span (1, 2, 8, 60 and
184 days). `auto_bucket` is the finest offered size, and `granularity` is the size
actually used. `buckets` lists them oldest first: Monday-start weeks, calendar months
and quarters, each clipped to the window (`key`, `from`, `to`, plus `hour` when
hourly). `series` has one entry per comparison key, with `per_stream`, `combined`,
`parallelism` and `calls` arrays aligned to `buckets`. `model_series` holds the
per-model merges, with no `per_stream` array. Each also has `hours`, the same arrays
over the 24 local hours of the day, from the same read. A bucket's busy time is the
union of its own responses; empty buckets are `null`.

Each `series` entry, and its `hours`, also has `spread`: `p10`, `p25`, `p50`, `p75`
and `p90` arrays aligned like `per_stream`. They are duration-weighted quantiles of
the bucket's per-response rates, the rate below which that share of the bucket's
generation time ran; `per_stream` is the duration-weighted mean of the same rates,
so a heavy tail can put it outside its own p10–p90. Rates are taken at the 0.1 tok/s
the page shows, which leaves each quantile exact at that precision.
A bucket with fewer than `spread.min_responses` (30) responses has `null` in every
quantile. `model_series` has no `spread`, since it has no per-stream rate. The
top-level `spread` names the quantiles, the minimum and the weight (`duration`).

Time-of-day responses include `selected_key`, 24 `hourly` buckets and four
`six_hour` buckets, with the same totals and coverage fields. Buckets use the
server's local clock. `days_with_measurements` counts distinct measured dates;
the observed span does not imply complete logging between its endpoints.

`measurement_generation` names the accounting generation of the latest
publication. A model view is ready when no timed input has changed since it was
read. Each input records the usage store's state for its file (or the identity of
a native database) and the timing contract, so readiness does not depend on the
requested dates or on usage that landed in other inputs. One model build serves
every range, and its job is the same for every range. An input written within the
last `TOKDASH_SPEED_SETTLE_SECONDS` keeps its last timing: the view stays ready,
counts it in `deferred_inputs`, and reads it once it has gone quiet. `refresh=1`
reads it at once. A newer reader or contract never waits. Session views keep
their generation-pinned membership. `cache.publication_revision` increments on
every publication that changed the published snapshot, including native updates
at an unchanged accounting generation; a build with nothing to read keeps it.
Numerators, durations, eligibility and cached
measurement-date bounds are read in one transaction. `cache` contains `state`
(`ready`, `building`, `stale`, `error`), `published_generation`,
`target_usage_generation`, `updated_at`, `job_id`, `completed_inputs`,
`total_inputs`, `pending_inputs` and `deferred_inputs`; input progress fields are
present for jobs and count only the inputs the build reads, while cache-only reads
contain freshness counts. For a model view `pending_inputs` counts changed inputs
waiting to be read. Last-good rows may accompany stale/error
states. Pending inputs are distinct from indexed responses lacking telemetry.
Read failures retain the last successful snapshot; explicit refresh or an input
change permits retry. An empty measurement range is never used to hide failure.

Primary usage schema **13** removes timing columns/index and redundant cached
session timing, and repairs legacy `_speed`, `output_speed` and flat timing fields
in primary usage JSON in bounded batches. It also repairs already-migrated
schema-12 caches without reparsing missing source logs or changing accounting
fields. Ordinary ingestion and Overview do not open the derived database
or invoke timing helpers. Existing primary pages become reusable; migration does
not automatically compact the SQLite file. Timing reader versions are independent
of pricing and ordinary parser identities. Derived schema is **4**, speed API
contract **7**, and measurement contract **3**. Schema 4 adds `speed_start`, where a
window opened, for readers whose stored timestamp is neither end of it (Claude
Code); an existing cache gains the column in place, and the worker rebuilds the
covering report index once at its next publication.
Publication identity **3** retires older model-window completion markers without
discarding valid timing rows. Date windows no longer certify anything, and the
worker drops any a previous version left. An input that never recorded its usage
state is read once more and records it, reusing its timing when the file is
unchanged. Session builds check only their own inputs, so they leave a model view
waiting for the rest; a source-filtered model build likewise reads only its source.

The separate single-flight worker synchronizes lightweight file ownership before
extracting whole contributing files. It uses canonical `(source, entry_key)`
ownership, including forks and copies, and atomically replaces only changed
contributing input populations and memberships. Unrelated published responses
remain in place. Unchanged native full populations can satisfy a session request
without staging their history; selected native overlays use the membership index.
Session completion and errors remain scoped to their inputs. A mixed session batch
still queues its unaffected sessions when another scope has a suppressed failure.
For native batches, recorded `session:<id>` failure ownership applies only to that
session, including when other sessions use the same harness. A `native:all`
failure applies to that harness's database population. Final validation records
the input being checked, its attempted signature and the pinned accounting
generation; transaction/publication errors use job context instead.
Native DB/WAL identities include path, device, inode, mtime and size;
SHM is excluded. Native measurement bounds are cached with the index instead of
scanning native JSON on range changes. A session refresh overlays only that
session on any stale full native population; unrelated last-good rows and their
original signatures remain pending. Removed databases retire their rows. A
verified current full index can satisfy a session request; a stale full index
cannot suppress that session's bounded read. A model build reads a changed native
database once it has settled, and that full publication supersedes partial scopes. Native timing
reader versions are 3; this invalidates only the disposable timing cache.
Native freshness reconciliation shares one signature snapshot across a source's
session scopes and filters unchanged unrelated scopes in SQL. Extraction and
final publication validation still take fresh signatures; final validation
shares each native source's check across its requested scopes. Model builds stage
only the inputs they read.
A scalar covering index serves model/hour
aggregation without scattered reads of wide response identities. The worker
upgrades existing derived caches during atomic publication; requests use a linear
fallback until that index exists. Complete model/hour aggregates are memoized
by publication revision, API/measurement contract, database instance, all filters,
date range and local calendar identity. Identical concurrent reads coalesce. The
process cache retains at most 32 results and 8 MiB of encoded results; freshness,
pending inputs and failure/job metadata remain current separately. Speed connections
have a bounded 16 MiB page cache; ordinary accounting does not allocate it. A
changing input is discarded/pending or
fails the build; it cannot donate timing to a different accounting snapshot.

Manual speed refresh calls this endpoint with `refresh=1`, then follows its job;
it does not call `/api/usage?refresh=1`. Date changes only read/ensure speed.
Visible pages may subscribe to `GET /api/output-speed/jobs/{job_id}/events`
(server-sent JSON status). `GET /api/output-speed/jobs/{job_id}` returns one status
snapshot. Status reads validate the owning process creation identity and make a
crashed worker terminal without another ensure request. A quiet live worker is
never expired by a progress timeout. Windows uses non-destructive process queries;
optional memory telemetry is unavailable where `resource` is absent. Navigation
and hidden documents close subscriptions. There is no global
speed polling or shared report-compute semaphore on this route.

After a job ends, clients re-read with `cache_only=true`, including automatic
hourly/group follow-up requests. This read has `job_id: null` and may show a
stale pinned generation when logs advanced during the build. It never queues a
replacement job, acquires a publication write lock, or creates an absent derived
database. Last-good failures remain errors for the affected scope/version/signature;
unrelated tools and sessions can read and build normally. Explicit opening, range switching
and manual refresh can request work. Explorer terminal re-reads likewise use the
cached batch endpoint without immediately re-ensuring the completed row set.
The UI labels a stale snapshot with no active job as the last successful cached
snapshot. Loading/pending labels identify active builds or unindexed timing;
stale data is not presented as an indefinitely running request.

SQLite publication locks on speed reads/build requests return a retryable **503**
with a Tokdash `detail`, so clients retain route health and use bounded backoff.
Other direct database request errors remain **500**; a lock is not an empty timing
range. Worker failures retain their `error` cache metadata and last-good rows.

| Reader | Measurement kind | Ownership and exclusions |
|---|---|---|
| Kimi | `server_decode` | Counted usage paired with its verified step-end decode duration; existing reader unchanged |
| OMP | `post_first_token` | Same assistant record's duration minus TTFT; existing reader unchanged |
| Codex | `response_window`, `request_window` | The response marker (`token_usage_record`, Codex 0.153+) owns the counted usage snapshot whose usage it matches. The snapshot's running total may trail the marker's by markers no snapshot carried, such as remote compactions. Its window runs from the first model item's start to the last model item's end, minus hosted web-search time inside it. Client tools run alongside the stream or between requests, so they take nothing from it. A response the marker cannot time, one that ends in a tool call or comes from a log before 0.153, is timed from line clocks instead: its output lines pair with the next counted snapshot by order. Where item clocks (0.147+) cover its start, it runs from its first model item's start to its last output line (`response_window`); otherwise it runs from the line that sent its request (`request_window`), so the wait for the first token is included. Each window records where it opened. Collapsed reasoning, unknown items, interruptions, compaction, stream retries, two responses before one snapshot, a first output more than 10 minutes after its request and rates above 3,000 tok/s are excluded |
| dsh | `response_window` | First explicit assistant chunk to the matching usage chunk in the same stream, after the existing `(turn, step, attempt)` fold and seed boundary. Retry-contaminated steps and unfinished attempts are excluded |
| Qwen Code | `post_first_token` | Direct assistant `parentUuid` to unique API-telemetry UUID in the same session/agent; duration minus TTFT. Token/model agreement validates the link. Missing telemetry is normal |
| OpenCode, KiloCode, mimo | `request_window` | Message creation to completion; includes request overhead and awaited tools/retries. Explicit errors, abnormal finishes, absent completion and invalid clocks are excluded; imported mimo messages retain existing exclusion. MiMo `max` ensemble/replay messages are excluded because one clock covers several calls |
| Claude Code | `post_first_token`, `request_window` | One API request is every assistant entry of one message id (one per content block, stamped when the block finished), timed once on the billed message-id row. When the first block is a thinking block carrying `thinkingDurationMs` (Claude Code 2.1.287+), the window runs from that block's stamp minus its duration (the first token) to the last block. Otherwise it runs from the sending user entry, the nearest prompt or tool result up the `parentUuid` chain past attachments, to the last block: prefill and transport are included, awaited tools are not. Requests without a `stop_reason` (interrupted, or subagent logs written before their final usage), API-error placeholders and `<synthetic>` rows are `incomplete`; a window through an API error or model fallback is `retry_contaminated`; one through another request's response, or a sender outside the transcript, is `ambiguous_pair` or `missing_timing` |

Codex and dsh output counters already include reasoning, as do Claude Code's. Qwen's recorded total-token
identity establishes whether its candidate counter includes reasoning or stores it
separately; a positive reasoning counter without that proof stays unmeasured.
The OpenCode family stores disjoint visible-output and reasoning counters, added once.
These new readers use `output_including_reasoning`. Measurement kinds and token
bases remain separate groups, even for the same model.

`source_status` distinguishes `unsupported_reader`, `timing_unavailable`,
`pending_reprocessing` and `read_failure`. A supported source can report pending
rows alongside measured rows while a partial reprocess finishes; it is pending
only for inputs with responses in the requested range, and `usage_rows` then
counts those responses. An input whose file is gone settles instead of staying
pending: it keeps its last read under the current reader version, or else its
responses stay unmeasured. Unsupported readers do not imply that the harness
itself records no timing. Other tools stay in the picker when their usage
intersects the range.

Across-model responses also carry `available_measurement_range`, the earliest
and latest local dates with measured calls anywhere in the cache, or `null` when
none exist. These bounds are independent of the selected range and do not imply
continuous coverage. Empty views offer an explicit action to apply those dates
to the shared top range. The comparison defaults to all measured tools; choosing
a tool without measurements offers a return to all tools. Response contract and
cache version: `7`; measurement contract: `3`; usage schema: `13`. Derived schema
is `4` and publication identity `3`. The separate
derived database uses a partial measured-timestamp index for these endpoint seeks,
including the empty case. It does not scan native JSON for available bounds.

---

## `GET /api/session`

Detailed view of a single session including per-turn breakdown.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `tool` | string | **yes** | Tool name |
| `session_id` | string | **yes** | Session UUID |

**Response fields**

| Field | Type | Description |
|---|---|---|
| `session` | object | Same shape as `latest_session` from `/api/sessions` |
| `turns` | array | Per-turn token + cost records |
| `speed_measurement` | object | Compatibility summary; ordinary detail has no timing measurements. Use `/api/session-speed` for indexed coverage and verdicts |

**Turn object shape**

```jsonc
{
  "turn_index": 1,
  "model": "claude-sonnet-4-6",
  "tokens_in": 23361,
  "tokens_cache": 0,
  "tokens_out": 118,
  "tokens_reasoning": 0,
  "tokens": 23479,
  "cost": 0.0718,
  "timestamp": "2026-05-20T16:02:07.514000+00:00"
}
```

Core turns retain `output_speed` as a nullable compatibility field, normally
`null` on ordinary reads. They also expose `turn_key` where a verified stable
identity exists, and `stream_id`; anonymous path-based identities stay private.
Core detail and lists neither open the timing cache nor start builds. The UI
loads the separate session-speed API independently, allowing core detail to paint
before timing is available.

---

## `POST /api/session-speeds`

Cached aggregation starts from indexed membership for each requested session;
it does not scan all responses belonging to that tool for every visible row.

Cache-only batch summaries for visible explorer rows. The JSON body contains
`sessions: [{tool, session_id}]`, `date_from` and `date_to` (both required). At most
50 keys are accepted and duplicates are collapsed. This read never creates the
derived cache or launches a build. The ordinary `/api/sessions` payload is unchanged.

The response has `schema_version: 1`, `scope: {kind: "date_range", from, to}`,
`measurement_generation` and `sessions`. Each summary includes its tool/session,
`cache_state`, `measurement_status`, nullable `output_tok_per_s`, `speed_calls`,
`eligible_calls`, `coverage`, `partial_model_scope` and model/kind/basis `groups`.
A scalar requires exactly one eligible normalized model and one measured method
and token basis. Other eligible models make the result `mixed`, even if their
timing is missing. Project rows have no scalar speed. Not-indexed/building,
unsupported, indexed-without-timing, stale and read failures remain distinct.

## `POST /api/output-speed/ensure`

Queues or joins the same worker for a bounded visible-session batch. Body and
limit match `/api/session-speeds`, with optional `refresh`. Returns `cache`
metadata including `job_id`; already-ready sessions return without a new job.
Only contributing physical inputs receive timing extraction. Core ownership
synchronization precedes extraction. Collapsed panels dispatch neither batch
reads nor builds. These structured POST operations carry no user configuration
mutation and use the same server-routing authority as GET reads.

## `GET /api/session-speed`

Demand-built session timeline and model-specific aggregates. Required `tool` and
`session_id`; optional paired `date_from`/`date_to` (default **Entire session**),
`model`, `measurement_kind`, `token_basis`, `max_points` (1–1000, default 1000),
`refresh` and `cache_only` (default false). Terminal reloads and their selected
group follow-ups use `cache_only=true` with the same snapshot semantics as model
speed. An absent cache returns pending coverage without creating a database.

Returns `scope`, `cache`, `measurement_generation`, complete `summary`/`groups`,
`series`, `total_responses`, `returned_points`, `bucketed` and `truncated`.
Each point carries nullable stable `call_key`/`turn_key`, stream, recorded order
and clock/basis, model/kind/basis, additive speed totals, rate, eligibility and
verdict. Missing measurements and filtered groups remain explicit null gaps;
`break_before` separates contributing-input boundaries. Concurrent streams stay
separate. Recorded clocks are not inferred decode start/end times. Equal clocks
do not deduplicate responses. Without clocks, clients label response order.
The dashboard's elapsed axis starts at the earliest recorded response in the
session timeline; those timestamp differences position points, never supply the
rate denominator.

Long timelines use ordered additive buckets, with min/max response rates and
last recorded time. Consecutive null responses in one stream may collapse into
one explicit gap marker with `gap_responses`; they never become a zero rate.
Measured buckets never cross gaps, stream, model, method or token-basis
boundaries. If boundaries exceed the point budget, truncation is explicit and
aggregates still cover the full session. Bucket rate is a ratio of token/duration
sums, never a mean of call rates. These points describe response averages, not a
continuous within-response decoder trace. The modal reuses one Chart/Responses
panel; the explorer uses the selected top-date range.

---

## `GET /api/active-time`

Estimated active time across every session tool, for the Overview KPI. Kept
separate from `/api/usage` because it reads every supported session source.

**Query parameters**

| Name | Type | Required | Default | Description |
|---|---|---|---|---|
| `period` | string | no | `"today"` | See [Period parameter](#period-parameter) |
| `date_from` | string | no | – | Start date (`YYYY-MM-DD`) |
| `date_to` | string | no | – | End date (`YYYY-MM-DD`) |
| `include_review_sessions` | boolean | no | `false` | Include Codex review / auto-permission sessions |
| `refresh` | boolean | no | `false` | Bypass the response cache and recompute, as on `/api/usage`. The dashboard's Refresh button sends this |

**Response fields**

| Field | Type | Description |
|---|---|---|
| `period` | string | Echo of the period param |
| `active_ms` | int | Clock time any agent was working: overlapping sessions *and tools* count once |
| `active_ms_sum` | int | Agent time: per-stream intervals added up, so concurrent agents count separately |
| `sparkline` | object\|null | Same bounded hourly/daily/monthly bucket contract as `/api/usage`, with `{key, agent_ms}` rows whose sum equals `active_ms_sum`; intervals crossing a bucket boundary are split |
| `comparison` | object\|null | The same two figures for the previous window and the percentage change: `{active_ms_prev, active_ms_sum_prev, active_ms_pct, active_ms_sum_pct}`. A percentage is `null` when the previous window is empty, and the whole object is `null` if that window could not be read |
| `by_tool` | object | Per-tool `{tool_label, session_count, active_ms, active_ms_sum}` |
| `unavailable_tools` | array | Tools that could not be read or summarized for this window (excluded from the totals, so the rest still answer) |
| `active_gap_cap_ms` | int | Idle cap in effect (`TOKDASH_ACTIVE_GAP_CAP_SECONDS`) |
| `active_time_estimated` | bool | Always `true` — see the method below |
| `active_time_method` | string | `"capped-inter-event-gap"` |
| `include_review_sessions` | bool | The effective setting applied, param or server default |
| `timestamp` | string | ISO 8601 time the payload was computed |

Both figures are estimates: each gap between a stream's token events counts up to
the idle cap, so a short pause reads the same as work and one long operation is
truncated at the cap. Nothing precedes a stream's first event, so it is timed
from the user prompt that started it, capped the same way, wherever the source
logs that prompt; a source that logs none still measures a one-event session as
zero. Sources that stamp a turn when its call started (OpenCode, Kilo Code, Mimo,
OpenClaw, MiniMax Code) are timed to the instant the call finished. The same
fields appear per tool in `/api/sessions` under `summary`, and per session in
`sessions[]`, where the union is over that session's agent streams only.

`comparison` covers the window immediately before this one — the previous day,
month or N days, or for an explicit `date_from`/`date_to` the range of equal
length ending where it begins. That is the same window `/api/usage` compares
against, so the runtime delta on the Overview means what the token, cost and
message deltas beside it mean. Computing it aggregates a second window; the
response cache makes that a per-window cost rather than a per-request one.

```jsonc
{
  "period": "week",
  "active_ms": 331980000,       // 92h 13m of clock time
  "active_ms_sum": 494880000,   // 137h 28m of agent time
  "comparison": {               // the week before, on the same terms
    "active_ms_prev": 298620000,
    "active_ms_sum_prev": 421200000,
    "active_ms_pct": 11.2,
    "active_ms_sum_pct": 17.5
  },
  "by_tool": {
    "codex": {"tool_label": "Codex", "session_count": 38, "active_ms": 273780000, "active_ms_sum": 332820000}
  },
  "unavailable_tools": [],
  "active_gap_cap_ms": 300000,
  "active_time_estimated": true,
  "active_time_method": "capped-inter-event-gap",
  "include_review_sessions": false,
  "timestamp": "2026-08-14T14:31:05.412000"
}
```

---

## `GET /api/habits`

Session habits for the Report tab's **Session habits** panel ([issue #97](https://github.com/JingbiaoMei/Tokdash/issues/97)):
how sessions are shaped, how close their prompts ran to a context window the harness
recorded, and how much of each harness's prompt came from cache, plus a few observations
from fixed thresholds. Everything is computed locally from the session records the
Sessions tab and `/api/active-time` already read; nothing new is collected and nothing
leaves the machine.

The route is separate from `/api/active-time` so the Overview never pays for it. The Report
asks for it last, once its own `/api/insights` and `/api/active-time` requests have answered
for the same window. It is not warmed at startup.

**Query parameters**

| Name | Type | Required | Default | Description |
|---|---|---|---|---|
| `period` | string | no | `"today"` | See [Period parameter](#period-parameter) |
| `date_from` | string | no | – | Start date (`YYYY-MM-DD`) |
| `date_to` | string | no | – | End date (`YYYY-MM-DD`) |
| `include_review_sessions` | boolean | no | server default | Include Codex review / auto-permission sessions. The Report sends `true`, as it does for `/api/active-time`, so both count the same sessions |
| `refresh` | boolean | no | `false` | Bypass the response cache and recompute |

**Response fields**

| Field | Type | Description |
|---|---|---|
| `schema_version` | int | `1` |
| `range` | object | The window actually read; see [the `range` block](#unrecognised-periods-and-the-range-block) |
| `timezone` | string | Server-local zone the active days are cut in, as on `/api/insights` |
| `include_review_sessions` | bool | The effective setting applied |
| `thresholds` | object | Every threshold the observations use: `context_high_share` (0.8), `cache_low_share` (0.5), `cache_min_prompt_tokens` (1,000,000), `max_observations` (4). Defined once in `habits.HABIT_THRESHOLDS`; the dashboard prints these values rather than its own copy |
| `overall` | object | Session shape across every tool (see below) |
| `by_tool` | array | The same shape per session tool, with `tool` and `tool_label`, most sessions first |
| `models` | array | One row per (tool, model) the window's sessions used, most sessions first (see below) |
| `observations` | array | At most `max_observations` items, context first, then cache (see below) |
| `unavailable_tools` | array | Session tools that could not be read for this window; the rest still answer |
| `timestamp` | string | ISO 8601 time the payload was computed |

**Session shape** (`overall` and each `by_tool` row)

| Field | Description |
|---|---|
| `session_count` | Sessions with at least one token event in the window. With the same `include_review_sessions`, this equals the matching `session_count` in `/api/active-time` |
| `active_days` | Local calendar days on which those sessions recorded a token event |
| `sessions_per_active_day` | `session_count / active_days`, two decimals; `null` with no sessions |
| `events` | `{median, p75}` of token events (recorded model calls, the Sessions tab's `token_events`) per session; `null` with no sessions |
| `single_event_sessions` | Sessions with one token event |
| `active_ms` | `{median, p75}` of per-session active time, the estimate `/api/active-time` uses; `null` with no sessions |
| `prompt_tokens` | Sum of `tokens_in + tokens_cache` over the window's turns |
| `cache_read_tokens` | Sum of `tokens_cache` (cache reads) |
| `cache_share` | `cache_read_tokens / prompt_tokens`, the ratio the Overview's Hit % prints, on each source's own normalised buckets (`tokens_in` already folds cache writes in). `null` when no cache read was recorded at all, rather than `0`: several sources never split cache reads out |

Quantiles use linear interpolation between the two nearest values (numpy's default method).

**Model rows** (`models[]`)

| Field | Description |
|---|---|
| `tool`, `tool_label`, `model` | The harness and the model as its turns name it |
| `sessions` | Sessions in the window with at least one turn on this model |
| `prompt_tokens`, `cache_read_tokens`, `cache_share` | As above, over this model's turns |
| `context_window` | The context window the harness recorded beside its usage for this model (the most common one, larger on a tie), or `null` when none was recorded |
| `context_windows_seen` | How many distinct recorded windows the measured sessions ran at |
| `measured_sessions` | Sessions with at least one turn carrying a recorded window |
| `peak_share` | `{median, p75, max}` over measured sessions of the session's largest prompt (`tokens_in + tokens_cache` of one turn) divided by that turn's recorded window, four decimals; `null` when no session was measured |
| `sessions_over_threshold` | Measured sessions whose `peak_share` reached `context_high_share`; `null` when none was measured |

Only a window the harness itself recorded is used. There is no table of advertised
context windows, and the pricing database carries none, so a model whose harness records
no window has no utilisation figure at all rather than one computed against a guessed
denominator. Today that is **Codex**, whose `token_count` events carry
`info.model_context_window`. The window rides on each stored Codex session turn as a
private field (never part of `/api/session` output). The Codex session parser version was
not bumped for it, so sessions stored by an earlier build gain the window when their rollout
is next parsed and count as unmeasured until then.

**Observations** (`observations[]`)

| `kind` | Fields | Rule |
|---|---|---|
| `context_high` | `tool`, `model`, `sessions`, `measured_sessions`, `threshold` | A (tool, model) row with at least one measured session whose `peak_share` ≥ `context_high_share` |
| `cache_low` | `tool`, `cache_share`, `prompt_tokens`, `threshold` | A tool with recorded cache reads, at least `cache_min_prompt_tokens` prompt tokens, and `cache_share` < `cache_low_share` |

Context observations sort by `sessions` descending, cache observations by `prompt_tokens`
descending; ties break on names. A consumer should skip a `kind` it does not know.

**Caching.** Keyed like `/api/active-time`: per window and review setting, stamped with
the capture day while the window is open, and kept indefinitely once it has closed. The
response carries `response_cache` (`status`, `served_from_cache`, `age_seconds`) so the
Report can re-read once when it was served a stale entry.

**Fixture mode.** Under `--dev-fixture dense` the route invents sessions (with the same
per-tool counts as the fixture's `/api/active-time`) and folds them with the production
`habits.fold_habits`; real session history is never read.

```jsonc
{
  "schema_version": 1,
  "range": {"period_requested": "today", "period_resolved": "custom", "from": "2026-12-01", "to": "2026-12-10", "days": 10, "recognized": true},
  "thresholds": {"context_high_share": 0.8, "cache_low_share": 0.5, "cache_min_prompt_tokens": 1000000, "max_observations": 4},
  "overall": {
    "session_count": 71, "active_days": 10, "sessions_per_active_day": 7.1,
    "events": {"median": 21.0, "p75": 39.0}, "single_event_sessions": 6,
    "active_ms": {"median": 846000, "p75": 2100000},
    "prompt_tokens": 103708412, "cache_read_tokens": 82690212, "cache_share": 0.7973
  },
  "by_tool": [{"tool": "codex", "tool_label": "Codex", "session_count": 19, "...": "..."}],
  "models": [
    {"tool": "codex", "tool_label": "Codex", "model": "gpt-5.5", "sessions": 14,
     "prompt_tokens": 25528012, "cache_read_tokens": 23126405, "cache_share": 0.9059,
     "context_window": 272000, "context_windows_seen": 1, "measured_sessions": 14,
     "peak_share": {"median": 0.2341, "p75": 0.3388, "max": 0.8712}, "sessions_over_threshold": 1},
    {"tool": "claude", "tool_label": "Claude Code", "model": "claude-opus-4-7", "sessions": 23,
     "prompt_tokens": 19724021, "cache_read_tokens": 18620579, "cache_share": 0.9441,
     "context_window": null, "context_windows_seen": 0, "measured_sessions": 0,
     "peak_share": null, "sessions_over_threshold": null}
  ],
  "observations": [
    {"kind": "context_high", "tool": "codex", "model": "gpt-5.5", "sessions": 1, "measured_sessions": 14, "threshold": 0.8},
    {"kind": "cache_low", "tool": "kimi", "cache_share": 0.3059, "prompt_tokens": 6195877, "threshold": 0.5}
  ],
  "unavailable_tools": [],
  "timestamp": "2026-12-10T12:44:03.118000"
}
```

---

## `GET /api/codex/sessions`

Convenience wrapper for Codex sessions. Equivalent to `/api/sessions?tool=codex`.

**Query parameters**

| Name | Type | Required | Default |
|---|---|---|---|
| `period` | string | no | `"today"` |
| `include_review_sessions` | boolean | no | `false` (Codex review / auto-permission sessions hidden by default) |
| `refresh` | boolean | no | `false` |

---

## `GET /api/codex/session`

Convenience wrapper for a single Codex session. Equivalent to `/api/session?tool=codex&...`.

**Query parameters**

| Name | Type | Required |
|---|---|---|
| `session_id` | string | **yes** |

---

## `GET /api/openclaw`

OpenClaw-specific model breakdown (aggregate). The per-session drill-down lives at `/api/sessions?tool=openclaw`; this endpoint stays the aggregate one.

**Query parameters**

| Name | Type | Required | Default |
|---|---|---|---|
| `period` | string | no | `"today"` |

**Response fields**

| Field | Type | Description |
|---|---|---|
| `total_tokens` | int | Sum across all OpenClaw models |
| `total_cost` | float | Sum in USD |
| `total_messages` | int | Message count |
| `models` | object | `{ model_name: { tokens, tokens_in, tokens_out, tokens_cache, cost, messages } }` |

---

## `GET /api/stats`

Yearly stats aggregation: a contribution grid plus headline totals.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `year` | integer | no | Calendar year to query (`2026` is `2026-01-01` to `2026-12-31`). **Omitted, the window is the trailing 365 days** -- a rolling window ending today, not the current calendar year -- so a consumer that wants a calendar year must send `year` even on 1 January. |

**`stats` fields**

| Field | Type | Description |
|---|---|---|
| `favorite_model` | string | Most-used model, by tokens. Alias of `most_used_model`. |
| `most_used_model` | string | Model with the most tokens in range |
| `highest_cost_model` | string | Model with the highest cost in range — often a different model |
| `total_tokens` | integer | Tokens across the window |
| `messages` | integer | Assistant messages across the window |
| `sessions` | integer | **Deprecated** — a message count, not a session count. Equal to `messages`; read that instead. |
| `current_streak` | integer | Consecutive active days ending today or yesterday (`0` when the streak has lapsed) |
| `longest_streak` | integer | Longest run of consecutive active days in range |
| `active_days` | integer | Days with any recorded usage |
| `total_days` | integer | Span from first to last active day, inclusive |

**`contributions[]` fields**

Each entry is one active day, carrying `date`, `totals`, a full `tokenBreakdown`, a
`sources[]` array (with `modelId` / `providerId`), and `intensity` — a `1`–`4` rank of that
day's token volume against the other active days in the window (`0` only when a day has no
tokens). Being a rank rather than an absolute threshold, it stays meaningful as usage grows;
it is the value a calendar heatmap shades by.

---

## `GET /api/insights`

Fine-grained analytics for report-style consumers — hour-of-day activity, weekday rhythm,
per-project attribution, streaks. Built for a "year in review" page: one request covers
every facet, rather than one request per metric.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `period` | string | no | Window to analyse (default `year`). See [Period parameter](#period-parameter). |
| `date_from` / `date_to` | string | no | Explicit `YYYY-MM-DD` range, instead of `period` |
| `facets` | string | no | Comma-separated facet list. Omitted, returns the default set. An unknown name is a `400`. |
| `include_project_names` | boolean | no | `false` replaces project names with `project-1`, `project-2`, … keeping ranks and volumes but not identities. Default `true`. |
| `refresh` | boolean | no | Bypass the response cache |

**Facets**

| Facet | Contents |
|---|---|
| `hourly` | 24 buckets, plus `peak_hour` and `night_share` (the 22:00–02:00 token share) |
| `weekday` | 7 buckets, plus `peak_weekday` (0 = Monday) |
| `heatmap` | The dense 7×24 grid (168 cells) plus `max_tokens`, for shading |
| `daily` | Per-day totals with the same `intensity` ranking `/api/stats` uses |
| `models` | Ranked by tokens, with `most_used` and `highest_cost` named separately |
| `tools` | Same ranking per source tool |
| `projects` | Token totals per project, plus an `unattributed` bucket |
| `streaks` | `current_streak`, `longest_streak`, `active_days`, `total_days` |
| `firsts` | First/last active day, busiest day and its tokens, peak hour |
| `replay_groups` | One row per hour, tool, model and project, for the year recap: `[day, hour, tool, model, tokens, cost, cache_read, prompt, entries, digest, project_ref]`. `digest` is the sum of the member entries' digests modulo 2^128. `project_ref` is a response-local number, 0 when unattributed or when `projects` is not requested. With `projects` and project names included, `replay_projects` maps each number to its name: `{"1": "tokdash"}` |
| `replay_entries` | The same columns with one row per usage entry. A heavy year can exceed 100 MB; prefer `replay_groups` |

Default set: `hourly`, `weekday`, `heatmap`, `models`, `tools`, `streaks`, `firsts` —
everything the single composite scan already pays for. `daily` and `projects` are opt-in:
`daily` is the largest payload and duplicates `/api/stats`, and `projects` needs a second
scan plus a session-record read.

**Response shape**

```json
{
  "schema_version": 1,
  "range": { "period_requested": "year", "period_resolved": "year", "days": 365, "recognized": true },
  "facets": ["hourly", "streaks"],
  "timezone": "BST",
  "coverage": { "stored_sources": ["claude", "codex"], "live_sources": ["opencode"], "group_count": 8234 },
  "totals": { "tokens": 0, "cost": 0.0, "messages": 0, "entries": 0 },
  "hourly": { "buckets": [], "peak_hour": 11, "night_share": 0.2056, "night_hours": [0, 1, 22, 23] },
  "streaks": { "current_streak": 171, "longest_streak": 171, "active_days": 232, "total_days": 287 }
}
```

**Notes**

- **Timezone.** Hour and day buckets are cut in the server's local zone, reported as
  `timezone`. A machine that changes zone re-buckets its own history; label charts with this
  value rather than assuming UTC.
- **Coverage.** `coverage` lists the sources behind the numbers. Tools that keep their own
  database (OpenCode, KiloCode, Mimo, Zcode, Qoder) are parsed live and appear under
  `live_sources`; everything else is read from the usage database.
- **Attribution.** `projects` maps usage rows to projects through the transcript path
  recorded on each session. Sources whose rows carry no usable path — OpenClaw among them —
  land in `unattributed` rather than being dropped, so the totals still reconcile.
- **Caching.** A window that has closed is cached indefinitely, so a past year is computed
  once and every later request is a cache hit. Only a window including today recomputes.
- **Totals.** `totals` is this scan's own sum over the rows the facets were folded from, and
  it need not equal `/api/usage`'s `total_tokens` for the same window: the two read the store
  through different paths. Print one of them per figure, and compute facet shares against
  `totals` so the rows add up against the number above them.
- **Fixture mode.** Under `--dev-fixture dense` this route answers from the seeded fixture,
  which invents rows and folds them with the same `insights._fold_*` helpers production uses,
  then marks the payload with `fixture`. Real usage history is never read while a fixture is
  active, and the facet shapes are pinned by `tests/api/test_insights_api.py`.

---

## `GET /api/pricing-db`

Returns the **effective** pricing database: the user override under `TOKDASH_DATA_DIR` when
present (it fully replaces the baseline — WYSIWYG editor semantics), otherwise the packaged
baseline. A corrupt override falls back to the baseline (never wipes pricing).

**Response fields**

| Field | Type | Description |
|---|---|---|
| `path` | string | Where edits PERSIST — the override file under the data dir (`<data_dir>/pricing_db.json`) |
| `baseline_path` | string | The read-only packaged baseline (`…/site-packages/tokdash/pricing_db.json`) |
| `baseline_version` | string \| null | The shipped baseline's `version`, reported even when an override is active so a UI can warn when an override has drifted behind newer bundled pricing |
| `source` | string | `"override"` if the data dir override is in effect, else `"baseline"` |
| `data` | object | The effective pricing database (versions, aliases, model rates) |
| `text` | string | Pretty-printed canonical JSON of `data` (trailing newline) — what the editor renders |

> **Trade-off (by design).** Because a saved override **fully replaces** the baseline, it also
> **freezes future bundled pricing updates** for the models it covers until you delete it. This is
> intentional — it keeps the editor WYSIWYG (a deletion stays deleted). Compare `baseline_version`
> against your override's `version` to decide when to re-fork; delete `<data_dir>/pricing_db.json`
> to return to the shipped baseline and resume receiving updates.

The `data` object contains:
- `version` — pricing DB version
- `lastUpdated` — ISO timestamp
- `note` — description string
- `aliases` — `{ alias: canonical_name }` for model name normalization
- `models` — `{ model_name: { input, output, cache_read, cache_write } }` (USD per million tokens)

## `PUT /api/pricing-db`

Saves pricing edits. Body must match the GET response `data` shape (or `{"text": "<json>"}`).
Edits are written to the **override** file under `TOKDASH_DATA_DIR` (never the packaged
baseline), so they survive `tokdash update` (a pip/pipx reinstall) and succeed on a read-only
install. The override fully replaces the baseline once saved (so deletions stick); delete the
override file to revert to the shipped defaults. Returns the same `{path, baseline_path,
baseline_version, source, data, text}` shape as GET (with `source: "override"`).

**Write protection.** As a state-changing endpoint it is gated (returns `403` otherwise):

- the server must be bound to loopback;
- `Host` (and any `Origin`/`Referer`) must be a loopback address in the allowlist, or the
  request must be a Tailscale Serve request from a signed-in user to its own page origin
  (see [`SECURITY.md`](../SECURITY.md#write-protection-model));
- the request must carry a valid `X-Tokdash-Token` (fetch it from `GET /api/csrf-token`).

The dashboard does this automatically. A scripted client must fetch the token first:

```bash
TOKEN=$(curl -s http://127.0.0.1:55423/api/csrf-token | jq -r .token)
curl -s -X PUT http://127.0.0.1:55423/api/pricing-db \
  -H "Content-Type: application/json" -H "X-Tokdash-Token: $TOKEN" \
  -d '{"data": { ... }}'
```

---

## `GET /api/activity-insights`

Returns Codex activity insights derived from usage data.

**Parameters:**

| Parameter | Type | Default | Description |
|---|---|---|---|
| `refresh` | `bool` | `false` | Force a fresh computation, bypassing the cache |

**Response:** `application/json`

```json
{
  "scope": {"tool": "codex", "local": true, "primary_only": true},
  "recorded_chats": {
    "value": 42,
    "coverage": {
      "primary_files": 100,
      "files_with_session_id": 95,
      "legacy_unavailable_records": 5
    }
  },
  "reasoning": {
    "most_used": {"effort": "high", "count": 10, "share": 0.666667},
    "distribution": [
      {"effort": "high", "count": 10, "share": 0.666667},
      {"effort": "medium", "count": 5, "share": 0.333333}
    ],
    "coverage": {
      "identified_turns": 20,
      "known_effort_turns": 15,
      "ambiguous_turns": 3,
      "excluded_records": 2
    }
  },
  "tools": {
    "total_calls": 90,
    "most_used": {"name": "read_file", "count": 50, "share": 0.625},
    "distribution": [
      {"name": "read_file", "count": 50, "share": 0.625},
      {"name": "write", "count": 30, "share": 0.375}
    ],
    "coverage": {
      "named_calls": 80,
      "ambiguous_name_calls": 10,
      "excluded_records": 5
    }
  },
  "timestamp": "2026-10-06T12:00:00+00:00"
}
```

**Caching:** The cache key is scoped to the day. Entries expire on the normal `TOKDASH_CACHE_TTL` (600 seconds by default). Pass `refresh=true` to bypass.

---

## `GET /manifest.webmanifest`

Returns the PWA web manifest for installing Tokdash as a progressive web app.

**Parameters:**

| Parameter | Type | Default | Description |
|---|---|---|---|
| `base` | `string` | none | Optional public URL prefix (e.g. `/tokdash`). The dashboard passes `?base=/tokdash` behind Tailscale Serve. The prefix can also come from `X-Forwarded-Prefix` / `X-Script-Name` or `TOKDASH_PUBLIC_BASE_PATH`. |

**Response:** `application/manifest+json`

```json
{
  "name": "Tokdash",
  "short_name": "Tokdash",
  "description": "OpenClaw + coding tools usage, cost, and activity.",
  "start_url": "/",
  "scope": "/",
  "display": "standalone",
  "background_color": "#F8FAFC",
  "theme_color": "#1E40AF",
  "icons": [
    {
      "src": "/static/icons/icon-192.png",
      "sizes": "192x192",
      "type": "image/png",
      "purpose": "any maskable"
    },
    {
      "src": "/static/icons/icon-512.png",
      "sizes": "512x512",
      "type": "image/png",
      "purpose": "any maskable"
    }
  ]
}
```

Note: `start_url`, `scope`, and icon `src` paths are rewritten to the public base path (e.g. `/tokdash/`) when Tokdash is served behind a proxy that strips the prefix.

---

## `GET /sw.js`

Returns the service worker JavaScript for offline caching and PWA functionality.

**Parameters:**

| Parameter | Type | Default | Description |
|---|---|---|---|
| `base` | `string` | none | Optional public URL prefix (e.g. `/tokdash`). The dashboard passes `?base=/tokdash` behind Tailscale Serve. The prefix can also come from `X-Forwarded-Prefix` / `X-Script-Name` or `TOKDASH_PUBLIC_BASE_PATH`. |

**Response:** `application/javascript`

---

## Integration Example: Claude Code Status Line

> **Ready-made templates:** [`docs/guides/statusline/`](../guides/statusline/) ships a minimal and a full statusline script plus install/config notes. The snippet below is the minimal one, reproduced here for reference.

Tokdash's `/api/usage` endpoint is well suited for embedding daily totals into the Claude Code status line. The snippet below queries today's usage with a 1-second timeout, falls back silently if tokdash is unreachable, and renders a compact summary like `📊 69.9M ($55.64) today`.

### Status line script (`~/.claude/scripts/statusline.sh`)

```bash
#!/bin/bash
input=$(cat)

MODEL=$(echo "$input" | jq -r '.model.display_name')
DIR=$(echo "$input" | jq -r '.workspace.current_dir')

# Fetch tokdash totals — fail silently if unreachable
TOKDASH_STR=""
TOKDASH_JSON=$(curl -s -m 1 "http://127.0.0.1:55423/api/usage?period=today" 2>/dev/null)
if [ -n "$TOKDASH_JSON" ]; then
  TODAY_TOKENS=$(echo "$TOKDASH_JSON" | jq -r '.total_tokens // 0' 2>/dev/null)
  TODAY_COST=$(echo "$TOKDASH_JSON" | jq -r '.total_cost // 0' 2>/dev/null)
  if [ -n "$TODAY_TOKENS" ] && [ "$TODAY_TOKENS" != "0" ]; then
    if [ "$TODAY_TOKENS" -ge 1000000 ]; then
      TOK_FMT=$(awk "BEGIN {printf \"%.1fM\", $TODAY_TOKENS/1000000}")
    elif [ "$TODAY_TOKENS" -ge 1000 ]; then
      TOK_FMT="$(( (TODAY_TOKENS + 500) / 1000 ))k"
    else
      TOK_FMT="$TODAY_TOKENS"
    fi
    COST_TODAY=$(printf '$%.2f' "$TODAY_COST")
    TOKDASH_STR=" | 📊 ${TOK_FMT} (${COST_TODAY}) today"
  fi
fi

echo "[$MODEL] 📁 ${DIR##*/}${TOKDASH_STR}"
```

### Claude Code settings (`~/.claude/settings.json`)

```json
{
  "statusLine": {
    "type": "command",
    "command": "bash ~/.claude/scripts/statusline.sh",
    "refreshInterval": 30
  }
}
```

`refreshInterval` (added in Claude Code 2.1.97) re-runs the script every N seconds so the totals stay live even while you're idle.

### Output

```
[Claude Sonnet 4.6] 📁 myproject | 📊 69.9M ($55.64) today
```

### Notes

- Keep the curl timeout small (`-m 1`) so the status line doesn't stall if tokdash is restarting.
- The `📊 ...` segment is omitted entirely when tokdash returns nothing — no error noise in the status bar.
- For per-tool detail, swap in `.by_tool.claude.tokens` or similar from the same response.
- For weekly/monthly totals, change `period=today` to `period=week` or `period=month`.

---

## Other Integration Patterns

### Shell alias for quick check

```bash
alias tokens-today='curl -s http://127.0.0.1:55423/api/usage?period=today | jq "{tokens: .total_tokens, cost: .total_cost, by_tool}"'
```

### Polling for cost alerts

```bash
#!/bin/bash
# Warn when daily spend crosses $50
COST=$(curl -s http://127.0.0.1:55423/api/usage?period=today | jq -r '.total_cost')
if (( $(echo "$COST > 50" | bc -l) )); then
  notify-send "Tokdash" "Daily spend has exceeded \$50 ($COST)"
fi
```

### Prometheus / metrics scraping

For richer monitoring setups, the `/api/usage` JSON can be parsed by a small exporter sidecar. The `comparison` block gives period-over-period deltas without extra requests.
