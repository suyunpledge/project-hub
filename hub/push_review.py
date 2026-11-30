"""Review local Git objects and remote tips captured by a particular push preview."""
from __future__ import annotations

from . import core, push_preview


def _compare(path: str, base: str | None, sha: str) -> dict:
    if base == sha:
        return {"commitCount": 0, "fileCount": 0, "commits": [], "files": []}
    revision = f"{base}..{sha}" if base else sha
    # A missing destination branch is compared with an empty tree in this repository's object format.
    tree = base or core.git(path, "hash-object", "-t", "tree", "--stdin", input="").strip()
    count = int(core.git(path, "rev-list", "--count", revision, "--"))
    entries = core.git(path, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                       "--numstat", "-z", tree, sha, "--").rstrip("\0")
    rows = entries.split("\0") if entries else []
    files = []
    for row in rows[:80]:
        added, deleted, name = row.split("\t", 2)
        files.append({"path": name, "added": added, "deleted": deleted})
    return {"commitCount": count, "commits": core.git_log(path, revision, 30),
            "fileCount": len(rows), "files": files}


def read(project: dict, preview_id: str | None = None, *, status_only: bool = False) -> dict:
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
    return {**summary, **push_preview.handoff(saved),
            "destinations": push_preview.destination_plan(saved), "comparisons": comparisons}
