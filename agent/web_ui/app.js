const chatList = document.getElementById("chat-list");
const inputEl = document.getElementById("message-input");
const sendBtn = document.getElementById("send-btn");
const newChatBtn = document.getElementById("new-chat-btn");
const statusPill = document.getElementById("status-pill");
const personaEl = document.getElementById("persona");
const skillsListEl = document.getElementById("skills-list");
const quoteBoxEl = document.getElementById("quote-box");
const quoteTextEl = document.getElementById("quote-text");
const quoteClearBtn = document.getElementById("quote-clear-btn");
const conversationListEl = document.getElementById("conversation-list");
const conversationTitleEl = document.getElementById("conversation-title");
const conversationSearchEl = document.getElementById("conversation-search");
const conversationSearchClearEl = document.getElementById("conversation-search-clear");
const workModeSelectEl = document.getElementById("work-mode-select");

const ACTIVE_CONVERSATION_STORAGE_KEY = "agent_web_active_conversation_id";
const WORK_MODE_STORAGE_KEY = "agent_web_work_mode";
const WORK_MODES = {
  DEFAULT: "default",
  CHAT_ONLY: "chat_only",
};

let activeQuote = "";
let activeRequestController = null;
let STREAM_IDLE_TIMEOUT_MS = 90000;
let REQUEST_TOTAL_TIMEOUT_MS = 180000;
let BACKEND_MODEL_TIMEOUT_MS = 170000;
const BUSY_WATCHDOG_MS = 240000;
const BLOCKED_SEND_DEBOUNCE_MS = 800;
let lastBlockedSendAt = 0;
let blockedHintTimer = null;
let busyWatchdogTimer = null;
let autoScrollEnabled = true;
const AUTO_SCROLL_THRESHOLD_PX = 80;
let conversations = [];
let activeConversationId = "";
let conversationSearchQuery = "";
let conversationSearchTimer = null;
let activeWorkMode = WORK_MODES.DEFAULT;

const UI_STATE = {
  IDLE: "idle",
  GENERATING: "generating",
  DONE: "done",
  ERROR: "error",
};

let uiState = UI_STATE.IDLE;
let activeRunId = null;
let ERROR_HINTS = {
  upstream_connection_error: "上游模型连接失败，请检查网络或代理设置。",
  backend_timeout: "后端模型响应超时，请稍后重试。",
  frontend_request_timeout: "前端等待总时长超时，已中断请求。",
  frontend_stream_idle_timeout: "长时间未收到流式输出，已中断请求。",
  chat_failed: "服务执行失败，请重试。",
};

const STAGE_LABELS = {
  analyzing: "分析",
  planning: "规划",
  executing: "执行",
  tool: "工具",
  checking: "验收",
  replying: "整理回复",
  done: "完成",
  error: "错误",
};

function normalizeWorkMode(mode) {
  const v = String(mode || "").trim().toLowerCase();
  return v === WORK_MODES.CHAT_ONLY ? WORK_MODES.CHAT_ONLY : WORK_MODES.DEFAULT;
}

function getStoredWorkMode() {
  try {
    return normalizeWorkMode(localStorage.getItem(WORK_MODE_STORAGE_KEY) || "");
  } catch (_) {
    return WORK_MODES.DEFAULT;
  }
}

function storeWorkMode(mode) {
  try {
    localStorage.setItem(WORK_MODE_STORAGE_KEY, normalizeWorkMode(mode));
  } catch (_) {}
}

function setWorkMode(mode, { persist = true } = {}) {
  activeWorkMode = normalizeWorkMode(mode);
  if (workModeSelectEl && workModeSelectEl.value !== activeWorkMode) {
    workModeSelectEl.value = activeWorkMode;
  }
  if (persist) {
    storeWorkMode(activeWorkMode);
  }
}

function isGenerating() {
  return uiState === UI_STATE.GENERATING;
}

function applyUiState(nextState) {
  uiState = nextState;
  const generating = nextState === UI_STATE.GENERATING;
  sendBtn.disabled = generating;
  newChatBtn.disabled = generating;
  if (workModeSelectEl) workModeSelectEl.disabled = generating;
  sendBtn.title = generating ? "正在生成回答，暂不可发送" : "";
  newChatBtn.title = generating ? "正在生成回答，暂不可新建会话" : "";
  if (nextState === UI_STATE.GENERATING) {
    statusPill.textContent = "生成中（可输入，暂不可发送）";
  } else if (nextState === UI_STATE.DONE) {
    statusPill.textContent = "完成";
  } else if (nextState === UI_STATE.ERROR) {
    statusPill.textContent = "错误";
  } else {
    statusPill.textContent = "空闲";
  }
  statusPill.classList.toggle("busy", generating);
}

function settleStateToIdleLater(expectedState, delayMs = 500) {
  setTimeout(() => {
    if (activeRunId !== null) return;
    if (uiState !== expectedState) return;
    applyUiState(UI_STATE.IDLE);
  }, delayMs);
}

function armBusyWatchdog(runId) {
  if (busyWatchdogTimer) {
    clearTimeout(busyWatchdogTimer);
    busyWatchdogTimer = null;
  }
  if (!isGenerating()) return;
  busyWatchdogTimer = setTimeout(() => {
    if (!isGenerating()) return;
    if (activeRunId !== runId) return;
    if (activeRequestController) {
      try {
        activeRequestController.abort("busy_watchdog_timeout");
      } catch (_) {}
    }
    activeRequestController = null;
    activeRunId = null;
    applyUiState(UI_STATE.ERROR);
    settleStateToIdleLater(UI_STATE.ERROR, 1200);
    addMessage("assistant", "请求等待过久，已自动解除锁定。请重试。");
  }, BUSY_WATCHDOG_MS);
}

function notifyBlockedSend(message = "正在生成中，本次发送已拦截") {
  const now = Date.now();
  if (now - lastBlockedSendAt < BLOCKED_SEND_DEBOUNCE_MS) return;
  lastBlockedSendAt = now;
  statusPill.textContent = message;
  if (blockedHintTimer) {
    clearTimeout(blockedHintTimer);
    blockedHintTimer = null;
  }
  blockedHintTimer = setTimeout(() => {
    blockedHintTimer = null;
    if (isGenerating()) {
      statusPill.textContent = "生成中（可输入，暂不可发送）";
    }
  }, 1200);
}

function isNearBottom() {
  const distance = chatList.scrollHeight - chatList.scrollTop - chatList.clientHeight;
  return distance <= AUTO_SCROLL_THRESHOLD_PX;
}

function scrollToBottom(force = false) {
  if (!force && !autoScrollEnabled) return;
  chatList.scrollTop = chatList.scrollHeight;
}

function clipText(text, max = 240) {
  const t = String(text || "").trim();
  if (!t) return "";
  return t.length > max ? `${t.slice(0, max)}...` : t;
}

function setActiveQuote(text) {
  const v = String(text || "").trim();
  activeQuote = v;
  if (!v) {
    quoteBoxEl.classList.add("hidden");
    quoteTextEl.textContent = "";
    return;
  }
  quoteTextEl.textContent = clipText(v, 400);
  quoteBoxEl.classList.remove("hidden");
}

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function renderInlineMarkdown(text) {
  let out = escapeHtml(text);
  out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/\*([^*]+)\*/g, "<em>$1</em>");
  out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  return out;
}

function renderMarkdown(text) {
  const src = String(text || "").replace(/\r\n/g, "\n");
  const lines = src.split("\n");
  const html = [];

  let inCode = false;
  let codeLines = [];
  let inUl = false;
  let inOl = false;
  let para = [];

  const flushPara = () => {
    if (!para.length) return;
    const renderedLines = para.map((line) => renderInlineMarkdown(line));
    html.push(`<p>${renderedLines.join("<br/>")}</p>`);
    para = [];
  };

  const closeLists = () => {
    if (inUl) {
      html.push("</ul>");
      inUl = false;
    }
    if (inOl) {
      html.push("</ol>");
      inOl = false;
    }
  };

  for (const line of lines) {
    const fence = line.match(/^```/);
    if (fence) {
      flushPara();
      closeLists();
      if (!inCode) {
        inCode = true;
        codeLines = [];
      } else {
        html.push(`<pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
        inCode = false;
      }
      continue;
    }

    if (inCode) {
      codeLines.push(line);
      continue;
    }

    if (!line.trim()) {
      flushPara();
      closeLists();
      continue;
    }

    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      flushPara();
      closeLists();
      const level = heading[1].length;
      html.push(`<h${level}>${renderInlineMarkdown(heading[2])}</h${level}>`);
      continue;
    }

    const uItem = line.match(/^\s*[-*]\s+(.*)$/);
    if (uItem) {
      flushPara();
      if (inOl) {
        html.push("</ol>");
        inOl = false;
      }
      if (!inUl) {
        html.push("<ul>");
        inUl = true;
      }
      html.push(`<li>${renderInlineMarkdown(uItem[1])}</li>`);
      continue;
    }

    const oItem = line.match(/^\s*\d+\.\s+(.*)$/);
    if (oItem) {
      flushPara();
      if (inUl) {
        html.push("</ul>");
        inUl = false;
      }
      if (!inOl) {
        html.push("<ol>");
        inOl = true;
      }
      html.push(`<li>${renderInlineMarkdown(oItem[1])}</li>`);
      continue;
    }

    const quote = line.match(/^\s*>\s?(.*)$/);
    if (quote) {
      flushPara();
      closeLists();
      html.push(`<blockquote>${renderInlineMarkdown(quote[1])}</blockquote>`);
      continue;
    }

    para.push(line);
  }

  if (inCode) {
    html.push(`<pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
  }
  flushPara();
  closeLists();
  return html.join("");
}

function setConversationTitle(title) {
  conversationTitleEl.textContent = String(title || "").trim() || "对话";
}

function getStoredConversationId() {
  try {
    return localStorage.getItem(ACTIVE_CONVERSATION_STORAGE_KEY) || "";
  } catch (_) {
    return "";
  }
}

function storeActiveConversationId(conversationId) {
  try {
    if (conversationId) {
      localStorage.setItem(ACTIVE_CONVERSATION_STORAGE_KEY, conversationId);
    } else {
      localStorage.removeItem(ACTIVE_CONVERSATION_STORAGE_KEY);
    }
  } catch (_) {}
}

function formatConversationTime(ts) {
  const num = Number(ts);
  if (!Number.isFinite(num) || num <= 0) return "";
  const d = new Date(num * 1000);
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  if (sameDay) return `今天 ${hh}:${mm}`;
  return `${d.getMonth() + 1}/${d.getDate()} ${hh}:${mm}`;
}

function upsertConversationMeta(meta) {
  if (!meta || !meta.id) return;
  const idx = conversations.findIndex((item) => item.id === meta.id);
  if (idx >= 0) {
    conversations[idx] = { ...conversations[idx], ...meta };
  } else {
    conversations.unshift(meta);
  }
  conversations.sort((a, b) => (Number(b.updated_at || 0) - Number(a.updated_at || 0)));
}

function renderConversationList() {
  if (!conversationListEl) return;
  if (!Array.isArray(conversations) || conversations.length === 0) {
    const emptyMsg = conversationSearchQuery ? "未找到匹配的会话" : "暂无会话";
    conversationListEl.innerHTML = `<div class="conversation-item muted">${emptyMsg}</div>`;
    return;
  }

  conversationListEl.innerHTML = "";
  conversations.forEach((item) => {
    const row = document.createElement("div");
    row.className = `conversation-item${item.id === activeConversationId ? " active" : ""}`;
    row.dataset.conversationId = item.id;

    const title = document.createElement("div");
    title.className = "conversation-item-title";
    title.textContent = item.title || "新对话";

    const actions = document.createElement("div");
    actions.className = "conversation-actions";

    const renameBtn = document.createElement("button");
    renameBtn.type = "button";
    renameBtn.className = "rename-btn";
    renameBtn.textContent = "重命名";
    renameBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      startRename(item.id, title, actions, row);
    });

    const deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.className = "delete-btn";
    deleteBtn.textContent = "删除";
    deleteBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      confirmDeleteConversation(item.id);
    });

    actions.appendChild(renameBtn);
    actions.appendChild(deleteBtn);

    const preview = document.createElement("div");
    preview.className = "conversation-item-preview";
    preview.textContent = item.preview || "还没有消息";

    const meta = document.createElement("div");
    meta.className = "conversation-item-meta";
    meta.textContent = `${formatConversationTime(item.updated_at)}${item.message_count ? ` · ${item.message_count} 条消息` : ""}`;

    row.appendChild(title);
    row.appendChild(actions);
    row.appendChild(preview);
    row.appendChild(meta);

    row.addEventListener("click", async () => {
      if (isGenerating()) {
        notifyBlockedSend("正在生成中，暂不可切换会话");
        return;
      }
      if (row.querySelector(".rename-input")) return;
      await loadConversation(item.id);
    });

    conversationListEl.appendChild(row);
  });
}

function startRename(conversationId, titleEl, actionsEl, rowEl) {
  const currentTitle = titleEl.textContent || "新对话";
  const input = document.createElement("input");
  input.type = "text";
  input.className = "rename-input";
  input.value = currentTitle;
  input.maxLength = 120;

  titleEl.replaceWith(input);
  actionsEl.style.display = "none";
  input.focus();
  input.select();

  const finishRename = async () => {
    const newTitle = input.value.trim();
    if (!newTitle || newTitle === currentTitle) {
      input.replaceWith(titleEl);
      actionsEl.style.display = "";
      return;
    }

    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(conversationId)}/rename`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: newTitle }),
      });
      const data = await res.json();
      if (!res.ok || data.status !== "ok") {
        throw new Error(data.error || "rename_failed");
      }
      titleEl.textContent = newTitle;
      input.replaceWith(titleEl);
      actionsEl.style.display = "";
      const idx = conversations.findIndex((c) => c.id === conversationId);
      if (idx >= 0) {
        conversations[idx].title = newTitle;
      }
      if (conversationId === activeConversationId) {
        setConversationTitle(newTitle);
      }
    } catch (e) {
      titleEl.textContent = currentTitle;
      input.replaceWith(titleEl);
      actionsEl.style.display = "";
    }
  };

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      finishRename();
    } else if (e.key === "Escape") {
      e.preventDefault();
      titleEl.textContent = currentTitle;
      input.replaceWith(titleEl);
      actionsEl.style.display = "";
    }
  });

  input.addEventListener("blur", () => {
    setTimeout(finishRename, 100);
  });
}

async function confirmDeleteConversation(conversationId) {
  const item = conversations.find((c) => c.id === conversationId);
  if (!item) return;

  const title = item.title || "新对话";
  if (!confirm(`确定要删除会话「${title}」吗？此操作不可恢复。`)) {
    return;
  }

  try {
    const res = await fetch(`/api/conversations/${encodeURIComponent(conversationId)}`, {
      method: "DELETE",
    });
    const data = await res.json();
    if (!res.ok || data.status !== "ok") {
      throw new Error(data.error || "delete_failed");
    }

    const wasActive = conversationId === activeConversationId;
    conversations = conversations.filter((c) => c.id !== conversationId);
    renderConversationList();

    if (wasActive) {
      if (conversations.length > 0) {
        await loadConversation(conversations[0].id);
      } else {
        await createConversationAndSelect();
      }
    }
  } catch (e) {
    alert("删除失败，请重试。");
  }
}

function renderEmptyState() {
  chatList.innerHTML = "";
  const empty = document.createElement("div");
  empty.className = "chat-empty";
  empty.textContent = "这是新的聊天窗口，皇上龙体万安！";
  chatList.appendChild(empty);
  autoScrollEnabled = true;
  scrollToBottom(true);
}

function addMessage(role, text, opts = {}) {
  const row = document.createElement("div");
  row.className = `row ${role}`;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  const quoteText = String(opts.quote || "").trim();
  if (role === "assistant") {
    bubble.classList.add("markdown");
    bubble.innerHTML = renderMarkdown(text);
    appendBubbleActions(bubble, text, opts);
  } else {
    if (quoteText) {
      bubble.textContent = `引用：${clipText(quoteText, 220)}\n\n${text}`;
    } else {
      bubble.textContent = text;
    }
  }
  row.appendChild(bubble);
  chatList.appendChild(row);
  scrollToBottom();
  return bubble;
}

async function recordExperience(messageId, buttonEl) {
  if (!activeConversationId || !messageId || !buttonEl) return;
  buttonEl.disabled = true;
  const previous = buttonEl.textContent;
  const cancelMode = buttonEl.dataset.saved === "true";
  buttonEl.textContent = cancelMode ? "取消中..." : "计入中...";
  try {
    const res = await fetch(`/api/conversations/${encodeURIComponent(activeConversationId)}/record-experience`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message_id: messageId }),
    });
    const data = await res.json();
    if (!res.ok || data.status !== "ok" || !data.conversation) {
      throw new Error(data.error || "record_experience_failed");
    }
    upsertConversationMeta(data.conversation);
    renderConversationList();
    renderConversationMessages(data.conversation.messages || []);
  } catch (_) {
    buttonEl.disabled = false;
    buttonEl.textContent = previous || "计入经验";
  }
}

function appendBubbleActions(bubble, fullText, opts = {}) {
  const old = bubble.querySelector(".bubble-actions");
  if (old) old.remove();
  const actions = document.createElement("div");
  actions.className = "bubble-actions";
  const quoteBtn = document.createElement("button");
  quoteBtn.className = "quote-btn";
  quoteBtn.type = "button";
  quoteBtn.textContent = "引用追问";
  quoteBtn.addEventListener("click", () => {
    const plain = String(fullText || "").replace(/\s+/g, " ").trim();
    setActiveQuote(plain);
    inputEl.focus();
  });
  actions.appendChild(quoteBtn);

  const experience = opts.experience && typeof opts.experience === "object" ? opts.experience : null;
  const messageId = String(opts.messageId || "").trim();
  if (experience?.eligible && messageId) {
    const expBtn = document.createElement("button");
    expBtn.className = `experience-btn${experience?.saved ? " active" : ""}`;
    expBtn.type = "button";
    expBtn.dataset.saved = experience?.saved ? "true" : "false";
    expBtn.textContent = experience?.saved ? "取消计入经验" : "计入经验";
    expBtn.addEventListener("click", () => recordExperience(messageId, expBtn));
    actions.appendChild(expBtn);
  }

  bubble.appendChild(actions);
}

function splitFlushableMarkdown(buffer) {
  const text = String(buffer || "");
  if (!text) return ["", ""];
  const fenceMatches = text.match(/^```/gm);
  const inOpenFence = ((fenceMatches ? fenceMatches.length : 0) % 2) === 1;

  let idx = -1;
  if (!inOpenFence) {
    idx = text.lastIndexOf("\n\n");
    if (idx < 0 && text.length > 1600) {
      idx = text.lastIndexOf("\n");
    }
  }
  if (idx < 0) return ["", text];
  const sepLen = text.slice(idx, idx + 2) === "\n\n" ? 2 : 1;
  const cut = idx + sepLen;
  return [text.slice(0, cut), text.slice(cut)];
}

function createAssistantStreamingBubble(initialText = "正在思考...") {
  const row = document.createElement("div");
  row.className = "row assistant";
  const bubble = document.createElement("div");
  bubble.className = "bubble markdown";
  const staticLayer = document.createElement("div");
  staticLayer.className = "stream-static";
  const liveLayer = document.createElement("div");
  liveLayer.className = "stream-live";
  bubble.appendChild(staticLayer);
  bubble.appendChild(liveLayer);
  row.appendChild(bubble);
  chatList.appendChild(row);
  scrollToBottom();

  let renderedFullText = "";
  let pendingBuffer = "";
  let rafScheduled = false;
  let latestTargetText = String(initialText || "");

  const applyRender = (forceFlush = false) => {
    if (latestTargetText.length < renderedFullText.length) {
      renderedFullText = "";
      pendingBuffer = "";
      staticLayer.innerHTML = "";
      liveLayer.innerHTML = "";
    }
    const delta = latestTargetText.slice(renderedFullText.length);
    if (delta) {
      pendingBuffer += delta;
      renderedFullText = latestTargetText;
    }

    let flushChunk = "";
    if (forceFlush) {
      flushChunk = pendingBuffer;
      pendingBuffer = "";
    } else {
      const [flushable, remain] = splitFlushableMarkdown(pendingBuffer);
      flushChunk = flushable;
      pendingBuffer = remain;
    }

    if (flushChunk) {
      staticLayer.insertAdjacentHTML("beforeend", renderMarkdown(flushChunk));
    }
    liveLayer.innerHTML = pendingBuffer ? renderMarkdown(pendingBuffer) : "";
    scrollToBottom();
  };

  const scheduleRender = () => {
    if (rafScheduled) return;
    rafScheduled = true;
    requestAnimationFrame(() => {
      rafScheduled = false;
      applyRender(false);
    });
  };

  latestTargetText = String(initialText || "");
  applyRender(true);

  return {
    update(nextText) {
      latestTargetText = String(nextText || "");
      scheduleRender();
    },
    finalize(fullText) {
      latestTargetText = String(fullText || "");
      if (rafScheduled) {
        rafScheduled = false;
      }
      // 终态以最终文本为准做一次全量重绘，避免流式增量阶段的残留/重复片段。
      staticLayer.innerHTML = renderMarkdown(latestTargetText);
      liveLayer.innerHTML = "";
      appendBubbleActions(bubble, latestTargetText, {});
      scrollToBottom();
    },
    row,
  };
}

function createLiveProcessCard() {
  const row = document.createElement("div");
  row.className = "row assistant";
  const card = document.createElement("div");
  card.className = "process-card";
  const title = document.createElement("div");
  title.className = "process-title";
  title.textContent = "分析流程（实时）";
  const body = document.createElement("div");
  card.appendChild(title);
  card.appendChild(body);
  row.appendChild(card);
  chatList.appendChild(row);
  scrollToBottom();

  return {
    append(event) {
      const line = document.createElement("div");
      line.className = "process-line";
      const stage = STAGE_LABELS[event?.stage] || event?.stage || "处理中";
      const message = (event?.message || "").toString();
      line.textContent = `- ${stage}: ${message}`;
      body.appendChild(line);
      scrollToBottom();
    },
    markDone() {
      title.textContent = "分析流程（完成）";
    },
    markError() {
      title.textContent = "分析流程（失败）";
    },
  };
}

function renderConversationMessages(messages) {
  chatList.innerHTML = "";
  const items = Array.isArray(messages) ? messages : [];
  if (items.length === 0) {
    renderEmptyState();
    return;
  }
  items.forEach((item) => {
    if (!item || !item.role) return;
    if (item.role !== "user" && item.role !== "assistant") return;
    addMessage(item.role, item.content || "", {
      quote: item.quote || "",
      messageId: item.id || "",
      experience: item.meta?.experience || null,
    });
  });
  autoScrollEnabled = true;
  scrollToBottom(true);
}

async function loadHealth() {
  try {
    const suffix = activeConversationId ? `?conversation_id=${encodeURIComponent(activeConversationId)}` : "";
    const res = await fetch(`/api/health${suffix}`);
    if (!res.ok) return;
    const data = await res.json();
    personaEl.textContent = data.persona || "未知";
  } catch (_) {
    personaEl.textContent = "离线";
  }
}

async function loadRuntimeConfig() {
  try {
    const res = await fetch("/api/config");
    if (!res.ok) return;
    const data = await res.json();
    if (data?.timeouts) {
      const rt = Number(data.timeouts.request_total_ms);
      const idle = Number(data.timeouts.stream_idle_ms);
      const backend = Number(data.timeouts.backend_model_ms);
      if (Number.isFinite(rt) && rt >= 10000) REQUEST_TOTAL_TIMEOUT_MS = rt;
      if (Number.isFinite(idle) && idle >= 5000) STREAM_IDLE_TIMEOUT_MS = idle;
      if (Number.isFinite(backend) && backend >= 5000) BACKEND_MODEL_TIMEOUT_MS = backend;
    }
    if (data?.error_hints && typeof data.error_hints === "object") {
      ERROR_HINTS = { ...ERROR_HINTS, ...data.error_hints };
    }
  } catch (_) {}
}

async function loadSkills() {
  if (!skillsListEl) return;
  try {
    const res = await fetch("/api/skills");
    const data = await res.json();
    if (!res.ok || data.status !== "ok") {
      skillsListEl.innerHTML = '<div class="skill-item muted">技能加载失败</div>';
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    if (items.length === 0) {
      skillsListEl.innerHTML = '<div class="skill-item muted">暂无技能</div>';
      return;
    }
    skillsListEl.innerHTML = "";
    items.forEach((item) => {
      const card = document.createElement("div");
      card.className = "skill-item";
      const name = document.createElement("div");
      name.className = "skill-name";
      name.textContent = item.name || "unknown";
      const desc = document.createElement("div");
      desc.className = "skill-desc";
      desc.textContent = item.description || "";
      card.appendChild(name);
      card.appendChild(desc);
      skillsListEl.appendChild(card);
    });
  } catch (_) {
    skillsListEl.innerHTML = '<div class="skill-item muted">技能加载失败</div>';
  }
}

async function fetchConversations(search = "") {
  const query = search ? `?search=${encodeURIComponent(search)}` : "";
  const res = await fetch(`/api/conversations${query}`);
  const data = await res.json();
  if (!res.ok || data.status !== "ok") {
    throw new Error("load_conversations_failed");
  }
  return Array.isArray(data.items) ? data.items : [];
}

async function refreshConversationList(preferredId = activeConversationId) {
  conversations = await fetchConversations(conversationSearchQuery);
  if (preferredId && conversations.some((item) => item.id === preferredId)) {
    activeConversationId = preferredId;
  } else if (!activeConversationId && conversations.length > 0) {
    activeConversationId = conversations[0].id;
  }
  renderConversationList();
}

async function searchConversations(query) {
  conversationSearchQuery = query.trim();
  if (conversationSearchTimer) {
    clearTimeout(conversationSearchTimer);
  }
  conversationSearchTimer = setTimeout(async () => {
    try {
      conversations = await fetchConversations(conversationSearchQuery);
      renderConversationList();
    } catch (_) {}
  }, 300);
}

function updateSearchClearButton() {
  if (conversationSearchClearEl) {
    conversationSearchClearEl.classList.toggle("hidden", !conversationSearchQuery);
  }
}

async function createConversationAndSelect() {
  const res = await fetch("/api/conversations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  const data = await res.json();
  if (!res.ok || data.status !== "ok" || !data.conversation?.id) {
    throw new Error("create_conversation_failed");
  }
  const conversation = data.conversation;
  upsertConversationMeta(conversation);
  activeConversationId = conversation.id;
  storeActiveConversationId(activeConversationId);
  renderConversationList();
  await loadConversation(activeConversationId);
}

async function loadConversation(conversationId) {
  const res = await fetch(`/api/conversations/${encodeURIComponent(conversationId)}`);
  const data = await res.json();
  if (!res.ok || data.status !== "ok" || !data.conversation) {
    throw new Error("conversation_not_found");
  }
  const conversation = data.conversation;
  activeConversationId = conversation.id;
  storeActiveConversationId(activeConversationId);
  upsertConversationMeta(conversation);
  renderConversationList();
  setConversationTitle(conversation.title || "新对话");
  personaEl.textContent = conversation.persona_display_name || "未知";
  renderConversationMessages(conversation.messages || []);
}

async function ensureConversationLoaded() {
  const preferred = getStoredConversationId();
  await refreshConversationList(preferred);
  if (!Array.isArray(conversations) || conversations.length === 0) {
    await createConversationAndSelect();
    return;
  }
  const targetId = preferred && conversations.some((item) => item.id === preferred)
    ? preferred
    : conversations[0].id;
  await loadConversation(targetId);
}

async function handleNewConversation() {
  if (isGenerating()) {
    notifyBlockedSend("正在生成中，暂不可新建会话");
    return;
  }
  setActiveQuote("");
  await createConversationAndSelect();
  inputEl.focus();
}

async function sendMessage() {
  if (isGenerating()) {
    notifyBlockedSend();
    return;
  }
  const text = inputEl.value.trim();
  if (!text) return;

  if (!activeConversationId) {
    await ensureConversationLoaded();
  }

  const runId = `r_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
  activeRunId = runId;
  applyUiState(UI_STATE.GENERATING);
  armBusyWatchdog(runId);

  const quoteToSend = activeQuote;
  inputEl.value = "";
  inputEl.style.height = "auto";
  setActiveQuote("");

  const emptyNode = chatList.querySelector(".chat-empty");
  if (emptyNode) emptyNode.remove();
  addMessage("user", text, { quote: quoteToSend });
  const liveCard = createLiveProcessCard();
  const streamBubble = createAssistantStreamingBubble("正在思考...");
  const controller = new AbortController();
  activeRequestController = controller;
  let terminalState = UI_STATE.DONE;
  let requestTimedOut = false;
  let requestTimeoutTimer = setTimeout(() => {
    requestTimedOut = true;
    try {
      controller.abort("request_total_timeout");
    } catch (_) {}
  }, REQUEST_TOTAL_TIMEOUT_MS);
  let gotAnyStreamPacket = false;
  let stagedReply = "";
  let streamDone = false;
  let finalReplyText = "";
  let finalized = false;
  let resolveRenderDone = null;
  let renderDonePromise = Promise.resolve();
  let schedulePaint = () => {};

  try {
    const streamRes = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: text,
        quote: quoteToSend,
        conversation_id: activeConversationId,
        work_mode: activeWorkMode,
      }),
      signal: controller.signal,
    });

    if (!streamRes.ok || !streamRes.body) {
      terminalState = UI_STATE.ERROR;
      streamBubble.finalize("");
      streamBubble.row.remove();
      liveCard.markError();
      addMessage("assistant", "请求失败：无法建立流式连接");
      return;
    }

    const reader = streamRes.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let renderedChars = 0;
    // 提高流式渲染速度，避免“打字机”过慢造成前段体感卡顿
    const RENDER_CHARS_PER_SECOND = 900;
    let lastPaintTs = 0;
    let paintLoopRunning = false;
    renderDonePromise = new Promise((resolve) => {
      resolveRenderDone = resolve;
    });

    const finalizeRendered = () => {
      if (finalized) return;
      finalized = true;
      streamBubble.finalize(finalReplyText || stagedReply || "");
      if (resolveRenderDone) {
        resolveRenderDone();
        resolveRenderDone = null;
      }
    };

    schedulePaint = () => {
      if (paintLoopRunning) return;
      paintLoopRunning = true;
      const step = (ts) => {
        if (!lastPaintTs) lastPaintTs = ts;
        const deltaMs = Math.max(0, ts - lastPaintTs);
        lastPaintTs = ts;
        const advance = Math.max(8, Math.floor((deltaMs / 1000) * RENDER_CHARS_PER_SECOND));
        if (renderedChars < stagedReply.length) {
          renderedChars = Math.min(stagedReply.length, renderedChars + advance);
          streamBubble.update(stagedReply.slice(0, renderedChars));
          requestAnimationFrame(step);
          return;
        }
        lastPaintTs = 0;
        paintLoopRunning = false;
        if (streamDone) {
          finalizeRendered();
        }
      };
      requestAnimationFrame(step);
    };

    let settled = false;
    const readWithIdleTimeout = async () => {
      let timer = null;
      try {
        return await Promise.race([
          reader.read(),
          new Promise((_, reject) => {
            timer = setTimeout(() => reject(new Error("stream_idle_timeout")), STREAM_IDLE_TIMEOUT_MS);
          }),
        ]);
      } finally {
        if (timer) clearTimeout(timer);
      }
    };

    while (!settled) {
      const { value, done } = await readWithIdleTimeout();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop() || "";

      for (const line of lines) {
        const raw = line.trim();
        if (!raw) continue;
        let packet = null;
        try {
          packet = JSON.parse(raw);
        } catch (_) {
          continue;
        }

        const type = packet?.type || "";
        if (type === "token") {
          if (!gotAnyStreamPacket) {
            gotAnyStreamPacket = true;
            if (requestTimeoutTimer) {
              clearTimeout(requestTimeoutTimer);
              requestTimeoutTimer = null;
            }
          }
          stagedReply += String(packet.delta || "");
          schedulePaint();
          continue;
        }

        if (type === "event") {
          if (!gotAnyStreamPacket) {
            gotAnyStreamPacket = true;
            if (requestTimeoutTimer) {
              clearTimeout(requestTimeoutTimer);
              requestTimeoutTimer = null;
            }
          }
          liveCard.append({
            stage: packet.stage || "处理中",
            message: packet.message || "",
          });
          continue;
        }

        if (type === "done") {
          if (packet.persona) personaEl.textContent = packet.persona;
          if (packet.conversation_title) {
            setConversationTitle(packet.conversation_title);
            upsertConversationMeta({
              id: activeConversationId,
              title: packet.conversation_title,
              updated_at: Math.floor(Date.now() / 1000),
              preview: clipText(packet.reply || stagedReply || "", 96),
            });
            renderConversationList();
          }
          liveCard.markDone();
          finalReplyText = String(packet.reply || stagedReply || "");
          if (finalReplyText.length > stagedReply.length) {
            stagedReply = finalReplyText;
          }
          streamDone = true;
          schedulePaint();
          settled = true;
          break;
        }

        if (type === "error") {
          terminalState = UI_STATE.ERROR;
          streamBubble.finalize("");
          streamBubble.row.remove();
          liveCard.markError();
          const errCode = String(packet.error || "chat_failed");
          const errMsg = String(packet.message || ERROR_HINTS[errCode] || errCode);
          addMessage("assistant", `请求失败：${errMsg}`);
          upsertConversationMeta({
            id: activeConversationId,
            updated_at: Math.floor(Date.now() / 1000),
            preview: `请求失败：${errMsg}`,
          });
          renderConversationList();
          settled = true;
          break;
        }
      }
    }

    if (!settled) {
      if (stagedReply) {
        finalReplyText = stagedReply;
        streamDone = true;
        schedulePaint();
        liveCard.markDone();
      } else {
        terminalState = UI_STATE.ERROR;
        streamBubble.finalize("");
        streamBubble.row.remove();
        liveCard.markError();
        addMessage("assistant", "请求超时：模型响应过慢，请重试。");
      }
    }
    if (streamDone && !finalized) {
      await renderDonePromise;
    }
  } catch (e) {
    if (e?.name === "AbortError") {
      terminalState = UI_STATE.ERROR;
      streamBubble.finalize("");
      streamBubble.row.remove();
      liveCard.markError();
      if (resolveRenderDone) {
        resolveRenderDone();
        resolveRenderDone = null;
      }
      if (requestTimedOut) {
        addMessage("assistant", `请求超时：${ERROR_HINTS.frontend_request_timeout}`);
      }
      return;
    }
    if (String(e?.message || "").includes("stream_idle_timeout")) {
      if (stagedReply && stagedReply.trim()) {
        liveCard.markDone();
        finalReplyText = stagedReply;
        streamDone = true;
        schedulePaint();
        if (!finalized) {
          await renderDonePromise;
        }
        return;
      }
      terminalState = UI_STATE.ERROR;
      streamBubble.finalize("");
      streamBubble.row.remove();
      liveCard.markError();
      if (resolveRenderDone) {
        resolveRenderDone();
        resolveRenderDone = null;
      }
      addMessage("assistant", `请求超时：${ERROR_HINTS.frontend_stream_idle_timeout}`);
      return;
    }
    terminalState = UI_STATE.ERROR;
    streamBubble.finalize("");
    streamBubble.row.remove();
    liveCard.markError();
    if (resolveRenderDone) {
      resolveRenderDone();
      resolveRenderDone = null;
    }
    addMessage("assistant", `网络错误：${String(e)}`);
  } finally {
    if (requestTimeoutTimer) {
      clearTimeout(requestTimeoutTimer);
      requestTimeoutTimer = null;
    }
    if (busyWatchdogTimer) {
      clearTimeout(busyWatchdogTimer);
      busyWatchdogTimer = null;
    }
    if (activeRequestController === controller) {
      activeRequestController = null;
    }
    if (activeRunId === runId) {
      activeRunId = null;
      applyUiState(terminalState);
      settleStateToIdleLater(terminalState, terminalState === UI_STATE.DONE ? 400 : 1200);
    }
    try {
      if (terminalState === UI_STATE.DONE && activeConversationId) {
        await loadConversation(activeConversationId);
      } else {
        await refreshConversationList(activeConversationId);
      }
    } catch (_) {}
    inputEl.focus();
  }
}

sendBtn.addEventListener("click", (e) => {
  e.preventDefault();
  e.stopPropagation();
  if (isGenerating()) {
    notifyBlockedSend();
    return;
  }
  sendMessage();
});

newChatBtn.addEventListener("click", async () => {
  await handleNewConversation();
});

quoteClearBtn.addEventListener("click", () => setActiveQuote(""));

if (workModeSelectEl) {
  workModeSelectEl.addEventListener("change", () => {
    setWorkMode(workModeSelectEl.value, { persist: true });
  });
}

inputEl.addEventListener("input", () => {
  inputEl.style.height = "auto";
  inputEl.style.height = Math.min(inputEl.scrollHeight, 220) + "px";
});

inputEl.addEventListener("keydown", (e) => {
  if (e.isComposing) return;
  if (e.repeat) return;
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    if (isGenerating()) {
      notifyBlockedSend();
      return;
    }
    sendMessage();
  }
});

chatList.addEventListener("scroll", () => {
  autoScrollEnabled = isNearBottom();
});

if (conversationSearchEl) {
  conversationSearchEl.addEventListener("input", () => {
    const query = conversationSearchEl.value;
    updateSearchClearButton();
    searchConversations(query);
  });

  conversationSearchEl.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      conversationSearchEl.value = "";
      conversationSearchQuery = "";
      updateSearchClearButton();
      searchConversations("");
      conversationSearchEl.blur();
    }
  });
}

if (conversationSearchClearEl) {
  conversationSearchClearEl.addEventListener("click", () => {
    conversationSearchEl.value = "";
    conversationSearchQuery = "";
    updateSearchClearButton();
    searchConversations("");
    conversationSearchEl.focus();
  });
}

async function bootstrap() {
  try {
    setWorkMode(getStoredWorkMode(), { persist: false });
    await loadRuntimeConfig();
    applyUiState(UI_STATE.IDLE);
    await loadSkills();
    await ensureConversationLoaded();
    await loadHealth();
    inputEl.focus();
  } catch (e) {
    renderEmptyState();
    setConversationTitle("加载失败");
    personaEl.textContent = "离线";
    if (conversationListEl) {
      conversationListEl.innerHTML = '<div class="conversation-item muted">会话加载失败</div>';
    }
    addMessage("assistant", `初始化失败：${String(e)}`);
  }
}

bootstrap();
