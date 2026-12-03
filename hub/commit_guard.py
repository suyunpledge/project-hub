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


def advanced_generation(path, proof, tip):
    """Verify the reflog and Git's first-parent graph before reusing a captured delta."""
    from . import reflog

    before = proof["beforeSha"]
    if not (before and tip):
        raise core._prepared_conflict(proof, "target_history_changed", tip)
    log_path = core.git(path, "rev-parse", "--git-path", "logs/" + proof["ref"]).strip()
    try:
        steps, generation = reflog.forward_updates(os.path.join(path, log_path), proof.get("refGeneration"), before)
    except reflog.HistoryLimitExceeded:
        raise core._prepared_conflict(proof, "history_verification_limit", tip) from None
    except (FileNotFoundError, reflog.InvalidLog):
        raise core._prepared_conflict(proof, "target_history_changed", tip) from None
    # A network client can see either the loose ref or its reflog first. Both
    # observed heads must lie on the same forward-only first-parent chain.
    log_tip = steps[-1] if steps else before
    latest = tip
    if tip != log_tip and (tip == before or is_ancestor(path, proof["branch"], tip, log_tip)):
        latest = log_tip
    commits = core.git(path, "rev-list", f"--max-count={reflog.MAX_UPDATES + 1}", "--reverse", "--first-parent", "--parents",
                       before + ".." + latest).splitlines()
    if len(commits) > reflog.MAX_UPDATES:
        raise core._prepared_conflict(proof, "history_verification_limit", tip)
    ranks = {before: 0}
    previous = before
    for line in commits:
        parents = line.split()
        if len(parents) < 2 or parents[1] != previous:
            raise core._prepared_conflict(proof, "target_history_changed", tip)
        previous = parents[0]
        ranks[previous] = len(ranks)
    if previous != latest or tip not in ranks:
        raise core._prepared_conflict(proof, "target_history_changed", tip)
    rank = 0
    for sha in steps:
        if ranks.get(sha, -1) <= rank:
            raise core._prepared_conflict(proof, "target_history_changed", tip)
        rank = ranks[sha]
    if log_tip != tip:
        error = core._prepared_conflict(proof, "reflog_not_current", tip)
        error.details.update(visibleReflogHead=log_tip, retryable=True)
        raise error
    return generation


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
        loc_info = conflict_details(path, expected, actual)
        raise core.HubError("目标分支历史已改变，请重新核对基线和待提交文件。",
                            reason="history_changed", **loc_info, **details)
    if not files:
        loc_info = conflict_details(path, expected, actual)
        raise core.HubError("目标分支已有新提交。请核对工作区，或列出本次要提交的文件。",
                            reason="whole_tree_changed", **loc_info, **details)
    overlap = changed_files(path, expected, actual, files, branch=branch)
    if overlap:
        loc_info = conflict_details(path, expected, actual, overlap)
        sample = _format_conflict_sample(overlap, loc_info["locations"])
        raise core.HubError(f"其他提交已改动本次选中的文件（{sample}）。请核对后再提交。",
                            reason="overlapping_files", conflictingFiles=overlap, **loc_info, **details)


def _format_conflict_sample(files, locations):
    first_line = {}
    for loc in locations:
        first_line.setdefault(loc["path"], loc["line"])
    parts = [f"{name}:{first_line[name]}" if name in first_line else name for name in files[:8]]
    return "、".join(parts)


def conflict_details(path, before, after, files=None):
    """Best-effort line-level hunk locations and conflicting commits between ``before`` and ``after``."""
    locations = []
    commits = []
    if not before or not after:
        return {"locations": locations, "conflictingCommits": commits}
    try:
        target_files = list(dict.fromkeys(files)) if files else []
        if not target_files:
            diff_names = core._run_git(path, "diff", "--name-only", "--no-ext-diff", "--no-renames",
                                       "--no-relative", "-z", before, after, "--")
            if diff_names.returncode == 0:
                target_files = [n for n in diff_names.stdout.decode("utf-8", "replace").split("\0") if n]
        for file in target_files[:12]:
            patch_res = core._run_git(
                path, "-c", "core.bigFileThreshold=512k", "--literal-pathspecs", "diff",
                "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--unified=0",
                before, after, "--", file,
            )
            if patch_res.returncode != 0:
                continue
            patch = patch_res.stdout.decode("utf-8", "replace")
            for hunk in list(re.finditer(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", patch, re.M))[:8]:
                removed = hunk[4] == "0"
                locations.append({
                    "path": file,
                    "line": int(hunk[1] if removed else hunk[3]),
                    "revision": before if removed else after,
                })
        log_args = ["log", "--no-show-signature", "--no-patch", "-z", "--max-count=8",
                    "--format=%H%x00%h%x00%an%x00%s", f"{before}..{after}", "--"]
        if target_files:
            log_args.extend(target_files[:12])
        log_res = core._run_git(path, *log_args)
        if log_res.returncode == 0:
            fields = log_res.stdout.decode("utf-8", "replace").split("\0")
            for i in range(0, len(fields) - 3, 4):
                sha, short, author, subject = fields[i:i + 4]
                if sha:
                    commits.append({"sha": sha, "short": short, "author": author, "subject": subject})
    except (OSError, subprocess.TimeoutExpired, core.HubError):
        pass
    return {"locations": locations, "conflictingCommits": commits}


_MARKER_START = re.compile(rb"^<{7,}(?: |\r?$)")
_MARKER_MID = re.compile(rb"^={7}\r?$")
_MARKER_END = re.compile(rb"^>{7,}(?: |\r?$)")


def scan_conflict_markers(path, files=None):
    """Reject committing files that still contain unresolved 3-way Git conflict markers."""
    candidates = []
    if files is None:
        st = core._run_git(path, "--no-optional-locks", "status", "--porcelain=v1", "-z", "-uall")
        if st.returncode == 0:
            items, _ = core._status_page(st.stdout, limit=200)
            for item in items:
                if item["index"] != "D" and item["worktree"] != "D":
                    candidates.append(item["path"])
    else:
        for entry in files:
            try:
                full = core.safe_join(path, entry)
            except core.HubError:
                continue
            if os.path.isfile(full):
                candidates.append(entry)
            elif os.path.isdir(full):
                for root, dirs, names in os.walk(full):
                    dirs[:] = [d for d in dirs if d not in core.SKIP_DIRS]
                    for name in names:
                        rel = os.path.relpath(os.path.join(root, name), path).replace("\\", "/")
                        candidates.append(rel)
                        if len(candidates) >= 200:
                            break
                    if len(candidates) >= 200:
                        break
            if len(candidates) >= 200:
                break

    locations = []
    conflicting_files = []
    seen_files = set()
    for rel in dict.fromkeys(candidates):
        try:
            full = core.safe_join(path, rel)
            if not os.path.isfile(full) or os.path.getsize(full) > core.MAX_READ:
                continue
            with open(full, "rb") as stream:
                head = stream.read(8192)
                if b"\x00" in head:
                    continue
                data = head + stream.read()
        except (OSError, core.HubError):
            continue
        state = 0
        start_line = 0
        file_hits = 0
        for lineno, raw in enumerate(data.splitlines(), 1):
            if state == 0:
                if _MARKER_START.match(raw):
                    state = 1
                    start_line = lineno
            elif state == 1:
                if _MARKER_MID.match(raw):
                    state = 2
                elif _MARKER_START.match(raw):
                    start_line = lineno
            elif state == 2:
                if _MARKER_END.match(raw):
                    norm = rel.replace("\\", "/")
                    locations.append({"path": norm, "line": start_line})
                    if norm not in seen_files:
                        seen_files.add(norm)
                        conflicting_files.append(norm)
                    file_hits += 1
                    state = 0
                    if file_hits >= 8 or len(locations) >= 50:
                        break
        if len(locations) >= 50:
            break

    if locations:
        sample = _format_conflict_sample(conflicting_files, locations)
        raise core.HubError(
            f"待提交文件包含未解决的合并冲突标记（{sample}），请先处理列出的位置。",
            code="conflict_markers",
            conflictingFiles=conflicting_files,
            locations=locations,
            committed=False,
        )


def changed_files(path, before, after, files, *, branch=None, include_history=False):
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
    flags = ["--name-only", "--no-ext-diff", "--no-renames", "--no-relative", "-z"]
    def overlaps(names):
        found = {}
        inspected = 0
        for raw in names:
            if include_history:
                inspected += len(raw) + 1
                if inspected > 32 * 1024 * 1024:
                    raise core.HubError("分支改动路径清单超过 32 MiB 的自动核验范围。",
                                        reason="history_verification_limit")
            name = raw.decode("utf-8", "replace")
            if not name:
                continue
            key = path_key(name)
            if (key in selected or key in ancestors or "." in selected
                    or any(parent in selected for parent in _parents(key))):
                found[name] = None
                if include_history and len(found) >= 50:
                    break
        return list(found)

    if include_history:
        # Include intervening edits even if a later commit undid them. In large
        # histories Git may emit the same unrelated paths thousands of times.
        from . import git_view
        args = ["log", "--no-notes", "--no-show-signature", "--format=", "--first-parent",
                "--diff-merges=first-parent", *flags, f"{before}..{after}", "--"]
        with git_view._output(path, args) as (proc, stderr):
            found = overlaps(git_view._fields(proc.stdout))
            if not found:
                git_view._check(proc, stderr)
            return found
    changed = run_check(path, branch, before, after, "diff", *flags, before, after, "--")
    return overlaps(changed.stdout.split(b"\0"))


def _parents(name):
    parent = os.path.dirname(name)
    while parent and parent != name:
        yield parent
        name, parent = parent, os.path.dirname(parent)
