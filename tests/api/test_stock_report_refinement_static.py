"""个股报告章节、缺失原因与安全链接的网页契约。"""
import json

from report.valuation_dates import date_presentation
from tests.api.test_static import _DOM_STUB, _module_url, _run_node


def test_current_price_and_generation_time_use_shared_timezone_contract(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
const article=renderStockReport({market:'a-shares',generated_at:'2026-11-17T07:47:55+00:00',overview:{
  current_price:{value:45.82,note:'已收盘；2026-11-17 16:14 UTC+8',source:'腾讯行情'}}});
const all=descendants(article);
if(!article.textContent.includes('生成时间：2026-11-17 15:47:55 UTC+8'))throw Error('生成时间未转换到UTC+8');
const price=all.find(x=>x.classList.contains('report-latest-close'));
if(price.textContent!=='当前价格：45.82（已收盘；2026-11-17 16:14 UTC+8）')throw Error('价格格式不一致');
if(price.title!=='当前价格来源：腾讯行情')throw Error('来源丢失');
if(!article.textContent.includes('当前价格来源：腾讯行情'))throw Error('来源段落丢失');
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)


def test_index_news_uses_stock_sample_list_and_safe_sources(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
const report={report_version:2,code:'000300',name:'测试',section_technical:{},visible_sections:['sentiment'],
  section_sentiment:{summary:'新闻样本',display:{items:[
    {title:'第一条',published_at:'2026-10-29',source:'来源甲',url:'https://example.com/a'},
    {title:'第二条',source:'来源乙',url:'javascript:alert(1)'}]}},
  data_quality:{summary_rows:[],limitations:[]}};
const article=renderStockReport(report);
const background=article.children.find(x=>x.id==='index-background');
const details=descendants(background).find(x=>x.tagName==='DETAILS');
if(!details||!details.textContent.includes('查看采集样本与来源'))throw new Error('新闻应按个股样式折叠');
if(descendants(details).filter(x=>x.tagName==='LI').length!==2)throw new Error('新闻应逐条展示');
const links=descendants(details).filter(x=>x.tagName==='A');
if(links.length!==1||links[0].getAttribute('href')!=='https://example.com/a')throw new Error('来源链接不安全');
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)


def test_angle_bracket_markdown_links_remain_safe(tmp_path):
    script = _DOM_STUB + r'''
const {renderMarkdown}=await import(__MARKDOWN__);
const rendered=renderMarkdown('[来源](<https://example.com/path?a=1&b=2>) [伪造](<javascript:alert(1)>) <script>alert(1)</script>');
if(!rendered.includes('href="https://example.com/path?a=1&amp;b=2"'))throw new Error('标准角括号链接不可用: '+rendered);
if(rendered.includes('href="javascript:')||rendered.includes('<script>'))throw new Error('危险链接或HTML注入');
const code=renderMarkdown('`[文档](<https://example.com>)`');
if(!code.includes('<code>[文档](&lt;https://example.com&gt;)</code>')||code.includes('<a '))throw new Error('行内代码应保留字面文本');
'''.replace('__MARKDOWN__', json.dumps(_module_url('src/api/static/js/markdown.js')))
    _run_node(tmp_path, script)


def test_legacy_markdown_view_hides_position_but_retains_signal(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockMarkdownReport}=await import(__RENDERER__);
const original='# 历史报告\n\n> **操作信号：进攻** — 可考虑建仓/加仓（建议仓位 60%-80%）\n\n## 四、AI 综合解读\n\n原有解读\n\n## 六、数据覆盖与时效\n\n原有数据';
const article=renderStockMarkdownReport(original);
const rendered=descendants(article).map(n=>n.textContent+' '+n.innerHTML).join('\n');
if(rendered.includes('60%-80%')||rendered.includes('可考虑建仓'))throw new Error('旧报告展示泄漏仓位或操作文案');
const commentary=article.children.find(c=>c.children[0]?.textContent==='AI 综合解读');
if(!commentary||!commentary.textContent.includes('进攻')||!commentary.textContent.includes('历史报告未记录生成规则'))throw new Error('旧信号与依据说明应归入解读');
if(!original.includes('60%-80%'))throw new Error('原文不得改写');
const noSignal=renderStockMarkdownReport('# 旧报告\n\n> **操作信号：暂未生成**\n> 原因：数据不足\n\n## 四、AI 综合解读\n\n正文');
const noSignalText=descendants(noSignal).map(n=>n.textContent+' '+n.innerHTML).join(' ');
if(noSignalText.includes('原因：数据不足')||noSignalText.includes('操作信号'))throw new Error('旧占位原因残留');
const newMarkdown=renderStockMarkdownReport('# 新报告\n\n## 四、综合研判\n\n核心判断原文。\n\n### 模型信号\n\n**模型信号：进攻**');
const newCard=newMarkdown.children.find(c=>c.children[0]?.textContent==='综合研判');
const newText=newCard?descendants(newCard).map(n=>n.textContent+' '+n.innerHTML).join(' '):'';
if(!newCard||!newText.includes('模型信号：进攻'))throw new Error('新综合研判章节未识别');
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)


def test_legacy_structured_summary_is_visible_without_old_trading_advice(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
for (const legacy of [{summary:'原有经营观察：增长承压'}, {overview:{summary:'原有经营观察：增长承压'}}]) {
  const article=renderStockReport(legacy);
  const commentary=article.children.find(x=>x.id==='report-commentary');
  if(!descendants(commentary).some(x=>x.innerHTML.includes('原有经营观察：增长承压')))throw new Error('历史摘要被遗漏');
}
const unsafe=renderStockReport({summary:'可考虑建仓/加仓，建议仓位 60%-80%'});
const text=descendants(unsafe).map(x=>x.textContent+' '+x.innerHTML).join(' ');
if(text.includes('60%-80%')||text.includes('可考虑建仓'))throw new Error('旧交易建议暴露');
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)


def test_stock_web_displays_one_cutoff_and_inline_exception(tmp_path):
    display = date_presentation({"pe_ttm": 20, "pb": 2, "ps_ttm": 3},
                                {"pe_ttm": "2026-10-22", "pb": "2026-10-22", "ps_ttm": "2026-10-21"})
    payload = {"symbol": "00700.HK", "market": "hk", "dimensions": {"valuation": {
        "status": "ok", "metrics": {"pe_ttm": 20, "pb": 2, "ps_ttm": 3}, "display": display}}}
    script = _DOM_STUB + "\nconst payload=" + json.dumps(payload, ensure_ascii=False) + ";\n"
    script += "const {renderStockReport}=await import(" + json.dumps(_module_url("src/api/static/js/report-renderer.js")) + ");\n"
    script += r'''
const page=renderStockReport(payload);
if(!page.textContent.includes('估值数据截至 2026-10-22')) throw new Error('缺少统一日期');
if(!page.textContent.includes('3.00（截至 2026-10-21）')) throw new Error('PS异日未跟随数值');
if(page.textContent.includes('2.00（截至')) throw new Error('同日PB重复日期');
'''
    _run_node(tmp_path, script)
