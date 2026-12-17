# skill: gitea_push
# description: 把本地文件/目录推送到 Gitea 仓库（可指定路径与仓库，仓库不存在可自动新建；仅 Android，无 git 命令，靠 dulwich）
# status: enable
# usage:
#   path / paths = 本地路径（绝对路径，或 skills 下的 skill 名），多个用逗号或数组
#   dest = 仓库内目标目录（默认取目录名；"." 或 "" 表示仓库根）
#   repo = 目标仓库 owner/name（默认 config.json 的 repo）；create=true 时不存在则新建
#   branch = 分支（默认 main）；message = 提交说明；action = push(默认) | status
#   index = 默认 true：推送 skill 目录时自动更新仓库根 index.json 条目（platform 可覆盖）
#   依赖: dulwich（system_tool python_pip 装）；凭据放本目录 config.json（user+password 或 token），不入库
#   示例: {"path":"/data/.../myproj","repo":"your-org/myproj","create":true}   {"skills":"my_skill1,my_skill2"}
"""把本地文件/目录推送到 Gitea 仓库（Android 无 git 命令，用 dulwich 浅克隆 + push）。

推送 skill 目录时默认会同步仓库根 index.json 的条目（description 取 skill.py 头部，
requires 用 AST 扫 import 推断，config 取 config.example.json 的键）。
"""

import ast
import base64
import io
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

try:  # android-agent / kelivo-agent
    from _envelope import ok, error
except ImportError:  # shell-tool
    from core.tools.envelope import ok, error

SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
SKILLS_ROOT = os.path.dirname(SKILL_DIR)
CONFIG_PATH = os.path.join(SKILL_DIR, "config.json")

DEFAULTS = {
    "base": "http://127.0.0.1:3000",
    "repo": "your-org/your-repo",
    "branch": "main",
    "user": "",
    "password": "",
    "token": "",
    "private": True,
}
SKIP_DIRS = {"__pycache__", ".git", ".storage_audit", "node_modules"}
SKIP_FILES = {"config.json", "cookie.txt", "known_hosts", "known_hosts.old"}
DEFAULT_PLATFORM = ["linux", "windows", "android", "ios"]
AUTHOR = b"gitea_push <gitea_push@example.com>"
OVERRIDES = ("base", "repo", "branch", "user", "password", "token")
TRIPLE = ('"' * 3, "'" * 3)


class PushError(Exception):
    def __init__(self, message, code="io_error"):
        super().__init__(message)
        self.code = code


def _load_cfg(args):
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f) or {})
        except Exception as e:
            raise PushError("读取 config.json 失败: %s" % e, "invalid_argument")
    for k in OVERRIDES:
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            cfg[k] = v.strip()
    if "private" in args:
        cfg["private"] = bool(args["private"])
    return cfg


def _repo_url(cfg, with_creds=False):
    base = cfg["base"].rstrip("/")
    scheme, host = base.split("://", 1) if "://" in base else ("http", base)
    auth = ""
    if with_creds:
        q = urllib.parse.quote
        if cfg.get("token"):
            auth = "%s:%s@" % (q(cfg.get("user") or "token", safe=""), q(cfg["token"], safe=""))
        elif cfg.get("user"):
            auth = "%s:%s@" % (q(cfg["user"], safe=""), q(cfg.get("password") or "", safe=""))
    return "%s://%s%s/%s.git" % (scheme, auth, host, cfg["repo"].strip("/"))


def _api(cfg, method, path, payload=None):
    url = "%s/api/v1%s" % (cfg["base"].rstrip("/"), path)
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if cfg.get("token"):
        headers["Authorization"] = "token " + cfg["token"]
    elif cfg.get("user"):
        raw = ("%s:%s" % (cfg["user"], cfg.get("password") or "")).encode("utf-8")
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8", "replace")
            return (json.loads(body) if body.strip() else {}), resp.status
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            body = json.loads(body)
        except Exception:
            pass
        return body, e.code


def _ensure_repo(cfg, create):
    """仓库不存在且 create=true 时新建，返回是否新建。"""
    name_full = cfg["repo"].strip("/")
    info, code = _api(cfg, "GET", "/repos/" + name_full)
    if code == 200:
        return False
    if code != 404:
        raise PushError("查询仓库失败 HTTP %s: %s" % (code, info), "api_error")
    if not create:
        raise PushError("仓库 %s 不存在；要新建请传 create=true" % name_full, "not_found")
    owner, _, name = name_full.partition("/")
    if not name:
        owner, name = cfg.get("user") or "", owner
    payload = {"name": name, "private": bool(cfg.get("private", True)), "auto_init": False}
    path = "/user/repos" if (not owner or owner == cfg.get("user")) else "/orgs/%s/repos" % owner
    res, code2 = _api(cfg, "POST", path, payload)
    if code2 not in (200, 201):
        raise PushError("新建仓库失败 HTTP %s: %s" % (code2, res), "api_error")
    return True


def _parse_paths(args):
    raw = args.get("paths") or args.get("path") or args.get("skills") or args.get("skill")
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        items = raw.replace("，", ",").split(",")
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise PushError("path/paths 必须是字符串或数组", "invalid_argument")
    return [str(s).strip() for s in items if str(s).strip()]


def _resolve(p):
    if os.path.isabs(p) and os.path.exists(p):
        return os.path.abspath(p)
    cand = os.path.join(SKILLS_ROOT, p.strip("/"))
    if os.path.exists(cand):
        return os.path.abspath(cand)
    if os.path.exists(p):
        return os.path.abspath(p)
    raise PushError("本地路径不存在: %s" % p, "not_found")


def _target_dir(src, dest, multiple):
    """返回该路径内容在仓库内的目标目录（相对仓库根，可为空串）。"""
    base = os.path.basename(src.rstrip("/"))
    isdir = os.path.isdir(src)
    if dest is None:
        return base if isdir else ""
    d = str(dest).strip().strip("/")
    if d in ("", "."):
        return ""
    if multiple and isdir:
        return os.path.join(d, base)
    return d


def _copy_into(src, repo_root, target_dir):
    out = []
    dst_dir = os.path.join(repo_root, target_dir) if target_dir else repo_root
    if os.path.isfile(src):
        os.makedirs(dst_dir, exist_ok=True)
        shutil.copy2(src, os.path.join(dst_dir, os.path.basename(src)))
        return [os.path.relpath(os.path.join(dst_dir, os.path.basename(src)), repo_root)]
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel = os.path.relpath(root, src)
        target = dst_dir if rel == "." else os.path.join(dst_dir, rel)
        os.makedirs(target, exist_ok=True)
        for fn in files:
            if fn in SKIP_FILES or fn.endswith(".pyc"):
                continue
            shutil.copy2(os.path.join(root, fn), os.path.join(target, fn))
            out.append(os.path.relpath(os.path.join(target, fn), repo_root))
    return out


def _all_files(repo_root):
    out = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            out.append(os.path.relpath(os.path.join(root, fn), repo_root))
    return sorted(out)


def _expand(repo, entries):
    """把 status 条目（含未跟踪目录）展开成仓库内相对路径列表。"""
    out = []
    for e in entries:
        p = e.decode("utf-8") if isinstance(e, bytes) else str(e)
        full = os.path.join(repo.path, p)
        if p.endswith("/") or os.path.isdir(full):
            prefix = p.rstrip("/")
            for x in _all_files(full):
                out.append(os.path.join(prefix, x) if prefix else x)
        else:
            out.append(p)
    return sorted(set(out))


def _header(skill_py):
    """解析 skill.py 头部注释里的 skill / description。"""
    meta = {}
    try:
        with open(skill_py, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s.startswith("#"):
                    if s.startswith(TRIPLE):
                        break
                    continue
                body = s.lstrip("#").strip()
                for key in ("skill", "description"):
                    if body.startswith(key + ":"):
                        meta[key] = body.split(":", 1)[1].strip()
    except Exception:
        pass
    return meta


def _detect_requires(skill_dir):
    """用 AST 扫 import，推断第三方依赖（排除标准库与本地模块）。"""
    mods = set()
    for root, dirs, files in os.walk(skill_dir):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            if not fn.endswith(".py"):
                continue
            try:
                with open(os.path.join(root, fn), encoding="utf-8") as f:
                    tree = ast.parse(f.read())
            except Exception:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    mods.update(a.name.split(".")[0] for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    if not node.level and node.module:
                        mods.add(node.module.split(".")[0])
    local = {os.path.splitext(f)[0] for f in os.listdir(skill_dir)}
    std = set(getattr(sys, "stdlib_module_names", ()))
    return sorted(m for m in mods
                  if m not in std and m not in local and m != "core" and not m.startswith("_"))


def _config_keys(skill_dir):
    p = os.path.join(skill_dir, "config.example.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return list(data) if isinstance(data, dict) else None
    except Exception:
        return None


def _update_index(work, entries, platform):
    """在仓库根 index.json 里新增/更新条目（按 name 排序）。"""
    idx_path = os.path.join(work, "index.json")
    if os.path.isfile(idx_path):
        with open(idx_path, encoding="utf-8") as f:
            idx = json.load(f)
    else:
        idx = {"version": 1, "name": os.path.basename(work), "description": "",
               "platforms": ["linux", "windows", "macos", "android", "ios"], "skills": []}
    skills = idx.get("skills") or []
    by_name = {s.get("name"): s for s in skills}
    for e in entries:
        old = by_name.get(e["name"]) or {}
        entry = {
            "name": e["name"],
            "description": e["description"] or old.get("description", ""),
            "platform": platform or old.get("platform") or list(DEFAULT_PLATFORM),
            "path": e["path"],
            "entry": "skill.py",
            "version": old.get("version") or "1.0.0",
            "requires": e["requires"] if e["requires"] is not None else (old.get("requires") or []),
            "config": e["config"] if e["config"] is not None else (old.get("config") or []),
        }
        if e["name"] in by_name:
            skills[skills.index(by_name[e["name"]])] = entry
        else:
            skills.append(entry)
        by_name[e["name"]] = entry
    skills.sort(key=lambda s: s.get("name", ""))
    idx["skills"] = skills
    with open(idx_path, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return len(skills)


def _act_status(cfg):
    out = {
        "base": cfg["base"],
        "repo": cfg["repo"],
        "branch": cfg["branch"],
        "auth": "token" if cfg.get("token") else ("user+password" if cfg.get("user") else "无（只能读）"),
        "config_path": CONFIG_PATH,
    }
    info, code = _api(cfg, "GET", "/repos/" + cfg["repo"].strip("/"))
    out["repo_exists"] = code == 200
    if code == 200 and isinstance(info, dict):
        out["private"] = info.get("private")
        out["default_branch"] = info.get("default_branch")
    elif code != 200:
        out["repo_error"] = "HTTP %s" % code
    try:
        cs, ccode = _api(cfg, "GET", "/repos/%s/commits?limit=1" % cfg["repo"].strip("/"))
        if ccode == 200 and isinstance(cs, list) and cs:
            out["remote_head"] = cs[0]["sha"][:8]
            out["remote_head_message"] = cs[0]["commit"]["message"].splitlines()[0]
    except Exception as e:
        out["remote_error"] = "%s: %s" % (type(e).__name__, e)
    return out


def _act_push(cfg, paths, dest, message, create, index, platform):
    if not paths:
        raise PushError("缺少 path（要推送的本地路径或 skill 名）", "invalid_argument")
    srcs = [_resolve(p) for p in paths]
    multiple = len(srcs) > 1
    try:
        from dulwich import porcelain
        from dulwich.repo import Repo
    except ImportError:
        raise PushError("缺少依赖 dulwich，请先用 system_tool python_pip 安装 dulwich", "missing_dependency")
    if not (cfg.get("token") or cfg.get("user")):
        raise PushError("缺少凭据：请在 config.json 写 user/password 或 token", "auth_error")

    created = _ensure_repo(cfg, create)
    work = tempfile.mkdtemp(prefix="gitea_push_")
    try:
        quiet = io.BytesIO()
        repo = None
        for url in (_repo_url(cfg), _repo_url(cfg, True)):
            try:
                porcelain.clone(url, work, depth=1, outstream=quiet, errstream=quiet)
                repo = Repo(work)
                break
            except Exception:
                shutil.rmtree(work, ignore_errors=True)
        if repo is None:  # 空仓库（无任何提交）→ 本地 init
            os.makedirs(work, exist_ok=True)
            repo = Repo.init(work)
        local_ref = b"refs/heads/" + cfg["branch"].encode()
        if local_ref not in repo.refs:
            remote_ref = b"refs/remotes/origin/" + cfg["branch"].encode()
            if remote_ref in repo.refs:
                repo.refs[local_ref] = repo.refs[remote_ref]
        repo.refs.set_symbolic_ref(b"HEAD", local_ref)

        entries = []
        for src in srcs:
            tdir = _target_dir(src, dest, multiple)
            _copy_into(src, work, tdir)
            base_dir = os.path.join(work, tdir) if tdir else work
            skill_py = os.path.join(base_dir, "skill.py")
            if index and os.path.isfile(skill_py):
                meta = _header(skill_py)
                entries.append({
                    "name": meta.get("skill") or os.path.basename(tdir or src.rstrip("/")),
                    "description": meta.get("description", ""),
                    "path": tdir or ".",
                    "requires": _detect_requires(base_dir),
                    "config": _config_keys(base_dir),
                })
        index_count = _update_index(work, entries, platform) if entries else None

        try:
            st = porcelain.status(repo)
            changed = _expand(repo, list(st.unstaged) + list(st.untracked))
        except Exception:
            changed = _all_files(work)
        if not changed:
            return {"pushed": False, "message": "本地与仓库一致，无改动", "repo": cfg["repo"],
                    "branch": cfg["branch"], "paths": srcs, "created_repo": created}
        porcelain.add(repo, paths=changed)
        msg = message or ("update %s" % ", ".join(os.path.basename(s.rstrip("/")) for s in srcs))
        cid = porcelain.commit(repo, message=msg.encode("utf-8"), author=AUTHOR, committer=AUTHOR)
        porcelain.push(repo, _repo_url(cfg, True), "refs/heads/%s" % cfg["branch"],
                      outstream=quiet, errstream=quiet)
        out = {"pushed": True, "repo": cfg["repo"], "branch": cfg["branch"], "created_repo": created,
               "commit": cid.decode(), "message": msg, "paths": srcs, "changed_files": changed}
        if index_count is not None:
            out["index_updated"] = [e["name"] for e in entries]
            out["index_total"] = index_count
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run(arguments):
    args = arguments or {}
    action = str(args.get("action") or "push").strip().lower()
    try:
        cfg = _load_cfg(args)
        if action in ("status", "info"):
            return ok(_act_status(cfg))
        if action != "push":
            return error("未知 action %r，可用: push | status" % action, code="invalid_argument")
        plat = args.get("platform")
        if isinstance(plat, str):
            plat = [s.strip() for s in plat.replace("，", ",").split(",") if s.strip()]
        res = _act_push(cfg, _parse_paths(args), args.get("dest"), args.get("message"),
                        bool(args.get("create")), args.get("index", True) is not False, plat)
        return ok(res)
    except PushError as e:
        return error(str(e), code=e.code)
    except Exception as e:
        text = "%s: %s" % (type(e).__name__, e)
        code = "auth_error" if ("Unauthorized" in text or "401" in text) else "io_error"
        return error("推送失败: %s" % text, code=code)
