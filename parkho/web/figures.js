// Figures in chat answers (#28): the agent sends a spec (checked by the server, chat_tools.figure_spec) and this page
// draws it in its own style. Four types: bar (categories on one measure), line (a measure over time), table (sortable
// rows) and number (one headline figure). Everything is built with createElement / createElementNS and textContent:
// nothing from the spec is ever parsed as HTML. Colours are CSS variables (style.css), so light and dark both follow.
"use strict";

const Figures = (() => {
  const SVG = "http://www.w3.org/2000/svg";
  const SLOTS = 8;   // categorical colours, assigned in fixed order (--fig-1 … --fig-8)

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function svgEl(tag, attrs) {
    const e = document.createElementNS(SVG, tag);
    Object.entries(attrs).forEach(([k, v]) => e.setAttribute(k, v));
    return e;
  }

  // ---- numbers, by unit
  const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
  function money(n) {
    const a = Math.abs(n), sign = n < 0 ? "-" : "";
    if (a >= 1000) return `${sign}$${compact.format(a)}`;
    if (a >= 0.01) return `${sign}$${a.toFixed(2)}`;
    return a > 0 ? `${sign}<$0.01` : "$0";
  }
  function duration(s) {
    s = Math.round(s);
    if (Math.abs(s) < 60) return `${s}s`;
    const m = Math.round(s / 60);
    if (m < 60) return `${m}m`;
    const h = Math.floor(m / 60);
    return `${h}h ${String(m % 60).padStart(2, "0")}m`;
  }
  const FORMAT = {
    usd: money,
    count: (n) => n.toLocaleString(undefined, { maximumFractionDigits: 1 }),
    seconds: duration,
    percent: (n) => `${n.toLocaleString(undefined, { maximumFractionDigits: Math.abs(n) < 10 ? 1 : 0 })}%`,
    tokens: (n) => Math.abs(n) >= 10000 ? compact.format(n) : n.toLocaleString(),
  };
  const fmt = (unit, n) => (FORMAT[unit] || FORMAT.count)(n);
  const isDay = (s) => /^\d{4}-\d{2}-\d{2}$/.test(s);
  function dayLabel(s, long) {
    if (!isDay(s)) return s;
    const [y, m, d] = s.split("-").map(Number);
    return new Date(y, m - 1, d).toLocaleDateString(undefined, long ? { weekday: "short", month: "short", day: "numeric" }
                                                                      : { month: "short", day: "numeric" });
  }

  function card(title) {
    const box = el("figure", "fig");
    if (title) box.appendChild(el("figcaption", "fig-title", title));
    return box;
  }
  function tipFor(box) {
    const tip = el("div", "tip");
    tip.hidden = true;
    box.appendChild(tip);
    return tip;
  }

  // ---- bar: one row per category, the bar's length is its value; label inside, value at the right
  function bar(spec) {
    const box = card(spec.title);
    const rows = el("div", "fig-bars");
    const max = Math.max(...spec.bars.map((b) => b.value), 0) || 1;
    const total = spec.bars.reduce((s, b) => s + b.value, 0);
    spec.bars.forEach((b, i) => {
      const row = el("div", "fig-bar");
      row.style.setProperty("--c", `var(--fig-${(i % SLOTS) + 1})`);
      const track = el("div", "fig-bar-track");
      const fill = el("div", "fig-bar-fill");
      fill.style.width = `${(b.value / max) * 100}%`;
      track.append(fill, el("span", "fig-bar-label", b.label));
      row.append(track, el("span", "fig-bar-value", fmt(spec.unit, b.value)));
      if (total > 0 && spec.bars.length > 1) row.title = `${b.label}: ${fmt(spec.unit, b.value)} (${Math.round((b.value / total) * 100)}% of the total)`;
      rows.appendChild(row);
    });
    box.appendChild(rows);
    return box;
  }

  // ---- line: one measure over time; the y axis starts at 0, a crosshair and tooltip follow the pointer
  function line(spec) {
    const box = card(spec.title);
    const plot = el("div", "fig-plot");
    const axis = el("div", "axis");
    box.append(plot, axis);
    const tip = tipFor(plot);
    const H = 120, TOP = 8, pts = spec.points;
    const ys = pts.map((p) => p.y);
    const lo = Math.min(0, ...ys), hi = Math.max(0, ...ys);
    const span = hi - lo || 1;

    function draw() {
      plot.querySelector("svg")?.remove();
      axis.replaceChildren();
      const W = plot.clientWidth;
      if (!W) return;
      const x = (i) => (pts.length === 1 ? W / 2 : (i / (pts.length - 1)) * (W - 8) + 4);
      const y = (v) => TOP + (1 - (v - lo) / span) * (H - TOP - 1);
      const svg = svgEl("svg", { width: W, height: H, role: "img",
        "aria-label": `${spec.title}: from ${fmt(spec.unit, pts[0].y)} on ${dayLabel(pts[0].x)} to ` +
                      `${fmt(spec.unit, pts[pts.length - 1].y)} on ${dayLabel(pts[pts.length - 1].x)}` });
      // recessive grid: the zero line and the top value
      svg.appendChild(svgEl("line", { x1: 0, x2: W, y1: y(0) + 0.5, y2: y(0) + 0.5, class: "baseline" }));
      svg.appendChild(svgEl("line", { x1: 0, x2: W, y1: y(hi) + 0.5, y2: y(hi) + 0.5, class: "grid" }));
      const d = pts.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(p.y).toFixed(1)}`).join("");
      svg.appendChild(svgEl("path", { d: `${d}L${x(pts.length - 1).toFixed(1)},${y(lo)}L${x(0).toFixed(1)},${y(lo)}Z`,
                                      class: "area" }));
      svg.appendChild(svgEl("path", { d, class: "stroke" }));
      const cross = svgEl("line", { y1: 0, y2: H, class: "cross", visibility: "hidden" });
      const dot = svgEl("circle", { r: 4, class: "dot", visibility: "hidden" });
      svg.append(cross, dot);
      const top = el("span", "fig-ymax", fmt(spec.unit, hi));
      plot.append(svg);
      plot.querySelector(".fig-ymax")?.remove();
      if (hi > 0) { top.style.top = `${y(hi) - 16}px`; plot.appendChild(top); }
      svg.addEventListener("pointermove", (e) => {
        const r = svg.getBoundingClientRect();
        const i = Math.max(0, Math.min(pts.length - 1, Math.round(((e.clientX - r.left - 4) / (W - 8)) * (pts.length - 1))));
        const px = x(i);
        [["x1", px], ["x2", px]].forEach(([k, v]) => cross.setAttribute(k, v));
        dot.setAttribute("cx", px);
        dot.setAttribute("cy", y(pts[i].y));
        cross.setAttribute("visibility", "visible");
        dot.setAttribute("visibility", "visible");
        tip.textContent = `${dayLabel(pts[i].x, true)}: ${fmt(spec.unit, pts[i].y)}`;
        tip.hidden = false;
        tip.style.left = `${Math.min(Math.max(px, 60), W - 60)}px`;
      });
      svg.addEventListener("pointerleave", () => {
        cross.setAttribute("visibility", "hidden");
        dot.setAttribute("visibility", "hidden");
        tip.hidden = true;
      });
      // first and last labels along the bottom, and the middle one when there is room
      const marks = W >= 240 && pts.length >= 3 ? [0, Math.floor((pts.length - 1) / 2), pts.length - 1] : [0, pts.length - 1];
      marks.forEach((i, k) => {
        const s = el("span", k === 0 ? "first" : k === marks.length - 1 ? "last" : "", dayLabel(pts[i].x));
        s.style.left = `${(x(i) / W) * 100}%`;
        axis.appendChild(s);
      });
    }
    new ResizeObserver(draw).observe(plot);
    return box;
  }

  // ---- table: sortable by a click on a column header; numbers right-aligned in their unit
  function table(spec) {
    const box = card(spec.title);
    const wrap = el("div", "fig-table");
    const t = el("table");
    const head = el("tr");
    const body = el("tbody");
    let sort = { col: -1, dir: 1 };
    const cell = (v, col) => v === null || v === undefined ? el("td", "missing", "—")
      : col.unit ? el("td", "num", fmt(col.unit, v)) : el("td", typeof v === "number" ? "num" : "", String(v));
    function fill() {
      const rows = spec.rows.map((r, i) => [r, i]);
      if (sort.col >= 0) {
        rows.sort(([a, i], [b, j]) => {
          const x = a[sort.col], y = b[sort.col];
          if (x === null || x === undefined) return (y === null || y === undefined) ? i - j : 1;   // blanks last
          if (y === null || y === undefined) return -1;
          const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
          return c * sort.dir || i - j;
        });
      }
      body.replaceChildren(...rows.map(([r]) => {
        const tr = el("tr");
        r.forEach((v, c) => tr.appendChild(cell(v, spec.columns[c])));
        return tr;
      }));
      head.querySelectorAll("th").forEach((th, c) => {
        if (c === sort.col) th.setAttribute("aria-sort", sort.dir > 0 ? "ascending" : "descending");
        else th.removeAttribute("aria-sort");
      });
    }
    spec.columns.forEach((col, c) => {
      const th = el("th", col.unit ? "num" : "", col.label);
      th.addEventListener("click", () => {
        // numbers sort largest first on the first click, text A to Z
        sort = sort.col === c ? { col: c, dir: -sort.dir } : { col: c, dir: col.unit ? -1 : 1 };
        fill();
      });
      head.appendChild(th);
    });
    const thead = el("thead");
    thead.appendChild(head);
    t.append(thead, body);
    wrap.appendChild(t);
    box.appendChild(wrap);
    if (!spec.rows.length) box.appendChild(el("p", "note", "No rows."));
    fill();
    return box;
  }

  // ---- number: one headline figure with its label
  function number(spec) {
    const box = card(null);
    box.classList.add("fig-number");
    box.append(el("div", "fig-number-label", spec.label), el("div", "fig-number-value", fmt(spec.unit, spec.value)));
    if (spec.note) box.appendChild(el("div", "fig-number-note", spec.note));
    return box;
  }

  const DRAW = { bar, line, table, number };
  // A figure's element, or null for a type this page does not know.
  function draw(spec) {
    const f = spec && DRAW[spec.type];
    if (!f) return null;
    try { return f(spec); } catch (e) { return null; }
  }
  return { draw };
})();
