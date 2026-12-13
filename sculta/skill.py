# skill: sculta
# description: Sculta 3D 建模说明书：Sculta-Pipe 语言参考、图元/布尔/特征/材质速查、6 个验证过的配方与排错要点（文档见同目录 sculta_README.md）
# status: enable
# usage:
#   arguments.action = read（默认，说明书全文）| section（按章取一段）| path（只返回绝对路径）
#   arguments.name   = action=section 时用：overview | 1~5 | 标题关键词（interface / workflow / language / recipes / troubleshooting）
#   文档: 同目录 sculta_README.md，为上游 SKILL.md 全文，对应 sculta 0.4.6
#   示例: {"action":"read"} / {"action":"section","name":"4"} / {"action":"path"}
import json
import os
import re
import sys

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

DOC_NAME = "sculta_README.md"
ACTIONS = ("read", "section", "path")
NUMBERED = re.compile(r"^## (\d+)\.\s*(.+)$")
ALIASES = {"tips": "troubleshooting", "recipe": "recipes", "lang": "language"}


def _doc_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), DOC_NAME)


def _chapters(lines):
    """总览 = 第一个编号章节之前的全部内容；章节 = '## N. 标题'。"""
    heads = [i for i, line in enumerate(lines) if line.startswith("## ")]
    numbered = [i for i in heads if NUMBERED.match(lines[i])]
    overview = "\n".join(lines[:numbered[0]] if numbered else lines).strip()
    cuts = []
    for start in numbered:
        num, title = NUMBERED.match(lines[start]).groups()
        later = [h for h in heads if h > start]
        end = later[0] if later else len(lines)
        cuts.append((num, title.strip(), "\n".join(lines[start:end]).strip()))
    return overview, cuts


def _pick_chapter(cuts, name):
    """按编号（1~5）或标题关键词选章；返回 (heading, body) 或 (None, None)。"""
    key = ALIASES.get(name.strip().lower(), name.strip().lower())
    for num, title, body in cuts:
        if key == num:
            return "%s. %s" % (num, title), body
    for num, title, body in cuts:
        if key in title.lower():
            return "%s. %s" % (num, title), body
    return None, None


def run(arguments):
    a = arguments or {}
    action = str(a.get("action") or "read").strip().lower()

    path = _doc_path()
    if not os.path.isfile(path):
        return error("说明书不存在: %s" % path, code="not_found")

    if action == "path":
        return ok({"path": path})

    if action not in ACTIONS:
        return error("未知 action '%s'，可用: %s" % (action, " / ".join(ACTIONS)),
                     code="unknown_action")

    try:
        with open(path, "r", encoding="utf-8") as fh:
            content = fh.read()
    except OSError as exc:
        return error("读取说明书失败: %s" % exc, code="io_error")

    if action == "read":
        return ok({
            "path": path,
            "name": DOC_NAME,
            "lines": len(content.splitlines()),
            "content": content,
        })

    name = str(a.get("name") or "").strip()
    if not name:
        return error("action=section 需要 arguments.name：overview | 1~5 | 标题关键词",
                     code="bad_request")

    overview, cuts = _chapters(content.splitlines())
    if name.lower() == "overview":
        return ok({"section": "overview", "lines": len(overview.splitlines()),
                   "content": overview})

    heading, body = _pick_chapter(cuts, name)
    if heading is None:
        return error("未知 section '%s'，可用: overview / 1~5 / 标题关键词"
                     % name, code="bad_request")

    return ok({"section": heading, "lines": len(body.splitlines()), "content": body})


if __name__ == "__main__":  # 本地调试：python skill.py '{"action":"section","name":"4"}'
    print(run(json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}))
