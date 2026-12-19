"""Verify the native editor against isolated presets, without running battle inputs."""

from __future__ import annotations

import os
import shutil
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import yaml
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, Qt, QTimer
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit
from qfluentwidgets import PushButton, Theme, qconfig, setTheme

from one_dragon.utils import i18_utils, os_utils
from one_dragon.utils.i18_utils import get_default_lang, update_default_lang
from zzz_od.application.battle_assistant.combo_editor.capabilities import ComboStep
from zzz_od.application.battle_assistant.combo_editor.model import (
    Rule,
    Step,
    compile_preset,
)
from zzz_od.application.battle_assistant.combo_editor.rules import compile_rules
from zzz_od.application.battle_assistant.combo_editor.storage import load_draft
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.gui.view.battle_assistant.battle_assistant_interface import (
    BattleAssistantInterface,
)
from zzz_od.gui.view.battle_assistant.combo_editor.dialogs import (
    NameDialog,
    RuleDialog,
    StepDialog,
)
from zzz_od.gui.view.battle_assistant.combo_editor.graph_page import ObservationDialog
from zzz_od.gui.view.battle_assistant.combo_editor.page import (
    ComboEditorPage,
    SourceDialog,
)
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    action_label,
    action_spans,
    action_timing,
    agent_label,
    choice_index,
    node_at,
    rule_label,
    section_label,
    signal_label,
)
from zzz_od.gui.view.battle_assistant.combo_editor.rule_dialogs import (
    ActionsDialog,
    ConditionDialog,
    OperationDialog,
    TermDialog,
)
from zzz_od.gui.view.battle_assistant.combo_editor.touch_dialog import (
    TouchIssuesDialog,
    describe_touch_issues,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from PySide6.QtWidgets import QWidget

    from zzz_od.context.zzz_context import ZContext

ROOT = Path(__file__).resolve().parents[1]
PRESET = 'Remielle M2 - Phoenix - Velina'


@pytest.fixture(scope='session')
def qt_app() -> Iterator[QApplication]:
    existing = QApplication.instance()
    app = existing or QApplication([])
    previous_language = get_default_lang()
    previous_theme = qconfig.theme
    update_default_lang('en')
    setTheme(Theme.LIGHT, save=False)
    yield app
    update_default_lang(previous_language)
    setTheme(previous_theme, save=False)
    if existing is None:
        for widget in app.topLevelWidgets():
            if widget.parentWidget() is None:
                widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.shutdown()


@pytest.fixture
def editor(
    qt_app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ComboEditorPage]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    monkeypatch.setattr(i18_utils, '_gt', {})
    catalogs = 'assets/text/output'
    shutil.copytree(ROOT / catalogs, tmp_path / catalogs)
    directory = tmp_path / 'config' / 'auto_battle'
    directory.mkdir(parents=True)
    for suffix in ('.sample.yml', '.merged.yml'):
        name = PRESET + suffix
        shutil.copyfile(ROOT / 'config' / 'auto_battle' / name, directory / name)
    page = ComboEditorPage()
    page.resize(1240, 930)
    page.show()
    qt_app.processEvents()
    yield page
    dispose_widget(page)


def dispose_widget(widget: QWidget) -> None:
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)


def key(widget: QWidget, stroke: Qt.Key = Qt.Key.Key_Space) -> None:
    widget.setFocus()
    QTest.keyClick(widget, stroke)


def press(page: QWidget, label: str) -> None:
    control = next(
        item
        for item in page.findChildren(PushButton)
        if item.isVisible() and item.text() == label
    )
    assert control.isEnabled()
    key(control)


def modal(action: Callable[[], None], manipulate: Callable[[QWidget], None]) -> None:
    errors = []

    def handle() -> None:
        dialog = QApplication.activeModalWidget()
        try:
            assert dialog is not None
            manipulate(dialog)
        except BaseException as exc:
            errors.append(exc)
            if dialog is not None:
                dialog.reject()

    QTimer.singleShot(0, handle)
    action()
    if errors:
        raise errors[0]


def named(dialog: NameDialog) -> None:
    QTest.keyClicks(dialog.name, 'Assist combo')
    key(dialog.apply)


def create_shared_routine(page: ComboEditorPage) -> None:
    key(page.simple.slots[0], Qt.Key.Key_R)
    key(page.simple.slots[1], Qt.Key.Key_P)
    # Type-ahead cycles agents with the same first letter.
    while page.simple.slots[1].currentData() != 'phoenix':
        key(page.simple.slots[1], Qt.Key.Key_P)
    while page.simple.slots[0].currentData() != 'remielle':
        key(page.simple.slots[0], Qt.Key.Key_R)
    modal(lambda: press(page.simple, 'New combo'), named)

    def add_assist(dialog: StepDialog) -> None:
        for _ in range(3):
            key(dialog.action, Qt.Key.Key_Down)
        assert dialog.action.currentData() == 'quick_assist'
        assert not dialog.condition.isEnabled()
        assert 'skip' in dialog.guard_note.text()
        key(dialog.apply)

    def add_basic(dialog: StepDialog) -> None:
        assert dialog.condition.isEnabled()
        key(dialog.apply)

    modal(lambda: press(page.simple, 'Add step'), add_assist)
    modal(lambda: press(page.simple, 'Add step'), add_basic)

    def add_rule(dialog: RuleDialog) -> None:
        key(dialog.apply)

    modal(lambda: press(page.simple, 'Add rule'), add_rule)
    modal(lambda: press(page.simple, 'Add rule'), add_rule)
    assert page.draft is not None


def test_create_and_edit_shared_routine_with_keyboard(
    editor: ComboEditorPage, tmp_path: Path
) -> None:
    editor.name.setFocus()
    QTest.keyClicks(editor.name, 'Keyboard draft')
    assert not editor.save_button.isEnabled()
    create_shared_routine(editor)
    assert editor.save_button.isEnabled()

    def hold(dialog: StepDialog) -> None:
        key(dialog.hold)
        assert dialog.duration.isEnabled()
        dialog.duration.setFocus()
        QTest.keyClick(
            dialog.duration, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier
        )
        QTest.keyClicks(
            dialog.duration, f'1{dialog.duration.locale().decimalPoint()}25'
        )
        key(dialog.apply)

    editor.simple.steps_view.setCurrentRow(1)
    modal(lambda: press(editor.simple, 'Edit'), hold)
    assert editor.draft is not None
    for rule in editor.draft['scenes'][0]['handlers']:
        for branch in rule['sub_handlers']:
            assert branch['operations'][-1]['press'] == 1.25
    assert editor.simple.steps_view.currentRow() == 1

    key(editor.save_button)
    assert editor.saving
    wait_save(editor)
    assert (tmp_path / 'config' / 'auto_battle' / 'Keyboard draft.yml').exists(), (
        editor.status.text()
    )
    assert editor.open_preset('Keyboard draft')
    assert editor.simple.combos['Assist combo'][1].seconds == 1.25
    assert not editor.use_button.isEnabled()


@pytest.mark.parametrize('blocked', [False, True])
def test_routine_restore_preserves_signal_state(
    editor: ComboEditorPage, blocked: bool
) -> None:
    routine = editor.simple
    metadata = routine.metadata()
    metadata['routine']['slots'] = ['remielle', '', '']
    changes = QSignalSpy(routine.changed)
    routine.blockSignals(blocked)
    routine.restore(metadata)

    assert routine.signalsBlocked() is blocked
    assert changes.count() == int(not blocked)
    assert routine.metadata() == metadata

    invalid = deepcopy(metadata)
    invalid['routine']['slots'][1] = 'unregistered-agent'
    with pytest.raises(ValueError, match='unavailable agent'):
        routine.restore(invalid)
    assert routine.signalsBlocked() is blocked
    assert changes.count() == int(not blocked)


def wait_save(page: ComboEditorPage) -> None:
    if page.saving:
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        page._save_result.done.connect(loop.quit)
        timer.start(20_000)
        loop.exec()
        page._save_result.done.disconnect(loop.quit)
    assert not page.saving, page.status.text()


def open_remielle(page: ComboEditorPage) -> None:
    index = choice_index(page.preset_choice, PRESET)
    assert index >= 0
    key(page.preset_choice, Qt.Key.Key_Home)
    for _ in range(index):
        key(page.preset_choice, Qt.Key.Key_Down)
    key(page.open_button)
    assert page.source == PRESET
    assert page.graph.group == (2, 0)
    assert page.graph.preview is not None
    assert not page.read_only


def edit_first_wait(page: ComboEditorPage, duration: float) -> None:
    def update(dialog: ActionsDialog) -> None:
        key(dialog.actions, Qt.Key.Key_Down)

        def set_wait(action: OperationDialog) -> None:
            assert action.action.currentData() == '等待秒数'
            action.duration.setFocus()
            QTest.keyClick(
                action.duration, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier
            )
            QTest.keyClicks(
                action.duration,
                str(duration).replace('.', action.duration.locale().decimalPoint()),
            )
            key(action.apply)

        modal(lambda: press(dialog, 'Edit'), set_wait)
        key(dialog.apply)

    modal(lambda: key(page.graph.edit_actions), update)


def test_real_preset_edit_trace_save_and_reopen(editor: ComboEditorPage) -> None:
    open_remielle(editor)
    original = deepcopy(editor.draft)
    key(editor.graph.step)
    assert editor.graph.result.path == (2, 0, 0)
    assert 'attempted inputs' in editor.graph.trace_detail.text()
    assert 'Hold Basic Attack · 2 s' in editor.graph.operations.text()
    assert 'Hold Special Attack · 1 s' in editor.graph.operations.text()
    assert 'Hold Basic Attack · 2 s' in editor.graph.trace_detail.text()
    assert '999999' not in editor.graph.trace_detail.text()
    assert '999999' not in editor.graph.condition.text()

    def inspect_timing(dialog: QWidget) -> None:
        text = dialog.findChild(QPlainTextEdit, 'technical-details-text').toPlainText()
        assert '999999' in text
        assert 'Press Basic Attack' in text
        assert 'Wait · 0.5 s' in text
        key(dialog, Qt.Key.Key_Escape)

    modal(lambda: key(editor.graph.rule_technical), inspect_timing)
    key(editor.graph.canvas, Qt.Key.Key_Down)
    assert editor.graph.selected == (2, 0, 1)
    key(editor.graph.canvas, Qt.Key.Key_Up)
    edit_first_wait(editor, 0.7)
    assert editor.graph.selected == (2, 0, 0)
    assert editor.draft is not None
    edited = node_at(editor.draft, (2, 0, 0))
    assert edited['operations'][1]['seconds'] == 0.7
    assert (
        editor.graph.canvas._buttons[0, True]
        .toolTip()
        .startswith('Hold Basic Attack · 2.2 s')
    )
    assert 'Hold Basic Attack · 2.2 s' in editor.graph.operations.text()
    key(editor.graph.step)
    assert 'Hold Basic Attack · 2.2 s' in editor.graph.trace_detail.text()
    assert load_draft(PRESET) == original

    editor.name.setText('Remielle offline copy')
    key(editor.save_button)
    wait_save(editor)
    assert 'Validated and saved' in editor.status.text()
    assert not editor.use_button.isEnabled()
    assert editor.open_preset('Remielle offline copy')
    assert node_at(editor.draft, (2, 0, 0))['operations'][1]['seconds'] == 0.7
    assert not editor.use_button.isEnabled()


def test_source_change_keeps_unsaved_draft(
    editor: ComboEditorPage, tmp_path: Path
) -> None:
    open_remielle(editor)
    edit_first_wait(editor, 0.8)
    changed = deepcopy(editor.draft)
    source = tmp_path / 'config' / 'auto_battle' / f'{PRESET}.sample.yml'
    with source.open('a', encoding='utf-8') as file:
        file.write('\n# Changed since the editor opened\n')

    editor.name.setText('Blocked copy')
    key(editor.save_button)
    wait_save(editor)
    assert 'source changed' in editor.status.text().lower()
    assert editor.dirty
    assert editor.draft == changed
    assert not (source.parent / 'Blocked copy.yml').exists()
    assert not editor.use_button.isEnabled()


def test_section_navigation_and_new_event_batch(editor: ComboEditorPage) -> None:
    open_remielle(editor)
    key(editor.graph.section, Qt.Key.Key_Home)
    assert editor.graph.group == (0,)
    key(editor.graph.canvas, Qt.Key.Key_Right)
    key(editor.graph.canvas, Qt.Key.Key_Return)
    assert editor.graph.group == (0, 0)
    key(editor.graph.up)
    assert editor.graph.group == (0,)
    key(editor.graph.prompt, Qt.Key.Key_Down)
    key(editor.graph.prompt_event)
    key(editor.graph.scan, Qt.Key.Key_Down)
    key(editor.graph.step)
    assert editor.graph.result.path == (1, 0)
    assert 'New events: Quick Assist prompt' in editor.graph.trace_detail.text()
    assert not editor.graph.prompt_event.isChecked()
    assert editor.graph.scan.currentData() is False

    snapshot = deepcopy(editor.draft)
    modal(
        lambda: key(editor.graph.edit_condition),
        lambda dialog: key(dialog, Qt.Key.Key_Escape),
    )
    assert editor.draft == snapshot
    assert not editor.dirty


def test_native_condition_apply_and_branch_reorder(editor: ComboEditorPage) -> None:
    open_remielle(editor)
    original = deepcopy(editor.draft)
    branch = (2, 0, 0)

    def edit_condition(dialog: ConditionDialog) -> None:
        key(dialog.tree, Qt.Key.Key_Down)

        def choose_agent(term: TermDialog) -> None:
            index = choice_index(term.signal, '前台-菲欧妮')
            assert index >= 0
            term.signal.setCurrentIndex(index)
            key(term.apply)

        modal(lambda: press(dialog, 'Edit check'), choose_agent)
        key(dialog.apply)

    modal(lambda: key(editor.graph.edit_condition), edit_condition)
    assert '前台-菲欧妮' in node_at(editor.draft, branch)['states']
    assert (
        node_at(editor.draft, branch)['operations']
        == node_at(original, branch)['operations']
    )
    assert 'Phoenix on field' in editor.graph.condition.text()
    press(editor.graph.branch_controls, 'Move branch down')
    moved = (2, 0, 1)
    assert editor.graph.selected == moved
    assert '前台-菲欧妮' in node_at(editor.draft, moved)['states']
    press(editor.graph.branch_controls, 'Move branch up')
    assert editor.graph.selected == branch
    assert '前台-菲欧妮' in node_at(editor.draft, branch)['states']


def test_velina_rule_cards_show_distinct_checks_and_actions(
    editor: ComboEditorPage,
) -> None:
    open_remielle(editor)
    buttons = editor.graph.canvas._buttons

    def body(index: int, output: bool) -> str:
        label = buttons[index, output].findChildren(QLabel)[1]
        assert label.wordWrap()
        assert label.height() >= label.heightForWidth(label.width())
        return label.text()

    assert 'Flag “开场-维琳娜EX完成” · not set' in body(1, False)
    assert 'Quick Assist prompt' in body(2, False)
    assert 'Quick Assist prompt' not in body(3, False)
    assert 'Hold Special Attack · 1.5 s' in body(1, True)
    assert 'Quick Assist' in body(1, True)
    assert 'Wait · 0.2 s' in body(3, True)


def test_hold_summary_preserves_interrupted_or_nonstandard_timing() -> None:
    down = {'op_name': '按键-普通攻击-按下'}
    wait = {'op_name': '等待秒数', 'seconds': 0.5}
    release = {'op_name': '按键-普通攻击-松开'}
    standalone = {'op_name': '按键-切换角色-下一个'}
    operations = [standalone, down, wait, down, wait, release]
    assert [span.label for span in action_spans(operations)] == [
        'Switch to next',
        'Hold Basic Attack · 1 s',
    ]
    changed = [standalone, down, wait, standalone, wait, release]
    assert len(action_spans(changed)) == len(changed)
    changed[3] = {**down, 'post_delay': 0.1}
    assert len(action_spans(changed)) == len(changed)


def test_narrow_window_graph_and_trace(editor: ComboEditorPage) -> None:
    open_remielle(editor)
    editor.resize(520, 660)
    QApplication.processEvents()
    assert editor.size().width() == 520
    assert editor.graph.split.orientation() == Qt.Orientation.Vertical
    assert editor.graph_scroll.horizontalScrollBar().maximum() == 0
    assert editor.graph.canvas.horizontalScrollBar().maximum() == 0
    assert editor.graph_scroll.verticalScrollBar().maximum() > 0
    assert editor.graph.sim_toggle.isVisible()
    assert not editor.graph.legend.isVisible()
    assert not editor.graph.front.isVisible()
    key(editor.graph.sim_toggle)
    assert editor.graph.front.isVisible()
    key(editor.graph.sim_toggle)
    key(editor.graph.step)
    assert editor.graph.trace.count() == 1
    key(editor.graph.canvas, Qt.Key.Key_Down)
    key(editor.graph.canvas, Qt.Key.Key_Down)
    key(editor.graph.canvas, Qt.Key.Key_Left)
    item = editor.graph.canvas._buttons[2, False].graphicsProxyWidget()
    corner = editor.graph.canvas.mapFromScene(item.sceneBoundingRect().bottomRight())
    visible = editor.graph.canvas.viewport().mapTo(
        editor.graph_scroll.viewport(), corner
    )
    assert visible.y() <= editor.graph_scroll.viewport().height()
    key(editor.graph.reset)
    assert editor.graph.trace.count() == 0


def test_guard_deadline_timeout_and_skip(editor: ComboEditorPage) -> None:
    editor._touch_mode = lambda: True
    create_shared_routine(editor)

    def configure(dialog: StepDialog) -> None:
        key(dialog.action, Qt.Key.Key_Down)
        assert dialog.action.currentData() == 'special'
        key(dialog.condition, Qt.Key.Key_End)
        key(dialog.on_false, Qt.Key.Key_Down)
        assert dialog.timeout.isEnabled()
        key(dialog.apply)
        assert 'above zero' in dialog.issue.text()
        assert dialog.focusWidget() in (dialog.timeout, dialog.timeout.lineEdit())
        dialog.timeout.setValue(6)
        key(dialog.apply)
        assert dialog.isVisible()
        dialog.timeout.setValue(0.6)
        key(dialog.apply)

    modal(lambda: press(editor.simple, 'Add step'), configure)
    assert editor.simple.steps[2].timeout_seconds == 0.6
    key(editor.graph_button)
    key(editor.graph.front, Qt.Key.Key_Down)
    key(editor.graph.step)
    assert 'Timed out after 0.6 s' in editor.graph.trace_detail.text()
    assert 'Skipped Special Attack' in editor.graph.trace_detail.text()

    editor.name.setText('Condition deadline')
    key(editor.save_button)
    wait_save(editor)
    assert 'Validated and saved' in editor.status.text()
    assert editor.open_preset('Condition deadline')
    assert editor.simple.steps[2].on_false == 'wait'
    assert not editor.use_button.isEnabled()
    assert 'Correct the PlayCover input issues' in editor.use_button.toolTip()
    assert 'Quick Assist' in editor._touch_issues

    def skip(dialog: StepDialog) -> None:
        key(dialog.on_false, Qt.Key.Key_Up)
        assert not dialog.timeout.isEnabled()
        key(dialog.apply)

    editor.simple.steps_view.setCurrentRow(2)
    modal(lambda: press(editor.simple, 'Edit'), skip)
    assert editor.simple.steps[2].timeout_seconds is None
    key(editor.graph_button)
    key(editor.graph.step)
    assert 'Skipped Special Attack. No recent' in editor.graph.trace_detail.text()
    assert not editor.use_button.isEnabled()


def test_unresolved_team_member_stays_read_only(
    editor: ComboEditorPage, tmp_path: Path
) -> None:
    data = compile_preset(
        ['remielle'], {'Basic': [Step('basic')]}, [Rule('remielle', 'Basic')]
    )
    data['team_list'][0].append('挽昼')
    source = tmp_path / 'config' / 'auto_battle' / 'Unresolved team.yml'
    source.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
    assert editor.open_preset('Unresolved team')
    assert editor.read_only
    assert 'team_list[1][2]' in editor.status.text()
    assert '挽昼' in editor.document_label.text()
    assert editor.draft['team_list'][0] == ['蕾米埃尔', '挽昼']
    editor.name.setText('Blocked unresolved copy')
    assert not editor.save_button.isEnabled()
    assert not editor.use_button.isEnabled()


def test_divergent_variant_requires_selection(
    editor: ComboEditorPage, tmp_path: Path
) -> None:
    directory = tmp_path / 'config' / 'auto_battle'
    for action, suffix in [('basic', '.sample.yml'), ('special', '.merged.yml')]:
        data = compile_preset(
            ['remielle'], {'Combo': [Step(action)]}, [Rule('remielle', 'Combo')]
        )
        (directory / f'Divergent{suffix}').write_text(
            yaml.safe_dump(data, allow_unicode=True), encoding='utf-8'
        )

    def choose_source(dialog: SourceDialog) -> None:
        assert dialog.file.count() == 2
        assert dialog.file.currentData() == 'source'
        key(dialog.apply)

    modal(lambda: editor.open_preset('Divergent'), choose_source)
    assert editor.source == 'Divergent'
    assert 'Editing Divergent.sample.yml' in editor.document_label.text()
    assert 'Active file: Divergent.merged.yml' in editor.document_label.text()
    assert (
        editor.draft['scenes'][0]['handlers'][0]['operations'][0]['op_name']
        == '按键-普通攻击'
    )
    assert not editor.use_button.isEnabled()


@pytest.mark.parametrize('merged', [False, True])
def test_battle_assistant_selects_only_verified_touch_safe_copy(
    editor: ComboEditorPage,
    qt_app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    merged: bool,
) -> None:
    ctx = cast(
        'ZContext',
        SimpleNamespace(
            run_context=SimpleNamespace(run_status_text='Idle'),
            key_start_running='f9',
            key_stop_running='f10',
            is_playcover_touch_ui=True,
            battle_assistant_config=SimpleNamespace(
                auto_battle_config=PRESET, use_merged_file=merged
            ),
        ),
    )
    battle = ctx.auto_battle_context = AutoBattleContext(ctx)
    monkeypatch.setattr(battle.dodge_context, 'init_auto_op', lambda auto_op: None)
    interface = BattleAssistantInterface(ctx)
    interface._init_layout()
    interface.resize(1160, 860)
    interface.show()
    qt_app.processEvents()
    try:
        press(interface, 'Combo Editor')
        page = interface.combo_editor
        assert page is not None
        assert interface.battle_pages.currentWidget() is page
        page.preset_choice.setCurrentIndex(choice_index(page.preset_choice, PRESET))
        key(page.open_button)
        assert page._touch_issues
        assert len(page._touch_issues.splitlines()) >= 16

        issues = describe_touch_issues(page._touch_issues, page.draft)
        paths = {issue.path: index for index, issue in enumerate(issues)}
        assert len(paths) == 16

        def open_issue(dialog: TouchIssuesDialog, index: int) -> None:
            assert dialog.rules.count() == len(page._touch_issues.splitlines())
            assert 'Chain Attack left' in dialog.rules.item(0).text()
            assert 'scenes[' not in dialog.rules.item(0).text()
            assert '按键' not in dialog.rules.item(0).text()
            if index == next(iter(paths.values())):
                key(dialog.group, Qt.Key.Key_Down)
                assert 0 < dialog.rules.count() < len(issues)
                key(dialog.group, Qt.Key.Key_Home)

                def technical(raw_dialog: QWidget) -> None:
                    text = raw_dialog.findChild(
                        QPlainTextEdit, 'technical-details-text'
                    )
                    assert text.toPlainText() == page._touch_issues
                    key(raw_dialog, Qt.Key.Key_Escape)

                modal(lambda: key(dialog.technical), technical)
            key(dialog.rules, Qt.Key.Key_Home)
            for _ in range(index):
                key(dialog.rules, Qt.Key.Key_Down)
            key(dialog.apply)

        for path, index in paths.items():
            modal(
                lambda: key(page.route_issue),
                lambda dialog, row=index: open_issue(dialog, row),
            )
            assert page.graph.group == path[:-1]
            assert page.graph.selected == path
        assert page.graph.editable
        assert not page.use_button.isEnabled()
        assert ctx.battle_assistant_config.auto_battle_config == PRESET

        key(page.back_button)
        press(interface, 'Combo Editor')
        assert interface.combo_editor is page
        press(page, 'New routine')
        assert page.preset_choice.currentData() is None
        assert not page.open_button.isEnabled()
        assert 'New routine draft' in page.document_label.text()
        create_shared_routine(page)
        page.simple.steps_view.setCurrentRow(0)
        press(page.simple, 'Remove')

        def add_guarded_special(dialog: StepDialog) -> None:
            key(dialog.action, Qt.Key.Key_Down)
            assert dialog.action.currentData() == 'special'
            dialog.condition.setCurrentIndex(
                choice_index(dialog.condition, 'special_ready')
            )
            key(dialog.apply)

        modal(lambda: press(page.simple, 'Add step'), add_guarded_special)
        assert page.simple.steps[1].condition == 'special_ready'
        assert not page._touch_issues
        page.name.setText('Touch-safe page selection')
        key(page.save_button)
        wait_save(page)
        assert page.use_button.isEnabled()
        key(page.use_button)
        assert (
            ctx.battle_assistant_config.auto_battle_config
            == 'Touch-safe page selection'
        )
        assert interface.config_opt.getValue() == 'Touch-safe page selection'
        assert interface.battle_pages.currentWidget() is interface.battle_page
        assert battle.auto_op is None and battle._verified_selection is not None
        saved = load_draft('Touch-safe page selection', use_merged_file=merged)
        battle.init_auto_op('Touch-safe page selection')
        operator = battle.auto_op
        assert operator is not None and not operator.is_running
        assert operator.get_template_name() == 'Touch-safe page selection'
        assert [scene.original_data for scene in operator.scenes] == saved['scenes']
        assert battle._verified_selection is None

        press(interface, 'Combo Editor')
        page.name.setText('Changed after save')
        key(page.save_button)
        wait_save(page)
        modified = tmp_path / 'config' / 'auto_battle' / 'Changed after save.yml'
        modified.write_bytes(modified.read_bytes() + b'\n# Changed after save\n')
        key(page.use_button)
        assert 'saved preset changed' in page.status.text().lower()
        assert (
            ctx.battle_assistant_config.auto_battle_config
            == 'Touch-safe page selection'
        )
        assert interface.battle_pages.currentWidget() is page
    finally:
        for operator in list(battle.state_record_service.op_list):
            operator.dispose()
        dispose_widget(interface)


@pytest.mark.parametrize('merged', [False, True])
@pytest.mark.parametrize('condition', [None, 'special_ready', 'quick_assist_prompt'])
def test_saved_simple_routine_reopens_clean(
    editor: ComboEditorPage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    merged: bool,
    condition: str | None,
) -> None:
    name = 'Saved simple routine'
    keyboard_only = condition == 'quick_assist_prompt'
    steps = [
        ComboStep('basic'),
        ComboStep('quick_assist' if keyboard_only else 'special', condition=condition),
    ]
    rule = Rule('remielle', 'Opener')
    metadata = {
        'version': 1,
        'routine': {
            'slots': ['remielle', '', ''],
            'combos': {'Opener': [asdict(step) for step in steps]},
            'rules': [asdict(rule)],
        },
    }
    expected = compile_rules(['remielle'], {'Opener': steps}, [rule])
    expected['combo_editor'] = metadata
    editor.simple.restore(metadata)
    editor.name.setText(name)
    key(editor.save_button)
    wait_save(editor)
    path = tmp_path / 'config' / 'auto_battle' / f'{name}.yml'
    content = path.read_bytes()
    assert yaml.safe_load(content) == expected

    ctx = cast(
        'ZContext',
        SimpleNamespace(
            run_context=SimpleNamespace(run_status_text='Idle'),
            key_start_running='f9',
            key_stop_running='f10',
            is_playcover_touch_ui=not keyboard_only,
            battle_assistant_config=SimpleNamespace(
                auto_battle_config=PRESET, use_merged_file=merged
            ),
        ),
    )
    battle = ctx.auto_battle_context = AutoBattleContext(ctx)
    monkeypatch.setattr(battle.dodge_context, 'init_auto_op', lambda auto_op: None)
    interface = BattleAssistantInterface(ctx)
    interface._init_layout()
    interface.resize(1240, 930)
    interface.show()
    QApplication.processEvents()
    try:
        press(interface, 'Combo Editor')
        page = interface.combo_editor
        assert page is not None and page is not editor
        changes = QSignalSpy(page.simple.changed)

        def reopen() -> None:
            page.preset_choice.setCurrentIndex(choice_index(page.preset_choice, name))
            key(page.open_button)
            assert page.source == name and page.simple_mode and not page.read_only
            assert not page.dirty and 'Unsaved edits' not in page.document_label.text()
            assert changes.count() == 0
            assert page.simple.metadata() == metadata
            assert page.draft == expected
            assert page.use_button.isEnabled(), page.use_button.toolTip()

        reopen()
        assert ctx.battle_assistant_config.auto_battle_config == PRESET
        assert battle.auto_op is None
        key(page.use_button)
        assert ctx.battle_assistant_config.auto_battle_config == name
        assert interface.battle_pages.currentWidget() is interface.battle_page
        assert battle.auto_op is None
        assert battle._verified_selection is not None
        battle.init_auto_op(name)
        operator = battle.auto_op
        assert operator is not None and not operator.is_running
        assert operator.get_template_name() == name
        assert operator.team_list == expected['team_list']
        assert [scene.original_data for scene in operator.scenes] == expected['scenes']
        assert battle._verified_selection is None
        press(interface, 'Combo Editor')
        reopen()

        def edit_basic(dialog: StepDialog) -> None:
            key(dialog.hold)
            dialog.duration.setValue(0.8)
            key(dialog.apply)

        page.simple.steps_view.setCurrentRow(0)
        modal(lambda: press(page.simple, 'Edit'), edit_basic)
        assert page.simple.steps[0].seconds == 0.8
        assert changes.count() == 1
        assert page.dirty and not page.use_button.isEnabled()
        assert path.read_bytes() == content
    finally:
        for operator in list(battle.state_record_service.op_list):
            operator.dispose()
        dispose_widget(interface)


@pytest.mark.parametrize('merged', [False, True])
def test_use_saved_preset_from_fresh_editor(
    editor: ComboEditorPage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    merged: bool,
) -> None:
    directory = tmp_path / 'config' / 'auto_battle'
    expected = compile_preset(
        ['remielle'], {'Hit': [Step('basic', 0.7)]}, [Rule('remielle', 'Hit')]
    )
    (directory / 'Source.yml').write_text(
        yaml.safe_dump(expected, allow_unicode=True), encoding='utf-8'
    )
    assert editor.open_preset('Source')
    editor.name.setText('Saved routine')
    key(editor.save_button)
    wait_save(editor)
    assert 'Validated and saved' in editor.status.text()
    names_before = set(directory.iterdir())

    ctx = cast(
        'ZContext',
        SimpleNamespace(
            run_context=SimpleNamespace(run_status_text='Idle'),
            key_start_running='f9',
            key_stop_running='f10',
            is_playcover_touch_ui=True,
            battle_assistant_config=SimpleNamespace(
                auto_battle_config=PRESET, use_merged_file=merged
            ),
        ),
    )
    battle = ctx.auto_battle_context = AutoBattleContext(ctx)
    for detector in (battle.dodge_context, battle.target_context):
        monkeypatch.setattr(detector, 'init_auto_op', lambda auto_op: None)
    interface = BattleAssistantInterface(ctx)
    interface._init_layout()
    interface.show()
    QApplication.processEvents()
    try:
        press(interface, 'Combo Editor')
        page = interface.combo_editor
        assert page is not None and page is not editor
        page.refresh_presets('Saved routine')
        key(page.open_button)
        assert page.source == 'Saved routine'
        assert page.use_button.isEnabled()
        assert ctx.battle_assistant_config.auto_battle_config == PRESET
        assert battle.auto_op is None

        key(page.use_button)
        assert ctx.battle_assistant_config.auto_battle_config == 'Saved routine'
        assert interface.config_opt.getValue() == 'Saved routine'
        assert battle.auto_op is None

        ctx.battle_assistant_config.use_merged_file = not merged
        with pytest.raises(ValueError, match='mode changed'):
            battle.init_auto_op('Saved routine')
        assert battle.auto_op is None
        ctx.battle_assistant_config.use_merged_file = merged
        saved_path = directory / 'Saved routine.yml'
        content = saved_path.read_bytes()
        saved_path.write_bytes(content + b'\n# Changed after selection\n')
        with pytest.raises(ValueError, match='source changed'):
            battle.init_auto_op('Saved routine')
        assert battle.auto_op is None
        saved_path.write_bytes(content)
        battle.init_auto_op('Saved routine')
        operator = battle.auto_op
        assert operator is not None and not operator.is_running
        assert operator.get_template_name() == 'Saved routine'
        assert [scene.original_data for scene in operator.scenes] == expected['scenes']
        assert set(directory.iterdir()) == names_before

        press(interface, 'Combo Editor')
        assert not page.open_preset('Missing preset')
        assert 'Cannot open Missing preset' in page.status.text()
        assert page.source == 'Saved routine'
        assert not page.use_button.isEnabled()
        assert ctx.battle_assistant_config.auto_battle_config == 'Saved routine'
        assert page.open_preset('Saved routine')
        assert page.use_button.isEnabled()

        def edit_hold(dialog: ActionsDialog) -> None:
            def change_duration(action: OperationDialog) -> None:
                action.duration.setValue(0.8)
                key(action.apply)

            modal(lambda: press(dialog, 'Edit'), change_duration)
            key(dialog.apply)

        modal(lambda: key(page.graph.edit_actions), edit_hold)
        assert page.dirty
        assert not page.use_button.isEnabled()
        assert ctx.battle_assistant_config.auto_battle_config == 'Saved routine'
        assert load_draft('Saved routine') == expected

    finally:
        for operator in list(battle.state_record_service.op_list):
            operator.dispose()
        dispose_widget(interface)


@pytest.mark.parametrize(
    'variant',
    [
        'sample',
        'merged',
        'conflict',
        'collision',
        'unsafe-guard',
        'invalid-guard',
        'read-only',
    ],
)
def test_reopening_keeps_ineligible_presets_unselectable(
    editor: ComboEditorPage,
    tmp_path: Path,
    variant: str,
) -> None:
    selected: list[str] = []
    page = ComboEditorPage(
        touch_mode=lambda: True,
        select_preset=lambda name, draft: selected.append(name),
    )
    directory = tmp_path / 'config' / 'auto_battle'
    steps = [Step('basic')]
    if variant == 'unsafe-guard':
        steps.append(Step('quick_assist', condition='quick_assist_prompt'))
    if variant == 'invalid-guard':
        steps.append(Step('special', condition='special_ready'))
    data = compile_rules(['remielle'], {'Hit': steps}, [Rule('remielle', 'Hit')])
    if variant == 'read-only':
        data['combo_editor'] = {'version': 999}
    elif variant == 'invalid-guard':
        data['scenes'][0]['handlers'][0]['operations'][1]['data'][1] = 'invalid'
    content = yaml.safe_dump(data, allow_unicode=True)
    suffix = f'.{variant}' if variant in ('sample', 'merged') else ''
    (directory / f'Choice{suffix}.yml').write_text(content, encoding='utf-8')
    if variant == 'conflict':
        alternate = deepcopy(data)
        alternate['scenes'][0]['handlers'][0]['operations'][0]['op_name'] = (
            '按键-特殊攻击'
        )
        (directory / 'Choice.merged.yml').write_text(
            yaml.safe_dump(alternate, allow_unicode=True), encoding='utf-8'
        )
    elif variant == 'collision':
        (directory / 'Ｃｈｏｉｃｅ.sample.yml').write_text(content, encoding='utf-8')
    try:
        page.show()
        if variant == 'conflict':
            modal(lambda: page.open_preset('Choice'), lambda dialog: key(dialog.apply))
        else:
            assert page.open_preset('Choice')
        assert not page.use_button.isEnabled()
        assert not selected
        if variant == 'unsafe-guard':
            assert not page.read_only
            assert 'Correct the PlayCover input issues' in page.use_button.toolTip()
            assert 'Quick Assist' in page._touch_issues
        elif variant in ('read-only', 'invalid-guard'):
            assert page.read_only
        elif variant == 'collision':
            assert 'unique name' in page.use_button.toolTip()
    finally:
        dispose_widget(page)


@pytest.mark.parametrize('change', ['bytes', 'shadow', 'collision', 'deleted'])
def test_reopened_preset_rechecks_disk_before_selection(
    editor: ComboEditorPage,
    tmp_path: Path,
    change: str,
) -> None:
    selected = []
    page = ComboEditorPage(select_preset=lambda name, draft: selected.append(name))
    directory = tmp_path / 'config' / 'auto_battle'
    data = compile_preset(
        ['remielle'], {'Hit': [Step('basic')]}, [Rule('remielle', 'Hit')]
    )
    content = yaml.safe_dump(data, allow_unicode=True)
    path = directory / 'Choice.yml'
    path.write_text(content, encoding='utf-8')
    try:
        assert page.open_preset('Choice')
        assert page.use_button.isEnabled()
        if change == 'deleted':
            path.unlink()
        elif change == 'shadow':
            (directory / 'Choice.merged.yml').write_text(content, encoding='utf-8')
        elif change == 'collision':
            (directory / 'Ｃｈｏｉｃｅ.sample.yml').write_text(
                content, encoding='utf-8'
            )
        else:
            path.write_text(content + '\n# Changed after opening\n', encoding='utf-8')
        key(page.use_button)
        assert not page.use_button.isEnabled()
        assert page.draft == data
        assert not selected
        if change == 'collision':
            assert 'unique name' in page.status.text()
        else:
            assert 'Reopen it before selecting it' in page.status.text()
    finally:
        dispose_widget(page)


@pytest.fixture
def compiled_ui_catalogs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    polib = pytest.importorskip('polib')
    for lang in ('en', 'zh'):
        destination = (
            tmp_path / 'assets' / 'text' / 'output' / lang / 'LC_MESSAGES' / 'ui.mo'
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        polib.pofile(
            str(ROOT / 'assets' / 'text' / 'ui' / f'{lang}.po')
        ).save_as_mofile(str(destination))
    monkeypatch.setattr(i18_utils, '_gt', {})


@pytest.mark.parametrize('locale', ['en', 'zh'])
def test_localized_signal_labels(
    editor: ComboEditorPage,
    compiled_ui_catalogs: None,
    monkeypatch: pytest.MonkeyPatch,
    locale: str,
) -> None:
    monkeypatch.setattr(i18_utils, '_default_lang', locale)
    flag = '自定义-Shift attempted {原样}'
    reserve_1 = '后台-1-菲欧妮'
    reserve_2 = '后台-2-朱鸢'
    wind = '维琳娜-风华'
    signals = {
        flag: 'Flag “Shift attempted {原样}”'
        if locale == 'en'
        else '自定义标记「Shift attempted {原样}」',
        reserve_1: 'Phoenix in reserve slot 1'
        if locale == 'en'
        else '菲欧妮在后台 1 号位',
        reserve_2: 'Zhu Yuan in reserve slot 2'
        if locale == 'en'
        else '朱鸢在后台 2 号位',
        wind: 'Velina Windbloom' if locale == 'en' else '维琳娜风华',
    }
    assert agent_label('安比') == ('Anby' if locale == 'en' else '安比')
    for unknown in (
        '后台-3-菲欧妮',
        '后台-1-未注册代理人',
        '后台-2-能量',
        'Unknown-{raw}',
    ):
        assert signal_label(unknown) == unknown
    condition = {
        'states': ' & '.join(f'[{name}]' for name in (flag, reserve_1, reserve_2))
        + f' & [{wind}]{{90,135}}'
    }
    assert 'Windbite' not in rule_label(condition)
    assert '90–135' in rule_label(condition)
    for name, expected in signals.items():
        assert signal_label(name) == expected
        assert expected in rule_label(condition)
    authored_title = '前台-菲欧妮'
    assert section_label({'debug_name': authored_title}) == authored_title
    operation = {'op_name': '清除状态', 'state_list': [flag, '自定义-清空我']}
    assert signals[flag] in action_label(operation)
    assert flag in action_timing([operation])
    assert '自定义-清空我' in action_timing([operation])

    selectors = (
        TermDialog(set(signals), None, editor),
        ObservationDialog(set(signals), set(), {}, editor),
    )
    for dialog in selectors:
        for name, expected in signals.items():
            index = choice_index(dialog.signal, name)
            assert index >= 0
            assert dialog.signal.itemText(index) == expected
            assert dialog.signal.itemData(index) == name
        dispose_widget(dialog)


def set_observation(page: ComboEditorPage, signal: str, value: int) -> None:
    def fill(dialog: ObservationDialog) -> None:
        index = choice_index(dialog.signal, signal)
        assert index >= 0
        dialog.signal.setCurrentIndex(index)
        dialog.present.setChecked(True)
        dialog.age.setValue(0)
        dialog.amount.setValue(value)
        key(dialog.apply)

    modal(lambda: key(page.graph.observe), fill)


def test_observation_dialog_distinguishes_observed_zero_and_missing(
    editor: ComboEditorPage,
    tmp_path: Path,
) -> None:
    pips = '蕾米埃尔-虚曜'
    radiance = '蕾米埃尔-浮晖'
    data = compile_preset(
        ['remielle'], {'Hit': [Step('basic', 0.4)]}, [Rule('remielle', 'Hit')]
    )
    rule = data['scenes'][0]['handlers'][0]
    rule['sub_handlers'] = [
        {'states': f'[{pips}]{{1,3}}', 'operations': rule.pop('operations')},
        {
            'states': f'[{pips}]{{0,0}} & [{radiance}]{{80,100}}',
            'operations': [{'op_name': '按键-特殊攻击', 'way': '按下', 'press': 0.6}],
        },
    ]
    path = tmp_path / 'config' / 'auto_battle' / 'Observation checks.yml'
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
    assert editor.open_preset(path.stem)

    set_observation(editor, pips, 3)
    set_observation(editor, radiance, 100)
    key(editor.graph.step)
    assert 'Hold Basic Attack · 0.4 s' in editor.graph.trace_detail.text()
    set_observation(editor, pips, 0)
    set_observation(editor, radiance, 97)
    key(editor.graph.step)
    assert 'Hold Special Attack · 0.6 s' in editor.graph.trace_detail.text()

    key(editor.graph.reset)
    set_observation(editor, radiance, 97)
    key(editor.graph.step)
    assert 'No matching leaf' in editor.graph.trace_detail.text()
    assert not editor.graph.result.operations


def test_review_screenshots(editor: ComboEditorPage) -> None:
    output = os.environ.get('COMBO_EDITOR_SCREENSHOTS')
    if not output:
        return
    target = Path(output)
    create_shared_routine(editor)
    QApplication.processEvents()
    editor.name.setText('Assist combo preview')
    assert editor.grab().save(str(target / 'team-and-combos.png'))
    assert editor.open_preset(PRESET)
    key(editor.graph.step)
    QApplication.processEvents()
    assert editor.grab().save(str(target / 'remielle-opener.png'))
    editor.graph.details.setCurrentIndex(1)
    QApplication.processEvents()
    assert editor.grab().save(str(target / 'remielle-trace.png'))
    editor.graph.details.setCurrentIndex(0)
    editor.resize(520, 660)
    QApplication.processEvents()
    key(editor.graph.canvas, Qt.Key.Key_Down)
    key(editor.graph.canvas, Qt.Key.Key_Down)
    QApplication.processEvents()
    assert editor.graph.selected == (2, 0, 2)
    key(editor.graph.canvas, Qt.Key.Key_Left)
    QApplication.processEvents()
    assert editor.grab().save(str(target / 'remielle-narrow.png'))
    touch = ComboEditorPage(touch_mode=lambda: True)
    touch.resize(1240, 930)
    touch.show()
    assert touch.open_preset(PRESET)

    def capture(dialog: QWidget) -> None:
        QApplication.processEvents()
        assert dialog.grab().save(str(target / 'remielle-playcover-diagnostics.png'))
        key(dialog, Qt.Key.Key_Escape)

    modal(lambda: key(touch.route_issue), capture)
    dispose_widget(touch)


def test_first_game_assistant_navigation_preserves_guarded_editor_lifecycle(
    request: pytest.FixtureRequest,
) -> None:
    import subprocess
    import sys

    # A fresh QApplication must finish in its own process before Flow creates one.
    if os.environ.get('OD_TEST_FIRST_SHOW_CHILD') != '1':
        environment = dict(os.environ, OD_TEST_FIRST_SHOW_CHILD='1',
                           QT_QPA_PLATFORM='offscreen', PYTHONDONTWRITEBYTECODE='1')
        result = subprocess.run(
            [sys.executable, '-m', 'pytest', '-c', '/dev/null', '-p', 'no:cacheprovider',
             f'{Path(__file__).resolve()}::{request.node.name}', '-q', '--tb=short'],
            cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert '1 passed' in result.stdout, result.stdout + result.stderr
        return

    request.getfixturevalue('editor')
    qt_app = request.getfixturevalue('qt_app')
    tmp_path = request.getfixturevalue('tmp_path')
    monkeypatch = request.getfixturevalue('monkeypatch')

    from PySide6.QtWidgets import QStackedWidget, QWidget

    from one_dragon.base.operation.guarded_start import GuardedStartRejected
    from one_dragon_qt.windows.app_window_base import AppWindowBase
    from zzz_od.application.battle_assistant.combo_editor.team_generator import (
        compile_team_description,
        dump_preset_yaml,
        load_team_description,
    )
    from zzz_od.gui.view.game_assistant.game_assistant_interface import (
        GameAssistantInterface,
    )

    preset = compile_team_description(load_team_description(ROOT / 'config/combo_teams/remielle_p3_rpv_depleted.combo.yml'), check_touch=True)
    (tmp_path / 'config/auto_battle/Managed.yml').write_text(dump_preset_yaml(preset))
    ctx = SimpleNamespace(
        run_context=SimpleNamespace(run_status_text='Idle', is_context_stop=True,
                                    is_context_running=False, is_context_pause=False),
        key_start_running='f9', key_stop_running='f10', is_playcover_touch_ui=True,
        listen_event=lambda *args: None, unlisten_all_event=lambda *args: None,
        battle_assistant_config=SimpleNamespace(auto_battle_config=PRESET, use_merged_file=False,
            auto_ultimate_enabled=False, dodge_assistant_config='', screenshot_interval=.02),
        model_config=SimpleNamespace(flash_classifier_gpu=False),
    )
    ctx.auto_battle_context = AutoBattleContext(ctx)
    ctx.current_instance_idx = 0
    ctx.run_context.get_config = lambda **kwargs: SimpleNamespace(
        pause_in_background=False, dialog_click_interval=.2, dialog_option='first',
        story_mode='normal', dodge_config='', dodge_switch=False, auto_battle='',
        auto_battle_switch=False, sleep_after_empty_screen=1,
    )
    errors: list[BaseException] = []
    monkeypatch.setattr(sys, 'excepthook', lambda kind, error, tb: errors.append(error))
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    game = GameAssistantInterface(ctx)
    stack = QStackedWidget()
    stack.addWidget(QWidget())
    stack.addWidget(game)
    navigator = SimpleNamespace(stackedWidget=stack, _last_stack_idx=0)
    stack.currentChanged.connect(lambda index: AppWindowBase.init_interface_on_shown(navigator, index))
    stack.resize(1280, 940)
    stack.show()
    try:
        stack.setCurrentWidget(game)
        qt_app.processEvents()
        assert not errors, repr(errors)
        battle = game.stacked_widget.currentWidget()
        assert isinstance(battle, BattleAssistantInterface)
        assert battle.battle_pages.currentWidget() is battle.battle_page
        assert battle.mode_stacked.currentWidget() is battle.auto_battle_page
        assert battle.start_btn.isVisible() and battle.config_opt.isVisible()
        assert battle.guarded_target() is None
        press(battle, 'Combo Editor')
        page = battle.combo_editor
        page.preset_choice.setCurrentIndex(choice_index(page.preset_choice, 'Managed'))
        key(page.open_button)
        assert page.use_button.isEnabled(), page.use_button.toolTip()
        key(page.use_button)
        target = battle.guarded_target()
        assert target is not None
        target[1]()
        battle._refresh_guarded_identity()
        assert battle.start_btn.accessibleName() == 'od-guarded-p3-start:' + target[0]
        press(battle, 'Combo Editor')
        with pytest.raises(GuardedStartRejected):
            target[1]()
        def unavailable() -> None:
            battle._guarded_timer.timeout.emit()
            assert battle.guarded_target() is None
            assert battle.start_btn.accessibleName() == 'od-guarded-unavailable'
        unavailable()
        game.stacked_widget.setCurrentIndex(1)
        unavailable()
        game.stacked_widget.setCurrentIndex(0)
        unavailable()
        stack.setCurrentIndex(0)
        unavailable()
        stack.setCurrentWidget(game)
        unavailable()
        assert battle.battle_pages.currentWidget() is page
        key(page.back_button)
        assert battle.guarded_target() is not None
        battle._refresh_guarded_identity()
        assert battle.start_btn.accessibleName().startswith('od-guarded-p3-start:')
        with pytest.raises(GuardedStartRejected):
            target[1]()
        assert not errors, repr(errors)
    finally:
        dispose_widget(stack)
