"""The Report tab's session-habits panel (issue #97), run under Node.

The panel's code is sliced out of index.html and run over a small stub DOM: the
view model and its observation sentences, the renderer, and the loader that
decides when /api/habits is asked and which answer may paint. The payloads come
from the production fold (``habits.fold_habits``) so the page is tested against
the shape the server actually sends.
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from support.frontend import extract_js_function, index_source, needs_node, run_node
from tokdash.habits import HABIT_THRESHOLDS, fold_habits

HABITS_FUNCTIONS = (
    "function usageReportHabitsReset(refresh = false) {",
    "function usageReportHabitsDue(key) {",
    "function usageReportEnsureHabits({ silent = false } = {}) {",
    "function usageReportArmHabitsReread(key) {",
    "function usageReportHabitsNumber(value, digits = 1) {",
    "function usageReportHabitsWhole(value) {",
    "function usageReportHabitsPair(spread, format) {",
    "function usageReportHabitsObservationText(item) {",
    "function usageReportHabitsModel(payload) {",
    "function usageReportHabitsKpi(label, value, sub, hint) {",
    "function usageReportHabitsLabels() {",
    "function usageReportHabitsCells(tr, texts) {",
    "function usageReportRenderHabitsLoading() {",
    "function usageReportRenderHabits() {",
)

REAL_HELPERS = (
    "function usageReportShare(fraction) {",
    "function usageReportFigure(value, format) {",
    "function usageReportText(el, value) {",
    "function usageReportToolLabel(tool) {",
    "function usageReportNoticeRow(colSpan, message) {",
    "function usageReportServedStale(payload) {",
    "function usageReportSummaryWanted() {",
    "function usageReportSummaryKey() {",
    "function renderLoadingPlaceholder(element, label = t('loading')) {",
)

PRELUDE = r"""
function t(key, vars) { return vars ? `${key}${JSON.stringify(vars)}` : key; }
function textNode(value) { return { tag: '#text', textContent: String(value) }; }
function makeNode(tag, id) {
  const classes = new Set();
  return {
    tag, id, children: [], hidden: false, title: '', dataset: {}, style: {}, colSpan: null, _text: '',
    classList: {
      add: (...names) => names.forEach((name) => classes.add(name)),
      remove: (...names) => names.forEach((name) => classes.delete(name)),
      contains: (name) => classes.has(name),
    },
    get className() { return [...classes].join(' '); },
    set className(value) { classes.clear(); String(value).split(/\s+/).filter(Boolean).forEach((name) => classes.add(name)); },
    get textContent() { return this._text + this.children.map((child) => child.textContent).join(''); },
    set textContent(value) { this._text = String(value); this.children = []; },
    // A fragment hands over its children, as in a browser.
    append(...kids) { kids.forEach((kid) => { if (kid && kid.tag === '#fragment') this.children.push(...kid.children); else this.children.push(typeof kid === 'string' ? textNode(kid) : kid); }); },
    replaceChildren(...kids) { this._text = ''; this.children = []; this.append(...kids); },
  };
}
const elements = {};
const document = {
  hidden: false,
  getElementById: (id) => elements[id] || (elements[id] = makeNode('div', id)),
  createElement: (tag) => makeNode(tag),
  createDocumentFragment: () => makeNode('#fragment'),
};
function langLocale() { return 'en-US'; }
function formatNumber(value) { return String(value); }
function formatTokenCount(value) { return `${value}t`; }
function formatDurationUnits(ms) { return `${ms}ms`; }
function formatToolName(tool) { return `tool:${tool}`; }
function createToolIdentity(tool) { const node = makeNode('span'); node.textContent = `identity:${tool}`; return node; }
const USAGE_REPORT_EM = '—';
const USAGE_REPORT_STALE_REREAD_MS = 12000;
const usageReportState = {
  period: 'month', back: 0, serverId: 'local', active: true, loading: false,
  summaryLoading: false, summaryKey: '',
};
let WINDOW = { date_from: '2026-09-01', date_to: '2026-09-09' };
function usageReportWindows() { return { ...WINDOW }; }
function usageReportServer() { return { id: usageReportState.serverId, label: usageReportState.serverId }; }
// Every request parks until the scenario settles it, so a late answer can be staged.
const requests = [];
function fetchJsonWithRetry(server, url, _options, retry) {
  return new Promise((resolve, reject) => requests.push({ server: server.id, url, retry, resolve, reject }));
}
const timers = [];
function setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; }
function clearTimeout() {}
const pump = async () => { for (let index = 0; index < 6; index += 1) await Promise.resolve(); };
const read = (id) => document.getElementById(id);
const rows = (id) => read(id).children.map((tr) => tr.children.map((cell) => cell.textContent));
const titles = (id) => read(id).children.map((tr) => tr.children.map((cell) => cell.title || ''));
"""


def _program(scenario: str, **payloads: object) -> str:
    source = index_source()
    rows_line = next(
        line.strip()
        for line in source.splitlines()
        if line.strip().startswith("const USAGE_REPORT_HABITS_MODEL_ROWS = ")
    )
    constants = "\n".join(f"const {name} = {json.dumps(value)};" for name, value in payloads.items())
    return "\n".join([
        PRELUDE,
        rows_line,
        extract_js_function(source, "const usageReportHabitsState = {"),
        *(extract_js_function(source, signature) for signature in REAL_HELPERS + HABITS_FUNCTIONS),
        constants,
        scenario,
    ])


def _run(tmp_path: Path, name: str, program: str) -> dict:
    harness = tmp_path / name
    harness.write_text(program, encoding="utf-8")
    return json.loads(run_node(harness))


def _models(peak, window):
    return {"m": {"prompt_tokens": 100, "cache_read_tokens": 0, "peak_share": peak, "window": window}}


def _payload() -> dict:
    """A window with every state the panel draws, through the production fold."""
    def fact(tool, calls, models, prompt=2_000_000, cache=1_800_000, day="2026-09-02"):
        return {
            "tool": tool, "calls": calls, "active_ms": calls * 60_000, "days": [day],
            "prompt_tokens": prompt, "cache_read_tokens": cache, "models": models,
        }

    facts = [
        fact("codex", 30, {"gpt": {"prompt_tokens": 1, "cache_read_tokens": 1, "peak_share": 0.9, "window": 272_000}}),
        fact("codex", 41, {"gpt": {"prompt_tokens": 1, "cache_read_tokens": 1, "peak_share": 0.95, "window": 272_000}}),
        fact("codex", 2, {"gpt": {"prompt_tokens": 1, "cache_read_tokens": 1, "peak_share": 0.2, "window": 272_000}}),
        # No cache read recorded: its reuse must print as unavailable, not 0%.
        fact("reasonix", 1, {"ds": {"prompt_tokens": 50, "cache_read_tokens": 0, "peak_share": None, "window": None}}, cache=0),
        fact("kimi", 7, {"k": {"prompt_tokens": 40, "cache_read_tokens": 8, "peak_share": None, "window": None}}, cache=400_000),
    ]
    # Ten more unmeasured models, so the table has something to cut.
    for index in range(10):
        facts.append(fact("claude", 5 + index, {f"claude-{index}": {
            "prompt_tokens": 10, "cache_read_tokens": 9, "peak_share": None, "window": None,
        }}))
    payload = fold_habits(facts)
    payload["observations"].append({"kind": "from-a-newer-server", "tool": "codex"})
    payload["unavailable_tools"] = ["cline"]
    return payload


# --- the view model -----------------------------------------------------------


@needs_node
def test_the_model_puts_measured_models_first_and_cuts_the_rest(tmp_path: Path) -> None:
    payload = _payload()
    shifted = json.loads(json.dumps(payload))
    shifted["thresholds"]["context_high_share"] = 0.7
    out = _run(tmp_path, "habits-model.js", _program("""
const model = usageReportHabitsModel(PAYLOAD);
const moved = usageReportHabitsModel(SHIFTED);
process.stdout.write(JSON.stringify({
  models: model.models.map((row) => [row.tool, row.model]),
  hidden: model.hiddenModels,
  observations: model.observations,
  rules: model.rules,
  movedRules: moved.rules,
  overLabel: model.overLabel,
  empty: model.isEmpty,
  nothing: usageReportHabitsModel(null),
  blank: usageReportHabitsModel({}).isEmpty,
}));
""", PAYLOAD=payload, SHIFTED=shifted))

    assert out["models"][0] == ["codex", "gpt"], "the measured model leads"
    assert len(out["models"]) == 8 and out["hidden"] == len(payload["models"]) - 8
    # Every observation the page knows is a sentence; an unknown kind is dropped
    # rather than printed as raw fields.
    assert len(out["observations"]) == 2, out["observations"]
    context, cache = out["observations"]
    assert context.startswith("usageReportHabitsObsContext")
    assert json.loads(context[len("usageReportHabitsObsContext"):]) == {
        "n": "2", "m": "3", "tool": "tool:codex", "model": "gpt", "pct": "80%",
    }
    assert json.loads(cache[len("usageReportHabitsObsCache"):]) == {
        "share": "20%", "tool": "tool:kimi", "pct": "50%",
    }
    # The thresholds printed are the payload's, not a copy kept in the page.
    assert json.loads(out["rules"][len("usageReportHabitsRules"):]) == {
        "context": "80%", "cache": "50%", "tokens": f"{HABIT_THRESHOLDS['cache_min_prompt_tokens']}t",
    }
    assert '"context":"70%"' in out["movedRules"]
    assert '"pct":"80%"' in out["overLabel"]
    assert out["empty"] is False
    assert out["nothing"] is None and out["blank"] is True


# --- the render -----------------------------------------------------------------


@needs_node
def test_the_panel_prints_dashes_where_nothing_was_recorded(tmp_path: Path) -> None:
    out = _run(tmp_path, "habits-render.js", _program("""
usageReportHabitsState.key = usageReportSummaryKey();
usageReportHabitsState.data = PAYLOAD;
usageReportRenderHabits();
const kpis = read('usageReportHabitsKpis').children.map((box) => box.children.map((node) => node.textContent));
process.stdout.write(JSON.stringify({
  kpis,
  agents: rows('usageReportHabitsAgentsBody'),
  models: rows('usageReportHabitsModelsBody'),
  modelTitles: titles('usageReportHabitsModelsBody'),
  note: read('usageReportHabitsModelsNote').textContent,
  observations: read('usageReportHabitsObservations').children.map((li) => [li.textContent, li.className]),
  rules: read('usageReportHabitsRules').textContent,
  bodyHidden: read('usageReportHabitsBody').hidden,
  stateHidden: read('usageReportHabitsState').hidden,
  requests: requests.length,
}));
""", PAYLOAD=_payload()))

    assert out["bodyHidden"] is False and out["stateHidden"] is True
    assert out["requests"] == 0, "an answered window is never asked again"
    labels = [box[0] for box in out["kpis"]]
    assert labels == [
        "usageReportHabitsPerDay", "usageReportHabitsEvents",
        "usageReportHabitsActive", "usageReportHabitsCache",
    ]

    agents = {row[0]: row[1:] for row in out["agents"]}
    assert agents["identity:reasonix"][-1] == "—", "no cache reads recorded is not 0% reuse"
    assert agents["identity:kimi"][-1] == "20%"
    # Event counts print whole: the codex spread is 2, 30, 41 -> median 30, p75 35.5.
    assert agents["identity:codex"][2] == "30 · 36"

    models = {row[0]: row[1:] for row in out["models"]}
    assert models["gpttool:codex"] == ["3", "272000t", "90% · 93%", "2 / 3", "100%"]
    unmeasured = models["dstool:reasonix"]
    assert unmeasured[1:4] == ["—", "—", "—"], "an unknown window prints no utilisation"
    assert unmeasured[4] == "—"
    peak_title = out["modelTitles"][0][3]
    assert peak_title.startswith("usageReportHabitsPeakMax") and '"pct":"95%"' in peak_title
    assert out["note"].startswith("usageReportHabitsMore")

    assert [cls for _text, cls in out["observations"]] == ["", ""]
    assert out["rules"].startswith("usageReportHabitsRules")
    assert "usageReportHabitsToolsMissing" in out["rules"] and "tool:cline" in out["rules"]


@needs_node
def test_an_empty_window_and_a_failed_request_say_so(tmp_path: Path) -> None:
    out = _run(tmp_path, "habits-empty.js", _program("""
const out = {};
usageReportHabitsState.key = usageReportSummaryKey();
usageReportHabitsState.data = EMPTY;
usageReportRenderHabits();
out.kpis = read('usageReportHabitsKpis').children.map((box) => box.children[1].textContent);
out.agents = rows('usageReportHabitsAgentsBody');
out.observations = read('usageReportHabitsObservations').children.map((li) => [li.textContent, li.className]);

usageReportHabitsState.data = null;
usageReportHabitsState.error = new Error('404 Not Found');
usageReportRenderHabits();
out.errorText = read('usageReportHabitsState').textContent;
out.errorHidden = [read('usageReportHabitsState').hidden, read('usageReportHabitsBody').hidden];
process.stdout.write(JSON.stringify(out));
""", EMPTY=fold_habits([])))

    assert out["kpis"] == ["—", "—", "—", "—"]
    assert out["agents"] == [["usageReportEmptyPeriod"]]
    assert out["observations"] == [["usageReportHabitsObsNone", "is-quiet"]]
    assert out["errorText"] == 'usageReportHabitsUnavailable{"error":"404 Not Found"}'
    assert out["errorHidden"] == [False, True]


# --- the loader -----------------------------------------------------------------


LOADER_SCENARIO = r"""
(async () => {
  const out = {};
  // The summary pair has not answered for this window: nothing is asked yet,
  // and the panel waits on placeholders.
  usageReportRenderHabits();
  out.beforeSummary = requests.length;
  out.placeholder = read('usageReportHabitsKpis').children[0].children[1].className;

  usageReportState.summaryKey = usageReportSummaryKey();
  usageReportRenderHabits();
  usageReportRenderHabits();
  out.afterSummary = requests.map((entry) => entry.url);
  requests[0].resolve(PAYLOAD);
  await pump();
  out.paintedKey = usageReportHabitsState.key;
  out.painted = read('usageReportHabitsAgentsBody').children.length;
  usageReportRenderHabits();
  out.askedAgain = requests.length;

  // Refresh: the next request recomputes, and only that one.
  usageReportHabitsReset(true);
  out.resetPlaceholder = read('usageReportHabitsKpis').children[0].children[1].className;
  usageReportRenderHabits();
  out.refreshUrl = requests.at(-1).url;
  requests.at(-1).resolve(PAYLOAD);
  await pump();
  usageReportHabitsReset(false);
  usageReportRenderHabits();
  out.afterRefreshUrl = requests.at(-1).url;

  // Another server is picked while that request is out: its answer is for a
  // report no longer on screen, and must not paint.
  const late = requests.at(-1);
  usageReportState.serverId = 'remote';
  usageReportState.summaryKey = usageReportSummaryKey();
  late.resolve({ ...PAYLOAD, marker: 'local' });
  await pump();
  out.lateKey = usageReportHabitsState.key;
  usageReportRenderHabits();
  out.remote = { server: requests.at(-1).server, count: requests.length };
  requests.at(-1).resolve({ ...PAYLOAD, marker: 'remote' });
  await pump();
  out.remoteMarker = usageReportHabitsState.data.marker;
  out.remoteKey = usageReportHabitsState.key;

  // A failure while the reader is elsewhere is owed, not recorded.
  usageReportHabitsReset(false);
  usageReportRenderHabits();
  usageReportState.active = false;
  requests.at(-1).reject(new Error('left'));
  await pump();
  out.awayKey = usageReportHabitsState.key;
  out.awayError = usageReportHabitsState.error ? usageReportHabitsState.error.message : null;
  // Leaving also stops the retry chain.
  out.retryStops = requests.at(-1).retry.shouldContinue();
  usageReportState.active = true;
  usageReportRenderHabits();
  const back = requests.length;
  requests.at(-1).reject(new Error('503'));
  await pump();
  out.backAsked = back;
  out.failed = [usageReportHabitsState.key === usageReportSummaryKey(), usageReportHabitsState.error.message];

  // Served out of an entry being recomputed: one quiet re-read, no refresh.
  usageReportHabitsReset(false);
  usageReportRenderHabits();
  requests.at(-1).resolve({ ...PAYLOAD, marker: 'stale', response_cache: { status: 'stale' } });
  await pump();
  out.timer = timers.map((entry) => entry.ms);
  const before = requests.length;
  timers.at(-1).fn();
  out.reread = { asked: requests.length - before, url: requests.at(-1).url };
  requests.at(-1).reject(new Error('blip'));
  await pump();
  out.afterBlip = [usageReportHabitsState.data && usageReportHabitsState.data.marker, usageReportHabitsState.error];
  process.stdout.write(JSON.stringify(out));
})();
"""


@needs_node
def test_habits_are_asked_after_the_summary_and_only_for_the_window_on_screen(tmp_path: Path) -> None:
    out = _run(tmp_path, "habits-loader.js", _program(LOADER_SCENARIO, PAYLOAD=_payload()))

    assert out["beforeSummary"] == 0, "asked while the summary pair was still out"
    assert "tokdash-loading-placeholder" in out["placeholder"]

    assert len(out["afterSummary"]) == 1, "two renders asked twice"
    url = urlsplit(out["afterSummary"][0])
    query = parse_qs(url.query)
    assert url.path == "/api/habits"
    assert query == {
        "date_from": ["2026-09-01"], "date_to": ["2026-09-09"], "include_review_sessions": ["true"],
    }, query
    assert out["paintedKey"] == "local|2026-09-01|2026-09-09"
    assert out["painted"] > 0 and out["askedAgain"] == 1

    assert "tokdash-loading-placeholder" in out["resetPlaceholder"]
    assert parse_qs(urlsplit(out["refreshUrl"]).query)["refresh"] == ["1"]
    assert "refresh" not in parse_qs(urlsplit(out["afterRefreshUrl"]).query)

    # Multi-server: the report reads one server at a time, and an answer from the
    # server it has left never paints over the one it now reads.
    assert out["lateKey"] == "", "the previous server's answer was kept"
    assert out["remote"]["server"] == "remote"
    assert out["remoteMarker"] == "remote" and out["remoteKey"].startswith("remote|")

    assert out["awayKey"] == "" and out["awayError"] is None
    assert out["retryStops"] is False
    assert out["failed"] == [True, "503"]

    assert out["timer"][-1] == 12000
    assert out["reread"]["asked"] == 1
    assert "refresh" not in parse_qs(urlsplit(out["reread"]["url"]).query)
    assert out["afterBlip"] == ["stale", None], "a failed quiet re-read must not blank the panel"


def test_the_report_asks_habits_with_the_review_filter_the_hero_uses() -> None:
    """The panel's session count is the hero's only if both pin the same filter."""
    source = index_source()
    ensure = extract_js_function(source, "function usageReportEnsureHabits({ silent = false } = {}) {")
    assert "include_review_sessions=true" in ensure
    assert "/api/active-time?include_review_sessions=true" in source
