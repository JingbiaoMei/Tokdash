#!/usr/bin/env bash
# Sign companion release assets for the in-app updater and the one-line installers.
#
# Usage: COMPANION_UPDATE_SIGNING_KEY="$(cat key.pem)" sign_update_assets.sh <asset>...
#
# For every asset, writes <asset>.sig: an ECDSA P-256 / SHA-256 signature over the whole
# file, DER-encoded (what `openssl dgst -sha256 -sign` emits). Each signature is verified
# again before the script exits, against the public half derived from the key, after
# checking that public half is one the apps actually trust
# (companion/update-signing/public-keys.pem).
#
# Provisioning states:
#   no committed key, no secret  -> warn and sign nothing (updater stays link-only)
#   committed key,    no secret  -> fail: a build that trusts a key must ship signatures
#   no committed key, secret set -> fail: nothing would trust the signatures
#
# The private key only ever lives in a mode-0600 temp file that is removed on exit.
set -euo pipefail

repo_root="${COMPANION_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
helper="$repo_root/companion/scripts/update_signing.py"
python="${PYTHON:-python3}"

if [[ $# -eq 0 ]]; then
  echo "usage: $0 <asset>..." >&2
  exit 2
fi
for asset in "$@"; do
  if [[ ! -f "$asset" ]]; then
    echo "no such asset: $asset" >&2
    exit 2
  fi
done

trusted="$("$python" "$helper" keys)"
key_material="${COMPANION_UPDATE_SIGNING_KEY:-}"

if [[ -z "$key_material" ]]; then
  if [[ -n "$trusted" ]]; then
    echo "::error::companion/update-signing/public-keys.pem lists a trusted key but the COMPANION_UPDATE_SIGNING_KEY secret is not available to this job. Builds that trust a key must ship signatures; add the secret to the companion-release-publish environment." >&2
    exit 1
  fi
  echo "::warning::Update signing is not provisioned (no committed public key, no secret). Publishing without .sig files; the in-app updater keeps opening the release page." >&2
  exit 0
fi
if [[ -z "$trusted" ]]; then
  echo "::error::COMPANION_UPDATE_SIGNING_KEY is set but companion/update-signing/public-keys.pem trusts no key. Commit the public key first (python3 companion/scripts/update_signing.py add <pub.pem>)." >&2
  exit 1
fi

work="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/tokdash-sign.XXXXXX")"
trap 'rm -rf "$work"' EXIT
umask 077
printf '%s\n' "$key_material" > "$work/key.pem"
unset key_material

if ! openssl pkey -in "$work/key.pem" -pubout -out "$work/pub.pem" 2>/dev/null; then
  echo "::error::COMPANION_UPDATE_SIGNING_KEY is not a readable PEM private key." >&2
  exit 1
fi
derived="$(grep -v -- '-----' "$work/pub.pem" | tr -d '\n\r')"
if ! "$python" "$helper" contains "$derived"; then
  echo "::error::The signing key's public half is not in companion/update-signing/public-keys.pem (or is not ECDSA P-256). Released builds would reject these signatures." >&2
  exit 1
fi

for asset in "$@"; do
  rm -f "$asset.sig"
  openssl dgst -sha256 -sign "$work/key.pem" -out "$asset.sig" "$asset"
  if ! openssl dgst -sha256 -verify "$work/pub.pem" -signature "$asset.sig" "$asset" >/dev/null; then
    echo "::error::Signature for $(basename "$asset") did not verify." >&2
    exit 1
  fi
  echo "signed $(basename "$asset") -> $(basename "$asset").sig"
done
