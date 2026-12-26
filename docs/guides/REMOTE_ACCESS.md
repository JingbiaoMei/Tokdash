# Remote access

Tokdash binds to `127.0.0.1:55423` by default and authenticates nothing: anyone who can
reach the HTTP port can read every dashboard and API response — session names, project
info, usage, costs, and quota. Unless you set an [access token](#require-an-access-token),
Tokdash never checks who is asking — the access method you choose **is** the security
decision. Pick a category whose access control you trust, and do not expose Tokdash to the
public internet without authentication (see [`SECURITY.md`](../SECURITY.md)).

Browser access through an external hostname is **read-only as long as the proxy preserves
the browser's external `Host`/`Origin`/`Referer` headers** — every recipe in this guide
does — with one deliberate exception: Tailscale Serve, for signed-in tailnet users. Tokdash's write gate requires a loopback bind, a loopback `Host`, a loopback HTTP
`Origin`/`Referer` (or none at all), and a per-process token. A browser on an external
HTTPS origin sends that external `Origin`, which fails the gate. A proxy that rewrites
`Host` to a loopback address **and** also rewrites `Origin`/`Referer` to loopback values —
or strips them — can satisfy the gate, expose the write-token endpoint, and enable writes
against the unauthenticated API. (Stripping `Origin`/`Referer` alone is not enough: the
external `Host` still fails.) Never configure a gateway that way. Two methods keep browser
writes: SSH forwarding, because it preserves a loopback `Host` end to end, and Tailscale
Serve, because Tailscale tells Tokdash which signed-in user is asking. See
[Why browser writes fail through proxies](#why-browser-writes-fail-through-proxies).

## Choose an access category

| Category | Methods | Who can read | Browser writes | Recommendation |
|---|---|---|---|---|
| Private network | Tailscale Serve | Devices on your tailnet | Yes, from signed-in users' devices | Recommended |
| Authenticated forwarding | SSH local forwarding | SSH-authorized users | Yes | Recommended |
| Authenticated web gateway | Cloudflare Tunnel + Access, authenticated Caddy/nginx | Users the gateway authenticates | No | Recommended for browser access |
| Direct LAN exposure | `--bind 0.0.0.0` with firewall restrictions | Reachable networks, or only holders of the [access token](#require-an-access-token) when one is set | No | Use cautiously, with an access token |
| Public tunnel | Funnel, Quick Tunnel, ngrok, LocalTunnel | Public internet | No | Unsafe without added authentication |

## Private network: Tailscale Serve

A private network limits readers to devices you have enrolled. Tailscale Serve runs as a
persistent background rule on the Tailscale service and requires a Tailscale account; every
device needs Tailscale installed and signed in. A self-hosted VPN (WireGuard,
ZeroTier-style) is an equivalent private transport — the same header-preservation caveat
above applies to whatever fronts Tokdash on it.

Keep Tokdash bound to loopback and let Tailscale expose it only to authenticated devices on
your tailnet.

Tailscale Serve is integrated into interactive onboarding:

```bash
tokdash setup
```

When Tokdash detects Tailscale, the setup wizard offers to configure Serve. The prompt
defaults to **Yes**; `tokdash setup --auto` and `--yes` never configure it. If you confirm,
onboarding applies a background configuration equivalent to:

```bash
tailscale serve --bg --https=443 --set-path=/tokdash \
  http://127.0.0.1:55423
```

The wizard prints the resulting URL, which resembles:

```text
https://<machine-name>.<tailnet-name>.ts.net/tokdash
```

Open that URL from Windows or any other device signed in to the same tailnet. Tokdash
remains bound to `127.0.0.1`; Tailscale supplies the private HTTPS transport. `--set-path`
is a Tailscale CLI option that strips the `/tokdash` prefix before proxying; it is not a
Tokdash option.

A Serve page opened from a signed-in user's device can make changes, just like a loopback
page: change settings, give quota consent, and start a dashboard update. Serve adds a
`Tailscale-User-Login` header naming the signed-in user to every request it forwards, and
Tokdash treats that request as local when the header is present, the server is bound to
loopback, and the page is this machine's own `https://<machine>.<tailnet>.ts.net` origin.
That makes your tailnet ACLs the write boundary too: anyone they let reach this machine can
make those changes, and so can any other app you serve under the same hostname, since its
pages share the dashboard's origin. If you serve other apps there, give Tokdash its own HTTPS
port instead (for example `tailscale serve --bg --https=8445 http://127.0.0.1:55423`, opened
at `https://<machine>.<tailnet>.ts.net:8445/`): a different port is a different origin, so
those apps can no longer write. Requests from tagged devices carry no user identity and
stay read-only; for those, pin the Serve hostname in `TOKDASH_UPDATE_ORIGIN` and pair the
browser with a `tokdash update-enroll` code to allow updates alone. To make Serve read-only
for everyone, set `TOKDASH_TAILNET_WRITES=0` on the service. See
[`docs/SECURITY.md`](../SECURITY.md) for the full model.

If the service also has an [access token](#require-an-access-token), a Serve page asks for it
once like any other browser (the token gate does not rely on Serve's identity header), and
then keeps the write access described above.

If onboarding creates the Serve rule, it records the matching teardown command in
`install.json`; `tokdash uninstall` removes that specific `/tokdash` rule without resetting
unrelated Tailscale configuration.

If Tailscale rejects the Serve configuration because your user lacks permission, the wizard
can offer to run this one-time operator grant before retrying:

```bash
sudo tailscale set --operator=$USER
```

## Authenticated forwarding: SSH local forwarding

Keep Tokdash bound to loopback, then forward a local port through SSH. From Windows or
another client:

```bash
ssh -N -L 55423:127.0.0.1:55423 <user>@<tokdash-host>
```

Open:

```text
http://127.0.0.1:55423
```

The browser continues to use a loopback URL and Host header, so Tokdash permits writes. SSH
provides authentication and encryption. The Tokdash host must run an SSH server that the
client can reach.

For WSL2, `<tokdash-host>` can be the current WSL address when Windows can reach it. Find
the address inside WSL with:

```bash
hostname -I
```

WSL addresses can change after Windows or WSL restarts.

Nothing persists: exit or Ctrl-C the `ssh` process and the forwarding — and the remote
access — is gone.

## Authenticated web gateway

A web gateway terminates TLS on a public hostname and requires login before any request
reaches Tokdash. Supported only with all four of: gateway-level authentication, TLS,
network controls (firewall or bind rules that keep the gateway as the only way in), and
header preservation — the gateway must pass the browser's external `Host`/`Origin`/`Referer`
through unchanged (the recipes below do), never rewrite them to loopback values or strip
them. A gateway runs persistently as a service; it requires a Cloudflare account with
Access, or your own domain, TLS certificates, and Caddy/nginx.

**Client compatibility.** Authenticated gateways are for opening the gateway's own URL
directly in a browser. They do **not** work as additional servers in another dashboard's
Settings (cross-origin `fetch()` does not carry the gateway's credentials) or as server
URLs for the native companion apps (no Cloudflare Access, Basic Auth, or custom-header
support). See [Combine several Tokdash servers](#combine-several-tokdash-servers).

Proxy at `/`; Tokdash has no path-prefix configuration for arbitrary subpaths (see
[Subpath deployment](#subpath-deployment-optional) for the one supported exception).

### Cloudflare Tunnel + Access

This recipe targets Linux; adjust paths and service steps for other platforms. A **named**
Cloudflare Tunnel fronts Tokdash with Cloudflare's network, and a Cloudflare Access
application in front of the hostname supplies the authentication Tokdash lacks. **Keep the
tunnel stopped until Access is configured and verified — a running tunnel without Access is
a public, unauthenticated endpoint** (see
[Public tunnels](#public-tunnels-unsafe-without-authentication)).

Create the tunnel, route a hostname to it, and write the ingress config:

```bash
cloudflared tunnel login
cloudflared tunnel create tokdash
cloudflared tunnel route dns tokdash dash.example.com
```

`~/.cloudflared/config.yml` (a per-user Linux path):

```yaml
tunnel: <tunnel-id>
credentials-file: /home/<user>/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: dash.example.com
    service: http://127.0.0.1:55423
  - service: http_status:404
```

Then create **and verify** the Access policy before starting anything: in the Cloudflare
Zero Trust dashboard, create an Access application (self-hosted) covering
`dash.example.com` with an Include rule that restricts **who** may log in — specific email
addresses, an email domain, or an IdP group. Do not use "Login Methods: One-time PIN" as
the sole Include rule: Cloudflare warns that it matches **anyone with any valid email
address**. If you want OTP, enable one-time PIN as the *login method* while keeping an
email or domain restriction in the policy. Confirm the application is active and the policy
evaluates the way you expect.

Only then start the tunnel, in the foreground:

```bash
cloudflared tunnel run tokdash
```

The dashboard opens at `https://dash.example.com`. Access enforces login before any request
reaches Tokdash; reads then work normally, and browser writes return `403` because
cloudflared preserves the external `Host` and HTTPS `Origin`.

Verify end to end once the tunnel is running. What matters is that an Access challenge
comes **before** Tokdash — not necessarily Cloudflare's own login page: with instant
authentication, Cloudflare redirects straight to your identity provider, so a protected
deployment may never show it. Open `https://dash.example.com` in a private browser window
(no cached Cloudflare session) and confirm you hit an Access login page or an IdP redirect
before the dashboard. Or check without a browser:

```bash
curl -sI https://dash.example.com
```

A protected hostname answers with a redirect into the Access/IdP login flow; a `200`
serving the dashboard means Access is not in front — stop the tunnel and fix the Access
application before continuing. Checking the policy in the dashboard alone cannot prove the
hostname is protected.

To run the tunnel as a service so it starts at boot, follow Cloudflare's platform-specific
[run as a service](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/as-a-service/)
documentation — service managers differ per platform and run with a different `$HOME`, so
the per-user credentials path above does not apply unchanged.

Works with: opening `https://dash.example.com` directly in a browser. Not as an additional
server in a dashboard's Settings, and not as a companion-app server URL.

To tear it down: stop the foreground tunnel with Ctrl-C (or remove the service per the
service documentation), delete the DNS route's CNAME record, run
`cloudflared tunnel delete tokdash`, and remove the Access application in the Zero Trust
dashboard.

### Caddy or nginx reverse proxy

Caddy terminates TLS automatically and can require HTTP Basic auth:

```caddyfile
dash.example.com {
    basic_auth {
        <user> <bcrypt-hash>
    }
    reverse_proxy 127.0.0.1:55423
}
```

Generate the hash with `caddy hash-password`. Caddy passes the external `Host` through by
default; do not add header rewrites that replace `Host`/`Origin`/`Referer` with loopback
values.

nginx, behind TLS certificates you manage (for example with certbot):

```nginx
server {
    listen 443 ssl;
    server_name dash.example.com;

    ssl_certificate     /etc/letsencrypt/live/dash.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/dash.example.com/privkey.pem;

    auth_basic "Tokdash";
    auth_basic_user_file /etc/nginx/.htpasswd_tokdash;

    location / {
        proxy_pass http://127.0.0.1:55423;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

Create the password file with `htpasswd -c /etc/nginx/.htpasswd_tokdash <user>`. The
`proxy_set_header Host $host` line keeps the external hostname in `Host`; keep it, and do
not strip `Origin`/`Referer`.

Keep Tokdash bound to `127.0.0.1` so the proxy is the only entry point. Basic auth over TLS
is the minimum; an SSO-aware proxy (oauth2-proxy, Authelia, forward auth) is stronger. With
the external headers preserved as above, browser writes return `403` through the proxy.

Works with: opening the site URL directly in a browser (the browser prompts for basic
auth). Not as an additional server in a dashboard's Settings, and not as a companion-app
server URL.

To remove the exposure, delete the site block or server config and reload the proxy
(`systemctl reload caddy` or `systemctl reload nginx`). Tokdash never left loopback, so the
proxy is the only thing to clean up.

### Subpath deployment (optional)

Tokdash's generated URLs support exactly one path prefix, `/tokdash` — the same support
Tailscale Serve uses. The proxy can strip the prefix before forwarding, as the snippets
below do, or forward it intact: Tokdash answers under `/tokdash` for the HTML shell,
`/tokdash/api/*`, `/tokdash/sw.js`, `/tokdash/manifest.webmanifest` and `/tokdash/static/*`
alike. The proxy must also pass `X-Forwarded-Prefix` so generated manifest and
service-worker URLs keep the prefix. The dashboard also detects `/tokdash` in
`window.location` for page and API URLs.

These snippets belong **inside** the authenticated TLS site config from the parent section
— they are location blocks, not standalone sites.

Caddy (`handle_path` strips the prefix but does not match bare `/tokdash`, so redirect it):

```caddyfile
redir /tokdash /tokdash/ 308
handle_path /tokdash/* {
    reverse_proxy 127.0.0.1:55423 {
        header_up X-Forwarded-Prefix /tokdash
    }
}
```

nginx (`location` with a trailing slash and a trailing-slash `proxy_pass` strips the
prefix; it likewise does not match bare `/tokdash`, so add an exact-match redirect). The
`/tokdash/` location must set `Host` itself — nginx does not inherit `proxy_set_header`
from the sibling `/` location, and the default would send the loopback backend address as
`Host`, which breaks the header-preservation rule:

```nginx
location = /tokdash {
    return 308 /tokdash/;
}
location /tokdash/ {
    proxy_pass http://127.0.0.1:55423/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Prefix /tokdash;
}
```

Proxying at `/` is simpler and recommended; use the subpath only when you need Tokdash to
share a hostname with other applications.

## Direct LAN exposure: wildcard bind

On a trusted private network, you can expose Tokdash directly:

```bash
tokdash serve --bind 0.0.0.0
```

To persist the same bind through the onboarding-managed background service, run interactive
setup:

```bash
tokdash setup --bind 0.0.0.0
```

Then open:

```text
http://<host-address>:55423
```

For WSL2, `<host-address>` is usually the WSL address shown by `hostname -I`.

`0.0.0.0` listens on every available IPv4 interface, including LAN, VPN, container,
mirrored, and other interfaces. Use this option only when all of the following are true:

- the network is trusted;
- no router or host forwards the port from the public internet;
- firewall rules restrict access to intended clients;
- you set an [access token](#require-an-access-token), or accept that read endpoints have
  no authentication.

`tokdash serve` prints a warning on a non-loopback bind that has no access token.

Because the configured bind is non-loopback, Tokdash disables state-changing endpoints and
`GET /api/csrf-token`. Remote clients receive `403` for writes, with or without a token.

### Require an access token

An access token makes every client that is not on this machine prove it knows a shared
secret before it sees anything. Create one in a file only you can read:

```bash
umask 077
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.tokdash/access-token
```

Then start Tokdash with it:

```bash
tokdash serve --bind 0.0.0.0 --access-token-file ~/.tokdash/access-token
```

For the background service that `tokdash setup --bind 0.0.0.0` installs on Linux, add the
variable with a drop-in, which survives re-running setup, and restart the service:

```bash
systemctl --user edit tokdash.service
```

```ini
[Service]
Environment=TOKDASH_ACCESS_TOKEN_FILE=%h/.tokdash/access-token
```

```bash
systemctl --user restart tokdash.service
```

On macOS (launchd) and Windows (Task Scheduler), set `TOKDASH_ACCESS_TOKEN_FILE` in the
service's environment the same way. The startup line then reads
`🔒 Access token required from clients outside this machine`. If the file cannot be read or
the token is shorter than 16 characters, the server refuses to start rather than start
unprotected.

- **Browsers** opening `http://<host-address>:55423` get a sign-in page instead of the
  dashboard. Paste the token once; the browser keeps an `HttpOnly` session cookie for 30 days
  (the token itself is never stored in it). Settings → Sign out ends it, and changing the
  token signs every browser out.
- **Scripts and API clients** send `Authorization: Bearer <token>`. To keep the token out of
  the process list, hand it to curl on standard input rather than as an argument:

  ```bash
  printf 'header = "Authorization: Bearer %s"\n' "$(cat ~/.tokdash/access-token)" |
    curl -s -K - "http://<host-address>:55423/api/usage?period=today"
  ```

  Without it the answer is `401` with `{"error": "access_token_required", ...}`.
- **`tokdash tui` and `tokdash report`** take the same `--access-token-file` flag and
  variables. They count as this machine, so they only need it with
  `TOKDASH_ACCESS_TOKEN_LOOPBACK=require` (below); a service that refuses them is skipped and
  they compute in-process instead.
- **Statusline scripts** read `TOKDASH_ACCESS_TOKEN_FILE` too; see the
  [statusline guide](statusline/README.md#configuration).
- **Other dashboards** can add this server with its token; see
  [Combine several Tokdash servers](#combine-several-tokdash-servers).
- **The native companion apps cannot send a token yet.** They get `401` from a
  token-protected server unless they run on the same machine.

What counts as "this machine": a loopback peer address with a loopback `Host` (local tools,
an `ssh -L` forward, Windows' localhost forwarding into WSL), or a local tool connecting to
the bind's own LAN address. A request relayed by a proxy (it carries `X-Forwarded-For` or a
similar header, or keeps an external `Host`, as every proxy recipe here does, and as Tailscale
Serve does) is not, so it needs the token. A same-host proxy that rewrites `Host` to
`127.0.0.1` and adds no forwarding header looks exactly like a local client, and so does a
plain TCP forwarder on this machine (`socat`, `netsh interface portproxy` into WSL through
`localhost`), because it passes on whatever `Host` the client sends. For either setup
set `TOKDASH_ACCESS_TOKEN_LOOPBACK=require`, which asks every client for the token, local
tools included. In that mode `tokdash setup`, `doctor` and `update` cannot verify the service
over HTTP (they report it as not answering, or an update as failed, although it runs), so
check those results by hand.

The token protects reads only and travels in plain text over plain HTTP, like the cookie and
every response: anyone who can watch the network can copy it. Use it on networks you trust,
or put TLS in front. Details: [`SECURITY.md`](../SECURITY.md#optional-access-token-for-reads).

`tokdash setup --auto` refuses non-loopback binds. Use interactive setup so the exposure is
visible and explicitly confirmed.

To return to the default, restart with a loopback bind (`tokdash serve` with no `--bind`),
or re-run interactive `tokdash setup` without `--bind 0.0.0.0` and remove the firewall rule
you added.

## Public tunnels: unsafe without authentication

These methods put Tokdash on the public internet with nothing authenticating readers. They
run only while the tunnel process is up and need at most a tunnel account — that is the
problem. Because Tokdash has no read authentication and
[`SECURITY.md`](../SECURITY.md) prohibits public exposure, do not use them as sharing
options:

- **Tailscale Funnel** — exposes the service beyond your tailnet to the public internet.
- **Cloudflare Quick Tunnels** (`cloudflared tunnel --url`) — a public `trycloudflare.com`
  hostname with no Access application.
- **Bare ngrok** (`ngrok http 55423`) — a public URL with no edge authentication.
- **LocalTunnel** and similar free tunnel services — public URL, no authentication.

Writes still fail through all of them — they preserve the external `Host`/`Origin`, which
fail the write gate, and Funnel requests carry no Tailscale user identity — so the exposure
is read-only. But the read side is your complete
session names, project info, usage history, costs, and quota, open to anyone with the URL.
An [access token](#require-an-access-token) makes such a URL ask for the token before it
shows anything (tunnels relay from `127.0.0.1` with an external `Host`, so none of them counts
as this machine). That is one shared secret with a per-address lockout, not a substitute for
an access-controlled gateway, so prefer one for anything reachable from the internet.
If a tunnel service offers edge authentication (for example ngrok with OAuth or basic auth
configured), it becomes an
[authenticated web gateway](#authenticated-web-gateway) and the same requirements apply:
authentication, TLS, network controls, and header preservation.

## Why browser writes fail through proxies

Every state-changing request (`POST`/`PUT`/`PATCH`/`DELETE`) must clear all four checks of
Tokdash's write gate:

1. the server is bound to loopback;
2. the `Host` header is a recognized loopback address, or a Tailscale Serve request from a
   signed-in user (a `<machine>.<tailnet>.ts.net` `Host` plus the `Tailscale-User-Login`
   header Serve sets, and no `Tailscale-Funnel-Request` marker);
3. any `Origin`/`Referer`, if present, is that page's own origin: a loopback HTTP origin, or
   `https://` plus the Serve `Host` (an absent `Origin`/`Referer` does not fail this check —
   the token below is what stops header-less cross-site form posts);
4. the request carries the valid per-process `X-Tokdash-Token`.

With the header-preserving configurations in this guide, a browser on any other external
hostname — Cloudflare, Caddy, nginx, ngrok, Funnel, LocalTunnel — sends that external
origin, which fails check 3, and the external `Host` fails check 2 independently. A
non-loopback bind fails check 1 before any header is consulted. The token endpoint
(`GET /api/csrf-token`) applies checks 1–3, so those browsers cannot mint a token.

These guarantees flip only if a proxy rewrites `Host` to a loopback address **and** either
rewrites `Origin`/`Referer` to a loopback origin or removes them entirely: checks 2 and 3
then pass, `/api/csrf-token` becomes reachable, and the unauthenticated API becomes
writable from the network. Stripping `Origin`/`Referer` alone is not enough — the external
`Host` still fails check 2. Header preservation is therefore a hard requirement for every
gateway recipe above. SSH forwarding and Tailscale Serve are write-capable by design: the SSH
forward preserves a genuine loopback `Host` and SSH is the authentication layer, while Serve
names the signed-in tailnet user in a header that only tailscaled can set on a loopback
socket. See
[`SECURITY.md`](../SECURITY.md) for the complete write-protection model.

## Combine several Tokdash servers

The dashboard and companion apps can read several Tokdash instances at once. In dashboard
Settings, add each server URL and choose All or a custom subset. Overview, Sessions, and
Stats combine reachable servers; Quota stays grouped by server. An unreachable server drops
out until a later refresh succeeds.

### Several addresses for one server

One machine often has more than one way to reach it: a Tailscale Serve name, an
`ssh -L` forward, a LAN address, and the loopback address it listens on. Every Tokdash
answers `GET /health` with an `instance_id`, so adding a second address for a server that
is already in the list joins it to that server instead of creating a second row. The
combined figures count the machine once, and Settings shows the server with one row per
address, each with its own latency.

The dashboard reads through the quickest address the browser is allowed to use, and moves
to the next one within the same request when an address dies. Three details worth knowing
before the numbers look wrong:

- It will not thrash. A challenger takes over only when it is clearly quicker (by at
  least 10 ms and 25 %), so the address in use is not always the fastest one; the row says
  which is in use and why. Pin an address to keep it.
- Which addresses a page can read is decided by the browser, not the daemon. A dashboard
  opened at `http://127.0.0.1:55423` can read every server it can reach. A dashboard
  opened at a `https://<machine>.<tailnet>.ts.net` address can read same-tailnet servers
  and nothing else: no plain-HTTP address, and no loopback address at all, including the
  one on the machine serving that page. A `127.0.0.1` row left on a Serve page is therefore
  not a slow route but an unreadable one; the dashboard marks it **Blocked from this page**
  with the rule that blocks it and a remove button, and never merges it.
- An address added to a server that is already listed is proved first. One that does not
  answer, that answers as a different Tokdash, or that cannot say which Tokdash it is, is
  refused where you typed it, naming the machine that owns that address; an address whose
  owner cannot be established would only sit on the row and carry nothing. Adding a whole new
  server stays advisory: registering a machine that is offline right now is legitimate, so it
  is stored and marked unreachable until it answers.

If a second address does land in two separate rows, they are two daemons even when one
machine runs both, which is what two `TOKDASH_DATA_DIR`s give you, and their tokens really
are counted twice.

CORS only matters when **one dashboard page connects to additional Tokdash servers at
different origins**. A dashboard and its API served through the same proxy origin — one
Cloudflare Tunnel hostname, one reverse-proxy vhost, one Serve URL — need no CORS entry at
all. When you do add remote servers: by default, a dashboard opened on loopback can read
remote servers, and Tailscale Serve dashboards can read Tokdash servers under the same
`<tailnet-name>.ts.net` suffix. Other remote origins must be added to every server with
`TOKDASH_ALLOW_ORIGINS=https://<dashboard-host>`.

**An explicit CORS setting replaces the default policy, it does not extend it.** Setting
`TOKDASH_ALLOW_ORIGINS` or `TOKDASH_ALLOW_ORIGIN_REGEX` on a server switches off both the
loopback rule and the same-tailnet rule, so admitting one origin there silently takes away
the ability of a loopback dashboard to read that server, and the Serve page you were
looking at keeps working, which is what makes the mistake easy to ship. Include every
browser origin that must connect, or set nothing at all. An HTTPS page cannot
fetch a plain-HTTP server; use HTTPS Tailscale Serve URLs for every server. Native
companions do not send an `Origin` header and are unaffected by CORS and browser
mixed-content rules.

Authenticated-gateway URLs — Cloudflare Access, basic-auth Caddy/nginx — cannot serve as
additional servers: cross-origin `fetch()` does not include the gateway's login or basic
auth, and the native companions have no Access, Basic Auth, or custom-header support. Use
loopback or Tailscale Serve URLs as additional servers; Serve's HTTPS makes it the normal
browser-compatible choice. Wildcard-bound `http://` URLs work only from a loopback HTTP
dashboard or a native companion — an HTTPS dashboard (Serve or proxy) cannot fetch them.

CORS configuration can permit cross-origin **reads**; it never grants write access. The
loopback write gate applies regardless of `TOKDASH_ALLOW_ORIGINS`.

### Servers with an access token

A server started with an [access token](#require-an-access-token) shows up in Settings as
**Needs access token** (or **Access token rejected**) instead of unreachable. Enter its token
in the optional field under **Add a server**, or with the key button on the address's row;
Tokdash tries the token against that address before keeping it. The dashboard stores it in
its own `localStorage`, for that exact address, and sends it only on requests to that address
as `Authorization: Bearer`, never on a redirect and never to the page's own server, which uses
its sign-in cookie. The usual CORS rules still decide whether the page may read the server at
all, and the token does not change them. Any script running on the dashboard's origin can
read stored tokens, which is one more reason to give Tokdash an origin of its own. An address
whose token is missing or wrong is left alone for ten minutes rather than retried on every
refresh, because each wrong token counts toward that server's lockout for this address. The
native companion apps cannot connect to a token-protected server yet.

Reads follow the exposure model above. Per-server writes still pass through the existing
loopback write gate: SSH-forwarded loopback URLs can write, while header-preserving
external-hostname methods remain read-only.

## Security model

WSL detection, a private IP address, and network reachability are not authentication
signals. Tokdash therefore does not treat WSL or `0.0.0.0` as trusted for writes. See
[`SECURITY.md`](../SECURITY.md) for the complete write-protection model.
