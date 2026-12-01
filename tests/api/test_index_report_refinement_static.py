"""新版指数报告的展示与降级契约。"""
import json
from datetime import date

from data.schemas import AnalysisTarget, CapitalFlowData, IndexAnalysisContext
from index.analysis.capital_flow import CapitalFlowAnalyzer
from index.build_compare import IndexCompareReportBuilder
from index.build_single import IndexReportBuilder
from tests.api.test_static import _DOM_STUB, _module_url, _run_node


def test_index_report_uses_shared_display_and_quality(tmp_path):
    script = _DOM_STUB + r'''
const {renderStockReport}=await import(__RENDERER__);
const report={report_version:2,code:'000300',name:'沪深300',overview:{display_rows:[{label:'PE',value:'13.15',note:'月末'}]},
 section_technical:{display:{rows:[{label:'ADX(14)',value:'24',note:'过渡'}]}},
 section_performance:{display:{windows:[{label:'近12个月',start_date:'2025-10-28',end_date:'2026-10-28',return_pct:3,max_drawdown_pct:-5,annualized_volatility_pct:12}],benchmark_rows:[{label:'同日基准',value:'2%'}],etf_rows:[{label:'ETF自身区间',value:'1%'}]}},
 section_valuation:{display:{rows:[{label:'PB',value:'1.36',note:'月末'}]}},
 section_capital:{summary:'资金不可用'},section_macro:{summary:'宏观不可用'},
 section_sentiment:{metrics:{items:[{title:'要闻',url:'https://example.com',source:'来源'}, {title:'新闻二',url:'javascript:alert(1)'},{title:'新闻三'},{title:'新闻四'}]}},
 data_quality:{summary_rows:[{title:'估值',status:'partial',sample:'月度',cutoff:'2026-09-30',source:'官方'}],limitations:[{dimension:'估值',label:'缺失原因',value:'历史缺失'}]},
 commentary:'## 1.核心判断\n受限摘要',commentary_status:'failed',commentary_retry_id:'token',disclaimer:['免责声明内容'],position_coeff:0.9};
let count=0;const article=renderStockReport(report,{onRetryCommentary:()=>{count++}});
if(article.textContent.includes('仓位系数'))throw Error('旧仓位泄露');
if(!article.textContent.includes('历史缺失')||!article.textContent.includes('ADX(14)'))throw Error('展示或质量原因缺失');
if(!article.textContent.includes('3.00%')||!article.textContent.includes('同日基准')||!article.textContent.includes('ETF自身区间'))throw Error('表现、基准或ETF独立展示缺失');
const background=article.children.find(x=>x.id==='index-background');
const details=descendants(background).find(x=>x.tagName==='DETAILS');
if(!details||!details.textContent.includes('要闻')||!details.textContent.includes('新闻四'))throw Error('新闻样本应统一折叠展示');
if(descendants(background).some(x=>x.tagName==='A'&&(x.getAttribute('href')||'').startsWith('javascript:')))throw Error('危险链接');
await byClass(article,'report-retry-commentary')[0].click();if(count!==1)throw Error('重试不可用');
const strategy=renderStockReport({...report,visible_sections:['technical','valuation','strategy','performance'],section_capital:{summary:'资金流向：暂无数据'}});
const strategyBackground=strategy.children.find(x=>x.id==='index-background');
if(strategyBackground.textContent.includes('资金流向：暂无数据')||strategyBackground.textContent.includes('要闻'))throw Error('不适用维度不得展示旧摘要或新闻');
if(!strategyBackground.textContent.includes('不适用'))throw Error('应明确标注不适用');
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)

def test_index_research_body_and_legacy_fallback(tmp_path):
    script = _DOM_STUB + r'''
const {renderIndexReport}=await import(__RENDERER__);
const legacy={commentary:'### 核心判断\n旧三段式原文',commentary_status:'failed'};
const research={version:2,positioning:[{label:'指数/ETF',value:'跟踪标的',note:'单独展示'}],
  dimensions:[{label:'技术面',text:'收盘高于短期均线'}],model:null,limitation:'只使用实际证据'};
const fallback=renderIndexReport({...legacy,index_research:research}).textContent;
for(const word of ['跟踪标的','收盘高于短期均线']) {
  if(!fallback.includes(word))throw Error('缺失 '+word);
}
if(fallback.includes('旧三段式原文')||fallback.includes('核心结论'))throw Error('降级内容错误');
if(!descendants(renderIndexReport(legacy)).some(node=>node.innerHTML.includes('旧三段式原文')))throw Error('旧正文未回退');
const ready=renderIndexReport({...legacy,commentary_status:'ready',index_research:{...research,
  model:{conclusion:{overall:'整体结论',support:'事实支撑',question:'证据缺口'},risks:[{text:'样本不足'}]}}}).textContent;
for(const word of ['核心结论','整体结论','风险提示','样本不足'])if(!ready.includes(word))throw Error('缺失 '+word);
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)


def test_index_renderer_shows_valuation_details_risk_and_etf(tmp_path):
    script = _DOM_STUB + r'''const {renderIndexReport}=await import(__RENDERER__);
const article=renderIndexReport({tag_technical:'bull',tag_valuation:'invalid',
 requested_instrument:{name:'测试ETF',symbol:'510300'},risk_list:['样本风险'],
 section_valuation:{display:{details:['口径：滚动估值']},metrics:{valuation_notes:['历史样本不足']}}});
for(const word of ['测试ETF','510300','样本风险','多头','无效','滚动估值','历史样本不足'])
 if(!article.textContent.includes(word))throw Error('缺失 '+word);
'''.replace('__RENDERER__', json.dumps(_module_url('src/api/static/js/report-renderer.js')))
    _run_node(tmp_path, script)


def test_web_uses_capital_display_without_recalculating_summary(tmp_path):
    ctx = IndexAnalysisContext(target=AnalysisTarget(
        target_type="index", symbol="000300", name="沪深300", index_style="broad"))
    ctx.capital_flow = CapitalFlowData(symbol="000300", date=date(2026, 10, 20), north_bound=0)
    report = IndexReportBuilder().build(ctx, [CapitalFlowAnalyzer().analyze(ctx)])
    compare = IndexCompareReportBuilder().build([ctx], [report])
    payload = {"reports": [report.model_dump(mode="json")], "compare": {"headers": compare.headers, "rows": compare.rows}}
    script = _DOM_STUB + "\nconst payload=" + json.dumps(payload, ensure_ascii=False) + ";\n"
    script += "const {api}=await import(" + json.dumps(_module_url("src/api/static/js/api.js")) + ");\n"
    script += "const {openIndex}=await import(" + json.dumps(_module_url("src/api/static/js/indexview.js")) + ");\n"
    script += r'''
const box=makeElement('indexContent');
api.index=async()=>payload;
await openIndex('000300');
if(!box.textContent.includes('无净流入或净流出')) throw new Error('新版资金未正确解释真实零值');
if(payload.compare.headers.includes('资金') || payload.compare.headers.includes('综合评级')) throw new Error('新版比较表仍将资金作为投票标签');
if(!box.textContent.includes(payload.reports[0].section_capital.display.summary)) throw new Error('新版资金摘要未使用共享展示文案');
if(box.textContent.includes('净流出 0.0亿')) throw new Error('零值被误报为流出');
if(payload.reports[0].position_coeff!==null || /仓位|综合评级/.test(box.textContent)) throw new Error('新版出现仓位或评级');
// 旧归档仍沿用已有展示元数据；新契约不反向重写旧快照。
const legacy={...payload.reports[0],report_version:1,position_coeff:0.4,composite_comment:'旧归档结论',visible_sections:['capital']};
api.index=async()=>({reports:[legacy],compare:{headers:['指数名称','资金'],rows:payload.compare.rows}});
await openIndex('000300');
if((box.textContent.match(/无净流入或净流出/g)||[]).length<2) throw new Error('旧归档资金卡片与比较表展示不一致');
if(!descendants(box).some(e=>e.innerHTML.includes('旧归档结论'))||!box.textContent.includes('0.4')) throw new Error('旧归档结论或系数丢失');
if(box.textContent.includes('净流出 0.0亿')) throw new Error('旧归档忽略共享零值展示文案');
'''
    _run_node(tmp_path, script)


def test_index_web_summary_and_comparison_keep_independent_dates(tmp_path):
    from datetime import date

    from data.schemas import AnalysisTarget, IndexAnalysisContext, IndexValuationData
    from index.analysis.valuation import IndexValuationAnalyzer
    from index.build_compare import IndexCompareReportBuilder
    from index.build_single import IndexReportBuilder

    contexts, reports = [], []
    for code, end in (("000015", date(2026, 10, 22)), ("000922", date(2026, 10, 21))):
        val = IndexValuationData(symbol=code, date=end, pe_ttm=20, pb=2, pe_percentile=50,
            pe_as_of=end, pb_as_of=date(2026, 9, 30), percentile_sample_end=end)
        ctx = IndexAnalysisContext(target=AnalysisTarget(target_type="index", symbol=code,
            name=code, index_style="strategy"), valuation_data=val)
        contexts.append(ctx)
        reports.append(IndexReportBuilder().build(ctx, [IndexValuationAnalyzer().analyze(ctx)]))
    compare = IndexCompareReportBuilder().build(contexts, reports)
    payload = {"reports": [report.model_dump(mode="json") for report in reports],
               "compare": {"headers": compare.headers, "rows": compare.rows, "valuation_cutoff": compare.valuation_cutoff}}
    script = _DOM_STUB + "\nconst payload=" + json.dumps(payload, ensure_ascii=False) + ";\n"
    script += "const {api}=await import(" + json.dumps(_module_url("src/api/static/js/api.js")) + ");\n"
    script += "const {openIndex}=await import(" + json.dumps(_module_url("src/api/static/js/indexview.js")) + ");\n"
    script += r'''
const box=makeElement('indexContent');
api.index=async()=>payload;
await openIndex('000015 000922');
if(!box.textContent.includes('50.00%（截至 2026-10-21）')) throw new Error('对比表漏异日日期');
const articles=byClass(box,'index-report');
if(articles.length!==2) throw new Error('新版指数报告数量不符');
for(const [index,article] of articles.entries()) {
 const rows=descendants(article).filter(e=>e.tagName==='TR').map(e=>e.children.map(c=>c.textContent));
 if(!rows.some(c=>c[0]==='PB'&&c[1]==='2.00'&&c[2].includes('2026-09-30'))) throw new Error('新版PB数值和独立日期未保留');
 const end=index===0?'2026-10-22':'2026-10-21';
 if(!rows.some(c=>c[0]==='PE（TTM）'&&c[1]==='20.00'&&c[2].includes(end))) throw new Error('新版PE日期被其他指数或PB覆盖');
}
if(!box.textContent.includes(payload.compare.valuation_cutoff)) throw new Error('比较表统一日期缺失');
// 旧快照保留原日期展示，仍能读取行内异日标记。
api.index=async()=>({reports:payload.reports.map(r=>({...r,report_version:1}))});
await openIndex('000015 000922');
if(!descendants(box).some(e=>e.innerHTML.includes('PB 2.00（截至 2026-09-30）'))) throw new Error('旧报告摘要漏PB日期');
if((box.textContent.match(/估值数据截至 2026-10-22/g)||[]).length<1) throw new Error('旧报告概览日期丢失');
'''
    _run_node(tmp_path, script)
