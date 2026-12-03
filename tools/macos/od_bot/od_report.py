"""一条龙运行结束后的结果汇总：哪些应用成功、失败、没跑完，以及下次询问时间。

一条龙的应用组会吞掉单个应用的失败，整体退出码仍是 0，所以结果要从各应用的运行记录里读。
"""
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml

CONFIG_DIR: Path = Path(__file__).resolve().parents[3] / 'config'

STATUS_SUCCESS: int = 1
STATUS_FAIL: int = 2
STATUS_RUNNING: int = 3
CLOCK_SKEW_SECONDS: float = 5

EXIT_REASONS: dict[int, str] = {
    2: 'uv or the project virtual environment is missing',
    3: 'the virtual input client failed to build',
    4: 'the password was not entered in time',
    5: 'the Karabiner virtual HID daemon was not found',
    6: 'the Karabiner virtual HID daemon did not start',
}


@dataclass
class Report:
    ok: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    interrupted: list[str] = field(default_factory=list)
    not_run: list[str] = field(default_factory=list)
    already_done: list[str] = field(default_factory=list)
    no_record: list[str] = field(default_factory=list)

    @property
    def has_problem(self) -> bool:
        return bool(self.failed or self.interrupted or self.not_run)


def read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding='utf-8')) or {}


def instances_in_run(config_dir: Path) -> list[int]:
    """本次一条龙会跑的实例编号"""
    config = read_yaml(config_dir / 'one_dragon.yml')
    instances = config.get('instance_list') or []
    if config.get('instance_run') == '全部实例':
        chosen = [i for i in instances if i.get('active_in_od')]
    else:
        chosen = [i for i in instances if i.get('active')]
    return [int(i['idx']) for i in chosen] or [1]


def collect(started_at: datetime, config_dir: Path | None = None) -> Report:
    """逐个读取已启用应用的运行记录，按本次运行开始时间区分"这次跑的"和"之前就完成的"。"""
    config_dir = config_dir or CONFIG_DIR
    report = Report()
    started = started_at.timestamp() - CLOCK_SKEW_SECONDS
    multi = len(instances_in_run(config_dir)) > 1
    for idx in instances_in_run(config_dir):
        instance_dir = config_dir / f'{idx:02d}'
        group = read_yaml(instance_dir / 'one_dragon' / '_group.yml')
        for item in group.get('app_list') or []:
            if not item.get('enabled'):
                continue
            app_id = item['app_id']
            label = f'{app_id} (instance {idx:02d})' if multi else app_id
            record_path = instance_dir / 'app_run_record' / f'{app_id}.yml'
            if not record_path.exists():
                report.no_record.append(label)
                continue
            record = read_yaml(record_path)
            status = int(record.get('run_status', 0))
            touched = float(record.get('run_time_float', 0)) >= started
            if not touched:
                (report.already_done if status == STATUS_SUCCESS else report.not_run).append(label)
            elif status == STATUS_SUCCESS:
                report.ok.append(label)
            elif status == STATUS_FAIL:
                report.failed.append(label)
            elif status == STATUS_RUNNING:
                report.interrupted.append(label)
            else:
                report.not_run.append(label)
    return report


def format_message(report: Report | None, exit_code: int, next_ask_at: datetime, dry_run: bool = False) -> str:
    """生成发到聊天和提醒事项里的结果文字（英文，一句话一段）"""
    when = next_ask_at.strftime('%a %d %b %H:%M')
    if dry_run:
        return f'Dry run finished. Nothing ran. Next ask: {when}.'
    if report is None or (exit_code != 0 and not (report.ok or report.failed or report.interrupted)):
        reason = EXIT_REASONS.get(exit_code, f'OD exited with code {exit_code}')
        return f'Daily OD did not run: {reason} (exit {exit_code}). Next ask: {when}.'
    lines = []
    if report.has_problem or exit_code != 0:
        head = 'Daily OD finished with problems.'
    else:
        head = 'Daily OD finished. All enabled applications are done.'
    lines.append(head)
    if exit_code != 0:
        lines.append(f'OD exited with code {exit_code}.')
    for title, names in (
        ('Ran OK', report.ok),
        ('FAILED', report.failed),
        ('Interrupted before finishing', report.interrupted),
        ('Did not run', report.not_run),
        ('Already done earlier', report.already_done),
        ('No run record', report.no_record),
    ):
        if names:
            lines.append(f'{title}: {", ".join(names)}.')
    if report.has_problem:
        lines.append('Unfinished applications are retried on the next run. Details are in .log/log.txt.')
    lines.append(f'Next ask: {when}.')
    return ' '.join(lines)
