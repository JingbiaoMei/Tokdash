# Tokdash Companion release guide

Tokdash Companion is versioned independently from the Python package.
`companion/VERSION` is the authority and release tags use
`companion-vX.Y.Z`. The current release is `1.2.0` and requires Tokdash `1.5.2`
or newer. Optional surfaces degrade gracefully against an older server, which
hides them rather than showing a zero: the Activity glance needs `2.5.0`, where
`/api/insights` first answers and `contributions[].intensity` first carries a
real value; per-account quota attribution needs `2.5.3`, where
`providers.*.accounts` is first served; Claude Code limit resets need `2.6.3`;
Settings -> Server update needs `2.6.9`, where `/api/update/*` and
`tokdash update-enroll` first ship, and offers `tokdash update` instead on an
older server.

## v1.2.0 assets

Publish one GitHub **release** with exactly these assets:

```text
Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg
Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg.sig
Tokdash-Companion-1.2.0-windows-x64-unsigned.zip
Tokdash-Companion-1.2.0-windows-x64-unsigned.zip.sig
SHA256SUMS
```

- The DMG contains one native `arm64 + x86_64` application.
- The ZIP contains one self-contained, single-file Windows x64 executable,
  the icon, Tokdash license, .NET third-party notices, and this guide.
- Windows x86 is unsupported. Windows 11 on Arm may run the x64 build through
  emulation; native ARM64 is a later target.
- MSIX is built by `companion/scripts/build_windows_msix.ps1` and published
  through the Microsoft Store, not as a GitHub release asset. The Store signs
  that package during certification, so this unsigned-binary policy covers only
  the GitHub ZIP and DMG.

1.2.0 is the first release built with update signing provisioned (see
[Update signing](#update-signing)): each binary is joined by its detached
signature, which the in-app updater and the one-line installers require. Every
later release has the same shape:

```text
Tokdash-Companion-X.Y.Z-macos-universal-unsigned.dmg
Tokdash-Companion-X.Y.Z-macos-universal-unsigned.dmg.sig
Tokdash-Companion-X.Y.Z-windows-x64-unsigned.zip
Tokdash-Companion-X.Y.Z-windows-x64-unsigned.zip.sig
SHA256SUMS
```

`-unsigned` in the binary names still means "not notarized / not Authenticode
signed"; the `.sig` files are the project's own update signatures, not an
operating-system code signature.

## Microsoft Store package

The release workflow builds the Store MSIX on every `companion-v*` tag, in the
same Windows job as the ZIP, and attaches it to the run as the
`tokdash-companion-<version>-store-msix` artifact. Download it from the workflow
run and upload it to Partner Center; nothing is built by hand.

It is an artifact rather than a release asset on purpose. Partner Center signs
the package it ingests, so what CI produces is unsigned, and Windows refuses to
install an unsigned MSIX outright — there is no click-through as there is for
SmartScreen. Publishing it next to the ZIP would only generate failed installs.

The artifact retains for one day, matching the repository-wide rule. If that
window is missed, re-run the `windows` job: the build is driven entirely by the
tag, so it reproduces the same package.

### Publishing a Store update

1. Land the change on `main` and bump `companion/VERSION`.
2. Run `python3 companion/scripts/check_release.py --tag companion-vX.Y.Z`.
3. Tag that commit `companion-vX.Y.Z` and push. One tag builds all three packages.
4. Download the `tokdash-companion-<version>-store-msix` artifact from the run.
5. Partner Center > the product > Packages: upload the `.msix`. Identity is matched
   here, so a mismatch is rejected at upload rather than in certification.
6. Update Store listings only if the copy changed. The current en-US and zh-Hans
   field text is kept out of the public repo, under
   `docs/local/companion/listing-paste/`.
7. Submit. Certification re-runs the Windows App Certification Kit tests on
   Microsoft's side; a local WACK pass is a pre-check, not a substitute.
8. Publication follows certification automatically.

`runFullTrust` approval is granted per product and carries across submissions. That
form reappears only if a package declares a restricted capability it did not have
before, so adding one means re-justifying it.

### Identity

The build needs the Partner Center identity triple in repository variables
(Settings > Secrets and variables > Actions > Variables):

| Variable | Value |
|---|---|
| `MSIX_IDENTITY_NAME` | `Package/Identity/Name` from Partner Center |
| `MSIX_PUBLISHER` | `Package/Identity/Publisher`, starting `CN=` |
| `MSIX_PUBLISHER_DISPLAY_NAME` | `Package/Properties/PublisherDisplayName` |

These are not secrets — they are readable in any installed package — but they
must match Partner Center exactly, since a mismatch is rejected at upload rather
than in certification. A dedicated step fails the build when any is unset,
because the build script would otherwise fall back to its test identity and
produce a package Partner Center rejects.

## v1.2.0 unsigned-binary policy

The maintainer explicitly accepted unsigned distribution for this GitHub
release. Every user-facing surface must say that the binaries are unsigned:

- Both binary filenames end in `-unsigned`.
- The release title includes `unsigned build`.
- Release notes explain the Gatekeeper and SmartScreen warnings.
- `SHA256SUMS` covers the final GitHub Release assets.
- The GitHub Release is published with `--latest=false`. It is an ordinary
  release, not a prerelease, but it must never take the repository's "Latest"
  pointer: this repo also publishes the Python package, and a companion tag
  newer than the newest `vX.Y.Z` would otherwise become what `/releases/latest`
  resolves to for everyone installing Tokdash itself.

Checksums detect file changes but do not establish a trusted publisher.
Developer ID/notarization and Windows Authenticode remain goals for a later
release. Do not silently replace the unsigned assets with signed binaries under
the same tag; publish a new companion version.

## Build and publication flow

The same builders are available for local validation:

```powershell
powershell -NoProfile -File companion/scripts/build_windows_release.ps1
```

```bash
bash companion/scripts/build_macos_release.sh
```

The scripts build in Release mode, keep WPF trimming disabled, use the
committed build number, and put `unsigned` in the filenames. The tag workflow:

1. verifies `companion-vX.Y.Z` against `companion/VERSION` and checks that the
   tagged commit is on `main`;
2. creates a draft GitHub release;
3. builds and tests Windows x64 and the macOS universal application;
4. uploads both binaries directly to the draft release;
5. builds the Store MSIX and attaches it to the run as an artifact, never to the
   release;
6. in the protected `companion-release-publish` environment, downloads those
   final assets, signs the DMG and ZIP with the update-signing key
   (`companion/scripts/sign_update_assets.sh`, writing `<asset>.sig`), generates
   `SHA256SUMS`, uploads the signatures and checksums, and publishes.

The public download path uses no Actions artifacts: the ZIP and DMG move through
the draft release. The single artifact is the Store MSIX, which has no public
download path by design. Artifact and log retention is one day.

The signing step cannot be exercised outside a real tag run; locally,
`tests/companion/test_companion_self_update.py` runs the same script against a
throwaway key, and `check_release.py` checks the workflow wiring.

## Update signing

Direct-download companions update themselves (Settings > Updates > **Install
and restart**), and the one-line installers fetch releases on their own. Both
install only a file whose detached ECDSA P-256 / SHA-256 signature verifies
against a public key compiled into the app or installer. The private key exists
only as the `COMPANION_UPDATE_SIGNING_KEY` secret of the `companion-release-publish`
environment and in the maintainer's offline backup.

Until a key is committed, nothing is signed, every build's updater is disabled
(it keeps opening the release page), and the installers require
`--allow-unverified`. The release workflow enforces the pairing: a committed key
without the secret, a secret without a committed key, or a secret whose public
half is not committed fails the publish job.

### Creating the key and the secret (once)

On a trusted machine, outside the checkout:

```bash
umask 077
openssl ecparam -name prime256v1 -genkey -noout -out companion-update-signing.key.pem
openssl ec -in companion-update-signing.key.pem -pubout -out companion-update-signing.pub.pem
```

Then, from the repository root:

```bash
python3 companion/scripts/update_signing.py add /path/to/companion-update-signing.pub.pem
python3 companion/scripts/check_release.py
gh secret set COMPANION_UPDATE_SIGNING_KEY --env companion-release-publish < /path/to/companion-update-signing.key.pem
```

`add` writes the public key into `companion/update-signing/public-keys.pem` and
regenerates every embedded copy (`SelfUpdate.swift`, `SelfUpdate.cs`,
`install.sh`, `install.ps1`). Commit those five files through a normal PR; the
first companion release built from that commit is the first one whose updater
and installers verify signatures.

Keep the private key file in offline storage (a password manager or encrypted
backup) and delete the working copy. Never commit it, paste it into an issue or
log, or add it as a repository-level secret: only the environment-scoped secret
keeps it away from build jobs, which run before the environment's approval.

`companion/update-signing/test-vector.json` is a TEST-ONLY signature fixture
made with a throwaway key; `check_release.py` fails if that key is ever
trusted.

### Rotating or revoking the key

Builds in the wild trust only the keys they were built with, so rotate in two
releases:

1. Generate a new key pair as above and `add` the new public key (the newest key
   is listed first; both are now trusted). Release a companion version with the
   secret still holding the old key.
2. Once users have that version, replace the secret with the new private key
   (`gh secret set ...` again), remove the old key's block from
   `public-keys.pem`, run `python3 companion/scripts/update_signing.py sync`, and
   release. Builds older than step 1 can no longer self-update and must use the
   installer or a manual download once.

If the private key is compromised, skip step 1: remove the key, sync, set a new
secret, and release immediately. Every older build then has to be updated
manually; say so in the release notes.

## In-app updates

"Check for updates automatically" is off by default and is a separate consent
from anything the server's dashboard asks (the dashboard's own PyPI check is
unrelated). "Check now" always works. A check only compares companion versions;
it never updates the Tokdash server, which has its own version and its own
update path (`tokdash update`).

When an update is available, a direct-download build shows **Install and
restart** next to the release link. It downloads the asset and its signature,
verifies the signature, checks the version inside the package, stages the new
copy beside the current one, swaps it in, and starts it. The previous copy is
kept until the new one signals that it started (30 seconds), and is restored
otherwise, also after a crash mid-update on the next launch. Settings and launch
at login are unchanged.

Install is not offered (the release link remains) when:

- the app is the Microsoft Store build: the Store owns its updates;
- no signing key is compiled into the build;
- macOS runs the app from a translocated or read-only location (a mounted DMG,
  or straight from Downloads before it was moved), or the folder is not
  writable; on Windows, the folder is not writable or the build is a developer
  build.

A release without a `.sig` (1.1.0 and older) stops at **Install and restart**
with an explanation before anything is downloaded; the release link still works.

## Install, update, and remove

### One-line installers

The installers fetch the newest companion release (or `--version` /
`-Version`), verify its signature, install it through a staged swap, and print
what was installed, where settings live, how it updates, and how to remove it.
Re-running upgrades in place and never changes existing settings or launch at
login.

macOS (installs to `/Applications`, or `~/Applications` when that is not
writable):

```bash
curl -fsSL https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.sh | bash
```

Windows (installs to `%LOCALAPPDATA%\Programs\TokdashCompanion` and adds a Start
menu shortcut; refuses when the Microsoft Store build is installed):

```powershell
irm https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.ps1 | iex
```

Companion-only is the default: the app connects to `http://127.0.0.1:55423`, or
to the server given with `--server URL` / `-Server URL` (written only when no
settings exist yet). On macOS, `--with-backend` also sets up the Tokdash server
on the same Mac by running the documented `pipx install tokdash` and
`tokdash setup`, and skips that when a server already answers on
`127.0.0.1:55423`; the server then updates with `tokdash update`, never through
the companion. On Windows the server runs where the agents run (often WSL), so
the PowerShell installer does not install it.

Other options: `--dry-run` / `-DryRun`, `--no-launch` / `-NoLaunch`,
`--uninstall` / `-Uninstall` (add `--purge-settings` / `-PurgeSettings` to
delete settings too), and `--allow-unverified` / `-AllowUnverified`, which
installs a release that has no signature (such as 1.1.0) after checking it
against `SHA256SUMS` only. To pass options through a pipe, use
`curl ... | bash -s -- --server URL` or
`& ([scriptblock]::Create((irm URL))) -Server URL`.

The installers honour download and key overrides only when
`TOKDASH_COMPANION_INSTALLER_TESTING=1`; the test suite uses that with a local
fake release server and a temporary `HOME` / `LOCALAPPDATA`.

### macOS

1. Verify the DMG against `SHA256SUMS`.
2. Open the DMG and drag TokdashCompanion to Applications.
3. Because this build is unsigned, Control-click the app, choose **Open**,
   then confirm **Open** if you trust this repository and checksum.
4. Start Tokdash, then open TokdashCompanion.
5. To update, use Settings > Updates > **Install and restart** (signed releases),
   re-run the installer, or quit the companion and replace the application.
6. To remove it, disable **Launch at Login**, quit, and delete the application.
7. Optional settings cleanup: delete
   `~/Library/Application Support/TokdashCompanion`.

### Windows portable ZIP

1. Verify the ZIP against `SHA256SUMS`, then extract it to a stable directory.
2. Run `TokdashCompanion.exe`. SmartScreen may report an unknown publisher;
   choose **More info** and **Run anyway** only if you trust this repository and
   checksum.
3. Launch at login is opt-in. It uses only the named
   `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` value, quotes the
   absolute executable path, and passes `--startup`.
4. Moving the extracted directory invalidates and removes the stale startup
   entry. Re-enable the setting from the new location.
5. To update, use Settings > Updates > **Install and restart** (signed releases)
   or re-run the installer; both keep the folder, so launch at login keeps
   working. To update by hand, quit, replace the files in the same directory,
   and restart.
6. To remove it, disable launch at login, quit, and delete the directory.
7. Optional settings cleanup: delete `%LOCALAPPDATA%\TokdashCompanion`.

Because the Windows build is self-contained, relevant .NET servicing updates
require a new companion build.

## Release controls

Before merging:

- Preserve the companion commits with a merge commit; do not squash or rebase.
- Merge current `main` into the branch first.
- Pass the complete Python suite and Release-mode Windows/macOS suites.
- Treat Swift and Clang warnings as errors.
- Pass `python3 companion/scripts/check_release.py`.
- Keep every external Action pinned to a reviewed 40-character commit SHA.

Before tagging:

- Record the maintainer's explicit acceptance of unsigned distribution.
- Protect the publish environment and restrict it to `companion-v*`.
- Confirm both filenames and the release title clearly say `unsigned`.
- Complete the maintainer's visual verification pass on clean standard-user
  Windows and macOS systems.
- Verify the downloaded ZIP and DMG, not runner staging files.
- Confirm the companion makes network requests only to the explicitly
  configured Tokdash endpoint and, when the user requests or enables update
  checks, GitHub's public releases API, plus the release download when the user
  clicks **Install and restart**. It performs no telemetry, credential
  discovery, or port scanning.
- Once a key is committed, confirm `COMPANION_UPDATE_SIGNING_KEY` is set on the
  `companion-release-publish` environment (not the repository), and after
  publishing, that each binary has its `.sig` and the installer verifies it.
- Tag the current merged `main` commit only. Never replace assets under an
  existing tag; release fixes under a new companion version.

For the Store track specifically:

- Confirm the three `MSIX_*` repository variables are still set; the build fails
  fast without them rather than producing a test-identity package.
- Never attach the `.msix` to the GitHub Release. `check_release.py` enforces this.
- Confirm `companion/VERSION` has a non-zero major. The Store rejects a zero major,
  and it reserves the fourth version field, which the builder pins to `0`.
- A version already accepted by the Store cannot be resubmitted; ship a bump.
