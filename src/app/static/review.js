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

function rvCostValues(row) {
  const parse = value => /^(\d+(?:\.\d+)?)\s*([a-zA-Z%\u4e00-\u9fff]*)$/.exec(rvText(value).trim());
  const a = parse(row?.baseline), b = parse(row?.current);
  if (!a || !b || a[2] !== b[2]) return null;
  const values = [Number(a[1]), Number(b[1])];
  return values.every(Number.isFinite) ? values : null;
}

function rvDirectories(files) {
  const groups = new Map();
  for (const file of files) {
    const path = rvText(file?.path);
    const dir = path.slice(0, path.lastIndexOf('/') + 1) || './';
    if (!groups.has(dir)) groups.set(dir, { dir, files: [], added: 0, deleted: 0, missing: 0 });
    const group = groups.get(dir);
    group.files.push(file);
    if (!Number.isFinite(file?.added) || !Number.isFinite(file?.deleted)) group.missing++;
    if (Number.isFinite(file?.added)) group.added += file.added;
    if (Number.isFinite(file?.deleted)) group.deleted += file.deleted;
  }
  return [...groups.values()].sort((a, b) => (b.added + b.deleted) - (a.added + a.deleted));
}

function rvProjectTree(groups) {
  function directory(name) {
    return { name, children: new Map(), files: [], count: 0, added: 0, deleted: 0, missing: 0 };
  }
  const root = directory("./");
  for (const group of groups) {
    let parent = root;
    const parts = group.dir === "./" ? [] : group.dir.slice(0, -1).split("/");
    for (const name of parts) {
      if (!parent.children.has(name)) parent.children.set(name, directory(name + "/"));
      parent = parent.children.get(name);
      parent.count += group.files.length;
      parent.added += group.added;
      parent.deleted += group.deleted;
      parent.missing += group.missing;
    }
    parent.files = group.files;
  }
  return root;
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
  const source = () => sources.querySelector('[aria-pressed="true"]')?.value || "workbench";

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
  function fold(label, ...children) {
    const details = node("details", "rv-fold");
    details.append(node("summary", "", label), ...children);
    return details;
  }
  function requirementBlock(view) {
    const box = fold("需求", node("p", "rv-answer", view.text));
    if (view.source) box.append(node("small", "", `来源条目 ${view.source}`));
    return box;
  }
  function segments(parts, total) {
    const track = node("div", "rv-track");
    track.setAttribute("aria-hidden", "true");
    for (const [kind, value] of parts) {
      if (!(value > 0 && total > 0)) continue;
      const segment = node("i", `rv-fill-${kind}`);
      segment.style.width = `${value / total * 100}%`;
      track.append(segment);
    }
    return track;
  }
  function switcher(label, rows, renderLabel, renderBody, initial = 0) {
    const wrap = node("div", "rv-switcher"), nav = node("div", "rv-switches");
    nav.setAttribute("role", "group");
    nav.setAttribute("aria-label", label);
    const body = node("div", "rv-selection");
    body.setAttribute("aria-live", "polite");
    function select(index) {
      for (const [i, btn] of buttons.entries()) btn.setAttribute("aria-pressed", String(i === index));
      body.replaceChildren(renderBody(rows[index]));
    }
    const buttons = rows.map((row, index) => {
      const btn = button("", () => select(index));
      btn.append(renderLabel(row));
      return btn;
    });
    nav.append(...buttons);
    wrap.append(nav, body);
    select(Math.max(0, initial));
    return wrap;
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
        const label = ref.label || ref.kind || ref.id;
        const details = fold(`${EVIDENCE_LABELS[ref.outcome]} · ${label}`,
          node("small", "rv-mono", ref.id), node("pre", "", ref.detail || "无详情"));
        details.classList.add(`rv-ev-${ref.outcome}`);
        line.append(details);
      }
    }
    return line;
  }

  function outcomesPanel(record) {
    const rows = resolveOutcomes(record);
    const failed = rows.filter(row => row.status === "fail").length;
    const box = panel("验收结果", failed ? "优先检查不符合项" : "选择一项查看证据", failed ? "rv-alert" : "");
    if (!rows.length) {
      box.append(node("p", "rv-dim", "未记录验收结果。"));
      return box;
    }
    box.append(segments(rows.map(row => [row.status, 1]), rows.length));
    const priority = failed ? "fail" : "unknown";
    const checks = switcher("验收项", rows, row => {
      const title = node("span", `rv-check rv-outcome-${row.status}`);
      title.append(node("span", "rv-tag", row.label), row.name || "未命名验收项");
      return title;
    }, row => {
      const item = node("div"), pair = node("div", "rv-check-pair");
      for (const [label, text] of [["预期", row.expected], ["实际", row.actual]]) {
        const side = node("div");
        side.append(node("small", "", label), node("p", "", text || "未填写"));
        pair.append(side);
      }
      item.append(pair, evidenceRefs(row.evidence, "未核实"));
      return item;
    }, rows.findIndex(row => row.status === priority));
    checks.classList.add("rv-checks");
    box.append(checks);
    return box;
  }

  function comparisonsPanel(record) {
    const rows = rvList(record.comparisons);
    const box = panel("前后对照", `${rows.length} 项`);
    const title = row => rvText(row?.title) || "未命名对照";
    function compare(row) {
      const item = node("div", "rv-compare");
      if (rows.length === 1) item.append(node("b", "", title(row)));
      const pair = node("div", "rv-pair");
      for (const [cls, label, values] of [
        ["rv-before", "之前", rvList(row && row.before)],
        ["rv-after", "之后", rvList(row && row.after)],
      ]) {
        const side = node("div", cls);
        side.append(node("small", "", label));
        const list = node("ol", "rv-flow");
        if (!values.length) list.append(node("li", "rv-dim", "未记录"));
        else for (const value of values) list.append(node("li", "", rvText(value)));
        side.append(list);
        pair.append(side);
      }
      item.append(pair);
      if (rvText(row && row.note)) item.append(node("p", "rv-note", rvText(row.note)));
      return item;
    }
    box.append(rows.length === 1 ? compare(rows[0]) : switcher("对照项", rows, title, compare));
    return box;
  }

  function implementationPanel(record) {
    const impl = record.implementation && typeof record.implementation === "object" ? record.implementation : {};
    const summary = rvText(impl.summary);
    const steps = rvList(impl.steps).map(rvText).filter(Boolean);
    const costs = rvList(record.costs), reuse = rvList(record.reuse);
    const hint = [costs.length && `${costs.length} 项代价`, reuse.length && `${reuse.length} 项复用`].filter(Boolean).join(" · ");
    const box = panel("实现与代价", hint, "");
    const description = node("div");
    if (summary) description.append(node("p", "rv-answer", summary));
    if (steps.length) {
      const list = node("ol", "rv-steps");
      for (const step of steps) list.append(node("li", "", step));
      description.append(list);
    }
    if (costs.length) {
      const wrap = node("div", "rv-costs");
      for (const row of costs) {
        const item = node("div", "rv-cost");
        item.append(node("b", "", rvText(row && row.label) || "未命名代价"));
        const values = rvCostValues(row);
        if (values) {
          for (const [i, label] of ["基线", "当前"].entries()) {
            const bar = node("div", "rv-metric");
            bar.append(node("small", "", label), segments([[i ? "current" : "unknown", values[i]]], Math.max(...values)),
              node("span", "rv-mono", i ? row.current : row.baseline));
            item.append(bar);
          }
        } else {
          item.append(node("span", "rv-change", `${rvText(row?.baseline) || "基线未知"} → ${rvText(row?.current) || "当前未知"}`));
        }
        if (rvText(row && row.note)) item.append(node("small", "", rvText(row.note)));
        wrap.append(item);
      }
      box.append(wrap);
    }
    if (reuse.length) {
      const wrap = node("div", "rv-reuse");
      for (const row of reuse) {
        const reused = row && row.reused === true;
        const item = node("div", `rv-reuse-row ${reused ? "rv-related" : "rv-unknown"}`);
        item.append(node("b", "rv-tag", reused ? "复用" : "未复用"), node("span", "", rvText(row && row.name) || "未命名"));
        if (rvText(row && row.note)) item.append(node("small", "", rvText(row.note)));
        wrap.append(item);
      }
      box.append(fold(`复用情况 · ${reuse.length} 项`, wrap));
    }
    if (summary || steps.length) box.append(fold("实现说明", description));
    if (!summary && !steps.length && !costs.length && !reuse.length) box.append(node("p", "rv-dim", "未记录实现说明。"));
    return box;
  }

  function impactPanel(record) {
    const rows = rvList(record.impact);
    const extra = rows.filter(row => row && row.scope === "extra").length;
    const box = panel("影响范围", impactHint(record.impact), extra ? "rv-alert" : "");
    if (!rows.length) {
      box.append(node("p", "rv-dim", "未记录影响范围。"));
      return box;
    }
    const wrap = node("div", "rv-impact-list");
    const pathsByArea = rows.map(row => rvList(row?.paths).map(rvText).filter(Boolean));
    const maxPaths = Math.max(...pathsByArea.map(paths => paths.length));
    for (const [i, row] of rows.entries()) {
      const scope = row && Object.hasOwn(SCOPE_LABELS, row.scope) ? row.scope : "unknown";
      const paths = pathsByArea[i];
      const item = node(paths.length ? "details" : "div", `rv-impact rv-${scope}`);
      const top = node(paths.length ? "summary" : "div");
      top.append(node("b", "", rvText(row?.name) || "未命名范围"),
        node("span", "rv-scope", ` · ${SCOPE_LABELS[scope]}`));
      if (paths.length) top.append(node("small", "", ` · ${paths.length} 个文件`),
        segments([[scope, paths.length]], maxPaths));
      item.append(top);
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
    const box = node("div");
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
    const box = node("div", "rv-findings");
    if (review.stale === true) box.append(node("p", "rv-banner", staleBanner(review)));
    const reason = rvText(review.reason);
    const label = `评审意见 · ${verdictLabel(review.verdict)}`;
    if (reason) box.append(fold(label, node("p", "rv-answer", reason)));
    else if (!record) box.append(node("p", "rv-note", label));
    const findings = rvList(review.findings);
    for (const row of findings) {
      const severity = row && Object.hasOwn(SEVERITY_LABELS, row.severity) ? row.severity : "unknown";
      const refs = resolveEvidence(row?.evidence, record?.evidence);
      const expandable = rvText(row?.detail) || refs.length;
      const item = node(expandable ? "details" : "div", `rv-finding rv-sev-${severity}`);
      const top = node(expandable ? "summary" : "div");
      top.append(node("b", "rv-tag", severityLabel(row?.severity)), " ", node("b", "", rvText(row?.title) || "未说明问题"));
      item.append(top);
      if (rvText(row?.detail)) item.append(node("p", "", row.detail));
      if (refs.length) item.append(evidenceRefs(refs, "未核实"));
      box.append(item);
    }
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

  function renderEmpty(payload, scope) {
    activeRecord = null;
    const version = versionView(payload);
    const head = node("div", "rv-head");
    head.append(node("h1", "", "本次改动"));
    head.append(node("small", "rv-meta", [version.key ? `版本 ${version.key}` : "版本未知", version.detail].filter(Boolean).join(" · ")));
    const box = panel("还没有变更说明", "未记录");
    box.append(node("p", "rv-dim", "点击上方「变更评审」，或让 Agent 根据当前改动记录一份变更说明。"));
    const blocks = [head, requirementBlock(requirementView(payload)), projectPanel(scope), box];
    if (payload.review) blocks.push(reviewPanel(payload.review, null));
    content.replaceChildren(...blocks);
  }

  function renderChangeset(payload, scope) {
    const state = changesetState(payload);
    if (state.kind === "error") {
      renderError(state.message);
      return;
    }
    if (state.kind === "empty") {
      renderEmpty(payload, scope);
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
    const review = payload.review;
    const verdict = review ? verdictLabel(review.verdict) : "暂无评审结论";
    const summary = node("div", "rv-bar rv-summary");
    const attention = revisionItems(record, review).length || review?.stale || record.stale || ["revise", "reject"].includes(review?.verdict);
    if (attention) summary.classList.add("rv-attention");
    else if (review?.verdict === "accept") summary.classList.add("rv-clean");
    summary.append(node("strong", "", review?.stale ? "评审已过期" : verdict),
      node("span", "", `验收 ${outcomeHint(record.outcomes)}`), node("span", "", `范围 ${impactHint(record.impact)}`));
    if (review) summary.append(node("span", "", `${rvList(review.findings).length} 项发现`));
    blocks.push(summary);
    if (review) blocks.push(reviewPanel(review, record));
    blocks.push(requirementBlock(requirementView(payload)));
    const grid = node("div", "rv-columns"), left = node("div", "rv-stack"), right = node("div", "rv-stack");
    left.append(outcomesPanel(record));
    if (rvList(record.comparisons).length) right.append(comparisonsPanel(record));
    right.append(projectPanel(scope));
    left.append(impactPanel(record), implementationPanel(record));
    grid.append(left, right);
    blocks.push(grid, fold(`全部证据 · ${rvList(record.evidence).length} 条`, evidencePanel(record)), footer(record, review));
    content.replaceChildren(...blocks);
  }

  function changeCounts(target, row) {
    if (row.untracked) {
      target.append(node("small", "", "未跟踪"));
      return;
    }
    if (row.missing) {
      target.append(node("small", "", `${row.missing} 个统计不全`));
      if (row.missing === row.count) return;
    }
    target.append(node("span", "rv-ok", Number.isFinite(row.added) ? `+${row.added}` : "+?"),
      node("span", "rv-alert", Number.isFinite(row.deleted) ? `−${row.deleted}` : "−?"));
  }

  function projectTree(groups) {
    const root = rvProjectTree(groups);
    const wrap = node("div", "rv-tree");
    const branches = [];
    const total = groups.reduce((n, group) => n + group.files.length, 0);
    function list(parent, depth) {
      const items = node("ul");
      const dirs = [...parent.children.values()].sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));
      for (const dir of dirs) {
        const item = node("li"), branch = node("details"), title = node("summary", "rv-tree-row");
        branch.open = depth < 2 && dir.children.size > 0;
        branches.push(branch);
        title.append(node("b", "rv-mono", dir.name), segments([["unknown", dir.count]], total),
          node("small", "", `${dir.count} 个文件`));
        changeCounts(title, dir);
        branch.append(title, list(dir, depth + 1));
        item.append(branch);
        items.append(item);
      }
      let leaves = items;
      if (dirs.length && parent.files.length && depth > 0) {
        const item = node("li"), branch = node("details");
        leaves = node("ul");
        branch.append(node("summary", "rv-tree-row", `本层 ${parent.files.length} 个文件`), leaves);
        branches.push(branch);
        item.append(branch);
        items.append(item);
      }
      for (const file of parent.files) {
        const item = node("li"), row = node("div", "rv-tree-row");
        const path = rvText(file?.path);
        row.append(node("span", "rv-mono", path.slice(path.lastIndexOf('/') + 1) || "未命名文件"));
        changeCounts(row, file || {});
        item.append(row);
        leaves.append(item);
      }
      return items;
    }
    const tree = list(root, 0);
    if (branches.length) {
      const actions = node("div", "rv-bar rv-tree-actions");
      actions.append(node("small", "", "文件占比 · 含子目录"));
      for (const [label, open] of [["展开全部", true], ["收起全部", false]]) {
        actions.append(button(label, () => { for (const branch of branches) branch.open = open; }));
      }
      wrap.append(actions);
    }
    wrap.append(tree);
    return wrap;
  }

  function directoryRanking(groups) {
    const wrap = node("div");
    wrap.append(node("small", "", "按增删行数排序 · 不含子目录"));
    const max = groups[0].added + groups[0].deleted;
    for (const group of groups) {
      const { dir, files, added, deleted } = group;
      const detail = node("details", "rv-dir"), title = node("summary");
      title.append(node("b", "rv-mono", dir), ` · ${files.length} 文件 `);
      changeCounts(title, { ...group, count: files.length });
      title.append(segments([["pass", added], ["fail", deleted]], max));
      const list = node("ul", "rv-paths");
      for (const file of files) {
        const item = node("li");
        item.append(node("span", "", rvText(file?.path) || "未命名文件"));
        changeCounts(item, file || {});
        list.append(item);
      }
      detail.append(title, list);
      wrap.append(detail);
    }
    return wrap;
  }

  function projectPanel(scope, groups = rvDirectories(rvList(scope?.files))) {
    const files = rvList(scope?.files);
    const box = panel("项目结构", files.length ? `${files.length} 个变更文件` : "");
    if (!files.length) {
      box.append(node("p", "rv-dim", rvText(scope?.error) || "没有返回文件变更。"));
      return box;
    }
    if (scope.truncated) box.append(node("p", "rv-alert", `仅显示前 ${files.length} 个文件，统计不含其余文件。`));
    const tree = projectTree(groups);
    let ranking;
    const views = switcher("文件变更视图", ["目录树", "增删排行"], label => label,
      label => label === "目录树" ? tree : (ranking ??= directoryRanking(groups)));
    views.classList.add("rv-project-views");
    box.append(views);
    return box;
  }

  function prQuestionContext(pr) {
    const sections = parsePrSections(pr.body);
    const changes = sections.find(row => row.title === "What changed");
    const why = sections.find(row => row.title === "Why");
    return { sections, changes, why };
  }

  function isQuestionExample(pr) {
    const { changes, why } = prQuestionContext(pr);
    return Boolean(changes && /\bask_user\b/i.test(changes.text) && /\brecommended\b/i.test(changes.text) &&
      /(?:新增|支持|提供|增加)[^。\n]*(?:自定义输入|自定义回答)/.test(changes.text) &&
      /只能[^。\n]*(?:选择|选项)/.test(why?.text || ""));
  }

  function renderQuestionWorkbench(pr, groups) {
    const files = rvList(pr.files);
    const header = node("div", "rv-bar rv-workbench-head");
    const title = node("div");
    title.append(node("h1", "", "有了备选项，也能自己回答"),
      node("small", "rv-meta", "试试推荐项，再输入列表外的答案。切换版本，对比同一个问题。"));
    header.append(title);
    const versions = ["改前", pr.number != null ? `PR #${pr.number}` : "改后"];
    const versionGroup = node("div", "rv-versions");
    versionGroup.setAttribute("role", "group");
    versionGroup.setAttribute("aria-label", "比较版本");
    header.append(versionGroup);
    const banner = node("div", "rv-bar rv-workbench-banner");
    banner.setAttribute("role", "status");
    const bannerTitle = node("strong"), bannerDetail = node("span");
    banner.append(bannerTitle, bannerDetail);
    const grid = node("div", "rv-columns rv-workbench");
    const questionPanel = panel("试答问题", "本地模拟 · 不会发送");
    const right = node("div", "rv-stack");
    const flowPanel = panel("回答怎么走？");
    const flowHint = node("span", "rv-end");
    flowPanel.firstChild.append(flowHint);
    const flowSteps = node("div", "rv-route");
    const flowAnswer = node("div", "rv-sample-answer");
    flowAnswer.setAttribute("role", "status");
    flowPanel.append(flowSteps, flowAnswer);
    const impactPanel = panel("实际影响");
    const impactScope = node("span", "rv-end");
    impactPanel.firstChild.append(impactScope);
    const impactCards = node("div", "rv-impact-cards");
    const impactLine = node("p", "rv-note");
    impactPanel.append(impactCards, impactLine);
    right.append(flowPanel, impactPanel);
    const custom = "其他（自定义输入）";
    const states = versions.map(() => ({ choice: "", text: "", submitted: false }));
    let current = 1;
    let shown = -1;
    let choiceButtons = [];
    const body = node("div", "rv-question");
    const choicesBox = node("div", "rv-question-options");
    const input = node("input");
    input.setAttribute("aria-label", "模拟自定义回答");
    input.placeholder = "例如：纯文本 TXT";
    const actions = node("div", "rv-bar");
    const reset = button("重新试答", () => {
      const state = states[current];
      state.choice = state.text = input.value = "";
      state.submitted = false;
      sync();
    });
    const skip = button("跳过", () => {
      const state = states[current];
      state.choice = "";
      state.submitted = true;
      sync();
    });
    const submit = button("模拟提交", () => {
      const state = states[current];
      if (!stateValue(state).trim()) return;
      state.submitted = true;
      sync();
    });
    submit.className = "rv-primary rv-end";
    actions.append(reset, skip, submit);
    input.oninput = () => {
      const state = states[current];
      state.text = input.value;
      state.submitted = false;
      sync();
    };
    input.onkeydown = event => {
      if (event.key === "Enter" && !event.isComposing) submit.click();
    };
    body.append(node("b", "", "周报要导出成哪种格式？"), choicesBox, input, actions);
    questionPanel.append(body);
    const versionButtons = versions.map((label, index) => {
      const item = button(label, () => { current = index; sync(); });
      versionGroup.append(item);
      return item;
    });
    function stateValue(state) {
      return current === 1 && state.choice === custom ? state.text.trim() : state.choice;
    }
    function rebuildChoices() {
      const options = current === 1 ? ["PDF", "Word", "Markdown", custom] : ["PDF", "Word", "Markdown"];
      choiceButtons = options.map((label, index) => {
        const item = button(label, () => {
          const state = states[current];
          state.choice = label;
          state.submitted = false;
          sync();
          if (label === custom) input.focus();
        });
        if (current === 1 && index === 0) item.append(node("span", "rv-tag rv-ok", "推荐"));
        return item;
      });
      choicesBox.replaceChildren(...choiceButtons);
    }
    function sync() {
      if (shown !== current) {
        shown = current;
        rebuildChoices();
      }
      const after = current === 1;
      const state = states[current];
      const value = stateValue(state);
      const manual = after && state.choice === custom;
      const skipped = !value && state.submitted;
      const options = after ? ["PDF", "Word", "Markdown", custom] : ["PDF", "Word", "Markdown"];
      versionButtons.forEach((item, index) => item.setAttribute("aria-pressed", String(index === current)));
      banner.classList.toggle("rv-before", !after);
      bannerTitle.textContent = after ? "推荐不是限制" : "只能从列表中选";
      bannerDetail.textContent = after ? "PDF 有推荐标记。想用 TXT？选「其他」直接写。" : "没有推荐标记，也不能自定义输入。";
      input.hidden = !manual;
      if (input.value !== state.text) input.value = state.text;
      choiceButtons.forEach((item, index) => item.setAttribute("aria-pressed", String(state.choice === options[index])));
      submit.disabled = !value || state.submitted;
      skip.disabled = skipped;
      const labels = [after ? "3 项 + 其他" : "3 个选项",
        manual ? "手动输入" : skipped ? "已跳过" : value || "待选择",
        state.submitted ? (value ? "模拟完成" : "未回答") : value ? "待确认" : "待回答"];
      const done = [true, Boolean(state.choice) && !skipped, state.submitted];
      flowSteps.replaceChildren(...labels.map((text, index) => {
        const step = node("div", done[index] ? "rv-done" : "");
        step.append(node("small", "", ["提问", "用户选择", "结果"][index]), node("i"), node("b", "", text));
        return step;
      }));
      flowHint.textContent = manual ? "自定义回答" : skipped ? "跳过" : value ? "待确认" : "等待选择";
      flowAnswer.textContent = skipped ? "已跳过，没有返回答案。" : state.submitted ? `模拟回答（未发送）｜${value || "—"}` : value ? `回答预览｜${value}` : manual ? "空白不能作为答案，请输入文字。" : "选择一项，在这里预览回答。";
      impactScope.textContent = after ? `PR${pr.number != null ? ` #${pr.number}` : ""} · ${files.length} 个文件` : "改前行为";
      const cards = [
        ["Web 提问卡", after ? (manual ? "展开输入框，允许列表外的答案。" : "推荐徽标 + 固定的「其他」入口。") : "只显示给定选项，不标推荐。"],
        ["TUI 与 tao run", after ? "推荐项后显示 [推荐]，也可直接输入任意非空文本。" : "没有 [推荐] 标记，带选项时仅接受列表内的回答。"],
        ["带选项的提问", after ? "必须提供 2 至 4 个选项，推荐项必须匹配其中一个，否则校验失败。" : "不要求指定推荐项。"],
        ["保持不变", "无选项时仍可自由输入。审批协议和会话存储格式不变。"],
      ];
      impactCards.replaceChildren(...cards.map(([heading, note]) => {
        const card = node("div", "rv-impact-card");
        card.append(node("b", "", heading), node("small", "", note));
        return card;
      }));
      impactLine.textContent = skipped ? "跳过不等于自定义回答。点「重新试答」再比较。" : manual ? "自定义文字本身就是回答，不会把「其他」当作答案。" : after && state.choice === "PDF" ? "推荐只帮助选择，回答是 PDF，不附带「推荐」。" : value ? "列表内的答案在两个版本中都可用。" : after ? "「其他」是额外的输入入口，不占用选项名额。" : "切到新版，看看同一组选项多了什么。";
    }
    sync();
    grid.append(questionPanel, right);
    const project = projectPanel(pr, groups);
    const stats = project.querySelector(".rv-end");
    if (stats && Number.isFinite(pr.additions) && Number.isFinite(pr.deletions)) {
      stats.textContent = `${files.length} 个变更文件 · +${pr.additions} −${pr.deletions}`;
    }
    content.replaceChildren(header, banner, grid, project);
  }

  function renderPr(payload) {
    if (rvText(payload && payload.error)) {
      renderError(payload.error);
      return;
    }
    activeRecord = null;
    const pr = payload && typeof payload.pr === "object" && payload.pr ? payload.pr : {};
    const files = rvList(pr.files);
    const groups = rvDirectories(files);
    if (isQuestionExample(pr)) {
      runButton.hidden = true;
      renderQuestionWorkbench(pr, groups);
      return;
    }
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
    const summary = node("div", "rv-bar rv-summary");
    summary.append(node("strong", "", `${files.length} 个文件`), node("span", "", `分布在 ${groups.length} 个目录`));
    if (Number.isFinite(pr.additions) && Number.isFinite(pr.deletions)) {
      summary.append(node("b", "rv-ok", `+${pr.additions} 新增`), node("b", "rv-alert", `−${pr.deletions} 删除`),
        segments([["pass", pr.additions], ["fail", pr.deletions]], pr.additions + pr.deletions));
    }
    const grid = node("div", "rv-columns rv-workbench");
    const story = node("div", "rv-stack"), side = node("div", "rv-stack");
    const { sections, changes, why } = prQuestionContext(pr);
    const preview = [why, changes].filter(row => row?.text);
    if (!preview.length && sections.length) preview.push(sections[0]);
    if (preview.length) {
      const box = panel("改动对照");
      const focus = row => {
        const items = row.text.split(/\n(?=[-*+]\s|\d+\.\s)|\n\s*\n/).map(line => line.trim()).filter(Boolean);
        const wrap = node("div", "rv-highlights");
        const more = fold(`其余 ${items.length - 5} 项`);
        for (const [index, line] of items.entries()) {
          const text = line.replace(/^(?:[-*+]|\d+\.)\s+/, "").replace(/`([^`]+)`/g, "$1");
          const item = node("div", "rv-highlight");
          item.append(node("small", "rv-mono", String(index + 1).padStart(2, "0")));
          if (text.length > 56) {
            const cut = text.slice(0, 52).search(/[，。；\n]/);
            const brief = text.slice(0, cut >= 12 ? cut : 52);
            item.append(fold(`${brief}…`, node("p", "rv-note", text)));
          } else item.append(node("span", "", text));
          (index < 5 ? wrap : more).append(item);
        }
        if (items.length > 5) wrap.append(more);
        return wrap;
      };
      if (preview.length > 1) box.append(switcher("改动对照", preview, row => row === why ? "原有问题" : "本次改动", focus, 1));
      else box.append(focus(preview[0]));
      story.append(box);
    }
    const names = new Map([["Why", "原因"], ["What changed", "改动"], ["Scope", "范围"],
      ["Tradeoffs", "取舍"], ["Blast Radius", "影响"], ["Verification", "验证"]]);
    if (sections.length) {
      const section = switcher("PR 章节", sections, row => names.get(row.title) || row.title, row => {
        const body = node("div", "rv-prose");
        if (window.LearnMarkdown) body.innerHTML = window.LearnMarkdown.render(row.text);
        else body.textContent = row.text;
        return body;
      }, sections.findIndex(row => row.title === "What changed"));
      story.append(fold("查看说明 · PR 原文", section));
    } else story.append(node("p", "rv-dim", "PR 正文为空。"));
    side.append(projectPanel(pr, groups));
    grid.append(story, side);
    blocks.push(summary, grid);
    content.replaceChildren(...blocks);
  }

  function renderPrDescription(payload) {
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
    const meta = [pr.number != null ? `PR #${pr.number}` : "PR", rvText(pr.state),
      [rvText(pr.head), rvText(pr.base)].filter(Boolean).join(" → ")].filter(Boolean).join(" · ");
    head.append(node("small", "rv-meta", meta));
    blocks.push(head);
    const summary = node("div", "rv-bar rv-summary");
    summary.append(node("strong", "", `${files.length} 个文件`));
    if (Number.isFinite(pr.additions) && Number.isFinite(pr.deletions)) {
      summary.append(node("b", "rv-ok", `+${pr.additions} 新增`), node("b", "rv-alert", `−${pr.deletions} 删除`),
        segments([["pass", pr.additions], ["fail", pr.deletions]], pr.additions + pr.deletions));
    }
    blocks.push(summary);
    const sections = parsePrSections(pr.body);
    if (!sections.length) {
      const box = panel("PR 描述", "未记录");
      box.append(node("p", "rv-dim", "PR 正文为空。"));
      blocks.push(box);
    } else {
      for (const section of sections) {
        const box = panel(section.title);
        const body = node("div", "rv-prose");
        if (window.LearnMarkdown) body.innerHTML = window.LearnMarkdown.render(section.text);
        else body.textContent = section.text;
        box.append(body);
        blocks.push(box);
      }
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
    board.scrollTop = 0;
    runButton.hidden = base === "pr";
    status.textContent = "正在读取评审数据…";
    content.replaceChildren();
    try {
      if (base === "pr") {
        const payload = await getJson("/api/review?base=pr", options);
        if (!valid()) return;
        if ((payload.path || "") !== (current.path || "")) throw Error("会话已变化，请刷新");
        renderPrDescription(payload);
      } else {
        const prPayload = await getJson("/api/review?base=pr", options).catch(() => null);
        if (!valid()) return;
        if (prPayload && prPayload.pr) {
          if ((prPayload.path || "") !== (current.path || "")) throw Error("会话已变化，请刷新");
          runButton.hidden = true;
          renderPr(prPayload);
        } else {
          runButton.hidden = false;
          const [payload, scope] = await Promise.all([
            getJson("/api/changeset?base=worktree", options),
            getJson("/api/review?base=worktree", options).catch(() => null),
          ]);
          if (!valid()) return;
          if ((payload.path || "") !== (current.path || "")) throw Error("会话已变化，请刷新");
          const matches = scope && (scope.path || "") === (current.path || "") &&
            (!scope.head || !payload.version?.head || scope.head === payload.version.head);
          renderChangeset(payload, matches ? scope : { error: "无法核对当前目录变更，请刷新。" });
        }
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
    selectSource("workbench");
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
    if (source() === "pr") return;
    leave();
    if (typeof run === "function") run("worktree");
  };
  function updated() {
    if (!board.hidden) status.textContent = "会话已有新结果，点击刷新或切换来源重新读取。";
  }
  return { leave, reset, updated };
}

if (typeof module !== "undefined") {
  module.exports = {
    rvCostValues,
    rvDirectories,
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
