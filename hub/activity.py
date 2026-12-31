"""Read local commit evidence across a repository's worktrees, without contacting remotes."""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from graphlib import TopologicalSorter

from . import board, core, worktrees

_MARKER = re.compile(r"project-hub-[0-9a-f]{32}(?::|$)")
_COMMIT = re.compile(r"^(?:commit(?: \([^)]+\))?|cherry-pick|revert):")
_HEAD = re.compile(r"^(?:(?:worktrees/[^/]+|main-worktree)/)?HEAD$")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_CATALOG_SLOT = threading.BoundedSemaphore(1)
_LOCAL = {"GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0"}


def _events(path, limit):
    # One SHA commonly appears on both HEAD and refs/heads/*, or on
    # another worktree's HEAD only. A checkout/fetch is not a new commit.
    budget = max(256, limit * 12)
    result = core._run_git(path, "log", "--walk-reflogs", "--all", f"--max-count={budget + 1}",
                           "--no-patch", "--no-show-signature", "-z", "--date=unix",
                           "--format=%H%x00%h%x00%an%x00%s%x00%gD%x00%gs%x00%P", "--")
    if result.returncode:
        raise core.HubError("无法读取本地 Git 引用日志，请检查仓库及工作树。", code="activity_unavailable")
    fields = result.stdout.decode("utf-8", "replace").split("\0")
    commits, pushes, parents = {}, {}, {}
    for i in range(0, min(len(fields) - 6, budget * 7), 7):
        sha, short, author, subject, selector, action, ancestors = fields[i:i + 7]
        ref, _, stamp = selector.rpartition("@{")
        stamp = stamp.rstrip("}")
        if not _OID.fullmatch(sha) or not stamp.isdecimal():
            continue
        if action == "update by push" and ref.startswith("refs/remotes/") and not ref.endswith("/HEAD"):
            pushes.setdefault(sha, set()).add(ref.removeprefix("refs/remotes/"))
            continue
        branch = ref.startswith("refs/heads/")
        if not branch and not _HEAD.fullmatch(ref):
            continue
        tagged = bool(_MARKER.match(action))
        if not (tagged or _COMMIT.match(action)):
            continue
        parents[sha] = ancestors.split()
        row = commits.setdefault(sha, {
            "sha": sha, "short": short, "author": author[:200], "subject": subject[:500],
            "recordedAt": int(stamp), "source": "git", "branchLogs": [], "headLogs": [],
            "branches": [], "tags": [], "receipts": [], "notes": [],
        })
        if tagged:
            row["source"] = "hub"
        log = row["branchLogs" if branch else "headLogs"]
        name = ref.removeprefix("refs/heads/")
        if name not in log:
            log.append(name)
    # Reflog timestamps have one-second resolution. Across worktrees Git can
    # list a parent before its child in that second. Keep descendants first.
    order = TopologicalSorter({sha: () for sha in commits})
    for sha, before in parents.items():
        for parent in before:
            if parent in commits and commits[parent]["recordedAt"] == commits[sha]["recordedAt"]:
                order.add(parent, sha)
    rows = sorted((commits[sha] for sha in order.static_order()), key=lambda r: -r["recordedAt"])
    for row in rows[:limit]:
        row["pushedTrackingRefs"] = sorted(pushes.get(row["sha"], ()))
    return rows[:limit], len(rows) > limit, len(fields) > budget * 7 + 1


def _refs(path, index):
    if not index:
        return
    # A repository's latest local commit may belong to a different checkout.
    # Use the actual HEAD, never "first branch" or author time as a substitute.
    head = core.git(path, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip()
    for row in index.values():
        row["checkoutSha"] = head or None
        row["atCheckoutHead"] = row["sha"] == head if head else None
    # Ask for exact tips, not branches containing an ancestor. For annotated
    # tags keep the tag object ID as well as the referenced commit.
    result = core._run_git(path, "for-each-ref", "--format=%(objectname)%00%(*objectname)%00%(refname)",
                           *("--points-at=" + oid for oid in index), "refs/heads", "refs/tags")
    if result.returncode:
        raise core.HubError("无法核实当前分支和标签，请刷新轨迹。", code="activity_refs_unavailable")
    for line in result.stdout.decode("utf-8", "replace").rstrip("\n").split("\n"):
        if not line:
            continue
        oid, peeled, name = line.split("\0", 2)
        row = index.get(peeled or oid)
        if row is None:
            continue
        if name.startswith("refs/heads/"):
            row["branches"].append(name.removeprefix("refs/heads/"))
        elif name.startswith("refs/tags/"):
            row["tags"].append({"name": name.removeprefix("refs/tags/"), "object": oid})


def _handoffs(project, index, warnings, reg, related):
    active, history = reg.get("pushPreviews", {}), reg.get("pushPreviewHistory", {})
    if related is None:
        others = (p for p in reg["projects"] if p["id"] in active or p["id"] in history or board.path_for(p).is_file())
        related = worktrees.related(project, others)
    for p in [project, *related]:
        pid = p["id"]
        try:
            for sha, note in board.notes_for(p, index).items():
                index[sha]["notes"].append({"project": pid, "goal": str(note.get("goal") or "")[:600],
                                            "fileCount": len(note.get("files") or [])})
        except (OSError, ValueError, sqlite3.Error, core.HubError):
            warnings.append(f"无法读取 {pid} 的留言板。")
        snapshots = (core._preview_summary(pid, snap) for snap in core._project_previews(reg, pid).values())
        for receipt in [*snapshots, *reversed(history.get(pid, []))]:
            if not receipt or receipt.get("sha") not in index:
                continue
            # Preserve the owning project, exact ID and state of each attempt.
            # Deliberately do not return URLs or reusable push arguments here.
            fields = ("previewId", "branch", "target", "remote", "status", "attemptCount", "closedAt",
                      "createdAt", "previewSource", "closedBy", "supersededBy")
            item = {k: receipt[k] for k in fields if k in receipt}
            index[receipt["sha"]]["receipts"].append({"project": pid, **item})
    for row in index.values():
        row["receipts"].sort(key=lambda r: r.get("closedAt") or r.get("createdAt") or 0, reverse=True)


def _enrich(project, rows, warnings, reg, related=None):
    if not rows:
        return
    index = {row["sha"]: row for row in rows}
    _refs(project["path"], index)
    local_warnings = []
    _handoffs(project, index, local_warnings, reg, related)
    warnings.extend(local_warnings)
    paths = worktrees.locations(project, {log for row in rows for log in row["headLogs"]})
    for row in rows:
        row["project"] = project["id"]
        row["worktrees"] = [{"log": log, "path": paths[log]} for log in row["headLogs"] if log in paths]
        if not row["notes"] and not local_warnings:
            row["boardRecordArguments"] = {"project": "id:" + project["id"], "sha": row["sha"]}
        for tag in row["tags"]:
            tag["checkArguments"] = {"project": "id:" + project["id"], "tag": tag["name"],
                                     "expectedSha": row["sha"], "expectedTagObject": tag["object"]}


def _validate_limit(limit):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise core.HubError("提交轨迹条数需要 1 至 100 的整数。", code="invalid_activity_limit")


def recent(project, limit=20):
    _validate_limit(limit)
    path = project["path"]
    warnings = []
    try:
        with core.git_environment(_LOCAL, deadline=time.monotonic() + 15):
            rows, more, truncated = _events(path, limit)
            _enrich(project, rows, warnings, core.load_registry())
            remotes = core.git(path, "remote").splitlines() if any(row["tags"] for row in rows) else []
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise core.HubError("读取提交轨迹失败，请检查本地仓库后重试。", code="activity_unavailable") from exc
    if truncated:
        warnings.append("仅查看了最近一段引用日志，较早的提交或推送记录可能未显示。")
    return {"project": project["id"], "scope": "repository", "source": "local_reflog", "remotes": remotes,
            "remoteChecked": False, "commits": rows, "hasMore": more, "scanTruncated": truncated,
            "warnings": warnings}


def summary(project):
    """Small opt-in read for catalog clients, without push receipts or write arguments."""
    try:
        with core.git_environment(_LOCAL, deadline=time.monotonic() + 8):
            rows, more, truncated = _events(project["path"], 5)
            _refs(project["path"], {row["sha"]: row for row in rows})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise core.HubError("读取本机提交轨迹超时或失败。", code="activity_unavailable") from exc
    fields = ("sha", "short", "subject", "source", "recordedAt", "branchLogs", "headLogs", "branches",
              "checkoutSha", "atCheckoutHead")
    return {"remoteChecked": False, "scope": "repository", "source": "local_reflog", "hasMore": more,
            "scanTruncated": truncated,
            "commits": [{**{key: row[key] for key in fields}, "tags": [tag["name"] for tag in row["tags"]]}
                        for row in rows]}


def _identify(project, deadline):
    from . import network_commit
    path = project["path"]
    try:
        if time.monotonic() >= deadline:
            return None, "timeout"
        if project.get("networkWorktree") or project.get("networkGitStorage") or network_commit.local_git_network_layout(path):
            return None, "network"
        if not os.path.isdir(path):
            return None, "missing"
        with core.git_environment(_LOCAL, deadline=deadline):
            result = core._run_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir",
                                   "--show-toplevel", timeout=5)
        if result.returncode:
            return None, "not_git" if b"not a git repository" in result.stderr else "unavailable"
        common, root = result.stdout.decode("utf-8", "replace").rstrip("\r\n").splitlines()
        # Prefer a registered primary checkout for links and per-remote checks.
        key = core._path_key(common)
        at_root = core._path_key(root) == core._path_key(path)
        rank = 0 if at_root and core._path_key(os.path.join(root, ".git")) == key else (1 if at_root else 2)
        return key, rank
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except (OSError, ValueError):
        return None, "unavailable"


def catalog(limit=20):
    """An explicit inventory, never run by the normal overview's background poll."""
    _validate_limit(limit)
    if not _CATALOG_SLOT.acquire(blocking=False):
        raise core.HubError("已有汇总任务正在读取提交轨迹，请稍后刷新。", code="activity_busy")
    try:
        return _catalog(core.load_registry(), limit)
    finally:
        _CATALOG_SLOT.release()


def _catalog(reg, limit):
    deadline = time.monotonic() + 30
    groups, skipped, warnings = {}, [], []
    candidates = []
    truncated = more = False
    projects = reg["projects"]

    def scan(group):
        try:
            with core.git_environment(_LOCAL, deadline=deadline):
                return _events(group[0]["path"], limit)
        except (core.HubError, OSError, subprocess.TimeoutExpired):
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        for p, (key, reason) in zip(projects, pool.map(lambda p: _identify(p, deadline), projects)):
            if key is None:
                skipped.append({"project": p["id"], "reason": reason})
            else:
                groups.setdefault(key, []).append((reason, p))
        repos = [[p for _, p in sorted(members, key=lambda pair: pair[0])] for members in groups.values()]
        for group, result in zip(repos, pool.map(scan, repos)):
            if result is None:
                skipped.extend({"project": p["id"], "reason": "unavailable"} for p in group)
                continue
            rows, extra, cut = result
            more |= extra
            truncated |= cut
            candidates.extend((group, row) for row in rows)

    # Only load tag objects, boards and receipts for the displayed repositories.
    candidates.sort(key=lambda pair: -pair[1]["recordedAt"])
    chosen = candidates[:limit]
    pages = {}
    for group, row in chosen:
        row["project"] = group[0]["id"]
        pages.setdefault(group[0]["id"], (group, []))[1].append(row)
    for group, rows in pages.values():
        try:
            with core.git_environment(_LOCAL, deadline=deadline + 5):
                _enrich(group[0], rows, warnings, reg, group[1:])
        except (core.HubError, OSError, subprocess.TimeoutExpired):
            warnings.append(f"{group[0]['id']} 的标签或留言未能核实。")
    if truncated:
        warnings.append("部分仓库只读取了最近一段引用日志。")
    return {"scope": "catalog", "source": "local_reflog", "remoteChecked": False,
            "repositoryCount": len(repos), "skipped": skipped, "warnings": warnings,
            "commits": [row for _, row in chosen], "hasMore": more or len(candidates) > limit,
            "scanTruncated": truncated}


def query(project=None, limit=20, *, all_projects=False):
    if type(all_projects) is not bool or (all_projects and project is not None) or (
            not all_projects and (not isinstance(project, str) or not project)):
        raise core.HubError("请指定一个项目，或单独使用 --all 汇总本地仓库。", code="invalid_activity_scope")
    return catalog(limit) if all_projects else recent(core.find_project(project), limit)


def describe(result):
    lines = ["本地提交轨迹 · 含关联工作树 · 未实时核实远端"]
    for row in result["commits"]:
        source = "Hub" if row["source"] == "hub" else "Git"
        stamp = datetime.fromtimestamp(row["recordedAt"]).strftime("%Y-%m-%d %H:%M")
        lines.append(f"{stamp}  {row['project']}  {source}  {row['sha']}  {row['author']}  {row['subject']}")
        if row.get("atCheckoutHead") is False:
            lines.append(f"  与登记目录当前检出不同  {row['checkoutSha']}")
        for key, title in (("branchLogs", "提交分支"), ("headLogs", "工作树"), ("branches", "分支当前指向"),
                           ("pushedTrackingRefs", "本地推送记录")):
            if row[key]:
                lines.append(f"  {title}  {', '.join(row[key])}")
        for checkout in row.get("worktrees", []):
            lines.append(f"  工作树目录  {checkout['path']}")
        for tag in row["tags"]:
            lines.append(f"  本地标签  {tag['name']}  ·  可用 remote-status --tag 核实")
        for note in row["notes"]:
            lines.append(f"  留言  {note['project']}  {note['goal']}")
        for receipt in row["receipts"]:
            lines.append(f"  回执  {receipt['project']}  {receipt['previewId']}  {receipt['status']}")
    if not result["commits"]:
        lines.append("没有找到可识别的本地提交记录。")
    if result.get("skipped"):
        lines.append(f"跳过 {len(result['skipped'])} 个登记项，具体原因可用 --json 查看。")
    return "\n".join([*lines, *result["warnings"]])
