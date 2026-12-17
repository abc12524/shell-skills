# skill: banner_design
# description: Banner 尺寸与风格方法论
# status: enable
# usage:
#   arguments.action = list（默认）| read | outline
#   read/outline: name = banner-sizes-and-styles（默认）/ readme + 可选 section（序号或标题片段）
#   示例: {"action":"read","section":"Facebook"}
"""Banner 设计方法论：各平台尺寸与风格矩阵、多版艺术方向流程（社媒封面 / 广告位 /
网页 hero / 印刷），分篇读取并给出交付清单。

说明：纯方法论文档，不直接出图——出图用宿主的图像生成能力，规格数据查询用 design 技能。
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

ACTIONS = ("list", "read", "outline")


def _path_of(a):
    name = a.get("name")
    if not name or str(name).lower() in ("readme", "guide"):
        return README
    return resolve(REFS, name)


def _list():
    return ok({
        "readme": info(README, HERE),
        "references": list_docs(REFS),
        "hint": "先 read（不给 name 时返回总体流程），再 read name=banner-sizes-and-styles 查尺寸与风格",
    })


def _read(a):
    path = _path_of(a)
    if not path:
        return error("找不到文档 '%s'；用 action=list 看清单" % a.get("name"), code="not_found")
    payload = doc_read(path, section=a.get("section"),
                       max_chars=int(a.get("max_chars") or 16000), root=HERE)
    if payload.get("error"):
        return error(payload["error"], code="unknown_section", available=payload.get("available"))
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
        if action == "read":
            return _read(a)
        if action == "outline":
            return _outline(a)
    except Exception as exc:
        return error("banner_design 执行失败: %s" % exc, code="internal_error")
    return error("未知 action '%s'，可用: %s" % (action, " / ".join(ACTIONS)),
                 code="unknown_action")
