const state = {
  repoRoot: "",
  activeSession: null,
  runs: [],
  currentRunId: null,
  tree: null,
  selectedNodeId: null,
  events: [],
  ws: null,
  panX: 60,
  panY: 80,
  zoom: 1.0,
  pruneTargetNodeId: null,
  expandedHandoffs: new Set(),
  lastActiveRunId: null,
  autoFollowTimer: null,
};

const MODEL_LABEL = Object.create(null);

function modelOptions(selected, extra) {
  const labels = {...state.modelLabels, ...extra};
  return Object.entries(labels).map(([id, label]) =>
    '<option value="' + escapeHtml(id) + '"' + (id === selected ? ' selected' : '') +
    '>' + escapeHtml(label) + '</option>').join('');
}

const HANDOFF_REASON_ZH = {
  QUOTA_EXHAUSTED: "额度耗尽",
  AUTO_ESCALATE: "能力升级",
  MANUAL_HANDOFF: "手动交接",
  ERROR_FALLBACK: "异常接管",
};

const CARD_W = 264;
const CARD_H = 122;
const EXPANDED_CARD_H = 208;
const H_GAP = 40;
const V_GAP = 84;

const STATUS_ZH = {
  PENDING: "等待中",
  RUNNING: "执行中",
  WAITING_CHILDREN: "等待子任务",
  PAUSED: "已暂停",
  ESCALATED: "已上报异常",
  MERGING: "合并验收中",
  READY_TO_MERGE: "可合入",
  COMPLETED: "已完成",
  FAILED: "失败",
  CANCELLED: "已剪枝",
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtTok(n) {
  const num = Number(n || 0);
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}k`;
  return String(num);
}

function fmtPct(v) {
  if (v === null || v === undefined) return "N/A";
  return `${(v * 100).toFixed(1)}%`;
}

function toast(msg, isError = false) {
  const el = document.createElement("div");
  el.className = `toast ${isError ? "toast-err" : ""}`;
  el.textContent = msg;
  $("toast-container").appendChild(el);
  setTimeout(() => el.remove(), 3400);
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `HTTP ${res.status}`);
  }
  return data;
}

function applyTransform() {
  $("canvas-stage").style.transform = `translate(${state.panX}px, ${state.panY}px) scale(${state.zoom})`;
  $("zoom-level").textContent = `${Math.round(state.zoom * 100)}%`;
}

function computeTreeLayout(nodes) {
  if (!nodes || !nodes.length) return new Map();
  const byId = new Map(nodes.map((n) => [n.node_id, n]));
  const childrenMap = new Map(nodes.map((n) => [n.node_id, []]));
  let rootId = null;

  for (const n of nodes) {
    if (!n.parent_id || !byId.has(n.parent_id)) {
      rootId = n.node_id;
    } else {
      childrenMap.get(n.parent_id).push(n.node_id);
    }
  }
  if (!rootId) rootId = nodes[0].node_id;

  const positions = new Map();
  let leafCursor = 0;

  // Compute cumulative Y offset per depth so expanded 2-layer handoff cards never occlude child scissors
  const depthHeights = new Map();
  for (const n of nodes) {
    const h =
      n.handoffs && n.handoffs.length > 0 && state.expandedHandoffs.has(n.node_id)
        ? EXPANDED_CARD_H
        : CARD_H;
    depthHeights.set(n.depth, Math.max(depthHeights.get(n.depth) || CARD_H, h));
  }
  const depthY = new Map();
  let accY = 0;
  const maxDepth = Math.max(...nodes.map((n) => n.depth), 0);
  for (let d = 0; d <= maxDepth; d += 1) {
    depthY.set(d, accY);
    accY += (depthHeights.get(d) || CARD_H) + V_GAP;
  }

  function place(nid, depth) {
    const kids = childrenMap.get(nid) || [];
    const y = depthY.get(depth) ?? depth * (CARD_H + V_GAP);
    const h =
      byId.get(nid)?.handoffs?.length > 0 && state.expandedHandoffs.has(nid)
        ? EXPANDED_CARD_H
        : CARD_H;
    if (kids.length === 0) {
      const x = leafCursor * (CARD_W + H_GAP);
      leafCursor += 1;
      positions.set(nid, { x, y, h });
      return x;
    }
    const xs = kids.map((k) => place(k, depth + 1));
    const midX = (xs[0] + xs[xs.length - 1]) / 2;
    positions.set(nid, { x: midX, y, h });
    return midX;
  }

  place(rootId, 0);
  return positions;
}

function fitTreeToViewport() {
  if (!state.tree || !state.tree.nodes.length) {
    state.panX = 60;
    state.panY = 80;
    state.zoom = 1.0;
    applyTransform();
    return;
  }
  const positions = computeTreeLayout(state.tree.nodes);
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const p of positions.values()) {
    minX = Math.min(minX, p.x);
    minY = Math.min(minY, p.y);
    maxX = Math.max(maxX, p.x + CARD_W);
    maxY = Math.max(maxY, p.y + CARD_H);
  }
  const vp = $("canvas-viewport").getBoundingClientRect();
  const padX = 48;
  const padTop = 68;
  const padBottom = $("metrics-drawer").hidden ? 48 : 225;
  const availW = Math.max(200, vp.width - padX * 2);
  const availH = Math.max(160, vp.height - padTop - padBottom);
  const treeW = Math.max(CARD_W, maxX - minX);
  const treeH = Math.max(CARD_H, maxY - minY);
  const scale = Math.max(0.45, Math.min(1.02, Math.min(availW / treeW, availH / treeH)));
  state.zoom = scale;
  state.panX = padX + (availW - treeW * scale) / 2 - minX * scale;
  state.panY = padTop - minY * scale;
  applyTransform();
}

function edgeHealthClass(child) {
  if (child.status === "CANCELLED") return "edge-cancelled";
  if (child.has_pending_escalation || child.status === "ESCALATED" || child.status === "FAILED") {
    return "edge-escalated";
  }
  if ((child.sibling_overlaps && child.sibling_overlaps.length > 0) || child.status === "PAUSED") {
    return "edge-overlap";
  }
  if (child.status === "READY_TO_MERGE") return "edge-ready";
  if (child.status === "COMPLETED") return "edge-merged";
  return "edge-running";
}

function fmtModelBadge(model, effort) {
  const label = MODEL_LABEL[model] || model;
  return effort ? `${label}:${effort}` : label;
}

function renderSummaryBar() {
  const m = state.tree?.metrics;
  if (!m) {
    $("sum-total-tokens").textContent = "0 tok";
    $("sum-waste-badge").innerHTML = "";
    $("model-ledger").innerHTML = `<span class="muted-inline">暂无消耗</span>`;
    $("eff-pills").innerHTML = `
      <span class="eff-pill">有效率 <strong>—</strong></span>
      <span class="eff-pill">隔离率 <strong>—</strong></span>
      <span class="eff-pill">估算省额 <strong>—</strong></span>`;
    return;
  }

  $("sum-total-tokens").textContent = `${fmtTok(m.total_tokens)} tok`;
  $("sum-waste-badge").innerHTML =
    m.wasted_tokens > 0
      ? `<span class="waste-tag">浪费 ${fmtTok(m.wasted_tokens)}</span>`
      : `<span class="muted-inline">实测覆盖 ${fmtPct(m.measured_token_coverage)}</span>`;

  const byModel = m.by_model || {};
  const entries = Object.values(byModel);
  if (!entries.length) {
    $("model-ledger").innerHTML = `<span class="muted-inline">暂无消耗</span>`;
  } else {
    $("model-ledger").innerHTML = entries
      .map(
        (b) => `
        <span class="model-spend-pill ms-${escapeHtml(b.model)}"
              title="输入 ${b.input_tokens} / 输出 ${b.output_tokens} / 有效 ${b.useful_tokens} / 浪费 ${b.wasted_tokens} / 加权额度成本 ${b.weighted_quota_cost}">
          <strong>${escapeHtml(MODEL_LABEL[b.model] || b.model)}</strong>
          <span>${fmtTok(b.total_tokens)}</span>
          <span class="ms-share">(${Math.round(b.token_share * 100)}%)</span>
        </span>`
      )
      .join("");
  }

  const usefulWarn = m.useful_token_ratio !== null && m.useful_token_ratio < 0.7 ? "eff-warn" : "";
  const isoWarn = m.context_isolation_ratio !== null && m.context_isolation_ratio < 0.5 ? "eff-warn" : "";
  $("eff-pills").innerHTML = `
    <span class="eff-pill ${usefulWarn}" title="被验收有效 Token / 总 Token">有效率 <strong>${fmtPct(m.useful_token_ratio)}</strong></span>
    <span class="eff-pill ${isoWarn}" title="1 - 非 Root 平均读取字节 / 仓库总代码字节">隔离率 <strong>${fmtPct(m.context_isolation_ratio)}</strong></span>
    <span class="eff-pill" title="对比全量 Codex 高档串行的反事实估算省额比例">估算省额 <strong>${fmtPct(m.estimated_quota_saving_ratio)}</strong></span>
  `;
}

function getFinalizeBlockers() {
  const tree = state.tree;
  if (!tree || !tree.nodes || !tree.nodes.length) {
    return ["尚未加载树数据"];
  }
  const blockers = [];
  const root =
    tree.nodes.find((n) => n.node_id === "root") ||
    tree.nodes.find((n) => n.role === "root") ||
    tree.nodes.find((n) => !n.parent_id);
  if (!root) {
    blockers.push("找不到根节点");
  } else if (root.status !== "RUNNING") {
    blockers.push(
      `根节点必须处于执行中（RUNNING），当前为 ${STATUS_ZH[root.status] || root.status}`
    );
  }

  const pending = tree.pending_escalations || [];
  if (pending.length > 0) {
    blockers.push(`仍有 ${pending.length} 个待裁决异常未解决`);
  }

  const rootId = root ? root.node_id : null;
  const nonRoot = tree.nodes.filter((n) => n.node_id !== rootId);
  const unfinished = nonRoot.filter(
    (n) => n.status !== "COMPLETED" && n.status !== "CANCELLED"
  );
  if (unfinished.length > 0) {
    const failed = unfinished.filter((n) => n.status === "FAILED");
    const others = unfinished.filter((n) => n.status !== "FAILED");
    if (failed.length > 0) {
      blockers.push(
        `失败节点须先显式取消: ${failed.map((n) => n.node_id).join(", ")}`
      );
    }
    if (others.length > 0) {
      const labels = others.map((n) => `${n.node_id}(${n.status})`).join(", ");
      blockers.push(`存在未完成/未取消的非根节点: ${labels}`);
    }
  }
  return blockers;
}

function syncFinalizeControl() {
  const btn = $("btn-finalize-run");
  if (!btn) return;
  const blockers = getFinalizeBlockers();
  btn.disabled = blockers.length > 0;
  btn.title = blockers.length
    ? `无法合入主分支：${blockers.join("；")}`
    : "人工确认后将已验收的 root/buffer 合入主分支";
}

function renderTree() {
  const nodesLayer = $("nodes-layer");
  const svg = $("edges-svg");
  const emptyState = $("empty-state");

  renderSummaryBar();
  syncFinalizeControl();

  if (!state.tree || !state.tree.nodes.length) {
    nodesLayer.innerHTML = "";
    svg.innerHTML = "";
    emptyState.hidden = false;
    return;
  }
  emptyState.hidden = true;

  const nodes = state.tree.nodes;
  const positions = computeTreeLayout(nodes);

  let maxX = 800;
  let maxY = 500;
  for (const pos of positions.values()) {
    maxX = Math.max(maxX, pos.x + CARD_W + 120);
    maxY = Math.max(maxY, pos.y + CARD_H + 120);
  }
  svg.setAttribute("width", String(maxX));
  svg.setAttribute("height", String(maxY));

  let svgHtml = "";
  let cardsHtml = "";

  for (const node of nodes) {
    const pos = positions.get(node.node_id);
    if (!pos) continue;

    if (node.parent_id && positions.has(node.parent_id)) {
      const pPos = positions.get(node.parent_id);
      const x1 = pPos.x + CARD_W / 2;
      const y1 = pPos.y + (pPos.h || CARD_H);
      const x2 = pos.x + CARD_W / 2;
      const y2 = pos.y;
      const midY = (y1 + y2) / 2;
      const cls = edgeHealthClass(node);
      svgHtml += `<path class="edge-path ${cls}" d="M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}" />`;

      if (node.status !== "COMPLETED" && node.status !== "CANCELLED") {
        const sx = (x1 + x2) / 2;
        const sy = midY;
        cardsHtml += `<button class="edge-scissors" data-prune-node="${escapeHtml(node.node_id)}" style="left:${sx}px;top:${sy}px" title="剪枝 / 控制子树 ${escapeHtml(node.node_id)}">✂️</button>`;
      }
    }

    const modelBadge = escapeHtml(fmtModelBadge(node.model, node.effort));
    const statusLabel = STATUS_ZH[node.status] || node.status;
    const tok = node.token_usage || { total_tokens: 0, wasted_tokens: 0, is_measured: false, by_model: {} };
    const tokTag = tok.total_tokens > 0 ? (tok.is_measured ? "实" : "估") : "";
    const wasteHtml =
      tok.wasted_tokens > 0
        ? `<span class="node-tok-waste">浪费 ${fmtTok(tok.wasted_tokens)}</span>`
        : "";

    let alertHtml = "";
    if (node.has_pending_escalation) {
      alertHtml = `<div class="warn-banner warn-danger">🚨 待审批异常（点击右侧人类闸门）</div>`;
    } else if (node.sibling_overlaps && node.sibling_overlaps.length) {
      alertHtml = `<div class="warn-banner">⚠ 路径重叠: ${escapeHtml(node.sibling_overlaps.join(", "))}</div>`;
    }

    const handoffs = node.handoffs || [];
    const hasHandoff = handoffs.length > 0;
    const isExpanded = hasHandoff && state.expandedHandoffs.has(node.node_id);

    if (isExpanded) {
      const latestHo = handoffs[handoffs.length - 1];
      const prevBadge = escapeHtml(fmtModelBadge(latestHo.from_model, latestHo.from_effort));
      const reasonText = escapeHtml(HANDOFF_REASON_ZH[latestHo.reason] || latestHo.reason);
      const prevTok = latestHo.from_tokens || (tok.by_model?.[latestHo.from_model] ?? 0);
      const currTok = tok.by_model?.[node.model] ?? Math.max(0, (tok.total_tokens || 0) - prevTok);
      const spShort = latestHo.savepoint_commit ? latestHo.savepoint_commit.slice(0, 7) : "clean";
      const bufTag = latestHo.transferred_buffer ? "Worktree + Buffer权限" : "Worktree + 上下文";

      cardsHtml += `
        <div class="node-card has-handoff handoff-expanded st-${escapeHtml(node.status)} ${state.selectedNodeId === node.node_id ? "selected" : ""}"
             data-node-id="${escapeHtml(node.node_id)}"
             style="left:${pos.x}px;top:${pos.y}px">
          <div class="handoff-layer-prev">
            <div class="node-top">
              <span class="pill pill-${escapeHtml(latestHo.from_model)}">${prevBadge}</span>
              <button class="handoff-toggle-btn" data-toggle-handoff="${escapeHtml(node.node_id)}" title="收起交接双层视图">🔄 收起 ▴</button>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;font-size:10px;color:var(--text-muted);font-family:var(--font-mono);">
              <span>已交接 · ${reasonText}</span>
              <span><strong>${fmtTok(prevTok)}</strong> tok · sp:${escapeHtml(spShort)}</span>
            </div>
          </div>
          <div class="handoff-bridge">
            <span>↓ 移交 ${escapeHtml(bufTag)}</span>
            <span>${latestHo.merged_children_snapshot?.length || 0} 子节点保留</span>
          </div>
          <div class="handoff-layer-curr">
            <div class="node-top">
              <span class="pill pill-${escapeHtml(node.model)}">${modelBadge}</span>
              <span class="node-id">${escapeHtml(node.node_id)}</span>
            </div>
            <div class="node-task" title="${escapeHtml(node.contract.title)}">${escapeHtml(node.contract.title)}</div>
            ${alertHtml}
            <div class="node-bottom">
              <span class="status-chip sc-${escapeHtml(node.status)}">${escapeHtml(statusLabel)}</span>
              <span class="node-tok" title="现任接管阶段消耗 ${currTok} tok，节点总计 ${tok.total_tokens} tok">
                <strong>${fmtTok(currTok)}</strong> tok (总 ${fmtTok(tok.total_tokens)})
              </span>
            </div>
          </div>
        </div>
      `;
    } else if (hasHandoff) {
      const latestHo = handoffs[handoffs.length - 1];
      const prevBadge = escapeHtml(fmtModelBadge(latestHo.from_model, latestHo.from_effort));
      cardsHtml += `
        <div class="node-card has-handoff st-${escapeHtml(node.status)} ${state.selectedNodeId === node.node_id ? "selected" : ""}"
             data-node-id="${escapeHtml(node.node_id)}"
             style="left:${pos.x}px;top:${pos.y}px">
          <div class="node-top">
            <div class="handoff-trail">
              <span class="pill pill-${escapeHtml(latestHo.from_model)}" style="opacity:0.72;">${prevBadge}</span>
              <span class="handoff-arrow">➔</span>
              <span class="pill pill-${escapeHtml(node.model)}">${modelBadge}</span>
            </div>
            <button class="handoff-toggle-btn" data-toggle-handoff="${escapeHtml(node.node_id)}" title="展开查看上下两层交接现场">🔄 ${handoffs.length}次 ▾</button>
          </div>
          <div class="node-task" title="${escapeHtml(node.contract.title)}">${escapeHtml(node.contract.title)}</div>
          ${alertHtml}
          <div class="node-bottom">
            <span class="status-chip sc-${escapeHtml(node.status)}">${escapeHtml(statusLabel)}</span>
            <span class="node-tok" title="节点总计 ${tok.total_tokens} tok（含交接前后多模型汇总）">
              <strong>${fmtTok(tok.total_tokens)}</strong> tok${tokTag ? `·${tokTag}` : ""}
              ${wasteHtml}
            </span>
          </div>
        </div>
      `;
    } else {
      cardsHtml += `
        <div class="node-card st-${escapeHtml(node.status)} ${state.selectedNodeId === node.node_id ? "selected" : ""}"
             data-node-id="${escapeHtml(node.node_id)}"
             style="left:${pos.x}px;top:${pos.y}px">
          <div class="node-top">
            <span class="pill pill-${escapeHtml(node.model)}">${modelBadge}</span>
            <span class="node-id">${escapeHtml(node.node_id)}</span>
          </div>
          <div class="node-task" title="${escapeHtml(node.contract.title)}">${escapeHtml(node.contract.title)}</div>
          ${alertHtml}
          <div class="node-bottom">
            <span class="status-chip sc-${escapeHtml(node.status)}">${escapeHtml(statusLabel)}</span>
            <span class="node-tok" title="输入 ${tok.input_tokens || 0} / 输出 ${tok.output_tokens || 0} (${tok.is_measured ? "实测" : "字节估算"})">
              <strong>${fmtTok(tok.total_tokens)}</strong> tok${tokTag ? `·${tokTag}` : ""}
              ${wasteHtml}
            </span>
          </div>
        </div>
      `;
    }
  }

  svg.innerHTML = svgHtml;
  nodesLayer.innerHTML = cardsHtml;

  nodesLayer.querySelectorAll(".node-card").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      selectNode(el.dataset.nodeId);
    });
  });

  nodesLayer.querySelectorAll("[data-toggle-handoff]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const nid = btn.dataset.toggleHandoff;
      if (state.expandedHandoffs.has(nid)) {
        state.expandedHandoffs.delete(nid);
      } else {
        state.expandedHandoffs.add(nid);
      }
      renderTree();
    });
  });

  nodesLayer.querySelectorAll(".edge-scissors").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      openPrunePopover(btn.dataset.pruneNode, e.clientX, e.clientY);
    });
  });

  renderGatesPanel();
  renderMetricsPanel();
}

function openPrunePopover(nodeId, clientX, clientY) {
  state.pruneTargetNodeId = nodeId;
  $("prune-target-label").textContent = nodeId;
  const pop = $("prune-popover");
  pop.hidden = false;
  pop.style.left = `${Math.min(clientX + 10, window.innerWidth - 260)}px`;
  pop.style.top = `${Math.min(clientY + 10, window.innerHeight - 200)}px`;
}

function closePrunePopover() {
  $("prune-popover").hidden = true;
  state.pruneTargetNodeId = null;
}

async function selectNode(nodeId) {
  state.selectedNodeId = nodeId;
  renderTree();
  if (!state.currentRunId || !nodeId) return;

  try {
    const detail = await api(`/api/runs/${state.currentRunId}/nodes/${nodeId}/diff`);
    renderInspectorDiff(detail);
    renderInspectorContract(detail);
  } catch (err) {
    toast(`读取节点详情失败: ${err.message}`, true);
  }
}

function colorizeDiff(diffText) {
  if (!diffText || !diffText.trim()) {
    return `<span class="dl-ctx">(当前分支相对 base_commit 无文件改动)</span>`;
  }
  return diffText
    .split("\n")
    .map((line) => {
      const esc = escapeHtml(line);
      if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="dl-add">${esc}</span>`;
      if (line.startsWith("-") && !line.startsWith("---")) return `<span class="dl-del">${esc}</span>`;
      if (line.startsWith("@@") || line.startsWith("diff --git")) return `<span class="dl-hunk">${esc}</span>`;
      return `<span class="dl-ctx">${esc}</span>`;
    })
    .join("");
}

function renderInspectorDiff(detail) {
  const panel = $("tab-diff");
  panel.innerHTML = `
    <div class="section-block">
      <div class="section-label">Worktree 详情 · ${escapeHtml(detail.node_id)}</div>
      <div style="font-family:var(--font-mono);font-size:11px;color:var(--text-muted);word-break:break-all;display:flex;flex-direction:column;gap:3px;">
        <div>Branch: <strong>${escapeHtml(detail.work_branch || detail.buffer_branch || "-")}</strong></div>
        <div>Path: ${escapeHtml(detail.worktree_path || "-")}</div>
      </div>
      ${
        detail.status_short
          ? `<pre style="margin:6px 0 0;color:var(--amber);font-size:11px;">${escapeHtml(detail.status_short)}</pre>`
          : ""
      }
    </div>
    <div class="section-label">Committed Diff (base..HEAD) ${detail.truncated ? "(已截断 64KiB)" : ""}</div>
    <div class="diff-box">${colorizeDiff(detail.committed_diff)}</div>
    ${
      detail.working_diff
        ? `<div class="section-label" style="margin-top:12px;">Uncommitted Working Diff</div><div class="diff-box">${colorizeDiff(detail.working_diff)}</div>`
        : ""
    }
  `;
}

function renderInspectorContract(detail) {
  const panel = $("tab-contract");
  const c = detail.contract;
  const nodeObj = state.tree?.nodes?.find((n) => n.node_id === detail.node_id);
  const tok = nodeObj?.token_usage || { input_tokens: 0, output_tokens: 0, total_tokens: 0, wasted_tokens: 0, attempts: 0, rework_attempts: 0, by_model: {} };
  const handoffs = nodeObj?.handoffs || [];
  const canMerge = detail.node_id !== "root" && detail.status === "READY_TO_MERGE";
  const canHandoff = detail.status !== "COMPLETED" && detail.status !== "CANCELLED";

  const handoffHistoryHtml = handoffs.length
    ? `
    <div class="section-block">
      <div class="section-label">交接记录 (${handoffs.length})</div>
      ${handoffs
        .map(
          (ho) => `
        <div class="handoff-hist-card">
          <div style="display:flex;justify-content:space-between;font-family:var(--font-mono);margin-bottom:4px;">
            <strong>${escapeHtml(fmtModelBadge(ho.from_model, ho.from_effort))} ➔ ${escapeHtml(fmtModelBadge(ho.to_model, ho.to_effort))}</strong>
            <span style="color:#f5d0fe;">${escapeHtml(HANDOFF_REASON_ZH[ho.reason] || ho.reason)}</span>
          </div>
          <div style="font-family:var(--font-mono);font-size:10px;color:var(--text-muted);margin-bottom:4px;">
            Savepoint: ${escapeHtml(ho.savepoint_commit ? ho.savepoint_commit.slice(0, 8) : "none")} | Buffer移交: ${ho.transferred_buffer ? "是" : "否"} | 前任消耗: ${ho.from_tokens} tok
          </div>
          <pre style="margin:0;white-space:pre-wrap;font-size:10px;color:var(--text-muted);max-height:110px;overflow-y:auto;">${escapeHtml(ho.context_summary)}</pre>
        </div>`
        )
        .join("")}
    </div>`
    : "";

  const handoffFormHtml = canHandoff
    ? `
    <div class="section-block">
      <div class="section-label">🔄 原地无缝交接（移交 Worktree + Buffer 权限）</div>
      <form id="form-handoff-node" style="display:flex;flex-direction:column;gap:6px;">
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;">
          <select name="to_model" class="select-input">
            ${modelOptions(state.heavy, {})}
          </select>
          <select name="to_effort" class="select-input">
            <option value="high" selected>effort: high</option>
            <option value="low">effort: low</option>
            <option value="max">effort: max</option>
          </select>
        </div>
        <select name="reason" class="select-input">
          <option value="QUOTA_EXHAUSTED" selected>原因：额度耗尽自动/人工接管</option>
          <option value="AUTO_ESCALATE">原因：任务超纲升级模型</option>
          <option value="MANUAL_HANDOFF">原因：手动指定切换</option>
        </select>
        <input name="note" type="text" placeholder="交接备注（可选，例如剩余待办）" />
        <label style="display:flex;align-items:center;gap:6px;font-size:11px;color:var(--text-muted);cursor:pointer;">
          <input type="checkbox" name="resume" checked />
          <span>交接后立即在后台拉起接班模型续跑</span>
        </label>
        <button type="submit" class="btn btn-sm btn-accent">🔄 封存 Savepoint 并立即交接</button>
      </form>
    </div>`
    : "";

  const canSpawnChild =
    (nodeObj?.role === "root" || nodeObj?.role === "manager") &&
    (detail.status === "READY_TO_MERGE" ||
      detail.status === "RUNNING" ||
      detail.status === "WAITING_CHILDREN");

  const spawnChildHtml = canSpawnChild
    ? `
    <div class="section-block">
      <details>
        <summary class="section-label" style="cursor:pointer;margin-bottom:0;">➕ 派发真实子任务（独立 Worktree 后台执行）</summary>
        <form id="form-spawn-child" style="display:flex;flex-direction:column;gap:6px;margin-top:8px;">
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;">
            <input name="node_id" type="text" required placeholder="node_id，如 n-feat-1" pattern="[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}" />
            <select name="model" class="select-input">
              ${modelOptions(state.leaf, {mock: 'Mock (0额度)'})}
            </select>
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;">
            <select name="effort" class="select-input">
              <option value="low" selected>effort: low</option>
              <option value="high">effort: high</option>
              <option value="max">effort: max</option>
            </select>
            <select name="write_mode" class="select-input">
              <option value="worktree-write" selected>worktree-write</option>
              <option value="read-only">read-only</option>
            </select>
          </div>
          <input name="title" type="text" required placeholder="简短任务标题" />
          <input name="allowed_paths" type="text" placeholder="allowed_paths（逗号分隔，如 tests/test_x.py）" />
          <input name="verify_cmd" type="text" placeholder="verify_cmd（可选，如 python -m pytest tests/test_x.py）" />
          <textarea name="prompt" rows="3" required placeholder="发给子 Agent 的精确任务指令..."></textarea>
          <button type="submit" class="btn btn-sm btn-primary">🚀 启动后台子任务</button>
        </form>
      </details>
    </div>`
    : "";

  panel.innerHTML = `
    <div class="section-block">
      <div class="section-label">节点 Token 花费 · ${escapeHtml(detail.node_id)}</div>
      <div style="font-family:var(--font-mono);font-size:11px;display:grid;grid-template-columns:1fr 1fr;gap:6px;">
        <div>总计: <strong>${tok.total_tokens}</strong> tok</div>
        <div>模式: <strong>${tok.is_measured ? "实测" : "估算"}</strong></div>
        <div>输入: ${tok.input_tokens} tok</div>
        <div>输出: ${tok.output_tokens} tok</div>
        <div>有效: <span style="color:var(--emerald)">${tok.useful_tokens || 0}</span></div>
        <div>浪费: <span style="color:var(--rose)">${tok.wasted_tokens || 0}</span> (${tok.rework_attempts || 0} 次返工)</div>
      </div>
    </div>

    ${handoffHistoryHtml}
    ${handoffFormHtml}
    ${spawnChildHtml}

    <div class="section-block">
      <div class="section-label">任务契约</div>
      <div style="font-weight:600;margin-bottom:4px;">${escapeHtml(c.title)}</div>
      <div style="color:var(--text-muted);line-height:1.5;margin-bottom:8px;">${escapeHtml(c.goal)}</div>
      <div style="font-family:var(--font-mono);font-size:11px;display:flex;flex-direction:column;gap:4px;">
        <div><strong>allowed_paths:</strong> ${escapeHtml((c.allowed_paths || []).join(", ") || "(unrestricted)")}</div>
        <div><strong>forbidden_paths:</strong> ${escapeHtml((c.forbidden_paths || []).join(", ") || "none")}</div>
        <div><strong>write_mode:</strong> ${escapeHtml(c.write_mode)}</div>
        <div><strong>verify_cmd:</strong> ${escapeHtml(c.verify_cmd || "none")}</div>
      </div>
    </div>

    <div class="section-block">
      <div class="section-label">快捷控制指令</div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;">
        ${
          canMerge
            ? `<button class="btn btn-sm btn-emerald" id="btn-node-merge">🔀 合入父节点 Merge Buffer</button>`
            : ""
        }
        <button class="btn btn-sm btn-amber" data-quick-ctrl="PAUSE">⏸ PAUSE</button>
        <button class="btn btn-sm btn-accent" data-quick-ctrl="REPLAN">♻️ REPLAN</button>
        <button class="btn btn-sm btn-rose" data-quick-ctrl="CANCEL">🛑 CANCEL</button>
        <button class="btn btn-sm btn-rose" data-quick-ctrl="KILL">⚡ KILL</button>
      </div>
    </div>
  `;

  const mergeBtn = panel.querySelector("#btn-node-merge");
  if (mergeBtn) {
    mergeBtn.addEventListener("click", async () => {
      try {
        const res = await api(`/api/runs/${state.currentRunId}/nodes/${detail.node_id}/merge`, {
          method: "POST",
        });
        state.tree = res.tree;
        renderTree();
        toast(`合并结果: ${res.status}`, res.status !== "MERGED");
        selectNode(detail.node_id);
      } catch (err) {
        toast(`合并失败: ${err.message}`, true);
      }
    });
  }

  panel.querySelectorAll("[data-quick-ctrl]").forEach((btn) => {
    btn.addEventListener("click", () => runControlAction(detail.node_id, btn.dataset.quickCtrl));
  });

  const hoForm = panel.querySelector("#form-handoff-node");
  if (hoForm) {
    hoForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const wantResume = fd.get("resume") === "on";
      try {
        const res = await api(`/api/runs/${state.currentRunId}/nodes/${detail.node_id}/handoff`, {
          method: "POST",
          body: JSON.stringify({
            to_model: fd.get("to_model"),
            to_effort: fd.get("to_effort") || null,
            reason: fd.get("reason"),
            note: fd.get("note") || "",
            resume: wantResume,
          }),
        });
        state.tree = res.tree;
        state.expandedHandoffs.add(detail.node_id);
        renderTree();
        const suffix = res.resumed_in_background ? "，接班模型已在后台续跑" : "";
        toast(`已将 ${detail.node_id} 无缝交接给 ${fmtModelBadge(res.handoff.to_model, res.handoff.to_effort)}${suffix}`);
        selectNode(detail.node_id);
      } catch (err) {
        toast(`交接失败: ${err.message}`, true);
      }
    });
  }

  const spawnForm = panel.querySelector("#form-spawn-child");
  if (spawnForm) {
    spawnForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const rawPaths = String(fd.get("allowed_paths") || "").trim();
      const allowed = rawPaths ? rawPaths.split(",").map((s) => s.trim()).filter(Boolean) : [];
      const title = String(fd.get("title") || "").trim();
      try {
        await api(`/api/runs/${state.currentRunId}/nodes/${detail.node_id}/spawn`, {
          method: "POST",
          body: JSON.stringify({
            node_id: String(fd.get("node_id") || "").trim(),
            role: "leaf",
            model: fd.get("model"),
            effort: fd.get("effort") || null,
            title,
            goal: title,
            prompt: String(fd.get("prompt") || ""),
            allowed_paths: allowed,
            verify_cmd: String(fd.get("verify_cmd") || "").trim() || null,
            write_mode: fd.get("write_mode"),
            async_mode: true,
          }),
        });
        toast(`子任务 ${fd.get("node_id")} 已在独立 Worktree 后台启动`);
      } catch (err) {
        toast(`派发失败: ${err.message}`, true);
      }
    });
  }
}

function renderGatesPanel() {
  const pending = state.tree?.pending_escalations || [];
  $("gate-count").textContent = String(pending.length);
  const panel = $("tab-gates");
  if (!pending.length) {
    panel.innerHTML = `<div class="inspector-placeholder">当前无待审批的 L1–L4 异常事件。</div>`;
    return;
  }

  panel.innerHTML = pending
    .map((item) => {
      const esc = item.escalation;
      return `
      <div class="gate-card">
        <div class="gate-head">
          <span class="status-chip sc-ESCALATED">${escapeHtml(esc.severity)} · ${escapeHtml(esc.error_type)}</span>
          <span style="font-family:var(--font-mono);font-size:11px;color:var(--text-muted);">${escapeHtml(esc.source_node_id)} → ${escapeHtml(esc.routed_target_id || "root")}</span>
        </div>
        <div style="line-height:1.5;margin-bottom:6px;">${escapeHtml(esc.summary)}</div>
        <div style="font-family:var(--font-mono);font-size:10px;color:var(--text-muted);">
          scope: ${escapeHtml((esc.scope || []).join(", "))} | CC: ${escapeHtml((esc.cc_node_ids || []).join(", ") || "none")}
        </div>
        <div class="gate-actions">
          <button class="btn btn-sm btn-emerald" data-resolve-eid="${escapeHtml(item.event_id)}" data-decision="APPROVE_CONTINUE">✓ 放行恢复</button>
          <button class="btn btn-sm btn-accent" data-resolve-eid="${escapeHtml(item.event_id)}" data-decision="REPLAN">♻️ REPLAN</button>
          <button class="btn btn-sm btn-rose" data-resolve-eid="${escapeHtml(item.event_id)}" data-decision="CANCEL">🛑 剪枝取消</button>
          <button class="btn btn-sm btn-ghost" data-resolve-eid="${escapeHtml(item.event_id)}" data-decision="DISMISS">忽略</button>
        </div>
      </div>`;
    })
    .join("");

  panel.querySelectorAll("[data-resolve-eid]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const tree = await api(
          `/api/runs/${state.currentRunId}/escalations/${btn.dataset.resolveEid}/resolve`,
          {
            method: "POST",
            body: JSON.stringify({ decision: btn.dataset.decision }),
          }
        );
        state.tree = tree;
        renderTree();
        toast(`已裁决异常: ${btn.dataset.decision}`);
      } catch (err) {
        toast(`裁决失败: ${err.message}`, true);
      }
    });
  });
}

function renderEventsPanel() {
  const panel = $("tab-events");
  if (!state.events.length) {
    panel.innerHTML = `<div class="inspector-placeholder">暂无事件记录。</div>`;
    return;
  }
  panel.innerHTML = [...state.events]
    .reverse()
    .slice(0, 60)
    .map(
      (ev) => `
      <div class="event-row">
        <div class="event-head">
          <span>#${ev.seq} ${escapeHtml(ev.event_type)}</span>
          <span>${escapeHtml(ev.node_id || "-")}</span>
        </div>
        <div class="event-body">${escapeHtml(JSON.stringify(ev.payload))}</div>
      </div>`
    )
    .join("");
}

async function renderMetricsPanel() {
  const m = state.tree?.metrics;
  if (!m) return;

  $("kpi-grid").innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">有效 Token 占比</div>
      <div class="kpi-val">${fmtPct(m.useful_token_ratio)}</div>
      <div class="kpi-sub">总 ${m.total_tokens} · 浪费 ${m.wasted_tokens} tok</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">上下文隔离率</div>
      <div class="kpi-val">${fmtPct(m.context_isolation_ratio)}</div>
      <div class="kpi-sub">相对仓库 ${m.repo_code_bytes} B</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">一次自动合并率</div>
      <div class="kpi-val">${fmtPct(m.first_pass_auto_merge_rate)}</div>
      <div class="kpi-sub">验收 ${m.accepted_attempts} / 返工 ${m.rework_attempts}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">DSH 低成本卸载率</div>
      <div class="kpi-val">${fmtPct(m.dsh_offload_ratio)}</div>
      <div class="kpi-sub">实测覆盖 ${fmtPct(m.measured_token_coverage)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">加权等价额度成本</div>
      <div class="kpi-val">${m.weighted_quota_cost.toFixed(2)}</div>
      <div class="kpi-sub">反事实全量 Codex: ${m.flat_codex_counterfactual_cost.toFixed(2)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">反事实估算省额</div>
      <div class="kpi-val">${fmtPct(m.estimated_quota_saving_ratio)}</div>
      <div class="kpi-sub">零额外 API 调用估算</div>
    </div>
  `;

  try {
    const trend = await api("/api/metrics/trend");
    $("trend-bars").innerHTML = trend.length
      ? trend
          .map((row) => {
            const iso = row.avg_context_isolation_ratio ?? 0;
            const width = Math.max(4, Math.min(100, Math.round(iso * 100)));
            return `
            <div class="trend-row">
              <span style="width:92px;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(row.workflow_version)}</span>
              <div class="trend-bar-bg"><div class="trend-bar-fill" style="width:${width}%"></div></div>
              <span>${row.runs} runs · iso ${row.avg_context_isolation_ratio !== null ? Math.round(iso * 100) + "%" : "N/A"}</span>
            </div>`;
          })
          .join("")
      : `<div style="color:var(--text-dim);font-size:11px;">暂无多版本趋势数据</div>`;
  } catch {
    // non-fatal
  }
}

async function runControlAction(nodeId, action) {
  if (!state.currentRunId) return;
  try {
    const res = await api(`/api/runs/${state.currentRunId}/nodes/${nodeId}/control`, {
      method: "POST",
      body: JSON.stringify({ action, reason: "gui_scissors" }),
    });
    state.tree = res.tree;
    renderTree();
    toast(`已对 ${nodeId} 执行 ${action}（影响 ${res.affected_bottom_up.length} 节点）`);
  } catch (err) {
    toast(`控制指令失败: ${err.message}`, true);
  } finally {
    closePrunePopover();
  }
}

function connectWebSocket(runId) {
  if (state.ws) {
    state.ws.close();
    state.ws = null;
  }
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/runs/${runId}?after_seq=0`);
  state.ws = ws;

  ws.onopen = () => {
    $("ws-dot").className = "dot dot-live";
    $("ws-text").textContent = "Live WS";
  };
  ws.onclose = () => {
    $("ws-dot").className = "dot dot-warn";
    $("ws-text").textContent = "Disconnected";
  };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.tree) {
      state.tree = msg.tree;
      renderTree();
    }
    if (msg.events && msg.events.length) {
      state.events.push(...msg.events);
      renderEventsPanel();
    }
  };
}

async function loadRun(runId) {
  state.currentRunId = runId;
  state.selectedNodeId = null;
  const [tree, events] = await Promise.all([
    api(`/api/runs/${runId}/tree`),
    api(`/api/runs/${runId}/events?after_seq=0&limit=200`),
  ]);
  state.tree = tree;
  state.events = events;
  renderTree();
  fitTreeToViewport();
  renderEventsPanel();
  connectWebSocket(runId);
}

async function refreshStatus(preferRunId = null) {
  const status = await api("/api/status");
  state.modelLabels = status.model_labels || {};
  Object.assign(MODEL_LABEL, state.modelLabels, {human: "Human", mock: "Mock"});
  state.heavy = status.default_heavy;
  state.leaf = status.default_leaf;
  const rootSelector = document.querySelector("select[name=root_agent]");
  if (rootSelector && !rootSelector.dataset.ready) {
    rootSelector.innerHTML = modelOptions("antigravity", {human: "Human (纯人工指挥)"});
    rootSelector.dataset.ready = "1";
  }
  state.repoRoot = status.repo_root;
  state.activeSession = status.active_session;
  state.lastActiveRunId = status.active_session?.run_id || state.lastActiveRunId;
  state.runs = status.runs || [];

  $("repo-path-label").textContent = status.repo_root;

  const hsPill = $("handshake-pill");
  if (status.active_session) {
    hsPill.querySelector(".dot").className = "dot dot-live";
    $("handshake-text").textContent = `Root: ${status.active_session.root_agent} · ${status.active_session.run_id}`;
  } else {
    hsPill.querySelector(".dot").className = "dot dot-muted";
    $("handshake-text").textContent = "未绑定活跃总负责人";
  }

  const sel = $("run-selector");
  sel.innerHTML = state.runs.length
    ? state.runs
        .map(
          (r) =>
            `<option value="${escapeHtml(r.run_id)}">${escapeHtml(r.run_id)} (${escapeHtml(r.workflow_version)})</option>`
        )
        .join("")
    : `<option value="">暂无 Run</option>`;

  const target = preferRunId || state.currentRunId || status.active_session?.run_id || state.runs[0]?.run_id;
  if (target) {
    sel.value = target;
    await loadRun(target);
  } else {
    renderTree();
  }
}

function initInteractions() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  $("run-selector").addEventListener("change", (e) => {
    if (e.target.value) loadRun(e.target.value);
  });

  $("handshake-pill").addEventListener("click", () => {
    if (!state.activeSession) {
      $("modal-new-run").hidden = false;
      return;
    }
    const snippet = `请按 baton-root 协议接管工作区活跃会话 ${state.activeSession.run_id}（Root=${state.activeSession.root_agent}）。`;
    navigator.clipboard?.writeText(snippet).catch(() => {});
    toast("已复制总负责人握手提示词到剪贴板");
  });

  $("btn-new-run").addEventListener("click", () => ($("modal-new-run").hidden = false));
  $("btn-close-modal").addEventListener("click", () => ($("modal-new-run").hidden = true));
  $("btn-cancel-modal").addEventListener("click", () => ($("modal-new-run").hidden = true));
  $("form-new-run").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await api("/api/runs", {
        method: "POST",
        body: JSON.stringify({
          root_agent: fd.get("root_agent"),
          goal: fd.get("goal"),
          workflow_version: fd.get("workflow_version"),
          max_depth: Number(fd.get("max_depth")),
          max_parallel_codex: Number(fd.get("max_parallel_codex")),
          runtime_url: location.origin,
        }),
      });
      $("modal-new-run").hidden = true;
      toast(`已启动 ${res.handshake.run_id} 并绑定总负责人 ${res.handshake.root_agent}`);
      await refreshStatus(res.handshake.run_id);
    } catch (err) {
      toast(`创建失败: ${err.message}`, true);
    }
  });

  $("btn-demo-tree").addEventListener("click", async () => {
    try {
      toast("正在生成零额度 3 层 Demo 树...");
      const tree = await api("/api/demo/mock-tree", { method: "POST" });
      await refreshStatus(tree.run_id);
      toast(`Demo 树 ${tree.run_id} 已就绪（0 真实模型额度）`);
    } catch (err) {
      toast(`Demo 生成失败: ${err.message}`, true);
    }
  });

  $("btn-finalize-run").addEventListener("click", async () => {
    if (!state.currentRunId || !state.tree) return;
    const blockers = getFinalizeBlockers();
    if (blockers.length > 0) {
      toast(`无法合入主分支: ${blockers.join("；")}`, true);
      syncFinalizeControl();
      return;
    }
    const baseBranch = state.tree.base_branch || "main";
    const ok = window.confirm(
      `确认将 Run ${state.currentRunId} 已验收的 root/buffer 合入主分支 ${baseBranch} 吗？\n合入成功后将清理本次已合入的工作树和临时分支。需要保留时，请改用 baton finalize --keep-worktrees。`
    );
    if (!ok) return;
    try {
      const res = await api(`/api/runs/${state.currentRunId}/finalize`, { method: "POST" });
      state.tree = res.tree;
      renderTree();
      const f = res.finalize || {};
      const leftovers = Object.keys(f.cleanup_warnings || {});
      toast(
        `✅ 已通过 ${f.strategy || "merge"} 将 root/buffer 合入 ${f.base_branch || baseBranch} (HEAD: ${(f.new_head || "").slice(0, 8)})` +
        (leftovers.length ? `，未完全清理的节点：${leftovers.join(", ")}` : "")
      );
      await refreshStatus(state.currentRunId);
    } catch (err) {
      toast(`合入主分支失败: ${err.message}`, true);
    }
  });

  $("btn-cleanup-run").addEventListener("click", async () => {
    if (!state.currentRunId) return;
    const ok = window.confirm(
      `确认清理 Run ${state.currentRunId} 的 Worktree 与临时分支吗？\n\n` +
        `⚠️ 破坏性操作：所有活跃节点将被取消，临时分支及未合入的改动将被永久删除，且无法恢复。\n` +
        `（仅保留效率历史记录）`
    );
    if (!ok) return;
    try {
      const res = await api(`/api/runs/${state.currentRunId}/cleanup`, { method: "POST" });
      state.tree = res.tree;
      renderTree();
      toast(`已清理 ${res.cleaned_nodes.length} 个 Worktree 与临时分支（效率记录已保留）`);
    } catch (err) {
      toast(`清理失败: ${err.message}`, true);
    }
  });

  $("btn-toggle-metrics").addEventListener("click", () => {
    $("metrics-drawer").hidden = !$("metrics-drawer").hidden;
    if (!$("metrics-drawer").hidden) renderMetricsPanel();
    fitTreeToViewport();
  });
  $("btn-close-metrics").addEventListener("click", () => {
    $("metrics-drawer").hidden = true;
    fitTreeToViewport();
  });

  $("prune-popover").querySelectorAll(".prune-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.pruneTargetNodeId) {
        runControlAction(state.pruneTargetNodeId, btn.dataset.action);
      }
    });
  });
  document.addEventListener("click", (e) => {
    if (!$("prune-popover").contains(e.target)) closePrunePopover();
  });

  const vp = $("canvas-viewport");
  let dragging = false;
  let startX = 0;
  let startY = 0;
  vp.addEventListener("mousedown", (e) => {
    if (e.target.closest(".node-card") || e.target.closest(".edge-scissors")) return;
    dragging = true;
    startX = e.clientX - state.panX;
    startY = e.clientY - state.panY;
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    state.panX = e.clientX - startX;
    state.panY = e.clientY - startY;
    applyTransform();
  });
  window.addEventListener("mouseup", () => (dragging = false));

  vp.addEventListener("wheel", (e) => {
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.08 : 0.92;
    state.zoom = Math.max(0.45, Math.min(1.8, state.zoom * factor));
    applyTransform();
  });

  $("btn-zoom-in").addEventListener("click", () => {
    state.zoom = Math.min(1.8, state.zoom + 0.12);
    applyTransform();
  });
  $("btn-zoom-out").addEventListener("click", () => {
    state.zoom = Math.max(0.45, state.zoom - 0.12);
    applyTransform();
  });
  $("btn-zoom-fit").addEventListener("click", () => {
    fitTreeToViewport();
  });

  applyTransform();
}

function startActiveRunAutoFollow() {
  if (state.autoFollowTimer) clearInterval(state.autoFollowTimer);
  state.autoFollowTimer = setInterval(async () => {
    try {
      const status = await api("/api/status");
      const activeId = status.active_session?.run_id || null;
      if (activeId && activeId !== state.lastActiveRunId) {
        state.lastActiveRunId = activeId;
        await refreshStatus(activeId);
        toast(`已自动切换至最新活跃会话 ${activeId}`);
      } else if (status.runs && status.runs.length !== state.runs.length) {
        state.runs = status.runs;
        const sel = $("run-selector");
        const prev = sel.value;
        sel.innerHTML = state.runs
          .map((r) => `<option value="${escapeHtml(r.run_id)}">${escapeHtml(r.run_id)} (${escapeHtml(r.workflow_version)})</option>`)
          .join("");
        if (prev) sel.value = prev;
      }
    } catch {
      // Ignore transient poll errors
    }
  }, 3000);
}

initInteractions();
refreshStatus().catch((err) => toast(`初始化失败: ${err.message}`, true));
startActiveRunAutoFollow();
