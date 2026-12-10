// The daily chart above the table: Sessions, Cost or Active per day from GET /api/daily, one column per day with its
// real value (no smoothing), the range total above it and the day's value on hover. Same range and filters as the
// table, so the total is the table's sum.
"use strict";

const Overview = (() => {
  const root = document.getElementById("overview");
  const METRICS = [["sessions", "Sessions"], ["cost", "Cost"], ["active", "Active"]];
  const state = { metric: "sessions", query: {}, generation: 0, data: null };
  const SVG = "http://www.w3.org/2000/svg";
  const H = 120, PAD_TOP = 6;

  const money = (n) => n >= 100 ? `$${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
    : n >= 0.01 ? `$${n.toFixed(2)}` : n > 0 ? "<$0.01" : "$0";
  function duration(s) {
    if (s < 60) return `${s}s`;
    const m = Math.round(s / 60);
    if (m < 60) return `${m}m`;
    const h = Math.floor(m / 60);
    return `${h}h ${String(m % 60).padStart(2, "0")}m`;
  }
  const plural = (n, one, many) => `${n.toLocaleString()} ${n === 1 ? one : many}`;
  const fmt = { sessions: (n) => plural(n, "session", "sessions"), cost: money, active: (n) => `${duration(n)} active` };
  const dayLabel = (s) => { const [y, m, d] = s.split("-").map(Number);
    return new Date(y, m - 1, d).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" }); };
  const axisLabel = (s) => { const [y, m, d] = s.split("-").map(Number);
    return new Date(y, m - 1, d).toLocaleDateString(undefined, { month: "short", day: "numeric" }); };

  // ---- frame
  const head = document.createElement("div");
  head.className = "overview-head";
  const total = document.createElement("div");
  total.className = "overview-total";
  total.id = "overview-total";
  const toggle = document.createElement("div");
  toggle.className = "switch";
  toggle.setAttribute("role", "group");
  toggle.setAttribute("aria-label", "Chart shows");
  METRICS.forEach(([key, label]) => {
    const b = document.createElement("button");
    b.type = "button";
    b.dataset.metric = key;
    b.textContent = label;
    if (key === "active") b.title = "Active time: the gaps between a session's records within each prompt's turn, " +
      "a gap over 5 minutes counting as 5 minutes; time waiting for your next prompt is not counted";
    if (key === "cost") b.title = "Estimated at API prices; your plan bills differently";
    b.addEventListener("click", () => { state.metric = key; load(); });
    toggle.appendChild(b);
  });
  head.append(total, toggle);
  const plot = document.createElement("div");
  plot.className = "plot";
  const tip = document.createElement("div");
  tip.className = "tip";
  tip.hidden = true;
  const axis = document.createElement("div");
  axis.className = "axis";
  root.classList.add("card");
  root.append(head, plot, axis);
  plot.appendChild(tip);

  function draw() {
    const body = state.data;
    plot.querySelector("svg")?.remove();
    axis.replaceChildren();
    if (!body) return;
    total.textContent = fmt[state.metric](body.total);
    const days = body.days;
    const W = Math.max(plot.clientWidth, 100);
    const max = Math.max(...days.map((d) => d.value), 0) || 1;
    const step = W / days.length;
    const gap = step >= 6 ? 2 : 0;
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("width", W);
    svg.setAttribute("height", H);
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `${fmt[state.metric](body.total)} from ${body.from} to ${body.to}`);
    const base = document.createElementNS(SVG, "line");
    Object.entries({ x1: 0, x2: W, y1: H - 0.5, y2: H - 0.5, class: "baseline" }).forEach(([k, v]) => base.setAttribute(k, v));
    svg.appendChild(base);
    days.forEach((d, i) => {
      const h = d.value > 0 ? Math.max(2, (d.value / max) * (H - PAD_TOP)) : 0;
      const g = document.createElementNS(SVG, "g");
      const hit = document.createElementNS(SVG, "rect");      // the whole column is the hover target
      Object.entries({ x: i * step, y: 0, width: step, height: H, class: "hit" }).forEach(([k, v]) => hit.setAttribute(k, v));
      g.appendChild(hit);
      if (h) {
        const bar = document.createElementNS(SVG, "rect");
        const w = Math.max(1, step - gap);
        Object.entries({ x: i * step + gap / 2, y: H - h, width: w, height: h, rx: Math.min(2, w / 2), class: "col" })
          .forEach(([k, v]) => bar.setAttribute(k, v));
        g.appendChild(bar);
      }
      g.addEventListener("pointerenter", () => {
        g.classList.add("on");
        tip.textContent = `${dayLabel(d.day)}: ${fmt[state.metric](d.value)}`;
        tip.hidden = false;
        const x = i * step + step / 2;
        tip.style.left = `${Math.min(Math.max(x, 60), W - 60)}px`;
      });
      g.addEventListener("pointerleave", () => { g.classList.remove("on"); tip.hidden = true; });
      svg.appendChild(g);
    });
    plot.appendChild(svg);
    // About five date labels along the bottom: first, last and evenly between.
    const n = days.length, marks = Math.min(n, 5);
    for (let k = 0; k < marks; k++) {
      const i = marks === 1 ? 0 : Math.round((k * (n - 1)) / (marks - 1));
      const s = document.createElement("span");
      s.textContent = axisLabel(days[i].day);
      s.style.left = `${((i + 0.5) / n) * 100}%`;
      if (k === 0) s.className = "first";
      if (k === marks - 1 && marks > 1) s.className = "last";
      axis.appendChild(s);
    }
  }

  async function load() {
    toggle.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.metric === state.metric)));
    const generation = ++state.generation;
    const params = new URLSearchParams();
    Object.entries({ ...state.query, metric: state.metric }).forEach(([k, v]) =>
      (Array.isArray(v) ? v : [v]).forEach((x) => { if (x !== null && x !== undefined) params.append(k, x); }));
    root.classList.add("loading");
    try {
      const res = await fetch(`/api/daily?${params}`);
      const body = await res.json();
      if (generation !== state.generation) return;
      state.data = res.ok ? body : null;
      if (!res.ok) total.textContent = body.error || "";
      draw();
    } catch (e) {
      if (generation === state.generation) { state.data = null; draw(); }
    } finally {
      if (generation === state.generation) root.classList.remove("loading");
    }
  }

  new ResizeObserver(() => draw()).observe(plot);
  document.addEventListener("parkho:refreshed", () => load());   // #26: new sessions were read into the store
  return { setQuery(q) { state.query = q; load(); }, reload: load };
})();
