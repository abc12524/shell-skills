# skill: gif_search
# description: Tenor GIF 搜索 / 热门 / 下载（纯标准库，需要 TENOR_API_KEY）
# status: enable
# note: 需 Tenor API key（env TENOR_API_KEY 优先，其次同目录 config.json）；国内直连 tenor.googleapis.com 常被阻断，失败返回 network_error；可用 env TENOR_API_BASE 指向可用镜像/代理
# usage:
#   arguments.action = search（默认）| trending | download
#   search 专有参数：
#     query         必填，搜索词（如 "thumbs up"）
#   search / trending 通用可选参数：
#     limit         返回条数，1-50，默认 8
#     media_filter  格式白名单，逗号分隔，默认 "gif,tinygif"
#                   可选: gif tinygif mp4 tinymp4 webm nanogif
#     contentfilter 安全过滤: off | low | medium | high，默认 low
#     locale        语言，如 zh_CN / en_US（可选）
#     timeout       请求超时秒数，默认 15
#   download 参数：
#     query | url   二选一：按搜索词取第 index 条，或直接给媒体 URL
#     index         结果下标，默认 0
#     output        必填，落盘路径（父目录自动创建；传目录则自动命名）
#   示例: {"action": "search", "query": "thumbs up", "limit": 5}
#         {"action": "trending", "limit": 3, "contentfilter": "high"}
#         {"action": "download", "query": "celebration", "index": 0, "output": "/tmp/gifs/hooray.gif"}
import json
import os
import urllib.error
import urllib.parse
import urllib.request

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

KEY_ENV = "TENOR_API_KEY"
BASE_ENV = "TENOR_API_BASE"
DEFAULT_BASE = "https://tenor.googleapis.com"
CONFIG_NAME = "config.json"
SIGNUP_URL = "https://developers.google.com/tenor/guides/quickstart"

TIMEOUT = 15
DEFAULT_LIMIT = 8
MIN_LIMIT = 1
MAX_LIMIT = 50
DEFAULT_MEDIA_FILTER = "gif,tinygif"
DEFAULT_CONTENTFILTER = "low"
FORMATS = ("gif", "tinygif", "mp4", "tinymp4", "webm", "nanogif")
CONTENTFILTERS = ("off", "low", "medium", "high")
# 下载优先级：整图 > 小图 > 视频
DOWNLOAD_ORDER = ("gif", "tinygif", "mp4", "tinymp4", "webm", "nanogif")
MAX_BYTES = 25 * 1024 * 1024
USER_AGENT = "hermes-gif_search/1.0 (+https://developers.google.com/tenor)"


class _MissingKey(ValueError):
    """没配 API key：单独一类，便于 run() 给出 needs_config。"""


class _BadArg(ValueError):
    """参数非法 -> bad_request。"""


class _HttpError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class _NetworkError(RuntimeError):
    """连不上（DNS/TCP/TLS/超时）-> network_error。"""


class _BadResponse(RuntimeError):
    """HTTP 200 但响应不是预期 JSON -> bad_response。"""


# ------------------------------------------------------------------ 配置
def _skill_dir():
    return os.path.dirname(os.path.abspath(__file__))


def _load_config():
    """读同目录 config.json（模板见 config.example.json）；缺失/损坏当作空配置。"""
    try:
        with open(os.path.join(_skill_dir(), CONFIG_NAME), encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _api_key():
    """读取顺序：环境变量 TENOR_API_KEY > 同目录 config.json 的 TENOR_API_KEY。"""
    key = (os.environ.get(KEY_ENV) or "").strip()
    if not key:
        key = str(_load_config().get(KEY_ENV) or "").strip()
    if not key:
        raise _MissingKey(
            f"未配置 {KEY_ENV}：请设置环境变量，或把 {os.path.join(_skill_dir(), 'config.example.json')} "
            f"复制为 {CONFIG_NAME} 并填入 key（免费申请: {SIGNUP_URL}）"
        )
    return key


def _base_url():
    base = (os.environ.get(BASE_ENV) or "").strip().rstrip("/")
    return base or DEFAULT_BASE


# ------------------------------------------------------------------ 参数校验
def _as_limit(raw):
    if raw is None or str(raw).strip() == "":
        return DEFAULT_LIMIT
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise _BadArg(f"limit 必须是 {MIN_LIMIT}-{MAX_LIMIT} 的整数，收到: {raw!r}")
    if not MIN_LIMIT <= value <= MAX_LIMIT:
        raise _BadArg(f"limit 必须在 {MIN_LIMIT}-{MAX_LIMIT} 之间，收到: {value}")
    return value


def _as_timeout(raw):
    if raw is None or str(raw).strip() == "":
        return TIMEOUT
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise _BadArg(f"timeout 必须是数字（秒），收到: {raw!r}")
    if value <= 0:
        raise _BadArg(f"timeout 必须大于 0，收到: {value}")
    return min(value, 120.0)


def _as_media_filter(raw):
    if raw is None or str(raw).strip() == "":
        return DEFAULT_MEDIA_FILTER
    parts = [p.strip().lower() for p in str(raw).split(",") if p.strip()]
    if not parts:
        raise _BadArg(f"media_filter 不能为空，可选: {', '.join(FORMATS)}")
    bad = [p for p in parts if p not in FORMATS]
    if bad:
        raise _BadArg(f"media_filter 含未知格式 {', '.join(bad)}，可选: {', '.join(FORMATS)}")
    return ",".join(parts)


def _as_contentfilter(raw):
    if raw is None or str(raw).strip() == "":
        return DEFAULT_CONTENTFILTER
    value = str(raw).strip().lower()
    if value not in CONTENTFILTERS:
        raise _BadArg(f"contentfilter 只能是 {' / '.join(CONTENTFILTERS)}，收到: {raw!r}")
    return value


def _as_index(raw):
    if raw is None or str(raw).strip() == "":
        return 0
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise _BadArg(f"index 必须是非负整数，收到: {raw!r}")
    if value < 0:
        raise _BadArg(f"index 必须是非负整数，收到: {value}")
    return value


# ------------------------------------------------------------------ HTTP
def _redact(text, key):
    """错误信息里不许出现 API key。"""
    return str(text).replace(key, "***") if key else str(text)


def _open(url, timeout, accept="application/json"):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:  # 4xx/5xx：Tenor 会给 {"error": {...}}
        detail = ""
        try:
            body = exc.read()[:2000].decode("utf-8", "replace")
            parsed = json.loads(body)
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err, dict):
                detail = err.get("message") or err.get("status") or ""
            elif isinstance(err, str):
                detail = err
            if not detail:
                detail = body[:200]
        except Exception:  # noqa: BLE001 - 取详情失败不影响主错误
            detail = ""
        raise _HttpError(f"Tenor 返回 HTTP {exc.code}: {detail}".strip(), status=exc.code)
    except urllib.error.URLError as exc:
        raise _NetworkError(f"无法连接 Tenor（{_base_url()}）: {exc.reason}")
    except (OSError, ValueError) as exc:  # 超时/连接重置/非法 URL
        raise _NetworkError(f"无法连接 Tenor（{_base_url()}）: {exc}")


def _get_json(path, params, timeout):
    key = _api_key()
    query = dict(params)
    query["key"] = key
    url = f"{_base_url()}{path}?{urllib.parse.urlencode(query)}"
    try:
        with _open(url, timeout) as resp:
            raw = resp.read()
    except _HttpError as exc:
        raise _HttpError(_redact(str(exc), key), status=exc.status)
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise _BadResponse(f"{path} 响应不是合法 JSON: {exc}")
    if not isinstance(data, dict):
        raise _BadResponse(f"{path} 响应结构异常（顶层不是对象）")
    if data.get("error"):  # 少数情况 200 里带 error
        err = data["error"]
        message = err.get("message") if isinstance(err, dict) else str(err)
        raise _HttpError(f"Tenor 返回错误: {_redact(message, key)}")
    return data


# ------------------------------------------------------------------ 规范化
def _normalize(item):
    formats = item.get("media_formats") or {}

    def media(name):
        entry = formats.get(name)
        return entry.get("url") or "" if isinstance(entry, dict) else ""

    dims = None
    for name in DOWNLOAD_ORDER:
        entry = formats.get(name)
        if isinstance(entry, dict) and entry.get("dims"):
            dims = entry["dims"]
            break
    return {
        "title": (item.get("content_description") or item.get("title") or "").strip(),
        "gif": media("gif"),
        "tinygif": media("tinygif"),
        "mp4": media("mp4"),
        "dims": dims,
        "page_url": item.get("itemurl") or item.get("url") or "",
    }


def _results(data):
    items = data.get("results")
    if not isinstance(items, list):
        return []
    return [_normalize(i) for i in items if isinstance(i, dict)]


def _common(a):
    return {
        "limit": a["limit"],
        "media_filter": a["media_filter"],
        "contentfilter": a["contentfilter"],
        "locale": a["locale"],
    }


def _search(query_text, a, timeout):
    params = {
        "q": query_text,
        "limit": a["limit"],
        "media_filter": a["media_filter"],
        "contentfilter": a["contentfilter"],
    }
    if a["locale"]:
        params["locale"] = a["locale"]
    return _results(_get_json("/v2/search", params, timeout))


# ------------------------------------------------------------------ actions
def _act_search(a):
    query = str(a.get("query") or "").strip()
    if not query:
        return error("缺少必填参数 query（搜索词，如 'thumbs up'）", code="missing_argument")
    q = _build_query(a)
    results = _search(query, q, q["timeout"])
    return ok({
        "action": "search",
        "query": query,
        "count": len(results),
        "results": results,
        **_common(q),
        "timeout": q["timeout"],
    })


def _act_trending(a):
    q = _build_query(a)
    params = {
        "limit": q["limit"],
        "media_filter": q["media_filter"],
        "contentfilter": q["contentfilter"],
    }
    if q["locale"]:
        params["locale"] = q["locale"]
    source, fallback_reason = "featured", ""
    try:
        results = _results(_get_json("/v2/featured", params, q["timeout"]))
    except (_HttpError, _NetworkError, _BadResponse) as exc:
        # 官方 featured 端点不可用（区域限制/下线/网络）时退回空查询 search
        source, fallback_reason = "search", str(exc)[:200]
        results = _search("", q, q["timeout"])
    payload = {
        "action": "trending",
        "count": len(results),
        "results": results,
        "source": source,
        **_common(q),
        "timeout": q["timeout"],
    }
    if fallback_reason:
        payload["fallback_reason"] = fallback_reason
    return ok(payload)


def _pick_media(result):
    for name in DOWNLOAD_ORDER:
        url = result.get(name) or ""
        if url:
            return url
    return ""


def _target_path(output, url):
    path = os.path.expanduser(str(output).strip())
    if os.path.isdir(path) or path.endswith(("/", os.sep)):
        name = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1] or "tenor.gif"
        name = "".join(c for c in name if c.isalnum() or c in "._-") or "tenor.gif"
        path = os.path.join(path, name)
    return os.path.abspath(path)


def _download(url, path, timeout):
    try:
        with _open(url, timeout, accept="*/*") as resp:
            data = resp.read(MAX_BYTES + 1)
    except _HttpError as exc:
        raise _HttpError(f"下载失败，{exc}", status=exc.status)
    if len(data) > MAX_BYTES:
        raise _HttpError(f"文件超过上限 {MAX_BYTES} 字节，已放弃下载")
    if not data:
        raise _HttpError("下载到 0 字节，可能是空响应")
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
    except OSError as exc:
        raise OSError(f"写入 {path} 失败: {exc}")
    return len(data)


def _act_download(a):
    query = str(a.get("query") or "").strip()
    url = str(a.get("url") or "").strip()
    output = str(a.get("output") or "").strip()
    if query and url:
        return error("query 与 url 只能给一个", code="bad_request")
    if not query and not url:
        return error("缺少 query 或 url（二选一：搜索词或媒体直链）", code="missing_argument")
    if not output:
        return error("缺少必填参数 output（落盘路径，如 /tmp/gifs/a.gif）", code="missing_argument")
    index = _as_index(a.get("index"))
    timeout = _as_timeout(a.get("timeout"))

    title = ""
    if url:
        if not url.lower().startswith(("http://", "https://")):
            raise _BadArg(f"url 必须是 http/https 直链，收到: {url!r}")
    else:
        q = _build_query(a)
        results = _search(query, q, timeout)
        if not results:
            return error(f"搜索 '{query}' 没有结果", code="not_found")
        if index >= len(results):
            return error(
                f"index {index} 越界：'{query}' 只返回 {len(results)} 条（下标 0-{len(results) - 1}）",
                code="not_found",
            )
        url = _pick_media(results[index])
        if not url:
            return error(f"第 {index} 条结果没有可下载的媒体 URL", code="not_found")
        title = results[index]["title"]

    path = _target_path(output, url)
    size = _download(url, path, timeout)
    payload = {"action": "download", "path": path, "bytes": size, "url": url}
    if query:
        payload["query"] = query
        payload["index"] = index
    if title:
        payload["title"] = title
    return ok(payload)


# ------------------------------------------------------------------ 入口
def _build_query(a):
    """一次性校验全部通用参数，非法值立刻抛 _BadArg（不静默夹取）。"""
    return {
        "limit": _as_limit(a.get("limit")),
        "media_filter": _as_media_filter(a.get("media_filter")),
        "contentfilter": _as_contentfilter(a.get("contentfilter")),
        "locale": str(a.get("locale") or "").strip(),
        "timeout": _as_timeout(a.get("timeout")),
    }


_ACTIONS = {
    "search": _act_search,
    "trending": _act_trending,
    "download": _act_download,
}


def run(arguments):
    """skill 入口：arguments(dict) -> ok()/error() 信封（JSON 字符串）。"""
    a = arguments if isinstance(arguments, dict) else {}
    action = str(a.get("action") or "search").strip().lower()
    handler = _ACTIONS.get(action)
    if handler is None:
        return error(f"未知 action '{action}'，可用: {', '.join(_ACTIONS)}", code="unknown_action")
    try:
        return handler(a)
    except _MissingKey as exc:
        return error(str(exc), code="needs_config")
    except _BadArg as exc:
        return error(str(exc), code="bad_request")
    except _HttpError as exc:
        return error(str(exc), code="http_error", status=exc.status)
    except _NetworkError as exc:
        return error(str(exc), code="network_error")
    except _BadResponse as exc:
        return error(str(exc), code="bad_response")
    except OSError as exc:
        return error(f"本地文件/网络操作失败: {exc}", code="io_error")


if __name__ == "__main__":
    import sys

    _args = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {"action": "search", "query": "thumbs up"}
    print(run(_args))