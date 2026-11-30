#!/usr/bin/env python3
"""Compare first launches with a fresh container and an empty host home for every sample."""
import argparse
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import time


REPO = Path(__file__).resolve().parents[1]


def workbench_image(value):
    repository, separator, tag = value.rpartition(':')
    namespace, _, name = repository.rpartition('/')
    if not separator or not namespace or name != 'workbench' or not tag:
        raise argparse.ArgumentTypeError('use <namespace>/workbench:<tag>')
    return namespace, tag


def measure(engine, image, environment):
    namespace, tag = image
    with tempfile.TemporaryDirectory(prefix='workbench-cold-') as directory:
        home = Path(directory).resolve()
        command = ['make', 'test', 'engine=' + engine, 'auto_install=n', 'target=workbench',
                   'creater=' + namespace, 'tag=' + tag, 'work_dir=' + str(home / 'work'),
                   'ssh_agent=n', 'docker_socket=n',
                   'cmd=set -eu; test "$(id -u)" != 0; cargo --version; rustfmt --version; test -w "$HOME/.vim"']
        started = time.perf_counter()
        result = subprocess.run(command, cwd=REPO, env=dict(environment, HOME=str(home)),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if result.returncode:
            raise RuntimeError(result.stdout.decode(errors='replace'))
        return time.perf_counter() - started


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', required=True, choices=['apple', 'docker'])
    parser.add_argument('--baseline', required=True, type=workbench_image)
    parser.add_argument('--candidate', required=True, type=workbench_image)
    parser.add_argument('--samples', default=5, type=int)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error('--samples must be positive')
    environment = {'PATH': os.environ['PATH']}
    if args.engine == 'docker':
        endpoint = os.environ.get('DOCKER_HOST')
        if not endpoint or os.environ.get('DOCKER_CONTEXT'):
            endpoint = subprocess.check_output(['docker', 'context', 'inspect', '--format',
                                                '{{.Endpoints.docker.Host}}'], text=True).strip()
        if not endpoint.startswith('unix://'):
            parser.error('the Docker comparison needs a local Unix socket')
        environment['DOCKER_HOST'] = endpoint
    timings = {'baseline': [], 'candidate': []}
    for index in range(args.samples):
        order = ('candidate', 'baseline') if index % 2 else ('baseline', 'candidate')
        for name in order:
            elapsed = measure(args.engine, getattr(args, name), environment)
            timings[name].append(elapsed)
            print(f'{name} sample {index + 1}: {elapsed:.2f} s', flush=True)
    baseline = statistics.median(timings['baseline'])
    candidate = statistics.median(timings['candidate'])
    print(f'{args.engine} median: {baseline:.2f} s to {candidate:.2f} s ({(1 - candidate / baseline):.1%} reduction)')


if __name__ == '__main__':
    main()
