"""Review local Git objects and remote tips captured by a particular push preview."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from concurrent.futures import Future

from . import board, core, push_conflict, push_preview


def _compare(path: str, base: str | None, sha: str, *, file_limit=80, commit_limit=30) -> dict:
    if base == sha:
        return {"commitCount": 0, "fileCount": 0, "commits": [], "files": []}
    revision = f"{base}..{sha}" if base else sha
    # A missing destination branch is compared with an empty tree in this repository's object format.
    tree = base or core.git(path, "hash-object", "-t", "tree", "--stdin", input="").strip()
    count = int(core.git(path, "rev-list", "--count", revision, "--"))
    entries = core.git(path, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                       "--numstat", "-z", tree, sha, "--").rstrip("\0")
    rows = entries.split("\0") if entries else []
    removed = set(core.git(path, "diff", "--no-renames", "--diff-filter=D", "--name-only", "-z",
                           tree, sha, "--").split("\0")) if base and rows else set()
    files = []
    for row in rows[:file_limit]:
        added, deleted, name = row.split("\t", 2)
        files.append({"path": name, "added": added, "deleted": deleted,
                      "revision": base if name in removed else sha})
    return {"commitCount": count, "commits": core.git_log(path, revision, commit_limit),
            "fileCount": len(rows), "files": files}


def board_goal(project: dict, sha: str) -> dict:
    """An older release branch may have a note outside the board's recent activity window."""
    path = board.path_for(project)
    try:
        if not path.is_file():
            return {}
        with core._reg_lock, core._file_lock(), path.open(encoding="utf-8") as stream:
            for line in stream:
                if sha not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("sha") == sha and entry.get("goal"):
                    return {"boardGoal": entry["goal"]}
    except (OSError, UnicodeError, core.HubError):
        pass
    return {}


def _read_once(project: dict, preview_id: str | None = None, *, status_only: bool = False) -> dict:
    pid = project["id"]
    reg = core.load_registry()
    saved = reg.get("pushPreviews", {}).get(pid)
    if not saved or (preview_id is not None and saved["previewId"] != preview_id):
        if preview_id is None:
            return {"project": pid, "status": "empty"}
        for receipt in reversed(reg.get("pushPreviewHistory", {}).get(pid, [])):
            if receipt["previewId"] == preview_id:
                return {"project": pid, **receipt}
        raise core.HubError("该项目没有此预演编号，请核对项目和编号。", code="preview_unknown")
    summary = {k: saved[k] for k in ("project", "previewId", "branch", "remote", "target", "sha")}
    if "replacesPreviewId" in saved:
        summary["replacesPreviewId"] = saved["replacesPreviewId"]
    expires = saved.get("createdAt", 0) + core.PREVIEW_TTL
    if core.preview_expired(saved):
        if preview_id is None:
            return {"project": pid, "status": "empty"}
        return {**summary, "status": "expired"}
    if stale := saved.get("stale"):
        return {**summary, "status": "stale", "conflict": stale["details"]["conflict"],
                "pushUrls": saved["pushUrls"], "destinations": push_preview.destination_plan(saved)}
    summary.update(status="reconcile" if saved.get("attempted") else "pending",
                   expiresAt=None if saved.get("attempted") else expires)
    delivery = core.preview_delivery(saved)
    if delivery:
        summary["delivery"] = delivery
    if status_only:
        return summary
    comparisons = []
    for tip in dict.fromkeys(saved["tips"]):
        try:
            data = _compare(project["path"], tip, saved["sha"])
        except core.HubError as exc:
            data = {"error": f"无法读取此预演的本地提交差异：{exc}"}
        comparisons.append({"base": tip, **data})
    return {**summary, **push_preview.handoff(saved), **board_goal(project, saved["sha"]),
            "destinations": push_preview.destination_plan(saved), "comparisons": comparisons}


_probe_lock = threading.Lock()
_probes = {}


def _start_probe(project, token):
    """A slow mirror must not hold up receipt polling or the caller's wait deadline."""
    key = (project["path"], token)
    with _probe_lock:
        if key in _probes:
            return _probes[key]
        if len(_probes) >= 4:
            return None
        future = _probes[key] = Future()

    def inspect():
        try:
            saved = core.load_registry().get("pushPreviews", {}).get(project["id"], {})
            error = None
            if saved.get("previewId") == token and not saved.get("attempted") and not saved.get("stale"):
                error = push_conflict.inspect(project, saved)
            future.set_result(error)
        except Exception as exc:
            future.set_exception(exc)
        finally:
            with _probe_lock:
                del _probes[key]

    threading.Thread(target=inspect, daemon=True).start()
    return future


def read(project: dict, preview_id: str | None = None, *, status_only: bool = False,
         wait_seconds: float = 0.0, cancelled=None) -> dict:
    if not isinstance(wait_seconds, (int, float)) or isinstance(wait_seconds, bool) or not 0 <= wait_seconds <= 120:
        raise core.HubError("waitSeconds 需为 0 到 120 之间的秒数。", code="invalid_wait_seconds")
    if wait_seconds <= 0 or preview_id is None:
        return _read_once(project, preview_id, status_only=status_only)
    pid = project["id"]
    deadline = time.monotonic() + float(wait_seconds)
    next_conflict_probe = time.monotonic() + 2.0
    probe = None
    current = _read_once(project, preview_id, status_only=True)
    while True:
        if current["status"] != "pending":
            return current if status_only else _read_once(project, preview_id, status_only=False)
        now = time.monotonic()
        if now >= deadline or (cancelled is not None and cancelled.is_set()):
            return current if status_only else _read_once(project, preview_id, status_only=False)
        if probe is not None and probe.done():
            try:
                err = probe.result()
                if err and err.details.get("code") == "preview_stale":
                    with core._project_push_lock(pid, wait=False):
                        core._invalidate_preview(pid, preview_id, err)
                    return _read_once(project, preview_id, status_only=status_only)
                if err and err.details.get("conflict"):
                    latest = _read_once(project, preview_id, status_only=status_only)
                    if latest["status"] == "pending":
                        latest["conflict"] = err.details["conflict"]
                    return latest
            except (core.HubError, OSError, subprocess.TimeoutExpired):
                pass
            probe = None
        if probe is None and now >= next_conflict_probe:
            probe = _start_probe(project, preview_id)
            next_conflict_probe = now + 3.0
        time.sleep(min(0.45, max(0, deadline - time.monotonic())))
        # Pending previews are immutable. Read full receipts only when this ID changes state.
        active = core.active_preview_summary(pid)
        if not active or active["previewId"] != preview_id or active["status"] != "pending":
            current = _read_once(project, preview_id, status_only=True)
