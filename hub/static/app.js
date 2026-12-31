"use strict";
// Project Hub front end — vanilla JS, no build step.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const h = (tag, attrs = {}, html = "") => { const e = document.createElement(tag); Object.assign(e, attrs); if (html) e.innerHTML = html; return e; };

async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json", "X-Hub": "1" }, body: JSON.stringify(body) };
  const r = await fetch("/api/" + path, opt);
  const data = await r.json();
  if (!r.ok) {
    const error = new Error(data.error || r.statusText);
    if (r.status === 409) error.receipt = data;
    throw error;
  }
  return data;
}
const qs = (o) => Object.entries(o).filter(([, v]) => v !== undefined && v !== null && v !== "").map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join("&");

function toast(msg, err = false) {
  const d = h("div", { className: err ? "err" : "", textContent: msg });
  $("#toast").append(d);
  setTimeout(() => d.remove(), err ? 6000 : 3000);
}
const guard = (fn) => async (...a) => { try { return await fn(...a); } catch (e) { toast(e.message, true); } };

const SEL = new Set();  // sidebar multi-selection (project ids)
let lastSelected = null;
const S = {
  reg: { groups: [], projects: [] }, cfg: {}, pid: null, proj: null, tab: "source",
  files: [], fileRef: "", openFile: null, openLine: null, editing: false, collapsed: new Set(JSON.parse(localStorage.hubCollapsed || "[]")),
  expanded: {}, selectedChanges: null, activity: null, problems: [], chgSel: null,
};

/* ------------------------------------------------------------ visual helpers */

const ico = (name, cls = "") => `<svg class="ico ${cls}"><use href="#i-${name}"/></svg>`;
const hue = (s) => { let x = 0; for (const c of String(s)) x = (x * 31 + c.codePointAt(0)) >>> 0; return x % 360; };
const initial = (name) => { const m = String(name).match(/[\p{L}\p{N}]/u); return m ? m[0].toUpperCase() : "?"; };
const avatar = (p, big = false) => `<span class="avatar${big ? " big" : ""}" style="--h:${hue(p.id)}">${esc(initial(p.name))}</span>`;
const tagChip = (t, small = false) => `<span class="tag${small ? " sm" : ""}" data-tag="${esc(t)}" style="--h:${hue(t)}" title="筛选标签 ${esc(t)}">${esc(t)}</span>`;
const groupOf = (gid) => S.reg.groups.find((g) => g.id === gid) || { name: gid, color: "#64748b" };
const KIND_COLORS = { python: "#facc15", node: "#4ade80", web: "#fb923c", git: "#f87171", gradle: "#2dd4bf", rust: "#f97316", go: "#22d3ee" };
const kindChip = (k) => `<span class="kind" style="--kc:${KIND_COLORS[k] || "#94a3b8"}">${esc(k)}</span>`;
// file-type badge: [label, colour]
const FILE_TYPES = {
  py: ["PY", "#facc15"], pyw: ["PY", "#facc15"], js: ["JS", "#fde047"], mjs: ["JS", "#fde047"], cjs: ["JS", "#fde047"],
  ts: ["TS", "#60a5fa"], tsx: ["TX", "#38bdf8"], jsx: ["JX", "#38bdf8"], json: ["{}", "#a3e635"], html: ["<>", "#fb923c"],
  htm: ["<>", "#fb923c"], css: ["#", "#818cf8"], scss: ["#", "#f472b6"], md: ["M↓", "#cbd5e1"], txt: ["TX", "#94a3b8"],
  kt: ["KT", "#a78bfa"], kts: ["KT", "#a78bfa"], java: ["JV", "#f87171"], gradle: ["GR", "#2dd4bf"], xml: ["<>", "#fdba74"],
  rs: ["RS", "#fb923c"], go: ["GO", "#22d3ee"], c: ["C", "#93c5fd"], h: ["H", "#93c5fd"], cpp: ["C+", "#60a5fa"],
  cs: ["C#", "#a78bfa"], sh: ["$", "#4ade80"], bat: ["$", "#4ade80"], cmd: ["$", "#4ade80"], ps1: ["PS", "#60a5fa"],
  toml: ["TM", "#d6d3d1"], yml: ["YM", "#f9a8d4"], yaml: ["YM", "#f9a8d4"], ini: ["IN", "#d6d3d1"], svg: ["SV", "#fbbf24"],
  png: ["IM", "#c084fc"], jpg: ["IM", "#c084fc"], jpeg: ["IM", "#c084fc"], gif: ["IM", "#c084fc"], ico: ["IM", "#c084fc"],
  lock: ["LK", "#78716c"], gitignore: ["GI", "#f87171"],
};
const fileIcon = (name) => {
  const ext = name.includes(".") ? name.split(".").pop().toLowerCase() : "";
  const [label, color] = FILE_TYPES[ext] || [ext.slice(0, 2).toUpperCase() || "··", "#64748b"];
  return `<span class="ficon" style="--fc:${color}">${esc(label)}</span>`;
};

const PLACEHOLDER = `<div class="placeholder"><div>${ico("code")}<div>选择文件即可预览源码</div><div class="hint">可切换查看工作区或任一分支的版本</div></div></div>`;

/* ------------------------------------------------------------ sidebar */

const dismissedPushPreviews = new Set();
let registryRequest = 0, appliedRegistry = 0;
let sidebarTimer, sidebarVersion = 0, sidebarMatches = new Map(), sidebarTag = null, sidebarNotice = "";
const matchedLabel = (p, match) => match?.matchedName ? `${match.matchedName} · ${p.name}` : p.name;
async function loadRegistry(showHome = true) {
  const request = ++registryRequest;
  const reg = await api("registry");
  if (request < appliedRegistry) return;
  appliedRegistry = request;
  if (JSON.stringify(S.reg) !== JSON.stringify(reg)) {
    S.reg = reg;
    homeLoadedAt = 0;
    if ($("#search").value.trim()) filterSidebar(sidebarTag);
    else renderSidebar();
    if (S.proj) {
      renderProjectGroup();
      updateProjectPushBadge();
    }
  }
  renderPushBanner();
  if (showHome) showLanding();
}

function updateProjectPushBadge() {
  const badge = $("#cnt-push");
  if (!badge) return;
  const pending = S.reg.projects.find((x) => x.id === S.pid)?.pendingPush;
  if (!pending) {
    badge.textContent = "";
    badge.className = "";
    return;
  }
  badge.textContent = pending.status === "stale" ? "冲突" : pending.status === "reconcile" ? "待核实" : "待审";
  badge.className = pending.status === "stale" ? "err" : pending.status === "reconcile" ? "warn-pill" : "push-pill";
}

function renderPushBanner() {
  const box = $("#agent-push-banner");
  if (!box) return;
  const pendingProjects = S.reg.projects.filter((p) => {
    const pp = p.pendingPush;
    if (!pp || dismissedPushPreviews.has(pp.previewId)) return false;
    if (S.pid === p.id && S.tab === "push" && reviewToken === pp.previewId) return false;
    return true;
  });
  if (!pendingProjects.length) {
    if (box.hidden) return;
    box.hidden = true;
    delete box.dataset.preview;
    box.replaceChildren();
    return;
  }
  const first = pendingProjects[0];
  const pp = first.pendingPush;
  const signature = JSON.stringify([first.id, first.name, pp.previewId, pp.status, pp.branch, pp.remote, pp.target, pp.sha, pendingProjects.length]);
  if (box.dataset.preview === signature) return;
  box.dataset.preview = signature;
  const badgeLabel = pp.status === "stale" ? ico("alert", "sm") + "推送预演冲突" :
    pp.status === "reconcile" ? ico("history", "sm") + "推送结果待核实" : ico("bot", "sm") + "Agent 请求推送审核";
  const more = pendingProjects.length > 1 ? ` <span class="muted small">（另有 ${pendingProjects.length - 1} 个项目待审）</span>` : "";
  box.hidden = false;
  box.innerHTML = `<span class="apb-badge">${badgeLabel}</span>` +
    `<div class="apb-text"><b>${esc(first.name)}</b> · <code>${esc(pp.branch)} → ${esc(pp.remote)}/${esc(pp.target)}</code> · <span class="sha">${esc(pp.sha.slice(0, 8))}</span>${more}</div>` +
    `<button type="button" class="small primary" data-apb-open>立即审核</button>` +
    `<button type="button" class="ghost small icon-only sm-icon" data-apb-dismiss title="忽略此条通知">${ico("x", "sm")}</button>`;
  box.querySelector("[data-apb-open]").onclick = guard(async () => {
    const hash = `#${encodeURIComponent(first.id)}:push:${pp.previewId}`;
    if (location.hash === hash) await openFromHash();
    else location.hash = hash;
  });
  box.querySelector("[data-apb-dismiss]").onclick = () => {
    dismissedPushPreviews.add(pp.previewId);
    renderPushBanner();
  };
}

function filterSidebar(tag = null) {
  const q = $("#search").value.trim();
  const version = ++sidebarVersion;
  clearTimeout(sidebarTimer);
  sidebarTag = tag;
  sidebarMatches.clear();
  sidebarNotice = q ? "正在筛选…" : "";
  renderSidebar();
  if (!q) return;
  sidebarTimer = setTimeout(async () => {
    try {
      const hits = await api("search?" + qs({q: tag ? "" : q, tag, view: "matches"}));
      if (version !== sidebarVersion) return;
      sidebarMatches = new Map(hits.map((hit) => [hit.id, hit]));
      sidebarNotice = "没有匹配的项目";
    } catch (error) {
      if (version !== sidebarVersion) return;
      sidebarNotice = error.message;
    }
    renderSidebar();
  }, 100);
}

function renderSidebar() {
  if (S.pid) $("#btn-home").removeAttribute("aria-current");
  else $("#btn-home").setAttribute("aria-current", "page");
  const q = $("#search").value.trim();
  const nav = $("#groups");
  const projects = new Map(S.reg.projects.map((p) => [p.id, p]));
  const matching = q ? [...sidebarMatches.keys()].map((id) => projects.get(id)).filter(Boolean) : S.reg.projects;
  const byGroup = new Map();
  for (const p of matching) {
    if (!byGroup.has(p.group)) byGroup.set(p.group, []);
    byGroup.get(p.group).push(p);
  }
  const fragment = document.createDocumentFragment();
  for (const g of S.reg.groups) {
    const ps = byGroup.get(g.id) || [];
    if (q && !ps.length) continue;  // while searching, only groups with hits
    if (g.id === "default" && !ps.length) continue;
    const el = h("div", { className: "group" + (S.collapsed.has(g.id) && !q ? " collapsed" : "") });
    el.style.setProperty("--gc", g.color);
    const head = h("div", { className: "group-head" });
    const toggle = h("button", { className: "group-toggle", title: g.description || g.name },
      `<svg class="ico chev"><use href="#i-chev"/></svg><span class="dot"></span><span class="group-name">${esc(g.name)}</span><span class="count">${ps.length}</span>`);
    head.append(toggle);
    if (g.id !== "default") {
      const settings = h("button", { className: "gmenu", title: `分组设置 · ${g.name}`, textContent: "⋯" });
      settings.setAttribute("aria-label", settings.title);
      settings.onclick = () => editGroup(g);
      head.append(settings);
    }
    toggle.setAttribute("aria-expanded", String(!el.classList.contains("collapsed")));
    toggle.onclick = () => {
      const collapsed = el.classList.toggle("collapsed");
      toggle.setAttribute("aria-expanded", String(!collapsed));
      if (q) return;
      collapsed ? S.collapsed.add(g.id) : S.collapsed.delete(g.id);
      localStorage.hubCollapsed = JSON.stringify([...S.collapsed]);
    };
    // drop target: drag a project into a group
    el.ondragover = (ev) => { ev.preventDefault(); el.classList.add("drop"); };
    el.ondragleave = () => el.classList.remove("drop");
    el.ondrop = guard(async (ev) => {
      ev.preventDefault(); el.classList.remove("drop");
      const pid = ev.dataTransfer.getData("text/plain");
      const project = S.reg.projects.find((p) => p.id === pid);
      if (!project || project.group === g.id) return;
      try {
        await api(`projects/${pid}/update`, { groupId: g.id });
        S.collapsed.delete(g.id);
        localStorage.hubCollapsed = JSON.stringify([...S.collapsed]);
        toast(`已将「${project.name}」移至「${g.name}」`);
      } finally { await loadRegistry(); }
    });
    const list = h("div", { className: "projects" });
    if (!q) ps.sort((x, y) => (y.pinned ? 1 : 0) - (x.pinned ? 1 : 0));
    for (const p of ps) {
      const it = h("button", { type: "button", className: "proj-item" + (p.id === S.pid ? " active" : "") +
        (SEL.has(p.id) ? " selected" : ""), draggable: true, title: p.path + "\nCtrl/Shift+点击可多选" },
        `${avatar(p)}<span class="nm-wrap"><span class="nm">${p.pinned ? '<svg class="ico pin-mark"><use href="#i-star"/></svg>' : ""}${esc(matchedLabel(p, sidebarMatches.get(p.id)))}</span>` +
        ((p.tags || []).length ? `<span class="tags">${p.tags.slice(0, 2).map((t) => tagChip(t, true)).join("")}` +
          (p.tags.length > 2 ? `<span class="more">+${p.tags.length - 2}</span>` : "") + "</span>" : "") +
        `</span><span class="st">` +
        (p.pendingPush ? `<i class="badge-dot ${p.pendingPush.status === "pending" ? "push" : "push-warn"}" title="${p.pendingPush.status === "stale" ? "推送预演有冲突" : "有待审核的 Agent 推送"}"></i>` : "") +
        (p.running ? `<i class="badge-dot run" title="运行中"></i>` : "") +
        (p.watching ? `<i class="badge-dot watch" title="实时检查中"></i>` : "") +
        (!p.exists ? `<i class="badge-dot missing" title="目录不存在"></i>` : "") + "</span>");
      it.dataset.id = p.id;
      it.onclick = guard((ev) => {
        if (ev.ctrlKey || ev.metaKey || ev.shiftKey) { toggleSelect(p.id, ev.shiftKey); return; }
        if (SEL.size) clearSelection();
        return selectProject(p.id);
      });
      it.ondragstart = (ev) => ev.dataTransfer.setData("text/plain", p.id);
      list.append(it);
    }
    el.append(head, list);
    fragment.append(el);
  }
  const ps = S.reg.projects;
  if (q && !fragment.childElementCount) fragment.append(h("div", { className: "note muted", textContent: sidebarNotice }));
  nav.replaceChildren(fragment);
  const nGroups = S.reg.groups.filter((g) => g.id !== "default").length;
  $("#side-stats").innerHTML = `<span><b>${ps.length}</b>项目</span><span><b>${nGroups}</b>分组</span>` +
    `<span><b style="color:var(--ok)">${ps.filter((p) => p.running).length}</b>运行中</span>`;
}

/* ------------------------------------------------------------ project */

function canLeaveFile() {
  if (S.saving) return false;
  return !S.editing || $("#editor").value === S.editStart ||
    confirm(`「${S.openFile}」有未保存的修改，放弃修改并继续？`);
}

function resetViewer() {
  S.openFile = null; S.fileContent = null; S.editing = false;
  S.sourcePages = null; S.codePage = null;
  $("#editor").hidden = true; $("#viewer").hidden = false;
  $("#viewer").innerHTML = PLACEHOLDER; $("#file-name").textContent = $("#file-name").title = ""; $("#file-icon").innerHTML = "";
  ["#btn-edit", "#btn-save", "#btn-file-code", "#btn-file-preview"].forEach((x) => ($(x).hidden = true));
}

async function selectProject(pid, keepTab = false) {
  setDrawer(false);
  if (pid === S.pid && S.proj) return;
  if (!canLeaveFile()) return;
  S.pid = pid;
  showCommitRetry(pid);
  changeOffset = 0;
  historyPage = null;
  historyRequest++;
  showHistoryMode(false);
  $("#hist-pages").hidden = true;
  if (!keepTab) location.hash = pid;
  S.openFile = null; S.fileRef = ""; S.expanded = Object.create(null); S.chgSel = null; S.selectedChanges = null;
  resetViewer();
  S.proj = null; S.files = []; S.filePage = null; $("#file-pages").hidden = true; S.problems = []; S.boardBySha = new Map();
  S.boardEntries = []; S.boardPath = ""; S.boardError = "";
  $("#board-copy-path").hidden = true;
  $("#board-body").textContent = "正在读取留言板…";
  $("#review-history").replaceChildren();
  resetActivity(); $("#tree").replaceChildren();
  $("#cm-branch").value = ""; $("#cm-msg").value = ""; if ($("#cm-goal")) $("#cm-goal").value = ""; $("#src-filter").value = "";
  $("#hist-detail").replaceChildren();
  if ($("#cnt-push")) { $("#cnt-push").textContent = ""; $("#cnt-push").className = ""; }
  if ($("#cnt-board")) $("#cnt-board").textContent = "";
  $("#empty").hidden = true; $("#home").hidden = true; $("#project").hidden = true;
  const loading = $("#opening-project");
  loading.textContent = `正在打开 ${S.reg.projects.find((p) => p.id === pid)?.name || pid}…`;
  loading.hidden = false;
  renderSidebar();
  try { await refreshProject(); }
  catch (e) {
    if (S.pid !== pid) return;
    S.pid = null; location.hash = ""; showLanding(true); renderSidebar();
    throw e;
  }
  if (S.pid !== pid) return;
  loading.hidden = true;
  $("#project").hidden = false;
  $("#project").scrollTop = 0;
  refreshBoardSummary(pid);
  if (!keepTab && !["run", "problems"].includes(S.tab)) switchTab("source");
  pollRun(); pollProblems();
  // For a deep link, openFromHash starts the requested view before reading the tree.
  if (!keepTab) await loadFiles();
}

function renderProjectGroup() {
  const registered = S.reg.projects.find((p) => p.id === S.pid);
  if (registered) S.proj.group = registered.group;
  const group = groupOf(S.proj.group);
  $("#p-group").textContent = group.name;
  $("#p-group").style.setProperty("--gc", group.color);
}

let projectRequest = 0, appliedProject = 0;
async function refreshProject() {
  const pid = S.pid;
  const request = ++projectRequest;
  const p = await api(`projects/${pid}`);
  if (pid !== S.pid || request < appliedProject) return;
  appliedProject = request;
  const histRef = S.proj?.id === pid && S.tab === "history" ? $("#hist-ref").value : null;
  S.proj = p;
  $("#p-name").textContent = p.name;
  $("#p-path").textContent = p.path;
  $("#p-avatar").outerHTML = avatar(p, true).replace('class="avatar big"', 'class="avatar big" id="p-avatar"');
  renderProjectGroup();
  $("#p-kinds").innerHTML = p.detect.kinds.filter((k) => k !== "git").map(kindChip).join("");
  const reg = S.reg.projects.find((x) => x.id === p.id) || p;
  $("#p-tags").innerHTML = (reg.tags || p.tags || []).map((t) => tagChip(t)).join("");
  $("#p-desc").textContent = reg.description || p.description || "";
  $("#p-desc").hidden = !$("#p-desc").textContent;
  $("#btn-preview").hidden = !p.preview;
  const gi = p.gitInfo;
  renderStats();
  $("#cnt-changes").textContent = gi.git && gi.changes.length ? gi.changes.length : "";
  const refs = gi.git ? gi.branches.map((b) => b.name) : [];
  $("#src-ref").innerHTML = `<option value="">工作区</option>` + (gi.branches || [])
    .map((b) => `<option value="${esc(b.revision || b.name)}">⑂ ${esc(b.name)}</option>`).join("");
  selectRevision($("#src-ref"), S.fileRef);
  $("#hist-ref").innerHTML = (gi.branch === "(detached)" ? `<option value="HEAD">当前提交 · ${esc(gi.head)}</option>` : "") +
    refs.map((r) => `<option ${r === gi.branch ? "selected" : ""}>${esc(r)}</option>`).join("");
  if (histRef) selectRevision($("#hist-ref"), histRef);
  $("#branch-list").innerHTML = refs.map((r) => `<option value="${esc(r)}">`).join("");
  if (!$("#run-cmd").dataset.touched || $("#run-cmd").dataset.pid !== S.pid) { $("#run-cmd").value = p.run || ""; $("#run-cmd").dataset.pid = S.pid; delete $("#run-cmd").dataset.touched; }
  $("#run-suggestions").innerHTML = p.detect.run ? `<option value="${esc(p.detect.run)}"></option>` : "";
  $("#run-cmd").placeholder = p.detect.run ? `建议：${p.detect.run}` : "填写项目的启动命令，可包含编译步骤";
  if (S.tab === "changes") renderChanges();
}

// four summary cards under the project title
function renderStats() {
  const p = S.proj, gi = p.gitInfo;
  const card = (c, icon, lab, val, sub = "") =>
    `<div class="stat" style="--c:${c}">${ico(icon)}<div><div class="lab">${lab}</div><div class="val">${val}</div>${sub ? `<div class="sub">${sub}</div>` : ""}</div></div>`;
  const errs = S.problems.filter((x) => x.severity === "error").length;
  const warns = S.problems.length - errs;
  const live = S.reg.projects.find((x) => x.id === S.pid);
  let html;
  if (gi.git) {
    const current = gi.branches.find((b) => b.name === gi.branch);
    const special = !current ? `<option selected disabled value="${esc(gi.branch)}">${gi.detached ? "分离的 HEAD" : esc(gi.branch)}</option>` : "";
    const opts = special + gi.branches.map((b) => `<option ${b.name === gi.branch ? "selected" : ""}>${esc(b.name)}</option>`).join("");
    const last = gi.detachedCommit || current;
    // size to the longest branch name (bold text measures short in auto-width selects)
    const longest = gi.branches.reduce((length, b) => Math.max(length, b.name.length), gi.branch.length);
    html = card("#6d8cff", "branch", "当前分支", `<select id="branch-switch" title="切换工作区分支" style="width:calc(${(longest * 1.15).toFixed(1)}ch + 36px)">${opts || `<option>${esc(gi.branch)}</option>`}</select>`,
        `${gi.branches.length} 个分支` + (gi.ahead || gi.behind ? ` · 本地缓存 ↑${gi.ahead} ↓${gi.behind}` : "")) +
      card(gi.changes.length ? "#fbbf24" : "#34d399", "diff", "未提交改动", gi.changes.length ? `${gi.changes.length} 个文件` : "工作区干净",
        gi.changes.length ? esc(gi.changes.slice(0, 3).map((c) => c.path.split("/").pop()).join("、")) : "") +
      card("#c084fc", "commit", "最新提交", last ? esc(last.subject) : "还没有提交", last ? `<span class="sha">${esc(last.sha)}</span> · ${esc(last.when)}` : "");
  } else {
    html = card("#64748b", "branch", "版本控制", "非 git 仓库", "在「变更」页可初始化") + card("#64748b", "diff", "未提交改动", "—") + card("#64748b", "commit", "最新提交", "—");
  }
  const run = S.activity?.run;
  const status = live?.running ? ["#34d399", "play", "运行中", "运行中", esc(run?.command || p.run || "")]
    : errs ? ["#f87171", "alert", "检查结果", `${errs} 个错误`, warns ? `${warns} 个警告` : ""]
    : run?.failed ? ["#f87171", "alert", "上次运行", `退出码 ${run.code}`, esc(run.command)]
    : warns ? ["#fbbf24", "alert", "检查结果", `${warns} 个警告`, ""]
    : S.activity?.live?.state === "watching" && S.activity.live.files > 0 && !S.activity.live.skipped && !S.activity.watchError ? ["#34d399", "check", "检查结果", "未发现问题", "实时检查中"]
    : ["#22d3ee", "pulse", "运行 / 检查", p.run ? "就绪" : "未配置命令", esc(p.run || "在「运行」页填写命令")];
  html += card(...status);
  // A log poll must not replace the branch picker under the user's cursor.
  if (html !== S.statsHtml) {
    $("#p-stats").innerHTML = html;
    S.statsHtml = html;
  }
}

// delegated, because the stat cards are re-rendered whenever problems/run state change
$("#p-stats").onchange = guard(async (ev) => {
  if (ev.target.id !== "branch-switch") return;
  const gi = S.proj.gitInfo;
  if (!canLeaveFile()) { ev.target.value = gi.branch; return; }
  if (gi.changes.length && !confirm(`工作区有 ${gi.changes.length} 处未提交改动，确定切换到 ${ev.target.value}？（git 会拒绝会覆盖改动的切换）`)) { ev.target.value = gi.branch; return; }
  const pid = S.pid;
  try { await api(`projects/${pid}/checkout`, { branch: ev.target.value }); if (pid === S.pid) resetViewer(); toast(`已切换到 ${ev.target.value}`); }
  finally {
    if (pid === S.pid) {
      ev.target.value = gi.branch;
      await refreshProject();
      if (pid === S.pid) await loadFiles();
    }
  }
});

function switchTab(tab, token = null) {
  S.tab = tab;
  $$("#tabs button").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
    b.setAttribute("aria-pressed", String(b.dataset.tab === tab));
  });
  $("#tabs .active")?.scrollIntoView({ inline: "nearest", block: "nearest" });
  $$(".tab").forEach((t) => (t.hidden = t.id !== "tab-" + tab));
  renderPushBanner();
  if (tab === "changes") renderChanges();
  if (tab === "history") {
    if (token?.activity) loadHistory(token.sha, 0, null, true);
    else loadHistory(token, 0, null, !token && historyActivity);
  }
  if (tab === "push") loadPushReview(token);
  if (tab === "board") loadBoard();
  if (tab === "problems") renderProblems();
}

/* ------------------------------------------------------------ files */

let fileRequest = 0, fileFilterTimer;
const FILE_PAGE_SIZE = 300;

async function loadFiles(offset = 0, keepRevision = false) {
  const pid = S.pid, ref = S.fileRef;
  const q = $("#src-filter").value.trim(), request = ++fileRequest;
  const current = S.filePage;
  const revision = keepRevision && current?.pid === pid && current.ref === ref ? current.revision : ref;
  if (!offset) $("#file-pages").hidden = true;
  const page = await api(`projects/${pid}/files?` + qs({ ref: revision || "", view: "page", q, offset, limit: FILE_PAGE_SIZE }));
  if (request !== fileRequest || pid !== S.pid || ref !== S.fileRef || q !== $("#src-filter").value.trim()) return;
  S.files = page.files; S.filePage = {...page, pid, ref};
  $("#file-pages").hidden = !offset && page.nextOffset === null;
  $("#file-prev").disabled = !offset;
  $("#file-next").disabled = page.nextOffset === null;
  $("#file-range").textContent = page.files.length ? `第 ${offset + 1}–${offset + page.files.length} 个文件` : "此页没有文件";
  $("#tree").scrollTop = 0;
  renderTree();
}

function selectRevision(select, ref) {
  if (ref && !Array.from(select.options).some((o) => o.value === ref)) {
    select.add(new Option(`提交 ${ref.slice(0, 12)}`, ref));
  }
  select.value = ref;
}

async function openReviewedFile(path, ref, line = null) {
  if (!canLeaveFile()) return;
  const pid = S.pid;
  resetViewer();
  history.replaceState(null, "", `#${encodeURIComponent(pid)}:source`);
  switchTab("source");
  if (S.fileRef !== ref) {
    S.fileRef = ref;
    selectRevision($("#src-ref"), ref);
    S.files = [];
    renderTree();
    await Promise.all([loadFiles(), openFile(path, line)]);
    return;
  }
  if (S.pid === pid && S.tab === "source" && S.fileRef === ref) await openFile(path, line);
}

function buildTree(files) {
  const root = { dirs: Object.create(null), files: [] };
  for (const f of files) {
    const parts = f.split("/");
    let n = root;
    for (let i = 0; i < parts.length - 1; i++) n = n.dirs[parts[i]] ??= { dirs: Object.create(null), files: [] };
    n.files.push(f);
  }
  return root;
}

function renderTree() {
  const q = $("#src-filter").value.trim().toLowerCase();
  const files = S.files;
  const marks = Object.create(null);
  if (!S.fileRef && S.proj?.gitInfo.git) for (const c of S.proj.gitInfo.changes) marks[c.path] = c.index === "?" ? "N" : "M";
  for (const p of S.problems) if (p.severity === "error") marks[p.file] = "E";
  const tree = $("#tree");
  tree.innerHTML = "";
  if (!files.length) { tree.innerHTML = `<div class="note muted" style="padding:12px">${q ? "没有匹配的文件" : "没有文件"}</div>`; return; }
  const frag = document.createDocumentFragment();
  const walk = (node, prefix, depth) => {
    for (const name of Object.keys(node.dirs).sort((a, b) => a.localeCompare(b))) {
      const path = prefix + name;
      const open = q || S.expanded[path];
      const el = h("div", { className: "tnode dir" }, `<span class="chev">${open ? "▾" : "▸"}</span>${ico("folder")}${esc(name)}`);
      el.style.paddingLeft = 8 + depth * 14 + "px";
      el.onclick = () => { S.expanded[path] = !S.expanded[path]; renderTree(); };
      frag.append(el);
      if (open) walk(node.dirs[name], path + "/", depth + 1);
    }
    for (const f of node.files.sort((a, b) => a.localeCompare(b))) {
      const name = f.slice(prefix.length);
      const m = marks[f];
      const el = h("div", { className: "tnode" + (f === S.openFile ? " sel" : "") },
        `<span class="chev"></span>${fileIcon(name)}${esc(name)}${m ? `<span class="mark ${m}">${{ M: "M", N: "U", E: "●" }[m]}</span>` : ""}`);
      el.style.paddingLeft = 8 + depth * 14 + "px";
      el.onclick = () => openFile(f);
      frag.append(el);
    }
  };
  walk(buildTree(files), "", 0);
  tree.append(frag);
}

const openFile = guard(async (path, line = null, searchText = null) => {
  if (!canLeaveFile()) return;
  resetViewer();
  const pid = S.pid, ref = S.fileRef;
  S.openFile = path; S.openLine = line;
  // expand parents so the file is visible in the tree
  const parts = path.split("/");
  for (let i = 1; i < parts.length; i++) S.expanded[parts.slice(0, i).join("/")] = true;
  renderTree();
  let f;
  const index = S.filePage;
  const revision = index?.pid === pid && index.ref === ref && index.revision ? index.revision : ref;
  try { f = await api(`projects/${pid}/file?` + qs({ path, ref: revision })); }
  catch (error) {
    if (S.pid !== pid || S.fileRef !== ref || S.openFile !== path) return;
    $("#file-name").textContent = $("#file-name").title = path;
    const viewer = $("#viewer");
    viewer.replaceChildren(h("p", {className: "review-notice", textContent: error.message}));
    if (/^[0-9a-f]{40,64}$/.test(ref)) {
      const details = h("button", {className: "ghost small", textContent: "查看此提交的文件差异"});
      details.onclick = () => {
        history.replaceState(null, "", `#${encodeURIComponent(pid)}:history`);
        switchTab("history", ref);
      };
      viewer.append(details);
    }
    return;
  }
  if (S.pid !== pid || S.fileRef !== ref || S.openFile !== path || S.editing) return;
  $("#file-name").textContent = $("#file-name").title = (S.fileRef ? `[${S.fileRef}] ` : "") + path;
  $("#file-name").classList.remove("muted");
  $("#file-icon").innerHTML = fileIcon(path.split("/").pop());
  $("#editor").hidden = true; $("#viewer").hidden = false;
  $("#btn-edit").hidden = !!S.fileRef || f.binary || f.tooLarge || f.editable === false;
  $("#btn-save").hidden = true;
  $("#btn-file-code").hidden = !!S.fileRef;
  $("#btn-file-preview").hidden = !!ref || !/\.html?$/i.test(path) || f.binary;
  const v = $("#viewer");
  if (f.binary) { v.innerHTML = `<div class="note">二进制文件（${f.size} 字节）</div>`; return; }
  if (f.tooLarge) {
    const size = (f.size / 1048576).toFixed(1);
    v.replaceChildren(h("div", {className: "note", textContent: ref ? `此版本文件大小 ${size} MB，超过源码预览上限。` :
      `文件大小 ${size} MB，完整内容可在 VS Code 中打开。`}));
    if (searchText !== null) v.append(h("pre", {textContent: `搜索时的第 ${line} 行\n${searchText}`}));
    return;
  }
  S.fileContent = f.content;
  S.fileVersion = f.version;
  if (!ref && f.editable === false) toast("此文件含混合换行或无法识别的编码，请在 VS Code 中编辑");
  renderCode(v, f.content, path, line);
});

const SOURCE_PAGE_LINES = 500;

function renderCode(el, text, path, line, page = null) {
  if (!S.sourcePages || S.sourcePages.original !== text) {
    const normalized = text.replace(/\r\n?/g, "\n"), offsets = [0];
    let count = 1, pos = -1;
    while ((pos = normalized.indexOf("\n", pos + 1)) !== -1) {
      if (count % SOURCE_PAGE_LINES === 0) offsets.push(pos + 1);
      count++;
    }
    S.sourcePages = {original: text, normalized, offsets, count};
  }
  const {normalized, offsets, count} = S.sourcePages;
  const requested = page ?? S.codePage ?? Math.floor(((line || 1) - 1) / SOURCE_PAGE_LINES);
  S.codePage = Math.max(0, Math.min(requested, offsets.length - 1));
  const first = S.codePage * SOURCE_PAGE_LINES + 1;
  const slice = normalized.slice(offsets[S.codePage], offsets[S.codePage + 1] === undefined ? undefined : offsets[S.codePage + 1] - 1);
  const probLines = new Map(S.problems.filter((p) => p.file === path).map((p) => [p.line, p]));
  const lines = slice.length < 400000 ? highlight(slice, path) : slice.split("\n").map(esc);
  el.innerHTML = "<table>" + lines.map((l, i) => {
    const n = first + i, pr = probLines.get(n);
    const cls = (n === line ? "hl " : "") + (pr ? "perr" : "");
    return `<tr class="${cls}"${pr ? ` title="${esc(pr.message)}"` : ""}><td class="ln">${n}</td><td class="cd">${l || " "}</td></tr>`;
  }).join("") + "</table>";
  if (offsets.length > 1) {
    const nav = h("div", {className: "source-pages"});
    const prev = h("button", {className: "ghost small", textContent: "上一页", disabled: !S.codePage});
    const next = h("button", {className: "ghost small", textContent: "下一页", disabled: S.codePage === offsets.length - 1});
    prev.onclick = () => renderCode(el, text, path, line, S.codePage - 1);
    next.onclick = () => renderCode(el, text, path, line, S.codePage + 1);
    nav.append(prev, h("span", {textContent: `第 ${first}–${first + lines.length - 1} 行，共 ${count} 行`}), next);
    el.prepend(nav);
  }
  if (page !== null) el.scrollTop = 0;
  if (line && page === null) el.querySelectorAll("tr")[line - first]?.scrollIntoView({ block: "center" });
}

/* tiny syntax highlighter: tokenises the whole text, then splits tokens into lines */
const LANGS = {
  py: { c: /#.*/, s: /"""[\s\S]*?"""|'''[\s\S]*?'''|[rbfu]*"(?:\\.|[^"\\\n])*"|[rbfu]*'(?:\\.|[^'\\\n])*'/, k: "and as assert async await break class continue def del elif else except False finally for from global if import in is lambda None nonlocal not or pass raise return True try while with yield self match case" },
  js: { c: /\/\/.*|\/\*[\s\S]*?\*\//, s: /`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'/, k: "await break case catch class const continue debugger default delete do else export extends false finally for from function if import in instanceof let new null of return static super switch this throw true try typeof undefined var void while yield async interface type enum implements private public protected readonly" },
  c: { c: /\/\/.*|\/\*[\s\S]*?\*\//, s: /"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'/, k: "auto break case char class const continue default do double else enum extern float for goto if int long return short signed sizeof static struct switch typedef union unsigned void volatile while public private protected fun val var package import object override when is in null true false this new interface namespace using fn let mut impl pub use mod match struct trait func go defer chan" },
  sh: { c: /(?:^|\s)#.*|^::.*|^rem .*/im, s: /"(?:\\.|[^"\\\n])*"|'[^'\n]*'/, k: "if then else fi for do done while case esac function in echo set call goto exit return export local" },
  html: { c: /<!--[\s\S]*?-->/, s: /"[^"]*"|'[^']*'/, t: /<\/?[\w-]+|\/?>/ },
  css: { c: /\/\*[\s\S]*?\*\//, s: /"[^"]*"|'[^']*'/, k: "", a: /[\w-]+(?=\s*:)/ },
  json: { s: /"(?:\\.|[^"\\\n])*"(?=\s*:)|"(?:\\.|[^"\\\n])*"/, k: "true false null" },
  md: { c: /^#{1,6} .*/m, s: /`[^`\n]+`/ },
};
const EXT = { py: "py", pyw: "py", js: "js", mjs: "js", cjs: "js", ts: "js", tsx: "js", jsx: "js", vue: "html", c: "c", h: "c", cpp: "c", hpp: "c", cs: "c", java: "c", kt: "c", kts: "c", go: "c", rs: "c", swift: "c", gradle: "c", sh: "sh", bash: "sh", bat: "sh", cmd: "sh", ps1: "sh", toml: "sh", yaml: "sh", yml: "sh", ini: "sh", html: "html", htm: "html", xml: "html", svg: "html", css: "css", scss: "css", json: "json", md: "md" };

function highlight(text, path) {
  const lang = LANGS[EXT[path.split(".").pop().toLowerCase()]];
  if (!lang) return text.split("\n").map(esc);
  const parts = [];
  const names = [];
  for (const [k, re] of Object.entries(lang)) if (re instanceof RegExp) { parts.push(`(${re.source})`); names.push(k); }
  parts.push(`(\\b\\d[\\d_.xXa-fA-F]*\\b)`); names.push("n");
  const kw = lang.k ? new Set(lang.k.split(" ")) : null;
  if (kw) { parts.push(`(\\b[A-Za-z_]\\w*\\b)`); names.push("w"); }
  const re = new RegExp(parts.join("|"), "gm");
  const lines = [""];
  const push = (cls, s) => {
    s.split("\n").forEach((seg, i) => {
      if (i) lines.push("");
      if (seg) lines[lines.length - 1] += cls ? `<span class="tk-${cls}">${esc(seg)}</span>` : esc(seg);
    });
  };
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m[0] === "") { re.lastIndex++; continue; }
    push("", text.slice(last, m.index));
    const gi = m.slice(1).findIndex((x) => x !== undefined);
    let cls = names[gi];
    if (cls === "w") cls = kw.has(m[0]) ? "k" : "";
    push(cls, m[0]);
    last = re.lastIndex;
  }
  push("", text.slice(last));
  return lines;
}

/* ------------------------------------------------------------ changes / commit */

const changePageSize = 200;
let changeOffset = 0;
function renderChanges() {
  const gi = S.proj?.gitInfo;
  const list = $("#chg-list");
  $("#no-git").hidden = !!gi?.git;
  $("#commit-form").hidden = !gi?.git;
  if (!gi?.git) { list.innerHTML = ""; $("#chg-diff").innerHTML = ""; $("#chg-pages").hidden = true; return; }
  const count = gi.changes.length;
  changeOffset = Math.min(changeOffset, Math.floor(Math.max(0, count - 1) / changePageSize) * changePageSize);
  $("#chg-pages").hidden = count <= changePageSize;
  $("#chg-prev").disabled = changeOffset === 0;
  $("#chg-next").disabled = changeOffset + changePageSize >= count;
  $("#chg-range").textContent = `${changeOffset + 1}–${Math.min(count, changeOffset + changePageSize)} / ${count}`;
  list.innerHTML = gi.changes.length ? "" : `<div class="ok-msg">${ico("check")}<b>工作区干净</b><span class="hint">没有未提交的改动</span></div>`;
  if (!S.chgSel || !gi.changes.some((c) => c.path === S.chgSel)) {
    $("#chg-diff").innerHTML = `<div class="placeholder"><div>${ico("diff")}<div>${gi.changes.length ? "点击文件查看差异" : "没有可查看的差异"}</div><div class="hint">勾选文件后可提交到当前或任意分支</div></div></div>`;
  }
  for (const c of gi.changes.slice(changeOffset, changeOffset + changePageSize)) {
    const row = h("div", { className: "row" + (S.chgSel === c.path ? " sel" : "") },
      `<input type="checkbox" ${isChangeSelected(c) ? "checked" : ""} data-path="${esc(c.path)}">${fileIcon(c.path.split("/").pop())}<span class="path" title="${esc(c.path)}">${esc(c.path)}</span><span class="spacer"></span><span class="lbl ${esc(c.label)}">${esc(c.label)}</span>`);
    row.onclick = (ev) => { if (ev.target.tagName !== "INPUT") showDiff(c.path); };
    const check = row.querySelector("input");
    check.setAttribute("aria-label", c.path);
    check.onchange = () => {
      if (!S.selectedChanges) S.selectedChanges = new Set(gi.changes.map((change) => change.path));
      if (check.checked) S.selectedChanges.add(c.path); else S.selectedChanges.delete(c.path);
      syncSelectAll(gi.changes);
    };
    list.append(row);
  }
  $("#cm-branch").placeholder = gi.detached ? "填写目标分支，或保留分离的 HEAD" : `当前分支：${gi.branch}`;
  syncSelectAll(gi.changes);
  updateCommitHint();
}

function isChangeSelected(change) { return !S.selectedChanges || S.selectedChanges.has(change.path); }

function syncSelectAll(changes) {
  const count = S.selectedChanges ? changes.reduce((n, change) => n + Number(isChangeSelected(change)), 0) : changes.length;
  const toggle = $("#chg-all");
  toggle.checked = count > 0 && count === changes.length;
  toggle.indeterminate = count > 0 && count < changes.length;
  toggle.disabled = !changes.length;
  if ($("#chg-sel-count")) $("#chg-sel-count").textContent = changes.length ? `已选 ${count}/${changes.length}` : "";
}

function updateCommitHint() {
  const gi = S.proj.gitInfo;
  const b = $("#cm-branch").value.trim();
  const exists = gi.branches.some((x) => x.name === b);
  if (!b && gi.detached) {
    $("#cm-hint").textContent = `当前提交 ${gi.head} 未检出分支。留空将提交到分离的 HEAD，推送前需要建立分支。`;
    return;
  }
  $("#cm-hint").textContent = !b || b === gi.branch ? `直接提交到当前分支 ${gi.branch}` :
    exists ? `提交到分支 ${b}：在它的最新提交上叠加所选文件的当前内容，不切换工作区` :
      `将从 ${gi.branch} 新建分支 ${b} 并提交，不切换工作区`;
}

const showDiff = guard(async (path) => {
  const pid = S.pid;
  S.chgSel = path;
  $$("#chg-list .row").forEach((r) => r.classList.toggle("sel", r.querySelector("input")?.dataset.path === path));
  const d = await api(`projects/${S.pid}/diff?` + qs({ path }));
  if (pid !== S.pid || S.chgSel !== path) return;
  $("#chg-diff").innerHTML = renderDiff(d.diff, d.truncated) || `<div class="note">没有可显示的差异</div>`;
});

function renderDiff(diff, truncated = false) {
  if (!diff) return "";
  return "<pre>" + diff.split("\n").map((l) => {
    const c = l.startsWith("+++") || l.startsWith("---") || l.startsWith("diff ") || l.startsWith("index ") ? "meta" :
      l.startsWith("@@") ? "hunk" : l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : "";
    return c ? `<span class="${c}">${esc(l)}</span>` : esc(l);
  }).join("\n") + "</pre>" + (truncated ? '<div class="note">差异较大，此处显示开头部分。完整差异可用 Git 查看。</div>' : "");
}

/* ------------------------------------------------------------ push review & agent board */

let reviewSequence = 0, reviewToken = null, reviewCountdownTimer = 0;
const activeReviews = new Set();
const reviewBody = $("#review-body");
const reviewHistoryBox = $("#review-history");
const reviewActions = {skip: "已是目标提交 · 跳过", update: "快进更新分支", create: "新建远端分支"};
const reviewStates = {
  empty: "当前项目没有待审核的 Agent 推送预演。",
  expired: "此预演已超过 30 分钟有效期，请让 Agent 重新预演。",
  stale: "此预演的本地或远端条件已变化，请核对下方冲突详情并重新预演。",
  superseded: "此预演已被更新的预演替代，现仅供历史查阅。",
  pushed: "此预演已完成远端推送。",
  declined: "审核人已退回此预演，Agent 可读取退回意见后重新提交。",
};
const reviewStatusMeta = {
  pending: ["待人工审核", "#a855f7", true],
  reconcile: ["推送结果待核实", "#fbbf24", true],
  pushed: ["已完成推送", "#34d399", false],
  declined: ["已退回给 Agent", "#f87171", false],
  stale: ["条件已变化 · 失效", "#f87171", false],
  superseded: ["已被新预演替代", "#94a3b8", false],
  expired: ["已过期", "#64748b", false],
};
const QUICK_DECLINE_NOTES = [
  "请补充测试并通过检查后再推送",
  "请先用 hub_sync 同步远端最新提交",
  "推送目标分支或远端地址有误，请核对",
  "请拆分无关改动，仅保留本次任务文件",
];

function comparisonHtml(review, comparison) {
  const rows = review.destinations.filter((row) => row.base === comparison.base);
  const targets = rows.map((row) =>
    `<li class="rv-dest-row"><code>${esc(row.url)}</code><span class="rv-act-badge ${esc(row.action)}">${esc(reviewActions[row.action])}</span></li>`
  ).join("");
  let content = "";
  if (comparison.error) content = `<p class="review-notice">${esc(comparison.error)}</p>`;
  else if (comparison.commitCount || comparison.fileCount) {
    const commits = comparison.commits.map((c) =>
      `<details class="rv-commit" data-sha="${esc(c.sha)}"><summary>${ico("commit", "sm")}<code class="sha">${esc(c.short)}</code><span class="subj">${esc(c.subject)}</span><span class="who">${esc(c.author)} · ${esc(c.when || "")}</span></summary><div class="diff"></div></details>`
    ).join("");
    const files = comparison.files.map((f) => {
      const stat = f.added === "-" ? `<span class="muted">二进制</span>` : `<span class="p">+${esc(f.added)}</span><span class="m">−${esc(f.deleted)}</span>`;
      return `<li class="rv-file-row">${fileIcon(f.path.split("/").pop())}<button type="button" class="ghost small" data-rv-file="${esc(f.path)}" data-ref="${esc(f.revision || review.sha)}" title="查看预演中的文件版本">${esc(f.path)}</button><span class="rv-stat-num">${stat}</span></li>`;
    }).join("");
    content = `<div class="rv-sec-title" style="margin-top:14px">${ico("diff", "sm")}<span>待推送范围：${comparison.commitCount} 个提交 · ${comparison.fileCount} 个变更文件</span></div>` +
      `<div class="rv-commit-list">${commits}</div>` +
      (comparison.commitCount > comparison.commits.length ? `<p class="hint">仅显示最近 30 个提交</p>` : "") +
      `<details class="rv-files-details"><summary>查看文件增删统计（${comparison.fileCount} 个文件）</summary><ul class="rv-files-list">${files}</ul></details>` +
      (comparison.fileCount > comparison.files.length ? `<p class="hint">仅显示前 80 个文件</p>` : "");
  }
  const baseTitle = comparison.base ? `远端基准提交 ${esc(comparison.base.slice(0, 12))}` : "目标分支尚不存在（首次创建）";
  return `<section class="rv-card"><div class="rv-sec-title">${ico("branch", "sm")}<span>${baseTitle}</span></div><ul class="rv-dest-list">${targets}</ul>${content}</section>`;
}

function deliveryHtml(delivery, archived = false) {
  if (!delivery) return "";
  const labels = {pushed: "本次已推送", not_attempted: "本次未推送", unknown: "是否收到待核实",
    at_target: "已核实远端收到", pending: "远端尚未达到目标提交", changed: "远端状态已变化", rejected: "远端拒收"};
  const items = delivery.destinations.map((row) => {
    const label = row.verifiedAfterDisconnect ? "断线后已核实收到" : labels[row.status];
    const previous = row.lastPushStatus === "not_attempted" && row.status !== "not_attempted" ? " · 上次未推送" : "";
    return `<li class="rv-dest-row"><code>${esc(row.url)}</code><span class="rv-act-badge ${esc(row.status)}">${esc(label)}${previous}</span></li>`;
  }).join("");
  const title = archived ? "此预演被替代时的地址状态" : "各地址最近的推送或核对结果";
  return `<section class="rv-card"><div class="rv-sec-title">${ico("upload", "sm")}<span>${title}</span></div><ul class="rv-dest-list">${items}</ul>` +
    (!archived && delivery.hint ? `<p class="hint" style="margin-top:8px">${esc(delivery.hint)}</p>` : "") + "</section>";
}

function previewLink(pid, token, label = null) {
  const hash = "#" + encodeURIComponent(pid) + ":push:" + encodeURIComponent(token);
  return `<a href="${esc(hash)}" class="rv-copy-chip">${esc(label || token.slice(0, 12) + "…")}</a>`;
}

function conflictCardHtml(conflict, branch, remote, target, allowSync) {
  if (!conflict) return "";
  const locs = [];
  for (const l of conflict.locations || []) locs.push(l);
  for (const l of conflict.local?.locations || []) locs.push(l);
  for (const d of conflict.destinations || []) for (const l of d.locations || []) locs.push(l);
  const uniqLocs = [];
  const seen = new Set();
  for (const l of locs) {
    const k = JSON.stringify([l.worktree, l.revision, l.path, l.line]);
    if (!seen.has(k) && uniqLocs.length < 16) { seen.add(k); uniqLocs.push(l); }
  }
  const canSync = conflict.code === "non_fast_forward" || (conflict.changes || []).includes("remote_tip");
  return `<section class="rv-card rv-conflict"><div class="rv-sec-title" style="color:#fecaca">${ico("alert", "sm")}<span>推送冲突与变更定位</span>` +
    (allowSync && canSync && branch && remote ? `<span class="spacer"></span><button type="button" class="small ghost" data-rv-sync data-branch="${esc(branch)}" data-remote="${esc(remote)}" data-target="${esc(target || branch)}">${ico("copy", "sm")}复制同步命令</button>` : "") +
    `</div>` +
    (conflict.message ? `<pre>${esc(conflict.message)}</pre>` : "") +
    (uniqLocs.length ? `<div class="rv-loc-list">${uniqLocs.map((l) => {
      const label = esc(l.path) + (l.line ? ":" + esc(l.line) : "");
      const normalized = (s) => s.replaceAll("\\", "/").replace(/\/$/, "");
      if (l.worktree && normalized(l.worktree) !== normalized(S.proj.path))
        return `<code class="rv-loc-chip">${esc(l.worktree)}/${label}</code>`;
      return `<button type="button" class="rv-loc-chip" data-loc-path="${esc(l.path)}" data-ref="${esc(l.revision || "")}" data-loc-line="${esc(l.line || 1)}">${label} · ${esc(l.revision?.slice(0, 10) || "工作区")}</button>`;
    }).join("")}</div>` : "") +
    `</section>`;
}

function reviewHeroHtml(pid, r) {
  if (!r.sha) return "";
  const source = (key) => ({ mcp: "MCP Agent", cli: "命令行", review: "审核页" }[key] || "未知入口");
  const audit = [
    r.previewSource && `${source(r.previewSource)} 预演`,
    r.attemptCount && `已尝试 ${r.attemptCount} 次 · 最近由${source(r.lastAttemptSource)}执行`,
    r.transportRetried && "已重试 TLS 连接",
    r.lastFailureCode && `最近失败 ${r.lastFailureCode}`,
    r.closedAt && `${r.closedBy ? source(r.closedBy) + " · " : ""}${new Date(r.closedAt * 1000).toLocaleString()} 结束`,
  ].filter(Boolean);
  const [label, color, pulse] = reviewStatusMeta[r.status] || ["状态未知", "#94a3b8", false];
  const goal = r.boardGoal || S.boardBySha?.get(r.sha)?.goal || "";
  return `<section class="rv-card rv-hero" style="--rv-c:${color}">` +
    `<div class="rv-top"><span class="rv-pill${pulse ? " pulse" : ""}">${esc(label)}</span>` +
    (r.expiresAt && r.status === "pending" ? `<span class="rv-ttl" id="rv-ttl" data-exp="${r.expiresAt}"></span>` : "") +
    `</div>` +
    `<div class="rv-route"><span class="rv-branch">${ico("branch", "sm")} ${esc(r.branch)}</span><span class="rv-arrow">➔</span><span class="rv-branch target">${esc(r.remote)}/${esc(r.target)}</span></div>` +
    `<div class="rv-meta-grid">` +
    `<span class="rv-meta-item">提交 SHA <button type="button" class="rv-copy-chip" data-copy-val="${esc(r.sha)}" title="点击复制完整提交 SHA">${esc(r.sha.slice(0, 12))}</button></span>` +
    `<span class="rv-meta-item">预演编号 <button type="button" class="rv-copy-chip" data-copy-val="${esc(r.previewId)}" title="点击复制预演编号">${esc(r.previewId.slice(0, 12))}…</button></span>` +
    (r.replacesPreviewId ? `<span class="rv-meta-item">上一份 ${previewLink(pid, r.replacesPreviewId)}</span>` : "") +
    (r.supersededBy ? `<span class="rv-meta-item">替代编号 ${previewLink(pid, r.supersededBy)}</span>` : "") +
    audit.map((text) => `<span class="rv-meta-item">${esc(text)}</span>`).join("") +
    `</div>` +
    (goal ? `<div class="rv-goal">${ico("board")}<div><b>Agent 提交目标（协作留言板）</b><div>${esc(goal)}</div></div></div>` : "") +
    `</section>`;
}

function wireReviewInteractions(container, r) {
  for (const btn of $$("[data-copy-val]", container)) {
    btn.onclick = guard(async () => { await navigator.clipboard.writeText(btn.dataset.copyVal); toast("已复制到剪贴板"); });
  }
  for (const chip of $$("[data-loc-path]", container)) {
    chip.onclick = guard(() => openReviewedFile(chip.dataset.locPath, chip.dataset.ref || "", +chip.dataset.locLine || 1));
  }
  for (const f of $$("[data-rv-file]", container)) {
    f.onclick = guard(() => openReviewedFile(f.dataset.rvFile, f.dataset.ref || r.sha));
  }
  const syncBtn = $("[data-rv-sync]", container);
  if (syncBtn) {
    syncBtn.onclick = guard(async () => {
      const quote = (value) => "'" + value.replaceAll("'", "''") + "'";
      const cli = S.cfg.installed ? ".\\hub.cmd" : "python hub.py";
      const args = ["sync", "id:" + r.project, "-b", syncBtn.dataset.branch, "--remote", syncBtn.dataset.remote, "--from", syncBtn.dataset.target, "--json"];
      await navigator.clipboard.writeText(`Set-Location -LiteralPath ${quote(S.cfg.cliDirectory)}\n${cli} ${args.map(quote).join(" ")}`);
      toast("已复制 PowerShell 同步命令");
    });
  }
}

async function loadPushHistory(pid, activeToken = null) {
  if (!reviewHistoryBox) return;
  const seq = reviewSequence;
  try {
    const data = await api(`projects/${encodeURIComponent(pid)}/push-history?limit=12`);
    if (seq !== reviewSequence || pid !== S.pid || S.tab !== "push") return;
    const rows = [];
    for (const item of data.activePreviews || (data.active ? [data.active] : [])) {
      if (item.previewId !== activeToken) rows.push({...item, _isActive: true});
    }
    for (const item of data.history || []) rows.push(item);
    if (!rows.length) { reviewHistoryBox.replaceChildren(); return; }
    reviewHistoryBox.innerHTML = `<div class="rv-sec-title" style="margin-top:6px">${ico("history", "sm")}<span>最近推送与审核记录</span></div>` +
      `<div class="rv-hist-list">` + rows.map((it) => {
        const [stLabel] = reviewStatusMeta[it.status] || [it.status];
        const cls = it.status === "pushed" ? "pushed" : it.status === "declined" || it.status === "stale" ? "rejected" : it._isActive ? "create" : "skip";
        const cur = it.previewId === activeToken ? " current" : "";
        return `<button type="button" class="rv-hist-item${cur}" data-hist-token="${esc(it.previewId)}">` +
          `<span class="rv-act-badge ${cls}">${esc(it._isActive ? "当前 · " + stLabel : stLabel)}</span>` +
          `<code>${esc(it.branch)} → ${esc(it.remote)}/${esc(it.target)}</code>` +
          `<span class="sha">${esc((it.sha || "").slice(0, 8))}</span>` +
          (it.reviewNote ? `<span class="muted small ellipsis">意见：${esc(it.reviewNote)}</span>` : "") +
          `<span class="spacer"></span><code class="muted small">${esc(it.previewId.slice(0, 10))}</code></button>`;
      }).join("") + `</div>`;
    for (const el of $$("[data-hist-token]", reviewHistoryBox)) {
      el.onclick = () => loadPushReview(el.dataset.histToken);
    }
  } catch {
    if (seq === reviewSequence && pid === S.pid && S.tab === "push") reviewHistoryBox.textContent = "暂时无法读取审核历史，请刷新重试。";
  }
}

function startReviewCountdown() {
  clearInterval(reviewCountdownTimer);
  const tick = () => {
    const el = $("#rv-ttl");
    if (!el || S.tab !== "push") { clearInterval(reviewCountdownTimer); return; }
    const rem = Math.max(0, Math.floor(+el.dataset.exp - Date.now() / 1000));
    const mm = String(Math.floor(rem / 60)).padStart(2, "0");
    const ss = String(rem % 60).padStart(2, "0");
    el.textContent = rem > 0 ? `有效剩余 ${mm}:${ss}` : "已到期，刷新后更新状态";
  };
  tick();
  reviewCountdownTimer = setInterval(tick, 1000);
}

async function loadPushReview(token = null, receipt = null, notice = "") {
  const seq = ++reviewSequence, pid = S.pid;
  clearInterval(reviewCountdownTimer);
  const current = () => seq === reviewSequence && pid === S.pid && S.tab === "push";
  const endpoint = `projects/${encodeURIComponent(pid)}`;
  reviewToken = token;
  reviewHistoryBox.replaceChildren();
  $("#review-copy").hidden = true;
  reviewBody.innerHTML = `<div class="rv-card muted">正在读取预演状态…</div>`;
  try {
    const r = receipt || await api(endpoint + "/push-review?" + qs({previewId: token}));
    if (!current()) return;
    reviewToken = r.previewId || null;
    history.replaceState(null, "", `#${encodeURIComponent(pid)}:push` + (r.previewId ? ":" + r.previewId : ""));
    $("#review-copy").hidden = !r.previewId;
    renderPushBanner();
    loadPushHistory(pid, r.previewId || null);
    const head = reviewHeroHtml(pid, r);
    if (reviewStates[r.status]) {
      if (r.status === "empty") {
        const cli = S.cfg.installed ? ".\\hub.cmd" : "python hub.py";
        reviewBody.innerHTML = `<div class="rv-card rv-empty">${ico("shield")}<b>暂无待审核的推送预演</b>` +
          `<span class="hint">Agent 执行 <code>${esc(cli)} push id:${esc(pid)} --dry-run</code> 后，预演会自动显示在此处。</span></div>`;
        setTimeout(pollStatus, 2500);
        return;
      }
      const planTitle = {declined: "退回前的预演计划", superseded: "被替代前的预演计划", stale: "失效前的预演计划",
        expired: "过期预演的目标地址"}[r.status] || "推送地址执行记录";
      const urls = (r.pushUrls || []).map((url, i) => {
        const row = r.destinations?.[i];
        const act = planTitle !== "推送地址执行记录" ? row?.action : (row?.status || "pushed");
        const label = planTitle !== "推送地址执行记录" ? reviewActions[row?.action] :
          row?.verifiedAfterDisconnect || r.recovered ? "已核实远端收到" :
          row?.status === "at_target" ? "已是目标提交 · 跳过" : row?.status === "pushed" ? "本次已推送" : "已完成推送";
        return `<li class="rv-dest-row"><code>${esc(url)}</code>${label ? `<span class="rv-act-badge ${esc(act || "pushed")}">${esc(label)}</span>` : ""}</li>`;
      }).join("");
      const conflict = r.conflict || r.previousConflict;
      reviewBody.innerHTML = head +
        `<div class="rv-card"><p style="margin:0">${esc(reviewStates[r.status])}</p>` +
        (notice ? `<p class="review-notice" style="margin:8px 0 0">${esc(notice)}</p>` : "") +
        (r.status === "declined" ? `<div class="rv-goal" style="border-color:rgba(248,113,113,.35);background:rgba(248,113,113,.09)">${ico("alert")}<div><b style="color:#fecaca">退回审核意见</b><div class="review-note">${esc(r.reviewNote || "未填写意见")}</div></div></div>` : "") +
        (r.status === "superseded" && !r.supersededBy ? `<p class="hint" style="margin:8px 0 0">这份历史记录未保存替代编号。查看项目当前预演时，请向 Agent 核对编号。</p>` : "") +
        `</div>` +
        conflictCardHtml(conflict, r.branch, r.remote, r.target, r.status === "stale" && r.pushUrls?.length === 1) +
        (r.delivery ? deliveryHtml(r.delivery, r.status === "superseded") :
          (urls ? `<section class="rv-card"><div class="rv-sec-title">${ico("upload", "sm")}<span>${esc(planTitle)}</span></div><ul class="rv-dest-list">${urls}</ul></section>` : ""));
      if (!r.supersededBy && ["expired", "superseded", "declined", "stale"].includes(r.status)) {
        const latest = h("button", {className: "ghost small", textContent: "查看当前待审预演"});
        latest.onclick = () => loadPushReview();
        reviewBody.firstElementChild?.querySelector(".rv-top")?.append(latest);
      }
      wireReviewInteractions(reviewBody, r);
      loadRegistry(false).catch(() => {});
      if (r.status === "stale") setTimeout(pollStatus, 2500);
      return;
    }
    const retry = r.status === "reconcile";
    const skip = r.destinations.every((d) => d.action === "skip");
    const action = retry ? "核实推送结果并继续" : skip ? "确认远端状态" : "确认并推送";
    const note = retry ? "Hub 会先核实远端是否收到。如果仍未写入且预演条件有效，可能继续执行推送。" :
      "正式推送前 Hub 会再次逐地址核对本地分支 SHA 与远端引用，防止竞态覆盖。";
    const comparisons = r.comparisons.map((c) => comparisonHtml(r, c)).join("");
    const needsPreview = ["push_partially_applied", "preview_stale"].includes(r.delivery?.code);
    const quickChips = QUICK_DECLINE_NOTES.map((q) => `<button type="button" class="rv-quick-chip" data-qnote="${esc(q)}">${esc(q)}</button>`).join("");
    reviewBody.innerHTML = head +
      `<section class="rv-card rv-decision">` +
      `<div class="rv-decision-row"><button id="review-confirm" class="primary" ${needsPreview ? "disabled" : ""}>${ico("shield")}${needsPreview ? "需重新预演" : action}</button><span class="muted small">${esc(note)}</span></div>` +
      (retry ? "" : `<details class="rv-decline-box"><summary>退回给 Agent 修改…</summary>` +
        `<div class="rv-quick-notes">${quickChips}</div>` +
        `<div class="rv-decline-form"><textarea id="review-note" rows="2" maxlength="500" placeholder="填写退回原因或修改要求（Agent 可通过 hub_push_review 读取或收到 MCP 通知）"></textarea>` +
        `<button id="review-decline" class="danger">${ico("x", "sm")}退回此预演</button></div></details>`) +
      `<p id="review-result" role="status" class="review-notice" style="margin:0">${esc(notice)}</p>` +
      `</section>` +
      deliveryHtml(r.delivery) +
      (retry ? `<details class="rv-card"><summary>查看原预演计划</summary><div style="margin-top:10px;display:flex;flex-direction:column;gap:12px">${comparisons}</div></details>` : comparisons);
    startReviewCountdown();
    wireReviewInteractions(reviewBody, r);
    for (const chip of $$("[data-qnote]", reviewBody)) {
      chip.onclick = () => {
        const box = $("#review-note");
        if (!box) return;
        box.value = box.value.trim() ? `${box.value.trim()}；${chip.dataset.qnote}` : chip.dataset.qnote;
        box.focus();
      };
    }
    for (const detail of $$("details[data-sha]", reviewBody)) {
      detail.ontoggle = async () => {
        if (!detail.open || detail.dataset.loaded) return;
        detail.dataset.loaded = "1";
        const box = $(".diff", detail);
        box.textContent = "正在读取提交差异…";
        try {
          const d = await api(endpoint + "/commit?" + qs({sha: detail.dataset.sha, fileLimit: 0}));
          box.innerHTML = renderDiff(d.diff, d.truncated) || `<div class="note">此提交没有可显示的文本差异</div>`;
          if (d.diff.length >= 400000) box.append("仅显示差异的前 400000 个字符");
        } catch (e) { box.textContent = e.message; delete detail.dataset.loaded; }
      };
    }
    const submit = async (decline) => {
      if (activeReviews.has(r.previewId)) return;
      activeReviews.add(r.previewId);
      for (const button of $$("#review-confirm, #review-decline", reviewBody)) button.disabled = true;
      $("#review-result").textContent = decline ? "正在提交退回请求，等待最终回执…" : "正在核对远端并执行推送，请稍候…";
      const stillViewing = () => S.tab === "push" && S.pid === pid && reviewToken === r.previewId;
      let outcome, message = "";
      try {
        const body = {previewId: r.previewId};
        if (decline) body.reviewNote = $("#review-note").value;
        outcome = await api(endpoint + (decline ? "/decline-push" : "/confirm-push"), body);
      } catch (e) {
        outcome = e.receipt;
        message = e.message;
        if (outcome?.status === "superseded") message = decline ? "本次退回未生效。" : "本次确认未执行推送。";
        if (outcome?.status === "declined") message = decline ? "该编号已退回，已保留原审核意见。" : "本次确认未执行推送。";
        if (decline && outcome?.status === "pushed") message = "提交已推送，本次退回未生效。";
        if (decline && outcome?.status === "reconcile") message = "本次退回未生效，请核对各地址的结果。";
      } finally {
        activeReviews.delete(r.previewId);
      }
      loadRegistry(false).catch(() => {});
      if (stillViewing()) {
        const pinned = outcome?.previewId === r.previewId && outcome.project === pid && reviewStates[outcome.status];
        await loadPushReview(r.previewId, pinned ? outcome : null, message);
      }
    };
    $("#review-confirm").onclick = () => submit(false);
    if (!retry) $("#review-decline").onclick = () => submit(true);
    if (activeReviews.has(r.previewId)) {
      for (const button of $$("#review-confirm, #review-decline", reviewBody)) button.disabled = true;
      $("#review-result").textContent = "正在处理此预演，请稍候…";
    }
    // Watch this exact ID. Reading its status never contacts Git or replaces an unchanged review form.
    async function pollStatus() {
      if (!current()) return;
      if (!document.hidden && !activeReviews.has(r.previewId)) {
        try {
          const next = await api(endpoint + "/push-review?" + qs({previewId: r.previewId, statusOnly: 1}));
          if (current() && !activeReviews.has(r.previewId) &&
              (next.status !== r.status || JSON.stringify(next.delivery) !== JSON.stringify(r.delivery))) {
            await loadPushReview(r.previewId, reviewStates[next.status] ? next : null);
            return;
          }
        } catch { /* A transient read failure leaves the pinned review in place. */ }
      }
      if (current()) setTimeout(pollStatus, 2500);
    }
    setTimeout(pollStatus, 2500);
  } catch (e) { if (current()) reviewBody.innerHTML = `<div class="rv-card rv-conflict"><pre>${esc([notice, e.message].filter(Boolean).join("\n"))}</pre></div>`; }
}
$("#review-refresh").onclick = () => loadPushReview(reviewToken);
$("#review-copy").onclick = guard(async () => {
  await navigator.clipboard.writeText(location.href);
  toast("已复制此预演的审核链接");
});
const jumpToLookupReview = guard(async () => {
  const raw = ($("#review-lookup")?.value || "").trim();
  if (!raw) return loadPushReview();
  const hashIdx = raw.indexOf("#");
  if (hashIdx >= 0) {
    const parts = raw.slice(hashIdx + 1).split(":").map(decodeURIComponent);
    if (parts.length !== 3 || parts[1] !== "push" || !parts[2] || !S.reg.projects.some((p) => p.id === parts[0]))
      return toast("请粘贴已登记项目的推送审核链接，或单独输入预演编号。", true);
    $("#review-lookup").value = "";
    const hash = `#${encodeURIComponent(parts[0])}:push:${encodeURIComponent(parts[2])}`;
    if (location.hash === hash) await openFromHash();
    else location.hash = hash;
    return;
  }
  $("#review-lookup").value = "";
  await loadPushReview(raw);
});
if ($("#review-lookup-btn")) $("#review-lookup-btn").onclick = jumpToLookupReview;
if ($("#review-lookup")) $("#review-lookup").onkeydown = (e) => { if (e.key === "Enter") jumpToLookupReview(); };

/* ------------------------------------------------------------ agent collaboration board */

let boardRequest = 0;
async function refreshBoardSummary(pid) {
  const request = ++boardRequest;
  try {
    const b = await api(`projects/${encodeURIComponent(pid)}/board`);
    if (pid !== S.pid || request !== boardRequest) return;
    S.boardError = "";
    S.boardPath = b.path;
    S.boardEntries = b.entries || [];
    S.boardBySha = new Map(S.boardEntries.map((e) => [e.sha, e]));
    if ($("#cnt-board")) $("#cnt-board").textContent = S.boardEntries.length || "";
    if ($("#board-copy-path")) $("#board-copy-path").hidden = !b.path;
  } catch (error) {
    if (pid !== S.pid || request !== boardRequest) return;
    S.boardEntries = []; S.boardBySha = new Map(); S.boardPath = "";
    S.boardError = error.message;
    $("#cnt-board").textContent = "";
    $("#board-copy-path").hidden = true;
  }
  if (S.tab === "board") renderBoardView();
}

function renderBoardView() {
  const box = $("#board-body");
  if (!box) return;
  if (S.boardError) {
    box.replaceChildren(h("p", {className: "review-notice", textContent: "无法读取本项目留言板：" + S.boardError}));
    return;
  }
  const entries = [...(S.boardEntries || [])].reverse();
  if (!entries.length) {
    box.innerHTML = `<div class="rv-card rv-empty" style="max-width:760px;margin:16px auto">${ico("board")}<b>暂无协作留言记录</b>` +
      `<span class="hint">当 Agent 使用 <code>hub commit --goal "目标说明"</code> 或 MCP <code>hub_commit</code> 提交改动时，<br>会自动在此记录每次提交的目标意图与实际改动文件范围。</span></div>`;
    return;
  }
  box.innerHTML = `<div class="board-list">` + entries.map((e) => {
    const ts = e.time ? relTime(Date.parse(e.time) / 1000) : "";
    const files = (e.files || []).slice(0, 24).map((f) =>
      `<button type="button" class="board-file" data-bfile="${esc(f)}" data-ref="${esc(e.sha)}">${esc(f)}</button>`
    ).join("");
    const extraFiles = (e.files || []).length > 24 ? `<span class="muted small">+${e.files.length - 24} 个文件</span>` : "";
    return `<article class="board-card">` +
      `<div class="board-card-head">${ico("bot", "sm")}` +
      (e.branch ? `<span class="ref-chip head">${esc(e.branch)}</span>` : "") +
      `<button type="button" class="rv-copy-chip" data-bsha="${esc(e.sha)}" title="在历史页查看该提交差异">${esc((e.sha || "").slice(0, 10))}</button>` +
      `<span class="muted">${esc(ts)}</span>` +
      `<span class="spacer"></span><span class="muted small">${(e.files || []).length} 个改动文件</span></div>` +
      `<div class="board-goal">${esc(e.goal || "")}</div>` +
      (files ? `<div class="board-files">${files}${extraFiles}</div>` : "") +
      `</article>`;
  }).join("") + `</div>`;
  for (const btn of $$("[data-bfile]", box)) {
    btn.onclick = guard(() => openReviewedFile(btn.dataset.bfile, btn.dataset.ref));
  }
  for (const btn of $$("[data-bsha]", box)) {
    btn.onclick = () => {
      history.replaceState(null, "", `#${encodeURIComponent(S.pid)}:history`);
      switchTab("history", btn.dataset.bsha);
    };
  }
}

const loadBoard = guard(async () => {
  if (!S.pid) return;
  await refreshBoardSummary(S.pid);
});
if ($("#board-refresh")) $("#board-refresh").onclick = loadBoard;
if ($("#board-copy-path")) $("#board-copy-path").onclick = guard(async () => {
  if (S.boardPath) { await navigator.clipboard.writeText(S.boardPath); toast("已复制留言板文件路径"); }
});

/* ------------------------------------------------------------ history */

const historyPageSize = 80;
let historyPage = null, historyRequest = 0, historyActivity = false;
function showHistoryMode(activity) {
  historyActivity = activity;
  $("#hist-ref").hidden = activity;
  $("#hist-scope").hidden = !activity;
  $("#hist-activity").textContent = activity ? "分支历史" : "提交轨迹";
  $("#hist-activity").setAttribute("aria-pressed", String(activity));
}
const loadHistory = guard(async (focusSha = null, offset = 0, revision = null, activity = false) => {
  const request = ++historyRequest;
  showHistoryMode(activity);
  if (!activity && focusSha) selectRevision($("#hist-ref"), focusSha);
  const pid = S.pid, ref = $("#hist-ref").value;
  $("#hist-detail").replaceChildren();
  $("#hist-list").replaceChildren();
  $("#hist-pages").hidden = true;
  if (!S.proj?.gitInfo.git) { $("#hist-list").innerHTML = `<div class="note muted" style="padding:12px">非 git 仓库</div>`; return; }
  if (activity) return commitActivity.project(pid, request, focusSha);
  const branch = S.proj.gitInfo.branches.find((b) => b.name === ref);
  const page = await api(`projects/${pid}/log?` + qs({ ref: revision || branch?.ref || ref || "HEAD", pageSize: historyPageSize, offset }));
  if (pid !== S.pid || request !== historyRequest || ref !== $("#hist-ref").value) return;
  const log = page.commits;
  historyPage = { pid, ref, offset, revision: page.revision };
  $("#hist-pages").hidden = !offset && !page.hasMore;
  $("#hist-prev").disabled = !offset;
  $("#hist-next").disabled = !page.hasMore;
  $("#hist-range").textContent = log.length ? `${offset + 1}–${offset + log.length}` : "";
  const list = $("#hist-list");
  list.innerHTML = log.length ? "" : `<div class="note muted" style="padding:12px">还没有提交</div>`;
  for (const c of log) {
    const refs = c.refs ? c.refs.split(", ").map((r) => `<span class="ref-chip${r.startsWith("HEAD") ? " head" : ""}">${esc(r.replace("HEAD -> ", "HEAD → "))}</span>`).join("") : "";
    const note = S.boardBySha?.get(c.sha);
    const goalChip = note?.goal && note.goal !== c.subject ? `<div class="refs"><span class="hist-goal-chip" title="协作留言目标：${esc(note.goal)}">🤖 ${esc(note.goal)}</span></div>` : "";
    const row = h("div", { className: "row commit-row" },
      `<div>${esc(c.subject)}</div><div class="sub"><span class="sha">${c.short}</span> · ${esc(c.author)} · ${esc(c.when)}</div>` +
      (refs ? `<div class="refs">${refs}</div>` : "") + goalChip);
    row.dataset.sha = c.sha;
    row.onclick = guard(async () => {
      $$("#hist-list .row").forEach((r) => r.classList.remove("sel")); row.classList.add("sel");
      const d = await api(`projects/${pid}/commit?` + qs({ sha: c.sha, fileLimit: 0 }));
      if (pid !== S.pid || !row.isConnected || !row.classList.contains("sel")) return;
      const who = d.author.replace(/\s*<.*>$/, "");
      const boardGoal = S.boardBySha?.get(c.sha)?.goal;
      $("#hist-detail").innerHTML = `<div class="commit-meta"><div class="commit-top">${avatar({ id: who, name: who })}<div><h4>${esc(d.message)}</h4>` +
        `<div class="muted">${esc(d.author)} · ${esc(d.date)}</div></div></div>` +
        (boardGoal ? `<div class="rv-goal" style="margin-top:10px">${ico("board")}<div><b>协作留言目标</b><div>${esc(boardGoal)}</div></div></div>` : "") +
        `<div class="commit-nums"><span class="sha">${d.sha.slice(0, 12)}</span><span>${d.fileCount} 个文件</span><span class="plus">+${d.added}</span><span class="minus">−${d.deleted}</span></div></div>` + renderDiff(d.diff, d.truncated);
    });
    list.append(row);
  }
  const targetRow = focusSha ? list.querySelector(`.row[data-sha="${CSS.escape(focusSha)}"]`) : list.querySelector(".row");
  targetRow?.click();
  if (focusSha) targetRow?.scrollIntoView({ block: "center" });
});

/* ------------------------------------------------------------ run */

const fullChecks = new Map();
const pendingRuns = new Map();
const pendingWatch = new Set();

function runState(r) {
  if (r.state === "failed") return r.code === 0 ? "结束时有错误 · 退出码 0" : `运行失败 · 退出码 ${r.code}`;
  return { running: "运行中", stopped: "已手动停止", completed: "正常结束", timeout: "达到观察时限，已停止" }[r.state];
}

function resetActivity() {
  S.activity = { runId: null, next: 0, live: null };
  for (const id of ["console", "run-problems", "run-state", "check-state", "cnt-run", "cnt-problems"]) {
    $("#" + id).replaceChildren();
  }
  delete $("#console").dataset.ended;
  $("#btn-run span").textContent = "运行";
  $("#btn-stop").disabled = true;
  $("#btn-run").disabled = true;
  $("#run-state").textContent = pendingRuns.get(S.pid) || "";
  $("#watch-toggle").checked = false;
  $("#watch-toggle").disabled = pendingWatch.has(S.pid);
  renderChecks();
}

async function pollRun() {
  const view = S.activity, pid = S.pid;
  if (!S.proj || view.runPoll || pendingRuns.has(pid)) return;
  const token = view.runPoll = Symbol();
  let r;
  try {
    r = await api(`projects/${pid}/run?` + qs({ from: view.next, id: view.runId, tail: 500,
      problemsVersion: view.problemsVersion }));
  } catch {
    if (view === S.activity && token === view.runPoll) {
      $("#run-state").textContent = "运行状态暂不可用，正在重试";
      $("#btn-stop").disabled = $("#btn-run").disabled = true;
    }
    return;
  } finally {
    if (view.runPoll === token) view.runPoll = null;
    else r = null;
  }
  if (!r || view !== S.activity || pid !== S.pid) return;
  const con = $("#console");
  const atBottom = con.scrollHeight - con.scrollTop - con.clientHeight < 40;
  if (r.id !== view.runId) {
    view.runId = r.id; view.next = 0; con.replaceChildren(); delete con.dataset.ended;
    if (r.id) con.append(h("div", { className: "sys", textContent: `$ ${r.command}` }));
  }
  if (r.from > view.next) con.append(h("div", { className: "sys", textContent: `— 已跳过较早的 ${r.from - view.next} 行，显示最近输出 —` }));
  const frag = document.createDocumentFragment();
  for (const ln of r.lines.slice(-5000)) frag.append(h("div", { className: ln.err ? "e" : "", textContent: ln.t || " " }));
  con.append(frag);
  while (con.childElementCount > 5000) con.firstChild.remove();
  view.next = r.next;
  $("#btn-run").disabled = false;
  $("#btn-stop").disabled = !r.running;
  $("#btn-run span").textContent = r.running ? "重新运行" : "运行";
  const problems = r.problems ?? view.runProblems ?? [];
  const errs = problems.filter((p) => p.severity === "error").length;
  $("#cnt-run").textContent = r.running ? "运行中" : errs || "";
  $("#cnt-run").classList.toggle("err", !r.running && errs > 0);
  $("#cnt-run").classList.toggle("live", r.running);
  const project = S.reg.projects.find((p) => p.id === pid);
  const failed = r.state === "failed";
  const refreshStats = view.run?.failed !== failed || view.run?.command !== r.command || view.run?.code !== r.code;
  view.run = { failed, command: r.command, code: r.code };
  if (project && project.running !== r.running) { project.running = r.running; renderStats(); renderSidebar(); }
  else if (refreshStats) renderStats();
  if (r.id) {
    const dur = ((r.ended || Date.now() / 1000) - r.started).toFixed(1);
    const state = runState(r);
    const color = r.running ? "run" : r.stopped ? "stopped" : failed ? "fail" : "ok";
    $("#run-state").innerHTML = `<span class="state-pill ${color}">${state} · ${dur}s</span>`;
    if (r.omittedProblems) $("#run-state").append(` · 已省略 ${r.omittedProblems} 条诊断输出`);
    if (!r.running && con.dataset.ended !== r.id) {
      con.dataset.ended = r.id;
      con.append(h("div", { className: "sys", textContent: `— ${state} —` }));
    }
  } else $("#run-state").textContent = "尚未运行";
  if (atBottom) con.scrollTop = con.scrollHeight;
  if (view.problemRun !== r.id || view.problemsVersion !== r.problemsVersion) {
    view.problemRun = r.id;
    view.problemsVersion = r.problemsVersion;
    view.runProblems = problems;
    renderProblemList($("#run-problems"), problems, true);
    renderChecks();
  }
}

const changeRun = guard(async (action) => {
  const view = S.activity, project = S.proj;
  if (!project || pendingRuns.has(project.id) || (action === "run" && $("#btn-run").disabled)) return;
  const command = $("#run-cmd").value.trim();
  if (action === "run" && !command) { $("#run-cmd").focus(); return toast("请选择或填写运行命令", true); }
  if (action === "stop" && !view.runId) return;
  view.runPoll = null;
  $("#btn-run").disabled = $("#btn-stop").disabled = true;
  $("#run-state").textContent = action === "stop" ? "正在停止…" : view.runId ? "正在启动新任务…" : "正在启动…";
  pendingRuns.set(project.id, $("#run-state").textContent);
  try {
    const save = action === "run" && command !== project.run && confirm(`把「${command}」保存为该项目的默认运行命令？`);
    const result = await api(`projects/${project.id}/${action}`, action === "stop" ? { id: view.runId } : { command, previousId: view.runId });
    if (result.ok === false) throw new Error(result.message);
    if (save) {
      await api(`projects/${project.id}/update`, { run: command }); project.run = command;
    }
  } catch (e) { toast(`${project.name}：${e.message}`, true); }
  finally {
    pendingRuns.delete(project.id);
    if (project.id === S.pid) await pollRun();
  }
});

/* ------------------------------------------------------------ problems */

async function pollProblems() {
  const view = S.activity, pid = S.pid;
  if (!S.proj || view.watchPoll || pendingWatch.has(pid)) return;
  const token = view.watchPoll = Symbol();
  try {
    const live = await api(`projects/${pid}/problems?` + qs({ id: view.live?.id, version: view.live?.version }));
    if (view !== S.activity || pid !== S.pid || view.watchPoll !== token) return;
    if (!live.problems) live.problems = view.live?.problems || [];
    const changed = !view.live || live.id !== view.live.id || live.version !== view.live.version || live.state !== view.live.state || view.watchError;
    view.live = live; view.watchError = false;
    $("#watch-toggle").checked = live.state !== "off";
    if (changed) renderChecks();
  } catch {
    if (view === S.activity && view.watchPoll === token) {
      view.watchError = true;
      renderChecks();
    }
  } finally { if (view.watchPoll === token) view.watchPoll = null; }
}

function renderChecks() {
  const live = S.activity.live, full = fullChecks.get(S.pid);
  const state = live?.state;
  const result = full?.result;
  let status = "";
  if (S.activity.watchError) status = "实时检查状态暂不可用";
  else if (state === "watching") status = `实时检查中 · 最近 ${new Date(live.checkedAt * 1000).toLocaleTimeString()}`;
  else if (state === "starting" || state === "checking") status = "正在检查文件…";
  else if (state?.startsWith("error:")) status = "实时检查失败：" + state.slice(6);
  if (live?.skipped) status += ` · 已跳过 ${live.skipped} 个文件`;
  $("#check-state").textContent = status;
  $("#full-state").textContent = full?.busy ? "正在完整检查…" : full?.error || (result ?
    [`内置检查 ${result.files} 个文件`, result.commandRan ? "已执行项目检查命令" : "", result.note, `${result.seconds}s`].filter(Boolean).join(" · ") : "");
  $("#btn-check").disabled = !!full?.busy;
  $("#check-output").hidden = !result?.output;
  $("#check-output").textContent = result?.output || "";
  const probs = state && state !== "off" ? [...live.problems, ...(result?.problems || []).filter(p => p.source === "check")] : result?.problems || [];
  setProblems([...probs, ...(S.activity.runProblems || [])]);
}

function setProblems(probs) {
  const before = JSON.stringify(S.problems);
  S.problems = probs;
  const errs = probs.filter((p) => p.severity === "error").length;
  $("#cnt-problems").textContent = probs.length ? errs || probs.length : "";
  $("#cnt-problems").classList.toggle("err", errs > 0);
  if (S.proj) renderStats();
  if (S.tab === "problems") renderProblems();
  if (before !== JSON.stringify(probs)) {
    renderTree();
    if (S.openFile && !S.editing && !S.fileRef && S.fileContent != null) renderCode($("#viewer"), S.fileContent, S.openFile, S.openLine);
  }
}

function renderProblems() { renderProblemList($("#problems"), S.problems, false); }

function renderProblemList(el, probs, compact) {
  if (!probs.length) {
    const live = S.activity.live, full = fullChecks.get(S.pid);
    const checked = !full?.busy && !full?.error && !S.activity.watchError &&
      ((live?.state === "watching" && live.files > 0 && !live.skipped) || (full?.result?.ok === true && (live?.state === "off" || full.result.commandRan)));
    const hint = checked ? "" : full?.busy || ["starting", "checking"].includes(live?.state) ? "检查中…" :
      S.activity.watchError || full?.error || live?.state?.startsWith("error:") ? "检查结果暂不可用" :
      live?.state === "watching" && live.skipped ? "部分文件已跳过，可运行项目检查命令。" :
      live?.state === "watching" && !live.files ? "当前没有已通过内置检查的文件，可配置项目检查命令。" :
      full?.result?.ok === null ? "尚无检查结论" : "打开「实时检查」或点「完整检查」";
    el.innerHTML = compact ? "" : `<div class="ok-msg">${checked ? ico("check") + "<b>没有发现问题</b>" : ""}<span class="hint">${hint}</span></div>`;
    return;
  }
  el.innerHTML = "";
  let rendered = 0;
  function appendPage() {
    const frag = document.createDocumentFragment(), end = Math.min(rendered + 200, probs.length);
    for (; rendered < end; rendered++) {
      const p = probs[rendered];
      const row = h("div", { className: "prob " + p.severity },
        `<span class="sev ${p.severity}">${p.severity === "error" ? "✗" : "!"}</span><span class="loc">${esc(p.file || "(项目)")}${p.line ? ":" + p.line : ""}</span><span>${esc(p.message)}</span><span class="src">${esc(p.source)}</span>`);
      if (p.file) row.onclick = () => { switchTab("source"); if (S.fileRef) { S.fileRef = ""; $("#src-ref").value = ""; loadFiles(); } openFile(p.file, p.line); };
      frag.append(row);
    }
    if (rendered < probs.length) {
      const more = h("button", { type: "button", className: "ghost small", textContent: `显示更多（剩余 ${probs.length - rendered} 条）` });
      more.onclick = () => { more.remove(); appendPage(); };
      frag.append(more);
    }
    el.append(frag);
  }
  appendPage();
}

/* ------------------------------------------------------------ dialogs */

for (const cancel of $$("[data-dlg-cancel]")) cancel.onclick = () => $("#dlg").close("cancel");

function dialog(title, bodyHtml, okText = "确定", wire) {
  return new Promise((resolve) => {
    const dlg = $("#dlg");
    $("#dlg-title").textContent = title;
    $("#dlg-body").innerHTML = bodyHtml;
    $("#dlg-ok").textContent = okText;
    $("#dlg-ok").disabled = !okText;
    $("#dlg-ok").hidden = !okText;
    wire?.($("#dlg-body"));
    dlg.onclose = () => resolve(dlg.returnValue === "ok" ? $("#dlg-body") : null);
    dlg.returnValue = "";
    dlg.showModal();
  });
}
const groupOptions = (sel) => S.reg.groups.map((g) => `<option value="${esc(g.id)}" ${g.id === sel ? "selected" : ""}>${esc(g.name)}</option>`).join("") + `<option value="__new">＋ 新建分组…</option>`;
async function resolveGroup(val, newName) {
  if (val !== "__new") return val;
  if (!newName) throw new Error("请填写新分组名");
  return (await api("groups", { name: newName })).id;
}
const groupField = (sel) => `<label class="field">分组<select name="group">${groupOptions(sel)}</select></label><label class="field" data-newgroup hidden>新分组名<input name="newgroup" placeholder="例如：Forge 全家桶"></label>`;
const wireGroup = (b) => { b.querySelector("[name=group]").onchange = (e) => (b.querySelector("[data-newgroup]").hidden = e.target.value !== "__new"); };

const folderField = (label, value = "") => `<label class="field">${label}<span class="row-inline"><input name="path" required value="${esc(value)}" placeholder="C:\\Users\\…\\my-project"><button type="button" class="ghost" data-browse>浏览…</button></span></label>`;
const wireBrowse = (b) => {
  b.querySelector("[data-browse]").onclick = guard(async () => {
    const r = await api("pick-folder", { title: "选择文件夹" });
    if (r.path) b.querySelector("[name=path]").value = r.path;
  });
};

const addDialog = guard(async () => {
  const b = await dialog("添加项目", `${folderField("项目目录")}${groupField("default")}<label class="field">显示名（可选）<input name="name"></label>`, "添加", (x) => { wireGroup(x); wireBrowse(x); });
  if (!b) return;
  const group = await resolveGroup(b.querySelector("[name=group]").value, b.querySelector("[name=newgroup]").value.trim());
  const p = await api("projects", { path: b.querySelector("[name=path]").value.trim(), group, name: b.querySelector("[name=name]").value.trim() || undefined });
  await loadRegistry(); await selectProject(p.id); toast(`已添加 ${p.name}`);
});

const scanDialog = guard(async () => {
  const pick = await dialog("扫描目录", folderField("在这个目录下查找项目（向下 2 层）", localStorage.hubScanRoot || ""), "扫描", wireBrowse);
  if (!pick) return;
  const root = pick.querySelector("[name=path]").value.trim();
  if (!root) return;
  localStorage.hubScanRoot = root;
  toast("扫描中…");
  const found = await api("scan?" + qs({ root, depth: 2 }));
  if (!found.length) return toast("没找到项目（含 .git / package.json / pyproject.toml 等的目录）", true);
  const rows = found.map((f, i) => `<label><input type="checkbox" data-i="${i}" ${f.registered ? "disabled checked" : ""}>${esc(f.name)} <span class="muted">${esc(f.kind.join(" "))}</span><span class="path" title="${esc(f.path)}">${esc(f.path)}</span></label>`).join("");
  const hasNew = found.some((f) => !f.registered);
  const hint = hasNew ? "勾选要登记的项目（已登记的置灰）。" : "这些项目都已登记。";
  const b = await dialog(`找到 ${found.length} 个项目`, `<p class="hint">${hint}</p><div class="scan-list">${rows}</div>${hasNew ? groupField("default") : ""}`, hasNew ? "添加所选" : "关闭", (el) => {
    if (!hasNew) return;
    wireGroup(el);
    const update = () => { $("#dlg-ok").disabled = !el.querySelector("input[data-i]:checked:not(:disabled)"); };
    el.querySelector(".scan-list").onchange = update;
    update();
  });
  if (!b || !hasNew) return;
  const picks = $$("input[data-i]:checked:not(:disabled)", b).map((x) => found[+x.dataset.i]);
  const groupId = b.querySelector("[name=group]").value;
  const target = groupId === "__new" ? { group: b.querySelector("[name=newgroup]").value.trim() } : { groupId };
  const { added } = await api("scan", { paths: picks.map((f) => f.path), ...target });
  await loadRegistry(); toast(`新增 ${added.length} 个项目` + (added.length < picks.length ? `，${picks.length - added.length} 个已登记` : ""));
});

const groupDialog = guard(async () => {
  const b = await dialog("新建分组", `<label class="field">分组名<input name="name" required placeholder="相关项目放一起，例如：Forge 全家桶"></label><label class="field">颜色<input type="color" name="color" value="#6d8cff"></label>`, "创建");
  if (!b) return;
  await api("groups", { name: b.querySelector("[name=name]").value.trim(), color: b.querySelector("[name=color]").value });
  await loadRegistry();
});

const editGroup = guard(async (g) => {
  const b = await dialog(`分组：${g.name}`, `<label class="field">分组名<input name="name" value="${esc(g.name)}"></label><label class="field">颜色<input type="color" name="color" value="${esc(g.color)}"></label><label><input type="checkbox" name="del"> 删除分组（项目移回「未分组」）</label>`, "保存");
  if (!b) return;
  await api(`groups/${g.id}`, b.querySelector("[name=del]").checked ? { delete: true } : { name: b.querySelector("[name=name]").value.trim(), color: b.querySelector("[name=color]").value });
  await loadRegistry();
});

const settingsDialog = guard(async () => {
  const p = S.proj;
  const initialGroup = p.group;
  const f = (k, label, ph = "") => `<label class="field">${label}<input name="${k}" value="${esc(p[k] || "")}" placeholder="${esc(ph)}"></label>`;
  const b = await dialog(`项目设置：${p.name}`,
    f("name", "显示名") + groupField(p.group) + f("run", "运行命令", "python main.py / npm run dev") +
    f("check", "检查命令（可选，完整检查时运行；输出中的 文件:行 会被解析）", "npx tsc --noEmit / pytest -x -q") +
    f("preview", "预览入口（相对路径的 HTML，可选）", "index.html") + f("description", "备注") +
    `<label><input type="checkbox" name="remove"> 从仓库移除（只移除登记，不删除文件）</label>`, "保存", wireGroup);
  if (!b) return;
  const v = (k) => b.querySelector(`[name=${k}]`).value.trim();
  if (b.querySelector("[name=remove]").checked) {
    if (!canLeaveFile()) return;
    await api(`projects/${p.id}/remove`, {});
    if (S.pid === p.id) {
      resetViewer(); S.pid = null; S.proj = null; location.hash = ""; $("#project").hidden = true;
    }
    await loadRegistry(); return;
  }
  const changes = { name: v("name"), run: v("run"), check: v("check"), preview: v("preview"), description: v("description") };
  if (v("group") !== initialGroup) changes.groupId = await resolveGroup(v("group"), v("newgroup"));
  await api(`projects/${p.id}/update`, changes);
  delete $("#run-cmd").dataset.touched;
  await loadRegistry(); await refreshProject();
});

async function agentHelp() {
  const pid = S.pid ? "id:" + S.pid : "<项目>";
  const quoted = (value) => "'" + value.replaceAll("'", "''") + "'";
  let command = S.cfg.cliCommand;
  if (!command) {
    // An already running 1.5.x server can serve new static files after a source update.
    const config = await api("mcp-config?workflow=1");
    const entry = JSON.parse(config.json).mcpServers["project-hub-workflow"];
    if (entry?.args?.slice(-2).join(" ") !== "mcp --workflow") throw new Error("请重启 Project Hub 后再复制开发配置。");
    command = [entry.command, ...entry.args.slice(0, -2)];
  }
  const [program, ...args] = command;
  const cli = "& $hubProgram @hubArgs";
  const snippet = `$hubProgram = ${quoted(program)}
$hubArgs = @(${args.map(quoted).join(", ")})
${cli} find "关键词" --json
${cli} activity ${S.pid ? quoted(pid) : "--all"} --limit 10 --json
# 核实发布标签时，使用轨迹中的标签名和完整 SHA
# ${cli} remote-status ${quoted(pid)} --remote origin --tag '标签名' --expect-sha '提交 SHA' --expect-tag-object '标签对象编号' --json
$agentBranch = 'agent/feature-x'
# 开始编辑前，记下目标分支（新分支则取建分支基准）的完整 SHA
$start = ${cli} status '${pid.replaceAll("'", "''")}' --change-limit 0 --json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$start.git) { throw "请先核对登记项目和 Git 工作树" }
$target = $start.branches | Where-Object { $_.ref -ceq "refs/heads/$agentBranch" }
$baseSha = if ($target) { $target.fullSha } else { $start.headSha }
$baseline = @()
if ($baseSha) { $baseline = @('--expect-head', $baseSha) }

# 1. 提交到指定分支。为本次任务保存编号；断线后使用原编号和原参数重试。
$requestId = [guid]::NewGuid().ToString('N')
$commit = ${cli} commit '${pid.replaceAll("'", "''")}' -b $agentBranch -m "feat: 说明" --goal "本次改动目标" @baseline --request-id $requestId --if-changed [文件...] --json | ConvertFrom-Json
if ($commit.status -eq 'no_changes') { $commit.message; return }
if (!$commit.sha) { $commit | ConvertTo-Json -Depth 8; throw "请先核对提交回执" }

# 2. 预演推送：一次返回 preflight 变更摘要、未提交提醒、GitHub 鉴权就绪状态与完整审核链接
$plan = $commit.nextPreviewArguments
if (!$plan) { throw $commit.nextPreviewHint }
# 任务指定远端或目标分支时，在 push 命令中加上 --remote 和 --to
$preview = ${cli} push $plan.project -b $plan.branch --dry-run --expect-sha $plan.expectedSha --json | ConvertFrom-Json
if (!$preview.previewId) { $preview | ConvertTo-Json -Depth 8; throw "请核对预演回执" }
if ($preview.reviewUrl) {
  $preview.reviewUrl
} elseif ($preview.desktopArguments) {
  "在同一 PowerShell 中打开审核页"
  # ${cli} desktop --open $preview.desktopArguments[-1]
}
$preview.preflight

# 3. 阻塞等待人工在桌面端「确认推送 / 退回意见」（避免轮询空转）
$review = ${cli} push-review '${pid.replaceAll("'", "''")}' --preview-id $preview.previewId --status-only --wait 60 --json | ConvertFrom-Json

# 4. 若用户已授权 Agent 直接推送，可凭预演编号正式执行：
# ${cli} push '${pid.replaceAll("'", "''")}' --preview-id $preview.previewId --json

# 5. 遇到 non_fast_forward 时，核对回执中的 recovery.arguments
# 用其中的 project、branch、remote、fromBranch、expectedSha、expectedDestination 同步
# 同步成功后用返回的 nextPreviewArguments 重新预演

# 6. 语法/静态检查与限时运行诊断
${cli} check '${pid.replaceAll("'", "''")}'
${cli} run '${pid.replaceAll("'", "''")}' --timeout 20`;
  dialog("给 Agent 的用法（PowerShell / MCP）",
    `<p class="hint">使用 <code>hub_activity</code> 查看跨工作树提交和预演回执，使用 <code>hub_remote_status</code> 单独核实远端。正式推送需预演编号，GitHub 的 Agent 权限在「GitHub」设置中管理。</p>` +
    `<button type="button" class="ghost small" data-copy-workflow>${ico("copy", "sm")}复制开发连接 MCP 配置</button>` +
    `<pre id="agent-help-pre">${esc(snippet)}</pre>` +
    `<div style="display:flex;align-items:center;justify-content:space-between;margin-top:8px"><span class="hint">详细协议与错误恢复约定见仓库内的 AGENTS.md。</span><button type="button" class="ghost small" data-copy-agent>${ico("copy", "sm")}复制命令模板</button></div>`,
    "", (el) => {
      el.querySelector("[data-copy-workflow]").onclick = guard(async () => {
        const config = await api("mcp-config?workflow=1");
        await navigator.clipboard.writeText(config.json);
        toast("已复制当前登记库的开发连接 JSON");
      });
      el.querySelector("[data-copy-agent]").onclick = guard(async () => { await navigator.clipboard.writeText(snippet); toast("已复制 Agent 命令模板"); });
    });
}

/* ------------------------------------------------------------ wiring */

$("#search").oninput = () => filterSidebar();
$("#btn-add").onclick = $("#btn-add2").onclick = addDialog;
$("#btn-scan").onclick = $("#btn-scan2").onclick = scanDialog;
$("#btn-group").onclick = groupDialog;
$("#btn-agent").onclick = guard(agentHelp);
$("#btn-settings").onclick = settingsDialog;
$$("#tabs button").forEach((b) => (b.onclick = () => {
  if (b.dataset.tab === "push" && S.tab === "push") return loadPushReview(reviewToken);
  history.replaceState(null, "", `#${encodeURIComponent(S.pid)}:${b.dataset.tab}`);
  switchTab(b.dataset.tab);
}));
$$("[data-open]").forEach((b) => (b.onclick = guard(() => api(`projects/${S.pid}/open`, { target: b.dataset.open }))));
$("#btn-file-code").onclick = guard(() => api(`projects/${S.pid}/open`, { target: "vscode", file: S.openFile, line: S.openLine || 1 }));
$("#btn-preview").onclick = guard(() => api(`projects/${S.pid}/preview`, {}));
$("#btn-file-preview").onclick = guard(() => api(`projects/${S.pid}/preview`, { file: S.openFile }));
$("#src-filter").oninput = () => {
  clearTimeout(fileFilterTimer);
  fileRequest++;
  $("#file-pages").hidden = true;
  $("#tree").textContent = "正在筛选文件…";
  fileFilterTimer = setTimeout(guard(() => loadFiles(0, true)), 160);
};
$("#file-prev").onclick = guard(() => loadFiles(Math.max(0, S.filePage.offset - FILE_PAGE_SIZE), true));
$("#file-next").onclick = guard(() => loadFiles(S.filePage.nextOffset, true));
$("#src-ref").onchange = guard(async (e) => {
  if (!canLeaveFile()) { e.target.value = S.fileRef; return; }
  S.fileRef = e.target.value; resetViewer(); S.files = []; renderTree(); await loadFiles();
});
$("#btn-edit").onclick = () => {
  S.editing = true;
  $("#editor").value = S.fileContent; S.editStart = $("#editor").value;
  $("#editor").hidden = false; $("#viewer").hidden = true;
  $("#btn-edit").hidden = true; $("#btn-save").hidden = false; $("#editor").focus();
  $("#btn-file-preview").hidden = true;
};
$("#btn-save").onclick = guard(async () => {
  if (!S.editing || S.fileRef || !S.openFile || S.saving) return;
  S.saving = true; $("#btn-save").disabled = true; $("#editor").readOnly = true;
  try {
    await api(`projects/${S.pid}/save`, { path: S.openFile, content: $("#editor").value, version: S.fileVersion });
    S.editing = false;
  } finally {
    S.saving = false; $("#btn-save").disabled = false; $("#editor").readOnly = false;
  }
  toast("已保存"); await Promise.all([openFile(S.openFile, S.openLine), refreshProject()]);
  renderTree();
});
$("#editor").onkeydown = (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); $("#btn-save").click(); }
  if (e.key === "Tab") { e.preventDefault(); document.execCommand("insertText", false, "    "); }
};
$("#chg-all").onchange = (e) => {
  const changes = S.proj.gitInfo.changes;
  S.selectedChanges = new Set(e.target.checked ? changes.map((c) => c.path) : []);
  renderChanges();
};
$("#btn-refresh-chg").onclick = guard(refreshProject);
$("#chg-prev").onclick = () => { changeOffset -= changePageSize; renderChanges(); $("#chg-list").scrollTop = 0; };
$("#chg-next").onclick = () => { changeOffset += changePageSize; renderChanges(); $("#chg-list").scrollTop = 0; };
$("#cm-branch").oninput = updateCommitHint;
const pendingCommits = new Map(), sendingCommits = new Set();
function pendingCommitState(pid) {
  if (pendingCommits.has(pid)) return pendingCommits.get(pid);
  try {
    const saved = JSON.parse(sessionStorage.getItem("hub:commit:" + pid));
    return saved?.requestId ? { body: saved } : saved;
  } catch { return null; }
}
function pendingCommit(pid) { return pendingCommitState(pid)?.body; }
function showCommitRetry(pid) {
  const button = $("#retry-commit"), saved = pendingCommitState(pid);
  $("#commit-form button[type=submit]").disabled = sendingCommits.has(pid);
  button.hidden = !saved;
  button.disabled = sendingCommits.has(pid);
  button.title = saved ? `请求编号 ${saved.body.requestId}` : "";
  const feedback = saved?.review || saved?.notice;
  $("#commit-review-reason").textContent = feedback || "";
  $("#commit-review-reason").hidden = !feedback;
  $("#finish-commit-review").hidden = !saved?.review;
  $("#finish-commit-review").disabled = sendingCommits.has(pid);
}
function savePendingCommit(pid, body, { review, notice } = {}) {
  const saved = body ? { body, review, notice } : null;
  pendingCommits.set(pid, saved);
  try {
    if (saved) sessionStorage.setItem("hub:commit:" + pid, JSON.stringify(saved));
    else sessionStorage.removeItem("hub:commit:" + pid);
  } catch { /* The current tab can still retry using its in-memory copy. */ }
  if (pid === S.pid) showCommitRetry(pid);
}
async function sendCommit(pid, body, retry = false) {
  if (!body || sendingCommits.has(pid)) return;
  sendingCommits.add(pid);
  savePendingCommit(pid, body, pendingCommitState(pid) || {});
  let r;
  try {
    r = await api(`projects/${pid}/commit`, body);
    if (r.committed && (r.requestReceiptPending || r.board?.recorded === false)) {
      const note = r.board?.recorded === false ? r.board.message : "请求回执尚待登记。";
      savePendingCommit(pid, body, { review: `已确认提交 ${r.sha}。${note} 可用原编号复核。` });
    } else {
      savePendingCommit(pid, null);
    }
  } catch (e) {
    if (e.receipt?.requiresReview) {
      const { hint, candidateSha, actualHead } = e.receipt;
      const review = [e.message, hint && !e.message.includes(hint) && hint,
        candidateSha && `原候选 ${candidateSha}`, actualHead && `当前分支 ${actualHead}`];
      savePendingCommit(pid, body, { review: review.filter(Boolean).join(" ") });
    } else if (e.receipt?.reason === "reflog_not_current") {
      const { actualHead, visibleReflogHead } = e.receipt;
      savePendingCommit(pid, body, { notice: `${e.message} 当前分支 ${actualHead}，引用日志 ${visibleReflogHead}。` });
    } else if (e.receipt?.reason === "target_advanced_again") {
      savePendingCommit(pid, body, { notice: `${e.message} 当前分支 ${e.receipt.actualHead}。` });
    } else if (e.receipt && e.receipt.code !== "commit_outcome_unknown" && !e.receipt.retryWithSameRequestId) {
      savePendingCommit(pid, null);
    }
    throw e;
  } finally {
    sendingCommits.delete(pid);
    if (pid === S.pid) showCommitRetry(pid);
  }
  if (pid !== S.pid) return;
  if (r.status === "no_changes") { toast(r.message); await refreshProject(); return; }
  let action = r.replayed || r.recovered ? "已核实提交" : "已提交到";
  if (r.originalCandidateSha && !r.replayed) action = "已将原改动补交到";
  toast(`${action} ${r.branch || "分离的 HEAD"} · ${r.sha.slice(0, 8)}`);
  if (r.nextPreviewHint) toast(r.nextPreviewHint);
  if (r.board?.recorded === false) toast(r.board.message, true);
  refreshBoardSummary(pid);
  if (!retry) {
    $("#cm-msg").value = ""; if ($("#cm-goal")) $("#cm-goal").value = ""; S.selectedChanges = null;
  }
  await refreshProject(); $("#chg-diff").innerHTML = "";
}
$("#retry-commit").onclick = guard(() => sendCommit(S.pid, pendingCommit(S.pid), true));
$("#finish-commit-review").onclick = () => {
  if (pendingCommitState(S.pid)?.review && !sendingCommits.has(S.pid)) {
    savePendingCommit(S.pid, null);
    toast("已结束此页重试，仓库保留原请求记录。");
  }
};
$("#commit-form").onsubmit = guard(async (e) => {
  e.preventDefault();
  if (pendingCommit(S.pid)) return toast("请先用原编号核对上次提交。", true);
  const files = S.proj.gitInfo.changes.filter(isChangeSelected)
    .flatMap((c) => c.index === "R" && c.orig ? [c.orig, c.path] : [c.path]);
  if (!files.length) return toast("没有勾选文件", true);
  const pid = S.pid;
  const goal = $("#cm-goal")?.value.trim() || undefined;
  const gi = S.proj.gitInfo;
  const branch = $("#cm-branch").value.trim() || (gi.branch === "(detached)" ? "" : gi.branch);
  const target = gi.branches.find((item) => item.ref === "refs/heads/" + branch);
  const body = { branch, message: $("#cm-msg").value, files, goal, requestId: crypto.randomUUID(),
    expectedHead: target?.fullSha || gi.headSha || undefined, ifChanged: true };
  try {
    await sendCommit(pid, body);
  } catch (err) {
    if (err.receipt?.code !== "git_identity_required" || err.receipt.committed !== false ||
        pid !== S.pid || S.tab !== "changes" || pendingCommit(pid) || $("#dlg").open) throw err;
    const fields = await dialog("填写本次提交的身份",
      `<p>Git 还没有完整的提交身份。将提交到 <strong>${esc(branch || "当前分支")}</strong>。</p>
       <label class="field">姓名<input name="authorName" required autofocus pattern="[^&lt;&gt;]*[^&lt;&gt;\\s][^&lt;&gt;]*" autocomplete="name"></label>
       <label class="field">邮箱<input name="authorEmail" required type="email" autocomplete="email"></label>
       <p class="hint">推送后，仓库读者可见姓名和邮箱。本次填写不会修改 Git 配置。</p>`,
      "确认身份并提交");
    if (!fields || pid !== S.pid || S.tab !== "changes" || pendingCommit(pid)) return;
    const author = `${$('[name="authorName"]', fields).value.trim()} <${$('[name="authorEmail"]', fields).value.trim()}>`;
    // The original request was definitively rejected. New arguments need a new ID.
    await sendCommit(pid, { ...body, author, requestId: crypto.randomUUID() });
  }
});
$("#btn-git-init").onclick = guard(async () => { await api(`projects/${S.pid}/git-init`, {}); await refreshProject(); toast("已初始化 git 仓库"); });
$("#hist-ref").onchange = () => loadHistory();
$("#hist-activity").onclick = () => {
  history.replaceState(null, "", "#" + encodeURIComponent(S.pid) + ":history" + (historyActivity ? "" : ":activity"));
  loadHistory(null, 0, null, !historyActivity);
};
$("#hist-refresh").onclick = () => loadHistory(null, 0, null, historyActivity);
$("#home-activity").onclick = guard(commitActivity.catalog);
$("#activity-close").onclick = () => $("#activity-dialog").close();
$("#hist-prev").onclick = () => loadHistory(null, historyPage.offset - historyPageSize, historyPage.revision);
$("#hist-next").onclick = () => loadHistory(null, historyPage.offset + historyPageSize, historyPage.revision);
$("#run-cmd").oninput = (e) => (e.target.dataset.touched = "1");
$("#run-cmd").onkeydown = (e) => { if (e.key === "Enter") changeRun("run"); };
$("#btn-run").onclick = () => changeRun("run");
$("#btn-stop").onclick = () => changeRun("stop");
if ($("#btn-copy-log")) $("#btn-copy-log").onclick = guard(async () => {
  await navigator.clipboard.writeText($("#console").innerText || "");
  toast("已复制终端输出");
});
if ($("#btn-clear-log")) $("#btn-clear-log").onclick = () => { $("#console").replaceChildren(); };
$("#watch-toggle").onchange = guard(async (e) => {
  const view = S.activity, project = S.proj, on = e.target.checked;
  if (!project || pendingWatch.has(project.id)) return;
  pendingWatch.add(project.id); view.watchPoll = null;
  $("#watch-toggle").disabled = true;
  try { await api(`projects/${project.id}/watch`, { on }); }
  catch (err) { toast(`${project.name}：${err.message}`, true); }
  finally {
    pendingWatch.delete(project.id);
    if (S.pid === project.id) {
      $("#watch-toggle").disabled = false;
      await pollProblems();
    }
    await loadRegistry();
  }
});
$("#btn-check").onclick = guard(async () => {
  const pid = S.pid;
  if (!pid || fullChecks.get(pid)?.busy) return;
  const full = { busy: true };
  fullChecks.set(pid, full); renderChecks();
  try { full.result = await api(`projects/${pid}/check`, {}); }
  catch (e) { full.error = "完整检查失败：" + e.message; }
  finally {
    full.busy = false;
    if (pid === S.pid) renderChecks();
  }
});

// Keep at most one periodic request of each kind outstanding. Resume on return to the window.
function pollVisible(interval, read) {
  let busy = false;
  async function tick() {
    if (document.hidden || busy) return;
    busy = true;
    try { await read(); }
    catch { /* Retry on the next tick. */ }
    finally { busy = false; }
  }
  setInterval(tick, interval);
  document.addEventListener("visibilitychange", tick);
}
pollVisible(800, () => S.proj && (S.tab === "run" || !$("#btn-stop").disabled) && pollRun());
pollVisible(1200, () => S.proj && (S.tab === "problems" || $("#watch-toggle").checked || S.activity.watchError) && pollProblems());
pollVisible(5000, () => loadRegistry());
pollVisible(4000, () => S.pid && S.tab === "changes" && document.hasFocus() && refreshProject());

// deep links: #<project>[:<tab>[:<file>]]   e.g. #py-tool:source:main.py
async function openFromHash() {
  const hash = location.hash;
  const [pid, tab, ...file] = decodeURIComponent(hash.slice(1)).split(":");
  if (!pid || !S.reg.projects.some((p) => p.id === pid)) return false;
  const opening = pid !== S.pid;
  if (opening) {
    await selectProject(pid, !!tab);
    if (pid !== S.pid || location.hash !== hash) return false;
  }
  if (tab === "history" && file[0] === "activity") {
    switchTab("history", { activity: true, sha: file[1] || null });
  } else if (tab === "push") switchTab(tab, file[0] || null);
  else if (tab && (opening || tab !== S.tab)) switchTab(tab);
  if (opening && tab) await loadFiles();
  if (tab !== "push" && tab !== "history" && file.length && pid === S.pid && location.hash === hash) await openFile(file.join(":"));
  return true;
}
window.addEventListener("hashchange", guard(openFromHash));
window.addEventListener("beforeunload", (ev) => {
  if (S.editing && $("#editor").value !== S.editStart) { ev.preventDefault(); ev.returnValue = ""; }
});

guard(async () => {
  S.cfg = await api("config");
  await loadRegistry(false);
  if (!(await openFromHash())) showLanding();
})();

document.addEventListener("click", (ev) => {
  const tag = ev.target.closest?.(".tag[data-tag]");
  if (!tag) return;
  ev.stopPropagation(); ev.preventDefault();
  $("#search").value = tag.dataset.tag;
  filterSidebar(tag.dataset.tag);
  if (!$("#palette").hidden) closePalette();
  setDrawer(true);
  showSidebarFilter(true);
}, true);

/* ------------------------------------------------------------ navigation and appearance */

(function initSidebarResize() {
  const resizer = $("#sidebar-resizer");
  const saved = +localStorage.hubSideWidth;
  if (saved >= 224 && saved <= 420) document.documentElement.style.setProperty("--side-w", saved + "px");
  if (!resizer) return;
  resizer.ondblclick = () => {
    delete localStorage.hubSideWidth;
    document.documentElement.style.removeProperty("--side-w");
  };
  resizer.onmousedown = (ev) => {
    ev.preventDefault();
    resizer.classList.add("dragging");
    const onMove = (e) => {
      const w = Math.max(224, Math.min(420, e.clientX));
      document.documentElement.style.setProperty("--side-w", w + "px");
      localStorage.hubSideWidth = String(w);
    };
    const onUp = () => {
      resizer.classList.remove("dragging");
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  };
})();

// Keep the mobile navigation out of the tab order while the workspace is visible.
const compactNav = matchMedia("(max-width: 900px)");
function setDrawer(open, restore = false) {
  const visible = compactNav.matches && open;
  $("#sidebar").classList.toggle("open", visible);
  $("#nav-shade").hidden = !visible;
  $("#open-nav").setAttribute("aria-expanded", String(visible));
  $("#main").inert = $("#mobile-bar").inert = visible || !$("#palette").hidden;
  if (visible) $("#close-nav").focus();
  else if (restore && compactNav.matches) $("#open-nav").focus();
}
$("#open-nav").onclick = () => setDrawer(true);
$("#nav-shade").onclick = $("#close-nav").onclick = () => setDrawer(false, true);
$("#mobile-home").onclick = () => $("#btn-home").click();
$("#mobile-search").onclick = () => openPalette();
compactNav.addEventListener("change", () => setDrawer(false));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !$("#nav-shade").hidden && !$("#dlg").open && $("#palette").hidden)
    setDrawer(false, true);
});
function showSidebarFilter(visible) {
  $("#filter-row").hidden = !visible;
  $("#btn-filter").setAttribute("aria-expanded", String(visible));
  if (visible) $("#search").focus();
  else {
    $("#search").value = "";
    filterSidebar();
  }
}
$("#btn-filter").onclick = () => showSidebarFilter($("#filter-row").hidden);
$("#search").addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.stopPropagation();
    showSidebarFilter(false);
    $("#btn-filter").focus();
  }
});

// The landscape is rasterized once by the browser. Only the small light layer moves.
function setAmbient(on) {
  document.body.classList.toggle("fx-off", !on);
  $("#btn-fx").classList.toggle("off", !on);
  $("#btn-fx").setAttribute("aria-pressed", String(on));
}
setAmbient(localStorage.hubAmbientFx !== "0");
$("#btn-fx").onclick = () => {
  const on = document.body.classList.contains("fx-off");
  localStorage.hubAmbientFx = on ? "1" : "0";
  setAmbient(on);
};

const relTime = (ts) => {
  if (!ts) return "—";
  const d = Date.now() / 1000 - ts;
  return d < 60 ? "刚刚" : d < 3600 ? `${Math.floor(d / 60)} 分钟前` : d < 86400 ? `${Math.floor(d / 3600)} 小时前`
    : d < 86400 * 30 ? `${Math.floor(d / 86400)} 天前` : new Date(ts * 1000).toLocaleDateString();
};

/* ---------------- landing: overview dashboard (or welcome hero when nothing is registered) */
let homeLoadedAt = 0, homePending = false, homeSnapshot = "";
const remoteCells = new Map();
function showLanding(force = false) {
  const landing = !S.pid;
  if (landing) $("#opening-project").hidden = true;
  const hasProjects = S.reg.projects.length > 0;
  $("#empty").hidden = !landing || hasProjects;
  $("#home").hidden = !landing || !hasProjects;
  if (!landing || !hasProjects) return;
  if (force) loadHome();
  else if (Date.now() - homeLoadedAt > 30000 && !S.homeRows?.some((p) => p.verifying)) loadHome(!!S.homeRows);
}

// Keep slow Git scans from blocking access to the already loaded catalog.
function showCatalogWhileLoading() {
  if (S.pid || S.homeRows) return;
  renderHomeCards({ projects: S.reg.projects.length });
  renderHomeTable("all");
}

const loadHome = guard(async (background = false) => {
  if (homePending || S.pid) return;
  homePending = true;
  $("#home").setAttribute("aria-busy", "true");
  $("#home-refresh").disabled = true;
  $("#home-verify").disabled = true;
  homeLoadedAt = Date.now();
  if (!background) $("#home-sub").textContent = `正在读取 ${S.reg.projects.length} 个项目的状态…`;
  const fallback = !S.homeRows ? setTimeout(showCatalogWhileLoading, 350) : null;
  let r;
  try { r = await api("overview"); }
  catch (error) {
    showCatalogWhileLoading();
    if (!S.pid) $("#home-sub").textContent = "读取总览失败：" + error.message;
    return;
  } finally {
    clearTimeout(fallback);
    homePending = false;
    $("#home").removeAttribute("aria-busy");
    $("#home-refresh").disabled = false;
    updateVerification();
  }
  if (S.pid || (background && S.homeRows.some((p) => p.verifying))) return;
  const sm = r.summary;
  const groupCount = S.reg.groups.filter((g) => g.id !== "default").length;
  const subtitle = `${groupCount} 个分组 · ${S.reg.projects.filter((p) => p.running).length} 个运行中` +
    (sm.pendingReviews ? ` · ${sm.pendingReviews} 个待审核` : "") +
    (sm.unavailable ? ` · ${sm.unavailable} 个状态不完整` : "");
  if ($("#home-sub").textContent !== subtitle) $("#home-sub").textContent = subtitle;
  // Compare the local snapshot before enriching it with user-requested remote checks.
  // Unchanged polls keep keyboard focus, selection, scroll and timestamped results.
  const snapshot = JSON.stringify([S.reg.groups, r.projects]);
  if (background && homeSnapshot === snapshot) {
    for (const el of $$("#home-table [data-commit-time]")) {
      const time = relTime(+el.dataset.commitTime);
      if (time !== el.textContent) el.textContent = time;
    }
    return;
  }
  homeSnapshot = snapshot;
  S.homeRows = r.projects;
  renderHomeCards(sm);
  updateVerification();
  const filter = S.homeFilter;
  renderHomeTable((filter === "review" && !sm.pendingReviews) || (filter === "noremote" && sm.pendingReviews) ? "all" : filter);
});

function renderHomeCards(sm) {
  const card = (c, icon, n, label, filter) =>
    `<button class="home-card" style="--c:${c}" data-filter="${filter}" ${n == null ? "disabled" : ""}>` +
    `${ico(icon)}<span>${label}</span><b>${n ?? "—"}</b></button>`;
  $("#home-cards").innerHTML =
    card("#81dcff", "layers", sm.projects, "全部项目", "all") +
    card("#ffc577", "diff", sm.dirty, "未提交改动", "dirty") +
    card("#60e1b6", "up", sm.ahead, "缓存领先", "ahead") +
    card("#8cafff", "down", sm.behind, "缓存落后", "behind") +
    (sm.pendingReviews ? card("#d0acff", "shield", sm.pendingReviews, "待审核推送", "review")
                       : card("#c5aaff", "github", sm.noRemote, "未配置远端", "noremote")) +
    card("#ff959b", "alert", sm.missing, "目录失效", "missing");
  $$("#home-cards .home-card").forEach((b) => (b.onclick = () => renderHomeTable(b.dataset.filter, true)));
}

function canVerify(p) {
  return p.git && p.remote && p.headSha && p.branch && p.branch !== "(detached)" && !p.statusError;
}

function remoteCell(p) {
  const check = p.remoteCheck;
  const labels = { synced: "已同步", ahead: "领先", behind: "落后", diverged: "已分叉", new_branch: "远端无此分支", unknown: "未核实" };
  const targets = (check?.destinations || []).map((d) => {
    const tone = { synced: "ok", ahead: "info", behind: "warn", diverged: "bad", unknown: "warn" }[d.status] || "";
    const counts = d.ahead || d.behind ? ` ↑${d.ahead} ↓${d.behind}` : "";
    return `<div class="remote-target"><span class="st-chip ${tone}">${labels[d.status]}${counts}</span>` +
      `<span class="remote-url" title="${esc(d.url)}">${esc(d.url)}</span></div>` +
      (d.error ? `<div class="remote-error">${esc(d.error)}</div>` : "");
  }).join("");
  const label = p.verifying ? "核实中…" : check ? "重新核实" : "核实远端";
  const button = canVerify(p) ? `<button type="button" class="plain" data-verify="${esc(p.id)}" title="${label}" aria-label="${label} · ${esc(p.name)}" ${p.verifying ? "disabled" : ""}>` +
    `${ico(p.verifying ? "refresh" : "sync")}<span class="${check || p.verifying ? "" : "verify-caption"}">${label}</span></button>` : "";
  const time = check?.checkedAt ? `<span class="muted">${esc(check.remote)}/${esc(check.target)} · 上次核实 ${new Date(check.checkedAt * 1000).toLocaleTimeString()}</span>` : "";
  const hint = p.remote ? (p.remote.includes("github.com") ? ico("github","sm") : "") +
    `<span class="remote-url" title="配置地址 · ${esc(p.remote)}">${esc(p.remote.replace(/^(?:https?:\/\/|git@)github.com[/:]/, "").replace(/\.git$/, ""))}</span>` : "—";
  return targets + (check?.error ? `<div class="remote-error">${esc(check.error)}</div>` : "") +
    `<div class="remote-controls">${time || hint}${button}</div>`;
}

function updateVerification() {
  const rows = S.homeRows || [];
  const active = rows.filter((p) => p.verifying).length;
  const checks = rows.filter((p) => p.remoteCheck).map((p) => p.remoteCheck);
  const diverged = checks.filter((c) => c.destinations?.some((d) => d.status === "diverged")).length;
  const failed = checks.filter((c) => !c.verified).length;
  $("#home-verify").disabled = homePending || !!active || !rows.some((p) => p.ahead && canVerify(p));
  const note = $("#home-verification");
  note.hidden = !active && !checks.length;
  note.textContent = (active ? `正在核实 ${active} 个 · ` : "") +
    `已核实 ${checks.length - failed} 个项目 · ${diverged} 个存在分叉 · ${failed} 个未完全核实`;
}

async function verifyProjects(rows) {
  const view = S.homeRows;
  if (view.some((p) => p.verifying)) return toast("请等当前核实完成后再试");
  const queue = rows.filter((p) => canVerify(p) && !p.verifying);
  const paint = (p) => {
    const cell = remoteCells.get(p.id);
    if (cell) cell.innerHTML = remoteCell(p);
  };
  for (const p of queue) {
    p.verifying = true;
    delete p.remoteCheck;
    paint(p);
  }
  updateVerification();
  async function worker() {
    while (queue.length && !S.pid && S.homeRows === view) {
      const p = queue.shift();
      let check;
      try {
        check = await api(`projects/${encodeURIComponent(p.id)}/remote-status`, {});
        if (check.project !== p.id || check.sha !== p.headSha || check.branch !== p.branch)
          throw new Error("分支或提交已变化，请刷新总览");
      } catch (error) { check = { error: error.message, verified: false }; }
      p.verifying = false;
      if (S.pid || S.homeRows !== view) return;
      p.remoteCheck = check;
      paint(p);
      updateVerification();
    }
  }
  await Promise.all(Array.from({ length: Math.min(3, queue.length) }, worker));
  if (S.homeRows === view && queue.length) {
    for (const p of queue) p.verifying = false;
    homeLoadedAt = 0;
  }
}

const nameOrder = new Intl.Collator("zh-CN", { numeric: true, sensitivity: "base" });
const homeFilters = {
  all: () => true, dirty: (p) => p.changes, ahead: (p) => p.ahead, behind: (p) => p.behind,
  review: (p) => !!p.pendingPush,
  noremote: (p) => p.git && !p.statusError && !p.remote, missing: (p) => !p.exists,
};

function homeStatus(p) {
  if (!p.exists) return `<span class="st-chip bad">${ico("alert")}目录失效</span>`;
  if (!S.homeRows) return `<span class="muted">状态待读取</span>`;
  if (p.statusError) return `<span class="st-chip warn" title="${esc(p.statusError)}">状态不完整</span>`;
  if (!p.git) return `<span class="st-chip">非 Git</span>`;
  const tree = p.changes ? `<span class="st-chip warn">${ico("diff")}${p.changes} 个改动</span>` :
    `<span class="st-chip ok">${ico("check")}干净</span>`;
  return tree + (p.ahead ? `<span class="delta" title="本地缓存领先 ${p.ahead} 个提交">↑${p.ahead}</span>` : "") +
    (p.behind ? `<span class="delta behind" title="本地缓存落后 ${p.behind} 个提交">↓${p.behind}</span>` : "");
}

function homeRow(p, group) {
  const review = p.pendingPush ? `<button class="st-chip push" data-jump-review="${esc(p.pendingPush.previewId)}" title="打开推送审核">${ico("shield")}待审</button>` : "";
  const subject = p.lastCommit?.subject || "—";
  return `<tr data-id="${esc(p.id)}"><td><div class="cell-name">${avatar(p)}<div>` +
    `<button class="project-link" title="${esc(p.path)}"><b>${p.pinned ? ico("star", "pin-mark") : ""}${esc(matchedLabel(p, homeMatches.get(p.id)))}</b></button>` +
    `<div class="tags">${(p.tags || []).slice(0, 3).map((t) => tagChip(t, true)).join("")}</div></div></div></td>` +
    `<td><span class="group-chip" style="--gc:${esc(group.color)}" title="${esc(group.name)}"><span class="group-name">${esc(group.name)}</span></span></td>` +
    `<td>${p.git ? `<span class="branch" title="${esc(p.branch)}">${ico("branch", "sm")}<code>${esc(p.branch || "—")}</code></span>` : "—"}</td>` +
    `<td class="st-cell">${homeStatus(p)}${review}</td>` +
    `<td><div class="ellipsis" title="${esc(subject)}">${esc(subject)}</div>` +
    (p.lastCommit ? `<div class="muted small" data-commit-time="${Number(p.lastCommit.time)}">${relTime(p.lastCommit.time)}</div>` : "") + "</td>" +
    `<td class="remote-cell">${remoteCell(p)}</td></tr>`;
}

let homeSearchTimer, homeSearchVersion = 0;
const homeMatches = new Map();
function renderHomeTable(filter = S.homeFilter || "all", resetScroll = false) {
  S.homeFilter = filter;
  for (const b of $$("#home-cards .home-card")) {
    const selected = b.dataset.filter === filter;
    b.classList.toggle("on", selected);
    b.setAttribute("aria-pressed", String(selected));
  }
  const groups = new Map(S.reg.groups.map((g) => [g.id, g]));
  const group = (p) => groups.get(p.group) || groupOf(p.group);
  const terms = $("#home-query").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const rows = (S.homeRows || S.reg.projects).filter((p) => {
    if (!homeFilters[filter](p)) return false;
    if (!terms.length || homeMatches.has(p.id)) return true;
    const text = [p.name, p.id, p.path, p.branch, group(p).name, ...(p.tags || [])].join(" ").toLowerCase();
    return terms.every((q) => text.includes(q));
  });
  const order = $("#home-sort").value;
  if (order !== "recent") rows.sort((a, b) =>
    (order === "group" && nameOrder.compare(group(a).name, group(b).name)) || nameOrder.compare(a.name, b.name));
  $("#home-count").textContent = rows.length;
  const table = $("#home-table");
  const focused = document.activeElement.closest("#home-table .project-link")?.closest("tr")?.dataset.id;
  table.innerHTML = `<thead><tr><th>项目名称</th><th>分组</th><th>当前分支</th><th>本地状态与缓存</th><th>最近提交</th><th>远端仓库</th></tr></thead><tbody>` +
    (rows.length ? rows.map((p) => homeRow(p, group(p))).join("") :
      `<tr><td colspan="6" class="empty-row">没有符合条件的项目</td></tr>`) + "</tbody>";
  if (resetScroll) table.parentElement.scrollTop = 0;
  remoteCells.clear();
  for (const tr of table.tBodies[0].rows) {
    if (tr.dataset.id) remoteCells.set(tr.dataset.id, tr.lastElementChild);
    if (focused && tr.dataset.id === focused) tr.querySelector(".project-link").focus({preventScroll: true});
  }
}

$("#home-table").onclick = guard(async (ev) => {
  const tr = ev.target.closest("tr[data-id]");
  if (!tr || ev.target.closest(".tag") || (!ev.target.closest("button") && !window.getSelection().isCollapsed)) return;
  const pid = tr.dataset.id;
  const review = ev.target.closest("[data-jump-review]");
  if (review) {
    const hash = `#${encodeURIComponent(pid)}:push:${review.dataset.jumpReview}`;
    if (location.hash === hash) await openFromHash();
    else location.hash = hash;
    return;
  }
  if (ev.target.closest("[data-verify]")) return verifyProjects(S.homeRows.filter((p) => p.id === pid));
  return selectProject(pid);
});
$("#home-sort").onchange = () => renderHomeTable(undefined, true);
$("#home-query").oninput = () => {
  clearTimeout(homeSearchTimer);
  const request = ++homeSearchVersion;
  homeMatches.clear();
  renderHomeTable(undefined, true);
  const q = $("#home-query").value.trim();
  if (q.length < 2 || $("#home-table tr[data-id]")) return;
  homeSearchTimer = setTimeout(guard(async () => {
    const hits = await api("search?" + qs({q, view: "matches", strict: 1}));
    if (request !== homeSearchVersion || q !== $("#home-query").value.trim()) return;
    hits.forEach((hit) => homeMatches.set(hit.id, hit));
    renderHomeTable();
  }), 140);
};
$("#home-add").onclick = addDialog;
$("#btn-home").onclick = guard(async () => {
  if (S.pid && !canLeaveFile()) return;
  setDrawer(false);
  S.pid = null; S.proj = null; location.hash = ""; $("#project").hidden = true; renderSidebar(); showLanding(true);
});
$("#home-refresh").onclick = () => loadHome();
$("#home-verify").onclick = guard(() => verifyProjects(S.homeRows.filter((p) => p.ahead)));
$("#home-scan").onclick = () => scanDialog();

/* ---------------- project header: pin, publish, missing folder */
const _refreshProject = refreshProject;
refreshProject = async function () {
  await _refreshProject();
  const p = S.proj;
  if (!p) return;
  const reg = S.reg.projects.find((x) => x.id === p.id) || p;
  $("#btn-pin").classList.toggle("on", !!reg.pinned);
  $("#btn-pin").title = reg.pinned ? "取消置顶" : "置顶";
  const gi = p.gitInfo;
  const onGitHub = gi.git && /github\.com/.test(gi.remote || "");
  $("#btn-publish").hidden = !gi.git || onGitHub;
  $("#btn-publish span").textContent = $("#btn-publish").title = gi.remote ? "另建 GitHub 仓库" : "发布到 GitHub";
  if ($("#btn-sync")) $("#btn-sync").hidden = !(gi.git && gi.upstreamRemote && gi.upstreamRemote !== "." && gi.upstreamBranch && gi.behind > 0);
  $("#p-missing").hidden = reg.exists !== false;
  updateProjectPushBadge();
};
$("#p-path").onclick = guard(async () => {
  if (S.proj?.path) { await navigator.clipboard.writeText(S.proj.path); toast("已复制项目目录路径"); }
});
if ($("#btn-sync")) $("#btn-sync").onclick = guard(async () => {
  const btn = $("#btn-sync");
  const {id, gitInfo: gi} = S.proj;
  if (!confirm(`从 ${gi.upstreamRemote}/${gi.upstreamBranch} 同步本地分支 ${gi.branch}？本地未推送的提交可能会被变基。`)) return;
  btn.disabled = true;
  try {
    const res = await api(`projects/${encodeURIComponent(id)}/sync`, {source: "upstream", strategy: "rebase",
      branch: gi.branch, remote: gi.upstreamRemote, fromBranch: gi.upstreamBranch});
    toast(res.message || "已同步远端分支");
    if (S.pid !== id) return;
    await refreshProject();
    if (S.tab === "history") loadHistory(null, 0, null, historyActivity);
    if (S.tab === "source") loadFiles();
  } finally { btn.disabled = false; }
});
$("#btn-pin").onclick = guard(async () => {
  const reg = S.reg.projects.find((x) => x.id === S.pid);
  await api(`projects/${S.pid}/pin`, { pinned: !reg?.pinned });
  await loadRegistry(); await refreshProject();
});
$("#btn-relocate").onclick = guard(async () => {
  const r = await api("pick-folder", { title: `为「${S.proj.name}」选择新位置` });
  if (!r.path) return;
  await api(`projects/${S.pid}/relocate`, { path: r.path });
  toast(`已更新路径：${r.path}`);
  await loadRegistry(); const pid = S.pid; S.pid = null; S.proj = null; await selectProject(pid);
});
$("#btn-unregister").onclick = guard(async () => {
  if (!confirm(`从仓库移除「${S.proj.name}」的登记？（不会删除任何文件）`)) return;
  await api(`projects/${S.pid}/remove`, {});
  S.pid = null; S.proj = null; location.hash = ""; $("#project").hidden = true;
  await loadRegistry(); showLanding(true);
});

$("#btn-publish").onclick = guard(async () => {
  const gh = await api("github?verify=0");
  if (!gh.connected) { toast("请先连接 GitHub", true); return githubDialog(); }
  const p = S.proj;
  const slug = p.name.replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^[-.]+|[-.]+$/g, "") || "project";
  const b = await dialog("发布到 GitHub",
    `<p class="hint">在 <b>${esc(gh.login || "你的账号")}</b> 下新建仓库，添加为远端 <code>origin</code>，并推送当前分支 <code>${esc(p.gitInfo.branch)}</code>。</p>` +
    `<label class="field">仓库名<input name="repo" value="${esc(slug)}" pattern="[A-Za-z0-9._-]{1,100}" required></label>` +
    `<label class="field">描述<input name="desc" value="${esc(p.description || "")}"></label>` +
    `<label class="check"><input type="checkbox" name="private" ${gh.defaultPrivate ? "checked" : ""}> 私有仓库</label>` +
    `<label class="check"><input type="checkbox" name="existing"> 仓库已存在，只连接并推送</label>` +
    (p.gitInfo.remote ? `<p class="hint">已有远端 origin，将添加为远端 <code>github</code>。</p>` : ""), "发布");
  if (!b) return;
  const v = (n) => b.querySelector(`[name=${n}]`);
  toast("正在发布…");
  const r = await api(`projects/${S.pid}/publish`, {
    repoName: v("repo").value.trim(), description: v("desc").value.trim(), private: v("private").checked,
    existing: v("existing").checked, remote: p.gitInfo.remote ? "github" : "origin" });
  toast(`${r.created ? "已新建并推送" : "已推送"}：${r.repo}`);
  await refreshProject(); loadHome();
});

/* ---------------- GitHub connection dialog */
const githubDialog = guard(async () => {
  const st = await api("github");
  const mcp = await api("mcp-config").catch(() => null);
  const grants = st.grants || {};
  const connected = st.connected;
  const head = connected
    ? `<div class="gh-card ${st.ok === false ? "bad" : ""}">${st.avatar ? `<img src="${esc(st.avatar)}" alt="">` : ico("github")}
        <div><b>${esc(st.login || "已连接")}</b><div class="muted small">${{ token: "个人访问令牌（已加密保存）", "git-credential": "复用 Git 的 GitHub 登录", env: "环境变量 GITHUB_TOKEN" }[st.mode] || ""}</div>
        ${st.ok === false ? `<div class="err-text small">${esc(st.error)}</div>` : ""}</div></div>`
    : `<p class="hint">授权后，你可以一键把项目发布到 GitHub；Agent 也能通过 MCP 新建仓库、推送更新（以下权限可随时关闭）。</p>
       <div class="seg"><label><input type="radio" name="mode" value="git-credential" checked> 复用 Git 已登录的账号</label>
       <label><input type="radio" name="mode" value="token"> 粘贴个人访问令牌</label></div>
       <label class="field" data-token hidden>令牌（需要 repo 权限，或细粒度令牌的 Administration + Contents 读写）
         <input name="token" type="password" autocomplete="off" placeholder="ghp_… 或 github_pat_…"></label>
       <p class="hint small"><a href="https://github.com/settings/tokens/new?scopes=repo&description=Project%20Hub" target="_blank">在 GitHub 创建令牌 ↗</a></p>`;
  const body = head + `
    <h4 class="sec">允许 Agent</h4>
    <label class="check"><input type="checkbox" name="createRepo" ${!connected || grants.createRepo ? "checked" : ""}> 新建 GitHub 仓库</label>
    <label class="check"><input type="checkbox" name="push" ${!connected || grants.push ? "checked" : ""}> 推送到 GitHub 仓库</label>
    <label class="check"><input type="checkbox" name="private" ${st.defaultPrivate !== false ? "checked" : ""}> 新建仓库默认私有</label>
    ${mcp ? `<h4 class="sec">在 Agent 中注册 MCP</h4>
      <div class="snip"><span>Claude Code</span><code>${esc(mcp.claude)}</code><button type="button" class="ghost small icon-only" data-copy="${esc(mcp.claude)}">${ico("copy")}</button></div>
      <div class="snip"><span>Codex</span><code>${esc(mcp.codex)}</code><button type="button" class="ghost small icon-only" data-copy="${esc(mcp.codex)}">${ico("copy")}</button></div>` : ""}
    ${connected ? `<p><button type="button" class="ghost small danger-text" data-disconnect>断开 GitHub</button></p>` : ""}`;
  const b = await dialog("GitHub", body, connected ? "保存" : "连接", (el) => {
    el.querySelectorAll("[name=mode]").forEach((r) => (r.onchange = () => (el.querySelector("[data-token]").hidden = r.value !== "token" || !r.checked)));
    el.querySelectorAll("[data-copy]").forEach((btn) => (btn.onclick = () => { navigator.clipboard.writeText(btn.dataset.copy); toast("已复制"); }));
    const dis = el.querySelector("[data-disconnect]");
    if (dis) dis.onclick = guard(async () => {
      if (!confirm("断开后 Agent 将无法新建仓库或推送到 GitHub。继续？")) return;
      await api("github/disconnect", {}); $("#dlg").close(); toast("已断开 GitHub"); refreshGithubDot();
    });
  });
  if (!b) return;
  const v = (n) => b.querySelector(`[name=${n}]`);
  const grantsNew = { createRepo: v("createRepo").checked, push: v("push").checked };
  if (connected) {
    await api("github/grants", { grants: grantsNew, defaultPrivate: v("private").checked });
    toast("已保存 GitHub 权限");
  } else {
    const mode = b.querySelector("[name=mode]:checked").value;
    const r = await api("github/connect", { mode, token: mode === "token" ? v("token").value : undefined,
      grants: grantsNew, defaultPrivate: v("private").checked });
    toast(`已连接 GitHub：${r.login}`);
  }
  refreshGithubDot();
});
async function refreshGithubDot() {
  const st = await api("github?verify=0").catch(() => null);
  $("#gh-dot").className = "gh-dot" + (st?.connected ? " on" : "");
  $("#btn-github").title = st?.connected ? `GitHub：${st.login || "已连接"}` : "连接 GitHub";
}
$("#btn-github").onclick = githubDialog;
refreshGithubDot();

/* ---------------- sidebar multi-select + batch actions */
function toggleSelect(id, range) {
  if (range && lastSelected) {
    const order = $$("#groups .proj-item").map((el) => el.dataset.id);
    const [a, b] = [order.indexOf(lastSelected), order.indexOf(id)].sort((x, y) => x - y);
    if (a >= 0 && b >= 0) order.slice(a, b + 1).forEach((x) => SEL.add(x));
  } else if (SEL.has(id)) SEL.delete(id); else SEL.add(id);
  lastSelected = id;
  renderSidebar(); renderBatchBar();
}
function clearSelection() { SEL.clear(); lastSelected = null; renderSidebar(); renderBatchBar(); }
function renderBatchBar() {
  $("#batch-bar").hidden = !SEL.size;
  $("#batch-count").textContent = SEL.size;
}
$("#batch-clear").onclick = clearSelection;
$("#batch-group").onclick = guard(async () => {
  const b = await dialog(`移动 ${SEL.size} 个项目`, groupField("default"), "移动", wireGroup);
  if (!b) return;
  const gid = b.querySelector("[name=group]").value;
  const group = gid === "__new" ? b.querySelector("[name=newgroup]").value.trim() : gid;
  await api("batch", { projects: [...SEL].map((x) => "id:" + x), group });
  toast(`已移动 ${SEL.size} 个项目`); clearSelection(); await loadRegistry();
});
$("#batch-tag").onclick = guard(async () => {
  const b = await dialog(`为 ${SEL.size} 个项目编辑标签`,
    `<label class="field">添加标签（空格或逗号分隔）<input name="add" placeholder="例如：客户端 待发布"></label>
     <label class="field">移除标签<input name="remove"></label>`, "应用");
  if (!b) return;
  const split = (x) => x.split(/[\s,，]+/).filter(Boolean);
  await api("batch", { projects: [...SEL].map((x) => "id:" + x), addTags: split(b.querySelector("[name=add]").value),
    removeTags: split(b.querySelector("[name=remove]").value) });
  toast("已更新标签"); clearSelection(); await loadRegistry();
});
$("#batch-pin").onclick = guard(async () => {
  const allPinned = [...SEL].every((id) => S.reg.projects.find((p) => p.id === id)?.pinned);
  await api("batch", { projects: [...SEL].map((x) => "id:" + x), pinned: !allPinned });
  toast(allPinned ? "已取消置顶" : "已置顶"); clearSelection(); await loadRegistry();
});

/* ---------------- command palette: projects + code search across projects */
const PAL = { mode: "projects", items: [], index: 0, seq: 0, searching: false };
function openPalette(mode = "projects") {
  if ($("#dlg").open) return;
  if ($("#palette").hidden) PAL.trigger = document.activeElement;
  $("#palette").hidden = false;
  setDrawer(false);
  $("#sidebar").inert = true;
  setPalMode(mode);
  $("#pal-q").focus(); $("#pal-q").select();
  runPalette();
}
function closePalette() {
  $("#palette").hidden = true;
  $("#sidebar").inert = $("#main").inert = $("#mobile-bar").inert = false;
  const trigger = PAL.trigger;
  if (trigger?.checkVisibility?.({visibilityProperty: true}) && trigger !== document.body) trigger.focus();
  else $(compactNav.matches ? "#mobile-search" : "#btn-palette").focus();
  PAL.trigger = null;
  clearTimeout(palTimer);
  ++PAL.seq;
  PAL.items = [];
  PAL.searching = false;
}
function setPalMode(mode) {
  PAL.mode = mode;
  for (const button of $$(".pal-mode button")) button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
  $("#pal-opts").hidden = mode !== "code";
  $("#pal-q").placeholder = mode === "code" ? "在所有项目中搜索代码…" : "项目名、标签、备注…";
}
let palTimer = 0;
function runPalette(now = false, more = false) {
  clearTimeout(palTimer);
  const seq = ++PAL.seq;
  const q = PAL.mode === "code" ? $("#pal-q").value : $("#pal-q").value.trim();
  const previousCount = more ? PAL.items.length - 1 : 0;
  PAL.items = [];
  PAL.index = 0;
  PAL.searching = false;
  $("#pal-stat").textContent = "";
  const results = $("#pal-results");
  if (PAL.mode === "code" && (!q || !now)) {
    results.replaceChildren(h("div", {className: "pal-empty", textContent: "输入要找的文字，按回车搜索工作区"}));
    return;
  }
  results.replaceChildren(h("div", {className: "pal-empty", textContent: "搜索中…"}));
  PAL.searching = true;
  async function search() {
    if (PAL.mode === "projects") {
      const result = await api("search?" + qs({q, view: "page", limit: previousCount + 50}));
      if (seq !== PAL.seq) return;
      const res = result.projects;
      PAL.items = res.map((p) => ({kind: "project", p}));
      $("#pal-results").innerHTML = res.length ? res.map((p, i) =>
        `<div class="pal-item" data-i="${i}">${avatar(p)}<div class="pal-main"><b>${esc(p.name)}</b>` +
          `<span class="muted small">${p.matchedName ? esc(p.matchedName) + " · " : ""}${esc(p.groupName)} · ${esc(p.path)}</span></div>` +
        `<div class="pal-tags">${(p.tags || []).slice(0, 3).map((t) => tagChip(t, true)).join("")}${p.fuzzy ? '<span class="st-chip">模糊</span>' : ""}</div></div>`).join("")
        : `<div class="pal-empty">${q ? `没有匹配「${esc(q)}」的项目。按 Tab 改为在代码中搜索。` : "还没有登记项目"}</div>`;
      if (res.length < result.total) {
        results.insertAdjacentHTML("beforeend", `<button class="pal-item" data-i="${res.length}">显示更多项目（${res.length}/${result.total}）</button>`);
        PAL.items.push({kind: "more"});
      }
    } else {
      const r = await api("grep?" + qs({ pattern: q, regex: $("#pal-regex").checked ? 1 : "", case: $("#pal-case").checked ? 1 : "",
        word: $("#pal-word").checked ? 1 : "", glob: $("#pal-glob").value.trim(), max: 20 }));
      if (seq !== PAL.seq) return;
      const limited = r.results.some((res) => res.truncated);
      $("#pal-stat").textContent = `${limited ? "至少 " : ""}${r.total} 行 · ${r.matched}/${r.projects} 个项目 · ${r.seconds}s`;
      PAL.items = [];
      let html = "";
      for (const res of r.results) {
        html += `<div class="pal-group">${esc(res.name)} <span class="muted small">${res.hits.length}${res.truncated ? "+" : ""}</span>${res.error ? `<span class="err-text small"> ${esc(res.error)}</span>` : ""}</div>`;
        for (const hit of res.hits) {
          const i = PAL.items.push({ kind: "hit", id: res.id, hit }) - 1;
          const text = esc(hit.text);
          html += `<div class="pal-item hit" data-i="${i}">${fileIcon(hit.file.split("/").pop())}<code class="pal-file">${esc(hit.file)}:${hit.line}</code><span class="pal-line">${text}</span></div>`;
        }
      }
      $("#pal-results").innerHTML = html || `<div class="pal-empty">没有找到「${esc(q)}」</div>`;
    }
    PAL.index = Math.min(previousCount, Math.max(0, PAL.items.length - 1)); markPal();
    $$("#pal-results .pal-item").forEach((el) => {
      el.onmouseenter = () => { PAL.index = +el.dataset.i; markPal(false); };
      el.onclick = () => choosePal(+el.dataset.i);
    });
  }
  palTimer = setTimeout(async () => {
    try { await search(); }
    catch (error) {
      if (seq === PAL.seq) results.replaceChildren(h("div", {className: "pal-empty", textContent: error.message}));
    } finally {
      if (seq === PAL.seq) PAL.searching = false;
    }
  }, now ? 0 : 120);
}
function markPal(scroll = true) {
  $("#pal-results .pal-item.on")?.classList.remove("on");
  const selected = $(`#pal-results .pal-item[data-i="${PAL.index}"]`);
  selected?.classList.add("on");
  if (scroll) selected?.scrollIntoView({ block: "nearest" });
}
const choosePal = guard(async (i) => {
  const it = PAL.items[i];
  if (!it) return;
  if (it.kind === "more") { runPalette(true, true); return; }
  closePalette();
  if (it.kind === "project") return selectProject(it.p.id);
  if (S.pid !== it.id) await selectProject(it.id);
  if (S.pid !== it.id) return;
  if (S.fileRef) {
    if (!canLeaveFile()) return;
    S.fileRef = $("#src-ref").value = "";
    resetViewer();
    S.files = [];
    await loadFiles();
    if (S.pid !== it.id || S.fileRef) return;
  }
  switchTab("source");
  await openFile(it.hit.file, it.hit.line, it.hit.text);
});
$("#btn-palette").onclick = () => openPalette();
$("#pal-close").onclick = closePalette;
for (const button of $$(".pal-mode button")) {
  button.onclick = () => {
    setPalMode(button.dataset.mode);
    $("#pal-q").focus();
    runPalette(true);
  };
}
$("#palette").onclick = (e) => { if (e.target.id === "palette") closePalette(); };
$("#pal-q").oninput = () => runPalette();
["#pal-regex", "#pal-case", "#pal-word"].forEach((x) => ($(x).onchange = () => runPalette(true)));
$("#pal-glob").onkeydown = (e) => { if (e.key === "Enter") runPalette(true); };
$("#pal-glob").oninput = () => runPalette();
$("#pal-q").onkeydown = (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Tab" && !e.shiftKey) { e.preventDefault(); setPalMode(PAL.mode === "code" ? "projects" : "code"); runPalette(true); return; }
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    const n = PAL.items.length;
    if (n) { PAL.index = (PAL.index + (e.key === "ArrowDown" ? 1 : n - 1)) % n; markPal(); }
    return;
  }
  if (e.key === "Enter") {
    e.preventDefault();
    if (PAL.searching) return;
    if (PAL.mode === "code" && !PAL.items.length) runPalette(true);
    else choosePal(PAL.index);
  }
};
document.addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
  if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "f") { e.preventDefault(); openPalette("code"); }
  if (e.key === "Escape" && !$("#palette").hidden) closePalette();
  else if (e.key === "Escape" && SEL.size && $("#palette").hidden && !$("#dlg").open) clearSelection();
});
