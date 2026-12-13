"""Check PlayCover touch dispatch before activation, independently of saving."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from zzz_od.application.battle_assistant.combo_editor.capabilities import ATTACKS
from zzz_od.application.battle_assistant.combo_editor.rules import (
    expand_preset,
    validate_preset,
)
from zzz_od.auto_battle.atomic_op.btn_quick_assist import AtomicBtnQuickAssist
from zzz_od.auto_battle.atomic_op.btn_switch_agent import AtomicBtnSwitchAgent
from zzz_od.auto_battle.atomic_op.conditional_step import parse_conditional_step
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle
from zzz_od.auto_battle.playcover_prompts import TARGETED_PROMPT_ACTIONS

if TYPE_CHECKING:
    from collections.abc import Iterator


_TOUCH_BUTTONS = {
    *ATTACKS,
    Battle.BTN_DODGE.value,
    Battle.BTN_ULTIMATE.value,
    Battle.BTN_SWITCH_NEXT.value,
}
_CHAIN = {
    Battle.BTN_CHAIN_LEFT.value,
    Battle.BTN_CHAIN_RIGHT.value,
    Battle.BTN_CHAIN_CANCEL.value,
}


def _route_issue(name: str) -> str | None:
    if name in _TOUCH_BUTTONS:
        return None
    if name == Battle.BTN_SWITCH_PREV.value:
        return 'Previous has no PlayCover touch button. Use Next if that is the intended direction.'
    if name in _CHAIN:
        return f'Chain action {name} has no PlayCover touch route. Remove it or use a supported keyboard setup.'
    # TeamInfo is populated from recognition. The order in team_list and even a
    # matched front predicate cannot fix the target position at dispatch time.
    if name == AtomicBtnSwitchAgent.OP_NAME:
        return 'A named switch may require Previous in slot 3 on PlayCover. Choose Next explicitly or use a supported keyboard setup.'
    if name == AtomicBtnQuickAssist.OP_NAME:
        return 'Quick Assist may have no target or require Previous in slot 3. Remove it or use a supported keyboard setup.'
    return f'No verified PlayCover touch route for {name}. Remove this action.'


def _leaf_issues(
    operations: list[dict[str, Any]], team: list[str], path: str
) -> Iterator[str]:
    held = None
    for index, action in enumerate(operations, 1):
        location = f'{path}.operations[{index}]'
        if action['op_name'] == 'conditional_step':
            action = parse_conditional_step(action, team).operation
            location += '.data[4]'
        name = action['op_name']
        if name in (AtomicWait.OP_NAME, '设置状态', '清除状态'):
            continue
        if held and name == f'{held}-松开':
            held = None
            continue
        if held:
            # Repeated Down on the same attack leaves one continuous touch.
            if name != f'{held}-按下':
                yield f'{location}: release {held} before {name}. PlayCover supports one touch at a time.'
            continue
        if name.endswith('-按下') and name[:-3] in ATTACKS:
            held = name[:-3]
            continue
        issue = None if name in TARGETED_PROMPT_ACTIONS and action.get('prompt_agent') in team else _route_issue(name)
        if issue:
            yield f'{location}: {issue}'


def _handler_issues(
    handlers: list[dict[str, Any]], team: list[str], path: str
) -> Iterator[str]:
    for index, handler in enumerate(handlers, 1):
        location = f'{path}[{index}]'
        if 'sub_handlers' in handler:
            yield from _handler_issues(
                handler['sub_handlers'], team, f'{location}.sub_handlers'
            )
        else:
            yield from _leaf_issues(handler['operations'], team, location)


def validate_touch_preset(data: dict[str, Any]) -> None:
    """Call only for touch activation. A supported route does not confirm game input."""
    expanded = expand_preset(data)
    validate_preset(expanded)
    issues = [
        issue
        for index, scene in enumerate(expanded['scenes'], 1)
        for issue in _handler_issues(
            scene['handlers'], expanded['team_list'][0], f'scenes[{index}].handlers'
        )
    ]
    if issues:
        raise ValueError('\n'.join(issues))
