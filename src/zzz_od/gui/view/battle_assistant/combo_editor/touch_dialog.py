"""Present native PlayCover validation results with navigable rule names."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from qfluentwidgets import ListWidget

from one_dragon.utils.i18_utils import gt
from zzz_od.auto_battle.atomic_op.conditional_step import parse_conditional_step
from zzz_od.gui.view.battle_assistant.combo_editor.controls import (
    button,
    choice,
    field,
    message,
    show_details,
)
from zzz_od.gui.view.battle_assistant.combo_editor.dialogs import EditDialog
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    Path,
    Preset,
    action_label,
    node_at,
    rule_label,
    rule_number,
    section_label,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

_LOCATION = re.compile(
    r'^scenes\[(\d+)\]\.handlers\[(\d+)\]'
    r'((?:\.sub_handlers\[\d+\])*)\.operations\[(\d+)\](?:\.data\[4\])?:'
)


@dataclass(frozen=True)
class TouchIssue:
    path: Path
    step: int
    section: str
    condition: str
    action: str
    group: str
    remedy: str

    @property
    def label(self) -> str:
        if not self.path:
            return self.action
        rule = gt('Rule {number}').format(number=rule_number(self.path))
        step = gt('Step {number}').format(number=self.step)
        scene = self.section.partition(' / ')[0]
        return f'{self.action}  ·  {scene}  /  {rule}  /  {step}'


def _describe(operation: Preset, raw: str) -> tuple[str, str]:
    name = operation.get('op_name', '')
    if raw.partition(': ')[2].startswith('release '):
        return (
            gt('Overlapping touches'),
            gt(
                'Release the held button before this step. PlayCover accepts one touch at a time.'
            ),
        )
    if name.startswith('按键-连携技-'):
        return (
            gt('Chain Attack controls'),
            gt('Remove this Chain Attack action or use a supported keyboard setup.'),
        )
    if name == '按键-快速支援':
        return (
            gt('Quick Assist target'),
            gt(
                'PlayCover cannot always reach the assist target. Remove Quick Assist or use a supported keyboard setup.'
            ),
        )
    if name in ('按键-切换角色-上一个', '按键-切换角色'):
        return (
            gt('Switching agents'),
            gt(
                'Choose Switch to next if it reaches the intended agent, or use a supported keyboard setup.'
            ),
        )
    return (
        gt('Other input issues'),
        gt('Remove this action or use a supported input setup.'),
    )


def describe_touch_issues(raw: str, draft: Preset) -> list[TouchIssue]:
    teams = draft.get('team_list') or [[]]
    issues = []
    for line in raw.splitlines():
        match = _LOCATION.match(line)
        if match is None:
            issues.append(
                TouchIssue(
                    (),
                    0,
                    '',
                    '',
                    gt('Preset compatibility check'),
                    gt('Other input issues'),
                    gt('Open technical details for the validation message.'),
                )
            )
            continue
        scene, first, descendants, step = match.groups()
        path = (
            int(scene) - 1,
            int(first) - 1,
            *(int(part) - 1 for part in re.findall(r'\[(\d+)\]', descendants)),
        )
        try:
            node = node_at(draft, path)
            operation = node['operations'][int(step) - 1]
            if operation.get('op_name') == 'conditional_step':
                operation = parse_conditional_step(operation, teams[0]).operation
            section = section_label(node_at(draft, path[:1]))
            if len(path) > 2:
                section += f' / {section_label(node_at(draft, path[:2]))}'
            group, remedy = _describe(operation, line)
            issues.append(
                TouchIssue(
                    path,
                    int(step),
                    section,
                    rule_label(node),
                    action_label(operation, teams[0]),
                    group,
                    remedy,
                )
            )
        except (ValueError, TypeError, KeyError, IndexError):
            issues.append(
                TouchIssue(
                    (),
                    0,
                    '',
                    '',
                    gt('Preset compatibility check'),
                    gt('Other input issues'),
                    gt('Open technical details for the validation message.'),
                )
            )
    return issues


class TouchIssuesDialog(EditDialog[Path]):
    def __init__(self, raw: str, draft: Preset, parent: QWidget) -> None:
        super().__init__(gt('PlayCover input compatibility'), parent)
        self.resize(min(760, max(390, parent.window().width() - 36)), 465)
        self.raw: str = raw
        self.issues: list[TouchIssue] = describe_touch_issues(raw, draft)
        self.visible_issues: list[TouchIssue] = []
        groups: dict[str, int] = {}
        for issue in self.issues:
            groups[issue.group] = groups.get(issue.group, 0) + 1
        count = len({issue.path for issue in self.issues if issue.path})
        self.form.addRow(
            message(
                gt('{issues} input issues across {rules} rules').format(
                    issues=len(self.issues), rules=count
                )
            )
        )
        self.group = choice(
            [
                (gt('All issues ({count})').format(count=len(self.issues)), ''),
                *((f'{group} ({count})', group) for group, count in groups.items()),
            ],
            '',
        )
        field(self.form, 'Input issue group', self.group)
        self.rules = ListWidget()
        self.rules.setWordWrap(True)
        self.rules.setUniformItemSizes(False)
        self.rules.setAccessibleName(gt('Affected rules and steps'))
        self.form.addRow(self.rules)
        self.summary = message()
        self.form.addRow(self.summary)
        self.technical = button(
            'Technical details',
            lambda: show_details('PlayCover validation details', self.raw, self),
        )
        self.form.addRow(self.technical)
        self.apply.setText(gt('Go to rule'))
        self.group.currentIndexChanged.connect(self._choose_group)
        self.rules.currentRowChanged.connect(self._describe_selection)
        self._choose_group()
        self.rules.setFocus()

    def _choose_group(self) -> None:
        selected = self.group.currentData()
        self.visible_issues = [
            issue for issue in self.issues if not selected or issue.group == selected
        ]
        self.rules.clear()
        for issue in self.visible_issues:
            self.rules.addItem(issue.label)
        self.rules.setCurrentRow(0)
        self._describe_selection()

    def _describe_selection(self) -> None:
        row = self.rules.currentRow()
        issue = (
            self.visible_issues[row] if 0 <= row < len(self.visible_issues) else None
        )
        self.summary.setText(
            '\n'.join(filter(None, (issue.section, issue.condition, issue.remedy)))
            if issue
            else ''
        )
        self.apply.setEnabled(bool(issue and issue.path))

    def read(self) -> Path:
        return self.visible_issues[self.rules.currentRow()].path
