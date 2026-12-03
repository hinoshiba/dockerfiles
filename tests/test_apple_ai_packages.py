"""Verify public npm identity, staging bounds, cancellation and npm's own SRI cache lookup."""
import base64
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import apple_ai_packages as packages


def sri(data):
    return 'sha512-' + base64.b64encode(hashlib.sha512(data).digest()).decode()


class PackageSeedTests(unittest.TestCase):
    @contextlib.contextmanager
    def cache(self, root):
        disk = 'a' * 64
        (Path(root) / 'images' / disk).mkdir(parents=True)
        with packages.package_store(Path(root), 'sha256:' + disk) as cache:
            yield cache

    def test_cache_never_traverses_linked_template_or_packages_directories(self):
        disk = 'a' * 64
        for component in ('images', disk, 'packages'):
            with self.subTest(component=component), tempfile.TemporaryDirectory() as root:
                path = Path(root)
                outside = path / 'outside'
                outside.mkdir()
                for name in ('images', disk, 'packages'):
                    path = path / name
                    if name == component:
                        path.symlink_to(outside, target_is_directory=True)
                        break
                    path.mkdir()
                with packages.package_store(Path(root), 'sha256:' + disk) as cache:
                    self.assertIsNone(cache)
                self.assertEqual(list(outside.iterdir()), [])

    def records(self, tool):
        package = packages.TOOLS[tool]
        native = package + '-linux-arm64'
        version = '1.2.3'
        dependency = version
        if tool == 'codex':
            native = package
            version += '-linux-arm64'
            dependency = 'npm:' + native + '@' + version
        base = packages.REGISTRY + '/'
        tarball = f"{base}{native}/-/{native.split('/')[-1]}-{version}.tgz"
        main = dict(name=package, version='1.2.3', optionalDependencies={package + '-linux-arm64': dependency})
        variant = dict(name=native, version=version, os=['linux'], cpu=['arm64'],
                       dist=dict(tarball=tarball, integrity=sri(b'fixture')))
        return {base + package + '/latest': main, base + native + '/' + version: variant, tarball: b'fixture'}

    def get(self, records):
        def request(url, timeout):
            value = records[url]
            result = io.BytesIO(value if isinstance(value, bytes) else json.dumps(value).encode())
            result.headers = {}
            return result
        return request

    def test_verified_cache_reuses_current_archives_and_rotates_without_changing_live_mounts(self):
        tool = 'claude'
        package = packages.TOOLS[tool]
        records = self.records(tool)
        native_url, = [url for url in records if url.endswith('.tgz')]
        wrapper_url = f"{packages.REGISTRY}/{package}/-/claude-code-1.2.3.tgz"
        wrapper_record = records[f'{packages.REGISTRY}/{package}/latest']
        wrapper_record['dist'] = dict(tarball=wrapper_url, integrity=sri(b'wrapper'))
        records[wrapper_url] = b'wrapper'
        requests = []
        def request(url, timeout):
            requests.append(url)
            return self.get(records)(url, timeout)
        with tempfile.TemporaryDirectory() as root, self.cache(root) as cache:
            self.assertIsNotNone(cache)
            for launch in ('cold', 'warm', 'changed'):
                directory = Path(root, launch, 'packages')
                directory.mkdir(parents=True)
                requests.clear()
                if launch == 'changed':
                    records[native_url] = b'updated native'
                    records[native_url.rsplit('/-/', 1)[0] + '/1.2.3']['dist']['integrity'] = sri(records[native_url])
                wrapper = packages.download(tool, directory, request, cache=cache)
                packages.download_wrapper(tool, directory, wrapper, request, threading.Event(), cache=cache)
                self.assertIn(f'{packages.REGISTRY}/{package}/latest', requests)
                self.assertEqual(native_url in requests, launch != 'warm')
                self.assertEqual(wrapper_url in requests, launch == 'cold')
                self.assertEqual((directory / 'claude.tgz').read_bytes(), records[native_url])
            self.assertEqual(Path(root, 'warm/packages/claude.tgz').read_bytes(), b'fixture')
            self.assertEqual(set(os.listdir(cache)), {'claude.tgz', 'claude-wrapper.tgz'})

    def test_cache_checks_digest_mode_and_file_type_before_reusing_bytes(self):
        with tempfile.TemporaryDirectory() as root, self.cache(root) as cache:
            target = Path(root, 'stage', 'packages', 'codex.tgz')
            target.parent.mkdir(parents=True)
            other = Path(root, 'outside')
            other.write_bytes(b'untouched')
            slot = Path(root, 'images', 'a' * 64, 'packages', target.name)
            slot.symlink_to(other)
            expected = hashlib.sha512(b'untouched').digest()
            self.assertEqual(packages.reuse_package(cache, target, expected, 9), 0)
            self.assertFalse(target.exists())
            slot.unlink()
            slot.write_bytes(b'bad')
            slot.chmod(0o444)
            self.assertEqual(packages.reuse_package(cache, target, expected, 9), 0)
            slot.chmod(0o600)
            self.assertEqual(packages.reuse_package(cache, target, hashlib.sha512(b'bad').digest(), 9), 0)
            self.assertEqual(other.read_bytes(), b'untouched')

    def test_official_wrappers_can_resolve_only_their_matching_linux_arm64_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp, 'guest')
            directory.mkdir()
            for tool in packages.TOOLS:
                packages.download(tool, directory, self.get(self.records(tool)))
                path = directory / (tool + '.tgz')
                self.assertEqual(path.read_bytes(), b'fixture')
                self.assertEqual(path.stat().st_mode & 0o777, 0o444)
                self.assertFalse((directory.parent / (tool + '.partial')).exists())

    def test_only_complete_matching_wrapper_is_added_beside_the_verified_native_seed(self):
        for tool in packages.TOOLS:
            for fault in ('none', 'integrity', 'origin', 'oversized', 'cancelled'):
                with self.subTest(tool=tool, fault=fault), tempfile.TemporaryDirectory() as tmp:
                    directory = Path(tmp, 'guest')
                    directory.mkdir()
                    records = self.records(tool)
                    wrapper = packages.download(tool, directory, self.get(records))
                    name = packages.TOOLS[tool]
                    url = f"{packages.REGISTRY}/{name}/-/{name.split('/')[-1]}-1.2.3.tgz"
                    data = b'wrapper'
                    wrapper['dist'] = dict(tarball=url, integrity=sri(data))
                    records[url] = data
                    cancelled = threading.Event()
                    if fault == 'integrity':
                        records[url] = b'changed'
                    elif fault == 'origin':
                        wrapper['dist']['tarball'] = 'https://elsewhere.invalid/wrapper'
                    elif fault == 'oversized':
                        records[url] = b'w' * (packages.MAX_WRAPPER + 1)
                    elif fault == 'cancelled':
                        cancelled.set()
                    request = self.get(records)
                    if fault in ('integrity', 'origin', 'oversized'):
                        with self.assertRaises(ValueError):
                            packages.download_wrapper(tool, directory, wrapper, request, cancelled)
                    else:
                        packages.download_wrapper(tool, directory, wrapper, request, cancelled)
                    wrapper_file = directory / (tool + '-wrapper.tgz')
                    self.assertEqual(wrapper_file.exists(), fault == 'none')
                    if wrapper_file.exists():
                        self.assertEqual(wrapper_file.read_bytes(), data)
                        self.assertEqual(wrapper_file.stat().st_mode & 0o777, 0o444)
                    self.assertEqual((directory / (tool + '.tgz')).read_bytes(), b'fixture')

    def test_older_image_requires_only_native_package_metadata(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(packages.urllib.request, 'build_opener') as opener:
            directory = Path(tmp, 'guest')
            directory.mkdir()
            records = self.records('codex')
            opener.return_value.open.side_effect = self.get(records)
            packages.fetch_one('codex', directory, threading.Event())
            self.assertEqual([item.args[0] for item in opener.return_value.open.call_args_list], list(records))
            self.assertEqual([item.name for item in directory.iterdir()], ['codex.tgz'])

    def test_reject_untrusted_origin_wrong_platform_unexpected_dependency_size_and_digest(self):
        for fault in ('origin', 'cpu', 'libc', 'version', 'dependency', 'integrity', 'oversize', 'metadata'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp, 'guest')
                directory.mkdir()
                records = self.records('codex')
                main, variant, url = records
                if fault == 'origin':
                    records[variant]['dist']['tarball'] = 'http://127.0.0.1/private'
                elif fault in ('cpu', 'libc'):
                    records[variant][fault] = ['wrong']
                elif fault == 'version':
                    records[main]['version'] = '../escape'
                elif fault == 'dependency':
                    records[main]['optionalDependencies']['@openai/codex-linux-arm64'] = 'https://elsewhere'
                elif fault == 'integrity':
                    records[url] = b'tampered'
                elif fault == 'metadata':
                    records[main] = b' ' * (packages.METADATA_LIMIT + 1)
                with patch.object(packages, 'MAX_TARBALL', 1 if fault == 'oversize' else 100):
                    with self.assertRaises(ValueError):
                        packages.download('codex', directory, self.get(records))
                self.assertEqual(list(directory.iterdir()), [])
                self.assertFalse((directory.parent / 'codex.partial').exists())

    def test_bounded_read_rejects_oversized_declared_chunked_incomplete_and_slow_bodies(self):
        for length, limit, future in (('300', 3, True), (None, 3, True), ('3', 10, True),
                                      ('-1', 10, True), ('4', 10, False)):
            with self.subTest(length=length, limit=limit, future=future):
                body = io.BytesIO(b'data')
                body.headers = {} if length is None else {'Content-Length': length}
                deadline = time.monotonic() + (5 if future else -1)
                with self.assertRaises((ValueError, TimeoutError)):
                    list(packages.chunks(body, limit, deadline))
                if length == '300':
                    self.assertEqual(body.tell(), 0)

    def test_private_staging_preserves_rootfs_free_space_on_its_volume(self):
        temporary = Path(tempfile.gettempdir())
        with patch.object(packages.shutil, 'disk_usage', return_value=SimpleNamespace(free=2 * 1024**3)):
            self.assertTrue(packages.staging_space(True, True, None, 4 * 1024**3))
            self.assertFalse(packages.staging_space(True, True, temporary, 4 * 1024**3))
            self.assertTrue(packages.staging_space(True, True, temporary, 128 * 1024**2))

    def test_guest_import_requires_launcher_marker_even_with_a_file_at_the_mount(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            script = (ROOT / 'dockerfiles/claude-codex/install-latest-ai.sh').read_text()
            (directory / 'installer').write_text(script.replace('/run/dockerfiles-ai-packages', tmp))
            (directory / 'claude.tgz').touch()
            prefix = directory / 'prefix'
            (prefix / 'bin').mkdir(parents=True)
            executable = prefix / 'bin/claude'
            executable.touch()
            executable.chmod(0o755)
            for name, body in (('id', 'echo 1000'), ('npm', 'echo /tmp'), ('node', 'touch "$HOME/imported"')):
                command = directory / name
                command.write_text('#!/bin/sh\n' + body + '\n')
                command.chmod(0o755)
            for marker in ('', '0', '1'):
                env = dict(PATH=tmp + os.pathsep + os.defpath, HOME=tmp, DOCKERFILES_AI_PACKAGE_SEEDS=marker)
                subprocess.run(['bash', str(directory / 'installer'), 'claude', str(prefix)],
                               check=True, env=env, capture_output=True)
                self.assertEqual((directory / 'imported').exists(), marker == '1')

    def test_configuration_opt_out_never_starts_a_worker(self):
        with tempfile.TemporaryDirectory() as tmp, patch('pathlib.Path.home', return_value=Path(tmp)), \
                patch('pathlib.Path.cwd', return_value=Path(tmp)), patch.object(packages.subprocess, 'Popen') as spawn:
            for name in ('https_proxy', 'NODE_AUTH_TOKEN', 'NPM_CONFIG_REGISTRY', 'npm_config_offline',
                         'NPM_CONFIG_GLOBALCONFIG', 'npm_config_globalconfig', 'NpM_CoNfIg_UsErCoNfIg'):
                with patch.dict(os.environ, {name: 'fixture'}, clear=True), packages.prefetch() as pending:
                    self.assertEqual(pending.ready(), (None, None))
            (Path(tmp) / '.npmrc').touch()
            with patch.dict(os.environ, {}, clear=True), packages.prefetch() as pending:
                self.assertEqual(pending.ready(), (None, None))
            spawn.assert_not_called()

    def test_native_and_prepared_packages_respect_prefix_without_opening_its_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            cfg = prefix / 'etc/npmrc'
            cfg.parent.mkdir()
            for digest, warm in [(None, False), ('sha256:' + '1' * 64, False), ('sha256:' + '1' * 64, True)]:
                for configured in (False, True):
                    with self.subTest(digest=digest, warm=warm, configured=configured):
                        if configured:
                            cfg.symlink_to('unreadable-policy')
                        else:
                            cfg.unlink(missing_ok=True)
                        with patch.dict(os.environ, {'HOME': tmp, 'PATH': tmp, 'PREFIX': tmp}, clear=True), \
                                patch.object(packages, 'system_proxy', return_value=False), \
                                patch.object(packages, 'staging_space', return_value=True), \
                                patch.object(packages, 'package_store', return_value=contextlib.nullcontext(7)) as store, \
                                patch.object(packages.subprocess, 'Popen') as spawn, \
                                packages.prefetch(True, direct=True, disk_digest=digest, warm=warm):
                            self.assertEqual(spawn.call_count, int(not configured))
                            self.assertEqual(store.call_count, int(not configured))

    def test_unix_node_prefix_resolves_symlinks_and_destdir_unless_prefix_is_explicit(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, 'platform', 'linux'):
            root = Path(tmp).resolve()
            executable = root / 'installation/bin/node'
            executable.parent.mkdir(parents=True)
            executable.touch(mode=0o755)
            link = root / 'bin/node'
            link.parent.mkdir()
            link.symlink_to(executable)
            cfg = root / 'installation/etc/npmrc'
            cfg.parent.mkdir()
            cfg.touch()
            env = {'PATH': str(link.parent), 'HOME': tmp}
            with patch.dict(os.environ, env, clear=True):
                self.assertTrue(packages.global_npm_config())
                destdir = root / 'staging'
                with patch.dict(os.environ, DESTDIR=str(destdir)):
                    self.assertFalse(packages.global_npm_config())
                    relocated = destdir / cfg.relative_to('/')
                    relocated.parent.mkdir(parents=True)
                    relocated.touch()
                    self.assertTrue(packages.global_npm_config())
                    with patch.dict(os.environ, PREFIX=str(root / 'alternate')):
                        self.assertFalse(packages.global_npm_config())

    def test_homebrew_builtin_prefix_is_independent_of_the_node_binary(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, 'platform', 'darwin'):
            root = Path(tmp).resolve()
            npm = root / 'bin/npm'
            npm.parent.mkdir()
            for layout in (root, root / 'Cellar/node/26/libexec'):
                with self.subTest(layout=layout):
                    cli = layout / 'lib/node_modules/npm/bin/npm-cli.js'
                    cli.parent.mkdir(parents=True)
                    cli.touch(mode=0o755)
                    (cli.parent.parent / 'npmrc').touch()
                    npm.unlink(missing_ok=True)
                    npm.symlink_to(cli)
                    cfg = root / 'etc/npmrc'
                    cfg.parent.mkdir(exist_ok=True)
                    cfg.unlink(missing_ok=True)
                    with patch.dict(os.environ, {'HOME': tmp, 'PATH': str(npm.parent), 'PREFIX': str(root / 'node')}, clear=True):
                        self.assertFalse(packages.global_npm_config())
                        cfg.touch()
                        self.assertTrue(packages.global_npm_config())

    def test_mac_without_npm_checks_standard_policy_and_avoids_ambiguous_shims(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(sys, 'platform', 'darwin'), \
                patch.object(shutil, 'which', return_value=None), patch.object(Path, 'lstat', autospec=True) as stat:
            stat.side_effect = FileNotFoundError()
            self.assertFalse(packages.global_npm_config())
            self.assertEqual({call.args[0] for call in stat.call_args_list},
                             {Path('/opt/homebrew/etc/npmrc'), Path('/usr/local/etc/npmrc')})
            stat.side_effect = PermissionError()
            self.assertTrue(packages.global_npm_config())
        with patch.object(sys, 'platform', 'darwin'), patch.object(shutil, 'which', return_value='/fixture/shims/npm'):
            self.assertTrue(packages.global_npm_config())

    def test_package_and_git_opt_outs_apply_separately_and_worker_gets_no_user_credentials(self):
        for npm_override, git_override, selected in ((True, False, 'plugins'), (False, True, 'packages')):
            with self.subTest(selected=selected), patch.object(packages, 'custom_network', return_value=npm_override), \
                    patch.dict(sys.modules, apple_ai_plugins=SimpleNamespace(custom_network=lambda: git_override)), \
                    patch.object(packages, 'system_proxy', return_value=False), \
                    patch.object(packages.subprocess, 'Popen') as spawn, packages.prefetch(True, True):
                command = spawn.call_args.args[0]
                self.assertEqual(command[3:], [selected])
                self.assertEqual(set(spawn.call_args.kwargs['env']), {'PATH', 'TMPDIR'})

    def test_macos_static_or_automatic_proxy_suppresses_both_host_requests(self):
        with patch.object(sys, 'platform', 'darwin'), patch.object(packages.subprocess, 'run') as run:
            for feature in ('HTTP', 'HTTPS', 'SOCKS', 'ProxyAutoConfig', 'ProxyAutoDiscovery'):
                run.return_value.stdout = f'<dictionary> {{\n {feature}Enable : 1\n}}'
                self.assertTrue(packages.system_proxy())
            run.return_value.stdout = '<dictionary> {\n HTTPEnable : 0\n ExceptionsList : <array> { }\n}'
            self.assertFalse(packages.system_proxy())
            run.side_effect = OSError()
            self.assertTrue(packages.system_proxy())

    def test_partial_seeds_are_ready_once_and_remain_readable_until_release(self):
        # A newline in TMPDIR cannot truncate the worker's response into another path.
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / 'stage\nseeds'
            packages_dir = staging / 'packages'
            packages_dir.mkdir(parents=True)
            (packages_dir / 'claude.tgz').touch()
            (staging / 'codex.partial').touch()
            plugin_dir = staging / 'plugins'
            (plugin_dir / 'openai.git').mkdir(parents=True)
            command = [sys.executable, '-I', '-c',
                       'import json,sys;print(json.dumps(sys.argv[1]),flush=True);sys.stdin.read()', str(staging)]
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            pending = packages.Pending(process)
            try:
                self.assertEqual(pending.ready(), (packages_dir, plugin_dir))
                self.assertEqual(pending.ready(), (packages_dir, plugin_dir))
                self.assertIsNone(process.poll())
            finally:
                pending.close()
            self.assertEqual(process.returncode, 0)

    def test_handoff_mounts_live_transfer_but_only_verified_bytes_appear(self):
        for valid in (True, False):
            with self.subTest(valid=valid), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp) / 'packages'
                directory.mkdir()
                records = self.records('claude')
                _, variant, url = records
                payload = b'z' * 65536
                records[variant]['dist']['integrity'] = sri(payload if valid else b'different')
                entered, release = threading.Event(), threading.Event()

                class InFlight(io.BytesIO):
                    headers = {'Content-Length': str(len(payload))}

                    def read1(self, limit):
                        if self.tell() == len(payload) // 2:
                            entered.set()
                            if not release.wait(2):
                                raise TimeoutError()
                        return super().read1(min(limit, len(payload) // 2))

                def request(location, timeout):
                    if location == url:
                        return InFlight(payload)
                    return self.get(records)(location, timeout)

                def worker():
                    with contextlib.suppress(ValueError):
                        packages.download('claude', directory, request)

                thread = threading.Thread(target=worker)
                thread.start()
                try:
                    self.assertTrue(entered.wait(2))
                    with contextlib.redirect_stderr(io.StringIO()) as log:
                        self.assertTrue(packages.ready_packages(directory))
                    self.assertIn('claude=transfer(32768/65536B', log.getvalue())
                    self.assertNotIn('Verified npm package seeds:', log.getvalue())
                    self.assertEqual(list(directory.iterdir()), [])
                finally:
                    release.set()
                    thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertFalse((Path(tmp) / 'claude.partial').exists())
                state = packages.progress(directory, 'claude', time.monotonic())
                if valid:
                    self.assertEqual(state.state, 'verified')
                    self.assertEqual((directory / 'claude.tgz').read_bytes(), payload)
                else:
                    self.assertEqual(state.state, 'invalid-integrity')
                    self.assertEqual(state.received, len(payload))
                    self.assertEqual(list(directory.iterdir()), [])

    def test_shared_grace_uses_recent_speed_and_leaves_time_for_vm_boot(self):
        clock = [10.0]
        calls = []

        def near_completion(directory, tool, now):
            finish = 12.3 if tool == 'claude' else 11.2
            if now >= finish:
                return packages.Progress('verified', 100, 100, now - 1)
            return packages.Progress('transfer', 80, 100, now - 1, finish - now)

        def sleep(seconds):
            calls.append(seconds)
            clock[0] += seconds

        with patch.object(packages, 'progress', side_effect=near_completion), \
                patch.object(packages.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(packages.time, 'sleep', side_effect=sleep), contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertTrue(packages.ready_packages(Path('/unused')))
        elapsed = sum(calls)
        self.assertGreaterEqual(elapsed, 1.7)
        self.assertLessEqual(elapsed, 1.81)
        self.assertIn('Verified npm package seeds: codex', log.getvalue())

    def test_native_handoff_takes_only_completed_packages_without_grace(self):
        partial = packages.Progress('transfer', 96, 100, 5, 2)
        with patch.object(packages, 'progress', return_value=partial), \
                patch.object(packages.time, 'sleep', side_effect=AssertionError('Unexpected wait')), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(packages.ready_packages(Path('/unused'), wait=False))

    def test_missing_unknown_slow_stalled_or_failed_transfers_never_delay_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'packages'
            directory.mkdir()
            now = time.monotonic()
            for state, count, length, rate, age in (
                    ('pending', 0, 0, 0, 0), ('metadata', 0, 0, 0, 0),
                    ('timeout', 60, 100, 10, 0), ('invalid-metadata', 0, 0, 0, 0),
                    ('transfer', 25, 0, 10, 0), ('transfer', 25, 100, 10, 0),
                    ('transfer', 99, 100, 10, 20)):
                with self.subTest(state=state, length=length, age=age):
                    with patch.object(packages.time, 'monotonic', return_value=now - age):
                        packages.write_state(directory, 'codex', state, now - 10, length, count, rate)
                    partial = Path(tmp) / 'codex.partial'
                    partial.write_bytes(b'x' * count)
                    with patch.object(packages.time, 'sleep') as sleep, contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(packages.ready_packages(directory), state == 'transfer')
                    sleep.assert_not_called()

    def test_only_published_regular_files_count_as_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'packages'
            directory.mkdir()
            packages.write_state(directory, 'codex', 'verified', time.monotonic(), 1, 1)
            (directory / 'codex.tgz').symlink_to(Path(tmp) / 'codex.json')
            (directory / 'claude.tgz').mkdir()
            with contextlib.redirect_stderr(io.StringIO()) as log:
                self.assertFalse(packages.ready_packages(directory))
            self.assertNotIn('Verified npm package seeds:', log.getvalue())

    def test_cancelled_worker_never_requests_another_manifest_or_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'packages'
            directory.mkdir()
            cancelled = threading.Event()
            cancelled.set()
            with patch.object(packages.urllib.request, 'urlopen') as request:
                with self.assertRaises(InterruptedError):
                    packages.download('codex', directory, request, cancelled)
                request.assert_not_called()
            self.assertEqual(packages.progress(directory, 'codex', time.monotonic()).state, 'cancelled')
            self.assertEqual(list(directory.iterdir()), [])

    def test_warm_handoff_waits_for_a_moving_replacement_but_not_a_stalled_object(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root, 'packages')
            directory.mkdir()
            (directory.parent / 'claude.done').touch()
            clock = [0.0]
            def delay(seconds):
                clock[0] += seconds
                if clock[0] >= 4:
                    (directory.parent / 'codex.done').touch()
            def current(directory, tool, now):
                if tool == 'claude':
                    return packages.Progress('network-or-io')
                if (directory.parent / 'codex.done').exists():
                    return packages.Progress('verified')
                return packages.Progress('transfer', 2, 10, eta=4 - now)
            with patch.object(packages, 'progress', current), patch.object(packages.time, 'sleep', delay), \
                    patch.object(packages.time, 'monotonic', lambda: clock[0]), contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(packages.ready_packages(directory, warm=True))
                self.assertGreaterEqual(clock[0], 4)
            (directory.parent / 'codex.done').unlink()
            clock[0] = 0.0
            with patch.object(packages, 'progress', return_value=packages.Progress('transfer', 2, 10)), \
                    patch.object(packages.time, 'sleep', delay), patch.object(packages.time, 'monotonic', lambda: clock[0]), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(packages.ready_packages(directory, warm=True))
                self.assertLess(clock[0], 4)

    def test_handoff_stops_unused_network_work_without_removing_guest_mount(self):
        code = (f'import sys;sys.path.insert(0,{str(ROOT / "scripts")!r});import apple_ai_packages as p;'
                'p.fetch_one=lambda tool,directory,stop,direct,cache: stop.wait(3) and (directory.parent / tool).touch();'
                'p.serve(True, False)')
        process = subprocess.Popen([sys.executable, '-I', '-c', code], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True)
        try:
            staging = Path(json.loads(process.stdout.readline()))
            process.stdin.write('H')
            process.stdin.flush()
            timeout = time.monotonic() + 2.5
            while time.monotonic() < timeout and not (staging / 'codex').exists():
                time.sleep(0.02)
            self.assertTrue((staging / 'codex').exists())
            self.assertTrue((staging / 'packages').is_dir())
            self.assertIsNone(process.poll())
        finally:
            process.stdin.close()
            process.wait(timeout=3)
            process.stdout.close()
        self.assertFalse(staging.exists())

    def test_closing_parent_pipe_reclaims_private_directory_including_failed_downloads(self):
        # No network or timing-dependent registry behavior in the worker.
        code = (f'import sys;sys.path.insert(0,{str(ROOT / "scripts")!r});import apple_ai_packages as p;'
                'p.fetch_one=lambda *args: None;p.serve(True, False)')
        process = subprocess.Popen([sys.executable, '-I', '-c', code], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True)
        try:
            directory = Path(json.loads(process.stdout.readline())) / 'packages'
            self.assertEqual(directory.parent.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o755)
            process.stdin.close()
            self.assertEqual(process.wait(timeout=3), 0)
            self.assertFalse(directory.parent.parent.exists())
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
                process.wait()


@unittest.skipUnless(shutil.which('node') and shutil.which('npm'), 'requires Node and npm')
class NpmCacheTests(unittest.TestCase):
    @staticmethod
    def tarball(version):
        info = json.dumps(dict(name='example-seed', version=version)).encode()
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
            entry = tarfile.TarInfo('package/package.json')
            entry.size = len(info)
            archive.addfile(entry, io.BytesIO(info))
        return buffer.getvalue()

    def test_npm_reuses_matching_seed_and_downloads_when_latest_changes(self):
        bodies = {'1.0.0': self.tarball('1.0.0'), '1.0.1': self.tarball('1.0.1')}
        downloads = []
        version = '1.0.0'

        class Registry(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == '/example-seed':
                    manifest = dict(name='example-seed', version=version,
                                    dist=dict(tarball=base + version + '.tgz', integrity=sri(bodies[version])))
                    data = json.dumps({'name': 'example-seed', 'dist-tags': {'latest': version},
                                       'versions': {version: manifest}}).encode()
                elif self.path == '/1.0.1.tgz':
                    downloads.append(self.path)
                    data = bodies[version]
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json' if self.path == '/example-seed' else 'application/octet-stream')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(('127.0.0.1', 0), Registry) as server:
            base = f'http://127.0.0.1:{server.server_port}/'
            threading.Thread(target=server.serve_forever, daemon=True).start()
            root = Path(tmp)
            try:
                for version in bodies:
                    prefix = root / version
                    cache = prefix / 'npm-cache'
                    seed = root / 'fixture.tgz'
                    seed.write_bytes(bodies['1.0.0'])
                    env = dict(PATH=os.environ['PATH'], HOME=tmp, npm_config_cache=str(cache), npm_config_update_notifier='false')
                    subprocess.run(['node', str(ROOT / 'dockerfiles/claude-codex/seed-npm-package.cjs'), shutil.which('npm'),
                                    str(cache), str(seed), 'fixture'], env=env, cwd=tmp, check=True, capture_output=True)
                    subprocess.run(['npm', 'install', '--global', '--prefix', str(prefix), '--registry=' + base,
                                    '--no-audit', '--ignore-scripts', '--no-fund', 'example-seed@latest'],
                                   env=env, cwd=tmp, check=True, capture_output=True, timeout=25)
                    installed = next(prefix.rglob('example-seed/package.json'))
                    self.assertEqual(json.loads(installed.read_text())['version'], version)
                self.assertEqual(downloads, ['/1.0.1.tgz'])
            finally:
                server.shutdown()
