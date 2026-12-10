"""Claude sessions run inside a Claude Code worktree belong to the worktree's repo.

Claude Code checks worktrees out at ``<repo>/.claude/worktrees/<name>``, and a
subagent spawned with ``isolation: "worktree"`` logs that checkout as its cwd. Named
by the folder, each such subagent showed up in the Projects facet as a project of
its own (``agent-a02d9e84596d52d4f``) instead of under the repo that spawned it.
"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import tokdash.sessions as sessions
from tokdash.usage_store import UsageEntryStore

REPO = "/work/tokdash"
WORKTREE = f"{REPO}/.claude/worktrees/agent-a02d9e84596d52d4f"


@pytest.mark.parametrize(
    ("cwd", "expected"),
    [
        (WORKTREE, REPO),
        # A subagent that has moved into a folder of its checkout.
        (f"{WORKTREE}/src/tokdash", REPO),
        (f"{WORKTREE}/", REPO),
        # A Windows cwd read through WSL/drvfs keeps its backslashes.
        (r"C:\Users\me\tokdash\.claude\worktrees\feature-x", "C:/Users/me/tokdash"),
        # A repo checked out inside another repo's worktree names the inner repo.
        (f"{WORKTREE}/vendor/lib/.claude/worktrees/w2", f"{WORKTREE}/vendor/lib"),
        # Not a worktree checkout: left alone.
        (REPO, REPO),
        ("/home/me/.claude", "/home/me/.claude"),
        ("/home/me/.claude/worktrees", "/home/me/.claude/worktrees"),
        ("/work/tokdash/worktrees/agent-x", "/work/tokdash/worktrees/agent-x"),
        # No repo folder above .claude to name the project after.
        ("/.claude/worktrees/agent-x", "/.claude/worktrees/agent-x"),
        (".claude/worktrees/agent-x", ".claude/worktrees/agent-x"),
    ],
)
def test_worktree_checkout_resolves_to_its_repo(cwd, expected):
    assert sessions._claude_worktree_repo_path(cwd) == expected


def _row(session_id: str, cwd: str, message_id: str, tokens: int, **extra) -> str:
    return json.dumps(
        {
            "sessionId": session_id,
            "cwd": cwd,
            "timestamp": "2026-12-01T12:00:00Z",
            "type": "assistant",
            "message": {
                "role": "assistant",
                "id": message_id,
                "model": "claude-sonnet-4.5",
                "usage": {"input_tokens": tokens, "output_tokens": 5},
            },
            **extra,
        }
    ) + "\n"


def _write_session_with_worktree_subagent(
    project_dir: Path, session_id: str, subagent_cwd: str = WORKTREE
) -> tuple[Path, Path]:
    main = project_dir / f"{session_id}.jsonl"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(_row(session_id, REPO, "msg-main", 11), encoding="utf-8")

    subagent = project_dir / session_id / "subagents" / "agent-a02d9e84596d52d4f.jsonl"
    subagent.parent.mkdir(parents=True)
    subagent.write_text(
        _row(
            session_id,
            subagent_cwd,
            "msg-agent",
            22,
            agentId="a02d9e84596d52d4f",
            isSidechain=True,
        ),
        encoding="utf-8",
    )
    return main, subagent


def _parse(path: Path):
    stat = path.stat()
    return sessions._parse_claude_session_file(str(path), stat.st_mtime_ns, stat.st_size)


def test_session_started_in_a_worktree_is_attributed_to_the_repo(tmp_path):
    path = tmp_path / "projects" / "-work-tokdash--claude-worktrees-feature-x" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(_row("s1", f"{REPO}/.claude/worktrees/feature-x", "m1", 11), encoding="utf-8")
    sessions._parse_claude_session_file.cache_clear()

    raw = _parse(path)

    assert raw["project"] == "tokdash"
    # With no title, the session is named after its project, not the checkout.
    assert raw["display_name"] == "tokdash"


def _file_sigs(*paths: Path) -> tuple[tuple[str, int, int], ...]:
    return tuple((str(path), path.stat().st_mtime_ns, path.stat().st_size) for path in paths)


def _stored_rows(store: UsageEntryStore) -> dict[str, tuple[str, int]]:
    """file_path -> (project as stored, missing flag), straight from the table."""
    with closing(sqlite3.connect(store.path)) as conn:
        rows = conn.execute("SELECT file_path, raw_json, missing FROM session_records").fetchall()
    return {path: (json.loads(raw)["project"], missing) for path, raw, missing in rows}


def _sync(store: UsageEntryStore, files) -> None:
    store.sync_session_files(
        "claude",
        files,
        parser=sessions._claude_session_parser_signature(),
        parse_file_session=lambda file_sig: sessions._parse_claude_session_file(*file_sig),
        durable=True,
    )


def test_worktree_subagent_lands_in_the_parent_project_of_the_projects_facet(tmp_path):
    """The Projects facet maps each transcript path to the project its record stored."""
    main, subagent = _write_session_with_worktree_subagent(
        tmp_path / "projects" / "-work-tokdash", "parent-session"
    )
    # The checkout the subagent ran in is gone, as after any worktree cleanup:
    # attribution reads the path it logged, never the folder itself.
    assert not Path(WORKTREE).exists()
    sessions._parse_claude_session_file.cache_clear()
    store = UsageEntryStore(tmp_path / "usage.sqlite3")

    _sync(store, _file_sigs(main, subagent))

    assert store.session_project_map() == {str(main): "tokdash", str(subagent): "tokdash"}


@pytest.mark.parametrize(
    "subagent_cwd",
    [
        # Spawned with isolation: "worktree", in a checkout named after itself.
        WORKTREE,
        # Spawned without isolation after the parent had moved into another
        # agent's worktree, so it inherited that checkout as its cwd.
        f"{REPO}/.claude/worktrees/agent-a4d8f5c3e7d21e0a8",
    ],
    ids=["own-worktree", "parent-moved-into-a-worktree"],
)
def test_worktree_subagent_whose_log_is_gone_keeps_its_tokens_under_the_parent_project(
    monkeypatch, tmp_path, subagent_cwd
):
    """A row stored before v5 named the subagent after its worktree. Once Claude has
    deleted the log (cleanupPeriodDays), the durable row can never be reparsed, so
    the parent session's record is what puts it back under the repo."""
    main, subagent = _write_session_with_worktree_subagent(
        tmp_path / "projects" / "-work-tokdash", "parent-session", subagent_cwd
    )
    stale_project = Path(subagent_cwd).name
    store = UsageEntryStore(tmp_path / "usage.sqlite3")

    # Stored by the v4 parser, which named a project after the cwd's last folder.
    monkeypatch.setitem(sessions._SESSION_FILE_PARSER_VERSIONS, "_parse_claude_session_file", 4)
    monkeypatch.setattr(sessions, "_claude_worktree_repo_path", lambda path: path)
    sessions._parse_claude_session_file.cache_clear()
    _sync(store, _file_sigs(main, subagent))
    assert _stored_rows(store) == {str(main): ("tokdash", 0), str(subagent): (stale_project, 0)}
    monkeypatch.undo()

    # Both logs are deleted before the upgrade ever reads them.
    main.unlink()
    subagent.unlink()
    sessions._parse_claude_session_file.cache_clear()
    _sync(store, ())

    # Kept as they were, flagged missing: nothing left to reparse them from.
    assert _stored_rows(store) == {str(main): ("tokdash", 1), str(subagent): (stale_project, 1)}
    assert store.session_project_map() == {str(main): "tokdash", str(subagent): "tokdash"}
    # The Sessions view merges the session's files in path order, so the parent's
    # <session>.jsonl, which sorts before <session>/subagents/, names the project.
    records = store.query_session_records_by_ids("claude", ["parent-session"])
    merged = sessions._raw_sessions_from_records("claude", records)["parent-session"]
    assert merged["project"] == "tokdash"
    assert sorted(turn["tokens_in"] for turn in merged["turns"]) == [11, 22]


def test_subagent_without_a_stored_parent_keeps_its_own_project(tmp_path):
    """Without a parent record there is nothing better to say than what was stored."""
    store = UsageEntryStore(tmp_path / "usage.sqlite3")
    orphan = (
        tmp_path / "projects" / "-work-tokdash" / "s1" / "subagents" / "agent-a02d9e84596d52d4f.jsonl"
    )
    orphan.parent.mkdir(parents=True)
    orphan.write_text(_row("s1", "/work/agent-a02d9e84596d52d4f", "m1", 11), encoding="utf-8")
    sessions._parse_claude_session_file.cache_clear()

    _sync(store, _file_sigs(orphan))

    assert store.session_project_map() == {str(orphan): "agent-a02d9e84596d52d4f"}


def test_subagent_outside_a_worktree_keeps_the_project_it_ran_in(tmp_path):
    """Only a worktree's name is replaced. A subagent that ran in a plain folder of
    its own (here a subfolder the parent had cd'd into) stays where it ran."""
    main, subagent = _write_session_with_worktree_subagent(
        tmp_path / "projects" / "-work-tokdash", "parent-session", f"{REPO}/docs"
    )
    sessions._parse_claude_session_file.cache_clear()
    store = UsageEntryStore(tmp_path / "usage.sqlite3")

    _sync(store, _file_sigs(main, subagent))

    assert store.session_project_map() == {str(main): "tokdash", str(subagent): "docs"}
