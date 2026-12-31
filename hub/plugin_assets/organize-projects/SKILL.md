---
name: organize-projects
description: 查找本机已登记的代码项目、盘点仓库，或按用途整理已有项目的分组和标签。适用于“我的 Python 项目在哪”“帮我把几个仓库归类”等请求。Find and organize local repositories in Project Hub.
---

使用 Project Hub 的本机登记库。盘点从 `hub_catalog` 获取已有分组和项目数。查具体项目时直接调用 `hub_search`，可传 `query`、`kind`、`group` 或 `tags`。查未分组项目用 `group="default"`。结合路径、标签或 `hub_info` 的 README 判断用途。

产品名和目录名不同的项目可能通过 README 标题或包名命中。核对 `matchedName`、`matchSource` 和路径。需要查看最近提交时，可调用 `hub_info` 并传 `includeActivity: true`，核对 `recentActivity` 的本地记录。核实远端及提交推送需要开发连接。

写入时传搜索结果中的 `ref`（`id:…`）。同名或近似命中时先根据用户给出的线索区分，仍有歧义就列出候选的路径。用户要分类建议时给出分组方案；要求执行整理时，可将同组项目的引用合并为一次 `hub_organize` 调用，按需传 `group`、`addTags`、`removeTags`。用 `hub_search` 复核实际分组和标签，并向用户报告改动范围。
