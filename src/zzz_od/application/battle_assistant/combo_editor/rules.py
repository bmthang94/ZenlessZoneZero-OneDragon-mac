"""Compile team rules and validate native Auto Battle documents without running them."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
from one_dragon.base.conditional_operation.state_cal_tree import (
    construct_state_cal_tree,
)
from one_dragon.base.conditional_operation.state_recorder import StateRecorder
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.capabilities import (
    AGENTS,
    CONDITIONS,
    ComboStep,
    check_fields,
    check_operations,
    detectable_states,
    duration,
    step_operation,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from zzz_od.application.battle_assistant.combo_editor.model import Rule, Step


def _branch(name: str, steps: Sequence[Step], team: Sequence[str]) -> dict[str, Any]:
    if not isinstance(name, str) or not name.strip() or not steps:
        raise ValueError(f'Combo {name!r}: enter a name and add a step.')
    # Keep existing first-step skip branches intact, including their shared suffix.
    first = steps[0]
    leading_guard = (
        first.condition if first.on_false == 'skip' and len(steps) > 1 else None
    )
    actions = []
    for index, step in enumerate(steps, 1):
        path = f'Combo {name!r}, step {index}'
        action = step_operation(step, team, path)
        if step.condition is not None and (index > 1 or leading_guard is None):
            if 'repeat' in action:
                raise ValueError(
                    f'{path}.repeat: choose one execution for this guarded action.'
                )
            timeout = step.timeout_seconds if isinstance(step, ComboStep) else None
            action = {
                'op_name': 'conditional_step',
                'data': [
                    CONDITIONS[step.condition],
                    step.on_false,
                    '0' if timeout is None else str(timeout),
                    json.dumps(action, ensure_ascii=False, allow_nan=False),
                ],
            }
        actions.append(action)
    if leading_guard is None:
        return {'operations': actions}
    return {
        'sub_handlers': [
            {'states': f'[{CONDITIONS[leading_guard]}]', 'operations': actions},
            {'states': '', 'operations': actions[1:]},
        ]
    }


def compile_rules(
    team: Sequence[str], combos: Mapping[str, Sequence[Step]], rules: Sequence[Rule]
) -> dict[str, Any]:
    """Compile shared steps by name. All diagnostics use one-based positions."""
    if not 1 <= len(team) <= 3:
        raise ValueError('Team: select one to three agents.')
    for slot, agent_id in enumerate(team, 1):
        if (
            not isinstance(agent_id, str)
            or agent_id not in AGENTS
            or agent_id in team[: slot - 1]
        ):
            raise ValueError(f'Team slot {slot}: select a distinct registered agent.')
    branches = {name: _branch(name, steps, team) for name, steps in combos.items()}
    if not rules:
        raise ValueError('Rules: add a rule for a front agent.')
    handlers = []
    seen = set()
    for index, rule in enumerate(rules, 1):
        if rule.front not in team or rule.front in seen:
            raise ValueError(f'Rule {index}.front: select an unused agent on the team.')
        if not isinstance(rule.combo, str) or rule.combo not in branches:
            raise ValueError(f'Rule {index}.combo: select an existing combo.')
        seen.add(rule.front)
        handlers.append(
            {
                'states': f'[前台-{AGENTS[rule.front]}]',
                'debug_name': rule.combo,
                **branches[rule.combo],
            }
        )
    preset = {
        'team_list': [[AGENTS[member] for member in team]],
        'auto_lock_interval': 0,
        'auto_turn_interval': 0,
        'fallback_attack_enabled': False,
        'scenes': [{'handlers': handlers}],
    }
    validate_preset(preset)
    return preset


def _rows(value: object, path: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValueError(f'{path}: add at least one item.')
    for index, row in enumerate(value, 1):
        if not isinstance(row, dict):
            raise ValueError(f'{path}[{index}]: supply a mapping.')
    return value


def _template(name: str, directory: str, path: str) -> dict[str, Any]:
    if (
        not isinstance(name, str)
        or '\\' in name
        or any(part in ('', '.', '..') for part in name.split('/'))
    ):
        raise ValueError(f'{path}: select a template inside {directory}.')
    root = Path(os_utils.get_work_dir()) / 'config' / directory
    if not root.is_dir() or root.is_symlink() or root.parent.is_symlink():
        raise ValueError(f'{path}: restore the {directory} template directory.')
    try:
        # Match native template precedence without allowing a link outside the library.
        source = Path(
            ConditionalOperatorLoader.get_yaml_file_path([directory], name, False)
        )
        if (
            source.is_symlink()
            or not source.is_file()
            or not source.resolve().is_relative_to(root.resolve())
        ):
            raise ValueError(f'{path}: select a template inside {directory}.')
        return ConditionalOperatorLoader.load_yaml_config([directory], name)
    except (OSError, yaml.YAMLError, ValueError, RuntimeError) as exc:
        raise ValueError(
            f'{path}: select a readable local template instead of {name!r}.'
        ) from exc


def _expand(
    rows: object, path: str, *, actions: bool = False, stack: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    key = 'operation_template' if actions else 'state_template'
    directory = 'auto_battle_operation' if actions else 'auto_battle_state_handler'
    field = 'operations' if actions else 'handlers'
    result = []
    for index, row in enumerate(_rows(rows, path), 1):
        location = f'{path}[{index}]'
        if key in row:
            check_fields(row, {key}, location)
            name = row[key]
            if name in stack:
                raise ValueError(
                    f'{location}.{key}: remove recursive template {name!r}.'
                )
            template = _template(name, directory, f'{location}.{key}')
            result.extend(
                _expand(
                    template.get(field),
                    f'{location}/{name}.{field}',
                    actions=actions,
                    stack=(*stack, name),
                )
            )
            continue
        if not actions:
            if ('sub_handlers' in row) == ('operations' in row):
                raise ValueError(
                    f'{location}: choose either sub_handlers or operations.'
                )
            if 'sub_handlers' in row:
                row['sub_handlers'] = _expand(
                    row['sub_handlers'], f'{location}.sub_handlers', stack=stack
                )
            else:
                row['operations'] = _expand(
                    row['operations'], f'{location}.operations', actions=True
                )
        result.append(row)
    return result


def expand_preset(data: dict[str, Any]) -> dict[str, Any]:
    """Return a detached, expanded document. Keep the source references for editing."""
    if not isinstance(data, dict):
        raise ValueError('Preset: supply a native mapping.')
    try:
        expanded = deepcopy(data)
        for index, scene in enumerate(_rows(expanded.get('scenes'), 'scenes'), 1):
            scene['handlers'] = _expand(
                scene.get('handlers'), f'scenes[{index}].handlers'
            )
        return expanded
    except RecursionError as exc:
        raise ValueError(
            'Preset: remove recursive or excessively deep references.'
        ) from exc


def _predicate(expression: str, path: str, signals: set[str]) -> None:
    if not isinstance(expression, str):
        raise ValueError(f'{path}: select a state expression.')
    if not expression:
        return
    # The native parser silently ignores extra bounds and trailing operators.
    if expression.count('(') != expression.count(')') or expression.rstrip().endswith(
        ('!', '&', '|')
    ):
        raise ValueError(f'{path}: complete the condition and balance parentheses.')
    for state, values in re.findall(r'\[([^\]]*)\](?:\{([^}]*)\})?', expression):
        fields = [field.strip() for field in state.split(',')]
        if fields[0] not in signals:
            raise ValueError(
                f'{path}: replace {fields[0]!r} with a detectable team state or a flag set by this preset.'
            )
        try:
            if len(fields) != 1:
                low, high = map(float, fields[1:])
                if not isfinite(low) or not isfinite(high) or low > high:
                    raise ValueError
            if values:
                bounds = list(map(int, values.split(',')))
                if len(bounds) > 2 or bounds[0] > bounds[-1]:
                    raise ValueError
        except ValueError as exc:
            raise ValueError(
                f'{path}: enter ordered age and value bounds for {fields[0]}.'
            ) from exc
    try:
        construct_state_cal_tree(expression, StateRecorder)
    except (ValueError, IndexError) as exc:
        raise ValueError(f'{path}: correct the native condition syntax.') from exc


def _handlers(
    rows: list[dict[str, Any]],
    path: str,
    names: list[str],
    signals: set[str],
    predicates: dict[str, str],
) -> None:
    for index, row in enumerate(rows, 1):
        location = f'{path}[{index}]'
        check_fields(
            row,
            {'states', 'debug_name', 'interrupt_states', 'operations', 'sub_handlers'},
            location,
        )
        if not isinstance(row.get('debug_name', ''), str):
            raise ValueError(f'{location}.debug_name: enter a label.')
        for key in ('states', 'interrupt_states'):
            if key in row:
                predicates[f'{location}.{key}'] = row[key]
        if 'operations' in row:
            signals.update(check_operations(row['operations'], names, location))
        else:
            _handlers(
                row['sub_handlers'],
                f'{location}.sub_handlers',
                names,
                signals,
                predicates,
            )


def _team(data: dict[str, Any]) -> list[str]:
    teams = data.get('team_list')
    if (
        not isinstance(teams, list)
        or len(teams) != 1
        or not isinstance(teams[0], list)
        or not 1 <= len(teams[0]) <= 3
    ):
        raise ValueError('team_list: select one team of one to three agents.')
    names = teams[0]
    for index, name in enumerate(names, 1):
        if name not in AGENTS.values() or name in names[: index - 1]:
            raise ValueError(
                f'team_list[1][{index}]: select a distinct registered agent.'
            )
    return names


def validate_preset(data: dict[str, Any]) -> None:
    """Reject unsupported native fields before storage performs an isolated real load."""
    # Storage also calls this validator in its isolated publication process.
    from zzz_od.application.battle_assistant.combo_editor.storage import _check_document

    if not isinstance(data, dict):
        raise ValueError('Preset: supply a native mapping.')
    _check_document(data)
    preset = expand_preset(data)
    names = _team(preset)
    for key in ('auto_lock_interval', 'auto_turn_interval', 'target_lock_interval'):
        if key in preset and preset[key] != -1:
            duration(preset[key], key, allow_zero=True)
    for key in (
        'check_agent_interval',
        'check_dodge_interval',
        'check_quick_interval',
        'check_chain_interval',
        'check_end_interval',
        'abnormal_status_interval',
    ):
        if key in preset:
            duration(preset[key], key, allow_zero=True)
    if type(preset.get('fallback_attack_enabled', True)) is not bool:
        raise ValueError('fallback_attack_enabled: choose true or false.')
    signals = detectable_states(
        [key for key, name in AGENTS.items() if name in names],
        abnormal=preset.get('abnormal_status_interval', 0) > 0,
        dodge=preset.get('check_dodge_interval', 0) > 0,
    )
    predicates = {}
    trigger_paths: dict[str | None, str] = {}
    for index, scene in enumerate(preset['scenes'], 1):
        path = f'scenes[{index}]'
        check_fields(scene, {'priority', 'interval', 'triggers', 'handlers'}, path)
        duration(scene.get('interval', 0.5), f'{path}.interval', allow_zero=True)
        if type(scene.get('priority', 0)) is not int:
            raise ValueError(f'{path}.priority: enter an integer.')
        triggers = scene.get('triggers', [])
        if not isinstance(triggers, list) or not all(
            isinstance(value, str) and value for value in triggers
        ):
            raise ValueError(f'{path}.triggers: choose a list of states.')
        for offset, trigger in enumerate(triggers or [None], 1):
            field = f'{path}.triggers[{offset}]' if trigger else f'{path}.triggers'
            if trigger in trigger_paths:
                raise ValueError(
                    f'{field}: remove the duplicate trigger or normal scene from {trigger_paths[trigger]}.'
                )
            trigger_paths[trigger] = field
        _handlers(scene['handlers'], f'{path}.handlers', names, signals, predicates)
    for field, expression in predicates.items():
        _predicate(expression, field, signals)
    for trigger, field in trigger_paths.items():
        if trigger is not None and trigger not in signals:
            raise ValueError(
                f'{field}: replace {trigger!r} with a detectable team signal.'
            )
