import concurrent.futures
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / 'dockerfiles/claude-codex/setup_cached_claude.py'
spec = importlib.util.spec_from_file_location('cached_claude', SCRIPT)
cached_claude = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cached_claude)


class CachedClaudeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name) / 'home with space'
        home.mkdir()
        self.command = home / '.local/bin/claude'
        self.installed = home / '.claude/.dockerfiles-tools/test-arch/claude'
        for mock in (patch.dict(os.environ, HOME=str(home)),
                     patch.object(cached_claude.platform, 'machine', return_value='test-arch'),
                     patch.object(cached_claude.os, 'geteuid', return_value=501)):
            mock.start()
            self.addCleanup(mock.stop)
        self.addCleanup(os.umask, os.umask(0o077))

    def install_fixture(self, command, **kwargs):
        if command[0] == 'npm':
            prefix = Path(command[command.index('--prefix') + 1])
            (prefix / 'bin').mkdir()
            binary = prefix / 'bin/claude'
            binary.write_text('#!/bin/sh\necho "fixture"\n')
            binary.chmod(0o755)
            return
        self.assertEqual(command[1:], ['--version'])
        self.assertTrue(os.access(command[0], os.X_OK))

    def test_first_install_warm_launch_and_private_permissions(self):
        with patch.object(cached_claude.subprocess, 'run', side_effect=self.install_fixture) as run:
            cached_claude.prepare('cached')
            self.assertEqual(run.call_count, 2)
            cached_claude.prepare('cached')
            self.assertEqual(run.call_count, 2)
        self.assertTrue(self.command.samefile(self.installed))
        self.assertEqual(self.installed.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.installed.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(subprocess.check_output([self.installed], text=True), 'fixture\n')

    def test_failed_first_install_and_refresh_preserve_retry_and_last_good_binary(self):
        def reject_version(command, **kwargs):
            self.install_fixture(command, **kwargs)
            if command[0] != 'npm':
                raise subprocess.CalledProcessError(1, command)
        with patch.object(cached_claude.subprocess, 'run', side_effect=reject_version):
            with self.assertRaises(subprocess.CalledProcessError):
                cached_claude.prepare('cached')
        self.assertFalse(self.installed.exists())
        with patch.object(cached_claude.subprocess, 'run', side_effect=self.install_fixture):
            cached_claude.prepare('cached')
        original = self.installed.stat().st_ino
        with patch.object(cached_claude.subprocess, 'run', side_effect=reject_version):
            with self.assertRaises(subprocess.CalledProcessError):
                cached_claude.prepare('refresh')
        self.assertEqual(self.installed.stat().st_ino, original)
        self.assertEqual(list(self.installed.parent.iterdir()), [self.installed])
        with patch.object(cached_claude.subprocess, 'run', side_effect=self.install_fixture):
            cached_claude.prepare('refresh')
        self.assertNotEqual(self.installed.stat().st_ino, original)

    def test_late_initializer_preserves_a_concurrent_refresh(self):
        started = threading.Event()
        resume = threading.Event()

        def install(command, **kwargs):
            if command[0] == 'npm' and threading.current_thread() is not threading.main_thread():
                started.set()
                self.assertTrue(resume.wait(5))
            self.install_fixture(command, **kwargs)

        with patch.object(cached_claude.subprocess, 'run', side_effect=install), \
                concurrent.futures.ThreadPoolExecutor(max_workers=1) as worker:
            first_launch = worker.submit(cached_claude.prepare, 'cached')
            try:
                self.assertTrue(started.wait(5))
                cached_claude.prepare('refresh')
                current = self.installed.stat().st_ino
            finally:
                resume.set()
            first_launch.result(timeout=5)
        self.assertEqual(self.installed.stat().st_ino, current)

    def test_existing_guest_command_is_preserved(self):
        self.command.parent.mkdir(parents=True)
        self.command.write_text('user command')
        with patch.object(cached_claude.subprocess, 'run', side_effect=self.install_fixture):
            with self.assertRaisesRegex(RuntimeError, 'existing'):
                cached_claude.prepare('cached')
        self.assertEqual(self.command.read_text(), 'user command')

    def test_root_is_rejected_before_accessing_user_cache(self):
        with patch.object(cached_claude.os, 'geteuid', return_value=0), \
                patch.object(cached_claude.subprocess, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'guest user'):
                cached_claude.prepare('cached')
        run.assert_not_called()
        self.assertFalse(self.installed.parent.exists())
