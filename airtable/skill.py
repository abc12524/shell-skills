# skill: airtable
# description: Airtable REST API：元数据 + records CRUD/upsert/批量（纯标准库）
# status: enable
# note: 凭证 AIRTABLE_API_KEY（兼容 AIRTABLE_TOKEN），优先环境变量，其次 config.json；可设默认 AIRTABLE_BASE_ID
# usage:
#   arguments.action = list_bases | list_tables | list | get | create | update | delete | upsert | batch
#     list_bases   列出 token 可见的 base（可选 limit）
#     list_tables  base_id 必填，返回表 + 字段 schema（include_fields=true 时带字段/选项）
#     list         base_id / table 必填；max_records / view / filter_by_formula / sort / fields / page_size / offset
#     get          base_id / table / record_id
#     create       fields（对象）+ 可选 typecast
#     update       record_id + fields（PATCH 合并，未给的字段保持不变）
#     delete       record_id
#     upsert       fields + fields_to_merge_on（数组，按这些字段合并）
#     batch        batch_action=create|update|delete|upsert + records（数组，自动按 10 条分批）
#   sort: ["Priority", "Due:desc"] 或 [{"field":"Due","direction":"desc"}]
#   fields: ["Name","Status"] 或 "Name,Status"（只取指定字段）
#   示例: {"action":"list","table":"Tasks","filter_by_formula":"{Status}='Todo'","max_records":5}
#   示例: {"action":"create","table":"Tasks","fields":{"Name":"New","Status":"Todo"},"typecast":true}
#   示例: {"action":"batch","table":"Tasks","batch_action":"delete","records":[{"id":"rec1"},{"id":"rec2"}]}
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

try:  # android-agent / kelivo-agent
    from _envelope import ok, error
except ImportError:  # shell-tool
    from core.tools.envelope import ok, error

API = "https://api.airtable.com/v0"
DEFAULT_TIMEOUT = 30
MAX_BATCH = 10          # Airtable 单次批量上限
MAX_PAGES = 50          # 翻页保护，避免一次抓几万条
BATCH_PAUSE = 0.25      # 多批之间小睡，避开 5 req/sec/base

_ACTION_NAMES = ("list_bases", "list_tables", "list", "get", "create", "update",
                 "delete", "upsert", "batch")
_BATCH_MODES = ("create", "update", "delete", "upsert")


class AirtableError(Exception):
    def __init__(self, message, code="airtable_error", status=None):
        super().__init__(message)
        self.code = code
        self.status = status


# --------------------------------------------------------------------- 配置
def _load_config():
    """config.json 里的键补进 os.environ（不覆盖已有环境变量）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            os.environ.setdefault(key, str(value))


def _env(*names):
    for name in names:
        value = str(os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def _client(a):
    _load_config()
    token = str(a.get("api_key") or a.get("token") or "").strip()
    if not token:
        token = _env("AIRTABLE_API_KEY", "AIRTABLE_TOKEN")
    if not token:
        raise AirtableError(
            "缺少 Airtable 凭证：请设置环境变量 AIRTABLE_API_KEY（兼容 AIRTABLE_TOKEN）"
            "或写入本技能目录 config.json", "needs_config")
    try:
        timeout = float(a.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        raise AirtableError("timeout 必须是数字", "invalid_argument")
    base = str(a.get("base_id") or a.get("base") or "").strip()
    if not base:
        base = _env("AIRTABLE_BASE_ID")
    return Client(token, timeout, base)


def _base(a, client):
    base = str(a.get("base_id") or a.get("base") or client.base_id or "").strip()
    if not base:
        raise AirtableError("缺少 base_id（app...），可在 config.json 设置默认 AIRTABLE_BASE_ID",
                            "invalid_argument")
    return base


def _table(a):
    table = str(a.get("table") or a.get("table_id") or "").strip()
    if not table:
        raise AirtableError("缺少 table（表名或 tbl... ID）", "invalid_argument")
    return table


def _record_id(a):
    rid = str(a.get("record_id") or a.get("id") or "").strip()
    if not rid:
        raise AirtableError("缺少 record_id（rec...）", "invalid_argument")
    return rid


# --------------------------------------------------------------------- 参数工具
def _as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _as_int(value, default, label):
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise AirtableError("%s 必须是整数" % label, "invalid_argument")


def _parse_obj(value, label):
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            data = json.loads(value)
        except ValueError:
            raise AirtableError("%s 需要 JSON 对象: %s" % (label, value[:120]),
                                "invalid_argument")
        if isinstance(data, dict):
            return data
    raise AirtableError("%s 需要对象（dict 或 JSON 字符串）" % label, "invalid_argument")


def _parse_list(value, label):
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                value = json.loads(text)
            except ValueError:
                raise AirtableError("%s 需要 JSON 数组: %s" % (label, text[:120]),
                                    "invalid_argument")
        else:
            return [part.strip() for part in text.replace("\n", ",").split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            text = str(item).strip()
            if text and text not in out:
                out.append(text)
        return out
    raise AirtableError("%s 需要数组" % label, "invalid_argument")


def _sort_params(value):
    """["Field", "Due:desc", "-Name"] / [{"field","direction"}] -> query 对。"""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    pairs, index = [], 0
    for item in items:
        field, direction = None, None
        if isinstance(item, dict):
            field = item.get("field") or item.get("name")
            direction = item.get("direction") or item.get("dir")
        else:
            text = str(item).strip()
            if not text:
                continue
            if text.startswith("-"):
                field, direction = text[1:].strip(), "desc"
            elif ":" in text:
                field, direction = text.rsplit(":", 1)
                field, direction = field.strip(), direction.strip()
            else:
                field = text
        if not field:
            raise AirtableError("sort 项缺少字段名: %r" % (item,), "invalid_argument")
        direction = str(direction or "asc").strip().lower()
        if direction not in ("asc", "desc"):
            raise AirtableError("sort 方向只能是 asc / desc: %r" % (direction,),
                                "invalid_argument")
        pairs.append(("sort[%d][field]" % index, field))
        pairs.append(("sort[%d][direction]" % index, direction))
        index += 1
    return pairs


# --------------------------------------------------------------------- HTTP
def _maybe_json(raw):
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _describe(status, payload):
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            etype = str(err.get("type") or "").strip()
            msg = str(err.get("message") or "").strip()
            detail = "%s: %s" % (etype, msg) if etype and msg else (msg or etype)
        elif err:
            detail = str(err)
        else:
            detail = ""
        if not detail:
            detail = json.dumps(payload, ensure_ascii=False)
    else:
        detail = str(payload or "").strip()
    return "Airtable HTTP %s - %s" % (status, (detail[:300] or "无错误详情"))


def _retry_after(headers, attempt):
    raw = ""
    try:
        raw = headers.get("Retry-After") or ""
    except Exception:
        raw = ""
    try:
        delay = float(raw)
    except (TypeError, ValueError):
        delay = float(attempt)
    return min(max(delay, 0.5), 5.0)


class Client:
    def __init__(self, token, timeout=DEFAULT_TIMEOUT, base_id=""):
        self.token = token
        self.timeout = timeout
        self.base_id = base_id

    def request(self, method, path, params=None, body=None):
        url = API + path
        if params:
            query = urlencode(list(params), doseq=True)
            if query:
                url += "?" + query
        payload = None
        headers = {"Authorization": "Bearer " + self.token,
                   "Accept": "application/json"}
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        attempt = 0
        while True:
            req = Request(url, data=payload, headers=headers, method=method)
            try:
                with urlopen(req, timeout=self.timeout) as resp:
                    return _maybe_json(resp.read().decode("utf-8", "replace")) or {}
            except HTTPError as exc:
                raw = ""
                try:
                    raw = exc.read().decode("utf-8", "replace")
                except Exception:
                    raw = ""
                if exc.code == 429 and attempt < 2:
                    attempt += 1
                    time.sleep(_retry_after(exc.headers, attempt))
                    continue
                raise AirtableError(_describe(exc.code, _maybe_json(raw)),
                                    "http_error", status=exc.code)
            except URLError as exc:
                raise AirtableError("无法连接 Airtable：%s" % (exc.reason,),
                                    "connect_failed")
            except TimeoutError:
                raise AirtableError("请求 Airtable 超时（%ss）" % self.timeout,
                                    "timeout")


def _records_path(base, table):
    return "/%s/%s" % (quote(base, safe=""), quote(table, safe=""))


def _record_path(base, table, record_id):
    return "/%s/%s/%s" % (quote(base, safe=""), quote(table, safe=""),
                          quote(record_id, safe=""))


def _chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


# --------------------------------------------------------------------- 元数据
def _do_list_bases(client, a):
    limit = _as_int(a.get("limit"), 0, "limit")
    params, bases, offset, pages = [], [], "", 0
    while True:
        query = list(params)
        if offset:
            query.append(("offset", offset))
        data = client.request("GET", "/meta/bases", query)
        bases.extend(data.get("bases") or [])
        pages += 1
        offset = data.get("offset") or ""
        if not offset or pages >= MAX_PAGES or (limit > 0 and len(bases) >= limit):
            break
    if limit > 0:
        bases = bases[:limit]
    rows = ["| base_id | 名称 | 权限 |", "| --- | --- | --- |"]
    for b in bases:
        rows.append("| %s | %s | %s |" % (b.get("id") or "-",
                                          str(b.get("name") or "-").replace("|", "\\|"),
                                          b.get("permissionLevel") or "-"))
    return ok({"action": "list_bases", "count": len(bases),
               "bases": [{"id": b.get("id"), "name": b.get("name"),
                          "permission_level": b.get("permissionLevel")} for b in bases],
               "text": "\n".join(rows) if bases else "该 token 看不到任何 base"})


def _do_list_tables(client, a):
    base = _base(a, client)
    with_schema = _as_bool(a.get("include_fields"), True)
    tables, offset, pages = [], "", 0
    while True:
        query = []
        if offset:
            query.append(("offset", offset))
        data = client.request("GET", "/meta/bases/%s/tables" % quote(base, safe=""), query)
        tables.extend(data.get("tables") or [])
        pages += 1
        offset = data.get("offset") or ""
        if not offset or pages >= MAX_PAGES:
            break

    out, rows = [], ["| table | 名称 | 主字段 | 字段数 |", "| --- | --- | --- | ---: |"]
    for t in tables:
        fields = t.get("fields") or []
        names = [f.get("name") for f in fields if f.get("name")]
        primary = next((f.get("name") for f in fields if f.get("id") == t.get("primaryFieldId")),
                       names[0] if names else "-")
        rows.append("| %s | %s | %s | %d |" % (t.get("id") or "-",
                                               str(t.get("name") or "-").replace("|", "\\|"),
                                               str(primary or "-").replace("|", "\\|"),
                                               len(fields)))
        item = {"id": t.get("id"), "name": t.get("name"),
                "primary_field": primary, "field_count": len(fields),
                "views": [{"id": v.get("id"), "name": v.get("name"), "type": v.get("type")}
                          for v in (t.get("views") or [])]}
        if with_schema:
            item["fields"] = [{"id": f.get("id"), "name": f.get("name"), "type": f.get("type"),
                               "options": (f.get("options") or {}).get("choices")}
                              for f in fields]
        out.append(item)
    return ok({"action": "list_tables", "base_id": base, "count": len(out),
               "tables": out, "text": "\n".join(rows) if out else "该 base 下没有表"})


# --------------------------------------------------------------------- records
def _do_list(client, a):
    base, table = _base(a, client), _table(a)
    max_records = _as_int(a.get("max_records"), 0, "max_records")
    page_size = _as_int(a.get("page_size"), 100, "page_size")
    page_size = max(1, min(100, page_size))
    if max_records > 0:
        page_size = min(page_size, max_records)

    fixed = []
    view = a.get("view")
    if view:
        fixed.append(("view", str(view)))
    formula = a.get("filter_by_formula") or a.get("formula")
    if formula:
        fixed.append(("filterByFormula", str(formula)))
    fixed.extend(_sort_params(a.get("sort")))
    for name in _parse_list(a.get("fields"), "fields"):
        fixed.append(("fields[]", name))

    records, offset, pages = [], str(a.get("offset") or "").strip(), 0
    while True:
        query = list(fixed) + [("pageSize", page_size)]
        if max_records > 0:
            query.append(("maxRecords", max(max_records - len(records), 1)))
        if offset:
            query.append(("offset", offset))
        data = client.request("GET", _records_path(base, table), query)
        records.extend(data.get("records") or [])
        pages += 1
        offset = data.get("offset") or ""
        if not offset or pages >= MAX_PAGES:
            break
        if max_records <= 0 or len(records) >= max_records:
            break   # 未指定 max_records 时只取一页，offset 留给下次续读
    if max_records > 0:
        records = records[:max_records]
    return ok({"action": "list", "base_id": base, "table": table, "count": len(records),
               "pages": pages, "offset": offset or None, "records": records})


def _do_get(client, a):
    base, table = _base(a, client), _table(a)
    rid = _record_id(a)
    data = client.request("GET", _record_path(base, table, rid))
    return ok({"action": "get", "record": data})


def _do_create(client, a):
    base, table = _base(a, client), _table(a)
    fields = _parse_obj(a.get("fields"), "fields")
    if not fields:
        raise AirtableError("create 需要非空 fields 对象", "invalid_argument")
    body = {"fields": fields}
    if _as_bool(a.get("typecast")):
        body["typecast"] = True
    data = client.request("POST", _records_path(base, table), body=body)
    return ok({"action": "create", "id": data.get("id"),
               "created_time": data.get("createdTime"), "fields": data.get("fields")})


def _do_update(client, a):
    base, table = _base(a, client), _table(a)
    rid = _record_id(a)
    fields = _parse_obj(a.get("fields"), "fields")
    if not fields:
        raise AirtableError("update 需要非空 fields 对象（PATCH 只改给出的字段）",
                            "invalid_argument")
    body = {"fields": fields}
    if _as_bool(a.get("typecast")):
        body["typecast"] = True
    data = client.request("PATCH", _record_path(base, table, rid), body=body)
    return ok({"action": "update", "id": data.get("id") or rid,
               "fields": data.get("fields")})


def _do_delete(client, a):
    base, table = _base(a, client), _table(a)
    rid = _record_id(a)
    data = client.request("DELETE", _record_path(base, table, rid))
    return ok({"action": "delete", "id": data.get("id") or rid,
               "deleted": bool(data.get("deleted", True))})


def _do_upsert(client, a):
    base, table = _base(a, client), _table(a)
    fields = _parse_obj(a.get("fields"), "fields")
    if not fields:
        raise AirtableError("upsert 需要非空 fields 对象", "invalid_argument")
    merge = _parse_list(a.get("fields_to_merge_on"), "fields_to_merge_on")
    if not merge:
        raise AirtableError("upsert 需要 fields_to_merge_on（用于匹配已有记录的字段，"
                            "如 [\"Email\"]）", "invalid_argument")
    body = {"performUpsert": {"fieldsToMergeOn": merge},
            "records": [{"fields": fields}]}
    if _as_bool(a.get("typecast")):
        body["typecast"] = True
    data = client.request("PATCH", _records_path(base, table), body=body)
    records = data.get("records") or []
    record = records[0] if records else {}
    return ok({"action": "upsert", "record": record,
               "id": record.get("id"),
               "created": record.get("id") in (data.get("createdRecords") or []),
               "created_records": data.get("createdRecords") or [],
               "updated_records": data.get("updatedRecords") or []})


def _batch_rows(records, mode):
    """把 records 数组规范成 [{"id":..., "fields":...}]。"""
    rows = []
    for idx, item in enumerate(records):
        if isinstance(item, str):
            item = {"id": item} if mode in ("update", "delete") else json.loads(item)
        if not isinstance(item, dict):
            raise AirtableError("records[%d] 需要对象" % idx, "invalid_argument")
        if "fields" in item or "id" in item or "record_id" in item:
            rid = str(item.get("id") or item.get("record_id") or "").strip()
            raw = item.get("fields")
            fields = _parse_obj(raw, "records[%d].fields" % idx) if raw is not None else {}
            if not fields and mode in ("create", "update", "upsert"):
                # 允许 {"id":..., "Name": "x"} 这种平铺写法
                fields = {k: v for k, v in item.items() if k not in ("id", "record_id", "fields")}
        else:
            rid, fields = "", dict(item)
        if mode in ("create", "upsert") and not fields:
            raise AirtableError("records[%d] 缺少 fields" % idx, "invalid_argument")
        if mode in ("update", "delete") and not rid:
            raise AirtableError("records[%d] 缺少 id（rec...）" % idx, "invalid_argument")
        if mode == "update" and not fields:
            raise AirtableError("records[%d] 缺少 fields" % idx, "invalid_argument")
        rows.append({"id": rid, "fields": fields})
    return rows


def _do_batch(client, a):
    base, table = _base(a, client), _table(a)
    mode = str(a.get("batch_action") or a.get("mode") or a.get("method") or "").strip().lower()
    if mode not in _BATCH_MODES:
        raise AirtableError("batch 需要 batch_action: %s" % " / ".join(_BATCH_MODES),
                            "invalid_argument")
    raw = a.get("records")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except ValueError:
            raise AirtableError("records 需要 JSON 数组", "invalid_argument")
    if not isinstance(raw, list) or not raw:
        raise AirtableError("batch 需要非空 records 数组（单批最多 %d 条，自动分片）"
                            % MAX_BATCH, "invalid_argument")

    typecast = _as_bool(a.get("typecast"))
    merge = _parse_list(a.get("fields_to_merge_on"), "fields_to_merge_on")
    if mode == "upsert" and not merge:
        raise AirtableError("batch upsert 需要 fields_to_merge_on", "invalid_argument")

    path = _records_path(base, table)
    rows = _batch_rows(raw, mode)
    results, created, updated, deleted, batches = [], [], [], [], 0
    for chunk in _chunks(rows, MAX_BATCH):
        if batches:
            time.sleep(BATCH_PAUSE)
        batches += 1
        if mode == "delete":
            data = client.request("DELETE", path,
                                  params=[("records[]", r["id"]) for r in chunk])
            deleted.extend(d.get("id") for d in (data.get("records") or []) if d.get("id"))
            results.extend(data.get("records") or [])
        elif mode == "update":
            body = {"records": [{"id": r["id"], "fields": r["fields"]} for r in chunk]}
            if typecast:
                body["typecast"] = True
            data = client.request("PATCH", path, body=body)
            results.extend(data.get("records") or [])
        elif mode == "upsert":
            body = {"performUpsert": {"fieldsToMergeOn": merge},
                    "records": [{"fields": r["fields"]} for r in chunk]}
            if typecast:
                body["typecast"] = True
            data = client.request("PATCH", path, body=body)
            results.extend(data.get("records") or [])
            created.extend(data.get("createdRecords") or [])
            updated.extend(data.get("updatedRecords") or [])
        else:
            body = {"records": [{"fields": r["fields"]} for r in chunk]}
            if typecast:
                body["typecast"] = True
            data = client.request("POST", path, body=body)
            results.extend(data.get("records") or [])

    payload = {"action": "batch", "mode": mode, "base_id": base, "table": table,
               "count": len(rows), "batches": batches, "records": results}
    if mode == "delete":
        payload["deleted_ids"] = deleted
    if mode == "upsert":
        payload["created_records"] = created
        payload["updated_records"] = updated
    return ok(payload)


_ACTIONS = {
    "list_bases": _do_list_bases,
    "list_tables": _do_list_tables,
    "list": _do_list,
    "get": _do_get,
    "create": _do_create,
    "update": _do_update,
    "delete": _do_delete,
    "upsert": _do_upsert,
    "batch": _do_batch,
}


def run(arguments):
    a = arguments if isinstance(arguments, dict) else {}
    action = str(a.get("action") or "list_bases").strip().lower()
    handler = _ACTIONS.get(action)
    if handler is None:
        return error("未知 action '%s'，可用: %s" % (action, " / ".join(_ACTION_NAMES)),
                     code="unknown_action")
    try:
        return handler(_client(a), a)
    except AirtableError as exc:
        return error(str(exc), code=exc.code, http_status=exc.status)
    except Exception as exc:
        return error("%s: %s" % (type(exc).__name__, exc), code="internal")


if __name__ == "__main__":
    print(run(json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}))
