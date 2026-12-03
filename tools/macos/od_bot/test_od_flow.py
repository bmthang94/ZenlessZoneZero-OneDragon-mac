import os
from datetime import datetime, timedelta
from pathlib import Path

import od_alert
import od_energy
import od_flow
import od_report
import pytest
from od_flow import FlowState


def dt(s: str) -> datetime:
    return datetime.strptime(s, '%Y-%m-%d %H:%M:%S')


class Fake:
    """记录 orca 命令和提醒事项调用，不碰真实环境"""

    def __init__(self) -> None:
        self.orca_calls: list[tuple[str, ...]] = []
        self.created: list[str] = []
        self.delays: dict[str, int] = {}
        self.reminders: list[str] = []
        self.next_id = 0
        self.live: set[str] = set()

    def orca(self, *args: str) -> dict:
        self.orca_calls.append(args)
        if args[:2] == ('automations', 'create'):
            self.next_id += 1
            aid = f'auto-{self.next_id}'
            self.live.add(aid)
            return {'ok': True, 'result': {'automation': {'id': aid}}}
        if args[:2] == ('automations', 'remove'):
            if args[2] not in self.live:
                raise RuntimeError('not found')
            self.live.discard(args[2])
            return {'ok': True}
        if args[:2] == ('automations', 'show'):
            if args[2] not in self.live:
                raise RuntimeError('not found')
            return {'ok': True}
        if args[:2] == ('terminal', 'create'):
            return {'ok': True, 'result': {'terminal': {'handle': 'term_x'}}}
        return {'ok': True}

    def reminder(self, title: str, body: str, delay: int = 3) -> str:
        self.created.append(title)
        self.delays[title] = delay
        self.reminders.append(title)
        return 'rid'

    def clear(self, *prefixes: str) -> None:
        self.reminders = [r for r in self.reminders if not r.startswith(prefixes)]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fake:
    fake = Fake()
    logs = tmp_path / 'logs'
    logs.mkdir()
    monkeypatch.setattr(od_flow, 'orca', fake.orca)
    monkeypatch.setattr(od_alert, 'create_reminder', fake.reminder)
    monkeypatch.setattr(od_alert, 'clear_reminders', fake.clear)
    monkeypatch.setattr(od_flow, 'FLOW_PATH', tmp_path / 'flow.json')
    monkeypatch.setattr(od_energy, 'STATE_PATH', tmp_path / 'state.json')
    monkeypatch.setattr(od_energy, 'LOG_DIR', logs)
    monkeypatch.setattr(od_flow, 'now', lambda: dt('2026-11-23 15:00:00'))
    monkeypatch.setattr(od_report, 'CONFIG_DIR', tmp_path / 'config')
    return fake


def write_reading(logs: Path, hms: str, value: int, mtime: str) -> None:
    f = logs / 'log.txt'
    f.write_text(f'[{hms}.100] [charge_plan_app.py 142] [INFO]: remaining battery {value} stored battery 1 ether battery 1\n', encoding='utf-8')
    ts = dt(mtime).timestamp()
    os.utime(f, (ts, ts))


def test_ask_first_attempt_pings_and_arms_retry(env: Fake) -> None:
    out = od_flow.cmd_ask()
    assert out['action'] == 'ask'
    assert out['attempt'] == 1
    assert env.reminders == ['ZZZ: Run daily OD?']
    assert FlowState.load().nag_id == 'auto-1'


def test_ask_retries_replace_previous_reminder_instead_of_piling_up(env: Fake) -> None:
    for _ in range(3):
        od_flow.cmd_ask()
    assert env.created == ['ZZZ: Run daily OD?'] * 3
    assert env.reminders == ['ZZZ: Run daily OD?']


def test_ask_third_attempt_has_no_more_retry(env: Fake) -> None:
    for _ in range(3):
        out = od_flow.cmd_ask()
    assert out['attempt'] == 3
    assert FlowState.load().nag_id == ''


def test_ask_retry_skips_quiet_hours(env: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(od_flow, 'now', lambda: dt('2026-11-23 23:00:00'))
    od_flow.cmd_ask()
    create = next(c for c in env.orca_calls if c[:2] == ('automations', 'create'))
    by = create[create.index('--by') + 1]
    assert datetime.fromisoformat(by).replace(tzinfo=None) == dt('2026-11-24 08:00:00')


def test_ask_after_answer_does_nothing(env: Fake) -> None:
    FlowState(answered=True, running_since='2026-11-23T14:00:00').save()
    assert od_flow.cmd_ask()['action'] == 'none'
    assert env.created == []


def test_ask_after_interrupted_run_asks_again(env: Fake) -> None:
    FlowState(answered=True, running_since='2026-11-23T05:00:00').save()
    assert od_flow.cmd_ask()['action'] == 'ask'
    assert FlowState.load().answered is False


def test_ask_with_newer_reading_reschedules_silently(env: Fake, tmp_path: Path) -> None:
    logs = od_energy.LOG_DIR
    write_reading(logs, '14:00:00', 1, '2026-11-23 14:05:00')
    od_energy.save_state(od_energy.STATE_PATH, {'based_on_at': '2026-11-22T12:00:00'})
    out = od_flow.cmd_ask()
    assert out['action'] == 'rescheduled'
    assert out['ask_at'] == '2026-11-24T13:54:00'
    assert env.created == []
    assert FlowState.load().ask_id != ''


def test_ask_with_same_reading_still_asks(env: Fake) -> None:
    write_reading(od_energy.LOG_DIR, '14:00:00', 1, '2026-11-23 14:05:00')
    od_energy.save_state(od_energy.STATE_PATH, {'based_on_at': '2026-11-23T14:00:00'})
    assert od_flow.cmd_ask()['action'] == 'ask'


def test_later_reschedules_and_cancels_retry(env: Fake) -> None:
    od_flow.cmd_ask()
    out = od_flow.cmd_later(5.5)
    assert out['ask_at'] == '2026-11-23T20:30:00'
    flow = FlowState.load()
    assert flow.nag_id == ''
    assert flow.answered is False
    assert len(env.live) == 1


def test_later_removes_the_ask_reminder(env: Fake) -> None:
    od_flow.cmd_ask()
    assert env.reminders == ['ZZZ: Run daily OD?']
    od_flow.cmd_later(2)
    assert env.reminders == []


def test_later_in_quiet_hours_moves_to_morning(env: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(od_flow, 'now', lambda: dt('2026-11-23 20:00:00'))
    assert od_flow.cmd_later(6)['ask_at'] == '2026-11-24T08:00:00'


def test_yes_opens_terminal_marks_unread_and_pings(env: Fake) -> None:
    od_flow.cmd_ask()
    out = od_flow.cmd_yes()
    assert out['action'] == 'started'
    assert out['terminal'] == 'term_x'
    assert out['message'] == (
        'Started. Enter your sudo password in the "OD bot" terminal tab, '
        f'in the "main" workspace of the {od_flow.PROJECT_DIR.name} project in Orca.'
    )
    kinds = [c[:2] for c in env.orca_calls]
    assert ('terminal', 'create') in kinds
    assert ('worktree', 'set') in kinds
    assert env.reminders == ['ZZZ: enter your password']
    flow = FlowState.load()
    assert flow.answered is True
    assert flow.running_since == '2026-11-23T15:00:00'
    assert flow.nag_id == ''


def test_done_records_run_and_arms_next_ask(env: Fake) -> None:
    write_reading(od_energy.LOG_DIR, '14:50:00', 20, '2026-11-23 14:55:00')
    od_flow.cmd_yes()
    out = od_flow.cmd_done(0)
    assert out['next_ask_at'] == '2026-11-24T12:50:00'
    state = od_energy.load_state(od_energy.STATE_PATH)
    assert state['last_run_at'] == '2026-11-23T15:00:00'
    flow = FlowState.load()
    assert flow.running_since == ''
    assert flow.answered is False
    assert env.reminders == ['ZZZ: daily OD finished']


def test_done_failure_still_reschedules_and_says_failed(env: Fake) -> None:
    out = od_flow.cmd_done(7)
    assert out['exit_code'] == 7
    assert env.reminders == ['ZZZ: daily OD FAILED (exit 7)']
    assert FlowState.load().ask_id != ''


def test_done_posts_report_with_failed_apps_via_automation(env: Fake, tmp_path: Path) -> None:
    config = tmp_path / 'config'
    (config / '01' / 'one_dragon').mkdir(parents=True)
    (config / '01' / 'app_run_record').mkdir(parents=True)
    (config / 'one_dragon.yml').write_text('instance_list:\n- {idx: 1, active: true, active_in_od: true}\ninstance_run: 全部实例\n', encoding='utf-8')
    (config / '01' / 'one_dragon' / '_group.yml').write_text('app_list:\n- {app_id: email, enabled: true}\n- {app_id: coffee, enabled: true}\n', encoding='utf-8')
    ran = dt('2026-11-23 15:30:00').timestamp()
    (config / '01' / 'app_run_record' / 'email.yml').write_text(f'run_status: 1\nrun_time_float: {ran}\n', encoding='utf-8')
    (config / '01' / 'app_run_record' / 'coffee.yml').write_text(f'run_status: 2\nrun_time_float: {ran}\n', encoding='utf-8')
    write_reading(od_energy.LOG_DIR, '14:50:00', 20, '2026-11-23 14:55:00')
    od_flow.cmd_yes()
    env.orca_calls.clear()
    out = od_flow.cmd_done(0)
    assert out['failed'] == ['coffee']
    assert 'FAILED: coffee.' in out['text']
    assert 'Next ask: Tue 24 Nov 12:50.' in out['text']
    assert env.reminders == ['ZZZ: daily OD needs attention']
    names = [c[c.index('--name') + 1] for c in env.orca_calls if c[:2] == ('automations', 'create')]
    assert names == ['Daily OD ask', 'Daily OD report']
    report = od_flow.cmd_report()
    assert report['action'] == 'report'
    assert report['text'] == out['text']
    assert od_flow.cmd_report() == {'action': 'none', 'text': ''}


def test_done_dry_run_report_says_nothing_ran(env: Fake) -> None:
    out = od_flow.cmd_done(0, dry_run=True)
    assert out['text'].startswith('Dry run finished. Nothing ran.')
    assert od_flow.cmd_report()['action'] == 'report'


def test_password_timeout_retries_in_two_hours(env: Fake) -> None:
    out = od_flow.cmd_password_timeout()
    assert out['ask_at'] == '2026-11-23T17:00:00'
    assert env.reminders == ['ZZZ: password not entered']


@pytest.mark.parametrize(('ask', 'nag', 'running', 'last', 'expected'), [
    (True, False, '', '2026-11-20 10:00:00', False),
    (False, True, '', '2026-11-20 10:00:00', False),
    (False, False, '2026-11-23 13:00:00', '2026-11-20 10:00:00', False),
    (False, False, '2026-11-23 08:00:00', '2026-11-20 10:00:00', True),
    (False, False, '', '2026-11-23 10:00:00', False),
    (False, False, '', '2026-11-22 10:00:00', True),
    (False, False, '', None, True),
])
def test_backstop_needed(ask: bool, nag: bool, running: str, last: str | None, expected: bool) -> None:
    flow = FlowState(running_since=running.replace(' ', 'T'))
    last_dt = dt(last) if last else None
    current = dt('2026-11-23 14:00:00')
    assert od_flow.backstop_needed(flow, last_dt, current, ask, nag) is expected


def test_create_once_never_schedules_in_the_past(env: Fake) -> None:
    od_flow.create_once('x', dt('2026-11-23 10:00:00'), 'p')
    create = env.orca_calls[-1]
    by = datetime.fromisoformat(create[create.index('--by') + 1]).replace(tzinfo=None)
    assert by >= dt('2026-11-23 15:00:00') + timedelta(seconds=20)


def test_schedule_from_log_commits_state(env: Fake) -> None:
    write_reading(od_energy.LOG_DIR, '14:50:00', 20, '2026-11-23 14:55:00')
    out = od_flow.cmd_schedule()
    assert out['ask_at'] == '2026-11-24T12:50:00'
    assert out['dry_run'] is False
    assert od_energy.load_state(od_energy.STATE_PATH)['scheduled_for'] == '2026-11-24T12:50:00'
    assert len(env.live) == 1


def test_dry_run_rehearsal_flows_through_ask_later_and_yes_then_clears(env: Fake) -> None:
    write_reading(od_energy.LOG_DIR, '14:50:00', 20, '2026-11-23 14:55:00')
    od_flow.cmd_schedule(dt('2026-11-23 15:01:00'), dry_run=True)
    assert od_energy.load_state(od_energy.STATE_PATH) == {}
    assert FlowState.load().dry_run is True
    od_flow.cmd_later(1)
    assert FlowState.load().dry_run is True
    od_flow.cmd_yes()
    term = next(c for c in env.orca_calls if c[:2] == ('terminal', 'create'))
    assert term[term.index('--command') + 1].startswith('OD_BOT_DRY_RUN=1 ')
    od_flow.cmd_done(0, dry_run=True)
    assert FlowState.load().dry_run is False
    assert 'last_run_at' not in od_energy.load_state(od_energy.STATE_PATH)
    assert env.reminders == ['ZZZ (dry run): daily OD finished']


def test_real_yes_has_no_dry_run_prefix(env: Fake) -> None:
    od_flow.cmd_yes()
    term = next(c for c in env.orca_calls if c[:2] == ('terminal', 'create'))
    assert not term[term.index('--command') + 1].startswith('OD_BOT_DRY_RUN')


def test_full_day_leaves_only_the_finished_reminder(env: Fake) -> None:
    od_flow.cmd_ask()
    od_flow.cmd_yes()
    assert env.reminders == ['ZZZ: enter your password']
    od_flow.cmd_password_ok()
    assert env.reminders == []
    od_flow.cmd_done(0)
    assert env.reminders == ['ZZZ: daily OD finished']
    od_flow.cmd_ask()
    assert env.reminders == ['ZZZ: Run daily OD?']


def test_password_timeout_replaces_password_reminder(env: Fake) -> None:
    od_flow.cmd_ask()
    od_flow.cmd_yes()
    od_flow.cmd_password_timeout()
    assert env.reminders == ['ZZZ: password not entered']


def test_reminder_failures_do_not_break_the_flow(env: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: str, **kwargs: int) -> str:
        raise RuntimeError('no permission')

    monkeypatch.setattr(od_alert, 'create_reminder', boom)
    monkeypatch.setattr(od_alert, 'clear_reminders', boom)
    assert od_flow.cmd_ask()['action'] == 'ask'
    assert od_flow.cmd_yes()['action'] == 'started'
    assert od_flow.cmd_done(0)['action'] == 'done'


def test_password_reminder_is_a_five_minute_nudge_not_instant(env: Fake) -> None:
    od_flow.cmd_ask()
    od_flow.cmd_yes()
    assert env.delays['ZZZ: Run daily OD?'] == 3
    assert env.delays['ZZZ: enter your password'] == 300


def test_started_message_marks_dry_run(env: Fake) -> None:
    assert od_flow.cmd_yes(dry_run=True)['message'].startswith('Started (dry run). ')
