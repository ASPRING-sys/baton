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
  panY: 88,
  zoom: 1.0,
  pruneTargetNodeId: null,
};

const CARD_W = 268;
const CARD_H = 136;
const H_GAP = 42;
const V_GAP = 86;

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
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

  function place(nid, depth) {
    const kids = childrenMap.get(nid) || [];
    const y = depth * (CARD_H + V_GAP);
    if (kids.length === 0) {
      const x = leafCursor * (CARD_W + H_GAP);
      leafCursor += 1;
      positions.set(nid, { x, y });
      return x;
    }
    const xs = kids.map((k) => place(k, depth + 1));
    const midX = (xs[0] + xs[xs.length - 1]) / 2;
    positions.set(nid, { x: midX, y });
    return midX;
  }

  place(rootId, 0);
  return positions;
}

function edgeHealthClass(child) {
  if (child.status === "CANCELLED") return "edge-cancelled";
  if (child.has_pending_escalation || child.status === "ESCALATED" || child.status === "FAILED") {
    return "edge-escalated";
  }
  if ((child.sibling_overlaps && child.sibling_overlaps.length > 0) || child.status === "PAUSED") {
    return "edge-overlap";
  }
  if (child.status === "COMPLETED") return "edge-merged";
  return "edge-running";
}

function renderTree() {
  const nodesLayer = $("nodes-layer");
  const svg = $("edges-svg");
  const emptyState = $("empty-state");

  if (!state.tree || !state.tree.nodes.length) {
    nodesLayer.innerHTML = "";
    svg.innerHTML = "";
    emptyState.hidden = false;
    return;
  }
  emptyState.hidden = true;

  const nodes = state.tree.nodes;
  const positions = computeTreeLayout(nodes);

  // Compute SVG bounds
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

    // Edge from parent to this node
    if (node.parent_id && positions.has(node.parent_id)) {
      const pPos = positions.get(node.parent_id);
      const x1 = pPos.x + CARD_W / 2;
      const y1 = pPos.y + CARD_H;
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

    const st = node.worktree_stats;
    const diffBadge = st
      ? `<span class="diff-chip"><span class="diff-add">+${st.insertions}</span> <span class="diff-del">-${st.deletions}</span> · ${st.files_changed}f${st.is_dirty ? " *" : ""}</span>`
      : `<span class="diff-chip">no diff</span>`;

    const overlapBanner =
      node.sibling_overlaps && node.sibling_overlaps.length
        ? `<div class="warn-banner">⚠ 路径重叠预警: ${escapeHtml(node.sibling_overlaps.join(", "))}</div>`
        : "";

    const escBanner = node.has_pending_escalation
      ? `<div class="warn-banner" style="background:rgba(244,63,94,0.18);border-color:rgba(244,63,94,0.5);color:#fecdd3;">🚨 待审批异常 (Human Gate)</div>`
      : "";

    const modelBadge = `${escapeHtml(node.model)}${node.effort ? `:${escapeHtml(node.effort)}` : ""}`;
    const branchText = node.work_branch || node.buffer_branch || "main";
    const shortBranch = branchText.split("/").slice(-2).join("/");

    cardsHtml += `
      <div class="node-card st-${escapeHtml(node.status)} ${state.selectedNodeId === node.node_id ? "selected" : ""}"
           data-node-id="${escapeHtml(node.node_id)}"
           style="left:${pos.x}px;top:${pos.y}px">
        <div class="node-top">
          <span class="node-id">${escapeHtml(node.node_id)}</span>
          <div style="display:flex;gap:4px;">
            <span class="pill pill-role">${escapeHtml(node.role.toUpperCase())}</span>
            <span class="pill pill-${escapeHtml(node.model)}">${modelBadge}</span>
          </div>
        </div>
        <div class="node-title" title="${escapeHtml(node.contract.title)}">${escapeHtml(node.contract.title)}</div>
        ${escBanner}
        ${overlapBanner}
        <div class="node-meta">
          <span class="status-chip sc-${escapeHtml(node.status)}">${escapeHtml(node.status)}</span>
          ${diffBadge}
        </div>
        <div class="node-footer">
          <span title="${escapeHtml(branchText)}">⎇ ${escapeHtml(shortBranch)}</span>
          <span>${node.dirty_worktree ? "DIRTY" : node.base_commit || ""}</span>
        </div>
      </div>
    `;
  }

  svg.innerHTML = svgHtml;
  nodesLayer.innerHTML = cardsHtml;

  // Bind card selection
  nodesLayer.querySelectorAll(".node-card").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      selectNode(el.dataset.nodeId);
    });
  });

  // Bind scissors popover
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
      <div class="section-label">节点 Worktree · ${escapeHtml(detail.node_id)}</div>
      <div style="font-family:var(--font-mono);font-size:11px;color:var(--text-muted);word-break:break-all;">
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
  const canMerge = detail.node_id !== "root" && detail.status === "RUNNING";
  panel.innerHTML = `
    <div class="section-block">
      <div class="section-label">契约目标 · ${escapeHtml(detail.node_id)}</div>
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
  const pct = (v) => (v === null || v === undefined ? "N/A" : `${(v * 100).toFixed(1)}%`);

  $("kpi-grid").innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">有效 Token 占比</div>
      <div class="kpi-val">${pct(m.useful_token_ratio)}</div>
      <div class="kpi-sub">总计 ${m.total_tokens} tok (实测覆盖 ${pct(m.measured_token_coverage)})</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">上下文隔离率</div>
      <div class="kpi-val">${pct(m.context_isolation_ratio)}</div>
      <div class="kpi-sub">相对仓库 ${m.repo_code_bytes} B</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">一次自动合并率</div>
      <div class="kpi-val">${pct(m.first_pass_auto_merge_rate)}</div>
      <div class="kpi-sub">通过 ${m.accepted_attempts} / 返工 ${m.rework_attempts}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">DSH 低成本卸载率</div>
      <div class="kpi-val">${pct(m.dsh_offload_ratio)}</div>
      <div class="kpi-sub">高阶额度省流杠杆</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">加权等价额度成本</div>
      <div class="kpi-val">${m.weighted_quota_cost.toFixed(2)}</div>
      <div class="kpi-sub">反事实全量 Codex: ${m.flat_codex_counterfactual_cost.toFixed(2)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">反事实估算省额</div>
      <div class="kpi-val">${pct(m.estimated_quota_saving_ratio)}</div>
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
              <span>${row.runs} runs · iso ${iso !== null ? Math.round(iso * 100) + "%" : "N/A"}</span>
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
  renderEventsPanel();
  connectWebSocket(runId);
}

async function refreshStatus(preferRunId = null) {
  const status = await api("/api/status");
  state.repoRoot = status.repo_root;
  state.activeSession = status.active_session;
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
  // Tabs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  // Run selector
  $("run-selector").addEventListener("change", (e) => {
    if (e.target.value) loadRun(e.target.value);
  });

  // Copy handshake hint
  $("handshake-pill").addEventListener("click", () => {
    if (!state.activeSession) {
      $("modal-new-run").hidden = false;
      return;
    }
    const snippet = `请按 agent-tree-root 协议接管工作区活跃会话 ${state.activeSession.run_id}（Root=${state.activeSession.root_agent}）。`;
    navigator.clipboard?.writeText(snippet).catch(() => {});
    toast("已复制总负责人握手提示词到剪贴板");
  });

  // New Run modal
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

  // Demo Tree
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

  // Metrics Drawer toggle
  $("btn-toggle-metrics").addEventListener("click", () => {
    $("metrics-drawer").hidden = !$("metrics-drawer").hidden;
    if (!$("metrics-drawer").hidden) renderMetricsPanel();
  });
  $("btn-close-metrics").addEventListener("click", () => ($("metrics-drawer").hidden = true));

  // Prune popover actions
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

  // Pan & Zoom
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

function fitTreeToViewport() {
  if (!state.tree || !state.tree.nodes.length) {
    state.panX = 60;
    state.panY = 88;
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
  const padTop = 76;
  const padBottom = $("metrics-drawer").hidden ? 48 : 230;
  const availW = Math.max(200, vp.width - padX * 2);
  const availH = Math.max(160, vp.height - padTop - padBottom);
  const treeW = Math.max(CARD_W, maxX - minX);
  const treeH = Math.max(CARD_H, maxY - minY);
  const scale = Math.max(0.45, Math.min(1.05, Math.min(availW / treeW, availH / treeH)));
  state.zoom = scale;
  state.panX = padX + (availW - treeW * scale) / 2 - minX * scale;
  state.panY = padTop - minY * scale;
  applyTransform();
}

initInteractions();
refreshStatus().catch((err) => toast(`初始化失败: ${err.message}`, true));
