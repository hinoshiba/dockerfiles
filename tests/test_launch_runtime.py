"""Focused launcher checks for engine/socket selection and build stamp recovery."""

import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from launch import DESKTOP_PROXY_PATH, DOCKER_SOCKET_LABEL, DOCKER_SOCKET_PATH, Launcher


class SocketTests(unittest.TestCase):
    def setUp(self):
        self.options = SimpleNamespace(docker_socket='', auto_install=True, home=Path('/test/home'))
        self.runtime = SimpleNamespace(engine='apple')
        self.launcher = Launcher(self.options, self.runtime)
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_disable_is_explicit_and_does_not_probe_or_install(self):
        self.options.docker_socket = 'n'
        with patch('launch.subprocess.run') as run:
            args = []
            self.launcher.docker_socket(args)
        run.assert_not_called()
        self.assertEqual(args, ['--env', 'DOCKER_SOCKET_DISABLED=1'])

    def test_docker_backend_keeps_vm_socket_default(self):
        self.runtime.engine = 'docker'
        with patch.dict(os.environ, {'DOCKER_HOST': 'unix:///some/host-facing.sock'}):
            args = []
            self.launcher.docker_socket(args)
        self.assertEqual(args, ['--label', DOCKER_SOCKET_LABEL + '=' + hashlib.sha256(b'/var/run/docker.sock').hexdigest(),
                                '--mount', 'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock'])

    def test_retained_docker_socket_requires_selected_source_and_engine_evidence(self):
        custom = '/fixture/other.sock'
        for requested, created, effective, declared, desktop, allowed in [
                (DOCKER_SOCKET_PATH, DOCKER_SOCKET_PATH, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, True, True),
                (DOCKER_SOCKET_PATH, DOCKER_SOCKET_PATH, DESKTOP_PROXY_PATH, DOCKER_SOCKET_PATH, True, True),
                (DOCKER_SOCKET_PATH, DOCKER_SOCKET_PATH, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, False, False),
                (DOCKER_SOCKET_PATH, DOCKER_SOCKET_PATH, DESKTOP_PROXY_PATH, custom, True, False),
                (DOCKER_SOCKET_PATH, DOCKER_SOCKET_PATH, DESKTOP_PROXY_PATH, None, True, False),
                (DOCKER_SOCKET_PATH, DOCKER_SOCKET_PATH, custom, DESKTOP_PROXY_PATH, True, False),
                (DOCKER_SOCKET_PATH, DOCKER_SOCKET_PATH, None, DESKTOP_PROXY_PATH, True, False),
                (DOCKER_SOCKET_PATH, None, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, True, False),
                (DOCKER_SOCKET_PATH, None, DOCKER_SOCKET_PATH, None, True, True),
                (DESKTOP_PROXY_PATH, DOCKER_SOCKET_PATH, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, True, False),
                (DESKTOP_PROXY_PATH, None, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, True, False),
                (DESKTOP_PROXY_PATH, None, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, False, False),
                (DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, True, True),
                (custom, custom, DESKTOP_PROXY_PATH, DESKTOP_PROXY_PATH, True, False),
                (custom, custom, custom, custom, False, True),
                (custom, None, custom, None, False, True)]:
            with self.subTest(requested=requested, created=created, effective=effective, declared=declared, desktop=desktop):
                self.options.docker_socket = requested
                self.options.mount = ''
                self.runtime.is_docker_desktop = Mock(return_value=desktop)
                labels = {DOCKER_SOCKET_LABEL: hashlib.sha256(os.fsencode(created)).hexdigest()} if created else {}
                mounts = [dict(Type='bind', Destination=DOCKER_SOCKET_PATH, Source=effective)] if effective else []
                specs = [dict(Type='bind', Target=DOCKER_SOCKET_PATH, Source=declared)] if declared else []
                record = dict(Config=dict(Labels=labels), Mounts=mounts, HostConfig=dict(Mounts=specs))
                if allowed:
                    self.launcher.check_docker_binds(record, '', check_socket=True)
                else:
                    with self.assertRaisesRegex(RuntimeError, 'does not match docker_socket'):
                        self.launcher.check_docker_binds(record, '', check_socket=True)

    def test_desktop_proxy_rejects_ambiguous_or_nonbind_metadata(self):
        self.options.docker_socket = DOCKER_SOCKET_PATH
        self.runtime.is_docker_desktop = Mock(return_value=True)
        label = hashlib.sha256(os.fsencode(DOCKER_SOCKET_PATH)).hexdigest()
        active = dict(Type='bind', Source=DESKTOP_PROXY_PATH, Destination=DOCKER_SOCKET_PATH)
        spec = dict(Type='bind', Source=DESKTOP_PROXY_PATH, Target=DOCKER_SOCKET_PATH)
        for mounts, specs in [
                ([active, active], [spec]), ([dict(active, Type='volume')], [spec]),
                ([dict(active, Source='')], [spec]), ([active], [spec, spec]),
                ([active], [dict(spec, Type='volume')])]:
            with self.subTest(mounts=mounts, specs=specs):
                record = dict(Config=dict(Labels={DOCKER_SOCKET_LABEL: label}), Mounts=mounts, HostConfig=dict(Mounts=specs))
                self.assertFalse(self.launcher.matches_docker_socket(record))

    def test_explicit_socket_overrides_unrelated_context(self):
        self.options.docker_socket = '/test/custom.sock'
        with patch('launch.shutil.which', return_value='/usr/local/bin/docker'), \
                patch('launch.is_socket', return_value=True), \
                patch('launch.subprocess.run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch('launch.subprocess.check_output') as output, \
                patch.dict(os.environ, {'DOCKER_CONTEXT': 'remote', 'DOCKER_HOST': 'tcp://remote:2376', 'DOCKER_TLS_VERIFY': '1'}):
            args = []
            self.launcher.docker_socket(args)
        output.assert_not_called()
        self.assertEqual(run.call_args.args[0], ['/usr/local/bin/docker', '--host', 'unix:///test/custom.sock',
                                                'version', '--format', '{{.Server.Version}}'])
        for key in ('DOCKER_CONTEXT', 'DOCKER_HOST', 'DOCKER_TLS_VERIFY'):
            self.assertNotIn(key, run.call_args.kwargs['env'])
        self.assertEqual(args, ['--volume', '/test/custom.sock:/var/run/docker.sock'])

    def test_context_overrides_docker_host_like_docker_cli(self):
        metadata = [{'Endpoints': {'docker': {'Host': 'unix:///test/context.sock'}}}]
        with patch('launch.shutil.which', return_value='docker'), \
                patch('launch.is_socket', return_value=True), \
                patch('launch.subprocess.run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch('launch.subprocess.check_output', return_value=json.dumps(metadata)) as output, \
                patch.dict(os.environ, {'DOCKER_CONTEXT': 'preferred', 'DOCKER_HOST': 'unix:///ignored.sock'}):
            args = []
            self.launcher.docker_socket(args)
        self.assertEqual(output.call_args.args[0], ['docker', 'context', 'inspect', 'preferred'])
        self.assertEqual(run.call_args.args[0], ['docker', '--host', 'unix:///test/context.sock',
                                                'version', '--format', '{{.Server.Version}}'])
        self.assertIn('/test/context.sock:/var/run/docker.sock', args)

    def test_remote_endpoint_fails_without_launching_desktop(self):
        with patch('launch.shutil.which', return_value='docker'), \
                patch('launch.subprocess.run') as run, \
                patch.dict(os.environ, {'DOCKER_HOST': 'ssh://host'}):
            with self.assertRaisesRegex(RuntimeError, 'local Docker socket'):
                self.launcher.docker_socket([])
        run.assert_not_called()

    def test_custom_daemon_failure_does_not_start_desktop(self):
        self.options.docker_socket = '/test/colima.sock'
        with patch('launch.shutil.which', return_value='docker'), \
                patch('launch.Path.exists', return_value=True), \
                patch('launch.subprocess.run', return_value=subprocess.CompletedProcess([], 1)) as run:
            with self.assertRaisesRegex(RuntimeError, 'unavailable at /test/colima.sock'):
                self.launcher.docker_socket([])
        self.assertTrue(all(call.args[0][0] == 'docker' for call in run.call_args_list))

    def test_install_opt_out_never_invokes_brew(self):
        self.options.auto_install = False
        with patch('launch.shutil.which', return_value=None), \
                patch('launch.Path.is_file', return_value=False), \
                patch('launch.subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, 'auto_install=n'):
                self.launcher.docker_socket([])
        run.assert_not_called()


class NestedAgentTests(unittest.TestCase):
    def setUp(self):
        self.options = SimpleNamespace(docker_socket='', docker_ssh_agent='', ssh_agent='', ssh_files_disabled=False, autorm='',
                                       home=Path('/Users/example'), target='workbench',
                                       ai=False, user='example')
        self.runtime = SimpleNamespace(engine='docker')
        self.launcher = Launcher(self.options, self.runtime)
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_nested_linux_uses_daemon_agent_not_apple_guest_socket(self):
        daemon_agent = '/run/host-services/ssh-auth.sock'
        with patch.dict(os.environ, {'SSH_AUTH_SOCK': '/var/host-services/ssh-auth.sock',
                                    'DOCKERFILES_DOCKER_SSH_SOCK': daemon_agent}), \
                patch('launch.shutil.which', return_value=None), \
                patch('launch.platform.system', return_value='Linux'), \
                patch('launch.is_socket', return_value=False) as check_socket:
            args = []
            self.launcher.ssh(args)
        self.assertIn('type=bind,src=' + daemon_agent + ',dst=' + daemon_agent, args)
        self.assertIn('SSH_AUTH_SOCK=' + daemon_agent, args)
        self.assertIn('DOCKERFILES_DOCKER_SSH_SOCK=' + daemon_agent, args)
        self.assertNotIn('/var/host-services/ssh-auth.sock', ' '.join(args))
        self.assertNotIn(daemon_agent, [call.args[0] for call in check_socket.call_args_list])

    def test_nested_docker_honors_inherited_ssh_opt_out_without_discovery(self):
        with patch.dict(os.environ, {'SSH_AUTH_SOCK': '/run/outer.sock',
                                     'DOCKERFILES_DOCKER_SSH_SOCK': '/run/daemon.sock',
                                     'DOCKERFILES_SSH_AGENT_DISABLED': '1'}), \
                patch('launch.shutil.which') as lookup:
            args = []
            self.launcher.ssh(args)
        lookup.assert_not_called()
        self.assertEqual(args, ['--env', 'DOCKERFILES_SSH_AGENT_DISABLED=1'])

    def test_nonroot_generic_user_gets_socket_group_only_for_desktop_bridge(self):
        self.options.target = 'python'
        self.options.root = ''
        self.options.uid = 501
        desktop_socket = '/run/host-services/ssh-auth.sock'
        for source, desktop, expect_group in ((desktop_socket, True, True),
                                               (desktop_socket, False, False),
                                               ('/run/custom.sock', True, False)):
            with self.subTest(source=source, desktop=desktop):
                runtime = Mock(engine='docker')
                runtime.is_docker_desktop.return_value = desktop
                launcher = Launcher(self.options, runtime)
                with patch.dict(os.environ, {'DOCKERFILES_DOCKER_SSH_SOCK': source}), \
                        patch('launch.shutil.which', return_value=None), patch('launch.os.getgid', return_value=20):
                    args = []
                    launcher.ssh(args)
                self.assertEqual('--group-add' in args, expect_group)
                if expect_group:
                    self.assertEqual(args[args.index('--group-add') + 1], '0')

    def test_explicit_ssh_agent_can_reenable_opted_out_launch(self):
        self.options.ssh_agent = '/run/agent.sock'
        with patch.dict(os.environ, {'DOCKERFILES_SSH_AGENT_DISABLED': '1'}), \
                patch('launch.shutil.which', return_value=None), \
                patch('launch.platform.system', return_value='Linux'), \
                patch('launch.is_socket', return_value=True):
            args = []
            self.launcher.ssh(args)
        self.assertIn('SSH_AUTH_SOCK=/run/agent.sock', args)
        self.assertNotIn('DOCKERFILES_SSH_AGENT_DISABLED=1', args)

    def test_explicit_daemon_agent_overrides_inherited_bridge(self):
        self.options.docker_ssh_agent = '/run/custom-agent.sock'
        with patch.dict(os.environ, {'DOCKERFILES_DOCKER_SSH_SOCK': '/run/old-agent.sock'}), \
                patch('launch.shutil.which', return_value=None), \
                patch('launch.platform.system', return_value='Linux'):
            args = []
            self.launcher.ssh(args)
        self.assertIn('SSH_AUTH_SOCK=/run/custom-agent.sock', args)
        self.assertNotIn('/run/old-agent.sock', ' '.join(args))

    def test_nested_identity_agent_alias_requires_a_selected_or_inherited_provider(self):
        configured = '/Users/example/.1password/agent.sock'
        daemon = '/run/host-services/ssh-auth.sock'
        output = subprocess.CompletedProcess([], 0, stdout='identityagent ' + configured + '\n')
        for explicit, inherited_alias, inherited_daemon, requested_daemon, alias in (
                ('', configured, daemon, '', True), ('/run/explicit-host.sock', '', daemon, '', True),
                ('', '/unrelated.sock', daemon, '', False), ('', '', daemon, '', False),
                ('', '', '', daemon, False), ('', configured, '', daemon, False),
                ('', configured, '/old/daemon.sock', daemon, False), ('', configured, daemon, daemon, True)):
            self.options.ssh_agent = explicit
            self.options.docker_ssh_agent = requested_daemon
            env = {'SSH_AGENT_ALIAS': inherited_alias, 'DOCKERFILES_DOCKER_SSH_SOCK': inherited_daemon}
            with self.subTest(env=env, requested=requested_daemon, explicit=explicit), patch.dict(os.environ, env), \
                    patch('launch.shutil.which', return_value='ssh'), patch('launch.Path.is_file', return_value=True), \
                    patch('launch.ssh_agent_listens', return_value=False) as probe, \
                    patch('launch.subprocess.run', return_value=output) as run:
                args = []
                self.launcher.ssh(args)
            self.assertEqual(run.call_args.args[0], ['ssh', '-F', '/Users/example/.ssh/config', '-G', 'github.com'])
            self.assertIn('SSH_AUTH_SOCK=' + daemon, args)
            self.assertEqual('type=bind,src=' + daemon + ',dst=' + configured in args, alias)
            self.assertEqual('SSH_AGENT_ALIAS=' + configured in args, alias)
            self.assertNotIn(daemon, [call.args[0] for call in probe.call_args_list])

    def test_apple_workbench_passes_desktop_hint_for_nested_launchers(self):
        self.runtime.engine = 'apple'
        with patch.dict(os.environ, {'SSH_AUTH_SOCK': '/run/parent-agent.sock'}), \
                patch('launch.ssh_agent_listens', return_value=True), patch('launch.shutil.which', return_value=None):
            args = []
            self.launcher.ssh(args)
        self.assertIn('DOCKERFILES_DOCKER_SSH_SOCK=/run/host-services/ssh-auth.sock', args)
        self.assertNotIn('DOCKERFILES_DOCKER_SSH_EXPLICIT=1', args)

    def test_docker_workbench_raw_agent_binds_use_the_confirmed_daemon_path(self):
        guest = '/run/dockerfiles-ssh-agent.sock'
        source = '/fixture/agent.sock'
        self.options.ssh_files_disabled = True
        for socket, explicit_agent, can_translate in [
                ('', '', True), ('/var/run/docker.sock', '', True),
                ('/secondary.sock', '', False), ('/secondary.sock', source, True)]:
            self.options.docker_socket = socket
            self.options.docker_ssh_agent = explicit_agent
            with self.subTest(socket=socket, explicit_agent=explicit_agent), \
                    patch.object(self.launcher, 'host_ssh_agent', return_value=(source, '')), \
                    patch('launch.platform.system', return_value='Linux'), patch('launch.is_socket', return_value=True):
                args = []
                self.launcher.ssh(args)
                self.assertIn('DOCKERFILES_GUEST_SSH_SOCK=' + guest, args)
                self.assertIn('DOCKERFILES_DOCKER_SSH_SOCK=' + source, args)
                self.assertEqual('DOCKERFILES_DOCKER_SSH_EXPLICIT=1' in args, can_translate)

    def test_docker_provider_alias_only_uses_explicit_daemon_agent_for_raw_children(self):
        alias = '/Users/example/.1password/agent.sock'
        daemon = '/run/fixture-agent.sock'
        for explicit in ('', daemon):
            self.options.docker_ssh_agent = explicit
            with self.subTest(explicit=explicit), \
                    patch.object(self.launcher, 'host_ssh_agent', return_value=(alias, alias)), \
                    patch('launch.platform.system', return_value='Darwin'):
                args = []
                self.launcher.ssh(args)
                self.assertEqual('DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE=' + daemon in args, bool(explicit))
                self.assertEqual('DOCKERFILES_DOCKER_SSH_EXPLICIT=1' in args, bool(explicit))

    def test_apple_project_provider_hint_needs_shared_ssh_files_and_explicit_daemon_source(self):
        self.runtime.engine = 'apple'
        configured = '/Users/example/.1password/agent.sock'
        for daemon, disabled, expected in [('', False, False), ('/run/provider.sock', True, False),
                                          ('/run/provider.sock', False, True)]:
            self.options.docker_ssh_agent = daemon
            self.options.ssh_files_disabled = disabled
            with self.subTest(daemon=daemon, disabled=disabled), \
                    patch.object(self.launcher, 'host_ssh_agent', return_value=(configured, configured)), \
                    patch.dict(os.environ):
                args = []
                self.launcher.ssh(args)
                hints = [arg for arg in args if arg.startswith('DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE=')]
                self.assertEqual(hints, ['DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE=' + daemon] if expected else [])

    def test_absent_parent_agent_does_not_enable_desktop_agent_for_children(self):
        self.runtime.engine = 'apple'
        for target in ('workbench', 'codex'):
            self.options.target = target
            self.options.ai = target == 'codex'
            with self.subTest(target=target), patch('launch.shutil.which', return_value=None):
                args = []
                self.launcher.ssh(args)
                self.assertEqual(args, [])

    def test_apple_custom_daemon_hint_is_preserved(self):
        self.runtime.engine = 'apple'
        self.options.docker_ssh_agent = '/run/colima-agent.sock'
        with patch('launch.shutil.which', return_value=None):
            args = []
            self.launcher.ssh(args)
        self.assertIn('DOCKERFILES_DOCKER_SSH_SOCK=/run/colima-agent.sock', args)
        self.assertIn('DOCKERFILES_DOCKER_SSH_EXPLICIT=1', args)
        self.assertNotIn('--ssh', args)

    def test_direct_apple_ai_launch_also_preserves_nested_docker_agent(self):
        self.runtime.engine = 'apple'
        self.options.target = 'codex'
        self.options.ai = True
        with patch.dict(os.environ, {'SSH_AUTH_SOCK': '/run/parent-agent.sock'}), \
                patch('launch.ssh_agent_listens', return_value=True), patch('launch.shutil.which', return_value=None):
            args = []
            self.launcher.ssh(args)
        self.assertIn('DOCKERFILES_DOCKER_SSH_SOCK=/run/host-services/ssh-auth.sock', args)

    def test_disabled_docker_does_not_pass_nested_agent_hint(self):
        self.runtime.engine = 'apple'
        self.options.docker_socket = 'n'
        with patch('launch.shutil.which', return_value=None):
            args = []
            self.launcher.ssh(args)
        self.assertEqual(args, [])


class BuildStampTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='dockerfiles-build-stamp-')
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        context = self.repo / 'dockerfiles/workbench'
        context.mkdir(parents=True)
        shared = context.parent / 'shared'
        shared.mkdir()
        (context / 'Dockerfile').symlink_to('../shared/Dockerfile')
        (shared / 'Dockerfile').write_text('ARG strict\nFROM ubuntu:${strict}\nARG local_docker_gid\n')
        versions = self.repo / 'version/ubuntu'
        versions.mkdir(parents=True)
        (versions / 'strict').write_text('24.04\n')
        self.options = SimpleNamespace(repo=self.repo, image_target='workbench',
                                       autorebuild='', creater='localhost', tag='',
                                       image='localhost/workbench:latest', nocache='')
        self.runtime = Mock(engine='docker')
        self.runtime.resolved_repository.return_value = 'localhost/workbench'
        self.launcher = Launcher(self.options, self.runtime)

    def test_apple_build_and_aliases_follow_each_resolved_registry(self):
        self.runtime.engine = 'apple'
        self.options.creater = 'team'
        self.options.tag = 'tools'
        self.runtime.image_exists.return_value = True
        self.runtime.resolved_repository.side_effect = ['docker.io/team/workbench', 'private.test/team/workbench',
                                                        'docker.io/team/workbench']
        stamps = self.repo / '.mtx'
        stamps.mkdir()
        (stamps / ('apple.workbench.team.' + datetime.date.today().strftime('%Y%U'))).touch()
        self.launcher.build()
        self.launcher.build()
        self.launcher.build()
        built = [call.args[1] for call in self.runtime.build.call_args_list]
        self.assertEqual(len(built), 2)
        for image, repository in zip(built, ['docker.io/team/workbench', 'private.test/team/workbench']):
            self.assertTrue(image.startswith(repository + ':'))
            self.runtime.tag.assert_any_call(image, repository + ':latest')
            self.runtime.tag.assert_any_call(image, repository + ':tools')
        self.assertEqual(len(list(stamps.glob('apple-registry.*'))), 2)

    def test_unknown_apple_default_builds_without_reusing_or_creating_a_stamp(self):
        self.runtime.engine = 'apple'
        self.runtime.resolved_repository.return_value = None
        self.options.creater = 'team'
        self.launcher.build()
        self.launcher.build()
        self.assertEqual(self.runtime.build.call_count, 2)
        self.assertTrue(self.runtime.build.call_args.args[1].startswith('team/workbench:'))
        self.runtime.image_exists.assert_not_called()
        self.assertFalse((self.repo / '.mtx').exists())

    def test_fresh_marker_with_deleted_image_rebuilds(self):
        self.launcher.build()
        self.runtime.reset_mock()
        self.runtime.image_exists.return_value = False
        self.launcher.build()
        self.runtime.build.assert_called_once()

    def test_image_specific_file_edit_invalidates_shared_dockerfile_build(self):
        script = self.repo / 'dockerfiles/workbench/exec_user.sh'
        script.write_text('echo first')
        self.launcher.build()
        marker = next((self.repo / '.mtx').iterdir())
        script.write_text('echo updated')
        later = marker.stat().st_mtime + 2
        os.utime(script, (later, later))
        self.runtime.reset_mock()
        self.runtime.image_exists.return_value = True
        self.launcher.build()
        self.runtime.build.assert_called_once()

    def test_shared_guest_stage_changes_invalidate_build_stamp(self):
        self.launcher.build()
        shared = self.repo / 'dockerfiles/shared'
        helper = shared / 'guest-init.sh'
        helper.write_text('# updated shared stage')
        marker = next((self.repo / '.mtx').iterdir())
        next_second = marker.stat().st_mtime + 2
        os.utime(helper, (next_second, next_second))
        self.runtime.reset_mock()
        self.launcher.build()
        self.runtime.build.assert_called_once()
        self.assertEqual(self.runtime.build.call_args.kwargs['target'], 'workbench')

    def test_missing_latest_tag_is_repaired_without_rebuilding(self):
        self.launcher.build()
        built_image = self.runtime.build.call_args.args[1]
        self.runtime.reset_mock()
        self.runtime.image_exists.side_effect = [True, False]
        self.launcher.build()
        self.runtime.build.assert_not_called()
        self.runtime.tag.assert_called_once_with(built_image, 'localhost/workbench:latest')

    def test_new_requested_tag_is_created_from_cached_build(self):
        self.launcher.build()
        built_image = self.runtime.build.call_args.args[1]
        self.runtime.reset_mock()
        self.options.tag = 'development'
        self.options.image = 'localhost/workbench:development'
        self.runtime.image_exists.side_effect = [True, True, False]
        self.launcher.build()
        self.runtime.build.assert_not_called()
        self.runtime.tag.assert_called_once_with(built_image, 'localhost/workbench:development')

    def test_stamps_are_separate_between_engines(self):
        self.launcher.build()
        self.runtime.reset_mock()
        self.runtime.engine = 'apple'
        self.launcher.build()
        self.runtime.build.assert_called_once()

    def test_linux_docker_group_build_arg_is_preserved(self):
        with patch('launch.platform.system', return_value='Linux'), \
                patch('grp.getgrnam', return_value=SimpleNamespace(gr_gid=1234)):
            self.launcher.build()
        self.assertIn('local_docker_gid=1234', self.runtime.build.call_args.args[2])

    def test_existing_nocache_flag_semantics_are_preserved(self):
        self.options.nocache = 'n'
        self.launcher.build()
        self.assertFalse(self.runtime.build.call_args.args[3])


if __name__ == '__main__':
    unittest.main()
