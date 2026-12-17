# skill: notion
# description: Notion REST 读写：搜索 / 页面 / 数据库查询 / blocks 追加
# status: enable
# note: 纯标准库直连 api.notion.com，不依赖 ntn CLI；页面/数据库须先 Connect 到该 integration，否则 404；四端可用。
# usage:
#   arguments.action = search | get_page | create_page | update_page | query_database |
#                      get_blocks | append_blocks（默认 search）
#   search:         query（可选）/ filter_type=page|database（可选）/ page_size=20 /
#                   start_cursor（可选）/ sort_direction=ascending|descending（可选）
#   get_page:       page_id
#   create_page:    parent_id / parent_type=page|database（默认 page）/ title /
#                   properties（parent_type=database 时必填，含 title 属性）/
#                   title_property（database 父级时配合 title 用）/ children（block 数组）
#   update_page:    page_id / properties（对象）/ archived=true|false（可选，置 true = 归档）
#   query_database: database_id / filter（对象）/ sorts（数组）/ page_size=20 / start_cursor
#   get_blocks:     block_id 或 page_id / page_size=20 / start_cursor
#   append_blocks:  block_id 或 page_id / children（block 数组，单次最多 100）/ after（可选）
#   arguments.timeout = 请求超时秒数，默认 30
#   凭证: NOTION_API_KEY（兼容 NOTION_TOKEN）环境变量 > 同目录 config.json；
#         Notion-Version 默认 2022-06-28，可用 NOTION_VERSION 覆盖
#   示例: {"action": "search", "query": "周报", "page_size": 5}
#         {"action": "create_page", "parent_id": "abc123", "title": "会议记录",
#          "children": [{"type": "paragraph", "paragraph": {"rich_text": [{"text": {"content": "hi"}}]}}]}
#         {"action": "query_database", "database_id": "abc123",
#          "filter": {"property": "Status", "select": {"equals": "Active"}}}
#         {"action": "append_blocks", "block_id": "abc123",
#          "children": [{"type": "paragraph", "paragraph": {"rich_text": [{"text": {"content": "Hi"}}]}}]}
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

API_BASE = "https://api.notion.com/v1"
DEFAULT_VERSION = "2022-06-28"
DEFAULT_TIMEOUT = 30
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_CHILDREN = 100
_KEY_ENVS = ("NOTION_API_KEY", "NOTION_TOKEN")
_FILTER_TYPES = {"page": "page", "database": "database", "data_source": "data_source"}
_ID_FULL = re.compile(
    r"^([0-9a-fA-F]{8})-?([0-9a-fA-F]{4})-?([0-9a-fA-F]{4})-?([0-9a-fA-F]{4})-?([0-9a-fA-F]{12})$")
_ID_TRAILING = re.compile(r"([0-9a-fA-F]{32})$")
_ID_ANY = re.compile(r"[0-9a-fA-F]{32}")


class NotionError(Exception):
    """可预期的失败：携带信封 code 与（可选）HTTP 状态码。"""

    def __init__(self, message, code="notion_error", http_status=None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class MissingConfig(NotionError):
    """没配 token：单独一类，方便上层提示“待配置”。"""

    def __init__(self, message):
        super().__init__(message, code="needs_config")


# --------------------------------------------------------------------- 配置
def _load_config():
    """读取同目录 config.json（不写环境变量，保证 import 期零副作用）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _credential():
    """token 优先级：环境变量 NOTION_API_KEY > NOTION_TOKEN > config.json。"""
    cfg = _load_config()
    token = ""
    for name in _KEY_ENVS:
        token = str(os.environ.get(name) or "").strip()
        if token:
            break
    if not token:
        for name in _KEY_ENVS:
            token = str(cfg.get(name) or "").strip()
            if token:
                break
    if not token:
        raise MissingConfig(
            "未配置 Notion token：请设置环境变量 NOTION_API_KEY（兼容 NOTION_TOKEN），"
            "或写入同目录 config.json（模板见 config.example.json）"
        )
    version = (str(os.environ.get("NOTION_VERSION") or cfg.get("NOTION_VERSION") or "")
               .strip() or DEFAULT_VERSION)
    return token, version


def _version_tuple(version):
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(version or ""))
    if not match:
        return (2022, 6, 28)
    return tuple(int(part) for part in match.groups())


# --------------------------------------------------------------------- HTTP
def _request(method, path, payload=None, timeout=DEFAULT_TIMEOUT):
    """统一请求：把 HTTP 错误转成 NotionError(code='http_error', http_status=...)。"""
    token, version = _credential()
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(API_BASE + path, data=data, method=method.upper())
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Notion-Version", version)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        message = _error_message(body) or str(exc.reason)
        raise NotionError("HTTP %d: %s" % (exc.code, message),
                          code="http_error", http_status=exc.code)
    except urllib.error.URLError as exc:
        raise NotionError("无法连接 Notion API: %s" % (exc.reason,), code="connect_failed")
    except OSError as exc:
        raise NotionError("请求超时或网络错误: %s" % exc, code="connect_failed")

    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise NotionError("响应不是合法 JSON: %s" % raw[:200], code="bad_response")
    if isinstance(parsed, dict):
        return parsed
    return {"results": parsed}


def _error_message(body):
    """从 Notion 的 {"code":..., "message":...} 里取人类可读信息。"""
    if not body:
        return ""
    try:
        obj = json.loads(body)
    except ValueError:
        return body[:300]
    if isinstance(obj, dict):
        return obj.get("message") or obj.get("code") or body[:300]
    return body[:300]


# --------------------------------------------------------------------- 参数
def _as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _as_int(value, default, label="参数", low=None, high=None):
    if value is None or str(value).strip() == "":
        return default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise NotionError("%s 必须是整数，收到: %r" % (label, value), "invalid_argument")
    if low is not None and number < low:
        raise NotionError("%s 不能小于 %d" % (label, low), "invalid_argument")
    if high is not None and number > high:
        raise NotionError("%s 不能大于 %d" % (label, high), "invalid_argument")
    return number


def _as_obj(value, label):
    """接受 dict 或 JSON 字符串；空值返回 None。"""
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            parsed = json.loads(value)
        except ValueError:
            raise NotionError("%s 需要 JSON 对象，字符串无法解析" % label, "invalid_argument")
        if isinstance(parsed, dict):
            return parsed
    raise NotionError("%s 需要 JSON 对象" % label, "invalid_argument")


def _as_array(value, label):
    """接受 list 或 JSON 字符串；空值返回 None。"""
    if value is None:
        return None
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            parsed = json.loads(value)
        except ValueError:
            raise NotionError("%s 需要 JSON 数组，字符串无法解析" % label, "invalid_argument")
        if isinstance(parsed, list):
            return parsed
    raise NotionError("%s 需要 JSON 数组" % label, "invalid_argument")


def _norm_id(value, label):
    """规范化 Notion ID：接受 UUID（带/不带横线）、页面 URL、裸 slug。

    URL 形如 https://www.notion.so/My-Page-<32 hex>：先去查询串，再按「结尾 32 位十六进制」
    取 ID，避免把 slug 尾字母（如 Page 的 e）误当成 ID 首字符。
    """
    text = str(value or "").strip()
    if not text:
        raise NotionError("缺少必填参数 %s" % label, "missing_argument")
    text = text.split("?")[0].split("#")[0].rstrip("/")

    match = _ID_FULL.match(text)
    if match:
        groups = match.groups()
    else:
        flat = text.replace("-", "")
        tail = _ID_TRAILING.search(flat)
        if tail:
            groups = (tail.group(1),)
        else:
            found = _ID_ANY.findall(flat)
            groups = (found[-1],) if found else None

    if not groups:
        return text
    hexed = "".join(groups).lower()
    return "%s-%s-%s-%s-%s" % (hexed[:8], hexed[8:12], hexed[12:16], hexed[16:20], hexed[20:])


def _page_size(a):
    return _as_int(a.get("page_size"), DEFAULT_PAGE_SIZE, "page_size", 1, MAX_PAGE_SIZE)


def _rich_text(text):
    return [{"type": "text", "text": {"content": text}}]


def _timeout(a):
    return _as_int(a.get("timeout"), DEFAULT_TIMEOUT, "timeout", 1, 300)


def _paged_query(a):
    params = {"page_size": str(_page_size(a))}
    cursor = str(a.get("start_cursor") or "").strip()
    if cursor:
        params["start_cursor"] = cursor
    return urllib.parse.urlencode(params)


def _target_id(a):
    """get_blocks / append_blocks 同时接受 block_id 与 page_id。"""
    return _norm_id(a.get("block_id") or a.get("page_id"), "block_id 或 page_id")


def _search_filter(filter_type, version):
    key = str(filter_type).strip().lower()
    if key not in _FILTER_TYPES:
        raise NotionError(
            "不支持的 filter_type '%s'，可用: %s" % (filter_type, " / ".join(sorted(_FILTER_TYPES))),
            "invalid_argument",
        )
    value = _FILTER_TYPES[key]
    # 2025-09-03 起“数据库”在 API 中叫 data_source；老版本不认识这个词。
    if value == "data_source" and _version_tuple(version) < (2025, 9, 3):
        value = "database"
    elif value == "database" and _version_tuple(version) >= (2025, 9, 3):
        value = "data_source"
    return {"property": "object", "value": value}


# --------------------------------------------------------------------- 动作
def _act_search(a):
    payload = {"page_size": _page_size(a)}
    query = str(a.get("query") or "").strip()
    if query:
        payload["query"] = query
    filter_type = str(a.get("filter_type") or "").strip()
    if filter_type:
        payload["filter"] = _search_filter(filter_type, _credential()[1])
    direction = str(a.get("sort_direction") or "").strip().lower()
    if direction:
        if direction not in ("ascending", "descending"):
            raise NotionError("sort_direction 只能是 ascending / descending", "invalid_argument")
        payload["sort"] = {"direction": direction, "timestamp": "last_edited_time"}
    cursor = str(a.get("start_cursor") or "").strip()
    if cursor:
        payload["start_cursor"] = cursor
    return _request("POST", "/search", payload, _timeout(a))


def _act_get_page(a):
    page_id = _norm_id(a.get("page_id"), "page_id")
    return _request("GET", "/pages/" + page_id, None, _timeout(a))


def _act_create_page(a):
    parent_id = _norm_id(a.get("parent_id"), "parent_id")
    parent_type = str(a.get("parent_type") or "page").strip().lower()
    if parent_type not in ("page", "database"):
        raise NotionError("parent_type 只能是 page / database", "invalid_argument")

    title = str(a.get("title") or "").strip()
    properties = dict(_as_obj(a.get("properties"), "properties") or {})
    title_property = str(a.get("title_property") or "").strip()

    if parent_type == "database":
        if title and title_property:
            properties[title_property] = {"title": _rich_text(title)}
        if not properties:
            raise NotionError(
                "parent_type=database 时必须提供 properties 对象（其中含 title 属性）；"
                "也可用 title + title_property 让脚本代填标题属性",
                "missing_argument",
            )
    else:
        if title:
            properties["title"] = {"title": _rich_text(title)}
        elif not properties:
            raise NotionError("create_page 需要 title", "missing_argument")

    payload = {
        "parent": {"page_id" if parent_type == "page" else "database_id": parent_id},
        "properties": properties,
    }
    children = _as_array(a.get("children"), "children")
    if children:
        payload["children"] = children
    return _request("POST", "/pages", payload, _timeout(a))


def _act_update_page(a):
    page_id = _norm_id(a.get("page_id"), "page_id")
    payload = {}
    properties = _as_obj(a.get("properties"), "properties")
    if properties is not None:
        payload["properties"] = properties
    if a.get("archived") is not None:
        payload["archived"] = _as_bool(a.get("archived"), False)
    if not payload:
        raise NotionError("update_page 至少需要 properties 或 archived", "missing_argument")
    return _request("PATCH", "/pages/" + page_id, payload, _timeout(a))


def _act_query_database(a):
    database_id = _norm_id(a.get("database_id"), "database_id")
    payload = {"page_size": _page_size(a)}
    filter_obj = _as_obj(a.get("filter"), "filter")
    if filter_obj is not None:
        payload["filter"] = filter_obj
    sorts = _as_array(a.get("sorts"), "sorts")
    if sorts is not None:
        payload["sorts"] = sorts
    cursor = str(a.get("start_cursor") or "").strip()
    if cursor:
        payload["start_cursor"] = cursor

    timeout = _timeout(a)
    try:
        return _request("POST", "/databases/%s/query" % database_id, payload, timeout)
    except NotionError as exc:
        # 2025-09-03 起查询走 /data_sources/{id}/query，老路径会 400/404。
        if exc.http_status in (400, 404):
            try:
                return _request("POST", "/data_sources/%s/query" % database_id, payload, timeout)
            except NotionError:
                raise exc
        raise


def _act_get_blocks(a):
    block_id = _target_id(a)
    return _request("GET", "/blocks/%s/children?%s" % (block_id, _paged_query(a)),
                    None, _timeout(a))


def _act_append_blocks(a):
    block_id = _target_id(a)
    children = _as_array(a.get("children"), "children")
    if not children:
        raise NotionError("append_blocks 需要非空 children 数组", "missing_argument")
    if len(children) > MAX_CHILDREN:
        raise NotionError("children 单次最多 %d 个 block，收到 %d 个"
                          % (MAX_CHILDREN, len(children)), "invalid_argument")
    payload = {"children": children}
    after = str(a.get("after") or "").strip()
    if after:
        payload["after"] = _norm_id(after, "after")
    return _request("PATCH", "/blocks/%s/children" % block_id, payload, _timeout(a))


_ACTIONS = {
    "search": _act_search,
    "get_page": _act_get_page,
    "create_page": _act_create_page,
    "update_page": _act_update_page,
    "query_database": _act_query_database,
    "get_blocks": _act_get_blocks,
    "append_blocks": _act_append_blocks,
}


def run(arguments):
    """skill 入口：arguments(dict) -> ok()/error() 信封，result.data 为 Notion 原始响应。"""
    a = arguments or {}
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            return error("arguments 需要 JSON 对象", code="invalid_argument")
    if not isinstance(a, dict):
        return error("arguments 需要 JSON 对象", code="invalid_argument")

    action = str(a.get("action") or "search").strip().lower()
    handler = _ACTIONS.get(action)
    if handler is None:
        return error("未知 action '%s'，可用: %s" % (action, " / ".join(_ACTIONS)),
                     code="unknown_action")

    try:
        data = handler(a)
        return ok({"action": action, "data": data})
    except MissingConfig as exc:
        return error(str(exc), code=exc.code, config_keys=list(_KEY_ENVS) + ["NOTION_VERSION"])
    except NotionError as exc:
        return error(str(exc), code=exc.code, http_status=exc.http_status)
    except Exception as exc:  # 兜底：任何意外都包成信封，不把栈抛给上层
        return error("%s: %s" % (type(exc).__name__, exc), code="internal")


if __name__ == "__main__":
    _args = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {"action": "search"}
    print(run(_args))
