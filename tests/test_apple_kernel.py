import concurrent.futures
import contextlib
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import apple_kernel as kernel
from launch import Launcher, Options
from container_runtime import Runtime


class AppleService:
    def __init__(self, root):
        self.root = root
        self.running = False
        self.calls = []
        legacy = kernel.COMPONENTS[0]
        self.config = dict(url=legacy.release_url, binaryPath=legacy.member)
        self.init_image = 'ghcr.io/apple/containerization/vminit:0.33.3'
        self.data = b'kernel'

    def call(self, argv, **kwargs):
        self.calls.append(argv)
        text, code = '', 0
        if argv == ['list', '--quiet']:
            code = 0 if self.running else 1
        elif argv[:2] == ['system', 'start']:
            assert argv == ['system', 'start', '--app-root', str(self.root), '--disable-kernel-install']
            self.running = True
            (self.root / 'kernels').mkdir(parents=True, exist_ok=True)
        elif argv[:2] == ['system', 'status']:
            text = json.dumps(dict(status='running', appRoot=str(self.root)))
        elif argv[:3] == ['system', 'property', 'list']:
            text = json.dumps(dict(kernel=self.config, registry={'domain': 'docker.io'}, vminit={'image': self.init_image}))
        elif argv[:3] == ['system', 'kernel', 'set']:
            assert '--force' not in argv
            name = Path(argv[-1]).name if '--recommended' not in argv else 'recommended'
            file = self.root / 'kernels' / name
            with file.open('xb') as output:
                output.write(self.data)
            (self.root / 'kernels/default.kernel-arm64').symlink_to(file)
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(argv, code, text, '')


class AppleKernelTests(unittest.TestCase):
    def setUp(self):
        self.context = contextlib.ExitStack()
        self.addCleanup(self.context.close)
        self.home = Path(self.context.enter_context(tempfile.TemporaryDirectory()))
        self.root = self.home / 'new-store'
        self.service = AppleService(self.root)
        self.context.enter_context(patch('pathlib.Path.home', return_value=self.home))
        profiles = tuple(replace(profile, kernel_size=6, kernel_sha256=hashlib.sha256(b'kernel').hexdigest())
                         for profile in kernel.COMPONENTS)
        self.context.enter_context(patch.object(kernel, 'COMPONENTS', profiles))
        self.download = self.context.enter_context(patch.object(kernel, 'download_component', side_effect=lambda path, profile: path.touch()))

    def prepare(self):
        return kernel.prepare(self.service, self.service.running, self.root)

    def test_new_store_installs_once_and_warm_and_existing_stores_skip_network(self):
        self.assertTrue(self.prepare())
        self.assertFalse(self.prepare())
        self.service.running = False
        self.assertFalse(self.prepare())
        self.download.assert_called_once()
        self.assertFalse(list(self.home.rglob('pending')))
        self.assertFalse(list(self.home.rglob('component.tar.zst')))

    def test_debug_component_requires_the_exact_recommended_release_digest(self):
        current = kernel.COMPONENTS[1]
        for label, digest in [('missing', {}), ('wrong', {'digest': 'sha256:' + '0' * 64}),
                              ('match', {'digest': current.release_digest})]:
            with self.subTest(label=label):
                self.root = self.home / label
                self.service = AppleService(self.root)
                self.service.config = dict(url=current.release_url, binaryPath=current.member, **digest)
                self.assertTrue(self.prepare())
                if label == 'match':
                    self.assertEqual(self.download.call_args.args[1], current)
                    self.assertEqual(self.service.calls[-1][-4:], ['--digest', current.layer_digest, '--binary', current.member])
                else:
                    self.download.assert_not_called()
                    self.assertEqual(self.service.calls[-1], ['system', 'kernel', 'set', '--recommended'])

    def test_current_component_recovery_rejects_changed_kernel_bytes(self):
        current = kernel.COMPONENTS[1]
        kernels = self.root / 'kernels'
        kernels.mkdir(parents=True)
        pending = self.home / 'pending'
        pending.write_text('component:' + current.version)
        binary = kernels / Path(current.member).name
        binary.write_bytes(b'WRONG!')
        with self.assertRaisesRegex(ValueError, 'does not match'):
            kernel.finish(self.service, self.root, pending, self.home / 'unused.tar')
        self.assertFalse(self.service.calls)

    def test_spaced_home_and_tmpdir_pass_a_private_readable_archive_to_apple(self):
        home = self.home / '作業 home 50% #1'
        tmpdir = home / 'temporary files'
        tmpdir.mkdir(parents=True)
        self.download.side_effect = lambda path, profile: path.write_bytes(b'verified archive')
        call = self.service.call
        archive_paths = []

        def apple_command(argv, **kwargs):
            if '--tar' in argv:
                archive = Path(argv[argv.index('--tar') + 1])
                self.assertRegex(str(archive), r'^/[A-Za-z0-9_./-]+$')
                self.assertEqual(archive.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(archive.read_bytes(), b'verified archive')
                archive_paths.append(archive)
                if len(archive_paths) == 1:
                    raise subprocess.CalledProcessError(1, argv)
            return call(argv, **kwargs)

        with patch('pathlib.Path.home', return_value=home), patch.dict(os.environ, TMPDIR=str(tmpdir)), \
                patch.object(self.service, 'call', side_effect=apple_command):
            with self.assertRaises(subprocess.CalledProcessError):
                self.prepare()
            self.assertTrue(self.prepare())
        self.assertEqual(len(archive_paths), 2)
        self.assertFalse(any(path.parent.exists() for path in archive_paths))
        self.assertFalse(list(home.rglob('component.tar.zst')))

    def test_interrupted_install_recovers_from_a_verified_binary_with_a_private_temporary_name(self):
        directory = self.home / 'interrupted install'
        directory.mkdir()
        pending = directory / 'pending'
        pending.write_text('component')
        kernels = self.root / 'kernels'
        kernels.mkdir(parents=True)
        (kernels / Path(kernel.COMPONENTS[0].member).name).write_bytes(b'kernel')
        call = self.service.call
        temporary = []

        def select_kernel(argv):
            self.assertEqual(argv[:-1], ['system', 'kernel', 'set', '--binary'])
            binary = Path(argv[-1])
            self.assertRegex(str(binary), r'^/[A-Za-z0-9_./-]+$')
            self.assertEqual(binary.stat().st_mode & 0o777, 0o600)
            self.assertEqual(binary.read_bytes(), b'kernel')
            temporary.append(binary)
            return call(argv)

        with patch.object(self.service, 'call', side_effect=select_kernel):
            kernel.finish(self.service, self.root, pending, directory / 'unused.tar')
        self.assertEqual((kernels / 'default.kernel-arm64').read_bytes(), b'kernel')
        self.assertFalse(temporary[0].exists())

    def test_retry_validates_the_selected_recovery_copy_until_it_matches(self):
        current = kernel.COMPONENTS[1]
        self.service.config = dict(url=current.release_url, binaryPath=current.member, digest=current.release_digest)
        kernels = self.root / 'kernels'
        call = self.service.call

        def interrupt_after_native_copy(argv, **kwargs):
            if '--tar' in argv:
                (kernels / Path(current.member).name).write_bytes(b'kernel')
                raise KeyboardInterrupt
            return call(argv, **kwargs)

        with patch.object(self.service, 'call', side_effect=interrupt_after_native_copy):
            with self.assertRaises(KeyboardInterrupt):
                self.prepare()
        self.service.data = b'WRONG!'
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, 'does not match'):
                self.prepare()
        selected = (kernels / 'default.kernel-arm64').resolve()
        self.assertTrue(selected.name.startswith('recovered-vmlinux-'))
        selected.write_bytes(b'kernel')
        self.assertTrue(self.prepare())
        self.assertFalse(list(self.home.rglob('pending')))
        self.assertEqual(sum('--binary' in argv for argv in self.service.calls), 1)
        self.download.assert_called_once()

    def test_recovery_record_preserves_a_different_manually_selected_kernel(self):
        kernels = self.root / 'kernels'
        kernels.mkdir(parents=True)
        pending = self.home / 'pending'
        pending.write_text('component:3.28.0\nrecovered-vmlinux-12345678')
        custom = kernels / 'recovered-vmlinux-my-kernel'
        custom.write_bytes(b'custom')
        default = kernels / 'default.kernel-arm64'
        default.symlink_to(custom)
        kernel.finish(self.service, self.root, pending, self.home / 'unused.tar')
        self.assertEqual(default.resolve(), custom.resolve())
        self.assertFalse(self.service.calls)

    def test_incomplete_recovery_record_cannot_finish_setup(self):
        (self.root / 'kernels').mkdir(parents=True)
        pending = self.home / 'pending'
        pending.write_text('component:3.28.0\n')
        with self.assertRaisesRegex(RuntimeError, 'Invalid Apple kernel recovery record'):
            kernel.finish(self.service, self.root, pending, self.home / 'unused.tar')
        self.assertFalse(self.service.calls)

    def test_only_first_launcher_can_prefetch_the_configured_official_init(self):
        self.assertTrue(self.prepare())
        self.assertEqual(self.service.new_apple_init, (self.root.resolve(), self.service.init_image))
        concurrent = AppleService(self.root)
        concurrent.running = True
        self.assertFalse(kernel.prepare(concurrent, True, self.root))
        self.assertFalse(hasattr(concurrent, 'new_apple_init'))
        for number, value in enumerate((None, '', 'example.test/custom:1',
                                       'ghcr.io/apple/containerization/vminit:latest',
                                       'ghcr.io.evil.test/apple/containerization/vminit:0.33.3')):
            with self.subTest(init=value):
                custom = AppleService(self.home / f'custom-init-{number}')
                custom.init_image = value
                self.assertTrue(kernel.prepare(custom, False, custom.root))
                self.assertFalse(hasattr(custom, 'new_apple_init'))

    def test_prefetch_pulls_during_download_and_preserves_native_retry(self):
        runtime = Mock(binary='/trusted/container')
        reference = self.service.init_image
        with patch.object(kernel, 'active_root', return_value=self.root), patch('subprocess.Popen') as spawn:
            runtime.call.return_value.returncode = 1
            runtime.call.return_value.stderr = f'Error: image not found: {reference}'
            process = spawn.return_value
            process.wait.return_value = 1
            process.poll.return_value = 1
            with kernel.prefetch_init(runtime, self.root, reference):
                spawn.assert_called_once_with(['/trusted/container', 'image', 'pull', '--platform', 'linux/arm64',
                                               reference], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
                process.wait.assert_not_called()
            process.wait.assert_called_once_with(timeout=15)
            process.terminate.assert_not_called()
            runtime.call.return_value.returncode = 0
            with kernel.prefetch_init(runtime, self.root, reference):
                pass
            runtime.call.return_value.returncode = 1
            runtime.call.return_value.stderr = 'Server unavailable'
            with kernel.prefetch_init(runtime, self.root, reference):
                pass
            self.assertEqual(spawn.call_count, 1)
            with self.assertRaisesRegex(RuntimeError, 'different application root'):
                with kernel.prefetch_init(runtime, self.home, reference):
                    self.fail('Wrong endpoint')

    def test_failed_disk_download_terminates_and_reaps_its_child(self):
        runtime = Mock(binary='/trusted/container')
        runtime.call.return_value.returncode = 1
        runtime.call.return_value.stderr = f'Error: image not found: {self.service.init_image}'
        with patch.object(kernel, 'active_root', return_value=self.root), patch('subprocess.Popen') as spawn:
            child = spawn.return_value
            child.poll.return_value = None
            with self.assertRaisesRegex(ValueError, 'bad disk digest'):
                with kernel.prefetch_init(runtime, self.root, self.service.init_image):
                    raise ValueError('bad disk digest')
            child.terminate.assert_called_once_with()
            child.wait.assert_called_once_with(timeout=5)

    def test_slow_native_init_cannot_hold_the_guest_or_leave_a_child(self):
        runtime = Mock(binary='/trusted/container')
        runtime.call.return_value = subprocess.CompletedProcess([], 1, '', f'image not found: {self.service.init_image}')
        with patch.object(kernel, 'active_root', return_value=self.root), patch('subprocess.Popen') as spawn:
            child = spawn.return_value
            child.poll.return_value = None
            child.wait.side_effect = [subprocess.TimeoutExpired('image pull', 15),
                                      subprocess.TimeoutExpired('image pull', 5), -9]
            with kernel.prefetch_init(runtime, self.root, self.service.init_image):
                pass
            child.terminate.assert_called_once_with()
            child.kill.assert_called_once_with()
            self.assertEqual([call.kwargs for call in child.wait.call_args_list],
                             [{'timeout': 15}, {'timeout': 5}, {}])

    def test_interrupt_reaps_a_real_fixture_pull_process(self):
        pid_file = self.home / 'pid'
        executable = self.home / 'container'
        executable.write_text('#!/bin/sh\necho "$$" > "$INIT_TEST_PID.tmp"\nmv "$INIT_TEST_PID.tmp" "$INIT_TEST_PID"\nexec sleep 30\n')
        executable.chmod(0o700)
        runtime = Mock(binary=str(executable))
        runtime.call.return_value = subprocess.CompletedProcess([], 1, '', f'image not found: {self.service.init_image}')
        with patch.object(kernel, 'active_root', return_value=self.root), patch.dict(os.environ, INIT_TEST_PID=str(pid_file)):
            with self.assertRaises(KeyboardInterrupt):
                with kernel.prefetch_init(runtime, self.root, self.service.init_image):
                    deadline = time.monotonic() + 3
                    while not pid_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    pid = int(pid_file.read_text())
                    raise KeyboardInterrupt
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_preexisting_stopped_store_is_never_modified_even_if_kernel_is_custom(self):
        kernels = self.root / 'kernels'
        kernels.mkdir(parents=True)
        default = kernels / 'default.kernel-arm64'
        default.symlink_to('custom')
        self.assertFalse(self.prepare())
        self.assertEqual(default.readlink(), Path('custom'))
        self.assertFalse(self.service.calls)

    def test_unknown_effective_url_or_path_and_failed_download_use_native_recommendation(self):
        for change in ('url', 'binaryPath', 'unreadable', 'unavailable'):
            with self.subTest(change=change):
                self.root = self.home / change
                self.service = AppleService(self.root)
                if change == 'unreadable':
                    self.service.config = None
                elif change == 'unavailable':
                    self.download.side_effect = ValueError('digest mismatch')
                else:
                    self.service.config[change] = 'custom'
                self.assertTrue(self.prepare())
                self.assertEqual(self.service.calls[-1], ['system', 'kernel', 'set', '--recommended'])
        self.download.assert_called_once()

    def test_retry_after_interruption_resumes_and_never_uses_an_unverified_installed_kernel(self):
        self.download.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.prepare()
        self.assertTrue(self.service.running)
        self.service.data = b'WRONG!'
        self.download.side_effect = lambda path, profile: path.touch()
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, 'does not match'):
                self.prepare()
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual(len(list(self.home.rglob('pending'))), 1)

    def test_default_selected_by_user_during_download_is_preserved(self):
        def select_custom(path, profile):
            custom = self.root / 'kernels/custom'
            custom.write_bytes(b'user')
            (custom.parent / 'default.kernel-arm64').symlink_to(custom)
        self.download.side_effect = select_custom
        self.assertTrue(self.prepare())
        self.assertFalse(any(x[:3] == ['system', 'kernel', 'set'] for x in self.service.calls))
        self.assertEqual((self.root / 'kernels/default.kernel-arm64').read_bytes(), b'user')

    def test_two_concurrent_launches_share_one_verified_install(self):
        entered = threading.Event()
        release = threading.Event()
        def slow(path, profile):
            entered.set()
            self.assertTrue(release.wait(5))
            path.touch()
        self.download.side_effect = slow
        first_runtime = SimpleNamespace(call=self.service.call)
        second_runtime = SimpleNamespace(call=self.service.call)
        first_lookup, second_lookup = Mock(), Mock()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(kernel.prepare, first_runtime, False, self.root, on_new_store=first_lookup)
            self.assertTrue(entered.wait(3))
            second = pool.submit(kernel.prepare, second_runtime, True, self.root, on_new_store=second_lookup)
            release.set()
            self.assertTrue(first.result(timeout=5))
            second.result(timeout=5)
        self.download.assert_called_once()
        first_lookup.assert_called_once_with({'kernel': self.service.config, 'registry': {'domain': 'docker.io'},
                                              'vminit': {'image': self.service.init_image}})
        second_lookup.assert_not_called()
        self.assertEqual(first_runtime.new_apple_init, (self.root.resolve(), self.service.init_image))
        self.assertFalse(hasattr(second_runtime, 'new_apple_init'))

    def test_only_prepared_public_native_composites_opt_in(self):
        for target, creator, mode, local, platform, expected in (
                ('workbench', 'hinoshiba', 'y', '', '', True), ('claude', 'docker.io/hinoshiba', 'auto', '', '', True),
                ('codex', 'hinoshiba', 'n', '', '', False), ('workbench', 'private.example/mine', 'y', '', '', False),
                ('workbench', 'hinoshiba', 'y', 'y', '', False), ('ruby', 'hinoshiba', 'y', '', '', False),
                ('workbench', 'hinoshiba', 'y', '', 'linux/amd64', False)):
            with self.subTest(target=target, creator=creator, mode=mode, platform=platform), patch.dict(
                    os.environ, DF_TARGET=target, DF_CREATER=creator, DF_APPLE_ROOTFS=mode, DF_LOCALIMG=local,
                    CONTAINER_DEFAULT_PLATFORM=platform):
                runtime = Mock()
                runtime.engine = 'apple'
                with patch.object(kernel, 'new_store', return_value=False):
                    Launcher(Options(), runtime).ensure_runtime('test')
                runtime.ensure.assert_called_once_with(compact_kernel=expected)

    def test_new_ai_store_resolves_public_metadata_after_service_settings_while_kernel_starts(self):
        entered, finish = threading.Event(), threading.Event()

        def lookup(image, *, config_pool, cold_public_ai):
            self.assertTrue(cold_public_ai)
            entered.set()
            self.assertTrue(finish.wait(3))
            return image

        def start(*, compact_kernel, on_new_store):
            self.assertFalse(entered.is_set())
            on_new_store({'registry': {'domain': 'docker.io'}})
            self.assertTrue(entered.wait(3))
            finish.set()

        env = dict(DF_TARGET='codex', DF_CREATER='hinoshiba', DF_LOCALIMG='', DF_APPLE_ROOTFS='y',
                   CONTAINER_DEFAULT_PLATFORM='linux/arm64', CONTAINER_APP_ROOT=str(self.root))
        with patch.dict(os.environ, env), patch('launch.shutil.which', return_value='/usr/local/bin/container'), \
                patch('apple_rootfs.Delivery.resolve', side_effect=lookup) as resolve:
            runtime = Mock(engine='apple')
            runtime.ensure.side_effect = start
            launcher = Launcher(Options(), runtime)
            launcher.ensure_runtime('test')
            self.assertEqual(launcher.initial_image_lookup.result(), launcher.o.image)
            self.assertEqual(resolve.call_args.args, (launcher.o.image,))
            self.assertIn('config_pool', resolve.call_args.kwargs)

    def test_workbench_only_resolves_metadata_if_creating_the_native_store(self):
        for creates_store in (True, False):
            with self.subTest(creates_store=creates_store):
                entered, booting = threading.Event(), threading.Event()

                def resolve(image, *, config_pool, cold_public_ai):
                    self.assertFalse(cold_public_ai)
                    entered.set()
                    self.assertTrue(booting.wait(3))
                    return image

                def ensure(*, compact_kernel, on_new_store):
                    self.assertTrue(compact_kernel)
                    self.assertFalse(entered.is_set())
                    if creates_store:
                        on_new_store({'registry': {'domain': 'docker.io'}})
                        self.assertTrue(entered.wait(3))
                    booting.set()

                with patch.dict(os.environ, DF_TARGET='workbench', DF_CREATER='hinoshiba',
                                DF_LOCALIMG='', DF_NATIVE_IMAGES='', DF_APPLE_ROOTFS='auto',
                                CONTAINER_DEFAULT_PLATFORM='linux/arm64', CONTAINER_APP_ROOT=str(self.root)), \
                        patch('launch.shutil.which', return_value='/usr/local/bin/container'), \
                        patch('apple_rootfs.Delivery.resolve', side_effect=resolve) as lookup:
                    runtime = Mock(engine='apple')
                    runtime.ensure.side_effect = ensure
                    launcher = Launcher(Options(), runtime)
                    launcher.ensure_runtime('start')
                    if creates_store:
                        self.assertEqual(launcher.initial_image_lookup.result(), launcher.o.image)
                    else:
                        self.assertIsNone(launcher.initial_image_lookup)
                        lookup.assert_not_called()

    def test_custom_or_unconfirmed_registry_skips_early_lookup_and_cached_delivery(self):
        from contextlib import ExitStack
        from apple_rootfs import cache_path
        for target in ('workbench', 'claude', 'codex'):
            for fresh, mode, properties in [
                    (True, 'auto', {'registry': {'domain': 'private.test'}}),
                    (False, 'auto', {'registry': {'domain': 'private.test'}}),
                    (True, 'y', {}), (False, 'y', {})]:
                with self.subTest(target=target, fresh=fresh, mode=mode), ExitStack() as resources:
                    resources.enter_context(patch.dict(os.environ, DF_TARGET=target, DF_CREATER='hinoshiba', DF_LOCALIMG='',
                                                       DF_NATIVE_IMAGES='', DF_APPLE_ROOTFS=mode, CONTAINER_DEFAULT_PLATFORM='linux/arm64',
                                                       CONTAINER_APP_ROOT=str(self.root)))
                    resources.enter_context(patch('container_runtime.apple_supported', return_value=True))
                    resources.enter_context(patch('launch.shutil.which', return_value='container'))
                    resolve = resources.enter_context(patch('apple_rootfs.Delivery.resolve'))
                    saved = resources.enter_context(patch('apple_rootfs.Delivery.for_image'))
                    runtime = Runtime('apple')
                    launcher = Launcher(Options(), runtime)
                    state = cache_path(self.home)
                    if fresh:
                        if state.exists():
                            state.rmdir()
                    else:
                        state.mkdir(parents=True, exist_ok=True)
                    def ensure(*, compact_kernel, on_new_store=None):
                        if fresh:
                            on_new_store(properties)
                    resources.enter_context(patch.object(runtime, 'ensure', side_effect=ensure))
                    resources.enter_context(patch.object(runtime, 'image_exists', return_value=False))
                    response = subprocess.CompletedProcess([], 0, json.dumps(properties), '')
                    query = resources.enter_context(patch.object(runtime, 'call', return_value=response))
                    launcher.ensure_runtime('test')
                    self.assertIsNone(launcher.initial_image_lookup)
                    if mode == 'auto':
                        self.assertIsNone(launcher.prepared_root(resources))
                    else:
                        with self.assertRaisesRegex(ValueError, 'fully qualified'):
                            launcher.prepared_root(resources)
                    self.assertEqual(query.call_count, 0 if fresh else 1)
                    resolve.assert_not_called()
                    saved.assert_not_called()

    def test_worker_limit_leaves_workbench_foreground_resolution_available(self):
        with patch.dict(os.environ, DF_TARGET='workbench', DF_CREATER='hinoshiba', DF_LOCALIMG='',
                        DF_NATIVE_IMAGES='', DF_APPLE_ROOTFS='auto', CONTAINER_DEFAULT_PLATFORM='linux/arm64',
                        CONTAINER_APP_ROOT=str(self.root)), patch('launch.shutil.which', return_value='container'), \
                patch('concurrent.futures.ThreadPoolExecutor.submit', side_effect=RuntimeError("can't start new thread")):
            runtime = Mock(engine='apple')
            runtime.ensure.side_effect = lambda *, compact_kernel, on_new_store: on_new_store({'registry': {'domain': 'docker.io'}})
            launcher = Launcher(Options(), runtime)
            launcher.ensure_runtime('test')
            self.assertIsNone(launcher.initial_image_lookup)
            runtime.ensure.assert_called_once()

    def test_workbench_nonlaunch_and_native_session_defer_registry_lookup(self):
        for action, native_images in [('attach', ''), ('pull', ''), ('native-workbench', ''), ('all', 'ubuntu')]:
            with self.subTest(action=action), patch.dict(
                    os.environ, DF_TARGET='workbench', DF_CREATER='hinoshiba', DF_LOCALIMG='',
                    DF_NATIVE_IMAGES=native_images, DF_APPLE_ROOTFS='auto', CONTAINER_DEFAULT_PLATFORM='linux/arm64',
                    CONTAINER_APP_ROOT=str(self.root)), patch('apple_rootfs.Delivery.resolve') as lookup:
                runtime = Mock(engine='apple')
                Launcher(Options(), runtime).ensure_runtime(action)
                lookup.assert_not_called()
                runtime.ensure.assert_called_once_with(compact_kernel=action in ('all', 'native-workbench'))

    def test_existing_template_cache_defers_lookup_until_native_image_preference_is_known(self):
        from apple_rootfs import cache_path
        cache_path(self.home).mkdir(parents=True)
        with patch.dict(os.environ, DF_TARGET='codex', DF_CREATER='hinoshiba', DF_LOCALIMG='',
                        DF_APPLE_ROOTFS='auto', CONTAINER_APP_ROOT=str(self.root)), \
                patch('launch.shutil.which', return_value='/usr/local/bin/container'), \
                patch('apple_rootfs.Delivery.resolve') as resolve:
            runtime = Mock(engine='apple')
            launcher = Launcher(Options(), runtime)
            launcher.ensure_runtime('test')
            resolve.assert_not_called()
            runtime.ensure.assert_called_once_with(compact_kernel=True)


if __name__ == '__main__':
    unittest.main()
