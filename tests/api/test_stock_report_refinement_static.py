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


def test_close_fallback_hides_duplicate_price_source(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
const quote=renderStockReport({overview:{current_price:{value:18.75,kind:'quote',source:'腾讯行情'}}});
if(!quote.textContent.includes('当前价格来源：腾讯行情'))throw Error('报价来源缺失');
const fallback=renderStockReport({overview:{current_price:{value:18.75,kind:'close_fallback',
  note:'报价暂不可用，日线收盘价；截至 2026-11-16',source:'日线收盘价'}}});
if(fallback.textContent.includes('当前价格来源：日线收盘价'))throw Error('回退来源重复');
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


def test_stock_report_order_quality_and_safe_signal(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
const report={
  market:'a-shares',scoring_method:'five-dimension-v1',name:'测试',
  signal:{label:'进攻',basis:'7.5分，进攻阈值7分',action:'可考虑建仓',position:'60%-80%'},
  score:{final:7.5}, score_rows:[], commentary_status:'failed',
  commentary:'量化摘要：经营承压。',
  dimensions:{financial:{status:'ok',metrics:{roe:0.16,roe_trend:[{quarter:'2026-06-30',roe:0.16}],
    operating_trends:['经营趋势事实'],trend_note:'',amount_basis:'CNY',gross_margin_basis:'披露值'}},
    sentiment:{metrics:{news_items:[{title:'新闻',publish_date:'2026-01-01',url:'https://example.com/a',source:'来源'}]}}},
  data_quality:{status:'partial',coverage:95,signal_allowed:true,dimensions:[{
    key:'financial',title:'财务',status:'ok',fields:[{label:'样本范围',value:'12期'},
      {label:'数据来源',value:'甲来源'},{label:'数据截止',value:'2026-06-30'},
      {label:'采集限制',value:'主源失败，使用备用源'},{label:'缓存状态',value:'过期缓存'}]}]}
};
let retries=0;
const article=renderStockReport(report,{onRetryCommentary:()=>{retries+=1;}});
const text=article.textContent;
if(text.includes('60%-80%')||text.includes('可考虑建仓'))throw new Error('旧仓位或操作文案泄漏');
const commentary=article.children.find(x=>x.id==='report-commentary');
if(!commentary.textContent.includes('进攻')||!commentary.textContent.includes('7.5分'))throw new Error('信号与依据须放在研判后');
if(!descendants(commentary).some(x=>x.innerHTML.includes('经营承压')))throw new Error('失败时量化摘要丢失');
await byClass(article,'report-retry-commentary')[0].click();
if(retries!==1)throw new Error('重试动作丢失');
const financial=article.children.find(x=>x.id==='report-financial');
if(financial.textContent.includes('净资产收益率走势')||financial.textContent.includes('趋势分析限制'))throw new Error('历史表或空限制不应显示');
if(!financial.textContent.includes('经营趋势事实')||!financial.textContent.includes('CNY'))throw new Error('经营趋势或口径丢失');
const quality=article.children.find(x=>x.id==='report-quality');
if(!quality.textContent.includes('主源失败，使用备用源')||!quality.textContent.includes('过期缓存'))throw new Error('采集异常与过期原因丢失');
const sentiment=article.children.find(x=>x.id==='report-sentiment');
const details=descendants(sentiment).find(x=>x.tagName==='DETAILS');
if(!details||!descendants(details).some(x=>x.tagName==='A'&&x.getAttribute('href')==='https://example.com/a'))throw new Error('新闻未折叠或来源丢失');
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


def test_score_display_and_legacy_financial_limit_are_preserved(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
const article=renderStockReport({market:'a-shares',scoring_method:'five-dimension-v1',
  score:{final:7.5},score_rows:[{label:'财务健康',score:'8.0',weight:'30%',
    detail:'年度 ROE 32.53%，得 3/3 分；有效子项 8.00/10.00 分，按原相对权重折算为 8.0/10'}],
  dimensions:{valuation:{status:'ok',metrics:{pe_static:20.2}},
    financial:{status:'ok',score_detail:'年度 ROE 32.53%，得 3/3 分'}},
  data_quality:{dimensions:[{key:'financial',title:'财务',status:'ok',fields:[
    {label:'财务包说明',value:'字段已按等效口径补齐，非单一来源完整包'}]}]}});
const score=article.children.find(x=>x.id==='report-score');
if(!score.textContent.includes('年度 ROE 32.53%')||score.textContent.includes('有效子项 8.00'))throw new Error('评分依据未正确精简');
const valuation=article.children.find(x=>x.id==='report-valuation');
if(!valuation.textContent.includes('PE（静）')||valuation.textContent.includes('pe static'))throw new Error('静态PE名称未统一');
const quality=article.children.find(x=>x.id==='report-quality');
if(!quality.textContent.includes('字段已按等效口径补齐'))throw new Error('旧财务包限制被隐藏');
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)


def test_valuation_ps_reason_and_dimension_risks_are_not_duplicated(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
const report={scoring_method:'five-dimension-v1',dimensions:{
 financial:{status:'ok',risk_flags:['high_debt','high_debt'],metrics:{}},
 valuation:{status:'partial',risk_flags:['high_pe_premium'],metrics:{ps_ttm:null,valuation_notes:['PS(TTM)：暂无数据']}},
 sentiment:{status:'partial',risk_flags:['major_negative_news'],metrics:{}}
}};
const article=renderStockReport(report);
const valuation=article.children.find(x=>x.id==='report-valuation');
if((valuation.textContent.match(/暂无数据/g)||[]).length!==1)throw new Error('PS缺失提示重复');
const financial=article.children.find(x=>x.id==='report-financial');
if((financial.textContent.match(/资产负债率偏高/g)||[]).length!==1)throw new Error('维度风险未去重');
const sentiment=article.children.find(x=>x.id==='report-sentiment');
if(!sentiment.textContent.includes('存在重大负面舆情'))throw new Error('舆情风险遗漏');
const commentary=article.children.find(x=>x.id==='report-commentary');
if(commentary.textContent.includes('资产负债率偏高')||commentary.textContent.includes('存在重大负面舆情'))throw new Error('研判重复风险清单');
const specific=renderStockReport({...report,dimensions:{valuation:{status:'partial',metrics:{ps_ttm:null,valuation_notes:['PS(TTM)：收入为负，不适用']}}}});
if(!specific.textContent.includes('收入为负，不适用'))throw new Error('具体估值限制不得删除');
const displayNotes=['PS(TTM)：暂无数据'];
const displayed=renderStockReport({scoring_method:'five-dimension-v1',dimensions:{valuation:{status:'partial',
  metrics:{ps_ttm:null,valuation_notes:displayNotes},
  display:{metrics:{pe_ttm:'20.43',ps_ttm:'暂无数据',valuation_notes:displayNotes}}}}});
const displayedValuation=displayed.children.find(x=>x.id==='report-valuation');
if((displayedValuation.textContent.match(/暂无数据/g)||[]).length!==1)throw new Error('展示副本导致PS提示重复');
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)


def test_internal_scoring_structures_and_iso_time_are_not_exposed(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
const article=renderStockReport({market:'a-shares',scoring_method:'five-dimension-v1',
  generated_at:'2026-08-24T08:30:00+08:00',dimensions:{financial:{status:'ok',metrics:{
    roe:0.1675,annual_roe:{value:0.32530000000000003,period_start:'2025-01-01',
      period_end:'2025-12-31',source:'同花顺财报',basis:'加权权益ROE'},
    scoring_basis:{available_max:10,eligible_max:10,reasons:[]}}}}});
const text=article.textContent;
for(const raw of ['annual roe','scoring basis','0.32530000000000003','2026-08-24T08:30:00']){
  if(text.includes(raw))throw new Error('内部评分结构或原始时间泄漏: '+raw);
}
if(!text.includes('16.75%')||!text.includes('生成时间：2026-08-24 08:30:00'))throw new Error('保留指标或时间格式丢失');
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


def test_web_shows_fixed_trends_once_and_labels_source(tmp_path):
    script = _DOM_STUB + "\nconst {renderStockReport}=await import(" + json.dumps(
        _module_url("src/api/static/js/report-renderer.js")) + ");\n"
    script += r'''
const text='2026-06-30 较 2025-06-30：净利润扭亏为盈（-300.00 万 → 500.00 万）。';
const report=renderStockReport({market:'hk',dimensions:{financial:{status:'partial',
 metrics:{operating_trends:[text],trend_note:'币种未记录，金额比较受限',cash_flow_source:'推算值（非直接披露）',
 gross_margin:0.5724660617132261,gross_margin_basis:'计算值：同期间披露毛利÷营运收入；营运收入可能包含其他营业收入'}}}});
for(const word of ['经营趋势','趋势分析限制','经营现金流来源','扭亏为盈','推算值',
 '毛利率计算口径','毛利÷营运收入','其他营业收入','57.25%']){
 if(!report.textContent.includes(word)) throw new Error('缺少 '+word);
}
if(report.textContent.split(text).length!==2) throw new Error('摘要丢失或重复');
const limited=renderStockReport({dimensions:{financial:{status:'partial',
 metrics:{operating_trends:[],trend_note:'同口径同期样本不足'}}}});
if(limited.textContent.includes('经营趋势')) throw new Error('没有趋势时不应留下空标题');
if(!limited.textContent.includes('同口径同期样本不足')) throw new Error('降级原因丢失');
const known=renderStockReport({market:'hk',dimensions:{financial:{status:'partial',
 metrics:{amount_basis:'最新利润表原币：CNY（不代表其他报表币种）',operating_trends:[text],trend_note:''}}}});
if(known.textContent.includes('币种未记录')) throw new Error('摘要不得以固定文案否定已知币种');
if(!known.textContent.includes('CNY')) throw new Error('明确币种未披露');
'''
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
