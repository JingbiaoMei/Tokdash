"""The files the dashboard asks for by path are the files the package ships.

The service worker's install is all-or-nothing: `cache.addAll()` rejects when a
single URL fails, and a worker whose install rejects never activates, so one
precached file that has gone missing costs the dashboard its offline shell with
nothing on screen to say so. The manifest icons are what an installed app shows
on the home screen. Those lists, the shell's own `/static/...` references and
the animation modules' imports all name files by path, so a cleanup that
deletes the wrong asset breaks them without any other test noticing.

The reverse direction keeps such a cleanup done: a file under static/ that
nothing loads is dead weight in every wheel, because `static/**/*` is packaged
wholesale.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

import tokdash  # type: ignore[import-untyped]
import tokdash.api as api  # type: ignore[import-untyped]

from support.frontend import needs_node, run_node


STATIC = Path(tokdash.__file__).parent / "static"

# The three files api.py serves from routes of their own rather than /static/.
ROUTED = {"index.html": "/", "manifest.webmanifest": "/manifest.webmanifest", "sw.js": "/sw.js"}

# Packaged on purpose although no page loads them: the provenance and trademark
# notes for the brand marks, and the license notice for the vendored libraries.
SHIPPED_UNLOADED = {"icons/agents/README.md", "vendor/NOTICE.txt"}

# A `/static/<path>.<ext>` literal. Requiring the extension keeps a directory
# prefix such as '/static/vendor/' out, and stops before the full stop of prose
# that ends on a file name.
STATIC_FILE_LITERAL = re.compile(r"/static/[A-Za-z0-9_./-]*\.[A-Za-z0-9]+")
# `import ... from './x.js'`, `export * from './x.js'`, `import './x.js'`, `import('./x.js')`.
RELATIVE_IMPORT = re.compile(r"""\b(?:from|import)\s*\(?\s*['"](\.{1,2}/[^'"]+)['"]""")


def _shipped_files() -> set[str]:
    """Every file under static/ the wheel carries, as a path relative to static/."""
    shipped = set()
    for path in STATIC.rglob("*"):
        rel = path.relative_to(STATIC)
        if not path.is_file() or any(part.startswith(".") for part in rel.parts):
            continue
        # The optional CJK face is fetched locally, gitignored, and excluded
        # from wheels (pyproject exclude-package-data, MANIFEST.in prune).
        if rel.parts[:2] == ("vendor", "fonts"):
            continue
        shipped.add(rel.as_posix())
    return shipped


def _named_static_files(rel: str) -> set[str]:
    """The static files one shipped text file names, relative to static/."""
    text = (STATIC / rel).read_text(encoding="utf-8")
    named = {match.removeprefix("/static/") for match in STATIC_FILE_LITERAL.findall(text)}
    if rel.endswith(".html") and rel not in ROUTED:
        # Standalone pages under /static/ use relative URLs to preserve the base path.
        for src in re.findall(r"""<(?:script|img)\b[^>]*\bsrc=["']([\w./-]+)["']""", text):
            if not src.startswith("/"):
                named.add(((STATIC / rel).parent / src).resolve().relative_to(STATIC.resolve()).as_posix())
    if rel.endswith(".js"):
        base = (STATIC / rel).parent
        for spec in RELATIVE_IMPORT.findall(text):
            named.add((base / spec).resolve().relative_to(STATIC.resolve()).as_posix())
    return named


def _loaded_files() -> dict[str, str]:
    """Every static file reachable from the routed entry points -> who names it."""
    loaded = {rel: "route" for rel in ROUTED}
    pending = list(ROUTED)
    while pending:
        rel = pending.pop()
        # Follow only what loads other files. The release notes are prose: one
        # that mentions a file does not make the dashboard fetch it.
        if not rel.endswith((".html", ".js", ".css", ".webmanifest")):
            continue
        for name in _named_static_files(rel):
            if name not in loaded:
                loaded[name] = rel
                pending.append(name)
    return loaded


def test_every_static_file_the_dashboard_names_is_packaged() -> None:
    missing = {
        name: referrer
        for name, referrer in _loaded_files().items()
        if not (STATIC / name).is_file()
    }
    assert not missing, f"named but not packaged (file -> named by): {missing}"


def test_every_packaged_static_file_is_loaded_by_the_dashboard() -> None:
    """A new asset is named by the page, the worker, the manifest or a module that
    one of them loads. One that is shipped on purpose without being loaded goes in
    SHIPPED_UNLOADED, with the reason, rather than riding along unnoticed."""
    loaded = _loaded_files()
    unreferenced = sorted(_shipped_files() - set(loaded) - SHIPPED_UNLOADED)
    assert not unreferenced, f"packaged but never loaded: {unreferenced}"
    assert SHIPPED_UNLOADED <= _shipped_files(), "SHIPPED_UNLOADED names a file that is gone"


def test_manifest_icons_are_packaged_and_served() -> None:
    client = TestClient(api.app)
    for base in ("", "/tokdash"):
        icons = json.loads(api._render_manifest(base))["icons"]
        assert icons, "the manifest declares no icon"
        for icon in icons:
            src = icon["src"]
            assert src.startswith(f"{base}/static/"), src
            assert (STATIC / src.removeprefix(f"{base}/static/")).is_file(), src
            response = client.get(src)
            assert response.status_code == 200, src
            assert response.headers["content-type"] == icon["type"], src


def test_service_worker_precache_list_is_packaged_and_served() -> None:
    """Read the list out of the source, so this runs where Node is missing too."""
    source = (STATIC / "sw.js").read_text(encoding="utf-8")
    core = source.split("const CORE_ASSETS = [", 1)[1].split("];", 1)[0]
    paths = sorted(set(re.findall(r"""["'`](/[^"'`$?]*)""", core)))
    assert "/" in paths and "/manifest.webmanifest" in paths, paths
    client = TestClient(api.app)
    for path in paths:
        if path.startswith("/static/"):
            assert (STATIC / path.removeprefix("/static/")).is_file(), path
        for base in ("", "/tokdash"):
            assert client.get(f"{base}{path}").status_code == 200, f"{base}{path}"


# Just enough of a worker global scope to run the install step and record the
# URLs it hands to cache.addAll().
INSTALL_HARNESS = """
const listeners = {};
const self = {
  location: { origin: 'http://127.0.0.1:55423' },
  addEventListener: (type, fn) => { listeners[type] = fn; },
  skipWaiting() {},
  clients: { claim() {} },
};
let precached = null;
const caches = {
  open: async () => ({ addAll: async (urls) => { precached = urls; }, put: async () => {} }),
  match: async () => undefined,
  keys: async () => [],
  delete: async () => true,
};

__SERVICE_WORKER__

let installed;
listeners.install({ waitUntil(promise) { installed = promise; } });
installed.then(() => process.stdout.write(JSON.stringify(precached)));
"""


@needs_node
def test_service_worker_install_fetches_only_served_urls(tmp_path) -> None:
    """Run the rendered worker's install step, as served at the root and under the
    /tokdash prefix, and fetch every URL it precaches."""
    client = TestClient(api.app)
    for base in ("", "/tokdash"):
        script = tmp_path / f"sw{base.replace('/', '-')}.js"
        script.write_text(
            INSTALL_HARNESS.replace("__SERVICE_WORKER__", api._render_service_worker(base)),
            encoding="utf-8",
        )
        urls = json.loads(run_node(script))
        assert f"{base}/" in urls, urls
        for url in urls:
            assert url.startswith(f"{base}/"), url
            assert client.get(url).status_code == 200, url
