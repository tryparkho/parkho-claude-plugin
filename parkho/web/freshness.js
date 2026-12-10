// "Updated Xm ago" at the right end of the header (#26). The page refreshes the store when it opens, every 5 minutes
// while it is open, and when this button is clicked; a refresh reads only new transcript lines (POST /api/refresh).
// After each refresh it fires `parkho:refreshed` on document (detail: {updated, fresh}); fresh is true only when the
// refresh read something new (the store's "changed" time moved). Filters handles it: it reloads the panes only when
// fresh or when the date range rolled over midnight, so a refresh with nothing new keeps the table where it was.
"use strict";

const Freshness = (() => {
  const EVERY_MS = 5 * 60_000;
  const button = document.createElement("button");
  button.type = "button";
  button.id = "updated";
  button.title = "Read new sessions now";
  document.getElementById("bar-tools").appendChild(button);   // last child: the right end, after range and filters
  const state = { updated: null, changed: null, busy: false };

  function ago(iso) {
    const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    return `${Math.floor(s / 86400)}d ago`;
  }

  function show() {
    if (state.busy) button.textContent = "Updating…";
    else button.textContent = state.updated ? `Updated ${ago(state.updated)}` : "Not read yet";
    button.setAttribute("aria-busy", String(state.busy));
    if (state.updated) button.title = `Last read ${new Date(state.updated).toLocaleString()}. Click to read new sessions now`;
  }

  async function refresh() {
    if (state.busy) return;
    state.busy = true;
    show();
    try {
      const res = await fetch("/api/refresh", { method: "POST" });
      const body = await res.json();
      if (!res.ok) throw new Error(body.error || "refresh failed");
      const fresh = body.changed !== state.changed;
      state.updated = body.updated;
      state.changed = body.changed;
      state.busy = false;
      show();
      document.dispatchEvent(new CustomEvent("parkho:refreshed", { detail: { updated: body.updated, fresh } }));
    } catch (e) {
      state.busy = false;
      show();
      button.title = `Could not read new sessions: ${e.message}. Click to try again`;
    }
  }

  button.addEventListener("click", refresh);
  setInterval(show, 30_000);
  setInterval(refresh, EVERY_MS);
  show();
  // The store's times as the page loaded them first, so the refresh on open reloads only when it reads something new
  fetch("/api/freshness").then((r) => r.json())
    .then((b) => { state.updated = state.updated || b.updated; state.changed = b.changed; show(); })
    .catch(() => {})
    .finally(refresh);
  return { refresh };
})();
