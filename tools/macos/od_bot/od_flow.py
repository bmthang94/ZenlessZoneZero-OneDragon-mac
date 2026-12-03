"""每日一条龙机器人流程：询问、回答处理、运行结束后的收尾与下次排程。

由 ZZZ Gamer 机器人在询问和回答两个回合里调用，也由 run_od_headless.sh 在运行结束时调用。
"""
import argparse
import contextlib
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import od_alert
import od_energy
import od_report

PROJECT_DIR: Path = od_energy.PROJECT_DIR
BOT_NAME: str = 'ZZZ Gamer'
FLOW_PATH: Path = od_energy.STATE_PATH.with_name('flow.json')
PYTHON: Path = PROJECT_DIR / '.venv' / 'bin' / 'python'
FLOW_SCRIPT: Path = Path(__file__).resolve()
RUN_SCRIPT: Path = FLOW_SCRIPT.with_name('run_od_headless.sh')
WORKTREE_SELECTOR: str = f'path:{PROJECT_DIR}'

MAX_ASK_ATTEMPTS: int = 3
RETRY_INTERVAL: timedelta = timedelta(hours=2)
BACKSTOP_MIN_AGE: timedelta = timedelta(hours=26)
MIN_LEAD_TIME: timedelta = timedelta(seconds=20)
RUN_STALE_AFTER: timedelta = timedelta(hours=6)
PASSWORD_NUDGE_SECONDS: int = 300

TERMINAL_TITLE: str = 'OD bot'
REMINDER_PREFIX: str = 'ZZZ'
ASK_TITLE: str = 'ZZZ: Run daily OD?'
PASSWORD_TITLE: str = 'ZZZ: enter your password'
REPORT_DELAY: timedelta = timedelta(seconds=30)
RUN_WINDOW_FALLBACK: timedelta = timedelta(hours=12)

ASK_PROMPT: str = (
    f'The daily OD ask is due. Run `{PYTHON} {FLOW_SCRIPT} ask` and read its JSON. '
    'If action is "ask", post its "text" as your only message and stop. '
    'Otherwise reply with one short line saying what happened.'
)
REPORT_PROMPT: str = (
    f'A daily OD run just ended. Run `{PYTHON} {FLOW_SCRIPT} report` and read its JSON. '
    'If action is "report", post its "text" word for word as your only message and stop. '
    'Otherwise reply with one short line saying what happened.'
)


@dataclass
class FlowState:
    attempt: int = 0
    answered: bool = False
    ask_id: str = ''
    nag_id: str = ''
    running_since: str = ''
    dry_run: bool = False
    report_id: str = ''
    last_report: str = ''

    @classmethod
    def load(cls, path: Path | None = None) -> 'FlowState':
        path = path or FLOW_PATH
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding='utf-8'))
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def save(self, path: Path | None = None) -> None:
        path = path or FLOW_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.__dict__, ensure_ascii=False, indent=2), encoding='utf-8')


def notify(title: str, body: str, delay_seconds: int = 3) -> None:
    """创建提醒事项；提醒失败不应影响提问和运行，只在标准错误输出里记一笔"""
    try:
        od_alert.create_reminder(title, body, delay_seconds)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f'提醒事项创建失败: {e}', file=sys.stderr)


def clear_notifications(*prefixes: str) -> None:
    """删除已经过时的提醒事项；失败只记一笔"""
    try:
        od_alert.clear_reminders(*prefixes)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f'提醒事项清理失败: {e}', file=sys.stderr)


def orca(*args: str) -> dict:
    """调用 orca 命令行并返回解析后的 JSON，失败时抛出带原因的异常"""
    proc = subprocess.run(['orca', *args, '--json'], capture_output=True, text=True, timeout=120, check=False)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f'orca {args[0]} 输出无法解析: {proc.stdout[:200]} {proc.stderr[:200]}') from None
    if not data.get('ok'):
        raise RuntimeError(f"orca {' '.join(args[:2])} 失败: {data.get('error')}")
    return data


def now() -> datetime:
    return datetime.now().replace(microsecond=0)


def iso_with_offset(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec='seconds')


def remove_automation(automation_id: str) -> None:
    """删除自动化；一次性自动化触发后会自删，找不到属于正常情况"""
    if not automation_id:
        return
    with contextlib.suppress(RuntimeError):
        orca('automations', 'remove', automation_id)


def create_once(name: str, when: datetime, prompt: str) -> str:
    when = max(when, now() + MIN_LEAD_TIME)
    data = orca(
        'automations', 'create', '--name', name, '--bot', BOT_NAME, '--once',
        '--by', iso_with_offset(when), '--runs-in', 'chat', '--results-to', 'chat', '--prompt', prompt,
    )
    return data['result']['automation']['id']


def arm_ask(flow: FlowState, when: datetime, dry_run: bool = False) -> None:
    """安排下一次询问，并清掉旧的询问和催问"""
    remove_automation(flow.ask_id)
    remove_automation(flow.nag_id)
    flow.ask_id = create_once('Daily OD ask', when, ASK_PROMPT)
    flow.nag_id = ''
    flow.attempt = 0
    flow.answered = False
    flow.running_since = ''
    flow.dry_run = dry_run
    flow.save()


def commit_plan(plan: od_energy.Plan) -> None:
    state = od_energy.load_state(od_energy.STATE_PATH)
    state['scheduled_for'] = plan.ask_at.strftime(od_energy.TIME_FORMAT)
    state['based_on_at'] = plan.reading.at.strftime(od_energy.TIME_FORMAT) if plan.reading else ''
    od_energy.save_state(od_energy.STATE_PATH, state)


def current_plan() -> od_energy.Plan:
    state = od_energy.load_state(od_energy.STATE_PATH)
    current = now()
    reading = od_energy.find_last_reading(od_energy.LOG_DIR, current)
    return od_energy.plan_next(reading, od_energy.parse_time(state.get('last_run_at')), current)


def cmd_ask(fresh: bool = False) -> dict:
    flow = FlowState.load()
    if fresh:
        flow.attempt = 0
    if flow.answered and run_in_progress(flow, now()):
        return {'action': 'none', 'text': '', 'note': 'already answered'}
    flow.answered = False
    state = od_energy.load_state(od_energy.STATE_PATH)
    reading = od_energy.find_last_reading(od_energy.LOG_DIR, now())
    if flow.attempt == 0 and od_energy.has_newer_reading(reading, od_energy.parse_time(state.get('based_on_at'))):
        plan = current_plan()
        commit_plan(plan)
        arm_ask(flow, plan.ask_at, dry_run=flow.dry_run)
        return {'action': 'rescheduled', 'text': '', 'ask_at': plan.ask_at.strftime(od_energy.TIME_FORMAT)}
    flow.attempt += 1
    clear_notifications(REMINDER_PREFIX)
    notify(ASK_TITLE, 'Answer in the Orca chat with ZZZ Gamer.')
    remove_automation(flow.nag_id)
    flow.nag_id = ''
    if flow.attempt < MAX_ASK_ATTEMPTS:
        retry_at = od_energy.apply_quiet_hours(now() + RETRY_INTERVAL)
        flow.nag_id = create_once('Daily OD ask retry', retry_at, ASK_PROMPT)
    flow.save()
    text = 'Run daily OD? Reply "yes", or "not yet" with your estimate of the time left until energy is full (for example "not yet, 5h 30m").'
    return {'action': 'ask', 'attempt': flow.attempt, 'text': text}


def cmd_later(hours: float) -> dict:
    flow = FlowState.load()
    clear_notifications(REMINDER_PREFIX)
    remove_automation(flow.nag_id)
    ask_at = od_energy.schedule_from_hours(hours, now())
    state = od_energy.load_state(od_energy.STATE_PATH)
    state['scheduled_for'] = ask_at.strftime(od_energy.TIME_FORMAT)
    od_energy.save_state(od_energy.STATE_PATH, state)
    arm_ask(flow, ask_at, dry_run=flow.dry_run)
    return {'action': 'later', 'ask_at': ask_at.strftime(od_energy.TIME_FORMAT)}


def cmd_schedule(at: datetime | None = None, dry_run: bool = False) -> dict:
    """按日志推算并安排下一次询问，用于首次部署或手动重排；指定 at 时只用于演练"""
    flow = FlowState.load()
    plan = current_plan()
    if at is None:
        commit_plan(plan)
    arm_ask(flow, at or plan.ask_at, dry_run=dry_run)
    return {'action': 'scheduled', 'ask_at': (at or plan.ask_at).strftime(od_energy.TIME_FORMAT), 'reason': plan.reason, 'dry_run': dry_run}


def cmd_yes(dry_run: bool = False) -> dict:
    flow = FlowState.load()
    dry_run = dry_run or flow.dry_run
    remove_automation(flow.nag_id)
    flow.nag_id = ''
    flow.answered = True
    flow.running_since = now().strftime(od_energy.TIME_FORMAT)
    flow.save()
    data = orca(
        'terminal', 'create', '--worktree', WORKTREE_SELECTOR, '--title', TERMINAL_TITLE,
        '--command', f'{"OD_BOT_DRY_RUN=1 " if dry_run else ""}/bin/bash {RUN_SCRIPT}', '--focus',
    )
    marked = orca('worktree', 'set', '--worktree', WORKTREE_SELECTOR, '--unread')
    clear_notifications(ASK_TITLE)
    notify(PASSWORD_TITLE, 'Type the sudo password in the "OD bot" terminal in Orca.', PASSWORD_NUDGE_SECONDS)
    workspace = marked.get('result', {}).get('worktree', {}).get('displayName') or 'main'
    message = (
        f'Started{" (dry run)" if dry_run else ""}. Enter your sudo password in the "{TERMINAL_TITLE}" terminal tab, '
        f'in the "{workspace}" workspace of the {PROJECT_DIR.name} project in Orca.'
    )
    return {'action': 'started', 'terminal': data['result']['terminal']['handle'], 'message': message}


def cmd_done(exit_code: int, dry_run: bool = False) -> dict:
    flow = FlowState.load()
    current = now()
    started_at = od_energy.parse_time(flow.running_since) or current - RUN_WINDOW_FALLBACK
    if not dry_run:
        state = od_energy.load_state(od_energy.STATE_PATH)
        state['last_run_at'] = current.strftime(od_energy.TIME_FORMAT)
        od_energy.save_state(od_energy.STATE_PATH, state)
    plan = current_plan()
    commit_plan(plan)
    report = None if dry_run else od_report.collect(started_at)
    text = od_report.format_message(report, exit_code, plan.ask_at, dry_run)
    remove_automation(flow.report_id)
    arm_ask(flow, plan.ask_at)
    flow.last_report = text
    flow.report_id = create_once('Daily OD report', current + REPORT_DELAY, REPORT_PROMPT)
    flow.save()
    if exit_code != 0:
        status = f'FAILED (exit {exit_code})'
    else:
        status = 'needs attention' if report and report.has_problem else 'finished'
    prefix = 'ZZZ (dry run)' if dry_run else 'ZZZ'
    clear_notifications(REMINDER_PREFIX)
    notify(f'{prefix}: daily OD {status}', text)
    return {
        'action': 'done', 'exit_code': exit_code, 'next_ask_at': plan.ask_at.strftime(od_energy.TIME_FORMAT),
        'failed': report.failed if report else [], 'not_completed': (report.interrupted + report.not_run) if report else [],
        'text': text,
    }


def cmd_report() -> dict:
    """把上一次运行的结果文字交给机器人发到聊天；发过一次就清空，避免重复"""
    flow = FlowState.load()
    if not flow.last_report:
        return {'action': 'none', 'text': ''}
    text, flow.last_report, flow.report_id = flow.last_report, '', ''
    flow.save()
    return {'action': 'report', 'text': text}


def cmd_password_timeout() -> dict:
    flow = FlowState.load()
    retry_at = od_energy.apply_quiet_hours(now() + RETRY_INTERVAL)
    arm_ask(flow, retry_at, dry_run=flow.dry_run)
    clear_notifications(REMINDER_PREFIX)
    notify('ZZZ: password not entered', f'Run cancelled. I will ask again at {retry_at.strftime(od_energy.TIME_FORMAT)}.')
    return {'action': 'password-timeout', 'ask_at': retry_at.strftime(od_energy.TIME_FORMAT)}


def cmd_password_ok() -> dict:
    clear_notifications(PASSWORD_TITLE)
    return {'action': 'password-ok'}


def automation_exists(automation_id: str) -> bool:
    if not automation_id:
        return False
    try:
        orca('automations', 'show', automation_id)
    except RuntimeError:
        return False
    return True


def run_in_progress(flow: FlowState, current: datetime) -> bool:
    """用户答过 yes 后 6 小时内视为运行仍在进行；超过则认为运行已中断"""
    running_since = od_energy.parse_time(flow.running_since)
    return running_since is not None and current - running_since < RUN_STALE_AFTER


def backstop_needed(flow: FlowState, last_run_at: datetime | None, current: datetime, ask_exists: bool, nag_exists: bool) -> bool:
    """没有待发的询问或催问、没有正在进行的运行，且距上次运行超过 26 小时，才需要后备触发"""
    if ask_exists or nag_exists or run_in_progress(flow, current):
        return False
    return last_run_at is None or current - last_run_at > BACKSTOP_MIN_AGE


def cmd_backstop_check() -> int:
    flow = FlowState.load()
    state = od_energy.load_state(od_energy.STATE_PATH)
    needed = backstop_needed(
        flow, od_energy.parse_time(state.get('last_run_at')), now(),
        automation_exists(flow.ask_id), automation_exists(flow.nag_id),
    )
    return 0 if needed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='每日一条龙机器人流程')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p_ask = sub.add_parser('ask')
    p_ask.add_argument('--fresh', action='store_true', help='重置催问次数，后备触发用')
    p_schedule = sub.add_parser('schedule')
    p_schedule.add_argument('--at', help='演练用：指定询问时间 YYYY-MM-DDTHH:MM:SS，不写入状态文件')
    p_schedule.add_argument('--dry-run', action='store_true', help='演练：随后的 yes 不会启动游戏和一条龙')
    p_later = sub.add_parser('later')
    p_later.add_argument('hours', type=float)
    p_yes = sub.add_parser('yes')
    p_yes.add_argument('--dry-run', action='store_true', help='只演练：不启动游戏和一条龙')
    p_done = sub.add_parser('done')
    p_done.add_argument('--exit-code', type=int, required=True)
    p_done.add_argument('--dry-run', action='store_true')
    sub.add_parser('report')
    sub.add_parser('password-timeout')
    sub.add_parser('password-ok')
    sub.add_parser('backstop-check')
    args = parser.parse_args(argv)

    if args.cmd == 'backstop-check':
        return cmd_backstop_check()
    try:
        result = {
            'ask': lambda: cmd_ask(args.fresh),
            'schedule': lambda: cmd_schedule(od_energy.parse_time(args.at), args.dry_run),
            'later': lambda: cmd_later(args.hours),
            'yes': lambda: cmd_yes(args.dry_run),
            'done': lambda: cmd_done(args.exit_code, args.dry_run),
            'report': cmd_report,
            'password-timeout': cmd_password_timeout,
            'password-ok': cmd_password_ok,
        }[args.cmd]()
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(json.dumps({'action': 'error', 'error': str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
