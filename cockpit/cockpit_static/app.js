"use strict";
// Pi-Cockpit front end: plain JavaScript, no build step. Every value from the
// server is put into the page as text (textContent), never as HTML.

const view = document.getElementById("view");
let timer = null;      // refresh / polling timer of the current view
let viewToken = 0;     // increases on every navigation; stale responses are dropped

// ---------------------------------------------------------------- helpers

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

async function api(path, options) {
  let response;
  try {
    response = await fetch(path, options);
  } catch (err) {
    throw new ApiError("The Pi does not answer (check the network/Tailscale).", 0);
  }
  let data = null;
  try { data = await response.json(); } catch (err) { /* not JSON */ }
  if (!response.ok) {
    throw new ApiError((data && data.error) || `Error ${response.status}`, response.status);
  }
  return data;
}

const LOCALE = "en-GB";
const nf = new Intl.NumberFormat(LOCALE, { maximumFractionDigits: 6 });
function fmtNumber(value) {
  if (value === null || value === undefined || value === "") return "";
  const n = Number(value);
  if (!Number.isFinite(n) || Math.abs(n) >= 1e15) return String(value);
  return nf.format(n);
}
function fmtBytes(bytes) {
  if (bytes === null || bytes === undefined) return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = bytes, i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toLocaleString(LOCALE, { maximumFractionDigits: i ? 1 : 0 })} ${units[i]}`;
}
function fmtTime(iso, withDate = true) {
  if (!iso) return "–";
  const d = new Date(iso);
  const opts = { hour: "2-digit", minute: "2-digit", timeZone: "Europe/Berlin" };
  if (withDate) Object.assign(opts, { day: "2-digit", month: "2-digit" });
  return d.toLocaleString(LOCALE, opts);
}
function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined) return "–";
  seconds = Math.round(seconds);
  const d = Math.floor(seconds / 86400), h = Math.floor(seconds % 86400 / 3600),
        m = Math.floor(seconds % 3600 / 60), s = seconds % 60;
  if (d) return `${d} d ${h} h`;
  if (h) return `${h} h ${m} min`;
  if (m) return `${m} min ${s} s`;
  return `${s} s`;
}
function fmtDate(iso) {
  if (!iso) return "–";
  return iso.slice(0, 10);
}
function badge(text, level) { return el("span", { class: `badge ${level || "info"}` }, text); }

function errorBox(err) {
  return el("div", { class: "error-box" }, err.message || String(err));
}

function setNav(name) {
  for (const a of document.querySelectorAll("[data-nav]")) {
    a.classList.toggle("active", a.dataset.nav === name);
  }
}

function render(...nodes) { view.replaceChildren(...nodes); }

// ---------------------------------------------------------------- routing

function parseHash() {
  const raw = location.hash.replace(/^#/, "") || "/";
  const [path, query] = raw.split("?");
  const parts = path.split("/").filter(Boolean).map(decodeURIComponent);
  return { parts, params: new URLSearchParams(query || "") };
}

function route() {
  clearTimeout(timer);
  timer = null;
  const token = ++viewToken;
  const { parts, params } = parseHash();
  const [first, second] = parts;
  if (!first) return showStatus(token);
  if (first === "jobs") return showJobs(token);
  if (first === "run" && second) return showRun(token, second);
  if (first === "db" && second) return showTable(token, second, params);
  if (first === "db") return showTables(token);
  if (first === "ticker" && second) return showTicker(token, second);
  if (first === "ticker") return showTickerSearch(token);
  location.hash = "#/";
}

window.addEventListener("hashchange", route);
document.getElementById("reload").addEventListener("click", route);

function current(token) { return token === viewToken; }

// ---------------------------------------------------------------- status

async function showStatus(token) {
  setNav("status");
  if (!view.firstChild || !view.dataset.status) render(el("p", { class: "muted" }, "Loading status …"));
  let data;
  try {
    data = await api("/api/status");
  } catch (err) {
    if (current(token)) render(el("h1", {}, "Status"), errorBox(err));
    data = null;
  }
  if (!current(token)) return;
  if (data) {
    view.dataset.status = "1";
    render(...statusView(data));
  }
  timer = setTimeout(() => { if (current(token)) showStatus(token); }, 30000);
}

function statusView(data) {
  const sys = data.system;
  const disk = sys.disk;
  const tiles = el("div", { class: "grid" },
    el("div", { class: `card ${sys.temperature_level}` },
      el("h3", {}, "CPU temperature"),
      el("div", { class: "big" }, sys.temperature === null ? "–" : `${sys.temperature.toFixed(1)} °C`)),
    el("div", { class: `card ${sys.disk_level}` },
      el("h3", {}, "Disk space"),
      el("div", { class: "big" }, disk ? `${fmtBytes(disk.free)} free` : "–"),
      disk && el("p", { class: "muted" },
        `${Math.round(disk.fraction * 100)} % of ${fmtBytes(disk.total)} used`)),
    el("div", { class: "card info" },
      el("h3", {}, "Database"),
      el("div", { class: "big" }, fmtBytes(data.db_size)),
      el("p", { class: "muted" }, "Data and indexes")),
    el("div", { class: "card info" },
      el("h3", {}, "Uptime"),
      el("div", { class: "big" }, fmtDuration(sys.uptime_s)),
      sys.load && el("p", { class: "muted" }, `Load ${sys.load.map(fmtNumber).join(" · ")}`)),
    backupCard(data.backup));

  const out = [el("h1", {}, "Status"), tiles];
  if (data.db_error) out.push(el("div", { class: "error-box" }, data.db_error));
  if (data.jobs) {
    out.push(el("h2", {}, "Jobs"), el("div", { class: "grid" }, data.jobs.map(jobCard)));
    out.push(el("h2", {}, "Runs of the last 48 hours"), runsTable(data.runs));
  }
  out.push(el("p", { class: "muted" }, `As of ${fmtTime(sys.time)} · refreshes every 30 s`));
  return out;
}

function backupCard(b) {
  return el("div", { class: `card ${b.level}` },
    el("h3", {}, "Latest backup", b.running ? badge("running", "info") : null),
    el("div", { class: "big" }, b.date ? fmtDate(b.date) : "none"),
    b.size !== null && el("p", { class: "muted" }, `${fmtBytes(b.size)} · ${b.file}`),
    b.hint && el("p", { class: "hint" }, b.hint),
    el("p", {}, el("a", { href: "#/jobs" }, "Start a backup …")));
}

function jobCard(card) {
  const last = card.latest;
  return el("div", { class: `card ${card.level}` },
    el("h3", {}, card.label,
       card.running ? badge("running", "info") : last ? badge(last.status_text, last.level) : badge("never run", "info")),
    last ? [
      el("p", {}, `${fmtTime(last.start)} · ${last.rows_written === null ? "–" : fmtNumber(last.rows_written)} rows`
        + (last.pages ? ` · pages ${last.pages}` : "")),
      el("p", { class: "muted" }, `Day ${fmtDate(last.collection_date)} · duration ${fmtDuration(last.duration_s)}`),
      last.remark && el("p", { class: "muted" }, last.remark),
    ] : el("p", { class: "muted" }, "No run in collector_run yet."),
    card.hint && el("p", { class: "hint" }, card.hint));
}

function runsTable(runs) {
  if (!runs.length) return el("p", { class: "muted" }, "No runs in the last 48 hours.");
  const rows = runs.map((r) => el("tr", { class: r.level === "error" || r.level === "warn" ? r.level : null },
    el("td", {}, fmtTime(r.start)), el("td", {}, r.job), el("td", {}, fmtDate(r.collection_date)),
    el("td", {}, badge(r.status_text, r.level)), el("td", { class: "num" }, fmtNumber(r.rows_written)),
    el("td", { class: "num" }, fmtDuration(r.duration_s)), el("td", { class: "wrap" }, r.remark || "")));
  return el("div", { class: "tablewrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ["Start", "Job", "Day", "Status", "Rows", "Duration", "Remark"].map((h) => el("th", {}, h)))),
    el("tbody", {}, rows)));
}

// ---------------------------------------------------------------- jobs

async function showJobs(token) {
  setNav("jobs");
  delete view.dataset.status;
  let data;
  try {
    data = await api("/api/jobs");
  } catch (err) {
    if (current(token)) render(el("h1", {}, "Jobs"), errorBox(err));
    return;
  }
  if (!current(token)) return;
  const cards = data.jobs.map((job) => {
    const running = job.pids.length > 0;
    return el("div", { class: `card ${running ? "info" : "ok"}` },
      el("h3", {}, job.label, running ? badge("running", "info") : null),
      el("p", {}, job.description),
      el("p", { class: "muted mono" }, job.script),
      el("div", { class: "row" },
        el("span", { class: "muted" }, `Cron: ${job.schedule}`),
        el("button", { class: "primary", disabled: running, onclick: () => confirmStart(job) },
           running ? `running (PID ${job.pids.join(", ")})` : "Start")));
  });
  const runs = data.runs.map((r) => el("tr", {},
    el("td", {}, fmtTime(r.start)), el("td", {}, el("a", { href: `#/run/${encodeURIComponent(r.id)}` }, r.label)),
    el("td", {}, runBadge(r))));
  render(
    el("h1", {}, "Jobs"),
    el("p", { class: "muted" }, "Starts a script exactly like its cronjob. A job that is already running (also one started by cron) is not started a second time."),
    el("div", { class: "grid jobs" }, cards),
    el("h2", {}, "Runs started here"),
    runs.length ? el("div", { class: "tablewrap" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Start"), el("th", {}, "Job"), el("th", {}, "Result"))),
      el("tbody", {}, runs))) : el("p", { class: "muted" }, "None yet."));
  timer = setTimeout(() => { if (current(token)) showJobs(token); }, 10000);
}

function runBadge(r) {
  if (r.state === "running") return badge("running", "info");
  if (r.state === "unknown") return badge("ended, exit code unknown", "warn");
  return r.exitcode === 0 ? badge("exit code 0", "ok") : badge(`exit code ${r.exitcode}`, "error");
}

function confirmStart(job) {
  const dialog = document.getElementById("confirm");
  document.getElementById("confirm-title").textContent = `Start ${job.label}?`;
  document.getElementById("confirm-text").textContent =
    `${job.script} now runs on the Pi, as cron runs it at ${job.schedule.replace("daily ", "")}.`;
  dialog.returnValue = "";
  dialog.onclose = async () => {
    if (dialog.returnValue !== "ok") return;
    try {
      const run = await api(`/api/jobs/${encodeURIComponent(job.id)}/start`,
                            { method: "POST", headers: { "X-Cockpit": "1" } });
      location.hash = `#/run/${encodeURIComponent(run.id)}`;
    } catch (err) {
      alert(err.message);
      route();
    }
  };
  dialog.showModal();
  document.getElementById("confirm-ok").focus();
}

async function showRun(token, runId) {
  setNav("jobs");
  const state = el("span", {}, badge("loading …", "info"));
  const title = el("h1", {}, "Run");
  const meta = el("p", { class: "muted" });
  const output = el("pre", { class: "output" });
  render(el("p", {}, el("a", { href: "#/jobs" }, "← Jobs")), title, el("div", { class: "toolbar" }, state, meta), output);
  let offset = 0;
  const poll = async () => {
    let data;
    try {
      data = await api(`/api/runs/${encodeURIComponent(runId)}?offset=${offset}`);
    } catch (err) {
      if (current(token)) { state.replaceChildren(badge(err.message, "error")); }
      if (current(token) && err.status !== 404) timer = setTimeout(poll, 3000);
      return;
    }
    if (!current(token)) return;
    title.textContent = data.label;
    meta.textContent = `started ${fmtTime(data.start)}` + (data.end ? ` · ended ${fmtTime(data.end)}` : "");
    const atBottom = output.scrollTop + output.clientHeight >= output.scrollHeight - 30;
    if (data.output) output.append(document.createTextNode(data.output));
    if (atBottom) output.scrollTop = output.scrollHeight;
    offset = data.offset;
    state.replaceChildren(runBadge(data));
    if (data.more) timer = setTimeout(poll, 50);
    else if (data.state === "running") timer = setTimeout(poll, 1000);
    else if (!output.textContent) output.textContent = "(no output)";
  };
  poll();
}

// ---------------------------------------------------------------- database

async function showTables(token) {
  setNav("db");
  render(el("h1", {}, "Database"), el("p", { class: "muted" }, "Counting rows …"));
  let data;
  try {
    data = await api("/api/tables");
  } catch (err) {
    if (current(token)) render(el("h1", {}, "Database"), errorBox(err));
    return;
  }
  if (!current(token)) return;
  const rows = data.tables.map((t) => el("tr", {},
    el("td", {}, el("a", { href: `#/db/${encodeURIComponent(t.name)}` }, t.name)),
    el("td", { class: "num" }, fmtNumber(t.rows)), el("td", { class: "num" }, t.columns)));
  render(el("h1", {}, "Database"),
    el("p", { class: "muted" }, "Read only: view tables, filter them, export them as CSV."),
    el("div", { class: "tablewrap" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Table"), el("th", {}, "Rows"), el("th", {}, "Columns"))),
      el("tbody", {}, rows))));
}

function tableHash(name, params) {
  const query = params.toString();
  return `#/db/${encodeURIComponent(name)}${query ? "?" + query : ""}`;
}

async function showTable(token, name, params) {
  setNav("db");
  const loading = el("p", { class: "muted" }, "Loading …");
  if (!view.dataset.table || view.dataset.table !== name) render(el("h1", {}, name), loading);
  let data;
  try {
    data = await api(`/api/tables/${encodeURIComponent(name)}?${params.toString()}`);
  } catch (err) {
    if (!current(token)) return;
    const back = new URLSearchParams();
    render(el("p", {}, el("a", { href: "#/db" }, "← Tables")), el("h1", {}, name), errorBox(err),
      el("p", {}, el("a", { href: tableHash(name, back) }, "Reset filters")));
    delete view.dataset.table;
    return;
  }
  if (!current(token)) return;
  view.dataset.table = name;

  const inputs = {};
  const apply = () => {
    const next = new URLSearchParams();
    for (const [col, input] of Object.entries(inputs)) {
      if (input.value.trim()) next.set(`f.${col}`, input.value.trim());
    }
    if (params.get("sort")) { next.set("sort", params.get("sort")); next.set("dir", params.get("dir") || "asc"); }
    if (params.get("size")) next.set("size", params.get("size"));
    location.hash = tableHash(name, next);
  };
  const sortBy = (col) => {
    const next = new URLSearchParams(params);
    const dir = data.sort === col && data.dir === "asc" ? "desc" : "asc";
    next.set("sort", col); next.set("dir", dir); next.delete("page");
    location.hash = tableHash(name, next);
  };
  const header = el("tr", {}, data.columns.map((c) => el("th", { title: `${c.type}${c.pk ? " · primary key" : ""}` },
    el("button", { onclick: () => sortBy(c.name) }, c.name + (data.sort === c.name ? (data.dir === "asc" ? " ▲" : " ▼") : "")))));
  const filters = el("tr", { class: "filters" }, data.columns.map((c) => {
    const input = el("input", { type: "search", placeholder: c.kind === "text" ? "contains …" : "=, >, a..b",
      value: params.get(`f.${c.name}`) || "", "aria-label": `Filter ${c.name}`,
      onkeydown: (e) => { if (e.key === "Enter") apply(); } });
    inputs[c.name] = input;
    return el("th", {}, input);
  }));
  const kinds = data.columns.map((c) => c.kind);
  const body = data.rows.map((row) => el("tr", {}, row.map((v, i) => cell(v, kinds[i]))));

  const pages = Math.max(1, Math.ceil(data.total / data.size));
  const goPage = (p) => { const next = new URLSearchParams(params); next.set("page", p); location.hash = tableHash(name, next); };
  const csvParams = new URLSearchParams(params); csvParams.delete("page"); csvParams.delete("size");
  const sizeSelect = el("select", { "aria-label": "Rows per page", onchange: (e) => {
      const next = new URLSearchParams(params); next.set("size", e.target.value); next.delete("page");
      location.hash = tableHash(name, next); } },
    [25, 50, 100, 250, 500].map((n) => el("option", { value: n, selected: n === data.size }, `${n} per page`)));

  render(
    el("p", {}, el("a", { href: "#/db" }, "← Tables")),
    el("h1", {}, name),
    el("div", { class: "toolbar" },
      el("button", { class: "primary", onclick: apply }, "Filter"),
      el("button", { onclick: () => { location.hash = tableHash(name, new URLSearchParams()); } }, "Reset"),
      el("span", { class: "muted" }, `${fmtNumber(data.total)} rows`),
      el("span", { class: "spacer" }),
      el("a", { href: `/api/tables/${encodeURIComponent(name)}/csv?${csvParams.toString()}`, download: true }, "Export CSV")),
    el("div", { class: "note" }, "Filter: text = contains · =x exact · != not equal · >, >=, <, <= · a..b range · empty / !empty · numbers like 1,234.5. Enter or “Filter” applies it."),
    el("div", { class: "tablewrap" }, el("table", {}, el("thead", {}, header, filters), el("tbody", {}, body))),
    el("div", { class: "toolbar" },
      el("button", { disabled: data.page <= 1, onclick: () => goPage(1) }, "«"),
      el("button", { disabled: data.page <= 1, onclick: () => goPage(data.page - 1) }, "‹ Back"),
      el("span", {}, `Page ${data.page} of ${pages}`),
      el("button", { disabled: data.page >= pages, onclick: () => goPage(data.page + 1) }, "Next ›"),
      el("button", { disabled: data.page >= pages, onclick: () => goPage(pages) }, "»"),
      el("span", { class: "spacer" }), sizeSelect));
}

function cell(value, kind) {
  if (value === null) return el("td", { class: "null" }, "∅");
  if (kind === "number") return el("td", { class: "num", title: String(value) }, fmtNumber(value));
  return el("td", { class: String(value).length > 40 ? "wrap" : null }, value);
}

// ---------------------------------------------------------------- ticker

function tickerForm(value) {
  const list = el("datalist", { id: "ticker-list" });
  const input = el("input", { type: "search", placeholder: "Ticker, e.g. GME", value: value || "",
    list: "ticker-list", autocapitalize: "characters", autocomplete: "off", "aria-label": "Ticker" });
  let pending = null;
  input.addEventListener("input", () => {
    clearTimeout(pending);
    const q = input.value.trim();
    if (!q) return;
    pending = setTimeout(async () => {
      try {
        const data = await api(`/api/tickers?q=${encodeURIComponent(q)}`);
        list.replaceChildren(...data.matches.map((t) => el("option", { value: t })));
      } catch (err) { /* suggestions are optional */ }
    }, 200);
  });
  const go = (e) => {
    e.preventDefault();
    const t = input.value.trim().toUpperCase();
    if (t) location.hash = `#/ticker/${encodeURIComponent(t)}`;
  };
  return el("form", { class: "toolbar", onsubmit: go }, input, list, el("button", { class: "primary" }, "Show"));
}

async function showTickerSearch(token) {
  setNav("ticker");
  const form = tickerForm("");
  render(el("h1", {}, "Ticker"), form);
  form.querySelector("input").focus();
  try {
    const data = await api("/api/tickers");
    if (!current(token)) return;
    view.append(el("h2", {}, "Top 30 of the latest day"),
      el("div", { class: "chips" }, data.top.map((t) =>
        el("a", { href: `#/ticker/${encodeURIComponent(t.ticker)}`, title: t.name || "" }, `${t.rank}. ${t.ticker}`))));
  } catch (err) {
    if (current(token)) view.append(errorBox(err));
  }
}

function firstRow(section) {
  if (!section || !section.rows.length) return null;
  const row = {};
  section.columns.forEach((c, i) => { row[c] = section.rows[0][i]; });
  return row;
}

function summaryTile(title, value, sub) {
  return el("div", { class: "card info" }, el("h3", {}, title), el("div", { class: "big" }, value), sub && el("p", { class: "muted" }, sub));
}

async function showTicker(token, symbol) {
  setNav("ticker");
  render(el("h1", {}, symbol.toUpperCase()), tickerForm(symbol), el("p", { class: "muted" }, "Loading …"));
  let data;
  try {
    data = await api(`/api/ticker/${encodeURIComponent(symbol)}`);
  } catch (err) {
    if (current(token)) render(el("h1", {}, symbol), tickerForm(symbol), errorBox(err));
    return;
  }
  if (!current(token)) return;
  const by = Object.fromEntries(data.sections.map((s) => [s.key, s]));
  const reddit = firstRow(by.reddit), price = firstRow(by.prices), borrow = firstRow(by.borrow),
        sv = firstRow(by.short_volume), si = firstRow(by.short_interest);
  const tiles = [];
  if (reddit) tiles.push(summaryTile("Rank", `#${reddit.Rank}`, `${fmtNumber(reddit.Mentions)} mentions · ${fmtDate(reddit.Date)}`));
  if (price) tiles.push(summaryTile("Close", fmtNumber(price.close_), fmtDate(price.Date)));
  if (borrow) tiles.push(summaryTile("Borrow fee", borrow.fee_pct === null ? "–" : `${fmtNumber(borrow.fee_pct)} %`,
    `${borrow.available === null ? "–" : fmtNumber(borrow.available) + (borrow.available_capped ? "+" : "")} available · ${fmtDate(borrow.Date)} ${borrow.slot}`));
  if (sv && Number(sv.total_volume) > 0) tiles.push(summaryTile("Short volume",
    `${fmtNumber((Number(sv.short_volume) / Number(sv.total_volume) * 100).toFixed(1))} %`, `of the FINRA volume · ${fmtDate(sv.Date)}`));
  if (si) tiles.push(summaryTile("Short interest", fmtNumber(si.short_interest),
    `Days to cover ${fmtNumber(si.days_to_cover)} · settlement ${fmtDate(si.settlement_date)}`));

  const out = [el("h1", {}, data.ticker), tickerForm(data.ticker)];
  const filled = data.sections.filter((s) => s.total > 0);
  if (!filled.length) out.push(el("p", { class: "note" }, `No data for ${data.ticker}.`));
  if (tiles.length) out.push(el("div", { class: "summary" }, tiles));
  for (const s of filled) {
    const filter = new URLSearchParams(Object.entries(s.filter || {}).map(([k, v]) => [`f.${k}`, v]));
    if (!s.filter) filter.set("f.Ticker", `=${data.ticker}`);
    out.push(el("h2", {}, s.title),
      el("div", { class: "tablewrap" }, el("table", {},
        el("thead", {}, el("tr", {}, s.columns.map((c) => el("th", {}, c)))),
        el("tbody", {}, s.rows.map((row) => el("tr", {}, row.map((v, i) => cell(v, s.kinds[i]))))))),
      el("p", { class: "muted" }, `${Math.min(s.rows.length, s.total)} of ${fmtNumber(s.total)} rows · `,
        el("a", { href: tableHash(s.table, filter) }, "view all in the table / as CSV")));
  }
  render(...out);
}

route();
