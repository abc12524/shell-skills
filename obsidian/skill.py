# skill: obsidian
# description: Obsidian 笔记库操作：列表 / 读取 / 搜索 / 新建 / 追加 / 替换 / 反向链接
# status: enable
# note: 需要配置 OBSIDIAN_VAULT_PATH（或默认 ~/Documents/Obsidian Vault）；纯文件操作，四端可用，不启动 Obsidian。
# usage:
#   arguments.action = list | read | search | create | append | replace | links
#     list    列笔记：folder（相对路径，默认根）、pattern（默认 *.md）、limit（默认 200）
#     read    读笔记：path（必填，相对 vault）
#     search  搜内容：query（必填，正则）、folder、limit（默认 30）、ignore_case（默认 true）
#     create  新建：path（必填，可省略 .md）、content、overwrite（默认 false）
#     append  追加：path、content
#     replace 替换：path、old（必填）、new、count（默认 1，0=全部）
#     links   查反向链接：path（返回指向该笔记的 [[wikilink]] 所在文件）
#   arguments.vault = 可选，覆盖 vault 路径
#   示例: {"action": "list"}
#   示例: {"action": "search", "query": "TODO", "limit": 10}
#   示例: {"action": "create", "path": "Inbox/idea.md", "content": "# Idea\n"}
import fnmatch
import json
import os
import re
import sys
from pathlib import Path

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

DEFAULT_VAULT = "~/Documents/Obsidian Vault"
_CONFIG_CACHE = None


def _load_config():
    """环境变量 > 技能目录 config.json。"""
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None:
        return _CONFIG_CACHE
    cfg = {}
    here = Path(__file__).resolve().parent
    path = here / "config.json"
    if path.is_file():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"config.json 解析失败: {exc}")
    _CONFIG_CACHE = cfg
    return cfg


def _vault(arguments):
    raw = str(arguments.get("vault") or "").strip()
    if not raw:
        raw = os.environ.get("OBSIDIAN_VAULT_PATH", "").strip()
    if not raw:
        raw = str(_load_config().get("OBSIDIAN_VAULT_PATH") or "").strip()
    if not raw:
        raw = DEFAULT_VAULT
    return Path(os.path.expanduser(raw)).resolve()


def _safe(vault, rel):
    """相对 vault 的路径解析，拒绝越界。"""
    rel = str(rel or "").strip().lstrip("/\\")
    if not rel:
        raise ValueError("path 不能为空")
    target = (vault / rel).resolve()
    try:
        target.relative_to(vault)
    except ValueError:
        raise ValueError(f"路径越界: {rel}")
    return target


def _note_path(vault, rel, add_suffix=False):
    target = _safe(vault, rel)
    if add_suffix and target.suffix.lower() != ".md":
        target = target.with_suffix(".md")
    return target


def _rel(vault, p):
    return str(p.relative_to(vault)).replace(os.sep, "/")


def _iter_notes(vault, folder=""):
    root = _safe(vault, folder) if folder else vault
    if not root.exists():
        raise ValueError(f"目录不存在: {_rel(vault, root) if root != vault else '.'}")
    if not root.is_dir():
        raise ValueError(f"不是目录: {_rel(vault, root)}")
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            yield Path(dirpath) / name


def op_list(vault, a):
    folder = str(a.get("folder") or "").strip()
    pattern = str(a.get("pattern") or "*.md").strip() or "*.md"
    limit = int(a.get("limit") or 200)
    items = []
    for p in _iter_notes(vault, folder):
        if fnmatch.fnmatch(p.name, pattern):
            st = p.stat()
            items.append({"path": _rel(vault, p), "size": st.st_size, "mtime": int(st.st_mtime)})
            if len(items) >= limit:
                break
    return {"vault": str(vault), "folder": folder or ".", "count": len(items), "notes": items}


def op_read(vault, a):
    p = _note_path(vault, a.get("path"))
    if not p.is_file():
        raise FileNotFoundError(f"笔记不存在: {_rel(vault, p)}")
    text = p.read_text(encoding="utf-8", errors="replace")
    return {"path": _rel(vault, p), "content": text, "lines": text.count("\n") + 1, "bytes": len(text.encode())}


def op_search(vault, a):
    query = str(a.get("query") or "").strip()
    if not query:
        raise ValueError("query 不能为空")
    flags = re.IGNORECASE if a.get("ignore_case", True) else 0
    try:
        rx = re.compile(query, flags)
    except re.error as exc:
        raise ValueError(f"query 不是合法正则: {exc}")
    folder = str(a.get("folder") or "").strip()
    limit = int(a.get("limit") or 30)
    hits = []
    for p in _iter_notes(vault, folder):
        if p.suffix.lower() not in (".md", ".txt"):
            continue
        try:
            for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    hits.append({"path": _rel(vault, p), "line": lineno, "text": line.strip()[:300]})
                    if len(hits) >= limit:
                        return {"query": query, "count": len(hits), "hits": hits, "truncated": True}
        except OSError:
            continue
    return {"query": query, "count": len(hits), "hits": hits, "truncated": False}


def op_create(vault, a):
    p = _note_path(vault, a.get("path"), add_suffix=True)
    content = str(a.get("content") or "")
    overwrite = bool(a.get("overwrite", False))
    if p.exists() and not overwrite:
        raise FileExistsError(f"笔记已存在（overwrite=true 才覆盖）: {_rel(vault, p)}")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return {"path": _rel(vault, p), "bytes": len(content.encode()), "created": True, "overwritten": overwrite}


def op_append(vault, a):
    p = _note_path(vault, a.get("path"))
    if not p.is_file():
        raise FileNotFoundError(f"笔记不存在: {_rel(vault, p)}")
    content = str(a.get("content") or "")
    with p.open("a", encoding="utf-8") as fh:
        fh.write(content)
    return {"path": _rel(vault, p), "appended_bytes": len(content.encode())}


def op_replace(vault, a):
    p = _note_path(vault, a.get("path"))
    if not p.is_file():
        raise FileNotFoundError(f"笔记不存在: {_rel(vault, p)}")
    old = str(a.get("old") or "")
    if not old:
        raise ValueError("old 不能为空")
    new = str(a.get("new") or "")
    count = int(a.get("count", 1))
    text = p.read_text(encoding="utf-8")
    occurrences = text.count(old)
    if occurrences == 0:
        raise ValueError("未找到要替换的文本（old 不匹配）")
    if count == 0:
        replaced = occurrences
        text = text.replace(old, new)
    else:
        replaced = min(count, occurrences)
        text = text.replace(old, new, count)
    p.write_text(text, encoding="utf-8")
    return {"path": _rel(vault, p), "replaced": replaced, "occurrences": occurrences}


def op_links(vault, a):
    p = _note_path(vault, a.get("path"))
    if not p.is_file():
        raise FileNotFoundError(f"笔记不存在: {_rel(vault, p)}")
    stem = p.stem
    pattern = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")
    sources = []
    for q in _iter_notes(vault):
        if q.suffix.lower() != ".md" or q == p:
            continue
        try:
            text = q.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in pattern.finditer(text):
            target = m.group(1).strip()
            if target == stem or target.endswith("/" + stem):
                sources.append({"path": _rel(vault, q), "link": m.group(0)})
                break
    return {"path": _rel(vault, p), "backlinks": sources, "count": len(sources)}


_OPS = {
    "list": op_list,
    "read": op_read,
    "search": op_search,
    "create": op_create,
    "append": op_append,
    "replace": op_replace,
    "links": op_links,
}


def run(arguments):
    a = arguments or {}
    if not isinstance(a, dict):
        return error("arguments 必须是对象", code="bad_request")
    try:
        vault = _vault(a)
        if not vault.is_dir():
            return error(
                f"vault 不存在: {vault}（设置 OBSIDIAN_VAULT_PATH 或传 arguments.vault）",
                code="needs_config",
            )
        action = str(a.get("action") or "list").strip().lower()
        fn = _OPS.get(action)
        if fn is None:
            return error(f"未知 action: {action}（可用: {', '.join(_OPS)}）", code="bad_request")
        return ok(fn(vault, a))
    except (ValueError, FileNotFoundError, FileExistsError) as exc:
        code = "bad_request"
        if isinstance(exc, FileNotFoundError):
            code = "not_found"
        elif isinstance(exc, FileExistsError):
            code = "exists"
        return error(str(exc), code=code)
    except OSError as exc:
        return error(f"文件操作失败: {exc}", code="io_error")
    except Exception as exc:  # 兜底：不让异常逃出插件
        return error(f"{type(exc).__name__}: {exc}", code="internal")


def main():
    payload = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    print(run(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
