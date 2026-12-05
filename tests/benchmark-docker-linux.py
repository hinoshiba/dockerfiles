#!/usr/bin/env python3
"""Time normal Workbench Make commands on one disposable, initially empty Linux daemon."""
import argparse
import json
import os
from pathlib import Path
import platform
import pwd
import re
import secrets
import subprocess
import tempfile
import time


def output(*command):
    return subprocess.check_output(command, text=True).strip()


def measure(checkout, home, tag):
    proof = secrets.token_hex(12)
    work = home / 'work'
    env = {'PATH': os.environ['PATH'], 'HOME': str(home), 'LC_ALL': 'C',
           'USER': pwd.getpwuid(os.getuid()).pw_name}
    log = []

    def make(*args):
        run = subprocess.run(['make', *args], cwd=checkout, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, timeout=1200)
        log.append(run.stdout)
        if run.returncode:
            raise RuntimeError(run.stdout[-4000:])

    wall_start = time.time()
    started = time.perf_counter()
    make('install')
    installed = time.perf_counter()
    script = work / 'verify-ready.sh'
    script.write_text('#!/bin/sh\nset -eu\ntest "$(id -u)" -ne 0\ngit --version\n'
                      'docker version --format "{{.Server.Version}}"\n'
                      f'printf %s {proof} > "{work}/result"\n')
    make('test', 'target=workbench', 'tag=' + tag, 'cmd=/bin/sh ' + str(script))
    ended = time.perf_counter()
    marker = work / 'result'
    if not marker.exists() or marker.read_text() != proof or marker.stat().st_uid != os.getuid():
        raise RuntimeError('Expected a fresh marker owned by the host user.\n' + log[-1][-2000:])
    timings = {'installSeconds': round(installed - started, 3),
               'launchSeconds': round(ended - installed, 3), 'totalSeconds': round(ended - started, 3)}
    events = output('docker', 'events', '--since', f'{wall_start:.6f}', '--until', f'{time.time():.6f}',
                    '--format', '{{json .}}')
    # Only this probe runs on the empty daemon. The pull event includes download and extraction.
    for line in events.splitlines():
        event = json.loads(line)
        kind = (event.get('Type'), event.get('Action'))
        phase = {('image', 'pull'): 'imageReadySeconds', ('container', 'start'): 'containerStartSeconds'}.get(kind)
        if phase:
            timings[phase] = round(event['timeNano'] / 1e9 - wall_start, 3)
    return timings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, required=True)
    parser.add_argument('--tag', required=True, help='week@sha256:platform-manifest')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9]{6}@sha256:[a-f0-9]{64}', args.tag):
        parser.error('an immutable weekly Workbench tag and manifest digest are required')
    if (os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or platform.system() != 'Linux'
            or os.getuid() == 0 or not Path('/var/run/docker.sock').is_socket()):
        parser.error('use a disposable hosted Linux runner; the historical entrypoint changes socket ownership')
    if os.environ.get('DOCKER_HOST') or output('docker', 'context', 'show') != 'default':
        parser.error('the reference Makefile mounts the local default Docker socket')
    if output('docker', 'image', 'ls', '-aq') or output('docker', 'ps', '-aq'):
        parser.error('each cold trial requires a fresh runner with an empty daemon')
    info = json.loads(output('docker', 'info', '--format', '{{json .}}'))
    result = {'checkout': output('git', '-C', str(args.checkout), 'rev-parse', 'HEAD'),
              'image': 'hinoshiba/workbench:' + args.tag, 'architecture': info['Architecture'],
              'cpuModel': output('lscpu', '--json'), 'server': info['ServerVersion'], 'storageDriver': info['Driver'],
              'storageDriverStatus': info.get('DriverStatus'), 'cpus': info['NCPU'],
              'runnerImage': os.environ.get('ImageVersion'), 'engineMemoryBytes': info['MemTotal']}
    cpu = json.loads(result.pop('cpuModel'))['lscpu']
    result['cpuModel'] = next(row['data'] for row in cpu if row['field'] == 'Model name:')
    with tempfile.TemporaryDirectory(prefix='docker-workbench-bench-') as directory:
        root = Path(directory)
        for home in (root / 'first', root / 'second'):
            home.mkdir()
        result['emptyImageEmptyHome'] = measure(args.checkout, root / 'first', args.tag)
        result['cachedImageEmptyHome'] = measure(args.checkout, root / 'second', args.tag)
        result['cachedImageReusedHome'] = measure(args.checkout, root / 'second', args.tag)
    image = json.loads(output('docker', 'image', 'inspect', result['image']))[0]
    result.update(imageConfig=image['Id'], layerCount=len(image['RootFS']['Layers']),
                  dockerImageSizeBytes=image['Size'])
    if args.tag.split('@')[1] not in [ref.split('@')[-1] for ref in image['RepoDigests']]:
        raise RuntimeError('running image did not match requested digest')
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(args.output.read_text())


if __name__ == '__main__':
    main()
