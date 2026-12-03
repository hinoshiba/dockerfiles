"""Keep standalone Docker build contexts and generated Makefiles on the same pip trust policy."""
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


DOCKERFILES = Path(__file__).resolve().parents[1] / 'dockerfiles'
CONSUMERS = (
    'shared/Dockerfile',
    'python/Dockerfile',
    'cvemaker/Dockerfile',
    'workbench/templates/common.mk',
)
BOOTSTRAP = re.compile(r"'(pip==([0-9.]+) --hash=sha256:([0-9a-f]{64}))'")


class PipCooldownTests(unittest.TestCase):
    def test_each_build_context_and_generated_template_verify_the_same_wheel(self):
        pins = set()
        for name in CONSUMERS:
            with self.subTest(name=name):
                code = (DOCKERFILES / name).read_text().replace('\\\n', ' ')
                calls = [part for part in re.split(r'&&|\n', code)
                         if re.search(r'\bpip(?:\$\{PYTHON_MAJOR\})? install ', part)]
                bootstrap, *resolutions = calls
                match = BOOTSTRAP.search(bootstrap)
                self.assertIsNotNone(match)
                pins.add(match[1])
                for argument in ('--require-hashes', '--force-reinstall', '--only-binary=:all:', '--no-deps', '-r /dev/stdin'):
                    self.assertIn(argument, bootstrap)
                self.assertGreaterEqual(len(resolutions), 2)
                for command in resolutions:
                    self.assertIn('--uploaded-prior-to "P${COOLDOWN_DAYS}D"', command)
                self.assertIn('--force-reinstall', resolutions[-1])
                self.assertTrue(resolutions[-1].strip().endswith(' pip'))
        self.assertEqual(len(pins), 1)

    @unittest.skipUnless(importlib.util.find_spec('pip'), 'requires pip for an offline hash verification')
    def test_replaced_bootstrap_wheel_is_rejected_before_use(self):
        pin, version, expected = BOOTSTRAP.search((DOCKERFILES / CONSUMERS[0]).read_text()).groups()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / f'pip-{version}-py3-none-any.whl'
            wheel.write_bytes(b'fixture with the wrong checksum')
            output = root / 'download'
            result = subprocess.run(
                [sys.executable, '-m', 'pip', 'download', '--disable-pip-version-check', '--no-cache-dir',
                 '--no-deps', '--only-binary=:all:', '--no-index', '--find-links', str(root),
                 '--dest', str(output), '--require-hashes', '-r', '/dev/stdin'],
                input=pin + '\n', capture_output=True, text=True,
                env={'PATH': os.defpath, 'HOME': temporary, 'PIP_CONFIG_FILE': os.devnull, 'LC_ALL': 'C'},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(expected, result.stderr)
            self.assertIn(hashlib.sha256(wheel.read_bytes()).hexdigest(), result.stderr)
            self.assertFalse((output / wheel.name).exists())
