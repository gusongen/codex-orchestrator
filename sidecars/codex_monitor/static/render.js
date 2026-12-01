"use strict";

window.CodexMonitorRender = (() => {
  const svgNS = "http://www.w3.org/2000/svg";
  const phases = {
    preparing: "准备中", tdd_red: "TDD 红测", running: "运行中",
    validating: "校验中", verifying: "宿主机验证",
  };
  const results = new Map([
    ["ok", ["成功", "good"]], ["paused_quota", ["配额暂停", "warm"]],
    ["timeout", ["超时", "warm"]], ["stall_timeout", ["超时", "warm"]],
    ["cancelled", ["已取消", "muted"]], ["verification_failed", ["验证失败", "bad"]],
    ["tdd_red_failed", ["验证失败", "bad"]], ["protected_path_violation", ["路径越界", "bad"]],
    ["scope_violation", ["路径越界", "bad"]], ["schema_error", ["格式校验失败", "bad"]],
  ]);
  const provenanceLabels = {
    user_config_override: "已覆盖", profile_inherited: "继承配置", cli_inherited: "继承 CLI",
  };
  const verificationFailures = new Set([
    "verification_failed", "tdd_red_failed", "protected_path_violation", "scope_violation",
  ]);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function svgElement(tag, attributes) {
    const node = document.createElementNS(svgNS, tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    return node;
  }

  function icon(name) {
    const paths = {
      terminal: "M4 5h12v10H4z M6.5 8l2 2-2 2 M10 12h3",
      refresh: "M15 7a5.7 5.7 0 1 0 .2 5 M15 3.5V7h-3.5",
      search: "M13 9a4 4 0 1 1-8 0 4 4 0 0 1 8 0z M12 12l4 4",
    };
    const svg = svgElement("svg", { viewBox: "0 0 20 20", "aria-hidden": "true", focusable: "false" });
    svg.append(svgElement("path", {
      d: paths[name], fill: "none", stroke: "currentColor", "stroke-width": "1.5",
      "stroke-linecap": "round", "stroke-linejoin": "round",
    }));
    return svg;
  }

  function pill(text, tone) {
    const node = el("span", "pill", text);
    if (tone) node.dataset.tone = tone;
    return node;
  }

  function terminal(run) {
    return run.phase === "done" || run.recovered === true || run.liveness === "interrupted";
  }

  function unifiedStatus(run) {
    if (!terminal(run)) {
      return {
        label: Object.hasOwn(phases, run.phase) ? phases[run.phase] : "运行中",
        tone: run.liveness === "unknown" ? "warm" : "live",
        pulsing: true,
      };
    }
    let status = ["已完成", "muted"];
    if (run.liveness === "interrupted" && run.phase !== "done") status = ["已中断", "bad"];
    else if (run.result) status = results.get(run.result.status) ?? ["失败 (" + (run.result.exit_code ?? "—") + ")", "bad"];
    return { label: status[0], tone: status[1], pulsing: false };
  }

  function dot({ tone, pulsing }) {
    const node = el("span", pulsing ? "status-dot pulsing" : "status-dot");
    node.dataset.tone = tone;
    node.setAttribute("aria-hidden", "true");
    return node;
  }

  function statusBadge(status) {
    const node = pill(null, status.tone);
    node.className += " status-badge";
    node.append(dot(status), document.createTextNode(status.label));
    return node;
  }

  function runName(run) {
    return run.title || (run.task_key ? run.task_key + " / " + run.workspace_name : run.workspace_name);
  }

  function runSettings(run, workspace = false) {
    const nodes = [pill(run.mode || "—")];
    if (workspace) nodes.push(el("span", "workspace-name", run.workspace_name));
    for (const [field, fallback] of [["model", run.model], ["reasoning_effort", run.effort]]) {
      const source = run.provenance?.[field];
      const label = Object.hasOwn(provenanceLabels, source?.source) ? provenanceLabels[source.source] : null;
      const value = source?.value || (source?.source === "user_config_override" ? "未知" : fallback);
      if (!value && !label) continue;
      const chip = pill(value || "—");
      if (label) {
        chip.append(el("span", "provenance", " · " + label));
        chip.title = label;
      }
      nodes.push(chip);
    }
    return nodes;
  }

  function renderProgress(count, max) {
    const nodes = [];
    if (max > 0) {
      const bar = svgElement("svg", { viewBox: "0 0 100 4", preserveAspectRatio: "none", "aria-hidden": "true" });
      bar.append(svgElement("rect", { class: "progress-track", width: 100, height: 4, rx: 2 }));
      bar.append(svgElement("rect", {
        class: "progress-fill", width: Math.min(100, (count ?? 0) / max * 100), height: 4, rx: 2,
      }));
      nodes.push(bar, el("span", null, (count ?? "—") + " / " + max + " 命令"));
    } else if (count != null) {
      nodes.push(el("span", null, count + " 命令"));
    }
    return nodes;
  }

  function duration(seconds) {
    if (!Number.isFinite(seconds)) return "--:--";
    const whole = Math.max(0, Math.floor(seconds));
    return [Math.floor(whole / 60), whole % 60].map((part) => String(part).padStart(2, "0")).join(":");
  }

  function compact(value, units) {
    if (!Number.isFinite(value)) return "—";
    for (const [size, suffix] of units) {
      if (value >= size) {
        const amount = value / size;
        return Number(amount.toPrecision(3)) + suffix;
      }
    }
    return String(value);
  }

  function formatBytes(value) {
    if (!Number.isFinite(value) || value < 0) return "—";
    return compact(value, [[1024 ** 2, " MiB"], [1024, " KiB"]]) + (value < 1024 ? " B" : "");
  }

  function stripShellWrapper(command) {
    const match = /^\s*["']?(?:\/[\w./+-]+\/|\/)?(?:zsh|bash|sh|dash|ksh|fish)["']?\s+(-[a-zA-Z]*c[a-zA-Z]*)\s+([\s\S]+?)\s*$/.exec(command);
    if (!match) return command;
    const shellArg = match[2];
    if (shellArg[0] === "'" && /^'[^']*'$/.test(shellArg)) return shellArg.slice(1, -1);
    if (shellArg[0] === '"' && /^"(?:\\.|[^"\\])*"$/.test(shellArg)) {
      return shellArg.slice(1, -1).replace(/\\(["\\$`])/g, "$1");
    }
    return shellArg;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      const focused = document.activeElement;
      const buffer = el("textarea", "copy-buffer");
      buffer.value = text;
      buffer.readOnly = true;
      document.body.append(buffer);
      buffer.select();
      try { return document.execCommand("copy"); } catch { return false; }
      finally {
        buffer.remove();
        focused?.focus({ preventScroll: true });
      }
    }
  }

  function copyButton(text, label = "复制") {
    const button = el("button", "copy", label);
    button.type = "button";
    let timer;
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      event.preventDefault();
      button.textContent = await copyText(text) ? "已复制" : "复制失败";
      clearTimeout(timer);
      timer = setTimeout(() => { button.textContent = label; }, 1600);
    });
    return button;
  }

  function disclosure(className, summary, content) {
    const details = el("details", className);
    const heading = el("summary");
    heading.append(summary);
    details.append(heading, content);
    return details;
  }

  function firstLine(text) {
    return (text ?? "").split(/\r?\n/, 1)[0];
  }

  function commandPreview(event, active) {
    const row = el("span", "cmd-row");
    row.append(dot({ tone: active ? "live" : event.exit_code === 0 ? "good" : "warm", pulsing: active }),
      el("span", "prompt", "$"), el("code", "cmd-summary", firstLine(stripShellWrapper(event.command ?? ""))));
    if (!active) {
      row.append(pill("退出码 " + (event.exit_code ?? "—"), event.exit_code === 0 ? "good" : "warm"),
        el("span", "size", formatBytes(event.output_bytes ?? 0)));
    }
    return row;
  }

  function renderCommand(event) {
    const body = el("div", "event-body");
    body.append(el("pre", null, event.command));
    if (event.command_truncated) body.append(el("p", "muted", "命令已截断"));
    if (event.output_preview || event.output_truncated) {
      body.append(el("div", "output-label muted", event.output_truncated ? "输出预览（已截断）" : "输出预览"),
        el("pre", "command-output", event.output_preview));
    }
    const copy = copyButton(event.command ?? "");
    copy.setAttribute("aria-label", "复制命令");
    const shell = el("div", "event-command-shell");
    shell.append(disclosure("event-row event-command", commandPreview(event, false), body), copy);
    return shell;
  }

  function renderNarration(event, final) {
    const node = el("article", "event-row event-message");
    const heading = el("div", "event-heading");
    const label = el("span", null, final ? "最终回复" : "阶段播报");
    heading.append(label, copyButton(event.text));
    if (event.truncated) heading.append(pill("已截断", "warm"));
    node.append(heading, renderMarkdown(event.text));
    return { node, label };
  }

  function renderEvent(event) {
    switch (event.kind) {
      case "command_completed": return renderCommand(event);
      case "reasoning":
        return disclosure("event-row event-reasoning", el("span", "truncate", "思考摘要 · " + firstLine(event.text)),
          el("pre", "event-body", event.text + (event.truncated ? "\n（已截断）" : "")));
      case "file_change_started":
      case "file_change_completed": {
        const list = el("ul", "path-list event-body");
        for (const change of event.changes) {
          const item = el("li");
          item.append(pill(change.kind || "—"), el("code", null, change.path));
          list.append(item);
        }
        const label = event.total_changes + " 个文件变更" + (event.truncated ? "（已截断）" : "");
        return disclosure("event-row event-file", el("span", null, label), list);
      }
      default: {
        const titles = { error: "错误", malformed_event: "事件格式错误", oversized_event: "事件超出大小限制" };
        const node = el("article", "event-row event-error");
        node.append(el("strong", null, titles[event.kind]),
          el("pre", null, (event.message || formatBytes(event.raw_bytes)) + (event.truncated ? "（已截断）" : "")));
        return node;
      }
    }
  }

  function inline(parent, text, depth = 0) {
    // The backreference closes a code span only at a complete run of equal length.
    const pattern = /(?<!`)(`+)(?!`)[^\n]+?(?<!`)\1(?!`)|\*\*[^*\n]+\*\*|__[^_\n]+__|\*[^*\n]+\*|_[^_\n]+_/g;
    let offset = 0;
    for (const match of text.matchAll(pattern)) {
      const part = match[0];
      const first = part[0];
      const marker = /^(?:\`+|\*\*|__|\*|_)/.exec(part)[0];
      if (!part.endsWith(marker) || part.length <= marker.length * 2) continue;
      if (marker === "_" && (/\w/.test(text[match.index - 1] ?? "") || /\w/.test(text[match.index + part.length] ?? ""))) continue;
      parent.append(document.createTextNode(text.slice(offset, match.index)));
      const value = part.slice(marker.length, -marker.length);
      const tag = first === "\`" ? "code" : marker.length === 2 ? "strong" : "em";
      const node = el(tag);
      if (tag === "code" || depth >= 4) node.textContent = value;
      else inline(node, value, depth + 1);
      parent.append(node);
      offset = match.index + part.length;
    }
    parent.append(document.createTextNode(text.slice(offset)));
    return parent;
  }

  const headingPattern = /^ {0,3}(#{1,6})[ \t]+(.+)$/;
  const backtickFencePattern = /^ {0,3}(\x60{3,})([^\x60\n]*)$/;
  const tildeFencePattern = /^ {0,3}(~{3,})([^\n]*)$/;
  const listPattern = /^ {0,3}([-+*]|\d+[.)])[ \t]+(.*)$/;
  const quotePattern = /^ {0,3}>[ \t]?/;
  const rulePattern = /^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$/;

  function tableCells(line) {
    return line.trim().replace(/^\||(?<!\\)\|$/g, "").split(/(?<!\\)\|/)
      .map((cell) => cell.trim().replace(/\\\|/g, "|"));
  }

  function tableHeader(lines, index) {
    if (!lines[index]?.includes("|") || !lines[index + 1]?.includes("|")) return false;
    const columns = tableCells(lines[index + 1]);
    return tableCells(lines[index]).length === columns.length && columns.every((cell) => /^:?-{3,}:?$/.test(cell));
  }

  function renderTable(lines, index, parent) {
    const viewport = el("div", "table-scroll");
    const table = el("table");
    const head = el("thead");
    const body = el("tbody");
    const columns = tableCells(lines[index]);
    const header = el("tr");
    for (const text of columns) header.append(inline(el("th"), text));
    head.append(header);
    table.append(head, body);
    viewport.append(table);
    parent.append(viewport);
    index += 2;
    while (lines[index]?.trim() && lines[index].includes("|")) {
      const row = el("tr");
      const cells = tableCells(lines[index++]);
      for (let column = 0; column < columns.length; column++) row.append(inline(el("td"), cells[column] ?? ""));
      body.append(row);
    }
    return index;
  }

  function renderMarkdown(text, depth = 0) {
    const root = el("div", "markdown");
    const lines = (text ?? "").replace(/\r\n?/g, "\n").split("\n");
    let index = 0;
    while (index < lines.length) {
      const line = lines[index++];
      if (!line.trim()) continue;
      const fence = backtickFencePattern.exec(line) ?? tildeFencePattern.exec(line);
      const heading = headingPattern.exec(line);
      const list = listPattern.exec(line);
      if (fence) {
        const close = new RegExp("^ {0,3}" + fence[1][0] + "{" + fence[1].length + ",}\\s*$");
        const code = [];
        while (index < lines.length && !close.test(lines[index])) code.push(lines[index++]);
        if (index < lines.length) index++;
        const source = code.join("\n");
        const block = el("div", "code-block");
        const toolbar = el("div", "event-heading");
        const language = fence[2].trim().split(/\s+/, 1)[0];
        toolbar.append(el("span", "muted", language || "代码"), copyButton(source));
        const pre = el("pre");
        pre.append(el("code", null, source));
        block.append(toolbar, pre);
        root.append(block);
      } else if (heading) {
        root.append(inline(el("h" + heading[1].length), heading[2].replace(/[ \t]+#+[ \t]*$/, "")));
      } else if (rulePattern.test(line)) {
        root.append(el("hr"));
      } else if (quotePattern.test(line) && depth < 8) {
        const quoted = [line.replace(quotePattern, "")];
        while (quotePattern.test(lines[index] ?? "")) quoted.push(lines[index++].replace(quotePattern, ""));
        const block = el("blockquote");
        block.append(renderMarkdown(quoted.join("\n"), depth + 1));
        root.append(block);
      } else if (list) {
        const ordered = /^\d/.test(list[1]);
        const items = el(ordered ? "ol" : "ul");
        if (ordered) items.start = parseInt(list[1], 10);
        let match = list;
        do {
          items.append(inline(el("li"), match[2]));
          match = listPattern.exec(lines[index] ?? "");
          if (!match || /^\d/.test(match[1]) !== ordered || rulePattern.test(lines[index])) break;
          index++;
        } while (true);
        root.append(items);
      } else if (tableHeader(lines, index - 1)) {
        index = renderTable(lines, index - 1, root);
      } else {
        const paragraph = [line.trim()];
        while (lines[index]?.trim() && ![backtickFencePattern, tildeFencePattern, headingPattern, listPattern, quotePattern, rulePattern]
          .some((pattern) => pattern.test(lines[index])) && !tableHeader(lines, index)) {
          paragraph.push(lines[index++].trim());
        }
        root.append(inline(el("p"), paragraph.join(" ")));
      }
    }
    return root;
  }

  function renderPrettyJson(text) {
    let source;
    try {
      const value = JSON.parse(text);
      if (!value || typeof value !== "object") return null;
      source = JSON.stringify(value, null, 2);
    } catch {
      return null;
    }
    const node = el("pre", "pretty-json");
    const tokens = /("(?:\\.|[^"\\])*")([ \t]*:)?|(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)|\b(true|false|null)\b/gi;
    let offset = 0;
    for (const match of source.matchAll(tokens)) {
      node.append(document.createTextNode(source.slice(offset, match.index)),
        el("span", match[2] ? "json-key" : match[1] ? "json-string" : match[3] ? "json-number" : "json-literal",
          match[1] ?? match[0]));
      if (match[2]) node.append(document.createTextNode(match[2]));
      offset = match.index + match[0].length;
    }
    node.append(document.createTextNode(source.slice(offset)));
    return node;
  }

  function verificationState(run, verification) {
    if (verification?.ok === false || verificationFailures.has(run.result?.status)) return "bad";
    return verification?.ok === true ? "good" : null;
  }

  function section(title) {
    const node = el("section", "artifact-section");
    const heading = el("div", "artifact-heading");
    heading.append(el("h3", null, title));
    node.append(heading);
    return { node, heading };
  }

  function violations(record) {
    const lists = [];
    for (const [key, label] of [["protected_violations", "受保护路径"], ["allowed_violations", "允许范围之外的路径"]]) {
      if (!record?.[key]?.length) continue;
      const list = el("ul", "path-list");
      for (const path of record[key]) {
        const item = el("li");
        item.append(el("code", null, path));
        list.append(item);
      }
      const block = el("div", "violation-list");
      block.append(el("strong", null, label), list);
      lists.push(block);
    }
    return lists;
  }

  function metrics({ summary, run, usage, commandCount, elapsed }) {
    const tokens = summary?.tokens ?? {};
    const input = tokens.input ?? usage?.input_tokens;
    const cached = tokens.cached ?? usage?.cached_input_tokens;
    const uncached = tokens.uncached_input ?? (Number.isFinite(input) && Number.isFinite(cached) ? Math.max(0, input - cached) : null);
    const output = tokens.output ?? usage?.output_tokens;
    const reasoning = tokens.reasoning ?? usage?.reasoning_output_tokens;
    const abbreviate = (value) => compact(value, [[1e9, "B"], [1e6, "M"], [1e3, "K"]]);
    const card = (label, value, extra = []) => {
      const node = el("div", "metric-card");
      const details = el("div", "metric-detail");
      details.append(...extra);
      node.append(el("span", "muted", label), el("strong", null, value), details);
      return node;
    };
    const time = Number.isFinite(summary?.duration_s) ? duration(summary.duration_s) : elapsed;
    const commands = summary?.commands ?? commandCount ?? "—";
    const grid = el("div", "metrics-grid");
    grid.append(
      card("输入与缓存", abbreviate(input), Number.isFinite(cached) && input > 0
        ? [el("span", null, (cached / input * 100).toFixed(1) + "% 命中")] : []),
      card("未缓存输入", abbreviate(uncached)),
      card("输出 / 推理", abbreviate(output) + " / " + abbreviate(reasoning)),
      card("命令与耗时", commands + " 命令 / " + time, runSettings({ ...run, provenance: summary?.provenance ?? run.provenance }).slice(1)),
    );
    return grid;
  }

  function renderVerificationRun(check) {
    const group = el("div", "verification-run");
    if (check.argv?.length) {
      const display = check.argv.map((arg) => /^[\w./:=+-]+$/.test(arg) ? arg : JSON.stringify(arg)).join(" ");
      group.append(el("pre", "verification-command", "$ " + display));
    }
    const metadata = el("div", "metadata");
    if (check.exit_code != null) metadata.append(pill("退出码 " + check.exit_code));
    if (Number.isFinite(check.duration_s)) metadata.append(pill(check.duration_s + "s"));
    if (check.cwd_rel) metadata.append(pill("工作目录 " + check.cwd_rel));
    if (check.policy_source) metadata.append(pill("策略 " + check.policy_source));
    if (check.timed_out) metadata.append(pill("超时", "warm"));
    if (check.cancelled) metadata.append(pill("已取消", "muted"));
    group.append(metadata, ...violations(check));
    if (check.error) group.append(el("pre", "callout", check.error));
    if (check.outcome != null) group.append(el("pre", "muted", typeof check.outcome === "string"
      ? check.outcome : JSON.stringify(check.outcome, null, 2)));
    for (const stream of ["stdout", "stderr"]) {
      if (check[stream + "_tail"] || check[stream + "_truncated"]) {
        group.append(disclosure("disclosure", el("span", null, stream + (check[stream + "_truncated"] ? "（已截断）" : "")),
          el("pre", null, check[stream + "_tail"])));
      }
    }
    return group;
  }

  function renderVerification(verification) {
    const { node, heading } = section("宿主机验证");
    if (!verification) {
      node.append(el("p", "muted", "该任务未配置宿主机验证"));
      return node;
    }
    if (verification.ok != null) heading.append(pill(verification.ok ? "验证通过" : "验证失败", verification.ok ? "good" : "bad"));
    node.append(renderVerificationRun(verification));
    for (const key of ["red", "green"]) {
      const check = verification[key];
      const ok = verification[key + "_ok"] ?? check?.ok;
      if (!check && ok == null) continue;
      const block = el("div", "tdd-check");
      const title = el("div", "event-heading");
      title.append(el("strong", null, "TDD " + key.toUpperCase()));
      if (ok != null) title.append(pill(ok ? "通过" : "失败", ok ? "good" : "bad"));
      block.append(title);
      if (check) block.append(renderVerificationRun(check));
      node.append(block);
    }
    return node;
  }

  function diffPath(value) {
    return value.replace(/\t$/, "").replace(/^"([\s\S]*)"$/, "$1").replace(/^[ab]\//, "");
  }

  function diffFiles(text) {
    const files = [];
    let file;
    let inHunk = false;
    const lines = text.split("\n");
    if (lines[lines.length - 1] === "") lines.pop();
    for (const line of lines) {
      if (!file || line.startsWith("diff --git ")) {
        const header = / (["]?b\/.*)$/.exec(line);
        file = { path: header ? diffPath(header[1]) : "补丁", lines: [], added: 0, removed: 0 };
        files.push(file);
        inHunk = false;
      }
      let kind = "";
      if (!inHunk) {
        const marker = /^(?:--- |\+\+\+ )(.+)$/.exec(line);
        const destination = /^(?:rename|copy) to (.+)$/.exec(line);
        const path = marker?.[1].split("\t", 1)[0];
        if (path && path !== "/dev/null") file.path = diffPath(path);
        if (destination) file.path = destination[1];
        if (/^(?:diff --git |index |--- |\+\+\+ )/.test(line)) kind = "meta";
      }
      if (line.startsWith("@@")) inHunk = true;
      if (line.startsWith("@@")) kind = "hunk";
      else if (inHunk && line.startsWith("+")) {
        kind = "add";
        file.added++;
      } else if (inHunk && line.startsWith("-")) {
        kind = "remove";
        file.removed++;
      }
      file.lines.push({ line, kind });
    }
    return files;
  }

  function renderDiff(patch, openPaths) {
    const { node, heading } = section("代码差异");
    if (patch?.truncated) node.append(el("p", "callout", "补丁预览已截断 · " + formatBytes(patch.total_bytes)));
    if (!patch?.text?.trim()) {
      node.append(el("p", "muted", "无代码差异补丁"));
      return node;
    }
    const disclosures = [];
    const toggle = el("button", "quiet-button", "全部展开");
    toggle.type = "button";
    const updateToggle = () => { toggle.textContent = disclosures.every((item) => item.open) ? "全部收起" : "全部展开"; };
    toggle.addEventListener("click", () => {
      const expand = disclosures.some((item) => !item.open);
      for (const details of disclosures) details.open = expand;
      updateToggle();
    });
    heading.append(copyButton(patch.text, "复制补丁"), toggle);
    for (const file of diffFiles(patch.text)) {
      const summary = el("span", "diff-summary");
      summary.append(el("code", "truncate", file.path), pill("+" + file.added, "good"), pill("-" + file.removed, "bad"));
      const viewport = el("pre", "diff-viewport");
      for (const { line, kind } of file.lines) {
        const row = el("span", kind === "meta" ? "diff-line diff-meta" : "diff-line", line);
        if (kind) row.dataset.kind = kind;
        viewport.append(row);
      }
      const details = disclosure("diff-file", summary, viewport);
      details.dataset.path = file.path;
      details.open = openPaths.has(file.path);
      details.addEventListener("toggle", updateToggle);
      disclosures.push(details);
      node.append(details);
    }
    updateToggle();
    return node;
  }

  function renderArtifacts(payload, context, openPaths = new Set()) {
    const { summary, verification, patch, stderr } = payload ?? {};
    const root = el("div", "artifacts-layout");
    const strip = el("div", "artifact-metrics");
    strip.append(metrics({ summary, ...context }));
    root.append(strip);
    if (summary?.resume_bloat_warning) {
      const reasons = summary.resume_bloat_reasons ?? [];
      root.append(el("p", "callout", "恢复上下文过长" + (reasons.length ? " · " + reasons.join(" · ") : "")));
    }
    if (summary?.failure_summary != null) {
      const text = typeof summary.failure_summary === "string" ? summary.failure_summary : JSON.stringify(summary.failure_summary, null, 2);
      root.append(el("pre", "callout", text));
    }
    const paths = violations(summary?.path_policy);
    if (paths.length) {
      const callout = el("div", "callout");
      callout.append(...paths);
      root.append(callout);
    }
    root.append(renderVerification(verification), renderDiff(patch, openPaths));
    if (stderr?.text?.trim()) {
      const label = "stderr.log · " + formatBytes(stderr.total_bytes) + (stderr.truncated ? " · 已截断" : "");
      const details = disclosure("disclosure stderr-tail", el("span", null, label), el("pre", null, stderr.text));
      details.open = context.run.liveness === "interrupted" ||
        (context.run.result?.status ?? summary?.status ?? "ok") !== "ok";
      root.append(details);
    }
    return { root, updateMetrics(nextContext) { strip.replaceChildren(metrics({ summary, ...nextContext })); } };
  }

  return {
    el, icon, pill, dot, terminal, unifiedStatus, statusBadge, runName, runSettings, renderProgress,
    duration, formatBytes, stripShellWrapper, commandPreview, renderEvent, renderNarration,
    copyButton, renderMarkdown, renderPrettyJson, verificationState, renderArtifacts,
  };
})();
