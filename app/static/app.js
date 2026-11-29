"use strict";

const POLL_MS = 800;

const $ = (sel) => document.querySelector(sel);
const state = {
  snapshot: null,
  busyActions: new Set(),
  timer: null,
  // Images ticked for the two-drive USB export (names persist across polls).
  selected: new Set(),
};

function fmtBytes(value) {
  if (value === null || value === undefined) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let n = Number(value);
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i += 1;
  }
  const digits = n >= 100 || i === 0 ? 0 : n >= 10 ? 1 : 2;
  return `${n.toFixed(digits)} ${units[i]}`;
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString("zh-CN", { hour12: false });
}

function statusLabel(status) {
  return {
    pulling: "拉取中",
    ready: "已齐备",
    cancelled: "已取消",
    failed: "失败",
  }[status] || status;
}

function layerStateLabel(state) {
  return {
    complete: "已齐备",
    copying: "复制中",
    paused: "已暂停",
    finalizing: "校验中",
    absent: "未缓存",
  }[state] || state;
}

function banner(message, kind = "info") {
  const el = $("#banner");
  if (!message) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  el.className = `banner ${kind}`;
  el.textContent = message;
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let payload = null;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }
  if (!res.ok) {
    const message = (payload && payload.error) || `请求失败 (${res.status})`;
    const err = new Error(message);
    err.details = payload && payload.details;
    err.status = res.status;
    throw err;
  }
  return payload;
}

async function act(key, fn) {
  if (state.busyActions.has(key)) return;
  state.busyActions.add(key);
  render(state.snapshot);
  try {
    await fn();
    banner("");
  } catch (err) {
    let text = err.message;
    const d = err.details;
    if (d && typeof d.required_bytes === "number") {
      text += `（需要 ${fmtBytes(d.required_bytes)}，可用 ${fmtBytes(d.free_bytes)}` +
        `，可回收 ${fmtBytes(d.reclaimable_bytes)}，缺口 ${fmtBytes(d.shortfall_bytes)}）`;
    }
    banner(text, "error");
  } finally {
    state.busyActions.delete(key);
    await refresh();
  }
}

async function refresh() {
  try {
    const snapshot = await api("/api/state");
    state.snapshot = snapshot;
    const conn = $("#conn");
    conn.className = "pill pill-ok";
    conn.textContent = "在线";
    $("#clock").textContent = fmtTime(snapshot.generated_at);
    render(snapshot);
  } catch (err) {
    const conn = $("#conn");
    conn.className = "pill pill-err";
    conn.textContent = "离线";
  }
}

function render(snapshot) {
  if (!snapshot) return;
  renderQuota(snapshot);
  renderImages(snapshot);
  renderActiveLayers(snapshot);
  renderOrders(snapshot);
  renderActivity(snapshot);
  renderSelection(snapshot);
  renderExports(snapshot);
}

function renderQuota(snapshot) {
  const q = snapshot.quota;
  const quotaKnown = q.bytes !== null && q.bytes !== undefined;
  const pct = quotaKnown ? Math.min(100, (q.accounted_bytes / q.bytes) * 100) : 0;
  const usedPct = quotaKnown ? Math.min(100, (q.complete_bytes / q.bytes) * 100) : 0;
  // Reserve the remainder of the bar for the in-flight reservation segment.
  const reservedPct = quotaKnown
    ? Math.min(100 - usedPct, (q.reserved_bytes / q.bytes) * 100)
    : 0;

  const fill = $("#quota-fill");
  fill.style.width = `${usedPct}%`;
  fill.classList.toggle("meter-over", quotaKnown && q.accounted_bytes > q.bytes);

  const reserved = $("#quota-reserved");
  reserved.style.left = `${usedPct}%`;
  reserved.style.width = `${reservedPct}%`;

  $("#quota-detail").textContent = quotaKnown
    ? `${fmtBytes(q.accounted_bytes)} / ${fmtBytes(q.bytes)}（${pct.toFixed(1)}%）`
    : `${fmtBytes(q.accounted_bytes)}（未设配额）`;

  $("#stat-complete").textContent = fmtBytes(q.complete_bytes);
  $("#stat-reserved").textContent = fmtBytes(q.reserved_bytes);
  $("#stat-free").textContent = fmtBytes(q.free_bytes);
  $("#stat-quota").textContent = quotaKnown ? fmtBytes(q.bytes) : "未设";

  $("#stat-complete-images").textContent = `${snapshot.totals.complete_images} / ${snapshot.totals.images}`;
  $("#stat-active-orders").textContent = snapshot.totals.active_orders;
  $("#stat-complete-layers").textContent = `${snapshot.totals.complete_layers} / ${snapshot.totals.layers}`;
  $("#stat-busy-layers").textContent = snapshot.totals.in_progress_layers;

  const complete = snapshot.complete_images;
  $("#complete-images").textContent = complete.length
    ? `当前齐备镜像：${complete.join(" · ")}`
    : "当前没有齐备镜像";
}

function renderImages(snapshot) {
  const grid = $("#images");
  grid.innerHTML = "";
  const template = $("#image-template");
  for (const image of snapshot.images) {
    const node = template.content.firstElementChild.cloneNode(true);
    node.classList.toggle("retained", image.retained);

    node.querySelector(".image-name").textContent = image.name;
    node.querySelector(".image-desc").textContent = image.description || "";

    const badge = node.querySelector(".badge");
    if (image.active_orders.length) {
      badge.textContent = `拉取中 · ${image.active_orders.length}`;
      badge.className = "badge pulling";
    } else if (image.complete) {
      badge.textContent = image.retained ? "已齐备 · 保留" : "已齐备";
      badge.className = image.retained ? "badge retained" : "badge ok";
    } else {
      badge.textContent = "未齐备";
      badge.className = "badge";
    }

    const progress = image.progress;
    node.querySelector(".progress-fill").style.width = `${progress.percent}%`;
    node.querySelector(".image-summary").textContent =
      `${progress.complete_layers}/${progress.total_layers} 层 · ` +
      `${fmtBytes(progress.bytes_done)} / ${fmtBytes(progress.bytes_total)}`;

    const list = node.querySelector(".layer-rows");
    for (const layer of image.layers) {
      const li = document.createElement("li");
      const dot = document.createElement("span");
      dot.className = `layer-state ${layer.state === "finalizing" ? "copying" : layer.state}`;
      const body = document.createElement("span");
      const code = document.createElement("code");
      code.textContent = layer.short_digest;
      body.appendChild(code);
      if (layer.used_by_images > 1) {
        const tag = document.createElement("span");
        tag.className = "shared";
        tag.title = "该层被多个镜像共用，只复制一次";
        tag.textContent = `共用 ×${layer.used_by_images}`;
        body.appendChild(tag);
      }
      const size = document.createElement("span");
      size.className = "size";
      size.textContent = `${fmtBytes(layer.size_bytes)} · ${layerStateLabel(layer.state)}`;
      li.append(dot, body, size);
      list.appendChild(li);
    }

    const actions = node.querySelector(".card-actions");
    const pullKey = `pull:${image.name}`;
    const pullBtn = document.createElement("button");
    pullBtn.className = "primary";
    pullBtn.textContent = "拉取";
    pullBtn.disabled = image.complete || image.active_orders.length > 0 || state.busyActions.has(pullKey);
    pullBtn.addEventListener("click", () =>
      act(pullKey, () => api("/api/pulls", {
        method: "POST",
        body: JSON.stringify({ image: image.name }),
      }))
    );
    actions.appendChild(pullBtn);

    const retainKey = `retain:${image.name}`;
    const retainBtn = document.createElement("button");
    if (image.retained) {
      retainBtn.className = "warn";
      retainBtn.textContent = "取消保留";
    } else {
      retainBtn.textContent = "保留镜像";
      retainBtn.disabled = !image.complete;
    }
    retainBtn.disabled = retainBtn.disabled || state.busyActions.has(retainKey);
    retainBtn.addEventListener("click", () =>
      act(retainKey, () => api(`/api/images/${encodeURIComponent(image.name)}/retain`, {
        method: "POST",
        body: JSON.stringify({ retain: !image.retained }),
      }))
    );
    actions.appendChild(retainBtn);

    const checkLabel = document.createElement("label");
    checkLabel.className = "check";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = state.selected.has(image.name);
    checkbox.disabled = !image.complete;
    checkbox.title = image.complete ? "勾选后参与双盘分装" : "镜像未齐备，不能分装";
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        state.selected.add(image.name);
      } else {
        state.selected.delete(image.name);
      }
      if (state.snapshot) renderSelection(state.snapshot);
    });
    checkLabel.append(checkbox, document.createTextNode("分装"));
    actions.appendChild(checkLabel);

    grid.appendChild(node);
  }
}

function renderActiveLayers(snapshot) {
  const container = $("#active-layers");
  const active = snapshot.layers.filter((l) =>
    ["copying", "paused", "finalizing"].includes(l.state)
  );
  container.innerHTML = "";
  if (!active.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "当前没有正在复制的层";
    container.appendChild(p);
    return;
  }
  for (const layer of active) {
    const item = document.createElement("div");
    item.className = "layer-item";

    const header = document.createElement("header");
    const left = document.createElement("span");
    const code = document.createElement("code");
    code.textContent = layer.short_digest;
    left.appendChild(code);
    const meta = document.createElement("span");
    meta.className = "layer-meta";
    meta.textContent = ` ${layer.size_bytes ? fmtBytes(layer.size_bytes) : ""} · ` +
      `${fmtBytes(layer.bytes_done)} · ${layerStateLabel(layer.state)}`;
    left.appendChild(meta);
    const right = document.createElement("span");
    right.className = "layer-meta";
    right.textContent = `${(layer.progress * 100).toFixed(1)}% · 引用 ${layer.references}`;
    header.append(left, right);

    const progress = document.createElement("div");
    progress.className = "progress";
    const fill = document.createElement("div");
    fill.className = "progress-fill";
    fill.style.width = `${layer.progress * 100}%`;
    progress.appendChild(fill);

    const controls = document.createElement("div");
    controls.className = "layer-controls";

    if (layer.state === "paused") {
      const resume = document.createElement("button");
      resume.className = "primary";
      resume.textContent = "放行继续";
      const key = `resume:${layer.digest}`;
      resume.disabled = state.busyActions.has(key);
      resume.addEventListener("click", () =>
        act(key, () => api(`/api/layers/${layer.digest}/resume`, { method: "POST" }))
      );
      controls.appendChild(resume);
    } else {
      const pause = document.createElement("button");
      pause.className = "warn";
      pause.textContent = "写完当前块后暂停";
      const key = `pause:${layer.digest}`;
      pause.disabled = state.busyActions.has(key);
      pause.addEventListener("click", () =>
        act(key, () => api(`/api/layers/${layer.digest}/pause`, {
          method: "POST",
          body: JSON.stringify({}),
        }))
      );
      controls.appendChild(pause);

      const pauseAfter = document.createElement("button");
      pauseAfter.textContent = "再写入 1 MiB 后暂停";
      const key2 = `pause1m:${layer.digest}`;
      pauseAfter.disabled = state.busyActions.has(key2);
      pauseAfter.addEventListener("click", () =>
        act(key2, () => api(`/api/layers/${layer.digest}/pause`, {
          method: "POST",
          body: JSON.stringify({ after_bytes: 1024 * 1024 }),
        }))
      );
      controls.appendChild(pauseAfter);
    }

    item.append(header, progress, controls);
    container.appendChild(item);
  }
}

function renderOrders(snapshot) {
  const container = $("#orders");
  container.innerHTML = "";
  if (!snapshot.orders.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "暂无工单";
    container.appendChild(p);
    return;
  }
  for (const order of snapshot.orders) {
    const item = document.createElement("div");
    item.className = "order-item";

    const id = document.createElement("code");
    id.textContent = order.id;

    const middle = document.createElement("div");
    const imageLine = document.createElement("div");
    imageLine.textContent = order.image;
    const progress = document.createElement("div");
    progress.className = "muted";
    progress.textContent =
      `${order.progress.complete_layers}/${order.progress.total_layers} 层 · ` +
      `${fmtBytes(order.progress.bytes_done)} / ${fmtBytes(order.progress.bytes_total)}`;
    middle.append(imageLine, progress);

    const right = document.createElement("div");
    right.style.display = "flex";
    right.style.gap = "8px";
    right.style.alignItems = "center";

    const status = document.createElement("span");
    status.className = `order-status ${order.status}`;
    status.textContent = statusLabel(order.status);
    right.appendChild(status);

    if (order.status === "pulling") {
      const cancel = document.createElement("button");
      cancel.className = "danger";
      cancel.textContent = "取消";
      const key = `cancel:${order.id}`;
      cancel.disabled = state.busyActions.has(key);
      cancel.addEventListener("click", () =>
        act(key, () => api(`/api/pulls/${order.id}/cancel`, { method: "POST" }))
      );
      right.appendChild(cancel);
    }

    item.append(id, middle, right);
    if (order.error) {
      const err = document.createElement("div");
      err.className = "order-error";
      err.textContent = order.error;
      item.appendChild(err);
    }
    container.appendChild(item);
  }
}

function renderActivity(snapshot) {
  const list = $("#activity");
  list.innerHTML = "";
  if (!snapshot.activity.length) {
    const li = document.createElement("li");
    li.className = "muted";
    li.textContent = "暂无事件";
    list.appendChild(li);
    return;
  }
  for (const entry of snapshot.activity) {
    const li = document.createElement("li");
    li.className = entry.level;
    const time = document.createElement("span");
    time.className = "t";
    time.textContent = fmtTime(entry.time);
    const msg = document.createElement("span");
    msg.textContent = entry.message;
    li.append(time, msg);
    list.appendChild(li);
  }
}

function renderSelection(snapshot) {
  // Drop selections whose image is no longer complete.
  const complete = new Set(snapshot.images.filter((i) => i.complete).map((i) => i.name));
  for (const name of [...state.selected]) {
    if (!complete.has(name)) state.selected.delete(name);
  }
  const el = $("#export-selection");
  if (!state.selected.size) {
    el.textContent = "尚未选择分装镜像（在下方齐备镜像卡片上勾选“分装”，至少两个）";
    return;
  }
  const chosen = snapshot.images.filter((i) => state.selected.has(i.name));
  const seen = new Set();
  let bytes = 0;
  for (const image of chosen) {
    for (const layer of image.layers) {
      if (!seen.has(layer.digest)) {
        seen.add(layer.digest);
        bytes += layer.size_bytes;
      }
    }
  }
  let text = `已选 ${chosen.length} 个镜像：${chosen.map((i) => i.name).join(" · ")}` +
    `；去重后 ${seen.size} 层 / ${fmtBytes(bytes)}（未含清单与填充）`;
  if (chosen.length < 2) text += "；至少再选 1 个";
  el.textContent = text;
}

function exportStatusLabel(status) {
  return { writing: "写包中", ready: "两包齐备", failed: "失败" }[status] || status;
}

function renderExports(snapshot) {
  const container = $("#exports");
  container.innerHTML = "";
  const jobs = snapshot.exports || [];
  if (!jobs.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "暂无分装任务";
    container.appendChild(p);
    return;
  }
  for (const job of jobs) {
    const item = document.createElement("div");
    item.className = "export-item";

    const header = document.createElement("header");
    const id = document.createElement("code");
    id.textContent = job.id;
    const status = document.createElement("span");
    status.className = `export-status ${job.status}`;
    status.textContent = exportStatusLabel(job.status);
    const time = document.createElement("span");
    time.className = "muted";
    time.textContent = fmtTime(job.created_at);
    header.append(id, status, time);
    item.appendChild(header);

    for (const drive of ["a", "b"]) {
      const pkg = job.packages[drive];
      const line = document.createElement("div");
      line.className = "drive-line";
      line.textContent =
        `盘${drive.toUpperCase()}：${pkg.images.join("、")} → ` +
        `${fmtBytes(pkg.size_bytes)} / 上限 ${fmtBytes(pkg.limit_bytes)} · ${pkg.layer_count} 层`;
      item.appendChild(line);
    }

    if (job.status === "ready") {
      const row = document.createElement("div");
      row.className = "export-downloads";
      for (const drive of ["a", "b"]) {
        const link = document.createElement("a");
        link.className = "dl";
        link.href = `/api/exports/${job.id}/packages/${drive}`;
        link.textContent = `下载盘${drive.toUpperCase()}包（${fmtBytes(job.packages[drive].size_bytes)}）`;
        row.appendChild(link);
      }
      item.appendChild(row);
    }
    if (job.error) {
      const err = document.createElement("div");
      err.className = "export-error";
      err.textContent = `${job.error}（两包均不交付）`;
      item.appendChild(err);
    }
    container.appendChild(item);
  }
}

async function createExport() {
  const key = "export:create";
  if (state.busyActions.has(key)) return;
  const images = (state.snapshot ? state.snapshot.images : [])
    .filter((i) => state.selected.has(i.name))
    .map((i) => i.name);
  state.busyActions.add(key);
  render(state.snapshot);
  try {
    const job = await api("/api/exports", {
      method: "POST",
      body: JSON.stringify({
        images,
        limit_a: $("#limit-a").value.trim(),
        limit_b: $("#limit-b").value.trim(),
      }),
    });
    banner(
      `分装单 ${job.id} 已受理：盘A ${fmtBytes(job.packages.a.size_bytes)}、` +
      `盘B ${fmtBytes(job.packages.b.size_bytes)}，正在写包…`,
      "info"
    );
    state.selected.clear();
  } catch (err) {
    banner(err.message, "error");
  } finally {
    state.busyActions.delete(key);
    await refresh();
  }
}

function start() {
  $("#export-create").addEventListener("click", createExport);
  refresh();
  state.timer = setInterval(refresh, POLL_MS);
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    clearInterval(state.timer);
    state.timer = null;
  } else if (!state.timer) {
    start();
  }
});

start();
