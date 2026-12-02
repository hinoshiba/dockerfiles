#!/usr/bin/env python3
"""Compare two Make checkouts on the same running Apple workbench with a disposable HOME."""
import argparse
import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from apple_runtime_smoke import split_image


def benchmark(options, home):
    creator, target, tag = split_image(options.image)
    if target != 'workbench' or options.pairs < 1:
        raise ValueError('An explicitly tagged workbench and at least one pair are required')
    subprocess.run(['container', 'image', 'inspect', options.image], check=True, stdout=subprocess.DEVNULL)
    work = home / 'work'
    work.mkdir()
    env = {key: os.environ[key] for key in ('PATH', 'CONTAINER_APP_ROOT', 'XDG_CONFIG_HOME') if key in os.environ}
    env.update(HOME=str(home), LC_ALL='C')
    base = ['make', '--no-print-directory', 'target=workbench', 'engine=apple', 'auto_install=n',
            f'creater={creator}', f'tag={tag}', 'cname=df-reattach-' + uuid.uuid4().hex[:12],
            f'work_dir={work}', 'ssh_files=n', 'ssh_agent=n', 'docker_socket=n', 'apple_rootfs=n']
    check = (f'test "$(id -u)" = {os.getuid()} && test ! -S /var/run/docker.sock && '
             'test -z "$SSH_AUTH_SOCK" && printf DF433')
    repos = {'old': options.baseline, 'new': options.candidate}

    def call(source, action, probe=False):
        args = [*base, '-C', str(repos[source])]
        if action != 'all':
            args.append(action)
        if probe:
            args.append('cmd=' + check)
        started = time.monotonic()
        result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=120, check=True)
        duration = time.monotonic() - started
        if probe and result.stdout.strip() != 'DF433':
            raise RuntimeError('The nonroot guest command did not pass')
        return round(duration, 6)

    rows = []
    sources = {label: subprocess.check_output(['git', '-C', path, 'rev-parse', 'HEAD'], text=True).strip()
               for label, path in repos.items()}
    try:
        call('old', 'start')
        for label in repos:
            for action in ('attach', 'all'):
                call(label, action, True)
        for pair in range(options.pairs):
            labels = ('new', 'old') if pair % 2 else ('old', 'new')
            actions = ('all', 'attach') if pair % 2 else ('attach', 'all')
            for label in labels:
                for action in actions:
                    seconds = call(label, action, True)
                    rows.append(dict(pair=pair + 1, source=label, action=action, seconds=seconds))
    finally:
        call('old', 'stop')
    return dict(sources=sources, image=options.image, warmupPerActionPerSource=1, samples=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--image', required=True, help='Already present in the running Apple service')
    parser.add_argument('--pairs', type=int, default=10)
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='df-reattach-', dir='/private/tmp') as private:
        result = benchmark(options, Path(private))
    options.output.write_text(json.dumps(result, indent=2) + '\n')
