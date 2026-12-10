// The chat pane (right): questions about the user's sessions, answered by a Claude Code agent on their plan (#27).
// The server keeps the current chat (GET /api/chat), so a reload shows it again. An answer streams from
// POST /api/chat as JSON lines: text pieces, tool calls, an error, then "done" with the seconds it took.
// A "recommendation" event (#30) is shown after the text as its own block. Kinds this page does not know are ignored.
// Text always goes in via textContent.
"use strict";

const Chat = (() => {
  const app = document.getElementById("app");
  const pane = document.getElementById("chat");
  const list = document.getElementById("chat-messages");
  const form = document.getElementById("chat-form");
  const input = document.getElementById("chat-input");
  const send = document.getElementById("chat-send");
  const newChat = document.getElementById("chat-new");
  const EMPTY = "Ask about your sessions: what you spent, which work costs the most, where Claude struggles.";
  const MIN_W = 280, MAX_W = 720, DEFAULT_W = 360, RAIL_W = 44;
  let busy = false;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  function scrollDown() { list.scrollTop = list.scrollHeight; }

  function placeholder() {
    if (!list.querySelector(".msg-user, .msg-agent")) list.replaceChildren(el("p", "note", EMPTY));
  }

  function addUser(text) {
    list.querySelector(".note")?.remove();
    list.appendChild(el("div", "msg-user", text));
  }

  // The answer's Recommendation: a fix Parkho found (its title, estimated saving and the command to run), or advice
  // labelled general advice.
  function recommendation(rec) {
    const box = el("div", `msg-rec ${rec.kind === "fix" ? "rec-fix" : "rec-general"}`);
    box.append(el("div", "rec-head", "Recommendation"), el("div", "rec-label", rec.label || ""),
               el("div", "rec-text", rec.text || ""));
    const f = rec.fix;
    if (f) {
      const card = el("div", "rec-card");
      card.appendChild(el("div", "rec-title", f.title));
      if (f.saving) card.appendChild(el("div", "rec-saving", `You'd gain ${f.saving}`));
      const where = [f.repo, f.tested].filter(Boolean).join(" · ");
      if (where) card.appendChild(el("div", "rec-where", where));
      const cmd = el("code", "rec-command", f.command);
      cmd.title = "Run this in Claude Code";
      card.appendChild(cmd);
      box.appendChild(card);
    }
    return box;
  }

  // One answer: a status line ("Working… 4s", then "Worked for 4s"), the text, a Recommendation, and an error if the
  // run failed.
  function addAnswer() {
    const box = el("div", "msg");
    const status = el("div", "msg-status");
    const body = el("div", "msg-agent");
    box.append(status, body);
    list.appendChild(box);
    return {
      status, body,
      error(text) { box.appendChild(el("div", "msg-error", text)); },
      recommend(rec) {
        box.querySelector(".msg-rec")?.remove();
        box.appendChild(recommendation(rec));
      },
    };
  }

  function worked(seconds) { return `Worked for ${seconds}s`; }

  function showSaved(chat) {
    list.replaceChildren();
    for (const m of chat.messages) {
      if (m.role === "user") { addUser(m.text); continue; }
      const a = addAnswer();
      a.status.textContent = worked(m.seconds);
      a.body.textContent = m.text;
      if (m.recommendation) a.recommend(m.recommendation);
      if (m.error) a.error(m.error);
    }
    placeholder();
    scrollDown();
  }

  function setBusy(on) {
    busy = on;
    send.disabled = on || !input.value.trim();
    newChat.disabled = on;
  }

  async function load() {
    try {
      const res = await fetch("/api/chat");
      const chat = await res.json();
      showSaved(chat);
      input.disabled = false;
      setBusy(false);
      if (chat.busy) {   // a question from before the reload is still running: show it when it ends
        setBusy(true);
        setTimeout(load, 2000);
      }
    } catch (e) {
      list.replaceChildren(el("p", "note", "The dashboard server stopped. Run /parkho:dashboard again."));
    }
  }

  async function ask(question) {
    addUser(question);
    const a = addAnswer();
    const began = Date.now();
    const tick = () => { a.status.textContent = `Working… ${Math.round((Date.now() - began) / 1000)}s`; };
    tick();
    const timer = setInterval(tick, 1000);
    setBusy(true);
    scrollDown();
    let done = false;
    try {
      const res = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
                                             body: JSON.stringify({ question }) });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        a.error(body.error || "Could not ask.");
        return;
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done: end } = await reader.read();
        if (end) break;
        buf += decoder.decode(value, { stream: true });
        let nl;
        while ((nl = buf.indexOf("\n")) >= 0) {
          const line = buf.slice(0, nl).trim();
          buf = buf.slice(nl + 1);
          if (!line) continue;
          const ev = JSON.parse(line);
          if (ev.type === "text") { a.body.textContent += ev.text; scrollDown(); }
          else if (ev.type === "recommendation") { a.recommend(ev); scrollDown(); }
          else if (ev.type === "error") a.error(ev.error);
          else if (ev.type === "done") { done = true; clearInterval(timer); a.status.textContent = worked(ev.seconds); }
        }
      }
      if (!done) a.error("The answer was cut off.");
    } catch (e) {
      a.error("The dashboard server stopped. Run /parkho:dashboard again.");
    } finally {
      clearInterval(timer);
      if (!done) a.status.textContent = worked(Math.max(1, Math.round((Date.now() - began) / 1000)));
      setBusy(false);
      scrollDown();
    }
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const q = input.value.trim();
    if (!q || busy) return;
    input.value = "";
    setBusy(true);
    ask(q);
  });
  input.addEventListener("input", () => { send.disabled = busy || !input.value.trim(); });
  input.addEventListener("keydown", (e) => {   // Enter asks; Shift+Enter is a new line
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); }
  });

  newChat.addEventListener("click", async () => {
    if (busy) return;
    const res = await fetch("/api/chat/new", { method: "POST", headers: { "Content-Type": "application/json" },
                                               body: "{}" });
    if (res.ok) showSaved(await res.json());
    input.focus();
  });

  // Width: drag the left edge (kept across reloads); collapse to a thin rail and back.
  const saved = Number(localStorage.getItem("parkho.chatWidth")) || DEFAULT_W;
  let width = Math.min(MAX_W, Math.max(MIN_W, saved));
  function setWidth(w) { app.style.setProperty("--chat-width", `${w}px`); }
  function collapse(on) {
    pane.classList.toggle("collapsed", on);
    document.getElementById("chat-collapse").setAttribute("aria-expanded", String(!on));
    setWidth(on ? RAIL_W : width);
    localStorage.setItem("parkho.chatCollapsed", on ? "1" : "");
  }
  document.getElementById("chat-collapse").addEventListener("click", () => collapse(true));
  document.getElementById("chat-expand").addEventListener("click", () => { collapse(false); input.focus(); });
  document.getElementById("chat-resize").addEventListener("pointerdown", (e) => {
    e.preventDefault();
    pane.classList.add("resizing");
    const move = (ev) => {
      width = Math.min(MAX_W, Math.max(MIN_W, window.innerWidth - ev.clientX));
      setWidth(width);
    };
    const up = () => {
      pane.classList.remove("resizing");
      localStorage.setItem("parkho.chatWidth", String(width));
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  });
  collapse(localStorage.getItem("parkho.chatCollapsed") === "1");

  load();
  // Later tickets add figures (#28) and context chips (#29) to the answer here.
  return { ask: (q) => { if (!busy) { setBusy(true); ask(q); } }, focus: () => input.focus() };
})();
