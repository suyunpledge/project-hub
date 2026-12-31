"""Registry management: overview of all projects, pinning, relocating, pruning, batch edits."""
from __future__ import annotations

import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from . import core


def _quick_status(p: dict) -> dict:
    """Read worktree, latest commit and preferred remote for an overview row."""
    root = p["path"]
    row = {"id": p["id"], "ref": "id:" + p["id"], "name": p["name"], "group": p["group"],
           "tags": p.get("tags", []), "pinned": bool(p.get("pinned")), "path": root,
           "exists": os.path.isdir(root), "git": False}
    if not row["exists"]:
        return row
    row["git"] = None  # Unknown until status succeeds or Git identifies a non-repository.
    try:
        _read_overview_status(row)
    except subprocess.TimeoutExpired:
        row["statusError"] = "读取 Git 状态超时，请稍后刷新。"
    except OSError as exc:
        row["statusError"] = f"无法调用 Git：{exc}"
    return row


def _read_overview_status(row: dict) -> None:
    deadline = time.monotonic() + 10

    def run(*args):
        return core._run_git(row["path"], "--no-optional-locks", *args, timeout=max(0, deadline - time.monotonic()))

    r = run("status", "--porcelain=v2", "--branch", "--ahead-behind",
            "-uno" if os.environ.get("HUB_FAST_STATUS") else "-unormal")
    if r.returncode:
        if b"not a git repository" in r.stderr:
            row["git"] = False
        else:
            row["statusError"] = f"Git 未能读取工作区状态（退出码 {r.returncode}）。"
        return
    row["git"] = True
    row.update(branch="", ahead=0, behind=0, changes=0, upstream=None, trackingSource="local")
    has_commit = True
    # Porcelain v2 quotes newlines inside paths. Only decode its header, then
    # count records in C without creating thousands of throwaway path strings.
    pos = 0
    while r.stdout.startswith(b"# ", pos):
        end = r.stdout.find(b"\n", pos)
        if end < 0:
            end = len(r.stdout)
        line = r.stdout[pos:end].decode("utf-8", "replace").rstrip("\r")
        pos = end + 1
        if line == "# branch.oid (initial)":
            has_commit = False
        elif line.startswith("# branch.oid "):
            row["headSha"] = line[13:]
        elif line.startswith("# branch.head "):
            row["branch"] = line[14:]
        elif line.startswith("# branch.upstream "):
            row["upstream"] = line[18:]
        elif line.startswith("# branch.ab "):
            a, b = line[12:].split()
            row["ahead"], row["behind"] = int(a), -int(b)
    if pos < len(r.stdout):
        row["changes"] = r.stdout.count(b"\n", pos) + int(not r.stdout.endswith(b"\n"))
    if has_commit:
        last = run("log", "-1", "--no-show-signature", "--format=%ct\x1f%s")
        ts, _, subject = last.stdout.decode("utf-8", "replace").strip().partition("\x1f")
        if not last.returncode and ts.isdigit():
            row["lastCommit"] = {"time": int(ts), "subject": subject}
        else:
            row["statusError"] = "未能读取最近一次提交。"
    remotes = run("remote", "-v")
    if remotes.returncode:
        row["statusError"] = f"读取 Git 远端配置失败（退出码 {remotes.returncode}）。"
        return
    for line in remotes.stdout.decode("utf-8", "replace").splitlines():
        name, sep, value = line.partition("\t")
        if sep and (name == "origin" or not row.get("remote")):
            row["remote"] = core._display_url(value.rsplit(" (", 1)[0])
            if name == "origin":
                break


def overview(group: str | None = None, *, verify_ahead=False) -> dict:
    """Status of every registered project: branch, uncommitted changes, ahead/behind, last commit."""
    reg = core.load_catalog()
    projects = reg["projects"]
    if group:
        g = core.find_group(reg, group)
        if not g:
            raise core.HubError(f"找不到分组：{group}")
        projects = [p for p in projects if p["group"] == g["id"]]
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(_quick_status, projects))
    for r in rows:
        pending = core.active_preview_summary(r["id"], warm_only=True)
        if pending:
            r["pendingPush"] = pending
    if verify_ahead:
        from .remote_state import check_overview
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(check_overview, [row for row in rows if row.get("ahead")]))
    rows.sort(key=lambda r: (not r["pinned"], -(r.get("lastCommit") or {}).get("time", 0), r["id"]))
    summary = {
        "projects": len(rows), "missing": sum(not r["exists"] for r in rows),
        "dirty": sum(bool(r.get("changes")) for r in rows), "ahead": sum(bool(r.get("ahead")) for r in rows),
        "behind": sum(bool(r.get("behind")) for r in rows),
        "pendingReviews": sum(bool(r.get("pendingPush")) for r in rows),
        "noRemote": sum(r["git"] is True and not r.get("remote") and not r.get("statusError") for r in rows),
        "notGit": sum(r["exists"] and r["git"] is False for r in rows),
        "unavailable": sum("statusError" in r for r in rows),
    }
    if verify_ahead:
        checks = [row["remoteCheck"] for row in rows if "remoteCheck" in row]
        summary["remoteVerified"] = sum(check["verified"] for check in checks)
        summary["remoteUnknown"] = len(checks) - summary["remoteVerified"]
        summary["diverged"] = sum(any(d["status"] == "diverged" for d in check.get("destinations", []))
                                  for check in checks)
    return {"summary": summary, "projects": rows, "seconds": round(time.time() - t0, 2)}


def set_pinned(refs: list[str], pinned: bool) -> list[str]:
    ids = []
    with core.transaction() as reg:
        for ref in refs:
            p = core._resolve_project(reg["projects"], ref)
            p["pinned"] = bool(pinned)
            ids.append(p["id"])
    return ids


def relocate(ref: str, new_path: str) -> dict:
    """Point a registration at the folder's new location (project moved or renamed on disk)."""
    full = os.path.abspath(os.path.expanduser(new_path))
    if not os.path.isdir(full):
        raise core.HubError(f"目录不存在：{full}")
    key = core._path_key(full)
    with core.transaction() as reg:
        p = core._resolve_project(reg["projects"], ref)
        other = next((o for o in reg["projects"] if o is not p and core._registered_path_key(o) == key), None)
        if other:
            raise core.HubError(f"该目录已登记为项目 {other['id']}", code="path_taken", project=other["id"])
        network = core.is_network_worktree(full, resolved=key)
        from .network_commit import local_git_network_layout
        metadata = {} if network else local_git_network_layout(full)
        if (p.get("networkGitStorage") and not network and not metadata and
                os.path.normcase(os.path.normpath(full)) == os.path.normcase(os.path.normpath(p["path"]))):
            raise core.HubError("共享 Git 管理目录当前不可用，请先恢复原挂载。", code="repository_unavailable")
        if not network and p.get("networkWorktree") and (p.get("networkPath") == key or
                os.path.normcase(os.path.normpath(full)) == os.path.normcase(os.path.normpath(p["path"]))):
            raise core.HubError("原网络挂载当前不可用。请恢复连接后再重新定位此目录。", code="repository_unavailable")
        p["path"] = full
        p.pop("gitCommonDir", None)
        p.pop("networkGitStorage", None)
        if network:
            git_root = core._network_git_root(full, key)
            if git_root:
                p["networkGitRoot"] = git_root
            elif key != p.get("networkPath"):
                p.pop("networkGitRoot", None)
            p["networkWorktree"] = True
            p["networkPath"] = key
        else:
            p.pop("networkWorktree", None)
            p.pop("networkPath", None)
            p.pop("networkGitRoot", None)
            p.update(metadata)
        # a pending push preview was reviewed against the old folder
        reg.get("pushPreviews", {}).pop(p["id"], None)
        return p


def prune(dry_run: bool = True) -> dict:
    """List (or remove) registrations whose folder no longer exists."""
    if dry_run:
        reg = core.load_registry()
        gone = [p for p in reg["projects"] if not os.path.isdir(p["path"])]
        return {"removed": [], "missing": [{"id": p["id"], "path": p["path"]} for p in gone], "dryRun": True}
    with core.transaction() as reg:
        gone = [p for p in reg["projects"] if not os.path.isdir(p["path"])]
        ids = {p["id"] for p in gone}
        reg["projects"] = [p for p in reg["projects"] if p["id"] not in ids]
        for key in ("pushPreviews", "pushPreviewHistory"):
            for pid in ids:
                reg.get(key, {}).pop(pid, None)
    return {"removed": sorted(ids), "missing": [], "dryRun": False}


def batch(refs: list[str], group: str | None = None, add_tags: list[str] | None = None,
          remove_tags: list[str] | None = None, pinned: bool | None = None) -> list[str]:
    """Apply group / tag / pin changes to many projects in one registry transaction."""
    if not refs:
        raise core.HubError("请选择项目")
    adds = [t.strip() for t in add_tags or [] if t.strip()]
    removes = {t.strip().casefold() for t in remove_tags or [] if t.strip()}
    ids = []
    with core.transaction() as reg:
        targets = [core._resolve_project(reg["projects"], r) for r in refs]
        gid = core.ensure_group(reg, group) if group else None
        for p in targets:
            if gid:
                p["group"] = gid
            if adds or removes:
                labels = {t.casefold(): t for t in p.get("tags", []) if t.casefold() not in removes}
                for t in adds:
                    labels.setdefault(t.casefold(), t)
                p["tags"] = list(labels.values())
            if pinned is not None:
                p["pinned"] = bool(pinned)
            ids.append(p["id"])
    return ids
