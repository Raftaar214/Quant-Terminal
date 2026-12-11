"use strict";
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const page = $("#page");
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const icon = (name) => `<svg class="icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${ICONS[name]}</svg>`;
const clone = (v) => JSON.parse(JSON.stringify(v));
const inr = (v, d = 0) => v === null || v === undefined ? "n/a" : Number(v).toLocaleString("en-IN", { maximumFractionDigits: d, minimumFractionDigits: d });
const signed = (v) => v === null || v === undefined ? "n/a" : `${v > 0 ? "+" : v < 0 ? "-" : ""}₹${inr(Math.abs(v))}`;
const tone = (v) => v > 0 ? "gain" : v < 0 ? "loss" : "";
const pct = (v) => v === null || v === undefined ? "n/a" : `${inr(v, 2)}%`;
const num = (v, d = 2) => v === null || v === undefined ? "n/a" : inr(v, d);

let timer = null;
const repeat = (fn, ms) => { clearInterval(timer); timer = setInterval(fn, ms); };

class ApiError extends Error { constructor(status, body) { super(body.detail || `Request failed (${status})`); this.status = status; this.body = body; } }
async function api(path, options = {}) {
  const init = { ...options };
  if (init.body !== undefined) { init.headers = { "Content-Type": "application/json" }; init.body = JSON.stringify(init.body); }
  const response = await fetch(path, init);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(body.detail) ? body.detail.map((d) => d.msg).join(", ") : body.detail;
    throw new ApiError(response.status, { ...body, detail });
  }
  return body;
}
function toast(text, bad = false) {
  const item = document.createElement("div");
  item.textContent = text; if (bad) item.className = "bad";
  $("#toast").append(item); setTimeout(() => item.remove(), bad ? 7000 : 3500);
}
const fail = (error) => toast(error.message || String(error), true);

function dataNotFound(missing) {
  return `<div class="notice stop" role="alert"><strong>Data not found</strong>The backtest stopped because these files are missing:<ul>${(missing || []).map((m) => `<li>${esc(m)}</li>`).join("")}</ul>
  <p class="small" style="margin:8px 0 0">Add them to the project's data folder, then run the backtest again. <a href="#data">See the file layout</a></p></div>`;
}

/* Charts */
function lineChart(el, rows, { value, area = false, color = "var(--gain)", height = 240, label = "" }) {
  if (!rows.length) { el.innerHTML = `<p class="muted">No values to chart.</p>`; return; }
  const W = 1000, H = height, L = 78, R = 12, T = 12, B = 26;
  const values = rows.map(value), low = Math.min(0, ...values), high = Math.max(0, ...values), span = high - low || 1;
  const x = (i) => L + (rows.length === 1 ? 0 : i * (W - L - R) / (rows.length - 1)), y = (v) => T + (high - v) * (H - T - B) / span;
  const line = values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join("");
  const ticks = [high, (high + low) / 2, low], every = Math.max(1, Math.floor(rows.length / 6));
  const dates = rows.map((r, i) => i % every === 0 ? `<text x="${x(i)}" y="${H - 7}" font-size="13" fill="var(--muted)" text-anchor="middle">${esc(String(r.date).slice(2, 7))}</text>` : "").join("");
  el.innerHTML = `<div class="chart"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(label)}">
    ${ticks.map((t) => `<line x1="${L}" x2="${W - R}" y1="${y(t)}" y2="${y(t)}" stroke="var(--line)"/><text x="${L - 8}" y="${y(t) + 4}" font-size="13" text-anchor="end" fill="var(--muted)">${inr(t)}</text>`).join("")}
    <line x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}" stroke="var(--muted)"/>
    ${area ? `<path d="${line}L${x(rows.length - 1)} ${y(0)}L${x(0)} ${y(0)}Z" fill="${color}" opacity=".25"/>` : ""}
    <path d="${line}" fill="none" stroke="${color}" stroke-width="2" vector-effect="non-scaling-stroke"/>${dates}
    <line class="cross" y1="${T}" y2="${H - B}" stroke="var(--saffron)" stroke-width="2" visibility="hidden"/></svg><div class="tip"></div></div>`;
  const box = $(".chart", el), svg = $("svg", el), cross = $(".cross", el), tip = $(".tip", el);
  box.addEventListener("pointermove", (event) => {
    const rect = svg.getBoundingClientRect(), at = (event.clientX - rect.left) * W / rect.width;
    const i = Math.max(0, Math.min(rows.length - 1, Math.round((at - L) * (rows.length - 1) / (W - L - R))));
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
    tip.style.display = "block"; tip.textContent = `${rows[i].date}: ${signed(values[i])}`;
    tip.style.left = `${Math.min(rect.width - 170, Math.max(0, x(i) * rect.width / W + 8))}px`;
  });
  box.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); tip.style.display = "none"; });
}
function barChart(el, rows, label) {
  if (!rows.length) { el.innerHTML = `<p class="muted">No values to chart.</p>`; return; }
  const W = 1000, H = 200, L = 78, R = 10, T = 10, B = 26, vals = rows.map((r) => r.pnl), low = Math.min(0, ...vals), high = Math.max(0, ...vals), span = high - low || 1;
  const band = (W - L - R) / rows.length, y = (v) => T + (high - v) * (H - T - B) / span, every = Math.max(1, Math.ceil(rows.length / 12));
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(label)}" style="display:block;width:100%;height:auto">
    <text x="${L - 8}" y="${y(high) + 4}" font-size="13" text-anchor="end" fill="var(--muted)">${inr(high)}</text><text x="${L - 8}" y="${y(low) + 4}" font-size="13" text-anchor="end" fill="var(--muted)">${inr(low)}</text>
    <line x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}" stroke="var(--muted)"/>
    ${rows.map((r, i) => `<rect x="${L + i * band + 1}" width="${Math.max(band - 2, 1)}" y="${Math.min(y(r.pnl), y(0))}" height="${Math.max(Math.abs(y(r.pnl) - y(0)), 1)}" fill="${r.pnl >= 0 ? "var(--gain)" : "var(--loss)"}"><title>${esc(r.period)}: ${signed(r.pnl)}</title></rect>${i % every === 0 ? `<text x="${L + i * band + band / 2}" y="${H - 7}" font-size="13" text-anchor="middle" fill="var(--muted)">${esc(r.period.slice(2))}</text>` : ""}`).join("")}</svg>`;
}
function curves(daily, key = "pnl") {
  let total = 0, peak = 0;
  return daily.map((d) => { total += d[key]; peak = Math.max(peak, total); return { date: d.date, equity: total, drawdown: total - peak }; });
}

/* Data page */
async function showData() {
  const catalog = await api("/api/data/catalog");
  const status = { ok: ["Ready", "good"], warning: ["Ready with warnings", "warn"], error: ["Has errors", "bad"], not_prepared: ["Files found, not checked", "warn"], not_found: ["Data not found", "bad"] };
  page.innerHTML = `<h1>Data</h1><p class="lede">Backtests read only the candle files in your data folder.</p>
  ${catalog.any_data ? "" : `<div class="notice stop" role="alert"><strong>Data not found</strong>No candle files are in <code>${esc(catalog.data_dir)}</code> yet. Backtests stay stopped until you add them.</div>`}
  ${catalog.unassigned_files.length ? `<div class="notice warn"><strong>Files without a symbol</strong>Put NIFTY or SENSEX in the folder or file name: ${catalog.unassigned_files.slice(0, 6).map(esc).join(", ")}</div>` : ""}
  <section class="panel"><h2>Candle files</h2><div class="table-wrap"><table><thead><tr><th>Symbol</th><th>Status</th><th class="num">Option files</th><th class="num">Spot files</th><th class="num">Futures files</th><th class="num">Option bars</th><th class="num">Expiries</th><th>Dates</th><th></th></tr></thead>
  <tbody>${catalog.symbols.map((s) => `<tr><td><b>${esc(s.symbol)}</b></td><td><span class="tag ${status[s.status][1]}">${status[s.status][0]}</span></td><td class="num">${s.option_files}</td><td class="num">${s.spot_files}</td><td class="num">${s.future_files}</td><td class="num">${s.option_rows ? inr(s.option_rows) : ""}</td><td class="num">${s.expiries ?? ""}</td><td>${s.first_day ? `${esc(s.first_day)} to ${esc(s.last_day)}` : ""}</td>
  <td>${s.option_files && s.spot_files ? `<button data-prepare="${esc(s.symbol)}">${icon("refresh-cw")}Check files</button>` : ""}</td></tr>
  ${(s.issues || []).map((i) => `<tr><td></td><td colspan="8" class="small"><span class="tag ${i.level === "error" ? "bad" : "warn"}">${i.level === "error" ? "Error" : "Warning"}</span> ${esc(i.message)} ${i.count ? `(${inr(i.count)})` : ""}</td></tr>`).join("")}`).join("")}</tbody></table></div></section>
  <section class="panel"><h2>Where to put your files</h2><p>CSV or Parquet, 1-minute candles. Include the symbol in the folder name.</p>
  <div class="table-wrap"><table><thead><tr><th>Folder</th><th>Required columns</th></tr></thead><tbody>
  <tr><td><code>data/options/NIFTY/</code><br><code>data/options/SENSEX/</code></td><td>timestamp, expiry, strike, option type (CE or PE), open, high, low, close. Delta, volume and OI are optional.</td></tr>
  <tr><td><code>data/spot/NIFTY/</code><br><code>data/spot/SENSEX/</code></td><td>timestamp and close. Open, high and low are optional.</td></tr>
  <tr><td><code>data/futures/NIFTY/</code><br><code>data/futures/SENSEX/</code></td><td>Only for ORB on futures: timestamp, open, high, low, close.</td></tr></tbody></table></div></section>`;
  $$("[data-prepare]").forEach((button) => button.addEventListener("click", async () => {
    button.disabled = true; button.textContent = "Checking files";
    try { await api(`/api/data/prepare/${button.dataset.prepare}`, { method: "POST" }); toast("Files checked"); } catch (error) { fail(error); }
    showData();
  }));
}

/* Backtest form */
const RULES = { delta: ["Delta", "delta"], atm_offset: ["Strikes from ATM", "n"], atm_points: ["Points from ATM", "points"], premium: ["Premium", "premium"], pct_straddle: ["% of straddle", "pct"] };
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"];
const form = { draft: null, id: null, rates: null, symbols: [], list: [], codeFiles: [], pendingCode: null, savedSnapshot: "", from: "2024-01-01", to: new Date().toISOString().slice(0, 10), checkTimer: null };
const groups = () => [form.draft, ...(form.draft.structures || [])];
const starterLegs = () => ({ preset: "custom", list: ["CE", "PE"].map((type) => ({ action: "SELL", type, lots: 1, strike: { rule: "delta", delta: 20, tolerance: 5 } })) });
const starterSchedule = () => [{ start: "09:20", end: "09:20", every_min: 1 }];
const ORB_DEFAULTS = { range_start: "09:15", range_minutes: 15, timeframe: 1, direction: "both", instrument: "short_option", strike: { rule: "delta", delta: 30, tolerance: 5 }, lots: 1, buffer: 0, last_entry: "14:30", exit_time: "15:15", max_trades_per_day: 1, reverse_on_opposite: false, reset_inside: false, signal_stop: "none", stop_trigger: "close", premium_stop_x: null, target_mode: "none", target_value: null, option_trail_pct: null, range_min: null, range_max: null, dte_min: null, dte_max: null };
function getPath(path) { return path.split(".").reduce((o, k) => o?.[k], form.draft); }
function setPath(path, value) { const keys = path.split("."), last = keys.pop(); let o = form.draft; for (const k of keys) { o[k] ??= {}; o = o[k]; } o[last] = value; }
const input = (label, path, type = "number", extra = "") => `<label class="field">${esc(label)}<input data-path="${path}" type="${type}" value="${esc(getPath(path) ?? "")}" ${type === "number" ? 'step="any"' : ""} ${extra}></label>`;
const select = (label, attr, value, options) => `<label class="field">${esc(label)}<select ${attr}>${options.map(([v, t]) => `<option value="${esc(v)}" ${String(v) === String(value) ? "selected" : ""}>${esc(t)}</option>`).join("")}</select></label>`;
const pick = (label, path, options, fallback) => select(label, `data-choice="${path}"`, getPath(path) ?? fallback, options);
const tick = (label, path) => `<label class="check"><input type="checkbox" data-flag="${path}" ${getPath(path) ? "checked" : ""}>${esc(label)}</label>`;
const NEW_STRATEGY = "new";
const blankStrategy = () => ({
  name: "", underlying: "NIFTY", data_source: "nifty", extra_symbols: [], capital: null, lots_per_entry: 1, multi_symbol: "portfolio", risk_free_pct: 6,
  expiry: { which: "current_week" }, entry_days: { dte: [] }, schedule: starterSchedule(),
  legs: { preset: "custom", list: [{ action: "SELL", type: "CE", lots: 1, strike: { rule: "atm_offset", n: 0, tolerance: 5 } }] },
  stop: { mode: "none" }, target: { mode: "none" }, delta_exit: { mode: "none" }, exit: { hold: "to_expiry" }, daily_limit: {}, entry_filter: {},
  fill_buffer_min: 5, costs: { slippage_pct: 0, slippage_min_points: 0, brokerage_per_order: 0 },
});
function applyNewSymbols(changed) {
  const chosen = form.symbols.filter((s) => s.on).map((s) => s.symbol);
  if (!chosen.length) { changed.checked = true; form.symbols.find((s) => s.symbol === changed.dataset.symbol).on = true; return; }
  form.draft.underlying = chosen[0];
  form.draft.data_source = chosen[0].toLowerCase();
  form.draft.extra_symbols = chosen.slice(1).map((symbol) => ({ data_source: symbol.toLowerCase() }));
  checkDraft();
}
const strategyType = () => form.draft.orb ? "orb" : form.draft.premium_trigger ? "premium" : form.draft.code ? "code" : "schedule";

function setStrategyType(type) {
  const d = form.draft;
  delete d.orb; delete d.premium_trigger; delete d.code;
  if (type === "orb") d.orb = clone(ORB_DEFAULTS);
  if (type === "premium") d.premium_trigger = { rise_from_low_pct: 5, first_sale: true, max_sales: 10, day_stop_mode: "none", day_stop_value: null, day_target_pct: null };
  if (type === "code") d.code = { file: form.pendingCode || form.codeFiles[0]?.file || "", params: {} };
  if (type === "schedule" || type === "premium") { d.schedule ??= starterSchedule(); d.legs = d.legs?.list ? d.legs : starterLegs(); }
  if (type === "premium") delete d.structures;
  if (["orb", "code"].includes(type)) d.capital ??= 500000;
}
function groupHtml(group, g) {
  const times = group.schedule.map((w, i) => `<tr><td><input aria-label="Start" type="time" data-window="${g}.${i}.start" value="${esc(w.start)}"></td><td><input aria-label="End" type="time" data-window="${g}.${i}.end" value="${esc(w.end)}"></td><td><input aria-label="Every minutes" type="number" min="1" data-window="${g}.${i}.every_min" value="${esc(w.every_min ?? 1)}"></td><td><button type="button" data-remove-window="${g}.${i}" ${group.schedule.length < 2 ? "disabled" : ""}>${icon("x")}Remove</button></td></tr>`).join("");
  const legs = group.legs.list.map((leg, i) => {
    const rule = RULES[leg.strike.rule] ? leg.strike.rule : "delta", key = RULES[rule][1];
    return `<tr><td><select aria-label="Action" data-leg="${g}.${i}.action">${["SELL", "BUY"].map((v) => `<option ${leg.action === v ? "selected" : ""}>${v}</option>`).join("")}</select></td>
    <td><select aria-label="Option type" data-leg="${g}.${i}.type">${["CE", "PE"].map((v) => `<option ${leg.type === v ? "selected" : ""}>${v}</option>`).join("")}</select></td>
    <td><input aria-label="Lots" type="number" min="0" step="any" data-leg="${g}.${i}.lots" value="${esc(leg.lots)}"></td>
    <td><select aria-label="Strike rule" data-rule="${g}.${i}">${Object.entries(RULES).map(([v, r]) => `<option value="${v}" ${rule === v ? "selected" : ""}>${r[0]}</option>`).join("")}</select></td>
    <td><input aria-label="Strike value" type="number" step="any" data-strike="${g}.${i}.${key}" value="${esc(leg.strike[key] ?? 0)}"></td>
    <td><input aria-label="Delta tolerance" type="number" step="any" data-strike="${g}.${i}.tolerance" value="${esc(leg.strike.tolerance ?? "")}" ${rule === "delta" ? "" : "disabled"}></td>
    <td><input aria-label="Minimum premium" type="number" step="any" data-strike="${g}.${i}.min_premium" value="${esc(leg.strike.min_premium ?? 0)}" ${rule === "pct_straddle" ? "" : "disabled"}></td>
    <td><button type="button" data-remove-leg="${g}.${i}" aria-label="Remove leg ${i + 1}" ${group.legs.list.length < 2 ? "disabled" : ""}>${icon("x")}Remove</button></td></tr>`;
  }).join("");
  return `<div class="stack" style="margin-bottom:18px"><div class="row between"><h3>${g === 0 ? "Main entry" : `Structure ${g}`}</h3>${g ? `<button type="button" data-remove-group="${g}">${icon("x")}Remove structure</button>` : ""}</div>
  <div class="table-wrap"><table class="legs-table"><thead><tr><th>Start</th><th>End</th><th>Every (min)</th><th></th></tr></thead><tbody>${times}</tbody></table></div>
  <div class="table-wrap"><table class="legs-table"><thead><tr><th>Action</th><th>Type</th><th>Lots</th><th>Strike rule</th><th>Value</th><th>Delta tolerance</th><th>Min premium</th><th></th></tr></thead><tbody>${legs}</tbody></table></div>
  <div class="row"><button type="button" data-add-window="${g}">${icon("plus")}Add time window</button><button type="button" data-add-leg="${g}">${icon("plus")}Add leg</button></div></div>`;
}
function exitMode() { const e = form.draft.exit || {}; return e.intraday_at ? "intraday" : e.hold_days ? "hold_days" : "to_expiry"; }
function entriesHtml(type) {
  if (type === "schedule") return `<section class="panel"><h2>Entries and legs</h2>${groups().map((g, i) => groupHtml(g, i)).join("")}<button type="button" id="add-group">${icon("plus")}Add entry structure</button></section>`;
  if (type === "premium") return `<section class="panel"><h2>Premium trigger</h2><div class="grid">${input("Rise from low (%)", "premium_trigger.rise_from_low_pct")}${input("Maximum sales a day", "premium_trigger.max_sales")}
    ${pick("Day stop", "premium_trigger.day_stop_mode", [["none", "None"], ["pct", "Percent of premium"]], "none")}${getPath("premium_trigger.day_stop_mode") === "pct" ? input("Day stop (%)", "premium_trigger.day_stop_value") : ""}${input("Day target (%)", "premium_trigger.day_target_pct")}</div>
    <div class="row" style="margin:12px 0">${tick("Sell at the first scheduled time", "premium_trigger.first_sale")}</div>${groupHtml(form.draft, 0)}</section>`;
  if (type === "orb") return `<section class="panel"><h2>Opening range breakout</h2><div class="grid">
    ${input("Range start", "orb.range_start", "time")}${input("Range minutes", "orb.range_minutes")}${input("Signal timeframe (min)", "orb.timeframe")}${pick("Direction", "orb.direction", [["both", "Both"], ["long", "Upside only"], ["short", "Downside only"]])}
    ${pick("Trade", "orb.instrument", [["short_option", "Sell option"], ["long_option", "Buy option"], ["future", "Future"]])}${getPath("orb.instrument") === "future" ? "" : input("Option delta", "orb.strike.delta")}${input("Lots", "orb.lots")}${input("Breakout buffer (points)", "orb.buffer")}
    ${input("Minimum range (points)", "orb.range_min")}${input("Maximum range (points)", "orb.range_max")}${input("Last entry", "orb.last_entry", "time")}${input("Exit time", "orb.exit_time", "time")}${input("Trades a day", "orb.max_trades_per_day")}
    ${pick("Signal stop", "orb.signal_stop", [["none", "None"], ["range_other_side", "Other side of range"]])}${pick("Stop trigger", "orb.stop_trigger", [["close", "Minute close"], ["touch", "Touch"]])}${input("Premium stop (x entry)", "orb.premium_stop_x")}
    ${pick("Target", "orb.target_mode", [["none", "None"], ["premium_multiple", "Premium multiple"]])}${getPath("orb.target_mode") === "premium_multiple" ? input("Target multiple", "orb.target_value") : ""}${input("Option trail (%)", "orb.option_trail_pct")}${input("Minimum DTE", "orb.dte_min")}${input("Maximum DTE", "orb.dte_max")}</div>
    <div class="row" style="margin-top:12px">${tick("Reverse on opposite breakout", "orb.reverse_on_opposite")}${tick("Price must return inside the range before re-entry", "orb.reset_inside")}</div></section>`;
  const params = Object.entries(form.draft.code.params || {});
  return `<section class="panel"><h2>Code strategy</h2>${form.codeFiles.length ? `<div class="grid">${select("Code file", 'id="code-file"', form.draft.code.file, form.codeFiles.map((f) => [f.file, f.file]))}</div>` : `<div class="notice warn"><strong>No code files yet</strong><a href="#code">Write or upload a code file</a> first.</div>`}
    <h3 style="margin-top:16px">Custom parameters</h3><p class="small muted">Add any name and value. Your code receives each one at the start of the run.</p>
    <div class="table-wrap"><table class="legs-table"><thead><tr><th>Name</th><th>Value</th><th></th></tr></thead><tbody>${params.map(([k, v], i) => `<tr><td><input aria-label="Parameter name" data-param-name="${i}" value="${esc(k)}"></td><td><input aria-label="Parameter value" data-param-value="${i}" value="${esc(v)}"></td><td><button type="button" data-param-remove="${i}">${icon("x")}Remove</button></td></tr>`).join("")}</tbody></table></div>
    <button type="button" id="param-add" style="margin-top:8px">${icon("plus")}Add parameter</button></section>`;
}
function renderForm() {
  const d = form.draft, type = strategyType(), stop = d.stop?.mode || "none", target = d.target?.mode || "none", mode = exitMode(), deltaMode = d.delta_exit?.mode || "none";
  const list = [[NEW_STRATEGY, "New strategy (manual)"], ...form.list.filter((s) => s.supported).map((s) => [s.id, `${s.name} (${s.id.split(":")[1]})`])];
  const rates = form.rates, days = d.entry_days || {};
  $("#form-body").innerHTML = `
  <section class="panel"><h2>Strategy and dates</h2><div class="grid">
    <div style="grid-column:span 2">${select("Start from", 'id="strategy-pick"', form.id, list)}</div>
    ${select("Strategy type", 'id="strategy-type"', type, [["schedule", "Scheduled entries"], ["orb", "Opening range breakout"], ["premium", "Premium trigger"], ["code", "My code"]])}
    <label class="field">From<input id="date-from" type="date" value="${form.from}"></label><label class="field">To<input id="date-to" type="date" value="${form.to}"></label>
    ${input("Strategy name", "name", "text")}${input("Capital (₹, blank uses margin)", "capital")}${input("Lots per entry", "lots_per_entry")}
    ${pick("Expiry", "expiry.which", [["current_week", "Current week"], ["next_week", "Next week"], ["current_month", "Current month"]], "current_week")}
    <label class="field">Entry DTE (comma list, blank for all)<input id="entry-dte" value="${esc((days.dte || []).join(","))}"></label>
    ${input("Calendar days before expiry", "entry_days.calendar_days_before_expiry")}
    ${pick("Multiple symbols", "multi_symbol", [["portfolio", "One portfolio"], ["separate", "Separate"]], "portfolio")}</div>
    <div class="row" style="margin-top:12px"><span class="muted small">Instruments:</span>${form.symbols.map((s) => `<label class="check"><input type="checkbox" data-symbol="${s.symbol}" ${s.on ? "checked" : ""}>${esc(form.labels[s.symbol] || s.symbol)}</label>`).join("")}</div><div class="row" style="margin-top:8px"><span class="muted small">Entry days:</span>${WEEKDAYS.map((w, i) => `<label class="check"><input type="checkbox" data-weekday="${i}" ${(days.weekdays || []).includes(i) ? "checked" : ""}>${w}</label>`).join("")}</div></section>
  ${entriesHtml(type)}
  <section class="panel"><h2>Exits and risk</h2><div class="grid">
    ${pick("Stop loss", "stop.mode", [["none", "None"], ["per_leg", "Per leg multiple"], ["combined", "Combined premium multiple"], ["points", "Rupee loss"], ["credit_pct", "Share of credit"]], "none")}
    ${["per_leg", "combined"].includes(stop) ? input("Stop multiple", "stop.multiplier") : stop === "points" ? input("Stop loss (₹)", "stop.amount") : stop === "credit_pct" ? input("Stop share of credit", "stop.pct") : ""}
    ${stop === "per_leg" ? input("Move stop after decay (%)", "stop.move_after_decay_pct") + input("Move stop to (% of entry)", "stop.move_to_pct") : ""}
    ${pick("Target", "target.mode", [["none", "None"], ["combined_decay", "Premium decays to"], ["credit_pct", "Share of credit"]], "none")}
    ${target === "combined_decay" ? input("Decay to (0 to 1)", "target.k") : target === "credit_pct" ? input("Target share of credit", "target.pct") : ""}
    ${pick("Delta exit", "delta_exit.mode", [["none", "None"], ["level", "Delta reaches level"], ["multiple", "Multiple of entry delta"]], "none")}
    ${deltaMode === "level" ? input("Delta level", "delta_exit.level") : deltaMode === "multiple" ? input("Delta multiple", "delta_exit.multiple") : ""}
    ${type === "orb" ? "" : select("Exit", 'id="exit-mode"', mode, [["to_expiry", "Hold to expiry"], ["intraday", "Exit at a set time"], ["hold_days", "Hold for days"]])}
    ${type === "orb" ? "" : mode === "intraday" ? input("Exit time", "exit.intraday_at", "time") : mode === "hold_days" ? input("Hold days", "exit.hold_days") + input("Exit time", "exit.at", "time") : input("Settle at (blank = market close)", "exit.settle_at", "time")}
    ${input("Daily loss limit (%)", "daily_limit.max_loss_pct")}${input("Fill wait (minutes)", "fill_buffer_min")}${input("Minimum ATM IV (%)", "entry_filter.atm_iv_min")}${input("Maximum ATM IV (%)", "entry_filter.atm_iv_max")}</div></section>
  <section class="panel"><h2>Margin</h2><p class="small muted">Used when Capital is blank.</p><div class="grid">${input("Margin per quantity (₹)", "margin_per_qty")}${input("Margin per lot (₹)", "margin_per_lot")}
    <label class="field">Margin per structure (₹, comma list)<input id="margin-structure" value="${esc((d.margin_per_structure || []).join(","))}"></label>${input("Risk free rate (%)", "risk_free_pct")}</div></section>
  <section class="panel"><h2>Slippage and costs</h2><div class="grid">${input("Slippage (%)", "costs.slippage_pct")}${input("Minimum slippage (points)", "costs.slippage_min_points")}${input("Brokerage per order (₹)", "costs.brokerage_per_order")}</div>
    <div class="table-wrap" style="margin-top:12px"><table class="legs-table"><thead><tr><th>Cost on traded value</th><th>Buy %</th><th>Sell %</th></tr></thead><tbody>
    ${[["options", "Options"], ["futures", "Futures"], ["equity_delivery", "Equity delivery"]].map(([k, t]) => `<tr><td>${t}</td><td>${esc(rates[k].buy)}</td><td>${esc(rates[k].sell)}</td></tr>`).join("")}</tbody></table></div>
    <p class="small muted" style="margin-top:8px">Legs settled at expiry pay no exit cost. <a href="#settings">Change costs in Settings</a></p></section>`;
  bindForm(); checkDraft();
}
function bindForm() {
  $("#strategy-pick").addEventListener("change", (e) => loadStrategy(e.target.value));
  $("#strategy-type").addEventListener("change", (e) => { setStrategyType(e.target.value); renderForm(); });
  $("#date-from").addEventListener("change", (e) => { form.from = e.target.value; });
  $("#date-to").addEventListener("change", (e) => { form.to = e.target.value; });
  const asNumber = (el) => el.value === "" ? null : Number(el.value);
  const numbers = (text) => text.split(",").map((x) => x.trim()).filter(Boolean).map(Number);
  $("#entry-dte").addEventListener("input", (e) => { setPath("entry_days.dte", numbers(e.target.value)); checkDraft(); });
  $("#margin-structure").addEventListener("input", (e) => { form.draft.margin_per_structure = numbers(e.target.value); if (!form.draft.margin_per_structure.length) form.draft.margin_per_structure = null; checkDraft(); });
  $$("[data-path]").forEach((el) => el.addEventListener("input", () => { setPath(el.dataset.path, el.type === "number" ? asNumber(el) : (el.value || null)); checkDraft(); }));
  $$("[data-choice]").forEach((el) => el.addEventListener("change", () => { setPath(el.dataset.choice, el.value); renderForm(); }));
  $$("[data-flag]").forEach((el) => el.addEventListener("change", () => { setPath(el.dataset.flag, el.checked); checkDraft(); }));
  $$("[data-weekday]").forEach((el) => el.addEventListener("change", () => { setPath("entry_days.weekdays", $$("[data-weekday]").filter((x) => x.checked).map((x) => Number(x.dataset.weekday))); checkDraft(); }));
  $$("[data-symbol]").forEach((el) => el.addEventListener("change", () => { form.symbols.find((s) => s.symbol === el.dataset.symbol).on = el.checked; if (form.id === NEW_STRATEGY) applyNewSymbols(el); }));
  $("#exit-mode")?.addEventListener("change", (e) => { form.draft.exit = e.target.value === "intraday" ? { intraday_at: "15:30" } : e.target.value === "hold_days" ? { hold_days: 1, at: "15:30" } : { hold: "to_expiry" }; renderForm(); });
  $$("[data-window]").forEach((el) => el.addEventListener("input", () => { const [g, i, k] = el.dataset.window.split("."); groups()[g].schedule[i][k] = k === "every_min" ? Number(el.value) : el.value; checkDraft(); }));
  $$("[data-add-window]").forEach((el) => el.addEventListener("click", () => { groups()[el.dataset.addWindow].schedule.push(starterSchedule()[0]); renderForm(); }));
  $$("[data-remove-window]").forEach((el) => el.addEventListener("click", () => { const [g, i] = el.dataset.removeWindow.split("."); groups()[g].schedule.splice(i, 1); renderForm(); }));
  $$("[data-leg]").forEach((el) => el.addEventListener("input", () => { const [g, i, k] = el.dataset.leg.split("."); groups()[g].legs.list[i][k] = k === "lots" ? Number(el.value) : el.value; checkDraft(); }));
  $$("[data-strike]").forEach((el) => el.addEventListener("input", () => { const [g, i, k] = el.dataset.strike.split("."); groups()[g].legs.list[i].strike[k] = el.value === "" ? null : Number(el.value); checkDraft(); }));
  $$("[data-rule]").forEach((el) => el.addEventListener("change", () => { const [g, i] = el.dataset.rule.split("."), key = RULES[el.value][1]; groups()[g].legs.list[i].strike = { rule: el.value, [key]: el.value === "delta" ? 10 : el.value === "premium" ? 20 : el.value === "pct_straddle" ? 10 : 0, tolerance: 5 }; renderForm(); }));
  $$("[data-add-leg]").forEach((el) => el.addEventListener("click", () => { groups()[el.dataset.addLeg].legs.list.push({ action: "BUY", type: "CE", lots: 1, strike: { rule: "atm_points", points: 200 } }); renderForm(); }));
  $$("[data-remove-leg]").forEach((el) => el.addEventListener("click", () => { const [g, i] = el.dataset.removeLeg.split("."); groups()[g].legs.list.splice(i, 1); renderForm(); }));
  $("#add-group")?.addEventListener("click", () => { (form.draft.structures ??= []).push({ schedule: starterSchedule(), legs: starterLegs() }); renderForm(); });
  $$("[data-remove-group]").forEach((el) => el.addEventListener("click", () => { form.draft.structures.splice(Number(el.dataset.removeGroup) - 1, 1); renderForm(); }));
  $("#code-file")?.addEventListener("change", (e) => { form.draft.code.file = e.target.value; checkDraft(); });
  const params = () => Object.entries(form.draft.code.params || {});
  const writeParams = (rows) => { form.draft.code.params = Object.fromEntries(rows); };
  $("#param-add")?.addEventListener("click", () => { const rows = params(); rows.push([`param_${rows.length + 1}`, "1"]); writeParams(rows); renderForm(); });
  $$("[data-param-remove]").forEach((el) => el.addEventListener("click", () => { const rows = params(); rows.splice(Number(el.dataset.paramRemove), 1); writeParams(rows); renderForm(); }));
  $$("[data-param-name]").forEach((el) => el.addEventListener("change", () => { const rows = params(); rows[Number(el.dataset.paramName)][0] = el.value.trim(); writeParams(rows); renderForm(); }));
  $$("[data-param-value]").forEach((el) => el.addEventListener("input", () => { const rows = params(); rows[Number(el.dataset.paramValue)][1] = el.value.trim(); writeParams(rows); checkDraft(); }));
}
const hasUnsavedChanges = () => JSON.stringify(form.draft) !== form.savedSnapshot;
function updateRunState(valid) {
  const run = $("#run"), save = $("#save-strategy"), note = $("#save-state");
  if (!run) return;
  const unsaved = hasUnsavedChanges();
  run.disabled = !valid || unsaved;
  save.disabled = !valid || !unsaved;
  note.className = unsaved ? "notice warn" : "notice good";
  note.innerHTML = unsaved ? "<strong>Save before running</strong>Save these settings as a strategy to run the backtest." : `<strong>Saved strategy</strong>${esc(form.draft.name)}`;
}
function checkDraft() {
  clearTimeout(form.checkTimer);
  if ($("#run")) $("#run").disabled = true;
  form.checkTimer = setTimeout(async () => {
    const box = $("#draft-check"); if (!box) return;
    try { const r = await api("/api/strategies/validate", { method: "POST", body: { strategy: form.draft } }); box.className = "notice good"; box.innerHTML = `<strong>Settings are valid</strong>${r.entries_per_day ? `${r.entries_per_day} scheduled ${r.entries_per_day === 1 ? "entry" : "entries"} a day` : "Entries are decided minute by minute"}`; updateRunState(true); }
    catch (error) { box.className = "notice stop"; box.innerHTML = `<strong>Fix this setting</strong>${esc(error.message)}`; updateRunState(false); }
  }, 200);
}
async function loadStrategy(id) {
  form.id = id;
  if (id === NEW_STRATEGY) {
    form.draft = blankStrategy();
    form.savedSnapshot = "";
    form.symbols = form.allSymbols.map((symbol) => ({ symbol, on: symbol === "NIFTY" }));
    if (form.pendingCode) { setStrategyType("code"); form.draft.name = form.pendingCode.replace(/\.[^.]+$/, ""); form.draft.capital = 200000; form.pendingCode = null; }
    renderForm();
    return;
  }
  form.draft = clone(await api(`/api/strategies/${encodeURIComponent(id)}`));
  form.draft.costs ??= {}; form.draft.stop ??= { mode: "none" }; form.draft.target ??= { mode: "none" }; form.draft.daily_limit ??= {}; form.draft.entry_days ??= {}; form.draft.delta_exit ??= { mode: "none" };
  form.savedSnapshot = JSON.stringify(form.draft);
  const item = form.list.find((s) => s.id === id);
  form.symbols = form.allSymbols.map((symbol) => ({ symbol, on: (item.symbols || []).includes(symbol) }));
  if (form.pendingCode) { setStrategyType("code"); form.draft.name = form.pendingCode.replace(/\.[^.]+$/, ""); form.pendingCode = null; }
  renderForm();
}
async function showBacktest() {
  page.innerHTML = `<h1>Backtest</h1><p class="lede">Set any parameter, or run your own code, on your candle files.</p><div id="run-message"></div><div class="columns"><div id="form-body"><p class="muted">Loading strategies</p></div>
  <aside class="aside"><div class="panel stack"><h2>Run</h2><div id="draft-check" class="notice">Checking settings</div><div id="save-state" class="notice">Checking strategy</div><button id="run" class="primary big">${icon("play")}Run backtest</button><button id="save-strategy" style="width:100%">${icon("save")}Save as strategy</button><div id="data-check" class="small"></div></div></aside></div>`;
  const [list, settings, catalog, code] = await Promise.all([api("/api/strategies"), api("/api/settings"), api("/api/data/catalog"), api("/api/code")]);
  if (!$("#form-body")) return;
  form.list = list; form.rates = clone(settings.cost_rates); form.codeFiles = code.files; form.allSymbols = catalog.symbols.map((s) => s.symbol); form.labels = Object.fromEntries(catalog.symbols.map((s) => [s.symbol, s.label || s.symbol]));
  const ready = catalog.symbols.filter((s) => s.option_files && s.spot_files).map((s) => s.symbol);
  $("#data-check").innerHTML = ready.length ? `Candle files found for ${ready.map(esc).join(", ")}.` : `<span class="loss"><b>Data not found.</b></span> Add candle files before running.`;
  const first = list.find((s) => s.supported);
  if (!first) { $("#form-body").innerHTML = `<div class="notice stop"><strong>No strategies found</strong>Add a strategy file to the strategies folder.</div>`; return; }
  // Opening the Backtest page always starts a new manual strategy; pick a saved one from "Start from".
  await loadStrategy(NEW_STRATEGY);
  $("#save-strategy").addEventListener("click", async () => {
    try {
      const chosen = clone(form.symbols), saved = await api("/api/strategies", { method: "POST", body: { strategy: form.draft } });
      form.list = await api("/api/strategies");
      await loadStrategy(saved.id);
      form.symbols.forEach((s) => { const before = chosen.find((x) => x.symbol === s.symbol); if (before) s.on = before.on; });
      renderForm();
      toast(saved.created ? `Saved as ${saved.name}` : `Already saved as ${saved.name}`);
    } catch (error) { fail(error); }
  });
  $("#run").addEventListener("click", runBacktest);
}
async function runBacktest() {
  const box = $("#run-message"); box.innerHTML = "";
  if (hasUnsavedChanges()) { box.innerHTML = `<div class="notice stop" role="alert"><strong>Save before running</strong>Save these settings as a strategy first.</div>`; return; }
  const symbols = form.symbols.filter((s) => s.on).map((s) => s.symbol);
  if (!symbols.length) { box.innerHTML = `<div class="notice stop"><strong>Select a symbol</strong>Tick at least one symbol to run.</div>`; return; }
  try {
    const job = await api("/api/backtests", { method: "POST", body: { strategy_id: form.id, date_from: form.from, date_to: form.to, symbols } });
    location.hash = `#results/${job.id}`;
  } catch (error) {
    box.innerHTML = error.body?.code === "DATA_NOT_FOUND" ? dataNotFound(error.body.missing) : `<div class="notice stop" role="alert"><strong>Backtest did not start</strong>${esc(error.message)}</div>`;
    window.scrollTo(0, 0);
  }
}

/* Code strategies */
async function showCode() {
  const info = await api("/api/code");
  const suffix = Object.fromEntries(info.languages.map((l) => [l.id, l.suffix]));
  page.innerHTML = `<h1>Code strategies</h1><p class="lede">Write or upload a strategy in Python, C, C++ or Java. It sees each minute only after it closes.</p><div id="code-message"></div>
  <div class="columns"><section class="panel stack"><div class="grid"><label class="field">File name<input id="code-name" value="my_strategy.py"></label>${select("Language", 'id="code-language"', "python", info.languages.map((l) => [l.id, l.ready ? l.label : `${l.label} (${l.missing.join(", ")} not installed)`]))}</div>
  <label class="field">Code<textarea id="code-source" class="editor" spellcheck="false" rows="24"></textarea></label>
  <div class="row"><button class="primary" id="code-save">${icon("save")}Save code</button><button id="code-check">${icon("circle-check")}Check code</button><button id="code-use">${icon("play")}Use in backtest</button><button id="code-starter">${icon("file-code")}Load starter code</button><label class="upload"><input id="code-upload" type="file" accept=".py,.c,.cpp,.java">${icon("upload")}Upload code file</label></div></section>
  <aside class="aside stack"><div class="panel"><h2>Saved code</h2><div id="code-files"></div></div><div class="panel small"><h2>Commands</h2><table><tbody>
  <tr><td><code>STRIKE delta 20 CE</code></td><td>Find a strike</td></tr><tr><td><code>QUOTE 25000 CE</code></td><td>Read a price</td></tr><tr><td><code>SELL CE 25200 1</code></td><td>Add a leg</td></tr><tr><td><code>ENTER 2.0</code></td><td>Place legs, stop at 2x</td></tr><tr><td><code>EXIT</code></td><td>Close open trades</td></tr><tr><td><code>NEXT</code></td><td>Finish this minute</td></tr></tbody></table></div></aside></div>`;
  const message = (html) => { $("#code-message").innerHTML = html; };
  const setLanguage = (language) => { $("#code-language").value = language; const name = $("#code-name"); name.value = name.value.replace(/\.[^.]*$/, "") + suffix[language]; };
  const starter = async () => { const language = $("#code-language").value; $("#code-source").value = (await api(`/api/code/templates/${language}`)).source; };
  const save = async () => (await api("/api/code/files", { method: "POST", body: { name: $("#code-name").value, source: $("#code-source").value } })).file;
  const drawFiles = (files) => {
    $("#code-files").innerHTML = files.length ? `<table class="code-files"><tbody>${files.map((f) => `<tr><td><button data-open-code="${esc(f.file)}">${icon("file-code")}${esc(f.file)}</button></td><td class="num"><button class="danger" data-delete-code="${esc(f.file)}" aria-label="Delete ${esc(f.file)}">${icon("trash-2")}Delete</button></td></tr>`).join("")}</tbody></table>` : `<p class="muted">No saved code yet.</p>`;
    $$("[data-open-code]").forEach((b) => b.addEventListener("click", async () => { const f = files.find((x) => x.file === b.dataset.openCode); $("#code-source").value = (await api(`/api/code/files/${encodeURIComponent(f.file)}`)).source; $("#code-name").value = f.file; $("#code-language").value = f.language; }));
    $$("[data-delete-code]").forEach((b) => b.addEventListener("click", async () => { if (!confirm(`Delete ${b.dataset.deleteCode}?`)) return; await api(`/api/code/files/${encodeURIComponent(b.dataset.deleteCode)}`, { method: "DELETE" }).catch(fail); drawFiles((await api("/api/code")).files); }));
  };
  drawFiles(info.files);
  await starter();
  $("#code-language").addEventListener("change", async (e) => { setLanguage(e.target.value); await starter(); });
  $("#code-starter").addEventListener("click", starter);
  $("#code-upload").addEventListener("change", async (e) => {
    const file = e.target.files[0]; if (!file) return;
    const language = Object.keys(suffix).find((k) => file.name.toLowerCase().endsWith(suffix[k]));
    if (!language) { message(`<div class="notice stop"><strong>File not accepted</strong>Upload a .py, .c, .cpp or .java file.</div>`); return; }
    $("#code-source").value = await file.text(); $("#code-name").value = file.name; $("#code-language").value = language; message("");
  });
  $("#code-save").addEventListener("click", async () => { try { const name = await save(); message(`<div class="notice good">${esc(name)} saved</div>`); drawFiles((await api("/api/code")).files); } catch (error) { message(`<div class="notice stop"><strong>Code not saved</strong>${esc(error.message)}</div>`); } });
  $("#code-check").addEventListener("click", async () => { message(`<div class="notice">Checking code</div>`); try { const name = await save(); const r = await api(`/api/code/files/${encodeURIComponent(name)}/check`, { method: "POST" }); message(`<div class="notice good">${esc(r.message)}</div>`); drawFiles((await api("/api/code")).files); } catch (error) { message(`<div class="notice stop" role="alert"><strong>Code check failed</strong><pre class="small">${esc(error.message)}</pre></div>`); } });
  $("#code-use").addEventListener("click", async () => { try { form.pendingCode = await save(); location.hash = "#backtest"; } catch (error) { message(`<div class="notice stop"><strong>Code not saved</strong>${esc(error.message)}</div>`); } });
}

/* Results */
const STATUS = { done: ["Finished", "good"], running: ["Running", "warn"], queued: ["Waiting", "warn"], failed: ["Failed", "bad"], cancelled: ["Cancelled", ""], data_not_found: ["Data not found", "bad"] };
const statusTag = (s) => `<span class="tag ${(STATUS[s] || [s, ""])[1]}">${esc((STATUS[s] || [s])[0])}</span>`;
async function showResultsList() {
  const jobs = await api("/api/backtests");
  page.innerHTML = `<h1>Results</h1><p class="lede">Every backtest you have run on this computer.</p>${jobs.length ? `<section class="panel"><div class="table-wrap"><table><thead><tr><th>Run</th><th>Strategy</th><th>Dates</th><th>Symbols</th><th>Status</th><th class="num">Net P&amp;L</th><th class="num">Max drawdown</th><th class="num">Trades</th></tr></thead>
  <tbody>${jobs.map((j) => `<tr class="click" data-open="${j.id}"><td><a href="#results/${j.id}">${j.id}</a></td><td>${esc(j.name)}</td><td>${esc(j.date_from)} to ${esc(j.date_to)}</td><td>${j.symbols.map(esc).join(", ")}</td><td>${statusTag(j.status)}</td><td class="num ${tone(j.metrics?.total_pnl)}">${j.metrics ? signed(j.metrics.total_pnl) : ""}</td><td class="num">${j.metrics ? signed(j.metrics.max_dd) : ""}</td><td class="num">${j.metrics ? inr(j.metrics.entries) : ""}</td></tr>`).join("")}</tbody></table></div></section>` : `<div class="notice">No backtests yet. <a href="#backtest">Run your first backtest</a></div>`}`;
  $$("[data-open]").forEach((row) => row.addEventListener("click", () => { location.hash = `#results/${row.dataset.open}`; }));
}
async function showResult(id) {
  const job = await api(`/api/backtests/${id}`);
  if (location.hash !== `#results/${id}`) return;
  if (["queued", "running"].includes(job.status)) {
    const p = job.progress || { done: 0, total: 1, message: "Starting" };
    page.innerHTML = `<h1>${esc(job.name)}</h1><section class="panel stack"><div class="row between"><span>${esc(p.message)}</span>${statusTag(job.status)}</div><div class="progress"><i style="width:${100 * p.done / Math.max(p.total, 1)}%"></i></div><button id="cancel">${icon("x")}Cancel backtest</button></section>`;
    $("#cancel").addEventListener("click", () => api(`/api/backtests/${id}/cancel`, { method: "POST" }).catch(fail));
    repeat(() => showResult(id).catch(fail), 700); return;
  }
  clearInterval(timer);
  if (job.status !== "done") {
    page.innerHTML = `<h1>${esc(job.name)}</h1>${job.status === "data_not_found" ? dataNotFound(job.error?.missing) : `<div class="notice stop" role="alert"><strong>${esc((STATUS[job.status] || [job.status])[0])}</strong>${esc(job.error?.message || "This backtest did not finish.")}</div>`}<a href="#backtest">Back to backtest</a>`; return;
  }
  const m = job.metrics, line = curves(job.daily);
  const tiles = [["Net P&L", signed(m.total_pnl), tone(m.total_pnl)], ["Return", pct(m.return_pct)], ["CAGR", pct(m.cagr_pct)], ["Max drawdown", signed(m.max_dd), "loss"], ["Sharpe", num(m.sharpe)], ["Sortino", num(m.sortino)], ["Calmar", num(m.calmar)], ["Profit factor", num(m.profit_factor)], ["Trades", inr(m.entries)], ["Trade win rate", pct(m.entry_win_rate)], ["Day win rate", pct(m.day_win_rate)], ["Costs", `₹${inr(m.costs)}`], [m.margin_basis === "estimated" ? "Peak margin used (estimated)" : "Peak margin used", m.peak_margin === null || m.peak_margin === undefined ? "Not set" : `₹${inr(m.peak_margin)}`], ["Peak margin utilised", pct(m.peak_utilisation_pct)], ["Average margin utilised", pct(m.avg_utilisation_pct)]];
  page.innerHTML = `<div class="row between"><div><h1>${esc(job.name)}</h1><p class="lede">${esc(job.date_from)} to ${esc(job.date_to)}, ${job.symbols.map(esc).join(" and ")}</p></div>
  <div class="row"><a class="button primary" href="/api/backtests/${id}/report.html">${icon("download")}Download HTML report</a><a class="button" href="/api/backtests/${id}/report.xlsx">${icon("download")}Download Excel report</a>${["trades", "legs", "daily"].map((k) => `<a class="button" href="/api/backtests/${id}/export/${k}.csv">${icon("download")}Download ${k}</a>`).join("")}<button class="danger" id="delete">${icon("trash-2")}Delete</button></div></div>
  <div class="metrics">${tiles.map(([k, v, c]) => `<div class="metric"><span>${k}</span><b class="${c || ""}">${v}</b></div>`).join("")}</div>
  <section class="panel"><h2>Cumulative net P&amp;L</h2><div id="equity"></div></section><section class="panel"><h2>Drawdown</h2><div id="drawdown"></div></section>
  <section class="panel"><h2>Monthly net P&amp;L</h2><div id="monthly"></div></section>
  ${Object.keys(job.skip_counts).length ? `<section class="panel"><h2>Entries not taken</h2><div class="row">${Object.entries(job.skip_counts).map(([k, v]) => `<span class="tag">${esc(k.replaceAll("_", " "))}: ${inr(v)}</span>`).join("")}</div></section>` : ""}
  <section class="panel"><h2>Trades</h2><div id="trades"></div></section>`;
  lineChart($("#equity"), line, { value: (r) => r.equity, label: "Cumulative net profit and loss by day" });
  lineChart($("#drawdown"), line, { value: (r) => r.drawdown, area: true, color: "var(--loss)", height: 170, label: "Drawdown by day" });
  barChart($("#monthly"), job.periods.monthly, "Net profit and loss by month");
  $("#delete").addEventListener("click", async () => { if (confirm("Delete this backtest result?")) { await api(`/api/backtests/${id}`, { method: "DELETE" }); location.hash = "#results"; } });
  loadTrades(id, 0);
}
async function loadTrades(id, offset) {
  const size = 50, data = await api(`/api/backtests/${id}/trades?offset=${offset}&limit=${size}`);
  $("#trades").innerHTML = `<div class="table-wrap"><table><thead><tr><th>Symbol</th><th>Filled</th><th>Exited</th><th>Legs</th><th>Exit reason</th><th class="num">Gross</th><th class="num">Costs</th><th class="num">Net</th></tr></thead>
  <tbody>${data.rows.map((t) => `<tr><td>${esc(t.symbol)}</td><td>${esc(t.fill_ts.replace("T", " "))}</td><td>${esc(t.exit_ts.replace("T", " "))}</td><td>${esc(t.legs)}</td><td>${esc(t.exit_reason.replaceAll("_", " "))}${t.flags ? ` <span class="tag warn">${esc(t.flags.replaceAll("_", " "))}</span>` : ""}</td><td class="num">${inr(t.gross_pnl, 2)}</td><td class="num">${inr(t.costs, 2)}</td><td class="num ${tone(t.net_pnl)}">${inr(t.net_pnl, 2)}</td></tr>`).join("")}</tbody></table></div>
  <div class="row between" style="margin-top:10px"><span class="muted small">${offset + 1} to ${Math.min(offset + size, data.total)} of ${inr(data.total)}</span><span class="row"><button id="prev" ${offset ? "" : "disabled"}>${icon("chevron-left")}Previous</button><button id="next" ${offset + size < data.total ? "" : "disabled"}>Next${icon("chevron-right")}</button></span></div>`;
  $("#prev").addEventListener("click", () => loadTrades(id, Math.max(offset - size, 0)));
  $("#next").addEventListener("click", () => loadTrades(id, offset + size));
}

/* Broker settings shared by Forward test and Settings */
async function brokerBlock(host, onChange = () => {}) {
  const info = await api("/api/brokers");
  const draw = (selected) => {
    const broker = info.brokers.find((b) => b.id === selected);
    host.innerHTML = `<div class="grid" style="grid-template-columns:repeat(auto-fill,minmax(210px,1fr))">${select("Broker", 'id="broker-pick"', selected, info.brokers.map((b) => [b.id, b.label]))}
    ${broker.fields.map((f) => `<label class="field">${esc(f.label)}${f.required ? "" : " (optional)"}<input data-cred="${f.name}" type="${f.secret ? "password" : "text"}" autocomplete="off" placeholder="${f.saved ? "Saved. Type to replace." : ""}" value="${f.secret ? "" : esc(f.display)}"></label>`).join("")}</div>
    <div class="row" style="margin-top:12px"><button class="primary" id="broker-save">${icon("save")}Save ${esc(broker.label)} settings</button><button id="broker-test" ${broker.configured ? "" : "disabled"}>${icon("plug")}Test connection</button>${broker.configured ? `<button class="danger" id="broker-clear">${icon("trash-2")}Remove saved settings</button><span class="tag good">Saved</span>` : `<span class="tag warn">Not saved</span>`}</div><div id="broker-result" style="margin-top:10px"></div>`;
    $("#broker-pick", host).addEventListener("change", (e) => { draw(e.target.value); onChange(e.target.value, info.brokers.find((b) => b.id === e.target.value)); });
    $("#broker-save", host).addEventListener("click", async () => {
      const body = Object.fromEntries($$("[data-cred]", host).map((el) => [el.dataset.cred, el.value]));
      try { const saved = await api(`/api/brokers/${selected}`, { method: "PUT", body }); info.brokers[info.brokers.findIndex((b) => b.id === selected)] = saved; toast(`${broker.label} settings saved`); draw(selected); onChange(selected, saved); } catch (error) { fail(error); }
    });
    $("#broker-test", host).addEventListener("click", async () => {
      const box = $("#broker-result", host); box.innerHTML = `<span class="muted">Testing connection</span>`;
      try { const r = await api(`/api/brokers/${selected}/test`, { method: "POST" }); box.innerHTML = `<div class="notice good">${esc(r.message)}</div>`; } catch (error) { box.innerHTML = `<div class="notice stop">${esc(error.message)}</div>`; }
    });
    $("#broker-clear", host)?.addEventListener("click", async () => { if (!confirm(`Remove saved ${broker.label} settings?`)) return; const saved = await api(`/api/brokers/${selected}`, { method: "DELETE" }); info.brokers[info.brokers.findIndex((b) => b.id === selected)] = saved; draw(selected); onChange(selected, saved); });
  };
  draw(info.selected); onChange(info.selected, info.brokers.find((b) => b.id === info.selected));
  return () => $("#broker-pick", host).value;
}

/* Forward test */
// Tick tests in the list, then Alt+I hides the ticked ones; Alt+I again shows them. Hiding only changes the page: the tests keep running.
const HIDE_TICKED_KEY = "qt.forward.hideTicked";
const TICKED_KEY = "qt.forward.ticked";
function tickedIds() { try { return new Set(JSON.parse(localStorage.getItem(TICKED_KEY) || "[]").map(String)); } catch { return new Set(); } }
function saveTicked(ids) { try { localStorage.setItem(TICKED_KEY, JSON.stringify([...ids])); } catch { /* storage blocked */ } }
function tickedHidden() { try { return localStorage.getItem(HIDE_TICKED_KEY) === "1"; } catch { return false; } }
function drawLiveToggle() {
  const table = $("#sessions-table");
  if (!table) return;
  const ids = tickedIds();
  $$("tr[data-session]", table).forEach((row) => row.classList.toggle("ticked-row", ids.has(row.dataset.session)));
  table.classList.toggle("hide-ticked", tickedHidden());
}
document.addEventListener("keydown", (event) => {
  if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.key.toLowerCase() !== "i") return;
  event.preventDefault();
  try { localStorage.setItem(HIDE_TICKED_KEY, tickedHidden() ? "0" : "1"); } catch { /* storage blocked: nothing to toggle */ }
  drawLiveToggle();
});
let liveSocket = null;
let liveRetryAt = 0;
async function showForward() {
  const [list, sessions, catalog, brokers] = await Promise.all([api("/api/strategies"), api("/api/forward"), api("/api/data/catalog"), api("/api/brokers")]);
  if (location.hash.split("/")[0] !== "#forward") return;
  const usable = list.filter((s) => s.supported);
  const broker = brokers.brokers.find((b) => b.id === brokers.selected);
  page.innerHTML = `<h1>Forward test</h1><p class="lede">Every live tick is checked against your strategy rules. Fills are simulated and no order is sent to your broker.</p>
  <div id="manual-box"></div>
  <div class="columns"><div><section class="panel"><div class="row between" style="margin-bottom:12px"><h2 style="margin:0">Strategies</h2><div class="row"><button id="legs-open" class="primary">${icon("list-plus")}Strategy builder</button><button id="algo-open">${icon("zap")}Algo strategies</button><button id="manual-open">${icon("plus")}Manual forward test</button></div></div><div id="sessions"></div></section></div>
  <aside class="aside"><div class="panel stack"><h2>Start a strategy</h2>
  ${select("Strategy", 'id="fw-strategy"', usable[0]?.id, usable.map((s) => [s.id, `${s.name} (${s.id.split(":")[1]})`]))}<div id="fw-symbols" class="row"></div>
  ${broker?.configured ? `<p class="small muted">Live prices from ${esc(broker.label)}. <a href="#settings">Change in Settings</a></p>` : `<div class="notice warn"><strong>Broker not set up</strong><a href="#settings">Save your broker settings</a> to receive live prices.</div>`}
  <label class="check" title="Replays today's one-minute candles from the market open through the same rules, so entries and exits missed before you started are filled. Takes a few minutes."><input type="checkbox" id="fw-catchup" checked>Fill today's missed entries from the open</label>
  <button id="fw-start" class="primary big" ${broker?.configured ? "" : "disabled"}>${icon("play")}Start forward test</button>
  <label class="upload" title="A .strategy.json file exported from the backtester: it is saved with your strategies and its forward test starts at once"><input id="fw-upload" type="file" accept=".json,application/json" ${broker?.configured ? "" : "disabled"}>${icon("upload")}Upload strategy file and start</label><div id="fw-message"></div></div></aside></div>`;
  const drawSymbols = () => { const item = usable.find((s) => s.id === $("#fw-strategy").value); $("#fw-symbols").innerHTML = catalog.symbols.map((c) => `<label class="check"><input type="checkbox" data-fw="${c.symbol}" ${(item?.symbols || []).includes(c.symbol) ? "checked" : ""}>${esc(c.label || c.symbol)}</label>`).join(""); };
  $("#fw-strategy").addEventListener("change", drawSymbols); drawSymbols();
  $("#fw-start").addEventListener("click", async () => {
    const box = $("#fw-message"); box.innerHTML = $("#fw-catchup").checked ? `<p class="small muted">Starting and filling today's missed entries from the open. This takes a few minutes...</p>` : "";
    const symbols = $$("[data-fw]").filter((el) => el.checked).map((el) => el.dataset.fw);
    if (!symbols.length) { box.innerHTML = `<div class="notice stop">Tick at least one instrument.</div>`; return; }
    try {
      const strategy = await api(`/api/strategies/${encodeURIComponent($("#fw-strategy").value)}`);
      const r = await api("/api/forward", { method: "POST", body: { name: strategy.name || "Strategy", broker: brokers.selected, strategy, symbols, strategy_id: $("#fw-strategy").value, catch_up: $("#fw-catchup").checked } });
      location.hash = `#forward/${r.id}`;
    } catch (error) { box.innerHTML = `<div class="notice stop" role="alert"><strong>Forward test did not start</strong>${esc(error.message)}</div>`; }
  });
  $("#fw-upload").addEventListener("change", async (event) => {
    const file = event.target.files[0]; event.target.value = "";
    if (!file) return;
    const box = $("#fw-message"); box.innerHTML = `<p class="small muted">Reading ${esc(file.name)}...</p>`;
    try {
      let doc;
      try { doc = JSON.parse(await file.text()); } catch { throw new Error(`${file.name} is not a strategy file (it is not valid JSON).`); }
      if ($("#fw-catchup").checked) box.innerHTML = `<p class="small muted">Starting ${esc(file.name)} and filling today's missed entries from the open. This takes a few minutes...</p>`;
      const saved = await api("/api/strategies/upload", { method: "POST", body: { filename: file.name, strategy: doc } });
      const strategy = await api(`/api/strategies/${encodeURIComponent(saved.id)}`);
      const r = await api("/api/forward", { method: "POST", body: { name: strategy.name || saved.name, broker: brokers.selected, strategy, symbols: saved.symbols, strategy_id: saved.id, catch_up: $("#fw-catchup").checked } });
      toast(`${saved.name} started on ${saved.symbols.join(", ")}`);
      location.hash = `#forward/${r.id}`;
    } catch (error) { box.innerHTML = `<div class="notice stop" role="alert"><strong>${esc(file.name)} did not start</strong>${esc(error.message)}</div>`; }
  });
  $("#sessions").innerHTML = sessions.length ? `<div class="table-wrap"><table id="sessions-table"><thead><tr><th><span class="sr-only">Hide with Alt+I</span></th><th>Strategy</th><th>Instruments</th><th>Status</th><th class="num">Margin used</th><th class="num">Utilised</th><th class="num">Open</th><th class="num">Closed</th><th class="num">Realised</th><th class="num">Unrealised</th><th class="num">Net P&amp;L</th><th><span class="sr-only">Delete</span></th></tr></thead><tbody>${sessions.map((s) => `<tr class="click${["running", "waiting"].includes(s.status) ? " live-row" : ""}" data-session="${s.id}"><td><input type="checkbox" data-tick="${s.id}" ${tickedIds().has(String(s.id)) ? "checked" : ""} aria-label="Tick ${esc(s.strategy || s.name)} to hide it with Alt+I" title="Tick, then Alt+I hides it"></td><td><a href="#forward/${s.id}">${esc(s.strategy || s.name)}</a>${s.strategy_file ? `<div class="small muted">${esc(s.strategy_file)}</div>` : s.algo_name ? `<div class="small muted">Algo: ${esc(s.algo_name)}</div>` : s.manual ? `<div class="small muted">Manual</div>` : ""}</td><td>${s.symbols.map(esc).join(", ")}</td><td>${sessionTag(s.status)}</td><td class="num">${rupees(s.margin_used)}</td><td class="num">${usedPct(s.margin_utilisation)}</td><td class="num">${s.open_positions}</td><td class="num">${s.closed_trades}${legsOutOf(s) ? `<div class="small muted" title="Legs closed while the rest of their position is still open">+${legsOutOf(s)} leg${legsOutOf(s) > 1 ? "s" : ""}</div>` : ""}</td><td class="num ${tone(s.realised_pnl)}">${signed(s.realised_pnl)}</td><td class="num ${tone(s.unrealised_pnl)}">${signed(s.unrealised_pnl)}</td><td class="num ${tone(s.net_pnl)}">${signed(s.net_pnl)}</td><td><button data-delete="${s.id}" data-label="${esc(s.strategy || s.name)}" data-live="${["running", "waiting"].includes(s.status) ? 1 : 0}" aria-label="Delete ${esc(s.strategy || s.name)}" title="Delete" class="danger icon-only">${icon("trash-2")}</button></td></tr>`).join("")}</tbody></table></div>` : `<p class="muted">No forward tests yet. Start a saved strategy, or a manual forward test.</p>`;
  drawLiveToggle();
  $$("[data-session]").forEach((row) => row.addEventListener("click", () => { location.hash = `#forward/${row.dataset.session}`; }));
  $$("[data-tick]").forEach((box) => {
    box.addEventListener("click", (event) => event.stopPropagation());
    box.addEventListener("change", () => { const ids = tickedIds(); if (box.checked) ids.add(box.dataset.tick); else ids.delete(box.dataset.tick); saveTicked(ids); drawLiveToggle(); });
  });
  $$("[data-delete]").forEach((button) => button.addEventListener("click", (event) => { event.stopPropagation(); deleteSession(button.dataset.delete, button.dataset.label, button.dataset.live === "1").then((done) => done && showForward()); }));
  $("#manual-open").addEventListener("click", () => manualForm(catalog, brokers, broker));
  $("#algo-open").addEventListener("click", () => algoForm(brokers, broker).catch(fail));
  $("#legs-open").addEventListener("click", () => { if (location.hash === "#forward/builder") legBuilder(brokers.selected).catch(fail); else location.hash = "#forward/builder"; });
  return brokers.selected;
}
async function deleteSession(id, label, live) {
  if (!confirm(`Delete "${label}" and all its paper trades from the database?${live ? " The test is running and will stop." : ""} This cannot be undone.`)) return false;
  try { await api(`/api/forward/${id}`, { method: "DELETE" }); toast(`${label} deleted`); return true; } catch (error) { fail(error); return false; }
}
let manualTemplates = null;
async function manualForm(catalog, brokers, broker) {
  manualTemplates ??= await api("/api/forward/templates");
  const box = $("#manual-box"), t = manualTemplates;
  const values = { template: t[0].id, symbols: ["NIFTY"], entry_time: "09:20", entry_dte: "0", expiry: "current_week", exit_mode: "expiry", exit_time: "15:30", lots: 1, capital: 200000, stop_loss: "", target_pct: "", name: "" };
  const draw = () => {
    const item = t.find((x) => x.id === values.template);
    values.distance ??= item.distance; values.delta ??= item.delta; values.delta_exit_multiple ??= item.delta_exit_multiple;
    const field = (label, key, type = "number", extra = "") => `<label class="field">${esc(label)}<input data-manual="${key}" type="${type}" value="${esc(values[key] ?? "")}" ${type === "number" ? 'step="any"' : ""} ${extra}></label>`;
    const legs = item.legs.map((l) => `${l.action === "BUY" ? "Buy" : "Sell"} ${l.lots > 1 ? `${l.lots} x ` : ""}${l.type} ${l.at === "delta" ? `at ${values.delta || "?"} delta` : l.at === 0 ? "ATM" : `${Math.abs(l.at * (values.distance || 0))} strikes ${l.at > 0 ? "out of" : "in"} the money`}`).join(", ");
    box.innerHTML = `<section class="panel"><div class="row between"><h2 style="margin:0">Manual forward test</h2><button id="manual-close">${icon("x")}Close</button></div>
    <p class="small muted">Paper trade only. No order is sent to your broker.</p>
    <div class="grid">${select("Strategy", 'id="manual-template"', values.template, t.map((x) => [x.id, x.label]))}${field("Name (optional)", "name", "text", `placeholder="${esc(item.label)}"`)}
    ${field("Entry time", "entry_time", "time")}${field("Enter on days to expiry (blank = every day)", "entry_dte", "text")}
    ${select("Expiry", 'data-manual-choice="expiry"', values.expiry, [["current_week", "Current week"], ["next_week", "Next week"], ["current_month", "Current month"]])}
    ${select("Exit", 'data-manual-choice="exit_mode"', values.exit_mode, [["expiry", "Hold to expiry, settle at market close"], ["intraday", "Exit the same day at a time"]])}
    ${values.exit_mode === "intraday" ? field("Exit time", "exit_time", "time") : ""}
    ${field("Lots per entry", "lots")}${field("Capital (₹)", "capital")}
    ${item.uses === "distance" ? field("Distance (strikes from ATM)", "distance", "number", 'min="1" step="1"') : ""}
    ${item.uses === "delta" ? field("Delta (20 means 0.20)", "delta") : ""}
    ${item.delta_exit_multiple ? field("Exit a sold leg when its delta is this many times entry", "delta_exit_multiple") : ""}
    ${field("Stop loss (₹ loss, blank = none)", "stop_loss")}${item.credit ? field("Target (% of credit, blank = none)", "target_pct") : ""}</div>
    <p class="small" style="margin:12px 0 0">${esc(item.about)} Legs: ${esc(legs)}.</p>
    <div class="row" style="margin-top:12px"><span class="muted small">Instruments:</span>${catalog.symbols.map((c) => `<label class="check"><input type="checkbox" data-manual-symbol="${c.symbol}" ${values.symbols.includes(c.symbol) ? "checked" : ""}>${esc(c.label || c.symbol)}</label>`).join("")}</div>
    ${broker?.configured ? `<p class="small muted">Live prices from ${esc(broker.label)}.</p>` : `<div class="notice warn"><strong>Broker not set up</strong><a href="#settings">Save your broker settings</a> to receive live prices.</div>`}
    <div class="row" style="margin-top:12px"><button id="manual-start" class="primary" ${broker?.configured ? "" : "disabled"}>${icon("play")}Start manual forward test</button></div><div id="manual-message" style="margin-top:10px"></div></section>`;
    $("#manual-close").addEventListener("click", () => { box.innerHTML = ""; });
    $("#manual-template").addEventListener("change", (e) => { values.template = e.target.value; values.distance = values.delta = values.delta_exit_multiple = undefined; draw(); });
    $$("[data-manual]", box).forEach((el) => el.addEventListener("input", () => { values[el.dataset.manual] = el.value; }));
    $$("[data-manual]", box).forEach((el) => ["distance", "delta"].includes(el.dataset.manual) && el.addEventListener("change", draw));
    $$("[data-manual-choice]", box).forEach((el) => el.addEventListener("change", () => { values[el.dataset.manualChoice] = el.value; draw(); }));
    $$("[data-manual-symbol]", box).forEach((el) => el.addEventListener("change", () => { values.symbols = $$("[data-manual-symbol]", box).filter((x) => x.checked).map((x) => x.dataset.manualSymbol); }));
    $("#manual-start").addEventListener("click", async () => {
      const message = $("#manual-message"); message.innerHTML = "";
      if (!values.symbols.length) { message.innerHTML = `<div class="notice stop">Tick at least one instrument.</div>`; return; }
      const optional = (v) => v === "" || v === null || v === undefined ? null : Number(v);
      const body = { template: values.template, broker: brokers.selected, symbols: values.symbols, name: values.name || null, entry_time: values.entry_time, exit_mode: values.exit_mode, exit_time: values.exit_time,
        lots: Number(values.lots), capital: Number(values.capital), expiry: values.expiry, entry_dte: String(values.entry_dte).split(",").map((x) => x.trim()).filter(Boolean).map(Number),
        distance: item.uses === "distance" ? optional(values.distance) : null, delta: item.uses === "delta" ? optional(values.delta) : null,
        delta_exit_multiple: item.delta_exit_multiple ? optional(values.delta_exit_multiple) : null, stop_loss: optional(values.stop_loss), target_pct: item.credit ? optional(values.target_pct) : null };
      try { const r = await api("/api/forward/manual", { method: "POST", body }); location.hash = `#forward/${r.id}`; }
      catch (error) { message.innerHTML = `<div class="notice stop" role="alert"><strong>Forward test did not start</strong>${esc(error.message)}</div>`; }
    });
  };
  draw();
  box.scrollIntoView({ behavior: "smooth", block: "start" });
}
/* Algo strategies: option-buying scalper and opening range breakout, every parameter editable */
const ALGO_KEY = "qt.algo-form";
const ALGO_SEGMENTS = [["NSE_FO", "NSE F&O"], ["BSE_FO", "BSE F&O"], ["MCX_FO", "MCX"]];
const ALGO_DEFAULT_SYMBOL = { NSE_FO: "NIFTY", BSE_FO: "SENSEX", MCX_FO: "CRUDEOIL" };
const algoCatalog = {};
function algoSaved() { try { return JSON.parse(localStorage.getItem(ALGO_KEY) || "null") || {}; } catch { return {}; } }
function algoSave(form) { try { localStorage.setItem(ALGO_KEY, JSON.stringify(form)); } catch { /* storage blocked: the form still works */ } }
async function algoForm(brokers, broker) {
  const box = $("#manual-box"), saved = algoSaved();
  const form = { algo: saved.algo || "scalper", segment: saved.segment || "NSE_FO", symbol: saved.symbol || "", name: "", edits: saved.edits || {}, bt: saved.bt || {} };
  const editKey = () => `${form.algo}:${form.segment}`;
  const draw = async () => {
    let symbols = [], fileError = "";
    try {
      algoCatalog[form.segment] ??= await api(`/api/algos?segment=${form.segment}`);
      symbols = (await api(`/api/instruments/symbols?segment=${form.segment}&broker=${encodeURIComponent(brokers.selected)}`)).filter((s) => s.types.includes("CE"));
    } catch (error) { fileError = error.message; }
    const list = algoCatalog[form.segment] || [], item = list.find((a) => a.id === form.algo) || list[0];
    if (!item) { box.innerHTML = `<section class="panel"><div class="notice stop">${esc(fileError || "Algo list did not load")}</div></section>`; return; }
    if (!symbols.some((s) => s.symbol === form.symbol)) form.symbol = (symbols.find((s) => s.symbol === ALGO_DEFAULT_SYMBOL[form.segment]) || symbols[0])?.symbol || "";
    // read the edits when needed, not once: a value typed after the form is drawn must be the one that starts the test
    const value = (p) => { const edits = form.edits[editKey()] || {}; return p.key in edits ? edits[p.key] : p.default; };
    const field = (p) => {
      const v = value(p), id = `algo-${p.key}`;
      if (p.type === "bool") return `<label class="check"><input type="checkbox" data-algo="${p.key}" ${v ? "checked" : ""}>${esc(p.label)}</label>`;
      if (p.type === "choice") return `<label class="field">${esc(p.label)}<select data-algo="${p.key}">${p.choices.map(([c, label]) => `<option value="${esc(c)}" ${c === v ? "selected" : ""}>${esc(label)}</option>`).join("")}</select></label>`;
      const type = p.type.endsWith("time") ? "time" : ["dates", "ints", "ladder"].includes(p.type) ? "text" : "number";
      const shown = Array.isArray(v) ? (p.type === "ladder" ? v.map((x) => (Array.isArray(x) ? x.join(":") : x)) : v).join(", ") : v ?? "";
      return `<label class="field" for="${id}">${esc(p.label)}<input id="${id}" data-algo="${p.key}" type="${type}" value="${esc(shown)}" ${type === "number" ? `step="${p.type === "int" ? 1 : "any"}"` : ""} ${p.min !== undefined && type === "number" ? `min="${p.min}"` : ""} ${p.max !== undefined && type === "number" ? `max="${p.max}"` : ""} ${p.type.startsWith("optional") ? 'placeholder="blank"' : ""}></label>`;
    };
    const groups = [...new Set(item.params.map((p) => p.group))];
    const folded = ["Charges", "Guards"];
    const groupHtml = (g) => `<fieldset class="algo-group"><legend>${esc(g)}</legend><div class="grid">${item.params.filter((p) => p.group === g).map(field).join("")}</div></fieldset>`;
    box.innerHTML = `<section class="panel"><div class="row between"><h2 style="margin:0">Algo strategies</h2><button id="algo-close">${icon("x")}Close</button></div>
    <p class="small muted">Paper trade only. Entries buy at the live ask and exits sell at the live bid. No order is sent to your broker. The test runs every trading day until you stop it.</p>
    <div class="grid">${select("Algo", 'id="algo-pick"', form.algo, list.map((a) => [a.id, a.label]))}${select("Segment", 'id="algo-segment"', form.segment, ALGO_SEGMENTS)}
    ${symbols.length ? select("Underlying", 'id="algo-symbol"', form.symbol, symbols.map((s) => [s.symbol, `${s.symbol}${s.index ? " (index)" : ""}`])) : ""}
    <label class="field">Name (optional)<input id="algo-name" type="text" value="${esc(form.name)}" placeholder="${esc(item.label)} ${esc(form.symbol)}"></label></div>
    ${fileError ? `<div class="notice warn" style="margin-top:10px"><strong>Instrument file needed</strong>${esc(fileError)} <button id="algo-file">${icon("refresh-cw")}Download instrument file</button></div>` : ""}
    <p class="small" style="margin:10px 0">${esc(item.about)}</p>
    ${groups.filter((g) => !folded.includes(g)).map(groupHtml).join("")}
    <details class="algo-more"><summary>Guards and charges</summary>${groups.filter((g) => folded.includes(g)).map(groupHtml).join("")}</details>
    ${broker?.configured ? `<p class="small muted">Live prices from ${esc(broker.label)}.</p>` : `<div class="notice warn"><strong>Broker not set up</strong><a href="#settings">Save your broker settings</a> to receive live prices.</div>`}
    <div class="row" style="margin-top:12px"><button id="algo-start" class="primary" ${broker?.configured && form.symbol ? "" : "disabled"}>${icon("play")}Start algo paper test</button><button id="algo-reset">${icon("rotate-ccw")}Reset to defaults</button></div><div id="algo-message" style="margin-top:10px"></div>
    <fieldset class="algo-group" style="margin-top:16px"><legend>Backtest these settings</legend>
    <p class="small muted" style="margin:0 0 8px">Runs the same rules on Upstox one-minute history, including expired weekly options. Bid and ask are not in the history, so fills use the candle price and the assumed spread.</p>
    <div class="row"><label class="field">From<input id="bt-from" type="date" value="${esc(form.bt["bt-from"] || isoDaysAgo(30))}"></label><label class="field">To<input id="bt-to" type="date" value="${esc(form.bt["bt-to"] || isoDaysAgo(0))}"></label>
    <label class="field">Assumed bid-ask spread (₹)<input id="bt-spread" type="number" step="0.05" min="0" value="${esc(form.bt["bt-spread"] || "0.3")}"></label>
    <button id="bt-run" ${broker?.configured && form.symbol ? "" : "disabled"}>${icon("chart-line")}Run backtest</button></div><div id="bt-result" style="margin-top:10px"></div></fieldset></section>`;
    const remember = () => algoSave({ algo: form.algo, segment: form.segment, symbol: form.symbol, edits: form.edits, bt: form.bt });
    $("#algo-close").addEventListener("click", () => { box.innerHTML = ""; });
    $("#algo-pick").addEventListener("change", (e) => { form.algo = e.target.value; remember(); draw().catch(fail); });
    $("#algo-segment").addEventListener("change", (e) => { form.segment = e.target.value; form.symbol = ""; remember(); draw().catch(fail); });
    $("#algo-symbol")?.addEventListener("change", (e) => { form.symbol = e.target.value; remember(); });
    $("#algo-name").addEventListener("input", (e) => { form.name = e.target.value; });
    $("#algo-file")?.addEventListener("click", async () => { try { await api(`/api/instruments/refresh?broker=${encodeURIComponent(brokers.selected)}`, { method: "POST" }); toast("Instrument file downloaded"); draw().catch(fail); } catch (error) { fail(error); } });
    $$("[data-algo]", box).forEach((el) => el.addEventListener(el.type === "checkbox" || el.tagName === "SELECT" ? "change" : "input", () => {
      const p = item.params.find((x) => x.key === el.dataset.algo);
      (form.edits[editKey()] ??= {})[p.key] = el.type === "checkbox" ? el.checked : el.value;
      remember();
    }));
    $("#algo-reset").addEventListener("click", () => { delete form.edits[editKey()]; remember(); draw().catch(fail); });
    const collect = () => {
      const params = {};
      for (const p of item.params) {
        const v = value(p);
        if (p.type === "bool") params[p.key] = !!v;
        else if (["number", "int", "optional_number"].includes(p.type)) params[p.key] = v === "" || v === null || v === undefined ? null : Number(v);
        else if (["dates", "ints"].includes(p.type)) params[p.key] = Array.isArray(v) ? v : String(v || "");
        else if (p.type === "ladder") params[p.key] = Array.isArray(v) ? v.map((x) => x.join(":")).join(", ") : String(v || "");
        else params[p.key] = v === "" ? null : v;
      }
      return params;
    };
    ["bt-from", "bt-to", "bt-spread"].forEach((id) => $(`#${id}`).addEventListener("input", (e) => { form.bt[id] = e.target.value; algoSave({ algo: form.algo, segment: form.segment, symbol: form.symbol, edits: form.edits, bt: form.bt }); }));
    $("#bt-run").addEventListener("click", async () => {
      const out = $("#bt-result"), button = $("#bt-run");
      button.disabled = true;
      const body = { algo: form.algo, segment: form.segment, underlying: form.symbol, params: collect(), broker: brokers.selected,
        date_from: $("#bt-from").value, date_to: $("#bt-to").value, spread: Number($("#bt-spread").value || 0.3) };
      try {
        out.innerHTML = `<div class="notice" role="status"><strong>Backtest running</strong>The first run downloads one-minute history from Upstox (spot, future and the option chain of every weekly expiry) and can take a few minutes. Later runs use the saved history and take seconds.</div>`;
        out.innerHTML = backtestHtml(await api("/api/algos/backtest", { method: "POST", body }));
      } catch (error) { out.innerHTML = `<div class="notice stop" role="alert"><strong>Backtest did not run</strong>${esc(error.message)}</div>`; }
      button.disabled = false;
    });
    $("#algo-start").addEventListener("click", async () => {
      const message = $("#algo-message"); message.innerHTML = "";
      const params = collect();
      try { const r = await api("/api/forward/algo", { method: "POST", body: { algo: form.algo, segment: form.segment, underlying: form.symbol, params, name: form.name || null, broker: brokers.selected } }); location.hash = `#forward/${r.id}`; }
      catch (error) { message.innerHTML = `<div class="notice stop" role="alert"><strong>Algo test did not start</strong>${esc(error.message)}</div>`; }
    });
  };
  await draw();
  box.scrollIntoView({ behavior: "smooth", block: "start" });
}

const isoDaysAgo = (n) => { const d = new Date(Date.now() - n * 86400000); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`; };
function backtestHtml(r) {
  const s = r.summary;
  const tiles = [["Net P&L", signed(s.net), tone(s.net)], ["Trades", inr(s.trades)], ["Days traded", `${s.days_traded} of ${s.days}`], ["Win rate", s.win_rate === null ? "–" : `${s.win_rate}%`],
    ["Average win", s.avg_win === null ? "–" : `₹${inr(s.avg_win, 2)}`, "profit"], ["Average loss", s.avg_loss === null ? "–" : `₹${inr(s.avg_loss, 2)}`, "loss"], ["Profit factor", s.profit_factor ?? "–"],
    ["Max drawdown", signed(s.max_drawdown), "loss"], ["Charges", `₹${inr(s.costs, 2)}`], ["Best day", signed(s.best_day), tone(s.best_day)], ["Worst day", signed(s.worst_day), tone(s.worst_day)]];
  const days = Object.entries(s.daily).sort();
  const peak = Math.max(1, ...days.map(([, v]) => Math.abs(v)));
  return `<p class="small">${esc(r.underlying)} ${esc(r.start)} to ${esc(r.end)}, assumed spread ₹${r.assumed_spread}. Data ${r.seconds.data}s (${r.api_calls} downloads), computed in ${r.seconds.compute}s.</p>
    <div class="metrics">${tiles.map(([k, v, c]) => `<div class="metric"><span>${k}</span><b class="${c || ""}">${v}</b></div>`).join("")}</div>
    <p class="small">Exits: ${Object.entries(s.reasons).map(([k, v]) => `<span class="tag">${esc(k.replaceAll("_", " "))}: ${v}</span>`).join(" ") || "none"}</p>
    <details data-keep="bt-days"><summary>Net P&amp;L by day</summary><table class="checks"><tbody>${days.map(([d, v]) => `<tr><td>${esc(d)}</td><td class="num ${tone(v)}" style="width:110px">${signed(v)}</td><td><span class="day-bar ${v >= 0 ? "pass" : "fail"}" style="width:${Math.round(100 * Math.abs(v) / peak)}%"></span></td></tr>`).join("")}</tbody></table></details>
    <div class="table-wrap"><table><thead><tr><th>Date</th><th>In</th><th>Out</th><th>Option</th><th class="num">Lots</th><th class="num">Entry</th><th class="num">Exit</th><th>Reason</th><th class="num">Charges</th><th class="num">Net</th></tr></thead>
    <tbody>${r.trades.map((t) => `<tr><td>${esc(t.date)}</td><td>${esc(t.entry_time)}</td><td>${esc(t.exit_time)}</td><td>${esc(t.label)}${t.setup ? `<div class="small muted">${esc(t.setup)}</div>` : t.delta ? `<div class="small muted">delta ${t.delta}</div>` : ""}</td><td class="num">${t.lots}</td><td class="num">${inr(t.entry, 2)}</td><td class="num">${inr(t.exit, 2)}</td><td>${esc(t.reason.replaceAll("_", " "))}</td><td class="num">${inr(t.costs, 2)}</td><td class="num ${tone(t.net)}">${inr(t.net, 2)}</td></tr>`).join("") || `<tr><td colspan="10" class="muted">No trades in this period.</td></tr>`}</tbody></table></div>
    <details><summary>What one-minute history cannot show</summary><ul class="small">${r.limits.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></details>`;
}

/* algo session page: live status, live option chain marked green and red, the last scan and the checks behind every trade */
const mark = (ok) => ok === true ? `<span class="ok-mark pass" title="Passed">✓</span>` : ok === false ? `<span class="ok-mark fail" title="Failed">✗</span>` : `<span class="ok-mark na" title="Not checked">–</span>`;
const n2 = (v) => v === null || v === undefined ? "–" : inr(v, 2);
const n0 = (v) => v === null || v === undefined ? "–" : inr(v);
const timeOf = (iso) => iso ? String(iso).slice(11, 19) : "–";
function checksHtml(checks) {
  if (!checks || !checks.length) return `<p class="small muted">No checks yet.</p>`;
  return `<table class="checks"><tbody>${checks.map((c) => `<tr class="${c.ok === true ? "pass" : c.ok === false ? "fail" : "na"}"><td>${mark(c.ok)}</td><td>${esc(c.name)}</td><td class="num">${esc(c.value ?? "")}</td></tr>`).join("")}</tbody></table>`;
}
function liveChainHtml(chain, algo) {
  if (!chain) return `<p class="muted small">The chain shows while the test is running.</p>`;
  if (!chain.rows.length) return `<p class="muted small">${esc(chain.note || "Waiting for prices")}</p>`;
  const side = (c, kind) => {
    if (!c) return `<td colspan="6"></td>`;
    const cls = algo === "scalper" ? (c.ok ? "pass" : "fail") : c.itm_pick ? "pick" : "";
    const failed = Object.entries(c.checks || {}).filter(([, v]) => v === false).map(([k]) => k).join(", ");
    const tip = algo === "scalper" ? (failed ? `Fails: ${failed}` : "Passes every filter") : c.itm_pick ? "Strike the test buys on this side" : "";
    const cells = [n0(c.oi), `<span class="${tone(c.oi_change)}">${c.oi_change === null || c.oi_change === undefined ? "–" : (c.oi_change > 0 ? "+" : "") + inr(c.oi_change)}</span>`, `<span class="bid">${n2(c.bid)}</span>`, `<span class="ask">${n2(c.ask)}</span>`, `<b class="ltp">${n2(c.ltp)}</b>`, algo === "scalper" ? (c.delta ?? "–") : n0(c.volume)];
    const ordered = kind === "CE" ? cells : [...cells].reverse();
    return ordered.map((v, i) => `<td class="num ${cls}" ${i === (kind === "CE" ? 5 : 0) ? `title="${esc(tip)}"` : ""}>${v}</td>`).join("");
  };
  const last = algo === "scalper" ? "Delta" : "Volume";
  return `<div class="table-wrap"><table class="chain"><thead><tr><th colspan="6" class="ce-head">Calls</th><th></th><th colspan="6" class="pe-head">Puts</th></tr>
    <tr><th class="num">OI</th><th class="num">OI chg</th><th class="num bid">Bid</th><th class="num ask">Ask</th><th class="num ltp">LTP</th><th class="num">${last}</th><th class="num strike">Strike</th><th class="num">${last}</th><th class="num ltp">LTP</th><th class="num ask">Ask</th><th class="num bid">Bid</th><th class="num">OI chg</th><th class="num">OI</th></tr></thead>
    <tbody>${chain.rows.map((r) => `<tr class="${r.atm ? "atm" : ""}">${side(r.CE, "CE")}<td class="num strike">${inr(r.strike)}${r.atm ? ` <span class="tag">ATM</span>` : ""}</td>${side(r.PE, "PE")}</tr>`).join("")}</tbody></table></div>
    <p class="small muted" style="margin:6px 0 0">${chain.rows.length} strikes, ATM ${n0(chain.atm)}, spot ${n2(chain.spot)}, expiry ${esc(chain.expiry)}. ${algo === "scalper" ? "Green: the strike passes every filter now. Red: it fails at least one (hover for which)." : "Highlighted: the strike the test would buy on each side."} Filters: ${esc(chain.filters || "")}. Updates with every tick.</p>`;
}
function scanHtml(scan, algo) {
  if (!scan) return `<p class="muted small">No signal yet today.</p>`;
  if (algo === "scalper") {
    const keys = scan.filters.map((f) => f.key);
    return `<p class="small">${esc(timeOf(scan.time))} ${esc(scan.side)} signal: ${scan.strikes} strikes checked around ATM ${n0(scan.atm)} (spot ${n2(scan.spot)}, forward ${n2(scan.forward)}), ${scan.passed} passed. Risk ₹${inr(scan.risk, 2)}. <b>${esc(scan.result || "")}</b></p>
    <div class="table-wrap"><table class="scan"><thead><tr><th class="num">Strike</th><th class="num bid">Bid</th><th class="num ask">Ask</th><th class="num">Spread</th><th class="num">Volume</th><th class="num">OI</th><th class="num">Delta</th><th class="num">Lots</th><th class="num">Cost</th><th class="num">Stop pts</th><th class="num">Target pts</th><th class="num">Score</th>${scan.filters.map((f) => `<th class="num" title="${esc(f.label)}">${esc(f.label)}</th>`).join("")}</tr></thead>
    <tbody>${scan.rows.map((r) => `<tr class="${r.chosen ? "chosen" : r.reason ? "fail-row" : ""}"><td class="num">${inr(r.strike)}${r.atm ? " ATM" : ""}${r.chosen ? ` <span class="tag good">Chosen</span>` : ""}</td><td class="num bid">${n2(r.bid)}</td><td class="num ask">${n2(r.ask)}</td><td class="num">${n2(r.spread)}</td><td class="num">${n0(r.volume)}</td><td class="num">${n0(r.oi)}</td><td class="num">${r.delta ?? "–"}</td><td class="num">${r.lots ?? "–"}</td><td class="num">${r.cost === null ? "–" : "₹" + inr(r.cost)}</td><td class="num">${n2(r.stop_points)}</td><td class="num">${n2(r.target_points)}</td><td class="num">${r.score ?? "–"}</td>${keys.map((k) => `<td class="num ${r.checks[k] === true ? "pass" : r.checks[k] === false ? "fail" : ""}">${mark(r.checks[k] ?? null)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  }
  const s = scan.setup || {}, o = scan.option || {};
  return `<p class="small">${esc(timeOf(scan.time))} ${esc(s.side || "")} ${esc(s.kind || "")} at ${esc(s.candle || "")}: <b>${esc(scan.result || "")}</b></p>
    <div class="analysis-cols"><div>${checksHtml(scan.checks)}</div><div class="small">
    <div>Option: <b>${esc(o.label || "–")}</b>, bid ${n2(o.bid)} / ask ${n2(o.ask)}, IV ${o.iv ?? "–"}%, delta ${o.delta ?? "–"}</div>
    <div>PCR ${scan.pcr ?? "–"} (put OI ${n0(scan.pe_oi)}, call OI ${n0(scan.ce_oi)})</div>
    <div>OI added near ATM: calls ${n0(scan.ce_oi_added)}, puts ${n0(scan.pe_oi_added)}</div>
    <div>Highest call OI ${n0(scan.call_wall)} (resistance), highest put OI ${n0(scan.put_wall)} (support)</div>
    <div>Underlying ${n2(s.ref)}, stop ${n2(s.stop_ref)}, target ${n2(s.target_ref)}, risk ${n2(s.risk_points)} points</div></div></div>
    ${scan.rows?.length ? `<details data-keep="scan-oi"><summary>Open interest of the ${scan.rows.length} strikes read</summary><div class="table-wrap"><table class="chain"><thead><tr><th class="num">Call OI</th><th class="num">Call OI chg</th><th class="num strike">Strike</th><th class="num">Put OI chg</th><th class="num">Put OI</th></tr></thead><tbody>${scan.rows.map((r) => `<tr class="${r.atm ? "atm" : ""}"><td class="num">${n0(r.CE?.oi)}</td><td class="num ${tone(r.CE?.oi_change)}">${n0(r.CE?.oi_change)}</td><td class="num strike">${inr(r.strike)}</td><td class="num ${tone(r.PE?.oi_change)}">${n0(r.PE?.oi_change)}</td><td class="num">${n0(r.PE?.oi)}</td></tr>`).join("")}</tbody></table></div></details>` : ""}`;
}
const MACHINE_TONE = { OPEN: "good", IDLE: "", COOLDOWN: "warn", HALTED: "bad" };
function algoLiveHtml(v, live) {
  const d = { ...v, ...(live || {}) }, ind = d.ind || {}, plan = d.exit_plan;
  const items = [["State", `<span class="tag ${MACHINE_TONE[d.machine] || ""}">${esc(d.machine)}</span>`], [`${esc(v.underlying)} spot`, `<b class="ltp">${n2(d.spot)}</b>`],
    ["Signal price", n2(d.ref)], ["Trades today", `${d.trades} of ${v.max_trades}`], ["Realized today", `<span class="${tone(d.realized_today)}">${signed(d.realized_today)}</span>`],
    ["Daily loss limit", `₹${inr(v.daily_loss)}`], ["VWAP", n2(ind.vwap)], ["Candles", n0(ind.candles)]];
  if (v.algo === "scalper") items.push(["EMA fast / slow", `${n2(ind.ema_fast)} / ${n2(ind.ema_slow)}`], ["5-candle high / low", `${n2(ind.high)} / ${n2(ind.low)} (${n2(ind.width)})`], ["Risk next trade", v.next_risk === undefined ? "–" : `₹${inr(v.next_risk, 2)}`]);
  if (d.forming) items.push(["Forming candle", `${esc(d.forming.t)} O ${n2(d.forming.o)} H ${n2(d.forming.h)} L ${n2(d.forming.l)} C ${n2(d.forming.c)}`]);
  if (plan) items.push(["Exit plan", plan.mode === "premium" ? `stop ${n2(plan.stop)}, ${plan.target === null ? "no fixed target" : `target ${n2(plan.target)}`}, exit by ${timeOf(plan.deadline)}` : `stop ${n2(plan.stop_ref)}${plan.trailed ? " (at entry)" : ""}, ${plan.target_ref === null ? "no fixed target" : `target ${n2(plan.target_ref)}`}${plan.premium_stop ? `, premium stop ${n2(plan.premium_stop)}` : ""}${plan.profit_price ? `, book profit at option ${n2(plan.profit_price)}` : ""}${plan.loss_cap_price ? `, loss cap at ${n2(plan.loss_cap_price)}` : ""}${plan.lock_price ? (plan.locked ? `, profit locked: sells at option ${n2(plan.lock_price)}` : ", profit lock waiting") : ""}${plan.ladder?.length ? `, lock ladder ${plan.ladder.map(([arm, lock]) => `${n2(arm)}→${n2(lock)}`).join(", ")}: ${plan.ladder_lock === null || plan.ladder_lock === undefined ? "waiting" : `locked, sells at option ${n2(plan.ladder_lock)}`}` : ""}`]);
  return `<div class="stats-grid">${items.map(([k, val]) => `<div><span>${k}</span><b>${val}</b></div>`).join("")}</div>${d.halted ? `<div class="notice warn" style="margin-top:10px">${esc(d.halted)}</div>` : ""}<p class="small muted" style="margin:6px 0 0">Last tick ${esc(timeOf(d.last_tick))}. Updates with every tick.</p>`;
}
function orbHtml(orb) {
  if (!orb) return "";
  const phase = { watch: "Watching for a breakout", broken: "Broken, waiting for a retest", retest: "Retesting, waiting for a bounce", done: "Traded", missed: "Setup dropped" };
  return `<section class="panel"><h2>Opening range ${esc(orb.start)}-${esc(orb.end)}</h2>
    <div class="stats-grid"><div><span>High</span><b>${n2(orb.high)}</b></div><div><span>Low</span><b>${n2(orb.low)}</b></div><div><span>Width</span><b>${orb.width === undefined || orb.width === null ? "–" : `${n2(orb.width)} (${orb.width_pct}%)`}</b></div><div><span>Status</span><b>${!orb.ready ? "Building the range" : orb.valid ? `<span class="tag good">Valid</span>` : `<span class="tag bad">No trades</span>`}</b></div></div>
    ${orb.why ? `<div class="notice warn" style="margin-top:10px">${esc(orb.why)}</div>` : ""}
    <div class="analysis-cols">${["CE", "PE"].map((k) => { const s = orb.sides[k]; return `<div><h3>${k === "CE" ? "Upside: buy call" : "Downside: buy put"}${s.level !== null && s.level !== undefined ? ` at ${n2(s.level)}` : ""}</h3><p class="small"><b>${esc(phase[s.phase] || s.phase)}</b>${s.pivot ? `, retest ${n2(s.pivot)}` : ""}${s.trigger ? `, entry above ${n2(s.trigger)}` : ""}${s.weak ? `, ${s.weak} weak break(s) ignored` : ""}</p>${s.checks?.length ? `<p class="small muted" style="margin:0">Breakout checks (false-breakout filters):</p>${checksHtml(s.checks)}` : ""}</div>`; }).join("")}</div>
    ${orb.false_breaks?.length ? `<p class="small"><b>False breakouts today:</b> ${orb.false_breaks.map((f) => `${esc(f.side)} ${n2(f.level)} at ${esc(f.at)} (closed back at ${n2(f.close)})`).join("; ")}</p>` : ""}</section>`;
}
function motherHtml(mo) {
  if (!mo) return "";
  const label = { waiting: "Waiting for the break", traded: "Traded", weak: "Weak breakout", cancelled: "Cancelled", expired: "Expired", missed: "Missed", skipped: "Skipped" };
  const toneOf = { waiting: "warn", traded: "good", cancelled: "bad", missed: "bad" };
  const last = mo.last_bar;
  const rss = mo.kind === "rss";
  return `<section class="panel"><h2>${rss ? "RSS inside candle zones" : "Mother candle setups"}</h2><p class="small muted" style="margin:0 0 8px">${esc(mo.rules)}</p>
    <div class="stats-grid"><div><span>Candles today</span><b>${n0(mo.bars)}</b></div><div><span>Last candle</span><b>${last ? `${esc(last.t)} O ${n2(last.o)} H ${n2(last.h)} L ${n2(last.l)} C ${n2(last.c)}` : "–"}</b></div><div><span>Average candle</span><b>${n2(mo.average)}</b></div></div>
    ${mo.setups.length ? `<div class="table-wrap"><table><thead><tr><th>Breakout candle</th><th>Side</th><th>${rss ? "Mother (zone)" : "Mother candle"}</th><th class="num">Entry</th><th class="num">Stop</th><th class="num">Size</th><th class="num">× average</th><th>Status</th></tr></thead><tbody>${[...mo.setups].reverse().map((s) => `<tr><td>${esc(s.t)} (candle ${s.number})</td><td>${s.side === "CE" ? "Buy call" : "Buy put"}</td><td>${esc(s.mother_t)} ${n2(s.mother_low)}-${n2(s.mother_high)}</td><td class="num">${s.side === "CE" ? "above" : "below"} ${n2(s.level)}</td><td class="num">${n2(s.stop)}</td><td class="num">${s.span_pct}%</td><td class="num">${s.atr_x ?? "–"}</td><td><span class="tag ${toneOf[s.status] || ""}">${esc(label[s.status] || s.status)}</span>${s.why ? `<div class="small muted">${esc(s.why)}</div>` : ""}</td></tr>`).join("")}</tbody></table></div>` : `<p class="muted small">No setup yet today.</p>`}</section>`;
}
function algoSectionsHtml(s) {
  const v = s.algo;
  if (!v) return "";
  const running = ["running", "waiting"].includes(s.status);
  const pr = v.params || {};
  const exitForm = running && v.algo !== "scalper" ? `<div class="row" style="margin-top:12px;align-items:flex-end">
      <label class="field inline">Book profit at (₹ after charges, 0 = off)<input id="algo-profit" type="number" min="0" step="50" value="${esc(pr.profit_book ?? 0)}" style="width:110px"></label>
      <label class="field inline">Profit lock starts at (₹, 0 = off)<input id="algo-lock-at" type="number" min="0" step="100" value="${esc(pr.profit_lock_at ?? 0)}" style="width:110px"></label>
      <label class="field inline">Lock then sells at (₹, 0 = breakeven)<input id="algo-lock-keep" type="number" min="0" step="100" value="${esc(pr.profit_lock_keep ?? 0)}" style="width:110px"></label>
      <label class="field inline">Max loss per trade (₹, 0 = off)<input id="algo-cap" type="number" min="0" step="50" value="${esc(pr.loss_cap ?? 0)}" style="width:110px"></label>
      <label class="field inline">Daily loss limit (₹)<input id="algo-daily" type="number" min="1" step="100" value="${esc(pr.daily_loss ?? "")}" style="width:110px"></label>
      <button id="algo-save">${icon("save")}Save exit settings</button><span id="algo-save-note" class="small muted"></span></div>` : "";
  return `<section class="panel"><div class="row between"><h2 style="margin:0">${esc(v.label)}: ${esc(v.underlying)} ${v.expiry ? `<span class="small muted">expiry ${esc(v.expiry)}${v.dte !== null && v.dte !== undefined ? `, ${v.dte === 0 ? "expiry day" : `${v.dte} day${v.dte === 1 ? "" : "s"} to expiry`}` : ""}</span>` : ""}</h2>${running ? `<div class="row">${s.open.length ? `<button class="primary" id="algo-squareoff">${icon("square")}Square off now</button>` : ""}<button class="danger" id="algo-halt">${icon("square")}Kill switch: close and stop entries today</button></div>` : ""}</div>${exitForm}<div id="algo-live">${algoLiveHtml(v, null)}</div>${v.backfill ? `<p class="small muted" style="margin:6px 0 0">Started late: ${v.backfill.count} one-minute candles ${esc(v.backfill.first)}-${esc(v.backfill.last)} of today were loaded from the broker${v.algo === "mother" ? ", so setups are found from the whole day's candles" : v.algo === "orb" ? ", so the opening range and VWAP cover the whole day" : ", so VWAP and the EMAs cover the whole day"}.</p>` : ""}</section>
  ${v.settings?.length ? `<section class="panel"><details data-keep="algo-settings"><summary style="cursor:pointer"><h2 style="display:inline;margin:0">Model settings</h2> <span class="small muted">every rule and number this test runs with</span></summary><div class="table-wrap pos-scroll" style="margin-top:10px"><table class="rules"><tbody>${v.settings.map(([group, label, value], i) => `<tr>${i === 0 || v.settings[i - 1][0] !== group ? `<th scope="row" style="white-space:nowrap;text-align:left;vertical-align:top" rowspan="${v.settings.filter((x, j) => j >= i && x[0] === group && v.settings.slice(i, j + 1).every((y) => y[0] === group)).length}">${esc(group)}</th>` : ""}<td>${esc(label)}</td><td class="num" style="white-space:nowrap"><b>${esc(value)}</b></td></tr>`).join("")}</tbody></table></div></details></section>` : ""}
    ${orbHtml(v.orb)}${motherHtml(v.mother)}
    ${v.algo === "scalper" && v.signal ? `<section class="panel"><h2>Last signal</h2>${checksHtml(v.signal.checks)}</section>` : ""}
    <section class="panel"><h2>Live option chain</h2><div id="algo-chain">${liveChainHtml(s.chain, v.algo)}</div></section>
    <section class="panel"><h2>Last strike scan</h2>${scanHtml(v.scan, v.algo)}</section>`;
}
// Entry delta of a leg; a leg entered outside its delta rule keeps running but is marked.
function deltaCell(leg, check) {
  if (!Number.isFinite(leg.entry_delta)) return "–";
  const value = inr(Math.abs(leg.entry_delta) * 100, 1);
  if (!check) return value;
  return check.ok ? `<span title="Rule allows ${esc(check.rule)}">${value}</span>` : `<span class="loss" title="Rule allows ${esc(check.rule)}">${value}</span> <span class="tag bad">outside ${esc(check.rule)}</span>`;
}
// ---- leg exits: a leg can close (stop, delta exit, expiry...) while the rest of its position stays open ----
const EXIT_REASON = { stop: "Stop hit", target: "Target hit", delta: "Delta exit", time: "Time exit", daily_limit: "Daily loss limit",
  expiry: "Expired, settled at intrinsic value", expiry_no_price: "Expired, closed at last price (no settlement price)",
  manual_square_off: "Squared off by hand", manual_stop: "Your stop hit", manual_target: "Your target hit", ladder_lock: "Lock ladder: fell back to the lock", session_stopped: "Test stopped" };
const exitReason = (r) => EXIT_REASON[r] || String(r || "").replaceAll("_", " ");
const legName = (l) => l.label || `${l.strike}${l.type}`;
const legCosts = (l) => (l.entry_cost || 0) + (l.exit_cost || 0);
const legNet = (l) => l.pnl - legCosts(l);
const exitTag = (r) => `<span class="tag ${["stop", "manual_stop", "daily_limit"].includes(r) ? "bad" : ["target", "manual_target", "ladder_lock"].includes(r) ? "good" : ""}">${esc(exitReason(r))}</span>`;
// closed legs of positions that are still open
const partlyClosed = (s) => s.open.flatMap((p) => p.legs.filter((l) => l.exit !== undefined).map((l) => ({ p, l })));
function legExitEvents(s) {
  const out = [];
  for (const [p, isOpen] of [...s.open.map((p) => [p, true]), ...s.closed.map((p) => [p, false])]) {
    if (!isOpen && p.legs.length < 2) continue;                        // a one-leg trade already has its "paper exit" line
    for (const l of p.legs) {
      if (l.exit === undefined || !l.exit_ts || l.reason === "manual_square_off") continue;   // hand square-offs are logged by the server
      const rest = isOpen ? p.legs.filter((x) => x.exit === undefined) : [];
      const back = l.action === "SELL" ? "BUY back" : "SELL";
      const tail = rest.length ? ` Position #${p.id} (${p.signal || ""} entry) stays open: ${rest.map((x) => `${x.action} ${legName(x)}`).join(", ")}.` : "";
      out.push({ ts: l.exit_ts, kind: "leg_exit", reason: l.reason,
        text: `${p.symbol} #${p.id} leg closed (${exitReason(l.reason)}): ${back} ${legName(l)} × ${inr(l.qty)} @ ${n2(l.exit)}, entry ${n2(l.entry)}. Leg P&L ${inr(l.pnl, 2)}, charges ${inr(legCosts(l), 2)}, net ${inr(legNet(l), 2)}.${tail}` });
    }
  }
  return out;
}
const EVENT_TAG = { entry: ["good", "Entry"], exit: ["", "Position closed"], square_off: ["warn", "Square off"], limit: ["bad", "Loss limit"],
  skip: ["", "Skipped"], idle: ["", "No entry today"], catch_up: ["", "Catch-up"], warning: ["warn", "Warning"], started: ["", "Started"], stopped: ["", "Stopped"], feed: ["", "Feed"], levels: ["warn", "Stop/target set"], settings: ["", "Settings"] };
function activityHtml(s) {
  const events = [...s.events, ...legExitEvents(s)].sort((a, b) => String(b.ts).localeCompare(String(a.ts)));
  const tag = (e) => e.kind === "leg_exit" ? exitTag(e.reason) : EVENT_TAG[e.kind] ? `<span class="tag ${EVENT_TAG[e.kind][0]}">${EVENT_TAG[e.kind][1]}</span>` : "";
  return `<div class="table-wrap activity-log" tabindex="0" aria-label="Activity, newest first"><table><tbody>${events.map((e) => `<tr><td class="muted" style="white-space:nowrap">${esc(String(e.ts).replace("T", " "))}</td><td style="white-space:nowrap">${tag(e)}</td><td>${esc(e.text)}</td></tr>`).join("")}</tbody></table></div>`;
}
function partlyClosedHtml(s) {
  const rows = partlyClosed(s);
  if (!rows.length) return "";
  return `<h3 style="margin:14px 0 6px">Legs already closed in positions still open</h3>
  <p class="small muted" style="margin:0 0 6px">Each row is a leg that has exited while the other legs of its position keep running. Its net is already in realised P&amp;L. The whole position moves to the table above when its last leg closes.</p>
  <div class="table-wrap pos-scroll"><table><thead><tr><th>Symbol</th><th>Position</th><th>Entered</th><th>Exited</th><th>Leg (strike)</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">Exit</th><th class="num">Leg P&amp;L</th><th>Reason</th><th class="num">Costs</th><th class="num">Net</th><th>Still open</th></tr></thead><tbody>${rows.map(({ p, l }) => `<tr><td>${esc(p.symbol)}</td><td>#${p.id} <span class="small muted">${esc(p.signal || "")}</span></td><td>${esc(String(l.entry_ts || p.fill_ts || "").replace("T", " "))}</td><td>${esc(String(l.exit_ts).replace("T", " "))}</td><td>${esc(l.action)} ${esc(legName(l))}</td><td class="num">${inr(l.qty)}</td><td class="num">${n2(l.entry)}</td><td class="num">${n2(l.exit)}</td><td class="num ${tone(l.pnl)}">${inr(l.pnl, 2)}</td><td>${exitTag(l.reason)}</td><td class="num">${inr(legCosts(l), 2)}</td><td class="num ${tone(legNet(l))}">${inr(legNet(l), 2)}</td><td class="small">${esc(p.legs.filter((x) => x.exit === undefined).map((x) => `${x.action} ${legName(x)}`).join(", ") || "–")}</td></tr>`).join("")}</tbody></table></div>`;
}
const levelBox = (key, kind, value, hint) => `<input class="lvl" type="number" min="0" step="0.05" inputmode="decimal" data-lvl="${key}" data-kind="${kind}" data-saved="${value ?? ""}" value="${value ?? ""}" placeholder="${kind === "stop" ? "Stop" : "Target"}: ${esc(hint)}" aria-label="${kind === "stop" ? "Stop" : "Target"} price for leg ${key}" title="${kind === "stop" ? "Stop" : "Target"} price. Press Enter or leave the box to apply; Esc undoes.">`;
function wireLevelBoxes(id) {
  const boxOf = (lvl, kind) => $(`input.lvl[data-lvl="${lvl}"][data-kind="${kind}"]`);
  const send = async (box) => {
    if (page.rendering || box.dataset.busy) return;
    const typed = box.value.trim();
    if (typed === box.dataset.saved) { box.classList.toggle("lvl-dirty", false); return; }
    const other = boxOf(box.dataset.lvl, box.dataset.kind === "stop" ? "target" : "stop");
    const num = (v) => v === "" ? null : Number(v);
    if (typed !== "" && !(Number(typed) > 0)) { toast("Type a price above 0, or empty the box to take it off"); box.value = box.dataset.saved; box.classList.toggle("lvl-dirty", false); return; }
    const body = box.dataset.kind === "stop" ? { stop: num(typed), target: num(other?.dataset.saved ?? "") } : { stop: num(other?.dataset.saved ?? ""), target: num(typed) };
    box.dataset.busy = "1";
    try {
      const done = await api(`/api/forward/${id}/legs/${box.dataset.lvl}/levels`, { method: "PUT", body });
      for (const [kind, value] of [["stop", done.stop], ["target", done.target]]) {
        const b = boxOf(box.dataset.lvl, kind);
        if (b) { b.dataset.saved = value ?? ""; if (b === box || !b.classList.contains("lvl-dirty")) b.value = value ?? ""; }
      }
      box.classList.toggle("lvl-dirty", false); box.classList.toggle("lvl-bad", false);
      box.classList.toggle("lvl-saved", true); setTimeout(() => box.classList.toggle("lvl-saved", false), 1500);
      toast(`Leg ${box.dataset.lvl}: ${box.dataset.kind} ${typed === "" ? "taken off" : `set to ${inr(Number(typed), 2)}`}`);
    } catch (error) {
      box.value = box.dataset.saved; box.classList.toggle("lvl-dirty", false);
      box.classList.toggle("lvl-bad", true); setTimeout(() => box.classList.toggle("lvl-bad", false), 2500);
      fail(error);
    } finally { delete box.dataset.busy; }
  };
  $$("input.lvl").forEach((box) => {
    box.addEventListener("input", () => box.classList.toggle("lvl-dirty", box.value.trim() !== box.dataset.saved));
    box.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); send(box); }
      else if (e.key === "Escape") { box.value = box.dataset.saved; box.classList.toggle("lvl-dirty", false); box.blur(); }
    });
    box.addEventListener("blur", () => send(box));
    box.addEventListener("wheel", (e) => { if (document.activeElement === box) e.preventDefault(); }, { passive: false });   // the mouse wheel must not change a price
  });
}
function closedTradesHtml(s) {
  if (!s.closed.length) return partlyClosed(s).length ? `<p class="muted">No position is fully closed yet.</p>` : `<p class="muted">No closed trades yet.</p>`;
  const legLine = (l, key) => { const qty = l.qty; return `<div>${esc(l.action)} ${esc(l.label || `${l.strike}${l.type}`)} <span class="muted">× ${inr(qty)}</span>${Number.isFinite(l.entry_delta) ? ` <span class="small">Δ ${deltaCell(l, s.delta_checks?.[key])}</span>` : ""}</div>`; };
  return `<div class="table-wrap pos-scroll"><table><thead><tr><th>Symbol</th><th>Entered</th><th>Exited</th><th>Leg (strike)</th><th class="num">Entry</th><th class="num">Exit</th><th class="num">Leg P&amp;L</th><th>Reason</th><th class="num">Costs</th><th class="num">Net</th></tr></thead><tbody>${s.closed.map((t, i) => `<tr><td>${esc(t.symbol)}</td><td>${esc(t.fill_ts.replace("T", " "))}</td><td>${esc(t.exit_ts.replace("T", " "))}</td>
    <td>${t.legs.map((l, n) => legLine(l, `${t.id}-${n}`)).join("")}</td><td class="num">${t.legs.map((l) => `<div>${n2(l.entry)}</div>`).join("")}</td><td class="num">${t.legs.map((l) => `<div>${n2(l.exit)}</div>`).join("")}</td><td class="num">${t.legs.map((l) => `<div class="${tone(l.pnl)}">${n2(l.pnl)}</div>`).join("")}</td>
    <td>${esc(t.exit_reason.replaceAll("_", " "))}</td><td class="num">${inr(t.costs, 2)}</td><td class="num ${tone(t.net_pnl)}">${inr(t.net_pnl, 2)}</td></tr>
    ${t.analysis ? `<tr class="detail-row"><td colspan="10"><details data-keep="trade-${t.id}-${i}"><summary>Why this trade: signal, filters and the strikes checked at entry</summary>${t.analysis.signal ? checksHtml(t.analysis.signal.checks) : ""}${t.analysis.breakout?.length ? `<p class="small muted" style="margin:6px 0 0">Breakout checks</p>${checksHtml(t.analysis.breakout)}` : ""}${scanHtml(t.analysis.scan, s.algo?.algo || (t.analysis.signal ? "scalper" : "orb"))}${t.exit_plan ? `<p class="small">Exit plan: ${t.exit_plan.mode === "premium" ? `stop ${n2(t.exit_plan.stop)}, ${t.exit_plan.target === null ? "no fixed target" : `target ${n2(t.exit_plan.target)}`}` : `stop ${n2(t.exit_plan.stop_ref)}, ${t.exit_plan.target_ref === null ? "no fixed target" : `target ${n2(t.exit_plan.target_ref)}`}`}${t.exit_plan.ladder?.length ? `, lock ladder ${t.exit_plan.ladder.map(([arm, lock]) => `${n2(arm)}→${n2(lock)}`).join(", ")}` : ""}</p>` : ""}</details></td></tr>` : ""}`).join("")}</tbody></table></div>`;
}

// fourth number of the shape "open-closed-pending-legsOut": legs closed inside positions that are still open
const legsOutOf = (s) => Number(String(s.shape || "").split("|")[0].split("-")[3] || 0);
const rupees = (v) => v === null || v === undefined ? "Not set" : `₹${inr(v)}`;
const usedPct = (v) => v === null || v === undefined ? "Not set" : `${inr(v, 1)}%`;
function drawMargin(d) {
  const used = $("#margin-used"), share = $("#margin-util"), allocated = $("#margin-allocated");
  if (allocated) allocated.textContent = rupees(d.margin_allocated);
  if (used) used.textContent = rupees(d.margin_used);
  if (share) share.textContent = usedPct(d.margin_utilisation);
}
const sessionTag = (s) => `<span class="tag ${{ running: "good", waiting: "warn", error: "bad" }[s] || ""}">${{ running: "Running", waiting: "Waiting for market", error: "Stopped by error", stopped: "Stopped" }[s] || esc(s)}</span>`;
function connectLive(id) {
  if (liveSocket && liveSocket.sessionId === id && liveSocket.readyState <= 1) return;
  if (Date.now() < liveRetryAt) return;
  if (liveSocket) liveSocket.close();
  try { liveSocket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/forward/${id}/live`); } catch { liveSocket = null; return; }
  liveSocket.sessionId = id;
  liveSocket.onmessage = (event) => {
    const d = JSON.parse(event.data);
    if (location.hash !== `#forward/${id}`) { liveSocket?.close(); return; }
    if (d.running === false) return;
    if (d.shape !== page.dataset.shape) { showSession(id).catch(fail); return; }
    const net = $("#net-pnl");
    if (net) { net.textContent = signed(d.net_pnl); net.className = tone(d.net_pnl); }
    for (const [sel, value] of [["#realised-pnl", d.realised_pnl], ["#unrealised-pnl", d.unrealised_pnl]]) {
      const box = $(sel);
      if (box && value !== undefined) { box.textContent = signed(value); box.className = tone(value); }
    }
    drawMargin(d);
    if (d.chain !== undefined) { const box = $("#algo-chain"); if (box) box.innerHTML = liveChainHtml(d.chain, page.dataset.algo); }
    if (d.algo_live && page.algoView) { const box = $("#algo-live"); if (box) box.innerHTML = algoLiveHtml(page.algoView, d.algo_live); }
    for (const [key, [bid, ask]] of Object.entries(d.depth || {})) {
      const b = $(`[data-bid="${key}"]`), a = $(`[data-ask="${key}"]`);
      if (b) b.textContent = bid === null || bid === undefined ? "–" : inr(bid, 2);
      if (a) a.textContent = ask === null || ask === undefined ? "–" : inr(ask, 2);
    }
    const note = $("#depth-note");
    if (note && d.depth !== undefined) note.textContent = d.depth_error || "Bid and ask from the broker, refreshed every 1.5 seconds.";
    for (const [key, [ltp, pnl]] of Object.entries(d.legs)) {
      const price = $(`[data-ltp="${key}"]`), value = $(`[data-pnl="${key}"]`);
      if (price) price.textContent = inr(ltp, 2);
      if (value) { value.textContent = inr(pnl, 2); value.className = `num ${tone(pnl)}`; }
    }
  };
  liveSocket.onopen = () => { liveSocket.opened = true; };
  liveSocket.onclose = () => { if (liveSocket && liveSocket.sessionId === id) { if (!liveSocket.opened) liveRetryAt = Date.now() + 30000; liveSocket = null; } };
}
async function showSession(id) {
  const s = await api(`/api/forward/${id}`);
  if (location.hash !== `#forward/${id}`) return;
  const legs = (p) => p.legs.map((l) => `${l.action[0]} ${l.label || `${l.strike}${l.type}`}`).join(" | ");
  const anyDelta = [...s.open, ...s.closed].some((p) => p.legs.some((l) => Number.isFinite(l.entry_delta)));
  const canClose = ["running", "waiting"].includes(s.status);
  const canLevel = canClose && s.kind === "legs";      // stop / target by hand: only for legs you placed yourself, never for strategy or algo tests
  const multiLeg = s.open.some((p) => p.legs.length > 1);
  const openRows = s.open.flatMap((p) => p.legs.map((l, i) => {
    const key = `${p.id}-${i}`, out = p.legs.filter((x) => x.exit !== undefined).length;
    const where = multiLeg ? `<td>#${p.id} <span class="small muted">${esc(p.signal || "")}</span>${out ? `<div class="small muted">${out} of ${p.legs.length} legs closed</div>` : ""}</td>` : "";
    const name = `<td>${esc(l.action)} ${esc(legName(l))}${l.lots ? `<div class="small muted">${inr(l.lots)} lot</div>` : ""}</td>`;
    if (l.exit !== undefined) {   // this leg has exited; the rest of the position is still running
      return `<tr class="leg-closed">${where}<td>${esc(p.symbol)}</td><td>${esc(p.expiry)}</td>${name}<td class="num">${inr(l.qty)}</td><td class="num">${inr(l.entry, 2)}</td>${anyDelta ? `<td class="num">${deltaCell(l, s.delta_checks?.[key])}</td>` : ""}<td colspan="2">${exitTag(l.reason)} <span class="small muted">${esc(String(l.exit_ts).slice(11))}</span></td><td class="num">exit ${inr(l.exit, 2)}</td><td class="num ${tone(legNet(l))}" title="Leg P&amp;L ${inr(l.pnl, 2)} less charges ${inr(legCosts(l), 2)}. Already in realised P&amp;L.">${inr(legNet(l), 2)} <span class="small muted">realised</span></td>${canLevel ? "<td></td>" : ""}${canClose ? "<td></td>" : ""}</tr>`;
    }
    const v = (l.action === "BUY" ? 1 : -1) * (l.last - l.entry) * l.qty;
    return `<tr>${where}<td>${esc(p.symbol)}</td><td>${esc(p.expiry)}</td>${name}<td class="num">${inr(l.qty)}</td><td class="num">${inr(l.entry, 2)}</td>${anyDelta ? `<td class="num">${deltaCell(l, s.delta_checks?.[key])}</td>` : ""}<td class="num bid" data-bid="${key}">–</td><td class="num ask" data-ask="${key}">–</td><td class="num ltp" data-ltp="${key}">${inr(l.last, 2)}</td><td class="num ${tone(v)}" data-pnl="${key}">${inr(v, 2)}</td>${canLevel ? `<td class="lvl-cell">${levelBox(key, "stop", l.user_stop, "none")}${levelBox(key, "target", l.user_target, "none")}</td>` : ""}${canClose ? `<td class="num"><button class="sq-leg" data-sqleg="${key}" data-name="${esc(`${l.action} ${legName(l)}`)}" data-side="${l.action === "BUY" ? "bid" : "ask"}">${icon("square")}Square off</button></td>` : ""}</tr>`;
  })).join("");
  const legsOut = partlyClosed(s).length;
  page.dataset.shape = s.shape || "";
  page.dataset.algo = s.algo?.algo || "";
  page.algoView = s.algo || null;
  const keptOpen = new Set($$("details[data-keep]").filter((d) => d.open).map((d) => d.dataset.keep));
  const typing = $$("input.lvl.lvl-dirty").map((b) => [b.dataset.lvl, b.dataset.kind, b.value]);
  const focused = document.activeElement?.matches?.("input.lvl") ? [document.activeElement.dataset.lvl, document.activeElement.dataset.kind] : null;
  page.rendering = true;
  page.innerHTML = `<div class="row between"><div><h1>${esc(s.strategy || s.name)}</h1><p class="lede">${s.strategy_file ? `Strategy file ${esc(s.strategy_file)}. ` : s.manual ? "Manual strategy. " : ""}Instruments: ${s.symbols.map(esc).join(", ")}</p></div><div class="row">${sessionTag(s.status)}<a class="button" href="/api/forward/${id}/report.html">${icon("download")}Download HTML report</a><a class="button" href="/api/forward/${id}/report.xlsx">${icon("download")}Download Excel report</a>${["running", "waiting", "error"].includes(s.status) ? `<button class="danger" id="stop">${icon("square")}Stop test</button>` : ""}<button class="danger" id="delete-session">${icon("trash-2")}Delete</button><a href="#forward">All strategies</a></div></div>
  ${s.message ? `<div class="notice warn" role="status">${esc(s.message)}</div>` : ""}
  <div class="metrics one-line"><div class="metric"><span>Net P&amp;L</span><b id="net-pnl" class="${tone(s.net_pnl)}">${signed(s.net_pnl)}</b></div><div class="metric"><span>Realised P&amp;L</span><b id="realised-pnl" class="${tone(s.realised_pnl)}">${signed(s.realised_pnl)}</b></div><div class="metric"><span>Unrealised P&amp;L</span><b id="unrealised-pnl" class="${tone(s.unrealised_pnl)}">${signed(s.unrealised_pnl)}</b></div><div class="metric"><span>Margin allocated</span><b id="margin-allocated">${rupees(s.margin_allocated)}</b></div><div class="metric"><span>Margin used${s.margin_basis === "estimated" ? " (estimated)" : ""}</span><b id="margin-used">${rupees(s.margin_used)}</b></div><div class="metric"><span>Margin utilised${s.margin_basis === "estimated" ? " (estimated)" : ""}</span><b id="margin-util">${usedPct(s.margin_utilisation)}</b></div><div class="metric"><span>Open positions</span><b>${s.open_positions}</b></div><div class="metric"><span>Closed trades</span><b>${s.closed_trades}</b></div>${legsOut ? `<div class="metric" title="Legs that have exited (stop, expiry...) while the rest of their position is still open. Their net is in realised P&amp;L."><span>Legs closed in open positions</span><b>${legsOut}</b></div>` : ""}</div>
  ${s.kind === "algo" ? `<p class="small muted">The algo only buys options, so margin used is the premium paid for the open position. Margin allocated is the capital you set.</p>` : s.margin_basis === "estimated" ? `<p class="small muted">This strategy sets no margin, so margin used is estimated like exchange margin. It is the largest loss of the position for any price within the instrument's price_scan of today's level (9.15% for NIFTY and SENSEX), at today's prices, plus 2% exposure margin on every sold option and another 2% on its expiry day, and bought options count their premium. Rates are in config/instruments.json. Your broker's figure can differ slightly.</p>` : ""}
  ${(s.rules || []).length ? `<section class="panel"><h2>Strategy rules</h2><div class="table-wrap"><table class="rules"><tbody>${s.rules.map(([label, text]) => `<tr><th scope="row" style="white-space:nowrap;text-align:left">${esc(label)}</th><td>${esc(text)}</td></tr>`).join("")}</tbody></table></div></section>` : ""}
  <section class="panel"><h2>Open positions</h2>${openRows ? `<div class="table-wrap pos-scroll"><table><thead><tr>${multiLeg ? "<th>Position</th>" : ""}<th>Symbol</th><th>Expiry</th><th>Leg</th><th class="num">Qty</th><th class="num">Entry</th>${anyDelta ? '<th class="num">Entry delta</th>' : ""}<th class="num bid">Bid</th><th class="num ask">Ask</th><th class="num ltp">LTP</th><th class="num">P&amp;L</th>${canLevel ? '<th title="Price of this leg. Applies when you press Enter or leave the box">Stop / Target</th>' : ""}${canClose ? '<th class="num"><span class="sr-only">Square off</span></th>' : ""}</tr></thead><tbody>${openRows}</tbody></table></div><p id="depth-note" class="small muted" style="margin:8px 0 0">${["running", "waiting"].includes(s.status) ? "Bid and ask load from the broker every 1.5 seconds." : "Bid and ask show while the test is running."}</p>${canLevel ? `<p class="small muted" style="margin:4px 0 0">Stop / Target: type a price for the leg and press Enter, or move to another box, to apply it. Esc undoes what you typed; empty the box and press Enter to take it off. A bought leg exits when its price falls to the stop or rises to the target; a sold leg the other way round. Only that leg closes; the other legs keep running.</p>` : ""}` : `<p class="muted">No open positions.</p>`}</section>
  ${algoSectionsHtml(s)}
  ${(s.pending_legs || []).length ? `<section class="panel"><h2>Waiting to fill</h2><p class="small muted">These legs execute together once every leg's market is trading. Each fills at its first live price.</p><div class="table-wrap"><table><thead><tr><th>Leg</th><th>Side</th><th class="num">Lots</th><th class="num">Qty</th><th>Status</th></tr></thead><tbody>${s.pending_legs.map((l) => `<tr><td>${esc(l.label || `${l.strike}${l.type}`)}</td><td>${esc(l.action)}</td><td class="num">${l.lots ?? ""}</td><td class="num">${inr(l.qty)}</td><td>${l.entry !== undefined ? `Filled at ${inr(l.entry, 2)}` : "Waiting"}</td></tr>`).join("")}</tbody></table></div></section>` : ""}
  <section class="panel"><h2>Closed trades</h2>${closedTradesHtml(s)}${partlyClosedHtml(s)}</section>
  <section class="panel"><h2>Activity</h2>${activityHtml(s)}</section>`;
  page.rendering = false;
  $$("details[data-keep]").forEach((d) => { if (keptOpen.has(d.dataset.keep)) d.open = true; });
  for (const [lvl, kind, value] of typing) { const b = $(`input.lvl[data-lvl="${lvl}"][data-kind="${kind}"]`); if (b) { b.value = value; b.classList.toggle("lvl-dirty", true); } }
  wireLevelBoxes(id);
  if (focused) $(`input.lvl[data-lvl="${focused[0]}"][data-kind="${focused[1]}"]`)?.focus();
  $$("[data-sqleg]").forEach((button) => button.addEventListener("click", async () => {
    const { sqleg, name, side } = button.dataset;
    if (!confirm(`Square off ${name} now at the ${side}? The rest of the position and the test keep running.`)) return;
    button.disabled = true;
    try {
      const done = await api(`/api/forward/${id}/legs/${sqleg}/squareoff`, { method: "POST" });
      toast(`${name} squared off at ${inr(done.exit, 2)} (${done.at === "ltp" ? "last price" : done.at})`);
    } catch (error) { fail(error); }
    showSession(id).catch(fail);
  }));
  $("#algo-squareoff")?.addEventListener("click", async () => {
    if (!confirm("Sell the open position at the bid now? The test keeps running and can take its next trade.")) return;
    try { await api(`/api/forward/${id}/squareoff`, { method: "POST" }); toast("Position squared off"); } catch (error) { fail(error); }
    showSession(id).catch(fail);
  });
  $("#algo-save")?.addEventListener("click", async () => {
    const note = $("#algo-save-note");
    const body = { params: { profit_book: Number($("#algo-profit").value || 0), profit_lock_at: Number($("#algo-lock-at").value || 0), profit_lock_keep: Number($("#algo-lock-keep").value || 0), loss_cap: Number($("#algo-cap").value || 0), daily_loss: Number($("#algo-daily").value) } };
    try { await api(`/api/forward/${id}/params`, { method: "PUT", body }); note.textContent = "Saved. It applies to the open position at once."; showSession(id).catch(fail); }
    catch (error) { note.textContent = ""; fail(error); }
  });
  $("#algo-halt")?.addEventListener("click", async () => { if (confirm("Close the open paper position at the bid and take no more entries today?")) { await api(`/api/forward/${id}/halt`, { method: "POST" }).catch(fail); showSession(id).catch(fail); } });
  $("#delete-session").addEventListener("click", async () => { if (await deleteSession(id, s.strategy || s.name, ["running", "waiting"].includes(s.status))) { if (liveSocket) liveSocket.close(); location.hash = "#forward"; } });
  $("#stop")?.addEventListener("click", async () => { if (confirm("Stop this test and close its paper positions?")) { await api(`/api/forward/${id}/stop`, { method: "POST" }).catch(fail); showSession(id); } });
  if (["running", "waiting"].includes(s.status)) {
    connectLive(id);
    // prices arrive on the websocket with every tick; this reload is only a fallback (and for algo pages, rare, so open details stay open)
    repeat(() => showSession(id).catch(fail), liveSocket && liveSocket.readyState === 1 ? (s.algo ? 30000 : 5000) : 1500);
  } else { clearInterval(timer); if (liveSocket) liveSocket.close(); }
}

/* Leg builder: ready-made or hand-picked legs (up to 8) from the broker's instrument file, analysed live and executed as a paper trade */
const SEGMENTS = [["NSE_FO", "NSE F&O"], ["BSE_FO", "BSE F&O"], ["MCX_FO", "MCX"], ["NSE_EQ", "NSE equity"], ["BSE_EQ", "BSE equity"], ["NSE_COM", "NSE commodity"], ["NCD_FO", "NSE currency"], ["BCD_FO", "BSE currency"]];
const OPTION_SEGMENTS = ["NSE_FO", "BSE_FO", "MCX_FO", "NSE_COM", "NCD_FO", "BCD_FO"];
const PREFERRED = ["NIFTY", "SENSEX", "CRUDEOIL", "RELIANCE", "USDINR"];
const MAX_LEGS = 8;
const builder = {
  broker: null, legs: [], symbols: {}, quotes: {}, quoteError: "", feed: "", file: null, socket: null, multiplier: 1,
  ready: { segment: "NSE_FO", symbol: "NIFTY", expiry: "", expiries: [], underlyingKey: "", futureKey: "", category: "Neutral", template: null, label: "", width: null, hedge: null, shift: 0, step: null, usesWidth: false, usesHedge: false, waiting: null },
  templates: null, analysis: null, analysisError: "", analyseTimer: null, analysedAt: 0,
  extra: { name: "", stop_loss: "", target: "", exit_time: "", capital: "" },
};
const newLeg = (from) => ({ segment: from?.segment || "NSE_FO", symbol: from?.symbol || "NIFTY", type: from?.type || "CE", expiry: from?.expiry || "", strike: from?.strike ?? null, side: "BUY", lots: 1, baseLots: 1, price: null, priceManual: false, contracts: null, row: null });
const price = (v) => v === null || v === undefined ? "–" : inr(v, 2);
const brokerQuery = () => `broker=${encodeURIComponent(builder.broker)}`;
const options = (items, chosen) => items.map(([value, text]) => `<option value="${esc(value)}" ${String(value) === String(chosen) ? "selected" : ""}>${esc(text)}</option>`).join("");
const away = (v) => Math.sign(v) * Math.round(Math.abs(v));                // halves away from zero, as Sensibull shows them
const money = (v) => v === null || v === undefined ? "–" : `${v < 0 ? "-" : ""}₹${inr(Math.abs(away(v)))}`;
const signedMoney = (v) => v === null || v === undefined ? "–" : `${v > 0 ? "+" : v < 0 ? "-" : ""}₹${inr(Math.abs(away(v)))}`;
const pctText = (v) => v === null || v === undefined ? "" : ` (${v > 0 ? "+" : ""}${inr(v, 1)}%)`;
async function builderSymbols(segment) {
  builder.symbols[segment] ??= await api(`/api/instruments/symbols?segment=${encodeURIComponent(segment)}&${brokerQuery()}`);
  return builder.symbols[segment];
}
async function loadContracts(leg) {
  const list = await builderSymbols(leg.segment);
  let item = list.find((s) => s.symbol === leg.symbol);
  if (!item) { item = list.find((s) => PREFERRED.includes(s.symbol)) || list[0]; leg.symbol = item?.symbol || ""; leg.expiry = ""; leg.strike = null; }
  if (!item) { leg.contracts = null; leg.row = null; return; }
  if (!item.types.includes(leg.type)) leg.type = item.types[0];
  const q = new URLSearchParams({ segment: leg.segment, underlying: leg.symbol, type: leg.type, expiry: leg.expiry || "", broker: builder.broker });
  leg.contracts = await api(`/api/instruments/contracts?${q}`);
  leg.expiry = leg.contracts.expiry;
  const rows = leg.contracts.rows;
  if (["CE", "PE"].includes(leg.type)) {
    let row = rows.find((r) => r.strike === leg.strike);
    const spot = builder.quotes[leg.contracts.underlying_key]?.ltp;
    if (!row && spot) row = rows.reduce((a, b) => Math.abs(b.strike - spot) < Math.abs(a.strike - spot) ? b : a);
    leg.needsAtm = !row;          // no underlying price yet: pick the ATM strike once it streams in
    leg.row = row || rows[Math.floor(rows.length / 2)];
    leg.strike = leg.row?.strike ?? null;
  } else { leg.row = rows[0]; leg.strike = null; leg.needsAtm = false; }
}
const legPrice = (leg) => leg.priceManual ? leg.price : (leg.row ? builder.quotes[leg.row.key]?.ltp ?? leg.price : null);

/* ready-made strategies */
async function readyInstrument() {
  const r = builder.ready;
  const list = await builderSymbols(r.segment);
  const item = list.find((s) => s.symbol === r.symbol) || list.find((s) => PREFERRED.includes(s.symbol)) || list[0];
  if (!item) { r.expiries = []; return; }
  r.symbol = item.symbol;
  const kind = item.types.find((t) => t === "CE" || t === "PE");
  if (!kind) { r.expiries = []; r.underlyingKey = ""; return; }
  const chain = await api(`/api/instruments/contracts?${new URLSearchParams({ segment: r.segment, underlying: r.symbol, type: kind, expiry: r.expiry || "", broker: builder.broker })}`);
  r.expiries = chain.expiries; r.expiry = chain.expiry; r.underlyingKey = chain.underlying_key;
  r.futureKey = "";
  if (item.types.includes("FUT")) {
    try { const fut = await api(`/api/instruments/contracts?${new URLSearchParams({ segment: r.segment, underlying: r.symbol, type: "FUT", broker: builder.broker })}`); r.futureKey = fut.rows[0]?.key || ""; } catch { r.futureKey = ""; }
  }
}
async function applyTemplate(id) {
  const r = builder.ready;
  if (id !== r.template) { r.width = null; r.hedge = null; r.shift = 0; }
  r.template = id;
  const spot = builder.quotes[r.underlyingKey]?.ltp;
  if (!spot) { r.waiting = id; drawBuilder(); streamQuotes(); return; }      // built as soon as the underlying price arrives
  r.waiting = null;
  try {
    const built = await api("/api/readymade/build", { method: "POST", body: { template: id, segment: r.segment, underlying: r.symbol, expiry: r.expiry, spot, width: r.width, hedge: r.hedge, shift: r.shift, multiplier: builder.multiplier, broker: builder.broker } });
    Object.assign(r, { label: built.label, width: built.width, hedge: built.hedge, step: built.step, usesWidth: built.uses_width, usesHedge: built.uses_hedge, expiry: built.expiry });
    const legs = built.legs.map((l) => ({ ...newLeg({ segment: r.segment, symbol: r.symbol, type: l.type, expiry: built.expiry, strike: l.strike }), side: l.action, lots: l.lots, baseLots: l.lots / builder.multiplier }));
    for (const leg of legs) await loadContracts(leg);
    builder.legs = legs;
  } catch (error) { fail(error); }
  drawBuilder(); streamQuotes(); scheduleAnalyse(0);
}
function readyHtml() {
  const r = builder.ready, list = builder.templates?.strategies || [];
  const segments = SEGMENTS.filter(([s]) => OPTION_SEGMENTS.includes(s) && (builder.file?.segments || []).some((x) => x.id === s));
  const symbols = (builder.symbols[r.segment] || []).filter((s) => s.types.some((t) => t === "CE" || t === "PE"));
  const spot = builder.quotes[r.underlyingKey]?.ltp;
  return `<div class="ready"><div class="row ready-head"><h3>Ready-made</h3>
    <label class="field inline">Instrument<select id="ready-segment">${options(segments, r.segment)}</select></label>
    <label class="field inline"><span class="sr-only">Symbol</span><select id="ready-symbol" class="sym">${options(symbols.map((s) => [s.symbol, s.symbol]), r.symbol)}</select></label>
    <label class="field inline">Expiry<select id="ready-expiry">${options(r.expiries.map((e) => [e, e]), r.expiry)}</select></label>
    <span class="small">${esc(r.symbol)} <b class="ltp">${spot ? inr(spot, 2) : "–"}</b></span></div>
    <div class="row chips" role="tablist">${(builder.templates?.categories || []).map((c) => `<button type="button" role="tab" class="chip ${c === r.category ? "on" : ""}" aria-selected="${c === r.category}" data-category="${c}">${c}</button>`).join("")}</div>
    <div class="row strategies">${list.filter((s) => s.category === r.category).map((s) => `<button type="button" class="strategy ${s.id === r.template ? "on" : ""}" data-template="${s.id}">${esc(s.label)}</button>`).join("")}</div>
    ${r.waiting ? `<p class="small muted">Waiting for the ${esc(r.symbol)} price to place ${esc(list.find((s) => s.id === r.waiting)?.label || "")} at the money.</p>` : ""}</div>`;
}
function controlsHtml() {
  const r = builder.ready, on = !!r.template;
  const stepper = (label, key, value, enabled) => `<div class="stepper ${enabled ? "" : "off"}"><span>${label}</span><button type="button" data-step="${key}" data-dir="-1" ${enabled ? "" : "disabled"} aria-label="${label} down">${icon("minus")}</button><input data-step-input="${key}" type="number" value="${enabled ? esc(value) : ""}" placeholder="-" ${enabled ? "" : "disabled"} aria-label="${label}"><button type="button" data-step="${key}" data-dir="1" ${enabled ? "" : "disabled"} aria-label="${label} up">${icon("plus")}</button></div>`;
  return `<div class="row controls">${stepper("Shift", "shift", r.shift, on)}${stepper("Width", "width", r.width ?? 0, on && r.usesWidth)}${stepper("Hedge", "hedge", r.hedge ?? 0, on && r.usesHedge)}
    <label class="field inline">Multiplier<select id="multiplier">${options(Array.from({ length: 20 }, (_, i) => [i + 1, i + 1]), builder.multiplier)}</select></label>
    ${r.template ? `<span class="small muted">${esc(r.label)}${r.step ? `, strike step ${inr(r.step)}` : ""}</span>` : ""}</div>`;
}

/* leg table */
function legRow(leg, i) {
  const list = builder.symbols[leg.segment] || [], item = list.find((s) => s.symbol === leg.symbol), c = leg.contracts, q = leg.row ? builder.quotes[leg.row.key] || {} : {};
  const strikes = c && ["CE", "PE"].includes(leg.type) ? c.rows : [];
  const segments = SEGMENTS.filter(([s]) => (builder.file?.segments || []).some((x) => x.id === s));
  const lot = leg.row?.units_per_lot, shown = legPrice(leg);
  return `<tr data-leg="${i}"><th scope="row">L${i + 1}</th>
  <td><select aria-label="Leg ${i + 1} segment" data-l="segment">${options(segments, leg.segment)}</select></td>
  <td><select aria-label="Leg ${i + 1} symbol" data-l="symbol" class="sym">${options(list.map((s) => [s.symbol, s.symbol]), leg.symbol)}</select></td>
  <td><select aria-label="Leg ${i + 1} type" data-l="type">${options((item?.types || [leg.type]).map((t) => [t, t]), leg.type)}</select></td>
  <td>${c && c.expiries.length ? `<select aria-label="Leg ${i + 1} expiry" data-l="expiry">${options(c.expiries.map((e) => [e, e]), leg.expiry)}</select>` : `<span class="muted">–</span>`}</td>
  <td>${strikes.length ? `<select aria-label="Leg ${i + 1} strike" data-l="strike">${options(strikes.map((r) => [r.strike, inr(r.strike, r.strike % 1 ? 2 : 0)]), leg.strike)}</select>` : `<span class="muted">–</span>`}</td>
  <td class="num ask" data-q="ask">${price(q.ask)}</td><td class="num bid" data-q="bid">${price(q.bid)}</td>
  <td><select aria-label="Leg ${i + 1} side" data-l="side" class="side ${leg.side === "BUY" ? "buy" : "sell"}">${options([["BUY", "Buy"], ["SELL", "Sell"]], leg.side)}</select></td>
  <td class="num">${lot ? inr(lot, lot % 1 ? 2 : 0) : "–"}</td>
  <td><input aria-label="Leg ${i + 1} lots" data-l="lots" type="number" min="1" step="1" value="${esc(leg.lots)}" class="lots"></td>
  <td class="num">${lot ? inr(lot * (Number(leg.lots) || 0), 2).replace(/\.00$/, "") : "–"}</td>
  <td class="small token">${leg.row ? `<span class="${q.ltp ? "live" : "muted"}" title="${esc(`${leg.row.symbol} (${leg.row.key})`)}">● ${esc(leg.row.token)}</span>` : `<span class="muted">None</span>`}</td>
  <td class="num ltp" data-q="ltp">${price(q.ltp)}</td>
  <td><input aria-label="Leg ${i + 1} price for the analysis" data-l="price" type="number" step="0.05" min="0" class="price ${leg.priceManual ? "manual" : ""}" value="${shown === null || shown === undefined ? "" : esc(shown)}"></td>
  <td><button type="button" class="icon-only" data-remove-leg="${i}" aria-label="Remove leg ${i + 1}">${icon("trash-2")}</button></td></tr>`;
}

/* analysis */
function scheduleAnalyse() {
  // Live: every tick asks for a fresh analysis at once. While one is being worked out, newer ticks are folded into a
  // single re-run that starts the moment it finishes, so the panel always shows the latest prices without a backlog.
  if (builder.analysing) { builder.analyseAgain = true; return; }
  builder.analysing = true;
  builder.analyseAgain = false;
  runAnalyse().finally(() => {
    builder.analysing = false;
    builder.analysedAt = Date.now();
    if (builder.analyseAgain && $("#manual-box .leg-builder")) scheduleAnalyse();
  });
}
async function runAnalyse() {
  const legs = builder.legs, first = legs[0];
  if (!legs.length || legs.some((l) => !l.row)) { builder.analysis = null; builder.analysisError = "Every leg needs an instrument."; return paintAnalysis(); }
  if (legs.some((l) => l.type === "EQ")) { builder.analysis = null; builder.analysisError = "The analysis covers options and futures."; return paintAnalysis(); }
  const spot = builder.quotes[first.contracts?.underlying_key]?.ltp;
  const prices = legs.map(legPrice);
  if (!spot) { builder.analysisError = `Waiting for the ${first.symbol} price.`; return paintAnalysis(); }
  if (prices.some((p) => p === null || p === undefined || p === "")) { builder.analysisError = "Waiting for a price on every leg."; return paintAnalysis(); }
  const futureKey = builder.ready.symbol === first.symbol ? builder.ready.futureKey : "";
  const forward = futureKey ? builder.quotes[futureKey]?.ltp : null;
  try {
    builder.analysis = await api("/api/analyse", { method: "POST", body: { broker: builder.broker, spot, forward, legs: legs.map((l, i) => ({ key: l.row.key, action: l.side, lots: Number(l.lots), price: Number(prices[i]) })) } });
    builder.analysisError = "";
  } catch (error) { builder.analysisError = error.message; }
  paintAnalysis();
}
function summaryHtml(a) {
  const be = a.breakevens.length ? a.breakevens.map((b) => `${inr(away(b.price))} (${b.pct > 0 ? "+" : ""}${inr(b.pct, 1)}%)`).join(", ") : "None";
  const item = (label, value, cls = "") => `<div class="stat"><span>${label}</span><b class="${cls}">${value}</b></div>`;
  return `<div class="summary">
    <div class="headline"><div><span>Max profit</span><b class="pill gain">${a.max_profit === null ? "Unlimited" : signedMoney(a.max_profit) + pctText(a.max_profit_pct)}</b></div>
    <div><span>Max loss</span><b class="pill loss">${a.max_loss === null ? "Unlimited" : signedMoney(a.max_loss) + pctText(a.max_loss_pct)}</b></div>
    <div class="wide"><span>Breakeven at expiry</span><b>${be}</b></div></div>
    <div class="stats">${item("Risk / reward", a.risk_reward === null ? "NA" : inr(a.risk_reward, 2))}${item("POP", a.pop === null ? "–" : `${inr(a.pop, 0)}%`)}${item("Time value", money(a.time_value))}${item("Intrinsic value", money(a.intrinsic_value))}
    ${item("Standalone funds", money(a.funds))}${item("Standalone margin", money(a.margin))}${item("Margin on expiry day", money(a.margin_expiry_day))}
    ${item(`Premium ${a.premium_side}`, money(Math.abs(a.premium)))}${item(`Price ${a.premium_side}`, inr(Math.abs(a.price), 2))}${item("ATM IV", `${inr(a.iv, 2)}%`)}${item("Days to expiry", inr(a.days, 2))}</div>
    <p class="small muted">Profit and breakevens are on ${esc(a.expiry)}. Margin is an exchange-style estimate (SPAN + exposure) at today's prices; it rises as expiry nears and premiums shrink, and on expiry day by another 2% on sold index options. Funds add the premium received.</p></div>`;
}
function payoffChart(el, a) {
  const c = a.chart, W = 1000, H = 300, L = 70, R = 14, T = 16, B = 30;
  const xs = c.price, values = [...c.expiry, ...c.today], low = Math.min(0, ...values), high = Math.max(0, ...values), span = high - low || 1;
  const x = (p) => L + (p - xs[0]) * (W - L - R) / (xs.at(-1) - xs[0]), y = (v) => T + (high - v) * (H - T - B) / span;
  const path = (vals) => vals.map((v, i) => `${i ? "L" : "M"}${x(xs[i]).toFixed(1)} ${y(v).toFixed(1)}`).join("");
  const area = (vals) => `${path(vals)}L${x(xs.at(-1))} ${y(0)}L${x(xs[0])} ${y(0)}Z`;
  const marks = Object.entries(c.sd).map(([k, p]) => p > xs[0] && p < xs.at(-1) ? `<line x1="${x(p)}" x2="${x(p)}" y1="${T}" y2="${H - B}" stroke="var(--line)" stroke-dasharray="4 4"/><text x="${x(p)}" y="${T - 3}" font-size="12" text-anchor="middle" fill="var(--muted)">${Number(k) > 0 ? "+" : ""}${k}SD</text>` : "").join("");
  const ticks = [high, (high + low) / 2, low].map((t) => `<text x="${L - 8}" y="${y(t) + 4}" font-size="12" text-anchor="end" fill="var(--muted)">${inr(away(t))}</text>`).join("");
  const xticks = [0, 0.25, 0.5, 0.75, 1].map((f) => { const p = xs[0] + f * (xs.at(-1) - xs[0]); return `<text x="${x(p)}" y="${H - 8}" font-size="12" text-anchor="middle" fill="var(--muted)">${inr(p)}</text>`; }).join("");
  el.innerHTML = `<div class="chart payoff"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Payoff on expiry and today">
    <defs><clipPath id="above"><rect x="0" y="0" width="${W}" height="${y(0)}"/></clipPath><clipPath id="below"><rect x="0" y="${y(0)}" width="${W}" height="${H}"/></clipPath></defs>
    <path d="${area(c.expiry)}" fill="var(--gain)" opacity=".18" clip-path="url(#above)"/><path d="${area(c.expiry)}" fill="var(--loss)" opacity=".18" clip-path="url(#below)"/>
    ${marks}<line x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}" stroke="var(--muted)"/>${ticks}${xticks}
    <path d="${path(c.expiry)}" fill="none" stroke="var(--gain)" stroke-width="2" vector-effect="non-scaling-stroke"/>
    <path d="${path(c.today)}" fill="none" stroke="#3b82f6" stroke-width="2" vector-effect="non-scaling-stroke"/>
    <line x1="${x(a.spot)}" x2="${x(a.spot)}" y1="${T}" y2="${H - B}" stroke="var(--saffron)" stroke-width="1.5"/>
    <line class="cross" y1="${T}" y2="${H - B}" stroke="var(--ink)" stroke-width="1" visibility="hidden"/></svg><div class="tip"></div>
    <p class="small legend"><span class="key expiry"></span>On expiry <span class="key today"></span>Today <span class="key spot"></span>Current price ${inr(a.spot, 2)}</p></div>`;
  const box = $(".chart", el), svg = $("svg", el), cross = $(".cross", el), tip = $(".tip", el);
  box.addEventListener("pointermove", (event) => {
    const rect = svg.getBoundingClientRect(), at = (event.clientX - rect.left) * W / rect.width;
    const p = xs[0] + (at - L) * (xs.at(-1) - xs[0]) / (W - L - R);
    const i = xs.reduce((best, v, j) => Math.abs(v - p) < Math.abs(xs[best] - p) ? j : best, 0);
    cross.setAttribute("x1", x(xs[i])); cross.setAttribute("x2", x(xs[i])); cross.setAttribute("visibility", "visible");
    tip.style.display = "block"; tip.textContent = `${inr(xs[i], 2)}: expiry ${signedMoney(c.expiry[i])}, today ${signedMoney(c.today[i])}`;
    tip.style.left = `${Math.min(rect.width - 260, Math.max(0, x(xs[i]) * rect.width / W + 8))}px`;
  });
  box.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); tip.style.display = "none"; });
}
function paintAnalysis() {
  const host = $("#analysis");
  if (!host) return;
  const a = builder.analysis;
  if (!a) { host.innerHTML = `<p class="muted">${esc(builder.analysisError || "Add legs to see the analysis.")}</p>`; return; }
  host.innerHTML = `${builder.analysisError ? `<div class="notice warn">${esc(builder.analysisError)}</div>` : ""}<div class="analysis-grid">${summaryHtml(a)}<div id="payoff"></div></div>`;
  payoffChart($("#payoff"), a);
}

/* page */
function builderSummary() {
  let net = 0, missing = 0;
  for (const leg of builder.legs) {
    const q = leg.row ? builder.quotes[leg.row.key] || {} : {}, fill = leg.side === "BUY" ? q.ask : q.bid;
    if (!leg.row || !fill) { missing += 1; continue; }
    net += (leg.side === "BUY" ? -1 : 1) * fill * leg.row.units_per_lot * (Number(leg.lots) || 0);
  }
  if (!builder.legs.length) return "";
  if (missing === builder.legs.length) return "Execution prices: no bid or ask yet.";
  return `${missing ? "Some legs have no bid or ask yet. " : ""}Executing now fills buys at the ask and sells at the bid: <b class="${tone(net)}">${net >= 0 ? "credit" : "debit"} ₹${inr(Math.abs(net), 2)}</b>`;
}
function drawBuilder() {
  const box = $("#manual-box"), f = builder.file, x = builder.extra;
  if (!box) return;
  const label = f?.label || "Broker";
  const fileLine = f?.ready ? `${esc(label)} instrument file: ${inr(f.rows)} instruments, downloaded ${esc(String(f.downloaded_at).replace("T", " "))}.` : `The ${esc(label)} instrument file is not downloaded yet.`;
  box.innerHTML = `<section class="panel leg-builder"><div class="row between"><h2 style="margin:0">Strategy builder</h2><button id="legs-close">${icon("x")}Close</button></div>
  <p class="small muted">Paper trade only. Live prices stream from ${esc(label)} on every tick (<a href="#settings">change broker in Settings</a>). Nothing is sent to your broker.</p>
  <div class="row" style="margin:8px 0 12px"><span class="small">${fileLine}</span><button id="file-refresh">${icon("refresh-cw")}${f?.ready ? "Refresh instrument file" : "Download instrument file"}</button>${f?.ready ? `<span class="small muted" id="feed-state">${esc(builder.feed)}</span>` : ""}</div>
  ${builder.quoteError ? `<div class="notice warn">${esc(builder.quoteError)}</div>` : ""}
  ${f?.ready ? `${readyHtml()}
  <div class="row between" style="margin-top:14px"><fieldset class="row leg-count"><legend>Number of legs:</legend>${Array.from({ length: MAX_LEGS }, (_, i) => `<label class="check"><input type="radio" name="leg-count" value="${i + 1}" ${builder.legs.length === i + 1 ? "checked" : ""}>${i + 1}</label>`).join("")}</fieldset>
  <button type="button" id="reset-prices">${icon("refresh-cw")}Reset prices</button></div>
  <div class="table-wrap"><table class="leg-table"><thead><tr><th>Leg</th><th>Segment</th><th>Symbol</th><th>Type</th><th>Expiry</th><th>Strike</th><th class="num ask">Ask</th><th class="num bid">Bid</th><th>Side</th><th class="num">Lot</th><th>Lots</th><th class="num">Qty</th><th>Token</th><th class="num ltp">LTP</th><th>Price</th><th><span class="sr-only">Remove</span></th></tr></thead>
  <tbody>${builder.legs.map(legRow).join("")}</tbody></table></div>
  ${controlsHtml()}
  <p id="legs-summary" class="small" style="margin:10px 0">${builderSummary()}</p>
  <div id="analysis"></div>
  <h3 style="margin-top:18px">Execute</h3>
  <div class="grid">${[["Name (optional)", "name", "text"], ["Stop loss (₹ loss)", "stop_loss", "number"], ["Target (₹ profit)", "target", "number"], ["Exit time (optional)", "exit_time", "time"], ["Capital (₹, for margin use)", "capital", "number"]].map(([text, key, type]) => `<label class="field">${text}<input data-x="${key}" type="${type}" value="${esc(x[key])}" ${type === "number" ? 'step="any" min="0"' : ""}></label>`).join("")}</div>
  <div class="row" style="margin-top:12px"><button id="legs-execute" class="primary">${icon("play")}Execute paper trade</button></div><div id="legs-message" style="margin-top:10px"></div>` : ""}</section>`;
  bindBuilder(box);
  paintAnalysis();
  if (f?.ready) saveBuilder();
}
function bindBuilder(box) {
  const f = builder.file, r = builder.ready;
  $("#legs-close").addEventListener("click", () => { box.innerHTML = ""; closeQuoteStream(); location.hash = "#forward"; });
  $("#file-refresh").addEventListener("click", async (e) => {
    const button = e.currentTarget; button.disabled = true; button.textContent = "Downloading";
    try {
      const result = await api(`/api/instruments/refresh?${brokerQuery()}`, { method: "POST" });
      builder.file = result; builder.symbols = {};
      for (const leg of builder.legs) { leg.contracts = null; leg.row = null; }
      await startBuilder();
      toast(`Instrument file updated${result.removed_files ? ". The previous file was deleted" : ""}`);
    } catch (error) { fail(error); drawBuilder(); }
  });
  if (!f?.ready) return;
  $("#ready-segment").addEventListener("change", async (e) => { r.segment = e.target.value; r.symbol = ""; r.expiry = ""; r.template = null; await readyInstrument().catch(fail); drawBuilder(); streamQuotes(); });
  $("#ready-symbol").addEventListener("change", async (e) => { r.symbol = e.target.value; r.expiry = ""; await readyInstrument().catch(fail); if (r.template) await applyTemplate(r.template); else { drawBuilder(); streamQuotes(); } });
  $("#ready-expiry").addEventListener("change", async (e) => { r.expiry = e.target.value; if (r.template) await applyTemplate(r.template); else drawBuilder(); });
  $$("[data-category]", box).forEach((el) => el.addEventListener("click", () => { r.category = el.dataset.category; drawBuilder(); }));
  $$("[data-template]", box).forEach((el) => el.addEventListener("click", () => applyTemplate(el.dataset.template)));
  $$("[data-step]", box).forEach((el) => el.addEventListener("click", () => {
    // width is split evenly either side of ATM, so it moves two strikes at a time to keep both sides on listed strikes
    const key = el.dataset.step, dir = Number(el.dataset.dir), step = (r.step || 1) * (key === "width" ? 2 : 1);
    if (key === "shift") r.shift += dir;
    else r[key] = Math.max(0, (Number(r[key]) || 0) + dir * step);
    applyTemplate(r.template);
  }));
  $$("[data-step-input]", box).forEach((el) => el.addEventListener("change", () => {
    const key = el.dataset.stepInput, value = Number(el.value);
    if (!Number.isFinite(value)) return drawBuilder();
    r[key] = key === "shift" ? Math.round(value) : Math.max(0, value);
    applyTemplate(r.template);
  }));
  $("#multiplier").addEventListener("change", (e) => {
    builder.multiplier = Number(e.target.value);
    for (const leg of builder.legs) leg.lots = Math.max(1, Math.round((leg.baseLots || 1) * builder.multiplier));
    drawBuilder(); scheduleAnalyse(0);
  });
  $("#reset-prices").addEventListener("click", () => { for (const leg of builder.legs) { leg.priceManual = false; leg.price = null; } drawBuilder(); scheduleAnalyse(0); });
  $$("[name=leg-count]", box).forEach((el) => el.addEventListener("change", async () => {
    const n = Number(el.value);
    while (builder.legs.length < n) { const leg = newLeg(builder.legs.at(-1)); builder.legs.push(leg); await loadContracts(leg).catch(fail); }
    builder.legs.length = n; drawBuilder(); streamQuotes(); scheduleAnalyse();
  }));
  $$("[data-remove-leg]", box).forEach((el) => el.addEventListener("click", async () => {
    builder.legs.splice(Number(el.dataset.removeLeg), 1);
    if (!builder.legs.length) { const leg = newLeg(); builder.legs.push(leg); await loadContracts(leg).catch(fail); }
    drawBuilder(); streamQuotes(); scheduleAnalyse();
  }));
  $$("[data-l]", box).forEach((el) => el.addEventListener("change", async () => {
    const leg = builder.legs[Number(el.closest("tr").dataset.leg)], key = el.dataset.l;
    if (key === "price") { const v = el.value === "" ? null : Number(el.value); leg.price = v; leg.priceManual = v !== null; el.classList.toggle("manual", leg.priceManual); scheduleAnalyse(0); return; }
    if (key === "lots") { const lots = Math.max(1, Math.round(Number(el.value) || 1)); leg.baseLots = Math.max(1, Math.round(lots / builder.multiplier)); leg.lots = lots; drawBuilder(); scheduleAnalyse(0); return; }
    if (key === "side") { leg.side = el.value; drawBuilder(); scheduleAnalyse(0); return; }
    leg.priceManual = false; leg.price = null;
    if (key === "strike") { leg.strike = Number(el.value); leg.row = leg.contracts.rows.find((row) => row.strike === leg.strike); leg.needsAtm = false; drawBuilder(); streamQuotes(); scheduleAnalyse(); return; }
    if (key === "segment") {
      leg.segment = el.value; leg.symbol = ""; leg.expiry = ""; leg.strike = null; leg.contracts = null; leg.row = null;
      el.disabled = true;
      await builderSymbols(leg.segment).catch(fail);
    }
    if (key === "symbol") { leg.symbol = el.value; leg.expiry = ""; leg.strike = null; }
    if (key === "type") { leg.type = el.value; }
    if (key === "expiry") { leg.expiry = el.value; }
    try { await loadContracts(leg); } catch (error) { fail(error); }
    drawBuilder(); streamQuotes(); scheduleAnalyse();
    if (key === "segment") $(`tr[data-leg="${builder.legs.indexOf(leg)}"] [data-l="symbol"]`)?.focus();
  }));
  $$("[data-x]", box).forEach((el) => el.addEventListener("input", () => { builder.extra[el.dataset.x] = el.value; saveBuilder(); }));
  $("#legs-execute").addEventListener("click", async () => {
    const message = $("#legs-message"), x = builder.extra; message.innerHTML = "";
    if (builder.legs.some((l) => !l.row)) { message.innerHTML = `<div class="notice stop">Every leg needs an instrument.</div>`; return; }
    const optional = (v) => v === "" || v === null ? null : Number(v);
    const body = { broker: builder.broker, legs: builder.legs.map((l) => ({ key: l.row.key, action: l.side, lots: Number(l.lots) })), name: x.name || (builder.ready.template ? `${builder.ready.label} ${builder.legs[0].symbol}` : null), stop_loss: optional(x.stop_loss), target: optional(x.target), exit_time: x.exit_time || null, capital: optional(x.capital) };
    try { const result = await api("/api/forward/legs", { method: "POST", body }); closeQuoteStream(); location.hash = `#forward/${result.id}`; }
    catch (error) { message.innerHTML = `<div class="notice stop" role="alert"><strong>Trade not executed</strong>${esc(error.message)}</div>`; }
  });
}
function paintQuotes() {
  $$("#manual-box tr[data-leg]").forEach((tr) => {
    const leg = builder.legs[Number(tr.dataset.leg)], q = leg?.row ? builder.quotes[leg.row.key] || {} : {};
    for (const k of ["ask", "bid", "ltp"]) { const cell = $(`[data-q="${k}"]`, tr); if (cell) cell.textContent = price(q[k]); }
    const dot = $("span[title]", tr); if (dot) dot.className = q.ltp ? "live" : "muted";
    const input = $('[data-l="price"]', tr);
    if (input && leg && !leg.priceManual && document.activeElement !== input && q.ltp !== undefined && q.ltp !== null) input.value = q.ltp;
  });
  const summary = $("#legs-summary"); if (summary) summary.innerHTML = builderSummary();
  const state = $("#feed-state"); if (state) state.textContent = builder.feed;
  const spot = builder.quotes[builder.ready.underlyingKey]?.ltp, head = $(".ready-head .ltp"); if (head && spot) head.textContent = inr(spot, 2);
}
function closeQuoteStream() {
  builder.analyseAgain = false;
  if (builder.socket) { builder.socket.onclose = null; builder.socket.close(); builder.socket = null; }
}
/* Bid, ask and LTP stream over a websocket: the server pushes every tick of the chosen legs as it arrives. */
function streamQuotes() {
  const keys = [...new Set([...builder.legs.flatMap((l) => [l.row?.key, l.contracts?.underlying_key]), builder.ready.underlyingKey, builder.ready.futureKey].filter(Boolean))];
  const message = JSON.stringify({ broker: builder.broker, keys });
  if (builder.socket && builder.socket.readyState === 1) { builder.socket.send(message); return; }
  if (builder.socket && builder.socket.readyState === 0) { builder.socket.pending = message; return; }
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/quotes/live`);
  builder.socket = socket; socket.pending = message;
  socket.onopen = () => socket.send(socket.pending);
  socket.onmessage = async (event) => {
    if (!$("#manual-box .leg-builder")) { closeQuoteStream(); return; }
    const d = JSON.parse(event.data);
    if (d.error) { if (builder.quoteError !== d.error) { builder.quoteError = `Live prices unavailable: ${d.error}`; drawBuilder(); } return; }
    if (builder.quoteError) { builder.quoteError = ""; drawBuilder(); }
    builder.quotes = { ...builder.quotes, ...d.quotes };
    builder.feed = d.feed === "connected" ? "Live feed connected" : d.feed ? `Live feed ${d.feed}` : "";
    if (builder.ready.waiting && builder.quotes[builder.ready.underlyingKey]?.ltp) { await applyTemplate(builder.ready.waiting); return; }
    if (builder.legs.some((l) => l.needsAtm && builder.quotes[l.contracts?.underlying_key]?.ltp)) await pickAtm();
    else paintQuotes();
    scheduleAnalyse();
  };
  socket.onclose = () => { if (builder.socket === socket) { builder.socket = null; if ($("#manual-box .leg-builder")) setTimeout(() => $("#manual-box .leg-builder") && streamQuotes(), 3000); } };
}
async function startBuilder() {
  builder.file = await api(`/api/instruments?${brokerQuery()}`);
  if (builder.file.ready) {
    builder.templates ??= await api("/api/readymade");
    await readyInstrument().catch(fail);
    if (!builder.legs.length) builder.legs = [newLeg()];
    for (const leg of builder.legs) await loadContracts(leg).catch(fail);
  }
  drawBuilder();
  if (builder.file.ready) { streamQuotes(); scheduleAnalyse(0); }
}
async function pickAtm() {
  const waiting = builder.legs.filter((l) => l.needsAtm && builder.quotes[l.contracts?.underlying_key]?.ltp);
  for (const leg of waiting) { leg.strike = null; await loadContracts(leg).catch(() => {}); }
  drawBuilder(); streamQuotes();
}
const BUILDER_KEY = "qt.strategy-builder";
function saveBuilder() {
  const r = builder.ready;
  const saved = {
    broker: builder.broker, multiplier: builder.multiplier, extra: builder.extra,
    ready: { segment: r.segment, symbol: r.symbol, expiry: r.expiry, category: r.category, template: r.template, label: r.label, width: r.width, hedge: r.hedge, shift: r.shift, step: r.step, usesWidth: r.usesWidth, usesHedge: r.usesHedge },
    legs: builder.legs.map((l) => ({ segment: l.segment, symbol: l.symbol, type: l.type, expiry: l.expiry, strike: l.strike, side: l.side, lots: l.lots, baseLots: l.baseLots, price: l.price, priceManual: l.priceManual })),
  };
  try { localStorage.setItem(BUILDER_KEY, JSON.stringify(saved)); } catch { /* storage blocked: the builder still works, it just is not restored */ }
}
function restoreBuilder(broker) {
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(BUILDER_KEY) || "null"); } catch { saved = null; }
  if (!saved || saved.broker !== broker || !Array.isArray(saved.legs) || !saved.legs.length) return false;
  builder.multiplier = Number(saved.multiplier) || 1;
  builder.extra = { ...builder.extra, ...(saved.extra || {}) };
  Object.assign(builder.ready, saved.ready || {}, { waiting: null });
  builder.legs = saved.legs.slice(0, MAX_LEGS).map((l) => ({ ...newLeg(l), side: l.side === "SELL" ? "SELL" : "BUY", lots: Math.max(1, Number(l.lots) || 1), baseLots: Number(l.baseLots) || 1, price: l.price ?? null, priceManual: !!l.priceManual }));
  return true;
}
async function legBuilder(selected) {
  if (builder.broker !== selected) { builder.legs = []; builder.symbols = {}; builder.quotes = {}; closeQuoteStream(); }
  builder.broker = selected; builder.quoteError = "";
  if (!builder.legs.length) restoreBuilder(selected);
  await startBuilder();
  $("#manual-box").scrollIntoView({ behavior: "smooth", block: "start" });
}

/* Settings */
async function showSettings() {
  const [s, net] = await Promise.all([api("/api/settings"), api("/api/network")]), r = s.cost_rates;
  page.innerHTML = `<h1>Settings</h1><p class="lede">Saved on this computer. Broker details are encrypted.</p>
  <section class="panel"><h2>Broker</h2><div id="broker"></div></section>
  <section class="panel"><h2>Costs on traded value</h2><div class="table-wrap"><table class="legs-table" style="max-width:560px"><thead><tr><th>Segment</th><th>Buy %</th><th>Sell %</th></tr></thead><tbody>${[["equity_delivery", "Equity delivery"], ["futures", "Futures"], ["options", "Options"]].map(([k, t]) => `<tr><td>${t}</td><td><input aria-label="${t} buy" data-set="${k}.buy" type="number" step="any" min="0" value="${r[k].buy}"></td><td><input aria-label="${t} sell" data-set="${k}.sell" type="number" step="any" min="0" value="${r[k].sell}"></td></tr>`).join("")}</tbody></table></div>
  <div class="row" style="margin-top:12px"><button class="primary" id="save-costs">${icon("save")}Save costs</button><button id="reset-costs">${icon("rotate-ccw")}Restore default costs</button></div></section>
  <section class="panel"><h2>Network access</h2><p>Open this address on any device connected to the same network.</p><p><code>${esc(net.url)}</code></p>${net.access_key ? `<p>Access key for other devices: <code>${esc(net.access_key)}</code></p>` : ""}</section>`;
  brokerBlock($("#broker"));
  const collect = () => { const out = clone(r); $$("[data-set]").forEach((el) => { const [k, side] = el.dataset.set.split("."); out[k][side] = Number(el.value); }); return out; };
  $("#save-costs").addEventListener("click", () => api("/api/settings", { method: "PUT", body: { cost_rates: collect() } }).then(() => toast("Costs saved")).catch(fail));
  $("#reset-costs").addEventListener("click", () => api("/api/settings", { method: "PUT", body: { cost_rates: s.default_cost_rates } }).then(() => { toast("Default costs restored"); showSettings(); }).catch(fail));
}

/* Routing */
const NAV_ICONS = { data: "database", backtest: "play", results: "chart-line", code: "code", forward: "activity", settings: "settings" };
const ROUTES = [["data", "Data", showData], ["backtest", "Backtest", showBacktest], ["results", "Results", showResultsList], ["code", "Code strategies", showCode], ["forward", "Forward test", showForward], ["settings", "Settings", showSettings]];
$("#nav").innerHTML = ROUTES.map(([id, label]) => `<a href="#${id}" data-route="${id}">${icon(NAV_ICONS[id])}<span>${label}</span></a>`).join("");
async function route() {
  clearInterval(timer);
  if (liveSocket && !location.hash.startsWith(`#forward/${liveSocket.sessionId}`)) { liveSocket.close(); liveSocket = null; }
  closeQuoteStream();
  const [name = "backtest", id] = location.hash.slice(1).split("/");
  const known = ROUTES.find((r) => r[0] === name) || ROUTES[1];
  $$("#nav a").forEach((a) => a.dataset.route === known[0] ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  try {
    if (name === "results" && id) await showResult(id);
    else if (name === "forward" && id === "builder") { const broker = await showForward(); if (broker) await legBuilder(broker); }
    else if (name === "forward" && id) await showSession(id);
    else await known[2]();
    page.focus({ preventScroll: true });
  } catch (error) { page.innerHTML = `<div class="notice stop" role="alert"><strong>This page could not load</strong>${esc(error.message)}</div>`; }
}
window.addEventListener("hashchange", route);
route();
