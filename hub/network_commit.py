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


def _linux_remote(path, lines):
    fs_type, longest = "", -1
    for line in lines:
        before, sep, after = line.partition(" - ")
        fields = before.split()
        if not sep or len(fields) < 5:
            continue
        mount = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
        if len(mount) >= longest and (path == mount or path.startswith(mount.rstrip("/") + "/")):
            fs_type, longest = after.split()[0], len(mount)
    return fs_type in _NETWORK_FS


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
    state = {"expired": False, "admitted": False, "confirmed": None, "reply": None}

    def exchange():
        # The parent request thread must never wait in a pipe write or a network syscall.
        try:
            with proc.stdin as commands, proc.stdout as replies:
                commands.write(packet)
                commands.flush()
                for line in replies:
                    msg = json.loads(line)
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
                        state["reply"] = msg
                        return
        except (OSError, ValueError):
            pass  # A missing final receipt is classified using the last admission handshake.
        finally:
            finished.set()
            proc.wait()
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
        if reply is not None and "success" in reply:
            return reply["success"]
        if confirmed is not None:
            return confirmed  # Git's SHA was proven before receipt/board maintenance.
        if reply is not None and "error" in reply:
            raise core.HubError(reply["error"], **reply["details"])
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
    try:
        token = payload.get("scratchToken")
        if isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token):
            slot = _slot_path(request)
            _clear_abandoned_indexes(slot)
            core._git_extra.private_index_prefix = f"hub-index-{slot.stem}-{token}-"
        project = request["project"]
        resolved = core._path_key(project["path"])
        if project.get("networkWorktree") and (not core.is_network_worktree(project["path"], resolved=resolved) or
                (project.get("networkPath") and project["networkPath"] != resolved)):
            raise core.HubError("网络挂载已断开，请恢复原工程挂载后重试。", code="repository_unavailable",
                                committed=False, retryWithSameRequestId=True)
        # A missing .git after a disconnect must not make Git discover a parent
        # repository, even if the disconnect happens after initial validation.
        root = project.get("networkGitRoot") or resolved
        if root != resolved and (not Path(resolved).is_relative_to(root) or not core.is_network_worktree(root)):
            raise core.HubError("无法核实登记的网络 Git 根目录，请恢复原工程挂载后重试。", code="repository_unavailable",
                                committed=False, retryWithSameRequestId=True)
        ceiling = "" if Path(root).parent == Path(root) else os.path.dirname(root)
        with core.git_environment({"GIT_CEILING_DIRECTORIES": ceiling}):
            reply = {"success": board._commit(**request)}
    except core.HubError as exc:
        error = _retry_error(exc, request["request_id"], admitted)
        reply = {"error": str(error), "details": error.details}
    except OSError:
        error = (_uncertain(request["request_id"]) if admitted else
                 core.HubError("无法访问网络仓库或获取写锁。请恢复连接后重试。", code="repository_unavailable",
                               committed=False, retryWithSameRequestId=True))
        reply = {"error": str(error), "details": error.details}
    finally:
        core._git_extra.finish_network_commit = None
        finalizer.close()
        if watch:
            watch.finish()
        core._git_extra.private_network_prepare = False
        core._git_extra.private_index_prefix = None
    print(json.dumps(reply, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    _work(watch_parent=True)
