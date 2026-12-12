"""Team slots, shared combo definitions, and the routine's first-match order."""

from __future__ import annotations

import re
from dataclasses import asdict
from typing import TYPE_CHECKING

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CardWidget, ComboBox, ListWidget, PushButton, StrongBodyLabel

from one_dragon.utils.i18_utils import gt
from zzz_od.application.battle_assistant.combo_editor import capabilities
from zzz_od.application.battle_assistant.combo_editor.model import Rule, Step
from zzz_od.gui.view.battle_assistant.combo_editor.controls import (
    EditorChoice,
    button,
    choice,
    field,
    message,
    scroll_content,
)
from zzz_od.gui.view.battle_assistant.combo_editor.dialogs import (
    NameDialog,
    StepDialog,
    pick_rule,
)
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    AGENTS,
    Preset,
    action_label,
    agent_label,
    choice_index,
    signal_label,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QResizeEvent


class RoutineEditor(QWidget):
    changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.slots: list[ComboBox] = []
        self.combos: dict[str, list[Step]] = {}
        self.rules: list[Rule] = []

        body = QVBoxLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        scroll, layout = scroll_content()
        body.addWidget(scroll)

        team_card, team_layout = self._card('Team slots')
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        agents = sorted(
            AGENTS, key=lambda key: agent_label(AGENTS[key].agent_name).casefold()
        )
        for index in range(3):
            control = choice(
                [
                    (gt('Empty slot'), ''),
                    *((agent_label(AGENTS[key].agent_name), key) for key in agents),
                ],
                '',
            )
            label = gt('Slot {number}').format(number=index + 1)
            field(form, label, control)
            control.setObjectName(f'team-slot-{index + 1}')
            control.currentIndexChanged.connect(self._update)
            self.slots.append(control)
        team_layout.addLayout(form)
        layout.addWidget(team_card)

        workspace = QHBoxLayout()
        workspace.setSpacing(12)
        layout.addLayout(workspace)
        combo_card, combo_layout = self._card('Reusable combos')
        combo_layout.addWidget(
            message('Edit an action here to update every rule that uses this combo.')
        )
        self.combo_choice = EditorChoice()
        self.combo_choice.setObjectName('combo-choice')
        self.combo_choice.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        self.combo_choice.setAccessibleName(gt('Reusable combos'))
        self.combo_choice.currentIndexChanged.connect(self._refresh_steps)
        combo_layout.addWidget(self.combo_choice)
        combo_tools = QHBoxLayout()
        combo_tools.addWidget(button('New combo', self._add_combo))
        self.rename_combo = button('Rename', self._rename_combo)
        combo_tools.addWidget(self.rename_combo)
        self.remove_combo = button('Remove combo', self._remove_combo)
        combo_tools.addWidget(self.remove_combo)
        combo_layout.addLayout(combo_tools)

        self.steps_view = ListWidget()
        self.steps_view.setAccessibleName(gt('Ordered combo steps'))
        self.steps_view.setObjectName('combo-steps')
        self.steps_view.setMinimumHeight(156)
        self.steps_view.itemDoubleClicked.connect(self._edit_step)
        combo_layout.addWidget(self.steps_view, 1)
        self._step_tools = self._order_tools(
            combo_layout,
            'Add step',
            self._add_step,
            self._edit_step,
            self._remove_step,
            lambda offset: self._move(self.steps_view, self.steps, offset),
        )
        self.steps_view.currentRowChanged.connect(self._refresh_controls)
        workspace.addWidget(combo_card, 1)

        rule_card, rule_layout = self._card('Routine rules')
        rule_layout.addWidget(
            message(
                'Choose an on-field agent and a combo. Rules are checked from top to bottom.'
            )
        )
        self.rules_view = ListWidget()
        self.rules_view.setObjectName('routine-rules')
        self.rules_view.setAccessibleName(gt('Routine rules in first-match order'))
        self.rules_view.setMinimumHeight(156)
        self.rules_view.itemDoubleClicked.connect(self._edit_rule)
        rule_layout.addWidget(self.rules_view, 1)
        self._rule_tools = self._order_tools(
            rule_layout,
            'Add rule',
            self._add_rule,
            self._edit_rule,
            self._remove_rule,
            lambda offset: self._move(self.rules_view, self.rules, offset),
        )
        self.rules_view.currentRowChanged.connect(self._refresh_controls)
        workspace.addWidget(rule_card, 1)
        self.workspace: QHBoxLayout = workspace
        self.issue = message()
        self.issue.setObjectName('field-error')
        self.issue.setStyleSheet('font-weight: 600; color: #c04436')
        layout.addWidget(self.issue)
        self.issue_target: QWidget | None = None
        self.issue_combo: str | None = None
        self.issue_row: int = -1
        self.review_issue = button('Go to field', self._focus_issue)
        layout.addWidget(self.review_issue)
        self._refresh_controls()

    @staticmethod
    def _card(title: str) -> tuple[CardWidget, QVBoxLayout]:
        card = CardWidget()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.addWidget(StrongBodyLabel(gt(title)))
        return card, layout

    @staticmethod
    def _order_tools(
        layout: QVBoxLayout,
        add_label: str,
        add: Callable[[], None],
        edit: Callable[[], None],
        remove: Callable[[], None],
        move: Callable[[int], None],
    ) -> list[PushButton]:
        controls = [
            button(add_label, add),
            button('Edit', edit),
            button('Remove', remove),
        ]
        moves = [
            button('Move up', lambda: move(-1)),
            button('Move down', lambda: move(1)),
        ]
        for row in (controls, moves):
            line = QHBoxLayout()
            for item in row:
                line.addWidget(item)
            layout.addLayout(line)
        return controls + moves

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        direction = (
            QHBoxLayout.Direction.TopToBottom
            if self.width() < 710
            else QHBoxLayout.Direction.LeftToRight
        )
        self.workspace.setDirection(direction)

    @property
    def team(self) -> list[str]:
        return [slot.currentData() for slot in self.slots if slot.currentData()]

    @property
    def steps(self) -> list[Step]:
        return self.combos.get(self.combo_choice.currentData(), [])

    def metadata(self) -> Preset:
        return {
            'version': 1,
            'routine': {
                'slots': [slot.currentData() for slot in self.slots],
                'combos': {
                    name: [asdict(step) for step in steps]
                    for name, steps in self.combos.items()
                },
                'rules': [asdict(rule) for rule in self.rules],
            },
        }

    def restore(self, metadata: Preset) -> None:
        doc = metadata['routine']
        was_blocked = self.blockSignals(True)
        try:
            for slot, value in zip(self.slots, doc['slots'], strict=True):
                index = choice_index(slot, value)
                if index < 0:
                    raise ValueError(gt('A saved team slot uses an unavailable agent.'))
                slot.setCurrentIndex(index)
            self.combos = {
                key: [capabilities.ComboStep(**entry) for entry in steps]
                for key, steps in doc['combos'].items()
            }
            self.rules = [Rule(**rule) for rule in doc['rules']]
            self._refresh_combos(next(iter(self.combos), None))
            self._refresh_rules(0)
        finally:
            self.blockSignals(was_blocked)
        self.changed.emit()

    def show_issue(self, text: str) -> None:
        if self.issue_target is not None:
            self.issue_target.setAccessibleDescription('')
        self.issue_target = None
        self.issue_combo = None
        self.issue_row = -1
        self.issue.setText(text)
        self.issue.setVisible(bool(text))

        if slot := re.match(r'Team slot (\d+)', text):
            self.issue_target = self.slots[int(slot[1]) - 1]
        elif rule := re.match(r'Rule (\d+)', text):
            self.issue_target = self.rules_view
            self.issue_row = int(rule[1]) - 1
        elif text.startswith(
            ('Team:', gt('Fill team slots in order, starting at Slot 1.'))
        ):
            self.issue_target = next(
                (slot for slot in self.slots if not slot.currentData()), self.slots[0]
            )
        elif text.startswith('Rules:'):
            self.issue_target = (
                self._rule_tools[0]
                if self._rule_tools[0].isEnabled()
                else self._step_tools[0]
            )
        else:
            for name in self.combos:
                if text.startswith((f'Combo {name!r}:', f'Combo {name!r}, step ')):
                    self.issue_combo = name
                    self.issue_target = self.steps_view
                    if match := re.search(
                        r', step (\d+)[.:]', text.removeprefix(f'Combo {name!r}')
                    ):
                        self.issue_row = int(match[1]) - 1
                    break
        if self.issue_target is not None:
            self.issue_target.setAccessibleDescription(text)
        self.review_issue.setVisible(self.issue_target is not None)

    def _focus_issue(self) -> None:
        if self.issue_combo is not None:
            self.combo_choice.setCurrentIndex(
                choice_index(self.combo_choice, self.issue_combo)
            )
        if isinstance(self.issue_target, ListWidget) and self.issue_row >= 0:
            self.issue_target.setCurrentRow(self.issue_row)
        if self.issue_target is not None:
            self.issue_target.setFocus()

    def _refresh_controls(self) -> None:
        combo_available = self.combo_choice.currentIndex() >= 0
        self.rename_combo.setEnabled(combo_available)
        in_use = any(
            rule.combo == self.combo_choice.currentData() for rule in self.rules
        )
        self.remove_combo.setEnabled(combo_available and not in_use)
        self.remove_combo.setToolTip(
            gt('Remove the rules that use this combo first.') if in_use else ''
        )
        for controls, view, can_add in (
            (self._step_tools, self.steps_view, combo_available),
            (self._rule_tools, self.rules_view, bool(self.team and self.combos)),
        ):
            row = view.currentRow()
            for control, enabled in zip(
                controls,
                (can_add, row >= 0, row >= 0, row > 0, 0 <= row < view.count() - 1),
                strict=True,
            ):
                control.setEnabled(enabled)
        self._rule_tools[0].setToolTip(
            ''
            if self._rule_tools[0].isEnabled()
            else gt('Select a team and create a combo first.')
        )

    def _refresh_combos(self, name: str | None) -> None:
        self.combo_choice.blockSignals(True)
        self.combo_choice.clear()
        for combo in self.combos:
            self.combo_choice.addItem(combo, userData=combo)
        index = choice_index(self.combo_choice, name)
        self.combo_choice.setCurrentIndex(max(0, index) if self.combos else -1)
        self.combo_choice.blockSignals(False)
        self._refresh_steps(0)

    def _refresh_steps(self, row: int = 0) -> None:
        self.steps_view.clear()
        for index, step in enumerate(self.steps, 1):
            try:
                op = capabilities.step_operation(step, self.team, f'Step {index}')
                label = action_label(op)
            except ValueError:
                label = gt('Check action or team')
            if step.condition:
                label += f' · {signal_label(capabilities.CONDITIONS[step.condition])}'
                if step.on_false == 'wait':
                    label += ' · ' + gt('Wait up to {seconds:g} s').format(
                        seconds=step.timeout_seconds
                    )
            self.steps_view.addItem(f'{index}. {label}')
        self.steps_view.setCurrentRow(min(max(row, 0), len(self.steps) - 1))
        self._refresh_controls()

    def _refresh_rules(self, row: int) -> None:
        self.rules_view.clear()
        for index, rule in enumerate(self.rules, 1):
            agent = agent_label(AGENTS[rule.front].agent_name)
            self.rules_view.addItem(
                f'{index}. {gt("{agent} on field").format(agent=agent)} → {rule.combo}'
            )
        self.rules_view.setCurrentRow(min(max(row, 0), len(self.rules) - 1))
        self._refresh_controls()

    def _update(self) -> None:
        order = self.steps_view.currentRow()
        self._refresh_steps(order)
        self.changed.emit()

    def _add_combo(self) -> None:
        dialog = NameDialog(gt('New combo'), '', set(self.combos), self)
        if dialog.exec():
            self.combos[dialog.value] = []
            self._refresh_combos(dialog.value)
            self.changed.emit()
            self._step_tools[0].setFocus()

    def _rename_combo(self) -> None:
        old = self.combo_choice.currentData()
        dialog = NameDialog(gt('Rename combo'), old, set(self.combos) - {old}, self)
        if dialog.exec():
            name = dialog.value
            self.combos = {
                name if key == old else key: steps for key, steps in self.combos.items()
            }
            self.rules = [
                Rule(rule.front, name if rule.combo == old else rule.combo)
                for rule in self.rules
            ]
            self._refresh_combos(name)
            self._refresh_rules(self.rules_view.currentRow())
            self.changed.emit()

    def _remove_combo(self) -> None:
        del self.combos[self.combo_choice.currentData()]
        self._refresh_combos(None)
        self.changed.emit()

    def _add_step(self) -> None:
        self._change_step(len(self.steps))

    def _edit_step(self) -> None:
        if self.steps_view.currentRow() >= 0:
            self._change_step(self.steps_view.currentRow())

    def _change_step(self, index: int) -> None:
        step = self.steps[index] if index < len(self.steps) else Step('basic')
        dialog = StepDialog(step, self.team, index == 0 and len(self.steps) > 1, self)
        if dialog.exec():
            self.steps[index : index + 1] = [dialog.value]
            self._refresh_steps(index)
            self.changed.emit()

    def _remove_step(self) -> None:
        row = self.steps_view.currentRow()
        self.steps.pop(row)
        self._refresh_steps(row)
        self.changed.emit()

    def _add_rule(self) -> None:
        self._change_rule(len(self.rules))

    def _edit_rule(self) -> None:
        if self.rules_view.currentRow() >= 0:
            self._change_rule(self.rules_view.currentRow())

    def _change_rule(self, index: int) -> None:
        current = self.rules[index] if index < len(self.rules) else None
        available = [
            agent
            for agent in self.team
            if all(rule.front != agent or rule is current for rule in self.rules)
        ]
        rule = pick_rule(available, list(self.combos), current, self)
        if rule is not None:
            self.rules[index : index + 1] = [rule]
            self._refresh_rules(index)
            self.changed.emit()

    def _remove_rule(self) -> None:
        row = self.rules_view.currentRow()
        self.rules.pop(row)
        self._refresh_rules(row)
        self.changed.emit()

    def _move(self, view: ListWidget, items: list, offset: int) -> None:
        row = view.currentRow()
        destination = row + offset
        if row < 0 or not 0 <= destination < len(items):
            return
        items.insert(destination, items.pop(row))
        if view is self.steps_view:
            self._refresh_steps(destination)
        else:
            self._refresh_rules(destination)
        self.changed.emit()
