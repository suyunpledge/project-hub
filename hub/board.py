"""Per-project local handoff notes, kept outside the source checkout."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import deque
from datetime import datetime, timezone

from . import core, push_lock


def path_for(project):
    key = project.get("boardKey") or os.path.normcase(project["path"])
    digest = hashlib.sha256((project["id"] + "\0" + key).encode()).hexdigest()
    return core.DATA_DIR / "boards" / digest / "留言板.jsonl"


def ensure(project):
    path = path_for(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch(exist_ok=True)
    return path


def read(project):
    try:
        with core._reg_lock, core._file_lock():
            path = ensure(project)
            with path.open(encoding="utf-8") as stream:
                entries = [json.loads(line) for line in deque(stream, maxlen=20) if line.strip()]
    except (ValueError, OSError) as exc:
        raise core.HubError(f"无法读取留言板 {path_for(project)}：{exc}") from exc
    return {"path": str(path), "entries": entries}


def record(project, sha, goal=None, *, branch=None):
    if not isinstance(sha, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha):
        raise core.HubError("请提供已提交的完整 SHA。")
    root = project["path"]
    if goal is not None and (not isinstance(goal, str) or not goal.strip()):
        raise core.HubError("留言目标不能为空。")
    if core.git(root, "cat-file", "-t", sha, check=False).strip() != "commit":
        raise core.HubError("项目中没有这笔提交，请核对 SHA。")
    meta = core.git(root, "show", "-s", "--format=%P%x00%B", sha, "--").rstrip("\n")
    parents, message = meta.split("\0", 1)
    refs = [parents.split()[0], sha] if parents else ["--root", sha]
    files = core.git(root, "diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", "-z", *refs, "--")
    entry = {"sha": sha, "time": datetime.now(timezone.utc).isoformat(), "goal": goal or message,
             "files": files.rstrip("\0").split("\0") if files else []}
    if branch is not None:
        entry["branch"] = branch
    try:
        return _append(project, entry)
    except (ValueError, OSError) as exc:
        raise core.HubError(f"无法写入留言板 {path_for(project)}：{exc}") from exc


def _append(project, entry):
    with core._reg_lock, core._file_lock():
        path = ensure(project)
        # Replace atomically: a stopped writer leaves either the old board or the complete note.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            name = temp.name
        try:
            with path.open("rb") as src, open(name, "wb") as dst:
                for line in src:
                    if not line.strip():
                        continue
                    previous = json.loads(line)
                    if not isinstance(previous, dict):
                        raise core.HubError("留言板应为每行一条 JSON 对象。")
                    if previous.get("sha") == entry["sha"]:
                        return {"path": str(path), "recorded": True}
                    dst.write(line if line.endswith(b"\n") else line + b"\n")
                dst.write((json.dumps(entry, ensure_ascii=False) + "\n").encode())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
    return {"path": str(path), "recorded": True}


def commit(project, branch, message, files=None, base=None, author=None, allow_empty=False, *, goal=None):
    if goal is not None and (not isinstance(goal, str) or not goal.strip()):
        raise core.HubError("留言目标不能为空。")
    project_ref = "id:" + project["id"]
    path = path_for(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with push_lock.acquire(path.with_suffix(".lock"), wait=True):
            result = core.commit_to_branch(project["path"], branch, message, files, base, author, allow_empty)
            try:
                note = record(project, result["sha"], goal, branch=result["branch"])
                note["message"] = "已记录提交目标和改动范围，请打开项目留言板查看。"
            except (OSError, ValueError, core.HubError) as exc:
                note = {"path": str(path), "recorded": False, "message": f"提交已成功，留言未保存：{exc}。请按 SHA 补记留言。"}
                note["retryArguments"] = {"project": project_ref, "sha": result["sha"], "goal": goal or message}
    except push_lock.PushBusy as exc:
        raise core.HubError("项目正在提交，请稍后重试。") from exc
    receipt = {**result, "board": {**note, "openArguments": {"project": project_ref}}}
    if result["branch"]:
        receipt["nextPreviewArguments"] = {"project": project_ref, "branch": result["branch"],
                                           "dryRun": True, "expectedSha": result["sha"]}
    else:
        receipt["nextPreviewArguments"] = None
        receipt["nextPreviewHint"] = "提交位于分离的 HEAD。请先为这笔提交建立分支，再用此 SHA 预演推送。"
    return receipt
