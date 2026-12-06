"""Generate a local Codex marketplace bound to the selected Project Hub registry."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from . import core


MARKETPLACE = "project-hub-local"
PLUGIN = "project-hub"


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_bytes() == content:
        return
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    name = Path(temp.name)
    try:
        with temp:
            temp.write(content)
        name.replace(path)
    finally:
        name.unlink(missing_ok=True)


def _json(path, data):
    _write(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def catalog_command():
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe" and python.with_name("python.exe").is_file():
        python = python.with_name("python.exe")
    return [str(python), str(core.ROOT / "hub.py"), "--data", str(core.DATA_DIR.resolve()), "mcp", "--catalog-only"]


def prepare(*, install=False):
    data = core.DATA_DIR.resolve()
    root = data / "codex-marketplace"
    plugin = root / "plugins" / PLUGIN
    command, *args = catalog_command()
    skill = Path(__file__).parent / "plugin_assets" / "organize-projects" / "SKILL.md"
    _write(plugin / "skills" / "organize-projects" / "SKILL.md", skill.read_bytes())
    _json(plugin / ".mcp.json", {"mcpServers": {"project-hub-catalog": {
        "command": command, "args": args}}})
    _json(plugin / ".codex-plugin" / "plugin.json", {
        "name": PLUGIN, "version": "1.0.0", "description": "查找本机登记的代码仓库并整理分组和标签。",
        "skills": "./skills/", "mcpServers": "./.mcp.json",
        "interface": {"displayName": "Project Hub", "shortDescription": "查找并整理本机项目"}})
    _json(root / ".agents" / "plugins" / "marketplace.json", {
        "name": MARKETPLACE, "interface": {"displayName": "Project Hub"},
        "plugins": [{"name": PLUGIN, "source": {"source": "local", "path": "./plugins/" + PLUGIN},
                     "category": "Productivity", "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}}]})
    selector = f"{PLUGIN}@{MARKETPLACE}"
    if install:
        cli = (shutil.which("codex.exe") if os.name == "nt" else None) or shutil.which("codex")
        if not cli:
            raise core.HubError("已生成本机插件。请安装 Codex CLI 后重新运行安装命令。",
                                code="codex_cli_missing", marketplacePath=str(root))
        # Keep user paths out of command arguments, including when Codex is an npm .cmd launcher.
        for args in (["marketplace", "add", "."], ["add", selector]):
            try:
                result = subprocess.run([cli, "plugin", *args], cwd=root, capture_output=True,
                                        encoding="utf-8", errors="replace")
            except OSError as exc:
                raise core.HubError(f"无法启动 Codex CLI。{exc}", code="codex_plugin_install_failed",
                                    marketplacePath=str(root)) from exc
            if result.returncode:
                detail = result.stderr.strip() or result.stdout.strip()
                if "already added from a different source" in detail:
                    detail = (f"已有同名来源指向另一处登记库。如要切换，先执行 codex plugin marketplace remove {MARKETPLACE}，"
                              "再用新数据目录重新安装。")
                raise core.HubError(f"Codex 安装插件失败。{detail}", code="codex_plugin_install_failed",
                                    marketplacePath=str(root))
    return {"marketplacePath": str(root), "plugin": selector, "dataDirectory": str(data), "installed": install}
