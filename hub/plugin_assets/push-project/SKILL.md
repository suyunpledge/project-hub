---
name: push-project
description: 用户要提交、推送、核实远端、处理推送中断或跟踪审核结果时，使用本机 Project Hub 管理已登记仓库的 Git 操作。
---

查提交轨迹时，用 `hub_activity` 传项目引用或单独传 `allProjects: true`。按完整 SHA 核对工作树、分支和预演编号。不要凭本地日志推断操作者或远端状态。核实发布标签时将 `tags[].checkArguments` 交给 `hub_remote_status`，多个远端须指定名称。检查每个地址和 `matches`，不要把标签当作分支推送。

1. 用 `hub_search` 核对项目路径，后续传原样的 `ref`。用 `hub_status` 核对分支、改动及留言。仅查状态时用 `hub_remote_status`，同时核对每个推送地址。遇到分叉、落后或无法核实时说明具体地址和原因，先解决问题。
2. 用户要求提交时，向 `hub_commit` 传目标分支、`files`、`message`、`goal`、已知的 `expectedHead` 和唯一 `requestId`。同一笔提交重试沿用原请求和编号。核对留言板回执。已有提交只需推送时跳过提交。
3. 用户要求推送时，按提交回执的 `nextPreviewArguments` 调用 `hub_push`，或指定 `dryRun=true`、分支、远端、目标和完整 `expectedSha`。核对提交范围和全部地址。
4. 按 `preflight.nextAction` 行动。`noop` 表示已同步。`request_human_review` 时交付 `reviewUrl` 或 `desktopArguments`，用 `hub_push_review` 和 `reviewArguments` 查询。只有用户要求直接推送且权限允许时才把 `pushArguments` 原样传给 `hub_push`。
5. 遇到不确定的结果先按原编号查回执，有 `retryArguments` 时沿用它核对。逐地址报告已收到、失败和未执行项。出现冲突先报告位置，遵循退回意见，目标变化或部分完成需要重新预演时只按新计划执行。不要切换到其他入口绕过授权或强推。
