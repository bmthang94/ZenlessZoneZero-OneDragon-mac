import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('resume', Path(__file__).with_name('resume.py'))
resume = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resume)


class ResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.temp_patch = patch.object(tempfile, 'tempdir', self.temp.name)
        self.temp_patch.start()
        self.addCleanup(self.temp_patch.stop)
        self.target = 'orca_session_id:12345678-1234-1234-1234-123456789abc'

    def execute(self, request: Path, sudo_status: int = 0, send_status: int = 0) -> tuple[int, list]:
        calls = []

        def fake_run(command: list, check: bool) -> object:
            calls.append(command)
            return type('Result', (), {'returncode': sudo_status if len(calls) == 1 else send_status})()

        with patch.object(resume.sys, 'platform', 'darwin'), patch.object(resume.os, 'geteuid', return_value=501), \
             patch.object(resume.sys.stdin, 'isatty', return_value=True), \
             patch.object(resume.sys.stdout, 'isatty', return_value=True), \
             patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_sender', 'ORCA_CLI_COMMAND': 'orca'}), \
             patch.object(resume.subprocess, 'run', side_effect=fake_run), contextlib.redirect_stderr(io.StringIO()):
            return resume.run(request), calls

    def test_success_and_exact_target(self) -> None:
        result, calls = self.execute(resume.prepare(self.target))
        self.assertEqual(result, 0)
        self.assertEqual(calls[0], ['/usr/bin/sudo', '-v'])
        self.assertEqual(calls[1][calls[1].index('--to') + 1], self.target)
        self.assertIn('succeeded', calls[1][calls[1].index('--body') + 1])

    def test_failure_cancel_and_timeout_are_not_success(self) -> None:
        for status in (1, 124, 130):
            with self.subTest(status=status):
                result, calls = self.execute(resume.prepare(self.target), sudo_status=status)
                self.assertEqual(result, 1)
                self.assertIn('failed or cancelled', calls[1][calls[1].index('--body') + 1])

    def test_delayed_success_and_expired_request(self) -> None:
        with patch.object(resume.time, 'time', return_value=1000):
            request = resume.prepare(self.target)
        with patch.object(resume.time, 'time', return_value=1044):
            self.assertEqual(self.execute(request)[0], 0)
        with patch.object(resume.time, 'time', return_value=1000):
            expired = resume.prepare(self.target)
        with patch.object(resume.time, 'time', return_value=4601), self.assertRaises(ValueError):
            self.execute(expired)

    def test_wrong_target_and_duplicate(self) -> None:
        for target in ('bot:home', '@all', 'orca_session_id:wrong', 'term_a;command'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                resume.prepare(target)
        request = resume.prepare(self.target)
        self.execute(request)
        with self.assertRaises(ValueError):
            self.execute(request)

    def test_cancel_and_delivery_failure(self) -> None:
        request = resume.prepare(self.target)
        resume.cancel(request)
        with self.assertRaises(ValueError):
            self.execute(request)
        failed = resume.prepare(self.target)
        result, calls = self.execute(failed, send_status=1)
        self.assertEqual(result, 1)
        self.assertEqual(len(calls), 2)
        with self.assertRaises(ValueError):
            self.execute(failed)

    def test_cancelled_or_expired_during_authentication_does_not_deliver(self) -> None:
        def exercise(scenario: str) -> None:
            with self.subTest(scenario=scenario), patch.object(resume.time, 'time', return_value=1000):
                request = resume.prepare(self.target)
                calls = []

                def authenticate(command: list, check: bool) -> object:
                    calls.append(command)
                    if scenario == 'cancelled':
                        resume.cancel(request)
                    else:
                        clock.return_value = 4601
                    return type('Result', (), {'returncode': 0})()

                with patch.object(resume.sys, 'platform', 'darwin'), \
                     patch.object(resume.os, 'geteuid', return_value=501), \
                     patch.object(resume.sys.stdin, 'isatty', return_value=True), \
                     patch.object(resume.sys.stdout, 'isatty', return_value=True), \
                     patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_sender'}), \
                     patch.object(resume.subprocess, 'run', side_effect=authenticate), \
                     patch.object(resume.time, 'time', return_value=1000) as clock, \
                     contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(resume.run(request), 1)
                self.assertEqual(len(calls), 1)

        for scenario in ('cancelled', 'expired'):
            exercise(scenario)

    def test_dispatch_and_terminal_targets(self) -> None:
        for target in ('term_abc123', 'dispatch:ctx_abc123'):
            with self.subTest(target=target):
                result, calls = self.execute(resume.prepare(target))
                self.assertEqual(result, 0)
                self.assertEqual(calls[1][calls[1].index('--to') + 1], target)


if __name__ == '__main__':
    unittest.main()
