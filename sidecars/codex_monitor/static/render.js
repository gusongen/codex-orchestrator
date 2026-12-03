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
  const changeTones = new Map([
    ["add", "good"], ["create", "good"], ["added", "good"],
    ["delete", "bad"], ["remove", "bad"], ["deleted", "bad"],
    ["update", "live"], ["modify", "live"], ["modified", "live"], ["rename", "live"],
  ]);
  const fileChangeRows = new WeakMap();
  const dispatchTaskTones = new Map([
    ["running", "live"], ["active", "live"], ["starting", "live"],
    ["failed", "bad"], ["error", "bad"],
    ["done", "good"], ["ok", "good"], ["succeeded", "good"],
    ["queued", "warm"], ["pending", "warm"],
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
      terminal: "M4 4.75h12a1 1 0 0 1 1 1v8.5a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-8.5a1 1 0 0 1 1-1z M6.25 8l2 2-2 2 M10.5 12h3.25",
      sidebar: "M3.5 5.5A1.5 1.5 0 0 1 5 4h10a1.5 1.5 0 0 1 1.5 1.5v9A1.5 1.5 0 0 1 15 16H5a1.5 1.5 0 0 1-1.5-1.5z M8 4v12",
      refresh: "M15.5 7a6 6 0 1 0 .5 4 M15.5 3.5V7H12",
      search: "M13.25 8.75a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0z M12 12l3.75 3.75",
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

  function setDisplayTitle(node, run) {
    const raw = runName(run);
    const clean = raw.replace(/(?<!`)(`+)(?!`)([^\n]+?)(?<!`)\1(?!`)/g, "$2");
    const title = /^(?:Specification|Spec):\s*(.+)$/s.exec(clean)?.[1]?.trim();
    node.textContent = title && /[^`\s]/.test(title) ? title : clean;
    node.title = raw;
  }

  function runSettings(run, workspace = false) {
    const nodes = [pill(run.mode || "—")];
    if (workspace) {
      const name = el("span", "workspace-name", run.workspace_name);
      name.title = run.workspace_name;
      nodes.push(name);
    }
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
      if (field === "model") chip.className += " run-model";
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

  const shellWrapper = /^\s*["']?(?:\/[\w./+-]+\/|\/)?(zsh|bash|sh|dash|ksh|fish)["']?\s+-[a-zA-Z]*c[a-zA-Z]*\s+([\s\S]+?)\s*$/;

  function stripShellWrapper(command) {
    const match = shellWrapper.exec(command);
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

  function cleanPreview(text) {
    return inline(el("span"), text).textContent;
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

  function renderShellTokens(code, text) {
    const tokens = /\\[\s\S]|(?<string>'[^']*'|"(?:\\[\s\S]|[^"\\])*")|(?<comment>(?<!\S)#[^\r\n]*)|(?<flag>(?<![^\s|;&(])--?[\w][\w-]*)|(?<var>\$(?:\{[a-zA-Z_]\w*\}|[a-zA-Z_]\w*))|(?<op>(?:(?<!\w)\d+)?(?:>>|<<|[<>])(?:&(?:\d+|-))?|&&|\|\||[|;])/g;
    let offset = 0;
    for (const match of text.matchAll(tokens)) {
      const kind = Object.keys(match.groups).find((key) => match.groups[key] !== undefined);
      if (!kind) continue;
      if (match.index > offset) code.append(document.createTextNode(text.slice(offset, match.index)));
      code.append(el("span", "sh-" + kind, match[0]));
      offset = match.index + match[0].length;
    }
    if (offset < text.length) code.append(document.createTextNode(text.slice(offset)));
  }

  function codeBlock(label, text, { blockClass, preClass, truncated, renderTokens } = {}) {
    const block = el("div", blockClass ? "code-block " + blockClass : "code-block");
    const heading = el("div", "event-heading");
    heading.append(el("span", "muted", label));
    if (truncated) heading.append(pill("已截断", "warm"));
    heading.append(copyButton(text));
    const pre = el("pre", preClass);
    const code = el("code", null, renderTokens ? undefined : text);
    renderTokens?.(code, text);
    pre.append(code);
    block.append(heading, pre);
    return block;
  }

  function renderCommand(event) {
    const body = el("div", "event-body");
    const command = event.command ?? "";
    body.append(codeBlock(shellWrapper.exec(command)?.[1] ?? "shell", command, {
      blockClass: "command-code-block", preClass: "command-code",
      truncated: event.command_truncated, renderTokens: renderShellTokens,
    }));
    if (event.output_preview || event.output_truncated) {
      body.append(codeBlock("输出预览", event.output_preview ?? "", {
        blockClass: "command-output-block", preClass: "command-output", truncated: event.output_truncated,
      }));
    }
    const copy = copyButton(command);
    copy.setAttribute("aria-label", "复制命令");
    const shell = el("div", "event-command-shell");
    shell.append(disclosure("event-row event-command", commandPreview(event, false), body), copy);
    return shell;
  }

  function renderNarration(event, final) {
    const node = el("article", "event-row event-message");
    const heading = el("div", "event-heading");
    const label = el("span", null, final ? "最终回复" : "阶段播报");
    heading.append(label);
    if (event.truncated) heading.append(pill("已截断", "warm"));
    heading.append(copyButton(event.text));
    node.append(heading, renderRichText(event.text));
    return { node, label };
  }

  function renderFileChange(change) {
    const details = el("details", "event-file-diff");
    const summary = el("summary", "event-file-summary");
    const path = el("code", "truncate", change.path);
    path.title = change.path;
    const stats = el("span", "event-file-stats");
    const body = el("div", "event-file-body");
    summary.append(pill(change.kind || "—", changeTones.get(change.kind)), path, stats);
    details.append(summary, body);
    fileChangeRows.set(details, { path, stats, body, file: null });
    return details;
  }

  function renderEvent(event) {
    switch (event.kind) {
      case "command_completed": return renderCommand(event);
      case "reasoning": {
        const preview = cleanPreview(firstLine(event.text));
        const body = el("div", "event-body reasoning-body");
        body.append(renderMarkdown(event.text));
        if (event.truncated) body.append(pill("已截断", "warm"));
        return disclosure("event-row event-reasoning", el("span", "truncate", "思考摘要 · " + preview), body);
      }
      case "file_change_started":
      case "file_change_completed": {
        const list = el("ul", "path-list event-body");
        for (const change of event.changes) {
          const item = el("li");
          item.append(renderFileChange(change));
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
    const pattern = /(?<!`)(`+)(?!`)[^\n]+?(?<!`)\1(?!`)|(?<![\\!])\[([^\[\]\n]+)\]\((<[^<>\n]+>|(?:[^()\s<>]|\([^()\s<>]*\))+)\)|\*\*[^*\n]+\*\*|__[^_\n]+__|\*[^*\n]+\*|_[^_\n]+_/g;
    let offset = 0;
    for (const match of text.matchAll(pattern)) {
      const part = match[0];
      if (match[3] !== undefined) {
        const target = match[3].replace(/^<(.+)>$/, "$1");
        const node = linkReference(target);
        if (!node) continue;
        parent.append(document.createTextNode(text.slice(offset, match.index)));
        if (depth >= 4) node.textContent = match[2];
        else inline(node, match[2], depth + 1);
        parent.append(node);
        offset = match.index + part.length;
        continue;
      }
      const marker = match[1] ?? /^(\*\*|__|\*|_)/.exec(part)[0];
      if (!part.endsWith(marker) || part.length <= marker.length * 2) continue;
      if (marker === "_" && (/\w/.test(text[match.index - 1] ?? "") || /\w/.test(text[match.index + part.length] ?? ""))) continue;
      parent.append(document.createTextNode(text.slice(offset, match.index)));
      let value = part.slice(marker.length, -marker.length);
      const tag = match[1] ? "code" : marker.length === 2 ? "strong" : "em";
      if (tag === "code" && marker.length > 1 && value.startsWith(" ") && value.endsWith(" ") && value.trim()) {
        value = value.slice(1, -1);
      }
      const node = el(tag);
      if (tag === "code" || depth >= 4) node.textContent = value;
      else inline(node, value, depth + 1);
      parent.append(node);
      offset = match.index + part.length;
    }
    parent.append(document.createTextNode(text.slice(offset)));
    return parent;
  }

  function linkReference(target) {
    if (/^https?:\/\//i.test(target)) {
      try { new URL(target); } catch { return null; }
      const link = el("a", "md-link");
      link.setAttribute("href", target);
      link.setAttribute("target", "_blank");
      link.setAttribute("rel", "noopener noreferrer");
      return link;
    }
    if (!/^file:\/\/|^[a-z]:[\\/]/i.test(target) && /^(?:[a-z][a-z\d+.-]*:|\/\/|[?#])/i.test(target)) return null;
    const reference = el("span", "md-file-ref");
    reference.title = target;
    return reference;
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
        const language = fence[2].trim().split(/\s+/, 1)[0];
        root.append(codeBlock(language || "代码", source));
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

  function renderRichText(text) {
    return renderPrettyJson(text) ?? renderMarkdown(text);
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
    const hasRunnerDuration = Number.isFinite(summary?.duration_s);
    const time = hasRunnerDuration ? duration(summary.duration_s) : elapsed;
    const commands = summary?.commands ?? commandCount ?? "—";
    const execution = card("命令与耗时", commands + " 命令 / " + time,
      runSettings({ ...run, provenance: summary?.provenance ?? run.provenance }).slice(1));
    execution.title = hasRunnerDuration ? "Codex 内核执行耗时" : "总经过耗时（含封装与等待）";
    const grid = el("div", "metrics-grid");
    grid.append(
      card("输入与缓存", abbreviate(input), Number.isFinite(cached) && input > 0
        ? [el("span", null, (cached / input * 100).toFixed(1) + "% 命中")] : []),
      card("未缓存输入", abbreviate(uncached), Number.isFinite(uncached) && input > 0
        ? [el("span", null, (uncached / input * 100).toFixed(1) + "% 未命中")] : []),
      card("输出 / 推理", abbreviate(output) + " / " + abbreviate(reasoning), [el("span", null, "输出 / 思考 Token")]),
      execution,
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
        file = { path: header ? diffPath(header[1]) : "补丁", lines: [], added: 0, removed: 0, trailingNewline: true };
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
    if (file) file.trailingNewline = text.endsWith("\n");
    return files;
  }

  function normalizeDiffPath(path) {
    return path.replace(/^file:\/\//i, "").replace(/\\/g, "/").replace(/^(?:\.\/)+/, "");
  }

  function buildDiffIndex(patchText) {
    if (!patchText?.trim()) return null;
    const files = diffFiles(patchText);
    return { files, byPath: new Map(files.map((file) => [normalizeDiffPath(file.path), file])) };
  }

  function workspaceRelativePath(path, workspaceDir) {
    const workspace = normalizeDiffPath(workspaceDir ?? "");
    if (!workspace) return undefined;
    const prefix = workspace.replace(/\/+$/, "") + "/";
    if (path.startsWith(prefix)) return path.slice(prefix.length);
  }

  function displayChangePath(changePath, workspaceDir) {
    return workspaceRelativePath(normalizeDiffPath(changePath), workspaceDir) ?? changePath;
  }

  function matchDiffFile(diffIndex, changePath, workspaceDir) {
    if (!diffIndex) return null;
    const path = normalizeDiffPath(changePath);
    const exact = diffIndex.byPath.get(path) ?? diffIndex.byPath.get(workspaceRelativePath(path, workspaceDir));
    if (exact) return exact;
    const matches = diffIndex.files.filter((file) => path.endsWith("/" + normalizeDiffPath(file.path)));
    return matches.length === 1 ? matches[0] : null;
  }

  function diffStats(file) {
    const stats = [];
    if (file.added) stats.push(pill("+" + file.added, "good"));
    if (file.removed) stats.push(pill("-" + file.removed, "bad"));
    if (!stats.length) stats.push(pill("0", "muted"));
    return stats;
  }

  const DIFF_FOLD_EDGE = 2;
  const DIFF_FOLD_MIN_HIDDEN = 2;

  function diffFoldRanges(lines) {
    const ranges = new Map();
    const isContext = ({ line, kind }) => !kind && !line.startsWith("\\ No newline");
    for (let start = 0; start < lines.length;) {
      if (lines[start++].kind !== "hunk") continue;
      let end = start;
      let firstChange = -1;
      let lastChange = -1;
      for (; end < lines.length && lines[end].kind !== "hunk"; end++) {
        if (lines[end].kind === "add" || lines[end].kind === "remove") {
          if (firstChange === -1) firstChange = end;
          lastChange = end;
        }
      }
      for (let index = start; index < end;) {
        if (!isContext(lines[index])) {
          index++;
          continue;
        }
        const runStart = index++;
        while (index < end && isContext(lines[index])) index++;
        const foldStart = runStart + (firstChange === -1 || firstChange < runStart ? DIFF_FOLD_EDGE : 0);
        const foldEnd = index - (lastChange === -1 || lastChange >= index ? DIFF_FOLD_EDGE : 0);
        if (foldEnd - foldStart >= DIFF_FOLD_MIN_HIDDEN) ranges.set(foldStart, foldEnd);
      }
      start = end;
    }
    return ranges;
  }

  function renderDiffLine({ line, kind }) {
    const row = el("span", kind === "meta" ? "diff-line diff-meta" : "diff-line", line);
    if (kind) row.dataset.kind = kind;
    return row;
  }

  function renderDiffViewport(file, { foldUnchanged, inline = false }) {
    const viewport = el("div", "diff-viewport");
    const ranges = diffFoldRanges(file.lines);
    const folds = [];
    for (let index = 0; index < file.lines.length;) {
      const end = ranges.get(index);
      if (end === undefined) {
        viewport.append(renderDiffLine(file.lines[index++]));
        continue;
      }
      const count = end - index;
      const fold = el("div", "diff-fold");
      const toggle = el("button", "diff-fold-toggle");
      toggle.type = "button";
      const lines = el("div", "diff-fold-lines");
      while (index < end) lines.append(renderDiffLine(file.lines[index++]));
      const setCollapsed = (collapsed) => {
        lines.hidden = collapsed;
        fold.dataset.collapsed = String(collapsed);
        toggle.setAttribute("aria-expanded", String(!collapsed));
        toggle.textContent = `${collapsed ? "⋯ 展开" : "收起"} ${count} 行未改动代码`;
      };
      setCollapsed(foldUnchanged);
      toggle.addEventListener("click", () => {
        setCollapsed(!lines.hidden);
        updateLocalToggle();
      });
      folds.push({ lines, setCollapsed });
      fold.append(toggle, lines);
      viewport.append(fold);
    }

    const localToggle = inline && folds.length ? el("button", "quiet-button diff-fold-local") : null;
    const anyCollapsed = () => folds.some(({ lines }) => lines.hidden);
    const updateLocalToggle = () => {
      if (localToggle) localToggle.textContent = anyCollapsed() ? "展开未改动行" : "折叠未改动行";
    };
    const setFoldUnchanged = (collapsed) => {
      for (const fold of folds) fold.setCollapsed(collapsed);
      updateLocalToggle();
    };
    if (localToggle) {
      localToggle.type = "button";
      localToggle.addEventListener("click", () => setFoldUnchanged(!anyCollapsed()));
      updateLocalToggle();
    }
    return { viewport, localToggle, setFoldUnchanged };
  }

  function hydrateFileDiff(details, {
    run, diffIndex, patch, workspaceDir, artifactsLoading, onRequestArtifacts, foldUnchanged = true,
  }) {
    const row = fileChangeRows.get(details);
    const rawPath = row.path.title;
    const file = matchDiffFile(diffIndex, rawPath, workspaceDir);
    let label = displayChangePath(rawPath, workspaceDir);
    if (file && label === rawPath && /^(?:[a-z]:)?\//i.test(normalizeDiffPath(rawPath))) {
      label = normalizeDiffPath(file.path);
    }
    if (row.path.textContent !== label) row.path.textContent = label;
    if (row.file !== file) {
      row.file = file;
      row.stats.replaceChildren(...(file ? diffStats(file) : []));
    }
    if (!details.open) {
      if (row.bodyLabel !== undefined) {
        row.body.replaceChildren();
        row.bodyLabel = row.bodyFile = row.diff = undefined;
      }
      return;
    }
    let bodyLabel;
    if (file) bodyLabel = patch?.truncated ? "最终补丁差异（已截断）" : "最终补丁差异";
    else if (artifactsLoading) bodyLabel = "正在加载代码差异…";
    else if (!terminal(run)) bodyLabel = "任务运行中，完成后将自动关联最终代码差异";
    else bodyLabel = "该文件在最终补丁中无净差异（或未采集补丁）";
    if (row.bodyFile === file && row.bodyLabel === bodyLabel) {
      if (row.foldUnchanged !== foldUnchanged) row.diff?.setFoldUnchanged(foldUnchanged);
      row.foldUnchanged = foldUnchanged;
      return;
    }
    row.bodyFile = file;
    row.bodyLabel = bodyLabel;
    row.foldUnchanged = foldUnchanged;
    if (file) {
      const heading = el("div", "event-file-caption");
      const text = file.lines.map(({ line }) => line).join("\n") + (file.trailingNewline ? "\n" : "");
      row.diff = renderDiffViewport(file, { foldUnchanged, inline: true });
      const copy = copyButton(text);
      let actions = copy;
      if (row.diff.localToggle) {
        actions = el("span", "event-file-actions");
        actions.append(row.diff.localToggle, copy);
      }
      heading.append(el("span", "muted", bodyLabel), actions);
      row.body.replaceChildren(heading, row.diff.viewport);
    } else {
      row.diff = undefined;
      row.body.replaceChildren(el("p", "muted", bodyLabel));
      if (artifactsLoading) onRequestArtifacts?.();
    }
  }

  function renderDiffFallback(patchMeta, modifiedFiles, eventFiles) {
    const paths = [patchMeta?.changed_files, modifiedFiles].find((files) => Array.isArray(files) && files.length);
    const files = paths ? paths.map((path) => ({ path, completed: true })) : eventFiles;
    if (!files?.length) {
      if (typeof modifiedFiles === "number" && modifiedFiles > 0) {
        return el("p", "muted", "记录到 " + modifiedFiles + " 个修改文件（未保存补丁）");
      }
      return null;
    }
    const card = el("div", "diff-fallback");
    const list = el("ul", "path-list");
    for (const { path, completed } of files) {
      const row = el("li");
      row.append(el("code", null, path));
      if (!completed) row.append(pill("进行中", "warm"));
      list.append(row);
    }
    card.append(el("p", "muted", paths ? "变更文件清单" : "事件中报告的文件"), list);
    return card;
  }

  function renderDiff(patch, openPaths, {
    patchMeta, modifiedFiles, eventFiles, diffIndex, foldUnchanged = true, onToggleFoldUnchanged,
  } = {}) {
    const { node, heading } = section("代码差异");
    if (patchMeta?.custody_verified === true) heading.append(pill("受管补丁", "good"));
    else if (patchMeta?.basis === "pre_run_tree") heading.append(pill("增量快照", "live"));
    if (patchMeta?.partial === true) heading.append(pill("部分结果", "warm"));
    const preference = el("button", "quiet-button diff-fold-pref", "折叠未改动行");
    preference.type = "button";
    preference.title = "默认折叠过多未改动中间行，点击切换全部展开/折叠";
    preference.setAttribute("aria-pressed", String(foldUnchanged));
    if (onToggleFoldUnchanged) preference.addEventListener("click", onToggleFoldUnchanged);
    heading.append(preference);
    const viewports = [];
    const diff = { node, setFoldUnchanged(collapsed) {
      preference.setAttribute("aria-pressed", String(collapsed));
      for (const viewport of viewports) viewport.setFoldUnchanged(collapsed);
    } };
    if (patch?.truncated) node.append(el("p", "callout", "补丁预览已截断 · " + formatBytes(patch.total_bytes)));
    if (!patch?.text?.trim()) {
      if (patch?.total_bytes === 0 || (patchMeta?.capture_status === "complete" && patchMeta.patch_bytes === 0)) {
        node.append(el("p", "muted", "未检测到净变化"));
        return diff;
      }
      if (patchMeta?.capture_status === "skipped") {
        node.append(el("p", "callout", "未采集代码差异" + (patchMeta.reason ? " · " + patchMeta.reason : "")));
      } else {
        node.append(el("p", "muted", "无代码差异补丁"));
      }
      const fallback = renderDiffFallback(patchMeta, modifiedFiles, eventFiles);
      if (fallback) node.append(fallback);
      return diff;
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
    for (const file of diffIndex?.files ?? diffFiles(patch.text)) {
      const summary = el("span", "diff-summary");
      summary.append(el("code", "truncate", file.path), ...diffStats(file));
      const rendered = renderDiffViewport(file, { foldUnchanged });
      viewports.push(rendered);
      const details = disclosure("diff-file", summary, rendered.viewport);
      details.dataset.path = file.path;
      details.open = openPaths.has(file.path);
      details.addEventListener("toggle", updateToggle);
      disclosures.push(details);
      node.append(details);
    }
    updateToggle();
    return diff;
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
    const diff = renderDiff(patch, openPaths, {
      patchMeta: summary?.patch, modifiedFiles: summary?.modified_files, eventFiles: context.eventFiles,
      diffIndex: context.diffIndex, foldUnchanged: context.foldUnchanged, onToggleFoldUnchanged: context.onToggleFoldUnchanged,
    });
    root.append(renderVerification(verification), diff.node);
    if (stderr?.text?.trim()) {
      const label = "stderr.log · " + formatBytes(stderr.total_bytes) + (stderr.truncated ? " · 已截断" : "");
      const details = disclosure("disclosure stderr-tail", el("span", null, label), el("pre", null, stderr.text));
      details.open = context.run.liveness === "interrupted" ||
        (context.run.result?.status ?? summary?.status ?? "ok") !== "ok";
      root.append(details);
    }
    return { root, setFoldUnchanged: diff.setFoldUnchanged,
      updateMetrics(nextContext) { strip.replaceChildren(metrics({ summary, ...nextContext })); } };
  }

  function renderGpuSummary(container, summary) {
    const { totals_by_accelerator = {}, configured_hosts = 0, probed_hosts = 0, reachable_hosts = 0 } = summary ?? {};
    const labels = new Map([["ppu", "PPU"], ["nvidia", "GPU"]]);
    const totals = Object.entries(totals_by_accelerator)
      .filter(([, capacity]) => capacity.total_gpus != null || capacity.free_gpus != null)
      .map(([accelerator, { free_gpus, total_gpus }]) =>
        pill(`${labels.get(accelerator) ?? accelerator} ${free_gpus ?? "—"}/${total_gpus ?? "—"}`,
          free_gpus > 0 ? "good" : "muted"));
    container.title = `已探测 ${probed_hosts}/${configured_hosts} 节点 · 可达 ${reachable_hosts}`;
    container.replaceChildren(...(totals.length ? totals : [pill(configured_hosts === 0 ? "无节点" : "未探测", "muted")]));
  }

  function formatAge(epochSeconds) {
    if (!Number.isFinite(epochSeconds)) return "";
    const age = Math.floor(Date.now() / 1000 - epochSeconds);
    if (age < 15) return "刚刚";
    if (age < 60) return `${age}s 前`;
    if (age < 3600) return `${Math.floor(age / 60)}m 前`;
    return `${Math.floor(age / 3600)}h 前`;
  }

  function capacityBar(host) {
    const known = host.total_gpus > 0 && host.free_gpus != null;
    const total = known ? host.total_gpus : 1;
    const bar = svgElement("svg", {
      class: "gpu-bar", viewBox: `0 0 ${total} 1`, preserveAspectRatio: "none", "aria-hidden": "true",
    });
    function segment(type, x, width) {
      if (width > 0) bar.append(svgElement("rect", { class: "gpu-bar-" + type, x, y: 0, width, height: 1 }));
    }
    segment("track", 0, total);
    if (known) {
      const leased = Math.max(0, Math.min(total, host.leased_gpus ?? 0));
      const free = Math.max(0, Math.min(total - leased, host.free_gpus));
      const remaining = total - leased - free;
      const busy = Math.max(0, Math.min(remaining, host.external_busy_gpus ?? remaining));
      segment("leased", 0, leased);
      segment("busy", leased, busy);
      segment("free", leased + busy, free);
    }
    return bar;
  }

  function hasActiveGpu(host) {
    return host.leased_gpus > 0 || host.active_managed_jobs > 0;
  }

  function hasFreeGpu(host) {
    return host.reachable === true && (host.free_gpus > 0 || host.free_pods > 0);
  }

  function schedulableCapacity(host) {
    return host.backend === "batch_cli" && host.free_pods != null && host.pod_gpu
      ? host.free_pods * host.pod_gpu : (host.free_gpus ?? 0);
  }

  function gpuRatio(host) {
    const ratio = el("span", "gpu-ratio");
    const count = host.free_gpus ?? host.free_pods;
    if (count != null) {
      const free = el("span", "gpu-free", host.free_gpus != null ? count : `${count}P`);
      free.dataset.tone = count > 0 ? "good" : "muted";
      ratio.append(free);
    }
    if (host.free_gpus != null) ratio.append(el("span", "gpu-total", `/${host.total_gpus ?? "—"}`));
    else if (count == null) ratio.append(el("span", "gpu-total", "—"));
    return ratio;
  }

  function gpuSubtitle(host) {
    const { reachable, source, monitor_probe, endpoint_configured, backend, free_gpus, free_pods, pod_gpu,
      leased_gpus, active_managed_jobs, external_busy_gpus } = host;
    if (reachable === false) return hasActiveGpu(host) ? `不可达 · 已租 ${leased_gpus ?? 0}` : "不可达";
    if (source === "unprobed" || reachable == null) {
      if (!endpoint_configured) return "缺少工作区绑定";
      return monitor_probe === "off" ? "已禁用探活" : "未探测";
    }
    if (free_gpus === 0 && !hasActiveGpu(host)) return "已满载";
    const parts = [];
    if (backend === "batch_cli") {
      if (free_pods != null) {
        parts.push(`${free_pods} 整Pod`);
        const fragmented = free_gpus != null && pod_gpu > 0 ? free_gpus - free_pods * pod_gpu : 0;
        if (fragmented > 0) parts.push(`${fragmented} 碎片`);
      }
      if (leased_gpus > 0) parts.push(`已租 ${leased_gpus}`);
      else if (active_managed_jobs > 0) parts.push(`${active_managed_jobs} 作业`);
    } else {
      if (leased_gpus > 0) parts.push(`${leased_gpus} 租用`);
      if (external_busy_gpus > 0) parts.push(`${external_busy_gpus} 外部`);
      if (free_gpus > 0) parts.push(`${free_gpus} 空闲`);
    }
    return parts.join(" · ") || (free_gpus == null && free_pods == null ? "已联通 · 无配额数据" : "");
  }

  function updateGpuHost(row, host, onProbeHost) {
    const { summary, telemetry, detail, probe } = row;
    const batch = host.backend === "batch_cli";
    const name = el("strong", "gpu-host-name", host.host_id);
    name.title = host.host_id;
    let chip = host.hardware_label || (batch ? "DLC" : host.accelerator === "ppu" ? "PPU" : "GPU");
    if (batch && chip !== "DLC") chip += "·DLC";
    let tone = "muted";
    if (host.reachable === false || host.error) tone = "bad";
    else if (host.warning) tone = "warm";
    else if (hasFreeGpu(host)) tone = "good";
    else if (hasActiveGpu(host)) tone = "live";
    const top = el("span", "gpu-host-top");
    const chevron = el("span", "chevron");
    chevron.setAttribute("aria-hidden", "true");
    top.append(dot({ tone }), name, el("span", "gpu-chip", chip), gpuRatio(host), chevron);
    const bottom = el("span", "gpu-host-bottom");
    bottom.append(capacityBar(host), el("span", "gpu-sub", gpuSubtitle(host)));
    summary.replaceChildren(top, bottom);

    const source = host.source === "live_dispatch" ? "实时调度" : host.source === "probe_cache" ? "探测缓存" : "未探测";
    const meta = [host.host_id, batch ? "DLC 集群" : "SSH 主机", source, formatAge(host.probed_at)];
    if (host.disk_free_gb != null) meta.push(`磁盘 ${Math.round(host.disk_free_gb)} GB`);
    const chips = el("div", "gpu-chip-grid");
    if (batch) {
      for (const [gpu, count] of Object.entries(host.node_gpu_histogram ?? {}).sort(([a], [b]) => b - a)) {
        chips.append(el("span", "gpu-chip", `${gpu}卡×${count}机`));
      }
    } else {
      for (const gpu of host.gpus ?? []) {
        const used = Math.round((gpu.memory_used_mb ?? 0) / 1024);
        const total = Math.round((gpu.memory_total_mb ?? 0) / 1024);
        const tag = el("span", "gpu-chip", `#${gpu.index} ${gpu.utilization_pct ?? "-"}% ${used}/${total}G`);
        tag.dataset.state = gpu.external_busy ? "busy" : "free";
        chips.append(tag);
      }
    }
    telemetry.replaceChildren(el("div", "dispatch-meta", meta.filter(Boolean).join(" · ")));
    if (chips.childElementCount) telemetry.append(chips);
    if (host.error || host.warning) {
      const alert = el("div", "dispatch-alert", host.error || host.warning);
      alert.dataset.tone = host.error ? "bad" : "warm";
      telemetry.append(alert);
    }
    row.onProbeHost = onProbeHost;
    if (host.monitor_probe === "off") probe.remove();
    else if (probe.parentNode !== detail) detail.append(probe);
  }

  function gpuHostRow(id) {
    const node = el("details", "gpu-host");
    node.dataset.hostId = id;
    const summary = el("summary", "gpu-host-summary");
    const detail = el("div", "gpu-host-detail");
    const telemetry = el("div", "gpu-host-telemetry");
    const probe = el("button", "quiet-button gpu-host-probe", "重新探测");
    probe.type = "button";
    probe.dataset.hostId = id;
    const row = { node, summary, detail, telemetry, probe };
    probe.addEventListener("click", () => row.onProbeHost(id));
    detail.append(telemetry);
    node.append(summary, detail);
    return row;
  }

  function positionGpuRows(parent, nodes) {
    nodes.forEach((node, index) => {
      const current = parent.children[index];
      if (current !== node) parent.insertBefore(node, current ?? null);
    });
  }

  const gpuPanels = new WeakMap();

  function syncGpuPanel(container, payload, { onProbeHost }) {
    let panel = gpuPanels.get(container);
    if (!panel) {
      container.replaceChildren();
      const drawer = el("details", "gpu-collapsed");
      const summary = el("summary", "gpu-collapsed-summary");
      const list = el("div", "gpu-collapsed-list");
      drawer.append(summary, list);
      panel = { drawer, summary, list, rows: new Map(), empty: el("div", "dispatch-meta", "未配置集群节点") };
      gpuPanels.set(container, panel);
    }
    const focused = document.activeElement;
    const hadFocus = container.contains(focused);
    const hosts = payload.hosts ?? [];
    const primary = [];
    const folded = [];
    const counts = { unreachable: 0, full: 0, unknown: 0, unprobed: 0 };
    const foldedState = (host) => host.reachable === false ? "unreachable"
      : host.reachable === true ? (host.free_gpus != null || host.free_pods != null ? "full" : "unknown") : "unprobed";
    const foldedOrder = { unreachable: 0, full: 1, unknown: 2, unprobed: 3 };
    const byId = (a, b) => a.host_id.localeCompare(b.host_id);
    const ids = new Set();
    for (const host of hosts) {
      const id = host.host_id;
      ids.add(id);
      if (!panel.rows.has(id)) panel.rows.set(id, gpuHostRow(id));
      updateGpuHost(panel.rows.get(id), host, onProbeHost);
      if (hasActiveGpu(host) || hasFreeGpu(host)) primary.push(host);
      else {
        folded.push(host);
        counts[foldedState(host)]++;
      }
    }
    for (const [id, row] of panel.rows) {
      if (!ids.has(id)) {
        row.node.remove();
        panel.rows.delete(id);
      }
    }
    primary.sort((a, b) => schedulableCapacity(b) - schedulableCapacity(a) ||
      (b.free_gpus ?? -1) - (a.free_gpus ?? -1) || (b.leased_gpus ?? 0) - (a.leased_gpus ?? 0) || byId(a, b));
    folded.sort((a, b) => foldedOrder[foldedState(a)] - foldedOrder[foldedState(b)] || byId(a, b));
    const nodeFor = (host) => panel.rows.get(host.host_id).node;
    const visible = primary.map(nodeFor);
    if (folded.length) {
      const parts = [`其余 ${folded.length} 个节点`];
      if (counts.full) parts.push(`${counts.full} 满载`);
      if (counts.unknown) parts.push(`${counts.unknown} 无配额`);
      if (counts.unreachable) parts.push(`${counts.unreachable} 不可达`);
      if (counts.unprobed) parts.push(`${counts.unprobed} 未探测`);
      const label = document.createTextNode(parts.join(" · "));
      panel.summary.replaceChildren(...(counts.unreachable ? [dot({ tone: "bad" }), label] : [label]));
      positionGpuRows(panel.list, folded.map(nodeFor));
      visible.push(panel.drawer);
    } else panel.drawer.remove();
    if (hosts.length) panel.empty.remove();
    else visible.push(panel.empty);
    positionGpuRows(container, visible);
    if (hadFocus && document.activeElement !== focused && container.contains(focused)) {
      focused.focus({ preventScroll: true });
    }
  }

  function renderDispatch(payload) {
    const content = el("div", "dispatch-grid");
    const cutoff = Date.now() / 1000 - 86400;
    const runs = (payload.runs ?? []).filter((run) => !run.terminal || run.updated_at >= cutoff);
    for (const run of runs) {
      const card = el("div", "dispatch-card");
      const heading = el("div", "dispatch-head");
      const counts = Object.entries(run.task_counts ?? {}).map(([state, count]) => `${state} ${count}`);
      heading.append(dot({ tone: run.terminal || run.stale_controller ? "muted" : "live" }),
        el("strong", null, run.queue_name || run.run_id));
      if (run.stale_controller) heading.append(pill("控制器失联 · 待核实", "warm"));
      card.append(heading);
      if (run.queue_name) card.append(el("div", "dispatch-meta", run.run_id));
      card.append(el("div", "dispatch-meta", counts.join(" · ")));
      for (const task of run.active_tasks ?? []) {
        const row = el("div", "dispatch-task");
        const taskHeading = el("div", "dispatch-task-head");
        taskHeading.append(el("strong", null, task.id));
        if (task.state) taskHeading.append(pill(task.state, dispatchTaskTones.get(task.state)));
        const metadata = [task.host, task.nodes != null && task.gpus != null ? `${task.nodes}×${task.gpus} GPUs` : null]
          .filter(Boolean).join(" · ");
        row.append(taskHeading);
        if (metadata) row.append(el("div", "dispatch-meta", metadata));
        if (task.external_job_id) row.append(el("code", "dispatch-job", task.external_job_id));
        if (task.last_log_line) row.append(el("div", "dispatch-log", task.last_log_line));
        card.append(row);
      }
      if (run.recent_failures?.length) {
        const failures = el("details", "dispatch-failures");
        failures.append(el("summary", null, `近期失败 ${run.recent_failures.length}`));
        for (const failure of run.recent_failures) {
          const row = el("div", "dispatch-task");
          row.append(el("strong", null, failure.id));
          const meta = [failure.host, failure.failure_reason].filter(Boolean).join(" · ");
          if (meta) row.append(el("div", "dispatch-meta", meta));
          if (failure.last_log_line) row.append(el("div", "dispatch-log", failure.last_log_line));
          failures.append(row);
        }
        card.append(failures);
      }
      content.append(card);
    }
    if (!runs.length) content.append(el("div", "dispatch-meta", "过去 24 小时内无调度记录"));
    return content;
  }

  return {
    el, icon, pill, dot, terminal, unifiedStatus, statusBadge, setDisplayTitle, runSettings, renderProgress, renderDispatch,
    renderGpuSummary, formatAge, syncGpuPanel,
    duration, formatBytes, stripShellWrapper, commandPreview, renderEvent, renderNarration,
    buildDiffIndex, matchDiffFile, displayChangePath, hydrateFileDiff,
    copyButton, renderMarkdown, renderPrettyJson, renderRichText, verificationState, renderArtifacts,
  };
})();
