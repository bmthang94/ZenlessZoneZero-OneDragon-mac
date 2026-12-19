"""Boundary tests for the macOS ScreenCaptureKit audio build, load and fallback.

The loader must resolve file paths without creating directories, the audio-only
build path must never touch the HID helper or the Karabiner checkout, and any
build or load failure must surface while the loopback fallback keeps working.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path

import numpy as np
import pytest

from zzz_od.auto_battle import auto_battle_dodge_context as dodge_module
from zzz_od.auto_battle.auto_battle_dodge_context import AudioRecorder

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = REPO_ROOT / 'tools' / 'macos' / 'build_vhid_click_client.sh'
AUDIO_SOURCE = REPO_ROOT / 'tools' / 'macos' / 'sck_audio_capture.mm'
SCK_SYMBOLS = (
    'od_sck_audio_start',
    'od_sck_audio_start_for_window',
    'od_sck_audio_read',
    'od_sck_audio_stop',
    'od_sck_audio_last_error',
)

needs_native_build = pytest.mark.skipif(
    sys.platform != 'darwin'
    or platform.machine() != 'arm64'
    or shutil.which('xcrun') is None,
    reason='requires an Apple Silicon Mac with the Xcode command line tools',
)


class _RecordingLog:
    """Collects log calls so tests can assert on surfaced warnings."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _add(self, level: str, msg: str, args: tuple = ()) -> None:
        text = msg % args[0] if args and isinstance(args[0], dict) else msg
        self.records.append((level, text))

    def warning(self, msg: str, *args, **kwargs) -> None:
        self._add('warning', msg, args)

    def info(self, msg: str, *args, **kwargs) -> None:
        self._add('info', msg, args)

    def debug(self, msg: str, *args, **kwargs) -> None:
        self._add('debug', msg, args)

    def text(self, level: str = 'warning') -> str:
        return '\n'.join(text for lvl, text in self.records if lvl == level)


@pytest.fixture
def recording_log(monkeypatch: pytest.MonkeyPatch) -> _RecordingLog:
    recorder = _RecordingLog()
    monkeypatch.setattr(dodge_module, 'log', recorder)
    return recorder


@pytest.fixture
def work_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated project root used as the OneDragon work directory."""
    root = tmp_path / 'project'
    root.mkdir()
    monkeypatch.setattr(dodge_module.os_utils, 'get_work_dir', lambda: str(root))
    return root


def _install_dir(root: Path) -> Path:
    return root / '.install' / 'macos-vhid'


def _write_script_and_source(root: Path) -> Path:
    script = root / 'tools' / 'macos' / 'build_vhid_click_client.sh'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('#!/bin/bash\nexit 0\n')
    (script.parent / 'sck_audio_capture.mm').write_text('// source\n')
    return script


def _stub_cdll(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    loaded: list[str] = []

    class _Fn:
        argtypes = None
        restype = None

    class _FakeLib:
        def __getattr__(self, name: str) -> _Fn:
            return _Fn()

    def fake_cdll(path: str) -> _FakeLib:
        loaded.append(path)
        return _FakeLib()

    monkeypatch.setattr(dodge_module.ctypes, 'CDLL', fake_cdll)
    return loaded


class TestLoaderPaths:
    def test_missing_build_inputs_do_not_create_directories_at_file_paths(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(
            dodge_module.subprocess, 'run', lambda cmd, **kw: calls.append(cmd)
        )

        assert AudioRecorder._load_macos_sck_audio_lib() is None

        assert calls == []
        assert not (work_dir / 'tools' / 'macos' / 'build_vhid_click_client.sh').exists()
        assert not (_install_dir(work_dir) / 'libod_sck_audio.dylib').exists()

    def test_cold_build_requests_audio_only_and_leaves_no_directory_at_destination(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        script = _write_script_and_source(work_dir)
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs) -> None:
            calls.append(cmd)
            _install_dir(work_dir).mkdir(parents=True)
            assert not (_install_dir(work_dir) / 'libod_sck_audio.dylib').is_dir()
            (_install_dir(work_dir) / 'libod_sck_audio.dylib').write_bytes(b'fake')

        monkeypatch.setattr(dodge_module.subprocess, 'run', fake_run)
        loaded = _stub_cdll(monkeypatch)

        lib = AudioRecorder._load_macos_sck_audio_lib()

        assert lib is not None
        assert calls == [['/bin/bash', str(script), '--audio-only']]
        assert loaded == [str(_install_dir(work_dir) / 'libod_sck_audio.dylib')]

    def test_up_to_date_dylib_loads_without_building(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_script_and_source(work_dir)
        dylib = _install_dir(work_dir) / 'libod_sck_audio.dylib'
        dylib.parent.mkdir(parents=True)
        dylib.write_bytes(b'fake')
        source = work_dir / 'tools' / 'macos' / 'sck_audio_capture.mm'
        os.utime(source, (1_000, 1_000))
        os.utime(dylib, (2_000, 2_000))
        monkeypatch.setattr(
            dodge_module.subprocess, 'run',
            lambda *a, **k: pytest.fail('build must not run for an up-to-date dylib'),
        )
        loaded = _stub_cdll(monkeypatch)

        assert AudioRecorder._load_macos_sck_audio_lib() is not None
        assert loaded == [str(dylib)]


class TestLoaderFailures:
    def test_legacy_directory_destination_is_reported_and_preserved(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_script_and_source(work_dir)
        legacy = _install_dir(work_dir) / 'libod_sck_audio.dylib'
        legacy.mkdir(parents=True)
        nested = legacy / 'libod_sck_audio.dylib.tmp.7957'
        nested.write_bytes(b'user data')
        monkeypatch.setattr(
            dodge_module.subprocess, 'run',
            lambda *a, **k: pytest.fail('build must not run into a directory destination'),
        )
        monkeypatch.setattr(
            dodge_module.ctypes, 'CDLL',
            lambda *a, **k: pytest.fail('a directory must never be loaded'),
        )

        assert AudioRecorder._load_macos_sck_audio_lib() is None

        assert legacy.is_dir()
        assert nested.read_bytes() == b'user data'
        assert 'directory' in recording_log.text()

    def test_build_failure_surfaces_script_output(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_script_and_source(work_dir)

        def failing_run(cmd: list[str], **kwargs) -> None:
            raise subprocess.CalledProcessError(
                1, cmd, output='', stderr='clang: error: linker command failed'
            )

        monkeypatch.setattr(dodge_module.subprocess, 'run', failing_run)

        assert AudioRecorder._load_macos_sck_audio_lib() is None
        assert 'clang: error: linker command failed' in recording_log.text()
        assert not (_install_dir(work_dir) / 'libod_sck_audio.dylib').exists()

    def test_build_timeout_is_reported(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_script_and_source(work_dir)

        def timed_out(cmd: list[str], **kwargs) -> None:
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(dodge_module.subprocess, 'run', timed_out)

        assert AudioRecorder._load_macos_sck_audio_lib() is None
        assert 'timed out' in recording_log.text()

    def test_load_failure_returns_none_so_fallback_can_run(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_script_and_source(work_dir)
        dylib = _install_dir(work_dir) / 'libod_sck_audio.dylib'
        dylib.parent.mkdir(parents=True)
        dylib.write_bytes(b'not a mach-o file')
        os.utime(work_dir / 'tools' / 'macos' / 'sck_audio_capture.mm', (1_000, 1_000))
        os.utime(dylib, (2_000, 2_000))

        assert AudioRecorder._load_macos_sck_audio_lib() is None
        assert str(dylib) in recording_log.text()

    def test_missing_symbol_returns_none(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_script_and_source(work_dir)
        dylib = _install_dir(work_dir) / 'libod_sck_audio.dylib'
        dylib.parent.mkdir(parents=True)
        dylib.write_bytes(b'fake')
        os.utime(work_dir / 'tools' / 'macos' / 'sck_audio_capture.mm', (1_000, 1_000))
        os.utime(dylib, (2_000, 2_000))

        class _Incomplete:
            pass

        monkeypatch.setattr(dodge_module.ctypes, 'CDLL', lambda path: _Incomplete())

        assert AudioRecorder._load_macos_sck_audio_lib() is None
        assert 'od_sck_audio_start' in recording_log.text()


class _FakeMic:
    def __init__(self, name: str, frames: list[list[float]], recorder: AudioRecorder) -> None:
        self.name = name
        self._frames = frames
        self._recorder = recorder
        self.opened = 0

    def recorder(self, samplerate: int, channels: int) -> _FakeMic:
        return self

    def __enter__(self) -> _FakeMic:
        self.opened += 1
        return self

    def __exit__(self, *exc) -> None:
        return None

    def record(self, numframes: int):
        self._recorder.running = False
        return np.array(self._frames, dtype=np.float64)


def _install_fake_soundcard(monkeypatch: pytest.MonkeyPatch, mics: list[_FakeMic]) -> None:
    module = types.ModuleType('soundcard')
    module.all_microphones = lambda include_loopback=False: mics
    monkeypatch.setitem(sys.modules, 'soundcard', module)


class TestFallback:
    def test_unavailable_sck_without_loopback_reports_once_and_stops(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        errors: list[RuntimeError] = []
        recorder = AudioRecorder(error_callback=errors.append)
        recorder.running = True
        _install_fake_soundcard(monkeypatch, [_FakeMic('Built-in Microphone', [[0.0, 0.0]], recorder)])

        recorder._record_loop_macos()

        assert len(errors) == 1
        assert 'BlackHole' in str(errors[0])
        assert recorder.running is False

    def test_unavailable_sck_with_loopback_pushes_mono_samples(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        errors: list[RuntimeError] = []
        recorder = AudioRecorder(error_callback=errors.append)
        recorder.running = True
        recorder.latest_audio = np.zeros(16000)
        mic = _FakeMic('BlackHole 2ch', [[0.2, 0.4], [0.6, 0.8]], recorder)
        _install_fake_soundcard(monkeypatch, [mic])

        recorder._record_loop_macos()

        assert errors == []
        assert mic.opened == 1
        assert recorder.latest_audio[-2:].tolist() == pytest.approx([0.3, 0.7])
        assert recorder.running is False

    def test_available_sck_does_not_open_fallback_when_stream_runs(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Lib:
            def __init__(self) -> None:
                self.stopped = 0

            def od_sck_audio_start(self, rate: int) -> int:
                return 0

            def od_sck_audio_read(self, buf, size: int, timeout: int) -> int:
                recorder.running = False
                return 0

            def od_sck_audio_stop(self) -> None:
                self.stopped += 1

            def od_sck_audio_last_error(self) -> bytes:
                return b''

        lib = _Lib()
        recorder = AudioRecorder()
        recorder.running = True
        monkeypatch.setattr(AudioRecorder, '_load_macos_sck_audio_lib', staticmethod(lambda: lib))
        monkeypatch.setattr(
            recorder, '_record_loop_macos_fallback',
            lambda: pytest.fail('fallback must not run when ScreenCaptureKit streams'),
        )

        recorder._record_loop_macos()

        assert lib.stopped == 1
        assert recorder.running is False

    def test_load_failure_does_not_stop_combat_detection_flow(
        self, work_dir: Path, recording_log: _RecordingLog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        errors: list[RuntimeError] = []
        recorder = AudioRecorder(error_callback=errors.append)
        recorder.running = True
        _write_script_and_source(work_dir)
        dylib = _install_dir(work_dir) / 'libod_sck_audio.dylib'
        dylib.parent.mkdir(parents=True)
        dylib.write_bytes(b'not a mach-o file')
        os.utime(work_dir / 'tools' / 'macos' / 'sck_audio_capture.mm', (1_000, 1_000))
        os.utime(dylib, (2_000, 2_000))
        mic = _FakeMic('BlackHole 2ch', [[0.2, 0.4]], recorder)
        _install_fake_soundcard(monkeypatch, [mic])

        recorder._record_loop_macos()

        assert errors == []
        assert mic.opened == 1


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fingerprint(path: Path) -> tuple[int, int, int, str]:
    info = path.stat()
    return info.st_ino, info.st_mtime_ns, info.st_size, _sha256(path)


@pytest.fixture
def script_tree(tmp_path: Path) -> dict[str, Path]:
    """A scratch project with the real build script, a fake git and a stale helper sentinel."""
    root = tmp_path / 'scratch'
    tools = root / 'tools' / 'macos'
    tools.mkdir(parents=True)
    shutil.copy2(BUILD_SCRIPT, tools / BUILD_SCRIPT.name)
    shutil.copy2(AUDIO_SOURCE, tools / AUDIO_SOURCE.name)

    fake_bin = tmp_path / 'fakebin'
    fake_bin.mkdir()
    git_log = tmp_path / 'git-calls.txt'
    fake_git = fake_bin / 'git'
    fake_git.write_text(f'#!/bin/bash\necho "$@" >> "{git_log}"\nexit 1\n')
    fake_git.chmod(0o755)

    build_dir = root / '.install' / 'macos-vhid'
    build_dir.mkdir(parents=True)
    helper = build_dir / 'vhid-click-client'
    helper.write_bytes(b'stale helper sentinel\x00\x01\x02')
    helper.chmod(0o755)
    os.utime(helper, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    return {
        'root': root,
        'script': tools / BUILD_SCRIPT.name,
        'build_dir': build_dir,
        'helper': helper,
        'fake_bin': fake_bin,
        'git_log': git_log,
    }


def _run_script(tree: dict[str, Path], *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env['PATH'] = f"{tree['fake_bin']}:{env['PATH']}"
    return subprocess.run(
        ['/bin/bash', str(tree['script']), *args],
        capture_output=True, text=True, timeout=180, env=env,
    )


@needs_native_build
class TestAudioOnlyBuildScript:
    def test_cold_audio_build_loads_and_never_touches_helper_or_karabiner(
        self, script_tree: dict[str, Path]
    ) -> None:
        helper_before = _fingerprint(script_tree['helper'])
        dylib = script_tree['build_dir'] / 'libod_sck_audio.dylib'

        result = _run_script(script_tree, '--audio-only')

        assert result.returncode == 0, result.stderr
        assert dylib.is_file() and not dylib.is_dir()
        assert stat.S_IMODE(dylib.stat().st_mode) == 0o755
        assert 'arm64' in subprocess.run(
            ['/usr/bin/lipo', '-archs', str(dylib)], capture_output=True, text=True
        ).stdout
        lib = ctypes.CDLL(str(dylib))
        for symbol in SCK_SYMBOLS:
            assert hasattr(lib, symbol), symbol
        assert _fingerprint(script_tree['helper']) == helper_before
        assert not script_tree['git_log'].exists()
        assert not (script_tree['build_dir'] / 'upstream').exists()
        assert not list(script_tree['build_dir'].glob('*.tmp.*'))

    def test_audio_only_succeeds_without_karabiner_and_is_idempotent(
        self, script_tree: dict[str, Path]
    ) -> None:
        dylib = script_tree['build_dir'] / 'libod_sck_audio.dylib'
        assert _run_script(script_tree, '--audio-only').returncode == 0
        first = _fingerprint(dylib)

        second = _run_script(script_tree, '--audio-only')

        assert second.returncode == 0, second.stderr
        assert _fingerprint(dylib) == first

    def test_directory_destination_is_refused_and_preserved(
        self, script_tree: dict[str, Path]
    ) -> None:
        legacy = script_tree['build_dir'] / 'libod_sck_audio.dylib'
        legacy.mkdir()
        nested = legacy / 'libod_sck_audio.dylib.tmp.7957'
        nested.write_bytes(b'user data')
        helper_before = _fingerprint(script_tree['helper'])

        result = _run_script(script_tree, '--audio-only')

        assert result.returncode != 0
        assert 'directory' in result.stderr
        assert legacy.is_dir()
        assert nested.read_bytes() == b'user data'
        assert [p.name for p in legacy.iterdir()] == [nested.name]
        assert _fingerprint(script_tree['helper']) == helper_before
        assert not script_tree['git_log'].exists()

    def test_unknown_argument_is_rejected_before_any_work(
        self, script_tree: dict[str, Path]
    ) -> None:
        helper_before = _fingerprint(script_tree['helper'])

        result = _run_script(script_tree, '--bogus')

        assert result.returncode == 2
        assert _fingerprint(script_tree['helper']) == helper_before
        assert not script_tree['git_log'].exists()


@needs_native_build
class TestCombinedBuildScript:
    def test_default_mode_still_checks_karabiner_before_the_helper(
        self, script_tree: dict[str, Path]
    ) -> None:
        helper_before = _fingerprint(script_tree['helper'])

        result = _run_script(script_tree)

        assert result.returncode != 0
        assert script_tree['git_log'].read_text().startswith('clone')
        assert not (script_tree['build_dir'] / 'libod_sck_audio.dylib').exists()
        assert _fingerprint(script_tree['helper']) == helper_before
