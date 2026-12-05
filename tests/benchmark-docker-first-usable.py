#!/usr/bin/env python3
"""Time public Workbench delivery and startup in a new arm64 or amd64 Docker data store."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time

from docker_benchmark import local_endpoint, output, snapshot


DIND_IMAGE = 'docker:29.5.3-dind@sha256:7278248384185bcbb54c7a76b2f0a7d354c4aac920605cc1ab48968d961052fb'


@contextmanager
def daemon(directory, workspace, endpoint):
    certs = directory / 'client'
    certs.mkdir(mode=0o700)
    # The old Workbench changes /var/run/docker.sock permissions. Give it a
    # private engine with its own socket, storage and mutually authenticated API.
    outer = ['docker', '--host', endpoint]
    cid = output([*outer, 'create', '--privileged', '--publish', '127.0.0.1::2376',
                  '--env', 'DOCKER_TLS_CERTDIR=/certs', '--mount', f'type=bind,src={certs},dst=/certs/client',
                  '--mount', f'type=bind,src={workspace},dst={workspace}', DIND_IMAGE])
    try:
        subprocess.run([*outer, 'start', cid], check=True, stdout=subprocess.DEVNULL)
        private_address = output([*outer, 'port', cid, '2376/tcp'])
        if not re.fullmatch(r'127\.0\.0\.1:[0-9]+', private_address):
            raise RuntimeError('Expected a loopback port for the private Docker API')
        env = dict(PATH=os.environ['PATH'], HOME=str(directory), LC_ALL='C', DOCKER_HOST='tcp://' + private_address,
                   DOCKER_CERT_PATH=str(certs), DOCKER_TLS_VERIFY='1')
        for _ in range(90):
            if subprocess.run(['docker', 'version', '--format', '{{.Server.Version}}'], env=env,
                              capture_output=True, timeout=5).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError('Private Docker Engine did not become ready')
        if output(['docker', 'image', 'ls', '-aq'], env=env):
            raise RuntimeError('Expected an empty Docker Engine image store')
        yield env
    finally:
        subprocess.run([*outer, 'rm', '--force', '--volumes', cid], check=True, stdout=subprocess.DEVNULL)


def measure(repo, workspace, script, tag, digest, env):
    with tempfile.TemporaryDirectory(dir=workspace) as fresh:
        home = Path(fresh)
        env = dict(env, HOME=str(home))
        base = ['make', '-s', '-C', str(repo), 'target=workbench', 'engine=docker', 'tag=' + tag,
                'cname=df-first-' + secrets.token_hex(8), 'mount=' + str(script.parent),
                'work_dir=' + str(home / 'work')]
        master, slave = os.openpty()
        try:
            start = time.monotonic()
            subprocess.run([*base, 'install'], env=env, check=True, stdout=subprocess.DEVNULL)
            result = subprocess.run([*base, 'start', 'daemon=n', 'cmd=/bin/sh ' + str(script)],
                                    env=env, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    timeout=1200)
            elapsed = time.monotonic() - start
        finally:
            os.close(slave)
            os.close(master)
        lines = result.stdout.decode(errors='replace').splitlines()
        if result.returncode or 'DF_FIRST_READY' not in lines:
            raise RuntimeError(f'First command failed: {lines[-8:]}')
        ref = 'hinoshiba/workbench:' + tag
        stored = json.loads(output(['docker', 'image', 'inspect', '--format', '{{json .RepoDigests}}', ref], env=env))
        if not stored or not any(s.partition('@')[2] == digest for s in stored):
            raise RuntimeError(f'Expected {digest} for {ref}, found {stored}; discard this sample')
        return round(elapsed, 6)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True, help='trusted launcher Git commit')
    parser.add_argument('--tag', required=True, help='public Workbench tag used by Make')
    parser.add_argument('--digest', required=True, help='expected immutable index digest for the tag')
    parser.add_argument('--pin', action='store_true', help='pass tag@digest to Make even after the release tag moves')
    parser.add_argument('--warm-runs', type=int, default=3)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if (not re.fullmatch(r'[\w][\w.-]{0,127}', args.tag, re.ASCII)
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', args.digest) or args.warm_runs < 0 or os.getuid() == 0):
        parser.error('Use a valid Docker tag and index digest, nonnegative warm runs and a nonroot account')
    tag = f'{args.tag}@{args.digest}' if args.pin else args.tag
    endpoint = local_endpoint()
    tmp = '/private/tmp' if Path('/private/tmp').is_dir() else '/tmp'
    with tempfile.TemporaryDirectory(prefix='df-first-docker-', dir=tmp) as temporary:
        directory = Path(temporary).resolve()
        workspace = directory / 'workspace'
        probe = workspace / 'probe'
        probe.mkdir(parents=True)
        script = probe / 'verify.sh'
        script.write_text(f'set -eu\ntest "$(id -u)" = {os.getuid()}\ntest -S /var/run/docker.sock\n'
                          'docker version --format "{{.Server.Version}}"\n. "$HOME/.cargo/env"\ncargo --version\n'
                          'rustfmt --version\ntest -w "$HOME/.vim"\nprintf "DF_FIRST_%s\\n" READY\n')
        repo = directory / 'checkout'
        sha = snapshot(args.revision, repo)
        with daemon(directory, workspace, endpoint) as env:
            platform = output(['docker', 'version', '--format', '{{.Server.Os}}/{{.Server.Arch}}'], env=env)
            report = dict(launcher=sha, image='hinoshiba/workbench:' + tag, indexDigest=args.digest,
                          dockerImage=DIND_IMAGE, platform=platform, complete=False, samples=[])
            args.output.write_text(json.dumps(report, indent=2) + '\n')
            for index in range(args.warm_runs + 1):
                seconds = measure(repo, workspace, script, tag, args.digest, env)
                sample = dict(imageStore='warm' if index else 'empty', seconds=seconds)
                report['samples'].append(sample)
                report['complete'] = index == args.warm_runs
                args.output.write_text(json.dumps(report, indent=2) + '\n')
                print(sample, flush=True)


if __name__ == '__main__':
    main()
