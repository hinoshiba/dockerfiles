import base64
import json
import os
import stat
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WRAPPER = Path(__file__).resolve().parents[1] / 'dockerfiles/workbench/scripts/docker-with-make-config.sh'


class DockerCredentialsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / 'home with spaces'
        self.home.mkdir()
        commands = Path(directory.name) / 'bin'
        commands.mkdir()
        self.env = {'HOME': str(self.home), 'PATH': str(commands) + os.pathsep + os.defpath}
        for name, script in {
            'docker': 'test "$#" = 2 && test "$1" = run && test "$2" = "argument with spaces"',
            'gpg': 'test "$1" = --decrypt && cat "$2" && exit "${GPG_RESULT:-0}"',
        }.items():
            executable = commands / name
            executable.write_text('#!/bin/sh\n' + script + '\n')
            executable.chmod(0o755)
        self.env['DOCKERFILES_REAL_DOCKER'] = str(commands / 'docker')
        self.credentials = self.home / '.docker.credential.gpg'
        self.config = self.home / '.docker/config.json'

    def run_wrapper(self):
        return subprocess.run(['bash', str(WRAPPER), 'run', 'argument with spaces'],
                              env=self.env, capture_output=True)

    def test_concurrent_first_use_installs_complete_owner_only_config(self):
        self.credentials.write_bytes(b'fixture:' + b'x' * 200)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.run_wrapper().returncode, range(4)))
        self.assertEqual(results, [0] * 4)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        registry = json.loads(self.config.read_text())['auths']['https://index.docker.io/v1/']
        self.assertEqual(base64.b64decode(registry['auth'], validate=True), self.credentials.read_bytes())
        self.assertEqual(list(self.config.parent.iterdir()), [self.config])

    def test_failed_decryption_leaves_no_config_and_can_retry(self):
        self.credentials.write_text('partial output')
        self.env['GPG_RESULT'] = '1'
        self.assertNotEqual(self.run_wrapper().returncode, 0)
        self.assertEqual(list(self.config.parent.iterdir()), [])
        self.env['GPG_RESULT'] = '0'
        self.assertEqual(self.run_wrapper().returncode, 0)

    def test_existing_or_external_config_and_missing_credentials_bypass_decryption(self):
        self.assertEqual(self.run_wrapper().returncode, 0)
        self.assertFalse(self.config.exists())
        self.env['GPG_RESULT'] = '1'
        self.credentials.touch()
        self.env['DOCKER_CONFIG'] = str(self.home / 'external config')
        self.assertEqual(self.run_wrapper().returncode, 0)
        self.assertFalse(self.config.exists())
        del self.env['DOCKER_CONFIG']
        self.config.parent.mkdir()
        self.config.write_text('{}')
        self.assertEqual(self.run_wrapper().returncode, 0)
        self.assertEqual(self.config.read_text(), '{}')
