# skill: ui_styling
# description: shadcn/ui + Tailwind 规范与配置生成
# status: enable
# usage:
#   arguments.action = list（默认）| read | outline | tailwind_config | shadcn_add | script
#   read/outline: name = 规范名（shadcn-components / shadcn-theming / tailwind-customization …）
#   tailwind_config: 可选 framework(react|vue|svelte|nextjs) / js / output / colors / fonts / validate_only
#   shadcn_add: components=["button","card"] 或 all=true，可选 dry_run / overwrite / project_root（需 node+npx）
#   示例: {"action":"tailwind_config","colors":{"brand":"#3b82f6"}}
"""shadcn/ui + Tailwind CSS 实现指南与工具：组件 / 主题 / 无障碍 / Tailwind 定制等 7 篇规范
分篇读取，生成 tailwind.config，并复用 shadcn 组件安装脚本（需 Node.js / npx）。

动作明细：
- read / outline：name 取 shadcn-components / shadcn-theming / shadcn-accessibility /
  tailwind-customization / tailwind-responsive / tailwind-utilities / canvas-design-system；
- tailwind_config：colors / fonts / spacing / breakpoints 支持 ["brand:#3b82f6"] 或
  {"brand": "#3b82f6"} 两种写法；validate_only=true 只校验不落盘；
- shadcn_add：会在用户项目里执行 npx，**先 dry_run** 看将安装什么；要求 Node.js 18+ 且项目已
  执行过 npx shadcn@latest init；
- script：直接透传 scripts 下脚本（调试用）。

说明：scripts 为上游原样复用；list 会返回 node / npx 可用性。
"""
import json
import os

from ._docs import info, list_docs, outline as doc_outline, read as doc_read, resolve
from ._exec import NODE_HINT, NPX_HINT, cli_status, run_py

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

HERE = os.path.dirname(os.path.abspath(__file__))
README = os.path.join(HERE, "skill_README.md")
REFS = os.path.join(HERE, "references")
SCRIPTS = os.path.join(HERE, "scripts")
TW = os.path.join(SCRIPTS, "tailwind_config_gen.py")
SHADCN = os.path.join(SCRIPTS, "shadcn_add.py")

ACTIONS = ("list", "read", "outline", "tailwind_config", "shadcn_add", "script")


def _list():
    scripts = []
    for name in sorted(os.listdir(SCRIPTS)):
        if name.lower().endswith((".py", ".cjs", ".js")):
            scripts.append("scripts/" + name)
    cli = cli_status(["node", "npx"])
    return ok({
        "readme": info(README, HERE),
        "references": list_docs(REFS),
        "scripts": scripts,
        "cli": {name: bool(path) for name, path in cli.items()},
        "cli_hint": None if cli.get("npx") else "tailwind_config 不需要 Node；shadcn_add 需要 Node.js 18+ 与 npx",
    })


def _read(a):
    name = a.get("name")
    path = README if not name or str(name).lower() in ("readme", "guide") else resolve(REFS, name)
    if not path:
        return error("找不到规范 '%s'；用 action=list 看清单" % name, code="not_found")
    payload = doc_read(path, section=a.get("section"),
                       max_chars=int(a.get("max_chars") or 16000), root=HERE)
    if payload.get("error"):
        return error(payload["error"], code="unknown_section", available=payload.get("available"))
    return ok(payload)


def _outline(a):
    name = a.get("name")
    path = README if not name or str(name).lower() in ("readme", "guide") else resolve(REFS, name)
    if not path:
        return error("找不到规范 '%s'" % name, code="not_found")
    payload = doc_outline(path, root=HERE)
    payload["hint"] = "read + section（序号或标题片段）取某一节"
    return ok(payload)


def _pairs(value):
    """{"brand": "#3b82f6"} 或 ["brand:#3b82f6"] → ["brand:#3b82f6"]。"""
    if not value:
        return []
    if isinstance(value, dict):
        return ["%s:%s" % (key, val) for key, val in value.items()]
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def _tailwind_config(a):
    argv = ["--framework", str(a.get("framework") or "react")]
    if a.get("js"):
        argv.append("--js")
    if a.get("output"):
        argv += ["--output", str(a["output"])]
    for key in ("colors", "fonts", "spacing", "breakpoints"):
        pairs = _pairs(a.get(key))
        if pairs:
            argv.append("--" + key)
            argv += pairs
    if a.get("plugins"):
        argv.append("--plugins")
    if a.get("validate_only"):
        argv.append("--validate-only")
    res = run_py(TW, argv, cwd=a.get("cwd") or HERE, timeout=int(a.get("timeout") or 60))
    if not res.get("ok"):
        return error(res.get("error") or res.get("stderr") or "生成失败", code="script_failed",
                     exit_code=res.get("code"))
    return ok({
        "argv": res.get("argv"),
        "stdout": res.get("stdout") or "",
        "stderr": res.get("stderr") or "",
        "wrote": a.get("output") or None,
    })


def _shadcn_add(a):
    cli = cli_status(["node", "npx"])
    if not cli.get("npx"):
        return error(NPX_HINT, code="missing_cli", cli="npx")
    components = a.get("components") or []
    if isinstance(components, str):
        components = [item.strip() for item in components.split(",") if item.strip()]
    argv = [str(item) for item in components]
    if a.get("all"):
        argv.append("--all")
    if a.get("overwrite"):
        argv.append("--overwrite")
    if a.get("dry_run", True):  # 默认 dry-run，避免误改用户项目
        argv.append("--dry-run")
    if a.get("list"):
        argv.append("--list")
    if a.get("project_root"):
        argv += ["--project-root", str(a["project_root"])]
    res = run_py(SHADCN, argv, cwd=a.get("project_root") or None,
                 timeout=int(a.get("timeout") or 300))
    if not res.get("ok"):
        return error(res.get("error") or res.get("stderr") or res.get("stdout") or "执行失败",
                     code="script_failed", exit_code=res.get("code"),
                     hint="确认用户项目已 npx shadcn@latest init，且网络可用")
    return ok({"argv": res.get("argv"), "stdout": res.get("stdout") or "",
               "stderr": res.get("stderr") or ""})


def _script(a):
    name = str(a.get("name") or a.get("script") or "").strip().replace("\\", "/")
    if not name:
        return error("script 需要 name（如 tailwind_config_gen.py）", code="missing_argument")
    path = os.path.normpath(os.path.join(SCRIPTS, name))
    if not os.path.abspath(path).startswith(os.path.abspath(SCRIPTS)) or not os.path.isfile(path):
        return error("找不到脚本 scripts/%s" % name, code="not_found")
    args = a.get("args") or []
    if isinstance(args, str):
        args = [args]
    res = run_py(path, args, cwd=a.get("cwd") or HERE, timeout=int(a.get("timeout") or 120))
    if not res.get("ok"):
        return error(res.get("error") or res.get("stderr") or "执行失败", code="script_failed",
                     exit_code=res.get("code"))
    return ok({"argv": res.get("argv"), "stdout": res.get("stdout") or "",
               "stderr": res.get("stderr") or ""})


def run(arguments):
    a = arguments or {}
    action = str(a.get("action") or "list").strip().lower()
    if action in ("tailwind", "config"):
        action = "tailwind_config"
    if action in ("shadcn", "add"):
        action = "shadcn_add"
    try:
        if action == "list":
            return _list()
        if action == "read":
            return _read(a)
        if action == "outline":
            return _outline(a)
        if action == "tailwind_config":
            return _tailwind_config(a)
        if action == "shadcn_add":
            return _shadcn_add(a)
        if action == "script":
            return _script(a)
    except Exception as exc:
        return error("ui_styling 执行失败: %s" % exc, code="internal_error")
    return error("未知 action '%s'，可用: %s" % (action, " / ".join(ACTIONS)),
                 code="unknown_action")
