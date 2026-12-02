"""Install the identical upstream Kata kernel for a newly initialized Apple store."""
import contextlib
import fcntl
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from oci_registry import MANIFEST, Registry


RELEASE = 'https://github.com/kata-containers/kata-containers/releases/download/3.28.0/kata-static-3.28.0-arm64.tar.zst'
MEMBER = 'opt/kata/share/kata-containers/vmlinux-6.18.15-186'
KERNEL_SIZE = 16151040
KERNEL_SHA256 = '2fe4a58d2885d623bcb4d705900ac8c1d4f02371152da8126b3b00c8c47fc3a1'
MANIFEST_DIGEST = 'sha256:3f3b2e35602a3d2495e4e6fcfcb1241797d432b4afc69ce4e1b3e5db1578acdd'
LAYER_DIGEST = 'sha256:0db699081b97f3302ed55f7efd1ce981c92e50c268d496e49d8418ea121c65a9'
LAYER_SIZE = 15153901


def download_component(archive):
    registry = Registry('ghcr.io/kata-containers/cached-artefacts/kernel:3.28.0-aarch64')
    descriptor = dict(mediaType=MANIFEST, digest=MANIFEST_DIGEST, size=1269)
    manifest = registry.json('manifests', descriptor)
    matches = [layer for layer in manifest['layers'] if layer['digest'] == LAYER_DIGEST and layer['size'] == LAYER_SIZE
               and layer.get('annotations', {}).get('org.opencontainers.image.title') == 'kata-static-kernel.tar.zst']
    if len(matches) != 1:
        raise ValueError('Unexpected Kata kernel component manifest')
    with archive.open('xb') as out:
        registry.copy('blobs', matches[0], out, LAYER_SIZE)


def verify_kernel(path):
    with path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != KERNEL_SIZE:
            raise ValueError('Unexpected installed Kata kernel size')
        digest = hashlib.sha256(stream.read(KERNEL_SIZE + 1)).hexdigest()
    if digest != KERNEL_SHA256:
        raise ValueError('Installed kernel does not match the official Kata release')


def new_store(root):
    if not os.path.lexists(root):
        return True
    try:
        return (not root.is_symlink() and root.is_dir() and root.stat().st_uid == os.getuid()
                and not any(root.iterdir()))
    except OSError:
        return False


def store_path(app_root):
    if app_root:
        return Path(app_root).resolve()
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / 'Library/Application Support/com.apple.container'


def active_root(runtime):
    status = json.loads(runtime.call(['system', 'status', '--format', 'json'], capture=True).stdout)
    if status.get('status') != 'running' or not os.path.isabs(status.get('appRoot', '')):
        raise RuntimeError('Cannot identify the active Apple application root')
    return Path(status['appRoot']).resolve()


def finish(runtime, root, pending, archive):
    kernels = root / 'kernels'
    if kernels.is_symlink() or not kernels.is_dir():
        raise RuntimeError('Cannot identify the Apple kernel store')
    default = kernels / 'default.kernel-arm64'
    expected = kernels / Path(MEMBER).name
    if os.path.lexists(default):
        # Respect a custom default even if an earlier launcher was interrupted.
        if pending.read_text() == 'component' and default.resolve() == expected.resolve():
            verify_kernel(default)
        if not default.is_file():
            raise RuntimeError('Apple has an existing incomplete default kernel configuration')
        return
    remaining = list(kernels.iterdir())
    if remaining:
        # The server can be interrupted after copying the file and before
        # selecting it. Use a new name so Apple's no-force setter never overwrites it.
        if pending.read_text() == 'component' and remaining == [expected] and not expected.is_symlink() and expected.is_file():
            verify_kernel(expected)
            with tempfile.NamedTemporaryFile(dir='/tmp', prefix='recovered-vmlinux-') as recovered:
                shutil.copyfile(expected, recovered.name)
                if not os.path.lexists(default):
                    runtime.call(['system', 'kernel', 'set', '--binary', recovered.name])
                    verify_kernel(default)
            return
        raise RuntimeError('The new Apple store contains an unselected kernel. Select it with container system kernel set.')
    result = runtime.call(['system', 'property', 'list', '--format', 'json'], capture=True, check=False)
    try:
        settings = json.loads(result.stdout) if result.returncode == 0 else {}
        config = settings['kernel']
    except (KeyError, TypeError, ValueError):
        config = None
    compact = isinstance(config, dict) and config.get('url') == RELEASE and config.get('binaryPath') == MEMBER
    if compact:
        try:
            download_component(archive)
        except (OSError, HTTPException, ValueError, KeyError) as error:
            print(f'[runtime] Using the Apple recommended download after Kata component verification failed ({error}).',
                  file=sys.stderr)
            compact = False
    # Recheck after network I/O. Another program may have selected its own
    # kernel while our launcher was waiting for GitHub.
    if os.path.lexists(default):
        return
    if any(kernels.iterdir()):
        raise RuntimeError('The Apple kernel store changed during initial setup')
    if not compact:
        runtime.call(['system', 'kernel', 'set', '--recommended'])
        return
    pending.write_text('component')
    # Apple 1.0 tests the URL-encoded archive path for existence. Give it a
    # private ASCII path even when the cache or the caller's TMPDIR has spaces.
    with tempfile.TemporaryDirectory(dir='/tmp', prefix='dockerfiles-kernel-') as directory:
        local_archive = Path(directory) / 'component.tar.zst'
        local_archive.symlink_to(archive)
        runtime.call(['system', 'kernel', 'set', '--tar', str(local_archive), '--binary', MEMBER])
    verify_kernel(default)
    print(f'[runtime] Verified the official Kata kernel component ({LAYER_SIZE} bytes).', file=sys.stderr)
    vminit = settings.get('vminit')
    reference = vminit.get('image') if isinstance(vminit, dict) else None
    if isinstance(reference, str) and re.fullmatch(r'ghcr\.io/apple/containerization/vminit:[0-9]+(?:\.[0-9]+){2}', reference):
        return reference


@contextlib.contextmanager
def prefetch_init(runtime, root, reference):
    if active_root(runtime) != root:
        raise RuntimeError('The active Apple service uses a different application root')
    image = runtime.call(['image', 'inspect', reference], capture=True, check=False)
    if image.returncode == 0 or f'image not found: {reference}' not in image.stderr:
        yield
        return
    # The native pull uses the same registry, configuration and snapshot store as container run.
    process = subprocess.Popen([runtime.binary, 'image', 'pull', '--platform', 'linux/arm64', reference],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    try:
        yield
        try:
            status = process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            print('[runtime] Native VM init pull is still pending. Container run will retry.', file=sys.stderr)
            return
        if status:
            print('[runtime] Native VM init pull failed. Container run will retry.', file=sys.stderr)
        else:
            print('[runtime] Native VM init is ready for the prepared Apple guest.', file=sys.stderr)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def prepare(runtime, available, app_root, *, on_new_store=None):
    # Apple's default Application Support path is based on the login user's
    # home. An explicit --app-root is needed for isolated/custom stores.
    root = store_path(app_root)
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    directory = Path.home() / 'Library/Caches/dockerfiles/apple-first-boot' / key
    pending = directory / 'pending'
    if available and not pending.is_file():
        return False
    if not available and not new_store(root) and not directory.is_dir():
        return False
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError('The Apple startup cache must be private to the current user')
    with (directory / 'lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        running = runtime.call(['list', '--quiet'], capture=True, check=False, timeout=10).returncode == 0
        if not pending.is_file():
            if running:
                if active_root(runtime) != root.resolve():
                    raise RuntimeError('The active Apple service uses a different application root')
                return True
            if not new_store(root):
                return False
            pending.write_text('starting')
            if on_new_store is not None:
                on_new_store()
        if not running:
            opts = ['--app-root', str(app_root)] if app_root else []
            runtime.call(['system', 'start', *opts, '--disable-kernel-install'])
        if active_root(runtime) != root.resolve():
            raise RuntimeError('The active Apple service uses a different application root')
        archive = directory / 'component.tar.zst'
        archive.unlink(missing_ok=True)
        try:
            reference = finish(runtime, root, pending, archive)
            if reference:
                runtime.new_apple_init = (root.resolve(), reference)
            pending.unlink()
        finally:
            archive.unlink(missing_ok=True)
    return True
