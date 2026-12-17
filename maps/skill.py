# skill: maps
# description: 地名转坐标/坐标转地址/附近 POI/路线距离与导航/时区/区域检索（OSM 免费数据）
# status: enable
# note: 纯标准库、无需 Key。Nominatim/Overpass 走不通时自动退到 Photon（同为 OSM 数据），首个查询约 10-30s、兜底 POI 半径≤5km；营业时间等社区数据可能过时。
# usage:
#   arguments.action = search | reverse | nearby | distance | directions | timezone | area | bbox
#     search     place=地名/地址（必填，如 "Eiffel Tower"）
#     reverse    lat, lon（必填）
#     nearby     lat+lon 或 near="地名"（二选一）；category=类别或类别数组（restaurant/cafe/hotel/cafe...）；
#                可选 radius(米,默认500)、limit(默认10)
#     distance   origin="起点", to="终点", mode=driving|walking|cycling（默认 driving）
#     directions origin="起点", to="终点", mode=driving|walking|cycling（默认 driving）
#     timezone   lat, lon（必填）
#     area       place=地名（必填），返回包围盒与面积
#     bbox       lat1, lon1, lat2, lon2, category=单个类别；可选 limit(默认20)
#   通用可选: timeout=秒（默认90）
#   返回: result.data 为上游 JSON（results/count/... 原样）；非 JSON 输出放在 result.text
#   示例: {"action": "search", "place": "Eiffel Tower"}
#   示例: {"action": "reverse", "lat": 48.8584, "lon": 2.2945}
#   示例: {"action": "nearby", "near": "Times Square", "category": ["cafe", "bar"], "limit": 3}
#   示例: {"action": "distance", "origin": "Paris", "to": "Lyon", "mode": "driving"}
#   示例: {"action": "bbox", "lat1": 40.75, "lon1": -74.00, "lat2": 40.77, "lon2": -73.98, "category": "restaurant", "limit": 5}
"""maps script-skill：OpenStreetMap / Overpass / OSRM / TimeAPI 的地图能力薄封装。

设计：
  * _maps_client.py（原 skill 的 CLI，纯标准库）原样复制到本目录，仅加了
    Nominatim/Overpass 不可达时的 Photon 兜底（同一份 OSM 数据）；
  * 本文件只做参数校验 -> 拼 argv -> subprocess 调用 -> JSON 解析成 result.data；
  * import 期零副作用（不联网、不起进程）；run() 内不打印任何进度；
  * 超时/网络/上游错误统一转成 error(code=...)。
"""
import json
import os
import subprocess
import sys

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_maps_client.py")
DEFAULT_TIMEOUT = 90
MODES = ("driving", "walking", "cycling")
ACTIONS = ("search", "reverse", "nearby", "distance", "directions", "timezone", "area", "bbox")


class BadRequest(Exception):
    """参数不合法：message 面向用户。"""


# ---------------------------------------------------------------- 参数工具

def _text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return str(value).strip()


def _num(value, label):
    """经纬度 -> 字符串（保持精度，同时拒绝 bool/非数字）。"""
    if isinstance(value, bool) or value is None or value == "":
        raise BadRequest(f"缺少或非法的 {label}（需要十进制度数，如 48.8584）")
    try:
        return repr(float(value))
    except (TypeError, ValueError):
        raise BadRequest(f"{label} 必须是数字，收到 {value!r}")


def _int(value, label, default, lo=1, hi=100000):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise BadRequest(f"{label} 必须是整数")
    try:
        out = int(float(value))
    except (TypeError, ValueError):
        raise BadRequest(f"{label} 必须是整数，收到 {value!r}")
    if out < lo or out > hi:
        raise BadRequest(f"{label} 必须在 {lo}..{hi} 之间，收到 {out}")
    return out


def _place(a, *keys):
    for key in keys:
        val = _text(a.get(key))
        if val:
            return val
    return ""


def _categories(value):
    """category 支持字符串或数组（也接受 categories 别名）。"""
    if value is None or value == "":
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    out = []
    for item in items:
        name = _text(item).lower()
        if name and name not in out:
            out.append(name)
    return out


# ---------------------------------------------------------------- 调用 CLI

def _call(argv, timeout):
    """执行 maps_client.py 子命令，返回 dict 数据或 text；失败抛 BadRequest。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    cmd = [sys.executable, SCRIPT] + argv
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=env,
            cwd=os.path.dirname(SCRIPT) or None,
        )
    except subprocess.TimeoutExpired:
        raise BadRequest(f"__timeout__上游请求超时（>{timeout}s），可调大 arguments.timeout 或稍后重试")
    except OSError as exc:
        raise BadRequest(f"__internal__无法执行 {SCRIPT}: {exc}")

    stdout = (proc.stdout or b"").decode("utf-8", "replace").strip()
    stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()

    payload = None
    if stdout:
        try:
            payload = json.loads(stdout)
        except ValueError:
            payload = None

    if isinstance(payload, dict):
        if payload.get("status") == "error" or (
            "error" in payload and "results" not in payload and "query" not in payload
        ):
            msg = _text(payload.get("error")) or "上游返回错误"
            raise BadRequest(_classify(msg))
        return payload, ""

    if proc.returncode != 0:
        detail = stderr or stdout or f"退出码 {proc.returncode}"
        raise BadRequest(_classify(detail))

    if not stdout:
        raise BadRequest("__empty_output__命令无输出")
    return None, stdout


def _classify(message):
    """把上游错误文本映射成稳定错误码前缀，供 run() 拆包。"""
    low = message.lower()
    if "unknown categor" in low:
        code = "bad_category"
    elif "http" in low and ("429" in low or "503" in low or "502" in low or "504" in low
                            or "400" in low or "404" in low):
        code = "http_error"
    elif "url error" in low or "request failed" in low or "mirrors failed" in low \
            or "connection" in low or "timed out" in low or "timeout" in low:
        code = "network_error"
    elif "json parse" in low:
        code = "bad_response"
    elif "no result" in low or "not found" in low or "could not geocode" in low \
            or "no match" in low:
        code = "not_found"
    else:
        code = "upstream_error"
    return f"__{code}__{message}"


def _split(exc):
    """拆出 '__code__消息' 形式的错误。"""
    text = str(exc)
    if text.startswith("__"):
        code, _, msg = text[2:].partition("__")
        if code and msg:
            return msg, code
    return text, "bad_request"


# ---------------------------------------------------------------- 各 action

def _argv(action, a):
    if action == "search":
        place = _place(a, "place", "query", "q", "name")
        if not place:
            raise BadRequest("search 需要 arguments.place（地名或地址）")
        return ["search", place]

    if action in ("reverse", "timezone"):
        return [action, _num(a.get("lat"), "arguments.lat"), _num(a.get("lon"), "arguments.lon")]

    if action == "nearby":
        near = _place(a, "near", "place", "address")
        lat, lon = a.get("lat"), a.get("lon")
        argv = ["nearby"]
        if near:
            argv += ["--near", near]
        elif lat is not None and lon is not None:
            argv += [_num(lat, "arguments.lat"), _num(lon, "arguments.lon")]
        else:
            raise BadRequest("nearby 需要 lat+lon 或 arguments.near（地名）")
        cats = _categories(a.get("category", a.get("categories")))
        if not cats:
            raise BadRequest("nearby 需要 arguments.category（如 cafe / restaurant / hotel）")
        for cat in cats:
            argv += ["--category", cat]
        argv += [
            "--radius", str(_int(a.get("radius"), "arguments.radius", 500, 1, 50000)),
            "--limit", str(_int(a.get("limit"), "arguments.limit", 10, 1, 100)),
        ]
        return argv

    if action in ("distance", "directions"):
        origin = _place(a, "origin", "from", "start")
        dest = _place(a, "to", "destination", "dest")
        if not origin:
            raise BadRequest(f"{action} 需要 arguments.origin（起点）")
        if not dest:
            raise BadRequest(f"{action} 需要 arguments.to（终点）")
        mode = _text(a.get("mode")).lower() or "driving"
        if mode not in MODES:
            raise BadRequest(f"arguments.mode 只能是 {' / '.join(MODES)}，收到 '{mode}'")
        return [action, origin, "--to", dest, "--mode", mode]

    if action == "area":
        place = _place(a, "place", "name", "query")
        if not place:
            raise BadRequest("area 需要 arguments.place（地名）")
        return ["area", place]

    if action == "bbox":
        argv = [
            "bbox",
            _num(a.get("lat1"), "arguments.lat1"),
            _num(a.get("lon1"), "arguments.lon1"),
            _num(a.get("lat2"), "arguments.lat2"),
            _num(a.get("lon2"), "arguments.lon2"),
        ]
        cats = _categories(a.get("category", a.get("categories")))
        if not cats:
            raise BadRequest("bbox 需要 arguments.category（单个类别，如 restaurant）")
        if len(cats) > 1:
            raise BadRequest("bbox 只支持单个 category，多类别请分别调用或改用 nearby")
        argv += [cats[0], "--limit", str(_int(a.get("limit"), "arguments.limit", 20, 1, 200))]
        return argv

    raise BadRequest(f"未知 action '{action}'，可用: {', '.join(ACTIONS)}")


def run(arguments):
    """skill 入口：arguments -> ok({"action","data"}) / ok({"action","text"}) / error(...)。"""
    a = arguments if isinstance(arguments, dict) else {}

    action = _text(a.get("action") or a.get("command")).lower()
    if not action:
        return error(f"缺少 arguments.action，可用: {', '.join(ACTIONS)}", code="bad_request")
    if action not in ACTIONS:
        return error(f"未知 action '{action}'，可用: {', '.join(ACTIONS)}", code="bad_request")

    timeout = _int(a.get("timeout"), "arguments.timeout", DEFAULT_TIMEOUT, 5, 600)

    try:
        argv = _argv(action, a)
        data, text = _call(argv, timeout)
    except BadRequest as exc:
        msg, code = _split(exc)
        return error(msg, code=code)

    if data is not None:
        return ok({"action": action, "data": data})
    return ok({"action": action, "text": text})
