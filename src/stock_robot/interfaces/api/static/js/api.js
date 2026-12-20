// HTTP 封装：JSON 请求 + SSE 事件流消费
import { bus } from "./state.js";

// 宿主只注入传输实现；业务页面不依赖具体宿主。
export const embeddedTransport = globalThis.StockRobotTransport || null;
let logoutInProgress = false;
let sessionExpiredDuringLogout = false;

// 包装 fetch：网络层失败（fetch reject，通常为 "Failed to fetch"）派发 conn-down，
// 成功则派发 conn-up，供顶栏全局连接状态条消费
function returnToLogin() {
  // 主动退出也会撤销会话。等退出请求完成，避免并发请求覆盖退出提示。
  if (logoutInProgress) {
    sessionExpiredDuringLogout = true;
    return;
  }
  const { pathname, search, hash } = location;
  location.replace(`/login?expired=1&next=${encodeURIComponent(pathname + search)}${hash}`);
}

export async function safeFetch(url, options) {
  try {
    const resp = await (embeddedTransport ? embeddedTransport.fetch(url, options) : fetch(url, options));
    if (resp.status === 401 && resp.headers?.get("X-Stock-Robot-Login") === "required") returnToLogin();
    bus.dispatchEvent(new Event("conn-up"));
    return resp;
  } catch (err) {
    bus.dispatchEvent(new Event("conn-down"));
    throw err;
  }
}

async function request(path, options = {}) {
  const resp = await safeFetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = new Error((typeof data.detail === "object" ? data.detail?.message : data.detail) || data.error || `HTTP ${resp.status}`);
    err.detail = data.detail;
    err.status = resp.status;  // 附带状态码：422 输入校验错误由视图层特殊处理
    throw err;
  }
  return data;
}

export async function consumeSSE(url, body, handlers, signal) {
  // 将浏览器或宿主提供的事件流交给同一组处理器。浏览器分支负责分帧，并统一处理会话失效。
  if (embeddedTransport) return embeddedTransport.consumeSSE(url, body, handlers, signal);
  const resp = await safeFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!resp.ok || !resp.body) {
    const data = await resp.json().catch(() => ({}));
    throw new Error((typeof data.detail === "object" ? data.detail?.message : data.detail) || data.error || `HTTP ${resp.status}`);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    // 网络分块可能切开 UTF-8 字符或 SSE 帧，分别用流式解码和缓冲区保留未收齐的部分。
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const frame = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      for (const rawLine of frame.split("\n")) {
        const line = rawLine.replace(/\r$/, "");
        if (!line.startsWith("data: ")) continue;
        let event;
        try {
          event = JSON.parse(line.slice(6));
        } catch {
          continue; // 半帧 JSON 不应出现（按 \n\n 分帧），防御性跳过
        }
        if (event.type === "session_expired") {
          returnToLogin();
          await reader.cancel();
          return;
        }
        const handler = handlers[event.type];
        if (handler) handler(event);
      }
    }
  }
}

export const api = {
  async webSession() {
    if (embeddedTransport) return null;
    const response = await safeFetch("/api/v1/auth/session");
    return response.ok ? response.json() : null;
  },
  changeWebPassword(current, next, repeated) {
    return request("/api/v1/auth/password", {
      method: "POST",
      body: JSON.stringify({ current_password: current, new_password: next, repeat_password: repeated }),
    });
  },
  async logoutWeb() {
    logoutInProgress = true;
    sessionExpiredDuringLogout = false;
    try {
      await request("/api/v1/auth/logout", { method: "POST" });
      location.replace("/login?logout=1");
    } catch (error) {
      logoutInProgress = false;
      if (sessionExpiredDuringLogout) returnToLogin();
      throw error;
    }
  },
  chatStream(message, sessionId, handlers, signal) {
    return consumeSSE("/api/v1/chat/stream",
                      { message, session_id: sessionId }, handlers, signal);
  },
  analyze(symbol, refreshCache = false) {
    return request("/api/v1/analyze", { method: "POST", body: JSON.stringify({ symbol, ...(refreshCache ? {refresh_cache: true} : {}) }) });
  },
  deepResearch(symbol) {
    return request("/api/v1/deep-research?symbol=" + encodeURIComponent(symbol));
  },
  retryCommentary(reportToken, artifact = {}) {
    return request("/api/v1/commentary/retry", {
      method: "POST",
      body: JSON.stringify({ report_token: reportToken, ...artifact }),
    });
  },
  retryIndexCommentary(reportToken, artifact = {}) {
    return request("/api/v1/index/commentary/retry", {
      method: "POST", body: JSON.stringify({ report_token: reportToken, ...artifact }),
    });
  },
  indices(query = "", options = {}) {
    const params = new URLSearchParams();
    if (query) params.set("q", query);
    if (options.market) params.set("market", options.market);
    if (options.offset) params.set("offset", String(options.offset));
    const suffix = params.toString() ? `?${params.toString()}` : "";
    return request(`/api/v1/indices${suffix}`);
  },
  refreshIndices(source = "hsi") {
    return request(`/api/v1/indices/refresh?source=${encodeURIComponent(source)}`, { method: "POST" });
  },
  index(symbols, refreshCache = false) {
    return request("/api/v1/index", { method: "POST", body: JSON.stringify({ symbols, ...(refreshCache ? {refresh_cache: true} : {}) }) });
  },
  listReports(params = {}) {
    const search = new URLSearchParams();
    if (params.type) search.set("type", params.type);
    if (params.query) search.set("query", params.query);
    const suffix = search.toString() ? `?${search.toString()}` : "";
    return request(`/api/v1/reports${suffix}`);
  },
  getReport(id) {
    return request(`/api/v1/reports/${encodeURIComponent(id)}`);
  },
  async downloadReport(id) {
    const url = this.downloadReportUrl(id);
    if (embeddedTransport) return embeddedTransport.download(url);
    window.open(url, "_blank", "noopener");
  },
  downloadReportUrl(id) {
    return `/api/v1/reports/${encodeURIComponent(id)}/download`;
  },
  listSessions() {
    return request("/api/v1/sessions");
  },
  deleteSession(id) {
    return request(`/api/v1/sessions/${id}`, { method: "DELETE" });
  },
  renameSession(id, title) {
    return request(`/api/v1/sessions/${id}`, {
      method: "PATCH", body: JSON.stringify({ title }),
    });
  },
  getMessages(id) {
    return request(`/api/v1/sessions/${id}/messages`);
  },
  getArtifact(sessionId, artifactId) {
    return request(`/api/v1/sessions/${sessionId}/artifacts/${artifactId}`);
  },
  getConfig() {
    return request("/api/v1/config");
  },
  getCredential(key) {
    return request(`/api/v1/config/credentials/${key}`);
  },
  updateConfig(config, revision) {
    // PUT 响应含 persisted/applied/restart_required 与可选 reload_error，由设置页决定是否重绘
    return request("/api/v1/config", { method: "PUT", body: JSON.stringify({ config, revision }) });
  },
  getConfigFile() { return request("/api/v1/config/file"); },
  previewConfigFile(source, update) {
    return request("/api/v1/config/file/preview", { method: "POST", body: JSON.stringify({ source, update }) });
  },
  updateConfigFile(source, revision, update) {
    return request("/api/v1/config/file", { method: "PUT", body: JSON.stringify({ source, revision, update }) });
  },
  getRuntimeLogs(level = "") {
    const suffix = level ? `?level=${encodeURIComponent(level)}` : "";
    return request(`/api/v1/logs${suffix}`);
  },
  listTools() {
    return request("/api/v1/tools");
  },
  listSubscriptions() {
    return request("/api/v1/subscriptions");
  },
  searchPushSymbols(query, limit = 8) {
    const params = new URLSearchParams({ q: query, limit: String(limit) });
    return request(`/api/v1/push/symbols?${params}`);
  },
  getSubscription(id) {
    return request(`/api/v1/subscriptions/${encodeURIComponent(id)}`);
  },
  createSubscription(body) {
    return request("/api/v1/subscriptions", { method: "POST", body: JSON.stringify(body) });
  },
  updateSubscription(id, body) {
    return request(`/api/v1/subscriptions/${id}`, { method: "PUT", body: JSON.stringify(body) });
  },
  deleteSubscription(id) {
    return request(`/api/v1/subscriptions/${id}`, { method: "DELETE" });
  },
  triggerSubscription(id) {
    return request(`/api/v1/subscriptions/${id}/run`, { method: "POST" });
  },
  listSubscriptionRuns(id) {
    return request(`/api/v1/subscriptions/${encodeURIComponent(id)}/runs`);
  },
  getSubscriptionRun(id, runId) {
    return request(`/api/v1/subscriptions/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}`);
  },
  getPushStatus() {
    return request("/api/v1/push/status");
  },
  testPushEmail() {
    return request("/api/v1/push/email/test", { method: "POST" });
  },
  listRadarUniverses() {
    return request("/api/v1/radar/universes");
  },
  radarScoreProfile(profileId) {
    return request(`/api/v1/radar/score-profiles/${encodeURIComponent(profileId)}`);
  },
  latestRadarSnapshot(universeId) {
    return request(`/api/v1/radar/snapshots/latest?universe_id=${encodeURIComponent(universeId)}`);
  },
  refreshRadar(universeId) {
    return request("/api/v1/radar/refresh", { method: "POST", body: JSON.stringify({ universe_id: universeId }) });
  },
  radarCollectorConfig() { return request("/api/v1/radar/collector/config"); },
  updateRadarCollectorConfig(body) { return request("/api/v1/radar/collector/config", { method:"PUT", body:JSON.stringify(body) }); },
  createRadarCollectorRuns(body) { return request("/api/v1/radar/collector/runs", { method:"POST", body:JSON.stringify(body) }); },
  retryRadarCollectorRun(id) { return request(`/api/v1/radar/collector/runs/${encodeURIComponent(id)}/retry`, { method:"POST" }); },
  radarCollectorStartup() { return request("/api/v1/radar/collector/startup"); },
  updateRadarCollectorStartup(enabled) { return request("/api/v1/radar/collector/startup", { method:"PUT", body:JSON.stringify({enabled}) }); },
  radarCollectorAutostart() {
    return request("/api/v1/radar/collector/autostart");
  },
  radarCollectorStatus() {
    return request("/api/v1/radar/collector/status");
  },
  updateRadarCollectorAutostart(enabled) {
    return request("/api/v1/radar/collector/autostart", {
      method: "PUT", body: JSON.stringify({ enabled }),
    });
  },
  radarRefreshStatus(taskId) {
    return request(`/api/v1/radar/refresh/${encodeURIComponent(taskId)}`);
  },
  latestRadarBacktest(universeId) {
    return request(`/api/v1/radar/backtests/latest?universe_id=${encodeURIComponent(universeId)}`);
  },
  radarBacktest(universeId, startDate, endDate) {
    const params = new URLSearchParams({ universe_id: universeId, end_date: endDate });
    if (startDate) params.set("start_date", startDate);
    return request(`/api/v1/radar/backtests?${params}`);
  },
  radarInstrumentPerformance(universeId, symbol, startDate, endDate) {
    const params = new URLSearchParams({ universe_id: universeId, symbol, end_date: endDate });
    if (startDate) params.set("start_date", startDate);
    return request(`/api/v1/radar/performance?${params}`);
  },
  startRadarBacktest(universeId, startDate, endDate) {
    return request("/api/v1/radar/backtests", { method: "POST", body: JSON.stringify({ universe_id: universeId, start_date: startDate, end_date: endDate }) });
  },
  radarBacktestStatus(taskId) {
    return request(`/api/v1/radar/backtests/tasks/${encodeURIComponent(taskId)}`);
  },
};
