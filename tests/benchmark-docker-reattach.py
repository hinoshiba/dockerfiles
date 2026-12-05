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

from docker_benchmark import local_endpoint, output, snapshot


PRE_APPLE = '77a137c6d1b92c859c4bf77940b371d641a48d28'
# These two measured guests preserve the host Docker socket's owner and mode.
# Their immutable references are passed through Make on every invocation.
MULTIARCH_DIGEST = 'sha256:9056787be00dbd6700b36086fa0587d0fc74b8ea93393637f8fe8edad4ca9b44'
MAC_MEASUREMENT_DIGEST = 'sha256:f3dc9bb915f0225b040574a818a0fa5dc81bb28fb196f551b7bc4b15ccf014c2'
DEFAULT_IMAGE = 'hinoshiba/workbench:202648@' + MULTIARCH_DIGEST
PROBE = '''set -eu
test "$(id -u)" = "$1"
test -S /var/run/docker.sock
test -w "$HOME/.vim"
cargo --version >/dev/null
printf 'DF_DOCKER_%s\\n' READY
'''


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


def verified_guest_tag(image):
    match = re.fullmatch(r'hinoshiba/workbench:([\w][\w.-]{0,127}@(sha256:[0-9a-f]{64}))', image, re.ASCII)
    if not match or match[2] not in (MULTIARCH_DIGEST, MAC_MEASUREMENT_DIGEST):
        raise ValueError('The host-socket benchmark requires a verified immutable Workbench image. '
                         'Use the default image or benchmark a historical guest with benchmark-docker-first-usable.py.')
    return match[1]


def benchmark(args, scratch):
    tag = verified_guest_tag(args.image)
    endpoint = local_endpoint()
    if os.getuid() == 0:
        raise ValueError('Run the Workbench benchmark as a nonroot account')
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
    base = ['target=workbench', 'engine=docker', 'creater=hinoshiba', 'tag=' + tag, 'cname=' + name]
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
            raise RuntimeError('The retained guest did not use the verified image')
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
    parser.add_argument('--image', default=DEFAULT_IMAGE, help='verified immutable Workbench image')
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
