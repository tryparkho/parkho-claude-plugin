// The sessions table: one row per Session from GET /api/sessions, sorted by the server, more rows on scroll.
// The page does no counting: every figure comes from the API.
"use strict";

const Sessions = (() => {
  const rows = document.getElementById("session-rows");
  const note = document.getElementById("sessions-note");
  const more = document.getElementById("sessions-more");
  const headers = document.querySelectorAll("#sessions th[data-sort]");
  const state = { sort: "started", order: "desc", next: 0, loading: false, generation: 0, query: {} };

  const money = (n) => n >= 100 ? `$${Math.round(n).toLocaleString()}` : n >= 0.01 ? `$${n.toFixed(2)}`
    : n > 0 ? "<$0.01" : "$0";
  const count = (n) => n >= 1e9 ? `${(n / 1e9).toFixed(1)}B` : n >= 1e6 ? `${(n / 1e6).toFixed(1)}M`
    : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : String(n);
  const whole = (n) => n.toLocaleString();
  function duration(s) {
    if (s < 60) return `${s}s`;
    const m = Math.round(s / 60);
    if (m < 60) return `${m}m`;
    return `${(m / 60).toFixed(1)}h`;
  }
  const span = (a, b) => {
    const start = new Date(a), end = new Date(b || a);
    const sameDay = start.toDateString() === end.toDateString();
    return `${start.toLocaleString()} to ${sameDay ? end.toLocaleTimeString() : end.toLocaleString()}`;
  };

  function ago(iso) {
    const s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    if (s < 86400 * 30) return `${Math.floor(s / 86400)}d ago`;
    return new Date(iso).toLocaleDateString();
  }

  function cell(text, cls, title) {
    const td = document.createElement("td");
    if (cls) td.className = cls;
    if (title) td.title = title;
    td.textContent = text;
    return td;
  }

  // The first pull request the session opened as a link, then "+N" for the others (all listed on hover).
  function prs(list) {
    const td = cell("", "col-prs");
    if (!list.length) return td;
    const link = document.createElement("a");
    link.href = list[0].url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = `#${list[0].number}`;
    td.appendChild(link);
    if (list.length > 1) {
      const plus = document.createElement("span");
      plus.className = "more-prs";
      plus.textContent = ` +${list.length - 1}`;
      td.appendChild(plus);
    }
    td.title = list.map((p) => `${p.repo}#${p.number}`).join("\n");
    return td;
  }

  // Work type (lib/work_type.py): the main type's icon, then "+1" when there is a second; hover names them.
  const WORK_TYPES = { code_change: ["</>", "Code change"], testing: ["✓", "Testing"],
                       documentation: ["¶", "Documentation"], code_review: ["±", "Code review"],
                       question: ["?", "Question"], other: ["·", "Other"] };
  function workTypes(list) {
    const td = cell("", "col-work");
    if (!list.length) return td;
    const [icon] = WORK_TYPES[list[0]] || ["·"];
    const main = document.createElement("span");
    main.className = "work-icon";
    main.textContent = icon;
    td.appendChild(main);
    if (list.length > 1) {
      const plus = document.createElement("span");
      plus.className = "more-work";
      plus.textContent = ` +${list.length - 1}`;
      td.appendChild(plus);
    }
    td.title = list.map((t) => (WORK_TYPES[t] || [null, t])[1]).join("\n");
    td.setAttribute("aria-label", td.title.replace(/\n/g, ", "));
    return td;
  }

  // Where the session ran, from its entrypoint: a small mark before the model, named on hover.
  function where(entrypoint) {
    const e = entrypoint || "";
    const [mark, name] = e === "cli" ? [">_", "Claude Code in a terminal (CLI)"]
      : e.includes("desktop") ? ["▭", "Claude desktop app"]
      : e.startsWith("sdk") ? ["{}", `Agent SDK (${e})`]
      : e ? ["·", e] : ["·", "Not recorded"];
    const span = document.createElement("span");
    span.className = "where";
    span.textContent = mark;
    span.title = `Ran in: ${name}`;
    return span;
  }

  const modelName = (id) => id.replace(/^claude-/, "").replace(/-\d{8}$/, "");

  // The model with the most estimated cost, then "+N" for the others (subagents, switches); hover lists each.
  function models(s) {
    const td = cell("", "col-model");
    td.appendChild(where(s.entrypoint));
    const list = s.models || [];
    if (!list.length) return td;
    td.appendChild(document.createTextNode(modelName(list[0].model)));
    if (list.length > 1) {
      const plus = document.createElement("span");
      plus.className = "more-models";
      plus.textContent = ` +${list.length - 1}`;
      td.appendChild(plus);
    }
    td.title = list.map((m) => `${m.model}  ${money(m.cost_usd)}` +
      (m.unpriced_tokens ? ` + ${whole(m.unpriced_tokens)} unpriced tokens` : "")).join("\n");
    return td;
  }

  function row(s) {
    const tr = document.createElement("tr");
    tr.dataset.sessionId = s.session_id;
    const title = cell(s.title || "Untitled session", "col-title" + (s.title ? "" : " untitled"), s.title || "");
    tr.appendChild(title);
    tr.appendChild(models(s));
    tr.appendChild(workTypes(s.work_types || []));

    const cost = cell(money(s.cost_usd), "num");
    if (s.partly_unpriced) {
      const plus = document.createElement("span");
      plus.className = "plus";
      plus.textContent = "+";
      cost.appendChild(plus);
      cost.title = `${whole(s.unpriced_tokens)} tokens have no API price (fast mode or an unknown model) ` +
        "and are not in this cost";
    }
    tr.appendChild(cost);

    const t = s.tokens;
    tr.appendChild(cell(count(t.total), "num",
      `Input ${whole(t.input)}\nCache writes ${whole(t.cache_write)}\nCache reads ${whole(t.cache_read)}\n` +
      `Output ${whole(t.output)}`));
    tr.appendChild(prs(s.prs || []));
    tr.appendChild(cell(duration(s.active_s), "num", span(s.started, s.ended)));
    tr.appendChild(cell(ago(s.started), "num", new Date(s.started).toLocaleString()));
    return tr;
  }

  async function load() {
    if (state.loading || state.next === null) return;
    state.loading = true;
    const generation = state.generation;
    const params = new URLSearchParams();
    Object.entries({ ...state.query, sort: state.sort, order: state.order, offset: state.next, limit: 50 })
      .forEach(([k, v]) => (Array.isArray(v) ? v : [v]).forEach((x) => {   // a filter's values repeat: repo=a&repo=b
        if (x !== null && x !== undefined) params.append(k, x);
      }));
    try {
      const res = await fetch(`/api/sessions?${params}`);
      const body = await res.json();
      if (generation !== state.generation) return;   // a newer sort or range replaced this one
      if (!res.ok) { note.textContent = body.error || "Could not load sessions."; state.next = null; return; }
      body.sessions.forEach((s) => rows.appendChild(row(s)));
      state.next = body.next_offset;
      note.textContent = body.total === 0 ? "No sessions in this range." : "";
    } catch (e) {
      note.textContent = "The dashboard server stopped. Run /parkho:dashboard again.";
      state.next = null;
    } finally {
      if (generation === state.generation) state.loading = false;
    }
    if (state.next !== null && more.getBoundingClientRect().top < window.innerHeight + 200) load();
  }

  function reload() {
    state.generation += 1;
    state.next = 0;
    state.loading = false;
    rows.replaceChildren();
    headers.forEach((th) => {
      if (th.dataset.sort === state.sort) th.setAttribute("aria-sort", state.order === "desc" ? "descending" : "ascending");
      else th.removeAttribute("aria-sort");
    });
    load();
  }

  headers.forEach((th) => th.addEventListener("click", () => {
    const key = th.dataset.sort;
    if (state.sort === key) state.order = state.order === "desc" ? "asc" : "desc";
    else { state.sort = key; state.order = key === "title" ? "asc" : "desc"; }
    reload();
  }));

  new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) load(); },
                           { root: document.getElementById("dashboard"), rootMargin: "200px" }).observe(more);

  // Keep the server up while the page is open (it stops after an hour with no request).
  setInterval(() => fetch("/api/health").catch(() => {}), 60_000);

  reload();
  // Later tickets set the range and filters here (from, to, repo, ...), then reload.
  return { setQuery(q) { state.query = q; reload(); }, reload };
})();
