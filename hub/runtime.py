"""Run project commands and collect bounded, source-linked diagnostics."""
from __future__ import annotations

import hashlib
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit
from urllib.request import url2pathname

from .errors import HubError

WIN = sys.platform == "win32"
NO_WINDOW = subprocess.CREATE_NO_WINDOW if WIN else 0

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PROBLEM_PATTERNS = [
    # Python traceback frame:  File "x.py", line 3, in <module>
    re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d{1,9})'),
    # tsc / msbuild:  src/a.ts(3,5): error TS2322: ...
    re.compile(r"^(?:\d{1,9}>)?(?P<file>.+?\.\w+)\((?P<line>\d{1,9})(?:,(?P<col>\d{1,9}))?\):\s*(?P<sev>error|warning)\s*(?P<msg>.*)$", re.I),
    # gcc / eslint-unix / kotlinc / ruff:  file:line:col: message
    re.compile(r"^(?:e: |w: )?(?P<file>(?:[A-Za-z]:)?[^:]+?\.\w+):(?P<line>\d{1,9}):(?:(?P<col>\d{1,9}):?)?\s*(?P<msg>.+)$"),
]
ERROR_HINT = re.compile(r"(error|exception|traceback|failed|fatal|错误|ERR!|cannot find|not found|undefined)", re.I)
CLEAN_SUMMARY = re.compile(r"\b(?:0|no)\s+(?:errors?|exceptions?|failures?|failed)\b", re.I)


class _LogDiagnostics:
    """Parse a stream once, carrying traceback frames between output lines."""
    LIMIT = 512

    def __init__(self, root: str):
        self.root = root
        self.frame = None
        self.items = {}
        self.warning_keys = []
        self.omitted = 0
        self.version = 0
        self.has_error = False

    def feed(self, line: str) -> None:
        s = line.strip()
        if s.startswith("Traceback (most recent call last)"):
            self.frame = None
            return
        js = re.fullmatch(r"(.+\.(?:mjs|cjs|js)):(\d{1,9})", s, re.I)
        if js:
            path = js[1]
            if path.startswith("file://"):
                try:
                    url = urlsplit(path)
                    path = url2pathname(url.path) if url.netloc in ("", "localhost") else ""
                except (ValueError, OSError):
                    path = ""
            file = _rel(path, self.root) if path else None
            self.frame = (file, int(js[2])) if file else None
            return
        for pat in PROBLEM_PATTERNS:
            m = pat.search(s)
            if not m:
                continue
            gd = m.groupdict()
            file = _rel(gd["file"], self.root)
            if file is None:
                return
            if pat is PROBLEM_PATTERNS[0]:
                self.frame = (file, int(gd["line"]))
                return
            msg = gd["msg"].strip()
            if re.match(r"(?:note|info|help|remark)\s*:", msg, re.I):
                return
            sev = (gd.get("sev") or ("warning" if s.startswith("w: ") or re.match(r"warn", msg, re.I) else "error")).lower()
            row, col = int(gd["line"]), int(gd.get("col") or 1)
            break
        else:
            if not self.frame or not re.match(r"^(?:[\w.]*Error|[\w.]*Exception|KeyboardInterrupt|SystemExit)\b", s):
                return
            file, row = self.frame
            self.frame = None
            msg, sev, col = s, "error", 1
        if sev == "error":
            self.has_error = True
        key = (file, row, col, sev, msg if len(msg) <= 1024 else hashlib.sha256(msg.encode()).digest())
        if key in self.items:
            return
        if len(self.items) >= self.LIMIT:
            self.omitted += 1
            if sev != "error" or not self.warning_keys:
                return
            del self.items[self.warning_keys.pop()]
        if sev == "warning":
            self.warning_keys.append(key)
        if len(msg) > 1024:
            msg = msg[:768] + " …（诊断已截断）… " + msg[-224:]
        self.items[key] = {"file": file, "line": row, "col": col, "severity": sev,
                           "message": msg, "source": "run"}
        self.version += 1


def parse_problems(text: str, root: str) -> list[dict]:
    diagnostics = _LogDiagnostics(root)
    for line in text.splitlines():
        diagnostics.feed(ANSI.sub("", line))
    return list(diagnostics.items.values())


def _rel(file: str, root: str) -> str | None:
    f = file.replace("\\", "/")
    if os.path.isabs(file):
        try:
            rel = os.path.relpath(file, root).replace("\\", "/")
            if WIN and rel.startswith("../") and ("~" in file or "~" in root) and not f.startswith("//"):
                rel = os.path.relpath(os.path.realpath(file), os.path.realpath(root)).replace("\\", "/")
        except ValueError:
            return None
        f = rel
    f = os.path.normpath(f).replace("\\", "/")
    return None if f == ".." or f.startswith("../") else f


def _child_env() -> dict:
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "FORCE_COLOR": "0",
           "NO_COLOR": "1"}
    # The launcher restricts Hub's own tool discovery. Project shell commands
    # such as existing "gradlew.bat check" need the user's original cmd policy.
    if WIN and env.get("NODEFAULTCURRENTDIRECTORYINEXEPATH") == "ProjectHub":
        del env["NODEFAULTCURRENTDIRECTORYINEXEPATH"]
    return env


class Run:
    """A long-running command with captured output (stdout+stderr merged)."""

    def __init__(self, proj: dict, command: str):
        self.id = uuid.uuid4().hex
        self.proj_id = proj["id"]
        self.root = proj["path"]
        self.command = command
        self.lines: list[dict] = []
        self.log_chars = 0
        self.first_line = 0
        self.diagnostics = _LogDiagnostics(self.root)
        self.stopped = False
        self.finished = threading.Event()
        self.started = time.time()
        self.ended: float | None = None
        self.code: int | None = None
        self._lock = threading.Lock()
        try:
            self.proc = subprocess.Popen(command, shell=True, cwd=self.root, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         env=_child_env(), creationflags=NO_WINDOW, start_new_session=not WIN)
        except OSError as exc:
            raise HubError(f"无法在项目目录 {self.root} 启动命令：{exc}") from exc
        self._eof = threading.Event()
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._wait_exit, daemon=True).start()

    # After the command exits, wait this long for the remaining output before calling it finished.
    # A background child (``start /b``, a daemonised server) can keep the pipe open indefinitely;
    # its later output is still collected, but it must not keep the run "running" or block Stop.
    LOG_GRACE = 2.0

    def _wait_exit(self) -> None:
        code = self.proc.wait()
        self._eof.wait(self.LOG_GRACE)
        with self._lock:
            self.code = code
            self.ended = time.time()
            self.finished.set()

    def _pump(self) -> None:
        assert self.proc.stdout
        stream = self.proc.stdout
        for raw in iter(lambda: stream.readline(16384), b""):
            clipped = len(raw) == 16384 and not raw.endswith(b"\n")
            for enc in ("utf-8", "gbk"):
                try:
                    text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                text = raw.decode("utf-8", "replace")
            text = ANSI.sub("", text.rstrip("\r\n"))
            if clipped:
                text += " …（单行输出已截断）"
            with self._lock:
                self.lines.append({"t": text, "err": bool(ERROR_HINT.search(CLEAN_SUMMARY.sub("", text)))})
                self.log_chars += len(text)
                self.diagnostics.feed(text)
                if len(self.lines) > 20000 or self.log_chars > 4_000_000:
                    drop = max(1, len(self.lines) // 4)
                    self.log_chars -= sum(len(line["t"]) for line in self.lines[:drop])
                    del self.lines[:drop]
                    self.first_line += drop
            # Publish the bounded prefix immediately, even if the tool waits before
            # terminating a long progress line. Keep one cursor position per line.
            if clipped:
                while chunk := stream.readline(16384):
                    if chunk.endswith(b"\n"):
                        break
        self.proc.stdout.close()
        self._eof.set()

    def stop(self) -> None:
        if self.finished.is_set():
            return
        if WIN:
            if self.proc.poll() is None:
                with self._lock:
                    result = subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                                            capture_output=True, creationflags=NO_WINDOW)
                    self.stopped = result.returncode == 0
                    if not self.stopped and self.proc.poll() is None:
                        raise HubError("停止进程失败，请重试")
        else:
            with self._lock:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                    self.stopped = True
                except ProcessLookupError:
                    pass
            if not self.finished.wait(1):
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if not self.finished.wait(5):
            raise HubError("仍在等待进程结束和日志收齐，请稍后重试")

    @property
    def running(self) -> bool:
        return not self.finished.is_set()

    def output(self, start: int = 0, *, tail: int | None = None, known_problems: int | None = None) -> dict:
        with self._lock:
            total = self.first_line + len(self.lines)
            start = min(max(self.first_line, start), total)
            if tail is not None:
                # The desktop console follows the most recent output after a burst.
                # Bound both the number of DOM rows and a batch of unusually long lines.
                lower = max(start, total - tail)
                chars = 0
                start = total
                while start > lower:
                    size = len(self.lines[start - self.first_line - 1]["t"])
                    if chars + size > 96 * 1024:
                        break
                    chars += size
                    start -= 1
            lines = self.lines[start - self.first_line:]
            running, code, ended, stopped = self.running, self.code, self.ended, self.stopped
            exit_problem = bool(code) and not stopped and not self.diagnostics.has_error
            version = 2 * self.diagnostics.version + int(exit_problem)
            problems = None if known_problems == version else list(self.diagnostics.items.values())
            omitted = self.diagnostics.omitted
            failed = bool(code) or self.diagnostics.has_error
        if problems is not None and exit_problem:
            problems.append({"file": "", "line": 0, "col": 0, "severity": "error",
                             "message": f"进程退出码 {code}，详见运行输出", "source": "run"})
        state = "running" if running else "stopped" if stopped else "failed" if failed else "completed"
        return {"id": self.id, "command": self.command, "running": running, "code": code, "state": state,
                "started": self.started, "ended": ended, "stopped": stopped, "lines": lines,
                "from": start, "next": total, "problemsVersion": version, "omittedProblems": omitted,
                **({"problems": problems} if problems is not None else {})}


def run_once(proj: dict, command: str | None = None, timeout: float = 30) -> dict:
    """Run a command for at most ``timeout`` seconds and report output + problems.

    Long-running servers are fine: if still alive at the timeout and no error was seen, the
    result reports ``alive: true`` and the process is stopped.
    """
    cmd = command or proj.get("run")
    if not cmd:
        raise HubError("项目没有配置运行命令，用 --cmd 指定")
    if not math.isfinite(timeout) or timeout < 0 or timeout > threading.TIMEOUT_MAX:
        raise HubError("观察时限须为有效的非负秒数。")
    r = Run(proj, cmd)
    try:
        alive = not r.finished.wait(timeout)
    finally:
        if r.running:
            r.stop()
    out = r.output()
    out["alive"] = alive
    if alive:
        out["state"] = "timeout"
    out["ok"] = (alive or out["code"] == 0) and not any(p["severity"] == "error" for p in out["problems"])
    return out
