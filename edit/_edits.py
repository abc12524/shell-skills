"""编辑层：行/区间级改写原语（替换、插入、删除、缩进与空行、diff 落盘）。

只操作行列表与字符串，不做语法解析；定位结果由上层（script_editor）传进来。
"""

import difflib
import hashlib
from math import gcd
import os
import re

from typing import List

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

from ._text import (_join_lines, _make_diff, _new_lines, _short_path, _split_lines,
                    _symlink_guard, file_id, file_sha256, short_id, write_file)

from ._symbols import SymbolRange, validate_source


# 编辑器（ACP 客户端）画 diff 需要改动前后的全文，这里给单段文本设上限：
# 一次编辑大文件时前后两份全文会成倍放大结果体积，既撑大模型上下文，也会让
# session/update 帧变得巨大。超限按字节截断到 UTF-8 边界，并标记 truncated。
CHANGE_TEXT_LIMIT = 64 * 1024


def _clip_change_text(text):
    raw = (text or "").encode("utf-8", "surrogatepass")
    if len(raw) <= CHANGE_TEXT_LIMIT:
        return text or "", False
    return raw[:CHANGE_TEXT_LIMIT].decode("utf-8", "ignore"), True


def change_entry(file_path, before, after):
    """构造 ACP diff 内容块所需的单文件改动：path + old_text + new_text。"""
    old, old_cut = _clip_change_text(before)
    new, new_cut = _clip_change_text(after)
    item = {"path": os.path.abspath(file_path), "old_text": old, "new_text": new}
    if old_cut or new_cut:
        item["truncated"] = True
    return item


# ACP 模式下由客户端落盘：Zed 收到 fs/write_text_file 会把内容 diff 进真实缓冲区再
# 存盘，编辑器里才看得到这次编辑、才能 Keep/Reject。只在「写出去的字节完全等价」
# 时放行——非 UTF-8、CRLF 这类文件仍旧自己写，免得客户端的保存策略改掉编码或行尾。
DEFER_WRITE_MAX = 2 * 1024 * 1024


def _defer_allowed(encoding, newline, text):
    if os.environ.get("EDIT_DEFER_WRITE", "") in ("", "0", "false", "no"):
        return False
    if (encoding or "utf-8").replace("_", "-").lower() not in ("utf-8", "utf8"):
        return False
    if newline not in (None, "", "\n"):
        return False
    if text is None:
        return False
    return len(text.encode("utf-8", "surrogatepass")) <= DEFER_WRITE_MAX


def _text_file_id(text):
    """客户端还没落盘时，file_id 要按「将要写出的字节」算（与 write_file 的归一保持一致）。"""
    data = (text or "").replace("\r\n", "\n").replace("\r", "\n").encode("utf-8", "surrogatepass")
    return short_id(hashlib.sha256(data).hexdigest())


def _mark_dirty():
    """写入成功后标记索引过期；缓存/索引不可用时静默跳过。"""
    try:
        from ._index import mark_dirty
        mark_dirty()
    except Exception:
        pass


def _auto_indent(new_code: str, indent: str) -> str:
    """new_code 首行无缩进且目标上下文有缩进时，整体补齐缩进"""
    if not indent or not new_code:
        return new_code
    rows = new_code.split("\n")
    first = next((r for r in rows if r.strip()), "")
    if first[:1] in (" ", "\t"):
        return new_code
    return "\n".join(indent + r if r.strip() else r for r in rows)


# `@n:` 相对缩进标记：n 为相对层数（可为负），工具换算成实际缩进，省掉手数空格
_REL_INDENT_RE = re.compile(r"^@(-?\d+): ?")


def _has_rel_indents(text: str) -> bool:
    return any(_REL_INDENT_RE.match(line) for line in (text or "").split("\n"))


def _indent_unit(lines: List[str]) -> str:
    """探测文件缩进单位：出现 tab 缩进即用 tab，否则取各级缩进宽度的公约数（默认 4 空格）"""
    widths = set()
    for line in lines:
        body = line.lstrip(" \t")
        if not body:
            continue
        prefix = line[:len(line) - len(body)]
        if "\t" in prefix:
            return "\t"
        if prefix:
            widths.add(len(prefix))
    if not widths:
        return "    "
    w = 0
    for width in widths:
        w = gcd(w, width)
    return " " * (w if w else 4)


def _apply_rel_indents(new_code: str, base: str, unit: str) -> str:
    """把 `@n:` 换算成 base + n*unit；无标记的行原样保留（视为已对齐到 base）。

    base 是插入点的基准缩进（add 到符号体时为体缩进），因此 @0 = 基准层、@1 = 深一层。
    标记后的内容会原样拼接，再写字面缩进属于额外缩进（会叠加）；层级请统一用 @n 表达。
    """
    out = []
    for line in (new_code or "").split("\n"):
        m = _REL_INDENT_RE.match(line)
        if not m:
            out.append(line)
            continue
        level = int(m.group(1))
        rest = line[m.end():]
        if level < 0:                       # 负层数：从 base 里退，退到底为止
            prefix = base[:max(0, len(base) + level * len(unit))]
        else:
            prefix = base + unit * level
        out.append(prefix + rest if rest.strip() else "")
    return "\n".join(out)


def _prepare(new_code: str, indent: str, unit: str = "    ") -> str:
    """统一缩进入口：带 `@n:` 标记按相对层级换算，否则沿用整体补齐"""
    if _has_rel_indents(new_code):
        return _apply_rel_indents(new_code, indent or "", unit or "    ")
    return _auto_indent(new_code, indent)


# 定义/声明类语句的首行特征：命中说明新内容是一个新的「块」，插入时宜与上文空行分隔


_DEF_LIKE_RE = re.compile(
    r"^(?:@|async\s+def\b|def\b|class\b|export\s|function\b|interface\b|enum\b|struct\b|impl\b|"
    r"fn\b|func\b|namespace\b|type\b|public\b|private\b|protected\b|static\b|abstract\b|"
    r"sub\b|[A-Za-z_]\w*\s*\(\s*\)\s*\{)")


def _def_like(text: str) -> bool:
    """new_code 的首个非空行是否是定义/声明类语句（`@n:` 前缀先剥掉）"""
    for line in (text or "").split("\n"):
        s = _REL_INDENT_RE.sub("", line.strip())
        if s:
            return bool(_DEF_LIKE_RE.match(s))
    return False


def _top_level(text: str) -> bool:
    """首个非空行是否顶格（顶层定义与成员定义的空行习惯不同）"""
    for line in (text or "").split("\n"):
        if line.strip():
            return line[:1] not in (" ", "\t")
    return False


def _def_gap(text: str, top_gap: int = 1) -> int:
    """定义类内容与上文之间应有的空行数：顶层 top_gap 行（Python 2）、成员 1 行"""
    return top_gap if _top_level(text) else 1


def _pad_blank(lines: List[str], at: int, text: str, next_is_def: bool = False,
               top_gap: int = 1) -> str:
    """按需给插入内容补空行；`at` 语义同 _insert_at_line（插到第 at 行之后，0 = 文件开头）。

    - 新内容以 def/class/function 等定义开头、且插入点上一行不是空行 -> 前面补空行
      （顶层 top_gap 行，Python 传 2；成员定义 1 个）；
    - next_is_def=true（后面紧挨着一个定义）-> 末尾补到 1 个空行，前后都是顶层定义时
      补 top_gap 个；
    只调整插入内容自身，不改动文件其它部分。
    """
    if not text.strip():
        return text
    prev = lines[at - 1] if 1 <= at <= len(lines) else ""
    if _def_like(text) and prev.strip() and not text.startswith("\n"):
        text = "\n" * _def_gap(text, top_gap) + text
    if next_is_def:
        nxt = lines[at] if 0 <= at < len(lines) else ""
        gap = top_gap if _top_level(text) and _top_level(nxt) else 1
        trailing = len(text) - len(text.rstrip("\n"))
        if gap + 1 - trailing > 0:
            text = text.rstrip("\n") + "\n" * (gap + 1)
    return text


def _pad_block(prev: str, text: str, nxt: str, top_gap: int = 1) -> str:
    """按 _pad_blank 语义，用插入点前后行文本给整块内容补空行"""
    if not text.strip():
        return text
    text = text.rstrip("\n")
    if _def_like(text) and prev.strip():
        text = "\n" * _def_gap(text, top_gap) + text
    if _def_like(nxt):
        gap = top_gap if _top_level(text) and _top_level(nxt) else 1
        text = text + "\n" * (gap + 1)
    return text


def _body_indent(lines: List[str], sym: SymbolRange) -> str:
    """取符号体的缩进（首个非空体行）；无体则退化为符号缩进 + 4 空格"""
    for i in range(sym.body_start, min(sym.body_end, len(lines)) + 1):
        if 1 <= i <= len(lines) and lines[i - 1].strip():
            return re.match(r"[ \t]*", lines[i - 1]).group(0)
    if sym.body_start == sym.start and sym.body_end == sym.end:
        return sym.indent + "    " if sym.kind in ("class", "function", "method") else sym.indent
    return sym.indent


def _closest_lines(code: str, old_code: str, top: int = 3):
    """old_code 未命中时，给出最接近的行窗口（带行号），便于二次精确命中"""
    lines = code.splitlines()
    want = old_code.splitlines()
    if not want or not lines:
        return []
    n = len(want)
    first = want[0].strip()
    idxs = set()
    for hit in difflib.get_close_matches(first, [l.strip() for l in lines], n=8, cutoff=0.5):
        for i, l in enumerate(lines):
            if l.strip() == hit:
                idxs.add(i)
    if not idxs:
        idxs = set(range(min(len(lines), 200)))
    scored = []
    for i in sorted(idxs):
        window = "\n".join(lines[i:i + n])
        r = difflib.SequenceMatcher(None, old_code, window).ratio()
        scored.append((r, i + 1, min(i + n, len(lines)), window))
    scored.sort(key=lambda x: -x[0])
    out = []
    for r, s, e, window in scored[:top]:
        if r < 0.4:
            continue
        text = window if len(window) <= 300 else window[:300] + "…"
        out.append({"lines": str(s) if s == e else f"{s}-{e}", "ratio": round(r, 2), "text": text})
    return out


_NOT_FOUND_MSG = "old_code 未找到（已按精确、忽略缩进、忽略标点、忽略空白四级匹配）"

# 标点归一表：只统一「书写风格」类差异（引号/反引号/路径斜杠）
_NORM_TRANS = str.maketrans({"'": '"', "`": '"', "\\": "/"})
_PUNCT_SPACE_RE = re.compile(r"\s*([,;:()\[\]{}])\s*")
_TRAILING_SEMI_RE = re.compile(r";+\s*$")


def _line_key(line: str, level: str) -> str:
    """匹配用行指纹：stripped 去首尾空白；normalized 再统一引号/标点空白与行尾分号。

    normalized 不动运算符与标识符 —— `x + 2` 与 `x * 2` 不会被当成同一行（否则会改错代码）。
    """
    text = line.strip()
    if level == "stripped":
        return text
    text = re.sub(r"\s+", " ", text.translate(_NORM_TRANS))
    text = _TRAILING_SEMI_RE.sub("", text)
    return _PUNCT_SPACE_RE.sub(r"\1", text)


def _tokens_of(text: str):
    """把源码切成 token 序列（标识符/数字/单个符号），用于忽略空白的匹配。"""
    return re.findall(r"[A-Za-z_]\w*|\d+(?:\.\d+)?|[^\s\w]", text)


def _fuzzy_hits(lines: List[str], old_code: str):
    """逐行模糊匹配，返回 (level, [(起始下标, 结束下标)])。

    依次降级：stripped（忽略缩进）→ normalized（忽略标点）→ shifted（整体高相似度
    滑窗，容忍插入/删除行造成的行号漂移）。shifted 只接受唯一最优窗口；多个窗口
    分数接近时全部返回，由上层按“多处歧义”处理。
    """
    want = (old_code or "").split("\n")
    while want and not want[0].strip():
        want.pop(0)
    while want and not want[-1].strip():
        want.pop()
    n = len(want)
    if not n:
        return None, []
    for level in ("stripped", "normalized"):
        keys = [_line_key(w, level) for w in want]
        hits, last = [], -1
        for i in range(len(lines) - n + 1):
            if i <= last:                       # 跳过与前一处重叠的窗口
                continue
            if all(_line_key(lines[i + k], level) == keys[k] for k in range(n)):
                hits.append((i, i + n - 1))
                last = i + n - 1
        if hits:
            return level, hits
    # 第四级：token 序列相同即可（容忍一行拆两行、换行/空白/缩进任意变化），
    # 但不忽略运算符与标识符差异，避免 `x + 2` 误配 `x * 2`。
    want_tokens = _tokens_of("\n".join(want))
    best = {}
    for height in {n, n + 1, n + 2}:
        if height < 1 or height > len(lines):
            continue
        for i in range(len(lines) - height + 1):
            if _tokens_of("\n".join(lines[i:i + height])) == want_tokens:
                # 同一行起点只保留最短窗口，避免尾随空行造成重复命中
                if i not in best or height < best[i][1]:
                    best[i] = (i, height)
    if best:
        return "tokens", [(i, i + h - 1) for i, (_, h) in sorted(best.items())]
    if n < 2:                                   # 单行不做相似度漂移，误命中面太大
        return None, []
    want_text = "\n".join(want)
    window_limit = min(len(lines) - n + 1, 5000)
    scored = []
    for i in range(window_limit):
        ratio = difflib.SequenceMatcher(None, want_text, "\n".join(lines[i:i + n])).ratio()
        if ratio >= 0.80:
            scored.append((ratio, i))
    if not scored:
        return None, []
    scored.sort(reverse=True)
    top = scored[0][0]
    near = [(ratio, i) for ratio, i in scored if top - ratio < 0.02]
    return "shifted", [(i, i + n - 1) for _, i in near[:20]]


def _multi_msg_lines(hits, level: str = "") -> str:
    rows = ", ".join(str(i + 1) for i, _ in hits[:20])
    why = {"stripped": "忽略缩进", "normalized": "忽略标点",
           "tokens": "忽略空白/换行", "shifted": "相似度漂移"}.get(level, "模糊")
    return (f"old_code 匹配到 {len(hits)} 处（行 {rows}，{why}），无法确定目标；"
            f"请加长片段，或设 replace_all=true 全部替换")


def _reindent(text: str, base_line: str, ref: str, unit: str = "    ") -> str:
    """把 text 的缩进平移到 base_line 的实际缩进（相对 ref 的缩进）；带 `@n:` 时按标记换算"""
    actual = re.match(r"[ \t]*", base_line).group(0)
    if _has_rel_indents(text):
        return _apply_rel_indents(text, actual, unit or "    ")
    first = next((ln for ln in (ref or "").split("\n") if ln.strip()), "")
    ref_indent = re.match(r"[ \t]*", first).group(0)
    out = []
    for line in (text or "").split("\n"):
        if not line.strip():
            out.append("")
            continue
        k = 0
        while k < len(ref_indent) and k < len(line) and line[k] in " \t":
            k += 1                          # 去掉 new_code 里原有的那一层基准缩进
        out.append(actual + line[k:])
    return "\n".join(out)


def _fuzzy_replace(code: str, old_code: str, new_code: str, replace_all: bool, unit: str):
    """精确未命中时的按行替换，返回 (new_src, count, level, err, err_code)"""
    lines = code.split("\n")
    level, hits = _fuzzy_hits(lines, old_code)
    if not hits:
        return None, 0, None, _NOT_FOUND_MSG, "not_found"
    if len(hits) > 1 and not replace_all:
        return None, len(hits), level, _multi_msg_lines(hits, level), "multiple_matches"
    picked = hits if replace_all else hits[:1]
    out, pos = [], 0
    for i, j in picked:
        out.extend(lines[pos:i])
        end = j + 1
        body = _new_lines(_reindent(new_code, lines[i], old_code, unit))
        if not body:                    # 删除：接缝两侧空行合并后最多保留 2 行
            prev_blanks = 0
            while prev_blanks < len(out) and not out[-1 - prev_blanks].strip():
                prev_blanks += 1
            blanks = 0
            while end + blanks < len(lines) and not lines[end + blanks].strip():
                blanks += 1
            keep = 0 if not out else max(0, 2 - prev_blanks)
            if blanks > keep:
                end += blanks - keep
        out.extend(body)
        pos = end
    out.extend(lines[pos:])
    return "\n".join(out), len(picked), level, None, None


def _fuzzy_add(code: str, old_code: str, new_code: str, replace_all: bool, before: bool, unit: str,
               top_gap: int = 1):
    """精确未命中时的按行插入，返回 (new_src, count, level, err, err_code)"""
    lines = code.split("\n")
    level, hits = _fuzzy_hits(lines, old_code)
    if not hits:
        return None, 0, None, _NOT_FOUND_MSG, "not_found"
    if len(hits) > 1 and not replace_all:
        return None, len(hits), level, _multi_msg_lines(hits, level), "multiple_matches"
    picked = hits if replace_all else hits[:1]
    out, pos = [], 0
    for i, j in picked:
        text = _reindent(new_code, lines[i], old_code, unit)
        text = _pad_block(lines[i - 1] if i > 0 else "", text,
                          lines[j + 1] if j + 1 < len(lines) else "", top_gap)
        block = _new_lines(text)
        if before:
            out.extend(lines[pos:i])
            out.extend(block)
            pos = i
        else:
            out.extend(lines[pos:j + 1])
            out.extend(block)
            pos = j + 1
    out.extend(lines[pos:])
    return "\n".join(out), len(picked), level, None, None


def _replace(code: str, old_code: str, new_code: str, replace_all: bool = False,
             unit: str = "    "):
    """替换：先精确匹配，未命中再按行模糊匹配（忽略缩进 -> 忽略标点）。

    返回 (new_src, count, err, err_code, meta)；meta 形如 {"matched": "stripped"}，精确命中为 None。
    """
    count = code.count(old_code)
    if count:
        body = _prepare(new_code, "", unit)      # 精确路径：new_code 以行首为基准
        if count > 1 and not replace_all:
            return None, count, _multi_msg(code, old_code, count), "multiple_matches", None
        src = code.replace(old_code, body) if replace_all else code.replace(old_code, body, 1)
        return src, count if replace_all else 1, None, None, None
    new_src, count, level, err, ecode = _fuzzy_replace(code, old_code, new_code, replace_all, unit)
    return new_src, count, err, ecode, ({"matched": level} if level else None)


def _multi_msg(code: str, old_code: str, count: int) -> str:
    hits: List[int] = []
    start = 0
    for _ in range(count):
        idx = code.find(old_code, start)
        hits.append(code.count("\n", 0, idx) + 1)
        start = idx + len(old_code)
    return (f"old_code 匹配到 {count} 处（行 {', '.join(map(str, hits[:20]))}），无法确定目标；"
            f"请加长片段，或设 replace_all=true 全部替换")


def _replace_lines(code: str, start, end, new_code: str):
    """按行号替换 [start, end]（1-based，含端点）为 new_code"""
    lines, trailing = _split_lines(code)
    total = len(lines)
    if start is None or start < 1 or start > total:
        return None, f"起始行需在 1-{total}: {start}"
    if end is None:
        end = start
    if end < start or end > total:
        return None, f"结束行需在 {start}-{total}: {end}"
    lines[start - 1:end] = _new_lines(new_code)
    return _join_lines(lines, trailing), None


def _insert_at_line(code: str, at: int, new_code: str):
    """在第 at 行之后插入 new_code（0 = 文件开头）"""
    lines, trailing = _split_lines(code)
    total = len(lines)
    if at < 0 or at > total:
        return None, f"插入位置需在 0-{total}: {at}"
    lines[at:at] = _new_lines(new_code)
    return _join_lines(lines, max(trailing, bool(_new_lines(new_code)))), None


def _add_after(code: str, anchor: str, new_code: str, replace_all: bool, before: bool = False,
               unit: str = "    ", top_gap: int = 1):
    """在 anchor 之后（或之前）按行边界插入 new_code。

    行边界插入时按 _pad_blank 规则补空行，与 symbol 定位行为一致。
    返回 (new_src, count, err, err_code, meta)；精确未命中时退化为按行模糊匹配。
    """
    count = code.count(anchor)
    if count == 0:
        new_src, count, level, err, ecode = _fuzzy_add(code, anchor, new_code, replace_all,
                                                       before, unit, top_gap)
        return new_src, count, err, ecode, ({"matched": level} if level else None)
    if count > 1 and not replace_all:
        return None, count, _multi_msg(code, anchor, count), "multiple_matches", None

    body = _prepare(new_code, re.match(r"[ \t]*", anchor).group(0), unit)

    def padded(at: int) -> str:
        """行边界插入时按 _pad_blank 规则补空行；非行边界保持原样"""
        if before:
            if at != 0 and code[at - 1] != "\n":
                return body
            head = code[:at]
            nxt = code[at:].split("\n", 1)[0]
        else:
            if at < len(code) and code[at] != "\n" and code[at - 1] != "\n":
                return body
            head = code[:at]
            if at >= len(code):
                nxt = ""
            elif code[at] == "\n":
                nxt = code[at + 1:].split("\n", 1)[0]
            else:                           # anchor 自身以换行结尾，插入点在行首
                nxt = code[at:].split("\n", 1)[0]
        prev = (head[:-1] if head.endswith("\n") else head).rsplit("\n", 1)[-1] if head else ""
        return _pad_block(prev, body, nxt, top_gap)

    def seg(at: int, prev_char: str, next_char: str) -> str:
        text = padded(at)
        out = ""
        if not before:
            if not anchor.endswith("\n"):
                out += "\n"
            out += text
            if not text.endswith("\n") and next_char != "\n":
                out += "\n"
        else:
            if not text.endswith("\n") and not anchor.startswith("\n"):
                out += text + "\n"
            else:
                out += text
        return out

    out: List[str] = []
    pos = 0
    inserted = 0
    while True:
        idx = code.find(anchor, pos)
        if idx == -1:
            out.append(code[pos:])
            break
        end = idx + len(anchor)
        if before:
            out.append(code[pos:idx])
            if replace_all or inserted == 0:
                out.append(seg(idx, code[idx - 1:idx], anchor[:1]))
                inserted += 1
            out.append(anchor)
            if not replace_all:
                out.append(code[end:])
                break
            pos = end
            continue
        out.append(code[pos:end])
        if replace_all or inserted == 0:
            out.append(seg(end, code[end - 1:end], code[end:end + 1]))
            inserted += 1
            if not replace_all:
                out.append(code[end:])
                break
        pos = end
    return "".join(out), count, None, None, None


def _tidy_seam(code: str, seam_line: int, top_gap: int = 1) -> str:
    """删除操作后整理接缝空行：顶层定义之间最多 top_gap 行，其余最多 1 行。

    只动接缝所在的连续空行块，不影响文件其它区域。
    """
    lines, trailing = _split_lines(code)
    if not lines:
        return code
    idx = max(0, min(seam_line - 1, len(lines)))
    start = idx
    while start > 0 and not lines[start - 1].strip():
        start -= 1
    end = idx
    while end < len(lines) and not lines[end].strip():
        end += 1
    next_line = lines[end] if end < len(lines) else ""
    # 空行块后面是顶层代码（下一个顶层定义）-> 保留 top_gap；成员之间只留 1 行。
    # 不能只看紧邻上一行：它通常是函数体的最后一条缩进语句，会把顶层间隔误判成成员间隔。
    max_blank = top_gap if next_line.strip() and _top_level(next_line) else 1
    if end - start > max_blank:
        del lines[start + max_blank:end]
    return _join_lines(lines, trailing)


def _validate_mode(validate) -> str:
    """归一校验模式：auto（原文件可解析才拒绝）/ on / off。"""
    if validate is None:
        return "auto"
    if isinstance(validate, bool):
        return "on" if validate else "off"
    value = str(validate).strip().lower()
    if value in ("true", "yes", "1"):
        return "on"
    if value in ("false", "no", "0"):
        return "off"
    return value if value in ("auto", "on", "off") else "auto"


def _finish(file_path, encoding, newline, action, count, count_key, new_src,
            before=None, dry_run=False, extra=None, diff_context=None,
            validate=None, language=None):
    """落盘并返回精简摘要 + 变更 diff（不含全量源码，省 token）。

    写盘前做语法校验：
    - auto：原文件本可解析、编辑后不可解析 -> 拒绝写入（cite parse_failed）；
      原文件本就不可解析 -> 只附 warning，不阻断修复。
    - on：编辑后不可解析一律拒绝。
    - off：跳过。
    """
    payload = {"action": action, "file": _short_path(file_path),
               "path": os.path.abspath(file_path), count_key: count}
    mode = _validate_mode(validate)
    verified = True
    if before is not None and mode != "off" and language:
        ok_before, _ = validate_source(before, language)
        ok_after, verr = validate_source(new_src, language)
        if not ok_after:
            verified = False
            if mode == "on" or ok_before:
                return error(f"编辑后语法校验失败，已放弃写入 - {verr}", code="parse_failed")
            payload["warning"] = f"语法校验失败（原文件本就不完整）: {verr}"
    if before is not None:
        payload["lines"] = [len(before.splitlines()), len(new_src.splitlines())]
        text, truncated, _ = _make_diff(before, new_src, diff_context)
        payload["diff"] = text
        if truncated:
            payload["diff_truncated"] = True
        # 结构化改动：ACP 层据此在 tool_call_update 里发 diff 内容块，
        # 终端模式只把它当普通结果的一部分，不受影响。
        payload["changes"] = [change_entry(file_path, before, new_src)]
    if extra:
        payload.update(extra)
    if dry_run:
        payload["dry_run"] = True
        if not verified:
            payload["verified"] = False
        payload["file_id"] = file_id(file_path)
        return ok(payload)
    defer = _defer_allowed(encoding, newline, new_src)
    if not defer:
        werr = write_file(file_path, new_src, encoding, newline)
        if werr:
            return error(werr, code="io_error")
    payload["file_id"] = _text_file_id(new_src) if defer else file_id(file_path)
    if defer:
        # 交给 ACP 客户端写：st 收到后发 fs/write_text_file，写不动会自己兜底落盘
        payload["deferred"] = [{"path": os.path.abspath(file_path), "text": new_src}]
    _mark_dirty()
    return ok(payload)


def _create_file(file_path, new_code, dry_run=False):
    """新建文件（file_path 必须不存在）；父目录缺失时自动创建。不回显整文件 diff（内容即入参）。"""
    if not (file_path or "").strip():
        return error("create 需要提供 file_path（不能只给 url）", code="missing_argument")
    if os.path.isdir(file_path):
        return error(f"路径是目录: {file_path}", code="is_directory")
    if os.path.exists(file_path):
        return error(f"文件已存在: {file_path}（改用 edit/add）", code="already_exists")

    text = new_code or ""
    if text and not text.endswith("\n"):
        text += "\n"
    parent = os.path.dirname(os.path.abspath(file_path))
    need_dir = bool(parent) and not os.path.isdir(parent)
    payload = {"action": "create", "file": _short_path(file_path),
               "path": os.path.abspath(file_path),
               "lines": len(text.splitlines()), "bytes": len(text.encode("utf-8")),
               "changes": [change_entry(file_path, "", text)]}
    if dry_run:
        payload["dry_run"] = True
        return ok(payload)
    if need_dir:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as e:
            return error(f"创建目录失败 - {e}", code="io_error")
        payload["dir_created"] = parent
    defer = _defer_allowed("utf-8", "\n", text)
    if not defer:
        werr = write_file(file_path, text, "utf-8", "\n")
        if werr:
            return error(werr, code="io_error")
    payload["file_id"] = _text_file_id(text) if defer else file_id(file_path)
    if defer:
        payload["deferred"] = [{"path": os.path.abspath(file_path), "text": text}]
    _mark_dirty()
    return ok(payload)


def _delete_file(file_path, before, dry_run=False, diff_context=None):
    """删除整个文件（调用方已确认 force=true）；返回删除 diff，dry_run 只预览。"""
    link_err = _symlink_guard(file_path)
    if link_err:
        return error(link_err, code="is_symlink")
    payload = {"action": "delete", "file": _short_path(file_path),
               "path": os.path.abspath(file_path),
               "deleted_file": True, "lines": [len(before.splitlines()), 0],
               "changes": [change_entry(file_path, before, "")]}
    text, truncated, _ = _make_diff(before, "", diff_context)
    payload["diff"] = text
    if truncated:
        payload["diff_truncated"] = True
    if dry_run:
        payload["dry_run"] = True
        return ok(payload)
    try:
        os.remove(file_path)
    except OSError as e:
        return error(f"删除失败 - {e}", code="io_error")
    _mark_dirty()
    return ok(payload)


def _hint_msg(code: str, old_code: str) -> str:
    """old_code 未命中时附最接近的行窗口（带行号与原文，便于直接复制命中）。"""
    cands = _closest_lines(code, old_code)
    if not cands:
        return ""
    rows = "  ".join(f"L{c['lines']}({c['ratio']:.2f})「{(c['text'].splitlines() or [''])[0][:80]}」"
                     for c in cands)
    best = cands[0]
    span = best["text"].splitlines()[:8]
    start = int(str(best["lines"]).split("-")[0])
    numbered = "\n".join(f"  {start + i}: {line}" for i, line in enumerate(span))
    return f"；最接近 -> {rows}\n最佳匹配（可直接作为 old_code）:\n{numbered}"