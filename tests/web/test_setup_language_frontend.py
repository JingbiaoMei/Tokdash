"""The dashboard's starting language follows `tokdash setup` until the browser picks one.

`tokdash setup` saves the language it ran in to ``config.json``; the server writes it into
the page as ``window.TOKDASH_SETUP_LANG``. A browser with nothing stored under
``tokdash-lang`` starts in that language, and its Settings select shows it. Any choice
made in the dashboard, System included, is stored and wins from then on.
"""
from __future__ import annotations

import json

import pytest

import tokdash.api as api
from support.frontend import index_source, needs_node, run_node
from tokdash.onboard import paths, setup_i18n


def _language_init() -> str:
    """The shipped language bootstrap: locales, browser detection, and the two initial values."""
    source = index_source()
    start = source.index("    const LANG_LOCALES = {")
    end = source.index("    function isOverviewActive()", start)
    return source[start:end]


HARNESS = """
const init = __INIT__;
function run({ setup, stored, browser }) {
  const I18N = { en: {}, zh: {}, ja: {}, ko: {}, es: {}, pt: {} };
  const window = { TOKDASH_SETUP_LANG: setup };
  const navigator = { language: browser };
  const localStorage = { getItem: (key) => (key === 'tokdash-lang' && stored !== undefined ? stored : null) };
  return new Function('I18N', 'window', 'navigator', 'localStorage',
    init + '\\nreturn [currentLang, selectedLang];')(I18N, window, navigator, localStorage);
}
process.stdout.write(JSON.stringify(__CASES__.map(run)));
"""

CASES = [
    # (case, [currentLang, selectedLang])
    ({"setup": "zh", "browser": "en-US"}, ["zh", "zh"]),
    ({"setup": "en", "browser": "zh-CN"}, ["en", "en"]),
    # Nothing from setup: the browser's language, shown as System, as before.
    ({"setup": "", "browser": "zh-CN"}, ["zh", "system"]),
    # The page served without the server filling it in.
    ({"setup": "__TOKDASH_SETUP_LANG__", "browser": "ja-JP"}, ["ja", "system"]),
    ({"setup": "toString", "browser": "ko-KR"}, ["ko", "system"]),
    # A choice made in the dashboard wins, System included.
    ({"setup": "zh", "stored": "ja", "browser": "en-US"}, ["ja", "ja"]),
    ({"setup": "zh", "stored": "system", "browser": "es-ES"}, ["es", "system"]),
    ({"setup": "zh", "stored": "xx", "browser": "pt-BR"}, ["zh", "zh"]),
]


@needs_node
def test_starting_language_follows_setup_until_the_browser_picks(tmp_path):
    script = tmp_path / "lang.js"
    script.write_text(
        HARNESS.replace("__INIT__", json.dumps(_language_init()))
        .replace("__CASES__", json.dumps([case for case, _ in CASES])),
        encoding="utf-8",
    )
    assert json.loads(run_node(script)) == [expected for _, expected in CASES]


def test_setup_language_placeholder_sits_in_the_head_before_the_app():
    source = index_source()
    placeholder = source.index('window.TOKDASH_SETUP_LANG = "__TOKDASH_SETUP_LANG__";')
    assert placeholder < source.index("<body")
    assert placeholder < source.index("function setupLang()")


@pytest.mark.parametrize(("saved", "served"), [(None, ""), ("zh", "zh"), ("en", "en")])
def test_server_writes_the_saved_setup_language_into_the_page(monkeypatch, tmp_path, saved, served):
    monkeypatch.setenv("TOKDASH_DATA_DIR", str(tmp_path / "dd"))
    if saved:
        setup_i18n.save_language(saved)
    html = api._render_dashboard_html("")
    assert f'window.TOKDASH_SETUP_LANG = "{served}";' in html
    assert "__TOKDASH_SETUP_LANG__" not in html


def test_server_ignores_a_language_the_dashboard_cannot_use(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKDASH_DATA_DIR", str(tmp_path / "dd"))
    cfg = paths.config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"language": "\\"</script>"}', encoding="utf-8")
    assert 'window.TOKDASH_SETUP_LANG = "";' in api._render_dashboard_html("")
