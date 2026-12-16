"""Shared MCP entry points for the server, desktop, CLI and agent installers."""
from __future__ import annotations

import json
import os
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

from . import core


@dataclass(frozen=True)
class Profile:
    name: str
    flag: str
    tools: tuple[str, ...] | None
    guidance: str

    def command(self) -> list[str]:
        python = Path(sys.executable)
        if python.name.lower() == "pythonw.exe" and python.with_name("python.exe").is_file():
            python = python.with_name("python.exe")
        # A registered client must still work if this PC's Python is later removed.
        host = core.ROOT / "HubCli.exe"
        cmd = [str(host)] if core.INSTALLED and host.is_file() else [str(python), str(core.ROOT / "hub.py")]
        cmd.extend(["--data", str(core.DATA_DIR.resolve()), "mcp"])
        if self.flag:
            cmd.append(self.flag)
        return cmd


CATALOG = Profile(
    "project-hub-catalog", "--catalog-only", ("hub_catalog", "hub_search", "hub_info", "hub_organize"),
    " 此连接仅供整理，提交与推送请使用 Project Hub 开发连接（mcp --workflow）。",
)
WORKFLOW = Profile(
    "project-hub-workflow", "--workflow",
    (*CATALOG.tools, "hub_overview", "hub_remote_status", "hub_status", "hub_commit", "hub_board",
     "hub_board_record", "hub_push", "hub_push_review", "hub_push_history"),
    " 用 hub_remote_status 核实推送地址，hub_status 核对工作区。hub_commit 指定 files、goal、expectedHead 和 requestId。"
    "按 nextPreviewArguments 调用 hub_push 预演。正式推送必须使用预演编号。"
    "核对目标和授权，按 preflight.nextAction 交给人工审核或在用户要求推送时使用 pushArguments。"
    "用 hub_push_review 按原编号查回执，结果不明时按 retryArguments 核对，不要换编号重发。",
)
FULL = Profile("project-hub", "", None, " 此连接也可提交到分支、检查/运行并按预演推送。")


def config_snippets(*, workflow=False) -> dict:
    profile = WORKFLOW if workflow else FULL
    command, *args = profile.command()
    launch = {"command": command, "args": args}
    # The desktop command is pasted into PowerShell on Windows.
    argv = [command, *args]
    line = " ".join("'" + v.replace("'", "''") + "'" for v in argv) if os.name == "nt" else shlex.join(argv)
    return {
        "claude": f"claude mcp add {profile.name} -- {line}",
        "codex": f"[mcp_servers.{profile.name}]\n" + "\n".join(
            f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in launch.items()),
        "json": json.dumps({"mcpServers": {profile.name: launch}}, ensure_ascii=False, indent=2),
    }
