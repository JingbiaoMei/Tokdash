"""`tokdash setup`'s language: the catalogue, the question, and the saved choice.

The flow through ``tokdash setup`` itself (asking first, printing in Chinese, saving only
after a successful apply) is in ``test_onboard.py``, beside the other interactive setup
tests and their fixtures.
"""
from __future__ import annotations

import ast
import json
import string
from pathlib import Path

import pytest

from tokdash.onboard import engine, paths, plan, setup_i18n

ONBOARD = Path(engine.__file__).parent
TRANSLATED_MODULES = ("engine.py", "plan.py")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKDASH_DATA_DIR", str(tmp_path / "dd"))
    monkeypatch.delenv(setup_i18n.ENV_VAR, raising=False)
    setup_i18n.set_language("en")
    yield
    setup_i18n.set_language("en")


def _translated_strings() -> set[str]:
    """Every English string setup passes through ``_t``, read from the source."""
    found = {plan.REMOTE_ACCESS_PREFIX}
    for name in TRANSLATED_MODULES:
        tree = ast.parse((ONBOARD / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_t":
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    found.add(arg.value)
                else:
                    # Only the shared prefix constant is passed by name; anything else
                    # would escape the coverage check below.
                    assert ast.unparse(arg) in {"REMOTE_ACCESS_PREFIX", "plan.REMOTE_ACCESS_PREFIX"}, (
                        f"{name}: _t() needs a string literal, got {ast.unparse(arg)}"
                    )
    return found


def _fields(template: str) -> set[str]:
    return {field for _, field, _, _ in string.Formatter().parse(template) if field}


def test_every_setup_string_has_a_chinese_entry():
    missing = sorted(_translated_strings() - set(setup_i18n._ZH))
    assert not missing, f"add these to setup_i18n._ZH: {missing}"


def test_catalogue_has_no_entries_setup_no_longer_prints():
    stale = sorted(set(setup_i18n._ZH) - _translated_strings())
    assert not stale, f"remove these from setup_i18n._ZH: {stale}"


@pytest.mark.parametrize("english", sorted(setup_i18n._ZH))
def test_chinese_entry_keeps_the_placeholders(english):
    chinese = setup_i18n._ZH[english]
    assert _fields(chinese) == _fields(english)
    # Multi-line paragraphs are printed line by line; the translation keeps it a paragraph.
    assert ("\n" in chinese) == ("\n" in english)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("en", "en"), ("EN", "en"), ("en_GB.UTF-8", "en"), ("english", "en"),
        ("zh", "zh"), ("zh-CN", "zh"), ("zh_CN.UTF-8", "zh"), ("zh-Hans", "zh"), ("zh_TW", "zh"),
        ("中文", "zh"), ("简体中文", "zh"),
        ("ja", None), ("C.UTF-8", None), ("", None), ("  ", None), (None, None), (2, None),
    ],
)
def test_normalize(value, expected):
    assert setup_i18n.normalize(value) == expected


def test_tr_falls_back_to_english_and_fills_placeholders():
    assert setup_i18n.tr("Setup failed: {error}", error="boom") == "Setup failed: boom"
    setup_i18n.set_language("zh")
    assert setup_i18n.tr("Setup failed: {error}", error="boom") == "设置失败：boom"
    # A message with no entry still prints, in English.
    assert setup_i18n.tr("not in the catalogue {x}", x=1) == "not in the catalogue 1"


def test_locale_language_reads_the_first_set_variable(monkeypatch):
    monkeypatch.setenv("LC_ALL", "")
    monkeypatch.setenv("LC_MESSAGES", "zh_CN.UTF-8")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    assert setup_i18n.locale_language() == "zh"
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    assert setup_i18n.locale_language() is None


def _answers(*replies):
    prompts: list[str] = []
    queue = iter(replies)

    def fake_input(prompt=""):
        prompts.append(prompt)
        reply = next(queue)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    return fake_input, prompts


@pytest.mark.parametrize(
    ("default", "replies", "expected", "asked"),
    [
        ("en", [""], "en", ["Choose / 选择 [1]: "]),
        ("zh", [""], "zh", ["Choose / 选择 [2]: "]),
        ("en", ["2"], "zh", ["Choose / 选择 [1]: "]),
        ("zh", ["1"], "en", ["Choose / 选择 [2]: "]),
        ("en", ["zh-CN"], "zh", ["Choose / 选择 [1]: "]),
        ("en", ["中文"], "zh", ["Choose / 选择 [1]: "]),
        ("en", ["3", "2"], "zh", ["Choose / 选择 [1]: ", "Choose / 选择 [1]: "]),
        ("zh", ["x", "y", "z"], "zh", ["Choose / 选择 [2]: ", "Choose / 选择 [2]: ", "Choose / 选择 [2]: "]),
        ("zh", [EOFError()], "zh", ["Choose / 选择 [2]: "]),
    ],
)
def test_prompt_language(capsys, default, replies, expected, asked):
    fake_input, prompts = _answers(*replies)
    assert setup_i18n.prompt_language(default, fake_input) == expected
    assert prompts == asked
    out = capsys.readouterr().out
    assert out.startswith("Language / 语言\n  1) English\n  2) 简体中文\n")


def test_prompt_language_lets_ctrl_c_through():
    fake_input, _ = _answers(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        setup_i18n.prompt_language("en", fake_input)


def test_save_language_keeps_other_settings():
    cfg = paths.config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"update_check": True, "quota": {"enabled": False}}), encoding="utf-8")
    assert setup_i18n.saved_language() is None

    setup_i18n.save_language("zh-CN")

    assert json.loads(cfg.read_text(encoding="utf-8")) == {
        "language": "zh", "quota": {"enabled": False}, "update_check": True,
    }
    assert setup_i18n.saved_language() == "zh"


def test_save_language_refuses_an_unknown_language():
    with pytest.raises(ValueError):
        setup_i18n.save_language("ja")
    assert not paths.config_path().exists()


@pytest.mark.parametrize("stored", ['{"language": "ja"}', '{"language": 3}', "[]", "not json"])
def test_saved_language_ignores_what_it_cannot_use(stored):
    cfg = paths.config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text(stored, encoding="utf-8")
    assert setup_i18n.saved_language() is None


def test_display_width_counts_cjk_as_two_columns():
    assert setup_i18n.display_width("Status:") == 7
    assert setup_i18n.display_width("状态：") == 6


def _systemd_result():
    return {
        "ok": True, "action": "setup", "url": "http://127.0.0.1:55423", "bind": "127.0.0.1", "port": 55423,
        "service": {"type": "systemd-user", "name": "tokdash"}, "notes": [], "warnings": [],
    }


def test_english_result_layout_is_unchanged(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    engine._print_setup_result(_systemd_result())
    out = capsys.readouterr().out
    assert "    Local:   http://127.0.0.1:55423\n" in out
    assert "    Remote:  use the Tailscale Serve command below, or use SSH forwarding\n" in out
    assert "    Status:   systemctl --user status tokdash --no-pager\n" in out
    assert "    Logs:     journalctl --user -u tokdash -f\n" in out
    assert "    Restart:  systemctl --user restart tokdash\n" in out
    assert "    Remove:   tokdash uninstall\n" in out


def test_chinese_result_lines_up_its_values(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    setup_i18n.set_language("zh")
    engine._print_setup_result(_systemd_result())
    out = capsys.readouterr().out
    assert "Tokdash 正在作为用户服务运行。" in out
    rows = [line for line in out.splitlines() if line.startswith("    ") and "：" in line]
    labels = ("状态：", "日志：", "重启：", "移除：")
    manage = [row for row in rows if row.strip().startswith(labels)]
    assert len(manage) == 4
    columns = {setup_i18n.display_width(row) - setup_i18n.display_width(row.split("：", 1)[1].lstrip()) for row in manage}
    assert len(columns) == 1, manage


def test_chinese_result_drops_the_remote_hint_once_tailscale_has_a_url():
    setup_i18n.set_language("zh")
    remote = setup_i18n.tr(plan.REMOTE_ACCESS_PREFIX) + " `tailscale serve ...`"
    url_note = setup_i18n.tr(
        "Tailscale URL: {url} (tailnet only; write actions stay disabled through Serve).",
        url="https://tokdash-node.example.test/tokdash",
    )
    notes = engine._setup_result_notes({"tailscale_url": "https://x", "notes": [remote, url_note]})
    assert notes == [url_note]
