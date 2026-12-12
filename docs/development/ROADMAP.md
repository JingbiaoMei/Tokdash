# Tokdash Roadmap / Notes

_Last updated: 2026-12-11_

Status key: ✅ shipped (or merged for the next release, as noted) · 🚧 in progress · ⏳ planned,
not started · 💤 parked

## Goals
- **Easy install**: `pipx install tokdash` + `tokdash setup` (no Docker on the roadmap for now).
- **Easy run**: `tokdash serve` for the dashboard, `tokdash tui` for the terminal.
- **Accurate accounting**: only emit usage when clients provide **explicit** token fields.
- **Safe defaults**: bind to localhost by default; no surprise LAN exposure.

## Open work at a glance

| Item | Status | Tracking |
|---|---|---|
| Companion: tell "Tokdash not running" apart from other connection failures | ✅ | discussion #231, PR #322 (merged; companion 1.2.0) |
| Companion: update the connected backend from inside the app | ✅ | #236, PR #322 (merged; companion 1.2.0) |
| Companion: self-update for direct-download installs (Store installs stay Store-managed) | ✅ | #236, PR #323 (merged; companion 1.2.0 needs the update-signing key) |
| Companion: one-line shell / PowerShell install | ✅ | #236, PR #323 (merged; companion 1.2.0) |
| Companion: macOS Developer ID signing + notarization, Windows Authenticode | ⏳ | [`companion/docs/RELEASE.md`](../../companion/docs/RELEASE.md) |
| Standalone binary install; `tokdash update` and dashboard updates for pipx and binary installs; dashboard updates on macOS/Windows | ⏳ | #235 |
| Work-habit analytics: session shape, context-window use, cache reuse | ✅ | #97, PR #320 (merged; next release) |
| Work-habit analytics in the TUI Report; context-window use beyond Codex | ⏳ | #97 |
| Budget tracking with burn-rate forecast | ⏳ | #202 |
| Per-session efficiency figure in the Session Explorer | ⏳ | #202 |
| Output speed: p10/p50 distributions | ⏳ | discussion #179 |
| Pricing: official-provider precedence, provider-aware price resolution | ⏳ | #202 |
| Amp parser (registered placeholder, returns no rows) | ⏳ | [`SUPPORTED_CLIENTS.md`](../reference/SUPPORTED_CLIENTS.md) |
| Goose and Roo Code usage | 🚧 | PR #241 (supersedes draft #103) |
| GitHub Copilot CLI in the Sessions tab | ⏳ | promised in the 0.3.0 changelog |
| Xiaomi MiMo plan quota | ⏳ | [Quota tab](#quota-tab--additional-providers) |
| Opt-in access token for non-loopback binds | ✅ | PR #321 (merged; next release) |
| Access token in the companions and in `setup`/`doctor`/`update` checks | ⏳ | [Open questions](#open-questions) |
| Deprecate `python3 main.py` (removal in a later release) | ✅ | PR #317 (merged; next release) |
| README GIF of refresh + scrolling | ✅ | PR #319 |
| Audit static assets for unused files | ✅ | PR #318 |
| Reuse the session-detail Chart.js instances | ⏳ | [Performance](#performance) |

## History retention / durable usage store
Tokdash keeps a local SQLite usage index at `~/.tokdash/usage.sqlite3` by default. Durable mode
keeps rows that were already indexed when a source file later disappears, but it cannot recover
logs deleted before Tokdash indexed them. Client retention settings therefore still matter —
notably for **Claude Code** and **Gemini CLI** (30-day default cleanup). The per-client survey
and one-line retention fixes live in
[`docs/reference/HISTORY_RETENTION.md`](../reference/HISTORY_RETENTION.md).

💤 The separate snapshot-store design is parked for a future need such as non-disable-able
client cleanup or multi-machine history sync. Its document was removed from the tree in v0.6.0;
read it with `git show 719efb7:docs/SNAPSHOTS_PLAN.md`.

## Current state
- Sources: see [`docs/reference/SUPPORTED_CLIENTS.md`](../reference/SUPPORTED_CLIENTS.md), the
  authority for what is read and how. Amp is the only registered placeholder.
- Sessions tab: covers most sources. Not yet: Gemini CLI, GitHub Copilot CLI, Zed, Crush,
  Devin CLI, Muse Code, Freebuff and Amp. Only the Copilot CLI drill-down was promised; the
  others are documented as "No Sessions tab" with no commitment.
- ✅ Dashboard and native companions support a persisted multi-server registry. Usage,
  sessions, stats, and companion hero totals combine reachable selections; quota remains
  grouped by server. The HTTP API remains one-server-per-machine.
- Module layout and data flow: [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Packaging (pip)
1. ✅ `pyproject.toml` and a `src/tokdash/` package layout.
2. ✅ Backend + parsers under `src/tokdash/`, no `sys.path` hacks.
3. ✅ `static/` + `pricing_db.json` bundled as package data.
4. ✅ `tokdash` CLI (`serve`, `export --json`, `tui`, `report`, `setup`, `doctor`, `update`, …).
5. ✅ `python3 main.py` is deprecated: it prints a notice pointing at `python3 -m tokdash serve`
   and otherwise behaves the same (#317, next release). ⏳ Remove it in a later release.
6. ✅ GitHub Actions Trusted Publishing (OIDC) to PyPI on version tags.
7. ⏳ Standalone binary install that needs no Python, sharing `tokdash update` and the
   dashboard update lifecycle with pipx installs (#235). `tokdash setup --runtime binary` is
   reserved and currently refuses.

## Serving / background process
✅ `tokdash setup` installs and manages a user service (systemd on Linux/WSL2, launchd on
macOS) and `tokdash doctor` / `tokdash uninstall` maintain it — see
[`docs/guides/ONBOARDING.md`](../guides/ONBOARDING.md). Hand-written services keep working; the
templates remain under `docs/guides/agents/systemd/`. Native Windows support is experimental
([`WINDOWS_SUPPORT_PLAN.md`](technical-notes/WINDOWS_SUPPORT_PLAN.md)).

## Terminal mode (interactive TUI) — ✅ shipped
`tokdash tui`, Textual-based and part of the core install (Textual 8.x). Tabs: Overview,
Sessions, Stats, Report, Speed, Quota and Pricing. Spec: [`tui-spec.md`](tui-spec.md).

## Companion status apps
✅ Native menu-bar (macOS, SwiftUI) and notification-area (Windows, WPF; also in the Microsoft
Store) clients under [`companion/`](../../companion/README.md). They read the Tokdash HTTP API
only; they never parse logs, price usage or scan credentials. This replaced the earlier
script-template / `pystray` plan.

Merged for companion 1.2.0 (#322, #323); the release waits on the update-signing key
pair and its release secret:
- ✅ Distinct connection states instead of one generic "offline" (discussion #231).
- ✅ Update the connected backend in-app, reusing the dashboard's update API, authorization and
  job journal; the companion contract stays read-only until the user starts an update (#236).
- ✅ Self-update for direct-download installs with a verified, rollback-safe swap; Store installs
  remain Store-managed; update checks are opt-in (#236).
- ✅ One-line shell / PowerShell install, including companion-only installs for a remote
  backend (#236).

Open:
- ⏳ Signed releases: macOS Developer ID + notarization, Windows Authenticode.

## Dashboard updates — ✅ shipped
Opt-in update badge in the dashboard header backed by the `§14` update-check endpoints
(`/api/version`, `GET /api/update-check`, `POST /api/update-check/consent`). Constraint that
must hold for any future change: no network check without consent (§14).

**§15 amendment (accepted 2026-10).** The "the web UI never executes the upgrade" clause was
overturned by the owner when the click-to-update feature was commissioned: eligible *managed*
installs can now apply an update from the dashboard itself. The safety framing carries the
constraint instead of the prohibition: server-side eligibility only (the page's claims prove
nothing), loopback or pairing-code/session auth, the apply executed by an isolated transient
systemd helper OUTSIDE the server process (never a thread or child of what it stops), bounded
recovery, and the copyable `tokdash update` command kept as the fallback for every install the
click path does not cover. The feasibility study that preceded it lives in the project's
untracked local design archive (`docs/local/`, gitignored by convention — it is not a link
any clone can follow); user-facing: `docs/guides/ONBOARDING.md` ("Dashboard updates");
threat model: `docs/SECURITY.md`.

⏳ Click-to-update covers pipx/managed-venv installs on Linux with systemd. macOS and Windows
service adapters, and binary installs, are part of #235.

## Client / IDE support
Principle: **no inference**. Only emit entries when numeric token fields exist.

- ⏳ **Amp**: parser placeholder until there are stable local fixtures with explicit token fields.
- 🚧 **Goose** and **Roo Code**: PR #241. Roo Code shares Cline's `taskHistory` lineage.
- ✅ VS Code-family extensions: Cline and Kilo Code. Continue, Windsurf and Amazon Q remain
  unprobed candidates.
- **Cursor**: not supported. The only known approach copies a browser session cookie (unsafe)
  and calls unofficial web APIs (unstable). Revisit only if Cursor exposes a safer official
  mechanism or local artifacts with explicit token fields.
- **Trae**: declined. Its only per-call token record sits in an encrypted store, so a reader
  would have to ship key extraction.
- 💤 **OpenHands**: no local token persistence for local conversations; revisit if it persists a
  usage or metrics file.

## Quota tab — additional providers
The Quota tab tracks Codex, Claude Code, Antigravity, MiniMax, Kimi Code, SuperGrok/Grok
Build, Z.ai Coding Plan, OpenCode Go, and Command Code (separate local-credential-read consent, per-provider network consent, and local sources). Same principles for every addition: read only disclosed allowlisted credential stores, call only that provider's own quota/usage endpoint, never refresh or write tokens, and never scan logs for secrets. Candidates, pending research into each provider's quota surface:

- ⏳ **Xiaomi MiMo plans** — MiMo CLI/API subscription quota.

Each addition needs: (1) a local credential seam (like `clientpaths` resolvers), (2) a probed +
fixture-frozen response shape, (3) a consent key, and (4) a provider card/series in the tab.

## Analytics and insights
- ✅ Output speed: model/hour comparisons, session timelines and Explorer summaries (#214).
- ✅ Work-habit analytics (#320, next release): turns and duration per session, context-window use where the window
  is known, cache reuse by harness/model, and a few rule-based observations (#97).
- ⏳ Work-habit analytics follow-ups: the same panel in the TUI Report, and context windows for
  harnesses other than Codex where the logs record one (Qoder CLI's run log does; Claude Code
  records none).
- ⏳ Budget tracking: daily/monthly limits with a burn-rate forecast, as an Overview card (#202).
- ⏳ Per-session efficiency figure as a Session Explorer column (#202).
- ⏳ Output speed p10/p50 distributions (deferred from #214; discussion #179).

## README / polish
- ✅ "Supported clients" matrix, logo and favicon, client badges, security note, screenshots.
- ✅ A short GIF of refresh + scrolling (#319).

## Performance
Symptom: browser becomes less responsive while refreshing/scrolling.

Shipped:
- ✅ Defer big table renders via `requestIdleCallback` (with a timer fallback).
- ✅ Cap combined-model rows by default with a “Show all” toggle.
- ✅ Skip Overview rendering while another tab is active.
- ✅ Prevent overlapping dashboard refreshes.

Remaining:
- ⏳ Reuse the session-detail Chart.js instances; each open still destroys and recreates them
  (chart animations are already disabled).

## Pricing DB updates
- ✅ `src/tokdash/pricing_db.json` stays open-source and is generated by the public companion
  repo [tokdash-pricing-updater](https://github.com/JingbiaoMei/tokdash-pricing-updater). It
  runs on GitHub Actions every Tuesday and Friday and opens additions-only PRs here (new models);
  repricing and removals stay manual, and the bot never merges.
- ⏳ Source precedence: the generator takes the higher of OpenRouter and official prices per
  field; consistent official-provider precedence is follow-up work (#202).
- ⏳ Provider-aware price resolution at runtime, for open models served by several providers
  (#202).

## Cleanup candidates
- ✅ Audit static assets for unused files (#318): two dead agent icons and six unreferenced
  demo screenshots removed; `tests/web/test_static_asset_references.py` now fails on any
  packaged file nothing names, or any named file that is not packaged.
- Keep `requirements-dev.txt` (optional) as a pinned convenience file for contributors.

## Open questions
- ~~If we allow `0.0.0.0`, do we want an auth token / basic auth option?~~ Yes, as an opt-in
  (✅ #321, next release): a shared access token that non-loopback clients must present for reads. It grants
  reads only; write endpoints keep their existing loopback/tailnet and pairing rules.
  - ⏳ Follow-ups: the native companions cannot present the token yet, and in the
    `TOKDASH_ACCESS_TOKEN_LOOPBACK=require` mode `setup`/`doctor`/`update` cannot authenticate
    their own health checks.
- Should the tracked repo-root `tokdash` launcher script be deprecated along with `main.py`?
