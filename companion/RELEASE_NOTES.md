# Tokdash Companion 1.2.0

A release about connections and updates. The tray app now says why a server
can't be reached, can start that server's own update from Settings, and, for the
first time, updates itself from a signed release. New one-line installers set
it up on macOS and Windows.

## Changes

- **Connection problems have names.** "Offline" used to cover every failure.
  Each server now shows what went wrong:

  | What happened | Shown as |
  |---|---|
  | Connection refused | **Not running**, with `tokdash serve` as the hint |
  | DNS failure or unreachable host | **Can't reach this server** |
  | TLS failure | **Certificate error** |
  | HTTP 401 / 403 | **Not authorized**, keeping the server's error code |
  | HTTP 503 | **Busy**, or **rebuilding after an update** within 15 minutes of a version change |
  | Other 5xx | **Server error**, with a gateway hint for 502 / 504 |
  | 400 / 404 / 405 / 410 / 422 / 501 | **Incompatible server** |
  | A reply that isn't the expected JSON | **Bad response** |
  | Timeout | **Offline** |

  A server that is being updated reads **Restarting**, never Offline. With
  several servers, the summary names the shared cause when every server failed
  the same way.
- **Settings > Server update.** When the selected server has a Tokdash update,
  one click asks that server to run its own updater. This is the companion's
  only write to a server, and it happens only on your click. It checks first
  that the address still reaches the same install, joins an update that is
  already running instead of starting a second, and follows the job until the
  server is back. A local server is authorized the way the dashboard is. A
  remote one needs a pairing code from `tokdash update-enroll` on that machine;
  the session it opens is held in memory and sent only over https. Where an
  update can't run from here, the panel offers a copyable `tokdash update`.
- **Install and restart.** Direct-download builds update themselves from
  Settings > Updates. The download is installed only if its signature verifies
  against a key built into the app and it reports the version the release
  claims. The new copy is staged next to the running one and swapped in. If
  anything fails, including a crash mid-swap, the previous version is put back.
  Settings and launch at login are kept. Microsoft Store installs stay
  Store-managed and never self-update. Neither do copies run from the DMG or
  Downloads, read-only folders, or developer builds.
- **One-line installers.** Both install or upgrade the companion in place and
  verify the signature first:

  ```bash
  curl -fsSL https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.sh | bash
  ```

  ```powershell
  irm https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.ps1 | iex
  ```

  `--server URL` (`-Server URL`) points a new install at another Tokdash.
  `--with-backend` (macOS) also sets up the server through `pipx install tokdash`
  and `tokdash setup`. `--uninstall` (`-Uninstall`) removes the companion. The
  installers leave a Store install alone.
- **Update checks are opt-in again.** 1.1.0 switched automatic checks on by
  default, which its own privacy policy said it would not do. The choice now
  lives under a new setting that starts off, so you are asked once. **Check
  now** always works.
- **Hermes** rows wear the official Hermes mark.

## Server compatibility

The companion still works against Tokdash `1.5.2` or newer. Some surfaces need a
newer server, and each hides itself or falls back when the connected server is
older:

| Feature | Needs Tokdash |
|---|---|
| Activity glance (today, week) | `2.5.0` |
| Contribution grid (month, year) | `2.5.0` |
| Per-account quota attribution | `2.5.3` |
| Claude Code limit resets | `2.6.3` |
| Settings > Server update | `2.6.9`; older servers get `tokdash update` to copy |

## Updating from 1.1.0

1.1.0 has no updater, so move to 1.2.0 once by hand or with the installer:

- **Installer:** run the one-line command above. It upgrades in place and keeps
  your settings.
- **macOS by hand:** quit Tokdash Companion, open the DMG, drag the app to
  Applications, and choose **Replace**.
- **Windows portable by hand:** turn off launch at login, quit, replace the
  extracted folder, and turn launch at login back on.

From 1.2.0 on, later releases install from Settings > Updates > **Install and
restart**.

## Important: unsigned binaries

These binaries are **not code signed** by Apple or Microsoft. The `.sig` files
are this project's own update signatures. The in-app updater and the installers
check them. They are not an operating-system code signature.

- A copy the app or the installer downloads carries no quarantine flag on
  macOS and no Mark of the Web on Windows, so Gatekeeper and SmartScreen do not
  assess it. The signature check stands in for them.
- A DMG or ZIP you download in a browser is still assessed. macOS Gatekeeper
  will warn that Apple cannot verify the developer: if you trust this repository
  and the checksum, Control-click the app, choose **Open**, and confirm
  **Open**. Windows SmartScreen may show an unknown-publisher warning: choose
  **More info**, then **Run anyway**.
- Do not download these binaries from mirrors or third-party sites.

The Microsoft Store build is signed by the Store during certification and is not
covered by this policy.

## Assets

- `Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg` supports Apple Silicon
  and Intel Macs on macOS 14 or newer.
- `Tokdash-Companion-1.2.0-windows-x64-unsigned.zip` is a self-contained Windows
  11 x64 portable build. Windows 11 on Arm may run it through x64 emulation.
- `.sig` files: the detached update signature for each binary.
- `SHA256SUMS` covers both downloadable binaries.

The companion has no telemetry, credential discovery, or port scanning. It
connects only to the Tokdash endpoints you configure; to GitHub's public
releases API when you check for updates or turn on automatic checks; and to the
release download when you click **Install and restart**.
