#!/usr/bin/env python3
"""Notify one Orca recipient after local interactive sudo authentication."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX_AGE = 3600
TARGET = re.compile(r'(?:orca_session_id:[0-9a-f-]{36}|term_[A-Za-z0-9_-]+|dispatch:[A-Za-z0-9_-]+)\Z')


def prepare(target: str) -> Path:
    if not TARGET.fullmatch(target):
        raise ValueError('Invalid exact Orca recipient')
    directory = Path(tempfile.mkdtemp(prefix='zzz-sudo-resume-'))
    (directory / 'request.json').write_text(json.dumps({'target': target, 'created': time.time()}))
    return directory


def cancel(directory: Path) -> None:
    (directory / 'cancelled').touch(exist_ok=True)


def claim(directory: Path) -> dict:
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ValueError('Request directory must be private and owned by the current user')
    request = json.loads((directory / 'request.json').read_text())
    age = time.time() - request['created']
    if not TARGET.fullmatch(request['target']) or age < 0 or age > MAX_AGE:
        raise ValueError('Invalid or expired request')
    if (directory / 'cancelled').exists():
        raise ValueError('Request cancelled')
    try:
        (directory / 'claimed').mkdir()
    except FileExistsError as exc:
        raise ValueError('Request already claimed; do not repeat it') from exc
    return request


def preflight() -> tuple[str, str]:
    if sys.platform != 'darwin' or os.geteuid() == 0:
        raise ValueError('Run as the local macOS user in a visible interactive terminal')
    try:
        if (not all(os.isatty(fd) for fd in (0, 1, 2))
                or len({os.ttyname(fd) for fd in (0, 1, 2)}) != 1
                or os.tcgetpgrp(0) != os.getpgrp()):
            raise ValueError('Run in the foreground of one interactive terminal')
    except OSError as exc:
        raise ValueError('Could not verify the interactive terminal') from exc
    sender = os.environ.get('ORCA_TERMINAL_HANDLE', '')
    pane = os.environ.get('ORCA_PANE_KEY', '')
    tab = os.environ.get('ORCA_TAB_ID', '')
    if not re.fullmatch(r'term_[A-Za-z0-9_-]+', sender) or not tab or not pane.startswith(f'{tab}:'):
        raise ValueError('Missing or invalid Orca shell identity')
    if any(os.environ.get(name) for name in (
        'ORCA_AGENT_SESSION_ID', 'ORCA_AGENT_SESSION_SPAWN_TOKEN', 'ORCA_STRUCTURED_SESSION'
    )):
        raise ValueError('Conflicting Orca agent session identity; use an ordinary shell')
    command = os.environ.get('ORCA_CLI_COMMAND') or 'orca'
    checked = subprocess.run([command, 'terminal', 'show', '--terminal', sender,
                              '--environment', 'local', '--json'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if checked.returncode:
        raise ValueError('Orca did not recognize the local sender terminal')
    return command, sender


def run(directory: Path) -> int:
    command, sender = preflight()
    request = claim(directory)
    try:
        result = subprocess.run(['/usr/bin/sudo', '-v'], check=False).returncode
    except KeyboardInterrupt:
        result = 130
    if (directory / 'cancelled').exists() or time.time() - request['created'] > MAX_AGE:
        print('Request cancelled or expired; no message sent.', file=sys.stderr)
        return 1
    outcome = 'succeeded' if result == 0 else f'failed or cancelled (exit {result})'
    body = (f'Sudo authentication {outcome}. Request: {directory.name}. '
            'This is only an authentication result. Verify the current session, task, authorization, '
            'desktop ownership, processes and HID readiness before continuing. '
            'Do not start the game or send input based on this message alone.')
    sent = subprocess.run([command, 'orchestration', 'send', '--environment', 'local',
                           '--from', sender, '--to', request['target'],
                           '--type', 'handoff', '--subject', 'Sudo authentication result',
                           '--body', body, '--json'], check=False)
    if sent.returncode:
        print('Delivery failed or is uncertain. Follow the Orca receipt; do not resend as a new request.', file=sys.stderr)
        return 1
    return 0 if result == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='action', required=True)
    create = sub.add_parser('prepare')
    create.add_argument('--target', required=True)
    for action in ('run', 'cancel'):
        cmd = sub.add_parser(action)
        cmd.add_argument('request', type=Path)
    args = parser.parse_args()
    try:
        if args.action == 'prepare':
            print(prepare(args.target))
            return 0
        if args.action == 'cancel':
            cancel(args.request)
            return 0
        return run(args.request)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f'Request failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
