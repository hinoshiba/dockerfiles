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
import os
from pathlib import Path
import platform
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


class TimedRegistry(oci.SourceRegistry):
    def record(self, method, digest, size, started):
        with self.lock:
            self.events.append((method, digest, size, started, time.monotonic()))


@contextlib.contextmanager
def source_registry(images, paths, kernel):
    with TimedRegistry({}, None) as server:
        for ref, image in images.items():
            server.add_image(image, paths[ref], repository(image), tag='verified')
        kernel_desc = dict(size=kernel.stat().st_size, digest=hash_file(kernel), mediaType='application/octet-stream')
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
    lines = ['set -eu', 'test "$(id -u)" != 0', 'test "$(uname -m)" = aarch64']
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
        return [*base, 'cmd=bash ./first-command.sh']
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


def trial(case, images, kernel, server, kernel_desc, opts):
    name, target, ref = case
    mode = opts.case_modes.get(name, opts.mode)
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
        init_ref = remote(server, images[opts.vminit])
        (config / 'config.toml').write_text(f'[vminit]\nimage = "{init_ref}"\n')
        image_ref = remote(server, images[ref])
        env = dict(PATH=os.environ['PATH'], HOME=str(home), XDG_CONFIG_HOME=str(config.parent),
                   CONTAINER_APP_ROOT=str(app), SKILLS_BOOTSTRAP='1' if opts.skills == 'full' else '0')
        (project / 'first-command.sh').write_text(guest_script(target, opts.skills, opts.verify_both))
        argv = command(target, image_ref.rsplit('/', 1)[0], mode, project)
        oci.require_space(directory, opts.min_free_gib * 2**30)
        if any(app.iterdir()) or any(home.iterdir()):
            raise RuntimeError('Image store and HOME must both start empty')
        offset = len(server.snapshot())
        sampled_at = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()
        run(['container', 'system', 'start', '--app-root', str(app), '--disable-kernel-install'], env)
        if not owns(app):
            raise RuntimeError('Apple API server did not acquire the requested private root')
        # Startup's automatic init pull is best-effort. Confirm that it really
        # went through the measured source, including when HTTP autodetection fails.
        registry_state = app / 'state.json'
        if not registry_state.exists() or init_ref not in json.loads(registry_state.read_bytes()):
            run(['container', 'image', 'pull', '--platform', 'linux/arm64', '--scheme', 'http', init_ref], env)
        init_finished = time.monotonic()
        local_kernel = directory / kernel.name
        kernel_url = f'http://127.0.0.1:{server.server_port}/kernel'
        with urlopen(kernel_url, timeout=15) as src, local_kernel.open('xb') as dst:
            shutil.copyfileobj(src, dst)
        run(['container', 'system', 'kernel', 'set', '--binary', str(local_kernel)], env)
        kernel_finished = time.monotonic()
        run(['container', 'image', 'pull', '--platform', 'linux/arm64', '--scheme', 'http', '--progress', 'none', image_ref], env)
        image_finished = time.monotonic()
        first_verified, tool = first_command(argv, env, opts.checkout, opts.verify_both and target != 'workbench')
        ended = time.monotonic()
        receipts = server.snapshot()[offset:]
        received = {digest for method, digest, _, _, _ in receipts if method == 'GET'}
        for image in (images[opts.vminit], images[ref]):
            if {desc['digest'] for desc in oci.objects(image)} - received:
                raise RuntimeError('Missing image descriptor in measured HTTP responses')
        if hash_file(app / 'kernels/default.kernel-arm64') != kernel_desc['digest']:
            raise RuntimeError('Installed kernel hash mismatch')
        oci.verify_blobs(app / 'content/blobs/sha256', [images[opts.vminit], images[ref]])
        app_digests = {desc['digest'] for desc in oci.objects(images[ref])}
        first_request = min(begin for _, digest, _, begin, _ in receipts
                            if begin >= kernel_finished and digest in app_digests)
        if len(tool['versions']) != (2 if target == 'workbench' else 1):
            raise RuntimeError('Genuine guest CLI versions are missing')
        if 'bothCommandsSeconds' in tool:
            tool['bothCommandsFromEmptySeconds'] = round(
                first_verified - started - tool['commandSeconds'] + tool['bothCommandsSeconds'], 6)
        snapshot = app / 'snapshots' / images[ref]['manifest']['digest'][7:] / 'snapshot'
        layout = snapshot.stat()
        return dict(condition=name, startedAtUTC=sampled_at, emptyHome=True, emptyApplicationRoot=True,
                    vmImageSnapshotAllocatedBytes=layout.st_blocks * 512, vmImageSnapshotLogicalBytes=layout.st_size,
                    target=target, aiMode=mode if target != 'workbench' else None, image=ref,
                    imageManifest=images[ref]['manifest']['digest'],
                    startAndInitSeconds=round(init_finished - started, 6),
                    kernelSeconds=round(kernel_finished - init_finished, 6),
                    imagePullAndUnpackSeconds=round(image_finished - kernel_finished, 6), **tool,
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
    p.add_argument('--scratch', type=Path, default=Path('/private/tmp'))
    p.add_argument('--checkout', type=Path, default=REPO)
    p.add_argument('--samples', type=int, default=3)
    p.add_argument('--min-free-gib', type=int, default=12)
    modes = ('latest', 'on-demand', 'on-demand-latest', 'cached')
    p.add_argument('--mode', choices=modes, default='on-demand')
    p.add_argument('--case-mode', action='append', nargs=2, default=[], metavar=('LABEL', 'MODE'),
                   help='override the AI mode for one condition, recorded per sample')
    p.add_argument('--verify-both', '--verify-claude', action='store_true',
                   help='after first AI timing, run the other real CLI and verify its full plugins in the same VM')
    p.add_argument('--skills', choices=('full', 'minimal'), default='full')
    p.add_argument('--output', type=Path, required=True)
    opts = p.parse_args()
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        p.error('this benchmark requires a native Apple silicon login')
    if (opts.samples <= 0 or opts.min_free_gib <= 0 or bool(opts.inventory) != bool(opts.inventory_blobs)
            or any(c[1] not in ('workbench', 'codex', 'claude') for c in opts.case)):
        p.error('expected positive limits, workbench/codex/claude targets and both inventory options together')
    opts.case_modes = dict(opts.case_mode)
    labels = {case[0] for case in opts.case}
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
    refs = [opts.vminit, *(c[2] for c in opts.case)]
    images = {ref: supplement[ref] if ref in supplement else stored_image(ref, opts.source_store) for ref in refs}
    installed_blobs = opts.source_store / 'content/blobs/sha256'
    paths = {ref: opts.inventory_blobs if ref in supplement else installed_blobs for ref in images}
    kernel = (opts.kernel or opts.source_store / 'kernels/default.kernel-arm64').resolve(strict=True)
    with reserve_login(), source_registry(images, paths, kernel) as (server, kernel_desc):
        report = dict(httpReceiptColumns=['method', 'sha256', 'responseBodyBytes', 'startSeconds', 'endSeconds'],
                      metricsOrigin='immediately before container system start', macOS=platform.mac_ver()[0],
                      arch=platform.machine(), chip=run(['/usr/sbin/sysctl', '-n', 'machdep.cpu.brand_string']).strip(),
                      ramBytes=int(run(['/usr/sbin/sysctl', '-n', 'hw.memsize'])),
                      appleCLI=run(['container', '--version']).strip(),
                      checkout=run(['git', 'rev-parse', 'HEAD'], checkout=opts.checkout).strip(), mode=opts.mode,
                      verifyBoth=opts.verify_both, vminit=opts.vminit, kernelFilename=kernel.name,
                      skills=opts.skills, kernel=kernel_desc, images=images, trials=[])
        for i in range(opts.samples):
            for case in (opts.case if i % 2 == 0 else reversed(opts.case)):
                result = trial(case, images, kernel, server, kernel_desc, opts)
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
