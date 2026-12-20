// 聊天视图：SSE 流式渲染、执行计划卡、工具结果卡、快捷按钮
import {
  store, bus, adoptPersistedSession, isDraftSessionId, invalidateSessionDetail,
  markSessionListMutation, reviveSession, invalidateSessionRuns, sessionRunEpoch,
  markSessionDetailStale,
} from "./state.js";
import { api } from "./api.js";
import { renderMarkdown } from "./markdown.js";
import { el } from "./components.js";
import { openReportDrawer, closeReportDrawer } from "./report-drawer.js";
import { renderReportSummary } from "./report-renderer.js";

const scrollEl = () => document.getElementById("chatScroll");

export function clearChatScroll() {
  scrollEl().innerHTML = "";
}

function appendBubble(role, node) {
  const wrap = el("div", `msg ${role}`);
  wrap.appendChild(node);
  scrollEl().appendChild(wrap);
  scrollEl().scrollTop = scrollEl().scrollHeight;
  return wrap;
}

function mdDiv(text) {
  const div = el("div", "md");
  div.innerHTML = renderMarkdown(text);
  return div;
}

function thinkingDetails(text, active = false, open = false, onToggle = null) {
  if (typeof text !== "string" || !text.trim() || text.trim() === "思考中...") return null;
  const details = el("details", "message-thinking");
  details.open = open;
  const summary = el("summary", "message-thinking-summary");
  summary.appendChild(el("span", "message-thinking-icon", "✳"));
  summary.appendChild(el("span", "message-thinking-label", active ? "思考中…" : "思考过程"));
  summary.appendChild(el("span", "message-thinking-chevron", "›"));
  details.appendChild(summary);
  const body = el("div", "message-thinking-body");
  body.textContent = text;
  details.appendChild(body);
  if (onToggle) summary.addEventListener("click", () => onToggle(!details.open));
  return details;
}

function assistantIdentity() {
  const node = el("div", "assistant-identity");
  node.appendChild(el("span", "assistant-identity-icon", "✳"));
  node.appendChild(el("span", "", "Stock Robot"));
  return node;
}

const historyThinkingOpen = new Map();

function assistantMessage(content, thinking = "", _duration = null, message = {}) {
  const node = el("div", "assistant-message");
  node.appendChild(assistantIdentity());
  const foldKey = message.historyRunId || `${store.currentSessionId}:${messageId(message)}`;
  const details = thinkingDetails(thinking, false, historyThinkingOpen.get(foldKey) === true,
    (open) => { historyThinkingOpen.set(foldKey, open); });
  if (details) node.appendChild(details);
  if (content) node.appendChild(mdDiv(content));
  if (message.run_status && message.run_status !== "completed") {
    node.appendChild(interruptedCard(() => sendMessage(message.retry_prompt),
      message.run_error || "上次回复未确认完成"));
  }
  return node;
}

function mergeHistoryRuns(messages, runs, activeRuns) {
  // 正在流式输出的轮次由页面上的实时气泡呈现，恢复历史时跳过它们的副本。
  const activeIds = new Set(activeRuns.map(run => run.serverRunId));
  const liveAssistantIds = new Set(runs.filter(run => activeIds.has(run.run_id))
    .map(run => String(run.assistant_message_id)));
  messages = messages.filter(m => m.role !== "assistant" || !liveAssistantIds.has(String(messageId(m))));
  const saved = runs.filter(run => !activeIds.has(run.run_id));
  const byAssistant = new Map(saved.filter(run => run.assistant_message_id != null)
    .map(run => [String(run.assistant_message_id), run]));
  // 中断或失败时可能还没有助手消息，按用户消息 ID 找回该轮已保存的内容和状态。
  const byUser = new Map(saved.filter(run => run.assistant_message_id == null)
    .map(run => [String(run.user_message_id), run]));
  const prompts = new Map(messages.filter(m => m.role === "user").map(m => [String(messageId(m)), m.content]));
  const result = [];
  let pending = null;
  const decorate = (m, run) => ({ ...m, content: run.content, thinking: run.thinking,
    run_status: run.status, run_error: run.error, historyRunId: run.run_id,
    retry_prompt: prompts.get(String(run.user_message_id)) || "" });
  const flush = () => {
    if (pending) result.push(decorate({ role: "assistant" }, pending));
    pending = null;
  };
  for (const m of messages) {
    if (m.role === "user") flush();
    const run = byAssistant.get(String(messageId(m)));
    result.push(run ? decorate(m, run) : m);
    if (m.role === "user") pending = byUser.get(String(messageId(m))) || null;
  }
  flush();
  return result;
}

function appendUser(text) {
  appendBubble("user", mdDiv(text));
}

const RESEARCH_SUGGESTIONS = [
  { icon: "📈", title: "分析一只 A 股", detail: "输入股票代码，生成完整研报", prompt: "分析 600519 贵州茅台的基本面与估值" },
  { icon: "⚖️", title: "对比两家公司", detail: "从财务、估值、技术面比较", prompt: "比较 000001 平安银行与 600036 招商银行" },
  { icon: "🧭", title: "发现行业机会", detail: "按行业筛选并追踪信号", prompt: "分析当前值得关注的行业机会" },
  { icon: "📰", title: "解读最新公告", detail: "提炼风险与关键变化", prompt: "解读我关注股票的最新公告" },
];

function renderEmptyChat() {
  // 为未开始的会话显示可直接发起的研究示例，按钮复用聊天发送入口。
  const empty = el("section", "chat-empty");
  empty.appendChild(el("div", "chat-empty-eyebrow", "投研工作台"));
  empty.appendChild(el("div", "chat-empty-title", "开始一项新的研究"));
  empty.appendChild(el("div", "chat-empty-subtitle", "选择一个方向，或直接输入你的投资研究问题"));
  const grid = el("div", "research-suggestion-grid");
  for (const suggestion of RESEARCH_SUGGESTIONS) {
    const button = el("button", "research-suggestion");
    button.type = "button";
    button.appendChild(el("span", "research-suggestion-icon", suggestion.icon));
    const copy = el("span", "research-suggestion-copy");
    copy.appendChild(el("strong", "", suggestion.title));
    copy.appendChild(el("span", "", suggestion.detail));
    button.appendChild(copy);
    button.addEventListener("click", () => {
      const input = document.getElementById("chatInput");
      input.value = suggestion.prompt;
      input.focus();
    });
    grid.appendChild(button);
  }
  empty.appendChild(grid);
  scrollEl().appendChild(empty);
}

function syncSuggestionVisibility(messages) {
  const empty = scrollEl().querySelector(".chat-empty");
  if (empty) empty.hidden = messages.some((message) => message.role === "user");
}

function artifactMessageId(artifact) {
  return artifact?.message_id ?? artifact?.messageId ?? null;
}

function messageId(message) {
  return message?.message_id ?? message?.id ?? null;
}

function artifactId(artifact) {
  return artifact?.artifact_id ?? artifact?.id ?? null;
}

function cacheArtifact(sessionId, artifact, persisted = true) {
  if (!sessionId || !artifact) return null;
  const cached = { ...artifact, session_id: artifact.session_id ?? sessionId, persisted };
  const artifacts = store.sessionArtifacts[sessionId] || [];
  const id = artifactId(cached);
  const index = id == null ? -1 : artifacts.findIndex((item) => artifactId(item) === id);
  if (index >= 0) artifacts[index] = cached;
  else artifacts.push(cached);
  store.sessionArtifacts[sessionId] = artifacts;
  return cached;
}

function reportSummary(artifact) {
  const card = renderReportSummary(artifact);
  if (artifact?.persisted === false) {
    card.appendChild(el("div", "report-summary-persist-warning",
      "本轮报告可查看，但未保存到历史记录"));
  }
  const button = card.querySelector(".report-summary-open");
  if (button) {
    button.addEventListener("click", () => openReportDrawer(artifact, button));
  }
  return card;
}

function appendReportSummary(artifact, parent = null) {
  const card = reportSummary(artifact);
  if (parent) parent.appendChild(card);
  else appendBubble("agent", card);
  return card;
}

// 并发守卫绑定到具体 run；clear/delete 可释放旧 run，且旧 finally 不会释放新 run。
let activeSendingRun = null;
let localRunSequence = 0;

function releaseSending(run, focus = false) {
  if (activeSendingRun !== run) return;
  activeSendingRun = null;
  const sendBtn = document.getElementById("sendBtn");
  const input = document.getElementById("chatInput");
  if (sendBtn) sendBtn.disabled = false;
  if (focus && input) input.focus();
}

function interruptedCard(retry, message = "连接中断") {
  const card = el("div", "error-card");
  card.appendChild(el("div", "error-title", message));
  const btn = el("button", "btn-retry", "重试");
  btn.addEventListener("click", () => {
    card.remove();
    retry();
  });
  card.appendChild(btn);
  return card;
}

function runIsValid(run) {
  if (run.cancelled || !run.sessionId) return false;
  return !store.sessionTombstones[run.sessionId]
    && run.epoch === sessionRunEpoch(run.sessionId);
}

function removeRun(run) {
  run.cancelled = true;
  run.abortController?.abort();
  run.done = true;
  run.mount?.remove();
  if (run.sessionId) {
    store.sessionRuns[run.sessionId] = (store.sessionRuns[run.sessionId] || [])
      .filter((item) => item !== run);
  }
}

export function cancelSessionRuns(sessionId) {
  invalidateSessionRuns(sessionId);
  for (const run of store.sessionRuns[sessionId] || []) {
    releaseSending(run);
    removeRun(run);
  }
  store.sessionRuns[sessionId] = [];
}

function buildRunBubble(run) {
  // 为流式轮次构造包含思考、正文和状态的气泡，通过轮次标识接收后续更新。
  const wrap = el("div", "msg agent");
  wrap.dataset.runId = run.id;
  const content = el("div", "assistant-message");
  wrap.appendChild(content);
  content.appendChild(assistantIdentity());
  const details = thinkingDetails(run.thinking, !run.done && run.phase === "thinking",
    run.thinkingOpen !== false, (open) => { run.thinkingOpen = open; run.thinkingTouched = true; });
  if (details) content.appendChild(details);
  if (!run.done && !run.error && !run.interrupted) {
    const toolsRunning = Object.values(run.toolCalls).some(tool => tool.status === "running");
    const label = toolsRunning ? "正在查询资料…" : run.phase === "answer" ? "正在生成回答…"
      : run.phase === "thinking" ? "思考中…" : run.progress?.label || "正在准备回复…";
    const status = el("div", "message-run-status", label);
    status.setAttribute("role", "status");
    content.appendChild(status);
  }
  for (const answer of run.answers) content.appendChild(mdDiv(answer));
  for (const artifact of run.artifacts) appendReportSummary(artifact, content);
  if (run.error || run.interrupted) {
    content.appendChild(interruptedCard(() => sendMessage(run.message),
      run.error || run.interruptedMessage || "连接中断"));
  }
  return wrap;
}

function renderRun(run) {
  if (!runIsValid(run) || store.currentSessionId !== run.sessionId) return;
  const scroll = scrollEl();
  if (run.mount && Array.from(scroll.children).includes(run.mount)) run.mount.remove();
  const bubble = buildRunBubble(run);
  scroll.appendChild(bubble);
  scroll.scrollTop = scroll.scrollHeight;
  run.mount = bubble;
}

export function renderSessionRuns(sessionId) {
  for (const run of store.sessionRuns[sessionId] || []) {
    if (run.done) continue;
    run.mount = null;
    renderRun(run);
  }
}

export function renderMessageHistory(messages, artifacts = [], runs = []) {
  // 把消息、保存的轮次和报告成果合并回会话时间线，再恢复仍在运行的回复。
  clearChatScroll();
  const activeRuns = (store.sessionRuns[store.currentSessionId] || [])
    .filter((run) => !run.done);
  messages = mergeHistoryRuns(messages, runs, activeRuns);
  const liveArtifacts = activeRuns.flatMap((run) => run.artifacts);
  const liveArtifactIds = new Set(liveArtifacts
    .map((artifact) => artifactId(artifact)).filter((id) => id != null));
  const restoredArtifacts = artifacts.filter(
    (artifact) => !liveArtifacts.includes(artifact)
      && !liveArtifactIds.has(artifactId(artifact)),
  );
  const linked = new Map();
  for (const artifact of restoredArtifacts) {
    const id = artifactMessageId(artifact);
    if (id == null) continue;
    const key = String(id);
    const values = linked.get(key) || [];
    values.push(artifact);
    linked.set(key, values);
  }
  const rendered = new Set();
  // 工具消息的报告卡片延迟到同轮 assistant 正文之后渲染（查看入口位于正文下方）
  const pendingCards = [];
  for (const m of messages) {
    if (m.role === "user") {
      appendUser(m.content);
    } else if (m.role === "tool") {
      const id = messageId(m);
      for (const artifact of id == null ? [] : (linked.get(String(id)) || [])) {
        pendingCards.push(artifact);
        rendered.add(artifact);
      }
    } else if (m.role === "assistant") {
      appendBubble("agent", assistantMessage(
        m.content, m.thinking || "", null, m));
      for (const artifact of pendingCards) {
        appendReportSummary(artifact);
      }
      pendingCards.length = 0;
      const id = messageId(m);
      for (const artifact of id == null ? [] : (linked.get(String(id)) || [])) {
        appendReportSummary(artifact);
        rendered.add(artifact);
      }
    }
    // system 消息不展示
  }
  for (const artifact of pendingCards) appendReportSummary(artifact);
  const remaining = restoredArtifacts.filter((artifact) => !rendered.has(artifact));
  if (remaining.length) {
    const section = el("section", "artifact-history-orphans");
    section.appendChild(el("div", "artifact-history-title", "研究成果"));
    for (const artifact of remaining) appendReportSummary(artifact, section);
    scrollEl().appendChild(section);
  }
  renderSessionRuns(store.currentSessionId);
  const hasRuns = (store.sessionRuns[store.currentSessionId] || []).some((run) => !run.done);
  if (!messages.length && !restoredArtifacts.length && !hasRuns) renderEmptyChat();
  syncSuggestionVisibility(messages);
}

export async function sendMessage(text) {
  // 管理一次发送从本地气泡到服务端轮次的生命周期。收到会话和轮次 ID 后，用它们关联后续事件与成果。
  const msg = String(text || "").trim();
  if (!msg || activeSendingRun) return;
  const empty = scrollEl().querySelector(".chat-empty");
  if (empty) empty.hidden = true;
  let run = null;
  try {
    const initialSessionId = store.currentSessionId;
    let streamSid = initialSessionId;
    let userCached = false;
    run = {
      id: `local-run-${++localRunSequence}`,
      sessionId: null,
      message: msg,
      startedAt: Date.now(),
      thinking: "",
      phase: "preparing",
      thinkingTouched: false,
      bodyStarted: false,
      serverRunId: null,
      thinkingOpen: true,
      progress: null,
      toolCalls: {},
      resultTools: [],
      answers: [],
      answerStreamed: false,
      artifacts: [],
      error: "",
      interrupted: false,
      interruptedMessage: "",
      done: false,
      cancelled: false,
      abortController: new AbortController(),
      epoch: null,
      committed: false,
      mount: null,
    };
    activeSendingRun = run;
    const attachRun = (sessionId) => {
      if (run.sessionId === sessionId) return;
      if (store.sessionTombstones[sessionId]) return;
      run.sessionId = sessionId;
      run.epoch = sessionRunEpoch(sessionId);
      const runs = store.sessionRuns[sessionId] || [];
      if (!runs.includes(run)) runs.push(run);
      store.sessionRuns[sessionId] = runs;
    };
    const adoptSession = (sessionId) => {
      // 将服务端会话与本地草稿关联前核对轮次和删除状态，避免迟到事件恢复已删除的会话。
      if (!sessionId || (streamSid && streamSid !== sessionId
          && !isDraftSessionId(streamSid))) return false;
      if (store.sessionTombstones[sessionId] || run.cancelled) return false;
      if (run.sessionId && !runIsValid(run)) return false;
      const draftId = isDraftSessionId(streamSid) && streamSid !== sessionId
        ? streamSid : null;
      if (draftId) {
        adoptPersistedSession(draftId, sessionId);
        streamSid = sessionId;
        if (!runIsValid(run)) return false;
        markSessionListMutation();
      }
      if (!streamSid) streamSid = sessionId;
      if (!userCached) {
        if (initialSessionId === null) reviveSession(sessionId);
        else invalidateSessionDetail(sessionId);
        if (!isDraftSessionId(sessionId)) markSessionListMutation();
        (store.sessionMessages[sessionId] = store.sessionMessages[sessionId] || [])
          .push({ role: "user", content: msg });
        userCached = true;
      }
      attachRun(sessionId);
      if (!runIsValid(run)) return false;
      if (store.currentSessionId === initialSessionId) store.currentSessionId = sessionId;
      return true;
    };
    if (streamSid) adoptSession(streamSid);
    appendUser(msg);
    const input = document.getElementById("chatInput");
    input.value = "";   // 发送时即清空，流结束不再清（避免吞掉期间新输入）
    const sendBtn = document.getElementById("sendBtn");
    const finish = () => releaseSending(run, true);
    sendBtn.disabled = true;
    if (streamSid) {
      renderRun(run);
    } else {
      run.mount = buildRunBubble(run);
      scrollEl().appendChild(run.mount);
    }

    const beginAnswer = () => {
      run.phase = "answer";
      if (!run.bodyStarted && !run.thinkingTouched) run.thinkingOpen = false;
      run.bodyStarted = true;
    };
    const handlers = {
      session: (e) => {
        if (!adoptSession(e.session_id)) return;
        run.serverRunId = e.run_id;
        run.userMessageId = e.user_message_id;
        renderRun(run);
      },
      session_title: (e) => {
        // 接收生成的标题前确认轮次归属，保留用户手工修改的标题。
        const sessionId = e.session_id || streamSid;
        if (!adoptSession(sessionId) || sessionId !== streamSid) return;
        const existing = store.sessionDetails[sessionId] || {};
        if (existing.title_source === "manual") return;
        markSessionListMutation();
        store.sessionDetails[sessionId] = {
          ...existing,
          session_id: sessionId,
          title: e.title || "新会话",
          title_source: e.title_source || "llm",
          titleRevision: Number(existing.titleRevision || 0) + 1,
          updated_at: Date.now() / 1000,
        };
        const event = new Event("session-title");
        event.sessionId = sessionId;
        event.title = e.title || "新会话";
        bus.dispatchEvent(event);
        renderRun(run);
      },
      artifact: (e) => {
        const artifact = e.artifact;
        const sessionId = artifact?.session_id || streamSid;
        if (!artifact || !adoptSession(sessionId) || sessionId !== streamSid) return;
        const cached = cacheArtifact(sessionId, artifact, e.persisted !== false);
        if (!cached) return;
        const id = artifactId(cached);
        const index = id == null ? -1
          : run.artifacts.findIndex((item) => artifactId(item) === id);
        if (index >= 0) run.artifacts[index] = cached;
        else run.artifacts.push(cached);
        renderRun(run);
      },
      thinking: (e) => {
        if (!runIsValid(run) || run.done) return;
        if (typeof e.content === "string" && e.content.trim()) {
          run.thinking += e.content;
          run.phase = "thinking";
        }
        renderRun(run);
      },
      tool_call: (e) => {
        if (!runIsValid(run) || run.done) return;
        run.phase = "tool";
        const key = e.run_id || "default";
        run.toolCalls[key] = {
          tool: e.tool,
          args: e.args,
          symbol: e.symbol ?? e.args?.symbol,
          content: "调用中…",
          status: "running",
        };
        renderRun(run);
      },
      tool_result: (e) => {
        if (!runIsValid(run) || run.done) return;
        const key = e.run_id || "default";
        run.toolCalls[key] = {
          ...(run.toolCalls[key] || { tool: e.tool || "tool" }),
          content: e.content || "",
          status: e.status || "done",
          symbol: e.symbol ?? run.toolCalls[key]?.symbol,
          message_id: e.message_id ?? run.toolCalls[key]?.message_id,
        };
        renderRun(run);
      },
      progress: (e) => {
        if (!runIsValid(run) || run.done) return;
        run.progress = e;
        run.phase = "preparing";
        renderRun(run);
      },
      error: (e) => {
        if (!runIsValid(run) || run.done) return;
        run.error = e.message || "处理请求时出错";
        run.done = true;
        if (streamSid) markSessionDetailStale(streamSid);
        renderRun(run);
        bus.dispatchEvent(new Event("chat-done"));
      },
      text: (e) => {
        if (!runIsValid(run) || run.done) return;
        if (typeof e.thinking === "string" && e.thinking.trim()) {
          run.thinking = e.thinking;

        }
        beginAnswer();
        if (e.content) {
          // 流式片段已展示时，最终事件携带的是完整正文，替换而非重复追加。
          run.answers = run.answerStreamed ? [e.content] : [...run.answers, e.content];
        }
        renderRun(run);
        bus.dispatchEvent(new Event("chat-done"));
      },
      text_delta: (e) => {
        if (!runIsValid(run) || run.done || !e.content) return;
        beginAnswer();
        run.answerStreamed = true;
        if (!run.answers.length) run.answers.push("");
        run.answers[run.answers.length - 1] += e.content;
        renderRun(run);
      },
      done: () => {
        if (!runIsValid(run)) return;
        run.done = true;
        if (streamSid && !run.committed && (run.answers.length || run.thinking || run.error)) {
          (store.sessionMessages[streamSid] = store.sessionMessages[streamSid] || [])
            .push({ role: "assistant", content: run.answers.join("\n\n"), thinking: run.thinking,
              run_status: run.error ? "failed" : "completed", run_error: run.error,
              retry_prompt: run.message });
          run.committed = true;
        }
        if (streamSid) markSessionDetailStale(streamSid);
        renderRun(run);
        if (streamSid) store.sessionRuns[streamSid] = (store.sessionRuns[streamSid] || []).filter(item => item !== run);
        finish();
      },
    };
    try {
      let closed = false;
      const onDone = handlers.done;
      handlers.done = () => { closed = true; onDone(); };
      await api.chatStream(msg, streamSid, handlers, run.abortController.signal);
      if (!closed && !run.done) throw new Error("连接中断");
    } catch {
      if (run.cancelled) return;
      run.done = true;
      if (streamSid) markSessionDetailStale(streamSid);
      if (!runIsValid(run)) {
        // 冷启动时服务可能在 session_title 之前就断开。此前直接返回会让
        // 用户只看到自己的提问，以为 AI 没有回应；此时仍应展示可重试错误。
        run.interrupted = true;
        run.interruptedMessage = "连接中断：请检查服务是否已启动后重试";
        if (run.mount && Array.from(scrollEl().children).includes(run.mount)) {
          run.mount.remove();
        }
        run.mount = buildRunBubble(run);
        scrollEl().appendChild(run.mount);
        scrollEl().scrollTop = scrollEl().scrollHeight;
        finish();
        return;
      }
      run.interrupted = true;
      renderRun(run);
    }
    finish();
    input.focus();
  } finally {
    if (run) releaseSending(run);
  }
}

export async function showToolsPanel() {
  // 打开并加载工具目录，复用已打开的对话框，关闭后把焦点还给触发按钮。
  const existing = document.getElementById("chatToolsDialog");
  if (existing) { if (!existing.open) existing.showModal(); return; }
  const opener = document.getElementById("quickTools");
  const dialog = el("dialog", "chat-tools-dialog");
  dialog.id = "chatToolsDialog";
  dialog.setAttribute("aria-labelledby", "chatToolsTitle");
  const head = el("div", "chat-tools-head");
  const copy = el("div");
  const title = el("h2", "", "可用工具"); title.id = "chatToolsTitle";
  copy.appendChild(title);
  copy.appendChild(el("p", "", "模型会根据问题选择合适的工具"));
  const close = el("button", "chat-tools-close", "×");
  close.type = "button"; close.setAttribute("aria-label", "关闭工具列表");
  close.addEventListener("click", () => dialog.close());
  head.appendChild(copy); head.appendChild(close);
  const list = el("div", "chat-tools-list");
  list.setAttribute("aria-live", "polite");
  dialog.appendChild(head); dialog.appendChild(list);
  dialog.addEventListener("click", (event) => {
    if (event.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right
        || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
  });
  dialog.addEventListener("close", () => { dialog.remove(); opener?.focus(); });
  document.body.appendChild(dialog);
  dialog.showModal();
  async function load() {
    list.replaceChildren(el("p", "chat-tools-notice", "正在读取工具…"));
    try {
      const data = await api.listTools();
      list.replaceChildren();
      if (!(data.tools || []).length) list.appendChild(el("p", "chat-tools-notice", "暂无可用工具"));
      for (const tool of data.tools || []) {
        const item = el("article", "chat-tools-item");
        item.appendChild(el("span", "chip", tool.name));
        // 参数留给模型使用，用户这里只查看工具用途。
        const description = String(tool.description || "").replace(/(?:参数|parameters)\s*[:：][\s\S]*$/i, "").trim();
        item.appendChild(el("p", "", description));
        list.appendChild(item);
      }
    } catch {
      list.replaceChildren(el("p", "chat-tools-notice", "工具列表读取失败，请重试。"));
      const retry = el("button", "btn-retry", "重试"); retry.type = "button";
      retry.addEventListener("click", load); list.appendChild(retry);
    }
  }
  await load();
}

export function initChat() {
  if (initChat.initialized) return;
  initChat.initialized = true;
  const input = document.getElementById("chatInput");
  const send = () => sendMessage(input.value);
  document.getElementById("sendBtn").addEventListener("click", send);
  let composing = false;
  input.addEventListener("compositionstart", () => { composing = true; });
  input.addEventListener("compositionend", () => { composing = false; });
  input.addEventListener("keydown", (e) => handleChatInputKeydown(e, send, composing));
  document.getElementById("quickTools").addEventListener("click", showToolsPanel);
}

export function handleChatInputKeydown(event, send, composing = false) {
  if (event.key !== "Enter" || event.shiftKey) return;
  // 某些浏览器在 IME 提交期间仅暴露 keyCode=229，三重守卫避免误发送。
  if (composing || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  send();
}
