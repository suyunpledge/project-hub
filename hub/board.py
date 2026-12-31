"""Per-project local handoff notes, kept outside the source checkout."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from collections import deque
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone

from . import core, push_lock, worktrees

# Small boards are cheaper to replace in one operation. Larger boards retain the
# same editable JSONL format and keep their byte offsets in a disposable index.
_INDEX_THRESHOLD = 256 * 1024


def path_for(project):
    key = project.get("boardKey") or os.path.normcase(project["path"])
    digest = hashlib.sha256((project["id"] + "\0" + key).encode()).hexdigest()
    return core.DATA_DIR / "boards" / digest / "留言板.jsonl"


def _sibling_projects(project):
    """Only boards with notes can affect a handoff. Never run Git in unrelated checkouts."""
    try:
        projects = core.load_catalog().get("projects", [])
    except (OSError, ValueError, core.HubError):
        return []
    candidates = []
    for other in projects:
        if other["id"] == project["id"]:
            continue
        try:
            if path_for(other).stat().st_size:
                candidates.append(other)
        except OSError:
            continue
    return worktrees.related(project, candidates)


def _read_entries_only(project):
    path = path_for(project)
    if not path.is_file() or path.stat().st_size == 0:
        return []
    with file_lock(path), _index(path) as db, path.open("rb") as stream:
        if db is None:
            return [json.loads(line) for line in deque(stream, maxlen=20) if line.strip()]
        rows = db.execute("SELECT pos FROM notes ORDER BY pos DESC LIMIT 20").fetchall()
        return [_read_at(stream, pos) for pos, in reversed(rows)]


def notes_for(project, shas):
    """Optional enrichment: never wait for a writer or repair/replace an index on a read."""
    path = path_for(project)
    if not shas or not path.is_file() or not path.stat().st_size:
        return {}
    lock = path.with_suffix(".lock")
    guard = push_lock.acquire(lock, wait=False, create_parent=False) if lock.exists() else nullcontext()
    try:
        with guard, path.open("rb") as stream:
            signature = _signature(path)
            if signature[2] < _INDEX_THRESHOLD:
                entries = [json.loads(line) for line in stream if line.strip()]
            else:
                cache = path.with_suffix(".sqlite3")
                with closing(sqlite3.connect(cache.absolute().as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                    state = db.execute("SELECT signature, pending FROM state").fetchone()
                    if not state or state[1] is not None or tuple(json.loads(state[0])) != signature:
                        raise core.HubError("留言板索引待刷新。")
                    marks = ",".join("?" for _ in shas)
                    positions = db.execute(f"SELECT pos FROM notes WHERE sha IN ({marks}) ORDER BY pos", tuple(shas))
                    entries = [_read_at(stream, pos) for pos, in positions]
            if signature != _signature(path):
                raise core.HubError("留言板已变化。")
    except push_lock.PushBusy:
        raise core.HubError("留言板正在写入。") from None
    return {item["sha"]: item for item in entries if isinstance(item, dict) and isinstance(item.get("sha"), str)
            and item["sha"] in shas}


def _merge_sibling_entries(project, entries, *, limit=20):
    siblings = _sibling_projects(project)
    if not siblings:
        return entries
    by_sha = {}
    ordered = []
    for item in entries:
        if isinstance(item, dict) and item.get("sha"):
            by_sha[item["sha"]] = item
        ordered.append(item)
    for other in siblings:
        try:
            for item in _read_entries_only(other):
                if not isinstance(item, dict):
                    continue
                sha = item.get("sha")
                if sha and sha in by_sha:
                    continue
                if sha:
                    by_sha[sha] = item
                ordered.append(item)
        except (OSError, ValueError, sqlite3.Error, core.HubError):
            continue
    ordered.sort(key=lambda e: e.get("time", "") if isinstance(e, dict) else "")
    return ordered[-limit:]


def recent(project, limit=5):
    """Best-effort read of the latest board entries (newest first, including linked worktrees)."""
    try:
        entries = _read_entries_only(project)
        merged = _merge_sibling_entries(project, entries, limit=20)
        return list(reversed(merged))[:limit]
    except (OSError, ValueError, sqlite3.Error, core.HubError):
        return []


def ensure(project):
    path = path_for(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch(exist_ok=True)
    return path


def file_lock(path):
    """Serialize board replacement with readers on Windows, independently for each board."""
    return push_lock.acquire(path.with_suffix(".lock"), wait=True, timeout=None)


def _signature(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _recover_append(path, previous, payload):
    """Complete our interrupted append only if the bytes on disk match its prefix."""
    current = _signature(path)
    start = previous[2]
    if current[:2] != previous[:2] or not start <= current[2] <= start + len(payload):
        return  # An external edit or replacement takes precedence. Reindex the actual file.
    if current[2] == start and current != previous:
        return
    with path.open("a+b") as stream:
        stream.seek(start)
        existing = stream.read(len(payload) + 1)
        if payload.startswith(existing):
            stream.write(payload[len(existing):])
            stream.flush()
            os.fsync(stream.fileno())


def _sync_index(db, path):
    db.execute("CREATE TABLE IF NOT EXISTS notes (pos INTEGER PRIMARY KEY, sha TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS by_sha ON notes (sha)")
    db.execute("CREATE TABLE IF NOT EXISTS state (signature TEXT, invalid INTEGER, pending BLOB)")
    state = db.execute("SELECT signature, pending FROM state").fetchone()
    if state:
        previous = tuple(json.loads(state[0]))
        if state[1] is not None:
            _recover_append(path, previous, state[1])
        elif previous == _signature(path):
            return

    # Legacy boards, manually edited boards and interrupted appends all rebuild
    # from the JSONL. Preserve every original byte, including malformed entries.
    signature = _signature(path)
    invalid = False
    with db, path.open("rb") as stream:
        db.execute("DELETE FROM notes")
        def offsets():
            nonlocal invalid
            pos = 0
            for line in stream:
                if line.strip():
                    sha = None
                    try:
                        entry = json.loads(line)
                        if isinstance(entry, dict):
                            sha = entry.get("sha")
                        else:
                            invalid = True
                    except (ValueError, UnicodeError):
                        invalid = True
                    yield pos, sha if isinstance(sha, str) else None
                pos += len(line)
        db.executemany("INSERT INTO notes VALUES (?, ?)", offsets())
        if signature != _signature(path):
            raise core.HubError("留言板在读取期间被修改，请重新打开。")
        db.execute("DELETE FROM state")
        db.execute("INSERT INTO state VALUES (?, ?, NULL)", (json.dumps(signature), invalid))


@contextmanager
def _index(path):
    cache = path.with_suffix(".sqlite3")
    if path.stat().st_size < _INDEX_THRESHOLD and not cache.exists():
        yield None
        return
    # The index contains only positions, except for a single unacknowledged append.
    # A damaged index is disposable. A damaged source board is never overwritten.
    for attempt in range(2):
        with closing(sqlite3.connect(cache)) as db:
            try:
                _sync_index(db, path)
            except sqlite3.DatabaseError as exc:
                if attempt or getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                    raise
            else:
                yield db
                return
        cache.unlink()


def _read_at(stream, pos):
    stream.seek(pos)
    return json.loads(stream.readline())


def read(project):
    path = path_for(project)
    try:
        with file_lock(path):
            ensure(project)
            with _index(path) as db, path.open("rb") as stream:
                if db is None:
                    entries = [json.loads(line) for line in deque(stream, maxlen=20) if line.strip()]
                else:
                    rows = db.execute("SELECT pos FROM notes ORDER BY pos DESC LIMIT 20").fetchall()
                    entries = [_read_at(stream, pos) for pos, in reversed(rows)]
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise core.HubError(f"无法读取留言板 {path_for(project)}：{exc}") from exc
    entries = _merge_sibling_entries(project, entries, limit=20)
    return {"path": str(path), "entries": entries}


def _find_entry_local(project, sha):
    path = path_for(project)
    if not path.is_file():
        return None
    with file_lock(path), _index(path) as db, path.open("rb") as stream:
        if db is not None:
            row = db.execute("SELECT pos FROM notes WHERE sha=? ORDER BY pos LIMIT 1", (sha,)).fetchone()
            return _read_at(stream, row[0]) if row else None
        key = sha.encode()
        for line in stream:
            if key in line:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("sha") == sha:
                    return entry
    return None


def find_entry(project, sha):
    found = _find_entry_local(project, sha)
    if found is not None:
        return found
    for other in _sibling_projects(project):
        try:
            found = _find_entry_local(other, sha)
            if found is not None:
                return found
        except (OSError, ValueError, sqlite3.Error, core.HubError):
            continue
    return None


def record(project, sha, goal=None, *, branch=None):
    if not isinstance(sha, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha):
        raise core.HubError("请提供已提交的完整 SHA。")
    root = project.get("networkGitRoot") or project["path"]
    if goal is not None and (not isinstance(goal, str) or not goal.strip()):
        raise core.HubError("留言目标不能为空。")
    if core.git(root, "cat-file", "-t", sha, check=False).strip() != "commit":
        raise core.HubError("项目中没有这笔提交，请核对 SHA。")
    meta = core.git(root, "show", "-s", "--format=%P%x00%B", sha, "--").rstrip("\n")
    parents, message = meta.split("\0", 1)
    refs = [parents.split()[0], sha] if parents else ["--root", sha]
    files = core.git(root, "diff-tree", "--no-commit-id", "--no-renames", "--no-relative", "--name-only",
                     "-r", "-z", *refs, "--")
    entry = {"sha": sha, "time": datetime.now(timezone.utc).isoformat(), "goal": goal or message,
             "files": files.rstrip("\0").split("\0") if files else []}
    if branch is not None:
        entry["branch"] = branch
    try:
        return _append(project, entry)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise core.HubError(f"无法写入留言板 {path_for(project)}：{exc}") from exc


def _append(project, entry):
    path = path_for(project)
    with file_lock(path):
        ensure(project)
        with _index(path) as db:
            if db is not None:
                if db.execute("SELECT invalid FROM state").fetchone()[0]:
                    raise core.HubError(f"留言板 {path} 含损坏的记录。请修复原文件后按 SHA 补记。")
                if not db.execute("SELECT 1 FROM notes WHERE sha=? LIMIT 1", (entry["sha"],)).fetchone():
                    _append_indexed(path, db, entry)
                return {"path": str(path), "recorded": True}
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


def _append_indexed(path, db, entry):
    previous = tuple(json.loads(db.execute("SELECT signature FROM state").fetchone()[0]))
    with path.open("a+b") as stream:
        if _signature(path) != previous:
            raise core.HubError("写入前留言板已被其他程序修改，请按 SHA 重试。")
        end = stream.seek(0, os.SEEK_END)
        separator = b""
        if end:
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                separator = b"\n"
        payload = separator + json.dumps(entry, ensure_ascii=False).encode("utf-8") + b"\n"
        # Commit the intent before touching the JSONL. A killed writer can leave
        # no bytes, part of the line or the complete line; the next opener reconciles all three.
        with db:
            db.execute("UPDATE state SET pending=?", (payload,))
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    current = _signature(path)
    if current[:2] != previous[:2] or current[2] != end + len(payload):
        # Another editor appended or replaced the file concurrently. Keep its bytes,
        # then verify our note in the authoritative file before acknowledging it.
        _sync_index(db, path)
        if not db.execute("SELECT 1 FROM notes WHERE sha=?", (entry["sha"],)).fetchone():
            raise core.HubError("写入期间留言板被其他程序替换，请按 SHA 补记。")
        return
    with db:
        db.execute("INSERT INTO notes VALUES (?, ?)", (end + len(separator), entry["sha"]))
        db.execute("UPDATE state SET signature=?, pending=NULL", (json.dumps(current),))


def commit(project, branch, message, files=None, base=None, author=None, allow_empty=False, *,
           goal=None, expected_head=None, if_changed=False, request_id=None):
    from . import commit_request
    network = bool(project.get("networkWorktree") or project.get("networkGitStorage"))
    if not network:
        from .network_commit import local_git_network_layout
        layout = ({"networkWorktree": True} if core.is_network_worktree(project["path"])
                  else local_git_network_layout(project["path"]))
        if layout:
            core.remember_network_worktree(project, layout)
            project = {**project, **layout}
            network = True
    if network and request_id is None:
        request_id = uuid.uuid4().hex
    if request_id is not None:
        commit_request.validate(request_id)
    args = dict(project=project, branch=branch, message=message, files=files, base=base, author=author,
                allow_empty=allow_empty, goal=goal, expected_head=expected_head, if_changed=if_changed,
                request_id=request_id)
    try:
        return core.network_commit(args) if network else _commit(**args)
    except core.HubError as exc:
        if request_id:
            exc.details.setdefault("requestId", request_id)
        raise


def _commit(project, branch, message, files=None, base=None, author=None, allow_empty=False, *,
            goal=None, expected_head=None, if_changed=False, request_id=None):
    from . import commit_request
    if goal is not None and (not isinstance(goal, str) or not goal.strip()):
        raise core.HubError("留言目标不能为空。")
    if not isinstance(if_changed, bool) or (allow_empty and if_changed):
        raise core.HubError("ifChanged 需要布尔值，且不能与 allow-empty 同时使用。", code="invalid_commit_mode")
    project_ref = "id:" + project["id"]
    path = path_for(project)

    def submit(before_publish=None):
        proof = {"before_publish": before_publish} if before_publish is not None else {}
        try:
            return core.commit_to_branch(project["path"], branch, message, files, base, author, allow_empty,
                                         expected_head=expected_head, if_changed=if_changed, **proof)
        except core.HubError as exc:
            if not if_changed or exc.details.get("code") != "no_changes":
                raise
            return {"branch": exc.details["branch"], "head": exc.details.get("head"),
                    "status": "no_changes", "committed": False, "sha": None, "nextPreviewArguments": None,
                    "message": "选定范围没有待提交的改动。"}
    finalizers = []
    try:
        with core._repository_write_lock(project["path"], preserve_checkout=True, expected_root=project.get("networkGitRoot")):
            if request_id is None:
                result = submit()
            else:
                intent = {"branch": branch or "", "message": message, "files": files, "base": base, "author": author,
                          "allowEmpty": allow_empty, "goal": goal, "expectedHead": expected_head, "ifChanged": if_changed}
                result = commit_request.run(project["path"], request_id, intent, submit, after_unlock=finalizers.append,
                                            receipt_path=project.get("networkGitRoot"))
    except core.HubError as exc:
        if exc.details.get("code") == "commit_conflict":
            notes = recent(project, limit=5)
            if notes:
                exc.details.setdefault("recentBoard", notes)
            for item in exc.details.get("conflictingCommits", []):
                try:
                    entry = find_entry(project, item["sha"])
                    if entry and entry.get("goal"):
                        item["goal"] = entry["goal"]
                except (OSError, ValueError, sqlite3.Error, core.HubError):
                    pass
        raise
    if result.get("status") == "no_changes":
        return {**result, "project": project_ref}
    receipt = {**result, "status": "committed", "committed": True}
    if result["branch"]:
        receipt["nextPreviewArguments"] = {"project": project_ref, "branch": result["branch"],
                                           "dryRun": True, "expectedSha": result["sha"]}
    else:
        receipt["nextPreviewArguments"] = None
        receipt["nextPreviewHint"] = "提交位于分离的 HEAD。请先为这笔提交建立分支，再用此 SHA 预演推送。"
    retry_note = {"project": project_ref, "sha": result["sha"], "goal": goal or message}
    checkpoint = {**receipt, "board": {"path": str(path), "recorded": False, "pending": True,
                  "message": "提交 SHA 已确认，留言登记状态待核实。可用原 requestId 重试或按 SHA 补记。",
                  "retryArguments": retry_note, "openArguments": {"project": project_ref}}}
    if finalizers:
        checkpoint["requestReceiptPending"] = True
    if not core.start_network_finalizer(checkpoint):
        return checkpoint
    try:
        if (result.get("replayed") or result.get("recovered")) and find_entry(project, result["sha"]) is not None:
            note = {"path": str(path), "recorded": True}
        else:
            core._begin_repository_mutation(git_metadata=False)
            note = record(project, result["sha"], goal, branch=result["branch"])
        note["message"] = "已记录提交目标和改动范围，请打开项目留言板查看。"
    except (OSError, ValueError, sqlite3.Error, core.HubError) as exc:
        note = {"path": str(path), "recorded": False, "message": f"提交已成功，留言未保存：{exc}。请按 SHA 补记留言。"}
        note["retryArguments"] = retry_note
    for finalize in finalizers:
        finalize()
    return {**receipt, **result, "board": {**note, "openArguments": {"project": project_ref}}}
