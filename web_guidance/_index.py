# -*- coding: utf-8 -*-
"""现代 Web 指南索引：扫描 guides/ 生成/加载 guides_index.json（纯标准库、无网络）。

索引由安装时预生成；缺失时首调用自动重建（慢一次），不写回磁盘。
"""

import json
import os
import re

TOKEN = re.compile(r"[a-z0-9][a-z0-9+#._-]*")
STOP = set(
    "the a an of to in on for and or with without use using used is are be by as at "
    "from that this it its into when while should must can may not no if then than "
    "your you we our they them their there here which what who how why do does".split()
)


def _read(path):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def tokens(text):
    return [t for t in TOKEN.findall((text or "").lower()) if t not in STOP and len(t) > 1]


def _walk(root):
    found = []
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            if name.lower().endswith(".md"):
                found.append(os.path.join(base, name))
    return found


def _first_h1(text):
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def _overview(text):
    """取 `## Overview` 后的首个非空段落；没有则取标题后的首个非空段落。"""
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip().lower() in ("## overview", "## 概览"):
            start = index + 1
            break
    if start is None:
        for index, line in enumerate(lines):
            if line.startswith("# "):
                start = index + 1
                break
    if start is None:
        start = 0
    paragraph = []
    for line in lines[start:]:
        stripped = line.strip()
        if not stripped:
            if paragraph:
                break
            continue
        if stripped.startswith("#"):
            if paragraph:
                break
            continue
        paragraph.append(stripped)
    return " ".join(paragraph)


def build(root):
    guides = []
    for path in _walk(root):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        guide_id = rel[:-3] if rel.lower().endswith(".md") else rel
        text = _read(path)
        title = _first_h1(text) or guide_id.rsplit("/", 1)[-1]
        category = guide_id.rsplit("/", 1)[0] if "/" in guide_id else ""
        summary = _overview(text)[:320]
        words = []
        for word in tokens(title + " " + guide_id.replace("/", " ")) + tokens(summary):
            if word not in words:
                words.append(word)
        guides.append({
            "id": guide_id,
            "category": category,
            "title": title,
            "summary": summary,
            "keywords": words[:48],
            "lines": len(text.splitlines()),
        })
    guides.sort(key=lambda item: item["id"])
    return {"version": 1, "count": len(guides), "guides": guides}


def load(root, index_path):
    if os.path.isfile(index_path):
        try:
            with open(index_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and data.get("guides"):
                return data
        except (OSError, ValueError):
            pass
    return build(root)


def score(entry, terms, query):
    title = entry.get("title", "").lower()
    guide_id = entry.get("id", "").lower()
    summary = entry.get("summary", "").lower()
    keywords = set(entry.get("keywords") or [])
    title_terms = set(tokens(title))
    total = 0.0
    for term in terms:
        if term in title_terms:
            total += 3.0
        elif term in title:
            total += 2.0
        if term in keywords:
            total += 1.2
        if term in guide_id:
            total += 0.8
        if term in summary:
            total += 0.5
    if query and query in title:
        total += 4.0
    if query and query in summary:
        total += 1.5
    return total / (1.0 + 0.002 * entry.get("lines", 0))


def search(data, query, category=None, limit=5):
    query = (query or "").strip().lower()
    terms = tokens(query)
    hits = []
    for entry in data.get("guides", []):
        if category and entry.get("category") != category:
            continue
        value = score(entry, terms, query)
        if value > 0:
            hits.append((value, entry))
    hits.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    out = []
    for value, entry in hits[:max(1, int(limit or 5))]:
        out.append({
            "id": entry["id"],
            "title": entry["title"],
            "category": entry["category"],
            "summary": entry.get("summary", ""),
            "score": round(value, 3),
        })
    return out


if __name__ == "__main__":  # 生成索引：python _index.py
    _here = os.path.dirname(os.path.abspath(__file__))
    payload = build(os.path.join(_here, "guides"))
    out_path = os.path.join(_here, "guides_index.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    print("wrote %s (%d guides)" % (out_path, payload["count"]))
