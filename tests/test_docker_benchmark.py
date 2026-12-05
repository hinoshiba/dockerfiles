import os
import unittest
from unittest.mock import patch

from docker_benchmark import local_endpoint


class DockerBenchmarkEndpointTests(unittest.TestCase):
    def test_remote_docker_context_wins_over_locally_configured_host(self):
        with patch.dict(os.environ, {'DOCKER_CONTEXT': 'remote', 'DOCKER_HOST': 'unix:///tmp/local'}, clear=True), \
             patch('docker_benchmark.output', return_value='ssh://example.invalid') as inspect:
            with self.assertRaisesRegex(ValueError, 'local Docker'):
                local_endpoint()
        self.assertIn('remote', inspect.call_args.args[0])

    def test_selected_local_socket_does_not_need_context_inspection(self):
        with patch.dict(os.environ, {'DOCKER_HOST': 'unix:///tmp/private.sock'}, clear=True), \
             patch('docker_benchmark.output') as inspect:
            self.assertEqual(local_endpoint(), 'unix:///tmp/private.sock')
        inspect.assert_not_called()
