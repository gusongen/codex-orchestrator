"use strict";

const boot = new URL(window.location.href);
let priorState;
try {
  const state = history.state;
  if (object(state)) priorState = state;
} catch {}
const token = boot.searchParams.get("token") || (typeof priorState?.token === "string" ? priorState.token : "");
const conversationId = boot.searchParams.get("conversationId");
// Antigravity owns plugin:// URL synchronization. Rewriting its launch URL can
// leave the native view behind the host loading overlay. Only clean HTTP URLs.
if (boot.searchParams.has("token") && boot.protocol !== "plugin:") {
  boot.searchParams.delete("token");
  try { history.replaceState({ ...(priorState ?? {}), token }, "", boot.pathname + boot.search + boot.hash); } catch {}
}

const $ = (id) => document.getElementById(id);
const R = window.CodexMonitorRender;
const { el, terminal, unifiedStatus, setDisplayTitle } = R;
const eventLabels = {
  all: "全部", command: "命令", file: "文件", reasoning: "思考", message: "播报", error: "错误",
};
const paletteLabels = {
  linear: "Linear 精密",
  atelier: "Atelier 暖羊皮纸",
  dawn: "Rosé Pine 拂晓",
  champagne: "香槟黑曜石",
  rosepine: "Rosé Pine 暮色",
};
const paletteStorageKey = "codexMonitor.palette";
const paletteToggle = $("palette-toggle");
const paletteMenu = $("palette-menu");
const paletteOptions = Array.from(paletteMenu.querySelectorAll("button"));
const eventFilters = new Map();
const tabButtons = Array.from($("detail-tabs").querySelectorAll("button"));
const seenRunIds = new Set();
const budgets = new Map();
const rows = new Map();
const groupOpen = new Map();
const artifactCache = new Map();
let scope = "current";
let workspaceUris = [];
let runs = [];
let nextCursor = null;
let pages = [];
let loadedPages = 1;
const state = {
  selection: { kind: "codex", runId: null },
  lastCodexRunId: null,
  dispatchPayload: null,
  dispatchEtag: null,
};
let view = null;
let timer;
let listRequest;
let moreRequest;
let detailRequest;
let budgetRequest;
let artifactRequest;
let userPinnedHistory = false;
let drawerOpen = false;
let detailCollapsed = true;
try { detailCollapsed = localStorage.getItem("codexMonitor.detailCollapsed") !== "false"; } catch {}
let sidebarCollapsed = false;
try { sidebarCollapsed = localStorage.getItem("codexMonitor.sidebarCollapsed") === "true"; } catch {}
let palette = "rosepine";
try {
  const stored = localStorage.getItem(paletteStorageKey);
  if (stored === "warm") {
    palette = "atelier";
    localStorage.setItem(paletteStorageKey, palette);
  } else if (Object.hasOwn(paletteLabels, stored)) {
    palette = stored;
  }
} catch {}
let diffFoldUnchanged = true;
try { diffFoldUnchanged = localStorage.getItem("codexMonitor.diffFoldUnchanged") !== "false"; } catch {}
let statusFilter = "all";
let eventFilter = "all";
let activeTab = "stream";
let order = "desc";
let replyMode = "rendered";
let followLatest = true;

function selectedRun() {
  return runs.find((run) => run.run_id === codexSelectionId());
}

function codexSelectionId() {
  return state.selection.kind === "codex" ? state.selection.runId : null;
}

function epoch(seconds) {
  return Number.isFinite(seconds) ? seconds * 1000 : 0;
}

function elapsed(run, now = Date.now()) {
  const start = Date.parse(run.started_at);
  if (!Number.isFinite(start)) return "--:--";
  const end = terminal(run)
    ? Date.parse(run.finished_at) || Math.max(start, Date.parse(run.updated_at) || 0, epoch(run.events_mtime))
    : now;
  return R.duration((end - start) / 1000);
}

function startAge(run, now) {
  const start = Date.parse(run.started_at);
  if (!Number.isFinite(start)) return "";
  const minutes = Math.max(0, Math.floor((now - start) / 60000));
  if (minutes === 0) return "刚刚";
  if (minutes < 60) return minutes + " 分钟前";
  if (minutes < 1440) return Math.floor(minutes / 60) + " 小时前";
  return Math.floor(minutes / 1440) + " 天前";
}

function updateBudget(run) {
  const target = rows.get(run.run_id)?.budget;
  if (!target) return;
  const count = run.run_id === codexSelectionId() && view.cursor.generation !== null
    ? view.cursor.count : budgets.get(run.run_id)?.count;
  target.replaceChildren(...R.renderProgress(count, run.max_cmds));
  target.hidden = !target.childElementCount;
}

function updateRowClock(row, run, now) {
  row.clock.textContent = terminal(run) ? startAge(run, now) : elapsed(run, now);
  row.clock.title = run.started_at ?? "";
}

function renderRow(run) {
  let row = rows.get(run.run_id);
  if (!row) {
    const button = el("button", "run");
    button.type = "button";
    button.dataset.runId = run.run_id;
    button.addEventListener("click", () => {
      selectRun(run.run_id, { userInitiated: true });
      if (window.matchMedia?.("(width < 720px)").matches) $("switcher-bar").focus({ preventScroll: true });
    });
    row = { button, clock: el("span", "clock"), budget: el("span", "budget") };
    rows.set(run.run_id, row);
  }
  row.button.setAttribute("aria-pressed", String(run.run_id === codexSelectionId()));
  const status = unifiedStatus(run);
  const title = el("strong", "truncate");
  setDisplayTitle(title, run);
  const heading = el("span", "run-heading");
  heading.append(R.dot(status), title, R.pill(status.label, status.tone));
  const subtitle = el("span", "run-subtitle");
  const settings = el("span", "run-settings");
  settings.append(...R.runSettings(run, Boolean(run.title)));
  subtitle.append(settings);
  const footer = el("span", "run-footer");
  footer.append(row.budget, row.clock);
  updateRowClock(row, run, Date.now());
  row.button.replaceChildren(heading, subtitle, footer);
  updateBudget(run);
  return row.button;
}

function showRuns() {
  const list = $("runs");
  const scroll = list.parentNode;
  const scrollTop = scroll.scrollTop;
  const focused = document.activeElement;
  const query = $("run-search").value.trim().toLowerCase();
  const filtered = statusFilter !== "all" || Boolean(query);
  const matches = runs.filter((run) => {
    if (statusFilter === "running" && terminal(run)) return false;
    if (statusFilter === "failed" && unifiedStatus(run).tone !== "bad") return false;
    return !query || [run.title, run.workspace_name, run.workspace_rel, run.mode, run.model,
      run.effort, run.task_key, run.group_id].some((value) => String(value ?? "").toLowerCase().includes(query));
  });
  const groups = new Map();
  const fragment = document.createDocumentFragment();
  for (const run of matches) {
    let parent = fragment;
    if (run.group_id) {
      if (!groups.has(run.group_id)) {
        const group = el("details", "run-group");
        const summary = el("summary", "group-heading");
        const shortId = el("span", "group-id truncate", String(run.group_id).slice(0, 12));
        shortId.title = run.group_id;
        const totals = el("span", "group-count");
        summary.append(R.pill("/dag", "live"), shortId, totals);
        group.append(summary);
        group.open = groupOpen.get(run.group_id) ?? true;
        group.addEventListener("toggle", () => groupOpen.set(run.group_id, group.open));
        groups.set(run.group_id, { group, totals, done: 0, running: 0, failed: 0 });
        fragment.append(group);
      }
      const aggregate = groups.get(run.group_id);
      parent = aggregate.group;
    }
    parent.append(renderRow(run));
  }
  for (const run of runs) {
    const aggregate = groups.get(run.group_id);
    if (!aggregate) continue;
    if (terminal(run)) aggregate.done++;
    else aggregate.running++;
    if (unifiedStatus(run).tone === "bad") aggregate.failed++;
  }
  for (const { totals, done, running, failed } of groups.values()) {
    const counts = [done + "/" + (done + running) + " 完成"];
    if (running) counts.push(running + " 运行中");
    if (failed) counts.push(failed + " 失败");
    totals.textContent = counts.join(" · ");
  }
  if (!matches.length) {
    const label = filtered ? "暂无匹配任务" : scope === "current" ? "当前范围暂无任务" : "本机暂无任务";
    fragment.append(el("p", "empty-state", label));
  }
  list.replaceChildren(fragment);
  scroll.scrollTop = scrollTop;
  if (focused && list.contains(focused)) focused.focus({ preventScroll: true });
  const total = runs.length + (nextCursor ? "+" : "") + " 项";
  const count = filtered ? matches.length + " / " + total : total;
  $("run-count").textContent = count;
  showSwitcher();
  showLoadMore();
}

function showLoadMore() {
  const button = $("load-more");
  button.hidden = !nextCursor;
  button.disabled = Boolean(moreRequest);
  button.textContent = moreRequest ? "加载中…" : "加载更多";
}

function showDetailState() {
  $("workspace").dataset.detailCollapsed = String(detailCollapsed);
  const toggle = $("detail-toggle");
  toggle.setAttribute("aria-expanded", String(!detailCollapsed));
  toggle.textContent = detailCollapsed ? "展开任务详情" : "收起任务详情";
  $("sidebar-toggle").disabled = detailCollapsed;
}

function setDetailCollapsed(collapsed) {
  detailCollapsed = collapsed;
  try { localStorage.setItem("codexMonitor.detailCollapsed", String(collapsed)); } catch {}
  showDetailState();
  showSwitcher();
}

function showSidebarState() {
  const toggle = $("sidebar-toggle");
  $("workspace").dataset.sidebarCollapsed = String(sidebarCollapsed);
  toggle.setAttribute("aria-expanded", String(!sidebarCollapsed));
  const label = sidebarCollapsed ? "展开左侧看板" : "折叠左侧看板";
  toggle.setAttribute("aria-label", label);
  toggle.title = label;
}

function showSwitcher(run = selectedRun()) {
  const isDispatch = state.selection.kind === "dispatch";
  const open = detailCollapsed || drawerOpen || !(run || isDispatch);
  $("sidebar").dataset.open = String(open);
  $("switcher-bar").setAttribute("aria-expanded", String(open));
  const count = $("switcher-count");
  if (isDispatch) {
    const dispatchRunsCount = state.dispatchPayload?.runs.length ?? 0;
    count.hidden = dispatchRunsCount === 0;
    count.textContent = dispatchRunsCount ? `${dispatchRunsCount} 个调度` : "";
    const dispatch = dispatchInspector?.run;
    $("switcher-title").replaceChildren(el("span", "truncate", dispatch ? R.dispatchTitle(dispatch) : "Dispatch"));
    return;
  }
  count.hidden = false;
  count.textContent = $("run-count").textContent;
  const status = run && unifiedStatus(run);
  const nodes = [];
  if (status?.pulsing || status?.tone === "bad") nodes.push(R.dot(status));
  nodes.push(el("span", "truncate", run ? "任务列表" : "选择任务"));
  let running = 0;
  let failed = 0;
  for (const candidate of runs) {
    if (!terminal(candidate)) running++;
    else if (unifiedStatus(candidate).tone === "bad") failed++;
  }
  if (running) nodes.push(R.pill("运行中 " + running, "live"));
  if (failed) nodes.push(R.pill("失败 " + failed, "bad"));
  $("switcher-title").replaceChildren(...nodes);
}

function showBanner() {
  const active = runs.filter((run) => !terminal(run));
  const banner = $("live-banner");
  banner.hidden = state.selection.kind === "dispatch" || !userPinnedHistory || !active.length
    || active.some((run) => run.run_id === codexSelectionId());
  if (!banner.hidden) banner.textContent = "有 " + active.length + " 个运行中任务 — 点击切换";
}

function updateClocks() {
  const now = Date.now();
  for (const run of runs) {
    const row = rows.get(run.run_id);
    if (row) updateRowClock(row, run, now);
  }
  const run = selectedRun();
  if (!run) return;
  const clock = elapsed(run, now);
  $("detail-clock").textContent = clock;
  if (view.metricsClock !== clock && activeTab === "artifacts") updateMetrics(run);
  const silence = $("silence");
  silence.hidden = run.phase !== "running" || terminal(run);
  if (silence.hidden) return;
  const lastOutput = (view.stamp === eventStamp(run) && view.lastOutput) || epoch(run.events_mtime)
    || Date.parse(run.phase_started_at) || Date.parse(run.started_at) || now;
  const idle = Math.max(0, Math.floor((now - lastOutput) / 1000));
  const timeout = run.stall_timeout_s > 0 ? run.stall_timeout_s + "s" : "关闭";
  const label = view.active.size ? "命令执行中 · 无新事件 " : "已静默 ";
  silence.textContent = label + idle + "s · 静默超时 " + timeout;
  silence.dataset.stalled = String(run.stall_timeout_s > 0 && idle >= run.stall_timeout_s);
}

function showOverview(run) {
  setDisplayTitle($("detail-title"), run);
  $("detail-status").replaceChildren(R.statusBadge(unifiedStatus(run)));
  $("overview").replaceChildren(...R.runSettings(run, true));
  updateClocks();
  showActive(run);
  showReply(run);
  showArtifactBadge(run);
}

function setTab(tab, focus = false) {
  activeTab = tab;
  for (const button of tabButtons) {
    const selected = button.dataset.tab === tab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    $(button.dataset.tab).hidden = !selected;
    if (selected && focus) button.focus({ preventScroll: true });
  }
  if (tab === "stream" && followLatest) scrollToLatest();
  if (tab === "artifacts" && selectedRun()) updateMetrics(selectedRun());
}

function showActive(run) {
  const count = terminal(run) ? 0 : view.active.size;
  $("active-section").hidden = !count;
  $("stream-indicator").hidden = !count;
  if (count) $("active-count").textContent = $("stream-indicator").textContent = count;
}

function replyFor(run) {
  const failed = run.liveness === "interrupted" || (run.result && run.result.status !== "ok");
  return failed ? view.latestMessage : view.latestFinal;
}

function showReply(run) {
  const message = replyFor(run);
  const earlier = view.messages.filter((entry) => entry !== message && !entry.final);
  $("reply-indicator").hidden = !message && !view.latestMessage;
  const stamp = JSON.stringify([message?.event.start_offset, replyMode, terminal(run), message?.final, earlier.length]);
  if (view.replyStamp === stamp) return;
  view.replyStamp = stamp;
  const content = $("reply-content");
  if (!message) {
    const label = terminal(run) ? "该任务未产生最终回复" : "等待 Codex 输出回复…";
    content.replaceChildren(el("p", "empty-state", label));
    $("reply-copy").replaceChildren();
  } else {
    const { text, truncated } = message.event;
    const body = replyMode === "raw" ? el("pre", "raw-reply", text) : R.renderRichText(text);
    const label = message.final ? "最终回复" : "部分回复";
    const title = el("div", "reply-label", label);
    if (truncated) title.append(R.pill("已截断", "warm"));
    content.replaceChildren(title, body);
    $("reply-copy").replaceChildren(R.copyButton(text));
  }
  $("narrations").hidden = !earlier.length;
  $("narrations-title").textContent = "过程播报 (" + earlier.length + ")";
  if (view.narrations.length !== earlier.length || earlier.some((entry, i) => view.narrations[i] !== entry)) {
    $("narrations-content").replaceChildren(...[...earlier].reverse().map(({ event }) => R.renderNarration(event, false).node));
    view.narrations = earlier;
  }
}

function eventCategory(kind) {
  if (kind === "command_completed") return "command";
  if (kind.startsWith("file_change_")) return "file";
  if (kind === "reasoning") return "reasoning";
  if (kind === "agent_message") return "message";
  if (kind === "error" || kind === "malformed_event" || kind === "oversized_event") return "error";
  return null;
}

function showEventFilters() {
  for (const [key, { button, count }] of eventFilters) {
    button.setAttribute("aria-pressed", String(eventFilter === key));
    count.textContent = key === "all" ? view?.timeline.length ?? 0 : view?.counts[key] ?? 0;
  }
}

function showStreamNote() {
  $("stream-note").textContent = view.streamError || (view.incompleteTail ? "事件流末尾有未写完的记录"
    : view.timeline.length ? (eventFilter !== "all" && !view.counts[eventFilter] ? "暂无匹配事件" : "")
    : view.active.size ? "" : "等待事件");
  $("stream-note").hidden = !$("stream-note").textContent;
}

function nearLatestEdge() {
  const scroll = $("stream-scroll");
  const distance = order === "desc" ? scroll.scrollTop : scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight;
  return distance <= 48;
}

function scrollToLatest() {
  const scroll = $("stream-scroll");
  scroll.scrollTop = order === "desc" ? 0 : scroll.scrollHeight;
  followLatest = true;
  $("jump-bottom").hidden = true;
}

function syncFollowLatest() {
  followLatest = nearLatestEdge();
  $("jump-bottom").hidden = followLatest;
}

function setEventFilter(filter) {
  eventFilter = filter;
  if (view) {
    for (const { node, category } of view.timeline) node.hidden = filter !== "all" && filter !== category;
    showStreamNote();
    if (activeTab === "stream" && followLatest) scrollToLatest();
  }
  showEventFilters();
}

function applyEvents(run, page) {
  const added = document.createDocumentFragment();
  const timelineView = view;
  const fileChanges = [];
  const shouldFollow = activeTab === "stream" && nearLatestEdge();
  let metricsChanged = false;
  let eventFilesChanged = false;
  for (const event of page.events) {
    const key = JSON.stringify([view.turn, event.item_id]);
    switch (event.kind) {
      case "turn_started":
        view.turn++;
        view.turnMessage = null;
        break;
      case "command_started":
        if ((!event.status || event.status === "in_progress") && !view.active.has(key)) {
          const node = R.commandPreview(event, true);
          view.active.set(key, { node, turn: view.turn });
          $("active-commands").append(node);
        }
        break;
      case "command_completed":
        view.active.get(key)?.node.remove();
        view.active.delete(key);
        metricsChanged = true;
        break;
      case "file_change_started":
      case "file_change_completed": {
        const completed = event.kind === "file_change_completed";
        for (const { path, kind } of event.changes ?? []) {
          if (!path) continue;
          const previous = view.eventFiles.get(path);
          if (previous?.completed && !completed) continue;
          if (previous?.completed === completed && previous.kind === kind) continue;
          view.eventFiles.set(path, { path, kind, completed });
          eventFilesChanged = true;
        }
        break;
      }
      case "turn_completed":
        if (view.turnMessage) {
          view.turnMessage.final = true;
          view.turnMessage.label.textContent = "最终回复";
          view.latestFinal = view.turnMessage;
          view.turnMessage = null;
        }
        for (const [id, active] of view.active) {
          if (active.turn === view.turn) {
            active.node.remove();
            view.active.delete(id);
          }
        }
        if (Object.values(event.usage ?? {}).some(Number.isFinite)) {
          for (const [field, value] of Object.entries(event.usage)) {
            if (Number.isFinite(value)) view.usage[field] = (view.usage[field] ?? 0) + value;
          }
          metricsChanged = true;
        }
        break;
    }
    const category = eventCategory(event.kind);
    if (!category) continue;
    let node;
    if (category === "message") {
      const narration = { ...R.renderNarration(event, false), event, final: false };
      view.messages.push(narration);
      view.turnMessage = view.latestMessage = narration;
      node = narration.node;
    } else node = R.renderEvent(event);
    if (category === "file") {
      for (const details of node.querySelectorAll("details")) {
        fileChanges.push(details);
        details.addEventListener("toggle", () => {
          if (view === timelineView) syncFileChangeDiffs(selectedRun(), [details]);
        });
      }
    }
    node.hidden = eventFilter !== "all" && eventFilter !== category;
    view.counts[category] = (view.counts[category] ?? 0) + 1;
    view.timeline.push({ node, category });
    if (order === "asc") added.append(node);
    else added.prepend(node);
  }
  if (order === "asc") $("timeline").append(added);
  else $("timeline").prepend(added);
  if (fileChanges.length) {
    view.fileChanges.push(...fileChanges);
    syncFileChangeDiffs(run, fileChanges);
  }
  view.incompleteTail = page.incomplete_tail;
  view.streamError = "";
  showStreamNote();
  showEventFilters();
  showActive(run);
  showReply(run);
  updateBudget(run);
  if (metricsChanged) updateMetrics(run);
  updateClocks();
  if (shouldFollow) scrollToLatest();
  else if (activeTab === "stream") syncFollowLatest();
  return eventFilesChanged;
}

function cleanCursor() {
  return { offset: 0, generation: null, count: 0, stamp: null };
}

function resetView(previousView) {
  view = { cursor: previousView?.cursor ?? cleanCursor(), active: new Map(), counts: {}, timeline: [], turn: 0, messages: [],
    narrations: [], usage: {}, eventFiles: new Map(), fileChanges: [], streamError: "", incompleteTail: false,
    artifacts: previousView?.artifacts, artifactsError: previousView?.artifactsError ?? false,
    diffIndex: previousView?.diffIndex ?? null, diffPatchText: previousView?.diffPatchText ?? "" };
  for (const id of ["timeline", "active-commands", "reply-content", "reply-copy", "narrations-content"]) $(id).replaceChildren();
  for (const id of ["active-section", "stream-indicator", "reply-indicator", "narrations", "jump-bottom"]) $(id).hidden = true;
  $("narrations").open = false;
  followLatest = true;
  showEventFilters();
  showStreamNote();
}

function selectRun(id, { userInitiated = false } = {}) {
  const run = runs.find(({ run_id }) => run_id === id);
  if (userInitiated) {
    userPinnedHistory = Boolean(run && terminal(run));
    drawerOpen = false;
  }
  if (id !== null && (userInitiated || state.selection.kind !== "codex" || id !== codexSelectionId())) setDetailCollapsed(false);
  else if (id === null) setDetailCollapsed(true);
  if (state.selection.kind === "codex" && id === codexSelectionId()) {
    showSwitcher(run);
    showBanner();
    return;
  }
  detailRequest?.abort();
  budgetRequest?.abort();
  artifactRequest?.abort();
  detailRequest = budgetRequest = artifactRequest = null;
  const previousId = codexSelectionId();
  state.selection = { kind: "codex", runId: id };
  if (id !== null) state.lastCodexRunId = id;
  dispatchInspector = null;
  dispatchList?.select(null);
  $("dispatch-detail").hidden = true;
  resetView();
  for (const run of runs) {
    if (run.run_id !== id && run.run_id !== previousId) continue;
    rows.get(run.run_id)?.button.setAttribute("aria-pressed", String(run.run_id === id));
    updateBudget(run);
  }
  $("detail").hidden = !id;
  $("detail-empty").hidden = Boolean(id);
  showSwitcher(run);
  showBanner();
  $("artifacts-content").replaceChildren();
  for (const panel of ["reply", "artifacts", "stream-scroll"]) $(panel).scrollTop = 0;
  if (run) {
    setTab(terminal(run) ? "reply" : "stream");
    showOverview(run);
    showArtifacts(run);
    pollDetail();
    pollArtifacts();
    pollBudgets();
  }
}

function showArtifactBadge(run) {
  const state = R.verificationState(run, artifactCache.get(run.run_id)?.payload?.verification);
  const indicator = $("artifacts-indicator");
  indicator.hidden = !state;
  indicator.dataset.tone = state ?? "";
  $("tab-artifacts").dataset.alert = indicator.dataset.alert = String(state === "bad");
  indicator.textContent = state === "bad" ? "!" : state === "good" ? "✓" : "";
  indicator.setAttribute("aria-label", state === "bad" ? "验证失败" : state === "good" ? "验证通过" : "");
}

function metricContext(run) {
  return { run, usage: view.usage, commandCount: view.cursor.generation === null ? null : view.cursor.count, elapsed: elapsed(run) };
}

function updateMetrics(run) {
  const context = metricContext(run);
  view.metricsClock = context.elapsed;
  view.artifacts?.updateMetrics(context);
}

function fileChangeWorkspaceDir(run) {
  if (run.workspace_dir) return run.workspace_dir;
  if (!run.workspace_rel || workspaceUris.length !== 1) return null;
  try {
    const uri = new URL(workspaceUris[0]);
    if (uri.protocol !== "file:" || uri.hostname || uri.search || uri.hash) return null;
    const root = decodeURIComponent(uri.pathname);
    return run.workspace_rel === "." ? root : root.replace(/\/+$/, "") + "/" + run.workspace_rel;
  } catch {
    return null;
  }
}

function toggleDiffFoldUnchanged() {
  diffFoldUnchanged = !diffFoldUnchanged;
  try { localStorage.setItem("codexMonitor.diffFoldUnchanged", String(diffFoldUnchanged)); } catch {}
  view.artifacts?.setFoldUnchanged(diffFoldUnchanged);
  syncFileChangeDiffs(selectedRun());
}

function diffFoldOptions() {
  return { foldUnchanged: diffFoldUnchanged, onToggleFoldUnchanged: toggleDiffFoldUnchanged };
}

function syncFileChangeDiffs(run, items = view.fileChanges) {
  const cached = artifactCache.get(run.run_id);
  const patch = cached?.payload?.patch;
  const text = patch?.text ?? "";
  if (text !== view.diffPatchText) {
    view.diffPatchText = text;
    view.diffIndex = R.buildDiffIndex(text);
  }
  const context = { run, patch, diffIndex: view.diffIndex, workspaceDir: fileChangeWorkspaceDir(run),
    artifactsLoading: !cached && !view.artifactsError, onRequestArtifacts: pollArtifacts, ...diffFoldOptions() };
  for (const details of items) R.hydrateFileDiff(details, context);
}

function showArtifacts(run, error = false) {
  const target = $("artifacts-content");
  const cached = artifactCache.get(run.run_id);
  view.artifactsError = error;
  syncFileChangeDiffs(run);
  showArtifactBadge(run);
  if (!cached) {
    target.replaceChildren(el("p", "empty-state", error ? "暂时无法读取变更与验证，下次刷新时重试" : "正在读取变更与验证…"));
    return;
  }
  const openPaths = new Set(Array.from(target.querySelectorAll("details"))
    .filter((details) => details.open && details.dataset.path).map((details) => details.dataset.path));
  const context = metricContext(run);
  view.metricsClock = context.elapsed;
  view.artifacts = R.renderArtifacts(cached.payload, {
    ...context, eventFiles: Array.from(view.eventFiles.values()), diffIndex: view.diffIndex, ...diffFoldOptions(),
  }, openPaths);
  target.replaceChildren(view.artifacts.root);
}

async function pollArtifacts() {
  const run = selectedRun();
  if (!run || artifactRequest) return;
  const stamp = JSON.stringify([run.revision, run.phase, terminal(run)]);
  const cached = artifactCache.get(run.run_id);
  if (terminal(run) && cached?.stamp === stamp) return;
  const controller = new AbortController();
  const { signal } = controller;
  artifactRequest = controller;
  try {
    const path = "/api/runs/" + encodeURIComponent(run.run_id) + "/artifacts";
    const response = await get(path, scopeParams(), signal, cached?.etag ? { "If-None-Match": cached.etag } : {});
    if (signal.aborted) return;
    if (response.status === 304 && cached) {
      cached.stamp = stamp;
      return;
    }
    if (!response.ok) throw new Error("Artifacts unavailable");
    const payload = await response.json();
    if (signal.aborted) return;
    artifactCache.set(run.run_id, { stamp, etag: response.headers.get("ETag"), payload });
    showArtifacts(selectedRun());
  } catch {
    if (!signal.aborted && !cached) showArtifacts(selectedRun(), true);
  } finally {
    if (artifactRequest === controller) artifactRequest = null;
  }
}

function scopeParams() {
  const query = new URLSearchParams({ scope });
  if (conversationId !== null) query.set("conversationId", conversationId);
  for (const uri of workspaceUris) query.append("workspaceUri", uri);
  return query;
}

function get(path, query, signal, extra = {}) {
  const url = query == null ? path : `${path}?${query}`;
  return fetch(url, { signal, cache: "no-store", headers: { "X-Sidecar-Token": token, ...extra } });
}

let gpuRequest = null;
let gpuETag = null;
let gpuPayload = null;
let gpuProbePending = false;
let lastAutoProbeAt = -Infinity;
let gpuProbeFollowup;
const gpuProbeButton = $("gpu-probe-btn");

function updateGpuAge() {
  const latest = (gpuPayload?.hosts ?? []).reduce((time, host) =>
    Number.isFinite(host.probed_at) ? Math.max(time, host.probed_at) : time, -Infinity);
  const age = $("gpu-age");
  const label = R.formatAge(latest);
  if (age.textContent !== label) age.textContent = label;
}

function updateGpuProbeIndicator() {
  const busy = Boolean(gpuPayload?.probe_in_flight || gpuProbePending);
  gpuProbeButton.classList.toggle("spinning", busy);
  gpuProbeButton.setAttribute("aria-busy", String(busy));
}

function maybeAutoProbe(payload) {
  const now = Date.now();
  if (document.hidden || !$("gpu-panel").open || payload.probe_in_flight || gpuProbePending ||
      now - lastAutoProbeAt < 15000) return;
  const interval = payload.auto_probe_interval_s || 60;
  if ((payload.hosts ?? []).some((host) => host.monitor_probe === "auto" && host.endpoint_configured !== false &&
      (host.last_attempt_at == null || now / 1000 - host.last_attempt_at >= interval))) {
    lastAutoProbeAt = now;
    triggerGpuProbe(null, "auto");
  }
}

function pollGpu() {
  if (gpuRequest) return gpuRequest.promise;
  const controller = new AbortController();
  const promise = readGpu(controller.signal).finally(() => {
    if (gpuRequest?.controller === controller) gpuRequest = null;
  });
  gpuRequest = { controller, promise };
  return promise;
}

async function readGpu(signal) {
  try {
    const headers = gpuETag ? { "If-None-Match": gpuETag } : {};
    const response = await get("/api/gpu", null, signal, headers);
    if (signal.aborted) return;
    if (response.status === 304) {
      if (gpuPayload) maybeAutoProbe(gpuPayload);
      return;
    }
    if (!response.ok) throw new Error("GPU inventory unavailable");
    const payload = await response.json();
    if (signal.aborted) return;
    gpuPayload = payload;
    gpuETag = response.headers.get("ETag");
    R.renderGpuSummary($("gpu-summary"), payload.summary);
    R.syncGpuPanel($("gpu-content"), payload, { onProbeHost: (id) => triggerGpuProbe([id], "manual") });
    updateGpuAge();
    updateGpuProbeIndicator();
    maybeAutoProbe(payload);
  } catch {
    if (!signal.aborted && !gpuPayload) $("gpu-content").textContent = "暂时无法读取集群算力";
  }
}

async function triggerGpuProbe(hosts, reason) {
  if (gpuProbePending) return;
  clearTimeout(gpuProbeFollowup);
  gpuProbePending = true;
  updateGpuProbeIndicator();
  try {
    const response = await fetch("/api/gpu/probe", {
      method: "POST",
      headers: { "X-Sidecar-Token": token, "Content-Type": "application/json" },
      body: JSON.stringify(hosts ? { hosts, reason } : { reason }),
    });
    if (!response.ok) throw new Error("GPU probe unavailable");
  } catch {
    gpuProbePending = false;
    updateGpuProbeIndicator();
    return;
  }
  gpuProbeFollowup = setTimeout(async () => {
    await pollGpu();
    gpuProbePending = false;
    updateGpuProbeIndicator();
    if (gpuPayload?.probe_in_flight) gpuProbeFollowup = setTimeout(pollGpu, 2500);
  }, 1500);
}

let dispatchRequest = null;
let dispatchList = null;
let dispatchInspector = null;
let dispatchError = false;
const dispatchHeader = $("dispatch-detail-header");
const dispatchTabList = $("dispatch-tabs");
const dispatchTabs = Array.from(dispatchTabList.querySelectorAll("button"));
const dispatchPanels = dispatchTabs.map((button) => $("dispatch-" + button.dataset.tab));

function setDispatchTab(index) {
  dispatchTabs.forEach((button, i) => {
    const selected = i === index;
    button.setAttribute("aria-selected", String(selected));
    button.setAttribute("tabindex", selected ? "0" : "-1");
    dispatchPanels[i].hidden = !selected;
  });
}

dispatchTabs.forEach((button, index) => {
  button.addEventListener("click", () => setDispatchTab(index));
  button.addEventListener("keydown", (event) => {
    const shortcuts = new Map([
      ["ArrowRight", (index + 1) % dispatchTabs.length],
      ["ArrowLeft", (index + dispatchTabs.length - 1) % dispatchTabs.length],
      ["Home", 0], ["End", dispatchTabs.length - 1],
    ]);
    if (!shortcuts.has(event.key)) return;
    event.preventDefault();
    const next = shortcuts.get(event.key);
    setDispatchTab(next);
    dispatchTabs[next].focus();
  });
});

function clearDispatchDetail(message) {
  dispatchInspector = null;
  dispatchTabList.hidden = true;
  for (const panel of dispatchPanels) {
    panel.replaceChildren();
    panel.hidden = true;
  }
  if (message) {
    const status = el("p", "dispatch-meta", message);
    status.setAttribute("role", "status");
    dispatchHeader.replaceChildren(status);
  } else dispatchHeader.replaceChildren();
}

function captureDispatchFocus() {
  const focused = document.activeElement;
  const container = [dispatchHeader, ...dispatchPanels].find((node) => node.contains(focused));
  const control = focused?.dataset.dispatchFocus;
  if (!container || !control) return null;
  const row = Array.from(container.querySelectorAll("details")).find((node) => node.contains(focused));
  const taskId = row?.dataset.taskId;
  return () => {
    const currentRow = taskId === undefined ? null : Array.from(container.querySelectorAll("details"))
      .find((node) => node.dataset.taskId === taskId && !node.hidden);
    const summary = currentRow?.querySelectorAll("summary")[0];
    const buttons = Array.from((currentRow ?? container).querySelectorAll("button"));
    const replacement = control === "summary" ? summary : buttons.find((button) =>
      button.dataset.dispatchFocus === control && !button.disabled &&
      (taskId === undefined || currentRow?.open));
    const fallback = Array.from(container.querySelectorAll("button")).find((button) => button.dataset.filter)
      ?? (container === dispatchHeader ? dispatchTabs.find((_, i) => !dispatchPanels[i].hidden) : container);
    (replacement ?? summary ?? fallback)?.focus({ preventScroll: true });
  };
}

function showDispatchDetail(run) {
  const sameRun = dispatchInspector?.key === R.dispatchKey(run);
  const leases = Object.fromEntries(Object.entries(state.dispatchPayload?.leases?.hosts ?? {})
    .filter(([, entries]) => Object.hasOwn(entries, run.run_dir))
    .map(([host, entries]) => [host, entries[run.run_dir]]));
  const signature = JSON.stringify([run, leases]);
  if (sameRun && dispatchInspector.signature === signature) return;
  const restoreFocus = sameRun ? captureDispatchFocus() : null;
  const tasks = $("dispatch-tasks");
  const openTasks = new Map();
  if (sameRun) {
    for (const row of tasks.querySelectorAll("details")) openTasks.set(row.dataset.taskId, row.open);
  }
  const filter = sameRun
    ? Array.from(tasks.querySelectorAll("div")).find((node) => node.className === "dispatch-filters")?.dataset.selected
    : null;
  const detail = R.renderDispatchDetail(run, leases, { openTasks, filter: filter ?? "all" });
  dispatchHeader.replaceChildren(detail.header);
  dispatchPanels.forEach((panel, i) => {
    panel.replaceChildren(detail[dispatchTabs[i].dataset.tab]);
    if (!sameRun) panel.scrollTop = 0;
  });
  if (!sameRun) setDispatchTab(0);
  dispatchTabList.hidden = false;
  restoreFocus?.();
  dispatchInspector = { key: R.dispatchKey(run), run, signature };
  R.updateDispatchTimes($("dispatch-detail"), Date.now() / 1000);
}

function selectDispatch(key) {
  const run = state.dispatchPayload?.runs.find((candidate) => R.dispatchKey(candidate) === key);
  if (!run) return;
  const previousId = codexSelectionId();
  detailRequest?.abort();
  artifactRequest?.abort();
  detailRequest = artifactRequest = null;
  state.selection = { kind: "dispatch", key };
  setDetailCollapsed(false);
  rows.get(previousId)?.button.setAttribute("aria-pressed", "false");
  drawerOpen = false;
  dispatchList?.select(key);
  showDispatchDetail(run);
  $("detail").hidden = $("detail-empty").hidden = true;
  $("dispatch-detail").hidden = false;
  showSwitcher();
  showBanner();
  if (window.matchMedia?.("(width < 720px)").matches) $("switcher-bar").focus({ preventScroll: true });
}

function tickDispatch(now = Date.now() / 1000) {
  const key = state.selection.kind === "dispatch" ? state.selection.key : null;
  dispatchList?.update(now, key);
  showDispatchSummary();
  if (dispatchList) R.updateDispatchTimes(dispatchList.root, now);
  if (key !== null) R.updateDispatchTimes($("dispatch-detail"), now);
}

function showDispatchSummary() {
  const node = $("dispatch-summary");
  const label = dispatchError ? "读取失败" : (dispatchList?.summary || "读取中");
  if (node.textContent !== label) node.textContent = label;
}

async function pollDispatch() {
  if (dispatchRequest) return;
  const controller = new AbortController();
  dispatchRequest = controller;
  const { signal } = controller;
  try {
    const headers = state.dispatchEtag ? { "If-None-Match": state.dispatchEtag } : {};
    const response = await get("/api/dispatch", scopeParams(), signal, headers);
    if (signal.aborted) return;
    if (response.status === 304) {
      dispatchError = false;
      showDispatchSummary();
      return;
    }
    if (!response.ok) throw new Error("Dispatch unavailable");
    const payload = await response.json();
    if (signal.aborted) return;
    dispatchError = false;
    state.dispatchPayload = payload;
    const content = $("dispatch-content");
    const focused = document.activeElement;
    const focusedKey = content.contains(focused) ? focused?.dataset.dispatchKey : null;
    dispatchList = R.renderDispatch(payload, selectDispatch, dispatchList?.archive.open);
    content.replaceChildren(dispatchList.root);
    $("dispatch-count").textContent = String(payload.active_count ?? 0);
    if (state.selection.kind === "dispatch") {
      const run = payload.runs.find((candidate) => R.dispatchKey(candidate) === state.selection.key);
      if (run) {
        showDispatchDetail(run);
        showSwitcher();
      } else {
        const fallback = runs.find((candidate) => candidate.run_id === state.lastCodexRunId)
          ?? runs.find((candidate) => !terminal(candidate)) ?? runs[0];
        selectRun(fallback?.run_id ?? null);
      }
    }
    tickDispatch();
    state.dispatchEtag = response.headers.get("ETag");
    if (focusedKey) content.querySelectorAll("button").forEach((card) => {
      if (card.dataset.dispatchKey === focusedKey) card.focus({ preventScroll: true });
    });
  } catch {
    if (!signal.aborted) {
      dispatchError = true;
      showDispatchSummary();
      if (state.selection.kind === "dispatch" && !dispatchInspector) {
        clearDispatchDetail("所选范围的调度详情读取失败，刷新后可重试。");
      }
    }
  } finally {
    if (dispatchRequest === controller) dispatchRequest = null;
  }
}

function eventStamp(run) {
  // The server can report an incomplete tail when a run finishes without writing more events.
  return JSON.stringify([run.has_events, run.events_size, run.events_mtime, run.phase, run.recovered]);
}

async function drain(run, cursor, signal, onPage = () => {}) {
  const query = scopeParams();
  const stamp = eventStamp(run);
  const path = `/api/runs/${encodeURIComponent(run.run_id)}/events`;
  let replayed = false;
  while (!signal.aborted) {
    query.set("offset", cursor.offset);
    if (cursor.generation === null) query.delete("generation");
    else query.set("generation", cursor.generation);
    const response = await get(path, query, signal);
    if (signal.aborted) return;
    if (response.status === 409 && !replayed) {
      replayed = true;
      Object.assign(cursor, cleanCursor());
      onPage(null, true);
      continue;
    }
    if (!response.ok) throw new Error("Events unavailable");
    const page = await response.json();
    if (signal.aborted) return;
    const reset = cursor.generation !== null && (page.generation !== cursor.generation || page.offset !== cursor.offset);
    if (reset) Object.assign(cursor, cleanCursor());
    cursor.offset = page.next_offset;
    cursor.generation = page.generation;
    cursor.count += page.events.filter(({ kind }) => kind === "command_completed").length;
    onPage(page, reset);
    if (!page.has_more) {
      cursor.stamp = stamp;
      return;
    }
    // Stage 1 can scan a long partial line without advancing the public byte offset.
  }
}

async function pollDetail() {
  const run = selectedRun();
  if (!run || detailRequest) return;
  const cursor = view.cursor;
  if (terminal(run) && cursor.stamp === eventStamp(run)) return;
  const controller = new AbortController();
  detailRequest = controller;
  try {
    await drain(run, cursor, controller.signal, (page, reset) => {
      const current = selectedRun();
      if (!current || current.run_id !== run.run_id) return;
      if (reset) resetView(view);
      let eventFilesChanged = false;
      if (page) {
        view.stamp = eventStamp(run);
        view.lastOutput = page.idle_s == null ? null : Date.parse(page.as_of) - page.idle_s * 1000;
        eventFilesChanged = applyEvents(current, page);
      }
      const cached = artifactCache.get(run.run_id);
      if ((reset || eventFilesChanged) && cached && !cached.payload?.patch?.text?.trim()) showArtifacts(current);
    });
    if (!controller.signal.aborted) budgets.set(run.run_id, { ...cursor });
  } catch {
    if (!controller.signal.aborted) {
      view.streamError = "暂时无法读取事件，下次刷新时重试";
      showStreamNote();
    }
  } finally {
    if (detailRequest === controller) detailRequest = null;
  }
}

async function pollBudgets() {
  if (budgetRequest) return;
  const queue = runs.filter((run) => run.run_id !== codexSelectionId() && budgets.get(run.run_id)?.stamp !== eventStamp(run));
  if (!queue.length) return;
  const controller = new AbortController();
  budgetRequest = controller;
  async function worker() {
    while (queue.length && !controller.signal.aborted) {
      const run = queue.shift();
      if (run.run_id === codexSelectionId()) continue;
      const cursor = { ...(budgets.get(run.run_id) ?? cleanCursor()) };
      try {
        if (run.has_events) await drain(run, cursor, controller.signal);
        else Object.assign(cursor, cleanCursor(), { stamp: eventStamp(run) });
        if (!controller.signal.aborted && run.run_id !== codexSelectionId()) {
          budgets.set(run.run_id, cursor);
          updateBudget(run);
        }
      } catch {
        // The next poll retries an unavailable event stream.
      }
    }
  }
  try {
    await Promise.all(Array.from({ length: Math.min(3, queue.length) }, worker));
  } finally {
    if (budgetRequest === controller) budgetRequest = null;
  }
}

function setStatus(state, text) {
  $("status").dataset.state = state;
  if ($("status").textContent !== text) $("status").textContent = text;
}

async function fetchRunsPage(cursor, signal, cached) {
  const query = scopeParams();
  if (cursor !== null) query.set("cursor", cursor);
  const response = await get("/api/runs", query, signal, cached?.etag ? { "If-None-Match": cached.etag } : {});
  if (response.status === 304 && cached) return cached;
  if (!response.ok) throw new Error(response.status === 401 ? "访问未授权" : "连接中断");
  const { runs, next_cursor } = await response.json();
  return { cursor, etag: response.headers.get("ETag"), runs, next_cursor };
}

function applyPages(nextPages, fromLoadMore = false) {
  const previous = selectedRun();
  const firstLoad = !pages.length;
  pages = nextPages;
  loadedPages = pages.length;
  nextCursor = pages[pages.length - 1].next_cursor;
  const visible = new Map();
  for (const page of pages) {
    for (const run of page.runs) if (!visible.has(run.run_id)) visible.set(run.run_id, run);
  }
  runs = Array.from(visible.values());
  const newestActive = runs.find((run) => !terminal(run));
  const newActive = runs.find((run) => !terminal(run) && !seenRunIds.has(run.run_id));
  for (const run of runs) seenRunIds.add(run.run_id);
  for (const cache of [budgets, rows, artifactCache]) {
    for (const id of cache.keys()) if (!visible.has(id)) cache.delete(id);
  }
  showRuns();
  if (state.selection.kind === "dispatch") return;
  const selected = visible.get(codexSelectionId());
  if (!selected) {
    userPinnedHistory = false;
    selectRun((newestActive ?? runs[0])?.run_id ?? null);
  } else if (!firstLoad && !fromLoadMore && newActive && terminal(selected) && !userPinnedHistory) {
    selectRun(newActive.run_id);
  } else {
    showOverview(selected);
    showSwitcher(selected);
    showBanner();
    if (previous && (terminal(previous) !== terminal(selected) ||
      previous.workspace_dir !== selected.workspace_dir || previous.workspace_rel !== selected.workspace_rel)) {
      syncFileChangeDiffs(selected);
    }
  }
}

function schedulePoll() {
  timer = setTimeout(poll, document.hidden ? 60000 : runs.some((run) => !terminal(run)) ? 1500 : 3000);
}

async function poll() {
  if (listRequest || moreRequest) return;
  clearTimeout(timer);
  updateGpuAge();
  const controller = new AbortController();
  listRequest = controller;
  const { signal } = controller;
  try {
    const nextPages = [];
    let cursor = null;
    let changed = false;
    for (let i = 0; i < loadedPages; i++) {
      const cached = pages[i];
      const pendingPage = fetchRunsPage(cursor, signal, cached?.cursor === cursor ? cached : null);
      if (i === 0) pollGpu();
      const page = await pendingPage;
      if (signal.aborted) return;
      changed ||= page !== cached;
      nextPages.push(page);
      cursor = page.next_cursor;
      if (cursor === null) break;
    }
    if (changed || nextPages.length !== pages.length) applyPages(nextPages);
    setStatus("live", "已连接");
    pollDetail();
    pollArtifacts();
    pollBudgets();
  } catch (error) {
    if (!signal.aborted) setStatus("error", error.message === "访问未授权" ? error.message : "连接中断");
  } finally {
    if (!signal.aborted && listRequest === controller) {
      listRequest = null;
      pollDispatch();
      schedulePoll();
    }
  }
}

async function loadMore() {
  if (!nextCursor || moreRequest) return;
  clearTimeout(timer);
  listRequest?.abort();
  listRequest = null;
  const controller = new AbortController();
  moreRequest = controller;
  const { signal } = controller;
  showLoadMore();
  try {
    const page = await fetchRunsPage(nextCursor, signal);
    if (signal.aborted) return;
    applyPages([...pages, page], true);
    setStatus("live", "已连接");
    pollBudgets();
  } catch (error) {
    if (!signal.aborted) setStatus("error", error.message === "访问未授权" ? error.message : "连接中断");
  } finally {
    if (moreRequest === controller) {
      moreRequest = null;
      showLoadMore();
      schedulePoll();
    }
  }
}

function refresh(clear = false) {
  clearTimeout(timer);
  listRequest?.abort();
  listRequest = null;
  detailRequest?.abort();
  budgetRequest?.abort();
  detailRequest = budgetRequest = null;
  if (clear) {
    dispatchRequest?.abort();
    dispatchRequest = null;
    state.dispatchEtag = null;
    state.dispatchPayload = null;
    dispatchList = null;
    dispatchError = false;
    $("dispatch-content").replaceChildren();
    showDispatchSummary();
    $("dispatch-count").textContent = "0";
    artifactRequest?.abort();
    moreRequest?.abort();
    artifactRequest = moreRequest = null;
    pages = [];
    loadedPages = 1;
    runs = [];
    nextCursor = null;
    budgets.clear();
    artifactCache.clear();
    seenRunIds.clear();
    groupOpen.clear();
    rows.clear();
    userPinnedHistory = false;
    drawerOpen = false;
    const isDispatch = state.selection.kind === "dispatch";
    clearDispatchDetail(isDispatch ? "正在读取所选范围的调度详情…" : null);
    if (isDispatch) showSwitcher();
    else selectRun(null);
    showRuns();
    setStatus("waiting", "连接中");
  }
  if (moreRequest) pollDetail();
  else poll();
}

function showPalette() {
  document.documentElement.dataset.palette = palette;
  const label = "配色主题：" + paletteLabels[palette];
  paletteToggle.dataset.palette = palette;
  paletteToggle.setAttribute("title", label);
  paletteToggle.setAttribute("aria-label", label);
  for (const option of paletteOptions) {
    option.setAttribute("aria-checked", String(option.dataset.palette === palette));
  }
}

function setPaletteMenuOpen(open, option) {
  paletteMenu.hidden = !open;
  paletteToggle.setAttribute("aria-expanded", String(open));
  if (open) {
    const focused = option ?? paletteOptions.find((item) => item.getAttribute("aria-checked") === "true") ?? paletteOptions[0];
    focused.focus({ preventScroll: true });
  }
}

function wireToggle(id, attribute, activate) {
  const buttons = Array.from($(id).querySelectorAll("button"));
  for (const button of buttons) {
    button.addEventListener("click", () => {
      for (const toggle of buttons) toggle.setAttribute("aria-pressed", String(toggle === button));
      activate(button.dataset[attribute]);
    });
  }
}

wireToggle("scopes", "scope", (value) => {
  if (scope === value) return;
  scope = value;
  refresh(true);
});
wireToggle("status-filters", "status", (value) => {
  statusFilter = value;
  showRuns();
});
wireToggle("reply-mode-toggle", "mode", (value) => {
  replyMode = value;
  if (selectedRun()) showReply(selectedRun());
});
for (const [key, label] of Object.entries(eventLabels)) {
  const button = el("button", "filter-chip", label);
  const count = el("span", "filter-count");
  button.type = "button";
  button.dataset.filter = key;
  button.append(count);
  button.addEventListener("click", () => setEventFilter(key));
  eventFilters.set(key, { button, count });
  $("event-filters").append(button);
}
showEventFilters();

for (const [index, button] of tabButtons.entries()) {
  button.addEventListener("click", () => setTab(button.dataset.tab));
  button.addEventListener("keydown", (event) => {
    const last = tabButtons.length - 1;
    const target = { ArrowLeft: index === 0 ? last : index - 1,
      ArrowRight: index === last ? 0 : index + 1, Home: 0, End: last };
    if (!Object.hasOwn(target, event.key)) return;
    event.preventDefault();
    setTab(tabButtons[target[event.key]].dataset.tab, true);
  });
}

$("brand-icon").append(R.icon("terminal"));
$("search-icon").append(R.icon("search"));
gpuProbeButton.append(R.icon("refresh"));
gpuProbeButton.addEventListener("click", (event) => {
  event.preventDefault();
  event.stopPropagation();
  triggerGpuProbe(null, "manual");
});
const sidebarToggle = $("sidebar-toggle");
sidebarToggle.append(R.icon("sidebar"));
sidebarToggle.addEventListener("click", () => {
  sidebarCollapsed = !sidebarCollapsed;
  try { localStorage.setItem("codexMonitor.sidebarCollapsed", String(sidebarCollapsed)); } catch {}
  showSidebarState();
});
showSidebarState();
showDetailState();
$("detail-toggle").addEventListener("click", () => setDetailCollapsed(!detailCollapsed));
showPalette();
paletteToggle.addEventListener("click", () => setPaletteMenuOpen(paletteMenu.hidden));
paletteToggle.addEventListener("keydown", (event) => {
  if (!paletteMenu.hidden || !["ArrowDown", "ArrowUp"].includes(event.key)) return;
  event.preventDefault();
  setPaletteMenuOpen(true, event.key === "ArrowDown" ? paletteOptions[0] : paletteOptions.at(-1));
});
paletteMenu.addEventListener("keydown", (event) => {
  const length = paletteOptions.length;
  const current = paletteOptions.indexOf(document.activeElement);
  let next;
  switch (event.key) {
    case "ArrowDown": next = (current + 1) % length; break;
    case "ArrowUp": next = (current > 0 ? current : length) - 1; break;
    case "Home": next = 0; break;
    case "End": next = length - 1; break;
    case "Tab":
      // Resume native tab navigation from the menu button in either direction.
      paletteToggle.focus({ preventScroll: true });
      setPaletteMenuOpen(false);
      return;
    default: return;
  }
  event.preventDefault();
  paletteOptions[next].focus({ preventScroll: true });
});
for (const option of paletteOptions) {
  option.addEventListener("click", () => {
    palette = option.dataset.palette;
    try { localStorage.setItem(paletteStorageKey, palette); } catch {}
    showPalette();
    setPaletteMenuOpen(false);
    paletteToggle.focus({ preventScroll: true });
  });
}
const palettePicker = paletteToggle.parentNode;
palettePicker.addEventListener("focusout", (event) => {
  if (!paletteMenu.hidden && !palettePicker.contains(event.relatedTarget)) setPaletteMenuOpen(false);
});
function dismissPaletteOutside(event) {
  if (!paletteMenu.hidden && !palettePicker.contains(event.target)) setPaletteMenuOpen(false);
}
document.addEventListener("pointerdown", dismissPaletteOutside);
document.addEventListener("click", dismissPaletteOutside);
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || paletteMenu.hidden) return;
  event.preventDefault();
  setPaletteMenuOpen(false);
  paletteToggle.focus({ preventScroll: true });
});
const refreshButton = $("refresh");
let refreshFeedbackTimer;
refreshButton.append(R.icon("refresh"));
refreshButton.addEventListener("click", () => {
  clearTimeout(refreshFeedbackTimer);
  refreshButton.dataset.refreshing = "true";
  refreshFeedbackTimer = setTimeout(() => { delete refreshButton.dataset.refreshing; }, 450);
  gpuRequest?.controller.abort();
  gpuRequest = null;
  gpuETag = null;
  pollGpu();
  refresh(false);
});
$("load-more").addEventListener("click", loadMore);
$("run-search").addEventListener("input", showRuns);
$("switcher-bar").addEventListener("click", () => {
  drawerOpen = !drawerOpen;
  showSwitcher();
});
window.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.defaultPrevented || !drawerOpen
      || !(state.selection.kind === "dispatch" || selectedRun())
      || window.matchMedia?.("(width < 720px)").matches === false) return;
  const focused = document.activeElement;
  if (focused === $("run-search")) return;
  const focusInDrawer = $("sidebar").contains(focused);
  drawerOpen = false;
  showSwitcher();
  if (focusInDrawer) $("switcher-bar").focus({ preventScroll: true });
  event.preventDefault();
});
$("live-banner").addEventListener("click", () => {
  const run = runs.find((candidate) => !terminal(candidate));
  if (run) {
    selectRun(run.run_id, { userInitiated: true });
    setTab("stream", true);
  }
});
$("order-toggle").addEventListener("click", () => {
  order = order === "asc" ? "desc" : "asc";
  $("order-toggle").textContent = order === "asc" ? "正序" : "倒序";
  $("jump-bottom").textContent = order === "desc" ? "回到顶部" : "回到底部";
  if (!view) return;
  const ordered = view.timeline.map(({ node }) => node);
  if (order === "desc") ordered.reverse();
  $("timeline").replaceChildren(...ordered);
  scrollToLatest();
});
$("stream-scroll").addEventListener("scroll", () => {
  if (activeTab === "stream") syncFollowLatest();
});
$("jump-bottom").addEventListener("click", scrollToLatest);
document.addEventListener("visibilitychange", () => refresh());

function object(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function syncThemeScheme() {
  if (typeof getComputedStyle !== "function") return;
  const root = document.documentElement;
  // Sample the host-mapped background through Linear.
  if (palette !== "linear") root.dataset.palette = "linear";
  let background;
  try {
    background = getComputedStyle(root).backgroundColor;
  } finally {
    root.dataset.palette = palette;
  }
  const match = /^(rgba?\(|color\(srgb\s+)([^()]+)\)$/.exec(background);
  if (!match) return;
  const channels = match[2].trim().split(/\s*[,/]\s*|\s+/);
  if (channels.length < 3 || channels.length > 4 || channels.includes("")) return;
  const [r, g, b, alpha = 1] = channels.map(Number);
  if (![r, g, b, alpha].every(Number.isFinite) || alpha === 0) return;
  const scale = match[1].startsWith("rgb") ? 255 : 1;
  const lum = (0.2126 * r + 0.7152 * g + 0.0722 * b) / scale;
  root.dataset.theme = lum < 0.5 ? "dark" : "light";
}

window.addEventListener("message", (event) => {
  if (event.source !== window.parent || !object(event.data) || !object(event.data.payload)) return;
  const { type, payload } = event.data;
  if (type === "theme-change" && object(payload.cssVariables)) {
    const url = new URL("/static/style.css", window.location.href).href;
    const sheet = Array.from(document.styleSheets).find(({ href }) => href === url);
    const rule = Array.from(sheet?.cssRules ?? []).find(({ selectorText }) => selectorText === "html:root");
    if (!rule) return;
    for (const [name, value] of Object.entries(payload.cssVariables)) {
      if (/^--[\w-]+$/.test(name) && typeof value === "string") rule.style.setProperty(name, value);
    }
    syncThemeScheme();
  }
  if (type === "workspace-change" && Array.isArray(payload.workspaceUris)
      && payload.workspaceUris.every((uri) => typeof uri === "string")) {
    const next = Array.from(new Set(payload.workspaceUris)).sort();
    if (JSON.stringify(next) !== JSON.stringify(workspaceUris)) {
      workspaceUris = next;
      refresh(true);
    }
  }
});

syncThemeScheme();
setInterval(updateClocks, 1000);
setInterval(updateGpuAge, 15000);
setInterval(tickDispatch, 30000);
poll();
