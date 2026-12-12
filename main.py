#!/usr/bin/env python3
"""Deprecated source entrypoint, kept until a later release deletes it.

``python3 main.py [flags]`` has always meant ``serve [flags]``: it puts the
``serve`` verb in front of whatever it is given, so ``python3 main.py --port 55424``
runs the dashboard and a verb such as ``export`` or ``tui`` is rejected. That
behaviour is unchanged; the script only adds a one-line notice on stderr. Use
instead, with the same flags:

- from a source checkout: ``PYTHONPATH=src python3 -m tokdash serve --port 55424``
- when installed:         ``tokdash serve --port 55424``

The ``serve`` is required: a bare ``python -m tokdash`` prints the command card
and starts nothing.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent

DEPRECATION_NOTICE = (
    "tokdash: main.py is deprecated and will be removed; run "
    "`PYTHONPATH=src python3 -m tokdash serve` with the same flags "
    "(installed: `tokdash serve`)."
)


def _warn_deprecated() -> None:
    # stderr only. stdout carries --version, --help and the server's own output,
    # and must read exactly as `python -m tokdash serve` prints it. pythonw on
    # Windows has no stderr at all, and a notice must never stop the server.
    stream = sys.stderr
    if stream is None:
        return
    try:
        stream.write(DEPRECATION_NOTICE + "\n")
        stream.flush()
    except (OSError, ValueError):
        pass


def main() -> None:
    # The notice comes before the import, so a checkout whose dependencies are
    # missing still names the replacement above the traceback.
    _warn_deprecated()
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from tokdash.cli import cli

    raise SystemExit(cli(["serve", *sys.argv[1:]], prog="python3 main.py"))


if __name__ == "__main__":
    main()
