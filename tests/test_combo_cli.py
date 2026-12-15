"""Verify the headless combo CLI, Qt-free imports, simulation, trace replay, and safe install."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.auto_battle_config import (
    get_auto_battle_op_config_list,
)
from zzz_od.application.battle_assistant.combo_editor import storage
from zzz_od.application.battle_assistant.combo_editor.cli import main
from zzz_od.application.battle_assistant.combo_editor.model import (
    Rule,
    Step,
    compile_preset,
)
from zzz_od.application.battle_assistant.combo_editor.storage import (
    install_preset,
    load_draft,
)

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'src'
REMIELLE_DESC = ROOT / 'config' / 'combo_teams' / 'remielle_m2_phoenix_velina.combo.yml'
MIYABI_DESC = Path(__file__).parent / 'fixtures' / 'miyabi_burnice_soukaku.combo.yml'


def run_cli(
    *args: str, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    code = main(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def run_cli_json(
    *args: str, capsys: pytest.CaptureFixture[str], expect_code: int = 0
) -> dict[str, Any]:
    code, out, err = run_cli(*args, '--json', capsys=capsys)
    assert code == expect_code, (out, err)
    assert err == ''
    return json.loads(out)


def playcover_line(event: str, **fields: Any) -> str:
    rendered = ' '.join(f'{key}={value!r}' for key, value in fields.items())
    return f'[12:00:00.000] [trace_test.py 1] [INFO]: PlayCover trace {event} {rendered}'


def write_replay_trace(path: Path, lines: list[str]) -> None:
    newline = chr(10)
    path.write_text(newline.join(lines) + newline, encoding='utf-8')


def chain_offer_line(captured_at: float, target: str = '菲欧妮') -> str:
    return playcover_line(
        'prompt_observed',
        captured_at=captured_at,
        status='recognized',
        targets={'按键-连携技-右': (target, (1499, 876))},
        offer_captured_at=captured_at,
    )


def chain_clear_line(captured_at: float, offer_captured_at: float) -> str:
    return playcover_line(
        'chain_offer_cleared',
        captured_at=captured_at,
        offer_captured_at=offer_captured_at,
    )


def chain_input_line(
    offer_captured_at: float | None,
    acknowledged: bool | None,
    *,
    target: str = '菲欧妮',
    attempted_at: float | None = None,
    submitted_at: float | None = None,
    outcome: str | None = None,
) -> str:
    fields: dict[str, Any] = {
        'action': '按键-连携技-右',
        'target': target,
        'acknowledged': acknowledged,
    }
    if outcome is not None:
        fields['outcome'] = outcome
    if offer_captured_at is not None:
        fields['captured_at'] = offer_captured_at
    if attempted_at is not None:
        fields['attempted_at'] = attempted_at
    if submitted_at is not None:
        fields['submitted_at'] = submitted_at
    return playcover_line('prompt_input', **fields)


def test_cli_subprocess_never_imports_qt_or_gui_packages(tmp_path: Path) -> None:
    preset_out = tmp_path / 'remielle.yml'
    script = (
        'import sys\n'
        'from zzz_od.application.battle_assistant.combo_editor.cli import main\n'
        f'assert main(["generate", {str(REMIELLE_DESC)!r}, "-o", {str(preset_out)!r}, "--json"]) == 0\n'
        f'assert main(["simulate", {str(preset_out)!r}, "--state", '
        '\'{"前台-蕾米埃尔": 1, "后台-1-菲欧妮": 1, "后台-2-维琳娜": 1, "蕾米埃尔-虚曜": 3}\', "--json"]) == 0\n'
        'forbidden = [m for m in sys.modules if m == "PySide6" or m.startswith(("PySide6.", "zzz_od.gui", "one_dragon_qt"))]\n'
        'assert forbidden == [], forbidden\n'
    )
    proc = subprocess.run(
        [sys.executable, '-c', script],
        cwd=str(ROOT),
        env={**os.environ, 'PYTHONPATH': str(SRC)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # Also verify `python -m zzz_od.application.battle_assistant.combo_editor` entrypoint.
    mod_proc = subprocess.run(
        [
            sys.executable,
            '-m',
            'zzz_od.application.battle_assistant.combo_editor',
            '--json',
            'signals',
            '--team',
            'remielle,phoenix,velina',
        ],
        cwd=str(ROOT),
        env={**os.environ, 'PYTHONPATH': str(SRC)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert mod_proc.returncode == 0, mod_proc.stderr
    parsed = json.loads(mod_proc.stdout)
    assert parsed['ok'] is True and parsed['command'] == 'signals'


def test_gui_simulation_and_presentation_reexports_are_preserved() -> None:
    from zzz_od.application.battle_assistant.combo_editor import (
        simulation as headless_sim,
    )
    from zzz_od.gui.view.battle_assistant.combo_editor import simulation as gui_sim
    from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
        action_label,
        choice_index,
        signal_label,
    )

    assert gui_sim.Preview is headless_sim.Preview
    assert gui_sim.Result is headless_sim.Result
    assert callable(choice_index)
    assert callable(action_label) and callable(signal_label)


def test_cli_signals_human_json_and_errors(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run_cli(
        'signals', '--team', 'hoshimi_miyabi', 'burnice_white', 'soukaku', capsys=capsys
    )
    assert code == 0 and err == ''
    assert '雅-落霜' in out and '柏妮思-燃点' in out and '苍角-涡流' in out

    data = run_cli_json(
        'signals',
        '--team',
        'remielle,phoenix,velina',
        '--no-abnormal',
        '--no-dodge',
        capsys=capsys,
    )
    assert data['dodge_signals'] == []
    assert data['abnormal_signals'] == []
    assert [row['agent_id'] for row in data['team']] == ['remielle', 'phoenix', 'velina']

    bad = run_cli_json('signals', '--team', 'unknown_agent', capsys=capsys, expect_code=1)
    assert bad['ok'] is False and 'agent_id' in bad['error']


def test_cli_generate_and_validate_team_and_preset_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remielle_out = tmp_path / 'remielle.yml'
    gen = run_cli_json('generate', str(REMIELLE_DESC), '-o', str(remielle_out), capsys=capsys)
    assert gen['ok'] is True and gen['scene_count'] == 4 and remielle_out.is_file()

    val_team = run_cli_json('validate', str(MIYABI_DESC), capsys=capsys)
    assert val_team['kind'] == 'team' and val_team['scene_count'] == 4

    val_preset = run_cli_json('validate', str(remielle_out), capsys=capsys)
    assert val_preset['kind'] == 'preset' and val_preset['leaf_count'] == gen['leaf_count']

    # Desktop-only Previous switch fails touch validation by default, passes with --no-touch.
    desktop_only = compile_preset(
        ['remielle', 'phoenix'],
        {'Swap': [Step('basic')]},
        [Rule('remielle', 'Swap')],
    )
    desktop_only['scenes'][0]['handlers'][0]['operations'] = [
        {'op_name': '按键-切换角色-上一个'}
    ]
    desktop_file = tmp_path / 'desktop.yml'
    desktop_file.write_text(yaml.safe_dump(desktop_only, allow_unicode=True), encoding='utf-8')

    rejected = run_cli_json('validate', str(desktop_file), capsys=capsys, expect_code=1)
    assert rejected['ok'] is False and 'PlayCover' in rejected['error']

    allowed = run_cli_json('validate', str(desktop_file), '--no-touch', capsys=capsys)
    assert allowed['ok'] is True and allowed['touch_checked'] is False


def test_cli_generate_guards_same_file_existing_targets_symlinks_and_auto_battle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    team_copy = tmp_path / 'team.yml'
    original_team_bytes = MIYABI_DESC.read_bytes()
    team_copy.write_bytes(original_team_bytes)

    # 1. In-place `generate team.yml -o team.yml` is refused and preserves input bytes.
    same = run_cli_json(
        'generate', str(team_copy), '-o', str(team_copy), capsys=capsys, expect_code=1
    )
    assert same['ok'] is False and 'input team description' in same['error']
    assert team_copy.read_bytes() == original_team_bytes

    # 2. Case-alias and hardlink to the input team file are refused.
    case_alias = tmp_path / 'TEAM.YML'
    case_res = run_cli_json(
        'generate', str(team_copy), '-o', str(case_alias), capsys=capsys, expect_code=1
    )
    assert case_res['ok'] is False
    assert team_copy.read_bytes() == original_team_bytes

    hardlink = tmp_path / 'hardlink_team.yml'
    os.link(team_copy, hardlink)
    link_res = run_cli_json(
        'generate', str(team_copy), '-o', str(hardlink), capsys=capsys, expect_code=1
    )
    assert link_res['ok'] is False
    assert team_copy.read_bytes() == original_team_bytes

    # 3. Existing unrelated output file is never overwritten by generate.
    unrelated = tmp_path / 'unrelated.yml'
    unrelated.write_text('keep: true\n', encoding='utf-8')
    over = run_cli_json(
        'generate', str(team_copy), '-o', str(unrelated), capsys=capsys, expect_code=1
    )
    assert over['ok'] is False and 'overwrite' in over['error']
    assert unrelated.read_text(encoding='utf-8') == 'keep: true\n'

    # 4. Live symlinks and dangling symlinks are refused without creating targets.
    missing_target = tmp_path / 'never_created.yml'
    dangling = tmp_path / 'dangling.yml'
    dangling.symlink_to(missing_target)
    dang_res = run_cli_json(
        'generate', str(team_copy), '-o', str(dangling), capsys=capsys, expect_code=1
    )
    assert dang_res['ok'] is False and 'symlink' in dang_res['error']
    assert not missing_target.exists()

    # 5. Any `config/auto_battle` directory (direct or via directory symlink) is refused.
    isolated_ab = tmp_path / 'isolated-case' / 'config' / 'auto_battle'
    isolated_ab.mkdir(parents=True)
    existing_preset = isolated_ab / 'existing.yml'
    existing_preset.write_text('team_list: [["蕾米埃尔"]]\n', encoding='utf-8')
    ab_res = run_cli_json(
        'generate',
        str(team_copy),
        '-o',
        str(existing_preset),
        capsys=capsys,
        expect_code=1,
    )
    assert ab_res['ok'] is False and 'auto_battle' in ab_res['error']
    assert existing_preset.read_text(encoding='utf-8') == 'team_list: [["蕾米埃尔"]]\n'

    ab_fresh = run_cli_json(
        'generate',
        str(team_copy),
        '-o',
        str(isolated_ab / 'brand_new.yml'),
        capsys=capsys,
        expect_code=1,
    )
    assert ab_fresh['ok'] is False and 'install' in ab_fresh['error']

    alias_dir = tmp_path / 'preset_alias'
    alias_dir.symlink_to(isolated_ab)
    alias_res = run_cli_json(
        'generate',
        str(team_copy),
        '-o',
        str(alias_dir / 'via_alias.yml'),
        capsys=capsys,
        expect_code=1,
    )
    assert alias_res['ok'] is False and 'auto_battle' in alias_res['error']


def test_cli_simulate_single_and_multistep_states(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    preset_file = tmp_path / 'remielle.yml'
    run_cli_json('generate', str(REMIELLE_DESC), '-o', str(preset_file), capsys=capsys)

    # Single inline snapshot on Remielle.
    single = run_cli_json(
        'simulate',
        str(preset_file),
        '--state',
        json.dumps(
            {
                '前台-蕾米埃尔': 1,
                '后台-1-菲欧妮': 1,
                '后台-2-维琳娜': 1,
                '蕾米埃尔-虚曜': 3,
                '蕾米埃尔-浮晖': 0,
            }
        ),
        capsys=capsys,
    )
    assert single['matched'] is True
    assert single['debug_name'] == 'Spend observed Voidflare'
    assert '自定义-Remielle spend attempted' in single['active_flags']

    # Multi-step @file simulation across Velina's Windbloom progression.
    steps_file = tmp_path / 'velina_steps.json'
    base_lineup = {'前台-维琳娜': 1, '后台-1-蕾米埃尔': 1, '后台-2-菲欧妮': 1}
    steps_file.write_text(
        json.dumps(
            {
                'steps': [
                    {
                        'signals': {
                            **base_lineup,
                            '维琳娜-风华': 0,
                            '维琳娜-特殊技可用': 1,
                        }
                    },
                    {
                        'advance': 0.2,
                        'signals': {
                            **base_lineup,
                            '维琳娜-风华': 0,
                            '维琳娜-特殊技可用': 1,
                        },
                    },
                    {
                        'advance': 0.2,
                        'signals': {
                            **base_lineup,
                            '维琳娜-风华': 46,
                            '维琳娜-特殊技可用': 1,
                        },
                    },
                    {
                        'advance': 0.2,
                        'signals': {
                            **base_lineup,
                            '维琳娜-风华': 95,
                        },
                    },
                ]
            }
        ),
        encoding='utf-8',
    )
    multi = run_cli_json(
        'simulate', str(REMIELLE_DESC), '--state', f'@{steps_file}', capsys=capsys
    )
    assert [step['debug_name'] for step in multi['steps']] == [
        'Build first Windbloom stage',
        None,
        'Build second Windbloom stage',
        'Eye of the Storm',
    ]

    # Triggered Dodge event simulation.
    dodge = run_cli_json(
        'simulate',
        str(preset_file),
        '--events',
        '闪避识别-黄光',
        '--state',
        json.dumps({'闪避识别-黄光': {'age': 0.1, 'value': 1}}),
        capsys=capsys,
    )
    assert dodge['matched'] is True
    assert dodge['debug_name'] == 'Dodge attack flash outside holds'


def test_cli_replay_parses_trace_detects_stalls_and_reports_missing_signals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'playcover_trace.log'
    trace_lines = [
        "[12:00:00.100] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=100.0 age_ms=12 front='velina' reserves=('remielle', 'phoenix') voidflare=0 windbloom=0 special_detected=True special_published=True",
        "[12:00:00.105] [auto_battle_operator.py 201] [INFO]: PlayCover trace rule_matched matched_at=100.01 trigger='routine' rule='Build first Windbloom stage ← Velina' operations=('设置状态 自定义-Velina ex_first attempted', '按键-特殊攻击') display_hud={'captured_at': 100.0, 'age_ms': 10, 'front': 'velina'}",
        "[12:00:00.106] [button_dispatch.py 44] [INFO]: PlayCover trace input_request input_id=1 action='按键-特殊攻击' mode='tap' hold_seconds=None",
        "[12:00:00.130] [btn_common.py 206] [INFO]: PlayCover trace special_tap_result input_id=1 outcome='acknowledged' written_at=100.012 reply_at=100.018 returned_at=100.020",
        "[12:00:00.500] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=100.5 age_ms=10 front='velina' reserves=('remielle', 'phoenix') voidflare=0 windbloom=92 special_detected=False special_published=False",
        "[12:00:00.510] [auto_battle_operator.py 390] [INFO]: PlayCover trace dodge_rejected checked_at=100.51 trigger='闪避识别-黄光' cue_recorded_at=100.48 cue_age_ms=30 guards={'hold_marker_active': True, 'fan_window_active': False, 'cue_age_ok': True}",
        "[12:00:00.900] [auto_battle_context.py 1140] [INFO]: PlayCover trace prompt_observed captured_at=100.9 status='recognized' targets=(('ASSIST', '菲欧妮'),) team_observed_at=100.5",
        "[12:00:00.920] [auto_battle_context.py 880] [INFO]: PlayCover trace prompt_rejected action='按键-快速支援' target='菲欧妮' phase='hid_guard' reason='stale_team'",
        "[12:00:02.000] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=102.0 age_ms=15 front='remielle' reserves=('phoenix', 'velina') voidflare=0 windbloom=0 special_detected=None special_published=None radiance=40",
        "[12:00:08.500] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=108.5 age_ms=15 front='remielle' reserves=('phoenix', 'velina') voidflare=0 windbloom=0 special_detected=None special_published=None radiance=40",
    ]
    trace_file.write_text('\n'.join(trace_lines) + '\n', encoding='utf-8')

    rep = run_cli_json(
        'replay',
        str(trace_file),
        '--preset',
        str(REMIELLE_DESC),
        '--stall-seconds',
        '5.0',
        capsys=capsys,
    )
    assert rep['trace_events_count'] == 10
    assert len(rep['matched_rules']) == 1
    assert rep['matched_rules'][0]['rule'] == 'Build first Windbloom stage ← Velina'
    assert rep['inputs'][0]['acknowledged'] is True
    assert rep['prompt_rejection_counts'] == {'stale_team': 1}
    assert rep['dodge_blocking_guard_counts'] == {'hold_marker_active': 1}
    assert len(rep['stall_windows']) == 1
    assert rep['stall_windows'][0]['duration_seconds'] >= 6.0

    pr = rep['preset_replay']
    assert pr['replayed_step_count'] == 5
    assert pr['steps'][0]['debug_name'] == 'Build first Windbloom stage'
    assert '蕾米埃尔-终结技可用' in pr['missing_trace_signals']
    assert '目标-异常-灼烧' in pr['missing_trace_signals']

    # Replaying against Miyabi/Burnice/Soukaku explicitly reports their missing resource gauges.
    miyabi_rep = run_cli_json(
        'replay', str(trace_file), '--preset', str(MIYABI_DESC), capsys=capsys
    )
    missing = miyabi_rep['preset_replay']['missing_trace_signals']
    assert {'雅-落霜', '柏妮思-燃点', '苍角-涡流'} <= set(missing)


def test_cli_replay_real_prompt_observed_dict_and_chain_hud_resumed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'real_prompt_and_recovery.log'
    trace_lines = [
        "[10:58:22.141] [button_dispatch.py 32] [INFO]: PlayCover trace hud_observed captured_at=1797220701.240 age_ms=200 front='remielle' reserves=('phoenix', 'velina') voidflare=0 windbloom=0 special_detected=None special_published=None radiance=97 pyre=105 ascension=0",
        "[10:58:22.800] [button_dispatch.py 32] [INFO]: PlayCover trace hud_observed captured_at=1797220701.850 age_ms=180 front='remielle' reserves=('phoenix', 'velina') voidflare=0 windbloom=0 special_detected=None special_published=None radiance=97 pyre=105 ascension=0",
        # Throttled HUD: captured_at is ~3.3s after last hud_observed, but team_observed_at is 0.68s fresh (<= 0.8s Chain limit).
        "[10:58:25.442] [button_dispatch.py 32] [INFO]: PlayCover trace prompt_observed captured_at=1797220705.17501 targets={'按键-连携技-左': ('维琳娜', (421, 876)), '按键-连携技-右': ('菲欧妮', (1498, 876))} checked_at=1797220705.441942 offer_captured_at=1797220705.17501 offer_age_ms=267 team_observed_at=1797220704.493001 team_last_touch_at=-1 team_age_ms=949",
        # Non-dispatchable prompt status is ignored by preset_replay.
        "[10:58:25.550] [button_dispatch.py 32] [INFO]: PlayCover trace prompt_observed captured_at=1797220705.300 status='no_eligible_target' targets={}",
        # Missed-Chain HUD return publishes PLAYCOVER_MISSED_CHAIN_HUD and triggers Phoenix handoff recovery.
        "[10:58:26.500] [button_dispatch.py 32] [INFO]: PlayCover trace chain_hud_resumed in_battle=True agent_publish_done_ms=236.3 checked_at=1797220706.500 offer_captured_at=1797220705.17501 offer_age_ms=1325 team_observed_at=1797220706.200 team_last_touch_at=-1 team_age_ms=300 captured_at=1797220706.200 age_ms=300 front='remielle' reserves=('phoenix', 'velina') voidflare=0 windbloom=0 special_detected=None special_published=None radiance=97 pyre=105 ascension=0 pending_target=None",
    ]
    trace_file.write_text('\n'.join(trace_lines) + '\n', encoding='utf-8')

    rep = run_cli_json(
        'replay', str(trace_file), '--preset', str(REMIELLE_DESC), capsys=capsys
    )
    assert rep['hud_coverage']['prompt_samples_count'] == 2
    assert rep['hud_coverage']['chain_hud_resumed_count'] == 1

    pr = rep['preset_replay']
    assert pr['replayed_step_count'] == 4
    assert [step['source_event'] for step in pr['steps']] == [
        'hud_observed',
        'hud_observed',
        'prompt_observed',
        'chain_hud_resumed',
    ]
    assert pr['steps'][0]['debug_name'] == 'Check Shift after refill'
    assert pr['steps'][1]['debug_name'] == 'Shift after refill'
    assert pr['steps'][2]['matched'] is True
    assert pr['steps'][2]['debug_name'] == 'Chain from 蕾米埃尔 to 菲欧妮 on right'
    assert pr['steps'][3]['matched'] is True
    assert pr['steps'][3]['debug_name'] == 'Recover one Phoenix handoff after missed Chain'


def test_cli_replay_tristate_acknowledged_and_input_results(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'inputs_trace.log'
    trace_lines = [
        "[12:00:00.000] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=200.0 age_ms=10 front='remielle' reserves=('phoenix', 'velina') voidflare=0 radiance=97",
        # Unacknowledged prompt_input must stay False and must NOT suppress stall detection.
        "[12:00:02.000] [auto_battle_context.py 974] [INFO]: PlayCover trace prompt_input action='按键-快速支援' target='菲欧妮' captured_at=201.9 attempted_at=202.0 submitted_at=None acknowledged=False",
        # Unknown write_unconfirmed button_input without explicit bool acknowledged -> None (not False).
        "[12:00:03.000] [button_dispatch.py 44] [INFO]: PlayCover trace input_request input_id=10 action='按键-普通攻击' mode='tap' hold_seconds=None",
        "[12:00:03.050] [btn_common.py 206] [INFO]: PlayCover trace button_input input_id=10 outcome='write_unconfirmed' attempted_at=203.0 returned_at=203.05",
        "[12:00:06.500] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=206.5 age_ms=12 front='remielle' reserves=('phoenix', 'velina') voidflare=0 radiance=97",
        # Hold press + release_result accounting.
        "[12:00:07.000] [button_dispatch.py 44] [INFO]: PlayCover trace input_request input_id=11 action='按键-特殊攻击' mode='press' hold_seconds=2.0",
        "[12:00:07.100] [zzz_pc_controller.py 379] [INFO]: PlayCover trace press_result input_id=11 pressed=True submitted_at=207.08 returned_at=207.10",
        "[12:00:09.150] [zzz_pc_controller.py 436] [INFO]: PlayCover trace release_result input_id=11 outcome='returned' requested_at=209.134 returned_at=209.135 held_seconds=2.054",
        # Next acknowledged vs write_unconfirmed + next_state_discarded + input_error.
        "[12:00:10.000] [button_dispatch.py 44] [INFO]: PlayCover trace input_request input_id=12 action='按键-切换角色-下一个' mode='tap' hold_seconds=None",
        "[12:00:10.200] [auto_battle_context.py 578] [INFO]: PlayCover trace next_result input_id=12 outcome='acknowledged' requested_at=210.01 submitted_at=210.18 write_attempted_at=210.18 predicted_target='phoenix'",
        "[12:00:11.000] [button_dispatch.py 44] [INFO]: PlayCover trace input_request input_id=13 action='按键-切换角色-下一个' mode='tap' hold_seconds=None",
        "[12:00:11.200] [auto_battle_context.py 578] [INFO]: PlayCover trace next_result input_id=13 outcome='write_unconfirmed' requested_at=211.01 submitted_at=None write_attempted_at=211.15 predicted_target='velina'",
        "[12:00:11.210] [auto_battle_context.py 591] [INFO]: PlayCover trace next_state_discarded input_id=13 reason='session_changed'",
        "[12:00:12.000] [button_dispatch.py 44] [INFO]: PlayCover trace input_request input_id=14 action='按键-终结技' mode='tap' hold_seconds=None",
        "[12:00:12.050] [button_dispatch.py 61] [INFO]: PlayCover trace input_error input_id=14 error='RuntimeError'",
        "[12:00:12.500] [auto_battle_context.py 974] [INFO]: PlayCover trace prompt_input action='按键-快速支援' target='菲欧妮' captured_at=212.4 attempted_at=212.5 submitted_at=212.51 acknowledged=True",
    ]
    trace_file.write_text('\n'.join(trace_lines) + '\n', encoding='utf-8')

    rep = run_cli_json(
        'replay', str(trace_file), '--stall-seconds', '5.0', capsys=capsys
    )
    by_event = {(row['event'], row.get('input_id')): row for row in rep['inputs']}

    prompt_rows = [row for row in rep['inputs'] if row['event'] == 'prompt_input']
    assert [row['acknowledged'] for row in prompt_rows] == [False, True]
    assert [row['outcome'] for row in prompt_rows] == ['unacknowledged', 'acknowledged']

    assert by_event[('button_input', 10)]['acknowledged'] is None
    assert by_event[('press_result', 11)]['acknowledged'] is True
    assert by_event[('release_result', 11)]['held_seconds'] == 2.054
    assert by_event[('release_result', 11)]['acknowledged'] is True
    assert by_event[('next_result', 12)]['acknowledged'] is True
    assert by_event[('next_result', 13)]['acknowledged'] is None
    assert by_event[('input_error', 14)]['acknowledged'] is False
    assert by_event[('input_error', 14)]['error'] == 'RuntimeError'

    # Unacknowledged prompt_input and write_unconfirmed button_input between 200.0 and 206.5 did NOT count as activity.
    assert len(rep['stall_windows']) == 1
    assert rep['stall_windows'][0]['duration_seconds'] == 6.5

    assert rep['release_results'] == [
        {
            'line': 8,
            'input_id': 11,
            'action': '按键-特殊攻击',
            'requested_hold_seconds': 2.0,
            'held_seconds': 2.054,
            'outcome': 'returned',
            'acknowledged': True,
            'error': None,
        }
    ]
    assert rep['next_results'] == [
        {
            'line': 10,
            'input_id': 12,
            'action': '按键-切换角色-下一个',
            'predicted_target': 'phoenix',
            'outcome': 'acknowledged',
            'acknowledged': True,
            'reason': None,
        },
        {
            'line': 12,
            'input_id': 13,
            'action': '按键-切换角色-下一个',
            'predicted_target': 'velina',
            'outcome': 'write_unconfirmed',
            'acknowledged': None,
            'reason': None,
        },
    ]
    assert rep['next_state_discarded'] == [
        {
            'line': 13,
            'input_id': 13,
            'action': '按键-切换角色-下一个',
            'reason': 'session_changed',
        }
    ]
    assert rep['input_summary'] == {
        'total_records': 8,
        'acknowledged_true': 4,
        'acknowledged_false': 2,
        'acknowledged_unknown': 2,
        'release_count': 1,
        'next_count': 2,
    }


def test_cli_replay_flags_zero_hud_and_missing_gauge_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zero_hud_file = tmp_path / 'zero_hud.log'
    zero_hud_file.write_text(
        "[12:00:00.100] [auto_battle_operator.py 414] [INFO]: PlayCover trace velina_rule_miss checked_at=300.0 outcome='no_match'\n"
        "[12:00:01.000] [auto_battle_context.py 880] [INFO]: PlayCover trace prompt_rejected action='按键-快速支援' target='菲欧妮' phase='hid_guard' reason='stale_team'\n",
        encoding='utf-8',
    )
    zero_rep = run_cli_json('replay', str(zero_hud_file), capsys=capsys)
    assert zero_rep['hud_samples_count'] == 0
    assert zero_rep['stall_windows'] == []
    assert zero_rep['hud_coverage']['status'] == 'no_hud_samples'
    assert zero_rep['hud_coverage']['warnings']
    assert any(
        'Zero hud_observed samples' in warning
        for warning in zero_rep['hud_coverage']['warnings']
    )

    code, text_out, text_err = run_cli('replay', str(zero_hud_file), capsys=capsys)
    assert code == 0 and text_err == ''
    assert 'coverage=no_hud_samples' in text_out
    assert 'Warning: Zero hud_observed samples' in text_out

    partial_hud_file = tmp_path / 'partial_hud.log'
    partial_hud_file.write_text(
        "[12:00:00.100] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=400.0 age_ms=20 front='phoenix' reserves=('velina', 'remielle') voidflare=3 radiance=None pyre=112 ascension=0 windbloom=0\n",
        encoding='utf-8',
    )
    partial_rep = run_cli_json('replay', str(partial_hud_file), capsys=capsys)
    assert partial_rep['hud_coverage']['status'] == 'partial'
    assert partial_rep['hud_coverage']['missing_gauge_samples_count'] == 1
    assert any(
        'None for at least one HUD gauge' in warning
        for warning in partial_rep['hud_coverage']['warnings']
    )

    complete_hud_file = tmp_path / 'complete_hud.log'
    complete_hud_file.write_text(
        "[12:00:00.100] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=500.0 age_ms=20 front='phoenix' reserves=('velina', 'remielle') voidflare=3 radiance=60 pyre=112 ascension=0 windbloom=0\n",
        encoding='utf-8',
    )
    complete_rep = run_cli_json('replay', str(complete_hud_file), capsys=capsys)
    assert complete_rep['hud_coverage']['status'] == 'complete'
    assert complete_rep['hud_coverage']['warnings'] == []


def test_cli_install_backup_replace_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    work = tmp_path / 'work'
    presets_dir = work / 'config' / 'auto_battle'
    presets_dir.mkdir(parents=True)

    v1 = compile_preset(['remielle'], {'Hit': [Step('basic')]}, [Rule('remielle', 'Hit')])
    v2 = compile_preset(['remielle'], {'Hit': [Step('special')]}, [Rule('remielle', 'Hit')])
    f1 = tmp_path / 'v1.yml'
    f2 = tmp_path / 'v2.yml'
    f1.write_text(yaml.safe_dump(v1, allow_unicode=True, sort_keys=False), encoding='utf-8')
    f2.write_text(yaml.safe_dump(v2, allow_unicode=True, sort_keys=False), encoding='utf-8')

    # 1. Fresh install succeeds without backup.
    first = run_cli_json(
        'install',
        str(f1),
        '--name',
        'Agent Combo',
        '--work-dir',
        str(work),
        capsys=capsys,
    )
    installed_path = Path(first['path'])
    assert first['replaced'] is False and first['backup_path'] is None
    assert installed_path.is_file()
    original_installed_bytes = installed_path.read_bytes()

    # 2. Second install without --replace fails and leaves file untouched.
    refused = run_cli_json(
        'install',
        str(f2),
        '--name',
        'Agent Combo',
        '--work-dir',
        str(work),
        capsys=capsys,
        expect_code=1,
    )
    assert refused['ok'] is False and '--replace' in refused['error']
    assert installed_path.read_bytes() == original_installed_bytes

    # 3. Install with --replace writes timestamped backup outside config/auto_battle and updates target.
    replaced = run_cli_json(
        'install',
        str(f2),
        '--name',
        'Agent Combo',
        '--replace',
        '--work-dir',
        str(work),
        capsys=capsys,
    )
    assert replaced['replaced'] is True and replaced['backup_path'] is not None
    backup_file = Path(replaced['backup_path'])
    assert backup_file.is_file()
    assert backup_file.parent == work / '.debug' / 'combo_backups'
    assert backup_file.read_bytes() == original_installed_bytes

    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(work))
    assert load_draft('Agent Combo') == v2
    assert [item.value for item in get_auto_battle_op_config_list('auto_battle')] == [
        'Agent Combo'
    ]

    # 4. Shipped .sample.yml / .merged.yml presets cannot be overwritten even with --replace.
    (presets_dir / 'Shipped.sample.yml').write_bytes(original_installed_bytes)
    shipped_err = run_cli_json(
        'install',
        str(f2),
        '--name',
        'Shipped',
        '--replace',
        '--work-dir',
        str(work),
        capsys=capsys,
        expect_code=1,
    )
    assert shipped_err['ok'] is False and '.sample/.merged' in shipped_err['error']

    # 5. If post-replace verification fails, original bytes are restored automatically.
    before_fail = installed_path.read_bytes()
    monkeypatch.setattr(
        storage,
        '_verify_saved',
        lambda _name, _data: (_ for _ in ()).throw(ValueError('simulated verify failure')),
    )
    with pytest.raises(ValueError, match='simulated verify failure'):
        install_preset('Agent Combo', v1, replace=True)
    assert installed_path.read_bytes() == before_fail


def test_cli_replay_prompt_rejection_timing_and_skipped_chain_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'chain_rejection_windows.log'
    trace_lines = [
        "[12:00:00.500] [auto_battle_agent_context.py 630] [INFO]: PlayCover trace hud_observed captured_at=100.5 age_ms=20 front='remielle' reserves=('phoenix', 'velina') voidflare=0 radiance=97 pyre=0 ascension=0 windbloom=0 special_detected=False special_published=False",
        "[12:00:01.000] [auto_battle_context.py 1140] [INFO]: PlayCover trace prompt_observed captured_at=101.0 status='recognized' targets={'按键-连携技-左': ('维琳娜', (421, 876)), '按键-连携技-右': ('菲欧妮', (1499, 876))} checked_at=101.4 offer_captured_at=101.0 offer_age_ms=400 team_observed_at=100.5 team_last_touch_at=-1 team_age_ms=900",
        "[12:00:01.250] [auto_battle_operator.py 339] [INFO]: PlayCover trace prompt_rejected phase='rule_match' reason='no_matching_branch' trigger='按键可用-连携技' trigger_captured_at=101.0 checked_at=101.25 offer_captured_at=101.0 offer_age_ms=250 team_observed_at=98.894 team_last_touch_at=-1 team_age_ms=2356",
        "[12:00:01.400] [auto_battle_context.py 866] [INFO]: PlayCover trace prompt_rejected action='按键-连携技-右' target='菲欧妮' phase='preflight' reason='stale_team' preflight={'checked_at': 101.4, 'offer_captured_at': 101.0, 'offer_age_ms': 400, 'team_observed_at': 100.0, 'team_last_touch_at': -1, 'team_age_ms': 1400}",
        "[12:00:01.600] [auto_battle_context.py 988] [INFO]: PlayCover trace prompt_rejected action='按键-连携技-右' target='菲欧妮' phase='hid_guard' reason='stale_team' preflight={'checked_at': 101.5, 'offer_captured_at': 101.0, 'offer_age_ms': 500, 'team_observed_at': 100.0, 'team_last_touch_at': -1, 'team_age_ms': 1500} guard={'checked_at': 101.6, 'offer_captured_at': 101.0, 'offer_age_ms': 600, 'team_observed_at': 100.2, 'team_last_touch_at': -1, 'team_age_ms': 1400}",
        "[12:00:01.700] [auto_battle_context.py 974] [INFO]: PlayCover trace prompt_input action='按键-连携技-右' target='菲欧妮' captured_at=101.0 attempted_at=101.7 submitted_at=None outcome='write_unconfirmed'",
        "[12:00:01.800] [auto_battle_context.py 974] [INFO]: PlayCover trace prompt_input action='按键-连携技-右' target='菲欧妮' captured_at=101.0 attempted_at=101.8 submitted_at=None acknowledged=False",
        "[12:00:01.900] [auto_battle_context.py 974] [INFO]: PlayCover trace prompt_input action='按键-快速支援' target='菲欧妮' captured_at=101.0 attempted_at=101.9 submitted_at=101.91 acknowledged=True",
        "[12:00:02.800] [auto_battle_context.py 1250] [INFO]: PlayCover trace chain_offer_cleared captured_at=102.8 offer_expires_at=101.65 expired_by_clear=True in_battle=False observation='cleared' checked_at=102.9 offer_captured_at=101.0 offer_age_ms=1900 team_observed_at=100.5 team_last_touch_at=-1 team_age_ms=2400",
        "[12:00:03.000] [auto_battle_context.py 1257] [INFO]: PlayCover trace chain_hud_resumed in_battle=True checked_at=103.1 offer_captured_at=101.0 offer_age_ms=2100 team_observed_at=103.0 team_last_touch_at=-1 team_age_ms=100 captured_at=103.0 age_ms=100 front='remielle' reserves=('phoenix', 'velina') voidflare=0 radiance=97 pyre=0 ascension=0 windbloom=0 special_detected=False special_published=False pending_target=None",
        "[12:00:04.000] [auto_battle_context.py 1140] [INFO]: PlayCover trace prompt_observed captured_at=104.0 status='recognized' targets={'按键-连携技-右': ('菲欧妮', (1499, 876))} checked_at=104.1 offer_captured_at=104.0 offer_age_ms=100 team_observed_at=103.8 team_last_touch_at=-1 team_age_ms=300",
        "[12:00:04.100] [auto_battle_context.py 974] [INFO]: PlayCover trace prompt_input action='按键-连携技-右' target='菲欧妮' captured_at=104.0 attempted_at=104.1 submitted_at=104.11 acknowledged=True",
        "[12:00:04.800] [auto_battle_context.py 1250] [INFO]: PlayCover trace chain_offer_cleared captured_at=104.8 offer_expires_at=104.65 expired_by_clear=True in_battle=False observation='cleared' checked_at=104.9 offer_captured_at=104.0 offer_age_ms=900 team_observed_at=103.8 team_last_touch_at=104.11 team_age_ms=1100",
    ]
    trace_file.write_text('\n'.join(trace_lines) + '\n', encoding='utf-8')

    rep = run_cli_json('replay', str(trace_file), '--preset', str(REMIELLE_DESC), capsys=capsys)

    rule, preflight, hid_guard = rep['prompt_rejections']
    assert rule['phase'] == 'rule_match'
    assert rule['checked_at'] == 101.25
    assert rule['trigger_captured_at'] == 101.0
    assert rule['offer_age_ms'] == 250
    assert rule['team_age_ms'] == 2356
    assert rule['team_observed_at'] == 98.894
    assert rule['team_last_touch_at'] == -1

    assert preflight['phase'] == 'preflight'
    assert preflight['offer_age_ms'] == 400
    assert preflight['team_age_ms'] == 1400
    assert preflight['preflight']['checked_at'] == 101.4
    assert 'guard' not in preflight

    assert hid_guard['phase'] == 'hid_guard'
    assert hid_guard['offer_age_ms'] == 600
    assert hid_guard['team_age_ms'] == 1400
    assert hid_guard['team_observed_at'] == 100.2
    assert hid_guard['guard']['checked_at'] == 101.6
    assert hid_guard['preflight']['offer_age_ms'] == 500

    prompt_step = next(
        step for step in rep['preset_replay']['steps'] if step['source_event'] == 'prompt_observed'
    )
    assert prompt_step['timestamp'] == 101.0
    assert prompt_step['debug_name'] == 'Chain from 蕾米埃尔 to 菲欧妮 on right'

    assert len(rep['skipped_chains']) == 1
    skipped = rep['skipped_chains'][0]
    assert skipped['first_offer_line'] == 2
    assert skipped['first_offer_at'] == 101.0
    assert skipped['last_offer_at'] == 101.0
    assert skipped['offer_count'] == 1
    assert skipped['targets'] == {
        '按键-连携技-左': '维琳娜',
        '按键-连携技-右': '菲欧妮',
    }
    assert [item['phase'] for item in skipped['rejections']] == ['rule_match', 'preflight', 'hid_guard']
    assert skipped['cleared_at'] == 102.8
    assert skipped['hud_resumed_at'] == 103.0
    assert skipped['resumed_front'] == 'remielle'
    assert [item['acknowledged'] for item in skipped['chain_inputs']] == [None, False]
    assert [item['outcome'] for item in skipped['chain_inputs']] == ['write_unconfirmed', 'unacknowledged']
    assert all(item['action'] != '按键-快速支援' for item in skipped['chain_inputs'])


def test_cli_replay_reports_open_chain_window_at_eof(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'open_chain_eof.log'
    write_replay_trace(trace_file, [chain_offer_line(101.0)])

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    assert rep['skipped_chains'] == []
    assert rep['chain_windows'] == []
    assert len(rep['incomplete_chain_windows']) == 1
    incomplete = rep['incomplete_chain_windows'][0]
    assert incomplete['status'] == 'open_at_eof'
    assert incomplete['first_offer_at'] == 101.0
    assert incomplete['cleared_at'] is None
    assert incomplete['hud_resumed_at'] is None
    assert incomplete['resumed_front'] is None
    assert incomplete['recovery_source'] is None
    assert incomplete['controller_ack'] == 'no_write'


def test_cli_replay_direct_hud_recovery_and_same_frame_events_update_one_window(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'direct_chain_recovery.log'
    write_replay_trace(
        trace_file,
        [
            chain_offer_line(101.0),
            playcover_line('hud_observed', captured_at=102.2, front='phoenix'),
            chain_clear_line(102.2, 101.0),
            playcover_line(
                'chain_hud_resumed',
                captured_at=102.2,
                offer_captured_at=101.0,
                front='phoenix',
            ),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    assert len(rep['chain_windows']) == 1
    assert len(rep['skipped_chains']) == 1
    window = rep['chain_windows'][0]
    assert rep['skipped_chains'][0]['first_offer_at'] == window['first_offer_at']
    assert window['first_offer_at'] == 101.0
    assert window['cleared_at'] == 102.2
    assert window['hud_resumed_at'] == 102.2
    assert window['resumed_front'] == 'phoenix'
    assert window['recovery_source'] == 'chain_hud_resumed'
    assert window['disposition'] == 'skipped_no_write'
    assert rep['incomplete_chain_windows'] == []


def test_cli_replay_direct_hud_recovery_without_clear_does_not_fabricate_clear_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'direct_chain_recovery_no_clear.log'
    write_replay_trace(
        trace_file,
        [
            chain_offer_line(101.0),
            playcover_line('hud_observed', captured_at=102.2, front='phoenix'),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    assert len(rep['skipped_chains']) == 1
    window = rep['skipped_chains'][0]
    assert window['cleared_at'] is None
    assert window['hud_resumed_at'] == 102.2
    assert window['resumed_front'] == 'phoenix'
    assert window['recovery_source'] == 'hud_observed'


def test_cli_replay_ignores_queued_hud_frame_not_newer_than_chain_offer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'queued_hud_chain.log'
    write_replay_trace(
        trace_file,
        [
            chain_offer_line(110.0),
            playcover_line('hud_observed', captured_at=109.8, front='velina'),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    assert rep['skipped_chains'] == []
    assert rep['chain_windows'] == []
    assert len(rep['incomplete_chain_windows']) == 1
    assert rep['incomplete_chain_windows'][0]['status'] == 'open_at_eof'


def test_cli_replay_separates_adjacent_chain_inputs_and_prompt_hud_confirmation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'adjacent_chain_windows.log'
    write_replay_trace(
        trace_file,
        [
            chain_offer_line(120.0),
            chain_clear_line(120.8, 120.0),
            chain_input_line(999.0, True, attempted_at=121.0, submitted_at=121.01),
            chain_offer_line(125.0),
            chain_input_line(125.0, True, attempted_at=125.2, submitted_at=125.21),
            playcover_line(
                'prompt_hud',
                target='菲欧妮',
                front='菲欧妮',
                outcome='confirmed',
                captured_at=125.6,
            ),
            chain_clear_line(125.9, 125.0),
            chain_input_line(None, True, attempted_at=126.0, submitted_at=126.01),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    windows = {window['first_offer_at']: window for window in rep['chain_windows']}
    first = windows[120.0]
    second = windows[125.0]
    assert first['disposition'] == 'skipped_no_write'
    assert first['controller_ack'] == 'no_write'
    assert first['chain_inputs'] == []
    assert second['controller_ack'] is True
    assert second['disposition'] == 'input_acknowledged'
    assert second['prompt_hud_outcome'] == 'confirmed'
    assert second['prompt_hud_at'] == 125.6
    assert len(second['chain_inputs']) == 1
    assert [window['first_offer_at'] for window in rep['skipped_chains']] == [120.0]
    assert rep['prompt_hud_outcomes'] == [
        {
            'line': 6,
            'target': '菲欧妮',
            'front': '菲欧妮',
            'outcome': 'confirmed',
            'captured_at': 125.6,
        }
    ]


def test_cli_replay_acknowledged_input_is_not_fabricated_as_hud_confirmed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'ack_without_hud_confirmation.log'
    write_replay_trace(
        trace_file,
        [
            chain_offer_line(130.0),
            chain_input_line(130.0, True, attempted_at=130.2, submitted_at=130.21),
            chain_clear_line(130.8, 130.0),
            chain_offer_line(140.0),
            chain_input_line(140.0, True, attempted_at=140.2, submitted_at=140.21),
            playcover_line(
                'prompt_hud',
                target='菲欧妮',
                front='菲欧妮',
                outcome='unconfirmed',
                captured_at=140.6,
            ),
            chain_clear_line(140.8, 140.0),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    windows = {window['first_offer_at']: window for window in rep['chain_windows']}
    assert windows[130.0]['controller_ack'] is True
    assert windows[130.0]['disposition'] == 'input_acknowledged'
    assert windows[130.0]['prompt_hud_outcome'] is None
    assert windows[140.0]['controller_ack'] is True
    assert windows[140.0]['disposition'] == 'input_acknowledged'
    assert windows[140.0]['prompt_hud_outcome'] == 'unconfirmed'
    assert rep['skipped_chains'] == []
    assert len(rep['prompt_hud_outcomes']) == 1
    assert rep['prompt_hud_outcomes'][0]['outcome'] == 'unconfirmed'


def test_cli_replay_chain_controller_ack_dispositions_remain_tri_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'chain_ack_dispositions.log'
    write_replay_trace(
        trace_file,
        [
            chain_offer_line(150.0),
            chain_clear_line(150.8, 150.0),
            chain_offer_line(151.0),
            chain_input_line(151.0, False, attempted_at=151.2, submitted_at=151.21),
            chain_clear_line(151.8, 151.0),
            chain_offer_line(152.0),
            chain_input_line(
                152.0,
                None,
                attempted_at=152.2,
                submitted_at=None,
                outcome='write_unconfirmed',
            ),
            chain_clear_line(152.8, 152.0),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    windows = {window['first_offer_at']: window for window in rep['chain_windows']}
    assert windows[150.0]['controller_ack'] == 'no_write'
    assert windows[150.0]['disposition'] == 'skipped_no_write'
    assert windows[151.0]['controller_ack'] is False
    assert windows[151.0]['disposition'] == 'write_unacknowledged'
    assert windows[152.0]['controller_ack'] is None
    assert windows[152.0]['disposition'] == 'write_unconfirmed'
    assert [window['first_offer_at'] for window in rep['skipped_chains']] == [150.0, 151.0, 152.0]


def test_cli_replay_offer_capture_fallback_never_overrides_explicit_timing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'rejection_offer_fallback.log'
    write_replay_trace(
        trace_file,
        [
            playcover_line(
                'prompt_rejected', phase='preflight', reason='stale_team', captured_at=200.0
            ),
            playcover_line(
                'prompt_rejected',
                phase='preflight',
                reason='stale_team',
                captured_at=200.0,
                offer_captured_at=201.0,
            ),
            playcover_line(
                'prompt_rejected',
                phase='hid_guard',
                reason='stale_team',
                captured_at=200.0,
                guard={'offer_captured_at': 202.0},
            ),
            playcover_line(
                'prompt_rejected',
                phase='preflight',
                reason='stale_team',
                captured_at=200.0,
                preflight={'offer_captured_at': 203.0},
            ),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    assert [item['offer_captured_at'] for item in rep['prompt_rejections']] == [
        200.0,
        201.0,
        202.0,
        203.0,
    ]


def test_cli_replay_prompt_hud_requires_matching_target_and_strictly_later_capture(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'prompt_hud_unmatched.log'
    write_replay_trace(
        trace_file,
        [
            chain_offer_line(160.0),
            chain_input_line(160.0, True, attempted_at=160.2, submitted_at=160.21),
            playcover_line(
                'prompt_hud',
                target='维琳娜',
                front='维琳娜',
                outcome='confirmed',
                captured_at=160.5,
            ),
            chain_clear_line(160.8, 160.0),
            chain_offer_line(161.0),
            chain_input_line(161.0, True),
            playcover_line(
                'prompt_hud',
                target='菲欧妮',
                front='菲欧妮',
                outcome='confirmed',
                captured_at=161.6,
            ),
            chain_clear_line(161.8, 161.0),
            chain_offer_line(162.0),
            chain_input_line(162.0, True, attempted_at=162.2, submitted_at=162.21),
            playcover_line(
                'prompt_hud',
                target='菲欧妮',
                front='菲欧妮',
                outcome='confirmed',
                captured_at=162.1,
            ),
            chain_clear_line(162.8, 162.0),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    assert len(rep['prompt_hud_outcomes']) == 3
    assert all(
        window['prompt_hud_outcome'] is None and window['prompt_hud_at'] is None
        for window in rep['chain_windows']
    )
    assert all(window['controller_ack'] is True for window in rep['chain_windows'])


def test_cli_replay_late_older_clear_does_not_steal_newer_window_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / 'late_older_chain_clear.log'
    write_replay_trace(
        trace_file,
        [
            chain_offer_line(170.0),
            chain_clear_line(170.8, 170.0),
            chain_offer_line(171.0),
            chain_clear_line(171.8, 171.0),
            chain_clear_line(172.0, 170.0),
            playcover_line('chain_hud_resumed', captured_at=172.2, front='remielle'),
        ],
    )

    rep = run_cli_json('replay', str(trace_file), capsys=capsys)

    windows = {window['first_offer_at']: window for window in rep['chain_windows']}
    assert windows[170.0]['hud_resumed_at'] is None
    assert windows[170.0]['recovery_source'] is None
    assert windows[171.0]['hud_resumed_at'] == 172.2
    assert windows[171.0]['resumed_front'] == 'remielle'
    assert windows[171.0]['recovery_source'] == 'chain_hud_resumed'
