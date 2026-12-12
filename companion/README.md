# Tokdash Companion

Native, lightweight menu-bar / notification-area clients for the Tokdash
service. macOS uses SwiftUI `MenuBarExtra`; Windows uses C#/WPF with
Win32 `Shell_NotifyIconW` interop. Both read the existing Tokdash HTTP API -
they do not parse logs, calculate prices, scan credentials, or replace the
web dashboard.

## Install

macOS 14 or newer:

```bash
curl -fsSL https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.sh | bash
```

Windows 11 x64 (PowerShell):

```powershell
irm https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.ps1 | iex
```

Both install only the companion, connect it to `http://127.0.0.1:55423`, verify
the download's signature, and print where everything went and how to update or
remove it. Add `--server URL` (`-Server URL` on Windows) to point a new install at
another Tokdash server, or `--with-backend` on macOS to also set up the Tokdash
server through `pipx install tokdash` and `tokdash setup`. Re-running upgrades in
place and keeps settings and launch at login. The Microsoft Store build updates
through the Store; the installer leaves it alone.

Releases from 1.2.0 on are signed. An older release, such as 1.1.0, has no
signature, so installing it with `--version` needs `--allow-unverified`
(`-AllowUnverified`), which checks the download against `SHA256SUMS` only, for
example `curl -fsSL .../install.sh | bash -s -- --version 1.1.0 --allow-unverified`.

Direct-download builds from 1.2.0 on update themselves from Settings > Updates >
**Install and restart**; 1.1.0 has no updater, so move off it once by hand or with
the installer. Update checks are off until you turn them on.
Details: [`docs/RELEASE.md`](docs/RELEASE.md#install-update-and-remove).

## Layout

```
companion/
  docs/                 frozen planning docs + IMPLEMENTATION_SPEC (authority)
    UI_CONCEPT.html     approved visual prototype (visual authority)
    IMPLEMENTATION_SPEC.md   reconciled implementation spec
    COMPANION_APP_PLAN.md    historical product plan
    UI_CONTENT_SPEC.md       historical content spec
    RESEARCH.md              platform research
  contract/             shared API contract + fixtures + expected behavior
    COMPANION_API.md
    fixtures/           realistic JSON responses from the Tokdash API
    expected/           observable UI outcomes per state
  assets/               logo assets (PNG)
  macos/                SwiftUI app + tests (built on the MacBook via SSH)
  windows/              C#/WPF app + tests (built on Windows via PowerShell)
  scripts/              version checks, native release packaging, update signing
  install/              one-line installers (install.sh for macOS, install.ps1 for Windows)
  update-signing/       trusted update-signing public keys + a TEST-ONLY vector
  VERSION               companion release version (independent of Python)
```

## Authority order

When documents disagree, the order is:

1. `companion/docs/IMPLEMENTATION_SPEC.md` - reconciled implementation spec.
2. `companion/docs/UI_CONCEPT.html` - approved visual prototype.
3. `companion/contract/COMPANION_API.md` - API contract.
4. `companion/docs/COMPANION_APP_PLAN.md` and `UI_CONTENT_SPEC.md` - history.

The HTML prototype is the visual authority. The planning Markdown predates the
final HTML and describes separate Usage/Quota views; the HTML replaced those
with one combined spend-first surface and an inline Low/All quota selector.
`IMPLEMENTATION_SPEC.md` records the reconciliation.

## Build authority

| Platform | Authority | How |
|---|---|---|
| macOS | MacBook | `ssh macbook`, then `xcodebuild` against Xcode 26.6 / Swift 6.3.3 |
| Windows | Windows host | `powershell.exe -NoProfile -Command "dotnet build ..."` |

WSL is the source-of-truth checkout. Git sync carries edits to each native
host. See `docs/IMPLEMENTATION_SPEC.md` §10.

## Out of scope

Electron, Tauri, webview, telemetry, credential scanning, third-party UI
frameworks, installing the Tokdash server. The companion is a read-only client
with two deliberate exceptions, both on the user's click: it installs a signed
update of itself, and Settings -> Server update asks the selected server to run
its own update (`contract/COMPANION_API.md` "Server update (the one write)").
The companion never installs or updates the server itself.

## Status

Native builds and automated tests pass; packaging and CI are tracked in the
repository. The maintainer accepted explicitly labelled unsigned binaries for the
GitHub releases; Authenticode and Developer ID signing remain later distribution
improvements. The Microsoft Store build is a separate track and *is* signed, by
Microsoft, during certification.

Release details, artifact names, install/update/uninstall steps, and the unsigned
binary policy are in [`docs/RELEASE.md`](docs/RELEASE.md).
