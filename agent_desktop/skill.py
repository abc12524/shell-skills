# skill: agent_desktop
# description: 桌面 GUI 自动化（agent-desktop.exe）：快照/查找/点击/输入/按键/窗口/应用/通知/截图
# status: enable
# usage:
#   arguments.action = 子命令（下划线=短横线）: status snapshot find get is click type set_value press wait
#     launch close_app list_apps list_windows focus_window resize_window move_window minimize maximize
#     restore screenshot clipboard_get clipboard_set open_system_surface list_notifications 等
#   通用: app 应用名（如 chrome.exe）；session 快照命名空间；headed=true 才用物理输入（type/double_click/focus/hover/drag）
#   snapshot: root=@ref 只展开局部；max_depth；skeleton/compact/interactive_only 精简；surface=window|menu|sheet|focused|desktop...
#   find: role/name/value/text/description/exact=true；limit=50；first/last/nth；count=true 只返回数量
#   ref 动作: ref=@s8f3k2p9:e5；type 用 text、set_value/select 用 value；press 用 key（如 ctrl+c、return）
#   get/is: property=text|value|title|bounds|role|states（is 用 visible|enabled|checked|focused|expanded|selected）
#   wait: ms，或 element/text/window/event/menu/notification + predicate=actionable + timeout
#   launch: app=绝对路径或 exe 名，arg=[..] env=["K=V"] cwd activate=true；screenshot 用 path=输出 PNG
#   鼠标: mouse_move/mouse_click 用 x,y；drag 用 from/to 或 from_xy/to_xy；scroll 用 direction/amount
#   窗口: list_windows/list_apps/focus_window/resize_window(width,height)/move_window(x,y)/minimize/maximize/restore
#   其它: args=[...] 透传原始参数；action=help（command=X）看子命令帮助；action=raw 直接给 argv
#   示例: {"action":"snapshot","app":"chrome.exe","interactive_only":true,"compact":true}
#   示例: {"action":"click","ref":"@s8f3k2p9:e5"} / {"action":"type","ref":"@s8f3k2p9:e7","text":"hi","headed":true}
"""agent_desktop —— agent-desktop CLI 的 skill 包装（单文件 + 同目录 exe）。

agent-desktop 本身每条命令都输出 JSON 信封（ok/data/error），这里只做四件事：

  1. 定位可执行文件：AGENT_DESKTOP_BIN > 技能目录同名的 agent-desktop[.exe] > PATH
  2. 把 snake_case 参数翻译成 --kebab-case 标志，按子命令补全位置参数
  3. 透传/收敛成 shell-tool 统一信封（ok/error），失败时带上 disposition 与 suggestion
  4. 提供 args / raw / help 三个逃生口，未覆盖的参数与子命令都能用

不做任何隐式重试：agent-desktop 的 disposition 语义必须留给调用方判断。
"""
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

try:  # android-agent / kelivo-agent / opencode 插件：技能目录或垫片里部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

_HERE = Path(__file__).resolve().parent
_EXE_NAMES = ("agent-desktop.exe", "agent-desktop")
_DEFAULT_CLI_TIMEOUT = 180  # 秒；命令自身的 --timeout-ms / --wait-timeout 才是真正的等待预算

# agent-desktop 1.0.2 的全部子命令（action 写 list_apps 与 list-apps 等价）
_COMMANDS = (
    "snapshot", "find", "screenshot", "get", "is", "click", "double-click",
    "triple-click", "right-click", "type", "set-value", "clear", "focus",
    "select", "toggle", "check", "uncheck", "expand", "collapse", "scroll",
    "scroll-to", "press", "key-down", "key-up", "hover", "drag", "mouse-move",
    "mouse-click", "mouse-down", "mouse-up", "mouse-wheel", "launch",
    "close-app", "list-windows", "list-displays", "list-apps", "focus-window",
    "resize-window", "move-window", "minimize", "maximize", "restore",
    "list-surfaces", "open-system-surface", "list-notifications",
    "dismiss-notification", "dismiss-all-notifications", "notification-action",
    "clipboard-get", "clipboard-set", "clipboard-clear", "wait", "status",
    "permissions", "version", "batch", "skills", "session", "cursor-overlay",
    "trace",
)
_COMMAND_SET = set(_COMMANDS)
_SUBCOMMAND_ACTIONS = ("skills", "session", "cursor-overlay", "trace")
_MOUSE_XY_ACTIONS = ("mouse-move", "mouse-click", "mouse-down", "mouse-up")

# 位置参数：action → 每个位置可接受的键名（第一个为首选名）
_POSITIONAL = {
    "screenshot": (("path",),),
    "get": (("ref",),),
    "is": (("ref",),),
    "click": (("ref",),),
    "double-click": (("ref",),),
    "triple-click": (("ref",),),
    "right-click": (("ref",),),
    "type": (("ref",), ("text", "input")),
    "set-value": (("ref",), ("value", "text")),
    "clear": (("ref",),),
    "focus": (("ref",),),
    "select": (("ref",), ("value", "text")),
    "toggle": (("ref",),),
    "check": (("ref",),),
    "uncheck": (("ref",),),
    "expand": (("ref",),),
    "collapse": (("ref",),),
    "scroll": (("ref",),),
    "scroll-to": (("ref",),),
    "press": (("key", "combo"),),
    "key-down": (("key", "combo"),),
    "key-up": (("key", "combo"),),
    "launch": (("app",),),
    "close-app": (("app",),),
    "dismiss-notification": (("index",),),
    "notification-action": (("index",), ("notification_action", "option")),
}

# 参数键 → 命令行标志（键名已统一为小写下划线）
_FLAGS = {
    "app": "--app",
    "window_id": "--window-id",
    "title": "--title",
    "role": "--role",
    "name": "--name",
    "value": "--value",
    "text": "--text",
    "description": "--description",
    "native_id": "--native-id",
    "surface": "--surface",
    "root": "--root",
    "session": "--session",
    "agent_id": "--agent-id",
    "trace": "--trace",
    "timeout_ms": "--timeout-ms",
    "wait_for": "--wait-for",
    "wait_for_gone": "--wait-for-gone",
    "wait_timeout": "--wait-timeout",
    "max_depth": "--max-depth",
    "property": "--property",
    "state": "--state",
    "direction": "--direction",
    "amount": "--amount",
    "screen": "--screen",
    "duration": "--duration",
    "drop_delay": "--drop-delay",
    "wait_for_scope": "--wait-for-scope",
    "width": "--width",
    "height": "--height",
    "x": "--x",
    "y": "--y",
    "dx": "--dx",
    "dy": "--dy",
    "xy": "--xy",
    "from": "--from",
    "to": "--to",
    "from_xy": "--from-xy",
    "to_xy": "--to-xy",
    "index": "--index",
    "element": "--element",
    "window": "--window",
    "predicate": "--predicate",
    "wait_action": "--action",
    "timeout": "--timeout",
    "expected_app": "--expected-app",
    "expected_title": "--expected-title",
    "cwd": "--cwd",
    "arg": "--arg",
    "env": "--env",
    "nth": "--nth",
    "limit": "--limit",
    "cdp": "--cdp",
    "modifiers": "--modifiers",
    "screenshot_html": "--screenshot",
}

# 布尔参数（true 才追加标志）
_BOOLS = {
    "headed": "--headed",
    "verbose": "--verbose",
    "debug": "--debug",
    "compact": "--compact",
    "skeleton": "--skeleton",
    "interactive_only": "--interactive-only",
    "include_bounds": "--include-bounds",
    "exact": "--exact",
    "first": "--first",
    "last": "--last",
    "count": "--count",
    "menu": "--menu",
    "menu_closed": "--menu-closed",
    "notification": "--notification",
    "trace_strict": "--trace-strict",
    "no_attach": "--no-attach",
    "activate": "--activate",
    "force": "--force",
    "force_electron_a11y": "--force-electron-a11y",
    "stop_on_error": "--stop-on-error",
}

_HINTS = (
    "常用: snapshot/find/click/type/press/launch/list_apps/list_windows/screenshot/wait；"
    "完整子命令见 action=help，或在 args 里透传原始参数"
)
_IGNORED_KEYS = ("args", "argv", "sub", "command", "cli_timeout")


class _Usage(Exception):
    """参数拼装失败（由 run 统一转成 unknown_/missing_ 类错误）。"""

    def __init__(self, message, code="invalid_arguments"):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------- 定位
def _find_bin():
    env = (os.environ.get("AGENT_DESKTOP_BIN") or "").strip()
    if env and Path(env).is_file():
        return str(Path(env))
    for name in _EXE_NAMES:
        candidate = _HERE / name
        if candidate.is_file():
            return str(candidate)
    for name in _EXE_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


# --------------------------------------------------------------------- 参数
def _scalar(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _norm_keys(arguments):
    """键统一成小写下划线，兼容 --window-id / windowId 这类写法。"""
    out = {}
    for key, value in dict(arguments or {}).items():
        name = str(key).strip().lower().replace("-", "_").replace(" ", "_")
        if name in out:
            raise _Usage("参数重复: {}".format(name), code="duplicate_argument")
        out[name] = value
    return out


def _pop_any(a, names):
    for name in names:
        if name in a:
            return a.pop(name)
    return None


def _append_flag(argv, flag, value):
    if value is None:
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            if item is not None:
                argv.extend([flag, _scalar(item)])
        return
    if isinstance(value, str) and value == "":
        return
    argv.extend([flag, _scalar(value)])


def _build(action, a):
    """按子命令拼装 argv 尾部（不含可执行文件）。"""
    argv = [action]

    # 带子命令的命令组：skills / session / cursor-overlay / trace
    if action in _SUBCOMMAND_ACTIONS:
        tokens = a.pop("sub", None)
        if tokens is None:
            tokens = a.pop("command", None)
        if isinstance(tokens, str):
            tokens = shlex.split(tokens)
        tokens = [str(t) for t in (tokens or [])]
        argv.extend(tokens)
        if action == "skills":
            skill = a.pop("skill", None)
            reference = a.pop("reference", None)
            if skill:
                if not tokens:
                    argv.append("get")
                argv.append(str(skill))
                if reference:
                    argv.append(str(reference))

    # batch 接受对象/数组：交给 CLI 前序列化成紧凑 JSON
    if action == "batch":
        payload = _pop_any(a, ("batch", "commands"))
        if payload is None:
            raise _Usage("batch 需要 batch=对象/数组（CLI 的 <JSON>）", code="missing_argument")
        if not isinstance(payload, (dict, list, tuple)):
            raise _Usage("batch 需要 JSON 对象或数组", code="bad_argument")
        argv.append(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    # 位置参数
    for spec in _POSITIONAL.get(action, ()):
        value = _pop_any(a, spec)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise _Usage(
                "{} 缺少位置参数 {}（也可用 args 透传）".format(action, spec[0]),
                code="missing_argument",
            )
        argv.append(_scalar(value))

    # 可选位置参数
    if action in ("hover",) and a.get("ref") is not None:
        argv.append(_scalar(a.pop("ref")))
    if action == "clipboard-set" and a.get("text") is not None:
        argv.append(_scalar(a.pop("text")))
    if action == "wait":
        ms = a.pop("ms", None)
        if ms is not None:
            argv.append(_scalar(ms))

    # 鼠标坐标：x,y → --xy "x,y"
    if action in _MOUSE_XY_ACTIONS and a.get("xy") is None and ("x" in a or "y" in a):
        x, y = a.pop("x", None), a.pop("y", None)
        if x is None or y is None:
            raise _Usage("{} 需要同时给 x 和 y（或直接给 xy）".format(action), code="missing_argument")
        a["xy"] = "{},{}".format(_scalar(x), _scalar(y))

    # 其余参数 → 标志
    for key, value in list(a.items()):
        if key in _IGNORED_KEYS:
            continue
        if key == "count" and not isinstance(value, bool) and action == "wait":
            _append_flag(argv, "--count", value)  # wait --count N：期望匹配数
            continue
        if key in _BOOLS:
            if _truthy(value):
                argv.append(_BOOLS[key])
            continue
        flag = _FLAGS.get(key)
        if not flag:
            raise _Usage(
                "未知参数 {}；可用参数见 skill usage，或把原始参数放进 args 数组".format(key),
                code="unknown_argument",
            )
        _append_flag(argv, flag, value)

    # 逃生口：原样透传
    extra = a.get("args")
    if extra:
        if isinstance(extra, str):
            extra = shlex.split(extra)
        if not isinstance(extra, (list, tuple)):
            raise _Usage("args 必须是数组", code="bad_argument")
        argv.extend(_scalar(item) for item in extra)

    return argv


def _parse_envelope(text):
    """解析 agent-desktop 的单行 JSON 信封；容忍前面混入的日志行。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
        return payload if isinstance(payload, dict) else None
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _exec(argv, timeout):
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        return error("无法执行 agent-desktop：{}".format(argv[0]), code="not_installed")
    except subprocess.TimeoutExpired:
        return error(
            "agent-desktop 超过 {} 秒未返回（cli_timeout 可调大）".format(timeout),
            code="timeout",
            argv=argv,
        )
    except OSError as exc:
        return error("启动 agent-desktop 失败: {}".format(exc), code="spawn_failed", argv=argv)

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    payload = _parse_envelope(stdout)
    if payload is None:
        detail = (stderr or stdout or "无输出")[-1200:]
        return error(
            "agent-desktop 未返回 JSON（exit={}）: {}".format(proc.returncode, detail),
            code="cli_failed",
            argv=argv,
        )

    if payload.get("ok") is True:
        result = {"command": payload.get("command", argv[1] if len(argv) > 1 else "")}
        data = payload.get("data")
        if isinstance(data, dict):
            for key, value in data.items():
                result.setdefault(key, value)
        elif data is not None:
            result["data"] = data
        if payload.get("version") is not None:
            result.setdefault("version", payload["version"])
        return ok(result)

    err = payload.get("error")
    if not isinstance(err, dict):
        err = {"message": str(err) if err is not None else "agent-desktop 返回失败"}
    return error(
        err.get("message") or err.get("suggestion") or "agent-desktop 执行失败",
        code=err.get("code") or "cli_error",
        suggestion=err.get("suggestion"),
        disposition=err.get("disposition"),
        details=err.get("details"),
        argv=argv,
    )


# --------------------------------------------------------------------- 入口
def run(arguments):
    try:
        a = _norm_keys(arguments)
    except _Usage as exc:
        return error(str(exc), code=exc.code)

    action = str(a.pop("action", "") or "").strip().lower().replace("_", "-")
    if not action:
        return error("缺少 action；先跑 action=status 看平台与权限，action=help 看子命令帮助",
                     code="missing_action")

    exe = _find_bin()
    if not exe:
        return error(
            "找不到 agent-desktop 可执行文件：放到 skill.py 同目录，或设 AGENT_DESKTOP_BIN，或加入 PATH",
            code="not_installed",
        )

    timeout = a.pop("cli_timeout", None) or _DEFAULT_CLI_TIMEOUT
    try:
        timeout = max(1, min(600, int(timeout)))
    except (TypeError, ValueError):
        return error("cli_timeout 必须是整数秒", code="bad_argument")

    # 帮助：直接回传 --help 文本，不当成失败
    if action == "help":
        target = a.pop("command", None) or a.pop("sub", None)
        argv = [exe] + ([_scalar(target)] if target else []) + ["--help"]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return error("读取帮助失败: {}".format(exc), code="cli_failed", argv=argv)
        text = (proc.stdout or proc.stderr or "").strip()
        return ok({"command": target or "(root)", "help": text})

    # 原样透传
    if action == "raw":
        tail = a.pop("argv", None)
        if isinstance(tail, str):
            tail = shlex.split(tail)
        if not tail:
            return error("raw 需要 argv 数组，例如 {\"action\":\"raw\",\"argv\":[\"status\"]}",
                         code="missing_argument")
        return _exec([exe] + [_scalar(item) for item in tail], timeout)

    if action not in _COMMAND_SET:
        return error("未知 action '{}'；{}".format(action, _HINTS), code="unknown_action")

    try:
        argv = _build(action, a)
    except _Usage as exc:
        return error(str(exc), code=exc.code)

    return _exec([exe] + argv, timeout)
