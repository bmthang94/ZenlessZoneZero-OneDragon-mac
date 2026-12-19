import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


def wait_file(path: Path, timeout: float = 12) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(.01)
    assert path.exists(), f'Missing fake synchronization file: {path.name}'


@pytest.mark.parametrize('mode,death', [('positive', None), ('negative', None), ('hung', 'parent'),
                                      ('negative', 'parent'), ('hung', 'watcher'),
                                      ('positive', 'watcher_during_alarm'), ('f10', None), ('ax', None),
                                      ('positive', 'observer_eof'), ('negative', 'observer_eof'),
                                      ('positive', 'watcher'), ('positive', 'watcher_stall_cancel'),
                                      ('positive', 'watcher_stall_eof')])
def test_actual_launcher_and_watcher_with_native_p3_fake_io(tmp_path: Path, mode: str, death: str | None) -> None:
    root = Path(__file__).resolve().parents[1]
    backend = tmp_path / 'backend'
    backend.write_text('''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
r=Path(os.environ['FAKE_ROOT']); a=sys.argv
pid=int(a[a.index('--app')+1].split(':')[1])
if 'get-app-state' in a:
 window=int(a[a.index('--window-id')+1]) if '--window-id' in a else 34
 text='2 button od-guarded-p3-start:'+ (r/'marker').read_text()+'\\n' if (r/'ready').exists() else ''
 print(json.dumps({'ok':True,'result':{'snapshot':{'app':{'pid':pid},'window':{'id':window},'treeText':text}}}))
else:
 with (r/'click-count').open('a') as stream: stream.write('click\\n')
 (r/'clicked').touch()
''')
    backend.chmod(0o700)
    alarm = tmp_path / 'alarm'
    alarm.write_text('''#!/usr/bin/env python3
import os,time
from pathlib import Path
r=Path(os.environ['FAKE_ROOT'])
(r/'alarm-entered').touch()
if os.environ['FAKE_DEATH']=='watcher_during_alarm':
 deadline=time.monotonic()+2
 while not (r/'deliver').exists() and time.monotonic()<deadline: time.sleep(.01)
 if not (r/'deliver').exists(): raise SystemExit(1)
with (r/'alarm-log').open('a') as stream: stream.write('delivered\\n')
''')
    alarm.chmod(0o700)
    wrapper = tmp_path / 'parent.py'
    wrapper.write_text('''import importlib.util,json,os,sys
from pathlib import Path
root=Path(os.environ['PROJECT_ROOT']); r=Path(os.environ['FAKE_ROOT'])
spec=importlib.util.spec_from_file_location('entry',root/'tools/macos/remielle_guarded.py')
entry=importlib.util.module_from_spec(spec); spec.loader.exec_module(entry)
original=entry.spawn_guarded_processes
def spawn(gui,watcher,env):
 children=original([sys.executable,str(root/'tests/guarded_runtime_fixture.py')],watcher,dict(env,PYTHONPATH=os.environ['PYTHONPATH']))
 (r/'children').write_text(json.dumps({'gui':children.gui.pid,'watcher':children.watcher.pid,'trace':env['OD_REMIELLE_GUARD_TRACE']}))
 return children
entry.spawn_guarded_processes=spawn
sys.argv=['entry','--cli',str(r/'backend'),'--alarm',str(r/'alarm')]
raise SystemExit(entry.main())
''')
    env = dict(os.environ, PROJECT_ROOT=str(root), FAKE_ROOT=str(tmp_path), FAKE_MODE='ax' if death == 'watcher_during_alarm' else mode,
               FAKE_DEATH=death or '', PYTHONPATH=f'{root / "src"}:{root / "tests"}')
    log = (tmp_path / 'process-log').open('w')
    parent = subprocess.Popen([sys.executable, str(wrapper)], stdin=subprocess.PIPE,
                              stdout=log, stderr=log, env=env, start_new_session=True)
    children = {}
    try:
        wait_file(tmp_path / 'children')
        children = json.loads((tmp_path / 'children').read_text())
        wait_file(tmp_path / 'started')
        if death == 'parent':
            parent.kill()
            parent.wait(timeout=3)
        elif death == 'observer_eof':
            parent.stdin.close()
        elif death in ('watcher_stall_cancel', 'watcher_stall_eof'):
            os.kill(children['watcher'], signal.SIGSTOP)
            if death == 'watcher_stall_cancel':
                parent.stdin.write(b'stop'); parent.stdin.flush()
            else:
                parent.stdin.close()
        elif death in ('watcher', 'watcher_during_alarm'):
            if death == 'watcher_during_alarm':
                # Stop proof is deliberately made unavailable before alarm delivery.
                Path(children['trace']).write_text('invalid trace\n')
                (tmp_path / 'user-stop').touch()
                wait_file(tmp_path / 'alarm-entered')
            os.kill(children['watcher'], signal.SIGKILL)
            (tmp_path / 'deliver').touch()
        elif mode in ('f10', 'ax'):
            (tmp_path / 'user-stop').touch()
        else:
            parent.stdin.write(b'stop'); parent.stdin.flush()
        # Only the normal watcher exit supplies protocol provenance here.
        positive = mode in ('f10', 'ax') and death is None
        if positive:
            assert parent.wait(timeout=12) == 0
            assert not (tmp_path / 'alarm-log').exists()
            outcome = json.loads((tmp_path / 'outcome').read_text())
            assert outcome == {'confirmed': True, 'writes': ['press 1 0\n', 'release 1 0\n']}
        else:
            wait_file(tmp_path / 'alarm-log')
            assert 'delivered' in (tmp_path / 'alarm-log').read_text()
            if mode == 'positive' and death != 'watcher_during_alarm':
                assert parent.wait(timeout=12) != 0
                outcome = json.loads((tmp_path / 'outcome').read_text())
                assert outcome == {'confirmed': True, 'writes': ['press 1 0\n', 'release 1 0\n']}
                assert '"guarded_outcome": "unconfirmed"' in (tmp_path / 'process-log').read_text()
        assert (tmp_path / 'click-count').read_text().splitlines() == ['click']
    finally:
        if parent.stdin is not None:
            parent.stdin.close()
        if parent.poll() is None:
            parent.terminate()
            parent.wait(timeout=3)
        for pid in children.values():
            if type(pid) is int:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        log.close()
