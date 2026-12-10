"""The sign-in page a browser gets instead of the dashboard when an access token is required.

Self-contained on purpose: it loads no script, style sheet, font or image from anywhere,
because every other path on the server is behind the same gate this page exists to pass.
It carries no usage data, sends the token only in the body of one same-origin POST, and
never puts it in a URL.
"""
from __future__ import annotations

import json
import secrets

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex">
<title>Tokdash</title>
<style>
  :root { --bg: #f6f7fb; --card: #ffffff; --text: #1c2030; --muted: #5d6478; --line: #d8dce8;
          --accent: #5b5bd6; --accent-text: #ffffff; --warn: #8a5a00; --warn-bg: #fff4d6; --error: #b42318; }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #11131a; --card: #1a1d27; --text: #e8eaf2; --muted: #9aa1b5; --line: #2c3142;
            --accent: #8b8bf0; --accent-text: #11131a; --warn: #f5c76b; --warn-bg: #3a2e12; --error: #ff8a80; }
  }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 16px;
         background: var(--bg); color: var(--text);
         font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif; }
  main { width: 100%; max-width: 380px; background: var(--card); border: 1px solid var(--line);
         border-radius: 14px; padding: 28px 24px; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  p { margin: 0 0 18px; color: var(--muted); font-size: 14px; }
  label { display: block; font-size: 13px; font-weight: 600; margin-bottom: 6px; }
  input[type=password] { width: 100%; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--line);
         background: transparent; color: var(--text); font: inherit; }
  input[type=password]:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
  button { margin-top: 14px; width: 100%; padding: 10px 12px; border: 0; border-radius: 8px;
           background: var(--accent); color: var(--accent-text); font: inherit; font-weight: 600; cursor: pointer; }
  button[disabled] { opacity: .6; cursor: progress; }
  .status { min-height: 20px; margin: 12px 0 0; font-size: 13px; color: var(--error); }
  .warn { display: none; margin: 0 0 16px; padding: 8px 10px; border-radius: 8px; font-size: 13px;
          background: var(--warn-bg); color: var(--warn); }
  .hidden { display: none; }
</style>
</head>
<body>
<main>
  <h1 id="title">Sign in to Tokdash</h1>
  <p id="lead">This server asks for its access token before it shows any usage.</p>
  <div class="warn" id="plain"></div>
  <form id="form" method="post" autocomplete="on">
    <input class="hidden" type="text" name="username" autocomplete="username" value="tokdash" tabindex="-1" aria-hidden="true">
    <label for="token" id="label">Access token</label>
    <input id="token" name="password" type="password" autocomplete="current-password" required autofocus spellcheck="false">
    <button id="submit" type="submit">Sign in</button>
    <div class="status" id="status" role="alert" aria-live="polite"></div>
  </form>
</main>
<script nonce="__NONCE__">
(() => {
  const configured = __BASE__;
  const path = window.location.pathname || "/";
  const base = configured || ((path === "/tokdash" || path.startsWith("/tokdash/")) ? "/tokdash" : "");
  const zh = (__LANG__ || navigator.language || "").toLowerCase().startsWith("zh");
  const text = zh ? {
    title: "登录 Tokdash", lead: "此服务器需要访问令牌才会显示用量。", label: "访问令牌", submit: "登录",
    invalid: "令牌不正确。", limited: "尝试次数过多，请 {m} 分钟后再试。", failed: "登录失败（HTTP {s}）。",
    network: "无法连接到服务器。", plain: "此连接未加密：令牌会以明文传输。在不受信任的网络上请通过 HTTPS 访问。"
  } : {
    title: "Sign in to Tokdash", lead: "This server asks for its access token before it shows any usage.",
    label: "Access token", submit: "Sign in", invalid: "That token is not right.",
    limited: "Too many attempts. Try again in {m} minutes.", failed: "Sign-in failed (HTTP {s}).",
    network: "Could not reach the server.",
    plain: "This connection is not encrypted: the token travels in plain text. Use HTTPS on any network you do not trust."
  };
  if (zh) document.documentElement.lang = "zh-CN";
  for (const id of ["title", "lead", "label", "submit"]) document.getElementById(id).textContent = text[id];
  const host = window.location.hostname;
  const loopback = host === "localhost" || host === "[::1]" || host === "::1" || /^127\\./.test(host);
  if (window.location.protocol === "http:" && !loopback) {
    const warn = document.getElementById("plain");
    warn.textContent = text.plain;
    warn.style.display = "block";
  }
  const form = document.getElementById("form");
  const field = document.getElementById("token");
  const button = document.getElementById("submit");
  const status = document.getElementById("status");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    status.textContent = "";
    button.disabled = true;
    try {
      const response = await fetch(`${base}/api/access/login`, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: field.value }),
      });
      if (response.ok) { window.location.reload(); return; }
      let payload = null;
      try { payload = await response.json(); } catch (_error) { payload = null; }
      const code = payload && payload.error;
      if (code === "access_token_rate_limited") {
        const minutes = Math.max(1, Math.ceil(Number(response.headers.get("Retry-After") || 60) / 60));
        status.textContent = text.limited.replace("{m}", String(minutes));
      } else if (code === "access_token_invalid") {
        status.textContent = text.invalid;
        field.select();
      } else {
        status.textContent = text.failed.replace("{s}", String(response.status));
      }
    } catch (_error) {
      status.textContent = text.network;
    } finally {
      button.disabled = false;
    }
  });
})();
</script>
</body>
</html>
"""


def _js_string(value: str) -> str:
    """A JSON string literal that cannot close the surrounding <script> element."""
    return (
        json.dumps(value)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def render_login_page(base_path: str = "", lang: str = "") -> tuple[str, str]:
    """Return ``(html, csp)``: the page and the Content-Security-Policy that goes with it.

    The script runs under a per-response nonce, so the policy can forbid every other
    script, any framing (no clickjacking the token field), and any request that is not
    back to this origin.
    """
    nonce = secrets.token_urlsafe(16)
    html = (
        _PAGE.replace("__NONCE__", nonce)
        .replace("__BASE__", _js_string(base_path or ""))
        .replace("__LANG__", _js_string(lang or ""))
    )
    csp = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        "style-src 'unsafe-inline'; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    )
    return html, csp
