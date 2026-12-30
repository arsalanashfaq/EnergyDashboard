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
function syncThemeBtn() {
  const label = document.documentElement.dataset.theme === "dark"
    ? "Switch to light theme" : "Switch to dark theme";
  const b = $("themeBtn");
  if (b) { b.title = label; b.setAttribute("aria-label", label); }
}
syncThemeBtn();
$("themeBtn").onclick = () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t;
  localStorage.setItem("pvs-theme", t);
  syncThemeBtn();
};

// header status icons (v2.9.21, Option B: icon + tiny label). State is
// carried by class (dot colour + offline slash), aria-label, and tooltip;
// the visible caption stays "Gateway"/"Sense".
function setHeaderStatus(el, state, label, detail) {
  if (!el) return;
  el.className = "hstat st-" + state;
  el.setAttribute("aria-label", label);
  el.title = detail || label;
}
function fmtClockTs(ts) {
  return ts ? new Date(ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}) : "—";
}
function nightQuietOf(s) { return (s && s.night_quiet) || window._nightQuiet || null; }
function openSettingsCard(card) {
  show("settings");
  toggleSettingsCard(card, true);
  const el = document.querySelector(`[data-card="${card}"]`);
  if (el && el.scrollIntoView) el.scrollIntoView({behavior: "smooth", block: "start"});
}
$("gwPill").onclick = () => openSettingsCard("pvs");
$("sensePill").onclick = () => openSettingsCard("sense");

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
    renderTabOrderEditor(); refreshDirtyFlag();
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
      renderTabOrderEditor(); refreshDirtyFlag();
    });
  });
}
let curView = "overview";
function show(view) {
  curView = view;
  document.querySelectorAll("#tabs .tab").forEach(b => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".view").forEach(v => v.classList.toggle("hidden", v.id !== "view-" + view));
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
      for (const s of g.seriesList) { const p = nearestPoint(s.points, best); if (p) html += `<div class="ct-r"><span class="ct-dot" style="background:${s.color}"></span>${s.label}&nbsp;<b>${fmtKw(p[s.key])}</b>${p.backfill ? " (hourly avg)" : ""}</div>`; }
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
  const pts = seriesList.flatMap(s => s.points).filter(p => p && isFinite(p.ts));
  if (!pts.length) { ctx.fillStyle = muted; ctx.fillText("Not enough data yet — history builds as the collector polls.", 12, 24); chartGeom[canvasId] = null; return; }
  const t0 = Math.min(...pts.map(p => p.ts)), t1 = Math.max(...pts.map(p => p.ts));
  let rawMax = 0;
  for (const s of seriesList) for (const p of s.points) { const v = p[s.key]; if (isFinite(v)) rawMax = Math.max(rawMax, v); }
  const steps = [0.5, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 50, 100];
  let maxV = steps.find(v => v >= rawMax) || Math.ceil(rawMax / 100) * 100;
  if (maxV <= 0) maxV = 1;
  const L = 46, R = 10, T = 18, ticks = 4;
  const B = 24;  // line charts have no sublabels (that is drawBarChart)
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
    let pen = false, prevTs = null, drawn = 0, lastXY = null;
    s.points.forEach(p => { const v = p[s.key];
      if (!isFinite(v) || !isFinite(p.ts)) { pen = false; prevTs = null; return; }
      if (prevTs !== null && p.ts - prevTs > 7200) pen = false;  // gap, not a slope
      const x = X(p.ts), y = Y(Math.max(0, v)); pen ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
      pen = true; prevTs = p.ts; drawn++; lastXY = [x, y]; });
    ctx.stroke(); ctx.lineWidth = 1;
    if (drawn === 1 && lastXY) { ctx.beginPath(); ctx.arc(lastXY[0], lastXY[1], 3, 0, Math.PI * 2); ctx.fillStyle = s.color; ctx.fill(); }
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
  const L = 46, R = 10, T = 18, ticks = 4;
  const B = groups.some(g => g.sublabel) ? 38 : 24;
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
      } else if (b.missing) {
        // Missing is not zero: dashed hatched placeholder on the axis.
        const mh = 16, my = c.height - B - mh;
        ctx.save();
        ctx.strokeStyle = muted; ctx.globalAlpha = 0.75;
        ctx.setLineDash([3, 3]); ctx.strokeRect(bx + 0.5, my + 0.5, bw - 1, mh - 1);
        ctx.setLineDash([]); ctx.globalAlpha = 0.45;
        ctx.beginPath();
        for (let hx = bx - mh; hx < bx + bw; hx += 6) {
          ctx.moveTo(Math.max(bx, hx), c.height - B);
          ctx.lineTo(Math.min(bx + bw, hx + mh), my);
        }
        ctx.stroke(); ctx.restore();
      }
      bx += bw + 4;
    });
    ctx.fillStyle = muted; ctx.textAlign = "center";
    ctx.fillText(g.label, gx + slot / 2, c.height - (g.sublabel ? 22 : 8));
    if (g.sublabel) {
      ctx.globalAlpha = 0.85;
      ctx.fillText(g.sublabel, gx + slot / 2, c.height - 8);
      ctx.globalAlpha = 1;
    }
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
// Instrument table (v2.9.11, Option C): one row per meter, columns
// Solar | Home | Grid, value + thin capacity bar per cell. Replaces
// the v2.9.7 proportional flow bars. PVS6 row always; Sense row only
// when Sense is enabled in Settings (absent entirely when disabled;
// muted + STALE-labelled when enabled but not reporting). Rows always
// show each meter's own values, independent of the consumption-source
// setting; Sense grid is calculated (solar - home) and labelled so.
//
// Capacity bars: every cell (solar, home and grid alike) is scaled to
// the configured system capacity kW (Settings -> Connection), clamped
// at 100%, so magnitudes compare across cells and meters. If no
// capacity is configured, bars scale to the largest value on show.
const SENSE_TABLE_STALE_S = 180;
const TABLE_GAP_MIN_KW = 0.05;
function meterModel(solarKw, homeKw, gridKw) {
  // gridKw: dashboard convention, + exporting / - importing
  if (solarKw === null || solarKw === undefined
      || homeKw === null || homeKw === undefined
      || gridKw === null || gridKw === undefined) return null;
  const solar = Math.max(0, solarKw), home = Math.max(0, homeKw);
  const gridIn = Math.max(0, -gridKw), gridOut = Math.max(0, gridKw);
  const supply = solar + gridIn, demand = home + gridOut;
  return {solar, home, gridIn, gridOut, supply, demand,
          gap: Math.abs(supply - demand),
          gapKind: supply > demand ? "unmetered load" : "unmetered supply",
          dir: gridKw > 0.005 ? "out" : gridKw < -0.005 ? "in" : "balanced"};
}
function capPct(kw, capKw) {
  if (!(capKw > 0) || kw === null || kw === undefined) return 0;
  return Math.max(0, Math.min(100, kw / capKw * 100));
}
function paintMeterRow(prefix, model, capKw) {
  const gridKw = model && model.gridIn !== null && model.gridIn !== undefined
    ? Math.max(model.gridIn, model.gridOut) : null;
  const cells = [["Solar", model ? model.solar : null],
                 ["Home", model ? model.home : null],
                 ["Grid", gridKw]];
  for (const [name, kw] of cells) {
    const val = $(prefix + name + "Val"), bar = $(prefix + name + "Bar");
    if (val) val.textContent = !model ? "—"
      : name === "Grid" ? fmtKw(kw) + (model.dir === "balanced" ? "" : " " + model.dir)
      : fmtKw(kw);
    if (bar) bar.style.width = capPct(kw, capKw).toFixed(2) + "%";
  }
}
function renderInstrumentTable(s) {
  const pvsRow = $("pvsRow"), senseRow = $("senseRow"), note = $("instrumentNote");
  if (!pvsRow || !senseRow) return;
  const L = (s && s.live) || null;
  const sn = (s && s.sense) || null;
  const senseEnabled = sn ? (sn.enabled === undefined ? !!sn.configured : !!sn.enabled) : false;
  // PVS6 meter's own values, whatever the consumption source is. When
  // the gateway is down and solar comes via Sense fallback, the row
  // shows last-known PVS6 values (or blanks), never Sense numbers.
  const fallback = !!(L && L.pv_source === "sense");
  const nq = nightQuietOf(s);
  const resting = !!(nq && nq.quiet);
  const pvsSolar = resting ? 0 : !L ? null
    : fallback ? (L.pvs_pv_kw !== undefined && L.pvs_pv_kw !== null ? L.pvs_pv_kw : null)
    : L.pv_kw;
  const pvsHome = resting ? null : L ? (L.pvs_home_kw !== undefined && L.pvs_home_kw !== null ? L.pvs_home_kw
    : L.home_source !== "sense" ? L.home_kw : null) : null;
  const pvsGrid = resting ? null : L ? (L.pvs_grid_kw !== undefined && L.pvs_grid_kw !== null ? L.pvs_grid_kw
    : L.home_source !== "sense" && !fallback ? L.grid_kw : null) : null;
  const pvsModel = resting
    ? {solar: 0, home: null, gridIn: null, gridOut: null, gap: 0, dir: "balanced"}
    : meterModel(pvsSolar, pvsHome, pvsGrid);
  const pvsLive = !!(s && s.connected) && !fallback;
  pvsRow.classList.toggle("stale", !pvsLive);
  const pvsTitle = $("pvsRowTitle"), pvsMeta = $("pvsRowMeta");
  if (pvsTitle) pvsTitle.textContent = resting ? "PVS6 · RESTING"
    : !L ? "PVS6"
    : fallback ? "PVS6 · OFFLINE"
    : L.pv_source === "pvs_ws" ? "PVS6 · LIVE" : "PVS6";
  if (pvsMeta) pvsMeta.textContent = resting ? `resting until sunrise ${fmtClockTs(nq.resume_ts)} · panels last known`
    : !L ? "waiting for data"
    : fallback ? "last known · solar via Sense fallback"
    : pvsLive ? (L.pv_source === "pvs_ws" ? "live stream" : "gentle polling")
    : "last known";
  // Sense meter's own values; grid is calculated (solar - home).
  let senseModel = null, senseFresh = false;
  if (senseEnabled) {
    senseRow.classList.remove("hidden");
    const senseAgeS = sn.ts ? Math.max(0, Date.now() / 1000 - sn.ts) : Infinity;
    const hasVals = sn.home_w !== null && sn.home_w !== undefined
      && sn.solar_w !== null && sn.solar_w !== undefined;
    senseFresh = !!sn.ok && hasVals && senseAgeS <= SENSE_TABLE_STALE_S;
    if (hasVals) {
      const sSolar = Math.max(0, sn.solar_w) / 1000, sHome = sn.home_w / 1000;
      senseModel = meterModel(sSolar, sHome, sSolar - sHome);
    }
    senseRow.classList.toggle("stale", !senseFresh);
    const sTitle = $("senseRowTitle"), sMeta = $("senseRowMeta");
    if (sTitle) sTitle.textContent = senseFresh
      ? (sn.stream_state === "live" ? "SENSE · LIVE" : "SENSE")
      : (sn.ts ? "SENSE · STALE " + ago(sn.ts).replace(" ago", "") : "SENSE · NO DATA");
    if (sMeta) sMeta.textContent = senseFresh ? "grid calculated"
      : sn.ts ? "last reported " + ago(sn.ts) + " · grid calculated" : "not reporting yet";
  } else {
    senseRow.classList.add("hidden");
  }
  let capKw = (typeof SYS_CAP_KW !== "undefined" && SYS_CAP_KW > 0) ? SYS_CAP_KW : 0;
  if (!(capKw > 0)) {
    const vals = [pvsModel, senseModel].filter(Boolean)
      .flatMap(m => [m.solar, m.home, m.gridIn, m.gridOut]);
    capKw = Math.max(...vals, 0.1);
  }
  paintMeterRow("pvs", pvsModel, capKw);
  if (senseEnabled) paintMeterRow("sense", senseModel, capKw);
  if (note) {
    const bits = [];
    if (resting) bits.push(`Gateway resting until sunrise (${fmtClockTs(nq.resume_ts)}) — no polling or streaming overnight; Sense keeps home and grid live.`);
    if (!resting && pvsModel && pvsModel.gap > TABLE_GAP_MIN_KW)
      bits.push(`PVS6 meters leave ${fmtKw(pvsModel.gap)} ${pvsModel.gapKind === "unmetered load" ? "of load unmetered" : "of supply unaccounted"} — its home metering under-reads.`);
    if (!resting && pvsModel && senseModel && senseFresh) {
      const dSolar = Math.abs(pvsModel.solar - senseModel.solar);
      bits.push(dSolar <= 0.05
        ? `Solar agrees between meters (${fmtKw(pvsModel.solar)} vs ${fmtKw(senseModel.solar)}); home reads ${fmtKw(pvsModel.home)} on PVS6 vs ${fmtKw(senseModel.home)} on Sense.`
        : `Solar: PVS6 ${fmtKw(pvsModel.solar)} vs Sense ${fmtKw(senseModel.solar)}; home: ${fmtKw(pvsModel.home)} vs ${fmtKw(senseModel.home)}.`);
    } else if (senseEnabled && !senseFresh) {
      bits.push(sn.ts ? `Sense last reported ${ago(sn.ts)} — its row is not live.` : "Sense is enabled but has not reported yet.");
    } else if (!resting && pvsModel && pvsModel.gap <= TABLE_GAP_MIN_KW) {
      bits.push(pvsModel.dir === "out" ? `Solar is covering your home and exporting ${fmtKw(pvsModel.gridOut)} to the grid.`
        : pvsModel.dir === "in" ? `The grid is supplying ${fmtKw(pvsModel.gridIn)} right now.`
        : "Solar and grid are in balance right now.");
    }
    const snTop = ((sn && sn.devices_detail) || []).filter(d => d.on && d.watts > 1)
      .sort((a, b) => b.watts - a.watts)[0];
    if (snTop) bits.push(`Biggest load right now: ${snTop.name || "Unnamed device"} · ${Math.round(snTop.watts)} W (Sense).`);
    note.textContent = bits.join(" ");
  }
}
// Capacity bar (v2.9.12, Gauge A): slim track + big % replacing the
// conic-gradient gauge disc. Same calculation as the disc: live solar
// (L.pv_kw, which is Sense fallback solar when the gateway is down)
// over configured system capacity, clamped 0-100. Capacity unset
// keeps the disc's denominator fallback (max(pv, 0.1) kW), so the
// bar reads 100% while producing until a system size is set.
function capacityBarModel(pvKw, capKw) {
  const pv = Math.max(0, pvKw || 0);
  const denom = capKw > 0 ? capKw : Math.max(pv, 0.1);
  const pct = Math.max(0, Math.min(100, pv / denom * 100));
  return {pct, label: pct.toFixed(pct < 10 ? 1 : 0) + "%"};
}
function renderCapacityBar(L) {
  const val = $("capBarVal"), fill = $("capBarFill"), meta = $("capBarMeta");
  if (!val || !fill || !L) return;
  const m = capacityBarModel(L.pv_kw,
    (typeof SYS_CAP_KW !== "undefined" && SYS_CAP_KW > 0) ? SYS_CAP_KW : 0);
  val.textContent = m.label;
  fill.style.width = m.pct.toFixed(1) + "%";
  if (meta) meta.textContent = L.pv_source === "sense"
    ? "solar via Sense fallback" : "";
}
async function applyStatus(s) {
  window._lastStatus = s;
  if (s.night_quiet) window._nightQuiet = s.night_quiet;
  SYS_CAP_KW = (s.system && s.system.capacity_kw) || 0;
  PANEL_W = (s.system && s.system.panel_w) || 0;
  SYS_EXPECTED = (s.system && s.system.expected_panels) || 0;
  const fv = $("footVer"); if (fv && s.version) fv.textContent = "v" + s.version;
  const L = s.live; lastLive = L;
  const pill = $("gwPill");
  if (!s.configured) {
    setHeaderStatus(pill, "off", "Gateway: not set up");
    $("setupCard").classList.remove("hidden");
    if (s.host) $("setupHost").value = s.host;
  } else {
    $("setupCard").classList.add("hidden");
    const nq = nightQuietOf(s);
    if (nq && nq.quiet) setHeaderStatus(pill, "rest",
      `Gateway resting until sunrise (${fmtClockTs(nq.resume_ts)})`,
      `Gateway resting until sunrise — no polling or streaming overnight; Sense stays live. Sunset ${fmtClockTs(nq.sunset_ts)} · sunrise ${fmtClockTs(nq.sunrise_ts)}${nq.zip ? " for ZIP " + nq.zip : ""}.`);
    else setHeaderStatus(pill, s.connected ? "on" : "warn",
      s.connected ? "Gateway: online" : "Gateway: offline");
  }
  const sp = $("sensePill");
  if (sp) {
    const sn = s.sense || {};
    if (!sn.configured) setHeaderStatus(sp, "off", "Sense: not set up", "Add your Sense account in Settings");
    else if (sn.ok) setHeaderStatus(sp, "on", "Sense: connected", "Sense updated " + ago(sn.ts));
    else setHeaderStatus(sp, "warn", "Sense: offline", sn.error || "Sense is not responding");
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
  if (pn) pn.textContent = "PVS6 polling stays gentle even while this dashboard is open: livedata at most every 15 minutes, device list hourly — that 15-minute cap wins over a faster interval here; a slower one still applies. Sense still streams live.";
  updateSettingsChips({gateway: s.connected, sense: s.sense, forecast: s.forecast_set, nightQuiet: nightQuietOf(s)});
  renderInstrumentTable(s);
  if (!L) return;
  // overview (each value is displayed once per view — see the fusion panel, header, and today strip)
  $("hdPv").textContent = fmtKw(L.pv_kw);
  $("hdHome").textContent = fmtKw(L.home_kw);
  $("heroPv").textContent = fmtKw(L.pv_kw);
  const nqHero = nightQuietOf(s);
  $("heroSub").textContent = (nqHero && nqHero.quiet)
    ? `Gateway resting until sunrise (${fmtClockTs(nqHero.resume_ts)}) — solar is ~0 overnight and Sense keeps home and grid live.`
    : s.connected
    ? (L.grid_dir === "exporting" ? "Your home is running on sunlight — and sending the extra to the grid." : L.grid_dir === "importing" ? "Solar is helping, and the grid is covering the rest." : "Solar and grid are in balance right now.")
    : (L.pv_source === "sense"
      ? (L.home_source === "sense" ? "Gateway is not answering — solar and home readings are from Sense; panel data is last known." : "Gateway is not answering — solar reading is from Sense; panel data is last known.")
      : "Gateway is not answering right now — last known values shown.");
  renderCapacityBar(L);
  $("ovLifetime").textContent = fmtKwh(L.pv_lifetime_kwh);
  const producing = (L.panels || []).filter(p => p.power_w > 5);
  const topPanel = (L.panels || []).slice().sort((a, b) => b.power_w - a.power_w)[0];
  $("ovPanels").textContent = `${producing.length} of ${(L.panels || []).length} producing`;
  $("ovPanelsSub").textContent = L.pv_source === "sense" ? "panel data last known from PVS6" : topPanel && topPanel.power_w > 5 ? `top right now: Panel ${(L.panels.indexOf(topPanel) + 1)} · ${topPanel.power_w} W` : "panels wake with the sun";
  const nqCard = nightQuietOf(s);
  $("ovGwCard").textContent = (nqCard && nqCard.quiet) ? "Resting" : s.connected ? "Online" : "Offline";
  $("ovGwSub").textContent = (nqCard && nqCard.quiet)
    ? `until sunrise ${fmtClockTs(nqCard.resume_ts)} · sunset ${fmtClockTs(nqCard.sunset_ts)}`
    : `updated ${ago(s.last_success)} · ${s.last_latency_ms ?? "—"} ms · ${s.poll_count} polls`;
  // live view
  $("lvPv").textContent = fmtKw(L.pv_kw); $("lvPvLife").textContent = (L.pv_source === "sense" ? "via Sense fallback · " : L.pv_source === "pvs_ws" ? "via PVS6 live stream · " : "via PVS6 · ") + fmtKwh(L.pv_lifetime_kwh) + " lifetime";
  $("lvHome").textContent = fmtKw(L.home_kw);
  $("lvHomeLife").textContent = fmtKwh(L.home_lifetime_kwh) + " lifetime · " +
    (L.home_source === "sense" ? `via Sense (PVS6 reads ${fmtKw(L.pvs_home_kw)})` : "via PVS6");
  $("lvGrid").textContent = fmtKw(L.grid_kw); $("lvGridLife").textContent = fmtKwh(L.net_lifetime_kwh) + " lifetime net";
  $("lvGw").textContent = (nqCard && nqCard.quiet) ? "Resting" : s.connected ? "Online" : "Offline";
  $("lvGwSub").textContent = (nqCard && nqCard.quiet)
    ? `resting until sunrise ${fmtClockTs(nqCard.resume_ts)}`
    : `last update ${ago(s.last_success)} · ${s.last_latency_ms ?? "—"} ms · ${s.poll_count} polls`;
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

// Forecast-vs-actual gap labelling (v2.9.16): missing is not zero, and
// a missing forecast is only "predates tracking" when its date is
// before the first recorded forecast capture.  Pure helpers so the
// caption/group logic is stub-testable.
function fvaActualStatus(r) {
  if (r.actual_status) return r.actual_status;
  if (r.actual_kwh === null || r.actual_kwh === undefined) return "missing";
  return r.today ? "partial" : "complete";
}
function fvaForecastReason(r, trackingSince) {
  if (r.forecast_kwh !== null && r.forecast_kwh !== undefined) return null;
  if (r.forecast_missing_reason) return r.forecast_missing_reason;
  return (trackingSince && r.date < trackingSince)
    ? "predates_tracking" : "not_recorded";
}
function fvaCaption(rows, trackingSince) {
  const n = rows.length;
  const done = rows.filter(r => !r.today && r.forecast_kwh > 0 &&
    fvaActualStatus(r) === "complete" &&
    r.actual_kwh !== null && r.actual_kwh !== undefined);
  const predate = rows.filter(r =>
    fvaForecastReason(r, trackingSince) === "predates_tracking").length;
  const noForecast = rows.filter(r =>
    fvaForecastReason(r, trackingSince) === "not_recorded").length;
  const noActual = rows.filter(r => fvaActualStatus(r) === "missing").length;
  const partial = rows.filter(r => !r.today &&
    fvaActualStatus(r) === "partial").length;
  const provisional = rows.filter(r =>
    (r.actual_source || "").includes("sense_backfill")).length;
  let note = "";
  if (done.length) {
    const mae = done.reduce((a, r) =>
      a + Math.abs(r.actual_kwh - r.forecast_kwh) / r.forecast_kwh, 0)
      / done.length * 100;
    note += `Accuracy over ${done.length} completed day${done.length > 1 ? "s" : ""} ` +
      `with both a recorded forecast and a complete actual: production ` +
      `differed from forecast by about ${mae.toFixed(0)}% on average` +
      (done.length < 3 ? " (small sample — treat as indicative only)" : "") + ". ";
  } else {
    note += "No completed day yet has both a recorded forecast and a " +
      "complete actual, so there is no accuracy figure to show. ";
  }
  note += "Each day is graded against its day-ahead forecast when one " +
    "was captured, otherwise the earliest forecast from that morning. ";
  const gaps = [];
  if (predate) {
    const since = trackingSince
      ? new Date(trackingSince + "T12:00:00")
          .toLocaleDateString([], {month: "long", day: "numeric"})
      : "tracking began";
    gaps.push(`${predate} of these ${n} days predate forecast recording ` +
      `(began ${since}) and show actuals only`);
  }
  if (noForecast)
    gaps.push(`${noForecast} day${noForecast > 1 ? "s have" : " has"} no ` +
      `recorded forecast (dashboard off or forecast not captured)`);
  if (noActual)
    gaps.push(`${noActual} day${noActual > 1 ? "s have" : " has"} no ` +
      `recorded production actual — shown as “no data”, not zero; ` +
      `backfilled production will fill ${noActual > 1 ? "them" : "it"} in`);
  if (partial)
    gaps.push(`${partial} actual${partial > 1 ? "s are" : " is"} partial ` +
      `(dashboard off for part of the day) and excluded from accuracy`);
  if (provisional)
    gaps.push(`${provisional} actual${provisional > 1 ? "s include" : " includes"} ` +
      `provisional Sense-backfilled production (SunStrong will supersede it)`);
  note += gaps.length ? gaps.join("; ") + "."
    : `All ${n} days have a recorded forecast and a complete actual.`;
  return note;
}
function fvaGroup(r, trackingSince) {
  const dt = new Date(r.date + "T12:00:00");
  const aStatus = fvaActualStatus(r);
  const fReason = fvaForecastReason(r, trackingSince);
  const hasFc = r.forecast_kwh !== null && r.forecast_kwh !== undefined;
  let tipExtra = "";
  if (hasFc && r.forecast_kwh > 0 && aStatus !== "missing" &&
      r.actual_kwh !== null && r.actual_kwh !== undefined) {
    const diff = Math.round((r.actual_kwh - r.forecast_kwh) / r.forecast_kwh * 100);
    const signed = `${diff >= 0 ? "+" : ""}${diff}%`;
    tipExtra = r.today
      ? `actual so far is ${signed} vs the full-day forecast`
      : aStatus === "partial"
        ? `partial actual is ${signed} vs forecast — not graded`
        : `actual ${signed} vs forecast`;
  } else if (aStatus === "missing") {
    tipExtra = "no recorded production actual for this day (dashboard off; backfill pending)";
  } else if (fReason === "predates_tracking") {
    tipExtra = "before forecast recording began — actual only";
  } else if (!hasFc) {
    tipExtra = "no forecast was recorded for this day (dashboard off or not captured)";
  }
  if ((r.actual_source || "").includes("sense_backfill") && aStatus !== "missing")
    tipExtra += (tipExtra ? " · " : "") +
      "actual includes provisional Sense-backfilled production";
  const sublabel = aStatus === "missing" ? "no data"
    : r.today ? "so far"
    : aStatus === "partial" ? "partial" : "";
  return {
    label: dt.toLocaleDateString([], {weekday: "short"}) + " " + dt.getDate(),
    sublabel,
    tipTitle: dt.toLocaleDateString([], {weekday: "long", month: "long", day: "numeric"})
      + (r.today ? " · today (actual so far)"
         : aStatus === "partial" ? " · partial actual"
         : aStatus === "missing" ? " · no actual data" : ""),
    tipExtra,
    bars: [
      {label: "forecast", color: "#a78bfa", value: hasFc ? r.forecast_kwh : null,
       missing: !hasFc},
      {label: aStatus === "partial" ? (r.today ? "actual so far" : "actual (partial)") : "actual",
       color: "#e8a020",
       value: aStatus === "missing" ? null : r.actual_kwh,
       missing: aStatus === "missing"},
    ],
  };
}
async function refreshFva() {
  let d;
  try { d = await getJSON("/api/forecast-actual"); } catch (e) { return; }
  const rows = (d && d.rows) || [];
  drawBarChart("fvaChart", rows.map(r => fvaGroup(r, d.tracking_since)));
  const el = $("fvaNote");
  if (el) el.textContent = fvaCaption(rows, d.tracking_since);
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
document.querySelectorAll(".fnode, .it-cell[data-node]").forEach(g => {
  const set = () => { railMode = g.dataset.node; renderRail(); document.querySelectorAll(".fnode, .it-cell[data-node]").forEach(x => x.classList.toggle("hot", x === g)); };
  g.addEventListener("mouseenter", set);
  g.addEventListener("click", set);
});
{ const fc = $("fusionCard"); if (fc) fc.addEventListener("mouseleave", () => { railMode = "today"; renderRail(); document.querySelectorAll(".fnode, .it-cell[data-node]").forEach(x => x.classList.remove("hot")); }); }

let fcDaySel = "today", fcData = null, fcFetched = 0, fcActual = [];
async function refreshForecast() {
  try { fcData = await getJSON("/api/forecast"); fcFetched = Date.now(); } catch (e) { fcData = {ok: false, message: "Forecast unavailable right now."}; }
  try { const h = await getJSON("/api/history?period=day"); fcActual = h.series || []; } catch (e) {}
  renderForecast();
  renderOvForecast();
}
function fcClock(ts) {
  return ts ? new Date(ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}) : "—";
}
function fcSourceNote(f) {
  const where = f.place || f.zip || "your ZIP";
  if (f.source === "open_meteo_estimate" || f.estimate) {
    return `Estimate from Open-Meteo radiation for ${where} — Forecast.Solar is unavailable right now, so treat these daily totals as rougher than usual · updated ${fcClock(f.fetched)}.`;
  }
  if (f.stale) {
    const retry = f.retry_after ? `; retrying after ${fcClock(f.retry_after)}` : "";
    return `Forecast by Forecast.Solar for ${where} · showing the last successful forecast from ${fcClock(f.fetched)} (refresh failed${retry}).`;
  }
  return `Forecast by Forecast.Solar for ${where} · last updated ${fcClock(f.fetched)}.`;
}
function fcPeakSub(day, produced) {
  if (!day) return "—";
  const bits = [];
  if (day.peak_w !== null && day.peak_w !== undefined) {
    bits.push(`peak ${fmtKw(day.peak_w / 1000)} at ${day.peak_ts ? new Date(day.peak_ts * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}) : "—"}`);
  } else {
    bits.push("daily estimate");
  }
  if (produced !== null && produced !== undefined) bits.push(`produced so far ${fmtKwh(produced, 2)}`);
  return bits.join(" · ");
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
  $("fsTodaySub").textContent = today ? (produced !== null ? `produced so far ${fmtKwh(produced, 2)} · ${pct}% of expected` : fcPeakSub(today, null)) : "—";
  $("fsNow").textContent = (f.expected_now_w !== null && f.expected_now_w !== undefined) ? fmtKw(f.expected_now_w / 1000) : "—";
  $("fsNowSub").textContent = lastLive ? `actual now ${fmtKw(lastLive.pv_kw)}` : (f.estimate ? "not estimated hourly" : "—");
  $("fsTmrw").textContent = tmrw ? fmtKwh(tmrw.total_kwh, 2) : "—";
  $("fsTmrwSub").textContent = fcPeakSub(tmrw, null);
  $("fsNote").textContent = fcSourceNote(f);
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
    if ($("fcNote")) $("fcNote").textContent = f.message || "Forecast unavailable.";
    $("fcChartCard").classList.remove("hidden"); $("fcHoursCard").classList.remove("hidden"); $("fcBarsCard").classList.add("hidden");
    drawChart("fcChart", [{label: "expected", color: "#a78bfa", labelX: 36, key: "pv_kw", points: []}]);
    return;
  }
  const days = f.days || [];
  const ti = Math.max(0, days.findIndex(d => d.date === tStr));
  const today = days[ti], tmrw = days[ti + 1];
  const produced = window._daySummary ? window._daySummary.generated_kwh : null;
  $("fcToday").textContent = today ? fmtKwh(today.total_kwh, 2) : "—";
  $("fcTodaySub").textContent = fcPeakSub(today, produced);
  $("fcTmrw").textContent = tmrw ? fmtKwh(tmrw.total_kwh, 2) : "—";
  $("fcTmrwSub").textContent = fcPeakSub(tmrw, null);
  $("fcNow").textContent = f.expected_now_w !== null && f.expected_now_w !== undefined ? fmtKw(f.expected_now_w / 1000) : "—";
  $("fcNowSub").textContent = lastLive ? `actual now ${fmtKw(lastLive.pv_kw)}` : (f.estimate ? "daily estimate only — no hourly curve" : "—");
  $("fcRemain").textContent = f.remaining_today_kwh !== null && f.remaining_today_kwh !== undefined ? fmtKwh(f.remaining_today_kwh, 2) : "—";
  const mode = fcDaySel;
  $("fcChartCard").classList.toggle("hidden", mode !== "today");
  $("fcHoursCard").classList.toggle("hidden", mode !== "today");
  $("fcBarsCard").classList.toggle("hidden", mode === "today");
  if (mode === "today") {
    const day = today;
    $("fcChartTitle").textContent = day ? `Today (${f.place || f.zip}) — ${f.estimate ? "estimated production (Open-Meteo)" : "expected production"}` : "Forecast";
    const pts = day ? day.points.map(p => ({ts: p.ts, pv_kw: p.w / 1000})) : [];
    const series = [{label: "expected", color: "#a78bfa", labelX: 36, key: "pv_kw", points: pts}];
    if (fcActual.length) series.push({label: "actual", color: "#e8a020", labelX: 106, key: "pv_kw", points: fcActual});
    drawChart("fcChart", series);
    $("fcHours").innerHTML = (day && day.points && day.points.length) ? `<table><tr><th>Time</th><th>Expected power</th><th>Energy</th></tr>` +
      day.points.filter(p => p.w > 0).map(p => `<tr><td>${timeOf(p.ts)}</td><td>${fmtKw(p.w / 1000)}</td><td>${p.wh !== null && p.wh !== undefined ? fmtKwh(p.wh / 1000, 2) : "—"}</td></tr>`).join("") + `</table>`
      : `<p class="note">No hour-by-hour curve for a daily estimate — today\'s total above is the estimate.</p>`;
  } else {
    renderFcBars(f, mode, tStr);
  }
  if ($("fcNote")) $("fcNote").textContent = fcSourceNote(f) + " Weather-based, so treat it as a good estimate, not a promise.";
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
    if (!wk.length) { $("fcBars").innerHTML = `<p class="note">Week estimate unavailable right now — the radiation forecast service didn't answer. Today and tomorrow above are still shown.</p>`; $("fcBarsNote").textContent = ""; return; }
    const mx = Math.max(...wk.map(d => d.kwh || 0), 1);
    $("fcBars").innerHTML = wk.map(d => fcBarRow(
      dayLabel(d.date, {weekday: "short", month: "short", day: "numeric"}) + (d.date === tStr ? " · today" : ""),
      d.kwh, mx, d.source === "solar" ? "#a78bfa" : "rgba(167,139,250,.45)",
      d.source === "solar" ? "" : "est.")).join("");
    const tot = wk.reduce((a, d) => a + (d.kwh || 0), 0);
    $("fcBarsNote").textContent = f.estimate
      ? `Week total ≈ ${fmtKwh(tot, 1)}. Every day here is estimated from Open-Meteo's radiation forecast for your ZIP with a typical system efficiency applied, because Forecast.Solar is unavailable — expect these to be rougher.`
      : `Week total ≈ ${fmtKwh(tot, 1)}. Today and tomorrow are Forecast.Solar's own estimates; later days are estimated from Open-Meteo's radiation forecast for your ZIP with a typical system efficiency applied — expect those to be rougher.`;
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
  $("fcBarsNote").textContent = `Month total ≈ ${fmtKwh(mo.total_kwh, 1)} — actual so far ${fmtKwh(mo.actual_kwh, 1)} (amber, from your history) + ${f.estimate ? "Open-Meteo estimate" : "forecast"} ${fmtKwh(mo.forecast_kwh, 1)} (violet) + ${fmtKwh(mo.typical_kwh, 1)} for days past the 16-day weather horizon, filled with a typical day (gray) — those are placeholders, not forecasts.`;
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
    : `<p class="sub">Costs appear after Sense trend data loads. Set your $/kWh rate in Settings → Preferences card.</p>`;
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
  } else $("snBill").innerHTML = `<p class="sub">Billing cycle data appears after Sense trend data loads (and needs a $/kWh rate in Settings → Preferences card).</p>`;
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
  $("sTestMsg").textContent = "Saving the gateway card, then testing…";
  await saveCardInternal("pvs");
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


// ---- Settings status cards (v2.9.18, Option C): five cards, status pill +
// ---- one-line summary, Configure expands in place, per-card Save.
// ---- Config keys unchanged; each card posts only its own fields and the
// ---- server deep-merges (blank secrets keep saved values). ----
const SET_CARDS = ["pvs", "sense", "backfill", "forecast", "preferences"];
let cardSnapshots = {};
function cardBody(card) {
  const b = collectSettingsBody();
  if (card === "pvs") return {host: b.host, serial: b.serial, poll_seconds: b.poll_seconds,
    expected_panels: b.expected_panels, pvs_connection_mode: b.pvs_connection_mode,
    pvs_night_quiet: b.pvs_night_quiet, system: b.system};
  if (card === "sense") return {sense: {enabled: b.sense.enabled, email: b.sense.email,
    password: b.sense.password, mode: b.sense.mode, source: b.sense.source}};
  if (card === "backfill") return {backfill: b.backfill};
  if (card === "forecast") return {forecast: b.forecast};
  return {retention_days: b.retention_days, webhook_url: b.webhook_url,
    ha_webhook_url: b.ha_webhook_url, alerts: b.alerts, email: b.email,
    billing: b.billing, ui: b.ui,
    sense: {alerts_enabled: b.sense.alerts_enabled, long_run_hours: b.sense.long_run_hours}};
}
function cardState(card) { return JSON.stringify(cardBody(card)); }
function refreshDirtyFlag() {
  let any = false;
  for (const card of SET_CARDS) {
    const dirty = cardSnapshots[card] !== undefined && cardState(card) !== cardSnapshots[card];
    if (dirty) any = true;
    document.querySelectorAll(`[data-dirty="${card}"], [data-dirty-badge="${card}"]`)
      .forEach(el => el.classList.toggle("hidden", !dirty));
    const btn = document.querySelector(`[data-save-card="${card}"]`);
    if (btn) btn.disabled = !dirty;
  }
  return any;
}
function refreshSettingsVisibility() {
  const show = (id, on) => { const el = $(id); if (el) el.classList.toggle("hidden", !on); };
  show("pollWrap", pvsModeValue() === "poll");
  show("senseFields", $("nEnabled").checked);
  show("bfFields", $("bfEnabled").checked);
  show("emailFields", $("emailOn").checked);
  show("webhookFields", $("webhookOn").checked);
  show("lowProdFields", $("aLowProdOn").checked);
  show("lowDailyFields", $("aLowDailyOn").checked);
  show("longRunWrap", $("nAlerts").checked);
}
const chipState = {};
function compassWord(deg) {
  const d = ((Number(deg) || 180) % 360 + 360) % 360;
  return ["north","north-east","east","south-east","south","south-west","west","north-west"][Math.round(d / 45) % 8];
}
function updateCardSummaries() {
  if (!Object.keys(cardSnapshots).length) return;  // settings not loaded yet
  const set = (id, text) => { const el = $(id); if (el && text) el.textContent = text; };
  const host = $("sHost") && $("sHost").value;
  const cap = Number($("sCapacityKw") && $("sCapacityKw").value) ||
    (Number($("sPanelW") && $("sPanelW").value) * Number($("sExpected") && $("sExpected").value) / 1000);
  set("sum-pvs", [host || "No gateway IP set",
    Number($("sExpected") && $("sExpected").value) ? $("sExpected").value + " panels" : "panels auto",
    cap ? cap.toFixed(2).replace(/0+$/, "").replace(/\.$/, "") + " kW system" : null,
    pvsModeValue() === "websocket" ? "live stream · 60s fast reconnect" : "checks every 15 minutes",
    nightSummaryText()].filter(Boolean).join(" · "));
  updateNightSunNote();
  const senseOn = $("nEnabled") && $("nEnabled").checked;
  set("sum-sense", !senseOn ? "Off — home usage comes from the gateway"
    : [($("nEmail") && $("nEmail").value) || "no email saved",
       ($("nSource") && $("nSource").value) === "pvs" ? "gateway measures home usage" : "measuring home usage",
       ($("nMode") && $("nMode").value) === "poll" ? "updates every ~30 seconds" : "live stream",
       "appliance alerts " + (($("nAlerts") && $("nAlerts").checked) ? "on" : "off")].join(" · "));
  const bfOn = $("bfEnabled") && $("bfEnabled").checked;
  const bfStatus = $("bfStatus") ? $("bfStatus").textContent.replace(/^Backfill status:\s*/, "") : "";
  set("sum-backfill", bfOn
    ? ["fills gaps on startup", ($("bfUser") && $("bfUser").value) || "no SunStrong login saved",
       bfStatus && bfStatus !== "—" ? bfStatus : null].filter(Boolean).join(" · ")
    : "Off — fills gaps from when the dashboard was off (SunStrong production, Sense consumption)");
  const zip = $("fZip") && $("fZip").value.trim();
  set("sum-forecast", zip ? `ZIP ${zip} · tilt ${$("fTilt").value}° · facing ${compassWord($("fAz").value)}`
    : "Off — add a ZIP code to enable the Forecast tab");
  const delivery = ["banner", ($("emailOn") && $("emailOn").checked) ? "email" : null,
    ($("webhookOn") && $("webhookOn").checked) ? "webhook" : null].filter(Boolean).join(" + ");
  set("sum-preferences", [`rate $${$("bRate") ? $("bRate").value || "—" : "—"}/kWh`,
    "alerts: " + delivery, "tab order", "data & diagnostics"].join(" · "));
  const pref = $("pill-preferences");
  if (pref) { pref.textContent = "Alerts: " + delivery; pref.className = "pill off"; }
}
function nightSummaryText() {
  const nq = window._nightQuiet;
  const on = $("sNightQuiet") ? $("sNightQuiet").checked : true;
  if (!on) return "night rest off";
  if (!nq) return "rests sunset→sunrise";
  if (nq.source === "zip") return `sunset ${fmtClockTs(nq.sunset_ts)} · sunrise ${fmtClockTs(nq.sunrise_ts)} (ZIP ${nq.zip})${nq.quiet ? " · resting now" : ""}`;
  return "night rest 6:00 PM–7:00 AM (add forecast ZIP for sunset/sunrise)";
}
function updateNightSunNote() {
  const el = $("nqSunTimes"); if (!el) return;
  const nq = window._nightQuiet;
  const on = $("sNightQuiet") ? $("sNightQuiet").checked : true;
  if (!on) { el.textContent = "Night rest is off — the gateway is contacted around the clock."; return; }
  if (nq && nq.source === "zip") el.textContent =
    `For ZIP ${nq.zip}${nq.place ? " (" + nq.place + ")" : ""}: sunset ${fmtClockTs(nq.sunset_ts)}, sunrise ${fmtClockTs(nq.sunrise_ts)}. ` +
    `The gateway rests ${fmtClockTs(nq.quiet_start_ts)}–${fmtClockTs(nq.resume_ts)} (30 minutes after sunset until 30 minutes before sunrise): ` +
    "no polling, streaming, or device-list fetches; Sense keeps home and grid live, and Save & test connection still works on demand.";
  else el.textContent =
    "No forecast ZIP coordinates yet, so night rest uses a fixed 6:00 PM–7:00 AM local window. " +
    "Add your ZIP in the Solar forecast card and sunset/sunrise will be computed for that ZIP. " +
    "While resting there is no polling or streaming; Sense keeps home and grid live.";
}
function updateSettingsChips(part) {
  Object.assign(chipState, part || {});
  const set = (id, text, cls) => { const el = $(id); if (el) { el.textContent = text; el.className = "pill " + cls; } };
  if (chipState.nightQuiet && chipState.nightQuiet.quiet)
    set("pill-pvs", `Resting until sunrise ${fmtClockTs(chipState.nightQuiet.resume_ts)}`, "off");
  else if (chipState.gateway !== undefined)
    set("pill-pvs", chipState.gateway
      ? "Connected · " + (pvsModeValue() === "websocket" ? "live stream" : "gentle polling")
      : "Offline", chipState.gateway ? "on" : "warn");
  const sn = chipState.sense;
  if (sn !== undefined) {
    if (!sn || !sn.configured) set("pill-sense", "Not set up", "off");
    else if ($("nEnabled") && !$("nEnabled").checked) set("pill-sense", "Off", "off");
    else if (sn.ok) set("pill-sense", "Connected", "on");
    else set("pill-sense", "Offline", "warn");
  }
  const bf = chipState.backfill;
  if (bf !== undefined && bf) {
    if (bf.running) set("pill-backfill", "Running", "on");
    else if (bf.error) set("pill-backfill", "Last run failed", "warn");
    else if (chipState.backfillOn) set("pill-backfill", "On", "on");
    else set("pill-backfill", "Off", "off");
  } else if (chipState.backfillOn !== undefined) {
    set("pill-backfill", chipState.backfillOn ? "On" : "Off", chipState.backfillOn ? "on" : "off");
  }
  if (chipState.forecast !== undefined)
    set("pill-forecast", chipState.forecast ? "On" : "Off", chipState.forecast ? "on" : "off");
  updateCardSummaries();
}
function toggleSettingsCard(card, force) {
  const body = document.querySelector(`[data-card-body="${card}"]`);
  const btn = document.querySelector(`[data-configure="${card}"]`);
  if (!body) return;
  const open = force !== undefined ? force : body.classList.contains("hidden");
  body.classList.toggle("hidden", !open);
  if (btn) { btn.textContent = open ? "Close" : "Configure"; btn.setAttribute("aria-expanded", String(open)); }
  return open;
}
async function saveCardInternal(card) {
  const msg = document.querySelector(`[data-save-msg="${card}"]`);
  const d = await postJSON("/api/config", cardBody(card));
  if (msg) msg.textContent = d.ok
    ? (card === "pvs" ? (d.connected ? "Saved & connected." : (window._nightQuiet && window._nightQuiet.quiet) ? "Saved. Gateway resting until sunrise." : "Saved. Gateway not answering yet: " + (d.last_error || "")) : "Saved.")
    : "Save failed";
  if (d.ok) {
    cardSnapshots[card] = cardState(card);
    refreshDirtyFlag();
    updateSettingsChips({backfillOn: $("bfEnabled").checked, forecast: !!$("fZip").value.trim()});
  }
  refreshStatus();
  return d;
}
(function initSettingsCards() {
  const view = $("view-settings"); if (!view) return;
  view.querySelectorAll("[data-configure]").forEach(btn =>
    btn.addEventListener("click", () => toggleSettingsCard(btn.dataset.configure)));
  view.querySelectorAll("[data-save-card]").forEach(btn =>
    btn.addEventListener("click", () => saveCardInternal(btn.dataset.saveCard)));
  view.addEventListener("input", () => { refreshSettingsVisibility(); refreshDirtyFlag(); });
  view.addEventListener("change", () => { refreshSettingsVisibility(); refreshDirtyFlag(); });
  const mfa = $("mfaToggle");
  if (mfa) mfa.addEventListener("click", () => $("mfaWrap").classList.toggle("hidden"));
  const tz = $("bfTzToggle");
  if (tz) tz.addEventListener("click", () => $("bfTzWrap").classList.toggle("hidden"));
  view.querySelectorAll(".sec-help[data-help]").forEach(btn =>
    btn.addEventListener("click", (e) => { e.stopPropagation(); openHelp(btn.dataset.help, btn); }));
})();

// settings
async function loadSettings() {
  const c = await getJSON("/api/config");
  $("sHost").value = c.host || ""; $("sPoll").value = c.poll_seconds; $("sExpected").value = c.expected_panels;
  document.querySelectorAll('input[name="sPvsMode"]').forEach(r => { r.checked = r.value === (c.pvs_connection_mode || "poll"); });
  $("sNightQuiet").checked = c.pvs_night_quiet !== false;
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
  const bf = c.backfill || {};
  $("bfEnabled").checked = !!bf.enabled; $("bfUser").value = bf.sunstrong_username || "";
  $("bfTz").value = bf.timezone || "";
  refreshBackfillStatus();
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
  $("emailOn").checked = !!e.smtp_host;
  $("webhookOn").checked = !!(c.webhook_url || c.ha_webhook_url);
  $("bfTzWrap").classList.toggle("hidden", !$("bfTz").value);
  refreshSettingsVisibility();
  updateSettingsChips({backfillOn: !!bf.enabled, forecast: !!fo.zip});
  cardSnapshots = {};
  for (const card of SET_CARDS) cardSnapshots[card] = cardState(card);
  refreshDirtyFlag();
  updateCardSummaries();
  const h = await getJSON("/api/health");
  $("healthBox").textContent = `v${h.version} · uptime ${Math.round(h.uptime_s / 60)} min · polls ${h.poll_count} ok / ${h.poll_failures} failed · last latency ${h.last_latency_ms ?? "—"} ms · history ${h.history_records} records (${Math.round(h.history_bytes / 1024)} KB) · active alerts ${h.active_alerts} · Sense ${h.sense_ok ? "connected" : "off"} · last error: ${h.last_error || "none"}`;
  const l = await getJSON("/api/logs");
  $("logsBox").innerHTML = l.logs.map(x => `<div class="logline"><span class="sub">${new Date(x.ts * 1000).toLocaleString()}</span> [${x.kind}] ${x.msg}</div>`).join("") || "—";
}
function pvsModeValue() {
  const r = document.querySelector('input[name="sPvsMode"]:checked');
  return r ? r.value : "poll";
}
function collectSettingsBody() {
  const emailOn = $("emailOn").checked, webhookOn = $("webhookOn").checked;
  return {
    host: $("sHost").value, serial: $("sSerial").value,
    poll_seconds: Number($("sPoll").value), expected_panels: Number($("sExpected").value),
    pvs_connection_mode: pvsModeValue(),
    pvs_night_quiet: $("sNightQuiet").checked,
    system: {capacity_kw: Number($("sCapacityKw").value) || 0, panel_w: Number($("sPanelW").value) || 0},
    retention_days: Number($("sRetention").value),
    webhook_url: webhookOn ? $("wUrl").value : "", ha_webhook_url: webhookOn ? $("wHa").value : "",
    alerts: {
      gateway_offline_minutes: Number($("aOffline").value),
      low_production_enabled: $("aLowProdOn").checked, low_production_kw: Number($("aLowProdKw").value),
      low_production_start: $("aLowProdStart").value, low_production_end: $("aLowProdEnd").value,
      missing_inverters_enabled: $("aMissingOn").checked,
      low_daily_enabled: $("aLowDailyOn").checked, low_daily_kwh: Number($("aLowDailyKwh").value),
      low_daily_after: $("aLowDailyAfter").value, underperform_ratio: Number($("aUnder").value)},
    email: emailOn ? {smtp_host: $("eHost").value, smtp_port: Number($("ePort").value), username: $("eUser").value,
            password: $("ePass").value, from: $("eFrom").value, to: $("eTo").value, use_tls: $("eTls").checked}
          : {smtp_host: "", smtp_port: Number($("ePort").value) || 587, username: $("eUser").value,
            password: "", from: $("eFrom").value, to: "", use_tls: $("eTls").checked},
    sense: {enabled: $("nEnabled").checked, email: $("nEmail").value, password: $("nPass").value,
            mode: $("nMode").value, source: $("nSource").value,
            alerts_enabled: $("nAlerts").checked, long_run_hours: Number($("nLongHours").value) || 2},
    backfill: {enabled: $("bfEnabled").checked, sunstrong_username: $("bfUser").value,
               sunstrong_password: $("bfPass").value, timezone: $("bfTz").value.trim()},
    billing: {rate_usd: Number($("bRate").value) || 0, fixed_charges_usd: Number($("bFixed").value) || 0,
              cycle_start_day: Math.min(28, Math.max(1, Number($("bCycleDay").value) || 1))},
    forecast: {zip: $("fZip").value.trim(), tilt: Math.min(90, Math.max(0, Number($("fTilt").value) || 35)),
               azimuth: Math.min(359, Math.max(0, Number($("fAz").value) || 180))},
    ui: {tab_order: tabOrderEdit}
  };
}
$("nTest").onclick = async () => {
  $("nTestMsg").textContent = "Saving the Sense card, then testing…";
  $("nEnabled").checked = true;  // testing implies you want it on
  refreshSettingsVisibility();
  await saveCardInternal("sense");
  const d = await postJSON("/api/test-sense", {mfa_code: $("nMfa").value});
  $("nTestMsg").textContent = d.ok
    ? `Sense OK — home ${Math.round(d.home_w)} W · solar ${Math.round(d.solar_w)} W`
    : ("Sense test failed: " + (d.error || (d.missing && d.missing.length ? "not configured — missing " + d.missing.join(", ") : "not configured")));
  if (!d.ok && /mfa|two.factor|code/i.test(d.error || "")) $("mfaWrap").classList.remove("hidden");
  refreshStatus();
};
async function refreshBackfillStatus() {
  try {
    const s = await getJSON("/api/backfill/status");
    const el = $("bfStatus"); if (!el) return;
    el.textContent = "Backfill status: " + (s.running ? "running…"
      : s.error ? "last run failed — " + s.error
      : s.last_run ? `last run ${new Date(s.last_run * 1000).toLocaleString()} — ${s.detail || (s.added + " records added")}`
      : s.configured ? "ready — no run yet" : "enter your SunStrong login, save, then backfill");
    updateSettingsChips({backfill: s});
    if (s.running) setTimeout(refreshBackfillStatus, 3000);
  } catch (e) {}
}
$("bfRun").onclick = async () => {
  $("bfMsg").textContent = "Saving the backfill card, then backfilling…";
  await saveCardInternal("backfill");
  const d = await postJSON("/api/backfill/run");
  $("bfMsg").textContent = d.ok ? "Backfill started — watch the status line." : ("Backfill not started: " + (d.error || ""));
  refreshBackfillStatus();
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
// ---- Settings category help: a ? button in each panel header opens a
// ---- popup explaining every input in that category, with example values ----
const SECTION_HELP = {};
SECTION_HELP["Connection"] = {
  intro: "How the dashboard reaches your PVS6 solar gateway.",
  foot: "Changes take effect when you press this card's 💾 Save button.",
  fields: [
    ["Gateway IP address", "The gateway's address on your home network — the dashboard talks to it directly on your LAN. Find it in your router's connected-devices list.", "192.168.1.50"],
    ["Gateway serial", "The serial number on the gateway's label. It is only used to log in to your own gateway (the login password is its last 5 characters) and stays in a local file on this computer. Leave blank to keep the saved one.", "the code on the PVS6 sticker"],
    ["Check every 15 minutes (gentle polling)", "Asks the gateway for live data every 15 minutes and the full device list hourly, with 15/30/60-minute backoff after failures. Gentlest on the gateway; PVS6 values update in steps between checks (Sense still streams live). Choose this if the gateway has been going offline.", ""],
    ["Live stream (WebSocket)", "The gateway pushes solar/home/grid about every second — no live-data polling, only the hourly device list still touches it. Trade-off: on some gateways the stream goes stale after several minutes. Fast-reconnect experiment: the dashboard detects that (no message for 45 seconds), shows Sense solar meanwhile if Sense is set up, and reconnects after 60 seconds — at most 12 fast reconnects per hour, then it falls back to a 15-minute retry. If connecting itself fails, it backs off 15/30/60 minutes and leaves the gateway alone. Each cycle is logged (connected time, frames, gap) so you can judge whether the experiment works; if the gateway wedges for longer, switch back to gentle polling. A stale stream is not lost data — history backfill fills the gap.", ""],
    ["Background poll interval (seconds)", "Minimum spacing between PVS6 polls in polling mode. Gentle polling caps livedata at every 15 minutes and the full device list at hourly, even with a dashboard open; a slower value here still wins.", "900"],
    ["Save & test connection", "Button: saves this card first, then tries the gateway right away and reports back — use it after changing the IP address. Each Settings card saves on its own; the ● unsaved badge means that card has edits not yet saved.", ""],
    ["Grid in / grid out", "Grid in means your home is pulling power from the utility; grid out means excess solar is being exported. The PVS6 reports net power positive when importing — the dashboard converts that sign, so solar + grid in = home usage.", ""],
    ["Header icons", "The Gateway and Sense icons at the top right show connection status (dot = connected, slash = offline, grey = resting overnight). Click one to jump here with its card open.", ""],
    ["Rest gateway at night (sunset to sunrise)", "If you're facing gateway issues, use this setting to prevent polling during night time (sunset to sunrise, based on your ZIP code). This doesn't impact Sense. On by default. Sunset and sunrise are computed for your forecast ZIP code (Solar forecast card) — the card summary shows tonight's times so you can check them. The gateway rests from 30 minutes after sunset until 30 minutes before sunrise: no polling, no live stream, no device-list fetches, and no gateway-offline alerts. Sense keeps home and grid live overnight, solar reads ~0, and contact resumes before sunrise with a backfill run. Save & test connection still works on demand while resting. Without a forecast ZIP, a fixed 6:00 PM–7:00 AM window is used instead. Turn this off to contact the gateway around the clock.", "checked"]
  ]
};
SECTION_HELP["Solar & rates"] = {
  intro: "Your system's size, and the bill numbers behind every cost estimate.",
  foot: "Changes take effect when you press this card's 💾 Save button.",
  fields: [
    ["System size (kW)", "Your system's nameplate size. It powers the capacity bar and the forecast. Leave blank to calculate it as panel watts × expected panels.", "8.0"],
    ["Panel rating (watts)", "The rated watts of one panel, from its spec sheet.", "400"],
    ["Panels / inverters expected", "How many inverters the Devices tab expects; any that stop reporting get flagged. 0 = auto (learned from the gateway).", "20"],
    ["Electric rate ($/kWh)", "Your all-in price per kWh — supply + delivery + per-kWh fees — from your bill. Costs and savings everywhere use this rate.", "0.15"],
    ["Fixed charges per bill ($)", "The flat monthly charges solar can't offset — the customer charge and fixed fees — from your bill.", "12.00"],
    ["Billing cycle starts on day of month", "The day your billing cycle begins, from the service period printed on your bill. The cycle card counts from this day each month.", "1"]
  ]
};
SECTION_HELP["Sense"] = {
  intro: "Sense is a home energy monitor with clamps on your mains. Connected here, it supplies the Home usage numbers; solar normally stays with the PVS6, with Sense as the fallback when the gateway is down.",
  foot: "Changes take effect when you press this card's 💾 Save button.",
  fields: [
    ["Use Sense for home usage", "Master switch for the Sense integration. The Sense tab only appears when an account email and password are saved below.", "checked"],
    ["Sense account email", "The email address you sign in to the Sense phone app with.", "you@example.com"],
    ["Sense password", "Your Sense app password, stored only in the local config file on this computer. Leave blank to keep the saved one.", "••••••••"],
    ["Home usage measured by", "Which meter the Overview and Live tabs trust for Home usage. 'Sense' falls back to the PVS6 automatically if Sense disconnects; 'Gateway' keeps Home usage on the PVS6. Either way, if the gateway is down and Sense is configured, solar falls back to Sense. This is separate from update frequency, below.", "Sense"],
    ["Sense updates", "Live stream holds Sense's realtime feed open for ~1-second updates; Every ~30 seconds fetches periodically instead. Live stream is the better default.", "Live stream"],
    ["MFA code", "Only if your Sense account has two-factor authentication: press the two-factor button, type the current 6-digit code from your authenticator app, then press Save & test Sense connection right away — codes expire fast.", "123456"],
    ["Save & test Sense connection", "Button: saves the Sense card first, then signs in with the details above and shows the result next to 'Sense status'.", ""]
  ]
};
SECTION_HELP["History & backfill"] = {
  intro: "Fills history gaps from when this dashboard was off, using hourly cloud data. SunStrong supplies production (free tier: per-panel hourly; premium accounts get full system data, detected automatically). Sense supplies consumption plus provisional production. The two sides run independently — if one login fails, the other still fills its half, and the status line says which part is pending.",
  foot: "Automatic runs happen on dashboard startup when enabled. Save & backfill now saves this card first, then runs.",
  fields: [
    ["Fill history gaps automatically on startup", "On each dashboard start, look for gaps longer than 2 hours (most recent 31 days) and fill the missing hours. Only empty hours are filled — live records are never overwritten, and re-running is safe. Sense production values are provisional: when SunStrong production later arrives, it replaces them.", "on"],
    ["SunStrong username / password", "The same login as the SunStrong phone app. Stored only in config.json on this computer, never exported or logged. Leave the password blank to keep the saved one. Sense consumption uses your Sense login from the Sense card.", "you@example.com"],
    ["Site timezone", "Timezone the hourly buckets align to. Blank uses the timezone SunStrong has for your site, which is normally correct.", "America/Chicago"],
    ["Save & backfill now", "Button: saves this card and runs one backfill pass in the background; the status line reports records added or the error.", ""]
  ]
};
SECTION_HELP["Forecast"] = {
  intro: "Powers the Forecast tab — expected solar production for your roof, from Forecast.Solar (free, no account needed). The last good forecast is cached on disk, so restarts don't refetch; if the service rate-limits (HTTP 429), the dashboard backs off and shows the cached forecast labelled with its update time, or a clearly-labelled Open-Meteo estimate. Forecast-vs-actual grading uses only real Forecast.Solar captures — estimates never count, and days with no data show as gaps, not zeros.",
  foot: "Changes take effect when you press 💾 Save forecast. The Forecast tab appears once a ZIP code is saved.",
  fields: [
    ["ZIP code", "Locates the forecast for your home.", "90210"],
    ["Roof tilt (degrees)", "How sloped the panels are: 0 = flat, most pitched roofs are 25–40, 90 = mounted on a wall.", "35"],
    ["Panels face (compass degrees)", "The direction the panels face: 90 = east, 180 = south, 270 = west. South is best in the northern hemisphere.", "180"]
  ]
};
SECTION_HELP["Alerts & delivery"] = {
  intro: "When a rule fires, the alert appears in the Alerts tab and as a banner, and is sent by email or webhook if those are set up below.",
  foot: "Changes take effect when you press this card's 💾 Save button.",
  fields: [
    ["Gateway offline after (minutes)", "Alert when the gateway has sent no successful update (poll or stream) for this long — usually means the gateway lost power or network, or its IP address changed.", "5"],
    ["Low production rule enabled", "Alert when solar output stays below the threshold during the window below — catches a tripped breaker or a failed gateway on a sunny day.", "checked"],
    ["Low production threshold (kW)", "Output below this during the window counts as 'low'.", "0.5"],
    ["Low production window start / end", "The hours the low-production rule watches — pick the sunniest part of your day.", "10:00 – 14:00"],
    ["Missing inverters rule enabled", "Alert when an expected inverter stops reporting.", "checked"],
    ["Low daily production rule enabled", "Alert in the evening if the whole day produced less than the threshold below.", "checked"],
    ["Low daily threshold (kWh)", "Days under this total trigger the alert — set it below a typical poor-weather day to avoid noise.", "5"],
    ["Low daily check after", "The alert is evaluated at this time, once the day is mostly done.", "18:00"],
    ["Underperforming if lifetime below % of average", "On the Devices tab, an inverter is flagged when its lifetime output is under this share of the fleet average — 0.88 means 88%. Catches shading or a weak panel.", "0.88"],
    ["Sense appliance alerts", "Get an alert when a Sense appliance finishes a run, or runs longer than the limit below. Delivered the same way as other alerts (banner, email, webhook).", "checked"],
    ["Long-run alert after (hours)", "How long an appliance may run continuously before the 'running too long' alert fires.", "2"],
    ["Email alerts (SMTP)", "Sends alert emails through your own mail account. Every field must be filled in for email alerts to work. Turning it off and saving disables email (clears the SMTP host and recipient; other fields are kept).", ""],
    ["SMTP host", "Your provider's outgoing mail server.", "smtp.gmail.com"],
    ["SMTP port", "587 for STARTTLS, 465 for SSL.", "587"],
    ["Username", "Usually your full email address.", "you@gmail.com"],
    ["Password / app password", "For Gmail, create an 'app password' in your Google account — your normal password won't work there. Leave blank to keep the saved one.", "a 16-character app password"],
    ["From", "The address alerts are sent from — usually the same as the username.", "you@gmail.com"],
    ["To", "Where alerts are delivered. Can be the same address, or a different one.", "you@gmail.com"],
    ["Use STARTTLS", "On for port 587; off for port 465 (SSL).", "checked for port 587"],
    ["Webhook / Home Assistant delivery", "Lets other systems react to alerts. Turning it off and saving clears both URLs.", ""],
    ["Webhook URL", "Every new alert is POSTed to this address as JSON. Point it at your own endpoint or an automation service.", "https://example.com/hooks/solar-alerts"],
    ["Home Assistant webhook URL", "A webhook trigger URL from Home Assistant — create an automation with a Webhook trigger there and paste its URL here.", "https://homeassistant.local/api/webhook/solar_alerts"]
  ]
};
SECTION_HELP["Data & appearance"] = {
  intro: "Tab order, history retention, settings backup, and diagnostics.",
  foot: "Tab order and retention take effect on 💾 Save preferences. Export, import and rebuild act immediately.",
  fields: [
    ["Tab rows", "Drag a row by its ⠿ handle, or use its ↑ / ↓ buttons, to move it. The new order applies when you press 💾 Save preferences.", "Overview first, Settings last"],
    ["Sense and Forecast rows", "These tabs only show in the menu when their feature is set up — Sense needs saved account info, Forecast needs a saved ZIP code — wherever they sit in this list.", ""],
    ["Data retention (days)", "How many days of history to keep before older data is pruned. 0 = keep forever.", "365"],
    ["The export / import text box", "Export fills it with your settings as JSON text; Import reads what you paste here. The PVS6 serial and passwords are never exported.", ""],
    ["Export config", "Button: writes your current saved settings into the box so you can copy them into a file.", ""],
    ["Import config", "Button: applies the pasted settings immediately. Your saved serial and passwords are kept unless the pasted config includes new ones.", ""],
    ["Rebuild summaries from raw data", "Button: recomputes the daily totals and charts from the raw history file. Use it if numbers look wrong after an outage or a clock change. Nothing is deleted.", ""],
    ["API health", "Live status of the collector: app version, last successful poll, and recent errors.", ""],
    ["Collector logs", "The server's most recent log lines. Repeated gateway failure or 'stream stale' lines mean the gateway can't be reached or its stream dropped — check its power, network, and IP address first.", ""]
  ]
};

// Regroup category help into the five status cards (field text/examples unchanged).
SECTION_HELP["PVS6 gateway"] = {
  intro: SECTION_HELP["Connection"].intro + " System size lives here too, since the forecast and capacity bar read it. This card saves on its own — other cards keep their own unsaved edits.",
  foot: "Changes take effect when you press 💾 Save gateway.",
  fields: SECTION_HELP["Connection"].fields.concat(SECTION_HELP["Solar & rates"].fields.slice(0, 3))
};
SECTION_HELP["Preferences"] = {
  intro: "Electric bill numbers, alert rules and delivery, tab order, and data tools.",
  foot: "Changes take effect when you press 💾 Save preferences. Export, import and rebuild act immediately.",
  fields: SECTION_HELP["Solar & rates"].fields.slice(3)
    .concat(SECTION_HELP["Alerts & delivery"].fields, SECTION_HELP["Data & appearance"].fields)
};
delete SECTION_HELP["Connection"];
delete SECTION_HELP["Solar & rates"];
delete SECTION_HELP["Alerts & delivery"];
delete SECTION_HELP["Data & appearance"];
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
