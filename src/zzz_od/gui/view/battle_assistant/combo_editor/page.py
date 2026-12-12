"""Battle Assistant's dedicated Combo Editor page."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QObject, QPoint, QRunnable, QThreadPool, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    LineEdit,
    MessageBox,
    PrimaryPushButton,
    ScrollArea,
    SubtitleLabel,
)

from one_dragon.utils.i18_utils import gt
from zzz_od.application.battle_assistant.auto_battle_config import (
    get_auto_battle_op_config_list,
)
from zzz_od.application.battle_assistant.combo_editor.capabilities import (
    detectable_states,
)
from zzz_od.application.battle_assistant.combo_editor.rules import (
    compile_rules,
    expand_preset,
    validate_preset,
)
from zzz_od.application.battle_assistant.combo_editor.storage import (
    Draft,
    SourceChoiceRequired,
    _check_available,
    load_draft,
    save_new,
)
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.gui.view.battle_assistant.combo_editor.controls import (
    button,
    choice,
    field,
    message,
)
from zzz_od.gui.view.battle_assistant.combo_editor.dialogs import EditDialog
from zzz_od.gui.view.battle_assistant.combo_editor.graph_page import GraphPage
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    AGENTS,
    Path,
    Preset,
    agent_label,
    children,
    node_at,
)
from zzz_od.gui.view.battle_assistant.combo_editor.rule_dialogs import (
    ActionsDialog,
    ConditionDialog,
)
from zzz_od.gui.view.battle_assistant.combo_editor.simple import RoutineEditor
from zzz_od.gui.view.battle_assistant.combo_editor.simulation import Preview
from zzz_od.gui.view.battle_assistant.combo_editor.touch_dialog import TouchIssuesDialog

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Literal

    from PySide6.QtGui import QResizeEvent


class SaveResult(QObject):
    done = Signal(str, str, object)


class SaveJob(QRunnable):
    def __init__(
        self,
        name: str,
        draft: Preset,
        use_merged: bool,
        result: SaveResult,
    ) -> None:
        super().__init__()
        self.name: str = name
        self.draft: Preset = draft
        self.use_merged: bool = use_merged
        self.result: SaveResult = result

    def run(self) -> None:
        try:
            saved = save_new(self.name, self.draft)
        except Exception as exc:
            self.result.done.emit('', str(exc) or type(exc).__name__, None)
            return

        try:
            reopened = load_draft(
                saved, use_merged_file=self.use_merged, choice='source'
            )
            if reopened.filename != f'{saved}.yml' or reopened != self.draft:
                raise ValueError(gt('The saved file changed before reopening.'))
        except ValueError as exc:
            self.result.done.emit(saved, str(exc), None)
        else:
            self.result.done.emit(saved, '', reopened)


class SourceDialog(EditDialog[str]):
    def __init__(self, problem: SourceChoiceRequired, parent: QWidget) -> None:
        super().__init__(gt('Choose preset variant'), parent)
        sources = problem.sources
        self.form.addRow(message(str(problem)))
        active = sources.active_file or gt('Unavailable in current mode')
        self.form.addRow(message(gt('Active file: {name}').format(name=active)))
        self.file = choice(
            [
                (filename, mode)
                for mode, filename in (
                    ('source', sources.source_file),
                    ('merged', sources.merged_file),
                )
                if filename is not None
            ]
        )
        field(self.form, 'Edit from', self.file)
        self.file.setFocus()

    def read(self) -> str:
        return self.file.currentData()


class ComboEditorPage(QWidget):
    back = Signal()
    preset_saved = Signal(str)
    preset_selected = Signal()

    def __init__(
        self,
        use_merged_file: Callable[[], bool] | None = None,
        touch_mode: Callable[[], bool] | None = None,
        select_preset: Callable[[str, Preset], None] | None = None,
    ) -> None:
        super().__init__()
        self.setObjectName('combo-editor')
        self._use_merged_file = use_merged_file or (lambda: True)
        self._touch_mode = touch_mode or (lambda: False)
        self._select_preset = select_preset
        self._source_files: str = ''
        self.source: str = ''
        self.draft: Preset | None = None
        self.original: Preset | None = None
        self._selection_draft: Draft | None = None
        self._selection_issue: str = ''
        self.issue: str = ''
        self.simple_mode: bool = True
        self.dirty: bool = False
        self.read_only: bool = False
        self.saving: bool = False
        self._save_result = SaveResult()
        self._save_result.done.connect(self._on_saved)
        self._graph_dirty: bool = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        header = QHBoxLayout()
        self.back_button = button('Battle Assistant', self.back.emit)
        header.addWidget(self.back_button)
        header.addWidget(SubtitleLabel(gt('Combo Editor')))
        header.addStretch()
        layout.addLayout(header)

        source = QHBoxLayout()
        self.preset_choice = choice([])
        self.preset_choice.setAccessibleName(gt('Existing Auto Battle preset'))
        self.preset_choice.setObjectName('combo-preset-source')
        self.preset_choice.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        self.new_button = button('New routine', self._new_routine)
        source.addWidget(self.new_button)
        source.addSpacing(8)
        source.addWidget(self.preset_choice, 1)
        self.open_button = button('Open preset', self._open_from_choice)
        self.open_button.setObjectName('open-preset')
        source.addWidget(self.open_button)
        self.preset_choice.currentIndexChanged.connect(self._update_open_button)
        layout.addLayout(source)

        self.document_label = message()
        layout.addWidget(self.document_label)
        tab_row = QHBoxLayout()
        self.simple_button = button('Team and combos', self._show_simple)
        self.graph_button = button('Branch graph', self._show_graph)
        for control in (self.simple_button, self.graph_button):
            control.setCheckable(True)
            tab_row.addWidget(control)
        tab_row.addStretch()
        layout.addLayout(tab_row)

        self.pages = QStackedWidget()
        self.simple = RoutineEditor()
        self.simple.changed.connect(self._simple_changed)
        self.graph = GraphPage()
        graph_scroll_core = QWidget()
        graph_scroll_layout = QVBoxLayout(graph_scroll_core)
        graph_scroll_layout.setContentsMargins(0, 0, 0, 0)
        graph_scroll_layout.addWidget(self.graph)
        self.graph_scroll = ScrollArea()
        self.graph_scroll.setWidgetResizable(True)
        self.graph_scroll.enableTransparentBackground()
        self.graph_scroll.setWidget(graph_scroll_core)
        self.graph.replace_node.connect(self._replace_node)
        self.graph.change_branch.connect(self._change_branch)
        self.graph.canvas.selected.connect(self._reveal_graph_selection)
        self.pages.addWidget(self.simple)
        self.pages.addWidget(self.graph_scroll)
        layout.addWidget(self.pages, 1)

        self.status = message()
        self.status.setObjectName('combo-editor-status')
        layout.addWidget(self.status)
        self._touch_issues: str = ''
        self._guarded_activation: bool = False
        self.route_issue = button('View PlayCover issues', self._show_touch_issues)
        self.route_issue.setObjectName('combo-editor-route-issue')
        self.route_issue.hide()
        layout.addWidget(self.route_issue)
        self.footer = QHBoxLayout()
        self.name = LineEdit()
        self.name.setObjectName('new-preset-name')
        self.name.setAccessibleName(gt('New preset name'))
        self.name.setPlaceholderText(gt('New preset name'))
        self.name.textChanged.connect(self._update_buttons)
        self.footer.addWidget(self.name, 1)
        self.save_button = PrimaryPushButton(gt('Save as new'))
        self.save_button.setObjectName('save-new-preset')
        self.save_button.clicked.connect(self._save)
        self.footer.addWidget(self.save_button)
        self.use_button = button('Use in Auto Battle', self._use_saved)
        self.use_button.setObjectName('use-in-auto-battle')
        self.footer.addWidget(self.use_button)
        layout.addLayout(self.footer)
        self._build_simple()
        self.refresh_presets()
        self._show_simple()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        narrow = self.width() < 460
        self.footer.setDirection(
            QHBoxLayout.Direction.TopToBottom
            if narrow
            else QHBoxLayout.Direction.LeftToRight
        )
        self.graph.setMinimumHeight(855 if self.width() < 790 else 490)

    def _reveal_graph_selection(self, _row: int, _output: bool) -> None:
        if self.width() < 790:
            canvas = self.graph.canvas
            viewport = self.graph_scroll.viewport()
            bottom = canvas.mapTo(viewport, QPoint(0, canvas.height())).y()
            if (overflow := bottom - viewport.height() + 8) > 0:
                bar = self.graph_scroll.verticalScrollBar()
                bar.setValue(bar.value() + overflow)

    def refresh_presets(self, select: str = '') -> None:
        selected = select or self.preset_choice.currentData()
        self.preset_choice.clear()
        self.preset_choice.addItem(gt('Choose a saved preset to open…'), userData=None)
        try:
            entries = get_auto_battle_op_config_list('auto_battle')
        except OSError as exc:
            self._set_status(str(exc))
            entries = []
        for index, item in enumerate(entries, 1):
            self.preset_choice.addItem(item.label, userData=item.value)
            if item.value == selected:
                self.preset_choice.setCurrentIndex(index)
        self._update_open_button()

    def _update_open_button(self) -> None:
        self.open_button.setEnabled(bool(self.preset_choice.currentData()))

    def _confirm_discard(self) -> bool:
        if not self.dirty:
            return True
        dialog = MessageBox(
            gt('Discard unsaved changes?'),
            gt('Save as new to keep this draft.'),
            self.window(),
        )
        dialog.yesButton.setText(gt('Discard'))
        dialog.cancelButton.setText(gt('Cancel'))
        return bool(dialog.exec())

    def _open_from_choice(self) -> None:
        if (name := self.preset_choice.currentData()) and self._confirm_discard():
            self.open_preset(name)

    def open_preset(self, name: str) -> bool:
        self._set_selection_draft(None)
        try:
            try:
                draft = load_draft(name, use_merged_file=self._use_merged_file())
            except SourceChoiceRequired as problem:
                dialog = SourceDialog(problem, self)
                if not dialog.exec():
                    self._update_buttons()
                    return False
                draft = load_draft(
                    name,
                    use_merged_file=self._use_merged_file(),
                    choice=cast('Literal["source", "merged"]', dialog.value),
                )
        except (ValueError, TypeError, OSError) as exc:
            self._set_status(
                gt('Cannot open {name}. {error}').format(name=name, error=exc)
            )
            return False

        self.source = name
        active = draft.sources.active_file or gt('Unavailable in current mode')
        self._source_files = gt('Editing {source} · Active file: {active}').format(
            source=draft.filename,
            active=active,
        )
        self.draft = draft
        self.original = deepcopy(draft)
        self.dirty = False
        self.read_only = False
        self.simple_mode = False
        self.name.clear()
        reason = ''
        try:
            expanded = expand_preset(draft)
        except (ValueError, TypeError, RecursionError) as exc:
            expanded = {}
            self.read_only = True
            reason = gt('This preset cannot be displayed. {reason}').format(reason=exc)
        try:
            validate_preset(draft)
            metadata = draft.get('combo_editor')
            if metadata is not None and (
                not isinstance(metadata, dict) or metadata.get('version') != 1
            ):
                raise ValueError(gt('This preset uses an unsupported editor version.'))
            if metadata and 'routine' in metadata:
                self.simple.blockSignals(True)
                try:
                    self.simple.restore(metadata)
                    if self._compile_simple() != {
                        key: value
                        for key, value in draft.items()
                        if key != 'combo_editor'
                    }:
                        raise ValueError(
                            gt('Saved combo definitions differ from the native rules.')
                        )
                finally:
                    self.simple.blockSignals(False)
                self.simple_mode = True
        except (ValueError, KeyError, AttributeError, TypeError) as exc:
            self.read_only = True
            reason = reason or gt('Read-only preset. {reason}').format(reason=exc)

        if draft != expanded:
            self.read_only = True
            reason = reason or gt(
                'Template-backed rules can be inspected. Edit a routine without templates to save changes here.'
            )
        self.issue = reason
        self._set_selection_draft(draft)
        self._load_graph(expanded, fresh=True)
        self._update_document()
        if self.simple_mode:
            self._show_simple()
        else:
            self._show_graph()
        self._set_status(self.issue)
        return True

    def _new_routine(self) -> None:
        if not self._confirm_discard():
            return
        self.source = ''
        self._source_files = ''
        self.preset_choice.setCurrentIndex(0)
        self.original = None
        self.draft = None
        self._set_selection_draft(None)
        self.dirty = False
        self.read_only = False
        self.simple_mode = True
        self.name.clear()
        self.simple.restore(
            {'routine': {'slots': ['', '', ''], 'combos': {}, 'rules': []}}
        )
        self.dirty = False
        self._update_document()
        self._show_simple()
        self.simple.slots[0].setFocus()

    def _compile_simple(self) -> Preset:
        slots = [slot.currentData() for slot in self.simple.slots]
        if any(value and not all(slots[:index]) for index, value in enumerate(slots)):
            raise ValueError(gt('Fill team slots in order, starting at Slot 1.'))
        return compile_rules(self.simple.team, self.simple.combos, self.simple.rules)

    def _build_simple(self) -> None:
        try:
            data = self._compile_simple()
        except ValueError as exc:
            self.issue = str(exc)
            self.draft = None
        else:
            # Keep the original storage provenance for imported editor documents.
            data['combo_editor'] = self.simple.metadata()
            self.draft = deepcopy(self.original) if self.original is not None else {}
            self.draft.update(data)
            self.issue = ''
        self._graph_dirty = True
        self.simple.show_issue(self.issue)
        self._set_status('')
        self._update_document()

    def _simple_changed(self) -> None:
        self.dirty = True
        self._set_selection_draft(None)
        self._build_simple()
        if self.pages.currentWidget() is self.graph_scroll:
            self._load_graph()

    def _show_simple(self) -> None:
        if not self.simple_mode:
            return
        self.pages.setCurrentWidget(self.simple)
        self.simple_button.setChecked(True)
        self.graph_button.setChecked(False)
        self._update_buttons()

    def _show_graph(self) -> None:
        if self.simple_mode and self._graph_dirty:
            self._load_graph()
        self.pages.setCurrentWidget(self.graph_scroll)
        self.simple_button.setChecked(False)
        self.graph_button.setChecked(True)
        self._update_buttons()

    def _load_graph(
        self, presentation: Preset | None = None, *, fresh: bool = False
    ) -> None:
        data = presentation if presentation is not None else self.draft or {}
        team_lists = data.get('team_list') or []
        team = team_lists[0] if team_lists and isinstance(team_lists[0], list) else []
        identifiers = [key for key, agent in AGENTS.items() if agent.agent_name in team]
        reason = self.issue
        preview = None
        if data:
            try:
                preview = Preview(data)
            except (
                ValueError,
                TypeError,
                IndexError,
                AttributeError,
                RecursionError,
            ) as exc:
                reason = gt('Simulation unavailable. {reason}').format(reason=exc)
        interval = data.get('abnormal_status_interval', 0)
        edit_signals = detectable_states(
            identifiers, abnormal=isinstance(interval, (int, float)) and interval > 0
        )
        if preview:
            edit_signals.update(
                name for name in preview.signals if name.startswith('自定义-')
            )
        editable = bool(
            data and not self.simple_mode and not self.read_only and preview
        )
        if self.simple_mode and data:
            reason = gt('Edit shared rules and steps in Team and combos.')
        self.graph.load(
            data, team, preview, editable, reason, edit_signals, fresh=fresh
        )
        self._graph_dirty = False

    def _replace_node(self, path: Path, replacement: Preset) -> None:
        if self.draft is None or self.read_only:
            return
        draft = deepcopy(self.draft)
        children(node_at(draft, path[:-1]))[path[-1]] = replacement
        self._apply_advanced(draft, path)

    def _change_branch(self, path: Path, action: str) -> None:
        if self.draft is None or self.read_only:
            return
        draft = deepcopy(self.draft)
        siblings = children(node_at(draft, path[:-1]))
        index = path[-1]
        if action == 'add':
            condition = ConditionDialog(
                '', self.graph.edit_signals, gt('New branch condition'), self.graph
            )
            if not condition.exec():
                return
            flags = {
                name for name in self.graph.edit_signals if name.startswith('自定义-')
            }
            steps = ActionsDialog([], self.graph.team, flags, self.graph)
            if not steps.exec():
                return
            siblings.insert(
                index, {'states': condition.value, 'operations': steps.value}
            )
        elif action == 'remove':
            siblings.pop(index)
            index = min(index, len(siblings) - 1)
        else:
            destination = index - 1 if action == 'up' else index + 1
            siblings.insert(destination, siblings.pop(index))
            index = destination
        self._apply_advanced(draft, (*path[:-1], index))

    def _apply_advanced(self, draft: Preset, path: Path) -> None:
        try:
            validate_preset(draft)
        except ValueError as exc:
            self._set_status(str(exc))
            return
        self.draft = draft
        self.dirty = True
        self._set_selection_draft(None)
        self.graph.selected = path
        self._load_graph()
        self._set_status(gt('Applied to draft.'))
        self._update_document()

    def _set_status(self, text: str) -> None:
        self.status.setText(text)
        self.status.setVisible(bool(text))
        self._update_buttons()

    def _update_document(self) -> None:
        label = self.source or gt('New routine draft')
        if self.dirty:
            label += f' · {gt("Unsaved edits")}'
        if self.read_only:
            label += f' · {gt("Read-only")}'
        if self.simple_mode:
            team = [AGENTS[key].agent_name for key in self.simple.team]
        else:
            teams = self.draft.get('team_list', []) if self.draft else []
            team = teams[0] if teams and isinstance(teams[0], list) else []
        if team:
            label += '  |  ' + '  ·  '.join(
                f'{i} {agent_label(agent)}' for i, agent in enumerate(team, 1)
            )
        self.document_label.setText(
            f'{label}\n{self._source_files}' if self._source_files else label
        )
        self._guarded_activation = self._uses_guarded_steps()
        self._check_touch()
        self._update_buttons()

    def _uses_guarded_steps(self) -> bool:
        if self.simple_mode:
            return any(
                step.condition is not None
                for steps in self.simple.combos.values()
                for step in steps
            )
        if self.draft is None or self.read_only:
            return False

        def has_guard(node: Preset) -> bool:
            return any(
                op.get('op_name') == 'conditional_step'
                for op in node.get('operations', [])
            ) or any(has_guard(item) for item in children(node))

        return any(has_guard(scene) for scene in self.draft.get('scenes', []))

    def _check_touch(self) -> None:
        issue = ''
        if self._touch_mode() and self.draft is not None and not self.read_only:
            try:
                validate_touch_preset(self.draft)
            except ValueError as exc:
                issue = str(exc)
        self._touch_issues = issue
        self.route_issue.setVisible(bool(issue))
        self.route_issue.setText(
            gt('PlayCover activation blocked · View {count} issues').format(
                count=len(issue.splitlines()),
            )
        )

    def _show_touch_issues(self) -> None:
        if self.draft is None:
            return
        dialog = TouchIssuesDialog(self._touch_issues, self.draft, self)
        if dialog.exec() and dialog.value:
            self._show_graph()
            self.graph.navigate_to(dialog.value)
        dialog.deleteLater()

    def _update_buttons(self) -> None:
        available = not self.saving and not self.read_only
        self.save_button.setEnabled(
            available and self.draft is not None and bool(self.name.text().strip())
        )
        self.save_button.setToolTip(
            self.issue
            or (gt('Enter a new preset name.') if not self.name.text().strip() else '')
        )
        can_select = bool(
            available
            and self._selection_draft is not None
            and not self.dirty
            and self._select_preset
            and not self._touch_issues
            and not self._guarded_activation
        )
        self.use_button.setEnabled(can_select)
        selection_help = ''
        if self._guarded_activation:
            selection_help = gt(
                'Auto Battle selection for conditional steps is paused while runtime verification is pending.'
            )
        elif self._touch_issues:
            selection_help = gt(
                'Correct the PlayCover input issues before selecting this preset.'
            )
        elif not can_select:
            selection_help = self._selection_issue or gt(
                'Open a compatible plain preset or save a new copy.'
            )
        self.use_button.setToolTip(selection_help)
        self.simple_button.setEnabled(self.simple_mode and not self.saving)
        self.graph_button.setEnabled(not self.saving)
        self.back_button.setEnabled(not self.saving)

    def _save(self) -> None:
        if self.saving or self.read_only or self.draft is None:
            return
        self.saving = True
        self.setEnabled(False)
        self._set_status(gt('Validating the new preset…'))
        QThreadPool.globalInstance().start(
            SaveJob(
                self.name.text(),
                deepcopy(self.draft),
                self._use_merged_file(),
                self._save_result,
            )
        )

    def _on_saved(self, name: str, error: str, saved: Draft | None) -> None:
        self.saving = False
        self.setEnabled(True)
        if not name:
            self._set_status(error)
            self.name.setFocus()
            return
        self.refresh_presets(name)
        self.preset_saved.emit(name)
        if saved is None:
            self._set_selection_draft(None)
            self._set_status(
                gt('Saved {name}, but reopening failed. {reason}').format(
                    name=name, reason=error
                )
            )
            return
        self._set_selection_draft(saved)
        self.dirty = False
        self._set_status(gt('Validated and saved {name}.').format(name=name))
        self._update_document()
        if self.use_button.isEnabled():
            self.use_button.setFocus()
        else:
            self.open_button.setFocus()

    def _set_selection_draft(self, draft: Draft | None) -> None:
        self._selection_draft = None
        self._selection_issue = ''
        if self.read_only or draft is None or draft.filename != f'{draft.name}.yml':
            return
        try:
            # Share the save path's case, Unicode and variant collision check.
            _check_available(draft.documents[0].parent, draft.name, published=True)
        except ValueError:
            self._selection_issue = gt(
                'This preset name is shared by multiple files. Save a copy with a unique name.'
            )
        except OSError as exc:
            self._selection_issue = str(exc)
        else:
            self._selection_draft = draft

    def _use_saved(self) -> None:
        draft = self._selection_draft
        if (
            draft is None
            or not self.use_button.isEnabled()
            or self._select_preset is None
            or self._uses_guarded_steps()
        ):
            return
        try:
            if self._touch_mode():
                validate_touch_preset(draft)
        except ValueError as exc:
            self._check_touch()
            self._set_status(str(exc))
            return
        try:
            draft.check_source()
        except (ValueError, OSError):
            self._set_selection_draft(None)
            self._set_status(
                gt('The saved preset changed. Reopen it before selecting it.')
            )
            return

        self._set_selection_draft(draft)
        if self._selection_draft is None:
            self._set_status(self._selection_issue)
            return
        try:
            self._select_preset(draft.name, draft)
        except (ValueError, OSError) as exc:
            self._set_status(str(exc))
            return
        self.preset_selected.emit()
