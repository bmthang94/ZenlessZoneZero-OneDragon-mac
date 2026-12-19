"""Compile editable team combos into native Auto Battle handler trees without I/O."""

from __future__ import annotations

from dataclasses import dataclass
from threading import TIMEOUT_MAX
from typing import TYPE_CHECKING, Any

from zzz_od.auto_battle.atomic_op.btn_quick_assist import AtomicBtnQuickAssist
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum
from zzz_od.game_data.agent import AgentEnum

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


@dataclass(frozen=True)
class Step:
    """Basic and Special tap by default. A duration turns a tap into a hold."""

    action: str
    seconds: float | None = None
    condition: str | None = None
    on_false: str = 'skip'


@dataclass(frozen=True)
class Rule:
    """Select a named combo by the front agent's stable agent_id."""

    front: str
    combo: str


_ATTACKS = {
    'basic': BattleStateEnum.BTN_SWITCH_NORMAL_ATTACK.value,
    'special': BattleStateEnum.BTN_SWITCH_SPECIAL_ATTACK.value,
}


def _operation(step: Step, path: str) -> dict[str, Any]:
    if step.on_false != 'skip':
        raise ValueError(f'{path}: choose Skip. Conditional waiting is unavailable.')
    if step.condition not in (None, 'quick_assist_prompt'):
        raise ValueError(
            f'{path}: select the Quick Assist prompt or remove the condition.'
        )
    seconds = step.seconds
    if seconds is not None and (
        type(seconds) not in (int, float) or not 0 < seconds <= TIMEOUT_MAX
    ):
        raise ValueError(
            f'{path}: enter a positive duration up to {TIMEOUT_MAX} seconds.'
        )
    if step.action == 'wait':
        if seconds is None:
            raise ValueError(f'{path}: enter a wait duration in seconds.')
        return {'op_name': AtomicWait.OP_NAME, 'seconds': seconds}
    if step.action == 'quick_assist':
        if seconds is not None or step.condition is None:
            raise ValueError(
                f'{path}: use Quick Assist with its prompt and no duration.'
            )
        return {'op_name': AtomicBtnQuickAssist.OP_NAME, 'post_delay': 0.1}
    if step.action not in _ATTACKS:
        raise ValueError(f'{path}: choose Basic, Special, Quick Assist or Wait.')
    op = {'op_name': _ATTACKS[step.action], 'post_delay': 0.1}
    if seconds is not None:
        op.update(way='按下', press=seconds)
    return op


def _combo(name: str, steps: Sequence[Step]) -> dict[str, Any]:
    if not name.strip() or not steps:
        raise ValueError(f'Combo {name!r}: enter a name and add at least one step.')
    operations = []
    for index, step in enumerate(steps, 1):
        path = f'Combo {name!r}, step {index}'
        if index > 1 and step.condition is not None:
            raise ValueError(f'{path}: move the condition to the first step.')
        operations.append(_operation(step, path))

    if steps[0].condition is None:
        return {'operations': operations}

    # Handlers evaluate once at selection. Only a leading guard is equivalent
    # to a step-time check. The fallback skips exactly the guarded operation.
    if len(operations) == 1:
        raise ValueError(f'Combo {name!r}, step 1: add a following step for Skip.')
    return {
        'sub_handlers': [
            {
                'states': f'[{BattleStateEnum.STATUS_QUICK_ASSIST_READY.value}]',
                'operations': operations,
            },
            {'states': '', 'operations': operations[1:]},
        ]
    }


def compile_preset(
    team: Sequence[str],
    combos: Mapping[str, Sequence[Step]],
    rules: Sequence[Rule],
) -> dict[str, Any]:
    """Build a fresh YAML mapping or raise ValueError at the first invalid field."""
    if not 1 <= len(team) <= 3:
        raise ValueError('Team: select one to three agents.')
    agents = {entry.value.agent_id: entry.value.agent_name for entry in AgentEnum}
    names = []
    for slot, agent_id in enumerate(team, 1):
        if agent_id not in agents or agents[agent_id] in names:
            raise ValueError(f'Team slot {slot}: select a distinct registered agent.')
        names.append(agents[agent_id])

    if not rules:
        raise ValueError('Rules: add a front agent and select a combo.')
    branches = {name: _combo(name, steps) for name, steps in combos.items()}
    handlers = []
    seen = set()
    for index, rule in enumerate(rules, 1):
        if rule.front not in team or rule.front in seen:
            raise ValueError(
                f'Rule {index}: select an unused front agent on this team.'
            )
        if rule.combo not in branches:
            raise ValueError(f'Rule {index}: select an existing combo.')
        seen.add(rule.front)
        handlers.append(
            {
                'states': f'[前台-{agents[rule.front]}]',
                'debug_name': rule.combo,
                **branches[rule.combo],
            }
        )
    return {
        'team_list': [names],
        'auto_lock_interval': 0,
        'auto_turn_interval': 0,
        'fallback_attack_enabled': False,
        'scenes': [{'handlers': handlers}],
    }
