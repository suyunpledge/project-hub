"""Project Hub HTTP server (127.0.0.1 only) — JSON API + static UI + project preview."""
from __future__ import annotations

import codecs
import json
import mimetypes
import os
import subprocess
import sys
import threading
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import agent_profiles, board, core, git_requests, github, manage, push_review, search

STATIC = os.path.join(os.path.dirname(__file__), "static")
RUNS: dict[str, core.Run] = {}          # project id -> latest run
WATCHERS: dict[str, core.Watcher] = {}  # project id -> Watcher
_runtime_condition = threading.Condition()
_busy_projects: set[str] = set()
_runtime_phase = "open"
_runtime_generation = 0
PREVIEW_PORT = 0
_INSTANCE = os.urandom(16).hex()


def _project(pid: str) -> dict:
    return core.find_project(pid, prefer_id=True)


@contextmanager
def _runtime_project(ref: str):
    """Serialize changes to one project, including removal and aliases of the same ID."""
    with _runtime_condition:
        generation = _runtime_generation
        original = None
        while True:
            if _runtime_phase != "open" or generation != _runtime_generation:
                raise core.HubError("服务正在关闭，请在重启后重试。", code="server_stopping")
            proj = _project(ref)
            pid = proj["id"]
            if original is not None and (pid, proj.get("boardKey")) != original:
                raise core.HubError("等待期间项目登记已更换，请刷新项目后重试。", code="project_changed")
            if pid not in _busy_projects:
                _busy_projects.add(pid)
                break
            # A removal can finish while waiting. Resolve the live registration again.
            original = (pid, proj.get("boardKey"))
            _runtime_condition.wait_for(lambda: pid not in _busy_projects or generation != _runtime_generation)
    try:
        yield proj
    finally:
        with _runtime_condition:
            _busy_projects.remove(pid)
            _runtime_condition.notify_all()


# ---------------------------------------------------------------- handlers

def api_get(path: str, q: dict) -> object:
    parts = [unquote(part) for part in path.strip("/").split("/")[1:]]
    one = lambda k, d=None: q.get(k, [d])[0]  # noqa: E731
    if parts == ["config"]:
        return {"previewPort": PREVIEW_PORT, "root": str(core.ROOT), "instance": _INSTANCE,
                "cliCommand": agent_profiles.cli_command(),
                "cliDirectory": str(core.ROOT.parent if core.INSTALLED else core.ROOT), "installed": core.INSTALLED}
    if parts == ["registry"]:
        reg = core.load_catalog()
        for p in reg["projects"]:
            p["exists"] = os.path.isdir(p["path"])
            p["watching"] = p["id"] in WATCHERS
            run = RUNS.get(p["id"])
            p["running"] = bool(run and run.running)
            pending = core.active_preview_summary(p["id"], warm_only=True)
            if pending:
                p["pendingPush"] = pending
        return reg
    if parts == ["activity"]:
        from . import activity
        return activity.catalog(int(one("limit", "20")))
    if parts == ["scan"]:
        return core.scan(one("root", os.path.expanduser("~")), int(one("depth", "2")))
    if parts == ["search"]:
        rows = search.search_projects(one("q", ""), one("group") or None, q.get("tag", []), one("kind") or None,
                                      fuzzy=one("strict") != "1")
        if one("view") == "ids":
            return [row["id"] for row in rows]
        if one("view") == "matches":
            return [{k: row[k] for k in ("id", "matchedName", "matchSource", "fuzzy") if k in row} for row in rows]
        if one("view") == "page":
            limit = max(1, int(one("limit", "50")))
            return {"projects": rows[:limit], "total": len(rows)}
        return rows[:50]
    if parts == ["grep"]:
        return search.grep(one("pattern", ""), q.get("project") or None, one("group") or None, q.get("tag", []),
                           one("regex") == "1", one("case") != "1", q.get("glob", []), int(one("max", "30")),
                           whole_word=one("word") == "1")
    if parts == ["overview"]:
        return manage.overview(one("group") or None)
    if parts == ["github"]:
        return github.status(verify=one("verify", "1") == "1")
    if parts == ["mcp-config"]:
        return agent_profiles.config_snippets(workflow=one("workflow") == "1")
    if len(parts) >= 2 and parts[0] == "projects":
        proj = _project(parts[1])
        root = proj["path"]
        sub = parts[2] if len(parts) > 2 else ""
        if sub == "":
            return {**proj, "detect": core.detect(root), "gitInfo": core.git_info(root)}
        if sub == "files":
            if one("view") == "page":
                return core.file_page(root, one("ref") or None, one("q", ""),
                                      int(one("offset", "0")), int(one("limit", "300")))
            return core.list_files(root, one("ref") or None)
        if sub == "file":
            return core.read_file(root, one("path"), one("ref") or None)
        if sub == "log":
            ref = one("ref") or "HEAD"
            if "pageSize" in q:
                size, offset = int(one("pageSize")), int(one("offset", "0"))
                if not 1 <= size <= 200 or offset < 0:
                    raise core.HubError("历史记录每页支持 1 至 200 项，起始位置不能为负。")
                return core.git_log_page(root, ref, size, offset, one("path"))
            n = int(one("n", "80"))
            if n < 0:
                raise core.HubError("历史记录条数不能为负。")
            return core.git_log(root, ref, n, one("path"))
        if sub == "commit":
            limit = int(one("fileLimit")) if "fileLimit" in q else None
            if limit is not None and limit < 0:
                raise core.HubError("文件条数不能为负。")
            return core.git_show_commit(root, one("sha") or "HEAD", file_limit=limit)
        if sub == "push-review":
            return push_review.read(proj, one("previewId"), status_only=one("statusOnly") == "1",
                                    wait_seconds=float(one("wait", "0") or 0))
        if sub == "push-history":
            return core.push_history(proj["id"], int(one("limit", "20")))
        if sub == "activity":
            from . import activity
            return activity.recent(proj, int(one("limit", "20")))
        if sub == "board":
            return board.read(proj)
        if sub == "diff":
            return core.git_diff_preview(root, one("path"), one("staged") == "1")
        if sub == "problems":
            w = WATCHERS.get(proj["id"])
            if not w:
                return {"state": "off", "problems": [], "version": 0}
            known = int(one("version")) if one("id") == w.id and one("version") else None
            return w.snapshot(known)
        if sub == "run":
            run = RUNS.get(proj["id"])
            if not run:
                return {"running": False, "lines": [], "next": 0, "problems": [], "id": None}
            same_run = one("id", run.id) == run.id
            cursor = int(one("from", "0")) if same_run else 0
            tail = min(1000, max(1, int(one("tail")))) if one("tail") else None
            known = int(one("problemsVersion")) if one("id") == run.id and one("problemsVersion") else None
            return run.output(cursor, tail=tail, known_problems=known)
    raise core.HubError(f"未知接口：{path}")


def api_post(path: str, body: dict) -> object:
    parts = [unquote(part) for part in path.strip("/").split("/")[1:]]
    if parts == ["projects"]:
        return core.add_project(body["path"], body.get("group", "default"), body.get("name"))
    if parts == ["scan"]:
        _, added = core.register_projects(body["paths"], body.get("group", "default"),
                                          group_id=body.get("groupId"))
        return {"added": added}
    if parts == ["groups"]:
        return {"id": core.set_group([], body["name"], body.get("color"))["group"]}
    if len(parts) == 2 and parts[0] == "groups":
        core.edit_group(parts[1], body.get("name"), body.get("color"), body.get("description"),
                        bool(body.get("delete")))
        return {"ok": True}
    if parts == ["pick-folder"]:
        return {"path": pick_folder(body.get("title", "选择项目文件夹"))}
    if parts == ["batch"]:
        return {"projects": manage.batch(body.get("projects") or [], body.get("group"), body.get("addTags"),
                                         body.get("removeTags"), body.get("pinned"))}
    if parts == ["prune"]:
        return manage.prune(dry_run=not body.get("yes"))
    if parts == ["github", "connect"]:
        return github.connect(body.get("mode", "token"), body.get("token"), body.get("grants"),
                              body.get("defaultPrivate", True))
    if parts == ["github", "disconnect"]:
        github.disconnect()
        return {"ok": True}
    if parts == ["github", "grants"]:
        return github.set_grants(body.get("grants"), body.get("defaultPrivate"))
    if len(parts) >= 3 and parts[0] == "projects":
        action = parts[2]
        if action in ("run", "stop", "watch", "remove"):
            with _runtime_project(parts[1]) as proj:
                return _change_runtime(proj, action, body)
        proj = _project(parts[1])
        root, action = proj["path"], parts[2]
        if action == "remote-status":
            return git_requests.remote_status(proj, body)
        if action == "confirm-push":
            return core.push_project(proj, None, None, None, False, body.get("previewId"), use_preview_target=True)
        if action == "decline-push":
            return core.decline_preview(proj["id"], body.get("previewId"), body.get("reviewNote", ""))
        if action == "sync":
            return core.sync_branch(proj, body.get("branch") or None, body.get("remote") or None,
                                    body.get("fromBranch") or None, strategy=body.get("strategy") or "rebase",
                                    use_fetch_url=body.get("source") == "upstream", **git_requests.recovery_guards(body))
        if action == "board-record":
            return board.record(proj, body.get("sha", ""), body.get("goal"))
        if action == "pin":
            manage.set_pinned([proj["id"]], bool(body.get("pinned", True)))
            return {"ok": True}
        if action == "relocate":
            return manage.relocate(proj["id"], body["path"])
        if action == "publish":
            # the user clicked it in the Hub: no agent grant needed, the GitHub connection still is
            return github.publish("id:" + proj["id"], body.get("repoName") or None, body.get("private"),
                                  body.get("description"), body.get("org") or None, body.get("remote") or "origin",
                                  None, bool(body.get("existing")), check_grant=False)
        if action == "update":
            return core.update_project(proj["id"], body)
        if action == "git-init":
            core.git_init(root)
            return {"ok": True}
        if action == "commit":
            return git_requests.commit(proj, body)
        if action == "checkout":
            core.checkout(root, body["branch"], bool(body.get("create")))
            return {"ok": True}
        if action == "branch":
            core.create_branch(root, body["name"], body.get("base", "HEAD"))
            return {"ok": True}
        if action == "save":
            core.write_file(root, body["path"], body["content"], body.get("version"))
            return {"ok": True}
        if action == "preview":
            import webbrowser
            entry = body.get("file") or proj.get("preview") or "index.html"
            full = core.safe_join(root, entry)
            if os.path.isdir(full):
                full = core.safe_join(root, os.path.join(entry, "index.html"))
            if not os.path.isfile(full):
                raise core.HubError("预览文件不存在，请重新选择文件或修改项目设置。")
            rel = os.path.relpath(full, os.path.realpath(root)).replace(os.sep, "/")
            url = f"http://127.0.0.1:{PREVIEW_PORT}/preview/{quote(proj['id'], safe='')}/{quote(rel)}"
            if not webbrowser.open(url):
                raise core.HubError(f"未能打开默认浏览器，可手动打开 {url}")
            return {"ok": True}
        if action == "open":
            core.open_in(root, body.get("target", "vscode"), body.get("file"), body.get("line"))
            return {"ok": True}
        if action == "check":
            return core.full_check(proj, with_command=body.get("command", True))
    raise core.HubError(f"未知接口：{path}")


def pick_folder(title: str) -> str:
    """Native folder dialog (tkinter in a child process, so it never blocks the server)."""
    code = ("import tkinter as t, tkinter.filedialog as f, sys;"
            "r=t.Tk(); r.withdraw(); r.attributes('-topmost', True);"
            "sys.stdout.buffer.write((f.askdirectory(title=sys.argv[1]) or '').encode('utf-8'))")
    import importlib.util
    if importlib.util.find_spec("tkinter") is None and os.name == "nt":
        # The bundled (embeddable) Python has no tkinter: use the Windows folder dialog instead.
        ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;Add-Type -AssemblyName System.Windows.Forms;"
              "$d=New-Object System.Windows.Forms.FolderBrowserDialog;$d.Description=$env:HUB_TITLE;"
              "$d.ShowNewFolderButton=$true;"
              "if($d.ShowDialog((New-Object System.Windows.Forms.Form -Property @{TopMost=$true}))-eq'OK'){$d.SelectedPath}")
        r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, timeout=600,
                           env={**os.environ, "HUB_TITLE": title}, creationflags=core.NO_WINDOW)
        out = r.stdout.decode("utf-8", "replace").strip()
        return os.path.normpath(out) if out else ""
    exe = sys.executable.replace("python.exe", "pythonw.exe") if os.name == "nt" else sys.executable
    if not os.path.exists(exe):
        exe = sys.executable
    r = subprocess.run([exe, "-c", code, title], capture_output=True, timeout=600)
    return os.path.normpath(r.stdout.decode("utf-8", "replace").strip()) if r.stdout.strip() else ""


def _change_runtime(proj, action, body):
    pid = proj["id"]
    if action == "run":
        cmd = body.get("command") or proj.get("run")
        if not isinstance(cmd, str) or not cmd.strip():
            raise core.HubError("没有运行命令")
        old = RUNS.get(pid)
        if "previousId" in body and body["previousId"] != (old.id if old else None):
            raise core.HubError("另一窗口已启动新的运行。本次操作已取消，请核对最新输出后重试。", code="run_changed")
        if old and old.running:
            old.stop()
        run = core.Run(proj, cmd)
        RUNS[pid] = run
        return {"id": run.id}
    if action == "stop":
        run = RUNS.get(pid)
        if run and body.get("id", run.id) != run.id:
            return {"ok": False, "message": "当前运行已变化，本次停止已取消。"}
        if run:
            run.stop()
        return {"ok": True}
    if action == "watch":
        if body.get("on", True):
            if pid not in WATCHERS:
                WATCHERS[pid] = core.Watcher(proj)
        elif pid in WATCHERS:
            WATCHERS[pid].stop()
            del WATCHERS[pid]
        return {"watching": pid in WATCHERS}
    if action == "remove":
        _stop_all(pid)
        core.remove_project(pid)
        return {"ok": True}
    raise core.HubError(f"未知运行操作：{action}")


def _stop_all(pid: str) -> None:
    run = RUNS.get(pid)
    try:
        if run:
            run.stop()
            del RUNS[pid]
    finally:
        watcher = WATCHERS.get(pid)
        if watcher:
            watcher.stop()
            del WATCHERS[pid]


def _preview_charset(fh, size):
    """Recognize the supported source encodings without buffering a large text asset."""
    first = fh.read(min(size, 65536))
    if len(first) == size:
        result = core._source_encoding(first)
    else:
        if first.startswith((b"\xff\xfe", b"\xfe\xff")):
            names = ["utf-16-le" if first.startswith(b"\xff\xfe") else "utf-16-be"]
        else:
            names = [] if b"\0" in first[:8000] else ["utf-8", "gbk"]
        decoders = {name: codecs.getincrementaldecoder(name)() for name in names}
        chunk, remaining = first, size - len(first)
        while decoders:
            for name, decoder in list(decoders.items()):
                try:
                    decoded = decoder.decode(chunk, final=not remaining)
                    if name.startswith("utf-16") and "\0" in decoded:
                        del decoders[name]
                except UnicodeDecodeError:
                    del decoders[name]
            if not remaining or not chunk:
                break
            chunk = fh.read(min(remaining, 65536))
            remaining -= len(chunk)
        result = next(iter(decoders), None)
    fh.seek(0)
    return {"utf-8-sig": "utf-8", "utf-16-le": "utf-16le", "utf-16-be": "utf-16be"}.get(result, result)


class Handler(BaseHTTPRequestHandler):
    server_version = "ProjectHub/1.0"

    def log_message(self, fmt, *args):  # quiet
        pass

    def _host_ok(self) -> bool:
        # Blocks DNS rebinding: only localhost names may address this server.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in ("127.0.0.1", "localhost", "::1")

    def _send(self, code: int, data: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # A tab can close after the operation committed. Never send a
            # second, misleading error response on the disconnected socket.
            self.close_connection = True

    def _json(self, code: int, obj: object) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _guard(self, fn):
        if not self._host_ok():
            return self._json(403, {"error": "forbidden host"})
        try:
            self._json(200, fn())
        except core.HubError as e:
            code = e.details.get("code")
            if code == "server_stopping":
                status = 503
            elif (e.details.get("conflict") or e.details.get("reason") == "superseded" or e.details.get("requestId")
                  or code in ("preview_already_pushed", "preview_declined", "run_changed", "project_changed")
                  or (e.details.get("status") == "reconcile" and e.details.get("destinations"))):
                status = 409
            else:
                status = 400
            self._json(status, {**e.details, "error": str(e)})
        except (KeyError, ValueError, OSError) as e:
            self._json(400, {"error": f"{type(e).__name__}: {e}"})
        except Exception as e:  # pragma: no cover
            traceback.print_exc()
            self._json(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        if u.path.startswith("/api/"):
            return self._guard(lambda: api_get(u.path, parse_qs(u.query)))
        if not self._host_ok():
            return self._json(403, {"error": "forbidden host"})
        rel = u.path.lstrip("/") or "index.html"
        return self._static(STATIC, rel)

    def do_POST(self):  # noqa: N802
        # Custom header forces a CORS preflight, which we never grant -> no cross-site POSTs.
        if self.headers.get("X-Hub") != "1":
            return self._json(403, {"error": "missing X-Hub header"})
        def dispatch():
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0:
                raise core.HubError("请求长度无效")
            body = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(body, dict):
                raise core.HubError("请求内容必须是 JSON 对象")
            return api_post(urlparse(self.path).path, body)

        self._guard(dispatch)

    def _static(self, base: str, rel: str) -> None:
        try:
            full = core.safe_join(base, rel)
        except core.HubError:
            return self._json(403, {"error": "forbidden"})
        if os.path.isdir(full):
            try:
                full = core.safe_join(base, os.path.join(rel, "index.html"))
            except core.HubError:
                return self._json(403, {"error": "forbidden"})
        if not os.path.isfile(full):
            return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                encoding = _preview_charset(fh, size)
                if encoding:
                    ctype += "; charset=" + encoding
            try:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                remaining = size
                while remaining and (chunk := fh.read(min(remaining, 65536))):
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def _preview(self, rest: str) -> None:
        pid, _, rel = rest.partition("/")
        try:
            proj = _project(pid)
        except core.HubError as e:
            return self._json(404, {"error": str(e)})
        self._static(proj["path"], rel or proj.get("preview") or "index.html")


class PreviewHandler(Handler):
    """Serves project files on a *separate origin*, so previewed pages can't call the API."""

    def do_GET(self):  # noqa: N802
        if not self._host_ok():
            return self._json(403, {"error": "forbidden host"})
        u = urlparse(self.path)
        if not u.path.startswith("/preview/"):
            return self._send(404, b"not found", "text/plain")
        self._preview(unquote(u.path[len("/preview/"):]))

    def do_POST(self):  # noqa: N802
        self._json(403, {"error": "read-only"})


# Browsers reject these even on loopback. An OS with a customized ephemeral
# range can hand us e.g. 5060 on bind(0). See https://fetch.spec.whatwg.org/#port-blocking
_RESTRICTED_PORTS = frozenset({
    1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79, 87, 95, 101, 102, 103, 104,
    109, 110, 111, 113, 115, 117, 119, 123, 135, 137, 139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515,
    526, 530, 531, 532, 540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723, 2049,
    3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080,
})


def _browser_listener(factory, handler, port):
    if port in _RESTRICTED_PORTS:
        raise core.HubError(f"浏览器禁止访问端口 {port}。请选择其他端口或用 --port 0 自动分配。",
                            code="restricted_browser_port", port=port)
    for _ in range(16):
        listener = factory(("127.0.0.1", port), handler)
        if listener.server_address[1] not in _RESTRICTED_PORTS:
            return listener
        listener.server_close()
    raise OSError("未分配到浏览器可用的本机端口。")


class HubHTTPServer(ThreadingHTTPServer):
    preview: ThreadingHTTPServer | None = None

    def server_close(self) -> None:
        super().server_close()
        if self.preview:
            self.preview.shutdown()
            self.preview.server_close()
            self.preview = None


def start(port: int = 8790) -> tuple[ThreadingHTTPServer, str]:
    """Bind both servers and start them on background threads. Returns (httpd, url)."""
    global PREVIEW_PORT, _runtime_phase
    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("application/javascript", ".mjs")
    httpd = _browser_listener(HubHTTPServer, Handler, port)
    httpd.daemon_threads = True
    preview_port = port + 1 if 0 < port < 65535 else 0
    if preview_port in _RESTRICTED_PORTS:
        preview_port = 0
    port = httpd.server_address[1]
    try:
        try:
            preview = _browser_listener(ThreadingHTTPServer, PreviewHandler, preview_port)
        except OSError:
            if not preview_port:
                raise
            preview = _browser_listener(ThreadingHTTPServer, PreviewHandler, 0)
    except OSError:
        httpd.server_close()
        raise
    preview.daemon_threads = True
    with _runtime_condition:
        _runtime_condition.wait_for(lambda: _runtime_phase != "closing")
        _runtime_phase = "open"
    PREVIEW_PORT = preview.server_address[1]
    threading.Thread(target=preview.serve_forever, daemon=True).start()
    httpd.preview = preview
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{port}/"


def shutdown() -> None:
    global _runtime_phase, _runtime_generation
    first_error = None
    with _runtime_condition:
        _runtime_condition.wait_for(lambda: _runtime_phase != "closing")
        _runtime_phase = "closing"
        _runtime_generation += 1
        _runtime_condition.notify_all()
        _runtime_condition.wait_for(lambda: not _busy_projects)
    try:
        for pid in dict.fromkeys((*RUNS, *WATCHERS)):
            try:
                _stop_all(pid)
            except (core.HubError, OSError) as exc:
                if first_error is None:
                    first_error = exc
    finally:
        with _runtime_condition:
            _runtime_phase = "closed"
            _runtime_condition.notify_all()
    if first_error:
        raise first_error


def write_endpoint(url: str) -> None:
    try:
        with core._reg_lock, core._file_lock():
            tmp = core.DATA_DIR / f"server.{os.getpid()}.tmp"
            tmp.write_text(json.dumps({"url": url, "pid": os.getpid(), "instance": _INSTANCE}), "utf-8")
            tmp.replace(core.DATA_DIR / "server.json")
    except OSError:
        pass


def clear_endpoint(url: str) -> None:
    try:
        with core._reg_lock, core._file_lock():
            ep = core.DATA_DIR / "server.json"
            if ep.is_file():
                owner = json.loads(ep.read_text("utf-8"))
                if owner.get("url") == url and owner.get("instance") == _INSTANCE:
                    ep.unlink()
    except (OSError, ValueError):
        pass


def serve(port: int = 8790, open_browser: bool = False) -> None:
    httpd, url = start(port)
    write_endpoint(url)
    print(f"Project Hub 已启动：{url}  (Ctrl+C 退出)", flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        clear_endpoint(url)
        httpd.shutdown()
        httpd.server_close()
        shutdown()
