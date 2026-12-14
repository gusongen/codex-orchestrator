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

  let copyAnnouncementId = 0;

  function copyButton(text, label = "复制") {
    const button = el("button", "copy", label);
    button.type = "button";
    let timer;
    let reqId = 0;
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      event.preventDefault();
      const current = ++reqId;
      const announcementId = ++copyAnnouncementId;
      const ok = await copyText(text);
      if (current !== reqId) return;
      const result = ok ? "已复制" : "复制失败";
      button.textContent = result;
      button.dataset.copyState = ok ? "copied" : "error";
      if (announcementId === copyAnnouncementId) {
        const status = document.getElementById("sr-status");
        if (status) status.textContent = result;
      }
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (current !== reqId) return;
        button.textContent = label;
        delete button.dataset.copyState;
      }, 1600);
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
    const source = (text ?? "").trimStart();
    const line = firstLine(source);
    const display = startsDisplayMath(line) ? readDisplayMath(source.split(/\r?\n/), 0) : null;
    return inline(el("span"), display ? firstLine(display.source.trimStart()) : line, 0, true).textContent;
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
        const preview = cleanPreview(event.text);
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

  const mathNamespace = "http://www.w3.org/1998/Math/MathML";
  const mathLimits = new Set("sum prod int lim bigcup bigcap max min sup inf".split(" "));
  const mathFunctions = new Set(("gcd lcm sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh log ln exp min max "
    + "arg det dim ker lim limsup liminf sup inf Pr deg hom rank tr").split(" "));
  const greekLetters = {
    alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ϵ", varepsilon: "ε", zeta: "ζ", eta: "η",
    theta: "θ", vartheta: "ϑ", iota: "ι", kappa: "κ", lambda: "λ", mu: "μ", nu: "ν", xi: "ξ",
    omicron: "ο", pi: "π", rho: "ρ", varrho: "ϱ", sigma: "σ", varsigma: "ς", tau: "τ", upsilon: "υ",
    phi: "ϕ", varphi: "φ", chi: "χ", psi: "ψ", omega: "ω",
    Alpha: "Α", Beta: "Β", Gamma: "Γ", Delta: "Δ", Epsilon: "Ε", Zeta: "Ζ", Eta: "Η", Theta: "Θ",
    Iota: "Ι", Kappa: "Κ", Lambda: "Λ", Mu: "Μ", Nu: "Ν", Xi: "Ξ", Omicron: "Ο", Pi: "Π",
    Rho: "Ρ", Sigma: "Σ", Tau: "Τ", Upsilon: "Υ", Phi: "Φ", Chi: "Χ", Psi: "Ψ", Omega: "Ω",
  };
  const mathDelimiters = {
    "(": "(", ")": ")", "[": "[", "]": "]", "\\{": "{", "\\}": "}", "|": "|", "\\|": "‖", ".": "",
    "\\langle": "⟨", "\\rangle": "⟩", "\\lfloor": "⌊", "\\rfloor": "⌋", "\\lceil": "⌈", "\\rceil": "⌉",
  };
  const mathOperators = {
    equiv: "≡", mid: "∣", nmid: "∤", neq: "≠", ne: "≠", le: "≤", leq: "≤", ge: "≥", geq: "≥",
    approx: "≈", sim: "∼", simeq: "≃", cong: "≅", propto: "∝", in: "∈", notin: "∉", ni: "∋",
    subset: "⊂", subseteq: "⊆", supset: "⊃", supseteq: "⊇", cup: "∪", cap: "∩", setminus: "∖",
    emptyset: "∅", varnothing: "∅", forall: "∀", exists: "∃", neg: "¬", lnot: "¬", land: "∧", lor: "∨",
    to: "→", rightarrow: "→", leftarrow: "←", leftrightarrow: "↔", Rightarrow: "⇒", implies: "⇒",
    Leftarrow: "⇐", Leftrightarrow: "⇔", iff: "⇔", mapsto: "↦", times: "×", cdot: "⋅", cdots: "⋯",
    ldots: "…", dots: "…", pm: "±", mp: "∓", div: "÷", circ: "∘", oplus: "⊕", otimes: "⊗",
    infty: "∞", partial: "∂", nabla: "∇", angle: "∠", perp: "⊥", parallel: "∥", therefore: "∴",
    because: "∵", star: "⋆", dagger: "†", sum: "∑", prod: "∏", int: "∫", bigcup: "⋃", bigcap: "⋂",
  };
  const mathSpaces = {
    ",": "0.1667em", ";": "0.2778em", ":": "0.2222em", "!": "-0.1667em",
    " ": "0.3333em", quad: "1em", qquad: "2em",
  };
  const mathAccents = { hat: "^", bar: "¯", overline: "¯", vec: "→", tilde: "~", dot: "˙", ddot: "¨", underline: "_" };
  const mathFonts = { mathrm: "normal", mathbf: "bold", boldsymbol: "bold-italic", mathit: "italic", mathcal: "script", mathbb: "double-struck" };
  const scriptLetters = [..."𝒜ℬ𝒞𝒟ℰℱ𝒢ℋℐ𝒥𝒦ℒℳ𝒩𝒪𝒫𝒬ℛ𝒮𝒯𝒰𝒱𝒲𝒳𝒴𝒵𝒶𝒷𝒸𝒹ℯ𝒻ℊ𝒽𝒾𝒿𝓀𝓁𝓂𝓃ℴ𝓅𝓆𝓇𝓈𝓉𝓊𝓋𝓌𝓍𝓎𝓏"];
  const blackboardLetters = { R: "ℝ", Z: "ℤ", N: "ℕ", Q: "ℚ", C: "ℂ", P: "ℙ", E: "𝔼", F: "𝔽", H: "ℍ" };
  const mathEnvironments = {
    pmatrix: ["(", ")"], bmatrix: ["[", "]"], vmatrix: ["|", "|"], cases: ["{", ""],
    matrix: [], aligned: [], "align*": [],
  };
  const invalidMath = Symbol();
  const mathDepthLimit = 24;
  const mathTokenLimit = 2048;

  function mathElement(tag, content, attributes) {
    const node = document.createElementNS(mathNamespace, tag);
    if (typeof content === "string") node.textContent = content;
    else node.append(...content);
    if (attributes) {
      for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    }
    return node;
  }

  function mathGroup(nodes) {
    return nodes.length === 1 ? nodes[0] : mathElement("mrow", nodes);
  }

  function mathSpace(width) {
    return mathElement("mspace", [], { width });
  }

  function fencedMath(left, nodes, right) {
    const fence = (value, form) => value ? [mathElement("mo", value, { stretchy: "true", form })] : [];
    return mathElement("mrow", [...fence(left, "prefix"), ...nodes, ...fence(right, "postfix")]);
  }

  class LatexParser {
    constructor(source, tokens, display) {
      this.source = source;
      this.tokens = tokens;
      this.display = display;
      this.index = 0;
    }

    peek() {
      return this.tokens[this.index]?.[0];
    }

    take(expected) {
      if (this.peek() !== expected) return false;
      this.index++;
      return true;
    }

    require(expected) {
      if (!this.take(expected)) throw invalidMath;
    }

    sequence(depth, stops = []) {
      if (depth > mathDepthLimit) throw invalidMath;
      const nodes = [];
      while (this.peek() !== undefined && !stops.includes(this.peek())) {
        const limits = this.display && mathLimits.has(this.peek().slice(1));
        const base = this.atom(depth);
        let sub, sup;
        while (this.peek() === "_" || this.peek() === "^") {
          if (this.take("_")) {
            if (sub) throw invalidMath;
            sub = this.atom(depth + 1);
          } else {
            this.require("^");
            if (sup) throw invalidMath;
            sup = this.atom(depth + 1);
          }
        }
        if (sub && sup) nodes.push(mathElement(limits ? "munderover" : "msubsup", [base, sub, sup]));
        else if (sub) nodes.push(mathElement(limits ? "munder" : "msub", [base, sub]));
        else if (sup) nodes.push(mathElement(limits ? "mover" : "msup", [base, sup]));
        else nodes.push(base);
      }
      return nodes;
    }

    group(depth) {
      this.require("{");
      return this.until(depth, "}");
    }

    until(depth, close) {
      const nodes = this.sequence(depth, [close]);
      this.require(close);
      return mathGroup(nodes);
    }

    rawGroup(depth) {
      const start = this.tokens[this.index]?.index;
      this.require("{");
      let nesting = 1;
      while (this.peek() !== undefined) {
        const token = this.tokens[this.index++];
        if (token[0] === "{" && ++nesting + depth > mathDepthLimit) throw invalidMath;
        if (token[0] === "}" && --nesting === 0) return this.source.slice(start + 1, token.index);
      }
      throw invalidMath;
    }

    atom(depth) {
      if (depth > mathDepthLimit || this.peek() === undefined) throw invalidMath;
      const token = this.tokens[this.index++][0];
      if (token === "{") return this.until(depth + 1, "}");
      if (/^[0-9]/.test(token)) return mathElement("mn", token);
      if (/^[A-Za-z\p{Script=Greek}]$/u.test(token)) return mathElement("mi", token);
      if (/^[+=<>,;:()[\]|/!*.-]$/.test(token)) return mathElement("mo", token === "-" ? "−" : token);
      if (token.startsWith("\\")) return this.command(token.slice(1), depth + 1);
      throw invalidMath;
    }

    command(name, depth) {
      if (depth > mathDepthLimit) throw invalidMath;
      if (Object.hasOwn(greekLetters, name)) return mathElement("mi", greekLetters[name]);
      if (Object.hasOwn(mathOperators, name)) return mathElement("mo", mathOperators[name]);
      if (Object.hasOwn(mathDelimiters, "\\" + name)) return mathElement("mo", mathDelimiters["\\" + name]);
      if (Object.hasOwn(mathSpaces, name)) return mathSpace(mathSpaces[name]);
      if (mathFunctions.has(name)) return mathElement("mi", name, { mathvariant: "normal" });
      if (name === "ell") return mathElement("mi", "ℓ");
      if (/^[%_&#$]$/.test(name)) return mathElement("mo", name);
      if (["frac", "dfrac", "tfrac", "binom"].includes(name)) {
        const children = [this.group(depth), this.group(depth)];
        if (name === "binom") return fencedMath("(", [mathElement("mfrac", children, { linethickness: "0" })], ")");
        return mathElement("mfrac", children);
      }
      if (name === "sqrt") {
        const index = this.take("[") ? this.until(depth, "]") : null;
        const radicand = this.group(depth);
        return index ? mathElement("mroot", [radicand, index]) : mathElement("msqrt", [radicand]);
      }
      if (name === "bmod") return mathElement("mo", "mod");
      if (name === "mod" || name === "pmod") {
        const mod = mathElement("mi", "mod", { mathvariant: "normal" });
        if (name === "mod") return mathElement("mrow", [mathSpace("0.4em"), mod, mathSpace("0.25em")]);
        return mathElement("mrow", [mathSpace("0.5em"), mathElement("mo", "("), mod,
          mathSpace("0.25em"), this.atom(depth), mathElement("mo", ")")]);
      }
      if (name === "operatorname" || name === "text" || name === "textrm") {
        const text = this.rawGroup(depth).replace(/\\([{}%_&#$\\ ])/g, "$1");
        return name === "operatorname" ? mathElement("mi", text, { mathvariant: "normal" }) : mathElement("mtext", text);
      }
      if (Object.hasOwn(mathFonts, name)) return this.font(name, this.group(depth));
      if (Object.hasOwn(mathAccents, name)) {
        const children = [this.atom(depth), mathElement("mo", mathAccents[name])];
        return name === "underline" ? mathElement("munder", children, { accentunder: "true" })
          : mathElement("mover", children, { accent: "true" });
      }
      if (name === "left") {
        const left = this.delimiter();
        const nodes = this.sequence(depth, ["\\right"]);
        this.require("\\right");
        return fencedMath(left, nodes, this.delimiter());
      }
      if (name === "begin") return this.environment(depth);
      throw invalidMath;
    }

    font(name, body) {
      const variant = mathFonts[name];
      const wrapper = mathElement("mstyle", [body], { mathvariant: variant });
      for (const node of wrapper.querySelectorAll("mi")) {
        const value = node.textContent;
        if (node.getAttribute("mathvariant")) continue;
        node.setAttribute("mathvariant", variant);
        if (name === "mathbb" && Object.hasOwn(blackboardLetters, value)) node.textContent = blackboardLetters[value];
        if (name === "mathcal" && /^[A-Za-z]$/.test(value)) {
          const index = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz".indexOf(value);
          node.textContent = scriptLetters[index];
        }
      }
      return wrapper;
    }

    delimiter() {
      const token = this.peek();
      if (!Object.hasOwn(mathDelimiters, token)) throw invalidMath;
      this.index++;
      return mathDelimiters[token];
    }

    environment(depth) {
      const name = this.rawGroup(depth);
      if (!Object.hasOwn(mathEnvironments, name)) throw invalidMath;
      const rows = [];
      do {
        const cells = [];
        do {
          cells.push(mathElement("mtd", this.sequence(depth, ["&", "\\\\", "\\end"])));
        } while (this.take("&"));
        rows.push(mathElement("mtr", cells));
      } while (this.take("\\\\") && this.peek() !== "\\end");
      this.require("\\end");
      if (this.rawGroup(depth) !== name) throw invalidMath;
      const table = mathElement("mtable", rows);
      const [left, right] = mathEnvironments[name];
      return left ? fencedMath(left, [table], right) : table;
    }
  }

  function renderMath(source, display = false) {
    const tokens = [];
    for (const token of source.matchAll(/\\(?:[A-Za-z]+|[^\r\n])|[0-9]+(?:\.[0-9]+)?|\S/gu)) {
      if (tokens.length === mathTokenLimit) return null;
      tokens.push(token);
    }
    if (!tokens.length) return null;
    try {
      const nodes = new LatexParser(source, tokens, display).sequence(0);
      const math = mathElement("math", nodes, { xmlns: mathNamespace });
      if (display) math.setAttribute("display", "block");
      return math;
    } catch (error) {
      if (error !== invalidMath) throw error;
      return null;
    }
  }

  // Code closes at a complete run of matching length. Math stays on a single source line.
  const inlineSpans = new RegExp([
    String.raw`(?<!\x60)(?<code>\x60+)(?!\x60)[\s\S]+?(?<!\x60)\k<code>(?!\x60)`,
    String.raw`(?<!\\)\\\((?<paren>(?:\\(?!\()[^\n\x60]|[^\\\n\x60])*?)\\\)`,
    String.raw`(?<!\\)\\\[(?<bracket>(?:\\(?!\[)[^\n\x60]|[^\\\n\x60])*?)\\\]`,
    String.raw`(?<![\\$])\$\$(?!\$)(?<double>(?:\\[^\n\x60]|[^\\$\n\x60])*?)\$\$(?!\$)`,
    String.raw`(?<![\\$0-9])\$(?![\s$])(?<single>(?:\\[^\n\x60]|[^\\$\n\x60])+)(?<![\\\s])\$(?![0-9])`,
  ].join("|"), "g");
  const inlineLinkTarget = /^(?:<[^<>]+>|(?:[^()\s<>]|\([^()\s<>]*\))+)$/;

  function inlineSpanSource(span) {
    return span.groups.paren ?? span.groups.bracket ?? span.groups.double ?? span.groups.single;
  }

  function maskInlineSpans(text, spans) {
    const masked = [];
    let end = 0;
    for (const span of spans) {
      masked.push(text.slice(end, span.index), "\uFFFC".repeat(span[0].length));
      end = span.index + span[0].length;
    }
    masked.push(text.slice(end));
    return masked.join("");
  }

  function inline(parent, text, depth = 0, preview = false) {
    // Keep code and math opaque while matching emphasis and link labels at their original offsets.
    const spans = [...text.matchAll(inlineSpans)];
    const pattern = /(?<![\\!])\[([^\[\]]+)\]\((<[^<>]+>|(?:[^()\s<>]|\([^()\s<>]*\))+)\)|\*\*[^*]+\*\*|__[^_]+__|\*[^*]+\*|_[^_]+_/g;
    const appendText = (value) => parent.append(document.createTextNode(value.replace(/\n/g, " ")));
    let nextSpan = 0;
    function appendRange(start, end) {
      while (spans[nextSpan]?.index < start) nextSpan++;
      while (spans[nextSpan]?.index < end) {
        const span = spans[nextSpan++];
        appendText(text.slice(start, span.index));
        const code = span.groups.code;
        if (code) {
          let value = span[0].slice(code.length, -code.length).replace(/\n/g, " ");
          if (code.length > 1 && value.startsWith(" ") && value.endsWith(" ") && value.trim()) value = value.slice(1, -1);
          parent.append(el("code", null, value));
        } else {
          const source = inlineSpanSource(span);
          const math = !preview && renderMath(source);
          if (math) parent.append(math);
          else appendText(preview && source.trim() ? source : span[0]);
        }
        start = span.index + span[0].length;
      }
      appendText(text.slice(start, end));
    }

    let offset = 0;
    for (const match of maskInlineSpans(text, spans).matchAll(pattern)) {
      const part = match[0];
      const start = match.index;
      const end = start + part.length;
      if (match[2] !== undefined) {
        const label = text.slice(start + 1, start + 1 + match[1].length);
        const rawTarget = text.slice(end - 1 - match[2].length, end - 1).replace(/\n/g, " ");
        if (!inlineLinkTarget.test(rawTarget)) continue;
        const target = rawTarget.replace(/^<(.+)>$/, "$1");
        const node = linkReference(target);
        if (!node) continue;
        appendRange(offset, start);
        if (depth >= 4) node.textContent = label.replace(/\n/g, " ");
        else inline(node, label, depth + 1, preview);
        parent.append(node);
        offset = end;
        continue;
      }
      const marker = /^(\*\*|__|\*|_)/.exec(part)[0];
      if (part.length <= marker.length * 2) continue;
      if (marker === "_" && (/\w/.test(text[start - 1] ?? "") || /\w/.test(text[end] ?? ""))) continue;
      appendRange(offset, start);
      const value = text.slice(start + marker.length, end - marker.length);
      const node = el(marker.length === 2 ? "strong" : "em");
      if (depth >= 4) node.textContent = value.replace(/\n/g, " ");
      else inline(node, value, depth + 1, preview);
      parent.append(node);
      offset = end;
    }
    appendRange(offset, text.length);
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
  const displayMathOpening = /^ {0,3}(\$\$(?!\$)|\\\[)/;
  const displayMathClosings = {
    "$$": /^((?:\\.|[^\\])*?)\$\$/,
    "\\[": /^((?:\\.|[^\\])*?)\\\]/,
  };

  function startsDisplayMath(line) {
    const opening = displayMathOpening.exec(line);
    if (!opening) return false;
    const rest = line.slice(opening[0].length);
    const close = displayMathClosings[opening[1]].exec(rest);
    return !close || !rest.slice(close[0].length).trim();
  }

  function readDisplayMath(lines, start) {
    const opening = displayMathOpening.exec(lines[start]);
    if (!opening) return null;
    const closing = displayMathClosings[opening[1]];
    const source = [];
    for (let index = start; index < lines.length; index++) {
      const line = index === start ? lines[index].slice(opening[0].length) : lines[index];
      if (index > start && (backtickFencePattern.test(line) || tildeFencePattern.test(line))) break;
      const close = closing.exec(line);
      if (close) {
        if (line.slice(close[0].length).trim()) break;
        source.push(close[1]);
        return { source: source.join("\n"), end: index + 1 };
      }
      if (index > start && displayMathOpening.test(line)) break;
      source.push(line);
    }
    return null;
  }

  function tableCells(line) {
    const text = line.trim();
    const spans = [...text.matchAll(inlineSpans)].filter((span) => !span.groups.code);
    const masked = maskInlineSpans(text, spans);
    const cells = [];
    let start = 0;
    for (const match of masked.matchAll(/(?<!\\)\|/g)) {
      if (match.index > 0) cells.push(text.slice(start, match.index));
      start = match.index + 1;
    }
    if (start < text.length || !cells.length) cells.push(text.slice(start));
    return cells.map((cell) => {
      // Undo Markdown's pipe escape only outside LaTeX.
      let start = 0;
      const parts = [];
      for (const span of cell.matchAll(inlineSpans)) {
        if (span.groups.code) continue;
        parts.push(cell.slice(start, span.index).replace(/\\\|/g, "|"), span[0]);
        start = span.index + span[0].length;
      }
      parts.push(cell.slice(start).replace(/\\\|/g, "|"));
      return parts.join("").trim();
    });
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
    while (lines[index]?.trim() && lines[index].includes("|") && !startsDisplayMath(lines[index])) {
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
      const displayMath = readDisplayMath(lines, index - 1);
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
      } else if (displayMath) {
        const math = /\x60/.test(displayMath.source) ? null : renderMath(displayMath.source, true);
        if (math) {
          const block = el("div", "md-math-block");
          block.append(math);
          root.append(block);
        } else {
          root.append(el("p", null, lines.slice(index - 1, displayMath.end).join("\n")));
        }
        index = displayMath.end;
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
          .some((pattern) => pattern.test(lines[index])) && !startsDisplayMath(lines[index]) && !tableHeader(lines, index)) {
          paragraph.push(lines[index++].trim());
        }
        root.append(inline(el("p"), paragraph.join("\n")));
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
    if (host.accelerator === "cpu") return "CPU 配额 · 无 GPU/PPU";
    if (free_gpus === 0 && !hasActiveGpu(host)) return "已满载";
    const parts = [];
    if (backend === "batch_cli") {
      if (free_pods != null) {
        parts.push(`${free_pods} ${host.capacity_source === "personal_oauth_cli" ? "可调度整节点" : "整Pod"}`);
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
    const name = el("strong", "gpu-host-name", (host.quota_name || host.host_id));
    name.title = host.quota_id || host.host_id;
    let chip = host.gpu_type || host.hardware_label || (batch ? "DLC" : host.accelerator === "ppu" ? "PPU" : "GPU");
    if (host.accelerator === "ppu") chip = `PPU·${chip}`;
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
    const nodeDetailsOpen = telemetry.querySelector?.(".gpu-node-list")?.open ?? false;
    telemetry.replaceChildren(el("div", "dispatch-meta", meta.filter(Boolean).join(" · ")));
    if (batch) {
      if (host.summary_excluded) telemetry.append(el("div", "dispatch-meta", "子配额 · 已包含在父池，汇总不重复计数"));
      if (host.accelerator === "ppu") telemetry.append(el("div", "dispatch-meta", `PPU · 整节点按配置的 ${host.pod_gpu ?? "未知"} 卡计算；CPU/内存可调度性未验证`));
      const allocated = host.total_gpus != null && host.free_gpus != null ? host.total_gpus - host.free_gpus : "未知";
      telemetry.append(el("div", "dispatch-meta", `已分配资源 ${allocated}/${host.total_gpus ?? "未知"} 卡 · 实际计算利用率：未知（未提供指标）`));
      telemetry.append(el("div", "dispatch-meta", `配额 ${host.quota_id ?? "未知"} · 更新 ${host.probed_at ? new Date(host.probed_at * 1000).toLocaleString() : "未知"}`));
      if (host.free_pods == null) telemetry.append(el("div", "dispatch-meta", "节点可调度资源：未知或无权限"));
      const nodes = el("details", "gpu-node-list");
      nodes.open = nodeDetailsOpen;
      const nodeCount = host.node_details?.length ?? 0;
      const nodeCountKnown = host.nodes_known === true || nodeCount > 0;
      nodes.append(el("summary", null, nodeCountKnown
        ? `节点详情 ${nodeCount} · 已分配 / 总卡数 · 空闲`
        : "节点详情未知 · 未获取节点明细"));
      if (!nodeCountKnown) nodes.append(el("div", "dispatch-meta", "节点明细暂不可用，节点数量与可调度资源尚未确认。"));
      for (const node of host.node_details ?? []) {
        nodes.append(el("div", "gpu-node-line", `${node.name} · ${node.gpu_type} · ${node.state} · ${node.allocated ?? "未知"}/${node.total ?? "未知"} · 空闲 ${node.free ?? "未知"}`));
      }
      telemetry.append(nodes);
    }
    if (chips.childElementCount) telemetry.append(chips);
    if (host.error || host.warning) {
      const warning = host.warning === "GPU probe reported a warning"
        ? (batch && host.nodes_known !== true
          ? "节点明细查询未成功；节点数量和可调度整节点数暂未知。"
          : "算力探测出现警告，具体原因未提供。")
        : host.warning;
      const alert = el("div", "dispatch-alert", host.error || warning);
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

  function positionRows(parent, nodes) {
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
    const counts = { unreachable: 0, full: 0, unknown: 0, unprobed: 0, cpu: 0 };
    const foldedState = (host) => host.accelerator === "cpu" ? "cpu" : host.reachable === false ? "unreachable"
      : host.reachable === true ? (host.free_gpus != null || host.free_pods != null ? "full" : "unknown") : "unprobed";
    const foldedOrder = { unreachable: 0, full: 1, unknown: 2, unprobed: 3, cpu: 4 };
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
      if (counts.cpu) parts.push(`${counts.cpu} CPU 配额`);
      if (counts.full) parts.push(`${counts.full} 满载`);
      if (counts.unknown) parts.push(`${counts.unknown} 无配额`);
      if (counts.unreachable) parts.push(`${counts.unreachable} 不可达`);
      if (counts.unprobed) parts.push(`${counts.unprobed} 未探测`);
      const label = document.createTextNode(parts.join(" · "));
      panel.summary.replaceChildren(...(counts.unreachable ? [dot({ tone: "bad" }), label] : [label]));
      positionRows(panel.list, folded.map(nodeFor));
      visible.push(panel.drawer);
    } else panel.drawer.remove();
    if (hosts.length) panel.empty.remove();
    else visible.push(panel.empty);
    positionRows(container, visible);
    if (hadFocus && document.activeElement !== focused && container.contains(focused)) {
      focused.focus({ preventScroll: true });
    }
  }

  const dispatchStates = new Map([
    ["completed", ["已完成", "good", "completed"]],
    ["succeeded", ["已完成", "good", "completed"]],
    ["done", ["已完成", "good", "completed"]],
    ["ok", ["已完成", "good", "completed"]],
    ["running", ["运行中", "live", "active"]],
    ["active", ["运行中", "live", "active"]],
    ["starting", ["启动中", "live", "active"]],
    ["submitting", ["提交中", "live", "active"]],
    ["queued", ["排队中", "warm", "waiting"]],
    ["ready", ["就绪", "warm", "waiting"]],
    ["pending", ["等待中", "warm", "waiting"]],
    ["failed", ["失败", "bad", "anomaly"]],
    ["stalled", ["停滞", "bad", "anomaly"]],
    ["blocked_dep", ["依赖阻塞", "bad", "anomaly"]],
    ["cancelled", ["已取消", "muted", "cancelled"]],
    ["canceled", ["已取消", "muted", "cancelled"]],
  ]);
  const dispatchFilters = [
    ["all", "全部"], ["active", "运行中"], ["anomaly", "异常"],
    ["waiting", "等待中"], ["completed", "已完成"],
  ];
  const dispatchClocks = new WeakMap();

  function dispatchKey(run) {
    return (run.run_dir || "") + "::" + (run.run_id || "");
  }

  function dispatchTitle(run) {
    return run.queue_name || run.primary_task_id || run.run_id;
  }

  function dispatchGroupCounts(run) {
    const groups = { active: 0, waiting: 0, completed: 0, anomaly: 0, cancelled: 0 };
    for (const [state, count] of Object.entries(run.display_counts ?? {})) {
      const group = dispatchStates.get(state)?.[2];
      if (group) groups[group] += count;
    }
    return groups;
  }

  function dispatchStatus(run) {
    if (!run.terminal) {
      if (run.controller_status === "alive") return ["运行中", "live"];
      return [run.controller_status === "lost" ? "控制器失联" : "状态待核实", "warm"];
    }
    const { completed, anomaly } = dispatchGroupCounts(run);
    if (run.task_total > 0 && completed === run.task_total) return ["全部完成", "good"];
    if (anomaly > 0) return ["已结束 · 有异常", "bad"];
    return ["已结束", "muted"];
  }

  function dispatchBucket(run, now) {
    if (!run.terminal && run.controller_status === "alive") return "active";
    const recent = Number.isFinite(run.updated_at) && run.updated_at >= now - 86400;
    if (run.terminal) return recent ? "finished" : "hidden";
    return recent ? "check" : "historical";
  }

  function dispatchAge(seconds) {
    if (!Number.isFinite(seconds)) return "时间未记录";
    const age = Math.max(0, seconds);
    if (age >= 86400) return (age / 86400).toFixed(1) + "d 前";
    if (age >= 3600) return (age / 3600).toFixed(1) + "h 前";
    if (age >= 60) return Math.floor(age / 60) + "m 前";
    return Math.floor(age) + "s 前";
  }

  function dispatchTime(timestamp, display) {
    if (!Number.isFinite(timestamp)) return el("span", null, display(null));
    const node = el("time");
    node.dataset.ts = String(timestamp);
    dispatchClocks.set(node, display);
    return node;
  }

  function updateDispatchTimes(root, now) {
    for (const node of root.querySelectorAll("time")) {
      const display = dispatchClocks.get(node);
      if (!display) continue;
      const label = display(now, Number(node.dataset.ts));
      if (label !== node.textContent) node.textContent = label;
    }
  }

  function absoluteTime(timestamp) {
    if (!Number.isFinite(timestamp)) return "—";
    const date = new Date(timestamp * 1000);
    return Number.isFinite(date.getTime()) ? date.toLocaleString() : "—";
  }

  function dispatchDuration(seconds) {
    const whole = Math.max(0, Math.floor(seconds));
    if (whole < 60) return whole + "s";
    const hours = Math.floor(whole / 3600);
    const minutes = Math.floor(whole / 60) % 60;
    return (hours ? hours + "h " : "") + minutes + "m";
  }

  function dispatchRunAge(run) {
    const taskEnd = run.terminal && run.task_total === 1 && Number.isFinite(run.last_task_finished_at);
    const timestamp = taskEnd ? run.last_task_finished_at : run.updated_at || null;
    return dispatchTime(timestamp, (now, ts) => now === null ? "更新时间未记录"
      : (taskEnd ? "任务结束于 " : "更新于 ") + dispatchAge(now - ts));
  }

  function dispatchProgress(run, spaced = false) {
    const { completed } = dispatchGroupCounts(run);
    const divider = spaced ? " / " : "/";
    return run.task_total ? "已完成 " + completed + divider + run.task_total : "无任务";
  }

  function dispatchBreakdown(run) {
    const totals = new Map();
    for (const [state, count] of Object.entries(run.display_counts ?? {})) {
      if (count <= 0) continue;
      const [label, tone] = dispatchStates.get(state) ?? [state || "未知", "muted"];
      const key = tone + ":" + label;
      const item = totals.get(key) ?? { label, tone, count: 0 };
      item.count += count;
      totals.set(key, item);
    }
    return Array.from(totals.values());
  }

  function dispatchProgressBar(breakdown) {
    const bar = el("span", "dispatch-progress-bar");
    bar.setAttribute("aria-hidden", "true");
    const segments = new Map([["good", 0], ["live", 0], ["warm", 0], ["bad", 0], ["muted", 0]]);
    for (const { tone, count } of breakdown) segments.set(tone, segments.get(tone) + count);
    for (const [tone, count] of segments) {
      if (!count) continue;
      const segment = el("span", "dispatch-segment");
      segment.dataset.tone = tone;
      segment.style.flexGrow = String(count);
      bar.append(segment);
    }
    return bar;
  }

  function dispatchCard(run, onSelect) {
    const [label, tone] = dispatchStatus(run);
    const card = el("button", "dispatch-card");
    card.type = "button";
    card.dataset.dispatchKey = dispatchKey(run);
    card.setAttribute("aria-pressed", "false");
    card.addEventListener("click", () => onSelect(card.dataset.dispatchKey));
    const heading = el("span", "dispatch-head");
    const title = el("strong", "truncate", dispatchTitle(run));
    title.title = dispatchTitle(run);
    heading.append(dot({ tone }), title, pill(label, tone));
    const breakdown = dispatchBreakdown(run);
    const progress = el("span", "dispatch-card-progress");
    const callout = ["失败", "停滞", "依赖阻塞", "运行中", "提交中", "排队中", "就绪", "启动中", "等待中", "已取消"]
      .map((name) => breakdown.find((entry) => entry.label === name)).find(Boolean);
    progress.append(dispatchProgressBar(breakdown), el("span", null, dispatchProgress(run)));
    if (callout) progress.append(el("span", "dispatch-callout", callout.label + " " + callout.count));
    const context = el("span", "dispatch-context");
    const host = run.execution_hosts?.[0];
    const extra = (run.execution_host_count ?? 0) - 1;
    const hostChip = el("span", "dispatch-host-chip truncate",
      host ? host + (extra > 0 ? " +" + extra : "") : "未分配主机");
    if (host) hostChip.title = run.execution_hosts.join(" · ");
    context.append(dispatchRunAge(run), hostChip);
    card.append(heading, progress, context);
    return card;
  }

  function renderDispatch(payload, onSelect, archiveOpen = false) {
    const root = el("div", "dispatch-grid");
    const current = el("div", "dispatch-grid");
    const archive = el("details", "dispatch-stale-group");
    archive.open = archiveOpen;
    const heading = el("summary");
    const historical = el("div", "dispatch-grid");
    archive.append(heading, historical);
    const empty = el("p", "dispatch-meta", "过去 24 小时内无调度记录");
    root.append(current, archive, empty);
    const entries = (payload.runs ?? []).map((run) => ({ run, card: null, bucket: null }));
    let initialized = false;
    return {
      root, archive, summary: "",
      select(key) {
        for (const { run, card } of entries) card?.setAttribute("aria-pressed", String(dispatchKey(run) === key));
      },
      update(now, key) {
        const groups = { active: [], check: [], finished: [], historical: [] };
        let changed = !initialized;
        initialized = true;
        for (const entry of entries) {
          const bucket = dispatchBucket(entry.run, now);
          changed ||= bucket !== entry.bucket;
          entry.bucket = bucket;
          if (bucket === "hidden") {
            entry.card?.remove();
            continue;
          }
          entry.card ??= dispatchCard(entry.run, onSelect);
          groups[bucket].push(entry.card);
        }
        if (changed) {
          const focused = document.activeElement;
          const active = groups.active.length;
          const finished = groups.finished.length;
          const needsCheck = groups.check.length + groups.historical.length;
          const visible = active + finished + needsCheck;
          const parts = ["进行中 " + active];
          if (finished) parts.push("近24h结束 " + finished);
          if (needsCheck) parts.push("待核实 " + needsCheck);
          positionRows(current, [...groups.active, ...groups.check, ...groups.finished]);
          positionRows(historical, groups.historical);
          heading.textContent = "历史待核实 (" + groups.historical.length + ")";
          archive.hidden = !groups.historical.length;
          current.hidden = !(active + groups.check.length + finished);
          empty.hidden = Boolean(visible);
          this.select(key);
          if (focused && root.contains(focused)) {
            const target = historical.contains(focused) && !archive.open ? heading : focused;
            if (document.activeElement !== target) target.focus({ preventScroll: true });
          }
          this.summary = visible ? parts.join(" · ") : "无记录";
        }
      },
    };
  }

  function taskState(task) {
    return dispatchStates.get(task.state) ?? [task.state || "未知", "muted", "other"];
  }

  function dispatchField(label, ...values) {
    const field = el("div", "dispatch-field");
    field.append(el("span", "dispatch-field-label", label), ...values);
    return field;
  }

  function dispatchCopyField(label, value, truncated = false) {
    const content = el("div", "dispatch-copy-value");
    content.append(el("code", null, value || "—"));
    if (value) {
      const actions = el("div", "dispatch-copy-actions");
      const copy = copyButton(value);
      copy.setAttribute("aria-label", "复制" + label);
      copy.dataset.dispatchFocus = "copy:" + label;
      actions.append(copy);
      if (truncated) {
        copy.disabled = true;
        actions.append(pill("已截断", "muted"));
      }
      content.append(actions);
    }
    return dispatchField(label, content);
  }

  function taskAllocation(run, task) {
    if (run.hosts?.[task.host]?.backend === "batch_cli") {
      const recorded = run.active_tasks?.find((row) => row.id === task.id && row.host === task.host);
      if (recorded?.nodes && recorded.gpus != null) return recorded.nodes + "×" + recorded.gpus + " GPUs";
      if (task.nodes == null && task.gpu_ids?.length) return "调度槽位 " + task.gpu_ids.join(", ");
    }
    if (task.nodes > 1 && task.gpus != null) return task.nodes + "×" + task.gpus + " GPUs";
    if (task.gpu_ids?.length) return "GPU " + task.gpu_ids.join(", ");
    return task.gpus == null ? null : task.gpus + " GPUs";
  }

  function taskDuration(run, task) {
    const start = task.started_at;
    if (!Number.isFinite(start) || ["queued", "ready", "pending", "submitting"].includes(task.state)) {
      return el("span", null, "—");
    }
    if (Number.isFinite(task.finished_at)) return el("span", null, dispatchDuration(task.finished_at - start));
    if (!run.terminal && ["running", "starting"].includes(task.state)) {
      if (run.controller_status === "alive") {
        return dispatchTime(start, (now, ts) => "运行中 " + dispatchDuration(now - ts));
      }
      if (run.updated_at) return el("span", null, "快照 " + dispatchDuration(run.updated_at - start));
    }
    return el("span", null, "—");
  }

  function taskReason(task) {
    return [task.failure_kind || task.failure_reason, task.cancel_reason].filter(Boolean).join(" · ");
  }

  function dispatchTaskRow(run, task, open) {
    const row = el("details", "dispatch-task-row dispatch-task-item");
    row.dataset.taskId = task.id;
    row.open = open;
    const [label, tone, group] = taskState(task);
    const heading = el("summary", "dispatch-task-summary");
    heading.dataset.dispatchFocus = "summary";
    const identity = el("span", "dispatch-task-identity");
    const taskId = el("code", "truncate", task.id || "—");
    taskId.title = task.id;
    identity.append(pill(label, tone), taskId);
    const metadata = el("span", "dispatch-task-meta");
    const placement = [task.host || "未分配主机", taskAllocation(run, task)].filter(Boolean).join(" · ");
    const host = el("span", "dispatch-host-chip truncate", placement);
    host.title = placement;
    metadata.append(host);
    if (task.external_job_id) {
      const job = el("code", "dispatch-job truncate", task.external_job_id);
      job.title = task.external_job_id;
      metadata.append(job);
    }
    metadata.append(taskDuration(run, task));
    const attempt = task.attempt_count ? "#" + task.attempt_count : "未尝试";
    metadata.append(el("span", "dispatch-attempt", attempt + (task.retries_used ? " · 重试 " + task.retries_used : "")));
    heading.append(identity, metadata);

    const body = el("div", "dispatch-task-body");
    const fields = el("div", "dispatch-fields");
    fields.append(
      dispatchCopyField("远端 Job ID", task.external_job_id, task.external_job_id_truncated),
      dispatchField("尝试/退出码", el("code", null, attempt + " / " + (task.exit_code ?? "—"))),
      dispatchField("开始时间", el("span", null, absoluteTime(task.started_at))),
      dispatchField("结束时间", el("span", null, absoluteTime(task.finished_at))),
    );
    if (task.state === "running" && Number.isFinite(task.last_log_change_at)) {
      const silence = (end, start) => "距最后日志变化 " + dispatchDuration(end - start);
      if (!run.terminal && run.controller_status === "alive") {
        fields.append(dispatchField("日志静默", dispatchTime(task.last_log_change_at, silence)));
      } else if (run.updated_at) {
        fields.append(dispatchField("日志静默", el("span", null, silence(run.updated_at, task.last_log_change_at))));
      }
    }
    const reason = taskReason(task);
    if (reason || ["anomaly", "cancelled"].includes(group)) {
      fields.append(dispatchField("异常/取消原因", el("span", null, reason || "原因未记录")));
    }
    body.append(fields,
      dispatchCopyField("执行主机输出目录 (out_dir)", task.out_dir, task.out_dir_truncated),
      dispatchCopyField("尝试目录 (attempt_dir)", task.attempt_dir, task.attempt_dir_truncated));
    if (task.last_log_line) body.append(el("pre", "dispatch-log-block", task.last_log_line));
    row.append(heading, body);
    return row;
  }

  function dispatchTaskPanel(run, previous) {
    const root = el("div", "dispatch-section");
    const tasks = run.tasks ?? [];
    const breakdown = dispatchBreakdown(run);
    const filterCounts = { all: run.task_total ?? 0, ...dispatchGroupCounts(run) };

    const rows = tasks.map((task) => {
      const open = previous.openTasks.get(task.id) ?? tasks.length === 1;
      return [taskState(task)[2], dispatchTaskRow(run, task, open)];
    });
    if (!run.tasks_recorded) {
      root.append(el("p", "dispatch-meta", "任务明细未记录（仅保留汇总计数）"));
      if (breakdown.length) root.append(dispatchLegend(breakdown));
      return root;
    }

    const filters = el("div", "dispatch-filters");
    filters.setAttribute("role", "group");
    filters.setAttribute("aria-label", "筛选调度任务");
    const empty = el("p", "dispatch-meta");
    const buttons = dispatchFilters.map(([key, label]) => {
      const button = el("button", "filter-chip", label + " " + filterCounts[key]);
      button.type = "button";
      button.dataset.filter = key;
      button.dataset.dispatchFocus = "filter:" + key;
      button.addEventListener("click", () => applyFilter(key));
      filters.append(button);
      return button;
    });
    function applyFilter(key) {
      filters.dataset.selected = key;
      for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.filter === key));
      let visible = 0;
      for (const [group, row] of rows) {
        row.hidden = key !== "all" && group !== key;
        if (!row.hidden) visible++;
      }
      empty.hidden = visible > 0;
      empty.textContent = filterCounts[key] > 0 ? "当前明细中没有匹配任务" : "没有匹配任务";
    }
    root.append(filters);
    if (run.tasks_truncated) root.append(el("p", "dispatch-meta", "当前显示 " + tasks.length + " / " + run.task_total + " 条任务"));
    root.append(...rows.map(([, row]) => row), empty);
    applyFilter(previous.filter);
    return root;
  }

  function dispatchLegend(breakdown) {
    const legend = el("div", "dispatch-legend");
    for (const { label, tone, count } of breakdown) legend.append(pill(label + " " + count, tone));
    return legend;
  }

  function dispatchHostPanel(run, leases) {
    const root = el("div", "dispatch-section");
    root.append(el("p", "dispatch-meta", "此处为本调度快照记录的资源状态；实时集群余额请看左侧「GPU 算力」面板"));
    const hosts = run.hosts ?? {};
    const counts = run.execution_host_task_counts ?? {};
    const ids = new Set([...Object.keys(hosts), ...Object.keys(counts), ...Object.keys(leases)]);
    for (const id of Array.from(ids).sort()) {
      const host = Object.hasOwn(hosts, id) ? hosts[id] : {};
      const lease = Object.hasOwn(leases, id) ? leases[id] : null;
      const count = Object.hasOwn(counts, id) ? counts[id] : 0;
      const card = el("article", "dispatch-host-card");
      const header = el("div", "dispatch-section-heading");
      header.append(el("h3", null, id));
      if (run.tasks_recorded) header.append(pill(count + " 项任务", "muted"));
      card.append(header);
      const fields = el("div", "dispatch-fields");
      const fraction = (free, total) => (free ?? "—") + " / " + (total ?? "—");
      const metrics = [
        ["后端", host.backend], ["加速器", host.accelerator], ["状态", host.state],
        ["空闲 / 总 GPU", host.free_gpus != null || host.total_gpus != null ? fraction(host.free_gpus, host.total_gpus) : null],
        ["空闲 / 总 Pod", host.free_pods != null || host.total_pods != null
          ? fraction(host.free_pods, host.total_pods) + (host.pod_gpu != null ? " · " + host.pod_gpu + " GPU/Pod" : "") : null],
        ["磁盘剩余", host.disk_free_gb != null ? host.disk_free_gb + " GB" : null],
        ["探测时间", host.probed_at != null ? absoluteTime(host.probed_at) : null],
        ["登记租约", lease ? (lease.gpu_ids?.length ? "GPU " + lease.gpu_ids.join(", ") : "GPU ID 未记录") : null],
      ];
      for (const [label, value] of metrics) {
        if (value != null) fields.append(dispatchField(label, el("span", null, value)));
      }
      if (fields.childElementCount) card.append(fields);
      else card.append(el("p", "dispatch-meta", "资源状态未记录"));
      for (const [kind, tone] of [["warning", "warm"], ["error", "bad"]]) {
        if (!host[kind]) continue;
        const alert = el("p", "dispatch-alert", host[kind]);
        alert.dataset.tone = tone;
        card.append(alert);
      }
      root.append(card);
    }
    if (!ids.size) root.append(el("p", "dispatch-meta", "暂无主机记录"));
    return root;
  }

  function dispatchPathPanel(run) {
    const root = el("div", "dispatch-section");
    root.append(el("h3", null, "异常与取消"));
    const tasks = run.tasks_recorded
      ? (run.tasks ?? []).filter((task) => ["anomaly", "cancelled"].includes(taskState(task)[2]))
      : (run.recent_failures ?? []).map((task) => ({ ...task, state: "failed" }));
    const { anomaly, cancelled } = dispatchGroupCounts(run);
    const total = anomaly + cancelled;
    if (!tasks.length && !total) root.append(el("p", "dispatch-meta", "暂无异常或取消记录"));
    if (total > tasks.length) {
      const omitted = total - tasks.length;
      const reason = run.tasks_recorded && run.tasks_truncated ? "受 64 条任务明细上限影响，" : "";
      root.append(el("p", "dispatch-meta",
        "共 " + total + " 条异常或取消记录，当前显示 " + tasks.length + " 条。" + reason
        + "另有 " + omitted + " 条明细未显示。"));
    }
    if (run.tasks_recorded && run.tasks_truncated) {
      root.append(el("p", "dispatch-meta", "当前显示 " + run.tasks.length + " / " + run.task_total + " 条任务的明细"));
    }
    for (const task of tasks) {
      const item = el("article", "dispatch-host-card");
      const heading = el("div", "dispatch-section-heading");
      const [label, tone] = taskState(task);
      heading.append(el("code", null, task.id), pill(label, tone));
      item.append(heading,
        el("p", "dispatch-meta", (task.host || "未分配主机") + " · 退出码 " + (task.exit_code ?? "—")),
        el("p", null, taskReason(task) || "原因未记录"));
      if (task.last_log_line) item.append(el("pre", "dispatch-log-block", task.last_log_line));
      root.append(item);
    }
    const paths = el("div", "dispatch-section dispatch-run-paths");
    const command = run.run_dir ? "remote_dispatch.sh status --run-dir '" + run.run_dir.replaceAll("'", "'\\''") + "'" : null;
    paths.append(el("h3", null, "调度路径"),
      dispatchCopyField("本地调度目录 (run_dir)", run.run_dir),
      dispatchCopyField("工作区目录 (workspace_root)", run.workspace_root),
      dispatchCopyField("完整 Run ID (run_id)", run.run_id),
      dispatchCopyField("CLI 查看命令", command));
    root.append(paths);
    return root;
  }

  function renderDispatchDetail(run, leases, previous) {
    const header = document.createDocumentFragment();
    const heading = el("div", "detail-heading dispatch-detail-heading");
    const title = el("h2", null, dispatchTitle(run));
    title.title = dispatchTitle(run);
    heading.append(title, pill(...dispatchStatus(run)));
    const clock = el("span", "dispatch-clock");
    clock.append(dispatchRunAge(run));
    heading.append(clock);
    header.append(heading);
    if (!run.terminal && run.controller_status !== "alive") {
      const banner = el("p", "dispatch-banner");
      const lastUpdate = dispatchTime(run.updated_at || null, (now, ts) => now === null
        ? "最后更新时间未记录" : "最后更新于 " + dispatchAge(now - ts));
      const message = run.controller_status === "lost" ? "最后一次快照记录控制器已失联"
        : "最后一次快照未记录控制器状态";
      banner.append(document.createTextNode(message + "（"), lastUpdate,
        document.createTextNode("）。以下为当时状态，需核实远端作业。"));
      header.append(banner);
    }
    const metadata = el("div", "metadata dispatch-metadata");
    const id = el("span", "dispatch-run-id");
    const copyId = copyButton(run.run_id, "复制 Run ID");
    copyId.dataset.dispatchFocus = "copy:run-id";
    id.append(el("code", null, run.run_id), copyId);
    const time = el("span", "dispatch-detail-time");
    if (run.created_at != null) time.append(el("span", null, "创建于 " + absoluteTime(run.created_at)));
    time.append(el("span", null, Number.isFinite(run.updated_at) ? "更新于 " + absoluteTime(run.updated_at)
      : "最后更新时间未记录"));
    const hosts = run.execution_hosts ?? [];
    const hostCount = run.execution_host_count ?? hosts.length;
    const placement = hosts.length
      ? hosts.join(" · ") + (hostCount > hosts.length ? " +" + (hostCount - hosts.length) : "")
      : "未分配主机";
    metadata.append(id, time, el("span", "dispatch-detail-hosts", placement));
    const breakdown = dispatchBreakdown(run);
    header.append(metadata, el("strong", "dispatch-total", dispatchProgress(run, true)),
      dispatchProgressBar(breakdown), dispatchLegend(breakdown));
    return { header, tasks: dispatchTaskPanel(run, previous), hosts: dispatchHostPanel(run, leases),
      paths: dispatchPathPanel(run) };
  }

  return {
    el, icon, pill, dot, terminal, unifiedStatus, statusBadge, setDisplayTitle, runSettings, renderProgress, renderDispatch,
    dispatchKey, dispatchTitle, renderDispatchDetail, updateDispatchTimes,
    renderGpuSummary, formatAge, syncGpuPanel,
    duration, formatBytes, stripShellWrapper, commandPreview, renderEvent, renderNarration,
    buildDiffIndex, matchDiffFile, displayChangePath, hydrateFileDiff,
    copyButton, renderMarkdown, renderPrettyJson, renderRichText, verificationState, renderArtifacts,
  };
})();
