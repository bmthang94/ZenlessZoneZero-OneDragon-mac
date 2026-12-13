"""Labels and native tree navigation shared by the editor and simulator."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any

from one_dragon.base.conditional_operation.state_cal_tree import (
    StateCalNode,
    StateCalNodeType,
    StateCalOpType,
    construct_state_cal_tree,
)
from one_dragon.base.conditional_operation.state_recorder import StateRecorder
from one_dragon.utils.i18_utils import gt
from zzz_od.auto_battle.atomic_op.conditional_step import parse_conditional_step
from zzz_od.game_data.agent import AgentEnum

Preset = dict[str, Any]
Path = tuple[int, ...]

AGENTS = {entry.value.agent_id: entry.value for entry in AgentEnum}
_AGENT_NAMES = frozenset(agent.agent_name for agent in AGENTS.values())
_FLAG_PREFIX = '自定义-'
ASSIST = '按键可用-快速支援'
CHAIN = '按键可用-连携技'
SIGNALS = {
    ASSIST: 'Quick Assist prompt',
    '按键可用-特殊攻击': 'Special ready',
    CHAIN: 'Chain Attack prompt',
    '按键可用-终结技': 'Ultimate ready',
    '前台-能量': 'Front energy',
    '蕾米埃尔-虚曜': 'Remielle Voidflare',
    '蕾米埃尔-浮晖': 'Remielle Floating Radiance',
    '菲欧妮-燔焰': 'Phoenix Pyre',
    '菲欧妮-升变': 'Phoenix Ascension',
    '维琳娜-风华': 'Velina Windbloom',
    '目标-异常-灼烧': 'Target Burn',
    '目标-异常-风蚀': 'Target Wind Erosion',
    '目标-异常-风化': 'Target Weathering',
}
ACTIONS = {
    '按键-闪避': 'Dodge',
    '按键-普通攻击': 'Basic Attack',
    '按键-特殊攻击': 'Special Attack',
    '按键-快速支援': 'Quick Assist',
    '按键-终结技': 'Ultimate',
    '按键-切换角色': 'Switch to agent',
    '按键-切换角色-下一个': 'Switch to next',
    '按键-切换角色-上一个': 'Switch to previous',
    '按键-连携技-左': 'Chain Attack left',
    '按键-连携技-右': 'Chain Attack right',
    '按键-连携技-取消': 'Cancel Chain Attack',
    '等待秒数': 'Wait',
    '设置状态': 'Set flag',
    '清除状态': 'Clear flag',
}


def agent_label(name: str) -> str:
    if not isinstance(name, str):
        return str(name)
    return gt(name) if name in _AGENT_NAMES else name


def signal_label(name: str) -> str:
    if name in SIGNALS:
        return gt(SIGNALS[name])
    if name.startswith(_FLAG_PREFIX):
        return gt('Flag “{name}”').format(name=name.removeprefix(_FLAG_PREFIX))
    if name.startswith('后台-'):
        slot, _, agent = name.removeprefix('后台-').partition('-')
        if slot in ('1', '2') and agent in _AGENT_NAMES:
            return gt('{agent} in reserve slot {slot}').format(
                agent=agent_label(agent), slot=slot
            )
    for prefix, label in (
        ('前台-', '{agent} on field'),
        ('后台-', '{agent} in reserve'),
        ('连携技-1-', '{agent} in left Chain slot'),
        ('连携技-2-', '{agent} in right Chain slot'),
    ):
        agent = name.removeprefix(prefix)
        if name.startswith(prefix) and agent in _AGENT_NAMES:
            return gt(label).format(agent=agent_label(agent))
    for suffix, label in (
        ('-特殊技可用', '{agent} Special ready'),
        ('-终结技可用', '{agent} Ultimate ready'),
    ):
        agent = name.removesuffix(suffix)
        if name.endswith(suffix) and agent in _AGENT_NAMES:
            return gt(label).format(agent=agent_label(agent))
    return gt(name, 'game')


def expression_tree(expression: str) -> StateCalNode:
    return construct_state_cal_tree(expression, StateRecorder)


def condition_label(tree: StateCalNode, *, compact: bool = False) -> str:
    if tree.node_type == StateCalNodeType.TRUE:
        return gt('Otherwise')
    if tree.op_type == StateCalOpType.NOT:
        if compact and _long_lived_flag(tree.left_child):
            return gt('{flag} · not set').format(
                flag=signal_label(tree.left_child.state_recorder.state_name)
            )
        return gt('Not ({condition})').format(
            condition=condition_label(tree.left_child, compact=compact)
        )
    if tree.node_type == StateCalNodeType.OP:
        op = gt('and') if tree.op_type == StateCalOpType.AND else gt('or')
        return f'({condition_label(tree.left_child, compact=compact)} {op} {condition_label(tree.right_child, compact=compact)})'
    label = signal_label(tree.state_recorder.state_name)
    if compact and _long_lived_flag(tree):
        return gt('{flag} · set').format(flag=label)
    if tree.state_value_range_min is not None:
        label += f' · {tree.state_value_range_min}–{tree.state_value_range_max}'
    if (tree.state_time_range_min, tree.state_time_range_max) != (0, 1):
        label += f' · {tree.state_time_range_min:g}–{tree.state_time_range_max:g} s'
    return label


def _long_lived_flag(tree: StateCalNode) -> bool:
    return (
        tree.node_type == StateCalNodeType.STATE
        and tree.state_recorder.state_name.startswith(_FLAG_PREFIX)
        and tree.state_value_range_min is None
        and (tree.state_time_range_min, tree.state_time_range_max) == (0, 999999)
    )


def _checks(tree: StateCalNode) -> list[str]:
    if tree.op_type == StateCalOpType.AND:
        return [*_checks(tree.left_child), *_checks(tree.right_child)]
    return [condition_label(tree, compact=True)]


def rule_label(node: Preset, *, lines: bool = False) -> str:
    try:
        checks = _checks(expression_tree(node.get('states', '')))
    except (ValueError, IndexError, TypeError, AttributeError):
        return gt('Unsupported condition')
    joiner = f' {gt("and")} '
    return ('\n' if lines else ' ').join(
        [checks[0], *(f'{joiner.strip()} {check}' for check in checks[1:])]
    )


def rule_number(path: Path) -> str:
    return '.'.join(str(index + 1) for index in path[1:])


def action_label(
    op: Preset,
    team: list[str] | None = None,
    *,
    native_states: bool = False,
) -> str:
    if op.get('op_name') == 'conditional_step':
        try:
            guard = parse_conditional_step(op, team or [])
        except ValueError:
            return gt('Guarded action')
        behavior = (
            gt('Wait up to {seconds:g} s').format(seconds=guard.timeout)
            if guard.mode == 'wait'
            else gt('Skip if missing')
        )
        action = action_label(guard.operation, team, native_states=native_states)
        state = guard.state if native_states else signal_label(guard.state)
        return f'{action} · {state} · {behavior}'
    if 'operation_template' in op:
        return gt('Template {name}').format(name=op['operation_template'])
    name = op.get('op_name', '')
    if not isinstance(name, str) or not name:
        return gt('Unsupported action')
    base = name.removesuffix('-按下').removesuffix('-松开')
    label = gt(ACTIONS.get(base, base))
    if name.endswith('-按下') or op.get('way') == '按下':
        label = f'{gt("Hold")} {label}'
    elif name.endswith('-松开') or op.get('way') == '松开':
        label = f'{gt("Release")} {label}'
    target = op.get('prompt_agent', op.get('agent_name'))
    if isinstance(target, str):
        label += f' · {agent_label(target)}'
    seconds = op.get('seconds') if base == '等待秒数' else op.get('press')
    if isinstance(seconds, (int, float)):
        label += f' · {seconds:g} s'
    states = op.get('state_list', [op.get('state')])
    if isinstance(states, list):
        names = [
            state if native_states else signal_label(state)
            for state in states
            if isinstance(state, str)
        ]
        if names:
            label += f' · {", ".join(names)}'
    if op.get('repeat', 1) != 1:
        label += f' ×{op["repeat"]}'
    return label


@dataclass(frozen=True)
class ActionSpan:
    first: int
    end: int
    label: str
    primary: bool


def action_spans(
    operations: list[Preset],
    team: list[str] | None = None,
    attempts: list[str] | None = None,
) -> list[ActionSpan]:
    """Summarize only contiguous native Basic or Special press/wait/release sequences."""
    spans = []
    index = 0
    while index < len(operations):
        op = operations[index]
        name = op.get('op_name')
        end, seconds = _hold_sequence(operations, index)
        if end > index:
            text = action_label({'op_name': name, 'press': seconds})
        else:
            text = attempts[index] if attempts is not None else action_label(op, team)
        spans.append(
            ActionSpan(
                index, end, text, name not in ('等待秒数', '设置状态', '清除状态')
            )
        )
        index = end + 1
    return spans


def _hold_sequence(operations: list[Preset], index: int) -> tuple[int, float]:
    down = operations[index]
    base = down.get('op_name')
    if base not in ('按键-普通攻击-按下', '按键-特殊攻击-按下'):
        return index, 0
    end = index
    seconds = 0.0
    while end + 1 < len(operations) and operations[end] == {'op_name': base}:
        wait = operations[end + 1]
        span = wait.get('seconds')
        if wait.get('op_name') != '等待秒数' or set(wait) != {'op_name', 'seconds'}:
            break
        if type(span) not in (int, float) or not isfinite(span) or span <= 0:
            break
        seconds += span
        end += 2
    if (
        end > index
        and end < len(operations)
        and operations[end]
        == {
            'op_name': base.removesuffix('-按下') + '-松开',
        }
    ):
        return end, seconds
    return index, 0


def action_summary(operations: list[Preset], team: list[str] | None = None) -> str:
    return ' · '.join(span.label for span in action_spans(operations, team))


def action_preview(operations: list[Preset], team: list[str] | None = None) -> str:
    spans = action_spans(operations, team)
    primary = [span.label for span in spans if span.primary] or [
        span.label for span in spans
    ]
    remainder = len(spans) - min(len(primary), 4)
    preview = ' · '.join(primary[:4])
    if remainder > 0:
        more = (
            gt('+ 1 more step')
            if remainder == 1
            else gt('+ {count} more steps').format(count=remainder)
        )
        preview += f'\n{more}'
    return preview


def numbered_actions(
    operations: list[Preset],
    team: list[str] | None = None,
    attempts: list[str] | None = None,
) -> list[str]:
    return [
        f'{index}. {span.label}'
        for index, span in enumerate(action_spans(operations, team, attempts), 1)
    ]


def action_timing(operations: list[Preset], team: list[str] | None = None) -> str:
    rows = []
    for index, op in enumerate(operations, 1):
        name = op.get('op_name', '')
        if isinstance(name, str) and name.endswith('-按下') and 'press' not in op:
            action = gt('Press {action}').format(
                action=action_label({'op_name': name.removesuffix('-按下')})
            )
        else:
            action = action_label(op, team, native_states=True)
        extra = [
            gt(label).format(seconds=op[key])
            for key, label in (
                ('pre_delay', 'before: {seconds:g} s'),
                ('post_delay', 'after: {seconds:g} s'),
                ('seconds_add', 'time adjustment: {seconds:g} s'),
            )
            if type(op.get(key)) in (int, float)
        ]
        if name == '设置状态' and type(op.get('seconds')) in (int, float):
            extra.append(gt('flag offset: {seconds:g} s').format(seconds=op['seconds']))
        rows.append(' · '.join([f'{index}. {action}', *extra]))
    return '\n'.join(rows)


def children(node: Preset) -> list[Preset]:
    return node.get('handlers', node.get('sub_handlers', []))


def node_at(data: Preset, path: Path) -> Preset:
    node = data['scenes'][path[0]]
    for index in path[1:]:
        node = children(node)[index]
    return node


def section_label(node: Preset) -> str:
    if 'handlers' not in node:
        # Group names can be curated by the preset author. Leaf captions come from operations.
        return str(node.get('debug_name') or rule_label(node))
    triggers = node.get('triggers', [])
    if not triggers:
        return gt('Routine')
    if not isinstance(triggers, list) or not all(
        isinstance(name, str) for name in triggers
    ):
        return gt('Unsupported scene triggers')
    return ' / '.join(map(signal_label, triggers))


def sections(data: Preset) -> list[tuple[Path, str]]:
    result = []
    for index, scene in enumerate(data.get('scenes', [])):
        result.append(((index,), section_label(scene)))
        if not scene.get('triggers'):
            for child_index, child in enumerate(children(scene)):
                if children(child):
                    result.append(((index, child_index), section_label(child)))
    return result


def choice_index(widget: Any, data: object) -> int:
    return next((i for i in range(widget.count()) if widget.itemData(i) == data), -1)
