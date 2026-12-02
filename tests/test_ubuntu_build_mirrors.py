import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
SOURCE = '/etc/apt/sources.list.d/ubuntu.sources'
MOUNT = '--mount=type=bind,from=apt-mirrors,source=/build-apt'
SAMPLE = '''Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: noble noble-updates noble-backports
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

Types: deb
URIs: http://security.ubuntu.com/ubuntu/
Suites: noble-security
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
'''


class UbuntuBuildMirrors(unittest.TestCase):
    def setUp(self):
        self.files = [(REPO / 'dockerfiles' / target / 'Dockerfile').read_text()
                      for target in ('shared', 'research')]
        stages = [file.split('FROM ubuntu AS apt-mirrors\n')[1].split('\nFROM ')[0] for file in self.files]
        # Research can still be built from its own directory as a standalone context.
        self.assertEqual(stages[0], stages[1])
        self.command = stages[0].split('\nRUN ', 1)[1].strip().replace('dest=/build-apt;', 'dest=build-apt;')
        self.command = self.command.replace('sources=' + SOURCE, 'sources=ubuntu.sources')
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        dpkg = self.root / 'dpkg'
        dpkg.write_text('#!/bin/sh\ntest "$1" = --print-architecture && echo "$FIXTURE_ARCH"\n')
        dpkg.chmod(0o755)

    def generate(self, arch, source):
        original = self.root / 'ubuntu.sources'
        if source is not None:
            original.write_text(source)
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.defpath, FIXTURE_ARCH=arch)
        subprocess.run(['sh', '-ec', self.command], cwd=self.root, env=env, check=True)
        if source is not None:
            self.assertEqual(original.read_text(), source)
        return self.root / 'build-apt'

    def test_amd64_only_changes_ubuntu_archive_uris(self):
        extra = '\nTypes: deb\nURIs: https://mirror.example.invalid/\nSuites: noble\n'
        output = self.generate('amd64', SAMPLE + extra)
        expected = SAMPLE + extra
        for host in ('archive', 'security'):
            expected = expected.replace('http://' + host + '.ubuntu.com/ubuntu/',
                                        'mirror+file:/run/build-apt/' + host + '.list')
            self.assertEqual((output / (host + '.list')).read_text().splitlines(), [
                'http://azure.archive.ubuntu.com/ubuntu/\tpriority:1',
                'http://us-west-2.ec2.archive.ubuntu.com/ubuntu/\tpriority:2',
                f'http://{host}.ubuntu.com/ubuntu/\tpriority:3'])
        self.assertEqual((output / 'ubuntu.sources').read_text(), expected)

    def test_arm64_uses_canonical_ports_hosts_only_for_the_shipped_uri(self):
        upstream = 'http://ports.ubuntu.com/ubuntu-ports/'
        source = SAMPLE.replace('http://archive.ubuntu.com/ubuntu/', upstream).replace(
            'http://security.ubuntu.com/ubuntu/', upstream)
        extra = '\nURIs: https://ports.ubuntu.com/ubuntu-ports/\nURIs: http://archive.ubuntu.com/ubuntu/\n'
        output = self.generate('arm64', source + extra)
        self.assertEqual((output / 'ubuntu.sources').read_text(),
                         source.replace(upstream, 'mirror+file:/run/build-apt/ports.list') + extra)
        self.assertEqual((output / 'ports.list').read_text().splitlines(), [
            'http://azure.ports.ubuntu.com/ubuntu-ports/\tpriority:1',
            'http://ports.ubuntu.com/ubuntu-ports/\tpriority:2',
            'http://us.ports.ubuntu.com/ubuntu-ports/\tpriority:3'])

    def test_arm64_with_new_archive_uri_keeps_distro_sources(self):
        self.assertEqual((self.generate('arm64', SAMPLE) / 'ubuntu.sources').read_text(), SAMPLE)

    def test_other_architectures_keep_the_distro_ports(self):
        source = 'URIs: http://ports.ubuntu.com/ubuntu-ports/\n'
        self.assertEqual((self.generate('riscv64', source) / 'ubuntu.sources').read_text(), source)

    def test_legacy_sources_list_is_left_to_apt(self):
        output = self.generate('amd64', None)
        self.assertEqual((output / 'ubuntu.sources').read_text(), '')

    def test_apt_stages_mount_sources_only_during_the_build(self):
        for file in self.files:
            instructions = file.replace('\\\n', ' ').splitlines()
            runs = [line for line in instructions if line.startswith('RUN ') and 'apt-get' in line]
            self.assertTrue(runs)
            for line in runs:
                self.assertIn(MOUNT + ',target=/run/build-apt', line)
                self.assertIn(MOUNT + '/ubuntu.sources,target=' + SOURCE, line)
                self.assertNotIn('apt-get update', line)
                self.assertIn('apt-get -o APT::Update::Error-Mode=any update', line)
