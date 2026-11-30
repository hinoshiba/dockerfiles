#!/usr/bin/env python3
"""Observe which real engine runs identical Docker argv in a regular named workbench."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
CHILD = 'alpine:3.22'


def records():
    return json.loads(subprocess.check_output(['container', 'ls', '--format', 'json']))


def docker_children():
    listing = subprocess.check_output(['docker', 'ps', '--quiet', '--filter', 'ancestor=' + CHILD], text=True)
    return set(listing.splitlines())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='source-matched local namespace/workbench:tag')
    options = parser.parse_args()
    repository, tag = options.image.rsplit(':', 1)
    creator, name = repository.rsplit('/', 1)
    if name != 'workbench':
        parser.error('expect a workbench image')
    endpoint = subprocess.check_output(['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'],
                                       text=True).strip()
    if not endpoint.startswith('unix://'):
        parser.error('select a local Docker socket')
    for command in (['container', 'image', 'inspect'], ['docker', 'image', 'inspect']):
        subprocess.run([*command, CHILD], check=True, stdout=subprocess.DEVNULL)
    cname = 'df-routing-' + uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory(prefix='df-routing-', dir='/private/tmp') as directory:
        env = {'PATH': os.environ['PATH'], 'HOME': directory, 'LC_ALL': 'C'}
        make = [shutil.which('make'), '-C', str(ROOT), 'engine=apple', 'target=workbench', 'creater=' + creator,
                'tag=' + tag, 'cname=' + cname, 'work_dir=' + directory, 'docker_socket=' + endpoint[7:],
                'ssh_files=n', 'ssh_agent=n', 'auto_install=n']
        def invoke(*args):
            return subprocess.run([*make, *args], env=env, check=True, timeout=120)

        base = 'docker run --rm --read-only --network none ' + CHILD
        try:
            invoke('start')
            record = json.loads(subprocess.check_output(['container', 'inspect', cname]))[0]
            session = record['configuration']['labels']['io.github.hinoshiba.native-session']
            invoke('attach', 'cmd=test -S /run/dockerfiles-native.sock && docker compose version')
            cases = [('Apple', base, []), ('Docker', 'WORKBENCH_DOCKER_BACKEND=docker ' + base, []),
                     ('Docker', base, ['docker_backend=docker'])]
            for expected, command, overrides in cases:
                existing = docker_children()
                with subprocess.Popen([*make, 'attach', *overrides, 'cmd=' + command + ' sleep 3'], env=env) as proc:
                    observed = set()
                    while proc.poll() is None:
                        if docker_children() - existing:
                            observed.add('Docker')
                        for row in records():
                            conf = row['configuration']
                            if conf['id'] != cname and conf.get('labels', {}).get('io.github.hinoshiba.native-session') == session:
                                observed.add('Apple')
                        time.sleep(0.12)
                    if proc.returncode or observed != {expected}:
                        raise RuntimeError(f'{command}: exit {proc.returncode}, observed {observed}, expected {expected}')
                print(f'{expected} selected for {command}', flush=True)
            invoke('attach', 'cmd=' + base + ' false || test "$?" = 1')
        finally:
            invoke('stop')
        path = Path('/tmp') / session
        for _ in range(50):
            if not path.exists():
                break
            time.sleep(0.1)
        assert not path.exists(), 'broker did not exit with its detached workbench'
        try:
            invoke('start', 'docker_backend=docker')
            invoke('attach', 'cmd=test ! -S /run/dockerfiles-native.sock && docker version >/dev/null')
        finally:
            invoke('stop')
    print('Automatic routing, both overrides, original status and broker lifetime passed.')


if __name__ == '__main__':
    main()
