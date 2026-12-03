"""Install the identical upstream Kata kernel for a newly initialized Apple store."""
import contextlib
from dataclasses import dataclass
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

from container_runtime import apple_service_root
from oci_registry import MANIFEST, Registry


@dataclass(frozen=True)
class KernelComponent:
    version: str
    package: str
    member: str
    release_digest: str
    kernel_size: int
    kernel_sha256: str
    manifest_size: int
    manifest_digest: str
    layer_size: int
    layer_digest: str

    @property
    def release_url(self):
        base = 'https://github.com/kata-containers/kata-containers/releases/download'
        return f'{base}/{self.version}/kata-static-{self.version}-arm64.tar.zst'

    def matches(self, config):
        if not isinstance(config, dict):
            return False
        if config.get('url') != self.release_url or config.get('binaryPath') != self.member:
            return False
        # Apple 1.0 did not report a release digest for the 3.28.0 recommendation.
        return config.get('digest') == self.release_digest or (self.version == '3.28.0' and 'digest' not in config)


COMPONENTS = (
    KernelComponent(
        version='3.28.0', package='kernel', member='opt/kata/share/kata-containers/vmlinux-6.18.15-186',
        release_digest='sha256:f63d54507d1f18635d94475077e4c2330de4d8e05cedf25f7c38f063b0e66a91',
        kernel_size=16151040, kernel_sha256='2fe4a58d2885d623bcb4d705900ac8c1d4f02371152da8126b3b00c8c47fc3a1',
        manifest_size=1269, manifest_digest='sha256:3f3b2e35602a3d2495e4e6fcfcb1241797d432b4afc69ce4e1b3e5db1578acdd',
        layer_size=15153901, layer_digest='sha256:0db699081b97f3302ed55f7efd1ce981c92e50c268d496e49d8418ea121c65a9',
    ),
    KernelComponent(
        version='4.3.1', package='kernel-debug', member='opt/kata/share/kata-containers/vmlinux-6.18.56-208-debug',
        release_digest='sha256:2c5bf7cde334ad5307d482f45cceda496f91c9b6b96f5278c47f4f4eac1bbae6',
        kernel_size=30564864, kernel_sha256='98a1005f8cc395e99b85775b9dce2b239190520b102bf549f4225104dcd7f511',
        manifest_size=1293, manifest_digest='sha256:12523f217504a08231071ad0f802d3ea7acdc476d7f8364b2faffef6886be69d',
        layer_size=22315303, layer_digest='sha256:82c14e5cd2187747cd3ad53b5e079010f06e9f480342a9103a6cef0029719bb0',
    ),
)


def download_component(archive, component):
    registry = Registry(f'ghcr.io/kata-containers/cached-artefacts/{component.package}:{component.version}-aarch64')
    descriptor = dict(mediaType=MANIFEST, digest=component.manifest_digest, size=component.manifest_size)
    manifest = registry.json('manifests', descriptor)
    title = f'kata-static-{component.package}.tar.zst'
    matches = [layer for layer in manifest['layers']
               if layer['digest'] == component.layer_digest and layer['size'] == component.layer_size
               and layer.get('annotations', {}).get('org.opencontainers.image.title') == title]
    if len(matches) != 1:
        raise ValueError('Unexpected Kata kernel component manifest')
    with archive.open('xb') as out:
        registry.copy('blobs', matches[0], out, component.layer_size)


def verify_kernel(path, component):
    with path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != component.kernel_size:
            raise ValueError('Unexpected installed Kata kernel size')
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    if digest.hexdigest() != component.kernel_sha256:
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
    root = apple_service_root(status)
    if root is None:
        raise RuntimeError('Cannot identify the active Apple application root')
    return root


def finish(runtime, root, pending, archive, *, on_new_store=None):
    kernels = root / 'kernels'
    if kernels.is_symlink() or not kernels.is_dir():
        raise RuntimeError('Cannot identify the Apple kernel store')
    default = kernels / 'default.kernel-arm64'
    marker, separator, recovered_name = pending.read_text().partition('\n')
    if marker == 'component':
        marker = 'component:3.28.0'  # Resume a download started by an older launcher.
    previous = next((profile for profile in COMPONENTS if marker == 'component:' + profile.version), None)
    if separator and (not previous or not re.fullmatch(r'recovered-vmlinux-[A-Za-z0-9_-]+', recovered_name)):
        raise RuntimeError('Invalid Apple kernel recovery record')
    expected = kernels / Path(previous.member).name if previous else None
    if os.path.lexists(default):
        # Respect a custom default even if an earlier launcher was interrupted.
        if previous:
            selected = default.resolve()
            if selected == expected.resolve() or (recovered_name and selected == (kernels / recovered_name).resolve()):
                verify_kernel(default, previous)
        if not default.is_file():
            raise RuntimeError('Apple has an existing incomplete default kernel configuration')
        return
    remaining = list(kernels.iterdir())
    if remaining:
        # The server can be interrupted after copying the file and before
        # selecting it. Use a new name so Apple's no-force setter never overwrites it.
        if previous and remaining == [expected] and not expected.is_symlink() and expected.is_file():
            verify_kernel(expected, previous)
            with tempfile.NamedTemporaryFile(dir='/tmp', prefix='recovered-vmlinux-') as recovered:
                shutil.copyfile(expected, recovered.name)
                if not os.path.lexists(default):
                    # The native service keeps this basename when it selects its copy.
                    updated = pending.with_name('pending.next')
                    updated.write_text(f'component:{previous.version}\n{Path(recovered.name).name}')
                    updated.replace(pending)
                    runtime.call(['system', 'kernel', 'set', '--binary', recovered.name])
                    verify_kernel(default, previous)
            return
        raise RuntimeError('The new Apple store contains an unselected kernel. Select it with container system kernel set.')
    result = runtime.call(['system', 'property', 'list', '--format', 'json'], capture=True, check=False)
    settings = {}
    try:
        settings = json.loads(result.stdout) if result.returncode == 0 else {}
        config = settings['kernel']
    except (KeyError, TypeError, ValueError):
        config = None
    if on_new_store is not None:
        on_new_store(settings if isinstance(settings, dict) else {})
    component = next((profile for profile in COMPONENTS if profile.matches(config)), None)
    if component:
        try:
            download_component(archive, component)
        except (OSError, HTTPException, ValueError, KeyError) as error:
            print(f'[runtime] Using the Apple recommended download after Kata component verification failed ({error}).',
                  file=sys.stderr)
            component = None
    # Recheck after network I/O. Another program may have selected its own
    # kernel while our launcher was waiting for GitHub.
    if os.path.lexists(default):
        return
    if any(kernels.iterdir()):
        raise RuntimeError('The Apple kernel store changed during initial setup')
    if not component:
        runtime.call(['system', 'kernel', 'set', '--recommended'])
        return
    pending.write_text('component:' + component.version)
    # Apple 1.0 tests the URL-encoded archive path for existence. Give it a
    # private ASCII path even when the cache or the caller's TMPDIR has spaces.
    with tempfile.TemporaryDirectory(dir='/tmp', prefix='dockerfiles-kernel-') as directory:
        local_archive = Path(directory) / 'component.tar.zst'
        local_archive.symlink_to(archive)
        command = ['system', 'kernel', 'set', '--tar', str(local_archive)]
        if config.get('digest'):
            command.extend(['--digest', component.layer_digest])
        runtime.call([*command, '--binary', component.member])
    verify_kernel(default, component)
    print(f'[runtime] Verified the official Kata kernel component ({component.layer_size} bytes).', file=sys.stderr)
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
        creating = not pending.is_file()
        if creating:
            if running:
                if active_root(runtime) != root.resolve():
                    raise RuntimeError('The active Apple service uses a different application root')
                return True
            if not new_store(root):
                return False
            pending.write_text('starting')
        if not running:
            opts = ['--app-root', str(app_root)] if app_root else []
            runtime.call(['system', 'start', *opts, '--disable-kernel-install'])
        if active_root(runtime) != root.resolve():
            raise RuntimeError('The active Apple service uses a different application root')
        archive = directory / 'component.tar.zst'
        archive.unlink(missing_ok=True)
        try:
            reference = finish(runtime, root, pending, archive, on_new_store=on_new_store if creating else None)
            if reference:
                runtime.new_apple_init = (root.resolve(), reference)
            pending.unlink()
        finally:
            archive.unlink(missing_ok=True)
    return True
