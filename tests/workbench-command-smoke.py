#!/usr/bin/env python3
"""Exercise Make's Workbench user and cwd through a named Docker or Apple guest."""
import argparse
import http.client
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid

from apple_runtime_smoke import split_image

REPO = Path(__file__).resolve().parents[1]


def available_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


def check_loopback(engine, env, name, port, marker):
    if engine == 'docker':
        address = subprocess.check_output(['docker', 'port', name, f'{port}/tcp'], env=env, text=True)
        if address.splitlines() != [f'127.0.0.1:{port}']:
            raise RuntimeError(f'Unexpected Docker port publication: {address!r}')
    else:
        [record] = json.loads(subprocess.check_output(['container', 'inspect', '--', name], env=env))
        published = record['configuration']['publishedPorts']
        bindings = [(p['hostAddress'], p['hostPort'], p['containerPort'], p['proto'], p['count'])
                    for p in published]
        if bindings != [('127.0.0.1', port, port, 'tcp', 1)]:
            raise RuntimeError(f'Unexpected Apple port publication: {bindings!r}')

    deadline = time.monotonic() + 30
    while True:
        client = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            client.request('GET', '/marker')
            response = client.getresponse()
            if response.status != 200 or response.read(len(marker) + 1) != marker:
                raise RuntimeError('Loopback port did not serve the test guest marker')
            return
        except (ConnectionError, socket.timeout, TimeoutError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(.2)
        finally:
            client.close()


def record_cache_policy(env, scratch):
    cli = shutil.which('docker', path=env['PATH'])
    directory = scratch / 'docker-cli'
    directory.mkdir()
    events = directory / 'policy.log'
    shim = directory / 'docker'
    if cli is None:
        raise RuntimeError('Docker CLI not found')
    shim.write_text("""#!/bin/sh
case "$1" in
    pull) echo pull >> "$WORKBENCH_POLICY_LOG" ;;
    run)
        for arg in "$@"; do
            if [ "$arg" = --pull=missing ]; then
                echo cached >> "$WORKBENCH_POLICY_LOG"
                break
            fi
        done ;;
esac
""" + 'exec ' + shlex.quote(cli) + ' "$@"\n')
    shim.chmod(0o700)
    env.update(PATH=str(directory) + os.pathsep + env['PATH'], WORKBENCH_POLICY_LOG=str(events))
    return events


def exercise(engine, image, home):
    creator, target, tag = split_image(image)
    if target != 'workbench':
        raise ValueError('Supply a tagged Workbench image')
    home.mkdir()
    project = home / 'work' / "nested space; $(literal)'s"
    project.mkdir(parents=True)
    env = dict(os.environ, HOME=str(home))
    if engine == 'docker' and (env.get('DOCKER_CONTEXT') or not env.get('DOCKER_HOST')):
        # The isolated HOME has no Docker contexts. Resolve the caller's selected
        # daemon before switching homes, just as the Workbench screen smoke does.
        endpoint = subprocess.check_output(
            ['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], text=True).strip()
        env.pop('DOCKER_CONTEXT', None)
        env['DOCKER_HOST'] = endpoint
    events = None
    if engine == 'docker' and env.get('DOCKER_TEST_EXPECT_PIN_REUSE') == '1':
        events = record_cache_policy(env, home.parent)
    name = 'workbench-command-' + uuid.uuid4().hex
    make = ['make', '--no-print-directory', '-C', str(REPO), 'target=workbench', 'engine=' + engine,
            'creater=' + creator, 'tag=' + tag, 'cname=' + name, 'auto_install=n',
            'apple_rootfs=n', 'docker_socket=n', 'ssh_agent=n', 'ssh_files=n', 'gpg_files=n']

    def invoke(action, *options, stdin=''):
        try:
            return subprocess.check_output([*make, action, *options], env=env, input=stdin, text=True,
                                           stderr=subprocess.PIPE, timeout=180)
        except subprocess.CalledProcessError as error:
            sys.stderr.write(error.stdout)
            sys.stderr.write(error.stderr)
            raise

    def check(output, directory, uid):
        if output.splitlines()[-3:] != ['workbench-command', str(directory), str(uid)]:
            raise RuntimeError(f'Unexpected guest working directory or user: {output[-500:]!r}')

    record = "printf '%s\\n' workbench-command; pwd; id -u"
    try:
        check(invoke('test', 'workdir=' + str(project), 'cmd=' + record), project, os.getuid())
        webroot = home / 'work' / 'http'
        webroot.mkdir()
        marker = uuid.uuid4().hex.encode()
        (webroot / 'marker').write_bytes(marker)
        for attempt in range(3):
            port = available_port()
            server = shlex.join(['python3', '-m', 'http.server', str(port), '--bind', '0.0.0.0',
                                 '--directory', str(webroot)])
            try:
                invoke('start', f'port={port}', 'cmd=exec ' + server, 'autorm=n')
                break
            except subprocess.CalledProcessError as error:
                detail = error.stderr.lower()
                if attempt == 2 or not any(text in detail for text in ('already in use', 'already allocated')):
                    raise
                # Another process claimed the port between selection and publication.
                invoke('stop')
        check_loopback(engine, env, name, port, marker)
        check(invoke('attach', 'work_dir=' + str(project), 'cmd=' + record), project, os.getuid())
        check(invoke('attach', 'workdir=' + str(project), 'root=y', 'cmd=' + record), project, 0)
        check(invoke('attach', 'work_dir=' + str(project), stdin=record + '\n'), project, os.getuid())
        check(invoke('attach', 'cmd=' + record), home, os.getuid())
        invoke('stop')
        invoke('start', 'root=y', 'work_dir=' + str(project), 'cmd=exec sleep 120', 'autorm=n')
        check(invoke('attach', 'cmd=' + record), project, 0)
        check(invoke('attach', 'root=y', 'cmd=' + record), project, 0)
        check(invoke('attach', 'work_dir=' + str(webroot), 'cmd=' + record), webroot, 0)
        if events is not None:
            entries = events.read_text().splitlines() if events.exists() else []
            if entries.count('cached') < 2 or 'pull' in entries:
                raise RuntimeError(f'Expected cached pinned Docker runs, observed {entries!r}')
    finally:
        invoke('stop')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', required=True, choices=['docker', 'apple'])
    parser.add_argument('--image', default='hinoshiba/workbench:latest')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='workbench-command-') as scratch:
        exercise(args.engine, args.image, Path(scratch).resolve() / 'home')
    print(f'{args.engine}: loopback port, explicit cwd, root attach, retained root cwd, piped shell, default user and HOME passed')
