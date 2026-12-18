"""网页与 Python 使用同一组字段口径断言，避免两端漂移。"""
import json
import math

from tests.interfaces.api.test_static import _DOM_STUB, _module_url, _run_node
from tests.report.test_numeric_contract import DATED_MARGIN_CASES, DISPLAY_CASES


def test_web_numeric_contract_and_report_outputs(tmp_path):
    cases = [row for row in DISPLAY_CASES if not isinstance(row[1], float) or math.isfinite(row[1])]
    cases.extend([("net_margin", 0.509405, "50.94%"),
                  ("capital_expenditure", 9041000000, "90.41 亿"),
                  ("free_cash_flow_latest", 190177000000, "1,901.77 亿")])
    script = _DOM_STUB + "\nconst {appendReadableMetric,formatMetricValue,renderStockReport}=await import(" + json.dumps(
        _module_url("src/stock_robot/interfaces/api/static/js/report-renderer.js")) + ");\n"
    script += "const cases=" + json.dumps(cases, ensure_ascii=False) + ";\n"
    script += "const marginCases=" + json.dumps(DATED_MARGIN_CASES, ensure_ascii=False) + ";\n"
    script += r'''
for(const [key,value,expected] of cases){
  const actual=formatMetricValue(key,value);
  if(actual!==expected) throw new Error(`${key}: ${actual} !== ${expected}`);
}
if(formatMetricValue('roe',NaN)!=='数据异常') throw new Error('异常数值漏出');
const margin = {margin_date:'2026-11-17',margin_balance:1234.56,margin_change:-12.3};
const capital = document.createElement('div');
for (const [key, value, expected] of marginCases) {
  capital.replaceChildren();
  appendReadableMetric(capital,key,value,margin);
  if (!capital.textContent.includes(expected)) throw new Error(`${key}: 缺少展示值 ${expected}`);
}
if(formatMetricValue('margin_balance',1234.56)!=='1,234.56（原始单位未记录）'){
  throw new Error('旧报告的融资余额没有已知单位');
}
const indexReport = {report_version:2,code:'000300',section_technical:{},
  section_capital:{status:'ok',metrics:margin}};
const fallback = renderStockReport(indexReport).textContent;
if(!fallback.includes('1,234.56 亿') || !fallback.includes('-12.30 亿')){
  throw new Error('缺少后端展示值时应显示带日期的融资余额及变化');
}
indexReport.section_capital.display = {rows:[{label:'融资余额',value:'快照原文'}]};
const snapshot = renderStockReport(indexReport).textContent;
if(!snapshot.includes('快照原文') || snapshot.includes('1,234.56 亿')){
  throw new Error('报告应优先显示后端已生成的融资数据');
}
const article=renderStockReport({market:'hk',overview:{latest_close:0.0012,change_pct:0},
  dimensions:{financial:{status:'partial',metrics:{revenue:3000000,roe:-0.0956,
    roe_trend:[{quarter:'2026-06-30',roe:-0.0956}]}},
  valuation:{status:'partial',metrics:{pe_ttm:-32.03,pb:1.2}}}});
const text=article.textContent;
for(const expected of ['300.00 万','-9.56%','0.00%','0.0012','不适用于高低估判断','1.20']){
  if(!text.includes(expected)) throw new Error('缺少展示值 '+expected+': '+text);
}
'''
    _run_node(tmp_path, script)
