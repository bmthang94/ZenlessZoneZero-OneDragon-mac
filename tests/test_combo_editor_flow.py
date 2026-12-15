"""Save a new team routine in Qt and replay its published touch routes offline."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QDialog, QWidget
from qfluentwidgets import ComboBox, PushButton

from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.controller.pc_controller_base import PcControllerBase
from one_dragon.utils import os_utils
from one_dragon.utils.i18_utils import get_default_lang, update_default_lang
from zzz_od.application.battle_assistant.combo_editor.capabilities import ComboStep
from zzz_od.application.battle_assistant.combo_editor.model import Rule
from zzz_od.application.battle_assistant.combo_editor.rules import compile_rules
from zzz_od.application.battle_assistant.combo_editor.storage import load_draft
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle.atomic_op import conditional_step
from zzz_od.auto_battle.auto_battle_agent_context import TeamInfo
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.config.game_config import GameConfig
from zzz_od.controller.zzz_pc_controller import ZPcController
from zzz_od.game_data.agent import AgentEnum
from zzz_od.gui.view.battle_assistant.battle_assistant_interface import (
    BattleAssistantInterface,
)
from zzz_od.gui.view.battle_assistant.combo_editor.dialogs import (
    NameDialog,
    RuleDialog,
    StepDialog,
)
from zzz_od.gui.view.battle_assistant.combo_editor.page import ComboEditorPage

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from one_dragon.base.geometry.point import Point
    from zzz_od.context.zzz_context import ZContext

PRESET = 'Remielle M2 - Phoenix - Velina'
COMBO = 'Guarded Special with suffix'
WAIT_SECONDS = 0.15
TEAM = ('remielle', 'phoenix', 'velina')
NAMES = ['蕾米埃尔', '菲欧妮', '维琳娜']
REMIELLE_FRONT = '前台-蕾米埃尔'
PHOENIX_FRONT = '前台-菲欧妮'
SPECIAL_READY = '按键可用-特殊攻击'
SOURCES = Path(__file__).resolve().parents[1] / 'config' / 'auto_battle'
BUNDLED_HASHES = {
    f'{PRESET}.sample.yml': 'a0669240d3cbe5c8504bd2aa7e5ef138967338c5',
    f'{PRESET}.merged.yml': '3e052079f828c78b30fbcdef4dc6a58931310948',
}


def blob_hash(content: bytes) -> str:
    header = f'blob {len(content)}\0'.encode()
    return hashlib.sha1(header + content, usedforsecurity=False).hexdigest()


@pytest.fixture(scope='module')
def editor_root(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    root = tmp_path_factory.mktemp('combo-editor-flow')
    directory = root / 'config' / 'auto_battle'
    directory.mkdir(parents=True)
    before = {name: (SOURCES / name).read_bytes() for name in BUNDLED_HASHES}
    assert {name: blob_hash(data) for name, data in before.items()} == BUNDLED_HASHES
    for name, raw in before.items():
        (directory / name).write_bytes(raw)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os_utils, 'get_work_dir', lambda: str(root))
        yield directory
    assert {name: (directory / name).read_bytes() for name in before} == before
    assert {name: (SOURCES / name).read_bytes() for name in before} == before


@pytest.fixture(scope='module')
def editor(editor_root: Path) -> Iterator[ComboEditorPage]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('QT_QPA_PLATFORM', 'offscreen')
        app = QApplication.instance() or QApplication([])
        language = get_default_lang()
        update_default_lang('en')
        page = ComboEditorPage(touch_mode=lambda: True)
        page.resize(1280, 940)
        page.show()
        app.processEvents()
        try:
            yield page
        finally:
            # Destroy the graph and its embedded buttons before PySide shuts down.
            destroyed = QSignalSpy(page.destroyed)
            page.close()
            page.deleteLater()
            QCoreApplication.sendPostedEvents(page, QEvent.Type.DeferredDelete)
            update_default_lang(language)
            assert destroyed.count() == 1


def select(control: ComboBox, data: str) -> None:
    index = control.findData(data)
    assert index >= 0, data
    control.setCurrentIndex(index)


def button(page: QWidget, label: str) -> PushButton:
    return next(
        control
        for control in page.findChildren(PushButton)
        if control.isVisible() and control.text() == label
    )


def apply_dialog(trigger: PushButton, edit: Callable[[QDialog], None]) -> None:
    errors: list[Exception] = []
    accepted: list[bool] = []

    def edit_modal() -> None:
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, QDialog)
            edit(dialog)
            apply = dialog.findChild(PushButton, 'apply-edit')
            assert apply is not None and apply.isEnabled()
            apply.click()
            assert dialog.result() == QDialog.DialogCode.Accepted
            accepted.append(True)
        except Exception as exc:
            errors.append(exc)
        finally:
            if isinstance(dialog, QDialog) and dialog.isVisible():
                dialog.reject()

    assert trigger.isEnabled()
    QTimer.singleShot(0, edit_modal)
    trigger.click()
    if errors:
        raise errors[0]
    assert accepted == [True]


def author_and_save(editor: ComboEditorPage, name: str, steps: list[ComboStep]) -> None:
    editor.new_button.click()
    for slot, agent in zip(editor.simple.slots, TEAM, strict=True):
        select(slot, agent)

    def name_combo(dialog: QDialog) -> None:
        assert isinstance(dialog, NameDialog)
        dialog.name.setText(COMBO)

    def step(info: ComboStep) -> Callable[[QDialog], None]:
        def edit(dialog: QDialog) -> None:
            assert isinstance(dialog, StepDialog)
            select(dialog.action, info.action)
            select(dialog.condition, info.condition or '')
            if info.condition:
                select(dialog.on_false, info.on_false)
            if info.timeout_seconds is not None:
                dialog.timeout.setValue(info.timeout_seconds)

        return edit

    def rule(dialog: QDialog) -> None:
        assert isinstance(dialog, RuleDialog)
        select(dialog.agent, TEAM[0])
        select(dialog.combo, COMBO)

    apply_dialog(button(editor.simple, 'New combo'), name_combo)
    for info in steps:
        apply_dialog(button(editor.simple, 'Add step'), step(info))
    apply_dialog(button(editor.simple, 'Add rule'), rule)
    assert not editor.route_issue.isVisible()

    editor.name.setText(name)
    saved = QSignalSpy(editor.preset_saved)
    assert editor.save_button.isEnabled()
    editor.save_button.click()
    deadline = time.monotonic() + 20
    while editor.saving and time.monotonic() < deadline:
        QTest.qWait(20)
    assert not editor.saving and saved.count() == 1, editor.status.text()
    assert saved.at(0) == [name]
    assert not editor.dirty

    expected = compile_rules(TEAM, {COMBO: steps}, [Rule(TEAM[0], COMBO)])
    for merged in (False, True):
        draft = load_draft(name, use_merged_file=merged)
        assert draft == ConditionalOperatorLoader.load_yaml_config(
            ['auto_battle'], name, read_from_merged=merged
        )
        validate_touch_preset(draft)
        assert {
            key: value for key, value in draft.items() if key != 'combo_editor'
        } == expected


@pytest.fixture(scope='module')
def saved_routines(editor: ComboEditorPage, editor_root: Path) -> dict[str, str]:
    basic = ComboStep('basic')
    special = ComboStep('special', condition='special_ready')
    waiting_special = ComboStep(
        'special',
        condition='special_ready',
        on_false='wait',
        timeout_seconds=WAIT_SECONDS,
    )
    next_agent = ComboStep('switch_next')
    sequences = {
        'later skip': [basic, special, next_agent],
        'leading skip': [special, basic, next_agent],
        'bounded wait': [basic, waiting_special, next_agent],
    }
    names = {kind: f'Remielle team {kind}' for kind in sequences}
    for kind, sequence in sequences.items():
        author_and_save(editor, names[kind], sequence)
    assert {file.name for file in editor_root.glob('*.yml')} == (
        set(BUNDLED_HASHES) | {f'{name}.yml' for name in names.values()}
    )
    return names


def select_saved_routine(battle: AutoBattleContext, name: str) -> AutoBattleOperator:
    context = battle.ctx
    interface = BattleAssistantInterface(context)
    interface._init_layout()
    interface.resize(1280, 940)
    interface.show()
    QApplication.processEvents()
    try:
        button(interface, 'Combo Editor').click()
        page = interface.combo_editor
        assert page is not None
        select(page.preset_choice, name)
        page.open_button.click()
        assert page.source == name and page.simple_mode and not page.read_only
        assert not page.dirty and [
            slot.currentData() for slot in page.simple.slots
        ] == list(TEAM)
        draft = load_draft(
            name, use_merged_file=context.battle_assistant_config.use_merged_file
        )
        assert page.draft == draft
        assert page.use_button.isEnabled(), page.use_button.toolTip()
        assert context.battle_assistant_config.auto_battle_config == PRESET
        assert battle.auto_op is None
        page.use_button.click()
        assert interface.battle_pages.currentWidget() is interface.battle_page
        assert context.battle_assistant_config.auto_battle_config == name
        assert battle.auto_op is None and battle._verified_selection is not None
        battle.init_auto_op(name)
        operator = battle.auto_op
        assert operator is not None and not operator.is_running
        assert battle._verified_selection is None
        assert operator.get_template_name() == name
        assert [scene.original_data for scene in operator.scenes] == draft['scenes']
        return operator
    finally:
        interface.close()
        interface.deleteLater()
        QCoreApplication.sendPostedEvents(interface, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('merged', [False, True], ids=['plain-mode', 'merged-mode'])
@pytest.mark.parametrize(
    ('kind', 'initial_age', 'change', 'special'),
    [
        pytest.param('later skip', 0.25, '', True, id='later-fresh'),
        pytest.param('later skip', None, '', False, id='later-absent'),
        pytest.param('later skip', 1.01, '', False, id='later-expired'),
        pytest.param('later skip', 0.25, 'clear', False, id='cleared-by-basic'),
        pytest.param('later skip', None, 'observe', True, id='observed-after-match'),
        pytest.param('later skip', 0.99, 'age', False, id='expired-after-match'),
        pytest.param('leading skip', 0.25, '', True, id='leading-fresh'),
        pytest.param('leading skip', None, '', False, id='leading-absent'),
        pytest.param('leading skip', 1.01, '', False, id='leading-expired'),
        pytest.param('bounded wait', 0.25, '', True, id='wait-already-ready'),
        pytest.param('bounded wait', None, 'wait', True, id='ready-during-wait'),
        pytest.param('bounded wait', None, '', False, id='wait-timeout'),
        pytest.param('bounded wait', 1.01, '', False, id='wait-expired-timeout'),
    ],
)
def test_selected_routine_checks_special_at_touch_dispatch(
    saved_routines: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    merged: bool,
    kind: str,
    initial_age: float | None,
    change: str,
    special: bool,
) -> None:
    now = time.time()
    controller = ZPcController(GameConfig(1), 'offline')
    controller.touch_ui_enabled = True
    context = SimpleNamespace(
        controller=controller,
        debug_trace_bus=SimpleNamespace(enabled=False),
        run_context=SimpleNamespace(run_status_text='Idle'),
        key_start_running='f9',
        key_stop_running='f10',
        is_playcover_touch_ui=True,
        battle_assistant_config=SimpleNamespace(
            auto_battle_config=PRESET, use_merged_file=merged
        ),
    )
    battle = AutoBattleContext(cast('ZContext', context))
    context.auto_battle_context = battle
    battle.agent_context.team_info = TeamInfo(NAMES)
    service = battle.state_record_service

    basic_pos = (1570, 805)
    special_pos = (1424, 907)
    next_pos = (1716, 724)
    touches: list[tuple[tuple[int, int], float, bool]] = []
    other_input: list[str] = []
    waited: list[float] = []

    class ObserveWait(Event):
        def wait(self, timeout: float | None = None) -> bool:
            # The same event also handles the post-dispatch delay.
            if not waited and all(touch[0] != special_pos for touch in touches):
                waited.append(time.monotonic())
                assert [touch[0] for touch in touches] == [basic_pos]
                if change == 'wait':
                    service.update_state(StateRecord(SPECIAL_READY, now))
            return super().wait(timeout)

    def click(
        _controller: PcControllerBase, pos: Point, press_time: float, pc_alt: bool
    ) -> bool:
        nonlocal now
        point = pos.tuple()
        touches.append((point, press_time, pc_alt))
        if point == basic_pos and change == 'clear':
            service.update_state(StateRecord(SPECIAL_READY, is_clear=True))
        elif point == basic_pos and change == 'observe':
            service.update_state(StateRecord(SPECIAL_READY, now))
        elif point == basic_pos and change == 'age':
            now += 0.02
        # Simulate a rejected Next at the device boundary.
        return point != next_pos

    def intercept(name: str) -> Callable[..., None]:
        def input_attempt(*_args: object, **_kwargs: object) -> None:
            other_input.append(name)

        return input_attempt

    monkeypatch.setattr(PcControllerBase, 'click', click)
    for name in ('btn_tap', 'btn_press', 'btn_release', 'touch_down', 'touch_up'):
        monkeypatch.setattr(PcControllerBase, name, intercept(name))
    monkeypatch.setattr(
        conditional_step,
        'time',
        SimpleNamespace(time=lambda: now, monotonic=time.monotonic),
    )

    monkeypatch.setattr(conditional_step, 'Event', ObserveWait)
    monkeypatch.setattr(battle.dodge_context, 'init_auto_op', lambda auto_op: None)
    op = select_saved_routine(battle, saved_routines[kind])
    try:
        assert op.team_list == [NAMES]
        assert op.fallback_attack_enabled is False
        assert op.auto_turn_interval == op.auto_lock_interval == 0
        handler = op.scenes[0].original_data['handlers'][0]
        if kind == 'leading skip':
            ready, fallback = handler['sub_handlers']
            assert ready['states'] == f'[{SPECIAL_READY}]'
            assert fallback['states'] == ''
            assert ready['operations'][1:] == fallback['operations']
        else:
            guard = handler['operations'][1]
            assert guard['op_name'] == 'conditional_step'
            mode, timeout = (
                ('wait', str(WAIT_SECONDS)) if kind == 'bounded wait' else ('skip', '0')
            )
            assert guard['data'][:3] == [SPECIAL_READY, mode, timeout]
        service.update_state(StateRecord(REMIELLE_FRONT, now))
        phoenix = service.get_state_recorder(PHOENIX_FRONT)
        assert phoenix is not None and phoenix.last_record_time == -1
        if initial_age is not None:
            service.update_state(StateRecord(SPECIAL_READY, now - initial_age))

        match = op.normal_scene.match_execution(now)
        assert match is not None
        executor = OperationExecutor(match.op_list, now)
        assert executor.run_async().result(timeout=5)
        positions = [basic_pos, next_pos]
        if special:
            positions.insert(0 if kind == 'leading skip' else 1, special_pos)
        assert touches == [(pos, 0.1, False) for pos in positions]
        assert other_input == []
        assert bool(waited) == (kind == 'bounded wait' and initial_age != 0.25)
        if waited and not special:
            assert time.monotonic() - waited[0] >= WAIT_SECONDS - 0.02

        # Rejection leaves the Remielle rule intact. Real team observations
        # must still be able to disable and then restore that rule.
        assert phoenix.last_record_time == -1
        assert op.normal_scene.match_execution(now) is not None
        agents = {entry.value.agent_id: entry.value for entry in AgentEnum}
        agent_context = battle.agent_context
        for slot in (1, 0):
            now += 0.1
            order = [(agents[name], None) for name in TEAM[slot:] + TEAM[:slot]]
            assert agent_context.team_info.update_agent_list(
                order, [0] * 3, [0] * 3, [0] * 3, now
            )
            service.batch_update_states(agent_context._get_agent_state_records(now))
            assert (op.normal_scene.match_execution(now) is None) == (slot == 1)
            assert phoenix.last_record_time == (now if slot else 0)
        assert all(record.levelname != 'ERROR' for record in caplog.records)
    finally:
        op.dispose()


def test_full_remielle_is_editable_with_touch_activation_blocked(
    editor: ComboEditorPage, saved_routines: dict[str, str]
) -> None:
    assert editor.open_preset(saved_routines['later skip'])
    assert editor.open_preset(PRESET)
    assert not editor.read_only
    assert editor.route_issue.isVisible()
    assert 'PlayCover activation blocked' in editor.route_issue.text()
    assert not editor.use_button.isEnabled()
    editor.name.setText('Full M2 editable draft')
    assert editor.save_button.isEnabled()
    for merged in (False, True):
        draft = load_draft(PRESET, use_merged_file=merged)
        assert editor.draft == draft
        with pytest.raises(ValueError, match=r'scenes\[1\].*PlayCover'):
            validate_touch_preset(draft)
