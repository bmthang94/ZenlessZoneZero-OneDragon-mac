"""Offline tests for bounded PlayCover frame retention."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from weakref import ref

import cv2
import numpy as np
import pytest

from one_dragon.base.geometry.rectangle import Rect
from one_dragon.utils.cv2_utils import crop_image_only
from zzz_od.application.battle_assistant.auto_battle import auto_battle_app
from zzz_od.auto_battle import playcover_chain_capture as capture_module
from zzz_od.auto_battle.playcover_chain_capture import (
    ChainFrameCapture,
    capture_from_environment,
)
from zzz_od.auto_battle.playcover_prompts import PlayCoverCaptureTiming


def add_frame(capture: ChainFrameCapture, stamp: float, image: np.ndarray, session: float = 1.0) -> None:
    timing = PlayCoverCaptureTiming(stamp, 0, {'agent_result': 'interval', 'chain_timer_result': 'insufficient_fill'})
    capture.capture(session, timing, image, {'generation': 3, 'team_snapshot': {'last_touch_at': stamp - 1}})


def read_export(path: Path) -> tuple[dict, Path]:
    children = list(path.iterdir())
    assert len(children) == 1
    directory = children[0]
    return json.loads((directory / 'manifest.json').read_text()), directory


def test_disabled_and_checkout_directory_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', raising=False)
    assert capture_from_environment(1, trace_enabled=True) is None
    monkeypatch.setenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', str(tmp_path))
    assert capture_from_environment(1, trace_enabled=False) is None
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(ValueError):
        ChainFrameCapture(capture_module._REPO_ROOT, 1)


def test_export_preserves_pixels_and_original_frame_identity(tmp_path: Path) -> None:
    capture = ChainFrameCapture(tmp_path, 1)
    image = np.full((8, 8, 3), (13, 27, 59), dtype=np.uint8)
    add_frame(capture, 2, image)
    crop_image_only(image, Rect(0, 0, 4, 4))[:] = 255
    assert not capture.ring[0].pixels.flags.writeable
    capture.offer(1, 2, (('CHAIN_LEFT', '菲欧妮'), ('CHAIN_RIGHT', '蕾米埃尔')))
    add_frame(capture, 2.2, image)
    capture.resumed_hud(1, 2.2)
    capture._export()
    manifest, directory = read_export(tmp_path)
    assert manifest['session'] == 1
    assert [frame['captured_at'] for frame in manifest['frames']] == [2, 2.2]
    assert manifest['frames'][0]['timing']['agent_result'] == 'interval'
    assert manifest['frames'][0]['capture_state']['generation'] == 3
    assert manifest['clips'][0]['frame_ids'] == [1, 2]
    assert manifest['clips'][0]['end_reason'] == 'observed_hud'
    exported = cv2.cvtColor(cv2.imread(str(directory / manifest['frames'][0]['file'])), cv2.COLOR_BGR2RGB)
    assert tuple(exported[0, 0]) == (13, 27, 59)
    assert not capture.ring and not capture.clips


def test_pre_roll_transition_comparator_and_deduplication(tmp_path: Path) -> None:
    capture = ChainFrameCapture(tmp_path, 1)
    image = np.zeros((8, 8, 3), dtype=np.uint8)
    for stamp in (1.0, 2.0, 3.0, 3.5):
        add_frame(capture, stamp, image)
    capture.offer(1, 3.5, (('CHAIN_LEFT', '菲欧妮'),))
    capture.offer(1, 3.5, (('CHAIN_LEFT', '菲欧妮'),))
    add_frame(capture, 3.8, image)
    capture.resumed_hud(1, 3.8)
    add_frame(capture, 4, image)
    capture.offer(1, 4, (('CHAIN_RIGHT', '维琳娜'),))
    add_frame(capture, 4.2, image)
    capture.confirm(1, 4.2)
    capture.resumed_hud(1, 4.2)
    capture._export()
    manifest, _ = read_export(tmp_path)
    assert len(manifest['clips']) == 2
    assert manifest['clips'][0]['frame_ids'] == [1, 2, 3, 4, 5]
    assert manifest['clips'][1]['confirmed_at'] == 4.2
    assert set(manifest['clips'][0]['frame_ids']) & set(manifest['clips'][1]['frame_ids'])
    assert manifest['comparator_status'] == 'requires_trace_confirmation'


def test_limits_gaps_missing_and_wrong_session(tmp_path: Path) -> None:
    capture = ChainFrameCapture(tmp_path, 1, max_frames=2)
    image = np.zeros((8, 8, 3), dtype=np.uint8)
    add_frame(capture, 2, image, session=3)
    add_frame(capture, 2, image)
    capture.offer(1, 2, (('CHAIN_LEFT', '菲欧妮'),))
    add_frame(capture, 2.1, image)
    add_frame(capture, 2.2, image)
    capture.capture(1, PlayCoverCaptureTiming(2.3, 0), None, {})
    capture._export()
    manifest, _ = read_export(tmp_path)
    assert manifest['high_water_frames'] == 2
    assert manifest['drops']['session_or_sealed'] == 1
    assert manifest['drops']['frame_or_byte_limit'] == 1
    assert manifest['drops']['capture_missing'] == 1
    assert manifest['clips'][0]['end_reason'] == 'session_ended'
    assert 'frame_or_byte_limit' in manifest['clips'][0]['gaps']
    assert 'capture_missing' in manifest['clips'][0]['gaps']
    assert manifest['comparator_status'] == 'not_confirmed'


def test_no_offer_and_export_failure_are_explicit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = ChainFrameCapture(tmp_path, 1)
    add_frame(capture, 2, np.zeros((8, 8, 3), dtype=np.uint8))
    capture.offer(1, 2, (('CHAIN_LEFT', '维琳娜'),))
    capture.note_capture_error()
    capture._export()
    manifest, directory = read_export(tmp_path)
    assert manifest['drops']['no_qualifying_offer'] == 1
    assert manifest['drops']['capture_source_error'] == 1
    assert manifest['clips'] == []
    assert directory.is_dir()
    failed = tmp_path / 'failure'
    failed.mkdir()
    capture = ChainFrameCapture(failed, 1)
    add_frame(capture, 2, np.zeros((8, 8, 3), dtype=np.uint8))
    capture.offer(1, 2, (('CHAIN_LEFT', '菲欧妮'),))
    events = []
    monkeypatch.setattr(capture_module, 'trace_playcover', lambda event, **kw: events.append((event, kw)))
    monkeypatch.setattr(capture_module.cv2, 'imencode', lambda *_: (False, None))
    capture._export()
    assert list(failed.iterdir()) == []
    assert events[0][0] == 'chain_capture_export_failed'
    assert not capture.ring and not capture.clips


def test_byte_budget_lock_drop_and_touch_snapshots(tmp_path: Path) -> None:
    image = np.zeros((8, 8, 3), dtype=np.uint8)
    capture = ChainFrameCapture(tmp_path, 1, max_bytes=capture_module._EXPORT_RESERVE + image.nbytes)
    capture.lock.acquire()
    try:
        add_frame(capture, 2, image)
    finally:
        capture.lock.release()
    add_frame(capture, 2, image)
    capture.offer(1, 2, (('CHAIN_LEFT', '菲欧妮'),))
    add_frame(capture, 2.1, image)
    capture._export()
    manifest, _ = read_export(tmp_path)
    assert manifest['drops']['capture_lock_busy'] == 1
    assert manifest['drops']['frame_or_byte_limit'] == 1
    assert manifest['high_water_bytes'] == image.nbytes
    assert manifest['frames'][0]['capture_state']['team_snapshot']['last_touch_at'] == 1


def test_active_export_prevents_another_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', str(tmp_path))
    first = capture_from_environment(1, trace_enabled=True)
    assert first is not None
    assert capture_from_environment(2, trace_enabled=True) is None
    first._export()
    second = capture_from_environment(2, trace_enabled=True)
    assert second is not None
    second._export()


def test_export_releases_snapshots_before_reopening_active_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', str(tmp_path))
    capture = capture_from_environment(1, trace_enabled=True)
    assert capture is not None
    add_frame(capture, 2, np.zeros((8, 8, 3), dtype=np.uint8))
    snapshot = ref(capture.ring[0].pixels)
    capture.offer(1, 2, (('CHAIN_LEFT', '菲欧妮'),))
    entered, proceed, closed = Event(), Event(), Event()
    original_encode = capture_module.cv2.imencode
    original_close = capture._close_locked

    def encode(*args: object) -> object:
        entered.set()
        assert proceed.wait(3)
        return original_encode(*args)

    def close() -> None:
        original_close()
        assert snapshot() is None
        closed.set()

    monkeypatch.setattr(capture_module.cv2, 'imencode', encode)
    monkeypatch.setattr(capture, '_close_locked', close)
    capture.export_async()
    assert entered.wait(2)
    assert capture_from_environment(3, trace_enabled=True) is None
    proceed.set()
    assert closed.wait(3)
    assert capture_module._ACTIVE_CAPTURE is None
    replacement = capture_from_environment(3, trace_enabled=True)
    assert replacement is not None
    replacement._export()


def test_timeout_continues_when_frame_budget_is_exhausted(tmp_path: Path) -> None:
    capture = ChainFrameCapture(tmp_path, 1, max_frames=1)
    image = np.zeros((8, 8, 3), dtype=np.uint8)
    add_frame(capture, 2, image)
    capture.offer(1, 2, (('CHAIN_LEFT', '菲欧妮'),))
    for stamp in (2.1, 2.2, 2.3, 7.1):
        add_frame(capture, stamp, image)
    assert capture.clips[0].end_reason == 'post_timeout'
    assert capture.clips[0].gaps.count('frame_or_byte_limit') == 1
    capture._export()


def test_distinct_touch_snapshots_are_not_relabelled(tmp_path: Path) -> None:
    capture = ChainFrameCapture(tmp_path, 1)
    image = np.zeros((8, 8, 3), dtype=np.uint8)
    capture.capture(1, PlayCoverCaptureTiming(2, 0), image, {'last_touch_at': 1.5})
    capture.capture(1, PlayCoverCaptureTiming(2.1, 0), image, {'last_touch_at': 2.05})
    capture.offer(1, 2.1, (('CHAIN_LEFT', '菲欧妮'),))
    capture._export()
    manifest, _ = read_export(tmp_path)
    assert [(item['id'], item['capture_state']['last_touch_at']) for item in manifest['frames']] == [
        (1, 1.5), (2, 2.05),
    ]


def test_export_keeps_open_directory_when_path_is_replaced(tmp_path: Path) -> None:
    requested = tmp_path / 'requested'
    requested.mkdir()
    capture = ChainFrameCapture(requested, 1)
    moved = tmp_path / 'moved'
    requested.rename(moved)
    other = tmp_path / 'other'
    other.mkdir()
    requested.symlink_to(other, target_is_directory=True)
    capture._export()
    assert not list(other.iterdir())
    manifest, _ = read_export(moved)
    assert manifest['drops']['no_qualifying_offer'] == 1


def test_failed_export_thread_releases_reserved_resources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', str(tmp_path))
    capture = capture_from_environment(1, trace_enabled=True)
    assert capture is not None
    add_frame(capture, 2, np.zeros((8, 8, 3), dtype=np.uint8))

    def fail_start(_thread: object) -> None:
        raise RuntimeError('thread unavailable')

    monkeypatch.setattr(capture_module.threading.Thread, 'start', fail_start)
    with pytest.raises(RuntimeError):
        capture.export_async()
    assert not capture.ring
    with pytest.raises(OSError):
        os.fstat(capture.directory_fd)
    assert capture_module._ACTIVE_CAPTURE is None


def test_concurrent_stop_and_pause_start_only_one_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = ChainFrameCapture(tmp_path, 1)
    entered, proceed = Event(), Event()
    starts: list[str] = []
    actual_start = Thread.start

    def hold_start(_thread: object) -> None:
        starts.append('start')
        entered.set()
        assert proceed.wait(3)

    monkeypatch.setattr(capture_module.threading.Thread, 'start', hold_start)
    caller = Thread(target=capture.export_async)
    actual_start(caller)
    assert entered.wait(2)
    capture.export_async(end_reason='paused')
    assert starts == ['start']
    proceed.set()
    caller.join(timeout=3)
    assert not caller.is_alive()
    capture._export()


def test_failed_export_does_not_wait_for_active_slot_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', str(tmp_path))
    capture = capture_from_environment(1, trace_enabled=True)
    assert capture is not None

    def fail_start(_thread: object) -> None:
        raise RuntimeError('thread unavailable')

    monkeypatch.setattr(capture_module.threading.Thread, 'start', fail_start)
    capture_module._ACTIVE_LOCK.acquire()
    try:
        with pytest.raises(RuntimeError):
            capture.export_async()
        assert capture_module._ACTIVE_CAPTURE is None
        assert capture._closed
    finally:
        capture_module._ACTIVE_LOCK.release()


def test_failed_export_during_capture_cleans_up_when_capture_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', str(tmp_path))
    capture = capture_from_environment(1, trace_enabled=True)
    assert capture is not None
    add_frame(capture, 2, np.zeros((8, 8, 3), dtype=np.uint8))
    snapshot = ref(capture.ring[0].pixels)
    fd = capture.directory_fd
    copy_started, allow_copy = Event(), Event()

    class BlockingImage(np.ndarray):
        def copy(self, order: str = 'C') -> np.ndarray:
            copy_started.set()
            assert allow_copy.wait(3)
            return super().copy(order=order)

    image = np.zeros((8, 8, 3), dtype=np.uint8).view(BlockingImage)
    worker = Thread(target=add_frame, args=(capture, 2.1, image))
    worker.start()
    assert copy_started.wait(2)
    close_calls: list[int] = []
    original_close = os.close

    def close(fd_to_close: int) -> None:
        if fd_to_close == fd:
            close_calls.append(fd_to_close)
            assert snapshot() is None
        original_close(fd_to_close)

    monkeypatch.setattr(capture_module.os, 'close', close)
    with monkeypatch.context() as patch:
        def fail_start(_thread: object) -> None:
            raise RuntimeError('thread unavailable')
        patch.setattr(capture_module.threading.Thread, 'start', fail_start)
        with pytest.raises(RuntimeError):
            capture.export_async()
    assert capture.sealed and capture_module._ACTIVE_CAPTURE is capture
    assert capture_from_environment(3, trace_enabled=True) is None
    allow_copy.set()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert not capture.ring and not capture.clips
    assert close_calls == [fd]
    with pytest.raises(OSError):
        os.fstat(fd)
    assert capture_module._ACTIVE_CAPTURE is None
    replacement = capture_from_environment(3, trace_enabled=True)
    assert replacement is not None
    capture._export()
    assert capture_module._ACTIVE_CAPTURE is replacement
    assert close_calls == [fd]
    replacement._export()


def test_export_collision_never_removes_existing_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    existing = tmp_path / 'chain-collision'
    existing.mkdir()
    (existing / 'keep').write_text('existing', encoding='utf-8')
    monkeypatch.setattr(capture_module, 'uuid4', lambda: SimpleNamespace(hex='collision'))
    events = []
    monkeypatch.setattr(capture_module, 'trace_playcover', lambda event, **kw: events.append((event, kw)))
    capture = ChainFrameCapture(tmp_path, 1)
    capture._export()
    assert (existing / 'keep').read_text(encoding='utf-8') == 'existing'
    assert events[0][0] == 'chain_capture_export_failed'


def test_pause_seals_old_session_and_resume_remains_uncovered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', str(tmp_path))
    capture = capture_from_environment(1, trace_enabled=True)
    assert capture is not None
    add_frame(capture, 2, np.zeros((8, 8, 3), dtype=np.uint8))
    capture.offer(1, 2, (('CHAIN_LEFT', '菲欧妮'),))
    closed = Event()
    original_close = capture._close_locked

    def close() -> None:
        original_close()
        closed.set()

    monkeypatch.setattr(capture, '_close_locked', close)
    calls: list[str] = []
    service = SimpleNamespace(started_at=1)

    def resume() -> None:
        calls.append('resume')
        service.started_at = 3

    battle = SimpleNamespace(_chain_frame_capture=capture, state_record_service=service,
                             stop_auto_battle=lambda: calls.append('stop'), resume_auto_battle=resume)
    app = auto_battle_app.AutoBattleApp.__new__(auto_battle_app.AutoBattleApp)
    app.ctx = SimpleNamespace(auto_battle_context=battle)
    app._current_node = SimpleNamespace(cn='画面识别')
    app._chain_capture_paused = False
    events: list[str] = []
    monkeypatch.setattr(auto_battle_app, 'trace_playcover', lambda event, **_: events.append(event))
    app.handle_pause()
    assert battle._chain_frame_capture is None
    app.handle_resume()
    add_frame(capture, 3.1, np.zeros((8, 8, 3), dtype=np.uint8), session=3)
    assert closed.wait(3)
    manifest, _ = read_export(tmp_path)
    assert calls == ['stop', 'resume']
    assert events == ['chain_capture_resume_uncovered']
    assert manifest['session'] == 1 and manifest['session_end_reason'] == 'paused'
    assert manifest['clips'][0]['end_reason'] == 'paused'
    assert [frame['captured_at'] for frame in manifest['frames']] == [2]
    replacement = capture_from_environment(4, trace_enabled=True)
    assert replacement is not None
    replacement._export()


def test_pause_reports_export_start_failure_and_cleans_after_lock_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_CHAIN_CAPTURE_DIR', str(tmp_path))
    capture = capture_from_environment(1, trace_enabled=True)
    assert capture is not None
    add_frame(capture, 2, np.zeros((8, 8, 3), dtype=np.uint8))
    battle = SimpleNamespace(_chain_frame_capture=capture, stop_auto_battle=lambda: None)
    app = auto_battle_app.AutoBattleApp.__new__(auto_battle_app.AutoBattleApp)
    app.ctx = SimpleNamespace(auto_battle_context=battle)
    app._chain_capture_paused = False
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(auto_battle_app, 'trace_playcover',
                        lambda event, **fields: events.append((event, fields['reason'])))

    def fail_start(_thread: object) -> None:
        raise RuntimeError('thread unavailable')

    monkeypatch.setattr(capture_module.threading.Thread, 'start', fail_start)
    capture.lock.acquire()
    try:
        app.handle_pause()
        assert capture_module._ACTIVE_CAPTURE is capture
        assert events == [('chain_capture_export_failed', 'export_start_error')]
    finally:
        capture.lock.release()
    assert battle._chain_frame_capture is None
    assert capture_module._ACTIVE_CAPTURE is None
    assert capture._closed and not capture.ring


def test_runtime_hook_copies_before_recognition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = np.full((8, 8, 3), 23, dtype=np.uint8)
    capture = ChainFrameCapture(tmp_path, 1)
    team = SimpleNamespace(update_agent_lock=Lock(), observed_at=1.5, last_touch_at=1.2,
                           switched_at=1.2, agent_list=[])
    battle = SimpleNamespace(_chain_frame_capture=capture, _stop_generation=4,
                             state_record_service=SimpleNamespace(started_at=1),
                             auto_op=SimpleNamespace(has_targeted_prompts=True),
                             agent_context=SimpleNamespace(team_info=team),
                             record_playcover_capture=lambda _: None)
    controller = SimpleNamespace(special_capture_trace=lambda _: {'backend': 'fixture', 'viewport_px': (0, 0, 8, 8)})
    app = auto_battle_app.AutoBattleApp.__new__(auto_battle_app.AutoBattleApp)
    app.ctx = SimpleNamespace(is_playcover_touch_ui=True, auto_battle_context=battle, controller=controller)
    app._current_node = SimpleNamespace(cn='画面识别')

    def screenshot(self: object) -> np.ndarray:
        app.last_screenshot_time = 2
        return image

    monkeypatch.setattr(auto_battle_app, 'playcover_trace_enabled', lambda: True)
    monkeypatch.setattr(auto_battle_app.ZApplication, 'screenshot', screenshot)
    assert app.screenshot() is image
    crop_image_only(image, Rect(0, 0, 4, 4))[:] = 99
    retained = capture.ring[0]
    assert retained.captured_at == 2 and retained.timing.fields['viewport_px'] == (0, 0, 8, 8)
    assert retained.capture_state['generation'] == 4
    assert retained.capture_state['team_snapshot']['last_touch_at'] == 1.2
    assert np.all(retained.pixels == 23)
    capture._export()
