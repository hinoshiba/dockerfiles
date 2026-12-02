"""Verify the direct Linux npm installation's registry, filesystem, and lifecycle boundaries."""
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('install_current_ai', ROOT / 'dockerfiles/claude-codex/install-current-ai.py')
direct = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(direct)


def digest(data):
    return 'sha512-' + base64.b64encode(hashlib.sha512(data).digest()).decode()


def records(tool):
    name = direct.PACKAGES[tool]
    version = '1.2.3'
    alias = name + '-linux-arm64'
    expected = {name + '-' + arch: version if tool == 'claude' else 'npm:' + name + '@' + version + '-' + arch
                for arch in direct.PLATFORMS | ({'linux-arm64-musl', 'linux-x64-musl'} if tool == 'claude' else set())}

    def record(package, release):
        return {'name': package, 'version': release,
                'dist': {'integrity': digest(b'fixture'),
                         'tarball': f"{direct.REGISTRY}/{package}/-/{package.split('/')[-1]}-{release}.tgz"}}

    wrapper = record(name, version)
    wrapper.update(bin={tool: 'bin/claude.exe' if tool == 'claude' else 'bin/codex.js'}, optionalDependencies=expected)
    if tool == 'claude':
        wrapper['scripts'] = {'postinstall': 'node install.cjs'}
    native = record(alias if tool == 'claude' else name, version if tool == 'claude' else version + '-linux-arm64')
    native.update(os=['linux'], cpu=['arm64'])
    return wrapper, native


class Registry:
    def __init__(self, wrapper, native):
        self.records = {f"{direct.REGISTRY}/{wrapper['name']}/latest": wrapper,
                        f"{direct.REGISTRY}/{native['name']}/{native['version']}": native}

    def open(self, url, timeout):
        return io.BytesIO(json.dumps(self.records[url]).encode())


class CurrentPackageTests(unittest.TestCase):
    def test_current_dist_tag_platform_alias_and_declared_dependency_closure(self):
        for tool in ('claude', 'codex'):
            wrapper, native = records(tool)
            self.assertEqual(direct.closure(tool, Registry(wrapper, native)), (wrapper, native))
        for change in ('registry', 'alias', 'new-dependency', 'version', 'lifecycle', 'wrapper-lifecycle', 'executable', 'gyp', 'platform'):
            with self.subTest(change=change):
                wrapper, native = records('codex')
                if change == 'registry':
                    native['dist']['tarball'] = 'https://example.invalid/file'
                elif change == 'alias':
                    wrapper['optionalDependencies']['@openai/codex-linux-arm64'] = 'latest'
                elif change == 'new-dependency':
                    wrapper['dependencies'] = {'other-package': '1'}
                elif change == 'version':
                    native['version'] = 'other'
                elif change == 'wrapper-lifecycle':
                    wrapper['scripts'] = {'preinstall': 'echo changed'}
                elif change == 'executable':
                    wrapper['bin'] = {'codex': '../different-bin'}
                elif change == 'gyp':
                    wrapper['gypfile'] = True
                elif change == 'lifecycle':
                    native['scripts'] = {'install': 'echo unexpected'}
                elif change == 'platform':
                    native['libc'] = ['musl']
                with self.assertRaises((KeyError, ValueError)):
                    direct.closure('codex', Registry(wrapper, native))

    def test_drift_corrupt_missing_or_symlinked_payload_never_runs_npm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seeds, stage = root / 'seeds', root / 'stage'
            seeds.mkdir()
            stage.mkdir()
            for name in ('codex.tgz', 'codex-wrapper.tgz'):
                (seeds / name).write_bytes(b'fixture')
            for fault in ('tag-drift', 'bad-native', 'symlink', 'missing'):
                with self.subTest(fault=fault), patch.object(direct.subprocess, 'Popen') as npm:
                    wrapper, native = records('codex')
                    payload = seeds / 'codex.tgz'
                    if fault == 'tag-drift':
                        wrapper['dist']['integrity'] = digest(b'new version')
                    elif fault == 'bad-native':
                        native['dist']['integrity'] = digest(b'other bytes')
                    else:
                        payload.unlink()
                        if fault == 'symlink':
                            payload.symlink_to(seeds / 'codex-wrapper.tgz')
                    with self.assertRaises((OSError, ValueError)):
                        direct.install_stage('codex', stage, seeds, wrapper, native)
                    npm.assert_not_called()
                    self.assertEqual(list(stage.iterdir()), [])

    def test_custom_configuration_and_existing_owned_paths_keep_normal_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            for setting in ('NPM_CONFIG_BEFORE', 'HTTP_PROXY', 'https_proxy', 'ALL_PROXY', 'NODE_AUTH_TOKEN', 'NODE_OPTIONS'):
                environment = {setting: 'custom', 'DOCKERFILES_AI_DEFAULT_RESOLVER': '1'}
                with patch.dict(os.environ, environment, clear=True), patch.object(os, 'getuid', return_value=501), \
                        patch.object(direct.request, 'build_opener') as client:
                    self.assertFalse(direct.install('codex', prefix))
                    client.assert_not_called()
            with patch.dict(os.environ, {}, clear=True), patch.object(Path, 'home', return_value=prefix):
                (prefix / '.npmrc').touch()
                self.assertFalse(direct.default_configuration(prefix))
                (prefix / '.npmrc').unlink()
                (prefix / 'etc').mkdir()
                (prefix / 'etc/npmrc').touch()
                self.assertFalse(direct.default_configuration(prefix))
            for name in ('bin/codex', 'lib/node_modules/@openai/codex', 'lib/node_modules/@openai/codex-linux-arm64'):
                target = prefix / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to('missing')
                self.assertFalse(direct.new_destination(prefix, '@openai/codex', 'codex'))
                target.unlink()

    def test_shell_requires_both_markers_and_keeps_normal_npm_on_direct_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'claude.tgz').touch()
            (root / 'claude-wrapper.tgz').touch()
            (root / 'prefix/bin').mkdir(parents=True)
            executable = root / 'prefix/bin/claude'
            executable.touch()
            executable.chmod(0o755)
            script = (ROOT / 'dockerfiles/claude-codex/install-latest-ai.sh').read_text()
            launcher = root / 'installer'
            launcher.write_text(script.replace('/run/dockerfiles-ai-packages', tmp))
            for name, code in [('id', 'echo 501'), ('python3', 'echo direct >> "$HOME/log"; exit "$DIRECT_STATUS"'),
                               ('node', 'echo import >> "$HOME/log"'), ('npm', 'echo "$1" >> "$HOME/log"; echo /tmp')]:
                path = root / name
                capture = '' if name == 'id' else 'echo "${RES_OPTIONS-unset}" >> "$HOME/resolver"\n'
                path.write_text('#!/bin/sh\n' + capture + code + '\n')
                path.chmod(0o755)
            for packages, capability, status, expected in [
                    ('0', '1', '0', ['install']), ('1', '', '0', ['config', 'import', 'install']),
                    ('1', '1', '0', ['direct']), ('1', '1', '1', ['direct', 'config', 'import', 'install'])]:
                for managed, options in (('', None), ('1', None), ('1', ''), ('1', 'rotate timeout:2')):
                    with self.subTest(packages=packages, capability=capability, status=status, options=options,
                                      managed=managed):
                        (root / 'log').write_bytes(b'')
                        (root / 'resolver').write_bytes(b'')
                        env = dict(PATH=tmp + os.pathsep + os.defpath, HOME=tmp, DIRECT_STATUS=status,
                                   DOCKERFILES_AI_PACKAGE_SEEDS=packages, DOCKERFILES_AI_DIRECT_SEEDS=capability,
                                   DOCKERFILES_AI_DEFAULT_RESOLVER=managed)
                        if options is not None:
                            env['RES_OPTIONS'] = options
                        subprocess.run(['bash', str(launcher), 'claude', str(root / 'prefix')], env=env,
                                       check=True, capture_output=True)
                        self.assertEqual((root / 'log').read_text().splitlines(), expected)
                        direct_options = 'single-request-reopen' + (' timeout:1 attempts:5' if managed else '')
                        defaults = [direct_options if step == 'direct' else 'unset' for step in expected]
                        resolver = [options] * len(expected) if options is not None else defaults
                        self.assertEqual((root / 'resolver').read_text().splitlines(), resolver)

    def test_bin_created_by_another_caller_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            stage = prefix / 'private-stage'
            module = stage / 'node_modules/@openai/codex'
            (module / 'bin').mkdir(parents=True)
            binary = module / 'bin/codex.js'
            binary.write_bytes(b'fixture')
            binary.chmod(0o755)
            npm_bin = stage / 'node_modules/.bin/codex'
            npm_bin.parent.mkdir()
            npm_bin.symlink_to(binary)
            (prefix / 'bin').mkdir()
            (prefix / 'bin/codex').write_text('keep')
            with self.assertRaises(FileExistsError):
                direct.publish(module, prefix, records('codex')[0], 'codex')
            self.assertEqual((prefix / 'bin/codex').read_text(), 'keep')
            self.assertTrue(module.exists())
            self.assertFalse((prefix / 'lib/node_modules/@openai/codex').exists())


def write_package(path, record, files):
    files = dict(files, **{'package.json': json.dumps({k: v for k, v in record.items() if k != 'dist'})})
    with tarfile.open(path, 'w:gz') as archive:
        for name, contents in files.items():
            payload = contents.encode()
            entry = tarfile.TarInfo('package/' + name)
            entry.size = len(payload)
            entry.mode = 0o755
            archive.addfile(entry, io.BytesIO(payload))
    record['dist']['integrity'] = digest(path.read_bytes())


@unittest.skipUnless(shutil.which('npm') and shutil.which('node'), 'requires npm and Node')
class OfflineNpmTests(unittest.TestCase):
    def test_real_offline_install_scoped_alias_lifecycle_global_bin_and_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'HOME': tmp, 'npm_config_cache': tmp + '/cache',
                                                                         'npm_config_registry': 'http://127.0.0.1:1'}):
            prefix = Path(tmp).resolve()
            seeds = prefix / 'seeds'
            seeds.mkdir()
            for tool in ('claude', 'codex'):
                with self.subTest(tool=tool):
                    wrapper, native = records(tool)
                    # This fixture runs on both OSes and uses no platform executable.
                    native.pop('cpu')
                    native.pop('os')
                    name = wrapper['name']
                    alias = name + '-linux-arm64'
                    script = f"console.log(require('{alias}/package.json').version)"
                    post = f"require('{alias}/package.json');require('fs').writeFileSync('lifecycle', 'ran')"
                    wrapper['scripts'] = {'postinstall': 'node post.cjs'}
                    write_package(seeds / (tool + '-wrapper.tgz'), wrapper,
                                  {'post.cjs': post, wrapper['bin'][tool]: '#!/usr/bin/env node\n' + script})
                    write_package(seeds / (tool + '.tgz'), native, {'extra-resource.txt': 'preserved'})
                    with tempfile.TemporaryDirectory(dir=prefix) as tmpstage:
                        package = direct.install_stage(tool, Path(tmpstage), seeds, wrapper, native)
                        direct.publish(package, prefix, wrapper, tool)
                    module = prefix / 'lib/node_modules' / name
                    self.assertEqual((module / 'lifecycle').exists(), tool == 'claude')
                    self.assertTrue((module / 'node_modules' / alias / 'extra-resource.txt').is_file())
                    self.assertEqual(subprocess.check_output([prefix / 'bin' / tool], text=True).strip(), native['version'])
                    subprocess.run(['npm', 'uninstall', '--global', '--prefix', str(prefix), '--offline', '--no-audit',
                                    '--ignore-scripts', name], check=True, stdout=subprocess.DEVNULL)
                    self.assertFalse(module.exists())
                    self.assertFalse(os.path.lexists(prefix / 'bin' / tool))
                    self.assertFalse((prefix / 'lib/node_modules' / alias).exists())
