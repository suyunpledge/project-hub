"""Read the actual push destinations without moving a checkout or tracking ref."""
from __future__ import annotations

import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from . import core, github

_slots = threading.BoundedSemaphore(4)
_mirror_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hub-remote-read")
_noninteractive = {"GCM_INTERACTIVE": "never", "GIT_TERMINAL_PROMPT": "0"}
_tls_errors = (b"schannel: failed to receive handshake", b"ssl/tls connection failed",
               b"unexpected eof while reading", b"ssl_error_syscall", b"tls connection was non-properly terminated")


def describe(result):
    labels = {"synced": "已同步", "ahead": "本地领先", "behind": "本地落后", "diverged": "已分叉",
              "new_branch": "远端尚无此分支", "unknown": "未能核实"}
    lines = [f"{result['branch']} → {result['remote']}/{result['target']}"]
    for row in result["destinations"]:
        counts = f" ↑{row['ahead']} ↓{row['behind']}" if "ahead" in row else ""
        lines.append(f"  {row['url']}  {labels[row['status']]}{counts} {row.get('error', '')}".rstrip())
    return "\n".join(lines)


def tls_options(url, stderr):
    """One process-local fallback for transient handshake failures only."""
    detail = stderr.lower()
    if (not url.lower().startswith("https://") or not any(s in detail for s in _tls_errors)
            or any(s in detail for s in (b"certificate", b"authentication failed", b"cert_", b"untrusted"))):
        return []
    options = ["-c", "http.version=HTTP/1.1"]
    if core.WIN:
        options.extend(["-c", "http.sslBackend=openssl"])
    return options


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise subprocess.TimeoutExpired("git", 0)
    return seconds


def _read(path, args, url, deadline, *, env=None):
    settings = {**_noninteractive, **(env or {})}
    result = core._run_git(path, *args, timeout=_remaining(deadline), env=settings)
    options = tls_options(url, result.stderr) if result.returncode else []
    if options:
        result = core._run_git(path, *options, *args, timeout=_remaining(deadline), env=settings)
    return result


def read_tip(path, url, ref, *, timeout=None):
    """Return (tip, error). A missing branch has neither a tip nor an error."""
    deadline = time.monotonic() + (20 if timeout is None else timeout)
    try:
        resolved = core._run_git(path, "ls-remote", "--get-url", "--", url, timeout=_remaining(deadline))
        if resolved.returncode or resolved.stdout.decode("utf-8", "replace").rstrip("\r\n") != url:
            return None, "读取地址与推送地址不一致"
        result = _read(path, ["ls-remote", "--refs", "--", url, ref], url, deadline)
    except subprocess.TimeoutExpired:
        return None, "读取远端超时"
    except OSError:
        return None, "无法启动 Git 读取远端"
    if result.returncode:
        return None, "无法读取目标分支，请检查网络和访问权限"
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        sha, _, name = line.partition("\t")
        if name == ref:
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
                return sha, None
            return None, "远端返回了无效的提交编号"
    return None, None


def read_tips(path, urls, ref, *, timeout=None, deadline=None):
    """One observation per exact URL, scoped to this pass, never reused for a later write."""
    unique = dict.fromkeys(urls)
    if not unique:
        return {}
    env, inherited = core.git_read_settings()
    timeout = 20 if timeout is None else timeout
    if deadline is None:
        deadline = time.monotonic() + timeout
    if inherited is not None:
        deadline = min(deadline, inherited)
    expired = (None, "读取远端超时")

    def probe(url):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return expired
        try:
            with core.git_environment(env, deadline=deadline):
                return read_tip(path, url, ref, timeout=min(timeout, remaining))
        except subprocess.TimeoutExpired:
            return expired
        except OSError:
            return None, "无法启动 Git 读取远端"

    if len(unique) == 1:
        url = next(iter(unique))
        return {url: probe(url)}
    # All projects share the same small pool. Queue time counts against the
    # caller's budget, and a late result cannot mutate the returned snapshot.
    pending = {url: _mirror_pool.submit(probe, url) for url in unique}
    done, late = wait(pending.values(), timeout=max(0, deadline - time.monotonic()))
    for job in late:
        job.cancel()
    return {url: job.result() if job in done else expired for url, job in pending.items()}


def _compare(path, local, tip, url, deadline):
    if local == tip:
        return {"status": "synced", "ahead": 0, "behind": 0}
    if not tip:
        return {"status": "new_branch"}

    def git(root, *args, env=None):
        result = core._run_git(root, *args, timeout=_remaining(deadline),
                               env={**_noninteractive, "GIT_NO_LAZY_FETCH": "1", **(env or {})})
        if result.returncode:
            raise ValueError("无法读取完整提交历史")
        return result.stdout.decode("utf-8", "replace").strip()

    if git(path, "rev-parse", "--is-shallow-repository") == "true":
        raise ValueError("浅克隆的历史不完整，无法确认领先和落后数量")
    compare = ["rev-list", "--left-right", "--count", local + "..." + tip, "--"]
    if core._run_git(path, "cat-file", "-e", tip + "^{commit}", env={"GIT_NO_LAZY_FETCH": "1"},
                     timeout=_remaining(deadline)).returncode:
        with tempfile.TemporaryDirectory(prefix="hub-compare-") as tmp:
            # Fetch only the missing history into a disposable object store. Never
            # write to the user's refs, FETCH_HEAD, repository config or index.
            objects = git(path, "rev-parse", "--path-format=absolute", "--git-path", "objects")
            fmt = git(path, "rev-parse", "--show-object-format")
            git(tmp, "init", "--bare", "--quiet", "--object-format=" + fmt)
            env = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
            # Keep the original cwd for relative push URLs. All writes go to the bare repository.
            args = ["--git-dir=" + tmp, "fetch", "--no-tags", "--no-recurse-submodules", "--filter=tree:0",
                    "--negotiation-tip=" + local,
                    "--no-write-fetch-head", "--", url, tip]
            result = _read(path, args, url, deadline, env=env)
            if result.returncode:
                raise ValueError("已读取远端提交编号，但无法获取对应历史，请重新核实")
            counts = git(tmp, *compare, env=env)
    else:
        counts = git(path, *compare)
    ahead, behind = map(int, counts.split())
    status = "diverged" if ahead and behind else "ahead" if ahead else "behind" if behind else "synced"
    return {"status": status, "ahead": ahead, "behind": behind}


def inspect(project, branch=None, remote=None, target=None):
    """Check the same branch, remote precedence and push URLs used by hub push."""
    path = project["path"]
    if not _slots.acquire(blocking=False):
        raise core.HubError("远端核实任务较多，请稍后重试。", code="remote_check_busy")
    try:
        deadline = time.monotonic() + 30
        # Leave a short window to revalidate the local branch and URL list even
        # if one remote consumed the remaining network budget.
        with core.git_environment(_noninteractive, deadline=deadline + 5), core.git_environment(github.push_env(path)):
            return _inspect(project, branch, remote, target, deadline)
    except subprocess.TimeoutExpired:
        raise core.HubError("读取仓库状态超时，请检查磁盘或网络后重试。", code="remote_check_timeout") from None
    except OSError:
        raise core.HubError("无法访问仓库，请检查目录和 Git 环境。", code="repository_unavailable") from None
    finally:
        _slots.release()


def check_overview(row):
    """Keep cached upstream counts separate from live push-destination observations."""
    try:
        result = inspect(row)
        if result["branch"] != row["branch"] or result["sha"] != row.get("headSha"):
            raise core.HubError("项目已变化，请刷新总览后重试。")
        row["remoteCheck"] = result
    except (OSError, subprocess.TimeoutExpired, core.HubError) as exc:
        row["remoteCheck"] = {"verified": False, "status": "unknown", "error": str(exc)}


def _inspect(project, branch, remote, target, deadline):
    path = project["path"]
    root = core.git(path, "rev-parse", "--show-toplevel", check=False).strip()
    if not root or core._path_key(root) != core._path_key(path):
        raise core.HubError("请选择登记在 Git 工作树根目录的项目。", code="invalid_repository")
    current = not branch
    branch = branch or core.git(path, "branch", "--show-current").strip()
    target = target or branch
    core.validate_push_refs(path, branch, target)
    ref = "refs/heads/" + branch
    sha = core.git(path, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False).strip()
    if not sha:
        raise core.HubError("本地分支不存在或尚无提交。", code="missing_branch")
    selected = core.select_push_remote(project, branch, remote)
    urls = core.git(path, "remote", "get-url", "--push", "--all", "--", selected).splitlines()
    rows = []
    comparisons = {}
    observations = read_tips(path, urls, "refs/heads/" + target, timeout=12, deadline=deadline)
    for url, (tip, error) in observations.items():
        row = {"url": core._display_url(url), "status": "unknown"}
        rows.append(row)
        try:
            if error:
                row["error"] = error
                continue
            row["remoteTip"] = tip
            # A successful comparison depends only on the pinned pair of SHAs.
            # Failed history reads are specific to the endpoint and must not be shared.
            if tip not in comparisons:
                comparisons[tip] = _compare(path, sha, tip, url, deadline)
            row.update(comparisons[tip])
        except subprocess.TimeoutExpired:
            row["error"] = "核实提交历史超时，请稍后重试"
        except ValueError as exc:
            row["error"] = str(exc)
        except OSError:
            row["error"] = "无法读取临时提交历史"
    if (not rows or core.git(path, "rev-parse", "--verify", "--quiet", ref, check=False).strip() != sha
            or (current and core.git(path, "branch", "--show-current").strip() != branch)
            or core.resolve_push_remote(path, branch, remote)[1] != selected
            or core.git(path, "remote", "get-url", "--push", "--all", "--", selected, check=False).splitlines() != urls):
        raise core.HubError("核实期间分支或推送地址已变化，请刷新后重试。", code="remote_check_stale")
    states = {row["status"] for row in rows}
    status = next(iter(states)) if len(states) == 1 else "mixed"
    result = {"project": project["id"], "branch": branch, "target": target, "remote": selected,
              "sha": sha, "checkedAt": time.time(), "status": status, "verified": "unknown" not in states,
              "destinations": rows}
    if states <= {"ahead", "synced", "new_branch"} and states != {"synced"}:
        result["nextPreviewArguments"] = {
            "project": "id:" + project["id"], "branch": branch, "remote": selected, "to": target, "dryRun": True,
            "expectedSha": sha, "expectedDestination": core._check_destination(selected, target, urls, None),
        }
    return result
