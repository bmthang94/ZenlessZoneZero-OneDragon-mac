from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import numpy as np
import pytest

from one_dragon.base.geometry.rectangle import Rect
from one_dragon.base.matcher.ocr.ocr_service import OcrService
from one_dragon.base.matcher.ocr.onnx_ocr_matcher import OnnxOcrMatcher
from one_dragon.base.operation.one_dragon_context import OneDragonContext
from one_dragon.utils import os_utils
from onnxocr import onnx_paddleocr
from zzz_od.application.zzz_application import ZApplication


@pytest.fixture
def matcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> OnnxOcrMatcher:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    return OnnxOcrMatcher()


def test_canceled_download_recovers_on_same_image(
    matcher: OnnxOcrMatcher, monkeypatch: pytest.MonkeyPatch,
) -> None:
    download = Mock(side_effect=AssertionError('Unexpected OCR download'))
    monkeypatch.setattr(OnnxOcrMatcher, 'download', download)
    context = cast('OneDragonContext', SimpleNamespace(
        model_config=SimpleNamespace(ocr='ppocrv6', ocr_use_gpu=False),
        project_config=SimpleNamespace(screen_standard_width=1920, screen_standard_height=1080),
        debug_trace_bus=None,
        ocr=matcher,
        ocr_service=OcrService(matcher),
        _confirm_resource_download=Mock(return_value=False),
    ))
    OneDragonContext.init_ocr(context)
    context._confirm_resource_download.assert_called_once()
    image = np.zeros((40, 60, 3), dtype=np.uint8)
    rect = Rect(5, 5, 55, 35)

    assert context.ocr_service.get_ocr_result_list(image, rect=rect) == []
    assert context.ocr.run_ocr(image) == {}
    assert context.ocr.run_ocr_single_line(image) == ''

    model = Mock()
    polygon = [[1, 2], [31, 2], [31, 22], [1, 22]]
    model.ocr.side_effect = lambda *_args, det=True, **_kwargs: (
        [[[polygon, ('Ready', 0.99)]]] if det else [[('Ready', 0.99)]]
    )
    factory = Mock(return_value=model)
    monkeypatch.setattr(onnx_paddleocr, 'ONNXPaddleOcr', factory)
    model_dir = Path(matcher.param.save_file_path)
    for name in ('det.onnx', 'rec.onnx', 'cls.onnx', 'simfang.ttf'):
        (model_dir / name).touch()
    assert context.ocr_service.get_ocr_result_list(image, rect=rect) == []
    factory.assert_not_called()
    (model_dir / 'ppocrv6_dict.txt').touch()

    results = context.ocr_service.get_ocr_result_list(image, rect=rect)
    assert [(item.data, item.x, item.y) for item in results] == [('Ready', 6, 7)]
    assert set(context.ocr.run_ocr(image)) == {'Ready'}
    assert context.ocr.run_ocr_single_line(image) == 'Ready'
    assert context.ocr.run_ocr_single_line(image, strict_one_line=False) == 'Ready'
    factory.assert_called_once()
    download.assert_not_called()


def test_failed_download_is_not_retried_by_recognition(
    matcher: OnnxOcrMatcher, monkeypatch: pytest.MonkeyPatch,
) -> None:
    download = Mock(return_value=False)
    monkeypatch.setattr(matcher, 'download', download)

    assert not matcher.init_model()
    image = np.zeros((40, 60, 3), dtype=np.uint8)
    assert matcher.ocr(image) == []
    assert matcher.run_ocr(image) == {}
    assert matcher.run_ocr_single_line(image) == ''
    download.assert_called_once()


def test_failed_model_load_backs_off_and_explicit_retry_recovers(
    matcher: OnnxOcrMatcher, monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_dir = Path(matcher.param.save_file_path)
    for name in ('det.onnx', 'rec.onnx', 'cls.onnx', 'simfang.ttf', 'ppocrv6_dict.txt'):
        (model_dir / name).touch()
    model = Mock()
    model.ocr.return_value = [[('Ready', 0.99)]]
    factory = Mock(side_effect=[RuntimeError('Invalid local OCR model'), model])
    monkeypatch.setattr(onnx_paddleocr, 'ONNXPaddleOcr', factory)
    image = np.zeros((40, 60, 3), dtype=np.uint8)

    assert matcher.ocr(image) == []
    assert matcher.run_ocr(image) == {}
    assert matcher.run_ocr_single_line(image) == ''
    factory.assert_called_once()

    assert matcher.init_model()
    assert matcher.run_ocr_single_line(image) == 'Ready'
    assert factory.call_count == 2


def test_unavailable_ocr_cannot_start_game_or_battle(matcher: OnnxOcrMatcher) -> None:
    app = ZApplication.__new__(ZApplication)
    app.ctx = Mock(ocr=matcher, is_game_window_ready=True)
    app.op_to_enter_game = Mock()
    app._previous_node = None
    app._previous_round_result = None
    app.ctx.controller.screenshot.return_value = (
        0, np.zeros((40, 60, 3), dtype=np.uint8),
    )

    result = app.check_game_window()
    assert result.is_fail
    app.ctx.controller.active_window.assert_not_called()
    app.ctx.controller.screenshot.assert_not_called()

    app._previous_round_result = result
    app.ctx.ocr = Mock()
    app.ctx.ocr.ensure_model.return_value = True
    assert app.open_and_enter_game().status == result.status
    app.op_to_enter_game.execute.assert_not_called()


def test_ready_ocr_preserves_game_window_and_launch_paths() -> None:
    app = ZApplication.__new__(ZApplication)
    app.ctx = Mock(is_game_window_ready=True)
    app.ctx.ocr.ensure_model.return_value = True
    app.ctx.screen_loader.get_area.return_value = None
    app.ctx.controller.screenshot.return_value = (
        0, np.zeros((40, 60, 3), dtype=np.uint8),
    )
    app._previous_node = None
    app._previous_round_result = None
    app.op_to_enter_game = Mock()
    app.op_to_enter_game.execute.return_value = app.op_success()

    assert app.check_game_window().is_success
    app.ctx.controller.screenshot.assert_called_once()
    assert app.open_and_enter_game().is_success
    app.op_to_enter_game.execute.assert_called_once()
