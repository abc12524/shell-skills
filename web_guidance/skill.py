# skill: web_guidance
# description: 现代 Web 最佳实践指南检索（离线）
# status: enable
# usage:
#   arguments.action = search（默认）| read | outline | list | guide | cli
#   search: query 必填（2-5 词英文，一次一个能力），可选 category / limit（默认 5）
#   read/outline: id 必填（如 ui-components/dialog）+ 可选 section
#   示例: {"action":"search","query":"light dismiss dialog"}
"""现代 Web 最佳实践检索（本地 210 篇指南，离线可用）：dialog/popover、表格、暗色模式、
锚点定位、容器查询、视图过渡、滚动动画、表单与自动填充、无障碍、CWV 性能、安全与 passkey、
Web Components、WASM 等。

动作明细：
- list：不给 category 时列分类与数量，给了列该分类下的指南 id；
- read / outline：id 必填，写 .md 后缀也可，支持按 id 片段唯一匹配；
- guide：上游 SKILL.md（检索工作流与使用约定），可选 section；
- cli：上游 modern-web-guidance CLI 的安装与用法——本地指南已内置，CLI 非必需。

说明：指南为上游原样内容；正文里的 npx 检索指令只是出处标注，本机请用 action=read。
"""
import os

from . import _index
from ._docs import outline as doc_outline
from ._docs import read as doc_read
from ._exec import cli_status

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

HERE = os.path.dirname(os.path.abspath(__file__))
GUIDES = os.path.join(HERE, "guides")
README = os.path.join(HERE, "skill_README.md")
INDEX_PATH = os.path.join(HERE, "guides_index.json")

ACTIONS = ("search", "read", "outline", "list", "guide", "cli")
_DATA = None


def _data():
    global _DATA
    if _DATA is None:
        _DATA = _index.load(GUIDES, INDEX_PATH)
    return _DATA


def _guide_path(guide_id):
    raw = str(guide_id or "").strip().replace("\\", "/").lstrip("/")
    if not raw:
        return None
    if raw.lower().endswith(".md"):
        raw = raw[:-3]
    path = os.path.normpath(os.path.join(GUIDES, raw + ".md"))
    root = os.path.abspath(GUIDES)
    if not os.path.abspath(path).startswith(root):
        return None
    if os.path.isfile(path):
        return path
    # 兜底：按 id 片段唯一匹配
    needle = raw.lower()
    hits = [entry["id"] for entry in _data().get("guides", []) if needle in entry["id"].lower()]
    if len(hits) == 1:
        return os.path.join(GUIDES, hits[0] + ".md")
    return None


def _search(a):
    query = str(a.get("query") or a.get("q") or "").strip()
    if not query:
        return error("search 需要 query（2-5 词英文，如 'light dismiss dialog'）",
                     code="missing_argument")
    category = a.get("category")
    limit = int(a.get("limit") or 5)
    hits = _index.search(_data(), query, category=category, limit=limit)
    if not hits:
        return ok({"query": query, "count": 0,
                   "hint": "换个更具体的组件名词再搜一次（dialog/modal/table/form），或用 action=list 看分类"})
    return ok({"query": query, "count": len(hits), "results": hits})


def _read(a):
    guide_id = a.get("id") or a.get("name")
    path = _guide_path(guide_id)
    if not path:
        return error("找不到指南 '%s'；用 action=search 或 action=list 确认 id" % guide_id,
                     code="not_found")
    payload = doc_read(path, section=a.get("section"),
                       max_chars=int(a.get("max_chars") or 16000), root=HERE)
    if payload.get("error"):
        return error(payload["error"], code="unknown_section",
                     available=payload.get("available"))
    return ok(payload)


def _outline(a):
    path = _guide_path(a.get("id") or a.get("name"))
    if not path:
        return error("找不到指南 '%s'" % (a.get("id") or a.get("name")), code="not_found")
    payload = doc_outline(path, root=HERE)
    payload["hint"] = "read + section（序号或标题片段）取某一节"
    return ok(payload)


def _list(a):
    categories = {}
    for entry in _data().get("guides", []):
        categories.setdefault(entry.get("category") or "(root)", []).append(entry)
    category = a.get("category")
    if category:
        items = categories.get(str(category)) or []
        if not items:
            return error("没有分类 '%s'" % category, code="not_found",
                         available=sorted(categories))
        return ok({"category": category, "count": len(items),
                   "guides": [{"id": e["id"], "title": e["title"]} for e in items]})
    return ok({
        "total": _data().get("count", 0),
        "categories": [{"category": name, "count": len(items)} for name, items in sorted(categories.items())],
        "hint": "给 category 列出该分类下的指南 id；直接 search 更快",
    })


def _guide(a):
    payload = doc_read(README, section=a.get("section"),
                       max_chars=int(a.get("max_chars") or 16000), root=HERE)
    if payload.get("error"):
        return error(payload["error"], code="unknown_section",
                     available=payload.get("available"))
    return ok(payload)


def _cli():
    status = cli_status(["node", "npx"])
    return ok({
        "required": False,
        "reason": "本技能已内置 210 篇指南与本地索引，检索/读取都不需要外部 CLI",
        "detected": {name: bool(path) for name, path in status.items()},
        "optional_cli": "modern-web-guidance",
        "install": [
            "npm i -g modern-web-guidance   # 或免安装：npx -y modern-web-guidance@latest <cmd>",
            "npx -y modern-web-guidance@latest search \"light dismiss dialog\"",
            "npx -y modern-web-guidance@latest retrieve \"ui-components/dialog\"",
            "npx -y modern-web-guidance@latest legacy-scan <path> --json",
        ],
        "node_hint": None if status.get("npx") else
        "未检测到 npx；需要 Node.js 18+：Windows: winget install OpenJS.NodeJS.LTS / macOS: brew install node / Linux: sudo apt install nodejs npm",
    })


def run(arguments):
    a = arguments or {}
    action = str(a.get("action") or "search").strip().lower()
    if action in ("retrieve", "get"):
        action = "read"
    try:
        if action == "search":
            return _search(a)
        if action == "read":
            return _read(a)
        if action == "outline":
            return _outline(a)
        if action == "list":
            return _list(a)
        if action == "guide":
            return _guide(a)
        if action == "cli":
            return _cli()
    except Exception as exc:
        return error("web_guidance 执行失败: %s" % exc, code="internal_error")
    return error("未知 action '%s'，可用: %s" % (action, " / ".join(ACTIONS)),
                 code="unknown_action")
