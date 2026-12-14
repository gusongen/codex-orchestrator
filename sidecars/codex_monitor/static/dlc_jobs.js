/* Personal DLC data is queried by the remote sidecar, never by an LLM. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const done = new Set(['Succeeded', 'Failed', 'Stopped']);
  const labels = {Creating:'创建中', Queuing:'排队中', Bidding:'竞价中', EnvPreparing:'准备环境',
    SanityChecking:'检查中', Running:'运行中', Restarting:'重启中', Stopping:'停止中',
    SucceededReserving:'已成功·资源保留', FailedReserving:'已失败·资源保留',
    Succeeded:'已成功', Failed:'已失败', Stopped:'已停止'};
  const regionName = {'cn-shanghai':'上海', 'cn-hangzhou':'杭州'};
  let payload = {jobs:[], regions:{}};
  let pending = false;
  let requesting = false;
  let manualRefreshing = false;
  let loadFailed = false;
  const refreshButton = $('dlc-refresh');
  refreshButton.append(window.CodexMonitorRender.icon('refresh'));
  function refreshState() {
    const busy = requesting || Boolean(payload.refreshing && !loadFailed);
    refreshButton.disabled = busy;
    if (!busy) manualRefreshing = false;
    refreshButton.classList.toggle('spinning', busy && (requesting || manualRefreshing));
    refreshButton.setAttribute('aria-busy', String(busy));
    refreshButton.setAttribute('aria-label', busy ? '正在刷新 DLC 任务' : '刷新 DLC 任务');
    refreshButton.title = busy ? '正在刷新 DLC 任务' : '刷新 DLC 任务';
  }
  let loaded = false;
  let openJobs = new Set();
  let renderedKey = null;
  const num = n => n == null ? '未知' : String(n);
  const stamp = t => t ? new Date(t * 1000).toLocaleTimeString('zh-CN', {hour12:false}) : '尚未更新';
  const date = t => t ? new Date(t).toLocaleString('zh-CN', {hour12:false}) : '未知';
  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function elapsed(job) {
    if (!job.started_at) return job.status === 'Queuing' ? '等待调度' : '尚未开始运行';
    const end = job.finished_at ? Date.parse(job.finished_at) : Date.now();
    const seconds = Math.max(0, Math.floor((end - Date.parse(job.started_at)) / 1000));
    if (!Number.isFinite(seconds)) return '运行时长未知';
    return `运行 ${Math.floor(seconds / 3600)}h ${Math.floor(seconds % 3600 / 60)}m`;
  }
  function render() {
    $('dlc-panel').hidden = payload.enabled === false;
    if (payload.enabled === false) return;
    const jobs = payload.jobs || [];
    const running = jobs.filter(j => j.status === 'Running').length;
    const queued = jobs.filter(j => j.status === 'Queuing').length;
    const stale = Object.values(payload.regions || {}).some(r => r.stale);
    $('dlc-summary').textContent = `运行 ${running} · 排队 ${queued}${stale ? ' · 数据过期' : ''}`;
    const filter = $('dlc-filter').value;
    const search = $('dlc-search').value.trim().toLowerCase();
    const visible = jobs.filter(j => (filter === 'all' ||
      filter === 'active' && !done.has(j.status) || filter === 'terminal' && done.has(j.status) ||
      j.status === filter) && `${j.name} ${j.id}`.toLowerCase().includes(search));
    const nextKey = JSON.stringify([visible, Object.values(payload.regions || {}).map(r => r.stale)]);
    if (nextKey !== renderedKey) {
    const frag = document.createDocumentFragment();
    const count = el('div', `显示 ${visible.length} / ${jobs.length} 项 · 申请资源 ≠ 实际计算利用率`, 'dlc-note');
    frag.append(count);
    if (!visible.length) frag.append(el('p', loaded ? '暂无匹配的个人 DLC 任务' : '正在读取远端个人任务…', 'dlc-note'));
    for (const job of visible) {
      const card = el('details', null, 'dlc-job');
      card.open = openJobs.has(job.id);
      card.addEventListener('toggle', () => card.open ? openJobs.add(job.id) : openJobs.delete(job.id));
      const summary = el('summary');
      const title = el('span', job.name || job.id, 'dlc-name');
      title.title = job.name;
      summary.append(title, el('span', labels[job.status] || job.status || '未知', `dlc-status ${job.status === 'Running' ? 'is-running' : ''}`));
      const state = payload.regions?.[job.region];
      const brief = el('div', `${regionName[job.region] || job.region} · ${job.gpu_model || "型号未知"} · 已分配 ${num(job.allocated_nodes)} 节点 · 申请 ${num(job.requested_nodes)} 节点 / ${num(job.requested_accelerators)} ${job.accelerator}`, 'dlc-brief');
      const progress = el('div', `${elapsed(job)}${state?.stale ? ' · 上次快照' : ''}`, 'dlc-note');
      const info = el('div', null, 'dlc-job-details');
      for (const line of [job.id, `卡型：${job.gpu_model || "未知"} · 来源：${({job_spec:"任务规格",quota_inventory:"配额信息"})[job.gpu_model_source] || "未知"}`, `配额：${job.quota || '未知'} · 优先级 ${num(job.priority)}`,
        `工作空间：${job.workspace || '未知'} · 提交：${date(job.created_at)}`,
        `开始：${date(job.started_at)} · 结束：${date(job.finished_at)}`,
        '训练步数 / 百分比：未知（DLC API 未提供）', '实际计算利用率：未知',
        '已分配节点按当前 Pod 的主机绑定去重；申请数按任务规格统计。']) info.append(el('div', line));
      if (!job.pods_known && !done.has(job.status)) info.append(el('div', 'Pod / 节点详情未知或无权限'));
      for (const pod of job.pods || []) info.append(el('div', `${pod.id} · ${pod.status || '未知'} · ${pod.node || '节点名未公开'}`, 'dlc-pod'));
      // Keep resource and elapsed lines visible even while the detail is closed.
      summary.append(brief, progress);
      card.append(summary, info);
      frag.append(card);
    }
    $('dlc-content').replaceChildren(frag);
    renderedKey = nextKey;
    }
    const regions = Object.entries(payload.regions || {}).map(([r, s]) =>
      `${regionName[r] || r} ${stamp(s.updated_at)}${s.error ? ' · ' + s.error : ''}`);
    $('dlc-message').textContent = `${payload.refreshing ? '后台刷新中… · ' : ''}${regions.join('；')} · 个人 CLI 身份 · 每 60 秒刷新 · 历史为 API 可见范围`;
  }
  async function load() {
    if (pending) return;
    pending = true;
    try {
      const response = await fetch('/api/dlc/jobs', {cache:'no-store', headers:{'X-Sidecar-Token':token}});
      if (!response.ok) throw new Error();
      payload = await response.json();
      loaded = true;
      loadFailed = false;
      render();
      refreshState();
    } catch {
      loadFailed = true;
      refreshState();
      $('dlc-message').textContent = '任务查询暂不可用；保留上次显示，可点击重试';
    } finally { pending = false; }
  }
  $('dlc-filter').addEventListener('change', render);
  $('dlc-search').addEventListener('input', render);
  async function refreshJobs(event) {
    event?.preventDefault();
    event?.stopPropagation();
    if (payload.enabled === false || requesting || payload.refreshing && !loadFailed) return;
    requesting = true;
    manualRefreshing = true;
    refreshState();
    $('dlc-message').textContent = '正在刷新个人 DLC 任务…';
    try {
      const response = await fetch('/api/dlc/jobs/refresh', {method:'POST', headers:{'X-Sidecar-Token':token}});
      if (!response.ok) throw new Error();
      const result = await response.json();
      if (result.started) payload.refreshing = true;
      await load();
      if (!result.started && !payload.refreshing && !loadFailed) {
        $('dlc-message').textContent = '刚刚更新，请稍后刷新 · ' + $('dlc-message').textContent;
      }
    } catch {
      loadFailed = true;
      $('dlc-message').textContent = '刷新失败，保留上次数据；请检查 SSH 连接后重试';
    } finally {
      requesting = false;
      refreshState();
    }
  }
  refreshButton.addEventListener('click', refreshJobs);
  $('refresh').addEventListener('click', refreshJobs);
  load();
  setInterval(load, 5000);
})();
