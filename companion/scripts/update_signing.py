#!/usr/bin/env python3
"""Companion update-signing key plumbing, with no third-party dependencies.

`companion/update-signing/public-keys.pem` is the single source of truth for the ECDSA P-256
public keys a companion build trusts. The key list is compiled into four places, each between
`BEGIN UPDATE-SIGNING KEYS` / `END UPDATE-SIGNING KEYS` marker lines:

- the Windows app (SelfUpdate.cs),
- the macOS app (SelfUpdate.swift),
- the shell installer (install.sh),
- the PowerShell installer (install.ps1).

Commands:

    add <public-key.pem>   prepend the key(s) in that file to public-keys.pem, then sync
    sync                   rewrite every embedded copy from public-keys.pem
    check                  fail unless every embedded copy matches public-keys.pem
    keys                   print the trusted keys (base64 SubjectPublicKeyInfo), one per line
    contains <base64>      exit 0 when that key is trusted (the release signer uses this)

Nothing here ever reads or writes a private key.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPANION = REPO_ROOT / "companion"
KEYS_FILE = COMPANION / "update-signing" / "public-keys.pem"

BEGIN_MARKER = "BEGIN UPDATE-SIGNING KEYS"
END_MARKER = "END UPDATE-SIGNING KEYS"

# DER prefix of a P-256 SubjectPublicKeyInfo with an uncompressed point:
# SEQUENCE { SEQUENCE { id-ecPublicKey, prime256v1 }, BIT STRING 04 || X || Y }.
P256_SPKI_PREFIX = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d03010703420004")
P256_SPKI_LENGTH = len(P256_SPKI_PREFIX) + 64

PEM_BLOCK = re.compile(
    r"-----BEGIN PUBLIC KEY-----\s*(.*?)\s*-----END PUBLIC KEY-----", re.DOTALL
)
EMBEDDED_KEY = re.compile(r"[A-Za-z0-9+/]{100,}={0,2}")


class KeyError_(ValueError):
    """A key that is not a P-256 SubjectPublicKeyInfo."""


def normalize_key(text: str) -> str:
    """Return the canonical base64 of a P-256 SPKI, or raise."""
    compact = re.sub(r"\s+", "", text)
    try:
        der = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise KeyError_(f"not base64: {exc}") from exc
    if len(der) != P256_SPKI_LENGTH or not der.startswith(P256_SPKI_PREFIX):
        raise KeyError_(
            "not an ECDSA P-256 public key (expected a 91-byte SubjectPublicKeyInfo "
            "on prime256v1 with an uncompressed point)"
        )
    return base64.b64encode(der).decode("ascii")


def parse_pem_keys(text: str) -> list[str]:
    keys = [normalize_key(body) for body in PEM_BLOCK.findall(text)]
    if len(set(keys)) != len(keys):
        raise KeyError_("the same key is listed twice")
    return keys


def trusted_keys(path: Path | None = None) -> list[str]:
    return parse_pem_keys((path or KEYS_FILE).read_text(encoding="utf-8"))


def _windows(keys: list[str], indent: str) -> list[str]:
    lines = [f"{indent}public static readonly string[] TrustedPublicKeys =", f"{indent}["]
    lines += [f'{indent}    "{key}",' for key in keys]
    lines.append(f"{indent}];")
    return lines


def _swift(keys: list[str], indent: str) -> list[str]:
    lines = [f"{indent}static let trustedPublicKeys: [String] = ["]
    lines += [f'{indent}    "{key}",' for key in keys]
    lines.append(f"{indent}]")
    return lines


def _shell(keys: list[str], indent: str) -> list[str]:
    # A newline-separated string rather than an array: macOS still ships bash 3.2, where an
    # empty array trips `set -u`.
    return [f'{indent}TRUSTED_PUBLIC_KEYS="'] + [f"{indent}{key}" for key in keys] + [f'{indent}"']


def _powershell(keys: list[str], indent: str) -> list[str]:
    lines = [f"{indent}$TrustedPublicKeys = @("]
    lines += [f"{indent}    '{key}'" for key in keys]
    lines.append(f"{indent})")
    return lines


EMBEDS = {
    COMPANION / "windows" / "TokdashCompanion" / "SelfUpdate.cs": _windows,
    COMPANION / "macos" / "TokdashCompanion" / "SelfUpdate.swift": _swift,
    COMPANION / "install" / "install.sh": _shell,
    COMPANION / "install" / "install.ps1": _powershell,
}


def _region(lines: list[str], path: Path) -> tuple[int, int]:
    begins = [i for i, line in enumerate(lines) if BEGIN_MARKER in line]
    ends = [i for i, line in enumerate(lines) if END_MARKER in line]
    if len(begins) != 1 or len(ends) != 1 or ends[0] <= begins[0]:
        raise SystemExit(f"{path}: expected exactly one {BEGIN_MARKER} ... {END_MARKER} region")
    return begins[0], ends[0]


def embedded_keys(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    start, end = _region(lines, path)
    found: list[str] = []
    for line in lines[start + 1 : end]:
        for match in EMBEDDED_KEY.findall(line):
            found.append(normalize_key(match))
    return found


def render(path: Path, keys: list[str]) -> str:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    start, end = _region(lines, path)
    indent = re.match(r"\s*", lines[start]).group(0)
    body = EMBEDS[path](keys, indent)
    out = lines[: start + 1] + body + lines[end:]
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def sync(keys: list[str] | None = None) -> list[Path]:
    keys = trusted_keys() if keys is None else keys
    changed = []
    for path in EMBEDS:
        new = render(path, keys)
        if new != path.read_text(encoding="utf-8"):
            path.write_text(new, encoding="utf-8")
            changed.append(path)
    return changed


def check() -> list[str]:
    """Return a list of problems; empty means every copy matches the source of truth."""
    problems: list[str] = []
    try:
        keys = trusted_keys()
    except KeyError_ as exc:
        return [f"{KEYS_FILE.relative_to(REPO_ROOT)}: {exc}"]
    for path in EMBEDS:
        rel = path.relative_to(REPO_ROOT)
        try:
            found = embedded_keys(path)
        except KeyError_ as exc:
            problems.append(f"{rel}: {exc}")
            continue
        if found != keys:
            problems.append(
                f"{rel}: embedded update-signing keys do not match "
                f"{KEYS_FILE.relative_to(REPO_ROOT)}; run "
                "`python3 companion/scripts/update_signing.py sync`"
            )
        elif render(path, keys) != path.read_text(encoding="utf-8"):
            problems.append(f"{rel}: key region is not in generated form; run sync")
    return problems


def add(pem_path: Path) -> list[str]:
    new_keys = parse_pem_keys(pem_path.read_text(encoding="utf-8"))
    if not new_keys:
        raise KeyError_(f"{pem_path}: no '-----BEGIN PUBLIC KEY-----' block found")
    text = KEYS_FILE.read_text(encoding="utf-8")
    existing = parse_pem_keys(text)
    fresh = [key for key in new_keys if key not in existing]
    if not fresh:
        return existing
    blocks = "".join(
        "-----BEGIN PUBLIC KEY-----\n"
        + "\n".join(key[i : i + 64] for i in range(0, len(key), 64))
        + "\n-----END PUBLIC KEY-----\n"
        for key in fresh
    )
    match = PEM_BLOCK.search(text)
    if match:
        # Newest first: the first block is the current signing key.
        text = text[: match.start()] + blocks + text[match.start() :]
    else:
        text = text.rstrip("\n") + "\n\n" + blocks
    KEYS_FILE.write_text(text, encoding="utf-8")
    keys = trusted_keys()
    sync(keys)
    return keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    add_p = sub.add_parser("add")
    add_p.add_argument("pem", type=Path)
    sub.add_parser("sync")
    sub.add_parser("check")
    sub.add_parser("keys")
    contains_p = sub.add_parser("contains")
    contains_p.add_argument("key")
    args = parser.parse_args(argv)

    try:
        if args.command == "add":
            keys = add(args.pem)
            print(f"{len(keys)} trusted update-signing key(s); embedded copies synced.")
            return 0
        if args.command == "sync":
            for path in sync():
                print(f"updated {path.relative_to(REPO_ROOT)}")
            return 0
        if args.command == "check":
            problems = check()
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1 if problems else 0
        if args.command == "keys":
            for key in trusted_keys():
                print(key)
            return 0
        if args.command == "contains":
            return 0 if normalize_key(args.key) in trusted_keys() else 1
    except KeyError_ as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
