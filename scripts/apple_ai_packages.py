"""Stage public AI package and plugin downloads while a prepared guest is delivered."""
import base64
import contextlib
from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request


REGISTRY = 'https://registry.npmjs.org'
TOOLS = {'claude': '@anthropic-ai/claude-code', 'codex': '@openai/codex'}
MAX_TARBALL = 384 * 1024**2
MAX_WRAPPER = 2 * 1024**2
METADATA_LIMIT = 1024**2
# The public guest reached its installer 0.86–0.96s after native run. Let
# atomically completed files arrive during VM boot, while bounding launch delay.
READY_GRACE = 3.0
VM_HEAD_START = 0.6
PROGRESS_INTERVAL = 0.5
STATES = {'metadata', 'transfer', 'verified', 'timeout', 'cancelled', 'network-or-io',
          'invalid-metadata', 'invalid-transfer', 'invalid-integrity'}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def content_length(source, limit):
    length = source.headers.get('Content-Length')
    expected = None
    if length is not None:
        if not length.isascii() or not length.isdecimal() or len(length) > 12 or int(length) > limit:
            raise ValueError('Unexpected npm content length')
        expected = int(length)
    return expected


def chunks(source, limit, deadline, cancelled=None):
    expected = content_length(source, limit)
    size = 0
    while True:
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError('Package handoff completed')
        if time.monotonic() >= deadline:
            raise TimeoutError('npm staging exceeded its time budget')
        chunk = source.read1(min(1024**2, limit - size + 1))
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise ValueError('Oversized npm response')
        yield chunk
    if expected is not None and size != expected:
        raise ValueError('Incomplete npm response')


def metadata(open_url, package, version, deadline, cancelled):
    if cancelled is not None and cancelled.is_set():
        raise InterruptedError('Package handoff completed')
    with open_url(f'{REGISTRY}/{package}/{version}', timeout=10) as source:
        raw = b''.join(chunks(source, METADATA_LIMIT, deadline, cancelled))
    record = json.loads(raw)
    if record['name'] != package or (version != 'latest' and record['version'] != version):
        raise ValueError('Unexpected npm package or version')
    return record


def tarball(record):
    package, version = record['name'], record['version']
    url = f"{REGISTRY}/{package}/-/{package.split('/')[-1]}-{version}.tgz"
    integrity = record['dist']['integrity']
    if record['dist']['tarball'] != url or not isinstance(integrity, str) or not integrity.startswith('sha512-'):
        raise ValueError('Unexpected npm distribution')
    digest = base64.b64decode(integrity[7:], validate=True)
    if len(digest) != 64:
        raise ValueError('Unexpected npm integrity length')
    return url, digest


def distribution(tool, open_url, deadline, cancelled):
    package = TOOLS[tool]
    main = metadata(open_url, package, 'latest', deadline, cancelled)
    version = main['version']
    if (not isinstance(version, str) or len(version) > 100
            or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?', version)):
        raise ValueError('Unexpected npm release version')
    native = package + '-linux-arm64'
    pin = main['optionalDependencies'][native]
    if tool == 'codex':
        native = package
        version += '-linux-arm64'
        expected = 'npm:' + native + '@' + version
    else:
        expected = version
    if pin != expected:
        raise ValueError('Unexpected npm platform dependency')
    record = metadata(open_url, native, version, deadline, cancelled)
    if record['os'] != ['linux'] or record['cpu'] != ['arm64'] or record.get('libc', ['glibc']) != ['glibc']:
        raise ValueError('Unexpected npm platform')
    return tarball(record), main


def write_state(directory, tool, state, started, length=0, received=0, rate=0):
    # Both the worker receipt and the partial payload stay outside the mount.
    path = directory.parent / (tool + '.json')
    with contextlib.suppress(OSError):
        temporary = path.with_suffix('.new')
        temporary.write_text(json.dumps([state, started, time.monotonic(), length, received, rate]))
        temporary.replace(path)


def download(tool, directory, open_url, cancelled=None):
    started = time.monotonic()
    deadline = started + 30
    state = 'metadata'
    length = 0
    write_state(directory, tool, state, started)
    # Only a completed, verified file becomes visible under the guest's fixed name.
    partial = directory.parent / (tool + '.partial')
    size = 0
    checksum = hashlib.sha512()
    try:
        (url, digest), wrapper = distribution(tool, open_url, deadline, cancelled)
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError('Package handoff completed')
        state = 'transfer'
        write_state(directory, tool, state, started)
        with open_url(url, timeout=10) as source, partial.open('xb') as target:
            length = content_length(source, MAX_TARBALL) or 0
            write_state(directory, tool, state, started, length)
            sampled_at, sampled_bytes = time.monotonic(), 0
            for chunk in chunks(source, MAX_TARBALL, deadline, cancelled):
                size += len(chunk)
                checksum.update(chunk)
                target.write(chunk)
                now = time.monotonic()
                if sampled_bytes == 0 or now - sampled_at >= PROGRESS_INTERVAL:
                    # The launcher samples the file size in another process.
                    # Publish the first write even on filesystems with large I/O buffers.
                    target.flush()
                    elapsed = now - sampled_at
                    rate = (size - sampled_bytes) / elapsed if elapsed > 0 else 0
                    write_state(directory, tool, state, started, length, size, rate)
                    sampled_at, sampled_bytes = now, size
        state = 'integrity'
        if size == 0 or checksum.digest() != digest:
            raise ValueError('npm tarball integrity mismatch')
        partial.chmod(0o444)
        partial.rename(directory / (tool + '.tgz'))
        write_state(directory, tool, 'verified', started, length, size)
        return wrapper
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, InterruptedError):
            state = 'cancelled'
        elif isinstance(exc, TimeoutError):
            state = 'timeout'
        elif isinstance(exc, (OSError, HTTPException)):
            state = 'network-or-io'
        else:
            state = 'invalid-' + state
        write_state(directory, tool, state, started, length, size)
        raise
    finally:
        partial.unlink(missing_ok=True)


def download_wrapper(tool, directory, record, open_url, cancelled):
    if cancelled.is_set():
        return
    url, digest = tarball(record)
    deadline = time.monotonic() + 5
    with open_url(url, timeout=5) as source:
        body = b''.join(chunks(source, MAX_WRAPPER, deadline, cancelled))
    if not body or hashlib.sha512(body).digest() != digest:
        raise ValueError('npm wrapper integrity mismatch')
    # The native seed remains independently usable if this small download fails.
    with tempfile.NamedTemporaryFile(dir=directory.parent) as staged:
        staged.write(body)
        staged.flush()
        os.fchmod(staged.fileno(), 0o444)
        os.link(staged.name, directory / (tool + '-wrapper.tgz'))


def fetch_one(tool, directory, cancelled, direct=False):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        wrapper = download(tool, directory, opener.open, cancelled)
        if direct:
            download_wrapper(tool, directory, wrapper, opener.open, cancelled)
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        # The guest still resolves @latest and installs normally on a miss.
        pass


def serve(packages, plugins, direct=False):
    # Closing the launcher's pipe also releases this staging tree after SIGKILL.
    with tempfile.TemporaryDirectory(prefix='dockerfiles-ai-seeds-') as tmp:
        os.environ['HOME'] = tmp
        staging = Path(tmp) / 'staging'
        staging.mkdir()
        for name, enabled in (('packages', packages), ('plugins', plugins)):
            if enabled:
                directory = staging / name
                directory.mkdir()
                directory.chmod(0o755)
        print(json.dumps(str(staging)), flush=True)
        cancelled = threading.Event()
        stop_packages = threading.Event()
        plugin_thread = None
        try:
            if packages:
                for tool in TOOLS:
                    threading.Thread(target=fetch_one, args=(tool, staging / 'packages', stop_packages, direct),
                                     daemon=True).start()
            if plugins:
                from apple_ai_plugins import prepare
                plugin_thread = threading.Thread(target=prepare, args=(staging / 'plugins', cancelled), daemon=True)
                plugin_thread.start()
            if sys.stdin.buffer.read(1) == b'H':
                # The guest tests each fixed name once during startup. Avoid a
                # second long-running host transfer alongside its npm fallback.
                timer = threading.Timer(1.0, stop_packages.set)
                timer.daemon = True
                timer.start()
                sys.stdin.buffer.read(1)
        finally:
            stop_packages.set()
            cancelled.set()
            if plugin_thread:
                plugin_thread.join(1.5)
            # A download finishing after cleanup starts cannot publish a new file.
            staging.rename(Path(tmp) / 'closed')


def custom_network():
    keys = {name.lower() for name, value in os.environ.items() if value}
    overrides = {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'npm_token', 'node_auth_token',
                 'ssl_cert_file', 'ssl_cert_dir', 'node_extra_ca_certs', 'node_tls_reject_unauthorized'}
    config_dirs = [Path.home(), Path.cwd(), Path(os.environ.get('DF_WORK_DIR') or '.')]
    return (bool(keys & overrides) or any(name.startswith('npm_config_') for name in keys)
            or any(os.path.lexists(path / '.npmrc') for path in config_dirs))


def system_proxy():
    if sys.platform != 'darwin':
        return False
    # urllib reports static system proxies but does not support macOS PAC.
    try:
        result = subprocess.run(['/usr/sbin/scutil', '--proxy'], capture_output=True,
                                text=True, check=True, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return True
    return re.search(r'^\s*(HTTP|HTTPS|SOCKS|ProxyAutoConfig|ProxyAutoDiscovery)Enable\s*:\s*1\s*$',
                     result.stdout, re.MULTILINE) is not None


@dataclass
class Progress:
    state: str
    received: int = 0
    total: int = 0
    seconds: float = 0.0
    eta: float = float('inf')


def progress(directory, tool, now):
    record = directory.parent / (tool + '.json')
    try:
        with record.open('rb') as source:
            state, started, changed, total, received, rate = json.loads(source.read(512))
        if state not in STATES or not all(isinstance(value, (int, float))
                                          for value in (started, changed, total, received, rate)):
            raise ValueError('Invalid seed progress')
    except (OSError, ValueError, TypeError):
        state, started, changed, total, received, rate = 'pending', now, now, 0, 0, 0
    final = directory / (tool + '.tgz')
    try:
        published = final.lstat()
        if stat.S_ISREG(published.st_mode):
            return Progress('verified', published.st_size, total, max(0, changed - started))
    except OSError:
        pass
    seconds = max(0, now - started)
    if state == 'verified':
        return Progress('pending', seconds=seconds)
    if state != 'transfer':
        if state not in ('metadata', 'pending'):
            seconds = max(0, changed - started)
        return Progress(state, received, total, seconds)
    try:
        partial = (directory.parent / (tool + '.partial')).stat()
    except OSError:
        return Progress(state, received, total, seconds)
    received = partial.st_size
    eta = float('inf')
    if 0 < received <= total and now - changed <= 2 * PROGRESS_INTERVAL:
        if rate <= 0 and now > changed:
            rate = received / (now - changed)
        if rate > 0:
            eta = (total - received) / rate
    return Progress(state, received, total, seconds, eta)


def ready_packages(directory):
    started = time.monotonic()
    while True:
        now = time.monotonic()
        tools = {tool: progress(directory, tool, now) for tool in TOOLS}
        remaining = max(0, started + READY_GRACE - now)
        # Only spend startup time on known-length, moving, near-complete
        # transfers. Both packages share one deadline.
        near_completion = any(VM_HEAD_START < item.eta <= remaining + VM_HEAD_START for item in tools.values())
        if not near_completion or not remaining:
            break
        time.sleep(min(0.1, remaining))
    summary = ', '.join(f'{name}={item.state}({item.received}/{item.total}B,{item.seconds:.1f}s)'
                        for name, item in tools.items())
    print(f'[runtime] npm seed handoff ({now - started:.1f}s): {summary}', file=sys.stderr)
    verified = [name for name, item in tools.items() if item.state == 'verified']
    if verified:
        print('[runtime] Verified npm package seeds: ' + ', '.join(verified), file=sys.stderr)
    return bool(verified or any(item.state == 'transfer' and item.received for item in tools.values()))


class Pending:
    def __init__(self, process):
        self.process = process
        self.seeds = None

    def close(self):
        if self.process is None:
            return
        with contextlib.suppress(BrokenPipeError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()
        self.process = None
        self.seeds = None

    def staging_directory(self):
        try:
            if self.process and select.select([self.process.stdout], [], [], 1)[0]:
                line = self.process.stdout.readline(32768)
                if line.endswith('\n'):
                    return Path(json.loads(line))
        except (OSError, ValueError, TypeError):
            pass
        return None

    def ready(self):
        if self.seeds is not None:
            return self.seeds
        packages = plugins = None
        staging = self.staging_directory()
        if staging is not None:
            directory = staging / 'packages'
            if directory.is_dir():
                if ready_packages(directory):
                    packages = directory
                with contextlib.suppress(BrokenPipeError):
                    self.process.stdin.write('H')
                    self.process.stdin.flush()
            directory = staging / 'plugins'
            names = [name for name in ('openai', 'official', 'ecc') if (directory / (name + '.git')).is_dir()]
            if names:
                print('[runtime] Prepared plugin sources: ' + ', '.join(names), file=sys.stderr)
                plugins = directory
        if packages is None and plugins is None:
            self.close()
        self.seeds = packages, plugins
        return self.seeds


def staging_space(packages, plugins, cache, rootfs_bytes, *, direct=False):
    # Keep the prepared disk's existing 512 MiB safety margin even on APFS
    # when its immutable template and private downloads share a volume.
    needed = 512 * 1024**2
    if packages:
        needed += len(TOOLS) * MAX_TARBALL
        if direct:
            needed += len(TOOLS) * MAX_WRAPPER
    if plugins:
        needed += 256 * 1024**2
    try:
        temporary = Path(tempfile.gettempdir())
        if cache is not None and cache.stat().st_dev == temporary.stat().st_dev:
            needed += rootfs_bytes
        return shutil.disk_usage(temporary).free >= needed
    except OSError:
        return False


@contextlib.contextmanager
def prefetch(packages=True, plugins=False, *, cache=None, rootfs_bytes=0, direct=False):
    if plugins:
        from apple_ai_plugins import custom_network as custom_git_network
        plugins = not custom_git_network()
    packages = packages and not custom_network()
    process = None
    if (packages or plugins) and not system_proxy() and staging_space(packages, plugins, cache, rootfs_bytes, direct=direct):
        command = [sys.executable, '-I', str(Path(__file__).resolve())]
        if packages:
            command.append('packages')
            if direct:
                command.append('direct')
        if plugins:
            command.append('plugins')
        with contextlib.suppress(OSError):
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, text=True, start_new_session=True,
                                       env={'PATH': os.defpath, 'TMPDIR': tempfile.gettempdir()})
    pending = Pending(process)
    try:
        yield pending
    finally:
        pending.close()


if __name__ == '__main__':
    # Isolated Python omits the script directory, including our sibling worker.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    serve('packages' in sys.argv[1:], 'plugins' in sys.argv[1:], 'direct' in sys.argv[1:])
