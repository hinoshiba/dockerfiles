"""Exercise Make's public interface without starting an engine or touching user data."""

import contextlib
import json
import os
import shlex
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from launch import Launcher, Options, SSH_SOURCE_LABEL, guest_gpg_policy_mount, ssh_agent_listens
from container_runtime import GPG_MOUNT_LABEL, GPG_POLICY_MOUNT, Runtime


class FakeRuntime:
    engine = "apple"

    def __init__(self):
        self.runs = []
        self.pulls = []

    def lookup_container(self, name):
        return None, None

    def image_exists(self, image):
        return True

    def pull(self, image, *, for_run=False):
        self.pulls.append((image, for_run))

    def run(self, options, image, command):
        args = [*options, image, *command]
        self.runs.append(args)
        self.environment = os.environ.copy()
        return subprocess.CompletedProcess(args, 0)


class LauncherCLITests(unittest.TestCase):
    def setUp(self):
        # Keep even the full configured alias path within the Unix socket limit on macOS.
        self.tmp = tempfile.TemporaryDirectory(prefix="dockerfiles-launcher-", dir=Path("/tmp").resolve())
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home with spaces"
        self.home.mkdir()
        self.work = self.home / "git" / "project with spaces"
        self.work.mkdir(parents=True)
        for relative in ("work", ".shared_cache", "Downloads", ".ssh"):
            (self.home / relative).mkdir(exist_ok=True)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.calls_path = self.base / "calls.jsonl"
        self.make = shutil.which("make")
        self.assertIsNotNone(self.make)
        self.repo = REPO
        self.docker_socket = self.base / "docker.sock"
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(self.docker_socket))
        self.addCleanup(sock.close)
        self.env = os.environ.copy()
        for name in list(self.env):
            if name.startswith(("DF_", "DOCKERFILES_")) or name in (
                "SSH_AUTH_SOCK", "MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES",
                "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_SOCKET_DISABLED",
            ):
                self.env.pop(name, None)
        self.env.update(
            HOME=str(self.home),
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            DOCKER_HOST=f"unix://{self.docker_socket}",
            DF_TEST_CALLS=str(self.calls_path),
            DF_TEST_SOCKET=str(self.docker_socket),
            DF_TEST_STATE="",
            DF_TEST_EXIT="0",
        )
        fake = "#!" + sys.executable + "\n" + r'''
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
with open(os.environ["DF_TEST_CALLS"], "a") as stream:
    stream.write(json.dumps(argv) + "\n")
if argv == ["version", "--format", "{{.Server.Platform.Name}}"]:
    print(os.environ.get("DF_TEST_SERVER_PLATFORM", "Docker Engine"))
elif argv[:1] == ["info"]:
    print("{}")
elif argv[:1] == ["ps"]:
    for item in json.loads(os.environ.get("DF_TEST_STATE") or "[]"):
        print(item["Names"] + "\t" + item["State"])
elif argv[:2] == ["container", "inspect"]:
    env = json.loads(os.environ.get("DF_TEST_CONTAINER_ENV", "[]"))
    mounts = json.loads(os.environ.get("DF_TEST_CONTAINER_MOUNTS", "[]"))
    config = {"Env": env, "WorkingDir": os.environ.get("DF_TEST_CONTAINER_CWD", "")}
    states = {c["Names"]: c["State"] for c in json.loads(os.environ.get("DF_TEST_STATE") or "[]")}
    if argv[-1] not in states:
        print("Error: No such container: " + argv[-1], file=sys.stderr)
        sys.exit(1)
    print(json.dumps([{"Id": "0123456789abcdef" * 4, "Name": "/" + argv[-1], "State": {"Status": states[argv[-1]]},
                       "Config": config, "Mounts": mounts}]))
elif argv == ["version", "--format", "{{.Server.Os}}/{{.Server.Arch}} {{.Client.APIVersion}} {{.Server.APIVersion}}"]:
    print("linux/arm64 1.57 1.49")
elif argv[:3] == ["image", "inspect", "--platform"]:
    print(os.environ.get("DF_TEST_PIN_PLATFORM", ""))
    print("")
    print(os.environ.get("DF_TEST_PIN_DIGESTS", "[]"))
elif argv[:2] == ["image", "inspect"]:
    if "--format" not in argv and os.environ.get("DF_TEST_IMAGE_EXISTS", "1") == "0":
        sys.exit(1)
    print(json.dumps(["/usr/local/bin/exec_user.sh"]))
elif argv[:2] == ["context", "inspect"]:
    print(json.dumps([{"Endpoints": {"docker": {"Host": "unix://" + os.environ["DF_TEST_SOCKET"]}}}]))
elif argv[:2] == ["context", "show"]:
    print("default")
elif argv[:1] == ["run"]:
    sys.exit(int(os.environ["DF_TEST_EXIT"]))
'''
        (self.bin / "docker").write_text(fake)
        (self.bin / "docker").chmod(0o755)
        # Agent discovery must never read the real user's SSH configuration.
        (self.bin / "ssh").write_text("#!" + sys.executable + "\nimport os\nprint('identityagent ' + os.environ.get('DF_TEST_IDENTITY_AGENT', 'none'))\n")
        (self.bin / "ssh").chmod(0o755)

    def test_official_latest_ai_defaults_to_auto_with_an_explicit_oci_opt_out(self):
        for target, creator, mode, explicit, expected in (
                ('claude', 'hinoshiba', '', '', 'auto'), ('codex', 'docker.io/hinoshiba', 'latest', '', 'auto'),
                ('claude', 'hinoshiba', 'latest', 'n', 'n'), ('codex', 'other/hinoshiba', '', '', 'n'),
                ('claude', 'hinoshiba', 'cached', '', 'n')):
            with self.subTest(target=target, creator=creator, mode=mode, explicit=explicit), mock.patch.dict(
                    os.environ, dict(self.env, DF_TARGET=target, DF_CREATER=creator, AI_TOOLS=mode,
                                     DF_APPLE_ROOTFS=explicit), clear=True):
                self.assertEqual(Options().apple_rootfs, expected)

    def test_default_workbench_delivery_respects_engine_platform_origin_and_opt_out(self):
        for settings, expected in (
                ({}, 'auto'), ({'DF_CREATER': 'docker.io/hinoshiba', 'AI_TOOLS': 'cached'}, 'auto'),
                ({'DF_APPLE_ROOTFS': 'n'}, 'n'), ({'DF_APPLE_ROOTFS': 'y'}, 'y'),
                ({'DF_ENGINE': 'docker'}, 'n'), ({'CONTAINER_DEFAULT_PLATFORM': 'linux/amd64'}, 'n'),
                ({'DF_LOCALIMG': 'y'}, 'n'), ({'DF_CREATER': 'registry.example/hinoshiba'}, 'n'),
                ({'DF_CREATER': 'another-user'}, 'n'), ({'DF_TARGET': 'ubuntu'}, 'n')):
            env = dict(self.env, DF_TARGET='workbench', DF_ENGINE='apple', CONTAINER_DEFAULT_PLATFORM='')
            with self.subTest(settings=settings), mock.patch.dict(os.environ, {**env, **settings}, clear=True):
                self.assertEqual(Options().apple_rootfs, expected)

    def test_workbench_auto_uses_local_image_or_falls_back_after_unavailable_delivery(self):
        for local, error in ((True, None), (False, None), (False, ValueError('invalid release'))):
            with self.subTest(local=local, error=error), contextlib.ExitStack() as resources:
                env = dict(self.env, DF_TARGET='workbench', DF_ENGINE='apple', CONTAINER_DEFAULT_PLATFORM='linux/arm64')
                resources.enter_context(mock.patch.dict(os.environ, env, clear=True))
                runtime = mock.Mock(engine='apple', new_apple_init=None)
                runtime.image_exists.return_value = local
                launcher = Launcher(Options(), runtime)
                lookup = resources.enter_context(mock.patch('apple_rootfs.Delivery.for_image', return_value=None,
                                                            side_effect=error))
                self.assertIsNone(launcher.prepared_root(resources))
                self.assertEqual(lookup.call_count, 0 if local else 1)
                self.assertEqual(launcher.ai_prefetch_options(mock.Mock()), (False, False))

    def test_native_workbench_can_load_prepared_helpers_with_the_import_path_restricted(self):
        import sysconfig
        stdlib = Path(sysconfig.get_path('stdlib'))
        env = dict(self.env, DF_TARGET='workbench', DF_ENGINE='apple', CONTAINER_DEFAULT_PLATFORM='linux/arm64')
        runtime = mock.Mock(engine='apple', binary='container')
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(sys.modules), \
                mock.patch('native_workbench.Session') as session:
            for module in ('apple_rootfs', 'apple_rootfs_macos_xz', 'apple_rootfs_xz', 'apple_kernel'):
                sys.modules.pop(module, None)
            launcher = Launcher(Options(), runtime)
            session.return_value.open.return_value = contextlib.nullcontext(self.base / 'socket')

            def check_session(**kwargs):
                self.assertEqual(sys.path, [str(stdlib), str(stdlib / 'lib-dynload')])
                from apple_kernel import prefetch_init
                from apple_rootfs import Delivery
                from apple_rootfs_macos_xz import open_xz
                self.assertTrue(all(callable(fn) for fn in (prefetch_init, Delivery, open_xz)))

            with mock.patch.object(launcher, 'start', side_effect=check_session) as start:
                launcher.native_workbench(native_only=True)
            start.assert_called_once()

    def test_package_and_plugin_prefetch_respect_image_capabilities_and_user_state(self):
        env = dict(self.env, DF_TARGET='codex', DF_WORK_DIR=str(self.work), AI_TOOLS='latest')
        with mock.patch.dict(os.environ, env, clear=True):
            launcher = Launcher(Options(), FakeRuntime())
            image = mock.Mock(config={'config': {}})
            self.assertEqual(launcher.ai_prefetch_options(image), (False, False))
            image.config['config']['Labels'] = {'io.hinoshiba.apple-ai-package-prefetch': '1',
                                                'io.hinoshiba.apple-ai-plugin-prefetch': '1'}
            self.assertEqual(launcher.ai_prefetch_options(image), (True, True))
            launcher.o.mount = '/run/dockerfiles-ai-packages'
            self.assertEqual(launcher.ai_prefetch_options(image), (False, True))
            launcher.o.mount = '/run'
            self.assertEqual(launcher.ai_prefetch_options(image), (False, False))
            launcher.o.mount = ''
            with mock.patch.dict(os.environ, ECC_BOOTSTRAP='0'):
                self.assertEqual(launcher.ai_prefetch_options(image), (True, False))
            with mock.patch.dict(os.environ, AI_TOOLS='on-demand-latest'):
                self.assertEqual(launcher.ai_prefetch_options(image), (False, False))
            user_config = self.home / '.shared_ai_cache' / '.claude'
            user_config.mkdir(parents=True)
            (user_config / 'settings.json').write_text('{}')
            self.assertEqual(launcher.ai_prefetch_options(image), (True, False))

    def invoke(self, action="start", target="workbench", ok=True, **options):
        args = [
            self.make, "--no-print-directory", "-C", str(self.repo), action,
            "engine=docker", "auto_install=n", f"target={target}",
        ]
        if target != "workbench":
            args.append(f"work_dir={self.work}")
        args.extend(f"{key}={value}" for key, value in options.items())
        result = subprocess.run(args, env=self.env, text=True, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=30)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def calls(self):
        if not self.calls_path.exists():
            return []
        return [json.loads(line) for line in self.calls_path.read_text().splitlines()]

    def test_named_docker_workbench_uses_lookup_as_readiness_check(self):
        self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench", "State": "running"}])
        for action in ("start", "all", "attach"):
            with self.subTest(action=action):
                self.calls_path.unlink(missing_ok=True)
                self.invoke(action)
                calls = self.calls()
                queries = [args for args in calls if args[0] == "ps" or args[:2] == ["container", "inspect"]]
                self.assertEqual(len(queries), 1)
                self.assertEqual(queries[0][0], "ps" if action == "start" else "container")
                self.assertFalse(any(args[0] == "version" for args in calls))

    def test_docker_pinned_workbench_delegates_only_a_matching_cache_to_run(self):
        digest = "sha256:" + "a" * 64
        tag = "release@" + digest
        image = "hinoshiba/workbench:" + tag
        self.env.update(DOCKER_DEFAULT_PLATFORM="linux/arm64", DF_TEST_PIN_PLATFORM="linux/arm64",
                        DF_TEST_PIN_DIGESTS=json.dumps(["hinoshiba/workbench@" + digest]))
        self.invoke("start", tag=tag)
        call = self.run_call()
        self.assertIn("--pull=missing", call)
        self.assertEqual(call[call.index("--platform") + 1], "linux/arm64")
        self.assertNotIn(["pull", image], self.calls())
        self.invoke("pull", tag=tag)
        self.assertIn(["pull", image], self.calls())
        self.calls_path.unlink()
        self.env["DF_TEST_PIN_PLATFORM"] = "linux/amd64"
        self.invoke("start", tag=tag)
        self.assertIn(["pull", image], self.calls())
        self.assertNotIn("--platform", self.run_call())

    def test_native_ai_pins_the_pulled_manifest_and_cleans_only_owned_aliases(self):
        from apple_rootfs import INDEX, MANIFEST, NativeAI
        index, arm = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
        for pinned, matches, pulled in ((False, True, True), (True, True, True), (False, False, True),
                                        (True, False, True), (False, True, False)):
            with self.subTest(pinned=pinned, matches=matches, pulled=pulled):
                runtime = mock.Mock(engine='apple', new_apple_init=(self.base, 'init'))
                with mock.patch.dict(os.environ, {**self.env, 'DF_TARGET': 'codex'}, clear=True):
                    launcher = Launcher(Options(), runtime)
                if pinned:
                    launcher.o.image += '@' + index
                original = launcher.o.image
                candidate = NativeAI(None, index, {'mediaType': MANIFEST, 'digest': arm})
                candidate.config = {'config': {'Labels': {'io.hinoshiba.apple-ai-direct-seeds': '1'}}}
                launcher.native_ai = candidate
                platform = {'os': 'linux', 'architecture': 'arm64'}
                config = {**platform, **candidate.config}
                image = {'configuration': {'descriptor': {'digest': index, 'mediaType': INDEX}},
                         'variants': [{'platform': platform, 'config': config, 'digest': arm if matches else 'wrong'}]}
                runtime.call.return_value = subprocess.CompletedProcess([], 0, json.dumps([image]), '')
                pending = mock.Mock()
                pending.ready.return_value = (self.work, self.work)
                with contextlib.ExitStack() as cleanup, \
                        mock.patch('apple_ai_packages.prefetch', return_value=contextlib.nullcontext(pending)) as prefetch, \
                        mock.patch.object(launcher, 'ai_prefetch_options', return_value=(True, True)), \
                        mock.patch.object(launcher, 'pull', return_value=pulled) as pull:
                    image_ref, seeds = launcher.native_ai_pull(cleanup)
                    pull.assert_called_once_with(for_run=True)
                    prefetch.assert_called_once_with(True, True, direct=True, cache=self.base, rootfs_bytes=8 * 1024**3)
                    self.assertEqual(seeds, (self.work, self.work, True) if matches and pulled else None)
                    if matches and pulled and not pinned:
                        self.assertTrue(image_ref.startswith('localhost/df-native-ai-') and image_ref.endswith('@' + index))
                    else:
                        self.assertEqual(image_ref, original)
                operations = [call.args[0] for call in runtime.call.call_args_list]
                if not pulled:
                    pending.ready.assert_not_called()
                    self.assertEqual(operations, [])
                elif pinned:
                    pending.ready.assert_called_once_with(wait=False)
                    self.assertEqual(operations, [['image', 'inspect', original]])
                else:
                    alias = operations[0][-1]
                    self.assertEqual(operations, [['image', 'tag', original, alias], ['image', 'inspect', alias],
                                                  ['image', 'delete', alias]])

    def test_native_ai_respects_project_npm_and_user_github_configuration(self):
        labels = {'io.hinoshiba.apple-ai-' + key: '1'
                  for key in ('package-prefetch', 'plugin-prefetch', 'direct-seeds')}
        (self.home / '.gitconfig').write_text('[url "https://fixture.invalid/mirror/"]\n'
                                               '    insteadOf = https://github.com/\n')
        project = self.base / 'project'
        project.mkdir()
        env = {'HOME': str(self.home), 'PATH': os.defpath, 'DF_TARGET': 'codex', 'DF_WORK_DIR': str(project)}
        with mock.patch.dict(os.environ, env, clear=True):
            runtime = mock.Mock(engine='apple', new_apple_init=(self.base, 'init'))
            launcher = Launcher(Options(), runtime)
            (project / '.npmrc').write_text('registry=https://fixture.invalid/npm/\n')
            launcher.native_ai = mock.Mock(config={'config': {'Labels': labels}})
            with contextlib.ExitStack() as resources, mock.patch.object(launcher, 'pull', return_value=True) as pull, \
                    mock.patch('apple_ai_packages.system_proxy') as proxy:
                self.assertEqual(launcher.ai_prefetch_options(launcher.native_ai), (True, True))
                self.assertEqual(launcher.native_ai_pull(resources), (launcher.o.image, None))
            pull.assert_called_once_with(for_run=True)
            proxy.assert_not_called()
            runtime.call.assert_not_called()

    def test_native_ai_invalid_caps_and_cancelled_alias_leave_the_default_source_intact(self):
        from apple_rootfs import INDEX, NativeAI
        source_digest, arm_digest = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
        runtime = mock.Mock(engine='apple', new_apple_init=(self.base, 'init'))
        with mock.patch.dict(os.environ, {**self.env, 'DF_TARGET': 'claude'}, clear=True):
            launcher = Launcher(Options(), runtime)
        original = launcher.o.image
        candidate = NativeAI(None, source_digest, {'digest': arm_digest})
        candidate.config = {'config': {'Labels': {'io.hinoshiba.apple-ai-direct-seeds': '1'}}}
        launcher.native_ai = candidate
        platform = {'os': 'linux', 'architecture': 'arm64'}
        mismatch = {'configuration': {'descriptor': {'mediaType': INDEX, 'digest': source_digest}},
                    'variants': [{'platform': platform, 'digest': arm_digest, 'config': {**platform, 'config': {}}}]}
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                pending = mock.Mock()
                pending.ready.return_value = self.work, None
                ended = []
                @contextlib.contextmanager
                def stage(*args, **kwargs):
                    try:
                        yield pending
                    finally:
                        ended.append(True)
                operations = []
                def call(argv, **kwargs):
                    operations.append(argv)
                    if argv[1] == 'inspect' and interrupted:
                        raise KeyboardInterrupt()
                    return subprocess.CompletedProcess(argv, 0, json.dumps([mismatch]), '')
                runtime.call.side_effect = call
                with contextlib.ExitStack() as resources, mock.patch('apple_ai_packages.prefetch', stage), \
                        mock.patch.object(launcher, 'pull', return_value=True), \
                        mock.patch.object(launcher, 'ai_prefetch_options', return_value=(True, False)):
                    if interrupted:
                        with self.assertRaises(KeyboardInterrupt):
                            launcher.native_ai_pull(resources)
                    else:
                        self.assertEqual(launcher.native_ai_pull(resources), (original, None))
                    self.assertEqual(ended, [True])
                    alias = operations[0][-1]
                    self.assertNotEqual(alias, original)
                    self.assertEqual(operations, [['image', 'tag', original, alias], ['image', 'inspect', alias],
                                                  ['image', 'delete', alias]])

    def test_native_ai_requires_fresh_home_and_successful_empty_new_store(self):
        from apple_rootfs import NativeAI
        for old_home, inventory, available in ((False, '', True), (True, '', False), (False, 'image', False)):
            with self.subTest(old_home=old_home, inventory=inventory), \
                    mock.patch.dict(os.environ, {**self.env, 'DF_TARGET': 'codex', 'DF_APPLE_ROOTFS': 'auto'}, clear=True), \
                    mock.patch('apple_kernel.active_root', return_value=self.base), contextlib.ExitStack() as resources:
                runtime = mock.Mock(engine='apple', new_apple_init=(self.base, 'init'))
                launcher = Launcher(Options(), runtime)
                home = launcher.o.home / '.shared_ai_cache'
                if old_home:
                    home.mkdir()
                    resources.callback(home.rmdir)
                runtime.call.return_value = subprocess.CompletedProcess([], 0, inventory, '')
                runtime.image_exists.return_value = False
                launcher.initial_image_lookup = mock.Mock()
                candidate = NativeAI(None, 'sha256:' + 'a' * 64, {})
                with mock.patch('apple_rootfs.Delivery.for_image', return_value=candidate):
                    self.assertIsNone(launcher.prepared_root(resources))
                self.assertIs(launcher.native_ai, candidate if available else None)

    def test_early_root_stream_requires_a_confirmed_empty_native_image_inventory(self):
        for target, status, preferred in [('codex', 0, True), ('codex', 1, False),
                                           ('workbench', 0, True), ('workbench', 1, False)]:
            with self.subTest(target=target, status=status), mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.dict(os.environ, DF_TARGET=target, DF_APPLE_ROOTFS='auto'), \
                    mock.patch('apple_kernel.active_root', return_value=self.base), contextlib.ExitStack() as resources:
                runtime = mock.Mock(engine='apple', new_apple_init=(self.base, 'vminit'))
                launcher = Launcher(Options(), runtime)
                runtime.call.return_value = subprocess.CompletedProcess([], status, launcher.o.image if preferred else '', '')
                runtime.image_exists.return_value = preferred
                launcher.initial_image_lookup = mock.Mock()
                self.assertIsNone(launcher.prepared_root(resources))
                launcher.initial_image_lookup.result.assert_not_called()
                if status == 0:
                    runtime.image_exists.assert_called_once_with(launcher.o.image)

    def test_workbench_cold_registry_failure_obeys_explicit_or_auto_delivery(self):
        from concurrent.futures import Future
        from urllib.error import HTTPError

        for mode in ('auto', 'y'):
            with self.subTest(mode=mode), mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.dict(os.environ, DF_TARGET='workbench', DF_APPLE_ROOTFS=mode), \
                    mock.patch('apple_kernel.active_root', return_value=self.base), \
                    mock.patch('apple_rootfs.guest_volume') as volume, contextlib.ExitStack() as resources:
                runtime = mock.Mock(engine='apple', new_apple_init=(self.base, 'vminit'))
                runtime.call.return_value = subprocess.CompletedProcess([], 0, '', '')
                launcher = Launcher(Options(), runtime)
                launcher.initial_image_lookup = Future()
                launcher.initial_image_lookup.set_exception(HTTPError('https://registry.test', 503, 'Unavailable', {}, None))
                if mode == 'auto':
                    self.assertIsNone(launcher.prepared_root(resources))
                else:
                    with self.assertRaises(HTTPError):
                        launcher.prepared_root(resources)
                volume.assert_not_called()

    def test_cold_plugins_and_warm_package_reuse_follow_volume_selection(self):
        for cached, bad_shim, retain in [(False, False, 'y'), (True, False, 'y'), (True, False, 'n'), (False, True, 'y')]:
            phases = []
            image = mock.Mock(allocated_size=4096)
            image.layer = {'digest': 'sha256:' + '1' * 64}
            image.network_domain.side_effect = lambda _: phases.append('checked config') or 'example'
            def shim(*args):
                phases.append('shim')
                if bad_shim:
                    raise ValueError('incorrect shim identity')
                return 'shim-image'
            image.shim.side_effect = shim

            @contextlib.contextmanager
            def volume(runtime, cache, delivery, *, on_download, on_cached):
                phases.append('cache hit' if cached else 'opening verified disk')
                (on_cached if cached else on_download)()
                yield 'test-volume'

            @contextlib.contextmanager
            def seed(**kwargs):
                phases.append('warm packages' if kwargs['warm'] else 'start seeds')
                self.assertEqual(kwargs['plugins'], not kwargs['warm'])
                try:
                    yield mock.Mock(ready=lambda: (None, None))
                finally:
                    phases.append('close seeds')

            with self.subTest(cached=cached, bad_shim=bad_shim, retain=retain), mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.dict(os.environ, DF_TARGET='codex', DF_APPLE_ROOTFS='auto'), \
                    mock.patch('apple_kernel.active_root', return_value=self.base), \
                    mock.patch.dict(os.environ, DF_APPLE_AI_CACHE=retain), \
                    mock.patch('apple_rootfs.Delivery.for_image', return_value=image), \
                    mock.patch('apple_rootfs.guest_volume', volume), mock.patch('apple_ai_packages.prefetch', seed), \
                    contextlib.ExitStack() as resources:
                runtime = mock.Mock(engine='apple', new_apple_init=(self.base, 'vminit'))
                runtime.call.return_value = subprocess.CompletedProcess([], 0, '', '')
                launcher = Launcher(Options(), runtime)
                launcher.initial_image_lookup = mock.Mock()
                with mock.patch.object(launcher, 'ai_prefetch_options', return_value=(True, True)):
                    prepared = launcher.prepared_root(resources)
                    if bad_shim:
                        self.assertIsNone(prepared)
                        self.assertEqual(phases[-1], 'close seeds')
                    else:
                        self.assertEqual(prepared.image, 'shim-image')
            if cached:
                expected = ['cache hit', 'checked config', 'shim']
                if retain == 'y':
                    expected.extend(['warm packages', 'close seeds'])
            else:
                expected = ['opening verified disk', 'checked config', 'start seeds', 'shim', 'close seeds']
            self.assertEqual(phases, expected)

    def run_call(self):
        matches = [call for call in self.calls() if call[:1] == ["run"]]
        self.assertEqual(len(matches), 1, self.calls())
        return matches[0]

    @staticmethod
    def envs(argv):
        return dict(argv[i + 1].split("=", 1) for i, value in enumerate(argv[:-1])
                    if value in ("-e", "--env") and "=" in argv[i + 1])

    @staticmethod
    def mounts(argv):
        result = {}
        for i, value in enumerate(argv[:-1]):
            if value in ("-v", "--volume"):
                parts = argv[i + 1].split(":")
                result[parts[1]] = (parts[0], len(parts) > 2 and "ro" in parts[2].split(","))
            elif value == "--mount":
                spec = dict(part.split("=", 1) if "=" in part else (part, "")
                            for part in argv[i + 1].split(","))
                source = spec.get("src", spec.get("source"))
                dest = spec.get("dst", spec.get("target", spec.get("destination")))
                result[dest] = (source, "ro" in spec or "readonly" in spec)
        return result

    def test_workbench_keeps_shared_paths_and_identity_with_spaces(self):
        self.invoke(daemon="n", work_dir=str(self.work))
        call = self.run_call()
        mounts = self.mounts(call)
        for name in ("work", "git", ".shared_cache"):
            path = str(self.home / name)
            self.assertEqual(mounts[path], (path, False))
        downloads = str(self.home / "Downloads")
        self.assertEqual(mounts[downloads], (downloads, True))
        env = self.envs(call)
        self.assertEqual(env["LOCAL_UID"], str(os.getuid()))
        self.assertEqual(env["LOCAL_HOME"], str(self.home))
        self.assertEqual(env["PATH_DOCKERFILES"], str(REPO))
        self.assertIn(str(self.work), call)

    def test_optional_config_mounts_keep_original_access_modes(self):
        for relative in (".gitconfig", ".docker.credential.gpg", ".screen_layout", ".ssh/config", ".ssh/known_hosts"):
            (self.home / relative).write_text("fixture\n")
        self.invoke(daemon="n")
        mounts = self.mounts(self.run_call())
        self.assertEqual(mounts[str(self.home / ".gitconfig.add")], (str(self.home / ".gitconfig"), True))
        self.assertEqual(mounts[str(self.home / ".host.ssh")], (str(self.home / ".ssh"), True))
        self.assertEqual(mounts[str(self.home / ".host.ssh/known_hosts")], (str(self.home / ".ssh/known_hosts"), False))
        for relative in (".docker.credential.gpg", ".screen_layout"):
            path = str(self.home / relative)
            self.assertEqual(mounts[path], (path, True))

    def test_apple_ssh_files_preserve_links_without_forwarding_unselected_sockets(self):
        source = self.home / '.ssh'
        for name in ('config', 'known_hosts'):
            (source / name).touch()
        (source / 'config.d').mkdir()
        (source / 'external').symlink_to('/some/unshared/host-file')
        with socket.socket(socket.AF_UNIX) as agent:
            # Keep the listener path within AF_UNIX limits on both Mac and Linux.
            with tempfile.TemporaryDirectory(dir='/tmp') as short_home:
                ssh = Path(short_home) / '.ssh'
                shutil.copytree(source, ssh, symlinks=True)
                agent.bind(str(ssh / 'unselected.sock'))
                with mock.patch.dict(os.environ, dict(self.env, HOME=short_home), clear=True):
                    args = []
                    Launcher(Options(), FakeRuntime()).ssh_files(args, Path(short_home) / '.host.ssh', True)
                mounts = self.mounts(args)
                guest = Path(short_home) / '.host.ssh'
                self.assertEqual(next(iter(mounts)), str(guest / 'known_hosts'))
                self.assertEqual(mounts, {
                    str(guest / name): (str(ssh / name), name != 'known_hosts')
                    for name in ('config', 'known_hosts', 'config.d')
                })
                self.assertEqual(json.loads(self.envs(args)['DOCKERFILES_APPLE_SSH_LINKS']),
                                 {'external': '/some/unshared/host-file'})

    def test_linked_known_hosts_keeps_ssh_files_read_only(self):
        ssh = self.home / '.ssh'
        guest = self.home / '.host.ssh'
        original = ssh / 'config'
        original.write_text('fixture')
        known_hosts = ssh / 'known_hosts'
        for link_type in ('symbolic', 'hard'):
            if link_type == 'symbolic':
                known_hosts.symlink_to(original.name)
            else:
                os.link(original, known_hosts)
            for engine in ('docker', 'apple'):
                with self.subTest(link=link_type, engine=engine), mock.patch.dict(os.environ, self.env, clear=True):
                    runtime = FakeRuntime()
                    runtime.engine = engine
                    args = []
                    Launcher(Options(), runtime).ssh_files(args, guest, writable_known_hosts=True)
                    mounts = self.mounts(args)
                    if engine == 'docker':
                        self.assertEqual(mounts, {str(guest): (str(ssh), True)})
                    else:
                        expected = {str(guest / 'config'): (str(original), True)}
                        if link_type == 'hard':
                            expected[str(guest / 'known_hosts')] = (str(known_hosts), True)
                        else:
                            self.assertEqual(json.loads(self.envs(args)['DOCKERFILES_APPLE_SSH_LINKS']),
                                             {'known_hosts': 'config'})
                        self.assertEqual(mounts, expected)
            known_hosts.unlink()

    def test_nested_workbench_uses_its_own_screen_layout_fallback(self):
        layout = self.home / ".screen_layout"
        custom = self.home / "custom layout"
        custom.write_text("fixture")
        layout.symlink_to(custom)
        env = dict(self.env, DF_TARGET="workbench", DF_DOCKER_SOCKET="n", PATH_DOCKERFILES=str(REPO))
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("launch.platform.system", return_value="Linux"):
            runtime = FakeRuntime()
            runtime.engine = "docker"
            launcher = Launcher(Options(), runtime)
            args = []
            launcher.workbench_options(args)
            self.assertEqual(self.mounts(args)[str(layout)], (str(layout), True))
            with mock.patch("launch.os.readlink", return_value="/etc/dotfiles/screen_layout"):
                args = []
                launcher.workbench_options(args)
                self.assertNotIn(str(layout), self.mounts(args))

    def test_partial_gpg_configuration_only_mounts_existing_files(self):
        (self.home / ".gnupg").mkdir()
        keyring = self.home / ".gnupg/pubring.kbx"
        keyring.write_text("fixture")
        self.invoke(daemon="n")
        mounts = self.mounts(self.run_call())
        self.assertEqual(mounts[str(keyring)], (str(keyring), True))
        self.assertNotIn(str(self.home / ".gnupg/pubring.kbx~"), mounts)

    def test_workbench_uses_separate_ai_cache(self):
        cache = self.home / ".shared_ai_cache"
        for name in (".codex", ".codex-cstm", ".claude"):
            (cache / name).mkdir(parents=True)
        (cache / ".claude.json").write_text("{}")
        with mock.patch.dict(os.environ, dict(self.env, DF_TARGET="workbench", DF_DOCKER_SOCKET="n"), clear=True):
            args = []
            Launcher(Options(), FakeRuntime()).workbench_options(args)
        mounts = self.mounts(args)
        self.assertEqual(mounts[str(cache)], (str(cache), False))
        for name in (".codex", ".codex-cstm", ".claude", ".claude.json"):
            self.assertNotIn(str(self.home / name), mounts)
        self.invoke(daemon="n")
        docker_mounts = self.mounts(self.run_call())
        for name in (".codex", ".codex-cstm", ".claude", ".claude.json"):
            self.assertEqual(docker_mounts[str(self.home / name)], (str(cache / name), False))
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse((self.home / ".claude").exists())

    def test_new_private_cache_and_state_survive_repeated_launches(self):
        (self.home / ".shared_cache").rmdir()
        with mock.patch.dict(os.environ, dict(self.env, DF_TARGET="codex"), clear=True):
            launcher = Launcher(Options(), FakeRuntime())
            previous_umask = os.umask(0)
            try:
                launcher.install()
            finally:
                os.umask(previous_umask)
            for name in (".shared_cache", ".shared_ai_cache", ".shared_ai_cache/.codex",
                         ".shared_ai_cache/.claude"):
                self.assertEqual(stat.S_IMODE((self.home / name).stat().st_mode), 0o700)
            state = self.home / ".shared_ai_cache/.claude.json"
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
            state.write_text("fixture")
            os.utime(state, (100, 100))
            launcher.install()
            self.assertEqual(state.stat().st_mtime, 100)
            self.assertEqual(state.read_text(), "fixture")

    def test_custom_mount_port_name_tag_and_command_arguments(self):
        extra = self.home / "extra files"
        extra.mkdir()
        self.invoke(daemon="n", mount=str(extra), port="8765", cname="my-workbench", tag="test-tag", creater="example", cmd="printf '%s' 'hello world'")
        call = self.run_call()
        self.assertIn("127.0.0.1:8765:8765", call)
        self.assertIn("my-workbench", call)
        self.assertEqual(self.mounts(call)[str(extra)], (str(extra), False))
        image = call.index("example/workbench:test-tag")
        self.assertEqual(call[image + 1:], ["/bin/bash", "-c", "printf '%s' 'hello world'"])
        self.assertNotIn("-d", call)

    def test_docker_socket_is_preserved_for_nested_docker(self):
        self.invoke(daemon="n")
        mounts = self.mounts(self.run_call())
        # Docker Desktop resolves bind sources inside its own Linux VM.
        self.assertEqual(mounts["/var/run/docker.sock"], ("/var/run/docker.sock", False))

    def test_explicit_docker_socket_is_preserved(self):
        self.invoke(daemon="n", docker_socket=str(self.docker_socket))
        mounts = self.mounts(self.run_call())
        self.assertEqual(mounts["/var/run/docker.sock"], (str(self.docker_socket), False))

    def test_nested_make_docker_socket_opt_out_allows_an_explicit_child_socket(self):
        self.env["DOCKER_SOCKET_DISABLED"] = "1"
        agent = self.agent_socket("ssh-agent.sock")
        self.env["SSH_AUTH_SOCK"] = str(agent)
        for target in ("workbench", "claude", "codex"):
            for selected in ("", str(self.docker_socket)):
                with self.subTest(target=target, selected=selected):
                    self.calls_path.unlink(missing_ok=True)
                    options = {"docker_socket": selected} if selected else {}
                    self.invoke(target=target, daemon="n", **options)
                    call = self.run_call()
                    mounts, environment = self.mounts(call), self.envs(call)
                    self.assertIn(environment["SSH_AUTH_SOCK"], mounts)
                    if selected:
                        self.assertEqual(mounts["/var/run/docker.sock"], (selected, False))
                        self.assertNotIn("DOCKER_SOCKET_DISABLED", environment)
                    else:
                        self.assertNotIn("/var/run/docker.sock", mounts)
                        self.assertEqual(environment["DOCKER_SOCKET_DISABLED"], "1")

    def test_nested_make_rejects_reusing_a_workbench_with_socket_forwarding(self):
        self.env["DOCKER_SOCKET_DISABLED"] = "1"
        self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench", "State": "running"}])
        self.env["DF_TEST_CONTAINER_ENV"] = json.dumps(["DOCKER_SOCKET_DISABLED=1"])
        self.env["DF_TEST_CONTAINER_MOUNTS"] = json.dumps([{"Destination": "/var/run/docker.sock"}])
        denied = self.invoke("attach", ok=False)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("docker_socket=n", denied.stderr)
        self.assertFalse(any(call[0] == "exec" for call in self.calls()))
        self.env.pop("DF_TEST_CONTAINER_MOUNTS")
        self.invoke("attach")
        self.assertTrue(any(call[0] == "exec" for call in self.calls()))

    def apple_launch(self, **environment):
        runtime = FakeRuntime()
        env = dict(self.env, DF_ENGINE="apple", DF_AUTO_INSTALL="n", DF_TARGET="workbench",
                   DF_REPO=str(REPO), DF_WORK_DIR=str(self.work), DF_DAEMON="n")
        env.update(environment)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("launch.platform.system", return_value="Darwin"):
            Launcher(Options(), runtime).start()
        self.assertEqual(len(runtime.runs), 1)
        self.apple_runtime = runtime
        return runtime.runs[0]

    def test_apple_refresh_scope_depends_on_the_launch_action(self):
        env = dict(self.env, DF_ENGINE="apple", DF_REPO=str(REPO), DF_WORK_DIR=str(self.work),
                   DF_TARGET="workbench", DF_DOCKER_SOCKET="n", DF_SSH_AGENT="n", DF_SSH_FILES="n")
        with mock.patch.dict(os.environ, env, clear=True):
            runtime = FakeRuntime()
            launcher = Launcher(Options(), runtime)
            with mock.patch.object(launcher, "ensure_runtime"), mock.patch.object(launcher, "check_reuse"):
                launcher.dispatch("start")
                launcher.dispatch("test")
                with mock.patch.object(runtime, "lookup_container", return_value=("running", None)):
                    launcher.dispatch("start")
                self.assertEqual(runtime.pulls, [(launcher.o.image, True)])
                launcher.dispatch("pull")
                self.assertEqual(runtime.pulls[-1], (launcher.o.image, False))

    def test_new_pinned_workbench_runs_a_failing_foreground_command_once(self):
        digest = "sha256:" + "a" * 64
        native = {"os": "linux", "architecture": "arm64"}
        stored = {"configuration": {"name": "docker.io/hinoshiba/workbench@" + digest, "descriptor": {
            "digest": digest, "mediaType": "application/vnd.oci.image.index.v1+json"}},
            "variants": [{"platform": native, "config": native, "digest": "sha256:" + "b" * 64}]}
        env = dict(self.env, DF_ENGINE="apple", DF_TARGET="workbench", DF_TAG="202648@" + digest,
                   DF_CMD="exit 23", DF_SSH_AGENT="n", DF_SSH_FILES="n",
                   DF_DOCKER_SOCKET="n", CONTAINER_DEFAULT_PLATFORM="linux/arm64")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("container_runtime.apple_supported", return_value=True):
            runtime = Runtime("apple")
            launcher = Launcher(Options(), runtime)
            image_inspect = subprocess.CompletedProcess([], 0, stdout=json.dumps([stored]))
            with mock.patch.object(launcher, "ensure_runtime"), mock.patch.object(launcher, "check_reuse", return_value=launcher.o.name), \
                    mock.patch.object(runtime, "lookup_container", side_effect=[(None, None), ("running", {})]), \
                    mock.patch.object(runtime, "call", return_value=image_inspect) as cli, \
                    mock.patch.object(runtime, "run") as start, mock.patch.object(
                        runtime, "exec", side_effect=subprocess.CalledProcessError(23, "exec")) as attach:
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    launcher.dispatch("all")
                self.assertEqual(failure.exception.returncode, 23)
                self.assertTrue(all(call.args[0] == ["image", "inspect", launcher.o.image] for call in cli.call_args_list))
                start.assert_called_once()
                attach.assert_called_once()
                self.assertEqual(attach.call_args.args[1], [launcher.o.name, "/usr/local/bin/exec_user.sh",
                                                           "/bin/bash", "-c", "exit 23"])

    def test_reuse_validates_the_inspected_guest_and_rechecks_after_a_restart(self):
        env = dict(self.env, DF_ENGINE="apple", DF_REPO=str(REPO), DF_WORK_DIR=str(self.work),
                   DF_TARGET="workbench", DF_CNAME="fixture", DF_DOCKER_SOCKET="n", DF_SSH_AGENT="n", DF_SSH_FILES="n")
        disabled = ["DOCKER_SOCKET_DISABLED=1", "DOCKERFILES_SSH_AGENT_DISABLED=1", "DOCKERFILES_SSH_FILES_DISABLED=1"]
        def snapshot(state, mounts=()):
            config = {"initProcess": {"environment": disabled}, "mounts": mounts, "ssh": False}
            return subprocess.CompletedProcess([], 0, stdout=json.dumps([{"id": "fixture", "status": {"state": state},
                                                                         "configuration": config}]), stderr="")
        ok = subprocess.CompletedProcess([], 0)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("container_runtime.apple_supported", return_value=True):
            runtime = Runtime("apple")
            launcher = Launcher(Options(), runtime)
            with mock.patch.object(launcher, "ensure_runtime"), mock.patch.object(
                    runtime, "call", side_effect=[snapshot("running"), ok]) as cli:
                launcher.dispatch("all")
                self.assertEqual([args.args[0][0] for args in cli.call_args_list], ["inspect", "exec"])
            with mock.patch.object(launcher, "ensure_runtime"), mock.patch.object(runtime, "call", side_effect=[
                    snapshot("stopped"), ok, snapshot("running", [{"destination": "/var/run/docker.sock"}])]) as cli:
                with self.assertRaisesRegex(RuntimeError, "docker_socket=n"):
                    launcher.dispatch("all")
                self.assertEqual([args.args[0][0] for args in cli.call_args_list], ["inspect", "start", "inspect"])

    def test_failed_scoped_refresh_requires_a_usable_cached_entrypoint(self):
        runtime = FakeRuntime()
        with mock.patch.dict(os.environ, dict(self.env, DF_TARGET="workbench"), clear=True):
            launcher = Launcher(Options(), runtime)
            with mock.patch.object(runtime, "pull", side_effect=subprocess.CalledProcessError(1, "container")) as pull, \
                    mock.patch.object(runtime, "inspect_image_entrypoint", create=True) as inspect:
                launcher.pull(for_run=True)
                pull.assert_called_once_with(launcher.o.image, for_run=True)
                inspect.assert_called_once_with(launcher.o.image)
                inspect.side_effect = RuntimeError("No loaded image variant")
                with self.assertRaisesRegex(RuntimeError, "No loaded image variant"):
                    launcher.pull(for_run=True)
                self.assertEqual(pull.call_count, 2)

    def agent_socket(self, name):
        path = self.base / name
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(path))
        sock.listen(64)
        self.addCleanup(sock.close)
        return path

    def configured_agent(self):
        source = self.agent_socket("onepass.sock")
        alias = self.home / ".1password/agent.sock"
        alias.parent.mkdir()
        alias.symlink_to(source)
        (self.home / ".ssh/config").write_text("Host *\n  IdentityAgent ~/.1password/agent.sock\n")
        return alias

    def test_apple_uses_volume_for_files_and_docker_socket(self):
        (self.home / ".gitconfig").write_text("fixture")
        call = self.apple_launch()
        self.assertNotIn("--mount", call)
        self.assertNotIn("--publish-socket", call)
        mounts = self.mounts(call)
        self.assertEqual(mounts[str(self.home / ".gitconfig.add")], (str(self.home / ".gitconfig"), True))
        self.assertEqual(mounts["/var/run/docker.sock"], (str(self.docker_socket.resolve()), False))

    def test_repeated_workspace_mount_preserves_original_access_on_both_engines(self):
        for engine in ("apple", "docker"):
            for target, path, readonly in (("workbench", self.home / "Downloads", True),
                                            ("workbench", self.home / "git", False),
                                            ("codex", self.work, False)):
                with self.subTest(engine=engine, target=target, path=path):
                    env = dict(self.env, DF_TARGET=target, DF_ENGINE=engine, DF_WORK_DIR=str(self.work),
                               DF_MOUNT=os.path.relpath(path), DF_DOCKER_SOCKET="n", DF_SSH_AGENT="n")
                    with mock.patch.dict(os.environ, env, clear=True):
                        runtime = FakeRuntime()
                        runtime.engine = engine
                        Launcher(Options(), runtime).start(testing=True)
                    run, = runtime.runs
                    mounts = self.mounts(run)
                    self.assertEqual(mounts[str(path)], (str(path), readonly))
                    self.assertEqual(run.count("--volume" if engine == "apple" else "--mount"), len(mounts))

    def test_extra_mount_cannot_replace_forwarded_docker_socket(self):
        with self.assertRaisesRegex(RuntimeError, "Extra mount conflicts"):
            self.apple_launch(DF_MOUNT="/var/run/docker.sock")

    def test_apple_uses_native_ssh_forwarding_without_overriding_guest_socket(self):
        agent_path = self.base / "agent.sock"
        agent = socket.socket(socket.AF_UNIX)
        agent.bind(str(agent_path))
        agent.listen()
        self.addCleanup(agent.close)
        call = self.apple_launch(SSH_AUTH_SOCK=str(agent_path))
        self.assertIn("--ssh", call)
        self.assertNotIn("SSH_AUTH_SOCK", self.envs(call))
        self.assertNotIn("/run/host-services/ssh-auth.sock", self.mounts(call))

    def test_retained_apple_guest_reselects_identityagent_and_rejects_a_different_agent(self):
        configured = self.configured_agent()
        other = self.agent_socket("ambient.sock")
        args = self.apple_launch(DF_AUTORM="n", DF_SSH_FILES="n", DF_TEST_IDENTITY_AGENT=str(configured))
        label = next(arg for arg in args if arg.startswith(SSH_SOURCE_LABEL + "="))
        self.assertNotIn(str(configured), args)
        config = {"ssh": True, "mounts": [], "labels": dict([label.split("=", 1)]),
                  "initProcess": {"environment": []}}
        runtime = mock.Mock(engine="apple")
        runtime.lookup_container.return_value = ("stopped", {"configuration": config})
        runtime.start.side_effect = lambda name: self.assertEqual(os.environ["SSH_AUTH_SOCK"], str(configured))
        env = dict(self.env, DF_TARGET="workbench", DF_TEST_IDENTITY_AGENT=str(configured), SSH_AUTH_SOCK=str(other))
        with mock.patch.dict(os.environ, env, clear=True):
            launcher = Launcher(Options(), runtime)
            launcher.start()
            os.environ["DF_TEST_IDENTITY_AGENT"] = "none"
            os.environ["SSH_AUTH_SOCK"] = str(other)
            with self.assertRaisesRegex(RuntimeError, "selected for this retained container"):
                launcher.start()
            del config["labels"]
            config["initProcess"]["environment"].append("SSH_AGENT_ALIAS=/run/old-alias")
            config["mounts"].append({"destination": "/run/old-alias", "source": str(configured)})
            with self.assertRaisesRegex(RuntimeError, "selected for this retained container"):
                launcher.start()
            launcher.o.ssh_agent = str(configured)
            launcher.start()
        self.assertEqual(runtime.start.call_count, 2)

    def test_running_apple_guest_checks_explicit_agent_even_with_automatic_removal(self):
        selected = self.agent_socket('selected.sock')
        other = self.agent_socket('other.sock')
        for selection in ('SSH_AUTH_SOCK', 'DF_SSH_AGENT'):
            with self.subTest(selection=selection):
                run = self.apple_launch(DF_SSH_FILES='n', **{selection: str(selected)})
                self.assertIn('--rm', run)
                self.assertNotIn(str(selected), ' '.join(run))
                label, = [arg for arg in run if arg.startswith(SSH_SOURCE_LABEL + '=')]
                config = {'ssh': True, 'mounts': [], 'labels': dict([label.split('=', 1)]),
                          'initProcess': {'environment': []}}
                runtime = mock.Mock(engine='apple')
                runtime.lookup_container.return_value = ('running', {'configuration': config})
                env = dict(self.env, DF_TARGET='workbench', DF_SSH_AGENT=str(selected))
                with mock.patch.dict(os.environ, env, clear=True):
                    launcher = Launcher(Options(), runtime)
                    launcher.attach()
                    with mock.patch('launch.ssh_agent_listens', return_value=False):
                        with self.assertRaisesRegex(RuntimeError, 'not accepting connections'):
                            launcher.attach()
                    launcher.o.ssh_agent = str(other)
                    with self.assertRaisesRegex(RuntimeError, 'selected for this retained container'):
                        launcher.attach()
                runtime.exec.assert_called_once()

    def test_retained_ambient_apple_agent_rotates_without_attesting_to_a_stale_path(self):
        first = str(self.agent_socket('first-login.sock'))
        second = str(self.agent_socket('second-login.sock'))
        run = self.apple_launch(DF_AUTORM='n', SSH_AUTH_SOCK=first)
        self.assertNotIn('--rm', run)
        self.assertFalse(any(arg.startswith(SSH_SOURCE_LABEL + '=') for arg in run))
        record = {'configuration': {'ssh': True, 'mounts': [], 'initProcess': {'environment': []}}}
        runtime = mock.Mock(engine='apple')
        env = dict(self.env, DF_TARGET='workbench', SSH_AUTH_SOCK=second)
        with mock.patch.dict(os.environ, env, clear=True):
            launcher = Launcher(Options(), runtime)
            runtime.lookup_container.return_value = ('stopped', record)
            runtime.start.side_effect = lambda name: self.assertEqual(os.environ['SSH_AUTH_SOCK'], second)
            launcher.start()
            runtime.start.assert_called_once_with('workbench')
            runtime.lookup_container.return_value = ('running', record)
            launcher.attach()
            for path in (first, second):
                launcher.o.ssh_agent = path
                with self.assertRaisesRegex(RuntimeError, 'no recorded SSH agent source'):
                    launcher.attach()
            runtime.exec.assert_called_once()

    def test_legacy_unrecorded_agent_allows_implicit_reuse_but_cannot_confirm_explicit_agent(self):
        selected = self.agent_socket('legacy.sock')
        config = {'ssh': True, 'mounts': [], 'initProcess': {'environment': []}}
        runtime = mock.Mock(engine='apple')
        record = {'configuration': config}
        env = dict(self.env, DF_TARGET='workbench', SSH_AUTH_SOCK=str(selected))
        with mock.patch.dict(os.environ, env, clear=True):
            launcher = Launcher(Options(), runtime)
            runtime.lookup_container.return_value = ('stopped', record)
            launcher.start()
            runtime.start.assert_called_once_with('workbench')
            runtime.lookup_container.return_value = ('running', record)
            launcher.attach()
            launcher.o.ssh_agent = str(selected)
            with self.assertRaisesRegex(RuntimeError, 'no recorded SSH agent source'):
                launcher.attach()
            config['initProcess']['environment'].append('SSH_AGENT_ALIAS=/run/missing')
            with self.assertRaisesRegex(RuntimeError, 'selected for this retained container'):
                launcher.attach()
            runtime.exec.assert_called_once()

    def test_retained_apple_guest_rejects_changed_child_agent_on_reattach(self):
        config = {"ssh": True, "initProcess": {"environment": [
            "DOCKERFILES_DOCKER_SSH_SOCK=/run/host-services/ssh-auth.sock"]}}
        env = dict(self.env, DF_TARGET="workbench", DF_DOCKER_SSH_AGENT="/run/host-services/ssh-auth.sock")
        with mock.patch.dict(os.environ, env, clear=True):
            launcher = Launcher(Options(), FakeRuntime())
            with self.assertRaisesRegex(RuntimeError, "docker_ssh_agent"):
                launcher.check_reuse({"configuration": config})
            config["initProcess"]["environment"].append("DOCKERFILES_DOCKER_SSH_EXPLICIT=1")
            launcher.check_reuse({"configuration": config})

    def test_named_ai_attach_validates_the_selected_daemon_and_agent_before_exec(self):
        daemon = str(self.docker_socket)
        agent = '/run/daemon-agent.sock'
        env = ['SSH_AUTH_SOCK=/guest-agent', 'DOCKERFILES_DOCKER_SSH_SOCK=' + agent]
        for engine in ('apple', 'docker'):
            for target in ('claude', 'codex'):
                options = dict(self.env, DF_ENGINE=engine, DF_TARGET=target, DF_CNAME='named-ai',
                               DF_MOUNT=str(self.work), DF_DOCKER_SOCKET=daemon, DF_DOCKER_SSH_AGENT=agent)
                with self.subTest(engine=engine, target=target), mock.patch.dict(os.environ, options, clear=True):
                    runtime = mock.Mock(engine=engine)
                    launcher = Launcher(Options(), runtime)
                    mounts = [(daemon, '/var/run/docker.sock'), (agent, '/guest-agent'), (str(self.work), str(self.work))]
                    if engine == 'docker':
                        record = dict(Id='inspected-ai', Config=dict(Env=env), Mounts=[
                            dict(Type='bind', Source=source, Destination=dest) for source, dest in mounts])
                        runtime.inspect_container.return_value = record
                        runtime.lookup_container.return_value = ('running', None)
                        expected = 'inspected-ai'
                    else:
                        config = dict(mounts=[dict(type={'virtiofs': {}}, source=source, destination=dest)
                                              for source, dest in mounts],
                                      initProcess=dict(environment=[*env, 'DOCKERFILES_DOCKER_SSH_EXPLICIT=1']))
                        runtime.lookup_container.return_value = ('running', dict(configuration=config))
                        expected = 'named-ai'
                    launcher.attach()
                    self.assertEqual(runtime.exec.call_args.args[1][0], expected)
                    runtime.exec.reset_mock()
                    for option, error in (('docker_socket', 'docker_socket'), ('docker_ssh_agent', 'docker_ssh_agent'),
                                          ('mount', 'requested mount')):
                        with self.subTest(option=option), mock.patch.object(launcher.o, option, '/different-endpoint'):
                            with self.assertRaisesRegex(RuntimeError, error):
                                launcher.attach()
                    runtime.exec.assert_not_called()
                    runtime.start.assert_not_called()

    def test_retained_apple_guest_honors_an_explicit_project_or_docker_socket(self):
        shared = self.home / "git"
        mount = {"source": str(shared), "destination": str(shared), "type": {"virtiofs": {}}}
        socket_mount = dict(mount, source=str(self.docker_socket), destination="/var/run/docker.sock")
        record = {"configuration": {"mounts": [mount, socket_mount]}}
        env = dict(self.env, DF_TARGET="workbench", DF_MOUNT=str(self.work), DF_DOCKER_SOCKET=str(self.docker_socket))
        with mock.patch.dict(os.environ, env, clear=True):
            launcher = Launcher(Options(), FakeRuntime())
            launcher.check_reuse(record)
            socket_mount["source"] = str(self.base / "another.sock")
            with self.assertRaisesRegex(RuntimeError, "does not match docker_socket"):
                launcher.check_reuse(record)
            record["configuration"]["mounts"].append(dict(mount, source="/other", destination=str(self.work)))
            with self.assertRaisesRegex(RuntimeError, "requested mount"):
                launcher.check_reuse(record)

    def test_nested_docker_can_only_be_omitted_explicitly(self):
        call = self.apple_launch(DF_DOCKER_SOCKET="n")
        self.assertNotIn("/var/run/docker.sock", self.mounts(call))
        self.assertEqual(self.envs(call)["DOCKER_SOCKET_DISABLED"], "1")

    def test_apple_keeps_localhost_publish_binding(self):
        call = self.apple_launch(DF_PORT="8765")
        self.assertIn("127.0.0.1:8765:8765", call)

    def test_identity_agent_configuration_takes_precedence_over_launchd(self):
        configured = self.configured_agent()
        launchd = self.agent_socket("launchd.sock")
        call = self.apple_launch(DF_TEST_IDENTITY_AGENT=str(configured), SSH_AUTH_SOCK=str(launchd))
        self.assertEqual(self.apple_runtime.environment["SSH_AUTH_SOCK"], str(configured))
        self.assertEqual(self.mounts(call)[str(configured)], (str(configured), False))
        self.assertEqual(self.envs(call)["SSH_AGENT_ALIAS"], str(configured))

    def test_explicit_agent_override_preserves_identity_agent_alias(self):
        configured = self.configured_agent()
        override = self.agent_socket("override.sock")
        call = self.apple_launch(DF_TEST_IDENTITY_AGENT=str(configured), DF_SSH_AGENT=str(override))
        self.assertEqual(self.apple_runtime.environment["SSH_AUTH_SOCK"], str(override))
        self.assertEqual(self.mounts(call)[str(configured)], (str(override), False))

    def test_agent_readiness_probe_sends_no_protocol_bytes(self):
        path = self.base / 'probe.sock'
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(path))
            server.listen()
            server.settimeout(1)
            self.assertTrue(ssh_agent_listens(str(path)))
            connection, _ = server.accept()
            with connection:
                self.assertEqual(connection.recv(1), b'')

    def test_unavailable_configured_agent_does_not_alias_or_pin_the_login_agent(self):
        configured = self.configured_agent()
        configured.unlink()
        ambient = str(self.agent_socket('login.sock'))
        for entry in ('absent', 'regular', 'stale'):
            with self.subTest(entry=entry):
                if entry == 'regular':
                    configured.touch()
                elif entry == 'stale':
                    configured.unlink()
                    stale = self.base / 'disconnected.sock'
                    with socket.socket(socket.AF_UNIX) as client:
                        client.bind(str(stale))
                    configured.symlink_to(stale)
                    with self.assertRaisesRegex(RuntimeError, 'not accepting connections'):
                        self.apple_launch(DF_SSH_AGENT=str(configured), SSH_AUTH_SOCK=ambient)
                run = self.apple_launch(DF_AUTORM='n', DF_TEST_IDENTITY_AGENT=str(configured), SSH_AUTH_SOCK=ambient)
                self.assertEqual(self.apple_runtime.environment['SSH_AUTH_SOCK'], ambient)
                self.assertIn('--ssh', run)
                self.assertNotIn(str(configured), self.mounts(run))
                self.assertNotIn('SSH_AGENT_ALIAS', self.envs(run))
                self.assertFalse(any(arg.startswith(SSH_SOURCE_LABEL + '=') for arg in run))

    def test_workbench_gpg_files_can_be_omitted_independently_on_both_engines(self):
        keyring = self.home / '.gnupg'
        keyring.mkdir()
        files = [self.home / '.docker.credential.gpg']
        for name in ('private-keys-v1.d', 'openpgp-revocs.d'):
            (keyring / name).mkdir()
            files.append(keyring / name)
        for name in ('pubring.kbx', 'pubring.kbx~', 'trustdb.gpg'):
            files.append(keyring / name)
        for path in files:
            if not path.exists():
                path.touch()
        agent = self.agent_socket('workbench-agent.sock')
        self.env['SSH_AUTH_SOCK'] = str(agent)
        for engine in ('docker', 'apple'):
            for option, inherited, disabled in (('', '', False), ('n', '', True), ('', '1', True), ('y', '1', True)):
                with self.subTest(engine=engine, option=option, inherited=inherited):
                    self.env['DOCKERFILES_GPG_FILES_DISABLED'] = inherited
                    if engine == 'docker':
                        self.calls_path.unlink(missing_ok=True)
                        self.invoke(daemon='n', gpg_files=option, mount=str(self.work))
                        call = self.run_call()
                        self.assertIn('SSH_AUTH_SOCK', self.envs(call))
                    else:
                        call = self.apple_launch(DF_GPG_FILES=option, DF_MOUNT=str(self.work))
                        self.assertIn('--ssh', call)
                    mounts = self.mounts(call)
                    policy = [arg for arg in call if arg.startswith('type=tmpfs,dst=/run/.dockerfiles-no-gpg-files-')]
                    self.assertEqual(len(policy), int(disabled))
                    if policy:
                        self.assertTrue(GPG_POLICY_MOUNT.fullmatch(policy[0].split(',')[1].removeprefix('dst=')))
                        self.assertTrue(policy[0].endswith(',readonly'))
                    for path in files:
                        if disabled:
                            self.assertNotIn(str(path), mounts)
                        else:
                            self.assertEqual(mounts[str(path)], (str(path), True))
                    self.assertIn('/var/run/docker.sock', mounts)
                    self.assertIn(str(self.work), mounts)
                    self.assertEqual(self.envs(call).get('DOCKERFILES_GPG_FILES_DISABLED'), '1' if disabled else None)

    def test_guest_policy_only_recognizes_its_mounted_directory(self):
        policy = Path('/run/.dockerfiles-no-gpg-files-' + '1' * 32)
        other = Path('/run/.dockerfiles-no-gpg-files-existing-project')
        with mock.patch('launch.sys.platform', 'linux'), mock.patch.object(Path, 'glob', return_value=[policy, other]):
            for mounted, disabled in ((set(), False), ({other}, False), ({policy}, True)):
                with mock.patch.object(Path, 'is_mount', lambda path: path in mounted):
                    self.assertEqual(guest_gpg_policy_mount(), disabled)
        with mock.patch('launch.sys.platform', 'darwin'), mock.patch.object(Path, 'glob') as scan:
            self.assertFalse(guest_gpg_policy_mount())
            scan.assert_not_called()

    def test_named_ai_attach_passes_gpg_policy_to_children_on_both_engines(self):
        marker = 'DOCKERFILES_GPG_FILES_DISABLED'
        for target in ('claude', 'codex'):
            for option, inherited, disabled in (('', '', False), ('n', '', True), ('', '1', True)):
                for engine in ('docker', 'apple'):
                    with self.subTest(target=target, engine=engine, option=option, inherited=inherited):
                        env = dict(self.env, DF_ENGINE=engine, DF_TARGET=target, DF_CNAME='named-ai',
                                   DF_REPO=str(REPO), DF_GPG_FILES=option)
                        env[marker] = inherited
                        with mock.patch.dict(os.environ, env, clear=True), \
                                mock.patch('container_runtime.apple_supported', return_value=True):
                            runtime = Runtime(engine)
                            launcher = Launcher(Options(), runtime)
                            guest_env = ['LOCAL_WHOAMI=fixture']
                            if engine == 'apple':
                                config = dict(ssh=False, mounts=[], initProcess=dict(environment=guest_env))
                                record = dict(id='named-ai', configuration=config)
                            else:
                                record = dict(Id='docker-id', Config=dict(Env=guest_env), Mounts=[])
                            passed = subprocess.CompletedProcess([], 0, '1\n', '')
                            with mock.patch.object(runtime, 'lookup_container', return_value=('running', record)), \
                                    mock.patch.object(runtime, 'call', return_value=passed) as probe, \
                                    mock.patch.object(runtime, 'exec') as execute:
                                launcher.attach()
                        options, command = execute.call_args.args
                        self.assertEqual(self.envs(options).get(marker), '1' if disabled else None)
                        expected_id = 'docker-id' if engine == 'docker' and disabled else 'named-ai'
                        self.assertEqual(command[0], expected_id)
                        self.assertEqual(command[-2:], ['ai-attach', '/bin/bash'])
                        self.assertEqual(probe.call_count, int(disabled))
                        if disabled:
                            self.assertIn(expected_id, probe.call_args.args[0])

    def test_restricted_retained_guest_requires_a_policy_mount_or_a_working_sudo_chain(self):
        marker = '/run/.dockerfiles-no-gpg-files-' + '1' * 32
        for engine in ('apple', 'docker'):
            with self.subTest(engine=engine), mock.patch('container_runtime.apple_supported', return_value=True):
                runtime = Runtime(engine)
                env = ['LOCAL_WHOAMI=fixture']
                mounts = []
                if engine == 'apple':
                    record = dict(id='named', configuration=dict(initProcess=dict(environment=env), mounts=mounts))
                    policy = dict(destination=marker, type={'tmpfs': {}}, options=['ro'])
                else:
                    record = dict(Id='inspected-id', Config=dict(Env=env), Mounts=mounts)
                    policy = dict(Destination=marker, Type='tmpfs', RW=False)
                failed = subprocess.CompletedProcess([], 1, '', '')
                with mock.patch.object(runtime, 'call', return_value=failed) as probe:
                    with self.assertRaisesRegex(RuntimeError, 'new cname'):
                        runtime.require_gpg_inheritance(record, running=True)
                    probe.assert_called_once()
                    probe.reset_mock()
                    with self.assertRaisesRegex(RuntimeError, 'new cname'):
                        runtime.require_gpg_inheritance(record, running=False)
                    probe.assert_not_called()
                    writable = dict(policy, options=[]) if engine == 'apple' else dict(policy, RW=True)
                    mounts.append(writable)
                    with self.assertRaisesRegex(RuntimeError, 'new cname'):
                        runtime.require_gpg_inheritance(record, running=False)
                    mounts.clear()
                    mounts.append(policy)
                    for running in (False, True):
                        runtime.require_gpg_inheritance(record, running=running)
                    probe.assert_not_called()

    def test_gpg_file_opt_out_keeps_explicit_project_mount_on_creation_and_reuse(self):
        home = str(self.home)
        shared = str(self.home / '.gnupg')
        Path(shared).mkdir()
        call = self.apple_launch(DF_GPG_FILES='n', DF_MOUNT=shared, DF_WORK_DIR=shared)
        self.assertEqual(self.mounts(call)[shared], (shared, False))
        self.assertEqual(call[call.index('--workdir') + 1], shared)
        label = next(arg for arg in call if arg.startswith(GPG_MOUNT_LABEL + '='))
        env = ['DOCKERFILES_GPG_FILES_DISABLED=1', 'LOCAL_HOME=' + home, 'LOCAL_WHOAMI=fixture']
        for engine in ('docker', 'apple'):
            with self.subTest(engine=engine):
                entry = {'destination': shared, 'source': shared}
                if engine == 'apple':
                    config = dict(initProcess=dict(environment=env), ssh=False, mounts=[entry],
                                  labels=dict([label.split('=', 1)]))
                    record = dict(configuration=config)
                    with mock.patch('container_runtime.apple_supported', return_value=True):
                        runtime = Runtime(engine)
                else:
                    record = dict(Config=dict(Env=env, Labels=dict([label.split('=', 1)])),
                                  Mounts=[dict(Source=shared, Destination=shared, Type='bind')])
                    runtime = Runtime(engine)
                options = dict(ssh_agent=False, ssh_files=False, docker_socket=False, gpg_files=True, record=record)
                runtime.require_disabled_integrations('fixture', **options)
                if engine == 'docker':
                    record['Mounts'][0]['Source'] = '/host_mnt' + shared
                    runtime.require_disabled_integrations('fixture', **options)
                    record['Mounts'][0]['Source'] = '/other/source'
                else:
                    entry['source'] = '/other/source'
                with self.assertRaisesRegex(RuntimeError, 'shares host GPG files'):
                    runtime.require_disabled_integrations('fixture', **options)

    def test_apple_agent_only_uses_host_identityagent_without_file_or_alias_mounts(self):
        agent = self.configured_agent()
        fallback = self.agent_socket("fallback.sock")
        ssh = self.home / ".ssh"
        (ssh / "opaque-private-material").write_text("fixture")
        (ssh / "directory").mkdir()
        (ssh / "known_hosts").touch()
        (ssh / "key-link").symlink_to("opaque-private-material")
        for target in ("workbench", "claude", "codex", "python"):
            with self.subTest(target=target):
                call = self.apple_launch(DF_TARGET=target, DF_SSH_FILES="n", SSH_AUTH_SOCK=str(fallback),
                                         DF_TEST_IDENTITY_AGENT=str(agent))
                env = self.envs(call)
                self.assertEqual(env["DOCKERFILES_SSH_FILES_DISABLED"], "1")
                self.assertIn("--ssh", call)
                self.assertEqual(self.apple_runtime.environment["SSH_AUTH_SOCK"], str(agent))
                self.assertNotIn("DOCKERFILES_APPLE_SSH_LINKS", env)
                self.assertNotIn("SSH_AGENT_ALIAS", env)
                for destination, (source, _) in self.mounts(call).items():
                    self.assertNotIn(".ssh", Path(source).parts)
                    self.assertNotIn(".host.ssh", Path(destination).parts)
                    self.assertNotEqual(source, str(agent))

    def test_nested_docker_keeps_agent_only_mode_and_workspace_masks(self):
        (self.home / ".ssh" / "nested-credential").write_text("fixture")
        agent = self.home / ".ssh" / "daemon-agent.sock"
        (self.home / ".ai-ignore").write_text("*.env\n")
        secret = self.work / "project.env"
        secret.touch()
        self.env["DOCKERFILES_SSH_FILES_DISABLED"] = "1"
        self.env["DOCKERFILES_DOCKER_SSH_SOCK"] = str(agent)
        for target in ("workbench", "codex"):
            with self.subTest(target=target):
                self.calls_path.unlink(missing_ok=True)
                self.invoke(target=target, daemon="n", ssh_files="y")
                call = self.run_call()
                env = self.envs(call)
                self.assertEqual(env["DOCKERFILES_SSH_FILES_DISABLED"], "1")
                self.assertEqual(env["DOCKERFILES_DOCKER_SSH_SOCK"], str(agent))
                forwarded = env["SSH_AUTH_SOCK"]
                self.assertNotIn(".ssh", Path(forwarded).parts)
                mounts = self.mounts(call)
                self.assertEqual(mounts[forwarded], (str(agent), False))
                self.assertNotIn("SSH_AGENT_ALIAS", env)
                for destination, (source, _) in mounts.items():
                    self.assertNotIn(".host.ssh", Path(destination).parts)
                    if destination != forwarded:
                        self.assertNotIn(".ssh", Path(source).parts)
                if target == "codex":
                    self.assertTrue(mounts[str(secret)][1])

    def test_make_can_disable_agent_and_files_independently(self):
        self.invoke(daemon="n", ssh_files="n", ssh_agent="n")
        call = self.run_call()
        env = self.envs(call)
        self.assertEqual(env["DOCKERFILES_SSH_FILES_DISABLED"], "1")
        self.assertEqual(env["DOCKERFILES_SSH_AGENT_DISABLED"], "1")
        self.assertNotIn("SSH_AUTH_SOCK", env)
        self.assertIn("/var/run/docker.sock", self.mounts(call))

    def test_agent_only_masks_ssh_paths_only_for_an_explicit_share(self):
        ssh = self.home / ".ssh"
        hidden = ssh / "sensitive-name"
        hidden.touch()
        (self.home / ".ai-ignore").write_text(str(hidden) + "\n")
        self.invoke(target="codex", ssh_files="n")
        call = self.run_call()
        alias = Path("/home") / self.envs(call)["LOCAL_WHOAMI"] / ".ssh" / hidden.name
        self.assertNotIn(str(hidden), self.mounts(call))
        self.assertNotIn(str(alias), self.mounts(call))
        for explicit in ({"mount": str(ssh)}, {"work_dir": str(ssh)}):
            with self.subTest(explicit=explicit):
                self.calls_path.unlink(missing_ok=True)
                self.invoke(target="codex", ssh_files="n", **explicit)
                mounts = self.mounts(self.run_call())
                self.assertTrue(mounts[str(hidden)][1])
                self.assertNotEqual(mounts[str(hidden)][0], str(hidden))
                self.assertNotIn(str(alias), mounts)

    def test_agent_opt_out_omits_all_bridges_with_docker_enabled(self):
        configured = self.configured_agent()
        for target in ("workbench", "codex", "python"):
            with self.subTest(target=target):
                call = self.apple_launch(DF_TARGET=target, DF_TEST_IDENTITY_AGENT=str(configured),
                                         DF_SSH_AGENT="n", SSH_AUTH_SOCK=str(configured),
                                         DOCKERFILES_DOCKER_SSH_SOCK="/run/example.sock")
                self.assertNotIn("--ssh", call)
                self.assertNotIn(str(configured), self.mounts(call))
                env = self.envs(call)
                self.assertNotIn("SSH_AUTH_SOCK", env)
                self.assertNotIn("SSH_AGENT_ALIAS", env)
                self.assertNotIn("DOCKERFILES_DOCKER_SSH_SOCK", env)
                self.assertEqual(env["DOCKERFILES_SSH_AGENT_DISABLED"], "1")
                if target != "python":
                    self.assertIn("/var/run/docker.sock", self.mounts(call))

    def test_ai_identity_agent_alias_uses_container_home(self):
        configured = self.configured_agent()
        call = self.apple_launch(DF_TEST_IDENTITY_AGENT=str(configured), DF_TARGET="codex")
        alias = "/home/" + self.envs(call)["LOCAL_WHOAMI"] + "/.1password/agent.sock"
        self.assertEqual(self.mounts(call)[alias], (str(configured), False))
        self.assertEqual(self.envs(call)["SSH_AGENT_ALIAS"], alias)

    def test_workbench_identity_agent_under_ssh_maps_to_readonly_share(self):
        agent = self.agent_socket("onepass.sock")
        alias = self.home / ".ssh/agent.sock"
        alias.symlink_to(agent)
        (self.home / ".ssh/config").write_text("Host *\n  IdentityAgent ~/.ssh/agent.sock\n")
        call = self.apple_launch(DF_TEST_IDENTITY_AGENT=str(alias))
        destination = str(self.home / ".host.ssh/agent.sock")
        self.assertEqual(self.mounts(call)[destination], (str(alias), False))
        self.assertEqual(self.envs(call)["SSH_AGENT_ALIAS"], destination)

    def test_explicit_workbench_command_enters_the_requested_directory_as_data(self):
        directory = self.work / "project $(literal)'s"
        directory.mkdir()
        self.invoke("test", workdir=str(directory), cmd='pwd && exit 23')
        call = self.run_call()
        command = call[call.index("hinoshiba/workbench:latest") + 1:]
        result = subprocess.run(command, cwd=self.home, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), str(directory))
        self.assertEqual(result.returncode, 23)
        directory.rmdir()
        failed = subprocess.run(command, cwd=self.home, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, "")

    def test_root_on_workbench_attach_is_limited_to_that_exec(self):
        self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench", "State": "running"}])
        self.invoke("attach", root="y")
        self.invoke("attach")
        root, normal = [call for call in self.calls() if call[0] == "exec"]
        self.assertEqual(self.envs(root).get("WORKBENCH_ROOT"), "1")
        self.assertNotIn("WORKBENCH_ROOT", self.envs(normal))

    def test_retained_root_workbench_inherits_creation_cwd_until_overridden(self):
        self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench", "State": "running"}])
        self.env["DF_TEST_CONTAINER_ENV"] = json.dumps(["WORKBENCH_ROOT=1"])
        self.invoke("attach")
        self.invoke("attach", root="y")
        self.invoke("attach", work_dir=str(self.work))
        normal, root, explicit = [call for call in self.calls() if call[0] == "exec"]
        self.assertNotIn("--workdir", normal)
        self.assertNotIn("--workdir", root)
        self.assertIn(str(self.work), explicit)

    def test_workbench_keeps_shell_command_operators(self):
        command = "printf '%s\\n' 'hello world' && pwd"
        self.invoke(daemon="n", cmd=command)
        call = self.run_call()
        image = call.index("hinoshiba/workbench:latest")
        self.assertEqual(call[image + 1:], ["/bin/bash", "-c", command])

    def test_workbench_accepts_quotes_inside_shell_comments(self):
        command = "echo ok # don't parse this comment as argv"
        self.invoke(daemon="n", cmd=command)
        call = self.run_call()
        image = call.index("hinoshiba/workbench:latest")
        self.assertEqual(call[image + 1:], ["/bin/bash", "-c", command])

    def test_global_volume_cleanup_requires_confirmation(self):
        for action in ("allclean", "allrmo"):
            with self.subTest(action=action):
                self.calls_path.unlink(missing_ok=True)
                result = subprocess.run(
                    [self.make, "--no-print-directory", "-C", str(REPO), action,
                     "engine=docker", "auto_install=n"], env=self.env,
                    input="n\n", text=True, capture_output=True, timeout=30,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.calls(), [], "Declined cleanup must not call the engine")

    def test_make_preserves_guest_shell_dollar_expressions(self):
        command = 'printf "%s\\n" "$HOME" "$(id -u)" "$$"'
        self.invoke(daemon="n", cmd=command)
        call = self.run_call()
        image = call.index("hinoshiba/workbench:latest")
        self.assertEqual(call[image + 1:], ["/bin/bash", "-c", command])

    def test_make_preserves_literal_dollars_in_ai_arguments(self):
        self.invoke(target="codex", ARGS="'$HOME' '$(id -u)' '$$'")
        self.assertEqual(self.run_call()[-3:], ["$HOME", "$(id -u)", "$$"])

    def test_make_preserves_dollars_in_paths(self):
        extra = self.home / "$cache $(directory)"
        extra.mkdir()
        self.invoke(daemon="n", mount=str(extra))
        self.assertEqual(self.mounts(self.run_call())[str(extra)], (str(extra), False))

    def test_autorm_can_be_disabled(self):
        self.invoke(daemon="n", autorm="n")
        self.assertNotIn("--rm", self.run_call())

    def test_noninteractive_smoke_does_not_request_a_tty(self):
        self.invoke("test", cmd="echo ok")
        call = self.run_call()
        self.assertNotIn("-t", call)
        self.assertNotIn("-it", call)
        self.assertNotIn("--tty", call)
        self.assertIn("--rm", call)

    def test_root_mode_retains_workbench_initialization(self):
        self.invoke(daemon="n", root="y")
        env = self.envs(self.run_call())
        self.assertEqual(env["WORKBENCH_ROOT"], "1")
        self.assertEqual(env["LOCAL_HOME"], str(self.home))

    def test_nonzero_container_exit_fails_make(self):
        self.env["DF_TEST_EXIT"] = "17"
        result = self.invoke("test", cmd="false", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.run_call()

    def test_existing_exact_name_is_reused(self):
        self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench", "State": "running"}])
        self.invoke()
        self.assertFalse(any(call[:1] == ["run"] for call in self.calls()))

    def test_reuse_requires_existing_socket_opt_outs_for_start_and_attach(self):
        for action, state in (("start", "exited"), ("all", "running"), ("attach", "running")):
            with self.subTest(action=action):
                self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench", "State": state}])
                self.env.pop("DF_TEST_CONTAINER_ENV", None)
                for option in ("ssh_agent", "docker_socket", "ssh_files"):
                    self.calls_path.unlink(missing_ok=True)
                    result = self.invoke(action, ok=False, **{option: "n"})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(option + "=n", result.stderr)
                    self.assertFalse(any(call[0] in ("run", "start", "exec") for call in self.calls()))
                self.calls_path.unlink(missing_ok=True)
                self.env["DF_TEST_CONTAINER_ENV"] = json.dumps(
                    ["DOCKERFILES_SSH_AGENT_DISABLED=1", "DOCKER_SOCKET_DISABLED=1",
                     "DOCKERFILES_SSH_FILES_DISABLED=1"])
                self.invoke(action, ssh_agent="n", docker_socket="n", ssh_files="n")
                expected = "start" if state == "exited" else "exec"
                self.assertTrue(any(call[0] == expected for call in self.calls()))

    def test_docker_reuse_checks_requested_daemon_binds_once_before_using_the_inspected_id(self):
        project_root = self.home / 'git'
        project = self.work
        daemon = '/daemon-fixture/docker.sock'
        agent = '/daemon-fixture/agent.sock'
        guest_agent = '/run/dockerfiles-ssh-agent.sock'
        mounts = [
            dict(Type='bind', Source=str(project_root), Destination=str(project_root)),
            dict(Type='bind', Source=daemon, Destination='/var/run/docker.sock'),
            dict(Type='bind', Source=agent, Destination=guest_agent),
        ]
        self.env['DF_TEST_CONTAINER_ENV'] = json.dumps([
            'SSH_AUTH_SOCK=' + guest_agent, 'DOCKERFILES_DOCKER_SSH_SOCK=' + agent, 'DOCKERFILES_SSH_FILES_DISABLED=1'])
        self.env['DF_TEST_CONTAINER_MOUNTS'] = json.dumps(mounts)
        requested = dict(mount=str(project), docker_socket=daemon, docker_ssh_agent=agent, ssh_files='n')
        inspected = '0123456789abcdef' * 4
        for action, state, command in (('attach', 'running', 'exec'), ('all', 'running', 'exec'),
                                       ('start', 'exited', 'start')):
            with self.subTest(action=action):
                self.env['DF_TEST_STATE'] = json.dumps([dict(Names='workbench', State=state)])
                self.calls_path.unlink(missing_ok=True)
                self.invoke(action, **requested)
                calls = self.calls()
                self.assertEqual(sum(call[:2] == ['container', 'inspect'] for call in calls), 1)
                self.assertTrue(any(call[0] == command and inspected in call for call in calls))
        self.env['DF_TEST_STATE'] = json.dumps([dict(Names='workbench', State='running')])
        for option, path in (('docker_socket', agent), ('docker_ssh_agent', daemon), ('mount', str(self.home))):
            with self.subTest(option=option):
                self.calls_path.unlink()
                result = self.invoke('attach', **{**requested, option: path}, ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(option, result.stderr)
                self.assertFalse(any(call[0] in ('start', 'exec') for call in self.calls()))
        # The closest mount wins even if the parent is shared at the correct path.
        for mount_type, source in (('volume', str(project)), ('bind', '/different/project')):
            self.env['DF_TEST_CONTAINER_MOUNTS'] = json.dumps([*mounts,
                dict(Type=mount_type, Source=source, Destination=str(project))])
            result = self.invoke('attach', **requested, ok=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('requested mount', result.stderr)
        desktop_share = dict(mounts[0], Source='/host_mnt' + str(project_root))
        self.env['DF_TEST_CONTAINER_MOUNTS'] = json.dumps([desktop_share, *mounts[1:]])
        self.assertIn('requested mount', self.invoke('attach', **requested, ok=False).stderr)
        self.env['DF_TEST_SERVER_PLATFORM'] = 'Docker Desktop 4.79.0'
        self.invoke('attach', **requested)
        self.env['DF_TEST_CONTAINER_MOUNTS'] = json.dumps([desktop_share,
            dict(mounts[1], Source='/host_mnt' + daemon), mounts[2]])
        self.assertIn('docker_socket', self.invoke('attach', **requested, ok=False).stderr)
        # Matching environment alone is insufficient if the active agent bind changed.
        self.env['DF_TEST_CONTAINER_MOUNTS'] = json.dumps([*mounts[:2], dict(mounts[2], Source=daemon)])
        result = self.invoke('attach', **requested, ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('docker_ssh_agent', result.stderr)
        self.calls_path.unlink()
        self.invoke('attach')
        calls = self.calls()
        self.assertEqual(sum(call[:2] == ['container', 'inspect'] for call in calls), 1)
        self.assertFalse(any(call[0] == 'ps' for call in calls))

    def test_generic_docker_reuse_checks_explicit_mount_and_agent_before_execution(self):
        project = str(self.work)
        agent = '/selected/daemon-agent.sock'
        self.env['DF_TEST_STATE'] = json.dumps([dict(Names='alpine', State='running')])
        self.env['DF_TEST_CONTAINER_MOUNTS'] = json.dumps([
            dict(Type='bind', Source=project, Destination=project),
            dict(Type='bind', Source=agent, Destination='/guest-agent')])
        self.env['DF_TEST_CONTAINER_ENV'] = json.dumps([
            'SSH_AUTH_SOCK=/guest-agent', 'DOCKERFILES_DOCKER_SSH_SOCK=' + agent])
        # Generic targets share the project and the agent. They do not acquire a Docker API mount.
        options = dict(target='alpine', mount=project, docker_ssh_agent=agent, docker_socket='/not-shared.sock')
        self.invoke('attach', **options)
        self.assertTrue(any(call[0] == 'exec' and '0123456789abcdef' * 4 in call for call in self.calls()))
        for option, diagnostic in [('mount', 'requested mount'), ('docker_ssh_agent', 'docker_ssh_agent')]:
            with self.subTest(option=option):
                self.calls_path.unlink()
                result = self.invoke('attach', **dict(options, **{option: '/other'}), ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(diagnostic, result.stderr)
                self.assertFalse(any(call[0] in ('exec', 'start', 'run') for call in self.calls()))

    def test_docker_reuse_respects_the_daemon_endpoint_selected_for_a_host_ssh_agent(self):
        desktop_agent = '/run/host-services/ssh-auth.sock'
        host_agent = '/fixture/selected.sock'
        explicit_agent = '/fixture/daemon.sock'
        env = dict(self.env, DF_TARGET='workbench', DF_SSH_AGENT=host_agent)
        for system, daemon_source, expected in (('Darwin', '', desktop_agent), ('Linux', '', host_agent),
                                                ('Darwin', explicit_agent, explicit_agent)):
            with self.subTest(system=system, source=daemon_source), mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch('launch.platform.system', return_value=system):
                launcher = Launcher(Options(), Runtime('docker'))
                launcher.o.docker_ssh_agent = daemon_source
                record = dict(Id='docker-id', Mounts=[dict(Type='bind', Source=expected, Destination='/guest')],
                              Config=dict(Env=['SSH_AUTH_SOCK=/guest', 'DOCKERFILES_DOCKER_SSH_SOCK=' + expected]))
                self.assertEqual(launcher.check_reuse(record), 'docker-id')
                record['Mounts'][0]['Source'] = '/different/daemon/agent'
                with self.assertRaisesRegex(RuntimeError, 'docker_ssh_agent'):
                    launcher.check_reuse(record)

    def test_similar_container_name_does_not_suppress_start(self):
        self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench-backup", "State": "running"}])
        self.invoke(daemon="n")
        self.run_call()

    def test_named_ai_make_workdir_alias_is_checked_before_exec(self):
        project = str(self.work)
        self.env.update(DF_TEST_STATE=json.dumps([dict(Names='retained', State='running')]),
                        DF_TEST_CONTAINER_CWD=project, DF_TEST_CONTAINER_ENV=json.dumps(['WORK_DIR=' + project]),
                        DF_TEST_CONTAINER_MOUNTS=json.dumps([dict(Type='bind', Source=project, Destination=project)]))
        for target in ('claude', 'codex'):
            options = dict(target=target, cname='retained', work_dir='')
            for root in ('', 'y'):
                self.calls_path.unlink(missing_ok=True)
                result = self.invoke('attach', **options, workdir='/other/project', root=root, ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('work_dir', result.stderr)
                self.assertFalse(any(call[0] == 'exec' for call in self.calls()))
                self.invoke('attach', **options, workdir=project, root=root)
                self.assertTrue(any(call[0] == 'exec' and '0123456789abcdef' * 4 in call for call in self.calls()))
            self.calls_path.unlink()
            self.invoke('attach', **options)
            self.assertFalse(any(call[:2] == ['container', 'inspect'] for call in self.calls()))

    def test_named_ai_work_dir_requires_cwd_environment_and_effective_share(self):
        project = str(self.work)
        parent = str(self.work.parent)
        for engine in ('apple', 'docker'):
            conf = dict(self.env, DF_ENGINE=engine, DF_TARGET='codex', DF_CNAME='retained', DF_WORK_DIR=project)
            with mock.patch.dict(os.environ, conf, clear=True):
                runtime = mock.Mock(engine=engine)
                runtime.is_docker_desktop.return_value = False
                launcher = Launcher(Options(), runtime)
            for cwd, dirs, sources, accepted in [
                    (project, [project], [(parent, parent)], True),
                    ('/other', [project], [(project, project)], False),
                    (project, ['/other'], [(project, project)], False),
                    (project, [], [(project, project)], False),
                    (project, [project, '/other'], [(project, project)], False),
                    (project, [project], [], False),
                    (project, [project], [(parent, parent), ('/other', project)], False),
                    (project, [project], [(project, project), ('/other', project)], False)]:
                with self.subTest(engine=engine, cwd=cwd, dirs=dirs, sources=sources):
                    env = ['WORK_DIR=' + d for d in dirs]
                    if engine == 'apple':
                        process = dict(workingDirectory=cwd, environment=env)
                        mounts = [dict(type={'virtiofs': {}}, source=source, destination=dest) for source, dest in sources]
                        record = dict(id='retained', configuration=dict(initProcess=process, mounts=mounts))
                    else:
                        mounts = [dict(Type='bind', Source=source, Destination=dest) for source, dest in sources]
                        record = dict(Id='inspected-id', Config=dict(WorkingDir=cwd, Env=env), Mounts=mounts)
                    runtime.lookup_container.return_value = ('running', record)
                    runtime.exec.reset_mock()
                    if accepted:
                        launcher.attach()
                        runtime.exec.assert_called_once()
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'work_dir'):
                            launcher.attach()
                        runtime.exec.assert_not_called()

    def test_ai_attach_executes_the_original_argv_in_the_existing_user_session(self):
        # The mock records the requested identity and runs only the local probe.
        sudo = self.work / 'sudo'
        sudo.write_text('#!/bin/bash\nset -eu\n[[ $1 == -H && $2 == -u && $3 == fixture ]]\nshift 3\nunset AI_TOOLS\nexec "$@"\n')
        sudo.chmod(0o755)
        probe = ('printf "%s\\0" "$PWD" "$HOME" "$USER" "$LOGNAME" "$PATH" "${DISABLE_AUTOUPDATER:-}" '
                 '"${AI_TOOLS:-}" "$RUSTUP_HOME" "$@"; exit 17')
        arguments = ['/bin/bash', '-c', probe, 'probe', 'space and $literal', '']
        for target in ('claude', 'codex'):
            with mock.patch.dict(os.environ, {'DF_TARGET': target, 'DF_CMD': shlex.join(arguments)}, clear=True):
                launcher = Launcher(Options(), FakeRuntime())
            for mode in ('latest', 'cached', 'refresh', 'on-demand', 'on-demand-latest'):
                with self.subTest(target=target, mode=mode):
                    env = dict(WORK_DIR=str(self.work), LOCAL_WHOAMI='fixture', AI_TOOLS=mode,
                               RUSTUP_HOME='/custom/rustup', PATH=str(self.work) + os.pathsep + os.defpath)
                    process = subprocess.run(launcher.command(attach=True), env=env, capture_output=True, text=True)
                    self.assertEqual(process.returncode, 17, process.stderr)
                    cwd, home, user, logname, path, updater, selected, rustup, *argv = process.stdout.split('\0')[:-1]
                    paths = path.split(os.pathsep)
                    self.assertEqual((Path(cwd).resolve(), home, user, logname, rustup, argv),
                                     (self.work.resolve(), '/home/fixture', 'fixture', 'fixture', '/custom/rustup', arguments[-2:]))
                    self.assertEqual('/run/dockerfiles-codex/bin' in paths, mode == 'latest')
                    self.assertEqual(paths[0] == '/run/dockerfiles-ai', mode.startswith('on-demand'))
                    self.assertEqual(updater, '1' if mode in ('cached', 'refresh', 'on-demand') else '')
                    self.assertEqual(selected, mode if mode.startswith('on-demand') else '')
            for root in ('y', 'n'):
                launcher.o.root = root
                self.assertEqual(launcher.command(attach=True), arguments)

    def test_attach_uses_workbench_user_entrypoint(self):
        self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench", "State": "running"}])
        self.invoke("attach")
        calls = [call for call in self.calls() if call[:1] == ["exec"]]
        self.assertEqual(len(calls), 1)
        self.assertIn("0123456789abcdef" * 4, calls[0])
        self.assertIn("/usr/local/bin/exec_user.sh", calls[0])

    def test_stop_removes_only_requested_name(self):
        self.env["DF_TEST_STATE"] = json.dumps([
            {"Names": "workbench", "State": "running"},
            {"Names": "workbench-backup", "State": "running"},
        ])
        self.invoke("stop")
        removals = [call for call in self.calls() if call[:1] == ["rm"]]
        self.assertEqual(len(removals), 1)
        self.assertEqual(removals[0][-1], "workbench")
        self.assertTrue("-f" in removals[0] or "--force" in removals[0])

    def test_local_image_is_built_without_pull_and_retagged_latest(self):
        # Keep build stamps out of the developer checkout.
        self.repo = self.base / "build checkout"
        self.repo.mkdir()
        shutil.copyfile(REPO / "Makefile", self.repo / "Makefile")
        shutil.copytree(REPO / "scripts", self.repo / "scripts")
        context = self.repo / "dockerfiles/workbench"
        context.mkdir(parents=True)
        shared = context.parent / "shared"
        shared.mkdir()
        (context / "Dockerfile").symlink_to("../shared/Dockerfile")
        (shared / "Dockerfile").write_text("ARG strict\nFROM ubuntu:${strict}\nARG local_docker_gid\n")
        versions = self.repo / "version/ubuntu"
        versions.mkdir(parents=True)
        (versions / "strict").write_text("24.04\n")
        self.env["DF_TEST_IMAGE_EXISTS"] = "0"
        self.invoke(localimg="y", daemon="n")
        self.assertFalse(any(call[:1] == ["pull"] for call in self.calls()))
        builds = [call for call in self.calls() if call[:1] == ["build"]]
        self.assertEqual(len(builds), 1, self.calls())
        self.assertIn("strict=24.04", builds[0])
        tags = [call for call in self.calls() if call[:2] == ["image", "tag"]]
        self.assertEqual(len(tags), 1, self.calls())
        self.assertEqual(tags[0][-1], "localhost/workbench:latest")
        self.assertIn("localhost/workbench:latest", self.run_call())

    def test_ai_skill_bootstrap_controls_are_forwarded(self):
        self.env.update(AI_TOOLS="cached", SKILLS_BOOTSTRAP="1", SKILLS_REFRESH="1", ECC_BOOTSTRAP="0")
        self.invoke(target="claude")
        call = self.run_call()
        for value in ("AI_TOOLS=cached", "SKILLS_BOOTSTRAP=1", "SKILLS_REFRESH=1", "ECC_BOOTSTRAP=0"):
            self.assertIn(value, call)

    def test_ai_aliases_use_composite_image_and_forward_args(self):
        for target, command in (("codex", "codex"), ("claude", "claude")):
            with self.subTest(target=target):
                self.calls_path.unlink(missing_ok=True)
                self.invoke(target=target, ARGS="--fixture 'argument with spaces'")
                call = self.run_call()
                image = call.index("hinoshiba/claude-codex:latest")
                self.assertEqual(call[image + 1], command)
                self.assertEqual(call[-2:], ["--fixture", "argument with spaces"])
                self.assertIn(str(self.work), call)
                self.assertFalse((self.home / ".codex").exists())
                self.assertFalse((self.home / ".claude").exists())

    def test_default_ai_sessions_do_not_claim_a_shared_container_name(self):
        for target in ("codex", "claude"):
            with self.subTest(target=target):
                self.calls_path.unlink(missing_ok=True)
                self.invoke(target=target)
                self.assertNotIn("--name", self.run_call())

    def test_ai_explicit_container_name_is_honored(self):
        self.invoke(target="codex", cname="independent-ai-session")
        call = self.run_call()
        self.assertEqual(call[call.index("--name") + 1], "independent-ai-session")

    def test_ai_cache_and_customizations_have_expected_destinations(self):
        cache = self.home / ".shared_ai_cache"
        for name in (".codex-cstm", ".claude-cstm"):
            (cache / name).mkdir(parents=True)
        self.invoke(target="codex")
        call = self.run_call()
        username = self.envs(call)["LOCAL_WHOAMI"]
        container_home = Path("/home") / username
        mounts = self.mounts(call)
        for name in (".codex", ".claude", ".claude.json"):
            self.assertEqual(mounts[str(container_home / name)], (str(cache / name), False))
        for name in (".codex-cstm", ".claude-cstm"):
            self.assertEqual(mounts[str(container_home / name)], (str(cache / name), True))

    def test_ai_prebuild_preserves_entrypoint_and_argument_boundaries(self):
        (self.work / ".codex-build").write_text("echo prebuild\n")
        self.invoke(target="codex", ARGS="--fixture 'argument with spaces'")
        call = self.run_call()
        self.assertIn("--entrypoint", call)
        self.assertIn("/usr/local/bin/exec_user.sh", call)
        self.assertIn(".codex-build", " ".join(call))
        self.assertEqual(call[-2:], ["--fixture", "argument with spaces"])

    def test_ai_project_build_hook_can_be_disabled(self):
        for target in ('claude', 'codex'):
            with self.subTest(target=target):
                (self.work / ('.' + target + '-build')).touch()
                self.calls_path.unlink(missing_ok=True)
                self.invoke(target=target, ai_build='n', ARGS="'path with spaces'")
                call = self.run_call()
                self.assertNotIn('--entrypoint', call)
                self.assertEqual(call[-1], 'path with spaces')

    def test_ai_ignore_masks_only_matching_paths(self):
        private_dir = self.work / "private directory"
        private_dir.mkdir()
        private_file = self.work / "secret.env"
        private_file.write_text("fixture secret")
        visible = self.work / "visible.txt"
        visible.write_text("visible")
        (self.home / ".ai-ignore").write_text("# comment\nprivate directory\n*.env\nmissing\n")
        self.invoke(target="codex")
        mounts = self.mounts(self.run_call())
        self.assertTrue(mounts[str(private_dir)][1])
        self.assertTrue(mounts[str(private_file)][1])
        self.assertNotEqual(mounts[str(private_dir)][0], str(private_dir))
        self.assertNotEqual(mounts[str(private_file)][0], str(private_file))
        for masked in (private_dir, private_file):
            mask_source = Path(mounts[str(masked)][0])
            self.assertTrue(str(mask_source).startswith(str(self.home / '.shared_cache') + '/'))
            self.assertFalse(mask_source.exists(), 'temporary masks must be removed after run')
        self.assertNotIn(str(visible), mounts)
        self.assertEqual(private_file.read_text(), "fixture secret")

    def test_ai_ignore_recursive_globs_include_hidden_directories(self):
        private = self.work / ".private"
        private.mkdir()
        secret = private / "credentials.env"
        secret.write_text("fixture secret")
        (self.home / ".ai-ignore").write_text("**/*.env\n")
        self.invoke(target="codex")
        mounts = self.mounts(self.run_call())
        self.assertIn(str(secret), mounts)
        self.assertTrue(mounts[str(secret)][1])
        self.assertNotEqual(mounts[str(secret)][0], str(secret))

    def test_ai_ignore_overlaps_reuse_sources_without_duplicate_or_nested_mounts(self):
        for dirname in ("one", "two"):
            (self.work / dirname).mkdir()
            (self.work / dirname / "private.env").touch()
        for filename in ("a.env", "b.env"):
            (self.work / filename).touch()
        (self.home / ".ai-ignore").write_text("one\ntwo\n**/*.env\n*.env\n")
        self.invoke(target="codex")
        call = self.run_call()
        mounts = self.mounts(call)
        self.assertEqual(call.count("--mount"), len(mounts))
        self.assertNotIn(str(self.work / "one/private.env"), mounts)
        self.assertNotIn(str(self.work / "two/private.env"), mounts)
        self.assertEqual(mounts[str(self.work / "a.env")], mounts[str(self.work / "b.env")])
        self.assertEqual(mounts[str(self.work / "one")], mounts[str(self.work / "two")])
        self.assertNotEqual(mounts[str(self.work / "one")], mounts[str(self.work / "a.env")])
        self.assertTrue(mounts[str(self.work / "one")][1])
        self.assertTrue(mounts[str(self.work / "a.env")][1])

    def test_explicit_mount_inside_mask_fails_before_running_guest(self):
        nested = self.work / "private" / "nested"
        nested.mkdir(parents=True)
        (self.home / ".ai-ignore").write_text("private\n")
        result = self.invoke(target="codex", mount=str(nested), ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with .ai-ignore", result.stderr)
        self.assertFalse(any(call[:1] == ["run"] for call in self.calls()))

    def test_ignored_host_file_is_masked_at_aliased_guest_mount(self):
        fixture = self.home / ".ssh" / "ignored.conf"
        fixture.write_text("fixture")
        (self.home / ".ai-ignore").write_text(str(fixture) + "\n")
        self.invoke(target="codex")
        call = self.run_call()
        guest = Path("/home") / self.envs(call)["LOCAL_WHOAMI"] / ".ssh" / fixture.name
        mounts = self.mounts(call)
        self.assertEqual(mounts[str(guest)], mounts[str(fixture)])
        self.assertTrue(mounts[str(guest)][1])

    def test_conflicting_workspace_mask_can_be_corrected_and_retried(self):
        ignore = self.home / ".ai-ignore"
        env = dict(self.env, DF_TARGET="codex", DF_WORK_DIR=str(self.work),
                   DF_DOCKER_SOCKET="n", DF_SSH_AGENT="n")
        with mock.patch.dict(os.environ, env, clear=True):
            runtime = FakeRuntime()
            launcher = Launcher(Options(), runtime)
            for pattern in ("/", "."):
                ignore.write_text(pattern + "\n")
                with self.assertRaisesRegex(RuntimeError, "conflicts with .ai-ignore"):
                    launcher.start(testing=True)
            self.assertEqual(runtime.runs, [])
            fixture = self.work / "ignored"
            fixture.touch()
            ignore.write_text("ignored\n")
            launcher.start(testing=True)
            launcher.start(testing=True)
            self.assertEqual(len(runtime.runs), 2)
            for call in runtime.runs:
                self.assertTrue(self.mounts(call)[str(fixture)][1])
            self.assertEqual(list((self.home / ".shared_cache").iterdir()), [])

    def test_generic_images_keep_uid_gid_and_temporary_home(self):
        self.invoke(target="python", daemon="n", cmd="python --version")
        call = self.run_call()
        self.assertIn(f"{os.getuid()}:{os.getgid()}", call)
        self.assertEqual(self.envs(call)["HOME"], "/tmphome")
        self.assertIn("hinoshiba/python:latest", call)

    def test_linux_identity_agent_does_not_duplicate_socket_mount(self):
        configured = self.configured_agent()
        runtime = FakeRuntime()
        runtime.engine = "docker"
        env = dict(self.env, DF_ENGINE="docker", DF_TARGET="workbench",
                   DF_TEST_IDENTITY_AGENT=str(configured))
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("launch.platform.system", return_value="Linux"):
            args = []
            Launcher(Options(), runtime).ssh(args)
        mount_specs = [args[i + 1] for i, item in enumerate(args[:-1]) if item == "--mount"]
        self.assertEqual(len(mount_specs), 1, "Docker rejects duplicate mount destinations")
        self.assertEqual(self.mounts(args)[str(configured)], (str(configured), False))

    def test_remote_image_does_not_require_a_local_dockerfile(self):
        self.invoke(target="alpine", creater="library", root="y", daemon="n", cmd="echo remote")
        self.assertIn("library/alpine:latest", self.run_call())

    def test_claude_defaults_to_configured_permissions_and_preserves_explicit_arguments(self):
        self.env.update(AI_TOOLS='latest', SKILLS_BOOTSTRAP='1', ECC_BOOTSTRAP='1')
        self.env['SSH_AUTH_SOCK'] = str(self.agent_socket('fixture-agent.sock'))
        image = 'hinoshiba/claude-codex:latest'
        for command, args, expected in (
                ('', '', ['claude']),
                ('', '--permission-mode plan --name "session with spaces"',
                 ['claude', '--permission-mode', 'plan', '--name', 'session with spaces']),
                ('claude --permission-mode auto', '--name "one session"',
                 ['claude', '--permission-mode', 'auto', '--name', 'one session']),
                ('claude --dangerously-skip-permissions', '', ['claude', '--dangerously-skip-permissions'])):
            for engine in ('apple', 'docker'):
                with self.subTest(command=command, args=args, engine=engine):
                    if engine == 'apple':
                        call = self.apple_launch(DF_TARGET='claude', DF_CLAUDE_CMD=command, DF_ARGS=args,
                                                 DF_APPLE_ROOTFS='n', DF_DOCKER_SOCKET=str(self.docker_socket))
                    else:
                        self.calls_path.unlink(missing_ok=True)
                        self.invoke(target='claude', CLAUDE_CMD=command, ARGS=args, docker_socket=str(self.docker_socket))
                        call = self.run_call()
                    self.assertEqual(call[call.index(image) + 1:], expected)
                    env = self.envs(call)
                    self.assertEqual([env[key] for key in ('AI_TOOLS', 'SKILLS_BOOTSTRAP', 'ECC_BOOTSTRAP')],
                                     ['latest', '1', '1'])
                    self.assertIn('/var/run/docker.sock', self.mounts(call))

    def test_custom_ai_command_overrides_are_preserved(self):
        for target, option in (("codex", "CODEX_CMD"), ("claude", "CLAUDE_CMD")):
            with self.subTest(target=target):
                self.calls_path.unlink(missing_ok=True)
                self.invoke(target=target, **{option: target + " --fixture-command"})
                call = self.run_call()
                image = call.index("hinoshiba/claude-codex:latest")
                self.assertEqual(call[image + 1:], [target, "--fixture-command"])

    def test_interactive_tty_survives_output_logging(self):
        with mock.patch("launch.sys.stdin.isatty", return_value=True), \
                mock.patch("launch.sys.stdout.isatty", return_value=False):
            self.assertIn("--tty", Launcher.terminal_options())
            self.assertNotIn("--tty", Launcher.terminal_options(interactive=False))

    def test_new_interactive_workbench_runs_command_only_on_attach(self):
        command = "exec screen -S work"
        self.invoke(action="all", cmd=command)
        call = self.run_call()
        self.assertIn("--detach", call)
        self.assertEqual(call[-1], "hinoshiba/workbench:latest")

        self.env["DF_TEST_STATE"] = json.dumps([{"Names": "workbench", "State": "running"}])
        self.invoke(action="all", cmd=command)
        executions = [call for call in self.calls() if call[0] == "exec"]
        self.assertEqual(executions, [["exec", "--interactive", "--workdir", "/", "0123456789abcdef" * 4,
                                      "/usr/local/bin/exec_user.sh", "/bin/bash", "-c", command]])

    def test_explicit_start_preserves_service_command(self):
        self.invoke(action="start", cmd="sleep 60")
        self.assertEqual(self.run_call()[-3:], ["/bin/bash", "-c", "sleep 60"])

    def test_detached_workbench_keeps_tty_without_host_terminal(self):
        self.invoke()
        call = self.run_call()
        self.assertIn("--detach", call)
        self.assertIn("--interactive", call)
        self.assertIn("--tty", call)

    def test_foreground_workbench_without_host_terminal_omits_tty(self):
        self.invoke(daemon="n")
        call = self.run_call()
        self.assertNotIn("--detach", call)
        self.assertNotIn("--tty", call)


if __name__ == "__main__":
    unittest.main()
