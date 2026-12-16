"""Report the active process and tools without touching projects or installing packages."""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from . import core, status_native


def _tool(path, version):
    if not path:
        return {"source": "missing", "path": None, "version": None}
    private = core.INSTALLED and Path(path).resolve().is_relative_to(core.ROOT.parent / "runtime")
    return {"source": "bundled" if private else "local", "path": str(path), "version": version}


def _version(exe, *args):
    if exe:
        try:
            env = {k: v for k, v in os.environ.items() if k.upper() != "NODE_OPTIONS"}
            result = subprocess.run([exe, *args], cwd=core.ROOT, env=env, timeout=5, creationflags=core.NO_WINDOW,
                                    stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace")
            if result.returncode == 0:
                return result.stdout.strip().removeprefix("git version ").removeprefix("Version ").removeprefix("v")
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def report():
    git = shutil.which("git.exe" if core.WIN else "git")
    node = shutil.which("node.exe" if core.WIN else "node")
    tsc = shutil.which("tsc.cmd" if core.WIN else "tsc")
    npm = shutil.which("npm.cmd" if core.WIN else "npm")
    ts_version = npm_version = None
    if tsc and node:
        directory = Path(tsc).resolve().parent
        for main in (directory.parent / "lib/tsc.js", directory / "node_modules/typescript/lib/tsc.js"):
            if main.is_file():
                ts_version = _version(node, str(main), "--version")
                break
    if npm:
        base = Path(npm).resolve().parent
        for manifest in (base / "node_modules/npm/package.json", base.parent / "package.json"):
            try:
                info = json.loads(manifest.read_text("utf-8"))
                if info.get("name") == "npm":
                    npm_version = info.get("version")
                    break
            except (OSError, ValueError):
                continue
    tools = {
        "python": _tool(sys.executable, platform.python_version()),
        "git": _tool(git, _version(git, "--version")),
        "node": _tool(node, _version(node, "--version")),
        "npm": _tool(npm, npm_version),
        "typescript": _tool(tsc, ts_version),
    }
    for name in ("java", "javac", "gcc", "g++"):
        tools[name] = _tool(shutil.which(name), None)
    return {"installed": core.INSTALLED, "nativeStatus": status_native.scanner() is not None, "tools": tools}


def describe(result):
    labels = {"bundled": "内置", "local": "本机", "missing": "未找到"}
    lines = ["Git 状态分页 · " + ("原生加速" if result["nativeStatus"] else "Python")]
    for name, item in result["tools"].items():
        parts = [name, item["version"], labels[item["source"]], item["path"]]
        lines.append("  ".join(x for x in parts if x))
    return "\n".join(lines)
