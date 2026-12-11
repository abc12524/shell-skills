#!/usr/bin/env python3
"""nohup_run 的后台执行器：独立进程里跑一条命令，把状态写回 job 目录。

由 `skill.py` 这样启动（脱离调用方会话 / 进程组）：

    python3 _worker.py <job_dir>

job 目录内容：

    meta.json     输入（skill.py 写）：id / command / cwd / env / timeout / name / shell
    status.json   输出（本进程原子替换）：state / pid / pgid / job / 起止时间 / exit_code
    output.log    命令的 stdout + stderr（直接写文件，不经过管道，无缓冲风险）
    worker.log    本进程自己的 stdout/stderr：启动失败或异常堆栈都落在这里

设计要点：
- 不导入技能包、不依赖 shell-tool，只用标准库（平台差异在 `_plat.py`）。
- Linux/macOS：子进程 `start_new_session=True`，`kill` 按进程组整棵树终止。
- Windows：子进程塞进命名 Job Object（KILL_ON_JOB_CLOSE），本进程一死子树连带回收，
  终止时 `TerminateJobObject` 一次杀光；建不出作业对象就退化 `taskkill /T /F`。
- 记录启动签名（Linux /proc starttime、Windows FILETIME、macOS ps lstart），供 `status`
  判定 pid 复用，避免把别人的进程当成任务。
- 收到 SIGTERM（`kill` 兜底路径）先杀子树，再落一个终态 status 后退出。
"""

import json
import os
import signal
import subprocess
import re
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _plat  # noqa: E402 —— 同目录平台层

STATE = {"job_dir": None, "status": {}, "done": False, "meta": {}}


# ------------------------------------------------------------------ 小工具 ---
def now():
    return time.time()


def iso(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def write_json(path, data):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save(**extra):
    st = STATE["status"]
    st.update(extra)
    write_json(os.path.join(STATE["job_dir"], "status.json"), st)


def finalize(state, exit_code=None, error=None, timed_out=False, note=None):
    """落终态（幂等：信号处理器与正常路径只会有一次生效）。"""
    if STATE["done"]:
        return
    STATE["done"] = True
    st = STATE["status"]
    end = now()
    started = st.get("started_at") or end
    st.update({
        "state": state,
        "ended_at": end,
        "ended_at_iso": iso(end),
        "duration_ms": int((end - started) * 1000),
        "exit_code": exit_code,
        "timed_out": bool(timed_out),
    })
    if error:
        st["error"] = error
    if note:
        st["note"] = note
    try:
        write_json(os.path.join(STATE["job_dir"], "status.json"), st)
    except OSError:
        pass
    emit_event()


def _dur(seconds):
    """秒 → 人类可读（与 skill.py 的 _dur 同款，两处格式必须一致）。"""
    try:
        sec = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "?"
    if sec < 60:
        return "%.1fs" % sec
    minutes, s = divmod(int(round(sec)), 60)
    if minutes < 60:
        return "%dm%02ds" % (minutes, s)
    hours, m = divmod(minutes, 60)
    return "%dh%02dm" % (hours, m)


def _tail(path, chars):
    """读日志尾部 chars 个字符。按字节 seek，不把整份日志读进内存（可能是 GB 级）。"""
    if chars <= 0:
        return ""
    try:
        size = os.path.getsize(path)
    except OSError:
        return ""
    if size <= 0:
        return ""
    keep = min(size, chars * 4)          # UTF-8 最多 4 字节/字符，留够余量
    try:
        with open(path, "rb") as f:
            if keep < size:
                f.seek(size - keep)
            raw = f.read()
    except OSError:
        return ""
    text = _plat.decode(raw)
    if keep < size:
        # 从字节中间切会砍掉半个字符，去掉首行残片
        nl = text.find("\n")
        if nl >= 0:
            text = text[nl + 1:]
    return text[-chars:]


DEFAULT_NOTIFY = "{state}（exit={exit_code}，耗时 {elapsed}）"


def render_message(meta, st, job_dir):
    """渲染「完成后注入给模型的那段话」。

    默认：状态 + 退出码 + 耗时 + 日志尾部。后台任务跑完，模型最需要的就是
    「成没成、错在哪」，而不是一条「已完成」的空话——那样它还得再调一次 log。

    LLM 可以在 run 时用 notify 传模板改写口径，占位符：
        {id} {name} {state} {exit_code} {elapsed} {log} {tail}
    模板里出现 {tail} 才读日志（避免白读一次）。不用 str.format：模板里出现
    字面花括号（比如让模型复述 JSON）会直接抛 KeyError，逐项替换更稳。
    """
    tpl = str(meta.get("notify") or "").strip()
    try:
        tail_chars = int(meta.get("notify_tail", 1500))
    except (TypeError, ValueError):
        tail_chars = 1500

    st = st or {}
    exit_code = st.get("exit_code")
    vals = {
        "id": st.get("id") or "",
        "name": str(meta.get("name") or ""),
        "state": str(st.get("state") or "?"),
        "exit_code": "" if exit_code is None else str(exit_code),
        "elapsed": _dur((st.get("duration_ms") or 0) / 1000.0),
        "log": os.path.join(job_dir, "output.log") if job_dir else "",
    }
    if st.get("timed_out"):
        vals["state"] += "（超时）"
    if st.get("error"):
        vals["state"] += "：" + str(st["error"]).replace("\n", " ")[:200]

    wants_tail = bool(tpl) and "{tail}" in tpl
    if not tpl:
        text = DEFAULT_NOTIFY
        for k, v in vals.items():
            text = text.replace("{%s}" % k, v)
        tail = _tail(os.path.join(job_dir, "output.log"), tail_chars) if job_dir else ""
        if tail.strip():
            text += "\n日志尾部：\n" + tail.strip()
        return text

    tail = _tail(os.path.join(job_dir, "output.log"), tail_chars) if wants_tail else ""
    vals["tail"] = tail.strip()
    out = tpl
    for k, v in vals.items():
        out = out.replace("{%s}" % k, v)
    return out


def emit_event():
    """落终态后往 inbox 追加一行事件，供 harness 下一轮注入给模型。

    通知是尽力而为：任何失败都吞掉，绝不能因为写不进去而把任务终态搞脏。
    没记 session（CLI / 别的 agent 直接调用）就静默跳过——没有收件人。
    """
    sid = str((STATE.get("meta") or {}).get("session") or "").strip()
    if not sid:
        return
    st = STATE["status"]
    job_dir = STATE["job_dir"] or ""
    home = os.environ.get("NOHUP_RUN_HOME") or os.path.join(os.path.expanduser("~"), ".nohup_run")
    inbox = os.path.join(home, "inbox")
    ev = {
        "v": 1,
        "id": st.get("id"),
        "name": (STATE.get("meta") or {}).get("name"),
        "state": st.get("state"),
        "exit_code": st.get("exit_code"),
        "elapsed": round((st.get("duration_ms") or 0) / 1000.0, 2),
        "timed_out": bool(st.get("timed_out")),
        "log": os.path.join(job_dir, "output.log") if job_dir else None,
        "ts": now(),
    }
    if st.get("error"):
        ev["error"] = str(st["error"])[:300]
    # 渲染好的注入文本。放 8k 上限：再长就不是「结果摘要」而是把日志倒进上下文了。
    try:
        msg = render_message(STATE.get("meta") or {}, st, job_dir)
    except Exception:
        msg = ""
    if msg:
        ev["message"] = msg[:8000]
    # session 可能带路径分隔符之类。转写规则必须与四个 harness 的读端**逐字节一致**
    # （notify.py / notify.c / notify.go 都是 ASCII 白名单）：写端宽一点、读端窄一点，
    # 文件就会「明明写进去了却读不出来」，是最难查的一类错。
    safe = re.sub(r"[^0-9A-Za-z_.-]", "_", sid)[:100] or "_default"
    try:
        os.makedirs(inbox, mode=0o700, exist_ok=True)
        line = (json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(os.path.join(inbox, safe + ".jsonl"),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)      # 单行 < PIPE_BUF，O_APPEND 下并发追加不会撕裂
        finally:
            os.close(fd)
    except OSError:
        pass


def on_signal(signum, _frame):
    _plat.term_tree(STATE["status"], hard=False)
    time.sleep(0.5)
    _plat.term_tree(STATE["status"], hard=True)
    finalize("killed", note="worker 收到信号 %d" % signum)
    os._exit(128 + signum)


# --------------------------------------------------------------------- 主流程 ---
def main(argv):
    if len(argv) < 2:
        sys.stderr.write("用法: python3 _worker.py <job_dir>\n")
        return 2

    job_dir = os.path.abspath(argv[1])
    STATE["job_dir"] = job_dir
    # Windows 上没有 SIGHUP / SIGKILL，逐个 hasattr 兜住
    for name, action in (
        ("SIGHUP", signal.SIG_IGN),
        ("SIGINT", signal.SIG_IGN),
        ("SIGTERM", on_signal),
    ):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, action)
            except (OSError, ValueError, RuntimeError):
                pass

    with open(os.path.join(job_dir, "meta.json"), encoding="utf-8") as f:
        meta = json.load(f)

    STATE["meta"] = meta
    job_id = str(meta.get("id") or os.path.basename(job_dir))
    started = now()
    STATE["status"] = {
        "id": meta.get("id"),
        "state": "running",
        "pid": os.getpid(),
        "pid_start": _plat.start_sig(os.getpid()),
        "started_at": started,
        "started_at_iso": iso(started),
        "command": meta.get("command"),
        "cwd": meta.get("cwd"),
        "timeout": float(meta.get("timeout") or 0),
        "platform": _plat.PLATFORM,
        "shell": meta.get("shell"),
        "pgid": None,
        "job": None,
        "child_pid": None,
        "child_start": None,
        "exit_code": None,
    }
    save()

    cwd = meta.get("cwd") or os.path.expanduser("~")
    if not os.path.isdir(cwd):
        finalize("failed", error="cwd 不存在: %s" % cwd)
        return 1

    env = os.environ.copy()
    for key, value in (meta.get("env") or {}).items():
        env[str(key)] = "" if value is None else str(value)
    env["NOHUP_RUN_ID"] = job_id
    env["NOHUP_RUN_JOB_DIR"] = job_dir

    timeout = float(meta.get("timeout") or 0)
    command = str(meta.get("command") or "")
    log_path = os.path.join(job_dir, "output.log")
    kill_flag = os.path.join(job_dir, "kill.flag")

    # Windows：整个任务树关进一个命名作业对象，本进程退出即连带回收
    job_name = None
    if _plat.IS_WIN:
        candidate = "Local\\NOHUPRUN_" + job_id
        if _plat.make_job(candidate):
            job_name = candidate

    with open(log_path, "ab", buffering=0) as logf:
        header = "# nohup_run %s  %s  [%s]\n# cwd: %s\n# cmd: %s\n" % (
            meta.get("id"), iso(started), _plat.PLATFORM, cwd, command,
        )
        logf.write(header.encode("utf-8", "replace"))
        try:
            proc, extra = _plat.spawn_child(
                command, cwd, env, logf, shell=meta.get("shell"), job_name=job_name
            )
        except OSError as exc:
            logf.write(("# 启动子进程失败: %s\n" % exc).encode("utf-8", "replace"))
            finalize("failed", error="启动子进程失败: %s" % exc)
            return 1

        save(child_pid=proc.pid, child_start=_plat.start_sig(proc.pid), **extra)

        code = None
        timed_out = False
        try:
            code = proc.wait(timeout=timeout if timeout > 0 else None)
        except subprocess.TimeoutExpired:
            timed_out = True
            _plat.term_tree(STATE["status"], hard=False)
            try:
                code = proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                _plat.term_tree(STATE["status"], hard=True)
                try:
                    code = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    code = None

        end = now()
        # Windows 上被杀进程退出码是正整数（1），跟普通失败分不开；靠 skill.py 落的 kill.flag
        kill_requested = os.path.exists(kill_flag)
        if timed_out:
            state = "timeout"
        elif code is None:
            state = "lost"
        elif code == 0:
            state = "finished"
        elif kill_requested or code < 0:
            state = "killed"
        else:
            state = "failed"
        logf.write(("# %s exit=%s duration=%.1fs\n" % (state, code, end - started)).encode())

    finalize(state, exit_code=code, timed_out=timed_out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001 —— 任何异常都要落盘，不能静默消失
        text = traceback.format_exc()
        sys.stderr.write(text)
        try:
            if STATE.get("job_dir"):
                finalize("failed", error=text.strip().splitlines()[-1])
        except Exception:  # noqa: BLE001
            pass
        sys.exit(1)
