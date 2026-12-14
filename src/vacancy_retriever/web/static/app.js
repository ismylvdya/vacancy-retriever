"use strict";

const tab = document.body.dataset.tab;
let wasRunning = !$("cancel-btn").hidden;
let pollTimer = null;

/* ---------- run status ---------- */
const PHASE_ORDER = ["collecting", "prefilter", "details", "scoring", "dedup", "availability", "committing"];
function renderStages(s) {
  const index = PHASE_ORDER.indexOf(s.phase);
  document.querySelectorAll("#stages li").forEach((li, i) => {
    li.classList.toggle("done", index > i);
    li.classList.toggle("now", index === i);
  });
}
function renderSources(s) {
  const strip = $("source-strip");
  const sources = s.sources || [];
  if (strip.dataset.run !== String(s.run_id) || strip.children.length !== sources.length) {
    strip.dataset.run = String(s.run_id);
    strip.innerHTML = sources.map((src) => `<span data-id="${escapeHtml(src.id)}" title="${escapeHtml(src.name)}">`
      + `<img src="/icons/${encodeURIComponent(src.id)}" alt="" loading="lazy"></span>`).join("");
  }
  const done = new Set(s.done_ids || []);
  const failed = new Set(s.error_ids || []);
  for (const span of strip.children) {
    const id = span.dataset.id;
    span.className = failed.has(id) ? "err" : done.has(id) ? "ok" : id === s.current_id ? "now" : "";
  }
}
function renderStatus(s) {
  const running = !!s.running;
  const feedCheck = s.operation === "feed_availability";
  document.body.classList.toggle("running", running);
  $("run-group").hidden = running;
  $("cancel-btn").hidden = !running || s.owned === false;
  $("progress").hidden = !running;
  $("last-run").textContent = s.last_run_short || "";
  $("last-run").title = s.summary_line || "";
  if (typeof s.feed_count === "number") $("feed-count").textContent = s.feed_count;
  if (running) {
    $("stages").hidden = feedCheck;
    $("source-strip").hidden = feedCheck;
    if (!feedCheck) {
      renderStages(s);
      renderSources(s);
    }
    $("progress-bar").style.width = `${s.percent || 0}%`;
    $("progress-percent").textContent = `${Math.round(s.percent || 0)}%`;
    const what = s.current || s.message || s.phase || "";
    $("progress-phase").textContent = s.owned === false && !feedCheck ? `${what} — started from the terminal` : what;
  }
  const notice = $("notice");
  const llmError = s.last_run && s.last_run.summary && s.last_run.summary.llm_error;
  let text = "";
  let kind = "warn";
  if (!running && (s.last_error || s.phase === "failed")) { text = s.last_error || s.message; kind = "error"; }
  else if (!running && feedCheck && s.phase === "done") { text = s.message; kind = "info"; }
  else if (!running && s.pending_llm) { text = `${s.pending_llm} items are waiting for evaluation (LLM limit or error). They go first in the next run.`; }
  else if (!running && llmError) { text = `LLM: ${llmError}`; kind = "error"; }
  else if (!running && s.waiting_pages) {
    text = `${s.waiting_pages} LinkedIn vacancies wait for their page — they appear in the feed once it is read.`;
    kind = "info";
  }
  notice.hidden = !text;
  notice.textContent = text;
  notice.className = `notice ${kind}`;
  if (wasRunning && !running) {
    if (s.phase === "cancelled") toast(feedCheck ? s.message : "Run cancelled. Nothing was saved.");
    else setTimeout(() => location.reload(), 500);
  }
  wasRunning = running;
}

async function poll() {
  try {
    const s = await api("GET", "/api/status");
    renderStatus(s);
    schedule(s.running ? 1500 : 15000);
  } catch (e) {
    schedule(5000);
  }
}
function schedule(ms) { clearTimeout(pollTimer); pollTimer = setTimeout(poll, ms); }

async function startRun(options, operation = "run") {
  const feedCheck = operation === "feed_availability";
  try {
    await api("POST", feedCheck ? "/api/feed/availability" : "/api/run", options);
    $("run-panel").hidden = true;
    wasRunning = true;
    renderStatus({ running: true, owned: true, percent: 0, operation, phase: "Starting",
                   message: feedCheck ? "Checking Feed availability…" : "", last_run_short: $("last-run").textContent });
    schedule(500);
  } catch (e) { toast(e.message); }
}
$("run-btn").addEventListener("click", () => startRun());
$("feed-availability")?.addEventListener("click", () => {
  const ids = visibleRows().map((row) => Number(row.dataset.id));
  if (!ids.length) { toast("No visible vacancies to check"); return; }
  startRun({ ids }, "feed_availability");
});

/* Run options: period in days + source groups; the last choice is remembered in this browser. */
const RUN_KEY = "vr-run-options";
const groupBoxes = [...document.querySelectorAll(".run-groups input")];
const feedGroupBoxes = [...document.querySelectorAll(".run-vgroups input")];  // feed groups that are on in Settings
try {
  const saved = JSON.parse(localStorage.getItem(RUN_KEY) || "null");
  if (saved) {
    $("run-days").value = saved.days || "";
    groupBoxes.forEach((box) => { box.checked = saved.groups.includes(box.value); });
    // a group turned on in Settings later is checked: only the groups unchecked here stay unchecked
    feedGroupBoxes.forEach((box) => { box.checked = !(saved.offGroups || []).includes(box.value); });
  }
} catch (e) { /* no storage */ }
$("run-more").addEventListener("click", (event) => { event.stopPropagation(); $("run-panel").hidden = !$("run-panel").hidden; });
document.addEventListener("click", (event) => { if (!event.target.closest("#run-group")) $("run-panel").hidden = true; });
$("run-defaults").addEventListener("click", (event) => {  // back to: since the last run, every group
  event.stopPropagation();
  $("run-days").value = "";
  groupBoxes.forEach((box) => { box.checked = true; });
  feedGroupBoxes.forEach((box) => { box.checked = true; });
  try { localStorage.removeItem(RUN_KEY); } catch (e) { /* no storage */ }
});
$("run-custom").addEventListener("click", () => {
  const days = parseInt($("run-days").value, 10) || null;
  const groups = groupBoxes.filter((box) => box.checked).map((box) => box.value);
  if (!groups.length) { toast("Choose at least one group of sources"); return; }
  const feedGroups = feedGroupBoxes.filter((box) => box.checked).map((box) => box.value);
  if (feedGroupBoxes.length && !feedGroups.length) { toast("Choose at least one feed group"); return; }
  const offGroups = feedGroupBoxes.filter((box) => !box.checked).map((box) => box.value);
  try { localStorage.setItem(RUN_KEY, JSON.stringify({ days, groups, offGroups })); } catch (e) { /* no storage */ }
  const missed = $("run-missed");
  startRun({ days, groups: groups.length === groupBoxes.length ? null : groups,
             vacancy_groups: offGroups.length ? feedGroups.map(Number) : null, include_missed: !!(missed && missed.checked) });
});
/* Missed period after a break: stays in the panel until it is included in a run or dismissed. */
if ($("missed-dismiss")) {
  $("missed-dismiss").addEventListener("click", async (event) => {
    event.stopPropagation();
    try {
      await api("POST", "/api/missed/dismiss");
      $("missed").remove();
      document.querySelector("#run-more .dot-alert")?.remove();
    } catch (e) { toast(e.message); }
  });
}

let cancelArmed = null;
$("cancel-btn").addEventListener("click", async () => {
  const button = $("cancel-btn");
  if (!cancelArmed) {
    button.textContent = "Click to confirm";
    button.classList.add("armed");
    cancelArmed = setTimeout(() => { cancelArmed = null; button.textContent = "Cancel"; button.classList.remove("armed"); }, 4000);
    return;
  }
  clearTimeout(cancelArmed);
  cancelArmed = null;
  button.textContent = "Cancel";
  button.classList.remove("armed");
  try { await api("POST", "/api/cancel"); toast("Cancelling…"); } catch (e) { toast(e.message); }
  schedule(500);
});

/* ---------- vacancy rows: focus, keyboard, actions ---------- */
const visibleRows = () => [...document.querySelectorAll(".vac")].filter((el) => !el.closest(".collapsed"));
let current = null;

function focusRow(row, { scroll = true } = {}) {
  if (!row) return;
  if (current && current !== row) current.classList.remove("focus", "open");
  current = row;
  row.classList.add("focus", "open");
  loadDebug(row);
  row.focus({ preventScroll: true });
  if (scroll) row.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

function move(delta) {
  const rows = visibleRows();
  if (!rows.length) return;
  const index = current ? rows.indexOf(current) : -1;
  focusRow(rows[Math.max(0, Math.min(rows.length - 1, index + delta))]);
}

function updateCounts(row) {
  const group = row.closest(".group");
  const counter = group?.querySelector(".group-count");
  if (counter) counter.textContent = group.querySelectorAll(".vac").length;
}

const LABELS = { applied: "Applied — sent to the sidebar", not_now: "Moved to Not now", skipped: "Skipped", new: "Returned to feed",
  auto_skipped: "Auto-skipped" };

/* ---------- status changes with undo / redo history (kept per browser tab across pages) ---------- */
const HISTORY_KEY = "vr-history";
function loadHistory() {
  try { return JSON.parse(sessionStorage.getItem(HISTORY_KEY)) || { undo: [], redo: [] }; }
  catch (e) { return { undo: [], redo: [] }; }
}
function saveHistory() {
  try { sessionStorage.setItem(HISTORY_KEY, JSON.stringify(history)); } catch (e) { /* private mode */ }
  $("undo-btn").disabled = !history.undo.length;
  $("redo-btn").disabled = !history.redo.length;
  $("undo-btn").title = history.undo.length ? `Undo: ${history.undo[history.undo.length - 1].title}` : "Nothing to undo";
  $("redo-btn").title = history.redo.length ? `Redo: ${history.redo[history.redo.length - 1].title}` : "Nothing to redo";
}
const history = loadHistory();
const removedRows = new Map(); // id → {row, parent, next}: rows taken off this page, for an in-place undo

function rowTitle(row) {
  const title = row.querySelector(".title");
  if (!title) return `#${row.dataset.id}`;
  const copy = title.cloneNode(true);
  copy.querySelectorAll(".vac-id, .flag, .new").forEach((el) => el.remove());
  return copy.textContent.trim().slice(0, 60);
}

async function postStatus(id, status, details = {}) {
  const data = await api("POST", `/api/vacancies/${id}/status`, { status, ...details });
  if (typeof data.feed_count === "number") $("feed-count").textContent = data.feed_count;
  refreshApplications();
  return data;
}

function belongsHere(status) {
  return tab === "feed" ? status === "new" : tab === "processed" && status !== "new";
}

function takeOff(row) {
  const rows = visibleRows();
  const following = rows[rows.indexOf(row) + 1] || rows[rows.indexOf(row) - 1];
  removedRows.set(row.dataset.id, { row, parent: row.parentNode, next: row.nextElementSibling });
  row.classList.add("leaving");
  setTimeout(() => {
    const parent = row.parentNode;
    row.remove();
    if (parent) updateCounts(parent);
    current = null;
    if (following) focusRow(following);
  }, 180);
}

function putBack(id) {
  const kept = removedRows.get(id);
  if (!kept) return false;
  removedRows.delete(id);
  kept.row.classList.remove("leaving");
  kept.parent.insertBefore(kept.row, kept.next && kept.next.parentNode === kept.parent ? kept.next : null);
  updateCounts(kept.parent);
  focusRow(kept.row);
  return true;
}

/* Show the result of an undo / redo on this page: move the row in or out, or reload when it is not here. */
function reflect(id, status) {
  const row = document.querySelector(`.vac[data-id="${id}"]`);
  if (belongsHere(status)) {
    if (row && !row.classList.contains("leaving")) {
      const label = row.querySelector(".st");
      if (label) { label.className = `st st-${status}`; label.textContent = LABELS[status] || status; }
      return;
    }
    if (!putBack(id)) setTimeout(() => location.reload(), 400);
  } else if (row) {
    takeOff(row);
  }
}

async function setStatus(row, status, details) {
  const id = row.dataset.id;
  const previous = tab === "processed" ? row.querySelector(".st").className.replace("st st-", "") : "new";
  return setVacancyStatus(id, previous, status, rowTitle(row), details);
}

async function setVacancyStatus(id, previous, status, title, details) {
  let data;
  try { data = await postStatus(id, status, details); } catch (e) { toast(e.message); return false; }
  const row = document.getElementById(`vac-${id}`);
  if (data.report && row) updateReport(row, data.report, data.reported);
  history.undo.push({ id, from: previous, to: status, title });
  history.redo = [];
  saveHistory();
  reflect(id, status);
  toast(LABELS[status] || "Saved", undo);
  return true;
}

async function undo() {
  const entry = history.undo.pop();
  if (!entry) return;
  try { await postStatus(entry.id, entry.from); } catch (e) { history.undo.push(entry); toast(e.message); return; }
  history.redo.push(entry);
  saveHistory();
  reflect(entry.id, entry.from);
  toast(`Undone: ${entry.title}`);
}

async function redo() {
  const entry = history.redo.pop();
  if (!entry) return;
  try { await postStatus(entry.id, entry.to); } catch (e) { history.redo.push(entry); toast(e.message); return; }
  history.undo.push(entry);
  saveHistory();
  reflect(entry.id, entry.to);
  toast(`Redone: ${LABELS[entry.to] || entry.to} — ${entry.title}`);
}

$("undo-btn").addEventListener("click", undo);
$("redo-btn").addEventListener("click", redo);
saveHistory();

/* ---------- debug mode ---------- */
const debugToggle = $("debug-toggle");
function debugOn() { return document.body.classList.contains("debug"); }
function setDebug(on) {
  document.body.classList.toggle("debug", on);
  debugToggle.checked = on;
  try { localStorage.setItem("vr-debug", on ? "1" : ""); } catch (e) { /* private mode */ }
  if (on && current && current.classList.contains("open")) loadDebug(current);
  document.querySelectorAll(".parsed-description").forEach((parsed) => { parsed.open = !on; });
}
try { setDebug(localStorage.getItem("vr-debug") === "1"); } catch (e) { setDebug(false); }
debugToggle.addEventListener("change", () => setDebug(debugToggle.checked));

const debugCache = {};
async function debugInfo(row) {
  const id = row.dataset.id;
  if (!debugCache[id]) debugCache[id] = await api("GET", `/api/vacancies/${id}/debug`);
  return debugCache[id];
}
async function loadDebug(row) {
  const box = row && row.querySelector(".debug-box");
  if (!box || !debugOn() || box.dataset.loaded) return;
  box.dataset.loaded = "1";
  try {
    const info = await debugInfo(row);
    const list = (items) => `<ul>${items.map((line) => `<li>${escapeHtml(line)}</li>`).join("")}</ul>`;
    row.querySelector(".debug-facts").textContent = info.facts || "No facts available";
    box.innerHTML = `<h4>id ${info.id} · ${escapeHtml(info.verdict)}</h4>${list(info.explain)}`
      + `<h4>Raw items</h4>${list(info.raw)}`;
  } catch (e) { box.dataset.loaded = ""; toast(e.message); }
}
async function copyId(row) {
  try { await writeClipboard(row.dataset.id); toast(`Copied id ${row.dataset.id}`); } catch (e) { toast(e.message); }
}

document.querySelectorAll("[data-notice]").forEach((box) => {
  box.querySelector("[data-notice-copy]").addEventListener("click", async () => {
    try { await writeClipboard(box.querySelector(".dev-notice-text").textContent); toast("Copied — paste it to Claude"); }
    catch (e) { toast(e.message); }
  });
  box.querySelector("[data-notice-dismiss]").addEventListener("click", async () => {
    try { await api("POST", `/api/notices/${encodeURIComponent(box.dataset.notice)}/dismiss`); box.remove(); }
    catch (e) { toast(e.message); }
  });
});

/* ---------- debug mode: Report a wrong evaluation ---------- */

let reportRow = null;
function openReport(row) {
  reportRow = row;
  $("report-title").textContent = `#${row.dataset.id} · ${rowTitle(row)}`;
  $("report-text").value = row.querySelector('[data-action="report"]').dataset.report || "";  // an earlier one: edit it
  $("report-dialog").showModal();
  $("report-text").focus();
}
/* The card's Reports block follows the saved text without a reload. */
function showReport(row, text) {
  let box = row.querySelector(".reports");
  if (!box) {
    box = el("div", "debug-only reports");
    box.append(el("h4", "", "Reports"));
    row.querySelector(".parsed-description").before(box);
  }
  let line = box.querySelector("p:last-child .report-text");
  if (!line) {
    const p = el("p");
    line = el("span", "report-text");
    p.append(line);
    box.append(p);
  }
  line.textContent = text;
}

function updateReport(row, text, reported) {
  delete debugCache[row.dataset.id];
  const button = row.querySelector('[data-action="report"]');
  button.dataset.report = text;
  button.title = "Edit your report";
  showReport(row, text);
  const title = row.querySelector(".title");
  if (title && !title.querySelector(".reported")) {
    title.querySelector(".vac-id").after(el("span", "debug-only flag reported", "Reported"));
  }
  const count = document.querySelector('a[href="/processed?filter=reported"] .count');
  if (count) count.textContent = reported;
}

async function submitReport() {
  const text = $("report-text").value.trim();
  if (!text || !reportRow) { toast("Write what is wrong first"); return; }
  try {
    const data = await api("POST", `/api/vacancies/${reportRow.dataset.id}/report`, { text });
    $("report-dialog").close();
    const edited = Boolean(reportRow.querySelector('[data-action="report"]').dataset.report);
    updateReport(reportRow, text, data.reported);
    toast(edited ? "Report updated" : "Reported — see Processed → Reported");
  } catch (e) { toast(e.message); }
}
$("report-submit").addEventListener("click", (event) => { event.preventDefault(); submitReport(); });
$("report-text").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); submitReport(); }
});

const skipInnDialog = $("skip-inn-dialog");
const skipInn = $("skip-inn");
const skipInnForm = $("skip-inn-form");
const skipInnOk = $("skip-inn-ok");
const skipInnCancel = $("skip-inn-cancel");
let skipInnRow = null;

function openSkipInn(row) {
  skipInnRow = row;
  skipInn.value = "";
  skipInnDialog.showModal();
}

skipInnCancel.addEventListener("click", () => skipInnDialog.close());
skipInnDialog.addEventListener("cancel", (event) => {
  if (skipInnOk.disabled) event.preventDefault();
});
skipInnDialog.addEventListener("close", () => { skipInnRow = null; });
skipInn.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  if (!skipInnOk.disabled) skipInnForm.requestSubmit(skipInnOk);
});
skipInnForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!skipInnRow || skipInnOk.disabled) return;
  const inn = skipInn.value.trim();
  if (!inn) {
    toast("Enter one or more ИНН");
    skipInn.focus();
    return;
  }
  skipInnOk.disabled = skipInnCancel.disabled = true;
  try {
    if (await setStatus(skipInnRow, "skipped", { skip_action: "no_it_accreditation", inn })) {
      skipInnDialog.close();
    }
  } finally {
    skipInnOk.disabled = skipInnCancel.disabled = false;
  }
});

document.addEventListener("toggle", (event) => {
  const options = event.target;
  if (event.newState !== "open" || !options.matches(".skip-options")) return;
  const anchor = options.parentElement.getBoundingClientRect();
  const { width, height } = options.getBoundingClientRect();
  options.style.left = `${Math.max(8, Math.min(anchor.left, innerWidth - width - 8))}px`;
  options.style.top = `${anchor.bottom + height + 12 <= innerHeight ? anchor.bottom + 4 : Math.max(8, anchor.top - height - 4)}px`;
}, true);
window.addEventListener("scroll", () => document.querySelector(".skip-options:popover-open")?.hidePopover(), true);

function toggleFullText(row) {
  const parsed = row.querySelector(".parsed-description");
  if (!parsed) return;
  if (debugOn()) {
    parsed.open = !parsed.open;
    return;
  }
  parsed.open = true;
  const pre = parsed.querySelector(".fulltext");
  pre.hidden = !pre.hidden;
}

/* Return: a folded card opens with its full text; on an open card it opens the vacancy's site (the first source),
   so the thin source line need not be aimed at with the mouse. */
function enterRow(row) {
  if (!row.classList.contains("open")) {
    row.classList.add("open");
    if (debugOn()) loadDebug(row);
    else toggleFullText(row);
    return;
  }
  openSource(row);
}

/* The vacancy's site — the first of its sources (Open source button, Return on an open card). */
function openSource(row) {
  const site = row.querySelector(".sources a.src[href]");
  if (site) site.click();  // the link's own target="_blank" rel="noopener noreferrer"
  else toggleFullText(row);
}

/* Return opens a site only when it is pressed on the page itself or on a card — not on a focused link or button, and
   not in the first second after the window comes back. 01.11.2026: the sidebar's Obsidian link kept the focus, Return
   meant for the browser's «Open Obsidian?» reached the page and opened the card's LinkedIn page twice. */
let windowFocusedAt = 0;
window.addEventListener("focus", () => { windowFocusedAt = performance.now(); });

function returnOnPage(event) {
  const target = event.target;
  const onPage = target === document.body || target === document.documentElement || target.matches(".vac");
  return onPage && performance.now() - windowFocusedAt > 1000;
}

document.addEventListener("click", (event) => {
  const head = event.target.closest(".group-head");
  if (head) {
    const group = head.closest(".group");
    group.classList.toggle("collapsed");
    head.setAttribute("aria-expanded", String(!group.classList.contains("collapsed")));
    return;
  }
  const row = event.target.closest(".vac");
  if (!row) return;
  const button = event.target.closest("[data-action]");
  if (button) {
    const action = button.dataset.action;
    if (action === "status") setStatus(row, button.dataset.status);
    if (action === "copy-id") copyId(row);
    if (action === "report") openReport(row);
    if (action === "skip-too-late") {
      button.closest(".skip-options").hidePopover();
      setStatus(row, "skipped", { skip_action: "too_late" });
    }
    if (action === "skip-no-accreditation") {
      button.closest(".skip-options").hidePopover();
      openSkipInn(row);
    }
    if (action === "open-source") openSource(row);
    return;
  }
  // A click on a closed card opens it; on an open card it does nothing (user, 31.10.2026) — text can be selected
  // and links clicked without the card folding. Esc closes, ↑ / ↓ move.
  if (event.target.closest("a, input, textarea")) return;
  if (!row.classList.contains("open")) focusRow(row, { scroll: false });
});

window.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.isComposing || event.metaKey || event.ctrlKey || event.altKey ||
      event.shiftKey || event.defaultPrevented) return;
  if (event.repeat) return;

  const dialog = document.querySelector("dialog[open]");
  const skipOptions = document.querySelector(".skip-options:popover-open");
  const filters = document.querySelectorAll(".fsel[open]");
  const runPanel = $("run-panel");
  const settingsOpen = document.body.classList.contains("settings-open");

  if (dialog) {
    if (dialog !== skipInnDialog || !skipInnOk.disabled) dialog.close();
  } else if (skipOptions) {
    skipOptions.hidePopover();
  } else if (!runPanel.hidden) {
    runPanel.hidden = true;
    $("run-more").focus();
  } else if (settingsOpen) {
    setSettingsOpen(false);
  } else if (filters.length) {
    filters.forEach((filter) => { filter.open = false; });
  } else if (current?.classList.contains("open") &&
             !event.target.closest("input, textarea, select, [contenteditable]")) {
    current.classList.remove("open");
  } else {
    return;
  }
  event.preventDefault();
}, { capture: true });

document.addEventListener("keydown", (event) => {
  if (event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.target.closest("input, textarea, select")) return;
  if (document.querySelector("dialog[open]")) return;  // a window (Add vacancy, Report) owns the keys
  if (document.querySelector(".skip-options:popover-open")) return;
  const key = event.key.toLowerCase();
  if (key === "j" || key === "arrowdown") { event.preventDefault(); move(1); return; }
  if (key === "k" || key === "arrowup") { event.preventDefault(); move(-1); return; }
  if (!current) return;
  if (event.repeat) return;
  if (key === "enter") {
    if (!returnOnPage(event)) return;  // a focused link or button keeps its own Return
    event.preventDefault();
    enterRow(current);
    return;
  }
  if (tab === "feed") {
    const map = { arrowright: "applied", n: "not_now", arrowleft: "skipped" };
    if (map[key]) { event.preventDefault(); setStatus(current, map[key]); }
  } else if (tab === "processed" && key === "r") {
    setStatus(current, "new");
  }
});

/* /processed?filter=applied#vac-12 (the sidebar's title): that card, open, its top right under the stuck heads. */
function focusFromHash() {
  const row = location.hash.startsWith("#vac-") ? document.getElementById(location.hash.slice(1)) : null;
  if (!row) return;
  if (document.body.classList.contains("settings-open")) setSettingsOpen(false);  // the card is under the settings screen
  focusRow(row, { scroll: false });
  const head = row.closest(".group").querySelector(".card-head");
  const covered = head ? parseFloat(getComputedStyle(head).top) + head.offsetHeight : 0;
  window.scrollBy(0, row.getBoundingClientRect().top - covered - 8);
}
window.addEventListener("hashchange", focusFromHash);
if (location.hash.startsWith("#vac-")) {
  history.scrollRestoration = "manual";  // a reload must not put the page back over the card
  focusFromHash();
  window.addEventListener("load", () => setTimeout(focusFromHash));
}

/* ---------- Feed and Processed filters ---------- */
const filterForm = $("filters");
if (filterForm) {
  const scrollContainer = $("filters-scroll");
  const scroller = scrollContainer.querySelector(".filters-row");
  const updateFades = () => {
    scrollContainer.classList.toggle("more-left", scroller.scrollLeft > 2);
    scrollContainer.classList.toggle("more-right", scroller.scrollLeft + scroller.clientWidth < scroller.scrollWidth - 2);
  };
  const selects = [...filterForm.querySelectorAll(".fsel")];
  const snapshot = () => new URLSearchParams(new FormData(filterForm)).toString();
  const initial = snapshot();
  const place = (select) => {
    const box = select.querySelector("summary").getBoundingClientRect();
    const menu = select.querySelector(".fsel-menu");
    menu.style.top = `${box.bottom + 4}px`;
    menu.style.left = `${Math.max(8, Math.min(box.left, window.innerWidth - menu.offsetWidth - 8))}px`;
  };
  const searchIn = filterForm.querySelector(".search-in");
  if (searchIn) searchIn.addEventListener("change", () => filterForm.submit());
  const applyIfChanged = () => { if (snapshot() !== initial) filterForm.submit(); };
  selects.forEach((select) => select.addEventListener("toggle", () => {
    if (select.open) {
      selects.forEach((other) => { if (other !== select) other.open = false; });
      place(select);
    } else {
      applyIfChanged();
    }
  }));
  const closeAll = () => selects.forEach((select) => { select.open = false; });
  document.addEventListener("click", (event) => { if (!event.target.closest(".fsel")) closeAll(); });
  scroller.addEventListener("scroll", () => { closeAll(); updateFades(); });
  if (window.ResizeObserver) new ResizeObserver(updateFades).observe(scroller);
  else window.addEventListener("resize", updateFades);
  // The open list is inside the scroller in the DOM: its wheel events must scroll the list, not the filter row.
  scroller.addEventListener("wheel", (event) => {
    if (event.target.closest(".fsel-menu")) return;
    if (Math.abs(event.deltaY) > Math.abs(event.deltaX)) { scroller.scrollLeft += event.deltaY; event.preventDefault(); }
  }, { passive: false });
  window.addEventListener("scroll", () => { if (!document.querySelector(".fsel[open]")) return; closeAll(); },
    { passive: true });
  updateFades();
}

if (tab === "feed") focusRow(visibleRows()[0], { scroll: false });
schedule(wasRunning ? 500 : 15000);

/* ---------- Statuses tab: rows shown here become «Seen» (they stay highlighted until the next reload) ---------- */
function markStatusesSeen() {
  const ids = [...document.querySelectorAll(".status-row.is-new")].map((row) => Number(row.dataset.statusId));
  if (!ids.length) return;
  api("POST", "/api/statuses/seen", { ids }).then((data) => {
    const count = $("statuses-count");
    if (count) { count.textContent = data.new || ""; count.hidden = !data.new; }
  }).catch(() => { /* stays new: marked next time */ });
}
if (tab === "statuses") {
  if (document.visibilityState === "visible") markStatusesSeen();
  else document.addEventListener("visibilitychange", function once() {
    if (document.visibilityState !== "visible") return;
    document.removeEventListener("visibilitychange", once);
    markStatusesSeen();
  });
}
