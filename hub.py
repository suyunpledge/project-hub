#!/usr/bin/env python3
"""Project Hub command line — for people and agents.

    python hub.py desktop                              # 桌面应用窗口
    python hub.py install-shortcuts                    # 桌面 + 开始菜单快捷方式
    python hub.py serve [--port 8790] [--open]         # 只启动服务，用浏览器访问
    python hub.py list [--group G] [--ungrouped]
    python hub.py find [关键词 ...] [--group G] [--tag 标签] [--kind python] [--missing]
    python hub.py tag <project> [--add 标签] [--remove 标签]
    python hub.py push <project> [-b 分支] [--remote 远端] [--to 目标分支] [--dry-run]
    python hub.py groups
    python hub.py info <project>                       # 类型 / README 开头 / 最近提交（分类参考）
    python hub.py add <path> [--group 名称] [--name 名称]
    python hub.py scan <root> [--depth 2] [--add] [--group 名称]
    python hub.py group <name> <project>... [--color #hex] [--desc "说明"]
    python hub.py group-edit <group> [--rename N] [--color C] [--desc D] [--delete]
    python hub.py ungroup <project>...
    python hub.py status <project>
    python hub.py activity <project> | --all          # 含其他工作树的本地提交
    python hub.py remote-status <project> --tag <标签> [--remote origin]
    python hub.py commit <project> -m "msg" [-b branch] [--base ref] [--author "N <e>"] [files...]
    python hub.py check <project> [--no-command]      # exit 1 on errors
    python hub.py run <project> [--cmd "..."] [--timeout 30]   # exit 1 on errors
    python hub.py set <project> run|check|preview|description|name "value"

<project> may be the project id, its name, or its path. Add --json for machine output.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from hub import board, core, push_conflict, push_review

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def out(obj, as_json: bool, text: str | None = None) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2) if as_json or text is None else text)


def fmt_problems(probs: list[dict]) -> str:
    if not probs:
        return "✓ 没有发现问题"
    lines = [f"{'✗' if p['severity'] == 'error' else '!'} {p['file']}:{p['line']}:{p['col']}  "
             f"{p['message']}  [{p['source']}]" for p in probs]
    n_err = sum(p["severity"] == "error" for p in probs)
    return "\n".join(lines) + f"\n\n{n_err} 个错误，{len(probs) - n_err} 个警告"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="hub", description="本机项目仓库")
    ap.add_argument("--json", action="store_true", help="JSON 输出（给 Agent 用）")
    ap.add_argument("--data", help="登记数据目录（默认 project-hub/data）")
    sp = ap.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("desktop", help="以桌面应用窗口打开")
    s.add_argument("--port", type=int, default=8790)
    s.add_argument("--open", dest="fragment", default="", help="打开时直接定位的锚点（如 #project:push:previewId）")
    sp.add_parser("install-shortcuts", help="创建桌面和开始菜单快捷方式")
    sp.add_parser("environment", help="查看实际使用的本机或内置工具、版本和原生加速状态")
    s = sp.add_parser("serve", help="只启动服务")
    s.add_argument("--port", type=int, default=8790)
    s.add_argument("--open", action="store_true")
    s = sp.add_parser("list", help="列出项目")
    s.add_argument("--group", help="只列出该分组（id 或名称）")
    s.add_argument("--ungrouped", action="store_true", help="只列出未分组项目")
    s = sp.add_parser("find", help="按关键词、分组、标签或类型搜索已登记项目")
    s.add_argument("keywords", nargs="*", help="同时匹配所有关键词")
    s.add_argument("--group", help="分组 ID 或名称")
    s.add_argument("--tag", action="append", default=[], help="必需的标签，可重复")
    s.add_argument("--kind", help="项目类型，如 python、node、web、git")
    s.add_argument("--missing", action="store_true", help="仅显示目录已失效的登记")
    s.add_argument("--strict", action="store_true", help="只返回直接匹配的项目，跳过近似匹配")
    s = sp.add_parser("tag", help="查看或增减项目标签")
    s.add_argument("project")
    s.add_argument("--add", action="append", default=[], help="添加一个标签，可重复")
    s.add_argument("--remove", action="append", default=[], help="移除一个标签，可重复")
    sp.add_parser("groups", help="列出分组")
    s = sp.add_parser("info", help="项目概况")
    s.add_argument("project")
    s = sp.add_parser("add", help="登记项目")
    s.add_argument("path")
    s.add_argument("--group", default="default")
    s.add_argument("--name")
    s = sp.add_parser("scan", help="扫描目录找项目")
    s.add_argument("root")
    s.add_argument("--depth", type=int, default=2)
    s.add_argument("--add", action="store_true")
    s.add_argument("--group", default="default")
    s = sp.add_parser("group", help="把项目放进分组（不存在则创建）")
    s.add_argument("name")
    s.add_argument("projects", nargs="*")
    s.add_argument("--color")
    s.add_argument("--desc", dest="description")
    s = sp.add_parser("group-edit", help="改名 / 改色 / 写说明 / 删除分组")
    s.add_argument("group")
    s.add_argument("--rename")
    s.add_argument("--color")
    s.add_argument("--desc", dest="description")
    s.add_argument("--delete", action="store_true")
    s = sp.add_parser("ungroup", help="移回「未分组」")
    s.add_argument("projects", nargs="+")
    s = sp.add_parser("status", help="分支与未提交改动")
    s.add_argument("--change-limit", type=int, help="最多列出多少个变更（0 表示只取计数和分支）")
    s.add_argument("--change-offset", type=int, default=0, help="跳过前面多少个变更")
    s.add_argument("project")
    s = sp.add_parser("commit", help="提交到指定分支")
    s.add_argument("project")
    s.add_argument("-m", "--message", required=True)
    s.add_argument("-b", "--branch", default="")
    s.add_argument("--base")
    s.add_argument("--author", help="本次提交的姓名 <邮箱>，缺少 Git 提交者时同时用作提交者")
    s.add_argument("--allow-empty", action="store_true")
    s.add_argument("--if-changed", action="store_true", help="选定范围没有改动时返回成功的空操作回执")
    s.add_argument("--request-id", help="同一逻辑提交复用同一编号；断线后按原参数重试")
    s.add_argument("--expect-head", help="开始编辑时目标分支的完整 SHA；并发快进只接纳互不重叠的文件")
    s.add_argument("--goal", help="留言板中的改动目标，默认采用提交说明")
    s.add_argument("files", nargs="*")
    s = sp.add_parser("board", help="打开项目留言板或按已有提交补记目标和范围")
    s.add_argument("project")
    s.add_argument("--commit", help="要补记留言的完整提交 SHA")
    s.add_argument("--goal", help="补记目标，默认使用提交说明")
    s = sp.add_parser("activity", help="只读查看本仓库各工作树最近的提交、留言和推送记录")
    s.add_argument("project", nargs="?")
    s.add_argument("--all", action="store_true", help="按仓库合并本地工作树，跳过网络项目")
    s.add_argument("--limit", type=int, default=20, help="最近的提交数，1 到 100")
    s = sp.add_parser("remote-status", help="只读核实推送目标的分支或标签")
    s.add_argument("project")
    s.add_argument("-b", "--branch", help="本地分支，默认当前分支")
    s.add_argument("--remote", help="推送远端")
    s.add_argument("--to", help="远端目标分支，默认同名分支")
    s.add_argument("--tag", help="只读比较同名 Git 标签，不能与分支参数混用")
    s.add_argument("--expect-sha", help="绑定轨迹中的完整提交 SHA")
    s.add_argument("--expect-tag-object", help="同时绑定标签对象编号，防止附注标签被替换")
    s = sp.add_parser("push", help="将本地分支的已提交内容推送到已配置的远端")
    s.add_argument("project")
    s.add_argument("-b", "--branch", help="本地分支，默认当前分支")
    s.add_argument("--remote", help="Git 远端名称")
    s.add_argument("--to", help="目标分支，默认与本地分支同名")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="连接远端预演推送并记录目标状态")
    mode.add_argument("--preview-id", help="按指定的成功预演核对并推送")
    s.add_argument("--expect-sha", help="绑定完整提交 SHA，确认时可沿用原值或仅传预演编号")
    s.add_argument("--expect-destination", help="核对恢复回执中记录的推送目标指纹")
    s = sp.add_parser("push-review", help="查看指定推送预演的变更或回执")
    s.add_argument("project")
    s.add_argument("--preview-id", required=True)
    s.add_argument("--status-only", action="store_true", help="只读审核状态和回执，跳过提交及文件差异")
    s.add_argument("--wait", type=float, default=0, help="阻塞等待审核结果或冲突变化的最长秒数（0-120）")
    s = sp.add_parser("push-history", help="只读查询各分支当前预演和近期审核回执")
    s.add_argument("project")
    s.add_argument("--limit", type=int, default=20, help="最近历史回执数量，最多 64 条")
    s = sp.add_parser("sync", help="将远端提交整合到指定本地分支，支持快进、变基和合并")
    s.add_argument("project")
    s.add_argument("-b", "--branch", help="本地分支，默认当前分支")
    s.add_argument("--remote", help="Git 远端名称")
    s.add_argument("--from", dest="from_branch", help="要整合的远端分支，默认与本地分支同名")
    s.add_argument("--expect-sha", help="只整合恢复回执中指定的本地提交")
    s.add_argument("--expect-destination", help="核对恢复回执中记录的推送目标指纹")
    s.add_argument("--strategy", choices=["rebase", "merge"], default="rebase", help="整合方式：rebase（默认）或 merge")
    s = sp.add_parser("check", help="静态/语法检查")
    s.add_argument("project")
    s.add_argument("--no-command", action="store_true")
    s = sp.add_parser("run", help="运行并捕获报错")
    s.add_argument("project")
    s.add_argument("--cmd", dest="command")
    s.add_argument("--timeout", type=float, default=30)
    s = sp.add_parser("set", help="修改项目配置")
    s.add_argument("project")
    s.add_argument("field", choices=["run", "check", "preview", "description", "name"])
    s.add_argument("value")

    # --- search & management
    s = sp.add_parser("grep", help="跨项目搜索文件内容")
    s.add_argument("pattern")
    s.add_argument("projects", nargs="*", help="限定项目；省略则按 --group/--tag，再省略则全部")
    s.add_argument("--group")
    s.add_argument("--tag", action="append", default=[])
    s.add_argument("--regex", action="store_true", help="按 Python 正则匹配（默认按字面）")
    s.add_argument("--case", action="store_true", help="区分大小写")
    s.add_argument("--word", action="store_true", help="只匹配完整词或标识符")
    s.add_argument("--glob", action="append", default=[], help="文件通配，如 *.py，可重复")
    s.add_argument("--max", type=int, default=50, help="每个项目最多显示的行数")
    s = sp.add_parser("overview", help="所有项目的分支、改动、领先/落后与最近提交")
    s.add_argument("--group")
    s.add_argument("--verify-ahead", action="store_true", help="核实本地显示领先的项目，逐一查询实际推送地址")
    s = sp.add_parser("pin", help="置顶项目")
    s.add_argument("projects", nargs="+")
    s = sp.add_parser("unpin", help="取消置顶")
    s.add_argument("projects", nargs="+")
    s = sp.add_parser("relocate", help="项目目录移动后更新登记路径")
    s.add_argument("project")
    s.add_argument("path")
    s = sp.add_parser("prune", help="列出（--yes 则移除）目录已不存在的登记")
    s.add_argument("--yes", action="store_true")

    # --- GitHub & MCP
    s = sp.add_parser("github", help="GitHub 授权、建仓与发布")
    gs = s.add_subparsers(dest="gh", required=True)
    gs.add_parser("status", help="授权状态")
    g = gs.add_parser("connect", help="授权 GitHub（令牌从标准输入读取，或复用 Git 的登录）")
    g.add_argument("--use-git-login", action="store_true", help="复用 Git Credential Manager 的 GitHub 登录")
    g.add_argument("--no-create", action="store_true", help="不允许 Agent 新建仓库")
    g.add_argument("--no-push", action="store_true", help="不允许 Agent 推送")
    g.add_argument("--public", action="store_true", help="新建仓库默认公开（默认私有）")
    gs.add_parser("disconnect", help="移除授权")
    g = gs.add_parser("create-repo", help="新建空仓库")
    g.add_argument("name")
    g.add_argument("--public", action="store_true")
    g.add_argument("--desc", default="")
    g.add_argument("--org")
    g = gs.add_parser("publish", help="为项目建仓（或接到已有仓库）并推送")
    g.add_argument("project")
    g.add_argument("--repo", help="仓库名，默认取项目名")
    g.add_argument("--public", action="store_true")
    g.add_argument("--desc")
    g.add_argument("--org")
    g.add_argument("--remote", default="origin")
    g.add_argument("-b", "--branch")
    g.add_argument("--existing", action="store_true", help="接到 GitHub 上已存在的同名仓库")
    for sub in gs.choices.values():
        sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    mcp = sp.add_parser("mcp", help="以 MCP 服务器运行（stdio），供 Agent 调用")
    profile = mcp.add_mutually_exclusive_group()
    profile.add_argument("--catalog-only", action="store_true", help="仅开放项目发现、分组和标签工具")
    profile.add_argument("--workflow", action="store_true", help="开放整理、核实、提交及按编号推送，不开放运行和建仓")
    plugin = sp.add_parser("codex-plugin", help="为当前登记库生成 Codex 项目整理插件")
    plugin.add_argument("--install", action="store_true", help="通过 Codex CLI 安装并启用到当前用户")
    agents = sp.add_parser("local-agents", help="检测本机独立 Agent 的项目整理入口")
    agents.add_argument("--install", action="store_true", help="在已检测到的个人配置中接入当前登记库")
    for parser in (agents, plugin):
        parser.add_argument("--workflow", action="store_true", help="单独接入可提交和按预演编号推送的开发工具")
    agents.add_argument("--agent", help="指定开发工具的目标 MCP 客户端，例如 WorkBuddy")
    swe = sp.add_parser("swe-agent", help="检查 SWE-agent 的本机 Docker 项目整理接入")
    changes = swe.add_mutually_exclusive_group()
    changes.add_argument("--install", action="store_true", help="在 SWE-agent 的单任务运行入口启用目录工具")
    changes.add_argument("--remove", action="store_true", help="移除该入口的 Project Hub 接入")
    swe.add_argument("--swe-root", help="SWE-agent 源码目录，默认检测当前 Python 环境")
    config = sp.add_parser("mcp-config", help="打印在 Claude Code / Codex 中注册 MCP 的配置")
    config.add_argument("--workflow", action="store_true", help="生成只含项目整理和提交推送工具的开发连接")
    # Keep the documented trailing flag and preserve a global --json before the command.
    for command in sp.choices.values():
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                             help="JSON 输出（给 Agent 用）")
    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    a, extra = parser.parse_known_args(argv)
    # Old installed MCP profiles call runtime/python.exe directly. Let them
    # use the same runtime selection and install lock as newly linked clients.
    hosted = os.environ.pop("PROJECT_HUB_HOSTED", "") == "1"
    if a.cmd == "mcp" and core.INSTALLED and not hosted and (core.ROOT / "HubCli.exe").is_file():
        import subprocess
        return subprocess.call([core.ROOT / "HubCli.exe", *(sys.argv[1:] if argv is None else argv)])
    if extra:
        # Older argparse versions stop consuming a trailing '*' positional when
        # commit options separate the project from the selected files.
        if a.cmd == "commit" and (extra[0] == "--" or all(not arg.startswith("-") for arg in extra)):
            a.files.extend(extra[1:] if extra[0] == "--" else extra)
        else:
            parser.error("unrecognized arguments: " + " ".join(extra))
    if a.data:
        core.DATA_DIR = core.Path(a.data).resolve()
        core.REGISTRY_FILE = core.DATA_DIR / "hub.json"
    j = a.json
    try:
        if a.cmd == "desktop":
            from hub.desktop import main as desktop
            desktop(a.port, a.fragment)
        elif a.cmd == "environment":
            from hub import environment
            result = environment.report()
            out(result, j, environment.describe(result))
        elif a.cmd == "install-shortcuts":
            from hub.desktop import install_shortcuts
            made = install_shortcuts()
            out(made, j, "已创建快捷方式：\n" + "\n".join(made))
        elif a.cmd == "serve":
            from hub.server import serve
            serve(a.port, a.open)
        elif a.cmd == "list":
            reg = core.load_registry()
            names = {g["id"]: g["name"] for g in reg["groups"]}
            ps = reg["projects"]
            if a.group:
                group = core.find_group(reg, a.group)
                if group is None:
                    raise core.HubError(f"找不到分组：{a.group}")
                ps = [p for p in ps if p["group"] == group["id"]]
            if a.ungrouped:
                ps = [p for p in ps if p["group"] == "default"]
            rows = [f"[{names.get(p['group'], p['group'])}] {p['id']:<24} {p['path']}"
                    for p in sorted(ps, key=lambda p: (p["group"], p["id"]))]
            out(ps, j, "\n".join(rows) or "（没有项目）")
        elif a.cmd == "find":
            matches = core.search_projects(" ".join(a.keywords), a.group, a.tag, a.kind, a.missing, fuzzy=not a.strict)
            rows = [f"[{p['groupName']}] {p['ref']}  {p['name']}  {p['path']}"
                    + (f"  [{p['matchSource']} · {p['matchedName']}]" if p.get("matchedName") else "")
                    + ("  [近似匹配]" if p.get("fuzzy") else "")
                    + ("  [目录缺失]" if not p["exists"] else "")
                    + ("  #" + " #".join(p["tags"]) if p["tags"] else "") for p in matches]
            out(matches, j, "\n".join(rows) or "没有匹配的项目")
        elif a.cmd == "tag":
            p = core.edit_tags(a.project, a.add, a.remove) if a.add or a.remove else core.find_project(a.project)
            tags = p.get("tags", [])
            out({"id": p["id"], "tags": tags}, j, f"{p['id']}  " + ("、".join(tags) or "（无标签）"))
        elif a.cmd == "groups":
            reg = core.load_registry()
            res = [{**g, "count": sum(p["group"] == g["id"] for p in reg["projects"])}
                   for g in reg["groups"]]
            out(res, j, "\n".join(f"{g['id']:<20} {g['name']}  ({g['count']} 个)"
                                  + (f"  — {g['description']}" if g.get("description") else "")
                                  for g in res))
        elif a.cmd == "info":
            p = core.find_project(a.project)
            git = core.is_git(p["path"])
            remotes = core.git(p["path"], "remote").splitlines() if git else []
            targets = core.remote_targets(p["path"], remotes)
            destinations = "；".join(f"{name} → {', '.join(urls)}" for name, urls in targets.items())
            notes = board.recent(p, limit=5)
            res = {**p, "tags": p.get("tags", []), "remotes": remotes, "remoteTargets": targets,
                   "kinds": core.detect(p["path"])["kinds"], "readme": core.readme_head(p["path"]),
                   "recent": [c["subject"] for c in core.git_log(p["path"], n=5)] if git else [],
                   "recentBoard": notes, "boardPath": str(board.path_for(p))}
            board_lines = ("\n最近留言：\n" + "\n".join(
                f"  [{n.get('branch') or '-'}] {n.get('sha', '')[:10]}  {n.get('goal', '')}"
                for n in notes) if notes else "")
            out(res, j, f"{p['id']}  [{', '.join(res['kinds'])}]  {p['path']}\n"
                        f"分组：{p['group']}   运行：{p['run'] or '-'}   检查：{p['check'] or '-'}\n"
                        f"标签：{'、'.join(res['tags']) or '-'}   推送地址：{destinations or '-'}\n"
                        f"最近提交：{'; '.join(res['recent']) or '-'}{board_lines}\n---\n{res['readme'] or '（无 README）'}")
        elif a.cmd == "add":
            p = core.add_project(a.path, a.group, a.name)
            out(p, j, f"已添加 {p['id']} → {p['path']}")
        elif a.cmd == "scan":
            found = core.scan(a.root, a.depth)
            added = []
            if a.add:
                _, added = core.register_projects([f["path"] for f in found if not f["registered"]], a.group)
            out({"found": found, "added": added}, j,
                "\n".join(f"{'*' if f['registered'] else ' '} {f['path']}  {','.join(f['kind'])}"
                          for f in found) + (f"\n已添加 {len(added)} 个" if a.add else ""))
        elif a.cmd == "group":
            r = core.set_group(a.projects, a.name, a.color, a.description)
            out(r, j, f"分组 {a.name}（{r['group']}）：放入 {len(r['moved'])} 个项目")
        elif a.cmd == "group-edit":
            core.edit_group(a.group, a.rename, a.color, a.description, a.delete)
            out({"ok": True}, j, "已删除分组" if a.delete else "已更新分组")
        elif a.cmd == "ungroup":
            r = core.set_group(a.projects, "default")
            out(r, j, f"已移回未分组：{', '.join(r['moved'])}")
        elif a.cmd == "status":
            p = core.find_project(a.project)
            info = core.git_info(p["path"], change_limit=a.change_limit, change_offset=a.change_offset)
            notes = board.recent(p, limit=5)
            info["recentBoard"] = notes
            info["boardPath"] = str(board.path_for(p))
            if not info["git"]:
                out(info, j, "不是 git 仓库")
            else:
                ch = "\n".join(f"  {c['label']:<4} {c['path']}" for c in info["changes"])
                if info["changeCount"] != len(info["changes"]):
                    ch = f"共 {info['changeCount']} 项改动，本页显示 {len(info['changes'])} 项。\n" + ch
                elif not ch:
                    ch = "  （工作区干净）"
                board_tail = ("\n最近留言：\n" + "\n".join(
                    f"  [{n.get('branch') or '-'}] {n.get('sha', '')[:10]}  {n.get('goal', '')}"
                    for n in notes) if notes else "")
                out(info, j, f"分支 {info['branch']} @ {info['head']}\n{ch}{board_tail}")
        elif a.cmd == "commit":
            p = core.find_project(a.project)
            r = board.commit(p, a.branch, a.message, a.files or None, a.base, a.author, a.allow_empty,
                             goal=a.goal, expected_head=a.expect_head, if_changed=a.if_changed, request_id=a.request_id)
            if r["committed"]:
                action = "已提交到"
                if r.get("replayed"):
                    action = "已核实原提交"
                elif r.get("originalCandidateSha"):
                    action = "已将原改动补交到"
                elif r.get("recovered"):
                    action = "已核实提交"
                label = f"{action} {r['branch'] or '分离的 HEAD'} · {r['sha']}"
                if r.get("nextPreviewHint"):
                    label += "\n" + r["nextPreviewHint"]
                if r.get("originalCandidateSha"):
                    label += f"\n原候选 {r['originalCandidateSha']}"
                label += f"\n{r['board']['message']}\n{r['board']['path']}"
            else:
                label = r["message"]
            if r.get("requestId"):
                label += "\n请求编号：" + r["requestId"]
            out(r, j, label)
        elif a.cmd == "board":
            p = core.find_project(a.project)
            if a.commit:
                board.record(p, a.commit, a.goal)
            elif a.goal:
                raise core.HubError("补记目标时请传入 --commit。")
            out(board.read(p), j)
        elif a.cmd == "activity":
            from hub import activity
            r = activity.query(a.project, a.limit, all_projects=a.all)
            out(r, j, activity.describe(r))
        elif a.cmd == "remote-status":
            from hub import remote_state
            r = remote_state.inspect(core.find_project(a.project), a.branch, a.remote, a.to, tag=a.tag,
                                     expected_sha=a.expect_sha, expected_tag_object=a.expect_tag_object)
            out(r, j, remote_state.describe(r))
            if not r["verified"]:
                return 2
            if r.get("matches") is False:
                return 1
        elif a.cmd == "push":
            r = core.push_project(core.find_project(a.project), a.branch, a.remote, a.to, a.dry_run, a.preview_id,
                                  expected_sha=a.expect_sha, expected_destination=a.expect_destination)
            action = "预演成功" if r["dryRun"] else "推送成功"
            status = ""
            if r["upToDate"]:
                status = "（远端已是最新）" if r["dryRun"] else "（远端已是最新，本次未更新分支）"
            if r.get("recovered"):
                action = "已核实远端并补记成功回执"
                status = "（本次没有重新推送）"
            addresses = ("\n" + core.format_destinations(r["destinations"]) if r.get("destinations")
                         else "、".join(r["pushUrls"]))
            extra = ""
            if r["dryRun"]:
                pf = r.get("preflight") or {}
                ranges = []
                for comparison in pf.get("comparisons", [pf]):
                    label = "、".join(comparison.get("destinations", [])) or "待推范围"
                    if "commitCount" in comparison:
                        ranges.append(f"\n{label}：{comparison['commitCount']} 个提交，{comparison['fileCount']} 个变更文件")
                    elif comparison.get("error"):
                        ranges.append(f"\n{label}：无法读取变更范围，{comparison['error']}")
                stats = "".join(ranges)
                dirty = (f"\n⚠ 注意：工作区仍有 {pf['uncommittedCount']} 个未提交改动未包含在本次推送中"
                         if pf.get("uncommittedCount") else "")
                grant = f"\n{pf['guidance']}" if pf.get("guidance") else ""
                link = r.get("reviewUrl") or f'桌面未运行。使用 desktop --open "{r["reviewFragment"]}" 打开此编号。'
                extra = f"{stats}{dirty}{grant}\n预演编号：{r['previewId']}\n审核入口：{link}"
            out(r, j, f"{action}：{r['branch']} → {r['remote']}/{r['target']}  {r['sha'][:12]}"
                + status + "\n推送地址：" + addresses + extra)
        elif a.cmd == "push-review":
            out(push_review.read(core.find_project(a.project), a.preview_id, status_only=a.status_only,
                                 wait_seconds=a.wait), j)
        elif a.cmd == "push-history":
            out(core.push_history(core.find_project(a.project)["id"], a.limit), j)
        elif a.cmd == "sync":
            r = core.sync_branch(core.find_project(a.project), a.branch, a.remote, a.from_branch, strategy=a.strategy,
                                 expected_sha=a.expect_sha, expected_destination=a.expect_destination)
            out(r, j, r["message"])
        elif a.cmd == "check":
            p = core.find_project(a.project)
            r = core.full_check(p, with_command=not a.no_command)
            summary = fmt_problems(r["problems"]) if r["ok"] is not None else ""
            out(r, j, f"内置检查 {r['files']} 个文件，用时 {r['seconds']}s\n" + "\n".join(filter(None, [summary, r["note"]])))
            return 2 if r["ok"] is None else int(not r["ok"])
        elif a.cmd == "run":
            p = core.find_project(a.project)
            r = core.run_once(p, a.command, a.timeout)
            tail = "\n".join(ln["t"] for ln in r["lines"][-60:])
            state = "达到观察时限，已停止；仅确认进程在时限内未退出" if r["alive"] else f"退出码 {r['code']}"
            summary = fmt_problems(r["problems"])
            if r["omittedProblems"]:
                summary += f"\n已省略 {r['omittedProblems']} 条诊断输出。"
            out(r, j, f"$ {r['command']}\n{tail}\n\n{state}\n{summary}")
            return 0 if r["ok"] else 1
        elif a.cmd == "set":
            p = core.update_project(core.find_project(a.project)["id"], {a.field: a.value})
            out(p, j, f"{p['id']}.{a.field} = {a.value}")
        elif a.cmd == "grep":
            from hub import search
            r = search.grep(a.pattern, a.projects or None, a.group, a.tag, a.regex, not a.case, a.glob, a.max,
                            whole_word=a.word)
            lower_bound = "至少 " if any(item["truncated"] for item in r["results"]) else ""
            lines = [f"{lower_bound}{r['total']} 行匹配，{r['matched']}/{r['projects']} 个项目，用时 {r['seconds']}s"]
            for res in r["results"]:
                lines.append(f"\n[{res['id']}] {res['path']}" + (f"  错误：{res['error']}" if res.get("error") else ""))
                lines += [f"  {h['file']}:{h['line']}: {h['text']}" for h in res["hits"]]
                if res["truncated"]:
                    lines.append("  …（已截断，用 --max 调大）")
            out(r, j, "\n".join(lines))
        elif a.cmd == "overview":
            from hub import manage
            r = manage.overview(a.group, verify_ahead=a.verify_ahead)
            sm = r["summary"]
            rows = [(f"{sm['projects']} 个项目：{sm['dirty']} 个有未提交改动，按本地缓存 {sm['ahead']} 个领先，"
                     f"{sm['behind']} 个落后，{sm['missing']} 个目录失效，{sm['noRemote']} 个无远端")]
            for p in r["projects"]:
                if not p["exists"]:
                    state = "目录不存在"
                elif p.get("statusError"):
                    state = p["statusError"]
                elif not p["git"]:
                    state = "非 git"
                else:
                    state = (f"{p['branch']}" + (f" ✎{p['changes']}" if p["changes"] else "")
                             + (f" ↑{p['ahead']}" if p["ahead"] else "") + (f" ↓{p['behind']}" if p["behind"] else ""))
                rows.append(f"{'★' if p['pinned'] else ' '} {p['id']:<24} {state}")
                if check := p.get("remoteCheck"):
                    from hub import remote_state
                    rows.append("  " + (check.get("error") or remote_state.describe(check)))
            out(r, j, "\n".join(rows))
        elif a.cmd in ("pin", "unpin"):
            from hub import manage
            ids = manage.set_pinned(a.projects, a.cmd == "pin")
            out({"projects": ids, "pinned": a.cmd == "pin"}, j, ("已置顶：" if a.cmd == "pin" else "已取消置顶：") + "、".join(ids))
        elif a.cmd == "relocate":
            from hub import manage
            p = manage.relocate(a.project, a.path)
            out(p, j, f"{p['id']} → {p['path']}")
        elif a.cmd == "prune":
            from hub import manage
            r = manage.prune(dry_run=not a.yes)
            text = ("已移除：" + "、".join(r["removed"])) if a.yes else \
                ("\n".join(f"  {m['id']}  {m['path']}" for m in r["missing"]) + "\n加 --yes 移除以上登记") if r["missing"] \
                else "没有失效的登记"
            out(r, j, text if r["removed"] or r["missing"] or not a.yes else "没有失效的登记")
        elif a.cmd == "github":
            from hub import github
            if a.gh == "status":
                r = github.status()
                text = ("未连接 GitHub" if not r["connected"] else
                        f"已连接：{r.get('login')}（{r['mode']}）{'' if r.get('ok', True) else '  ⚠ ' + r.get('error', '')}\n"
                        f"Agent 权限：建仓 {'✓' if r['grants']['createRepo'] else '✗'}  推送 {'✓' if r['grants']['push'] else '✗'}"
                        f"  新仓库默认{'私有' if r['defaultPrivate'] else '公开'}")
                out(r, j, text)
            elif a.gh == "connect":
                grants = {"createRepo": not a.no_create, "push": not a.no_push}
                if a.use_git_login:
                    r = github.connect("git-credential", grants=grants, default_private=not a.public)
                else:
                    import getpass
                    tok = sys.stdin.readline().strip() if not sys.stdin.isatty() else getpass.getpass("GitHub 令牌：")
                    r = github.connect("token", tok, grants, not a.public)
                out(r, j, f"已连接 GitHub：{r.get('login')}")
            elif a.gh == "disconnect":
                github.disconnect()
                out({"ok": True}, j, "已移除 GitHub 授权")
            elif a.gh == "create-repo":
                r = github.create_repo(a.name, False if a.public else None, a.desc, a.org)
                out(r, j, f"已创建 {r['fullName']}：{r['url']}")
            elif a.gh == "publish":
                r = github.publish(a.project, a.repo, False if a.public else None, a.desc, a.org, a.remote, a.branch,
                                   a.existing)
                out(r, j, f"{'已新建并' if r['created'] else '已'}推送 {r['branch']} → {r['url']}")
        elif a.cmd == "mcp":
            from hub import mcp_server
            mcp_server.serve(catalog_only=a.catalog_only, workflow=a.workflow)
        elif a.cmd == "codex-plugin":
            from hub import agent_plugin
            r = agent_plugin.prepare(install=a.install, workflow=a.workflow)
            label = f"已启用 {r['plugin']}，请使用新会话。" if a.install else "已生成本机 Codex 插件。"
            out(r, j, f"{label}\n{r['marketplacePath']}")
        elif a.cmd == "swe-agent":
            from hub.swe_install import setup
            result = setup(install=a.install, remove=a.remove, root=a.swe_root)
            out(result, j, f"SWE-agent  {result['status']}  {result['path']}")
        elif a.cmd == "local-agents":
            from hub.local_agents import connect
            rows = connect(install=a.install, workflow=a.workflow, agent=a.agent)
            out(rows, j, "\n".join(f"{r['agent']}  {r['status']}  {r.get('reason', r['path'])}" for r in rows)
                or "没有发现支持的独立 Agent 配置。")
            if any(r["status"] == "skipped" for r in rows):
                return 2
        elif a.cmd == "mcp-config":
            from hub import agent_profiles
            r = agent_profiles.config_snippets(workflow=a.workflow)
            out(r, j, "Claude Code：\n  " + r["claude"] + "\n\nCodex（~/.codex/config.toml）：\n" + r["codex"]
                + "\n\n通用 JSON：\n" + r["json"])
    except core.HubError as e:
        conflict = e.details.get("conflict")
        text = f"错误：{e}" + ("\n" + push_conflict.describe(conflict) if conflict else "")
        if e.details.get("code") == "git_identity_required":
            text += "\n" + e.details["hint"]
        if e.details.get("requestId"):
            text += "\n请求编号：" + e.details["requestId"]
        out({"error": str(e), **e.details}, j, text)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
