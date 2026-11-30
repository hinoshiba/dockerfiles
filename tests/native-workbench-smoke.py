"""Check a real foreground workbench, attach, Apple child, Docker fallback, and teardown."""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
GUEST = r'''
import os, pathlib, statistics, subprocess, sys, time
image, project, docker = sys.argv[1:]
assert os.getuid() != 0
assert os.access('/run/dockerfiles-native.sock', os.W_OK)
assert os.path.exists('/var/run/docker.sock') == (docker == 'y')
cmd = ['docker', 'run', '--rm', '--network', 'none', '--read-only']
args = ['-i', '-e', 'PROBE=literal $ value', '-v', project + ':/workspace:ro', '-w', '/workspace', image]
code = """set -eu
test -z "${SSH_AUTH_SOCK:-}"
test ! -e /run/dockerfiles-native.sock
test ! -e /var/run/docker.sock
test "$(ls /sys/class/net)" = lo
test "$(cat marker)" = allowed
if touch /workspace/unexpected 2>/dev/null; then exit 10; fi
if touch /unexpected 2>/dev/null; then exit 11; fi
printf '%s' "$PROBE" >&2
cat
exit 17
"""
data = bytes(range(256)) * 400 + b'\n\n'
p = subprocess.run([*cmd, *args, 'sh', '-c', code], input=data, capture_output=True, timeout=25)
assert (p.returncode, p.stdout == data, p.stderr) == (17, True, b'literal $ value'), (p.returncode, len(p.stdout), p.stderr)
assert subprocess.run(['docker', 'compose', 'version'], check=True).returncode == 0
p = subprocess.run(['docker', 'run', '--rm', '--network', 'none', image, 'touch', '/writable-root'], capture_output=True)
assert p.returncode == 0, p.stderr

if docker == 'n':
    p = subprocess.run([*cmd, image, 'head', '-c', str(17 * 1024**2), '/dev/zero'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
    assert p.returncode == 125 and b'output exceeds 16 MiB' in p.stderr, p
    p = subprocess.run([*cmd, '-i', image, 'sh', '-c', 'cat >/dev/null'], input=b'x' * (17 * 1024**2),
                       capture_output=True, timeout=20)
    assert p.returncode == 125 and b'stdin exceeds 16 MiB' in p.stderr, p
    child = subprocess.Popen([*cmd, image, 'sh', '-c', 'echo ready; sleep 90'], stdout=subprocess.PIPE)
    assert child.stdout.readline() == b'ready\n'
    child.terminate()
    child.wait(timeout=5)
    for _ in range(60):
        p = subprocess.run([*cmd, image, 'true'], capture_output=True)
        if p.returncode == 0:
            break
        assert b'busy' in p.stderr
        time.sleep(0.2)
    else:
        raise RuntimeError('native VM not released after client disconnect')
    for argv in [['docker', 'version'], [*cmd, '-t', image, 'true'], [*cmd, '-v', '/:/other:ro', image, 'true'],
                 [*cmd, '--tmpfs', '/tmp', image, 'true']]:
        p = subprocess.run(argv, capture_output=True, timeout=8)
        assert p.returncode and b'docker' in p.stderr.lower(), (argv, p)
else:
    # The same image and argv exercise both providers from this workbench.
    for provider, env in [('Apple', os.environ), ('Docker', dict(os.environ, DOCKER_HOST='unix:///var/run/docker.sock'))]:
        times = []
        for _ in range(5):
            start = time.monotonic()
            subprocess.run([*cmd, image, 'true'], env=env, check=True, timeout=15)
            times.append(time.monotonic() - start)
        print(f'{provider} child median {statistics.median(times):.3f}s ({times})', flush=True)
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='installed source-matched <creator>/workbench:<tag>')
    parser.add_argument('--child-image', default='alpine:3.22')
    parser.add_argument('--docker-socket', help='also check a secondary local Docker engine holding the same child image')
    opts = parser.parse_args()
    repository, tag = opts.image.rsplit(':', 1)
    creator, target = repository.rsplit('/', 1)
    if target != 'workbench':
        parser.error('expect <creator>/workbench:<tag>')
    name = 'df-wb-test-' + uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory(prefix='df-wb-', dir='/private/tmp') as directory:
        home = Path(directory)
        work = home / 'work'
        project = work / 'offline project'
        project.mkdir(parents=True)
        (project / 'marker').write_text('allowed')
        (work / 'guest.py').write_text(GUEST)
        env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'LC_ALL': 'C'}
        base = ['make', '-C', str(ROOT), 'engine=apple', 'auto_install=n', 'target=workbench',
                f'creater={creator}', f'tag={tag}', f'cname={name}', f'work_dir={work}', 'ssh_files=n', 'ssh_agent=n']
        start = [*base, 'native-workbench', 'native_images=' + opts.child_image, 'native_project=' + str(project),
                 'native_writable=y', 'cmd=touch "$HOME/work/ready"; while test ! -e "$HOME/work/done"; do sleep 1; done']
        if opts.docker_socket:
            start.append('docker_socket=' + opts.docker_socket)
        with subprocess.Popen(start, env=env, stdin=subprocess.DEVNULL) as process:
            try:
                deadline = time.monotonic() + 180
                while not (work / 'ready').exists():
                    if process.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError('native workbench did not become ready')
                    time.sleep(0.25)
                record = json.loads(subprocess.check_output(['container', 'inspect', name]))[0]
                session = record['configuration']['labels']['io.github.hinoshiba.native-session']
                assert (Path('/tmp') / session / 'bridge.sock').is_socket()
                conflict = subprocess.run(start, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=12)
                assert conflict.returncode and b'This name already exists' in conflict.stderr
                original = work / 'original'
                project.rename(original)
                project.mkdir()
                (project / 'marker').write_text('replacement')
                command = shlex.join(['python3', str(work / 'guest.py'), opts.child_image, str(project),
                                      'y' if opts.docker_socket else 'n'])
                subprocess.run([*base, 'attach', 'cmd=' + command], env=env, check=True, timeout=100)
                assert not (original / 'unexpected').exists()
                assert (project / 'marker').read_text() == 'replacement'
                if not opts.docker_socket:
                    subprocess.run([*base, 'stop'], env=env, check=True, timeout=20)
            finally:
                (work / 'done').touch()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    subprocess.run([*base, 'stop'], env=env, check=True)
            if process.returncode and opts.docker_socket:
                raise RuntimeError(f'foreground launcher exited {process.returncode}')
        for _ in range(40):
            if subprocess.run(['container', 'inspect', name], capture_output=True).returncode:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError('foreground workbench survived session exit')
        assert not (Path('/tmp') / session).exists()
        images = json.loads(subprocess.check_output(['container', 'image', 'ls', '--format', 'json']))
        assert not any('localhost/df-native-' + session.encode().hex() + '-' in row['configuration']['name'] for row in images)
        containers = json.loads(subprocess.check_output(['container', 'list', '--all', '--format', 'json']))
        assert not any(row['configuration'].get('labels', {}).get('io.github.hinoshiba.native-session') == session
                       for row in containers)
    print('Apple native workbench, attach, child streams/status, Docker fallback, and teardown passed')


if __name__ == '__main__':
    main()
