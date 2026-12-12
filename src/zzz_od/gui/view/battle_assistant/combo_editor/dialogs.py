"""Validated apply/cancel dialogs for no-code team and combo edits."""

from __future__ import annotations

from typing import TYPE_CHECKING, Generic, TypeVar

from PySide6.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QVBoxLayout
from qfluentwidgets import CheckBox, LineEdit, PrimaryPushButton, SubtitleLabel

from one_dragon.utils.i18_utils import gt
from zzz_od.application.battle_assistant.combo_editor import capabilities
from zzz_od.application.battle_assistant.combo_editor.model import Rule, Step
from zzz_od.auto_battle.atomic_op.conditional_step import MAX_WAIT_SECONDS
from zzz_od.gui.view.battle_assistant.combo_editor.controls import (
    button,
    choice,
    field,
    integer,
    message,
    number,
)
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    AGENTS,
    agent_label,
    choice_index,
    signal_label,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

T = TypeVar('T')


class EditDialog(QDialog, Generic[T]):
    def __init__(self, title: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(370)
        self.setStyleSheet('QDialog { background: palette(window); }')
        self.value: T
        self.layout_body = QVBoxLayout(self)
        self.layout_body.addWidget(SubtitleLabel(title))
        self.form = QFormLayout()
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.layout_body.addLayout(self.form)
        self.issue = message()
        self.issue.hide()
        self.issue.setStyleSheet('font-weight: 600; color: #c04436')
        self.layout_body.addWidget(self.issue)
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(button('Cancel', self.reject))
        self.apply = PrimaryPushButton(gt('Apply'))
        self.apply.setObjectName('apply-edit')
        self.apply.setDefault(True)
        self.apply.clicked.connect(self._apply)
        footer.addWidget(self.apply)
        self.layout_body.addLayout(footer)

    def fail(self, text: str, control: QWidget | None = None) -> None:
        self.issue.setText(text)
        self.issue.show()
        if control is not None:
            control.setFocus()

    def _apply(self) -> None:
        try:
            self.value = self.read()
        except ValueError as exc:
            self.fail(str(exc))
            return
        self.accept()

    def read(self) -> T:
        raise NotImplementedError


class NameDialog(EditDialog[str]):
    def __init__(
        self, title: str, initial: str, used: set[str], parent: QWidget
    ) -> None:
        super().__init__(title, parent)
        self.used = used
        self.name = LineEdit()
        self.name.setObjectName('edit-name')
        self.name.setText(initial)
        self.name.selectAll()
        field(self.form, 'Name', self.name)
        self.name.setFocus()

    def read(self) -> str:
        name = self.name.text().strip()
        if not name or name in self.used:
            self.name.setFocus()
            raise ValueError(gt('Enter an unused name.'))
        return name


class StepDialog(EditDialog[Step]):
    def __init__(
        self, step: Step, team: list[str], leading_with_suffix: bool, parent: QWidget
    ) -> None:
        super().__init__(gt('Combo step'), parent)
        self.team = team
        self.leading_with_suffix = leading_with_suffix
        self.action = choice(
            [
                (gt('Basic Attack'), 'basic'),
                (gt('Special Attack'), 'special'),
                (gt('Wait'), 'wait'),
                (gt('Quick Assist'), 'quick_assist'),
                (gt('Switch to next'), 'switch_next'),
                (gt('Switch to previous'), 'switch_prev'),
                *(
                    (
                        gt('Switch to {agent}').format(
                            agent=agent_label(AGENTS[key].agent_name)
                        ),
                        f'switch:{key}',
                    )
                    for key in dict.fromkeys(team)
                ),
            ],
            step.action,
        )
        self.action.setObjectName('step-action')
        field(self.form, 'Action', self.action)
        self.hold = CheckBox(gt('Timed hold'))
        self.hold.setChecked(
            step.seconds is not None and step.action in ('basic', 'special')
        )
        self.form.addRow(self.hold)
        self.duration = number(step.seconds or 0.0)
        self.duration.setObjectName('step-duration')
        field(self.form, 'Duration (seconds)', self.duration)
        self.repeat = integer(getattr(step, 'repeat', 1), 1)
        field(self.form, 'Repeat count', self.repeat)
        self.condition = choice(
            [
                (gt('Always'), ''),
                *(
                    (signal_label(signal), code)
                    for code, signal in capabilities.CONDITIONS.items()
                ),
            ],
            step.condition or '',
        )
        field(self.form, 'Run when', self.condition)
        self.on_false = choice(
            [
                (gt('Skip this step'), 'skip'),
                (gt('Wait for a fresh signal'), 'wait'),
            ],
            step.on_false,
        )
        field(self.form, 'If the signal is missing', self.on_false)
        self.timeout = number(getattr(step, 'timeout_seconds', None) or 0)
        field(self.form, 'Deadline (seconds)', self.timeout)
        self.guard_note = message()
        self.form.addRow(self.guard_note)
        self.action.currentIndexChanged.connect(self._update_action)
        self.condition.currentIndexChanged.connect(self._update_action)
        self.on_false.currentIndexChanged.connect(self._update_action)
        self.hold.toggled.connect(self._update_action)
        self._update_action()
        self.action.setFocus()

    def _update_action(self) -> None:
        action = self.action.currentData()
        attack = action in ('basic', 'special')
        self.hold.setEnabled(attack)
        self.duration.setEnabled(action == 'wait' or (attack and self.hold.isChecked()))
        self.condition.setEnabled(action != 'quick_assist')
        if action == 'quick_assist':
            self.condition.setCurrentIndex(
                choice_index(self.condition, 'quick_assist_prompt')
            )
        guarded = bool(self.condition.currentData())
        waiting = guarded and self.on_false.currentData() == 'wait'
        self.on_false.setEnabled(guarded)
        self.timeout.setEnabled(waiting)
        leading_check = guarded and not waiting and self.leading_with_suffix
        self.repeat.setEnabled(attack and (not guarded or leading_check))
        if waiting:
            note = gt(
                'Enter up to {seconds:g} seconds. On timeout, skip and continue.'
            ).format(
                seconds=MAX_WAIT_SECONDS,
            )
        elif guarded:
            note = gt('If the signal is missing, skip this step and continue.')
        else:
            note = gt('Choose a signal to enable Skip or Wait.')
        if guarded and not leading_check:
            note += ' ' + gt('This guarded step runs once.')
        self.guard_note.setText(note)

    def read(self) -> Step:
        action = self.action.currentData()
        condition = self.condition.currentData() or None
        timeout = self.timeout.value() if self.timeout.isEnabled() else None
        if timeout is not None and not 0 < timeout <= MAX_WAIT_SECONDS:
            self.timeout.lineEdit().setFocus()
            raise ValueError(
                gt(
                    'Enter a deadline above zero and at most {seconds:g} seconds.'
                ).format(
                    seconds=MAX_WAIT_SECONDS,
                )
            )
        step = capabilities.ComboStep(
            action,
            self.duration.value() if self.duration.isEnabled() else None,
            condition,
            self.on_false.currentData() if condition else 'skip',
            repeat=self.repeat.value() if self.repeat.isEnabled() else 1,
            timeout_seconds=timeout,
        )
        if self.duration.isEnabled() and self.duration.value() == 0:
            self.duration.setFocus()
            raise ValueError(gt('Enter a duration greater than zero.'))
        capabilities.step_operation(step, self.team, gt('Combo step'))
        return step


class RuleDialog(EditDialog[Rule]):
    def __init__(
        self,
        agents: list[str],
        combos: list[str],
        existing: Rule | None,
        parent: QWidget,
    ) -> None:
        super().__init__(gt('Routine rule'), parent)
        self.agent = choice(
            [(agent_label(AGENTS[key].agent_name), key) for key in agents],
            existing.front if existing else None,
        )
        self.combo = choice(
            [(name, name) for name in combos], existing.combo if existing else None
        )
        field(self.form, 'On-field agent', self.agent)
        field(self.form, 'Use combo', self.combo)
        if not agents:
            self.fail(
                gt(
                    'Each selected agent already has a rule. Edit or remove an existing rule.'
                )
            )
            self.apply.setEnabled(False)
        self.agent.setFocus()

    def read(self) -> Rule:
        return Rule(self.agent.currentData(), self.combo.currentData())


def pick_rule(
    agents: list[str], combos: list[str], existing: Rule | None, parent: QWidget
) -> Rule | None:
    dialog = RuleDialog(agents, combos, existing, parent)
    return dialog.value if dialog.exec() else None
