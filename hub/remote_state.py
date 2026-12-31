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
              "new_branch": "远端尚无此分支", "unknown": "未能核实",
              "missing_tag": "远端没有此标签", "tag_changed": "标签对象不一致"}
    tag = result.get("tag")
    if tag:
        lines = [f"标签 {tag} → {result['remote']}  ·  提交 {result['sha']}  ·  标签对象 {result['tagObject']}"]
    else:
        lines = [f"{result['branch']} → {result['remote']}/{result['target']}"]
    for row in result["destinations"]:
        counts = f" ↑{row['ahead']} ↓{row['behind']}" if "ahead" in row else ""
        if tag and row.get("remoteTip"):
            counts = "  " + row["remoteTip"]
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


def _read_error(stderr):
    # Never echo Git's stderr: the URL and helper output may contain credentials.
    detail = stderr.lower()
    if any(x in detail for x in (b"certificate", b"cert_", b"untrusted")):
        return "远端证书验证失败，请核对证书和代理设置"
    if any(x in detail for x in (b"authentication failed", b"could not read username", b"permission denied",
                                  b"access denied", b"returned error: 401", b"returned error: 403")):
        return "远端认证或权限检查失败，请核对登录和仓库权限"
    if any(x in detail for x in _tls_errors):
        return "远端 TLS 握手失败，请检查网络或代理后重新核实"
    if b"timed out" in detail or b"timeout" in detail:
        return "读取远端超时"
    if b"could not resolve" in detail:
        return "无法解析远端或代理地址，请检查网络和域名"
    if b"failed to connect" in detail or b"connection refused" in detail:
        return "无法连接远端，请检查网络、地址和端口"
    return "无法读取目标引用，请检查地址、网络和访问权限"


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
        return None, _read_error(result.stderr)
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


def inspect(project, branch=None, remote=None, target=None, *, tag=None, expected_sha=None, expected_tag_object=None):
    """Check the same branch, remote precedence and push URLs used by hub push."""
    path = project["path"]
    if tag is not None and (branch is not None or target is not None):
        raise core.HubError("核实标签时不能同时指定分支或目标分支。", code="ambiguous_remote_ref")
    if tag is None and expected_tag_object is not None:
        raise core.HubError("核对标签对象需要指定标签名。", code="invalid_tag")
    for value in (expected_sha, expected_tag_object):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", value)):
            raise core.HubError("核对版本需要完整的 Git 对象编号。", code="invalid_expected_sha")
    if not _slots.acquire(blocking=False):
        raise core.HubError("远端核实任务较多，请稍后重试。", code="remote_check_busy")
    try:
        deadline = time.monotonic() + 30
        # Leave a short window to revalidate the local branch and URL list even
        # if one remote consumed the remaining network budget.
        with core.git_environment(_noninteractive, deadline=deadline + 5), core.git_environment(github.push_env(path)):
            root = core.git(path, "rev-parse", "--show-toplevel", check=False).strip()
            if not root or core._path_key(root) != core._path_key(path):
                raise core.HubError("请选择登记在 Git 工作树根目录的项目。", code="invalid_repository")
            if tag is not None:
                return _inspect_tag(project, tag, remote, expected_sha, expected_tag_object, deadline)
            return _inspect(project, branch, remote, target, deadline, expected_sha)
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


def _inspect_tag(project, tag, remote, expected_sha, expected_tag_object, deadline):
    """Compare exact tag object IDs. Never fetch, follow a branch or offer a push."""
    path = project["path"]
    if (not isinstance(tag, str) or not tag or tag.startswith(("refs/", "-")) or "\0" in tag
            or core._run_git(path, "check-ref-format", "refs/tags/" + tag).returncode):
        raise core.HubError("请提供有效的 Git 标签短名。", code="invalid_tag")
    ref = "refs/tags/" + tag

    def local_object():
        return core.git(path, "show-ref", "--hash", "--verify", "--", ref, check=False).strip()

    oid = local_object()
    if not oid:
        raise core.HubError("本地标签已不存在，请刷新提交轨迹。", code="missing_tag", tag=tag)
    sha = core.git(path, "rev-parse", "--verify", "--quiet", "--end-of-options",
                   oid + "^{commit}", check=False, env={"GIT_NO_LAZY_FETCH": "1"}).strip()
    if not sha:
        raise core.HubError("本地标签未指向可读取的提交。", code="invalid_tag", tag=tag)
    if ((expected_sha is not None and expected_sha.lower() != sha) or
            (expected_tag_object is not None and expected_tag_object.lower() != oid)):
        raise core.HubError("标签已变化，请刷新轨迹后重新核实。", code="remote_check_stale", tag=tag,
                            expectedSha=expected_sha, actualSha=sha, expectedTagObject=expected_tag_object,
                            actualTagObject=oid)
    remotes = core.git(path, "remote").splitlines()
    if remote is None and len(remotes) > 1:
        raise core.HubError("有多个远端，请指定要核实标签的远端。", code="remote_required",
                            availableRemotes=core.remote_targets(path, remotes))
    if remote is None and not remotes:
        raise core.HubError("项目还没有配置 Git 远端。", code="no_remotes", availableRemotes={})
    selected = core.select_push_remote(project, None, remote if remote is not None else remotes[0])

    def urls_now():
        return core.git(path, "remote", "get-url", "--push", "--all", "--", selected, check=False).splitlines()

    urls = urls_now()
    observations = read_tips(path, urls, ref, timeout=20, deadline=deadline)
    if (not urls or local_object() != oid or urls_now() != urls or
            (remote is None and core.git(path, "remote").splitlines() != remotes)):
        raise core.HubError("核实期间标签或推送地址已变化，请刷新轨迹后重试。", code="remote_check_stale")
    rows = []
    for url, (tip, error) in observations.items():
        state = "unknown" if error else "missing_tag" if tip is None else "synced" if tip == oid else "tag_changed"
        row = {"url": core._display_url(url), "status": state, "remoteTip": tip}
        if error:
            row["error"] = error
        rows.append(row)
    states = {row["status"] for row in rows}
    return {"project": project["id"], "tag": tag, "tagObject": oid, "sha": sha, "remote": selected,
            "checkedAt": time.time(), "status": next(iter(states)) if len(states) == 1 else "mixed",
            "verified": bool(rows) and "unknown" not in states, "matches": states == {"synced"}, "destinations": rows}


def _inspect(project, branch, remote, target, deadline, expected_sha=None):
    path = project["path"]
    current = not branch
    branch = branch or core.git(path, "branch", "--show-current").strip()
    target = target or branch
    core.validate_push_refs(path, branch, target)
    ref = "refs/heads/" + branch
    sha = core.git(path, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False).strip()
    if not sha:
        raise core.HubError("本地分支不存在或尚无提交。", code="missing_branch")
    if expected_sha is not None and sha != expected_sha.lower():
        raise core.HubError("本地分支已变化，请重新核实。", code="unexpected_local_sha",
                            expectedSha=expected_sha, actualSha=sha)
    selected = core.select_push_remote(project, branch, remote)
    urls = core.git(path, "remote", "get-url", "--push", "--all", "--", selected).splitlines()
    rows = []
    comparisons = {}
    observations = read_tips(path, urls, "refs/heads/" + target, timeout=20, deadline=deadline)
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
