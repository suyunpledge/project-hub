"""Verified Windows runtime archives. External build caches are read-only."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

LOCK = Path(__file__).with_name("runtimes.lock.json")
RELEASES = json.loads(LOCK.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(release: dict, cache: Path, shared: list[Path], download: bool) -> Path:
    url, digest = release["url"], release["sha256"]
    name = url.rsplit("/", 1)[1]
    for directory in [*shared, cache]:
        path = directory / name
        if path.is_file():
            if sha256(path) == digest:
                print(f"校验通过，复用 {path}")
                return path
            print(f"忽略校验值不符的缓存 {path}")
    if not download:
        raise SystemExit(f"缺少校验通过的 {name}，可用 --runtime-cache 指定缓存或 --download 下载。")
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        path = Path(tmp) / name
        print(f"下载 {url}")
        with urllib.request.urlopen(url, timeout=120) as source, path.open("wb") as out:
            shutil.copyfileobj(source, out)
        if sha256(path) != digest:
            raise SystemExit(f"{name} 下载内容的 SHA-256 不匹配。")
        path.replace(cache / name)
    return cache / name


def stage(archives: dict[str, Path], dest: Path):
    """Extract only locked inputs. All runtime licenses stay beside their tools."""
    with zipfile.ZipFile(archives["python"]) as archive:
        for member in archive.infolist():
            # Hub starts with -I -S. Project scripts need ordinary sibling imports,
            # which the embedded distro's global ._pth would disable.
            if not member.filename.endswith("._pth"):
                archive.extract(member, dest)
    with zipfile.ZipFile(archives["git"]) as archive:
        archive.extractall(dest / "git")
    node = dest / "node"
    with zipfile.ZipFile(archives["node"]) as archive:
        root = "node-v" + RELEASES["node"]["version"] + "-win-x64/"
        for member in archive.infolist():
            name = member.filename.removeprefix(root)
            if member.is_dir() or not member.filename.startswith(root):
                continue
            if name in ("node.exe", "LICENSE", "npm", "npm.cmd", "npx", "npx.cmd") or name.startswith("node_modules/npm/"):
                target = node / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)
    with tarfile.open(archives["typescript"]) as archive:
        archive.extractall(dest, filter="data")
    ts = dest / "typescript"
    (dest / "package").rename(ts)
    (ts / "bin" / "tsc.cmd").write_bytes(b'@node.exe "%~dp0..\\lib\\tsc.js" %*\r\n')
    shutil.copyfile(LOCK, dest / "versions.json")
    shutil.copyfile(LOCK.with_name("THIRD-PARTY.md"), dest / "THIRD-PARTY.md")


def compile_native(source: Path, out: Path):
    """Same static MinGW-w64 toolchain as the other desktop builds."""
    cc = os.environ.get("CC") or shutil.which("gcc")
    if not cc or subprocess_output([cc, "-dumpmachine"]) != "x86_64-w64-mingw32":
        raise SystemExit("需要 x64 MinGW-w64 gcc（也可用 CC 指定），或用 --no-native 构建纯 Python 版。")
    print(f"编译状态分页模块 · {cc}")
    subprocess_output([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O3", "-shared", "-static", "-s",
                       "-Wl,--no-insert-timestamp", str(source), "-o", str(out)])


def subprocess_output(args):
    import subprocess
    result = subprocess.run(args, capture_output=True, text=True, errors="replace")
    if result.returncode:
        raise SystemExit(f"{args[0]} 编译环境错误：{result.stderr[-1200:]}")
    return result.stdout.strip()
