import os
import sys
import time
from pathlib import Path

import pytest
from one_dragon.base.operation.guarded_process import spawn_guarded_processes


@pytest.mark.parametrize('mode', ['deadline', 'watcher_death'])
def test_fake_driver_reaches_gui_runner_context_and_watcher(tmp_path: Path, mode: str) -> None:
    permit = tmp_path/'permit'; permit.mkdir(mode=0o700)
    trace = tmp_path/'trace'; trace.touch(mode=0o600)
    marker = tmp_path/'clicked'; ready = tmp_path/'ready'; started = tmp_path/'started'; outcome = tmp_path/'outcome'; parsed = tmp_path/'parsed'
    backend = tmp_path/'backend'
    backend.write_text('''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
a=sys.argv
if 'get-app-state' in a:
 pid=int(a[a.index('--app')+1].split(':')[1]); window=int(a[a.index('--window-id')+1])
 text='2 button od-guarded-p3-start:'+ 'a'*32 +'\\n' if Path(os.environ['FAKE_GUI_READY']).exists() else ''
 print(json.dumps({'ok':True,'result':{'snapshot':{'app':{'pid':pid},'window':{'id':window},'treeText':text}}}))
else:
 Path(os.environ['FAKE_CLICK_MARKER']).touch()
 print(json.dumps({'ok':True,'result':{'action':{}}}))
''', encoding='utf-8'); backend.chmod(0o700)
    gui = tmp_path/'gui.py'
    gui.write_text('''import os,time
from pathlib import Path
from types import SimpleNamespace
from one_dragon.utils import os_utils
from one_dragon.base.operation.application.application_run_context import ApplicationRunContext
from one_dragon_qt.view.app_run_interface import AppRunInterface,AppRunner
from zzz_od.auto_battle.managed_run_trace import ManagedRunTrace
from test_combo_observations import Session
from test_run_input_managed_launch import prepare
root=Path(os.environ['FAKE_ROOT']); os_utils.get_work_dir=lambda:str(root)
session=Session(root); controller,writes,op=prepare(session); battle=session.battle
ctx=battle.ctx; ctx.current_instance_idx=0; ctx.run_context=ApplicationRunContext(ctx)
def run_application(**kwargs):
 request=kwargs['guarded_start']; request.check()
 trace=ManagedRunTrace(Path(os.environ['OD_REMIELLE_GUARD_TRACE']))
 scope=SimpleNamespace(_managed_start_request=request,_managed_trace=trace,_managed_finished=False)
 battle._managed_scope_owner=scope; battle._managed_run_context=ctx.run_context; battle._managed_trace=trace
 battle.resume_auto_battle(); monitor=battle._managed_input_monitor[1]
 Path(os.environ['FAKE_STARTED']).touch()
 assert monitor.done.result(timeout=5)
 battle._managed_cleanup_future.result(timeout=3); assert battle._managed_drain_future.result(timeout=3)
 Path(os.environ['FAKE_OUTCOME']).write_text('closed' if not writes and not op.is_running else 'invalid')
 op.dispose(); ctx.run_context._executor.shutdown(wait=True)
ctx.run_context.run_application=run_application
runner=AppRunner(ctx); runner.start=runner.run
view=SimpleNamespace(ctx=ctx,app_id='auto_battle',app_runner=runner,guarded_target=lambda:('a'*32,lambda:None))
Path(os.environ['FAKE_GUI_READY']).touch()
deadline=time.monotonic()+10
while not Path(os.environ['FAKE_CLICK_MARKER']).exists() and time.monotonic()<deadline: time.sleep(.01)
assert Path(os.environ['FAKE_CLICK_MARKER']).exists()
AppRunInterface.run_app(view)
''', encoding='utf-8')
    watcher = tmp_path/'watcher.py'
    watcher.write_text('''import os,sys,threading,time
from pathlib import Path
from one_dragon.base.operation import guarded_watch_main
original=guarded_watch_main.accepted
def capture(*args):
 result=original(*args)
 if result: Path(os.environ['FAKE_PARSED']).touch()
 return result
guarded_watch_main.accepted=capture
if os.environ['FAKE_MODE']=='watcher_death':
 def die():
  while not Path(os.environ['FAKE_STARTED']).exists(): time.sleep(.01)
  os._exit(9)
 threading.Thread(target=die,daemon=True).start()
ok=guarded_watch_main.run(os.environ['FAKE_BACKEND'],34,Path(os.environ['OD_REMIELLE_START_DIRECTORY']),Path(os.environ['OD_REMIELLE_GUARD_TRACE']),float(os.environ['FAKE_T0']),startup=1,duration=.5,ceiling=10,grace=.5,control_fd=0)
sys.exit(0 if ok else 1)
''',encoding='utf-8')
    env = dict(os.environ, OD_REMIELLE_GUARDED_RUN='1', OD_REMIELLE_START_DIRECTORY=str(permit),
               OD_REMIELLE_GUARD_TRACE=str(trace), FAKE_ROOT=str(tmp_path), FAKE_BACKEND=str(backend),
               FAKE_CLICK_MARKER=str(marker), FAKE_GUI_READY=str(ready), FAKE_STARTED=str(started), FAKE_MODE=mode,
               FAKE_OUTCOME=str(outcome), FAKE_PARSED=str(parsed), FAKE_T0=str(time.monotonic()))
    procs = spawn_guarded_processes([sys.executable,str(gui)],[sys.executable,str(watcher)],env)
    try:
        assert procs.watcher.wait(timeout=15) == (0 if mode == 'deadline' else 9)
        assert procs.gui.wait(timeout=15) == 0
        assert outcome.read_text() == 'closed'
        if mode == 'deadline': assert parsed.exists()
        assert [__import__('json').loads(line)['event'] for line in trace.read_text().splitlines()] == ['start','stop_issued','stop_complete']
    finally:
        for proc in (procs.gui,procs.watcher):
            if proc.stdin is not None: proc.stdin.close()
            if proc.poll() is None: proc.terminate(); proc.wait(timeout=3)
