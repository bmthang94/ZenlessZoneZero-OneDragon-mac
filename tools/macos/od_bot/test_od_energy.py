import json
import os
from datetime import datetime
from pathlib import Path

import od_energy
import pytest
from od_energy import (
    Reading,
    apply_quiet_hours,
    find_last_reading,
    full_at,
    has_newer_reading,
    plan_next,
    resolve_datetimes,
    schedule_from_hours,
)


def dt(s: str) -> datetime:
    return datetime.strptime(s, '%Y-%m-%d %H:%M:%S')


def sec(hms: str) -> int:
    h, m, s = (int(x) for x in hms.split(':'))
    return h * 3600 + m * 60 + s


def write_log(path: Path, lines: list[str], mtime: str) -> None:
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    ts = dt(mtime).timestamp()
    os.utime(path, (ts, ts))


ZH = '[{t}.100] [charge_plan_app.py 141] [INFO]: 剩余电量 {n} 储蓄电量 595 以太电池 239'
EN = '[{t}.100] [charge_plan_app.py 142] [INFO]: remaining battery {n} stored battery 599 ether battery 239'
STATUS = '[{t}.100] [operation.py 700] [INFO]: 指令[ 体力刷本 ] execution succeeded, returned status 剩余电量 {n}'
NOISE = '[{t}.100] [git_service.py 1751] [INFO]: fetching commit count'


def test_resolve_same_day() -> None:
    out = resolve_datetimes([sec('12:50:00'), sec('12:53:12')], dt('2026-11-22 12:55:00'))
    assert out == [dt('2026-11-22 12:50:00'), dt('2026-11-22 12:53:12')]


def test_resolve_crosses_midnight() -> None:
    out = resolve_datetimes([sec('23:50:00'), sec('00:10:00')], dt('2026-11-23 00:20:00'))
    assert out == [dt('2026-11-22 23:50:00'), dt('2026-11-23 00:10:00')]


def test_resolve_last_line_later_than_mtime_goes_to_previous_day() -> None:
    out = resolve_datetimes([sec('22:00:00')], dt('2026-11-23 09:00:00'))
    assert out == [dt('2026-11-22 22:00:00')]


def test_resolve_ignores_small_interleave_noise() -> None:
    times = [sec('14:27:24'), sec('14:27:27'), sec('14:27:25'), sec('14:27:51')]
    out = resolve_datetimes(times, dt('2026-11-23 14:30:00'))
    assert {d.date() for d in out} == {dt('2026-11-23 00:00:00').date()}


def test_resolve_multi_day_file() -> None:
    times = [sec('20:00:00'), sec('23:59:52'), sec('07:38:11'), sec('21:00:00')]
    out = resolve_datetimes(times, dt('2026-11-22 21:30:00'))
    assert out == [
        dt('2026-11-21 20:00:00'),
        dt('2026-11-21 23:59:52'),
        dt('2026-11-22 07:38:11'),
        dt('2026-11-22 21:00:00'),
    ]


def test_full_at_counts_six_minutes_per_point() -> None:
    assert full_at(Reading(60, dt('2026-11-22 12:53:12'))) == dt('2026-11-23 06:53:12')


@pytest.mark.parametrize('value', [240, 320])
def test_full_at_already_full(value: int) -> None:
    r = Reading(value, dt('2026-11-23 10:00:00'))
    assert full_at(r) == r.at


@pytest.mark.parametrize(('src', 'expected'), [
    ('2026-11-23 00:00:00', '2026-11-23 08:00:00'),
    ('2026-11-23 03:30:10', '2026-11-23 08:00:00'),
    ('2026-11-23 07:59:59', '2026-11-23 08:00:00'),
    ('2026-11-23 08:00:00', '2026-11-23 08:00:00'),
    ('2026-11-23 23:59:59', '2026-11-23 23:59:59'),
])
def test_quiet_hours(src: str, expected: str) -> None:
    assert apply_quiet_hours(dt(src)) == dt(expected)


def test_find_reading_chinese_and_english(tmp_path: Path) -> None:
    write_log(tmp_path / 'log.txt.2026-11-22', [NOISE.format(t='12:00:00'), ZH.format(t='12:53:12', n=60)], '2026-11-22 12:55:00')
    write_log(tmp_path / 'log.txt', [EN.format(t='14:27:24', n=1), NOISE.format(t='14:33:52')], '2026-11-23 14:33:52')
    r = find_last_reading(tmp_path, dt('2026-11-23 15:00:00'))
    assert r == Reading(1, dt('2026-11-23 14:27:24'))


def test_find_reading_uses_status_line_and_last_in_file(tmp_path: Path) -> None:
    write_log(tmp_path / 'log.txt', [EN.format(t='14:15:38', n=320), EN.format(t='14:22:53', n=20), STATUS.format(t='14:22:56', n=20)], '2026-11-23 14:30:00')
    r = find_last_reading(tmp_path, dt('2026-11-23 15:00:00'))
    assert r == Reading(20, dt('2026-11-23 14:22:56'))


def test_find_reading_picks_newest_across_files(tmp_path: Path) -> None:
    write_log(tmp_path / 'log.txt.2026-11-21', [
        ZH.format(t='21:50:25', n=2),
        NOISE.format(t='23:59:52'),
        NOISE.format(t='07:38:11'),
        NOISE.format(t='20:52:09'),
    ], '2026-11-22 20:52:09')
    write_log(tmp_path / 'log.txt.2026-11-22', [ZH.format(t='12:53:12', n=60)], '2026-11-22 22:54:14')
    r = find_last_reading(tmp_path, dt('2026-11-23 09:00:00'))
    assert r == Reading(60, dt('2026-11-22 12:53:12'))


def test_find_reading_none(tmp_path: Path) -> None:
    write_log(tmp_path / 'log.txt', [NOISE.format(t='10:00:00')], '2026-11-23 10:05:00')
    assert find_last_reading(tmp_path, dt('2026-11-23 11:00:00')) is None


def test_find_reading_skips_files_older_than_a_week(tmp_path: Path) -> None:
    write_log(tmp_path / 'log.txt.2026-11-01', [ZH.format(t='10:00:00', n=5)], '2026-11-01 10:05:00')
    assert find_last_reading(tmp_path, dt('2026-11-23 11:00:00')) is None


def test_plan_from_log_with_quiet_shift() -> None:
    r = Reading(60, dt('2026-11-22 12:53:12'))
    plan = plan_next(r, None, dt('2026-11-22 23:00:00'))
    assert plan.ask_at == dt('2026-11-23 08:00:00')
    assert plan.reason == 'log'


def test_plan_already_full_is_due_now() -> None:
    r = Reading(240, dt('2026-11-23 10:00:00'))
    assert plan_next(r, None, dt('2026-11-23 12:00:00')).ask_at == dt('2026-11-23 12:00:00')


def test_plan_already_full_at_night_waits_for_morning() -> None:
    r = Reading(240, dt('2026-11-23 01:00:00'))
    assert plan_next(r, None, dt('2026-11-23 02:00:00')).ask_at == dt('2026-11-23 08:00:00')


def test_plan_no_reading_uses_last_run_plus_24h() -> None:
    plan = plan_next(None, dt('2026-11-22 18:00:00'), dt('2026-11-23 09:00:00'))
    assert plan.ask_at == dt('2026-11-23 18:00:00')
    assert plan.reason == 'no-reading'


def test_plan_no_reading_no_run_is_bootstrap_now() -> None:
    plan = plan_next(None, None, dt('2026-11-23 09:00:00'))
    assert plan.ask_at == dt('2026-11-23 09:00:00')
    assert plan.reason == 'bootstrap'


def test_schedule_from_hours_respects_quiet_hours() -> None:
    assert schedule_from_hours(4, dt('2026-11-23 22:00:00')) == dt('2026-11-24 08:00:00')
    assert schedule_from_hours(2.5, dt('2026-11-23 10:00:00')) == dt('2026-11-23 12:30:00')


def test_has_newer_reading() -> None:
    r = Reading(1, dt('2026-11-23 14:27:00'))
    assert has_newer_reading(r, dt('2026-11-23 14:00:00'))
    assert not has_newer_reading(r, dt('2026-11-23 14:27:00'))
    assert not has_newer_reading(None, dt('2026-11-23 14:00:00'))
    assert not has_newer_reading(r, None)


def test_cli_next_commit_check_and_mark_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    logs = tmp_path / 'logs'
    logs.mkdir()
    write_log(logs / 'log.txt', [EN.format(t='14:27:24', n=1)], '2026-11-23 14:33:52')
    state = tmp_path / 'state.json'
    common = ['--log-dir', str(logs), '--state', str(state), '--now', '2026-11-23T15:00:00']

    assert od_energy.main(['next', '--commit', *common]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['ask_at'] == '2026-11-24T14:21:24'
    assert out['full_at'] == '2026-11-24T14:21:24'
    assert json.loads(state.read_text(encoding='utf-8'))['based_on_at'] == '2026-11-23T14:27:24'

    assert od_energy.main(['check', *common]) == 0

    write_log(logs / 'log.txt', [EN.format(t='14:27:24', n=1), EN.format(t='16:00:00', n=30)], '2026-11-23 16:05:00')
    assert od_energy.main(['check', '--log-dir', str(logs), '--state', str(state), '--now', '2026-11-23T16:10:00']) == 10

    assert od_energy.main(['mark-run', *common]) == 0
    assert json.loads(state.read_text(encoding='utf-8'))['last_run_at'] == '2026-11-23T15:00:00'

    assert od_energy.main(['later', '3', '--commit', *common]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])['ask_at'] == '2026-11-23T18:00:00'
