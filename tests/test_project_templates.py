"""Exercise the actual standalone Makefiles with disposable projects and CLI recorders."""
import json
import os
import pty
from pathlib import Path
from unittest import mock
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
WORKBENCH = REPO / 'dockerfiles/workbench'


class ProjectTemplates(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='project-template-')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / 'test home'
        self.project = self.home / 'git/project with spaces'
        self.project.mkdir(parents=True)
        templates = root / 'templates'
        shutil.copytree(WORKBENCH / 'templates', templates)
        for target in ('go', 'node', 'python', 'rust'):
            image = 'golang' if target == 'go' else target
            (templates / target).mkdir(exist_ok=True)
            shutil.copyfile(REPO / 'version' / image / 'strict', templates / target / 'version')
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.record = root / 'calls'
        self.env = dict(PATH=str(self.bin) + ':' + os.environ['PATH'], HOME=str(self.home),
                        DOCKERFILES_TEMPLATES=str(templates), RECORD=str(self.record))
        self.recorder('docker')

    def recorder(self, name):
        command = self.bin / name
        command.write_text('#!' + sys.executable + '\nimport os, sys, json\n'
                           'if sys.argv[1:] == ["context", "show"]:\n'
                           '    print(os.environ.get("FIXTURE_DOCKER_CONTEXT", "default")); sys.exit(0)\n'
                           'with open(os.environ["RECORD"], "a") as out:\n'
                           '    print(json.dumps(sys.argv[1:]), file=out)\n')
        command.chmod(0o755)

    def command(self, *args, reply='', check=True):
        return subprocess.run(args, input=reply, text=True, cwd=self.project, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check)

    def template(self, language, **kwargs):
        return self.command('bash', WORKBENCH / 'scripts/template.sh', language, **kwargs)

    def test_all_languages_run_with_baked_versions_and_optional_mounts(self):
        for target in ('go', 'rust', 'node', 'python'):
            with self.subTest(target=target):
                self.template(target, reply='y\n')
                self.command('make', 'd-attach')
                call = json.loads(self.record.read_text().splitlines()[-1])
                image = 'golang' if target == 'go' else target
                version = (REPO / 'version' / image / 'strict').read_text().strip()
                self.assertIn(image + ':' + version, call)
                self.assertIn('type=bind,src=' + str(self.project) + ',dst=/src', call)
                self.assertNotIn('--tty', call)
                self.assertIn('--interactive', call)
                self.assertFalse(any(arg.endswith(('.ssh,readonly', '.gitconfig,readonly')) for arg in call))
                self.assertEqual(call[-1], '/bin/bash')
        (self.home / '.ssh').mkdir()
        (self.home / '.gitconfig').touch()
        self.env.update(DOCKERFILES_DOCKER_SSH_SOCK='/run/example.sock')
        self.command('make', 'd-test', 'VERSION=custom')
        call = json.loads(self.record.read_text().splitlines()[-1])
        self.assertIn('python:custom', call)
        self.assertIn('type=bind,src=/run/example.sock,dst=/run/project-ssh-agent.sock,readonly', call)
        guest_home = '/root' if os.getuid() == 0 else '/home/project'
        for path in ('.ssh', '.gitconfig'):
            self.assertIn('type=bind,src=' + str(self.home / path) + ',dst=' + guest_home + '/' + path + ',readonly', call)
        self.assertEqual(call[-2:], ['make', 'test'])
        self.env['DOCKERFILES_SSH_AGENT_DISABLED'] = '1'
        self.command('make', 'd-test')
        self.assertNotIn('type=bind,src=/run/example.sock,dst=/run/project-ssh-agent.sock,readonly',
                         json.loads(self.record.read_text().splitlines()[-1]))

    def test_ssh_files_opt_out_keeps_agent_and_propagates_to_children(self):
        self.template('go')
        (self.home / '.ssh').mkdir()
        self.env['DOCKERFILES_DOCKER_SSH_SOCK'] = '/run/test-agent.sock'
        for option, inherited in (('n', ''), ('', '1'), ('y', '1')):
            with self.subTest(option=option, inherited=inherited):
                self.env['DOCKERFILES_SSH_FILES_DISABLED'] = inherited
                args = ['make', 'd-attach']
                if option:
                    args.append('ssh_files=' + option)
                self.command(*args)
                call = json.loads(self.record.read_text().splitlines()[-1])
                self.assertFalse(any(arg.startswith('type=bind,src=' + str(self.home / '.ssh') + ',')
                                     for arg in call))
                self.assertIn('DOCKERFILES_SSH_FILES_DISABLED=1', call)
                self.assertIn('type=bind,src=/run/test-agent.sock,dst=/run/project-ssh-agent.sock,readonly', call)
                self.assertIn('SSH_AUTH_SOCK=/run/project-ssh-agent.sock', call)

    def test_only_selected_provider_alias_is_bound_to_daemon_socket(self):
        self.template('go')
        config = self.home / '.ssh/config'
        config.parent.mkdir()
        config.touch()
        endpoint = self.bin.parent / 'a.sock'
        with socket.socket(socket.AF_UNIX) as agent:
            agent.bind(str(endpoint))
            guest = '/root' if os.getuid() == 0 else '/home/project'
            for suffix in ('.1password/agent.sock', 'Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock'):
                alias = self.home / suffix
                alias.parent.mkdir(parents=True)
                alias.symlink_to(endpoint)
                self.env.update(SSH_AUTH_SOCK=str(alias), DOCKERFILES_DOCKER_SSH_SOCK=str(endpoint))
                for changes, allowed in (
                        ({}, True),
                        ({'SSH_AGENT_ALIAS': str(self.home / '.ssh/other.sock')}, False),
                        ({'DOCKERFILES_DOCKER_SSH_SOCK': '/run/different-agent.sock'}, False),
                        ({'DOCKERFILES_DOCKER_SSH_SOCK': '/run/host-services/ssh-auth.sock'}, False),
                        ({'DOCKERFILES_SSH_AGENT_DISABLED': '1'}, False),
                        ({'DOCKERFILES_SSH_FILES_DISABLED': '1'}, False),
                        ({'DOCKERFILES_GUEST_SSH_SOCK': '/run/guest-agent.sock'}, False),
                        ({'DOCKER_HOST': 'unix:///fixture/other.sock'}, False),
                        ({'DOCKER_CONTEXT': 'remote-fixture'}, False),
                        ({'FIXTURE_DOCKER_CONTEXT': 'remote-fixture'}, False),
                        ({'DOCKERFILES_GUEST_SSH_SOCK': '/run/guest-agent.sock', 'SSH_AGENT_ALIAS': str(alias),
                          'DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE': '/run/original.sock'}, False),
                        ({'DOCKERFILES_GUEST_SSH_SOCK': '/run/guest-agent.sock', 'DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE': '/run/fixture.sock',
                          'SSH_AGENT_ALIAS': str(alias), 'DOCKERFILES_DOCKER_SSH_SOCK': '/run/fixture.sock'}, True)):
                    with self.subTest(suffix=suffix, changes=changes):
                        with mock.patch.dict(self.env, changes):
                            self.command('make', 'd-attach')
                            call = json.loads(self.record.read_text().splitlines()[-1])
                            daemon = self.env['DOCKERFILES_DOCKER_SSH_SOCK']
                            self.assertEqual('type=bind,src=' + daemon + ',dst=' + guest + '/' + suffix + ',readonly' in call,
                                             allowed)
                            self.assertEqual('type=bind,src=' + daemon + ',dst=' + str(alias) + ',readonly' in call,
                                             allowed)
                            self.assertFalse(any(entry.endswith('.1password,readonly') for entry in call))

    def test_guest_leaves_per_host_ssh_and_git_transport_selection_intact(self):
        self.template('node')
        self.command('make', 'd-attach')
        call = json.loads(self.record.read_text().splitlines()[-1])
        guest_setup = call[call.index('-eu') + 2]
        for name, body in {
                'getent': 'if [ "$1" = passwd ]; then echo "fixture:x:$2:0:fixture:$HOME:/bin/bash"; fi',
                'install': 'exit 0',
                'setpriv': 'while [ "$1" != test ] && [ "$1" != /bin/bash ]; do shift; done; exec "$@"',
        }.items():
            exe = self.bin / name
            exe.write_text('#!/bin/sh\n' + body + '\n')
            exe.chmod(0o755)
        ssh_config = self.home / '.ssh/config'
        ssh_config.parent.mkdir()
        ssh_config.write_text('Host disabled.invalid\n IdentityAgent none\n'
                              'Host separate.invalid\n IdentityAgent /run/separate.sock\n'
                              'Host *\n IdentityAgent SSH_AUTH_SOCK\n')
        # Git runs the configured transport. The probe only evaluates OpenSSH configuration.
        probe = self.bin / 'git-ssh-probe'
        probe.write_text('#!/bin/sh\nssh -G -F "$HOME/.ssh/config" "$@" 2>/dev/null | '
                         'sed -n "s/^identityagent //p" >"$RECORD"\nexit 1\n')
        probe.chmod(0o755)
        endpoint = self.bin.parent / 'a.sock'
        with socket.socket(socket.AF_UNIX) as agent:
            agent.bind(str(endpoint))
            self.env.update(SSH_AUTH_SOCK=str(endpoint), GIT_SSH_VARIANT='ssh')
            for host, expected in [('disabled.invalid', 'none'), ('separate.invalid', '/run/separate.sock'),
                                   ('default.invalid', 'SSH_AUTH_SOCK')]:
                with self.subTest(host=host):
                    self.record.unlink(missing_ok=True)
                    # Abort before Git can try a real connection if the entry point overrides its transport.
                    command = ('test -z "${GIT_SSH_COMMAND+x}"; '
                               'git -c core.sshCommand=git-ssh-probe ls-remote "ssh://$1/repo" 2>/dev/null || true')
                    self.command('bash', '-eu', '-c', guest_setup, '--', str(os.getuid()), str(os.getgid()),
                                 command, host)
                    self.assertEqual(self.record.read_text().strip(), expected)

    def test_offline_targets_use_only_sources_and_temporary_state(self):
        (self.home / '.ssh').mkdir()
        (self.home / '.gitconfig').touch()
        self.env['SSH_AUTH_SOCK'] = '/ignored/agent'
        for language, entry in [('go', 'go'), ('node', 'node'), ('rust', 'cargo'), ('python', 'python')]:
            with self.subTest(language=language):
                self.template(language, reply='y\n')
                self.command('make', 'd-test-offline', 'VERSION=fixture', 'OPT=--privileged')
                call = json.loads(self.record.read_text().splitlines()[-1])
                scratch = '/tmp:exec' if language in ('go', 'rust') else '/tmp'
                self.assertEqual(call[:21], ['run', '--rm', '--pull=never', '--network', 'none', '--read-only',
                                             '--cap-drop', 'ALL', '--label', 'io.github.hinoshiba.native-tmpfs=private-test',
                                             '--tmpfs', scratch, '--user', f'{os.getuid()}:{os.getgid()}',
                                             '--mount', f'type=bind,src={self.project},dst=/workspace,readonly',
                                             '-w', '/workspace', '-e', 'HOME=/tmp',
                                             ('golang' if language == 'go' else language) + ':fixture'])
                self.assertEqual(call[21:23], ['/bin/setpriv', '--no-new-privs'])
                self.assertIn(entry, call[23:])
                self.assertNotIn('--privileged', call)
                self.assertFalse(any('SSH' in arg or '.gitconfig' in arg for arg in call))

    def test_attach_allocates_a_tty_for_terminal_input(self):
        self.template('node')
        master, slave = pty.openpty()
        try:
            subprocess.run(['make', 'd-attach'], env=self.env, cwd=self.project, stdin=slave,
                           stdout=subprocess.DEVNULL, check=True)
        finally:
            os.close(master)
            os.close(slave)
        self.assertIn('--tty', json.loads(self.record.read_text()))

    def test_daemon_bind_paths_with_delimiters_fail_before_docker(self):
        self.template('go')
        self.env['DOCKERFILES_DOCKER_SSH_SOCK'] = '/run/custom,agent.sock'
        result = self.command('make', 'd-test', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('comma or quote', result.stderr)
        self.assertFalse(self.record.exists())

    def test_template_decline_and_repeat_preserve_project_files(self):
        self.template('go')
        makefile = self.project / 'Makefile'
        makefile.write_text('local changes\n')
        self.assertNotEqual(self.template('python', reply='n\n', check=False).returncode, 0)
        self.assertEqual(makefile.read_text(), 'local changes\n')
        self.template('go', reply='y\n')
        self.assertEqual((self.project / '.gitignore').read_text().splitlines(), ['bin/', 'vendor/', 'go.sum'])
        self.assertNotEqual(self.template('../go', check=False).returncode, 0)

    def test_work_helpers_pass_configured_checkout_and_quoted_make_options(self):
        self.recorder('make')
        checkout = self.home / 'git/custom checkout'
        checkout.mkdir()
        self.env['PATH_DOCKERFILES'] = str(checkout)
        for helper in ('work', 'work-git'):
            with self.subTest(helper=helper):
                self.command('bash', WORKBENCH / f'scripts/{helper}.sh', 'python')
                start, stop = [json.loads(line) for line in self.record.read_text().splitlines()[-2:]]
                self.assertEqual(start[:3], ['-C', str(checkout), 'target=python'])
                if helper == 'work-git':
                    self.assertEqual(start[3:], ['mount=' + str(self.home / 'git'), 'work_dir=' + str(self.project)])
                self.assertEqual(stop, ['-C', str(checkout), 'stop', 'target=python'])

        self.command('bash', WORKBENCH / 'scripts/work-cve-maker.sh')
        start, stop = [json.loads(line) for line in self.record.read_text().splitlines()[-2:]]
        self.assertIn('target=cvemaker', start)
        self.assertEqual(stop, ['stop', 'target=cvemaker'])
        result = self.command('bash', '-ec', 'source "$1"; pwd -P', '--', WORKBENCH / 'scripts/dockerfiles.sh')
        self.assertEqual(result.stdout.strip(), str(checkout))

    def test_work_git_keeps_project_when_entered_through_guest_home_alias(self):
        self.recorder('make')
        alias = self.home.parent / 'guest home'
        alias.symlink_to(self.home, target_is_directory=True)
        self.command('bash', '-ec', 'cd "$1" && bash "$2" python', 'bash',
                     alias / 'git' / self.project.name, WORKBENCH / 'scripts/work-git.sh')
        start, stop = map(json.loads, self.record.read_text().splitlines())
        self.assertIn('mount=' + str(self.home / 'git'), start)
        self.assertIn('work_dir=' + str(self.project), start)
        self.assertIn('stop', stop)
