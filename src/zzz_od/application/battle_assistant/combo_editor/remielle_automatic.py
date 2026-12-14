"""Publish an editable automatic rotation derived from the verified local Guide."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from zzz_od.application.battle_assistant.combo_editor.storage import (
    load_draft,
    save_new,
)
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle.auto_battle_dodge_context import YoloStateEventEnum
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle
from zzz_od.auto_battle.playcover_prompts import MISSED_CHAIN_HUD_MAX_AGE, PromptAction

if TYPE_CHECKING:
    from collections.abc import Iterable

GUIDE_NAME = 'Remielle M2 - Phoenix - Velina - Guide'
GUIDE_SHA256 = 'd91bd97211050c3b1ec742b25659d11b5fb1c650bd235bf89ff4131d15a6bd22'
PRESET_NAME = 'Remielle M2 - Phoenix - Velina - Automatic'
REMIELLE, PHOENIX, VELINA = '蕾米埃尔', '菲欧妮', '维琳娜'
_FAN_RETURN = '自定义-Fan input returned'
_HOLD_IN_PROGRESS = '自定义-Hold in progress'
_HAS_FANNED = '[自定义-First fan attempted, 0, 999999]'
_RECENT_FAN = f'[{_FAN_RETURN}, 0, 3]'
_LOW_WIND = '[维琳娜-风华, 0, 0.45]{0, 60}'
# The native parser evaluates & and | from left to right.
_READY_ENTRY = (
    '(([蕾米埃尔-虚曜, 0, 0.45]{3, 3} & [蕾米埃尔-浮晖, 0, 0.45]{1, 74}) | '
    '([蕾米埃尔-虚曜, 0, 0.45]{1, 3} & [蕾米埃尔-浮晖, 0, 0.45]{0, 0}))'
)


def _flag(name: str, *, clear: bool = False) -> dict[str, Any]:
    return {'op_name': '清除状态' if clear else '设置状态', 'state': name}


def _find(handlers: Iterable[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(handler for handler in handlers if handler['debug_name'] == name)


def _mark_timed_holds(handlers: Iterable[dict[str, Any]]) -> None:
    for handler in handlers:
        operations = handler.get('operations')
        if operations is None:
            continue
        index = 0
        while index < len(operations):
            press = operations[index].get('press')
            if isinstance(press, (int, float)) and press >= 1.0:
                operations.insert(index, _flag(_HOLD_IN_PROGRESS))
                operations.insert(index + 2, _flag(_HOLD_IN_PROGRESS, clear=True))
                index += 3
            else:
                index += 1


def _dodge_scene() -> dict[str, Any]:
    yellow = YoloStateEventEnum.DODGE_YELLOW.value
    red = YoloStateEventEnum.DODGE_RED.value
    # The bounded marker age lets a Chain-interrupted hold expire. The fan window
    # and pending swaps stay protected because a dodge can cancel their inputs.
    return {
        'triggers': [yellow, red],
        'priority': 50,
        'interval': 0.5,
        'handlers': [{
            'debug_name': 'Dodge attack flash outside holds',
            'states': (
                f'([{yellow}, 0, 0.3] | [{red}, 0, 0.3])'
                f' & ![{_HOLD_IN_PROGRESS}, 0, 3] & !{_RECENT_FAN}'
                ' & ![自定义-Phoenix requested, 0, 1.5] & ![自定义-Velina requested, 0, 1.5]'
                ' & ![自定义-Remielle requested, 0, 1.5]'
                f' & ![{Battle.STATUS_CHAIN_READY.value}, 0, 0.45]'
                f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
            ),
            'operations': [{'op_name': Battle.BTN_DODGE.value, 'post_delay': 0.2}],
        }],
    }


def _assist_scene() -> dict[str, Any]:
    common = f'[{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
    return {
        'triggers': [Battle.STATUS_QUICK_ASSIST_READY.value],
        'priority': 80,
        'interval': 0.2,
        'handlers': [
            {
                'debug_name': 'Return to Phoenix on the reverse assist',
                'states': (
                    f'{common} & [快速支援-{PHOENIX}, 0, 0.45] & [前台-{VELINA}, 0, 0.45]'
                    f' & [后台-2-{PHOENIX}, 0, 0.45] & {_RECENT_FAN} & {_LOW_WIND}'
                ),
                'operations': [{'op_name': PromptAction.ASSIST.value, 'prompt_agent': PHOENIX}],
            },
            {
                'debug_name': 'Accept a stocked Remielle entry assist',
                'states': (
                    f'{common} & [快速支援-{REMIELLE}, 0, 0.45] & [后台-{REMIELLE}, 0, 0.45]'
                    f' & [自定义-Phoenix revisited, 0, 999999] & {_READY_ENTRY} & !{_RECENT_FAN}'
                ),
                'operations': [{'op_name': PromptAction.ASSIST.value, 'prompt_agent': REMIELLE}],
            },
            {
                'debug_name': 'Accept Phoenix assist after Shift',
                'states': (
                    f'{common} & [快速支援-{PHOENIX}, 0, 0.45] & [前台-{REMIELLE}, 0, 0.45]'
                    ' & [自定义-Shift attempted, 0, 999999] & [自定义-Shift input returned, 0, 999999]'
                ),
                'operations': [
                    _flag('自定义-Phoenix requested'),
                    {'op_name': PromptAction.ASSIST.value, 'prompt_agent': PHOENIX},
                ],
            },
        ],
    }


def _chain_scene() -> dict[str, Any]:
    # Prefer Phoenix from Velina. On Phoenix, choose between a stocked
    # Remielle and Velina using the current meter, with the other as backup.
    ready_velina = '([维琳娜-特殊技可用, 0, 0.45] | [维琳娜-风华, 0, 0.45]{90, 135})'
    stock = '[蕾米埃尔-虚曜, 0, 0.45]{1, 3}'
    contexts = (
        (VELINA, PHOENIX, ''), (VELINA, REMIELLE, ''),
        (PHOENIX, REMIELLE, stock), (PHOENIX, VELINA, ''), (PHOENIX, REMIELLE, ''),
        (REMIELLE, VELINA, ready_velina), (REMIELLE, PHOENIX, ''), (REMIELLE, VELINA, ''),
    )
    return {
        'triggers': [Battle.STATUS_CHAIN_READY.value],
        'priority': 100,
        'interval': 0.2,
        'handlers': [
            {
                'debug_name': f'Chain from {front} to {target} on {side}',
                'states': (
                    f'[前台-{front}, 0, 4] & [{action.observation_prefix}-{target}, 0, 0.45]'
                    + (f' & {condition}' if condition else '')
                ),
                'operations': [{'op_name': action.value, 'prompt_agent': target}],
            }
            for front, target, condition in contexts
            for side, action in (('left', PromptAction.CHAIN_LEFT), ('right', PromptAction.CHAIN_RIGHT))
        ],
    }


def derive_automatic_rotation(guide: dict[str, Any]) -> dict[str, Any]:
    """Copy the Guide, retain its opener, and add observation-based handoffs."""
    result = deepcopy(dict(guide))
    result['introduction'] = (
        'Remielle M2, Phoenix and Velina. Use the observed reverse Assist after the fan, '
        'choose Chain targets by side and available resources, then repeat on fresh HUD evidence.'
    )
    handlers = result['scenes'][0]['handlers']
    remielle = _find(handlers, 'Remielle')['sub_handlers']
    phoenix = _find(handlers, 'Phoenix')['sub_handlers']
    velina = _find(handlers, 'Velina')['sub_handlers']
    shift_retry = '自定义-Interrupted Shift retried'
    shift = _find(remielle, 'Shift after refill')
    remielle.insert(remielle.index(shift) + 1, {
        'debug_name': 'Retry one interrupted Shift after Chain',
        'states': (
            '[自定义-Shift attempted, 2, 999999] & ![自定义-Shift input returned, 0, 999999]'
            f' & ![{shift_retry}, 0, 999999] & ![自定义-Phoenix requested, 0, 999999]'
            ' & [蕾米埃尔-虚曜, 0, 0.45]{0, 0} & [蕾米埃尔-浮晖, 0, 0.45]{90, 100}'
            ' & ![按键可用-快速支援, 0, 0.45]'
        ),
        'operations': [_flag(shift_retry), *deepcopy(shift['operations'])],
    })
    spend = _find(remielle, 'Spend observed Voidflare')
    remielle.insert(remielle.index(spend) + 1, {
        'debug_name': 'Retry a spend that left Voidflare',
        'states': (
            '[自定义-Spend attempted, 4, 999999] & ![自定义-Shift attempted, 0, 999999]'
            ' & [蕾米埃尔-虚曜, 0, 0.45]{1, 3}'
        ),
        'operations': [
            _flag('自定义-Spend attempted', clear=True),
            {'op_name': '等待秒数', 'seconds': 0.1},
        ],
    })
    phoenix_retry = '自定义-Phoenix handoff retried'
    request_phoenix = remielle.index(_find(remielle, 'Request Phoenix'))
    remielle.insert(request_phoenix + 1, {
        'debug_name': 'Recover one Phoenix handoff after missed Chain',
        'states': (
            f'[{Battle.PLAYCOVER_MISSED_CHAIN_HUD.value}, 0, {MISSED_CHAIN_HUD_MAX_AGE}]'
            f' & ![{Battle.PLAYCOVER_MISSED_CHAIN_NEXT_ATTEMPT.value}, 0, 3.5]'
            ' & [自定义-Shift attempted, 2, 7] & [自定义-Shift input returned, 0, 3.5]'
            ' & !([自定义-Shift attempted, 2, 4] & [自定义-Shift input returned, 0, 1.6])'
            ' & ![自定义-Phoenix requested, 0, 999999] & ![自定义-Manual handoff needed, 0, 999999]'
            ' & [蕾米埃尔-虚曜, 0, 0.45]{0, 0} & [蕾米埃尔-浮晖, 0, 0.45]{90, 100}'
            ' & ![按键可用-快速支援, 0, 0.45]'
        ),
        'operations': [
            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8, 'after_chain_target': PHOENIX},
        ],
    })
    remielle.insert(request_phoenix + 2, {
        'debug_name': 'Retry one missed Phoenix handoff from fresh Remielle',
        'states': (
            f'[自定义-Phoenix requested, 3, 7] & ![{phoenix_retry}, 0, 999999]'
            ' & [自定义-Shift input returned, 0, 8] & [蕾米埃尔-虚曜, 0, 0.45]{0, 0}'
            ' & [蕾米埃尔-浮晖, 0, 0.45]{90, 100} & ![按键可用-快速支援, 0, 0.45]'
        ),
        'operations': [
            _flag(phoenix_retry),
            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
        ],
    })
    _find(phoenix, 'Observe Phoenix')['operations'][1:1] = [
        _flag(phoenix_retry, clear=True), _flag(shift_retry, clear=True),
    ]
    first_special = _find(phoenix, 'Try one ready Special')
    special_button = next(
        operation for operation in first_special['operations']
        if operation['op_name'] == Battle.BTN_SWITCH_SPECIAL_ATTACK.value
    )
    phoenix.insert(phoenix.index(first_special) + 1, {
        'debug_name': 'Try a second ready Special',
        'states': (
            '[自定义-Phoenix EX attempted, 1, 999999]'
            ' & ![自定义-Phoenix second EX attempted, 0, 999999]'
            ' & [菲欧妮-特殊技可用, 0, 0.45] & ![菲欧妮-升变, 0, 0.45]{1, 99}'
        ),
        'operations': [
            _flag('自定义-Phoenix second EX attempted'),
            _flag('自定义-Ascension attempted', clear=True),
            deepcopy(special_button),
        ],
    })
    # Keep the fan's original duration and require its release before accepting a reverse Assist.
    fan_recovery = '自定义-Fan recovery attempted'
    recovery_unattempted = f'![{fan_recovery}, 0, 999999]'
    velina_rebuilding = '自定义-Velina rebuilding after missed Assist'
    remielle_requested = '自定义-Remielle requested'
    fan = _find(velina, 'Eye of the Storm')['operations']
    fan[:0] = [_flag(name, clear=True) for name in (fan_recovery, velina_rebuilding, _FAN_RETURN)]
    hold = next(operation for operation in fan if operation['op_name'] == Battle.BTN_SWITCH_NORMAL_ATTACK.value)
    settle = hold.pop('post_delay')
    fan.append(_flag(_FAN_RETURN))
    fan.append({'op_name': '等待秒数', 'seconds': settle})
    for group, name in ((velina, 'Observe Velina'), (remielle, 'Settle after entry')):
        _find(group, name)['operations'][:0] = [
            _flag(flag, clear=True) for flag in (_FAN_RETURN, fan_recovery, velina_rebuilding)
        ]
    observe_velina_ops = _find(velina, 'Observe Velina')['operations']
    phoenix_ex_clear = next(
        operation for operation in observe_velina_ops
        if operation['op_name'] == '清除状态' and operation['state'] == '自定义-Phoenix EX attempted'
    )
    observe_velina_ops.insert(
        observe_velina_ops.index(phoenix_ex_clear) + 1,
        _flag('自定义-Phoenix second EX attempted', clear=True),
    )
    phoenix_second_ex_clear = next(
        operation for operation in observe_velina_ops
        if operation['op_name'] == '清除状态' and operation['state'] == '自定义-Phoenix second EX attempted'
    )
    clear_index = observe_velina_ops.index(phoenix_second_ex_clear) + 1
    observe_velina_ops[clear_index:clear_index] = [
        _flag('自定义-First EX attempted', clear=True),
        _flag('自定义-Second EX attempted', clear=True),
    ]
    build_first_index = velina.index(_find(velina, 'Build first Windbloom stage'))
    velina[build_first_index:build_first_index] = [{
        'debug_name': 'Retry a first Windbloom stage that did not register',
        'states': (
            '[自定义-First EX attempted, 4, 999999] & [维琳娜-风华, 0, 0.45]{0, 44}'
            ' & [维琳娜-特殊技可用, 0, 0.45]'
        ),
        'operations': [_flag('自定义-First EX attempted', clear=True)],
    }, {
        'debug_name': 'Retry a second Windbloom stage that did not register',
        'states': (
            '[自定义-Second EX attempted, 4, 999999] & [维琳娜-风华, 0, 0.45]{45, 89}'
            ' & [维琳娜-特殊技可用, 0, 0.45]'
        ),
        'operations': [_flag('自定义-Second EX attempted', clear=True)],
    }]

    # A Chain may interrupt the action before it writes Fan input returned.
    # Phoenix plus two fresh low readings still establishes that the gauge fell.
    return_guard = f'[自定义-Fan attempted, 0, 999999] & {_LOW_WIND}'
    reserve_drop = '[自定义-Reserve Windbloom drop'
    _find(phoenix, 'Check Reserve Windbloom drop')['states'] = f'!{reserve_drop}, 0, 1.6] & {return_guard}'
    returned = _find(phoenix, 'Observe manual return after fan')
    returned['debug_name'] = 'Confirm Phoenix return after fan'
    returned['states'] = f'{reserve_drop}, 0.5, 1.6] & {return_guard}'
    returned['operations'][:0] = [
        _flag(flag, clear=True) for flag in (_FAN_RETURN, fan_recovery, velina_rebuilding)
    ]
    _find(phoenix, 'Discard Reserve Windbloom drop')['states'] = (
        f'{reserve_drop}, 0, 1.6] & !({return_guard})'
    )
    phoenix.insert(4, {
        'debug_name': 'Return to Velina after an interrupted fan without gauge spend',
        'states': (
            f'[自定义-Fan attempted, 3, 999999] & ![{_FAN_RETURN}, 0, 999999]'
            ' & [维琳娜-风华, 0, 0.45]{90, 135} & ![自定义-Velina requested, 0, 3]'
            ' & ![按键可用-快速支援, 0, 0.45]'
        ),
        'operations': [
            _flag('自定义-Fan attempted', clear=True),
            _flag('自定义-First fan attempted', clear=True),
            _flag('自定义-Velina requested'),
            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
        ],
    })

    for name in ('Request Remielle on observed stock', 'Request Remielle after depletion',
                 'Check Low Windbloom', 'Rearm after Windbloom falls'):
        _find(velina, name)['states'] += f' & !{_RECENT_FAN}'
    # The usual entry rules must wait once recovery owns this fan's Next attempt.
    for name in ('Request Remielle on observed stock', 'Check Entry depletion', 'Request Remielle after depletion'):
        _find(velina, name)['states'] += f' & {recovery_unattempted}'

    # If no reverse Assist arrives, take the legal Next route only when a fresh
    # reserve observation shows Remielle qualifies for the entry. Her own HUD
    # must confirm before the normal Remielle branch can issue a later Next.
    recovery_ready = (
        f'{_HAS_FANNED} & [{_FAN_RETURN}, 3, 999999] & {_LOW_WIND} & {_READY_ENTRY}'
        f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
    )
    velina[1:1] = [{
        'debug_name': 'Recover via eligible Remielle after the fan',
        'states': f'{recovery_ready} & {recovery_unattempted}',
        'operations': [
            _flag(fan_recovery), _flag(remielle_requested),
            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
        ],
    }, {
        # The Velina parent requires the full lineup from a frame after the first Next.
        'debug_name': 'Retry one missed Remielle recovery after the fan',
        'states': (
            f'{recovery_ready} & [{fan_recovery}, 3, 7] & [{remielle_requested}, 3, 7]'
        ),
        'operations': [
            _flag(_FAN_RETURN, clear=True), _flag(remielle_requested),
            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
        ],
    }]

    # With no legal Remielle entry, build the next fan on the observed Velina.
    # Only a new, recognized Assist can request Phoenix again.
    no_assist = f'![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
    rebuild = f'[{velina_rebuilding}, 0, 999999]'
    fan_attempted = '[自定义-Fan attempted, 0, 999999]'
    velina.insert(3, {
        'debug_name': 'Rearm Velina after a missed reverse assist',
        'states': (
            f'{fan_attempted} & [{_FAN_RETURN}, 3, 999999] & {_LOW_WIND} & !{rebuild}'
            f' & !{_READY_ENTRY} & [蕾米埃尔-虚曜, 0, 0.45] & [蕾米埃尔-浮晖, 0, 0.45] & {no_assist}'
        ),
        'operations': [
            _flag(velina_rebuilding), _flag('自定义-Fan attempted', clear=True),
            _flag('自定义-First EX attempted', clear=True), _flag('自定义-Second EX attempted', clear=True),
        ],
    })
    usual_cycle = f'(!{_HAS_FANNED} | [自定义-Phoenix revisited, 0, 999999])'
    for name in ('Eye of the Storm', 'Build first Windbloom stage', 'Build second Windbloom stage'):
        handler = _find(velina, name)
        handler['states'] = handler['states'].replace(usual_cycle, f'{usual_cycle[:-1]} | {rebuild})')
    velina.append({
        'debug_name': 'Build Velina energy after a missed reverse assist',
        'states': f'{rebuild} & !{fan_attempted} & [维琳娜-风华, 0, 0.45]{{0, 89}} & {no_assist}',
        'operations': [{'op_name': Battle.BTN_SWITCH_NORMAL_ATTACK.value, 'post_delay': 0.5}],
    })
    velina.insert(velina.index(_find(velina, 'Observe Velina')) + 1, {
        'debug_name': 'Velina Ultimate when ready',
        'states': (
            f'[{VELINA}-终结技可用, 0, 0.45] & ![自定义-Velina Ultimate attempted, 0, 8]'
            f' & !{_RECENT_FAN} & {no_assist}'
        ),
        'operations': [
            _flag('自定义-Velina Ultimate attempted'),
            {'op_name': Battle.BTN_ULTIMATE.value, 'post_delay': 1.5},
        ],
    })

    remielle.append({
        'debug_name': 'Request Phoenix again after a stalled Shift',
        'states': (
            '[自定义-Shift attempted, 8, 999999] & [自定义-Shift input returned, 0, 999999]'
            ' & ![自定义-Phoenix requested, 0, 4] & ![自定义-Manual handoff needed, 0, 999999]'
            f' & ![{Battle.STATUS_QUICK_ASSIST_READY.value}, 0, 0.45]'
        ),
        'operations': [
            _flag('自定义-Phoenix requested'),
            {'op_name': Battle.BTN_SWITCH_NEXT.value, 'post_delay': 0.8},
        ],
    })
    remielle.append({
        'debug_name': 'Basic attack while nothing else applies',
        'states': '![自定义-Shift attempted, 0, 999999] & ![自定义-Phoenix requested, 0, 999999]',
        'operations': [{'op_name': Battle.BTN_SWITCH_NORMAL_ATTACK.value, 'post_delay': 0.5}],
    })

    # Return from a failed switch to the observed actor after a bounded wait.
    # The ordinary predicates still decide whether the route is legal again.
    next_retries = (
        (remielle, 'Request Phoenix', 'Phoenix requested'),
        (phoenix, 'Request Velina', 'Velina requested'),
        (velina, 'Request Remielle', 'Remielle requested'),
    )
    for group, prefix, flag in next_retries:
        prior = f'[自定义-{flag}, 0, 999999]'
        retry_after = f'[自定义-{flag}, 0, 3]'
        for handler in group:
            if handler['debug_name'].startswith(prefix):
                handler['states'] = handler['states'].replace(f'!{prior}', f'!{retry_after}')
    # A recognized wrong front or failed input expires the Remielle-request
    # suppression, so the current actor can resume without a predicted swap.
    for name in ('Phoenix', 'Velina'):
        parent = _find(handlers, name)
        parent['states'] = parent['states'].replace(
            '![自定义-Remielle requested, 0, 999999]', '![自定义-Remielle requested, 0, 3]',
        )
    for group in (remielle, phoenix, velina):
        _mark_timed_holds(group)
    result['scenes'].extend((_chain_scene(), _assist_scene(), _dodge_scene()))
    return result


def publish() -> str:
    guide = load_draft(GUIDE_NAME, use_merged_file=False, choice='source')
    if hashlib.sha256(guide.original).hexdigest() != GUIDE_SHA256:
        raise ValueError('The source Guide changed. Use the verified Guide to derive this preset.')
    result = derive_automatic_rotation(guide)
    validate_touch_preset(result)
    return save_new(PRESET_NAME, result)


if __name__ == '__main__':
    print(publish())
