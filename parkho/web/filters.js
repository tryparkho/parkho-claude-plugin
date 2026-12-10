// The top bar's range picker and filter button. They scope the chart and the table alike: on every change the
// query {from, to, repo: [...], ...} goes to every listener (Filters.onChange), which reloads from the API.
// Filters: one per entry of KINDS, whose choices come from GET /api/filters under the same name; each chosen value
// shows as a removable chip. A later filter adds a KINDS entry here and a FILTERS entry in lib/dashboard.py.
"use strict";

const Filters = (() => {
  const KINDS = { repo: "Repo", model: "Model", work_type: "Work type" };   // query parameter -> menu label
  const PRESETS = [["7d", "Last 7 days"], ["30d", "Last 30 days"], ["quarter", "This quarter"],
                   ["last-quarter", "Last quarter"], ["all", "All time"], ["custom", "Custom dates"]];
  const state = { preset: "30d", from: null, to: null, chosen: {}, options: {}, firstDay: null };
  const listeners = [];

  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const parse = (s) => { const [y, m, d] = s.split("-").map(Number); return new Date(y, m - 1, d); };
  const short = (s) => parse(s).toLocaleDateString(undefined, { month: "short", day: "numeric",
                                                                 ...(parse(s).getFullYear() !== new Date().getFullYear() ? { year: "numeric" } : {}) });

  function el(tag, attrs = {}, text) {
    const e = document.createElement(tag);
    Object.entries(attrs).forEach(([k, v]) => (k === "className" ? (e.className = v) : e.setAttribute(k, v)));
    if (text !== undefined) e.textContent = text;
    return e;
  }

  // The preset's dates (local), today included.
  function presetRange(preset) {
    const today = new Date();
    const back = (n) => new Date(today.getFullYear(), today.getMonth(), today.getDate() - n);
    const q = Math.floor(today.getMonth() / 3);
    switch (preset) {
      case "7d": return [iso(back(6)), iso(today)];
      case "30d": return [iso(back(29)), iso(today)];
      case "quarter": return [iso(new Date(today.getFullYear(), q * 3, 1)), iso(today)];
      case "last-quarter": return [iso(new Date(today.getFullYear(), q * 3 - 3, 1)),
                                   iso(new Date(today.getFullYear(), q * 3, 0))];
      case "all": return [state.firstDay || iso(today), iso(today)];
      default: return [state.from, state.to];
    }
  }

  // ---- controls, built into #bar-tools (before anything else there)
  const tools = document.getElementById("bar-tools");
  const box = el("div", { className: "filters" });
  const chips = el("div", { className: "chips", id: "filter-chips" });
  const range = el("select", { id: "range", "aria-label": "Date range" });
  PRESETS.forEach(([v, label]) => range.appendChild(el("option", { value: v }, label)));
  range.value = state.preset;
  const span = el("span", { className: "range-dates", id: "range-dates" });
  const custom = el("span", { className: "custom-dates", hidden: "" });
  const fromInput = el("input", { type: "date", "aria-label": "From" });
  const toInput = el("input", { type: "date", "aria-label": "To" });
  custom.append(fromInput, el("span", {}, "to"), toInput);
  const button = el("button", { type: "button", id: "filter-button", "aria-haspopup": "true", "aria-expanded": "false" },
                    "Filter");
  const menu = el("div", { className: "menu", id: "filter-menu", hidden: "" });
  const wrap = el("div", { className: "menu-wrap" });
  wrap.append(button, menu);
  box.append(chips, range, span, custom, wrap);
  tools.prepend(box);

  function query() {
    const q = { from: state.from, to: state.to };
    Object.keys(KINDS).forEach((k) => { if ((state.chosen[k] || []).length) q[k] = state.chosen[k].slice(); });
    return q;
  }

  function changed() {
    span.textContent = state.preset === "custom" ? "" : `${short(state.from)} – ${short(state.to)}`;
    renderChips();
    const q = query();
    listeners.forEach((fn) => fn(q));
  }

  function setPreset(preset) {
    state.preset = preset;
    custom.hidden = preset !== "custom";
    if (preset === "custom") {
      fromInput.value = state.from; toInput.value = state.to;
      return;   // the dates stay until one is changed
    }
    [state.from, state.to] = presetRange(preset);
    changed();
  }

  function setCustom() {
    if (!fromInput.value || !toInput.value) return;
    let [a, b] = [fromInput.value, toInput.value];
    if (a > b) [a, b] = [b, a];
    state.from = a; state.to = b;
    changed();
  }

  function labelOf(kind, value) {
    const o = (state.options[kind] || []).find((x) => x.value === value);
    return o ? o.label : value;
  }

  function toggle(kind, value, on) {
    const list = state.chosen[kind] || (state.chosen[kind] = []);
    const i = list.indexOf(value);
    if (on && i < 0) list.push(value);
    if (!on && i >= 0) list.splice(i, 1);
    changed();
  }

  function renderChips() {
    chips.replaceChildren();
    Object.entries(KINDS).forEach(([kind, label]) => (state.chosen[kind] || []).forEach((value) => {
      const chip = el("span", { className: "chip", title: value });
      chip.appendChild(el("span", { className: "chip-kind" }, `${label}: `));
      chip.appendChild(document.createTextNode(labelOf(kind, value)));
      const x = el("button", { type: "button", "aria-label": `Remove ${label} ${labelOf(kind, value)}` }, "×");
      x.addEventListener("click", () => toggle(kind, value, false));
      chip.appendChild(x);
      chips.appendChild(chip);
    }));
  }

  // The menu: the filter kinds; choosing one lists its options as checkboxes (multi-select).
  function renderMenu(kind) {
    menu.replaceChildren();
    if (!kind) {
      Object.entries(KINDS).forEach(([k, label]) => {
        const b = el("button", { type: "button", className: "menu-item" }, label);
        b.addEventListener("click", () => renderMenu(k));
        menu.appendChild(b);
      });
      return;
    }
    const back = el("button", { type: "button", className: "menu-back" }, `‹ ${KINDS[kind]}`);
    back.addEventListener("click", () => renderMenu(null));
    menu.appendChild(back);
    const options = state.options[kind] || [];
    if (!options.length) menu.appendChild(el("p", { className: "note" }, "Nothing to choose yet."));
    options.forEach((o) => {
      const row = el("label", { className: "menu-option", title: o.value });
      const box = el("input", { type: "checkbox" });
      box.checked = (state.chosen[kind] || []).includes(o.value);
      box.addEventListener("change", () => toggle(kind, o.value, box.checked));
      row.append(box, el("span", {}, o.label), el("span", { className: "count" }, String(o.sessions)));
      menu.appendChild(row);
    });
  }

  function openMenu(open) {
    menu.hidden = !open;
    button.setAttribute("aria-expanded", String(open));
    if (open) renderMenu(Object.keys(KINDS).length === 1 ? Object.keys(KINDS)[0] : null);
  }

  button.addEventListener("click", () => openMenu(menu.hidden));
  document.addEventListener("click", (e) => { if (!wrap.contains(e.target)) openMenu(false); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") openMenu(false); });
  range.addEventListener("change", () => setPreset(range.value));
  fromInput.addEventListener("change", setCustom);
  toInput.addEventListener("change", setCustom);

  async function loadOptions() {
    try {
      const res = await fetch("/api/filters");
      if (!res.ok) return;
      const body = await res.json();
      state.firstDay = body.first_day;
      Object.keys(KINDS).forEach((k) => { state.options[k] = body[k] || []; });
      renderChips();
    } catch (e) { /* the table says when the server is gone */ }
  }

  [state.from, state.to] = presetRange(state.preset);
  span.textContent = `${short(state.from)} – ${short(state.to)}`;
  loadOptions().then(() => { if (state.preset === "all") setPreset("all"); });   // its start is known only now

  // After a refresh (freshness.js) the panes reload once, only when it read something new (a new session, repo or
  // earlier first day) or when the range moved: a preset ends today, so it rolls over at midnight.
  document.addEventListener("parkho:refreshed", async (e) => {
    const fresh = Boolean(e.detail && e.detail.fresh);
    if (fresh) await loadOptions();
    const [from, to] = presetRange(state.preset);   // custom: the dates stay
    const moved = from !== state.from || to !== state.to;
    [state.from, state.to] = [from, to];
    if (fresh || moved) changed();
  });

  // The range and chosen filters in words, for the chat's context chip: "Last 30 days · Repo: shop".
  function describe() {
    const preset = PRESETS.find(([v]) => v === state.preset);
    const parts = [state.preset === "custom" || !preset ? `${short(state.from)} – ${short(state.to)}` : preset[1]];
    Object.entries(KINDS).forEach(([kind, label]) => {
      const values = state.chosen[kind] || [];
      if (values.length) parts.push(`${label}: ${values.map((v) => labelOf(kind, v)).join(", ")}`);
    });
    return parts.join(" · ");
  }

  return {
    query,
    describe,
    // fn(query) runs now and on every change of range or filters.
    onChange(fn) { listeners.push(fn); fn(query()); },
  };
})();
