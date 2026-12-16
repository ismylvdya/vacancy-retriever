"use strict";

/* The page shell: the app bar (undo / redo, settings, debug, sidebar), the compact title that
   replaces the big one once it scrolls away, sticky offsets, and the Apply sidebar. */

/* ---------- sticky offsets: the app bar, then the tab bar, then sub-tabs + filters, then a group heading ---------- */
function measureSticky() {
  const height = (node) => (node ? node.getBoundingClientRect().height : 0);  // fractional: no sliver shows through
  const root = document.documentElement.style;
  root.setProperty("--top-h", `${height($("appbar")) + height(document.querySelector(".top"))}px`);
  root.setProperty("--sub-h", `${height(document.querySelector(".subbar"))}px`);
}
if (window.ResizeObserver) {
  const observer = new ResizeObserver(measureSticky);
  document.querySelectorAll("#appbar, .top, .subbar").forEach((node) => observer.observe(node));
}
measureSticky();

/* Wide tables: titles and rows are separate boxes (so the titles stick with plain CSS); they scroll sideways together. */
document.querySelectorAll("[data-hsync]").forEach((box) => {
  box.addEventListener("scroll", () => {
    document.querySelectorAll(`[data-hsync="${box.dataset.hsync}"]`).forEach((other) => {
      if (other !== box && other.scrollLeft !== box.scrollLeft) other.scrollLeft = box.scrollLeft;
    });
  }, { passive: true });
});

/* A group's rounded bottom has reached its stuck head and pushes it up: the line under the head goes while it does. */
(() => {
  let queued = false;
  const update = () => {
    queued = false;
    document.querySelectorAll(".group > .card-head").forEach((head) => {
      const stuckAt = parseFloat(getComputedStyle(head).top) || 0;
      head.parentElement.classList.toggle("head-pushed", head.getBoundingClientRect().top < stuckAt - 0.5);
    });
  };
  const schedule = () => { if (!queued) { queued = true; requestAnimationFrame(update); } };
  window.addEventListener("scroll", schedule, { passive: true });
  window.addEventListener("resize", update);
  // a row leaving or coming back (Undo) moves the heads without any scroll
  document.querySelectorAll(".group-body").forEach((body) => new MutationObserver(schedule).observe(body, { childList: true }));
  update();
})();

/* ---------- the compact title appears in the app bar once the big one has gone under the bars ---------- */
(() => {
  const big = $("app-title");
  if (!big) return;
  let queued = false;
  const update = () => {
    queued = false;
    const covered = big.getBoundingClientRect().bottom <= parseFloat(getComputedStyle(document.documentElement)
      .getPropertyValue("--top-h") || "0");
    document.body.classList.toggle("title-compact", covered);
  };
  window.addEventListener("scroll", () => { if (!queued) { queued = true; requestAnimationFrame(update); } }, { passive: true });
  window.addEventListener("resize", update);
  update();
})();

/* ---------- settings: the gear swaps the whole page for the settings screen (settings.js) ---------- */
let scrollBeforeSettings = 0;
function setSettingsOpen(open) {
  if (open) scrollBeforeSettings = window.scrollY;
  document.body.classList.toggle("settings-open", open);
  $("settings-btn").setAttribute("aria-pressed", String(open));
  $("settings").hidden = !open;
  window.scrollTo(0, open ? 0 : scrollBeforeSettings);
  if (open) window.Settings.show(); else window.Settings.closed();
}
$("settings-btn").addEventListener("click", () => setSettingsOpen(!document.body.classList.contains("settings-open")));

/* ---------- Apply sidebar: ▶ puts a vacancy into the purgatory; Generate makes the note and what is checked (CV, letter).
   Sections and their order come from the server (views.SIDEBAR_SECTIONS). ---------- */
const applySidebar = $("apply-sidebar");
let applyTimer = null;
let applyRefresh = 0;
let applyItems = 0;
let applyCurrent = 0;  // rows of the current session's sections: the number on the sidebar button
const dismissedApplications = new Set(JSON.parse(store.get(UI.storage.sidebarDismissed, "[]")));

function applicationRow(item, number) {
  const li = el("li", `app-item app-${item.state} app-kind-${item.kind}`);
  li.dataset.id = item.id;
  const head = el("div", "app-head");
  if (item.active) head.append(el("span", "spinner"));
  if (number !== undefined) head.append(el("span", "app-number", `${number}.`));
  const title = el(item.card_url ? "a" : "b", "app-item-title", item.title);
  if (item.card_url) {
    title.href = item.card_url;
    title.title = "Open this vacancy's card";
  }
  head.append(title);
  li.append(head);
  const generated = item.section === "generated";
  const back = el("button", generated ? "btn small app-return app-dismiss" : "btn small app-return",
    generated ? "×" : "Return to feed");
  back.type = "button";
  if (generated) {
    back.setAttribute("aria-label", "Hide from sidebar");
    back.addEventListener("click", () => {
      dismissedApplications.add(item.id);
      store.set(UI.storage.sidebarDismissed, JSON.stringify([...dismissedApplications]));
      li.remove();
      refreshApplications();
    });
  } else {
    back.addEventListener("click", () => setVacancyStatus(String(item.vacancy_id), item.vacancy_status, "new", item.title));
  }
  li.append(back);
  if (item.employer || item.sources.length) {
    const meta = el("div", "app-employer");
    if (item.employer) meta.append(item.employer);
    if (item.employer && item.sources.length) {
      const separator = el("span", "", "\u00a0•\u00a0");
      separator.setAttribute("aria-hidden", "true");
      meta.append(separator);
    }
    for (const [index, source] of item.sources.entries()) {
      const link = el("a", `src src-${source.kind} src-from-${source.source_id}`);
      Object.assign(link, { href: source.url, target: "_blank", rel: "noopener noreferrer", title: source.name });
      link.setAttribute("aria-label", source.name);
      const icon = el("span", "src-ico");
      const image = el("img");
      Object.assign(image, { src: `/icons/${source.icon || source.source_id}`, alt: "", loading: "lazy" });
      icon.append(image);
      link.append(icon);
      if (index > 0) meta.append(" ");
      if (source.google_url) {
        const pair = el("span", "source-pair");
        const search = el("a", "src src-google-search");
        const label = "Search for the original vacancy on Google";
        Object.assign(search, { href: source.google_url, target: "_blank", rel: "noopener noreferrer", title: label });
        search.setAttribute("aria-label", label);
        const searchIcon = el("span", "src-ico");
        const google = el("img");
        Object.assign(google, { src: "/static/icons/google.png", alt: "", loading: "lazy" });
        searchIcon.append(google);
        search.append(searchIcon);
        pair.append(link, search);
        meta.append(pair);
      } else {
        meta.append(link);
      }
    }
    li.append(meta);
  }
  li.append(el("div", "app-status", item.status));
  if (item.error) li.append(el("div", "app-error", item.error));
  if (item.warning) li.append(el("div", "app-warning", item.warning));
  const actions = el("div", "app-actions");
  const button = (action, label) => {
    const b = el("button", "btn small", label);
    b.type = "button";
    b.dataset.app = action;
    actions.append(b);
  };
  if (item.draft) li.append(generateChoice(item));
  if (item.has_pdf) button("reveal", "PDF");
  if (item.pdf_removed) button("retry", "Rebuild PDF");
  if (item.has_letter) button("letter", "Cover letter");
  if (item.note_url) button("obsidian", "Obsidian");
  if (item.active) button("stop", "Stop");
  if (["failed", "waiting", "cancelled"].includes(item.state)) button("retry", "Retry");
  if (actions.children.length) li.append(actions);
  return li;
}

/* Purgatory: «Generate Obsidian note» always makes the note, plus the CV and the cover letter if checked. The letter
   carries the CV's link, so it is off and unavailable while the CV is off; hands-on work has no CV, only the letter. */
function generateChoice(item) {
  const box = el("div", "app-generate");
  const inputs = {};
  const key = `vr-draft-choice:${item.vacancy_id}:${item.id}:${item.generation}`;
  box.dataset.choiceKey = key;
  let saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(key)); } catch (e) { /* storage unavailable */ }
  const option = (name, label, checked) => {
    const line = el("label", "app-option");
    const input = el("input");
    Object.assign(input, { type: "checkbox", name, checked });
    inputs[name] = input;
    line.append(input, document.createTextNode(` ${label}`));
    return line;
  };
  const generate = el("button", "btn small primary", "Generate Obsidian note");
  Object.assign(generate, { type: "button" });
  generate.dataset.app = "generate";
  if (!item.manual) box.append(option("cv", "CV", saved?.cv ?? item.with_cv));
  box.append(option("letter", "Cover letter", saved?.letter ?? item.with_letter), generate);
  const sync = () => {
    if (inputs.cv) {
      inputs.letter.disabled = !inputs.cv.checked;
      if (!inputs.cv.checked) inputs.letter.checked = false;
      inputs.letter.parentElement.classList.toggle("is-disabled", inputs.letter.disabled);
    }
  };
  box.addEventListener("change", () => {
    sync();
    try {
      sessionStorage.setItem(key, JSON.stringify({ cv: inputs.cv?.checked, letter: inputs.letter.checked }));
    } catch (e) { /* storage unavailable */ }
  });
  sync();
  return box;
}

function sidebarOpen() {
  const saved = store.get(UI.storage.sidebarOpen);
  return saved === null ? applyItems > 0 : saved === "1";
}

function layoutSidebar() {
  if (!applySidebar) return;
  const open = sidebarOpen();
  applySidebar.hidden = !open;
  document.body.classList.toggle("with-sidebar", open);
  $("sidebar-btn").setAttribute("aria-pressed", String(open));
  $("apply-count").textContent = applyCurrent || "";  // only the current session (user, 18.11.2026)
  $("apply-count").hidden = !applyCurrent;
  $("apply-empty").hidden = applyItems > 0;
  measureSticky();
}

async function refreshApplications() {
  if (!applySidebar) return;
  clearTimeout(applyTimer);
  const refresh = ++applyRefresh;
  try {
    const data = await api("GET", "/api/applications");
    if (refresh !== applyRefresh) return;
    const sections = data.sections.map((section) => section.key === "generated" ? {
      ...section, items: section.items.filter((item) => !dismissedApplications.has(item.id)),
    } : section).filter((section) => section.items.length);
    const items = sections.flatMap((section) => section.items);
    applyItems = items.length;
    applyCurrent = sections.filter((section) => section.current).reduce((n, section) => n + section.items.length, 0);
    $("apply-list").replaceChildren(...sections.flatMap((section) => {
      const heading = el("li", `app-section app-section-${section.key}`, section.title);
      heading.append(el("span", "count app-section-count", `(${section.items.length})`));
      return [heading, ...section.items.map((item, index) => applicationRow(item, section.items.length - index))];
    }));
    layoutSidebar();
    applyTimer = setTimeout(refreshApplications,
      items.some((item) => item.active) ? UI.applications.activeMs : UI.applications.idleMs);
  } catch (e) {
    if (refresh === applyRefresh) applyTimer = setTimeout(refreshApplications, UI.applications.retryMs);
  }
}

if (applySidebar) {
  $("sidebar-btn").addEventListener("click", () => {
    store.set(UI.storage.sidebarOpen, sidebarOpen() ? "0" : "1");
    layoutSidebar();
  });
  $("apply-list").addEventListener("click", async (event) => {
    const control = event.target.closest("[data-app]");
    if (!control) return;
    const id = control.closest(".app-item").dataset.id;
    const action = control.dataset.app;
    try {
      if (action === "letter") {
        await api("POST", `/api/applications/${id}/letter/copy`);
        toast("Cover letter copied");
        return;
      }
      if (action === "generate") {
        const row = control.closest(".app-item");
        const checked = (name) => !!row.querySelector(`input[name="${name}"]:checked`);
        await api("POST", `/api/applications/${id}/generate`, { cv: checked("cv"), letter: checked("letter") });
        try { sessionStorage.removeItem(control.parentElement.dataset.choiceKey); } catch (e) { /* storage unavailable */ }
        refreshApplications();
        return;
      }
      await api("POST", `/api/applications/${id}/${action}`);
      if (action === "obsidian") return;
      if (action === "reveal") {
        toast("PDF filename copied");
        return;
      }
      if (action === "retry") toast("Continuing from where it stopped");
      if (action === "stop") toast("Stopped — what is made stays; Retry continues");
    } catch (e) { toast(e.message); }
    refreshApplications();
  });
  layoutSidebar();
  refreshApplications();
  setupManualVacancy();
}

/* «+ Add vacancy»: a vacancy the user found himself. Generate there = the same pipeline and sidebar row (spinner,
   Stop, Retry) as Generate in the purgatory; the window closes, the row shows the progress. Esc, ×, Cancel or Back
   close it (user, 20.11.2026). */
function setupManualVacancy() {
  const dialog = $("manual-dialog");
  const form = $("manual-form");
  if (!dialog || !$("add-vacancy")) return;
  const cv = form.querySelector('input[name="cv"]');
  const letter = form.querySelector('input[name="letter"]');
  const pdfButton = $("manual-pdf-file");
  const removePdf = $("manual-pdf-remove");
  const letterText = $("manual-letter-text");
  const error = $("manual-error");
  let pdf = null;
  let busy = false;
  const showError = (e) => {
    error.textContent = e.message;
    error.hidden = false;
  };

  // Generate only when the title, the link and the description are filled (user, 20.11.2026)
  const required = ["manual-title", "manual-url", "manual-text"].map((id) => $(id));
  const ready = () => {
    $("manual-submit").disabled = busy || !required.every((input) => input.value.trim())
      || !/^https?:\/\/\S+$/.test($("manual-url").value.trim());
  };
  const sync = () => {
    pdfButton.disabled = cv.checked || busy;
    letterText.disabled = letter.checked;
    removePdf.hidden = !pdf;
    removePdf.disabled = pdfButton.disabled;
    $("manual-pdf-name").textContent = pdf?.name || "Choose";
    pdfButton.title = pdf?.name || "Choose a CV PDF";
    pdfButton.setAttribute("aria-label", pdf ? `Show ${pdf.name} in Finder` : "Choose a CV PDF");
    ready();
  };
  const clearPdf = () => {
    if (pdf) api("DELETE", `/api/applications/manual/cv/${pdf.token}`).catch(() => {});
    pdf = null;
    sync();
  };
  cv.addEventListener("change", sync);
  letter.addEventListener("change", sync);
  removePdf.addEventListener("click", () => { clearPdf(); pdfButton.focus(); });
  pdfButton.addEventListener("click", async () => {
    error.hidden = true;
    busy = true;
    sync();
    try {
      if (pdf) {
        await api("POST", `/api/applications/manual/cv/${pdf.token}/reveal`);
        return;
      }
      const { file } = await api("POST", "/api/applications/manual/cv");
      if (file && dialog.open) pdf = file;
      else if (file) await api("DELETE", `/api/applications/manual/cv/${file.token}`);
    } catch (e) {
      showError(e);
    } finally {
      busy = false;
      sync();
    }
  });
  required.forEach((input) => input.addEventListener("input", ready));
  let pushed = false;
  const open = () => {
    error.hidden = true;
    dialog.showModal();
    ready();
    $("manual-title").focus();
    window.history.pushState({ manual: true }, "");
    pushed = true;
  };
  dialog.addEventListener("close", () => {
    if (pushed) { pushed = false; window.history.back(); }
  });
  window.addEventListener("popstate", () => {
    if (dialog.open) { pushed = false; dialog.close(); }
  });
  $("add-vacancy").addEventListener("click", open);
  $("manual-text").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) form.requestSubmit($("manual-submit"));
  });
  form.addEventListener("submit", async (event) => {
    if (event.submitter && event.submitter.value === "cancel") return;
    event.preventDefault();
    const button = $("manual-submit");
    if (button.disabled) return;
    busy = true;
    sync();
    error.hidden = true;
    try {
      await api("POST", "/api/applications/manual", {
        title: $("manual-title").value.trim(), company: $("manual-company").value.trim(),
        url: $("manual-url").value.trim(), description: $("manual-text").value, cv: cv.checked, letter: letter.checked,
        pdf_token: cv.checked ? null : pdf?.token,
        cover_letter: letter.checked ? null : letterText.value,
      });
      form.reset();
      clearPdf();
      dialog.close();
      store.set(UI.storage.sidebarOpen, "1");
      toast("Added — the progress is in the sidebar");
      refreshApplications();
    } catch (e) {
      showError(e);
    } finally {
      busy = false;
      sync();
    }
  });
  sync();
}
