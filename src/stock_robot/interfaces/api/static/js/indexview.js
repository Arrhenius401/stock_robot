// 指数分析视图：多指数对比表 + 逐指数纵向研报
import { store, switchView } from "./state.js";
import { api } from "./api.js";
import { renderMarkdown } from "./markdown.js";
import { appendReadableMetric, riskText, formatMetricValue, renderIndexReport } from "./report-renderer.js";
import { el, kv, tagChip, priceBar, errorCard, skeleton,
         showEntryError, clearEntryError } from "./components.js";

let reqSeq = 0;  // 请求令牌：慢请求期间二次查询时，丢弃迟到响应/错误

const TAGS = {
  technical: { bull: ["多头", "good"], shake: ["震荡", "mid"], bear: ["空头", "bad"] },
  valuation: { undervalued: ["低估", "good"], neutral: ["中性", "mid"],
               overvalued: ["高估", "bad"], invalid: ["暂无估值判断", "gray"] },
  capital: { positive: ["流入", "good"], neutral: ["中性", "mid"], negative: ["流出", "bad"] },
  macro: { positive: ["积极", "good"], neutral: ["中性", "mid"],
           negative: ["消极", "bad"], na: ["不适用", "gray"] },
  sentiment: { positive: ["积极", "good"], neutral: ["中性", "mid"], negative: ["消极", "bad"] },
};
const SECTION_META = [
  ["performance", "历史风险收益", "section_performance", ""],
  ["strategy", "策略专项分析", "section_strategy", ""],
  ["technical", "技术面", "section_technical", "tag_technical"],
  ["valuation", "估值", "section_valuation", "tag_valuation"],
  ["capital", "资金面", "section_capital", "tag_capital"],
  ["macro", "宏观", "section_macro", "tag_macro"],
  ["sentiment", "舆情", "section_sentiment", "tag_sentiment"],
];

// 对比表表头为中文展示标签、行内 key 为英文内部名（与 CLI 一致），
// 渲染时必须按键映射取值，否则真实数据全部渲染 "—"
const COMPARE_KEYS = {
  "指数名称": "name", "最新点位": "latest", "涨跌幅": "change",
  "PE 分位": "pe_pct", "PB 分位": "pb_pct", "趋势": "trend",
  "估值": "valuation", "资金": "capital", "综合评级": "composite",
};

const content = () => document.getElementById("indexContent");

export async function openIndex(codes) {
  // 校验并拆分指数输入，再按请求序号保护当前页面的报告。
  const seq = ++reqSeq;
  const prevView = store.currentView;  // 记录原视图：422 校验失败时回退
  switchView("index");
  const query = String(codes || "").trim();
  if (!query) return;
  const symbols = /[\s,，]/.test(query) ? query : [query];
  const box = content();
  box.innerHTML = "";
  box.appendChild(skeleton());
  try {
    const data = await api.index(symbols, document.getElementById("indexRefreshCache")?.checked === true);
    if (seq !== reqSeq) return;  // 已有更新请求，迟到响应不覆盖新视图
    renderIndex(data);
  } catch (err) {
    if (seq !== reqSeq) return;
    if (err.status === 422) {
      box.innerHTML = "";
      // 输入校验失败：回原视图 + 输入框旁红字，不渲染错误卡
      showEntryError("indexInput", err.message);
      switchView(prevView);
      return;
    }
    box.innerHTML = "";
    box.appendChild(errorCard(`分析失败: ${err.message}`, () => openIndex(codes)));
  }
}

function renderIndex(data) {
  const box = content();
  box.innerHTML = "";
  if (data.compare && data.compare.headers && data.compare.headers.length) {
    box.appendChild(compareCard(data.compare));
  }
  for (const r of data.reports || []) box.appendChild(reportCard(r));
  for (const err of data.errors || []) box.appendChild(errorCard(err));
}

function compareCell(header, row) {
  // 键映射取值；趋势/估值/资金三列为多空标签，渲染徽章；综合评级长文本截断
  const key = COMPARE_KEYS[header] || header;
  const val = row[key];
  if (val === undefined || val === null) return el("td", "", "—");
  const text = String(val);
  if (header === "趋势") {
    return tdWithTag(TAGS.technical[text]);
  }
  if (header === "估值") {
    return tdWithTag(TAGS.valuation[text]);
  }
  if (header === "资金") {
    if (row.capital_display) return tdWithTag([row.capital_display.label, row.capital_display.tone]);
    return tdWithTag(TAGS.capital[text]);
  }
  if (header === "综合评级") {
    return el("td", "", text.length > 12 ? `${text.slice(0, 12)}…` : text);
  }
  return el("td", "", text);
}

function tdWithTag(entry) {
  const td = el("td");
  if (entry) td.appendChild(tagChip(entry[0], entry[1]));
  else td.textContent = "—";
  return td;
}

function compareCard(compare) {
  // 按服务端给出的列与行渲染对比，并保留估值比较的截止日期。
  const card = el("div", "panel");
  card.appendChild(el("div", "panel-title", "多指数对比"));
  const table = el("table");
  const thead = el("thead");
  const headRow = el("tr");
  if (compare.valuation_cutoff) card.appendChild(el("p", "dim-sum", compare.valuation_cutoff));
  for (const h of compare.headers) headRow.appendChild(el("th", "", String(h)));
  thead.appendChild(headRow);
  table.appendChild(thead);
  const tbody = el("tbody");
  for (const row of compare.rows || []) {
    const tr = el("tr");
    for (const h of compare.headers) {
      tr.appendChild(compareCell(h, row));
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  card.appendChild(table);
  return card;
}

function reportCard(r) {
  // 把归档版本不同的指数报告渲染成卡片，保留 ETF 输入与实际分析指数之间的关系。
  if (r.report_version >= 2) {
    const container = el("div", "index-report-container");
    let current = r;
    let busy = false;
    let error = "";
    const draw = () => container.replaceChildren(renderIndexReport(current, {
      commentaryBusy: busy, commentaryError: error, onConfigure: () => switchView("config"),
      onRetryCommentary: current.commentary_retry_id ? async () => {
        if (busy) return;
        busy = true; error = ""; draw();
        try { current = await api.retryIndexCommentary(current.commentary_retry_id); }
        catch (err) { error = err.message || "重试失败"; }
        finally { busy = false; draw(); }
      } : null,
    }));
    draw();
    return container;
  }
  const card = el("div", "report");
  const hdr = el("div", "report-header");
  hdr.appendChild(el("span", "stock-name", r.name || r.code));
  hdr.appendChild(el("span", "stock-code", r.code));
  const o = r.overview || {};
  const priceBox = el("div", "price-box");
  if (o.latest_close != null) {
    priceBox.appendChild(el("span", "stock-price", formatMetricValue('latest_close',o.latest_close)));
  }
  if (o.change_pct != null) {
    const cls = o.change_pct > 0 ? "up" : o.change_pct < 0 ? "down" : "flat";
    priceBox.appendChild(el("span", `chg ${cls}`, `${o.change_pct > 0 ? "+" : ""}${formatMetricValue('change_pct',o.change_pct)}`));
  }
  hdr.appendChild(priceBox);
  card.appendChild(hdr);
  const requested = r.requested_instrument;
  if (requested?.symbol) {
    const panel = el("div", "panel");
    panel.appendChild(el("div", "panel-title", "ETF 与跟踪指数"));
    panel.appendChild(el("p", "dim-sum", `输入 ${requested.name || "ETF"}（${requested.symbol}），本报告分析其跟踪指数 ${r.name || ""}（${requested.index_symbol || r.code}）。ETF 表现使用独立序列和口径。`));
    if (r.section_performance?.metrics?.etf_return_pct == null) {
      panel.appendChild(el("p", "dim-sum", "ETF 自身表现数据暂不可用；指数收益不能替代 ETF 收益。"));
    }
    const link = el("button", "btn-refresh", "查看 ETF 配置雷达");
    link.type = "button";
    link.addEventListener("click", () => {
      window.location.hash = `#radar/cn_hk_etf/latest/${encodeURIComponent(requested.symbol)}`;
      switchView("radar");
    });
    panel.appendChild(link);
    card.appendChild(panel);
  }

  if (o.pe_ttm != null || o.pe_snapshot != null || o.pb != null || o.pe_percentile != null) {
    const panel = el("div", "panel");
    panel.appendChild(el("div", "panel-title", "概览"));
    const dateDisplay = o.valuation_display || {};
    if (dateDisplay.cutoff) panel.appendChild(el("p", "dim-sum", dateDisplay.cutoff));
    const dated = (key, value) => dateDisplay.metrics?.[key] ?? formatMetricValue(key, value);
    const kvs = el("div", "kv");
    if (o.pe_ttm != null) kvs.appendChild(kv("PE-TTM", dated('pe_ttm',o.pe_ttm)));
    if (o.pe_ttm == null && o.pe_snapshot != null) kvs.appendChild(kv("官方单张PE", dated('pe_snapshot',o.pe_snapshot)));
    if (o.pb != null) kvs.appendChild(kv("PB", dated('pb',o.pb)));
    if (o.valuation_valid && o.pe_percentile != null) {
      const box = el("div");
      box.appendChild(el("div", "k", o.strategy_valuation ? `PE 分位（近 ${o.percentile_lookback_years || 5} 年窗口内 ${o.pe_sample_count || 0} 个交易日）` : `PE 分位（近 ${o.percentile_lookback_years || 5} 年）`));
      const val = el("div", "v");
      val.appendChild(el("span", "", dated('pe_percentile',o.pe_percentile)));
      val.appendChild(priceBar(o.pe_percentile));
      box.appendChild(val);
      kvs.appendChild(box);
    }
    panel.appendChild(kvs);
    card.appendChild(panel);
  }

  const visible = r.visible_sections;
  for (const [key, label, field, tagField] of SECTION_META) {
    const section = r[field];
    if (!section) continue;
    if (Array.isArray(visible) && visible.length && !visible.includes(key)) continue;
    const display = key === 'capital' ? section.display : null;
    card.appendChild(sectionCard(label, display ? {...section, summary:display.summary} : section,
      display ? tagChip(display.label,display.tone) : tagFor(key, r[tagField])));
  }
  if (r.section_valuation?.display?.details?.length) {
    const details = el("div", "panel");
    details.appendChild(el("div", "panel-title", "估值数据说明"));
    for (const text of r.section_valuation.display.details) details.appendChild(el("p", "dim-sum", text));
    card.appendChild(details);
  }
  card.appendChild(compositeCard(r));
  const risks = riskCard(r.risk_list || []);
  if (risks) card.appendChild(risks);
  return card;
}

function tagFor(kind, tag) {
  const map = TAGS[kind] || {};
  const entry = map[tag];
  return entry ? tagChip(entry[0], entry[1]) : null;
}

function sectionCard(label, section, tag) {
  // 按维度状态呈现指标与摘要，已有专用摘要时沿用存档口径。
  section = section.display?.summary ? {...section, summary:section.display.summary} : section;
  const card = el("div", "panel");
  const head = el("div", "dim-head");
  head.appendChild(el("span", "dim-name", label));
  if (tag) head.appendChild(tag);
  card.appendChild(head);
  if (section.status === "unavailable") {
    card.appendChild(el("div", "dim-sum", section.summary || "数据不可用"));
  }
  if (section.summary && section.status !== "unavailable") {
    const sum = el("div", "dim-sum");
    sum.innerHTML = renderMarkdown(section.summary);
    card.appendChild(sum);
  }
  const metrics = section.display?.metrics || section.metrics || {};
  const keys = Object.keys(metrics).filter((k) => k !== "tag");
  if (keys.length) {
    const mtr = el("div", "mtr");
    for (const k of keys) {
      if (k === "indicators") appendStrategyIndicators(mtr, metrics[k]);
      else if (k === "industry_weights") appendIndustryWeights(mtr, metrics[k]);
      else appendReadableMetric(mtr, k, metrics[k], metrics);
    }
    card.appendChild(mtr);
  }
  return card;
}

function riskCard(risks) {
  if (!Array.isArray(risks) || !risks.length) return null;
  const card = el("div", "panel");
  card.appendChild(el("div", "panel-title", "风险提示"));
  const list = el("div", "report-detail-list report-risk-list");
  risks.forEach((risk, index) => {
    const row = el("div", "report-detail-row report-risk-item");
    row.appendChild(el("span", "k", `风险 ${String(index + 1).padStart(2, "0")}`));
    row.appendChild(el("span", "v", riskText(risk)));
    list.appendChild(row);
  });
  card.appendChild(list);
  return card;
}

function compositeCard(r) {
  const card = el("div", "llm");
  card.appendChild(el("div", "llm-title", "综合研判"));
  const p = el("div", "md");
  p.innerHTML = renderMarkdown(r.composite_comment || "");
  card.appendChild(p);
  if (r.position_coeff != null) {
    const coeff = el("div", "coeff");
    coeff.appendChild(el("span", "coeff-label", "建议仓位系数"));
    coeff.appendChild(priceBar((Number(r.position_coeff) || 0) * 100));
    coeff.appendChild(el("span", "coeff-value", String(r.position_coeff)));
    card.appendChild(coeff);
  }
  return card;
}

function appendStrategyIndicators(grid, indicators) {
  for (const item of Array.isArray(indicators) ? indicators : []) {
    const card = el("div", "report-metric-list-wrap");
    card.appendChild(el("div", "k", item.label || "专项指标"));
    const valid = item.value != null && Number.isFinite(Number(item.value));
    card.appendChild(el("div", "v", valid ? `${Number(item.value).toFixed(2)}${item.unit || ""}` : "数据不可用"));
    card.appendChild(el("p", "dim-sum", `权重覆盖率 ${item.coverage_pct == null ? "未知" : `${Number(item.coverage_pct).toFixed(2)}%`} · ${item.scope || "已覆盖样本估算"}`));
    if (item.reason) card.appendChild(el("p", "dim-sum", String(item.reason)));
    grid.appendChild(card);
  }
}

function appendIndustryWeights(grid, weights) {
  const card = el("div", "report-metric-list-wrap");
  card.appendChild(el("div", "k", "行业权重（占完整指数）"));
  const list = el("ul", "report-metric-list");
  for (const item of Array.isArray(weights) ? weights : []) {
    const weight = item.weight_pct == null ? "未知" : `${Number(item.weight_pct).toFixed(2)}%`;
    list.appendChild(el("li", "", `${item.industry || "未知行业"}：${weight}`));
  }
  if (!list.children.length) list.appendChild(el("li", "", "暂无行业数据"));
  card.appendChild(list);
  grid.appendChild(card);
}

let directory = null;
let directoryRequest = null;
let directorySequence = 0;
let directoryPage = null;
const initializedInputs = new WeakSet();

export function getIndexDirectory() {
  if (directory) return Promise.resolve(directory);
  if (!directoryRequest) {
    const request = api.indices().then((data) => {
      const result = { indices: Array.isArray(data.indices) ? data.indices : [], etfs: Array.isArray(data.etfs) ? data.etfs : [], total: data.indices_total ?? data.total ?? 0, offset: data.offset ?? 0 };
      if (directoryRequest === request) directory = result;
      return result;
    }).finally(() => { if (directoryRequest === request) directoryRequest = null; });
    directoryRequest = request;
  }
  return directoryRequest;
}

function matchesDirectory(item, query) {
  const aliases = Array.isArray(item.aliases) ? item.aliases : [item.aliases || ""];
  return [item.symbol, item.identity, item.name, item.index_symbol, ...aliases].join(" ").toLowerCase().includes(query.toLowerCase());
}

function renderDirectory() {
  // 按市场和品种组织当前目录页，分页使用服务端的总数和偏移量。
  const box = document.getElementById("indexDirectoryResults");
  const current = directoryPage || directory;
  if (!box || !current) return;
  box.replaceChildren();
  const query = document.getElementById("indexDirectorySearch")?.value.trim() || "";
  const groups = new Map();
  const labels = { broad: "宽基指数", sector: "行业指数", overseas: "海外指数", strategy: "策略指数" };
  for (const item of current.indices) {
    if (!matchesDirectory(item, query)) continue;
    const group = item.market === "unknown" ? "市场待核验（暂不能分析）" : labels[item.index_style] || "其他指数";
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(item);
  }
  const selectedMarket = document.getElementById("indexDirectoryMarket")?.value || "";
  const etfs = selectedMarket && selectedMarket !== "a-shares" ? [] : current.etfs.filter((item) => matchesDirectory(item, query));
  if (etfs.length) groups.set("ETF（分析跟踪指数）", etfs);
  for (const [label, items] of groups) {
    const group = el("section", "index-directory-group");
    group.appendChild(el("h3", "panel-title", label));
    const list = el("div", "index-directory-list");
    for (const item of items) {
      const market = item.market === "hk" ? "港股" : item.market === "a-shares" ? "A股" : item.market === "unknown" ? "市场待核验，暂不能分析" : "";
      const version = ({ price: "价格指数", gross_total_return: "含税总收益", net_total_return: "净总收益", PI: "价格指数", TRI_Grs: "含税总收益", TRI_Net: "净总收益" })[item.return_type] || "";
      const status = item.capability === "complete" ? "数据已验证" : item.capability === "partial" ? "数据受限" : item.capability === "failed" ? "数据不可用" : "数据待验证";
      const checked = item.verified_at ? `验证时间 ${item.verified_at}` : "";
      const detail = [market, version, item.index_symbol ? "" : status, checked].filter(Boolean).join(" · ");
      const button = el("button", "index-directory-item", `${item.name} · ${item.symbol}${item.index_symbol ? ` → ${item.index_symbol}` : ""}${detail ? `（${detail}）` : ""}`);
      button.type = "button";
      button.addEventListener("click", () => {
        const input = document.getElementById("indexInput");
        input.value = item.identity || item.symbol;
        clearEntryError("indexInput");
        input.focus();
      });
      list.appendChild(button);
    }
    group.appendChild(list);
    box.appendChild(group);
  }
  if (!groups.size) box.appendChild(el("p", "dim-sum", "没有匹配的指数或 ETF"));
  if (current.offset > 0) {
    const previous = el("button", "btn-refresh", "上一页");
    previous.type = "button";
    previous.addEventListener("click", () => loadDirectoryPage(Math.max(0, current.offset - 100)));
    box.appendChild(previous);
  }
  if (current.total > (current.offset || 0) + current.indices.length) {
    const more = el("button", "btn-refresh", "下一页");
    more.type = "button";
    more.addEventListener("click", () => loadDirectoryPage((current.offset || 0) + current.indices.length));
    box.appendChild(more);
  }
}

async function loadDirectoryPage(offset = 0) {
  // 按当前关键词与市场过滤加载目录页，忽略先前查询的迟到响应。
  const seq = ++directorySequence;
  const box = document.getElementById("indexDirectoryResults");
  const query = document.getElementById("indexDirectorySearch")?.value.trim() || "";
  const market = document.getElementById("indexDirectoryMarket")?.value || "";
  if (!box) return;
  box.replaceChildren(el("p", "dim-sum", "正在读取指数目录…"));
  try {
    const data = await api.indices(query, { market, offset });
    if (seq !== directorySequence) return;
    directoryPage = { indices: Array.isArray(data.indices) ? data.indices : [], etfs: Array.isArray(data.etfs) ? data.etfs : [], total: data.indices_total ?? data.total ?? 0, offset: data.offset ?? offset };
    renderDirectory();
    return true;
  } catch (error) {
    if (seq !== directorySequence) return false;
    const retry = el("button", "btn-refresh", "重试读取目录");
    retry.type = "button";
    retry.addEventListener("click", () => loadDirectoryPage(offset));
    box.replaceChildren(el("p", "dim-sum", `指数目录读取失败：${error.message}`), retry);
    return false;
  }
}

export async function loadIndexDirectory(force = false) {
  const seq = ++directorySequence;
  const box = document.getElementById("indexDirectoryResults");
  if (!box) return;
  if (force) { directory = null; directoryPage = null; directoryRequest = null; }
  box.replaceChildren(el("p", "dim-sum", "正在读取指数目录…"));
  try {
    await getIndexDirectory();
    if (seq === directorySequence) renderDirectory();
  } catch (error) {
    if (seq !== directorySequence) return;
    const retry = el("button", "btn-refresh", "重试读取目录");
    retry.type = "button";
    retry.addEventListener("click", () => loadIndexDirectory(true));
    box.replaceChildren(el("p", "dim-sum", `指数目录读取失败：${error.message}`), retry);
  }
}

export function initIndexView() {
  // 将目录的搜索、刷新和提交事件绑定到当前输入框，同一个节点只绑定一次。
  const input = document.getElementById("indexInput");
  const btn = document.getElementById("indexBtn");
  if (!input || !btn || initializedInputs.has(input)) return;
  initializedInputs.add(input);
  document.getElementById("indexDirectorySearch")?.addEventListener("input", () => loadDirectoryPage());
  document.getElementById("indexDirectoryMarket")?.addEventListener("change", () => loadDirectoryPage());
  const refresh = document.getElementById("indexDirectoryRefresh");
  const refreshStatus = document.getElementById("indexDirectoryRefreshStatus");
  refresh?.addEventListener("click", async () => {
    // 刷新指定来源后重新读取指数目录，刷新时暂停重复触发。
    refresh.disabled = true;
    if (refreshStatus) refreshStatus.textContent = "正在更新所选指数目录…";
    try {
      const source = document.getElementById("indexDirectorySource")?.value || "hsi";
      const result = await api.refreshIndices(source);
      if (result.state === "stale") {
        if (refreshStatus) refreshStatus.textContent = "刷新失败，继续使用上次成功目录。";
      } else if (result.state === "live") {
        directory = null;
        directoryRequest = null;
        const loaded = await loadDirectoryPage();
        if (refreshStatus) refreshStatus.textContent = loaded ? "所选指数目录更新完成。" : "目录已更新，但列表读取失败，请重试。";
      } else {
        throw new Error("目录更新状态无效");
      }
    } catch (error) {
      if (refreshStatus) refreshStatus.textContent = `目录刷新失败：${error.message}`;
    } finally {
      refresh.disabled = false;
    }
  });
  btn.addEventListener("click", () => {
    clearEntryError("indexInput");  // 重新分析前清除上次校验红字
    // 空输入不触发：否则令牌自增会丢弃在途响应、骨架屏永久残留
    if (input.value.trim()) openIndex(input.value);
  });
  input.addEventListener("keydown", (e) => {
    // IME 组合输入回车不触发（中文输入法候选确认）
    if (e.key === "Enter" && !e.isComposing) btn.click();
  });
  return loadIndexDirectory();
}
