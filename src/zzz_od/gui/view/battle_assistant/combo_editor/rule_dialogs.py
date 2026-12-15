"""No-code editing of existing native conditions and action lists."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QTreeWidgetItem
from qfluentwidgets import CheckBox, LineEdit, ListWidget, TreeWidget

from one_dragon.utils.i18_utils import gt
from zzz_od.application.battle_assistant.combo_editor.capabilities import (
    ATTACKS,
    BUTTONS,
    check_operations,
)
from zzz_od.auto_battle.playcover_prompts import TARGETED_PROMPT_ACTIONS
from zzz_od.gui.view.battle_assistant.combo_editor.controls import (
    button,
    choice,
    field,
    integer,
    message,
    number,
)
from zzz_od.gui.view.battle_assistant.combo_editor.dialogs import EditDialog
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    ACTIONS,
    Preset,
    StateCalNode,
    StateCalNodeType,
    StateCalOpType,
    action_label,
    agent_label,
    condition_label,
    expression_tree,
    signal_label,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget


class TermDialog(EditDialog[str]):
    def __init__(
        self, signals: set[str], initial: StateCalNode | None, parent: QWidget
    ) -> None:
        super().__init__(gt('Signal check'), parent)
        state = initial.state_recorder.state_name if initial is not None else None
        self.signal = choice(
            [(signal_label(name), name) for name in sorted(signals, key=signal_label)],
            state,
        )
        field(self.form, 'Signal', self.signal)
        self.low = number(
            initial.state_time_range_min if initial is not None else 0, -1_000_000_000
        )
        self.high = number(
            initial.state_time_range_max if initial is not None else 1, -1_000_000_000
        )
        field(self.form, 'Minimum age (seconds)', self.low)
        field(self.form, 'Maximum age (seconds)', self.high)
        limited = initial is not None and initial.state_value_range_min is not None
        self.limit = CheckBox(gt('Limit signal value'))
        self.limit.setChecked(limited)
        self.form.addRow(self.limit)
        self.min_value = integer(initial.state_value_range_min if limited else 0)
        self.max_value = integer(initial.state_value_range_max if limited else 0)
        field(self.form, 'Minimum value', self.min_value)
        field(self.form, 'Maximum value', self.max_value)
        for control in (self.min_value, self.max_value):
            control.setEnabled(limited)
            self.limit.toggled.connect(control.setEnabled)
        self.signal.setFocus()

    def read(self) -> str:
        if self.signal.currentIndex() < 0:
            self.signal.setFocus()
            raise ValueError(gt('Choose an available signal.'))
        low, high = self.low.value(), self.high.value()
        if low > high:
            self.high.setFocus()
            raise ValueError(gt('Maximum age must be at least the minimum age.'))
        if self.limit.isChecked() and self.min_value.value() > self.max_value.value():
            self.max_value.setFocus()
            raise ValueError(gt('Maximum value must be at least the minimum value.'))
        span = f', {low:.6f}, {high:.6f}' if (low, high) != (0, 1) else ''
        bounds = (
            f'{{{self.min_value.value()}, {self.max_value.value()}}}'
            if self.limit.isChecked()
            else ''
        )
        return f'[{self.signal.currentData()}{span}]{bounds}'


def _expression(node: StateCalNode) -> str:
    if node.node_type == StateCalNodeType.TRUE:
        return ''
    if node.op_type == StateCalOpType.NOT:
        return f'!({_expression(node.left_child)})'
    if node.node_type == StateCalNodeType.OP:
        join = ' & ' if node.op_type == StateCalOpType.AND else ' | '
        return f'({_expression(node.left_child)}{join}{_expression(node.right_child)})'
    low, high = node.state_time_range_min, node.state_time_range_max
    age = f', {low}, {high}' if (low, high) != (0, 1) else ''
    value = (
        f'{{{node.state_value_range_min}, {node.state_value_range_max}}}'
        if node.state_value_range_min is not None
        else ''
    )
    return f'[{node.state_recorder.state_name}{age}]{value}'


class ConditionDialog(EditDialog[str]):
    def __init__(
        self, expression: str, signals: set[str], title: str, parent: QWidget
    ) -> None:
        super().__init__(title, parent)
        self.root = expression_tree(expression)
        self.original = expression
        self.edited = False
        self.signals = signals
        self.tree = TreeWidget()
        self.tree.setAccessibleName(gt('Condition checks'))
        self.tree.setHeaderHidden(True)
        self.tree.setMinimumHeight(185)
        self.form.addRow(self.tree)
        tools = QHBoxLayout()
        self.edit = button('Edit check', self._edit_term)
        self.combine = choice([(gt('and'), '&'), (gt('or'), '|')], '&')
        self.combine.setAccessibleName(gt('Join conditions with'))
        tools.addWidget(self.edit)
        tools.addWidget(self.combine)
        tools.addWidget(button('Add check', self._add_term))
        self.form.addRow(tools)
        tools = QHBoxLayout()
        tools.addWidget(button('Toggle Not', self._negate))
        tools.addWidget(button('Remove check', self._remove))
        self.form.addRow(tools)
        self.tree.currentItemChanged.connect(self._selection_changed)
        self._refresh(())
        self.tree.setFocus()

    def _selection_changed(self) -> None:
        selection = self.tree.currentItem()
        self.edit.setEnabled(
            selection is not None
            and self._node(selection.data(0, Qt.ItemDataRole.UserRole)).node_type
            in (StateCalNodeType.STATE, StateCalNodeType.TRUE)
        )

    def _node(self, path: tuple[int, ...]) -> StateCalNode:
        node = self.root
        for bit in path:
            node = node.right_child if bit else node.left_child
        return node

    def _refresh(self, desired: tuple[int, ...]) -> None:
        self.tree.clear()

        def add(
            node: StateCalNode,
            path: tuple[int, ...],
            parent: QTreeWidgetItem | TreeWidget,
        ) -> None:
            names = {
                StateCalOpType.AND: 'All checks',
                StateCalOpType.OR: 'Any check',
                StateCalOpType.NOT: 'Not',
            }
            text = (
                gt(names[node.op_type])
                if node.op_type is not None
                else condition_label(node)
            )
            item = QTreeWidgetItem(parent, [text])
            item.setData(0, Qt.ItemDataRole.UserRole, path)
            if node.left_child is not None:
                add(node.left_child, (*path, 0), item)
            if node.right_child is not None:
                add(node.right_child, (*path, 1), item)
            if path == desired:
                self.tree.setCurrentItem(item)

        add(self.root, (), self.tree)
        self.tree.expandAll()

    def _where(self) -> tuple[int, ...]:
        item = self.tree.currentItem()
        return tuple(item.data(0, Qt.ItemDataRole.UserRole)) if item else ()

    def _replace(self, path: tuple[int, ...], node: StateCalNode | None) -> None:
        if not path:
            self.root = expression_tree('') if node is None else node
        else:
            parent = self._node(path[:-1])
            if node is None:
                sibling = parent.left_child if path[-1] else parent.right_child
                self._replace(path[:-1], sibling)
                return
            if path[-1]:
                parent.right_child = node
            else:
                parent.left_child = node
        self.edited = True
        self._refresh(path)

    def _edit_term(self) -> None:
        path = self._where()
        current = self._node(path)
        dialog = TermDialog(
            self.signals,
            current if current.node_type == StateCalNodeType.STATE else None,
            self,
        )
        if dialog.exec():
            self._replace(path, expression_tree(dialog.value))

    def _add_term(self) -> None:
        path = self._where()
        current = self._node(path)
        dialog = TermDialog(self.signals, None, self)
        if dialog.exec():
            term = expression_tree(dialog.value)
            if current.node_type != StateCalNodeType.TRUE:
                join = (
                    StateCalOpType.AND
                    if self.combine.currentData() == '&'
                    else StateCalOpType.OR
                )
                term = StateCalNode(StateCalNodeType.OP, join, current, term)
            self._replace(path, term)

    def _negate(self) -> None:
        path = self._where()
        current = self._node(path)
        if current.node_type == StateCalNodeType.TRUE:
            return
        replacement = (
            current.left_child
            if current.op_type == StateCalOpType.NOT
            else StateCalNode(
                StateCalNodeType.OP,
                StateCalOpType.NOT,
                current,
            )
        )
        self._replace(path, replacement)

    def _remove(self) -> None:
        self._replace(self._where(), None)
        if self.tree.currentItem() is None:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

    def read(self) -> str:
        return _expression(self.root) if self.edited else self.original


class OperationDialog(EditDialog[Preset]):
    def __init__(
        self, operation: Preset, team_names: list[str], flags: set[str], parent: QWidget
    ) -> None:
        super().__init__(gt('Native action'), parent)
        self.original = operation
        self.known = set(ACTIONS) | BUTTONS
        name = operation.get('op_name', '按键-普通攻击')
        self.action = choice(
            [
                (gt(ACTIONS.get(key, key)), key)
                for key in sorted(self.known, key=lambda key: ACTIONS.get(key, key))
            ],
            name,
        )
        field(self.form, 'Action', self.action)
        self.hold = CheckBox(gt('Timed hold'))
        self.hold.setChecked(operation.get('way') == '按下')
        self.form.addRow(self.hold)
        self.duration = number(operation.get('press', operation.get('seconds', 0)))
        field(self.form, 'Duration (seconds)', self.duration)
        self.repeat = integer(operation.get('repeat', 1), 1)
        field(self.form, 'Repeat count', self.repeat)
        self.target = choice(
            [(gt('No explicit target'), None), *((agent_label(agent), agent) for agent in team_names)],
            operation.get('prompt_agent', operation.get('agent_name')),
        )
        field(self.form, 'Target agent', self.target)
        self.flag = LineEdit()
        state_name = operation.get('state', '')
        self.flag.setText(state_name.removeprefix('自定义-'))
        self.flag.setPlaceholderText(
            ', '.join(name.removeprefix('自定义-') for name in sorted(flags))
        )
        field(self.form, 'Custom flag name', self.flag)
        self.delay = number(operation.get('post_delay', 0.1))
        field(self.form, 'Delay after input (seconds)', self.delay)
        self.action.currentIndexChanged.connect(self._update)
        self.target.currentIndexChanged.connect(self._update)
        self.hold.toggled.connect(self._update)
        self._update()
        self.action.setFocus()

    def _update(self) -> None:
        name = self.action.currentData()
        self.hold.setEnabled(name in ATTACKS)
        self.duration.setEnabled(
            name == '等待秒数' or (name in ATTACKS and self.hold.isChecked())
        )
        named_prompt = name in TARGETED_PROMPT_ACTIONS and self.target.currentData() is not None
        self.repeat.setEnabled(name in BUTTONS and not named_prompt)
        self.target.setEnabled(name == '按键-切换角色' or name in TARGETED_PROMPT_ACTIONS)
        self.flag.setEnabled(name in ('设置状态', '清除状态'))
        self.delay.setEnabled(name.startswith('按键-'))

    def read(self) -> Preset:
        name = self.action.currentData()
        if self.duration.isEnabled() and self.duration.value() <= 0:
            self.duration.setFocus()
            raise ValueError(gt('Enter a duration greater than zero.'))
        if name == '按键-切换角色' and self.target.currentData() is None:
            self.target.setFocus()
            raise ValueError(gt('Choose an agent on this team.'))
        if self.flag.isEnabled() and not self.flag.text().strip():
            self.flag.setFocus()
            raise ValueError(gt('Enter a custom flag name.'))
        result = self.original.copy() if name == self.original.get('op_name') else {}
        result['op_name'] = name
        if name == '等待秒数':
            result['seconds'] = self.duration.value()
        if self.hold.isEnabled():
            if self.hold.isChecked():
                result.update(way='按下', press=self.duration.value())
            else:
                result.pop('way', None)
                result.pop('press', None)
        if self.repeat.isEnabled():
            if self.repeat.value() > 1 or 'repeat' in result:
                result['repeat'] = self.repeat.value()
        if self.delay.isEnabled():
            if self.delay.value() or 'post_delay' in result:
                result['post_delay'] = self.delay.value()
        if self.target.isEnabled():
            target = self.target.currentData()
            key = 'prompt_agent' if name in TARGETED_PROMPT_ACTIONS else 'agent_name'
            if target is None:
                result.pop(key, None)
            else:
                result[key] = target
                if name in TARGETED_PROMPT_ACTIONS:
                    result.pop('repeat', None)
        if self.flag.isEnabled():
            result['state'] = f'自定义-{self.flag.text().strip()}'
        return result


class ActionsDialog(EditDialog[list[Preset]]):
    def __init__(
        self,
        operations: list[Preset],
        team_names: list[str],
        flags: set[str],
        parent: QWidget,
    ) -> None:
        super().__init__(gt('Action sequence'), parent)
        self.operations = deepcopy(operations)
        self.team_names = team_names
        self.flags = flags
        self.actions = ListWidget()
        self.actions.setAccessibleName(gt('Ordered actions'))
        self.actions.setMinimumSize(260, 180)
        self.actions.itemDoubleClicked.connect(self._edit)
        self.form.addRow(self.actions)
        self.note = message()
        self.form.addRow(self.note)
        row = QHBoxLayout()
        row.addWidget(button('Add action', self._add))
        self.edit = button('Edit', self._edit)
        self.remove = button('Remove', self._remove)
        row.addWidget(self.edit)
        row.addWidget(self.remove)
        self.form.addRow(row)
        moves = QHBoxLayout()
        self.up = button('Move up', lambda: self._move(-1))
        self.down = button('Move down', lambda: self._move(1))
        moves.addWidget(self.up)
        moves.addWidget(self.down)
        self.form.addRow(moves)
        self.actions.currentRowChanged.connect(self._controls)
        self._refresh(0)
        self.actions.setFocus()

    def _refresh(self, index: int) -> None:
        self.actions.clear()
        for number_, operation in enumerate(self.operations, 1):
            self.actions.addItem(f'{number_}. {action_label(operation)}')
        self.actions.setCurrentRow(min(index, len(self.operations) - 1))
        self._controls()

    def _controls(self) -> None:
        index = self.actions.currentRow()
        op = self.operations[index] if index >= 0 else {}
        name = op.get('op_name', '')
        editable = (
            index >= 0
            and name in (ACTIONS.keys() | BUTTONS)
            and 'state_list' not in op
            and 'data' not in op
        )
        self.edit.setEnabled(editable)
        self.remove.setEnabled(index >= 0)
        self.up.setEnabled(index > 0)
        self.down.setEnabled(0 <= index < len(self.operations) - 1)
        self.note.setText(
            gt(
                'This action retains its native parameters. Select another action to edit its fields.'
            )
            if index >= 0 and not editable
            else ''
        )

    def _change(self, index: int, operation: Preset) -> None:
        dialog = OperationDialog(operation, self.team_names, self.flags, self)
        if dialog.exec():
            self.operations[index : index + 1] = [dialog.value]
            self._refresh(index)

    def _add(self) -> None:
        self._change(len(self.operations), {})

    def _edit(self) -> None:
        if self.edit.isEnabled():
            index = self.actions.currentRow()
            self._change(index, self.operations[index])

    def _remove(self) -> None:
        index = self.actions.currentRow()
        self.operations.pop(index)
        self._refresh(index)

    def _move(self, offset: int) -> None:
        index = self.actions.currentRow()
        destination = index + offset
        self.operations.insert(destination, self.operations.pop(index))
        self._refresh(destination)

    def read(self) -> list[Preset]:
        if not self.operations:
            self.actions.setFocus()
            raise ValueError(gt('Add at least one action.'))
        try:
            check_operations(self.operations, self.team_names, 'Sequence')
        except ValueError as exc:
            if row := re.search(r'operations\[(\d+)\]', str(exc)):
                self.actions.setCurrentRow(int(row[1]) - 1)
            self.actions.setFocus()
            raise
        return self.operations
