"""Register the catalog for the local SWE-agent 1.x single-run entry point."""
import os
import sys
from importlib.util import find_spec
from pathlib import Path

from . import core
from .local_agents import _publish

ORIGINAL = "    RunSingle.from_config(config).run()\n"
FUNCTION = "def run_from_config(config: RunSingleConfig):\n"
BEGIN = "    # Project Hub local catalog (begin)\n"
END = "    # Project Hub local catalog (end)\n"


def setup(*, install=False, remove=False, root=None):
    if os.name != "nt":
        raise core.HubError("此接入适用于 Windows 上的本地 Docker Desktop。")
    if root is None:
        spec = find_spec("sweagent")
        if not spec or not spec.origin:
            raise core.HubError("当前解释器没有安装 SWE-agent。可用 --swe-root 指向运行中的源码目录。")
        root = Path(spec.origin).resolve().parent.parent
    path = Path(root).resolve() / "sweagent/run/run_single.py"
    if not path.is_file():
        raise core.HubError(f"找不到 SWE-agent 运行入口 {path}")
    raw = path.read_bytes()
    crlf = b"\r\n" in raw
    source = raw.decode("utf-8").replace("\r\n", "\n")
    bridge = Path(__file__).with_name("swe_agent.py").resolve()
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    args = ", ".join(ascii(str(p)) for p in (python, core.DATA_DIR.resolve()))
    block = (BEGIN + "    from runpy import run_path\n"
             + f"    bridge = Path({str(bridge)!a})\n"
             + "    if config.env.deployment.type == 'docker' and bridge.is_file():\n"
             + f"        return run_path(str(bridge))['run'](config, RunSingle, {args})\n" + END)
    original = FUNCTION + ORIGINAL
    patched = FUNCTION + block + ORIGINAL
    active = source.count(patched) == 1
    if not active and (BEGIN in source or END in source or source.count(original) != 1):
        raise core.HubError("SWE-agent 入口版本或已登记的 Hub 路径不同，请核对源文件后再接入。")
    status = "configured" if active else "available"
    updated = source
    if remove and active:
        updated = source.replace(patched, original, 1)
        status = "removed"
    elif install and not active:
        updated = source.replace(original, patched, 1)
        status = "installed"
    if updated != source:
        compile(updated, str(path), "exec")
        _publish(path, raw, (updated.replace("\n", "\r\n") if crlf else updated).encode("utf-8"))
    return {"agent": "SWE-agent", "mode": "docker-desktop", "status": status, "path": str(path),
            "registry": str(core.DATA_DIR.resolve())}
