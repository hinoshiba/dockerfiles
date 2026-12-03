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
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener, urlopen


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
from container_runtime import apple_service_root

DEFAULT_SOURCE = Path.home() / 'Library/Application Support/com.apple.container'
OFFICIAL_INIT = re.compile(r'ghcr\.io/apple/containerization/vminit:[0-9]+(?:\.[0-9]+){2}')
FULL_PLUGINS = {'cc@sendbird', 'codex@openai-codex', 'security-guidance@claude-plugins-official', 'ecc@dockerfiles-ecc'}
COMPACT_KERNEL_RECEIPT = re.compile(r'\[runtime\] Verified the official Kata kernel component \(([1-9][0-9]*) bytes\)\.')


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


def relay_init_reference(source, inventory):
    candidates = set(inventory)
    state = source / 'state.json'
    if state.exists():
        candidates.update(json.loads(state.read_bytes()))
    references = sorted(reference for reference in candidates if OFFICIAL_INIT.fullmatch(reference))
    if len(references) != 1:
        raise ValueError('Select the VM init from the relay inventory or source store with --vminit; '
                         f'found {len(references)} official versions')
    return references[0]


def official_substrate(app, env, startup_images, expected_init):
    if not owns(app):
        raise RuntimeError('The Apple service no longer owns the private root')
    settings = json.loads(run(['container', 'system', 'property', 'list', '--format', 'json'], env))
    reference = settings['vminit']['image']
    if not OFFICIAL_INIT.fullmatch(reference) or (expected_init and reference != expected_init):
        raise RuntimeError(f'Unexpected official VM init reference: {reference!r}')
    init = stored_image(reference, app)
    if (app / 'snapshots' / init['manifest']['digest'][7:] / 'snapshot').stat().st_size <= 0:
        raise RuntimeError('Official vminit is missing its unpacked snapshot')
    return init, reference in startup_images, settings['kernel']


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
            from cold_public_registry import supplemental_objects
            for key, resource in supplemental_objects(image):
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
    return apple_service_root(status()) == app_root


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


def guest_script(target, skills, verify_both, exercise_plugins=False):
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
    if exercise_plugins:
        lines.append('python3 -I ./ai-plugin-probe.py')
    return '\n'.join(lines) + '\n'


def command(target, namespace, mode, project, tag='verified', apple_rootfs=None, foreground=False):
    base = ['make', *([] if foreground else ['test']), 'engine=apple', 'auto_install=n', 'docker_socket=n', 'ssh_agent=n', 'ssh_files=n',
            'target=' + target, 'creater=' + namespace, 'tag=' + tag, 'work_dir=' + str(project)]
    if apple_rootfs is not None:
        base.append('apple_rootfs=' + apple_rootfs)
    if target == 'workbench':
        # A foreground Workbench exits and removes its guest after running the fixture.
        if foreground:
            base.append('daemon=n')
        # Workbench's interactive shell starts in its login home. Mount the
        # external fixture explicitly so its HOME can stay completely empty.
        return [*base, 'mount=' + str(project), 'cmd=bash ' + shlex.quote(str(project / 'first-command.sh'))]
    return [*base, 'ai_build=n', 'AI_TOOLS=' + mode, target.upper() + '_CMD=bash ./first-command.sh']


GUEST_PHASES = {
    'Updating Claude and Codex...': 'guestCliInstallationStarted',
    '[ai] Imported the claude package seed into the guest npm cache.': 'guestClaudeSeedImported',
    '[ai] Imported the codex package seed into the guest npm cache.': 'guestCodexSeedImported',
    '[ai] Installed verified current claude package closure.': 'guestClaudeDirectInstall',
    '[ai] Installed verified current codex package closure.': 'guestCodexDirectInstall',
    '[ai] claude CLI installation finished.': 'guestClaudeInstallationFinished',
    '[ai] codex CLI installation finished.': 'guestCodexInstallationFinished',
    '[skills:ecc] Installed verified staged dependencies.': 'eccStagedDependenciesInstalled',
    'Setting up standard skills (claude/codex plugins)...': 'guestCliInstallationFinished',
    '[skills] Registering Claude Code plugin marketplaces...': 'claudeMarketplacesStarted',
    '[skills] Installing standard Claude Code plugins...': 'claudePluginsStarted',
    '[skills] Installed codex@openai-codex with its verified marketplace in user scope.': 'nativeCodexCompanionCombinedInstall',
    '[skills] Installed security-guidance@claude-plugins-official with its verified marketplace in user scope.': 'nativeSecurityGuidanceCombinedInstall',
    '[skills] Installing cc-plugin-codex (use Claude Code from inside Codex)...': 'codexPluginStarted',
    '[skills] Claude Code plugins ready (codex, security-guidance).': 'claudePluginsReady',
    '[skills] Standard skills bootstrap complete.': 'guestBootstrapFinished',
    'DF_FIRST_OK': 'firstCommandVerified',
    'DF_BOTH_OK': 'bothCommandsVerified',
}


SEED_PROGRESS = (r'(pending|metadata|transfer|verified|timeout|network-or-io|cancelled|'
                 r'invalid-metadata|invalid-transfer|invalid-integrity)'
                 r'\(([0-9]{1,12})/([0-9]{1,12})B,([0-9]{1,4}\.[0-9])s\)')
SEED_HANDOFF = re.compile(r'\[runtime\] npm seed handoff \(([0-9]{1,4}\.[0-9])s\): claude='
                          + SEED_PROGRESS + ', codex=' + SEED_PROGRESS)


def seed_handoff(line):
    match = SEED_HANDOFF.fullmatch(line)
    if match is None:
        return None
    grace, *observations = match.groups()
    result = {'graceSeconds': float(grace)}
    for tool, start in (('claude', 0), ('codex', 4)):
        state, received, expected, elapsed = observations[start:start + 4]
        result[tool] = dict(state=state, receivedBytes=int(received), expectedBytes=int(expected),
                            elapsedSeconds=float(elapsed))
    return result


class GuestCommandError(RuntimeError):
    def __init__(self, returncode, checks, timed_out, tail):
        super().__init__('First guest command failed:\n' + '\n'.join(tail))
        self.returncode = returncode
        self.checks = checks
        self.timed_out = timed_out


@contextlib.contextmanager
def failure_receipt(output):
    # Process output and exception messages can contain private paths or URLs.
    progress = {'phase': 'preflight'}
    started = time.monotonic()
    try:
        yield progress
    except Exception as exc:
        details = {}
        if isinstance(exc, GuestCommandError):
            details.update(error='guest-timeout' if exc.timed_out else 'guest-command',
                           exitCode=exc.returncode, checks=exc.checks)
        elif isinstance(exc, HTTPError):
            details.update(error='http', httpStatus=exc.code)
        elif isinstance(exc, URLError):
            details.update(error='transport')
        elif isinstance(exc, subprocess.CalledProcessError):
            details.update(error='subprocess', exitCode=exc.returncode)
        elif isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
            details.update(error='timeout')
        elif isinstance(exc, OSError):
            details.update(error='system', errno=exc.errno)
        else:
            details.update(error='verification' if isinstance(exc, (ValueError, KeyError, RuntimeError)) else 'unexpected')
        record = dict(recordedAtUTC=datetime.now(timezone.utc).isoformat(),
                      benchmarkElapsedSeconds=round(time.monotonic() - started, 6), **progress, **details)
        try:
            path = output.with_name(output.name + '.failed.jsonl')
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
            with os.fdopen(os.open(path, flags, 0o600), 'a') as ledger:
                ledger.write(json.dumps(record) + '\n')
        except OSError:
            print('The failed-attempt receipt could not be saved.', file=sys.stderr)
        raise


def phase_trace(directory, env, image):
    recorder = directory / 'phase-recorder'
    recorder.mkdir(mode=0o700)
    shutil.copyfile(Path(__file__).with_name('cold_phase_trace.py'), recorder / 'sitecustomize.py')
    events = directory / 'host-phases'
    events.touch(mode=0o600)
    # Older and newer macOS Python runtimes can use different monotonic epochs.
    # Exchange UTC timestamps and reject a host wall-clock step during the trial.
    events.write_text(f'{time.time() - time.monotonic():.9f} clockOffset\n')
    env.update(PYTHONPATH=str(recorder), PYTHONDONTWRITEBYTECODE='1', DF_BENCH_PHASE_FILE=str(events))
    for key, variable in (('archive', 'DF_BENCH_BGZF'), ('compactArchive', 'DF_BENCH_XZ')):
        if key in image:
            env[variable] = image[key]['digest']
    return events


def stage_receipt(events, milestones, started, expected_disk=None):
    anchor, *lines = events.read_text().splitlines()
    utc_offset = float(anchor.split()[0])
    if abs(time.time() - time.monotonic() - utc_offset) > 0.05:
        raise RuntimeError('Wall clock changed during the cross-interpreter phase trace')
    for line in lines:
        timestamp, name = line.split()
        milestones.setdefault(name, float(timestamp) - utc_offset)
    if any(timestamp < started - 0.05 for timestamp in milestones.values()):
        raise RuntimeError('A recorded phase precedes the beginning of the trial')
    if 'launcherInterpreterStarted' not in milestones:
        raise RuntimeError('The host launcher trace is missing')
    if expected_disk:
        observed = {name for name in ('gzipArchiveRequested', 'xzArchiveRequested') if name in milestones}
        if observed != {expected_disk + 'ArchiveRequested'}:
            raise RuntimeError('The HTTP archive requests disagree with the selected disk format')
    return {name: round(timestamp - started, 6) for name, timestamp in sorted(milestones.items(), key=lambda item: item[1])}


def first_command(argv, env, checkout, verify_second, exercise_plugins=False, milestones=None):
    start = time.monotonic()
    with subprocess.Popen(argv, env=env, cwd=checkout, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, start_new_session=True) as proc:
        # Keep descendants from holding the stdout pipe or an Apple guest open
        # after an interrupted or stalled bootstrap.
        def stop():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        timed_out = threading.Event()
        def expire():
            timed_out.set()
            stop()
        timer = threading.Timer(300, expire)
        timer.start()
        marker = None
        guest_rx = None
        second = {}
        host = {}
        ai_versions = {}
        versions = []
        tail = collections.deque(maxlen=12)
        try:
            for line in proc.stdout:
                line = line.rstrip()
                tail.append(line)
                if milestones is not None:
                    phase = GUEST_PHASES.get(line)
                    if line.startswith('[runtime] npm seed handoff ') and 'npmSeedHandoff' not in host:
                        handoff = seed_handoff(line)
                        if handoff:
                            host['npmSeedHandoff'] = handoff
                            phase = 'hostNpmSeedHandoff'
                    if line.startswith('[skills] Codex plugin installed;'):
                        phase = 'codexPluginReady'
                    elif line.startswith('[skills:ecc] ECC ') and ' installed;' in line:
                        phase = 'eccDependenciesReady'
                    elif line.startswith('[runtime] Verified npm package seeds:'):
                        phase = 'hostNpmSeedsAvailable'
                    elif line.startswith('[runtime] Prepared plugin sources: '):
                        names = line.removeprefix('[runtime] Prepared plugin sources: ').split(', ')
                        if names == [name for name in ('openai', 'official', 'ecc') if name in names]:
                            host.setdefault('hostPreparedPluginSources', names)
                            phase = 'hostPluginSeedsAvailable'
                    elif line == '[runtime] Native VM init is ready for the prepared Apple guest.':
                        phase = 'nativeInitReady'
                    elif line.startswith('DF_PLUGINS_READY '):
                        phase = 'offlinePluginsVerified'
                    if phase:
                        milestones.setdefault(phase, time.monotonic())
                if line == 'DF_HOST_SYSTEM_START':
                    host['systemBootstrapSeconds'] = round(time.monotonic() - start, 6)
                component = COMPACT_KERNEL_RECEIPT.fullmatch(line)
                if component:
                    host['verifiedCompactKernelBytes'] = int(component[1])
                    host['systemBootstrapSeconds'] = round(time.monotonic() - start, 6)
                if line.startswith('DF_TOOL_VERSION '):
                    _, tool, version = line.split(maxsplit=2)
                    ai_versions[tool] = version
                    if len(ai_versions) == 2:
                        second['bothBinariesSeconds'] = round(time.monotonic() - start, 6)
                    if marker is None:
                        versions.append(version)
                if line.startswith('DF_PLUGINS_READY ') and exercise_plugins:
                    second['pluginsReadySeconds'] = round(time.monotonic() - start, 6)
                    second['offlinePlugins'] = json.loads(line.partition(' ')[2])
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
            complete_second = not verify_second or (
                {'bothGuestReceivedBytes', 'bothCommandsSeconds'} <= second.keys() and set(ai_versions) == {'codex', 'claude'})
            checks = dict(firstCommand=marker is not None, guestNetworkCounter=guest_rx is not None,
                          secondCommand=bool(complete_second),
                          plugins=not exercise_plugins or set(second.get('offlinePlugins', {})) == FULL_PLUGINS)
            if proc.wait() or not all(checks.values()):
                raise GuestCommandError(proc.returncode, checks, timed_out.is_set(), tail)
        finally:
            timer.cancel()
            timer.join()
            if proc.poll() is None:
                stop()
    if 'npmSeedHandoff' in host:
        host.setdefault('hostPreparedPluginSources', [])
    if milestones is not None and {'guestClaudeInstallationFinished', 'guestCodexInstallationFinished'} <= milestones.keys():
        milestones['guestCliInstallationFinished'] = max(milestones['guestClaudeInstallationFinished'],
                                                        milestones['guestCodexInstallationFinished'])
    return marker, dict(guestReceivedBytes=guest_rx, commandSeconds=round(marker - start, 6),
                        vmExitSeconds=round(time.monotonic() - start, 6), versions=versions, aiVersions=ai_versions, **second, **host)


def npm_latest_versions():
    opener = build_opener(ProxyHandler({}))
    versions = {}
    for tool, package in (('codex', '@openai/codex'), ('claude', '@anthropic-ai/claude-code')):
        with opener.open('https://registry.npmjs.org/' + package + '/latest', timeout=20) as response:
            data = response.read(2**20 + 1)
        if len(data) > 2**20:
            raise ValueError('Oversize npm version metadata')
        release = json.loads(data)
        if release['name'] != package or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.+-]+)?', release['version']):
            raise ValueError('Unexpected npm release identity for ' + package)
        versions[tool] = release['version']
    return versions


def verify_latest(result, expected):
    observed = result['aiVersions']
    if (observed.get('codex') != 'codex-cli ' + expected['codex']
            or observed.get('claude') != expected['claude'] + ' (Claude Code)'):
        raise RuntimeError('The guest CLI versions do not match the public npm latest releases')


def record_elapsed(tool, first, started):
    command_start = first - tool['commandSeconds']
    for key in ('bothCommands', 'bothBinaries', 'pluginsReady'):
        if key + 'Seconds' in tool:
            tool[key + 'FromEmptySeconds'] = round(command_start - started + tool[key + 'Seconds'], 6)


def prepared_template(home, image, reference, expect_xz):
    archive = image['compactArchive' if expect_xz else 'archive']
    cache = home / 'Library/Caches/dockerfiles/apple-rootfs-v1'
    name = hashlib.sha256(reference.encode()).hexdigest()
    record = json.loads((cache / 'references' / name).read_bytes())
    if record['image'] != reference or record['layer'] != archive:
        raise RuntimeError('The product selected a different archive than requested')
    for key in ('archive', 'compactArchive'):
        if key in image and image[key]['digest'] != archive['digest']:
            if (cache / 'images' / image[key]['digest'][7:]).exists():
                raise RuntimeError('The product attempted to stage the alternative disk format')
    snapshot = cache / 'images' / archive['digest'][7:] / 'snapshot'
    layout = snapshot.stat()
    if layout.st_size != int(archive['annotations']['io.hinoshiba.apple-rootfs.logical-bytes']):
        raise RuntimeError('Prepared template has the wrong geometry')
    return layout


def disk_receipt(image, expect_xz):
    archive = image['compactArchive' if expect_xz else 'archive']
    return dict(diskTransport='xz' if expect_xz else 'gzip', diskDigest=archive['digest'],
                diskMediaType=archive['mediaType'], diskCompressedBytes=archive['size'])


def check_delivery(app, home, image, init, prepared, receipts, app_start, official_bootstrap=False,
                   reference=None, expect_xz=False):
    received = {digest for method, digest, size, _, _ in receipts if method == 'GET' and size > 0}
    needed = set() if official_bootstrap else {desc['digest'] for desc in oci.objects(init)}
    app_gets = {digest for method, digest, size, begin, _ in receipts
                if method == 'GET' and size > 0 and begin >= app_start}
    if prepared:
        archive_key = 'compactArchive' if expect_xz else 'archive'
        required = [image[k] for k in ('index', 'manifest', 'config', 'artifact', archive_key)]
        alternative = image.get('archive' if expect_xz else 'compactArchive')
        if alternative and alternative['digest'] in app_gets:
            raise RuntimeError('Prepared delivery downloaded the alternative disk format')
        # The dual-format index embeds and authenticates the XZ manifest; its
        # parent digest binding is in the fetched backwards-compatible artifact.
        if expect_xz and 'data' not in image['compactArtifact']:
            raise RuntimeError('The compact manifest is missing its inline index data')
        if 'compactArtifact' in image and image['compactArtifact']['digest'] in app_gets:
            required.append(image['compactArtifact'])
        if {layer['digest'] for layer in image['layers']} & app_gets:
            raise RuntimeError('Prepared delivery unexpectedly fetched canonical OCI layers')
        if json.loads(run(['container', 'volume', 'ls', '--format', 'json'])):
            raise RuntimeError('Prepared foreground command left an Apple volume behind')
        layout = prepared_template(home, image, reference, expect_xz)
        destination = [init]
    else:
        if any(image[key]['digest'] in app_gets for key in ('archive', 'compactArchive') if key in image):
            raise RuntimeError('Stock Apple unexpectedly downloaded the supplemental root filesystem')
        required = list(oci.objects(image))
        snapshot = app / 'snapshots' / image['manifest']['digest'][7:] / 'snapshot'
        destination = [init, image]
    needed.update(desc['digest'] for desc in required)
    if needed - received:
        raise RuntimeError('Missing descriptor in measured HTTP responses')
    oci.verify_blobs(app / 'content/blobs/sha256', destination)
    return (layout if prepared else snapshot.stat()), {desc['digest'] for desc in required}


@contextlib.contextmanager
def private_fixture(opts, target):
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
        env = dict(PATH=os.environ['PATH'], HOME=str(home), XDG_CONFIG_HOME=str(config.parent),
                   CONTAINER_APP_ROOT=str(app), SKILLS_BOOTSTRAP='1' if opts.skills == 'full' else '0')
        exercise_plugins = opts.exercise_plugins and target != 'workbench'
        (project / 'first-command.sh').write_text(guest_script(target, opts.skills, opts.verify_both, exercise_plugins))
        if exercise_plugins:
            shutil.copyfile(Path(__file__).with_name('ai-plugin-probe.py'), project / 'ai-plugin-probe.py')
        oci.require_space(directory, opts.min_free_gib * 2**30)
        if any(app.iterdir()) or any(home.iterdir()):
            raise RuntimeError('Image store and HOME must both start empty')
        yield directory, app, home, project, config, env
    finally:
        release(directory, app, project)


def trial(case, images, kernel, server, kernel_desc, opts):
    name, target, ref = case
    mode = opts.case_modes.get(name, opts.mode)
    milestones = {} if opts.trace_stages else None
    prepared = name in opts.prepared
    with private_fixture(opts, target) as (directory, app, home, project, config, env):
        phase_file = phase_trace(directory, env, images[ref]) if opts.trace_stages else None
        init_ref = opts.vminit
        if not opts.official_bootstrap:
            init_ref = remote(server, images[opts.vminit])
            (config / 'config.toml').write_text(f'[vminit]\nimage = "{init_ref}"\n')
        image_ref = remote(server, images[ref])
        argv = command(target, image_ref.rsplit('/', 1)[0], mode, project)
        argv.append('apple_rootfs=y' if prepared else 'apple_rootfs=n')
        offset = len(server.snapshot())
        sampled_at = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()
        install = '--enable-kernel-install' if opts.official_bootstrap else '--disable-kernel-install'
        run(['container', 'system', 'start', '--app-root', str(app), install], env)
        if not owns(app):
            raise RuntimeError('Apple API server did not acquire the requested private root')
        registry_state = app / 'state.json'
        startup_images = json.loads(registry_state.read_bytes()) if registry_state.exists() else {}
        if opts.official_bootstrap:
            if not (app / 'kernels/default.kernel-arm64').is_file():
                raise RuntimeError('Official system start did not install its upstream default kernel')
            # Native container creation fetches vminit if the best-effort system
            # start left it absent. Let the real Make/VM path do that work.
            init_finished = None
        else:
            # Startup's loopback init pull is best-effort when HTTP autodetection fails.
            if init_ref not in startup_images:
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
        first_verified, tool = first_command(argv, env, opts.checkout, opts.verify_both and target != 'workbench',
                                             opts.exercise_plugins and target != 'workbench', milestones)
        ended = time.monotonic()
        receipts = server.snapshot()[offset:]
        installed_kernel = (app / 'kernels/default.kernel-arm64').resolve(strict=True)
        substrate = {}
        if opts.official_bootstrap:
            init, init_present, recommended = official_substrate(app, env, startup_images, opts.vminit)
            substrate = dict(**kernel_receipt(installed_kernel, recommended),
                             vminitImage=init, vminitPresentAfterSystemStart=init_present, bootstrapHTTPBodyBytes=None,
                             systemBootstrapSeconds=round(kernel_finished - started, 6))
        else:
            if hash_file(installed_kernel) != kernel_desc['digest']:
                raise RuntimeError('Installed kernel hash mismatch')
            init = images[opts.vminit]
        layout, app_digests = check_delivery(app, home, images[ref], init, prepared, receipts,
                                            kernel_finished, opts.official_bootstrap, image_ref, name in opts.expect_xz)
        if prepared:
            tool.update(disk_receipt(images[ref], name in opts.expect_xz))
        if phase_file:
            tool['stagesFromEmptySeconds'] = stage_receipt(phase_file, milestones, started, tool.get('diskTransport'))
        app_receipts = [event for event in receipts if event[3] >= kernel_finished and event[1] in app_digests]
        first_request = min(event[3] for event in app_receipts)
        bodies = [event for event in app_receipts if event[0] == 'GET' and event[2] > 0]
        last_response = max(event[4] for event in bodies)
        app_bytes = sum(event[2] for event in bodies)
        transfer_seconds = last_response - min(event[3] for event in bodies)
        if len(tool['versions']) != (2 if target == 'workbench' else 1):
            raise RuntimeError('Genuine guest CLI versions are missing')
        record_elapsed(tool, first_verified, started)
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



def guard_private_start(directory, env):
    # A checkout predating --app-root propagation must never initialize the
    # user's regular store. The wrapper checks argv and forwards it untouched.
    bindir = directory / 'bin'
    bindir.mkdir()
    wrapper = bindir / 'container'
    wrapper.write_text("""#!/bin/sh
if [ "$1" = system ] && [ "$2" = start ]; then
    previous=
    explicit_root=
    for argument do
        if [ "$previous" = --app-root ]; then explicit_root=$argument; fi
        previous=$argument
    done
    if [ "$explicit_root" != "$CONTAINER_APP_ROOT" ]; then
        echo 'Refusing system start outside the benchmark app root' >&2
        exit 1
    fi
    "$DF_REAL_APPLE_CLI" "$@" || exit $?
    state="$CONTAINER_APP_ROOT/state.json"
    if [ -f "$state" ]; then
        cp "$state" "$DF_BENCH_START_STATE" || exit 1
    else
        echo '{}' > "$DF_BENCH_START_STATE" || exit 1
    fi
    echo 'DF_HOST_SYSTEM_START' >&2
    exit 0
fi
exec "$DF_REAL_APPLE_CLI" "$@"
""")
    wrapper.chmod(0o700)
    env['DF_BENCH_START_STATE'] = str(directory / 'images-after-start.json')
    env['DF_REAL_APPLE_CLI'] = shutil.which('container', path=env['PATH'])
    env['PATH'] = str(bindir) + os.pathsep + env['PATH']


def direct_snapshot(app, home, image, init, prepared, reference=None, expect_xz=False):
    blobs = app / 'content/blobs/sha256'
    if not prepared:
        oci.verify_blobs(blobs, [init, image])
        if any(oci.digest_path(blobs, image[key]['digest']).exists()
               for key in ('archive', 'compactArchive') if key in image):
            raise RuntimeError('Stock Apple stored the supplemental archive')
        return (app / 'snapshots' / image['manifest']['digest'][7:] / 'snapshot').stat()
    oci.verify_blobs(blobs, [init])
    init_blobs = {d['digest'] for d in oci.objects(init)}
    for layer in image['layers']:
        if layer['digest'] not in init_blobs and oci.digest_path(blobs, layer['digest']).exists():
            raise RuntimeError('Prepared product unexpectedly stored canonical application layers')
    if json.loads(run(['container', 'volume', 'ls', '--format', 'json'])):
        raise RuntimeError('Prepared product left a guest volume behind')
    return prepared_template(home, image, reference, expect_xz)


def native_pinned_reference(app, reference, image):
    repo, tag = public_product_reference(reference)
    pin = tag.partition('@')[2]
    if not pin:
        return None
    # Apple normalizes tag@digest to repo@digest. Only consider the requested
    # repository in this trial's new private store.
    expected = {f'{repo}@{pin}', f'docker.io/{repo}@{pin}', reference, 'docker.io/' + reference}
    records = json.loads((app / 'state.json').read_bytes())
    matched = {key: value['digest'] for key, value in records.items() if key in expected}
    if not matched or set(matched.values()) != {image['index']['digest']}:
        raise RuntimeError('The private native store did not bind the public digest to the requested repository')
    return matched


def public_product_reference(reference):
    tagged, separator, digest = reference.partition('@')
    repo, colon, tag = tagged.rpartition(':')
    if (not colon or not tag or repo not in {'hinoshiba/workbench', 'hinoshiba/claude-codex'}
            or (separator and not re.fullmatch(r'sha256:[0-9a-f]{64}', digest))):
        raise ValueError('Expected an official hinoshiba image with a tag and optional sha256 digest')
    return repo, tag + separator + digest


def kernel_receipt(kernel, recommended, *, apple_rootfs=None, component_bytes=None):
    if kernel.name != Path(recommended['binaryPath']).name:
        raise RuntimeError('Installed kernel does not match the recommended binary')
    if component_bytes and apple_rootfs == 'n':
        raise RuntimeError('Unexpected compact kernel delivery with apple_rootfs=n')
    return dict(kernel=kernel_descriptor(kernel), kernelFilename=kernel.name,
                kernelDelivery='verified-kata-component' if component_bytes else 'native-recommended-bundle',
                kernelComponentBytes=component_bytes)


def direct_trial(case, image, opts, progress):
    name, target, ref = case
    mode = opts.case_modes.get(name, opts.mode)
    milestones = {} if opts.trace_stages else None
    prepared = name in opts.prepared
    checkout = opts.case_checkouts.get(name, opts.checkout)
    repository_name, tag = public_product_reference(ref)
    namespace = repository_name.rsplit('/', 1)[0]
    with private_fixture(opts, target) as (directory, app, home, project, _, env):
        guard_private_start(directory, env)
        phase_file = phase_trace(directory, env, image) if opts.trace_stages else None
        override = None if name in opts.default_delivery else ('y' if prepared else 'n')
        argv = command(target, namespace, mode, project, tag=tag, apple_rootfs=override, foreground=name in opts.foreground)
        sampled_at = datetime.now(timezone.utc).isoformat()
        progress['phase'] = 'guest-command'
        started = time.monotonic()
        first, tool = first_command(argv, env, checkout, opts.verify_both and target != 'workbench',
                                    opts.exercise_plugins and target != 'workbench', milestones)
        ended = time.monotonic()
        progress['phase'] = 'verify-native-service'
        startup_state = Path(env['DF_BENCH_START_STATE'])
        if not startup_state.is_file():
            raise RuntimeError('Make did not start the private Apple root')
        if len(tool['versions']) != (2 if target == 'workbench' else 1):
            raise RuntimeError('Genuine guest CLI versions are missing')
        record_elapsed(tool, first, started)
        kernel = (app / 'kernels/default.kernel-arm64').resolve(strict=True)
        init, init_present, recommended = official_substrate(app, env, json.loads(startup_state.read_bytes()), opts.vminit)
        tool['vminitPresentAfterSystemStart'] = init_present
        substrate = kernel_receipt(kernel, recommended, apple_rootfs=override,
                                   component_bytes=tool.pop('verifiedCompactKernelBytes', None))
        progress['phase'] = 'verify-disk'
        layout = direct_snapshot(app, home, image, init, prepared, ref, name in opts.expect_xz)
        if prepared:
            tool.update(disk_receipt(image, name in opts.expect_xz))
        if phase_file:
            progress['phase'] = 'verify-trace'
            tool['stagesFromEmptySeconds'] = stage_receipt(phase_file, milestones, started, tool.get('diskTransport'))
        if not prepared and '@' in ref:
            tool['nativeStoredReferences'] = native_pinned_reference(app, ref, image)
        # No relay is on either native network path. Unknown totals are kept
        # null so that later analysis cannot mistake them for measured zeroes.
        return dict(condition=name, publisher='direct-public-docker-hub', startedAtUTC=sampled_at,
                    emptyHome=True, emptyApplicationRoot=True, delivery='prepared-ext4' if prepared else 'stock-oci',
                    vmImageSnapshotAllocatedBytes=layout.st_blocks * 512, vmImageSnapshotLogicalBytes=layout.st_size,
                    target=target, aiMode=mode if target != 'workbench' else None, image=ref,
                    makeTarget='all' if name in opts.foreground else 'test', appleRootfsArgument=override, imageManifest=image['manifest']['digest'], confirmedIndex=image['index']['digest'],
                    **substrate, vminitImage=init,
                    startAndInitSeconds=None, kernelSeconds=None, bootstrapHTTPBodyBytes=None,
                    imagePullAndUnpackSeconds=None, applicationHTTPBodyBytes=None, applicationGETWindowSeconds=None,
                    applicationPayloadMbps=None, lastAppHTTPResponseToCommandSeconds=None, responseBodyBytes=None,
                    firstAppRequestToCommandSeconds=None, httpReceipts=[], **tool,
                    firstCommandFromEmptySeconds=round(first - started, 6), exitFromEmptySeconds=round(ended - started, 6))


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
    p.add_argument('--vminit', help='select a relay VM init, or assert the expected official VM init reference')
    p.add_argument('--kernel', type=Path, help='installed Apple-compatible Linux kernel binary')
    p.add_argument('--official-bootstrap', action='store_true',
                   help='let the official CLI fetch its recommended upstream kernel and GHCR vminit directly')
    p.add_argument('--direct-product', action='store_true',
                   help='call normal Make on official Docker Hub tags, with real upstream service bootstrap and no relay')
    p.add_argument('--public-metadata-cache', type=Path, metavar='DIR',
                   help='rehash immutable untimed OCI metadata in a private directory for direct @sha256 cases')
    p.add_argument('--scratch', type=Path, default=Path('/private/tmp'))
    p.add_argument('--checkout', type=Path, default=REPO)
    p.add_argument('--case-checkout', action='append', nargs=2, default=[], metavar=('LABEL', 'CHECKOUT'),
                   help='use a frozen product checkout for this direct public case; the guest probe stays identical')
    p.add_argument('--samples', type=int, default=3)
    p.add_argument('--min-free-gib', type=int, default=12)
    modes = ('latest', 'on-demand', 'on-demand-latest', 'cached')
    p.add_argument('--mode', choices=modes, default='on-demand')
    p.add_argument('--publisher-mbps', type=float, default=0,
                   help='aggregate decimal Mbit/s limit for application response bodies, zero means unlimited')
    p.add_argument('--public', action='append', default=[], metavar='LABEL',
                   help='stream immutable application objects from public Docker Hub over anonymous HTTPS')
    p.add_argument('--public-index', action='append', nargs=2, default=[], metavar=('IMAGE', 'SHA256'),
                   help='select this immutable Docker Hub index even after the public tag moves')
    p.add_argument('--prepared', action='append', default=[], metavar='LABEL',
                   help='use the product apple_rootfs=y path for this case; inventory must include its artifact')
    p.add_argument('--trace-stages', action='store_true',
                   help='record host HTTP, disk, native CLI and guest installation milestones without retaining command lines')
    p.add_argument('--expect-xz', action='append', default=[], metavar='LABEL',
                   help='require the compact XZ archive for a prepared case and reject use of its gzip sibling')
    p.add_argument('--default-delivery', action='append', default=[], metavar='LABEL',
                   help='omit apple_rootfs for a direct public case, still verifying the expected delivery')
    p.add_argument('--foreground', action='append', default=[], metavar='LABEL',
                   help='run ordinary make for a direct public case; Workbench uses daemon=n to exit after its command')
    p.add_argument('--case-mode', action='append', nargs=2, default=[], metavar=('LABEL', 'MODE'),
                   help='override the AI mode for one condition, recorded per sample')
    p.add_argument('--verify-both', '--verify-claude', action='store_true',
                   help='after first AI timing, run the other real CLI and verify its full plugins in the same VM')
    p.add_argument('--exercise-plugins', action='store_true',
                   help='after both AI commands, exercise the enabled plugins offline as the guest user')
    p.add_argument('--skills', choices=('full', 'minimal'), default='full')
    p.add_argument('--output', type=Path, required=True)
    opts = p.parse_args()
    with failure_receipt(opts.output) as progress:
        measure(opts, p, progress)


def measure(opts, p, progress):
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        p.error('this benchmark requires a native Apple silicon login')
    if not math.isfinite(opts.publisher_mbps) or opts.publisher_mbps < 0:
        p.error('--publisher-mbps must be finite and nonnegative')
    if (opts.samples <= 0 or opts.min_free_gib <= 0 or bool(opts.inventory) != bool(opts.inventory_blobs)
            or any(c[1] not in ('workbench', 'codex', 'claude') for c in opts.case)):
        p.error('expected positive limits, workbench/codex/claude targets and both inventory options together')
    if opts.exercise_plugins and (not opts.verify_both or opts.skills != 'full'
                                  or any(target == 'workbench' for _, target, _ in opts.case)):
        p.error('--exercise-plugins requires AI targets, --verify-both and --skills full')
    if opts.public_metadata_cache and not opts.direct_product:
        p.error('--public-metadata-cache requires --direct-product')
    if opts.direct_product:
        opts.official_bootstrap = True
        if opts.publisher_mbps or any(label not in opts.public for label, _, _ in opts.case):
            p.error('--direct-product requires --public for every official hinoshiba tag and an unlimited link')
        try:
            for _, _, reference in opts.case:
                public_product_reference(reference)
        except ValueError as error:
            p.error(str(error))
    if opts.official_bootstrap and (opts.kernel or (opts.vminit and not OFFICIAL_INIT.fullmatch(opts.vminit))):
        p.error('--official-bootstrap requires the native default kernel and a versioned official vminit')
    opts.case_modes = dict(opts.case_mode)
    labels = {case[0] for case in opts.case}
    opts.case_checkouts = {label: Path(path).resolve() for label, path in opts.case_checkout}
    if (len(opts.case_checkouts) != len(opts.case_checkout) or set(opts.case_checkouts) - labels
            or (opts.case_checkouts and not opts.direct_product)):
        p.error('--case-checkout requires a distinct direct public case')
    if set(opts.public) - labels:
        p.error('--public requires a known case label')
    if set(opts.prepared) - labels:
        p.error('--prepared requires a known case label')
    if set(opts.expect_xz) - set(opts.prepared):
        p.error('--expect-xz requires a case listed in --prepared')
    if opts.expect_xz:
        opts.trace_stages = True
    if opts.default_delivery and (not opts.direct_product or set(opts.default_delivery) - labels):
        p.error('--default-delivery needs a direct public case')
    if opts.foreground and (not opts.direct_product or set(opts.foreground) - labels):
        p.error('--foreground needs a direct public case')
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
        if not opts.vminit:
            try:
                opts.vminit = relay_init_reference(opts.source_store, supplement)
            except ValueError as error:
                p.error(str(error))
        refs[opts.vminit] = None
    public_refs = {ref for label, _, ref in opts.case if label in opts.public}
    pinned = dict(opts.public_index)
    if len(pinned) != len(opts.public_index) or set(pinned) - public_refs:
        p.error('each --public-index needs a distinct --public image reference')
    if public_refs & {ref for label, _, ref in opts.case if label not in opts.public}:
        p.error('one image reference must use the same source for every case in this invocation')
    public = {}
    if public_refs:
        from cold_public_registry import PublicImage
        public = {ref: PublicImage(opts.checkout, ref, metadata_cache=opts.public_metadata_cache) for ref in public_refs}
    images = {}
    for ref in refs:
        if ref in public:
            images[ref] = public[ref].inventory(pinned.get(ref))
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
    if any('compactArchive' not in images[ref] for label, _, ref in opts.case if label in opts.expect_xz):
        p.error('Every XZ case requires an augmented image index')
    if opts.official_bootstrap:
        anonymous = {'ghcr.io'}
        if opts.direct_product:
            anonymous.update(('docker.io', 'index.docker.io', 'registry-1.docker.io'))
        if anonymous.intersection(run(['container', 'registry', 'ls', '--quiet']).splitlines()):
            p.error('Anonymous native access requires a login with no Apple registry credentials for the sources')
    registry = (contextlib.nullcontext((None, None)) if opts.direct_product else
                source_registry(images, paths, kernel, prepared_refs - stock_refs, public, opts.vminit, opts.publisher_mbps))
    with reserve_login(), registry as (server, kernel_desc):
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
        if opts.trace_stages:
            report['benchmarkSources']['cold_phase_trace.py'] = hash_file(Path(__file__).with_name('cold_phase_trace.py'))
        if opts.case_checkouts:
            report['caseCheckouts'] = {
                label: dict(commit=run(['git', 'rev-parse', 'HEAD'], checkout=path).strip(),
                            launcherSources=launcher_sources(path)) for label, path in opts.case_checkouts.items()}
        if opts.exercise_plugins and any(opts.case_modes.get(name, opts.mode) in ('latest', 'on-demand-latest')
                                         for name, _, _ in opts.case):
            report['npmLatestVersions'] = npm_latest_versions()
        if opts.exercise_plugins:
            report['benchmarkSources']['ai-plugin-probe.py'] = hash_file(Path(__file__).with_name('ai-plugin-probe.py'))
        if pinned:
            report['requestedPublicIndexes'] = pinned
        if opts.official_bootstrap:
            report['bootstrapSource'] = 'upstream-apple-cli-defaults'
        if any(source.metadata is not None for source in public.values()):
            report['publicPreflightMetadata'] = 'rehash-pinned-bytes'
        if opts.direct_product:
            report['bootstrapSource'] = 'direct-product-selected-kernel'
            report['metricsOrigin'] = 'immediately before the public image make command recorded by makeTarget'
        for i in range(opts.samples):
            for case in (opts.case if i % 2 == 0 else reversed(opts.case)):
                progress.update(sample=i + 1, caseOrdinal=opts.case.index(case) + 1, target=case[1],
                                makeTarget='all' if case[0] in opts.foreground else 'test', phase='before-trial')
                if case[2] in public:
                    # Charge each run for obtaining its own anonymous bearer.
                    public[case[2]].client.token = None
                checkout = opts.case_checkouts.get(case[0], opts.checkout)
                fingerprint = report.get('caseCheckouts', {}).get(case[0], report)['launcherSources']
                if launcher_sources(checkout) != fingerprint:
                    raise RuntimeError('Launcher sources changed between samples')
                if opts.direct_product:
                    source = public[case[2]]
                    expected = images[case[2]]
                    if source.current_index()[0] != expected['index']['digest']:
                        raise RuntimeError('Public tag moved before the direct product trial')
                    progress['phase'] = 'direct-launch'
                    result = direct_trial(case, expected, opts, progress)
                    progress['phase'] = 'post-launch-index'
                    if source.current_index()[0] != expected['index']['digest']:
                        raise RuntimeError('Public tag moved during the direct product trial')
                else:
                    progress['phase'] = 'registry-launch'
                    result = trial(case, images, kernel, server, kernel_desc, opts)
                progress['phase'] = 'post-launch-verification'
                if launcher_sources(checkout) != fingerprint:
                    raise RuntimeError('Launcher sources changed during a sample')
                if opts.exercise_plugins:
                    if result['aiMode'] in ('latest', 'on-demand-latest'):
                        verify_latest(result, report['npmLatestVersions'])
                        if npm_latest_versions() != report['npmLatestVersions']:
                            raise RuntimeError('The public npm latest releases changed during the measurements')
                    if hash_file(Path(__file__).with_name('ai-plugin-probe.py')) != report['benchmarkSources']['ai-plugin-probe.py']:
                        raise RuntimeError('The guest plugin probe changed during the measurements')
                    if report['trials'] and any(report['trials'][0][key] != result[key] for key in ('aiVersions', 'offlinePlugins')):
                        raise RuntimeError('The CLI versions or installed plugins changed during the measurements')
                if opts.official_bootstrap:
                    init = result['vminitImage']
                    if report['vminit'] and report['vminit'] != init['reference']:
                        raise RuntimeError('Official VM init reference changed between trials')
                    expected_init = report['images'].setdefault(init['reference'], init)
                    if init != expected_init or (report['kernel'] and result['kernel'] != report['kernel']):
                        raise RuntimeError('Official kernel or vminit changed between trials')
                    report.update(vminit=init['reference'], kernel=result['kernel'], kernelFilename=result['kernelFilename'])
                report['trials'].append(dict(sample=i + 1, privateServiceStopped=True, privateStoreRemoved=True, **result))
                progress['phase'] = 'write-success'
                with tempfile.NamedTemporaryFile(dir=opts.output.parent, mode='w', delete=False) as output:
                    json.dump(report, output, indent=2)
                    output.write('\n')
                os.replace(output.name, opts.output)
                print(case[0], case[1], result['firstCommandFromEmptySeconds'], result['versions'], flush=True)


if __name__ == '__main__':
    # Let a normal SIGTERM unwind the same ownership-checked cleanup as Ctrl-C.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
