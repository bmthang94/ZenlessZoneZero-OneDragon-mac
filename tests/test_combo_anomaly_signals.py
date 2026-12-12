"""Verify the target OCR signals used by Phoenix without starting an OCR model."""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock

import numpy as np
import pytest

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.cv_process.cv_service import CvService
from one_dragon.base.cv_process.cv_step import CvPipelineContext
from one_dragon.base.screen.template_loader import TemplateLoader
from one_dragon.utils import os_utils
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.auto_battle.target_state.target_state_checker import TargetStateChecker
from zzz_od.game_data.target_state import DETECTION_TASKS

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext


TASK = next(task for task in DETECTION_TASKS if task.task_id == 'abnormal_statuses')
WIND = {'风蚀', '风化'}
PRESET = 'Remielle M2 - Phoenix - Velina'
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ('reading', 'expected'),
    [
        (('风蚀',), WIND),
        (('风化',), WIND),
        (('灼烧',), {'灼烧'}),
        (('侵蚀',), {'侵蚀'}),
        (('强击',), {'强击'}),
        (('霜灼',), {'霜灼'}),
        (('冻结',), {'冻结'}),
        (('感电',), {'感电'}),
        (('碎冰',), {'碎冰'}),
        (('风',), set()),
        (('化',), set()),
        (('蚀',), set()),
        (('灼',), set()),
        (('风', '蚀'), set()),
        (('灼', '烧'), set()),
        (('风化强击',), set()),
        (('风', '侵蚀', '灼烧'), {'侵蚀', '灼烧'}),
        ((), set()),
        ('风蚀', WIND),
        ('侵蚀', {'侵蚀'}),
        ('灼', set()),
        ('风化强击', set()),
    ],
)
def test_anomaly_labels_require_a_complete_ocr_result(
    reading: tuple[str, ...] | str, expected: set[str]
) -> None:
    screen = np.zeros((1, 1, 3), dtype=np.uint8)
    result = CvPipelineContext(screen)
    result.ocr_result = (
        SimpleNamespace(get_text=lambda: reading)
        if isinstance(reading, str)
        else {token: [] for token in reading}
    )
    ctx = SimpleNamespace(
        cv_service=SimpleNamespace(run_pipeline=Mock(return_value=result))
    )
    _, signals = TargetStateChecker(cast('ZContext', ctx)).run_task(screen, TASK)
    assert {name for name, hit in signals if hit} == {
        f'目标-异常-{label}' for label in expected
    }
    assert all(hit is not None for _, hit in signals)


@pytest.mark.parametrize('merged', [False, True])
def test_phoenix_hold_uses_only_recent_complete_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """Feed controlled OCR through the real crop, target publisher and M2 rules."""
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    presets = tmp_path / 'config' / 'auto_battle'
    presets.mkdir(parents=True)
    for variant in ('sample', 'merged'):
        filename = f'{PRESET}.{variant}.yml'
        shutil.copyfile(ROOT / 'config' / 'auto_battle' / filename, presets / filename)
    template = Path('assets/template/target_state/locked_target_info')
    shutil.copytree(ROOT / template, tmp_path / template)
    monkeypatch.setattr(CvService, 'TEMPLATE_DIR', str(tmp_path))
    monkeypatch.setattr(
        CvService, 'PIPELINE_DIR', str(ROOT / 'assets/image_analysis_pipelines')
    )
    ocr = SimpleNamespace(is_use_gpu=lambda: False, run_ocr=Mock())
    ctx = SimpleNamespace(
        ocr=ocr,
        template_loader=TemplateLoader(),
        debug_trace_bus=SimpleNamespace(enabled=False),
    )
    ctx.cv_service = CvService(cast('ZContext', ctx))
    battle = ctx.auto_battle_context = AutoBattleContext(cast('ZContext', ctx))
    op = AutoBattleOperator(battle, 'auto_battle', PRESET, read_from_merged=merged)
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    target = battle.target_context
    target.tasks = [TASK]
    service = battle.state_record_service

    def observe(now: float, text: str, hold: bool) -> None:
        ocr.run_ocr.return_value = {text: []} if text else {}
        target.run_all_checks(screen, now)
        service.update_state(StateRecord('前台-菲欧妮', now))
        service.update_state(StateRecord('菲欧妮-燔焰', now, 91))
        match = op.normal_scene.match_execution(now)
        assert match is not None
        assert ('Phoenix Purifying Flame' in match.expr_display) is hold

    try:
        op.init()
        target.init_auto_op(op)
        now = 1_800_000_000.0
        service.update_state(StateRecord('自定义-开场连招完成', now))
        observe(now, '侵蚀', False)
        observe(now + 1, '风蚀', True)
        observe(now + 2, '', True)
        observe(now + 3, '风', False)
        observe(now + 4, '风化', True)
        observe(now + 6, '灼烧', True)
        assert ocr.run_ocr.call_count == 6
        expired = CvPipelineContext(screen, start_time=0, timeout=1)
        expired.ocr_result = {'风化': []}
        monkeypatch.setattr(ctx.cv_service, 'run_pipeline', Mock(return_value=expired))
        observe(now + 7, '', True)
        observe(now + 8, '', False)
        assert service.get_state_recorder('目标-异常-灼烧').last_record_time == now + 6
        assert service.get_state_recorder('目标-异常-风化').last_record_time == now + 4
    finally:
        op.dispose()
