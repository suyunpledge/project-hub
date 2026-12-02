"""Check the target branch against the revision an Agent actually reviewed."""
from __future__ import annotations

import os
import re
import subprocess

from . import core


def run_check(path, branch, expected, actual, *args, allow_one=False):
    """Return a conclusive Git result before publishing any branch update."""
    try:
        result = core._run_git(path, *args)
    except (OSError, subprocess.TimeoutExpired) as exc:
        detail = str(exc)
    else:
        if result.returncode == 0 or (allow_one and result.returncode == 1 and not result.stderr.strip()):
            return result
        detail = result.stderr.decode("utf-8", "replace").strip() or f"Git 退出码 {result.returncode}"
    hint = "请核对仓库连接和 Git 错误详情，恢复后使用原请求重试。"
    raise core.HubError(f"无法完成 Git 提交前检查（{args[0]}）。{hint}", code="repository_unavailable",
                        committed=False, retryable=True, retryWithSameRequestId=True, branch=branch,
                        expectedHead=expected, actualHead=actual or None, detail=detail, hint=hint)


def is_ancestor(path, branch, expected, actual):
    return run_check(path, branch, expected, actual, "merge-base", "--is-ancestor", expected, actual,
                     allow_one=True).returncode == 0


def check(path, branch, expected, actual, files):
    if not isinstance(expected, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", expected):
        raise core.HubError("expectedHead 需要工作开始时的完整提交 SHA。", code="invalid_expected_head")
    expected = expected.lower()
    if expected == actual:
        return
    details = {"code": "commit_conflict", "branch": branch, "expectedHead": expected,
               "actualHead": actual or None, "committed": False}
    if not actual or run_check(path, branch, expected, actual, "rev-parse", "--verify", "--quiet",
                               expected + "^{commit}", allow_one=True).stdout.strip() != expected.encode("ascii"):
        raise core.HubError("无法核实提交基线或当前分支，请刷新分支状态。", reason="baseline_unavailable", **details)
    if not is_ancestor(path, branch, expected, actual):
        raise core.HubError("目标分支历史已改变，请重新核对基线和待提交文件。",
                            reason="history_changed", **details)
    if not files:
        raise core.HubError("目标分支已有新提交。请核对工作区，或列出本次要提交的文件。",
                            reason="whole_tree_changed", **details)
    overlap = changed_files(path, expected, actual, files, branch=branch)
    if overlap:
        sample = "、".join(overlap[:8])
        raise core.HubError(f"其他提交已改动本次选中的文件（{sample}）。请核对后再提交。",
                            reason="overlapping_files", conflictingFiles=overlap, **details)


def changed_files(path, before, after, files, *, branch=None):
    # Also catch a tracked file replaced by a directory, or a directory by a file.
    # No pathspec on the Git command line, so large selections work on Windows.
    ignore_case = (os.path.normcase("A") == os.path.normcase("a") or
                   run_check(path, branch, before, after, "config", "--bool", "--get", "core.ignorecase",
                             allow_one=True).stdout.strip() == b"true")

    def path_key(name):
        name = os.path.normpath(name)
        return name.casefold() if ignore_case else name

    prefix = run_check(path, branch, before, after, "rev-parse", "--show-prefix").stdout.decode(
        "utf-8", "replace").rstrip("\r\n")
    try:
        selected = {path_key(os.path.join(prefix, os.path.relpath(os.path.join(path, f), path))) for f in files}
    except ValueError as exc:
        raise core.HubError("所选文件必须位于项目工作区内。", code="invalid_commit_paths") from exc
    ancestors = {parent for name in selected for parent in _parents(name)}
    changed = run_check(path, branch, before, after, "diff", "--name-only", "--no-renames", "--no-relative", "-z",
                        before, after, "--").stdout.decode("utf-8", "replace")
    overlap = []
    for name in changed.split("\0"):
        if not name:
            continue
        key = path_key(name)
        if (key in selected or key in ancestors or "." in selected
                or any(parent in selected for parent in _parents(key))):
            overlap.append(name)
    return overlap


def _parents(name):
    parent = os.path.dirname(name)
    while parent and parent != name:
        yield parent
        name, parent = parent, os.path.dirname(parent)
