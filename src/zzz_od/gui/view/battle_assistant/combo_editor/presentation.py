"""Labels and native tree navigation shared by the editor and simulator."""

from __future__ import annotations

from typing import Any

from one_dragon.base.conditional_operation.state_cal_tree import (
    StateCalNode,
    StateCalNodeType,
    StateCalOpType,
)
from zzz_od.application.battle_assistant.combo_editor.presentation import (
    ACTIONS,
    AGENTS,
    ASSIST,
    CHAIN,
    SIGNALS,
    ActionSpan,
    Path,
    Preset,
    action_label,
    action_preview,
    action_spans,
    action_summary,
    action_timing,
    agent_label,
    children,
    condition_label,
    expression_tree,
    node_at,
    numbered_actions,
    rule_label,
    rule_number,
    section_label,
    sections,
    signal_label,
)


def choice_index(widget: Any, data: object) -> int:
    return next((i for i in range(widget.count()) if widget.itemData(i) == data), -1)


__all__ = [
    'ACTIONS',
    'AGENTS',
    'ASSIST',
    'CHAIN',
    'SIGNALS',
    'ActionSpan',
    'Path',
    'Preset',
    'StateCalNode',
    'StateCalNodeType',
    'StateCalOpType',
    'action_label',
    'action_preview',
    'action_spans',
    'action_summary',
    'action_timing',
    'agent_label',
    'children',
    'choice_index',
    'condition_label',
    'expression_tree',
    'node_at',
    'numbered_actions',
    'rule_label',
    'rule_number',
    'section_label',
    'sections',
    'signal_label',
]
