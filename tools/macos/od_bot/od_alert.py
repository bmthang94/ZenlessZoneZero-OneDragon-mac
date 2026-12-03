"""创建一条马上到点的 Apple 提醒事项，用来在 Mac 和 iPhone 上弹出提醒。

标题和正文通过参数传给 AppleScript，不拼进脚本文本，避免特殊字符出问题。
"""
import argparse
import subprocess
import sys

APPLESCRIPT: str = '''
on run argv
    set theTitle to item 1 of argv
    set theBody to item 2 of argv
    set delaySeconds to (item 3 of argv) as integer
    tell application "Reminders"
        set theReminder to make new reminder with properties {name:theTitle, body:theBody, remind me date:((current date) + delaySeconds)}
        return id of theReminder
    end tell
end run
'''

CLEAR_APPLESCRIPT: str = '''
on run argv
    tell application "Reminders"
        repeat with p in argv
            delete (every reminder whose name starts with (p as text))
        end repeat
    end tell
end run
'''

DELETE_APPLESCRIPT: str = '''
on run argv
    tell application "Reminders"
        delete (first reminder whose id is (item 1 of argv))
    end tell
end run
'''


def run_osascript(script: str, *args: str, timeout: int = 60) -> str:
    """执行 AppleScript，失败时抛出带原因的异常"""
    proc = subprocess.run(
        ['/usr/bin/osascript', '-e', script, *args],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f'osascript 退出码 {proc.returncode}')
    return proc.stdout.strip()


def create_reminder(title: str, body: str, delay_seconds: int = 3) -> str:
    """创建提醒事项并返回它的 id"""
    return run_osascript(APPLESCRIPT, title, body, str(delay_seconds))


def delete_reminder(reminder_id: str) -> None:
    run_osascript(DELETE_APPLESCRIPT, reminder_id)


def clear_reminders(*name_prefixes: str) -> None:
    """删除所有名字以给定前缀开头的提醒事项，不论是否已完成，不留历史"""
    run_osascript(CLEAR_APPLESCRIPT, *name_prefixes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='创建 Apple 提醒事项')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p_create = sub.add_parser('create')
    p_create.add_argument('--title', required=True)
    p_create.add_argument('--body', default='')
    p_create.add_argument('--delay', type=int, default=3, help='几秒后提醒')
    p_delete = sub.add_parser('delete')
    p_delete.add_argument('reminder_id')
    p_clear = sub.add_parser('clear')
    p_clear.add_argument('prefixes', nargs='+')
    args = parser.parse_args(argv)
    try:
        if args.cmd == 'create':
            print(create_reminder(args.title, args.body, args.delay))
        elif args.cmd == 'clear':
            clear_reminders(*args.prefixes)
        else:
            delete_reminder(args.reminder_id)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f'失败: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
