#!/usr/bin/env python3
"""Time default Make and attach on the same nonroot Docker Workbench across revisions."""
import argparse
import json
import os
import re
from pathlib import Path
import secrets
import statistics
import subprocess
import tempfile
import time


REPO = Path(__file__).resolve().parents[1]
PRE_APPLE = '77a137c6d1b92c859c4bf77940b371d641a48d28'
PROBE = '''set -eu
test "$(id -u)" = "$1"
test -S /var/run/docker.sock
test -w "$HOME/.vim"
cargo --version >/dev/null
printf 'DF_DOCKER_%s\\n' READY
'''


def output(command, **kwargs):
    return subprocess.check_output(command, text=True, **kwargs).strip()


def snapshot(revision, destination):
    sha = output(['git', '-C', str(REPO), 'rev-parse', '--verify', revision + '^{commit}'])
    destination.mkdir()
    with tempfile.TemporaryFile() as archive:
        subprocess.run(['git', '-C', str(REPO), 'archive', sha], stdout=archive, check=True)
        archive.seek(0)
        subprocess.run(['tar', '-xf', '-', '-C', str(destination)], stdin=archive, check=True)
    return sha


def measure(checkout, base, action, probe, env):
    options = list(base)
    if probe:
        command = '/bin/sh "$HOME/work/benchmark-probe.sh" ' + str(os.getuid())
        if not (checkout / 'scripts/launch.py').exists():
            # The original Makefile runs an explicit attach command as root. Its
            # normal guest wrapper performs the same nonroot handoff as the new Make.
            command = '/usr/local/bin/exec_user.sh /bin/sh ' + str(probe) + ' ' + str(os.getuid())
        options.append('cmd=' + command)
    master, slave = os.openpty()
    try:
        started = time.monotonic()
        result = subprocess.run(['make', '-s', *options, *([action] if action else [])], cwd=checkout,
                                stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=env, timeout=300)
        elapsed = time.monotonic() - started
    finally:
        os.close(slave)
        os.close(master)
    lines = result.stdout.decode(errors='replace').splitlines()
    if result.returncode or (probe and 'DF_DOCKER_READY' not in lines):
        raise RuntimeError(f'{action or "make"} failed to run the guest probe: {lines[-6:]}')
    return round(elapsed, 6)


def benchmark(args, scratch):
    context = os.environ.get('DOCKER_CONTEXT')
    endpoint = os.environ.get('DOCKER_HOST') if not context else None
    if not endpoint:
        endpoint = output(['docker', 'context', 'inspect', *([context] if context else []),
                           '--format', '{{.Endpoints.docker.Host}}'])
    if not endpoint.startswith('unix://') or os.getuid() == 0:
        raise ValueError('Run as a nonroot user on a local Docker daemon with host bind mounts')
    if not re.fullmatch(r'[a-z0-9][a-z0-9_.:/-]*/workbench:[\w][\w.-]{0,127}(?:@sha256:[0-9a-f]{64})?', args.image, re.ASCII):
        raise ValueError('Use a tagged Workbench such as hinoshiba/workbench:latest')
    creator, tag = args.image.rsplit('/workbench:', 1)
    sources = {'historical': args.baseline, 'candidate': args.candidate}
    if args.previous:
        sources['previous'] = args.previous
    revisions = {label: snapshot(ref, scratch / label) for label, ref in sources.items()}
    name = 'df-docker-timing-' + secrets.token_hex(10)
    home = scratch / 'home'
    work = home / 'work'
    work.mkdir(parents=True)
    probe = work / 'benchmark-probe.sh'
    probe.write_text(PROBE)
    env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'DOCKER_HOST': endpoint, 'LC_ALL': 'C'}
    base = ['target=workbench', 'engine=docker', 'creater=' + creator, 'tag=' + tag, 'cname=' + name,
            'work_dir=' + str(work)]
    docker = ['docker', '--host', endpoint]
    rows = []
    try:
        measure(scratch / 'candidate', base, 'start', None, env)
        container = output([*docker, 'inspect', '--type', 'container', '--format', '{{.Id}}', name])
        image = output([*docker, 'inspect', '--format', '{{.Image}}', container])
        for index in range(args.pairs + 1):
            labels = list(sources)
            offset = index % len(labels)
            labels = labels[offset:] + labels[:offset]
            actions = ('', 'attach') if index % 2 else ('attach', '')
            for label in labels:
                for action in actions:
                    seconds = measure(scratch / label, base, action, probe, env)
                    if index:
                        rows.append(dict(pair=index, source=label, action=action or 'make', seconds=seconds))
                        print(f'{label} {action or "make"} {seconds:.3f}s', flush=True)
        if output([*docker, 'image', 'inspect', '--format', '{{.Id}}', args.image]) != image:
            raise RuntimeError('Image tag moved during comparison')
        return dict(revisions=revisions, image=args.image, imageId=image, engineVersion=output(
            [*docker, 'version', '--format', '{{.Server.Version}}']), samples=rows, medians={
                label: {action: statistics.median(r['seconds'] for r in rows
                                                  if r['source'] == label and r['action'] == action)
                        for action in ('make', 'attach')} for label in sources})
    finally:
        # A start can fail after creating its guest. Its unique test bind also
        # establishes ownership if Docker never returned its ID to the caller.
        record = subprocess.run([*docker, 'inspect', '--type', 'container', name], capture_output=True)
        if record.returncode == 0:
            info = json.loads(record.stdout)[0]
            if any(m['Destination'] == str(work) for m in info['Mounts']):
                subprocess.run([*docker, 'rm', '-f', info['Id']], check=True, stdout=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', default=PRE_APPLE)
    parser.add_argument('--candidate', default='HEAD')
    parser.add_argument('--previous', help='optional third revision for the incremental change')
    parser.add_argument('--image', default='hinoshiba/workbench:latest')
    parser.add_argument('--pairs', type=int, default=7)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error('pairs must be positive')
    tmp = '/private/tmp' if Path('/private/tmp').is_dir() else '/tmp'
    with tempfile.TemporaryDirectory(prefix='df-docker-timing-', dir=tmp) as directory:
        report = benchmark(args, Path(directory).resolve())
    args.output.write_text(json.dumps(report, indent=2) + '\n')


if __name__ == '__main__':
    main()
