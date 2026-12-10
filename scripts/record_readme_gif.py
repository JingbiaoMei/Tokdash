#!/usr/bin/env python3
"""Record the README "refresh and scroll" GIF from the built-in dense fixture.

Run from the repo root with an interpreter that has Playwright and its Chromium
installed (``python -m playwright install chromium``); ``ffmpeg`` must be on PATH:

    python scripts/record_readme_gif.py --server-python python3

The script starts its own ``tokdash serve --dev-fixture dense`` on a loopback port
that must be free, with a throwaway ``TOKDASH_DATA_DIR``, so it never reads local
history, never opens the usage DB and never talks to a running Tokdash. The
server interpreter (``--server-python``) needs Tokdash's runtime dependencies;
the Playwright interpreter running this script does not.

What it records, on the Overview in the README screenshots' look (English,
classic style, light, 1240 CSS px wide, seed 42, Last 7 Days): a cursor glides
to Refresh and clicks it, the button spins, the figures count up and the
refresh report opens; the cursor closes the report, then the page scrolls down
to the Tools Breakdown and back up, so the last frame is the first one again.

How it stays the same from run to run:
- The page runs on Playwright's fake clock and every frame advances it by
  exactly one frame interval, so count-ups, charts and scroll reveals play at
  the same speed however slow the screenshots are.
- An unrecorded refresh runs first and its API answers are replayed to the
  recorded one: the page starts in the state a refresh leaves behind, and the
  fixture's real-clock values (Last updated, today's agent time) cannot tick
  over mid-recording and leave a seam where the loop restarts.
- The cursor is drawn into the page (headless Chromium paints none); the real
  mouse only goes where the cursor clicks, so nothing else picks up a hover.

Frames are kept under ``--frames-dir`` for inspection; the GIF is encoded with a
two-pass ffmpeg palette (palettegen + paletteuse) and loops forever. Every
option also reads an environment variable (shown in ``--help``), so a
regeneration after a UI change is one command.
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Tokdash's default port, where a real dashboard usually runs. The fixture
# server must never take it, and an occupied --port is refused outright.
RESERVED_PORTS = {55423}

BROWSER_ARGS = [
    # WSL2: without these, screenshots and clicks have hung waiting on a
    # compositor frame that never arrives. Harmless everywhere else.
    "--disable-gpu",
    "--disable-features=Vulkan,VizDisplayCompositor",
    # Classic scrollbars would flash in and out as the page scrolls.
    "--hide-scrollbars",
]

CURSOR_JS = r"""
(() => {
  if (document.getElementById('__readmeGifCursor')) return;
  const ring = document.createElement('div');
  ring.id = '__readmeGifRing';
  ring.style.cssText = [
    'position:fixed', 'left:0', 'top:0', 'width:36px', 'height:36px',
    'margin:-18px 0 0 -18px', 'border-radius:50%', 'pointer-events:none',
    'z-index:2147483646', 'opacity:0', 'transition:none',
    'background:rgba(99,102,241,0.22)', 'border:2px solid rgba(79,70,229,0.55)',
  ].join(';');
  const cursor = document.createElement('div');
  cursor.id = '__readmeGifCursor';
  cursor.style.cssText = [
    'position:fixed', 'left:0', 'top:0', 'width:24px', 'height:30px',
    'pointer-events:none', 'z-index:2147483647', 'opacity:0', 'transition:none',
    'filter:drop-shadow(0 1px 1.5px rgba(15,23,42,0.35))',
  ].join(';');
  cursor.innerHTML = '<svg width="24" height="30" viewBox="0 0 24 30" xmlns="http://www.w3.org/2000/svg">'
    + '<path d="M2 1.5 L2 23.5 L7.6 18.2 L11.4 27 L15.2 25.3 L11.5 16.8 L19.2 16.8 Z" '
    + 'fill="#111827" stroke="#ffffff" stroke-width="1.6" stroke-linejoin="round"/></svg>';
  document.body.append(ring, cursor);
  window.__readmeGifPose = (x, y, opacity, ringScale, ringOpacity) => {
    cursor.style.transform = `translate(${x - 2}px, ${y - 1.5}px)`;
    cursor.style.opacity = String(opacity);
    ring.style.transform = `translate(${x}px, ${y}px) scale(${ringScale})`;
    ring.style.opacity = String(ringOpacity);
  };
})();
"""


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--port", type=int, default=int(env("TOKDASH_GIF_PORT", "56417")),
                   help="free loopback port for the fixture server (env TOKDASH_GIF_PORT)")
    p.add_argument("--out", default=env("TOKDASH_GIF_OUT", "docs/assets/demo-refresh-en-light.gif"),
                   help="GIF path, relative to the repo root (env TOKDASH_GIF_OUT)")
    p.add_argument("--frames-dir", default=env("TOKDASH_GIF_FRAMES_DIR", "output/readme-gif/frames"),
                   help="where the PNG frames are kept (env TOKDASH_GIF_FRAMES_DIR)")
    p.add_argument("--server-python", default=env("TOKDASH_GIF_SERVER_PYTHON", sys.executable),
                   help="interpreter with Tokdash's runtime deps that runs the fixture server "
                        "(env TOKDASH_GIF_SERVER_PYTHON)")
    p.add_argument("--seed", type=int, default=int(env("TOKDASH_GIF_SEED", "42")),
                   help="dense fixture seed; the README screenshots use 42 (env TOKDASH_GIF_SEED)")
    p.add_argument("--lang", default=env("TOKDASH_GIF_LANG", "en"),
                   help="dashboard UI language (env TOKDASH_GIF_LANG)")
    p.add_argument("--style", default=env("TOKDASH_GIF_STYLE", "classic"),
                   help="style theme; the README screenshots use classic (env TOKDASH_GIF_STYLE)")
    p.add_argument("--mode", choices=["light", "dark"], default=env("TOKDASH_GIF_MODE", "light"),
                   help="light or dark mode (env TOKDASH_GIF_MODE)")
    p.add_argument("--range", default=env("TOKDASH_GIF_RANGE", "last7days"),
                   help="quick range the page opens on (env TOKDASH_GIF_RANGE)")
    p.add_argument("--viewport", default=env("TOKDASH_GIF_VIEWPORT", "1240x800"),
                   help="CSS viewport WxH; the README screenshots are 1240 wide (env TOKDASH_GIF_VIEWPORT)")
    p.add_argument("--scale", type=float, default=float(env("TOKDASH_GIF_SCALE", "2")),
                   help="device scale factor of the capture, downscaled into the GIF (env TOKDASH_GIF_SCALE)")
    p.add_argument("--gif-width", type=int, default=int(env("TOKDASH_GIF_WIDTH", "1120")),
                   help="GIF width in pixels (env TOKDASH_GIF_WIDTH)")
    p.add_argument("--fps", type=float, default=float(env("TOKDASH_GIF_FPS", "12.5")),
                   help="frame rate of the cursor and refresh part; 100/fps should be a whole "
                        "number of centiseconds (env TOKDASH_GIF_FPS)")
    p.add_argument("--scroll-fps", type=float, default=float(env("TOKDASH_GIF_SCROLL_FPS", "10")),
                   help="frame rate while scrolling, where every frame is a full repaint and "
                        "the file size is decided (env TOKDASH_GIF_SCROLL_FPS)")
    p.add_argument("--colors", type=int, default=int(env("TOKDASH_GIF_COLORS", "128")),
                   help="palette size (env TOKDASH_GIF_COLORS)")
    p.add_argument("--dither", default=env("TOKDASH_GIF_DITHER", "none"),
                   help="ffmpeg paletteuse dither, e.g. none, bayer:bayer_scale=3, sierra2_4a "
                        "(env TOKDASH_GIF_DITHER)")
    p.add_argument("--server-timeout", type=float, default=60.0,
                   help="seconds to wait for the fixture server")
    args = p.parse_args(argv)
    try:
        w, h = (int(v) for v in args.viewport.lower().split("x"))
    except ValueError:
        p.error(f"--viewport must look like 1240x800, got {args.viewport!r}")
    args.width, args.height = w, h
    if args.port in RESERVED_PORTS:
        p.error(f"port {args.port} is Tokdash's default port; pick another")
    return args


# --- fixture server ---------------------------------------------------------


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


class FixtureServer:
    """`tokdash serve --dev-fixture dense` in a throwaway data dir, killed on exit."""

    def __init__(self, python: str, port: int, seed: int, timeout: float):
        self.python, self.port, self.seed, self.timeout = python, port, seed, timeout
        self.proc: subprocess.Popen | None = None
        self.data_dir: str | None = None
        self.log_path: Path | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def __enter__(self) -> "FixtureServer":
        if port_in_use(self.port):
            # Never record whatever already listens there: it could be a real
            # dashboard showing real usage.
            raise SystemExit(f"port {self.port} is already in use; pass a free --port")
        self.data_dir = tempfile.mkdtemp(prefix="tokdash-readme-gif-")
        self.log_path = Path(self.data_dir) / "server.log"
        child_env = dict(os.environ)
        child_env.update({
            "TOKDASH_DATA_DIR": self.data_dir,
            "PYTHONPATH": str(ROOT / "src") + os.pathsep + child_env.get("PYTHONPATH", ""),
            "TOKDASH_NO_RETENTION_NOTICE": "1",
        })
        # No display: `serve` must not open a browser window of its own.
        child_env.pop("DISPLAY", None)
        child_env.pop("WAYLAND_DISPLAY", None)
        cmd = [self.python, "-m", "tokdash", "serve", "--dev-fixture", "dense",
               "--dev-seed", str(self.seed), "--bind", "127.0.0.1",
               "--port", str(self.port), "--no-open"]
        with open(self.log_path, "wb") as log:
            self.proc = subprocess.Popen(cmd, cwd=ROOT, env=child_env, stdout=log,
                                         stderr=subprocess.STDOUT)
        # Loopback only: never route the readiness probe through an env proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                with opener.open(self.url, timeout=2) as resp:
                    body = resp.read().decode("utf-8", "replace")
                if resp.status == 200 and "dashboardSectionNav" in body:
                    return self
            except OSError:
                pass
            time.sleep(0.4)
        log_tail = self.log_path.read_text(errors="replace")[-2000:]
        self.__exit__(None, None, None)
        raise SystemExit(f"fixture server did not come up on {self.url}\n{log_tail}")

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.data_dir:
            shutil.rmtree(self.data_dir, ignore_errors=True)


# --- recording --------------------------------------------------------------


def ease_in_out(t: float) -> float:
    t = min(1.0, max(0.0, t))
    return 4 * t ** 3 if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


def ease_out(t: float) -> float:
    t = min(1.0, max(0.0, t))
    return 1 - (1 - t) ** 3


@dataclass
class Recorder:
    page: object
    frame_ms: int
    frames: list[list] = field(default_factory=list)  # [png bytes, duration ms]
    cursor: tuple[float, float] = (0.0, 0.0)
    cursor_opacity: float = 0.0
    ring: tuple[float, float] = (1.0, 0.0)

    def pose(self) -> None:
        x, y = self.cursor
        self.page.evaluate(
            "([x, y, o, s, ro]) => window.__readmeGifPose(x, y, o, s, ro)",
            [x, y, self.cursor_opacity, self.ring[0], self.ring[1]],
        )

    def frame(self, step_ms: int | None = None) -> None:
        """Capture the page as it is now, then advance the fake clock one frame.

        A frame identical to the previous one only lengthens it, so a hold
        costs one GIF frame however long it is.
        """
        step = step_ms or self.frame_ms
        png = self.page.screenshot(type="png", animations="allow", caret="hide")
        if self.frames and self.frames[-1][0] == png:
            self.frames[-1][1] += step
        else:
            self.frames.append([png, step])
        self.page.clock.run_for(step)

    def frames_for(self, ms: float) -> int:
        return max(1, round(ms / self.frame_ms))

    def hold(self, ms: float) -> None:
        for _ in range(self.frames_for(ms)):
            self.frame()

    def move_cursor(self, to: tuple[float, float], ms: float, fade_in: bool = False) -> None:
        start = self.cursor
        n = self.frames_for(ms)
        for i in range(1, n + 1):
            k = ease_in_out(i / n)
            self.cursor = (start[0] + (to[0] - start[0]) * k, start[1] + (to[1] - start[1]) * k)
            if fade_in:
                self.cursor_opacity = ease_out(min(1.0, 2.5 * i / n))
            self.pose()
            self.frame()

    def click(self, settle_ms: float = 0) -> None:
        """Press at the cursor and show a ring that grows and fades over ~0.4 s."""
        self.page.mouse.click(*self.cursor)
        n = self.frames_for(400)
        for i in range(n):
            k = (i + 1) / n
            self.ring = (0.45 + 0.75 * ease_out(k), 0.9 * (1 - k))
            self.pose()
            self.frame()
        self.ring = (1.0, 0.0)
        self.pose()
        if settle_ms:
            self.hold(settle_ms)

    def fade_cursor(self, ms: float) -> None:
        n = self.frames_for(ms)
        start = self.cursor_opacity
        for i in range(1, n + 1):
            self.cursor_opacity = start * (1 - i / n)
            self.pose()
            self.frame()

    def scroll_to(self, y_to: float, ms: float, step_ms: int) -> None:
        """Eased scroll at its own frame rate. Every scroll frame repaints the
        whole content column, so these frames are most of the GIF's bytes."""
        y_from = self.page.evaluate("() => window.scrollY")
        n = max(1, round(ms / step_ms))
        for i in range(1, n + 1):
            y = y_from + (y_to - y_from) * ease_in_out(i / n)
            self.page.evaluate("(y) => window.scrollTo({top: y, behavior: 'instant'})", y)
            self.frame(step_ms)


def center_of(page, selector: str) -> tuple[float, float]:
    box = page.locator(selector).first.bounding_box()
    if not box:
        raise SystemExit(f"{selector} is not on screen")
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def record(args: argparse.Namespace, url: str) -> list[list]:
    from playwright.sync_api import sync_playwright

    frame_ms = round(1000 / args.fps)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=BROWSER_ARGS)
        try:
            ctx = browser.new_context(
                viewport={"width": args.width, "height": args.height},
                device_scale_factor=args.scale,
                color_scheme=args.mode,
                locale="en-US",
                timezone_id="UTC",
                service_workers="block",
            )
            ctx.add_init_script(
                "try {"
                f" localStorage.setItem('tokdash-theme', {args.mode!r});"
                f" localStorage.setItem('tokdash-lang', {args.lang!r});"
                f" localStorage.setItem('tokdash-style-theme', {args.style!r});"
                " } catch (_) {}"
            )
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            # Install the fake clock before any page script runs, so the
            # animation engines capture its Date/performance/rAF, not the real ones.
            page.clock.install()
            page.goto(f"{url}?range={args.range}", wait_until="networkidle")
            page.wait_for_function(
                "() => document.querySelector('#toolsTable tr') && "
                "(document.getElementById('tokdash-loader')?.hidden ?? true)", timeout=30000)
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(1500)  # natural time: boot animations finish

            # API traffic from here on goes through one handler:
            # - "remember": the warm-up refresh below; responses are kept.
            # - "hold": the recorded Refresh click; requests wait until the
            #   spinner has had its frames.
            # - "replay": the recorded refresh gets the warm-up's responses.
            #   The fixture follows the real clock (Last updated, today's agent
            #   time), so fresh answers a minute later would make the last
            #   frame differ from the first and the loop would jump.
            api = {"mode": "remember", "held": [], "kept": {}, "fresh": 0}

            def answer(key, route):
                if key in api["kept"]:
                    status, headers, body = api["kept"][key]
                    route.fulfill(status=status, headers=headers, body=body)
                else:
                    api["fresh"] += 1
                    route.continue_()

            def api_route(route):
                req = route.request
                key = (req.method, req.url, req.post_data)
                if api["mode"] == "remember":
                    resp = route.fetch()
                    api["kept"][key] = (resp.status, resp.headers, resp.body())
                    route.fulfill(response=resp)
                elif api["mode"] == "hold":
                    api["held"].append((key, route))
                else:
                    answer(key, route)

            page.route("**/api/**", api_route)

            # One unrecorded refresh first. The first paint lands before the
            # animation module loads and differs from what every later repaint
            # leaves behind; starting from the repainted state is what lets the
            # last frame match the first, so the loop has no visible seam.
            idle_label = page.inner_text("#refreshBtn").strip()
            page.click("#refreshBtn")
            page.locator("#refreshReport").wait_for(state="visible", timeout=30000)
            page.click("#refreshReportClose")
            page.wait_for_function(
                "(label) => { const b = document.getElementById('refreshBtn');"
                " return !b.disabled && b.innerText.trim() === label; }",
                arg=idle_label, timeout=30000)
            # The real mouse rests on the sidebar's empty band, where nothing
            # reacts to hover, and only goes where the drawn cursor clicks.
            # Park it before the settle wait so hover-out transitions finish.
            park = (args.width * 0.10, args.height * 0.78)
            page.mouse.move(*park)
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(1500)
            api["mode"] = "replay"
            # pause_at() takes seconds when given a number; Date.now() is ms.
            page.clock.pause_at((page.evaluate("() => Date.now()") + 1000) / 1000)
            page.evaluate("() => window.scrollTo({top: 0, behavior: 'instant'})")
            page.evaluate(CURSOR_JS)

            rec = Recorder(page=page, frame_ms=frame_ms)
            scroll_ms = round(1000 / args.scroll_fps)
            refresh = center_of(page, "#refreshBtn")
            rec.cursor = (args.width * 0.62, args.height * 0.74)
            rec.pose()

            # 1. The page at rest (the loop's last frames add to this hold).
            rec.hold(600)
            # 2. Glide to Refresh and click it. The click's ring frames are the
            #    spinner's frames: the requests it sends are held until they end.
            rec.move_cursor((refresh[0] - 18, refresh[1] + 4), 640, fade_in=True)
            api["mode"] = "hold"
            rec.click()
            if not api["held"]:
                print("warning: the Refresh click sent no API request", file=sys.stderr)
            api["mode"] = "replay"
            for key, route in api["held"]:
                answer(key, route)
            api["held"].clear()
            # 3. Data repaints (count-ups, charts) and the refresh report opens.
            rec.hold(1520)
            # 4. Close the report with its close button.
            close = page.locator("#refreshReportClose")
            if close.is_visible():
                box = close.bounding_box()
                rec.move_cursor((box["x"] + box["width"] / 2, box["y"] + box["height"] / 2), 480)
                rec.click(settle_ms=80)
            # 5. Fade the cursor out, park the real mouse again (nothing hovers
            #    while the page scrolls under it), and scroll down the Overview.
            rec.fade_cursor(240)
            page.mouse.move(*park)
            target = page.evaluate(
                """() => {
                  const table = document.getElementById('toolsTable');
                  const card = table && (table.closest('section, .surface, .card') || table);
                  if (!card) return document.documentElement.scrollHeight * 0.4;
                  const r = card.getBoundingClientRect();
                  return Math.max(0, r.bottom + window.scrollY - window.innerHeight + 140);
                }"""
            )
            rec.scroll_to(target, 2800, scroll_ms)
            rec.hold(800)
            # 6. Back to the top so the loop restarts on the frame it began with.
            rec.scroll_to(0, 800, scroll_ms)
            rec.hold(300)
            if api["fresh"]:
                print(f"note: {api['fresh']} API request(s) during the recording had no "
                      "warm-up answer to replay; the loop may not close exactly", file=sys.stderr)
            if errors:
                print("page errors during capture:", *errors, sep="\n  ", file=sys.stderr)
            return rec.frames
        finally:
            browser.close()


# --- encoding ---------------------------------------------------------------


def write_frames(frames: list[list], frames_dir: Path) -> Path:
    frames_dir.mkdir(parents=True, exist_ok=True)
    for stale in frames_dir.glob("frame_*.png"):  # only what an earlier run wrote
        stale.unlink()
    lines = ["ffconcat version 1.0"]
    # Each image opens as a one-frame stream; framerate 100 gives it a 10 ms
    # time base, so the durations below survive exactly into the GIF's
    # centisecond delays (the image demuxer's default 25 fps rounds to 40 ms).
    for i, (png, ms) in enumerate(frames):
        name = f"frame_{i:04d}.png"
        (frames_dir / name).write_bytes(png)
        lines += [f"file {name}", "option framerate 100", f"duration {ms / 1000:.3f}"]
    concat = frames_dir / "frames.ffconcat"
    concat.write_text("\n".join(lines) + "\n")
    return concat


def encode_gif(concat: Path, out: Path, width: int, colors: int, dither: str,
               last_ms: int) -> None:
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg is not on PATH; the PNG frames are in " + str(concat.parent))
    out.parent.mkdir(parents=True, exist_ok=True)
    graph = (
        f"scale={width}:-2:flags=lanczos,split[a][b];"
        f"[a]palettegen=max_colors={colors}:stats_mode=full:reserve_transparent=0[p];"
        f"[b][p]paletteuse=dither={dither}:diff_mode=rectangle"
    )
    # The concat demuxer has no next frame to end the last one, so its delay
    # is given to the GIF muxer directly (in centiseconds).
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "concat", "-safe", "0", "-i", str(concat),
           "-filter_complex", graph, "-fps_mode", "passthrough",
           "-loop", "0", "-final_delay", str(round(last_ms / 10)), str(out)]
    subprocess.run(cmd, check=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    os.chdir(ROOT)
    out = (ROOT / args.out).resolve()
    frames_dir = (ROOT / args.frames_dir).resolve()
    with FixtureServer(args.server_python, args.port, args.seed, args.server_timeout) as server:
        frames = record(args, server.url)
    concat = write_frames(frames, frames_dir)
    encode_gif(concat, out, args.gif_width, args.colors, args.dither, last_ms=frames[-1][1])
    total_ms = sum(ms for _, ms in frames)
    size = out.stat().st_size
    print(f"{out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}: "
          f"{len(frames)} frames, {total_ms / 1000:.1f} s, {size / 1e6:.2f} MB "
          f"(frames in {frames_dir.relative_to(ROOT) if frames_dir.is_relative_to(ROOT) else frames_dir})")
    if size > 3_000_000:
        print("warning: over the 3 MB README budget; lower --scroll-fps, --gif-width or --colors",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
