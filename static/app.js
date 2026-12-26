"use strict";
/* Project Management Board web client.
   Vanilla JS, no build step. Live updates arrive over Server-Sent
   Events; if the stream drops, the client falls back to polling. */

const state = {
  userId: Number(localStorage.getItem("pmb-user-id")) || null,
  users: [],
  boards: [],
  board: null,
  openCardId: null,
  events: null,
  pollTimer: null,
};

const $ = (id) => document.getElementById(id);
const LABEL_COLORS = ["#2563eb", "#16a34a", "#9333ea", "#db2777", "#d97706", "#0891b2", "#dc2626"];

function labelColor(label) {
  let hash = 0;
  for (const ch of label) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  return LABEL_COLORS[hash % LABEL_COLORS.length];
}

function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { el.hidden = true; }, 3200);
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.userId) headers["X-User-Id"] = String(state.userId);
  const response = await fetch(path, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error((data.error && data.error.message) || `Request failed (${response.status})`);
  }
  return data;
}

function userName(id) {
  const user = state.users.find((u) => u.id === id);
  return user ? user.name : "Unassigned";
}

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}

/* ---------- identity: reuse the demo owner or create a local user ---------- */
async function ensureUser() {
  state.users = await api("/api/users");
  if (state.userId && state.users.some((u) => u.id === state.userId)) return;
  if (state.users.length > 0) {
    state.userId = state.users[0].id;
  } else {
    const stamp = Date.now();
    const user = await api("/api/users", {
      method: "POST",
      body: JSON.stringify({ name: "Board Owner", email: `owner.${stamp}@example.com` }),
    });
    state.userId = user.id;
    state.users = [user];
  }
  localStorage.setItem("pmb-user-id", String(state.userId));
}

/* ---------- rendering ---------- */
function renderBoardPicker() {
  const select = $("board-select");
  select.innerHTML = state.boards
    .map((b) => `<option value="${b.id}">${escapeHtml(b.title)}</option>`)
    .join("");
  if (state.board) select.value = String(state.board.id);
}

function cardHtml(card) {
  const overdue = card.due_date && card.due_date < new Date().toISOString().slice(0, 10);
  const labels = card.labels
    .map((l) => `<span class="label" style="background:${labelColor(l)}">${escapeHtml(l)}</span>`)
    .join("");
  return `
    <article class="card" draggable="true" data-card-id="${card.id}" tabindex="0"
             aria-label="Card ${escapeHtml(card.title)}">
      <div class="labels">${labels}</div>
      <h4>${escapeHtml(card.title)}</h4>
      <div class="meta">
        <span>${escapeHtml(userName(card.assignee_id))}</span>
        ${card.due_date ? `<span class="${overdue ? "overdue" : ""}">Due ${card.due_date}</span>` : ""}
        <span>${card.comment_count} comment${card.comment_count === 1 ? "" : "s"}</span>
      </div>
    </article>`;
}

function renderBoard() {
  const board = state.board;
  $("empty-state").hidden = Boolean(board);
  if (!board) {
    $("board").innerHTML = "";
    $("board-title").textContent = "No board selected";
    $("board-description").textContent = "";
    return;
  }
  $("board-title").textContent = board.title;
  $("board-description").textContent = board.description || "";
  $("board").innerHTML = board.lists.map((list) => `
    <section class="column" data-list-id="${list.id}" aria-label="Column ${escapeHtml(list.title)}">
      <div class="column-head">
        <h3>${escapeHtml(list.title)}</h3>
        <span class="count">${list.cards.length}</span>
      </div>
      <div class="cards">${list.cards.map(cardHtml).join("")}</div>
      <form class="add-card-form" data-list-id="${list.id}">
        <input type="text" maxlength="200" placeholder="Add a card..." aria-label="New card title">
        <button class="btn" type="submit">Add</button>
      </form>
    </section>`).join("");
  wireDragAndDrop();
  wireCards();
}

/* ---------- drag and drop ---------- */
function wireDragAndDrop() {
  document.querySelectorAll(".card").forEach((card) => {
    card.addEventListener("dragstart", (event) => {
      event.dataTransfer.setData("text/plain", card.dataset.cardId);
      event.dataTransfer.effectAllowed = "move";
      card.classList.add("dragging");
    });
    card.addEventListener("dragend", () => card.classList.remove("dragging"));
  });
  document.querySelectorAll(".column").forEach((column) => {
    column.addEventListener("dragover", (event) => {
      event.preventDefault();
      column.classList.add("drag-over");
    });
    column.addEventListener("dragleave", () => column.classList.remove("drag-over"));
    column.addEventListener("drop", async (event) => {
      event.preventDefault();
      column.classList.remove("drag-over");
      const cardId = Number(event.dataTransfer.getData("text/plain"));
      const targetListId = Number(column.dataset.listId);
      const cards = [...column.querySelectorAll(".card:not(.dragging)")];
      let index = cards.length;
      for (let i = 0; i < cards.length; i += 1) {
        const rect = cards[i].getBoundingClientRect();
        if (event.clientY < rect.top + rect.height / 2) { index = i; break; }
      }
      try {
        await api(`/api/cards/${cardId}/move`, {
          method: "POST",
          body: JSON.stringify({ target_list_id: targetListId, index }),
        });
        await loadBoard(state.board.id, { keepDrawer: true });
      } catch (error) {
        toast(error.message);
      }
    });
  });
}

function wireCards() {
  document.querySelectorAll(".card").forEach((card) => {
    const open = () => openCard(Number(card.dataset.cardId));
    card.addEventListener("click", open);
    card.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); }
    });
  });
  document.querySelectorAll(".add-card-form").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = form.querySelector("input");
      const title = input.value.trim();
      if (!title) return;
      try {
        await api(`/api/lists/${form.dataset.listId}/cards`, {
          method: "POST",
          body: JSON.stringify({ title }),
        });
        await loadBoard(state.board.id, { keepDrawer: true });
      } catch (error) {
        toast(error.message);
      }
    });
  });
}

/* ---------- card drawer + comments ---------- */
function findCard(cardId) {
  for (const list of state.board.lists) {
    const card = list.cards.find((c) => c.id === cardId);
    if (card) return { card, list };
  }
  return null;
}

async function openCard(cardId) {
  const found = findCard(cardId);
  if (!found) return;
  const { card, list } = found;
  state.openCardId = cardId;
  $("drawer-title").textContent = card.title;
  $("drawer-meta").textContent =
    `In ${list.title} · Assigned to ${userName(card.assignee_id)}` +
    (card.due_date ? ` · Due ${card.due_date}` : "");
  $("drawer-description").textContent = card.description || "No description yet.";
  $("drawer-labels").innerHTML = card.labels
    .map((l) => `<span class="label" style="background:${labelColor(l)}">${escapeHtml(l)}</span>`)
    .join("");
  $("edit-assignee").innerHTML =
    `<option value="">Unassigned</option>` +
    state.users.map((u) => `<option value="${u.id}">${escapeHtml(u.name)}</option>`).join("");
  $("edit-assignee").value = card.assignee_id ? String(card.assignee_id) : "";
  $("edit-due").value = card.due_date || "";
  $("edit-labels").value = card.labels.join(", ");
  $("drawer").hidden = false;
  await loadComments(cardId);
}

async function loadComments(cardId) {
  const comments = await api(`/api/cards/${cardId}/comments`);
  $("comment-list").innerHTML = comments.length
    ? comments.map((c) => `
        <li><span class="who">${escapeHtml(c.author_name)}</span>
            <span class="when">${escapeHtml(c.created_at.slice(0, 10))}</span>
            <div>${escapeHtml(c.body)}</div></li>`).join("")
    : "<li>No comments yet. Start the conversation.</li>";
}

/* ---------- live updates: SSE with polling fallback ---------- */
function setLiveBadge(mode) {
  const badge = $("live-badge");
  badge.className = `live-badge ${mode === "live" ? "on" : mode === "polling" ? "polling" : ""}`;
  badge.textContent = mode === "live" ? "live updates on"
    : mode === "polling" ? "polling fallback" : "connecting";
}

function stopLive() {
  if (state.events) { state.events.close(); state.events = null; }
  if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
}

function startLive(boardId) {
  stopLive();
  setLiveBadge("connecting");
  if (!("EventSource" in window)) return startPolling(boardId);
  const source = new EventSource(`/api/boards/${boardId}/events`);
  state.events = source;
  source.onopen = () => setLiveBadge("live");
  const refresh = async () => {
    if (!state.board || state.board.id !== boardId) return;
    await loadBoard(boardId, { keepDrawer: true, silent: true });
    if (state.openCardId) await loadComments(state.openCardId).catch(() => {});
  };
  ["board.updated", "list.created", "list.updated", "list.deleted",
   "card.created", "card.updated", "card.deleted", "card.moved",
   "comment.added", "comment.deleted"].forEach((type) =>
    source.addEventListener(type, refresh));
  source.onerror = () => {
    source.close();
    if (state.events === source) startPolling(boardId);
  };
}

function startPolling(boardId) {
  setLiveBadge("polling");
  state.pollTimer = setInterval(async () => {
    if (!state.board || state.board.id !== boardId) return;
    await loadBoard(boardId, { keepDrawer: true, silent: true }).catch(() => {});
  }, 8000);
}

/* ---------- loading ---------- */
async function loadBoard(boardId, { keepDrawer = false, silent = false } = {}) {
  try {
    state.board = await api(`/api/boards/${boardId}`);
    renderBoardPicker();
    renderBoard();
    if (!keepDrawer) { $("drawer").hidden = true; state.openCardId = null; }
    else if (state.openCardId && findCard(state.openCardId)) {
      const openId = state.openCardId;
      await openCard(openId);
    }
  } catch (error) {
    if (!silent) toast(error.message);
  }
}

async function loadBoards(selectId) {
  state.boards = await api("/api/boards");
  renderBoardPicker();
  const target = selectId || (state.boards[0] && state.boards[0].id);
  if (target) {
    await loadBoard(target);
    startLive(target);
  } else {
    state.board = null;
    renderBoard();
    setLiveBadge("connecting");
  }
}

/* ---------- page wiring ---------- */
$("board-select").addEventListener("change", async (event) => {
  const boardId = Number(event.target.value);
  await loadBoard(boardId);
  startLive(boardId);
});

$("new-board-btn").addEventListener("click", async () => {
  const title = window.prompt("Name your new board:");
  if (!title || !title.trim()) return;
  try {
    const board = await api("/api/boards", {
      method: "POST",
      body: JSON.stringify({ title: title.trim(), description: "" }),
    });
    for (const column of ["To Do", "In Progress", "Done"]) {
      await api(`/api/boards/${board.id}/lists`, {
        method: "POST",
        body: JSON.stringify({ title: column }),
      });
    }
    await loadBoards(board.id);
    toast(`Board "${board.title}" created.`);
  } catch (error) {
    toast(error.message);
  }
});

$("add-list-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const title = $("new-list-title").value.trim();
  if (!title || !state.board) return;
  try {
    await api(`/api/boards/${state.board.id}/lists`, {
      method: "POST",
      body: JSON.stringify({ title }),
    });
    $("new-list-title").value = "";
    await loadBoard(state.board.id, { keepDrawer: true });
  } catch (error) {
    toast(error.message);
  }
});

$("drawer-close").addEventListener("click", () => {
  $("drawer").hidden = true;
  state.openCardId = null;
});

$("edit-card-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!state.openCardId) return;
  const assignee = $("edit-assignee").value;
  const labels = $("edit-labels").value.split(",").map((s) => s.trim()).filter(Boolean);
  try {
    await api(`/api/cards/${state.openCardId}`, {
      method: "PATCH",
      body: JSON.stringify({
        assignee_id: assignee ? Number(assignee) : null,
        due_date: $("edit-due").value || null,
        labels,
      }),
    });
    await loadBoard(state.board.id, { keepDrawer: true });
    toast("Card saved.");
  } catch (error) {
    toast(error.message);
  }
});

$("comment-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const body = $("comment-body").value.trim();
  if (!body || !state.openCardId) return;
  try {
    await api(`/api/cards/${state.openCardId}/comments`, {
      method: "POST",
      body: JSON.stringify({ body }),
    });
    $("comment-body").value = "";
    await loadComments(state.openCardId);
    await loadBoard(state.board.id, { keepDrawer: true });
  } catch (error) {
    toast(error.message);
  }
});

$("activity-btn").addEventListener("click", async () => {
  if (!state.board) return;
  const entries = await api(`/api/boards/${state.board.id}/activity?limit=50`);
  $("activity-list").innerHTML = entries.length
    ? entries.map((e) => `
        <li><span class="who">${escapeHtml(e.actor_name || "Someone")}</span>
            ${escapeHtml(e.action)} ${escapeHtml(e.detail)}
            <div class="when">${escapeHtml(e.created_at.replace("T", " ").slice(0, 19))}</div></li>`).join("")
    : "<li>No activity yet.</li>";
  $("activity-panel").hidden = false;
});
$("activity-close").addEventListener("click", () => { $("activity-panel").hidden = true; });

(async function init() {
  try {
    await ensureUser();
    await loadBoards();
  } catch (error) {
    toast(`Could not load the board: ${error.message}`);
  }
})();
