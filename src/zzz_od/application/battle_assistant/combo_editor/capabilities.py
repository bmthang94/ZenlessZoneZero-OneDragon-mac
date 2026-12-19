"""Translate editor actions and restrict predicates to available team signals."""

from __future__ import annotations

from dataclasses import dataclass, replace
from threading import TIMEOUT_MAX
from typing import TYPE_CHECKING, Any

from zzz_od.application.battle_assistant.combo_editor.model import Step, _operation
from zzz_od.auto_battle.atomic_op.btn_quick_assist import AtomicBtnQuickAssist
from zzz_od.auto_battle.atomic_op.btn_switch_agent import AtomicBtnSwitchAgent
from zzz_od.auto_battle.atomic_op.conditional_step import (
    MAX_WAIT_SECONDS,
    parse_conditional_step,
)
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle
from zzz_od.auto_battle.playcover_prompts import TARGETED_PROMPT_ACTIONS
from zzz_od.game_data.agent import AgentEnum
from zzz_od.game_data.target_state import DETECTION_TASKS

if TYPE_CHECKING:
    from collections.abc import Sequence


CONDITIONS = {
    'quick_assist_prompt': Battle.STATUS_QUICK_ASSIST_READY.value,
    'special_ready': Battle.STATUS_SPECIAL_READY.value,
    'ultimate_ready': Battle.STATUS_ULTIMATE_READY.value,
}
AGENTS = {entry.value.agent_id: entry.value.agent_name for entry in AgentEnum}
# Keep these literals aligned with YoloStateEventEnum without importing its audio runtime.
_DODGE_FLASH_STATES = {'闪避识别-黄光', '闪避识别-红光'}
RELATIVE = {
    'switch_next': Battle.BTN_SWITCH_NEXT.value,
    'switch_prev': Battle.BTN_SWITCH_PREV.value,
}
ATTACKS = {
    Battle.BTN_SWITCH_NORMAL_ATTACK.value,
    Battle.BTN_SWITCH_SPECIAL_ATTACK.value,
}
BUTTONS = (
    ATTACKS
    | set(RELATIVE.values())
    | {
        Battle.BTN_CHAIN_LEFT.value,
        Battle.BTN_CHAIN_RIGHT.value,
        Battle.BTN_CHAIN_CANCEL.value,
        Battle.BTN_ULTIMATE.value,
        Battle.BTN_DODGE.value,
    }
)


@dataclass(frozen=True)
class ComboStep(Step):
    """Keep the fixed action duration distinct from a guard deadline."""

    repeat: int = 1
    timeout_seconds: float | None = None


def step_operation(step: Step, team: Sequence[str], path: str) -> dict[str, Any]:
    """A switch dispatch is an attempt. The engine can predict the front agent."""
    if not isinstance(step.action, str):
        raise ValueError(f'{path}.action: select an action.')
    timeout = step.timeout_seconds if isinstance(step, ComboStep) else None
    if step.on_false == 'wait':
        if step.condition is None:
            raise ValueError(f'{path}.condition: select a signal to wait for.')
        if type(timeout) not in (int, float) or not 0 < timeout <= MAX_WAIT_SECONDS:
            raise ValueError(
                f'{path}.on_false: set timeout_seconds above zero and at most {MAX_WAIT_SECONDS:g} seconds.'
            )
    elif step.on_false != 'skip':
        raise ValueError(f'{path}.on_false: choose Skip or Wait.')
    elif timeout is not None:
        raise ValueError(f'{path}.timeout_seconds: remove the timeout for Skip.')
    if step.condition is not None and (
        not isinstance(step.condition, str) or step.condition not in CONDITIONS
    ):
        raise ValueError(f'{path}.condition: choose one of {", ".join(CONDITIONS)}.')
    if step.action == 'quick_assist' and step.condition != 'quick_assist_prompt':
        raise ValueError(f'{path}.condition: choose the Quick Assist prompt.')
    repeat = step.repeat if isinstance(step, ComboStep) else 1
    if (
        type(repeat) is not int
        or repeat < 1
        or (repeat != 1 and step.action not in ('basic', 'special'))
    ):
        raise ValueError(
            f'{path}.repeat: use a positive integer for Basic or Special only.'
        )
    if step.action in RELATIVE or step.action.startswith('switch:'):
        if len(team) < 2 or step.seconds is not None:
            raise ValueError(f'{path}: switches require a teammate and no duration.')
        if step.action in RELATIVE:
            return {'op_name': RELATIVE[step.action], 'post_delay': 0.1}
        target = step.action.removeprefix('switch:')
        if target not in team or target not in AGENTS:
            raise ValueError(f'{path}.agent_name: select a switch target on the team.')
        return {
            'op_name': AtomicBtnSwitchAgent.OP_NAME,
            'agent_name': AGENTS[target],
            'post_delay': 0.1,
        }
    # Encode the inner native action for both the preview and the rule compiler.
    condition = step.condition if step.action == 'quick_assist' else None
    operation = _operation(replace(step, condition=condition, on_false='skip'), path)
    if repeat > 1:
        operation['repeat'] = repeat
    return operation


def detectable_states(team: Sequence[str], abnormal: bool = False, dodge: bool = False) -> set[str]:
    """Return native signal names for a team of agent IDs."""
    states = {
        *CONDITIONS.values(), Battle.STATUS_CHAIN_READY.value, Battle.STATUS_OBSERVED_HUD.value, '前台-能量',
        Battle.PLAYCOVER_MISSED_CHAIN_HUD.value, Battle.PLAYCOVER_MISSED_CHAIN_NEXT_ATTEMPT.value,
    }
    for entry in AgentEnum:
        agent = entry.value
        if agent.agent_id not in team:
            continue
        name = agent.agent_name
        states.update(
            f'{prefix}-{name}'
            for prefix in ('前台', '快速支援', '连携技-1', '连携技-2')
        )
        if len(team) > 1:
            states.add(f'后台-{name}')
            states.update(f'后台-{slot}-{name}' for slot in range(1, len(team)))
        states.update(
            f'{name}-{suffix}' for suffix in ('能量', '特殊技可用', '终结技可用')
        )
        states.update(state.state_name for state in agent.state_list or ())
    if dodge:
        states.update(_DODGE_FLASH_STATES)
    if abnormal:
        for task in DETECTION_TASKS:
            if task.enabled and task.task_id == 'abnormal_statuses':
                states.update(state.state_name for state in task.state_definitions)
    return states


def duration(value: object, path: str, *, allow_zero: bool = False) -> None:
    if (
        type(value) not in (int, float)
        or not 0 <= value <= TIMEOUT_MAX
        or (not allow_zero and value == 0)
    ):
        minimum = 'nonnegative' if allow_zero else 'positive'
        raise ValueError(f'{path}: enter a finite {minimum} duration in seconds.')


def check_fields(data: dict[str, Any], allowed: set[str], path: str) -> None:
    for key in data:
        if key not in allowed:
            raise ValueError(
                f'{path}.{key}: remove this unsupported field or keep the preset read-only.'
            )


def _flag_operation(operation: dict[str, Any], path: str) -> set[str]:
    fields = {'op_name', 'state', 'state_list'}
    if operation['op_name'] == '设置状态':
        fields.update(('seconds', 'seconds_add', 'value', 'add'))
    check_fields(operation, fields, path)
    if ('state' in operation) == ('state_list' in operation):
        raise ValueError(f'{path}: specify either state or state_list.')
    names = operation.get('state_list', [operation.get('state')])
    if (
        not isinstance(names, list)
        or not names
        or not all(
            isinstance(name, str) and name.startswith('自定义-') and name[4:].strip()
            for name in names
        )
    ):
        raise ValueError(f'{path}.state: choose a named custom flag.')
    for key in ('value', 'add'):
        if key in operation and type(operation[key]) is not int:
            raise ValueError(f'{path}.{key}: enter an integer.')
    for key in ('seconds', 'seconds_add'):
        if key in operation:
            value = operation[key]
            if (
                type(value) not in (float, int)
                or not -TIMEOUT_MAX <= value <= TIMEOUT_MAX
            ):
                raise ValueError(f'{path}.{key}: enter a finite offset.')
    # A nonzero offset only moves an existing timestamp, even when a value is set.
    if operation['op_name'] == '设置状态' and operation.get('seconds_add', 0) == 0:
        return set(names)
    return set()


def check_operations(
    operations: list[dict[str, Any]], team_names: list[str], path: str
) -> set[str]:
    """Check the actual parameter subset consumed by each native atomic operation."""
    writes: set[str] = set()
    held: dict[str, str] = {}
    for index, operation in enumerate(operations, 1):
        field = f'{path}.operations[{index}]'
        name = operation.get('op_name')
        if not isinstance(name, str):
            raise ValueError(f'{field}.op_name: choose an action.')
        if name == 'conditional_step':
            try:
                parse_conditional_step(operation, team_names)
            except ValueError as exc:
                raise ValueError(f'{field}: {exc}') from exc
        elif name in ('设置状态', '清除状态'):
            writes.update(_flag_operation(operation, field))
        elif name == AtomicWait.OP_NAME:
            check_fields(operation, {'op_name', 'seconds'}, field)
            duration(operation.get('seconds'), f'{field}.seconds')
        elif name.endswith(('-按下', '-松开')) and name[:-3] in ATTACKS:
            check_fields(operation, {'op_name'}, field)
            if name.endswith('-按下'):
                held.setdefault(name[:-3], field)
            elif name[:-3] in held:
                del held[name[:-3]]
            else:
                raise ValueError(
                    f'{field}.op_name: add a matching press before release.'
                )
        else:
            _check_button(operation, name, team_names, field)
    if held:
        button, start = next(iter(held.items()))
        raise ValueError(f'{start}.op_name: add a release for {button}.')
    return writes


def _check_button(op: dict[str, Any], name: str, team: list[str], path: str) -> None:
    fields = {'op_name', 'pre_delay', 'post_delay'}
    if name in (*RELATIVE.values(), AtomicBtnSwitchAgent.OP_NAME) and len(team) < 2:
        raise ValueError(f'{path}.op_name: add a teammate before switching.')
    if name == AtomicBtnSwitchAgent.OP_NAME:
        fields.add('agent_name')
        if op.get('agent_name') not in team:
            raise ValueError(f'{path}.agent_name: select an agent on this team.')
    elif name in TARGETED_PROMPT_ACTIONS and 'prompt_agent' in op:
        fields.add('prompt_agent')
        if len(team) < 2 or op['prompt_agent'] not in team:
            raise ValueError(f'{path}.prompt_agent: select a teammate for this prompt.')
    elif name == Battle.BTN_SWITCH_NEXT.value and 'after_chain_target' in op:
        fields = {'op_name', 'after_chain_target', 'post_delay'}
        if op['after_chain_target'] not in team:
            raise ValueError(f'{path}.after_chain_target: select the intended Next teammate.')
    elif name in BUTTONS:
        fields.add('repeat')
        if type(op.get('repeat', 1)) is not int or op.get('repeat', 1) < 1:
            raise ValueError(f'{path}.repeat: enter a positive integer.')
        if name in ATTACKS:
            fields.update(('way', 'press'))
            if op.get('way') == '按下':
                duration(op.get('press'), f'{path}.press')
            elif op.get('way', '点按') != '点按' or 'press' in op:
                raise ValueError(f'{path}.way: choose tap or a timed hold.')
    elif name != AtomicBtnQuickAssist.OP_NAME:
        raise ValueError(f'{path}.op_name: replace unsupported action {name!r}.')
    check_fields(op, fields, path)
    for key in ('pre_delay', 'post_delay'):
        if key in op:
            duration(op[key], f'{path}.{key}', allow_zero=True)
