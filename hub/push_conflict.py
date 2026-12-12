"""Locate Git changes for the Agent that owns a push or its preview."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import core, push_preview


def unresolved(path, branch, *, worktree=None):
    worktree = worktree or core._checked_out_branches(path).get(branch)
    if not worktree or not Path(worktree).is_dir():
        return []
    names = core.git(worktree, "diff", "--no-ext-diff", "--name-only", "-z", "--diff-filter=U", "--")
    locations = []
    for name in names.rstrip("\0").split("\0") if names else []:
        loc = {"path": name, "worktree": worktree}
        try:
            file = Path(core.safe_join(worktree, name))
            if file.is_file() and file.stat().st_size <= core.MAX_READ:
                with file.open("rb") as stream:
                    for number, line in enumerate(stream, 1):
                        if re.match(rb"^<{7,}(?: |\r?$)", line.rstrip(b"\n")):
                            loc["line"] = number
                            break
        except (OSError, core.HubError):
            pass
        locations.append(loc)
    return locations


def _object(path, sha, url):
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha):
        return False
    if core._run_git(path, "cat-file", "-e", sha + "^{commit}").returncode == 0:
        return True
    if not url or core.git(path, "ls-remote", "--get-url", "--", url).strip() != url:
        return False
    return core._run_git(path, "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
                         "--refmap=", "--", url, sha, timeout=10).returncode == 0


def _comparison(path, before, after, *, url=None, outgoing=None, divergence=False):
    result = {"before": before, "after": after}
    if not all(_object(path, sha, url) for sha in (before, after) if sha):
        return {**result, "unavailable": "无法读取相关提交对象，暂不能定位文件。"}
    if divergence and after and outgoing:
        before = core.git(path, "merge-base", outgoing, after, check=False).strip() or None
        result["base"] = before
    if before and after:
        names = core.git(path, "diff", "--name-only", "--no-ext-diff", "--no-renames", "-z", before, after, "--")
    elif before or after:
        names = core.git(path, "ls-tree", "-r", "-z", "--name-only", before or after)
    else:
        names = ""
    files = names.rstrip("\0").split("\0") if names else []
    result.update(files=files[:100], fileCount=len(files))
    if outgoing and after:
        common = core.git(path, "merge-base", outgoing, after, check=False).strip()
        if common:
            ours = core.git(path, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", common, outgoing, "--")
            ours = set(ours.rstrip("\0").split("\0"))
            result["overlapFiles"] = [f for f in files if f in ours][:100]
    if before and after:
        # Give the Agent revision-relative line numbers, prioritizing paths edited on both sides.
        priority = dict.fromkeys(result.get("overlapFiles", []) + files[:12])
        locations = result["locations"] = []
        for file in list(priority)[:12]:
            patch = core.git(path, "-c", "core.bigFileThreshold=512k", "--literal-pathspecs", "diff",
                             "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--unified=0",
                             before, after, "--", file)
            for hunk in list(re.finditer(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", patch, re.M))[:8]:
                removed = hunk[4] == "0"
                locations.append({"path": file, "line": int(hunk[1] if removed else hunk[3]),
                                  "revision": before if removed else after})
    return result


def attach(project, error, preview_id=None):
    d = error.details
    changes = d.get("changes", [])
    code = d.get("code")
    if not (code in ("unexpected_local_sha", "non_fast_forward", "unmerged_files")
            or (code == "preview_stale" and d.get("reason") != "argument_mismatch"
                and any(c in changes for c in ("local_sha", "remote_tip", "push_urls", "remote")))):
        return
    event = {"type": "push_conflict", "project": project["id"], "code": code, "previewId": preview_id,
             "branch": d.get("branch"), "remote": d.get("remote"), "target": d.get("target"), "changes": changes}
    event["hint"] = d.get("hint") or "请核对提交和列出的改动后重新预演。"
    d["conflict"] = event
    path = project["path"]
    try:
        saved = core.active_preview_snapshot(project["id"], preview_id) if preview_id else None
        saved = saved or {}
        if code == "unmerged_files":
            event["locations"] = d["locations"]
        elif code == "unexpected_local_sha" or "local_sha" in changes:
            actual = core.git(path, "rev-parse", "--verify", "--quiet", "refs/heads/" + d["branch"], check=False).strip()
            event["local"] = _comparison(path, d.get("expectedSha") or d.get("previewSha") or saved.get("sha"), actual or None)
        elif "remote_tip" in changes or code == "non_fast_forward":
            urls = core.git(path, "remote", "get-url", "--push", "--all", "--", d["remote"]).splitlines()
            if saved and [push_preview.url_hash(u) for u in urls] != saved["urlHashes"]:
                event["unavailable"] = "推送地址已变更，请核对配置。"
                return
            rows = d.get("destinations")
            if not rows:
                rows = core._read_destinations(path, urls, d, saved.get("tips"), timeout=8)
            targets = event["destinations"] = []
            for url, row in zip(urls, rows):
                if row["url"] != core._display_url(url) or (len(urls) > 1 and row["status"] not in ("changed", "rejected")):
                    continue
                target = {"url": row["url"]}
                targets.append(target)
                if "remoteTip" not in row:
                    target["unavailable"] = "无法读取该地址的目标分支。"
                else:
                    baseline = row.get("lastConfirmedTip", row.get("previewTip"))
                    target.update(_comparison(path, baseline, row["remoteTip"], url=url,
                                              outgoing=d.get("sha"), divergence=not saved))
        else:
            event.update(previousUrls=d.get("previewUrls", saved.get("pushUrls", [])), currentUrls=d.get("pushUrls", []))
    except (OSError, core.HubError, subprocess.TimeoutExpired):
        event["unavailable"] = "未能读取完整定位信息，请核对提交和远端。"


def describe(event):
    lines = ["推送冲突 · " + event["project"]]
    if event.get("branch"):
        lines.append("本地分支 " + event["branch"])
    if event.get("remote") and event.get("target"):
        lines.append(f"推送目标 {event['remote']}/{event['target']}")
    if event.get("previewId"):
        lines.append("预演编号 " + event["previewId"])
    for loc in event.get("locations", [])[:20]:
        lines.append(loc["path"] + (f":{loc['line']}" if "line" in loc else ""))
    for part in ([event["local"]] if "local" in event else []) + event.get("destinations", []):
        label = part.get("url", "本地分支")
        if "after" in part:
            base = part.get("base", part.get("before"))
            lines.append(f"{label}：{base or '∅'} → {part['after'] or '∅'}")
        else:
            lines.append(label)
        located = set()
        for loc in part.get("locations", [])[:20]:
            lines.append(f"{loc['path']}:{loc['line']} @ {loc['revision'][:10]}")
            located.add(loc["path"])
        lines.extend(f for f in part.get("files", [])[:20] if f not in located)
        if part.get("unavailable"):
            lines.append(part["unavailable"])
    if event.get("unavailable"):
        lines.append(event["unavailable"])
    if "previousUrls" in event:
        lines.append("预演地址：" + "、".join(event["previousUrls"]))
        lines.append("当前地址：" + ("、".join(event["currentUrls"]) or "无"))
    lines.append(event["hint"])
    return "\n".join(lines)


def inspect(project, saved):
    """Read only the refs associated with this still-pending preview."""
    from . import github
    if stale := saved.get("stale"):
        return core.HubError(stale["message"], **stale["details"])
    path, branch = project["path"], saved["branch"]
    ctx = {k: saved[k] for k in ("project", "branch", "remote", "target", "sha", "pushUrls")}
    with core.git_environment(github.push_env(path)):
        if saved.get("attempted"):
            delivery = saved.get("delivery") or {}
            rows = delivery.get("destinations", [])
            if delivery.get("code") != "preview_stale" or not any(row.get("status") == "changed" for row in rows):
                return None
            from . import push_delivery
            err = push_delivery.recorded_conflict(delivery, {**ctx, "destinations": rows})
            attach(project, err, saved["previewId"])
            return err
        actual = core.git(path, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch, check=False).strip()
        if actual != saved["sha"]:
            err = core._stale_preview(["local_sha"], {**ctx, "sha": actual, "previewSha": saved["sha"]})
        elif locations := unresolved(path, branch):
            err = core.HubError("工作树出现合并冲突", code="unmerged_files", locations=locations, **ctx)
        else:
            urls = core.git(path, "remote", "get-url", "--push", "--all", "--", saved["remote"], check=False).splitlines()
            if [push_preview.url_hash(u) for u in urls] != saved["urlHashes"]:
                err = core._stale_preview(["push_urls"], {**ctx, "pushUrls": [core._display_url(u) for u in urls],
                                                         "previewUrls": saved["pushUrls"]})
            else:
                rows = core._read_destinations(path, urls, ctx, saved["tips"], timeout=5)
                if not any(row["status"] == "changed" for row in rows):
                    return None
                err = core._stale_preview(["remote_tip"], {**ctx, "destinations": rows})
        attach(project, err, saved["previewId"])
        return err
