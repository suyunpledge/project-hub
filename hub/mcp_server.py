"""Project Hub MCP server (stdio, JSON-RPC 2.0, standard library only).

Register it with an agent, e.g. Claude Code:
    claude mcp add project-hub -- python C:\\path\\to\\project-hub\\hub.py mcp
or Codex (~/.codex/config.toml):
    [mcp_servers.project-hub]
    command = "python"
    args = ["C:\\path\\to\\project-hub\\hub.py", "mcp"]

GitHub tools only work after the user authorized GitHub in Project Hub, and only for the
actions granted there (create repositories / push).
"""
from __future__ import annotations

import json
from collections import Counter
import subprocess
import sys
import threading
import traceback

from . import __version__, agent_profiles, board, core, git_requests, github, manage, push_conflict, push_review, search

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER = {"name": "project-hub", "title": "Project Hub", "version": __version__}

S = {"type": "string"}
B = {"type": "boolean"}
I = {"type": "integer"}
ARR = {"type": "array", "items": {"type": "string"}}
PROJECT = {"type": "string", "description": "项目引用：id:<id>、项目 id、显示名或目录路径"}


def _tool(name, title, description, props, required=(), read_only=False, destructive=False, open_world=False):
    return {"name": name, "title": title, "description": description,
            "inputSchema": {"type": "object", "properties": props, "required": list(required),
                            "additionalProperties": False},
            "annotations": {"readOnlyHint": read_only, "destructiveHint": destructive,
                            "openWorldHint": open_world, "idempotentHint": read_only}}


TOOLS = [
    _tool("hub_search", "查找项目",
          "按关键词（名称/标签/备注/分组/路径，全部命中）、分组、标签、类型查找已登记项目，按相关度排序；"
          "无直接结果时核对本地 README 标题和包名，matchedName、matchSource 标明命中依据。"
          "近似候选标记 fuzzy=true。strict=true 只返回直接匹配。核对路径后按 ref 使用。",
          {"query": S, "group": S, "tags": ARR, "kind": {"type": "string", "description": "python/node/web/git/…"},
           "missing": {**B, "description": "只看目录已失效的登记"}, "strict": B}, read_only=True),
    _tool("hub_grep", "跨项目搜索代码",
          "在多个项目中逐行查找文本。regex=true 使用 Python 正则。Git 工作树包括未跟踪且未忽略的文件。",
          {"pattern": S, "projects": {**ARR, "description": "限定项目引用；省略则按 group/tags 选择，再省略则全部"},
           "group": S, "tags": ARR, "regex": B, "ignoreCase": B,
           "wholeWord": {**B, "description": "只匹配完整词或标识符"},
           "globs": {**ARR, "description": "文件通配，如 *.py"}, "maxHits": {**I, "description": "每个项目最多返回的行数"}},
          ["pattern"], read_only=True),
    _tool("hub_activity", "查看提交轨迹",
          "只读查看本仓库近期本地提交，包含关联工作树、游离 HEAD、标签、留言及各预演回执。"
          "按 SHA 去重。不会连接远端，不能据此断言远端仍然同步或推断操作者身份。",
          {"project": PROJECT, "allProjects": {**B, "description": "指定一个项目或单独传 true 汇总本地仓库。"},
           "limit": {**I, "minimum": 1, "maximum": 100}}, read_only=True),
    _tool("hub_remote_status", "核实推送目标",
          "只读查询每个实际推送地址。分支返回领先和落后数。核实标签时使用 hub_activity 的 tags[].checkArguments，"
          "多远端需指定 remote，不能同时指定 branch 或 to。只有 synced 表示一致，unknown 需要重新核实。",
          {"project": PROJECT, "branch": S, "remote": S, "to": S, "tag": S, "expectedSha": S,
           "expectedTagObject": S}, ["project"], read_only=True, open_world=True),
    _tool("hub_overview", "项目总览",
          "项目总览的领先和落后数来自本地缓存。需要实时状态时，按项目调用 hub_remote_status。",
          {"group": S, "verifyAhead": {**B, "description": "核实本地领先的项目，实际推送地址的结果见 remoteCheck"}}, read_only=True, open_world=True),
    _tool("hub_info", "项目详情", "项目配置、远端地址、README 和最近提交。传 includeActivity=true 查看所有工作树"
          "最近 5 笔本机提交与本地标签，结果在 recentActivity 中。不会联网核实。",
          {"project": PROJECT, "includeActivity": B}, ["project"], read_only=True),
    _tool("hub_catalog", "查看登记库与分组", "查看本机 Project Hub 已登记的项目总数、分组及各组数量。",
          {}, read_only=True),
    _tool("hub_organize", "整理项目", "批量更改已登记项目的分组和标签。在同一事务中处理，返回实际项目引用。"
          "group 可用分组 ID 或名称，新名称会创建分组。优先用 hub_search 返回的 ref。",
          {"projects": {"type": "array", "items": PROJECT, "minItems": 1},
           "group": S, "addTags": ARR, "removeTags": ARR}, ["projects"]),
    _tool("hub_status", "Git 状态", "当前分支、分支列表和未提交改动。大型项目用 changeLimit 分页，用 nextChangeOffset 继续；changeLimit=0 仅返回计数及分支信息。",
          {"project": PROJECT, "changeLimit": {"type": "integer", "minimum": 0},
           "changeOffset": {"type": "integer", "minimum": 0}}, ["project"], read_only=True),
    _tool("hub_commit", "提交到分支",
          "把工作区文件提交到指定分支。分支不是当前分支时不会切换工作区；分支不存在会从 HEAD 新建。"
          "用 goal 留言说明目标，Hub 自动记录实际改动文件。提交后用 board.openArguments 打开 hub_board。"
          "列出自己的文件并传入开始编辑时的 expectedHead，可接纳不重叠的并发提交。"
          "网络盘提交请预先分配 requestId，断线后使用相同编号和原参数重试。"
          "requiresReview=true 时请暂停自动重试，核对回执中的分支、候选提交或锁路径。"
          "git_lock_exists 时保留锁，等写入者结束，或由管理员核实并处理遗留锁。"
          "reflog_not_current 时等共享盘视图一致后按原编号重试。补交返回实际 sha 和原候选 originalCandidateSha。"
          "unsafe_cifs_git_metadata 时从符合回执要求的挂载访问同一仓库；published_history_discontinuous 时核对服务器分支与候选。"
          "若已返回提交 SHA 而留言或终态回执待补，可用原 requestId 核实。"
          "ifChanged=true 时没有改动会返回 no_changes。只有 committed=true 时才用 nextPreviewArguments 预演。",
          {"project": PROJECT, "message": S, "branch": S, "files": ARR, "base": S, "goal": S,
           "expectedHead": {**S, "description": "目标分支或新分支基准的完整提交 SHA"},
           "requestId": {**S, "description": "同一任务固定的请求编号，可用 UUID；重试时保持不变"},
           "ifChanged": {"type": "boolean"}, "author": {**S, "description": "姓名 <邮箱>。仅用于本次提交，缺少 Git 提交者时也用作提交者。"}},
          ["project", "message"]),
    _tool("hub_board", "打开项目留言板", "返回本机文件路径和最近 20 条留言。", {"project": PROJECT}, ["project"], read_only=True),
    _tool("hub_board_record", "补记提交留言", "提交成功但未能保存留言时使用，同一 SHA 仅记一次。",
          {"project": PROJECT, "sha": S, "goal": S}, ["project", "sha"]),
    _tool("hub_check", "检查错误", "内置语法检查（Python/JS/JSON）+ 项目配置的检查命令。",
          {"project": PROJECT, "runCommand": {**B, "description": "是否运行项目的检查命令，默认 true"}},
          ["project"], read_only=True),
    _tool("hub_run", "运行并捕获报错", "运行项目命令最多 timeout 秒，返回输出尾部和解析出的报错位置。",
          {"project": PROJECT, "command": S, "timeout": {"type": "number"}}, ["project"]),
    _tool("hub_push_history", "查询推送历史", "查看各分支的活动预演和近期审核回执，包括来源、尝试次数、最近失败原因。"
          "仅用于核对，请勿直接取最新编号执行推送。",
          {"project": PROJECT, "limit": {**I, "minimum": 1, "maximum": 64}}, ["project"], read_only=True),
    _tool("hub_push_review", "核对推送预演", "按编号查看预演或最终回执。可设 waitSeconds 阻塞等待人工确认/退回或冲突变化。"
          "多地址推送中断时，delivery.destinations 是最近的执行或核对结果，destinations[].action 是原预演计划。",
          {"project": PROJECT, "previewId": S,
           "statusOnly": {**B, "description": "等待审核时设为 true，跳过提交和文件差异计算"},
           "waitSeconds": {"type": "number", "description": "等待状态离开 pending 的最长秒数（0-120），有结果即刻返回"}},
          ["project", "previewId"], read_only=True),
    _tool("hub_push", "推送分支",
          "推送本地分支到已配置的远端。先 dryRun=true 预演拿到 previewId、reviewUrl 与 preflight 摘要，再带 previewId 正式推送。"
          "预演可传入提交回执的 expectedSha。把 reviewUrl（或 reviewFragment）交给人工审核，用 hub_push_review(waitSeconds=...) 等待结果。"
          "遇到 non_fast_forward 请停止推送，核对目标并整合远端改动后重新预演。"
          "推送 github.com 远端需要用户已授权「推送」。",
          {"project": PROJECT, "branch": S, "remote": S, "to": S, "dryRun": B, "previewId": S,
           "expectedSha": {**S, "description": "绑定完整提交 SHA，确认时可沿用预演原值"},
           "expectedDestination": {**S, "description": "预演时原样传入同步回执中的目标指纹"}},
          ["project"], destructive=True, open_world=True),
    _tool("hub_sync", "同步远端分支",
          "将远端提交整合到指定本地分支。rebase（默认）会改写本地提交，merge 会保留分支历史。"
          "适合处理 non_fast_forward 或推送前同步远端。遇到代码冲突时不会改动工作区，直接返回 conflictingFiles。",
          {"project": PROJECT, "branch": {**S, "description": "本地分支，默认当前分支"},
           "remote": {**S, "description": "Git 远端名称，默认按分支推送配置自动选择"},
           "fromBranch": {**S, "description": "要整合的远端分支名，默认与本地分支同名"},
           "expectedSha": {**S, "description": "恢复回执中的完整本地提交 SHA"},
           "expectedDestination": {**S, "description": "恢复回执中的目标指纹"},
           "strategy": {"type": "string", "enum": ["rebase", "merge"], "description": "整合方式：rebase（默认）或 merge"}},
          ["project"], destructive=True, open_world=True),
    _tool("github_status", "GitHub 授权状态", "是否已连接 GitHub、账号、以及用户授予 Agent 的权限（建仓 / 推送）。",
          {}, read_only=True, open_world=True),
    _tool("github_create_repo", "新建 GitHub 仓库",
          "在用户的 GitHub 账号（或 org）下新建一个空仓库。需要用户授权「创建仓库」。默认私有。",
          {"name": S, "private": B, "description": S, "org": S}, ["name"], open_world=True),
    _tool("github_publish_project", "发布项目到 GitHub",
          "为已登记项目新建 GitHub 仓库（或接到已有仓库 existing=true），添加远端并推送当前分支。"
          "可重复调用：远端已存在时直接推送更新。需要用户授权「推送」（新建时还需「创建仓库」）。",
          {"project": PROJECT, "repoName": S, "private": B, "description": S, "org": S,
           "remote": S, "branch": S, "existing": B}, ["project"], open_world=True),
]


_BY_NAME = {tool["name"]: tool for tool in TOOLS}
CATALOG_INSTRUCTIONS = ("用户想找本机项目或整理仓库时，使用 Project Hub 的登记库。hub_catalog 显示总数和已有分组，"
                        "hub_search 可按项目、分组、标签或类型查找。同名时核对路径，使用返回的 ref。"
                        "用户要求执行整理时，hub_organize 可以批量调整分组及标签。")


def _strings(values, field):
    if not isinstance(values, list) or not all(isinstance(value, str) and value.strip() for value in values):
        raise core.HubError(f"{field} 需要非空字符串组成的数组。", code="invalid_organization")
    return list(dict.fromkeys(values))


def _call(name: str, a: dict, *, cancelled=None):
    if name == "hub_catalog":
        catalog = core.load_catalog()
        counts = Counter(p["group"] for p in catalog["projects"])
        return {"projectCount": len(catalog["projects"]),
                "groups": [{**g, "count": counts[g["id"]]} for g in catalog["groups"]]}
    if name == "hub_organize":
        refs = _strings(a["projects"], "projects")
        adds = _strings(a.get("addTags", []), "addTags")
        removes = _strings(a.get("removeTags", []), "removeTags")
        group = a.get("group")
        if "group" in a and (not isinstance(group, str) or not group.strip()):
            raise core.HubError("group 需要分组 ID 或名称。", code="invalid_organization")
        if not (adds or removes or group) or ({v.strip().casefold() for v in adds} & {v.strip().casefold() for v in removes}):
            raise core.HubError("请指定分组或要增减的标签，添加与移除的标签不能重叠。", code="invalid_organization")
        ids = manage.batch(refs, group=group, add_tags=adds, remove_tags=removes)
        return {"projects": ["id:" + pid for pid in dict.fromkeys(ids)]}
    if name == "hub_search":
        return search.search_projects(a.get("query", ""), a.get("group"), a.get("tags") or [], a.get("kind"),
                                      bool(a.get("missing")), fuzzy=not a.get("strict", False))
    if name == "hub_grep":
        return search.grep(a["pattern"], a.get("projects"), a.get("group"), a.get("tags"), bool(a.get("regex")),
                           a.get("ignoreCase", True), a.get("globs"), a.get("maxHits", 50),
                           whole_word=a.get("wholeWord", False))
    if name == "hub_remote_status":
        return git_requests.remote_status(core.find_project(a["project"]), a)
    if name == "hub_activity":
        from . import activity
        return activity.query(a.get("project"), a.get("limit", 20), all_projects=a.get("allProjects", False))
    if name == "hub_overview":
        if not isinstance(a.get("verifyAhead", False), bool):
            raise core.HubError("verifyAhead 需要布尔值。")
        return manage.overview(a.get("group"), verify_ahead=a.get("verifyAhead", False))
    if name == "hub_info":
        p = core.find_project(a["project"])
        if type(a.get("includeActivity", False)) is not bool:
            raise core.HubError("includeActivity 需要布尔值。", code="invalid_activity_scope")
        isgit = core.is_git(p["path"])
        remotes = core.git(p["path"], "remote").split() if isgit else []
        extra = {}
        if isgit and a.get("includeActivity"):
            from . import activity
            extra["recentActivity"] = activity.summary(p)
        return {**p, **extra, "kinds": core.detect(p["path"])["kinds"], "remoteTargets": core.remote_targets(p["path"], remotes),
                "readme": core.readme_head(p["path"]),
                "recent": [c["subject"] for c in core.git_log(p["path"], n=5)] if isgit else [],
                "recentBoard": board.recent(p, limit=5), "boardPath": str(board.path_for(p))}
    if name == "hub_status":
        p = core.find_project(a["project"])
        info = core.git_info(p["path"], change_limit=a.get("changeLimit"), change_offset=a.get("changeOffset", 0))
        info["recentBoard"] = board.recent(p, limit=5)
        info["boardPath"] = str(board.path_for(p))
        return info
    if name == "hub_commit":
        return git_requests.commit(core.find_project(a["project"]), a)
    if name == "hub_board":
        return board.read(core.find_project(a["project"]))
    if name == "hub_board_record":
        return board.record(core.find_project(a["project"]), a["sha"], a.get("goal"))
    if name == "hub_check":
        return core.full_check(core.find_project(a["project"]), with_command=a.get("runCommand", True))
    if name == "hub_run":
        r = core.run_once(core.find_project(a["project"]), a.get("command"), float(a.get("timeout", 30)))
        r["lines"] = r["lines"][-120:]
        return r
    if name == "hub_push_history":
        return core.push_history(core.find_project(a["project"])["id"], a.get("limit", 20))
    if name == "hub_push_review":
        if not a.get("previewId"):
            raise core.HubError("请指定要审核的预演编号。", code="preview_id_required")
        status_only = a.get("statusOnly", False)
        if not isinstance(status_only, bool):
            raise core.HubError("statusOnly 需要布尔值 true 或 false。", code="invalid_review_mode")
        return push_review.read(core.find_project(a["project"]), a["previewId"], status_only=status_only,
                                wait_seconds=a.get("waitSeconds", 0), cancelled=cancelled)
    if name == "hub_push":
        guards = git_requests.recovery_guards(a)
        dry_run = a.get("dryRun", False)
        if not isinstance(dry_run, bool):
            raise core.HubError("dryRun 需要布尔值 true 或 false。", code="invalid_push_mode")
        if "previewId" in a:
            core._require_preview_id(a["previewId"])
        return core.push_project(core.find_project(a["project"]), a.get("branch"), a.get("remote"), a.get("to"),
                                 dry_run, a.get("previewId"), agent_push=True, **guards)
    if name == "hub_sync":
        guards = git_requests.recovery_guards(a)
        return core.sync_branch(core.find_project(a["project"]), a.get("branch"), a.get("remote"),
                                a.get("fromBranch"), strategy=a.get("strategy", "rebase"), **guards)
    if name == "github_status":
        return github.status()
    if name == "github_create_repo":
        return github.create_repo(a["name"], a.get("private"), a.get("description", ""), a.get("org"))
    if name == "github_publish_project":
        return github.publish(a["project"], a.get("repoName"), a.get("private"), a.get("description"), a.get("org"),
                              a.get("remote", "origin"), a.get("branch"), bool(a.get("existing")))
    raise KeyError(name)


def _result(payload, is_error=False) -> dict:
    text = json.dumps(payload, ensure_ascii=False, indent=1, default=str)
    res = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if isinstance(payload, dict):
        res["structuredContent"] = payload
    else:
        res["structuredContent"] = {"items": payload}
    return res


def handle(msg: dict, session=None, *, cancelled=None) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    profile = session.profile if session else agent_profiles.FULL
    available = _BY_NAME if profile.tools is None else profile.tools
    if mid is None:  # notification (initialized, cancelled, …)
        if session and method == "notifications/initialized":
            session.ready = True
        if session and method == "notifications/cancelled":
            session.cancel_wait((msg.get("params") or {}).get("requestId"))
        return None
    try:
        if method == "initialize":
            wanted = (msg.get("params") or {}).get("protocolVersion")
            return _ok(mid, {"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
                             "capabilities": {"tools": {"listChanged": False}, "logging": {}}, "serverInfo": SERVER,
                             "instructions": CATALOG_INSTRUCTIONS + profile.guidance})
        if method == "ping":
            return _ok(mid, {})
        if method == "logging/setLevel":
            level = (msg.get("params") or {}).get("level")
            if level not in _LEVELS:
                return _err(mid, -32602, "Unknown log level")
            if session:
                session.level = level
            return _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": [_BY_NAME[name] for name in available]})
        if method == "tools/call":
            params = msg.get("params") or {}
            name, args = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or name not in available:
                return _err(mid, -32602, f"Unknown tool: {name}")
            if not isinstance(args, dict):
                return _err(mid, -32602, "Expected an arguments object")
            exec_token = (args.get("previewId") if session and name == "hub_push"
                          and not args.get("dryRun") and isinstance(args.get("previewId"), str) else None)
            if exec_token:
                session.begin_exec(exec_token)
            try:
                if (profile is agent_profiles.WORKFLOW and name == "hub_push"
                        and args.get("dryRun", False) is False and not args.get("previewId")):
                    raise core.HubError("请先用 dryRun=true 预演，再传回 pushArguments 中的 previewId。",
                                        code="preview_id_required")
                result = _call(name, args, cancelled=cancelled)
                if session and session.ready and name == "hub_push":
                    if result.get("dryRun"):
                        session.watch(result["project"], result["previewId"], result.get("branch", ""))
                    elif result.get("previewId"):
                        session.unwatch(result["project"], result["previewId"])
                if session and name == "hub_commit" and result.get("committed"):
                    session.notify("notice", {"type": "open_project_board", "sha": result["sha"], **result["board"]})
                return _ok(mid, _result(result))
            except core.HubError as e:
                if session and e.details.get("conflict"):
                    session.notify("error", e.details["conflict"])
                return _ok(mid, _result({"error": str(e), **e.details}, True))
            except (KeyError, TypeError, ValueError) as e:
                return _ok(mid, _result({"error": f"参数错误：{type(e).__name__}: {e}"}, True))
            finally:
                if exec_token:
                    session.end_exec(exec_token)
        return _err(mid, -32601, f"Method not found: {method}")
    except Exception as e:  # never let one request kill the server
        traceback.print_exc(file=sys.stderr)
        return _err(mid, -32603, f"{type(e).__name__}: {e}")


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")


class _Session:
    def __init__(self, send, *, catalog_only=False, workflow=False):
        self.send = send
        self.profile = (agent_profiles.CATALOG if catalog_only else
                        agent_profiles.WORKFLOW if workflow else agent_profiles.FULL)
        self.ready = False
        self.level = "info"
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.previews = {}
        self.executing = set()
        self.worker = None
        self.waits = {}

    def cancel_wait(self, mid):
        with self.lock:
            if isinstance(mid, (int, str)) and mid in self.waits:
                self.waits[mid].set()

    def dispatch_wait(self, msg):
        params = msg.get("params")
        if (self.profile is agent_profiles.CATALOG or msg.get("method") != "tools/call"
                or not isinstance(params, dict) or params.get("name") != "hub_push_review"):
            return False
        args = params.get("arguments")
        wait = args.get("waitSeconds") if isinstance(args, dict) else None
        mid = msg.get("id")
        if not isinstance(mid, (int, str)) or type(wait) not in (float, int) or not 0 < wait <= 120:
            return False
        with self.lock:
            if len(self.waits) >= 4 or mid in self.waits:
                self.send(_err(mid, -32000, "当前审核等待请求仍在处理中，请稍后再试。"))
                return True
            cancelled = self.waits[mid] = threading.Event()

        def run():
            try:
                reply = handle(msg, self, cancelled=cancelled)
                if reply and not self.stop.is_set() and not cancelled.is_set():
                    self.send(reply)
            finally:
                with self.lock:
                    self.waits.pop(mid, None)

        threading.Thread(target=run, daemon=True).start()
        return True

    def notify(self, level, data):
        if self.ready and not self.stop.is_set() and _LEVELS.index(level) >= _LEVELS.index(self.level):
            if data.get("type") == "push_conflict":
                data = {**data, "message": push_conflict.describe(data)}
            self.send({"jsonrpc": "2.0", "method": "notifications/message",
                       "params": {"level": level, "logger": "project-hub", "data": data}})

    def begin_exec(self, token: str):
        with self.lock:
            self.executing.add(token)

    def end_exec(self, token: str):
        with self.lock:
            self.executing.discard(token)

    def unwatch(self, pid: str, token: str):
        with self.lock:
            for key in [k for k, v in self.previews.items() if v == token]:
                del self.previews[key]

    def watch(self, pid, token, branch=""):
        with self.lock:
            self.previews[(pid, branch)] = token
            if self.worker is None:
                self.worker = threading.Thread(target=self._monitor, daemon=True)
                self.worker.start()

    def _monitor(self):
        while not self.stop.wait(5):
            with self.lock:
                watches = list(self.previews.items())
            for key, token in watches:
                if self.stop.is_set():
                    return
                pid = key[0] if isinstance(key, tuple) else key
                try:
                    self.check(pid, token, key=key)
                except (core.HubError, OSError, subprocess.TimeoutExpired):
                    continue

    def check(self, pid, token, *, key=None):
        with self.lock:
            if token in self.executing:
                return
        saved, receipt = push_review.lookup(pid, token)
        saved = saved or {}
        level, event = "error", None
        if saved.get("previewId") == token and not core.preview_expired(saved):
            project = core.find_project("id:" + pid)
            if project:
                error = push_conflict.inspect(project, saved)
                if not error:
                    return
                event = error.details["conflict"]
                if error.details.get("code") == "preview_stale" and not saved.get("attempted") and not saved.get("stale"):
                    with core._project_push_lock(pid, wait=False):
                        core._invalidate_preview(pid, token, error)
                latest = core.active_preview_snapshot(pid, token) or {}
                if (latest.get("previewId") != token or core.preview_expired(latest)
                        or latest.get("attempted") != saved.get("attempted") or latest.get("delivery") != saved.get("delivery")):
                    return
        else:
            if receipt and receipt.get("status") == "declined":
                level = "warning"
                event = {
                    "type": "push_review_declined",
                    "project": pid,
                    **receipt,
                    "message": (f"推送预演已被审核人退回 · {pid}（{receipt['branch']} → "
                                f"{receipt['remote']}/{receipt['target']}）\n审核意见：{receipt.get('reviewNote') or '未填写意见'}"),
                }
            elif receipt and receipt.get("status") == "pushed":
                level = "notice"
                event = {
                    "type": "push_review_pushed",
                    "project": pid,
                    **receipt,
                    "message": (f"该预演已完成推送 · {pid}（{receipt['branch']} → "
                                f"{receipt['remote']}/{receipt['target']} @ {receipt['sha'][:12]}）"),
                }
        with self.lock:
            watch_key = key if key is not None else next((k for k, v in self.previews.items() if v == token), None)
            if watch_key is None or self.previews.get(watch_key) != token or token in self.executing:
                return
            del self.previews[watch_key]
        if event:
            self.notify(level, event)


def serve(*, catalog_only=False, workflow=False) -> None:
    """Newline-delimited JSON-RPC on stdin/stdout. Logs go to stderr only."""
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    lock = threading.Lock()
    def send(data):
        with lock:
            stdout.write(json.dumps(data, ensure_ascii=False).encode("utf-8") + b"\n")
            stdout.flush()
    session = _Session(send, catalog_only=catalog_only, workflow=workflow)
    try:
        _serve_requests(stdin, session)
    finally:
        session.stop.set()


def _serve_requests(stdin, session):
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            reply = _err(None, -32700, "Parse error")
        else:
            if isinstance(msg, list):  # batch
                replies = [r for r in (handle(m, session) for m in msg if isinstance(m, dict)) if r]
                reply = replies or None
            else:
                if isinstance(msg, dict) and session.dispatch_wait(msg):
                    continue
                reply = handle(msg, session) if isinstance(msg, dict) else _err(None, -32600, "Invalid Request")
        if reply is not None:
            session.send(reply)
