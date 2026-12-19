"""Branch navigation, inspector and isolated simulation for the Combo Editor."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QListWidgetItem,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CardWidget,
    CheckBox,
    ListWidget,
    PrimaryPushButton,
    StrongBodyLabel,
    SubtitleLabel,
)

from one_dragon.utils.i18_utils import gt
from zzz_od.gui.view.battle_assistant.combo_editor.controls import (
    button,
    choice,
    field,
    integer,
    message,
    number,
    scroll_content,
    show_details,
)
from zzz_od.gui.view.battle_assistant.combo_editor.dialogs import EditDialog
from zzz_od.gui.view.battle_assistant.combo_editor.graph import BranchGraph
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    ASSIST,
    Path,
    Preset,
    action_timing,
    agent_label,
    children,
    choice_index,
    node_at,
    numbered_actions,
    rule_label,
    rule_number,
    section_label,
    sections,
    signal_label,
)
from zzz_od.gui.view.battle_assistant.combo_editor.rule_dialogs import (
    ActionsDialog,
    ConditionDialog,
)
from zzz_od.gui.view.battle_assistant.combo_editor.simulation import Preview, Result

if TYPE_CHECKING:
    from PySide6.QtGui import QResizeEvent


class ObservationDialog(EditDialog[tuple[str, float, int, bool, bool]]):
    def __init__(
        self,
        signals: set[str],
        triggers: set[str],
        known: dict[str, tuple[float, int]],
        parent: QWidget,
    ) -> None:
        super().__init__(gt('Add or change an observation'), parent)
        self.known = known
        self.triggers = triggers
        self.signal = choice(
            [(signal_label(name), name) for name in sorted(signals, key=signal_label)]
        )
        field(self.form, 'Signal', self.signal)
        self.present = CheckBox(gt('Present in the current snapshot'))
        self.present.setChecked(True)
        self.form.addRow(self.present)
        self.age = number(0)
        field(self.form, 'Age (seconds)', self.age)
        self.amount = integer(1)
        field(self.form, 'Observed value', self.amount)
        self.event = CheckBox(gt('Also queue a new event for the next step'))
        self.form.addRow(self.event)
        self.form.addRow(
            message('A recent signal can satisfy a rule without triggering a scene.')
        )
        self.signal.currentIndexChanged.connect(self._refresh)
        self.present.toggled.connect(self._enable_inputs)
        self._refresh()

    def _refresh(self) -> None:
        name = self.signal.currentData()
        age, value = self.known.get(name, (0, 1))
        self.age.setValue(age)
        self.amount.setValue(value)
        self.event.setChecked(False)
        self._enable_inputs()

    def _enable_inputs(self) -> None:
        present = self.present.isChecked()
        self.age.setEnabled(present)
        self.amount.setEnabled(present)
        self.event.setEnabled(present and self.signal.currentData() in self.triggers)

    def read(self) -> tuple[str, float, int, bool, bool]:
        name = self.signal.currentData()
        if not name:
            raise ValueError(gt('Choose an available signal.'))
        return (
            name,
            self.age.value(),
            self.amount.value(),
            self.present.isChecked(),
            (self.event.isEnabled() and self.event.isChecked()),
        )


class GraphPage(QWidget):
    replace_node = Signal(object, object)
    change_branch = Signal(object, str)

    def __init__(self) -> None:
        super().__init__()
        self.data: Preset = {}
        self.team: list[str] = []
        self.preview: Preview | None = None
        self.editable: bool = False
        self.edit_signals: set[str] = set()
        self.reason: str = ''
        self.group: Path = ()
        self.selected: Path = ()
        self.result: Result = Result()
        self.observations: dict[str, tuple[float, int]] = {}
        self.events: list[str] = []
        self.output_selected: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        sim = CardWidget()
        sim_box = QVBoxLayout(sim)
        sim_box.setContentsMargins(12, 8, 12, 8)
        self._sim_narrow: bool = False
        self.sim_options = QWidget()
        options = QVBoxLayout(self.sim_options)
        options.setContentsMargins(0, 0, 0, 0)
        self.sim_fields = QHBoxLayout()
        self.front = choice([])
        self.prompt = choice(
            [(gt('Absent'), None), (gt('Present'), 0), (gt('Stale (1.01 s)'), 1.01)]
        )
        self.scan = choice(
            [(gt('Routine tick'), False), (gt('New event batch'), True)], False
        )
        for label, control in (
            ('Observed front agent', self.front),
            ('Quick Assist signal age', self.prompt),
            ('Evaluate', self.scan),
        ):
            form = QFormLayout()
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
            field(form, label, control)
            self.sim_fields.addLayout(form, 1)
        options.addLayout(self.sim_fields)
        self.prompt_event = CheckBox(gt('Queue a new Quick Assist event'))
        self.prompt_event.setEnabled(False)
        options.addWidget(self.prompt_event)
        self.prompt_event.hide()
        self.prompt.currentIndexChanged.connect(self._prompt_changed)
        sim_box.addWidget(self.sim_options)
        sim_tools = QHBoxLayout()
        self.sim_toggle = button('Observations', self._toggle_observations)
        self.sim_toggle.setCheckable(True)
        self.sim_toggle.hide()
        sim_tools.addWidget(self.sim_toggle)
        self.observe = button('More observations', self._observe)
        sim_tools.addWidget(self.observe)
        self.reset = button('Reset simulation', self._reset)
        sim_tools.addWidget(self.reset)
        self.step = PrimaryPushButton(gt('Step simulation'))
        self.step.setObjectName('step-simulation')
        self.step.clicked.connect(self._step)
        sim_tools.addWidget(self.step)
        sim_box.addLayout(sim_tools)
        self.observed = message()
        sim_box.addWidget(self.observed)
        layout.addWidget(sim)

        self.split = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(self.split, 1)
        self.graph_card = CardWidget()
        graph = QVBoxLayout(self.graph_card)
        graph.setContentsMargins(10, 8, 10, 10)
        graph.setSpacing(7)
        self.section = choice([])
        self.section.setAccessibleName(gt('Preset sections'))
        self.section.setObjectName('graph-section')
        self.section.currentIndexChanged.connect(self._select_section)
        graph.addWidget(self.section)
        self.section.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.trail = message()
        graph.addWidget(self.trail)
        self.up = button('Parent rules', self._parent)
        zoom = QHBoxLayout()
        zoom.addWidget(self.up)
        zoom.addWidget(button('Zoom out', lambda: self.canvas.zoom(0.83)))
        zoom.addWidget(button('Zoom in', lambda: self.canvas.zoom(1.2)))
        zoom.addWidget(button('Fit', lambda: self.canvas.fit()))
        zoom.addWidget(button('Reset view', self._reset_view))
        zoom.addStretch()
        graph.addLayout(zoom)
        self.canvas = BranchGraph()
        self.canvas.selected.connect(self._select)
        self.canvas.opened.connect(self._open_children)
        graph.addWidget(self.canvas, 1)
        self.legend = message(
            'First matching leaf wins. Use arrows to select and Enter to open child rules.'
        )
        graph.addWidget(self.legend)
        self.split.addWidget(self.graph_card)

        self.details = QTabWidget()
        self.details.setAccessibleName(gt('Inspector and simulation trace'))
        inspector, side = scroll_content()
        self.details.addTab(inspector, gt('Inspector'))
        self.inspector = SubtitleLabel()
        self.inspector.setTextFormat(Qt.TextFormat.PlainText)
        self.inspector.setWordWrap(True)
        side.addWidget(self.inspector)
        self.condition = message()
        side.addWidget(self.condition)
        self.interrupt = message()
        side.addWidget(self.interrupt)
        self.edit_condition = button(
            'Edit condition', lambda: self._edit_predicate('states')
        )
        side.addWidget(self.edit_condition)
        self.edit_interrupt = button(
            'Edit interrupt', lambda: self._edit_predicate('interrupt_states')
        )
        side.addWidget(self.edit_interrupt)
        self.child_button = button(
            'Open child rules', lambda: self._open_children(self.selected[-1])
        )
        side.addWidget(self.child_button)
        self.operations = message()
        self.edit_actions = button('Edit actions', self._edit_actions)
        side.addWidget(self.edit_actions)
        side.addWidget(self.operations)
        self.rule_technical = button('Timing and condition details', self._rule_details)
        side.addWidget(self.rule_technical)
        self.branch_controls = QWidget()
        branch = QVBoxLayout(self.branch_controls)
        branch.setContentsMargins(0, 8, 0, 0)
        branch.addWidget(StrongBodyLabel(gt('Sibling order')))
        branches = [
            ('Add branch', 'add'),
            ('Remove branch', 'remove'),
            ('Move branch up', 'up'),
            ('Move branch down', 'down'),
        ]
        self.branch_buttons = []
        for label, action in branches:
            control = button(
                label,
                lambda kind=action: self.change_branch.emit(
                    self.selected or self.group, kind
                ),
            )
            branch.addWidget(control)
            self.branch_buttons.append(control)
        side.addWidget(self.branch_controls)
        self.availability = message()
        side.addWidget(self.availability)
        side.addStretch()

        trace_tab = QWidget()
        trace_layout = QVBoxLayout(trace_tab)
        self.trace = ListWidget()
        self.trace.setObjectName('simulation-trace')
        self.trace.setAccessibleName(gt('Simulation trace'))
        self.trace.currentItemChanged.connect(self._trace_selected)
        self.trace.setFixedHeight(42)
        trace_layout.addWidget(self.trace)
        trace_detail, details = scroll_content()
        self.trace_detail = message(
            'Step the simulation to see ordered checks and attempted inputs.'
        )
        details.addWidget(self.trace_detail)
        details.addStretch()
        trace_layout.addWidget(trace_detail, 1)
        self.trace_technical = button('Detailed simulation trace', self._trace_details)
        self.trace_technical.setEnabled(False)
        trace_layout.addWidget(self.trace_technical)
        trace_layout.addWidget(
            message(
                'Simulation uses an idle snapshot. It applies explicit waits and flag writes. Game input and switch confirmation require live observations.'
            )
        )
        self.details.addTab(trace_tab, gt('Simulation trace'))
        self.split.addWidget(self.details)
        self.split.setStretchFactor(0, 3)
        self.split.setStretchFactor(1, 1)
        self.split.setChildrenCollapsible(False)
        self.split.setSizes([710, 295])

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.sim_fields.setDirection(
            QHBoxLayout.Direction.TopToBottom
            if self.width() < 460
            else QHBoxLayout.Direction.LeftToRight
        )
        narrow = self.width() < 680
        if narrow != self._sim_narrow:
            self._sim_narrow = narrow
            self.sim_toggle.setVisible(narrow)
            self.sim_toggle.setChecked(False)
            self.sim_options.setVisible(not narrow)
            self.observe.setVisible(not narrow)
        direction = (
            Qt.Orientation.Vertical if self.width() < 790 else Qt.Orientation.Horizontal
        )
        if self.split.orientation() != direction:
            self.split.setOrientation(direction)
            vertical = direction == Qt.Orientation.Vertical
            self.canvas.setMaximumHeight(245 if vertical else self.maximumHeight())
            self.graph_card.setMaximumHeight(378 if vertical else self.maximumHeight())
            self.legend.setVisible(not vertical)
            self.split.setSizes([378, 380] if vertical else [710, 295])

    def _toggle_observations(self) -> None:
        expanded = self.sim_toggle.isChecked()
        self.sim_options.setVisible(expanded)
        self.observe.setVisible(expanded)

    def load(
        self,
        data: Preset,
        team: list[str],
        preview: Preview | None,
        editable: bool,
        reason: str,
        edit_signals: set[str] | None = None,
        *,
        fresh: bool = False,
    ) -> None:
        self.data = data
        self.team = team
        self.preview = preview
        self.editable = editable
        self.edit_signals = edit_signals or set()
        self.reason = reason
        self.result = Result()
        self.trace.clear()
        self.trace.setFixedHeight(42)
        self.trace_technical.setEnabled(False)
        self.trace_detail.setText(
            gt('Step the simulation to see ordered checks and attempted inputs.')
        )
        if fresh:
            self.observations.clear()
            self.events.clear()
            self.prompt.setCurrentIndex(0)
            self.scan.setCurrentIndex(0)

        available = sections(data)
        self.section.blockSignals(True)
        self.section.clear()
        for path, label in available:
            node = node_at(data, path)
            if 'priority' in node:
                label += f' · {node["priority"]}'
            self.section.addItem(label, userData=path)
        self.section.blockSignals(False)
        old_front = self.front.currentData()
        self.front.clear()
        self.front.addItem(gt('Unknown'), userData='')
        for agent in team:
            self.front.addItem(agent_label(agent), userData=agent)
        if fresh and team:
            self.front.setCurrentIndex(1)
        elif (index := choice_index(self.front, old_front)) >= 0:
            self.front.setCurrentIndex(index)
        if fresh or not self._path_exists(self.group):
            preferred = next((path for path, _ in available if len(path) > 1), ())
            self.group = preferred or (available[0][0] if available else ())
            self.selected = ()
        self._show_group(reset_view=fresh)
        self._summary()
        self.step.setEnabled(preview is not None)
        self.step.setToolTip(reason if preview is None else '')
        self.observe.setEnabled(preview is not None)
        self.reset.setEnabled(preview is not None)

    def _path_exists(self, path: Path) -> bool:
        if not path:
            return False
        try:
            node_at(self.data, path)
        except (KeyError, IndexError, TypeError):
            return False
        return True

    def navigate_to(self, path: Path) -> None:
        if self._path_exists(path):
            self.group = path[:-1]
            self.selected = path
            self.details.setCurrentIndex(0)
            self._show_group(reset_view=True)
            self.canvas.setFocus()

    def _select_section(self) -> None:
        path = self.section.currentData()
        if path is not None:
            self.group = tuple(path)
            self.selected = ()
            self._show_group(reset_view=True)

    def _parent(self) -> None:
        if len(self.group) > 1:
            self.group, self.selected = self.group[:-1], self.group
            self._show_group(reset_view=True)

    def _open_children(self, row: int) -> None:
        self.group = (*self.group, row)
        self.selected = ()
        self._show_group(reset_view=True)

    def _select(self, row: int, output: bool) -> None:
        self.selected = (*self.group, row)
        self.output_selected = output
        self._show_inspector()

    def _show_group(self, *, reset_view: bool = False) -> None:
        self.up.setEnabled(len(self.group) > 1)
        if not self.group:
            self.trail.setText(gt('Build a valid routine to see its graph.'))
            self.canvas.render_rules([], (), {}, ())
            self._show_inspector()
            return
        group = node_at(self.data, self.group)
        path = self.group
        while len(path) > 1 and choice_index(self.section, path) < 0:
            path = path[:-1]
        self.section.blockSignals(True)
        self.section.setCurrentIndex(choice_index(self.section, path))
        self.section.blockSignals(False)
        self.trail.setText(
            ' / '.join(
                section_label(node_at(self.data, self.group[:i]))
                for i in range(1, len(self.group) + 1)
            )
        )
        scene = node_at(self.data, self.group[:1])
        interval = scene.get('interval', 0.5)
        cadence = (
            gt('Scene interval {seconds:g} s').format(seconds=interval)
            if isinstance(interval, (int, float))
            else ''
        )
        if scene.get('priority') is not None:
            cadence += f' · {gt("Priority {number}").format(number=scene["priority"])}'
        self.trail.setToolTip(cadence)
        nodes = children(group)
        self.canvas.render_rules(
            nodes, self.group, self.result.checks, self.result.path, self.team
        )
        if reset_view:
            self._reset_view()
        if not self._path_exists(self.selected) or self.selected[:-1] != self.group:
            self.selected = (*self.group, 0) if nodes else ()
        if self.selected:
            self.canvas.highlight(self.selected[-1], self.output_selected, reveal=True)
        self._show_inspector()

    def _reset_view(self) -> None:
        self.canvas.resetTransform()
        self.canvas.horizontalScrollBar().setValue(0)
        self.canvas.verticalScrollBar().setValue(0)

    def _selected_node(self) -> Preset:
        return node_at(self.data, self.selected) if self.selected else {}

    def _show_inspector(self) -> None:
        node = self._selected_node()
        has_children = bool(children(node))
        has_actions = bool(node.get('operations'))
        self.inspector.setText(
            gt('Rule {number}').format(number=rule_number(self.selected))
            if node
            else gt('Choose a rule')
        )
        status = self.result.checks.get(self.selected)
        self.condition.setText(
            f'{status}\n{rule_label(node, lines=True)}'
            if status
            else rule_label(node, lines=True)
            if node
            else ''
        )
        interrupt = node.get('interrupt_states')
        self.interrupt.setText(
            gt('Interrupt when {condition}').format(
                condition=rule_label({'states': interrupt})
            )
            if interrupt
            else ''
        )
        self.interrupt.setVisible(bool(interrupt))
        self.child_button.setVisible(has_children)
        self.operations.setVisible(has_actions)
        self.operations.setText(
            '\n'.join(numbered_actions(node.get('operations', []), self.team))
        )
        self.rule_technical.setVisible(bool(node))
        self.edit_condition.setVisible(bool(node) and self.editable)
        self.edit_interrupt.setVisible(bool(node) and self.editable)
        self.edit_actions.setVisible(has_actions and self.editable)
        self.branch_controls.setVisible(bool(node) and self.editable)
        if node and self.editable:
            siblings = children(node_at(self.data, self.group))
            row = self.selected[-1]
            for control, enabled in zip(
                self.branch_buttons,
                (True, len(siblings) > 1, row > 0, row < len(siblings) - 1),
                strict=True,
            ):
                control.setEnabled(enabled)
        self.availability.setText(self.reason)

    def _rule_details(self) -> None:
        detail = self._rule_detail_text(self._selected_node())
        show_details('Timing and condition details', detail, self)

    def _rule_detail_text(self, node: Preset) -> str:
        blocks = []
        if condition := node.get('states'):
            blocks.append(f'{gt("Condition")}\n{condition}')
        if interrupt := node.get('interrupt_states'):
            blocks.append(f'{gt("Interrupt condition")}\n{interrupt}')
        if actions := node.get('operations'):
            blocks.append(
                f'{gt("Individual action timing")}\n{action_timing(actions, self.team)}'
            )
        return '\n\n'.join(blocks) or gt('Otherwise')

    def _edit_predicate(self, key: str) -> None:
        node = self._selected_node()
        title = gt('Condition') if key == 'states' else gt('Interrupt condition')
        dialog = ConditionDialog(node.get(key, ''), self.edit_signals, title, self)
        if dialog.exec():
            draft = node.copy()
            if key == 'interrupt_states' and not dialog.value:
                draft.pop(key, None)
            else:
                draft[key] = dialog.value
            self.replace_node.emit(self.selected, draft)

    def _edit_actions(self) -> None:
        node = self._selected_node()
        flags = {name for name in self.edit_signals if name.startswith('自定义-')}
        dialog = ActionsDialog(node['operations'], self.team, flags, self)
        if dialog.exec():
            self.replace_node.emit(self.selected, {**node, 'operations': dialog.value})

    def _prompt_changed(self) -> None:
        fresh = self.prompt.currentData() == 0
        self.prompt_event.setEnabled(fresh)
        self.prompt_event.setVisible(fresh)
        if not fresh:
            self.prompt_event.setChecked(False)

    def _observe(self) -> None:
        if self.preview is None:
            return
        signals = {
            name
            for name in self.preview.signals
            if not name.startswith('前台-') or name == '前台-能量'
        }
        signals.discard(ASSIST)
        triggers = set().union(*(scene.triggers for scene in self.preview.scenes))
        dialog = ObservationDialog(signals, triggers, self.observations, self)
        if dialog.exec():
            name, age, value, present, event = dialog.value
            if present:
                self.observations[name] = (age, value)
            else:
                self.observations.pop(name, None)
            if name in self.events:
                self.events.remove(name)
            if event:
                self.events.append(name)
                self.scan.setCurrentIndex(1)
            self._summary()

    def _summary(self) -> None:
        extra = ', '.join(
            f'{signal_label(name)} · {value} · {age:g} s'
            for name, (age, value) in self.observations.items()
        )
        queued = ', '.join(map(signal_label, self.events))
        notes = []
        if extra:
            notes.append(gt('Other observed signals: {signals}').format(signals=extra))
        if queued:
            notes.append(gt('Queued new events: {events}').format(events=queued))
        if self.result.message:
            notes.append(self.result.message)
        self.observed.setText('\n'.join(notes))
        self.observed.setVisible(bool(notes))

    def _step(self) -> None:
        if self.preview is None:
            return
        values = self.observations.copy()
        if front := self.front.currentData():
            values[f'前台-{front}'] = (0, 1)
        if (age := self.prompt.currentData()) is not None:
            values[ASSIST] = (age, 1)
        if self.scan.currentData():
            events = [
                *self.events,
                *([ASSIST] if self.prompt_event.isChecked() else []),
            ]
            self.events.clear()
            self.prompt_event.setChecked(False)
            self.scan.setCurrentIndex(0)
        else:
            events = None
        self.result = self.preview.step(values, events)
        if self.result.path:
            self.group = self.result.path[:-1]
            self.selected = self.result.path
            self.output_selected = True
        elif self.result.scene is not None:
            self.group = (self.result.scene,)
            self.selected = ()
        self._show_group()
        self._summary()
        self._append_trace(events)

    def _append_trace(self, events: list[str] | None) -> None:
        result = self.result
        scene = (
            section_label(node_at(self.data, (result.scene,)))
            if result.scene is not None
            else ''
        )
        caption = f'{scene} · {result.message}' if scene else result.message
        rows = [caption]
        if events is not None:
            rows.append(
                gt('New events: {events}').format(
                    events=', '.join(map(signal_label, events)) or gt('None')
                )
            )
        if result.path:
            matched = ' → '.join(
                rule_label(node_at(self.data, result.path[:size]))
                for size in range(2, len(result.path) + 1)
            )
            rows.append(gt('Matched path: {path}').format(path=matched))
        if result.operations:
            rows.extend(
                (
                    '',
                    gt('Planned operations and attempted inputs'),
                    *numbered_actions(result.operations, self.team, result.attempts),
                )
            )
        if result.checks:
            rows.extend(
                (
                    '',
                    gt('Checks in order'),
                    *(
                        f'{status} · {rule_label(node_at(self.data, path))}'
                        for path, status in result.checks.items()
                    ),
                )
            )
        item = QListWidgetItem(caption)
        exact_checks = [
            f'{status} · {node_at(self.data, path).get("states") or gt("Otherwise")}'
            for path, status in result.checks.items()
        ]
        inputs = [
            f'{index}. {attempt}' for index, attempt in enumerate(result.attempts, 1)
        ]
        detail = '\n'.join(
            (
                caption,
                '',
                gt('Checks in order'),
                *exact_checks,
                '',
                gt('Individual action timing'),
                action_timing(result.operations, self.team),
                '',
                gt('Attempted inputs'),
                *inputs,
            )
        )
        item.setData(Qt.ItemDataRole.UserRole, ('\n'.join(rows), detail))
        self.trace.insertItem(0, item)
        if self.trace.count() > 30:
            self.trace.takeItem(self.trace.count() - 1)
        self.trace.setCurrentItem(item)
        self.trace.setFixedHeight(
            min(104, max(42, self.trace.sizeHintForRow(0) * self.trace.count() + 6))
        )

    def _trace_selected(self, current: QListWidgetItem | None) -> None:
        self.trace_technical.setEnabled(current is not None)
        if current is not None:
            self.trace_detail.setText(current.data(Qt.ItemDataRole.UserRole)[0])

    def _trace_details(self) -> None:
        if item := self.trace.currentItem():
            show_details(
                'Detailed simulation trace',
                item.data(Qt.ItemDataRole.UserRole)[1],
                self,
            )

    def _reset(self) -> None:
        if self.preview is not None:
            self.preview.reset()
        self.load(
            self.data,
            self.team,
            self.preview,
            self.editable,
            self.reason,
            self.edit_signals,
            fresh=True,
        )
