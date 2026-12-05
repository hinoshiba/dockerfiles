from contextlib import nullcontext
import importlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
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


class DockerFirstUsableTests(unittest.TestCase):
    def test_completed_sample_survives_a_later_digest_change(self):
        benchmark = importlib.import_module('benchmark-docker-first-usable')
        digest = 'sha256:' + 'a' * 64
        for pin in (False, True):
            with self.subTest(pin=pin), tempfile.TemporaryDirectory() as directory:
                report = Path(directory) / 'times.json'
                argv = ['benchmark', '--revision', 'HEAD', '--tag', '202648', '--digest', digest,
                        '--output', str(report), '--warm-runs', '1']
                if pin:
                    argv.append('--pin')
                with patch('sys.argv', argv), patch.object(benchmark.os, 'getuid', return_value=501), \
                     patch.object(benchmark, 'local_endpoint', return_value='unix:///tmp/bench'), \
                     patch.object(benchmark, 'snapshot', return_value='source'), \
                     patch.object(benchmark, 'daemon', return_value=nullcontext({})), \
                     patch.object(benchmark, 'output', return_value='linux/arm64'), \
                     patch.object(benchmark, 'measure', side_effect=[1.0, RuntimeError('tag moved')]) as measure:
                    with self.assertRaisesRegex(RuntimeError, 'tag moved'):
                        benchmark.main()
                data = json.loads(report.read_text())
                tag = '202648@' + digest if pin else '202648'
                self.assertEqual(data['image'], 'hinoshiba/workbench:' + tag)
                self.assertEqual(measure.call_args.args[3:5], (tag, digest))
                self.assertFalse(data['complete'])
                self.assertEqual(data['samples'], [{'imageStore': 'empty', 'seconds': 1.0}])


class DockerRetainedGuestTests(unittest.TestCase):
    def test_unverified_images_fail_before_contacting_the_daemon(self):
        benchmark = importlib.import_module('benchmark-docker-reattach')
        older = 'sha256:ad14403d69a2526913c0527db794b6e6c620bb74541c669f8ae84ae6fc3f3452'
        for image in ('hinoshiba/workbench:latest', 'hinoshiba/workbench:202648@' + older,
                      'other/workbench:latest@' + benchmark.MULTIARCH_DIGEST):
            with self.subTest(image=image), patch.object(benchmark, 'local_endpoint') as endpoint:
                with self.assertRaisesRegex(ValueError, 'verified immutable'):
                    benchmark.benchmark(SimpleNamespace(image=image), None)
                endpoint.assert_not_called()

    def test_measured_guests_retain_the_digest_in_the_make_tag(self):
        benchmark = importlib.import_module('benchmark-docker-reattach')
        mac_image = 'hinoshiba/workbench:latest@' + benchmark.MAC_MEASUREMENT_DIGEST
        self.assertEqual(benchmark.verified_guest_tag(benchmark.DEFAULT_IMAGE), '202648@' + benchmark.MULTIARCH_DIGEST)
        self.assertEqual(benchmark.verified_guest_tag(mac_image), 'latest@' + benchmark.MAC_MEASUREMENT_DIGEST)
