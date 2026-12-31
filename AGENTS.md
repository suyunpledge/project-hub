# Project Hub — 给 Agent 的操作说明

Project Hub 是本机项目的登记处。每个项目仍留在它原来的目录、用它自己的 git 仓库；
Hub 负责登记、分组、按分支提交、运行和检查。所有命令都在本目录下执行：

```
cd <project-hub 目录>
python hub.py <命令> [--json]
```

`<项目>` 可以写 id、显示名或目录路径。加 `--json` 得到机器可读输出。
退出码：`0` 成功 / 无错误，`1` 检查或运行发现错误，`2` 用法或 git 错误。

## 1. 找到项目

```
python hub.py list                    # [分组] id  路径
python hub.py list --ungrouped        # 还没分组的项目
python hub.py list --group "分组名"
python hub.py find 接口 --group "后台服务" --kind python --json
python hub.py find --tag 发布 --tag 客户端 --json
python hub.py find --missing --json    # 找到目录已失效的登记
python hub.py status <项目>            # 当前分支 + 未提交改动
python hub.py status <项目> --change-limit 100 --change-offset 0 --json
python hub.py activity <项目> --limit 20 --json
python hub.py activity --all --limit 20 --json
python hub.py add <目录> --group "分组名"   # 登记新项目（分组不存在会自动创建）
python hub.py scan <用户主目录> --add    # 扫描目录（向下 2 层），把找到的项目都登记为未分组
```

查找会匹配项目 ID、显示名、路径、备注、分组和标签，多个关键词须全部命中。
JSON 数组按匹配结果返回，空数组表示没有匹配。按分组和路径选好项目后，把结果中的
`ref`（例如 `id:订单服务-2`）原样传给 `tag`、`commit`、`push`。普通名称或 ID
匹配到多个项目时，退出码为 2，JSON 中的 `candidates` 列出每个项目的引用、分组和路径。
标签可跨分组使用，支持中文，英文字母忽略大小写。

大型工作区可在 `hub_status` 传入 `changeLimit` 和 `changeOffset`，按回执的 `nextChangeOffset` 读取下一页。`changeCount` 是读取当时的完整变更数。只需要分支基线时，设置 `changeLimit: 0`；提交前仍以选定文件和 `expectedHead` 核对范围。

```
python hub.py tag <项目> --add 发布 --add 客户端 --json
python hub.py tag <项目> --remove 发布
python hub.py tag <项目> --json          # 查看当前标签
```

### 核对最新提交和标签

登记信息没有直接命中时，`find` 和 `hub_search` 也检查本地项目 README 一级标题和包名。根据 `matchedName`、`matchSource` 及实际目录识别改过名的项目。别名只用于检索，写操作仍使用结果中的 `ref`。

整理连接可用 `hub_info` 的 `includeActivity: true` 查看最近 5 笔本地提交。开发连接使用 `hub_activity`，传 `project` 查单个仓库，或单独传 `allProjects: true` 合并本机登记库的工作树。核对 `skipped`、`scanTruncated` 和 `warnings`，不要把未读取的仓库说成没有提交。

轨迹以本地引用日志为依据。区分记录提交时的 `branchLogs`、工作树的 `headLogs`、当前正好指向该提交的 `branches` 和本地 `tags`。标签存在不代表已合入主分支。若 `atCheckoutHead` 为假，`checkoutSha` 是登记目录当前检出的版本。可用 `worktrees` 核对提交来源的目录，不能凭 SHA 相同猜测工作树，也不要自动切换分支。

回执在 `receipts` 中，使用该条回执的项目和编号查看原审核结果。只有明确要求补记时，才将 `boardRecordArguments` 连同核实的目标传给 `hub_board_record`。

核实标签时把 `tags[].checkArguments` 原样传给 `hub_remote_status`，有多个远端时补充 `remote`。命令行可用以下形式。

```powershell
python hub.py remote-status id:my-project --remote origin --tag v1.0.0 --expect-sha <完整提交SHA> --expect-tag-object <标签对象SHA> --json
```

仅当所有地址标签对象一致时 `matches` 为真，退出码为 0。已核实但有变化或缺失时退出码为 1，无法核实或参数无效时为 2。收到 `remote_check_stale` 请刷新轨迹。不要将 Git 标签传给分支推送命令。

## 1.5 给项目分类（分组）

相关的项目放进同一个分组；桌面应用每 5 秒刷新，分好的组会直接出现在侧栏。

```
python hub.py groups                          # 现有分组和项目数
python hub.py info <项目>                      # 类型、README 开头、最近 5 次提交 —— 判断归属用
python hub.py group "分组名" <项目> <项目> ... --desc "这一组是什么" [--color "#10b981"]
python hub.py group-edit "分组名" --rename "新名" | --desc "说明" | --color "#hex" | --delete
python hub.py ungroup <项目> ...               # 移回「未分组」
```

- `group` 分组不存在就创建，已存在就把项目移进去；一个项目只属于一个分组。
- 删除分组不会删除项目，只把它们移回「未分组」。
- 多个 Agent 可以同时执行这些命令：登记文件有跨进程锁，不会互相覆盖。
- 分类只改登记信息（`data/hub.json`），不会移动或修改任何项目文件。

## 2. 提交到对应分支

```
python hub.py commit <项目> -b <分支> -m "说明" [文件 ...]
```

- `-b` 省略 → 提交到当前检出的分支（普通 `git add` + `git commit`）。
- `-b` 是**其他分支** → 把工作区里这些文件的当前内容叠加到该分支最新提交上，
  **不切换工作区、不影响用户正在看的分支**。分支不存在时从 `HEAD`（或 `--base <ref>`）新建。
- 不列文件 = 整个工作区快照（遵守 .gitignore）。建议 Agent 总是列出自己改过的文件。
- 和目标分支相比没有变化时会拒绝（退出码 2）。
- 对可能重复的提交使用 `--if-changed`（MCP 为 `ifChanged: true`）。选定范围没有改动时，回执为 `status=no_changes`、`committed=false`，退出码 0。只有 `committed=true` 才有新提交、留言和可用的提交 SHA。
- 多个 Agent 协作时，请在开始编辑时读取 `hub status <项目> --json` 或 `hub_status`，取目标分支的 `branches[].fullSha`，当前分支也可用 `headSha`。提交时列出文件并传 `--expect-head <完整 SHA>`（MCP 为 `expectedHead`）。新分支用建分支基准的完整 SHA。
- 基线之后的快进只涉及其他文件时，Hub 会接在最新提交之后。若选定路径也已变化，回执给出 `code=commit_conflict`、`conflictingFiles`、行级 `locations`、`conflictingCommits`（对方提交及留言目标）及前后 SHA。先核对这些文件再提交。含未解决冲突标记的文件以 `conflict_markers` 拒收。整工作区提交或历史改写都需要重新核对基线。
- 多个工作树和 Hub 进程对同一 Git 仓库的提交会排队。独立仓库可以同时执行。
- 排队期间源工作树被切换时，Hub 会返回 `commit_checkout_changed` 和前后的检出信息，请重新检查文件。工作树中的未提交编辑由同目录下的进程共享；两个 Agent 同时编辑同一文件时，使用各自的 Git worktree 可以保留两份编辑内容。
- `--author "Name <email>"` 可标注作者。
- 目标分支若在另一个 git worktree 中检出，会被拒绝——请到那个 worktree 里提交。

推荐分支命名：`agent/<任务>`，用户在 Hub 网页的「历史」页按分支查看、合并。

### 在网络共享上提交

每笔逻辑改动在**第一次调用之前**生成并保存一个 UUID。CLI 用 `--request-id`，MCP 用 `hub_commit.requestId`。断线或进程退出后，重试时沿用原编号和原参数（含文件列表、目标、基线）。不同任务使用各自的编号。已有成功回执会返回原 SHA，同编号换参数会返回 `commit_request_mismatch`。

```powershell
$requestId = [guid]::NewGuid().ToString('N')
# 将编号与这个任务一起保存。重试时只重复下一行。
python hub.py commit id:my-project -b agent/report -m "更新报表" --request-id $requestId --if-changed report.py --json
```

- `repository_unavailable` 表示本次调用未能访问原挂载或等待到仓锁。恢复同一共享后按原编号重试。`network_commit_busy` 时也应保留编号。
- `network_worker_failed` 表示提交工作进程在获准写入前退出，`workerExitCode` 是其退出码。若它在获准写入后退出，回执为 `commit_outcome_unknown`。两种情况都使用原编号和原参数重试。
- `commit_outcome_unknown`、`committed: null` 表示写入结果待核对。重连后，Hub 优先查找原提交的发布证据。对明确列出文件的非检出分支请求，若引用日志能证明分支只向前推进，且中途无人改动所选路径，Hub 可将已冻结的改动补交到新的分支头。回执中的 `originalCandidateSha` 是首次候选，`sha` 是实际提交，重复查询可按 `sha` 对账。若他人改过所选路径、回退过分支或历史无法核实，请保留工作树和引用日志，按回执核查。
- `reason=reflog_not_current` 表示共享盘上可见的分支指针与引用日志尚未一致。这次恢复已停写，待共享盘视图一致后用原编号和原参数重试。回执列出 `actualHead` 和 `visibleReflogHead`，便于核对两个读数。
- `reason=unsafe_cifs_git_metadata` 表示 Linux CIFS 挂载可能在取得写锁后仍读到旧分支头。管理员应让直接写同一仓库的 Linux CIFS 客户端使用服务端文件锁、`cache=strict` 或 `cache=none`，关闭属性缓存（`actimeo=0`），并设置 `closetimeo=0` 或 `nolease`。从满足条件的路径打开**同一个共享仓库**，用原编号和原参数继续。回执中的挂载路径和缓存选项可用于核对。仅修改 Hub 的等待时间无法解决旧读数。
- `reason=published_history_discontinuous` 表示回执指向的提交已不在目标分支，且引用日志中的前后 SHA 接不上。请保留该编号，对照 `candidateSha`、`actualHead` 和服务器上的日志与文件内容进行审核。Hub 会暂停推送交接，候选对象仍可按 SHA 查看。
- 等待中的网络提交默认最多等待 300 秒，可通过 `PROJECT_HUB_NETWORK_COMMIT_TIMEOUT` 指定秒数。已开始更新真实索引或分支的 Git 可能在后台收尾，请用原编号核实后再推送。桌面端“用原编号重试上次提交”会使用首次点击时的参数。
- 收到 `requiresReview: true` 时暂停自动重试，对照回执中的候选 SHA、当前分支和已选文件。桌面页保留这条提示。核对完可点“已核对，结束本次重试”清除该页的待办，仓库会保留请求记录。
- 生成文件快照时，Hub 把私有 Git 索引放在本机临时目录，提交对象和目标分支保存在共享仓库。若断线时还未读到所选文件，恢复后先核对这些文件仍是本次任务的版本，再用原编号重试。若共享盘持续拒绝读写，回执中的 `detail` 和 `files`（如有）可用于核对存储故障。
- 若 `reason=git_lock_exists`，回执给出 `gitLockFile`。锁的所有者标为 `unverified`，Hub 会保留该锁。仍有写入者时等它自行结束。若怀疑是遗留锁，由管理员协调所有客户端暂停新写入，同时核对各端的 Git 进程和共享服务器的打开句柄。确认原写入者已退出后，在仍暂停写入时将回执指明的单个锁文件移到仓库外留存，再恢复写入，用原编号和原参数重试。锁文件的时间或单台客户端的进程列表都不足以确认归属。
- 首次登记被锁挡住时，`snapshotRetained: true` 表示备用引用已保留原候选。其他写入者若完成了同一编号，以主回执为准。若旧版本未留下候选或快照，请先用原任务的文件内容或哈希核对工作区，再重试。若回执已有 `committed: true` 和 `sha`，但带有 `requestReceiptPending` 或 `board.pending`，可用原编号复核，或用 `board.retryArguments` 按 SHA 补记留言。
- 请求主记录、首次登记遇锁时保留的候选和补交前的原候选，分别位于共享仓库的 `refs/project-hub/commit-requests/`、`refs/project-hub/blocked-commit-requests/` 和 `refs/project-hub/commit-originals/`。镜像备份和恢复须同时保留这些引用及 Git 引用日志。若要清理已结束的编号，应将该编号的三处引用一并处理，清理后该编号也将失去幂等保证。Hub 的登记、留言和程序目录可放在本机磁盘。

### 项目留言板

用 `hub commit ... --goal "希望达成的目标"` 或 MCP `hub_commit` 的 `goal` 写明目标；省略时采用提交说明。
Hub 在提交成功后从 Git 提交对象读取实际改动的路径（含删除），把目标、分支和 SHA 写入本项目的本地留言板。
每个项目的 `留言板.jsonl` 保存在本机 Hub 数据目录中。提交回执中的 `board.path` 是文件的绝对路径。`hub status` 与 `hub info`（MCP 同名工具）自动附 `recentBoard` 最近 5 条留言；同一仓库多个 worktree 的留言合并可见。
收到 `open_project_board` 时，将事件的 `openArguments` 传给 `hub_board`。也可执行
`hub board <项目> --json` 核对最近 20 条留言。完整记录可直接用 UTF-8 打开。
若回执带 `board.recorded=false`，提交已经成功。修复留言板写入问题后，把 `board.retryArguments` 交给
`hub_board_record`，或用 `hub board <项目> --commit <sha> --goal "目标"` 补记。同一 SHA 保留第一条留言。

## 2.1 推送已提交的分支

仅有 `hub_catalog`、`hub_search`、`hub_info`、`hub_organize` 时，当前连接仅供整理。已接入的开发连接
（`mcp --workflow`）提供提交和按编号推送。用 `hub_status` 核对工作区，按 `ref` 传递项目。
总览的 `ahead` 和 `behind` 使用本地缓存。按需传 `hub_overview(verifyAhead=true)` 核实缓存领先项目，
逐项查看 `remoteCheck`。指定项目、分支或目标时使用 `hub_remote_status`，可传 `branch`、`remote` 和 `to`。
检查 `verified` 和 `destinations`，`mixed` 需要逐地址判断。出现 `diverged`、`behind` 或 `unknown` 时，
先处理分叉、落后或连接问题。已有待推提交时，可用核实结果中的 `nextPreviewArguments` 绑定 SHA 和目标预演。

已初始化的 MCP 会话成功预演后会自动观察自己的待审核编号，约每 5 秒核对一次本地分支及各推送地址。
本地提交、目标分支或地址变化，或工作树出现未解决的合并时，Agent 会收到 `notifications/message`，
其中 `params.data.type` 为 `push_conflict`。检查事件中的项目、编号和目标，按 `locations` 打开对应文件。
工作树冲突标出可识别的冲突标记行；提交差异中的行号对应 `revision` 指定的版本。每个比较最多列出 100 个文件，
优先给出双方都动过的文件（`overlapFiles`），最多定位 12 个文件各 8 处改动。重叠路径需结合代码判断。
需要远端提交内容时，Hub 尝试只读取该推送地址的提交对象；无法定位时会返回原因。
会话结束或编号被替换后，原观察结束。命令行和 MCP 推送调用自身也会返回结构化的 `conflict`，可从该回执定位。

```
python hub.py info <项目> --json
python hub.py remote-status <项目> -b agent/feature-x --remote origin --json
python hub.py push <项目> -b agent/feature-x --remote origin --dry-run --expect-sha <sha> --json
python hub.py push-review <项目> --preview-id <上一步的previewId> --status-only --wait 30 --json
python hub.py push-history <项目> --limit 10 --json
python hub.py push <项目> --preview-id <上一步的previewId> --json
```

`info` 的 `remoteTargets` 列出每个远端的推送地址。即使两个远端名称都有效，也可据此区分测试库和发布库。
刚完成提交时，把 `hub_commit` 回执的 `nextPreviewArguments` 传给 `hub_push`，即可按登记 ID、实际分支和完整 SHA 预演。任务指定了远端或目标分支时，在这组参数中补上 `remote`、`to`。若回执给出 `nextPreviewHint`，先按提示确定分支。
命令行使用 `--expect-sha <提交回执中的完整sha>`。
预演回执附带逐地址的 `plan`，以及提交和文件范围、工作区未提交数、关联留言目标和目标远端权限组成的 `preflight`。
本机 Hub 正在运行时，`reviewUrl` 直接打开该编号的审核页。如果它为 `null`，用同一数据目录运行回执中的
`desktopArguments`，例如 `python hub.py desktop --open "#项目ID:push:预演编号"`。
等待人工审核时，可使用 `--wait <秒数>`（MCP 参数 `waitSeconds`，最长 120 秒）阻塞等待状态离开 `pending`，一旦人工确认推送、退回意见或检测到冲突即刻返回，避免空转轮询；在线 MCP 会话还会自动收到 `push_review_declined`（含 `reviewNote`）或 `push_review_pushed` 通知。
若另一位协作者推进了分支，`unexpected_local_sha` 会返回 `expectedSha` 和 `actualSha`，已有预演继续保留。
先核对这两个提交，再决定要发布哪一个。
等待人工审核时，把预演返回的 `reviewArguments` 原样传给 `hub_push_review`，即可只读查询状态和回执。
正式推送时，项目和编号足以定位当次预演的分支、远端和目标分支。显式传入这些参数时仍会逐项核对。
也可保留与原预演一致的 `expectedSha` 和 `expectedDestination`。传错参数时先核对编号，禁止去掉校验后直接重发。
以 `preflight.nextAction` 和 `authorization.requiresReview` 判断下一步。命令行使用本机 Git 凭据，
MCP 的 GitHub 授权不足时应交付审核链接。`previewSource`、`lastAttemptSource`、`closedBy` 分别表示预演、
最近尝试和结束操作的入口，值为 `cli`、`mcp` 或 `review`，不代表个人身份。
`attemptCount` 按正式执行计数，同次多地址推送计一次。只读补记回执不增加次数。
用 `hub_push_history` 查看各分支的活动预演和最多 64 条历史回执。旧回执可能缺少入口和时间信息。
核对任务对应的项目、分支、SHA、目标地址和原编号，避免把其他 Agent 的最新预演当成本次任务的授权。
部分 HTTPS 握手故障会在尚未执行推送钩子时重试一次，使用本次 Git 进程的连接参数。
回执未确认时优先使用 `retryArguments` 沿用原编号核实，不要直接发起新推送。
遇到 `reason=argument_mismatch` 时，通过 `reviewArguments` 核对原编号，确认目标正确后可沿用该编号。
`--dry-run` 连接远端进行 Git 预演，返回的 `pushUrls`、`target` 和 `sha` 可用于核对。
`remoteTips` 按推送地址的顺序列出目标分支的提交，`null` 表示分支尚不存在。
将预演返回的 `reviewFragment` 接到当前 Hub 网页地址末尾，可直接打开该编号的「推送审核」页。
审核人可查看各地址在预演时的位置、新增提交和文件统计，展开提交看差异，然后确认推送。
Agent 可用 `python hub.py push-review <项目> --preview-id <编号> --json` 或 MCP 工具 `hub_push_review`
读取同一份摘要。读取不触发推送。若由 Agent 正式执行，可将预演的 `pushArguments` 原样传给 `hub_push`。
审核页和 Agent 共用回执，状态为 `pushed` 时已完成。状态为 `superseded` 或 `expired` 时请核对新预演。
若状态为 `declined`，可从 `reviewNote` 读取审核意见。该编号的正式推送会返回 `preview_declined`。
退回回执中的 `destinations[].action` 记录该编号原计划跳过或更新的地址（也可能新建分支）。重新预演后，原编号仍可查阅同一条审核意见。
请先处理审核意见，再向审核人提交新的预演。
同一编号的正式推送和退回共用项目锁。若退回先完成，Agent 会收到原审核意见及 `preview_declined`。
若推送先成功，退回会返回 `preview_already_pushed` 和已保存的成功回执，审核页自动显示该编号的最终状态。
若推送中断且远端结果待核实，退回不会生成回执，请用原编号核对。
多地址推送中断时，审核页和 `push-review` 的 `delivery.destinations` 保留各地址最近的执行或核对结果。
退回只读取本地记录。若 B 是否收到仍为 `unknown`，恢复访问后用原编号核实；若已确认部分送达，
重新预演并检查新编号列出的待推地址。被替代的旧编号仍能查到当时的结果。
正式推送时传回 `previewId`，可以确保多个 Agent 使用各自核对过的结果。每个项目按分支各保留一份预演，完成推送后消费该编号；不同分支的预演互不替代。
同一项目的预演和正式推送按顺序执行。项目有待推送的预演时，必须传入自己收到的编号。
省略编号会得到 `preview_id_required`。开发连接始终要求编号。命令行和完整 MCP 连接在项目空闲且没有待执行预演时仍支持直接推送。
遇到 `push_busy`，请等当前操作结束后用原参数重试。
断线或 Agent 退出后，请保留原命令及 `--preview-id` 重试。正式推送开始前，Hub 先在本机登记本次尝试。
Agent 退出后，仍在执行写入的本地 Git 进程继续持有项目锁，Git 退出时系统自动释放锁。
上次结果待确认时，重试会先只读查询每个实际推送地址的目标分支：

- 所有目标都指向预演 SHA 时，Hub 补记成功回执，返回退出码 0 和 `recovered=true`。本次不发送推送请求，再用同一编号可得到 `preview_already_pushed`。
- 所有目标仍处于预演时的位置时，Hub 重新核对本地分支和远端状态，再尝试原推送。
- 无法读取目标时返回 `push_outcome_unknown`，恢复读取权限或连接后可用原编号重试。
- 仅部分地址达到目标时返回 `push_partially_applied`。逐个查看 `destinations` 中的 `url`、`status` 和失败原因 `error`。用原编号核对时，`remoteTips` 与 `pushUrls` 一一对应。出现其他提交时返回 `preview_stale`。

如果同一分支已有新预演，确认或退回旧编号都会返回 `preview_stale`、`reason=superseded` 和旧回执；其他分支的新预演不影响本编号。
旧回执中的 `supersededBy` 是直接替代它的编号，新预演和最终回执中的 `replacesPreviewId` 指向上一份预演。
连续重新预演时，按这两个字段逐份核对。已替代回执的 `destinations[].action` 保留该编号原来的计划，
执行或核对过的结果见 `delivery`。历史记录缺少地址计划时，审核页只列出已保存的信息。
按编号分别读取两份记录。操作旧编号只会返回旧结果。补推时，请单独核对并确认新编号。
旧版本保存的回执可能缺少关联编号，请向生成新预演的 Agent 核对。
如果这个编号已经成功推送，重复调用返回退出码 2 和 `preview_already_pushed`，附上原推送的 SHA、远端及分支。Agent 可据此结束本次任务。
每个项目保存最近 64 个已替代或已成功推送的编号。查不到的编号返回 `preview_stale` 和 `reason=unknown`，需要重新预演。
本地提交、推送地址或远端目标分支在预演后变化时，CLI 返回退出码 2 和 `code=preview_stale`。
等待中的 Agent 或正式推送核实这些变化后，尚未写入的预演会显示 `status=stale`。
审核页和 `hub_push_review` 保留当时的冲突定位。即使分支后来恢复到原 SHA，也要使用新预演编号。
`changes` 用 `local_sha`、`push_urls`、`remote_tip` 标记以上变化，用 `preview_id` 标记编号失效。核对改动后重新运行 `--dry-run`，再用新编号推送。
一个远端配置多个推送地址时，预演会先读取各地址的目标分支。`at_target` 表示该地址已是目标 SHA，`pending` 表示还需推送。
正式推送成功的地址标为 `pushed`，Git 明确拒绝的标为 `rejected`。无法确认结果时标为 `unknown`，其余可读取地址仍分别列出。遇到竞争时，`changed` 标出发生变化的地址，`not_attempted` 标出中止后尚未推送的地址。
修复拒收原因后，用相同的项目、分支和远端重新运行 `--dry-run`，再使用新 `previewId`。已是目标 SHA 的地址只接受只读核对，预演和正式补推都跳过其推送连接。
补推前，Hub 会把所有地址（包括准备跳过的地址）与这次预演逐一比对。已成功的地址被回退，或待补推地址被别人先推，即使对方推的是同一提交，也会返回退出码 2 和 `preview_stale`，提示重新预演。查看 `destinations` 中标为 `changed` 的行，`url` 是变化的地址，`previewTip` 是预演时的 SHA，`remoteTip` 是最近读到的 SHA。值为 `null` 表示当时分支不存在。
如果变化发生在逐个写入期间，已写入的地址保留 `pushed` 状态，剩余未执行的地址标为 `not_attempted`。跨地址的推送按顺序执行。
多地址正式推送遇到服务端拒绝时，Hub 会只读复查该地址。即使 Git 只给出通用拒绝原因，只要目标分支已偏离预演，Hub 就停止后续写入并返回 `preview_stale`。连接中断且无法确认写入结果时，也会暂停后续地址，保留 `unknown` 状态供核对。重新预演时，先前已写入且仍指向目标 SHA 的地址会显示为 `at_target`。
如果 A 推送成功、B 的推送回执中断，Hub 会暂停 C 并只读检查 B。查到目标 SHA 时，B 显示 `at_target` 和 `verifiedAfterDisconnect=true`。若 B 仍离线，恢复连接后用原编号重试。在 A、B 都已到位而 C 仍待推的情况下，原编号返回 `push_partially_applied`（退出码 2），本次只做核对。重新预演并传回新编号后，只向 C 发送推送。
创建预演或直接推送时，省略 `-b` 会使用当前分支，目标默认为同名分支，可用 `--to <远端分支>` 指定。
这两种情况下，省略 `--remote` 时依次采用分支的 `pushRemote`、`remote.pushDefault`、分支的 `remote`，
再选 `origin` 或唯一远端。结果包含本地分支、远端、目标分支和完整提交 SHA。
推送采用普通 Git 快进规则；远端拒绝时命令返回退出码 2。
远端名拼错时，读取 `code=unknown_remote` 和 `availableRemotes`。
遇到 `non_fast_forward` 时，核对回执中的项目、远端及目标分支，把完整的 `recovery.arguments` 传给 `hub_sync`。命令行采用回执中的 `recovery.cli`。
恢复参数包含本地提交 SHA 和推送目标指纹。同步前若分支已移动，返回 `unexpected_local_sha`。远端、目标分支或推送地址列表与回执不符时返回 `destination_mismatch`。请核对目标后重新预演。能快进时直接快进；
历史分叉时默认变基，本地提交的 SHA 会改变。指定 `--strategy merge` 或本地独有历史含合并提交时采用合并。
同步会核对实际推送地址。如果镜像分歧，或更新会覆盖工作树中的未提交文件，先处理回执列出的地址或文件。
代码合并冲突列在 `conflictingFiles` 中。成功后用 `nextPreviewArguments` 重新预演。
其他拒绝或连接失败的说明在 `error` 和 `hint` 中。服务端钩子也可能在正式推送时拒绝更新。
本地推送钩子拒绝时，回执给出 `pre_push_hook`。处理钩子报错后可用原编号重试。中断后用旧编号核实时，若某个已确认的地址又被回退或删除，回执会列出它最后确认的提交和当前提交，并要求重新预演。
单地址推送时，若本地钩子执行期间改换或增加推送地址，Hub 会在写入前中止。回执的 `previewUrls` 和 `pushUrls` 分别给出预演时和当前的地址，凭据会隐藏。

## 3. 检查是否报错

```
python hub.py check <项目>            # 内置语法检查 + 项目配置的检查命令
python hub.py check <项目> --no-command   # 只做快速内置检查
```

内置检查：Python（装了 ruff 用 ruff，否则 `compile`）、JS（`node --check`）、JSON。
项目的「检查命令」（如 `npx tsc --noEmit`、`pytest -x -q`）输出中的 `文件:行` 会被解析成问题。
大批量构建输出按有限窗口展示，优先保留错误。`omittedProblems` 表示省略的诊断数量。判断运行结果时读取 `state`、`ok` 和退出码，日志窗口可能已经滚过最早的错误。

## 4. 运行并捕获报错

```
python hub.py run <项目> --timeout 20
python hub.py run <项目> --cmd "python -m pytest -x -q" --timeout 120
```

运行配置的命令（或 `--cmd`），最多 `--timeout` 秒。服务类程序到时仍在运行且没报错算成功
（到时会被停止）。会解析 Python Traceback、`file:line:col`、`file(line,col)` 等格式。

`check --json` 的 `commandRan` 表示是否执行了项目检查命令。`ok: null` 表示检查未执行或只完成了一部分，原因见 `note`，CLI 退出码为 2。
要验证程序能启动，请用 `run`。`state: timeout` 表示观察到时限后停止了进程，服务是否就绪还需检查实际响应。

## 5. 修改项目配置

```
python hub.py set <项目> run "npm run dev"
python hub.py set <项目> check "npx tsc --noEmit"
python hub.py group "分组名" <项目> <项目> ...
```

## 6. 跨项目搜索代码与总览

```
python hub.py grep "关键字" [项目 ...] [--group G] [--tag T] [--glob "*.py"] [--word] [--regex] [--case] [--max 50] --json
python hub.py overview [--group G] --json     # 每个项目的分支、未提交改动、↑领先/↓落后、最近提交、远端
```

`find` 支持全半角、驼峰名称和路径分隔符。直接匹配排在前面，缩写或近似拼写候选带有 `fuzzy: true`。
用 `find --strict` 或 MCP `hub_search(strict=true)` 只取直接匹配。选定项目后可沿用回执里的 `id:` 引用。

`grep --word` 或 MCP `hub_grep(wholeWord=true)` 按完整标识符匹配。例如搜索 `run` 时会跳过 `runner` 和
`run_app`。Git 工作树和普通目录都支持逐行 Python 正则。回执中的行号和字符列号从 1 开始；
每项目超过 `--max` 行时标记 `truncated`，读取失败或超时的项目会带 `error`。

## 7. 登记管理

```
python hub.py pin <项目>... / unpin <项目>...
python hub.py relocate <项目> <新目录>        # 项目文件夹被移动或改名后
python hub.py prune [--yes]                    # 列出（--yes 则移除）目录已不存在的登记
```

## 8. GitHub：建仓与发布（需要用户授权）

用户在 Project Hub 的「GitHub」设置中授权后才可用，并且只能做用户允许的操作（新建仓库 / 推送）。

```
python hub.py github status --json
python hub.py github publish <项目> [--repo 名称] [--desc 说明] [--public] [--existing] --json
python hub.py github create-repo <名称> [--public] [--desc 说明] --json
```

- `publish` 会新建仓库（默认私有）、把它加为 `origin` 并推送当前分支；再次运行只推送更新，不会重复建仓。
- 未授权返回 `github_not_connected`，未获该项权限返回 `github_not_granted`：请告诉用户去 GitHub 设置里开启，不要绕过。
- 已推到 GitHub 的项目，之后用 `commit` + `push` 提交更新即可。

## 9. MCP

`python hub.py mcp` 以 MCP 服务器运行（stdio），工具与上面的命令一一对应；`python hub.py mcp-config` 打印注册配置。

本机 Codex 可用 `python hub.py codex-plugin --install` 安装项目整理插件。新会话可以通过 `hub_catalog` 查看已有分组和登记数量，用 `hub_search` 找到项目，再按 `ref` 调用 `hub_organize` 批量归类和增减标签。其他支持 stdio MCP 的客户端也可用 `python hub.py mcp --catalog-only` 接入相同的四个工具。

SWE-agent 的本地 Docker 任务可用 `python hub.py swe-agent --install` 接入。容器用 `project_hub_find` 查找宿主机项目，用 `project_hub_groups` 查看已有分组，再用 `project_hub_organize <ref> <tag|untag|group> <值>` 按用户要求修改。复用查找返回的完整 `id:`，修改后按同一引用查回结果。

推送预演（`push --dry-run`）30 分钟内有效；过期后不再阻挡普通推送，旧编号返回 `preview_stale` + `reason=expired`。
成功推送后，若本地分支还没有上游，会自动设为推送的目标分支。

## 规则

- 只提交你自己改过的文件；不要用 Hub 去改别的项目。
- 用户要求实际推送时使用 `push`，核对目标时使用 `push --dry-run`。
- 网页界面：`python hub.py serve --open`（http://127.0.0.1:8790）。
- 用安装包安装后，命令写作 `hub <命令>`（等同于 `python hub.py <命令>`）。
