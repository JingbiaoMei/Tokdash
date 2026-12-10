# Tokdash Companion privacy policy

Partner Center accepts either a privacy policy URL or policy text entered directly into
the submission. A hosted URL is the more durable option and is what this text is written
for; GitHub Pages on the Tokdash repository is the least-effort route. Note that a raw
GitHub Markdown file renders as source rather than a policy page, so publish it as a
page rather than linking the .md directly.

Published at <https://tokdash.github.io/privacy/>.

Last updated: 2026-12-10.

---

## What Tokdash Companion is

Tokdash Companion is a notification-area (system tray) client for Tokdash, a service you
run on your own machine or on a machine you control. The companion displays usage and
quota figures that the Tokdash service reports. It is a viewer; it does not itself gather
usage data.

## Data collected

None. Tokdash Companion collects no personal information, sends no analytics or telemetry,
and has no server component operated by the developer.

## Data stored on your device

Your settings — server addresses and labels, notification thresholds, language, launch-at-
login preference, and update-check preference — are stored on your device. In the
Microsoft Store build they live in the app's own package storage and are removed when you
uninstall the app. Installing a companion update never changes them.

Usage and quota figures are held in memory while the app is running and are not written to
disk.

## Network connections

Tokdash Companion connects only to:

1. **The Tokdash server addresses you configure.** The default is `http://127.0.0.1:55423`
   on your own machine. If you add another address, the companion connects to that one
   too. It connects to nothing you have not entered.
2. **GitHub's public releases API**, only in the direct-download (non-Store) build, and only
   when you ask: either you turn on "Check for updates automatically" (off by default; at
   most one check a day), or you click "Check now". The request is unauthenticated and
   sends no information about you or your usage beyond what any web request carries (your
   IP address and an app-version User-Agent).
3. **GitHub's release downloads** (`github.com`, which hands the file to GitHub's download
   servers), only when you click "Install and restart" for a companion update. The app
   downloads that release's installer file and its signature, and nothing else.

The Microsoft Store build never contacts GitHub; the Store delivers its updates.

No data is sent to the developer.

## Companion updates

Updates are never installed on their own. When a newer companion is available, the
direct-download build offers "Install and restart". The downloaded file is installed only
if its digital signature verifies against a key built into the app (ECDSA P-256, made by
the project's release process); a file that fails the check is deleted. On macOS, a file
the app downloads itself is not marked as downloaded from the internet (it carries no
quarantine attribute), so Gatekeeper does not inspect it; on Windows such a file carries
no Mark of the Web, so SmartScreen does not either. The signature check is what stands in
for both. The previous version stays in place
until the new one has started, and is put back if it does not. Your settings and launch at
login are kept.

The one-line installers (`companion/install/install.sh`, `install.ps1`) make the same
GitHub requests and the same signature check when you run them.

## What the app does not do

It does not read browser data, credential stores, or session files. It does not scan your
network or enumerate ports. It does not run background services beyond its own tray
process, and it does not install or download any software other than a signed update of
itself that you chose to install. It never installs the Tokdash server. Settings ->
Server update, when you click it, only asks the server you selected to run its own
updater; the server does the update.

## Permissions

The app runs as a full-trust desktop application (`runFullTrust`). This is what a packaged
WPF desktop application requires; it is not used to access anything described above as
out of scope.

## Website analytics

This section is about the tokdash.github.io **website**, not the app.

The website uses Google Analytics, which sets cookies and collects standard usage data
such as pages visited, approximate location, browser, and device. That is a property of
the website only. The application itself contains no analytics and no telemetry, and
visiting the website is not required to use it.

Keeping the two separate matters: "the app collects nothing" and "the website uses
analytics" are both true, and a policy that stated only the first would be misleading to
anyone who inspected the site.

## Children

The app is not directed at children and collects no information from anyone.

## Changes

Material changes to this policy will be published at this URL with an updated date.

## Contact

Open an issue at <https://github.com/JingbiaoMei/Tokdash/issues>.
