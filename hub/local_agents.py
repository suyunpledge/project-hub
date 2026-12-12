"""Connect existing, dedicated local agent profiles to the selected registry."""
import codecs
from importlib.util import find_spec
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from . import core
from .agent_profiles import CATALOG, WORKFLOW

NAME = CATALOG.name
# Only target existing user profiles. A general-purpose chat client or a repository
# with a similarly named file is not evidence of a dedicated agent installation.
MCP_PROFILES = (
    ("Antigravity", ".gemini/config/mcp_config.json"),
    ("CodeBuddy Code", ".codebuddy/.mcp.json"),
    ("Codely CLI", ".codely-cli/settings.json"),
    ("Cursor", ".cursor/mcp.json"),
    ("Kimi Code", ".kimi-code/mcp.json"),
    ("Kiro", ".kiro/settings/mcp.json"),
    ("MiniMax Code", ".minimax/mcp.json"),
    ("Mavis", ".mavis/mcp.json"),
    ("Qoder", ".qoder/settings.json"),
    ("Qoder CN", ".qoder-cn/mcp.json"),
    ("WorkBuddy", ".workbuddy/mcp.json"),
    ("WorkBuddy AI", ".workbuddy-ai/mcp.json"),
    ("Windsurf / Cascade", ".codeium/windsurf/mcp_config.json"),
    ("TRAE CN", "@roaming/Trae CN/User/mcp.json"),
    ("TRAE SOLO", "@roaming/TRAE SOLO/User/mcp.json"),
    ("TRAE SOLO CN", "@roaming/TRAE SOLO CN/User/mcp.json"),
    ("Factory Droid", ".factory/mcp.json", "mcpServers", "stdio"),
    ("GitHub Copilot CLI", ".copilot/mcp-config.json", "mcpServers", "copilot"),
    ("Cline", ".cline/data/settings/cline_mcp_settings.json", "mcpServers", "cline"),
    ("Kilo", ".config/kilo/kilo.json", "mcp", "local"),
    ("OpenHands", ".openhands/settings.json", "agent_settings.mcp_config", "transport"),
    ("Tianshu", "@local/Tianshu/TianshuData/.rivet/config.json", "mcp.servers"),
    ("ZCode", ".zcode/cli/config.json", "mcp.servers", "stdio"),
)
SKILL_PROFILES = (
    ("Claude Code", ".claude/settings.json", ".claude/skills"),
    ("Devin", "@roaming/Devin/cli/installation_id", "@roaming/Devin/skills"),
    ("DeepSeek Harness", ".dsh/profiles/headless/cordis.yml", ".dsh/skills"),
    ("Pi", ".pi/agent/settings.json", ".pi/agent/skills"),
    ("Pi Agent Desktop", "@roaming/Pi Agent Desktop/conversations.json", "@roaming/Pi Agent Desktop/pi-runtime/skills"),
    ("OpenCode", ".config/opencode", ".config/opencode/skills"),
    ("OpenClaw", ".openclaw/openclaw.json", ".openclaw/skills"),
    ("AutoClaw", ".openclaw-autoclaw/openclaw.json", ".openclaw-autoclaw/skills"),
    ("StepClaw", ".stepclaw/openclaw.json", ".stepclaw/skills"),
    ("StepCode CLI", ".stepcode/bin/step.exe", ".stepcode/agent/skills"),
)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("配置含重复键，请先核对原文件")
    return data


def _profile(cmd):
    return WORKFLOW if cmd[-1] == WORKFLOW.flag else CATALOG


def _entry(style, cmd, servers):
    basic = {"command": cmd[0], "args": cmd[1:]}
    if style == "local":
        return {"type": "local", "command": cmd, "enabled": True}
    if style == "copilot":
        return {"type": "local", **basic, "tools": list(_profile(cmd).tools)}
    if style == "transport":
        return {**basic, "transport": "stdio"}
    if style == "cline" and any(isinstance(v, dict) and isinstance(v.get("transport"), dict) for v in servers.values()):
        return {"transport": {"type": "stdio", **basic}}
    if style == "stdio":
        return {**basic, "type": "stdio"}
    return basic


def _json_config(raw, route, style, cmd):
    source = raw.decode("utf-8-sig")
    doc = json.loads(source, object_pairs_hook=_unique)
    servers = doc
    for key in route.split("."):
        if not isinstance(servers, dict) or key not in servers:
            raise ValueError("没有找到该客户端的 MCP 配置字段")
        servers = servers[key]
    if not isinstance(servers, dict):
        raise ValueError("MCP 配置格式与已知版本不同")
    entry = _entry(style, cmd, servers)
    service = _profile(cmd).name
    if service in servers:
        if servers[service] == entry:
            return raw
        raise ValueError("同名服务已有不同配置，请核对登记库或启动命令")
    # Keep comments in other formats out of this writer. Preserve every existing
    # byte in JSON, including indentation, BOM, unrelated credentials and ordering.
    separator = "," if servers else ""
    servers[service] = entry
    fragment = json.dumps(service) + ": " + json.dumps(entry, ensure_ascii=False) + separator
    return _insert_json(raw, source, doc, route.split(".")[-1], "{", fragment)


def _insert_json(raw, source, doc, key, opening, fragment):
    for match in re.finditer(re.escape(json.dumps(key)) + r"\s*:\s*" + re.escape(opening), source):
        start = match.end()
        indent = re.match(r"[ \t]*", source[source.rfind("\n", 0, match.start()) + 1:]).group()
        newline = "\r\n" if "\r\n" in source else "\n"
        insertion = newline + indent + "  " + fragment
        candidate = source[:start] + insertion + source[start:]
        try:
            updated = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if updated == doc:
            return (codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b"") + candidate.encode("utf-8")
    raise ValueError("无法无损更新该配置")


def _docker_config(raw, cmd):
    source = raw.decode("utf-8-sig")
    doc = json.loads(source, object_pairs_hook=_unique)
    tools = doc["agents"]["root"]["toolsets"]
    if not isinstance(tools, list):
        raise ValueError("Docker Agent 的 root.toolsets 应为数组")
    entry = {"type": "mcp", "command": cmd[0], "args": cmd[1:]}
    for tool in tools:
        if isinstance(tool, dict) and tool.get("type") == "mcp" and tool.get("args", [])[-2:] == cmd[-2:]:
            if tool == entry:
                return raw
            raise ValueError("该 Agent 已有另一个目录服务，请核对")
    fragment = json.dumps(entry, ensure_ascii=False) + ("," if tools else "")
    tools.insert(0, entry)
    return _insert_json(raw, source, doc, "toolsets", "[", fragment)


def _toml_config(raw, cmd):
    import tomllib
    source = raw.decode("utf-8-sig")
    entry = {"command": cmd[0], "args": cmd[1:]}
    servers = tomllib.loads(source).get("mcp_servers")
    if not isinstance(servers, dict):
        raise ValueError("没有找到 mcp_servers")
    service = _profile(cmd).name
    if service in servers:
        if servers[service] == entry:
            return raw
        raise ValueError("同名服务已有不同配置，请核对登记库或启动命令")
    lines = ["", f"[mcp_servers.{service}]", *[f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in entry.items()], ""]
    suffix = ("\r\n" if "\r\n" in source else "\n").join(lines)
    if tomllib.loads(source + suffix)["mcp_servers"][service] != entry:
        raise ValueError("生成的 TOML 无法复核")
    return raw + suffix.encode("utf-8")


def _claw_filters(raw):
    source = raw.decode("utf-8-sig")
    doc = json.loads(source, object_pairs_hook=_unique)
    profiles = doc.get("agents", {}).get("list", [])
    if not isinstance(profiles, list):
        raise ValueError("无法读取本机 Agent 名单")
    selected = []
    for agent in profiles:
        if not isinstance(agent, dict) or agent.get("runtimeTarget") == "remote":
            continue
        skills = agent.get("skills")
        if not isinstance(skills, list):
            continue
        selected.append(agent.get("id"))
        if NAME in skills:
            continue
        fragment = json.dumps(NAME) + ("," if skills else "")
        skills.insert(0, NAME)
        raw = _insert_json(raw, source, doc, "skills", "[", fragment)
        source = raw.decode("utf-8-sig")
    return raw, selected


def skill_content(cmd):
    import shlex
    base = cmd[:-2]
    if os.name == "nt":
        prefix = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in base)
        shell = "powershell"
    else:
        prefix = shlex.join(base)
        shell = "sh"
    return (f"""---
name: {NAME}
description: 查找、盘点本机已登记的代码项目，按用途整理分组和标签。Find and organize local repositories in Project Hub.
---

查项目可按名称、路径、类型或标签搜索。以下命令可从任意目录执行。

~~~{shell}
{prefix} groups --json
{prefix} find --group default --kind python --json
~~~

根据搜索返回的 ref 和路径判断项目。同名且线索不足时列出候选路径。用 info 读取项目说明。
仅在用户要求实际调整时执行 group、tag，并用 find 复核。将下列示例引用、分组和标签换成用户选定的值。

~~~{shell}
{prefix} info 'id:example' --json
{prefix} group '开发工具' 'id:example' --json
{prefix} tag 'id:example' --add '工具链' --json
~~~
""").encode("utf-8")


def _publish(path, before, content):
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
    try:
        temp.write_bytes(content)
        if before is None:
            # Atomic create without clobbering a concurrently created skill.
            os.link(temp, path)
            return
        shutil.copymode(path, temp)
        if path.read_bytes() != before:
            raise ValueError("配置刚被其他进程修改，请重新运行")
        if os.name == "nt":
            import ctypes
            replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
            if not replace(str(path), str(temp), None, 0, None, None):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def connect(*, install=False, home=None, roaming=None, local=None, hermes=None, workflow=False, agent=None):
    if agent is not None and (not workflow or not agent.strip()):
        raise core.HubError("--agent 需要配合 --workflow 使用，请指定客户端全名。", code="invalid_agent")
    if workflow and install and not agent:
        raise core.HubError("用 local-agents --workflow 查看候选，再用 --agent 指定要启用开发工具的客户端。",
                            code="agent_required")
    home = Path.home() if home is None else Path(home)
    roaming = Path(roaming or os.environ.get("APPDATA") or home / "AppData/Roaming")
    local = Path(local or os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
    def resolve(path):
        if path.startswith("@local/"):
            return local / path[7:]
        if path.startswith("@roaming/"):
            return roaming / path[9:]
        return home / path

    cmd = (WORKFLOW if workflow else CATALOG).command()
    rows = []

    def configure(name, path, mode, transform):
        if agent and name.casefold() != agent.strip().casefold():
            return
        row = {"agent": name, "path": str(path), "mode": mode}
        rows.append(row)
        try:
            before = path.read_bytes() if path.exists() else None
            if mode == "skill" and before is not None and before != skill:
                raise ValueError("同名技能已有不同内容，请核对原文件")
            content = transform(before)
            if content == before:
                row["status"] = "configured"
            elif install:
                _publish(path, before, content)
                row["status"] = "installed"
            else:
                row["status"] = "available"
        except (OSError, ValueError, KeyError, TypeError, ImportError) as exc:
            row.update(status="skipped", reason=str(exc))

    for name, location, *spec in MCP_PROFILES:
        path = resolve(location)
        if path.is_file():
            route = spec[0] if spec else "mcpServers"
            style = spec[1] if len(spec) > 1 else "basic"
            configure(name, path, "mcp", lambda raw, r=route, s=style: _json_config(raw, r, s, cmd))
    step = home / ".stepcode/config.toml"
    if step.is_file():
        configure("StepCode", step, "mcp", lambda raw: _toml_config(raw, cmd))

    # Docker Agent also accepts JSON-formatted agent definitions with a YAML
    # extension. Only extend a root agent that already launches local MCP tools.
    directory = home / ".config/cagent"
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            if path.suffix.lower() not in {".json", ".yaml", ".yml"} or not path.is_file():
                continue
            try:
                spec = json.loads(path.read_bytes(), object_pairs_hook=_unique)
                existing = spec["agents"]["root"]["toolsets"]
            except (ValueError, OSError, KeyError, TypeError):
                continue
            if isinstance(existing, list) and any(isinstance(t, dict) and t.get("type") == "mcp"
                                                   and isinstance(t.get("command"), str) for t in existing):
                configure("Docker Agent / " + path.stem, path, "mcp", lambda raw: _docker_config(raw, cmd))

    if workflow:
        if agent and not rows:
            raise core.HubError("未找到指定的 MCP 客户端，请用 local-agents --workflow 核对名称。",
                                code="agent_not_found")
        return rows
    skill = skill_content(cmd)
    for name, marker, location in SKILL_PROFILES:
        if resolve(marker).exists():
            configure(name, resolve(location) / NAME / "SKILL.md", "skill", lambda _: skill)
            if marker.endswith("/openclaw.json") and rows[-1]["status"] != "skipped":
                config = resolve(marker)
                def filters(raw):
                    updated, selected = _claw_filters(raw)
                    rows[-1]["profiles"] = selected
                    return updated
                configure(name, config, "skill-filter", filters)
    hermes = Path(hermes or os.environ.get("HERMES_HOME") or (local / "hermes" if (local / "hermes/config.yaml").is_file() else home / ".hermes"))
    if (hermes / "config.yaml").is_file():
        configure("Hermes", hermes / "skills" / NAME / "SKILL.md", "skill", lambda _: skill)
    # Revon uses the first existing profile, including legacy Keystone/Forge installations.
    override = next((os.environ[k] for k in ("REVON_HOME", "KEYSTONE_HOME", "FORGE_HOME") if os.environ.get(k)), None)
    roots = [Path(override)] if override else [home / d for d in (".revon", ".keystone", ".forge")]
    profile = next((p for p in roots if p.is_dir()), None)
    if profile and (profile / "capabilities.state.json").is_file():
        configure("Revon", profile / "capabilities" / NAME / "SKILL.md", "skill", lambda _: skill)
        rows[-1]["activation"] = "请在 Revon 中信任此技能，或使用 capabilities trust project-hub-catalog。"
    if os.name == "nt" and home == Path.home() and find_spec("sweagent") is not None:
        from .swe_install import setup
        try:
            rows.append(setup(install=install))
        except (core.HubError, OSError, UnicodeError) as exc:
            rows.append({"agent": "SWE-agent", "mode": "docker-desktop", "status": "skipped",
                         "path": "sweagent/run/run_single.py", "reason": str(exc)})
    return rows
