"""Bounded, opt-in snapshots for diagnosing PlayCover Chain recognition."""
from __future__ import annotations

import json
import os
import shutil
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import cv2
from cv2.typing import MatLike

from zzz_od.auto_battle.playcover_prompts import PlayCoverCaptureTiming
from zzz_od.controller.button_dispatch import trace_playcover

_PRE_SECONDS = 2.5
_POST_SECONDS = 5.0
_MAX_FRAMES = 128
_MAX_BYTES = 768 * 1024 * 1024
# Reserve space for one RGB conversion and encoded PNG during export.
_EXPORT_RESERVE = 24 * 1024 * 1024
_REPO_ROOT = Path(__file__).resolve().parents[3]
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_CAPTURE: ChainFrameCapture | None = None


@dataclass(slots=True, eq=False)
class _Frame:
    index: int
    captured_at: float
    pixels: MatLike
    timing: PlayCoverCaptureTiming
    capture_state: dict[str, object]


@dataclass(slots=True)
class _Clip:
    kind: str
    offer_at: float
    frames: list[_Frame]
    targets: tuple[tuple[str, str], ...]
    ended_at: float | None = None
    end_reason: str | None = None
    confirmed_at: float | None = None
    gaps: list[str] = field(default_factory=list)


class _CaptureLock:
    """Run deferred cleanup after the current lock holder releases ownership."""

    def __init__(self, owner: ChainFrameCapture) -> None:
        self.raw = threading.Lock()
        self.owner = owner

    def acquire(self, blocking: bool = True) -> bool:
        return self.raw.acquire(blocking=blocking)

    def release(self) -> None:
        self.raw.release()
        self.owner._cleanup_failed_export()

    def __enter__(self) -> _CaptureLock:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


class ChainFrameCapture:
    """Keep bounded snapshots; no disk work or blocking locks on capture paths."""

    def __init__(self, directory: Path, session: float, *, max_frames: int = _MAX_FRAMES,
                 max_bytes: int = _MAX_BYTES) -> None:
        directory = directory.expanduser().resolve(strict=True)
        if not directory.is_dir() or directory == _REPO_ROOT or _REPO_ROOT in directory.parents:
            raise ValueError('capture directory must be an existing directory outside the checkout')
        self.directory = directory
        self.directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.session = session
        self.max_frames = max_frames
        self.max_bytes = max_bytes
        self.lock = _CaptureLock(self)
        self._seal_lock = threading.Lock()
        self.ring: deque[_Frame] = deque()
        self.clips: list[_Clip] = []
        self.index = 0
        self.high_water_bytes = 0
        self.high_water_frames = 0
        self.drops: dict[str, int] = {}
        self.drop_events: list[dict[str, object]] = []
        self.sealed = False
        self._cleanup_requested = False
        self._closed = False
        self._exporting = False
        self.end_reason = 'session_ended'
        self.confirmed_at: float | None = None

    def _drop(self, reason: str, captured_at: float | None = None) -> None:
        self.drops[reason] = self.drops.get(reason, 0) + 1
        if len(self.drop_events) < 256:
            self.drop_events.append({'reason': reason, 'captured_at': captured_at})

    def note_capture_error(self) -> None:
        self._drop('capture_source_error')

    def _unique(self) -> set[_Frame]:
        return set(self.ring).union(*(set(clip.frames) for clip in self.clips))

    def capture(self, session: float, timing: PlayCoverCaptureTiming, screen: MatLike | None,
                capture_state: dict[str, object]) -> None:
        if self.sealed:
            return
        if session != self.session:
            self._drop('session_or_sealed', timing.captured_at)
            return
        if not self.lock.acquire(blocking=False):
            self._drop('capture_lock_busy', timing.captured_at)
            return
        try:
            if self.sealed:
                return
            stamp = timing.captured_at
            if stamp < session:
                self._drop('frame_before_session', stamp)
                return
            for clip in self.clips:
                if clip.end_reason is None and stamp - clip.offer_at > _POST_SECONDS:
                    clip.end_reason = 'post_timeout'
            if screen is None:
                self._drop('capture_missing', stamp)
                for clip in self.clips:
                    if clip.end_reason is None and 'capture_missing' not in clip.gaps:
                        clip.gaps.append('capture_missing')
                return
            while len(self.ring) > 1 and stamp - self.ring[1].captured_at >= _PRE_SECONDS:
                self.ring.popleft()
            if self.ring and stamp <= self.ring[-1].captured_at:
                self._drop('duplicate_or_out_of_order', stamp)
                return
            retained = self._unique()
            used = sum(frame.pixels.nbytes for frame in retained)
            if (len(retained) >= self.max_frames or screen.nbytes + used + _EXPORT_RESERVE > self.max_bytes
                    or screen.nbytes > _EXPORT_RESERVE // 3):
                self._drop('frame_or_byte_limit', stamp)
                for clip in self.clips:
                    if clip.end_reason is None and 'frame_or_byte_limit' not in clip.gaps:
                        clip.gaps.append('frame_or_byte_limit')
                return
            pixels = screen.copy()
            pixels.flags.writeable = False
            self.index += 1
            frame = _Frame(self.index, stamp, pixels, timing, capture_state)
            self.ring.append(frame)
            for clip in self.clips:
                if clip.end_reason is None:
                    clip.frames.append(frame)
            retained = self._unique()
            self.high_water_bytes = max(self.high_water_bytes, sum(item.pixels.nbytes for item in retained))
            self.high_water_frames = max(self.high_water_frames, len(retained))
        except Exception:
            self._drop('capture_error', timing.captured_at)
        finally:
            # Do not retain snapshots after deferred cleanup releases the active slot.
            retained = frame = pixels = clip = None
            self.lock.release()

    def offer(self, session: float, captured_at: float, targets: tuple[tuple[str, str], ...]) -> None:
        if self.sealed:
            return
        if session != self.session:
            self._drop('offer_session_or_sealed', captured_at)
            return
        if not self.lock.acquire(blocking=False):
            self._drop('offer_lock_busy', captured_at)
            return
        try:
            if self.sealed:
                return
            if self.clips and self.clips[-1].end_reason is None:
                return
            if (len(self.clips) >= 2 or (self.clips and self.clips[-1].end_reason != 'observed_hud')
                    or (not self.clips and not any(name == '菲欧妮' for _, name in targets))):
                return
            frame = next((item for item in self.ring if item.captured_at == captured_at), None)
            if frame is None:
                self._drop('offer_frame_missing', captured_at)
                return
            frames = [item for item in self.ring if item.captured_at <= captured_at]
            clip = _Clip('phoenix' if not self.clips else 'comparator_candidate', captured_at, frames, targets)
            if not frames or frames[0].captured_at > captured_at - _PRE_SECONDS:
                clip.gaps.append('pre_roll_incomplete')
            self.clips.append(clip)
        finally:
            frames = frame = clip = None
            self.lock.release()

    def confirm(self, session: float, captured_at: float) -> None:
        if session != self.session or self.sealed:
            return
        if not self.lock.acquire(blocking=False):
            self._drop('confirmation_lock_busy', captured_at)
            return
        try:
            if self.sealed:
                return
            self.confirmed_at = captured_at
        finally:
            self.lock.release()

    def resumed_hud(self, session: float, captured_at: float) -> None:
        if session != self.session or self.sealed:
            return
        if not self.lock.acquire(blocking=False):
            self._drop('hud_lock_busy', captured_at)
            return
        try:
            if self.sealed:
                return
            if not self.clips or self.clips[-1].end_reason is not None:
                return
            clip = self.clips[-1]
            if captured_at <= clip.offer_at:
                return
            frame = next((item for item in self.ring if item.captured_at == captured_at), None)
            if frame is None:
                clip.gaps.append('resumed_hud_frame_missing')
            elif frame not in clip.frames:
                clip.frames.append(frame)
            clip.confirmed_at = captured_at if self.confirmed_at == captured_at else None
            clip.ended_at = captured_at
            clip.end_reason = 'observed_hud'
        finally:
            frame = clip = None
            self.lock.release()

    def _close_locked(self) -> None:
        """Release this collector once while holding its raw lock."""
        if self._closed:
            return
        self._closed = True
        self.ring.clear()
        self.clips.clear()
        try:
            os.close(self.directory_fd)
        except OSError as exc:
            trace_playcover('chain_capture_cleanup_failed', session=self.session, error=type(exc).__name__)
        finally:
            # A factory cannot replace this active collector before this assignment:
            # it rejects the active slot until the resources above are released.
            global _ACTIVE_CAPTURE
            if _ACTIVE_CAPTURE is self:
                _ACTIVE_CAPTURE = None

    def _cleanup_failed_export(self) -> None:
        if not self._cleanup_requested or not self.lock.raw.acquire(blocking=False):
            return
        try:
            if not self._exporting:
                self._close_locked()
        finally:
            self.lock.raw.release()

    def export_async(self, *, end_reason: str = 'session_ended') -> None:
        if not self._seal_lock.acquire(blocking=False):
            return
        try:
            if self.sealed:
                return
            self.sealed = True
            self.end_reason = end_reason
            try:
                threading.Thread(target=self._export, name='od-chain-frame-export', daemon=True).start()
            except Exception:
                self._cleanup_requested = True
                self._cleanup_failed_export()
                raise
        finally:
            self._seal_lock.release()

    def _export(self) -> None:
        staging: str | None = None
        child_fd: int | None = None
        frames: list[_Frame] = []
        try:
            with self.lock:
                if self._closed:
                    return
                self._exporting = True
                for clip in self.clips:
                    if clip.end_reason is None:
                        clip.end_reason = self.end_reason
                if not self.clips:
                    self._drop('no_qualifying_offer')
                frames = sorted({frame for clip in self.clips for frame in clip.frames}, key=lambda frame: frame.index)
                name = f'chain-{uuid4().hex}'
                os.mkdir(name, mode=0o700, dir_fd=self.directory_fd)
                staging = name
                child_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.directory_fd)
                entries = []
                for frame in frames:
                    filename = f'frame-{frame.index:06d}.png'
                    ok, encoded = cv2.imencode('.png', cv2.cvtColor(frame.pixels, cv2.COLOR_RGB2BGR))
                    if not ok:
                        raise OSError('PNG encoding failed')
                    fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=child_fd)
                    with os.fdopen(fd, 'wb') as output:
                        output.write(encoded)
                    del encoded
                    timing = frame.timing.snapshot(include_geometry=True)
                    route = timing.get('chain_route')
                    expected = 'agent_result' if route == 'battle_hud' else 'chain_timer_result' if route == 'selector' else None
                    entries.append({'id': frame.index, 'captured_at': frame.captured_at, 'file': filename,
                                    'capture_state': frame.capture_state, 'timing': timing,
                                    'metadata_status': 'phase_pending_or_missing' if expected is None or expected not in timing
                                    else 'phase_recorded_non_atomic'})
                clips = [{'kind': clip.kind, 'offer_at': clip.offer_at, 'targets': clip.targets,
                          'frame_ids': [frame.index for frame in clip.frames], 'end_reason': clip.end_reason,
                          'ended_at': clip.ended_at, 'confirmed_at': clip.confirmed_at, 'gaps': clip.gaps,
                          'confirmation_scope': 'tracker confirmation; verify Chain input in trace'}
                         for clip in self.clips]
                manifest = {'schema': 1, 'session': self.session, 'session_end_reason': self.end_reason,
                            'frames': entries, 'clips': clips,
                            'drops': self.drops, 'drop_events': self.drop_events,
                            'drop_events_truncated': sum(self.drops.values()) > len(self.drop_events),
                            'max_frames': self.max_frames, 'max_bytes': self.max_bytes,
                            'export_reserve_bytes': _EXPORT_RESERVE, 'high_water_bytes': self.high_water_bytes,
                            'high_water_frames': self.high_water_frames,
                            'phase_snapshots': 'non_atomic; join trace by session and captured_at',
                            'comparator_status': 'requires_trace_confirmation' if any(
                                c['kind'] == 'comparator_candidate' and c['confirmed_at'] is not None for c in clips
                            ) else 'not_confirmed'}
                fd = os.open('manifest.json.tmp', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=child_fd)
                with os.fdopen(fd, 'w', encoding='utf-8') as output:
                    json.dump(manifest, output, ensure_ascii=False, indent=2)
                os.link('manifest.json.tmp', 'manifest.json', src_dir_fd=child_fd, dst_dir_fd=child_fd)
                os.unlink('manifest.json.tmp', dir_fd=child_fd)
                staging = None
                trace_playcover('chain_capture_exported', session=self.session, directory=name,
                                frames=len(frames), drops=self.drops)
        except Exception as exc:
            if staging is not None:
                shutil.rmtree(staging, dir_fd=self.directory_fd, ignore_errors=True)
            trace_playcover('chain_capture_export_failed', session=self.session, error=type(exc).__name__)
        finally:
            if child_fd is not None:
                os.close(child_fd)
            # Release export's local references before permitting another collector.
            frames.clear()
            frame = clip = None
            with self.lock:
                self._exporting = False
                self._close_locked()


def capture_from_environment(session: float, *, trace_enabled: bool) -> ChainFrameCapture | None:
    global _ACTIVE_CAPTURE
    directory = os.environ.get('OD_PLAYCOVER_CHAIN_CAPTURE_DIR')
    if not trace_enabled or not directory:
        return None
    if not _ACTIVE_LOCK.acquire(blocking=False):
        trace_playcover('chain_capture_disabled', reason='capture_busy')
        return None
    try:
        if _ACTIVE_CAPTURE is not None:
            trace_playcover('chain_capture_disabled', reason='capture_or_export_active')
            return None
        _ACTIVE_CAPTURE = ChainFrameCapture(Path(directory), session)
        return _ACTIVE_CAPTURE
    except Exception as exc:
        trace_playcover('chain_capture_disabled', reason=type(exc).__name__)
        return None
    finally:
        _ACTIVE_LOCK.release()
