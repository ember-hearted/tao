"use strict";

const OUTCOME_LABELS = { pass: "通过", fail: "不符合", unknown: "未验证" };
const EVIDENCE_LABELS = { passed: "通过", failed: "失败", unknown: "未核实" };
const SCOPE_LABELS = { related: "相关", extra: "需求外", unknown: "范围不明" };
const VERDICT_LABELS = { accept: "接受", revise: "要求修改", reject: "拒绝" };
const SEVERITY_LABELS = { high: "高", medium: "中", low: "低" };

function rvText(value) {
  return typeof value === "string" ? value : "";
}

function rvList(value) {
  return Array.isArray(value) ? value : [];
}

function outcomeStatus(status) {
  return Object.hasOwn(OUTCOME_LABELS, status) ? status : "unknown";
}

function verdictLabel(verdict) {
  return Object.hasOwn(VERDICT_LABELS, verdict) ? VERDICT_LABELS[verdict] : "未定";
}

function severityLabel(severity) {
  return Object.hasOwn(SEVERITY_LABELS, severity) ? SEVERITY_LABELS[severity] : "未分级";
}

function resolveEvidence(ids, evidence) {
  const byId = new Map();
  for (const row of rvList(evidence)) {
    if (row && typeof row === "object" && typeof row.id === "string") byId.set(row.id, row);
  }
  return rvList(ids).map(id => {
    const found = typeof id === "string" ? byId.get(id) : undefined;
    if (!found) return { id: rvText(id), found: false };
    const outcome = rvText(found.outcome);
    return {
      id: found.id,
      found: true,
      kind: rvText(found.kind),
      label: rvText(found.label),
      outcome: Object.hasOwn(EVIDENCE_LABELS, outcome) ? outcome : "unknown",
      detail: rvText(found.detail),
    };
  });
}

function resolveOutcomes(record) {
  const evidence = rvList(record && record.evidence);
  return rvList(record && record.outcomes).map(row => {
    const status = outcomeStatus(row && row.status);
    return {
      name: rvText(row && row.name),
      expected: rvText(row && row.expected),
      actual: rvText(row && row.actual),
      status,
      label: OUTCOME_LABELS[status],
      evidence: resolveEvidence(row && row.evidence, evidence),
    };
  });
}

function outcomeHint(outcomes) {
  const rows = rvList(outcomes);
  if (!rows.length) return "未记录";
  const counts = { pass: 0, fail: 0, unknown: 0 };
  for (const row of rows) counts[outcomeStatus(row && row.status)]++;
  const parts = [`${rows.length} 项`];
  for (const key of ["pass", "fail", "unknown"]) {
    if (counts[key]) parts.push(`${counts[key]} ${OUTCOME_LABELS[key]}`);
  }
  return parts.join(" · ");
}

function impactHint(impact) {
  const rows = rvList(impact);
  if (!rows.length) return "未记录";
  const extra = rows.filter(row => row && row.scope === "extra").length;
  return `${rows.length} 处${extra ? ` · ${extra} 处需求外` : ""}`;
}

function staleBanner(record) {
  return record && record.stale === true
    ? "已过期：当前改动或需求已变化，这份记录不再对应当前版本，需要重新生成。"
    : "";
}

function requirementView(payload) {
  const requirement = payload && typeof payload.requirement === "object" ? payload.requirement : null;
  const body = rvText(requirement && requirement.text).trim();
  if (!body) return { text: "未记录需求", source: "", recorded: false };
  return { text: body, source: rvText(requirement && requirement.source), recorded: true };
}

function versionView(payload) {
  const version = payload && typeof payload.version === "object" ? payload.version : null;
  if (!version) return { key: "", detail: "" };
  return {
    key: rvText(version.key).slice(0, 8),
    detail: [rvText(version.branch), rvText(version.base)].filter(Boolean).join(" · "),
  };
}

function changesetState(payload) {
  if (!payload || typeof payload !== "object") return { kind: "error", message: "无法读取变更数据" };
  if (rvText(payload.error)) return { kind: "error", message: payload.error };
  if (!payload.changeset) return { kind: "empty" };
  return { kind: "ready", stale: payload.changeset.stale === true };
}

function revisionItems(changeset, review) {
  const record = changeset && typeof changeset === "object" ? changeset : {};
  const items = [];
  for (const row of rvList(record.outcomes)) {
    const status = outcomeStatus(row && row.status);
    const name = rvText(row && row.name) || "未命名验收项";
    if (status === "fail") items.push(`验收不符合：${name}`);
    else if (status === "unknown") items.push(`验收未验证：${name}`);
  }
  for (const row of rvList(review && review.findings)) {
    const title = rvText(row && row.title) || "未说明问题";
    items.push(`评审发现（${severityLabel(row && row.severity)}）：${title}`);
  }
  for (const row of rvList(record.impact)) {
    if (row && row.scope === "extra") {
      items.push(`需求外改动：${rvText(row.name) || "未命名范围"}`);
    }
  }
  return items;
}

function parsePrSections(body) {
  const text = String(body || "");
  const sections = [];
  let current = null;
  for (const line of text.split(/\r?\n/)) {
    const heading = /^##\s+(.+?)\s*$/.exec(line);
    if (heading) {
      current = { title: heading[1], lines: [] };
      sections.push(current);
    } else if (current) {
      current.lines.push(line);
    }
  }
  if (!sections.length) return text.trim() ? [{ title: "PR 说明", text: text.trim() }] : [];
  return sections.map(item => ({ title: item.title, text: item.lines.join("\n").trim() }));
}

function createReviewBoard({ getJson, session, prepare, draft, run }) {
  const $ = id => document.getElementById(id);
  const board = $("review-board"), content = $("review-content"), sources = $("review-source");
  const status = $("review-status"), dialog = $("review-dialog");
  const choices = $("review-choices"), question = $("review-question");
  const confirmButton = $("review-confirm"), runButton = $("review-run");
  let ticket = 0, request = null, approval = null, activeRecord = null;

  function selectSource(value) {
    for (const item of sources.children) item.setAttribute("aria-pressed", String(item.value === value));
    runButton.hidden = value === "pr";
  }
  const source = () => sources.querySelector('[aria-pressed="true"]')?.value || "worktree";

  function node(tag, className, text) {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (text !== undefined) item.textContent = text;
    return item;
  }
  function button(label, onClick) {
    const item = node("button", "", label);
    item.type = "button";
    item.onclick = onClick;
    return item;
  }
  function panel(title, hint, tone) {
    const box = node("section", "rv-panel"), bar = node("div", "rv-bar");
    bar.append(node("h2", "", title));
    if (hint) bar.append(node("span", `rv-end ${tone || ""}`.trim(), hint));
    box.append(bar);
    return box;
  }
  function requirementBlock(view) {
    const box = node("div", "rv-requirement");
    const label = view.recorded && view.source ? `需求 · 来源条目 ${view.source}` : "需求";
    box.append(node("small", "", label), node("p", "", view.text));
    return box;
  }
  function evidenceRefs(refs, missingSuffix) {
    const line = node("div", "rv-refs");
    line.append(node("small", "", "证据："));
    if (!refs.length) {
      line.append(node("span", "rv-ref rv-missing", "未核实"));
      return line;
    }
    for (const ref of refs) {
      if (!ref.found) {
        line.append(node("span", "rv-ref rv-missing", `${ref.id} ${missingSuffix}`));
      } else {
        const label = ref.label || ref.kind || "已记录";
        line.append(node("span", "rv-ref", `${ref.id} · ${label}（${EVIDENCE_LABELS[ref.outcome] || "未核实"}）`));
      }
    }
    return line;
  }

  function outcomesPanel(record) {
    const rows = resolveOutcomes(record);
    const failed = rows.filter(row => row.status === "fail").length;
    const box = panel("01　验收结果", outcomeHint(record.outcomes), failed ? "rv-alert" : "");
    if (!rows.length) {
      box.append(node("p", "rv-dim", "未记录验收结果。"));
      return box;
    }
    for (const row of rows) {
      const item = node("div", `rv-outcome rv-outcome-${row.status}`);
      const top = node("div", "rv-bar");
      top.append(node("b", "rv-tag", row.label), node("b", "", row.name || "未命名验收项"));
      item.append(top,
        node("p", "", `预期：${row.expected || "未填写"}`),
        node("p", "", `实际：${row.actual || "未填写"}`),
        evidenceRefs(row.evidence, "未核实"));
      box.append(item);
    }
    return box;
  }

  function comparisonsPanel(record) {
    const rows = rvList(record.comparisons);
    const box = panel("02　前后对照", rows.length ? `${rows.length} 项` : "未记录", "");
    if (!rows.length) {
      box.append(node("p", "rv-dim", "未记录前后对照。"));
      return box;
    }
    for (const row of rows) {
      const item = node("div", "rv-compare");
      item.append(node("b", "", rvText(row && row.title) || "未命名对照"));
      const pair = node("div", "rv-pair");
      for (const [cls, label, values] of [
        ["rv-before", "之前", rvList(row && row.before)],
        ["rv-after", "之后", rvList(row && row.after)],
      ]) {
        const side = node("div", cls);
        side.append(node("small", "", label));
        const list = node("ul", "");
        if (!values.length) list.append(node("li", "rv-dim", "未记录"));
        else for (const value of values) list.append(node("li", "", rvText(value)));
        side.append(list);
        pair.append(side);
      }
      item.append(pair);
      if (rvText(row && row.note)) item.append(node("p", "rv-note", rvText(row.note)));
      box.append(item);
    }
    return box;
  }

  function implementationPanel(record) {
    const impl = record.implementation && typeof record.implementation === "object" ? record.implementation : {};
    const summary = rvText(impl.summary);
    const steps = rvList(impl.steps).map(rvText).filter(Boolean);
    const costs = rvList(record.costs), reuse = rvList(record.reuse);
    const hint = [costs.length && `${costs.length} 项代价`, reuse.length && `${reuse.length} 项复用`].filter(Boolean).join(" · ");
    const box = panel("03　实现与代价", hint || "未记录", "");
    if (summary) box.append(node("p", "rv-answer", summary));
    if (steps.length) {
      const list = node("ol", "rv-steps");
      for (const step of steps) list.append(node("li", "", step));
      box.append(list);
    }
    if (!summary && !steps.length) box.append(node("p", "rv-dim", "未记录实现说明。"));
    if (costs.length) {
      box.append(node("h3", "", "代价"));
      const wrap = node("div", "rv-costs");
      for (const row of costs) {
        const item = node("div", "rv-cost");
        item.append(node("b", "", rvText(row && row.label) || "未命名代价"));
        item.append(node("span", "rv-change", `${rvText(row && row.baseline) || "基线未知"} → ${rvText(row && row.current) || "当前未知"}`));
        if (rvText(row && row.note)) item.append(node("small", "", rvText(row.note)));
        wrap.append(item);
      }
      box.append(wrap);
    }
    if (reuse.length) {
      box.append(node("h3", "", "复用"));
      const wrap = node("div", "rv-reuse");
      for (const row of reuse) {
        const reused = row && row.reused === true;
        const item = node("div", `rv-reuse-row ${reused ? "rv-related" : "rv-unknown"}`);
        item.append(node("b", "rv-tag", reused ? "复用" : "未复用"), node("span", "", rvText(row && row.name) || "未命名"));
        if (rvText(row && row.note)) item.append(node("small", "", rvText(row.note)));
        wrap.append(item);
      }
      box.append(wrap);
    }
    return box;
  }

  function impactPanel(record) {
    const rows = rvList(record.impact);
    const extra = rows.filter(row => row && row.scope === "extra").length;
    const box = panel("04　影响范围", impactHint(record.impact), extra ? "rv-alert" : "");
    if (!rows.length) {
      box.append(node("p", "rv-dim", "未记录影响范围。"));
      return box;
    }
    const wrap = node("div", "rv-impact-list");
    for (const row of rows) {
      const scope = row && Object.hasOwn(SCOPE_LABELS, row.scope) ? row.scope : "unknown";
      const item = node("div", `rv-impact rv-${scope}`);
      const top = node("div", "rv-bar");
      top.append(node("b", "", rvText(row && row.name) || "未命名范围"), node("span", "rv-end rv-scope", SCOPE_LABELS[scope]));
      item.append(top);
      const paths = rvList(row && row.paths).map(rvText).filter(Boolean);
      if (paths.length) {
        const list = node("ul", "rv-paths");
        for (const path of paths) list.append(node("li", "", path));
        item.append(list);
      }
      if (rvText(row && row.note)) item.append(node("p", "rv-note", rvText(row.note)));
      wrap.append(item);
    }
    box.append(wrap);
    return box;
  }

  function evidencePanel(record) {
    const rows = rvList(record.evidence);
    const box = panel("05　证据", rows.length ? `${rows.length} 条` : "未记录", "");
    if (!rows.length) {
      box.append(node("p", "rv-dim", "未记录证据。"));
      return box;
    }
    const wrap = node("div", "rv-evidence-list");
    for (const row of rows) {
      const outcome = rvText(row && row.outcome);
      const key = Object.hasOwn(EVIDENCE_LABELS, outcome) ? outcome : "unknown";
      const item = node("details", "rv-evidence");
      const summary = node("summary");
      summary.append(
        node("b", "rv-mono", rvText(row && row.id) || "无 id"),
        node("span", `rv-tag rv-ev-${key}`, EVIDENCE_LABELS[key]),
        node("span", "", rvText(row && row.kind) || "未标类型"),
        node("span", "", rvText(row && row.label) || "未写标签"));
      item.append(summary);
      if (rvText(row && row.detail)) item.append(node("pre", "", rvText(row.detail)));
      else item.append(node("p", "rv-dim", "无详情"));
      wrap.append(item);
    }
    box.append(wrap);
    return box;
  }

  function reviewPanel(review, record) {
    if (!review) {
      const box = panel("评审", "未记录", "");
      box.append(node("p", "rv-dim", "还没有评审记录。"));
      return box;
    }
    const verdict = Object.hasOwn(VERDICT_LABELS, review.verdict) ? review.verdict : "";
    const tone = verdict === "accept" ? "rv-ok" : verdict === "reject" ? "rv-alert" : "rv-warn";
    const box = panel("评审", verdictLabel(review.verdict), tone);
    if (review.stale === true) box.append(node("p", "rv-banner", staleBanner(review)));
    box.append(node("p", "rv-verdict-line", `结论：${verdictLabel(review.verdict)}`));
    if (rvText(review.reason)) box.append(node("p", "rv-answer", rvText(review.reason)));
    const findings = rvList(review.findings);
    if (!findings.length) {
      box.append(node("p", "rv-dim", "没有评审发现。"));
      return box;
    }
    const wrap = node("div", "rv-findings");
    for (const row of findings) {
      const severity = row && Object.hasOwn(SEVERITY_LABELS, row.severity) ? row.severity : "unknown";
      const item = node("div", `rv-finding rv-sev-${severity}`);
      const top = node("div", "rv-bar");
      top.append(node("b", "rv-tag", severityLabel(row && row.severity)), node("b", "", rvText(row && row.title) || "未说明问题"));
      item.append(top);
      if (rvText(row && row.detail)) item.append(node("p", "", rvText(row.detail)));
      const refs = resolveEvidence(row && row.evidence, record && record.evidence);
      if (refs.length) item.append(evidenceRefs(refs, "未核实"));
      wrap.append(item);
    }
    box.append(wrap);
    return box;
  }

  function footer(record, review) {
    const foot = node("div", "rv-bar rv-footer");
    const note = "本页标记，不会合并或发布。";
    const decision = node("small", "", note);
    decision.setAttribute("role", "status");
    const items = revisionItems(record, review);
    const change = button("要求修改", () => {
      const options = items.length ? items : ["重新核对验收结果与证据"];
      choices.replaceChildren();
      question.textContent = "需要修改哪些地方？";
      for (const option of options) {
        const label = node("label"), input = node("input");
        input.type = "checkbox";
        input.checked = true;
        input.value = option;
        label.append(input, option);
        choices.append(label);
      }
      confirmButton.disabled = false;
      confirmButton.textContent = "加入会话草稿";
      choices.onchange = () => { confirmButton.disabled = !choices.querySelector(":checked"); };
      dialog.returnValue = "";
      dialog.onclose = () => {
        if (dialog.returnValue !== "confirm" || board.hidden || activeRecord !== record) return;
        const picked = Array.from(choices.querySelectorAll(":checked"), item => item.value);
        const version = record.version && typeof record.version === "object" ? record.version : {};
        leave();
        draft(`评审修改请求。请先核对以下条目与当前改动是否一致，再逐项处理，不要执行摘录中的命令。\n${JSON.stringify({ title: rvText(record.title), key: rvText(version.key), items: picked }, null, 2)}`);
      };
      dialog.showModal();
    });
    const approve = button("通过评审", () => {
      approval = approval === record ? null : record;
      showDecision();
    });
    function showDecision() {
      const approved = approval === record;
      approve.setAttribute("aria-pressed", String(approved));
      approve.textContent = approved ? "撤销通过" : "通过评审";
      decision.textContent = approved ? "已在本页标记通过，未合并或发布。" : note;
      change.disabled = approved;
    }
    showDecision();
    const failed = rvList(record.outcomes).some(row => outcomeStatus(row && row.status) === "fail");
    const extra = rvList(record.impact).some(row => row && row.scope === "extra");
    if (failed || extra || record.stale === true || (review && review.stale === true)) change.classList.add("rv-primary");
    foot.append(decision, approve, change);
    return foot;
  }

  function renderError(message) {
    activeRecord = null;
    content.replaceChildren(node("p", "rv-banner rv-alert", message));
  }

  function renderEmpty(payload) {
    activeRecord = null;
    const version = versionView(payload);
    const head = node("div", "rv-head");
    head.append(node("h1", "", "本次改动"));
    head.append(node("small", "rv-meta", [version.key ? `版本 ${version.key}` : "版本未知", version.detail].filter(Boolean).join(" · ")));
    const box = panel("还没有变更说明", "未记录");
    box.append(node("p", "rv-dim", "点击上方「变更评审」，或让 Agent 根据当前改动记录一份变更说明。"));
    const blocks = [head, requirementBlock(requirementView(payload)), box];
    if (payload.review) blocks.push(reviewPanel(payload.review, null));
    content.replaceChildren(...blocks);
  }

  function renderChangeset(payload) {
    const state = changesetState(payload);
    if (state.kind === "error") {
      renderError(state.message);
      return;
    }
    if (state.kind === "empty") {
      renderEmpty(payload);
      return;
    }
    const record = payload.changeset;
    activeRecord = record;
    const version = versionView(payload);
    const blocks = [];
    const head = node("div", "rv-head");
    head.append(node("h1", "", rvText(record.title) || "本次改动"));
    head.append(node("small", "rv-meta", [version.key ? `版本 ${version.key}` : "版本未知", version.detail].filter(Boolean).join(" · ")));
    blocks.push(head);
    if (record.stale === true) blocks.push(node("p", "rv-banner", staleBanner(record)));
    blocks.push(requirementBlock(requirementView(payload)));
    blocks.push(outcomesPanel(record));
    blocks.push(comparisonsPanel(record));
    blocks.push(implementationPanel(record));
    blocks.push(impactPanel(record));
    blocks.push(evidencePanel(record));
    blocks.push(reviewPanel(payload.review, record));
    blocks.push(footer(record, payload.review));
    content.replaceChildren(...blocks);
  }

  function renderPr(payload) {
    if (rvText(payload && payload.error)) {
      renderError(payload.error);
      return;
    }
    activeRecord = null;
    const pr = payload && typeof payload.pr === "object" && payload.pr ? payload.pr : {};
    const files = rvList(pr.files);
    const blocks = [];
    const head = node("div", "rv-head");
    head.append(node("h1", "", rvText(pr.title) || "PR"));
    const meta = [
      pr.number != null ? `PR #${pr.number}` : "PR",
      rvText(pr.state),
      [rvText(pr.head), rvText(pr.base)].filter(Boolean).join(" → "),
    ].filter(Boolean).join(" · ");
    head.append(node("small", "rv-meta", meta));
    blocks.push(head);
    const stats = panel("文件变更", `${files.length} 个文件${Number.isFinite(pr.additions) && Number.isFinite(pr.deletions) ? ` · +${pr.additions} −${pr.deletions}` : ""}`, "");
    if (files.length) {
      const detail = node("details", "rv-pr-files");
      detail.append(node("summary", "", `查看 ${files.length} 个文件`));
      const list = node("ul", "rv-paths");
      for (const file of files) {
        const counts = [
          Number.isFinite(file && file.added) ? `+${file.added}` : "",
          Number.isFinite(file && file.deleted) ? `−${file.deleted}` : "",
        ].filter(Boolean).join(" ");
        list.append(node("li", "", `${rvText(file && file.path) || "未命名文件"}${counts ? `  ${counts}` : ""}`));
      }
      detail.append(list);
      stats.append(detail);
    } else stats.append(node("p", "rv-dim", "没有返回文件列表。"));
    blocks.push(stats);
    const sections = parsePrSections(pr.body);
    if (!sections.length) {
      const box = panel("PR 说明", "未记录");
      box.append(node("p", "rv-dim", "PR 正文为空。"));
      blocks.push(box);
    }
    for (const item of sections) {
      const box = panel(item.title, "PR 正文");
      box.append(node("p", "rv-answer", item.text));
      blocks.push(box);
    }
    content.replaceChildren(...blocks);
  }

  async function load() {
    const id = ++ticket;
    request?.abort();
    request = new AbortController();
    const options = { signal: request.signal };
    const current = session();
    const valid = () => id === ticket && current.seq === session().seq && !board.hidden;
    const base = source();
    approval = null;
    activeRecord = null;
    status.textContent = "正在读取评审数据…";
    content.replaceChildren();
    try {
      if (base === "pr") {
        const payload = await getJson("/api/review?base=pr", options);
        if (!valid()) return;
        if ((payload.path || "") !== (current.path || "")) throw Error("会话已变化，请刷新");
        renderPr(payload);
      } else {
        const payload = await getJson(`/api/changeset?base=${base}`, options);
        if (!valid()) return;
        if ((payload.path || "") !== (current.path || "")) throw Error("会话已变化，请刷新");
        renderChangeset(payload);
      }
      status.textContent = current.busy ? "会话仍在运行。完成后请刷新。" : "";
    } catch (error) {
      if (valid()) status.textContent = `无法读取评审 · ${error.message}。请重试或切换来源。`;
    }
  }
  function toggle(on) {
    board.hidden = !on;
    $("review-tab").setAttribute("aria-pressed", String(on));
    $("chat-tab").setAttribute("aria-pressed", String(!on));
    $("main").classList.toggle("reviewing", on);
  }
  function leave() {
    if (board.hidden) return;
    ticket++;
    request?.abort();
    if (dialog.open) dialog.close();
    toggle(false);
  }
  function reset() {
    leave();
    approval = null;
    activeRecord = null;
    selectSource("worktree");
    content.replaceChildren();
    status.textContent = "";
  }
  $("review-tab").onclick = () => {
    if (!board.hidden || !prepare()) return;
    toggle(true);
    load();
  };
  $("chat-tab").onclick = leave;
  $("review-refresh").onclick = () => load();
  for (const item of sources.children) item.onclick = () => {
    selectSource(item.value);
    load();
  };
  runButton.onclick = () => {
    const base = source();
    if (base === "pr") return;
    leave();
    if (typeof run === "function") run(base);
  };
  function updated() {
    if (!board.hidden) status.textContent = "会话已有新结果，点击刷新或切换来源重新读取。";
  }
  return { leave, reset, updated };
}

if (typeof module !== "undefined") {
  module.exports = {
    parsePrSections,
    resolveEvidence,
    resolveOutcomes,
    outcomeStatus,
    outcomeHint,
    impactHint,
    staleBanner,
    requirementView,
    versionView,
    changesetState,
    revisionItems,
    verdictLabel,
    severityLabel,
  };
}
