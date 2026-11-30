#!/usr/bin/env python3
"""Time a real Apple VM's first tool from an empty image store, kernel directory and HOME."""
import argparse
import collections
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from urllib.request import urlopen


REPO = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = Path.home() / 'Library/Application Support/com.apple.container'
INIT = 'ghcr.io/apple/containerization/vminit:0.33.3'


def load_oci():
    spec = importlib.util.spec_from_file_location('cold_oci', Path(__file__).with_name('benchmark-cold-oci.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


oci = load_oci()


def stored_image(ref, store):
    descriptor = json.loads((store / 'state.json').read_bytes())[ref]
    blobs = store / 'content/blobs/sha256'
    root = json.loads(oci.digest_path(blobs, descriptor['digest']).read_bytes())
    selected = descriptor
    if 'manifests' in root:
        arm = [entry for entry in root['manifests']
               if entry.get('platform', {}).get('architecture') == 'arm64' and entry['platform']['os'] == 'linux']
        if len(arm) != 1:
            raise ValueError(f'{ref} needs exactly one Linux arm64 manifest')
        selected = arm[0]
    manifest = json.loads(oci.digest_path(blobs, selected['digest']).read_bytes())
    return dict(reference=ref, index=descriptor, manifest=selected, config=manifest['config'], layers=manifest['layers'])


def repository(image):
    name = image['reference'].rsplit('/', 1)[-1].split(':')[0]
    return image['index']['digest'][7:] + '/' + name


class PublisherLink:
    """Reserve transmission time across all downloads sharing this application link."""
    def __init__(self, mbps):
        self.bytes_per_second = mbps * 1_000_000 / 8
        self.next_send = None
        self.lock = threading.Lock()

    def wait(self, size):
        with self.lock:
            now = time.monotonic()
            # Keep the cumulative deadline across packets. Discarding each
            # oversleep systematically penalizes a single large download on macOS.
            if self.next_send is None or now - self.next_send > 0.1:
                self.next_send = now
            self.next_send += size / self.bytes_per_second
            delay = self.next_send - now
        if delay > 0:
            time.sleep(delay)


class LimitedWriter:
    def __init__(self, link, output):
        self.link = link
        self.output = output
        self.sent = 0

    def write(self, data):
        self.link.wait(len(data))
        count = self.output.write(data)
        self.sent += count
        return count


class TimedRegistry(oci.SourceRegistry):
    def send_body(self, handler, desc, source):
        if not self.link or handler.path == '/kernel' or handler.path.startswith(self.init_prefix):
            if isinstance(source, Path):
                return super().send_body(handler, desc, source)
            return source.write(handler.wfile, desc)
        output = LimitedWriter(self.link, handler.wfile)
        if isinstance(source, Path):
            with source.open('rb') as file:
                shutil.copyfileobj(file, output, length=256 * 1024)
        else:
            source.write(output, desc)
        return output.sent

    def record(self, method, digest, size, started):
        with self.lock:
            self.events.append((method, digest, size, started, time.monotonic()))


@contextlib.contextmanager
def source_registry(images, paths, kernel, prepared_only, public, init_ref, mbps):
    with TimedRegistry({}, None) as server:
        server.link = PublisherLink(mbps) if mbps else None
        server.init_prefix = ('/v2/' + repository(images[init_ref]) + '/') if init_ref in images else ()
        for ref, image in images.items():
            if ref in public:
                public[ref].register(server, image, repository(image), ref in prepared_only)
                continue
            # Omit canonical layers when this source is used only for prepared
            # delivery. A successful VM then cannot have used a silent OCI fallback.
            supplied = dict(image, layers=[]) if ref in prepared_only else image
            # Read and verify every participating local publisher before timing.
            # The host controls which of those pages remain cached.
            oci.verify_blobs(paths[ref], [supplied])
            repo = repository(image)
            server.add_image(supplied, paths[ref], repo, tag='verified')
            if 'artifact' in image:
                for key, resource in (('artifact', 'manifests'), ('empty', 'blobs'), ('archive', 'blobs')):
                    desc = image[key]
                    path = oci.digest_path(paths[ref], desc['digest'])
                    if path.stat().st_size != desc['size'] or hash_file(path) != desc['digest']:
                        raise ValueError(f'Invalid prepared source descriptor: {key}')
                    server.routes[f'/v2/{repo}/{resource}/{desc["digest"]}'] = (desc, path)
        kernel_desc = None
        if kernel:
            kernel_desc = kernel_descriptor(kernel)
            server.routes['/kernel'] = (kernel_desc, kernel)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server, kernel_desc
        finally:
            server.shutdown()
            thread.join()


def hash_file(path):
    with path.open('rb') as f:
        digest = hashlib.sha256()
        for block in iter(lambda: f.read(2**20), b''):
            digest.update(block)
    return 'sha256:' + digest.hexdigest()


def kernel_descriptor(path):
    return dict(size=path.stat().st_size, digest=hash_file(path), mediaType='application/octet-stream')


def launcher_sources(checkout):
    files = [checkout / 'Makefile', *sorted((checkout / 'scripts').glob('*.py'))]
    return {str(path.relative_to(checkout)): hash_file(path) for path in files}


def remote(server, image):
    return f'127.0.0.1:{server.server_port}/{repository(image)}:verified'


def run(command, env=None, checkout=None):
    result = subprocess.run(command, env=env, cwd=checkout, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, timeout=300)
    if result.returncode:
        raise RuntimeError(f'{command[0]} returned {result.returncode}: {result.stdout[-1500:]}')
    return result.stdout


def status():
    result = subprocess.run(['container', 'system', 'status', '--format', 'json'],
                            capture_output=True, text=True, timeout=20)
    return json.loads(result.stdout)


def ensure_available():
    if status()['status'] != 'unregistered':
        raise RuntimeError('Apple container is already registered. Use a dedicated idle macOS login.')
    # Detect orphaned plugins as well as the API label. Never use system stop
    # or launchctl bootout to make room for this opt-in benchmark.
    services = [line.split()[-1] for line in run(['launchctl', 'list']).splitlines() if line.strip()]
    if any(label.startswith('com.apple.container.') for label in services):
        raise RuntimeError('A container launchd service is registered in this login. Use a dedicated idle login.')


def owns(app_root):
    state = status()
    return state['status'] == 'running' and Path(state['appRoot']).resolve() == app_root


def release(directory, app_root, project):
    if owns(app_root):
        guests = json.loads(run(['container', 'ls', '--all', '--format', 'json']))
        for guest in guests:
            config = guest['configuration']
            if (config['initProcess'].get('workingDirectory') != str(project)
                    or not any(m.get('source') == str(project) for m in config['mounts'])):
                raise RuntimeError(f'Another guest is using the private endpoint. Retaining {directory}.')
        for guest in guests:
            run(['container', 'rm', '--force', guest['id']])
        if not owns(app_root) or json.loads(run(['container', 'ls', '--all', '--format', 'json'])):
            raise RuntimeError(f'Endpoint ownership changed. Retaining {directory}.')
        run(['container', 'system', 'stop'])
    if status()['status'] != 'unregistered':
        raise RuntimeError(f'Apple service is still registered. Retaining {directory}.')
    shutil.rmtree(directory)


def verify_ai(tool, skills):
    lines = [f'version=$({tool} --version)', f'echo "DF_TOOL_VERSION {tool} $version"']
    if skills != 'full':
        return lines
    if tool == 'codex':
        return lines + ['test -O "$HOME/.codex/.cc-plugin-codex.bootstrap"', 'test -O "$HOME/.codex/config.toml"',
                        'test -f "$HOME/.codex/skills/readable-code/SKILL.md"',
                        'test -n "$(find "$HOME/.codex/plugins/cache" -path "*/.codex-plugin/plugin.json" -print -quit)"']
    return lines + ['test -O "$HOME/.claude/plugins/installed_plugins.json"',
                    'test -f "$HOME/.claude/skills/readable-code/SKILL.md"',
                    "python3 - <<'VERIFY_CLAUDE'", 'import json', 'from pathlib import Path', 'home = Path.home()',
                    'plugins = json.loads((home / ".claude/plugins/installed_plugins.json").read_text())["plugins"]',
                    'for name in ("codex@openai-codex", "security-guidance@claude-plugins-official", "ecc@dockerfiles-ecc"):',
                    '    assert any(p["scope"] == "user" and Path(p["installPath"]).is_dir() for p in plugins[name])',
                    'assert (home / ".claude/dockerfiles-ecc/bootstrapped").is_file()', 'VERIFY_CLAUDE']


def guest_script(target, skills, verify_both):
    lines = ['set -eu', 'test "$(id -u)" != 0', 'test "$(uname -m)" = aarch64',
             'test "$(sudo -n id -u)" = 0', 'test -c /dev/null', 'test -r /proc/self/status', 'test -d /sys/class/net']
    if target == 'workbench':
        lines += ['cargo --version', 'rustfmt --version', 'test -w "$HOME/.vim"']
    else:
        lines += verify_ai(target, skills)
    network = ['rx=0', 'for dev in /sys/class/net/*; do',
               '    [[ "${dev##*/}" == lo ]] || rx=$((rx + $(cat "$dev/statistics/rx_bytes")))', 'done']
    lines += [*network, 'echo "DF_GUEST_RX $rx"', 'echo DF_FIRST_OK']
    if target != 'workbench' and verify_both:
        second_tool = 'codex' if target == 'claude' else 'claude'
        lines += [*verify_ai(second_tool, skills), *network, 'echo "DF_BOTH_RX $rx"', 'echo DF_BOTH_OK']
    return '\n'.join(lines) + '\n'


def command(target, namespace, mode, project):
    base = ['make', 'test', 'engine=apple', 'auto_install=n', 'docker_socket=n', 'ssh_agent=n', 'ssh_files=n',
            'target=' + target, 'creater=' + namespace, 'tag=verified', 'work_dir=' + str(project)]
    if target == 'workbench':
        # Workbench's interactive shell starts in its login home. Mount the
        # external fixture explicitly so its HOME can stay completely empty.
        return [*base, 'mount=' + str(project), 'cmd=bash ' + shlex.quote(str(project / 'first-command.sh'))]
    return [*base, 'ai_build=n', 'AI_TOOLS=' + mode, target.upper() + '_CMD=bash ./first-command.sh']


def first_command(argv, env, checkout, verify_second):
    start = time.monotonic()
    with subprocess.Popen(argv, env=env, cwd=checkout, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, start_new_session=True) as proc:
        # Keep descendants from holding the stdout pipe or an Apple guest open
        # after an interrupted or stalled bootstrap.
        def stop():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        timer = threading.Timer(300, stop)
        timer.start()
        marker = None
        guest_rx = None
        second = {}
        ai_versions = {}
        versions = []
        tail = collections.deque(maxlen=12)
        try:
            for line in proc.stdout:
                line = line.rstrip()
                tail.append(line)
                if line.startswith('DF_TOOL_VERSION '):
                    _, tool, version = line.split(maxsplit=2)
                    ai_versions[tool] = version
                    if marker is None:
                        versions.append(version)
                if line.startswith('DF_BOTH_RX '):
                    second['bothGuestReceivedBytes'] = int(line.split()[1])
                if line == 'DF_BOTH_OK':
                    second['bothCommandsSeconds'] = round(time.monotonic() - start, 6)
                if line.startswith('DF_GUEST_RX '):
                    guest_rx = int(line.split()[1])
                if line == 'DF_FIRST_OK':
                    marker = time.monotonic()
                if line.startswith(('cargo ', 'rustfmt ')):
                    versions.append(line)
            complete_second = not verify_second or (len(second) == 2 and set(ai_versions) == {'codex', 'claude'})
            if proc.wait() or marker is None or guest_rx is None or not complete_second:
                raise RuntimeError('First guest command failed:\n' + '\n'.join(tail))
        finally:
            timer.cancel()
            timer.join()
            if proc.poll() is None:
                stop()
    return marker, dict(guestReceivedBytes=guest_rx, commandSeconds=round(marker - start, 6),
                        vmExitSeconds=round(time.monotonic() - start, 6), versions=versions, aiVersions=ai_versions, **second)


def check_delivery(app, home, image, init, prepared, receipts, app_start, official_bootstrap=False):
    received = {digest for method, digest, size, _, _ in receipts if method == 'GET' and size > 0}
    needed = set() if official_bootstrap else {desc['digest'] for desc in oci.objects(init)}
    app_gets = {digest for method, digest, size, begin, _ in receipts
                if method == 'GET' and size > 0 and begin >= app_start}
    if prepared:
        required = [image[k] for k in ('index', 'manifest', 'config', 'artifact', 'archive')]
        if {layer['digest'] for layer in image['layers']} & app_gets:
            raise RuntimeError('Prepared delivery unexpectedly fetched canonical OCI layers')
        if json.loads(run(['container', 'volume', 'ls', '--format', 'json'])):
            raise RuntimeError('Prepared foreground command left an Apple volume behind')
        archive = image['archive']
        snapshot = home / 'Library/Caches/dockerfiles/apple-rootfs-v1/images' / archive['digest'][7:] / 'snapshot'
        if snapshot.stat().st_size != int(archive['annotations']['io.hinoshiba.apple-rootfs.logical-bytes']):
            raise RuntimeError('Prepared template has the wrong geometry')
        destination = [init]
    else:
        if 'archive' in image and image['archive']['digest'] in app_gets:
            raise RuntimeError('Stock Apple unexpectedly downloaded the supplemental root filesystem')
        required = list(oci.objects(image))
        snapshot = app / 'snapshots' / image['manifest']['digest'][7:] / 'snapshot'
        destination = [init, image]
    needed.update(desc['digest'] for desc in required)
    if needed - received:
        raise RuntimeError('Missing descriptor in measured HTTP responses')
    oci.verify_blobs(app / 'content/blobs/sha256', destination)
    return snapshot.stat(), {desc['digest'] for desc in required}


def trial(case, images, kernel, server, kernel_desc, opts):
    name, target, ref = case
    mode = opts.case_modes.get(name, opts.mode)
    prepared = name in opts.prepared
    ensure_available()
    directory = Path(tempfile.mkdtemp(dir=opts.scratch, prefix='df-cold-')).resolve()
    app = directory / 'a'
    project = directory / 'work'
    home = directory / 'home'
    try:
        for path in (app, project, home):
            path.mkdir()
        config = directory / 'xdg/container'
        config.mkdir(parents=True)
        init_ref = opts.vminit
        if not opts.official_bootstrap:
            init_ref = remote(server, images[opts.vminit])
            (config / 'config.toml').write_text(f'[vminit]\nimage = "{init_ref}"\n')
        image_ref = remote(server, images[ref])
        env = dict(PATH=os.environ['PATH'], HOME=str(home), XDG_CONFIG_HOME=str(config.parent),
                   CONTAINER_APP_ROOT=str(app), SKILLS_BOOTSTRAP='1' if opts.skills == 'full' else '0')
        (project / 'first-command.sh').write_text(guest_script(target, opts.skills, opts.verify_both))
        argv = command(target, image_ref.rsplit('/', 1)[0], mode, project)
        argv.append('apple_rootfs=y' if prepared else 'apple_rootfs=n')
        oci.require_space(directory, opts.min_free_gib * 2**30)
        if any(app.iterdir()) or any(home.iterdir()):
            raise RuntimeError('Image store and HOME must both start empty')
        offset = len(server.snapshot())
        sampled_at = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()
        install = '--enable-kernel-install' if opts.official_bootstrap else '--disable-kernel-install'
        run(['container', 'system', 'start', '--app-root', str(app), install], env)
        if not owns(app):
            raise RuntimeError('Apple API server did not acquire the requested private root')
        registry_state = app / 'state.json'
        init_present = registry_state.exists() and init_ref in json.loads(registry_state.read_bytes())
        if opts.official_bootstrap:
            if not (app / 'kernels/default.kernel-arm64').is_file():
                raise RuntimeError('Official system start did not install its upstream default kernel')
            # Native container creation fetches vminit if the best-effort system
            # start left it absent. Let the real Make/VM path do that work.
            init_finished = None
        else:
            # Startup's loopback init pull is best-effort when HTTP autodetection fails.
            if not init_present:
                run(['container', 'image', 'pull', '--platform', 'linux/arm64', '--scheme', 'http', init_ref], env)
            init_finished = time.monotonic()
            local_kernel = directory / kernel.name
            kernel_url = f'http://127.0.0.1:{server.server_port}/kernel'
            with urlopen(kernel_url, timeout=15) as src, local_kernel.open('xb') as dst:
                shutil.copyfileobj(src, dst)
            run(['container', 'system', 'kernel', 'set', '--binary', str(local_kernel)], env)
        kernel_finished = time.monotonic()
        if not prepared:
            run(['container', 'image', 'pull', '--platform', 'linux/arm64', '--scheme', 'http',
                 '--progress', 'none', image_ref], env)
        image_finished = time.monotonic()
        first_verified, tool = first_command(argv, env, opts.checkout, opts.verify_both and target != 'workbench')
        ended = time.monotonic()
        receipts = server.snapshot()[offset:]
        installed_kernel = (app / 'kernels/default.kernel-arm64').resolve(strict=True)
        substrate = {}
        if opts.official_bootstrap:
            init = stored_image(init_ref, app)
            init_snapshot = app / 'snapshots' / init['manifest']['digest'][7:] / 'snapshot'
            if init_snapshot.stat().st_size <= 0:
                raise RuntimeError('Official vminit is missing its unpacked snapshot')
            substrate = dict(kernel=kernel_descriptor(installed_kernel), kernelFilename=installed_kernel.name,
                             vminitImage=init, vminitPresentAfterSystemStart=init_present, bootstrapHTTPBodyBytes=None,
                             systemBootstrapSeconds=round(kernel_finished - started, 6))
        else:
            if hash_file(installed_kernel) != kernel_desc['digest']:
                raise RuntimeError('Installed kernel hash mismatch')
            init = images[opts.vminit]
        layout, app_digests = check_delivery(app, home, images[ref], init, prepared, receipts,
                                             kernel_finished, opts.official_bootstrap)
        app_receipts = [event for event in receipts if event[3] >= kernel_finished and event[1] in app_digests]
        first_request = min(event[3] for event in app_receipts)
        bodies = [event for event in app_receipts if event[0] == 'GET' and event[2] > 0]
        last_response = max(event[4] for event in bodies)
        app_bytes = sum(event[2] for event in bodies)
        transfer_seconds = last_response - min(event[3] for event in bodies)
        if len(tool['versions']) != (2 if target == 'workbench' else 1):
            raise RuntimeError('Genuine guest CLI versions are missing')
        if 'bothCommandsSeconds' in tool:
            tool['bothCommandsFromEmptySeconds'] = round(
                first_verified - started - tool['commandSeconds'] + tool['bothCommandsSeconds'], 6)
        return dict(condition=name, publisher='anonymous-docker-hub-relay' if name in opts.public else 'loopback-cas',
                    startedAtUTC=sampled_at, emptyHome=True, emptyApplicationRoot=True,
                    vmImageSnapshotAllocatedBytes=layout.st_blocks * 512, vmImageSnapshotLogicalBytes=layout.st_size,
                    delivery='prepared-ext4' if prepared else 'stock-oci', target=target,
                    aiMode=mode if target != 'workbench' else None, image=ref,
                    imageManifest=images[ref]['manifest']['digest'],
                    startAndInitSeconds=None if init_finished is None else round(init_finished - started, 6),
                    kernelSeconds=None if init_finished is None else round(kernel_finished - init_finished, 6), **substrate,
                    imagePullAndUnpackSeconds=None if prepared else round(image_finished - kernel_finished, 6),
                    applicationHTTPBodyBytes=app_bytes, applicationGETWindowSeconds=round(transfer_seconds, 6),
                    applicationPayloadMbps=round(app_bytes * 8 / transfer_seconds / 1_000_000, 3),
                    lastAppHTTPResponseToCommandSeconds=round(first_verified - last_response, 6), **tool,
                    firstCommandFromEmptySeconds=round(first_verified - started, 6),
                    exitFromEmptySeconds=round(ended - started, 6), responseBodyBytes=sum(e[2] for e in receipts),
                    firstAppRequestToCommandSeconds=round(first_verified - first_request, 6),
                    httpReceipts=[[method, digest, size, round(begin - started, 6), round(end - started, 6)]
                                  for method, digest, size, begin, end in receipts])
    finally:
        release(directory, app, project)


@contextlib.contextmanager
def reserve_login():
    # macOS maintains a private, stable temporary directory per login user.
    # Keep the empty lock file across runs so two processes always lock the same inode.
    user_tmp = Path(run(['/usr/bin/getconf', 'DARWIN_USER_TEMP_DIR']).strip())
    fd = os.open(user_tmp / 'dockerfiles-cold-first-command.lock',
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('Another cold-first-command benchmark owns this login.') from exc
        ensure_available()
        yield


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--case', action='append', nargs=3, metavar=('LABEL', 'TARGET', 'IMAGE'), required=True)
    p.add_argument('--source-store', type=Path, default=DEFAULT_SOURCE)
    p.add_argument('--inventory', type=Path, help='optional image_inventory()-format map of refs to exact OCI descriptors')
    p.add_argument('--inventory-blobs', type=Path, help='blobs/sha256 for --inventory')
    p.add_argument('--vminit', default=INIT, help='installed vminit reference matching the Apple CLI release')
    p.add_argument('--kernel', type=Path, help='installed Apple-compatible Linux kernel binary')
    p.add_argument('--official-bootstrap', action='store_true',
                   help='let the official CLI fetch its recommended upstream kernel and GHCR vminit directly')
    p.add_argument('--scratch', type=Path, default=Path('/private/tmp'))
    p.add_argument('--checkout', type=Path, default=REPO)
    p.add_argument('--samples', type=int, default=3)
    p.add_argument('--min-free-gib', type=int, default=12)
    modes = ('latest', 'on-demand', 'on-demand-latest', 'cached')
    p.add_argument('--mode', choices=modes, default='on-demand')
    p.add_argument('--publisher-mbps', type=float, default=0,
                   help='aggregate decimal Mbit/s limit for application response bodies, zero means unlimited')
    p.add_argument('--public', action='append', default=[], metavar='LABEL',
                   help='stream immutable application objects from public Docker Hub over anonymous HTTPS')
    p.add_argument('--prepared', action='append', default=[], metavar='LABEL',
                   help='use the product apple_rootfs=y path for this case; inventory must include its artifact')
    p.add_argument('--case-mode', action='append', nargs=2, default=[], metavar=('LABEL', 'MODE'),
                   help='override the AI mode for one condition, recorded per sample')
    p.add_argument('--verify-both', '--verify-claude', action='store_true',
                   help='after first AI timing, run the other real CLI and verify its full plugins in the same VM')
    p.add_argument('--skills', choices=('full', 'minimal'), default='full')
    p.add_argument('--output', type=Path, required=True)
    opts = p.parse_args()
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        p.error('this benchmark requires a native Apple silicon login')
    if not math.isfinite(opts.publisher_mbps) or opts.publisher_mbps < 0:
        p.error('--publisher-mbps must be finite and nonnegative')
    if (opts.samples <= 0 or opts.min_free_gib <= 0 or bool(opts.inventory) != bool(opts.inventory_blobs)
            or any(c[1] not in ('workbench', 'codex', 'claude') for c in opts.case)):
        p.error('expected positive limits, workbench/codex/claude targets and both inventory options together')
    if opts.official_bootstrap and (opts.kernel or opts.vminit != INIT):
        p.error('--official-bootstrap requires the native default kernel and vminit')
    opts.case_modes = dict(opts.case_mode)
    labels = {case[0] for case in opts.case}
    if set(opts.public) - labels:
        p.error('--public requires a known case label')
    if set(opts.prepared) - labels:
        p.error('--prepared requires a known case label')
    if (len(opts.case_modes) != len(opts.case_mode) or set(opts.case_modes) - labels
            or any(mode not in modes for mode in opts.case_modes.values())):
        p.error('each --case-mode needs a distinct known case label and a supported mode')
    if len({(case[0], case[1]) for case in opts.case}) != len(opts.case):
        p.error('each condition and target pair must be unique')
    for _, target, ref in opts.case:
        expected = 'workbench' if target == 'workbench' else 'claude-codex'
        if ref.rsplit('/', 1)[-1].split(':')[0] != expected:
            p.error(f'{target} needs a reference for {expected}')
    supplement = json.loads(opts.inventory.read_bytes()) if opts.inventory else {}
    refs = dict.fromkeys(c[2] for c in opts.case)
    if not opts.official_bootstrap:
        refs[opts.vminit] = None
    public_refs = {ref for label, _, ref in opts.case if label in opts.public}
    if public_refs & {ref for label, _, ref in opts.case if label not in opts.public}:
        p.error('one image reference must use the same source for every case in this invocation')
    public = {}
    if public_refs:
        from cold_public_registry import PublicImage
        public = {ref: PublicImage(opts.checkout, ref) for ref in public_refs}
    images = {}
    for ref in refs:
        if ref in public:
            images[ref] = public[ref].inventory()
        elif ref in supplement:
            images[ref] = supplement[ref]
        else:
            images[ref] = stored_image(ref, opts.source_store)
    installed_blobs = opts.source_store / 'content/blobs/sha256'
    paths = {ref: opts.inventory_blobs if ref in supplement else installed_blobs for ref in images}
    kernel = None
    if not opts.official_bootstrap:
        kernel = (opts.kernel or opts.source_store / 'kernels/default.kernel-arm64').resolve(strict=True)
    prepared_refs = {ref for label, _, ref in opts.case if label in opts.prepared}
    stock_refs = {ref for label, _, ref in opts.case if label not in opts.prepared}
    if any('artifact' not in images[ref] for ref in prepared_refs):
        p.error('every --prepared case needs an artifact inventory')
    if opts.official_bootstrap and 'ghcr.io' in run(['container', 'registry', 'ls', '--quiet']).splitlines():
        p.error('Anonymous official bootstrap requires a login with no Apple registry credentials for ghcr.io')
    with reserve_login(), source_registry(images, paths, kernel, prepared_refs - stock_refs, public,
                                          opts.vminit, opts.publisher_mbps) as (server, kernel_desc):
        report = dict(httpReceiptColumns=['method', 'sha256', 'responseBodyBytes', 'startSeconds', 'endSeconds'],
                      publisherMbpsLimit=opts.publisher_mbps, metricsOrigin='immediately before container system start', macOS=platform.mac_ver()[0],
                      arch=platform.machine(), chip=run(['/usr/sbin/sysctl', '-n', 'machdep.cpu.brand_string']).strip(),
                      ramBytes=int(run(['/usr/sbin/sysctl', '-n', 'hw.memsize'])),
                      appleCLI=run(['container', '--version']).strip(),
                      checkout=run(['git', 'rev-parse', 'HEAD'], checkout=opts.checkout).strip(),
                      launcherSources=launcher_sources(opts.checkout), mode=opts.mode,
                      benchmarkSources={name: hash_file(Path(__file__).with_name(name)) for name in
                                        ('benchmark-cold-first-command.py', 'benchmark-cold-oci.py', 'cold_public_registry.py')},
                      verifyBoth=opts.verify_both, vminit=opts.vminit, kernelFilename=kernel.name if kernel else None,
                      skills=opts.skills, kernel=kernel_desc, images=images, trials=[])
        if opts.official_bootstrap:
            report['bootstrapSource'] = 'upstream-apple-cli-defaults'
        for i in range(opts.samples):
            for case in (opts.case if i % 2 == 0 else reversed(opts.case)):
                if case[2] in public:
                    # Charge each run for obtaining its own anonymous bearer.
                    public[case[2]].client.token = None
                if launcher_sources(opts.checkout) != report['launcherSources']:
                    raise RuntimeError('Launcher sources changed between samples')
                result = trial(case, images, kernel, server, kernel_desc, opts)
                if launcher_sources(opts.checkout) != report['launcherSources']:
                    raise RuntimeError('Launcher sources changed during a sample')
                if opts.official_bootstrap:
                    init = result['vminitImage']
                    expected_init = report['images'].setdefault(opts.vminit, init)
                    if init != expected_init or (report['kernel'] and result['kernel'] != report['kernel']):
                        raise RuntimeError('Official kernel or vminit changed between trials')
                    report.update(kernel=result['kernel'], kernelFilename=result['kernelFilename'])
                report['trials'].append(dict(sample=i + 1, privateServiceStopped=True, privateStoreRemoved=True, **result))
                with tempfile.NamedTemporaryFile(dir=opts.output.parent, mode='w', delete=False) as output:
                    json.dump(report, output, indent=2)
                    output.write('\n')
                os.replace(output.name, opts.output)
                print(case[0], case[1], result['firstCommandFromEmptySeconds'], result['versions'], flush=True)


if __name__ == '__main__':
    # Let a normal SIGTERM unwind the same ownership-checked cleanup as Ctrl-C.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
