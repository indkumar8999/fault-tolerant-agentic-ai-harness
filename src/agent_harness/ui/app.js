// The chat page. It only talks to the harness's own API, and keeps no state of its own.
// Everything from the server is shown with textContent, so it can never run as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const ACTIVE = ["queued", "running", "waiting"];
const LABELS = {
  queued: "Queued", running: "Working", waiting: "Waiting to retry", paused: "Needs you",
  succeeded: "Done", failed: "Failed", cancelled: "Cancelled",
  decided: "Not sent yet", started: "Running", unknown: "Outcome unclear", not_sent: "Not sent",
};
const TONES = { succeeded: "good", failed: "bad", cancelled: "bad", paused: "warn", unknown: "warn" };

let token = sessionStorage.getItem("token") || "";
let ready = false;       // the API has let us in
let selected = location.hash.slice(1);
let shown = "";          // the last conversation drawn, as text, to skip needless redraws
let shownList = "";
let drafts = {};         // rejection notes being typed, by approval
let unsent = null;       // a message whose delivery is uncertain keeps its key for the retry
const opened = new Set();

function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  const { text, on, ...rest } = options;
  if (text !== undefined) node.textContent = text;
  for (const [event, handler] of Object.entries(on || {})) node.addEventListener(event, handler);
  for (const [name, value] of Object.entries(rest)) {
    if (value !== undefined && value !== false) node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.filter(Boolean));
  return node;
}

class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function api(path, body, headers = {}) {
  const options = { headers: token ? { Authorization: `Bearer ${token}`, ...headers } : { ...headers } };
  if (body !== undefined) {
    options.method = "POST";
    options.body = JSON.stringify(body);
    options.headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, options);
  const data = await response.json().catch(() => null);
  if (response.ok) return data;
  if (response.status === 401) showSignIn(token && "That token was not accepted.");
  const detail = data && data.detail;
  throw new ApiError(response.status, typeof detail === "string" ? detail : `Error ${response.status}`);
}

const notice = (text) => { $("notice").textContent = text; };

// Run something the user asked for, then show the result straight away.
async function act(button, work) {
  if (button) button.disabled = true;
  try {
    await work();
    notice("");
  } catch (error) {
    notice(error instanceof ApiError ? error.message : "Can't reach the API. Is it still running?");
  }
  shown = "";
  await refresh();
  if (button) button.disabled = false;
}

const pretty = (value) => (typeof value === "string" ? value : JSON.stringify(value, null, 2));
const badge = (status, text) => el("span", { class: `badge ${TONES[status] || ""}`, text: text || LABELS[status] || status });

// Models often write **bold** and `code`. Built from nodes, never from HTML.
function rich(text) {
  const node = el("div", { class: "message" });
  for (const part of text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/)) {
    if (/^\*\*.+\*\*$/.test(part)) node.append(el("strong", { text: part.slice(2, -2) }));
    else if (/^`.+`$/.test(part)) node.append(el("code", { text: part.slice(1, -1) }));
    else node.append(part);
  }
  return node;
}

function expandable(key, summary, ...inside) {
  const node = el("details", { class: "box", open: opened.has(key) },
    el("summary", {}, ...summary), el("div", { class: "inside" }, ...inside));
  node.addEventListener("toggle", () => (node.open ? opened.add(key) : opened.delete(key)));
  return node;
}

function drawStep(turn, step) {
  const lost = turn.status === "paused" && step.status === "started";  // its worker died mid-call
  const status = step.approval === "rejected" ? badge("failed", "Rejected")
    : step.approval === "pending" ? badge("paused", "Waiting for approval") : badge(lost ? "unknown" : step.status);
  const tries = step.attempts.map((a) => LABELS[lost && a.status === "started" ? "unknown" : a.status] || a.status).join(", then ");
  const done = ["succeeded", "failed"].includes(step.status);
  return expandable(`${turn.run_id}:${step.seq}`,
    [el("code", { text: step.tool }), el("span", { class: "preview", text: JSON.stringify(step.arguments) }), status],
    el("h3", { text: "Input" }), el("pre", { text: pretty(step.arguments) }),
    done && el("h3", { text: "Result" }), done && el("pre", { text: pretty(step.outcome) }),
    step.approval === "approved" && el("p", { class: "muted", text: "Approved by a person" }),
    tries && el("p", { class: "muted", text: `Attempts: ${step.attempts.length} (${tries})` }));
}

function drawApproval(approval) {
  const note = el("input", { type: "text", maxlength: 2000, placeholder: "Reason, if you reject it", "aria-label": "Reason" });
  note.value = drafts[approval.id] || "";
  note.addEventListener("input", () => { drafts[approval.id] = note.value; });
  const decide = (decision) => (event) => act(event.target, () =>
    api(`/approvals/${approval.id}`, { decision, note: decision === "reject" ? note.value.trim() || null : null }));
  return el("div", { class: "box ask" },
    el("h3", { text: `Allow this call to ${approval.tool}?` }),
    el("pre", { text: pretty(approval.arguments) }),
    el("div", { class: "actions" },
      el("button", { class: "primary", text: "Approve", on: { click: decide("approve") } }),
      el("button", { text: "Reject", on: { click: decide("reject") } }), note));
}

function drawPaused(turn) {
  const last = turn.steps[turn.steps.length - 1];
  const unclear = last && ["started", "unknown"].includes(last.status);
  const resolve = (action) => (event) => act(event.target, () => api(`/runs/${turn.run_id}/resolve`, { action }));
  return el("div", { class: "box ask" },
    el("h3", { text: unclear ? `Did ${last.tool} work?` : "This turn is paused" }),
    el("p", { class: "message", text: unclear
      ? "The harness lost track of this call, so it won't guess. Check, then choose. Trying again could do it twice."
      : turn.reason || "It needs your attention." }),
    unclear && el("pre", { text: pretty(last.arguments) }),
    el("div", { class: "actions" },
      unclear && el("button", { text: "It worked", on: { click: resolve("succeeded") } }),
      unclear && el("button", { text: "It didn't work", on: { click: resolve("failed") } }),
      el("button", { text: "Try again", on: { click: resolve("retry") } })));
}

function drawTurn(turn, blocked) {
  const active = ACTIVE.includes(turn.status);
  const node = el("article", { class: "turn" }, el("div", { class: "message user", text: turn.message }));
  for (const step of turn.steps) node.append(drawStep(turn, step));
  for (const [index, compaction] of turn.compactions.entries()) {
    node.append(expandable(`${turn.run_id}:summary:${index}`,
      [el("span", { class: "preview", text: "Older history was shortened for the model" })],
      el("pre", { text: compaction.summary || "Old tool results were cleared." }),
      el("p", { class: "muted", text: `Strategy: ${compaction.strategy}. Nothing was deleted.` })));
  }
  if (turn.reply !== null) node.append(rich(turn.reply));
  if (turn.approval) node.append(drawApproval(turn.approval));
  else if (turn.status === "paused") node.append(drawPaused(turn));

  if (turn.status !== "succeeded") {
    const idle = turn.status === "queued" && !blocked && Date.now() - Date.parse(turn.created_at) > 5000;
    const why = blocked ? "Waits for the turn above" : idle ? "No worker has picked this up. Is one running?"
      : turn.status === "paused" ? "" : turn.reason || "";
    node.append(el("div", { class: "status" }, badge(turn.status), el("span", { class: "muted", text: why }),
      (active || turn.status === "paused") && el("button", {
        text: "Cancel turn", on: { click: (event) => act(event.target, () => api(`/runs/${turn.run_id}/cancel`, {})) },
      })));
  }
  return node;
}

function drawConversation(conversation) {
  const box = $("turns");
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  const switched = box.dataset.id !== conversation.id;
  const typing = document.activeElement && box.contains(document.activeElement) && document.activeElement.tagName === "INPUT";
  let blocked = false;
  const turns = conversation.turns.map((turn) => {
    const node = drawTurn(turn, blocked);
    blocked = blocked || ACTIVE.includes(turn.status) || turn.status === "paused";
    return node;
  });
  box.dataset.id = conversation.id;
  box.replaceChildren(...(turns.length ? turns : [el("p", { class: "empty", text: "Send a message to start." })]));
  if (typing) { const field = box.querySelector(".ask input"); if (field) { field.focus(); field.setSelectionRange(field.value.length, field.value.length); } }
  if (atEnd || switched) box.scrollTop = box.scrollHeight;

  const open = conversation.status === "open";
  $("header").replaceChildren(
    el("div", { class: "grow" }, el("strong", { text: conversation.agent }),
      el("div", { class: "muted", text: `${conversation.tokens_used.toLocaleString()} of ${conversation.max_tokens.toLocaleString()} tokens used` })),
    open ? el("button", { text: "Close chat", title: "Stop accepting messages", on: { click: (event) => act(event.target, () => api(`/conversations/${conversation.id}/close`, {})) } })
      : el("span", { class: "muted", text: "Closed" }));
  $("composer").hidden = !open;
}

function drawNothing() {
  $("turns").dataset.id = "";
  $("turns").replaceChildren(el("p", { class: "empty", text: "Choose a chat, or start a new one." }));
  $("header").replaceChildren();
  $("composer").hidden = true;
}

function drawList(conversations) {
  $("conversations").replaceChildren(...conversations.map((c) => {
    const active = c.current_status && c.current_status !== "succeeded";
    return el("li", {}, el("button", { "aria-current": String(c.id === selected), on: { click: () => select(c.id) } },
      el("span", { class: "title", text: c.title || "New chat" }),
      el("span", { class: "muted" }, `${c.agent} · `, active ? badge(c.current_status) : c.status === "closed" ? "Closed" : `${c.turns} ${c.turns === 1 ? "turn" : "turns"}`)));
  }));
}

function select(id) {
  selected = id;
  history.replaceState(null, "", id ? `#${id}` : location.pathname);
  shown = shownList = "";
  notice("");
  refresh().then(() => $("message").focus());
}

let refreshing = null;
function refresh() {
  refreshing = (refreshing || Promise.resolve()).then(load);
  return refreshing;
}

async function load() {
  if (!ready) return;
  const id = selected;
  try {
    const [list, conversation] = await Promise.all([
      api("/conversations"),
      id ? api(`/conversations/${encodeURIComponent(id)}/detail`) : null,
    ]);
    if (id !== selected) return;
    const listText = JSON.stringify(list);
    if (listText !== shownList) { shownList = listText; drawList(list); }
    if (!conversation) { if (shown !== "none") { shown = "none"; drawNothing(); } return; }
    // A queued turn's hint depends on the time, so it is part of what decides a redraw.
    const late = conversation.turns.some((t) => t.status === "queued" && Date.now() - Date.parse(t.created_at) > 5000);
    const text = JSON.stringify([conversation, late]);
    if (text !== shown) { shown = text; drawConversation(conversation); }
    if ($("notice").dataset.offline) { delete $("notice").dataset.offline; notice(""); }
  } catch (error) {
    if (error instanceof ApiError && [404, 422].includes(error.status)) select("");
    else if (!(error instanceof ApiError)) { $("notice").dataset.offline = "yes"; notice("Can't reach the API. Retrying."); }
  }
}

async function poll() {
  if (!document.hidden) await refresh();
  setTimeout(poll, 1000);
}

async function send() {
  const text = $("message").value.trim();
  if (!text || !selected) return;
  const id = selected;
  // If the reply to a send was lost, sending the same text again must not add a second turn.
  if (!unsent || unsent.id !== id || unsent.text !== text) unsent = { id, text, key: crypto.randomUUID() };
  await act($("send"), async () => {
    await api(`/conversations/${id}/messages`, { text }, { "Idempotency-Key": unsent.key });
    unsent = null;
    if ($("message").value.trim() === text) $("message").value = "";
  });
  $("turns").scrollTop = $("turns").scrollHeight;
  $("message").focus();
}

function showSignIn(message = "") {
  ready = false;
  token = "";
  sessionStorage.removeItem("token");
  $("app").hidden = true;
  $("sign-in").hidden = false;
  $("sign-in-error").textContent = message;
  $("token").focus();
}

async function open() {
  const agents = await api("/agents");
  $("agent").replaceChildren(...agents.map((name) => el("option", { value: name, text: name })));
  if (token) sessionStorage.setItem("token", token);
  ready = true;
  notice("");
  $("token").value = "";
  $("sign-in").hidden = true;
  $("app").hidden = false;
  shown = shownList = "";
  await refresh();
}

async function signIn() {
  token = $("token").value.trim();
  if (!token) { $("sign-in-error").textContent = "Enter the token first."; return; }
  try { await open(); } catch (error) {
    if (!(error instanceof ApiError)) $("sign-in-error").textContent = "Can't reach the API.";
  }
}

$("sign-in-button").addEventListener("click", signIn);
$("token").addEventListener("keydown", (event) => { if (event.key === "Enter") signIn(); });
$("send").addEventListener("click", send);
$("message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); send(); }
});
$("new").addEventListener("click", (event) => act(event.target, async () => {
  const conversation = await api("/conversations", { agent: $("agent").value });
  select(conversation.id);
}));

// Try first and ask for a token only if the API wants one: `agent-harness api --no-token` doesn't.
async function start() {
  try { await open(); } catch (error) {
    if (error.status === 401) return;
    $("app").hidden = false;
    drawNothing();
    notice(error instanceof ApiError ? error.message : "Can't reach the API. Retrying.");
    setTimeout(start, 2000);
  }
}

start();
poll();
