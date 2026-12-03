# Project Hub · 本机项目仓库

把本机散落的项目登记到一个地方：按分组管理相关项目、浏览源码和分支、提交到指定分支、
一键用 VS Code / 资源管理器 / 终端打开、运行并实时检查报错；授权后一键发布到 GitHub，
Agent 也能通过 MCP 直接建仓、提交和推送。只用 Python 标准库，无需安装依赖。

## 安装

1. 打开 [Releases](https://github.com/suyunpledge/project-hub/releases/latest)，下载 **ProjectHub-Setup-x.y.z.exe**。
2. 双击运行，点「安装」。安装到当前用户，**不需要管理员权限**，自带 Python 运行时。
3. 从桌面或开始菜单打开 **Project Hub**。

- 需要已安装 [Git](https://git-scm.com/download/win)（分支、提交、推送都依赖它）。
- 已登记的项目保存在 `%LOCALAPPDATA%\ProjectHub`，重装或升级不会丢失；在「应用和功能」里可卸载。
- 安装时勾选「添加 hub 命令」后，新开的终端里可直接运行 `hub find …`、`hub commit …`。
- Windows SmartScreen 可能提示「未知发布者」（安装包没有商业代码签名）：点「更多信息 → 仍要运行」。
  每个 Release 附带 `.sha256` 文件，可用 `certutil -hashfile ProjectHub-Setup-x.y.z.exe SHA256` 核对。

### 从源码运行

```
python hub.py desktop          # 桌面窗口（Edge 应用模式；装了 pywebview 则用原生窗口）
python hub.py serve --open     # 只用浏览器：http://127.0.0.1:8790
python hub.py install-shortcuts
```

自己打包安装程序：`python installer/build.py --download`，产物在 `dist/`。
推送 `v*` 标签时，GitHub Actions 会运行测试、打包并发布到 Releases（见 `.github/workflows/release.yml`）。

## 功能

| 位置 | 能做什么 |
|---|---|
| 总览 | 所有项目的分支、未提交改动、待推送/落后、最近提交、远端一览；按状态筛选 |
| 搜索（Ctrl K） | 按名称、标签、分组或路径查找项目，支持全半角、缩写和近似拼写。按 Tab 切到跨项目代码搜索，可按整词、大小写和文件类型筛选并打开命中行 |
| 侧栏 | 分组、置顶、拖动换组；Ctrl/Shift 多选后批量移组、加标签、置顶 |
| 源码 | 文件树 + 语法高亮；查看工作区或任一分支；直接编辑保存 |
| 变更 | 逐文件 diff，勾选文件提交到当前或**任意其他分支**（不切换工作区） |
| 历史 | 按分支看提交记录与 diff |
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

## GitHub 与 MCP

在侧栏点 **GitHub** 授权，二选一：

- **复用 Git 已登录的账号**：直接使用 Git Credential Manager 里的 GitHub 登录，Hub 不保存令牌；
- **个人访问令牌**：需要 `repo` 权限（或细粒度令牌的 Administration + Contents 读写），
  用 Windows DPAPI 加密保存，只有当前 Windows 用户能解密。

授权时可分别允许 Agent「新建仓库」和「推送」，新仓库默认私有。

在 Agent 中注册 MCP 服务器（GitHub 对话框里可一键复制）：

```
hub mcp-config     # 输出带本机实际路径的 Claude Code 命令、Codex 配置和通用 JSON
```

MCP 工具：`hub_search` `hub_grep` `hub_overview` `hub_info` `hub_status` `hub_commit` `hub_check`
`hub_run` `hub_push` `hub_push_review` `hub_sync` `hub_board` `hub_board_record` `github_status` `github_create_repo` `github_publish_project`。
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
