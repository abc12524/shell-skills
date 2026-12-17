# -*- coding: utf-8 -*-
"""外部进程执行 + 外部 CLI 探测助手（每个需要脚本的技能目录自带一份）。

用途：原样复用上游脚本（不改造脚本内容），把 stdout/stderr 收进结构化结果。
顶层无副作用；只在 run() 里真正启动子进程。
"""

import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

NODE_HINT = (
    "未检测到 Node.js。这些脚本是上游的 Node 脚本，需要 Node.js 18+：\n"
    "  Windows: winget install OpenJS.NodeJS.LTS  （或 https://nodejs.org/ 下载 LTS）\n"
    "  macOS:   brew install node\n"
    "  Linux:   sudo apt install nodejs npm  或  nvm install --lts\n"
    "安装后确认：node --version"
)

NPX_HINT = (
    "未检测到 npx（npm 配套工具）。需要 Node.js 18+ 才能运行上游 CLI：\n"
    "  Windows: winget install OpenJS.NodeJS.LTS\n"
    "  macOS:   brew install node\n"
    "  Linux:   sudo apt install nodejs npm\n"
    "安装后确认：npx --version"
)


def which(cmd):
    """查找可执行文件，兼容 Windows 的 .cmd/.exe。"""
    return shutil.which(cmd) or shutil.which(cmd + ".cmd") or shutil.which(cmd + ".exe")


def cli_status(names):
    """批量探测外部 CLI：{name: 绝对路径或 None}。"""
    return {name: which(name) for name in names}


def run(argv, cwd=None, timeout=120, env=None):
    """执行命令并返回 {ok, code, stdout, stderr, argv}；不抛异常。"""
    workdir = cwd or HERE
    environ = os.environ.copy()
    environ.setdefault("PYTHONIOENCODING", "utf-8")
    environ.setdefault("PYTHONUTF8", "1")
    if env:
        environ.update({k: str(v) for k, v in env.items()})
    try:
        proc = subprocess.run(
            list(argv),
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=environ,
        )
    except FileNotFoundError:
        return {"ok": False, "error": "找不到可执行文件: %s" % argv[0], "argv": list(argv)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "执行超时（%ss）: %s" % (timeout, " ".join(map(str, argv)))}
    except OSError as exc:
        return {"ok": False, "error": "启动失败: %s" % exc, "argv": list(argv)}
    stdout = (proc.stdout or b"").decode("utf-8", "replace").strip()
    stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
    return {
        "ok": proc.returncode == 0,
        "code": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "argv": [str(x) for x in argv],
    }


def run_py(script, args=None, cwd=None, timeout=120, env=None):
    """用当前解释器执行脚本（跨运行时都用技能所在环境的 Python）。"""
    exe = sys.executable or which("python3") or which("python")
    if not exe:
        return {"ok": False, "needs_cli": "python", "error": "未检测到 Python 解释器"}
    return run([exe, script] + [str(a) for a in (args or [])],
               cwd=cwd, timeout=timeout, env=env)


def run_node(script, args=None, cwd=None, timeout=120, env=None):
    """用 node 执行 .cjs/.js；没有 node 时返回 needs_cli=node（调用方补安装说明）。"""
    node = which("node")
    if not node:
        return {"ok": False, "needs_cli": "node", "error": "未检测到 Node.js"}
    return run([node, script] + [str(a) for a in (args or [])], cwd=cwd, timeout=timeout, env=env)
