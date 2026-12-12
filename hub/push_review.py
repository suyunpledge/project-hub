"""Review local Git objects and remote tips captured by a particular push preview."""
from __future__ import annotations

import sqlite3
import subprocess
import threading
import time
from concurrent.futures import Future

from . import board, core, git_view, push_conflict, push_preview


def _compare(path: str, base: str | None, sha: str, *, file_limit=80, commit_limit=30) -> dict:
    if base == sha:
        return {"commitCount": 0, "fileCount": 0, "commits": [], "files": []}
    revision = f"{base}..{sha}" if base else sha
    count = int(core.git(path, "rev-list", "--count", revision, "--"))
    return {"commitCount": count, "commits": core.git_log(path, revision, commit_limit),
            **git_view.range_stats(path, base, sha, file_limit)}


def board_goal(project: dict, sha: str) -> dict:
    """An older release branch may have a note outside the board's recent activity window."""
    try:
        entry = board.find_entry(project, sha)
        if entry and entry.get("goal"):
            return {"boardGoal": entry["goal"]}
    except (OSError, ValueError, sqlite3.Error, core.HubError):
        pass
    return {}


def _comparisons(path, tips, sha, **limits):
    """Compare once per unique remote base, shared by the Agent and the review page."""
    comparisons = []
    for tip in dict.fromkeys(tips):
        try:
            data = _compare(path, tip, sha, **limits)
        except core.HubError as exc:
            data = {"error": f"无法读取此预演的本地提交差异：{exc}"}
        comparisons.append({"base": tip, **data})
    return comparisons


def preflight(project: dict, path: str, sha: str, tips: list[str | None], urls: list[str],
              up_to_date: bool, *, source: str) -> dict:
    """Summarize the pinned changes and the capabilities of this caller without network I/O."""
    from . import github
    auth = github.push_auth_info(urls)
    auth["source"] = source
    auth["requiresReview"] = source == "mcp" and not auth["agentPushAllowed"]
    summary = {"authorization": auth, **board_goal(project, sha)}
    comparisons = _comparisons(path, tips, sha, file_limit=25, commit_limit=8)
    if len(comparisons) == 1:
        summary.update({k: v for k, v in comparisons[0].items() if k != "base"})
    else:
        for item in comparisons:
            item["destinations"] = [core._display_url(url) for url, tip in zip(urls, tips) if tip == item["base"]]
        summary["comparisons"] = comparisons
    st = core._run_git(path, "--no-optional-locks", "status", "--porcelain=v1", "-z", "-uall")
    if st.returncode == 0:
        dirty, count = core._status_page(st.stdout, limit=15)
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
    elif auth["requiresReview"]:
        summary["nextAction"] = "request_human_review"
        summary["guidance"] = "请将 reviewUrl 交给审核人；桌面尚未启动时，用 desktopArguments 打开。"
    elif source == "cli":
        summary["nextAction"] = "confirm_or_review"
        summary["guidance"] = "命令行按本机 Git 凭据推送。核对目标后，仅需传项目和 --preview-id。GitHub 授权状态适用于 MCP Agent。"
    else:
        summary["nextAction"] = "confirm_or_review"
        summary["guidance"] = ("核对 preflight 提交和文件范围无误后，若用户已要求直接推送，可传入 pushArguments 执行；"
                               "若需人工审核，请将 reviewUrl 交给审核人；桌面尚未启动时，用 desktopArguments 打开。")
    return summary


def lookup(pid: str, preview_id: str | None) -> tuple[dict | None, dict | None]:
    """Resolve an active ID or its closed receipt, without caching the full history."""
    saved = core.active_preview_snapshot(pid, preview_id)
    if saved or preview_id is None:
        return saved, None
    reg = core.load_registry()
    _, saved = core._find_preview(reg, pid, preview_id)
    if saved:
        return saved, None
    history = reg.get("pushPreviewHistory", {}).get(pid, [])
    return None, next((row for row in reversed(history) if row.get("previewId") == preview_id), None)


def _read_once(project: dict, preview_id: str | None = None, *, status_only: bool = False) -> dict:
    pid = project["id"]
    saved, receipt = lookup(pid, preview_id)
    if not saved:
        if preview_id is None:
            return {"project": pid, "status": "empty"}
        if receipt:
            return {"project": pid, **receipt}
        raise core.HubError("该项目没有此预演编号，请核对项目和编号。", code="preview_unknown")
    summary = {k: saved[k] for k in ("project", "previewId", "branch", "remote", "target", "sha")}
    summary.update(push_preview.audit(saved))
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
    comparisons = _comparisons(project["path"], saved["tips"], saved["sha"])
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
            saved = core.active_preview_snapshot(project["id"], token) or {}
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
        active = core.active_preview_summary(pid, preview_id=preview_id)
        if not active or active["previewId"] != preview_id or active["status"] != "pending":
            current = _read_once(project, preview_id, status_only=True)
