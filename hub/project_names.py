"""Bounded, local product names for catalog misses. Never run project code."""
from __future__ import annotations

import json
import re
import stat
from functools import lru_cache
from pathlib import Path

from . import network_commit


def _title(text):
    for line in text.splitlines()[:24]:
        if line.startswith(("\x60\x60\x60", "~~~", "## ")):
            break
        if line.startswith("# "):
            title = re.split(r"\s+(?:[·|—–-]|\x5b)\s*|[：:]", line[2:].strip(), maxsplit=1)[0]
            title = re.sub(r"^[^\w@]+", "", title).strip("* #")
            if title.casefold() not in {"readme", "overview", "introduction", "installation", "usage",
                                       "项目介绍", "项目简介", "使用说明", "目录", "安装"}:
                return title
            break
    return ""


@lru_cache(maxsize=2048)
def _read(path, version):
    # The stat tuple is part of the key. Only short names are retained.
    markdown = path.name.lower().startswith("readme")
    limit = 8192 if markdown else 65536
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if markdown:
        return (_title(raw[:limit].decode("utf-8-sig", "ignore")),)
    if len(raw) > limit:
        return ()
    if path.name == "package.json":
        obj = json.loads(raw.decode("utf-8-sig"))
        if isinstance(obj, dict):
            return obj.get("productName"), obj.get("name")
    elif path.name in ("pyproject.toml", "Cargo.toml"):
        import tomllib
        doc = tomllib.loads(raw.decode("utf-8-sig"))
        table = doc.get("package" if path.name == "Cargo.toml" else "project")
        if isinstance(table, dict):
            return (table.get("name"),)
    return ()


def candidates(projects):
    """Avoid scanning trees, following links or waking offline shares while typing."""
    network = network_commit._network_path_checker()
    files = ("README.md", "README.zh.md", "package.json", "pyproject.toml", "Cargo.toml")
    for project in projects:
        if project.get("networkWorktree") or project.get("networkGitStorage"):
            continue
        root = Path(project["path"])
        if not root.is_absolute() or network_commit._network_pointer(root, network):
            continue
        try:
            info = root.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
        except (OSError, ValueError):
            continue
        for filename in files:
            path = root / filename
            try:
                meta = path.lstat()
                if not stat.S_ISREG(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & (
                        stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE):
                    continue
                version = (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)
                for name in _read(path, version):
                    if isinstance(name, str) and 1 < len(name.strip()) <= 96 and name.isprintable():
                        yield project, name.strip(), filename
            except (OSError, ValueError, ImportError, RecursionError):
                continue
