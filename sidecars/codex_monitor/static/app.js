"use strict";

const boot = new URL(window.location.href);
let priorState;
try {
  const state = history.state;
  if (object(state)) priorState = state;
} catch {}
const token = boot.searchParams.get("token") || (typeof priorState?.token === "string" ? priorState.token : "");
const conversationId = boot.searchParams.get("conversationId");
if (boot.searchParams.has("token")) {
  boot.searchParams.delete("token");
  try { history.replaceState({ ...(priorState ?? {}), token }, "", boot.pathname + boot.search + boot.hash); } catch {}
}

const $ = (id) => document.getElementById(id);
const R = window.CodexMonitorRender;
const { el, terminal, unifiedStatus, runName } = R;
const eventLabels = {
  all: "全部", command: "命令", file: "文件", reasoning: "思考", message: "播报", error: "错误",
};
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
let selectedId = null;
let view = null;
let timer;
let listRequest;
let moreRequest;
let detailRequest;
let budgetRequest;
let artifactRequest;
let userPinnedHistory = false;
let drawerOpen = false;
let statusFilter = "all";
let eventFilter = "all";
let activeTab = "stream";
let order = "asc";
let replyMode = "rendered";
let followBottom = true;

function selectedRun() {
  return runs.find((run) => run.run_id === selectedId);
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
  const count = run.run_id === selectedId && view.cursor.generation !== null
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
    button.addEventListener("click", () => selectRun(run.run_id, { userInitiated: true }));
    row = { button, clock: el("span", "clock"), budget: el("span", "budget") };
    rows.set(run.run_id, row);
  }
  row.button.setAttribute("aria-pressed", String(run.run_id === selectedId));
  const status = unifiedStatus(run);
  const title = el("strong", "truncate", runName(run));
  title.title = runName(run);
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
  const sidebar = $("sidebar");
  const scrollTop = sidebar.scrollTop;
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
  sidebar.scrollTop = scrollTop;
  if (focused && list.contains(focused)) focused.focus({ preventScroll: true });
  const total = runs.length + (nextCursor ? "+" : "") + " 项";
  const count = filtered ? matches.length + " / " + total : total;
  $("run-count").textContent = $("switcher-count").textContent = count;
  showLoadMore();
}

function showLoadMore() {
  const button = $("load-more");
  button.hidden = !nextCursor;
  button.disabled = Boolean(moreRequest);
  button.textContent = moreRequest ? "加载中…" : "加载更多";
}

function showSwitcher(run = selectedRun()) {
  const open = drawerOpen || !run;
  $("sidebar").dataset.open = String(open);
  $("switcher-bar").setAttribute("aria-expanded", String(open));
  const title = $("switcher-title");
  if (run) {
    const status = unifiedStatus(run);
    title.replaceChildren(R.dot(status), el("span", "truncate", runName(run)));
    $("switcher-bar").setAttribute("aria-label", status.label + " · " + runName(run) + " · 任务列表");
  } else {
    title.textContent = "任务列表";
    $("switcher-bar").setAttribute("aria-label", "任务列表");
  }
}

function showBanner() {
  const active = runs.filter((run) => !terminal(run));
  const banner = $("live-banner");
  banner.hidden = !userPinnedHistory || !active.length || active.some((run) => run.run_id === selectedId);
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
  $("detail-title").textContent = runName(run);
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
  if (tab === "stream" && order === "asc" && followBottom) scrollToBottom();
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
    const body = replyMode === "raw" ? el("pre", "raw-reply", text) : R.renderPrettyJson(text) ?? R.renderMarkdown(text);
    const label = message.final ? "最终回复" : "部分回复";
    const title = el("div", "reply-label", label);
    if (truncated) title.append(R.pill("已截断", "warm"));
    content.replaceChildren(title, body);
    $("reply-copy").replaceChildren(R.copyButton(text));
  }
  $("narrations").hidden = !earlier.length;
  $("narrations-title").textContent = "过程播报 (" + earlier.length + ")";
  if (view.narrations.length !== earlier.length || earlier.some((entry, i) => view.narrations[i] !== entry)) {
    $("narrations-content").replaceChildren(...earlier.map(({ event }) => R.renderNarration(event, false).node));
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

function nearBottom() {
  const scroll = $("stream-scroll");
  return scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight <= 48;
}

function scrollToBottom() {
  const scroll = $("stream-scroll");
  scroll.scrollTop = scroll.scrollHeight;
  followBottom = true;
  $("jump-bottom").hidden = true;
}

function setEventFilter(filter) {
  eventFilter = filter;
  if (view) {
    for (const { node, category } of view.timeline) node.hidden = filter !== "all" && filter !== category;
    showStreamNote();
    if (order === "asc" && followBottom && activeTab === "stream") scrollToBottom();
  }
  showEventFilters();
}

function applyEvents(run, page) {
  const added = document.createDocumentFragment();
  const shouldFollow = order === "asc" && activeTab === "stream" && nearBottom();
  let metricsChanged = false;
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
    node.hidden = eventFilter !== "all" && eventFilter !== category;
    view.counts[category] = (view.counts[category] ?? 0) + 1;
    view.timeline.push({ node, category });
    if (order === "asc") added.append(node);
    else added.prepend(node);
  }
  if (order === "asc") $("timeline").append(added);
  else $("timeline").prepend(added);
  view.incompleteTail = page.incomplete_tail;
  view.streamError = "";
  showStreamNote();
  showEventFilters();
  showActive(run);
  showReply(run);
  updateBudget(run);
  if (metricsChanged) updateMetrics(run);
  updateClocks();
  if (shouldFollow) scrollToBottom();
  else if (order === "asc" && activeTab === "stream") $("jump-bottom").hidden = nearBottom();
}

function cleanCursor() {
  return { offset: 0, generation: null, count: 0, stamp: null };
}

function resetView(cursor = cleanCursor()) {
  view = { cursor, active: new Map(), counts: {}, timeline: [], turn: 0, messages: [],
    narrations: [], usage: {}, streamError: "", incompleteTail: false };
  for (const id of ["timeline", "active-commands", "reply-content", "reply-copy", "narrations-content"]) $(id).replaceChildren();
  for (const id of ["active-section", "stream-indicator", "reply-indicator", "narrations", "jump-bottom"]) $(id).hidden = true;
  $("narrations").open = false;
  followBottom = true;
  showEventFilters();
  showStreamNote();
}

function selectRun(id, { userInitiated = false } = {}) {
  const run = runs.find(({ run_id }) => run_id === id);
  if (userInitiated) {
    userPinnedHistory = Boolean(run && terminal(run));
    drawerOpen = false;
  }
  if (id === selectedId) {
    showSwitcher(run);
    showBanner();
    return;
  }
  detailRequest?.abort();
  budgetRequest?.abort();
  artifactRequest?.abort();
  detailRequest = budgetRequest = artifactRequest = null;
  const previousId = selectedId;
  selectedId = id;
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

function showArtifacts(run, error = false) {
  const target = $("artifacts-content");
  const cached = artifactCache.get(run.run_id);
  showArtifactBadge(run);
  if (!cached) {
    target.replaceChildren(el("p", "empty-state", error ? "暂时无法读取变更与验证，下次刷新时重试" : "正在读取变更与验证…"));
    return;
  }
  const openPaths = new Set(Array.from(target.querySelectorAll("details"))
    .filter((details) => details.open && details.dataset.path).map((details) => details.dataset.path));
  const context = metricContext(run);
  view.metricsClock = context.elapsed;
  view.artifacts = R.renderArtifacts(cached.payload, context, openPaths);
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
  return fetch(`${path}?${query}`, { signal, cache: "no-store", headers: { "X-Sidecar-Token": token, ...extra } });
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
      if (reset) {
        const artifacts = view.artifacts;
        resetView(cursor);
        view.artifacts = artifacts;
      }
      if (page) {
        view.stamp = eventStamp(run);
        view.lastOutput = page.idle_s == null ? null : Date.parse(page.as_of) - page.idle_s * 1000;
        applyEvents(selectedRun(), page);
      }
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
  const queue = runs.filter((run) => run.run_id !== selectedId && budgets.get(run.run_id)?.stamp !== eventStamp(run));
  if (!queue.length) return;
  const controller = new AbortController();
  budgetRequest = controller;
  async function worker() {
    while (queue.length && !controller.signal.aborted) {
      const run = queue.shift();
      if (run.run_id === selectedId) continue;
      const cursor = { ...(budgets.get(run.run_id) ?? cleanCursor()) };
      try {
        if (run.has_events) await drain(run, cursor, controller.signal);
        else Object.assign(cursor, cleanCursor(), { stamp: eventStamp(run) });
        if (!controller.signal.aborted && run.run_id !== selectedId) {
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
  const selected = visible.get(selectedId);
  if (!selected) {
    userPinnedHistory = false;
    selectRun((newestActive ?? runs[0])?.run_id ?? null);
  } else if (!firstLoad && !fromLoadMore && newActive && terminal(selected) && !userPinnedHistory) {
    selectRun(newActive.run_id);
  } else {
    showOverview(selected);
    showSwitcher(selected);
    showBanner();
  }
}

function schedulePoll() {
  timer = setTimeout(poll, document.hidden ? 60000 : runs.some((run) => !terminal(run)) ? 1500 : 3000);
}

async function poll() {
  if (listRequest || moreRequest) return;
  clearTimeout(timer);
  const controller = new AbortController();
  listRequest = controller;
  const { signal } = controller;
  try {
    const nextPages = [];
    let cursor = null;
    let changed = false;
    for (let i = 0; i < loadedPages; i++) {
      const cached = pages[i];
      const page = await fetchRunsPage(cursor, signal, cached?.cursor === cursor ? cached : null);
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
    drawerOpen = true;
    selectRun(null);
    showRuns();
    setStatus("waiting", "连接中");
  }
  if (moreRequest) pollDetail();
  else poll();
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
$("refresh").append(R.icon("refresh"));
$("refresh").addEventListener("click", () => refresh());
$("load-more").addEventListener("click", loadMore);
$("run-search").addEventListener("input", showRuns);
$("switcher-bar").addEventListener("click", () => {
  drawerOpen = !drawerOpen;
  showSwitcher();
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
  if (!view) return;
  const ordered = view.timeline.map(({ node }) => node);
  if (order === "desc") ordered.reverse();
  $("timeline").replaceChildren(...ordered);
  if (order === "asc") scrollToBottom();
  else {
    $("stream-scroll").scrollTop = 0;
    $("jump-bottom").hidden = true;
  }
});
$("stream-scroll").addEventListener("scroll", () => {
  if (activeTab !== "stream" || order !== "asc") return;
  followBottom = nearBottom();
  $("jump-bottom").hidden = followBottom;
});
$("jump-bottom").addEventListener("click", scrollToBottom);
document.addEventListener("visibilitychange", () => refresh());

function object(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function syncThemeScheme() {
  if (typeof getComputedStyle !== "function") return;
  const root = document.documentElement;
  const background = getComputedStyle(root).backgroundColor;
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
poll();
