# skill: design
# description: 设计数据与指南总入口（logo / CIP / 图标 / banner）
# status: enable
# usage:
#   arguments.action = list（默认）| read | outline | search | script
#   read/outline: name = 指南名（logo-design / cip-design / slides / banner-sizes-and-styles）+ 可选 section
#   search: kind = logo（默认）| cip，query 必填，可选 domain / max_results
#   script: name = scripts 下脚本（如 logo/generate.py）+ args，图像脚本需 GEMINI_API_KEY
#   示例: {"action":"search","kind":"logo","query":"fintech startup"}
"""设计总入口：检索 logo / CIP / 图标 / banner 规格数据，按 name 分篇读取 references 指南，
并原样复用上游生成脚本。

动作明细：
- list：列 references 指南、data 数据表、scripts 脚本清单；
- read / outline：name 省略或写 readme 时取 skill_README.md，section 支持序号或标题片段；
  max_chars 默认 16000；
- search：kind=logo 时 domain 取 style / color / industry，kind=cip 时取 deliverable / style /
  industry / mockup，可选 max_results / brief / brand / all；
- script：name 为 scripts 下脚本相对路径，args 为参数数组，可选 cwd / timeout。

说明：scripts/*.cjs 需要 Node.js，缺失时返回安装说明；references 与 scripts 均为上游原样内容。
图像生成脚本需要 Gemini API Key（调参传 args.api_key 或设环境变量 GEMINI_API_KEY）。
"""
import json
import os

from ._docs import info, list_docs, outline as doc_outline, read as doc_read, resolve
from ._exec import NODE_HINT, run_node, run_py, which

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

HERE = os.path.dirname(os.path.abspath(__file__))
README = os.path.join(HERE, "skill_README.md")
REFS = os.path.join(HERE, "references")
DATA = os.path.join(HERE, "data")
SCRIPTS = os.path.join(HERE, "scripts")

ACTIONS = ("list", "read", "outline", "search", "script")
API_HINT = ("图像生成脚本需要 Gemini API Key：调用时传 args.api_key，"
            "或设置环境变量 GEMINI_API_KEY（技能目录 config.example.json 也可配置）")


def _doc_path(name):
    if not name or str(name).strip().lower() in ("readme", "skill_readme", "guide", "skill"):
        return README
    return resolve(REFS, name)


def _list():
    scripts = []
    for base, dirs, files in os.walk(SCRIPTS):
        dirs.sort()
        for name in sorted(files):
            if name.lower().endswith((".py", ".cjs", ".js")):
                scripts.append(os.path.relpath(os.path.join(base, name), HERE).replace(os.sep, "/"))
    return ok({
        "readme": info(README, HERE),
        "references": list_docs(REFS),
        "data": list_docs(DATA, exts=(".csv",)),
        "scripts": scripts,
        "hint": "read 取指南正文；search 查数据表；script 跑生成脚本",
    })


def _read(a):
    path = _doc_path(a.get("name"))
    if not path:
        return error("找不到指南 '%s'；用 action=list 看清单" % a.get("name"), code="not_found")
    payload = doc_read(path, section=a.get("section"),
                       max_chars=int(a.get("max_chars") or 16000), root=HERE)
    if payload.get("error"):
        return error(payload["error"], code="unknown_section", available=payload.get("available"))
    return ok(payload)


def _outline(a):
    path = _doc_path(a.get("name"))
    if not path:
        return error("找不到指南 '%s'" % a.get("name"), code="not_found")
    payload = doc_outline(path, root=HERE)
    payload["hint"] = "read + section（序号或标题片段）取某一节"
    return ok(payload)


def _script_result(res):
    if res.get("needs_cli") == "node":
        return error(NODE_HINT, code="missing_cli", cli="node")
    if not res.get("ok"):
        return error(res.get("error") or res.get("stderr") or res.get("stdout") or "脚本执行失败",
                     code="script_failed", exit_code=res.get("code"), argv=res.get("argv"))
    return ok({"argv": res.get("argv"), "stdout": res.get("stdout") or "",
               "stderr": res.get("stderr") or ""})


def _search(a):
    kind = str(a.get("kind") or "logo").strip().lower()
    query = str(a.get("query") or a.get("q") or "").strip()
    if not query:
        return error("search 需要 query，如 'fintech startup'", code="missing_argument")
    if kind in ("cip", "corporate", "ci"):
        argv = [query, "--json"]
        if a.get("domain"):
            argv += ["--domain", str(a["domain"])]
        if a.get("max_results"):
            argv += ["--max", str(int(a["max_results"]))]
        if a.get("all"):
            argv += ["--all"]
        if a.get("brief"):
            argv += ["--cip-brief"]
            if a.get("brand"):
                argv += ["--brand", str(a["brand"])]
            if a.get("style"):
                argv += ["--style", str(a["style"])]
        script = os.path.join(SCRIPTS, "cip", "search.py")
    elif kind in ("logo", "brandmark", "mark"):
        argv = [query, "--json"]
        if a.get("domain"):
            argv += ["--domain", str(a["domain"])]
        if a.get("max_results"):
            argv += ["--max-results", str(int(a["max_results"]))]
        if a.get("brief"):
            argv += ["--design-brief"]
            if a.get("brand"):
                argv += ["--brand-name", str(a["brand"])]
        script = os.path.join(SCRIPTS, "logo", "search.py")
    else:
        return error("kind 只支持 logo / cip", code="bad_argument")

    res = run_py(script, argv, cwd=HERE, timeout=int(a.get("timeout") or 60))
    if not res.get("ok"):
        return error(res.get("error") or res.get("stderr") or "检索脚本执行失败",
                     code="script_failed", exit_code=res.get("code"))
    try:
        return ok(json.loads(res.get("stdout") or "{}"))
    except ValueError:
        return ok({"output": res.get("stdout") or ""})


def _script(a):
    name = str(a.get("name") or a.get("script") or "").strip().replace("\\", "/")
    if not name:
        return error("script 需要 name（如 logo/generate.py）", code="missing_argument")
    path = os.path.normpath(os.path.join(SCRIPTS, name))
    if not os.path.abspath(path).startswith(os.path.abspath(SCRIPTS)) or not os.path.isfile(path):
        return error("找不到脚本 scripts/%s；用 action=list 看 scripts 清单" % name,
                     code="not_found")
    args = a.get("args") or []
    if isinstance(args, str):
        args = [args]
    cwd = a.get("cwd") or HERE
    timeout = int(a.get("timeout") or 180)
    env = {}
    if a.get("api_key"):
        env["GEMINI_API_KEY"] = str(a["api_key"])

    lowered = name.lower()
    if lowered.endswith((".cjs", ".js")):
        return _script_result(run_node(path, args, cwd=cwd, timeout=timeout, env=env))
    wants_help = any(str(arg) in ("--help", "-h") for arg in args)
    if "generate" in lowered and not wants_help and not (
            a.get("api_key") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        return error(API_HINT, code="missing_config", config=["GEMINI_API_KEY"])
    return _script_result(run_py(path, args, cwd=cwd, timeout=timeout, env=env))


def run(arguments):
    a = arguments or {}
    action = str(a.get("action") or "list").strip().lower()
    try:
        if action == "list":
            return _list()
        if action == "read":
            return _read(a)
        if action == "outline":
            return _outline(a)
        if action == "search":
            return _search(a)
        if action == "script":
            return _script(a)
    except Exception as exc:
        return error("design 执行失败: %s" % exc, code="internal_error")
    return error("未知 action '%s'，可用: %s" % (action, " / ".join(ACTIONS)),
                 code="unknown_action")
