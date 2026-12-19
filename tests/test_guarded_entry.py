import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace


def test_entry_alarms_once_after_unconfirmed_watcher(tmp_path: Path, monkeypatch) -> None:
    path = Path(__file__).resolve().parents[1] / 'tools/macos/remielle_guarded.py'
    spec = importlib.util.spec_from_file_location('guarded_entry_test', path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    calls = []
    class Watcher:
        stdin = None
        returncode = 1
        def poll(self): return self.returncode
    class Gui:
        pid = 12
        def wait(self): return 0
    def spawn(gui, watcher, env):
        assert env['OD_REMIELLE_GUARDED_RUN'] == '1'
        assert Path(env['OD_REMIELLE_START_DIRECTORY']).is_dir()
        return SimpleNamespace(gui=Gui(), watcher=Watcher())
    monkeypatch.setattr(module, 'spawn_guarded_processes', spawn)
    monkeypatch.setattr(module, 'deliver_alarm', lambda command, receipt: calls.append([command]))
    monkeypatch.setattr(sys, 'argv', [str(path), '--window','34','--cli','fake-cli','--alarm','fake-alarm'])
    assert module.main() == 1
    assert calls == [['fake-alarm']]
