"""Lifecycle orchestration: ``tokdash setup`` / ``doctor`` / ``uninstall``.

The flow mirrors plan §6.1: detect -> plan -> (confirm) -> apply/revert -> record/report.
Every route runs the same engine; only input-gathering differs. ``apply`` and ``revert``
are mirror images keyed off the manifest, so setup is always reversible.

Mutation always requires an explicit non-interactive signal: with no TTY and no
``--auto``/``--yes`` the command prints its plan and exits non-zero instead of acting
(§8.1) — a command that wasn't explicitly non-interactive must never change the system
just because it happened to run without a terminal.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, List, Optional, Tuple

from .. import osinfo
from . import (
    detect,
    launchd,
    manifest,
    paths,
    plan,
    runtime,
    setup_i18n,
    systemd,
    tailscale,
    update_mechanics,
    updatecheck,
    update_jobs,
    winsched,
)
from .plan import DEFAULT_PORT, Options
from .setup_i18n import tr as _t

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_NEEDS_CONFIRM = 2


# --- CLI entry ------------------------------------------------------------------


def options_from_args(args) -> Options:
    """Translate the flat argparse namespace into normalized lifecycle Options."""
    return Options(
        action=args.command,
        auto=getattr(args, "auto", False),
        yes=getattr(args, "yes", False),
        json=getattr(args, "json", False),
        dry_run=getattr(args, "dry_run", False),
        bind=getattr(args, "bind", "127.0.0.1") or "127.0.0.1",
        port=getattr(args, "port", None),
        runtime=getattr(args, "runtime", "auto") or "auto",
        service=getattr(args, "service", "auto") or "auto",
        no_service=getattr(args, "no_service", False),
        purge=getattr(args, "purge", False),
        keep_runtime=getattr(args, "keep_runtime", False),
        force=getattr(args, "force", False),
        to_version=getattr(args, "to_version", None),
    )


def run_lifecycle(args) -> int:
    opts = options_from_args(args)
    if opts.action == "setup":
        return cmd_setup(opts)
    if opts.action == "doctor":
        return cmd_doctor(opts)
    if opts.action == "update":
        return cmd_update(opts)
    if opts.action == "update-enroll":
        return cmd_update_enroll(opts)
    if opts.action == "uninstall":
        return cmd_uninstall(opts)
    _err(f"unknown lifecycle command: {opts.action}")
    return EXIT_FAIL


# --- setup ----------------------------------------------------------------------


def cmd_setup(opts: Options) -> int:
    # Every run starts in English and ends there, so nothing printed after setup (or by
    # the next command in the same process, as in tests) inherits its language.
    setup_i18n.set_language(setup_i18n.DEFAULT_LANGUAGE)
    try:
        return _cmd_setup(opts)
    finally:
        setup_i18n.set_language(setup_i18n.DEFAULT_LANGUAGE)


def _choose_setup_language(opts: Options, detection: Dict[str, Any]) -> Tuple[Optional[str], bool]:
    """Return ``(language, chosen)`` for this run, asking first when setup is interactive.

    ``TOKDASH_SETUP_LANG`` answers the question in advance, as ``COSYNCING_SETUP_LANG``
    does for cosyncing. Otherwise only the interactive route asks: --auto, --yes, --json,
    --dry-run and non-tty runs never block on a prompt, and print in English so scripts
    that read setup's output keep reading the same text. ``chosen`` is True when the user
    named a language (prompt or env), which is what gets saved for the dashboard.
    A Ctrl-C at the question raises KeyboardInterrupt for the caller to abort on.
    """
    lang = setup_i18n.env_language()
    if lang:
        return lang, True
    if opts.auto or opts.yes or opts.json or opts.dry_run or not detection["tty"]:
        return None, False
    default = setup_i18n.saved_language() or setup_i18n.locale_language() or setup_i18n.DEFAULT_LANGUAGE
    return setup_i18n.prompt_language(default), True


def _cmd_setup(opts: Options) -> int:
    detection = detect.detect_all(opts.port or DEFAULT_PORT)
    try:
        language, language_chosen = _choose_setup_language(opts, detection)
    except KeyboardInterrupt:
        print()
        print(_t("Aborted; nothing was changed."))
        return EXIT_FAIL
    # Machine output stays English whatever was chosen; the choice is still saved below.
    setup_i18n.set_language("en" if opts.json else (language or setup_i18n.DEFAULT_LANGUAGE))
    p = plan.build_setup_plan(opts, detection)

    if p["blockers"]:
        _emit_plan(p, opts)
        for b in p["blockers"]:
            _err(b)
        return EXIT_FAIL

    if opts.dry_run:
        _emit_plan(p, opts)
        return EXIT_OK

    # Non-interactive guard: never mutate without an explicit non-interactive signal.
    if not opts.auto and not opts.yes and not detection["tty"]:
        _emit_plan(p, opts)
        _err(_t("Not a terminal and neither --auto nor --yes was given; nothing was changed. "
                "Re-run with `tokdash setup --auto` to apply."))
        return EXIT_NEEDS_CONFIRM

    # Interactive confirmation (expert route). --auto/--yes skip the prompt.
    if not opts.auto and not opts.yes:
        if not opts.json:
            _print_setup_human_plan(p)
        if not _confirm(_t("Apply this setup?"), default=True):
            print(_t("Aborted; nothing was changed."))
            return EXIT_FAIL

    result = _apply_setup(p, opts)

    # The language is a setting like the others setup records, so it is saved only once
    # setup has applied: an aborted or failed run leaves the previous choice in place.
    if result.get("ok") and language_chosen and language:
        try:
            setup_i18n.save_language(language)
        except OSError:
            result.setdefault("warnings", []).append(
                _t("Could not save the language choice; the dashboard keeps its current language.")
            )

    # Remote exposure is interactive + explicitly confirmed only. --auto/--yes never run it
    # (they only print the command, via the plan note); here we offer it after a successful
    # setup of a real service on a loopback bind.
    if (
        result.get("ok")
        and not opts.auto
        and not opts.yes
        and detection["tty"]
        and detection.get("tailscale")
        and result.get("service", {}).get("type") in {"systemd-user", "launchd", "winsched"}
        and plan._is_loopback(result.get("bind", ""))
    ):
        _offer_tailscale(result)

    # Optional interactive-only steps: update-notice consent (default Yes) runs first, then
    # the quota step (credential access and Codex polling default Yes on a fresh install,
    # other providers No, plus the poll interval).
    # --auto/--yes/--json and non-tty runs skip both — scripted/CI setups must never block on
    # a prompt or silently enable a network-calling feature. They run last so neither steals
    # input meant for the earlier setup/tailscale confirmations. Browser opening happens after
    # these wizards so the dashboard does not interrupt the remaining terminal questions.
    if result.get("ok") and not opts.auto and not opts.yes and not opts.json and detection["tty"]:
        _update_check_setup_step()
        _quota_setup_wizard()

    _maybe_open_dashboard(result, opts, detection)

    _emit_result(result, opts)
    return EXIT_OK if result.get("ok") else EXIT_FAIL


def _has_display() -> bool:
    """Best-effort GUI detection for setup's optional browser open.

    Thin wrapper over the single shared implementation (:func:`osinfo.has_display`,
    also used by ``tokdash serve``'s auto-open) — keep it delegating so the two
    call sites can never diverge.
    """
    return osinfo.has_display()


def _maybe_open_dashboard(result: Dict[str, Any], opts: Options, detection: Dict[str, Any]) -> bool:
    if (
        not result.get("ok")
        or opts.auto
        or opts.yes
        or opts.json
        or not detection.get("tty")
        or not _has_display()
        or os.environ.get("TOKDASH_SETUP_NO_OPEN", "").strip().lower() in {"1", "true", "yes"}
    ):
        return False
    url = result.get("url")
    if not url:
        return False
    opened = _open_dashboard_url(url)
    if opened:
        result["opened_url"] = url
        result.setdefault("notes", []).append(_t("Opened dashboard in your browser: {url}", url=url))
    return bool(opened)


def _open_dashboard_url(url: str) -> bool:
    """Open the setup URL without letting browser logs attach to this terminal."""
    commands: List[List[str]] = []
    if sys.platform == "darwin" and shutil.which("open"):
        commands.append(["open", url])
    elif os.name == "nt":
        commands.append(["cmd", "/c", "start", "", url])
    else:
        if detect.os_kind() == "wsl" and shutil.which("wslview"):
            commands.append(["wslview", url])
        if shutil.which("xdg-open"):
            commands.append(["xdg-open", url])
        if shutil.which("gio"):
            commands.append(["gio", "open", url])

    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name != "nt":
        kwargs["start_new_session"] = True
    for cmd in commands:
        try:
            subprocess.Popen(cmd, **kwargs)
            return True
        except Exception:
            continue
    return False


_TAILSCALE_UNSET = {"configured_by_setup": False, "target": None, "teardown_command": None}


def _set_manifest_tailscale(block: Optional[Dict[str, Any]]) -> bool:
    """Merge ``block`` (or the unset shape when ``None``) into install.json's ``tailscale_serve``.

    Returns ``False`` when the manifest is unreadable or the write fails, so the caller can
    warn (or skip exposing) instead of crashing setup with a traceback after the user has
    already opted into Tailscale Serve. Never raises.
    """
    man = manifest.read_manifest()
    if man is None:
        return False
    man["tailscale_serve"] = block if block is not None else dict(_TAILSCALE_UNSET)
    try:
        manifest.write_manifest(man)
    except OSError:
        return False
    return True


def _offer_tailscale(result: Dict[str, Any]) -> None:
    """Interactive setup only (default Yes): run `tailscale serve` and record it for uninstall (§8.3)."""
    port = result["port"]
    cmd = tailscale.serve_command(port)
    print("\n" + _t("Expose Tokdash on your tailnet? This runs: {command}", command=" ".join(cmd)))
    print("  " + _t("(Devices on your tailnet can view the dashboard; signed-in users can also change its settings.)"))
    if not _confirm(_t("Run it now?"), default=True):
        print("  " + _t("Skipped — run the command above yourself to expose it later."))
        return

    # Record the teardown BEFORE activating Serve. `tailscale serve` exposes Tokdash to the
    # whole tailnet the instant it succeeds; if the process were killed between that success
    # and recording the block, uninstall would have no teardown command and the unauthenticated
    # exposure would be stranded. The teardown is the deterministic matched inverse of the serve
    # command, so pre-recording it is safe — if serve never activates we clear it again below,
    # and running the `off` teardown on a rule that was never created is a harmless no-op.
    if not _set_manifest_tailscale(tailscale.manifest_block(port, url=None)):
        _err(_t(
            "Could not record a Tailscale exposure for revert (install.json is unreadable or "
            "not writable). Skipping Tailscale Serve; fix the manifest and re-run, or expose it "
            "yourself with: {command}",
            command=" ".join(cmd),
        ))
        return

    out = tailscale.run_serve(port)
    if not out["ok"] and tailscale.needs_operator_permission(out.get("error")):
        print(_warn(_t("Tailscale denied Serve configuration for this user.")))
        op_cmd = tailscale.operator_command()
        print("  " + _t("Tailscale can grant your user permission to manage Serve without sudo:"))
        print(f"    {' '.join(op_cmd)}")
        if _confirm(_t("Run this one-time sudo command and retry Tailscale Serve?"), default=False):
            grant = tailscale.grant_operator()
            if not grant["ok"]:
                _err(_t("tailscale operator grant failed: {error}", error=grant["error"]))
                _err(_t("Run manually: {command}", command=" ".join(grant["command"])))
                _set_manifest_tailscale(None)  # nothing was exposed; undo the pre-record
                return
            out = tailscale.run_serve(port)
    if not out["ok"]:
        _err(_t("tailscale serve failed: {error}", error=out["error"]))
        if tailscale.needs_operator_permission(out.get("error")):
            _err(_t("Run manually once: {command}", command=" ".join(tailscale.operator_command())))
            _err(_t("Then retry: {command}", command=" ".join(tailscale.serve_command(port))))
        _set_manifest_tailscale(None)  # serve never activated; keep uninstall exact
        return

    # Serve is live and already covered by the pre-recorded teardown; upgrade the block to the
    # full payload (with the resolved tailnet URL) now that we have it. If this write fails the
    # pre-recorded teardown still stands, so uninstall keeps working — just warn, never crash.
    if not _set_manifest_tailscale(out["block"]):
        _err(_t(
            "Tailscale Serve started, but the URL could not be written to install.json "
            "(unreadable or not writable). `tokdash uninstall` still reverts it; if it misses, "
            "run: {command}",
            command=" ".join(tailscale.teardown_command()),
        ))
    result["tailscale_serve"] = out["block"]
    result.setdefault("changed", []).append("tailscale-serve")
    remote_url = out.get("url") or (out.get("block") or {}).get("url")
    if remote_url:
        result["tailscale_url"] = remote_url
        result.setdefault("notes", []).append(
            _t("Tailscale URL: {url} (tailnet only; signed-in users can also change settings).", url=remote_url)
        )
        print(f"  {_ok('✓')} " + _t(
            "Tailscale Serve configured: {url} (`tokdash uninstall` will revert it).", url=_accent(remote_url)
        ))
    else:
        print(f"  {_ok('✓')} " + _t("Tailscale Serve configured; `tokdash uninstall` will revert it."))


def _same_path(a: str | Path, b: str | Path) -> bool:
    try:
        return Path(a).expanduser().resolve(strict=False) == Path(b).expanduser().resolve(strict=False)
    except OSError:
        return str(a) == str(b)


def _systemd_fragment_mismatch(name: str, unit_path: str | Path) -> Optional[str]:
    """Return the loaded unit path when ``name`` points somewhere other than ``unit_path``."""
    loaded = systemd.fragment_path(name)
    if loaded and not _same_path(loaded, unit_path):
        return loaded
    return None


def _probe_host_for_bind(bind: str) -> str:
    b = (bind or "").strip()
    if not b or b in {"0.0.0.0", "::", "localhost"} or b.startswith("127."):
        return "127.0.0.1"
    return b


def _runtime_holder_names(runtime: Optional[Dict[str, Any]]) -> Optional[set]:
    """Image names the service runtime is expected to run as (winsched readiness/teardown).

    The task always runs the windowless ``pythonw.exe`` twin while the runtime
    command records ``python.exe``, so both forms are accepted; any other runtime
    is matched by its exact basename.
    """
    command = (runtime or {}).get("command") or []
    if not command:
        return None
    # PureWindowsPath (not os.path.basename): the runtime command is a Windows path even
    # when the planner runs on the POSIX test host.
    exe = PureWindowsPath(command[0]).name.lower()
    names = {exe}
    if exe in ("python.exe", "python"):
        names |= {"pythonw.exe", "pythonw"}
    return names


def _task_interpreter(runtime: Optional[Dict[str, Any]]) -> Optional[str]:
    """The exact ``pythonw.exe`` path the task runs, or None for non-python runtimes."""
    command = (runtime or {}).get("command") or []
    if not command:
        return None
    p = PureWindowsPath(command[0])
    if p.name.lower() != "python.exe":
        return None
    return str(p.with_name("pythonw.exe"))


def _classify_port_holder(port: int, kill_names: Optional[set]) -> Tuple[str, Optional[Tuple[int, str]]]:
    """Classify the current holder of ``port``: ``'free' | 'ours' | 'foreign'``.

    This decides whether to WAIT for the port to release — never whether to KILL;
    kill authority stays with :func:`_wait_for_port_release`'s exact-interpreter
    gate. ``kill_names`` is None for a port this install does not record as its
    own: any occupant is ``'foreign'`` (fail fast, or skip the wait; never touched).

    For a recorded-own port (``kill_names`` given), a holder carrying one of our
    runtime image names is ``'ours'`` even when nothing else identifies it
    positively. Right after ``/End`` of our own task the dying instance loses both
    positive signals at once: the process has exited by the time ``Get-Process``
    resolves its path, and the 0.5s ``/health`` probe races the uvicorn shutdown.
    In that window the image name on our recorded port is the only stable
    evidence, and it is sufficient to WAIT — the dying instance frees the port on
    its own within a second, while a ``'foreign'`` verdict hard-fails the re-setup
    on a port that is about to free up (live-verified round-7 failure). An
    unresolvable holder on a recorded-own port is likewise ``'ours'``: the wait is
    safe (the kill gate never kills an unidentifiable holder) and a transient
    lookup failure must not hard-fail the re-setup. Only a holder whose name is
    NOT ours (wslrelay.exe, another app) is ``'foreign'``: our ``/End`` cannot
    release it, so failing fast is correct.

    Returns ``(verdict, holder)`` so callers can pass the resolved holder
    straight into :func:`_wait_for_port_release` instead of re-looking it up.
    """
    info = detect.probe_port(port, timeout=0.5)
    if not info.get("open"):
        return "free", None
    holder = detect.port_holder(port)
    if kill_names is None:
        return "foreign", holder
    if holder is None or holder[1].lower() in {n.lower() for n in kill_names}:
        return "ours", holder
    return "foreign", holder


def _wait_for_port_release(
    port: int,
    kill_names: Optional[set] = None,
    expected_exe: Optional[str] = None,
    timeout: float = 15.0,
    initial_holder: Optional[Tuple[int, str]] = None,
) -> Optional[str]:
    """Block until ``port`` stops answering; hard-kill a lingering own-runtime holder.

    ``schtasks /End`` only *asks* the previous task instance to stop. A
    ``pythonw.exe`` instance (GUI subsystem — no console for the stop to reach) can
    outlive the re-registration + ``/Run`` that immediately follow it; the fresh
    instance then fails to bind the still-held port and exits with uvicorn's
    startup-failure code 3 while the stale one keeps serving — and readiness would
    pass on the stale responder's fingerprint, reporting a green re-setup whose
    task is already dead. Making the port release a precondition of the (re)start
    closes that race at the source.

    Kill authority is deliberately narrow: the holder must carry one of our runtime
    image names AND either answer with Tokdash's fingerprint OR be the exact
    interpreter the task runs (``expected_exe``) when its path resolves — the path
    is positive identification, so a wedged own instance that stopped answering
    /health is still stoppable. A positive path mismatch (a manual serve from a
    different venv) is terminal: never killed, never retried. A path that cannot
    be resolved falls back to the fingerprint; with neither proof available the
    holder is waited on, not killed.

    ``initial_holder`` is a (pid, name) the caller already resolved (e.g.
    :func:`_classify_port_holder`): it seeds the holder-identity cache so the
    expensive lookups are not repeated. It does NOT seed kill authorization —
    the kill gate below still runs on it, so a name-matching holder that turns
    out to be a different interpreter is waited on, never killed.

    The holder lookup is cached for the life of the wait: an unresolvable holder
    and a terminal "not ours" verdict cannot change outcome while the same port
    stays open, so only a killed PID (which may be gone, with a new holder up)
    warrants a refresh. On hosts whose localized ``netstat`` forces the
    PowerShell fallback this keeps the wait at one spawn per distinct holder,
    not one per polling tick.

    Returns None once the port stops answering, else an error string.
    """
    names = {n.lower() for n in kill_names} if kill_names else set()
    killed: set = set()
    no_kill: set = set()
    path_unknown: set = set()  # PIDs whose executable path already failed to resolve
    holder = initial_holder
    looked_up = holder is not None
    deadline = time.monotonic() + timeout
    while True:
        info = detect.probe_port(port, timeout=0.5)
        if not info.get("open"):
            return None
        if not looked_up or (holder is not None and holder[0] in killed):
            holder = detect.port_holder(port)
            looked_up = True
        if (
            holder
            and holder[0] not in killed
            and holder[0] not in no_kill
            and holder[1].lower() in names
        ):
            may_kill = False
            if expected_exe and holder[0] not in path_unknown:
                hpath = detect.process_image_path(str(holder[0]))
                if hpath:
                    if _same_path(hpath, expected_exe):
                        may_kill = True  # exact interpreter: ours even if wedged
                    else:
                        # A different interpreter holds our port (e.g. a manual
                        # serve from another venv): not ours to stop.
                        no_kill.add(holder[0])
                else:
                    path_unknown.add(holder[0])
            if not may_kill and holder[0] not in no_kill:
                may_kill = bool(info.get("is_tokdash"))
            if may_kill:
                killed.add(holder[0])
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(holder[0]), "/F"],
                        capture_output=True, text=True, timeout=10,
                    )
                except Exception:
                    pass
                # refresh on the next tick: the killed PID may be gone, new holder up
        if time.monotonic() >= deadline:
            who = f" (held by {holder[1]}, PID {holder[0]})" if holder else ""
            return f"port {port} is still busy after stopping the previous service{who}"
        time.sleep(0.5)


def _wait_for_service_ready(
    bind: str,
    port: int,
    *,
    timeout: float = 8.0,
    service_up=None,
    service_desc: str = "the service",
    expected_holders=None,
) -> Dict[str, Any]:
    """Wait until the configured port answers with Tokdash's /health fingerprint.

    ``service_up`` (optional zero-arg callable) is the owning service's own liveness
    check. When given, a port that answers must also be backed by the live service —
    otherwise a *foreign* responder (e.g. a WSL distro mirroring its own Tokdash onto
    this host's localhost via wslrelay) would make readiness pass while our service is
    dead on arrival.

    ``expected_holders`` (optional iterable of process names) is the expected owner of
    the port (the runtime the service runs as). When given, readiness passes if EITHER
    the owning service reports up OR the port is held by one of those processes: the
    two signals are independent proof (the task-state check is locale-sensitive, the
    holder check is not), and a known mismatched holder still fails fast — closing the
    window where a relayed/foreign Tokdash answers the fingerprint while our own
    process is dead. An undetermined holder (None) is ignored.
    """
    host = _probe_host_for_bind(bind)
    deadline = time.monotonic() + timeout
    last: Dict[str, Any] = {"port": port, "open": False, "is_tokdash": False, "version": None}
    holders = {h.lower() for h in expected_holders} if expected_holders else None
    holder = None
    holder_at = 0.0
    while True:
        last = detect.probe_port(port, host=host, timeout=0.5)
        if last.get("is_tokdash"):
            up = service_up is None or service_up()
            holder_ok = None
            if holders:
                if holder is None or time.monotonic() - holder_at >= 2.0:
                    holder = detect.port_holder_process(port)
                    holder_at = time.monotonic()
                holder_ok = (holder.lower() in holders) if holder else None
            # Ownership proof is "the task reports Running" OR "the port is held by our
            # runtime image". The task-state check is a localized string match on
            # schtasks output (English "Running") and is useless on non-English
            # Windows; the holder check is locale-independent (PID -> image name).
            # Accept either, so a healthy service is not failed by a locale mismatch;
            # a KNOWN mismatched holder still fails fast below.
            if holder_ok is False:
                detail = (
                    f"port {port} answers with Tokdash's /health fingerprint but is held by "
                    f"{holder}, not the service runtime ({', '.join(sorted(holders))}) — "
                    f"{service_desc} is not actually serving it"
                )
                return {"ok": False, "port": last, "error": f"service did not become ready: {detail}"}
            if up or holder_ok is True:
                return {"ok": True, "port": last}
        if time.monotonic() >= deadline:
            if last.get("open") and last.get("is_tokdash"):
                detail = (
                    f"port {port} answers with Tokdash's /health fingerprint, but {service_desc} "
                    "cannot be confirmed as its owner (task state not readable as Running and "
                    "the holder is not identifiable) — the port may be held by a foreign/relayed occupant"
                )
            elif last.get("open"):
                detail = f"port {port} is open but does not answer with Tokdash's /health fingerprint"
            else:
                detail = f"nothing answered on {host}:{port}"
            return {"ok": False, "port": last, "error": f"service did not become ready: {detail}"}
        time.sleep(0.25)


def _proc_failure_detail(proc: subprocess.CompletedProcess, fallback: str) -> str:
    detail = (proc.stderr or proc.stdout or "").strip()
    return detail or fallback


def _timeout_detail(action: str, exc: subprocess.TimeoutExpired) -> str:
    return f"{action} timed out after {exc.timeout} seconds"


def _apply_setup(p: Dict[str, Any], opts: Options) -> Dict[str, Any]:
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    rt = dict(p["runtime"])
    changed: List[str] = []

    # 1. Create the managed runtime if the plan calls for it.
    if rt.get("needs_create"):
        try:
            py = runtime.create_managed_venv()
        except runtime.RuntimeError_ as exc:
            return {"ok": False, "action": "setup", "error": str(exc)}
        rt["command"] = [py, "-m", "tokdash"]
        rt["python"] = py
        changed.append("runtime:venv")

    # 2. Service (systemd on Linux/WSL, launchd on macOS). Both write a marked unit/plist
    #    and bring it up; both record an identical-shaped service_block for the manifest.
    service_block = None
    service_status = {"type": "none"}
    svc_type = p["service"]["type"]
    marker_id = p["marker_id"]
    if svc_type == "systemd-user":
        unit_text = systemd.render_unit(
            rt["command"], p["bind"], p["port"], marker_id=marker_id, env_data_dir=p["env_data_dir"]
        )
        unit_path = systemd.write_unit(unit_text)
        try:
            systemd.daemon_reload()
            proc = systemd.enable_now()
            if proc.returncode != 0:
                return {"ok": False, "action": "setup", "error": f"systemctl enable failed: {proc.stderr.strip()}"}
            # `enable --now` does not necessarily restart an already-running manual
            # tokdash.service after ExecStart changes. Restart so --force migrations and
            # re-runs actually pick up the newly-written unit before readiness probing.
            restart_error = None
            try:
                restart_proc = systemd.restart()
            except subprocess.TimeoutExpired as exc:
                # systemctl can outlive our client-side wait while the service still becomes
                # healthy. Keep the diagnostic, then let the /health fingerprint decide.
                restart_proc = None
                restart_error = _timeout_detail("systemctl restart", exc)
        except Exception as exc:  # pragma: no cover - environment dependent
            return {"ok": False, "action": "setup", "error": f"failed to start service: {exc}"}
        service_status = systemd.status()
        if restart_proc is not None and restart_proc.returncode != 0:
            restart_error = _proc_failure_detail(restart_proc, f"systemctl restart exited {restart_proc.returncode}")
        if restart_error:
            service_status["restart_error"] = restart_error
        service_block = {
            "type": "systemd-user", "unit": str(unit_path), "name": systemd.SERVICE_NAME,
            "created_by_setup": True, "marker": manifest.marker_token(marker_id),
        }
        changed.append("service:systemd-user")
    elif svc_type == "launchd":
        plist_text = launchd.render_plist(
            rt["command"], p["bind"], p["port"], marker_id=marker_id, env_data_dir=p["env_data_dir"]
        )
        plist_path = launchd.write_plist(plist_text)
        launchd_errors: List[str] = []
        try:
            # Non-zero is benign when the agent simply was not loaded yet. Bootstrap and
            # the health probe below decide whether setup reached the desired state.
            launchd.bootout()
        except subprocess.TimeoutExpired as exc:
            # The command may continue unloading asynchronously. Try bootstrap anyway, then
            # rely on the health probe instead of leaving a written plist with no manifest.
            launchd_errors.append(_timeout_detail("launchctl bootout", exc))
        except Exception as exc:  # pragma: no cover - environment dependent
            return {"ok": False, "action": "setup", "error": f"failed to unload launchd agent: {exc}"}
        try:
            proc = launchd.bootstrap(plist_path)
            if proc.returncode != 0:
                launchd_errors.append(
                    "launchctl bootstrap: "
                    + _proc_failure_detail(proc, f"exit {proc.returncode}")
                )
        except subprocess.TimeoutExpired as exc:
            launchd_errors.append(_timeout_detail("launchctl bootstrap", exc))
        except Exception as exc:  # pragma: no cover - environment dependent
            return {"ok": False, "action": "setup", "error": f"failed to start launchd agent: {exc}"}
        service_status = launchd.status()
        if launchd_errors:
            service_status["start_error"] = "; ".join(launchd_errors)
        service_block = {
            "type": "launchd", "unit": str(plist_path), "name": launchd.LABEL,
            "created_by_setup": True, "marker": manifest.marker_token(marker_id),
        }
        changed.append("service:launchd")
    elif svc_type == "winsched":
        # A still-running instance of a previously registered task keeps holding the port,
        # and MultipleInstancesPolicy=IgnoreNew would swallow the fresh /Run — stop it
        # first (re-setup/upgrade path). /End on a non-running task is a no-op.
        try:
            if winsched.is_registered():
                winsched.end_task()
        except Exception:
            pass
        # /End is a request, not a guarantee: the stopped pythonw instance can still
        # be listening when the replacement is registered and /Run fires. Read the
        # PREVIOUS manifest (the new one is recorded only after the service is up) to
        # learn whether this exact port was ours — only then may a lingering
        # own-runtime holder be hard-killed; a foreign occupant is never touched.
        prev_man = manifest.read_manifest() or {}
        own_port = (
            (prev_man.get("service") or {}).get("type") == "winsched"
            and prev_man.get("port") == p["port"]
        )
        kill_names = _runtime_holder_names(p.get("runtime")) if own_port else None
        expected_exe = _task_interpreter(p.get("runtime")) if own_port else None
        verdict, holder = _classify_port_holder(p["port"], kill_names)
        if verdict == "foreign":
            who = f" (held by {holder[1]}, PID {holder[0]})" if holder else ""
            return {
                "ok": False, "action": "setup",
                "error": (
                    f"service did not start: port {p['port']} is occupied by a process that is "
                    f"not the previous service{who}; free the port (stop the holding process) "
                    "and re-run `tokdash setup`."
                ),
            }
        if verdict == "ours":
            release_error = _wait_for_port_release(
                p["port"], kill_names=kill_names, expected_exe=expected_exe, initial_holder=holder,
            )
            if release_error:
                return {
                    "ok": False, "action": "setup",
                    "error": (
                        f"service did not start: {release_error}; the previous task was stopped "
                        "and the replacement was not registered - free the port (stop the holding "
                        "process) and re-run `tokdash setup`."
                    ),
                }
        task_text = winsched.render_task(
            rt["command"], p["bind"], p["port"], marker_id=marker_id, env_data_dir=p["env_data_dir"]
        )
        task_path = winsched.write_task(task_text)
        winsched_errors: List[str] = []
        try:
            # Non-zero is benign only in that `/F` already forces a clean replace; a genuine
            # failure here means the task never got registered at all.
            proc = winsched.create(task_path)
            if proc.returncode != 0:
                detail = _proc_failure_detail(proc, f"exit {proc.returncode}")
                if "Access is denied" in detail:
                    detail += (
                        " — this system refused the logon-trigger task registration for a "
                        "standard user; re-run `tokdash setup` from an elevated PowerShell"
                    )
                return {
                    "ok": False, "action": "setup",
                    "error": f"schtasks /Create failed: {detail}",
                }
        except subprocess.TimeoutExpired as exc:
            return {"ok": False, "action": "setup", "error": _timeout_detail("schtasks /Create", exc)}
        except Exception as exc:  # pragma: no cover - environment dependent
            return {"ok": False, "action": "setup", "error": f"failed to register Task Scheduler task: {exc}"}
        try:
            run_proc = winsched.run_now()
            if run_proc.returncode != 0:
                winsched_errors.append(
                    "schtasks /Run: " + _proc_failure_detail(run_proc, f"exit {run_proc.returncode}")
                )
        except subprocess.TimeoutExpired as exc:
            winsched_errors.append(_timeout_detail("schtasks /Run", exc))
        except Exception as exc:  # pragma: no cover - environment dependent
            return {"ok": False, "action": "setup", "error": f"failed to start Task Scheduler task: {exc}"}
        service_status = winsched.status()
        if winsched_errors:
            service_status["start_error"] = "; ".join(winsched_errors)
        service_block = {
            "type": "winsched", "unit": str(task_path), "name": winsched.TASK_NAME,
            "created_by_setup": True, "marker": manifest.marker_token(marker_id),
        }
        changed.append("service:winsched")

    # 3. Record the manifest (the revert contract).
    fit = detect.python_fitness(rt.get("python"))
    man = manifest.build_manifest(
        install_method=rt["install_method"],
        runtime_kind=rt["kind"],
        runtime_command=rt["command"],
        runtime_owned_by_setup=rt["owned_by_setup"],
        python_path=rt.get("python") or "",
        python_version=fit.get("version") or "",
        service=service_block,
        runtime_marker=str(paths.runtime_marker_path()) if rt["owned_by_setup"] else None,
        data_dir=p["data_dir"],
        bind=p["bind"],
        port=p["port"],
    )
    manifest.write_manifest(man)
    changed.append("manifest")

    result = {
        "ok": True,
        "action": "setup",
        "url": p["url"],
        "bind": p["bind"],
        "port": p["port"],
        "runtime_kind": rt["kind"],
        "runtime_command": rt["command"],
        "service": service_status,
        "manifest": str(paths.manifest_path()),
        "changed": changed,
        "notes": p.get("notes", []),
        "warnings": p.get("warnings", []),
    }
    if svc_type == "systemd-user":
        mismatch = _systemd_fragment_mismatch(systemd.SERVICE_NAME, service_block["unit"] if service_block else "")
        if mismatch:
            result.update({
                "ok": False,
                "error": (
                    f"systemd loaded {systemd.SERVICE_NAME}.service from {mismatch}, not "
                    f"{service_block['unit']}. This usually means another tokdash.service "
                    "is already installed; setup did not verify the new service."
                ),
            })
            return result
    if svc_type in {"systemd-user", "launchd", "winsched"}:
        service_up = winsched.is_running if svc_type == "winsched" else None
        service_desc = f"the Task Scheduler task {winsched.TASK_NAME}" if svc_type == "winsched" else "the service"
        expected_holders = _runtime_holder_names(p.get("runtime")) if svc_type == "winsched" else None
        readiness = _wait_for_service_ready(
            p["bind"], p["port"], service_up=service_up, service_desc=service_desc,
            expected_holders=expected_holders,
        )
        result["readiness"] = readiness
        if not readiness.get("ok"):
            result.update({"ok": False, "error": readiness.get("error")})
    return result


# --- doctor ---------------------------------------------------------------------


def cmd_doctor(opts: Options) -> int:
    # Diagnose the port setup actually recorded, not the bare default — setup may have
    # auto-picked a free port (§11) and the service is bound there (Codex F3).
    pre = manifest.read_manifest()
    port = opts.port or (pre or {}).get("port") or DEFAULT_PORT
    detection = detect.detect_all(int(port))
    man = detection.get("manifest")
    if man and man.get("bind"):
        detection["port"] = detect.probe_port(int(port), host=_probe_host_for_bind(man["bind"]))
    fit = detection["python"]

    issues: List[str] = []
    # Data-dir / ExecStart mismatch: a unit still pointing at the wrong data dir (§10.1).
    if man and man.get("data_dir") and man["data_dir"] != detection["data_dir"]:
        issues.append(
            f"manifest data_dir {man['data_dir']} != resolved {detection['data_dir']} "
            "(TOKDASH_DATA_DIR changed since setup)."
        )
    if not fit.get("fit"):
        issues.append(f"Python is not fit: {fit.get('reason')}")

    service_info = _doctor_service(man, detection)
    _append_service_issues(issues, man, service_info, detection)

    usage_db = _doctor_usage_db()
    _append_usage_db_issues(issues, usage_db)

    from .. import __version__

    report = {
        "ok": not issues,
        "action": "doctor",
        "version": __version__,
        "os": detection["os"],
        "python": {"version": fit.get("version"), "fit": fit.get("fit"), "reason": fit.get("reason")},
        "systemd_user": detection["systemd_user"],
        "launchd": detection.get("launchd"),
        "winsched": detection.get("winsched"),
        "data_dir": detection["data_dir"],
        "manifest_present": man is not None,
        "install_method": (man or {}).get("install_method"),
        "runtime_kind": (man or {}).get("runtime_kind"),
        "service": service_info,
        "port": detection["port"],
        "update_check": _doctor_update_check(),
        "quota": _doctor_quota(),
        "usage_db": usage_db,
        "issues": issues,
    }

    if opts.json:
        _print_json(report)
    else:
        _print_doctor_human(report)
    return EXIT_OK if report["ok"] else EXIT_FAIL


def _doctor_service(man: Optional[Dict[str, Any]], detection: Dict[str, Any]) -> Dict[str, Any]:
    service = (man or {}).get("service") or {}
    existing = detection["existing_service"]
    unit = (
        service.get("unit")
        or existing.get("systemd_unit")
        or existing.get("launchd_plist")
        or existing.get("winsched_task")
    )
    stype = service.get("type")
    info: Dict[str, Any] = {"type": stype, "unit": unit, "present": bool(unit and Path(unit).is_file())}
    if stype == "systemd-user" and detection["systemd_user"]:
        loaded = systemd.fragment_path()
        info.update({
            "enabled": systemd.is_enabled(),
            "active": systemd.is_active(),
            "fragment_path": loaded,
            "fragment_matches_unit": bool(loaded and unit and _same_path(loaded, unit)),
        })
    elif stype == "launchd" and detection.get("launchd"):
        loaded = launchd.is_loaded()
        info.update({"enabled": loaded, "active": loaded})
    elif stype == "winsched" and detection.get("winsched"):
        registered = winsched.is_registered()
        info.update({"enabled": registered, "active": winsched.is_running() if registered else False})
    return info


def _append_service_issues(issues: List[str], man: Optional[Dict[str, Any]], service: Dict[str, Any], detection: Dict[str, Any]) -> None:
    if not man:
        port = detection.get("port") or {}
        if service.get("present"):
            detail = f"{service.get('unit')} exists but no Tokdash setup manifest is present."
            if port.get("open") and not port.get("is_tokdash"):
                detail += (
                    " The default port is also occupied by a process that does not expose "
                    "Tokdash's /health fingerprint; restart your upgraded Tokdash service, "
                    "or run `tokdash setup --force` if you want onboarding to manage it."
                )
            else:
                detail += " `tokdash setup` will not overwrite it unless you pass --force."
            issues.append(detail)
        elif port.get("open") and not port.get("is_tokdash"):
            issues.append(
                f"port {port.get('port')} is occupied by something that does not expose "
                "Tokdash's /health fingerprint."
            )
        return
    stype = service.get("type")
    if stype not in {"systemd-user", "launchd", "winsched"}:
        return
    if not service.get("present"):
        issues.append(f"{stype} service unit is recorded in the manifest but the file is missing: {service.get('unit')}")
        return
    if stype == "systemd-user":
        if not detection.get("systemd_user"):
            issues.append("systemd user services are unavailable, but the manifest records a systemd service.")
            return
        loaded = service.get("fragment_path")
        if loaded and not service.get("fragment_matches_unit"):
            issues.append(
                f"systemd service name resolves to {loaded}, not the manifest unit {service.get('unit')}."
            )
    elif stype == "winsched" and not detection.get("winsched"):
        issues.append("Task Scheduler (schtasks) is unavailable, but the manifest records a winsched service.")
        return
    port = detection.get("port") or {}
    if "active" in service and not service.get("active"):
        detail = f"{stype} service is not active."
        if stype == "winsched" and port.get("open") and port.get("is_tokdash"):
            holder = detect.port_holder_process(port.get("port"))
            if holder:
                detail += (
                    f" Port {port.get('port')} is still answered by {holder}, which the task is "
                    "not running - a stale instance outlived the last `tokdash setup`. Re-run "
                    "`tokdash setup` to stop the leftover and restart the service."
                )
        issues.append(detail)
    if service.get("active") and not port.get("is_tokdash"):
        if port.get("open"):
            issues.append(f"service is active, but port {port.get('port')} is occupied by something other than Tokdash.")
        else:
            issues.append(f"service is active, but Tokdash is not answering on port {port.get('port')}.")


def _doctor_update_check() -> Dict[str, Any]:
    # Opt-in only: never touches the network unless the user enabled update checks (§14).
    if not updatecheck.is_enabled():
        return {"enabled": False}
    from .. import __version__

    return {"enabled": True, **updatecheck.check(__version__)}


def _doctor_usage_db() -> Dict[str, Any]:
    """Usage-database schema state for `tokdash doctor`.

    Deliberately does NOT open the database through ``UsageEntryStore``: that path
    migrates on connect, and doctor has to be able to *report* a database written
    by a newer build without touching it. A read-only URI connection and a single
    ``meta`` lookup keep this diagnostic side-effect free.
    """
    try:
        import sqlite3
        from contextlib import closing

        from ..clientpaths import usage_db_path
        from ..usage_store import (
            SCHEMA_VERSION,
            persistent_usage_db_enabled,
            read_stored_schema_version,
        )
    except Exception:
        return {"available": False}

    path = usage_db_path()
    info: Dict[str, Any] = {
        "available": True,
        "enabled": persistent_usage_db_enabled(),
        "supported_schema": int(SCHEMA_VERSION),
        "path": str(path),
        "present": path.exists(),
    }
    if not info["present"]:
        return info
    try:
        # as_uri() percent-escapes the path and emits the drive-letter form
        # Windows needs. Interpolating into "file:{path}" instead lets a `?`, `#`
        # or `%` in a data dir terminate the path early and silently open a
        # *different* file (or none), which a diagnostic must never do.
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            info["stored_schema"] = read_stored_schema_version(conn)
    except Exception as exc:
        info["error"] = str(exc)
    return info


def _append_usage_db_issues(issues: List[str], usage_db: Dict[str, Any]) -> None:
    if not usage_db.get("available") or not usage_db.get("enabled"):
        # TOKDASH_USAGE_DB=0: nothing reads the file, so its schema cannot affect
        # a single request. Reporting it would fail doctor over a dormant file.
        return
    if not usage_db.get("present"):
        return
    if usage_db.get("error"):
        # Enabled but unreadable is a real fault: every cached read goes through
        # this file. Printing "unreadable" while doctor still exits 0 is exactly
        # the silent degradation this whole change exists to remove.
        issues.append(
            f"usage database at {usage_db.get('path')} could not be inspected: "
            f"{usage_db['error']}"
        )
        return
    stored = usage_db.get("stored_schema")
    supported = usage_db.get("supported_schema")
    if stored is None or supported is None:
        return
    if int(stored) > int(supported):
        issues.append(
            f"usage database schema {stored} is newer than this build supports "
            f"({supported}) — every cached read fails until the versions match. "
            "Run `tokdash update`, then restart any other Tokdash process using "
            f"{usage_db.get('path') or 'this data directory'}."
        )


def _doctor_quota() -> Dict[str, Any]:
    """Quota tracking state for `tokdash doctor` (read-only; never touches the network)."""
    try:
        from ..sources.quota import config as quota_config
        from ..sources.quota import last_poll_at
    except Exception:
        return {"available": False}

    interval_seconds, interval_source = quota_config.effective_poll_interval()
    report: Dict[str, Any] = {
        "available": True,
        "enabled": quota_config.quota_tracking_enabled(),
        "config_enabled": quota_config.quota_config_enabled(),
        "kill_switch": quota_config.quota_poll_killed(),
        "consent": quota_config.read_quota_config(),
        "interval_seconds": interval_seconds,
        "interval_source": interval_source,
        "poll_interval_minutes": quota_config.read_poll_interval_minutes()
        or quota_config.DEFAULT_POLL_INTERVAL_MINUTES,
        "last_poll_at": None,
        "snapshots": None,
    }
    try:
        from ..usage_store import UsageEntryStore, persistent_usage_db_enabled

        if persistent_usage_db_enabled():
            store = UsageEntryStore()
            report["last_poll_at"] = last_poll_at(store)
            report["snapshots"] = int(store.status().get("quota_snapshots") or 0)
    except Exception:
        pass
    return report


# --- update ---------------------------------------------------------------------

# How often a long-running terminal `tokdash update` refreshes its job heartbeat.
_CLI_HEARTBEAT_SECONDS = 20


def cmd_update(opts: Options) -> int:
    """Upgrade the runtime in place per the recorded install method (§14).

    Ownership does NOT gate update — the user explicitly asked to upgrade — but the method
    must be one we can drive in place (pipx / managed venv). An ``existing`` interpreter
    (unknown package manager) or a missing manifest only prints guidance and never mutates.

    The run is recorded in the shared update journal and holds the shared update lock, so
    a concurrent dashboard apply attaches to the live job instead of double-applying.
    ``--to X.Y.Z`` pins the exact release (same builder the dashboard helper uses).
    """
    man = manifest.read_manifest()
    method = (man or {}).get("install_method")
    service = (man or {}).get("service") or {}
    venv_python = (man or {}).get("python_path") or str(paths.managed_venv_python())
    runtime_command = list((man or {}).get("runtime_command") or [])

    target = (getattr(opts, "to_version", None) or "").strip() or None
    if target is not None:
        from .. import __version__ as running
        if not update_mechanics.valid_target_version(target):
            return _update_guidance(opts, f"--to {opts.to_version!r} is not a plain release version (e.g. `tokdash update --to 2.7.0`).")
        if not updatecheck._is_newer(target, running):
            return _update_guidance(opts, f"--to v{target} is not newer than the running v{running}.")

    if method == "pipx":
        # A pinned target installs through the pipx venv's own pip (``pipx upgrade`` has
        # no version selector); the unpinned path keeps using the pipx front-end.
        if target is None and not detect.find_pipx():
            return _update_guidance(opts, "pipx is recorded but not on PATH; run `pipx upgrade tokdash` yourself.")
        cmd = update_mechanics.install_argv("pipx", venv_python, target)
        if cmd is None:
            return _update_guidance(opts, "pipx is recorded but no interpreter is recorded to upgrade in place.")
    elif method == "managed-venv":
        cmd = update_mechanics.install_argv("managed-venv", venv_python, target)
        if cmd is None:
            return _update_guidance(opts, "A managed venv is recorded but no interpreter is recorded to upgrade in place.")
    elif method is None:
        return _update_guidance(
            opts,
            "No setup manifest found; run `tokdash setup` first, or upgrade the way you installed "
            "Tokdash (e.g. `pipx upgrade tokdash` or `pip install -U tokdash`).",
        )
    else:
        # "existing" (unknown package manager) or "binary" (deferred): never upgrade an
        # interpreter/install setup did not create.
        return _update_guidance(
            opts,
            f"Tokdash runs from a {method!r} runtime that setup did not create; upgrade it the way "
            "you installed it (e.g. `pipx upgrade tokdash`, `pip install -U tokdash`, or conda).",
        )

    service_type = service.get("type")
    restart_managed = service_type in {"systemd-user", "launchd", "winsched"}
    # Fallback must be service-type aware: the launchd label is com.tokdash.tokdash, not
    # "tokdash" — a literal-"tokdash" fallback would print a remediation command targeting a
    # non-existent agent. `or` (not dict.get default) so a manifest with name present-but-None
    # (hand-edited/corrupt) also degrades to the safe default instead of "...restart None".
    if service_type == "launchd":
        default_name = launchd.LABEL
    elif service_type == "winsched":
        default_name = winsched.TASK_NAME
    else:
        default_name = systemd.SERVICE_NAME
    service_name = service.get("name") or default_name

    if opts.dry_run:
        # Use the SAME `has_managed_service` key as the live result below so a bundler reading
        # the --json output sees one stable schema across dry-run and apply.
        payload = {"ok": True, "action": "update", "install_method": method, "command": cmd,
                   "target_version": target,
                   "has_managed_service": restart_managed, "service_type": service_type, "dry_run": True}
        if opts.json:
            _print_json(payload)
        else:
            print(f"Would run: {' '.join(cmd)}")
            if restart_managed:
                if service_type == "launchd":
                    print(f"Would restart: launchctl kickstart -k gui/$(id -u)/{service_name}")
                elif service_type == "winsched":
                    print(f"Would stop the task, wait for the service port to release, and re-run it: schtasks /End /TN {service_name} & schtasks /Run /TN {service_name}")
                else:
                    print(f"Would restart: systemctl --user restart {service_name}")
        return EXIT_OK

    # --- shared journal + lock (feasibility §6.1) ---------------------------------
    # Same lock the dashboard helper holds for its whole apply: a live job means an
    # updater is mid-flight, so attach (exit 0, explain) instead of racing it. Journal
    # failures (read-only state dir …) degrade to the pre-journal behavior, never to a
    # refusal of the terminal verb the user explicitly ran.
    # Probe the running version once: it is both the journal's ``from_version`` and the
    # report's ``version_before`` — a second probe could straddle a concurrent upgrade
    # and make the two disagree.
    version_before = _runtime_tokdash_version(runtime_command, venv_python)

    stack = None
    job_id = None
    try:
        existing = update_jobs.latest_job()
        if existing and existing.get("phase") not in update_jobs.TERMINAL_PHASES and not update_jobs.is_stale(existing):
            return _update_guidance(
                opts,
                f"An update is already running (job {existing.get('id')}, phase {existing.get('phase')}). "
                "The dashboard shows its progress; nothing to do here.",
            )
        job, created = update_jobs.create_job(
            to_version=target,
            from_version=version_before,
            trigger="cli",
            install_argv=list(cmd),
            service_type=service_type,
            service_name=service_name,
            service_marker=service.get("marker"),
            python_path=str((man or {}).get("python_path") or venv_python),
            usage_db=str(paths.usage_db_path()),
        )
        if not created:
            return _update_guidance(
                opts,
                f"An update is already running (job {job.get('id')}). Attached to it; nothing to do here.",
            )
        job_id = job["id"]
        stack = contextlib.ExitStack()
        stack.enter_context(update_jobs.with_update_lock())
    except Exception:
        stack = None
        job_id = None

    # The install can run for minutes while this process holds the update lock; keep
    # the job's heartbeat warm so a dashboard polling alongside does not declare the
    # live update "interrupted" (its stale-reconcile is non-blocking, but liveness
    # should be the truth, not the fallback).
    hb_stop = threading.Event()

    def _heartbeat_loop():
        # touch_heartbeat, not heartbeat: the main thread holds update.lock while it
        # blocks in the installer — this thread must tick without queueing on it.
        while not hb_stop.wait(_CLI_HEARTBEAT_SECONDS):
            try:
                update_jobs.touch_heartbeat(job_id)
            except Exception:
                pass

    hb_thread = None
    try:
        if job_id:
            try:
                update_jobs.set_phase(job_id, "installing")
            except Exception:
                pass
            hb_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
            hb_thread.start()
        result = _apply_cli_update(
            opts, cmd, method, service_type, restart_managed, service_name,
            venv_python, runtime_command, man, job_id=job_id, version_before=version_before,
        )
    finally:
        hb_stop.set()
        if hb_thread is not None:
            hb_thread.join(timeout=30)
        if stack is not None:
            try:
                stack.close()
            except Exception:
                pass

    if job_id:
        try:
            if result.get("ok"):
                update_jobs.set_phase(
                    job_id, "succeeded", failed_phase=None,
                    result_version=result.get("version_after"), message=None,
                )
            elif result.get("restart_failed"):
                update_jobs.set_phase(job_id, "failed", failed_phase="starting", message=result.get("restart_detail") or "service restart failed")
            else:
                update_jobs.set_phase(job_id, "failed", failed_phase="install", message=str(result.get("error") or "upgrade failed"))
        except Exception:
            pass

    return _emit_update_result(opts, result)


def cmd_update_enroll(opts: Options) -> int:
    """Mint a single-use pairing code for dashboard update enrollment (§5).

    Deliberately terminal-only: possession of a shell on the host is the proof that
    authorizes a browser to update this machine. The code is short-lived, single-use,
    and stored hashed; it works only on the exact configured dashboard origin.
    """
    from . import update_auth

    origin = update_auth.configured_origin()
    try:
        code = update_auth.create_pairing_code()
    except Exception as exc:
        _err(f"could not create pairing code: {exc}")
        return EXIT_FAIL
    if opts.json:
        _print_json({
            "ok": True, "action": "update-enroll", "code": code,
            "expires_in": update_auth.PAIR_TTL_SECONDS, "origin": origin,
        })
    else:
        print(f"Pairing code: {code}")
        print(f"Enter it once on the dashboard's update panel, within {update_auth.PAIR_TTL_SECONDS // 60} minutes.")
        if origin:
            print(f"It works only on the dashboard at {origin}.")
        else:
            print("NOTE: no update origin is configured yet (TOKDASH_UPDATE_ORIGIN env or")
            print('      "update_origin" in <data dir>/config.json), so remote enrollment is')
            print("      currently rejected. Set the exact HTTPS dashboard origin first, e.g.:")
            print('      {"update_origin": "https://your-host.tailnet.ts.net"}')
    return EXIT_OK


def _apply_cli_update(opts, cmd, method, service_type, restart_managed, service_name,
                      venv_python, runtime_command, man, job_id=None,
                      version_before=None) -> Dict[str, Any]:
    """The mutation body of ``cmd_update``, run under the shared update lock.

    ``version_before`` is the caller's single pre-update version probe (shared with the
    journal's ``from_version`` so the two can never disagree).
    """
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except Exception as exc:
        return {
            "ok": False,
            "action": "update",
            "install_method": method,
            "job_id": job_id,
            "version_before": version_before,
            "error": f"upgrade failed: {exc}",
        }
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-500:]
        return {
            "ok": False,
            "action": "update",
            "install_method": method,
            "job_id": job_id,
            "version_before": version_before,
            "error": detail or "upgrade failed",
        }
    version_after = _runtime_tokdash_version(runtime_command, venv_python)
    updated = (version_before != version_after) if version_before and version_after else None

    # The upgrade landed, but a managed service is still running the OLD code until it
    # restarts. A failed restart must NOT be reported as success — otherwise the dashboard
    # silently serves the old version and a bundler thinks the update fully applied.
    restarted = False
    restart_failed = False
    restart_detail: Optional[str] = None
    if restart_managed:
        if service_type == "launchd":
            if detect.launchd_available():
                # A hung/missing launchctl raises (TimeoutExpired/FileNotFoundError); treat
                # ANY failure as a failed restart so the user gets the remediation command
                # via _emit_update_result, never a raw traceback (the upgrade already landed).
                try:
                    restarted = launchd.kickstart().returncode == 0
                except Exception:
                    restarted = False
                restart_failed = not restarted
            else:
                restart_failed = True  # managed agent exists but launchctl is unreachable
        elif service_type == "winsched":
            if detect.winsched_available():
                # Mirrors the launchd arm: any failure (including a hung/missing schtasks)
                # is a failed restart, never a raw traceback. /End is a request, not a
                # kill (same premise as setup): wait for the port to actually release
                # before /Run, hard-killing a lingering own-runtime holder, or the fresh
                # instance dies with uvicorn's startup-failure code 3 on the stale
                # listener.
                try:
                    winsched.end_task(service_name)
                    restart_detail = None
                    man_port = (man or {}).get("port")
                    if man_port:
                        kill_names = _runtime_holder_names({"command": runtime_command})
                        expected_exe = _task_interpreter({"command": runtime_command})
                        verdict, holder = _classify_port_holder(int(man_port), kill_names)
                        if verdict == "foreign":
                            # A foreign occupant on the recorded port cannot be bound by the
                            # restarted task (it would die on "address in use"): fail the
                            # restart immediately with the reason instead of paying a
                            # release-wait timeout for a port we will never take.
                            who = f" (held by {holder[1]}, PID {holder[0]})" if holder else ""
                            restart_detail = (
                                f"port {man_port} is held by a process that is not the tokdash "
                                f"service{who}; the restarted task cannot bind it - stop the "
                                "occupant and re-run `tokdash update`"
                            )
                            restarted = False
                        elif verdict == "ours":
                            release_error = _wait_for_port_release(
                                int(man_port), kill_names=kill_names, expected_exe=expected_exe,
                                initial_holder=holder,
                            )
                            if release_error:
                                restart_detail = release_error
                                restarted = False
                            else:
                                restarted = winsched.run_now(service_name).returncode == 0
                        else:
                            restarted = winsched.run_now(service_name).returncode == 0
                    else:
                        restarted = winsched.run_now(service_name).returncode == 0
                except Exception:
                    restarted = False
                    restart_detail = None
                restart_failed = not restarted
            else:
                restart_failed = True  # managed task exists but schtasks is unreachable
        elif detect.systemd_user_available():
            try:
                restarted = systemd.restart(service_name).returncode == 0
            except Exception:
                restarted = False
            restart_failed = not restarted
        else:
            restart_failed = True  # a managed service exists but systemd is unreachable

    return {
        "ok": not restart_failed,
        "action": "update",
        "install_method": method,
        "job_id": job_id,
        "command": cmd,
        "version_before": version_before,
        "version_after": version_after,
        "updated": updated,
        "has_managed_service": restart_managed,
        "service_type": service_type,
        "service_name": service_name,
        "service_restarted": restarted,
        "restart_failed": restart_failed,
        "restart_detail": restart_detail,
    }


def _runtime_tokdash_version(runtime_command: List[str], python_path: str = "") -> Optional[str]:
    """Return the Tokdash version for a recorded runtime, or None if it cannot be read."""
    cmd = list(runtime_command or [])
    if not cmd and python_path:
        cmd = [python_path, "-m", "tokdash"]
    if not cmd:
        return None
    try:
        proc = subprocess.run(cmd + ["--version"], capture_output=True, text=True, timeout=20)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    text = (proc.stdout or proc.stderr or "").strip()
    match = re.search(r"\btokdash\s+([^\s]+)", text, flags=re.I)
    if match:
        return match.group(1)
    match = re.search(r"\b\d+(?:\.\d+)+(?:[a-zA-Z0-9_.+-]*)?\b", text)
    return match.group(0) if match else None


def _update_guidance(opts: Options, message: str) -> int:
    # Known-but-unmanageable or unknown method: report, never mutate. Exit 0 — nothing is
    # wrong, there is just nothing safe to upgrade automatically.
    if opts.json:
        _print_json({"ok": True, "action": "update", "updated": False, "reason": message})
    else:
        print(message)
    return EXIT_OK


def _emit_update_result(opts: Options, result: Dict[str, Any]) -> int:
    if opts.json:
        _print_json(result)
    elif result.get("ok"):
        before = result.get("version_before")
        after = result.get("version_after")
        method = result.get("install_method")
        if before and after and before == after:
            print(f"Tokdash is already at {after} via {method}.")
        elif before and after:
            print(f"Updated Tokdash via {method}: {before} -> {after}.")
        elif after:
            print(f"Updated Tokdash via {method}: now {after}.")
        else:
            print(f"Updated Tokdash via {method}.")
        if result.get("service_restarted"):
            print("  • restarted the background service")
        elif not result.get("has_managed_service"):
            print("  • no managed service to restart")
    elif result.get("restart_failed"):
        # The package upgraded but the long-running service did not restart. Give the
        # platform-correct restart command (systemctl on Linux, launchctl on macOS).
        name = result.get("service_name", "tokdash")
        if result.get("service_type") == "launchd":
            cmd = f"launchctl kickstart -k gui/$(id -u)/{name}"
        elif result.get("service_type") == "winsched":
            cmd = f"schtasks /End /TN {name} & schtasks /Run /TN {name}"
        else:
            cmd = f"systemctl --user restart {name}"
        before = result.get("version_before")
        after = result.get("version_after")
        version = f" ({before} -> {after})" if before and after and before != after else (
            f" (still {after})" if after else ""
        )
        print(f"Upgrade command completed via {result.get('install_method')}{version}, but the service restart FAILED —")
        if result.get("restart_detail"):
            print(f"  ({result.get('restart_detail')})")
        print(f"  the service is still running the old code. Run: {cmd}")
    else:
        print(f"Update failed: {result.get('error')}")
    return EXIT_OK if result.get("ok") else EXIT_FAIL


# --- uninstall ------------------------------------------------------------------


def cmd_uninstall(opts: Options) -> int:
    detection = detect.detect_all(opts.port or DEFAULT_PORT)
    interactive = not opts.auto and not opts.yes and not opts.dry_run and detection["tty"]

    # Plan first so blockers (e.g. an unmarked unit needing --force) surface BEFORE we
    # ask the user any questions — no point prompting for decisions the plan won't reach.
    p = plan.build_uninstall_plan(opts, detection)

    if p["blockers"]:
        _emit_plan(p, opts)
        for b in p["blockers"]:
            _err(b)
        return EXIT_FAIL

    if opts.dry_run:
        _emit_plan(p, opts)
        return EXIT_OK

    # Interactive wizard: ask the two decisions §12 says matter, then re-plan with them.
    if interactive:
        _uninstall_wizard(opts, detection)
        p = plan.build_uninstall_plan(opts, detection)

    if not p["steps"]:
        if opts.json:
            _print_json({"ok": True, "action": "uninstall", "changed": [], "notes": p.get("notes", [])})
        else:
            print("Nothing to revert.")
            for n in p.get("notes", []):
                print(f"  • {n}")
        return EXIT_OK

    if not opts.auto and not opts.yes and not detection["tty"]:
        _emit_plan(p, opts)
        _err("Not a terminal and neither --auto nor --yes was given; nothing was changed.")
        return EXIT_NEEDS_CONFIRM

    if interactive:
        if not opts.json:
            _print_uninstall_human_plan(p)
        if not _confirm("Proceed with uninstall?", default=True):
            print("Aborted; nothing was changed.")
            return EXIT_FAIL

    result = _apply_uninstall(p, opts)
    _emit_result(result, opts)
    return EXIT_OK if result.get("ok") else EXIT_FAIL


def _uninstall_wizard(opts: Options, detection: Dict[str, Any]) -> None:
    """Ask the two decisions §12 mandates: keep the setup-owned runtime, and keep data."""
    man = detection.get("manifest")
    owned = bool((man or {}).get("runtime_owned_by_setup")) or (
        man is None and detect.managed_runtime_present()
    )
    if owned and not opts.keep_runtime:
        if not _confirm(f"Remove the setup-owned runtime at {paths.runtime_dir()}?", default=True):
            opts.keep_runtime = True
    if not opts.purge:
        if _confirm("Also delete usage history and config (cannot be undone)?", default=False):
            opts.purge = True


def _apply_uninstall(p: Dict[str, Any], opts: Options) -> Dict[str, Any]:
    changed: List[str] = []
    errors: List[str] = []
    kept_manifest = False
    # The manifest is readable until its own (last) step deletes it: the only reliable
    # source for the port the task served, used to verify the service process actually
    # stopped before reporting a clean uninstall.
    _un_man = manifest.read_manifest() or {}
    _uninstall_port = _un_man.get("port")
    _uninstall_holder_names = _runtime_holder_names({"command": _un_man.get("runtime_command") or []})
    _uninstall_expected_exe = _task_interpreter({"command": _un_man.get("runtime_command") or []})

    for step in p["steps"]:
        kind = step["kind"]
        try:
            if kind == "tailscale":
                # Exact targeted `off` recorded by setup — never `tailscale serve reset`.
                # This network command IS the entire revert (no local artifact to remove), so
                # a non-zero exit must be reported as failure — otherwise uninstall claims
                # success while the unauthenticated Serve exposure is still live (mirror of
                # how setup's tailscale.run_serve treats a failed `serve`).
                proc = subprocess.run(step["command"], capture_output=True, text=True, timeout=20)
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "").strip()
                    errors.append(f"tailscale: teardown failed (exit {proc.returncode}): {detail} — exposure may still be live; run `{' '.join(step['command'])}`")
                else:
                    changed.append("tailscale")
            elif kind == "service":
                name = step.get("name", "tokdash")
                if step.get("service_type") == "launchd":
                    if detect.launchd_available():
                        # `launchctl bootout` returns non-zero when the agent simply isn't
                        # loaded (benign — nothing to stop), so treat it as a failure ONLY
                        # if the agent is STILL loaded afterwards. A genuine "couldn't stop
                        # it" must abort BEFORE we unlink the plist (so a retry can still
                        # find it) and surface as an error — otherwise uninstall would report
                        # success while the unauthenticated service keeps running.
                        proc = launchd.bootout()  # stop + unload the agent
                        if proc.returncode != 0:
                            # Confirm the load state with a STRICT probe: a hung launchctl
                            # makes the confirmation time out too, and an unconfirmable state
                            # must fail CLOSED (assume still loaded) rather than fall through
                            # to unlink — otherwise a correlated hang reports a false success
                            # and deletes the manifest while the agent keeps running.
                            try:
                                still_loaded = launchd.is_loaded_strict()
                            except Exception:
                                still_loaded = True
                            if still_loaded:
                                detail = (proc.stderr or proc.stdout or "").strip()
                                raise OSError(
                                    "launchctl bootout failed and the agent is still loaded "
                                    f"(or its state could not be confirmed): {detail}"
                                )
                    unit = Path(step["unit"])
                    if unit.is_file():
                        unit.unlink()
                elif step.get("service_type") == "winsched":
                    if detect.winsched_available():
                        # `schtasks /Delete` returns non-zero when the task simply isn't
                        # registered (benign — nothing to remove), so treat it as a failure
                        # ONLY if the task is STILL registered afterwards. A genuine
                        # "couldn't delete it" must abort BEFORE we unlink our recorded XML
                        # (so a retry can still find it) and surface as an error — mirroring
                        # the launchd arm above.
                        # /Delete does not reliably stop a running instance (same
                        # /End-is-a-request premise as setup): stop it first and wait
                        # for the port to actually release, or uninstall can report a
                        # clean state while an orphan pythonw keeps serving. A lingering
                        # holder of our own runtime is hard-killed (the manifest records
                        # this port as ours); anything else is reported, not touched.
                        try:
                            winsched.end_task(name)
                        except Exception:
                            pass
                        if _uninstall_port:
                            # Wait (and risk an error) ONLY when the holder is provably
                            # our own runtime: a foreign occupant (e.g. the WSL relay on
                            # the recorded port) is not ours to stop, and failing the
                            # uninstall on it would loop forever on such machines.
                            verdict, holder = _classify_port_holder(
                                int(_uninstall_port), _uninstall_holder_names
                            )
                            if verdict == "ours":
                                release_error = _wait_for_port_release(
                                    int(_uninstall_port),
                                    kill_names=_uninstall_holder_names,
                                    expected_exe=_uninstall_expected_exe,
                                    initial_holder=holder,
                                )
                                if release_error:
                                    errors.append(
                                        f"service: {release_error} — the task was still removed; "
                                        "kill the holding process manually if the port stays busy"
                                    )
                        proc = winsched.delete(name)
                        if proc.returncode != 0:
                            try:
                                still_registered = winsched.is_registered_strict(name)
                            except Exception:
                                still_registered = True
                            if still_registered:
                                detail = (proc.stderr or proc.stdout or "").strip()
                                raise OSError(
                                    "schtasks /Delete failed and the task is still registered "
                                    f"(or its state could not be confirmed): {detail}"
                                )
                    unit = Path(step["unit"])
                    if unit.is_file():
                        unit.unlink()
                else:
                    if detect.systemd_user_available():
                        loaded = _systemd_fragment_mismatch(name, step["unit"])
                        if loaded:
                            # The name resolves to another unit (for example an older
                            # hand-written ~/.config/systemd/user/tokdash.service while a
                            # test wrote a temp XDG_CONFIG_HOME unit). Never run
                            # disable/restart operations against that foreign service name.
                            unit = Path(step["unit"])
                            if unit.is_file():
                                unit.unlink()
                            systemd.daemon_reload()
                            changed.append("service")
                            continue
                        # A non-zero exit is benign when there's simply nothing left to stop —
                        # e.g. the unit file was already removed by a prior partial uninstall
                        # (the planner still schedules this step to stop a possibly-loaded
                        # service), so `disable --now` returns "Unit file does not exist". Tell
                        # that apart from a real stop-job failure by confirming the active state
                        # with a STRICT probe; an unconfirmable probe (hung systemctl) fails
                        # CLOSED, mirroring the launchd arm above. Abort BEFORE unlinking so a
                        # still-running service is never left with its unit gone + manifest deleted.
                        proc = systemd.disable_now(name)
                        if proc.returncode != 0:
                            try:
                                still_active = systemd.is_active_strict(name)
                            except Exception:
                                still_active = True
                            if still_active:
                                detail = (proc.stderr or proc.stdout or "").strip()
                                raise OSError(
                                    f"systemctl --user disable --now {name} failed and the service is still "
                                    f"active (or its state could not be confirmed): {detail}"
                                )
                    unit = Path(step["unit"])
                    if unit.is_file():
                        unit.unlink()
                    if detect.systemd_user_available():
                        systemd.daemon_reload()
                changed.append("service")
            elif kind == "runtime":
                rt_dir = Path(step["path"])
                if rt_dir.is_dir():
                    # NOT ignore_errors: a failed removal must surface as an error (so ok is
                    # False and the manifest is preserved for retry) rather than be reported
                    # as success while the runtime tree survives on disk.
                    shutil.rmtree(rt_dir)
                    if rt_dir.exists():
                        raise OSError(f"runtime tree not fully removed: {rt_dir}")
                changed.append("runtime")
            elif kind == "data":
                _purge_data()
                changed.append("data")
            elif kind == "manifest":
                # The manifest is the ONLY record of how to retry failed steps (e.g. the exact
                # tailscale teardown command, which has no on-disk marker). If anything failed,
                # PRESERVE it so a re-run can retry — deleting it would strand the revert (the
                # exposure stays live and the next uninstall falsely reports success). Manifest
                # is the last planned step, so `errors` here reflects every prior step.
                if errors:
                    kept_manifest = True
                else:
                    manifest.remove_manifest()
                    changed.append("manifest")
        except Exception as exc:  # keep going; uninstall is partial-safe (§12.2)
            errors.append(f"{kind}: {exc}")

    return {
        "ok": not errors,
        "action": "uninstall",
        "changed": changed,
        "errors": errors,
        "manifest_kept_for_retry": kept_manifest,
        "kept": p.get("kept", []),
        "data_dir": p["data_dir"],
        "purged": opts.purge,
    }


def _purge_data() -> None:
    """Delete usage DB (+ sidecars), config, and the dashboard pricing override.

    The pricing override (``<data_dir>/pricing_db.json``) is user config that the round-2
    relocation moved under the data dir, so ``--purge`` must remove it too — otherwise
    edited pricing would survive a "delete usage history + config" teardown. Leaves a
    setup-owned runtime to its own step.
    """
    db = paths.usage_db_path()
    override = paths.pricing_db_override_path()
    targets = (
        db,
        Path(str(db) + "-wal"),
        Path(str(db) + "-shm"),
        Path(str(db) + ".lock"),
        paths.config_path(),
        override,
        override.with_suffix(override.suffix + ".tmp"),  # crashed-write sidecar from update_pricing_db
    )
    # Verify removal instead of swallowing failures: a target still present after the unlink
    # attempt (busy/locked/permission-denied) must surface as an error so the caller records
    # it (ok:false + manifest preserved), mirroring the runtime step's post-rmtree check —
    # otherwise --purge would claim "deleted usage history + config" while files survive.
    failed: List[str] = []
    for path in targets:
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass  # re-checked below; only a still-present file is a real failure
        if path.exists():  # follows symlinks; ENOENT (already gone) is the idempotent success
            failed.append(str(path))
    if failed:
        hint = ""
        db_held = {str(db), str(db) + "-wal", str(db) + "-shm", str(db) + ".lock"}
        if db_held & set(failed):
            # On Windows a running dashboard holds the usage DB open without
            # FILE_SHARE_DELETE, so the unlink above fails for exactly these files.
            hint = " — a running `tokdash serve` holds the usage database open; stop it and retry"
        raise OSError("could not purge (still present): " + ", ".join(failed) + hint)


# --- output ---------------------------------------------------------------------


def _color_enabled() -> bool:
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    try:
        return sys.stdout.isatty()
    except Exception:
        return False


def _style(text: str, code: str) -> str:
    if not _color_enabled():
        return text
    return f"\033[{code}m{text}\033[0m"


def _bold(text: str) -> str:
    return _style(text, "1")


def _ok(text: str) -> str:
    return _style(text, "32")


def _warn(text: str) -> str:
    return _style(text, "33")


def _bad(text: str) -> str:
    return _style(text, "31")


def _accent(text: str) -> str:
    return _style(text, "36")


def _emit_plan(p: Dict[str, Any], opts: Options) -> None:
    if opts.json:
        _print_json({**p, "dry_run": True})
    elif p["action"] == "setup":
        _print_setup_human_plan(p)
    else:
        _print_uninstall_human_plan(p)


def _emit_result(result: Dict[str, Any], opts: Options) -> None:
    if opts.json:
        _print_json(result)
    elif result["action"] == "setup":
        _print_setup_result(result)
    else:
        _print_uninstall_result(result)


def _print_json(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _print_setup_human_plan(p: Dict[str, Any]) -> None:
    print(_accent(_bold(_t("Tokdash setup plan"))) + "\n")
    ownership = _t("setup-owned") if p["runtime"]["owned_by_setup"] else _t("kept on uninstall")
    _print_label_rows([
        (_t("URL:"), _accent(p["url"])),
        (_t("Runtime:"), f"{p['runtime']['kind']} ({ownership})"),
        (_t("Service:"), p["service"]["type"]),
        (_t("Data dir:"), p["data_dir"]),
    ], indent="  ", min_width=10, bold=True)
    if p["changes"]:
        print(f"\n  {_ok(_t('Will:'))}")
        for c in p["changes"]:
            print(f"    {_ok('•')} {c}")
    if p.get("blocked_changes"):
        print(f"\n  {_bad(_t('Blocked'))} " + _t("(will NOT run until the issues below are resolved):"))
        for c in p["blocked_changes"]:
            print(f"    {_bad('•')} {c}")
    _print_advisories(p)


def _print_label_rows(
    rows: List[Tuple[str, str]], *, indent: str, min_width: int, bold: bool = False
) -> None:
    """Print ``label value`` rows with the values in one column.

    Labels are translated, and a CJK character takes two terminal columns, so the column
    is measured in display width rather than ``len``. ``min_width`` keeps the English
    layout exactly as it was before the labels were translated.
    """
    width = max(min_width, max(setup_i18n.display_width(label) for label, _ in rows) + 1)
    for label, value in rows:
        shown = _bold(label) if bold else label
        print(f"{indent}{shown}{' ' * (width - setup_i18n.display_width(label))}{value}")


def _print_setup_result(r: Dict[str, Any]) -> None:
    if not r.get("ok"):
        print(_bad(_t("Setup failed: {error}", error=r.get("error"))))
        return
    svc = r.get("service", {})
    tailnet_url = r.get("tailscale_url")
    manage: List[Tuple[str, str]] = []
    if svc.get("type") == "systemd-user":
        print(_ok(_bold(_t("Tokdash is running as a user service."))) + "\n")
        manage = [
            (_t("Status:"), f"systemctl --user status {svc['name']} --no-pager"),
            (_t("Logs:"), f"journalctl --user -u {svc['name']} -f"),
            (_t("Restart:"), f"systemctl --user restart {svc['name']}"),
        ]
    elif svc.get("type") == "launchd":
        print(_ok(_bold(_t("Tokdash is running as a launchd user agent."))) + "\n")
        manage = [
            (_t("Status:"), f"launchctl print gui/$(id -u)/{svc['name']}"),
            (_t("Restart:"), f"launchctl kickstart -k gui/$(id -u)/{svc['name']}"),
        ]
    elif svc.get("type") == "winsched":
        print(_ok(_bold(_t("Tokdash is running as a Windows Task Scheduler task."))) + "\n")
        manage = [
            (_t("Status:"), f"schtasks /Query /TN {svc['name']} /V"),
            (_t("Restart:"), f"schtasks /End /TN {svc['name']} & schtasks /Run /TN {svc['name']}"),
        ]
    if manage:
        _print_open_targets(r["url"], tailnet_url)
        print(f"\n  {_bold(_t('Manage:'))}")
        _print_label_rows([*manage, (_t("Remove:"), "tokdash uninstall")], indent="    ", min_width=10)
    else:
        # Match the recorded port/bind exactly — setup may have auto-picked a free port,
        # so a bare `tokdash serve` (which defaults to 55423) would bind elsewhere.
        serve_cmd = "tokdash serve"
        if r["bind"] != "127.0.0.1":
            serve_cmd += f" --bind {r['bind']}"
        if r["port"] != DEFAULT_PORT:
            serve_cmd += f" --port {r['port']}"
        print(_ok(_bold(_t("Tokdash setup recorded."))) + "\n")
        _print_open_targets(r["url"], tailnet_url)
        print()
        _print_label_rows(
            [(_t("Run:"), serve_cmd), (_t("Remove:"), "tokdash uninstall")], indent="  ", min_width=10, bold=True
        )
    for n in _setup_result_notes(r):
        print(f"  {_ok('•')} {n}")
    for w in r.get("warnings", []):
        print(f"  {_warn('⚠')} {w}")


def _print_open_targets(local_url: str, tailnet_url: Optional[str] = None) -> None:
    print(f"  {_bold(_t('Open:'))}")
    rows = [(_t("Local:"), _accent(local_url))]
    if tailnet_url:
        rows.append((_t("Tailnet:"), _accent(tailnet_url)))
    else:
        rows.append((_t("Remote:"), _t("use the Tailscale Serve command below, or use SSH forwarding")))
    _print_label_rows(rows, indent="    ", min_width=9)


def _setup_result_notes(r: Dict[str, Any]) -> List[str]:
    notes = list(r.get("notes", []))
    if r.get("tailscale_url"):
        # The plan's remote-access hint, in whichever language the plan was printed in.
        prefix = _t(plan.REMOTE_ACCESS_PREFIX)
        notes = [n for n in notes if not n.startswith(prefix)]
    return notes


def _print_uninstall_human_plan(p: Dict[str, Any]) -> None:
    src = p["manifest_path"] if p["have_manifest"] else "no manifest (conservative fallback)"
    print(f"Reverting Tokdash setup ({src})\n")
    for r in p["removed"]:
        print(f"  ✗ {r}")
    for c in p.get("blocked_changes", []):
        print(f"  ⨯ BLOCKED: would remove {c}")
    for k in p["kept"]:
        print(f"  • keep {k}")
    for n in p.get("notes", []):
        print(f"  • {n}")


def _print_uninstall_result(r: Dict[str, Any]) -> None:
    if r.get("ok"):
        print("Tokdash background service removed. Python was not touched.")
    else:
        print("Uninstall finished with errors:")
        for e in r.get("errors", []):
            print(f"  ✗ {e}")
    for k in r.get("kept", []):
        print(f"  • kept {k}")


def _print_doctor_human(r: Dict[str, Any]) -> None:
    mark = _ok("✓") if r["ok"] else _bad("✗")
    title = _ok(_bold("Tokdash doctor")) if r["ok"] else _bad(_bold("Tokdash doctor"))
    print(f"{mark} {title}\n")
    print(f"  Version:      {r.get('version') or 'unknown'}")
    print(f"  OS:           {r['os']}")
    py = r["python"]
    print(f"  Python:       {py['version']} ({'fit' if py['fit'] else 'UNFIT: ' + str(py['reason'])})")
    if r["os"] == "macos":
        print(f"  launchd:      {'available' if r.get('launchd') else 'unavailable'}")
    elif r["os"] == "windows":
        print(f"  Task Scheduler: {'available' if r.get('winsched') else 'unavailable'}")
    else:
        print(f"  systemd user: {'available' if r['systemd_user'] else 'unavailable'}")
    print(f"  Data dir:     {r['data_dir']}")
    print(f"  Install:      {r['install_method'] or 'no manifest (setup not run)'}")
    svc = r["service"]
    if svc.get("unit"):
        state = []
        if "active" in svc:
            state.append("active" if svc["active"] else "inactive")
        if "enabled" in svc:
            state.append("enabled" if svc["enabled"] else "disabled")
        print(f"  Service:      {svc['unit']} ({', '.join(state) or ('present' if svc['present'] else 'missing')})")
    port = r["port"]
    if port.get("open"):
        who = "Tokdash" if port.get("is_tokdash") else "another app"
        print(f"  Port {port['port']}:    in use by {who}")
    else:
        print(f"  Port {port['port']}:    free")
    uc = r.get("update_check", {})
    if uc.get("enabled"):
        if uc.get("error"):
            print(f"  Updates:      check failed ({uc['error']})")
        elif uc.get("update_available"):
            print(f"  Updates:      {uc.get('latest')} available (you have {uc.get('current')}) — run `tokdash update`")
        else:
            print(f"  Updates:      up to date ({uc.get('current')})")
    q = r.get("quota", {})
    if q.get("available"):
        state = "on" if q.get("enabled") else "off"
        if q.get("kill_switch"):
            state += ", TOKDASH_QUOTA_POLL=0 kill switch"
        elif not q.get("config_enabled"):
            state += ", disabled in config"
        print(f"  Quota:        {state}")
        consent = q.get("consent") or {}
        on = [key for key, value in consent.items() if value]
        print(f"  Quota network:{' ' + ', '.join(on) if on else ' none (local-only)'}")
        minutes = q.get("interval_seconds", 0) // 60
        print(f"  Quota poll:   every {minutes} min (from {q.get('interval_source')})")
        last = q.get("last_poll_at")
        snaps = q.get("snapshots")
        last_str = "never" if not last else time.strftime("%Y-%m-%d %H:%M", time.localtime(int(last)))
        print(f"  Quota data:   {snaps if snaps is not None else '—'} snapshots, last poll {last_str}")
    db = r.get("usage_db", {})
    if db.get("available"):
        supported = db.get("supported_schema")
        if not db.get("enabled"):
            print(f"  Usage DB:     disabled (TOKDASH_USAGE_DB), this build reads schema {supported}")
        elif not db.get("present"):
            print(f"  Usage DB:     not created yet (this build writes schema {supported})")
        elif db.get("error"):
            print(f"  Usage DB:     unreadable ({db['error']})")
        else:
            stored = db.get("stored_schema")
            shown = "pre-versioned" if stored is None else f"schema {stored}"
            print(f"  Usage DB:     {shown} (this build supports {supported})")
    for issue in r["issues"]:
        print(f"  {_warn('⚠')} {issue}")


def _print_advisories(p: Dict[str, Any]) -> None:
    for n in p.get("notes", []):
        print(f"  {_ok('•')} {n}")
    for w in p.get("warnings", []):
        print(f"  {_warn('⚠')} {w}")


def _update_check_setup_step() -> None:
    """Ask whether to enable opt-in PyPI update-check notices (§14) — default YES.

    Unlike quota tracking this is a small, fully read-only check (no credentials, one cached
    PyPI GET) that only ever *reports* availability and never auto-upgrades anything, so
    consenting by default keeps the dashboard's "update available" badge useful out of the
    box while still requiring an explicit accept. Skipped entirely when the
    ``TOKDASH_UPDATE_CHECK`` kill switch (``0``/``false``/``no``/``off``) is set (offering to
    enable something the env is force-disabling would be misleading), or when update checks
    are already enabled.
    """
    if updatecheck.kill_switched():
        return
    if updatecheck.is_enabled():
        return

    print("\n" + _bold(_t("Update notices (optional)")))
    _print_block(_t(
        "Tokdash can do a one-time, opt-in PyPI version check when the dashboard loads\n"
        "and show an \"update available\" badge. Read-only; it never auto-upgrades\n"
        "anything. Toggle it later from the dashboard's \"Enable update notices\" link."
    ))

    # A broken/non-interactive terminal must never block setup or silently opt into a network
    # version check: _confirm (non-strict) returns False on EOF/interrupt, leaving notices off.
    try:
        enable = _confirm("  " + _t("Enable update notices?"), default=True)
    except (EOFError, KeyboardInterrupt, StopIteration):
        print()
        return
    if not enable:
        print("  " + _t("Update notices disabled. Enable them any time from the dashboard."))
        return
    try:
        updatecheck.enable()
    except Exception:
        _err("  " + _t("Could not save update-check setting; enable it later from the dashboard."))


def _quota_setup_wizard() -> None:
    """Ask the optional quota decisions §4 wants — the SAME settings the Quota tab exposes:
    the master on/off switch, per-provider network consent, and the poll interval.

    The three writes here (:func:`set_quota_enabled`, :func:`set_quota_consent`,
    :func:`set_poll_interval_minutes`) are exactly the ones the web UI's Quota-tracking
    toggle, per-provider "Enable quota API" buttons, and interval selector call, so the two
    entry points stay in lockstep. Any failure to persist is non-fatal — setup already
    succeeded, so we warn and move on.
    """
    try:
        from ..sources.quota import config as quota_config
    except Exception:
        return

    print("\n" + _bold(_t("Quota tracking (optional)")))
    _print_block(_t(
        "The Quota tab shows how much of each subscription window (5-hour / weekly) is\n"
        "used and when it resets. Two data sources:\n"
        "  - Local logs (no network): Codex records its own quota in session files;\n"
        "    works out of the box, Codex only, updates only when you use Codex.\n"
        "  - Live polling (with your consent): asks each provider's quota endpoint using\n"
        "    the sign-in your CLI already has. Fresher, adds Codex reset credits, and\n"
        "    is the only source for Claude, Antigravity, MiniMax, Kimi, Grok, Z.ai,\n"
        "    OpenCode Go, and Command Code quota.\n"
        "    Read-only; Tokdash never refreshes or writes credentials."
    ))

    # Master switch — identical to the Quota tab's "Quota tracking" toggle (config
    # quota.enabled). Off disables ALL quota work (including local session scanning); on
    # (the default) proceeds to the per-provider network + interval questions. Any input
    # failure (exhausted stdin / EOF / interrupt) means "accept the defaults and stop".
    # Re-run safety: every prompt defaults to the CURRENT persisted choice so pressing
    # Enter through a repeat setup is a no-op, never a silent mass opt-out. On a fresh
    # install tracking, credential access and Codex polling default to Yes.
    try:
        enable = _confirm(
            "  " + _t("Enable quota tracking?"), default=quota_config.quota_config_enabled(), strict=True
        )
    except (EOFError, KeyboardInterrupt, StopIteration):
        print()
        return
    try:
        quota_config.set_quota_enabled(enable)
    except Exception:
        _err("  " + _t("Could not save quota setting; change it later from the Quota tab."))
    if not enable:
        print("  " + _t("Quota tracking disabled. Enable it any time from the Quota tab."))
        return

    print()
    _print_block(_t(
        "Local credential access is separate from provider network consent.\n"
        "If allowed, Tokdash may read only these credential/config stores:\n"
        "  - native Codex, Claude, Antigravity, mmx, MiniMax Code, Kimi Code, Grok, ZCode, and Command Code auth/config files\n"
        "  - OpenCode auth.json plus its global provider config\n"
        "  - CC Switch's providers table, opened read-only\n"
        "Tokdash never reads provider logs, shell profiles, or arbitrary referenced files."
    ))
    had_credential_access = quota_config.credential_scan_enabled()
    try:
        credential_scan = _confirm(
            "  " + _t("Allow these local credential reads for quota tracking?"),
            default=had_credential_access or not quota_config.quota_consent_recorded(),
            strict=True,
        )
    except (EOFError, KeyboardInterrupt, StopIteration):
        print()
        return
    try:
        quota_config.set_quota_consent({"credential_scan": credential_scan})
    except Exception:
        _err("  " + _t("Could not save local credential-access consent; live polling remains disabled."))
        return
    if not credential_scan:
        print("  " + _t("Local credential access disabled. Live quota polling remains off."))
        return

    try:
        from ..sources.quota.credential_sources import discover_provider_sources

        provider_sources = discover_provider_sources()
    except Exception:
        provider_sources = {}
    if provider_sources:
        print("  " + _t("Detected quota credential sources (secret values are never displayed):"))
        for provider, sources in provider_sources.items():
            print(f"    - {provider}: {', '.join(sources)}")
    else:
        print("  " + _t("No supported local quota credentials were detected."))

    # Any input failure aborts this group without persisting partial provider answers.
    try:
        current = quota_config.read_quota_config()
        consent_updates: Dict[str, Any] = {}
        for key, label, hint in (
            ("codex_api", "Codex", _t("fresher than local logs; adds reset credits")),
            ("claude_api", "Claude Code", _t("required for any Claude quota data")),
            ("antigravity_api", "Antigravity", _t("required for any Antigravity quota data")),
            ("minimax_api", "MiniMax", _t("requires a Token Plan key, or an mmx or MiniMax Code sign-in")),
            ("kimi_api", "Kimi Code", _t("requires a Kimi Code key or sign-in")),
            ("grok_api", "Grok Build", _t("requires xAI OAuth; API keys cannot read this quota")),
            ("zai_api", "Z.ai Coding Plan", _t("requires a Coding Plan key from ZCode or a supported tool")),
            ("opencode_go_api", "OpenCode Go", _t("requires an OpenCode Go key in auth.json or OPENCODE_API_KEY")),
            (
                "commandcode_api",
                "Command Code",
                _t("requires ~/.commandcode/auth.json, COMMAND_CODE_API_KEY, or the OpenCode commandcode entry"),
            ),
        ):
            provider = key.removesuffix("_api")
            if provider not in provider_sources:
                continue
            # Codex defaults to Yes when credential access is newly granted in this run. If
            # it was already on, a stored "off" may be a deliberate opt-out, so keep it.
            default = bool(current.get(key)) or (key == "codex_api" and not had_credential_access)
            consent_updates[key] = _confirm(
                "  " + _t("Enable live quota polling for {provider} ({hint})?", provider=label, hint=hint),
                default=default,
                strict=True,
            )
        if consent_updates:
            quota_config.set_quota_consent(consent_updates)
        if consent_updates.get("claude_api") and detect.os_kind() == "macos":
            # Claude Code keeps its sign-in in the Keychain on macOS; Tokdash reads it
            # (read-only), but the first access may need a one-time Keychain approval.
            _print_block(_t(
                "macOS note: Tokdash reads Claude Code's sign-in from the Keychain. If a\n"
                "Keychain permission prompt appears on the first poll, choose Always Allow.\n"
                "Headless/locked-Keychain sessions can set CLAUDE_CODE_OAUTH_TOKEN instead\n"
                "(create one with `claude setup-token`)."
            ))

        answer = ""
        saved_consent = quota_config.read_quota_config()
        if any(saved_consent.get(key) for key in quota_config.QUOTA_KEYS):
            choices = quota_config.POLL_INTERVAL_CHOICES
            default_minutes = quota_config.DEFAULT_POLL_INTERVAL_MINUTES
            answer = input(
                "  " + _t("Poll interval in minutes {choices} [{default}]: ", choices=list(choices), default=default_minutes)
            ).strip()
    except (EOFError, KeyboardInterrupt, StopIteration):
        print()
        return
    except Exception:
        _err("  " + _t("Could not save quota consent; enable it later from the Quota tab."))
        return
    if answer:
        try:
            minutes = int(answer)
        except ValueError:
            minutes = 0
        if minutes in quota_config.POLL_INTERVAL_CHOICES:
            try:
                quota_config.set_poll_interval_minutes(minutes)
            except Exception:
                pass
        else:
            # Unrecognized input leaves the *existing* setting untouched — report whatever
            # is actually in effect (a previously-saved value, else the default), not a
            # blanket "default".
            current = quota_config.read_poll_interval_minutes() or quota_config.DEFAULT_POLL_INTERVAL_MINUTES
            print("  " + _t("Unrecognized value; keeping the current interval ({minutes} min).", minutes=current))


def _print_block(text: str, indent: str = "  ") -> None:
    """Print a translated multi-line paragraph, indenting every line the same way."""
    for line in text.splitlines():
        print(indent + line)


def _confirm(prompt: str, default: bool = True, *, strict: bool = False) -> bool:
    """Yes/no prompt.

    ``strict=False`` (default): an EOF or Ctrl-C returns ``False`` — i.e. "don't do the
    action being confirmed" — so a broken/non-interactive terminal never crashes a
    setup/uninstall/Tailscale prompt with a traceback.

    ``strict=True``: EOF/interrupt PROPAGATE to the caller. The quota wizard relies on this
    to abort a multi-prompt sequence without persisting the partial answers it collected so
    far; those callers wrap the sequence in their own ``except (EOFError, KeyboardInterrupt,
    StopIteration)``.
    """
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        answer = input(prompt + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        if strict:
            raise
        print()
        return False
    if not answer:
        return default
    return answer in {"y", "yes", "是"}


def _err(msg: str) -> None:
    print(_bad(msg), file=sys.stderr)
