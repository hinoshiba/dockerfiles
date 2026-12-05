import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import rootless_docker


class RootlessSocketTests(unittest.TestCase):
    def setUp(self):
        self.enter(patch('rootless_docker.sys.platform', 'linux'))
        self.enter(patch('rootless_docker.os.getuid', return_value=1001))
        self.enter(patch.dict(os.environ, {'DOCKER_HOST': 'unix:///client.sock'}, clear=True))
        self.enter(patch('rootless_docker.socket.SO_PEERCRED', 17, create=True))
        self.socket = self.enter(patch('rootless_docker.socket.socket'))
        self.connection = self.socket.return_value.__enter__.return_value
        self.connection.getsockopt.return_value = struct.pack('iII', 42, 1001, 1001)
        self.connection.getpeername.return_value = '/run/user/1001/docker.sock'
        self.proc = self.enter(patch.object(Path, 'read_text', side_effect=['dockerd\n', '0 1001 1\n1 100000 65536\n']))
        self.run = self.enter(patch('rootless_docker.subprocess.run'))

    def enter(self, patcher):
        instance = patcher.start()
        self.addCleanup(patcher.stop)
        return instance

    def test_uses_the_daemons_bound_name_not_a_client_alias(self):
        self.assertEqual(rootless_docker.daemon_socket('docker'), '/run/user/1001/docker.sock')
        self.connection.connect.assert_called_once_with('/client.sock')
        self.run.assert_not_called()

    def test_context_wins_over_docker_host(self):
        os.environ['DOCKER_CONTEXT'] = 'selected'
        self.run.return_value = subprocess.CompletedProcess([], 0, 'unix:///selected.sock\n')
        self.assertEqual(rootless_docker.daemon_socket('docker'), '/run/user/1001/docker.sock')
        self.assertIn('selected', self.run.call_args.args[0])
        self.connection.connect.assert_called_once_with('/selected.sock')

    def test_skips_standard_and_remote_daemons_without_additional_queries(self):
        for host in ('unix:///var/run/docker.sock', 'unix:///run/docker.sock', 'tcp://daemon:2376', 'ssh://example'):
            with self.subTest(host=host), patch.dict(os.environ, DOCKER_HOST=host):
                self.assertEqual(rootless_docker.daemon_socket('docker'), '')
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'XDG_RUNTIME_DIR': directory}, clear=True):
            self.assertEqual(rootless_docker.daemon_socket('docker'), '')
            with patch.dict(os.environ, DOCKER_CONTEXT='default'):
                self.assertEqual(rootless_docker.daemon_socket('docker'), '')
        self.socket.assert_not_called()
        self.run.assert_not_called()

    def test_rejects_unverified_sockets(self):
        for uid, comm, mapping in [(0, 'dockerd', '0 0 4294967295'), (1001, 'ssh', '0 1001 1'),
                                   (1001, 'dockerd', '0 100000 65536')]:
            with self.subTest(uid=uid, comm=comm, mapping=mapping):
                self.connection.getsockopt.return_value = struct.pack('iII', 42, uid, 1001)
                self.proc.side_effect = [comm, mapping]
                self.assertEqual(rootless_docker.daemon_socket('docker'), '')

    def test_hidden_process_details_do_not_change_the_bind(self):
        self.proc.side_effect = PermissionError()
        self.assertEqual(rootless_docker.daemon_socket('docker'), '')
