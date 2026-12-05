"""Backend regression checks; no installed engines, sockets or network required."""

import hashlib
import io
import json
import os
from pathlib import Path
import pty
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from container_runtime import Runtime, apple_service_root, apple_supported, image_repository, install_apple_package


def completed(stdout="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


class RuntimeTests(unittest.TestCase):
    def test_apple_service_root_requires_an_unambiguous_running_store(self):
        root = Path('/private/a').resolve()
        for record in ({'appRoot': '/private/a'}, {'paths': {'appRoot': '/private/a/'}}):
            self.assertEqual(apple_service_root(dict(record, status='running')), root)
            self.assertIsNone(apple_service_root(dict(record, status='stopped')))
        for record in ({}, {'paths': None}, {'paths': {'appRoot': 5}}, {'appRoot': 'relative'},
                       {'appRoot': '/private/b', 'paths': {'appRoot': '/private/a'}}):
            with self.subTest(record=record):
                self.assertIsNone(apple_service_root(dict(record, status='running')))

    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def apple(self):
        with patch("container_runtime.apple_supported", return_value=True):
            return Runtime("apple")

    def test_apple_short_registry_uses_the_active_property_once_and_fails_closed(self):
        image = 'hinoshiba/claude-codex:latest'
        for domain, expected in [('docker.io', True), ('registry-1.docker.io', True),
                                 ('private.example', False), ('docker.io.example', False), (None, False)]:
            with self.subTest(domain=domain):
                runtime = self.apple()
                response = completed(json.dumps({'registry': {'domain': domain}}))
                with patch.object(runtime, 'call', return_value=response) as call:
                    self.assertIs(runtime.apple_registry_matches_reference(image), expected)
                    self.assertIs(runtime.apple_registry_matches_reference('hinoshiba/workbench:latest'), expected)
                    call.assert_called_once_with(['system', 'property', 'list', '--format', 'json'],
                                                 capture=True, check=False, timeout=2)
        for response in [completed('{}'), completed('null'), completed('plain text'), completed(returncode=1),
                         subprocess.TimeoutExpired(['container'], 2)]:
            with self.subTest(response=response), patch.object(Runtime, 'call', side_effect=[response]):
                self.assertFalse(self.apple().apple_registry_matches_reference(image))

    def test_apple_qualified_and_already_observed_registry_need_no_property_command(self):
        runtime = self.apple()
        with patch.object(runtime, 'call') as call:
            self.assertFalse(runtime.apple_registry_matches_reference('hinoshiba/workbench:latest',
                                                                     settings={'registry': {'domain': 'private.test'}}))
            for registry in ('docker.io', 'index.docker.io', 'private.test', 'localhost', '127.0.0.1:5000'):
                self.assertTrue(runtime.apple_registry_matches_reference(registry + '/hinoshiba/workbench:latest'))
            call.assert_not_called()

    def test_apple_socket_opt_out_checks_metadata_and_actual_mounts(self):
        environment = ['DOCKERFILES_SSH_AGENT_DISABLED=1', 'DOCKER_SOCKET_DISABLED=1']
        for ssh, mounts, error in ((False, [], None),
                                   (True, [], 'ssh_agent=n'),
                                   (False, ['/run/host-services/ssh-auth.sock'], 'ssh_agent=n'),
                                   (False, ['/var/run/docker.sock'], 'docker_socket=n')):
            with self.subTest(ssh=ssh, mounts=mounts):
                config = dict(ssh=ssh, mounts=[dict(destination=path) for path in mounts],
                              initProcess=dict(environment=environment))
                runtime = self.apple()
                with patch.object(runtime, 'call', return_value=completed(json.dumps([dict(configuration=config)]))):
                    if error:
                        with self.assertRaisesRegex(RuntimeError, error):
                            runtime.require_disabled_integrations('sample', ssh_agent=True, docker_socket=True,
                                                                  ssh_files=False)
                    else:
                        runtime.require_disabled_integrations('sample', ssh_agent=True, docker_socket=True,
                                                              ssh_files=False)

    def test_ssh_file_opt_out_reuse_checks_reserved_paths_and_link_metadata(self):
        marker = ['DOCKERFILES_SSH_FILES_DISABLED=1']
        homes = marker + ['LOCAL_HOME=/Users/example', 'LOCAL_WHOAMI=example']
        cases = [
            (homes, '/run/dockerfiles-ssh-agent.sock', True),
            (homes, '/Users/example/.ssh-backup', True),
            (homes, '/Users/example/.host.ssh/unknown-name', False),
            (homes, '/home/example/.ssh', False),
            (homes + ['DOCKERFILES_APPLE_SSH_LINKS={}'], '/src', False),
            (homes + ['SSH_AGENT_ALIAS=/configured.sock'], '/src', False),
            ([], '/src', False),
            (marker, '/project/.ssh', True),
        ]
        for engine in ('apple', 'docker'):
            runtime = self.apple() if engine == 'apple' else Runtime(engine)
            for environment, destination, allowed in cases:
                with self.subTest(engine=engine, destination=destination, allowed=allowed):
                    if engine == 'apple':
                        config = dict(ssh=True, mounts=[dict(destination=destination)],
                                      initProcess=dict(environment=environment))
                        record = dict(configuration=config)
                    else:
                        record = dict(Config=dict(Env=environment), Mounts=[dict(Destination=destination)])
                    with patch.object(runtime, 'call', return_value=completed(json.dumps([record]))):
                        if allowed:
                            runtime.require_disabled_integrations('sample', ssh_agent=False, docker_socket=False,
                                                                  ssh_files=True)
                        else:
                            with self.assertRaisesRegex(RuntimeError, 'ssh_files=n'):
                                runtime.require_disabled_integrations('sample', ssh_agent=False, docker_socket=False,
                                                                      ssh_files=True)

    def test_gpg_opt_out_requires_creation_policy_and_no_unrequested_host_key_shares(self):
        home = '/Users/fixture'
        env = ['LOCAL_HOME=' + home, 'LOCAL_WHOAMI=fixture']
        disabled = env + ['DOCKERFILES_GPG_FILES_DISABLED=1']
        for engine in ('apple', 'docker'):
            runtime = self.apple() if engine == 'apple' else Runtime(engine)
            for environment, target, source, accepted in (
                    (disabled, '/var/run/docker.sock', '/run/daemon.sock', True),
                    (disabled, home + '/git', home + '/git', True),
                    (env, '/src', '/src', False),
                    (disabled, home + '/.gnupg/private-keys-v1.d', '/fixture', False),
                    (disabled, home + '/.docker.credential.gpg', '/fixture', False),
                    (disabled, '/src', home + '/.gnupg/pubring.kbx', False),
                    (disabled, '/home/fixture/.gnupg', '/fixture', False)):
                with self.subTest(engine=engine, source=source, target=target):
                    if engine == 'apple':
                        config = dict(ssh=False, initProcess=dict(environment=environment),
                                      mounts=[dict(destination=target, source=source)])
                        record = dict(configuration=config)
                    else:
                        record = dict(Config=dict(Env=environment), Mounts=[dict(Destination=target, Source=source)])
                    opts = dict(ssh_agent=False, docker_socket=False, ssh_files=False, gpg_files=True, record=record)
                    if accepted:
                        runtime.require_disabled_integrations('sample', **opts)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'gpg_files=n|shares host GPG files'):
                            runtime.require_disabled_integrations('sample', **opts)

    def test_gpg_file_policy_distinguishes_the_managed_guest_root_from_host_root_binds(self):
        environment = ['LOCAL_HOME=/Users/fixture', 'DOCKERFILES_GPG_FILES_DISABLED=1']
        cases = [
            ('/engine/volumes/root.img', '/', 'block', 'volume', True),
            ('/engine/volumes/root.img', '/', 'volume', 'volume', True),
            ('/', '/mnt/host', 'virtiofs', 'bind', False),
            ('/', '/', 'virtiofs', 'bind', False),
            ('/fixture/project', '/', 'virtiofs', 'bind', False),
            ('/Users/fixture/.gnupg/test', '/', 'block', 'volume', False),
        ]
        for engine in ('apple', 'docker'):
            runtime = self.apple() if engine == 'apple' else Runtime(engine)
            for source, target, apple_type, docker_type, allowed in cases:
                with self.subTest(engine=engine, source=source, target=target, allowed=allowed):
                    if engine == 'apple':
                        mount = dict(source=source, destination=target, type={apple_type: {}})
                        config = dict(ssh=False, initProcess=dict(environment=environment), mounts=[mount])
                        record = dict(configuration=config)
                    else:
                        record = dict(Config=dict(Env=environment), Mounts=[
                            dict(Source=source, Destination=target, Type=docker_type)])
                    opts = dict(ssh_agent=False, docker_socket=False, ssh_files=False, gpg_files=True, record=record)
                    if allowed:
                        runtime.require_disabled_integrations('fixture', **opts)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'shares host GPG files'):
                            runtime.require_disabled_integrations('fixture', **opts)

    def test_supported_os_arch_matrix(self):
        for system, arch, version, expected in [
            ("Darwin", "arm64", "26.5.2", True),
            ("Darwin", "aarch64", "27.0", True),
            ("Darwin", "arm64", "15.7", False),
            ("Darwin", "x86_64", "26.0", False),
            ("Linux", "aarch64", "", False),
            ("Darwin", "arm64", "", False),
        ]:
            with self.subTest(system=system, arch=arch, version=version), \
                    patch("container_runtime.platform.system", return_value=system), \
                    patch("container_runtime.platform.machine", return_value=arch), \
                    patch("container_runtime.platform.mac_ver", return_value=(version, (), "")):
                self.assertEqual(apple_supported(), expected)

    def test_auto_prefers_apple_even_when_not_installed(self):
        with patch("container_runtime.apple_supported", return_value=True), \
                patch("container_runtime.shutil.which", return_value=None):
            self.assertEqual(Runtime().engine, "apple")

    def test_auto_uses_docker_elsewhere(self):
        with patch("container_runtime.apple_supported", return_value=False):
            self.assertEqual(Runtime().engine, "docker")
            with self.assertRaisesRegex(RuntimeError, "macOS 26"):
                Runtime("apple")

    def test_explicit_docker_overrides_apple(self):
        with patch("container_runtime.apple_supported", return_value=True):
            self.assertEqual(Runtime("docker").engine, "docker")

    def test_unknown_engine_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "engine must"):
            Runtime("podman")

    def test_install_opt_out_does_not_install_or_fallback(self):
        runtime = self.apple()
        runtime.auto_install = False
        with patch("container_runtime.shutil.which", return_value=None), \
                patch("container_runtime.subprocess.run") as run:
            with self.assertRaisesRegex(RuntimeError, "auto_install=n"):
                runtime.ensure()
            run.assert_not_called()

    def test_missing_brew_uses_official_signed_package(self):
        runtime = self.apple()
        with patch("container_runtime.shutil.which", side_effect=[None, None, '/usr/local/bin/container']), \
                patch("container_runtime.install_apple_package") as install, \
                patch.object(runtime, 'call', return_value=completed('[]')):
            runtime.ensure()
        install.assert_called_once_with()

    def test_auto_installs_apple_then_checks_service(self):
        runtime = self.apple()
        with patch("container_runtime.shutil.which", side_effect=[None, "/opt/homebrew/bin/brew", "/opt/homebrew/bin/container"]), \
                patch("container_runtime.subprocess.run", return_value=completed("[]")) as run:
            runtime.ensure()
        self.assertEqual(run.call_args_list[0].args[0], ["brew", "install", "container"])
        self.assertEqual(run.call_args_list[1].args[0], ["container", "list", "--quiet"])

    def test_service_probe_failure_starts_then_verifies(self):
        runtime = self.apple()
        with patch("container_runtime.shutil.which", return_value="/usr/local/bin/container"), \
                patch.object(runtime, "call", side_effect=[completed(returncode=1), completed(), completed("[]")]) as call:
            runtime.ensure()
        self.assertEqual(call.call_args_list[1].args[0], ["system", "start", "--enable-kernel-install"])
        self.assertTrue(call.call_args_list[2].kwargs.get("capture"))

    def test_running_service_is_not_restarted(self):
        runtime = self.apple()
        with patch("container_runtime.shutil.which", return_value="container"), \
                patch.object(runtime, "call", return_value=completed("[]")) as call:
            runtime.ensure()
        self.assertEqual(call.call_count, 1)

    def test_docker_missing_and_unavailable_are_distinct(self):
        runtime = Runtime("docker")
        with patch("container_runtime.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                runtime.ensure()
        with patch("container_runtime.shutil.which", return_value="docker"), \
                patch.object(runtime, "call", return_value=completed(returncode=1)):
            with self.assertRaisesRegex(RuntimeError, "Cannot connect"):
                runtime.ensure()

    def test_docker_health_checks_the_server_in_the_selected_context(self):
        runtime = Runtime("docker")
        with patch("container_runtime.shutil.which", return_value="docker"), \
                patch.object(runtime, "call", return_value=completed("29.5.3\n")) as call:
            runtime.ensure()
        call.assert_called_once_with(("version", "--format", "{{.Server.Version}}"),
                                     capture=True, check=False, timeout=10)

    def test_call_preserves_arguments_and_terminal(self):
        runtime = Runtime("docker")
        args = ["run", "-v", "/a b/$c:/a b/$c", "image", "echo", "$(touch /bad)"]
        with patch("container_runtime.subprocess.run", return_value=completed()) as run:
            runtime.call(args)
        self.assertEqual(run.call_args.args[0], ["docker", *args])
        self.assertIsNone(run.call_args.kwargs["stdout"])
        self.assertIsNone(run.call_args.kwargs["stderr"])
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_run_memory_and_exec_terminal_options(self):
        runtime = self.apple()
        with patch.object(runtime, "call") as call:
            runtime.run(["-i", "-t"], "image", ["/bin/bash"])
            self.assertEqual(call.call_args.args[0], ["run", "--memory", "4g", "-i", "-t", "image", "/bin/bash"])
            runtime.exec(["-i", "-t", "workbench", "/bin/bash"])
            self.assertEqual(call.call_args.args[0], ["exec", "-i", "-t", "workbench", "/bin/bash"])

    def detached_apple_pty(self, failure=None):
        runtime = self.apple()
        descriptors = []
        real_openpty = pty.openpty

        def open_terminal():
            descriptors.extend(real_openpty())
            return tuple(descriptors)

        def execute(command, **kwargs):
            import fcntl
            self.assertEqual(command, ['container', 'run', '--memory', '4g', '--detach', '--interactive', '--tty', 'image'])
            self.assertEqual(kwargs['stdin'], descriptors[1])
            self.assertTrue(os.isatty(kwargs['stdin']))
            dimensions = fcntl.ioctl(kwargs['stdin'], termios.TIOCGWINSZ, b'\0' * 8)
            self.assertEqual(struct.unpack('HHHH', dimensions)[:2], (24, 80))
            if failure:
                raise failure
            return completed()

        with patch('container_runtime.sys.stdin.isatty', return_value=False), \
                patch('pty.openpty', side_effect=open_terminal), \
                patch('container_runtime.subprocess.run', side_effect=execute):
            if failure:
                with self.assertRaises(type(failure)):
                    runtime.run(['--detach', '--interactive', '--tty'], 'image', [])
            else:
                self.assertEqual(runtime.run(['--detach', '--interactive', '--tty'], 'image', []).returncode, 0)
        self.assertEqual(len(descriptors), 2)
        for descriptor in descriptors:
            with self.assertRaises(OSError, msg='temporary host PTY must close after native run'):
                os.fstat(descriptor)

    def test_apple_unattended_detach_uses_temporary_pty_and_closes_it(self):
        self.detached_apple_pty()

    def test_apple_detach_closes_temporary_pty_when_run_fails(self):
        self.detached_apple_pty(subprocess.CalledProcessError(1, 'container run'))

    def test_docker_detach_does_not_create_host_pty(self):
        runtime = Runtime('docker')
        options = ['--detach', '--interactive', '--tty']
        with patch('container_runtime.sys.stdin.isatty', return_value=False), \
                patch('pty.openpty') as open_terminal, \
                patch.object(runtime, 'call') as call:
            runtime.run(options, 'image', [])
        open_terminal.assert_not_called()
        call.assert_called_once_with(['run', *options, 'image'])

    def test_apple_detach_inherits_existing_terminal(self):
        runtime = self.apple()
        options = ['--detach', '--interactive', '--tty']
        with patch('container_runtime.sys.stdin.isatty', return_value=True), \
                patch('pty.openpty') as open_terminal, \
                patch.object(runtime, 'call') as call:
            runtime.run(options, 'image', [])
        open_terminal.assert_not_called()
        call.assert_called_once_with(['run', '--memory', '4g', *options, 'image'])

    def test_guest_detach_and_tty_arguments_preserve_piped_input(self):
        runtime = self.apple()
        command = ['example', '--detach', '--tty']
        with patch('container_runtime.sys.stdin.isatty', return_value=False), \
                patch('pty.openpty') as open_terminal, patch.object(runtime, 'call') as call:
            runtime.run(['--interactive'], 'image', command)
        open_terminal.assert_not_called()
        call.assert_called_once_with(['run', '--memory', '4g', '--interactive', 'image', *command])

    def test_memory_override_does_not_change_docker(self):
        with patch.dict(os.environ, {"CONTAINER_MEMORY": "8g"}):
            runtime = self.apple()
            with patch.object(runtime, "call") as call:
                runtime.run([], "image", [])
                self.assertEqual(call.call_args.args[0], ["run", "--memory", "8g", "image"])
            runtime = Runtime("docker")
            with patch.object(runtime, "call") as call:
                runtime.run([], "image", [])
                self.assertEqual(call.call_args.args[0], ["run", "image"])

    def test_empty_make_exports_keep_memory_defaults(self):
        runtime = self.apple()
        with patch.dict(os.environ, {"CONTAINER_MEMORY": "", "CONTAINER_BUILD_MEMORY": ""}), \
                patch.object(runtime, "call") as call:
            runtime.run([], "image", [])
            self.assertEqual(call.call_args.args[0][1:3], ["--memory", "4g"])
            runtime.build(".", "image", [], False)
            self.assertEqual(call.call_args.args[0][1:3], ["--memory", "4g"])

    def test_unresponsive_docker_health_is_bounded(self):
        runtime = Runtime("docker")
        with patch("container_runtime.shutil.which", return_value="docker"), \
                patch.object(runtime, "call", side_effect=subprocess.TimeoutExpired("docker version", 10)) as call:
            with self.assertRaisesRegex(RuntimeError, "Cannot connect"):
                runtime.ensure()
        self.assertEqual(call.call_args.kwargs["timeout"], 10)

    def test_native_build_commands_and_proxy_argument(self):
        for engine in ("apple", "docker"):
            runtime = self.apple() if engine == "apple" else Runtime(engine)
            with self.subTest(engine=engine), patch.object(runtime, "call") as call:
                runtime.build("directory with spaces", "local/workbench:tag", ["strict=24.04", "https_proxy=http://proxy:80"], True)
                args = call.call_args.args[0]
                self.assertEqual(args[0], "build")
                self.assertIn("--no-cache", args)
                self.assertEqual(args[-7:], ["--build-arg", "strict=24.04", "--build-arg", "https_proxy=http://proxy:80", "-t", "local/workbench:tag", "directory with spaces"])
                self.assertEqual("--memory" in args, engine == "apple")

    def test_apple_launch_refresh_uses_run_platform_but_explicit_pull_stays_native(self):
        runtime = self.apple()
        for env, expected in [(None, "linux/arm64"), ("", "linux/arm64"),
                              ("linux/amd64", "linux/amd64"), ("linux/arm/v7", "linux/arm/v7"),
                              ("linux/arm64/v8", "linux/arm64/v8")]:
            environment = {} if env is None else {"CONTAINER_DEFAULT_PLATFORM": env}
            with self.subTest(env=env), patch.dict(os.environ, environment, clear=True), patch.object(runtime, "call") as call:
                runtime.pull("repo:tag", for_run=True)
                call.assert_called_once_with(["image", "pull", "--platform", expected, "repo:tag"])
                runtime.pull("repo:tag")
                self.assertEqual(call.call_args.args[0], ["image", "pull", "repo:tag"])
        docker = Runtime("docker")
        with patch.object(docker, "call") as call, patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM="linux/amd64"):
            docker.pull("repo:tag", for_run=True)
            call.assert_called_once_with(["pull", "repo:tag"])

    def test_docker_workbench_pin_requires_the_requested_repo_digest_and_platform(self):
        runtime = Runtime('docker')
        pin = 'sha256:' + 'a' * 64
        image = 'docker.io/hinoshiba/workbench:release@' + pin
        ref = 'hinoshiba/workbench@' + pin
        cases = [
            ({}, '1.49', 'linux/arm64', '', [ref], 'linux/arm64'),
            ({}, '1.48', 'linux/arm64', 'v8', [ref], 'linux/arm64'),
            ({'DOCKER_DEFAULT_PLATFORM': 'linux/amd64'}, '1.49', 'linux/amd64', '', [ref], 'linux/amd64'),
            ({}, '1.48', 'linux/amd64', '', [ref], None),
            ({}, '1.48', 'linux/arm64', 'v9', [ref], None),
            ({}, '1.49', 'linux/amd64', '', [ref], None),
            ({}, '1.49', 'linux/arm64', '', ['other/workbench@' + pin], None),
            ({}, '1.49', 'linux/arm64', '', [ref[:-1] + 'b'], None),
            ({}, '1.49', 'linux/arm64', '', None, None),
        ]
        for env, api, os_arch, variant, refs, match in cases:
            with self.subTest(env=env, api=api, os_arch=os_arch, variant=variant, refs=refs), patch.dict(
                    os.environ, env, clear=True):
                replies = [completed('linux/arm64 1.57 ' + api), completed('\n'.join([os_arch, variant, json.dumps(refs)]))]
                with patch.object(runtime, 'call', side_effect=replies) as cli:
                    self.assertEqual(runtime.cached_docker_workbench_platform(image), match)
                    self.assertEqual(cli.call_args.args[0][-1], image)
                    self.assertEqual('--platform' in cli.call_args.args[0], api == '1.49')
        with patch.dict(os.environ, clear=True), patch.object(runtime, 'call', side_effect=[
                completed('linux/amd64 1.57 1.49'), completed(returncode=1)]):
            self.assertIsNone(runtime.cached_docker_workbench_platform(image))
        with patch.dict(os.environ, clear=True), patch.object(runtime, 'call', return_value=completed('linux/amd64 1.42 1.49')) as cli:
            self.assertIsNone(runtime.cached_docker_workbench_platform(image))
            cli.assert_called_once()
        with patch.object(runtime, 'call') as cli:
            self.assertIsNone(runtime.cached_docker_workbench_platform('hinoshiba/workbench:latest'))
            cli.assert_not_called()

    def test_execution_reuses_only_the_exact_installed_native_workbench_index(self):
        runtime = self.apple()
        digest = "sha256:" + "a" * 64
        manifest = "sha256:" + "b" * 64
        image = "hinoshiba/workbench:202648@" + digest
        native = {"os": "linux", "architecture": "arm64"}
        variant = {"platform": native, "config": native, "digest": manifest}
        descriptor = {"digest": digest, "mediaType": "application/vnd.oci.image.index.v1+json"}
        configuration = {"name": "docker.io/hinoshiba/workbench@" + digest, "descriptor": descriptor}
        record = {"configuration": configuration, "variants": [variant]}
        valid = [record, dict(record, variants=[dict(variant, platform=dict(native, variant="v8"))])]
        invalid = [
            dict(record, configuration=dict(configuration, name="docker.io/hinoshiba/workbench:latest")),
            dict(record, configuration=dict(configuration, descriptor=dict(descriptor, digest=manifest))),
            dict(record, configuration=dict(configuration, descriptor=dict(descriptor, mediaType="manifest"))),
            dict(record, variants=[]), dict(record, variants=[variant, variant]),
            dict(record, variants=[dict(variant, platform=dict(native, architecture="amd64"))]),
            dict(record, variants=[dict(variant, platform=dict(native, variant="8"))]),
            dict(record, variants=[dict(variant, config=dict(native, architecture="amd64"))]),
            dict(record, variants=[dict(variant, digest="abbreviated")]),
            dict(record, variants=[{"platform": native}]),
        ]
        for candidate in valid + invalid:
            expected = ["inspect"] if candidate in valid else ["inspect", "pull"]
            # These cases isolate how the native inspect record proves a cache hit.
            with self.subTest(candidate=candidate), patch.object(runtime, 'apple_registry_matches_reference', return_value=True), \
                    patch.dict(runtime.__dict__, _apple_pull_has_download_limit=True), \
                    patch.object(runtime, "call", return_value=completed(json.dumps([candidate]))) as call:
                runtime.pull(image, for_run=True)
                self.assertEqual([event.args[0][1] for event in call.call_args_list], expected)
        for result in (completed("not found", 1), completed("[]"), completed("invalid JSON"),
                       subprocess.TimeoutExpired("inspect", 10)):
            with self.subTest(result=result), patch.object(runtime, 'apple_registry_matches_reference', return_value=True), \
                    patch.dict(runtime.__dict__, _apple_pull_has_download_limit=True), \
                    patch.object(runtime, "call", side_effect=[result, completed()]) as call:
                runtime.pull(image, for_run=True)
                self.assertEqual(call.call_args.args[0], ["image", "pull", "--platform", "linux/arm64",
                                                        "--max-concurrent-downloads", "6", image])

    def test_foreign_malformed_other_platform_and_explicit_pulls_keep_native_arguments(self):
        digest = "sha256:" + "a" * 64
        image = "hinoshiba/workbench:latest@" + digest
        cases = [(self.apple(), image, "linux/amd64", True), (self.apple(), image, "linux/arm64/v8", True),
                 (self.apple(), image, "", False), (Runtime("docker"), image, "", True)]
        for reference in ("hinoshiba/workbench:latest@sha256:abc", "docker.io/hinoshiba/workbench-test:latest",
                          "ghcr.io/apple/containerization/vminit:latest", "localhost/hinoshiba/workbench@" + digest,
                          "hinoshiba/claude-codex@" + digest):
            cases.append((self.apple(), reference, "", True))
        for runtime, reference, platform, for_run in cases:
            with self.subTest(reference=reference, platform=platform, for_run=for_run), patch.dict(
                    os.environ, CONTAINER_DEFAULT_PLATFORM=platform), patch.object(runtime, "call") as call:
                runtime.pull(reference, for_run=for_run)
                if runtime.engine == "docker":
                    command = ["pull", reference]
                else:
                    selection = ["--platform", platform or "linux/arm64"] if for_run else []
                    command = ["image", "pull", *selection, reference]
                call.assert_called_once_with(command)

    def test_official_native_workbench_downloads_probe_local_cli_once(self):
        image = 'hinoshiba/workbench:latest'
        qualified = 'docker.io/hinoshiba/workbench:202648'
        probe = ['image', 'pull', '--help']
        old_args = ['image', 'pull', '--platform', 'linux/arm64']
        option = '--max-concurrent-downloads'
        for help_result, supported in [
                (completed('  --max-concurrent-downloads <count>   Maximum concurrent layer downloads.'), True),
                (completed('  --platform <platform>'), False), (completed(option, 1), False),
                (subprocess.TimeoutExpired('container', 3), False)]:
            runtime = self.apple()
            with self.subTest(probe=help_result), patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM=''), \
                    patch.object(runtime, 'apple_registry_matches_reference', return_value=True), \
                    patch.object(runtime, 'call', side_effect=[help_result, completed(), completed()]) as call:
                runtime.pull(image, for_run=True)
                runtime.pull(qualified, for_run=True)
                args = [*old_args, option, '6'] if supported else old_args
                self.assertEqual([item.args[0] for item in call.call_args_list],
                                 [probe, [*args, image], [*args, qualified]])
                self.assertEqual(call.call_args_list[0].kwargs, dict(capture=True, check=False, timeout=3))
                self.assertEqual(call.call_args_list[1].kwargs, {})

    def test_short_workbench_on_an_unconfirmed_registry_keeps_the_native_limit(self):
        runtime = self.apple()
        image = 'hinoshiba/workbench:latest'
        with patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM=''), \
                patch.object(runtime, 'apple_registry_matches_reference', return_value=False) as registry, \
                patch.object(runtime, 'call') as call:
            runtime.pull(image, for_run=True)
            registry.assert_called_once_with(image)
            call.assert_called_once_with(['image', 'pull', '--platform', 'linux/arm64', image])

    def test_verified_local_pin_skips_help_and_rate_limit_is_not_retried(self):
        runtime = self.apple()
        image = 'docker.io/hinoshiba/workbench@sha256:' + 'a' * 64
        with patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM=''), \
                patch.object(runtime, '_has_installed_workbench_pin', return_value=True), \
                patch.object(runtime, 'apple_registry_matches_reference') as registry, patch.object(runtime, 'call') as call:
            runtime.pull(image, for_run=True)
            registry.assert_not_called()
            call.assert_not_called()
        failure = subprocess.CalledProcessError(1, 'image pull', stderr='429 Too Many Requests')
        with patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM=''), \
                patch.object(runtime, '_has_installed_workbench_pin', return_value=False), \
                patch.object(runtime, 'call', side_effect=[completed('--max-concurrent-downloads <count>'), failure]) as call:
            with self.assertRaises(subprocess.CalledProcessError) as error:
                runtime.pull(image, for_run=True)
            self.assertIs(error.exception, failure)
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args.args[0],
                             ['image', 'pull', '--platform', 'linux/arm64', '--max-concurrent-downloads', '6', image])

    def test_cached_entrypoint_follows_the_selected_apple_variant(self):
        runtime = self.apple()
        def variant(arch, value, entrypoint):
            platform = {"os": "linux", "architecture": arch}
            if value is not None:
                platform["variant"] = value
            return {"platform": platform, "config": {"config": {"Entrypoint": [entrypoint]}}}
        variants = [variant("arm", "v6", "arm6"), variant("arm", "v7", "arm7"),
                    variant("amd64", "v1", "raw-variant"), variant("amd64", None, "x86"),
                    variant("arm64", "8", "raw-variant"), variant("arm64", None, "arm8")]
        with patch.object(runtime, "call", return_value=completed(json.dumps([{"variants": variants}]))):
            for requested, command in [("", "arm8"), ("linux/arm64/v8", "arm8"), ("linux/aarch64/8", "arm8"),
                                       ("linux/arm/v6", "arm6"), ("linux/arm/v7", "arm7"),
                                       ("linux/x86_64/v1", "x86")]:
                with self.subTest(requested=requested), patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM=requested):
                    self.assertEqual(runtime.inspect_image_entrypoint("image"), [command])
            for invalid in ("linux/arm64/v9", "linux/armhf/v6", "linux/", "linux/arm64/v8/extra"):
                with self.subTest(invalid=invalid), patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM=invalid):
                    with self.assertRaisesRegex(RuntimeError, "Invalid Apple execution platform"):
                        runtime.inspect_image_entrypoint("image")
            with patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM="linux/arm/v5"):
                with self.assertRaisesRegex(RuntimeError, "No loaded image variant"):
                    runtime.inspect_image_entrypoint("image")

    def test_amd64_only_cache_needs_explicit_amd64_on_an_apple_host(self):
        runtime = self.apple()
        images = [{"variants": [{"platform": {"os": "linux", "architecture": "amd64"},
                                 "config": {"config": {"Entrypoint": ["x86-entry"]}}}]}]
        with patch.dict(os.environ, {}, clear=True), patch.object(runtime, "call", return_value=completed(json.dumps(images))):
            with self.assertRaisesRegex(RuntimeError, "No loaded image variant matches linux/arm64"):
                runtime.inspect_image_entrypoint("amd64-only")
            with patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM="linux/amd64"):
                self.assertEqual(runtime.inspect_image_entrypoint("amd64-only"), ["x86-entry"])

    def test_native_pull_tag_start_remove_commands(self):
        for engine in ("apple", "docker"):
            runtime = self.apple() if engine == "apple" else Runtime(engine)
            with self.subTest(engine=engine), patch.object(runtime, "call") as call:
                runtime.pull("alpine:3.22")
                self.assertEqual(call.call_args.args[0], (["image", "pull"] if engine == "apple" else ["pull"]) + ["alpine:3.22"])
                runtime.tag("old", "new")
                self.assertEqual(call.call_args.args[0], ["image", "tag", "old", "new"])
                runtime.start("workbench")
                self.assertEqual(call.call_args.args[0], ["start", "workbench"])
                runtime.remove("workbench")
                self.assertEqual(call.call_args.args[0], ["delete" if engine == "apple" else "rm", "--force", "workbench"])

    def test_docker_entrypoint_list_or_null(self):
        runtime = Runtime("docker")
        for output, expected in [('null', []), ('["/entrypoint.sh", "arg with spaces"]', ["/entrypoint.sh", "arg with spaces"])]:
            with self.subTest(output=output), patch.object(runtime, "call", return_value=completed(output)):
                self.assertEqual(runtime.inspect_image_entrypoint("image"), expected)

    def test_apple_entrypoint_selects_platform(self):
        runtime = self.apple()
        images = [{"variants": [
            {"platform": {"architecture": "amd64", "os": "linux"}, "config": {"config": {"Entrypoint": ["x86-entry"]}}},
            {"platform": {"architecture": "arm64", "os": "linux"}, "config": {"config": {"Entrypoint": ["arm-entry"]}}},
        ]}]
        with patch.object(runtime, "call", return_value=completed(json.dumps(images))), \
                patch("container_runtime.platform.machine", return_value="arm64"):
            self.assertEqual(runtime.inspect_image_entrypoint("image"), ["arm-entry"])
            with patch.dict(os.environ, {"CONTAINER_DEFAULT_PLATFORM": "linux/amd64"}):
                self.assertEqual(runtime.inspect_image_entrypoint("image"), ["x86-entry"])
            with patch.dict(os.environ, {"CONTAINER_DEFAULT_PLATFORM": "linux/s390x"}):
                with self.assertRaisesRegex(RuntimeError, "No loaded image variant"):
                    runtime.inspect_image_entrypoint("image")

    def test_invalid_entrypoint_is_not_silently_ignored(self):
        runtime = Runtime("docker")
        with patch.object(runtime, "call", return_value=completed('"not-an-array"')):
            with self.assertRaisesRegex(RuntimeError, "Invalid image entrypoint"):
                runtime.inspect_image_entrypoint("image")

    def test_exact_container_names_not_substring(self):
        runtime = Runtime("docker")
        rows = "workbench-copy\trunning\nworkbench\texited\n"
        with patch.object(runtime, "call", return_value=completed(rows)) as call:
            self.assertEqual(runtime.container_state("workbench"), "stopped")
            self.assertEqual(runtime.container_state("workbench-copy"), "running")
            self.assertIsNone(runtime.container_state("work"))
            self.assertIsNone(runtime.container_state("work.bench"))
        self.assertEqual(call.call_args.args[0],
                         ["ps", "--all", "--filter", r"name=^/work\.bench$", "--format", "{{.Names}}\t{{.State}}"])

    def test_docker_lookup_failure_is_not_an_absent_container(self):
        runtime = Runtime("docker")
        for failure in (subprocess.CalledProcessError(1, "docker"), subprocess.TimeoutExpired("docker", 10)):
            with self.subTest(error=type(failure)), patch.object(runtime, "call", side_effect=failure):
                with self.assertRaisesRegex(RuntimeError, "Cannot query Docker"):
                    runtime.lookup_container("workbench")

    def test_invalid_docker_lookup_row_is_not_an_absent_container(self):
        runtime = Runtime("docker")
        with patch.object(runtime, "call", return_value=completed("workbench")):
            with self.assertRaisesRegex(RuntimeError, "Unexpected Docker container metadata"):
                runtime.lookup_container("workbench")

    def test_docker_workbench_attach_inspects_an_exact_name_and_propagates_errors(self):
        runtime = Runtime("docker")
        record = {"Name": "/retained", "State": {"Status": "running"}}
        with patch.object(runtime, "call", return_value=completed(json.dumps([record]))) as call:
            self.assertEqual(runtime.lookup_docker_workbench("retained"), ("running", record))
            call.assert_called_once_with(["container", "inspect", "--", "retained"], capture=True, check=False, timeout=10)
            self.assertEqual(runtime.lookup_docker_workbench("deadbeef"), (None, None))
        for message in ("Error: No such container: retained", "Error response from daemon: No such container: retained"):
            with self.subTest(message=message), patch.object(runtime, "call", return_value=subprocess.CompletedProcess(
                    [], 1, "[]", message)):
                self.assertEqual(runtime.lookup_docker_workbench("retained"), (None, None))
        with patch.object(runtime, "call", return_value=subprocess.CompletedProcess([], 1, "", "permission denied")):
            with self.assertRaisesRegex(RuntimeError, "daemon availability"):
                runtime.lookup_docker_workbench("retained")

    def test_apple_named_lookup_requests_only_the_target_and_propagates_service_errors(self):
        runtime = self.apple()
        name = "workbench"
        argv = ["inspect", "--", name]
        for state in ("running", "stopped"):
            record = {"id": name, "status": {"state": state}}
            with patch.object(runtime, "call", return_value=completed(json.dumps([record]))) as cli:
                self.assertEqual(runtime.lookup_container(name), (state, record))
                cli.assert_called_once_with(argv, capture=True, check=False)
        for error, absent in (("Error: container not found: workbench", True),
                              ("Error: container not found: workbench-copy", False),
                              ("Error: service unavailable", False)):
            with self.subTest(error=error), patch.object(runtime, "call", return_value=subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr=error + "\n")):
                if absent:
                    self.assertIsNone(runtime.container_state(name))
                else:
                    with self.assertRaises(subprocess.CalledProcessError):
                        runtime.container_state(name)
        with patch.object(runtime, "call", return_value=completed(json.dumps([{"id": "workbench-copy"}]))):
            with self.assertRaisesRegex(RuntimeError, "unexpected metadata"):
                runtime.container_state(name)

    def test_repository_normalization(self):
        for reference, expected in [
            ("hinoshiba/workbench:latest", "docker.io/hinoshiba/workbench"),
            ("index.docker.io/hinoshiba/workbench:week", "docker.io/hinoshiba/workbench"),
            ("alpine:3.22", "docker.io/library/alpine"),
            ("docker.io/alpine:3.22", "docker.io/library/alpine"),
            ("localhost/workbench:latest", "localhost/workbench"),
            ("localhost:5000/workbench:latest", "localhost:5000/workbench"),
            ("ghcr.io/org/workbench@sha256:123", "ghcr.io/org/workbench"),
        ]:
            with self.subTest(reference=reference):
                self.assertEqual(image_repository(reference), expected)

    def test_remove_images_keeps_similar_repositories(self):
        runtime = self.apple()
        images = [
            {"configuration": {"name": "docker.io/hinoshiba/workbench:latest"}},
            {"configuration": {"name": "docker.io/hinoshiba/workbench:202647"}},
            {"configuration": {"name": "docker.io/hinoshiba/workbench-copy:latest"}},
            {"configuration": {"name": "ghcr.io/hinoshiba/workbench:latest"}},
        ]
        with patch.object(runtime, "call", side_effect=[completed(json.dumps(images)), completed()]) as call:
            runtime.remove_images("docker.io/hinoshiba/workbench")
        self.assertEqual(call.call_args.args[0], ["image", "delete", "--force", "docker.io/hinoshiba/workbench:202647", "docker.io/hinoshiba/workbench:latest"])

    def test_apple_clean_uses_one_native_repository_for_images_and_cache(self):
        import apple_rootfs
        from launch import Launcher, Options
        hub = 'docker.io/hinoshiba/workbench'
        private = 'private.test:5000/hinoshiba/workbench'
        local = 'localhost-registry/hinoshiba/workbench'
        registry_hub = 'registry-1.docker.io/hinoshiba/workbench'
        ipv6 = '[::1]:5000/hinoshiba/workbench'
        targets = [hub, registry_hub, private, local, ipv6, 'hinoshiba/workbench', private + '-other']
        cases = [('hinoshiba', 'private.test:5000', private), ('hinoshiba', 'docker.io', hub),
                 ('hinoshiba', 'registry-1.docker.io', registry_hub), ('hinoshiba', '', None),
                 ('hinoshiba', 'https://private.test/path', None),
                 ('private.test:5000/hinoshiba', '', private), ('localhost-registry/hinoshiba', '', local),
                 ('[::1]:5000/hinoshiba', '', ipv6)]
        for owner, domain, expected in cases:
            with self.subTest(owner=owner, domain=domain), tempfile.TemporaryDirectory() as directory, patch.dict(
                    os.environ, HOME=directory, DF_REPO=directory, DF_TARGET='workbench', DF_CREATER=owner):
                runtime = self.apple()
                launcher = Launcher(Options(), runtime)
                cache = apple_rootfs.cache_path(Path(directory))
                cache.mkdir(mode=0o700, parents=True)
                refs = ['hinoshiba/workbench:latest', private + ':latest']
                for ref in refs:
                    layer = apple_rootfs.descriptor(ref.encode(), apple_rootfs.LAYER)
                    apple_rootfs.Delivery(None, layer, 8192, 4096, {}).remember(ref, cache)
                stamp_dir = Path(directory) / '.mtx'
                stamp_dir.mkdir()
                stamp_prefix = launcher.build_stamp_prefix(expected or hub)
                other = stamp_dir / (launcher.build_stamp_prefix('other.test/team/workbench') + '.202648')
                legacy = stamp_dir / ('apple.workbench.' + owner.replace('/', '_') + '.202648')
                other.touch()
                legacy.touch()
                stamp = stamp_dir / (stamp_prefix + '.202648')
                neighbor = stamp_dir / (stamp_prefix + '.extra.202648')
                stamp.touch()
                neighbor.touch()
                arguments = []

                def cli(argv, **kwargs):
                    arguments.append(argv)
                    if argv[:2] == ['system', 'property']:
                        return completed(json.dumps({'registry': {'domain': domain}}))
                    if argv[:2] == ['image', 'list']:
                        return completed(json.dumps([{'configuration': {'name': name + ':latest'}} for name in targets]))
                    if argv[:2] == ['image', 'delete']:
                        return completed()
                    self.fail('Unexpected CLI request')
                with patch.object(launcher, 'check_target'), patch.object(launcher, 'ensure_runtime'), \
                        patch.object(runtime, 'call', side_effect=cli), patch.object(apple_rootfs, 'reap') as reap:
                    if expected is None:
                        with self.assertRaisesRegex(ValueError, 'fully qualified creater'):
                            launcher.dispatch('clean')
                        reap.assert_not_called()
                    else:
                        launcher.dispatch('clean')
                deletes = [argv for argv in arguments if argv[:2] == ['image', 'delete']]
                self.assertEqual(deletes, [['image', 'delete', '--force', expected + ':latest']] if expected else [])
                self.assertEqual(sum(argv[:2] == ['system', 'property'] for argv in arguments), int(owner == 'hinoshiba'))
                self.assertEqual(stamp.exists(), expected is None)
                self.assertTrue(neighbor.exists())
                self.assertTrue(other.exists())
                self.assertTrue(legacy.exists())
                for ref, origin in zip(refs, (hub, private)):
                    cache_origin = hub if expected == registry_hub else expected
                    self.assertEqual(apple_rootfs.reference_path(cache, ref).exists(), origin != cache_origin)

    def test_native_single_label_localhost_registry_never_uses_the_docker_hub_reader(self):
        runtime = self.apple()
        with patch.object(runtime, 'call') as call:
            self.assertFalse(runtime.apple_registry_matches_reference('localhost-registry/team/workbench:latest'))
            self.assertTrue(runtime.apple_registry_matches_reference('localhost/team/workbench:latest'))
            call.assert_not_called()

    def test_docker_remove_images_uses_exact_repository(self):
        runtime = Runtime("docker")
        rows = [
            {"Repository": "hinoshiba/workbench", "Tag": "latest"},
            {"Repository": "hinoshiba/workbench-copy", "Tag": "latest"},
        ]
        with patch.object(runtime, "call", side_effect=[completed('\n'.join(map(json.dumps, rows))), completed()]) as call:
            runtime.remove_images("hinoshiba/workbench")
        self.assertEqual(call.call_args.args[0], ["image", "rm", "--force", "hinoshiba/workbench:latest"])

    def test_empty_cleanup_never_runs_delete_without_names(self):
        for runtime in [self.apple(), Runtime("docker")]:
            with self.subTest(engine=runtime.engine), patch.object(runtime, "call", return_value=completed("[]" if runtime.engine == "apple" else "")) as call:
                runtime.remove_images("docker.io/missing/repository")
                self.assertEqual(call.call_count, 1)

    def test_apple_prune_only_deletes_stopped_containers(self):
        runtime = self.apple()
        rows = [{"id": "running", "status": {"state": "running"}}, {"id": "old", "status": {"state": "stopped"}}]
        with patch.object(runtime, "call", side_effect=[completed(json.dumps(rows)), completed()]) as call:
            runtime.prune_containers()
        self.assertEqual(call.call_args.args[0], ["delete", "old"])

    def test_system_prune_uses_supported_native_operations(self):
        runtime = self.apple()
        with patch.object(runtime, "prune_containers") as containers, patch.object(runtime, "call") as call:
            runtime.prune_system()
        containers.assert_called_once_with()
        self.assertEqual([c.args[0] for c in call.call_args_list], [["image", "prune"], ["network", "prune"], ["volume", "prune"]])


class InteractiveTerminalTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        # Apple container's raw-mode setup explicitly reenables OPOST. A real
        # slave turns the resulting ONLCR setting into observable wire bytes.
        cli = """import os, signal, sys, termios
attributes = termios.tcgetattr(0)
attributes[1] |= termios.OPOST
termios.tcsetattr(0, termios.TCSANOW, attributes)
flag = int(bool(attributes[1] & termios.ONLCR))
if sys.argv[-1] == 'wait':
    os.set_blocking(0, False)
os.write(1, f'{flag}A\\nB'.encode())
if sys.argv[-1] == 'wait':
    signal.pause()
if sys.argv[-1] == 'fail':
    sys.exit(23)
"""
        for operation in ('run', 'exec'):
            (self.directory / operation).write_text(cli)

    def terminal(self, onlcr=True):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        settings = termios.tcgetattr(slave)
        settings[1] |= termios.OPOST | termios.ONLCR
        if not onlcr:
            settings[1] &= ~termios.ONLCR
        termios.tcsetattr(slave, termios.TCSANOW, settings)
        return master, slave

    def exercise(self, operation, options, *, engine='apple', output='same', onlcr=True, guest='ok'):
        master, slave = self.terminal(onlcr)
        output_master, output_slave = self.terminal() if output == 'other' else (master, slave)
        initial_input = termios.tcgetattr(slave)
        initial_output = termios.tcgetattr(output_slave)
        initial_blocking = os.get_blocking(slave)
        driver = """import json, subprocess, sys
sys.path.insert(0, sys.argv[1])
from container_runtime import Runtime
runtime = Runtime('docker')
runtime.engine, operation, options, guest = sys.argv[2:]
runtime.binary = sys.executable
try:
    if operation == 'run':
        runtime.run(json.loads(options), 'image', [guest])
    else:
        runtime.exec(json.loads(options), ['workbench', guest])
except subprocess.CalledProcessError as error:
    sys.exit(error.returncode)
"""
        scripts = Path(__file__).resolve().parents[1] / 'scripts'
        command = [sys.executable, '-c', driver, str(scripts), engine, operation, json.dumps(options), guest]
        with subprocess.Popen(command, cwd=self.directory, stdin=slave, stderr=subprocess.PIPE, start_new_session=True,
                              stdout=subprocess.PIPE if output == 'pipe' else output_slave) as wrapper:
            try:
                if guest == 'wait':
                    self.assertTrue(select.select([output_master], [], [], 10)[0], 'CLI never wrote its ready marker')
                    self.assertFalse(os.get_blocking(slave))
                    wrapper.terminate()
                data, errors = wrapper.communicate(timeout=10)
            except BaseException:
                # A stuck CLI may still hold stderr open after its driver exits.
                try:
                    os.killpg(wrapper.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
        if output != 'pipe':
            self.assertTrue(select.select([output_master], [], [], 0)[0], errors)
            data = os.read(output_master, 128)
        self.assertEqual(termios.tcgetattr(slave), initial_input)
        self.assertEqual(termios.tcgetattr(output_slave), initial_output)
        if guest == 'wait':
            self.assertIn(wrapper.returncode, (-signal.SIGTERM, 128 + signal.SIGTERM), errors)
            self.assertEqual(os.get_blocking(slave), initial_blocking)
        else:
            self.assertEqual(wrapper.returncode, 23 if guest == 'fail' else 0, errors)
        return data

    def test_apple_foreground_run_and_exec_pass_bare_line_feeds(self):
        options = ['--interactive', '--tty']
        for operation in ('run', 'exec'):
            for onlcr in (True, False):
                with self.subTest(operation=operation, onlcr=onlcr):
                    self.assertEqual(self.exercise(operation, options, onlcr=onlcr), b'0A\nB')

    def test_apple_restores_terminal_after_cli_failure_or_signal_to_launcher(self):
        for guest in ('fail', 'wait'):
            with self.subTest(guest=guest):
                self.assertEqual(self.exercise('exec', ['--interactive', '--tty'], guest=guest), b'0A\nB')

    def test_terminal_guard_is_limited_to_visible_apple_foreground_sessions(self):
        options = ['--interactive', '--tty']
        for operation, flags, parameters, expected in [
            ('run', options, {'engine': 'docker'}, b'1A\r\nB'),
            ('run', [*options, '--detach'], {}, b'1A\r\nB'),
            ('exec', ['--tty'], {}, b'1A\r\nB'),
            ('exec', ['--interactive'], {'guest': '--tty'}, b'1A\r\nB'),
            ('exec', options, {'output': 'other'}, b'1A\r\nB'),
            ('exec', options, {'output': 'pipe'}, b'1A\nB'),
        ]:
            with self.subTest(operation=operation, flags=flags, parameters=parameters):
                self.assertEqual(self.exercise(operation, flags, **parameters), expected)


class SignedInstallerTests(unittest.TestCase):
    def setUp(self):
        self.signature = (
            '   Status: signed by a developer certificate issued by Apple for distribution\n'
            '   Certificate Chain:\n'
            '    1. Developer ID Installer: Apple Inc. - Containerization (UPBK2H6LZM)\n'
            '    2. Developer ID Certification Authority\n'
        )
        self.package = b'fixture signed installer payload'
        self.metadata = {
            'tag_name': '1.7.1',
            'assets': [{
                'name': 'container-1.7.1-installer-signed.pkg',
                'browser_download_url': 'https://github.com/apple/container/releases/download/1.7.1/container-1.7.1-installer-signed.pkg',
                'digest': 'sha256:' + hashlib.sha256(self.package).hexdigest(),
            }],
        }

    def responses(self):
        return [io.BytesIO(json.dumps(self.metadata).encode()), io.BytesIO(self.package)]

    def test_verified_official_package_is_installed_then_deleted(self):
        with patch('urllib.request.urlopen', side_effect=self.responses()) as download, \
                patch('container_runtime.subprocess.run', return_value=completed(self.signature)) as run, \
                patch('container_runtime.os.geteuid', return_value=501):
            install_apple_package()
        self.assertEqual(download.call_count, 2)
        signature_command = run.call_args_list[0].args[0]
        self.assertEqual(signature_command[:2], ['/usr/sbin/pkgutil', '--check-signature'])
        self.assertEqual(run.call_args_list[0].kwargs['env']['LC_ALL'], 'C')
        package = signature_command[-1]
        self.assertEqual(run.call_args_list[1].args[0], ['/usr/bin/sudo', '/usr/sbin/installer', '-pkg', package, '-target', '/'])
        self.assertFalse(Path(package).exists())

    def test_missing_digest_still_requires_valid_package_signature(self):
        self.metadata['assets'][0].pop('digest')
        with patch('urllib.request.urlopen', side_effect=self.responses()), \
                patch('container_runtime.subprocess.run', return_value=completed(self.signature)) as run, \
                patch('container_runtime.os.geteuid', return_value=0):
            install_apple_package()
        self.assertEqual(run.call_args_list[0].args[0][:2], ['/usr/sbin/pkgutil', '--check-signature'])
        self.assertEqual(run.call_args_list[1].args[0][0], '/usr/sbin/installer')

    def test_bad_checksum_never_executes_installer(self):
        self.metadata['assets'][0]['digest'] = 'sha256:' + '0' * 64
        with patch('urllib.request.urlopen', side_effect=self.responses()), \
                patch('container_runtime.subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, 'SHA-256 mismatch'):
                install_apple_package()
        run.assert_not_called()

    def test_only_the_trusted_apple_installer_leaf_can_authorize_installation(self):
        for signature in (
            '',
            self.signature.replace('UPBK2H6LZM', '0000000000'),
            self.signature.replace('Developer ID Installer', 'Developer ID Application'),
            self.signature.replace('1. Developer', '1. Another publisher\n    2. Developer'),
            self.signature.replace('issued by Apple for distribution', 'trusted by the current user'),
        ):
            with self.subTest(signature=signature), \
                    patch('urllib.request.urlopen', side_effect=self.responses()), \
                    patch('container_runtime.subprocess.run', return_value=completed(signature)) as run:
                with self.assertRaisesRegex(RuntimeError, 'signing identity'):
                    install_apple_package()
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][0], '/usr/sbin/pkgutil')

    def test_bad_signature_never_runs_sudo_or_installer(self):
        with patch('urllib.request.urlopen', side_effect=self.responses()), \
                patch('container_runtime.subprocess.run', side_effect=subprocess.CalledProcessError(1, 'pkgutil')) as run:
            with self.assertRaisesRegex(RuntimeError, 'signature validation failed'):
                install_apple_package()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][0], '/usr/sbin/pkgutil')

    def test_unsigned_asset_is_never_selected(self):
        self.metadata['assets'][0]['name'] = 'container-installer-unsigned.pkg'
        with patch('urllib.request.urlopen', side_effect=self.responses()) as download, \
                patch('container_runtime.subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, 'official signed installer'):
                install_apple_package()
        self.assertEqual(download.call_count, 1)
        run.assert_not_called()

    def test_asset_must_come_from_apple_container_release(self):
        self.metadata['assets'][0]['browser_download_url'] = 'https://example.invalid/installer.pkg'
        with patch('urllib.request.urlopen', side_effect=self.responses()) as download, \
                patch('container_runtime.subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, 'official signed installer'):
                install_apple_package()
        self.assertEqual(download.call_count, 1)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
