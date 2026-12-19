import os
import sys
from pathlib import Path

import pytest
from one_dragon.base.operation.guarded_process import spawn_guarded_processes


def test_common_parent_gives_each_fake_child_one_endpoint(tmp_path: Path) -> None:
    gui = tmp_path/'gui.py'; watch = tmp_path/'watch.py'
    gui.write_text("import os,socket\ns=socket.socket(fileno=int(os.environ['OD_REMIELLE_CHANNEL_FD']))\ns.sendall(f'{os.getpid()}\\n'.encode())\nassert s.recv(1)==b'y'\n", encoding='utf-8')
    watch.write_text("import os,socket\ns=socket.socket(fileno=int(os.environ['OD_REMIELLE_WATCH_CHANNEL_FD']))\nassert int(s.recv(32))==int(os.environ['OD_REMIELLE_GUI_PID'])\ns.sendall(b'y')\n", encoding='utf-8')
    procs = spawn_guarded_processes([sys.executable, str(gui)], [sys.executable, str(watch)], os.environ)
    try:
        assert procs.gui.wait(timeout=3) == 0
        assert procs.watcher.wait(timeout=3) == 0
    finally:
        for proc in (procs.gui, procs.watcher):
            if proc.poll() is None: proc.terminate(); proc.wait(timeout=3)


def test_gui_wrapper_is_rejected_before_spawn() -> None:
    with pytest.raises(ValueError, match='interpreter directly'):
        spawn_guarded_processes(['/usr/bin/env', 'python'], [sys.executable], os.environ)


def test_watcher_exit_is_visible_as_eof_to_gui(tmp_path: Path) -> None:
    gui = tmp_path / 'gui_eof.py'; watch = tmp_path / 'watch_exit.py'
    gui.write_text("import os,socket\ns=socket.socket(fileno=int(os.environ['OD_REMIELLE_CHANNEL_FD']))\ns.settimeout(2)\nassert s.recv(1)==b''\n", encoding='utf-8')
    watch.write_text("import os\nos.close(int(os.environ['OD_REMIELLE_WATCH_CHANNEL_FD']))\n", encoding='utf-8')
    procs = spawn_guarded_processes([sys.executable, str(gui)], [sys.executable, str(watch)], os.environ)
    try:
        assert procs.gui.wait(timeout=3) == 0
        assert procs.watcher.wait(timeout=3) == 0
    finally:
        for proc in (procs.gui, procs.watcher):
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=3)


def test_repeated_spawns_keep_one_socket_per_child_and_no_parent_fd_leak(tmp_path: Path) -> None:
    script = tmp_path / 'child.py'
    script.write_text('''import os,socket,stat
socket_count=0
for name in os.listdir('/dev/fd'):
 try: socket_count+=stat.S_ISSOCK(os.fstat(int(name)).st_mode)
 except OSError: pass
assert socket_count==1
key='OD_REMIELLE_CHANNEL_FD' if 'OD_REMIELLE_CHANNEL_FD' in os.environ else 'OD_REMIELLE_WATCH_CHANNEL_FD'
s=socket.socket(fileno=int(os.environ[key]))
if key=='OD_REMIELLE_CHANNEL_FD':
 s.sendall(b'x'); assert s.recv(1)==b''
else:
 assert s.recv(1)==b'x'
s.close()
''', encoding='utf-8')
    before = len(os.listdir('/dev/fd'))
    for _ in range(3):
        command = [sys.executable, str(script)]
        processes = spawn_guarded_processes(command, command, os.environ)
        try:
            assert processes.gui.wait(timeout=3) == 0
            assert processes.watcher.wait(timeout=3) == 0
        finally:
            for process in (processes.gui, processes.watcher):
                if process.stdin is not None:
                    process.stdin.close()
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=3)
    assert len(os.listdir('/dev/fd')) == before
