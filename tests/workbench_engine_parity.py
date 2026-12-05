"""Run the same local Workbench/child-Docker contract with either Make engine."""
import argparse
import json
import os
from pathlib import Path
import platform
import secrets
import shlex
import shutil
import subprocess
import tempfile

from apple_runtime_smoke import REPO, docker_test_agent, split_image, test_agent


def workbench_reference(image):
    owner, target, tag = split_image(image)
    if target != 'workbench':
        raise ValueError('Use a tagged <owner>/workbench image')
    return owner, tag


def local_docker_socket(explicit):
    if explicit:
        return Path(explicit).resolve(strict=True)
    endpoint = os.environ.get('DOCKER_HOST')
    if not endpoint or os.environ.get('DOCKER_CONTEXT'):
        endpoint = subprocess.check_output(
            ['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], text=True).strip()
    if not endpoint.startswith('unix://'):
        raise ValueError('Bind-mount parity requires a local Docker daemon; supply --docker-socket PATH')
    return Path(endpoint[len('unix://'):]).resolve(strict=True)


def verify_signature(project, layer, public_key, challenge, private):
    allowed_signers = private / 'allowed-signers'
    key = public_key.read_text().split()
    allowed_signers.write_text('fixture ' + ' '.join(key[:2]) + '\n')
    subprocess.run(['ssh-keygen', '-Y', 'verify', '-f', allowed_signers, '-I', 'fixture',
                    '-n', 'workbench-parity', '-s', project / (layer + '.sig')],
                   input=challenge, stdout=subprocess.DEVNULL, check=True)


def provider_alias_roundtrip(make, docker, env, project, image, daemon_agent, token):
    label = 'io.github.hinoshiba.parity=' + token
    alias = shlex.join(['bash', str(project / 'probe.sh'), 'alias', image, token, label])
    try:
        subprocess.run([*make, 'cmd=' + alias], env=env, timeout=120, check=True)
        child_id = (project / 'child-id').read_text()
        record = json.loads(subprocess.check_output([*docker, 'inspect', '--type', 'container', child_id], env=env))[0]
        mounts = {mount['Destination']: mount for mount in record['Mounts']}
        if (record['State']['Status'] != 'exited' or record['State']['ExitCode'] != 0
                or mounts['/agent']['Source'] != daemon_agent or mounts['/agent']['RW']
                or not mounts['/project']['RW'] or (project / 'alias-result').read_text() != token):
            raise RuntimeError('The child on the host daemon lost the selected agent, access mode or writeback')
    finally:
        owned = subprocess.check_output([*docker, 'ps', '-aq', '--filter', 'label=' + label],
                                        env=env, text=True).split()
        if owned:
            subprocess.run([*docker, 'rm', '-f', *owned], env=env, stdout=subprocess.DEVNULL, check=True)


def smoke(engine, image, docker_image, client_socket, daemon_socket):
    if os.getuid() == 0:
        raise ValueError('Run as a non-root user with access to the local Docker daemon')
    parent_owner, parent_tag = workbench_reference(image)
    child_owner, child_tag = workbench_reference(docker_image)
    docker = ['docker', '--host', 'unix://' + str(client_socket)]
    # A fresh HOME prevents forwarding the developer's credentials. macOS's
    # general TMPDIR can exceed the Unix-socket path limit and Desktop shares /private/tmp.
    parent = '/private/tmp' if platform.system() == 'Darwin' else '/tmp'
    with tempfile.TemporaryDirectory(prefix='df-parity-', dir=parent) as directory:
        private = Path(directory)
        home = private / 'home with spaces'
        env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'LC_ALL': 'C'}
        project = home / 'work/project with spaces'
        checkout = home / 'git/fixture'
        extra = private / 'extra mount'
        socket = home / '.1password/agent.sock'
        for folder in (project, checkout, extra, home / 'Downloads', home / '.ssh', socket.parent):
            folder.mkdir(parents=True)
        shutil.copy2(REPO / 'Makefile', checkout)
        shutil.copytree(REPO / 'scripts', checkout / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(REPO / 'tests/workbench-engine-parity.sh', project / 'probe.sh')
        token = secrets.token_hex(24)
        (extra / 'input').write_text(token)
        (home / 'Downloads/input').write_text(token)
        (home / '.ssh/parity-canary').write_text('host-only')
        (home / '.ssh/config').write_text(f'Host *\n    IdentityAgent "{socket}"\n')
        challenges = {layer: os.urandom(48) for layer in ('parent', 'child')}
        for layer, challenge in challenges.items():
            (project / (layer + '.challenge')).write_bytes(challenge)
        subprocess.run([*docker, 'image', 'inspect', docker_image], env=env,
                       stdout=subprocess.DEVNULL, check=True)
        daemon_id = subprocess.check_output([*docker, 'info', '--format', '{{.ID}}'], env=env, text=True).strip()
        if not daemon_id:
            raise RuntimeError('Docker daemon did not identify itself')
        if engine == 'docker':
            env['DOCKER_HOST'] = 'unix://' + str(client_socket)
        else:
            subprocess.run(['container', 'image', 'inspect', image], env=env, stdout=subprocess.DEVNULL, check=True)
        make = ['make', '-C', str(REPO), 'test', 'target=workbench', 'engine=' + engine, 'auto_install=n',
                'creater=' + parent_owner, 'tag=' + parent_tag, 'mount=' + str(extra),
                'work_dir=' + str(project), 'gpg_files=n']
        guest_socket = str(client_socket) if engine == 'apple' else daemon_socket
        daemon_key = private / 'daemon.pub'
        with test_agent(private, socket) as host_key, docker_test_agent(
                docker, env, docker_image, daemon_key, lifetime=600) as daemon_agent:
            parent_key = host_key if engine == 'apple' else daemon_key
            shutil.copy2(parent_key, project / 'parent.pub')
            shutil.copy2(daemon_key, project / 'child.pub')
            probe = shlex.join(['bash', str(project / 'probe.sh'), str(extra), token, daemon_id,
                                docker_image, child_owner, child_tag, str(os.getuid())])
            enabled = [*make, 'docker_socket=' + guest_socket, 'ssh_agent=' + str(socket),
                       'docker_ssh_agent=' + daemon_agent]
            subprocess.run([*enabled, 'ssh_files=n', 'cmd=' + probe], env=env, timeout=420, check=True)
            for layer, key in [('parent', parent_key), ('child', daemon_key)]:
                verify_signature(project, layer, key, challenges[layer], private)
            for name in ('raw-result', 'compose-result', 'make-result'):
                result = project / name
                if result.read_text() != token or result.stat().st_uid != os.getuid():
                    raise RuntimeError('Lost shared content or ownership: ' + name)
            if (extra / 'input').read_text() != token or (home / 'Downloads/input').read_text() != token:
                raise RuntimeError('Read-only input changed')
            provider_alias_roundtrip(enabled, docker, env, project, docker_image, daemon_agent, token)
            disabled = shlex.join(['bash', str(project / 'probe.sh'), 'disabled'])
            result = subprocess.run([*make, 'docker_socket=n', 'ssh_agent=n', 'ssh_files=n', 'cmd=' + disabled],
                                    env={**env, 'SSH_AUTH_SOCK': str(socket)}, timeout=120,
                                    capture_output=True, text=True)
            marker = project / 'disabled'
            if result.returncode == 0 or not marker.is_file() or marker.read_text() != 'checked':
                raise RuntimeError('The disabled launch lost an opt-out or swallowed the guest failure\n' + result.stderr)
    print(f'{engine} Workbench: isolated agents, nested Make/Docker/Compose binds, opt-outs and exit status passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', choices=['apple', 'docker'], required=True)
    parser.add_argument('--image', default='hinoshiba/workbench:latest', help='Locally loaded parent image')
    parser.add_argument('--docker-image', help='Locally loaded Docker Workbench child (defaults to --image)')
    parser.add_argument('--docker-socket', help='Local Docker client socket (defaults to the current context)')
    parser.add_argument('--daemon-socket', default='/var/run/docker.sock', help='Docker API path on the Docker daemon host')
    args = parser.parse_args()
    smoke(args.engine, args.image, args.docker_image or args.image,
          local_docker_socket(args.docker_socket), args.daemon_socket)
