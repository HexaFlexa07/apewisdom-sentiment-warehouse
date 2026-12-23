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
    throw new ApiError("Der Pi antwortet nicht (Netzwerk/Tailscale prüfen).", 0);
  }
  let data = null;
  try { data = await response.json(); } catch (err) { /* not JSON */ }
  if (!response.ok) {
    throw new ApiError((data && data.fehler) || `Fehler ${response.status}`, response.status);
  }
  return data;
}

const nf = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 6 });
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
  return `${n.toLocaleString("de-DE", { maximumFractionDigits: i ? 1 : 0 })} ${units[i]}`;
}
function fmtTime(iso, withDate = true) {
  if (!iso) return "–";
  const d = new Date(iso);
  const opts = { hour: "2-digit", minute: "2-digit", timeZone: "Europe/Berlin" };
  if (withDate) Object.assign(opts, { day: "2-digit", month: "2-digit" });
  return d.toLocaleString("de-DE", opts);
}
function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined) return "–";
  seconds = Math.round(seconds);
  const d = Math.floor(seconds / 86400), h = Math.floor(seconds % 86400 / 3600),
        m = Math.floor(seconds % 3600 / 60), s = seconds % 60;
  if (d) return `${d} T ${h} Std`;
  if (h) return `${h} Std ${m} Min`;
  if (m) return `${m} Min ${s} s`;
  return `${s} s`;
}
function fmtDate(iso) {
  if (!iso) return "–";
  const [y, m, d] = iso.split("-");
  return `${d}.${m}.${y}`;
}
const STUFE_TEXT = { ok: "ok", info: "info", warn: "Warnung", error: "Fehler" };
function badge(text, stufe) { return el("span", { class: `badge ${stufe || "info"}` }, text); }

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
  if (first === "lauf" && second) return showRun(token, second);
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
  if (!view.firstChild || !view.dataset.status) render(el("p", { class: "muted" }, "Lade Status …"));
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
  const disk = sys.speicher;
  const tiles = el("div", { class: "grid" },
    el("div", { class: `card ${sys.temperatur_stufe}` },
      el("h3", {}, "CPU-Temperatur"),
      el("div", { class: "big" }, sys.temperatur === null ? "–" : `${sys.temperatur.toFixed(1)} °C`)),
    el("div", { class: `card ${sys.speicher_stufe}` },
      el("h3", {}, "Speicherplatz"),
      el("div", { class: "big" }, disk ? `${fmtBytes(disk.frei)} frei` : "–"),
      disk && el("p", { class: "muted" },
        `${Math.round(disk.anteil * 100)} % von ${fmtBytes(disk.gesamt)} belegt`)),
    el("div", { class: "card info" },
      el("h3", {}, "Datenbank"),
      el("div", { class: "big" }, fmtBytes(data.db_groesse)),
      el("p", { class: "muted" }, "Daten und Indizes")),
    el("div", { class: "card info" },
      el("h3", {}, "Laufzeit"),
      el("div", { class: "big" }, fmtDuration(sys.laufzeit_s)),
      sys.last && el("p", { class: "muted" }, `Last ${sys.last.map(fmtNumber).join(" · ")}`)),
    backupCard(data.backup));

  const out = [el("h1", {}, "Status"), tiles];
  if (data.db_fehler) out.push(el("div", { class: "error-box" }, data.db_fehler));
  if (data.jobs) {
    out.push(el("h2", {}, "Jobs"), el("div", { class: "grid" }, data.jobs.map(jobCard)));
    out.push(el("h2", {}, "Läufe der letzten 48 Stunden"), runsTable(data.laeufe));
  }
  out.push(el("p", { class: "muted" }, `Stand ${fmtTime(sys.zeit)} · aktualisiert sich alle 30 s`));
  return out;
}

function backupCard(b) {
  return el("div", { class: `card ${b.stufe}` },
    el("h3", {}, "Letztes Backup", b.laeuft ? badge("läuft", "info") : null),
    el("div", { class: "big" }, b.datum ? fmtDate(b.datum) : "keins"),
    b.groesse !== null && el("p", { class: "muted" }, `${fmtBytes(b.groesse)} · ${b.datei}`),
    b.hinweis && el("p", { class: "hint" }, b.hinweis),
    el("p", {}, el("a", { href: "#/jobs" }, "Backup starten …")));
}

function jobCard(card) {
  const last = card.letzter;
  return el("div", { class: `card ${card.stufe}` },
    el("h3", {}, card.label,
       card.laeuft ? badge("läuft", "info") : last ? badge(last.status_text, last.stufe) : badge("nie gelaufen", "info")),
    last ? [
      el("p", {}, `${fmtTime(last.start)} · ${last.zeilen === null ? "–" : fmtNumber(last.zeilen)} Zeilen`
        + (last.seiten ? ` · Seiten ${last.seiten}` : "")),
      el("p", { class: "muted" }, `Tag ${fmtDate(last.datum)} · Dauer ${fmtDuration(last.dauer_s)}`),
      last.bemerkung && el("p", { class: "muted" }, last.bemerkung),
    ] : el("p", { class: "muted" }, "Noch kein Lauf in sammel_lauf."),
    card.hinweis && el("p", { class: "hint" }, card.hinweis));
}

function runsTable(runs) {
  if (!runs.length) return el("p", { class: "muted" }, "Keine Läufe in den letzten 48 Stunden.");
  const rows = runs.map((r) => el("tr", { class: r.stufe === "error" || r.stufe === "warn" ? r.stufe : null },
    el("td", {}, fmtTime(r.start)), el("td", {}, r.job), el("td", {}, fmtDate(r.datum)),
    el("td", {}, badge(r.status_text, r.stufe)), el("td", { class: "num" }, fmtNumber(r.zeilen)),
    el("td", { class: "num" }, fmtDuration(r.dauer_s)), el("td", { class: "wrap" }, r.bemerkung || "")));
  return el("div", { class: "tablewrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ["Start", "Job", "Tag", "Status", "Zeilen", "Dauer", "Bemerkung"].map((h) => el("th", {}, h)))),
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
      el("h3", {}, job.label, running ? badge("läuft", "info") : null),
      el("p", {}, job.beschreibung),
      el("p", { class: "muted mono" }, job.skript),
      el("div", { class: "row" },
        el("span", { class: "muted" }, `Cron: ${job.zeitplan}`),
        el("button", { class: "primary", disabled: running, onclick: () => confirmStart(job) },
           running ? `läuft (PID ${job.pids.join(", ")})` : "Starten")));
  });
  const runs = data.laeufe.map((r) => el("tr", {},
    el("td", {}, fmtTime(r.start)), el("td", {}, el("a", { href: `#/lauf/${encodeURIComponent(r.id)}` }, r.label)),
    el("td", {}, runBadge(r))));
  render(
    el("h1", {}, "Jobs"),
    el("p", { class: "muted" }, "Startet ein Skript genau wie der Cronjob. Ein Job, der schon läuft (auch von Cron gestartet), wird nicht ein zweites Mal gestartet."),
    el("div", { class: "grid jobs" }, cards),
    el("h2", {}, "Hier gestartete Läufe"),
    runs.length ? el("div", { class: "tablewrap" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Start"), el("th", {}, "Job"), el("th", {}, "Ergebnis"))),
      el("tbody", {}, runs))) : el("p", { class: "muted" }, "Noch keine."));
  timer = setTimeout(() => { if (current(token)) showJobs(token); }, 10000);
}

function runBadge(r) {
  if (r.zustand === "laeuft") return badge("läuft", "info");
  if (r.zustand === "unbekannt") return badge("beendet, Exitcode unbekannt", "warn");
  return r.exitcode === 0 ? badge("Exitcode 0", "ok") : badge(`Exitcode ${r.exitcode}`, "error");
}

function confirmStart(job) {
  const dialog = document.getElementById("confirm");
  document.getElementById("confirm-title").textContent = `${job.label} starten?`;
  document.getElementById("confirm-text").textContent =
    `${job.skript} wird jetzt auf dem Pi ausgeführt, wie um ${job.zeitplan.replace("täglich ", "")} durch Cron.`;
  dialog.returnValue = "";
  dialog.onclose = async () => {
    if (dialog.returnValue !== "ok") return;
    try {
      const run = await api(`/api/jobs/${encodeURIComponent(job.id)}/start`,
                            { method: "POST", headers: { "X-Cockpit": "1" } });
      location.hash = `#/lauf/${encodeURIComponent(run.id)}`;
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
  const state = el("span", {}, badge("lädt …", "info"));
  const title = el("h1", {}, "Lauf");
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
    meta.textContent = `gestartet ${fmtTime(data.start)}` + (data.ende ? ` · beendet ${fmtTime(data.ende)}` : "");
    const atBottom = output.scrollTop + output.clientHeight >= output.scrollHeight - 30;
    if (data.ausgabe) output.append(document.createTextNode(data.ausgabe));
    if (atBottom) output.scrollTop = output.scrollHeight;
    offset = data.offset;
    state.replaceChildren(runBadge(data));
    if (data.mehr) timer = setTimeout(poll, 50);
    else if (data.zustand === "laeuft") timer = setTimeout(poll, 1000);
    else if (!output.textContent) output.textContent = "(keine Ausgabe)";
  };
  poll();
}

// ---------------------------------------------------------------- database

async function showTables(token) {
  setNav("db");
  render(el("h1", {}, "Datenbank"), el("p", { class: "muted" }, "Zähle Zeilen …"));
  let data;
  try {
    data = await api("/api/tables");
  } catch (err) {
    if (current(token)) render(el("h1", {}, "Datenbank"), errorBox(err));
    return;
  }
  if (!current(token)) return;
  const rows = data.tabellen.map((t) => el("tr", {},
    el("td", {}, el("a", { href: `#/db/${encodeURIComponent(t.name)}` }, t.name)),
    el("td", { class: "num" }, fmtNumber(t.zeilen)), el("td", { class: "num" }, t.spalten)));
  render(el("h1", {}, "Datenbank"),
    el("p", { class: "muted" }, "Nur lesen: Tabellen ansehen, filtern, als CSV exportieren."),
    el("div", { class: "tablewrap" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Tabelle"), el("th", {}, "Zeilen"), el("th", {}, "Spalten"))),
      el("tbody", {}, rows))));
}

function tableHash(name, params) {
  const query = params.toString();
  return `#/db/${encodeURIComponent(name)}${query ? "?" + query : ""}`;
}

async function showTable(token, name, params) {
  setNav("db");
  const loading = el("p", { class: "muted" }, "Lade …");
  if (!view.dataset.table || view.dataset.table !== name) render(el("h1", {}, name), loading);
  let data;
  try {
    data = await api(`/api/tables/${encodeURIComponent(name)}?${params.toString()}`);
  } catch (err) {
    if (!current(token)) return;
    const back = new URLSearchParams();
    render(el("p", {}, el("a", { href: "#/db" }, "← Tabellen")), el("h1", {}, name), errorBox(err),
      el("p", {}, el("a", { href: tableHash(name, back) }, "Filter zurücksetzen")));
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
  const header = el("tr", {}, data.spalten.map((c) => el("th", { title: `${c.typ}${c.pk ? " · Primärschlüssel" : ""}` },
    el("button", { onclick: () => sortBy(c.name) }, c.name + (data.sort === c.name ? (data.dir === "asc" ? " ▲" : " ▼") : "")))));
  const filters = el("tr", { class: "filters" }, data.spalten.map((c) => {
    const input = el("input", { type: "search", placeholder: c.art === "text" ? "enthält …" : "=, >, a..b",
      value: params.get(`f.${c.name}`) || "", "aria-label": `Filter ${c.name}`,
      onkeydown: (e) => { if (e.key === "Enter") apply(); } });
    inputs[c.name] = input;
    return el("th", {}, input);
  }));
  const kinds = data.spalten.map((c) => c.art);
  const body = data.zeilen.map((row) => el("tr", {}, row.map((v, i) => cell(v, kinds[i]))));

  const pages = Math.max(1, Math.ceil(data.gesamt / data.groesse));
  const goPage = (p) => { const next = new URLSearchParams(params); next.set("page", p); location.hash = tableHash(name, next); };
  const csvParams = new URLSearchParams(params); csvParams.delete("page"); csvParams.delete("size");
  const sizeSelect = el("select", { "aria-label": "Zeilen pro Seite", onchange: (e) => {
      const next = new URLSearchParams(params); next.set("size", e.target.value); next.delete("page");
      location.hash = tableHash(name, next); } },
    [25, 50, 100, 250, 500].map((n) => el("option", { value: n, selected: n === data.groesse }, `${n} je Seite`)));

  render(
    el("p", {}, el("a", { href: "#/db" }, "← Tabellen")),
    el("h1", {}, name),
    el("div", { class: "toolbar" },
      el("button", { class: "primary", onclick: apply }, "Filtern"),
      el("button", { onclick: () => { location.hash = tableHash(name, new URLSearchParams()); } }, "Zurücksetzen"),
      el("span", { class: "muted" }, `${fmtNumber(data.gesamt)} Zeilen`),
      el("span", { class: "spacer" }),
      el("a", { href: `/api/tables/${encodeURIComponent(name)}/csv?${csvParams.toString()}`, download: true }, "CSV exportieren")),
    el("div", { class: "note" }, "Filter: Text = enthält · =x genau · != ungleich · >, >=, <, <= · a..b Bereich · leer / !leer. Enter oder „Filtern“ wendet an."),
    el("div", { class: "tablewrap" }, el("table", {}, el("thead", {}, header, filters), el("tbody", {}, body))),
    el("div", { class: "toolbar" },
      el("button", { disabled: data.seite <= 1, onclick: () => goPage(1) }, "«"),
      el("button", { disabled: data.seite <= 1, onclick: () => goPage(data.seite - 1) }, "‹ Zurück"),
      el("span", {}, `Seite ${data.seite} von ${pages}`),
      el("button", { disabled: data.seite >= pages, onclick: () => goPage(data.seite + 1) }, "Weiter ›"),
      el("button", { disabled: data.seite >= pages, onclick: () => goPage(pages) }, "»"),
      el("span", { class: "spacer" }), sizeSelect));
}

function cell(value, kind) {
  if (value === null) return el("td", { class: "null" }, "∅");
  if (kind === "zahl") return el("td", { class: "num", title: String(value) }, fmtNumber(value));
  return el("td", { class: String(value).length > 40 ? "wrap" : null }, value);
}

// ---------------------------------------------------------------- ticker

function tickerForm(value) {
  const list = el("datalist", { id: "ticker-list" });
  const input = el("input", { type: "search", placeholder: "Ticker, z. B. GME", value: value || "",
    list: "ticker-list", autocapitalize: "characters", autocomplete: "off", "aria-label": "Ticker" });
  let pending = null;
  input.addEventListener("input", () => {
    clearTimeout(pending);
    const q = input.value.trim();
    if (!q) return;
    pending = setTimeout(async () => {
      try {
        const data = await api(`/api/tickers?q=${encodeURIComponent(q)}`);
        list.replaceChildren(...data.treffer.map((t) => el("option", { value: t })));
      } catch (err) { /* suggestions are optional */ }
    }, 200);
  });
  const go = (e) => {
    e.preventDefault();
    const t = input.value.trim().toUpperCase();
    if (t) location.hash = `#/ticker/${encodeURIComponent(t)}`;
  };
  return el("form", { class: "toolbar", onsubmit: go }, input, list, el("button", { class: "primary" }, "Anzeigen"));
}

async function showTickerSearch(token) {
  setNav("ticker");
  const form = tickerForm("");
  render(el("h1", {}, "Ticker"), form);
  form.querySelector("input").focus();
  try {
    const data = await api("/api/tickers");
    if (!current(token)) return;
    view.append(el("h2", {}, "Top 30 des letzten Tages"),
      el("div", { class: "chips" }, data.top.map((t) =>
        el("a", { href: `#/ticker/${encodeURIComponent(t.ticker)}`, title: t.name || "" }, `${t.rang}. ${t.ticker}`))));
  } catch (err) {
    if (current(token)) view.append(errorBox(err));
  }
}

function firstRow(section) {
  if (!section || !section.zeilen.length) return null;
  const row = {};
  section.spalten.forEach((c, i) => { row[c] = section.zeilen[0][i]; });
  return row;
}

function summaryTile(title, value, sub) {
  return el("div", { class: "card info" }, el("h3", {}, title), el("div", { class: "big" }, value), sub && el("p", { class: "muted" }, sub));
}

async function showTicker(token, symbol) {
  setNav("ticker");
  render(el("h1", {}, symbol.toUpperCase()), tickerForm(symbol), el("p", { class: "muted" }, "Lade …"));
  let data;
  try {
    data = await api(`/api/ticker/${encodeURIComponent(symbol)}`);
  } catch (err) {
    if (current(token)) render(el("h1", {}, symbol), tickerForm(symbol), errorBox(err));
    return;
  }
  if (!current(token)) return;
  const by = Object.fromEntries(data.abschnitte.map((s) => [s.key, s]));
  const reddit = firstRow(by.reddit), kurs = firstRow(by.kurse), leihe = firstRow(by.leihe),
        sv = firstRow(by.short_volumen), si = firstRow(by.short_interest);
  const tiles = [];
  if (reddit) tiles.push(summaryTile("Rang", `#${reddit.Rang}`, `${fmtNumber(reddit.Mentions)} Mentions · ${fmtDate(reddit.Date)}`));
  if (kurs) tiles.push(summaryTile("Schlusskurs", fmtNumber(kurs.close_), fmtDate(kurs.Date)));
  if (leihe) tiles.push(summaryTile("Leihgebühr", leihe.gebuehr_pct === null ? "–" : `${fmtNumber(leihe.gebuehr_pct)} %`,
    `${leihe.verfuegbar === null ? "–" : fmtNumber(leihe.verfuegbar) + (leihe.verfuegbar_mehr ? "+" : "")} verfügbar · ${fmtDate(leihe.Date)} ${leihe.slot}`));
  if (sv && Number(sv.gesamt_volumen) > 0) tiles.push(summaryTile("Short-Volumen",
    `${fmtNumber((Number(sv.short_volumen) / Number(sv.gesamt_volumen) * 100).toFixed(1))} %`, `des FINRA-Volumens · ${fmtDate(sv.Date)}`));
  if (si) tiles.push(summaryTile("Short Interest", fmtNumber(si.short_interest),
    `Days to cover ${fmtNumber(si.days_to_cover)} · Stichtag ${fmtDate(si.stichtag)}`));

  const out = [el("h1", {}, data.ticker), tickerForm(data.ticker)];
  const filled = data.abschnitte.filter((s) => s.gesamt > 0);
  if (!filled.length) out.push(el("p", { class: "note" }, `Keine Daten zu ${data.ticker}.`));
  if (tiles.length) out.push(el("div", { class: "summary" }, tiles));
  for (const s of filled) {
    const filter = new URLSearchParams(Object.entries(s.filter || {}).map(([k, v]) => [`f.${k}`, v]));
    if (!s.filter) filter.set("f.Ticker", `=${data.ticker}`);
    out.push(el("h2", {}, s.titel),
      el("div", { class: "tablewrap" }, el("table", {},
        el("thead", {}, el("tr", {}, s.spalten.map((c) => el("th", {}, c)))),
        el("tbody", {}, s.zeilen.map((row) => el("tr", {}, row.map((v, i) => cell(v, s.arten[i]))))))),
      el("p", { class: "muted" }, `${Math.min(s.zeilen.length, s.gesamt)} von ${fmtNumber(s.gesamt)} Zeilen · `,
        el("a", { href: tableHash(s.tabelle, filter) }, "alle in der Tabelle ansehen / als CSV")));
  }
  render(...out);
}

route();
