"""Stream Git's display output without retaining a complete large patch in memory."""
from __future__ import annotations

import codecs
import os
import subprocess
import tempfile
from contextlib import contextmanager

from . import core


PATCH_BYTES = 400_000
PATCH_LINES = 4_000


@contextmanager
def _output(path, args):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8",
           **(getattr(core._git_extra, "env", None) or {})}
    with tempfile.TemporaryFile() as stderr, subprocess.Popen(
            ["git", "-c", "core.quotepath=false", "-C", path, *args], stdout=subprocess.PIPE,
            stderr=stderr, stdin=subprocess.DEVNULL, env=env, creationflags=core.NO_WINDOW) as proc:
        try:
            yield proc, stderr
        finally:
            proc.stdout.close()
            # Git for Windows may launch a second git.exe. Let the broken pipe reach
            # the writer and the launcher reap it before releasing the checkout.
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                if core.WIN:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
                                   creationflags=core.NO_WINDOW)
                if proc.poll() is None:
                    proc.kill()


def _check(proc, stderr, allowed=(0,)):
    if proc.wait() not in allowed:
        stderr.seek(0)
        raise core.HubError(stderr.read(4096).decode("utf-8", "replace").strip() or "Git 无法读取仓库数据。")


def patch(path, args, *, no_index=False):
    with _output(path, args) as (proc, stderr):
        data = proc.stdout.read(PATCH_BYTES + 1)
        truncated = len(data) > PATCH_BYTES
        if not truncated:
            _check(proc, stderr, (0, 1) if no_index else (0,))
    lines = data[:PATCH_BYTES].split(b"\n", PATCH_LINES)
    if len(lines) > PATCH_LINES and lines[-1]:
        lines[-1] = b""
        truncated = True
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    return {"diff": decoder.decode(b"\n".join(lines), final=not truncated), "truncated": truncated}


def _fields(stream):
    # -z records can cross chunks. Git paths contain no NUL, including on Unix.
    tail = b""
    while chunk := stream.read1(65536):
        parts = (tail + chunk).split(b"\0")
        tail = parts.pop()
        yield from parts
    if tail:
        yield tail


def _numstat(stream):
    fields = _fields(stream)
    for field in fields:
        add, remove, name = field.split(b"\t", 2)
        if not name:  # Renames/copies carry separate old and new NUL-delimited paths.
            previous, name = next(fields), next(fields)
            name = previous + b" => " + name
        yield add, remove, name


def range_stats(path, base, sha, file_limit):
    # A new destination branch is compared with an empty tree in this repository's object format.
    tree = base or core.git(path, "hash-object", "-t", "tree", "--stdin", input="").strip()
    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-z"]
    files = []
    displayed = {}
    count = 0
    with _output(path, [*args, "--numstat", tree, sha, "--"]) as (proc, stderr):
        for add, remove, name in _numstat(proc.stdout):
            count += 1
            if file_limit is None or len(files) < file_limit:
                row = {"path": name.decode("utf-8", "replace"), "added": add.decode(),
                       "deleted": remove.decode(), "revision": sha}
                files.append(row)
                displayed[name] = row
        _check(proc, stderr)
    if base and displayed:
        # Even binary and empty files can be deleted. Only retain revision information
        # for the visible rows; the deletion list of a large release can be much longer.
        with _output(path, [*args, "--diff-filter=D", "--name-only", tree, sha, "--"]) as (proc, stderr):
            for name in _fields(proc.stdout):
                if name in displayed:
                    displayed[name]["revision"] = base
            _check(proc, stderr)
    return {"files": files, "fileCount": count}


def commit_stats(path, sha, file_limit):
    files = []
    count = added = deleted = 0
    args = ["show", "--format=", "--no-show-signature", "--no-ext-diff", "--no-textconv", "--numstat", "-z", sha, "--"]
    with _output(path, args) as (proc, stderr):
        for add, remove, name in _numstat(proc.stdout):
            count += 1
            added += int(add) if add.isdigit() else 0
            deleted += int(remove) if remove.isdigit() else 0
            if file_limit is None or len(files) < file_limit:
                files.append({"path": name.decode("utf-8", "replace"), "add": add.decode(), "del": remove.decode()})
        _check(proc, stderr)
    return {"files": files, "fileCount": count, "added": added, "deleted": deleted,
            "filesTruncated": len(files) < count}
