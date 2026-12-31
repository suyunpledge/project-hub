"""Find related registrations from the selected repository, without probing the whole catalog."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import time

from . import core, network_commit


def _pointer(file):
    info = file.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size > 8192 or
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return None
    with file.open("rb") as stream:
        return os.fsdecode(stream.read(8192)).rstrip("\r\n")


def locations(project, logs):
    """Resolve a HEAD log by its worktree ID, never by matching the same tip SHA.

    A linked checkout must point back at that exact administrative directory.
    Missing, moved or network checkouts keep their log name only.
    """
    if not logs or project.get("networkWorktree") or project.get("networkGitStorage"):
        return {}
    result = core._run_git(project["path"], "rev-parse", "--path-format=absolute",
                           "--git-common-dir", "--show-toplevel")
    fields = os.fsdecode(result.stdout).splitlines()
    if result.returncode or len(fields) != 2:
        return {}
    common, root = map(Path, fields)
    network = network_commit._network_path_checker()
    paths = {}
    for log in logs:
        if log == "HEAD":
            paths[log] = str(root)
            continue
        if log == "main-worktree/HEAD" and common.name == ".git":
            paths[log] = str(common.parent)
            continue
        parts = log.split("/")
        if len(parts) != 3 or parts[0] != "worktrees" or parts[1] in ("", ".", "..") or any(
                sep in parts[1] for sep in ("\\", ":")):
            continue
        admin = common / "worktrees" / parts[1]
        try:
            if network_commit._network_pointer(admin, network) or admin.resolve() != admin:
                continue
            target = _pointer(admin / "gitdir")
            if not target:
                continue
            marker = Path(os.path.abspath(admin / target))
            if marker.name != ".git" or network_commit._network_pointer(marker, network):
                continue
            back = _pointer(marker)
            if back and back.startswith("gitdir: ") and _same_admin(marker.parent, back[8:], admin, network):
                paths[log] = str(marker.parent)
        except (OSError, ValueError, RuntimeError):
            continue
    return paths


def _same_admin(root, pointer, admin, network):
    actual = Path(os.path.abspath(root / pointer))
    return not network_commit._network_pointer(actual, network) and actual.resolve() == admin


def related(project, candidates):
    """Match live worktree roots, verifying nested packages against Git separately.

    The recorded gitCommonDir is only a hint. Older registrations lack it and
    moving a folder or replacing its repository can invalidate a saved value.
    """
    if project.get("networkWorktree") or project.get("networkGitStorage"):
        return []
    others = [p for p in candidates if p["id"] != project["id"] and
              not p.get("networkWorktree") and not p.get("networkGitStorage")]
    if not others:
        return []
    try:
        with core.git_environment({"GIT_NO_LAZY_FETCH": "1"}, deadline=time.monotonic() + 5):
            listing = core._run_git(project["path"], "worktree", "list", "--porcelain", "-z")
            if listing.returncode:
                return []
            roots = set()
            for record in listing.stdout.split(b"\0\0"):
                fields = record.split(b"\0")
                if not fields[0].startswith(b"worktree ") or any(
                        item == b"bare" or item.startswith(b"prunable") for item in fields[1:]):
                    continue
                roots.add(os.path.normcase(os.path.normpath(os.fsdecode(fields[0][9:]))))
            if not roots:
                return []
            matches = []
            common = None
            network = network_commit._network_path_checker()
            for p in others:
                # Git reports canonical long names, while older Windows registrations
                # can use the 8.3 spelling of TEMP or a local directory junction.
                if network_commit._network_pointer(p["path"], network):
                    continue
                path = core._path_key(p["path"])
                if path not in roots and not any(path.startswith(root.rstrip(os.sep) + os.sep) for root in roots):
                    continue
                # An old worktree record can outlive its checkout. A new repository
                # at that same path (or a nested repo) must not inherit the board.
                if network_commit.local_git_network_layout(p["path"]):
                    continue
                common = common or core.git_common_dir(project["path"])
                if common and core.git_common_dir(p["path"]) == common:
                    matches.append(p)
            return matches
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
