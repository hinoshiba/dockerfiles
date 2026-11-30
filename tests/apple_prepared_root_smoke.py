"""Verify prepared composite images on a running Apple service with disposable user data."""
import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import uuid

from apple_runtime_smoke import REPO, split_image, test_agent


def output(*args, env):
    return subprocess.check_output(args, cwd=REPO, text=True, env=env, timeout=180).strip()


def smoke(workbench, ai, docker_socket):
    with tempfile.TemporaryDirectory(prefix='df-rootfs-qa-', dir='/private/tmp') as scratch:
        private = Path(scratch)
        home = private / 'home'
        project = home / 'work'
        socket = home / '.1password/agent.sock'
        ssh = home / '.ssh'
        for directory in (project, socket.parent, ssh, home / 'Downloads'):
            directory.mkdir(parents=True)
        (ssh / 'config').write_text(f'Host *\n    IdentityAgent "{socket}"\n')
        (ssh / 'known_hosts').touch()
        (home / 'Downloads/example').write_text('read-only')
        (home / '.ai-ignore').write_text('masked\n')
        (project / 'masked').write_text('hidden')
        env = dict(HOME=str(home), PATH=os.environ['PATH'], LC_ALL='C')
        if os.environ.get('XDG_CONFIG_HOME'):
            env['XDG_CONFIG_HOME'] = os.environ['XDG_CONFIG_HOME']

        def make(action, ref, target, *options):
            creator, _, tag = split_image(ref)
            return output('make', action, 'engine=apple', 'apple_rootfs=y', 'auto_install=n', 'creater=' + creator,
                          'work_dir=' + str(project), 'target=' + target, 'tag=' + tag, *options, env=env)

        def apple(*args):
            return output('container', *args, env=env)

        guard = 'set -eu; test "$(id -u)" = ' + str(os.getuid()) + '; test "$(id -g)" = ' + str(os.getuid())
        guard += '; test "$(sudo -n id -u)" = 0; ssh-add -T ' + shlex.quote(str(project / 'fixture.pub'))
        guard += '; getent hosts "$(hostname)"; getent hosts ' + shlex.quote('registry.npmjs.org') + '; '
        with test_agent(private, socket) as pubkey:
            shutil.copy2(pubkey, project / 'fixture.pub')
            w = guard + '''test "$(cat "$HOME/Downloads/example")" = read-only
if (echo fail >> "$HOME/Downloads/example") 2>/dev/null; then exit 1; fi
SSH_AUTH_SOCK="$HOME/.1password/agent.sock" ssh-add -T "$HOME/work/fixture.pub"
echo fixture >> "$HOME/.ssh/known_hosts"
touch "$HOME/work/wrote"
cargo --version
'''
            if docker_socket:
                w += 'docker version --format "{{.Server.Version}}"\n'
            make('test', workbench, 'workbench', 'docker_socket=' + (docker_socket or 'n'), 'cmd=' + w)
            assert (project / 'wrote').stat().st_uid == os.getuid()
            assert (ssh / 'known_hosts').read_text() == 'fixture\n'
            assert (home / 'Downloads/example').read_text() == 'read-only'
            for target in ('codex', 'claude'):
                verify = guard + 'test ! -s masked; test ! -S /var/run/docker.sock; test ! -e "$HOME/.ssh/config"; '
                verify += 'echo private > "$HOME/.codex/fixture"; ' + ('codex --version' if target == 'codex' else 'rustc --version')
                if target == 'claude':
                    (home / '.ai-ignore').write_text('masked\n/etc/hosts\n')
                    verify = verify.replace('getent hosts "$(hostname)"', 'test ! -s /etc/hosts')
                make('test', ai, target, 'docker_socket=n', 'ssh_files=n', 'ai_build=n', 'AI_TOOLS=on-demand',
                     'SKILLS_BOOTSTRAP=0', 'ECC_BOOTSTRAP=0', target.upper() + '_CMD=' + shlex.join(['bash', '-ec', verify]))
            assert (project / 'masked').read_text() == 'hidden'
            assert (home / '.shared_ai_cache/.codex/fixture').read_text() == 'private\n'

        names = ['df-rootfs-qa-' + uuid.uuid4().hex for _ in range(2)]
        volumes = []
        try:
            def start(name):
                make('start', workbench, 'workbench', 'docker_socket=n', 'ssh_agent=n', 'cname=' + name)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(start, names))
            # Exercise orphan cleanup while both detached volumes still belong to live guests.
            make('stop', workbench, 'workbench', 'cname=df-rootfs-qa-' + uuid.uuid4().hex)
            for name in names:
                config = json.loads(apple('inspect', name))[0]['configuration']
                roots = [m for m in config['mounts'] if m['destination'] == '/']
                assert len(roots) == 1
                backing_file = Path(roots[0]['source'])
                volume = backing_file.parent.name
                actual = json.loads(apple('volume', 'inspect', volume))[0]['configuration']
                assert Path(actual['source']) == backing_file
                assert actual['labels']['io.hinoshiba.apple-rootfs.volume'] == volume
                volumes.append(volume)
                assert 'dockerfiles-rootfs-shim' in str(config['image'])
                apple('exec', name, 'touch', '/only-' + name)
            assert len(set(volumes)) == 2
            for index, name in enumerate(names):
                apple('exec', name, '/bin/sh', '-ec', f'test -f /only-{name}; test ! -e /only-{names[1-index]}')
        finally:
            for name in names:
                make('stop', workbench, 'workbench', 'cname=' + name)
        # A new container using the old name must start from an untouched
        # template and must never reacquire that name's previous writable root.
        try:
            start(names[0])
            apple('exec', names[0], '/bin/sh', '-ec', f'test ! -e /only-{names[0]}')
        finally:
            make('stop', workbench, 'workbench', 'cname=' + names[0])
        listed = json.loads(apple('volume', 'list', '--format', 'json'))
        assert not any(v['configuration']['name'] in volumes for v in listed)
        print('Prepared Workbench, Claude, Codex, private roots, disposable SSH signatures and host mounts passed.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workbench', required=True)
    parser.add_argument('--ai', required=True)
    parser.add_argument('--docker-socket')
    args = parser.parse_args()
    smoke(args.workbench, args.ai, args.docker_socket)
