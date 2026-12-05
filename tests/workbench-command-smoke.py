#!/usr/bin/env python3
"""Exercise Make's Workbench user and cwd through a named Docker or Apple guest."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import uuid

from apple_runtime_smoke import split_image

REPO = Path(__file__).resolve().parents[1]


def exercise(engine, image, home):
    creator, target, tag = split_image(image)
    if target != 'workbench':
        raise ValueError('Supply a tagged Workbench image')
    home.mkdir()
    project = home / 'work' / "nested space; $(literal)'s"
    project.mkdir(parents=True)
    env = dict(os.environ, HOME=str(home))
    if engine == 'docker' and not env.get('DOCKER_HOST'):
        # The isolated HOME has no Docker contexts. Resolve the caller's selected
        # daemon before switching homes, just as the Workbench screen smoke does.
        endpoint = subprocess.check_output(
            ['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], text=True).strip()
        env.pop('DOCKER_CONTEXT', None)
        env['DOCKER_HOST'] = endpoint
    name = 'workbench-command-' + uuid.uuid4().hex
    make = ['make', '--no-print-directory', '-C', str(REPO), 'target=workbench', 'engine=' + engine,
            'creater=' + creator, 'tag=' + tag, 'cname=' + name, 'auto_install=n',
            'apple_rootfs=n', 'docker_socket=n', 'ssh_agent=n', 'ssh_files=n', 'gpg_files=n']

    def invoke(action, *options, stdin=''):
        return subprocess.check_output([*make, action, *options], env=env, input=stdin,
                                       text=True, timeout=180)

    def check(output, directory, uid):
        if output.splitlines()[-3:] != ['workbench-command', str(directory), str(uid)]:
            raise RuntimeError(f'Unexpected guest working directory or user: {output[-500:]!r}')

    record = "printf '%s\\n' workbench-command; pwd; id -u"
    try:
        check(invoke('test', 'workdir=' + str(project), 'cmd=' + record), project, os.getuid())
        invoke('start', 'cmd=exec sleep 240', 'autorm=n')
        check(invoke('attach', 'work_dir=' + str(project), 'cmd=' + record), project, os.getuid())
        check(invoke('attach', 'workdir=' + str(project), 'root=y', 'cmd=' + record), project, 0)
        check(invoke('attach', 'work_dir=' + str(project), stdin=record + '\n'), project, os.getuid())
        check(invoke('attach', 'cmd=' + record), home, os.getuid())
    finally:
        invoke('stop')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', required=True, choices=['docker', 'apple'])
    parser.add_argument('--image', default='hinoshiba/workbench:latest')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='workbench-command-') as scratch:
        exercise(args.engine, args.image, Path(scratch).resolve() / 'home')
    print(f'{args.engine}: explicit cwd, root attach, piped shell, default user and HOME passed')
