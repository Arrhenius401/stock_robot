from apscheduler.triggers.cron import CronTrigger

from stock_robot.interfaces.push.models import Subscription, SubscriptionSymbol
from stock_robot.interfaces.push.scheduler import PushScheduler


class _Executor:
    def __init__(self):
        self.runs = []

    def run_subscription(self, sub, run_id=None):
        self.runs.append(sub.id)
        return {"total": 1, "ok": 1, "failures": []}


class _Store:
    def __init__(self, subs):
        self._subs = subs
        self._run_id = 0

    def list(self):
        return self._subs

    def get(self, sub_id):
        for s in self._subs:
            if s.id == sub_id:
                return s
        return None

    def queue_run(self, sub, trigger):
        assert trigger == "scheduled"
        self._run_id += 1
        return self._run_id

    def finish_run(self, run_id, *, error=None):
        return {"id": run_id, "error": error}


class _Config:
    def __init__(self, enabled=True):
        self._enabled = enabled

    def get(self, key, default=None):
        if key == "push.enabled":
            return self._enabled
        return default


class _SchedulerStub:
    def __init__(self):
        self.jobs = []
        self.started = False
        self.paused = False

    @property
    def running(self):
        return self.started

    def start(self, paused=False):
        self.started = True
        self.paused = paused

    def resume(self):
        self.paused = False

    def remove_all_jobs(self):
        self.jobs = []

    def add_executor(self, name, alias, max_workers):
        assert (name, alias, max_workers) == ("threadpool", "prefetch", 1)

    def add_job(self, fn, trigger, id=None, replace_existing=False, kwargs=None, **options):
        if id and id.startswith("prefetch-"):
            assert options.pop("executor") == "prefetch"
        assert options == {"max_instances": 1, "coalesce": True, "misfire_grace_time": 60}
        self.jobs.append({"id": id, "trigger": trigger, "kwargs": kwargs or {}})

    def shutdown(self, wait=False):
        self.started = False


class TestPushScheduler:
    def test_prefetch_crosses_midnight_and_only_retries_missing(self, mocker):
        from datetime import datetime

        sub = Subscription(id=4, name="样本", symbols=[SubscriptionSymbol(symbol=s) for s in
                           ("600519", "00700.HK")], channel="email", time="00:15")
        executor = mocker.Mock()
        executor.prefetch.side_effect = [True, False, True]
        stub = _SchedulerStub()
        mocker.patch("stock_robot.interfaces.push.scheduler.BackgroundScheduler", return_value=stub)
        scheduler = PushScheduler(executor, _Store([sub]), {"push.prefetch_enabled": True})
        scheduler.start()
        assert [job["id"] for job in stub.jobs] == ["prefetch-4-30", "prefetch-4-10", "sub-4"]
        clock = mocker.patch("stock_robot.interfaces.push.scheduler.datetime")
        clock.now.side_effect = [datetime.fromisoformat(value + "+08:00") for value in
                                 ("2026-12-19T23:45", "2026-12-20T00:05")]
        for job in stub.jobs[:2]:
            scheduler._prefetch(**job["kwargs"])
        assert [args.args[0].symbol for args in executor.prefetch.call_args_list] == ["600519", "00700.HK", "00700.HK"]
        executor.run_subscription.assert_not_called()

    def test_start_registers_jobs(self, mocker):
        subs = [Subscription(id=1, name="a", symbols=[SubscriptionSymbol(symbol="600519")], channel="email",
                             time="08:30", enabled=True)]
        stub = _SchedulerStub()
        mocker.patch("stock_robot.interfaces.push.scheduler.BackgroundScheduler", return_value=stub)
        scheduler = PushScheduler(_Executor(), _Store(subs), _Config())
        scheduler.start()
        assert stub.started is True
        assert len(stub.jobs) == 1
        assert stub.jobs[0]["id"] == "sub-1"
        assert stub.jobs[0]["kwargs"] == {"sub_id": 1}
        # CronTrigger 不暴露 hour/minute 属性，按 fields 名称取值断言
        trigger = stub.jobs[0]["trigger"]
        assert isinstance(trigger, CronTrigger)
        fields = {f.name: str(f) for f in trigger.fields
                  if f.name in ("hour", "minute")}
        assert fields == {"hour": "8", "minute": "30"}

    def test_disabled_skips_start(self, mocker):
        scheduler = PushScheduler(_Executor(), _Store([]), _Config(enabled=False))
        scheduler.start()
        mocker.patch("stock_robot.interfaces.push.scheduler.BackgroundScheduler").assert_not_called()

    def test_reload_after_enabled_toggle(self, mocker):
        subs = [Subscription(id=1, name="a", symbols=[SubscriptionSymbol(symbol="600519")], channel="email",
                             time="08:00", enabled=True),
                Subscription(id=2, name="b", symbols=[SubscriptionSymbol(symbol="000300")], channel="email",
                             time="09:00", enabled=False)]
        stub = _SchedulerStub()
        mocker.patch("stock_robot.interfaces.push.scheduler.BackgroundScheduler", return_value=stub)
        scheduler = PushScheduler(_Executor(), _Store(subs), _Config())
        scheduler.start()
        assert [j["id"] for j in stub.jobs] == ["sub-1"]  # 禁用订阅不注册
        scheduler._store._subs[1].enabled = True
        scheduler.reload()
        assert [j["id"] for j in stub.jobs] == ["sub-1", "sub-2"]

    def test_cron_skips_subscription_disabled_outside_web_process(self):
        sub = Subscription(id=1, name="a", symbols=[SubscriptionSymbol(symbol="600519")],
                           channel="email", time="08:00", enabled=True)
        executor = _Executor()
        store = _Store([sub])
        scheduler = PushScheduler(executor, store, _Config())
        sub.enabled = False  # CLI 更新数据库后，回调重新读取到停用状态
        scheduler._run(1)
        assert executor.runs == []
        assert store._run_id == 0

    def test_old_and_new_scheduler_callbacks_keep_their_own_executor(self):
        """热切换后，滞后的旧 cron 回调不得转用新 executor。"""
        sub = Subscription(
            id=1, name="a", symbols=[SubscriptionSymbol(symbol="600519")],
            channel="email", time="08:00", enabled=True,
        )
        old_executor = _Executor()
        new_executor = _Executor()
        old_scheduler = PushScheduler(old_executor, _Store([sub]), _Config())
        new_scheduler = PushScheduler(new_executor, _Store([sub]), _Config())

        old_scheduler._run(1)
        new_scheduler._run(1)

        assert old_executor.runs == [1]
        assert new_executor.runs == [1]

    def test_shutdown_stops_scheduler(self, mocker):
        stub = _SchedulerStub()
        mocker.patch("stock_robot.interfaces.push.scheduler.BackgroundScheduler", return_value=stub)
        scheduler = PushScheduler(_Executor(), _Store([]), _Config())
        scheduler.start()
        scheduler.shutdown()
        assert stub.started is False
