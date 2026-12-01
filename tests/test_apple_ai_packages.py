"""Verify public npm identity, staging bounds, cancellation and npm's own SRI cache lookup."""
import base64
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
            for name in ('https_proxy', 'NODE_AUTH_TOKEN', 'NPM_CONFIG_REGISTRY', 'npm_config_offline'):
                with patch.dict(os.environ, {name: 'fixture'}, clear=True), packages.prefetch() as pending:
                    self.assertEqual(pending.ready(), (None, None))
            (Path(tmp) / '.npmrc').touch()
            with patch.dict(os.environ, {}, clear=True), packages.prefetch() as pending:
                self.assertEqual(pending.ready(), (None, None))
            spawn.assert_not_called()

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

    def test_closing_parent_pipe_reclaims_private_directory_including_failed_downloads(self):
        # No network or timing-dependent registry behavior in the worker.
        code = (f'import sys;sys.path.insert(0,{str(ROOT / "scripts")!r});import apple_ai_packages as p;'
                'p.fetch_one=lambda tool,directory: None;p.serve(True, False)')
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
