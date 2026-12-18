"""新的采集入口与旧命令的兼容行为。"""

from click.testing import CliRunner

from stock_robot.cli import main


def test_daemon_stays_available_when_automatic_disabled(mocker):
    worker = mocker.patch('stock_robot.domains.radar.collector_service.build_collector').return_value
    result = CliRunner().invoke(main, ['radar', 'daemon'])
    assert result.exit_code == 0, result.output
    worker.serve.assert_called_once()


def test_once_uses_persistent_queue(mocker):
    worker = mocker.patch('stock_robot.domains.radar.collector_service.build_collector').return_value
    worker.enqueue_manual.return_value = [{'id': 'task', 'universe_id': 'pool'}]
    worker.execute_one.side_effect = [True, False]
    worker.store.get_run.return_value = {'status': 'completed', 'snapshot_run_id': 'snapshot'}
    result = CliRunner().invoke(main, ['radar', 'collect', '--once'])
    assert result.exit_code == 0, result.output
    assert 'pool' in result.output
    worker.enqueue_manual.assert_called_once()
