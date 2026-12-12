"""Labels and native tree navigation shared by the editor and simulator."""

from __future__ import annotations

from typing import Any

from one_dragon.base.conditional_operation.state_cal_tree import (
    StateCalNode,
    StateCalNodeType,
    StateCalOpType,
    construct_state_cal_tree,
)
from one_dragon.base.conditional_operation.state_recorder import StateRecorder
from one_dragon.utils.i18_utils import get_default_lang, gt
from zzz_od.auto_battle.atomic_op.conditional_step import parse_conditional_step
from zzz_od.game_data.agent import AgentEnum

Preset = dict[str, Any]
Path = tuple[int, ...]

AGENTS = {entry.value.agent_id: entry.value for entry in AgentEnum}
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
    '维琳娜-风华': 'Velina Windbite',
    '目标-异常-灼烧': 'Target Burn',
    '目标-异常-风蚀': 'Target Wind Erosion',
    '目标-异常-风化': 'Target Weathering',
    '自定义-开场-维琳娜': 'Velina opener stage',
    '自定义-开场-维琳娜EX完成': 'Velina opener Special done',
    '自定义-开场连招完成': 'Opener done',
    '自定义-失衡时间': 'Stun timer',
}
ACTIONS = {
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
    for agent_id, agent in AGENTS.items():
        if agent.agent_name == name:
            return (
                gt(name, 'game')
                if get_default_lang() != 'en'
                else (
                    {
                        'remielle': 'Remielle',
                        'phoenix': 'Phoenix',
                        'velina': 'Velina',
                    }.get(agent_id, gt(name, 'game'))
                )
            )
    return gt(name, 'game')


def signal_label(name: str) -> str:
    if name in SIGNALS:
        return gt(SIGNALS[name])
    for prefix, label in (
        ('前台-', '{agent} on field'),
        ('后台-', '{agent} in reserve'),
        ('连携技-1-', '{agent} in left Chain slot'),
        ('连携技-2-', '{agent} in right Chain slot'),
    ):
        if name.startswith(prefix):
            return gt(label).format(agent=agent_label(name.removeprefix(prefix)))
    for suffix, label in (
        ('-特殊技可用', '{agent} Special ready'),
        ('-终结技可用', '{agent} Ultimate ready'),
    ):
        if name.endswith(suffix):
            return gt(label).format(agent=agent_label(name.removesuffix(suffix)))
    return gt(name, 'game')


def expression_tree(expression: str) -> StateCalNode:
    return construct_state_cal_tree(expression, StateRecorder)


def condition_label(tree: StateCalNode) -> str:
    if tree.node_type == StateCalNodeType.TRUE:
        return gt('Otherwise')
    if tree.op_type == StateCalOpType.NOT:
        return gt('Not ({condition})').format(
            condition=condition_label(tree.left_child)
        )
    if tree.node_type == StateCalNodeType.OP:
        op = gt('and') if tree.op_type == StateCalOpType.AND else gt('or')
        return f'({condition_label(tree.left_child)} {op} {condition_label(tree.right_child)})'
    label = signal_label(tree.state_recorder.state_name)
    if tree.state_value_range_min is not None:
        label += f' · {tree.state_value_range_min}–{tree.state_value_range_max}'
    if (tree.state_time_range_min, tree.state_time_range_max) != (0, 1):
        label += f' · {tree.state_time_range_min:g}–{tree.state_time_range_max:g} s'
    return label


def rule_label(node: Preset) -> str:
    try:
        return condition_label(expression_tree(node.get('states', '')))
    except (ValueError, IndexError, TypeError, AttributeError):
        return gt('Unsupported condition')


def action_label(op: Preset, team: list[str] | None = None) -> str:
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
        return f'{action_label(guard.operation)} · {signal_label(guard.state)} · {behavior}'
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
    if isinstance(op.get('agent_name'), str):
        label += f' · {agent_label(op["agent_name"])}'
    seconds = op.get('seconds') if base == '等待秒数' else op.get('press')
    if isinstance(seconds, (int, float)):
        label += f' · {seconds:g} s'
    if isinstance(op.get('state'), str):
        label += f' · {signal_label(op["state"])}'
    if op.get('repeat', 1) != 1:
        label += f' ×{op["repeat"]}'
    return label


def action_summary(operations: list[Preset], team: list[str] | None = None) -> str:
    labels = []
    index = 0
    while index < len(operations):
        start = operations[index].get('op_name')
        if isinstance(start, str) and start.endswith('-按下'):
            end = index
            seconds = 0.0
            while (
                end + 1 < len(operations)
                and operations[end].get('op_name') == start
                and operations[end + 1].get('op_name') == '等待秒数'
                and set(operations[end]) == {'op_name'}
                and set(operations[end + 1]) == {'op_name', 'seconds'}
                and isinstance(operations[end + 1]['seconds'], (int, float))
            ):
                seconds += operations[end + 1]['seconds']
                end += 2
            if (
                end > index
                and end < len(operations)
                and operations[end]
                == {
                    'op_name': start.removesuffix('-按下') + '-松开',
                }
            ):
                labels.append(action_label({'op_name': start, 'press': seconds}))
                index = end + 1
                continue
        labels.append(action_label(operations[index], team))
        index += 1
    if len(labels) > 3:
        return ' · '.join(labels[:3]) + ' …'
    return ' · '.join(labels)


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
