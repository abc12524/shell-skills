# skill: design_system
# description: 设计令牌与幻灯片数据（token 生成/校验 + 幻灯片策略检索）
# status: enable
# usage:
#   arguments.action = search_slides（默认）| list | read | outline | script
#   search_slides: query 必填（如 "pitch deck investor"），可选 domain / max_results / context
#   read/outline: name = 指南名（token-architecture / component-specs / tailwind-integration …）
#   script: name = token 生成或校验脚本（*.cjs 需 Node.js）+ args
#   示例: {"action":"search_slides","query":"quarterly results","domain":"chart"}
"""设计令牌与幻灯片数据：三层 token（primitive→semantic→component）生成 / 校验 / 嵌入，
以及幻灯片策略·布局·文案·配色·字体·图表数据检索（本地 CSV）。

动作明细：
- search_slides 的 domain 取 strategy / layout / copy / chart / typography / color / background；
  context=true 时配合 position / total / prev_emotion 按页序给建议；all=true 关闭过滤；
- read / outline：name 省略或 readme 取 skill_README.md，section 支持序号或标题片段；
- script：scripts 下脚本名 + args，例 generate-tokens.cjs --config tokens.json -o tokens.css。

说明：检索与生成脚本为上游原样复用（scripts/search-slides.py、*.cjs），不修改其内容。
"""
import json
import os

from ._docs import info, list_docs, outline as doc_outline, read as doc_read, resolve
from ._exec import NODE_HINT, run_node, run_py

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

HERE = os.path.dirname(os.path.abspath(__file__))
README = os.path.join(HERE, "skill_README.md")
REFS = os.path.join(HERE, "references")
DATA = os.path.join(HERE, "data")
SCRIPTS = os.path.join(HERE, "scripts")
SEARCH = os.path.join(SCRIPTS, "search-slides.py")

ACTIONS = ("search_slides", "list", "read", "outline", "script")


def _list():
    scripts = []
    for name in sorted(os.listdir(SCRIPTS)):
        if name.lower().endswith((".py", ".cjs", ".js")):
            scripts.append("scripts/" + name)
    return ok({
        "readme": info(README, HERE),
        "references": list_docs(REFS),
        "data": list_docs(DATA, exts=(".csv",)),
        "templates": list_docs(os.path.join(HERE, "templates")),
        "scripts": scripts,
        "hint": "search_slides 查幻灯片数据；read 取 token/组件规范；script 跑 token 生成与校验脚本",
    })


def _search_slides(a):
    query = str(a.get("query") or a.get("q") or "").strip()
    if not query:
        return error("search_slides 需要 query（如 'pitch deck investor'）", code="missing_argument")
    argv = [query, "--json"]
    if a.get("domain"):
        argv += ["--domain", str(a["domain"])]
    if a.get("max_results"):
        argv += ["--max-results", str(int(a["max_results"]))]
    if a.get("all"):
        argv += ["--all"]
    if a.get("context"):
        argv += ["--context",
                 "--position", str(int(a.get("position") or 1)),
                 "--total", str(int(a.get("total") or 9))]
        if a.get("prev_emotion"):
            argv += ["--prev-emotion", str(a["prev_emotion"])]
    res = run_py(SEARCH, argv, cwd=HERE, timeout=int(a.get("timeout") or 60))
    if not res.get("ok"):
        return error(res.get("error") or res.get("stderr") or "检索脚本执行失败",
                     code="script_failed", exit_code=res.get("code"))
    try:
        return ok(json.loads(res.get("stdout") or "{}"))
    except ValueError:
        return ok({"output": res.get("stdout") or ""})


def _read(a):
    name = a.get("name")
    path = README if not name or str(name).lower() in ("readme", "guide") else resolve(REFS, name)
    if not path:
        return error("找不到指南 '%s'；用 action=list 看清单" % name, code="not_found")
    payload = doc_read(path, section=a.get("section"),
                       max_chars=int(a.get("max_chars") or 16000), root=HERE)
    if payload.get("error"):
        return error(payload["error"], code="unknown_section", available=payload.get("available"))
    return ok(payload)


def _outline(a):
    name = a.get("name")
    path = README if not name or str(name).lower() in ("readme", "guide") else resolve(REFS, name)
    if not path:
        return error("找不到指南 '%s'" % name, code="not_found")
    payload = doc_outline(path, root=HERE)
    payload["hint"] = "read + section（序号或标题片段）取某一节"
    return ok(payload)


def _script(a):
    name = str(a.get("name") or a.get("script") or "").strip().replace("\\", "/")
    if not name:
        return error("script 需要 name（如 generate-tokens.cjs）", code="missing_argument")
    path = os.path.normpath(os.path.join(SCRIPTS, name))
    if not os.path.abspath(path).startswith(os.path.abspath(SCRIPTS)) or not os.path.isfile(path):
        return error("找不到脚本 scripts/%s；用 action=list 看清单" % name, code="not_found")
    args = a.get("args") or []
    if isinstance(args, str):
        args = [args]
    cwd = a.get("cwd") or HERE
    timeout = int(a.get("timeout") or 120)
    node = name.lower().endswith((".cjs", ".js"))
    res = run_node(path, args, cwd=cwd, timeout=timeout) if node else \
        run_py(path, args, cwd=cwd, timeout=timeout)
    if res.get("needs_cli") == "node":
        return error(NODE_HINT, code="missing_cli", cli="node")
    if not res.get("ok"):
        return error(res.get("error") or res.get("stderr") or res.get("stdout") or "脚本执行失败",
                     code="script_failed", exit_code=res.get("code"), argv=res.get("argv"))
    return ok({"argv": res.get("argv"), "stdout": res.get("stdout") or "",
               "stderr": res.get("stderr") or ""})


def run(arguments):
    a = arguments or {}
    action = str(a.get("action") or "search_slides").strip().lower()
    if action in ("search", "slides", "search-slides"):
        action = "search_slides"
    try:
        if action == "search_slides":
            return _search_slides(a)
        if action == "list":
            return _list()
        if action == "read":
            return _read(a)
        if action == "outline":
            return _outline(a)
        if action == "script":
            return _script(a)
    except Exception as exc:
        return error("design_system 执行失败: %s" % exc, code="internal_error")
    return error("未知 action '%s'，可用: %s" % (action, " / ".join(ACTIONS)),
                 code="unknown_action")
