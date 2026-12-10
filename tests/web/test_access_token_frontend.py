"""Dashboard side of the access token: which request carries which server's token.

Runs the shipped functions from index.html under Node with `fetch` stubbed, so the
assertions are about what the code sends, not about strings in the page.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from support.frontend import extract_js_function, index_source, needs_node, run_node

PAGE = "http://127.0.0.1:55423"


def _binding(source: str, name: str) -> str:
    match = re.search(rf"^\s*(?:const|let) {re.escape(name)} = .*?;(\s*//.*)?$", source, re.MULTILINE)
    assert match, name
    return match.group(0).strip()


def _functions(source: str) -> list[str]:
    names = [
        "function newId(prefix) {",
        "function normalizeRouteUrl(value) {",
        "function routeUrlParts(value) {",
        "function isLoopbackHostname(hostname) {",
        "function tailnetSuffix(hostname) {",
        "function predictBlocked(pageUrl, routeUrl) {",
        "function routeMedianMs(state) {",
        "function routePath(route, path) {",
        "function tokdashShaped(payload) {",
        "function routeLevelError(error) {",
        "function newRouteRuntime() {",
        "function setRouteState(routeId, patch) {",
        "function routeBackoffReady(routeId, now = Date.now()) {",
        "function loadRouteAccessTokens(storage = localStorage) {",
        "function setRouteAccessToken(routeUrl, token, storage = localStorage) {",
        "function routeAccessTokenFor(",
        "function withRouteAccessToken(",
        "function accessTokenErrorCode(error) {",
        "function isPageOriginUrl(url) {",
        "function reloadForSignIn() {",
        "function markRouteNeedsToken(routeId, error) {",
        "function markRouteBlocked(routeId, url, error) {",
        "function markRouteFailure(routeId, url, error) {",
        "async function probeOnce(route, accessToken = '') {",
        "async function probeRoute(",
        "function hostRoutes(host) {",
        "function beatsIncumbent(challengerMs, incumbentMs) {",
        "function rankRoutes(",
        "function hostRouteById(server, routeId) {",
        "function activeRouteIdFor(host, runtime = routeRuntime) {",
        "function activeRouteFor(host) {",
        "function serverPath(server, path) {",
        "function viaRoute(server, route) {",
        "async function fetchJson(",
        "function pickRoute(",
        "async function fetchFromHost(",
    ]
    return [
        _binding(source, "LOCAL_HOST_ID"),
        _binding(source, "ROUTE_PROBE_SAMPLES"),
        _binding(source, "ROUTE_PROBE_TIMEOUT_MS"),
        _binding(source, "ROUTE_PROBE_BACKOFF_CAP_MS"),
        _binding(source, "ROUTE_FLAP_MARGIN_MS"),
        _binding(source, "ROUTE_FLAP_MARGIN_RATIO"),
        _binding(source, "LOOPBACK_HOSTNAMES"),
        _binding(source, "SERVER_TOKENS_STORAGE_KEY"),
        _binding(source, "ROUTE_AUTH_BACKOFF_MS"),
        f"const location = {{ origin: '{PAGE}', href: '{PAGE}/' }};",
        f"const PAGE_ROUTE_URL = '{PAGE}';",
        "const t = (key) => key;",
        "const appPath = (path) => path;",
        "const store = new Map();",
        "const localStorage = { getItem: (k) => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)) };",
        "let reloads = 0;",
        "const window = { location: { reload: () => { reloads += 1; } } };",
        "const performance = { now: () => Date.now() };",
        "const routeRuntime = {};",
        "const hostActiveRouteId = new Map();",
        "let accessReloadPending = false;",
        "var routeAccessTokens = {};",
        # Every request the code makes, with the Authorization header it carried.
        "const sent = [];",
        "let answers = {};",
        "globalThis.fetch = async (url, options = {}) => {",
        "  const headers = options.headers || {};",
        "  sent.push({ url, auth: headers.Authorization || null, credentials: options.credentials || null, redirect: options.redirect || null });",
        "  const answer = Object.entries(answers).find(([prefix]) => String(url).startsWith(prefix));",
        "  if (!answer) throw new TypeError('Failed to fetch');",
        "  const [status, body] = answer[1];",
        "  return { ok: status >= 200 && status < 300, status, json: async () => body };",
        "};",
        *[extract_js_function(source, name) for name in names],
    ]


def _run(tmp_path: Path, name: str, body: str, value=None):
    harness = tmp_path / f"{name}.js"
    harness.write_text(
        "\n".join(_functions(index_source()))
        + "\nconst input = JSON.parse(process.argv[2]);\n"
        + "const main = async () => " + body + ";\n"
        + "main().then((result) => process.stdout.write(JSON.stringify(result)));\n",
        encoding="utf-8",
    )
    return json.loads(run_node(harness, json.dumps(value if value is not None else {})))


@needs_node
def test_a_token_goes_only_to_the_route_it_was_entered_for(tmp_path):
    out = _run(tmp_path, "match", """(() => {
      const tokens = { 'https://box.tail1.ts.net/tokdash': 'T-PREFIX', 'https://box.tail1.ts.net': 'T-ROOT',
                       'http://10.0.0.5:55423': 'T-LAN' };
      const f = (url) => routeAccessTokenFor(url, tokens, location.origin);
      return {
        prefix: f('https://box.tail1.ts.net/tokdash/api/usage'),
        root: f('https://box.tail1.ts.net/api/usage'),
        lookalikePath: f('https://box.tail1.ts.net/tokdashx/api/usage'),
        lan: f('http://10.0.0.5:55423/health'),
        otherPort: f('http://10.0.0.5:55424/health'),
        otherScheme: f('https://10.0.0.5:55423/health'),
        suffixHost: f('http://10.0.0.5.evil.example:55423/health'),
        page: f('http://127.0.0.1:55423/api/usage'),
        relative: f('/api/usage'),
      };
    })()""")
    assert out == {
        "prefix": "T-PREFIX", "root": "T-ROOT", "lookalikePath": "T-ROOT", "lan": "T-LAN",
        "otherPort": "", "otherScheme": "", "suffixHost": "", "page": "", "relative": "",
    }


@needs_node
def test_request_options_carry_the_header_without_cookies_or_redirects(tmp_path):
    out = _run(tmp_path, "options", """(() => {
      routeAccessTokens = { 'http://10.0.0.5:55423': 'T-LAN' };
      const base = { method: 'POST', headers: { 'Content-Type': 'application/json' } };
      const remote = withRouteAccessToken('http://10.0.0.5:55423/api/x', base);
      const pairs = withRouteAccessToken('http://10.0.0.5:55423/api/x', { headers: [['X-A', '1']] });
      const map = withRouteAccessToken('http://10.0.0.5:55423/api/x', { headers: new Map([['X-B', '2']]) });
      const untouched = { cache: 'no-store' };
      return {
        remote, pairs: pairs.headers, map: map.headers, baseKept: base.headers,
        noToken: withRouteAccessToken('http://10.0.0.6:55423/api/x', untouched) === untouched,
        pageIgnoresOverride: withRouteAccessToken('http://127.0.0.1:55423/api/x', untouched, 'TYPED') === untouched,
        override: withRouteAccessToken('http://10.0.0.9:1/health', {}, 'TYPED').headers.Authorization,
      };
    })()""")
    assert out["remote"] == {
        "method": "POST",
        "headers": {"Content-Type": "application/json", "Authorization": "Bearer T-LAN"},
        "credentials": "omit",
        "redirect": "error",
    }
    assert out["pairs"] == {"X-A": "1", "Authorization": "Bearer T-LAN"}
    assert out["map"] == {"X-B": "2", "Authorization": "Bearer T-LAN"}
    assert out["baseKept"] == {"Content-Type": "application/json"}  # the caller's object is not mutated
    assert out["noToken"] and out["pageIgnoresOverride"]
    assert out["override"] == "Bearer TYPED"


@needs_node
def test_stored_tokens_are_canonical_and_junk_is_dropped(tmp_path):
    out = _run(tmp_path, "storage", """(() => {
      store.set(SERVER_TOKENS_STORAGE_KEY, JSON.stringify({ 'HTTPS://Box.ts.net/tokdash/': ' T1 ', 'not a url': 'x', 'http://a:1': 7, 'http://b:2': '' }));
      const loaded = loadRouteAccessTokens(localStorage);
      routeAccessTokens = loaded;
      setRouteAccessToken('http://c:3/', 'T3');
      setRouteAccessToken('https://box.ts.net/tokdash', '');
      return { loaded: { ...loaded }, saved: JSON.parse(store.get(SERVER_TOKENS_STORAGE_KEY)),
               broken: (store.set(SERVER_TOKENS_STORAGE_KEY, '[1,2]'), loadRouteAccessTokens(localStorage)) };
    })()""")
    assert out["saved"] == {"http://c:3": "T3"}
    assert out["broken"] == {}


@needs_node
def test_a_server_asking_for_its_token_is_not_called_down(tmp_path):
    out = _run(tmp_path, "probe", """(async () => {
      answers = { 'http://10.0.0.5:55423/': [401, { error: 'access_token_required', detail: 'x' }] };
      const route = { id: 'r1', url: 'http://10.0.0.5:55423', kind: 'added' };
      const before = Date.now();
      const probe = await probeRoute(route, { bypassBackoff: true });
      const state = routeRuntime.r1;
      const again = await probeRoute(route);   // still benched: no request
      return { probe, state: state.state, code: state.authCode, waitsMs: state.nextTryAt - before,
               again: again.kind, requests: sent.length };
    })()""")
    assert out["probe"] == {"ok": False, "kind": "auth", "code": "access_token_required"}
    assert out["state"] == "auth" and out["code"] == "access_token_required"
    assert out["waitsMs"] >= 10 * 60 * 1000 - 1000
    assert out["again"] == "backoff" and out["requests"] == 1


@needs_node
def test_a_read_fails_over_past_an_address_that_wants_a_token(tmp_path):
    out = _run(tmp_path, "failover", """(async () => {
      answers = {
        'https://box.tail1.ts.net/': [401, { error: 'access_token_invalid', detail: 'no' }],
        'http://10.0.0.5:55423/': [200, { total_tokens: 7 }],
      };
      routeAccessTokens = { 'https://box.tail1.ts.net': 'T-SERVE', 'http://10.0.0.5:55423': 'T-LAN' };
      const host = { id: 'box', label: 'Box', choice: 'auto', instanceId: '', routes: [
        { id: 'serve', url: 'https://box.tail1.ts.net', kind: 'added' },
        { id: 'lan', url: 'http://10.0.0.5:55423', kind: 'added' },
      ] };
      routeRuntime.serve = { ...newRouteRuntime(), state: 'ok', samples: [5] };
      routeRuntime.lan = { ...newRouteRuntime(), state: 'ok', samples: [50] };
      const payload = await fetchFromHost(host, '/api/usage');
      return { payload, serve: routeRuntime.serve.state, code: routeRuntime.serve.authCode, sent };
    })()""")
    assert out["payload"] == {"total_tokens": 7}
    assert out["serve"] == "auth" and out["code"] == "access_token_invalid"
    assert [(s["url"], s["auth"]) for s in out["sent"]] == [
        ("https://box.tail1.ts.net/api/usage", "Bearer T-SERVE"),
        ("http://10.0.0.5:55423/api/usage", "Bearer T-LAN"),
    ]
    assert all(s["redirect"] == "error" and s["credentials"] == "omit" for s in out["sent"])


@needs_node
def test_losing_the_pages_own_sign_in_reloads_into_the_sign_in_page(tmp_path):
    out = _run(tmp_path, "reload", """(async () => {
      answers = {
        '/api/': [401, { error: 'access_token_required', detail: 'x' }],   // the page's own, relative
        'http://10.0.0.5:55423/': [401, { error: 'access_token_required', detail: 'x' }],
      };
      const errors = [];
      for (const url of ['http://10.0.0.5:55423/api/usage', '/api/usage', '/api/tools']) {
        try { await fetchJson(url); } catch (error) { errors.push(error.status); }
      }
      await new Promise((resolve) => setTimeout(resolve, 5));
      return { errors, reloads, pageAuth: sent.filter((s) => !s.url.startsWith('http://10.')).map((s) => s.auth) };
    })()""")
    # Another server's 401 is that server's problem; this page's own 401 reloads once.
    assert out == {"errors": [401, 401, 401], "reloads": 1, "pageAuth": [None, None]}
