#!/usr/bin/env bash
# Tokdash Companion installer for macOS.
#
#   curl -fsSL https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/companion/install/install.sh | bash
#
# Pass options after `bash -s --`, for example a companion that reads a remote server:
#
#   curl -fsSL .../install.sh | bash -s -- --server https://host.tailnet.ts.net
#
# What it does: finds the newest companion release (or --version), downloads the DMG and
# its detached signature, verifies the signature against the public key embedded below,
# and copies TokdashCompanion.app into /Applications (or ~/Applications when /Applications
# is not writable) through a staged swap that puts the previous copy back on any failure.
# Re-running upgrades in place and keeps settings and launch at login.
#
# It never installs the Tokdash server unless you pass --with-backend, and then only by
# running the documented `pipx install tokdash` + `tokdash setup`, so the server keeps one
# install, one service, and one update path (`tokdash update`).
#
# Run with --help for every option. Options also read TOKDASH_COMPANION_* variables.
set -euo pipefail

REPO="JingbiaoMei/Tokdash"
SCRIPT_URL="https://raw.githubusercontent.com/$REPO/main/companion/install/install.sh"
BUNDLE_ID="com.tokdash.companion"
APP_NAME="TokdashCompanion.app"
DEFAULT_SERVER="http://127.0.0.1:55423"
MIN_MACOS_MAJOR=14

# BEGIN UPDATE-SIGNING KEYS - generated from companion/update-signing/public-keys.pem by companion/scripts/update_signing.py; do not edit by hand.
TRUSTED_PUBLIC_KEYS="
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE+1RYGuX1L2iEYTh+5heTHIbCA5g3LF8pZ+xs3n3kXWXtv6M/UDmIDg4fWuyOi1JjaxAOUBcMh9ut+JL1AOcbrA==
"
# END UPDATE-SIGNING KEYS

version="${TOKDASH_COMPANION_VERSION:-}"
dest="${TOKDASH_COMPANION_DEST:-}"
server="${TOKDASH_COMPANION_SERVER:-}"
with_backend="${TOKDASH_COMPANION_WITH_BACKEND:-0}"
launch=1
dry_run=0
uninstall=0
purge_settings=0
allow_unverified="${TOKDASH_COMPANION_ALLOW_UNVERIFIED:-0}"

api_url="https://api.github.com/repos/$REPO/releases?per_page=100"
download_base="https://github.com/$REPO/releases/download"
backend_health_url="$DEFAULT_SERVER/health"
curl_proto=(--proto '=https' --tlsv1.2)

# Test hooks. Honoured only when TOKDASH_COMPANION_INSTALLER_TESTING=1, so an ordinary
# environment variable can never redirect a real install or swap the trusted key.
if [[ "${TOKDASH_COMPANION_INSTALLER_TESTING:-0}" == "1" ]]; then
  echo "WARNING: installer test mode - download sources and trusted keys may be overridden." >&2
  api_url="${TOKDASH_COMPANION_API_URL:-$api_url}"
  download_base="${TOKDASH_COMPANION_DOWNLOAD_BASE:-$download_base}"
  backend_health_url="${TOKDASH_COMPANION_BACKEND_HEALTH_URL:-$backend_health_url}"
  if [[ -n "${TOKDASH_COMPANION_TEST_KEYS+set}" ]]; then
    TRUSTED_PUBLIC_KEYS="$TOKDASH_COMPANION_TEST_KEYS"
  fi
  curl_proto=()
fi

usage() {
  cat <<EOF
Tokdash Companion installer (macOS)

Usage: install.sh [options]

  --version X.Y.Z     Install this companion version (default: newest release)
  --dest DIR          Install into DIR (default: /Applications, or ~/Applications when
                      /Applications is not writable; an existing copy is upgraded in place)
  --server URL        Companion-only setup: connect to an existing Tokdash server at URL.
                      Applied only on first install; existing settings are never changed.
  --with-backend      Also set up a local Tokdash server with \`pipx install tokdash\` and
                      \`tokdash setup\` (skipped when one is already running)
  --no-launch         Do not open the companion after installing
  --allow-unverified  Install a release that has no update signature, checked only against
                      its SHA256SUMS. Weaker: a checksum from the same release cannot prove
                      who published it. Needed only for releases older than signing.
  --dry-run           Print what would happen and change nothing
  --uninstall         Remove the companion app (settings are kept)
  --purge-settings    With --uninstall, also delete the companion's settings and caches
  -h, --help          Show this help

Environment: TOKDASH_COMPANION_VERSION, TOKDASH_COMPANION_DEST, TOKDASH_COMPANION_SERVER,
TOKDASH_COMPANION_WITH_BACKEND=1, TOKDASH_COMPANION_ALLOW_UNVERIFIED=1.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) version="${2:?--version needs a value}"; shift 2 ;;
    --version=*) version="${1#*=}"; shift ;;
    --dest) dest="${2:?--dest needs a value}"; shift 2 ;;
    --dest=*) dest="${1#*=}"; shift ;;
    --server) server="${2:?--server needs a value}"; shift 2 ;;
    --server=*) server="${1#*=}"; shift ;;
    --with-backend) with_backend=1; shift ;;
    --no-launch) launch=0; shift ;;
    --allow-unverified) allow_unverified=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    --uninstall) uninstall=1; shift ;;
    --purge-settings) purge_settings=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
run() {
  # Print and (unless --dry-run) run one command.
  if [[ "$dry_run" == "1" ]]; then
    printf '  would run:'; printf ' %q' "$@"; printf '\n'
  else
    "$@"
  fi
}

settings_dir="$HOME/Library/Application Support/TokdashCompanion"
settings_file="$settings_dir/settings.json"
caches_dir="$HOME/Library/Caches/TokdashCompanion"

[[ "$(uname -s)" == "Darwin" ]] || die "Tokdash Companion runs on macOS and Windows. On Linux, use the dashboard (tokdash serve) or the terminal UI (tokdash tui). On Windows, use install.ps1."

version_re='^[0-9]+\.[0-9]+\.[0-9]+$'
if [[ -n "$version" && ! "$version" =~ $version_re ]]; then
  die "--version must look like 1.2.0, got '$version'"
fi
if [[ "$with_backend" == "1" && -n "$server" ]]; then
  die "--with-backend sets up a local server; --server points at an existing one. Pick one."
fi
if [[ -n "$server" ]]; then
  # The value is written into JSON verbatim, so keep it to a plain http(s) URL.
  server_re='^https?://[A-Za-z0-9._~:@%-]+(/[A-Za-z0-9._~%/+-]*)?$'
  [[ "$server" =~ $server_re ]] || die "--server must be a plain http:// or https:// URL, got '$server'"
  server="${server%/}"
fi

# Where an existing copy lives, if anywhere. An upgrade always happens in place.
existing=""
for candidate in ${dest:+"$dest/$APP_NAME"} "/Applications/$APP_NAME" "$HOME/Applications/$APP_NAME"; do
  if [[ -d "$candidate" ]]; then existing="$candidate"; break; fi
done

companion_running() { pgrep -x TokdashCompanion >/dev/null 2>&1; }

quit_companion() {
  companion_running || return 0
  say "Quitting the running companion..."
  run osascript -e "tell application id \"$BUNDLE_ID\" to quit" >/dev/null 2>&1 || true
  [[ "$dry_run" == "1" ]] && return 0
  for _ in $(seq 1 50); do
    companion_running || return 0
    sleep 0.2
  done
  die "the companion is still running; quit it from its menu and run the installer again"
}

# ---------------------------------------------------------------- uninstall
if [[ "$uninstall" == "1" ]]; then
  removed=0
  quit_companion
  for candidate in ${dest:+"$dest/$APP_NAME"} "/Applications/$APP_NAME" "$HOME/Applications/$APP_NAME"; do
    if [[ -d "$candidate" ]]; then
      say "Removing $candidate"
      run rm -rf "$candidate"
      removed=1
    fi
  done
  [[ "$removed" == "1" ]] || say "No TokdashCompanion.app found in /Applications or ~/Applications."
  if [[ "$purge_settings" == "1" ]]; then
    say "Removing settings and caches"
    run rm -rf "$settings_dir" "$caches_dir"
  else
    say "Settings kept in: $settings_dir (pass --purge-settings to remove them)"
  fi
  say "If Launch at login was on, also remove the entry in System Settings > General > Login Items."
  say "The Tokdash server, if installed, is untouched; remove it with: tokdash uninstall"
  exit 0
fi

# ---------------------------------------------------------------- preflight
macos_version="$(sw_vers -productVersion 2>/dev/null || echo 0)"
if [[ "${macos_version%%.*}" -lt "$MIN_MACOS_MAJOR" ]]; then
  die "Tokdash Companion needs macOS $MIN_MACOS_MAJOR or newer (this Mac runs $macos_version)."
fi
for tool in curl hdiutil ditto openssl plutil; do
  command -v "$tool" >/dev/null 2>&1 || die "required tool not found: $tool"
done

work="$(mktemp -d "${TMPDIR:-/tmp}/tokdash-companion-install.XXXXXX")"
mountpoint="$work/mnt"
mounted=0
staged=""
cleanup() {
  if [[ "$mounted" == "1" ]]; then hdiutil detach "$mountpoint" -quiet >/dev/null 2>&1 || hdiutil detach "$mountpoint" -force -quiet >/dev/null 2>&1 || true; fi
  if [[ -n "$staged" && -d "$staged" ]]; then rm -rf "$staged"; fi
  rm -rf "$work"
}
trap cleanup EXIT

# ${arr[@]+...}: bash 3.2 (macOS /bin/bash) treats an empty array as unset under set -u.
fetch() { curl -fsSL ${curl_proto[@]+"${curl_proto[@]}"} --retry 2 -o "$2" "$1"; }
# Escape dots for the grep patterns below.
re_escape() { printf '%s' "$1" | sed 's/\./\\./g'; }

say "Looking up Tokdash Companion releases..."
fetch "$api_url" "$work/releases.json" || die "could not reach the GitHub releases API ($api_url)"

if [[ -z "$version" ]]; then
  # Companion tags are companion-vX.Y.Z; Python releases (vX.Y.Z) share the repo and are
  # skipped. The unauthenticated API never lists drafts.
  version="$(grep -oE '"tag_name": *"companion-v[0-9]+\.[0-9]+\.[0-9]+"' "$work/releases.json" \
    | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | sort -t. -k1,1n -k2,2n -k3,3n | tail -n 1 || true)"
  [[ -n "$version" ]] || die "no companion release found"
fi
version_pattern="$(re_escape "$version")"
grep -qE "\"tag_name\": *\"companion-v$version_pattern\"" "$work/releases.json" \
  || die "companion release $version was not found"

# Strict asset name: Tokdash-Companion-<version>-macos-universal[-suffix].dmg.
asset="$(grep -oE "\"name\": *\"Tokdash-Companion-$version_pattern-macos-universal(-[a-z]+)*\\.dmg\"" "$work/releases.json" \
  | head -n 1 | sed -E 's/.*"(Tokdash[^"]+)"$/\1/' || true)"
[[ -n "$asset" ]] || die "release $version has no macOS DMG"
has_signature=0
if grep -qE "\"name\": *\"$(re_escape "$asset")\\.sig\"" "$work/releases.json"; then has_signature=1; fi

key_count=0
for key in $TRUSTED_PUBLIC_KEYS; do key_count=$((key_count + 1)); done

verify_mode="signature"
if [[ "$has_signature" != "1" || "$key_count" -eq 0 ]]; then
  if [[ "$allow_unverified" != "1" ]]; then
    if [[ "$key_count" -eq 0 ]]; then
      die "this installer carries no update-signing key yet, so it cannot verify a download. Use the DMG from https://github.com/$REPO/releases, or re-run with --allow-unverified to rely on SHA256SUMS alone."
    fi
    die "release $version has no update signature ($asset.sig). Install a newer release, or re-run with --allow-unverified to rely on SHA256SUMS alone."
  fi
  verify_mode="sha256sums"
fi

target_dir="$dest"
if [[ -z "$target_dir" ]]; then
  if [[ -n "$existing" ]]; then
    target_dir="$(dirname "$existing")"
  elif [[ -w /Applications ]]; then
    target_dir="/Applications"
  else
    target_dir="$HOME/Applications"
  fi
fi
target="$target_dir/$APP_NAME"

say "Tokdash Companion $version"
say "  asset:        $asset"
say "  verify with:  $([[ "$verify_mode" == "signature" ]] && echo "ECDSA P-256 signature ($asset.sig)" || echo "SHA256SUMS only (--allow-unverified)")"
say "  install to:   $target$([[ -d "$target" ]] && echo " (upgrade in place)")"
if [[ -f "$settings_file" ]]; then
  say "  settings:     kept ($settings_file)"
elif [[ -n "$server" ]]; then
  say "  settings:     new, server $server"
else
  say "  settings:     new, default server $DEFAULT_SERVER"
fi

if [[ "$dry_run" == "1" ]]; then
  say "Dry run: nothing downloaded or changed."
fi

# ---------------------------------------------------------------- download + verify
dmg="$work/$asset"
if [[ "$dry_run" != "1" ]]; then
  say "Downloading $asset..."
  fetch "$download_base/companion-v$version/$asset" "$dmg" || die "download failed"
  if [[ "$verify_mode" == "signature" ]]; then
    fetch "$download_base/companion-v$version/$asset.sig" "$dmg.sig" || die "signature download failed"
    verified=0
    for key in $TRUSTED_PUBLIC_KEYS; do
      { echo "-----BEGIN PUBLIC KEY-----"; printf '%s\n' "$key" | fold -w 64; echo "-----END PUBLIC KEY-----"; } > "$work/key.pem"
      if openssl dgst -sha256 -verify "$work/key.pem" -signature "$dmg.sig" "$dmg" >/dev/null 2>&1; then
        verified=1
        break
      fi
    done
    [[ "$verified" == "1" ]] || die "the signature on $asset did not verify; nothing was installed"
    say "Signature verified."
  else
    fetch "$download_base/companion-v$version/SHA256SUMS" "$work/SHA256SUMS" || die "SHA256SUMS download failed"
    expected="$(awk -v f="$asset" '{ name=$2; sub(/^\*/, "", name); if (name == f) print $1 }' "$work/SHA256SUMS")"
    actual="$(shasum -a 256 "$dmg" | awk '{print $1}')"
    [[ -n "$expected" && "$expected" == "$actual" ]] || die "$asset does not match SHA256SUMS; nothing was installed"
    say "WARNING: installed without a signature check; SHA256SUMS matched." >&2
  fi

  # ------------------------------------------------------------ stage
  mkdir -p "$mountpoint"
  hdiutil attach -nobrowse -readonly -noautoopen -mountpoint "$mountpoint" "$dmg" >/dev/null || die "could not open the DMG"
  mounted=1
  source_app="$mountpoint/$APP_NAME"
  [[ -d "$source_app" ]] || die "the DMG does not contain $APP_NAME"
  bundle_id="$(plutil -extract CFBundleIdentifier raw -o - "$source_app/Contents/Info.plist" 2>/dev/null || true)"
  bundle_version="$(plutil -extract CFBundleShortVersionString raw -o - "$source_app/Contents/Info.plist" 2>/dev/null || true)"
  [[ "$bundle_id" == "$BUNDLE_ID" ]] || die "unexpected bundle identifier '$bundle_id'"
  [[ "$bundle_version" == "$version" ]] || die "the DMG holds version '$bundle_version', expected $version"

  mkdir -p "$target_dir" || die "cannot create $target_dir"
  [[ -w "$target_dir" ]] || die "$target_dir is not writable; pass --dest with a folder you own"
  staged="$target_dir/.TokdashCompanion.app.installing"
  previous="$target_dir/.TokdashCompanion.app.previous"
  rm -rf "$staged" "$previous"
  ditto "$source_app" "$staged" || { rm -rf "$staged"; die "could not copy the app"; }
  hdiutil detach "$mountpoint" -quiet >/dev/null 2>&1 || true
  mounted=0

  # ------------------------------------------------------------ swap
  was_running=0
  if companion_running; then was_running=1; fi
  quit_companion
  if [[ -d "$target" ]]; then
    mv "$target" "$previous" || { rm -rf "$staged"; die "could not move the existing app aside; nothing changed"; }
  fi
  if ! mv "$staged" "$target"; then
    [[ -d "$previous" ]] && mv "$previous" "$target"
    rm -rf "$staged"
    die "could not put the new app in place; the previous copy was restored"
  fi
  rm -rf "$previous"
  say "Installed $target"

  # ------------------------------------------------------------ settings
  if [[ ! -f "$settings_file" && -n "$server" ]]; then
    host="$(printf '%s' "$server" | sed -E 's#^[a-z]+://([^/:]+).*#\1#')"
    case "$host" in
      localhost|127.0.0.1|::1) label="Local" ;;
      *[!0-9.]*) label="${host%%.*}" ;;
      *) label="$host" ;;
    esac
    mkdir -p "$settings_dir"
    printf '{"version":3,"servers":[{"id":"%s","label":"%s","baseUrl":"%s","enabled":true}]}\n' \
      "$(uuidgen)" "$label" "$server" > "$settings_file"
    say "Companion will connect to $server"
  elif [[ -f "$settings_file" && -n "$server" ]]; then
    say "Existing settings kept; add $server under Settings > Servers if it is not listed."
  fi
fi

# ---------------------------------------------------------------- backend (opt-in)
backend_note="not installed by this script (companion-only). The companion connects to ${server:-$DEFAULT_SERVER}."
if [[ "$with_backend" == "1" ]]; then
  if curl -fsS --max-time 3 "$backend_health_url" 2>/dev/null | grep -q '"tokdash"'; then
    backend_note="already running at $DEFAULT_SERVER; left as is. Update it with: tokdash update"
    say "Tokdash server already running; not touching it."
  else
    if command -v tokdash >/dev/null 2>&1; then
      say "Tokdash is installed but not answering; running tokdash setup."
      tokdash_bin="tokdash"
    else
      command -v pipx >/dev/null 2>&1 \
        || die "--with-backend needs pipx (brew install pipx && pipx ensurepath), then run this again. The companion itself is installed."
      run pipx install tokdash
      pipx_bin="$(pipx environment --value PIPX_BIN_DIR 2>/dev/null || echo "$HOME/.local/bin")"
      tokdash_bin="$pipx_bin/tokdash"
    fi
    if [[ -t 0 ]]; then
      run "$tokdash_bin" setup
    elif (: </dev/tty) 2>/dev/null; then
      # Piped through `curl | bash`, stdin is the script itself: give setup the terminal
      # so its questions reach the user.
      if [[ "$dry_run" == "1" ]]; then run "$tokdash_bin" setup; else "$tokdash_bin" setup </dev/tty; fi
    else
      # No terminal at all: setup's own non-interactive route (loopback-only defaults).
      run "$tokdash_bin" setup --auto
    fi
    backend_note="installed with pipx and configured by tokdash setup. Update it with: tokdash update"
  fi
fi

# ---------------------------------------------------------------- launch + report
if [[ "$dry_run" != "1" && "$launch" == "1" ]]; then
  open "$target" || say "Could not open $target; open it from Finder."
elif [[ "$dry_run" != "1" && "${was_running:-0}" == "1" ]]; then
  say "The companion was running before the upgrade; open it again from $target_dir."
fi

report_title="Installed components"
[[ "$dry_run" == "1" ]] && report_title="Planned components (dry run)"
cat <<EOF

$report_title
  Companion:  $target (version $version)
              updates: Settings > Updates > Install and restart, or re-run this installer
  Server:     $backend_note
  Settings:   $settings_file (kept across reinstalls and updates)

Launch:       open -a TokdashCompanion  (or from $target_dir)
Login item:   Settings > Launch at login (kept across reinstalls and updates)
Uninstall:    curl -fsSL $SCRIPT_URL | bash -s -- --uninstall
              (add --purge-settings to delete settings; the server is removed with: tokdash uninstall)
EOF
