import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('first_command', Path(__file__).with_name('benchmark-cold-first-command.py'))
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


class PrivateAppleEndpointTests(unittest.TestCase):
    def test_running_or_registered_endpoint_is_left_alone(self):
        for state in ('running', 'not running'):
            with self.subTest(state=state), patch.object(benchmark, 'status', return_value={'status': state}), \
                    patch.object(benchmark, 'run') as cli:
                with self.assertRaisesRegex(RuntimeError, 'registered'):
                    benchmark.ensure_available()
                cli.assert_not_called()

    def test_registered_plugin_with_no_apiserver_is_left_alone(self):
        with patch.object(benchmark, 'status', return_value={'status': 'unregistered'}), \
                patch.object(benchmark, 'run', return_value='- 0 com.apple.container.core.container-core-images') as cli:
            with self.assertRaisesRegex(RuntimeError, 'launchd'):
                benchmark.ensure_available()
            cli.assert_called_once_with(['launchctl', 'list'])

    def test_teardown_refuses_a_different_service_or_foreign_guest(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            app = root / 'app'
            project = root / 'work'
            with patch.object(benchmark, 'status', return_value={'status': 'running', 'appRoot': '/other/service'}), \
                    patch.object(benchmark, 'run') as cli:
                with self.assertRaisesRegex(RuntimeError, 'Retaining'):
                    benchmark.release(root, app, project)
                cli.assert_not_called()
            foreign = [{'id': 'other', 'configuration': {'initProcess': {'workingDirectory': '/other'}, 'mounts': []}}]
            with patch.object(benchmark, 'owns', return_value=True), \
                    patch.object(benchmark, 'run', return_value=json.dumps(foreign)) as cli:
                with self.assertRaisesRegex(RuntimeError, 'Another guest'):
                    benchmark.release(root, app, project)
                cli.assert_called_once_with(['container', 'ls', '--all', '--format', 'json'])
            self.assertTrue(root.is_dir())

    def test_owned_idle_endpoint_is_stopped_before_deleting_private_files(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / 'private'
            root.mkdir()
            with patch.object(benchmark, 'owns', return_value=True), \
                    patch.object(benchmark, 'status', return_value={'status': 'unregistered'}), \
                    patch.object(benchmark, 'run', side_effect=['[]', '[]', '']) as cli:
                benchmark.release(root, root / 'app', root / 'work')
                self.assertEqual(cli.call_args.args[0], ['container', 'system', 'stop'])
            self.assertFalse(root.exists())


class GuestReceiptTests(unittest.TestCase):
    def test_requires_confirmed_second_command_when_requested(self):
        # A failed plugin check after the real executable prints its version must
        # never yield a successful trial.
        partial = 'DF_TOOL_VERSION codex codex-cli 1.0\nDF_GUEST_RX 13\nDF_FIRST_OK\nDF_TOOL_VERSION claude 2.0 (Claude Code)'
        args = [sys.executable, '-c', f'print({partial!r})']
        with self.assertRaisesRegex(RuntimeError, 'First guest command failed'):
            benchmark.first_command(args, None, None, True)
        _, first = benchmark.first_command(args, None, None, False)
        self.assertEqual(first['guestReceivedBytes'], 13)
        self.assertEqual(first['versions'], ['codex-cli 1.0'])

    def test_second_command_receipt_keeps_first_command_metrics(self):
        output = ('DF_TOOL_VERSION codex codex-cli 1.0\nDF_GUEST_RX 13\nDF_FIRST_OK\n'
                  'DF_TOOL_VERSION claude 2.0 (Claude Code)\nDF_BOTH_RX 170\nDF_BOTH_OK')
        args = [sys.executable, '-c', f'print({output!r})']
        _, result = benchmark.first_command(args, None, None, True)
        self.assertEqual(result['aiVersions']['claude'], '2.0 (Claude Code)')
        self.assertEqual(result['bothGuestReceivedBytes'], 170)
        self.assertGreaterEqual(result['bothCommandsSeconds'], result['commandSeconds'])
