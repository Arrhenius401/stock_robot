"""静态 Web UI 冒烟测试 — 页面、共享研报渲染与抽屉行为。"""
import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from api.app import create_app

_DOM_STUB = r"""
class ClassList {
  constructor(owner) { this.owner = owner; }
  values() { return new Set(this.owner.className.split(/\s+/).filter(Boolean)); }
  write(values) { this.owner.className = [...values].join(" "); }
  add(...names) { const values = this.values(); names.forEach((name) => values.add(name)); this.write(values); }
  remove(...names) { const values = this.values(); names.forEach((name) => values.delete(name)); this.write(values); }
  contains(name) { return this.values().has(name); }
  toggle(name, force) {
    const enabled = force === undefined ? !this.contains(name) : Boolean(force);
    if (enabled) this.add(name); else this.remove(name);
    return enabled;
  }
}

class Element {
  constructor(tagName, ownerDocument) {
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.parentNode = null;
    this.className = "";
    this.classList = new ClassList(this);
    this.dataset = {};
    this.style = {};
    this.hidden = false;
    this.attributes = {};
    this.listeners = {};
    this._textContent = "";
    this._innerHTML = "";
    this._id = "";
    this.value = "";
    this.disabled = false;
    this.inert = false;
  }
  set id(value) {
    this._id = String(value);
    if (this.ownerDocument) this.ownerDocument.ids.set(this._id, this);
  }
  get id() { return this._id; }
  set textContent(value) {
    this._textContent = value == null ? "" : String(value);
    this._innerHTML = "";
    this.children = [];
  }
  get textContent() {
    return this._textContent + this.children.map((child) => child.textContent).join("");
  }
  set innerHTML(value) {
    this._innerHTML = String(value);
    this._textContent = "";
    this.children = [];
  }
  get innerHTML() { return this._innerHTML; }
  appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
  replaceChildren(...children) {
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    children.forEach((child) => this.appendChild(child));
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter((child) => child !== this);
    this.parentNode = null;
  }
  setAttribute(name, value) {
    if (name === "id") this.id = value;
    else this.attributes[name] = String(value);
  }
  removeAttribute(name) { delete this.attributes[name]; }
  getAttribute(name) { return name === "id" ? this.id : this.attributes[name] ?? null; }
  addEventListener(type, handler) {
    (this.listeners[type] = this.listeners[type] || []).push(handler);
  }
  dispatchEvent(event) {
    const type = typeof event === "string" ? event : event.type;
    const payload = (event && typeof event === "object")
      ? { ...event, type, target: event.target || this, currentTarget: this }
      : { type, target: this, currentTarget: this };
    for (const handler of (this.listeners[type] || []).slice()) handler(payload);
    return true;
  }
  async click() {
    for (const handler of this.listeners.click || []) {
      await handler({ preventDefault() {}, stopPropagation() {} });
    }
  }
  async dispatch(type, event = {}) {
    event.preventDefault ||= () => { event.defaultPrevented = true; };
    event.stopPropagation ||= () => {};
    for (const handler of this.listeners[type] || []) await handler(event);
  }
  async blur() {
    if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = null;
    await this.dispatch("blur");
  }
  focus() {
    if (this.closest("[inert]")) return;
    this.ownerDocument.activeElement = this;
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some((child) => child.contains(node));
  }
  closest(selector) {
    let node = this;
    while (node) {
      if (selector.split(",").some((part) => {
        const value = part.trim();
        if (value.startsWith(".")) return node.classList.contains(value.slice(1));
        if (value === "[hidden]") return node.hidden;
        if (value === "[inert]") return node.inert || node.attributes.inert !== undefined;
        return false;
      })) return node;
      node = node.parentNode;
    }
    return null;
  }
  scrollIntoView(options) { this.scrolledWith = options; }
  querySelectorAll(selector) {
    const all = [];
    const visit = (node) => {
      for (const child of node.children) {
        if (selector === "section[id]" && child.tagName === "SECTION" && child.id) all.push(child);
        if (selector.startsWith(".") && child.classList.contains(selector.slice(1))) all.push(child);
        const attr = selector.match(/^\[data-([a-z-]+)=([a-z0-9_-]+)\]$/);
        if (attr && child.dataset[attr[1]] === attr[2]) all.push(child);
        visit(child);
      }
    };
    visit(this);
    return all;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

class DocumentStub {
  constructor() { this.ids = new Map(); this.listeners = {}; this.activeElement = null; }
  createElement(tagName) { return new Element(tagName, this); }
  createElementNS(_namespace, tagName) { return new Element(tagName, this); }
  getElementById(id) { return this.ids.get(id) || null; }
  addEventListener(type, handler) {
    (this.listeners[type] = this.listeners[type] || []).push(handler);
  }
  async dispatch(type, event) {
    for (const handler of this.listeners[type] || []) await handler(event);
  }
  querySelectorAll(selector) {
    return [...this.ids.values()].filter((node) => selector.startsWith(".")
      && node.classList.contains(selector.slice(1)));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

globalThis.document = new DocumentStub();
globalThis.window = globalThis;
globalThis.addEventListener = () => {};

function makeElement(id, tagName = "div") {
  const node = document.createElement(tagName);
  node.id = id;
  return node;
}

function descendants(node) {
  return [node, ...node.children.flatMap(descendants)];
}

function byClass(node, className) {
  return descendants(node).filter((item) => item.classList.contains(className));
}
"""


def _module_url(path: str) -> str:
    return Path(path).resolve().as_uri()


def _run_node(tmp_path: Path, script: str) -> None:
    script_path = tmp_path / "static-contract.mjs"
    script_path.write_text(textwrap.dedent(script), encoding="utf-8")
    result = subprocess.run(
        ["node", str(script_path)], capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def test_embedded_transport_preserves_errors_stream_cancel_and_native_fallback(tmp_path):
    api_url = _module_url("src/api/static/js/api.js")
    script = _DOM_STUB + f'''\nconst url = {json.dumps(api_url)};\n''' + r'''
const calls = [];
const controller = new AbortController();
globalThis.StockRobotTransport = {
  async fetch(path, options) {
    calls.push([path, options]);
    return new Response(JSON.stringify({detail: "配置已变化"}), {status:409});
  },
  async consumeSSE(path, body, handlers, signal) {
    if (signal !== controller.signal) throw new Error("取消信号未传递");
    handlers.text_delta({content: body.message});
    handlers.done({type:"done"});
  },
  async download(path) { calls.push([path]); },
};
const {api} = await import(url + "?case=embedded");
try { await api.updateConfig({}, "revision"); throw new Error("错误被吞掉"); }
catch (error) { if (error.status !== 409) throw error; }
if (calls[0][1].method !== "PUT") throw new Error("方法未保留");
const events = [];
await api.chatStream("正文", null, {text_delta:e=>events.push(e.content),done:()=>events.push("done")}, controller.signal);
if (events.join() !== "正文,done") throw new Error("流事件未传递");
await api.downloadReport("a b");
if (calls.at(-1)[0] !== "/api/v1/reports/a%20b/download") throw new Error("下载路径错误");
if (await api.webSession() !== null) throw new Error("嵌入模式不应访问独立登录");
delete globalThis.StockRobotTransport;
globalThis.fetch = async () => new Response('{"tools":[]}', {status:200});
const native = await import(url + "?case=native");
if ((await native.api.listTools()).tools.length) throw new Error("原HTTP通道不可用");
'''
    _run_node(tmp_path, script)


@pytest.fixture
async def client():
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class TestStaticUI:
    def test_tools_dialog_is_read_only_retries_and_preserves_input(self, tmp_path):
        """只覆盖弹窗读取、失败重试、参数隔离与输入保留，不冻结具体工具文案。"""
        script = _DOM_STUB + r'''
document.body = makeElement("body");
Element.prototype.showModal = function() { this.open = true; };
Element.prototype.close = async function() { this.open = false; await this.dispatchEvent({type:"close"}); document.ids.delete(this.id); };
const chatScroll = makeElement("chatScroll");
const input = makeElement("chatInput"); input.value = "保留的草稿";
const opener = makeElement("quickTools", "button");
const { api } = await import(__API__);
const { showToolsPanel } = await import(__CHAT__);
let failed = true;
api.listTools = async () => { if (failed) throw new Error("断网"); return {tools:[{name:"sample_tool",description:"查询公开资料。参数：secret_key 不应显示"}]}; };
await showToolsPanel();
if (!byClass(document.body,"btn-retry").length) throw new Error("没有失败重试");
failed = false; await byClass(document.body,"btn-retry")[0].click();
const dialog = document.getElementById("chatToolsDialog");
if (!dialog.open || !dialog.textContent.includes("查询公开资料。") || dialog.textContent.includes("secret_key")) throw new Error("工具描述或参数隔离错误");
if (input.value !== "保留的草稿" || chatScroll.children.length) throw new Error("弹窗污染了会话或草稿");
await byClass(dialog,"chat-tools-close")[0].click();
if (document.activeElement !== opener || dialog.parentNode?.children.includes(dialog)) throw new Error("未清理弹窗或恢复焦点");
'''
        script = script.replace("__API__", json.dumps(_module_url("src/api/static/js/api.js")))
        script = script.replace("__CHAT__", json.dumps(_module_url("src/api/static/js/chat.js")))
        _run_node(tmp_path, script)

    def test_negative_equity_risk_is_localized_in_cards_and_legacy_markdown(self, tmp_path):
        script = _DOM_STUB + r"""
const {riskText, localizeReportMarkdown, renderStockReport} = await import(__RENDERER__);
const expected = "净资产为负（资不抵债风险）";
if (riskText("negative_equity") !== expected) throw new Error("负权益风险没有中文标签");
const markdown = localizeReportMarkdown("- negative_equity\n- roe_low");
if (markdown.includes("negative_equity") || !markdown.includes(expected)) {
  throw new Error("旧 Markdown 中的负权益风险没有本地化");
}
const article = renderStockReport({symbol: "00001.HK", market: "hk", dimensions: {
  financial: {status: "partial", risk_flags: ["negative_equity", "negative_equity"]},
}});
if (article.textContent.includes("negative_equity") || !article.textContent.includes(expected)) {
  throw new Error("结构化报告暴露风险代码");
}
const financial = article.children.find(section => section.id === "report-financial");
const flags = financial ? byClass(financial, "flag") : [];
if (flags.length !== 1 || !flags[0].textContent.includes(expected)) {
  throw new Error("维度风险没有使用中文标签或没有去重");
}
"""
        _run_node(tmp_path, script.replace("__RENDERER__", json.dumps(_module_url("src/api/static/js/report-renderer.js"))))

    def test_hk_news_table_preserves_source_links(self, tmp_path):
        script = _DOM_STUB + r"""
const {renderStockReport} = await import(__RENDERER__);
const article = renderStockReport({symbol: "00700.HK",market:"hk",dimensions:{sentiment:{status:"ok",metrics:{
  news_fetched_at:"2026-10-23T20:41:00+08:00",
  news_notes:["部分关键词查询失败或未执行，检索不完整。","已达到单关键词100条候选上限，不保证覆盖窗口内全部新闻。"],
  news_items:[{title:"公司回购股份",published_at:"2026-10-23T18:21:00+08:00",links:[
    {media:"媒体甲",url:"https://example.com/a"},{media:"媒体乙",url:"https://example.com/b"}
  ]}]}}}});
const news = descendants(article).find(node => node.id === "report-sentiment");
if (!news) throw new Error("新闻区缺失");
const table = descendants(news).find(node => node.tagName === "TABLE");
const cells = descendants(table).filter(node => node.tagName === "TD");
if (cells.map(node => node.textContent).join("|") !== "2026-10-23|公司回购股份|媒体甲、媒体乙") throw new Error("新闻表列值错误");
const links = descendants(news).filter(node => node.tagName === "A");
if (links.map(node => node.getAttribute("href")).join("|") !== "https://example.com/a|https://example.com/b") throw new Error("新闻表丢失安全来源链接");
if (news.textContent.includes("https://") || news.textContent.includes("· 原文")) throw new Error("链接文字泄露");
for (const diagnostic of ["原采集时间", "部分关键词", "候选上限"]) {
  if (news.textContent.includes(diagnostic)) throw new Error(`采集诊断不应出现在新闻正文：${diagnostic}`);
}
""".replace("__RENDERER__", json.dumps(_module_url("src/api/static/js/report-renderer.js")))
        _run_node(tmp_path, script)

    def test_hk_live_report_cache_expires_and_filters_dates(self, tmp_path):
        """港股实时缓存不续期旧新闻；A股及归档渲染不受影响。"""
        report_url = json.dumps(_module_url("src/api/static/js/report.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
makeElement("reportContent");
const { store } = await import(__STATE_URL__);
const { openReport } = await import(__REPORT_URL__);
let now = Date.parse("2026-10-23T10:00:00+08:00");
Date.now = () => now;
const calls = [];
function data(symbol, market = "hk", fetched = now) {
  return {symbol, name: symbol, market, generated_at: new Date(now).toISOString(),
    data_quality: {dimensions:[{key:"sentiment",fields:[{label:"检索状态",value:"旧状态"}]}]},
    dimensions: {sentiment: {status: "ok", metrics: {news_fetched_at: new Date(fetched).toISOString(),
      news_notes:["部分关键词查询失败或未执行，检索不完整。","已达到单关键词100条候选上限"],
      news_items: [
        {title: "有效新闻", published_at: "2026-10-23T09:00:00+08:00", links: []},
        {title: "过期新闻不应展示", published_at: "2026-09-23T09:00:00+08:00", links: []},
        {title: "未来新闻不应展示", published_at: "2026-10-24T09:00:00+08:00", links: []}
      ]}}}};
}
globalThis.fetch = async (url, options) => {
  calls.push(JSON.parse(options.body));
  return {ok: true, json: async () => data(calls.at(-1).symbol)};
};
await openReport("00700.HK");
if (calls.length !== 1) throw new Error("首次必须请求");
if (document.getElementById("reportContent").textContent.includes("不应展示")) throw new Error("展示前必须过滤日期");
if (document.getElementById("reportContent").textContent.includes("候选上限")) throw new Error("缓存过滤不能将后台诊断重新带入附录");
const original = store.reportCache["00700.HK"];
if (original.dimensions.sentiment.metrics.news_items.length !== 3) throw new Error("展示不能改写缓存原文或归档事实");
now += 3599000;
await openReport("00700.HK");
if (calls.length !== 1) throw new Error("一小时内应复用");
if (document.getElementById("reportContent").textContent.includes("部分关键词")) throw new Error("复用缓存不能展示诊断文案");
now += 1000;
await openReport("00700.HK");
if (calls.length !== 2) throw new Error("一小时到期必须请求");
await openReport("00700.HK", "stockInput", true);
if (calls.length !== 3 || !calls.at(-1).refresh_cache) throw new Error("手动刷新必须透传");
store.reportCache["09988.HK"] = data("09988.HK", "hk", now - 3600001);
await openReport("09988.HK");
if (calls.length !== 4) throw new Error("新报告不能续期旧采集时间");
now = Date.parse("2026-10-23T23:59:30+08:00");
await openReport("00005.HK");
const beforeDayChange = calls.length;
now += 60000;
await openReport("00005.HK");
if (calls.length !== beforeDayChange + 1) throw new Error("跨香港日期必须刷新");
store.reportCache["600519"] = data("600519", "a-shares", now - 864000000);
const beforeA = calls.length;
await openReport("600519");
if (calls.length !== beforeA) throw new Error("不改变A股缓存语义");
await byClass(document.getElementById("reportContent"), "btn-refresh")[0].click();
if (calls.length !== beforeA + 1 || !calls.at(-1).refresh_cache) throw new Error("A股手动刷新必须跳过新鲜缓存");
""".replace("__REPORT_URL__", report_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    @pytest.mark.asyncio
    async def test_index_html_served(self, client):
        resp = await client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        assert "Stock Robot" in resp.text


    @pytest.mark.asyncio
    async def test_workspace_shell_has_accessible_landmarks(self, client):
        """工作台外壳提供移动端可访问入口与覆盖层。"""
        html = (await client.get("/")).text

        assert 'id="appLayout"' in html
        assert 'aria-label="主要导航"' in html
        assert 'id="mobileNavToggle"' in html
        assert 'id="workspaceBackdrop"' in html


    @pytest.mark.asyncio
    async def test_index_is_not_cached(self, client):
        """本地前端入口必须随服务更新重新读取，不能复用旧模块版本。"""
        response = await client.get("/")

        assert response.headers["cache-control"] == "no-store"

        for path in ("/index.html", "/login.html"):
            assert (await client.get(path)).headers["cache-control"] == "no-store"

    @pytest.mark.asyncio
    async def test_static_resources_revalidate_and_changes_replace_cached_content(self, tmp_path):
        from fastapi import FastAPI

        from api.static_files import WebStaticFiles

        source = tmp_path / "app.js"
        source.write_text("export const value = 1;", encoding="utf-8")
        app = FastAPI()
        app.mount("/", WebStaticFiles(directory=tmp_path))
        async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
            first = await client.get("/app.js")
            assert first.status_code == 200
            assert first.headers["cache-control"] == "no-cache"
            conditional = {"If-None-Match": first.headers["etag"]}
            cached = await client.get("/app.js", headers=conditional)
            assert cached.status_code == 304 and cached.content == b""
            assert cached.headers["cache-control"] == "no-cache"
            assert (await client.head("/app.js", headers=conditional)).status_code == 304

            source.write_text("export const value = 200;", encoding="utf-8")
            updated = await client.get("/app.js", headers=conditional)
            assert updated.status_code == 200
            assert updated.text == "export const value = 200;"
            assert updated.headers["etag"] != first.headers["etag"]


    @pytest.mark.asyncio
    async def test_js_modules_served(self, client):
        for path in ("/js/app.js", "/js/api.js", "/js/state.js", "/js/markdown.js",
                     "/js/chat.js", "/js/sessions.js", "/js/components.js",
                     "/js/report.js", "/js/indexview.js", "/js/report-renderer.js",
                     "/js/report-drawer.js", "/js/workspace-modal.js",
                     "/js/settings.js", "/js/report-library.js"):
            resp = await client.get(path)
            assert resp.status_code == 200, path


    def test_markdown_renderer_escapes_untrusted_input_and_formats_safe_blocks(self):
        """防止块级解析放行脚本、危险链接或破坏代码块原样显示。"""
        node = shutil.which("node")
        if node is None:
            pytest.skip("Node.js 不可用")

        markdown_url = json.dumps(_module_url("src/api/static/js/markdown.js"))
        script = r"""
const { renderMarkdown } = await import(__MARKDOWN_URL__);
const html = renderMarkdown(`# 标题

1. 第一项
2. 第二项

> 风险提示
> 关注现金流

普通段落中的 *强调* 与 [安全链接](https://example.com)。

<script>alert(1)</script>
[坏链接](javascript:alert(1))

\`\`\`
**代码原样** [不应解析](https://example.com)
\`\`\``);

if (!html.includes("<h1>标题</h1>")) throw new Error("缺少标题");
if (!html.includes("<ol><li>第一项</li><li>第二项</li></ol>")) {
  throw new Error("缺少有序列表");
}
if (!html.includes("<blockquote>风险提示<br>关注现金流</blockquote>")) {
  throw new Error("缺少连续引用");
}
if (!html.includes("<em>强调</em>")) throw new Error("缺少强调");
if (!html.includes('href="https://example.com"')) throw new Error("安全链接未保留");
if (html.includes("<script>") || !html.includes("&lt;script&gt;alert(1)&lt;/script&gt;")) {
  throw new Error("未转义脚本");
}
if (html.includes("javascript:")) throw new Error("放行危险链接");
const code = html.match(/<pre><code>([\s\S]*?)<\/code><\/pre>/)?.[1] || "";
if (!code.includes("**代码原样** [不应解析](https://example.com)")
    || code.includes("<strong>") || code.includes("<a ")) {
  throw new Error("代码块不应进行行内格式化");
}
""".replace("__MARKDOWN_URL__", markdown_url)
        result = subprocess.run(
            [node, "--input-type=module", "--eval", script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

    def test_hk_report_renderer_explains_unscored_metrics_and_currency(self, tmp_path):
        renderer_url = json.dumps(_module_url("src/api/static/js/report-renderer.js"))
        script = _DOM_STUB + r'''
const { renderStockReport } = await import(__RENDERER_URL__);
const report = {
  market: "hk", symbol: "00700.HK", name: "腾讯控股",
  score: { final: null }, score_rows: [{ label: "财务健康", score: "N/A", weight: "30%" }],
  data_quality: { status: "partial", signal_allowed: false, has_analysis_data: true, coverage: 47.5 },
  dimensions: { financial: { status: "partial", metrics: { latest_quarter: "2026-06-30", revenue: 396431000000 } } },
};
const article = renderStockReport(report);
if (!article.textContent.includes("最新报告期") || !article.textContent.includes("原币")) throw new Error("港股期间或币种说明缺失");
if (!article.textContent.includes("评分不适用") || !article.textContent.includes("分析数据覆盖")) throw new Error("港股仍被当作待完成A股评分");
if (article.textContent.includes("计分数据覆盖") || byClass(article, "score-rows").length) throw new Error("港股展示了A股计分控件");
'''.replace("__RENDERER_URL__", renderer_url)
        _run_node(tmp_path, script)

    def test_hk_shared_coverage_and_indicators_are_localized(self, tmp_path):
        renderer_url = json.dumps(_module_url("src/api/static/js/report-renderer.js"))
        script = _DOM_STUB + r'''
const { renderStockReport } = await import(__RENDERER_URL__);
const report = {
  market: "hk", symbol: "00700.HK", name: "腾讯控股", score: {final: null},
  data_quality: {status: "partial", has_analysis_data: true, coverage: 100,
    available_dimensions: 3, applicable_dimensions: 3,
    dimensions: [{key: "industry", title: "行业", status: "not_applicable", applicable: false,
      fields: [{label: "适用范围", value: "本期港股分析不支持"}]}]},
  dimensions: {technical: {status: "ok", metrics: {ma_5: 443.2266666666667, macd_dif: -5.305251657462463, volume_ratio: 0.8621968458224063}},
    industry: {status: "unavailable", summary: "不应当作为数据缺失", metrics: {}}},
};
const article = renderStockReport(report);
for (const text of ["可用维度覆盖：3/3（100%）", "不代表字段完整", "5 日均线", "MACD DIF", "近5日与此前20日均量比", "不适用", "443.23", "-5.305", "0.86"]) {
  if (!article.textContent.includes(text)) throw new Error(`缺少港股共享事实展示: ${text}`);
}
for (const raw of ["443.2266666666667", "-5.305251657462463", "0.8621968458224063"]) {
  if (article.textContent.includes(raw)) throw new Error(`技术指标未按显示精度格式化: ${raw}`);
}
if (article.textContent.includes("不应当作为数据缺失") || article.textContent.includes("not_applicable")) throw new Error("不适用状态未正确显示");
'''.replace("__RENDERER_URL__", renderer_url)
        _run_node(tmp_path, script)

    def test_report_renderer_handles_variants_and_unsafe_text(self, tmp_path):
        renderer_url = json.dumps(_module_url("src/api/static/js/report-renderer.js"))
        script = _DOM_STUB + r"""
const {
  localizeReportMarkdown, normalizeArtifactReport, renderStockReport, renderReportSummary,
} = await import(__RENDERER_URL__);

const report = {
  code: "000001",
  name: '<img src=x onerror="boom">',
  overview: { industry: "银行", latest_close: 12.3, change_pct: -1.2 },
  score: { final: 1.2000000000000002, risk_deduction: 1 },
  score_rows: [{ label: "财务", score: 1.2000000000000002, weight: "30%" }],
  dimensions: {
    financial: {
      status: "ok",
      score: 8,
      summary: "**稳健** <script>alert(1)</script>",
      metrics: { latest_close: 12.3, nested: { value: 3 } },
      risk_flags: ["roe_low", "roe_low"],
    },
    technical: {
      status: "ok",
      score: 1.2000000000000002,
      summary: "技术面承压",
      risk_flags: ["bearish_ma"],
    },
    industry: {
      status: "ok",
      metrics: {
        peers: ["601398", "601939"],
        peer_names: { "601398": "工商银行", "601939": "建设银行" },
        peer_scope: "申万一级",
        peer_industry: "银行",
        top_peers: [{ symbol: "600036", name: "招商银行", market_cap: 60330000000, pe_ttm: 6.2, pb: 0.8 }],
      },
    },
    sentiment: {
      summary: "消息平稳",
      metrics: { headlines: ["业绩增长超预期", "机构上调目标价"] },
      risk_flags: ["舆情波动"],
    },
  },
  comments: ["第一段结论。\n\n第二段", "补充说明"],
  signal: { label: "持有", action: "控制仓位" },
  generated_at: "2026-08-24T08:30:00+08:00",
};

const article = renderStockReport(report);
if (article.tagName !== "ARTICLE" || !article.classList.contains("stock-report")) {
  throw new Error("renderStockReport 必须返回 stock-report article");
}
const sectionIds = article.querySelectorAll("section[id]").map((section) => section.id);
const expectedIds = [
  "report-summary", "report-score", "report-financial", "report-technical",
  "report-valuation", "report-industry", "report-sentiment",
  "report-commentary",
];
for (const id of expectedIds) {
  if (!sectionIds.includes(id)) throw new Error(`缺少稳定章节 ${id}`);
}
if (!article.textContent.includes('<img src=x onerror="boom">')) {
  throw new Error("标的名称应以文本展示");
}
const htmlValues = descendants(article).map((node) => node.innerHTML).filter(Boolean);
if (htmlValues.some((value) => value.includes("<script>"))) {
  throw new Error("自然语言字段未经 markdown 转义");
}
if (!htmlValues.some((value) => value.includes("&lt;script&gt;"))) {
  throw new Error("维度摘要未经过 markdown 渲染");
}
if (article.textContent.includes("undefined") || article.textContent.includes("[object Object]")) {
  throw new Error("缺失字段或对象指标不可泄漏 JS 默认字符串");
}
if (!article.textContent.includes("最新收盘价") || !article.textContent.includes("nested · value")
    || article.textContent.includes('{\n  "value": 3\n}')) {
  throw new Error("对象指标应拆为可读字段，不能展示 JSON");
}
if (!article.textContent.includes("同行范围") || !article.textContent.includes("银行")
    || ["同行业公司", "工商银行", "建设银行", "头部同行公司", "招商银行", "peer_names"].some(text=>article.textContent.includes(text))) {
  throw new Error("历史行业报告只保留范围与汇总，不能展开同行名单");
}
if (article.textContent.includes("roe_low") || article.textContent.includes("bearish_ma")
    || !article.textContent.includes("净资产收益率偏低")
    || !article.textContent.includes("均线呈空头排列")) {
  throw new Error("风险代码必须转换为中文提示");
}
if (article.textContent.includes("1.2000000000000002")
    || !article.textContent.includes("1.2")) {
  throw new Error("评分必须保留一位小数");
}
if ((article.textContent.match(/财务数据/g) || []).length !== 1) {
  throw new Error("维度标题不得重复展示");
}
const headlines = descendants(article).find(node => node.tagName === "TABLE" && node.textContent.includes("业绩增长超预期"));
if (!headlines || descendants(headlines).filter(node => node.tagName === "TR").length !== 3
    || !headlines.textContent.includes("业绩增长超预期")
    || !headlines.textContent.includes("机构上调目标价")) {
  throw new Error("舆情标题必须逐条纵向展示");
}
const riskFlags = byClass(article, "flag").map((node) => node.textContent);
if (riskFlags.length !== 2 || new Set(riskFlags).size !== 2
    || !["净资产收益率偏低", "均线呈空头排列"].every(
      (text) => riskFlags.some((value) => value.includes(text)))) {
  throw new Error("风险应在对应维度跨维度去重展示");
}
const commentary = byClass(article, "report-commentary-intro")[0];
if (!commentary || !commentary.innerHTML.includes("第一段结论") || !commentary.innerHTML.includes("第二段")) {
  throw new Error("综合研判应保留原解读段落");
}
const legacyMarkdown = localizeReportMarkdown("- roe_low\n趋势：bear\n估值：undervalued");
if (legacyMarkdown.includes("roe_low") || legacyMarkdown.includes("bear")
    || legacyMarkdown.includes("undervalued")
    || !legacyMarkdown.includes("净资产收益率偏低")
    || !legacyMarkdown.includes("空头") || !legacyMarkdown.includes("低估")) {
  throw new Error("报告库旧 Markdown 的内部标签必须转换为中文");
}

const artifact = {
  artifact_id: "artifact-1",
  symbol: "000001",
  created_at: 1787531400,
  payload: report,
};
const summary = renderReportSummary(artifact);
if (summary.dataset.artifactId !== "artifact-1") throw new Error("摘要卡缺少成果 ID");
if (!summary.textContent.includes("3 项风险")) throw new Error("摘要卡风险计数错误");
const conclusion = byClass(summary, "report-summary-conclusion")[0];
if (!conclusion || !conclusion.innerHTML.includes("第一段结论")) {
  throw new Error("摘要卡应优先使用 commentary/comments 第一段");
}
const openButton = byClass(summary, "report-summary-open")[0];
if (!openButton || (openButton.listeners.click || []).length !== 0) {
  throw new Error("摘要卡按钮不得内置业务监听器");
}
const partialArtifact = {
  artifact_id: "artifact-2",
  symbol: "600000",
  generated_at: "2026-08-24T10:00:00+08:00",
  payload: { symbol: null, code: undefined, name: "浦发银行" },
};
const normalized = normalizeArtifactReport(partialArtifact);
if (normalized.symbol !== "600000" || normalized.name !== "浦发银行"
    || normalized.generated_at !== "2026-08-24T10:00:00+08:00") {
  throw new Error("payload 的 null/undefined 不得覆盖成果外层有效报告字段");
}
const partialSummary = renderReportSummary(partialArtifact);
if (!partialSummary.textContent.includes("600000")) {
  throw new Error("payload 缺少代码时应兼容成果外层 symbol");
}
const drawerArticle = renderStockReport(report, { sectionIdPrefix: "drawer-" });
const pageArticle = renderStockReport(report, { sectionIdPrefix: "page-" });
const allSectionIds = [
  ...drawerArticle.querySelectorAll("section[id]"),
  ...pageArticle.querySelectorAll("section[id]"),
].map((section) => section.id);
if (new Set(allSectionIds).size !== allSectionIds.length
    || !allSectionIds.includes("drawer-report-summary")
    || !allSectionIds.includes("page-report-summary")) {
  throw new Error("主报告与抽屉并存时章节 ID 必须唯一");
}
""".replace("__RENDERER_URL__", renderer_url)
        _run_node(tmp_path, script)

    def test_entry_error_follows_moved_and_global_search_inputs(self, tmp_path):
        """422 必须在实际触发输入附近给出可见提示。"""
        components_url = json.dumps(_module_url("src/api/static/js/components.js"))
        script = _DOM_STUB + r"""
const globalForm = makeElement("globalForm", "form");
globalForm.className = "global-stock-search";
const globalWrap = makeElement("globalWrap");
globalWrap.className = "entry-input-wrap";
const globalInput = makeElement("globalStockSearch", "input");
globalWrap.appendChild(globalInput);
globalForm.appendChild(globalWrap);
const analysisEntry = makeElement("analysisEntry");
analysisEntry.className = "analysis-entry";
const analysisWrap = makeElement("analysisWrap");
analysisWrap.className = "entry-input-wrap";
const stockInput = makeElement("stockInput", "input");
analysisWrap.appendChild(stockInput);
analysisEntry.appendChild(analysisWrap);

const { showEntryError, clearEntryError } = await import(__COMPONENTS_URL__);
showEntryError("globalStockSearch", "股票代码无效");
showEntryError("stockInput", "股票代码无效");
if (!globalWrap.querySelector(".entry-error")
    || !analysisWrap.querySelector(".entry-error")
    || globalInput.getAttribute("aria-describedby") !== "globalStockSearch-error") {
  throw new Error("迁移后的输入没有显示 422 错误");
}
clearEntryError("globalStockSearch");
if (globalWrap.querySelector(".entry-error")
    || globalInput.getAttribute("aria-describedby") !== null) {
  throw new Error("清理全局搜索错误后仍残留提示");
}
""".replace("__COMPONENTS_URL__", components_url)
        _run_node(tmp_path, script)

    def test_report_library_renders_list_detail_and_back_button(self, tmp_path):
        node = shutil.which("node")
        if node is None:
            pytest.skip("Node.js 不可用")

        library_url = json.dumps(_module_url("src/api/static/js/report-library.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const root = makeElement("reportLibraryContent");
makeElement("currentViewTitle", "h1");
const { api } = await import(__API_URL__);
const { bus } = await import(__STATE_URL__);
const { initReportLibrary } = await import(__LIBRARY_URL__);

api.listReports = async () => ({ total: 1, reports: [{
  id: "abc", type: "backtest", title: "000001 技术策略回测报告",
  symbol: "000001", path: "backtests/report_technical/000001/2026-08/run-1/report.md",
  generated_at: 1787994863, strategy_id: "report_technical",
  strategy_version: "v1", start_date: "2025-01-02", end_date: "2026-08-28",
  has_equity_curve: true, has_trades: true, legacy: false,
}] });
api.getReport = async () => ({
  report: { id: "abc", type: "backtest", title: "000001 技术策略回测报告",
    symbol: "000001", path: "backtests/report_technical/000001/2026-08/run-1/report.md",
    generated_at: 1787994863, strategy_id: "report_technical" },
  markdown: "# 回测报告\n\n正文",
  summary: { metrics: { total_return: 0.1842, max_drawdown: -0.0786, sharpe: 1.21 },
    trades_count: 26 },
  equity_curve: { columns: ["净值日期", "策略净值", "基准净值"],
    rows: [{ "净值日期": "2026-01-01", "策略净值": "1.0", "基准净值": "1.0" },
           { "净值日期": "2026-01-02", "策略净值": "1.1", "基准净值": "1.02" }] },
  trades: { columns: ["trade_date", "side", "price", "return_pct"],
    rows: [{ trade_date: "2026-04-26", side: "sell", price: "11.31", return_pct: "0.0854" }] },
  missing_artifacts: [],
});
api.downloadReportUrl = () => "/api/v1/reports/abc/download";

initReportLibrary();
const event = new Event("view-change");
Object.defineProperty(event, "detail", { value: { view: "report-library" } });
bus.dispatchEvent(event);
await new Promise((resolve) => setTimeout(resolve, 0));

if (!root.textContent.includes("已保存报告") || !root.textContent.includes("打开详情")) {
  throw new Error("未渲染报告库列表页");
}
await byClass(root, "report-library-open")[0].click();
await new Promise((resolve) => setTimeout(resolve, 0));
if (!root.textContent.includes("累计收益") || !root.textContent.includes("+18.42%")
    || !root.textContent.includes("净值曲线") || !root.textContent.includes("交易明细")) {
  throw new Error("未渲染报告详情页的摘要与回测页签");
}
const markdownBody = byClass(root, "report-library-markdown")[0].innerHTML;
if (markdownBody.includes("<h1>") || !markdownBody.includes("<h2>回测报告</h2>")) {
  throw new Error("报告正文标题须低于唯一的页面主标题");
}
const buttons = descendants(root).filter((item) => item.tagName === "BUTTON");
await buttons.find((item) => item.textContent.includes("净值曲线")).click();
if (!byClass(root, "report-library-curve")[0]) {
  throw new Error("未渲染净值曲线");
}
await descendants(root).filter((item) => item.tagName === "BUTTON")
  .find((item) => item.textContent.includes("交易明细")).click();
if (!root.textContent.includes("trade_date") || !root.textContent.includes("sell")) {
  throw new Error("未渲染交易明细表格");
}
const back = byClass(root, "report-library-back")[0];
if (!back || back.getAttribute("aria-label") !== "返回报告库" || back.textContent.trim()) {
  throw new Error("返回按钮必须是仅含可访问名称的 Chevron 图标按钮");
}
await back.click();
if (!root.textContent.includes("已保存报告")) {
  throw new Error("返回按钮未回到列表页");
}
""".replace("__LIBRARY_URL__", library_url)
        script = script.replace("__API_URL__", api_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_mobile_modal_isolates_background_focus_and_restores_it(self, tmp_path):
        """覆盖层开启后背景控件不可被 Tab 聚焦，关闭后应恢复。"""
        modal_url = json.dumps(_module_url("src/api/static/js/workspace-modal.js"))
        script = _DOM_STUB + r"""
let narrow = true;
window.matchMedia = () => ({ matches: narrow });
document.body = makeElement("body", "body");
const topbar = makeElement("topbar");
topbar.className = "topbar";
const topbarButton = makeElement("topbarButton", "button");
topbar.appendChild(topbarButton);
const sidebar = makeElement("sidebar", "aside");
const navButton = makeElement("navButton", "button");
sidebar.appendChild(navButton);
const main = makeElement("workspaceMain", "main");
const mainButton = makeElement("mainButton", "button");
main.appendChild(mainButton);
const drawer = makeElement("reportDrawer", "aside");
const drawerButton = makeElement("drawerButton", "button");
drawer.appendChild(drawerButton);
const closeButton = makeElement("reportDrawerClose", "button");
drawer.appendChild(closeButton);
const newSessionButton = makeElement("newSessionBtn", "button");
sidebar.appendChild(newSessionButton);
const navToggle = makeElement("mobileNavToggle", "button");
const layout = makeElement("appLayout");

const { openWorkspaceModal, closeWorkspaceModal, syncWorkspaceModal } = await import(__MODAL_URL__);
openWorkspaceModal("drawer");
if (!topbar.inert || !sidebar.inert || !main.inert || drawer.inert
    || drawer.getAttribute("aria-modal") !== "true") {
  throw new Error("报告抽屉未隔离背景焦点");
}
drawerButton.focus();
topbarButton.focus();
if (document.activeElement !== drawerButton) {
  throw new Error("背景控件仍能从抽屉夺取焦点");
}
closeWorkspaceModal("drawer");
if (topbar.inert || sidebar.inert || main.inert
    || drawer.getAttribute("aria-modal") !== "false") {
  throw new Error("关闭抽屉后没有恢复背景焦点");
}
topbarButton.focus();
if (document.activeElement !== topbarButton) {
  throw new Error("关闭抽屉后背景控件不能重新聚焦");
}
openWorkspaceModal("navigation");
if (!topbar.inert || !main.inert || sidebar.inert || !drawer.inert) {
  throw new Error("移动侧栏未仅保留自身焦点范围");
}
closeWorkspaceModal("navigation");

layout.classList.add("drawer-open");
narrow = false;
syncWorkspaceModal();
narrow = true;
syncWorkspaceModal();
if (!topbar.inert || !sidebar.inert || !main.inert
    || drawer.getAttribute("aria-modal") !== "true"
    || document.activeElement !== closeButton) {
  throw new Error("桌面已开抽屉缩窄后未重新建立模态隔离");
}
narrow = false;
syncWorkspaceModal();
if (topbar.inert || sidebar.inert || main.inert
    || drawer.getAttribute("aria-modal") !== "false") {
  throw new Error("抽屉变宽后仍错误隔离桌面背景");
}
layout.classList.remove("drawer-open");
document.body.classList.add("workspace-nav-open");
narrow = true;
syncWorkspaceModal();
if (!topbar.inert || !main.inert || sidebar.inert || !drawer.inert
    || document.activeElement !== newSessionButton) {
  throw new Error("侧栏宽窄往返后未恢复焦点隔离");
}

document.body.classList.remove("workspace-nav-open");
closeWorkspaceModal("navigation");
narrow = true;
document.body.classList.add("workspace-nav-open");
syncWorkspaceModal();
narrow = false;
syncWorkspaceModal();
layout.classList.add("drawer-open");
drawer.hidden = false;
narrow = true;
syncWorkspaceModal();
layout.classList.remove("drawer-open");
drawer.hidden = true;
closeWorkspaceModal("drawer");
if (!topbar.inert || !main.inert || sidebar.inert || !drawer.inert
    || document.activeElement !== newSessionButton
    || navToggle.getAttribute("aria-expanded") !== "true") {
  throw new Error("关闭抽屉后未重新激活保留的移动侧栏");
}
mainButton.focus();
if (document.activeElement !== newSessionButton) {
  throw new Error("关闭抽屉后背景报告触发器重新进入焦点顺序");
}
""".replace("__MODAL_URL__", modal_url)
        _run_node(tmp_path, script)

    def test_switch_view_announces_programmatic_view_changes(self, tmp_path):
        """会话选择、校验回退等程序化切换也要能同步页面标题。"""
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const chat = makeElement("view-chat");
chat.className = "view active";
const report = makeElement("view-report");
report.className = "view";
const index = makeElement("view-index");
index.className = "view";
const chatNav = makeElement("chatNav", "button");
chatNav.className = "nav-item on";
chatNav.dataset.view = "chat";
const reportNav = makeElement("reportNav", "button");
reportNav.className = "nav-item";
reportNav.dataset.view = "report";

const { bus, switchView } = await import(__STATE_URL__);
let received = null;
bus.addEventListener("view-change", (event) => { received = event.detail.view; });
switchView("report");
if (received !== "report" || !report.classList.contains("active")
    || chat.classList.contains("active")) {
  throw new Error("程序化视图切换没有通知标题层");
}
switchView("index");
if (received !== "index" || !index.classList.contains("active")
    || report.classList.contains("active") || !reportNav.classList.contains("on")) {
  throw new Error("指数视图未保持股指分析入口高亮");
}
""".replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_report_api_and_state_contract(self, tmp_path):
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = r"""
const calls = [];
globalThis.fetch = async (url, options = {}) => {
  calls.push({ url, options });
  return {
    ok: true,
    status: 200,
    json: async () => calls.length === 1
      ? { session_id: "s1", title: "新标题", title_source: "manual" }
      : { artifact: { artifact_id: "a1", session_id: "s1" } },
  };
};
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
await api.renameSession("s1", "新标题");
await api.getArtifact("s1", "a1");

if (calls[0].url !== "/api/v1/sessions/s1" || calls[0].options.method !== "PATCH") {
  throw new Error("renameSession 请求错误");
}
if (JSON.parse(calls[0].options.body).title !== "新标题") throw new Error("重命名标题错误");
if (calls[1].url !== "/api/v1/sessions/s1/artifacts/a1") {
  throw new Error("getArtifact 请求错误");
}
if (!store.sessionArtifacts || Array.isArray(store.sessionArtifacts)
    || Object.keys(store.sessionArtifacts).length !== 0) {
  throw new Error("sessionArtifacts 初始状态错误");
}
if (store.currentArtifact !== null || store.reportDrawerOpen !== false) {
  throw new Error("抽屉状态初值错误");
}
""".replace("__API_URL__", api_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_report_drawer_guards_focus_and_request_races(self, tmp_path):
        drawer_url = json.dumps(_module_url("src/api/static/js/report-drawer.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const layout = makeElement("appLayout");
const drawer = makeElement("reportDrawer", "aside");
drawer.hidden = true;
drawer.setAttribute("aria-hidden", "true");
const closeButton = makeElement("reportDrawerClose", "button");
const refreshButton = makeElement("reportDrawerRefresh", "button");
const errorBox = makeElement("reportDrawerError");
errorBox.hidden = true;
const nav = makeElement("reportDrawerNav", "nav");
const content = makeElement("reportDrawerContent");
const trigger = makeElement("artifactTrigger", "button");

const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { openReportDrawer, closeReportDrawer, initReportDrawer } = await import(__DRAWER_URL__);
initReportDrawer();
initReportDrawer();
if ((closeButton.listeners.click || []).length !== 1
    || (refreshButton.listeners.click || []).length !== 1
    || (document.listeners.keydown || []).length !== 1) {
  throw new Error("initReportDrawer 重复绑定监听器");
}

const payloadB = {
  symbol: null, name: "B 报告", commentary: "B 结论",
  dimensions: { financial: { risk_flags: [] } },
};
const artifactB = {
  artifact_id: "b", session_id: "s1", symbol: "000002", payload: payloadB,
};
await openReportDrawer(artifactB, trigger);
if (drawer.hidden || drawer.getAttribute("aria-hidden") !== "false"
    || !layout.classList.contains("drawer-open") || !store.reportDrawerOpen) {
  throw new Error("抽屉未正确展开");
}
if (document.activeElement !== closeButton) {
  throw new Error("打开抽屉后键盘焦点未进入抽屉");
}
if (!content.textContent.includes("B 报告") || !content.textContent.includes("000002")
    || nav.children.length === 0) {
  throw new Error("抽屉未使用共享归一化报告或动态章节导航");
}
await nav.children[0].click();
const firstSection = content.children[0].querySelectorAll("section[id]")[0];
if (firstSection.scrolledWith?.behavior !== "smooth" || firstSection.scrolledWith?.block !== "start") {
  throw new Error("章节导航未平滑滚动");
}
closeReportDrawer();
if (!drawer.hidden || drawer.getAttribute("aria-hidden") !== "true"
    || layout.classList.contains("drawer-open") || store.reportDrawerOpen
    || document.activeElement !== trigger) {
  throw new Error("抽屉关闭状态或焦点归还错误");
}

await openReportDrawer(artifactB, trigger);
await openReportDrawer(artifactB);
closeReportDrawer();
if (document.activeElement !== trigger) {
  throw new Error("无 trigger 重开抽屉时丢失了原始焦点来源");
}

let resolveA;
api.getArtifact = () => new Promise((resolve) => { resolveA = resolve; });
const pendingA = openReportDrawer({ artifact_id: "a", session_id: "s1", symbol: "000001" });
await openReportDrawer(artifactB);
resolveA({ artifact: {
  artifact_id: "a", session_id: "s1",
  payload: { symbol: "000001", name: "迟到的 A 报告" },
} });
await pendingA;
if (!content.textContent.includes("B 报告") || content.textContent.includes("迟到的 A 报告")) {
  throw new Error("迟到加载响应覆盖了当前报告");
}

const oldReport = content.children[0];
let rejectRefresh;
api.analyze = () => new Promise((resolve, reject) => { rejectRefresh = reject; });
const failedRefresh = refreshButton.click();
if (content.children[0] !== oldReport) throw new Error("刷新期间不应清空旧报告");
rejectRefresh(new Error("刷新失败"));
await failedRefresh;
if (content.children[0] !== oldReport || errorBox.hidden
    || !errorBox.textContent.includes("刷新失败")) {
  throw new Error("刷新失败应保留旧内容并仅显示错误");
}

let resolveRefresh;
api.analyze = () => new Promise((resolve) => { resolveRefresh = resolve; });
const lateRefresh = refreshButton.click();
closeReportDrawer();
resolveRefresh({ symbol: "000002", name: "关闭后迟到刷新" });
await lateRefresh;
if (store.currentArtifact?.payload?.name === "关闭后迟到刷新") {
  throw new Error("关闭后的迟到刷新更新了当前成果");
}

await openReportDrawer(artifactB, trigger);
await document.dispatch("keydown", { key: "Escape", preventDefault() {} });
if (!drawer.hidden || document.activeElement !== trigger) throw new Error("Escape 未关闭抽屉");
""".replace("__DRAWER_URL__", drawer_url)
        script = script.replace("__API_URL__", api_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_chat_stream_artifacts_stay_in_their_session(self, tmp_path):
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        drawer_url = json.dumps(_module_url("src/api/static/js/report-drawer.js"))
        script = _DOM_STUB + r"""
const chatScroll = makeElement("chatScroll");
const chatInput = makeElement("chatInput", "textarea");
const sendButton = makeElement("sendBtn", "button");
makeElement("appLayout");
const drawer = makeElement("reportDrawer", "aside");
drawer.hidden = true;
drawer.setAttribute("aria-hidden", "true");
makeElement("reportDrawerError");
makeElement("reportDrawerNav", "nav");
makeElement("reportDrawerContent");

const { api } = await import(__API_URL__);
const { store, bus } = await import(__STATE_URL__);
const { sendMessage } = await import(__CHAT_URL__);
const { closeReportDrawer } = await import(__DRAWER_URL__);
store.currentSessionId = "s1";
let titleEvents = 0;
bus.addEventListener("session-title", () => { titleEvents += 1; });
const firstArtifact = {
  artifact_id: null, session_id: "s1", symbol: "000001",
  payload: { symbol: "000001", name: "平安银行", commentary: "结论" },
};
api.chatStream = async (message, sessionId, handlers) => {
  if (message !== "分析平安银行" || sessionId !== "s1") throw new Error("发送参数错误");
  handlers.session_title({ session_id: "s1", title: "平安银行研究" });
  handlers.artifact({ artifact: firstArtifact, persisted: false });
  handlers.done({});
};
await sendMessage("分析平安银行");
if (store.sessionDetails.s1.title !== "平安银行研究" || titleEvents !== 1) {
  throw new Error("session_title 未更新当前会话元数据并通知列表");
}
if (store.sessionArtifacts.s1.length !== 1 || store.sessionArtifacts.s1[0].persisted !== false) {
  throw new Error("artifact 未按会话缓存持久化状态");
}
const cards = byClass(chatScroll, "report-summary-card");
if (cards.length !== 1 || !cards[0].textContent.includes("未保存到历史记录")) {
  throw new Error("未持久化成果缺少非阻塞卡片提示");
}
const openButton = byClass(cards[0], "report-summary-open")[0];
await openButton.click();
if (!store.reportDrawerOpen || store.currentArtifact?.symbol !== "000001") {
  throw new Error("报告摘要按钮未打开对应成果");
}
closeReportDrawer();
if (document.activeElement !== openButton) throw new Error("抽屉焦点未归还摘要触发按钮");

const cardCount = byClass(chatScroll, "report-summary-card").length;
store.currentSessionId = "s1";
api.chatStream = async (_message, _sessionId, handlers) => {
  store.currentSessionId = "s2";
  handlers.artifact({ artifact: {
    artifact_id: "late", session_id: "s1", symbol: "600000",
    payload: { symbol: "600000", name: "迟到报告" },
  }, persisted: true });
  handlers.done({});
};
await sendMessage("继续分析");
if (!store.sessionArtifacts.s1.some((item) => item.artifact_id === "late")) {
  throw new Error("切换会话后迟到成果未缓存回原会话");
}
if (byClass(chatScroll, "report-summary-card").length !== cardCount) {
  throw new Error("旧会话迟到成果渲染进了新会话");
}
""".replace("__CHAT_URL__", chat_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url).replace("__DRAWER_URL__", drawer_url)
        _run_node(tmp_path, script)

    def test_chat_history_restores_artifacts_and_empty_suggestions(self, tmp_path):
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const chatScroll = makeElement("chatScroll");
const chatInput = makeElement("chatInput", "textarea");
const { store } = await import(__STATE_URL__);
const { renderMessageHistory, handleChatInputKeydown } = await import(__CHAT_URL__);
store.currentSessionId = "history";
const linked = {
  artifact_id: "linked", session_id: "history", message_id: "tool-1",
  symbol: "000001", payload: { symbol: "000001", name: "关联成果" },
};
const linkedAgain = {
  artifact_id: "linked-again", session_id: "history", message_id: "tool-3",
  symbol: "000001", payload: { symbol: "000001", name: "同代码第二份成果" },
};
const legacy = {
  artifact_id: "legacy", session_id: "history", message_id: null,
  symbol: "600000", payload: { symbol: "600000", name: "旧成果" },
};
renderMessageHistory([
  { role: "user", content: "分析", id: "question-1" },
  { role: "assistant", content: "结论", id: "answer-1" },
  { role: "tool", content: "[analyze_stock] success: 000001 成功", message_id: "tool-1" },
  { role: "tool", content: "[analyze_stock] error: 000001 失败", message_id: "tool-2" },
  { role: "tool", content: "[analyze_stock] success: 000001 再次成功", message_id: "tool-3" },
], [linked, linkedAgain, legacy]);
const cards = byClass(chatScroll, "report-summary-card");
if (cards.length !== 3) throw new Error("历史成果卡恢复数量错误");
const orphanGroups = byClass(chatScroll, "artifact-history-orphans");
if (orphanGroups.length !== 1 || !orphanGroups[0].textContent.includes("研究成果")
    || !orphanGroups[0].textContent.includes("旧成果")) {
  throw new Error("无 message_id 的旧成果未放入结尾研究成果区");
}
const internalCards = byClass(chatScroll, "card-title")
  .filter((node) => ["工具结果", "执行计划"].includes(node.textContent));
if (internalCards.length !== 0 || chatScroll.textContent.includes("000001 失败")) {
  throw new Error("历史会话泄露了工具结果或执行计划气泡");
}

renderMessageHistory([], []);
const suggestions = byClass(chatScroll, "research-suggestion");
    if (suggestions.length !== 4) throw new Error("空会话应展示四个研究建议");
await suggestions[0].click();
if (!chatInput.value || byClass(chatScroll, "msg").length !== 0) {
  throw new Error("研究建议应只填充输入框而不发送");
}

let sends = 0;
const send = () => { sends += 1; };
const ime = { key: "Enter", isComposing: true, preventDefault() { this.blocked = true; } };
handleChatInputKeydown(ime, send);
const shifted = { key: "Enter", shiftKey: true, preventDefault() { this.blocked = true; } };
handleChatInputKeydown(shifted, send);
const plain = { key: "Enter", preventDefault() { this.blocked = true; } };
handleChatInputKeydown(plain, send);
if (sends !== 1 || ime.blocked || shifted.blocked || !plain.blocked) {
  throw new Error("IME 或 Enter/Shift+Enter 键盘行为错误");
}
""".replace("__CHAT_URL__", chat_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_sessions_restore_artifacts_and_support_inline_rename(self, tmp_path):
        sessions_url = json.dumps(_module_url("src/api/static/js/sessions.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const sessionList = makeElement("sessionList");
makeElement("chatScroll");
makeElement("appLayout");
const drawer = makeElement("reportDrawer", "aside");
drawer.hidden = false;
drawer.setAttribute("aria-hidden", "false");
makeElement("reportDrawerError");
makeElement("reportDrawerNav", "nav");
makeElement("reportDrawerContent");

const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { renderSessionList } = await import(__SESSIONS_URL__);
const now = Date.now() / 1000;
const sessions = [{
  session_id: "s1", title: "分析 600519 贵州茅台", updated_at: now - 90,
  message_count: 2,
}];
api.listSessions = async () => ({ sessions });
api.getMessages = async () => ({
  messages: [{ role: "assistant", content: "历史结论", id: "a1" }],
  artifacts: [{ artifact_id: "r1", session_id: "s1", message_id: "a1",
    symbol: "600519", payload: { symbol: "600519", name: "贵州茅台" } }],
});
api.renameSession = async (id, title) => ({ session_id: id, title, title_source: "manual" });
store.currentSessionId = "old";
store.reportDrawerOpen = true;
renderSessionList(sessions);
const primary = byClass(sessionList, "sess-main")[0];
if (!primary || primary.tagName !== "BUTTON" || !primary.textContent.includes("600519")
    || !primary.textContent.includes("分钟前")) {
  throw new Error("会话主区域、标的标签或相对时间错误");
}
await primary.click();
if (store.currentSessionId !== "s1" || store.reportDrawerOpen
    || store.sessionMessages.s1.length !== 1 || store.sessionArtifacts.s1.length !== 1
    || byClass(document.getElementById("chatScroll"), "report-summary-card").length !== 1) {
  throw new Error("切换会话未关闭抽屉并同时恢复消息与成果");
}

let menu = byClass(sessionList, "sess-menu-toggle")[0];
if (!menu || menu.tagName !== "BUTTON") throw new Error("省略号菜单必须使用 button");
await menu.click();
let actions = byClass(sessionList, "sess-menu-action");
if (actions.length !== 2 || actions.map((item) => item.textContent).join(",") !== "重命名,删除") {
  throw new Error("会话菜单只能包含重命名和删除");
}
await actions[0].click();
let input = byClass(sessionList, "sess-rename-input")[0];
input.value = "茅台估值跟踪";
await input.dispatch("keydown", { key: "Enter" });
if (store.sessionDetails.s1.title !== "茅台估值跟踪"
    || !sessionList.textContent.includes("茅台估值跟踪")) {
  throw new Error("Enter 未保存内联重命名");
}

menu = byClass(sessionList, "sess-menu-toggle")[0];
await menu.click();
actions = byClass(sessionList, "sess-menu-action");
await actions[0].click();
input = byClass(sessionList, "sess-rename-input")[0];
input.value = "不应保存";
await input.dispatch("keydown", { key: "Escape" });
if (!sessionList.textContent.includes("茅台估值跟踪")
    || sessionList.textContent.includes("不应保存")) {
  throw new Error("Escape 未取消重命名");
}

menu = byClass(sessionList, "sess-menu-toggle")[0];
await menu.click();
actions = byClass(sessionList, "sess-menu-action");
await actions[0].click();
input = byClass(sessionList, "sess-rename-input")[0];
input.value = "失焦不保存";
await input.blur();
if (sessionList.textContent.includes("失焦不保存")) throw new Error("失焦未取消重命名");

api.renameSession = async () => { throw new Error("重命名失败"); };
menu = byClass(sessionList, "sess-menu-toggle")[0];
await menu.click();
actions = byClass(sessionList, "sess-menu-action");
await actions[0].click();
input = byClass(sessionList, "sess-rename-input")[0];
input.value = "失败标题";
await input.dispatch("keydown", { key: "Enter" });
const renameError = byClass(sessionList, "sess-rename-error")[0];
if (!renameError?.textContent.includes("重命名失败")
    || input.value !== "茅台估值跟踪") {
  throw new Error("重命名失败未局部提示并恢复旧值");
}
""".replace("__SESSIONS_URL__", sessions_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_session_list_and_detail_reject_stale_responses(self, tmp_path):
        sessions_url = json.dumps(_module_url("src/api/static/js/sessions.js"))
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const sessionList = makeElement("sessionList");
makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
makeElement("appLayout");
const drawer = makeElement("reportDrawer", "aside");
drawer.hidden = true;
drawer.setAttribute("aria-hidden", "true");
makeElement("reportDrawerError");
makeElement("reportDrawerNav", "nav");
makeElement("reportDrawerContent");

const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage } = await import(__CHAT_URL__);
const { renderSessionList, refreshSessionList, selectSession } = await import(__SESSIONS_URL__);
const oldSession = { session_id: "s1", title: "旧标题", updated_at: 1 };
store.sessionDetails.s1 = oldSession;
renderSessionList([oldSession]);

let resolveList;
api.listSessions = () => new Promise((resolve) => { resolveList = resolve; });
const staleList = refreshSessionList();
api.renameSession = async () => ({ session_id: "s1", title: "本地新标题" });
let menu = byClass(sessionList, "sess-menu-toggle")[0];
await menu.click();
let rename = byClass(sessionList, "sess-menu-action")[0];
await rename.click();
let input = byClass(sessionList, "sess-rename-input")[0];
input.value = "本地新标题";
await input.dispatch("keydown", { key: "Enter" });
resolveList({ sessions: [oldSession] });
await staleList;
if (store.sessionDetails.s1.title !== "本地新标题"
    || !sessionList.textContent.includes("本地新标题")) {
  throw new Error("重命名后的旧列表响应覆盖了本地新标题");
}

let resolveDetail;
api.getMessages = () => new Promise((resolve) => { resolveDetail = resolve; });
api.chatStream = async (_message, _sessionId, handlers) => { handlers.done({}); };
api.listSessions = async () => ({ sessions: [store.sessionDetails.s1] });
store.currentSessionId = "other";
const staleDetail = selectSession("s1");
await Promise.resolve();
await sendMessage("详情加载期间的新消息");
resolveDetail({
  messages: [{ role: "assistant", content: "过期历史" }],
  artifacts: [{ artifact_id: "old-artifact", session_id: "s1",
    payload: { symbol: "000001", name: "过期成果" } }],
});
await staleDetail;
if (!store.sessionMessages.s1.some((message) => message.content === "详情加载期间的新消息")
    || store.sessionMessages.s1.some((message) => message.content === "过期历史")
    || (store.sessionArtifacts.s1 || []).some((item) => item.artifact_id === "old-artifact")) {
  throw new Error("新消息失效后，旧详情响应仍写入会话缓存");
}

let deleteHandlers;
let resolveDeleteStream;
api.chatStream = (_message, _sessionId, handlers) => {
  deleteHandlers = handlers;
  return new Promise((resolve) => { resolveDeleteStream = resolve; });
};
const deletedPending = sendMessage("删除前问题");
await Promise.resolve();
store.currentSessionId = "other";
renderSessionList([store.sessionDetails.s1]);
let resolveDeletedList;
let deleteListCalls = 0;
api.listSessions = () => {
  deleteListCalls += 1;
  if (deleteListCalls === 1) {
    return new Promise((resolve) => { resolveDeletedList = resolve; });
  }
  return Promise.resolve({ sessions: [] });
};
const listBeforeDelete = refreshSessionList();
window.confirm = () => true;
api.deleteSession = async () => ({});
menu = byClass(sessionList, "sess-menu-toggle")[0];
await menu.click();
const remove = byClass(sessionList, "sess-menu-action")[1];
await remove.click();
deleteHandlers.text({ content: "删除后迟到正文" });
deleteHandlers.artifact({ artifact: {
  artifact_id: "deleted-late", session_id: "s1", message_id: 200,
  payload: { symbol: "000001", name: "删除后迟到成果" },
}, persisted: true });
deleteHandlers.done({});
resolveDeleteStream();
await deletedPending;
resolveDeletedList({ sessions: [oldSession] });
await listBeforeDelete;
if (store.sessionDetails.s1 || !store.sessionTombstones.s1
    || store.sessionMessages.s1 || store.sessionArtifacts.s1 || store.sessionRuns.s1
    || sessionList.textContent.includes("旧标题")) {
  throw new Error("删除后的旧响应或 SSE 事件复活了 tombstone 会话");
}
""".replace("__SESSIONS_URL__", sessions_url).replace("__CHAT_URL__", chat_url)
        script = script.replace("__API_URL__", api_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_stream_remounts_after_session_switch_and_deduplicates_report_tool(self, tmp_path):
        sessions_url = json.dumps(_module_url("src/api/static/js/sessions.js"))
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const sessionList = makeElement("sessionList");
const chatScroll = makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
makeElement("appLayout");
const drawer = makeElement("reportDrawer", "aside");
drawer.hidden = true;
drawer.setAttribute("aria-hidden", "true");
makeElement("reportDrawerError");
makeElement("reportDrawerNav", "nav");
makeElement("reportDrawerContent");

const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage } = await import(__CHAT_URL__);
const { selectSession } = await import(__SESSIONS_URL__);
const chatView = makeElement("view-chat");
chatView.className = "view";
store.currentView = "settings";
store.currentSessionId = "s1";
await selectSession("s1");
if (store.currentView !== "chat" || !chatView.classList.contains("active")) {
  throw new Error("从配置页点击当前会话未恢复聊天视图");
}
store.sessionDetails = {
  s1: { session_id: "s1", title: "会话一", updated_at: 2 },
  s2: { session_id: "s2", title: "会话二", updated_at: 1 },
};
store.sessionMessages.s1 = [];
store.sessionMessages.s2 = [];
store.sessionArtifacts.s1 = [];
store.sessionArtifacts.s2 = [];
api.listSessions = async () => ({ sessions: Object.values(store.sessionDetails) });
let streamHandlers;
let finishStream;
api.chatStream = (_message, _sessionId, handlers) => {
  streamHandlers = handlers;
  return new Promise((resolve) => { finishStream = resolve; });
};
const pendingSend = sendMessage("分析两个标的");
await Promise.resolve();
streamHandlers.text({
  content: "阶段结论",
  tool_results: [
        { tool: "analyze_stock", symbol: "000001", status: "done",
          content: "000001 原始结果", message_id: 101 },
        { tool: "analyze_stock", symbol: "000001", status: "error",
          content: "000001 失败结果", message_id: 102 },
  ],
});
await selectSession("s2");
await selectSession("s1");
streamHandlers.text({ content: "切回后最终正文" });
streamHandlers.artifact({ artifact: {
  artifact_id: "artifact-1", session_id: "s1", symbol: "000001",
  message_id: 101,
  payload: { symbol: "000001", name: "平安银行", commentary: "成果结论" },
}, persisted: true });
const renderedHtml = descendants(chatScroll).map((node) => node.innerHTML).join("\n");
if (!renderedHtml.includes("切回后最终正文")
    || !chatScroll.textContent.includes("平安银行")) {
  throw new Error("切走再切回后，流式正文或成果仍写入脱离 DOM 的旧节点");
}
if (renderedHtml.includes("000001 原始结果")
    || renderedHtml.includes("000001 失败结果")) {
  throw new Error("实时会话泄露了工具结果气泡");
}
streamHandlers.done({});
finishStream();
await pendingSend;
let detailReloads = 0;
api.getMessages = async (id) => {
  if (id === "s1") {
    detailReloads += 1;
    return {
      messages: [
        { role: "user", content: "分析两个标的", message_id: 100 },
        { role: "tool", content: "[analyze_stock] success: 000001 原始结果",
          message_id: 101 },
        { role: "assistant", content: "阶段结论\n\n切回后最终正文", message_id: 103 },
      ],
      artifacts: [store.sessionArtifacts.s1[0]],
    };
  }
  return { messages: [], artifacts: [] };
};
await selectSession("s2");
await selectSession("s1");
if (detailReloads !== 1
    || byClass(chatScroll, "artifact-history-orphans").length !== 0
    || byClass(chatScroll, "report-summary-card").length !== 1) {
  throw new Error("run 完成后切回未强制恢复带 message_id 的历史，成果落入孤儿区");
}
""".replace("__SESSIONS_URL__", sessions_url).replace("__CHAT_URL__", chat_url)
        script = script.replace("__API_URL__", api_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_session_title_adopts_cold_stream_before_plan_once(self, tmp_path):
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage } = await import(__CHAT_URL__);
store.currentSessionId = null;
api.chatStream = async (_message, sessionId, handlers) => {
  if (sessionId !== null) throw new Error("冷启动请求应不带 session");
  handlers.session_title({ session_id: "cold-sid", title: "冷启动标题" });
  handlers.session_title({ session_id: "cold-sid", title: "精炼冷启动标题" });
  handlers.text({ content: "冷启动回答" });
  handlers.done({});
};
await sendMessage("冷启动问题");
const userMessages = (store.sessionMessages["cold-sid"] || [])
  .filter((message) => message.role === "user");
if (store.currentSessionId !== "cold-sid" || userMessages.length !== 1
    || userMessages[0].content !== "冷启动问题") {
  throw new Error("plan 前 session_title 未接管 sid，或用户消息被重复缓存");
}
""".replace("__CHAT_URL__", chat_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_cold_stream_failure_shows_actionable_error(self, tmp_path):
        """服务在返回 session id 前失败时，用户仍必须看到可重试错误。"""
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const chatScroll = makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage } = await import(__CHAT_URL__);
store.currentSessionId = null;
api.chatStream = async () => { throw new Error("服务未启动"); };
await sendMessage("你好");
const errors = byClass(chatScroll, "error-card");
if (errors.length !== 1 || !errors[0].textContent.includes("连接中断")) {
  throw new Error("冷启动连接失败时未展示可见错误");
}
""".replace("__CHAT_URL__", chat_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_text_delta_renders_before_stream_completion(self, tmp_path):
        """SSE 正文片段到达时必须立即展示，不能等切换会话后的历史恢复。"""
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const chatScroll = makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage } = await import(__CHAT_URL__);
store.currentSessionId = "s1";
let sawLive = false;
api.chatStream = async (_message, _sessionId, handlers) => {
  handlers.session_title({ session_id: "s1", title: "流式测试" });
  handlers.text_delta({ content: "实时正文片段" });
  const html = descendants(chatScroll).map((item) => item.innerHTML).join("\n");
  if (!html.includes("实时正文片段")) {
    throw new Error("正文片段未在 SSE 完成前渲染");
  }
  sawLive = true;
  handlers.text({ content: "实时正文片段已完成" });
  handlers.done({});
};
await sendMessage("流式回答");
if (!sawLive) throw new Error("流式正文处理器未在结束前完成渲染");
""".replace("__CHAT_URL__", chat_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_assistant_thinking_precedes_body_and_can_be_collapsed(self, tmp_path):
        """历史思考在正文前，默认收起且保留入口。"""
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const chatScroll = makeElement("chatScroll");
const { store } = await import(__STATE_URL__);
const { renderMessageHistory } = await import(__CHAT_URL__);
store.currentSessionId = "thinking-history";
renderMessageHistory([{
  role: "assistant", content: "这是独立的正文。", thinking: "这是可展开的思考。",
}], []);
const message = byClass(chatScroll, "assistant-message")[0];
if (!message || !message.children[1].classList.contains("message-thinking")
    || message.children[1].open || !message.children[2].classList.contains("md")
    || !message.children[1].textContent.includes("思考过程")) {
  throw new Error("思考区没有在正文前默认展开，或缺少已思考入口");
}
message.children[1].open = false;
if (message.children[1].open || !message.children[1].textContent.includes("思考过程")
    || !message.children[2].innerHTML.includes("这是独立的正文。")) {
  throw new Error("收起思考后未保留入口，或错误隐藏了正文");
}
""".replace("__CHAT_URL__", chat_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_thinking_stream_stays_visible_after_body_and_hides_internal_cards(self, tmp_path):
        """思考流完成正文后仍可查看，且对象内容不应渲染为 object。"""
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const chatScroll = makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage } = await import(__CHAT_URL__);
store.currentSessionId = "s1";
api.chatStream = async (_message, _sessionId, handlers) => {
  handlers.session_title({ session_id: "s1", title: "思考流测试" });
  handlers.session({ session_id: "s1", steps: ["内部步骤"] });
  handlers.thinking({ content: { opaque: true } });
  handlers.thinking({ content: "正在核对数据" });
  // 用户手动收起思考区（stub 无原生 toggle，手动派发）
  const thinking = byClass(chatScroll, "message-thinking")[0];
  thinking.children[0].click();
  thinking.open = false;
  handlers.tool_result({ tool: "analyze_stock", content: "内部工具结果" });
  handlers.text({ content: "最终正文" });
  handlers.done({});
};
await sendMessage("测试思考流");
// stub 的 innerHTML 与 textContent 是互斥通道：md 正文走 innerHTML，思考明文走 textContent
const visibleHtml = descendants(chatScroll).map((item) => item.innerHTML).join("\n");
const visibleText = chatScroll.textContent;
const collapsed = byClass(chatScroll, "message-thinking")[0];
if (!visibleHtml.includes("最终正文")
    || !visibleText.includes("正在核对数据")
    || visibleText.includes("[object Object]")
    || visibleText.includes("内部工具结果")
    || visibleText.includes("执行计划")
    || visibleText.includes("思考中...")
    || collapsed.open) {
  throw new Error("思考与正文未正确分离、持久展示、折叠状态丢失，或泄露内部气泡");
}
""".replace("__CHAT_URL__", chat_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    @pytest.mark.parametrize("ending", ["eof", "error"])
    def test_partial_reply_terminal_state_and_failed_history(self, tmp_path, ending):
        """断流或错误保留正文，迟到片段不激活终态，历史未完成轮次可恢复。"""
        script = _DOM_STUB + r'''
const chatScroll = makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage, renderMessageHistory } = await import(__CHAT_URL__);
store.currentSessionId = "s1";
api.chatStream = async (_message, _sessionId, handlers) => {
  handlers.session({ session_id: "s1", run_id: "r1", user_message_id: 1 });
  handlers.thinking({ content: "核对资料" });
  handlers.text_delta({ content: "部分回答" });
  if (__ENDING__ === "error") {
    handlers.error({ message: "本轮失败" });
    handlers.text_delta({ content: "迟到正文" });
    handlers.thinking({ content: "迟到思考" });
    handlers.done();
  }
};
await sendMessage("研究问题");
const html = descendants(chatScroll).map(item => item.innerHTML).join("\n");
if (!html.includes("部分回答") || html.includes("迟到正文")
    || chatScroll.textContent.includes("迟到思考")
    || byClass(chatScroll, "message-run-status").length
    || !byClass(chatScroll, "btn-retry").length) throw new Error("终态或断流处理错误");
store.sessionRuns.s1 = [];
renderMessageHistory([{ role: "user", content: "研究问题", message_id: 1 }], [], [{
  run_id: "r1", user_message_id: 1, assistant_message_id: null, status: "running",
  content: "部分回答", thinking: "核对资料", error: ""
}]);
if (!chatScroll.textContent.includes("上次回复未确认完成")
    || !chatScroll.textContent.includes("核对资料")
    || byClass(chatScroll, "message-run-status").length) throw new Error("历史误判仍在执行");
'''
        for token, value in {
            "__API_URL__": json.dumps(_module_url("src/api/static/js/api.js")),
            "__STATE_URL__": json.dumps(_module_url("src/api/static/js/state.js")),
            "__CHAT_URL__": json.dumps(_module_url("src/api/static/js/chat.js")),
            "__ENDING__": json.dumps(ending),
        }.items():
            script = script.replace(token, value)
        _run_node(tmp_path, script)

    def test_saved_reply_during_title_refinement_does_not_duplicate_live_bubble(self, tmp_path):
        """已入库助手与仍在等待标题的实时轮次，只显示一份正文。"""
        script = _DOM_STUB + r'''
const chatScroll = makeElement("chatScroll");
makeElement("chatInput", "textarea"); makeElement("sendBtn", "button");
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage, renderMessageHistory } = await import(__CHAT_URL__);
store.currentSessionId = "s1";
let handlers, release;
api.chatStream = async (_message, _sid, h) => {
  handlers = h;
  h.session({ session_id: "s1", run_id: "r1", user_message_id: 1 });
  h.text({ content: "唯一回答" });
  await new Promise(resolve => { release = resolve; });
};
const pending = sendMessage("问题");
await Promise.resolve();
renderMessageHistory([
  { role: "user", content: "问题", message_id: 1 },
  { role: "assistant", content: "唯一回答", message_id: 2 }
], [], [{ run_id: "r1", user_message_id: 1, assistant_message_id: 2,
  status: "completed", content: "唯一回答", thinking: "" }]);
const html = descendants(chatScroll).map(n => n.innerHTML).join("\n");
if ((html.match(/唯一回答/g) || []).length !== 1) throw new Error("标题收尾窗口正文重复");
handlers.done(); release(); await pending;
'''
        for token, value in {
            "__API_URL__": json.dumps(_module_url("src/api/static/js/api.js")),
            "__STATE_URL__": json.dumps(_module_url("src/api/static/js/state.js")),
            "__CHAT_URL__": json.dumps(_module_url("src/api/static/js/chat.js")),
        }.items():
            script = script.replace(token, value)
        _run_node(tmp_path, script)

    def test_no_thinking_placeholder_after_final_body(self, tmp_path):
        """没有真实思考时，完成后不保留占位且不污染历史。"""
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const chatScroll = makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { sendMessage } = await import(__CHAT_URL__);
store.currentSessionId = "s1";
api.chatStream = async (_message, _sessionId, handlers) => {
  handlers.session_title({ session_id: "s1", title: "思考占位测试" });
  handlers.thinking({ content: { opaque: true } });
  handlers.text({ content: "最终正文" });
  handlers.done({});
};
await sendMessage("测试无明文思考");
const thinking = byClass(chatScroll, "message-thinking")[0];
const visibleHtml = descendants(chatScroll).map((item) => item.innerHTML).join("\n");
if (thinking || !visibleHtml.includes("最终正文")
    || byClass(chatScroll, "message-run-status").length
    || store.sessionMessages.s1.some(m => m.thinking === "思考中...")) {
  throw new Error("完成后仍有空思考占位或进行中状态，或丢失正文");
}
""".replace("__CHAT_URL__", chat_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_draft_session_reuses_input_and_adopts_persisted_session(self, tmp_path):
        """草稿会话不落库，首条 SSE 事件原子接管全部本地缓存。"""
        sessions_url = json.dumps(_module_url("src/api/static/js/sessions.js"))
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const chatScroll = makeElement("chatScroll");
const chatInput = makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
makeElement("newSessionBtn", "button");
makeElement("collapseBtn", "button");
makeElement("sessionList");
makeElement("appLayout");
const drawer = makeElement("reportDrawer", "aside");
drawer.hidden = true;
drawer.setAttribute("aria-hidden", "true");
makeElement("reportDrawerError");
makeElement("reportDrawerNav", "nav");
makeElement("reportDrawerContent");

const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { initSessions, initSessionStartup } = await import(__SESSIONS_URL__);
const { sendMessage } = await import(__CHAT_URL__);
let createCalls = 0;
api.createSession = async () => { createCalls += 1; return { session_id: "unexpected" }; };
api.listSessions = async () => ({ sessions: [] });
initSessions();
await initSessionStartup();
const draftId = store.currentSessionId;
if (!draftId?.startsWith("draft-") || createCalls !== 0 || store.sessionDetails[draftId]) {
  throw new Error("启动空会话不应持久化，且必须使用 draft- ID");
}
chatInput.value = "未发送内容";
await document.getElementById("newSessionBtn").click();
if (store.currentSessionId !== draftId || chatInput.value !== "" || createCalls !== 0) {
  throw new Error("重复新建应复用草稿并清空输入，不得请求创建会话");
}

store.sessionMessages[draftId] = [];
store.sessionArtifacts[draftId] = [{ artifact_id: "old-artifact", session_id: draftId }];
store.sessionRunEpochs[draftId] = 3;
store.sessionDetailGenerations[draftId] = 4;
store.sessionDetailStale[draftId] = true;
let handlers;
let resolveStream;
api.chatStream = (_message, sessionId, streamHandlers) => {
  if (sessionId !== draftId) throw new Error("首条消息必须携带草稿 ID");
  handlers = streamHandlers;
  handlers.session({ session_id: "server-1", steps: [] });
  handlers.session_title({ session_id: "server-1", title: "真实会话" });
  return new Promise((resolve) => { resolveStream = resolve; });
};
const pending = sendMessage("首条问题");
await Promise.resolve();
const requiredCaches = [
  "sessionMessages", "sessionArtifacts", "sessionRuns", "sessionRunEpochs",
  "sessionDetailGenerations", "sessionDetailStale",
];
for (const name of requiredCaches) {
  if (Object.hasOwn(store[name], draftId) || !Object.hasOwn(store[name], "server-1")) {
    throw new Error(`${name} 未从草稿原子迁移到真实会话`);
  }
}
if (store.currentSessionId !== "server-1" || store.sessionDetails[draftId]
    || !store.sessionDetails["server-1"]
    || store.sessionRuns["server-1"][0].sessionId !== "server-1"
    || store.sessionArtifacts["server-1"][0].session_id !== "server-1") {
  throw new Error("草稿接管后当前会话、详情、run 或成果仍指向草稿");
}
handlers.done({});
resolveStream();
await pending;
""".replace("__SESSIONS_URL__", sessions_url).replace("__CHAT_URL__", chat_url)
        script = script.replace("__API_URL__", api_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_cancelled_draft_stream_does_not_adopt_late_persisted_session(self, tmp_path):
        """草稿流被新建操作取消后，迟到 SSE 不得接管或复活缓存。"""
        sessions_url = json.dumps(_module_url("src/api/static/js/sessions.js"))
        chat_url = json.dumps(_module_url("src/api/static/js/chat.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
makeElement("chatScroll");
makeElement("chatInput", "textarea");
makeElement("sendBtn", "button");
makeElement("newSessionBtn", "button");
makeElement("collapseBtn", "button");
makeElement("sessionList");
makeElement("appLayout");
const drawer = makeElement("reportDrawer", "aside");
drawer.hidden = true;
drawer.setAttribute("aria-hidden", "true");
makeElement("reportDrawerError");
makeElement("reportDrawerNav", "nav");
makeElement("reportDrawerContent");

const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { initSessions } = await import(__SESSIONS_URL__);
const { sendMessage } = await import(__CHAT_URL__);
const draftId = "draft-cancelled";
store.currentSessionId = draftId;
store.sessionMessages[draftId] = [];
store.sessionArtifacts[draftId] = [];
let handlers;
let resolveStream;
api.chatStream = (_message, sessionId, streamHandlers) => {
  if (sessionId !== draftId) throw new Error("取消前的请求必须使用草稿 ID");
  handlers = streamHandlers;
  return new Promise((resolve) => { resolveStream = resolve; });
};
initSessions();
const pending = sendMessage("会被取消的问题");
await Promise.resolve();
await document.getElementById("newSessionBtn").click();
handlers.session_title({ session_id: "server-late", title: "迟到标题" });
handlers.session({ session_id: "server-late", steps: [] });
handlers.artifact({ artifact: {
  artifact_id: "late-artifact", session_id: "server-late",
  payload: { symbol: "000001", name: "迟到成果" },
}, persisted: true });
if (store.currentSessionId !== draftId || store.sessionDetails["server-late"]
    || store.sessionMessages["server-late"] || store.sessionArtifacts["server-late"]
    || store.sessionRuns["server-late"] || (store.sessionRuns[draftId] || []).length !== 0) {
  throw new Error(`取消后的迟到 SSE 仍接管或复活了草稿会话: current=${store.currentSessionId}, `
    + `detail=${Boolean(store.sessionDetails["server-late"])}, `
    + `messages=${Boolean(store.sessionMessages["server-late"])}, `
    + `artifacts=${Boolean(store.sessionArtifacts["server-late"])}, `
    + `lateRuns=${Boolean(store.sessionRuns["server-late"])}, `
    + `draftRunCount=${(store.sessionRuns[draftId] || []).length}`);
}
handlers.done({});
resolveStream();
await pending;
""".replace("__SESSIONS_URL__", sessions_url).replace("__CHAT_URL__", chat_url)
        script = script.replace("__API_URL__", api_url).replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_settings_renders_configuration_and_handles_secrets_and_save(self, tmp_path):
        """设置页应维护本地草稿，编辑只更新提示条计数，保存时才提交变更。"""
        settings_url = json.dumps(_module_url("src/api/static/js/settings.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const settingsContent = makeElement("settingsContent");
const settingsView = makeElement("view-settings");
settingsView.className = "view active";
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { initSettings, renderSettings } = await import(__SETTINGS_URL__);
const payload = {
  config: {
    llm: { enabled: true, provider: "openai", model: "gpt-4o",
      api_key: { configured: true, masked: "sk-ab*****wxyz" }, base_url: "",
      temperature: 0.3, max_tokens: 2000, retry_times: 2, timeout_seconds: 60 },
    data: { disclaimer_accepted: false,
      cache_ttl: { daily: 86400, quarterly: 604800, news: 21600 } },
    maintenance: { report_cleanup_enabled: true, sweep_interval_minutes: 360 },
    api: { host: "127.0.0.1", port: 25618 },
    push: { enabled: true, max_symbols_per_subscription: 20,
      email: { smtp_host: "smtp.qq.com", smtp_port: 465, smtp_user: "user",
        smtp_password: { configured: true, masked: "smtp*****xyz" }, to_addr: "to@example.com" },
      wecom: { corp_id: "corp", agent_id: "agent",
        secret: { configured: true, masked: "weco*****cret" }, to_user: "@all" } },
    signal: { thresholds: { attack: 7, watch: 4 }, actions: {
      attack: { action: "可考虑建仓/加仓", position: "60%-80%" },
      watch: { action: "持有观察，等待明确方向", position: "30%-50%" },
      defend: { action: "减仓或回避", position: "0%-20%" },
    } },
  },
  paths: { state_dir: "D:/project/.stock_robot", config_file: "D:/project/.stock_robot/config.yaml" },
};
let credentialCalls = 0;
let putBody = null;
let putResult = { persisted: true, applied: true, restart_required: false };
api.getConfig = async () => payload;
api.getCredential = async (key) => {
  credentialCalls += 1;
  if (key !== "llm.api_key") throw new Error("读取了错误密钥");
  return { value: "sk-actual-secret-wxyz" };
};
api.updateConfig = async (config) => {
  putBody = config;
  return { ...payload, ...putResult };
};
store.currentView = "settings";
initSettings();
renderSettings(payload);
const moduleButtons = byClass(settingsContent, "settings-module-button");
if (moduleButtons.length !== 4) throw new Error("配置必须分为四个独立模块");
if (!document.getElementById("settingsSaveBtn").innerHTML.includes("<svg")) {
  throw new Error("保存按钮必须保留软盘图标");
}
const modelTabs = byClass(settingsContent, "settings-tab-button");
if (modelTabs.length < 2) throw new Error("模型连接与生成参数必须按页签切换");
await modelTabs[1].click();
if (!byClass(settingsContent, "settings-tab-panel")[0].hidden) {
  throw new Error("页签切换必须隐藏其他分组");
}
await modelTabs[0].click();
await moduleButtons[1].click();
if (!byClass(settingsContent, "settings-module")[0].hidden) throw new Error("切换后必须隐藏其他模块");
await moduleButtons[0].click();
for (const heading of ["模型连接", "数据与缓存", "服务设置", "推送设置", "信号策略"]) {
  if (!settingsContent.textContent.includes(heading)) throw new Error(`缺少分区: ${heading}`);
}
const retentionToggle = document.getElementById("settings-maintenance-report_cleanup_enabled");
if (!retentionToggle || retentionToggle.checked !== true) {
  throw new Error("报告清理开关未按配置渲染");
}
if (document.getElementById("settings-maintenance-report_retention_days")) {
  throw new Error("保留期固定 7 天，不应提供天数输入框");
}
if (!settingsContent.textContent.includes("D:/project/.stock_robot")) {
  throw new Error("未显示只读路径");
}
if (!document.getElementById("settingsDirtyBar").hidden) {
  throw new Error("未编辑时不应显示全局未保存提示");
}
const apiKey = document.getElementById("settings-llm-api_key");
if (byClass(settingsContent, "settings-secret-value").length
    || apiKey.value || apiKey.placeholder !== "************"
    || apiKey.type !== "password") {
  throw new Error("密钥默认应显示星号提示，且不保留额外展示列");
}
if (document.getElementById("settings-llm-api_key-status")) {
  throw new Error("密钥输入框不应重复显示配置状态");
}
const toggle = byClass(settingsContent, "settings-secret-toggle")[0];
if (toggle.getAttribute("aria-label") !== "显示完整密钥") {
  throw new Error("密钥默认未使用显示按钮语义");
}
await toggle.click();
if (credentialCalls !== 1 || apiKey.value !== "sk-actual-secret-wxyz" || apiKey.type !== "text"
    || toggle.getAttribute("aria-label") !== "隐藏完整密钥") {
  throw new Error("睁眼未按需读取或展示完整密钥");
}
await toggle.click();
if (credentialCalls !== 1 || apiKey.value || apiKey.placeholder !== "************"
    || apiKey.type !== "password"
    || toggle.getAttribute("aria-label") !== "显示完整密钥") {
  throw new Error("闭眼未擦除完整密钥并恢复掩码");
}
const model = document.getElementById("settings-llm-model");
model.value = "gpt-5";
await model.dispatch("input");
if (putBody !== null || document.getElementById("settingsDirtyBar").hidden
    || !settingsContent.textContent.includes("有 1 项配置尚未保存")) {
  throw new Error("编辑配置不应立即保存，且必须显示全局未保存提示");
}
apiKey.value = "sk-new-secret-wxyz";
await apiKey.dispatch("input");
if (putBody !== null || document.getElementById("settingsDirtyBar").hidden
    || !settingsContent.textContent.includes("有 2 项配置尚未保存")) {
  throw new Error("多字段编辑未显示 N=2 计数，或编辑时不应触发保存");
}
await document.getElementById("settingsSaveBtn").click();
if (putBody?.llm?.model !== "gpt-5" || putBody?.llm?.api_key !== "sk-new-secret-wxyz") {
  throw new Error("保存未提交草稿，或密钥未在保存时才进入 PUT body");
}
if (!document.getElementById("settingsDirtyBar").hidden
    || !settingsContent.textContent.includes("配置已保存并应用")) {
  throw new Error("热更新成功未隐藏提示条或未显示已保存并应用");
}
const host = document.getElementById("settings-api-host");
const port = document.getElementById("settings-api-port");
host.value = "0.0.0.0";
await host.dispatch("input");
port.value = "8080";
await port.dispatch("input");
if (document.getElementById("settingsDirtyBar").hidden
    || !settingsContent.textContent.includes("有 2 项配置尚未保存")) {
  throw new Error("监听地址与端口编辑未显示 N=2 未保存计数");
}
putResult = { persisted: true, applied: false, restart_required: true };
await document.getElementById("settingsSaveBtn").click();
if (putBody?.api?.host !== "0.0.0.0" || putBody?.api?.port !== 8080) {
  throw new Error("保存未提交监听地址与端口");
}
if (!settingsContent.textContent.includes("配置已保存；监听地址或端口在重启 stock-robot run 后生效")) {
  throw new Error("缺少服务配置重启提示");
}
const model2 = document.getElementById("settings-llm-model");
model2.value = "gpt-6";
await model2.dispatch("input");
putResult = {
  persisted: true, applied: false, restart_required: false,
  reload_error: "运行时未连接，配置将在下次启动时生效",
};
await document.getElementById("settingsSaveBtn").click();
if (model2.value !== "gpt-6" || document.getElementById("settingsDirtyBar").hidden
    || !settingsContent.textContent.includes("有 1 项配置尚未保存")
    || !settingsContent.textContent.includes("运行时未连接，配置将在下次启动时生效")
    || document.getElementById("settingsSaveBtn").textContent !== "保存并应用") {
  throw new Error("运行时应用失败应保留输入与提示条，并显示 reload_error");
}
putResult = {
  persisted: true, applied: false, restart_required: true,
  reload_error: "LLM 后端初始化失败",
};
await document.getElementById("settingsSaveBtn").click();
if (model2.value !== "gpt-6" || document.getElementById("settingsDirtyBar").hidden
    || !settingsContent.textContent.includes("有 1 项配置尚未保存")
    || !settingsContent.textContent.includes("监听地址或端口已保存，重启后生效")
    || !settingsContent.textContent.includes("LLM 后端初始化失败")) {
  throw new Error("混合更新失败应保留草稿，并同时提示重启与 reload_error");
}
api.updateConfig = async () => { const error = new Error("llm.model: 不允许"); error.status = 422; throw error; };
await document.getElementById("settingsSaveBtn").click();
if (model2.value !== "gpt-6" || document.getElementById("settingsDirtyBar").hidden
    || !settingsContent.textContent.includes("llm.model: 不允许")) {
  throw new Error("保存失败覆盖了编辑值，或未显示校验错误，或未保留未保存提示");
}
""".replace("__SETTINGS_URL__", settings_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_settings_file_preview_keeps_draft_and_saves_with_revision(self, tmp_path):
        """完整文件预览不写盘，校验失败保留编辑文本，最终带版本保存。"""
        script = _DOM_STUB + r"""
document.body = makeElement("body");
Element.prototype.showModal = function () { this.open = true; };
Element.prototype.close = function () { this.open = false; for (const handler of this.listeners.close || []) handler({}); };
const settingsContent = makeElement("settingsContent");
makeElement("view-settings").className = "view active";
const { api } = await import(__API_URL__);
const { store, bus } = await import(__STATE_URL__);
const { initSettings, renderSettings } = await import(__SETTINGS_URL__);
store.currentView = "settings";
let written = null, previews = [], rejectPreview = false;
let unloadHandler;
const originalWindowListener = window.addEventListener;
window.addEventListener = (type, handler) => { if (type === "beforeunload") unloadHandler = handler; else originalWindowListener(type, handler); };
const config = { llm: { model: "original" }, radar: { collector: { enabled: false, hour: 18, minute: 30 } } };
const paths = { state_dir: "local", config_file: "local/config.yaml" };
api.getConfigFile = async () => {
  if (!document.getElementById("settings-llm-model").disabled) throw new Error("读取文件期间必须冻结表单，避免迟到草稿覆盖");
  return { source: "custom: keep\n", revision: "r1" };
};
api.previewConfigFile = async (source, update) => {
  previews.push({ source, update });
  if (rejectPreview) throw new Error("YAML 第 2 行无效");
  return { source, config: { ...config, llm: { model: "from-file" } } };
};
api.updateConfigFile = async (source, revision, update) => {
  if (!document.getElementById("settings-llm-model").disabled
      || !document.getElementById("settingsEditFileBtn").disabled
      || !byClass(settingsContent, "settings-module-button")[0].disabled) throw new Error("保存期间必须冻结编辑和导航");
  written = { source, revision, update };
  return { persisted: true, applied: true, revision: "r2" };
};
api.getConfig = async () => ({ config, paths, revision: "r2" });
initSettings(); renderSettings({ config, paths, revision: "r1" });
const model = document.getElementById("settings-llm-model");
model.value = "form-draft"; await model.dispatch("input");
await byClass(settingsContent, "settings-module-button")[1].click();
await byClass(settingsContent, "settings-module-button")[0].click();
if (model.value !== "form-draft") throw new Error("模块切换丢失草稿");
await document.getElementById("settingsEditFileBtn").click();
if (previews[0].update.llm.model !== "form-draft" || written) throw new Error("打开文件应预览合并而不保存");
const input = document.getElementById("settingsFileSource");
input.value = "custom: changed\n";
model.value = "original"; await model.dispatch("input");
let unloadPrevented = false;
unloadHandler({ preventDefault() { unloadPrevented = true; } });
if (!unloadPrevented) throw new Error("编辑器未应用文本也必须提示离开");
window.confirm = () => false;
const leave = new Event("before-view-change", { cancelable: true });
Object.defineProperty(leave, "detail", { value: { view: "logs" } });
bus.dispatchEvent(leave);
if (!leave.defaultPrevented) throw new Error("仅编辑器有修改时导航也必须确认");
const dialog = byClass(document.body, "settings-file-dialog")[0];
const apply = byClass(dialog, "settings-save")[0];
rejectPreview = true;
await apply.onclick();
if (input.value !== "custom: changed\n" || !dialog.open || written) throw new Error("失败必须保留编辑器文本");
rejectPreview = false; await apply.onclick();
if (document.getElementById("settings-llm-model").value !== "from-file" || written) throw new Error("应用文件只更新表单草稿");
let credentialReads = 0;
api.getCredential = async () => { credentialReads += 1; return { value: "saved-secret" }; };
const secretInput = document.getElementById("settings-llm-api_key");
const secretToggle = byClass(settingsContent, "settings-secret-toggle")[0];
await secretToggle.click();
if (credentialReads) throw new Error("文件草稿不能揭示已保存的旧密钥");
secretInput.value = "new-draft-secret"; await secretInput.dispatch("input");
await secretToggle.click(); await secretToggle.click();
await byClass(settingsContent, "settings-module-button")[1].click();
await byClass(settingsContent, "settings-module-button")[0].click();
if (credentialReads || secretInput.value !== "new-draft-secret" || secretInput.type !== "password") throw new Error("揭示、隐藏和模块切换必须保留新密钥草稿");
const collector = document.getElementById("settings-radar-collector-enabled");
collector.checked = true; await collector.dispatch("change");
await document.getElementById("settingsSaveBtn").click();
if (written.source !== "custom: changed\n" || written.revision !== "r1" || !written.update.radar.collector.enabled) throw new Error("保存必须携带文件、版本和后续表单草稿");
if (written.update.llm.api_key !== "new-draft-secret") throw new Error("保存不能将新密钥替换为旧密钥");
"""
        for marker, name in [("__SETTINGS_URL__", "settings"), ("__API_URL__", "api"), ("__STATE_URL__", "state")]:
            script = script.replace(marker, json.dumps(_module_url(f"src/api/static/js/{name}.js")))
        _run_node(tmp_path, script)

    def test_settings_loads_only_on_entry_and_offers_retry_after_failure(self, tmp_path):
        """配置请求应延迟至进入视图，并在失败后保留明确的重试入口。"""
        settings_url = json.dumps(_module_url("src/api/static/js/settings.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const settingsContent = makeElement("settingsContent");
const { api } = await import(__API_URL__);
const { bus } = await import(__STATE_URL__);
const { initSettings } = await import(__SETTINGS_URL__);
let configCalls = 0;
api.getConfig = async () => { configCalls += 1; throw new Error("服务未启动"); };
initSettings();
if (configCalls !== 0) throw new Error("初始化时不应提前加载配置");
const enter = new Event("view-change");
Object.defineProperty(enter, "detail", { value: { view: "settings" } });
bus.dispatchEvent(enter);
await new Promise((resolve) => setTimeout(resolve, 0));
if (configCalls !== 1 || !settingsContent.textContent.includes("无法加载配置，请检查服务连接后重试")) {
  throw new Error("进入设置页后未显示加载失败提示");
}
await byClass(settingsContent, "btn-retry")[0].click();
if (configCalls !== 2) throw new Error("加载失败后的重试按钮未重新请求配置");
""".replace("__SETTINGS_URL__", settings_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_settings_ignores_stale_secrets_and_labels_secret_inputs(self, tmp_path):
        """密钥请求只能作用于当前设置页，且连续睁眼应复用同一请求。"""
        settings_url = json.dumps(_module_url("src/api/static/js/settings.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
const settingsContent = makeElement("settingsContent");
const settingsView = makeElement("view-settings");
settingsView.className = "view active";
const { api } = await import(__API_URL__);
const { bus, store } = await import(__STATE_URL__);
const { initSettings, renderSettings } = await import(__SETTINGS_URL__);
const payload = {
  config: {
    llm: { api_key: { configured: true, masked: "mask-llm" } },
    push: {
      email: { smtp_password: { configured: true, masked: "mask-smtp" } },
      wecom: { secret: { configured: true, masked: "mask-wecom" } },
    },
  },
  paths: { state_dir: "D:/project/.stock_robot", config_file: "D:/project/.stock_robot/config.yaml" },
};
store.currentView = "settings";
initSettings();
renderSettings(payload);
for (const path of ["llm.api_key", "push.email.smtp_password"]) {
  const input = document.getElementById(`settings-${path.replaceAll(".", "-")}`);
  const labelId = `settings-${path.replaceAll(".", "-")}-label`;
  if (input.getAttribute("aria-labelledby") !== labelId || !document.getElementById(labelId)) {
    throw new Error(`密钥输入框缺少可访问名称: ${path}`);
  }
}
let calls = 0;
const resolvers = [];
api.getCredential = () => {
  calls += 1;
  return new Promise((resolve) => resolvers.push(resolve));
};
let toggle = byClass(settingsContent, "settings-secret-toggle")[0];
const first = toggle.click();
const second = toggle.click();
if (calls !== 1) throw new Error("连续睁眼不应重复读取完整密钥");
resolvers.shift()({ value: "first-complete-secret" });
await Promise.all([first, second]);
if (document.getElementById("settings-llm-api_key").value === "first-complete-secret") {
  throw new Error("第二次点击闭眼后迟到响应不应显示完整密钥");
}

renderSettings(payload);
store.currentView = "settings";
settingsView.classList.add("active");
toggle = byClass(settingsContent, "settings-secret-toggle")[0];
const afterEdit = toggle.click();
const replacement = document.getElementById("settings-llm-api_key");
replacement.value = "new-secret";
await replacement.dispatch("input");
resolvers.shift()({ value: "late-after-edit" });
await afterEdit;
if (replacement.value === "late-after-edit") {
  throw new Error("编辑新密钥后迟到响应泄露了完整值");
}

renderSettings(payload);
store.currentView = "settings";
settingsView.classList.add("active");
toggle = byClass(settingsContent, "settings-secret-toggle")[0];
const afterLeave = toggle.click();
const leave = new Event("view-change");
Object.defineProperty(leave, "detail", { value: { view: "chat" } });
store.currentView = "chat";
settingsView.classList.remove("active");
bus.dispatchEvent(leave);
resolvers.shift()({ value: "late-after-leave" });
await afterLeave;
if (document.getElementById("settings-llm-api_key").value === "late-after-leave") {
  throw new Error("离开设置页后迟到响应泄露了完整值");
}
""".replace("__SETTINGS_URL__", settings_url).replace("__API_URL__", api_url)
        script = script.replace("__STATE_URL__", state_url)
        _run_node(tmp_path, script)

    def test_subscription_symbol_selection_avoids_ambiguous_code_guess(self, tmp_path):
        """同一代码的股票与指数候选须同时保留，未收录字母代码无候选时不能臆造。"""
        subscription_url = json.dumps(_module_url("src/api/static/js/subscriptions.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        script = r"""
const { exactMatches, isCodeToken, suggestedName } = await import(__SUBSCRIPTIONS_URL__);
const { api } = await import(__API_URL__);
const matches = exactMatches([
  { symbol: "000001", kind: "index" },
  { symbol: "000001", kind: "stock" },
  { symbol: "000300", kind: "index" },
], "000001");
if (matches.length !== 2 || matches[0].kind !== "index" || matches[1].kind !== "stock") {
  throw new Error("歧义代码的候选被悄悄选定");
}
if (exactMatches([], "UNKNOWN").length !== 0 || !isCodeToken("HSI")) {
  throw new Error("未收录字母代码不能凭输入直接成为候选");
}
if (suggestedName([{ symbol: "600519", display_name: "贵州茅台" }]) !== "贵州茅台每日研报") {
  throw new Error("默认名称未使用标的名称");
}
let requested = "";
globalThis.fetch = async (url) => {
  requested = url;
  return { ok: true, json: async () => ({ candidates: [], stocks_available: false }) };
};
await api.searchPushSymbols("贵州茅台", 8);
const parsed = new URL(requested, "http://localhost");
if (parsed.pathname !== "/api/v1/push/symbols" ||
    parsed.searchParams.get("q") !== "贵州茅台" ||
    parsed.searchParams.get("limit") !== "8") {
  throw new Error("订阅搜索请求未按 API 契约编码");
}
""".replace("__SUBSCRIPTIONS_URL__", subscription_url).replace("__API_URL__", api_url)
        _run_node(tmp_path, script)

    def test_collector_auto_switch_is_independent_and_stale_responses_ignored(self, tmp_path):
        """自动计划不调用系统启动接口，离开视图后的响应不得更新旧卡片。"""
        module_url = json.dumps(_module_url("src/api/static/js/collector-settings.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + r"""
Object.defineProperty(Element.prototype, "isConnected", { get() { return Boolean(this.parentNode); } });
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { mountCollectorSettings } = await import(__COLLECTOR_URL__);
store.currentView="settings";
let settings={enabled:false,hour:18,minute:30,revision:0};
const data=()=>({settings:{...settings},service_online:true,items:[{universe_id:"pool"}],runtime:{},runs:[]});
api.radarCollectorStatus=async()=>data();
api.updateRadarCollectorConfig=()=>{throw new Error("采集计划应通过全局配置草稿保存");};
api.updateRadarCollectorStartup=()=>{throw new Error("业务开关不得调用系统启动");};
let scheduled=[];
window.setTimeout=fn=>{scheduled.push(fn);return scheduled.length;};
window.clearTimeout=()=>{};
const container=makeElement("settingsContent");
const controller=mountCollectorSettings(container);
await new Promise(resolve=>setImmediate(resolve));
const panel=byClass(container,"collector-panel")[0];
if(!panel.textContent.includes("已关闭") || !panel.textContent.includes("可手动采集") || !panel.textContent.includes("下次计划：—")) throw new Error("关闭态未清晰显示");
if(byClass(panel,"collector-switch").length) throw new Error("状态卡片不应提供立即保存的业务开关");
controller.pause();
let resolveLate;
api.radarCollectorStatus=()=>new Promise(resolve=>{resolveLate=resolve;});
controller.start();
const before=panel.textContent;
controller.pause();
resolveLate({...data(),runtime:{last_error:"迟到错误"}});
await new Promise(resolve=>setImmediate(resolve));
if(panel.textContent!==before) throw new Error("离开页面后迟到响应修改了卡片");
controller.dispose();
""".replace("__COLLECTOR_URL__",module_url).replace("__API_URL__",api_url).replace("__STATE_URL__",state_url)
        _run_node(tmp_path, script)


    def test_subscription_run_notice_tracks_status_and_detail_scope(self, tmp_path):
        """主动推送提示随运行进度变化，只在所属详情展示并在结束后消失。"""
        subscription_url = json.dumps(_module_url("src/api/static/js/subscriptions.js"))
        api_url = json.dumps(_module_url("src/api/static/js/api.js"))
        state_url = json.dumps(_module_url("src/api/static/js/state.js"))
        script = _DOM_STUB + (r"""
Element.prototype.append = function (...children) { children.forEach((child) => this.appendChild(child)); };
const querySelectorAll = Element.prototype.querySelectorAll;
Element.prototype.querySelectorAll = function (selector) {
  if (/^[a-z]+$/.test(selector)) return descendants(this).slice(1)
    .filter((item) => item.tagName.toLowerCase() === selector);
  return querySelectorAll.call(this, selector);
};
for (const id of ["subEmailBtn", "subNewBtn", "subsModal", "subsModalClose",
  "subsList", "subsDetail", "subsNotice"]) makeElement(id);
const close = document.createElement("button");
document.getElementById("subsModal").hidden = true;
document.getElementById("subsModal").querySelector = () => close;
document.getElementById("subsDetail").hidden = true;
document.getElementById("subsNotice").hidden = true;
const timers = new Map();
let timerId = 0;
globalThis.setTimeout = (callback, delay) => { timers.set(++timerId, { callback, delay }); return timerId; };
globalThis.clearTimeout = (id) => timers.delete(id);
async function fire(delay) {
  const entry = [...timers].find(([, timer]) => timer.delay === delay);
  if (!entry) throw new Error(`未安排 ${delay} 毫秒定时器：${document.getElementById("subsDetail").textContent}`);
  timers.delete(entry[0]);
  await entry[1].callback();
}
const { api } = await import(__API_URL__);
const { store } = await import(__STATE_URL__);
const { initSubscriptions } = await import(__SUBSCRIPTIONS_URL__);
store.currentView = "subscriptions";
const first = { id: 2, name: "第一订阅", time: "08:00", enabled: true,
  symbols: [{ symbol: "000001", kind: "stock" }] };
const second = { ...first, id: 3, name: "第二订阅" };
let run = null;
api.listSubscriptions = async () => ({ subscriptions: [first, second] });
api.getSubscription = async (id) => ({ subscription: id === 2 ? first : second });
api.listSubscriptionRuns = async (id) => ({ runs: id === 2 && run ? [run] : [] });
api.triggerSubscription = async () => {
  run = { id: 99, status: "queued", trigger: "manual", total: 2, processed: 0, ok: 0 };
  return { run_id: 99 };
};
api.getSubscriptionRun = async () => ({ ...run });
initSubscriptions();
await new Promise((resolve) => setImmediate(resolve));
await document.getElementById("subsList").children[0].click();
await document.getElementById("subsRunNow").click();
const notice = document.getElementById("subsNotice");
if (notice.hidden || !notice.textContent.includes("已排队")) throw new Error("排队提示未显示在详情中");
run = { ...run, status: "running", processed: 1, ok: 1 };
await fire(2500);
if (!notice.textContent.includes("正在推送") || !notice.textContent.includes("1/2")) {
  throw new Error("运行状态未更新提示");
}
run = { ...run, status: "succeeded", processed: 2, ok: 2 };
await fire(2500);
if (!notice.textContent.includes("推送完成") || !notice.textContent.includes("2/2")) {
  throw new Error("完成状态未更新提示");
}
await document.getElementById("subsDetail").children[0].click();
if (!notice.hidden) throw new Error("返回列表后仍显示原订阅提示");
await new Promise((resolve) => setImmediate(resolve));
await document.getElementById("subsList").children[1].click();
if (!notice.hidden) throw new Error("其他订阅详情显示了原订阅提示");
await fire(7000);
if (!notice.hidden || notice.textContent) throw new Error("结束提示未在限时后清除");
""".replace("__SUBSCRIPTIONS_URL__", subscription_url)
            .replace("__API_URL__", api_url).replace("__STATE_URL__", state_url))
        _run_node(tmp_path, script)

    @pytest.mark.asyncio
    async def test_radar_detail_preserves_snapshot_navigation_contract(self, client):
        """兼容视图至少保留池切换、快照榜单和标的评分详情入口。"""
        response = await client.get("/js/allocation-view.js")

        assert response.status_code == 200
        source = response.text
        assert "allocationRequest(\"/api/v1/radar/pools\")" in source
        assert "/api/v1/radar/snapshots/latest?universe_id=" in source
        assert "allocationShowDetail(item)" in source
        assert "本次行情来源：" in source
        assert "返回配置雷达" in source
        assert "/api/v1/radar/performance?universe_id=" in source
        assert "/api/v1/radar/backtests?universe_id=" in source
        assert "allocationBacktestPeriodControl" in source
        assert "allocationPerformancePeriodControl" in source
        assert "allocationDataAvailability(snapshot)" in source
        assert "最近一次数据更新未发布新快照" in source
        assert "allocationSnapshotMeta(allocationState.snapshot)" in source
        assert 'allocationElement("div", "radar-head-controls")' in source
        update_source = (await client.get("/js/radar-update-ui.js")).text
        assert "'/api/v1/radar/refresh'" in update_source
        assert '"/api/v1/radar/collector/status"' in source
        assert "function allocationDataStatus(item)" in source
        assert "allocationDataStatus(item)" in source
        assert "createRadarUpdateUI" in source
        assert "isActive(allocationState.universeId)" in source
        assert "沿用上次健康数据" in source
        assert "标的池轮动策略研究结果" in source
        assert "allocationBacktestSectionIsCurrent" in source
        app_source = (await client.get("/js/app.js")).text
        assert "initSessionStartup()" in app_source
        assert ".finally(() => import(\"./allocation-view.js" in app_source
        assert "radar-curve-tooltip" in source
        assert "radar-hover-guide" in source
        assert "收益率曲线" in source
        assert "该区间由覆盖它的已完成回测缓存截取" in source
        assert "window.history.pushState" in source
        assert 'event.key === "Enter"' in source
