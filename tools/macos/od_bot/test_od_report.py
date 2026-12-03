from datetime import datetime
from pathlib import Path

import od_report
import pytest
import yaml

START = datetime(2026, 11, 26, 15, 0, 0)
NEXT_ASK = datetime(2026, 11, 27, 14, 21, 0)


def write_config(root: Path, apps: dict[str, tuple[bool, int | None, datetime | None]], instance_run: str = '全部实例') -> None:
    (root / 'one_dragon.yml').write_text(yaml.safe_dump({
        'instance_list': [{'idx': 1, 'active': True, 'active_in_od': True}],
        'instance_run': instance_run,
    }), encoding='utf-8')
    (root / '01' / 'one_dragon').mkdir(parents=True)
    (root / '01' / 'app_run_record').mkdir(parents=True)
    (root / '01' / 'one_dragon' / '_group.yml').write_text(yaml.safe_dump({
        'app_list': [{'app_id': a, 'enabled': v[0]} for a, v in apps.items()],
    }), encoding='utf-8')
    for app, (_, status, at) in apps.items():
        if status is not None:
            (root / '01' / 'app_run_record' / f'{app}.yml').write_text(yaml.safe_dump({
                'run_status': status, 'run_time_float': at.timestamp() if at else 0,
            }), encoding='utf-8')


def test_collect_classifies_each_app(tmp_path: Path) -> None:
    after, before = datetime(2026, 11, 26, 15, 10), datetime(2026, 11, 26, 9, 0)
    write_config(tmp_path, {
        'email': (True, 1, after),
        'coffee': (True, 2, after),
        'charge_plan': (True, 3, after),
        'city_fund': (True, 0, before),
        'daily_signin': (True, 1, before),
        'lost_void': (False, 2, after),
        'notify': (True, None, None),
    })
    r = od_report.collect(START, tmp_path)
    assert r.ok == ['email']
    assert r.failed == ['coffee']
    assert r.interrupted == ['charge_plan']
    assert r.not_run == ['city_fund']
    assert r.already_done == ['daily_signin']
    assert r.no_record == ['notify']
    assert r.has_problem


def test_failed_record_from_before_this_run_is_not_a_new_failure(tmp_path: Path) -> None:
    write_config(tmp_path, {'coffee': (True, 2, datetime(2026, 11, 25, 10, 0))})
    r = od_report.collect(START, tmp_path)
    assert r.failed == []
    assert r.not_run == ['coffee']


def test_all_ok_message(tmp_path: Path) -> None:
    write_config(tmp_path, {'email': (True, 1, datetime(2026, 11, 26, 15, 5))})
    text = od_report.format_message(od_report.collect(START, tmp_path), 0, NEXT_ASK)
    assert text.startswith('Daily OD finished. All enabled applications are done.')
    assert 'Ran OK: email.' in text
    assert text.endswith('Next ask: Fri 27 Nov 14:21.')


def test_failure_message_names_apps_and_next_run(tmp_path: Path) -> None:
    after = datetime(2026, 11, 26, 15, 5)
    write_config(tmp_path, {'email': (True, 1, after), 'coffee': (True, 2, after)})
    text = od_report.format_message(od_report.collect(START, tmp_path), 0, NEXT_ASK)
    assert 'finished with problems' in text
    assert 'FAILED: coffee.' in text
    assert 'retried on the next run' in text
    assert 'Next ask: Fri 27 Nov 14:21.' in text


@pytest.mark.parametrize(('code', 'reason'), [(3, 'virtual input client'), (6, 'did not start'), (9, 'exited with code 9')])
def test_run_that_never_started(tmp_path: Path, code: int, reason: str) -> None:
    write_config(tmp_path, {'email': (True, 0, datetime(2026, 11, 25, 9, 0))})
    text = od_report.format_message(od_report.collect(START, tmp_path), code, NEXT_ASK)
    assert text.startswith('Daily OD did not run')
    assert reason in text


def test_crash_after_some_apps_ran_reports_exit_code(tmp_path: Path) -> None:
    write_config(tmp_path, {'email': (True, 1, datetime(2026, 11, 26, 15, 5))})
    text = od_report.format_message(od_report.collect(START, tmp_path), 1, NEXT_ASK)
    assert 'finished with problems' in text
    assert 'OD exited with code 1.' in text


def test_dry_run_message() -> None:
    assert od_report.format_message(None, 0, NEXT_ASK, dry_run=True) == 'Dry run finished. Nothing ran. Next ask: Fri 27 Nov 14:21.'
