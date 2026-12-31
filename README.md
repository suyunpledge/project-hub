# Project Hub · 本机项目仓库

把本机散落的项目登记到一个地方：按分组管理相关项目、浏览源码和分支、提交到指定分支、
一键用 VS Code / 资源管理器 / 终端打开、运行并实时检查报错；授权后一键发布到 GitHub，
Agent 也能通过 MCP 直接建仓、提交和推送。后端可用 Python 标准库独立运行，Windows 安装版另带 C 语言编写的 Git 状态分页模块。

## 安装

1. 打开 [Releases](https://github.com/suyunpledge/project-hub/releases/latest)，下载 **ProjectHub-Setup-x.y.z.exe**。
2. 在 64 位 Windows 10 或 11 上双击运行，点「立即安装」。安装到当前用户，**不需要管理员权限**。
3. 从桌面或开始菜单打开 **Project Hub**。

- 从 1.5.0 起，安装包内含 Python、MinGit、Node.js、npm、npx 和 TypeScript。预留约 300 MiB 的程序空间，升级时还需要临时解压空间。
- 已登记的项目保存在 `%LOCALAPPDATA%\ProjectHub`，重装或升级不会丢失；在「应用和功能」里可卸载。
- 安装时勾选「添加 hub 命令」后，新开的终端里可直接运行 `hub find …`、`hub commit …`。
- Windows SmartScreen 可能提示「未知发布者」（安装包没有商业代码签名）：点「更多信息 → 仍要运行」。
  每个 Release 附带 `.sha256` 文件，可用 `certutil -hashfile ProjectHub-Setup-x.y.z.exe SHA256` 核对。

### 新电脑首次提交

从 1.5.1 起，缺少 Git 身份时，提交页会请你填写姓名和邮箱。信息将写入本次提交的历史，推送后仓库读者可见。取消后可以继续编辑。Hub 不会修改项目或全局 Git 配置。

命令行可在提交时加 `--author "姓名 <邮箱>"`，MCP 使用 `author`。若已配置提交者，仍沿用其身份。若尚未配置，则本次作者也作为提交者。遇到 `git_identity_required` 时尚未提交，补充身份后请使用新的请求编号。离线时可提交和推送到可访问的本地仓库，推送至 GitHub 需要网络和相应权限。

### 查看运行环境

在安装目录执行 `.\hub.cmd environment` 或 `.\hub.cmd environment --json`，可查看当前工具的来源、路径、版本和 Git 状态分页加速是否启用。勾选了添加 PATH 时，可在新终端直接使用 `hub environment`。

| 工具 | 优先使用 | 离线后备 |
| --- | --- | --- |
| Python | 本机 64 位 CPython 3.12–3.14，需具备标准库和窗口启动器 | 3.14.10 嵌入版 |
| Git | 带有 sh 的 Git for Windows 2.50 及以上 | MinGit 2.56.1.windows.2 |
| Node.js | 本机 20 及以上 | Node.js 24.22.3，含 npm 和 npx |
| TypeScript 检查 | 项目的 typecheck、lint 或 check 脚本，其次为项目内的 tsc、本机 npm 安装的 tsc | 5.9.3 |

安装页显示检测到的本机工具。桌面端和命令行每次启动都会检查候选文件，优先复用兼容的本机工具。更换工具后重启 Hub 和使用它的 Agent 连接即可。内置工具只供 Hub 及其子进程使用。安装不会替换系统 Python、Git 或 Node.js。

需要排查环境冲突时，可在当前 PowerShell 中设置 `$env:PROJECT_HUB_RUNTIME = "bundled"` 强制使用内置工具。设为 `"path"` 可只检查 PATH，跳过注册表，未找到的工具仍由内置版本补齐。设置 `$env:PROJECT_HUB_NATIVE = "0"` 可关闭原生分页加速。关闭该终端后这些设置失效。

项目的第三方依赖、JDK、C/C++ 编译器和其他 SDK 由项目或本机提供。MinGit 可以执行 Hub 的推送钩子。使用 Bash、Perl 或其他额外命令的自定义钩子可能需要完整的 [Git for Windows](https://gitforwindows.org/mingit.html) 和相应工具。访问远端仍需网络及仓库权限。

### 从源码运行

```
python hub.py desktop          # 桌面窗口（Edge 应用模式；装了 pywebview 则用原生窗口）
python hub.py serve --open     # 只用浏览器：http://127.0.0.1:8790
python hub.py install-shortcuts
```

源码运行需要 Python 和 Git。打包使用 Windows x64、Python 3.12 及以上、.NET Framework 的 C# 编译器和 MinGW-w64 x64 的 `gcc`。可用 `CC` 指定编译器路径。没有 C 编译器时，构建命令可加 `--no-native`，状态分页会自动使用 Python。

```powershell
python installer/build.py --runtime-cache D:\shared\downloads --download
python installer/verify.py dist\ProjectHub-Setup-1.6.0.exe
```

`--runtime-cache` 可重复指定，也可用 `PROJECT_HUB_RUNTIME_CACHE` 指定以分号分隔的缓存目录。复用时只读取 [运行时清单](installer/runtimes.lock.json) 指定的归档并检查 SHA-256，不会执行其他项目的构建脚本。省略 `--download` 可离线构建，启用时仅下载缺失或校验不通过的归档到 `installer/cache`。自检在临时目录中安装和卸载，推送测试只用两个本地仓库。
推送 `v*` 标签时，GitHub Actions 会运行测试、打包并发布到 Releases（见 `.github/workflows/release.yml`）。

## 功能

| 位置 | 能做什么 |
|---|---|
| 总览 | 所有项目的分支、未提交改动、待推送/落后、最近提交、远端一览；按状态筛选 |
| 搜索（Ctrl K） | 按名称、标签、分组或路径查找项目，支持全半角、缩写和近似拼写。按 Tab 切到跨项目代码搜索，可按整词、大小写和文件类型筛选并打开命中行 |
| 侧栏 | 分组、置顶、拖动换组；Ctrl/Shift 多选后批量移组、加标签、置顶 |
| 源码 | 文件树 + 语法高亮；查看工作区或任一分支；直接编辑保存 |
| 变更 | 逐文件 diff，勾选文件提交到当前或**任意其他分支**（不切换工作区） |
| 历史 | 查看分支历史，或切换到「提交轨迹」跨工作树核对提交、留言、审核回执和标签 |
| 运行 / 问题 | 运行命令、实时输出、解析报错位置；保存即检查 Python/JS/JSON |
| GitHub | 授权后一键「发布到 GitHub」（新建仓库 + 推送）；设置 Agent 可做的事 |
| 推送审核 | 按 Agent 提供的预演编号核对分支、各地址的提交和文件差异，确认推送或退回审核意见 |
| Agent 协作 | 提交冲突打回并定位文件、行号与对方提交；推送冲突通知发给持有预演的在线 Agent；提交自动记入留言板，status/info 直接附最近留言，多 worktree 合并可见 |

在「源码」中打开工作区的 HTML 或 HTM 文件，保存修改后可点「预览此网页」。静态网页直接预览；
需要后端或前端开发服务器的项目，在「运行」里启动项目命令，再打开程序输出的本地地址。
带 `Main.java` 的简单 Java 程序可使用 JDK 11 或以上直接运行。C/C++ 工程可填写自己的编译和启动命令，
例如在 Windows 安装了 GCC 的情况下使用 `gcc main.c -o demo.exe && .\demo.exe`。

目录被移动时，项目页会提示「重新定位」；`hub prune` 清理已失效的登记。
登记文件损坏时自动从备份恢复（坏文件另存为 `hub.corrupt-*.json`）。

## 查找项目和核对提交轨迹

项目改名后仍可按产品名查找。登记信息没有直接命中时，搜索会尝试本地项目根目录下的 README 一级标题、`package.json`、`pyproject.toml` 和 `Cargo.toml` 中的名称。返回的 `matchedName`、`matchSource` 说明匹配依据。确认路径后使用 `id:…` 引用，搜索不会更改项目名称、标签或分组。

在总览点「提交轨迹」查看不同本地仓库的最近记录。点开一条记录即可查看这笔提交的改动、补记本机留言，或按原预演编号进入审核页。在项目的「历史」页也能直接切换到所有工作树的提交轨迹。

```powershell
hub activity --all --limit 20 --json
hub activity id:my-project --limit 10 --json
hub remote-status id:my-project --remote origin --tag v1.0.0 --json
```

- 轨迹读取本地 Git 引用日志，按仓库和完整 SHA 去重，包括分离的 HEAD。相同仓库的工作树共享轨迹，复制到不同目录的独立克隆分别统计。历史可能因引用日志过期、禁用或扫描上限而不完整。汇总会跳过网络目录，具体原因见 `skipped`。
- 「Hub 提交」依据本地 Git 日志中的 Hub 标记。其他本地提交显示为「Git 提交」。提交作者、留言和入口均不能单独证明是哪位 Agent 执行了操作。
- 本地标签、推送记录和旧回执不代表远端当前状态。在标签旁点「核实远端」会按实际推送地址分别核对标签对象。多个远端时先选名称。附注标签即便仍指向原提交，替换附注也会显示变化。标签核实不会创建、移动或推送任何标签，也不会更新跟踪分支。

## GitHub 与 MCP

在侧栏点 **GitHub** 授权，二选一：

- **复用 Git 已登录的账号**：直接使用 Git Credential Manager 里的 GitHub 登录，Hub 不保存令牌；
- **个人访问令牌**：需要 `repo` 权限（或细粒度令牌的 Administration + Contents 读写），
  用 Windows DPAPI 加密保存，只有当前 Windows 用户能解密。

授权时可分别允许 Agent「新建仓库」和「推送」，新仓库默认私有。

### 让 Codex 自己找到项目

已安装 Codex CLI 时，在本源码目录运行一次 `python hub.py codex-plugin --install`。使用包含此命令的 Windows 安装版时可运行 `hub codex-plugin --install`。插件绑定当前登记库。使用自定义数据目录时，将 `--data <目录>` 放在子命令前。切换登记库或移动插件来源时，先用 `codex plugin marketplace remove project-hub-local` 移除旧来源，再从新位置运行安装命令。

在新的本机 Codex 会话里可以直接说“找出未分组的 Python 项目，先给我分类建议”或“把这两个仓库归到开发工具，并加上工具链标签”。插件提供查找、详情、分组和标签四个工具，分组和标签写入本机 Project Hub 登记库。插件随任务调用。要卸载它，运行 `codex plugin remove project-hub@project-hub-local`。

### 接入本机其他独立 Agent

`python hub.py local-agents` 显示当前用户已检测到的专用配置及路径。运行 `python hub.py local-agents --install` 接入所选登记库，可加 `--json` 获取逐项结果。新开 Agent 会话后，可以直接要求查找项目、给出分类建议或按指定范围改分组和标签。应用有 MCP 刷新入口时也可以直接刷新。

MCP 配置注册本地的 `project-hub-catalog` 服务。使用个人技能目录的 Agent 会读到同名技能，按其中的绝对路径调用 Hub。Revon 的个人技能还需使用其原生 `capabilities trust project-hub-catalog` 启用。遇到同名且内容不同的服务或技能时，命令会报告具体文件供核对。移除接入时，在对应客户端移除同名服务或个人技能。

使用 OpenClaw 系列客户端时，安装器还会把技能加入已有明确技能名单的本机角色，JSON 回执的 `profiles` 会列出这些角色。使用 Docker Agent 时，会检查个人配置目录下以 JSON 语法编写的 Agent 定义，将入口添加到已经运行本地 MCP 工具的 root Agent。

### SWE-agent 与 Windows 登记库

在安装了 SWE-agent 1.x 的 Windows Python 环境中运行 `python hub.py swe-agent --install`，可为本地 Docker Desktop 的 `sweagent run` 和调用该入口的桌面前端接入当前登记库。自定义登记库可在子命令前传入 `--data <目录>`。使用其他解释器安装 SWE-agent 时可指定 `--swe-root <SWE-agent 源码目录>`。运行 `python hub.py swe-agent` 可检查接入状态，`--remove` 可撤销接入。升级 SWE-agent 后可重新检查。

任务开始时，SWE-agent 会把目录工具装入容器。容器通过 `host.docker.internal` 和本次运行专用的凭据访问宿主机服务，Windows 端负责加锁与保存。任务退出后连接失效。查找用 `project_hub_find`，查看分组用 `project_hub_groups`。用户要求修改时，给 `project_hub_organize` 传入查找返回的完整 `id:` 引用、操作（`tag`、`untag` 或 `group`）和值，再查一次即可核对保存结果。搜索返回的项目路径属于 Windows 宿主机。

使用本机 Ollama 的 `glm4:9b` 整理目录时，可在 Project Hub 根目录用以下 PowerShell 命令启动。这个配置通过 Ollama 的本地兼容接口调用模型，并使用 SWE-agent 的文本命令模式。

```powershell
$catalogConfig = (Resolve-Path .\hub\plugin_assets\swe_catalog_ollama.yaml).Path
python -m sweagent run --config $catalogConfig --problem_statement.text="查找 Project Hub，告诉我登记的路径和标签"
```

### 接入提交、推送和审核

在「Agent」中选择「复制开发连接 MCP 配置」，或按客户端选择下面的命令。开发连接 `project-hub-workflow` 绑定当前登记库。它包含项目整理、总览、远端核实、Git 状态、提交、留言板、推送及审核查询。运行命令、改写分支历史和创建 GitHub 仓库等工具仅在完整连接中提供。

```powershell
python hub.py mcp-config --workflow                  # 打印 Claude Code、Codex 和通用 JSON 配置
python hub.py codex-plugin --workflow --install      # 安装独立的 Codex 开发插件
python hub.py local-agents --workflow                # 仅检测支持的本机 MCP 客户端
python hub.py local-agents --workflow --agent "WorkBuddy" --install
```

原有整理连接、个人技能和 SWE-agent 容器权限保持不变。开发连接需要用预演编号确认推送，向 GitHub 正式推送仍受 Project Hub 的 Agent 授权限制。移除时删除客户端中的 `project-hub-workflow` 服务。Codex 插件可用 `codex plugin remove project-hub-workflow@project-hub-workflow-local` 移除。

### 核实推送目标

总览默认只读本地状态。「缓存领先」和「缓存落后」反映本地跟踪分支的记录。点击「核实领先项目」批量查询，或在任意已配置远端的分支旁点击「核实远端」。核实使用实际推送地址，逐个显示分叉、同步、分支缺失或读取失败的情况。需要补读历史时使用临时仓库，保留工作区、本地引用和 `FETCH_HEAD`。

同一轮核实只读取一次相同的地址。多地址查询共用最多 4 个工作线程，结果按配置顺序显示，超时地址标为「未能核实」。正式推送会重新核对，再按顺序写入。如果项目的 `pre-push` 钩子改动了多地址列表，Hub 会停止推送并提示重新预演。逐地址回执保留已经成功的结果，重新预演时会跳过仍在目标提交上的地址。

```powershell
python hub.py overview --verify-ahead --json
python hub.py remote-status id:project-hub --remote origin --to main --json
```

未连接、超时或历史不完整时会标明未核实。已核实仅代表查询时的结果，推送时仍会检查预演绑定的提交和目标。

### 连接完整 MCP 服务

在 Agent 中注册完整 MCP 服务器（GitHub 对话框里可一键复制）：

```
hub mcp-config     # 输出带本机实际路径的 Claude Code 命令、Codex 配置和通用 JSON
```

MCP 工具：`hub_catalog` `hub_organize` `hub_search` `hub_grep` `hub_overview` `hub_remote_status` `hub_info` `hub_status` `hub_commit` `hub_check`
`hub_run` `hub_push` `hub_push_review` `hub_push_history` `hub_sync` `hub_board` `hub_board_record` `github_status` `github_create_repo` `github_publish_project`。
Agent 提交后可直接用回执中的 `nextPreviewArguments` 预演指定提交。推送遇到分叉时，恢复回执会绑定本地提交、远端、目标分支和推送地址；同步前或重新预演时发现目标已经变化，Hub 会停下来提示核对。
多个 Agent 同时提交时，Hub 会按 Git 仓库协调写入。Agent 可传 `expectedHead` 和文件列表来保护自己的编辑基线；其他 Agent 只改了不同文件时可继续提交，文件重叠时打回，回执给出冲突文件、行号和对方的提交（含其留言目标）。含未解决冲突标记的文件会被拒收。重复执行可用 `ifChanged` 获取无改动回执。
网络工程使用 `--request-id` 或 MCP 的 `requestId` 标识一笔提交。遇到 Git 锁时，回执会指出具体路径。待写入者结束或管理员确认并处理遗留锁后，按原编号和原参数重试。Hub 会核实已成功的提交。对明确指定文件且已有候选的非检出分支请求，若期间分支只向前推进且无人改动所选路径，Hub 会从原快照补交，保留工作区里的后续编辑。桌面提交页会保留待核对的请求。详见 [网络共享上的提交与恢复](AGENTS.md#在网络共享上提交)。
提交成功后，目标与改动范围自动记入项目留言板；`hub status` / `hub info`（MCP 同名工具）直接附最近留言，同一仓库多个 worktree 的留言合并可见，接手的 Agent 读状态即可看到前任的目标。不同分支的推送预演各自独立，多个 Agent 可同时持有、互不覆盖。
大型工程可按页浏览源码、变更和提交历史。源码筛选覆盖整个文件列表，历史翻页固定在打开时的提交，超大差异会显示截断提示。Agent 可用 `hub_status` 的 `changeLimit` 获取部分变更和准确总数。
安装版可点击「Agent」查看适合当前项目的 PowerShell 命令。首次审核时，让 Agent 把预演返回的 `reviewFragment` 接在当前 Project Hub 地址后，在运行 Hub 的电脑上打开。确认前核对项目、目标分支和每个推送地址。退回意见和各地址的推送结果都可以用原预演编号查询。命令行用法见 [AGENTS.md](AGENTS.md)。

## 安全

- 服务只监听 127.0.0.1，并校验 Host 头和 `X-Hub` 请求头，其他网站无法调用；项目预览在单独端口，与管理接口隔离。
- 推送时令牌通过环境变量交给 Git，不出现在命令行或进程列表中；错误信息里的地址会去掉凭据。
- Agent 只能做用户在 GitHub 设置中授权的操作；断开授权即刻生效。
