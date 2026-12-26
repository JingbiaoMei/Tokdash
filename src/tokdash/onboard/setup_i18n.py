"""The language `tokdash setup` speaks: English or Simplified Chinese.

Interactive setup asks for its language before anything else, as the cosyncing setup
does, and prints the rest of the run in it. ``TOKDASH_SETUP_LANG`` answers the question
in advance. The choice is saved to ``config.json`` as ``language`` once setup applies,
and the dashboard opens in it in any browser that has not picked a language of its own
(see ``api._render_dashboard_html``).

Source strings are English and double as catalogue keys, gettext style: ``tr(text)``
returns the Chinese entry while Chinese is selected, and the English text otherwise or
when an entry is missing, so a message added without a translation still prints.
``tests/onboard/test_setup_language.py`` fails on a missing entry or a placeholder that
does not match, so it never ships that way.

Machine output never changes language: ``--json`` runs in English whatever was chosen,
and so do --auto, --yes and non-terminal runs unless ``TOKDASH_SETUP_LANG`` asks
otherwise. Only setup is translated; doctor, update, uninstall and the TUI stay English.
"""
from __future__ import annotations

import json
import os
import unicodedata
from typing import Callable, Optional

from . import paths

LANGUAGES = (("en", "English"), ("zh", "简体中文"))
DEFAULT_LANGUAGE = "en"
ENV_VAR = "TOKDASH_SETUP_LANG"
CONFIG_KEY = "language"

_current = DEFAULT_LANGUAGE


def normalize(value: object) -> Optional[str]:
    """Map a language name or locale (``zh``, ``zh-CN``, ``zh_CN.UTF-8``, ``en-GB``) to a code.

    Every Chinese variant reads Simplified, as it does in the dashboard. Anything else
    returns ``None``.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text in {"中文", "简体中文"}:
        return "zh"
    text = text.lower().replace("_", "-").split(".", 1)[0].split("@", 1)[0]
    if text in {"en", "english"} or text.startswith("en-"):
        return "en"
    if text in {"zh", "chinese"} or text.startswith("zh-"):
        return "zh"
    return None


def env_language() -> Optional[str]:
    return normalize(os.environ.get(ENV_VAR))


def locale_language() -> Optional[str]:
    """The terminal's language, from the first locale variable that is set.

    Used only to pre-select the answer to the language question.
    """
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name, "").strip()
        if value:
            return normalize(value)
    return None


def _read_config() -> dict:
    try:
        data = json.loads(paths.config_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def saved_language() -> Optional[str]:
    """The language an earlier setup saved, or ``None``. Read by the dashboard as well."""
    return normalize(_read_config().get(CONFIG_KEY))


def save_language(lang: str) -> None:
    """Record ``lang`` in ``config.json``, keeping every other key. Raises OSError."""
    code = normalize(lang)
    if code is None:
        raise ValueError(f"unsupported setup language: {lang!r}")
    path = paths.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _read_config()
    data[CONFIG_KEY] = code
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def set_language(lang: Optional[str]) -> None:
    global _current
    _current = normalize(lang) or DEFAULT_LANGUAGE


def current_language() -> str:
    return _current


def tr(text: str, /, **kwargs: object) -> str:
    """Translate ``text`` into the current language, then fill its ``{name}`` placeholders."""
    template = _ZH.get(text, text) if _current == "zh" else text
    return template.format(**kwargs) if kwargs else template


def display_width(text: str) -> int:
    """Terminal columns ``text`` takes: wide (CJK) characters take two."""
    return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text)


def prompt_language(default: str, input_fn: Optional[Callable[[str], str]] = None) -> str:
    """Ask which language setup should use; Enter keeps ``default``.

    The question itself is bilingual, since nothing is known about the reader yet. An
    exhausted stdin keeps the default. Ctrl-C propagates so setup can abort.
    """
    ask = input_fn or input  # looked up per call, so a patched input() is honoured
    default = normalize(default) or DEFAULT_LANGUAGE
    numbers = {str(i): code for i, (code, _) in enumerate(LANGUAGES, start=1)}
    default_number = next(n for n, code in numbers.items() if code == default)
    print("Language / 语言")
    for number, (_, label) in zip(numbers, LANGUAGES):
        print(f"  {number}) {label}")
    for _ in range(3):
        try:
            answer = ask(f"Choose / 选择 [{default_number}]: ").strip()
        except EOFError:
            print()
            return default
        if not answer:
            return default
        chosen = numbers.get(answer) or normalize(answer)
        if chosen:
            return chosen
        print("  Enter 1 or 2. / 请输入 1 或 2。")
    return default


# English source text -> Simplified Chinese. Placeholders ({name}) must match the
# English exactly; the test suite checks both the coverage and the placeholders.
_ZH = {
    # cmd_setup
    "Not a terminal and neither --auto nor --yes was given; nothing was changed. "
    "Re-run with `tokdash setup --auto` to apply.":
        "当前不是终端，且没有指定 --auto 或 --yes；没有做任何更改。请用 `tokdash setup --auto` 重新运行以应用。",
    "Apply this setup?": "应用此设置？",
    "Aborted; nothing was changed.": "已取消；没有做任何更改。",
    "Could not save the language choice; the dashboard keeps its current language.":
        "无法保存语言选择；仪表盘保持当前语言。",
    "Opened dashboard in your browser: {url}": "已在浏览器中打开仪表盘：{url}",

    # plan summary
    "Tokdash setup plan": "Tokdash 设置计划",
    "URL:": "地址：",
    "Runtime:": "运行时：",
    "Service:": "服务：",
    "Data dir:": "数据目录：",
    "setup-owned": "由 setup 管理",
    "kept on uninstall": "卸载时保留",
    "Will:": "将会：",
    "Blocked": "已阻止",
    "(will NOT run until the issues below are resolved):": "（解决以下问题之前不会执行）：",

    # plan.py: changes, notes, warnings, blockers
    "--auto refuses to bind {bind} (non-loopback). Re-run interactively to confirm remote exposure.":
        "--auto 拒绝绑定 {bind}（非回环地址）。请以交互方式重新运行，以确认对外暴露。",
    "Binding {bind} exposes an UNAUTHENTICATED API. Write endpoints stay disabled unless "
    "bound to loopback; prefer `tailscale serve` or `ssh -L` for remote access.":
        "绑定 {bind} 会暴露一个【无身份验证】的 API。除非绑定在回环地址上，写入接口会保持禁用；"
        "远程访问建议使用 `tailscale serve` 或 `ssh -L`。",
    "create managed venv at {path} and install Tokdash": "在 {path} 创建受管 venv 并安装 Tokdash",
    "The service will use the current interpreter ({python}). If that is a "
    "throwaway/conda env, prefer `--runtime venv` so the service survives env changes.":
        "服务将使用当前解释器（{python}）。如果这是临时环境或 conda 环境，建议使用 `--runtime venv`，"
        "这样环境变化后服务仍能运行。",
    "already serving another Tokdash install, held by {holder} — a WSL distro "
    "mirrors its localhost onto this port":
        "已被另一个 Tokdash 安装占用（进程：{holder}）— 某个 WSL 发行版把它的 localhost 映射到了这个端口",
    "already serving another Tokdash install, held by {holder}": "已被另一个 Tokdash 安装占用（进程：{holder}）",
    "already serving another Tokdash install": "已被另一个 Tokdash 安装占用",
    "(not Tokdash)": "（不是 Tokdash）",
    "Port {port} already serves Tokdash; setup will point the service at it.":
        "端口 {port} 上已经运行着 Tokdash；setup 会让服务使用这个端口。",
    "Port {port} is busy, but --force will replace the existing unmarked "
    "tokdash.service at {unit} and restart it.":
        "端口 {port} 已被占用，但 --force 会替换 {unit} 处未标记的 tokdash.service 并重启它。",
    "port {port} is busy and no free port was found nearby.": "端口 {port} 已被占用，附近也没有找到空闲端口。",
    "Port {port} is busy: {reason}; auto-picked {free}.": "端口 {port} 已被占用：{reason}；已自动改用 {free}。",
    "Port {port} is busy: {reason}; re-run with --port <free> or --auto to auto-pick.":
        "端口 {port} 已被占用：{reason}；请用 --port <空闲端口> 重新运行，或用 --auto 自动选择。",
    "Port {port} is busy: {reason}; `tokdash serve` will need a free --port.":
        "端口 {port} 已被占用：{reason}；`tokdash serve` 需要用 --port 指定一个空闲端口。",
    "{path} already exists and was not created by tokdash setup; refusing to "
    "overwrite it. Re-run with --force to replace it, or remove it first.":
        "{path} 已存在，且不是由 tokdash setup 创建的，因此不会覆盖它。请用 --force 重新运行以替换它，或先删除它。",
    "write {path}": "写入 {path}",
    "enable + start the systemd user service": "启用并启动 systemd 用户服务",
    "load + start the launchd user agent": "加载并启动 launchd 用户代理",
    "register + start the Windows Task Scheduler task": "注册并启动 Windows 任务计划程序任务",
    "No background service will be created; start Tokdash with `tokdash serve` "
    "(see the URL above for the bind/port).":
        "不会创建后台服务；请用 `tokdash serve` 启动 Tokdash（绑定地址和端口见上方的地址）。",
    "install Tailscale, then `{command}`": "安装 Tailscale，然后运行 `{command}`",
    "Remote access (optional, explicit):": "远程访问（可选，需明确开启）：",
    "{hint}, or `ssh -L {port}:127.0.0.1:{port} <host>`. "
    "Signed-in tailnet users can change settings through Serve; other web proxies are read-only.":
        "{hint}，或 `ssh -L {port}:127.0.0.1:{port} <host>`。已登录的 tailnet 用户可以通过 Serve 更改设置；其他网页代理只能读取。",
    "write manifest {path}": "写入安装清单 {path}",

    # setup result
    "Setup failed: {error}": "设置失败：{error}",
    "Tokdash is running as a user service.": "Tokdash 正在作为用户服务运行。",
    "Tokdash is running as a launchd user agent.": "Tokdash 正在作为 launchd 用户代理运行。",
    "Tokdash is running as a Windows Task Scheduler task.": "Tokdash 正在作为 Windows 任务计划程序任务运行。",
    "Tokdash setup recorded.": "Tokdash 设置已记录。",
    "Manage:": "管理：",
    "Status:": "状态：",
    "Logs:": "日志：",
    "Restart:": "重启：",
    "Remove:": "移除：",
    "Run:": "运行：",
    "Open:": "打开：",
    "Local:": "本机：",
    "Tailnet:": "Tailnet：",
    "Remote:": "远程：",
    "use the Tailscale Serve command below, or use SSH forwarding": "使用下方的 Tailscale Serve 命令，或使用 SSH 端口转发",

    # Tailscale offer
    "Expose Tokdash on your tailnet? This runs: {command}": "要在你的 tailnet 上开放 Tokdash 吗？这会运行：{command}",
    "(Devices on your tailnet can view the dashboard; signed-in users can also change its settings.)":
        "（tailnet 上的设备可以查看仪表盘；已登录的用户还可以更改其设置。）",
    "Run it now?": "现在运行吗？",
    "Skipped — run the command above yourself to expose it later.": "已跳过 — 以后想开放时，自己运行上面的命令即可。",
    "Could not record a Tailscale exposure for revert (install.json is unreadable or "
    "not writable). Skipping Tailscale Serve; fix the manifest and re-run, or expose it "
    "yourself with: {command}":
        "无法记录 Tailscale 开放设置以便撤销（install.json 无法读取或写入）。已跳过 Tailscale Serve；"
        "请修复安装清单后重新运行，或自己运行以下命令开放：{command}",
    "Tailscale denied Serve configuration for this user.": "Tailscale 拒绝了当前用户配置 Serve。",
    "Tailscale can grant your user permission to manage Serve without sudo:":
        "Tailscale 可以授予你的用户无需 sudo 即可管理 Serve 的权限：",
    "Run this one-time sudo command and retry Tailscale Serve?": "运行这条一次性的 sudo 命令，然后重试 Tailscale Serve 吗？",
    "tailscale operator grant failed: {error}": "tailscale 授权失败：{error}",
    "Run manually: {command}": "请手动运行：{command}",
    "tailscale serve failed: {error}": "tailscale serve 失败：{error}",
    "Run manually once: {command}": "请手动运行一次：{command}",
    "Then retry: {command}": "然后重试：{command}",
    "Tailscale Serve started, but the URL could not be written to install.json "
    "(unreadable or not writable). `tokdash uninstall` still reverts it; if it misses, "
    "run: {command}":
        "Tailscale Serve 已启动，但地址无法写入 install.json（无法读取或写入）。`tokdash uninstall` 仍会撤销它；"
        "如果没有撤销，请运行：{command}",
    "Tailscale URL: {url} (tailnet only; signed-in users can also change settings).":
        "Tailscale 地址：{url}（仅限 tailnet；已登录的用户还可以更改设置）。",
    "Tailscale Serve configured: {url} (`tokdash uninstall` will revert it).":
        "Tailscale Serve 已配置：{url}（`tokdash uninstall` 会撤销它）。",
    "Tailscale Serve configured; `tokdash uninstall` will revert it.":
        "Tailscale Serve 已配置；`tokdash uninstall` 会撤销它。",

    # update notices
    "Update notices (optional)": "更新提醒（可选）",
    "Tokdash can do a one-time, opt-in PyPI version check when the dashboard loads\n"
    "and show an \"update available\" badge. Read-only; it never auto-upgrades\n"
    "anything. Toggle it later from the dashboard's \"Enable update notices\" link.":
        "开启后，Tokdash 会在仪表盘加载时向 PyPI 查询一次最新版本，\n"
        "并显示“有可用更新”标记。只读，从不自动升级任何东西。\n"
        "之后可以在仪表盘的“开启更新提醒”链接中切换。",
    "Enable update notices?": "开启更新提醒？",
    "Update notices disabled. Enable them any time from the dashboard.": "更新提醒已关闭。随时可以在仪表盘中开启。",
    "Could not save update-check setting; enable it later from the dashboard.":
        "无法保存更新检查设置；请稍后在仪表盘中开启。",

    # quota wizard
    "Quota tracking (optional)": "额度跟踪（可选）",
    "The Quota tab shows how much of each subscription window (5-hour / weekly) is\n"
    "used and when it resets. Two data sources:\n"
    "  - Local logs (no network): Codex records its own quota in session files;\n"
    "    works out of the box, Codex only, updates only when you use Codex.\n"
    "  - Live polling (with your consent): asks each provider's quota endpoint using\n"
    "    the sign-in your CLI already has. Fresher, adds Codex reset credits, and\n"
    "    is the only source for Claude, Antigravity, MiniMax, Kimi, Grok, Z.ai,\n"
    "    OpenCode Go, and Command Code quota.\n"
    "    Read-only; Tokdash never refreshes or writes credentials.":
        "额度页显示每个订阅窗口（5 小时 / 每周）已用了多少，以及何时重置。数据来源有两种：\n"
        "  - 本地日志（不联网）：Codex 会把自己的额度写进会话文件；\n"
        "    开箱即用，仅限 Codex，且只在你使用 Codex 时更新。\n"
        "  - 实时轮询（需你同意）：用你的 CLI 已有的登录信息查询各服务商的额度接口。\n"
        "    数据更及时，并会显示 Codex 的重置点数；\n"
        "    也是 Claude、Antigravity、MiniMax、Kimi、Grok、Z.ai、OpenCode Go 和 Command Code 额度的唯一来源。\n"
        "    只读；Tokdash 从不刷新或写入凭据。",
    "Enable quota tracking?": "开启额度跟踪？",
    "Could not save quota setting; change it later from the Quota tab.": "无法保存额度设置；请稍后在额度页中修改。",
    "Quota tracking disabled. Enable it any time from the Quota tab.": "额度跟踪已关闭。随时可以在额度页中开启。",
    "Local credential access is separate from provider network consent.\n"
    "If allowed, Tokdash may read only these credential/config stores:\n"
    "  - native Codex, Claude, Antigravity, mmx, MiniMax Code, Kimi Code, Grok, ZCode, and Command Code auth/config files\n"
    "  - OpenCode auth.json plus its global provider config\n"
    "  - CC Switch's providers table, opened read-only\n"
    "Tokdash never reads provider logs, shell profiles, or arbitrary referenced files.":
        "读取本地凭据与允许联网查询服务商是两项独立的授权。\n"
        "允许后，Tokdash 只会读取以下凭据/配置：\n"
        "  - Codex、Claude、Antigravity、mmx、MiniMax Code、Kimi Code、Grok、ZCode 和 Command Code 自带的认证/配置文件\n"
        "  - OpenCode 的 auth.json 及其全局服务商配置\n"
        "  - CC Switch 的服务商表（只读打开）\n"
        "Tokdash 从不读取服务商日志、shell 配置文件或其中引用的任意文件。",
    "Allow these local credential reads for quota tracking?": "允许为额度跟踪读取这些本地凭据吗？",
    "Could not save local credential-access consent; live polling remains disabled.":
        "无法保存本地凭据读取授权；实时轮询保持关闭。",
    "Local credential access disabled. Live quota polling remains off.": "本地凭据读取已关闭。实时额度轮询保持关闭。",
    "Detected quota credential sources (secret values are never displayed):": "检测到的额度凭据来源（从不显示密钥内容）：",
    "No supported local quota credentials were detected.": "没有检测到支持的本地额度凭据。",
    "fresher than local logs; adds reset credits": "比本地日志更新，并显示重置点数",
    "required for any Claude quota data": "获取任何 Claude 额度数据都需要开启",
    "required for any Antigravity quota data": "获取任何 Antigravity 额度数据都需要开启",
    "requires a Token Plan key, or an mmx or MiniMax Code sign-in": "需要 Token Plan 密钥，或 mmx / MiniMax Code 登录",
    "requires a Kimi Code key or sign-in": "需要 Kimi Code 密钥或登录",
    "requires xAI OAuth; API keys cannot read this quota": "需要 xAI OAuth 登录；API 密钥无法读取此额度",
    "requires a Coding Plan key from ZCode or a supported tool": "需要来自 ZCode 或其他支持工具的 Coding Plan 密钥",
    "requires an OpenCode Go key in auth.json or OPENCODE_API_KEY": "需要 auth.json 或 OPENCODE_API_KEY 中的 OpenCode Go 密钥",
    "requires ~/.commandcode/auth.json, COMMAND_CODE_API_KEY, or the OpenCode commandcode entry":
        "需要 ~/.commandcode/auth.json、COMMAND_CODE_API_KEY 或 OpenCode 中的 commandcode 条目",
    "Enable live quota polling for {provider} ({hint})?": "为 {provider} 开启实时额度轮询吗（{hint}）？",
    "macOS note: Tokdash reads Claude Code's sign-in from the Keychain. If a\n"
    "Keychain permission prompt appears on the first poll, choose Always Allow.\n"
    "Headless/locked-Keychain sessions can set CLAUDE_CODE_OAUTH_TOKEN instead\n"
    "(create one with `claude setup-token`).":
        "macOS 提示：Tokdash 从钥匙串读取 Claude Code 的登录信息。\n"
        "如果第一次轮询时弹出钥匙串权限提示，请选择“始终允许”。\n"
        "无界面或钥匙串已锁定的会话可以改为设置 CLAUDE_CODE_OAUTH_TOKEN\n"
        "（用 `claude setup-token` 生成）。",
    "Poll interval in minutes {choices} [{default}]: ": "轮询间隔（分钟）{choices} [{default}]：",
    "Could not save quota consent; enable it later from the Quota tab.": "无法保存额度授权；请稍后在额度页中开启。",
    "Unrecognized value; keeping the current interval ({minutes} min).": "无法识别的值；保持当前间隔（{minutes} 分钟）。",
}
