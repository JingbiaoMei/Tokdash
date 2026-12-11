"""Companion self-update and one-line installer contracts.

Covers the update-signing key plumbing (companion/scripts/update_signing.py), the release
signer (sign_update_assets.sh), the release workflow wiring, and both installers driven
end to end against a local fake release server, a temp HOME/LOCALAPPDATA, and stubbed
system tools. Nothing here touches the real system: every install lands in tmp_path,
macOS-only tools (hdiutil, ditto, plutil, ...) are stubs, and keys are generated per test
with openssl and thrown away.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPANION = REPO_ROOT / "companion"
INSTALL_SH = COMPANION / "install" / "install.sh"
INSTALL_PS1 = COMPANION / "install" / "install.ps1"
SIGNER = COMPANION / "scripts" / "sign_update_assets.sh"
HELPER = COMPANION / "scripts" / "update_signing.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "companion-release.yml"

OPENSSL = shutil.which("openssl")
BASH = "/bin/bash" if sys.platform == "darwin" and Path("/bin/bash").exists() else shutil.which("bash")
PWSH = shutil.which("pwsh")

needs_openssl = pytest.mark.skipif(OPENSSL is None, reason="openssl CLI not available")
needs_posix_shell = pytest.mark.skipif(
    sys.platform == "win32" or BASH is None, reason="the macOS installer needs a POSIX bash"
)

# Never collide with the live service or the ports reserved for local browser checks.
FORBIDDEN_PORTS = {55423, *range(55490, 55500)}


def _load_helper():
    spec = importlib.util.spec_from_file_location("update_signing_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# ----------------------------------------------------------------------------- keys


def _openssl(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([OPENSSL, *args], check=True, capture_output=True, cwd=cwd)


@pytest.fixture
def keypair(tmp_path: Path) -> dict:
    """A throwaway P-256 key pair (TEST ONLY, deleted with tmp_path)."""
    if OPENSSL is None:
        pytest.skip("openssl CLI not available")
    key = tmp_path / "test-only.key.pem"
    pub = tmp_path / "test-only.pub.pem"
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key))
    _openssl("ec", "-in", str(key), "-pubout", "-out", str(pub))
    b64 = "".join(line for line in pub.read_text(encoding="utf-8").splitlines() if "-----" not in line)
    return {"key": key, "pub": pub, "b64": b64}


def _sign(key: Path, path: Path) -> Path:
    sig = path.with_name(path.name + ".sig")
    _openssl("dgst", "-sha256", "-sign", str(key), "-out", str(sig), str(path))
    return sig


# ----------------------------------------------------------------------------- helper


def test_committed_key_copies_are_consistent_and_the_vector_is_not_trusted():
    helper = _load_helper()
    assert helper.check() == []
    vector = json.loads((COMPANION / "update-signing" / "test-vector.json").read_text(encoding="utf-8"))
    assert helper.normalize_key(vector["public_key_spki_b64"]) not in helper.trusted_keys()
    # Every embedded region exists exactly once and holds only valid P-256 keys.
    for path in helper.EMBEDS:
        assert all(helper.normalize_key(k) for k in helper.embedded_keys(path))


@needs_openssl
def test_vector_is_a_real_openssl_signature(tmp_path: Path):
    """The fixture the Swift and C# suites verify must be exactly what openssl emits."""
    vector = json.loads((COMPANION / "update-signing" / "test-vector.json").read_text(encoding="utf-8"))
    message = tmp_path / "message.bin"
    message.write_bytes(base64.b64decode(vector["message_b64"]))
    sig = tmp_path / "message.sig"
    sig.write_bytes(base64.b64decode(vector["signature_der_b64"]))
    key = vector["public_key_spki_b64"]
    pem = tmp_path / "pub.pem"
    pem.write_text(
        "-----BEGIN PUBLIC KEY-----\n"
        + "\n".join(key[i : i + 64] for i in range(0, len(key), 64))
        + "\n-----END PUBLIC KEY-----\n",
        encoding="utf-8",
    )
    _openssl("dgst", "-sha256", "-verify", str(pem), "-signature", str(sig), str(message))


@pytest.fixture
def helper_sandbox(tmp_path: Path, monkeypatch):
    """update_signing pointed at copies of the four embed targets and the key file."""
    helper = _load_helper()
    root = tmp_path / "repo"
    targets = {}
    for path, renderer in helper.EMBEDS.items():
        copy = root / path.relative_to(REPO_ROOT)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, copy)
        targets[copy] = renderer
    keys_file = root / helper.KEYS_FILE.relative_to(REPO_ROOT)
    keys_file.parent.mkdir(parents=True, exist_ok=True)
    # Start from the committed explanatory text but no trusted key, so the tests below
    # see a first provisioning whether or not the checkout already commits a real key.
    keys_file.write_text(
        helper.PEM_BLOCK.sub("", helper.KEYS_FILE.read_text(encoding="utf-8")).rstrip("\n") + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(helper, "REPO_ROOT", root)
    monkeypatch.setattr(helper, "KEYS_FILE", keys_file)
    monkeypatch.setattr(helper, "EMBEDS", targets)
    helper.sync([])
    return helper


def test_add_embeds_the_key_everywhere_and_check_catches_drift(helper_sandbox, keypair):
    helper = helper_sandbox
    title = helper.KEYS_FILE.read_text(encoding="utf-8").splitlines()[0]
    keys = helper.add(keypair["pub"])
    assert keys == [keypair["b64"]]
    assert helper.check() == []
    for path in helper.EMBEDS:
        assert helper.embedded_keys(path) == [keypair["b64"]]
        assert keypair["b64"] in path.read_text(encoding="utf-8")
    # Adding the same key again is a no-op; the explanatory text survives.
    assert helper.add(keypair["pub"]) == [keypair["b64"]]
    assert title in helper.KEYS_FILE.read_text(encoding="utf-8")

    # Hand-editing one copy is caught.
    cs = next(p for p in helper.EMBEDS if p.suffix == ".cs")
    cs.write_text(cs.read_text(encoding="utf-8").replace(keypair["b64"], ""), encoding="utf-8")
    assert any("SelfUpdate.cs" in problem for problem in helper.check())
    helper.sync()
    assert helper.check() == []


def test_rendered_installer_regions_stay_valid_shell(helper_sandbox, keypair):
    helper = helper_sandbox
    helper.add(keypair["pub"])
    sh = next(p for p in helper.EMBEDS if p.suffix == ".sh")
    if BASH is not None and sys.platform != "win32":
        subprocess.run([BASH, "-n", str(sh)], check=True)
    ps1 = next(p for p in helper.EMBEDS if p.suffix == ".ps1")
    assert f"    '{keypair['b64']}'" in ps1.read_text(encoding="utf-8")


@needs_openssl
def test_non_p256_keys_are_rejected(helper_sandbox, tmp_path: Path):
    helper = helper_sandbox
    key = tmp_path / "p384.key.pem"
    pub = tmp_path / "p384.pub.pem"
    _openssl("ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", str(key))
    _openssl("ec", "-in", str(key), "-pubout", "-out", str(pub))
    with pytest.raises(helper.KeyError_):
        helper.add(pub)
    assert helper.trusted_keys() == []


# ----------------------------------------------------------------------------- signer


def _signer_tree(tmp_path: Path, trusted_pub: Path | None) -> Path:
    root = tmp_path / "signer-repo"
    (root / "companion" / "scripts").mkdir(parents=True)
    (root / "companion" / "update-signing").mkdir(parents=True)
    shutil.copy2(HELPER, root / "companion" / "scripts" / "update_signing.py")
    shutil.copy2(SIGNER, root / "companion" / "scripts" / "sign_update_assets.sh")
    text = "no key\n"
    if trusted_pub is not None:
        text += trusted_pub.read_text(encoding="utf-8")
    (root / "companion" / "update-signing" / "public-keys.pem").write_text(text, encoding="utf-8")
    return root


def _run_signer(root: Path, assets: list[Path], secret: str | None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "COMPANION_UPDATE_SIGNING_KEY"}
    env["PYTHON"] = sys.executable
    if secret is not None:
        env["COMPANION_UPDATE_SIGNING_KEY"] = secret
    return subprocess.run(
        [BASH, str(root / "companion" / "scripts" / "sign_update_assets.sh"), *map(str, assets)],
        env=env,
        capture_output=True,
        text=True,
    )


def _assets(tmp_path: Path) -> list[Path]:
    dist = tmp_path / "dist"
    dist.mkdir()
    dmg = dist / "Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg"
    zip_ = dist / "Tokdash-Companion-1.2.0-windows-x64-unsigned.zip"
    dmg.write_bytes(os.urandom(4096))
    zip_.write_bytes(os.urandom(4096))
    return [dmg, zip_]


@needs_posix_shell
@needs_openssl
def test_signer_signs_and_verifies_with_the_committed_key(tmp_path: Path, keypair):
    root = _signer_tree(tmp_path, keypair["pub"])
    assets = _assets(tmp_path)
    result = _run_signer(root, assets, keypair["key"].read_text(encoding="utf-8"))
    assert result.returncode == 0, result.stderr
    for asset in assets:
        sig = asset.with_name(asset.name + ".sig")
        assert 8 <= sig.stat().st_size <= 72
        _openssl("dgst", "-sha256", "-verify", str(keypair["pub"]), "-signature", str(sig), str(asset))
    assert "BEGIN" not in result.stdout + result.stderr, "the key must never be echoed"


@needs_posix_shell
@needs_openssl
def test_signer_provisioning_states(tmp_path: Path, keypair):
    assets = _assets(tmp_path)
    # Not provisioned at all: warn, sign nothing, succeed.
    unprovisioned = _signer_tree(tmp_path / "a", None)
    result = _run_signer(unprovisioned, assets, None)
    assert result.returncode == 0
    assert "not provisioned" in result.stderr
    assert not list(assets[0].parent.glob("*.sig"))
    # A committed key without the secret must fail the release.
    committed = _signer_tree(tmp_path / "b", keypair["pub"])
    assert _run_signer(committed, assets, None).returncode == 1
    # A secret with nothing trusting it must fail too.
    assert _run_signer(unprovisioned, assets, keypair["key"].read_text(encoding="utf-8")).returncode == 1
    # A secret that does not match the committed key must fail before signing.
    other = tmp_path / "other.key.pem"
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(other))
    mismatch = _run_signer(committed, assets, other.read_text(encoding="utf-8"))
    assert mismatch.returncode == 1
    assert "not in companion/update-signing/public-keys.pem" in mismatch.stderr
    assert not list(assets[0].parent.glob("*.sig"))


# ----------------------------------------------------------------------------- workflow


def test_release_workflow_signs_only_in_the_protected_publish_job():
    import yaml

    text = WORKFLOW.read_text(encoding="utf-8")
    jobs = yaml.safe_load(text)["jobs"]
    holders = [name for name, job in jobs.items() if "COMPANION_UPDATE_SIGNING_KEY" in json.dumps(job)]
    assert holders == ["publish"], "only the environment-protected publish job may see the key"
    assert jobs["publish"]["environment"] == "companion-release-publish"
    steps = jobs["publish"]["steps"]
    names = [step.get("name", "") for step in steps]
    sign = names.index("Sign update assets")
    assert names.index("Download final release assets") < sign < names.index("Generate and upload SHA256SUMS and signatures")
    assert sign < names.index("Publish GitHub release"), "signatures must exist before the release goes public"
    assert "secrets.COMPANION_UPDATE_SIGNING_KEY" in json.dumps(steps[sign])
    upload = steps[names.index("Generate and upload SHA256SUMS and signatures")]["run"]
    assert 'gh release upload "$GITHUB_REF_NAME" SHA256SUMS "${signatures[@]}"' in upload
    checkout = steps[0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False


# ----------------------------------------------------------------------------- fake release server


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    requests: list[str]

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        self.server.requests.append(self.path)  # type: ignore[attr-defined]


@contextlib.contextmanager
def _serve(directory: Path):
    handler = functools.partial(_QuietHandler, directory=str(directory))
    for _ in range(50):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        if server.server_address[1] not in FORBIDDEN_PORTS:
            break
        server.server_close()
    else:  # pragma: no cover - the OS would have to hand out reserved ports 50 times
        raise RuntimeError("no usable port")
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _write_release(root: Path, version: str, asset_name: str, payload: bytes, key: Path | None, base: str) -> None:
    """Publish (or re-publish) one release under root: download tree + releases.json.

    Like GitHub, the list keeps every earlier release; re-publishing a tag replaces it.
    """
    tag = f"companion-v{version}"
    folder = root / "download" / tag
    folder.mkdir(parents=True, exist_ok=True)
    asset = folder / asset_name
    asset.write_bytes(payload)
    assets = [{"name": asset_name, "size": len(payload), "browser_download_url": f"{base}/download/{tag}/{asset_name}"}]
    if key is not None:
        _sign(key, asset)
        assets.append({"name": asset_name + ".sig", "size": 71})
    digest = hashlib.sha256(payload).hexdigest()
    (folder / "SHA256SUMS").write_text(f"{digest} *{asset_name}\n", encoding="utf-8")
    assets.append({"name": "SHA256SUMS", "size": 100})
    listing = root / "releases.json"
    if listing.exists():
        releases = [r for r in json.loads(listing.read_text(encoding="utf-8")) if r["tag_name"] != tag]
    else:
        releases = [
            {"tag_name": "v9.9.9", "draft": False, "assets": []},  # the Python package's line
            {"tag_name": "companion-v0.9.0", "draft": False, "assets": []},
        ]
    releases.insert(0, {"tag_name": tag, "draft": False, "prerelease": False, "assets": assets})
    listing.write_text(json.dumps(releases, indent=2), encoding="utf-8")


# ----------------------------------------------------------------------------- macOS installer

STUBS = {
    "uname": '#!/bin/sh\nif [ "$1" = "-s" ]; then echo Darwin; else echo Darwin; fi\n',
    "sw_vers": "#!/bin/sh\necho 14.5\n",
    # "hdiutil attach ... -mountpoint M IMAGE": the fake DMG is a tarball of the volume.
    "hdiutil": (
        "#!/bin/sh\n"
        'echo "hdiutil $*" >> "$STUB_LOG"\n'
        'if [ "$1" = attach ]; then\n'
        '  while [ $# -gt 1 ]; do if [ "$1" = -mountpoint ]; then mp="$2"; fi; shift; done\n'
        '  mkdir -p "$mp" && tar -xzf "$1" -C "$mp"\n'
        "fi\n"
    ),
    "ditto": '#!/bin/sh\ncp -R "$1" "$2"\n',
    # "plutil -extract KEY raw -o - FILE" against the fixture's one-line-per-key plist.
    "plutil": (
        "#!/bin/sh\n"
        'key="$2"; file="$6"\n'
        'sed -n "s#.*<key>$key</key><string>\\(.*\\)</string>.*#\\1#p" "$file"\n'
    ),
    "pgrep": "#!/bin/sh\nexit 1\n",
    "osascript": '#!/bin/sh\necho "osascript $*" >> "$STUB_LOG"\n',
    "open": '#!/bin/sh\necho "open $*" >> "$STUB_LOG"\n',
    "uuidgen": "#!/bin/sh\necho 11111111-2222-3333-4444-555555555555\n",
    "shasum": (
        "#!/bin/sh\nshift 2\n"
        'if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else /usr/bin/shasum -a 256 "$@"; fi\n'
    ),
}


def _fake_dmg(version: str, bundle_id: str = "com.tokdash.companion") -> bytes:
    plist = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>\n'
        f"<key>CFBundleIdentifier</key><string>{bundle_id}</string>\n"
        f"<key>CFBundleShortVersionString</key><string>{version}</string>\n"
        "</dict></plist>\n"
    ).encode()
    import io

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        def add(name: str, data: bytes, mode: int = 0o644):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))
        add("TokdashCompanion.app/Contents/Info.plist", plist)
        add("TokdashCompanion.app/Contents/MacOS/TokdashCompanion", b"#!/bin/sh\n", 0o755)
        add("TokdashCompanion.app/Contents/Resources/version.txt", version.encode())
    return buffer.getvalue()


@pytest.fixture
def mac_env(tmp_path: Path):
    """Temp HOME, stub tool dir first on PATH, and the installer test-mode switches."""
    home = tmp_path / "home"
    home.mkdir()
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in STUBS.items():
        path = stubs / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    log = tmp_path / "stub.log"
    log.write_text("", encoding="utf-8")
    # Only the stubs, openssl, and the base system on PATH: a real `tokdash` or `pipx` from a
    # developer's environment must never be reachable from these runs.
    tools = tmp_path / "tools"
    tools.mkdir()
    if OPENSSL is not None:
        (tools / "openssl").symlink_to(OPENSSL)
    env = {
        "HOME": str(home),
        "PATH": f"{stubs}{os.pathsep}{tools}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "TMPDIR": str(tmp_path / "tmp"),
        "STUB_LOG": str(log),
        "TOKDASH_COMPANION_INSTALLER_TESTING": "1",
        "TOKDASH_COMPANION_BACKEND_HEALTH_URL": "http://127.0.0.1:9/health",
        "LANG": "C",
    }
    (tmp_path / "tmp").mkdir()
    return {"env": env, "home": home, "stubs": stubs, "log": log, "dest": tmp_path / "Apps", "root": tmp_path}


def _run_sh(mac_env: dict, *args: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(mac_env["env"], **(extra_env or {}))
    return subprocess.run(
        [BASH, str(INSTALL_SH), "--dest", str(mac_env["dest"]), *args],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        start_new_session=True,  # no controlling terminal: /dev/tty is unavailable, as in CI
        timeout=120,
    )


def _settings(home: Path) -> Path:
    return home / "Library" / "Application Support" / "TokdashCompanion" / "settings.json"


@needs_posix_shell
@needs_openssl
def test_mac_installer_fresh_install_upgrade_and_uninstall(tmp_path: Path, mac_env: dict, keypair):
    site = tmp_path / "site"
    with _serve(site) as (server, base):
        env = {
            "TOKDASH_COMPANION_API_URL": f"{base}/releases.json",
            "TOKDASH_COMPANION_DOWNLOAD_BASE": f"{base}/download",
            "TOKDASH_COMPANION_TEST_KEYS": keypair["b64"],
        }
        _write_release(site, "1.2.0", "Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg", _fake_dmg("1.2.0"), keypair["key"], base)

        first = _run_sh(mac_env, "--server", "https://box.tail1234.ts.net/", "--no-launch", extra_env=env)
        assert first.returncode == 0, first.stdout + first.stderr
        app = mac_env["dest"] / "TokdashCompanion.app"
        assert (app / "Contents" / "Resources" / "version.txt").read_text(encoding="utf-8") == "1.2.0"
        settings = json.loads(_settings(mac_env["home"]).read_text(encoding="utf-8"))
        assert settings["servers"][0]["baseUrl"] == "https://box.tail1234.ts.net"
        assert settings["servers"][0]["label"] == "box"
        assert settings["servers"][0]["enabled"] is True
        assert "Signature verified." in first.stdout
        assert "Installed components" in first.stdout and "--uninstall" in first.stdout
        assert not _backend_calls(mac_env), "companion-only mode never runs pipx or tokdash"

        # Upgrade: settings are byte-identical afterwards, a new --server is not applied,
        # and the staged swap leaves nothing behind.
        _settings(mac_env["home"]).write_text(_settings(mac_env["home"]).read_text(encoding="utf-8") + "\n", encoding="utf-8")
        before = _settings(mac_env["home"]).read_bytes()
        _write_release(site, "1.3.0", "Tokdash-Companion-1.3.0-macos-universal-unsigned.dmg", _fake_dmg("1.3.0"), keypair["key"], base)
        second = _run_sh(mac_env, "--server", "https://elsewhere.example", "--no-launch", extra_env=env)
        assert second.returncode == 0, second.stdout + second.stderr
        assert (app / "Contents" / "Resources" / "version.txt").read_text(encoding="utf-8") == "1.3.0"
        assert "(upgrade in place)" in second.stdout
        assert _settings(mac_env["home"]).read_bytes() == before
        assert "Existing settings kept" in second.stdout
        assert sorted(p.name for p in mac_env["dest"].iterdir()) == ["TokdashCompanion.app"]
        assert any("hdiutil detach" in line for line in mac_env["log"].read_text(encoding="utf-8").splitlines())

        # Uninstall keeps settings unless asked.
        gone = _run_sh(mac_env, "--uninstall", extra_env=env)
        assert gone.returncode == 0, gone.stderr
        assert not app.exists()
        assert _settings(mac_env["home"]).exists()
        purge = _run_sh(mac_env, "--uninstall", "--purge-settings", extra_env=env)
        assert purge.returncode == 0
        assert not _settings(mac_env["home"]).exists()


@needs_posix_shell
@needs_openssl
def test_mac_installer_refuses_bad_or_missing_signatures(tmp_path: Path, mac_env: dict, keypair):
    site = tmp_path / "site"
    attacker = tmp_path / "attacker.key.pem"
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(attacker))
    with _serve(site) as (server, base):
        env = {
            "TOKDASH_COMPANION_API_URL": f"{base}/releases.json",
            "TOKDASH_COMPANION_DOWNLOAD_BASE": f"{base}/download",
            "TOKDASH_COMPANION_TEST_KEYS": keypair["b64"],
        }
        # An existing install that must survive every refusal below.
        existing = mac_env["dest"] / "TokdashCompanion.app"
        (existing / "Contents").mkdir(parents=True)
        (existing / "Contents" / "marker").write_text("original", encoding="utf-8")

        name = "Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg"
        _write_release(site, "1.2.0", name, _fake_dmg("1.2.0"), attacker, base)
        bad = _run_sh(mac_env, "--no-launch", extra_env=env)
        assert bad.returncode != 0
        assert "did not verify" in bad.stderr

        # Correctly signed, but the DMG holds a different version than the release says.
        _write_release(site, "1.2.0", name, _fake_dmg("1.1.0"), keypair["key"], base)
        mismatch = _run_sh(mac_env, "--no-launch", extra_env=env)
        assert mismatch.returncode != 0
        assert "expected 1.2.0" in mismatch.stderr

        # Wrong bundle identifier.
        _write_release(site, "1.2.0", name, _fake_dmg("1.2.0", "com.example.evil"), keypair["key"], base)
        assert _run_sh(mac_env, "--no-launch", extra_env=env).returncode != 0

        # No signature published: refused without --allow-unverified.
        _write_release(site, "1.2.0", name, _fake_dmg("1.2.0"), None, base)
        unsigned = _run_sh(mac_env, "--no-launch", extra_env=env)
        assert unsigned.returncode != 0
        assert "--allow-unverified" in unsigned.stderr

        # No key compiled in: refused without --allow-unverified.
        _write_release(site, "1.2.0", name, _fake_dmg("1.2.0"), keypair["key"], base)
        nokey = _run_sh(mac_env, "--no-launch", extra_env=dict(env, TOKDASH_COMPANION_TEST_KEYS=""))
        assert nokey.returncode != 0
        assert "no update-signing key" in nokey.stderr

        assert (existing / "Contents" / "marker").read_text(encoding="utf-8") == "original"
        assert sorted(p.name for p in mac_env["dest"].iterdir()) == ["TokdashCompanion.app"]

        # --allow-unverified still insists on a matching SHA256SUMS.
        _write_release(site, "1.2.0", name, _fake_dmg("1.2.0"), None, base)
        weak = _run_sh(mac_env, "--no-launch", "--allow-unverified", extra_env=env)
        assert weak.returncode == 0, weak.stderr
        assert "without a signature check" in weak.stderr
        (site / "download" / "companion-v1.2.0" / "SHA256SUMS").write_text("0" * 64 + f" *{name}\n", encoding="utf-8")
        corrupt = _run_sh(mac_env, "--no-launch", "--allow-unverified", extra_env=env)
        assert corrupt.returncode != 0
        assert "does not match SHA256SUMS" in corrupt.stderr


@needs_posix_shell
@needs_openssl
def test_mac_installer_dry_run_changes_nothing(tmp_path: Path, mac_env: dict, keypair):
    _require_no_system_tokdash()
    _backend_stubs(mac_env, with_tokdash=False)
    site = tmp_path / "site"
    with _serve(site) as (server, base):
        name = "Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg"
        _write_release(site, "1.2.0", name, _fake_dmg("1.2.0"), keypair["key"], base)
        result = _run_sh(mac_env, "--dry-run", "--with-backend", extra_env={
            "TOKDASH_COMPANION_API_URL": f"{base}/releases.json",
            "TOKDASH_COMPANION_DOWNLOAD_BASE": f"{base}/download",
            "TOKDASH_COMPANION_TEST_KEYS": keypair["b64"],
        })
        assert result.returncode == 0, result.stderr
        assert "Dry run" in result.stdout
        assert "would run: pipx install tokdash" in result.stdout
        assert "Planned components (dry run)" in result.stdout
        assert not _backend_calls(mac_env)
        assert not mac_env["dest"].exists()
        assert not _settings(mac_env["home"]).exists()
        assert all(not path.endswith(".dmg") for path in server.requests), "a dry run downloads no asset"


def _backend_calls(mac_env: dict) -> list[str]:
    return [line for line in mac_env["log"].read_text(encoding="utf-8").splitlines() if line.startswith(("pipx ", "tokdash "))]


def _require_no_system_tokdash() -> None:
    # Belt and braces for the PATH isolation above: if the base system itself has a
    # tokdash, the "nothing installed" branch cannot be exercised safely. (A system pipx is
    # fine: the stub shadows it, first on PATH.)
    if shutil.which("tokdash", path=f"/usr/bin{os.pathsep}/bin"):
        pytest.skip("a system-wide tokdash exists; refusing to run the backend branch near it")


def _backend_stubs(mac_env: dict, with_tokdash: bool) -> None:
    bin_dir = mac_env["root"] / "pipx-bin"
    bin_dir.mkdir(exist_ok=True)
    tokdash = bin_dir / "tokdash"
    tokdash.write_text('#!/bin/sh\necho "tokdash $*" >> "$STUB_LOG"\n', encoding="utf-8")
    tokdash.chmod(0o755)
    pipx = mac_env["stubs"] / "pipx"
    pipx.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = environment ]; then echo "' + str(bin_dir) + '"; exit 0; fi\n'
        'echo "pipx $*" >> "$STUB_LOG"\n',
        encoding="utf-8",
    )
    pipx.chmod(0o755)
    if with_tokdash:
        shutil.copy2(tokdash, mac_env["stubs"] / "tokdash")


@needs_posix_shell
@needs_openssl
def test_mac_installer_with_backend_reuses_tokdash_setup(tmp_path: Path, mac_env: dict, keypair):
    _require_no_system_tokdash()
    site = tmp_path / "site"
    with _serve(site) as (server, base):
        name = "Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg"
        _write_release(site, "1.2.0", name, _fake_dmg("1.2.0"), keypair["key"], base)
        env = {
            "TOKDASH_COMPANION_API_URL": f"{base}/releases.json",
            "TOKDASH_COMPANION_DOWNLOAD_BASE": f"{base}/download",
            "TOKDASH_COMPANION_TEST_KEYS": keypair["b64"],
        }
        # Nothing installed: pipx installs the package, then setup runs (non-interactive
        # without a terminal). Nothing else - no second service, no own install logic.
        _backend_stubs(mac_env, with_tokdash=False)
        fresh = _run_sh(mac_env, "--with-backend", "--no-launch", extra_env=env)
        assert fresh.returncode == 0, fresh.stdout + fresh.stderr
        assert _backend_calls(mac_env) == ["pipx install tokdash", "tokdash setup --auto"]
        assert "tokdash update" in fresh.stdout

        # A server already answering /health is left exactly as it is.
        mac_env["log"].write_text("", encoding="utf-8")
        (site / "health").write_text('{"status": "ok", "service": "tokdash", "version": "2.7.0"}', encoding="utf-8")
        running = _run_sh(mac_env, "--with-backend", "--no-launch",
                          extra_env=dict(env, TOKDASH_COMPANION_BACKEND_HEALTH_URL=f"{base}/health"))
        assert running.returncode == 0, running.stderr
        assert not _backend_calls(mac_env)
        assert "already running" in running.stdout

        # --with-backend and --server contradict each other.
        both = _run_sh(mac_env, "--with-backend", "--server", "https://x.example", extra_env=env)
        assert both.returncode != 0


@needs_posix_shell
def test_mac_installer_rejects_unsafe_input_and_other_platforms(tmp_path: Path, mac_env: dict):
    for bad in ('https://x.example/"}', "file:///etc/passwd", "javascript:alert(1)", "https://a b"):
        result = _run_sh(mac_env, "--server", bad)
        assert result.returncode != 0
        assert "--server must be" in result.stderr
    assert _run_sh(mac_env, "--version", "1.2").returncode != 0
    if sys.platform.startswith("linux"):
        env = dict(mac_env["env"], PATH="/usr/bin:/bin")
        result = subprocess.run([BASH, str(INSTALL_SH)], env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode != 0
        assert "macOS and Windows" in result.stderr


def test_installer_test_hooks_are_gated():
    """Download sources and trusted keys are overridable only in explicit test mode."""
    sh = INSTALL_SH.read_text(encoding="utf-8")
    gate = sh.index('if [[ "${TOKDASH_COMPANION_INSTALLER_TESTING:-0}" == "1" ]]; then')
    for hook in ("TOKDASH_COMPANION_API_URL", "TOKDASH_COMPANION_DOWNLOAD_BASE", "TOKDASH_COMPANION_TEST_KEYS"):
        assert sh.index(hook) > gate
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")
    gate = ps1.index("if ($Testing) {")
    for hook in ("TOKDASH_COMPANION_API_URL", "TOKDASH_COMPANION_DOWNLOAD_BASE", "TOKDASH_COMPANION_TEST_KEYS",
                 "TOKDASH_COMPANION_TEST_STORE_PACKAGE"):
        assert ps1.index(hook) > gate
    # Real installs only ever fetch over HTTPS.
    assert "--proto '=https'" in sh
    assert "refusing a non-HTTPS download" in ps1


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_shell_scripts_pass_shellcheck():
    result = subprocess.run(
        ["shellcheck", "--severity=warning", str(INSTALL_SH), str(SIGNER)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# ----------------------------------------------------------------------------- Windows installer


def _fake_zip(version: str) -> bytes:
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("TokdashCompanion.exe", f"fake exe {version}")
        archive.writestr("Assets/tray.ico", "icon")
        archive.writestr("LICENSE.txt", "license")
    return buffer.getvalue()


@pytest.fixture
def win_env(tmp_path: Path):
    local = tmp_path / "LocalAppData"
    roaming = tmp_path / "AppData"
    local.mkdir()
    roaming.mkdir()
    env = dict(os.environ)
    env.update({
        "LOCALAPPDATA": str(local),
        "APPDATA": str(roaming),
        "TOKDASH_COMPANION_INSTALLER_TESTING": "1",
        "TOKDASH_COMPANION_TEST_SKIP_EXE_VERSION": "1",
    })
    env.pop("TOKDASH_COMPANION_TEST_STORE_PACKAGE", None)
    return {"env": env, "local": local, "dir": tmp_path / "Programs" / "TokdashCompanion"}


def _run_ps(win_env: dict, *args: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(win_env["env"], **(extra_env or {}))
    return subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(INSTALL_PS1),
         "-InstallDir", str(win_env["dir"]), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 (pwsh) not installed")
@needs_openssl
def test_windows_installer_install_upgrade_refusals_and_uninstall(tmp_path: Path, win_env: dict, keypair):
    site = tmp_path / "site"
    with _serve(site) as (server, base):
        env = {
            "TOKDASH_COMPANION_API_URL": f"{base}/releases.json",
            "TOKDASH_COMPANION_DOWNLOAD_BASE": f"{base}/download",
            "TOKDASH_COMPANION_TEST_KEYS": keypair["b64"],
        }
        name = "Tokdash-Companion-1.2.0-windows-x64-unsigned.zip"
        _write_release(site, "1.2.0", name, _fake_zip("1.2.0"), keypair["key"], base)
        install_dir = win_env["dir"]
        settings = win_env["local"] / "TokdashCompanion" / "settings.json"

        first = _run_ps(win_env, "-Server", "http://100.64.0.7:55423", extra_env=env)
        assert first.returncode == 0, first.stdout + first.stderr
        assert (install_dir / "TokdashCompanion.exe").read_text(encoding="utf-8") == "fake exe 1.2.0"
        data = json.loads(settings.read_text(encoding="utf-8"))
        assert data["servers"][0]["baseUrl"] == "http://100.64.0.7:55423"
        assert data["servers"][0]["label"] == "100.64.0.7"
        assert "Signature verified." in first.stdout
        assert "Installed components" in first.stdout

        # Upgrade keeps settings byte-identical and leaves no staging behind.
        before = settings.read_bytes()
        _write_release(site, "1.3.0", "Tokdash-Companion-1.3.0-windows-x64-unsigned.zip", _fake_zip("1.3.0"), keypair["key"], base)
        second = _run_ps(win_env, "-Server", "http://elsewhere:55423", extra_env=env)
        assert second.returncode == 0, second.stdout + second.stderr
        assert (install_dir / "TokdashCompanion.exe").read_text(encoding="utf-8") == "fake exe 1.3.0"
        assert settings.read_bytes() == before
        assert sorted(p.name for p in install_dir.parent.iterdir()) == ["TokdashCompanion"]

        # Bad signature: refused, install untouched.
        attacker = tmp_path / "attacker.key.pem"
        _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(attacker))
        _write_release(site, "1.4.0", "Tokdash-Companion-1.4.0-windows-x64-unsigned.zip", _fake_zip("1.4.0"), attacker, base)
        bad = _run_ps(win_env, extra_env=env)
        assert bad.returncode != 0
        assert "did not verify" in bad.stdout + bad.stderr
        assert (install_dir / "TokdashCompanion.exe").read_text(encoding="utf-8") == "fake exe 1.3.0"

        # A Store install is never duplicated or overwritten.
        store = _run_ps(win_env, extra_env=dict(env, TOKDASH_COMPANION_TEST_STORE_PACKAGE="12345Tokdash.TokdashCompanion_1.1.0.0_x64__abc"))
        assert store.returncode != 0
        assert "Microsoft Store" in store.stdout + store.stderr
        assert (install_dir / "TokdashCompanion.exe").read_text(encoding="utf-8") == "fake exe 1.3.0"

        # Dry run downloads and changes nothing.
        requests_before = len(server.requests)
        dry = _run_ps(win_env, "-DryRun", "-Version", "1.3.0", extra_env=env)
        assert dry.returncode == 0, dry.stderr
        assert all(not p.endswith(".zip") for p in server.requests[requests_before:])

        gone = _run_ps(win_env, "-Uninstall", extra_env=env)
        assert gone.returncode == 0, gone.stderr
        assert not install_dir.exists()
        assert settings.exists()
        purge = _run_ps(win_env, "-Uninstall", "-PurgeSettings", extra_env=env)
        assert purge.returncode == 0
        assert not settings.exists()


# ----------------------------------------------------------------------------- docs


def test_privacy_and_security_docs_describe_the_updater_trust_model():
    privacy = (COMPANION / "docs" / "PRIVACY.md").read_text(encoding="utf-8")
    security = (REPO_ROOT / "docs" / "SECURITY.md").read_text(encoding="utf-8")
    release = (COMPANION / "docs" / "RELEASE.md").read_text(encoding="utf-8")
    for text in (privacy, security):
        assert "signature" in text
        assert "quarantine" in text
    assert "COMPANION_UPDATE_SIGNING_KEY" in release
    assert "update_signing.py add" in release
    assert "off by default" in privacy
