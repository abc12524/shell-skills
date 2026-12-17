# -*- coding: utf-8 -*-
"""markdown 文档分节读取助手（每个技能目录自带一份，跨运行时通用）。

只做三件事：列文档、给章节清单、按章节取内容。
顶层无副作用；所有路径都相对本文件所在目录解析，不依赖 cwd。
"""

import os
import re

_HEAD = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^[ \t]*(```|~~~)")


def _read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _walk(root, exts=(".md",)):
    found = []
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        for name in sorted(files):
            if name.lower().endswith(tuple(exts)):
                found.append(os.path.join(base, name))
    return found


def _headings(text):
    """返回 [(level, title, line_no)]，跳过代码围栏里的 # 行。"""
    heads = []
    in_fence = False
    for line_no, line in enumerate(text.splitlines(), 1):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEAD.match(line)
        if match:
            heads.append((len(match.group(1)), match.group(2).strip(), line_no))
    return heads


def _title_of(path, heads):
    if heads and heads[0][0] == 1:
        return heads[0][1]
    return os.path.splitext(os.path.basename(path))[0]


def info(path, root=None):
    """单个文档的概要：标题 / 行数 / 字符数 / 章节数 / 相对路径。"""
    text = _read_text(path)
    heads = _headings(text)
    rel = os.path.relpath(path, root).replace(os.sep, "/") if root else os.path.basename(path)
    return {
        "name": rel,
        "title": _title_of(path, heads),
        "lines": len(text.splitlines()),
        "chars": len(text),
        "headings": len(heads),
    }


def list_docs(root, subdir=None, exts=(".md",)):
    """列目录下的文档概要（按相对路径排序）；subdir 限定子目录。"""
    base = os.path.join(root, subdir) if subdir else root
    if not os.path.isdir(base):
        return []
    return [info(path, root) for path in _walk(base, exts)]


def resolve(root, name):
    """把用户给的 name 解析成文件路径，容忍缺 .md、带/不带子目录、大小写差异。"""
    if not name:
        return None
    raw = str(name).strip().replace("\\", "/").lstrip("/")
    candidates = [raw]
    if not os.path.splitext(raw)[1]:
        candidates += [raw + ".md", raw + ".txt"]
    else:
        stem = os.path.splitext(raw)[0]
        candidates += [stem, stem + ".md"]
    for rel in candidates:
        path = os.path.normpath(os.path.join(root, rel))
        if not path.startswith(os.path.abspath(root)):
            continue
        if os.path.isfile(path):
            return path
    # 兜底：按文件名（去扩展名）在整个目录里找唯一匹配
    wanted = os.path.splitext(os.path.basename(raw).lower())[0]
    hits = [p for p in _walk(root) if os.path.splitext(os.path.basename(p).lower())[0] == wanted]
    if len(hits) == 1:
        return hits[0]
    return None


def split_sections(text):
    """按标题切块：返回 [(level, title, start_line, end_line)]，行号 1 基、end 不含。"""
    heads = _headings(text)
    total = len(text.splitlines())
    blocks = []
    for idx, (level, title, line_no) in enumerate(heads):
        end = total + 1
        for level2, _title2, line_no2 in heads[idx + 1:]:
            if level2 <= level:
                end = line_no2
                break
        blocks.append((level, title, line_no, end))
    return blocks


def _numbered(blocks):
    """可编号章节：优先二级标题；没有二级标题时退化到一/二级；再退化到全部。"""
    level2 = [b for b in blocks if b[0] == 2]
    if level2:
        return level2
    shallow = [b for b in blocks if b[0] <= 2]
    return shallow or blocks


def outline(path, root=None):
    """章节清单：可直接作为 read 的 section 取值。"""
    text = _read_text(path)
    heads = _headings(text)
    numbered = {(b[0], b[1], b[2]) for b in _numbered(split_sections(text))}
    sections = []
    seq = 0
    for level, title, line_no in heads:
        item = {"level": level, "title": title, "line": line_no}
        if (level, title, line_no) in numbered:
            seq += 1
            item["section"] = seq
        sections.append(item)
    rel = os.path.relpath(path, root).replace(os.sep, "/") if root else os.path.basename(path)
    return {
        "name": rel,
        "title": _title_of(path, heads),
        "lines": len(text.splitlines()),
        "chars": len(text),
        "sections": sections,
    }


def read(path, section=None, max_chars=16000, root=None):
    """按 section 取内容。

    section: 省略/空/"all" → 全文；纯数字 → 第 N 个一/二级标题；其他 → 标题片段匹配。
    超过 max_chars 会截断并给出 truncated/hint，便于模型改用 section 精准取。
    """
    text = _read_text(path)
    heads = _headings(text)
    total_chars = len(text)
    rel = os.path.relpath(path, root).replace(os.sep, "/") if root else os.path.basename(path)
    result = {
        "name": rel,
        "title": _title_of(path, heads),
        "total_chars": total_chars,
        "total_lines": len(text.splitlines()),
    }

    key = "" if section is None else str(section).strip()
    if not key or key.lower() in ("all", "full", "*", "0"):
        content = text
        result["section"] = None
        result["section_title"] = result["title"]
    else:
        blocks = split_sections(text)
        picked = None
        if key.isdigit():
            ordered = _numbered(blocks)
            index = int(key) - 1
            if 0 <= index < len(ordered):
                picked = ordered[index]
        else:
            needle = key.lower()
            exact = [b for b in blocks if b[1].lower() == needle]
            loose = [b for b in blocks if needle in b[1].lower()]
            candidates = exact or loose
            preferred = [b for b in candidates if b[0] <= 2] or candidates
            if preferred:
                picked = preferred[0]
        if picked is None:
            available = [{"section": i, "title": b[1]}
                         for i, b in enumerate(_numbered(blocks), 1)]
            return {"error": "找不到章节 '%s'" % key, "available": available}
        level, title, start, end = picked
        lines = text.splitlines()
        content = "\n".join(lines[start - 1:end - 1])
        result["section"] = key
        result["section_title"] = title
        result["section_level"] = level

    truncated = len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    result["content"] = content
    result["chars"] = len(content)
    result["truncated"] = truncated
    if truncated:
        result["hint"] = "内容超过 %d 字符已截断；用 action=outline 看章节后以 section 精准读取" % max_chars
    return result
