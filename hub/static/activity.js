"use strict";
// Render only local evidence on navigation. Live tag checks always need a separate click.
const commitActivity = (() => {
  let catalogRequest = 0;
  const stamp = (row) => new Date(row.recordedAt * 1000).toLocaleString();
  const link = (row) => "#" + encodeURIComponent(row.project) + ":history:activity:" + row.sha;
  const source = (row) => row.source === "hub" ? "Hub 提交" : "Git 提交";
  const label = (receipt) => reviewStatusMeta[receipt.status]?.[0] || receipt.status;
  const place = (row) => row.branchLogs[0] || row.headLogs[0] || "";
  const tagLabels = {synced: "标签一致", missing_tag: "远端没有此标签", tag_changed: "标签已变化", unknown: "无法核实"};

  async function catalog() {
    const dialog = $("#activity-dialog"), list = $("#activity-list"), summary = $("#activity-summary");
    const request = ++catalogRequest;
    list.replaceChildren();
    summary.textContent = "正在合并本地工作树的提交记录…";
    dialog.showModal();
    let data;
    try { data = await api("activity?limit=40"); }
    catch (error) {
      if (request === catalogRequest && dialog.open) summary.textContent = error.message;
      return;
    }
    if (request !== catalogRequest || !dialog.open) return;
    const names = new Map(S.reg.projects.map((p) => [p.id, p.name]));
    const skipped = data.skipped.length ? ` · 跳过 ${data.skipped.length} 个登记项` : "";
    summary.textContent = `${data.repositoryCount} 个本地仓库 · ${data.commits.length} 笔提交${skipped} · 未联网核实`;
    if (data.skipped.length || data.warnings.length) {
      const reasons = {network: "网络目录", missing: "目录缺失", not_git: "非 Git 仓库", unavailable: "暂时不可用", timeout: "读取超时"};
      const details = h("details", {className: "trail-coverage"}, "<summary>查看范围和未读取的项目</summary>");
      for (const text of [...data.warnings, ...data.skipped.map((p) => (names.get(p.project) || p.project) + " · " + (reasons[p.reason] || p.reason))]) {
        details.append(h("div", {textContent: text}));
      }
      list.append(details);
    }
    if (!data.commits.length) list.append(h("p", {textContent: "本地引用日志中没有找到提交。"}));
    for (const row of data.commits) {
      const note = row.tags[0]?.name || place(row);
      const entry = h("button", {type: "button", className: "trail-item", title: stamp(row)},
        avatar({id: row.project, name: names.get(row.project) || row.project}) +
        `<span class="trail-main"><span class="trail-caption">${esc(names.get(row.project) || row.project)} · <code class="sha">${esc(row.short)}</code> · ${esc(source(row))}</span>` +
        `<strong>${esc(row.subject || "无标题提交")}</strong><span class="trail-caption">${esc(note)}${row.receipts.length ? " · " + esc(label(row.receipts[0])) : ""}</span></span>` +
        `<time>${esc(relTime(row.recordedAt))}</time>`);
      entry.dataset.sha = row.sha;
      entry.onclick = guard(async () => {
        dialog.close();
        if (location.hash === link(row)) await openFromHash();
        else location.hash = link(row);
      });
      list.append(entry);
    }
    list.scrollTop = 0;
  }

  function tagCheck(row, tag, remotes) {
    const box = h("section", {className: "trail-tag"});
    const header = h("div", {className: "trail-check"},
      `<span class="ref-chip">本地标签</span><code>${esc(tag.name)}</code>`);
    const feedback = h("div", {className: "trail-result"});
    feedback.setAttribute("role", "status");
    const button = h("button", {type: "button", className: "ghost small", textContent: "核实远端"});
    let select;
    if (remotes.length > 1) {
      select = h("select");
      select.setAttribute("aria-label", "选择核实标签的远端");
      select.add(new Option("选择远端", ""));
      for (const remote of remotes) select.add(new Option(remote, remote));
      select.onchange = () => {
        button.disabled = !select.value;
        feedback.replaceChildren();
      };
      header.append(select);
    }
    button.disabled = remotes.length !== 1;
    if (!remotes.length) feedback.textContent = "此项目未配置 Git 远端";
    header.append(button);
    box.append(header);
    if (tag.object !== row.sha) {
      box.append(h("div", {className: "trail-caption", textContent: "本地附注标签对象 " + tag.object}));
    }
    box.append(feedback);
    button.onclick = async () => {
      const remote = select?.value || remotes[0];
      button.disabled = true;
      if (select) select.disabled = true;
      feedback.textContent = "正在核实 " + remote + " 的实际推送地址…";
      try {
        const body = {...tag.checkArguments, remote};
        const check = await api(`projects/${encodeURIComponent(row.project)}/remote-status`, body);
        if (!box.isConnected) return;
        if (check.project !== row.project || check.remote !== remote || check.tag !== tag.name ||
            check.tagObject !== tag.object || check.sha !== row.sha) throw new Error("标签已变化，请刷新轨迹后重试。");
        feedback.textContent = remote + " · " + new Date(check.checkedAt * 1000).toLocaleString();
        for (const item of check.destinations) {
          const status = tagLabels[item.status] || "无法核实";
          const line = h("div", {className: "trail-address"},
            `<b class="${item.status === "synced" ? "ok" : "warn"}">${esc(status)}</b> <code>${esc(item.url)}</code>` +
            (item.remoteTip ? `<code title="远端标签对象">${esc(item.remoteTip)}</code>` : "") +
            (item.error ? `<span>${esc(item.error)}</span>` : ""));
          feedback.append(line);
        }
      } catch (error) { feedback.textContent = error.message; }
      finally {
        button.disabled = false;
        if (select) select.disabled = false;
      }
    };
    return box;
  }

  function detail(row, remotes) {
    const panel = $("#hist-detail");
    const meta = h("div", {className: "commit-meta trail-detail"},
      `<div class="trail-caption">${esc(source(row))} · ${esc(row.author)} · ${esc(stamp(row))}</div>` +
      `<h4>${esc(row.subject || "无标题提交")}</h4><code class="sha">${esc(row.sha)}</code>`);
    const facts = h("dl", {className: "trail-facts"});
    const fact = (caption, text) => {
      if (text) facts.append(h("dt", {textContent: caption}), h("dd", {textContent: text}));
    };
    if (row.atCheckoutHead === false) {
      fact("登记目录", "当前检出 " + row.checkoutSha.slice(0, 12) + "，与这笔提交不同");
    } else if (row.atCheckoutHead) fact("登记目录", "当前正使用这笔提交");
    fact("提交分支", row.branchLogs.join("、"));
    fact("工作树记录", row.headLogs.join("、"));
    for (const checkout of row.worktrees || []) fact("工作树目录", checkout.path);
    fact("分支当前指向", row.branches.join("、"));
    fact("推送记录", row.pushedTrackingRefs.join("、"));
    for (const note of row.notes) fact("协作留言", `${note.project} · ${note.fileCount} 个文件 · ${note.goal}`);
    meta.append(facts);
    if (row.receipts.length) {
      const receipts = h("div", {className: "trail-receipts"});
      for (const r of row.receipts) {
        receipts.append(h("div", {}, previewLink(r.project, r.previewId, label(r) + " · " + r.previewId.slice(0, 12)) +
          ` ${esc(r.remote)}/${esc(r.target)} · ${esc(r.project)}`));
      }
      meta.append(receipts);
    }
    const hint = !row.branchLogs.length && row.headLogs.length
      ? "这笔提交只见于工作树 HEAD 记录。标签一致也不能证明已合入当前分支。"
      : "以上为本地记录，远端当前状态需单独核实。";
    meta.append(h("p", {className: "hint", textContent: hint}));
    for (const tag of row.tags) meta.append(tagCheck(row, tag, remotes));
    const show = h("button", {type: "button", className: "ghost small trail-diff", textContent: "查看这笔提交的改动"});
    const patch = h("div");
    const actions = h("div", {className: "trail-actions"});
    actions.append(show);
    if (row.boardRecordArguments) {
      const add = h("button", {type: "button", className: "ghost small", textContent: "补记留言"});
      add.onclick = guard(async () => {
        const fields = await dialog("补记提交目标",
          `<p class="hint">${esc(row.project)} · ${esc(row.short)} · 仅写入本机留言板</p>` +
          `<label class="field">改动目标<textarea name="goal" required rows="3">${esc(row.subject)}</textarea></label>`, "保存留言");
        if (!fields || !meta.isConnected || S.pid !== row.project || S.tab !== "history") return;
        const goal = $("textarea", fields).value.trim();
        if (!goal) return toast("请填写改动目标", true);
        add.disabled = true;
        try {
          await api(`projects/${encodeURIComponent(row.project)}/board-record`, {sha: row.sha, goal});
          if (!meta.isConnected || S.pid !== row.project) return;
          toast("已核实这笔提交的留言");
          refreshBoardSummary(row.project);
          await loadHistory(row.sha, 0, null, true);
        } finally { add.disabled = false; }
      });
      actions.append(add);
    }
    meta.append(actions);
    panel.replaceChildren(meta, patch);
    panel.scrollTop = 0;
    show.onclick = guard(async () => {
      show.disabled = true;
      try {
        const data = await api(`projects/${encodeURIComponent(row.project)}/commit?` + qs({sha: row.sha, fileLimit: 0}));
        if (!patch.isConnected || data.sha !== row.sha) return;
        show.hidden = true;
        patch.innerHTML = `<div class="commit-nums">${data.fileCount} 个文件 <span class="plus">+${data.added}</span> <span class="minus">−${data.deleted}</span></div>` + renderDiff(data.diff, data.truncated);
      } finally { show.disabled = false; }
    });
  }

  async function project(pid, request, focusSha) {
    const list = $("#hist-list"), panel = $("#hist-detail");
    const current = () => request === historyRequest && S.pid === pid && historyActivity;
    list.textContent = "正在读取提交轨迹…";
    let data;
    try { data = await api(`projects/${encodeURIComponent(pid)}/activity?limit=100`); }
    catch (error) {
      if (current()) list.textContent = error.message;
      return;
    }
    if (!current()) return;
    list.replaceChildren();
    const warnings = [...data.warnings];
    if (data.hasMore) warnings.push("仅显示最近 100 笔提交。");
    if (warnings.length) list.append(h("div", {className: "hint trail-coverage", textContent: warnings.join(" ")}));
    let selected;
    for (const row of data.commits) {
      const ref = row.tags[0]?.name || place(row);
      const button = h("button", {type: "button", className: "row commit-row trail-entry", title: stamp(row)},
        `<span>${esc(row.subject || "无标题提交")}</span><span class="sub"><code class="sha">${esc(row.short)}</code> · ${source(row)} · ${esc(relTime(row.recordedAt))}</span>` +
        (ref ? `<span class="refs"><span class="ref-chip">${esc(ref)}</span></span>` : ""));
      button.dataset.sha = row.sha;
      button.onclick = () => {
        if (!current() || !button.isConnected) return;
        $$(".trail-entry", list).forEach((b) => b.classList.toggle("sel", b === button));
        detail(row, data.remotes);
        if (S.tab === "history") history.replaceState(null, "", link(row));
      };
      list.append(button);
      if (focusSha ? focusSha === row.sha : !selected) selected = button;
    }
    if (!selected) {
      panel.textContent = focusSha ? "这笔提交已不在最近轨迹中，请刷新或从分支历史核对。" : "没有找到可识别的本地提交。";
      return;
    }
    selected.click();
    selected.scrollIntoView({block: "nearest"});
  }

  return {catalog, project};
})();
