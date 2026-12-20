"""五维新口径在下载和共享网页保持一致，并保留旧报告语义。"""
import json

from tests.interfaces.api.test_static import _DOM_STUB, _module_url, _run_node


def test_new_web_all_risk_levels_missing_scores_and_hk_source_links(tmp_path):
    script = _DOM_STUB + "\nconst {renderStockReport}=await import(" + json.dumps(
        _module_url("src/stock_robot/interfaces/api/static/js/report-renderer.js")) + ");\n"
    script += r'''
for (const market of ['a-shares','hk']) for(const risk of [0,2,5,10,null]) {
 const metrics={risk_score:risk,participation_score:risk===null?null:10-risk,evaluated_count:2,
 assessment_reason:risk===null?'标注失败':'有效样本',all_items:[{title:'原始新闻',evidence:'公告依据',url:'https://example.com/one'}],
 news_items:[{title:'原始新闻',published_at:'2026-10-24',links:[{url:'https://example.com/one',media:'来源甲'},{url:'https://example.com/two',media:'来源乙'}]},
 {title:'成功采集但不可评估',published_at:'2026-10-23',links:[]}]};
 const report={market,scoring_method:'five-dimension-v1',score:{final:null},
 score_rows:[{label:'财务',score:null,weight:'30%'},{label:'技术',score:'N/A',weight:'20%'},
 {label:'估值',score:null,weight:'25%'},{label:'行业',score:null,weight:'20%'},
 {label:'舆情',score:risk===null?'N/A':String(10-risk),weight:'5%',direction:'risk'}],dimensions:{sentiment:{metrics}}};
 const article=renderStockReport(report), score=descendants(article).find(n=>n.id==='report-score'), card=descendants(article).find(n=>n.id==='report-sentiment');
 if(!score.textContent.includes('暂无评分'))throw new Error('只有舆情伪装总分');
 if(byClass(score,'score-row-missing').length!==(risk===null?5:4))throw new Error('缺失项未保留');
 const bars=byClass(score,'bar');
 if(bars.slice(0,4).some(bar=>bar.children[0].style.width!=='0%'))throw new Error('缺项图示异常');
 const lastScore=byClass(score,'bar').at(-1).children[0].style.width;
 if(lastScore!==`${risk===null?0:(10-risk)*10}%`)throw new Error('舆情参与分图示错误');
}
'''
    _run_node(tmp_path, script)


def test_sentiment_source_merge_never_attaches_other_dates_evidence():
    from stock_robot.report.formatter import sentiment_display_items

    metrics = {"all_items": [
        {"item_id": "n1", "title": "公司回购", "publish_date": "2026-10-24", "evidence": "24日依据"},
        {"item_id": "n2", "title": "公司回购", "publish_date": "2026-10-23", "evidence": "23日依据"}],
        "news_items": [
            {"title": "公司回购", "published_at": "2026-10-24T12:00:00+08:00", "links": []},
            {"title": "公司回购", "published_at": "2026-10-23T12:00:00+08:00", "links": []}]}
    items = sentiment_display_items(metrics)
    assert len(items) == 2
    assert [item["evidence"] for item in items] == ["24日依据", "23日依据"]


def test_partial_five_dimension_quality_preserves_valid_a_share_signal_and_hk_boundary(tmp_path):
    script = _DOM_STUB + "\nconst {renderStockReport}=await import(" + json.dumps(
        _module_url("src/stock_robot/interfaces/api/static/js/report-renderer.js")) + ");\n"
    script += r'''
const base={scoring_method:'five-dimension-v1',score:{final:8},score_rows:[],
 data_quality:{status:'partial',signal_allowed:true,has_analysis_data:true,coverage:75},
 signal:{label:'积极观察',action:'保持关注',position:'20%'},dimensions:{}};
const article=renderStockReport({...base,market:'a-shares'});
const summary=descendants(article).find(n=>n.id==='report-summary');
if(!byClass(summary,'badge')[0].textContent.includes('数据不完整'))throw new Error('掩盖维度缺失');
const signal=byClass(article,'report-signal')[0];
if(!signal.textContent.includes('积极观察')||!signal.textContent.includes('生成依据'))throw new Error('有效信号或依据缺失');
if(signal.textContent.includes('20%')||signal.textContent.includes('保持关注'))throw new Error('旧动作仓位未移除');
const blocked=renderStockReport({...base,market:'a-shares',signal:null,data_quality:{...base.data_quality,signal_allowed:false}});
if(!byClass(blocked,'report-signal')[0]?.textContent.includes('暂未生成'))throw new Error('核心门槛不足未解释');
const detail=renderStockReport({...base,market:'a-shares',signal:null,data_quality:{...base.data_quality,signal_allowed:false,
 signal_unavailable_reason:'财务、估值分析依据未满足信号生成条件。'}});
if(!byClass(detail,'report-signal')[0]?.textContent.includes('财务、估值分析依据未满足信号生成条件'))throw new Error('具体原因丢失');
if(!byClass(blocked,'report-signal')[0]?.textContent.includes('当前报告未生成模型信号'))throw new Error('旧快照缺原因时仍需占位');
const hk=renderStockReport({...base,market:'hk',signal:null,data_quality:{...base.data_quality,signal_allowed:false}});
const hkSignal=byClass(hk,'report-signal')[0].textContent;
if(!hkSignal.includes('本期港股不提供模型信号')||hkSignal.includes('积极观察'))throw new Error('港股信号边界丢失');
'''
    _run_node(tmp_path, script)
