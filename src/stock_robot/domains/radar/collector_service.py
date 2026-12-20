"""CLI 与网页控制接口共享的采集依赖构造。"""

from stock_robot.core.config import Config
from stock_robot.core.paths import resource_root, runtime_path
from stock_robot.domains.radar.calendar import TradingCalendar
from stock_robot.domains.radar.collector_store import CollectorStore
from stock_robot.domains.radar.collector_worker import CollectorWorker
from stock_robot.domains.radar.data import (
    AkShareETFDataProvider,
    FallbackETFDataProvider,
    LocalETFDataProvider,
    OfficialExchangeETFDataProvider,
    RequestPacer,
    SinaETFDataProvider,
    TencentETFDataProvider,
)
from stock_robot.domains.radar.overseas import OverseasService
from stock_robot.domains.radar.refresh import RadarRefresher
from stock_robot.domains.radar.store import RadarStore
from stock_robot.domains.radar.universe import UniverseRepository
from stock_robot.domains.radar.update_service import UpdateService


def build_collector(*, refresh_calendar: bool = True) -> CollectorWorker:
    """状态目录由固定 cwd 决定，不从 Web 生命周期派生采集进程。"""
    config = Config()
    root = resource_root()
    repository = UniverseRepository(root / 'config' / 'radar_universes')
    provider = FallbackETFDataProvider((
        LocalETFDataProvider(config.config_dir / 'radar_local_data' / 'etf'),
        AkShareETFDataProvider(pacer=RequestPacer(config.get('radar.minimum_interval_seconds', 1.0))),
        TencentETFDataProvider(), SinaETFDataProvider(), OfficialExchangeETFDataProvider(),
    ))
    market_store = RadarStore(runtime_path(config.config_dir, 'radar.db'))
    refresher = RadarRefresher(repository, provider, market_store)
    store = CollectorStore(runtime_path(config.config_dir, 'radar_collector.db'))
    calendar = TradingCalendar(runtime_path(config.config_dir, 'radar_collector.db'), refresh_enabled=refresh_calendar)
    worker = CollectorWorker(store, repository, calendar, refresher.refresh, state_dir=config.config_dir)
    if refresh_calendar:
        worker.update_service = UpdateService(worker, market_store, OverseasService(market_store.db_path), manual_only=False)
    return worker
