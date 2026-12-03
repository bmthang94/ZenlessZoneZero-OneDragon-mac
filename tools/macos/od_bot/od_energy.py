"""根据一条龙日志里最近一次电量读数，推算电量回满时间并排下一次询问时间。

只用标准库。日志每行只有时分秒，没有日期，所以日期由文件修改时间倒推。
"""
import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_DIR: Path = Path(__file__).resolve().parents[3]
LOG_DIR: Path = PROJECT_DIR / '.log'
STATE_PATH: Path = PROJECT_DIR / '.debug' / 'od_bot' / 'state.json'

MAX_CHARGE: int = 240
MINUTES_PER_POINT: int = 6
QUIET_START_HOUR: int = 0
QUIET_END_HOUR: int = 8
NO_READING_FALLBACK: timedelta = timedelta(hours=24)
WRAP_THRESHOLD_SECONDS: int = 12 * 3600
LOG_MTIME_TOLERANCE: timedelta = timedelta(minutes=5)
MAX_LOG_AGE: timedelta = timedelta(days=7)

TIME_PATTERN: re.Pattern[str] = re.compile(r'^\[(\d{2}):(\d{2}):(\d{2})\.\d+\]')
CHARGE_PATTERN: re.Pattern[str] = re.compile(r'(?:剩余电量|remaining battery)\s+(\d+)')

TIME_FORMAT: str = '%Y-%m-%dT%H:%M:%S'


@dataclass(frozen=True)
class Reading:
    """一次电量读数"""
    value: int
    at: datetime


@dataclass(frozen=True)
class Plan:
    """下一次询问的安排"""
    ask_at: datetime
    reason: str
    reading: Reading | None


def resolve_datetimes(seconds_of_day: list[int], end: datetime) -> list[datetime]:
    """给一串按写入顺序排列的时刻补上日期。

    从最后一行倒着走：最后一行落在不晚于 end 的最近一天；
    往前遇到时刻比后一行大 12 小时以上，视为跨过了午夜，日期减一天。
    两个进程交错写日志造成的几秒乱序不会被当成跨天。
    """
    if not seconds_of_day:
        return []
    midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
    result: list[datetime] = [midnight] * len(seconds_of_day)
    day = midnight
    last = day + timedelta(seconds=seconds_of_day[-1])
    if last > end + LOG_MTIME_TOLERANCE:
        day -= timedelta(days=1)
        last = day + timedelta(seconds=seconds_of_day[-1])
    result[-1] = last
    for i in range(len(seconds_of_day) - 2, -1, -1):
        if seconds_of_day[i] - seconds_of_day[i + 1] > WRAP_THRESHOLD_SECONDS:
            day -= timedelta(days=1)
        result[i] = day + timedelta(seconds=seconds_of_day[i])
    return result


def last_reading_in_file(path: Path) -> Reading | None:
    """取一个日志文件里最后一次电量读数，没有则返回 None"""
    seconds_of_day: list[int] = []
    values: list[int | None] = []
    with path.open(encoding='utf-8', errors='replace') as f:
        for line in f:
            m = TIME_PATTERN.match(line)
            if m is None:
                continue
            seconds_of_day.append(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)))
            c = CHARGE_PATTERN.search(line)
            values.append(int(c.group(1)) if c is not None else None)
    if not any(v is not None for v in values):
        return None
    dts = resolve_datetimes(seconds_of_day, datetime.fromtimestamp(path.stat().st_mtime))
    for i in range(len(values) - 1, -1, -1):
        value = values[i]
        if value is not None:
            return Reading(value, dts[i])
    return None


def find_last_reading(log_dir: Path, now: datetime) -> Reading | None:
    """在所有日志文件里找最新的电量读数"""
    best: Reading | None = None
    for path in log_dir.glob('log.txt*'):
        if now - datetime.fromtimestamp(path.stat().st_mtime) > MAX_LOG_AGE:
            continue
        reading = last_reading_in_file(path)
        if reading is None or reading.at > now + LOG_MTIME_TOLERANCE:
            continue
        if best is None or reading.at > best.at:
            best = reading
    return best


def full_at(reading: Reading) -> datetime:
    """电量回满时间。已满或超过上限时就是读数时间本身"""
    missing = max(0, MAX_CHARGE - reading.value)
    return reading.at + timedelta(minutes=missing * MINUTES_PER_POINT)


def apply_quiet_hours(dt: datetime) -> datetime:
    """落在静默时段内的时间顺延到静默结束"""
    if QUIET_START_HOUR <= dt.hour < QUIET_END_HOUR:
        return dt.replace(hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0)
    return dt


def schedule_from_hours(hours: float, now: datetime) -> datetime:
    """按用户估计的剩余小时数排下一次询问，同样避开静默时段"""
    return apply_quiet_hours(now + timedelta(hours=hours))


def plan_next(reading: Reading | None, last_run_at: datetime | None, now: datetime) -> Plan:
    """排下一次询问时间"""
    if reading is not None:
        target, reason = full_at(reading), 'log'
    elif last_run_at is not None:
        target, reason = last_run_at + NO_READING_FALLBACK, 'no-reading'
    else:
        target, reason = now, 'bootstrap'
    return Plan(apply_quiet_hours(max(target, now)), reason, reading)


def load_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding='utf-8'))


def save_state(path: Path, state: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


def parse_time(value: str | None) -> datetime | None:
    return datetime.strptime(value, TIME_FORMAT) if value else None


def has_newer_reading(reading: Reading | None, based_on_at: datetime | None) -> bool:
    """日志里是否出现了比上次排程所依据的更新的读数"""
    if reading is None or based_on_at is None:
        return False
    return reading.at > based_on_at


def plan_to_dict(plan: Plan) -> dict[str, str | int | None]:
    return {
        'ask_at': plan.ask_at.strftime(TIME_FORMAT),
        'reason': plan.reason,
        'reading_value': plan.reading.value if plan.reading else None,
        'reading_at': plan.reading.at.strftime(TIME_FORMAT) if plan.reading else None,
        'full_at': full_at(plan.reading).strftime(TIME_FORMAT) if plan.reading else None,
    }


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--now', help='覆盖当前时间，格式 YYYY-MM-DDTHH:MM:SS，测试用')
    common.add_argument('--log-dir', type=Path, default=LOG_DIR)
    common.add_argument('--state', type=Path, default=STATE_PATH)

    parser = argparse.ArgumentParser(description='一条龙电量排程')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_next = sub.add_parser('next', parents=[common], help='按日志推算下一次询问时间')
    p_next.add_argument('--commit', action='store_true', help='把结果写入状态文件')

    sub.add_parser('check', parents=[common], help='日志出现比排程依据更新的读数时退出码为 10')

    p_hours = sub.add_parser('later', parents=[common], help='按用户估计的小时数排下一次询问')
    p_hours.add_argument('hours', type=float)
    p_hours.add_argument('--commit', action='store_true')

    sub.add_parser('mark-run', parents=[common], help='记录刚刚完成了一次运行')

    args = parser.parse_args(argv)
    now = parse_time(args.now) or datetime.now().replace(microsecond=0)
    state = load_state(args.state)
    reading = find_last_reading(args.log_dir, now)

    if args.cmd == 'next':
        plan = plan_next(reading, parse_time(state.get('last_run_at')), now)
        if args.commit:
            state['scheduled_for'] = plan.ask_at.strftime(TIME_FORMAT)
            state['based_on_at'] = plan.reading.at.strftime(TIME_FORMAT) if plan.reading else ''
            save_state(args.state, state)
        print(json.dumps(plan_to_dict(plan), ensure_ascii=False))
        return 0

    if args.cmd == 'check':
        stale = has_newer_reading(reading, parse_time(state.get('based_on_at')))
        print(json.dumps({'stale': stale}))
        return 10 if stale else 0

    if args.cmd == 'later':
        ask_at = schedule_from_hours(args.hours, now)
        if args.commit:
            state['scheduled_for'] = ask_at.strftime(TIME_FORMAT)
            state['based_on_at'] = reading.at.strftime(TIME_FORMAT) if reading else ''
            save_state(args.state, state)
        print(json.dumps({'ask_at': ask_at.strftime(TIME_FORMAT), 'reason': 'user-estimate'}))
        return 0

    state['last_run_at'] = now.strftime(TIME_FORMAT)
    save_state(args.state, state)
    print(json.dumps({'last_run_at': state['last_run_at']}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
