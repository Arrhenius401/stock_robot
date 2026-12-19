"""单季经营事件。只读财务快照，不触发补采、评分或交易。"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from stock_robot.data.processing.financial_snapshot import Snapshot


@dataclass(frozen=True)
class OperatingEvent:
    field: str
    label: str
    period: date
    since: date
    quarter: Decimal | None
    prior_year: Decimal | None
    yoy: Decimal | None
    qoq: Decimal | None
    declining_quarters: int
    evidence: tuple[str, ...]
    prior_quarter: Decimal | None
    qoq_state: str


@dataclass(frozen=True)
class RiskReport:
    dataset_id: str
    symbol: str
    as_of: date
    events: tuple[OperatingEvent, ...]
    warnings: tuple[str, ...]


def operating_risk(view: Snapshot) -> RiskReport:
    # 从可用的季度资料提取经营风险事件，并带上数据视图自身的限制和告警。
    events = []
    warnings = list(view.warnings)
    warnings.append(view.limitation)
    if view.quarters:
        latest = view.quarters[0]
        assert latest.report
        for name, metric in latest.metrics.items():
            if name == "cashflow" and latest.report.industry_type != "通用":
                warnings.append("该行业不适用普通企业经营现金流判断")
                continue
            if metric.quarter is None or metric.yoy.base is None:
                warnings.append(f"{name} 缺少本期或上年同期单季值")
                if metric.quarter is None or metric.qoq.base is None:
                    continue
            count = 0
            for q in view.quarters:
                change = q.metrics[name].yoy
                if change.state not in ("下降", "转亏", "亏损扩大"):
                    break
                count += 1
            labels = [
                metric.yoy.state
                if metric.yoy.base is not None
                else "环比" + metric.qoq.state
            ]
            if count > 1:
                labels.append("连续同比下降")
            if (
                name == "adjusted"
                and latest.metrics["profit"].yoy.state == "增长"
                and count
            ):
                labels.append("归母增长与扣非下降背离")
            if (
                name == "cashflow"
                and count
                and latest.metrics["profit"].yoy.state == "增长"
            ):
                labels.append("归母增长与经营现金流下降背离")
            for label in labels:
                since = (
                    view.quarters[max(0, count - 1)].period
                    if label == "连续同比下降"
                    else latest.period
                )
                events.append(
                    OperatingEvent(
                        name,
                        label,
                        latest.period,
                        since,
                        metric.quarter,
                        metric.yoy.base,
                        metric.yoy.ratio,
                        metric.qoq.ratio,
                        count,
                        tuple(r.digest for r in view.inputs),
                        metric.qoq.base,
                        metric.qoq.state,
                    )
                )
    return RiskReport(
        view.dataset_id, view.symbol, view.as_of, tuple(events), tuple(warnings)
    )
