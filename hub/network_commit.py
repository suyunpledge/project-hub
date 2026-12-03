"""Bound the caller's wait for filesystem operations on a network worktree."""
from __future__ import annotations

import ctypes
from contextlib import ExitStack
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid

from . import core, push_lock


_NETWORK_FS = {"cifs", "smb3", "smbfs", "nfs", "nfs4", "9p", "ceph", "afs", "davfs",
               "fuse.sshfs", "fuse.rclone", "fuse.smbnetfs", "fuse.gvfsd-fuse"}
_WAIT_SECONDS = 300.0
_LOCAL_SLOTS = 64
_FINALIZER_SLOTS = 8


def _windows_remote(path):
    path = str(path).replace("/", "\\")
    if path.lower().startswith("\\\\?\\unc\\"):
        return True
    if path.startswith("\\\\?\\"):
        path = path[4:]
    if path.startswith("\\\\"):
        return not path.startswith("\\\\.\\")
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if len(drive) != 2:
        return False
    # Query the local DOS-device namespace, without statting a disconnected drive.
    target = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.QueryDosDeviceW(drive, target, len(target)):
        return False
    device = target.value.lower()
    if device.startswith("\\??\\") and len(device) > 6 and device[5:6] == ":":
        if device[4:6] != drive.lower():
            return _windows_remote(device[4:])
    return any(part in device for part in ("\\mup", "redirector", "\\??\\unc\\", "winfsp.net"))


def _linux_mounts(lines):
    mounts = []
    for line in lines:
        before, sep, after = line.partition(" - ")
        fields, filesystem = before.split(), after.split()
        if not sep or len(fields) < 6 or len(filesystem) < 3:
            continue
        mount = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
        mounts.append((mount, filesystem[0], fields[5] + "," + filesystem[2]))
    # Prefer the top (last) overmount when two mountpoints are identical.
    return sorted(reversed(mounts), key=lambda entry: -len(entry[0]))


def _covering_mount(path, mounts):
    return next((entry for entry in mounts if path == entry[0] or path.startswith(entry[0].rstrip("/") + "/")), None)


def _linux_remote(path, lines):
    mount = _covering_mount(path, _linux_mounts(lines))
    return bool(mount and mount[1] in _NETWORK_FS)


class UnsafeCifsWrite(Exception):
    """Do not let Git's publication-error reconciliation swallow a pre-write refusal."""

    def __init__(self, mount, options):
        self.mount = mount
        self.options = options

    def receipt(self, request_id, recovery, admitted):
        hint = ("请让直接写入同一共享仓库的 Linux CIFS 客户端使用 actimeo=0，并设置 closetimeo=0 或 nolease，"
                "启用服务端文件锁，使用 cache=strict 或 cache=none。恢复原共享后，以原请求编号和参数核实后重试。")
        result = core.HubError("当前 CIFS 挂载可能在取得写锁后仍读到旧分支，已停止进一步更新 Git 引用和索引。" + hint,
                               code="network_ref_cache_unsafe", reason="unsafe_cifs_git_metadata",
                               requiresReview=True, committed=None if recovery or admitted else False,
                               requestId=request_id, retryWithSameRequestId=True, mountpoint=self.mount,
                               mountOptions=self.options, hint=hint)
        if recovery:
            result.details["recovery"] = recovery
            if recovery.get("candidateSha"):
                result.details["candidateSha"] = recovery["candidateSha"]
        return result


def _check_cifs_mount(path, lines):
    mount = _covering_mount(path, _linux_mounts(lines))
    if not mount or mount[1] not in ("cifs", "smb3", "smbfs"):
        return
    # Only expose consistency settings. Superblock options can also contain
    # the server address and the mount account.
    options = {}
    for part in mount[2].split(","):
        name, _, value = part.partition("=")
        if name in ("actimeo", "acregmax", "acdirmax", "closetimeo", "nolease", "nobrl", "cache"):
            options[name] = value
    attrs = all(options.get(name, options.get("actimeo")) == "0" for name in ("acregmax", "acdirmax"))
    fresh_handles = options.get("closetimeo") == "0" or "nolease" in options
    if not attrs or not fresh_handles or "nobrl" in options or options.get("cache") == "loose":
        raise UnsafeCifsWrite(mount[0], options)


def check_git_storage(path):
    if sys.platform.startswith("linux"):
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
            _check_cifs_mount(path, mounts)


def is_network_path(path):
    if os.name == "nt":
        return _windows_remote(path)
    path = os.path.abspath(path)
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
                return _linux_remote(path, mounts)
        except OSError:
            return False
    if sys.platform == "darwin":
        mounts = subprocess.run(["/sbin/mount"], capture_output=True, timeout=3, check=False)
        entries = []
        for line in os.fsdecode(mounts.stdout).splitlines():
            match = re.search(r" on (.+) \(([^, )]+)", line)
            if match and (path == match[1] or path.startswith(match[1].rstrip("/") + "/")):
                entries.append((len(match[1]), match[2]))
        return bool(entries and max(entries)[1] in _NETWORK_FS)
    return False


def _network_pointer(path, network):
    """Follow local links only, stopping before the first network filesystem probe."""
    path = Path(os.path.abspath(path))
    for _ in range(40):
        if network(path):
            return os.path.normcase(str(path))
        for parent in reversed((path, *path.parents)):
            if network(parent):
                continue  # Do not probe remote ancestors of an explicitly local nested mount.
            try:
                target = os.readlink(parent)
            except OSError:
                continue
            if os.name == "nt":
                if target.lower().startswith("\\\\?\\unc\\"):
                    target = "\\\\" + target[8:]
                elif target.startswith("\\\\?\\"):
                    target = target[4:]
            path = Path(os.path.abspath(parent.parent / target / path.relative_to(parent)))
            break
        else:
            return None
    return None


def _network_path_checker():
    if sys.platform == "darwin":
        # This probe visits parent directories, so read the OS mount list once.
        listed = subprocess.run(["/sbin/mount"], capture_output=True, timeout=3, check=False)
        mounts = [re.search(r" on (.+) \(([^, )]+)", line) for line in os.fsdecode(listed.stdout).splitlines()]
        entries = sorted(((m[1], m[2]) for m in mounts if m), key=lambda pair: -len(pair[0]))
        def network(value):
            value = str(value)
            return next((kind in _NETWORK_FS for mount, kind in entries
                         if value == mount or value.startswith(mount.rstrip("/") + "/")), False)
    elif sys.platform.startswith("linux"):
        try:
            with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
                entries = _linux_mounts(mounts)
        except OSError:
            return lambda value: False
        def network(value):
            entry = _covering_mount(os.path.abspath(value), entries)
            return bool(entry and entry[1] in _NETWORK_FS)
    else:
        network = is_network_path
    return network


def local_git_network_layout(path):
    """Locate a network symlink or external Git directory without starting Git."""
    network = _network_path_checker()
    resolved = _network_pointer(path, network)
    if resolved:
        return {"networkWorktree": True, "networkPath": resolved}
    project_path = Path(os.path.abspath(path))
    for root in (project_path, *project_path.parents):
        marker = root / ".git"
        admin = marker
        storage = os.path.normcase(str(marker)) if network(marker) else None
        if not storage:
            try:
                mode = marker.lstat().st_mode
            except FileNotFoundError:
                continue
            except OSError:
                return {}
            if stat.S_ISLNK(mode) or getattr(os.path, "isjunction", lambda p: False)(marker):
                storage = _network_pointer(marker, network)
            try:
                if not storage and marker.is_file():
                    with marker.open("rb") as stream:
                        pointer = stream.readline(8192).rstrip(b"\r\n")
                    if not pointer.startswith(b"gitdir: "):
                        return {}
                    admin = root / os.fsdecode(pointer[8:])
                    storage = _network_pointer(admin, network)
                if not storage:
                    pointer = admin / "commondir"
                    if network(pointer) or pointer.is_symlink():
                        storage = _network_pointer(pointer, network)
                    if not storage and pointer.is_file():
                        with pointer.open("rb") as stream:
                            common = stream.readline(8192).rstrip(b"\r\n")
                        storage = _network_pointer(admin / os.fsdecode(common), network)
            except OSError:
                return {}
        if storage:
            return {"networkGitStorage": storage, "networkGitRoot": core._path_key(root)}
        break
    return {}


def local_worker_directory():
    if os.name == "nt":
        roots = [os.environ.get("LOCALAPPDATA"), os.environ.get("TEMP"), os.environ.get("TMP")]
        name = "ProjectHub/network-workers"
    else:
        roots = [os.environ.get("XDG_RUNTIME_DIR"), "/tmp"]
        name = "project-hub-net-workers-" + str(os.getuid())
    for root in roots:
        if root and not is_network_path(root):
            directory = Path(root) / name
            try:
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if os.name != "nt" and (directory.is_symlink() or directory.stat().st_uid != os.getuid()):
                    continue
                return directory
            except OSError:
                continue
    raise core.HubError("没有可用的本机目录协调网络提交。", code="network_worker_unavailable", committed=False)


def _slot_path(request):
    # A disconnected worker retains the inherited local lock even if its caller exits.
    key = (os.path.normcase(request["project"]["path"]) + "\0" + request["request_id"]).encode()
    slot = int.from_bytes(hashlib.sha256(key).digest()[:4], "big") % _LOCAL_SLOTS
    return local_worker_directory() / f"{slot}.lock"


def _clear_abandoned_indexes(slot, token=None):
    # The next owner of this slot may reap preparations left by a killed worker.
    # A caller reaping after process exit is limited to its own attempt.
    prefix = f"hub-index-{slot.stem}-"
    try:
        root = slot.parent.resolve()
        for directory in root.glob(prefix + (token or "") + "*"):
            if (not re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}-[a-z0-9_-]+", directory.name)
                    or directory.resolve() != directory):
                continue
            try:
                for name in ("index.lock", "index"):
                    (directory / name).unlink(missing_ok=True)
                directory.rmdir()
            except OSError:
                pass  # An old Git process can still have a Windows handle. Retry on slot reuse.
    except OSError:
        pass


class _WorkerGroup:
    """Cancel just this worker and its probes while it is still waiting for admission."""

    def __init__(self, proc, token):
        self.proc = proc
        self.job = None
        if os.name == "nt":
            import _winapi
            win = ctypes.WinDLL("kernel32", use_last_error=True)
            win.CreateJobObjectW.restype = ctypes.c_void_p
            self.job = win.CreateJobObjectW(None, "Local\\ProjectHubPrepare-" + token)
            if self.job and not win.AssignProcessToJobObject(ctypes.c_void_p(self.job), ctypes.c_void_p(int(proc._handle))):
                # Some enterprise parent jobs disallow nesting. These workers
                # still require explicit admission before any Git mutation.
                _winapi.CloseHandle(self.job)
                self.job = None

    def cancel(self):
        if self.job:
            ctypes.windll.kernel32.TerminateJobObject(ctypes.c_void_p(self.job), 1)
        elif os.name == "nt":
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], timeout=2,
                               capture_output=True, creationflags=core.NO_WINDOW)
            except (OSError, subprocess.TimeoutExpired):
                if self.proc.poll() is None:
                    self.proc.kill()
        else:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def close(self):
        if self.job:
            import _winapi
            _winapi.CloseHandle(self.job)


class _PreparationWatch:
    """Cancel private preparation if the caller disappears or stops responding."""

    def __init__(self, payload):
        self.lock = threading.Lock()
        self.phase = "preparing"
        self.granted = threading.Event()
        self.job = None
        token = payload.get("scratchToken")
        if os.name == "nt" and token:
            win = ctypes.WinDLL("kernel32", use_last_error=True)
            win.OpenJobObjectW.restype = ctypes.c_void_p
            self.job = win.OpenJobObjectW(0x0008, False, "Local\\ProjectHubPrepare-" + token)
        limit = payload.get("waitSeconds")
        if limit is None:  # A running client can predate both optional protocol fields.
            limit = _wait_seconds()
        self.timer = threading.Timer(limit, self.cancel)
        self.timer.daemon = True
        self.timer.start()
        threading.Thread(target=self.read_grant, name="hub-parent-pipe", daemon=True).start()

    def read_grant(self):
        try:
            # The payload was consumed before the parent could have received an
            # admission request. Raw reads avoid sharing a buffered IO lock at exit.
            with os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0) as pipe:
                grant = pipe.readline(2)
            if grant == b"G\n":
                with self.lock:
                    if self.phase == "preparing":
                        self.phase = "admitted"
                        self.granted.set()
                return
        except OSError:
            pass
        self.cancel()

    def cancel(self):
        with self.lock:
            if self.phase != "preparing":
                return
            self.phase = "cancelled"
        try:
            if self.job:
                ctypes.windll.kernel32.TerminateJobObject(ctypes.c_void_p(self.job), 1)
            elif os.name == "nt":
                # A restricted parent Job can prohibit assigning a nested one.
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(os.getpid())], timeout=2,
                               capture_output=True, creationflags=core.NO_WINDOW)
            else:
                os.killpg(os.getpid(), signal.SIGKILL)
        finally:
            os._exit(2)  # This worker alone owns the repository lock in preparation.

    def finish(self):
        with self.lock:
            if self.phase == "cancelled":
                return
            self.phase = "finished"
            self.timer.cancel()
            if self.job:
                import _winapi
                _winapi.CloseHandle(self.job)


def _uncertain(request_id):
    return core.HubError("网络工程提交结果待核实。恢复连接后请使用相同的 requestId 和参数重试。",
                         code="commit_outcome_unknown", committed=None, requestId=request_id,
                         retryWithSameRequestId=True)


_IO_ERRNOS = {getattr(errno, name, None) for name in ("EIO", "ESTALE", "ENOTCONN", "ECONNRESET",
              "ETIMEDOUT", "ENETDOWN", "ENETUNREACH", "EHOSTUNREACH", "EREMOTEIO")} - {None}
_GIT_IO_ERROR = re.compile(
    r"^fatal: (?:(?:unable to write|error when closing) loose object file|"
    r"unable to (?:read|get) current working directory|cannot change to '(?:\\\\|//)[^\r\n]+'): [^\r\n]+\r?$|"
    r"^fatal: couldn't read [^\r\n]*packed-refs: [^\r\n]+\r?$|"
    r"^error: unable to write file [^\r\n]*/objects/[0-9a-f]{2}/[0-9a-f]+: [^\r\n]+\r?$|"
    r"^(?:fatal|error): .+: (?:input/output error|i/o error|remote i/o error|stale file handle|"
    r"transport endpoint is not connected|connection (?:reset by peer|timed out)|"
    r"network is (?:down|unreachable)|no route to host|the network path was not found|"
    r"the specified network name is no longer available)\.?$", re.I | re.M)


def _retry_error(exc, request_id, admitted):
    code = exc.details.get("code")
    if code == "commit_outcome_unknown" and isinstance(exc.__cause__, core.HubError):
        detail = str(exc.__cause__)
        if _GIT_IO_ERROR.search(detail):
            exc.details.setdefault("detail", detail)
    if code == "repository_unavailable":
        exc.details.update(requestId=request_id, retryWithSameRequestId=True)
        return exc
    if code:
        return exc
    if "committed" not in exc.details:
        locked = core._git_lock_error(str(exc), committed=None if admitted else False, requestId=request_id)
        if locked:
            return locked
    cause = exc.__cause__
    io_error = isinstance(cause, OSError) and (
        cause.errno in _IO_ERRNOS or getattr(cause, "winerror", None) in {53, 59, 64, 67, 121, 1231})
    # A failed user hook has a definite committed=False receipt and may print
    # arbitrary diagnostics. Parse Git's own unclassified filesystem errors only.
    if not io_error and ("committed" in exc.details or not _GIT_IO_ERROR.search(str(exc))):
        return exc
    if admitted and exc.details.get("committed") is not False:
        retry = _uncertain(request_id)
    else:
        retry = core.HubError("无法访问共享仓库，请核对连接及存储错误详情，恢复后使用原请求编号重试。",
                              code="repository_unavailable", committed=False, requestId=request_id,
                              retryWithSameRequestId=True)
    retry.details["detail"] = str(exc)
    return retry


def _wait_seconds():
    try:
        limit = float(os.environ.get("PROJECT_HUB_NETWORK_COMMIT_TIMEOUT", _WAIT_SECONDS))
        if not 0 < limit <= threading.TIMEOUT_MAX or not math.isfinite(limit):
            raise ValueError
    except ValueError:
        raise core.HubError("网络提交时限必须为有效的正秒数。", code="invalid_network_commit_timeout",
                            committed=False) from None
    return limit


def submit(request):
    request_id = request["request_id"]
    limit = _wait_seconds()
    end = time.monotonic() + limit
    token = uuid.uuid4().hex
    payload = {"args": request, "data": str(core.DATA_DIR), "registry": str(core.REGISTRY_FILE),
               "scratchToken": token, "waitSeconds": limit}
    try:
        slot = _slot_path(request)
        with push_lock.acquire(slot, wait=True, timeout=limit) as fd, push_lock.child_options(fd) as options:
            payload["slotHandle"] = options["startupinfo"].lpAttributeList["handle_list"][0] if core.WIN else fd
            packet = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"
            proc = subprocess.Popen([sys.executable, "-m", "hub.network_commit"], cwd=core.ROOT,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    creationflags=core.NO_WINDOW, start_new_session=not core.WIN, **options)
    except (TypeError, ValueError) as exc:
        raise core.HubError("提交请求含无效参数。", code="invalid_commit_request", committed=False) from exc
    except push_lock.PushBusy:
        raise core.HubError("网络提交正在排队或原请求仍在执行。请保持原请求编号重试。",
                            code="network_commit_busy", committed=None, requestId=request_id,
                            retryWithSameRequestId=True) from None
    except OSError as exc:
        raise core.HubError("无法启动本机网络提交工作进程，请检查本机运行目录。",
                            code="network_worker_unavailable", committed=False, requestId=request_id) from exc
    try:
        group = _WorkerGroup(proc, token)
    except OSError as exc:
        proc.kill()  # Worker still has no request and cannot have started Git.
        proc.stdin.close()
        proc.stdout.close()
        proc.wait(timeout=2)
        raise core.HubError("无法启动网络提交工作进程。", code="network_worker_unavailable", committed=False) from exc
    finished = threading.Event()
    admission = threading.Lock()
    state = {"expired": False, "admitted": False, "confirmed": None, "reply": None, "exit_code": None}

    def exchange():
        # The parent request thread must never wait in a pipe write or a network syscall.
        try:
            with proc.stdin as commands, proc.stdout as replies:
                commands.write(packet)
                commands.flush()
                for line in replies:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        return
                    if "confirmed" in msg:
                        with admission:
                            state["confirmed"] = msg["confirmed"]
                    elif msg.get("admit"):
                        with admission:
                            if state["expired"] or time.monotonic() >= end:
                                return
                            state["admitted"] = True
                            commands.write(b"G\n")
                            commands.flush()
                    else:
                        if "success" in msg or ("error" in msg and isinstance(msg.get("details"), dict)):
                            state["reply"] = msg
                        return
        except (OSError, ValueError):
            pass  # A missing final receipt is classified using the last admission handshake.
        finally:
            if state["reply"] is not None or state["confirmed"] is not None:
                finished.set()  # Return a receipt without waiting for process cleanup.
            code = proc.wait()
            with admission:
                if not state["expired"] and time.monotonic() < end:
                    state["exit_code"] = code
            finished.set()
            if not state["admitted"]:
                _clear_abandoned_indexes(slot, token)

    threading.Thread(target=exchange, daemon=True, name="hub-network-commit").start()
    try:
        finished.wait(max(0.0, end - time.monotonic()))
        with admission:
            state["expired"] = True
            admitted = state["admitted"]
            reply = state["reply"]
            confirmed = state["confirmed"]
            exit_code = state["exit_code"]
        if reply is not None and "success" in reply:
            return reply["success"]
        if confirmed is not None:
            if reply and "error" in reply and reply["details"].get("requiresReview"):
                return {**confirmed, "requiresReview": True,
                        "requestReceiptIssue": {"error": reply["error"], **reply["details"]}}
            return confirmed  # Git's SHA was proven before receipt/board maintenance.
        if reply is not None and "error" in reply:
            raise core.HubError(reply["error"], **reply["details"])
        if exit_code is not None:
            phase = "本次提交已获准写入，结果待核实" if admitted else "本次提交尚未获准写入"
            raise core.HubError(f"网络提交工作进程已退出（退出码 {exit_code}），未返回提交回执。{phase}。请用原编号和原参数重试。",
                                code="commit_outcome_unknown" if admitted else "network_worker_failed",
                                committed=None if admitted else False, workerExitCode=exit_code,
                                requestId=request_id, retryWithSameRequestId=True)
        if admitted:
            # Git may own an index.lock or may already have published its ref. The
            # original worker alone finishes and records the result after reconnection.
            raise _uncertain(request_id)
        raise core.HubError("读取网络仓库、等待写锁或准备文件超时，本次调用尚未写入分支。请恢复连接后使用原编号核实。",
                            code="repository_unavailable", committed=False, requestId=request_id,
                            retryWithSameRequestId=True)
    finally:
        with admission:
            state["expired"] = True
            cancel = not state["admitted"] and not finished.is_set()
        if cancel:
            group.cancel()
        group.close()


def _work(*, watch_parent=False):
    from . import board
    payload = json.loads(sys.stdin.buffer.readline())
    core.DATA_DIR = Path(payload["data"])
    core.REGISTRY_FILE = Path(payload["registry"])
    request = payload["args"]
    admitted = False
    watch = _PreparationWatch(payload) if watch_parent else None
    finalizer = ExitStack()

    def finish_commit(receipt):
        # A legacy parent only accepts a terminal reply and cannot identify
        # its inherited handle. Bound its finalization work too.
        source = payload.get("slotHandle")
        if getattr(core._git_extra, "write_lock_fd", None) is not None:
            raise RuntimeError("cannot release a request slot while the repository lock is held")
        if source is not None:
            try:
                print(json.dumps({"confirmed": receipt}, ensure_ascii=True), flush=True)
            except OSError:
                return False  # The durable publishing record can be replayed after a disconnect.
        slot = _slot_path(request)
        finish_slot = slot.with_name(f"finalizer-{int(slot.stem) % _FINALIZER_SLOTS}.lock")
        try:
            finalizer.enter_context(push_lock.acquire(finish_slot, wait=False))
        except (push_lock.PushBusy, OSError):
            return False
        if source is None:
            return True
        # Transfer only after a bounded finalizer slot is ours. The supervising
        # worker owns this inherited handle exclusively; Git has already exited.
        if os.name == "nt":
            import _winapi
            _winapi.CloseHandle(source)
        else:
            os.close(source)
        return True

    def admit():
        nonlocal admitted
        if admitted:
            return
        print('{"admit":true}', flush=True)
        if watch:
            watch.granted.wait()
        elif sys.stdin.buffer.readline() != b"G\n":
            raise SystemExit(1)
        admitted = True
        core._git_extra.private_network_prepare = False

    core._git_extra.admit_network_write = admit
    core._git_extra.finish_network_commit = finish_commit
    core._git_extra.private_network_prepare = True
    core._git_extra.network_git_common_dir = None
    core._git_extra.pending_network_recovery = None
    try:
        token = payload.get("scratchToken")
        if isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token):
            slot = _slot_path(request)
            _clear_abandoned_indexes(slot)
            core._git_extra.private_index_prefix = f"hub-index-{slot.stem}-{token}-"
        project = request["project"]
        resolved = core._path_key(project["path"])
        storage = project.get("networkGitStorage")
        if storage and local_git_network_layout(project["path"]).get("networkGitStorage") != storage:
            raise core.HubError("登记的共享 Git 管理目录已断开或发生变化，请恢复原目录后用原编号核实。",
                                code="repository_unavailable", committed=False, retryWithSameRequestId=True)
        if project.get("networkWorktree") and (not core.is_network_worktree(project["path"], resolved=resolved) or
                (project.get("networkPath") and project["networkPath"] != resolved)):
            raise core.HubError("网络挂载已断开，请恢复原工程挂载后重试。", code="repository_unavailable",
                                committed=False, retryWithSameRequestId=True)
        # A missing .git after a disconnect must not make Git discover a parent
        # repository, even if the disconnect happens after initial validation.
        root = project.get("networkGitRoot") or resolved
        if root != resolved and (not Path(resolved).is_relative_to(root) or (not storage and not core.is_network_worktree(root))):
            raise core.HubError("无法核实登记的网络 Git 根目录，请恢复原工程挂载后重试。", code="repository_unavailable",
                                committed=False, retryWithSameRequestId=True)
        ceiling = "" if Path(root).parent == Path(root) else os.path.dirname(root)
        with core.git_environment({"GIT_CEILING_DIRECTORIES": ceiling}):
            reply = {"success": board._commit(**request)}
    except UnsafeCifsWrite as exc:
        error = exc.receipt(request["request_id"], core._git_extra.pending_network_recovery, admitted)
        reply = {"error": str(error), "details": error.details}
    except core.HubError as exc:
        error = _retry_error(exc, request["request_id"], admitted)
        reply = {"error": str(error), "details": error.details}
    except OSError:
        error = (_uncertain(request["request_id"]) if admitted else
                 core.HubError("无法访问网络仓库或获取写锁。请恢复连接后重试。", code="repository_unavailable",
                               committed=False, retryWithSameRequestId=True))
        reply = {"error": str(error), "details": error.details}
    finally:
        core._git_extra.network_git_common_dir = None
        core._git_extra.pending_network_recovery = None
        core._git_extra.finish_network_commit = None
        finalizer.close()
        if watch:
            watch.finish()
        core._git_extra.private_network_prepare = False
        core._git_extra.private_index_prefix = None
    print(json.dumps(reply, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    # core imports the package module when it raises the CIFS admission error.
    # Use that same class identity when launched through python -m.
    from .network_commit import _work as run_worker
    run_worker(watch_parent=True)
