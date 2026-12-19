"""Start the opt-in GUI and its watcher with one private socketpair."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class GuardedProcesses:
    gui: subprocess.Popen
    watcher: subprocess.Popen


def spawn_guarded_processes(gui_command: Sequence[str], watcher_command: Sequence[str],
                            environment: Mapping[str, str]) -> GuardedProcesses:
    """Pass each endpoint only to its owner and pin the directly spawned GUI PID."""
    if not gui_command or os.path.realpath(gui_command[0]) != os.path.realpath(sys.executable):
        raise ValueError('Managed GUI must use the current interpreter directly')
    gui_end, watcher_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    gui: subprocess.Popen | None = None
    try:
        gui_env = dict(environment)
        gui_env.pop('OD_REMIELLE_WATCH_CHANNEL_FD', None)
        gui_env.pop('OD_REMIELLE_GUI_PID', None)
        gui_env['OD_REMIELLE_CHANNEL_FD'] = str(gui_end.fileno())
        gui = subprocess.Popen(gui_command, env=gui_env, pass_fds=(gui_end.fileno(),), close_fds=True)
        watch_env = dict(environment)
        watch_env.pop('OD_REMIELLE_CHANNEL_FD', None)
        watch_env['OD_REMIELLE_WATCH_CHANNEL_FD'] = str(watcher_end.fileno())
        watch_env['OD_REMIELLE_GUI_PID'] = str(gui.pid)
        watcher = subprocess.Popen(watcher_command, env=watch_env, pass_fds=(watcher_end.fileno(),),
                                   close_fds=True, stdin=subprocess.PIPE, start_new_session=True)
        return GuardedProcesses(gui, watcher)
    except BaseException:
        if gui is not None:
            gui.terminate()
            try:
                gui.wait(timeout=3)
            except subprocess.TimeoutExpired:
                gui.kill()
                gui.wait()
        raise
    finally:
        gui_end.close()
        watcher_end.close()
