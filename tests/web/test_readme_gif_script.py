"""The README refresh GIF and the script that records it stay in step.

scripts/record_readme_gif.py needs Playwright, Chromium and ffmpeg to record, so
the suite never runs a capture. What it pins is cheap and drifts silently: the
GIF the script writes by default is the one all six READMEs show, its options
read their environment variables, it refuses Tokdash's default port, and the
frame list it hands ffmpeg keeps each frame's exact duration.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "record_readme_gif.py"
README_FILES = ("README.md", "README_CN.md", "README_JA.md", "README_KO.md", "README_ES.md", "README_PT.md")


def _load_script():
    spec = importlib.util.spec_from_file_location("record_readme_gif", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves the module's string annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gif_env(monkeypatch):
    for name in ("PORT", "OUT", "FRAMES_DIR", "SCROLL_FPS", "WIDTH"):
        monkeypatch.delenv(f"TOKDASH_GIF_{name}", raising=False)
    return monkeypatch


def test_default_output_is_the_gif_every_readme_shows(gif_env) -> None:
    args = _load_script().parse_args([])
    assert (REPO_ROOT / args.out).is_file(), f"{args.out} is missing"
    url = f"https://raw.githubusercontent.com/JingbiaoMei/Tokdash/main/{args.out}"
    for readme in README_FILES:
        assert url in (REPO_ROOT / readme).read_text(encoding="utf-8"), f"{readme} does not show {args.out}"


def test_options_read_env_and_flags_win(gif_env) -> None:
    script = _load_script()
    gif_env.setenv("TOKDASH_GIF_PORT", "56999")
    gif_env.setenv("TOKDASH_GIF_OUT", "output/readme-gif/test.gif")
    args = script.parse_args([])
    assert (args.port, args.out) == (56999, "output/readme-gif/test.gif")
    assert script.parse_args(["--port", "56001"]).port == 56001
    assert (args.width, args.height) == (1240, 800)


def test_refuses_tokdash_default_port(gif_env) -> None:
    with pytest.raises(SystemExit):
        _load_script().parse_args(["--port", "55423"])


def test_frame_list_keeps_durations_and_other_files(tmp_path: Path) -> None:
    script = _load_script()
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    (frames_dir / "frame_0009.png").write_bytes(b"stale")
    (frames_dir / "notes.txt").write_text("keep me")

    concat = script.write_frames([[b"a", 640], [b"b", 80], [b"c", 100]], frames_dir)

    assert sorted(p.name for p in frames_dir.glob("frame_*.png")) == [
        "frame_0000.png", "frame_0001.png", "frame_0002.png"]
    assert (frames_dir / "notes.txt").read_text() == "keep me"
    lines = concat.read_text().splitlines()
    assert lines[0] == "ffconcat version 1.0"
    assert lines.count("option framerate 100") == 3
    assert [line for line in lines if line.startswith("duration")] == [
        "duration 0.640", "duration 0.080", "duration 0.100"]
