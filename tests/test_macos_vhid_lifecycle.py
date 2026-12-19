"""Exercise HID lifecycle against isolated subprocess pipes, without a device."""

import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from one_dragon.base.controller import pc_controller_base
from one_dragon.base.controller.macos_vhid import MacVirtualHIDMouse

SCRIPT = r'''
import sys, time
mode = sys.argv[1]
for line in sys.stdin:
    command = line.strip()
    if command == 'ready':
        print('ERROR Keyboard and pointing devices are not both ready' if mode == 'not-ready' else 'OK', flush=True)
    elif command == 'quit':
        if mode == 'timeout':
            time.sleep(2)
        elif mode == 'eof':
            sys.exit(0)
        elif mode == 'bad':
            print('OK', flush=True)
        elif mode == 'error':
            print('ERROR disconnected', flush=True)
        else:
            print('CLOSED', flush=True)
            if mode == 'nonzero':
                sys.exit(7)
        sys.exit(0)
    else:
        print('OK', flush=True)
print('CLOSED', flush=True)
'''


@pytest.fixture(autouse=True)
def capture_runtime_logger(monkeypatch):
    from one_dragon.utils.log_utils import log
    monkeypatch.setattr(log, "propagate", True)


def test_missing_helper_classified_without_spawn(monkeypatch, caplog):
    import logging

    from one_dragon.base.controller import macos_vhid as module
    monkeypatch.setattr(module.Path, 'is_file', lambda self: False)
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *a, **k: pytest.fail('spawn'))
    with caplog.at_level(logging.INFO), pytest.raises(FileNotFoundError):
        module.MacVirtualHIDMouse()
    assert 'phase=first_failure outcome=helper_missing' in caplog.text


def test_immediate_startup_log_omits_exception(monkeypatch, caplog):
    controller = object.__new__(pc_controller_base.PcControllerBase)
    def fail():
        raise RuntimeError('SENTINEL_PRIVATE')
    monkeypatch.setattr(controller, '_get_mac_virtual_hid_mouse', fail)
    monkeypatch.setattr(pc_controller_base.sys, 'platform', 'darwin')
    assert controller.init_before_context_run() is False
    assert 'SENTINEL_PRIVATE' not in caplog.text
    assert 'HID startup failed' in caplog.text


def test_runtime_file_sink_offline(tmp_path):
    script = '''
import io
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from one_dragon.utils import os_utils
os_utils._work_dir = Path.cwd()
from one_dragon.utils.log_utils import get_logger
from one_dragon.base.controller import macos_vhid as m
assert m.log is get_logger()
p = SimpleNamespace(pid=123, stdin=io.StringIO(), stdout=io.StringIO(), poll=lambda: 7)
with patch.object(m.Path, 'is_file', return_value=True), patch.object(m, 'guard_bound_native_write'), patch.object(m, 'pending_start_resources', return_value=object()), patch.object(m.subprocess, 'Popen', return_value=p), patch.object(m.MacVirtualHIDMouse, '_read_line', return_value='ERROR SENTINEL_PRIVATE'):
    try:
        m.MacVirtualHIDMouse()
    except m.HelperStartupUnconfirmed:
        pass
with patch.object(m.Path, 'is_file', return_value=False):
    try:
        m.MacVirtualHIDMouse()
    except FileNotFoundError:
        pass
'''
    import os
    from pathlib import Path

    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    subprocess.run([sys.executable, '-c', script], cwd=tmp_path, env=env, check=True, timeout=15)
    text = (tmp_path / '.log' / 'log.txt').read_text()
    assert 'phase=first_failure outcome=native_error' in text
    assert 'phase=cleanup outcome=unconfirmed' in text
    assert 'phase=first_failure outcome=helper_missing' in text
    assert 'SENTINEL_PRIVATE' not in text


@pytest.mark.parametrize('reply, outcome', [
    ('sudo: a password is required SENTINEL_PRIVATE', 'sudo_auth_rejected'),
    ('ERROR SENTINEL_PRIVATE', 'native_error'),
    ('sudo: unable to execute SENTINEL_PRIVATE', 'sudo_exec_failure_signature'),
    ('SENTINEL_PRIVATE', 'unexpected_reply'),
    ('READY', 'ready'),
    (TimeoutError('SENTINEL_PRIVATE'), 'timeout'),
    (RuntimeError('SENTINEL_PRIVATE'), 'read_failure'),
])
def test_classified_startup_preserves_protocol(monkeypatch, caplog, reply, outcome):
    import io
    import logging

    from one_dragon.base.controller import macos_vhid as module

    events = []
    original_log = module.log.info
    log_boundaries = []
    def log(*args, **kwargs):
        log_boundaries.append(not (events.count('read') > 1 and 'wait' not in events))
        return original_log(*args, **kwargs)
    monkeypatch.setattr(module.log, 'info', log)
    process = SimpleNamespace(pid=123, stdin=io.StringIO(), stdout=io.StringIO())
    process.poll = lambda: events.append('poll')
    process.wait = lambda **kwargs: events.append('wait') or 0
    monkeypatch.setattr(module.Path, 'is_file', lambda self: True)
    monkeypatch.setattr(module, 'guard_bound_native_write', lambda: events.append('guard'))
    monkeypatch.setattr(module, 'pending_start_resources', lambda: object())
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *args, **kwargs: events.append('spawn') or process)
    def read(self, timeout):
        events.append('read')
        if isinstance(reply, Exception) and events.count('read') == 1:
            raise reply
        return reply if events.count('read') == 1 else 'CLOSED'
    monkeypatch.setattr(module.MacVirtualHIDMouse, '_read_line', read)
    with caplog.at_level(logging.INFO):
        if reply == 'READY':
            mouse = module.MacVirtualHIDMouse()
            mouse.close()
        else:
            with pytest.raises((RuntimeError, TimeoutError)) as caught:
                module.MacVirtualHIDMouse()
            if isinstance(reply, Exception):
                assert caught.value is reply
    assert 'SENTINEL_PRIVATE' not in caplog.text
    assert log_boundaries and all(log_boundaries)
    assert f'outcome={outcome}' in caplog.text
    assert 'phase=cleanup outcome=closure_confirmed' in caplog.text
    assert events == ['guard', 'spawn', 'read'] + (['guard'] if reply == 'READY' else []) + ['poll', 'read', 'wait']


@pytest.fixture
def helper():
    processes = []

    def make(mode: str = 'normal') -> MacVirtualHIDMouse:
        process = subprocess.Popen(
            [sys.executable, '-u', '-c', SCRIPT, mode],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=0,
        )
        processes.append(process)
        mouse = object.__new__(MacVirtualHIDMouse)
        mouse._process = process
        mouse._lock = threading.Lock()
        mouse._pipe_retired = False
        mouse.CLOSE_TIMEOUT = 0.2
        return mouse

    yield make
    for process in processes:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=3)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


@pytest.mark.parametrize('failure', ['spawn_failure', 'guard_pre_ready', 'guard_post_ready', 'unconfirmed'])
def test_classified_startup_failure_boundaries(monkeypatch, caplog, failure):
    import io
    import logging

    from one_dragon.base.controller import macos_vhid as module

    events = []
    error = RuntimeError('SENTINEL_PRIVATE')
    process = SimpleNamespace(pid=321, stdin=io.StringIO(), stdout=io.StringIO())
    def poll():
        events.append('poll')
        return 7 if failure == 'unconfirmed' else None
    process.poll = poll
    process.wait = lambda **kwargs: events.append('wait') or 0
    def guard():
        events.append('guard')
        if failure == 'guard_pre_ready' or (failure == 'guard_post_ready' and events.count('guard') == 2):
            raise error
    def spawn(*args, **kwargs):
        events.append('spawn')
        if failure == 'spawn_failure':
            raise error
        return process
    def read(self, timeout):
        events.append('read')
        return ('ERROR SENTINEL_PRIVATE' if failure == 'unconfirmed' else 'READY') if events.count('read') == 1 else 'CLOSED'
    monkeypatch.setattr(module.Path, 'is_file', lambda self: True)
    monkeypatch.setattr(module, 'guard_bound_native_write', guard)
    monkeypatch.setattr(module, 'pending_start_resources', lambda: object())
    monkeypatch.setattr(module.subprocess, 'Popen', spawn)
    monkeypatch.setattr(module.MacVirtualHIDMouse, '_read_line', read)
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError) as caught:
        module.MacVirtualHIDMouse()
    if failure == 'unconfirmed':
        assert isinstance(caught.value, module.HelperStartupUnconfirmed)
        assert caught.value.helper._process is process
        assert 'phase=first_failure outcome=native_error' in caplog.text
        assert events == ['guard', 'spawn', 'read', 'poll', 'poll']
    else:
        assert caught.value is error
        assert events == {'spawn_failure': ['guard', 'spawn'], 'guard_pre_ready': ['guard'],
                          'guard_post_ready': ['guard', 'spawn', 'read', 'guard', 'poll', 'read', 'wait']}[failure]
    assert f'outcome={failure}' in caplog.text
    assert 'SENTINEL_PRIVATE' not in caplog.text


@pytest.mark.parametrize('mode', ['normal', 'not-ready'])
def test_readiness_checks_both_devices_without_game_input(helper, mode: str) -> None:
    mouse = helper(mode)
    if mode == 'not-ready':
        with pytest.raises(RuntimeError, match='not both ready'):
            mouse.require_input_ready()
    else:
        mouse.require_input_ready()
    mouse.close()
    mouse.close()


@pytest.mark.parametrize('mode, error', [
    ('timeout', TimeoutError), ('eof', RuntimeError), ('bad', RuntimeError),
    ('error', RuntimeError), ('nonzero', RuntimeError),
])
def test_close_rejects_unconfirmed_or_failed_shutdown(helper, mode: str, error: type[Exception]) -> None:
    with pytest.raises(error):
        helper(mode).close()


def test_retired_pipe_drains_late_reply_before_closure(helper) -> None:
    mouse = helper()
    mouse._process.stdin.write('move 1 0\n')
    mouse._process.stdin.flush()
    mouse._pipe_retired = True
    mouse.close()
    assert mouse._closed


def test_cancelled_close_can_be_drained(helper, monkeypatch: pytest.MonkeyPatch) -> None:
    mouse = helper()
    read_line = mouse._read_line

    def cancel(timeout: float) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(mouse, '_read_line', cancel)
    with pytest.raises(KeyboardInterrupt):
        mouse.close()
    assert mouse._pipe_retired
    monkeypatch.setattr(mouse, '_read_line', read_line)
    mouse.close()
    assert mouse._closed


def test_controller_preflight_and_shutdown_do_not_focus_or_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    events = []
    mouse = SimpleNamespace(
        is_running=lambda: True, require_input_ready=lambda: events.append('ready'),
        close=lambda: events.append('close'),
    )
    controller = object.__new__(pc_controller_base.PcControllerBase)
    controller._mac_virtual_hid_lock = threading.Lock()
    controller._mac_virtual_hid_mouse = mouse
    controller._mac_virtual_hid_closed = False
    controller._touch_held = True
    controller.btn_controller = SimpleNamespace(reset=lambda: events.append('reset'))
    controller.screenshot_controller = SimpleNamespace(cleanup=lambda: events.append('cleanup'))
    monkeypatch.setattr(pc_controller_base.sys, 'platform', 'darwin')
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', lambda: pytest.fail('unexpected spawn'))
    controller.preflight_input()
    controller.cleanup_after_app_shutdown()
    assert events == ['ready', 'reset', 'close', 'cleanup']
    with pytest.raises(RuntimeError, match='shutting down'):
        controller._get_mac_virtual_hid_mouse()


def test_preflighted_helper_loss_does_not_spawn_after_privilege_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    running = [True]
    mouse = SimpleNamespace(is_running=lambda: running[0], require_input_ready=lambda: None)
    controller = object.__new__(pc_controller_base.PcControllerBase)
    controller._mac_virtual_hid_lock = threading.Lock()
    controller._mac_virtual_hid_mouse = mouse
    controller._mac_virtual_hid_closed = False
    monkeypatch.setattr(pc_controller_base.sys, 'platform', 'darwin')
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', lambda: pytest.fail('unexpected spawn'))
    controller.preflight_input()
    assert controller._get_mac_virtual_hid_mouse() is mouse
    running[0] = False
    with pytest.raises(RuntimeError, match='preflighted'):
        controller._get_mac_virtual_hid_mouse()


def test_controller_settlement_real_runtime_sink(tmp_path):
    import os
    from pathlib import Path

    source = Path(__file__).resolve().parents[1]
    script = r'''
import io
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import threading

from one_dragon.utils import os_utils
source = Path(os.environ['REVIEW_EXPORT']).resolve()
assert Path(os_utils.__file__).resolve().is_relative_to(source/'src')
os_utils.set_work_dir(Path.cwd())
from one_dragon.utils.log_utils import get_logger
from one_dragon.base.controller import macos_vhid as v, pc_controller_base as pc
from one_dragon.base.geometry.point import Point
from one_dragon.base.operation.run_input_admission import RunInputAdmission

logger=get_logger()
assert logger.name=='OneDragon' and logger.level==logging.INFO and not logger.propagate
assert any(getattr(handler,'baseFilename',None)==str(Path.cwd()/'.log/log.txt') for handler in logger.handlers)
assert pc.log is logger
if hasattr(v,'log'): assert v.log is logger
path=Path.cwd().resolve()/".log"/"log.txt"

def observed(start):
    for handler in logger.handlers:
        handler.flush()
    return path.read_bytes()[start:].decode()

def emit_result(label, facts, markers=()):
    names=('helper_missing','spawn_failure','native_error','sudo_auth_rejected','sudo_exec_failure_signature',
           'unexpected_reply','ready','poll','quit_attempt','quit_flushed','closed_reply','wait_timeout',
           'reaped','closure_confirmed','pipes_closed','unconfirmed','eof','eof_poll')
    categories=' '.join(name for name in names if f'outcome={name} ' in facts)
    found=[int(marker in facts) for marker in markers]
    print(label, 'classified=',categories or 'none', 'markers_logged=',found,
          'generic_startup=', 'HID startup failed' in facts,
          'generic_teardown=', 'Startup helper teardown is unconfirmed' in facts,
          'click_helper_hint=', 'see classified helper diagnostics' in facts)

class Pipe(io.StringIO):
    def __init__(self,calls):
        super().__init__()
        self.calls=calls
    def write(self,text):
        self.calls.append('write')
        return super().write(text)
    def flush(self):
        self.calls.append('flush')
        return super().flush()
    def close(self):
        if not self.closed: self.calls.append('pipe_close')
        return super().close()

def fake_proc(calls, status, wait_result):
    def poll():
        calls.append('poll')
        return status
    def wait(*,timeout):
        calls.append('wait')
        if isinstance(wait_result,Exception): raise wait_result
        return wait_result
    return SimpleNamespace(pid=4321,stdin=Pipe(calls),stdout=Pipe(calls),poll=poll,wait=wait)

def new_controller():
    c=object.__new__(pc.PcControllerBase)
    c._mac_virtual_hid_lock=threading.Lock()
    c._managed_run_input=None
    c._mac_virtual_hid_mouse=None
    c.btn_controller=SimpleNamespace(reset=lambda:None)
    c.screenshot_controller=SimpleNamespace(cleanup=lambda:None)
    c.game_win=SimpleNamespace(game2win_pos=lambda p:p,is_win_active=True)
    return c

calls=[]
initial=path.stat().st_size if path.exists() else 0
c=new_controller()
with patch.object(v.Path,'is_file',return_value=False),patch.object(v.subprocess,'Popen',side_effect=AssertionError('fixture attempted spawn')):
    assert not c.init_before_context_run()
emit_result('missing-before-spawn',observed(initial),('vhid-click-client',))

for label,reply,status in (
    ('constructor-failure','ERROR SYNTHETIC_FIRST_REPLY',7),
    ('constructor-auth','sudo: a password is required SYNTHETIC_AUTH_REPLY',7),
    ('constructor-exec','sudo: unable to execute SYNTHETIC_EXEC_REPLY',7),
):
    initial=path.stat().st_size if path.exists() else 0
    calls=[]
    def guard(): calls.append('guard')
    def spawn(*a,**k):
        calls.append('spawn')
        return fake_proc(calls,status,0)
    with patch.object(v.Path,'is_file',return_value=True),patch.object(v,'guard_bound_native_write',side_effect=guard),patch.object(v,'pending_start_resources',return_value=object()),patch.object(v.subprocess,'Popen',side_effect=spawn),patch.object(v.MacVirtualHIDMouse,'_read_line',return_value=reply):
        c=new_controller()
        assert not c.init_before_context_run()
        assert c._publication_quarantined and c._shutdown_failed
        assert c._mac_virtual_hid_mouse._process.pid==4321
        assert calls==['guard','spawn','poll','poll']
    facts=observed(initial)
    emit_result(label,facts,(reply.split()[-1],))
    if hasattr(v,'log'):
        assert 'pid=4321' in facts and 'outcome=unconfirmed' in facts and reply.split()[-1] not in facts

for mode in ('bad-reply','wait-timeout','nonzero','clean'):
    calls=[]
    initial=path.stat().st_size if path.exists() else 0
    marker='SYNTHETIC_ABORT_CLOSE'
    wait_result={'wait-timeout':v.subprocess.TimeoutExpired('fake',5,output=marker),'nonzero':7}.get(mode,0)
    process=fake_proc(calls,None,wait_result)
    replies=['READY', 'ERROR '+marker if mode=='bad-reply' else 'CLOSED']
    def guard(): calls.append('guard')
    def read(self,timeout):
        calls.append('read')
        return replies.pop(0)
    with patch.object(v.Path,'is_file',return_value=True),patch.object(v,'guard_bound_native_write',side_effect=guard),patch.object(v.subprocess,'Popen',return_value=process),patch.object(v.MacVirtualHIDMouse,'_read_line',read):
        helper=v.MacVirtualHIDMouse()
        c=new_controller()
        token=object()
        c._startup_helper=(token,helper)
        c._mac_virtual_hid_mouse=helper
        callback=[]
        c.on_shutdown_complete(callback.append)
        c._settle_startup_helper(token,helper,False)
    if mode!='clean':
        assert c._publication_quarantined and c._mac_virtual_hid_mouse is helper and callback==[False]
    else:
        assert c._mac_virtual_hid_mouse is None
    facts=observed(initial)
    emit_result('post-ready-abort-'+mode,facts,(marker,))
    if hasattr(v,'log'):
        print('post-ready-abort-'+mode,'buffered=',[x[1] for x in helper._diagnostic_facts])
    print('post-ready-abort-'+mode,'native_order=',calls)

for label,win,alt in (('mac-click-alt',False,True),('windows-click',True,False)):
    initial=path.stat().st_size if path.exists() else 0
    c=new_controller()
    def fail_click(*args,**kwargs): raise RuntimeError('SYNTHETIC_CLICK_MAIN')
    def fail_alt(*args,**kwargs): raise RuntimeError('SYNTHETIC_CLICK_ALT_CLEANUP')
    h=SimpleNamespace(modifier_down=lambda *_:None,nudge_cursor=fail_click,modifier_up=fail_alt)
    with patch.object(c,'_get_mac_virtual_hid_mouse',return_value=h),patch.object(c,'_move_cursor_owned'),patch.object(pc.time,'sleep'),patch.object(pc,'win_click',fail_click),patch.object(pc.sys,'platform','win32' if win else 'darwin'):
        assert not c._foreground_click(Point(4,8),pc_alt=alt)
    emit_result(label,observed(initial),('SYNTHETIC_CLICK_MAIN','SYNTHETIC_CLICK_ALT_CLEANUP'))

initial=path.stat().st_size if path.exists() else 0
calls=[]
process=fake_proc(calls,None,0)
with patch.object(v.Path,'is_file',return_value=True),patch.object(v,'guard_bound_native_write'),patch.object(v.subprocess,'Popen',return_value=process),patch.object(v.MacVirtualHIDMouse,'_read_line',side_effect=['READY','ERROR SYNTHETIC_DETACH_REPLY']):
    helper=v.MacVirtualHIDMouse()
    c=new_controller()
    c._mac_virtual_hid_mouse=helper
    owner=RunInputAdmission()
    token=owner.reserve_launch()
    c.register_run_input(owner,token)
    assert c.cleanup_after_app_shutdown() is False
    assert c.detach_run_input(owner,token,pending=True)
    assert c._shutdown_failed and c._shutdown_helper is helper
emit_result('detached-shutdown',observed(initial),('SYNTHETIC_DETACH_REPLY',))

from one_dragon.base.operation.run_input_admission import RunInputRejected, bind_pending_start_guard
initial=path.stat().st_size
calls=[]
checks=[]
marker='SYNTHETIC_REAL_GUARD_CLOSE'
process=fake_proc(calls,None,7)
def pending_guard():
    checks.append(True)
    if len(checks)==3:
        raise RunInputRejected('synthetic late guarded admission refusal')
c=new_controller()
c.init_game_win=lambda: (_ for _ in ()).throw(AssertionError('window init unexpectedly reached'))
with patch.object(v.Path,'is_file',return_value=True),patch.object(v.subprocess,'Popen',return_value=process),patch.object(v.MacVirtualHIDMouse,'_read_line',side_effect=['READY','CLOSED']):
    try:
        with bind_pending_start_guard(pending_guard):
            c.init_before_context_run()
    except RunInputRejected as exc:
        assert 'late guarded admission refusal' in str(exc)
    else:
        raise AssertionError('later admission was not refused')
assert len(checks)==3 and c._shutdown_failed and c._publication_quarantined
assert c._startup_helper[1] is c._mac_virtual_hid_mouse and c._mac_virtual_hid_mouse._process is process
assert calls.count('poll')==calls.count('wait')==calls.count('write')==1
emit_result('actual-controller-late-guard-then-exit-seven',observed(initial))
if hasattr(v,'log'):
    print('actual-controller-late-guard-then-exit-seven','buffered=',[x[1] for x in c._mac_virtual_hid_mouse._diagnostic_facts])

initial=path.stat().st_size
calls=[]
process=fake_proc(calls,9,0)
rd,wr=os.pipe()
os.close(wr)
process.stdout=os.fdopen(rd,'rb')
try:
    with patch.object(v.Path,'is_file',return_value=True),patch.object(v,'guard_bound_native_write'),patch.object(v,'pending_start_resources',return_value=object()),patch.object(v.subprocess,'Popen',return_value=process):
        assert not new_controller().init_before_context_run()
finally:
    process.stdout.close()
emit_result('real-fake-pipe-eof',observed(initial))
assert calls.count('poll')==3 and 'wait' not in calls
'''
    env = dict(os.environ, REVIEW_EXPORT=str(source), PYTHONPATH=str(source / 'src') + os.pathsep + str(source / 'tests'))
    result = subprocess.run([sys.executable, '-c', script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45, check=True)
    facts = (tmp_path / '.log' / 'log.txt').read_text()
    for outcome in ('closure_reply_rejected', 'wait_timeout', 'nonzero_exit'):
        assert 'phase=cleanup_failure outcome=' + outcome in facts
    assert 'phase=admission outcome=not_admitted' in facts
    for line in result.stdout.splitlines():
        if 'markers_logged=' in line and not line.startswith('windows-click'):
            assert '[1' not in line and ', 1' not in line
        if 'buffered=' in line:
            assert line.endswith('[]')
        if line.startswith('windows-click'):
            assert 'click_helper_hint= False' in line
    (tmp_path / 'reproduction-summary.txt').write_text(result.stdout)


@pytest.mark.parametrize('mode', ['normal', 'bad', 'nonzero', 'timeout'])
def test_close_logging_failure_preserves_outcome(helper, monkeypatch, mode):
    from time import monotonic

    from one_dragon.base.controller import macos_vhid as module

    mouse = helper(mode)
    mouse._diagnostic_started = monotonic()
    mouse._diagnostic_facts = []
    lock_states = []
    def broken_sink(*args, **kwargs):
        lock_states.append(mouse._lock.locked())
        raise OSError('SENTINEL_SINK_FAILURE')
    monkeypatch.setattr(module.log, 'info', broken_sink)
    if mode == 'normal':
        mouse.close()
        mouse.close()
        assert mouse._closed
    else:
        with pytest.raises((RuntimeError, TimeoutError)) as caught:
            mouse.close()
        assert 'SENTINEL_SINK_FAILURE' not in str(caught.value)
    assert lock_states and not any(lock_states)
    assert mouse._diagnostic_facts == []
