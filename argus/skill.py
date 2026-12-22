# skill: argus
# description: 本机 Argus 只读查询（Windows + Argus）：实时总览/进程/服务/启动项，历史指标序列/高负载事件/时刻快照
# status: enable
# usage:
#   arguments.action = overview | processes | process | services | startup | metrics | series | events | moment | history_processes
#     overview 当前总览; processes 进程排行(sort_by=cpu|memory|disk|network|gpu, limit, name_contains, by_name)
#     process 单进程(pid); services 服务(state=running|stopped|all, name_contains, limit); startup 启动项
#     metrics 历史指标 key/单位(from, to); series 历史序列(keys<=8|adapter, from, to, points<=200); events 高负载事件(from, to, limit)
#     moment 某时刻快照(at, limit); history_processes 时段进程排行(sort_by=cpu|cpuPeak|memory|disk|network|gpu, from, to, limit)
#   时间用 ISO 8601 或 "now"；仅安装了 Argus 的 Windows 本机可用，环境变量 ARGUS_EXE 可覆盖 exe 路径
#   示例: {"action": "overview"}  {"action": "processes", "sort_by": "memory", "limit": 10}  {"action": "series", "keys": ["cpu"], "points": 30}
"""Argus（Windows 任务管理器）只读查询技能。

实现方式：拉起 `argus.exe --mcp` 子进程，走标准输入输出的 MCP JSON-RPC
（initialize -> notifications/initialized -> tools/call），单次调用结束即收回子进程；
不起 GUI、不占端口、不写文件。仅适用于安装了 Argus 的 Windows 本机（默认路径
`C:\\Program Files\\Argus\\argus.exe`，可用环境变量 ARGUS_EXE 覆盖）。

输出在 Argus 原始 JSON 上做了精简：去掉 null/空值、零值资源项、重复字段和低信息字段
（哈希设备明细、界面属性等），保留字段名与单位；参数 snake_case -> Argus 的 camelCase。

精简约定（各 action 一致）：
- 递归去 null / 空串 / 空列表 / 空字典；0 与 False 保留
- 资源读数里的零值项不输出（如 diskReadKiBps=0、gpuPercent=0）
- 布尔标记（elevated / ownsWindow / sharedProcess 等）只在为 true 时列出
- metrics 输出 {first, last, devices:{设备前缀: 名称}, groups:{分组:[{key,unit}]}}，
  设备名只出现一次，指标 key 原样可传给 series
- series 用 adapter 时，series 下键名简化为 receive / send
- moment 的 system 只留聚合值，丢弃无法对应设备的 disk.<hash>.* / gpu.<hash>.* / nic.<hash>.*
"""
import json
import os
import subprocess
import threading

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

_DEFAULT_EXE = r"C:\Program Files\Argus\argus.exe"
_TIMEOUT = 20
_PROTOCOL = "2025-06-18"
_CLIENT = {"name": "shell-skills-argus", "version": "1.0.0"}

# action -> (Argus MCP 工具名, {技能参数: 工具参数})
_ACTIONS = {
    "overview": ("get_overview", {}),
    "processes": ("list_processes", {
        "sort_by": "sortBy", "limit": "limit",
        "name_contains": "nameContains", "by_name": "byName",
    }),
    "process": ("get_process", {"pid": "pid"}),
    "services": ("list_services", {
        "state": "state", "name_contains": "nameContains", "limit": "limit",
    }),
    "startup": ("list_startup_items", {}),
    "metrics": ("list_history_metrics", {"from": "from", "to": "to"}),
    "series": ("get_history_series", {
        "keys": "keys", "adapter": "adapter",
        "from": "from", "to": "to", "points": "points",
    }),
    "events": ("find_history_events", {"from": "from", "to": "to", "limit": "limit"}),
    "moment": ("get_history_moment", {"at": "at", "limit": "limit"}),
    "history_processes": ("get_history_processes", {
        "sort_by": "sortBy", "from": "from", "to": "to", "limit": "limit",
    }),
}

_SORT_CURRENT = ("cpu", "memory", "disk", "network", "gpu")
_SORT_HISTORY = ("cpu", "cpuPeak", "memory", "disk", "network", "gpu")
_SERVICE_STATES = ("running", "stopped", "all")
_ACTIONS_LIST = " / ".join(_ACTIONS)


class _ArgError(ValueError):
    """参数不合法（转成 invalid_argument 信封）。"""


# ---------- 参数整理（snake_case -> Argus 字段） ----------

def _as_int(value, name, minimum=0):
    if isinstance(value, bool):
        raise _ArgError("%s 必须是整数" % name)
    try:
        num = int(str(value).strip())
    except (TypeError, ValueError):
        raise _ArgError("%s 必须是整数，收到 %r" % (name, value))
    if num < minimum:
        raise _ArgError("%s 不能小于 %d" % (name, minimum))
    return num


def _as_bool(value, name):
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "y", "on"):
        return True
    if text in ("false", "0", "no", "n", "off"):
        return False
    raise _ArgError("%s 必须是 true/false" % name)


def _as_enum(value, name, allowed):
    text = str(value).strip()
    if text not in allowed:
        raise _ArgError("%s 只能是 %s，收到 %r" % (name, " | ".join(allowed), value))
    return text


def _as_keys(value):
    if isinstance(value, str):
        keys = [k.strip() for k in value.split(",") if k.strip()]
    elif isinstance(value, (list, tuple)):
        keys = [str(k).strip() for k in value if str(k).strip()]
    else:
        raise _ArgError("keys 必须是字符串数组或逗号分隔字符串")
    if not keys:
        raise _ArgError("keys 不能为空")
    if len(keys) > 8:
        raise _ArgError("keys 最多 8 个，收到 %d 个" % len(keys))
    return keys


def _build_args(action, a):
    tool, mapping = _ACTIONS[action]
    extras = [k for k in a if k not in mapping and k != "action" and not str(k).startswith("_")]
    if extras:
        raise _ArgError("action=%s 不支持参数: %s" % (action, ", ".join(sorted(extras))))

    args = {}
    for key, field in mapping.items():
        value = a.get(key)
        if value is None or value == "":
            continue
        if key == "sort_by":
            allowed = _SORT_HISTORY if action == "history_processes" else _SORT_CURRENT
            args[field] = _as_enum(value, key, allowed)
        elif key == "state":
            args[field] = _as_enum(value, key, _SERVICE_STATES)
        elif key == "limit":
            args[field] = _as_int(value, key, 1)
        elif key == "pid":
            args[field] = _as_int(value, key, 0)
        elif key == "points":
            args[field] = _as_int(value, key, 1)
        elif key == "by_name":
            args[field] = _as_bool(value, key)
        elif key in ("from", "to", "at", "adapter", "name_contains"):
            args[field] = str(value).strip()
        elif key == "keys":
            args[field] = _as_keys(value)
        else:
            args[field] = value

    if action == "process" and "pid" not in args:
        raise _ArgError("action=process 需要 pid")
    if action == "moment" and "at" not in args:
        raise _ArgError("action=moment 需要 at（ISO 8601 或 now）")
    if action == "series":
        if "keys" in args and "adapter" in args:
            raise _ArgError("action=series 的 keys 与 adapter 只能给一个")
        if "keys" not in args and "adapter" not in args:
            raise _ArgError("action=series 需要 keys（最多 8 个）或 adapter")
    return tool, args


# ---------- MCP stdio 调用 ----------

def _exe_path():
    return os.environ.get("ARGUS_EXE") or _DEFAULT_EXE


def _rpc_call(exe, tool, tool_args, timeout=_TIMEOUT):
    """起 argus.exe --mcp 调一个工具，返回 (data, err, code)。"""
    try:
        proc = subprocess.Popen(
            [exe, "--mcp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
    except OSError as exc:
        return None, "启动 Argus 失败（%s）: %s" % (exe, exc), "argus_exec_failed"

    killed = []

    def _on_timeout():
        killed.append(True)
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()
    try:
        def send(obj):
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def recv(want_id):
            while True:
                line = proc.stdout.readline()
                if not line:
                    return None
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == want_id:
                    return msg

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": _PROTOCOL, "capabilities": {}, "clientInfo": _CLIENT}})
        init = recv(1)
        if killed:
            return None, "Argus 初始化超时（%ds）" % timeout, "timeout"
        if not init:
            return None, "Argus 初始化无响应", "argus_no_response"
        if "error" in init:
            return None, "Argus 初始化失败: %s" % (init["error"].get("message") or init["error"]), "argus_error"

        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": tool, "arguments": tool_args}})
        resp = recv(2)
        if killed:
            return None, "Argus 调用超时（%ds），工具 %s" % (timeout, tool), "timeout"
        if not resp:
            return None, "Argus 无响应，工具 %s" % tool, "argus_no_response"
        if "error" in resp:
            err = resp["error"]
            return None, "Argus 返回错误: %s" % (err.get("message") if isinstance(err, dict) else err), "argus_error"

        result = resp.get("result") or {}
        texts = [c.get("text", "") for c in (result.get("content") or [])
                 if isinstance(c, dict) and c.get("type") == "text"]
        text = "\n".join(t for t in texts if t)
        if result.get("isError"):
            return None, text or "Argus 工具 %s 调用失败" % tool, "argus_error"
        try:
            return json.loads(text), None, None
        except ValueError:
            return text, None, None
    finally:
        timer.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass


# ---------- 输出精简（Argus JSON -> LLM 友好 JSON） ----------

def _compact(obj):
    """递归去掉 None / 空串 / 空列表 / 空字典；0 与 False 保留。"""
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            value = _compact(value)
            if value is None or value == "" or value == [] or value == {}:
                continue
            out[key] = value
        return out
    if isinstance(obj, list):
        return [_compact(x) for x in obj]
    return obj


def _shape_overview(d):
    disks = []
    for disk in d.get("disks") or []:
        item = dict(disk)
        item.pop("index", None)  # 内部序号，对判断无用
        disks.append(item)
    return _compact({
        "sampledAt": d.get("sampledAt"),
        "sampleAgeSeconds": d.get("sampleAgeSeconds"),
        "uptimeHours": d.get("uptimeHours"),
        "cpu": d.get("cpu"),
        "memory": d.get("memory"),
        "disks": disks,
        "network": d.get("networkAdapters"),
        "gpus": d.get("gpus"),
        "batteries": d.get("batteries"),
        "processes": d.get("processes"),
        "suspectedLeaks": d.get("suspectedLeaks"),
        "history": d.get("history"),
    })


_PROC_EXTRAS = ("diskReadKiBps", "diskWriteKiBps", "networkKiBps", "gpuPercent", "gpuMemoryMiB")


def _proc_row(p):
    row = {
        "pid": p.get("pid"), "name": p.get("name"), "startedAt": p.get("startedAt"),
        "cpuPercent": p.get("cpuPercent"), "memoryMiB": p.get("memoryMiB"),
    }
    for key in _PROC_EXTRAS:  # 零值资源项不输出，减少噪声
        if p.get(key):
            row[key] = p[key]
    return row


def _program_row(p):
    row = {
        "name": p.get("name"), "processes": p.get("processes"),
        "cpuPercent": p.get("cpuPercent"), "memoryMiB": p.get("memoryMiB"),
    }
    for key in _PROC_EXTRAS:
        if p.get(key):
            row[key] = p[key]
    return row


def _shape_processes(d):
    out = {"sampledAt": d.get("sampledAt"), "sortedBy": d.get("sortedBy"), "matched": d.get("matched")}
    if "programs" in d:  # by_name=true
        out["groups"] = d.get("groups")
        out["programs"] = [_program_row(p) for p in d.get("programs") or []]
    else:
        out["processes"] = [_proc_row(p) for p in d.get("processes") or []]
    return _compact(out)


_PROCESS_TEXT = ("description", "company", "version", "path", "architecture", "signature", "signer", "session")
_PROCESS_EXTRA = ("privateMemoryMiB", "ioReadKiBps", "ioWriteKiBps",
                  "diskReadKiBps", "diskWriteKiBps", "networkReceiveKiBps", "networkSendKiBps",
                  "gpuPercent", "gpuEngine", "gpuDedicatedMiB", "gpuSharedMiB")


def _shape_process(d):
    row = {"pid": d.get("pid"), "name": d.get("name"), "startedAt": d.get("startedAt")}
    for key in _PROCESS_TEXT:
        if d.get(key):
            row[key] = d[key]
    row["parent"] = d.get("parent")
    row["children"] = d.get("children")
    row["windows"] = d.get("windows")
    for key in ("elevated", "ownsWindow", "windowsComponent", "suspended", "efficiencyMode"):  # 仅 true 时列出
        if d.get(key):
            row[key] = True
    row["cpuPercent"] = d.get("cpuPercent")
    row["cpuTimeSeconds"] = d.get("cpuTimeSeconds")
    row["workingSetMiB"] = d.get("workingSetMiB")
    for key in _PROCESS_EXTRA:
        if d.get(key):
            row[key] = d[key]
    if d.get("suspectedLeak"):
        row["suspectedLeak"] = d["suspectedLeak"]
    row["threads"] = d.get("threads")
    row["handles"] = d.get("handles")
    return _compact(row)


def _service_row(s):
    row = {"name": s.get("name")}
    if s.get("displayName") and s.get("displayName") != s.get("name"):
        row["displayName"] = s["displayName"]
    row["state"] = s.get("state")
    row["startType"] = s.get("startType")
    row["pid"] = s.get("pid")
    if s.get("sharedProcess"):
        row["sharedProcess"] = True
    return row


def _shape_services(d):
    return _compact({
        "total": d.get("total"), "running": d.get("running"), "matched": d.get("matched"),
        "services": [_service_row(s) for s in d.get("services") or []],
    })


def _startup_row(it):
    row = {"name": it.get("name"), "enabled": bool(it.get("enabled")), "location": it.get("location")}
    for key in ("publisher", "program"):
        if it.get(key):
            row[key] = it[key]
    if it.get("triggers"):
        row["triggers"] = it["triggers"]
    if it.get("programExists") is False:
        row["programExists"] = False  # 失效启动项要显式保留
    return row


def _shape_startup(d):
    return _compact({"items": [_startup_row(it) for it in d.get("items") or []]})


def _shape_metrics(d):
    metrics = d.get("metrics") or []
    firsts = {m.get("first") for m in metrics if m.get("first")}
    lasts = {m.get("last") for m in metrics if m.get("last")}
    out = {}
    if len(firsts) == 1:  # 各指标区间一致时提升到顶层，避免重复 59 次
        out["first"] = firsts.pop()
    if len(lasts) == 1:
        out["last"] = lasts.pop()
    devices, groups = {}, {}
    for m in metrics:
        key = m.get("key")
        if m.get("device") and m.get("label"):
            devices[key.rsplit(".", 1)[0]] = m["label"]  # 设备名映射一次，不在每个指标里重复
        item = {"key": key, "unit": m.get("unit")}
        if "first" not in out and m.get("first"):
            item["first"] = m["first"]
        if "last" not in out and m.get("last"):
            item["last"] = m["last"]
        groups.setdefault(m.get("group") or "other", []).append(_compact(item))
    if devices:
        out["devices"] = devices
    out["groups"] = groups
    return out


def _shape_series(d):
    out = {"bucketSeconds": d.get("bucketSeconds"), "at": d.get("at")}
    series = d.get("series") or {}
    if d.get("adapter"):
        out["adapter"] = d["adapter"]
        renamed = {}
        for key, value in series.items():  # nic.<hash>.receive -> receive
            tail = key.rsplit(".", 1)[-1]
            renamed[tail if tail in ("receive", "send") else key] = value
        out["series"] = renamed
    else:
        out["series"] = series
    if d.get("gaps"):
        out["gaps"] = d["gaps"]
    if d.get("notRecorded"):
        out["notRecorded"] = d["notRecorded"]
    return _compact(out)


def _shape_events(d):
    # 事件字段结构随类型不同，只做通用去空
    return _compact({
        "found": d.get("found"),
        "truncated": bool(d.get("truncated")),
        "events": d.get("events") or [],
    })


_MOMENT_SYSTEM = (
    "cpu", "cpuKernel", "cpuPeak", "cpuClock", "cpuPower", "cpuTemp", "cpuVoltage",
    "memUsed", "memTotal", "memCached", "memCompressed", "commitUsed", "commitLimit",
    "gpu", "diskRead", "diskWrite", "netReceive", "netSend",
    "processes", "threads", "handles", "pagedPool", "nonpagedPool",
    "battery", "batteryRate", "batteryTemp", "batteryVoltage",
)


def _shape_moment(d):
    sysd = d.get("system") or {}
    # system 里的 disk.<hash>.* / gpu.<hash>.* / nic.<hash>.* 无法对应设备名，只留聚合值
    system = {key: sysd[key] for key in _MOMENT_SYSTEM if sysd.get(key) is not None}
    procs = []
    for p in d.get("processes") or []:
        row = {"pid": p.get("pid"), "name": p.get("name"),
               "cpuPercent": p.get("cpuPercent"), "memoryMiB": p.get("memoryMiB")}
        for key in ("gpuPercent", "diskReadKiBps", "diskWriteKiBps", "networkKiBps"):
            if p.get(key):
                row[key] = p[key]
        procs.append(row)
    return _compact({
        "at": d.get("at"),
        "spanSeconds": d.get("spanSeconds"),
        "system": system,
        "processes": procs,
        "programCount": d.get("programCount"),
        "mostProcesses": d.get("mostProcesses"),
    })


def _hist_row(p):
    row = {
        "name": p.get("name"), "pid": p.get("pid"), "startedAt": p.get("startedAt"),
        "lastSeen": p.get("lastSeen"),
        "cpuAveragePercent": p.get("cpuAveragePercent"), "cpuPeakPercent": p.get("cpuPeakPercent"),
        "memoryPeakMiB": p.get("memoryPeakMiB"),
    }
    for key in ("diskReadMiB", "diskWriteMiB", "networkMiB", "gpuAveragePercent", "gpuMemoryPeakMiB"):
        if p.get(key):
            row[key] = p[key]
    return row


def _shape_history_processes(d):
    return _compact({
        "recordedSeconds": d.get("recordedSeconds"),
        "sortedBy": d.get("sortedBy"),
        "listed": d.get("listed"),
        "note": "cpu/gpu 为区间均值，disk/network 为区间总量，memory 为峰值",
        "processes": [_hist_row(p) for p in d.get("processes") or []],
    })


_SHAPERS = {
    "overview": _shape_overview,
    "processes": _shape_processes,
    "process": _shape_process,
    "services": _shape_services,
    "startup": _shape_startup,
    "metrics": _shape_metrics,
    "series": _shape_series,
    "events": _shape_events,
    "moment": _shape_moment,
    "history_processes": _shape_history_processes,
}


def _shape(action, data):
    if not isinstance(data, dict):
        return data
    shaper = _SHAPERS.get(action)
    return shaper(data) if shaper else _compact(data)


# ---------- 入口 ----------

def run(arguments):
    a = arguments if isinstance(arguments, dict) else {}
    action = str(a.get("action") or "overview").strip().lower()
    if action not in _ACTIONS:
        return error("未知 action '%s'，可用: %s" % (action, _ACTIONS_LIST), code="unknown_action")

    exe = _exe_path()
    if os.name != "nt":
        return error("argus 只支持安装了 Argus 的 Windows 本机（当前系统 %s）" % os.name,
                     code="unsupported_platform")
    if not os.path.isfile(exe):
        return error("未找到 Argus（%s）；本技能仅适用于安装了 Argus 的 Windows 设备，"
                     "可用环境变量 ARGUS_EXE 指定 argus.exe 路径" % exe, code="argus_not_found")

    try:
        tool, tool_args = _build_args(action, a)
    except _ArgError as exc:
        return error(str(exc), code="invalid_argument")

    data, err, code = _rpc_call(exe, tool, tool_args)
    if err:
        return error(err, code=code or "argus_error")
    return ok(_shape(action, data))
