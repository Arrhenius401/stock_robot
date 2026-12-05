"""采集服务系统启动模板与平台边界。"""

import subprocess
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from radar.collector_startup import CollectorStartup


def test_windows_template_uses_logon_fixed_paths_and_restart(tmp_path):
    startup = CollectorStartup(tmp_path, python=Path('C:/Python/python.exe'), platform='win32')
    root = ET.fromstring(startup.windows_xml('DOMAIN\\user'))
    ns = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}

    def value(path):
        node = root.find(path, ns)
        assert node is not None
        assert node.text is not None
        return node.text

    assert value('t:Triggers/t:LogonTrigger/t:UserId') == 'DOMAIN\\user'
    assert value('.//t:WorkingDirectory') == str(tmp_path.resolve())
    assert value('.//t:ExecutionTimeLimit') == 'PT0S'
    assert value('.//t:RestartOnFailure/t:Interval') == 'PT1M'
    assert value('.//t:MultipleInstancesPolicy') == 'IgnoreNew'
    assert '--supervise radar daemon' in value('.//t:Arguments')


def test_linux_unit_escapes_paths_and_requires_regular_user(tmp_path):
    startup = CollectorStartup(tmp_path / 'space % folder', python=Path('/srv/venv/bin/python'), platform='linux')
    unit = startup.linux_unit('stockrobot')
    assert 'User=stockrobot' in unit
    assert 'Restart=on-failure' in unit
    assert f'WorkingDirectory={str(startup.project).replace(chr(37), chr(37)*2)}\n' in unit
    assert 'WorkingDirectory="' not in unit
    assert '%%' in unit
    assert 'radar daemon' in unit
    assert '--supervise' not in unit
    with pytest.raises(ValueError):
        startup.linux_unit('root')
    with pytest.raises(ValueError):
        startup.linux_unit('user\nExecStart=bad')


def test_startup_status_never_claims_online_from_registration(tmp_path):
    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, '<Task><Settings><Enabled>true</Enabled></Settings></Task>', '')

    status = CollectorStartup(tmp_path, platform='win32', runner=runner).status()
    assert status['registered'] is True
    assert status['active'] is None


def test_legacy_migration_never_changes_other_project(tmp_path):
    import json

    calls = []
    def runner(command, **kwargs):
        calls.append(command)
        if '/XML' in command:
            xml = '<Task><Actions><Exec><Command>C:\\other\\.venv\\Scripts\\stock-robot.exe</Command><Arguments>radar collect</Arguments></Exec></Actions></Task>'
            return subprocess.CompletedProcess(command, 0, xml, '')
        return subprocess.CompletedProcess(command, 0, json.dumps([{'ProcessId': 42, 'CommandLine': 'C:\\other\\.venv\\Scripts\\stock-robot.exe radar collect'}]), '')
    startup = CollectorStartup(tmp_path, platform='win32', runner=runner)
    directory = tmp_path / 'startup'
    directory.mkdir()
    launcher = directory / 'stock-robot-radar-collector.cmd'
    launcher.write_text('@echo off\nstart "" /b /d "C:\\other" C:\\other\\.venv\\Scripts\\stock-robot.exe radar collect --hour 18 --minute 30\n', encoding='utf-8')
    result = startup.migrate_legacy(state_dir=tmp_path / 'state', startup_directory=directory)
    assert not result['cleanup_pending']
    assert not result['task_matched']
    assert not result['launcher_matched']
    assert result['stopped_process_ids'] == []
    assert launcher.exists()
    assert not any('/Disable' in command or '/Delete' in command for command in calls)


def test_matching_legacy_task_and_process_are_migrated(tmp_path):
    import json

    calls = []
    executable = tmp_path / '.venv/Scripts/stock-robot.exe'
    def runner(command, **kwargs):
        calls.append(command)
        if '/XML' in command:
            xml = f'<Task><Actions><Exec><Command>{executable}</Command><Arguments>radar collect --hour 18 --minute 30</Arguments><WorkingDirectory>{tmp_path}</WorkingDirectory></Exec></Actions></Task>'
            return subprocess.CompletedProcess(command, 0, xml, '')
        if command[0] == 'powershell.exe' and 'ConvertTo-Json' in command[-1]:
            return subprocess.CompletedProcess(command, 0, json.dumps([{'ProcessId': 42, 'CommandLine': f'"{executable}" radar collect --hour 18 --minute 30'}]), '')
        return subprocess.CompletedProcess(command, 0, '', '')
    startup = CollectorStartup(tmp_path, platform='win32', runner=runner, process_cwd=lambda pid: tmp_path)
    result = startup.migrate_legacy(state_dir=tmp_path / 'state', startup_directory=tmp_path / 'startup')
    assert result['task_matched']
    assert not result['cleanup_pending']
    assert result['stopped_process_ids'] == [42]
    assert any('/Disable' in command for command in calls)
    assert any(command[0] == 'powershell.exe' and 'Stop-Process -Id 42' in command[-1] for command in calls)
    assert result['marker_retained']



def test_global_process_verification_failure_blocks_cutover(tmp_path):
    def runner(command, **kwargs):
        detail = 'ERROR: cannot find the file specified' if '/Query' in command else 'CIM access denied'
        return subprocess.CompletedProcess(command, 1, '', detail)
    startup = CollectorStartup(tmp_path, platform='win32', runner=runner)
    result = startup.migrate_legacy(state_dir=tmp_path / 'state', startup_directory=tmp_path / 'startup')
    assert result['cleanup_pending']
    assert result['process_verification_failed']
    assert result['unsafe_overlap']


@pytest.mark.skipif(__import__('sys').platform != 'win32', reason='Windows 监督进程')
def test_supervisor_restarts_failure_and_stops_on_success(tmp_path):
    import json
    import sys

    child = tmp_path / 'child.py'
    proof = tmp_path / 'proof.json'
    child.write_text("import json,sys\nfrom pathlib import Path\np=Path(sys.argv[1])\nn=json.loads(p.read_text())+1 if p.exists() else 1\np.write_text(json.dumps(n))\nraise SystemExit(1 if n == 1 else 0)\n", encoding='utf-8')
    launcher = Path(__file__).parents[2] / 'scripts/run-radar-collector.py'
    entry = tmp_path / 'entry.py'
    entry.write_text("import importlib.util,sys\ns=importlib.util.spec_from_file_location('bootstrap',sys.argv[1])\nm=importlib.util.module_from_spec(s)\ns.loader.exec_module(m)\nraise SystemExit(m.supervise(sys.argv[2:],restart_delay=.1))\n", encoding='utf-8')
    result = subprocess.run([sys.executable, str(entry), str(launcher), sys.executable, str(child), str(proof)], capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(proof.read_text()) == 2
    assert '15' not in result.stderr


def test_interpreter_path_is_never_resolved_to_system_python(tmp_path, monkeypatch):
    venv_python = tmp_path / '.venv/bin/python'
    original_resolve = Path.resolve
    def resolve(path, *args, **kwargs):
        if path == venv_python:
            pytest.fail('启动模板不应跟随虚拟环境解释器链接')
        return original_resolve(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'resolve', resolve)
    startup = CollectorStartup(tmp_path, python=venv_python, platform='linux')
    assert startup.python == venv_python.absolute()
    assert str(startup.python).replace('\\', '\\\\') in startup.linux_unit('stockrobot')
