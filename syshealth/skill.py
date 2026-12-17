# skill: syshealth
# description: 多主机系统健康巡检：并行采集 CPU/内存/磁盘/端口/服务（只读）
# status: enable
# note: 目标机需 Linux + bash + ssh；Windows 客户端本地采集需 bash（Git Bash），仅有 ssh 时仍可查远端；只读采集，ssh 失败只记录不抛错。
# usage:
#   arguments.action = check | inventory | list_hosts（默认 check）
#   check      并行跑 health.sh：负载/内存/磁盘/端口/进程/温度/failed units/docker/dmesg
#   inventory  并行跑 service-inventory.sh：running/enabled/自建单元/failed/定时任务/监听面
#   list_hosts 只解析 ~/.ssh/config 的 Host 别名（排除通配与 github.com 等跳板）
#   hosts       可选，字符串数组或逗号分隔；为空则用 ~/.ssh/config 别名
#   parallel    可选，true（默认）并行；false 串行
#   timeout     可选，单机超时秒数，默认 15
#   max_output  可选，单机输出上限字符数，默认 40000
#   workers     可选，并发线程数，默认 8
#   本机始终以 "localhost" 一起采集
#   示例: {"action": "check"}
#         {"action": "check", "hosts": ["nuc5", "aliyun"], "timeout": 20}
#         {"action": "inventory", "hosts": ["nuc5"], "parallel": false}
#         {"action": "list_hosts"}
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

_SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
_LOCAL_ALIASES = ("localhost", "local", "本机", "127.0.0.1")
# ~/.ssh/config 里不是巡检目标的名字（跳板/代码托管）
_SKIP_HOSTS = {
    "github.com", "gitlab.com", "bitbucket.org", "gitee.com",
    "ssh.github.com", "gitlab", "github",
}
_SSH_OPTS = ["-o", "ConnectTimeout=5", "-o", "BatchMode=yes"]
_DEFAULT_TIMEOUT = 15
_DEFAULT_MAX_OUTPUT = 40000
_DEFAULT_WORKERS = 8


# ---------- 素材脚本 ----------

def _read_script(name):
    """读技能目录里的采集脚本；失败返回 (None, 原因)。import 期不读文件。"""
    path = os.path.join(_SKILL_DIR, name)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read(), None
    except OSError as exc:
        return None, f"缺少采集脚本 {path}: {exc}"


# ---------- ~/.ssh/config 解析 ----------

def _ssh_config_path():
    return os.path.expanduser(os.path.join("~", ".ssh", "config"))


def _parse_ssh_hosts():
    """解析 Host 别名。返回 (aliases, skipped, config_path)。

    只认行首 Host 行，跳过含通配符/取反的条目（*?![）、重复项与跳板/托管名。
    """
    path = _ssh_config_path()
    aliases, skipped = [], []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return aliases, skipped, path

    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if parts[0].lower() != "host" or len(parts) < 2:
            continue
        for name in parts[1:]:
            if any(ch in name for ch in "*?![") or name.startswith("!"):
                if name not in skipped:
                    skipped.append(name)
                continue
            if name.lower() in _SKIP_HOSTS:
                if name not in skipped:
                    skipped.append(name)
                continue
            if name not in aliases:
                aliases.append(name)
    return aliases, skipped, path


# ---------- 参数整理 ----------

def _as_bool(value, default):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off"):
        return False
    return default


def _as_int(value, default, minimum=1):
    if value is None or value == "":
        return default
    try:
        num = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    return num if num >= minimum else default


def _normalize_hosts(value):
    """接受 list/tuple/逗号或空白分隔字符串，去空去重保序。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = [str(v) for v in value]
    else:
        items = str(value).replace(",", " ").split()
    out = []
    for item in items:
        name = item.strip()
        if name and name not in out:
            out.append(name)
    return out


def _targets(a, include_local_always):
    """确定本次要采集的目标列表，localhost 置顶。"""
    hosts = _normalize_hosts(a.get("hosts"))
    source = "argument"
    if not hosts:
        hosts, _skipped, _path = _parse_ssh_hosts()
        source = "ssh_config"
    include_local = True if include_local_always else _as_bool(a.get("include_local"), True)
    targets = []
    if include_local:
        targets.append("localhost")
    for host in hosts:
        if host in _LOCAL_ALIASES:
            continue
        if host.startswith("-"):  # 避免被 ssh 当成选项
            continue
        if host not in targets:
            targets.append(host)
    return targets, source


# ---------- 单机采集 ----------

def _truncate(text, limit):
    if text is None:
        return ""
    if limit and len(text) > limit:
        return text[:limit] + f"\n[已截断：原 {len(text)} 字符，上限 {limit}]"
    return text


def _short_reason(exit_code, stderr, timed_out, timeout):
    if timed_out:
        return f"超时（>{timeout}s）"
    tail = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    if tail:
        return f"退出码 {exit_code}：" + tail[-1][:300]
    return f"退出码 {exit_code}，无 stderr 输出"


def _collect_one(host, script_text, timeout, max_output):
    """跑一台机，永不抛异常；失败写进返回字段。"""
    started = time.time()
    is_local = host in _LOCAL_ALIASES
    if is_local:
        cmd = ["bash", "-s"]
    else:
        cmd = ["ssh"] + _SSH_OPTS + [host, "bash -s"]

    record = {
        "host": "localhost" if is_local else host,
        "ok": False,
        "source": "local" if is_local else "ssh",
        "output": "",
        "exit_code": None,
        "stderr": "",
        "error": None,
        "duration_s": 0.0,
    }

    try:
        proc = subprocess.run(
            cmd,
            input=script_text.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError:
        record["error"] = "找不到 bash 可执行文件（客户端需 Linux/macOS 或安装 bash）"
        record["duration_s"] = round(time.time() - started, 2)
        return record
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"").decode("utf-8", "replace") if exc.stdout else ""
        record["output"] = _truncate(out, max_output)
        record["error"] = _short_reason(None, "", True, timeout)
        record["duration_s"] = round(time.time() - started, 2)
        return record
    except OSError as exc:
        record["error"] = f"执行失败: {exc}"
        record["duration_s"] = round(time.time() - started, 2)
        return record

    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    record["exit_code"] = proc.returncode
    record["output"] = _truncate(out, max_output)
    record["stderr"] = _truncate(err, 2000)
    record["ok"] = proc.returncode == 0 and bool(out.strip())
    if not record["ok"]:
        record["error"] = _short_reason(proc.returncode, err, False, timeout)
    record["duration_s"] = round(time.time() - started, 2)
    return record


def _run_all(targets, script_text, parallel, timeout, max_output, workers):
    if not targets:
        return []
    if parallel and len(targets) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as pool:
            return list(pool.map(lambda h: _collect_one(h, script_text, timeout, max_output), targets))
    return [_collect_one(h, script_text, timeout, max_output) for h in targets]


def _summarize(records, elapsed, action, source):
    ok_count = sum(1 for r in records if r["ok"])
    return {
        "action": action,
        "hosts": records,
        "summary": {
            "total": len(records),
            "ok": ok_count,
            "failed": len(records) - ok_count,
            "source": source,
            "elapsed_s": round(elapsed, 2),
        },
    }


# ---------- actions ----------

def _act_check(a):
    script_text, err = _read_script("_health.sh")
    if err:
        return error(err, code="missing_script")
    targets, source = _targets(a, include_local_always=True)
    timeout = _as_int(a.get("timeout"), _DEFAULT_TIMEOUT)
    max_output = _as_int(a.get("max_output"), _DEFAULT_MAX_OUTPUT)
    workers = _as_int(a.get("workers"), _DEFAULT_WORKERS)
    parallel = _as_bool(a.get("parallel"), True)
    started = time.time()
    records = _run_all(targets, script_text, parallel, timeout, max_output, workers)
    return ok(_summarize(records, time.time() - started, "check", source))


def _act_inventory(a):
    script_text, err = _read_script("_service-inventory.sh")
    if err:
        return error(err, code="missing_script")
    targets, source = _targets(a, include_local_always=False)
    timeout = _as_int(a.get("timeout"), _DEFAULT_TIMEOUT)
    max_output = _as_int(a.get("max_output"), _DEFAULT_MAX_OUTPUT)
    workers = _as_int(a.get("workers"), _DEFAULT_WORKERS)
    parallel = _as_bool(a.get("parallel"), True)
    started = time.time()
    records = _run_all(targets, script_text, parallel, timeout, max_output, workers)
    return ok(_summarize(records, time.time() - started, "inventory", source))


def _act_list_hosts(a):
    aliases, skipped, path = _parse_ssh_hosts()
    return ok({
        "hosts": aliases,
        "count": len(aliases),
        "skipped": skipped,
        "ssh_config": path,
        "exists": os.path.exists(path),
    })


_ACTIONS = {
    "check": _act_check,
    "inventory": _act_inventory,
    "list_hosts": _act_list_hosts,
}


def run(arguments):
    a = arguments if isinstance(arguments, dict) else {}
    action = str(a.get("action") or "check").strip() or "check"
    fn = _ACTIONS.get(action)
    if not fn:
        return error(
            f"未知 action '{action}'，可用: {', '.join(_ACTIONS)}",
            code="unknown_action",
        )
    return fn(a)


if __name__ == "__main__":
    import json
    import sys

    arg_text = sys.argv[1] if len(sys.argv) > 1 else "{}"
    print(json.dumps(run(json.loads(arg_text)), ensure_ascii=False, indent=2))
