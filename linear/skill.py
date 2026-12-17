# skill: linear
# description: Linear 团队/工单/项目读写（列表、详情、创建、更新、评论）
# status: enable
# note: 需要 LINEAR_API_KEY（环境变量优先，其次 config.json）；Authorization 头不带 Bearer
# usage:
#   arguments.action = teams | issues | issue | create_issue | update_issue | comment | projects（默认 issues）
#   teams: limit（默认 100）
#   issues: team(key 或 id) / state(名称或类型 started/completed/...) / assignee(姓名或 me)
#           / query(标题关键字) / limit（默认 20，上限 250）
#   issue: id 或 identifier（如 ENG-123）/ include_comments（默认 false）
#   create_issue: team_id（必填）/ title（必填）/ description / assignee_id / priority(0-4)
#                 / state_id / label_ids（数组或逗号分隔）/ project_id
#   update_issue: id 或 identifier（必填）+ title / description / state_id / assignee_id
#                 / priority(0-4) / label_ids / due_date / project_id（至少给一个）
#   comment: issue_id（UUID 或 ENG-123）/ body
#   projects: limit（默认 20）
#   示例: {"action":"issues","team":"ENG","state":"started","limit":10}
#   示例: {"action":"create_issue","team_id":"TEAM_UUID","title":"修登录 bug","priority":2}
#   示例: {"action":"update_issue","identifier":"ENG-123","state_id":"In Progress"}
#   示例: {"action":"comment","issue_id":"ENG-123","body":"已定位，根因在 SSO 回调"}
"""Linear 脚本型技能：把 Linear GraphQL API 封成 action 信封。

设计要点：
  * 复用原 skill scripts/linear_api.py 的查询语句与映射思路，不在这里重写 GraphQL schema；
  * 原 CLI 的 sys.exit / print 全部换成 LinearError + ok()/error() 信封；
  * import 期零副作用（不读配置、不发请求），配置在 run() 里才加载；
  * 仅标准库，四端可用（Windows/macOS/Linux/Android-agent 同一份代码）。

凭证：LINEAR_API_KEY 环境变量 > 同目录 config.json。个人 API key 直接放 Authorization 头，
不要加 `Bearer ` 前缀（OAuth token 才需要 Bearer）。
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

try:  # android-agent / kelivo-agent
    from _envelope import ok, error
except ImportError:  # shell-tool
    from core.tools.envelope import ok, error

DEFAULT_URL = "https://api.linear.app/graphql"
TIMEOUT = 30
MAX_LIMIT = 250
DEFAULT_ISSUES_LIMIT = 20
DEFAULT_PROJECTS_LIMIT = 20
STATE_TYPES = ("triage", "backlog", "unstarted", "started", "completed", "canceled")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class LinearError(Exception):
    def __init__(self, message, code="linear_error", **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


# ---------------------------------------------------------------- 配置 / 凭证
def _config():
    """读取同目录 config.json（每次调用都读，便于用户改完配置立即生效）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _setting(name, default=""):
    value = os.environ.get(name)
    if value is None or not str(value).strip():
        value = _config().get(name)
    if value is None:
        return default
    return str(value).strip() or default


def _api_key():
    key = _setting("LINEAR_API_KEY")
    if not key:
        raise LinearError(
            "未配置 LINEAR_API_KEY：在 Linear Settings > Account > Security & access 生成"
            "个人 API key，然后设置环境变量或写入本技能目录 config.json",
            "needs_config",
            config_keys=["LINEAR_API_KEY"],
        )
    return key


def _api_url():
    return _setting("LINEAR_API_URL", DEFAULT_URL)


# ------------------------------------------------------------------ GraphQL
def _gql(query, variables=None):
    """执行 GraphQL 请求。HTTP 错误 / GraphQL 错误统一转 LinearError，不抛裸异常。"""
    payload = {"query": query}
    if variables:
        payload["variables"] = variables
    try:
        req = urllib.request.Request(
            _api_url(),
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": _api_key(),  # 个人 API key：不带 Bearer
                "User-Agent": "hermes-script-skill-linear/1.0",
            },
            method="POST",
        )
    except ValueError as exc:  # 非法 URL（含配置错字）
        raise LinearError("LINEAR_API_URL 不合法：%s" % exc, "network_error")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:600]
        except Exception:
            detail = ""
        raise LinearError(
            "Linear 返回 HTTP %s：%s" % (exc.code, _gql_messages(detail) or detail or exc.reason),
            "http_error",
            status=exc.code,
        )
    except urllib.error.URLError as exc:
        raise LinearError("网络错误：%s" % (exc.reason,), "network_error")
    except Exception as exc:  # socket timeout / ssl 等
        raise LinearError("%s: %s" % (type(exc).__name__, exc), "network_error")

    try:
        parsed = json.loads(body)
    except ValueError:
        raise LinearError("Linear 返回了非 JSON 内容：%s" % body[:300], "bad_response")
    if not isinstance(parsed, dict):
        raise LinearError("Linear 返回了非预期结构", "bad_response")

    errs = parsed.get("errors") or []
    data = parsed.get("data")
    if errs:
        raise LinearError(_gql_messages(errs), "graphql_error", errors=errs)
    if data is None:
        raise LinearError("Linear 未返回 data 字段", "bad_response")
    return data


def _gql_messages(value):
    """从 GraphQL errors（JSON 文本 / dict / list）里提取可读信息。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return value.strip()
    if isinstance(value, dict):
        items = value.get("errors") or []
    elif isinstance(value, list):
        items = value
    else:
        return str(value).strip()
    if not isinstance(items, list) or not items:
        return ""
    out = []
    for item in items:
        if isinstance(item, dict):
            out.append(str(item.get("message") or item))
        else:
            out.append(str(item))
    return "; ".join(out)


# ------------------------------------------------------------------- 参数工具
def _text_arg(args, key, required=False, label=None):
    raw = args.get(key)
    value = "" if raw is None else str(raw).strip()
    if required and not value:
        raise LinearError("缺少必填参数 %s" % (label or key), "invalid_argument")
    return value


def _int_arg(args, key, default, low, high):
    raw = args.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise LinearError("%s 必须是整数，收到 %r" % (key, raw), "invalid_argument")
    if value < low or value > high:
        raise LinearError("%s 必须在 %d-%d 之间，收到 %d" % (key, low, high, value),
                          "invalid_argument")
    return value


def _list_arg(args, key):
    raw = args.get(key)
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        items = [part.strip() for part in re.split(r"[\s,;]+", str(raw))]
    return [item for item in items if item]


def _is_uuid(value):
    return bool(_UUID_RE.match(value or ""))


def _is_state_type(value):
    return (value or "").strip().lower() in STATE_TYPES


# -------------------------------------------------------------- 引用解析
def _teams_all():
    data = _gql("query($first: Int!) { teams(first: $first) { nodes { id key name description } } }",
                {"first": 100})
    return (data.get("teams") or {}).get("nodes") or []


def _resolve_team(ref, teams=None):
    """团队 key（ENG）/ 名称 / UUID → 团队节点。"""
    if not ref:
        return None
    if _is_uuid(ref):
        return {"id": ref, "key": "", "name": ""}
    pool = teams if teams is not None else _teams_all()
    low = ref.strip().lower()
    for team in pool:
        if str(team.get("key") or "").lower() == low or \
                str(team.get("name") or "").lower() == low:
            return team
    raise LinearError("找不到团队 %r，可用：%s" % (
        ref, ", ".join("%s(%s)" % (t.get("key"), t.get("name")) for t in pool) or "无"),
        "not_found")


def _resolve_issue_uuid(ref):
    """把 ENG-123 解析成 issue UUID（comment 等 mutation 需要 UUID）。"""
    if _is_uuid(ref):
        return ref
    data = _gql("query($id: String!) { issue(id: $id) { id identifier } }", {"id": ref})
    issue = data.get("issue")
    if not issue:
        raise LinearError("找不到 issue %r" % ref, "not_found")
    return issue["id"]


def _resolve_state_id(issue_ref, ref):
    """state_id 既接受 UUID，也接受状态名（In Progress）或类型（started）。"""
    if not ref:
        return ""
    if _is_uuid(ref):
        return ref
    data = _gql("""query($id: String!) {
      issue(id: $id) { team { states(first: 100) { nodes { id name type } } } }
    }""", {"id": issue_ref})
    issue = data.get("issue") or {}
    nodes = ((issue.get("team") or {}).get("states") or {}).get("nodes") or []
    low = ref.strip().lower()
    hit = None
    for state in nodes:
        if str(state.get("name") or "").lower() == low:
            hit = state
            break
    if hit is None:
        for state in nodes:
            if str(state.get("type") or "").lower() == low:
                hit = state
                break
    if hit is None:
        raise LinearError("找不到状态 %r，该团队可用状态：%s" % (
            ref, ", ".join("%s(%s)" % (s.get("name"), s.get("type")) for s in nodes) or "无"),
            "not_found")
    return hit["id"]


def _resolve_user(ref):
    """assignee 既接受 UUID，也接受 me / 邮箱 / 姓名。"""
    if not ref:
        return ""
    if _is_uuid(ref):
        return ref
    low = ref.strip().lower()
    if low in ("me", "self", "我", "自己"):
        data = _gql("query { viewer { id name email } }")
        viewer = data.get("viewer") or {}
        if not viewer.get("id"):
            raise LinearError("无法获取当前用户（viewer）", "not_found")
        return viewer["id"]
    query = """query($filter: UserFilter, $first: Int!) {
      users(filter: $filter, first: $first) { nodes { id name email displayName } }
    }"""
    flt = {"email": {"eqIgnoreCase": ref}} if "@" in ref else \
        {"name": {"containsIgnoreCase": ref}}
    nodes = (_gql(query, {"filter": flt, "first": 10}).get("users") or {}).get("nodes") or []
    if not nodes:
        raise LinearError("找不到用户 %r" % ref, "not_found")
    return nodes[0]["id"]


# ------------------------------------------------------------------- 输出整形
def _issue_row(node):
    state = node.get("state") or {}
    assignee = node.get("assignee") or {}
    team = node.get("team") or {}
    labels = ((node.get("labels") or {}).get("nodes")) or []
    return {
        "id": node.get("id"),
        "identifier": node.get("identifier"),
        "title": node.get("title"),
        "state": state.get("name"),
        "state_type": state.get("type"),
        "assignee": assignee.get("name"),
        "priority": node.get("priority"),
        "priority_label": node.get("priorityLabel"),
        "team": team.get("key"),
        "labels": [l.get("name") for l in labels],
        "updated_at": node.get("updatedAt"),
        "url": node.get("url"),
    }


def _issues_text(rows):
    lines = []
    for row in rows:
        lines.append("%-10s %-14s %-8s %-12s %s" % (
            row.get("identifier") or "-",
            (row.get("state") or "-")[:14],
            str(row.get("priority_label") or row.get("priority") or "-")[:8],
            (row.get("assignee") or "-")[:12],
            row.get("title") or "",
        ))
    return "\n".join(lines)


def _project_row(node):
    lead = node.get("lead") or {}
    teams = ((node.get("teams") or {}).get("nodes")) or []
    return {
        "id": node.get("id"),
        "name": node.get("name"),
        "state": node.get("state"),
        "progress": node.get("progress"),
        "description": node.get("description"),
        "lead": lead.get("name"),
        "teams": [t.get("key") for t in teams],
        "start_date": node.get("startDate"),
        "target_date": node.get("targetDate"),
        "updated_at": node.get("updatedAt"),
        "url": node.get("url"),
    }


# ---------------------------------------------------------------- actions
def _do_teams(args):
    limit = _int_arg(args, "limit", 100, 1, MAX_LIMIT)
    teams = _teams_all()[:limit]
    rows = [{"id": t.get("id"), "key": t.get("key"), "name": t.get("name"),
             "description": t.get("description")} for t in teams]
    return ok({
        "teams": rows,
        "count": len(rows),
        "text": "\n".join("%-8s %s" % (r["key"] or "-", r["name"] or "") for r in rows),
    })


def _do_issues(args):
    team_ref = _text_arg(args, "team")
    state_ref = _text_arg(args, "state") or _text_arg(args, "status")
    assignee_ref = _text_arg(args, "assignee") or _text_arg(args, "assignee_email")
    keyword = _text_arg(args, "query")
    limit = _int_arg(args, "limit", DEFAULT_ISSUES_LIMIT, 1, MAX_LIMIT)

    flt = {}
    if team_ref:
        team = _resolve_team(team_ref)
        flt["team"] = {"id": {"eq": team["id"]}}
    if state_ref:
        if _is_state_type(state_ref):
            flt["state"] = {"type": {"eq": state_ref.strip().lower()}}
        else:
            flt["state"] = {"name": {"eqIgnoreCase": state_ref}}
    if assignee_ref:
        low = assignee_ref.strip().lower()
        if low in ("me", "self", "我", "自己"):
            flt["assignee"] = {"isMe": {"eq": True}}
        elif "@" in assignee_ref:
            flt["assignee"] = {"email": {"eqIgnoreCase": assignee_ref}}
        else:
            flt["assignee"] = {"name": {"containsIgnoreCase": assignee_ref}}
    if keyword:
        flt["title"] = {"containsIgnoreCase": keyword}

    query = """query($filter: IssueFilter, $first: Int!) {
      issues(filter: $filter, first: $first, orderBy: updatedAt) {
        nodes {
          id identifier title priority priorityLabel
          state { name type }
          assignee { name email }
          team { key name }
          labels { nodes { name } }
          updatedAt url
        }
        pageInfo { hasNextPage endCursor }
      }
    }"""
    data = _gql(query, {"filter": flt or None, "first": limit})
    block = data.get("issues") or {}
    rows = [_issue_row(n) for n in (block.get("nodes") or [])]
    page = block.get("pageInfo") or {}
    return ok({
        "issues": rows,
        "count": len(rows),
        "has_more": bool(page.get("hasNextPage")),
        "text": _issues_text(rows) or "没有匹配的 issue",
    })


def _do_issue(args):
    ref = _text_arg(args, "id") or _text_arg(args, "identifier") or _text_arg(args, "issue_id")
    if not ref:
        raise LinearError("需要 id 或 identifier（如 ENG-123）", "invalid_argument")
    with_comments = _as_bool(args.get("include_comments"), False)

    query = """query($id: String!, $withComments: Boolean!) {
      issue(id: $id) {
        id identifier title description priority priorityLabel
        state { id name type }
        assignee { id name email }
        creator { id name }
        team { id key name }
        project { id name }
        labels { nodes { id name } }
        parent { id identifier title }
        children { nodes { id identifier title state { name } } }
        comments(last: 30) @include(if: $withComments) {
          nodes { id body createdAt user { id name } }
        }
        createdAt updatedAt dueDate url
      }
    }"""
    issue = _gql(query, {"id": ref, "withComments": with_comments}).get("issue")
    if not issue:
        raise LinearError("找不到 issue %r" % ref, "not_found")

    state = issue.get("state") or {}
    assignee = issue.get("assignee") or {}
    team = issue.get("team") or {}
    project = issue.get("project") or {}
    result = {
        "id": issue.get("id"),
        "identifier": issue.get("identifier"),
        "title": issue.get("title"),
        "description": issue.get("description"),
        "state": state.get("name"),
        "state_id": state.get("id"),
        "state_type": state.get("type"),
        "assignee": assignee.get("name"),
        "assignee_id": assignee.get("id"),
        "creator": (issue.get("creator") or {}).get("name"),
        "team": team.get("key"),
        "team_id": team.get("id"),
        "project": project.get("name"),
        "labels": [l.get("name") for l in ((issue.get("labels") or {}).get("nodes") or [])],
        "parent": (issue.get("parent") or {}).get("identifier"),
        "children": [
            {"identifier": c.get("identifier"), "title": c.get("title"),
             "state": (c.get("state") or {}).get("name")}
            for c in ((issue.get("children") or {}).get("nodes") or [])
        ],
        "due_date": issue.get("dueDate"),
        "created_at": issue.get("createdAt"),
        "updated_at": issue.get("updatedAt"),
        "url": issue.get("url"),
    }
    if with_comments:
        result["comments"] = [
            {"id": c.get("id"), "body": c.get("body"), "created_at": c.get("createdAt"),
             "user": (c.get("user") or {}).get("name")}
            for c in ((issue.get("comments") or {}).get("nodes") or [])
        ]
    return ok(result)


def _do_create_issue(args):
    title = _text_arg(args, "title", required=True)
    team_ref = _text_arg(args, "team_id") or _text_arg(args, "team", required=True)
    team = _resolve_team(team_ref)

    inp = {"title": title, "teamId": team["id"]}
    description = _text_arg(args, "description")
    if description:
        inp["description"] = args.get("description")
    if args.get("priority") is not None and str(args.get("priority")).strip() != "":
        inp["priority"] = _int_arg(args, "priority", 0, 0, 4)
    assignee = _text_arg(args, "assignee_id") or _text_arg(args, "assignee")
    if assignee:
        inp["assigneeId"] = _resolve_user(assignee)
    state_ref = _text_arg(args, "state_id") or _text_arg(args, "state")
    if state_ref:
        if _is_uuid(state_ref):
            inp["stateId"] = state_ref
        else:
            inp["stateId"] = _resolve_state_in_team(team, state_ref)
    labels = _list_arg(args, "label_ids") or _list_arg(args, "labels")
    if labels:
        inp["labelIds"] = labels
    project = _text_arg(args, "project_id")
    if project:
        inp["projectId"] = project

    query = """mutation($input: IssueCreateInput!) {
      issueCreate(input: $input) {
        success
        issue { id identifier title state { name } assignee { name } priority url }
      }
    }"""
    payload = _gql(query, {"input": inp}).get("issueCreate") or {}
    if not payload.get("success"):
        raise LinearError("issue 创建失败（Linear 返回 success=false）", "api_error")
    issue = payload.get("issue") or {}
    return ok({
        "created": True,
        "id": issue.get("id"),
        "identifier": issue.get("identifier"),
        "title": issue.get("title"),
        "state": (issue.get("state") or {}).get("name"),
        "assignee": (issue.get("assignee") or {}).get("name"),
        "priority": issue.get("priority"),
        "url": issue.get("url"),
        "text": "已创建 %s %s" % (issue.get("identifier") or "", issue.get("title") or ""),
    })


def _resolve_state_in_team(team, ref):
    """已知团队时按名称/类型解析 stateId。"""
    data = _gql("""query($id: String!) {
      team(id: $id) { states(first: 100) { nodes { id name type } } }
    }""", {"id": team["id"]})
    nodes = ((data.get("team") or {}).get("states") or {}).get("nodes") or []
    low = ref.strip().lower()
    for state in nodes:
        if str(state.get("name") or "").lower() == low:
            return state["id"]
    for state in nodes:
        if str(state.get("type") or "").lower() == low:
            return state["id"]
    raise LinearError("团队 %s 里找不到状态 %r，可用：%s" % (
        team.get("key") or team.get("name") or team["id"], ref,
        ", ".join("%s(%s)" % (s.get("name"), s.get("type")) for s in nodes) or "无"),
        "not_found")


def _do_update_issue(args):
    ref = _text_arg(args, "id") or _text_arg(args, "identifier") or _text_arg(args, "issue_id")
    if not ref:
        raise LinearError("需要 id 或 identifier（如 ENG-123）", "invalid_argument")

    inp = {}
    if args.get("title") is not None and str(args.get("title")).strip():
        inp["title"] = str(args.get("title")).strip()
    if args.get("description") is not None and str(args.get("description")).strip() != "":
        inp["description"] = args.get("description")
    if args.get("priority") is not None and str(args.get("priority")).strip() != "":
        inp["priority"] = _int_arg(args, "priority", 0, 0, 4)
    assignee = _text_arg(args, "assignee_id") or _text_arg(args, "assignee")
    if assignee:
        inp["assigneeId"] = _resolve_user(assignee)
    state_ref = _text_arg(args, "state_id") or _text_arg(args, "state")
    if state_ref:
        inp["stateId"] = _resolve_state_id(ref, state_ref)
    labels = _list_arg(args, "label_ids") or _list_arg(args, "labels")
    if labels:
        inp["labelIds"] = labels
    project = _text_arg(args, "project_id")
    if project:
        inp["projectId"] = project
    due = _text_arg(args, "due_date")
    if due:
        inp["dueDate"] = due

    if not inp:
        raise LinearError(
            "没有可更新字段，至少给 title / description / state_id / assignee_id / priority 之一",
            "invalid_argument")

    query = """mutation($id: String!, $input: IssueUpdateInput!) {
      issueUpdate(id: $id, input: $input) {
        success
        issue {
          id identifier title state { name type } assignee { name }
          priority labels { nodes { name } } dueDate url
        }
      }
    }"""
    payload = _gql(query, {"id": ref, "input": inp}).get("issueUpdate") or {}
    if not payload.get("success"):
        raise LinearError("issue 更新失败（Linear 返回 success=false）", "api_error")
    issue = payload.get("issue") or {}
    return ok({
        "updated": True,
        "id": issue.get("id"),
        "identifier": issue.get("identifier"),
        "title": issue.get("title"),
        "state": (issue.get("state") or {}).get("name"),
        "assignee": (issue.get("assignee") or {}).get("name"),
        "priority": issue.get("priority"),
        "labels": [l.get("name") for l in ((issue.get("labels") or {}).get("nodes") or [])],
        "due_date": issue.get("dueDate"),
        "url": issue.get("url"),
        "applied": sorted(inp.keys()),
        "text": "已更新 %s（%s）" % (issue.get("identifier") or ref, ", ".join(sorted(inp.keys()))),
    })


def _do_comment(args):
    ref = _text_arg(args, "issue_id") or _text_arg(args, "id") or _text_arg(args, "identifier")
    if not ref:
        raise LinearError("需要 issue_id（UUID 或 ENG-123）", "invalid_argument")
    body = _text_arg(args, "body", required=True, label="body（评论内容）")

    issue_uuid = _resolve_issue_uuid(ref)
    query = """mutation($input: CommentCreateInput!) {
      commentCreate(input: $input) {
        success
        comment { id body createdAt }
      }
    }"""
    payload = _gql(query, {"input": {"issueId": issue_uuid, "body": args.get("body")}}
                   ).get("commentCreate") or {}
    if not payload.get("success"):
        raise LinearError("评论创建失败（Linear 返回 success=false）", "api_error")
    comment = payload.get("comment") or {}
    return ok({
        "comment_id": comment.get("id"),
        "body": comment.get("body"),
        "created_at": comment.get("createdAt"),
        "issue_id": issue_uuid,
        "text": "已评论 %s" % ref,
    })


def _do_projects(args):
    limit = _int_arg(args, "limit", DEFAULT_PROJECTS_LIMIT, 1, MAX_LIMIT)
    query = """query($first: Int!) {
      projects(first: $first, orderBy: updatedAt) {
        nodes {
          id name state progress description startDate targetDate updatedAt url
          lead { id name }
          teams { nodes { id key name } }
        }
      }
    }"""
    nodes = (_gql(query, {"first": limit}).get("projects") or {}).get("nodes") or []
    rows = [_project_row(n) for n in nodes]
    return ok({
        "projects": rows,
        "count": len(rows),
        "text": "\n".join("%-28s %-10s %s%%" % (
            (r["name"] or "-")[:28], r["state"] or "-",
            int(round((r["progress"] or 0) * 100))) for r in rows),
    })


def _as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


_ACTIONS = {
    "teams": _do_teams,
    "issues": _do_issues,
    "issue": _do_issue,
    "create_issue": _do_create_issue,
    "update_issue": _do_update_issue,
    "comment": _do_comment,
    "projects": _do_projects,
}


def run(arguments):
    args = arguments or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return error("arguments 必须是 JSON 对象", code="invalid_argument")
    if not isinstance(args, dict):
        return error("arguments 必须是 JSON 对象", code="invalid_argument")
    action = str(args.get("action") or "issues").strip().lower()
    # 兼容连字符写法：create-issue / update-issue
    action = action.replace("-", "_")
    handler = _ACTIONS.get(action)
    if handler is None:
        return error("未知 action %r，可用：%s" % (action, " / ".join(_ACTIONS)),
                     code="unknown_action")
    try:
        return handler(args)
    except LinearError as exc:
        return error(str(exc), code=exc.code, **exc.extra)
    except Exception as exc:  # 兜底：绝不把裸异常抛给调用方
        return error("%s: %s" % (type(exc).__name__, exc), code="internal")


if __name__ == "__main__":
    payload = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    print(run(payload))
