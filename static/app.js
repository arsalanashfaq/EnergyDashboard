const $ = id => document.getElementById(id);
let period = "day";
let ovDur = "day";
let liveBuf = [];
let lastLive = null;
// The user's own array specs, from the status payload (Settings-driven;
// nothing about the array is hardcoded in the frontend).
let SYS_CAP_KW = 0, PANEL_W = 0, SYS_EXPECTED = 0;

// theme
const savedTheme = localStorage.getItem("pvs-theme") || "dark";
document.documentElement.dataset.theme = savedTheme;
$("themeBtn").onclick = () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t;
  localStorage.setItem("pvs-theme", t);
};

// tabs
document.querySelectorAll("#tabs .tab").forEach(b => b.onclick = () => show(b.dataset.view));
let lastOrderKey = "";
function applyTabOrder(order) {
  const key = (order || []).join(",");
  if (!order || !order.length || key === lastOrderKey) return;
  lastOrderKey = key;
  const nav = $("tabs");
  if (!nav) return;
  const btns = {};
  document.querySelectorAll("#tabs .tab").forEach(b => btns[b.dataset.view] = b);
  order.forEach(v => { if (btns[v]) nav.appendChild(btns[v]); });
  Object.values(btns).forEach(b => { if (!order.includes(b.dataset.view)) nav.appendChild(b); });
}
const TAB_LABELS = {overview: "Overview", live: "Live", history: "History", devices: "Devices", sense: "Sense", forecast: "Forecast", alerts: "Alerts", settings: "Settings"};
let tabOrderEdit = [];
function renderTabOrderEditor() {
  const el = $("tabOrderList");
  if (!el) return;
  el.innerHTML = tabOrderEdit.map((v, i) =>
    `<div class="tabrow" draggable="true" data-idx="${i}" style="display:flex;align-items:center;gap:8px;margin:4px 0;padding:2px 4px;border-radius:6px">` +
    `<span title="Drag to reorder" style="cursor:grab;color:var(--muted);font-size:15px;line-height:1">⠿</span>` +
    `<span style="flex:1">${TAB_LABELS[v] || v}</span>` +
    `<button class="secondary" data-move="${i}|-1" ${i === 0 ? "disabled" : ""}>↑ Move up</button>` +
    `<button class="secondary" data-move="${i}|1" ${i === tabOrderEdit.length - 1 ? "disabled" : ""}>↓ Move down</button></div>`).join("");
  el.querySelectorAll("button[data-move]").forEach(b => b.onclick = () => {
    const parts = b.dataset.move.split("|").map(Number);
    const i = parts[0], j = i + parts[1];
    if (j < 0 || j >= tabOrderEdit.length) return;
    const t = tabOrderEdit[i]; tabOrderEdit[i] = tabOrderEdit[j]; tabOrderEdit[j] = t;
    renderTabOrderEditor();
  });
  // drag and drop reordering (the buttons above remain as an alternative)
  let dragIdx = null;
  el.querySelectorAll(".tabrow").forEach(row => {
    row.addEventListener("dragstart", e => {
      dragIdx = Number(row.dataset.idx);
      row.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      try { e.dataTransfer.setData("text/plain", String(dragIdx)); } catch (err) {}
    });
    row.addEventListener("dragend", () => { dragIdx = null; renderTabOrderEditor(); });
    row.addEventListener("dragover", e => {
      e.preventDefault();
      if (dragIdx === null) return;
      const r = row.getBoundingClientRect();
      const after = (e.clientY - r.top) > r.height / 2;
      el.querySelectorAll(".tabrow").forEach(x => x.classList.remove("drop-before", "drop-after"));
      row.classList.add(after ? "drop-after" : "drop-before");
      row.dataset.dropAfter = after ? "1" : "";
    });
    row.addEventListener("drop", e => {
      e.preventDefault();
      if (dragIdx === null) return;
      const target = Number(row.dataset.idx);
      let to = target + (row.dataset.dropAfter === "1" ? 1 : 0);
      const item = tabOrderEdit.splice(dragIdx, 1)[0];
      if (dragIdx < to) to -= 1;
      tabOrderEdit.splice(to, 0, item);
      dragIdx = null;
      renderTabOrderEditor();
    });
  });
}
let curView = "overview";
function show(view) {
  curView = view;
  document.querySelectorAll("#tabs .tab").forEach(b => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".view").forEach(v => v.classList.toggle("hidden", v.id !== "view-" + view));
  const sb = $("saveBar"); if (sb) sb.classList.toggle("hidden", view !== "settings");
  if (view === "history") refreshHistory();
  if (view === "devices") refreshDevices();
  if (view === "sense") refreshSense();
  if (view === "forecast") { refreshForecast(); refreshFva(); }
  if (view === "alerts") refreshAlerts();
  if (view === "settings") loadSettings();
}

function fmtKw(kw) {
  if (kw === null || kw === undefined) return "—";
  return Math.abs(kw) < 1 ? Math.round(kw * 1000) + " W" : kw.toFixed(2) + " kW";
}
function fmtKwh(v, d = 1) { return v === null || v === undefined ? "—" : Number(v).toLocaleString(undefined, {maximumFractionDigits: d}) + " kWh"; }
function ago(ts) {
  if (!ts) return "never";
  const s = Math.round(Date.now() / 1000 - ts);
  return s < 60 ? s + "s ago" : Math.round(s / 60) + "m ago";
}
async function getJSON(url) { const r = await fetch(url); return r.json(); }
async function postJSON(url, body = {}) {
  const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  return r.json();
}

// ---- chart hover: one shared tooltip + crosshair for every canvas chart ----
const chartGeom = {};   // canvasId -> geometry registered by the draw functions
const chartHover = {};  // canvasId -> {ts} for line charts, {gi} for bar charts

function nearestPoint(pts, ts) {
  if (!pts || !pts.length) return null;
  let lo = 0, hi = pts.length - 1;
  if (ts <= pts[0].ts) return pts[0];
  if (ts >= pts[hi].ts) return pts[hi];
  while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (pts[mid].ts <= ts) lo = mid; else hi = mid; }
  return (ts - pts[lo].ts <= pts[hi].ts - ts) ? pts[lo] : pts[hi];
}

function showChartTip(html, x, y) {
  const tip = $("chartTip"); if (!tip) return;
  tip.innerHTML = html;
  tip.classList.remove("hidden");
  const w = tip.offsetWidth, h = tip.offsetHeight;
  let lx = x + 14, ly = y + 14;
  if (lx + w > window.innerWidth - 8) lx = x - w - 10;
  if (ly + h > window.innerHeight - 8) ly = y - h - 10;
  tip.style.left = lx + "px"; tip.style.top = ly + "px";
}
function hideChartTip() { const tip = $("chartTip"); if (tip) tip.classList.add("hidden"); }

function clearChartHover(c) {
  if (chartHover[c.id] === undefined) { hideChartTip(); return; }
  delete chartHover[c.id];
  const g = chartGeom[c.id];
  if (g && g.type === "line") drawChart(c.id, g.seriesList);
  if (g && g.type === "bars") drawBarChart(c.id, g.groups);
  hideChartTip();
}

function attachChartHover(c) {
  if (c._hoverBound) return;
  c._hoverBound = true;
  const move = (e) => {
    const g = chartGeom[c.id]; if (!g) return;
    const pt = e.touches ? e.touches[0] : e;
    if (!pt) return;
    const rect = c.getBoundingClientRect();
    const mx = (pt.clientX - rect.left) * (c.width / rect.width);
    const my = (pt.clientY - rect.top) * (c.height / rect.height);
    if (g.type === "line") {
      if (mx < g.L - 4 || mx > g.W - g.R + 4) { clearChartHover(c); return; }
      const ts = g.t0 + (mx - g.L) / (g.W - g.L - g.R) * (g.t1 - g.t0);
      let best = null;
      for (const s of g.seriesList) { const p = nearestPoint(s.points, ts); if (p && (best === null || Math.abs(p.ts - ts) < Math.abs(best - ts))) best = p.ts; }
      if (best === null) return;
      chartHover[c.id] = {ts: best};
      drawChart(c.id, g.seriesList);
      let html = `<div class="ct-t">${g.fmtT(best)}</div>`;
      for (const s of g.seriesList) { const p = nearestPoint(s.points, best); if (p) html += `<div class="ct-r"><span class="ct-dot" style="background:${s.color}"></span>${s.label}&nbsp;<b>${fmtKw(p[s.key])}</b></div>`; }
      showChartTip(html, pt.clientX, pt.clientY);
    } else if (g.type === "bars") {
      const n = g.groups.length, plotW = g.W - g.L - g.R;
      const gi = Math.floor((mx - g.L) / (plotW / n));
      if (gi < 0 || gi >= n || my < g.T - 6 || my > g.H - g.B + 6) { clearChartHover(c); return; }
      chartHover[c.id] = {gi};
      drawBarChart(c.id, g.groups);
      const gr = g.groups[gi];
      let html = `<div class="ct-t">${gr.tipTitle || gr.label}</div>`;
      for (const b of gr.bars) html += `<div class="ct-r"><span class="ct-dot" style="background:${b.color}"></span>${b.label}&nbsp;<b>${b.value === null || b.value === undefined ? "—" : fmtKwh(b.value, 2)}</b></div>`;
      if (gr.tipExtra) html += `<div class="ct-x">${gr.tipExtra}</div>`;
      showChartTip(html, pt.clientX, pt.clientY);
    }
  };
  c.addEventListener("mousemove", move);
  c.addEventListener("mouseleave", () => clearChartHover(c));
  c.addEventListener("touchmove", (e) => { move(e); if (e.cancelable) e.preventDefault(); }, {passive: false});
  c.addEventListener("touchend", () => clearChartHover(c));
}

function drawChart(canvasId, seriesList) {
  const c = $(canvasId); if (!c) return;
  const ctx = c.getContext("2d");
  const css = getComputedStyle(document.documentElement);
  const muted = css.getPropertyValue("--muted").trim() || "#888";
  const border = css.getPropertyValue("--border").trim() || "#ccc";
  ctx.clearRect(0, 0, c.width, c.height);
  ctx.font = "11px system-ui, sans-serif";
  const pts = seriesList.flatMap(s => s.points);
  if (pts.length < 2) { ctx.fillStyle = muted; ctx.fillText("Not enough data yet — history builds as the collector polls.", 12, 24); chartGeom[canvasId] = null; return; }
  const t0 = Math.min(...pts.map(p => p.ts)), t1 = Math.max(...pts.map(p => p.ts));
  let rawMax = 0;
  for (const s of seriesList) for (const p of s.points) rawMax = Math.max(rawMax, p[s.key] || 0);
  const steps = [0.5, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 50, 100];
  let maxV = steps.find(v => v >= rawMax) || Math.ceil(rawMax / 100) * 100;
  if (maxV <= 0) maxV = 1;
  const L = 46, R = 10, T = 18, B = 24, ticks = 4;
  const X = ts => L + (ts - t0) / Math.max(1, t1 - t0) * (c.width - L - R);
  const Y = v => c.height - B - v / maxV * (c.height - T - B);
  // y axis: gridlines + tick labels
  for (let i = 0; i <= ticks; i++) {
    const v = maxV * i / ticks, y = Y(v);
    ctx.strokeStyle = border; ctx.globalAlpha = i === 0 ? 1 : 0.45;
    ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(c.width - R, y); ctx.stroke(); ctx.globalAlpha = 1;
    ctx.fillStyle = muted; ctx.textAlign = "right";
    ctx.fillText(v >= 10 ? v.toFixed(0) : v.toFixed(v < 1 ? 2 : 1), L - 6, y + 4);
  }
  ctx.fillStyle = muted; ctx.textAlign = "left";
  ctx.fillText("kW", 8, 12);
  // x axis: 5 ticks, clock times for short spans, dates for long ones
  const spanH = (t1 - t0) / 3600;
  const fmtT = ts => spanH > 36 ? new Date(ts * 1000).toLocaleDateString([], {month: "short", day: "numeric"})
                    : spanH <= 0.05 ? new Date(ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit", second: "2-digit"})
                    : new Date(ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
  for (let i = 0; i <= 4; i++) {
    const ts = t0 + (t1 - t0) * i / 4, x = X(ts);
    ctx.strokeStyle = border; ctx.globalAlpha = 0.3;
    ctx.beginPath(); ctx.moveTo(x, T); ctx.lineTo(x, c.height - B); ctx.stroke(); ctx.globalAlpha = 1;
    ctx.fillStyle = muted;
    ctx.textAlign = i === 0 ? "left" : i === 4 ? "right" : "center";
    ctx.fillText(fmtT(ts), x, c.height - 8);
  }
  ctx.textAlign = "left";
  // series lines + legend along the top
  let lx = L + 4;
  for (const s of seriesList) {
    ctx.strokeStyle = s.color; ctx.lineWidth = 1.6; ctx.beginPath();
    s.points.forEach((p, i) => { const x = X(p.ts), y = Y(Math.max(0, p[s.key] || 0)); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
    ctx.stroke(); ctx.lineWidth = 1;
    ctx.fillStyle = s.color; ctx.fillText("— " + s.label, lx, 12);
    lx += ctx.measureText("— " + s.label).width + 18;
  }
  // register geometry for the hover crosshair + tooltip, and draw the
  // crosshair if the pointer is currently over this chart
  chartGeom[canvasId] = {type: "line", seriesList, t0, t1, maxV, L, R, T, B, W: c.width, H: c.height, fmtT};
  attachChartHover(c);
  const hv = chartHover[canvasId];
  if (hv && hv.ts !== undefined) {
    const hx = X(hv.ts);
    ctx.strokeStyle = muted; ctx.globalAlpha = 0.55;
    ctx.beginPath(); ctx.moveTo(hx, T); ctx.lineTo(hx, c.height - B); ctx.stroke(); ctx.globalAlpha = 1;
    for (const s of seriesList) {
      const p = nearestPoint(s.points, hv.ts);
      if (!p) continue;
      ctx.beginPath(); ctx.arc(X(p.ts), Y(Math.max(0, p[s.key] || 0)), 3.5, 0, Math.PI * 2);
      ctx.fillStyle = s.color; ctx.fill();
      ctx.strokeStyle = "#fff"; ctx.lineWidth = 1.2; ctx.stroke(); ctx.lineWidth = 1;
    }
  }
}

// grouped bar chart in the same visual style as drawChart; registers its
// geometry with the shared hover tooltip (values are kWh)
function drawBarChart(canvasId, groups) {
  const c = $(canvasId); if (!c) return;
  const ctx = c.getContext("2d");
  const css = getComputedStyle(document.documentElement);
  const muted = css.getPropertyValue("--muted").trim() || "#888";
  const border = css.getPropertyValue("--border").trim() || "#ccc";
  ctx.clearRect(0, 0, c.width, c.height);
  ctx.font = "11px system-ui, sans-serif";
  const vals = [];
  groups.forEach(g => g.bars.forEach(b => { if (b.value !== null && b.value !== undefined) vals.push(b.value); }));
  if (!vals.length) { ctx.fillStyle = muted; ctx.fillText("No data yet.", 12, 24); chartGeom[canvasId] = null; return; }
  const rawMax = Math.max(...vals);
  const steps = [1, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 30, 40, 50, 75, 100];
  const maxV = steps.find(v => v >= rawMax) || Math.ceil(rawMax / 100) * 100;
  const L = 46, R = 10, T = 18, B = 24, ticks = 4;
  const plotW = c.width - L - R, plotH = c.height - T - B;
  const Y = v => c.height - B - v / maxV * plotH;
  for (let i = 0; i <= ticks; i++) {
    const v = maxV * i / ticks, y = Y(v);
    ctx.strokeStyle = border; ctx.globalAlpha = i === 0 ? 1 : 0.45;
    ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(c.width - R, y); ctx.stroke(); ctx.globalAlpha = 1;
    ctx.fillStyle = muted; ctx.textAlign = "right";
    ctx.fillText(v >= 10 ? v.toFixed(0) : v.toFixed(v < 1 ? 2 : 1), L - 6, y + 4);
  }
  ctx.fillStyle = muted; ctx.textAlign = "left";
  ctx.fillText("kWh", 8, 12);
  const seen = [];
  groups.forEach(g => g.bars.forEach(b => { if (!seen.find(x => x.label === b.label)) seen.push(b); }));
  let lx = L + 4;
  for (const b of seen) { ctx.fillStyle = b.color; ctx.fillText("■ " + b.label, lx, 12); lx += ctx.measureText("■ " + b.label).width + 18; }
  const n = groups.length, slot = plotW / n;
  const per = groups[0].bars.length;
  const bw = Math.min(26, slot / (per + 1.4));
  groups.forEach((g, gi) => {
    const gx = L + gi * slot;
    if (chartHover[canvasId] && chartHover[canvasId].gi === gi) {
      ctx.fillStyle = "rgba(127,127,127,.14)";
      ctx.fillRect(gx + 1, T, slot - 2, plotH);
    }
    const totalW = bw * per + 4 * (per - 1);
    let bx = gx + (slot - totalW) / 2;
    g.bars.forEach(b => {
      if (b.value !== null && b.value !== undefined) {
        ctx.fillStyle = b.color;
        ctx.fillRect(bx, Y(b.value), bw, Math.max(1.5, c.height - B - Y(b.value)));
      }
      bx += bw + 4;
    });
    ctx.fillStyle = muted; ctx.textAlign = "center";
    ctx.fillText(g.label, gx + slot / 2, c.height - 8);
    ctx.textAlign = "left";
  });
  chartGeom[canvasId] = {type: "bars", groups, L, R, T, B, W: c.width, H: c.height};
  attachChartHover(c);
}

function drawOvChart(daySeries) {
  const nowS = Date.now() / 1000;
  let pts = daySeries, title = "Today — production vs consumption";
  if (ovDur === "hour") {
    const from = nowS - 3600;
    const srv = (daySeries || []).filter(p => p.ts >= from);
    const lastSrvTs = srv.length ? srv[srv.length - 1].ts : 0;
    pts = srv.concat(liveBuf.filter(p => p.ts >= from && p.ts > lastSrvTs));
    title = "Last hour — production vs consumption";
  } else if (ovDur === "minute") {
    pts = liveBuf.filter(p => p.ts >= nowS - 60);
    if (pts.length < 2) pts = (daySeries || []).filter(p => p.ts >= nowS - 60);
    title = "Last minute — production vs consumption";
  }
  const tEl = $("ovChartTitle"); if (tEl) tEl.textContent = title;
  drawChart("ovChart", [
    {label: "solar", color: "#e8a020", labelX: 36, key: "pv_kw", points: pts},
    {label: "home", color: "#3a7bd5", labelX: 96, key: "home_kw", points: pts}]);
}

async function refreshStatus() {
  const s = await getJSON("/api/status");
  applyStatus(s);
}
async function applyStatus(s) {
  window._lastStatus = s;
  SYS_CAP_KW = (s.system && s.system.capacity_kw) || 0;
  PANEL_W = (s.system && s.system.panel_w) || 0;
  SYS_EXPECTED = (s.system && s.system.expected_panels) || 0;
  const fv = $("footVer"); if (fv && s.version) fv.textContent = "v" + s.version;
  const L = s.live; lastLive = L;
  const pill = $("gwPill");
  if (!s.configured) {
    pill.textContent = "Gateway: not set up"; pill.className = "pill off";
    $("setupCard").classList.remove("hidden");
    if (s.host) $("setupHost").value = s.host;
  } else {
    $("setupCard").classList.add("hidden");
    pill.textContent = s.connected ? "Gateway: online" : "Gateway: offline";
    pill.className = "pill " + (s.connected ? "on" : "warn");
  }
  const sp = $("sensePill");
  if (sp) {
    const sn = s.sense || {};
    if (!sn.configured) { sp.textContent = "Sense: not set up"; sp.className = "pill off"; sp.title = "Add your Sense account in Settings"; }
    else if (sn.ok) { sp.textContent = "Sense: connected"; sp.className = "pill on"; sp.title = "Sense updated " + ago(sn.ts); }
    else { sp.textContent = "Sense: offline"; sp.className = "pill warn"; sp.title = sn.error || "Sense is not responding"; }
  }
  // banners
  const alerts = s.alerts || [];
  $("alertBadge").textContent = alerts.length;
  $("alertBadge").classList.toggle("hidden", !alerts.length);
  $("banners").innerHTML = alerts.map(a =>
    `<div class="banner ${a.severity}">⚠ <b>${a.rule.replaceAll("_", " ")}</b> — ${a.message} <span class="sub">(since ${new Date(a.since * 1000).toLocaleTimeString()})</span></div>`).join("");
  // dynamic tabs: Sense appears only when its info is saved, Forecast only
  // when a ZIP is saved; tab order comes from Settings
  const senseBtn = document.querySelector('#tabs .tab[data-view="sense"]');
  const fcBtn = document.querySelector('#tabs .tab[data-view="forecast"]');
  // fail-open: an older server that doesn't report these fields yet (page
  // refreshed before the restart) must not hide tabs
  const showSense = !s.sense ? true
    : (s.sense.has_info === undefined && s.sense.configured === undefined) ? true
    : !!(s.sense.has_info || s.sense.configured);
  const showFc = s.forecast_set === undefined ? true : !!s.forecast_set;
  if (senseBtn) senseBtn.classList.toggle("hidden", !showSense);
  if (fcBtn) fcBtn.classList.toggle("hidden", !showFc);
  if ((!showSense && curView === "sense") || (!showFc && curView === "forecast")) show("overview");
  if (s.tab_order && s.tab_order.length) applyTabOrder(s.tab_order);
  const ss = $("senseStatus");
  if (ss && s.sense) {
    const modeNote = s.sense.mode === "stream"
      ? (s.sense.stream_state === "live" ? " · live stream" : s.sense.stream_state === "error" ? " · stream error — using polling" : " · stream " + (s.sense.stream_state || "starting"))
      : " · polling";
    ss.textContent = !s.sense.configured ? "Sense status: not configured" + (s.sense.missing && s.sense.missing.length ? " — missing " + s.sense.missing.join(", ") : "")
      : s.sense.ok ? `Sense status: connected · home ${Math.round(s.sense.home_w)} W · solar ${Math.round(s.sense.solar_w)} W · updated ${ago(s.sense.ts)}${modeNote}`
      : "Sense status: " + (s.sense.error || s.sense.stream_error || "not connected");
  }
  const pn = $("pollNote");
  if (pn) pn.textContent = s.stream_clients
    ? "⚡ Streaming is active for Sense. PVS6 polling stays gentle: livedata at most every 15 minutes, device list hourly."
    : "PVS6 polling stays gentle even while this dashboard is open: livedata at most every 15 minutes, device list hourly. Sense still streams live.";
  if (!L) return;
  // overview (each value is displayed once per view — see the fusion panel, header, and today strip)
  $("hdPv").textContent = fmtKw(L.pv_kw);
  $("hdHome").textContent = fmtKw(L.home_kw);
  $("heroPv").textContent = fmtKw(L.pv_kw);
  $("heroSub").textContent = s.connected
    ? (L.grid_dir === "exporting" ? "Your home is running on sunlight — and sending the extra to the grid." : L.grid_dir === "importing" ? "Solar is helping, and the grid is covering the rest." : "Solar and grid are in balance right now.")
    : (L.pv_source === "sense"
      ? (L.home_source === "sense" ? "Gateway is not answering — solar and home readings are from Sense; panel data is last known." : "Gateway is not answering — solar reading is from Sense; panel data is last known.")
      : "Gateway is not answering right now — last known values shown.");
  const capDenom = SYS_CAP_KW > 0 ? SYS_CAP_KW : Math.max(L.pv_kw || 0, 0.1);
  const pct = Math.max(0, Math.min(100, (L.pv_kw / capDenom) * 100));
  $("gauge").style.setProperty("--p", pct.toFixed(1));
  $("gaugeVal").textContent = pct.toFixed(pct < 10 ? 1 : 0) + "%";
  document.querySelectorAll(".fv-solar").forEach(e => e.textContent = fmtKw(L.pv_kw));
  document.querySelectorAll(".fv-home").forEach(e => e.textContent = fmtKw(L.home_kw));
  document.querySelectorAll(".fv-grid").forEach(e => e.textContent = fmtKw(Math.abs(L.grid_kw)));
  const senseSrc = (s.sense && s.sense.stream_state) === "live" ? "SENSE · LIVE" : "SENSE";
  const fss = $("fSolarSrc");
  if (fss) fss.textContent = L.pv_source === "sense" ? senseSrc : "PVS6";
  const fhs = $("fHomeSrc");
  if (fhs) fhs.textContent = L.home_source === "sense" ? senseSrc : L.home_source === "unavailable" ? "—" : "PVS6";
  const fgs = $("fGridSrc");
  if (fgs) fgs.textContent = (L.home_source === "sense" || L.pv_source === "sense") ? "CALCULATED" : "PVS6 METER";
  document.querySelectorAll(".flowSvg").forEach(svg => {
    svg.classList.toggle("solar-on", L.pv_kw > 0.02);
    svg.classList.toggle("grid-on", Math.abs(L.grid_kw) > 0.02);
    svg.classList.toggle("exporting", L.grid_dir === "exporting");
  });
  const snTop = ((s.sense && s.sense.devices_detail) || []).filter(d => d.on && d.watts > 1).sort((a, b) => b.watts - a.watts)[0];
  const escName = (t) => String(t).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  document.querySelectorAll(".flowNote").forEach(e => e.innerHTML =
    (L.grid_dir === "exporting" ? `Solar is covering your home and exporting ${fmtKw(L.grid_kw)} to the grid.` :
    L.grid_dir === "importing" ? `The grid is supplying ${fmtKw(Math.abs(L.grid_kw))} right now.` :
    "Solar and grid are in balance right now.") +
    (snTop ? `<br>Biggest load right now: ${escName(snTop.name || "Unnamed device")}<br>Usage: ${Math.round(snTop.watts)} W (Sense)` : ""));
  $("ovLifetime").textContent = fmtKwh(L.pv_lifetime_kwh);
  const producing = (L.panels || []).filter(p => p.power_w > 5);
  const topPanel = (L.panels || []).slice().sort((a, b) => b.power_w - a.power_w)[0];
  $("ovPanels").textContent = `${producing.length} of ${(L.panels || []).length} producing`;
  $("ovPanelsSub").textContent = L.pv_source === "sense" ? "panel data last known from PVS6" : topPanel && topPanel.power_w > 5 ? `top right now: Panel ${(L.panels.indexOf(topPanel) + 1)} · ${topPanel.power_w} W` : "panels wake with the sun";
  $("ovGwCard").textContent = s.connected ? "Online" : "Offline";
  $("ovGwSub").textContent = `updated ${ago(s.last_success)} · ${s.last_latency_ms ?? "—"} ms · ${s.poll_count} polls`;
  // live view
  $("lvPv").textContent = fmtKw(L.pv_kw); $("lvPvLife").textContent = (L.pv_source === "sense" ? "via Sense fallback · " : "via PVS6 · ") + fmtKwh(L.pv_lifetime_kwh) + " lifetime";
  $("lvHome").textContent = fmtKw(L.home_kw);
  $("lvHomeLife").textContent = fmtKwh(L.home_lifetime_kwh) + " lifetime · " +
    (L.home_source === "sense" ? `via Sense (PVS6 reads ${fmtKw(L.pvs_home_kw)})` : "via PVS6");
  $("lvGrid").textContent = fmtKw(L.grid_kw); $("lvGridLife").textContent = fmtKwh(L.net_lifetime_kwh) + " lifetime net";
  $("lvGw").textContent = s.connected ? "Online" : "Offline";
  $("lvGwSub").textContent = `last update ${ago(s.last_success)} · ${s.last_latency_ms ?? "—"} ms · ${s.poll_count} polls`;
  $("lvPanelCount").textContent = L.panels.length;
  const pDenom = PANEL_W > 0 ? PANEL_W : Math.max(100, ...L.panels.map(p => p.power_w || 0));
  $("lvPanels").innerHTML = L.panels.map((p, i) =>
    `<div class="panel ${p.power_w > 5 ? "producing" : ""}"><div class="pnum">Panel ${i + 1}</div><div class="pw">${p.power_w} W</div><div class="plife">${p.lifetime_kwh !== null ? Number(p.lifetime_kwh).toLocaleString(undefined, {maximumFractionDigits: 1}) + " kWh" : "—"}</div><div class="bar"><span style="width:${Math.min(100, p.power_w / pDenom * 100)}%"></span></div><div class="pmeta">${p.state} · ${PANEL_W > 0 ? Math.round(p.power_w / PANEL_W * 100) + "% of " + PANEL_W + " W" : Math.round(p.power_w / pDenom * 100) + "% of today's best panel"}</div></div>`).join("");
  // today summary for overview cards
  const h = await getJSON("/api/history?period=day");
  $("heroToday").textContent = L.home_kw > 0.02 ? `solar is covering ${Math.min(999, Math.round(L.pv_kw / L.home_kw * 100))}% of your home's current load` : "your home is drawing almost nothing right now";
  // today strip (visible on every tab)
  $("tsProd").textContent = fmtKwh(h.summary.generated_kwh, 2);
  $("tsCons").textContent = fmtKwh(h.summary.consumed_kwh, 2);
  $("tsGrid").textContent = `${h.summary.import_kwh} in · ${h.summary.export_kwh} out`;
  $("tsPeak").textContent = h.summary.peak_kw ? `${fmtKw(h.summary.peak_kw)} at ${new Date(h.summary.peak_ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"})}` : "—";
  const directUse = Math.max(0, h.summary.generated_kwh - h.summary.export_kwh);
  $("tsSelf").textContent = h.summary.consumed_kwh > 0 ? Math.round(Math.min(100, directUse / h.summary.consumed_kwh * 100)) + "%" : "—";
  const tsRate = (window._lastStatus && window._lastStatus.sense && window._lastStatus.sense.billing && window._lastStatus.sense.billing.rate_usd) || 0;
  $("tsSave").textContent = tsRate ? "$" + (h.summary.generated_kwh * tsRate).toFixed(2) : "—";
  window._daySummary = h.summary;
  // keep a client-side live buffer (seeded once from today's history) so the
  // Hour and Minute chart windows have sub-poll resolution while the page is open
  const nowS = Date.now() / 1000;
  if (!liveBuf.length && h.series) liveBuf = h.series.filter(p => nowS - p.ts <= 3700).map(p => ({ts: p.ts, pv_kw: p.pv_kw, home_kw: p.home_kw}));
  const lastB = liveBuf[liveBuf.length - 1];
  if (!lastB || nowS - lastB.ts >= 0.9 || Math.abs(L.pv_kw - lastB.pv_kw) > 0.001 || Math.abs(L.home_kw - lastB.home_kw) > 0.001)
    liveBuf.push({ts: nowS, pv_kw: L.pv_kw, home_kw: L.home_kw});
  while (liveBuf.length && nowS - liveBuf[0].ts > 3700) liveBuf.shift();
  renderRail();
  drawOvChart(h.series);
  if (curView === "sense") renderSense(s);
  if (curView === "forecast") { if (Date.now() - fcFetched > 600000) refreshForecast(); else renderForecast(); }
  if (curView === "overview") { if (Date.now() - fcFetched > 600000) refreshForecast(); else renderOvForecast(); }
}

let lastHistSeries = [];
function drawHistoryVs() {
  const series = [];
  if ($("hShowProd").checked) series.push({label: "production", color: "#e8a020", labelX: 36, key: "pv_kw", points: lastHistSeries});
  if ($("hShowCons").checked) series.push({label: "consumption", color: "#3a7bd5", labelX: 130, key: "home_kw", points: lastHistSeries});
  if (!series.length) {
    const c = $("hVsChart"); if (!c) return;
    const ctx = c.getContext("2d");
    ctx.clearRect(0, 0, c.width, c.height);
    ctx.font = "11px system-ui, sans-serif";
    ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--muted").trim() || "#888";
    ctx.fillText("Both series are off — tick Production and/or Consumption above to show the graph.", 12, 24);
    chartGeom["hVsChart"] = null;
    return;
  }
  drawChart("hVsChart", series);
}
$("hShowProd").onchange = drawHistoryVs;
$("hShowCons").onchange = drawHistoryVs;

async function refreshHistory() {
  const h = await getJSON("/api/history?period=" + period);
  $("hGen").textContent = fmtKwh(h.summary.generated_kwh, 2);
  $("hCons").textContent = fmtKwh(h.summary.consumed_kwh, 2);
  $("hGrid").textContent = `${h.summary.import_kwh} in / ${h.summary.export_kwh} out`;
  $("hPeak").textContent = fmtKw(h.summary.peak_kw);
  $("hPeakTs").textContent = h.summary.peak_ts ? new Date(h.summary.peak_ts * 1000).toLocaleString() : "—";
  lastHistSeries = h.series || [];
  drawHistoryVs();
  $("dailyTable").innerHTML = `<table><tr><th>Date</th><th>Generated</th><th>Consumed</th><th>Peak</th></tr>` +
    h.daily.map(d => `<tr><td>${d.date}</td><td>${d.generated_kwh} kWh</td><td>${d.consumed_kwh} kWh</td><td>${fmtKw(d.peak_kw)}</td></tr>`).join("") + `</table>`;
}

async function refreshFva() {
  let d;
  try { d = await getJSON("/api/forecast-actual"); } catch (e) { return; }
  const rows = (d && d.rows) || [];
  const groups = rows.map(r => {
    const dt = new Date(r.date + "T12:00:00");
    let tipExtra = "";
    if (r.forecast_kwh !== null && r.forecast_kwh !== undefined && r.actual_kwh !== null && r.actual_kwh !== undefined && r.forecast_kwh > 0) {
      const diff = Math.round((r.actual_kwh - r.forecast_kwh) / r.forecast_kwh * 100);
      tipExtra = r.today ? `so far ${diff >= 0 ? "+" : ""}${diff}% vs the full-day forecast` : `actual ${diff >= 0 ? "+" : ""}${diff}% vs forecast`;
    } else if (r.forecast_kwh === null || r.forecast_kwh === undefined) {
      tipExtra = "no forecast was recorded for this day";
    }
    return {
      label: dt.toLocaleDateString([], {weekday: "short"}) + " " + dt.getDate(),
      tipTitle: dt.toLocaleDateString([], {weekday: "long", month: "long", day: "numeric"}) + (r.today ? " · today (actual so far)" : ""),
      tipExtra,
      bars: [{label: "forecast", color: "#a78bfa", value: r.forecast_kwh},
             {label: "actual", color: "#e8a020", value: r.actual_kwh}],
    };
  });
  drawBarChart("fvaChart", groups);
  const done = rows.filter(r => !r.today && r.forecast_kwh > 0 && r.actual_kwh !== null && r.actual_kwh !== undefined);
  const missing = rows.filter(r => r.forecast_kwh === null || r.forecast_kwh === undefined).length;
  let note = "";
  if (done.length) {
    const mae = done.reduce((a, r) => a + Math.abs(r.actual_kwh - r.forecast_kwh) / r.forecast_kwh, 0) / done.length * 100;
    note += `Over the ${done.length} completed day${done.length > 1 ? "s" : ""} with a recorded forecast, production landed within about ${mae.toFixed(0)}% of the forecast on average. `;
  }
  note += "Each day is graded against its day-ahead forecast when one was captured, otherwise the earliest forecast from that morning. ";
  if (missing) {
    const since = d.tracking_since ? new Date(d.tracking_since + "T12:00:00").toLocaleDateString([], {month: "long", day: "numeric"}) : "today";
    note += `Forecast recording began ${since} — ${missing} of these 10 days predate it and show actuals only; the comparison fills in day by day from here.`;
  } else {
    note += "All 10 days have a recorded forecast.";
  }
  const el = $("fvaNote"); if (el) el.textContent = note;
}
document.querySelectorAll("#periodSeg button").forEach(b => b.onclick = () => {
  period = b.dataset.period;
  document.querySelectorAll("#periodSeg button").forEach(x => x.classList.toggle("active", x === b));
  refreshHistory();
});
document.querySelectorAll("#ovSeg button").forEach(b => b.onclick = () => {
  ovDur = b.dataset.dur;
  document.querySelectorAll("#ovSeg button").forEach(x => x.classList.toggle("active", x === b));
  refreshStatus();
});
$("ovFcGo").onclick = () => show("forecast");
document.querySelectorAll("#fcSeg button").forEach(b => b.onclick = () => {
  fcDaySel = b.dataset.fcday;
  document.querySelectorAll("#fcSeg button").forEach(x => x.classList.toggle("active", x === b));
  renderForecast();
});
$("csvBtn").onclick = () => { window.location = "/api/export.csv"; };

// ---- fusion component hover rail ----
let railMode = "today";
function railData() {
  const s = window._lastStatus || {};
  const L = s.live || {};
  const d = window._daySummary || {};
  const sn = s.sense || {};
  const rate = (sn.billing && sn.billing.rate_usd) || 0;
  const devs = (sn.devices_detail || []).filter(x => x.on && x.watts > 1).sort((a, b) => b.watts - a.watts);
  const peakTxt = d.peak_kw ? `${fmtKw(d.peak_kw)} at ${new Date(d.peak_ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"})}` : "—";
  const modes = {
    today: {k: "SYSTEM AT A GLANCE", t: s.connected ? "All systems reporting" : "Gateway unreachable", rows: [
      ["Panels", `${(L.panels || []).length} reporting · ${(L.panels || []).filter(p => p.power_w > 5).length} producing`],
      ["Gateway", `${s.connected ? "Online" : "Offline"} · ${s.last_latency_ms ?? "—"} ms · ${s.poll_count ?? "—"} polls`],
      ["Sense", sn.ok ? `Connected · biggest load ${devs[0] ? devs[0].name + " " + Math.round(devs[0].watts) + " W" : "—"}` : sn.configured ? "Offline" : "Not set up"],
      ["Last update", s.last_success ? new Date(s.last_success * 1000).toLocaleTimeString() : "—"],
      ["Active alerts", (s.alerts || []).length ? `${s.alerts.length} — ${(s.alerts[0] || {}).type || ""}` : "None"]]},
    solar: {k: "SOLAR — LIVE DETAIL", t: fmtKw(L.pv_kw) + " right now", rows: [
      ["Measured by", L.pv_source === "sense" ? "Sense monitor (gateway fallback)" : "PVS6 gateway"],
      ["Capacity", SYS_CAP_KW > 0 ? (L.pv_kw / SYS_CAP_KW * 100).toFixed(1) + "% of " + SYS_CAP_KW + " kW" : "— (set system size in Settings)"],
      ["Produced today", fmtKwh(d.generated_kwh, 2)], ["Peak today", peakTxt],
      ["Panels reporting", SYS_EXPECTED > 0 ? `${(L.panels || []).length} of ${SYS_EXPECTED}` : `${(L.panels || []).length} reporting`],
      ["Est. value today", rate && d.generated_kwh ? "$" + (d.generated_kwh * rate).toFixed(2) : "—"],
      ["Lifetime", fmtKwh(L.pv_lifetime_kwh, 0)]]},
    home: {k: "HOME — LIVE DETAIL", t: fmtKw(L.home_kw) + " right now", rows: [
      ["Measured by", L.home_source === "sense" ? "Sense monitor" : "PVS6 meters"],
      ["Consumed today", fmtKwh(d.consumed_kwh, 2)],
      ["Biggest load", devs[0] ? `${devs[0].name} · ${Math.round(devs[0].watts)} W` : "—"],
      ["Also running", devs.slice(1, 3).map(x => `${x.name} ${Math.round(x.watts)} W`).join(" · ") || "—"],
      ["PVS6 reads", L.pvs_home_kw !== undefined && L.pvs_home_kw !== null ? fmtKw(L.pvs_home_kw) : "—"]]},
    grid: {k: "GRID — LIVE DETAIL", t: (L.grid_dir === "exporting" ? "Exporting " : L.grid_dir === "importing" ? "Importing " : "Balanced · ") + fmtKw(Math.abs(L.grid_kw || 0)), rows: [
      ["Direction", L.grid_dir || "—"],
      ["Imported today", fmtKwh(d.import_kwh, 2)], ["Exported today", fmtKwh(d.export_kwh, 2)],
      ["Net today", fmtKwh(d.net_grid_kwh, 2)], ["Lifetime net", fmtKwh(L.net_lifetime_kwh, 0)]]}
  };
  return modes[railMode] || modes.today;
}
function renderRail() {
  if (!$("fusionRail") || !window._lastStatus) return;
  const m = railData();
  $("railKicker").textContent = m.k;
  $("railTitle").textContent = m.t;
  $("railRows").innerHTML = m.rows.map(r => `<div class="rail-row"><span>${r[0]}</span><b>${r[1]}</b></div>`).join("");
}
document.querySelectorAll(".fnode").forEach(g => {
  const set = () => { railMode = g.dataset.node; renderRail(); document.querySelectorAll(".fnode").forEach(x => x.classList.toggle("hot", x === g)); };
  g.addEventListener("mouseenter", set);
  g.addEventListener("click", set);
});
{ const fc = $("fusionCard"); if (fc) fc.addEventListener("mouseleave", () => { railMode = "today"; renderRail(); document.querySelectorAll(".fnode").forEach(x => x.classList.remove("hot")); }); }

let fcDaySel = "today", fcData = null, fcFetched = 0, fcActual = [];
async function refreshForecast() {
  try { fcData = await getJSON("/api/forecast"); fcFetched = Date.now(); } catch (e) { fcData = {ok: false, message: "Forecast unavailable right now."}; }
  try { const h = await getJSON("/api/history?period=day"); fcActual = h.series || []; } catch (e) {}
  renderForecast();
  renderOvForecast();
}
function renderOvForecast() {
  const strip = $("fcStrip");
  if (!strip) return;
  const f = fcData;
  if (!f || f.error === "no_zip") { strip.classList.add("hidden"); return; }
  strip.classList.remove("hidden");
  if (!f.ok) {
    $("fsToday").textContent = "—"; $("fsNow").textContent = "—"; $("fsTmrw").textContent = "—";
    $("fsTodaySub").textContent = "—"; $("fsNowSub").textContent = "—"; $("fsTmrwSub").textContent = "—";
    $("fsBar").style.width = "0%";
    $("fsNote").textContent = f.message || "Forecast unavailable right now.";
    return;
  }
  const d = new Date();
  const tStr = d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
  const days = f.days || [];
  const ti = Math.max(0, days.findIndex(x => x.date === tStr));
  const today = days[ti], tmrw = days[ti + 1];
  const produced = window._daySummary ? window._daySummary.generated_kwh : null;
  const timeOf = ts => ts ? new Date(ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}) : "—";
  $("fsToday").textContent = today ? fmtKwh(today.total_kwh, 2) : "—";
  const pct = (today && produced !== null && today.total_kwh > 0) ? Math.min(100, Math.round(produced / today.total_kwh * 100)) : 0;
  $("fsBar").style.width = pct + "%";
  $("fsTodaySub").textContent = today ? (produced !== null ? `produced so far ${fmtKwh(produced, 2)} · ${pct}% of expected` : `peak ${fmtKw(today.peak_w / 1000)} at ${timeOf(today.peak_ts)}`) : "—";
  $("fsNow").textContent = (f.expected_now_w !== null && f.expected_now_w !== undefined) ? fmtKw(f.expected_now_w / 1000) : "—";
  $("fsNowSub").textContent = lastLive ? `actual now ${fmtKw(lastLive.pv_kw)}` : "—";
  $("fsTmrw").textContent = tmrw ? fmtKwh(tmrw.total_kwh, 2) : "—";
  $("fsTmrwSub").textContent = tmrw ? `peak ${fmtKw(tmrw.peak_w / 1000)} at ${timeOf(tmrw.peak_ts)}` : "—";
  $("fsNote").textContent = `Forecast by Forecast.Solar for ${f.place || f.zip}` + (f.stale ? " · showing the last successful forecast (refresh failed)" : "") + ".";
}
function renderForecast() {
  const f = fcData;
  if (!f) return;
  const tStr = (() => { const d = new Date(); return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0"); })();
  const timeOf = ts => ts ? new Date(ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}) : "—";
  if (!f.ok) {
    $("fcToday").textContent = "—"; $("fcTmrw").textContent = "—"; $("fcNow").textContent = "—"; $("fcRemain").textContent = "—";
    $("fcTodaySub").textContent = f.message || "Forecast unavailable.";
    $("fcTmrwSub").textContent = "—"; $("fcNowSub").textContent = "—";
    $("fcHours").innerHTML = "";
    $("fcChartCard").classList.remove("hidden"); $("fcHoursCard").classList.remove("hidden"); $("fcBarsCard").classList.add("hidden");
    drawChart("fcChart", [{label: "expected", color: "#a78bfa", labelX: 36, key: "pv_kw", points: []}]);
    return;
  }
  const days = f.days || [];
  const ti = Math.max(0, days.findIndex(d => d.date === tStr));
  const today = days[ti], tmrw = days[ti + 1];
  const produced = window._daySummary ? window._daySummary.generated_kwh : null;
  $("fcToday").textContent = today ? fmtKwh(today.total_kwh, 2) : "—";
  $("fcTodaySub").textContent = today ? `peak ${fmtKw(today.peak_w / 1000)} at ${timeOf(today.peak_ts)}` + (produced !== null ? ` · produced so far ${fmtKwh(produced, 2)}` : "") : "—";
  $("fcTmrw").textContent = tmrw ? fmtKwh(tmrw.total_kwh, 2) : "—";
  $("fcTmrwSub").textContent = tmrw ? `peak ${fmtKw(tmrw.peak_w / 1000)} at ${timeOf(tmrw.peak_ts)}` : "—";
  $("fcNow").textContent = f.expected_now_w !== null && f.expected_now_w !== undefined ? fmtKw(f.expected_now_w / 1000) : "—";
  $("fcNowSub").textContent = lastLive ? `actual now ${fmtKw(lastLive.pv_kw)}` : "—";
  $("fcRemain").textContent = f.remaining_today_kwh !== null && f.remaining_today_kwh !== undefined ? fmtKwh(f.remaining_today_kwh, 2) : "—";
  const mode = fcDaySel;
  $("fcChartCard").classList.toggle("hidden", mode !== "today");
  $("fcHoursCard").classList.toggle("hidden", mode !== "today");
  $("fcBarsCard").classList.toggle("hidden", mode === "today");
  if (mode === "today") {
    const day = today;
    $("fcChartTitle").textContent = day ? `Today (${f.place || f.zip}) — expected production` : "Forecast";
    const pts = day ? day.points.map(p => ({ts: p.ts, pv_kw: p.w / 1000})) : [];
    const series = [{label: "expected", color: "#a78bfa", labelX: 36, key: "pv_kw", points: pts}];
    if (fcActual.length) series.push({label: "actual", color: "#e8a020", labelX: 106, key: "pv_kw", points: fcActual});
    drawChart("fcChart", series);
    $("fcHours").innerHTML = day ? `<table><tr><th>Time</th><th>Expected power</th><th>Energy</th></tr>` +
      day.points.filter(p => p.w > 0).map(p => `<tr><td>${timeOf(p.ts)}</td><td>${fmtKw(p.w / 1000)}</td><td>${p.wh !== null && p.wh !== undefined ? fmtKwh(p.wh / 1000, 2) : "—"}</td></tr>`).join("") + `</table>` : "";
  } else {
    renderFcBars(f, mode, tStr);
  }
  if (f.stale) $("fcTodaySub").textContent += " · showing the last successful forecast (refresh failed)";
}
function fcBarRow(label, kwh, maxKwh, color, tag) {
  const pct = kwh ? Math.max(2, Math.round(kwh / maxKwh * 100)) : 0;
  return `<div style="display:flex;align-items:center;gap:10px;margin:5px 0">
    <div class="sub" style="width:112px;flex:none">${label}</div>
    <div style="flex:1;background:var(--input);border-radius:6px;height:16px;overflow:hidden"><div style="height:100%;width:${pct}%;background:${color}"></div></div>
    <div style="width:132px;flex:none;text-align:right">${kwh !== null && kwh !== undefined ? fmtKwh(kwh, 1) : "—"}${tag ? ` <span class="sub">${tag}</span>` : ""}</div></div>`;
}
function renderFcBars(f, mode, tStr) {
  const dayLabel = (ds, style) => new Date(ds + "T12:00:00").toLocaleDateString([], style);
  if (mode === "week") {
    $("fcBarsTitle").textContent = "This week — expected production by day";
    const wk = f.week || [];
    if (!wk.length) { $("fcBars").innerHTML = `<p class="note">Week estimate unavailable right now — the radiation forecast service didn't answer. Today and tomorrow above are still live.</p>`; $("fcBarsNote").textContent = ""; return; }
    const mx = Math.max(...wk.map(d => d.kwh || 0), 1);
    $("fcBars").innerHTML = wk.map(d => fcBarRow(
      dayLabel(d.date, {weekday: "short", month: "short", day: "numeric"}) + (d.date === tStr ? " · today" : ""),
      d.kwh, mx, d.source === "solar" ? "#a78bfa" : "rgba(167,139,250,.45)",
      d.source === "solar" ? "" : "est.")).join("");
    const tot = wk.reduce((a, d) => a + (d.kwh || 0), 0);
    $("fcBarsNote").textContent = `Week total ≈ ${fmtKwh(tot, 1)}. Today and tomorrow are Forecast.Solar's own estimates; later days are estimated from Open-Meteo's radiation forecast for your ZIP with a typical system efficiency applied — expect those to be rougher.`;
    return;
  }
  $("fcBarsTitle").textContent = "This month — actual + expected production by day";
  const mo = f.month;
  if (!mo || !mo.days) { $("fcBars").innerHTML = `<p class="note">Month estimate unavailable right now — the radiation forecast service didn't answer.</p>`; $("fcBarsNote").textContent = ""; return; }
  const mx = Math.max(...mo.days.map(d => d.kwh || 0), 1);
  const colors = {actual: "#e8a020", forecast: "#a78bfa", estimate: "rgba(167,139,250,.45)", typical: "#565d66", nodata: "#565d66"};
  $("fcBars").innerHTML = mo.days.map(d => fcBarRow(
    dayLabel(d.date, {month: "short", day: "numeric"}) + (d.date === tStr ? " · today" : ""),
    d.kwh, mx, colors[d.kind] || "#a78bfa",
    d.kind === "typical" ? "typical" : d.kind === "estimate" ? "est." : "")).join("");
  $("fcBarsNote").textContent = `Month total ≈ ${fmtKwh(mo.total_kwh, 1)} — actual so far ${fmtKwh(mo.actual_kwh, 1)} (amber, from your history) + forecast ${fmtKwh(mo.forecast_kwh, 1)} (violet) + ${fmtKwh(mo.typical_kwh, 1)} for days past the 16-day weather horizon, filled with a typical day (gray) — those are placeholders, not forecasts.`;
}

let snExtra = {peakW: null, peakTs: null, pvsTodayKwh: null};
async function refreshSense() {
  const s = await getJSON("/api/status");
  try {
    const h = await getJSON("/api/history?period=day");
    const pts = (h.series || []).filter(p => p.home_kw !== null && p.home_kw !== undefined);
    if (pts.length) { const pk = pts.reduce((a, b) => (b.home_kw > a.home_kw ? b : a)); snExtra.peakW = pk.home_kw; snExtra.peakTs = pk.ts; }
    if (h.summary) snExtra.pvsTodayKwh = h.summary.generated_kwh;
  } catch (e) {}
  renderSense(s);
  refreshAudit();
}
function renderSense(s) {
  const n = s.sense || {};
  $("snStatus").textContent = !n.configured ? "Not configured" : n.ok ? (n.mode === "stream" && n.stream_state === "live" ? "Connected · live stream" : "Connected") : "Not connected";
  $("snUpdated").textContent = !n.configured ? "Add your Sense account in Settings" : n.ok ? "updated " + ago(n.ts) : (n.error || "—");
  $("snHome").textContent = (n.home_w !== null && n.home_w !== undefined) ? fmtKw(n.home_w / 1000) : "—";
  $("snHomeSub").textContent = s.live ? `PVS6 estimate for comparison: ${fmtKw(s.live.pvs_home_kw !== undefined ? s.live.pvs_home_kw : s.live.home_kw)}` : "—";
  $("snSolar").textContent = n.solar_w ? fmtKw(n.solar_w / 1000) : "0 W";
  $("snPq").textContent = (n.voltage && n.voltage.length ? n.voltage.map(v => Math.round(v) + " V").join(" · ") : "—") + (n.hz ? ` · ${Number(n.hz).toFixed(1)} Hz` : "");
  const devs = n.devices_detail || [];
  const running = devs.filter(d => d.on && d.watts > 1);
  const idle = devs.filter(d => !(d.on && d.watts > 1));
  const total = n.home_w || 0;
  $("snRunning").innerHTML = running.length ? running.map(d =>
    `<div class="panel producing"><div class="pnum">${d.name || "Unnamed device"}</div><div class="pw">${Math.round(d.watts)} W</div><div class="bar"><span style="width:${total ? Math.min(100, d.watts / total * 100) : 0}%"></span></div><div class="pmeta">${total ? Math.round(d.watts / total * 100) : 0}% of home load</div></div>`).join("")
    : `<p class="sub">${n.configured ? "Sense doesn't see any identified appliance running right now." : "Sense isn't connected yet — set it up in Settings."}</p>`;
  const named = running.reduce((a, d) => a + d.watts, 0);
  $("snRemainder").textContent = (n.ok && total) ? `Identified appliances: ${Math.round(named)} W of ${Math.round(total)} W — the remaining ${Math.round(total - named)} W is Sense's “Other / Always On” (loads it hasn't identified individually).` : "";
  $("snIdle").textContent = idle.length ? idle.map(d => d.name || "Unnamed device").join(" · ") : "—";
  const nowMap = {};
  devs.forEach(dv => { nowMap[dv.name] = dv.on ? Math.round(dv.watts) + " W" : "off"; });
  // ---- peak, always-on, costs, billing, grid accounting, hourly, power quality ----
  const rate = (n.billing && n.billing.rate_usd) || 0;
  $("snPeak").textContent = (snExtra.peakW !== null && snExtra.peakW !== undefined) ? fmtKw(snExtra.peakW) : "—";
  $("snPeakSub").textContent = snExtra.peakTs ? "at " + new Date(snExtra.peakTs * 1000).toLocaleTimeString() + " · highest home draw today" : "highest home draw today";
  const ao = devs.find(d => (d.name || "").toLowerCase() === "always on");
  const aoP = (n.devices_periods || {})["Always On"] || {};
  $("snAlways").textContent = ao ? Math.round(ao.watts) + " W" : "—";
  $("snAlwaysSub").textContent = (aoP.month !== undefined && rate) ? `≈ ${aoP.month} kWh this month · $${(aoP.month * rate).toFixed(2)} of always-on load` : "Sense's Always On category";
  const per = n.devices_periods || {};
  const names = Object.keys(per);
  $("snCosts").innerHTML = names.length ? `<table><tr><th>Appliance</th><th>Now</th><th>Today</th><th>Week</th><th>Month</th><th>Cycle</th><th>Month cost</th></tr>` +
    names.sort((a, b) => (per[b].month || 0) - (per[a].month || 0)).map(nm => { const r = per[nm]; return `<tr><td>${nm}</td><td>${nowMap[nm] ?? "—"}</td><td>${r.day ?? "—"} kWh</td><td>${r.week ?? "—"}</td><td>${r.month ?? "—"}</td><td>${r.cycle ?? "—"}</td><td>${rate && r.month ? "$" + (r.month * rate).toFixed(2) : "—"}</td></tr>`; }).join("") + `</table>` +
    ((n.daily_usage_kwh !== null && n.daily_usage_kwh !== undefined) ? `<p class="note">Sense totals today: ${n.daily_usage_kwh} kWh used${n.daily_production_kwh ? ` · ${n.daily_production_kwh} kWh solar (Sense)` : ""}</p>` : "")
    : `<p class="sub">Costs appear after Sense trend data loads. Set your $/kWh rate in Settings → Billing &amp; costs.</p>`;
  const cyc = (n.periods || {}).cycle || {};
  const fixed = (n.billing && n.billing.fixed_charges_usd) || 0;
  const startDay = Math.min(28, Math.max(1, (n.billing && n.billing.cycle_start_day) || 1));
  if (cyc.consumption !== null && cyc.consumption !== undefined && rate) {
    const nowD = new Date();
    let cs = new Date(nowD.getFullYear(), nowD.getMonth(), startDay);
    if (nowD.getDate() < startDay) cs = new Date(nowD.getFullYear(), nowD.getMonth() - 1, startDay);
    const next = new Date(cs.getFullYear(), cs.getMonth() + 1, startDay);
    const elapsed = Math.max(1, Math.round((new Date(nowD.getFullYear(), nowD.getMonth(), nowD.getDate()) - new Date(cs.getFullYear(), cs.getMonth(), cs.getDate())) / 86400000) + 1);
    const totalDays = Math.round((next - cs) / 86400000);
    const proj = cyc.consumption / elapsed * totalDays;
    $("snBill").innerHTML = `<p class="sub">Cycle started ${cs.toLocaleDateString()} · day ${elapsed} of ${totalDays}</p>` +
      `<p><b>${cyc.consumption} kWh</b> used so far (Sense) · estimated bill so far <b>$${(cyc.consumption * rate + fixed).toFixed(2)}</b> <span class="sub">(energy $${(cyc.consumption * rate).toFixed(2)} + fixed $${fixed.toFixed(2)})</span></p>` +
      `<p class="sub">Projected: ≈ ${proj.toFixed(0)} kWh by cycle end → ≈ <b>$${(proj * rate + fixed).toFixed(2)}</b>. Assumes the rest of the cycle looks like the days so far; doesn't model net-metering rollover credits.</p>`;
  } else $("snBill").innerHTML = `<p class="sub">Billing cycle data appears after Sense trend data loads (and needs a $/kWh rate in Settings → Billing &amp; costs).</p>`;
  const P = n.periods || {};
  const prow = (lbl, r) => r ? `<tr><td>${lbl}</td><td>${r.consumption ?? "—"}</td><td>${r.from_grid ?? "—"}</td><td>${r.to_grid ?? "—"}</td><td>${r.solar_powered !== null && r.solar_powered !== undefined ? Number(r.solar_powered).toFixed(0) + "%" : "—"}</td></tr>` : "";
  $("snGrid").innerHTML = (P.day || P.week || P.month) ? `<table><tr><th>Period</th><th>Used (kWh)</th><th>From grid</th><th>To grid</th><th>Solar powered</th></tr>` + prow("Today", P.day) + prow("Week", P.week) + prow("Month", P.month) + prow("Cycle", P.cycle) + `</table>` : `<p class="sub">Sense grid accounting appears after trend data loads (the full picture needs Sense solar CTs).</p>`;
  if (n.daily_production_kwh && snExtra.pvsTodayKwh) {
    const dd = Math.abs(n.daily_production_kwh - snExtra.pvsTodayKwh);
    const pctd = Math.round(dd / snExtra.pvsTodayKwh * 100);
    $("snCross").textContent = `Cross-check today: Sense solar ${n.daily_production_kwh} kWh vs PVS6 ${snExtra.pvsTodayKwh} kWh — ${pctd}% apart${pctd > 25 ? " — that's a big gap; worth checking CTs/meters." : " — the two systems roughly agree."}`;
  } else $("snCross").textContent = "";
  const hh = n.hourly_today || [];
  const hmax = Math.max(0.01, ...hh.map(x => x.total_kwh));
  $("snHourly").innerHTML = hh.length ? `<div style="display:flex;gap:6px"><div class="sub" style="display:flex;flex-direction:column;justify-content:space-between;height:96px;text-align:right;min-width:34px"><span>${hmax.toFixed(2)}</span><span>${(hmax / 2).toFixed(2)}</span><span>0</span></div><div style="flex:1"><div style="display:flex;align-items:flex-end;gap:3px;height:90px;border-bottom:1px solid var(--border);background:repeating-linear-gradient(to top, transparent 0 29px, rgba(136,136,136,0.25) 29px 30px)">` + hh.map(x => `<div title="${x.hour}: ${x.total_kwh} kWh — ${Object.entries(x.devices).map(([k, v]) => `${k} ${v} kWh`).join(", ") || "no identified devices"}" style="flex:1;background:#3a7bd5;border-radius:3px 3px 0 0;height:${Math.max(3, x.total_kwh / hmax * 100)}%"></div>`).join("") + `</div><div style="display:flex;gap:3px">` + hh.map((x, i) => `<span class="sub" style="flex:1;text-align:center">${(i % 3 === 0 || hh.length <= 8) ? x.hour.slice(0, 2) : ""}</span>`).join("") + `</div><div class="sub">kWh per hour · hour of day</div></div></div>` : `<p class="sub">Hourly bars build up from live Sense samples — check back after the dashboard has been running a while.</p>`;
  const pq = n.pq_events || [];
  $("snPqLog").innerHTML = pq.length ? pq.map(e => `<div class="logline"><span class="sub">${new Date(e.ts * 1000).toLocaleString()}</span> ${e.detail}</div>`).join("") : `<p class="sub">No power-quality events logged. Voltage or frequency outside ~114–126 V / 59.5–60.5 Hz gets recorded here (at most one event per 30 minutes).</p>`;
}
$("snCsv").onclick = () => {
  const n = (window._lastStatus && window._lastStatus.sense) || {};
  const per = n.devices_periods || {};
  const rows = [["appliance", "watts_now", "on", "today_kwh", "week_kwh", "month_kwh", "cycle_kwh"]];
  (n.devices_detail || []).forEach(d => { const r = per[d.name] || {}; rows.push([d.name, d.watts, d.on ? "on" : "off", r.day ?? "", r.week ?? "", r.month ?? "", r.cycle ?? ""]); });
  const blob = new Blob([rows.map(r => r.join(",")).join("\n")], {type: "text/csv"});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "sense-appliances.csv"; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
};

// ---- Sense audit (v2.8) ----
const auEsc = (t) => String(t ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
let auData = null, auFetched = 0;
async function refreshAudit(force) {
  if (!force && auData && Date.now() - auFetched < 60000) { renderAudit(); return; }
  let d;
  try { d = await getJSON("/api/sense-audit"); }
  catch (e) { d = null; }
  if (!d || d.error === "not found") {
    const el = $("auSummary");
    if (el) el.innerHTML = `<p class="sub">The audit needs the v2.8 server — it loads on the next dashboard restart (Ctrl+C in the server window, relaunch start.command). The rest of this page works as before.</p>`;
    const t = $("auTable"); if (t) t.innerHTML = "";
    const c = $("auChecklist"); if (c) c.innerHTML = "";
    return;
  }
  auData = d; auFetched = Date.now();
  renderAudit();
}
function renderAudit() {
  const d = auData; if (!d) return;
  const sum = $("auSummary"), tbl = $("auTable"), chk = $("auChecklist");
  if (!sum || !tbl || !chk) return;
  if (!d.ok) { sum.innerHTML = `<p class="sub">${auEsc(d.message || "Audit unavailable.")}</p>`; tbl.innerHTML = ""; chk.innerHTML = ""; return; }
  const chip = (label, val, warn) => `<div class="au-chip${warn ? " warn" : ""}"><b>${auEsc(val)}</b><span>${auEsc(label)}</span></div>`;
  sum.innerHTML =
    chip("identified this month", d.identified_pct !== null && d.identified_pct !== undefined ? d.identified_pct + "%" : "—") +
    chip("Other (unidentified)", (d.other_pct ?? "—") + "%" + (d.other_month_kwh ? ` · ${d.other_month_kwh} kWh` : ""), (d.other_pct || 0) >= 20) +
    chip("Always On", (d.always_on_pct ?? "—") + "%" + (d.always_on_month_kwh ? ` · ${d.always_on_month_kwh} kWh` : ""), (d.always_on_pct || 0) >= 15) +
    chip("devices detected", d.device_count ?? "—") +
    chip("generic names", d.generic_count ?? 0, (d.generic_count || 0) > 0) +
    chip("ghosts (no use this month)", d.ghost_count ?? 0, (d.ghost_count || 0) > 0);
  const acts = ["", "rename in Sense app", "merge in Sense app", "delete in Sense app", "report 'device is not on'", "add smart plug", "add dedicated circuit", "keep watching"];
  tbl.innerHTML = `<table><tr><th>Device (Sense name)</th><th>Now</th><th>Month</th><th>Share</th><th>Likely identity — from its signature</th><th>Flags</th><th>Your label (this dashboard only)</th></tr>` +
    (d.devices || []).map(r => {
      const lab = r.label || {};
      return `<tr>
      <td><b>${auEsc(r.name || "Unnamed")}</b>${r.merged_count ? `<div class="sub">${r.merged_count} merged component(s)</div>` : ""}${lab.label ? `<div class="au-yours">Yours: ${auEsc(lab.label)}${lab.verified ? " ✓ verified" : ""}</div>` : ""}</td>
      <td>${r.on ? Math.round(r.watts) + " W" : "off"}</td>
      <td>${r.month_kwh ?? "—"} kWh${r.month_cost !== null && r.month_cost !== undefined ? `<div class="sub">$${Number(r.month_cost).toFixed(2)}</div>` : ""}</td>
      <td>${r.share_pct !== null && r.share_pct !== undefined ? r.share_pct + "%" : "—"}</td>
      <td><b>${auEsc((r.guess || {}).guess || "—")}</b><div class="sub">${auEsc((r.guess || {}).basis || "")} · confidence: ${auEsc((r.guess || {}).confidence || "low")}</div></td>
      <td>${(r.flags || []).map(f => `<span class="au-flag ${f.severity}" title="${auEsc(f.advice)}">${auEsc(f.label)}</span>`).join("") || '<span class="sub">—</span>'}</td>
      <td><div class="au-edit">
        <input type="text" class="au-lab" data-key="${auEsc(r.key)}" placeholder="e.g. Basement freezer" value="${auEsc(lab.label || "")}">
        <select class="au-act" data-key="${auEsc(r.key)}">${acts.map(a => `<option value="${auEsc(a)}" ${a === (lab.action || "") ? "selected" : ""}>${auEsc(a || "no action")}</option>`).join("")}</select>
        <label class="au-ver"><input type="checkbox" class="au-verified" data-key="${auEsc(r.key)}" ${lab.verified ? "checked" : ""}> verified</label>
        <button class="secondary au-save" data-key="${auEsc(r.key)}" data-name="${auEsc(r.name)}">Save</button>
        <span class="au-saved sub" data-key="${auEsc(r.key)}"></span>
      </div></td></tr>`;
    }).join("") + `</table>
    <p class="note">Hover a flag for what to do about it. Guesses are hypotheses from wattage, Sense's category and usage — verify with the live ID test before renaming in the Sense app.${d.raw_count ? "" : " (Sense's raw device list wasn't available this time, so merged-component info may be missing.)"}</p>`;
  tbl.querySelectorAll(".au-save").forEach(b => b.onclick = async () => {
    const k = b.dataset.key;
    const q = (sel) => tbl.querySelector(`${sel}[data-key="${CSS.escape(k)}"]`);
    const body = {key: k, sense_name: b.dataset.name,
      label: q(".au-lab") ? q(".au-lab").value.trim() : "",
      action: q(".au-act") ? q(".au-act").value : "",
      verified: q(".au-verified") ? q(".au-verified").checked : false, notes: ""};
    const r = await postJSON("/api/sense-audit/label", body);
    const s = q(".au-saved"); if (s) s.textContent = r.ok ? "saved ✓" : "save failed";
    auFetched = 0;
    if (r.ok) setTimeout(() => refreshAudit(true), 600);
  });
  chk.innerHTML = (d.checklist && d.checklist.length)
    ? d.checklist.map(c => `<div class="au-check"><span class="au-flag ${c.severity}">${c.severity === "warn" ? "fix" : "review"}</span> <b>${auEsc(c.device)}</b> — ${auEsc(c.action)}<div class="sub">${auEsc(c.advice)}</div></div>`).join("")
    : `<p class="sub">Nothing flagged — every detected device has a specific name, recent usage, and no merge candidates. The remaining lever is your Other / Always On share above.</p>`;
}
{ const b = $("auRefresh"); if (b) b.onclick = async () => { b.textContent = "Refreshing…"; try { auData = await postJSON("/api/sense-audit/refresh"); auFetched = Date.now(); renderAudit(); } catch (e) { refreshAudit(true); } b.textContent = "↻ Refresh audit"; }; }

// live ID test: watch the Sense home total from the live stream, log step changes
const auLive = {on: false, timer: null, samples: [], base: null, lastEventW: null, stable: 0};
function auBandGuess(w) {
  const a = Math.abs(w);
  if (a >= 3200) return "dryer heat / oven / water heater / EV charging range";
  if (a >= 1800) return "oven element / AC compressor / pool pump / high space heater range";
  if (a >= 900) return "microwave / toaster oven / coffee maker / hair dryer / heater range";
  if (a >= 450) return "dishwasher / washer / window AC range";
  if (a >= 180) return "TV / desktop PC / large fridge / washer motor range";
  if (a >= 70) return "fridge or freezer compressor / fan / lights range";
  if (a >= 15) return "lights / network gear / electronics range";
  return "standby-sized load";
}
function auLiveLog(html) { const el = $("auLiveLog"); if (el) el.innerHTML = html + el.innerHTML; }
function auLiveTick() {
  const s = window._lastStatus || {};
  const w = s.sense && s.sense.ok ? s.sense.home_w : null;
  const st = $("auLiveStatus");
  if (w === null || w === undefined) { if (st) st.textContent = "Waiting for Sense data…"; return; }
  auLive.samples.push(w);
  if (auLive.samples.length > 6) auLive.samples.shift();
  const sorted = auLive.samples.slice().sort((a, b) => a - b);
  const med = sorted[Math.floor(sorted.length / 2)];
  if (auLive.base === null) {
    if (auLive.samples.length >= 4) { auLive.base = med; if (st) st.textContent = `Baseline ${Math.round(med)} W — now turn ONE appliance on.`; auLiveLog(`<div class="logline"><span class="sub">${new Date().toLocaleTimeString()}</span> Baseline set: <b>${Math.round(med)} W</b>. Turn one appliance on.</div>`); }
    else if (st) st.textContent = `Collecting baseline… (${auLive.samples.length}/4 samples)`;
    return;
  }
  const delta = med - auLive.base;
  if (Math.abs(delta) >= 25) {
    auLive.stable += 1;
    if (auLive.stable >= 2 && (auLive.lastEventW === null || Math.abs(med - auLive.lastEventW) >= 15)) {
      auLive.lastEventW = med;
      const dir = delta > 0 ? "ON step" : "OFF step";
      auLiveLog(`<div class="logline"><span class="sub">${new Date().toLocaleTimeString()}</span> <b>${dir}: ${delta > 0 ? "+" : ""}${Math.round(delta)} W</b> → home now ${Math.round(med)} W — ${auBandGuess(delta)}. Note which appliance you just switched, then match it to a generic device above.</div>`);
      if (st) st.textContent = `Last step: ${delta > 0 ? "+" : ""}${Math.round(delta)} W (${auBandGuess(delta)}). Turn it off to confirm the reverse step.`;
      auLive.base = med; auLive.stable = 0;
    }
  } else auLive.stable = 0;
}
{ const b = $("auLiveBtn"); if (b) b.onclick = () => {
  if (auLive.on) {
    auLive.on = false; clearInterval(auLive.timer); auLive.timer = null;
    b.textContent = "▶ Start live ID test";
    const st = $("auLiveStatus"); if (st) st.textContent = "Stopped. Steps logged above stay here until you leave the page.";
    auLiveLog(`<div class="logline"><span class="sub">${new Date().toLocaleTimeString()}</span> Live ID test stopped.</div>`);
  } else {
    auLive.on = true; auLive.samples = []; auLive.base = null; auLive.lastEventW = null; auLive.stable = 0;
    b.textContent = "⏹ Stop live ID test";
    const st = $("auLiveStatus"); if (st) st.textContent = "Collecting baseline — keep everything as-is for a few seconds…";
    auLiveLog(`<div class="logline"><span class="sub">${new Date().toLocaleTimeString()}</span> Live ID test started.</div>`);
    auLive.timer = setInterval(auLiveTick, 1200);
  }
}; }

function gaugeSVG(w) {
  const max = PANEL_W > 0 ? PANEL_W : Math.max(500, Math.ceil((w || 0) / 100) * 100), frac = Math.max(0, Math.min(1, (w || 0) / max));
  const cx = 90, cy = 92, r = 68;
  const pt = (rr, aDeg) => [cx + rr * Math.cos(aDeg * Math.PI / 180), cy - rr * Math.sin(aDeg * Math.PI / 180)];
  const arc = (rr, a0, a1) => { const [x0, y0] = pt(rr, a0), [x1, y1] = pt(rr, a1); return `M ${x0.toFixed(1)} ${y0.toFixed(1)} A ${rr} ${rr} 0 ${a0 - a1 > 180 ? 1 : 0} 1 ${x1.toFixed(1)} ${y1.toFixed(1)}`; };
  const va = 180 - 180 * frac;
  const zones = [[180, 120, "gz1"], [120, 60, "gz2"], [60, 0.1, "gz3"]].map(([a0, a1, cl]) => `<path d="${arc(r, a0, a1)}" class="gzone ${cl}"/>`).join("");
  const ticks = [0, 0.25, 0.5, 0.75, 1].map(f => Math.round(max * f)).map(t => {
    const a = 180 - 180 * (t / max); const [ox, oy] = pt(r - 9, a); const [ix, iy] = pt(r - 15, a); const [lx, ly] = pt(r - 24, a);
    return `<line x1="${ox.toFixed(1)}" y1="${oy.toFixed(1)}" x2="${ix.toFixed(1)}" y2="${iy.toFixed(1)}" class="gtick-line"/><text x="${lx.toFixed(1)}" y="${(ly + 3).toFixed(1)}" class="gtick" text-anchor="middle">${t}</text>`;
  }).join("");
  const [nx, ny] = pt(r - 28, va); const [tx, ty] = pt(12, va + 180);
  return `<svg class="pgauge" viewBox="0 0 180 118" role="img" aria-label="${Math.round(w || 0)} watts">${zones}${ticks}<line x1="${tx.toFixed(1)}" y1="${ty.toFixed(1)}" x2="${nx.toFixed(1)}" y2="${ny.toFixed(1)}" class="gneedle"/><circle cx="${cx}" cy="${cy}" r="6" class="ghub"/><circle cx="${cx}" cy="${cy}" r="2.6" class="ghub-in"/><text x="${cx}" y="114" class="gval" text-anchor="middle">${Math.round(w || 0)} W</text></svg>`;
}

async function refreshDevices() {
  const d = await getJSON("/api/devices");
  const L = d.live;
  $("devCount").textContent = d.panels.length;
  $("devWarn").textContent = d.missing ? `⚠ ${d.missing} inverter(s) missing vs expected ${d.expected}` : "";
  if (L) {
    const sv = L.supervisor || {};
    $("supInfo").textContent = `${sv.model || "PVS6"} · state ${sv.state || "—"} · firmware ${sv.swver || "—"} · hardware ${sv.hwver || "—"}`;
  }
  $("devices").innerHTML = d.panels.map(p =>
    `<div class="panel ${p.power_w > 5 ? "producing" : ""} ${p.flags.length ? "low" : ""}">
      <div class="pnum">${p.label} · …${p.serial.slice(-5)}</div>
      ${gaugeSVG(p.power_w)}
      <div class="plife">today: ${p.today_kwh !== null && p.today_kwh !== undefined ? p.today_kwh + " kWh" : "—"}${p.share_pct ? ` (${p.share_pct}% of today)` : ""}</div>
      <div class="pmeta">${p.panel || ""}<br>lifetime ${p.lifetime_kwh !== null ? Number(p.lifetime_kwh).toLocaleString(undefined, {maximumFractionDigits: 1}) + " kWh" : "—"} · ${p.vs_avg_pct ?? "—"}% of avg<br>state ${p.state}${p.flags.length ? "<br>⚠ " + p.flags.join("; ") : ""}</div>
    </div>`).join("");
}

async function refreshAlerts() {
  const a = await getJSON("/api/alerts");
  $("activeAlerts").innerHTML = a.active.length
    ? a.active.map(x => `<div class="banner ${x.severity}">⚠ <b>${x.rule.replaceAll("_", " ")}</b> — ${x.message}</div>`).join("")
    : "<p class='sub'>No active alerts.</p>";
  $("alertHistory").innerHTML = a.recent.length
    ? a.recent.map(x => `<div class="logline"><span class="sub">${new Date(x.since * 1000).toLocaleString()}</span> <b>${x.rule.replaceAll("_", " ")}</b> — ${x.message}</div>`).join("")
    : "<p class='sub'>No alerts recorded yet.</p>";
}
$("testWebhookBtn").onclick = async () => { $("alertTestMsg").textContent = JSON.stringify(await postJSON("/api/test-webhook")); };
$("testEmailBtn").onclick = async () => { $("alertTestMsg").textContent = JSON.stringify(await postJSON("/api/test-email")); };

$("refreshBtn").onclick = async () => {
  $("liveMsg").textContent = "Refreshing…";
  const d = await postJSON("/api/refresh");
  $("liveMsg").textContent = d.connected ? "Refreshed just now." : ("Refresh failed: " + (d.last_error || ""));
  refreshStatus();
};
$("testBtn").onclick = async () => {
  $("liveMsg").textContent = "Testing gateway…";
  const d = await postJSON("/api/test");
  $("liveMsg").textContent = d.ok ? `Gateway OK — ${d.panels} panels, ${d.latency_ms} ms` : ("Gateway test failed: " + (d.error || ""));
};
$("sTest").onclick = async () => {
  $("sTestMsg").textContent = "Testing…";
  const d = await postJSON("/api/test");
  $("sTestMsg").textContent = d.ok ? `OK — ${d.panels} panels in ${d.latency_ms} ms` : ("Failed: " + (d.error || ""));
};

// setup
$("setupSave").onclick = async () => {
  $("setupMsg").textContent = "Connecting…";
  const d = await postJSON("/api/config", {host: $("setupHost").value, serial: $("setupSerial").value});
  $("setupMsg").textContent = d.connected ? "Connected!" : ("Saved. PVS6 did not answer yet: " + (d.last_error || "check IP/WiFi, then Force refresh in Live"));
  refreshStatus();
};
$("setupTest").onclick = async () => {
  await postJSON("/api/config", {host: $("setupHost").value, serial: $("setupSerial").value});
  const d = await postJSON("/api/test");
  $("setupMsg").textContent = d.ok ? `Gateway test OK — ${d.panels} panels, ${d.latency_ms} ms` : ("Gateway test failed: " + (d.error || ""));
};

// settings
async function loadSettings() {
  const c = await getJSON("/api/config");
  $("sHost").value = c.host || ""; $("sPoll").value = c.poll_seconds; $("sExpected").value = c.expected_panels;
  const sys = c.system || {};
  $("sCapacityKw").value = sys.capacity_kw || ""; $("sPanelW").value = sys.panel_w || "";
  $("sRetention").value = c.retention_days;
  const a = c.alerts || {};
  $("aOffline").value = a.gateway_offline_minutes; $("aLowProdOn").checked = !!a.low_production_enabled;
  $("aLowProdKw").value = a.low_production_kw; $("aLowProdStart").value = a.low_production_start; $("aLowProdEnd").value = a.low_production_end;
  $("aMissingOn").checked = !!a.missing_inverters_enabled; $("aLowDailyOn").checked = !!a.low_daily_enabled;
  $("aLowDailyKwh").value = a.low_daily_kwh; $("aLowDailyAfter").value = a.low_daily_after; $("aUnder").value = a.underperform_ratio;
  const n = c.sense || {};
  $("nEnabled").checked = !!n.enabled; $("nEmail").value = n.email || "";
  $("nMode").value = n.mode || "stream";
  $("nSource").value = n.source || "sense";
  $("nAlerts").checked = n.alerts_enabled !== false; $("nLongHours").value = n.long_run_hours ?? 2;
  const b = c.billing || {};
  $("bRate").value = b.rate_usd ?? ""; $("bFixed").value = b.fixed_charges_usd ?? ""; $("bCycleDay").value = b.cycle_start_day ?? "";
  const fo = c.forecast || {};
  $("fZip").value = fo.zip || ""; $("fTilt").value = fo.tilt ?? 35; $("fAz").value = fo.azimuth ?? 180;
  tabOrderEdit = ((c.ui && c.ui.tab_order) || ["overview", "live", "history", "devices", "sense", "forecast", "alerts", "settings"]).slice();
  renderTabOrderEditor();
  const e = c.email || {};
  $("eHost").value = e.smtp_host || ""; $("ePort").value = e.smtp_port || 587; $("eUser").value = e.username || "";
  $("eFrom").value = e.from || ""; $("eTo").value = e.to || ""; $("eTls").checked = e.use_tls !== false;
  $("wUrl").value = c.webhook_url || ""; $("wHa").value = c.ha_webhook_url || "";
  const h = await getJSON("/api/health");
  $("healthBox").textContent = `v${h.version} · uptime ${Math.round(h.uptime_s / 60)} min · polls ${h.poll_count} ok / ${h.poll_failures} failed · last latency ${h.last_latency_ms ?? "—"} ms · history ${h.history_records} records (${Math.round(h.history_bytes / 1024)} KB) · active alerts ${h.active_alerts} · Sense ${h.sense_ok ? "connected" : "off"} · last error: ${h.last_error || "none"}`;
  const l = await getJSON("/api/logs");
  $("logsBox").innerHTML = l.logs.map(x => `<div class="logline"><span class="sub">${new Date(x.ts * 1000).toLocaleString()}</span> [${x.kind}] ${x.msg}</div>`).join("") || "—";
}
$("saveSettings").onclick = async () => {
  const body = {
    host: $("sHost").value, serial: $("sSerial").value,
    poll_seconds: Number($("sPoll").value), expected_panels: Number($("sExpected").value),
    system: {capacity_kw: Number($("sCapacityKw").value) || 0, panel_w: Number($("sPanelW").value) || 0},
    retention_days: Number($("sRetention").value),
    webhook_url: $("wUrl").value, ha_webhook_url: $("wHa").value,
    alerts: {
      gateway_offline_minutes: Number($("aOffline").value),
      low_production_enabled: $("aLowProdOn").checked, low_production_kw: Number($("aLowProdKw").value),
      low_production_start: $("aLowProdStart").value, low_production_end: $("aLowProdEnd").value,
      missing_inverters_enabled: $("aMissingOn").checked,
      low_daily_enabled: $("aLowDailyOn").checked, low_daily_kwh: Number($("aLowDailyKwh").value),
      low_daily_after: $("aLowDailyAfter").value, underperform_ratio: Number($("aUnder").value)},
    email: {smtp_host: $("eHost").value, smtp_port: Number($("ePort").value), username: $("eUser").value,
            password: $("ePass").value, from: $("eFrom").value, to: $("eTo").value, use_tls: $("eTls").checked},
    sense: {enabled: $("nEnabled").checked, email: $("nEmail").value, password: $("nPass").value,
            mode: $("nMode").value, source: $("nSource").value,
            alerts_enabled: $("nAlerts").checked, long_run_hours: Number($("nLongHours").value) || 2},
    billing: {rate_usd: Number($("bRate").value) || 0, fixed_charges_usd: Number($("bFixed").value) || 0,
              cycle_start_day: Math.min(28, Math.max(1, Number($("bCycleDay").value) || 1))},
    forecast: {zip: $("fZip").value.trim(), tilt: Math.min(90, Math.max(0, Number($("fTilt").value) || 35)),
               azimuth: Math.min(359, Math.max(0, Number($("fAz").value) || 180))},
    ui: {tab_order: tabOrderEdit}
  };
  const d = await postJSON("/api/config", body);
  $("saveMsg").textContent = d.ok ? (d.connected ? "Saved & connected." : "Saved. Gateway not answering yet: " + (d.last_error || "")) : "Save failed";
  refreshStatus();
};
$("nTest").onclick = async () => {
  $("nTestMsg").textContent = "Saving, then testing…";
  $("nEnabled").checked = true;  // testing implies you want it on
  await postJSON("/api/config", {sense: {enabled: true, email: $("nEmail").value, password: $("nPass").value}});
  const d = await postJSON("/api/test-sense", {mfa_code: $("nMfa").value});
  $("nTestMsg").textContent = d.ok
    ? `Sense OK — home ${Math.round(d.home_w)} W · solar ${Math.round(d.solar_w)} W`
    : ("Sense test failed: " + (d.error || (d.missing && d.missing.length ? "not configured — missing " + d.missing.join(", ") : "not configured")));
  refreshStatus();
};
$("cfgExport").onclick = async () => { $("cfgText").value = JSON.stringify(await getJSON("/api/config/export"), null, 2); $("cfgMsg").textContent = "Exported (secrets excluded)."; };
$("cfgImport").onclick = async () => {
  try { await postJSON("/api/config/import", JSON.parse($("cfgText").value)); $("cfgMsg").textContent = "Imported."; loadSettings(); }
  catch (e) { $("cfgMsg").textContent = "Import failed: " + e.message; }
};
$("rebuildBtn").onclick = async () => {
  const d = await postJSON("/api/rebuild");
  $("rebuildMsg").textContent = `Rebuilt from ${d.records} raw records (pruned ${d.pruned}). Today: ${d.today.generated_kwh} kWh generated, peak ${fmtKw(d.today.peak_kw)}.`;
};

function tickClock() { const el = $("hdClock"); if (el) el.textContent = new Date().toLocaleTimeString([], {hour: "numeric", minute: "2-digit", second: "2-digit"}); }
// ---- Settings section help: a ? button beside each section's +/− button opens
// ---- a popup explaining every input in that section, with example values ----
const SECTION_HELP = {
  "Connection (admin)": {
    intro: "How the dashboard reaches your PVS6 solar gateway and how much history it keeps.",
    foot: "Changes take effect when you press 💾 Save settings at the bottom of this page.",
    fields: [
      ["PVS6 IP address", "The gateway's address on your home network — the dashboard polls it directly. Find it in your router's connected-devices list.", "192.168.1.50"],
      ["PVS6 serial", "The serial number on the gateway's label. It is only used to log in to your own gateway (the login password is its last 5 characters) and stays in a local file on this computer. Leave blank to keep the saved one.", "the code on the PVS6 sticker"],
      ["Background poll interval (seconds)", "Minimum spacing between PVS6 polls. Gentle polling caps livedata at every 15 minutes and the full device list at hourly, even with a dashboard open; a slower value here still wins.", "900"],
      ["Expected panels / inverters", "How many inverters the Devices tab expects; any that stop reporting get flagged. 0 = auto (learned from the gateway).", "20"],
      ["System size (kW)", "Your system's nameplate size. It powers the capacity gauge and the forecast. Leave blank to calculate it as panel watts × expected panels.", "8.0"],
      ["Panel rating (watts)", "The rated watts of one panel, from its spec sheet.", "400"],
      ["Data retention (days)", "How many days of history to keep before older data is pruned. 0 = keep forever.", "365"],
      ["Gateway connectivity test", "Button: tries the gateway right away and reports back — use it after changing the IP address.", ""]
    ]
  },
  "Sense home monitor (optional)": {
    intro: "Sense is a home energy monitor with clamps on your mains. Connected here, it supplies the Home usage numbers; solar normally stays with the PVS6, with Sense as the fallback when the gateway is down.",
    foot: "Changes take effect when you press 💾 Save settings at the bottom of this page.",
    fields: [
      ["Use Sense for home usage", "Master switch for the Sense integration. The Sense tab only appears when an account email and password are saved below.", "checked"],
      ["Sense data mode", "Live stream holds Sense's realtime feed open for ~1-second updates; Polling fetches every ~30 seconds instead. Live stream is the better default.", "Live stream"],
      ["Consumption source", "Which meter the Overview and Live tabs trust for Home usage. 'Sense' falls back to the PVS6 automatically if Sense disconnects; 'PVS6' keeps Home usage on the gateway. Either way, if the gateway is down and Sense is configured, solar falls back to Sense.", "Sense"],
      ["Sense account email", "The email address you sign in to the Sense phone app with.", "you@example.com"],
      ["Sense password", "Your Sense app password, stored only in the local config file on this computer. Leave blank to keep the saved one.", "••••••••"],
      ["MFA code", "Only if your Sense account has two-factor authentication: type the current 6-digit code from your authenticator app, then press Test Sense connection right away — codes expire fast.", "123456"],
      ["Test Sense connection", "Button: signs in with the details above and shows the result next to 'Sense status'.", ""],
      ["Sense appliance alerts", "Get an alert when a Sense appliance finishes a run, or runs longer than the limit below. Delivered the same way as other alerts (banner, email, webhook).", "checked"],
      ["Long-run alert after (hours)", "How long an appliance may run continuously before the 'running too long' alert fires.", "2"]
    ]
  },
  "Billing & costs": {
    intro: "Used for the cost estimates and the billing-cycle projection in the Sense tab. Copy the numbers from your own electric bill.",
    foot: "Changes take effect when you press 💾 Save settings at the bottom of this page.",
    fields: [
      ["Electric rate ($/kWh)", "Your all-in price per kWh — supply + delivery + per-kWh fees — from your bill. Costs and savings everywhere use this rate.", "0.15"],
      ["Fixed charges per bill ($)", "The flat monthly charges solar can't offset — the customer charge and fixed fees — from your bill.", "12.00"],
      ["Billing cycle starts on day of month", "The day your billing cycle begins, from the service period printed on your bill. The cycle card counts from this day each month.", "1"]
    ]
  },
  "Solar forecast": {
    intro: "Powers the Forecast tab — expected solar production for your roof, from Forecast.Solar (free, no account needed).",
    foot: "Changes take effect when you press 💾 Save settings. The Forecast tab appears once a ZIP code is saved.",
    fields: [
      ["ZIP code", "Locates the forecast for your home.", "90210"],
      ["Roof tilt (degrees)", "How sloped the panels are: 0 = flat, most pitched roofs are 25–40, 90 = mounted on a wall.", "35"],
      ["Panel direction (compass degrees)", "The direction the panels face: 90 = east, 180 = south, 270 = west. South is best in the northern hemisphere.", "180"]
    ]
  },
  "Dashboard tabs": {
    intro: "The order of the tabs in the top menu.",
    foot: "",
    fields: [
      ["Tab rows", "Drag a row by its ⠿ handle, or use its ↑ / ↓ buttons, to move it. The new order applies when you press 💾 Save settings.", "Overview first, Settings last"],
      ["Sense and Forecast rows", "These tabs only show in the menu when their feature is set up — Sense needs saved account info above, Forecast needs a saved ZIP code — wherever they sit in this list.", ""]
    ]
  },
  "Alert rules": {
    intro: "When a rule fires, the alert appears in the Alerts tab and as a banner, and is sent by email or webhook if those are set up below.",
    foot: "Changes take effect when you press 💾 Save settings at the bottom of this page.",
    fields: [
      ["Gateway offline after (minutes)", "Alert when no poll has succeeded for this long — usually means the gateway lost power or network, or its IP address changed.", "5"],
      ["Low production rule enabled", "Alert when solar output stays below the threshold during the window below — catches a tripped breaker or a failed gateway on a sunny day.", "checked"],
      ["Low production threshold (kW)", "Output below this during the window counts as 'low'.", "0.5"],
      ["Low production window start / end", "The hours the low-production rule watches — pick the sunniest part of your day.", "10:00 – 14:00"],
      ["Missing inverters rule enabled", "Alert when an expected inverter stops reporting.", "checked"],
      ["Low daily production rule enabled", "Alert in the evening if the whole day produced less than the threshold below.", "checked"],
      ["Low daily threshold (kWh)", "Days under this total trigger the alert — set it below a typical poor-weather day to avoid noise.", "5"],
      ["Low daily check after", "The alert is evaluated at this time, once the day is mostly done.", "18:00"],
      ["Underperforming if lifetime below % of average", "On the Devices tab, an inverter is flagged when its lifetime output is under this share of the fleet average — 0.88 means 88%. Catches shading or a weak panel.", "0.88"]
    ]
  },
  "Email alerts (SMTP)": {
    intro: "Sends alert emails through your own mail account. Every field must be filled in for email alerts to work.",
    foot: "Changes take effect when you press 💾 Save settings at the bottom of this page.",
    fields: [
      ["SMTP host", "Your provider's outgoing mail server.", "smtp.gmail.com"],
      ["SMTP port", "587 for STARTTLS, 465 for SSL.", "587"],
      ["Username", "Usually your full email address.", "you@gmail.com"],
      ["Password / app password", "For Gmail, create an 'app password' in your Google account — your normal password won't work there. Leave blank to keep the saved one.", "a 16-character app password"],
      ["From", "The address alerts are sent from — usually the same as the username.", "you@gmail.com"],
      ["To", "Where alerts are delivered. Can be the same address, or a different one.", "you@gmail.com"],
      ["Use STARTTLS", "On for port 587; off for port 465 (SSL).", "checked for port 587"]
    ]
  },
  "Webhook / Home Assistant": {
    intro: "Lets other systems react to alerts. Leave both blank if you don't use them.",
    foot: "Changes take effect when you press 💾 Save settings at the bottom of this page.",
    fields: [
      ["Webhook URL", "Every new alert is POSTed to this address as JSON. Point it at your own endpoint or an automation service.", "https://example.com/hooks/solar-alerts"],
      ["Home Assistant webhook URL", "A webhook trigger URL from Home Assistant — create an automation with a Webhook trigger there and paste its URL here.", "https://homeassistant.local/api/webhook/solar_alerts"]
    ]
  },
  "Configuration export / import": {
    intro: "Back up your settings, or move them to another install of this dashboard.",
    foot: "Export and Import act right away — they don't use the Save settings button.",
    fields: [
      ["The text box", "Export fills it with your settings as JSON text; Import reads what you paste here. The PVS6 serial and passwords are never exported.", ""],
      ["Export config", "Button: writes your current saved settings into the box so you can copy them into a file.", ""],
      ["Import config", "Button: applies the pasted settings. Your saved serial and passwords are kept unless the pasted config includes new ones.", ""]
    ]
  },
  "Data & diagnostics": {
    intro: "Tools for when something looks wrong.",
    foot: "These act immediately.",
    fields: [
      ["Rebuild summaries from raw data", "Button: recomputes the daily totals and charts from the raw history file. Use it if numbers look wrong after an outage or a clock change. Nothing is deleted.", ""],
      ["API health", "Live status of the collector: app version, last successful poll, and recent errors.", ""],
      ["Collector logs", "The server's most recent log lines. Repeated 'poll failed' lines mean the gateway can't be reached — check its power, network, and IP address first.", ""]
    ]
  }
};
let helpAnchor = null;
function closeHelp() { const p = $("helpPop"); if (p) p.classList.add("hidden"); helpAnchor = null; }
function openHelp(title, btn) {
  const pop = $("helpPop"); if (!pop) return;
  if (helpAnchor === btn && !pop.classList.contains("hidden")) { closeHelp(); return; }
  const h = SECTION_HELP[title];
  pop.innerHTML = "";
  const x = document.createElement("span");
  x.className = "help-x"; x.textContent = "✕"; x.title = "Close";
  x.addEventListener("click", closeHelp);
  const h3 = document.createElement("h3"); h3.textContent = title + " — help";
  pop.appendChild(x); pop.appendChild(h3);
  if (h) {
    if (h.intro) { const p = document.createElement("p"); p.className = "hintro"; p.textContent = h.intro; pop.appendChild(p); }
    h.fields.forEach(f => {
      const p = document.createElement("p"); p.className = "hh";
      const b = document.createElement("b"); b.textContent = f[0];
      p.appendChild(b);
      p.appendChild(document.createTextNode(" — " + f[1]));
      if (f[2]) { const s = document.createElement("span"); s.className = "ex"; s.textContent = " Example: " + f[2]; p.appendChild(s); }
      pop.appendChild(p);
    });
    if (h.foot) { const p = document.createElement("p"); p.className = "hintro"; p.textContent = h.foot; pop.appendChild(p); }
  } else {
    const p = document.createElement("p"); p.className = "hintro"; p.textContent = "No help written for this section yet."; pop.appendChild(p);
  }
  pop.classList.remove("hidden");
  const r = btn.getBoundingClientRect();
  const w = Math.min(430, window.innerWidth - 16);
  pop.style.width = w + "px";
  pop.style.left = Math.max(8, Math.min(r.right - w, window.innerWidth - w - 8)) + "px";
  pop.style.top = Math.min(r.bottom + 6, Math.max(8, window.innerHeight - 140)) + "px";
  helpAnchor = btn;
}
document.addEventListener("mousedown", (e) => {
  const p = $("helpPop");
  if (p && !p.classList.contains("hidden") && !p.contains(e.target) && !(helpAnchor && helpAnchor.contains(e.target))) closeHelp();
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeHelp(); });
// ---- collapsible Settings sections; open/closed state persists in the browser ----
(function () {
  const view = $("view-settings");
  if (!view) return;
  const KEY = "edSettingsOpen";
  let openSet = null;
  try { const raw = localStorage.getItem(KEY); if (raw) openSet = new Set(JSON.parse(raw)); } catch (e) {}
  if (!openSet) openSet = new Set(["Connection (admin)"]);
  const save = () => { try { localStorage.setItem(KEY, JSON.stringify([...openSet])); } catch (e) {} };
  const sections = [];
  view.querySelectorAll(":scope > .card").forEach(card => {
    const h2 = card.querySelector("h2");
    if (!h2) return;
    const title = h2.textContent.trim();
    const body = document.createElement("div");
    body.className = "sec-body";
    [...card.childNodes].forEach(n => { if (n !== h2) body.appendChild(n); });
    card.appendChild(body);
    h2.classList.add("sec-head");
    h2.title = "Click to collapse / expand";
    const chev = document.createElement("span");
    chev.className = "sec-chev";
    h2.appendChild(chev);
    const helpBtn = document.createElement("button");
    helpBtn.type = "button";
    helpBtn.className = "sec-help";
    helpBtn.textContent = "?";
    helpBtn.title = "Help — what each setting in this section does";
    helpBtn.addEventListener("click", (e) => { e.stopPropagation(); openHelp(title, helpBtn); });
    h2.insertBefore(helpBtn, chev);
    const render = () => {
      const open = openSet.has(title);
      body.style.display = open ? "" : "none";
      chev.textContent = open ? "−" : "+";
      card.classList.toggle("closed", !open);
    };
    h2.addEventListener("click", () => {
      if (openSet.has(title)) openSet.delete(title); else openSet.add(title);
      save(); render();
    });
    sections.push({title, render});
    render();
  });
  const all = $("expandAll"), none = $("collapseAll");
  if (all) all.onclick = () => { sections.forEach(s => openSet.add(s.title)); save(); sections.forEach(s => s.render()); };
  if (none) none.onclick = () => { openSet.clear(); save(); sections.forEach(s => s.render()); };
})();
// seasonal fusion background (meteorological seasons, Northern Hemisphere):
// spring Mar–May, summer Jun–Aug, fall Sep–Nov, winter Dec–Feb
(function () {
  const m = new Date().getMonth();
  const season = m >= 2 && m <= 4 ? "spring" : m >= 5 && m <= 7 ? "summer" : m >= 8 && m <= 10 ? "fall" : "winter";
  const el = $("fusionCard");
  // "important" priority: the stylesheet pins a background with !important,
  // so a plain inline style would never win and the season could not change
  if (el) el.style.setProperty("background-image", `linear-gradient(112deg, rgba(8,11,22,.90) 26%, rgba(8,11,22,.62) 55%, rgba(64,32,8,.38) 100%), url("/season-${season}.jpg"), linear-gradient(120deg, var(--hero1), var(--hero2) 55%, var(--hero3))`, "important");
})();
tickClock(); setInterval(tickClock, 1000);

async function tick() { try { await refreshStatus(); } catch (e) {} }
tick(); setInterval(tick, 30000);  // fallback only — the stream below is the live path
// Live streaming: the server pushes each new PVS6 reading the moment it lands.
try {
  const es = new EventSource("/api/stream");
  es.onmessage = (ev) => { try { applyStatus(JSON.parse(ev.data)); } catch (e) {} };
} catch (e) {}
