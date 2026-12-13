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

        with patch.object(resume, 'preflight', return_value=('orca', 'term_sender')), \
             patch.object(resume.subprocess, 'run', side_effect=fake_run), contextlib.redirect_stderr(io.StringIO()):
            return resume.run(request), calls

    def test_success_and_exact_target(self) -> None:
        result, calls = self.execute(resume.prepare(self.target))
        self.assertEqual(result, 0)
        self.assertEqual(calls[0], ['/usr/bin/sudo', '-v'])
        self.assertEqual(calls[1][calls[1].index('--to') + 1], self.target)
        self.assertEqual(calls[1][calls[1].index('--environment') + 1], 'local')
        self.assertEqual(calls[1][calls[1].index('--from') + 1], 'term_sender')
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

                with patch.object(resume, 'preflight', return_value=('orca', 'term_sender')), \
                     patch.object(resume.subprocess, 'run', side_effect=authenticate), \
                     patch.object(resume.time, 'time', return_value=1000) as clock, \
                     contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(resume.run(request), 1)
                self.assertEqual(len(calls), 1)

        for scenario in ('cancelled', 'expired'):
            exercise(scenario)

    def test_preflight_rejects_bad_identity_without_claiming(self) -> None:
        request = resume.prepare(self.target)
        good = {'ORCA_TERMINAL_HANDLE': 'term_sender', 'ORCA_TAB_ID': 'tab',
                'ORCA_PANE_KEY': 'tab:pane', 'ORCA_CLI_COMMAND': 'orca'}
        for change in ({'ORCA_TERMINAL_HANDLE': ''}, {'ORCA_TERMINAL_HANDLE': 'bad'},
                       {'ORCA_PANE_KEY': 'wrong:pane'}, {'ORCA_AGENT_SESSION_ID': 'conflict'}):
            env = dict(good, **change)
            with self.subTest(change=change), patch.dict(os.environ, env, clear=True), \
                 patch.object(resume.sys, 'platform', 'darwin'), \
                 patch.object(resume.os, 'geteuid', return_value=501), \
                 patch.object(resume.os, 'isatty', return_value=True), \
                 patch.object(resume.os, 'ttyname', return_value='/dev/ttys004'), \
                 patch.object(resume.os, 'tcgetpgrp', return_value=1), \
                 patch.object(resume.os, 'getpgrp', return_value=1), self.assertRaises(ValueError):
                resume.run(request)
            self.assertFalse((request / 'claimed').exists())
        self.assertEqual(self.execute(request)[0], 0)

    def test_wrong_tty_can_retry_and_local_show_overrides_host(self) -> None:
        request = resume.prepare(self.target)
        env = {'ORCA_TERMINAL_HANDLE': 'term_sender', 'ORCA_TAB_ID': 'tab',
               'ORCA_PANE_KEY': 'tab:pane', 'ORCA_CLI_COMMAND': 'orca',
               'ORCA_ENVIRONMENT': 'remote', 'ORCA_PAIRING_CODE': 'remote'}
        with patch.dict(os.environ, env, clear=True), patch.object(resume.sys, 'platform', 'darwin'), \
             patch.object(resume.os, 'geteuid', return_value=501), \
             patch.object(resume.os, 'isatty', return_value=False), self.assertRaises(ValueError):
            resume.run(request)
        self.assertFalse((request / 'claimed').exists())
        with patch.dict(os.environ, env, clear=True), patch.object(resume.sys, 'platform', 'darwin'), \
             patch.object(resume.os, 'geteuid', return_value=501), \
             patch.object(resume.os, 'isatty', return_value=True), \
             patch.object(resume.os, 'ttyname', return_value='/dev/ttys004'), \
             patch.object(resume.os, 'tcgetpgrp', return_value=1), \
             patch.object(resume.os, 'getpgrp', return_value=1), \
             patch.object(resume.subprocess, 'run') as checked:
            checked.return_value.returncode = 0
            self.assertEqual(resume.preflight(), ('orca', 'term_sender'))
            args = checked.call_args.args[0]
            self.assertEqual(args[args.index('--environment') + 1], 'local')
        self.assertEqual(self.execute(request)[0], 0)

    def test_unrecognized_terminal_is_not_claimed(self) -> None:
        request = resume.prepare(self.target)
        env = {'ORCA_TERMINAL_HANDLE': 'term_missing', 'ORCA_TAB_ID': 'tab', 'ORCA_PANE_KEY': 'tab:pane'}
        with patch.dict(os.environ, env, clear=True), patch.object(resume.sys, 'platform', 'darwin'), \
             patch.object(resume.os, 'geteuid', return_value=501), \
             patch.object(resume.os, 'isatty', return_value=True), \
             patch.object(resume.os, 'ttyname', return_value='/dev/ttys004'), \
             patch.object(resume.os, 'tcgetpgrp', return_value=1), \
             patch.object(resume.os, 'getpgrp', return_value=1), \
             patch.object(resume.subprocess, 'run') as checked:
            checked.return_value.returncode = 1
            with self.assertRaises(ValueError):
                resume.run(request)
        self.assertFalse((request / 'claimed').exists())

    def test_dispatch_and_terminal_targets(self) -> None:
        for target in ('term_abc123', 'dispatch:ctx_abc123'):
            with self.subTest(target=target):
                result, calls = self.execute(resume.prepare(target))
                self.assertEqual(result, 0)
                self.assertEqual(calls[1][calls[1].index('--to') + 1], target)


if __name__ == '__main__':
    unittest.main()
