"""Install the current official Linux package closure into a new user prefix."""
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib import request


REGISTRY = 'https://registry.npmjs.org'
SEEDS = Path('/run/dockerfiles-ai-packages')
PACKAGES = {'claude': '@anthropic-ai/claude-code', 'codex': '@openai/codex'}
PLATFORMS = {'linux-arm64', 'linux-x64', 'darwin-arm64', 'darwin-x64', 'win32-arm64', 'win32-x64'}
VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?')
MAX_METADATA = 1024**2


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def default_configuration(prefix):
    overrides = {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'npm_token', 'node_auth_token',
                 'node_options', 'node_extra_ca_certs', 'node_tls_reject_unauthorized', 'ssl_cert_file',
                 'ssl_cert_dir', 'prefix', 'node_path'}
    if any(value and (key.lower().startswith('npm_config_') or key.lower() in overrides)
           for key, value in os.environ.items()):
        return False
    return not any(os.path.lexists(path) for path in (
        Path.home() / '.npmrc', Path.cwd() / '.npmrc', prefix / 'etc/npmrc',
        Path('/etc/npmrc'), Path('/usr/local/etc/npmrc')))


def current_record(opener, name, version):
    with opener.open(f'{REGISTRY}/{name}/{version}', timeout=3) as response:
        raw = response.read(MAX_METADATA + 1)
    if len(raw) > MAX_METADATA:
        raise ValueError('Oversized registry metadata')
    record = json.loads(raw)
    actual = record['version']
    if (record['name'] != name or not isinstance(actual, str) or len(actual) > 100
            or not VERSION.fullmatch(actual) or (version != 'latest' and version != actual)):
        raise ValueError('Unexpected registry identity')
    expected_url = f"{REGISTRY}/{name}/-/{name.rsplit('/', 1)[-1]}-{actual}.tgz"
    if record['dist']['tarball'] != expected_url:
        raise ValueError('Unexpected distribution URL')
    return record


def closure(tool, opener):
    name = PACKAGES[tool]
    wrapper = current_record(opener, name, 'latest')
    version = wrapper['version']
    alias = name + '-linux-arm64'
    platforms = PLATFORMS | ({'linux-arm64-musl', 'linux-x64-musl'} if tool == 'claude' else set())
    expected = {name + '-' + platform: version if tool == 'claude' else f'npm:{name}@{version}-{platform}'
                for platform in platforms}
    binary = 'bin/claude.exe' if tool == 'claude' else 'bin/codex.js'
    scripts = wrapper.get('scripts', {})
    lifecycle = {event: scripts[event] for event in ('preinstall', 'install', 'postinstall') if event in scripts}
    reviewed = {'postinstall': 'node install.cjs'} if tool == 'claude' else {}
    if (wrapper.get('optionalDependencies') != expected or wrapper.get('bin') != {tool: binary}
            or lifecycle != reviewed or wrapper.get('gypfile')):
        raise ValueError('Unknown wrapper layout')
    native = current_record(opener, alias if tool == 'claude' else name,
                            version if tool == 'claude' else version + '-linux-arm64')
    if (native.get('os') != ['linux'] or native.get('cpu') != ['arm64']
            or native.get('libc', ['glibc']) != ['glibc'] or native.get('scripts')
            or native.get('gypfile') or native.get('optionalDependencies')):
        raise ValueError('Unknown native package')
    for record in (wrapper, native):
        if any(record.get(key) for key in ('dependencies', 'peerDependencies', 'bundleDependencies', 'bundledDependencies')):
            raise ValueError('Unknown package dependencies')
    return wrapper, native


def locked_entry(record, seed, limit):
    info = seed.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ValueError('Unexpected seed')
    digest = hashlib.sha512()
    with seed.open('rb') as source:
        for chunk in iter(lambda: source.read(1024**2), b''):
            digest.update(chunk)
    integrity = 'sha512-' + base64.b64encode(digest.digest()).decode('ascii')
    if integrity != record['dist']['integrity']:
        raise ValueError('Registry release changed or seed integrity mismatch')
    fields = ('name', 'version', 'bin', 'os', 'cpu', 'libc', 'optionalDependencies', 'engines')
    entry = {key: record[key] for key in fields if key in record}
    return dict(entry, resolved=seed.as_uri(), integrity=integrity)


def install_stage(tool, directory, seeds, wrapper, native):
    name = wrapper['name']
    module = 'node_modules/' + name
    alias = name + '-linux-arm64'
    project = {'name': 'dockerfiles-current-' + tool, 'version': '1.0.0', 'private': True,
               'dependencies': {name: wrapper['version']}}
    if tool == 'claude':
        project['allowScripts'] = {name: True}
    wrapped = locked_entry(wrapper, seeds / (tool + '-wrapper.tgz'), 2 * 1024**2)
    platform = locked_entry(native, seeds / (tool + '.tgz'), 384 * 1024**2)
    wrapped['hasInstallScript'] = tool == 'claude'
    platform['optional'] = True
    # npm can use the two exact manifests without loading its registry-wide
    # version catalogs or inflating local archives once just to read metadata.
    lock = {'lockfileVersion': 3, 'packages': {'': project, module: wrapped,
                                               module + '/node_modules/' + alias: platform}}
    (directory / 'package.json').write_text(json.dumps(project))
    (directory / 'package-lock.json').write_text(json.dumps(lock))
    args = ['npm', 'install', '--offline', '--prefix', str(directory), '--include=optional', '--no-audit', '--no-fund']
    if tool == 'codex':
        args.append('--ignore-scripts')
    with subprocess.Popen(args, cwd=directory, start_new_session=True,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            status = process.wait(timeout=60)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        if status:
            raise subprocess.CalledProcessError(status, args)
    package = directory / module
    # npm permits an optional dependency to fail. Require the genuine nested
    # package before exposing either executable.
    for path, record in ((package, wrapper), (package / 'node_modules' / alias, native)):
        installed = json.loads((path / 'package.json').read_bytes())
        if (installed['name'], installed['version']) != (record['name'], record['version']):
            raise ValueError('Installed package identity mismatch')
    return package


def new_destination(prefix, name, tool):
    scope = prefix / 'lib/node_modules' / name.split('/')[0]
    for directory in (prefix, prefix / 'lib', scope.parent, scope, prefix / 'bin'):
        if os.path.lexists(directory):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                return False
    # A populated global prefix may have its own hidden npm lockfile and
    # previously installed or independently requested platform packages.
    return not (scope.parent.exists() and any(scope.parent.iterdir())) and not os.path.lexists(prefix / 'bin' / tool)


def publish(package, prefix, wrapper, tool):
    destination = prefix / 'lib/node_modules' / wrapper['name']
    command = prefix / 'bin' / tool
    binary = (package / wrapper['bin'][tool]).resolve(strict=True)
    relative = binary.relative_to(package.resolve())
    link = package.parents[1] / '.bin' / tool
    if link.resolve(strict=True) != binary or not os.access(binary, os.X_OK):
        raise ValueError('Unexpected executable')
    destination.parent.mkdir(parents=True, exist_ok=True)
    command.parent.mkdir(exist_ok=True)
    # Reserve the name exclusively. Retain npm's executable, mode, complete
    # dependency tree and relative global bin layout on the same filesystem.
    destination.mkdir()
    try:
        package.rename(destination)
        try:
            command.symlink_to(os.path.relpath(destination / relative, command.parent))
        except OSError:
            destination.rename(package)
            raise
    except OSError:
        if destination.is_dir() and not any(destination.iterdir()):
            destination.rmdir()
        raise


@contextlib.contextmanager
def frozen_file(directory, name, limit):
    # Refuse links, devices and mutable files. Read through the validated fd.
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, dir_fd=directory), 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o222 or not 0 < info.st_size <= limit:
            raise ValueError('Invalid immutable npm prefix')
        yield source, info.st_size


def copy_exact(source, target, length, deadline):
    while length:
        if time.monotonic() >= deadline:
            raise TimeoutError('npm range handoff expired')
        block = source.read(min(length, 1024**2))
        if not block:
            raise ValueError('Incomplete npm range')
        target.write(block)
        length -= len(block)
    if source.read(1):
        raise ValueError('Oversized npm range')


def resume_archives(tool, bundle, destination, wrapper, native, opener):
    with contextlib.ExitStack() as files:
        directory = os.open(bundle, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        files.callback(os.close, directory)
        with frozen_file(directory, 'source.json', 4096) as (manifest, _):
            identity = json.load(manifest)
        if not isinstance(identity, dict):
            raise ValueError('Invalid npm prefix identity')
        total = identity.get('total')
        if type(total) is not int or not 0 < total <= 384 * 1024**2:
            raise ValueError('Invalid npm archive length')
        source, length = files.enter_context(frozen_file(directory, 'prefix', total))
        expected = {'total': total, 'prefix': length, 'version': wrapper['version'],
                    'url': native['dist']['tarball'], 'integrity': native['dist']['integrity'],
                    'wrapperIntegrity': wrapper['dist']['integrity']}
        if length >= total or type(identity.get('prefix')) is not int or identity != expected:
            raise ValueError('npm prefix does not match the current release')
        destination.mkdir()
        deadline = time.monotonic() + 30
        request_range = request.Request(native['dist']['tarball'], headers={
            'Range': f'bytes={length}-', 'Accept-Encoding': 'identity'})
        with opener.open(request_range, timeout=5) as response:
            if (response.status != 206 or response.geturl() != native['dist']['tarball']
                    or response.headers.get('Content-Range') != f'bytes {length}-{total-1}/{total}'
                    or response.headers.get('Content-Length') != str(total - length)
                    or response.headers.get('Content-Encoding', 'identity') != 'identity'):
                raise ValueError('Registry did not return the requested npm byte range')
            with (destination / (tool + '.tgz')).open('xb') as target:
                copy_exact(source, target, length, deadline)
                copy_exact(response, target, total - length, deadline)
    # The original host worker fetches the wrapper after verifying the native
    # archive. A partial native handoff therefore also needs the small wrapper.
    with opener.open(wrapper['dist']['tarball'], timeout=5) as response:
        if response.status != 200 or response.geturl() != wrapper['dist']['tarball']:
            raise ValueError('Unexpected npm wrapper response')
        data = response.read(2 * 1024**2 + 1)
        if not 0 < len(data) <= 2 * 1024**2:
            raise ValueError('Unexpected npm wrapper size')
        (destination / (tool + '-wrapper.tgz')).write_bytes(data)
    return length, total


def install(tool, prefix, seeds=SEEDS):
    if os.getuid() == 0 or not default_configuration(prefix) or not new_destination(prefix, PACKAGES[tool], tool):
        return False
    complete = (seeds / (tool + '.tgz')).is_file() and (seeds / (tool + '-wrapper.tgz')).is_file()
    if not complete and (not (seeds / (tool + '-resume')).is_dir()
                         or any(os.path.lexists(Path.home() / name) for name in ('.netrc', '.git-credentials'))
                         or any(k.lower() == 'npm_auth_token' and v for k, v in os.environ.items())):
        return False
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect())
    wrapper, native = closure(tool, opener)
    resumed = None
    prefix.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.dockerfiles-current-', dir=prefix) as tmp:
        if not complete:
            archives = Path(tmp) / 'archives'
            resumed = resume_archives(tool, seeds / (tool + '-resume'), archives, wrapper, native, opener)
            # A tag can move while the remainder downloads. Recheck before npm
            # validates the full SRI of both local archives and installs them.
            current_wrapper, current_native = closure(tool, opener)
            for before, after in ((wrapper, current_wrapper), (native, current_native)):
                if (before['version'], before['dist']['integrity']) != (after['version'], after['dist']['integrity']):
                    raise ValueError('npm release changed during range transfer')
            seeds = archives
        package = install_stage(tool, Path(tmp), seeds, wrapper, native)
        if not new_destination(prefix, wrapper['name'], tool):
            return False
        publish(package, prefix, wrapper, tool)
    if resumed:
        print(f'[ai] Reused {resumed[0]}/{resumed[1]} bytes from the verified {tool} transfer.', flush=True)
    return True


if __name__ == '__main__':
    from http.client import HTTPException
    try:
        tool, prefix = sys.argv[1:]
        if tool not in PACKAGES or not install(tool, Path(prefix)):
            sys.exit(1)
    except (OSError, ValueError, TypeError, KeyError, HTTPException, subprocess.SubprocessError):
        sys.exit(1)
    print(f'[ai] Installed verified current {tool} package closure.', flush=True)
