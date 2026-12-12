"""Exercise cancellation between native scene selection and controller dispatch."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import yaml
from test_combo_touch import PRESET, PROMPT, Trace

from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.capabilities import ComboStep
from zzz_od.application.battle_assistant.combo_editor.model import Rule
from zzz_od.application.battle_assistant.combo_editor.rules import compile_rules
from zzz_od.auto_battle.atomic_op import btn_common
from zzz_od.auto_battle.atomic_op.btn_common import AtomicBtnCommon
from zzz_od.auto_battle.atomic_op.btn_quick_assist import AtomicBtnQuickAssist
from zzz_od.auto_battle.atomic_op.conditional_step import AtomicConditionalStep
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.controller import zzz_pc_controller

if TYPE_CHECKING:
    from collections.abc import Iterator

    from one_dragon.base.conditional_operation.atomic_op import AtomicOp


@pytest.fixture
def trace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Trace]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    trace = Trace(monkeypatch)
    yield trace
    if trace.battle.auto_op is not None:
        trace.battle.auto_op.dispose()


def load(trace: Trace, *steps: ComboStep) -> AutoBattleOperator:
    folder = Path(os_utils.get_work_dir()) / 'config/auto_battle'
    folder.mkdir(parents=True, exist_ok=True)
    if steps:
        data = compile_rules(
            ['remielle', 'phoenix', 'velina'],
            {'Burst': list(steps)},
            [Rule('remielle', 'Burst')],
        )
        (folder / 'Test.yml').write_text(yaml.safe_dump(data), encoding='utf-8')
    else:
        source = Path(__file__).resolve().parents[1] / 'config/auto_battle'
        shutil.copyfile(source / f'{PRESET}.sample.yml', folder / 'Test.yml')
    op = AutoBattleOperator(trace.battle, 'auto_battle', 'Test')
    trace.battle.auto_op = op
    op.init()
    assert op.get_template_name() == 'Test'
    return op


def match(trace: Trace, op: AutoBattleOperator) -> OperationExecutor:
    trace.observe('前台-蕾米埃尔')
    trace.observe('快速支援-菲欧妮')
    trace.observe(PROMPT)
    now = time.time()
    result = op.normal_scene.match_execution(now)
    assert result is not None
    return OperationExecutor(result.op_list, now)


def cancel_before_execute(
    run: OperationExecutor, index: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, resume, returned = Event(), Event(), Event()
    cls = type(run.op_list[index])
    execute = cls.execute

    def pause(action: AtomicOp) -> None:
        entered.set()
        try:
            assert resume.wait(3)
            execute(action)
        finally:
            returned.set()

    with monkeypatch.context() as patch:
        patch.setattr(cls, 'execute', pause)
        result = run.run_async()
        try:
            assert entered.wait(2)
            assert not run.stop()
            assert not result.result(timeout=2)
        finally:
            resume.set()
            assert returned.wait(2)


@pytest.mark.parametrize('wrapped', [False, True], ids=['leading', 'wrapped'])
@pytest.mark.parametrize(
    'action, route, native',
    [
        ('basic', 'basic', AtomicBtnCommon),
        ('quick_assist', 'switch_next', AtomicBtnQuickAssist),
    ],
)
def test_cancel_then_rematch(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    wrapped: bool,
    action: str,
    route: str,
    native: type[AtomicOp],
) -> None:
    prefix = [ComboStep('wait', 0.001)] if wrapped else []
    op = load(
        trace,
        *prefix,
        ComboStep(action, condition='quick_assist_prompt'),
        ComboStep('special'),
    )
    run = match(trace, op)
    assert isinstance(
        run.op_list[len(prefix)], AtomicConditionalStep if wrapped else native
    )
    cancel_before_execute(run, len(prefix), monkeypatch)
    assert trace.events == []
    assert match(trace, op).run_async().result(timeout=2)
    assert trace.events == [f'click {route}', 'click special_attack']


def test_native_tap_and_repeats(trace: Trace) -> None:
    op = load(trace, ComboStep('basic', repeat=3), ComboStep('special'))
    assert match(trace, op).run_async().result(timeout=2)
    assert trace.events == ['click basic'] * 3 + ['click special_attack']


def test_remielle_explicit_hold_groups(trace: Trace) -> None:
    op = load(trace)
    opener = match(trace, op)
    groups = opener.op_list[:14]
    assert [step.op_name for step in groups] == (
        ['按键-普通攻击按下', '等待秒数 0.50'] * 4
        + ['按键-普通攻击松开']
        + ['按键-特殊攻击按下', '等待秒数 0.50'] * 2
        + ['按键-特殊攻击松开']
    )
    assert OperationExecutor(groups, opener.trigger_time).run_async().result(timeout=6)
    assert trace.events == ['down basic', 'up', 'down special_attack', 'up']
    assert not trace.controller._touch_held


@pytest.mark.parametrize('phase', ['queued', 'holding', 'post_delay'])
def test_stop_only_releases_an_active_hold(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    op = load(trace, ComboStep('basic', 0.01), ComboStep('special'))
    run = match(trace, op)
    attack = trace.controller.normal_attack
    calls: list[str] = []

    def record(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        calls.append('release' if release else 'press')
        attack(press, press_time, release)

    monkeypatch.setattr(trace.controller, 'normal_attack', record)
    if phase == 'queued':
        cancel_before_execute(run, 0, monkeypatch)
        assert calls == []
        assert trace.events == []
    else:
        entered, resume = Event(), Event()

        def pause(seconds: float) -> None:
            entered.set()
            assert resume.wait(3)

        module = zzz_pc_controller if phase == 'holding' else btn_common
        with monkeypatch.context() as patch:
            patch.setattr(module, 'time', SimpleNamespace(sleep=pause))
            result = run.run_async()
            try:
                assert entered.wait(2)
                with run._op_lock:
                    worker = run._worker
                assert worker is not None
                assert not run.stop()
                assert not result.result(timeout=2)
                assert trace.events == ['down basic', 'up']
            finally:
                resume.set()
            worker.result(timeout=2)
        assert calls == (['press', 'release'] if phase == 'holding' else ['press'])
        assert trace.events == ['down basic', 'up']
    assert not trace.controller._touch_held
    trace.events.clear()
    calls.clear()
    assert match(trace, op).run_async().result(timeout=2)
    assert calls == ['press']
    assert trace.events == ['down basic', 'up', 'click special_attack']
    assert not trace.controller._touch_held


def test_rematch_while_cancelled_repeat_is_still_sleeping(
    trace: Trace, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = load(trace, ComboStep('basic', repeat=3), ComboStep('special'))
    run = match(trace, op)
    entered, resume = Event(), Event()

    def pause_first_delay(seconds: float) -> None:
        if not entered.is_set():
            entered.set()
            assert resume.wait(4)

    monkeypatch.setattr(btn_common, 'time', SimpleNamespace(sleep=pause_first_delay))
    result = run.run_async()
    try:
        assert entered.wait(2)
        with run._op_lock:
            worker = run._worker
        assert worker is not None
        assert not run.stop()
        assert not result.result(timeout=1)
        assert trace.events == ['click basic']
        assert match(trace, op).run_async().result(timeout=2)
    finally:
        resume.set()
    worker.result(timeout=2)
    assert trace.events == ['click basic'] * 4 + ['click special_attack']
