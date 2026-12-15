"""Compile declarative YAML team descriptions into validated native Auto Battle presets."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from difflib import get_close_matches
from math import isfinite
from typing import TYPE_CHECKING, Any

import yaml

from zzz_od.application.battle_assistant.combo_editor.capabilities import (
    AGENTS,
    check_fields,
    detectable_states,
    duration,
)
from zzz_od.application.battle_assistant.combo_editor.rules import validate_preset
from zzz_od.application.battle_assistant.combo_editor.storage import _parse
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle
from zzz_od.auto_battle.playcover_prompts import MISSED_CHAIN_HUD_MAX_AGE, PromptAction
from zzz_od.game_data.agent import AgentEnum, AgentStateCheckWay, AgentStateDef
from zzz_od.game_data.target_state import DETECTION_TASKS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

SCHEMA_VERSION = 1
HOLD_IN_PROGRESS_FLAG = '自定义-Hold in progress'
OPENER_COMPLETED_FLAG = '自定义-Opener completed'
_DODGE_YELLOW = '闪避识别-黄光'
_DODGE_RED = '闪避识别-红光'

_BUTTON_OPS: dict[str, str] = {
    'basic': Battle.BTN_SWITCH_NORMAL_ATTACK.value,
    'special': Battle.BTN_SWITCH_SPECIAL_ATTACK.value,
    'ultimate': Battle.BTN_ULTIMATE.value,
    'dodge': Battle.BTN_DODGE.value,
}

_ABNORMAL_STATES: frozenset[str] = frozenset(
    state.state_name
    for task in DETECTION_TASKS
    if task.enabled and task.task_id == 'abnormal_statuses'
    for state in task.state_definitions
)


@dataclass(frozen=True)
class HoldProtectionPolicy:
    """Protect continuous timed holds from flash dodges with a bounded marker."""

    enabled: bool = True
    min_seconds: float = 1.0
    max_marker_age: float = 3.0


@dataclass(frozen=True)
class DodgePolicy:
    """Configure flash dodging and optional yellow-flash Next parrying."""

    enabled: bool = True
    mode: str = 'dodge_all'
    flash_max_age: float = 0.3
    post_delay: float = 0.2
    swap_suppress_seconds: float = 1.5
    priority: int = 50
    interval: float = 0.5


@dataclass(frozen=True)
class AntiStallPolicy:
    """Bound custom suppression windows and retry dropped inputs."""

    swap_retry_seconds: float = 3.0
    spend_retry_seconds: float = 4.0
    stalled_handoff_seconds: float = 8.0
    missed_chain_recovery: bool = True


def _flag_op(name: str, *, clear: bool = False) -> dict[str, Any]:
    return {'op_name': '清除状态' if clear else '设置状态', 'state': name}


def _append_unique_clause(clauses: list[str], clause: str) -> None:
    if clause and clause not in clauses:
        clauses.append(clause)


def _wait_op(seconds: float) -> dict[str, Any]:
    return {'op_name': AtomicWait.OP_NAME, 'seconds': round(seconds, 4)}


def _assist_cycle_gate(window: Mapping[str, Any]) -> str:
    if window['revisited_flag'] is None:
        return ''
    return (
        f'(![{window["ever_flag"]}, 0, 999999]'
        f' | [{window["revisited_flag"]}, 0, 999999]'
        f' | [{window["rebuild_flag"]}, 0, 999999])'
    )


def _agent_entries() -> dict[str, Any]:
    return {entry.value.agent_id: entry.value for entry in AgentEnum}


def _default_label(agent_id: str) -> str:
    return ' '.join(part.capitalize() for part in agent_id.split('_'))


def _validate_team_ids(team: object, path: str = 'team') -> list[str]:
    if not isinstance(team, list) or not 1 <= len(team) <= 3:
        raise ValueError(f'{path}: provide a list of one to three agent IDs.')
    entries = _agent_entries()
    seen: set[str] = set()
    result: list[str] = []
    for index, agent_id in enumerate(team, 1):
        if not isinstance(agent_id, str) or agent_id not in entries or agent_id in seen:
            message = f'{path}[{index}]: select a distinct registered agent_id.'
            if isinstance(agent_id, str) and agent_id not in entries and agent_id not in seen:
                close_matches = get_close_matches(agent_id, list(entries), n=2, cutoff=0.65)
                if len(close_matches) == 1:
                    message += f' Did you mean {close_matches[0]!r}?'
            raise ValueError(message)
        seen.add(agent_id)
        result.append(agent_id)
    return result


def build_signal_aliases(
    team: Sequence[str], *, abnormal: bool = True, dodge: bool = True
) -> dict[str, str]:
    """Map readable agent-first aliases to exact native Chinese state names."""
    entries = _agent_entries()
    aliases: dict[str, str] = {
        'front.energy': '前台-能量',
        'front.special_ready': Battle.STATUS_SPECIAL_READY.value,
        'front.ultimate_ready': Battle.STATUS_ULTIMATE_READY.value,
        'prompt.quick_assist': Battle.STATUS_QUICK_ASSIST_READY.value,
        'prompt.chain': Battle.STATUS_CHAIN_READY.value,
        'hud.observed': Battle.STATUS_OBSERVED_HUD.value,
        'playcover.missed_chain_hud': Battle.PLAYCOVER_MISSED_CHAIN_HUD.value,
        'playcover.missed_chain_attempted': Battle.PLAYCOVER_MISSED_CHAIN_NEXT_ATTEMPT.value,
    }
    if dodge:
        aliases['dodge.yellow'] = _DODGE_YELLOW
        aliases['dodge.red'] = _DODGE_RED
    for agent_id in team:
        agent = entries[agent_id]
        name = agent.agent_name
        aliases[f'{agent_id}.on_field'] = f'前台-{name}'
        aliases[f'{agent_id}.quick_assist'] = f'快速支援-{name}'
        aliases[f'{agent_id}.chain_left'] = f'连携技-1-{name}'
        aliases[f'{agent_id}.chain_right'] = f'连携技-2-{name}'
        aliases[f'{agent_id}.energy'] = f'{name}-能量'
        aliases[f'{agent_id}.special_ready'] = f'{name}-特殊技可用'
        aliases[f'{agent_id}.ultimate_ready'] = f'{name}-终结技可用'
        if len(team) > 1:
            aliases[f'{agent_id}.in_reserve'] = f'后台-{name}'
            aliases[f'{agent_id}.reserve_1'] = f'后台-1-{name}'
        if len(team) > 2:
            aliases[f'{agent_id}.reserve_2'] = f'后台-2-{name}'
        for index, state in enumerate(agent.state_list or (), 1):
            aliases[f'{agent_id}.state_{index}'] = state.state_name
    if abnormal:
        abnormal_aliases = {
            'target.burn': '目标-异常-灼烧',
            'target.wind_erosion': '目标-异常-风蚀',
            'target.weathering': '目标-异常-风化',
            'target.shock': '目标-异常-感电',
            'target.corruption': '目标-异常-侵蚀',
            'target.shatter': '目标-异常-碎冰',
            'target.frostbite': '目标-异常-霜寒',
            'target.assault': '目标-异常-强击',
            'target.flinch': '目标-异常-畏缩',
        }
        for alias, target_state in abnormal_aliases.items():
            if target_state in _ABNORMAL_STATES:
                aliases[alias] = target_state
    return aliases


def _state_detector_metadata(state: AgentStateDef) -> dict[str, Any]:
    """Classify an AgentStateDef without conflating pixel thresholds or defaults with count caps."""
    if state.check_way in (
        AgentStateCheckWay.BACKGROUND_GRAY_RANGE_LENGTH,
        AgentStateCheckWay.FOREGROUND_COLOR_RANGE_LENGTH,
        AgentStateCheckWay.FOREGROUND_GRAY_RANGE_LENGTH,
    ):
        kind = 'length'
        nominal_range = f'0..{state.max_length}'
        max_length: int | None = state.max_length
    elif state.check_way in (
        AgentStateCheckWay.COLOR_RANGE_CONNECT,
        AgentStateCheckWay.COLOR_CHANNEL_EQUAL_RANGE_CONNECT,
    ):
        kind = 'count'
        nominal_range = '0..?'
        max_length = None
    else:
        kind = 'exist'
        nominal_range = '0..1'
        max_length = None
    return {
        'state_name': state.state_name,
        'kind': kind,
        'nominal_detector_range': nominal_range,
        'check_way': state.check_way.name,
        'max_length': max_length,
        'min_value_trigger_state': state.min_value_trigger_state,
    }


def list_team_signals(
    team: Sequence[str], *, abnormal: bool = True, dodge: bool = True
) -> dict[str, Any]:
    """Return structured signal metadata and aliases for a team of agent IDs."""
    validated = _validate_team_ids(list(team))
    entries = _agent_entries()
    team_rows: list[dict[str, Any]] = []
    for slot, agent_id in enumerate(validated, 1):
        agent = entries[agent_id]
        name = agent.agent_name
        builtin_states = [
            f'前台-{name}',
            *([f'后台-{name}', f'后台-1-{name}'] if len(validated) > 1 else []),
            *([f'后台-2-{name}'] if len(validated) > 2 else []),
            f'快速支援-{name}',
            f'连携技-1-{name}',
            f'连携技-2-{name}',
            f'{name}-能量',
            f'{name}-特殊技可用',
            f'{name}-终结技可用',
        ]
        resource_states = [
            _state_detector_metadata(state) for state in (agent.state_list or ())
        ]
        team_rows.append(
            {
                'slot': slot,
                'agent_id': agent_id,
                'agent_name': name,
                'agent_type': agent.agent_type.name,
                'dmg_type': agent.dmg_type.name,
                'builtin_states': builtin_states,
                'resource_states': resource_states,
            }
        )
    all_detectable = sorted(detectable_states(validated, abnormal=abnormal, dodge=dodge))
    return {
        'team': team_rows,
        'shared_signals': [
            Battle.STATUS_SPECIAL_READY.value,
            Battle.STATUS_ULTIMATE_READY.value,
            Battle.STATUS_QUICK_ASSIST_READY.value,
            Battle.STATUS_CHAIN_READY.value,
            Battle.STATUS_OBSERVED_HUD.value,
            '前台-能量',
            Battle.PLAYCOVER_MISSED_CHAIN_HUD.value,
            Battle.PLAYCOVER_MISSED_CHAIN_NEXT_ATTEMPT.value,
        ],
        'dodge_signals': [_DODGE_YELLOW, _DODGE_RED] if dodge else [],
        'abnormal_signals': sorted(_ABNORMAL_STATES) if abnormal else [],
        'aliases': build_signal_aliases(validated, abnormal=abnormal, dodge=dodge),
        'detectable_states': all_detectable,
    }


def _int_field(data: Mapping[str, Any], key: str, path: str) -> int | None:
    if key not in data or data[key] is None:
        return None
    value = data[key]
    if type(value) is not int:
        raise ValueError(f'{path}.{key}: enter an integer.')
    return value


def _bool_field(data: Mapping[str, Any], key: str, default: bool, path: str) -> bool:
    value = data.get(key, default)
    if type(value) is not bool:
        raise ValueError(f'{path}.{key}: choose true or false.')
    return value


def _compile_condition(
    spec: object,
    path: str,
    *,
    allowed_signals: set[str],
    aliases: Mapping[str, str],
    default_freshness: float,
    used_signals: set[str],
    nested: bool = False,
) -> str:
    if not isinstance(spec, dict) or not spec:
        raise ValueError(f'{path}: supply a condition mapping.')
    combinators = [key for key in ('all_of', 'any_of', 'not') if key in spec]
    if combinators:
        if len(combinators) > 1 or len(spec) > 1:
            raise ValueError(f'{path}: use one combinator key at a time.')
        kind = combinators[0]
        if kind == 'not':
            inner = _compile_condition(
                spec['not'],
                f'{path}.not',
                allowed_signals=allowed_signals,
                aliases=aliases,
                default_freshness=default_freshness,
                used_signals=used_signals,
                nested=True,
            )
            return f'!{inner}'
        items = spec[kind]
        if not isinstance(items, list) or not items:
            raise ValueError(f'{path}.{kind}: supply a non-empty list of conditions.')
        parts = [
            _compile_condition(
                item,
                f'{path}.{kind}[{idx}]',
                allowed_signals=allowed_signals,
                aliases=aliases,
                default_freshness=default_freshness,
                used_signals=used_signals,
                nested=True,
            )
            for idx, item in enumerate(items, 1)
        ]
        if len(parts) == 1:
            return parts[0]
        joiner = ' & ' if kind == 'all_of' else ' | '
        joined = joiner.join(parts)
        if kind == 'any_of' or nested:
            return f'({joined})'
        return joined

    check_fields(
        dict(spec),
        {'signal', 'equals', 'min', 'max', 'min_age', 'max_age', 'negate'},
        path,
    )
    raw_signal = spec.get('signal')
    if not isinstance(raw_signal, str) or not raw_signal.strip():
        raise ValueError(f'{path}.signal: enter a detectable state or alias.')
    native = aliases.get(raw_signal, raw_signal)
    if native not in allowed_signals:
        raise ValueError(
            f'{path}.signal: {raw_signal!r} is not a detectable signal for this team.'
        )
    used_signals.add(native)

    exact = _int_field(spec, 'equals', path)
    low = _int_field(spec, 'min', path)
    high = _int_field(spec, 'max', path)
    if exact is not None:
        if low is not None or high is not None:
            raise ValueError(f'{path}: use either equals or min/max, not both.')
        low = high = exact
    elif (low is None) != (high is None):
        raise ValueError(f'{path}: specify both min and max bounds together.')
    elif low is not None and high is not None and low > high:
        raise ValueError(f'{path}: min ({low}) cannot exceed max ({high}).')

    min_age = spec.get('min_age', 0.0)
    if type(min_age) not in (int, float) or not isfinite(min_age) or min_age < 0:
        raise ValueError(f'{path}.min_age: enter a finite nonnegative age in seconds.')
    if 'max_age' in spec and spec['max_age'] is None:
        age_part = f'[{native}]'
    else:
        max_age = spec.get('max_age', default_freshness)
        if type(max_age) not in (int, float) or not isfinite(max_age) or max_age < min_age:
            raise ValueError(f'{path}.max_age: enter a finite age >= min_age.')
        age_part = f'[{native}, {min_age:g}, {max_age:g}]'

    value_part = f'{{{low}, {high}}}' if low is not None and high is not None else ''
    negate = _bool_field(spec, 'negate', False, path)
    prefix = '!' if negate else ''
    return f'{prefix}{age_part}{value_part}'


def _observed_signals_only(
    spec: object, aliases: Mapping[str, str], default_freshness: float
) -> list[str]:
    """Collect distinct positive presence checks (`[signal, 0, age]`) from a condition."""
    found: list[str] = []

    def visit(node: object) -> None:
        if not isinstance(node, dict):
            return
        if 'all_of' in node or 'any_of' in node:
            for item in node.get('all_of') or node.get('any_of') or ():
                visit(item)
        elif 'not' in node:
            visit(node['not'])
        elif isinstance(node.get('signal'), str):
            native = aliases.get(node['signal'], node['signal'])
            max_age = node.get('max_age', default_freshness)
            atom = (
                f'[{native}]'
                if max_age is None
                else f'[{native}, 0, {max_age:g}]'
            )
            if atom not in found:
                found.append(atom)

    visit(spec)
    return found


def _confirmed_triplet(
    *,
    name: str,
    check_flag: str,
    cond: str,
    confirm_seconds: float,
    operations: list[dict[str, Any]],
    extra_confirm_clauses: Sequence[str] = (),
    middle_extra: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Build Check / Confirm / Discard handlers requiring two consistent HUD samples."""
    window_max = round(confirm_seconds + 1.1, 4)
    wait_sec = round(confirm_seconds + 0.05, 4)
    confirm_clauses = [
        f'[{check_flag}, {confirm_seconds:g}, {window_max:g}]',
        cond,
        *extra_confirm_clauses,
    ]
    return [
        {
            'debug_name': f'Check {name}',
            'states': f'![{check_flag}, 0, {window_max:g}] & {cond}',
            'operations': [_flag_op(check_flag), _wait_op(wait_sec)],
        },
        {
            'debug_name': name,
            'states': ' & '.join(confirm_clauses),
            'operations': [*operations, _flag_op(check_flag, clear=True)],
        },
        *middle_extra,
        {
            'debug_name': f'Discard {name}',
            'states': f'[{check_flag}, 0, {window_max:g}] & !({cond})',
            'operations': [_flag_op(check_flag, clear=True), _wait_op(0.5)],
        },
    ]


def _parse_hold_protection(raw: object) -> HoldProtectionPolicy:
    if raw is None:
        return HoldProtectionPolicy()
    if not isinstance(raw, dict):
        raise ValueError('hold_protection: supply a mapping.')
    check_fields(raw, {'enabled', 'min_seconds', 'max_marker_age'}, 'hold_protection')
    enabled = _bool_field(raw, 'enabled', True, 'hold_protection')
    min_seconds = raw.get('min_seconds', 1.0)
    max_marker_age = raw.get('max_marker_age', 3.0)
    duration(min_seconds, 'hold_protection.min_seconds')
    duration(max_marker_age, 'hold_protection.max_marker_age')
    return HoldProtectionPolicy(
        enabled=enabled,
        min_seconds=float(min_seconds),
        max_marker_age=float(max_marker_age),
    )


def _parse_dodge_policy(raw: object) -> DodgePolicy:
    if raw is None:
        return DodgePolicy()
    if not isinstance(raw, dict):
        raise ValueError('dodge_policy: supply a mapping.')
    check_fields(
        raw,
        {
            'enabled',
            'mode',
            'flash_max_age',
            'post_delay',
            'swap_suppress_seconds',
            'priority',
            'interval',
        },
        'dodge_policy',
    )
    enabled = _bool_field(raw, 'enabled', True, 'dodge_policy')
    mode = raw.get('mode', 'dodge_all')
    if mode not in ('dodge_all', 'parry_yellow_dodge_red'):
        raise ValueError(
            'dodge_policy.mode: choose dodge_all or parry_yellow_dodge_red.'
        )
    flash_max_age = raw.get('flash_max_age', 0.3)
    post_delay = raw.get('post_delay', 0.2)
    swap_suppress = raw.get('swap_suppress_seconds', 1.5)
    interval = raw.get('interval', 0.5)
    duration(flash_max_age, 'dodge_policy.flash_max_age')
    duration(post_delay, 'dodge_policy.post_delay', allow_zero=True)
    duration(swap_suppress, 'dodge_policy.swap_suppress_seconds')
    duration(interval, 'dodge_policy.interval')
    priority = raw.get('priority', 50)
    if type(priority) is not int or not 15 <= priority <= 75:
        raise ValueError('dodge_policy.priority: enter an integer between 15 and 75.')
    return DodgePolicy(
        enabled=enabled,
        mode=mode,
        flash_max_age=float(flash_max_age),
        post_delay=float(post_delay),
        swap_suppress_seconds=float(swap_suppress),
        priority=priority,
        interval=float(interval),
    )


def _parse_anti_stall(raw: object) -> AntiStallPolicy:
    if raw is None:
        return AntiStallPolicy()
    if not isinstance(raw, dict):
        raise ValueError('anti_stall: supply a mapping.')
    check_fields(
        raw,
        {
            'swap_retry_seconds',
            'spend_retry_seconds',
            'stalled_handoff_seconds',
            'missed_chain_recovery',
        },
        'anti_stall',
    )
    swap_retry = raw.get('swap_retry_seconds', 3.0)
    spend_retry = raw.get('spend_retry_seconds', 4.0)
    stalled_handoff = raw.get('stalled_handoff_seconds', 8.0)
    duration(swap_retry, 'anti_stall.swap_retry_seconds')
    duration(spend_retry, 'anti_stall.spend_retry_seconds')
    duration(stalled_handoff, 'anti_stall.stalled_handoff_seconds')
    missed_chain = _bool_field(raw, 'missed_chain_recovery', True, 'anti_stall')
    return AntiStallPolicy(
        swap_retry_seconds=float(swap_retry),
        spend_retry_seconds=float(spend_retry),
        stalled_handoff_seconds=float(stalled_handoff),
        missed_chain_recovery=missed_chain,
    )


def _button_operation(
    button: object,
    hold: object,
    repeat: object,
    post_delay: object,
    path: str,
    *,
    omit_post_delay: bool = False,
) -> dict[str, Any]:
    if not isinstance(button, str) or button not in _BUTTON_OPS:
        raise ValueError(f'{path}.button: choose one of {", ".join(_BUTTON_OPS)}.')
    op: dict[str, Any] = {'op_name': _BUTTON_OPS[button]}
    if hold is not None:
        if button not in ('basic', 'special'):
            raise ValueError(f'{path}.hold: timed holds are supported on basic or special only.')
        duration(hold, f'{path}.hold')
        op['way'] = '按下'
        op['press'] = float(hold)
    if repeat is not None:
        if type(repeat) is not int or repeat < 1:
            raise ValueError(f'{path}.repeat: enter a positive integer.')
        if repeat > 1:
            op['repeat'] = repeat
    if not omit_post_delay and post_delay is not None:
        duration(post_delay, f'{path}.post_delay', allow_zero=True)
        op['post_delay'] = float(post_delay)
    return op


def _wrap_hold_operations(
    operations: list[dict[str, Any]], hold_policy: HoldProtectionPolicy, *, protect: bool
) -> list[dict[str, Any]]:
    if not hold_policy.enabled or not protect:
        return operations
    wrapped: list[dict[str, Any]] = []
    for item in operations:
        press = item.get('press')
        if isinstance(press, (int, float)) and press >= hold_policy.min_seconds:
            wrapped.append(_flag_op(HOLD_IN_PROGRESS_FLAG))
            wrapped.append(item)
            wrapped.append(_flag_op(HOLD_IN_PROGRESS_FLAG, clear=True))
        else:
            wrapped.append(item)
    return wrapped


def _lineup_predicate(
    agent_id: str, team: Sequence[str], freshness: float
) -> str:
    front_name = AGENTS[agent_id]
    front = f'[前台-{front_name}, 0, {freshness:g}]'
    others = [AGENTS[member] for member in team if member != agent_id]
    if not others:
        return front
    if len(others) == 1:
        return f'{front} & [后台-1-{others[0]}, 0, {freshness:g}]'
    first, second = others
    return (
        f'{front} & (([后台-1-{first}, 0, {freshness:g}] & [后台-2-{second}, 0, {freshness:g}])'
        f' | ([后台-1-{second}, 0, {freshness:g}] & [后台-2-{first}, 0, {freshness:g}]))'
    )


def _compile_opener(
    opener_spec: object,
    team: Sequence[str],
    labels: Mapping[str, str],
    allowed_signals: set[str],
    aliases: Mapping[str, str],
    default_freshness: float,
    used_signals: set[str],
    hold_policy: HoldProtectionPolicy,
    ready_reserve: bool,
) -> dict[str, Any]:
    if not isinstance(opener_spec, list) or not opener_spec:
        raise ValueError('opener: supply a non-empty list of opener steps.')
    sub_handlers: list[dict[str, Any]] = []
    stage_flags: list[str] = []
    for idx, step in enumerate(opener_spec, 1):
        path = f'opener[{idx}]'
        if not isinstance(step, dict):
            raise ValueError(f'{path}: supply a mapping.')
        check_fields(
            step,
            {'name', 'agent', 'when', 'button', 'hold', 'repeat', 'post_delay', 'handoff_next'},
            path,
        )
        agent_id = step.get('agent')
        if not isinstance(agent_id, str) or agent_id not in team:
            raise ValueError(f'{path}.agent: select an agent on the team.')
        stage_name = step.get('name', f'Opener stage {idx}')
        if not isinstance(stage_name, str) or not stage_name.strip():
            raise ValueError(f'{path}.name: enter a non-empty stage name.')

        clauses = [f'[前台-{AGENTS[agent_id]}, 0, {default_freshness:g}]']
        if idx > 1:
            clauses.append(f'[{stage_flags[-1]}, 0, 999999]')
        is_last = idx == len(opener_spec)
        stage_flag = OPENER_COMPLETED_FLAG if is_last else f'自定义-Opener stage {idx} done'
        if not is_last:
            clauses.append(f'![{stage_flag}, 0, 999999]')
            stage_flags.append(stage_flag)
        if 'when' in step and step['when'] is not None:
            clauses.append(
                _compile_condition(
                    step['when'],
                    f'{path}.when',
                    allowed_signals=allowed_signals,
                    aliases=aliases,
                    default_freshness=default_freshness,
                    used_signals=used_signals,
                )
            )

        ops: list[dict[str, Any]] = [
            _flag_op(f'自定义-{labels[agent_id]} observed'),
        ]
        if 'button' in step and step['button'] is not None:
            default_delay = 1.5 if step['button'] == 'ultimate' else 0.1
            action = _button_operation(
                step['button'],
                step.get('hold'),
                step.get('repeat'),
                step.get('post_delay', default_delay),
                path,
            )
            ops.extend(_wrap_hold_operations([action], hold_policy, protect=True))
        handoff_next = step.get('handoff_next', 0)
        if type(handoff_next) is not int or handoff_next < 0:
            raise ValueError(f'{path}.handoff_next: enter a nonnegative integer.')
        if handoff_next > 0 and len(team) < 2:
            raise ValueError(f'{path}.handoff_next: team requires a teammate to switch.')
        for _ in range(handoff_next):
            ops.append({'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.2})
        if is_last:
            for prev_flag in stage_flags:
                ops.append(_flag_op(prev_flag, clear=True))
        ops.append(_flag_op(stage_flag))
        sub_handlers.append(
            {
                'debug_name': stage_name,
                'states': ' & '.join(clauses),
                'operations': ops,
            }
        )
    parent_clauses = [f'![{OPENER_COMPLETED_FLAG}, 0, 999999]']
    if ready_reserve:
        parent_clauses.append(
            f'[{Battle.STATUS_OBSERVED_HUD.value}, 0, {default_freshness:g}]'
        )
    return {
        'debug_name': 'Opener',
        'states': ' & '.join(parent_clauses),
        'sub_handlers': sub_handlers,
    }


def load_team_description(path: Path) -> dict[str, Any]:
    """Read a UTF-8 team description YAML with duplicate-key protection."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected a regular team description file: {path}')
    return _parse(path.read_bytes())


def _resolve_assist_ref(
    ref: object,
    path: str,
    assist_by_key: Mapping[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    if not isinstance(ref, str) or '.' not in ref:
        raise ValueError(f'{path}: use "<agent_id>.<move_id>".')
    owner_id, move_id = ref.split('.', 1)
    if (owner_id, move_id) not in assist_by_key:
        raise ValueError(f'{path}: unknown assist_window move {ref!r}.')
    return assist_by_key[(owner_id, move_id)]


def compile_team_description(
    description: Mapping[str, Any], *, check_touch: bool = True
) -> dict[str, Any]:
    """Compile a declarative team description into a validated native preset."""
    if not isinstance(description, dict):
        raise ValueError('Team description: supply a YAML mapping.')
    check_fields(
        dict(description),
        {
            'schema_version',
            'name',
            'author',
            'version',
            'introduction',
            'team',
            'default_freshness',
            'intervals',
            'dodge_policy',
            'hold_protection',
            'anti_stall',
            'chain_policy',
            'quick_assist_policy',
            'rotation_policy',
            'opener',
            'agents',
        },
        'description',
    )
    if description.get('schema_version') != SCHEMA_VERSION:
        raise ValueError(
            f'description.schema_version: expected {SCHEMA_VERSION}, got {description.get("schema_version")!r}.'
        )
    rotation_policy = description.get('rotation_policy', 'default')
    if not isinstance(rotation_policy, str) or rotation_policy not in ('default', 'ready_reserve'):
        raise ValueError('description.rotation_policy: choose default or ready_reserve.')
    ready_reserve = rotation_policy == 'ready_reserve'
    team = _validate_team_ids(description.get('team'), 'description.team')
    default_freshness = description.get('default_freshness', 0.45)
    duration(default_freshness, 'description.default_freshness')
    freshness = float(default_freshness)

    hold_policy = _parse_hold_protection(description.get('hold_protection'))
    dodge_policy = _parse_dodge_policy(description.get('dodge_policy'))
    anti_stall = _parse_anti_stall(description.get('anti_stall'))

    intervals = description.get('intervals') or {}
    if not isinstance(intervals, dict):
        raise ValueError('description.intervals: supply a mapping.')
    check_fields(
        intervals,
        {
            'check_dodge_interval',
            'check_agent_interval',
            'check_chain_interval',
            'check_quick_interval',
            'abnormal_status_interval',
            'routine_interval',
        },
        'description.intervals',
    )
    for key, val in intervals.items():
        duration(val, f'description.intervals.{key}', allow_zero=key != 'routine_interval')

    allowed_signals = detectable_states(team, abnormal=True, dodge=dodge_policy.enabled)
    aliases = build_signal_aliases(team, abnormal=True, dodge=dodge_policy.enabled)
    used_signals: set[str] = set()

    raw_agents = description.get('agents')
    if not isinstance(raw_agents, dict):
        raise ValueError('description.agents: supply a mapping keyed by team agent_id.')
    check_fields(raw_agents, set(team), 'description.agents')
    for agent_id in team:
        if agent_id not in raw_agents or not isinstance(raw_agents[agent_id], dict):
            raise ValueError(f'description.agents.{agent_id}: supply a mapping for this team member.')

    labels: dict[str, str] = {}
    for agent_id in team:
        spec = raw_agents[agent_id]
        check_fields(
            spec,
            {
                'label',
                'swap_in',
                'observed_gauge',
                'block_on_chain_prompt',
                'suppress_when_requested',
                'entry_mode',
                'entry_name',
                'entry_settle_seconds',
                'entry_reset_moves',
                'auto_handoff',
                'moves',
                'handoffs',
                'basic_fallback',
            },
            f'agents.{agent_id}',
        )
        label = spec.get('label', _default_label(agent_id))
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f'agents.{agent_id}.label: enter a non-empty label.')
        labels[agent_id] = label.strip()
        entry_mode = spec.get('entry_mode', 'auto')
        if entry_mode not in ('auto', 'on_observe', 'on_request', 'none'):
            raise ValueError(
                f'agents.{agent_id}.entry_mode: choose auto, on_observe, on_request, or none.'
            )
        settle_sec = spec.get('entry_settle_seconds', 0.0)
        duration(settle_sec, f'agents.{agent_id}.entry_settle_seconds', allow_zero=True)
    if len(set(labels.values())) != len(team):
        raise ValueError('agents: each agent must have a distinct label.')

    swap_in_expr: dict[str, str] = {}
    swap_in_raw: dict[str, Any] = {}
    for agent_id in team:
        spec = raw_agents[agent_id]
        if 'swap_in' in spec and spec['swap_in'] is not None:
            swap_in_raw[agent_id] = spec['swap_in']
            swap_in_expr[agent_id] = _compile_condition(
                spec['swap_in'],
                f'agents.{agent_id}.swap_in',
                allowed_signals=allowed_signals,
                aliases=aliases,
                default_freshness=freshness,
                used_signals=used_signals,
            )

    if ready_reserve:
        for agent_id in team:
            spec = raw_agents[agent_id]
            if spec.get('auto_handoff') is False:
                raise ValueError(
                    f'agents.{agent_id}.auto_handoff: cannot be false when rotation_policy is ready_reserve.'
                )
            if len(team) > 1 and agent_id not in swap_in_expr:
                raise ValueError(
                    f'agents.{agent_id}.swap_in: required on every agent when rotation_policy is ready_reserve.'
                )
            if len(team) > 1 and spec.get('entry_mode', 'auto') == 'none':
                raise ValueError(
                    f'agents.{agent_id}.entry_mode: cannot be none when rotation_policy is ready_reserve.'
                )
            basic_fallback = spec.get('basic_fallback') or {}
            if isinstance(basic_fallback, dict) and basic_fallback.get('enabled') is False:
                raise ValueError(
                    f'agents.{agent_id}.basic_fallback.enabled: must be true when rotation_policy is ready_reserve.'
                )
            if isinstance(basic_fallback, dict) and basic_fallback.get('only_during_rebuild') is True:
                raise ValueError(
                    f'agents.{agent_id}.basic_fallback.only_during_rebuild: cannot be true when rotation_policy is ready_reserve.'
                )
            if len(team) > 1 and not spec.get('moves'):
                raise ValueError(
                    f'agents.{agent_id}.moves: supply at least one spend/builder move when rotation_policy is ready_reserve.'
                )
    # First pass: collect move metadata, per-visit flags, assist windows, and exit handoffs.
    per_visit_flags: dict[str, list[str]] = {agent_id: [] for agent_id in team}
    move_flag_by_id: dict[tuple[str, str], list[str]] = {}
    move_check_flag_by_id: dict[tuple[str, str], str] = {}
    verify_spend_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    assist_windows: list[dict[str, Any]] = []
    exit_handoffs: dict[str, list[dict[str, Any]]] = {agent_id: [] for agent_id in team}
    requested_targets: set[str] = set(team) if ready_reserve and len(team) > 1 else set()
    handoff_retry_flags: dict[str, list[str]] = {agent_id: [] for agent_id in team}
    entry_reset_moves: dict[str, list[str]] = {agent_id: [] for agent_id in team}
    move_specs_by_agent: dict[str, dict[str, Mapping[str, Any]]] = {}

    for agent_id in team:
        moves = raw_agents[agent_id].get('moves', [])
        if not isinstance(moves, list):
            raise ValueError(f'agents.{agent_id}.moves: supply a list of moves.')
        seen_ids: set[str] = set()
        move_specs: dict[str, Mapping[str, Any]] = {}
        for idx, move in enumerate(moves, 1):
            mpath = f'agents.{agent_id}.moves[{idx}]'
            if not isinstance(move, dict):
                raise ValueError(f'{mpath}: supply a mapping.')
            check_fields(
                move,
                {
                    'id',
                    'name',
                    'stage_names',
                    'button',
                    'hold',
                    'repeat',
                    'post_delay',
                    'when',
                    'stage_when',
                    'confirm_seconds',
                    'unless_attempted',
                    'require_observed',
                    'cooldown',
                    'per_visit',
                    'min_interval',
                    'resets_moves',
                    'protect_hold',
                    'verify_spend',
                    'rearm_when',
                    'follow_up',
                    'assist_window',
                    'exit_handoff',
                },
                mpath,
            )
            move_id = move.get('id')
            if not isinstance(move_id, str) or not move_id.strip() or move_id in seen_ids:
                raise ValueError(f'{mpath}.id: enter a unique non-empty move id.')
            seen_ids.add(move_id)
            move_specs[move_id] = move
            per_visit = _int_field(move, 'per_visit', mpath)
            cooldown = move.get('cooldown')
            if cooldown is not None:
                duration(cooldown, f'{mpath}.cooldown')
            if per_visit is not None and cooldown is not None:
                raise ValueError(f'{mpath}: choose either per_visit or cooldown, not both.')
            if per_visit is not None and per_visit < 1:
                raise ValueError(f'{mpath}.per_visit: enter an integer >= 1.')

            confirm_sec = move.get('confirm_seconds')
            if confirm_sec is not None:
                duration(confirm_sec, f'{mpath}.confirm_seconds')
                check_flag = f'自定义-{labels[agent_id]} {move_id} check'
                move_check_flag_by_id[(agent_id, move_id)] = check_flag
                per_visit_flags[agent_id].append(check_flag)

            base_key = f'{labels[agent_id]} {move_id}'
            flags: list[str] = []
            if per_visit == 1:
                flag = f'自定义-{base_key} attempted'
                flags = [flag]
                if not move.get('assist_window'):
                    per_visit_flags[agent_id].append(flag)
            elif per_visit is not None and per_visit >= 2:
                flags = [f'自定义-{base_key} {stage} attempted' for stage in range(1, per_visit + 1)]
                per_visit_flags[agent_id].extend(flags)
            elif cooldown is not None:
                flags = [f'自定义-{base_key} cooldown']
            move_flag_by_id[(agent_id, move_id)] = flags

            if move.get('verify_spend') is not None:
                vs = move['verify_spend']
                vpath = f'{mpath}.verify_spend'
                if not isinstance(vs, dict):
                    raise ValueError(f'{vpath}: supply a mapping.')
                check_fields(vs, {'name', 'still_present', 'retry_after'}, vpath)
                if move.get('exit_handoff') is not None:
                    raise ValueError(
                        f'{vpath}: cannot combine verify_spend with exit_handoff; use a separate per_visit: 1 spend move.'
                    )
                if per_visit != 1:
                    raise ValueError(
                        f'{vpath}: requires per_visit: 1 on the spend move; split staged spends into separate per-visit moves.'
                    )
                retry_after = vs.get('retry_after', anti_stall.spend_retry_seconds)
                duration(retry_after, f'{vpath}.retry_after')
                verify_spend_by_key[(agent_id, move_id)] = {
                    'name': vs.get('name', None),
                    'retry_after': float(retry_after),
                    'still_present': _compile_condition(
                        vs.get('still_present'),
                        f'{vpath}.still_present',
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        default_freshness=freshness,
                        used_signals=used_signals,
                    ),
                }

            if move.get('assist_window') is not None:
                aw = move['assist_window']
                if not isinstance(aw, dict):
                    raise ValueError(f'{mpath}.assist_window: supply a mapping.')
                check_fields(
                    aw,
                    {
                        'seconds',
                        'low_gauge',
                        'fallback_target',
                        'reverse_target',
                        'confirm_return_seconds',
                        'rearm_moves',
                    },
                    f'{mpath}.assist_window',
                )
                if move.get('hold') is None:
                    raise ValueError(f'{mpath}.assist_window: requires a timed hold.')
                win_seconds = aw.get('seconds', 3.0)
                duration(win_seconds, f'{mpath}.assist_window.seconds')
                low_gauge = _compile_condition(
                    aw.get('low_gauge'),
                    f'{mpath}.assist_window.low_gauge',
                    allowed_signals=allowed_signals,
                    aliases=aliases,
                    default_freshness=freshness,
                    used_signals=used_signals,
                )
                fallback_target = aw.get('fallback_target')
                if fallback_target is not None:
                    if fallback_target not in team or fallback_target == agent_id:
                        raise ValueError(
                            f'{mpath}.assist_window.fallback_target: select a teammate on the team.'
                        )
                    requested_targets.add(fallback_target)
                reverse_target = aw.get('reverse_target')
                if reverse_target is not None and (
                    reverse_target not in team or reverse_target == agent_id
                ):
                    raise ValueError(
                        f'{mpath}.assist_window.reverse_target: select a teammate on the team.'
                    )
                confirm_ret = aw.get(
                    'confirm_return_seconds', 0.5 if reverse_target is not None else 0.0
                )
                duration(
                    confirm_ret,
                    f'{mpath}.assist_window.confirm_return_seconds',
                    allow_zero=True,
                )
                attempted_flag = flags[0] if flags else f'自定义-{base_key} attempted'
                if not flags:
                    move_flag_by_id[(agent_id, move_id)] = [attempted_flag]
                revisited_flag = (
                    f'自定义-{labels[reverse_target]} revisited'
                    if isinstance(reverse_target, str)
                    else None
                )
                assist_windows.append(
                    {
                        'agent_id': agent_id,
                        'move_id': move_id,
                        'move_name': str(move.get('name', move_id)),
                        'when_raw': move.get('when'),
                        'seconds': float(win_seconds),
                        'low_gauge': low_gauge,
                        'fallback_target': fallback_target,
                        'reverse_target': reverse_target,
                        'confirm_return_seconds': float(confirm_ret),
                        'revisited_flag': revisited_flag,
                        'rearm_moves': list(aw.get('rearm_moves') or []),
                        'attempted_flag': attempted_flag,
                        'ever_flag': f'自定义-{base_key} ever attempted',
                        'returned_flag': f'自定义-{base_key} input returned',
                        'recovery_flag': f'自定义-{base_key} recovery attempted',
                        'rebuild_flag': f'自定义-{labels[agent_id]} rebuilding after missed assist',
                    }
                )

            if move.get('exit_handoff') is not None:
                eh = move['exit_handoff']
                if not isinstance(eh, dict):
                    raise ValueError(f'{mpath}.exit_handoff: supply a mapping.')
                check_fields(
                    eh,
                    {
                        'target',
                        'retry_interrupted_after',
                        'stalled_after',
                        'missed_chain_recovery',
                        'accept_target_assist',
                        'contradicted_by',
                    },
                    f'{mpath}.exit_handoff',
                )
                target = eh.get('target')
                if not isinstance(target, str) or target not in team or target == agent_id:
                    raise ValueError(f'{mpath}.exit_handoff.target: select a teammate on the team.')
                if len(team) < 2:
                    raise ValueError(f'{mpath}.exit_handoff: requires at least two team members.')
                if move.get('hold') is None:
                    raise ValueError(f'{mpath}.exit_handoff: requires a timed hold.')
                requested_targets.add(target)
                retry_interrupted = eh.get('retry_interrupted_after', float(move['hold']))
                stalled_after = eh.get('stalled_after', anti_stall.stalled_handoff_seconds)
                duration(retry_interrupted, f'{mpath}.exit_handoff.retry_interrupted_after')
                duration(stalled_after, f'{mpath}.exit_handoff.stalled_after')
                attempted_flag = f'自定义-{base_key} attempted'
                returned_flag = f'自定义-{base_key} input returned'
                retry_flag = f'自定义-{base_key} interrupted retried'
                handoff_retry = f'自定义-{labels[target]} handoff retried'
                reconsidered_flag = f'自定义-{base_key} reconsidered'
                manual_flag = f'自定义-{base_key} manual handoff needed'
                per_visit_flags[agent_id].extend([attempted_flag, returned_flag])
                handoff_retry_flags[target].extend([handoff_retry, retry_flag])

                contradiction_info: dict[str, Any] | None = None
                if eh.get('contradicted_by') is not None:
                    cb = eh['contradicted_by']
                    if not isinstance(cb, dict):
                        raise ValueError(f'{mpath}.exit_handoff.contradicted_by: supply a mapping.')
                    check_fields(cb, {'when', 'reset_moves'}, f'{mpath}.exit_handoff.contradicted_by')
                    cb_expr = _compile_condition(
                        cb.get('when'),
                        f'{mpath}.exit_handoff.contradicted_by.when',
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        default_freshness=freshness,
                        used_signals=used_signals,
                    )
                    reset_moves = list(cb.get('reset_moves') or [])
                    per_visit_flags[agent_id].extend([reconsidered_flag, manual_flag])
                    contradiction_info = {
                        'expr': cb_expr,
                        'reset_moves': reset_moves,
                        'reconsidered_flag': reconsidered_flag,
                        'manual_flag': manual_flag,
                    }

                exit_handoffs[agent_id].append(
                    {
                        'move_id': move_id,
                        'move_name': str(move.get('name', move_id)),
                        'target': target,
                        'hold': float(move['hold']),
                        'retry_interrupted_after': float(retry_interrupted),
                        'stalled_after': float(stalled_after),
                        'missed_chain_recovery': _bool_field(
                            eh,
                            'missed_chain_recovery',
                            anti_stall.missed_chain_recovery,
                            f'{mpath}.exit_handoff',
                        ),
                        'accept_target_assist': _bool_field(
                            eh, 'accept_target_assist', True, f'{mpath}.exit_handoff'
                        ),
                        'attempted_flag': attempted_flag,
                        'returned_flag': returned_flag,
                        'retry_flag': retry_flag,
                        'handoff_retry_flag': handoff_retry,
                        'contradiction': contradiction_info,
                    }
                )

        reset_path = f'agents.{agent_id}.entry_reset_moves'
        raw_reset_moves = raw_agents[agent_id].get('entry_reset_moves', [])
        if not isinstance(raw_reset_moves, list):
            raise ValueError(f'{reset_path}: supply a list of move IDs.')
        if (
            'entry_reset_moves' in raw_agents[agent_id]
            and raw_agents[agent_id].get('entry_mode', 'auto') == 'none'
        ):
            raise ValueError(f'{reset_path}: requires entry_mode other than none.')
        seen_reset_ids: set[str] = set()
        for reset_id in raw_reset_moves:
            if (
                not isinstance(reset_id, str)
                or not reset_id.strip()
                or reset_id in seen_reset_ids
                or reset_id not in move_specs
            ):
                raise ValueError(
                    f'{reset_path}: list unique non-empty move IDs declared on agents.{agent_id}.moves.'
                )
            seen_reset_ids.add(reset_id)
            reset_move = move_specs[reset_id]
            if (
                reset_move.get('per_visit') is None
                or reset_move.get('assist_window') is not None
                or reset_move.get('exit_handoff') is not None
                or reset_move.get('cooldown') is not None
            ):
                raise ValueError(
                    f'{reset_path}: {reset_id!r} must be a per_visit move without assist_window, exit_handoff, or cooldown.'
                )
        entry_reset_moves[agent_id] = list(raw_reset_moves)
        move_specs_by_agent[agent_id] = move_specs

        explicit_handoffs = raw_agents[agent_id].get('handoffs')
        if explicit_handoffs is not None:
            if not isinstance(explicit_handoffs, list):
                raise ValueError(f'agents.{agent_id}.handoffs: supply a list.')
            for hidx, item in enumerate(explicit_handoffs, 1):
                if not isinstance(item, dict) or item.get('target') not in team or item.get('target') == agent_id:
                    raise ValueError(
                        f'agents.{agent_id}.handoffs[{hidx}].target: select a teammate on the team.'
                    )
                if ready_reserve and item.get('position') == 'before_fallback':
                    raise ValueError(
                        f'agents.{agent_id}.handoffs[{hidx}].position: use before_moves or after_spend when rotation_policy is ready_reserve.'
                    )
                if (ready_reserve or check_touch) and item.get('require_next_slot') is False:
                    raise ValueError(
                        f'agents.{agent_id}.handoffs[{hidx}].require_next_slot: must be true on PlayCover Next routing.'
                    )
                requested_targets.add(item['target'])
        elif _bool_field(raw_agents[agent_id], 'auto_handoff', True, f'agents.{agent_id}') and len(team) > 1:
            for candidate in team:
                if candidate != agent_id and candidate in swap_in_expr:
                    requested_targets.add(candidate)

    for slot_idx, agent_id in enumerate(team):
        next_default = team[(slot_idx + 1) % len(team)] if len(team) > 1 else None
        for w in assist_windows:
            if w['agent_id'] != agent_id and w['when_raw'] is not None and next_default == w['agent_id']:
                requested_targets.add(w['agent_id'])

    if dodge_policy.enabled and dodge_policy.mode == 'parry_yellow_dodge_red' and len(team) > 1:
        for candidate in team:
            if candidate in swap_in_expr:
                requested_targets.add(candidate)

    qa_spec = description.get('quick_assist_policy')
    if qa_spec is not None:
        if not isinstance(qa_spec, dict):
            raise ValueError('quick_assist_policy: supply a mapping.')
        check_fields(qa_spec, {'enabled', 'priority', 'interval', 'rules'}, 'quick_assist_policy')
        for rule in qa_spec.get('rules') or ():
            if isinstance(rule, dict) and rule.get('mark_target_requested'):
                target = rule.get('target')
                if isinstance(target, str) and target in team:
                    requested_targets.add(target)

    for info_list in exit_handoffs.values():
        for info in info_list:
            if info['accept_target_assist']:
                requested_targets.add(info['target'])

    assist_window_by_key: dict[tuple[str, str], dict[str, Any]] = {
        (item['agent_id'], item['move_id']): item for item in assist_windows
    }
    exit_by_agent_move: dict[tuple[str, str], dict[str, Any]] = {
        (agent_id, item['move_id']): item
        for agent_id, items in exit_handoffs.items()
        for item in items
    }

    def entry_clear_flags_for(agent_id: str, entry_mode: str) -> list[str]:
        """Return the flags cleared by this agent's entry handler in the same order."""
        clear_flags: list[str] = []
        label = labels[agent_id]
        if agent_id in requested_targets:
            clear_flags.append(f'自定义-{label} requested')
        for flag in handoff_retry_flags[agent_id]:
            if flag not in clear_flags:
                clear_flags.append(flag)
        for other in team:
            if other == agent_id:
                continue
            if entry_mode == 'auto' and other in agents_writing_observed:
                clear_flags.append(f'自定义-{labels[other]} observed')
            for flag in per_visit_flags[other]:
                if flag not in clear_flags:
                    clear_flags.append(flag)
        if entry_mode == 'auto':
            for flag in per_visit_flags[agent_id]:
                if flag not in clear_flags:
                    clear_flags.append(flag)
        for w in assist_windows:
            if w['agent_id'] == agent_id and entry_mode == 'auto':
                for flag in (
                    w['attempted_flag'],
                    w['returned_flag'],
                    w['recovery_flag'],
                    w['rebuild_flag'],
                ):
                    if flag not in clear_flags:
                        clear_flags.append(flag)
            elif w['fallback_target'] == agent_id or entry_mode == 'on_request':
                for flag in (w['returned_flag'], w['recovery_flag'], w['rebuild_flag']):
                    if flag not in clear_flags:
                        clear_flags.append(flag)
        for reset_id in entry_reset_moves[agent_id]:
            check_flag = move_check_flag_by_id.get((agent_id, reset_id))
            if check_flag is not None and check_flag not in clear_flags:
                clear_flags.append(check_flag)
            for flag in move_flag_by_id.get((agent_id, reset_id), ()):
                if flag not in clear_flags:
                    clear_flags.append(flag)
        return clear_flags

    # Determine which agents' `observed` flags will actually be written so predicates only reference written flags.
    agents_writing_observed: set[str] = set()
    if len(team) > 1:
        for agent_id in team:
            entry_mode = raw_agents[agent_id].get('entry_mode', 'auto')
            if entry_mode in ('auto', 'on_observe'):
                agents_writing_observed.add(agent_id)

    eligible_reserve_expr: dict[str, str] = {}
    if ready_reserve and len(team) > 1:
        obs_true_clause = f'[{Battle.STATUS_OBSERVED_HUD.value}, 0, {freshness:g}]'
        for reserve_id in team:
            entry_cleared = set(entry_clear_flags_for(reserve_id, raw_agents[reserve_id].get('entry_mode', 'auto')))
            move_alternatives: list[str] = []
            for move_id, move in move_specs_by_agent[reserve_id].items():
                if move.get('exit_handoff') is not None:
                    continue
                flags = move_flag_by_id.get((reserve_id, move_id), [])
                per_visit = _int_field(move, 'per_visit', f'agents.{reserve_id}.moves.{move_id}')
                stage_when_raw = move.get('stage_when')
                stage_count = per_visit if per_visit is not None and per_visit >= 2 else 1
                stage_indexes = range(stage_count) if stage_count > 1 else range(1)
                aw_info = assist_window_by_key.get((reserve_id, move_id))

                base_when_expr = (
                    _compile_condition(
                        move['when'],
                        f'agents.{reserve_id}.moves.{move_id}.when',
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        default_freshness=freshness,
                        used_signals=used_signals,
                    )
                    if move.get('when') is not None
                    else ''
                )

                common_clauses: list[str] = []
                cooldown = move.get('cooldown')
                if cooldown is not None and flags:
                    common_clauses.append(f'![{flags[0]}, 0, {float(cooldown):g}]')

                if aw_info is not None:
                    if aw_info['attempted_flag'] not in entry_cleared:
                        common_clauses.append(f'![{aw_info["attempted_flag"]}, 0, 999999]')
                elif per_visit == 1 and flags and flags[0] not in entry_cleared:
                    common_clauses.append(f'![{flags[0]}, 0, 999999]')

                req_obs = move.get('require_observed')
                move_impossible_on_entry = False
                if isinstance(req_obs, str):
                    req_flag = f'自定义-{labels[req_obs]} observed'
                    rewritten_on_entry = (
                        req_obs == reserve_id and reserve_id in agents_writing_observed
                    )
                    if req_flag not in entry_cleared:
                        common_clauses.append(f'[{req_flag}, 0, 999999]')
                    elif not rewritten_on_entry:
                        move_impossible_on_entry = True

                for blocked_id in move.get('unless_attempted') or ():
                    blocked_flags: list[str] = []
                    if (reserve_id, blocked_id) in exit_by_agent_move:
                        blocked_flags = [exit_by_agent_move[(reserve_id, blocked_id)]['attempted_flag']]
                    else:
                        blocked_flags = move_flag_by_id.get((reserve_id, blocked_id), [])
                    for blocked_flag in blocked_flags:
                        if blocked_flag not in entry_cleared:
                            _append_unique_clause(
                                common_clauses, f'![{blocked_flag}, 0, 999999]'
                            )

                for w in assist_windows:
                    if w['agent_id'] != reserve_id:
                        continue
                    if w['revisited_flag'] is not None and (
                        move_id == w['move_id'] or move_id in w['rearm_moves']
                    ):
                        cycle_flags = {w['ever_flag'], w['revisited_flag'], w['rebuild_flag']}
                        if not cycle_flags.issubset(entry_cleared):
                            _append_unique_clause(
                                common_clauses,
                                f'(![{w["ever_flag"]}, 0, 999999]'
                                f' | [{w["revisited_flag"]}, 0, 999999]'
                                f' | [{w["rebuild_flag"]}, 0, 999999])',
                            )

                for stage_idx in stage_indexes:
                    if move_impossible_on_entry:
                        continue
                    clauses = list(common_clauses)
                    stage_cond = base_when_expr
                    if stage_count > 1:
                        stage_flags = flags
                        if len(stage_flags) != stage_count:
                            continue
                        if stage_idx > 0:
                            previous_flag = stage_flags[stage_idx - 1]
                            if previous_flag in entry_cleared:
                                continue
                            min_interval = float(move.get('min_interval') or 0)
                            clauses.append(f'[{previous_flag}, {min_interval:g}, 999999]')
                        current_flag = stage_flags[stage_idx]
                        if current_flag not in entry_cleared:
                            clauses.append(f'![{current_flag}, 0, 999999]')
                        if (
                            isinstance(stage_when_raw, list)
                            and stage_idx < len(stage_when_raw)
                            and stage_when_raw[stage_idx] is not None
                        ):
                            extra = _compile_condition(
                                stage_when_raw[stage_idx],
                                f'agents.{reserve_id}.moves.{move_id}.stage_when[{stage_idx + 1}]',
                                allowed_signals=allowed_signals,
                                aliases=aliases,
                                default_freshness=freshness,
                                used_signals=used_signals,
                            )
                            stage_cond = f'{stage_cond} & {extra}' if stage_cond else extra
                    if stage_cond:
                        clauses.insert(0, stage_cond)
                    if not clauses:
                        clauses.append(obs_true_clause)
                    expr = '(' + ' & '.join(clauses) + ')'
                    if expr not in move_alternatives:
                        move_alternatives.append(expr)

            if not move_alternatives:
                raise ValueError(
                    f'agents.{reserve_id}.moves: supply at least one spend/builder move when rotation_policy is ready_reserve.'
                )
            entry_expr = '(' + ' | '.join(move_alternatives) + ')'
            eligible_reserve_expr[reserve_id] = f'({swap_in_expr[reserve_id]}) & {entry_expr}'

    active_route_flag, cancel_route_flag, ready_route_flags, ready_throttle_flags = _ready_reserve_flag_names(team, labels)
    holds_exist = any(
        move.get('hold') is not None
        for moves in move_specs_by_agent.values()
        for move in moves.values()
    )
    handoff_lock_clauses = (
        _ready_reserve_route_lock_clauses(
            active_flag=active_route_flag,
            cancel_flag=cancel_route_flag,
            team=team,
            hold_policy=hold_policy,
            anti_stall=anti_stall,
            freshness=freshness,
            holds_exist=holds_exist,
        )
        if ready_reserve else []
    )

    # Second pass: build Routine handlers (Opener + per-agent sub_handlers).
    routine_handlers: list[dict[str, Any]] = []
    if 'opener' in description and description['opener'] is not None:
        routine_handlers.append(
            _compile_opener(
                description['opener'],
                team,
                labels,
                allowed_signals,
                aliases,
                freshness,
                used_signals,
                hold_policy,
                ready_reserve,
            )
        )

    for slot_idx, agent_id in enumerate(team):
        spec = raw_agents[agent_id]
        label = labels[agent_id]
        observed_flag = f'自定义-{label} observed'
        entry_mode = spec.get('entry_mode', 'auto')
        entry_settle = float(spec.get('entry_settle_seconds', 0.0))
        write_self_observed = agent_id in agents_writing_observed
        children: list[dict[str, Any]] = []
        if ready_reserve:
            children.extend(
                _compile_ready_reserve_route_recovery(
                    agent_id=agent_id,
                    team=team,
                    labels=labels,
                    eligible_reserve_expr=eligible_reserve_expr,
                    anti_stall=anti_stall,
                    freshness=freshness,
                    hold_policy=hold_policy,
                    holds_exist=holds_exist,
                )
            )

        agent_assist_windows = [w for w in assist_windows if w['agent_id'] == agent_id]
        recent_assist_clauses = [
            f'[{w["returned_flag"]}, 0, {w["seconds"]:g}]' for w in agent_assist_windows
        ]
        recovery_guard_clauses = [
            f'![{w["recovery_flag"]}, 0, 999999]'
            for w in agent_assist_windows
            if w['fallback_target'] is not None
        ]

        # 1. Entry / Observe handler.
        if len(team) > 1 and entry_mode != 'none':
            clear_flags = entry_clear_flags_for(agent_id, entry_mode)

            if entry_mode == 'on_request':
                if agent_id not in requested_targets:
                    raise ValueError(
                        f'agents.{agent_id}.entry_mode: on_request requires a handoff targeting {agent_id}.'
                    )
                request_max_age = anti_stall.swap_retry_seconds if ready_reserve else 999999
                entry_states = f'[自定义-{label} requested, 0, {request_max_age:g}]'
                entry_ops = [_flag_op(f, clear=True) for f in clear_flags]
                if entry_settle > 0:
                    entry_ops.append(_wait_op(entry_settle))
                default_entry_name = (
                    'Settle after entry' if entry_settle > 0 else f'Observe {label}'
                )
            elif entry_mode == 'on_observe':
                prev_agent = team[(slot_idx - 1) % len(team)]
                prev_triggers = [f'![{observed_flag}, 0, 999999]']
                for flag in per_visit_flags[prev_agent]:
                    if not flag.endswith(' check'):
                        prev_triggers.append(f'[{flag}, 0, 999999]')
                if ready_reserve and agent_id in requested_targets:
                    prev_triggers.append(
                        f'[自定义-{label} requested, 0, {anti_stall.swap_retry_seconds:g}]'
                    )
                entry_states = ' | '.join(prev_triggers)
                entry_ops = [_flag_op(observed_flag)] + [
                    _flag_op(f, clear=True) for f in clear_flags
                ]
                if entry_settle > 0:
                    entry_ops.append(_wait_op(entry_settle))
                default_entry_name = f'Observe {label}'
            else:
                observe_triggers = [
                    f'[自定义-{labels[other]} observed, 0, 999999]'
                    for other in team
                    if other != agent_id and other in agents_writing_observed
                ]
                if agent_id in requested_targets:
                    request_max_age = anti_stall.swap_retry_seconds if ready_reserve else 999999
                    observe_triggers.append(f'[自定义-{label} requested, 0, {request_max_age:g}]')
                entry_states = f'({" | ".join(observe_triggers)})'
                entry_ops = [_flag_op(observed_flag)] + [
                    _flag_op(f, clear=True) for f in clear_flags
                ]
                if entry_settle > 0:
                    entry_ops.append(_wait_op(entry_settle))
                default_entry_name = f'Observe {label}'

            if ready_reserve:
                base_clear_count = len(clear_flags)
                if active_route_flag not in clear_flags:
                    clear_flags.append(active_route_flag)
                for (interm, _dest), flag in ready_route_flags.items():
                    if interm != agent_id and flag not in clear_flags:
                        clear_flags.append(flag)
                for (origin, _dest), flag in ready_throttle_flags.items():
                    if origin != agent_id and flag not in clear_flags:
                        clear_flags.append(flag)
                entry_ops.extend(
                    _flag_op(flag, clear=True) for flag in clear_flags[base_clear_count:]
                )
                obs_entry = f'[{Battle.STATUS_OBSERVED_HUD.value}, 0, {freshness:g}]'
                entry_states = f'{obs_entry} & ({entry_states})'
            children.append(
                {
                    'debug_name': str(spec.get('entry_name', default_entry_name)),
                    'states': entry_states,
                    'operations': entry_ops,
                }
            )

        # 1b. Confirm reverse-assist return on this agent when configured on a teammate's assist_window.
        for w in assist_windows:
            if w['reverse_target'] != agent_id:
                continue
            revisited_flag = w['revisited_flag']
            assert isinstance(revisited_flag, str)
            owner_id = w['agent_id']
            ret_cond = f'[{w["attempted_flag"]}, 0, 999999] & {w["low_gauge"]}'
            ret_ops: list[dict[str, Any]] = [
                _flag_op(w['returned_flag'], clear=True),
                _flag_op(w['recovery_flag'], clear=True),
                _flag_op(w['rebuild_flag'], clear=True),
                _flag_op(revisited_flag),
                _flag_op(w['attempted_flag'], clear=True),
            ]
            for rearm_id in w['rearm_moves']:
                for rflag in move_flag_by_id.get((owner_id, rearm_id), ()):
                    ret_ops.append(_flag_op(rflag, clear=True))
            confirm_name = f'Confirm {label} return after {w["move_name"]}'
            if w['confirm_return_seconds'] > 0:
                ret_ops.append(_wait_op(0.5))
                children.extend(
                    _confirmed_triplet(
                        name=confirm_name,
                        check_flag=f'自定义-{label} {w["move_id"]} return check',
                        cond=ret_cond,
                        confirm_seconds=w['confirm_return_seconds'],
                        operations=ret_ops,
                    )
                )
            else:
                children.append(
                    {
                        'debug_name': confirm_name,
                        'states': f'![{revisited_flag}, 0, 999999] & {ret_cond}',
                        'operations': ret_ops,
                    }
                )

        # 1c. Contradicted exit_handoff reconsideration (runs once before moves if resources reappear).
        for eh_item in exit_handoffs[agent_id]:
            cb = eh_item['contradiction']
            if cb is None:
                continue
            target_label = labels[eh_item['target']]
            reconsider_ops: list[dict[str, Any]] = [_flag_op(cb['reconsidered_flag'])]
            for reset_id in cb['reset_moves']:
                for rflag in move_flag_by_id.get((agent_id, reset_id), ()):
                    reconsider_ops.append(_flag_op(rflag, clear=True))
            reconsider_ops.extend(
                [
                    _flag_op(eh_item['attempted_flag'], clear=True),
                    _flag_op(f'自定义-{target_label} requested', clear=True),
                    _flag_op(eh_item['returned_flag'], clear=True),
                    _wait_op(0.55),
                ]
            )
            children.append(
                {
                    'debug_name': f'Reconsider a contradicted {eh_item["move_name"]} once',
                    'states': (
                        f'{cb["expr"]} & [{eh_item["attempted_flag"]}, 0, 999999]'
                        f' & ![{cb["reconsidered_flag"]}, 0, 999999]'
                        f' & ![自定义-{target_label} requested, 0, 999999]'
                    ),
                    'operations': reconsider_ops,
                }
            )

        # 1d. Return to teammate if an assist-window hold was interrupted before spending gauge.
        next_default = team[(slot_idx + 1) % len(team)] if len(team) > 1 else None
        for w in assist_windows:
            owner = w['agent_id']
            if owner == agent_id or w['when_raw'] is None or next_default != owner:
                continue
            unspent_expr = _compile_condition(
                w['when_raw'],
                f'agents.{owner}.assist_window_unspent',
                allowed_signals=allowed_signals,
                aliases=aliases,
                default_freshness=freshness,
                used_signals=used_signals,
            )
            owner_label = labels[owner]
            owner_name = AGENTS[owner]
            children.append(
                {
                    'debug_name': f'Return to {owner_label} after an interrupted {w["move_name"]} without gauge spend',
                    'states': (
                        f'[{w["attempted_flag"]}, 3, 999999] & ![{w["returned_flag"]}, 0, 999999]'
                        f' & [后台-1-{owner_name}, 0, {freshness:g}] & {unspent_expr}'
                        f' & ![自定义-{owner_label} requested, 0, {anti_stall.swap_retry_seconds:g}]'
                        f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                    ),
                    'operations': [
                        _flag_op(w['attempted_flag'], clear=True),
                        _flag_op(w['ever_flag'], clear=True),
                        _flag_op(f'自定义-{owner_label} requested'),
                        {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                    ],
                }
            )

        # Build post-assist-window recovery + before_moves handoffs (placed after any leading Ultimate on this agent).
        pre_move_blocks: list[dict[str, Any]] = []
        for w in agent_assist_windows:
            target = w['fallback_target']
            no_assist = f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
            if target is not None and target in swap_in_expr:
                target_label = labels[target]
                target_name = AGENTS[target]
                target_ready = swap_in_expr[target]
                base_recovery = (
                    f'[{w["ever_flag"]}, 0, 999999] & [{w["returned_flag"]}, {w["seconds"]:g}, 999999]'
                    f' & {w["low_gauge"]} & [后台-1-{target_name}, 0, {freshness:g}]'
                    f' & {target_ready} & {no_assist}'
                )
                pre_move_blocks.append(
                    {
                        'debug_name': f'Recover via eligible {target_label} after {w["move_name"]}',
                        'states': f'{base_recovery} & ![{w["recovery_flag"]}, 0, 999999]',
                        'operations': [
                            _flag_op(w['recovery_flag']),
                            _flag_op(f'自定义-{target_label} requested'),
                            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                        ],
                    }
                )
                pre_move_blocks.append(
                    {
                        'debug_name': f'Retry one missed {target_label} recovery after {w["move_name"]}',
                        'states': (
                            f'{base_recovery} & [{w["recovery_flag"]}, 3, 7]'
                            f' & [自定义-{target_label} requested, 3, 7]'
                        ),
                        'operations': [
                            _flag_op(w['returned_flag'], clear=True),
                            _flag_op(f'自定义-{target_label} requested'),
                            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                        ],
                    }
                )
                observed_atoms = _observed_signals_only(
                    swap_in_raw[target], aliases, freshness
                )
                presence = ' & '.join(observed_atoms)
                rearm_clears = [_flag_op(w['attempted_flag'], clear=True)]
                for rearm_id in w['rearm_moves']:
                    for flag in move_flag_by_id.get((agent_id, rearm_id), ()):
                        rearm_clears.append(_flag_op(flag, clear=True))
                pre_move_blocks.append(
                    {
                        'debug_name': f'Rearm {label} after a missed reverse assist',
                        'states': (
                            f'[{w["attempted_flag"]}, 0, 999999]'
                            f' & [{w["returned_flag"]}, {w["seconds"]:g}, 999999]'
                            f' & {w["low_gauge"]} & ![{w["rebuild_flag"]}, 0, 999999]'
                            f' & !({target_ready})'
                            + (f' & {presence}' if presence else '')
                            + f' & {no_assist}'
                        ),
                        'operations': [_flag_op(w['rebuild_flag']), *rearm_clears],
                    }
                )
        pre_move_blocks.extend(
            _compile_handoffs_for_position(
                'before_moves',
                agent_id=agent_id,
                spec=spec,
                team=team,
                labels=labels,
                swap_in_expr=swap_in_expr,
                observed_flag=observed_flag if write_self_observed else None,
                recent_assist_clauses=recent_assist_clauses,
                recovery_guard_clauses=recovery_guard_clauses,
                assist_by_key=assist_window_by_key,
                anti_stall=anti_stall,
                allowed_signals=allowed_signals,
                aliases=aliases,
                freshness=freshness,
                used_signals=used_signals,
                ready_reserve_lock_clauses=handoff_lock_clauses,
            )
        )
        post_assist_and_before_moves_inserted = False

        # Pre-emit unphased move rearms (e.g. Low Pyre on Phoenix) before Ultimate/spend moves.
        raw_moves = spec.get('moves', [])
        for idx, move in enumerate(raw_moves, 1):
            rw = move.get('rearm_when')
            if rw is not None and not (isinstance(rw, dict) and rw.get('assist_ref')):
                children.extend(
                    _compile_move_rearm(
                        rw,
                        f'agents.{agent_id}.moves[{idx}].rearm_when',
                        agent_id=agent_id,
                        move=move,
                        labels=labels,
                        move_flag_by_id=move_flag_by_id,
                        assist_by_key=assist_window_by_key,
                        recent_assist_clauses=recent_assist_clauses,
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        freshness=freshness,
                        used_signals=used_signals,
                    )
                )

        if not raw_moves or raw_moves[0].get('button') != 'ultimate':
            children.extend(pre_move_blocks)
            post_assist_and_before_moves_inserted = True

        # 3. Compile prioritized moves.
        after_spend_inserted = False
        stalled_exit_trailers: list[dict[str, Any]] = []
        later_check_flags_by_idx: dict[int, list[str]] = {}
        for idx in range(len(raw_moves)):
            later_checks = [
                move_check_flag_by_id[(agent_id, raw_moves[j]['id'])]
                for j in range(idx + 1, len(raw_moves))
                if (agent_id, raw_moves[j]['id']) in move_check_flag_by_id
            ]
            later_check_flags_by_idx[idx] = later_checks

        for idx, move in enumerate(raw_moves, 1):
            mpath = f'agents.{agent_id}.moves[{idx}]'
            move_id = move['id']
            move_name = str(move.get('name', move_id))
            button = move.get('button')

            if idx > 1 and not post_assist_and_before_moves_inserted and button != 'ultimate':
                children.extend(pre_move_blocks)
                post_assist_and_before_moves_inserted = True

            # Phased rearm (e.g. Low Windbloom after Phoenix return) sits right before the move it rearms.
            rw = move.get('rearm_when')
            if isinstance(rw, dict) and rw.get('assist_ref'):
                children.extend(
                    _compile_move_rearm(
                        rw,
                        f'{mpath}.rearm_when',
                        agent_id=agent_id,
                        move=move,
                        labels=labels,
                        move_flag_by_id=move_flag_by_id,
                        assist_by_key=assist_window_by_key,
                        recent_assist_clauses=recent_assist_clauses,
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        freshness=freshness,
                        used_signals=used_signals,
                    )
                )

            is_builder = (
                button in ('basic', 'special')
                and move.get('hold') is None
                and move.get('verify_spend') is None
                and move.get('exit_handoff') is None
                and move.get('assist_window') is None
            )
            if is_builder and not after_spend_inserted:
                children.extend(
                    _compile_handoffs_for_position(
                        'after_spend',
                        agent_id=agent_id,
                        spec=spec,
                        team=team,
                        labels=labels,
                        swap_in_expr=swap_in_expr,
                        observed_flag=observed_flag if write_self_observed else None,
                        recent_assist_clauses=recent_assist_clauses,
                        recovery_guard_clauses=recovery_guard_clauses,
                        assist_by_key=assist_window_by_key,
                        anti_stall=anti_stall,
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        freshness=freshness,
                        used_signals=used_signals,
                        ready_reserve_lock_clauses=handoff_lock_clauses,
                            )
                )
                after_spend_inserted = True

            when_expr = (
                _compile_condition(
                    move['when'],
                    f'{mpath}.when',
                    allowed_signals=allowed_signals,
                    aliases=aliases,
                    default_freshness=freshness,
                    used_signals=used_signals,
                )
                if move.get('when') is not None
                else ''
            )

            extra_gate_clauses: list[str] = []
            for blocked_id in move.get('unless_attempted') or ():
                if (agent_id, blocked_id) not in move_flag_by_id and (
                    agent_id,
                    blocked_id,
                ) not in exit_by_agent_move:
                    raise ValueError(
                        f'{mpath}.unless_attempted: unknown move id {blocked_id!r} on {agent_id}.'
                    )
                if (agent_id, blocked_id) in exit_by_agent_move:
                    extra_gate_clauses.append(
                        f'![{exit_by_agent_move[(agent_id, blocked_id)]["attempted_flag"]}, 0, 999999]'
                    )
                else:
                    for bflag in move_flag_by_id[(agent_id, blocked_id)]:
                        extra_gate_clauses.append(f'![{bflag}, 0, 999999]')

            req_obs = move.get('require_observed')
            if req_obs is not None:
                if (
                    not isinstance(req_obs, str)
                    or req_obs not in team
                    or req_obs not in agents_writing_observed
                ):
                    raise ValueError(
                        f'{mpath}.require_observed: select a teammate that records an observed flag.'
                    )
                extra_gate_clauses.append(
                    f'[自定义-{labels[req_obs]} observed, 0, 999999]'
                )

            # Cycle-phase gate for reverse-assist windows (and their rearm_moves).
            for w in agent_assist_windows:
                if w['revisited_flag'] is not None and (
                    move_id == w['move_id'] or move_id in w['rearm_moves']
                ):
                    extra_gate_clauses.append(_assist_cycle_gate(w))

            follow_up_flag: str | None = None
            if move.get('follow_up') is not None:
                fu = move['follow_up']
                if not isinstance(fu, dict):
                    raise ValueError(f'{mpath}.follow_up: supply a mapping.')
                check_fields(
                    fu,
                    {'name', 'button', 'min_age', 'max_age', 'post_delay'},
                    f'{mpath}.follow_up',
                )
                fu_min = fu.get('min_age', 1.5)
                fu_max = fu.get('max_age', 3.5)
                duration(fu_min, f'{mpath}.follow_up.min_age')
                duration(fu_max, f'{mpath}.follow_up.max_age')
                if float(fu_max) < float(fu_min):
                    raise ValueError(f'{mpath}.follow_up: max_age must be >= min_age.')
                fu_action = _button_operation(
                    fu.get('button', 'basic'),
                    None,
                    1,
                    fu.get('post_delay', 0.55),
                    f'{mpath}.follow_up',
                )
                follow_up_flag = f'自定义-{label} {move_id} follow_up pending'
                per_visit_flags[agent_id].append(follow_up_flag)
                children.append(
                    {
                        'debug_name': str(fu.get('name', f'Follow-up after {move_name}')),
                        'states': f'[{follow_up_flag}, {float(fu_min):g}, {float(fu_max):g}]',
                        'operations': [_flag_op(follow_up_flag, clear=True), fu_action],
                    }
                )

            protect = _bool_field(move, 'protect_hold', True, mpath)
            default_delay = 1.5 if button == 'ultimate' else 0.1
            aw_info = assist_window_by_key.get((agent_id, move_id))
            eh_info = exit_by_agent_move.get((agent_id, move_id))
            action = _button_operation(
                button,
                move.get('hold'),
                move.get('repeat'),
                move.get('post_delay', default_delay),
                mpath,
                omit_post_delay=aw_info is not None,
            )
            core_ops = _wrap_hold_operations([action], hold_policy, protect=protect)
            trailing_clears = [
                _flag_op(cflag, clear=True)
                for cflag in later_check_flags_by_idx[idx - 1]
            ]

            flags = move_flag_by_id[(agent_id, move_id)]
            per_visit = _int_field(move, 'per_visit', mpath)
            cooldown = move.get('cooldown')
            confirm_sec = move.get('confirm_seconds')

            if eh_info is not None:
                if not when_expr:
                    raise ValueError(f'{mpath}.when: exit_handoff moves require a signal condition.')
                target = eh_info['target']
                target_label = labels[target]
                target_name = AGENTS[target]
                cb = eh_info['contradiction']
                no_manual = (
                    f' & ![{cb["manual_flag"]}, 0, 999999]' if cb is not None else ''
                )
                move_ops = [
                    *([_flag_op(observed_flag)] if write_self_observed else []),
                    _flag_op(eh_info['attempted_flag']),
                    *core_ops,
                    _flag_op(eh_info['returned_flag']),
                    *trailing_clears,
                ]
                retry_handler = {
                    'debug_name': f'Retry one interrupted {move_name} after Chain',
                    'states': (
                        f'[{eh_info["attempted_flag"]}, {eh_info["retry_interrupted_after"]:g}, 999999]'
                        f' & ![{eh_info["returned_flag"]}, 0, 999999]'
                        f' & ![{eh_info["retry_flag"]}, 0, 999999]'
                        f' & ![自定义-{target_label} requested, 0, 999999]'
                        f' & {when_expr}'
                        f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                    ),
                    'operations': [
                        _flag_op(eh_info['retry_flag']),
                        *deepcopy(move_ops),
                        *(
                            [
                                _flag_op(
                                    move_check_flag_by_id[(agent_id, move_id)],
                                    clear=True,
                                )
                            ]
                            if (agent_id, move_id) in move_check_flag_by_id
                            else []
                        ),
                    ],
                }
                if confirm_sec is not None:
                    base_cond = (
                        f'![{eh_info["attempted_flag"]}, 0, 999999]'
                        + ''.join(f' & {c}' for c in extra_gate_clauses)
                        + f' & {when_expr}'
                    )
                    children.extend(
                        _confirmed_triplet(
                            name=move_name,
                            check_flag=move_check_flag_by_id[(agent_id, move_id)],
                            cond=base_cond,
                            confirm_seconds=float(confirm_sec),
                            operations=move_ops,
                            extra_confirm_clauses=[
                                f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                            ],
                            middle_extra=[retry_handler],
                        )
                    )
                else:
                    clauses = [
                        when_expr,
                        *extra_gate_clauses,
                        f'![{eh_info["attempted_flag"]}, 0, 999999]',
                        f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]',
                    ]
                    children.append(
                        {
                            'debug_name': move_name,
                            'states': ' & '.join(clauses),
                            'operations': move_ops,
                        }
                    )
                    children.append(retry_handler)

                hold_sec = eh_info['hold']
                immediate_window = (
                    f'[{eh_info["attempted_flag"]}, {hold_sec:g}, {hold_sec + 2:g}]'
                    f' & [{eh_info["returned_flag"]}, 0, 1.6]'
                )
                children.append(
                    {
                        'debug_name': f'Request {target_label}',
                        'states': (
                            f'{immediate_window}'
                            f' & [后台-1-{target_name}, 0, {freshness:g}]'
                            f' & ![自定义-{target_label} requested, 0, {anti_stall.swap_retry_seconds:g}]'
                            f'{no_manual}'
                            f' & {when_expr}'
                            f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                        ),
                        'operations': [
                            _flag_op(f'自定义-{target_label} requested'),
                            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                        ],
                    }
                )
                if eh_info['missed_chain_recovery']:
                    children.append(
                        {
                            'debug_name': f'Recover one {target_label} handoff after missed Chain',
                            'states': (
                                f'[{Battle.PLAYCOVER_MISSED_CHAIN_HUD.value}, 0, {MISSED_CHAIN_HUD_MAX_AGE}]'
                                f' & ![{Battle.PLAYCOVER_MISSED_CHAIN_NEXT_ATTEMPT.value}, 0, 3.5]'
                                f' & [{eh_info["attempted_flag"]}, {hold_sec:g}, {hold_sec + 5:g}]'
                                f' & [{eh_info["returned_flag"]}, 0, 3.5]'
                                f' & !({immediate_window})'
                                f' & [后台-1-{target_name}, 0, {freshness:g}]'
                                f' & ![自定义-{target_label} requested, 0, 999999]'
                                f'{no_manual}'
                                f' & {when_expr}'
                                f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                            ),
                            'operations': [
                                {
                                    'op_name': Battle.BTN_SWITCH_NEXT.value,
                                    'post_delay': 0.8,
                                    'after_chain_target': target_name,
                                }
                            ],
                        }
                    )
                children.append(
                    {
                        'debug_name': f'Retry one missed {target_label} handoff from fresh {label}',
                        'states': (
                            f'[自定义-{target_label} requested, 3, 7]'
                            f' & ![{eh_info["handoff_retry_flag"]}, 0, 999999]'
                            f' & [{eh_info["returned_flag"]}, 0, 8]'
                            f' & [后台-1-{target_name}, 0, {freshness:g}]'
                            f' & {when_expr}'
                            f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                        ),
                        'operations': [
                            _flag_op(eh_info['handoff_retry_flag']),
                            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                        ],
                    }
                )
                if cb is not None:
                    stalled_exit_trailers.append(
                        {
                            'debug_name': 'Pause after a second contradiction',
                            'states': (
                                f'[{eh_info["attempted_flag"]}, 0, 999999]'
                                f' & [{cb["reconsidered_flag"]}, 0, 999999]'
                                f' & {cb["expr"]}'
                                f' & ![{cb["manual_flag"]}, 0, 999999]'
                                f' & ![自定义-{target_label} requested, 0, 999999]'
                            ),
                            'operations': [_flag_op(cb['manual_flag']), _wait_op(0.5)],
                        }
                    )
                stalled_exit_trailers.append(
                    {
                        'debug_name': f'Request {target_label} again after a stalled {move_name}',
                        'states': (
                            f'[{eh_info["attempted_flag"]}, {eh_info["stalled_after"]:g}, 999999]'
                            f' & [{eh_info["returned_flag"]}, 0, 999999]'
                            f' & [后台-1-{target_name}, 0, {freshness:g}]'
                            f' & ![自定义-{target_label} requested, 0, 4]'
                            f'{no_manual}'
                            f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                        ),
                        'operations': [
                            _flag_op(f'自定义-{target_label} requested'),
                            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                        ],
                    }
                )
                continue

            if aw_info is not None:
                settle = float(move.get('post_delay', 0.8))
                duration(settle, f'{mpath}.post_delay', allow_zero=True)
                clauses = [
                    *([when_expr] if when_expr else []),
                    f'![{aw_info["attempted_flag"]}, 0, 999999]',
                    *extra_gate_clauses,
                    f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]',
                ]
                ops = [
                    *([_flag_op(observed_flag)] if write_self_observed else []),
                    _flag_op(aw_info['recovery_flag'], clear=True),
                    _flag_op(aw_info['rebuild_flag'], clear=True),
                    _flag_op(aw_info['returned_flag'], clear=True),
                    _flag_op(aw_info['attempted_flag']),
                    _flag_op(aw_info['ever_flag']),
                    *core_ops,
                    _flag_op(aw_info['returned_flag']),
                    *trailing_clears,
                ]
                if settle > 0:
                    ops.append(_wait_op(settle))
                children.append(
                    {
                        'debug_name': move_name,
                        'states': ' & '.join(clauses),
                        'operations': ops,
                    }
                )
                verify_info = verify_spend_by_key.get((agent_id, move_id))
                if verify_info is not None:
                    window_elapsed = f'[{aw_info["returned_flag"]}, 0, {aw_info["seconds"]:g}]'
                    cycle_gate = _assist_cycle_gate(aw_info)
                    self_block = f'![{aw_info["attempted_flag"]}, 0, 999999]'
                    retry_clauses = [
                        f'[{aw_info["attempted_flag"]}, {verify_info["retry_after"]:g}, 999999]',
                        f'[{aw_info["returned_flag"]}, 0, 999999]',
                        f'!{window_elapsed}',
                    ]
                    for clause in extra_gate_clauses:
                        if clause not in (cycle_gate, self_block):
                            _append_unique_clause(retry_clauses, clause)
                    if when_expr:
                        _append_unique_clause(retry_clauses, when_expr)
                    for clause in recent_assist_clauses:
                        if clause != window_elapsed:
                            _append_unique_clause(retry_clauses, f'!{clause}')
                    _append_unique_clause(retry_clauses, verify_info['still_present'])
                    for clause in handoff_lock_clauses:
                        _append_unique_clause(retry_clauses, clause)
                    _append_unique_clause(
                        retry_clauses, f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                    )
                    _append_unique_clause(
                        retry_clauses, f'![{Battle.STATUS_CHAIN_READY.value}, 0, 0.45]'
                    )
                    children.append(
                        {
                            'debug_name': (
                                str(verify_info['name'])
                                if verify_info['name'] is not None
                                else f'Retry a spend that left {move_name}'
                            ),
                            'states': ' & '.join(retry_clauses),
                            'operations': [
                                _flag_op(aw_info['attempted_flag'], clear=True),
                                _flag_op(aw_info['rebuild_flag']),
                                _wait_op(0.1),
                            ],
                        }
                    )
                continue

            if per_visit is not None and per_visit >= 2:
                min_interval = move.get('min_interval', 1.0)
                duration(min_interval, f'{mpath}.min_interval')
                stage_names = move.get('stage_names')
                if stage_names is not None:
                    if (
                        not isinstance(stage_names, list)
                        or len(stage_names) != per_visit
                        or not all(isinstance(s, str) and s.strip() for s in stage_names)
                    ):
                        raise ValueError(
                            f'{mpath}.stage_names: provide {per_visit} non-empty stage names.'
                        )
                stage_when_raw = move.get('stage_when')
                if stage_when_raw is not None and (
                    not isinstance(stage_when_raw, list) or len(stage_when_raw) != per_visit
                ):
                    raise ValueError(
                        f'{mpath}.stage_when: provide {per_visit} per-stage condition mappings.'
                    )
                reset_flags: list[str] = []
                for reset_id in move.get('resets_moves') or ():
                    if (agent_id, reset_id) not in move_flag_by_id:
                        raise ValueError(
                            f'{mpath}.resets_moves: unknown move id {reset_id!r} on {agent_id}.'
                        )
                    reset_flags.extend(move_flag_by_id[(agent_id, reset_id)])

                for stage_idx, flag in enumerate(flags):
                    label_stage = (
                        stage_names[stage_idx]
                        if stage_names is not None
                        else (move_name if stage_idx == 0 else f'{move_name} ({stage_idx + 1})')
                    )
                    stage_cond = when_expr
                    if stage_when_raw is not None and stage_when_raw[stage_idx] is not None:
                        extra = _compile_condition(
                            stage_when_raw[stage_idx],
                            f'{mpath}.stage_when[{stage_idx + 1}]',
                            allowed_signals=allowed_signals,
                            aliases=aliases,
                            default_freshness=freshness,
                            used_signals=used_signals,
                        )
                        stage_cond = f'{stage_cond} & {extra}' if stage_cond else extra
                    clauses = []
                    if stage_idx > 0:
                        clauses.append(
                            f'[{flags[stage_idx - 1]}, {float(min_interval):g}, 999999]'
                        )
                    clauses.append(f'![{flag}, 0, 999999]')
                    if stage_cond:
                        clauses.append(stage_cond)
                    clauses.extend(extra_gate_clauses)
                    for clause in recent_assist_clauses:
                        clauses.append(f'!{clause}')
                    clauses.append(f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]')
                    stage_ops = [
                        *([_flag_op(observed_flag)] if write_self_observed else []),
                        _flag_op(flag),
                        *(
                            [_flag_op(rflag, clear=True) for rflag in reset_flags]
                            if stage_idx > 0
                            else []
                        ),
                        *deepcopy(core_ops),
                        *trailing_clears,
                    ]
                    children.append(
                        {
                            'debug_name': label_stage,
                            'states': ' & '.join(clauses),
                            'operations': stage_ops,
                        }
                    )
                continue

            clauses = [*extra_gate_clauses]
            if when_expr:
                clauses.append(when_expr)
            ops_prefix: list[dict[str, Any]] = (
                [_flag_op(observed_flag)] if write_self_observed else []
            )
            if per_visit == 1:
                clauses.append(f'![{flags[0]}, 0, 999999]')
                ops_prefix.append(_flag_op(flags[0]))
            elif cooldown is not None:
                clauses.append(f'![{flags[0]}, 0, {float(cooldown):g}]')
                ops_prefix.append(_flag_op(flags[0]))
            if follow_up_flag is not None:
                ops_prefix.append(_flag_op(follow_up_flag))
            for clause in recent_assist_clauses:
                clauses.append(f'!{clause}')
            clauses.append(f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]')

            full_move_ops = [*ops_prefix, *core_ops, *trailing_clears]
            if confirm_sec is not None:
                children.extend(
                    _confirmed_triplet(
                        name=move_name,
                        check_flag=move_check_flag_by_id[(agent_id, move_id)],
                        cond=' & '.join(clauses),
                        confirm_seconds=float(confirm_sec),
                        operations=full_move_ops,
                    )
                )
            else:
                children.append(
                    {
                        'debug_name': move_name,
                        'states': ' & '.join(clauses),
                        'operations': full_move_ops,
                    }
                )

            verify_info = verify_spend_by_key.get((agent_id, move_id))
            if verify_info is not None:
                still_present = verify_info['still_present']
                vs_clauses = [f'[{flags[0]}, {verify_info["retry_after"]:g}, 999999]']
                for eh_item in exit_handoffs[agent_id]:
                    vs_clauses.append(f'![{eh_item["attempted_flag"]}, 0, 999999]')

                for clause in extra_gate_clauses:
                    _append_unique_clause(vs_clauses, clause)
                for clause in recent_assist_clauses:
                    _append_unique_clause(vs_clauses, f'!{clause}')
                _append_unique_clause(vs_clauses, still_present)
                if agent_assist_windows:
                    _append_unique_clause(
                        vs_clauses, f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
                    )
                children.append(
                    {
                        'debug_name': (
                            str(verify_info['name'])
                            if verify_info['name'] is not None
                            else f'Retry a spend that left {move_name}'
                        ),
                        'states': ' & '.join(vs_clauses),
                        'operations': [_flag_op(flags[0], clear=True), _wait_op(0.1)],
                    }
                )

        if not post_assist_and_before_moves_inserted:
            children.extend(pre_move_blocks)
            post_assist_and_before_moves_inserted = True
        if not after_spend_inserted:
            children.extend(
                _compile_handoffs_for_position(
                    'after_spend',
                    agent_id=agent_id,
                    spec=spec,
                    team=team,
                    labels=labels,
                    swap_in_expr=swap_in_expr,
                    observed_flag=observed_flag if write_self_observed else None,
                    recent_assist_clauses=recent_assist_clauses,
                    recovery_guard_clauses=recovery_guard_clauses,
                    assist_by_key=assist_window_by_key,
                    anti_stall=anti_stall,
                    allowed_signals=allowed_signals,
                    aliases=aliases,
                    freshness=freshness,
                    used_signals=used_signals,
                    ready_reserve_lock_clauses=handoff_lock_clauses,
                    )
            )
        children.extend(
            _compile_handoffs_for_position(
                'before_fallback',
                agent_id=agent_id,
                spec=spec,
                team=team,
                labels=labels,
                swap_in_expr=swap_in_expr,
                observed_flag=observed_flag if write_self_observed else None,
                recent_assist_clauses=recent_assist_clauses,
                recovery_guard_clauses=recovery_guard_clauses,
                assist_by_key=assist_window_by_key,
                anti_stall=anti_stall,
                allowed_signals=allowed_signals,
                aliases=aliases,
                freshness=freshness,
                used_signals=used_signals,
                use_auto_handoff=not ready_reserve,
            )
        )
        if ready_reserve:
            children.extend(stalled_exit_trailers)
            children.extend(
                _compile_ready_reserve_routing(
                    agent_id=agent_id,
                    team=team,
                    labels=labels,
                    eligible_reserve_expr=eligible_reserve_expr,
                    observed_flag=observed_flag if write_self_observed else None,
                    recent_assist_clauses=recent_assist_clauses,
                    recovery_guard_clauses=recovery_guard_clauses,
                    exit_handoffs=exit_handoffs,
                    hold_policy=hold_policy,
                    anti_stall=anti_stall,
                    freshness=freshness,
                    holds_exist=holds_exist,
                )
            )
        else:
            children.extend(stalled_exit_trailers)

        # 4. Basic fallback (enabled by default for every agent).
        fb_raw = spec.get('basic_fallback') or {}
        if not isinstance(fb_raw, dict):
            raise ValueError(f'agents.{agent_id}.basic_fallback: supply a mapping.')
        check_fields(
            fb_raw,
            {'enabled', 'name', 'repeat', 'post_delay', 'when', 'only_during_rebuild'},
            f'agents.{agent_id}.basic_fallback',
        )
        if _bool_field(fb_raw, 'enabled', True, f'agents.{agent_id}.basic_fallback'):
            fb_repeat = fb_raw.get('repeat', 1)
            fb_delay = fb_raw.get('post_delay', 0.5)
            fb_op = _button_operation(
                'basic',
                None,
                fb_repeat,
                fb_delay,
                f'agents.{agent_id}.basic_fallback',
            )
            fb_clauses: list[str] = []
            if _bool_field(
                fb_raw, 'only_during_rebuild', False, f'agents.{agent_id}.basic_fallback'
            ):
                if not agent_assist_windows:
                    raise ValueError(
                        f'agents.{agent_id}.basic_fallback.only_during_rebuild: requires an assist_window move on {agent_id}.'
                    )
                w0 = agent_assist_windows[0]
                fb_clauses.append(f'[{w0["rebuild_flag"]}, 0, 999999]')
                fb_clauses.append(f'![{w0["attempted_flag"]}, 0, 999999]')
            for eh_item in exit_handoffs[agent_id]:
                target_label = labels[eh_item['target']]
                fb_clauses.append(f'![{eh_item["attempted_flag"]}, 0, 999999]')
                fb_clauses.append(f'![自定义-{target_label} requested, 0, 999999]')
            for w in agent_assist_windows:
                fb_clauses.append(f'![{w["returned_flag"]}, 0, {w["seconds"]:g}]')
            if fb_raw.get('when') is not None:
                fb_clauses.append(
                    _compile_condition(
                        fb_raw['when'],
                        f'agents.{agent_id}.basic_fallback.when',
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        default_freshness=freshness,
                        used_signals=used_signals,
                    )
                )
            if len(team) > 1:
                fb_clauses.append(f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]')
            children.append(
                {
                    'debug_name': str(
                        fb_raw.get('name', 'Basic attack while nothing else applies')
                    ),
                    'states': ' & '.join(fb_clauses),
                    'operations': [
                        *([_flag_op(observed_flag)] if write_self_observed else []),
                        fb_op,
                    ],
                }
            )

        if not children:
            raise ValueError(f'agents.{agent_id}: add at least one move or enable basic_fallback.')

        parent_clauses = [_lineup_predicate(agent_id, team, freshness)]
        if ready_reserve:
            parent_clauses.append(f'[{Battle.STATUS_OBSERVED_HUD.value}, 0, {freshness:g}]')
        if spec.get('observed_gauge') is not None:
            parent_clauses.append(
                _compile_condition(
                    spec['observed_gauge'],
                    f'agents.{agent_id}.observed_gauge',
                    allowed_signals=allowed_signals,
                    aliases=aliases,
                    default_freshness=freshness,
                    used_signals=used_signals,
                )
            )
        raw_suppress = spec.get('suppress_when_requested')
        if raw_suppress is None:
            suppress_targets = [
                other for other in team if other != agent_id and other in requested_targets
            ]
        else:
            if not isinstance(raw_suppress, list) or not all(
                isinstance(t, str) and t in team and t != agent_id for t in raw_suppress
            ):
                raise ValueError(
                    f'agents.{agent_id}.suppress_when_requested: list valid teammate IDs.'
                )
            suppress_targets = [t for t in raw_suppress if t in requested_targets]
        for other in suppress_targets:
            parent_clauses.append(
                f'![自定义-{labels[other]} requested, 0, {anti_stall.swap_retry_seconds:g}]'
            )
        if len(team) > 1 and _bool_field(
            spec, 'block_on_chain_prompt', True, f'agents.{agent_id}'
        ):
            parent_clauses.append(f'![{Battle.STATUS_CHAIN_READY.value}]')

        routine_handlers.append(
            {
                'debug_name': label,
                'states': ' & '.join(parent_clauses),
                'sub_handlers': children,
            }
        )

    scenes: list[dict[str, Any]] = [
        {
            'triggers': [],
            'priority': 10,
            'interval': float(intervals.get('routine_interval', 0.05)),
            'handlers': routine_handlers,
        }
    ]

    if len(team) > 1:
        route_clear_ops = (
            [
                _flag_op(active_route_flag, clear=True),
                *(_flag_op(flag, clear=True) for flag in ready_route_flags.values()),
            ]
            if ready_reserve and len(team) == 3
            else None
        )
        chain_scene = _build_chain_scene(
            description.get('chain_policy'),
            team,
            allowed_signals,
            aliases,
            freshness,
            used_signals,
            route_clear_ops=route_clear_ops,
        )
        if chain_scene is not None:
            scenes.append(chain_scene)
        assist_scene = _build_assist_scene(
            qa_spec,
            team,
            labels,
            swap_in_expr,
            assist_windows,
            exit_handoffs,
            allowed_signals,
            aliases,
            freshness,
            used_signals,
            route_clear_ops=route_clear_ops,
        )
        if assist_scene is not None:
            scenes.append(assist_scene)

    written_flags = _collect_written_flags(scenes)
    if dodge_policy.enabled:
        scenes.append(
            _build_dodge_scene(
                dodge_policy,
                hold_policy,
                team,
                labels,
                swap_in_expr,
                assist_windows,
                written_flags,
                freshness,
            )
        )

    abnormal_used = bool(used_signals & _ABNORMAL_STATES)
    abnormal_interval = intervals.get(
        'abnormal_status_interval', 1 if abnormal_used else 0
    )
    if abnormal_used and abnormal_interval <= 0:
        raise ValueError(
            'description.intervals.abnormal_status_interval: must be > 0 when abnormal signals are used.'
        )

    preset: dict[str, Any] = {}
    for meta_key in ('author', 'version', 'introduction'):
        if isinstance(description.get(meta_key), str) and description[meta_key]:
            preset[meta_key] = description[meta_key]
    preset['team_list'] = [[AGENTS[member] for member in team]]
    preset['check_dodge_interval'] = (
        float(intervals.get('check_dodge_interval', 0.02))
        if dodge_policy.enabled
        else 0
    )
    preset['check_agent_interval'] = float(intervals.get('check_agent_interval', 0.2))
    preset['check_chain_interval'] = float(intervals.get('check_chain_interval', 0.2))
    preset['check_quick_interval'] = float(intervals.get('check_quick_interval', 0.2))
    preset['auto_lock_interval'] = 0
    preset['auto_turn_interval'] = 0
    preset['fallback_attack_enabled'] = False
    if abnormal_interval > 0:
        preset['abnormal_status_interval'] = abnormal_interval
    preset['scenes'] = scenes

    validate_preset(preset)
    if check_touch:
        validate_touch_preset(preset)
    return preset


def _compile_move_rearm(
    raw: object,
    path: str,
    *,
    agent_id: str,
    move: Mapping[str, Any],
    labels: Mapping[str, str],
    move_flag_by_id: Mapping[tuple[str, str], list[str]],
    assist_by_key: Mapping[tuple[str, str], dict[str, Any]],
    recent_assist_clauses: Sequence[str],
    allowed_signals: set[str],
    aliases: Mapping[str, str],
    freshness: float,
    used_signals: set[str],
) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        raise ValueError(f'{path}: supply a mapping.')
    check_fields(
        raw, {'name', 'when', 'confirm_seconds', 'assist_ref'}, path
    )
    move_id = move['id']
    flags = move_flag_by_id.get((agent_id, move_id), [])
    if not flags:
        raise ValueError(f'{path}: requires a per_visit or assist_window move.')
    when_expr = _compile_condition(
        raw.get('when'),
        f'{path}.when',
        allowed_signals=allowed_signals,
        aliases=aliases,
        default_freshness=freshness,
        used_signals=used_signals,
    )
    clauses = [f'[{flags[0]}, 0, 999999]']
    if raw.get('assist_ref') is not None:
        aw_ref = _resolve_assist_ref(raw['assist_ref'], f'{path}.assist_ref', assist_by_key)
        if aw_ref['revisited_flag'] is None:
            raise ValueError(
                f'{path}.assist_ref: referenced assist_window must define reverse_target.'
            )
        clauses.append(f'[{aw_ref["revisited_flag"]}, 0, 999999]')
    clauses.append(when_expr)
    clears: list[dict[str, Any]] = [_flag_op(f, clear=True) for f in flags]
    aw_self = assist_by_key.get((agent_id, move_id))
    if aw_self is not None:
        for rearm_id in aw_self['rearm_moves']:
            for rflag in move_flag_by_id.get((agent_id, rearm_id), ()):
                clears.append(_flag_op(rflag, clear=True))

    rearm_name = str(raw.get('name', f'Rearm {move.get("name", move_id)}'))
    confirm_sec = raw.get('confirm_seconds')
    if confirm_sec is not None:
        duration(confirm_sec, f'{path}.confirm_seconds')
        clears.append(_wait_op(0.5))
        return _confirmed_triplet(
            name=rearm_name,
            check_flag=f'自定义-{labels[agent_id]} {move_id} rearm check',
            cond=' & '.join(clauses),
            confirm_seconds=float(confirm_sec),
            operations=clears,
            extra_confirm_clauses=[f'!{c}' for c in recent_assist_clauses],
        )
    clauses.extend(f'!{c}' for c in recent_assist_clauses)
    return [
        {
            'debug_name': rearm_name,
            'states': ' & '.join(clauses),
            'operations': clears,
        }
    ]


def _ready_reserve_flag_names(
    team: Sequence[str], labels: Mapping[str, str]
) -> tuple[str, str, dict[tuple[str, str], str], dict[tuple[str, str], str]]:
    """Return shared, cancellation, per-intermediate route, and throttle flag names."""
    active = '自定义-Ready reserve route active'
    cancelled = '自定义-Ready reserve route cancelled'
    routes: dict[tuple[str, str], str] = {}
    throttles: dict[tuple[str, str], str] = {}
    if len(team) == 3:
        for interm in team:
            for dest in team:
                if dest == interm:
                    continue
                routes[(interm, dest)] = f'自定义-Route {labels[dest]} via {labels[interm]}'
        for origin in team:
            for dest in team:
                if dest == origin:
                    continue
                throttles[(origin, dest)] = (
                    f'自定义-Throttle route {labels[origin]} to {labels[dest]}'
                )
    return active, cancelled, routes, throttles


def _ready_reserve_route_lock_clauses(
    *,
    active_flag: str,
    cancel_flag: str,
    team: Sequence[str],
    hold_policy: HoldProtectionPolicy,
    anti_stall: AntiStallPolicy,
    freshness: float,
    holds_exist: bool,
) -> list[str]:
    """Return the route-suppression clauses shared by routing and handoffs."""
    swap_win = anti_stall.swap_retry_seconds
    cancel_suppress = max(round(freshness + 0.05, 4), 0.5)
    clauses: list[str] = []
    if len(team) == 3:
        clauses.extend([
            f'![{active_flag}, 0, {swap_win:g}]',
            f'![{cancel_flag}, 0, {cancel_suppress:g}]',
        ])
    if hold_policy.enabled and holds_exist:
        clauses.append(f'![{HOLD_IN_PROGRESS_FLAG}, 0, {hold_policy.max_marker_age:g}]')
    return clauses


def _compile_ready_reserve_route_recovery(
    *,
    agent_id: str,
    team: Sequence[str],
    labels: Mapping[str, str],
    eligible_reserve_expr: Mapping[str, str],
    anti_stall: AntiStallPolicy,
    freshness: float,
    hold_policy: HoldProtectionPolicy,
    holds_exist: bool,
) -> list[dict[str, Any]]:
    """Compile hop completion and cancellation handlers ahead of entry handling."""
    if len(team) != 3 or agent_id not in eligible_reserve_expr:
        return []
    active_flag, cancel_flag, route_flags, _ = _ready_reserve_flag_names(team, labels)
    swap_win = anti_stall.swap_retry_seconds
    cancel_suppress = max(round(freshness + 0.05, 4), 0.5)
    obs_hud = f'[{Battle.STATUS_OBSERVED_HUD.value}, 0, {freshness:g}]'
    label = labels[agent_id]
    rows: list[dict[str, Any]] = []

    for dest in team:
        if dest == agent_id:
            continue
        origin = next(item for item in team if item not in (agent_id, dest))
        route_flag = route_flags[(agent_id, dest)]
        hop_states = [
            obs_hud,
            f'[{route_flag}, 0, {swap_win:g}]',
            f'![{route_flag}, {swap_win:g}, 999999]',
            f'[后台-1-{AGENTS[dest]}, 0, {freshness:g}]',
            f'[后台-2-{AGENTS[origin]}, 0, {freshness:g}]',
            eligible_reserve_expr[dest],
            f'![自定义-{labels[dest]} requested, 0, {swap_win:g}]',
            f'![{cancel_flag}, 0, {cancel_suppress:g}]',
            *(
                [f'![{HOLD_IN_PROGRESS_FLAG}, 0, {hold_policy.max_marker_age:g}]']
                if hold_policy.enabled and holds_exist
                else []
            ),
            f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]',
            f'![{Battle.STATUS_CHAIN_READY.value}, 0, 0.45]',
        ]
        rows.append(
            {
                'debug_name': f'Continue route via {label} to {labels[dest]} (hop 2)',
                'states': ' & '.join(hop_states),
                'operations': [
                    _flag_op(route_flag, clear=True),
                    _flag_op(active_flag, clear=True),
                    _flag_op(f'自定义-{labels[dest]} requested'),
                    {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                ],
            }
        )
        invalid_hop_clauses = [
            f'![后台-1-{AGENTS[dest]}, 0, {freshness:g}]',
            f'![后台-2-{AGENTS[origin]}, 0, {freshness:g}]',
            f'!({eligible_reserve_expr[dest]})',
            f'[{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]',
            f'[{Battle.STATUS_CHAIN_READY.value}, 0, 0.45]',
        ]
        if hold_policy.enabled and holds_exist:
            invalid_hop_clauses.append(
                f'[{HOLD_IN_PROGRESS_FLAG}, 0, {hold_policy.max_marker_age:g}]'
            )
        cancel_states = (
            f'{obs_hud} & ('
            f'([{route_flag}, 0, {swap_win:g}] & ({" | ".join(invalid_hop_clauses)}))'
            f' | [{route_flag}, {swap_win:g}, 999999]'
            f')'
        )
        rows.append(
            {
                'debug_name': f'Cancel stale route via {label} to {labels[dest]}',
                'states': cancel_states,
                'operations': [
                    _flag_op(route_flag, clear=True),
                    _flag_op(active_flag, clear=True),
                    _flag_op(cancel_flag),
                ],
            }
        )

    for dest in team:
        if dest == agent_id:
            continue
        interm = next(item for item in team if item not in (agent_id, dest))
        route_flag = route_flags[(interm, dest)]
        rows.append(
            {
                'debug_name': (
                    f'Cancel unaccepted route from {label} to {labels[dest]} via {labels[interm]}'
                ),
                'states': (
                    f'{obs_hud} & (([{route_flag}, 0, {swap_win:g}])'
                    f' | [{route_flag}, {swap_win:g}, 999999])'
                ),
                'operations': [
                    _flag_op(route_flag, clear=True),
                    _flag_op(active_flag, clear=True),
                    _flag_op(cancel_flag),
                ],
            }
        )
    return rows


def _compile_ready_reserve_routing(
    *,
    agent_id: str,
    team: Sequence[str],
    labels: Mapping[str, str],
    eligible_reserve_expr: Mapping[str, str],
    observed_flag: str | None,
    recent_assist_clauses: Sequence[str],
    recovery_guard_clauses: Sequence[str],
    exit_handoffs: Mapping[str, Sequence[Mapping[str, Any]]],
    hold_policy: HoldProtectionPolicy,
    anti_stall: AntiStallPolicy,
    freshness: float,
    holds_exist: bool,
) -> list[dict[str, Any]]:
    """Compile ready-reserve slot routing after spends and before Basic fallback."""
    if len(team) < 2:
        return []
    active_flag, cancel_flag, route_flags, throttle_flags = _ready_reserve_flag_names(team, labels)
    swap_win = anti_stall.swap_retry_seconds
    lock_guards = [
        *_ready_reserve_route_lock_clauses(
            active_flag=active_flag,
            cancel_flag=cancel_flag,
            team=team,
            hold_policy=hold_policy,
            anti_stall=anti_stall,
            freshness=freshness,
            holds_exist=holds_exist,
        ),
        f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]',
        f'![{Battle.STATUS_CHAIN_READY.value}, 0, 0.45]',
        *(f'!{clause}' for clause in recent_assist_clauses),
        *recovery_guard_clauses,
        *(
            f'![{eh["attempted_flag"]}, 0, 999999]'
            for eh in exit_handoffs.get(agent_id, ())
        ),
        *(
            f'![自定义-{labels[other]} requested, 0, {swap_win:g}]'
            for other in team
            if other != agent_id
        ),
    ]
    rows: list[dict[str, Any]] = []
    for cand in team:
        if cand == agent_id or cand not in eligible_reserve_expr:
            continue
        rows.append(
            {
                'debug_name': f'Route to ready {labels[cand]} in slot 1',
                'states': ' & '.join(
                    [
                        f'[后台-1-{AGENTS[cand]}, 0, {freshness:g}]',
                        eligible_reserve_expr[cand],
                        *lock_guards,
                    ]
                ),
                'operations': [
                    *([_flag_op(observed_flag)] if observed_flag is not None else []),
                    _flag_op(f'自定义-{labels[cand]} requested'),
                    {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                ],
            }
        )
    if len(team) == 3:
        for dest in team:
            if dest == agent_id or dest not in eligible_reserve_expr:
                continue
            for interm in team:
                if interm in (agent_id, dest):
                    continue
                rows.append(
                    {
                        'debug_name': f'Route to {labels[dest]} via {labels[interm]} (hop 1)',
                        'states': ' & '.join(
                            [
                                f'[后台-1-{AGENTS[interm]}, 0, {freshness:g}]',
                                f'[后台-2-{AGENTS[dest]}, 0, {freshness:g}]',
                                eligible_reserve_expr[dest],
                                f'![{throttle_flags[(agent_id, dest)]}, 0, {swap_win:g}]',
                                *lock_guards,
                            ]
                        ),
                        'operations': [
                            *([_flag_op(observed_flag)] if observed_flag is not None else []),
                            _flag_op(active_flag),
                            _flag_op(route_flags[(interm, dest)]),
                            _flag_op(throttle_flags[(agent_id, dest)]),
                            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.45},
                        ],
                    }
                )
    return rows


def _compile_handoffs_for_position(
    position: str,
    *,
    agent_id: str,
    spec: Mapping[str, Any],
    team: Sequence[str],
    labels: Mapping[str, str],
    swap_in_expr: Mapping[str, str],
    observed_flag: str | None,
    recent_assist_clauses: Sequence[str],
    recovery_guard_clauses: Sequence[str],
    assist_by_key: Mapping[tuple[str, str], dict[str, Any]],
    anti_stall: AntiStallPolicy,
    allowed_signals: set[str],
    aliases: Mapping[str, str],
    freshness: float,
    used_signals: set[str],
    use_auto_handoff: bool = True,
    ready_reserve_lock_clauses: Sequence[str] = (),
) -> list[dict[str, Any]]:
    result_rows: list[dict[str, Any]] = []
    raw_handoffs = spec.get('handoffs')
    if raw_handoffs is not None:
        for hidx, item in enumerate(raw_handoffs, 1):
            hpath = f'agents.{agent_id}.handoffs[{hidx}]'
            check_fields(
                item,
                {
                    'name',
                    'target',
                    'when',
                    'position',
                    'phase',
                    'assist_ref',
                    'confirm_seconds',
                    'require_next_slot',
                    'post_delay',
                },
                hpath,
            )
            pos = item.get('position', 'after_spend')
            if pos not in ('before_moves', 'after_spend', 'before_fallback'):
                raise ValueError(
                    f'{hpath}.position: choose before_moves, after_spend, or before_fallback.'
                )
            if pos != position:
                continue
            target = item['target']
            target_label = labels[target]
            target_name = AGENTS[target]
            phase = item.get('phase', 'always')
            if phase not in ('always', 'before_first_assist', 'after_assist_return'):
                raise ValueError(
                    f'{hpath}.phase: choose always, before_first_assist, or after_assist_return.'
                )

            clauses: list[str] = list(ready_reserve_lock_clauses)
            if phase != 'always':
                aw_ref = _resolve_assist_ref(
                    item.get('assist_ref'), f'{hpath}.assist_ref', assist_by_key
                )
                if phase == 'before_first_assist':
                    clauses.append(f'![{aw_ref["ever_flag"]}, 0, 999999]')
                else:
                    if aw_ref['revisited_flag'] is None:
                        raise ValueError(
                            f'{hpath}.assist_ref: referenced assist_window must define reverse_target.'
                        )
                    clauses.append(f'[{aw_ref["revisited_flag"]}, 0, 999999]')

            require_slot = _bool_field(item, 'require_next_slot', True, hpath)
            if require_slot:
                clauses.append(f'[后台-1-{target_name}, 0, {freshness:g}]')
            if 'when' in item and item['when'] is not None:
                clauses.append(
                    _compile_condition(
                        item['when'],
                        f'{hpath}.when',
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        default_freshness=freshness,
                        used_signals=used_signals,
                    )
                )
            elif target in swap_in_expr:
                clauses.append(swap_in_expr[target])
            else:
                raise ValueError(
                    f'{hpath}: specify when or define swap_in on {target}.'
                )
            clauses.append(
                f'![自定义-{target_label} requested, 0, {anti_stall.swap_retry_seconds:g}]'
            )
            clauses.append(f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]')
            clauses.extend(recovery_guard_clauses)

            delay = item.get('post_delay', 0.8)
            duration(delay, f'{hpath}.post_delay', allow_zero=True)
            handoff_name = str(item.get('name', f'Request {target_label}'))
            ops = [
                *([_flag_op(observed_flag)] if observed_flag is not None else []),
                _flag_op(f'自定义-{target_label} requested'),
                {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': float(delay)},
            ]
            confirm_sec = item.get('confirm_seconds')
            if confirm_sec is not None:
                duration(confirm_sec, f'{hpath}.confirm_seconds')
                result_rows.extend(
                    _confirmed_triplet(
                        name=handoff_name,
                        check_flag=f'自定义-{labels[agent_id]} handoff {hidx} check',
                        cond=' & '.join(clauses),
                        confirm_seconds=float(confirm_sec),
                        operations=ops,
                        extra_confirm_clauses=[
                            *ready_reserve_lock_clauses,
                            *(f'!{c}' for c in recent_assist_clauses),
                        ],
                    )
                )
            else:
                for clause in recent_assist_clauses:
                    clauses.append(f'!{clause}')
                result_rows.append(
                    {
                        'debug_name': handoff_name,
                        'states': ' & '.join(clauses),
                        'operations': ops,
                    }
                )
    elif (
        position == 'before_fallback'
        and use_auto_handoff
        and _bool_field(spec, 'auto_handoff', True, f'agents.{agent_id}')
        and len(team) > 1
    ):
        for candidate in team:
            if candidate == agent_id or candidate not in swap_in_expr:
                continue
            target_label = labels[candidate]
            target_name = AGENTS[candidate]
            clauses = [
                f'[后台-1-{target_name}, 0, {freshness:g}]',
                swap_in_expr[candidate],
                f'![自定义-{target_label} requested, 0, {anti_stall.swap_retry_seconds:g}]',
                f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]',
                *(f'!{clause}' for clause in recent_assist_clauses),
                *recovery_guard_clauses,
            ]
            result_rows.append(
                {
                    'debug_name': f'Request {target_label}',
                    'states': ' & '.join(clauses),
                    'operations': [
                        *([_flag_op(observed_flag)] if observed_flag is not None else []),
                        _flag_op(f'自定义-{target_label} requested'),
                        {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
                    ],
                }
            )
    return result_rows


def _collect_written_flags(scenes: Iterable[Mapping[str, Any]]) -> set[str]:
    written: set[str] = set()

    def walk(handlers: Sequence[Mapping[str, Any]]) -> None:
        for handler in handlers:
            if 'sub_handlers' in handler:
                walk(handler['sub_handlers'])
            else:
                for op in handler.get('operations', ()):
                    if op.get('op_name') == '设置状态' and op.get('seconds_add', 0) == 0:
                        if 'state' in op:
                            written.add(op['state'])
                        for name in op.get('state_list', ()):
                            written.add(name)

    for scene in scenes:
        walk(scene.get('handlers', ()))
    return written


def _build_chain_scene(
    raw: object,
    team: Sequence[str],
    allowed_signals: set[str],
    aliases: Mapping[str, str],
    freshness: float,
    used_signals: set[str],
    route_clear_ops: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    if raw is not None and not isinstance(raw, dict):
        raise ValueError('chain_policy: supply a mapping.')
    spec = raw or {}
    check_fields(spec, {'enabled', 'priority', 'interval', 'preferences'}, 'chain_policy')
    if not _bool_field(spec, 'enabled', True, 'chain_policy'):
        return None
    priority = spec.get('priority', 100)
    if type(priority) is not int or priority < 85:
        raise ValueError('chain_policy.priority: enter an integer >= 85.')
    interval = spec.get('interval', 0.2)
    duration(interval, 'chain_policy.interval')

    prefs = spec.get('preferences') or {}
    if not isinstance(prefs, dict):
        raise ValueError('chain_policy.preferences: supply a mapping keyed by agent_id.')
    check_fields(prefs, set(team), 'chain_policy.preferences')

    contexts: list[tuple[str, str, str]] = []
    for idx, front_id in enumerate(team):
        front_name = AGENTS[front_id]
        ordered_teammates = [
            team[(idx + offset) % len(team)] for offset in range(1, len(team))
        ]
        if front_id in prefs:
            entries = prefs[front_id]
            if not isinstance(entries, list) or not entries:
                raise ValueError(
                    f'chain_policy.preferences.{front_id}: supply a non-empty list.'
                )
            unconditional_seen: set[str] = set()
            for eidx, entry in enumerate(entries, 1):
                epath = f'chain_policy.preferences.{front_id}[{eidx}]'
                if not isinstance(entry, dict):
                    raise ValueError(f'{epath}: supply a mapping.')
                check_fields(entry, {'target', 'when'}, epath)
                target_id = entry.get('target')
                if target_id not in ordered_teammates:
                    raise ValueError(f'{epath}.target: select a teammate on the team.')
                cond = (
                    _compile_condition(
                        entry['when'],
                        f'{epath}.when',
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        default_freshness=freshness,
                        used_signals=used_signals,
                    )
                    if entry.get('when') is not None
                    else ''
                )
                if not cond:
                    unconditional_seen.add(target_id)
                contexts.append((front_name, AGENTS[target_id], cond))
            for fallback_id in ordered_teammates:
                if fallback_id not in unconditional_seen:
                    contexts.append((front_name, AGENTS[fallback_id], ''))
        else:
            for target_id in ordered_teammates:
                contexts.append((front_name, AGENTS[target_id], ''))

    handlers = [
        {
            'debug_name': f'Chain from {front} to {target} on {side}',
            'states': (
                f'[前台-{front}, 0, 0.8] & [{action.observation_prefix}-{target}, 0, 0.45]'
                + (f' & {cond}' if cond else '')
            ),
            'operations': [{'op_name': action.value, 'prompt_agent': target}],
        }
        for front, target, cond in contexts
        for side, action in (
            ('left', PromptAction.CHAIN_LEFT),
            ('right', PromptAction.CHAIN_RIGHT),
        )
    ]
    if route_clear_ops:
        for handler in handlers:
            handler['operations'] = [*handler['operations'], *deepcopy(route_clear_ops)]
    return {
        'triggers': [Battle.STATUS_CHAIN_READY.value],
        'priority': priority,
        'interval': float(interval),
        'handlers': handlers,
    }


def _build_assist_scene(
    spec: Mapping[str, Any] | None,
    team: Sequence[str],
    labels: Mapping[str, str],
    swap_in_expr: Mapping[str, str],
    assist_windows: Sequence[Mapping[str, Any]],
    exit_handoffs: Mapping[str, Sequence[Mapping[str, Any]]],
    allowed_signals: set[str],
    aliases: Mapping[str, str],
    freshness: float,
    used_signals: set[str],
    route_clear_ops: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    cfg = dict(spec or {})
    if not _bool_field(cfg, 'enabled', True, 'quick_assist_policy'):
        return None
    priority = cfg.get('priority', 80)
    if type(priority) is not int or not 60 <= priority <= 95:
        raise ValueError('quick_assist_policy.priority: enter an integer between 60 and 95.')
    interval = cfg.get('interval', 0.2)
    duration(interval, 'quick_assist_policy.interval')

    common = f'[{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
    aw_by_key = {(w['agent_id'], w['move_id']): dict(w) for w in assist_windows}
    handlers: list[dict[str, Any]] = []

    raw_rules = cfg.get('rules')
    if raw_rules is not None:
        if not isinstance(raw_rules, list) or not raw_rules:
            raise ValueError('quick_assist_policy.rules: supply a non-empty list.')
        for ridx, rule in enumerate(raw_rules, 1):
            rpath = f'quick_assist_policy.rules[{ridx}]'
            if not isinstance(rule, dict):
                raise ValueError(f'{rpath}: supply a mapping.')
            check_fields(
                rule,
                {
                    'name',
                    'target',
                    'from_front',
                    'reserve_slot',
                    'when',
                    'require_assist_window',
                    'exclude_assist_window',
                    'require_assist_return',
                    'mark_target_requested',
                },
                rpath,
            )
            target_id = rule.get('target')
            if not isinstance(target_id, str) or target_id not in team:
                raise ValueError(f'{rpath}.target: select an agent on the team.')
            target_name = AGENTS[target_id]
            clauses = [common, f'[快速支援-{target_name}, 0, 0.45]']

            from_front = rule.get('from_front')
            if from_front is not None:
                if from_front not in team or from_front == target_id:
                    raise ValueError(f'{rpath}.from_front: select a distinct front agent.')
                clauses.append(f'[前台-{AGENTS[from_front]}, 0, {freshness:g}]')

            reserve_slot = _int_field(rule, 'reserve_slot', rpath)
            if reserve_slot is not None:
                if reserve_slot not in (1, 2) or reserve_slot >= len(team):
                    raise ValueError(f'{rpath}.reserve_slot: invalid reserve slot for team size.')
                clauses.append(f'[后台-{reserve_slot}-{target_name}, 0, {freshness:g}]')
            elif from_front is None:
                clauses.append(f'[后台-{target_name}, 0, {freshness:g}]')

            if rule.get('require_assist_return') is not None:
                aw_ret = _resolve_assist_ref(
                    rule['require_assist_return'],
                    f'{rpath}.require_assist_return',
                    aw_by_key,
                )
                if aw_ret['revisited_flag'] is None:
                    raise ValueError(
                        f'{rpath}.require_assist_return: referenced assist_window must define reverse_target.'
                    )
                clauses.append(f'[{aw_ret["revisited_flag"]}, 0, 999999]')

            if rule.get('require_assist_window') is not None:
                aw = _resolve_assist_ref(
                    rule['require_assist_window'],
                    f'{rpath}.require_assist_window',
                    aw_by_key,
                )
                clauses.append(f'[{aw["returned_flag"]}, 0, {aw["seconds"]:g}]')
                clauses.append(aw['low_gauge'])

            if rule.get('exclude_assist_window') is not None:
                aw = _resolve_assist_ref(
                    rule['exclude_assist_window'],
                    f'{rpath}.exclude_assist_window',
                    aw_by_key,
                )
                clauses.append(f'![{aw["returned_flag"]}, 0, {aw["seconds"]:g}]')

            if rule.get('when') is not None:
                clauses.append(
                    _compile_condition(
                        rule['when'],
                        f'{rpath}.when',
                        allowed_signals=allowed_signals,
                        aliases=aliases,
                        default_freshness=freshness,
                        used_signals=used_signals,
                    )
                )
            ops: list[dict[str, Any]] = []
            if _bool_field(rule, 'mark_target_requested', False, rpath):
                ops.append(_flag_op(f'自定义-{labels[target_id]} requested'))
            ops.append({'op_name': PromptAction.ASSIST.value, 'prompt_agent': target_name})
            handlers.append(
                {
                    'debug_name': str(rule.get('name', f'Quick Assist to {labels[target_id]}')),
                    'states': ' & '.join(clauses),
                    'operations': ops,
                }
            )
    else:
        for target_id in team:
            target_name = AGENTS[target_id]
            clauses = [
                common,
                f'[快速支援-{target_name}, 0, 0.45]',
                f'[后台-{target_name}, 0, {freshness:g}]',
            ]
            if target_id in swap_in_expr:
                clauses.append(swap_in_expr[target_id])
            handlers.append(
                {
                    'debug_name': f'Accept {labels[target_id]} Quick Assist',
                    'states': ' & '.join(clauses),
                    'operations': [
                        {'op_name': PromptAction.ASSIST.value, 'prompt_agent': target_name}
                    ],
                }
            )

    existing_names = {h['debug_name'] for h in handlers}
    for agent_id, items in exit_handoffs.items():
        for eh in items:
            if not eh['accept_target_assist']:
                continue
            target_id = eh['target']
            target_label = labels[target_id]
            target_name = AGENTS[target_id]
            debug_name = f'Accept {target_label} assist after {eh["move_name"]}'
            if debug_name in existing_names:
                continue
            handlers.append(
                {
                    'debug_name': debug_name,
                    'states': (
                        f'{common} & [快速支援-{target_name}, 0, 0.45]'
                        f' & [前台-{AGENTS[agent_id]}, 0, {freshness:g}]'
                        f' & [{eh["attempted_flag"]}, 0, 999999]'
                        f' & [{eh["returned_flag"]}, 0, 999999]'
                    ),
                    'operations': [
                        _flag_op(f'自定义-{target_label} requested'),
                        {'op_name': PromptAction.ASSIST.value, 'prompt_agent': target_name},
                    ],
                }
            )

    if not handlers:
        return None
    if route_clear_ops:
        for handler in handlers:
            handler['operations'] = [*handler['operations'], *deepcopy(route_clear_ops)]
    return {
        'triggers': [Battle.STATUS_QUICK_ASSIST_READY.value],
        'priority': priority,
        'interval': float(interval),
        'handlers': handlers,
    }


def _build_dodge_scene(
    dodge_policy: DodgePolicy,
    hold_policy: HoldProtectionPolicy,
    team: Sequence[str],
    labels: Mapping[str, str],
    swap_in_expr: Mapping[str, str],
    assist_windows: Sequence[Mapping[str, Any]],
    written_flags: set[str],
    freshness: float,
) -> dict[str, Any]:
    guard_clauses: list[str] = []
    if hold_policy.enabled and HOLD_IN_PROGRESS_FLAG in written_flags:
        guard_clauses.append(
            f'![{HOLD_IN_PROGRESS_FLAG}, 0, {hold_policy.max_marker_age:g}]'
        )
    for w in assist_windows:
        if w['returned_flag'] in written_flags:
            guard_clauses.append(f'![{w["returned_flag"]}, 0, {w["seconds"]:g}]')
    for target_id in team:
        req_flag = f'自定义-{labels[target_id]} requested'
        if req_flag in written_flags:
            guard_clauses.append(
                f'![{req_flag}, 0, {dodge_policy.swap_suppress_seconds:g}]'
            )
    if len(team) > 1:
        guard_clauses.append(f'![{Battle.STATUS_CHAIN_READY.value}, 0, 0.45]')
        guard_clauses.append(f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]')

    suffix = (' & ' + ' & '.join(guard_clauses)) if guard_clauses else ''
    flash_age = dodge_policy.flash_max_age
    handlers: list[dict[str, Any]] = []

    if dodge_policy.mode == 'parry_yellow_dodge_red' and len(team) > 1:
        for target_id in team:
            if target_id not in swap_in_expr:
                continue
            target_label = labels[target_id]
            target_name = AGENTS[target_id]
            req_flag = f'自定义-{target_label} requested'
            parry_ops: list[dict[str, Any]] = []
            if req_flag in written_flags:
                parry_ops.append(_flag_op(req_flag))
            parry_ops.append(
                {
                    'op_name': Battle.BTN_SWITCH_NEXT.value,
                    'post_delay': dodge_policy.post_delay,
                }
            )
            handlers.append(
                {
                    'debug_name': f'Parry yellow flash into {target_label}',
                    'states': (
                        f'[{_DODGE_YELLOW}, 0, {flash_age:g}]'
                        f' & [后台-1-{target_name}, 0, {freshness:g}]'
                        f' & {swap_in_expr[target_id]}{suffix}'
                    ),
                    'operations': parry_ops,
                }
            )

    handlers.append(
        {
            'debug_name': 'Dodge attack flash outside holds',
            'states': (
                f'([{_DODGE_YELLOW}, 0, {flash_age:g}] | [{_DODGE_RED}, 0, {flash_age:g}])'
                f'{suffix}'
            ),
            'operations': [
                {
                    'op_name': Battle.BTN_DODGE.value,
                    'post_delay': dodge_policy.post_delay,
                }
            ],
        }
    )
    return {
        'triggers': [_DODGE_YELLOW, _DODGE_RED],
        'priority': dodge_policy.priority,
        'interval': dodge_policy.interval,
        'handlers': handlers,
    }


def dump_preset_yaml(preset: Mapping[str, Any]) -> str:
    """Serialize a compiled native preset deterministically."""
    return yaml.safe_dump(dict(preset), allow_unicode=True, sort_keys=False)
