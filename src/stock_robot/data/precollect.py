"""预采只更新正式采集入口的缓存，不生成报告、调用模型或发送消息。"""
from stock_robot.core.symbols import symbol_market
from stock_robot.data.freshness import price_issue
from stock_robot.data.schemas import AnalysisTarget, DataCollectionRecord


def _needs_retry(record: DataCollectionRecord | None) -> bool:
    return record is None or record.result_state != "complete" or record.cache_status == "stale"


def stock_ready(pipeline, symbol: str, name: str) -> bool:
    market = symbol_market(symbol)
    ctx = pipeline.collect(symbol, name, market=market, refresh_cache=True)
    latest = max((row.trade_date for row in ctx.price_data or []), default=None)
    return (not price_issue(latest, market, ctx.collected_at)
            and not any(_needs_retry(ctx.collection_records.get(k)) for k in ("price", "financial", "valuation")))


def index_ready(target: AnalysisTarget) -> bool:
    from stock_robot.data.processing.global_index import market_now
    from stock_robot.domains.index.collector import IndexDataCollector

    ctx = IndexDataCollector().collect(target, refresh_cache=True)
    latest = max((row.trade_date for row in ctx.price_data), default=None)
    return (not price_issue(latest, target.market, market_now())
            and not _needs_retry(ctx.collection_records.get("index_price")))


def gold_ready(config) -> bool:
    from stock_robot.domains.gold.data import GoldCollector
    from stock_robot.domains.gold.service import load_rules

    data = GoldCollector(config.config_dir, load_rules(config)).collect(refresh=True)
    return all(data.series[key].status == "ok" and not _needs_retry(data.series[key].collection_record)
               for key in ("domestic", "international"))
