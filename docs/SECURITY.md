# Security policy

## Reporting a vulnerability

If you find a security issue, please **do not** open a public GitHub issue.

Preferred:
- Use GitHub “Report a vulnerability” / Security Advisories (private report)

If that’s not available for your fork:
- Open a minimal issue without sensitive details and ask for a private contact channel

## Privacy model

- **No telemetry**: Tokdash does not intentionally send your data anywhere.
- **Local parsing**: usage is computed from local session files (see [supported clients](reference/SUPPORTED_CLIENTS.md)).
- **Optional quota polling**: the Quota tab is local-only by default. Per-provider API polling can be enabled from the tab or with `tokdash quota consent`; it uses your local CLI credentials only to call that provider's own quota endpoint, and stores responses in the local usage SQLite DB. See [quota tracking internals](reference/QUOTA.md).
- **Server exposure**: Tokdash binds to `127.0.0.1` by default. Tailscale Serve provides private access with write access for signed-in tailnet users, SSH forwarding provides authenticated write access, and `--bind 0.0.0.0` explicitly exposes reads on every interface: unauthenticated by default, or behind an [opt-in access token](#optional-access-token-for-reads). See the [remote-access guide](guides/REMOTE_ACCESS.md).

## Scope notes

- Tokdash is a **local** dashboard by default (`127.0.0.1` bind).
- Tokdash does **not** authenticate readers by default. An opt-in shared access token can require one from every client outside this machine; it is a single shared secret, not per-user accounts or authorization (see [below](#optional-access-token-for-reads)).
- If you run with `--bind 0.0.0.0`, you are exposing the dashboard to your LAN. Do not expose it to the public internet.

## Write-protection model

The API is unauthenticated, so **every state-changing request** — today `PUT /api/pricing-db`,
`POST /api/update-check/consent`, `POST /api/quota/consent`, and `POST /api/quota/settings`
(any `POST`/`PUT`/`PATCH`/`DELETE`) —
must clear a gate before it reaches a handler — it fails closed (an unknown bind is treated
as non-loopback):

- **Loopback bind required.** Mutating endpoints are served only when the effective bind is
  loopback. Bound to `0.0.0.0` (or any non-loopback address), writes return `403` — there is
  no safe way to expose a writable unauthenticated API.
- **Host/Origin allowlist.** `Host` (and any `Origin`/`Referer`) must be a loopback address
  derived from the configured bind/port. `Origin`/`Referer` are matched scheme-aware and
  HTTP-only. An absent `Origin`/`Referer` does not fail this check — the token below is what
  stops header-less cross-site form posts. This blocks DNS-rebinding. A malformed/unparseable
  `Referer` also fails closed (treated as cross-origin → `403`, never a `500`).
- **Tailscale Serve counts as local for signed-in users.** Serve forwards from `127.0.0.1`
  with the MagicDNS name as `Host` (`<machine>.<tailnet>.ts.net`) and an `https://` `Origin`.
  Such a request passes the allowlist when all of these hold: the `Host` is a MagicDNS machine
  name, any `Origin`/`Referer` is exactly `https://` plus that `Host` (so another tailnet
  machine's dashboard cannot write here or read the token), and the request carries the
  `Tailscale-User-Login` header that Serve adds for a signed-in user's device and strips from
  client input. Funnel requests (the public internet, also marked `Tailscale-Funnel-Request`)
  and requests from tagged devices carry no such header and stay read-only. The loopback bind
  above is what makes the `Host` and identity header trustworthy: only a local process or
  tailscaled can reach the socket. Set `TOKDASH_TAILNET_WRITES=0` to make Serve read-only
  again.
- **Per-session token.** A random token is minted each server start and required as
  `X-Tokdash-Token`. The dashboard fetches it from `GET /api/csrf-token` (itself gated by the
  same Host/Origin rules, so another localhost port or another tailnet machine can't read it).

### The one authenticated-write exception: dashboard click-to-update

The dashboard updater (`POST /api/update/enroll` and `/api/update/start`) is deliberately **not**
reachable through the loopback write gate above — it is the single state-changing path allowed to
serve a genuine remote caller, and it carries its own, stronger authentication chain instead of
the loopback/Host/token trio:

- **An explicit opt-in origin.** Remote updates stay off until the operator pins the exact HTTPS
  origin in `TOKDASH_UPDATE_ORIGIN` (or `update_origin` in `config.json`). No origin configured =
  every remote update request is refused; the localhost CLI path is unaffected.
- **A pairing code minted on the host.** `tokdash update-enroll` issues a single-use code; the
  browser redeems it at `POST /api/update/enroll` to get a session. The code is consumed whether
  the guess is right or wrong, and enrollment is rate-limited.
- **A `Secure`/`HttpOnly`/`SameSite=Lax` host-only session cookie + a double-submit CSRF token.**
  The cookie authenticates exactly the pinned origin's pages (never a Domain-wide share, never
  readable by script or localStorage); the CSRF token lives only in that page's memory and must be
  echoed on every write, so a cross-site page cannot forge one even with the cookie attached.
- **Server-side eligibility, re-checked at apply.** The page's claims prove nothing; the updater
  re-verifies eligibility and a valid target, and the actual package swap runs OUTSIDE the server
  process (a transient `systemd-run --user` unit), never a thread/child of the service it stops.
  `GET /api/update/status` requires the same enrolled session.

Outside the local plane (loopback, `ssh -L`, and Tailscale Serve pages of signed-in users),
this is the only write that reaches a caller, and only over an HTTPS origin the operator
configured. Everything else — `PUT /api/pricing-db`, the quota/consent/settings writes,
`POST /api/update-check/consent` — stays on the local write gate. A local browser, including a
Serve page of a signed-in user, uses the ordinary write path (`X-Tokdash-Token`) for
`/api/update/start`; `GET /api/update/capability` reports which path applies as `plane`. The
pairing chain is for other origins, such as a custom reverse proxy, a tagged device, or a
deployment with `TOKDASH_TAILNET_WRITES=0`.

**Native clients.** The companion app's Settings -> Server update drives these same two
chains; no server path exists for it alone, and its requests carry no `Origin` (an absent
`Origin` is judged as above: the token or the session decides). On the local plane it is a
local process like any other, or a signed-in tailnet user's device through Serve: it reads
`GET /api/csrf-token` right before the user's click and sends `X-Tokdash-Token`, which is
what `curl` on that machine can already do. The token keeps browser pages out; it was never
a barrier to local processes. On the remote plane it redeems a code from
`tokdash update-enroll` at `POST /api/update/enroll` exactly as a browser does. `HttpOnly`
and `SameSite` exist to protect a browser's cookie from page scripts and cross-site
requests; a native client has neither, and keeps the equivalent guarantee by holding the
session value and the CSRF token in process memory only (never on disk), sending them only
over HTTPS to the origin that issued them. The optional `client` field on
`/api/update/start` only labels the job's `trigger`; it grants nothing.

For setup commands and a comparison of remote-access methods, see
[`REMOTE_ACCESS.md`](guides/REMOTE_ACCESS.md). Prefer `ssh -L` forwarding, Tailscale Serve,
or Cloudflare Tunnel protected by Cloudflare Access over a non-loopback bind.

The methods differ in **who authenticates the reader** and, for **writes**, all but two
fail the Host/Origin allowlist — provided the gateway preserves the browser's external
headers:

- **`ssh -L` forwarding** preserves a loopback `Host`, so writes from the
  SSH-authenticated user are allowed by design — SSH itself is the authentication layer,
  and reliably distinguishing a forwarded-localhost connection from a genuine local one is
  not possible from HTTP headers. If you do not want SSH-forwarded writes, bind to a
  non-loopback address (which disables all writes) or stop the service when you are done.
- **Tailscale Serve** requests from a signed-in user's device are allowed to write, for the
  same reason as `ssh -L`: Tailscale has already authenticated the user, and tailscaled vouches
  for it with `Tailscale-User-Login`. Your tailnet ACLs are therefore the write boundary as well
  as the read boundary: anyone they let reach this machine can change settings, replace the
  pricing DB, and start an update. So can any page served from the same Serve origin, such as
  another app proxied under `/` on the same hostname, because it is same-origin with the
  dashboard; serving Tokdash on its own HTTPS port gives it an origin of its own and shuts
  those apps out. Requests from tagged devices stay read-only (the click-to-update pairing above
  still works for them), and `TOKDASH_TAILNET_WRITES=0` makes all Serve traffic read-only.
- **Cloudflare Tunnel** requests fail the same allowlist — cloudflared preserves the
  external `Host`/`Origin` — and are read-only through the gate. The tunnel alone
  authenticates no one — a **Cloudflare Access** application in front of the hostname is
  the read-access boundary.
- **Authenticated reverse proxies** (Caddy, nginx, SSO proxies) are likewise read-only
  through the gate, as long as the proxy passes the external `Host`/`Origin`/`Referer`
  through unchanged (Caddy does so by default; the guide's nginx snippet sets
  `Host $host`). The proxy's own authentication (basic auth, forward auth, SSO) behind
  TLS is the read-access boundary. Tokdash cannot verify that the proxy enforces it.
- **Public tunnels without edge authentication** (Tailscale Funnel, Cloudflare Quick
  Tunnels, bare ngrok, LocalTunnel) expose the unauthenticated read API to the public
  internet. Writes still fail closed — these services preserve the external
  `Host`/`Origin`, which fail the allowlist, and Funnel requests carry no Tailscale user
  identity — but per the policy above, do not expose Tokdash this way.

Every read-only claim above rests on header preservation. A proxy that rewrites `Host` to a
loopback address **and** also rewrites `Origin`/`Referer` to a loopback origin — or removes
them — satisfies the allowlist, makes `GET /api/csrf-token` reachable from the network, and
turns the unauthenticated API writable. Stripping `Origin`/`Referer` alone does not: the
external `Host` still fails the allowlist. Never configure a gateway that way.

### Quota refresh and update-check are read-only GETs

`GET /api/quota/refresh` (the Quota tab's "Refresh now" button) only calls providers'
read-only usage endpoints — no quota is consumed and nothing provider-side is mutated — so it
is served as `GET`, like the other read routes, and is **not** subject to the write-protection
gate above. Likewise, `GET /api/update-check` only performs a read-only PyPI version check plus
an in-memory cache (no disk write, no config change) and is also served as `GET`. That means
both keep working over Tailscale Serve (including from tagged devices), WSL port-forwarding, or
any other forward that only proxies loopback traffic, even where that path rejects genuine
writes. The config-write endpoints (`PUT /api/pricing-db`, `POST /api/quota/consent`,
`POST /api/quota/settings`, `POST /api/update-check/consent`) are unaffected and stay on the
write gate described above.

The default CORS policy permits loopback origins and HTTPS reads between Tailscale Serve hosts
with the same `<tailnet-name>.ts.net` suffix. Other browser-page origins require
`TOKDASH_ALLOW_ORIGINS` / `TOKDASH_ALLOW_ORIGIN_REGEX`; setting either option replaces the default
origin policy, so list every required origin. CORS is unrelated to the write gate and never grants
write access to a non-loopback bind — loopback bind + Host/Origin + token are still required for
every mutating request. The same-tailnet read grant does not extend to writes: a Serve page
writes only to the daemon behind its own hostname.

On WSL2, bind to `127.0.0.1` (the default), not `0.0.0.0`. Windows' localhost forwarding into
WSL preserves a loopback `Host` header, so the guarded writes above keep working from Windows;
binding `0.0.0.0` makes the effective bind non-loopback and disables writes entirely (see
[`REMOTE_ACCESS.md`](guides/REMOTE_ACCESS.md)).

## Optional access token for reads

Setting `TOKDASH_ACCESS_TOKEN`, or `TOKDASH_ACCESS_TOKEN_FILE` / `tokdash serve
--access-token-file` so the secret stays out of the environment and the process arguments,
puts a gate in front of the dashboard and the whole HTTP API: the page, every `/api/*` route,
`/health` (with its `instance_id`), the static assets, the manifest and the service worker.
Unset, nothing changes. Configuration details are in
[`CONFIG.md`](reference/CONFIG.md#server--cache).

**Who must present it.** Every request except one from this machine, which is:

- a loopback peer address with a loopback `Host` (a local process, an `ssh -L` forward,
  Windows' localhost forwarding into WSL); or
- a peer whose address is the address the connection arrived on, with that address as
  `Host` (a local tool such as `tokdash doctor` probing a LAN-IP bind; a TCP handshake cannot
  complete from a spoofed source address);
- and, in both cases, no forwarding header (`Forwarded`, `X-Forwarded-For`, `X-Real-IP`,
  `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Forwarded-Prefix`).

A same-host reverse proxy that keeps the browser's external `Host` (every recipe in the remote
access guide), Tailscale Serve and Funnel (MagicDNS `Host`), cloudflared, and a DNS-rebinding
page therefore all need the token, although they connect from `127.0.0.1`. uvicorn also
replaces the peer address with the `X-Forwarded-For` client when `127.0.0.1` sends one. The
read gate does not consult `Tailscale-User-Login`: that header is only trustworthy on a
loopback bind, and the token matters most on a wide one. A signed-in Serve user signs in once
like any other browser and keeps the write access described above.

**The gap, and the switch that closes it.** A proxy that rewrites `Host` to a loopback address
and sends no forwarding header cannot be told apart from a local client. Neither can a plain
TCP forwarder running on this machine that connects to the bind address or to loopback
(`socat`, `netsh interface portproxy` into WSL through `localhost`, Tailscale in
userspace-networking mode routing to this machine's own LAN address): it relays the client's
`Host` unchanged, and the client chooses that header, so it can claim a loopback one. Set
`TOKDASH_ACCESS_TOKEN_LOOPBACK=require` for such a setup: then nothing is exempt, and local
tools (the TUI, the statusline, scripts) must send the token too. In that mode
`tokdash setup`, `doctor` and `update`, and the dashboard updater, cannot authenticate their
own health checks (`/health`, `/api/version`, `/api/tools` from this machine, with no token):
setup and doctor report the service as not answering, and an update is reported as failed
after installing, although the service is running.

**How it is presented.**

- API clients send `Authorization: Bearer <token>`. Other schemes are ignored, so a basic-auth
  proxy's own `Authorization: Basic` header neither counts as a wrong token nor locks anyone
  out. The token is never read from a URL.
- A browser gets a self-contained sign-in page in place of the dashboard (`401`, no external
  resources, a nonce-locked Content-Security-Policy, framing forbidden). It POSTs the token as
  JSON to `/api/access/login` and receives an `HttpOnly`, `SameSite=Strict`, host-only cookie,
  `Secure` when the page came over HTTPS, valid for 30 days. The cookie holds an expiry and a
  nonce signed with a key derived from the token, never the token itself. Rotating the token
  signs every browser out; Settings → Sign out (`/api/access/logout`) revokes one cookie, until
  the next restart. Both routes accept only a JSON body, so a form on another site cannot sign
  a browser in or out.
- Refusals are `401` with a stable code in the JSON body (`access_token_required`,
  `access_token_invalid`) and `WWW-Authenticate: Bearer`, or `429` with
  `access_token_rate_limited` and `Retry-After`.

**Guessing.** The token must be at least 16 printable ASCII characters; generate a random one
(`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`). Presented tokens are compared
in constant time over SHA-256 digests, a wrong one is answered after a one-second pause, and 20
wrong tokens from one address within 10 minutes lock that address out (even for the right token)
until the oldest failure ages out. The lockout follows the peer address as uvicorn reports it:
behind a proxy that sends no `X-Forwarded-For`, every client shares the proxy's address, so one
client's failures lock the rest out for up to 10 minutes.

**What it does not protect.**

- **Writes.** The token grants reads only. It is never an input to the write gate, to
  `/api/csrf-token`, or to the click-to-update pairing plane; outside this machine it is
  required in addition to their rules, never instead of them. A non-loopback bind keeps
  writes disabled whatever the token says.
- **Traffic on the wire.** Tokdash serves plain HTTP. On a wide bind the token, the cookie and
  every response cross the network in clear text, and anyone who can watch the traffic can
  copy the token or the cookie and read everything. Use it on networks you trust, or put TLS in
  front (Tailscale Serve, a TLS reverse proxy). The sign-in page warns when it is opened over
  plain HTTP from another machine.
- **This machine.** Local processes are exempt by default, and they can read the session logs
  directly anyway.
- **Script on the dashboard's origin.** `HttpOnly` keeps the cookie away from script, but a
  script running on the same origin (another app served under the same hostname, or injected
  markup) can make same-origin requests with it, and can read the tokens the dashboard stores
  for added servers (below). Give Tokdash an origin of its own.
- **Identity.** It is one shared secret. Anyone who has it reads everything, and nothing records
  who did.

**CORS.** Unchanged and still never `Access-Control-Allow-Credentials`, so no other origin can
make the browser's cookie work for it. A page on an admitted origin may send `Authorization`
(the preflight admits the header for admitted origins only), and a `401` carries the CORS
headers so such a page can read the error code.

**Added servers in the dashboard.** A registry entry can carry a token for a protected server.
It is stored per exact route URL in the dashboard origin's `localStorage` and attached only to
requests under that URL, with credentials omitted and redirects refused; never to the page's
own origin (which uses its cookie), and never to another address of the same machine. A new
token is tried against its address before it is stored.

**Companions.** The native companion apps cannot send a token yet. A token-protected server
answers them `401 access_token_required` unless they run on the same machine.

## Quota tracking

Quota tracking has a master switch, `quota.enabled` in `config.json` (default on), that governs
*all* quota work. When it is off — or the `TOKDASH_QUOTA_POLL=0` kill switch is set — the poller
idles entirely: no session scanning, no network calls, and no database writes. `GET /api/quota/refresh`
then returns a "quota tracking disabled" error. The per-provider consent keys are narrower: they only
govern the opt-in *network* tiers and never enable the master switch on their own.

Provider network calls stay off until you consent in interactive `tokdash setup`, the Quota tab or
`tokdash quota consent`. On a fresh install, interactive setup preselects Yes for local credential
access and Codex polling, and No for every other provider. Local-only quota data may be read from
Codex session files and Claude credentials metadata. When a provider is explicitly enabled, Tokdash
reads the local CLI credential file for that provider and calls that provider's quota endpoint:

- Codex: `$CODEX_HOME/auth.json`, `https://chatgpt.com/backend-api/wham/usage`, and `.../wham/rate-limit-reset-credits`
- Claude Code: `CLAUDE_CODE_OAUTH_TOKEN` (highest-precedence override), `$CLAUDE_CONFIG_DIR/.credentials.json`, or the macOS Keychain item `Claude Code-credentials` (read-only, via `security find-generic-password`), `https://api.anthropic.com/api/oauth/usage?cedar_ember=1` (the flag adds Claude Code's limit-reset grants to the same response; if the server rejects it as a bad request, one retry goes to the plain URL). That request's User-Agent is `claude-cli/<version> (external, cli) tokdash/<version>`: Anthropic lists reset grants only for the Claude Code surface, so it opens with the Claude Code CLI's own prefix, since the token is that CLI's sign-in, and then names Tokdash. Tokdash only reads the grants and never calls the endpoint that spends one. With credential scanning consented, the home directory is listed for `~/.claude*` installs and each one's own `.credentials.json` is read the same way (or list the directories in `TOKDASH_CLAUDE_PROFILES`), so a second subscription signed in through `CLAUDE_CONFIG_DIR=~/.claude-academic` gets its own quota; without that consent the directory is not listed at all. The env override and the Keychain item belong to the default install only, and each install's token goes only to the same Anthropic usage endpoint. Two directories holding one sign-in are recognised by the claim in the token's payload that names the sign-in (account id, then subject, then email) — decoded locally, never sent anywhere, and deliberately not the organization id, so two seats on one team stay two subscriptions — so a copied install is not counted twice.
- Antigravity: `~/.gemini/jetski-standalone-oauth-token` (current), with fallback to `~/.gemini/antigravity-cli/antigravity-oauth-token` (legacy), `https://daily-cloudcode-pa.googleapis.com/v1internal:*`
- Command Code: `COMMAND_CODE_API_KEY` or `COMMANDCODE_API_KEY`, `~/.commandcode/auth.json`, or the `commandcode` entry in OpenCode's `auth.json`, `https://api.commandcode.ai/alpha/billing/credits` and `.../alpha/billing/subscriptions`, plus a best-effort `.../alpha/whoami` whose only use is an organization id to scope those two calls (read-only; the key is never refreshed or written back)

Tokdash never refreshes or writes provider tokens. Quota snapshots are stored locally in
`usage.sqlite3`; `tokdash export` excludes them unless `--include-quota` is passed. Snapshot
`raw_json` payloads never contain credentials (token material is stripped before storage, with
regression tests). With `TOKDASH_USAGE_DB=0` (local persistence opted out) nothing quota-related
is written to disk at all: no history is kept, the background poller is disabled, and the Quota
tab only shows transient in-memory results from a manual refresh.

## Companion app updates

The native companion apps (`companion/`) check GitHub for a newer companion release only with
the user's consent ("Check for updates automatically" is off by default; "Check now" is an
explicit click), and the Microsoft Store build never contacts GitHub. The check covers the
companion only; the Tokdash server has its own version and update path.

A direct-download companion (the macOS DMG, the Windows portable ZIP) can install an update in
place, only when the user clicks "Install and restart". Trust rests on a detached signature,
not on the download channel:

- The release workflow signs every macOS and Windows companion asset with ECDSA P-256 / SHA-256
  (`<asset>.sig`, DER, as written by `openssl dgst -sha256 -sign`). The private key lives only in
  the `COMPANION_UPDATE_SIGNING_KEY` secret of the protected `companion-release-publish`
  environment; no build job can read it.
- Each companion build embeds the trusted public keys from
  `companion/update-signing/public-keys.pem` and installs nothing whose signature fails to
  verify against one of them (CryptoKit on macOS, `System.Security.Cryptography` on Windows).
  A build with no embedded key never self-updates. The asset name, size, and version are
  checked as well, and the downloaded app or executable must report the version the release
  claims.
- A file the app downloads itself carries no quarantine attribute on macOS, so Gatekeeper does
  not assess it, and no Mark of the Web on Windows, so SmartScreen does not either. The
  signature check stands in for both. The releases are not Apple-notarized or
  Authenticode-signed today, so this signature is the only integrity guarantee after the
  first install.
- Installation is a staged swap beside the running app (same volume, atomic renames). The
  previous version is kept until the new one confirms it started, and is restored on any
  failure, including after a crash mid-swap. Settings and launch at login are unchanged.
- Store (MSIX) installs are detected at runtime and never self-update.

The one-line installers (`companion/install/install.sh` for macOS, `install.ps1` for Windows)
perform the same signature check before installing. `--allow-unverified` /
`-AllowUnverified` is the only way to skip it (for releases from before signing existed) and
still requires a matching `SHA256SUMS`, which proves only that the download is intact, not who
made it. Key generation and rotation are documented in
[`companion/docs/RELEASE.md`](../companion/docs/RELEASE.md#update-signing).
