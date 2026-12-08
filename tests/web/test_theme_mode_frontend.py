"""Light/dark mode: System, Light or Dark, and following the OS while on System.

The preference lives in localStorage under ``tokdash-theme``. No stored value means
"system", which follows ``prefers-color-scheme`` live; a stored ``light`` or ``dark``
pins the mode until Settings > Light / dark > System hands it back to the OS.

Everything here runs the shipped JavaScript under node: the ``<head>`` script that
sets ``.dark`` before first paint, and the app-script functions and listeners that
take over once the page is up.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from support.frontend import extract_js_function, index_source, needs_node, run_node

pytestmark = needs_node


def _head_theme_script() -> str:
    """The body of the ``<head>`` script that resolves the mode before first paint."""
    source = index_source()
    marker = source.index("const THEME_PREFERENCES")
    start = source.rindex("<script>", 0, marker) + len("<script>")
    end = source.index("</script>", marker)
    assert start < source.index("<body"), "the theme script must run before the body is parsed"
    return source[start:end]


def _app_theme_wiring() -> str:
    """The app script's Settings-select handler and OS-change listener, as shipped."""
    source = index_source()
    start = source.index("document.getElementById('themeModeSelect').addEventListener(")
    tail = "// Safari before 14\n    }"
    end = source.index(tail, start) + len(tail)
    return source[start:end]


HEAD_HARNESS = """
const head = __HEAD__;
// A fake environment per case: OS colour scheme (null = the engine reports neither),
// stored preference (undefined = nothing stored), clock hour, and blocked storage.
function run({ os, stored, hour = 12, storageThrows = false }) {
  const classes = new Set();
  const document = { documentElement: { classList: {
    toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
  } } };
  const window = { matchMedia: (query) => ({
    matches: os !== null && query === `(prefers-color-scheme: ${os})`,
  }) };
  const localStorage = { getItem: (key) => {
    if (storageThrows) throw new Error('SecurityError');
    return key === 'tokdash-theme' && stored !== undefined ? stored : null;
  } };
  const RealDate = globalThis.Date;
  class FixedDate extends RealDate { getHours() { return hour; } }
  new Function('window', 'document', 'localStorage', 'Date', head)(window, document, localStorage, FixedDate);
  return classes.has('dark') ? 'dark' : 'light';
}
const cases = __CASES__;
process.stdout.write(JSON.stringify(cases.map(run)));
"""


HEAD_CASES = [
    # (case, expected first-paint mode)
    ({"os": "dark"}, "dark"),
    ({"os": "light"}, "light"),
    # The clock no longer overrides an OS that says light: this was dark from 19:00.
    ({"os": "light", "hour": 21}, "light"),
    ({"os": "dark", "hour": 12}, "dark"),
    ({"os": "dark", "stored": "light"}, "light"),
    ({"os": "light", "stored": "dark"}, "dark"),
    ({"os": "dark", "stored": "system"}, "dark"),
    ({"os": "dark", "stored": "blue"}, "dark"),
    ({"os": "dark", "storageThrows": True}, "dark"),
    # An engine that answers neither colour-scheme query falls back to the clock.
    ({"os": None, "hour": 21}, "dark"),
    ({"os": None, "hour": 6}, "dark"),
    ({"os": None, "hour": 12}, "light"),
]


def test_head_script_sets_the_mode_before_first_paint(tmp_path: Path) -> None:
    harness = tmp_path / "head.js"
    harness.write_text(
        HEAD_HARNESS.replace("__HEAD__", json.dumps(_head_theme_script())).replace(
            "__CASES__", json.dumps([case for case, _ in HEAD_CASES])
        ),
        encoding="utf-8",
    )
    got = json.loads(run_node(harness))
    assert got == [expected for _, expected in HEAD_CASES], list(zip(HEAD_CASES, got))


APP_HARNESS = """
// OS colour scheme, flipped by the test, and the MediaQueryList the app listens on.
let osDark = false;
const mediaListeners = [];
const mediaQueryList = __MEDIA_QUERY_LIST__;
const window = {
  matchMedia: (query) => {
    if (query === '(prefers-color-scheme: dark)') return mediaQueryList;
    return { matches: query === '(prefers-color-scheme: light)' && !osDark };
  },
};
function setOs(dark) {
  osDark = dark;
  mediaListeners.forEach((fn) => fn({ matches: dark }));
}

// A value this version does not know (say, one a later release wrote) reads as System.
const store = new Map([['tokdash-theme', 'auto']]);
const localStorage = {
  getItem: (key) => (store.has(key) ? store.get(key) : null),
  setItem: (key, value) => store.set(key, String(value)),
  removeItem: (key) => store.delete(key),
};

const classes = new Set();
const nodes = {};
function makeNode(id, extra = {}) {
  const el = { id, value: '', style: { display: '' }, listeners: {}, ...extra,
    addEventListener(type, fn) { (el.listeners[type] ||= []).push(fn); } };
  nodes[id] = el;
  return el;
}
const select = makeNode('themeModeSelect');
const quickMoon = makeNode('themeQuickMoon');
const quickSun = makeNode('themeQuickSun', { style: { display: 'none' } });
const meta = { content: '' };
const document = {
  documentElement: {
    dataset: { uiTheme: 'paper' },
    classList: {
      toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
      contains: (name) => classes.has(name),
    },
  },
  getElementById: (id) => nodes[id] || null,
  querySelector: (sel) => (sel === 'meta[name="theme-color"]' ? meta : null),
};

let HEAT_COLORS = null;
let rerenders = 0;
function getHeatColors(theme, dark) { return `${theme}-${dark ? 'dark' : 'light'}`; }
function getThemeMetaColor(theme, dark) { return dark ? '#000' : '#fff'; }
function syncProfileMilestonePalette() {}
function rerenderPresentation() { rerenders += 1; }

__HEAD__
__FUNCTIONS__

// What the app script runs at startup, then its listeners.
applyTheme(resolveTheme(getThemePreference()));
__WIRING__

function snapshot(label) {
  const out = {
    label,
    mode: classes.has('dark') ? 'dark' : 'light',
    stored: localStorage.getItem('tokdash-theme'),
    select: select.value,
    quickIcon: quickSun.style.display === 'none' ? 'moon' : 'sun',
    heat: HEAT_COLORS,
    meta: meta.content,
    rerenders,
  };
  rerenders = 0;
  return out;
}
function chooseInSettings(value) {
  select.value = value;
  select.listeners.change.forEach((fn) => fn({ target: select }));
}

const steps = [snapshot('start')];
setOs(true);
steps.push(snapshot('os goes dark'));
setOs(true);
steps.push(snapshot('os reports dark again'));
toggleThemeQuick();
steps.push(snapshot('header toggle'));
setOs(false);
setOs(true);
steps.push(snapshot('os flips while pinned'));
chooseInSettings('system');
steps.push(snapshot('settings: system'));
setOs(false);
steps.push(snapshot('os goes light'));
chooseInSettings('dark');
steps.push(snapshot('settings: dark'));
chooseInSettings('light');
steps.push(snapshot('settings: light'));
setThemePreference('bogus');
steps.push(snapshot('unknown preference'));
process.stdout.write(JSON.stringify(steps));
"""

# Current engines expose addEventListener on a MediaQueryList; Safari before 14 only
# addListener. The app must follow the OS through either.
MEDIA_QUERY_LISTS = {
    "addEventListener": """{
      get matches() { return osDark; },
      addEventListener(type, fn) { if (type === 'change') mediaListeners.push(fn); },
    }""",
    "addListener": """{
      get matches() { return osDark; },
      addListener(fn) { mediaListeners.push(fn); },
    }""",
}


@pytest.mark.parametrize("api", sorted(MEDIA_QUERY_LISTS))
def test_mode_follows_the_os_on_system_and_holds_when_pinned(tmp_path: Path, api: str) -> None:
    source = index_source()
    functions = "\n".join(
        extract_js_function(source, signature)
        for signature in (
            "function isDark() {",
            "function syncThemeModeControl() {",
            "function setThemePreference(preference) {",
            "function toggleThemeQuick() {",
            "function applyTheme(theme) {",
        )
    )
    harness = tmp_path / "app.js"
    harness.write_text(
        APP_HARNESS.replace("__MEDIA_QUERY_LIST__", MEDIA_QUERY_LISTS[api])
        .replace("__HEAD__", _head_theme_script().replace(
            # The startup call is the app script's job in this harness.
            "document.documentElement.classList.toggle('dark', resolveTheme(getThemePreference()) === 'dark');",
            "",
        ))
        .replace("__FUNCTIONS__", functions)
        .replace("__WIRING__", _app_theme_wiring()),
        encoding="utf-8",
    )
    steps = {step.pop("label"): step for step in json.loads(run_node(harness))}

    def expect(mode: str, stored: str | None, select: str, rerenders: int) -> dict:
        return {
            "mode": mode,
            "stored": stored,
            "select": select,
            # The header button shows where a click goes: the moon in light, the sun in dark.
            "quickIcon": "sun" if mode == "dark" else "moon",
            "heat": f"paper-{mode}",
            "meta": "#000" if mode == "dark" else "#fff",
            "rerenders": rerenders,
        }

    assert steps == {
        # An unknown stored value is System, and the OS says light.
        "start": expect("light", "auto", "system", 0),
        "os goes dark": expect("dark", "auto", "system", 1),
        "os reports dark again": expect("dark", "auto", "system", 0),
        # The header button pins the opposite of what is on screen.
        "header toggle": expect("light", "light", "light", 1),
        "os flips while pinned": expect("light", "light", "light", 0),
        # Choosing System clears the pin and adopts the OS mode at once.
        "settings: system": expect("dark", None, "system", 1),
        "os goes light": expect("light", None, "system", 1),
        "settings: dark": expect("dark", "dark", "dark", 1),
        "settings: light": expect("light", "light", "light", 1),
        "unknown preference": expect("light", None, "system", 1),
    }


def test_settings_offers_system_light_and_dark() -> None:
    source = index_source()
    start = source.index('<select id="themeModeSelect"')
    markup = source[start : source.index("</select>", start)]
    options = [
        (chunk.split('value="', 1)[1].split('"', 1)[0], chunk.split('data-i18n="', 1)[1].split('"', 1)[0])
        for chunk in markup.split("<option")[1:]
    ]
    assert options == [("system", "themeSystem"), ("light", "themeLight"), ("dark", "themeDark")]
    assert 'data-i18n-aria="colorMode"' in markup
