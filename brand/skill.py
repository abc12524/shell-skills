# skill: brand
# description: 品牌规范（语气 / 视觉 / 消息 / 配色 / Logo / 审批）
# status: enable
# usage:
#   arguments.action = list（默认）| read | outline | template | script
#   read/outline: name = 规范名（voice-framework / visual-identity / logo-usage-rules …）+ 可选 section
#   template: 取品牌规范起稿模板全文
#   script: name = *.cjs 工具（inject-brand-context / validate-asset / extract-colors）+ args，需 Node.js
#   示例: {"action":"read","name":"voice-framework"}
"""品牌资产与规范：品牌语气 / 视觉识别 / 消息框架 / 配色与字体 / Logo 使用 / 一致性检查 /
资产命名与审批，11 篇规范分篇读取，可复用上游 Node 脚本注入品牌上下文与校验资产。

动作明细：
- read / outline：name 取 voice-framework / visual-identity / messaging-framework /
  color-palette-management / typography-specifications / logo-usage-rules / asset-organization /
  approval-checklist / consistency-checklist / brand-guideline-template / update；
  section 支持序号或标题片段，max_chars 默认 16000；
- template：templates/brand-guidelines-starter.md 全文，可用 name 指定其他模板；
- script：name 取 inject-brand-context.cjs / validate-asset.cjs / extract-colors.cjs /
  sync-brand-to-tokens.cjs，args 为参数数组（extract-colors 需要图片路径）。

说明：scripts/*.cjs 为上游原样复用，不改造内容。
"""
import os

from ._docs import info, list_docs, outline as doc_outline, read as doc_read, resolve
from ._exec import NODE_HINT, cli_status, run_node

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

HERE = os.path.dirname(os.path.abspath(__file__))
README = os.path.join(HERE, "skill_README.md")
REFS = os.path.join(HERE, "references")
TEMPLATES = os.path.join(HERE, "templates")
SCRIPTS = os.path.join(HERE, "scripts")

ACTIONS = ("list", "read", "outline", "template", "script")


def _list():
    scripts = []
    for name in sorted(os.listdir(SCRIPTS)):
        if name.lower().endswith((".cjs", ".js", ".py")):
            scripts.append("scripts/" + name)
    cli = cli_status(["node"])
    return ok({
        "readme": info(README, HERE),
        "references": list_docs(REFS),
        "templates": list_docs(TEMPLATES),
        "scripts": scripts,
        "cli": {name: bool(path) for name, path in cli.items()},
        "cli_hint": None if cli.get("node") else "scripts/*.cjs 需要 Node.js 18+（安装说明见 script 动作返回）",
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


def _template(a):
    name = a.get("name") or "brand-guidelines-starter"
    path = resolve(TEMPLATES, name)
    if not path:
        return error("找不到模板 '%s'" % name, code="not_found",
                     available=[item["name"] for item in list_docs(TEMPLATES)])
    payload = doc_read(path, section=a.get("section"),
                       max_chars=int(a.get("max_chars") or 16000), root=HERE)
    if payload.get("error"):
        return error(payload["error"], code="unknown_section", available=payload.get("available"))
    return ok(payload)


def _script(a):
    name = str(a.get("name") or a.get("script") or "").strip().replace("\\", "/")
    if not name:
        return error("script 需要 name（如 validate-asset.cjs）", code="missing_argument")
    path = os.path.normpath(os.path.join(SCRIPTS, name))
    if not os.path.abspath(path).startswith(os.path.abspath(SCRIPTS)) or not os.path.isfile(path):
        return error("找不到脚本 scripts/%s；用 action=list 看清单" % name, code="not_found")
    args = a.get("args") or []
    if isinstance(args, str):
        args = [args]
    res = run_node(path, args, cwd=a.get("cwd") or HERE, timeout=int(a.get("timeout") or 120))
    if res.get("needs_cli") == "node":
        return error(NODE_HINT, code="missing_cli", cli="node")
    if not res.get("ok"):
        return error(res.get("error") or res.get("stderr") or res.get("stdout") or "脚本执行失败",
                     code="script_failed", exit_code=res.get("code"), argv=res.get("argv"))
    return ok({"argv": res.get("argv"), "stdout": res.get("stdout") or "",
               "stderr": res.get("stderr") or ""})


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
        if action == "template":
            return _template(a)
        if action == "script":
            return _script(a)
    except Exception as exc:
        return error("brand 执行失败: %s" % exc, code="internal_error")
    return error("未知 action '%s'，可用: %s" % (action, " / ".join(ACTIONS)),
                 code="unknown_action")
