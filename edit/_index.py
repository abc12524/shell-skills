"""项目级本地索引：跨文件符号检索、近似引用、跨文件重命名的候选定位。

纯标准库、无外部服务；索引是一份 JSON，按文件 size/mtime 增量更新。
面向 Android/iOS：不依赖 node/gcc/ripgrep，也不常驻进程。

索引位置：$EDIT_INDEX_DIR 或 ~/.cache/edit-index（不可写时退到临时目录）。
"""

import hashlib
import io
import json
import os
import re
import tempfile
import time
import tokenize

from typing import List, Optional, Tuple

from ._text import _EXT_LANG, _decode_bytes, infer_language, read_file
from ._symbols import get_parser, rename_in_source, _normalize_language

INDEX_VERSION = 2
MAX_FILES = 20000
MAX_FILE_BYTES = 512 * 1024
DEFAULT_TTL = 30

IGNORE_DIRS = {
    ".git", ".hg", ".svn", ".idea", ".vscode", ".gradle", ".dart_tool",
    "node_modules", "__pycache__", ".venv", "venv", "env", ".tox", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "build", "dist", "target", "Pods", "vendor",
    "third_party", "bower_components", "coverage", ".next", ".nuxt", "obj", "bin",
}

_TOKEN = re.compile(r"[A-Za-z_]\w*")


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def cache_dir() -> str:
    base = os.environ.get("EDIT_INDEX_DIR")
    if not base:
        home = os.path.expanduser("~")
        base = os.path.join(home, ".cache", "edit-index") if home and home != "~" \
            else os.path.join(tempfile.gettempdir(), "edit-index")
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        base = os.path.join(tempfile.gettempdir(), "edit-index")
        try:
            os.makedirs(base, exist_ok=True)
        except OSError:
            return ""
    return base


def _index_path(root: str) -> str:
    d = cache_dir()
    if not d:
        return ""
    key = hashlib.sha256(root.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return os.path.join(d, "idx-" + key + ".json")


def _dirty_path() -> str:
    d = cache_dir()
    return os.path.join(d, ".dirty") if d else ""


def mark_dirty() -> None:
    """任何写入后打一个全局脏标记，索引下次被读取时增量刷新。"""
    p = _dirty_path()
    if not p:
        return
    try:
        with open(p, "a"):
            pass
        os.utime(p, None)
    except OSError:
        pass


def resolve_scope(path: str) -> Tuple[str, Optional[str], Optional[str]]:
    """把 path 归一成 (root, scope_rel, error)；文件则 root=父目录、scope=文件名。"""
    p = os.path.abspath(os.path.expanduser(path or ""))
    if os.path.isdir(p):
        return os.path.realpath(p), None, None
    if os.path.isfile(p):
        parent = os.path.dirname(p) or "."
        return os.path.realpath(parent), os.path.basename(p), None
    return "", None, f"路径不存在: {path}"


def _walk(root: str, deadline: Optional[float]):
    """遍历受支持扩展名的文件；跳过依赖/构建目录，避免索引整个 vendor。"""
    budget = _env_int("EDIT_INDEX_MAX_FILES", MAX_FILES)
    extra = {x.strip() for x in os.environ.get("EDIT_INDEX_IGNORE", "").split(",") if x.strip()}
    ignore = IGNORE_DIRS | extra
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if deadline and time.monotonic() > deadline:
            return
        dirnames[:] = sorted(d for d in dirnames if d not in ignore)
        for fn in sorted(filenames):
            ext = os.path.splitext(fn)[1].lower()
            if ext not in _EXT_LANG:
                continue
            p = os.path.join(dirpath, fn)
            if os.path.islink(p):
                continue
            yield p
            count += 1
            if count >= budget:
                return


def _rel(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def _load(path: str) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") != INDEX_VERSION:
            return None
        return data
    except (OSError, ValueError):
        return None


def _save(path: str, data: dict) -> None:
    if not path:
        return
    tmp = None
    try:
        d = os.path.dirname(path)
        fd, tmp = tempfile.mkstemp(prefix=".edit-index.", suffix=".tmp", dir=d)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _symbols_payload(parsed) -> List[list]:
    return [[s.name, s.kind, s.start, s.end, s.signature[:160]] for s in parsed.symbols[:400]]


def build_index(root: str, previous: Optional[dict] = None,
                deadline: Optional[float] = None) -> dict:
    """扫描 root，按 (size, mtime_ns) 复用旧条目；返回索引 dict。"""
    prev_files = (previous or {}).get("files", {})
    files = {}
    parsed_count = reused = skipped = 0
    size_limit = _env_int("EDIT_INDEX_MAX_BYTES", MAX_FILE_BYTES)

    for path in _walk(root, deadline):
        if deadline and time.monotonic() > deadline:
            break
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_size > size_limit:
            skipped += 1
            continue
        rel = _rel(root, path)
        old = prev_files.get(rel)
        mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
        if old and old.get("size") == st.st_size and old.get("mtime_ns") == mtime_ns \
                and "symbols" in old and not os.environ.get("EDIT_INDEX_STRICT"):
            files[rel] = old
            reused += 1
            continue
        code, _enc, _nl, err = read_file(path, max_bytes=size_limit)
        if err or code is None:
            skipped += 1
            continue
        lang = infer_language(path)
        if not lang:
            continue
        try:
            parsed = get_parser(code, lang).parse()
        except Exception:
            skipped += 1
            continue
        files[rel] = {
            "lang": lang,
            "size": st.st_size,
            "mtime_ns": mtime_ns,
            "sha": hashlib.sha256(code.encode("utf-8", "surrogatepass")).hexdigest()[:16],
            "symbols": _symbols_payload(parsed),
        }
        parsed_count += 1

    return {
        "version": INDEX_VERSION,
        "root": root,
        "built_at": time.time(),
        "partial": bool(deadline and time.monotonic() > deadline),
        "files": files,
        "_stats": {"parsed": parsed_count, "reused": reused, "skipped": skipped},
    }


def get_index(root: str, refresh: bool = False, force: bool = False,
              deadline: Optional[float] = None) -> Tuple[dict, dict]:
    """取索引（必要时增量刷新）。refresh=True 时总会 stat 一遍文件树。"""
    path = _index_path(root)
    prev = _load(path) if path else None
    ttl = _env_int("EDIT_INDEX_TTL", DEFAULT_TTL)
    dirty = False
    dp = _dirty_path()
    if dp and prev:
        try:
            dirty = os.path.getmtime(dp) >= prev.get("built_at", 0)
        except OSError:
            dirty = False
    stale = (not prev) or force or dirty or (time.time() - prev.get("built_at", 0) > ttl)
    if stale or refresh:
        idx = build_index(root, prev, deadline)
        if path:
            _save(path, idx)
        return idx, idx.get("_stats", {})
    return prev or {}, {"cached": True}


def search_symbols(root: str, symbol: Optional[str] = None, pattern: Optional[str] = None,
                   kind: Optional[str] = None, limit: int = 50,
                   scope: Optional[str] = None, deadline: Optional[float] = None) -> dict:
    """跨文件按符号名/正则检索。"""
    idx, stats = get_index(root, refresh=False, deadline=deadline)
    rx = None
    if pattern:
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            raise ValueError(f"正则表达式非法: {e}")
    q = (symbol or "").strip()
    ql = q.lower()
    rows = []
    for rel, meta in idx.get("files", {}).items():
        if scope and rel != scope:
            continue
        for name, skind, start, end, sig in meta.get("symbols", []):
            if kind and kind not in skind:
                continue
            if rx and not rx.search(name):
                continue
            if q:
                low = name.lower()
                if low == ql or low.split(".")[-1] == ql:
                    score = 0
                elif low.endswith("." + ql):
                    score = 1
                elif ql in low:
                    score = 2
                else:
                    continue
            elif rx:
                score = 1
            else:
                score = 3
            rows.append((score, rel.count("/"), rel, start, name, skind, end, sig))
    rows.sort()
    total = len(rows)
    out = [{"file": r[2], "line": r[3], "symbol": r[4], "kind": r[5],
            "end_line": r[6], "signature": r[7]} for r in rows[:limit]]
    return {"symbols": out, "total": total, "truncated": total > len(out),
            "files_indexed": len(idx.get("files", {})), "partial": idx.get("partial", False)}


def _line_starts(code: str) -> List[int]:
    starts = [0]
    for i, ch in enumerate(code):
        if ch == "\n":
            starts.append(i + 1)
    return starts


def _line_of(starts: List[int], offset: int) -> int:
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= offset:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _occurrences(code: str, lang: str, token: str):
    """返回 [(line, col)]；Python 用 tokenize（跳过字符串/注释），其余用屏蔽文本。"""
    if _normalize_language(lang) == "python":
        try:
            toks = tokenize.generate_tokens(io.StringIO(code).readline)
            return [(t.start[0], t.start[1]) for t in toks
                    if t.type == tokenize.NAME and t.string == token]
        except (tokenize.TokenError, IndentationError):
            pass
    try:
        clean = get_parser(code, lang).clean
    except Exception:
        clean = code
    starts = _line_starts(code)
    pat = re.compile(r"\b" + re.escape(token) + r"\b")
    return [(_line_of(starts, m.start()), m.start() - starts[_line_of(starts, m.start()) - 1])
            for m in pat.finditer(clean)]


def _enclosing(symbols, line: int) -> str:
    best = None
    for name, _kind, start, end, _sig in symbols:
        if start <= line <= end and (best is None or end - start < best[0]):
            best = (end - start, name, start)
    return best[1] if best else ""


def find_references(root: str, symbol: str, scope: Optional[str] = None,
                    limit: int = 100, deadline: Optional[float] = None) -> dict:
    """近似引用：本地词法扫描 + 符号归属，不依赖 LSP。"""
    token = str(symbol).replace("::", ".").split(".")[-1]
    if not _TOKEN.fullmatch(token or ""):
        raise ValueError(f"symbol 不是合法标识符: {symbol}")
    idx, _stats = get_index(root, refresh=True, deadline=deadline)
    rows = []
    truncated = False
    scanned = 0
    for rel, meta in idx.get("files", {}).items():
        if scope and rel != scope:
            continue
        if deadline and time.monotonic() > deadline:
            truncated = True
            break
        path = os.path.join(root, rel)
        try:
            with open(path, "rb") as f:
                raw = f.read(MAX_FILE_BYTES + 1)
        except OSError:
            continue
        if len(raw) > MAX_FILE_BYTES or token.encode() not in raw:
            continue
        code, _enc = _decode_bytes(raw)
        if not code:
            continue
        scanned += 1
        lines = code.splitlines()
        for line, _col in _occurrences(code, meta.get("lang"), token):
            if line < 1 or line > len(lines):
                continue
            snippet = lines[line - 1].strip()[:120]
            rows.append({"file": rel, "line": line,
                         "symbol": _enclosing(meta.get("symbols", []), line),
                         "snippet": snippet})
            if len(rows) > limit:
                truncated = True
                break
        if len(rows) > limit:
            break
    return {"references": rows[:limit], "total": len(rows), "truncated": truncated,
            "files_scanned": scanned, "files_indexed": len(idx.get("files", {}))}


def plan_rename(root: str, symbol: str, new_name: str, scope: Optional[str] = None,
                deadline: Optional[float] = None) -> List[dict]:
    """为跨文件重命名准备 staged 列表：{path, rel, before, after, count, lang, encoding, newline}。"""
    refs = find_references(root, symbol, scope=scope, limit=500, deadline=deadline)
    if refs.get("truncated"):
        # 跨文件重命名宁可整体失败，也不能只改一半（会留下半重命名状态）
        raise TimeoutError("引用扫描未完成（超时或超过 500 处），已放弃重命名")
    token = str(symbol).replace("::", ".").split(".")[-1]
    files = []
    for row in refs.get("references", []):
        if row["file"] not in files:
            files.append(row["file"])
    # 定义文件可能没有任何“引用”行（例如只声明未被调用），从符号表补上
    idx, _ = get_index(root, refresh=True, deadline=deadline)
    for rel, meta in idx.get("files", {}).items():
        if scope and rel != scope:
            continue
        if any(name.split(".")[-1] == token for name, *_ in meta.get("symbols", [])):
            if rel not in files:
                files.append(rel)

    staged = []
    for rel in files:
        if deadline and time.monotonic() > deadline:
            raise TimeoutError("重命名准备超时，已放弃")
        path = os.path.join(root, rel)
        code, enc, nl, err = read_file(path, max_bytes=MAX_FILE_BYTES)
        if err or not code:
            continue
        lang = (idx.get("files", {}).get(rel) or {}).get("lang") or infer_language(path)
        if not lang:
            continue
        new_src, count = rename_in_source(code, lang, token, new_name)
        if not new_src or count <= 0:
            continue
        staged.append({"path": path, "rel": rel, "before": code, "after": new_src,
                       "count": count, "lang": lang, "encoding": enc, "newline": nl})
    return staged
