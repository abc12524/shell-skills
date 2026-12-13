"""解析结果缓存：按源码内容 sha256 + 语言落盘，跨进程复用（移动端也能用）。

只在文件较大时才启用，避免小文件被磁盘 IO 拖慢。缓存损坏/目录不可写一律
静默降级，不影响编辑主流程。纯标准库。
"""

import hashlib
import os
import pickle
import tempfile

CACHE_VERSION = 3
MIN_BYTES = 64 * 1024        # 小于 64KB 直接解析，缓存意义不大
MAX_ENTRIES = 128


def enabled() -> bool:
    return os.environ.get("EDIT_CACHE", "1").lower() not in ("0", "off", "false", "no")


def cache_dir() -> str:
    base = os.environ.get("EDIT_CACHE_DIR")
    if not base:
        home = os.path.expanduser("~")
        base = os.path.join(home, ".cache", "edit-cache") if home and home != "~" \
            else os.path.join(tempfile.gettempdir(), "edit-cache")
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        base = os.path.join(tempfile.gettempdir(), "edit-cache")
        try:
            os.makedirs(base, exist_ok=True)
        except OSError:
            return ""
    return base


def _key(code: str, language: str) -> str:
    h = hashlib.sha256()
    h.update(f"{CACHE_VERSION}|{language}|".encode("utf-8"))
    h.update(code.encode("utf-8", "surrogatepass"))
    return h.hexdigest()[:24]


def get(code: str, language: str):
    """命中返回 ParseResult，未命中/不可用返回 None。"""
    if not enabled() or len(code) < MIN_BYTES:
        return None
    d = cache_dir()
    if not d:
        return None
    path = os.path.join(d, _key(code, language) + ".pkl")
    try:
        with open(path, "rb") as f:
            return pickle.load(f)
    except (OSError, EOFError, pickle.PickleError, AttributeError, ImportError, ValueError):
        return None
    except Exception:
        return None


def put(code: str, language: str, parsed) -> None:
    if not enabled() or len(code) < MIN_BYTES:
        return
    d = cache_dir()
    if not d:
        return
    path = os.path.join(d, _key(code, language) + ".pkl")
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".edit-cache.", suffix=".tmp", dir=d)
        with os.fdopen(fd, "wb") as f:
            pickle.dump(parsed, f, protocol=4)
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return
    _prune(d)


def _prune(d: str, keep: int = MAX_ENTRIES) -> None:
    """按 mtime 只保留最近的 keep 个缓存文件，避免移动端存储无限增长。"""
    try:
        names = [n for n in os.listdir(d) if n.endswith(".pkl")]
        if len(names) <= keep:
            return
        rows = []
        for n in names:
            p = os.path.join(d, n)
            try:
                rows.append((os.path.getmtime(p), p))
            except OSError:
                pass
        rows.sort()
        for _, p in rows[:len(rows) - keep]:
            try:
                os.remove(p)
            except OSError:
                pass
    except OSError:
        pass
