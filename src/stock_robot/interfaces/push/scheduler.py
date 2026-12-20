"""APScheduler 集成 — 每日定时触发订阅推送"""
import logging
import time
from datetime import datetime, timedelta
from threading import Lock
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from stock_robot.interfaces.push.store import ActiveRunError, MissingSubscriptionError

logger = logging.getLogger(__name__)


class PushScheduler:
    """管理每日推送任务；订阅变更后调用 reload() 重注册"""

    def __init__(self, executor, store, config):
        self._executor = executor
        self._store = store
        self._config = config
        self._scheduler: BackgroundScheduler | None = None
        self._prefetch_lock = Lock()
        self._pending: dict[int, tuple[str, list]] = {}
        self._paused = False

    def start(self, *, paused: bool = False):
        # 按推送配置创建调度器，并在运行时要求暂停的情况下延后执行定时任务。
        if not self._config.get("push.enabled", True):
            logger.info("push.enabled=false，跳过推送调度")
            return
        if self.is_running:
            return
        scheduler = BackgroundScheduler(timezone=ZoneInfo("Asia/Shanghai"))
        self._scheduler = scheduler
        self._paused = paused
        try:
            if self._config.get("push.prefetch_enabled", False) is True:
                # 慢源只占预采线程，正式发送始终使用默认执行池。
                scheduler.add_executor("threadpool", alias="prefetch", max_workers=1)
            scheduler.start(paused=paused)
            self.reload()
        except Exception:
            self._scheduler = None
            self._paused = False
            try:
                scheduler.shutdown(wait=False)
            except Exception:
                logger.exception("推送调度器启动失败后的清理异常")
            raise

    @property
    def is_running(self) -> bool:
        """供运行时切换确认调度器是否仍持有后台任务。"""
        return bool(self._scheduler is not None and self._scheduler.running)

    @property
    def is_active(self) -> bool:
        """仅在未暂停时允许 cron 实际执行。"""
        return self.is_running and not self._paused

    def activate(self) -> None:
        """恢复候选调度器，使已注册 cron 可执行。"""
        if self._scheduler is not None and self._paused:
            self._scheduler.resume()
            self._paused = False

    def reload(self):
        """重读订阅并重新注册每日 cron 任务"""
        if self._scheduler is None:
            return
        self._scheduler.remove_all_jobs()
        enabled = 0
        for sub in self._store.list():
            if not sub.enabled or sub.id is None:
                continue
            hour, minute = sub.time.split(":")
            if self._config.get("push.prefetch_enabled", False) is True:
                for lead in (30, 10):
                    # 订阅时间可能刚过午夜，预采属于前一个自然日。
                    h, m = divmod((int(hour) * 60 + int(minute) - lead) % 1440, 60)
                    self._scheduler.add_job(
                        self._prefetch, CronTrigger(hour=h, minute=m, timezone=ZoneInfo("Asia/Shanghai")),
                        id=f"prefetch-{sub.id}-{lead}", replace_existing=True,
                        kwargs={"sub_id": sub.id, "lead": lead}, max_instances=1,
                        coalesce=True, misfire_grace_time=60, executor="prefetch",
                    )
            self._scheduler.add_job(
                self._run, CronTrigger(hour=int(hour), minute=int(minute), timezone=ZoneInfo("Asia/Shanghai")),
                id=f"sub-{sub.id}", replace_existing=True,
                kwargs={"sub_id": sub.id},
                max_instances=1, coalesce=True, misfire_grace_time=60,
            )
            enabled += 1
        logger.info("推送调度已重载: %d 个启用订阅", enabled)

    def _prefetch(self, sub_id: int, lead: int) -> None:
        # 预采不登记为发送任务。订阅变更或暂停后不能继续按旧清单请求。
        if self._config.get("push.prefetch_enabled", False) is not True:
            return
        sub = self._store.get(sub_id)
        if sub is None or not sub.enabled:
            return
        scheduled = datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(minutes=lead)
        # 给补采和正式推送各留一分钟，已开始的请求仍按各源自身超时收敛。
        deadline = time.monotonic() + (19 if lead == 30 else 9) * 60
        key = f"{scheduled.date()}:{sub.time}:{sub.updated_at}"
        with self._prefetch_lock:
            if lead == 30:
                pending = list(sub.symbols)
                self._pending[sub_id] = (key, [])
            else:
                batch = self._pending.pop(sub_id, None)
                if not batch or batch[0] != key:
                    return
                pending = batch[1]
        for position, item in enumerate(pending):
            if self._paused or self._scheduler is None:
                return
            if time.monotonic() >= deadline:
                if lead == 30:
                    with self._prefetch_lock:
                        batch = self._pending.get(sub_id)
                        if batch and batch[0] == key:
                            batch[1].extend(pending[position:])
                return
            current = self._store.get(sub_id)
            if current != sub:
                return
            try:
                ready = self._executor.prefetch(item)
            except Exception as error:  # noqa: BLE001 — 单标的预采失败不阻断正常发送
                logger.warning("订阅 %s 预采 %s 失败：%s", sub_id, item.symbol, type(error).__name__)
                ready = False
            if not ready and lead == 30:
                with self._prefetch_lock:
                    batch = self._pending.get(sub_id)
                    if batch and batch[0] == key:
                        batch[1].append(item)

    def _run(self, sub_id: int):
        sub = self._store.get(sub_id)
        if sub is None or not sub.enabled:
            logger.info("订阅 %s 不存在或已停用，跳过推送", sub_id)
            return
        try:
            run_id = self._store.queue_run(sub, "scheduled")
        except (ActiveRunError, MissingSubscriptionError):
            logger.info("订阅 %s 已有活动推送，跳过本次定时触发", sub_id)
            return
        logger.info("开始推送订阅 %s (%s)，运行 %s", sub.name, sub_id, run_id)
        try:
            result = self._executor.run_subscription(sub, run_id)
            logger.info("订阅 %s 推送完成: %d/%d 成功", sub.name,
                        result["ok"], result["total"])
        except Exception as e:  # noqa: BLE001 — 订阅级失败不影响调度器
            logger.error("订阅 %s 推送失败: %s", sub.name, e)
            self._store.finish_run(run_id, error=f"调度执行失败: {e}")

    def shutdown(self):
        if self._scheduler is not None:
            try:
                self._scheduler.shutdown(wait=False)
            finally:
                self._scheduler = None
                self._paused = False
