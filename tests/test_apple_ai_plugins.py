import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
import apple_ai_plugins as plugins


class PluginSources(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.home = Path(workspace.name)
        self.env = {'HOME': str(self.home), 'PATH': '/usr/bin:/bin', 'DF_WORK_DIR': str(self.home)}
        with patch.dict(os.environ, self.env, clear=True):
            subprocess.run(['git', 'init', '-q', str(self.home)], check=True)

    def set_git(self, key, value):
        subprocess.run(['git', '-C', str(self.home), 'config', key, value], env=self.env, check=True)

    def skip(self, **extra):
        run = subprocess.run
        def with_fixture_config(args, **options):
            return run(args, env=os.environ | {'GIT_CONFIG_NOSYSTEM': '1'}, **options)
        with patch.dict(os.environ, self.env | extra, clear=True), patch('subprocess.run', with_fixture_config):
            return plugins.custom_network()

    def test_xcode_builtin_keychain_helper_is_not_invoked(self):
        results = [Mock(returncode=0, stdout='unknown\tcredential.helper\n'),
                   Mock(returncode=0, stdout='unknown\tosxkeychain\n')]
        with patch.dict(os.environ, self.env, clear=True), patch.object(sys, 'platform', 'darwin'), \
                patch('subprocess.run', side_effect=results) as query:
            self.assertFalse(plugins.custom_network())
        self.assertTrue(all(call.args[0][1] == 'config' for call in query.call_args_list))

    def test_identity_and_platform_helper_allow_fetch_but_user_policy_does_not(self):
        self.set_git('user.name', 'Fixture')
        self.assertFalse(self.skip())
        self.set_git('credential.helper', 'osxkeychain')
        self.assertTrue(self.skip())

    def test_transport_rules_and_credentials_always_use_normal_guest(self):
        for key in ('HTTPS_PROXY', 'GIT_CONFIG_GLOBAL', 'GIT_ASKPASS', 'SSL_CERT_FILE'):
            with self.subTest(key=key):
                self.assertTrue(self.skip(**{key: 'fixture'}))
        self.set_git('http.https://github.com.proxy', 'http://proxy.invalid')
        self.assertTrue(self.skip())
        (self.home / '.netrc').touch()
        self.assertTrue(self.skip())

    def test_host_and_guest_share_the_reviewed_ecc_revision(self):
        guest = REPO / 'dockerfiles/claude-codex'
        for filename in ('setup_ecc.sh', 'with-plugin-source.sh'):
            self.assertIn(plugins.ECC_REVISION, (guest / filename).read_text())

    def test_pinned_ecc_requires_exact_source_revision(self):
        with patch('subprocess.check_output', return_value='a' * 40 + '\n'):
            self.assertFalse(plugins.valid_revision('ecc', self.home, {}))
            self.assertTrue(plugins.valid_revision('openai', self.home, {}))
        with patch('subprocess.check_output', return_value=plugins.ECC_REVISION + '\n'):
            self.assertTrue(plugins.valid_revision('ecc', self.home, {}))

    def test_failed_clone_is_not_exposed_and_cancel_reaps_entire_group(self):
        cancelled = Mock()
        cancelled.is_set.side_effect = [False, False, False, False, True]
        processes = [Mock(pid=pid) for pid in (101, 102, 103)]
        for index, process in enumerate(processes):
            process.poll.return_value = 1 if index == 0 else None
        mount = self.home / 'sources'
        mount.mkdir()
        with patch('subprocess.Popen', side_effect=processes) as launch, patch('os.killpg') as kill:
            plugins.prepare(mount, cancelled)
        self.assertEqual(list(mount.iterdir()), [])
        self.assertEqual({args[0][0] for args in kill.call_args_list}, {102, 103})
        self.assertTrue(all(call.kwargs['start_new_session'] for call in launch.call_args_list))
        self.assertTrue(all(call.kwargs['env']['GIT_ALLOW_PROTOCOL'] == 'https' for call in launch.call_args_list))
        self.assertFalse(any('SSH_AUTH_SOCK' in call.kwargs['env'] for call in launch.call_args_list))
        for process in processes[1:]:
            process.wait.assert_called_once()

    def test_guest_mapping_is_scoped_and_preserves_upstream_after_mount(self):
        source = self.home / 'repository'
        subprocess.run(['git', 'init', '-q', str(source)], env=self.env, check=True)
        subprocess.run(['git', '-C', str(source), '-c', 'user.name=fixture', '-c', 'user.email=f@example.invalid',
                        'commit', '-q', '--allow-empty', '-m', 'fixture'], env=self.env, check=True)
        mounts = self.home / 'mounts'
        mounts.mkdir()
        seed = mounts / 'openai.git'
        subprocess.run(['git', 'clone', '-q', '--bare', str(source), str(seed)], env=self.env, check=True)
        upstream = plugins.SOURCES['openai']
        subprocess.run(['git', '--git-dir=' + str(seed), 'config', 'remote.origin.url', upstream], env=self.env, check=True)
        wrapper = self.home / 'source.sh'
        wrapper.write_text((REPO / 'dockerfiles/claude-codex/with-plugin-source.sh').read_text()
                           .replace('/run/dockerfiles-ai-plugins', str(mounts)))
        cli = self.home / 'claude'
        cli.write_text('#!/bin/sh\nif [ "$1" = probe ]; then echo "${GIT_CONFIG_VALUE_0:-normal}"; exit; fi\n'
                       'git clone -q --depth=1 "$1" "$2"\n')
        cli.chmod(0o755)
        env = self.env | {'PATH': str(self.home) + ':/usr/bin:/bin', 'GIT_CONFIG_NOSYSTEM': '1'}
        def run(*args):
            return subprocess.check_output(['bash', str(wrapper), 'openai', *map(str, args)],
                                           env=env, cwd=self.home, text=True).strip()
        # Ignore any system credential helper on the test host; the guest is Linux.
        (self.home / '.gitconfig').write_text('')
        self.assertEqual(run('probe'), 'normal')
        env['DOCKERFILES_AI_PLUGIN_SEEDS'] = '1'
        self.assertEqual(run('probe'), upstream)
        checkout = self.home / 'user-plugin'
        run(upstream, checkout)
        seed.rename(mounts / 'unmounted')
        origin = subprocess.check_output(['git', '-C', str(checkout), 'remote', 'get-url', 'origin'],
                                         env=env, text=True).strip()
        self.assertEqual(origin, upstream)
        self.assertEqual(run('probe'), 'normal')
        (mounts / 'unmounted').rename(seed)
        self.set_git('url.https://mirror.invalid/.insteadOf', 'https://github.com/')
        self.assertEqual(run('probe'), 'normal')
