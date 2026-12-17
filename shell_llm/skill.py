# skill: shell_llm
# description: 直连 shell-tool HTTP SSE 接口向 LLM 提问，结果与 shell-tool-c st -j 同形
# status: enable
# usage:
#   arguments.question = 问题文本（必填）
#   arguments.session  = 续聊会话 id（与 new 互斥）
#   arguments.new      = true 新开会话（默认 false）；arguments.model = 覆盖模型；arguments.timeout = 秒（默认 900）
#   返回: result = {ok,session,content,tool_calls,tool_rounds,tokens,context,currency,cost,balance,elapsed_ms,error}
#   配置: 同目录 config.json {"url","token"}；env SHELL_TOOL_API_URL / SHELL_TOOL_API_KEY（优先于 config.json）
#   注意: 大模型输出时间无法确定，尽量在 nohup_run 下运行（提交后查日志取结果，不要在对话里干等）
#   示例: nohup_run run command="python /path/to/shell-tool/cli.py -R run shell_llm '{\"question\":\"...\"}'"
"""调用 shell-tool / go-shell HTTP API 的 SSE 接口，把流式事件聚合成 st -j 同形结果。

import 期零副作用；所有输出都经 ok()/error() 信封返回，run() 内不 print。
配置优先级：环境变量 > 同目录 config.json > 默认值；config.json 缺失或损坏静默回退。
"""
import json
import math
import os
import time
import urllib.error
import urllib.request

try:  # android-agent / kelivo-agent
    from _envelope import ok, error
except ImportError:  # shell-tool
    from core.tools.envelope import ok, error

DEFAULT_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT = 900
CFG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

QUESTION_ALIASES = ("question", "prompt", "q", "message", "text", "content")
SESSION_ALIASES = ("session", "session_id")
NEW_ALIASES = ("new", "fresh")


# ------------------------------------------------------------------ 配置 ---
def _load_config():
    """读取同目录 config.json；不存在或损坏时静默返回空 dict。"""
    try:
        with open(CFG_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cfg():
    data = _load_config()

    url = ""
    for env in ("SHELL_TOOL_API_URL", "SHELL_TOOL_URL"):
        url = (os.environ.get(env) or "").strip()
        if url:
            break
    if not url:
        url = str(data.get("url") or "").strip() or DEFAULT_URL
    url = url.rstrip("/")

    token = ""
    for env in ("SHELL_TOOL_API_KEY", "SHELL_TOOL_TOKEN", "DP_ACCESS_CODE"):
        token = (os.environ.get(env) or "").strip()
        if token:
            break
    if not token:
        token = str(data.get("token") or "").strip()

    return {"url": url + "/chat/stream", "token": token}


# ------------------------------------------------------------ 参数归一化 ---
def _first_present(a, keys):
    """按别名顺序取第一个非空值；未找到返回 None。"""
    for key in keys:
        if key in a:
            value = a[key]
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return value
    return None


def _to_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "y", "on"):
            return True
        if v in ("false", "0", "no", "n", "off", ""):
            return False
    return bool(value)


def _to_timeout(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_TIMEOUT
    try:
        t = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(t) or t <= 0:
        return None
    return t


# ------------------------------------------------------------- 结果构造 ---
def _new_result():
    """按约定字段顺序构造缺省结果。"""
    empty_usage = {}
    r = {}

    def _init():
        r["ok"] = False
        r["session"] = ""
        r["content"] = ""
        r["tool_calls"] = 0
        r["tool_rounds"] = 0
        r["tokens"] = {
            "prompt": 0,
            "cache_hit": 0,
            "cache_miss": 0,
            "completion": 0,
            "total": 0,
            "cache_hit_percent": 0.0,
        }
        r["context"] = {"used": 0, "limit": 0, "percent": 0.0}
        r["currency"] = ""
        r["cost"] = {"total": 0.0, "hit": 0.0, "miss": 0.0, "completion": 0.0}
        r["balance"] = {"total": None, "currency": ""}
        r["elapsed_ms"] = 0
        r["error"] = None

    _init()
    r["_usage"] = empty_usage  # 非输出字段，最终删除
    return r


def _num(value, default=0.0):
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else default
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return default
        try:
            v = float(s)
        except ValueError:
            return default
        return v if math.isfinite(v) else default
    return default


def _int(value):
    return int(_num(value, 0.0))


def _parse_balance(value):
    """余额：能完整解析为有限数字才返回 float，否则 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            v = float(s)
        except ValueError:
            return None
        return v if math.isfinite(v) else None
    return None


def _apply_usage(r, usage):
    if not isinstance(usage, dict):
        return
    hit = _int(usage.get("hit"))
    miss = _int(usage.get("miss"))
    out = _int(usage.get("out"))
    prompt = hit + miss
    total = prompt + out
    hit_pct = round(hit * 100.0 / prompt, 2) if prompt > 0 else 0.0
    r["tokens"] = {
        "prompt": prompt,
        "cache_hit": hit,
        "cache_miss": miss,
        "completion": out,
        "total": total,
        "cache_hit_percent": hit_pct,
    }

    used = _int(usage.get("context_used"))
    limit = _int(usage.get("context_limit"))
    if limit > 0:
        pct = round(_num(usage.get("context_percent"), 0.0) * 100.0, 2)
    else:
        pct = 0.0
    r["context"] = {"used": used, "limit": limit, "percent": pct}

    currency = usage.get("currency")
    currency = currency if isinstance(currency, str) else ("" if currency is None else str(currency))
    r["currency"] = currency
    r["cost"] = {
        "total": round(_num(usage.get("total"), 0.0), 6),
        "hit": round(_num(usage.get("cost_hit"), 0.0), 6),
        "miss": round(_num(usage.get("cost_miss"), 0.0), 6),
        "completion": round(_num(usage.get("cost_out"), 0.0), 6),
    }
    r["balance"] = {
        "total": _parse_balance(usage.get("balance")),
        "currency": currency,
    }


def _finish(r, elapsed_ms):
    r.pop("_usage", None)
    r["elapsed_ms"] = int(elapsed_ms)
    return r


def _http_error_text(err):
    """提取 HTTP 错误体里的说明（JSON 优先）。"""
    raw = ""
    try:
        raw = err.read().decode("utf-8", errors="replace")
    except Exception:
        raw = ""
    body = None
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                body = parsed
        except ValueError:
            body = None
    return raw, body


def _call_llm(url, token, payload, timeout, session_fallback):
    """发送请求并聚合 SSE；返回按约定字段顺序构造的结果 dict（尚未填 elapsed_ms）。"""
    r = _new_result()
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")

    error_msg = None
    done = False
    usage_seen = None
    session_id = ""
    contents = []
    tool_calls = 0
    tool_rounds = 0

    def _handle_event(evt):
        nonlocal error_msg, done, usage_seen, session_id, tool_calls, tool_rounds
        if not isinstance(evt, dict):
            return False
        etype = evt.get("type")
        if etype == "session":
            sid = evt.get("id")
            if sid is not None and str(sid) != "":
                session_id = str(sid)
        elif etype == "content":
            chunk = evt.get("content")
            if chunk is not None:
                contents.append(chunk if isinstance(chunk, str) else str(chunk))
        elif etype == "tool_round":
            tool_rounds += 1
        elif etype == "tool_call":
            tool_calls += 1
        elif etype == "usage":
            usage_seen = evt
        elif etype == "error":
            msg = evt.get("error")
            if not msg:
                msg = evt.get("code") or "服务端返回错误"
            error_msg = str(msg)
            return True
        elif etype == "done":
            done = True
            return True
        return False

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            pending_data = []

            def _dispatch():
                nonlocal pending_data, error_msg
                if not pending_data:
                    return False
                joined = "\n".join(pending_data)
                pending_data = []
                try:
                    evt = json.loads(joined)
                except ValueError as exc:
                    error_msg = f"SSE 事件 JSON 解析失败: {exc}"
                    return True
                return _handle_event(evt)

            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    if _dispatch():
                        break
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    value = line[5:]
                    if value.startswith(" "):
                        value = value[1:]
                    pending_data.append(value)
                    continue
                # 其他 SSE 字段（event:/id:/retry:）忽略
            else:
                # EOF：若最后一个事件没有空行收尾，也尝试派发
                _dispatch()
    except urllib.error.HTTPError as e:
        raw, err_body = _http_error_text(e)
        if e.code == 401:
            code = ""
            detail = ""
            if isinstance(err_body, dict):
                code = str(err_body.get("code") or "")
                detail = str(err_body.get("error") or "")
            if not detail:
                detail = raw.strip()[:200]
            hint = "访问验证码校验失败"
            if code == "access_code_required":
                hint = "需要访问验证码（未配置 token）"
            elif code == "access_code_invalid":
                hint = "访问验证码错误"
            error_msg = f"HTTP 401 {hint}" + (f" ({code})" if code else "") + (f": {detail}" if detail else "")
        else:
            detail = ""
            if isinstance(err_body, dict):
                detail = str(err_body.get("error") or err_body.get("code") or "")
            if not detail:
                detail = raw.strip()[:200]
            error_msg = f"请求失败: HTTP {e.code}" + (f": {detail}" if detail else "")
    except TimeoutError:
        error_msg = f"请求超时（>{timeout}s）"
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, TimeoutError):
            error_msg = f"请求超时（>{timeout}s）"
        else:
            error_msg = f"网络异常: {reason}"
    except OSError as e:
        error_msg = f"网络异常: {e}"
    except Exception as e:  # 兜底：任何异常都转成同形结果
        error_msg = f"请求异常: {e}"

    if error_msg is None and not done:
        error_msg = "连接中断：流在收到 done 之前结束"

    if usage_seen is not None:
        _apply_usage(r, usage_seen)

    r["ok"] = error_msg is None and done
    r["session"] = session_id or session_fallback or ""
    r["content"] = "".join(contents)
    r["tool_calls"] = tool_calls
    r["tool_rounds"] = tool_rounds
    r["error"] = error_msg
    return r


def run(arguments):
    """skill 入口：arguments -> ok(jdict) / error(msg, code="invalid_argument")。"""
    a = arguments if isinstance(arguments, dict) else {}

    raw_question = _first_present(a, QUESTION_ALIASES)
    if not isinstance(raw_question, str) or not raw_question.strip():
        return error(
            "缺少 question（问题文本，必填，需为非空字符串）；用法: "
            'shell_llm {"question":"你的问题","session":"可选会话id","new":false,"model":"可选模型"}',
            code="invalid_argument",
        )
    question = raw_question.strip()

    raw_session = _first_present(a, SESSION_ALIASES)
    session = str(raw_session).strip() if raw_session is not None else ""

    raw_new = _first_present(a, NEW_ALIASES)
    new_flag = _to_bool(raw_new) if raw_new is not None else False

    if new_flag and session:
        return error("new 与 session 只能二选一", code="invalid_argument")

    model = ""
    raw_model = a.get("model")
    if raw_model is not None and str(raw_model).strip():
        model = str(raw_model).strip()

    timeout = _to_timeout(a.get("timeout"))
    if timeout is None:
        return error(
            f"arguments.timeout 必须是正数（秒），收到 {a.get('timeout')!r}",
            code="invalid_argument",
        )

    payload = {"question": question}
    if session:
        payload["args"] = ["-s", session]
    if new_flag:
        payload["new"] = True
    if model:
        payload["model"] = model

    cfg = _cfg()
    t0 = time.monotonic()
    try:
        r = _call_llm(cfg["url"], cfg["token"], payload, timeout, session)
    except Exception as e:
        r = _new_result()
        r["session"] = session
        r["error"] = f"请求异常: {e}"
    r.pop("_usage", None)
    r["elapsed_ms"] = int((time.monotonic() - t0) * 1000.0)
    return ok(r)
