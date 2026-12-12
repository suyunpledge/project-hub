"""Generate a local Codex marketplace bound to the selected Project Hub registry."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from . import agent_profiles, core


MARKETPLACE = "project-hub-local"
PLUGIN = "project-hub"
WORKFLOW = agent_profiles.WORKFLOW.name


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


def prepare(*, install=False, workflow=False):
    data = core.DATA_DIR.resolve()
    root = data / ("codex-workflow-marketplace" if workflow else "codex-marketplace")
    name = WORKFLOW if workflow else PLUGIN
    market = WORKFLOW + "-local" if workflow else MARKETPLACE
    title = "Project Hub 开发" if workflow else "Project Hub"
    description = "核实远端、提交改动、预演并按编号推送或送审" if workflow else "查找并整理本机项目"
    plugin = root / "plugins" / name
    profile = agent_profiles.WORKFLOW if workflow else agent_profiles.CATALOG
    command, *args = profile.command()
    skill_name = "push-project" if workflow else "organize-projects"
    skill = Path(__file__).parent / "plugin_assets" / skill_name / "SKILL.md"
    _write(plugin / "skills" / skill_name / "SKILL.md", skill.read_bytes())
    _json(plugin / ".mcp.json", {"mcpServers": {profile.name: {
        "command": command, "args": args}}})
    _json(plugin / ".codex-plugin" / "plugin.json", {
        "name": name, "version": "1.0.0", "description": description,
        "skills": "./skills/", "mcpServers": "./.mcp.json",
        "interface": {"displayName": title, "shortDescription": description}})
    _json(root / ".agents" / "plugins" / "marketplace.json", {
        "name": market, "interface": {"displayName": title},
        "plugins": [{"name": name, "source": {"source": "local", "path": "./plugins/" + name},
                     "category": "Productivity", "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}}]})
    selector = f"{name}@{market}"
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
                    detail = (f"已有同名来源指向另一处登记库。如要切换，先执行 codex plugin marketplace remove {market}，"
                              "再用新数据目录重新安装。")
                raise core.HubError(f"Codex 安装插件失败。{detail}", code="codex_plugin_install_failed",
                                    marketplacePath=str(root))
    return {"marketplacePath": str(root), "plugin": selector, "dataDirectory": str(data), "installed": install}
