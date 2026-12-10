"""The Token Composition cache-read segment keeps its own colour on every paint.

The segment shows a share of the token total. Its colour comes from its class
(``bg-emerald-500``), the same colour as its legend dot. It used to be animated
with ``animateCacheHitBar``, which is for hit rates: it writes a threshold
colour inline (80% and up green, 50% and up amber, red below that) over the
class. So a 69.9% cache share came out amber, the Generation Output colour,
after every refresh or range change. Only the first paint stayed green, because
it ran before the animation module had loaded and set the width alone.

These run the real ``updateTokenCompositionBar`` from index.html and the real
micro.js over a stub DOM. In Node, anime.js would animate a stub's own
properties rather than its ``style``, so a colour tween would never show up
there. A recording engine stands in for anime instead, and the test reads what
the module asked it to animate. The reduced-motion branch writes ``style``
directly and is checked as written.
"""
from __future__ import annotations

import json

from support.frontend import STATIC_DIR, extract_js_function, index_source, needs_node, run_node


pytestmark = needs_node

ANIMATIONS = STATIC_DIR / "js" / "animations"

# anime's animate() as micro.js uses it. An instance never finishes by itself,
# and pause() is how anime-stop.js stops one.
RECORDING_ENGINE = """
export const started = [];
export function animate(target, params) {
  const instance = { target, params, paused: false, pause() { instance.paused = true; } };
  started.push(instance);
  return instance;
}
export function createSpring() { return 'spring'; }
"""

HARNESS = """
import { started } from './anime.mjs';
import * as Animations from './micro.mjs';

let reducedMotion = false;
globalThis.window = globalThis;
window.matchMedia = (query) => ({ matches: reducedMotion && query.includes('reduce') });

const nodes = {};
function node(id) {
  if (!nodes[id]) nodes[id] = { id, style: {}, textContent: '' };
  return nodes[id];
}
globalThis.document = { getElementById: (id) => node(id) };
function formatTokenCount(value) { return String(value); }

__FUNCTIONS__

const TIMING = new Set(['duration', 'ease', 'delay', 'onComplete', 'onUpdate']);
const bar = node('compCacheBar');
const round = (value) => Math.round(parseFloat(value) * 10) / 10;

// Token totals whose cache-read share lands in each band of the hit-rate
// grader: 69.9% (amber), 85% (green, but not the class's emerald) and 30% (red).
const usage = (cache, rest) => ({
  total_tokens: cache + rest,
  by_tool: { codex: { tokens_in: rest / 2, tokens_cache: cache, tokens_out: rest / 2, tokens_reasoning: 0 } },
});
const SHARE_69_9 = usage(6990, 3010);
const SHARE_85 = usage(8500, 1500);
const SHARE_30 = usage(3000, 7000);

function paint(data) {
  started.splice(0);
  updateTokenCompositionBar(data);
  const mine = started.filter((instance) => instance.target === bar);
  return {
    colour: bar.style.backgroundColor || '',
    width: round(bar.style.width),
    animated: mine.map((instance) => Object.keys(instance.params).filter((key) => !TIMING.has(key)).sort()),
    animatedTo: mine.map((instance) => (instance.params.width === undefined ? null : round(instance.params.width))),
  };
}

const scenario = process.argv[2];
const out = {};

if (scenario === 'refresh-and-range-change') {
  // The page's first data can land before the animation module has loaded.
  out.firstPaint = paint(SHARE_69_9);
  window.TokDashAnimations = Animations;
  out.refresh = paint(SHARE_69_9);
  out.secondRefresh = paint(SHARE_69_9);
  out.rangeChangeHigh = paint(SHARE_85);
  out.rangeChangeLow = paint(SHARE_30);
}

if (scenario === 'reduced-motion') {
  reducedMotion = true;
  out.firstPaint = paint(SHARE_69_9);
  window.TokDashAnimations = Animations;
  out.refresh = paint(SHARE_69_9);
  out.rangeChangeHigh = paint(SHARE_85);
  out.rangeChangeLow = paint(SHARE_30);
}

if (scenario === 'stale-inline-colour') {
  // What the hit-rate animation of an earlier page version, or an earlier
  // paint, left on the bar must not survive the next paint on any path.
  const stale = () => { bar.style.backgroundColor = '#f59e0b'; };
  stale();
  out.withoutModule = paint(SHARE_69_9).colour;
  window.TokDashAnimations = Animations;
  stale();
  out.withModule = paint(SHARE_69_9).colour;
  reducedMotion = true;
  stale();
  out.reducedMotion = paint(SHARE_69_9).colour;
}

if (scenario === 'stopping') {
  window.TokDashAnimations = Animations;
  updateTokenCompositionBar(SHARE_69_9);
  const first = started.filter((instance) => instance.target === bar);
  // A refresh while the bar is still growing stops the previous animation...
  updateTokenCompositionBar(SHARE_85);
  out.supersededPaused = first.length > 0 && first.every((instance) => instance.paused);
  const second = started.filter((instance) => instance.target === bar && !first.includes(instance));
  // ...and so does an empty range, before it zeroes the width.
  updateTokenCompositionBar({ by_tool: {} });
  out.resetPaused = second.length > 0 && second.every((instance) => instance.paused);
  out.resetWidth = bar.style.width;
}

if (scenario === 'hit-rate-bar') {
  // A real hit-rate bar still takes its graded colour.
  const hitBar = { style: {} };
  reducedMotion = true;
  out.graded = [30, 60, 90].map((pct) => {
    Animations.animateCacheHitBar(hitBar, pct);
    return hitBar.style.backgroundColor;
  });
  reducedMotion = false;
  started.splice(0);
  Animations.animateCacheHitBar(hitBar, 60);
  out.tweenedTo = started.map((instance) => instance.params.backgroundColor).filter(Boolean);
}

console.log(JSON.stringify(out));
"""

FUNCTIONS_UNDER_TEST = (
    "function resetTokenComposition() {",
    "function updateTokenCompositionBar(data) {",
)


def _run(tmp_path, scenario):
    (tmp_path / "anime.mjs").write_text(RECORDING_ENGINE, encoding="utf-8")
    for name in ("anime-stop", "reduced-motion", "micro"):
        source = (ANIMATIONS / f"{name}.js").read_text(encoding="utf-8")
        source = source.replace("../anime.esm.js", "./anime.mjs")
        for dependency in ("anime-stop", "reduced-motion"):
            source = source.replace(f"./{dependency}.js", f"./{dependency}.mjs")
        (tmp_path / f"{name}.mjs").write_text(source, encoding="utf-8")
    functions = "\n".join(
        extract_js_function(index_source(), signature) for signature in FUNCTIONS_UNDER_TEST
    )
    harness = tmp_path / "composition.mjs"
    harness.write_text(HARNESS.replace("__FUNCTIONS__", functions), encoding="utf-8")
    return json.loads(run_node(harness, scenario))


def test_cache_read_segment_keeps_its_class_colour_after_refresh_and_range_change(tmp_path):
    out = _run(tmp_path, "refresh-and-range-change")

    assert out["firstPaint"] == {"colour": "", "width": 69.9, "animated": [], "animatedTo": []}
    for paint, share in (
        ("refresh", 69.9),
        ("secondRefresh", 69.9),
        ("rangeChangeHigh", 85.0),
        ("rangeChangeLow", 30.0),
    ):
        assert out[paint]["colour"] == "", (
            f"{paint}: an inline colour overrides the segment's class, so it no longer "
            "matches its legend dot"
        )
        assert out[paint]["animated"] == [["width"]], f"{paint}: only the width may animate"
        assert out[paint]["animatedTo"] == [share], paint


def test_reduced_motion_sets_the_width_and_leaves_the_colour_alone(tmp_path):
    out = _run(tmp_path, "reduced-motion")

    for paint, share in (
        ("firstPaint", 69.9),
        ("refresh", 69.9),
        ("rangeChangeHigh", 85.0),
        ("rangeChangeLow", 30.0),
    ):
        assert out[paint]["colour"] == "", paint
        assert out[paint]["animated"] == [], paint
        assert out[paint]["width"] == share, paint


def test_a_stale_inline_colour_is_cleared_by_the_next_paint(tmp_path):
    out = _run(tmp_path, "stale-inline-colour")

    assert out == {"withoutModule": "", "withModule": "", "reducedMotion": ""}


def test_the_segment_animation_is_still_stopped_by_a_refresh_or_a_reset(tmp_path):
    out = _run(tmp_path, "stopping")

    assert out == {"supersededPaused": True, "resetPaused": True, "resetWidth": "0%"}


def test_a_hit_rate_bar_keeps_its_threshold_colour(tmp_path):
    out = _run(tmp_path, "hit-rate-bar")

    assert out["graded"] == ["#ef4444", "#f59e0b", "#22c55e"]
    assert out["tweenedTo"] == ["#f59e0b"]
