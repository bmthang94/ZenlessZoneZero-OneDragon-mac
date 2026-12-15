"""Headless CLI for agent-first OneDragon Auto Battle combo authoring."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.rules import validate_preset
from zzz_od.application.battle_assistant.combo_editor.simulation import run_simulation
from zzz_od.application.battle_assistant.combo_editor.storage import (
    _parse,
    install_preset,
)
from zzz_od.application.battle_assistant.combo_editor.team_generator import (
    compile_team_description,
    dump_preset_yaml,
    list_team_signals,
    load_team_description,
)
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.application.battle_assistant.combo_editor.trace_replay import replay_trace

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence


def _leaf_count(handlers: Sequence[dict[str, Any]]) -> int:
    total = 0
    for handler in handlers:
        sub = handler.get('sub_handlers')
        if isinstance(sub, list) and sub:
            total += _leaf_count(sub)
        elif handler.get('operations'):
            total += 1
    return total


def _load_yaml_file(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected a regular YAML file: {path}')
    return _parse(path.read_bytes())


def _is_team_description(data: dict[str, Any], kind: str) -> bool:
    if kind == 'team':
        return True
    if kind == 'preset':
        return False
    return 'schema_version' in data and 'agents' in data


def _load_preset_or_compile(path: Path, *, check_touch: bool = True) -> dict[str, Any]:
    data = _load_yaml_file(path)
    if _is_team_description(data, 'auto'):
        return compile_team_description(data, check_touch=check_touch)
    validate_preset(data)
    if check_touch:
        validate_touch_preset(data)
    return data


def _parse_team_arg(raw_items: Sequence[str]) -> list[str]:
    result: list[str] = []
    for item in raw_items:
        for part in item.split(','):
            cleaned = part.strip()
            if cleaned:
                result.append(cleaned)
    return result


def _read_state_json(spec: str) -> object:
    if spec == '-':
        raw = sys.stdin.read()
    elif spec.startswith('@'):
        path = Path(spec[1:])
        if path.is_symlink() or not path.is_file():
            raise ValueError(f'Expected a regular JSON file: {path}')
        raw = path.read_text(encoding='utf-8')
    else:
        raw = spec
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f'Invalid --state JSON: {exc}') from exc


@contextmanager
def _override_work_dir(work_dir: Path | None) -> Iterator[None]:
    if work_dir is None:
        yield
        return
    resolved = work_dir.resolve()
    original = os_utils.get_work_dir
    os_utils.get_work_dir = lambda: str(resolved)
    try:
        yield
    finally:
        os_utils.get_work_dir = original


def _cmd_signals(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    team_ids = _parse_team_arg(args.team)
    info = list_team_signals(
        team_ids, abnormal=not args.no_abnormal, dodge=not args.no_dodge
    )
    payload = {'ok': True, 'command': 'signals', **info}
    lines = [
        'Team slots:',
        *(
            f"  {row['slot']}. {row['agent_id']} ({row['agent_name']}, {row['agent_type']}, {row['dmg_type']})"
            + (
                ' -> resources: '
                + ', '.join(
                    f"{s['state_name']} ({s['kind']} {s['nominal_detector_range']}, {s['check_way']})"
                    for s in row['resource_states']
                )
                if row['resource_states']
                else ' -> resources: none'
            )
            for row in info['team']
        ),
        f"Shared signals ({len(info['shared_signals'])}): {', '.join(info['shared_signals'])}",
        f"Dodge signals ({len(info['dodge_signals'])}): {', '.join(info['dodge_signals']) or 'disabled'}",
        f"Abnormal signals ({len(info['abnormal_signals'])}): {', '.join(info['abnormal_signals']) or 'disabled'}",
    ]
    return payload, '\n'.join(lines)


def _cmd_validate(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    path = Path(args.file)
    data = _load_yaml_file(path)
    touch = not args.no_touch
    is_team = _is_team_description(data, args.kind)
    if is_team:
        preset = compile_team_description(data, check_touch=touch)
        detected_kind = 'team'
    else:
        validate_preset(data)
        if touch:
            validate_touch_preset(data)
        preset = data
        detected_kind = 'preset'

    scenes = preset.get('scenes', [])
    leaves = sum(_leaf_count(scene.get('handlers', [])) for scene in scenes)
    payload = {
        'ok': True,
        'command': 'validate',
        'file': str(path),
        'kind': detected_kind,
        'touch_checked': touch,
        'team_list': preset.get('team_list', []),
        'scene_count': len(scenes),
        'leaf_count': leaves,
    }
    text = (
        f"Valid {detected_kind} file: {path} "
        f"(scenes={len(scenes)}, leaves={leaves}, touch_checked={touch})"
    )
    return payload, text


def _norm_key(text: str) -> str:
    return unicodedata.normalize('NFKC', text).casefold()


def _in_managed_auto_battle(directory: Path) -> bool:
    managed_roots = {
        (Path(os_utils.get_work_dir()).resolve(strict=False) / 'config' / 'auto_battle'),
        (Path.cwd().resolve(strict=False) / 'config' / 'auto_battle'),
    }
    for candidate in (directory, *directory.parents):
        if candidate in managed_roots:
            return True
        if (
            _norm_key(candidate.name) == 'auto_battle'
            and _norm_key(candidate.parent.name) == 'config'
        ):
            return True
    return False


def _safe_write_generated_output(
    team_path: Path, out_path: Path, payload_bytes: bytes
) -> None:
    if out_path.name in ('', '.', '..'):
        raise ValueError(f'Expected an output file path, got: {out_path}')
    if out_path.is_symlink():
        raise ValueError(f'Refusing to write through symlink: {out_path}')

    abs_parent = out_path.absolute().parent
    real_parent = out_path.parent.resolve(strict=False)
    if _in_managed_auto_battle(abs_parent) or _in_managed_auto_battle(real_parent):
        raise ValueError(
            f'Refusing to write directly into managed auto_battle directory: {out_path}. '
            'Generate to a staging path and publish via "install --name <Name> [--replace]".'
        )

    real_team = team_path.resolve(strict=True)
    team_stat = os.stat(team_path, follow_symlinks=False)
    if (real_parent / out_path.name) == real_team or (
        real_parent == real_team.parent
        and _norm_key(out_path.name) == _norm_key(real_team.name)
    ):
        raise ValueError(
            f'Refusing to overwrite input team description: {out_path}. '
            'Choose a distinct output path.'
        )

    if os.path.lexists(out_path):
        out_lstat = os.lstat(out_path)
        if os.path.samestat(team_stat, out_lstat):
            raise ValueError(
                f'Refusing to overwrite input team description via hardlink or alias: {out_path}.'
            )
        raise ValueError(
            f'Refusing to overwrite existing path: {out_path}. '
            'Choose a new staging path or use "install --replace" for presets.'
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_created_parent = out_path.parent.resolve(strict=True)
    if _in_managed_auto_battle(resolved_created_parent):
        raise ValueError(
            f'Refusing to write into managed auto_battle directory: {out_path}. '
            'Use "install --name <Name> [--replace]" instead.'
        )

    target_key = _norm_key(out_path.name)
    dir_fd = os.open(out_path.parent, os.O_DIRECTORY)
    try:
        for existing_name in os.listdir(dir_fd):
            if _norm_key(existing_name) == target_key:
                raise ValueError(
                    f'Refusing to overwrite existing file or case-alias {existing_name!r} in {out_path.parent}.'
                )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(out_path.name, flags, 0o600, dir_fd=dir_fd)
        except OSError as exc:
            raise ValueError(f'Cannot create output file {out_path}: {exc}') from exc
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload_bytes)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(dir_fd)


def _cmd_generate(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    team_path = Path(args.team_file)
    out_path = Path(args.output)
    touch = not args.no_touch
    description = load_team_description(team_path)
    preset = compile_team_description(description, check_touch=touch)
    rendered = dump_preset_yaml(preset)
    encoded = rendered.encode('utf-8')
    _safe_write_generated_output(team_path, out_path, encoded)
    digest = hashlib.sha256(encoded).hexdigest()
    scenes = preset.get('scenes', [])
    leaves = sum(_leaf_count(scene.get('handlers', [])) for scene in scenes)
    payload = {
        'ok': True,
        'command': 'generate',
        'team_file': str(team_path),
        'output': str(out_path),
        'sha256': digest,
        'touch_checked': touch,
        'team_list': preset.get('team_list', []),
        'scene_count': len(scenes),
        'leaf_count': leaves,
    }
    text = (
        f"Generated preset {out_path} from {team_path} "
        f"(scenes={len(scenes)}, leaves={leaves}, sha256={digest[:12]})"
    )
    return payload, text


def _cmd_simulate(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    preset_path = Path(args.preset)
    preset = _load_preset_or_compile(preset_path, check_touch=False)
    state_obj = _read_state_json(args.state)
    events_override = (
        [item.strip() for item in args.events.split(',') if item.strip()]
        if args.events
        else None
    )
    sim = run_simulation(preset, state_obj, events_override=events_override)
    payload = {
        'ok': True,
        'command': 'simulate',
        'preset': str(preset_path),
        **sim,
    }
    lines: list[str] = []
    for step in sim['steps']:
        header = (
            f"Step {step['step']}: scene={step['scene_label']} "
            f"matched={step['matched']} rule={step['debug_name']!r}"
        )
        lines.append(header)
        for attempt in step['attempts']:
            lines.append(f'  -> {attempt}')
    return payload, '\n'.join(lines)


def _cmd_replay(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    trace_path = Path(args.trace_file)
    preset = (
        _load_preset_or_compile(Path(args.preset), check_touch=False)
        if args.preset
        else None
    )
    report = replay_trace(
        trace_path, preset=preset, stall_seconds=float(args.stall_seconds)
    )
    payload = {'ok': True, 'command': 'replay', **report}
    summary = report['input_summary']
    coverage = report['hud_coverage']
    lines = [
        f"Trace {trace_path}: {report['trace_events_count']} trace events across {report['total_lines']} lines",
        (
            f"HUD samples: {report['hud_samples_count']} (coverage={coverage['status']}), "
            f"prompts: {coverage['prompt_samples_count']}, "
            f"matched rules: {len(report['matched_rules'])}, "
            f"inputs: {summary['total_records']} "
            f"(ack={summary['acknowledged_true']}, unack={summary['acknowledged_false']}, "
            f"unknown={summary['acknowledged_unknown']}, "
            f"releases={summary['release_count']}, next={summary['next_count']})"
        ),
        f"Prompt rejections: {report['prompt_rejection_counts'] or 'none'}",
        f"Skipped Chain windows without acknowledged input: {len(report.get('skipped_chains', []))} (incomplete={len(report.get('incomplete_chain_windows', []))})",
        f"Dodge guard blocks: {report['dodge_blocking_guard_counts'] or 'none'}",
        f"Stall windows (>={args.stall_seconds:g}s): {len(report['stall_windows'])}",
    ]
    if 'preset_replay' in report:
        pr = report['preset_replay']
        lines.append(
            f"Preset replay: {pr['matched_step_count']}/{pr['replayed_step_count']} matched; "
            f"missing trace signals ({len(pr['missing_trace_signals'])}): "
            f"{', '.join(pr['missing_trace_signals']) or 'none'}"
        )
    for warning in coverage['warnings']:
        lines.append(f'Warning: {warning}')
    return payload, '\n'.join(lines)


def _cmd_install(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    preset_path = Path(args.preset)
    touch = not args.no_touch
    preset = _load_preset_or_compile(preset_path, check_touch=touch)
    backup_dir = Path(args.backup_dir) if args.backup_dir else None
    work_dir = Path(args.work_dir) if args.work_dir else None
    with _override_work_dir(work_dir):
        outcome = install_preset(
            args.name,
            preset,
            replace=bool(args.replace),
            backup_dir=backup_dir,
            check_touch=touch,
        )
    payload = {
        'ok': True,
        'command': 'install',
        'name': outcome.name,
        'path': outcome.path,
        'sha256': outcome.sha256,
        'replaced': outcome.replaced,
        'backup_path': outcome.backup_path,
    }
    text = f"Installed {outcome.name!r} -> {outcome.path} (replaced={outcome.replaced}"
    if outcome.backup_path:
        text += f", backup={outcome.backup_path}"
    text += ')'
    return payload, text


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        '--json',
        action='store_true',
        default=False,
        help='Emit machine-readable JSON output.',
    )

    parser = argparse.ArgumentParser(
        prog='python -m zzz_od.application.battle_assistant.combo_editor',
        description='Headless OneDragon Auto Battle combo authoring CLI.',
    )
    parser.add_argument(
        '--json',
        dest='global_json',
        action='store_true',
        default=False,
        help='Emit machine-readable JSON output.',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_signals = sub.add_parser(
        'signals',
        parents=[common],
        help='List detectable HUD, prompt, dodge, and abnormal signals for a team.',
    )
    p_signals.add_argument(
        '--team',
        nargs='+',
        required=True,
        help='Comma- or space-separated list of 1-3 AgentEnum agent_id values.',
    )
    p_signals.add_argument(
        '--no-abnormal',
        action='store_true',
        help='Exclude target abnormal status signals.',
    )
    p_signals.add_argument(
        '--no-dodge',
        action='store_true',
        help='Exclude dodge flash signals.',
    )

    p_validate = sub.add_parser(
        'validate',
        parents=[common],
        help='Validate a team description (.combo.yml) or native preset (.yml).',
    )
    p_validate.add_argument('file', help='Path to the YAML file to validate.')
    p_validate.add_argument(
        '--kind',
        choices=('auto', 'team', 'preset'),
        default='auto',
        help='Explicitly select file schema or auto-detect.',
    )
    p_validate.add_argument(
        '--no-touch',
        action='store_true',
        help='Skip PlayCover touch-route validation.',
    )

    p_generate = sub.add_parser(
        'generate',
        parents=[common],
        help='Compile a YAML team description into a validated native preset.',
    )
    p_generate.add_argument('team_file', help='Path to the team description YAML.')
    p_generate.add_argument(
        '-o', '--output', required=True, help='Destination path for native preset YAML.'
    )
    p_generate.add_argument(
        '--no-touch',
        action='store_true',
        help='Skip PlayCover touch-route validation.',
    )

    p_sim = sub.add_parser(
        'simulate',
        parents=[common],
        help='Simulate one or more snapshots against a preset or team description.',
    )
    p_sim.add_argument('preset', help='Path to a native preset or team description YAML.')
    p_sim.add_argument(
        '--state',
        required=True,
        help='Inline JSON snapshot/steps, @path/to/file.json, or - for stdin.',
    )
    p_sim.add_argument(
        '--events',
        default='',
        help='Optional comma-separated trigger events (e.g. 按键可用-快速支援).',
    )

    p_replay = sub.add_parser(
        'replay',
        parents=[common],
        help='Summarize an OD_PLAYCOVER_TRACE log and optionally replay against a preset.',
    )
    p_replay.add_argument('trace_file', help='Path to log or trace file.')
    p_replay.add_argument(
        '--preset',
        default='',
        help='Optional preset or team description YAML to step across recorded HUD samples.',
    )
    p_replay.add_argument(
        '--stall-seconds',
        type=float,
        default=5.0,
        help='Minimum gap in seconds to flag as a combat stall window (default: 5.0).',
    )

    p_install = sub.add_parser(
        'install',
        parents=[common],
        help='Validate and publish a preset into config/auto_battle with backup support.',
    )
    p_install.add_argument(
        'preset', help='Path to a native preset or team description YAML.'
    )
    p_install.add_argument(
        '--name', required=True, help='Plain preset name (without .yml suffix).'
    )
    p_install.add_argument(
        '--replace',
        action='store_true',
        help='Back up and overwrite an existing plain <name>.yml preset.',
    )
    p_install.add_argument(
        '--backup-dir',
        default='',
        help='Directory for timestamped backups on --replace (default: .debug/combo_backups).',
    )
    p_install.add_argument(
        '--work-dir',
        default='',
        help='Optional OneDragon workspace root override.',
    )
    p_install.add_argument(
        '--no-touch',
        action='store_true',
        help='Skip PlayCover touch-route validation.',
    )

    return parser


_DISPATCH = {
    'signals': _cmd_signals,
    'validate': _cmd_validate,
    'generate': _cmd_generate,
    'simulate': _cmd_simulate,
    'replay': _cmd_replay,
    'install': _cmd_install,
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    as_json = bool(getattr(args, 'json', False) or getattr(args, 'global_json', False))
    handler = _DISPATCH[args.command]
    try:
        payload, text = handler(args)
    except ValueError as exc:
        if as_json:
            print(
                json.dumps(
                    {'ok': False, 'command': args.command, 'error': str(exc)},
                    ensure_ascii=False,
                )
            )
        else:
            print(f'Error: {exc}', file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
