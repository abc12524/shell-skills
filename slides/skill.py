# skill: slides
# description: HTML 演示文稿方法论
# status: enable
# usage:
#   arguments.action = list（默认）| read | outline | create | template
#   read/outline: name = create / layout-patterns / html-template / copywriting-formulas / slide-strategies
#   create / template: 分别取创作流程 / HTML 骨架全文，可选 section
#   示例: {"action":"create","section":2}
"""HTML 演示文稿方法论：布局模式、HTML 模板、文案公式、叙事策略（Chart.js 数据可视化风格），
分篇读取并给出创作流程。

说明：纯方法论文档，不生成文件；数据类查询用 design_system 的 search_slides。
section 支持章节序号或标题片段，max_chars 默认 16000。
"""
import os

from ._docs import info, list_docs, outline as doc_outline, read as doc_read, resolve

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

HERE = os.path.dirname(os.path.abspath(__file__))
README = os.path.join(HERE, "skill_README.md")
REFS = os.path.join(HERE, "references")

ACTIONS = ("list", "read", "outline", "create", "template")


def _list():
    return ok({
        "readme": info(README, HERE),
        "references": list_docs(REFS),
        "hint": "create=create.md 全文，template=html-template.md 全文；其余用 read + name",
    })


def _path_of(a, default=None):
    action_name = a.get("action")
    if action_name == "create":
        default = "create"
    elif action_name == "template":
        default = "html-template"
    name = a.get("name") or default
    if not name or str(name).lower() in ("readme", "guide"):
        return README
    return resolve(REFS, name)


def _read(a):
    path = _path_of(a)
    if not path:
        return error("找不到文档 '%s'；用 action=list 看清单" % a.get("name"), code="not_found")
    payload = doc_read(path, section=a.get("section"),
                       max_chars=int(a.get("max_chars") or 16000), root=HERE)
    if payload.get("error"):
        return error(payload["error"], code="unknown_section", available=payload.get("available"))
    if str(a.get("action") or "").lower() == "create" or str(a.get("name") or "").lower() == "create":
        payload["next"] = ["layout-patterns", "html-template", "copywriting-formulas", "slide-strategies"]
        payload["hint"] = "先按 create 定策略与页序，再 read 取布局模式 / HTML 模板 / 文案公式 / 叙事策略"
    return ok(payload)


def _outline(a):
    path = _path_of(a)
    if not path:
        return error("找不到文档 '%s'" % a.get("name"), code="not_found")
    payload = doc_outline(path, root=HERE)
    payload["hint"] = "read + section（序号或标题片段）取某一节"
    return ok(payload)


def run(arguments):
    a = arguments or {}
    action = str(a.get("action") or "list").strip().lower()
    try:
        if action == "list":
            return _list()
        if action in ("read", "create", "template"):
            return _read(a)
        if action == "outline":
            return _outline(a)
    except Exception as exc:
        return error("slides 执行失败: %s" % exc, code="internal_error")
    return error("未知 action '%s'，可用: %s" % (action, " / ".join(ACTIONS)),
                 code="unknown_action")
