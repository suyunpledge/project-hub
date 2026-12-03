"""Project Hub core: registry, git operations, file access, checks and runners.

Standard library only. All git calls go through ``git()`` so encoding and
non-interactive settings are uniform.
"""
from __future__ import annotations

import hashlib
from http.client import HTTPConnection, HTTPException
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import url2pathname

from . import push_lock, push_preview

ROOT = Path(__file__).resolve().parent.parent
# An installed copy (marker written by the installer) keeps its data outside the program folder,
# so upgrades and reinstalls never touch the registry. A source checkout keeps it in ./data.
INSTALLED = (ROOT / ".installed").exists()
_DEFAULT_DATA = (Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "ProjectHub" / "data") if INSTALLED else ROOT / "data"
DATA_DIR = Path(os.environ.get("PROJECT_HUB_DATA", _DEFAULT_DATA))
REGISTRY_FILE = DATA_DIR / "hub.json"

SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "env", "dist", "build",
    ".gradle", ".idea", ".next", ".nuxt", "target", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", "coverage", ".cache", "out",
}
MAX_FILES = 20000
MAX_READ = 2 * 1024 * 1024
WIN = sys.platform == "win32"
NO_WINDOW = subprocess.CREATE_NO_WINDOW if WIN else 0


class HubError(Exception):
    """User-facing error (bad input, git refusal, ...)."""

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.details = details


# ---------------------------------------------------------------- registry

_reg_lock = threading.RLock()


def _default_registry() -> dict:
    return {"groups": [{"id": "default", "name": "未分组", "color": "#64748b"}], "projects": []}


def _parse_registry(text: str) -> dict:
    reg = json.loads(text)
    if not isinstance(reg, dict) or not isinstance(reg.get("projects", []), list) \
            or not isinstance(reg.get("groups", []), list):
        raise ValueError("registry has the wrong shape")
    for p in reg.get("projects", []):
        if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not isinstance(p.get("path"), str):
            raise ValueError("registry has a malformed project entry")
        p.setdefault("name", p["id"])
        p.setdefault("group", "default")
        if "boardKey" not in p:
            p["boardKey"] = os.path.normcase(p["path"])
        for k in ("run", "check", "preview", "description"):
            p.setdefault(k, "")
    return reg


def load_registry() -> dict:
    """Read the registry. A corrupt file (crash mid-write, bad hand edit) falls back to the
    last good backup; the broken file is kept as ``hub.corrupt-<time>.json`` for inspection."""
    with _reg_lock:
        if not REGISTRY_FILE.exists():
            return _default_registry()
        try:
            reg = _parse_registry(REGISTRY_FILE.read_text("utf-8-sig"))
        except (ValueError, UnicodeDecodeError) as err:
            backup = REGISTRY_FILE.with_suffix(".json.bak")
            try:
                reg = _parse_registry(backup.read_text("utf-8-sig"))
            except (OSError, ValueError, UnicodeDecodeError):
                raise HubError(f"登记文件 {REGISTRY_FILE} 已损坏且没有可用备份（{err}）。"
                               "请修复该 JSON 文件，或将其改名后重新登记项目。", code="registry_corrupt") from err
            try:
                os.replace(REGISTRY_FILE, REGISTRY_FILE.with_name(f"hub.corrupt-{int(time.time())}.json"))
                save_registry(reg)
            except OSError:
                pass  # still usable read-only; the next successful save repairs it
        if not any(g.get("id") == "default" for g in reg.get("groups", [])):
            reg.setdefault("groups", []).insert(0, _default_registry()["groups"][0])
        reg.setdefault("projects", [])
        return reg


def save_registry(reg: dict) -> None:
    with _reg_lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if REGISTRY_FILE.exists():  # keep the previous good version as a fallback
            try:
                _parse_registry(REGISTRY_FILE.read_text("utf-8-sig"))
                shutil.copyfile(REGISTRY_FILE, REGISTRY_FILE.with_suffix(".json.bak"))
            except (OSError, ValueError, UnicodeDecodeError):
                pass
        tmp = REGISTRY_FILE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), "utf-8")
        for attempt in range(20):  # Windows: a reader may briefly hold the file open
            try:
                os.replace(tmp, REGISTRY_FILE)
                return
            except PermissionError:
                time.sleep(0.05 * (attempt + 1))
        os.replace(tmp, REGISTRY_FILE)


# Search and UI polling only need project metadata. Keep one private projection, keyed
# by the on-disk file so commits by other Hub processes are visible on the next request.
_catalog_version = None
_catalog = {}
_catalog_previews = {}


def _project_catalog() -> dict:
    global _catalog_version, _catalog, _catalog_previews
    with _reg_lock:
        try:
            st = REGISTRY_FILE.stat()
        except FileNotFoundError:
            _catalog_previews = {}
            return _default_registry()
        version = (REGISTRY_FILE, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if _catalog_version != version:
            reg = load_registry()
            _catalog = {k: v for k, v in reg.items() if k not in ("pushPreviews", "pushPreviewHistory")}
            _catalog_previews = deepcopy(reg.get("pushPreviews", {}))
            _catalog_version = version
        return _catalog


def load_catalog() -> dict:
    """Return independently mutable catalog data without push receipts."""
    return deepcopy(_project_catalog())


def _project_previews(reg: dict, pid: str) -> dict[str, dict]:
    """Return ``{branch: snapshot}`` for ``pid``, transparently handling legacy single-slot entries."""
    entry = reg.get("pushPreviews", {}).get(pid)
    if not isinstance(entry, dict) or not entry:
        return {}
    if "previewId" in entry and isinstance(entry.get("branch"), str):
        return {entry["branch"]: entry}
    return {b: snap for b, snap in entry.items() if isinstance(snap, dict) and "previewId" in snap}


def _find_preview(reg: dict, pid: str, preview_id: str | None = None,
                  branch: str | None = None) -> tuple[str | None, dict | None]:
    previews = _project_previews(reg, pid)
    if not previews:
        return None, None
    if preview_id is not None:
        for b, snap in previews.items():
            if snap.get("previewId") == preview_id:
                return b, snap
        return None, None
    if branch is not None:
        snap = previews.get(branch)
        return (branch, snap) if snap else (None, None)
    active = [(b, s) for b, s in previews.items() if not preview_expired(s)]
    pool = active or list(previews.items())
    return max(pool, key=lambda item: item[1].get("createdAt", 0))


def _store_preview(reg: dict, pid: str, branch: str, snapshot: dict) -> dict | None:
    """Store ``snapshot`` under ``(pid, branch)`` and return any previous snapshot for that same branch."""
    all_previews = reg.setdefault("pushPreviews", {})
    existing = _project_previews(reg, pid)
    previous = existing.get(branch)
    existing[branch] = snapshot
    all_previews[pid] = existing
    return previous


def _delete_preview(reg: dict, pid: str, branch: str) -> None:
    all_previews = reg.get("pushPreviews", {})
    existing = _project_previews(reg, pid)
    existing.pop(branch, None)
    if existing:
        all_previews[pid] = existing
    else:
        all_previews.pop(pid, None)


def active_preview_summary(pid: str, *, warm_only: bool = False) -> dict | None:
    """Return lightweight metadata for an active (non-expired) push preview, if any."""
    with _reg_lock:
        if not warm_only:
            _project_catalog()
        _, saved = _find_preview({"pushPreviews": _catalog_previews}, pid)
        return _preview_summary(pid, saved)


def _preview_summary(pid: str, saved: dict | None) -> dict | None:
    if not saved or preview_expired(saved):
        return None
    status = "stale" if saved.get("stale") else ("reconcile" if saved.get("attempted") else "pending")
    expires = None if saved.get("attempted") else saved.get("createdAt", 0) + PREVIEW_TTL
    return {**{k: saved[k] for k in ("previewId", "branch", "remote", "target", "sha")},
            "createdAt": saved.get("createdAt"), "expiresAt": expires, "status": status,
            "reviewFragment": f"#{quote(pid, safe='')}:push:{saved['previewId']}"}


def push_history(pid: str, limit: int = 20) -> dict:
    """Return active preview summary and recent archived push receipts for ``pid``."""
    reg = load_registry()
    history = list(reversed(reg.get("pushPreviewHistory", {}).get(pid, [])))[: max(1, limit)]
    _, latest = _find_preview(reg, pid)
    active_list = [summary for snap in sorted(_project_previews(reg, pid).values(),
                                              key=lambda s: s.get("createdAt", 0), reverse=True)
                   if (summary := _preview_summary(pid, snap))]
    return {"project": pid, "active": _preview_summary(pid, latest),
            "activePreviews": active_list, "history": history}


def active_hub_url() -> str | None:
    """Confirm a recorded endpoint is still the Hub instance serving this catalog."""
    try:
        info = json.loads((DATA_DIR / "server.json").read_text("utf-8"))
        url = info.get("url")
        if not isinstance(url, str) or not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/", url):
            return None
        instance = info.get("instance")
        if not isinstance(instance, str) or not instance:
            return None
        conn = HTTPConnection("127.0.0.1", urlsplit(url).port, timeout=0.5)
        try:
            conn.request("GET", "/api/config")
            response = conn.getresponse()
            if response.status == 200 and json.loads(response.read(8192)).get("instance") == instance:
                return url
        finally:
            conn.close()
    except (OSError, ValueError, AttributeError, HTTPException):
        pass
    return None


@contextmanager
def _file_lock():
    """Lock one file across processes. Closing it also releases the lock after a crash."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(DATA_DIR / "hub.lock", "a+b") as fh:
        deadline = time.monotonic() + 15
        if WIN:
            import msvcrt
            fh.seek(0)
        else:
            import fcntl
        while True:
            try:
                if WIN:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh, fcntl.LOCK_EX)
                break
            except (PermissionError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise HubError("登记文件被占用，稍后重试")
                time.sleep(0.05)
        yield


@contextmanager
def transaction():
    """Load → modify → save the registry atomically (in-process and cross-process)."""
    with _reg_lock, _file_lock():
        reg = load_registry()
        yield reg
        save_registry(reg)


def _slug(text: str, taken: set[str]) -> str:
    base = re.sub(r"[^\w\-]+", "-", text.strip().lower()).strip("-") or "project"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _registered_path_key(project):
    # Canonical network paths are captured while the share is reachable.
    return project.get("networkPath") or _path_key(project["path"])


def find_project(ref: str, *, prefer_id: bool = False) -> dict:
    """Look a project up by id, name, or path."""
    return deepcopy(_resolve_project(_project_catalog()["projects"], ref, prefer_id=prefer_id))


def _resolve_project(projects: list[dict], ref: str, *, prefer_id: bool = False) -> dict:
    explicit = ref.startswith("id:")
    if explicit or prefer_id:
        pid = ref[3:] if explicit else ref
        for p in projects:
            if p["id"] == pid:
                return p
        if explicit:
            raise HubError(f"找不到项目 ID：{pid}")
    matches = [p for p in projects if ref in (p["name"], p["id"])]
    if len(matches) == 1:
        return matches[0]
    if matches:
        candidates = [{"ref": "id:" + p["id"], "id": p["id"], "name": p["name"],
                       "group": p["group"], "path": p["path"]} for p in matches]
        options = "\n".join(f"  {p['ref']}  [{p['group']}]  {p['path']}" for p in candidates)
        raise HubError(f"「{ref}」匹配多个项目，请按分组和路径选择项目引用：\n{options}",
                       code="ambiguous_project", candidates=candidates)
    # Resolve the registered spelling without probing possibly disconnected storage.
    lexical = os.path.normcase(os.path.abspath(os.path.expanduser(ref)))
    for p in projects:
        if lexical in (os.path.normcase(os.path.normpath(p["path"])), p.get("networkPath")):
            return p
    if os.path.exists(ref):
        norm = _path_key(ref)
        for p in projects:
            if _registered_path_key(p) == norm:
                return p
    raise HubError(f"找不到项目：{ref}")


def search_projects(query: str, group: str | None, tags: list[str], kind: str | None,
                    missing: bool, fuzzy: bool = True) -> list[dict]:
    """Ranked project search; see :func:`hub.search.search_projects`."""
    from .search import search_projects as ranked
    return ranked(query, group, tags, kind, missing, fuzzy)


def edit_tags(ref: str, add: list[str], remove: list[str]) -> dict:
    additions = [tag.strip() for tag in add]
    removals = {tag.strip().casefold() for tag in remove}
    keys = {t.casefold() for t in additions}
    if "" in keys | removals or keys & removals:
        raise HubError("请使用非空标签，添加和移除的标签不能重叠")
    with transaction() as reg:
        p = _resolve_project(reg["projects"], ref)
        labels = {t.casefold(): t for t in p.get("tags", []) if t.casefold() not in removals}
        for t in additions:
            labels.setdefault(t.casefold(), t)
        p["tags"] = list(labels.values())
        return p


def add_project(path: str, group: str = "default", name: str | None = None) -> dict:
    projects, _ = register_projects([path], group, name=name)
    return projects[0]


def git_common_dir(path: str) -> str | None:
    """Return the normalized canonical ``--git-common-dir`` for a Git worktree, or ``None``."""
    try:
        res = _run_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if res.returncode != 0:
            res = _run_git(path, "rev-parse", "--git-common-dir")
            if res.returncode != 0:
                return None
        raw = res.stdout.decode("utf-8", "replace").strip()
        if not raw:
            return None
        full = raw if os.path.isabs(raw) else os.path.abspath(os.path.join(path, raw))
        return _path_key(full) if os.path.isdir(full) else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def register_projects(paths: list[str], group: str = "default", *, name: str | None = None,
                      group_id: str | None = None) -> tuple[list[dict], list[str]]:
    """Register a selection atomically. Return its projects and the IDs newly added."""
    from . import board
    if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
        raise HubError("项目目录无效")
    if not paths:
        return [], []
    selected, added = [], []
    with transaction() as reg:
        known = {_registered_path_key(p): p for p in reversed(reg["projects"])}
        ids = {p["id"] for p in reg["projects"]}
        for path in paths:
            full = os.path.abspath(os.path.expanduser(path))
            if not os.path.isdir(full):
                raise HubError(f"目录不存在：{full}")
            key = _path_key(full)
            proj = known.get(key)
            new_project = proj is None
            if new_project:
                gid = _existing_group_id(reg, group_id) if group_id is not None else ensure_group(reg, group)
                label = name or os.path.basename(full)
                det = detect(full)
                proj = {"id": _slug(label, ids), "name": label, "path": full, "group": gid,
                        "boardKey": uuid.uuid4().hex,
                        "run": det["run"], "check": det["check"], "preview": det["preview"], "description": ""}
                if not is_network_worktree(full, resolved=key):
                    cd = git_common_dir(full)
                    if cd:
                        proj["gitCommonDir"] = cd
                ids.add(proj["id"])
                known[key] = proj
                reg["projects"].append(proj)
                added.append(proj["id"])
            if is_network_worktree(full, resolved=key):
                proj["networkWorktree"] = True
                proj["networkPath"] = key
                if new_project:
                    git_root = _network_git_root(full, key)
                    if git_root:
                        proj["networkGitRoot"] = git_root
            board.ensure(proj)
            selected.append(proj)
    return selected, added


def remember_network_worktree(project):
    """Upgrade an older registration while its network mount is identifiable."""
    with transaction() as reg:
        for item in reg["projects"]:
            if item["id"] == project["id"] and item["path"] == project["path"]:
                item["networkWorktree"] = True
                break


def _existing_group_id(reg: dict, gid: str) -> str:
    if not any(g["id"] == gid for g in reg["groups"]):
        raise HubError("目标分组已不存在，请重新选择")
    return gid


def find_group(reg: dict, ref: str) -> dict | None:
    for field in ("id", "name"):
        for g in reg["groups"]:
            if g[field] == ref:
                return g
    return None


def ensure_group(reg: dict, name_or_id: str, color: str | None = None) -> str:
    name_or_id = name_or_id.strip()
    if not name_or_id:
        raise HubError("分组名不能为空")
    g = find_group(reg, name_or_id)
    if g:
        return g["id"]
    palette = ["#6366f1", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444", "#a855f7", "#14b8a6", "#ec4899"]
    gid = _slug(name_or_id, {g["id"] for g in reg["groups"]})
    reg["groups"].append({"id": gid, "name": name_or_id,
                          "color": color or palette[len(reg["groups"]) % len(palette)]})
    return gid


def update_project(pid: str, fields: dict) -> dict:
    allowed = {"name", "group", "run", "check", "preview", "description", "pinned"}
    with transaction() as reg:
        for p in reg["projects"]:
            if p["id"] == pid:
                for k, v in fields.items():
                    if k == "groupId":
                        k, v = "group", _existing_group_id(reg, v)
                    elif k == "group":
                        v = ensure_group(reg, v or "default")
                    elif k == "pinned":
                        if not isinstance(v, bool):
                            raise HubError("pinned 必须是 true 或 false")
                    elif k in allowed:
                        if not isinstance(v, str) or len(v) > 4000:
                            raise HubError(f"{k} 必须是不超过 4000 字的文本")
                        v = v.strip()
                        if k == "name" and not v:
                            raise HubError("显示名不能为空")
                    if k in allowed:
                        p[k] = v
                return p
    raise HubError(f"找不到项目：{pid}")


def remove_project(pid: str) -> None:
    with transaction() as reg:
        reg["projects"] = [p for p in reg["projects"] if p["id"] != pid]
        reg.get("pushPreviews", {}).pop(pid, None)
        reg.get("pushPreviewHistory", {}).pop(pid, None)


def set_group(project_refs: list[str], group: str, color: str | None = None,
              description: str | None = None) -> dict:
    """Create ``group`` if needed (by id or name) and move the projects into it."""
    with transaction() as reg:
        ids = [_resolve_project(reg["projects"], r)["id"] for r in project_refs]
        gid = ensure_group(reg, group, color)
        g = next(x for x in reg["groups"] if x["id"] == gid)
        if color:
            g["color"] = color
        if description is not None:
            g["description"] = description
        for p in reg["projects"]:
            if p["id"] in ids:
                p["group"] = gid
        return {"group": gid, "moved": ids}


def edit_group(gid: str, name: str | None = None, color: str | None = None,
               description: str | None = None, delete: bool = False) -> None:
    with transaction() as reg:
        g = find_group(reg, gid)
        if not g:
            raise HubError(f"找不到分组：{gid}")
        if delete:
            if g["id"] == "default":
                raise HubError("默认分组不能删除")
            reg["groups"].remove(g)
            for p in reg["projects"]:
                if p["group"] == g["id"]:
                    p["group"] = "default"
            return
        if name is not None:
            name = name.strip()
            if not name or any(other is not g and name in (other["id"], other["name"]) for other in reg["groups"]):
                raise HubError("请输入非空且未被占用的分组名")
            g["name"] = name
        if color:
            g["color"] = color
        if description is not None:
            g["description"] = description


def readme_head(path: str, limit: int = 1200) -> str:
    for name in ("README.zh.md", "README.md", "README.txt", "README", "readme.md"):
        f = os.path.join(path, name)
        if os.path.isfile(f):
            try:
                return Path(f).read_text("utf-8", errors="replace")[:limit]
            except OSError:
                return ""
    return ""


def scan(root: str, depth: int = 2) -> list[dict]:
    """Find candidate project folders under ``root`` (git repos or folders with project markers)."""
    markers = ("package.json", "pyproject.toml", "setup.py", "requirements.txt", "build.gradle",
               "build.gradle.kts", "Cargo.toml", "go.mod", "index.html", "pom.xml", "CMakeLists.txt")
    root = os.path.abspath(os.path.expanduser(root))
    registered = {_path_key(p["path"]) for p in load_registry()["projects"]}
    seen: set[str] = set()
    found: list[dict] = []

    def walk(d: str, level: int) -> None:
        try:
            with os.scandir(d) as children:
                entries = list(children)
        except OSError as err:
            if level == 0:
                raise HubError(f"无法扫描目录：{d}（{err.strerror}）") from err
            return
        names = {e.name for e in entries}
        is_git = ".git" in names
        if d != root and (is_git or any(m in names for m in markers)):
            key = _path_key(d)
            if key in seen:
                return
            seen.add(key)
            found.append({"path": d, "name": os.path.basename(d), "git": is_git,
                          "registered": key in registered,
                          "kind": detect(d)["kinds"]})
            return  # don't descend into a project
        if level >= depth:
            return
        for e in entries:
            if e.is_dir(follow_symlinks=False) and not e.name.startswith((".", "$")) \
                    and e.name not in SKIP_DIRS and e.name not in ("AppData", "Application Data"):
                walk(e.path, level + 1)

    walk(root, 0)
    return sorted(found, key=lambda f: f["name"].lower())


def detect(path: str) -> dict:
    """Guess project kinds and default run / check / preview settings."""
    p = Path(path)
    kinds: list[str] = []
    run = check = preview = ""
    pkg = p / "package.json"
    if pkg.exists():
        kinds.append("node")
        try:
            manifest = json.loads(pkg.read_text("utf-8-sig"))
            scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
            if not isinstance(scripts, dict):
                scripts = {}
        except (ValueError, OSError):
            scripts = {}
        for s in ("dev", "start", "serve"):
            if s in scripts:
                run = f"npm run {s}"
                break
        for s in ("typecheck", "lint", "check"):
            if s in scripts:
                check = f"npm run {s}"
                break
        if not check and (p / "tsconfig.json").exists():
            check = "npx tsc --noEmit"
    if any((p / f).exists() for f in ("pyproject.toml", "setup.py", "requirements.txt")) \
            or any(p.glob("*.py")):
        kinds.append("python")
        if not run:
            for f in ("main.py", "app.py", "run.py", "server.py", "manage.py"):
                if (p / f).exists():
                    run = f"python {f}" + (" runserver" if f == "manage.py" else "")
                    break
    if (p / "build.gradle").exists() or (p / "build.gradle.kts").exists():
        kinds.append("gradle")
        wrapper = "gradlew.bat" if WIN else "gradlew"
        gradle = (wrapper if WIN else "./gradlew") if (p / wrapper).is_file() else "gradle"
        check = check or f"{gradle} check"
    elif (p / "Main.java").is_file() and not (p / "pom.xml").exists():
        kinds.append("java")
        run = run or "java Main.java"
    if (p / "Cargo.toml").exists():
        kinds.append("rust")
        run, check = run or "cargo run", check or "cargo check"
    if (p / "go.mod").exists():
        kinds.append("go")
        run, check = run or "go run .", check or "go vet ./..."
    if not check and not any((p / f).exists() for f in ("CMakeLists.txt", "Makefile", "meson.build")):
        for entry, compiler, kind in (("main.c", "gcc", "c"), ("main.cpp", "g++", "cpp")):
            if (p / entry).is_file():
                kinds.append(kind)
                check = f"{compiler} -fsyntax-only {entry}"
                break
    pages = sorted(f.name for f in p.glob("*") if f.suffix.lower() in (".html", ".htm") and f.is_file())
    page_names = {f.lower(): f for f in pages}
    preview = page_names.get("index.html") or page_names.get("index.htm") or (pages[0] if len(pages) == 1 else "")
    if not run and not pages:
        for name in ("main.js", "index.js", "server.js", "main.mjs", "index.mjs", "main.cjs", "index.cjs"):
            if (p / name).is_file():
                if "node" not in kinds:
                    kinds.append("node")
                run = f"node {name}"
                break
    if pages:
        kinds.append("web")
    if (p / ".git").exists():
        kinds.append("git")
    return {"kinds": kinds, "run": run, "check": check, "preview": preview}


# --------------------------------------------------------------------- git

_git_extra = threading.local()


def is_network_worktree(path, *, resolved=None):
    from . import network_commit as network
    return network.is_network_path(path) or (
        resolved is not None and os.path.normcase(path) != resolved and network.is_network_path(resolved))


def _network_git_root(path, resolved):
    # Bind a containing repository only while explicitly registering an online project.
    # Non-Git folders may still be registered and subsequently initialized at their own root.
    try:
        probe = _run_git(path, "rev-parse", "--show-toplevel", timeout=5)
        reported = probe.stdout.decode("utf-8", "surrogateescape").rstrip("\r\n")
        if probe.returncode == 0 and os.path.isabs(reported):
            root = _path_key(reported)
            if os.path.commonpath((root, resolved)) == root and (root == resolved or is_network_worktree(root)):
                return root
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def network_commit(kwargs):
    from . import network_commit as network
    return network.submit(kwargs)


def _begin_repository_mutation():
    admit = getattr(_git_extra, "admit_network_write", None)
    if admit:
        admit()


def start_network_finalizer(receipt):
    """Hand a confirmed commit to bounded network receipt/board maintenance."""
    handoff = getattr(_git_extra, "finish_network_commit", None)
    return handoff(receipt) if handoff else True


@contextmanager
def git_environment(extra: dict | None):
    """Add environment variables to every git call made by this thread (e.g. push credentials).
    Values go through the environment, never the command line, so they don't show in process lists."""
    previous = getattr(_git_extra, "env", None)
    _git_extra.env = {**(previous or {}), **(extra or {})}
    try:
        yield
    finally:
        _git_extra.env = previous


def _run_git(path: str, *args: str, env: dict | None = None,
             input: str | None = None, lock_fd: int | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8",
                **(getattr(_git_extra, "env", None) or {}), **(env or {})}
    # A disconnected Git process preparing only a private index/immutable objects
    # must not retain the repository-wide lock after its supervising worker exits.
    if lock_fd is None and not getattr(_git_extra, "private_network_prepare", False):
        lock_fd = getattr(_git_extra, "write_lock_fd", None)
    with push_lock.child_options(lock_fd) as options:
        return subprocess.run(["git", "-c", "core.quotepath=false", "-C", path, *args],
                              stdin=subprocess.DEVNULL if input is None else None,
                              capture_output=True, env=full_env, input=input.encode() if input is not None else None,
                              creationflags=NO_WINDOW, timeout=timeout, **options)


def git(path: str, *args: str, env: dict | None = None, check: bool = True,
        input: str | None = None) -> str:
    r = _run_git(path, *args, env=env, input=input)
    out = r.stdout.decode("utf-8", "replace")
    if check and r.returncode != 0:
        detail = r.stderr.decode("utf-8", "replace").strip() or out.strip()
        if "nothing to commit" in detail or "no changes added" in detail:
            detail = "没有可提交的改动"
        raise HubError(detail or f"git {args[0]} 失败")
    return out


def is_git(path: str) -> bool:
    if getattr(_git_extra, "admit_network_write", None):
        result = _run_git(path, "rev-parse", "--is-inside-work-tree")
        if result.returncode or result.stdout.strip() != b"true":
            raise HubError("网络工作树已无法核实，请恢复原仓库的连接后使用原请求编号重试。",
                           code="repository_unavailable", committed=False, retryWithSameRequestId=True)
        return True
    return subprocess.run(["git", "-C", path, "rev-parse", "--is-inside-work-tree"],
                          capture_output=True, creationflags=NO_WINDOW).returncode == 0


def git_init(path: str) -> None:
    git(path, "init")


def _display_url(url: str) -> str:
    if re.match(r"^[\w+.-]+::", url):  # custom remote helper arguments are opaque
        return url.split("::", 1)[0] + "::<…>"
    if "://" in url:
        address = re.split(r"[?#]", url, maxsplit=1)[0]
        return re.sub(r"^(\w[\w+.-]*://)[^/]*@", r"\1", address)
    return url


def remote_targets(path: str, remotes: list[str]) -> dict[str, list[str]]:
    return {name: [_display_url(url) for url in git(path, "remote", "get-url", "--push", "--all",
                                                    "--", name).splitlines()] for name in remotes}


def _stale_preview(changes: list[str], context: dict) -> HubError:
    labels = {"local_sha": "本地分支的提交", "push_urls": "远端推送地址", "remote_tip": "远端目标分支的提交",
              "branch": "本地分支", "remote": "远端名称", "target": "目标分支", "preview_id": "预演记录"}
    hint = "请核对变化，使用 --dry-run 重新预演后再推送。"
    message = f"项目 {context['project']} 的预演已失效，" + "、".join(labels[c] for c in changes) + "发生变化。"
    if "previewSha" in context:
        message += f"预演提交为 {context['previewSha'][:12]}，当前为 {context['sha'][:12] or '无提交'}。"
    if "previewUrls" in context:
        message += f"预演地址为 {', '.join(context['previewUrls'])}，当前为 {', '.join(context['pushUrls'])}。"
    if "remote_tip" in changes:
        message += f"请检查 {context['remote']}/{context['target']} 的最新历史。"
    return HubError(message + hint,
                    code="preview_stale", changes=changes, hint=hint, **context)


def _checkout_identity(path: str) -> dict:
    # symbolic-ref also works on an unborn named branch.
    ref = git(path, "symbolic-ref", "--quiet", "HEAD", check=False).strip()
    if ref:
        return {"branch": ref.removeprefix("refs/heads/")}
    sha = git(path, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip() or None
    if sha is None and getattr(_git_extra, "admit_network_write", None):
        raise HubError("网络仓库的检出位置不可读，请恢复连接后使用原请求编号重试。",
                       code="repository_unavailable", committed=False, retryWithSameRequestId=True)
    return {"detachedSha": sha}


def _verify_network_git_root(path, expected):
    probe = _run_git(path, "rev-parse", "--show-toplevel")
    actual = probe.stdout.decode("utf-8", "surrogateescape").rstrip("\r\n")
    if probe.returncode or not os.path.isabs(actual) or _path_key(actual) != expected:
        raise HubError("网络工程所在的 Git 根目录与登记记录不符。请恢复原仓库，子工程可在联网时明确重定位。",
                       code="repository_unavailable", committed=False, retryWithSameRequestId=True)


@contextmanager
def _repository_write_lock(path: str, *, preserve_checkout: bool = False, expected_root=None):
    """Serialize local Git writers, including linked worktrees and independent Hub registries."""
    admit = getattr(_git_extra, "admit_network_write", None)
    subproject = admit and expected_root and _path_key(path) != expected_root
    lock_root = expected_root if subproject else path
    if subproject:
        # A new nested repository must not receive this monorepo's lock file.
        _verify_network_git_root(path, expected_root)
    common = git(lock_root, "rev-parse", "--git-common-dir", check=False).strip()
    if not common:
        if getattr(_git_extra, "admit_network_write", None):
            raise HubError("无法访问网络仓库的 Git 目录。恢复连接后请用原请求编号重试。",
                           code="repository_unavailable", committed=False, retryWithSameRequestId=True)
        raise HubError("该项目还不是 Git 仓库，先初始化。")
    # Git may keep running a hook or publishing a ref after the Agent process exits.
    # Passing this lock to that Git process keeps other writers waiting until it exits.
    directory = Path(lock_root) / common
    key = _path_key(directory)
    checkout = _checkout_identity(path) if preserve_checkout else None
    inherited = os.environ.get("PROJECT_HUB_PARENT_WRITE_LOCK") == key
    try:
        with push_lock.acquire(directory / "project-hub-write.lock", wait=not inherited, timeout=None, create_parent=False) as fd, \
                git_environment({"PROJECT_HUB_PARENT_WRITE_LOCK": key}):
            previous = getattr(_git_extra, "write_lock_fd", None)
            _git_extra.write_lock_fd = fd
            try:
                if checkout is not None:
                    current = _checkout_identity(path)
                    if current != checkout:
                        hint = "请核对当前工作树的分支、文件和提交范围后重试。"
                        raise HubError("等待提交期间源工作树已切换，本次没有提交。" + hint,
                                       code="commit_checkout_changed", expectedCheckout=checkout,
                                       actualCheckout=current, committed=False, hint=hint)
                if admit:
                    _verify_network_git_root(path, expected_root or _path_key(path))
                if subproject:
                    # A nested .git can appear after validation. Keep Git's pathspecs
                    # relative to the package but bind every write to the registered checkout.
                    git_dir = git(expected_root, "rev-parse", "--absolute-git-dir").rstrip("\r\n")
                    with git_environment({"GIT_DIR": git_dir, "GIT_WORK_TREE": expected_root}):
                        yield
                else:
                    yield
            finally:
                _git_extra.write_lock_fd = previous
    except push_lock.PushBusy:
        # A hook cannot wait for the Git process which is waiting for the hook to return.
        raise HubError("当前 Git 钩子正在同一仓库的写入操作中，请在外层操作结束后再提交。",
                       code="repository_write_reentrant") from None


@contextmanager
def _project_push_lock(pid: str, wait: bool):
    # The lock covers the Git operation and its receipt, but never other projects' Git operations.
    key = hashlib.sha256(pid.encode("utf-8")).hexdigest()
    try:
        with push_lock.acquire(DATA_DIR / f"push-{key}.lock", wait=wait) as fd:
            yield fd
    except push_lock.PushBusy:
        raise HubError("此项目的预演或 Git 推送仍在执行，请等待结束后用原参数重试。", code="push_busy")


def _require_preview_id(token: str | None) -> None:
    if not isinstance(token, str) or not token.strip():
        raise HubError("请先打开要审核的预演。", code="preview_id_required")


def push_project(project: dict, branch: str | None, remote: str | None, target: str | None,
                 dry_run: bool, preview_id: str | None = None, *, use_preview_target: bool = False,
                 expected_sha: str | None = None, agent_push: bool = False,
                 expected_destination: str | None = None) -> dict:
    if dry_run and preview_id is not None:
        raise HubError("预演时请移除 previewId；确认原编号时请移除 dryRun。", code="push_mode_conflict")
    if expected_destination is not None and not dry_run:
        raise HubError("expectedDestination 用于预演，正式推送请使用预演编号。", code="push_mode_conflict")
    if expected_sha is not None:
        if not dry_run:
            raise HubError("expectedSha 用在预演阶段；正式推送请使用该次预演编号。", code="push_mode_conflict")
        if not isinstance(expected_sha, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", expected_sha):
            raise HubError("请使用提交回执中的完整 SHA。", code="invalid_expected_sha")
    if use_preview_target:
        _require_preview_id(preview_id)
    from . import github  # local import: github imports core
    with _project_push_lock(project["id"], wait=dry_run or preview_id is not None) as fd, \
            git_environment(github.push_env(project["path"])):
        try:
            return _push_project_locked(project, branch, remote, target, dry_run, preview_id, fd, expected_sha,
                                        agent_push, expected_destination)
        except HubError as exc:
            if "conflict" in exc.details:  # Replay the recorded observation without probing Git again.
                raise
            from . import push_conflict
            push_conflict.attach(project, exc, preview_id)
            if preview_id and exc.details.get("conflict") and exc.details.get("code") == "preview_stale":
                _invalidate_preview(project["id"], preview_id, exc)
            raise


def _invalidate_preview(pid: str, token: str, error: HubError) -> None:
    """Called under the project push lock. An attempted delivery still needs reconciliation."""
    from . import push_conflict
    with transaction() as reg:
        branch, saved = _find_preview(reg, pid, token)
        if saved and branch and not saved.get("attempted") and not saved.get("stale"):
            error.details["conflict"]["message"] = push_conflict.describe(error.details["conflict"])
            saved["stale"] = {"message": str(error), "details": {**error.details, "previewId": token}}
            _store_preview(reg, pid, branch, saved)


def preview_delivery(saved: dict) -> dict | None:
    if saved.get("delivery"):
        return saved["delivery"]
    if saved.get("attempted") and len(saved["pushUrls"]) > 1:
        # Older previews recorded the attempt but did not record which address Git reached.
        return {"code": "push_outcome_unknown", "hint": "此编号缺少逐地址的执行记录，请用原编号核对。",
                "destinations": [{"url": url, "status": "unknown"} for url in saved["pushUrls"]]}
    return None


def decline_preview(pid: str, preview_id: str, note: str) -> dict:
    _require_preview_id(preview_id)
    if not isinstance(note, str) or len(note) > 500:
        raise HubError("审核意见请控制在 500 字以内。")
    with _project_push_lock(pid, wait=True):
        saved = _pending_preview(pid, preview_id)
        if saved.get("attempted"):
            delivery = preview_delivery(saved) or {}
            hint = delivery.get("hint") or "请用原预演编号核对各地址。"
            error = HubError("推送已开始，此预演无法退回。" + hint,
                             code=delivery.get("code", "push_outcome_unknown"), hint=hint,
                             project=pid, previewId=preview_id, sha=saved["sha"], status="reconcile")
            if delivery.get("destinations"):
                raise _destination_error(error, delivery["destinations"])
            raise error
        with transaction() as reg:
            branch, current_saved = _find_preview(reg, pid, preview_id)
            if not current_saved or not branch:
                raise _stale_preview(["preview_id"], {"project": pid, "previewId": preview_id})
            receipt = _record_preview(reg, {**saved, "reviewNote": note.strip()}, "declined")
            _delete_preview(reg, pid, branch)
    return {"project": pid, **receipt}


def _record_preview(reg: dict, snapshot: dict, status: str) -> dict:
    history = reg.setdefault("pushPreviewHistory", {}).setdefault(snapshot["project"], [])
    receipt = {k: snapshot[k] for k in ("previewId", "sha", "remote", "target", "branch", "pushUrls")}
    for key in ("replacesPreviewId", "supersededBy"):
        if key in snapshot:
            receipt[key] = snapshot[key]
    if snapshot.get("recovered"):
        receipt["recovered"] = True
    if status == "declined":
        receipt["reviewNote"] = snapshot["reviewNote"]
    if status == "pushed" and "destinations" in snapshot:
        receipt["destinations"] = snapshot["destinations"]
    if status in ("declined", "superseded") and "tips" in snapshot:
        receipt["destinations"] = push_preview.destination_plan(snapshot)
    if status == "superseded":
        if snapshot.get("stale"):
            receipt["previousConflict"] = snapshot["stale"]["details"]["conflict"]
        delivery = preview_delivery(snapshot)
        if delivery:
            receipt["delivery"] = delivery
    receipt["status"] = status
    history.append(receipt)
    del history[:-64]
    return receipt


PREVIEW_TTL = 30 * 60  # seconds; an unused dry run stops blocking plain pushes after this


def preview_expired(saved: dict) -> bool:
    return not saved.get("attempted") and time.time() - saved.get("createdAt", 0) > PREVIEW_TTL


def _pending_preview(pid: str, preview_id: str | None, branch: str | None = None) -> dict | None:
    reg = load_registry()
    found_branch, pending = _find_preview(reg, pid, preview_id, branch=branch if preview_id is None else None)
    if pending and found_branch and preview_id in (None, pending["previewId"]) and preview_expired(pending):
        # An action pinned to an archived ID must not expire or otherwise edit its successor.
        with transaction() as reg:
            found_branch, pending = _find_preview(reg, pid, preview_id, branch=branch if preview_id is None else None)
            if pending and found_branch and preview_id in (None, pending["previewId"]) and preview_expired(pending):
                _record_preview(reg, pending, "expired")
                _delete_preview(reg, pid, found_branch)
                pending = None
    if preview_id is None:
        if pending:
            raise HubError(f"分支 {pending['branch']} 有待推送的预演。请用 --preview-id 传入你自己预演返回的编号。",
                           code="preview_id_required", project=pid, branch=pending["branch"])
        return None
    if pending and pending["previewId"] == preview_id:
        if stale := pending.get("stale"):
            raise HubError(stale["message"], **stale["details"])
        return pending
    history = reg.get("pushPreviewHistory", {}).get(pid, [])
    receipt = next((r for r in reversed(history) if r["previewId"] == preview_id), None)
    if receipt and receipt["status"] == "declined":
        note = receipt.get("reviewNote") or "未填写意见"
        raise HubError(f"审核人已退回此预演。审核意见：{note}", code="preview_declined", project=pid, **receipt)
    if receipt and receipt["status"] == "pushed":
        action = "已核实目标分支收到" if receipt.get("recovered") else "已经成功推送"
        raise HubError(f"该预演编号{action} {receipt['sha'][:12]}（{receipt['remote']}/{receipt['target']}）。"
                       "本次未重复推送。", code="preview_already_pushed", project=pid, **receipt)
    if receipt and receipt["status"] == "superseded":
        replacement = receipt.get("supersededBy")
        hint = (f"请单独核对替代预演 {replacement}。" if replacement else "请向生成新预演的 Agent 核对编号。")
        raise HubError(f"预演 {preview_id} 已被替代，本次操作未执行。{hint}",
                       code="preview_stale", changes=["preview_id"], reason="superseded", hint=hint,
                       project=pid, **receipt)
    reason = "expired" if receipt else "unknown"
    message = "该预演已超过 30 分钟未使用，已失效" if receipt else "此项目没有该编号的预演记录"
    hint = "请用 --dry-run 重新预演，并传回自己收到的编号。"
    raise HubError(message + "。" + hint, code="preview_stale", changes=["preview_id"],
                   reason=reason, hint=hint, project=pid, previewId=preview_id)


def _set_push_attempt(saved: dict, *, attempted: bool, delivery: dict | None = None) -> None:
    try:
        with transaction() as reg:
            branch, pending = _find_preview(reg, saved["project"], saved["previewId"])
            if not pending or not branch:
                raise _stale_preview(["preview_id"], saved)
            if attempted:
                pending["attempted"] = True
                if delivery is not None:
                    pending["delivery"] = delivery
            else:
                pending.pop("attempted", None)
                pending.pop("delivery", None)
            _store_preview(reg, saved["project"], branch, pending)
    except OSError as exc:
        raise HubError("无法保存本地推送状态，请恢复登记文件的写入权限后用原预演编号重试。",
                       code="push_state_failed", previewId=saved["previewId"]) from exc


def _finish_push(saved: dict, context: dict, *, recovered: bool = False) -> dict:
    try:
        with transaction() as reg:
            branch, pending = _find_preview(reg, saved["project"], saved["previewId"])
            if not pending or not branch:
                raise _stale_preview(["preview_id"], saved)
            receipt = _record_preview(reg, {**saved, **context, "recovered": recovered}, "pushed")
            _delete_preview(reg, saved["project"], branch)
        return receipt
    except OSError as exc:
        raise HubError("远端已达到预演的提交，本地回执保存失败。请用原预演编号重试以补记结果。",
                       code="push_receipt_failed", **context) from exc


_DESTINATION_LABELS = {
    "at_target": "已到达目标提交，跳过推送", "pending": "待推送", "pushed": "推送成功",
    "rejected": "推送被拒", "unknown": "结果待确认", "changed": "预演状态已变化",
    "not_attempted": "本次未推送",
}


def format_destinations(rows: list[dict]) -> str:
    lines = []
    for row in rows:
        label = (f"响应中断，已只读核实目标提交 {row['remoteTip'][:12]}" if row.get("verifiedAfterDisconnect")
                 else _DESTINATION_LABELS[row["status"]])
        if row.get("lastPushStatus") and row["status"] == "at_target":
            label = "已只读核实远端收到"
        if row.get("lastPushStatus") == "not_attempted" and row["status"] != "not_attempted":
            label += "（上次未推送）"
        line = f"  {row['url']}  {label}"
        if row["status"] == "changed" and "previewTip" in row and "remoteTip" in row:
            before = (row["previewTip"] or "分支不存在")[:12]
            now = (row["remoteTip"] or "分支不存在")[:12]
            line += f"  预演时 {before}，当前 {now}"
        if row.get("error"):
            line += f"  {row['error']}"
        lines.append(line)
    return "\n".join(lines)


def _read_destinations(path: str, urls: list[str], context: dict, expected: list | None,
                       *, recovering: bool = False, timeout: float | None = None) -> list[dict]:
    ref = "refs/heads/" + context["target"]
    rows = []
    for index, url in enumerate(urls):
        row = {"url": context["pushUrls"][index], "status": "unknown"}
        if expected is not None:
            row["previewTip"] = expected[index]
        rows.append(row)
        # The read must reach the reviewed push address, including when fetch URL rewrites exist.
        resolved = _run_git(path, "ls-remote", "--get-url", "--", url)
        if resolved.returncode or resolved.stdout.decode("utf-8", "replace").rstrip("\r\n") != url:
            row["error"] = "读取地址与推送地址不一致"
            continue
        probe = _run_git(path, "ls-remote", "--refs", "--", url, ref, timeout=timeout)
        if probe.returncode:
            row["error"] = "无法读取目标分支"
            continue
        tip = next((line.split("\t")[0] for line in probe.stdout.decode("utf-8", "replace").splitlines()
                    if line.endswith("\t" + ref)), None)
        row["remoteTip"] = tip
        row["status"] = "at_target" if tip == context["sha"] else "pending"
        if expected is not None and tip != expected[index] and not (recovering and tip == context["sha"]):
            row["status"] = "changed"
    return rows


def _destination_error(error: HubError, rows: list[dict], *, attempted_preview: dict | None = None) -> HubError:
    if error.details.get("code") == "preview_stale" and not error.details.get("dryRun"):
        rows = [{**row, "status": "not_attempted"} if row["status"] == "pending" else row for row in rows]
    if attempted_preview and len(rows) > 1:
        delivery = {"destinations": rows, "code": error.details["code"], "hint": error.details.get("hint") or str(error)}
        _set_push_attempt(attempted_preview, attempted=True, delivery=delivery)
    return HubError(f"{error}\n{format_destinations(rows)}", **{**error.details, "destinations": rows})


def _reconcile_push(path: str, urls: list[str], saved: dict, context: dict) -> bool:
    rows = _read_destinations(path, urls, context, saved["tips"], recovering=True)
    delivery = saved.get("delivery", {})
    for row, prior in zip(rows, delivery.get("destinations", [])):
        row["lastPushStatus"] = prior.get("lastPushStatus", prior["status"])
        confirmed = (prior.get("lastConfirmedTip") == saved["sha"] or prior["status"] in ("pushed", "at_target")
                     or row["lastPushStatus"] in ("pushed", "at_target"))
        # A mirror can return to its pre-push tip after it acknowledged the write.
        # Preserve both observations, including across a retry where the mirror is offline.
        if confirmed or row["status"] == "at_target":
            row["lastConfirmedTip"] = saved["sha"]
        if confirmed and "remoteTip" in row and row["remoteTip"] != saved["sha"]:
            row.update(status="changed", error=f"该地址曾确认收到 {saved['sha'][:12]}，现已离开该提交。")
    if rows and all(r["status"] == "at_target" for r in rows):
        context["destinations"] = rows
        return True
    tips = [r.get("remoteTip") for r in rows]
    if delivery.get("code") == "preview_stale" or any(r["status"] == "changed" for r in rows):
        raise _destination_error(_stale_preview(["remote_tip"], {**context, "remoteTips": tips}), rows,
                                 attempted_preview=saved)
    if any(r["status"] == "unknown" for r in rows):
        raise _destination_error(HubError("上次推送结果待确认，请恢复访问后用原预演编号重试。",
                                          code="push_outcome_unknown", **context), rows, attempted_preview=saved)
    if tips == saved["tips"]:
        return False
    hint = "请重新预演，再用新编号补推剩余地址。"
    error = HubError(f"经只读核对，部分地址已达到预演提交 {saved['sha'][:12]}。本次没有推送。{hint}",
                     code="push_partially_applied", hint=hint, remoteTips=tips, **context)
    raise _destination_error(error, rows, attempted_preview=saved)


def _send_push(path: str, url: str, context: dict, *, simulate: bool, guarded: bool,
               expected: list | None, config: list[str], lock_fd: int | None) -> tuple[bool, str | None]:
    remote, sha, target = context["remote"], context["sha"], context["target"]
    args = [*config, "-c", f"remote.{remote}.mirror=false", "push", "--porcelain", "--no-follow-tags",
            "--recurse-submodules=no"]
    if simulate:
        args.append("--dry-run")
    args.extend(["--", remote, f"{sha}:refs/heads/{target}"])
    tip = None
    hook_status = ""
    if guarded:
        hooks = Path(path) / git(path, "rev-parse", "--git-path", "hooks").strip()
        snapshot = {**context, "urlHashes": [push_preview.url_hash(url)]}
        with push_preview.observe(hooks, snapshot, expected) as (hook_config, log, hook_result):
            result = _run_git(path, *hook_config, *args, lock_fd=lock_fd)
            observations = [json.loads(line) for line in log.read_text("utf-8").splitlines()] if log.exists() else []
            changed_urls = None
            if hook_result.exists():
                statuses = hook_result.read_text("utf-8", errors="replace").splitlines()
                if statuses:
                    hook_status = statuses[0]
                    if hook_status == "push_urls":
                        changed_urls = [_display_url(item) for item in statuses[1:] if item]
        changes = list(dict.fromkeys(key for obs in observations for key in obs["changes"]))
        if hook_status in ("local_sha", "push_urls") and hook_status not in changes:
            changes.append(hook_status)
        if changes or (not result.returncode and len(observations) != 1):
            changes = changes or ["push_urls"]
            stale = dict(context)
            if "push_urls" in changes and len(context["pushUrls"]) == 1:
                if changed_urls is None:
                    current = git(path, "remote", "get-url", "--push", "--all", "--", remote, check=False)
                    changed_urls = [_display_url(item) for item in current.splitlines()]
                stale.update(previewUrls=context["pushUrls"], pushUrls=changed_urls)
            if "local_sha" in changes:
                actual = git(path, "rev-parse", "--verify", "--quiet", "refs/heads/" + context["branch"], check=False).strip()
                stale.update(previewSha=sha, sha=actual)
            raise _stale_preview(changes, stale)
        if observations:
            tip = observations[0]["tip"]
    else:
        result = _run_git(path, *args, lock_fd=lock_fd)
    updates = [line for line in result.stdout.decode("utf-8", "replace").splitlines()
               if len(line) > 1 and line[1] == "\t"]
    if result.returncode:
        rejected = [line.split("\t", 2)[-1] for line in updates if line.startswith("!")]
        code = "push_failed"
        hint = "请核对推送地址、连接和写入权限。"
        if hook_status == "rejected":
            code = "push_rejected"
            hint = "本地 pre-push 钩子拒绝了本次推送。请处理钩子提示后重试。"
        elif any(s in ("[rejected] (non-fast-forward)", "[rejected] (fetch first)") for s in rejected):
            code = "non_fast_forward"
            hint = "请先获取目标分支的最新提交，比较两边历史并整合改动，再预演推送。"
        elif rejected and all(s.startswith(("[rejected]", "[remote rejected]")) for s in rejected):
            code = "push_rejected"
            hint = "请检查 Git 给出的拒绝原因以及目标仓库的分支规则。"
        detail = "\n".join(rejected + [result.stderr.decode("utf-8", "replace").strip()]).strip()
        # A server can refuse an update with a generic policy message even when a
        # concurrent writer won. Only a ref observation proves this preview changed.
        single = len(context["pushUrls"]) == 1
        if expected is not None and hook_status != "rejected" and (
                code == "non_fast_forward" or (single and code == "push_rejected")):
            selected = {**context, "pushUrls": [_display_url(url)]}
            try:
                latest, = _read_destinations(path, [url], selected, expected, timeout=8)
            except subprocess.TimeoutExpired:
                latest = {}
            if latest.get("status") == "changed":
                stale = {**context, "destinations": [latest]} if single else context
                raise _stale_preview(["remote_tip"], stale)
        detail = detail.replace(url, _display_url(url))
        detail = re.sub(r"[\w+.-]+://[^\s'\"<>]+", lambda m: _display_url(m[0]), detail)
        if expected is not None and not simulate and code == "push_failed":
            code = "push_outcome_unknown"
            hint = "上次推送结果待确认。请用原预演编号重试，Hub 会先只读核对远端。"
        action = "预演" if simulate else "推送"
        extra = {"reason": "pre_push_hook"} if hook_status == "rejected" else {}
        if code == "non_fast_forward":
            args = ["hub", "sync", "id:" + context["project"], "-b", context["branch"], "--remote", remote,
                    "--from", target, "--expect-sha", sha, "--expect-destination", context["destinationFingerprint"]]
            command = ("hub " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args[1:])
                       if WIN else shlex.join(args))
            extra["recovery"] = {
                "tool": "hub_sync",
                "arguments": {"project": "id:" + context["project"], "branch": context["branch"],
                              "remote": remote, "fromBranch": target, "expectedSha": sha,
                              "expectedDestination": context["destinationFingerprint"]},
                "cli": command,
                "description": "核对本地提交和推送目标后同步。默认变基可能改变本地提交的 SHA。",
            }
        raise HubError(f"{context['project']} {context['branch']} → {remote}/{target} {action}失败。{hint}\n{detail}".rstrip(),
                       code=code, hint=hint, **extra, **context)
    up_to_date = bool(updates) and all(s[0] == "=" for s in updates)
    if up_to_date:
        tip = sha
        if expected is not None and tip != expected[0]:
            raise _stale_preview(["remote_tip"], context)
    return up_to_date, tip



def _check_destinations(path: str, urls: list[str], context: dict, expected: list | None) -> list[dict]:
    rows = _read_destinations(path, urls, context, expected)
    if any(row["status"] == "changed" for row in rows):
        raise _destination_error(_stale_preview(["remote_tip"], context), rows)
    if any(row["status"] == "unknown" for row in rows):
        raise _destination_error(HubError("无法核对所有推送地址，请恢复读取权限或连接后重试。本次没有推送。",
                                          code="push_outcome_unknown", **context), rows)
    return rows


def _push_multiple(path: str, urls: list[str], context: dict, saved: dict | None,
                   lock_fd: int) -> tuple[bool, list]:
    expected = saved["tips"] if saved else None
    rows = _check_destinations(path, urls, context, expected)
    tips = [row["remoteTip"] for row in rows]
    first_index = {}
    for i, url in enumerate(urls):
        first_index.setdefault(url, i)
    pending = [i for i in first_index.values() if rows[i]["status"] == "pending"]
    remote = context["remote"]
    configs = {}
    for i in pending:
        # Keep the real remote name, transport settings and hook arguments, but replace its URL
        # list for just this Git process. Verify the effective destination before any transfer.
        key = f"remote.{remote}.pushurl"
        config = ["-c", key + "=", "-c", key + "=" + urls[i]]
        effective = git(path, *config, "remote", "get-url", "--push", "--all", "--", remote).splitlines()
        if effective != [urls[i]]:
            rows[i].update(status="unknown", error="Git 未能单独选中此推送地址")
            raise _destination_error(HubError("无法将此 Git 推送限定到单个地址，请检查 Git 版本和 URL 重写配置。",
                                              code="push_url_selection_failed", **context), rows)
        configs[i] = config

    # Validate every pending destination before writing to the first. Skipped destinations
    # have only their target ref read; neither receive-pack nor pre-push runs for them.
    passes = [True, False] if saved else [context["dryRun"]]
    for simulate in passes:
        failures = []
        if not simulate and saved and pending:
            # A skipped mirror or an earlier checked candidate may have moved during the dry runs.
            rows = _check_destinations(path, urls, context, expected)
        for i in pending:
            row = rows[i]
            if not simulate and saved:
                # Journal before Git can write. After a crash only the active address is uncertain.
                progress = []
                for url in urls:
                    index = first_index[url]
                    item = rows[index].copy()
                    if index == i:
                        item.update(status="unknown")
                        item.pop("remoteTip", None)
                    elif item["status"] == "pending":
                        item["status"] = "not_attempted"
                    progress.append(item)
                _set_push_attempt(saved, attempted=True, delivery={"destinations": progress})
            try:
                up_to_date, observed = _send_push(path, urls[i], context, simulate=simulate, guarded=True,
                                                  expected=None if simulate and not saved else [tips[i]],
                                                  config=configs[i], lock_fd=None if simulate else lock_fd)
            except HubError as exc:
                code = exc.details.get("code")
                status = "rejected" if code in ("push_rejected", "non_fast_forward") else "unknown"
                if code == "preview_stale":
                    status = "changed"
                row.update(status=status, error=str(exc))
                # A ref race may surface as a generic refusal or a lost acknowledgement.
                uncertain = code == "push_outcome_unknown"
                check_failed_write = not simulate and (code == "push_rejected" or uncertain)
                stop = status == "changed" or uncertain
                if check_failed_write or (stop and "remote_tip" in exc.details.get("changes", ())):
                    selected = {**context, "pushUrls": [row["url"]]}
                    latest, = _read_destinations(path, [urls[i]], selected, [tips[i]], recovering=uncertain)
                    row.pop("remoteTip", None)
                    if "remoteTip" in latest:
                        row["remoteTip"] = latest["remoteTip"]
                        if uncertain and latest["status"] == "at_target":
                            row.update(status="at_target", verifiedAfterDisconnect=True)
                            row.pop("error", None)
                        elif check_failed_write and latest["status"] == "changed":
                            row["status"] = "changed"
                            # Keep Git's diagnostic; the new group-level retry advice supersedes the old one.
                            row["error"] = str(exc).partition("\n")[2]
                            exc = _stale_preview(["remote_tip"], context)
                            stop = True
                    else:
                        row["error"] += " " + latest["error"]
                        stop = True
                elif status in ("unknown", "changed") and not simulate:
                    row.pop("remoteTip", None)
                failures.append(exc)
                if stop:
                    break
            else:
                if simulate and not saved:
                    tips[i] = observed
                    row.update(status="at_target" if up_to_date else "pending", remoteTip=observed)
                elif not simulate:
                    row.update(status="at_target" if up_to_date else "pushed", remoteTip=context["sha"])
        for i, url in enumerate(urls):
            source = first_index[url]
            if i != source:
                rows[i] = rows[source].copy()
                tips[i] = tips[source]
                if rows[i]["status"] == "pushed":
                    rows[i]["status"] = "at_target"
        # The last reply can be lost after every destination already reached the requested SHA.
        if failures and not all(r["status"] in ("pushed", "at_target") for r in rows):
            if not simulate:
                for row in rows:
                    if row["status"] == "pending":
                        row["status"] = "not_attempted"
            error = failures[-1]
            if error.details.get("code") == "preview_stale":
                if saved and not simulate and not any(r["status"] in ("pushed", "unknown") or
                                                      r.get("verifiedAfterDisconnect") for r in rows):
                    _set_push_attempt(saved, attempted=False)
                    raise _destination_error(error, rows)
            elif not simulate and any(r["status"] == "unknown" for r in rows):
                hint = ("部分推送结果待确认，请恢复访问后用原预演编号重试，Hub 会先只读核对各地址。"
                        if saved else "部分推送结果待确认，请先核对各地址的目标分支。")
                error = HubError(hint, code="push_outcome_unknown", hint=hint, **context)
            elif not simulate and any(r["status"] in ("at_target", "pushed") for r in rows):
                hint = "部分地址已达到目标提交，本次推送已停止。请核对各地址后重新预演，补推剩余地址。"
                error = HubError(hint, code="push_partially_applied", hint=hint, **context)
            raise _destination_error(error, rows, attempted_preview=saved if not simulate else None)
    context["destinations"] = rows
    return all(r["status"] == "at_target" and not r.get("verifiedAfterDisconnect") for r in rows), tips


def _push_project_locked(project: dict, branch: str | None, remote: str | None, target: str | None,
                         dry_run: bool, preview_id: str | None, lock_fd: int, expected_sha: str | None,
                         agent_push: bool = False, expected_destination: str | None = None) -> dict:
    path = project["path"]
    pid = project["id"]
    if dry_run:
        saved = None
    elif preview_id is not None:
        saved = _pending_preview(pid, preview_id)
    else:
        effective_branch = branch or git(path, "branch", "--show-current", check=False).strip() or None
        saved = _pending_preview(pid, None, branch=effective_branch)
    if saved:
        supplied = {"branch": branch, "remote": remote, "target": target}
        changes = [field for field, value in supplied.items() if value is not None and value != saved[field]]
        if changes:
            hint = "请先按原编号核对目标。若确实要推送该预演，可只传项目和编号重试。"
            raise HubError(f"参数 {', '.join(changes)} 与预演 {preview_id} 不符。"
                           f"该预演为 {saved['branch']} → {saved['remote']}/{saved['target']}。{hint}",
                           code="preview_stale", reason="argument_mismatch", changes=changes, hint=hint,
                           project=pid, previewId=preview_id, **push_preview.handoff(saved))
        branch, remote, target = saved["branch"], saved["remote"], saved["target"]
    root = git(path, "rev-parse", "--show-toplevel", check=False).strip()
    if not root or _path_key(root) != _path_key(path):
        raise HubError("请选择登记在 Git 工作树根目录的项目")
    branch = branch or git(path, "branch", "--show-current").strip()
    if not branch:
        raise HubError("当前为 detached HEAD，请用 -b 指定本地分支")
    target = target or branch
    for name in (branch, target):
        git(path, "check-ref-format", f"refs/heads/{name}")
    sha = git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False).strip()
    context = {"project": pid, "branch": branch, "target": target, "sha": sha, "dryRun": dry_run}
    if saved:
        context["previewId"] = saved["previewId"]
    if expected_sha is not None and sha != expected_sha.lower():
        raise HubError(f"分支 {branch} 的当前提交为 {sha or '（无提交）'}，与预期 {expected_sha} 不符。"
                       "请核对提交记录后再预演。", code="unexpected_local_sha", project=pid,
                       branch=branch, expectedSha=expected_sha, actualSha=sha or None)
    if not sha and not saved:
        raise HubError(f"本地分支不存在或尚无提交：{branch}")
    remotes, remote = resolve_push_remote(path, branch, remote)
    if not remotes:
        if saved:
            raise _stale_preview(["remote"], context)
        raise HubError(f"项目 {project['id']} 还没有配置 Git 远端，请先配置推送地址",
                       code="no_remotes", availableRemotes={}, **context)
    if saved and remote not in remotes:
        raise _stale_preview(["remote"], {**context, "remote": remote, "previewRemote": saved["remote"]})
    if remote not in remotes:
        choices = remote_targets(path, remotes)
        options = "\n".join(f"  {name} → {', '.join(urls)}" for name, urls in choices.items())
        reason = f"找不到远端「{remote}」" if remote else "有多个远端且没有默认推送目标"
        raise HubError(f"项目 {project['id']} {reason}，请核对地址并用 --remote 选择：\n{options}",
                       code="unknown_remote" if remote else "remote_required", remote=remote,
                       availableRemotes=choices, **context)
    urls = git(path, "remote", "get-url", "--push", "--all", "--", remote).splitlines()
    context["destinationFingerprint"] = _check_destination(remote, target, urls, expected_destination)
    context.update(remote=remote, pushUrls=[_display_url(url) for url in urls])
    hashes = [push_preview.url_hash(url) for url in urls]
    snapshot = {**context, "urlHashes": hashes}
    if saved and saved["urlHashes"] != hashes:
        raise _stale_preview(["push_urls"], {**context, "previewUrls": saved["pushUrls"]})
    if saved and saved.get("attempted"):
        reviewed = {**context, "sha": saved["sha"]}
        if _reconcile_push(path, urls, saved, reviewed):
            receipt = _finish_push(saved, reviewed, recovered=True)
            return {**reviewed, **receipt, "upToDate": True}
    if saved and saved["sha"] != sha:
        raise _stale_preview(["local_sha"], {**context, "previewSha": saved["sha"]})
    if agent_push and not dry_run:
        from . import github
        if any(github._is_github(url) for url in urls):
            github.require("push")
    from . import push_conflict
    locations = push_conflict.unresolved(path, branch)
    if locations:
        raise HubError("工作树仍有未解决的合并冲突，请先处理列出的文件。", code="unmerged_files",
                       locations=locations, **context)
    if len(urls) > 1:
        up_to_date, tips = _push_multiple(path, urls, context, saved, lock_fd)
    else:
        if saved:
            _set_push_attempt(saved, attempted=True)
        try:
            up_to_date, tip = _send_push(path, urls[0], context, simulate=dry_run, guarded=bool(dry_run or saved or agent_push),
                                         expected=saved["tips"] if saved else None, config=[],
                                         lock_fd=None if dry_run else lock_fd)
        except HubError as exc:
            if saved and exc.details.get("code") in ("preview_stale", "push_rejected", "non_fast_forward"):
                _set_push_attempt(saved, attempted=False)
            raise
        tips = [tip]
    if dry_run:
        snapshot.update(tips=tips, previewId=uuid.uuid4().hex, createdAt=time.time())
        with transaction() as reg:
            if not any(p["id"] == pid and p["path"] == path for p in reg["projects"]):
                raise _stale_preview(["preview_id"], context)
            previous = _store_preview(reg, pid, branch, snapshot)
            if previous:
                snapshot["replacesPreviewId"] = previous["previewId"]
                context["replacesPreviewId"] = previous["previewId"]
                _record_preview(reg, {**previous, "supersededBy": snapshot["previewId"]}, "superseded")
        context.update(
            previewId=snapshot["previewId"],
            remoteTips=snapshot["tips"],
            plan=push_preview.destination_plan(snapshot),
            preflight=_build_preflight_summary(project, path, branch, sha, tips, urls, up_to_date),
            expiresAt=snapshot["createdAt"] + PREVIEW_TTL,
            **push_preview.handoff(snapshot),
        )
    else:
        if saved:
            context.update(_finish_push(saved, context))
        context["upstreamSet"] = _ensure_upstream(path, branch, remote, target)
    return {**context, "upToDate": up_to_date}


def _check_destination(remote, target, urls, expected):
    fingerprint = hashlib.sha256("\0".join([remote, target, *urls]).encode("utf-8")).hexdigest()
    if expected is not None and expected != fingerprint:
        raise HubError("推送目标与回执不符，请核对远端名、分支和地址后重新预演。",
                       code="destination_mismatch", remote=remote, target=target,
                       pushUrls=[_display_url(url) for url in urls])
    return fingerprint


def resolve_push_remote(path: str, branch: str | None, remote: str | None) -> tuple[list[str], str | None]:
    """Return ``(remotes, resolved_remote)`` using Git's standard push remote precedence."""
    remotes = git(path, "remote", check=False).splitlines()
    if remote is not None or not remotes:
        return remotes, remote
    b = branch or git(path, "branch", "--show-current", check=False).strip()
    if b:
        for key in (f"branch.{b}.pushRemote", "remote.pushDefault", f"branch.{b}.remote"):
            candidate = git(path, "config", "--get", key, check=False).strip()
            if candidate:
                return remotes, candidate
    resolved = "origin" if "origin" in remotes else remotes[0] if len(remotes) == 1 else None
    return remotes, resolved


def _build_preflight_summary(project: dict, path: str, branch: str, sha: str,
                             tips: list[str | None], urls: list[str], up_to_date: bool) -> dict:
    """Assemble local-only preflight context for an Agent push dry-run without network I/O."""
    from . import github, push_review
    auth = github.push_auth_info(urls)
    summary: dict = {"authorization": auth, **push_review.board_goal(project, sha)}
    comparisons = []
    for base in dict.fromkeys(tips):
        try:
            change = push_review._compare(path, base, sha, file_limit=25, commit_limit=8)
        except HubError as exc:
            change = {"error": str(exc)}
        comparisons.append({"base": base, "destinations": [_display_url(u) for u, tip in zip(urls, tips)
                                                           if tip == base], **change})
    if len(comparisons) == 1:
        summary.update(change)
    else:
        summary["comparisons"] = comparisons
    st = _run_git(path, "--no-optional-locks", "status", "--porcelain=v1", "-z", "-uall")
    if st.returncode == 0:
        dirty, count = _status_page(st.stdout, limit=15)
        summary.update(
            hasUncommittedChanges=bool(count),
            uncommittedCount=count,
            uncommittedFiles=[d["path"] for d in dirty],
        )
    else:
        summary["worktreeError"] = "未能读取未提交改动。"
    if up_to_date:
        summary["nextAction"] = "noop"
        summary["guidance"] = "远端目标分支已是该提交，无需重复推送。"
    elif not auth["agentPushAllowed"]:
        summary["nextAction"] = "request_human_review"
        summary["guidance"] = "请将 reviewUrl 交给审核人；桌面尚未启动时，用 desktopArguments 打开。"
    else:
        summary["nextAction"] = "confirm_or_review"
        summary["guidance"] = ("核对 preflight 提交和文件范围无误后，若用户已要求直接推送，可传入 pushArguments 执行；"
                               "若需人工审核，请将 reviewUrl 交给审核人；桌面尚未启动时，用 desktopArguments 打开。")
    return summary


def _apply_sync_worktree(wt: str, branch: str, old: str, new: str) -> None:
    """Prepare the compare-and-swap before touching the checkout. Git releases locks on EOF."""
    git_dir = Path(git(wt, "rev-parse", "--absolute-git-dir").strip())
    if any((git_dir / name).exists() for name in ("rebase-apply", "rebase-merge", "MERGE_HEAD",
                                                  "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "BISECT_START")):
        raise HubError("工作树正在进行其他 Git 操作，请完成后再同步。", code="sync_worktree_busy", branch=branch)
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            ["git", "-C", wt, "update-ref", "-m", "Project Hub sync", "--stdin"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, creationflags=NO_WINDOW) as txn:
        try:
            txn.stdin.write(f"start\nupdate HEAD {new} {old}\nprepare\n".encode("ascii"))
            txn.stdin.flush()
            if txn.stdout.readline().strip() != b"start: ok" or txn.stdout.readline().strip() != b"prepare: ok":
                errors.seek(0)
                detail = errors.read().decode("utf-8", "replace").strip()
                raise HubError(f"无法锁定待同步分支，请核对最新状态。{detail}", code="sync_ref_changed", branch=branch)
            if git(wt, "symbolic-ref", "--quiet", "HEAD", check=False).strip() != "refs/heads/" + branch:
                raise HubError("工作树已切换分支，请重新同步。", code="sync_ref_changed", branch=branch)
            git(wt, "read-tree", "-m", "-u", old, new)
            txn.stdin.write(b"commit\n")
            txn.stdin.flush()
            if txn.stdout.readline().strip() != b"commit: ok":
                # A prepared transaction normally cannot fail. Preserve unrelated edits
                # if the filesystem failed while publishing the prepared ref.
                if git(wt, "rev-parse", "HEAD").strip() == old:
                    git(wt, "read-tree", "-m", "-u", new, old)
                raise HubError("无法完成分支更新，请核对工作区后重试。", code="sync_ref_failed", branch=branch)
        finally:
            txn.stdin.close()


def sync_branch(project: dict, branch: str | None = None, remote: str | None = None,
                from_branch: str | None = None, *, strategy: str = "rebase", use_fetch_url: bool = False,
                expected_sha: str | None = None, expected_destination: str | None = None) -> dict:
    """Integrate ``remote/from_branch`` into local ``branch`` without switching or dirtying the worktree."""
    if strategy not in ("rebase", "merge"):
        raise HubError("同步策略仅支持 rebase 或 merge。", code="invalid_sync_strategy")
    path = project["path"]
    pid = project["id"]
    root = git(path, "rev-parse", "--show-toplevel", check=False).strip()
    if not root or _path_key(root) != _path_key(path):
        raise HubError("请选择登记在 Git 工作树根目录的项目")
    branch = branch or git(path, "branch", "--show-current", check=False).strip()
    if not branch:
        raise HubError("当前为 detached HEAD，请用 -b 指定要同步的本地分支")
    target = from_branch or branch
    for name in (branch, target):
        git(path, "check-ref-format", f"refs/heads/{name}")
    remotes, remote = resolve_push_remote(path, branch, remote)
    if not remotes:
        raise HubError(f"项目 {pid} 还没有配置 Git 远端", code="no_remotes", availableRemotes={}, project=pid, branch=branch)
    if remote not in remotes:
        choices = remote_targets(path, remotes)
        options = "\n".join(f"  {name} → {', '.join(urls)}" for name, urls in choices.items())
        reason = f"找不到远端「{remote}」" if remote else "有多个远端且没有默认目标"
        raise HubError(f"项目 {pid} {reason}，请用 --remote 选择：\n{options}",
                       code="unknown_remote" if remote else "remote_required",
                       remote=remote, availableRemotes=choices, project=pid, branch=branch)
    from . import github
    temp_ref = f"refs/hub-sync/{uuid.uuid4().hex}"
    with _project_push_lock(pid, wait=True), git_environment(github.push_env(path)):
        local_sha = git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False).strip()
        if not local_sha:
            raise HubError(f"本地分支不存在或尚无提交：{branch}", code="no_commits", project=pid, branch=branch)
        base_res = {"project": pid, "branch": branch, "remote": remote, "fromBranch": target}
        if expected_sha is not None and (not isinstance(expected_sha, str) or expected_sha.lower() != local_sha):
            raise HubError("本地分支已偏离恢复回执，本次未同步。请核对提交并重新预演。",
                           code="unexpected_local_sha", expectedSha=expected_sha, actualSha=local_sha, **base_res)
        options = [] if use_fetch_url else ["--push", "--all"]
        urls = git(path, "remote", "get-url", *options, "--", remote).splitlines()
        fingerprint = _check_destination(remote, target, urls, expected_destination)
        ctx = {"target": target, "sha": local_sha, "pushUrls": [_display_url(u) for u in urls]}
        try:
            rows = _read_destinations(path, urls, ctx, None, timeout=20)
        except subprocess.TimeoutExpired:
            raise HubError(f"读取 {remote}/{target} 超时。", code="sync_fetch_failed", **base_res) from None
        if not rows or any("remoteTip" not in row for row in rows):
            raise HubError(f"无法核实 {remote}/{target} 的同步地址。", code="sync_fetch_failed",
                           destinations=rows, **base_res)
        tips = {row["remoteTip"] for row in rows if row["remoteTip"]}
        if len(tips) > 1:
            raise HubError("各推送地址指向不同提交，请为要整合的地址配置单独的 Git 远端，再指定该远端同步。",
                           code="sync_remote_diverged", destinations=rows, **base_res)
        remote_sha = next(iter(tips), None)
        next_preview = {"project": "id:" + pid, "branch": branch, "remote": remote, "to": target,
                        "dryRun": True, "expectedSha": local_sha, "expectedDestination": fingerprint}
        if not remote_sha:
            return {**base_res, "status": "remote_branch_missing", "updated": False, "sha": local_sha,
                    "nextPreviewArguments": next_preview, "remoteSha": None, "message": "远端尚无该分支，可直接预演推送。"}
        if remote_sha == local_sha:
            return {**base_res, "status": "up_to_date", "updated": False, "sha": local_sha,
                    "nextPreviewArguments": next_preview, "remoteSha": remote_sha, "message": "本地分支已与远端一致。"}
        try:
            if _run_git(path, "cat-file", "-e", f"{remote_sha}^{{commit}}").returncode != 0:
                url = next(u for u, row in zip(urls, rows) if row["remoteTip"] == remote_sha)
                fetched = _run_git(path, "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
                                   "--refmap=", "--", url, f"refs/heads/{target}:{temp_ref}", timeout=30)
                if fetched.returncode != 0:
                    raise HubError(f"无法从 {_display_url(url)} 获取 {target} 的提交，请检查连接和读取权限。",
                                   code="sync_fetch_failed", **base_res)
                if remote_sha != git(path, "rev-parse", f"{temp_ref}^{{commit}}").strip():
                    raise HubError("读取期间远端分支发生变化，请重新同步。", code="sync_remote_changed", **base_res)
            if _run_git(path, "merge-base", "--is-ancestor", remote_sha, local_sha).returncode == 0:
                return {**base_res, "status": "ahead", "updated": False, "sha": local_sha,
                        "nextPreviewArguments": next_preview, "remoteSha": remote_sha, "message": "本地分支已包含远端最新提交，可直接预演推送。"}
            if _run_git(path, "merge-base", "--is-ancestor", local_sha, remote_sha).returncode == 0:
                new_sha = remote_sha
                mode = "fast_forwarded"
                replayed = 0
            else:
                if _run_git(path, "merge-base", remote_sha, local_sha).returncode:
                    raise HubError("本地与远端没有可确认的共同祖先，请核对远端及完整提交历史。",
                                   code="sync_no_common_base", **base_res)
                has_merges = bool(git(path, "rev-list", "--min-parents=2", f"{remote_sha}..{local_sha}").strip())
                if strategy == "rebase" and not has_merges:
                    commits = [c for c in git(path, "rev-list", "--reverse", "--topo-order",
                                              f"{remote_sha}..{local_sha}").splitlines() if c]
                    tip = remote_sha
                    replayed = 0
                    for c in commits:
                        parent = git(path, "rev-parse", f"{c}^").strip()
                        mt = _run_git(path, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
                                      f"--merge-base={parent}", tip, c)
                        if mt.returncode == 1:
                            from . import commit_guard
                            parts = [x for x in mt.stdout.decode("utf-8", "replace").split("\0") if x]
                            conflicts = parts[1:]
                            loc_info = commit_guard.conflict_details(path, parent, tip, conflicts)
                            sample = commit_guard._format_conflict_sample(conflicts, loc_info["locations"])
                            raise HubError(
                                f"变基同步 {branch} 时在提交 {c[:12]} 遇到冲突（{sample}），未改动工作区。",
                                code="sync_conflict", **base_res, strategy="rebase", failedCommit=c,
                                localSha=local_sha, remoteSha=remote_sha, conflictingFiles=conflicts, **loc_info,
                            )
                        if mt.returncode != 0:
                            raise HubError("内存变基计算失败：" + mt.stderr.decode("utf-8", "replace").strip(),
                                           code="sync_failed", **base_res)
                        tree_oid = mt.stdout.decode("utf-8", "replace").split("\0", 1)[0].strip()
                        if (tree_oid == git(path, "rev-parse", f"{tip}^{{tree}}").strip()
                                and _run_git(path, "diff", "--quiet", parent, c, "--").returncode == 1):
                            # A redundant patch is already present upstream. Preserve commits
                            # that were intentionally empty in the original branch history.
                            continue
                        meta = git(path, "show", "-s", "--format=%an%x00%ae%x00%aI%x00%B", c, "--").rstrip("\n")
                        an, ae, ai, msg = meta.split("\0", 3)
                        tip = git(path, "commit-tree", tree_oid, "-p", tip, "-m", msg,
                                  env={"GIT_AUTHOR_NAME": an, "GIT_AUTHOR_EMAIL": ae, "GIT_AUTHOR_DATE": ai}).strip()
                        replayed += 1
                    new_sha = tip
                    mode = "rebased"
                else:
                    mt = _run_git(path, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
                                  local_sha, remote_sha)
                    if mt.returncode == 1:
                        from . import commit_guard
                        parts = [x for x in mt.stdout.decode("utf-8", "replace").split("\0") if x]
                        conflicts = parts[1:]
                        loc_info = commit_guard.conflict_details(path, local_sha, remote_sha, conflicts)
                        sample = commit_guard._format_conflict_sample(conflicts, loc_info["locations"])
                        raise HubError(
                            f"合并 {remote}/{target} 到 {branch} 时存在冲突（{sample}），未改动工作区。",
                            code="sync_conflict", **base_res, strategy="merge",
                            localSha=local_sha, remoteSha=remote_sha, conflictingFiles=conflicts, **loc_info,
                        )
                    if mt.returncode != 0:
                        raise HubError("内存合并计算失败：" + mt.stderr.decode("utf-8", "replace").strip(),
                                       code="sync_failed", **base_res)
                    tree_oid = mt.stdout.decode("utf-8", "replace").split("\0", 1)[0].strip()
                    msg = f"Merge {remote}/{target} into {branch}"
                    new_sha = git(path, "commit-tree", tree_oid, "-p", local_sha, "-p", remote_sha, "-m", msg).strip()
                    mode = "merged"
                    replayed = 1
            # Computing the new tree and contacting mirrors need no checkout lock.
            # Recheck the starting ref once concurrent local writers have finished.
            with _repository_write_lock(path):
                current = git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).strip()
                if current != local_sha:
                    raise HubError("同步期间本地分支发生变化，请核对新提交后重试。",
                                   code="sync_ref_changed", expectedSha=local_sha, actualSha=current or None, **base_res)
                wt = _checked_out_branches(path).get(branch)
                if not wt:
                    git(path, "update-ref", f"refs/heads/{branch}", new_sha, local_sha)
                else:
                    synced_raw = git(wt, "diff", "--name-only", "--no-renames", "-z", local_sha, new_sha, "--")
                    synced_files = {f for f in synced_raw.split("\0") if f}
                    dirty_items = parse_status(git(wt, "status", "--porcelain=v1", "-z", "-uall"))
                    dirty_paths = {it["path"] for it in dirty_items} | {it["orig"] for it in dirty_items if it.get("orig")}
                    overlap = sorted(synced_files & dirty_paths)
                    if overlap:
                        raise HubError(
                            f"当前工作区在分支 {branch} 上有未提交改动涉及同步文件（{', '.join(overlap[:8])}），"
                            "为保护工作区已中止更新。请先提交改动或改用独立 agent/... 分支。",
                            code="worktree_dirty_overlap", **base_res, overlappingFiles=overlap, computedSha=new_sha,
                        )
                    _apply_sync_worktree(wt, branch, local_sha, new_sha)
        except subprocess.TimeoutExpired:
            raise HubError("获取远端提交超时，请检查连接后重试。", code="sync_fetch_failed", **base_res) from None
        finally:
            _run_git(path, "update-ref", "-d", temp_ref)
        return {
            **base_res,
            "status": mode,
            "updated": new_sha != local_sha,
            "previousSha": local_sha,
            "remoteSha": remote_sha,
            "sha": new_sha,
            "replayedCommits": replayed,
            "nextPreviewArguments": {**next_preview, "expectedSha": new_sha},
            "message": f"已通过 {mode} 将 {remote}/{target} 整合到 {branch}（{local_sha[:12]} → {new_sha[:12]}），可立即重新预演推送。",
        }


def _ensure_upstream(path: str, branch: str, remote: str, target: str) -> bool:
    """After a real push, let the branch track what it was pushed to — only if it tracks nothing yet."""
    if git(path, "config", "--get", f"branch.{branch}.remote", check=False).strip():
        return False
    ok = _run_git(path, "config", f"branch.{branch}.remote", remote).returncode == 0
    ok = ok and _run_git(path, "config", f"branch.{branch}.merge", f"refs/heads/{target}").returncode == 0
    return ok


def git_info(path: str, *, change_offset=0, change_limit=None) -> dict:
    if (type(change_offset) is not int or change_offset < 0 or
            (change_limit is not None and (type(change_limit) is not int or change_limit < 0))):
        raise HubError("变更起始位置和条数都必须为非负整数。", code="invalid_status_page")
    # Background refresh should not lock the index while the user is staging files.
    state = _run_git(path, "--no-optional-locks", "status", "--porcelain=v1", "-z", "-uall",
                     "--branch", "--ahead-behind")
    if state.returncode:
        if b"not a git repository" in state.stderr:
            return {"git": False}
        bare = git(path, "rev-parse", "--is-bare-repository", check=False).strip()
        if not bare:
            return {"git": False}
        if bare == "false":
            raise HubError("无法读取工作区状态：" + state.stderr.decode("utf-8", "replace").strip())
    branch = head = head_sha = upstream_remote = upstream_branch = ""
    branches = []
    for line in git(path, "for-each-ref", "--sort=-committerdate",
                    "--format=%(HEAD)\x1f%(refname:lstrip=2)\x1f%(refname:short)\x1f%(objectname:short)"
                    "\x1f%(objectname)\x1f%(committerdate:relative)\x1f%(upstream:remotename)\x1f%(upstream:remoteref)\x1f%(subject)",
                    "refs/heads", check=False).rstrip("\n").split("\n"):
        if not line:
            continue
        active, full_name, name, sha, full_sha, when, remote_name, remote_ref, subj = line.split("\x1f", 8)
        branches.append({"name": name, "ref": "refs/heads/" + full_name, "sha": sha, "fullSha": full_sha,
                         "when": when, "subject": subj})
        if active == "*":
            branch, head, head_sha = full_name, sha, full_sha
            if remote_ref.startswith("refs/heads/"):
                upstream_remote, upstream_branch = remote_name, remote_ref[len("refs/heads/"):]
    if not branch:  # Detached HEAD and unborn branches have no current refs/heads entry.
        branch = git(path, "branch", "--show-current", check=False).strip()
        head_sha = git(path, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip()
        head = git(path, "rev-parse", "--short", head_sha).strip() if head_sha else ""
    end = state.stdout.find(b"\0")
    header = state.stdout[:end].decode("utf-8", "replace") if end >= 0 else ""
    changes, total = _status_page(state.stdout, offset=change_offset, limit=change_limit, start=end + 1)
    counts = dict(re.findall(r"(ahead|behind) (\d+)", header))
    remote = git(path, "remote", "get-url", "origin", check=False).strip()
    return {"git": True, "branch": branch or "(detached)", "head": head, "headSha": head_sha or None, "branches": branches,
            "upstreamRemote": upstream_remote, "upstreamBranch": upstream_branch,
            "changes": changes, "changeCount": total, "changeOffset": change_offset,
            "nextChangeOffset": change_offset + len(changes) if changes and change_offset + len(changes) < total else None,
            "remote": remote,
            "ahead": int(counts.get("ahead", 0)), "behind": int(counts.get("behind", 0))}


def parse_status(raw: str) -> list[dict]:
    return _status_page(raw.encode("utf-8"))[0]


def _status_page(raw: bytes, *, offset=0, limit=None, start=0) -> tuple[list[dict], int]:
    items, total = [], 0
    while start < len(raw):
        end = raw.find(b"\0", start)
        if end < 0:
            end = len(raw)
        if end - start < 4:
            start = end + 1
            continue
        x, y = chr(raw[start]), chr(raw[start + 1])
        requested = total >= offset and (limit is None or len(items) < limit)
        if requested:
            file = raw[start + 3:end].decode("utf-8", "replace")
        start = end + 1
        orig = None
        if x in "RC" or y in "RC":
            end = raw.find(b"\0", start)
            if end < 0:
                end = len(raw)
            if requested:
                orig = raw[start:end].decode("utf-8", "replace")
            start = end + 1
        if requested:
            items.append({"path": file, "index": x, "worktree": y, "orig": orig, "label": _status_label(x, y)})
        total += 1
    return items, total


def _status_label(x: str, y: str) -> str:
    if x == "?" and y == "?":
        return "新文件"
    c = y if y != " " else x
    return {"M": "修改", "A": "新增", "D": "删除", "R": "重命名", "C": "复制", "U": "冲突"}.get(c, c)


def git_log(path: str, ref: str = "HEAD", n: int = 60, file: str | None = None, *, offset=0) -> list[dict]:
    args = ["log", "--no-show-signature", "--no-patch", "-z", f"--max-count={n}", f"--skip={offset}",
            "--format=%H%x00%h%x00%an%x00%ar%x00%s%x00%D", "--end-of-options", ref, "--"]
    if file:
        args.append(file)
    out = git(path, *args, check=False)
    fields = out.split("\0")
    commits = []
    for i in range(0, len(fields) - 5, 6):
        sha, short, author, when, subject, refs = fields[i:i + 6]
        commits.append({"sha": sha, "short": short, "author": author, "when": when, "subject": subject, "refs": refs})
    return commits


def git_log_page(path: str, ref: str, size: int, offset: int, file=None) -> dict:
    revision = git(path, "rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}", check=False).strip()
    if not revision and ref != "HEAD":
        raise HubError("找不到该历史版本，请刷新分支列表。")
    commits = git_log(path, revision, size + 1, file, offset=offset) if revision else []
    return {"commits": commits[:size], "revision": revision or None, "offset": offset, "hasMore": len(commits) > size}


def git_show_commit(path: str, sha: str, *, file_limit=None) -> dict:
    from . import git_view
    meta = git(path, "show", "--no-show-signature", "-s", "--format=%H%n%an <%ae>%n%ad%n%B",
               "--end-of-options", sha + "^{commit}", "--")
    lines = meta.split("\n")
    sha = lines[0]
    return {"sha": lines[0], "author": lines[1], "date": lines[2],
            "message": "\n".join(lines[3:]).strip(), **git_view.commit_stats(path, sha, file_limit),
            **git_view.patch(path, ["show", "--no-show-signature", "--format=", "--no-color", "--no-ext-diff",
                                    "--no-textconv", "-p", sha, "--"])}


def git_diff_preview(path: str, file: str | None = None, staged: bool = False) -> dict:
    from . import git_view
    args = ["--literal-pathspecs", "diff", "--no-color", "--no-ext-diff", "--no-textconv"]
    head = git(path, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip()
    if file:
        st = git(path, "--literal-pathspecs", "--no-optional-locks", "status", "--porcelain", "--", file, check=False)
        if st.startswith("??") and not staged:
            return git_view.patch(path, [*args, "--no-index", "--", os.devnull, file], no_index=True)
    if staged:
        args.append("--cached")
    if head:
        args.append(head)
    elif not staged:
        # Compare tracked and staged files in an unborn repository with an empty tree.
        args.append(git(path, "hash-object", "-t", "tree", "--stdin", input="").strip())
    args.append("--")
    if file:
        args.append(file)
    view = git_view.patch(path, args)
    if file and not staged and not view["diff"] and head:
        return git_view.patch(path, ["--literal-pathspecs", "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--", file])
    return view


def git_diff(path: str, file: str | None = None, staged: bool = False) -> str:
    return git_diff_preview(path, file, staged)["diff"]


def _checked_out_branches(path: str) -> dict[str, str]:
    out = git(path, "worktree", "list", "--porcelain")
    res, wt = {}, None
    for line in out.splitlines():
        if line.startswith("worktree "):
            wt = line[9:]
        elif line.startswith("branch refs/heads/"):
            res[line[18:]] = wt
    return res


def _commit_checkout(path, branch):
    worktrees = _checked_out_branches(path)
    if branch in worktrees:
        return worktrees[branch]
    # A Windows or case-insensitive shared volume can resolve MAIN to the loose
    # ref for main. Never move that ref behind a peer's checked-out worktree.
    for name, worktree in worktrees.items():
        if name.casefold() == branch.casefold() and (WIN or
                git(path, "config", "--bool", "--get", "core.ignorecase", check=False).strip() == "true"):
            return worktree
    return None


def _no_commit_changes(branch: str, head: str) -> HubError:
    return HubError("所选范围没有可提交的改动。", code="no_changes", branch=branch, head=head or None,
                    committed=False)


def _stage_worktree(path, *args, env, input=None):
    try:
        return git(path, *args, env=env, input=input)
    except HubError as exc:
        if not getattr(_git_extra, "admit_network_write", None):
            raise
        detail = str(exc)
        locked = _git_lock_error(detail, committed=False)
        if locked:
            raise locked from exc
        # Reconnected CIFS handles can return EINVAL from open(2) even when
        # lstat succeeds. Only classify Git's paired diagnostics for one file.
        unreadable = re.search(r"""^error: open\("([^\n]*)"\): Invalid argument\r?\n"""
                               r"""error: unable to index file '\1'\r?$""", detail, re.M)
        if not unreadable:
            raise
        file = unreadable[1]
        hint = "请恢复网络挂载，确认该文件可以读取后，使用相同的 requestId 和原参数重试。"
        raise HubError(f"无法读取网络工程文件 {file}，本次尚未创建提交。{hint}",
                       code="repository_unavailable", committed=False, retryWithSameRequestId=True,
                       files=[file], detail=detail, hint=hint) from exc


def _git_paths(path, args, paths, env):
    # Feeding literal paths on stdin also handles large selections on Windows.
    return _stage_worktree(path, *args, "--pathspec-from-file=-", "--pathspec-file-nul", env=env,
                           input="\0".join(paths) + "\0")


def _commit_ref(path, ref):
    """A missing ref is expected for a new branch. A failed read must stop the writer."""
    result = _run_git(path, "rev-parse", "--verify", "--quiet", "--end-of-options", ref)
    value = result.stdout.decode("ascii", "replace").strip()
    if result.returncode == 0 and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", value):
        return value
    if result.returncode == 1 and not result.stderr.strip():
        return ""
    raise HubError(f"无法读取提交引用 {ref}，请恢复仓库访问后重试。",
                   code="repository_unavailable", committed=False, retryable=True)


def _commit_paths(path, files):
    present, missing = [], []
    for name in files or []:
        try:
            os.lstat(os.path.join(path, name))
        except OSError as exc:
            if (isinstance(exc, (FileNotFoundError, NotADirectoryError))
                    and getattr(exc, "winerror", None) in (None, 2, 3, 267)):
                missing.append(name)
            else:
                raise HubError(f"无法读取所选文件 {name}，请核对网络连接及文件权限。",
                               code="repository_unavailable", committed=False, retryable=True) from exc
        else:
            present.append(name)
    return present, missing


def _unknown_commit(recovery, *, mismatched=False):
    if mismatched:
        return HubError("Git 引用日志包含本次请求的标识，但无法唯一匹配预期提交。请核对提交内容、父提交和说明。",
                        code="commit_outcome_unknown", reason="commit_evidence_mismatch", committed=None,
                        requiresReview=True,
                        branch=recovery["branch"], recovery=recovery,
                        hint="请保留工作区并核对该分支的引用日志及提交钩子，再决定如何处理原改动。")
    return HubError("未能核实本次提交是否写入。请恢复仓库连接后核对原请求。", code="commit_outcome_unknown",
                    committed=None, branch=recovery["branch"], recovery=recovery,
                    hint="连接恢复后请用原请求核实结果。请保留工作树和 Git 引用日志。")


def _git_lock_error(detail, *, committed=None, **context):
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", "replace")
    match = re.search(r"""unable to create ['"]([^\r\n]+?\.lock)['"]: file exists\b""", detail, re.I)
    if not match:
        return None
    path = match[1]
    hint = "请先确认其他 Git 写入是否已结束。若重连后该路径仍被占用，请让仓库管理员核对锁的归属，再用原编号重试。"
    return HubError(f"Git 无法创建已存在的锁文件 {path}。{hint}",
                    code="repository_locked" if committed is False else "commit_outcome_unknown",
                    reason="git_lock_exists", committed=committed, requiresReview=True, retryWithSameRequestId=True,
                    gitLockFile=path, detail=detail.strip(), hint=hint, **context)


def _reconcile_git_failure(path, recovery, stderr):
    try:
        return reconcile_commit(path, recovery)
    except HubError as exc:
        locked = _git_lock_error(stderr, branch=recovery["branch"], candidateSha=recovery.get("candidateSha"))
        if locked and not exc.details.get("requiresReview"):
            raise locked from exc
        raise


def _observed_commit(path, recovery):
    candidate = recovery.get("candidateSha")
    ref = recovery["ref"]
    marker = "project-hub-" + recovery["token"]
    # A rollback can leave the successful write visible only in this exact ref's reflog.
    try:
        if candidate and not _run_git(path, "merge-base", "--is-ancestor", candidate, ref).returncode:
            return candidate
        result = _run_git(path, "log", "-g", "--no-show-signature", "--no-patch", "--format=%H%x00%gs%x00%T%x00%P",
                          "-z", "--extended-regexp", "--grep-reflog=^" + re.escape(marker) + "(: |$)",
                          "--end-of-options", ref, "--")
    except (OSError, subprocess.TimeoutExpired, HubError):
        raise _unknown_commit(recovery) from None
    if result.returncode:
        raise _unknown_commit(recovery)
    fields = result.stdout.decode("utf-8", "replace").split("\0")
    expected = marker if candidate else marker + ": " + recovery["subject"]
    matches = set()
    for sha, action, tree, parents in zip(fields[0::4], fields[1::4], fields[2::4], fields[3::4]):
        if action != expected:
            continue
        # A hook can make its own commit with our environment and subject. Only the
        # prepared contents on the original parent prove a checked-out submission.
        if candidate:
            if sha == candidate:
                matches.add(sha)
        elif tree == recovery.get("expectedTree") and parents.partition(" ")[0] == (recovery["beforeSha"] or ""):
            matches.add(sha)
    if len(matches) == 1:
        return matches.pop()
    if result.stdout:
        raise _unknown_commit(recovery, mismatched=True)
    return None


def _recovered_commit(recovery, sha):
    return {"branch": recovery["branch"], "sha": sha, "created": recovery["created"], "switched": False,
            "recovered": True}


def reconcile_commit(path, recovery, receipt=None):
    """Check historical proof, or finish the original CAS when given a durable pending receipt."""
    if receipt and recovery.get("candidateSha"):
        return publish_prepared_commit(path, recovery, receipt, resuming=True)
    sha = _observed_commit(path, recovery)
    if not sha:
        raise _unknown_commit(recovery)
    return _recovered_commit(recovery, sha)


def _ref_generation(path, ref):
    """Detect advance-and-rollback even when the current object ID again equals the baseline."""
    name = git(path, "rev-parse", "--git-path", "logs/" + ref).strip()
    try:
        with open(os.path.join(path, name), "rb") as log:
            length = log.seek(0, os.SEEK_END)
            log.seek(max(0, length - 4096))
            return ["reflog", length, hashlib.sha256(log.read()).hexdigest()]
    except FileNotFoundError:
        # A repository with reflogs disabled can still have a stable loose ref generation.
        name = git(path, "rev-parse", "--git-path", ref).strip()
        try:
            stat = os.stat(os.path.join(path, name))
        except FileNotFoundError:
            return None
        return ["loose", stat.st_mtime_ns, stat.st_size]


def _prepared_conflict(recovery, reason, tip=None):
    messages = {"receipt_changed": "共享请求回执发生变化", "target_changed": "目标分支已移动",
                "target_history_changed": "无法确认目标分支仍处于准备提交时的历史",
                "branch_checked_out": "目标分支已被工作树检出", "target_symbolic": "目标现在是符号引用",
                "target_unreadable": "无法核对目标分支", "candidate_missing": "无法核实原候选提交",
                "invalid_recovery": "原请求的恢复信息无效"}
    review = reason in ("target_changed", "target_history_changed", "branch_checked_out", "target_symbolic", "invalid_recovery")
    hint = ("请暂停自动重试，对照原候选提交和目标分支，核对改动是否已纳入当前历史。" if review else
            "请核对原候选提交、目标分支和其他工作树。")
    return HubError(f"{messages[reason]}，本次已停止。请核对原请求与分支 {recovery['branch']}。",
                    code="commit_outcome_unknown", reason=reason, committed=None, branch=recovery["branch"],
                    actualHead=tip or None, expectedHead=recovery["beforeSha"], candidateSha=recovery["candidateSha"],
                    requiresReview=review, recovery=recovery, hint=hint)


def publish_prepared_commit(path, recovery, receipt, *, resuming=False):
    """CAS the exact prepared object and the durable request receipt in a single Git transaction."""
    sha, ref = recovery["candidateSha"], recovery["ref"]
    branch, before = recovery["branch"], recovery["beforeSha"] or ""
    oids = [sha, receipt["pendingOid"], receipt["doneOid"]] + ([before] if before else [])
    if (ref != "refs/heads/" + branch or not branch or
            not re.fullmatch(r"refs/project-hub/commit-requests/[0-9a-f]{2}/[0-9a-f]{62}", receipt["receiptRef"]) or
            any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in oids)):
        raise _prepared_conflict(recovery, "invalid_recovery")
    try:
        if _run_git(path, "check-ref-format", ref).returncode:
            raise _prepared_conflict(recovery, "invalid_recovery")
        journal = _commit_ref(path, receipt["receiptRef"])
        if journal == receipt["doneOid"]:
            return reconcile_commit(path, recovery)
        if journal != receipt["pendingOid"]:
            raise _prepared_conflict(recovery, "receipt_changed")
        actual = _commit_ref(path, ref)
        if actual and (resuming or actual != before):
            # A previous attempt may have written the branch while its caller lost the reply.
            found = _observed_commit(path, recovery)
            if found:
                return _recovered_commit(recovery, found)
        if actual != before:
            raise _prepared_conflict(recovery, "target_changed", actual)
        if resuming and actual:
            generation = recovery.get("refGeneration")
            if generation is None or _ref_generation(path, ref) != generation:
                raise _prepared_conflict(recovery, "target_history_changed", actual)
        if _commit_checkout(path, branch):
            raise _prepared_conflict(recovery, "branch_checked_out", actual)
        symbolic = _run_git(path, "symbolic-ref", "--quiet", ref)
        if symbolic.returncode == 0:
            raise _prepared_conflict(recovery, "target_symbolic", actual)
        if actual and symbolic.returncode != 1:
            raise _prepared_conflict(recovery, "target_unreadable", actual)
        if git(path, "cat-file", "-t", sha).strip() != "commit":
            raise _prepared_conflict(recovery, "candidate_missing", actual)
        update = (f"start\noption no-deref\nupdate {ref} {sha} {before or '0' * len(sha)}\n"
                  f"option no-deref\nupdate {receipt['receiptRef']} {receipt['doneOid']} {receipt['pendingOid']}\n"
                  "prepare\ncommit\n")
        _begin_repository_mutation()
        result = _run_git(path, "update-ref", "--stdin", "--create-reflog", "-m", "project-hub-" + recovery["token"],
                          input=update)
        if result.returncode:
            return _reconcile_git_failure(path, recovery, result.stderr)
    except (OSError, subprocess.TimeoutExpired, HubError) as exc:
        if isinstance(exc, HubError) and exc.details.get("code") == "commit_outcome_unknown":
            raise
        # A disconnect can interrupt the reply after either ref has been made durable.
        return reconcile_commit(path, recovery)
    result = {"branch": branch, "sha": sha, "created": recovery["created"], "switched": False}
    if resuming:
        result["recovered"] = True
    return result


def _working_tree_snapshot(path, parent, files, env):
    """Overlay precisely the selected working-tree paths onto a tree without touching the real index."""
    if getattr(_git_extra, "admit_network_write", None) or is_network_worktree(path):
        # A large private index written over CIFS can remain stuck in kernel writeback
        # after reconnection while holding the repository-wide lock.
        from .network_commit import local_worker_directory
        scratch = local_worker_directory()
    else:
        scratch = git(path, "rev-parse", "--absolute-git-dir").strip()
    prefix = getattr(_git_extra, "private_index_prefix", None) or "hub-index-"
    with tempfile.TemporaryDirectory(dir=scratch, prefix=prefix) as directory:
        index_env = {**env, "GIT_INDEX_FILE": os.path.join(directory, "index")}
        # Split-index writes sharedindex.* into the repository even with GIT_INDEX_FILE set.
        options = ["-c", "core.splitIndex=false"]
        git(path, *options, "read-tree", parent or "--empty", env=index_env)
        if files is None:
            _stage_worktree(path, *options, "add", "-A", env=index_env)
        else:
            present, missing = _commit_paths(path, files)
            if present:
                _git_paths(path, [*options, "add", "-A"], present, index_env)
            if missing:
                _git_paths(path, [*options, "rm", "-rf", "--cached", "--ignore-unmatch"], missing, index_env)
                reappeared, _ = _commit_paths(path, missing)
                if reappeared:
                    raise HubError("准备提交期间，原来缺失的文件重新出现，请核对工作区后重试。",
                                   code="commit_source_changed", files=reappeared, committed=False)
        return git(path, *options, "write-tree", env=index_env).strip()


def _check_commit_baseline(path, branch, expected, actual, files, env, check_no_changes):
    from . import commit_guard
    try:
        commit_guard.check(path, branch, expected, actual, files)
    except HubError as exc:
        if check_no_changes and files and actual and exc.details.get("reason") == "overlapping_files":
            tree = _working_tree_snapshot(path, actual, files, env)
            if tree == git(path, "rev-parse", f"{actual}^{{tree}}").strip():
                raise _no_commit_changes(branch, actual) from None
        raise


def _publish_commit_tree(path, branch, tree, parent, existing, message, env, allow_empty, files, expected_head,
                         if_changed, before_publish=None):
    """Publish a captured snapshot with CAS. Replay only the original delta on a concurrent fast-forward."""
    from . import commit_guard
    ref = f"refs/heads/{branch}"
    tip = parent
    expected_ref = existing
    original_sha = None
    for _ in range(8):
        if not allow_empty:
            baseline = (git(path, "rev-parse", f"{tip}^{{tree}}") if tip else
                        git(path, "hash-object", "-t", "tree", "--stdin", input=""))
            if tree == baseline.strip():
                raise _no_commit_changes(branch, expected_ref)
        parents = ["-p", tip] if tip else []
        sha = git(path, "commit-tree", tree, *parents, "-m", message, env=env).strip()
        if original_sha is None:
            original_sha = sha
        recovery = {"branch": branch, "ref": ref, "beforeSha": expected_ref or None, "candidateSha": sha,
                    "created": not expected_ref, "token": uuid.uuid4().hex}
        if before_publish:
            if expected_ref:
                recovery["refGeneration"] = _ref_generation(path, ref)
            receipt = before_publish(recovery)
            if receipt:
                return publish_prepared_commit(path, recovery, receipt)
        try:
            _begin_repository_mutation()
            published = _run_git(path, "update-ref", ref, sha, expected_ref or "0" * len(sha),
                                 "--create-reflog", "-m", "project-hub-" + recovery["token"])
        except (OSError, subprocess.TimeoutExpired, HubError):
            return reconcile_commit(path, recovery)
        if published.returncode == 0:
            return {"branch": branch, "sha": sha, "created": not expected_ref, "switched": False}
        detail = published.stderr.decode("utf-8", "replace").strip()
        locked = _git_lock_error(detail, committed=False, branch=branch)
        if locked:
            raise locked
        # Only an explicit lock/CAS refusal proves this write did not happen.
        # An I/O error (even if the ref currently looks unchanged) is ambiguous.
        if "cannot lock ref" not in detail and "reference already exists" not in detail:
            return reconcile_commit(path, recovery)
        actual = _commit_ref(path, ref)
        if actual == expected_ref:
            raise HubError(f"无法更新分支 {branch}。{detail}", code="commit_ref_update_failed",
                           branch=branch, head=actual or None, committed=False)
        if expected_head is not None:
            try:
                commit_guard.check(path, branch, expected_head, actual, files)
            except HubError as exc:
                if (if_changed and files and exc.details.get("reason") == "overlapping_files"
                        and not commit_guard.changed_files(path, actual, original_sha, files, branch=branch)):
                    raise _no_commit_changes(branch, actual) from None
                raise
        if not (actual and tip) or not commit_guard.is_ancestor(path, branch, tip, actual):
            raise HubError(f"提交期间分支 {branch} 的历史发生变化，请核对最新提交后重试。",
                           code="commit_ref_changed", branch=branch, expectedHead=tip or None,
                           actualHead=actual or None, committed=False)
        checkout = _commit_checkout(path, branch)
        if checkout:
            raise HubError(f"分支 {branch} 已在另一个工作树中检出，请到那里提交。",
                           code="commit_branch_checked_out", branch=branch, worktree=checkout, committed=False)
        merged = commit_guard.run_check(path, branch, parent, actual, "merge-tree", "--write-tree", "--name-only",
                                        "--no-messages", "-z", f"--merge-base={parent}", actual, original_sha,
                                        allow_one=True)
        parts = merged.stdout.decode("utf-8", "replace").split("\0")
        if merged.returncode == 1:
            conflicts = [item for item in parts[1:] if item]
            loc_info = commit_guard.conflict_details(path, parent, actual, conflicts)
            sample = commit_guard._format_conflict_sample(conflicts, loc_info["locations"])
            raise HubError(f"并发提交在 {branch} 上有冲突，请核对这些位置：{sample}。",
                           code="commit_conflict", branch=branch, expectedHead=parent, actualHead=actual,
                           conflictingFiles=conflicts, **loc_info, committed=False)
        tree, expected_ref, tip = parts[0], actual, actual
    raise HubError(f"分支 {branch} 在提交时被持续更新，请核对分支后重试。", code="commit_ref_changed",
                   branch=branch, actualHead=tip, committed=False, retryable=True)


def commit_to_branch(path: str, branch: str, message: str, files: list[str] | None = None,
                     base: str | None = None, author: str | None = None,
                     allow_empty: bool = False, expected_head: str | None = None, if_changed: bool = False,
                     before_publish=None) -> dict:
    """Commit working-tree content to ``branch``.

    * If ``branch`` is the checked-out branch, this is a normal ``git add`` + ``git commit``.
    * Otherwise the snapshot is committed *onto that branch without switching the checkout*,
      using a temporary index. The branch is created from ``base`` (default HEAD) if missing.

    ``files`` limits the commit to those paths (additions, edits and deletions); ``None``
    means the whole working tree (respecting .gitignore).
    """
    if not message.strip():
        raise HubError("提交说明不能为空")
    if not is_git(path):
        raise HubError("该项目还不是 git 仓库，先初始化")
    if branch and git(path, "check-ref-format", "--branch", branch, check=False).strip() == "":
        raise HubError(f"分支名不合法：{branch}")
    current = git(path, "branch", "--show-current").strip()
    branch = branch or current
    if files is not None and (not isinstance(files, list) or not files or
                              not all(isinstance(f, str) and f for f in files)):
        raise HubError("请选择要提交的文件")
    env: dict = {"GIT_LITERAL_PATHSPECS": "1"} if files else {}
    if author:
        m = re.match(r"\s*(.+?)\s*<(.+)>\s*$", author)
        if not m:
            raise HubError("author 格式应为 'Name <email>'")
        env.update(GIT_AUTHOR_NAME=m[1], GIT_AUTHOR_EMAIL=m[2])
    if branch == current:
        from . import commit_guard, push_conflict
        before = _commit_ref(path, "HEAD")
        if expected_head is not None:
            _check_commit_baseline(path, branch, expected_head, before, files, env, if_changed)
        unmerged = push_conflict.unresolved(path, branch)
        if unmerged:
            sample = commit_guard._format_conflict_sample([u["path"] for u in unmerged], unmerged)
            raise HubError(f"工作树仍有未解决的合并冲突（{sample}），请先处理后再提交。",
                           code="unmerged_files", conflictingFiles=[u["path"] for u in unmerged],
                           locations=unmerged, branch=branch, committed=False)
        commit_guard.scan_conflict_markers(path, files)
        present, missing = _commit_paths(path, files)
        _begin_repository_mutation()  # The checked-out branch owns the real index.
        if files is None:
            _stage_worktree(path, "add", "-A", env=env)
        elif present:
            # A path-limited git commit reads the working tree itself. Introduce new paths
            # without replacing another Agent's staged blob when this attempt has no changes.
            _git_paths(path, ["add", "--intent-to-add", "--ignore-removal"], present, env)
        # Git's commit summary names the object it just wrote, even when a post-commit
        # hook or another process has advanced HEAD before the command returns.
        args = ["-c", "core.abbrev=no", "-c", "color.ui=false", "-c", "core.logAllRefUpdates=always",
                "commit", "--no-quiet", "-m", message]
        if allow_empty:
            args.append("--allow-empty")
        # Git uses the first message line and folds ASCII whitespace in reflog actions.
        subject = re.sub(r"[ \t\r\v\f]+", " ", message.lstrip("\r\n").split("\n", 1)[0]).strip()
        recovery = {"branch": branch, "ref": "refs/heads/" + branch if branch else "HEAD",
                    "beforeSha": before or None, "subject": subject, "created": False, "token": uuid.uuid4().hex}
        recovery["expectedTree"] = (git(path, "write-tree", env=env).strip() if files is None else
                                    _working_tree_snapshot(path, before, files, env))
        if before_publish:
            before_publish(recovery)
        env["GIT_REFLOG_ACTION"] = "project-hub-" + recovery["token"]

        def submit(paths):
            if paths is None:
                return _run_git(path, *args, env=env)
            return _run_git(path, *args, "--pathspec-from-file=-", "--pathspec-file-nul",
                            env=env, input="\0".join(paths) + "\0")

        try:
            result = submit(files)
        except (OSError, subprocess.TimeoutExpired, HubError):
            return reconcile_commit(path, recovery)
        if files and missing and not allow_empty and result.returncode and result.stderr.startswith(b"error: pathspec "):
            # Git rejects an already-committed deletion during pathspec validation, before running hooks.
            # Drop only previously tracked, now absent paths. Preserve genuine typos as Git errors.
            head = git(path, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip()
            deleted = {name for name in missing if head and
                       not git(path, "ls-files", f"--with-tree={head}", "-z", "--", name, env=env) and
                       git(path, "rev-list", "-1", head, "--", name, env=env).strip()}
            if deleted:
                remaining = [name for name in files if name not in deleted]
                if not remaining:
                    raise _no_commit_changes(branch, head)
                try:
                    result = submit(remaining)
                except (OSError, subprocess.TimeoutExpired, HubError):
                    return reconcile_commit(path, recovery)
        output = result.stdout.decode("utf-8", "replace")
        if result.returncode:
            detail = result.stderr.decode("utf-8", "replace").strip()
            if result.returncode != 1 and any(x in detail for x in
                    ("Author identity unknown", "unable to auto-detect email address", "Committer identity unknown",
                     "cannot do a partial commit", "cannot lock ref")):
                raise HubError(detail, committed=False)
            if result.returncode != 1:
                return _reconcile_git_failure(path, recovery, result.stderr)
            try:
                observed = _commit_ref(path, recovery["ref"])
            except (OSError, subprocess.TimeoutExpired, HubError):
                return reconcile_commit(path, recovery)
            if observed != before:
                return reconcile_commit(path, recovery)
            if before:
                # Another process can move the branch back to its old value before probing.
                # A readable marker still proves publication; never repeat that write.
                confirmed = _observed_commit(path, recovery)
                if confirmed:
                    return _recovered_commit(recovery, confirmed)
            if not detail and any(line.startswith(("nothing to commit", "no changes added to commit",
                                                   "nothing added to commit")) for line in output.splitlines()):
                raise _no_commit_changes(branch, observed)
            raise HubError(detail or output.strip() or "git commit 失败", committed=False)
        summary = re.search(r"^\[[^\n]+? ([0-9a-f]{40}|[0-9a-f]{64})\](?: |$)", output, re.M)
        if not summary:
            return reconcile_commit(path, recovery)
        return {"branch": branch, "sha": summary[1], "created": False, "switched": False}

    checkout = _commit_checkout(path, branch)
    if checkout:
        raise HubError(f"分支 {branch} 正在工作树 {checkout} 中检出，请使用其实际分支名在该工作树提交。",
                       code="commit_branch_checked_out", branch=branch, worktree=checkout, committed=False)
    exists = _commit_ref(path, f"refs/heads/{branch}")
    parent = exists or _commit_ref(path, f"{base}^{{commit}}" if base else "HEAD")
    if base and not exists and not parent:
        raise HubError(f"基准不存在：{base}")
    if expected_head is not None:
        _check_commit_baseline(path, branch, expected_head, parent, files, env, if_changed and bool(exists))
    from . import commit_guard
    commit_guard.scan_conflict_markers(path, files)
    tree = _working_tree_snapshot(path, parent, files, env)
    return _publish_commit_tree(path, branch, tree, parent, exists, message, env, allow_empty, files,
                                expected_head, if_changed, before_publish)


def checkout(path: str, branch: str, create: bool = False) -> None:
    with _repository_write_lock(path):
        git(path, "switch", *(["-c"] if create else []), branch)


def create_branch(path: str, name: str, base: str = "HEAD") -> None:
    with _repository_write_lock(path):
        git(path, "branch", name, base)


# ------------------------------------------------------------------- files

def safe_join(root: str, rel: str) -> str:
    full = os.path.realpath(os.path.join(root, rel))
    root_real = os.path.realpath(root)
    if os.path.commonpath([full, root_real]) != root_real:
        raise HubError("路径越界")
    return full


def list_files(path: str, ref: str | None = None) -> list[str]:
    """Compatibility response for callers of the original bounded list endpoint."""
    from heapq import nsmallest
    with closing(iter_files(path, ref)) as files:
        return nsmallest(MAX_FILES, files)


def iter_files(path: str, ref: str | None = None, *, query: str = ""):
    """Iterate the full file scope. Git names are NUL-delimited, including newlines in names."""
    needle = query.casefold()
    try:
        versioned = bool(ref) or is_git(path)
    except FileNotFoundError:
        if os.path.exists(os.path.join(path, ".git")):
            raise HubError("找不到 Git，无法读取仓库文件列表") from None
        versioned = False
    if versioned:
        from . import git_view
        args = (["ls-tree", "-r", "--name-only", "-z", "--end-of-options", ref] if ref else
                ["ls-files", "-co", "--exclude-standard", "--deduplicate", "-z"])
        with git_view._output(path, args) as (proc, errors):
            for raw in git_view._fields(proc.stdout):
                name = raw.decode("utf-8", "replace")
                if needle in name.casefold() and (ref or os.path.exists(os.path.join(path, name))):
                    yield name
            git_view._check(proc, errors)
        return
    junction = getattr(os.path, "isjunction", os.path.islink)
    for directory, dirs, names in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")
                         and not (WIN and junction(os.path.join(directory, d))))
        for name in sorted(names):
            rel = os.path.relpath(os.path.join(directory, name), path).replace(os.sep, "/")
            if needle in rel.casefold():
                yield rel


def file_page(path: str, ref: str | None = None, query: str = "", offset: int = 0, limit: int = 300) -> dict:
    from itertools import islice
    if offset < 0 or not 1 <= limit <= 500:
        raise HubError("文件分页参数无效")
    # Keep later pages and file opens on the revision whose names the reader saw.
    revision = git(path, "rev-parse", "--verify", "--end-of-options", ref + "^{}").strip() if ref else None
    with closing(iter_files(path, revision, query=query)) as files:
        rows = list(islice(files, offset, offset + limit + 1))
    return {"files": rows[:limit], "offset": offset, "revision": revision,
            "nextOffset": offset + limit if len(rows) > limit else None}


def read_file(path: str, rel: str, ref: str | None = None) -> dict:
    if ref:
        oid = git(path, "rev-parse", "--verify", "--end-of-options", f"{ref}:{rel}").strip()
        size = int(git(path, "cat-file", "-s", oid))
        if size > MAX_READ:
            return {"path": rel, "binary": False, "tooLarge": True, "size": size, "content": ""}
        r = _run_git(path, "cat-file", "blob", oid)
        if r.returncode:
            raise HubError(r.stderr.decode("utf-8", "replace").strip())
        data = r.stdout
    else:
        full = safe_join(path, rel)
        with open(full, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if size <= MAX_READ:
                data = fh.read(MAX_READ + 1)
                size = max(len(data), os.fstat(fh.fileno()).st_size)
            if size > MAX_READ:
                return {"path": rel, "binary": False, "tooLarge": True, "size": size, "content": ""}
    encoding = _source_encoding(data)
    if b"\0" in data[:8000] and encoding not in ("utf-16-le", "utf-16-be"):
        return {"path": rel, "binary": True, "size": len(data), "content": ""}
    text = data.decode(encoding or "utf-8", errors="replace")
    if encoding in ("utf-16-le", "utf-16-be"):
        text = text[1:]  # the endian-specific decoder preserves the BOM
    newlines = set(re.findall(r"\r\n|\r|\n", text))
    return {"path": rel, "binary": False, "size": len(data), "content": text,
            "version": hashlib.sha256(data).hexdigest(), "editable": bool(encoding) and len(newlines) <= 1}


def _source_encoding(data: bytes) -> str | None:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        enc = "utf-16-le" if data.startswith(b"\xff\xfe") else "utf-16-be"
        try:
            return enc if "\0" not in data.decode(enc) else None
        except UnicodeDecodeError:
            return None
    if b"\0" in data[:8000]:
        return None
    for enc in ("utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8", "gbk"):
        try:
            data.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return None


_save_lock = threading.Lock()


def write_file(path: str, rel: str, content: str, version: str | None = None) -> None:
    full = safe_join(path, rel)
    with _save_lock:
        encoding = "utf-8"
        if version is not None:
            with open(full, "rb") as fh:
                original = fh.read(MAX_READ + 1)
            if hashlib.sha256(original).hexdigest() != version:
                raise HubError("磁盘文件已更改。请先复制编辑内容，再重新打开文件核对。")
            encoding = _source_encoding(original)
            endings = set(re.findall(r"\r\n|\r|\n", original.decode(encoding))) if encoding else set()
            if not encoding or len(endings) > 1:
                raise HubError("此文件请在外部编辑器中保存")
            if endings:
                content = re.sub(r"\r\n|\r|\n", endings.pop(), content)
            if encoding in ("utf-16-le", "utf-16-be"):
                content = "\ufeff" + content
        try:
            data = content.encode(encoding)
        except UnicodeEncodeError as e:
            raise HubError(f"原文件编码 {encoding} 无法表示部分字符，请在外部编辑器中转换编码") from e
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)


def open_in(path: str, target: str, file: str | None = None, line: int | None = None) -> None:
    where = safe_join(path, file) if file else path
    if target == "vscode":
        code = shutil.which("code")
        if not code:
            raise HubError("没找到 VS Code 的 code 命令")
        args = [code, path] + (["-g", f"{where}:{line or 1}"] if file else [])
        subprocess.Popen(args, creationflags=NO_WINDOW, shell=WIN)
    elif target == "explorer":
        if WIN:
            subprocess.Popen(["explorer", f"/select,{where}"] if file else ["explorer", where])
        else:
            subprocess.Popen(["xdg-open", where])
    elif target == "terminal":
        if WIN:
            wt = shutil.which("wt")
            if wt:
                subprocess.Popen([wt, "-d", path])
            else:
                subprocess.Popen(["cmd", "/c", "start", "cmd", "/K", f"cd /d {path}"])
        else:
            subprocess.Popen(["x-terminal-emulator"], cwd=path)
    else:
        raise HubError(f"未知打开方式：{target}")


# ------------------------------------------------------------------ checks

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PROBLEM_PATTERNS = [
    # Python traceback frame:  File "x.py", line 3, in <module>
    re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d{1,9})'),
    # tsc / msbuild:  src/a.ts(3,5): error TS2322: ...
    re.compile(r"^(?:\d{1,9}>)?(?P<file>.+?\.\w+)\((?P<line>\d{1,9})(?:,(?P<col>\d{1,9}))?\):\s*(?P<sev>error|warning)\s*(?P<msg>.*)$", re.I),
    # gcc / eslint-unix / kotlinc / ruff:  file:line:col: message
    re.compile(r"^(?:e: |w: )?(?P<file>(?:[A-Za-z]:)?[^:]+?\.\w+):(?P<line>\d{1,9}):(?:(?P<col>\d{1,9}):?)?\s*(?P<msg>.+)$"),
]
ERROR_HINT = re.compile(r"(error|exception|traceback|failed|fatal|错误|ERR!|cannot find|not found|undefined)", re.I)
CLEAN_SUMMARY = re.compile(r"\b(?:0|no)\s+(?:errors?|exceptions?|failures?|failed)\b", re.I)


class _LogDiagnostics:
    """Parse a stream once, carrying traceback frames between output lines."""
    LIMIT = 512

    def __init__(self, root: str):
        self.root = root
        self.frame = None
        self.items = {}
        self.warning_keys = []
        self.omitted = 0
        self.version = 0
        self.has_error = False

    def feed(self, line: str) -> None:
        s = line.strip()
        if s.startswith("Traceback (most recent call last)"):
            self.frame = None
            return
        js = re.fullmatch(r"(.+\.(?:mjs|cjs|js)):(\d{1,9})", s, re.I)
        if js:
            path = js[1]
            if path.startswith("file://"):
                try:
                    url = urlsplit(path)
                    path = url2pathname(url.path) if url.netloc in ("", "localhost") else ""
                except (ValueError, OSError):
                    path = ""
            file = _rel(path, self.root) if path else None
            self.frame = (file, int(js[2])) if file else None
            return
        for pat in PROBLEM_PATTERNS:
            m = pat.search(s)
            if not m:
                continue
            gd = m.groupdict()
            file = _rel(gd["file"], self.root)
            if file is None:
                return
            if pat is PROBLEM_PATTERNS[0]:
                self.frame = (file, int(gd["line"]))
                return
            msg = gd["msg"].strip()
            if re.match(r"(?:note|info|help|remark)\s*:", msg, re.I):
                return
            sev = (gd.get("sev") or ("warning" if s.startswith("w: ") or re.match(r"warn", msg, re.I) else "error")).lower()
            row, col = int(gd["line"]), int(gd.get("col") or 1)
            break
        else:
            if not self.frame or not re.match(r"^(?:[\w.]*Error|[\w.]*Exception|KeyboardInterrupt|SystemExit)\b", s):
                return
            file, row = self.frame
            self.frame = None
            msg, sev, col = s, "error", 1
        if sev == "error":
            self.has_error = True
        key = (file, row, col, sev, msg if len(msg) <= 1024 else hashlib.sha256(msg.encode()).digest())
        if key in self.items:
            return
        if len(self.items) >= self.LIMIT:
            self.omitted += 1
            if sev != "error" or not self.warning_keys:
                return
            del self.items[self.warning_keys.pop()]
        if sev == "warning":
            self.warning_keys.append(key)
        if len(msg) > 1024:
            msg = msg[:768] + " …（诊断已截断）… " + msg[-224:]
        self.items[key] = {"file": file, "line": row, "col": col, "severity": sev,
                           "message": msg, "source": "run"}
        self.version += 1


def parse_problems(text: str, root: str) -> list[dict]:
    diagnostics = _LogDiagnostics(root)
    for line in text.splitlines():
        diagnostics.feed(ANSI.sub("", line))
    return list(diagnostics.items.values())


def _rel(file: str, root: str) -> str | None:
    f = file.replace("\\", "/")
    if os.path.isabs(file):
        try:
            rel = os.path.relpath(file, root).replace("\\", "/")
            if WIN and rel.startswith("../") and ("~" in file or "~" in root) and not f.startswith("//"):
                rel = os.path.relpath(os.path.realpath(file), os.path.realpath(root)).replace("\\", "/")
        except ValueError:
            return None
        f = rel
    f = os.path.normpath(f).replace("\\", "/")
    return None if f == ".." or f.startswith("../") else f


def _dedupe(probs: list[dict]) -> list[dict]:
    seen, out = set(), []
    for p in probs:
        key = (p["file"], p["line"], p["message"])
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


CHECKABLE = {".py", ".pyw", ".js", ".mjs", ".cjs", ".json"}


def check_files(root: str, files: list[str], stop: threading.Event | None = None,
                *, skipped: dict[str, str] | None = None) -> list[dict]:
    """Fast built-in syntax checks: Python (ruff if installed, else compile), JS (node --check), JSON."""
    probs: list[dict] = []
    if skipped is None:
        skipped = {}
    py = [f for f in files if Path(f).suffix in (".py", ".pyw")]
    js = [f for f in files if Path(f).suffix in (".js", ".mjs", ".cjs")]
    js_files = [f for f in files if Path(f).suffix == ".json"]

    ruff = shutil.which("ruff")
    if py and ruff:
        for chunk in _ruff_batches(py):
            if stop and stop.is_set():
                return probs
            try:
                r = subprocess.run([ruff, "check", "--output-format=json", "--no-cache", "--exit-zero",
                                    "--select", "E9,F63,F7,F82,F401,F811,F821,F841", "--", *chunk],
                                   cwd=root, capture_output=True, creationflags=NO_WINDOW)
                if r.returncode:
                    probs += _compile_py(root, chunk, stop, skipped)
                    continue
                for d in json.loads(r.stdout.decode("utf-8", "replace")):
                    code = d.get("code") or "syntax"
                    sev = "warning" if code in ("F401", "F811", "F841") else "error"
                    probs.append({"file": _rel(d["filename"], root) or d["filename"],
                                  "line": d["location"]["row"], "col": d["location"]["column"],
                                  "severity": sev, "message": f"{code}: {d['message']}",
                                  "source": "ruff"})
            except (OSError, ValueError):
                probs += _compile_py(root, chunk, stop, skipped)
    elif py:
        probs += _compile_py(root, py, stop, skipped)

    node = shutil.which("node")
    if node:
        for f in js:
            if stop and stop.is_set():
                return probs
            r = subprocess.run([node, "--check", f], cwd=root, capture_output=True,
                               creationflags=NO_WINDOW)
            if r.returncode:
                err = r.stderr.decode("utf-8", "replace")
                m = re.search(r":(\d+)\s*$", err.splitlines()[0] if err else "")
                msg = next((ln.strip() for ln in err.splitlines() if "Error" in ln), err.strip()[:200])
                probs.append({"file": f, "line": int(m[1]) if m else 1, "col": 1,
                              "severity": "error", "message": msg, "source": "node"})
    else:
        skipped.update((f, "未找到 Node.js") for f in js)
    for f in js_files:
        if stop and stop.is_set():
            return probs
        full = os.path.join(root, f)
        try:
            with open(full, "rb") as stream:
                raw = stream.read(MAX_READ + 1)
            if len(raw) > MAX_READ:
                skipped[f] = "超过内置检查大小限制"
                continue
            json.loads(raw)
        except RecursionError:
            skipped[f] = "超过内置 JSON 解析深度"
        except ValueError as e:
            if f.endswith(("tsconfig.json", "jsconfig.json")) or "/.vscode/" in f"/{f}":
                skipped[f] = "请用项目工具检查 JSONC"
                continue  # JSONC allowed
            probs.append({"file": f, "line": getattr(e, "lineno", 1), "col": getattr(e, "colno", 1),
                          "severity": "error", "message": f"JSON: {getattr(e, 'msg', e)}",
                          "source": "json"})
        except OSError as exc:
            skipped[f] = str(exc)
    return probs


def _compile_py(root: str, files: list[str], stop, skipped) -> list[dict]:
    out = []
    for f in files:
        if stop and stop.is_set():
            break
        try:
            with Path(root, f).open("rb") as stream:
                src = stream.read(MAX_READ + 1)
            if len(src) > MAX_READ:
                skipped[f] = "超过内置检查大小限制"
                continue
            compile(src, f, "exec", dont_inherit=True)
        except RecursionError:
            skipped[f] = "超过内置 Python 编译深度"
        except SyntaxError as e:
            out.append({"file": f, "line": e.lineno or 1, "col": e.offset or 1, "severity": "error",
                        "message": f"{type(e).__name__}: {e.msg}", "source": "python"})
        except (OSError, ValueError) as exc:
            out.append({"file": f, "line": 1, "col": 1, "severity": "error",
                        "message": str(exc), "source": "python"})
    return out


def _ruff_batches(files):
    # Windows CreateProcess limits command lines in UTF-16 code units.
    batch, size = [], 0
    for name in files:
        width = len(subprocess.list2cmdline([name]).encode("utf-16-le", "surrogatepass")) // 2 + 1
        if batch and (len(batch) == 200 or size + width > 24000):
            yield batch
            batch, size = [], 0
        batch.append(name)
        size += width
    if batch:
        yield batch


def run_check_command(proj: dict, timeout: int = 300) -> tuple[int, str, list[dict]]:
    if not proj.get("check"):
        return 0, "", []
    result = run_once(proj, proj["check"], timeout)
    out = "\n".join(line["t"] for line in result["lines"])
    probs = [{**p, "source": "check"} for p in result["problems"]]
    if result["omittedProblems"]:
        probs.append({"file": "", "line": 0, "col": 0, "severity": "warning", "source": "check",
                      "message": f"诊断展示已达上限，已省略 {result['omittedProblems']} 条诊断输出。"})
    if result["alive"]:
        probs.append({"file": "", "line": 0, "col": 0, "severity": "error",
                      "message": f"检查超过 {timeout} 秒，已停止，未取得完成结果", "source": "check"})
        return 1, out, probs
    return result["code"], out, probs


def full_check(proj: dict, with_command: bool = True) -> dict:
    t0 = time.time()
    files = [f for f in iter_files(proj["path"]) if Path(f).suffix in CHECKABLE]
    skipped = {}
    probs = check_files(proj["path"], files, skipped=skipped)
    output = ""
    if with_command and proj.get("check"):
        _, output, cmd_probs = run_check_command(proj)
        probs += cmd_probs
    checked = len(files) - len(skipped)
    ran_check = bool(with_command and proj.get("check"))
    ok = None
    if any(p["severity"] == "error" for p in probs):
        ok = False
    elif ran_check or (checked and not skipped):
        ok = True
    note = ""
    if ok is None:
        note = "仅完成了部分检查。" if checked else "本次未能执行检查，请设置项目的编译或检查命令。"
    if skipped:
        note += f" 已跳过 {len(skipped)} 个文件：" + "、".join(dict.fromkeys(skipped.values()))
    return {"problems": _dedupe(probs), "files": checked, "seconds": round(time.time() - t0, 2),
            "output": output[-20000:], "ok": ok, "note": note.strip(), "commandRan": ran_check}


def _child_env() -> dict:
    return {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "FORCE_COLOR": "0",
            "NO_COLOR": "1"}


# ----------------------------------------------------------------- watcher

class Watcher:
    """Polls a project's files and re-checks changed ones; keeps the live problem list."""

    def __init__(self, proj: dict):
        self.proj = proj
        self.id = uuid.uuid4().hex
        self.problems: dict[str, list[dict]] = {}
        self.checked_files: set[str] = set()
        self.skipped_files: set[str] = set()
        self.version = 0
        self.last_run = 0.0
        self.state = "starting"
        self._mtimes: dict[str, tuple[int, int]] = {}
        self._stop = threading.Event()
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self, known_version: int | None = None) -> dict:
        with self._lock:
            version, state, checked_at = self.version, self.state, self.last_run
            count = len(self.checked_files)
            result = {"id": self.id, "version": version, "state": state, "checkedAt": checked_at,
                      "files": count, "skipped": len(self.skipped_files)}
            if version == known_version:
                return result
            flat = [p for ps in self.problems.values() for p in ps]
        flat.sort(key=lambda p: (p["severity"] != "error", p["file"], p["line"]))
        return {**result, "problems": flat}

    def _scan(self) -> dict[str, tuple[int, int]]:
        if not os.path.isdir(self.proj["path"]):
            raise HubError("项目目录不存在")
        res = {}
        with closing(iter_files(self.proj["path"])) as files:
            for f in files:
                if self._stop.is_set():
                    break
                if Path(f).suffix in CHECKABLE:
                    try:
                        stat = os.stat(os.path.join(self.proj["path"], f))
                        res[f] = (stat.st_mtime_ns, stat.st_size)
                    except OSError:
                        pass
        return res

    def _apply(self, files: list[str], probs: list[dict], removed: list[str], skipped: dict) -> None:
        with self._lock:
            self.checked_files.update(files)
            self.checked_files.difference_update(removed, skipped)
            self.skipped_files.difference_update(files, removed)
            self.skipped_files.update(skipped)
            for f in files + removed:
                self.problems.pop(f, None)
            for p in probs:
                self.problems.setdefault(p["file"], []).append(p)
            self.version += 1
            self.last_run = time.time()
            self.state = "watching"

    def _loop(self) -> None:
        while not self._stop.is_set():
            delay = 1.5
            try:
                started = time.monotonic()
                mt = self._scan()
                if self._stop.is_set():
                    return
                # Let large traversals leave time for Git, editors and builds on the same disk.
                delay = min(30.0, max(delay, 2 * (time.monotonic() - started)))
                changed = [f for f, m in mt.items() if self._mtimes.get(f) != m]
                removed = [f for f in self._mtimes if f not in mt]
                if changed or removed or not self.last_run:
                    with self._lock:
                        self.state = "checking"
                    skipped = {}
                    probs = check_files(self.proj["path"], changed, self._stop, skipped=skipped)
                    if self._stop.is_set():
                        return
                    self._apply(changed, probs, removed, skipped)
                    self._mtimes = mt
                else:
                    with self._lock:
                        self.state = "watching"
            except Exception as e:  # keep watching even if one round fails
                with self._lock:
                    self.state = f"error: {e}"
            self._stop.wait(delay)


# ------------------------------------------------------------------ runner

class Run:
    """A long-running command with captured output (stdout+stderr merged)."""

    def __init__(self, proj: dict, command: str):
        self.id = uuid.uuid4().hex
        self.proj_id = proj["id"]
        self.root = proj["path"]
        self.command = command
        self.lines: list[dict] = []
        self.log_chars = 0
        self.first_line = 0
        self.diagnostics = _LogDiagnostics(self.root)
        self.stopped = False
        self.finished = threading.Event()
        self.started = time.time()
        self.ended: float | None = None
        self.code: int | None = None
        self._lock = threading.Lock()
        try:
            self.proc = subprocess.Popen(command, shell=True, cwd=self.root, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         env=_child_env(), creationflags=NO_WINDOW, start_new_session=not WIN)
        except OSError as exc:
            raise HubError(f"无法在项目目录 {self.root} 启动命令：{exc}") from exc
        self._eof = threading.Event()
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._wait_exit, daemon=True).start()

    # After the command exits, wait this long for the remaining output before calling it finished.
    # A background child (``start /b``, a daemonised server) can keep the pipe open indefinitely;
    # its later output is still collected, but it must not keep the run "running" or block Stop.
    LOG_GRACE = 2.0

    def _wait_exit(self) -> None:
        code = self.proc.wait()
        self._eof.wait(self.LOG_GRACE)
        with self._lock:
            self.code = code
            self.ended = time.time()
            self.finished.set()

    def _pump(self) -> None:
        assert self.proc.stdout
        stream = self.proc.stdout
        for raw in iter(lambda: stream.readline(16384), b""):
            clipped = len(raw) == 16384 and not raw.endswith(b"\n")
            for enc in ("utf-8", "gbk"):
                try:
                    text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                text = raw.decode("utf-8", "replace")
            text = ANSI.sub("", text.rstrip("\r\n"))
            if clipped:
                text += " …（单行输出已截断）"
            with self._lock:
                self.lines.append({"t": text, "err": bool(ERROR_HINT.search(CLEAN_SUMMARY.sub("", text)))})
                self.log_chars += len(text)
                self.diagnostics.feed(text)
                if len(self.lines) > 20000 or self.log_chars > 4_000_000:
                    drop = max(1, len(self.lines) // 4)
                    self.log_chars -= sum(len(line["t"]) for line in self.lines[:drop])
                    del self.lines[:drop]
                    self.first_line += drop
            # Publish the bounded prefix immediately, even if the tool waits before
            # terminating a long progress line. Keep one cursor position per line.
            if clipped:
                while chunk := stream.readline(16384):
                    if chunk.endswith(b"\n"):
                        break
        self.proc.stdout.close()
        self._eof.set()

    def stop(self) -> None:
        if self.finished.is_set():
            return
        if WIN:
            if self.proc.poll() is None:
                with self._lock:
                    result = subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                                            capture_output=True, creationflags=NO_WINDOW)
                    self.stopped = result.returncode == 0
                    if not self.stopped and self.proc.poll() is None:
                        raise HubError("停止进程失败，请重试")
        else:
            with self._lock:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                    self.stopped = True
                except ProcessLookupError:
                    pass
            if not self.finished.wait(1):
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if not self.finished.wait(5):
            raise HubError("仍在等待进程结束和日志收齐，请稍后重试")

    @property
    def running(self) -> bool:
        return not self.finished.is_set()

    def output(self, start: int = 0, *, tail: int | None = None, known_problems: int | None = None) -> dict:
        with self._lock:
            total = self.first_line + len(self.lines)
            start = min(max(self.first_line, start), total)
            if tail is not None:
                # The desktop console follows the most recent output after a burst.
                # Bound both the number of DOM rows and a batch of unusually long lines.
                lower = max(start, total - tail)
                chars = 0
                start = total
                while start > lower:
                    size = len(self.lines[start - self.first_line - 1]["t"])
                    if chars + size > 96 * 1024:
                        break
                    chars += size
                    start -= 1
            lines = self.lines[start - self.first_line:]
            running, code, ended, stopped = self.running, self.code, self.ended, self.stopped
            exit_problem = bool(code) and not stopped and not self.diagnostics.has_error
            version = 2 * self.diagnostics.version + int(exit_problem)
            problems = None if known_problems == version else list(self.diagnostics.items.values())
            omitted = self.diagnostics.omitted
            failed = bool(code) or self.diagnostics.has_error
        if problems is not None and exit_problem:
            problems.append({"file": "", "line": 0, "col": 0, "severity": "error",
                             "message": f"进程退出码 {code}，详见运行输出", "source": "run"})
        state = "running" if running else "stopped" if stopped else "failed" if failed else "completed"
        return {"id": self.id, "command": self.command, "running": running, "code": code, "state": state,
                "started": self.started, "ended": ended, "stopped": stopped, "lines": lines,
                "from": start, "next": total, "problemsVersion": version, "omittedProblems": omitted,
                **({"problems": problems} if problems is not None else {})}


def run_once(proj: dict, command: str | None = None, timeout: float = 30) -> dict:
    """Run a command for at most ``timeout`` seconds and report output + problems.

    Long-running servers are fine: if still alive at the timeout and no error was seen, the
    result reports ``alive: true`` and the process is stopped.
    """
    cmd = command or proj.get("run")
    if not cmd:
        raise HubError("项目没有配置运行命令，用 --cmd 指定")
    if not math.isfinite(timeout) or timeout < 0 or timeout > threading.TIMEOUT_MAX:
        raise HubError("观察时限须为有效的非负秒数。")
    r = Run(proj, cmd)
    try:
        alive = not r.finished.wait(timeout)
    finally:
        if r.running:
            r.stop()
    out = r.output()
    out["alive"] = alive
    if alive:
        out["state"] = "timeout"
    out["ok"] = (alive or out["code"] == 0) and not any(p["severity"] == "error" for p in out["problems"])
    return out
