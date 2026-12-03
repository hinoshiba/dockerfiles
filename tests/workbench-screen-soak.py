#!/usr/bin/env python3
"""Keep one real Apple Workbench Screen shell alive over detached intervals and PTY resizes."""
import argparse
import fcntl
import importlib
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import uuid


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from container_runtime import apple_service_root

smoke = importlib.import_module('workbench-screen-smoke')
SIZES = ((38, 116), (28, 91), (24, 40))


def native_record(*args, env):
    return json.loads(subprocess.check_output(['container', *args], env=env, timeout=20))


def shell_state(master, marker, token, *, initialize=False):
    # Both the variable and the PID belong to the interactive shell, so a new
    # shell cannot satisfy a subsequent attach simply by reusing the same HOME.
    if marker.exists():
        marker.unlink()
    line = (f'DF_SOAK={token}; ' if initialize else '')
    line += ('printf "%s %s %s\\n" "$DF_SOAK" "$$" "$(stty size)" > "$HOME/work/soak.tmp" '
             '&& mv "$HOME/work/soak.tmp" "$HOME/work/soak-state"\r')
    os.write(master, line.encode('ascii'))
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if marker.exists():
            fields = marker.read_text().split()
            if len(fields) == 4 and fields[0] == token:
                return tuple(map(int, fields[1:]))
            raise RuntimeError('The interactive shell lost its in-memory state')
        time.sleep(.05)
    raise TimeoutError('The interactive shell did not write its state')


def resized(master, process, size, marker, token, pid):
    rows, columns = size
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack('HHHH', rows, columns, 0, 0))
    os.killpg(process.pid, signal.SIGWINCH)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        actual_pid, lines, cols = shell_state(master, marker, token)
        if pid != actual_pid:
            raise RuntimeError('Resizing replaced the running shell')
        if cols == columns and rows - 3 <= lines <= rows:
            return [lines, cols]
        time.sleep(.1)
    raise TimeoutError(f'Active guest PTY remained {lines}x{cols}, expected {rows}x{columns} with space for Screen status')


def exercise(args, home, env):
    creator, target, tag = smoke.split_image(args.image)
    if target != 'workbench':
        raise ValueError('Select an installed Workbench image')
    service = native_record('system', 'status', '--format', 'json', env=env)
    service_root = apple_service_root(service)
    if service_root is None:
        raise RuntimeError('Start the private Apple test runtime before this soak')
    if 'CONTAINER_APP_ROOT' in env and service_root != Path(env['CONTAINER_APP_ROOT']).resolve():
        raise RuntimeError('The active Apple service has a different application root')
    def verify_endpoint():
        active = native_record('system', 'status', '--format', 'json', env=env)
        if apple_service_root(active) != service_root:
            raise RuntimeError('The Apple endpoint changed during the soak')

    image = native_record('image', 'inspect', args.image, env=env)
    digest = image[0]['configuration']['descriptor']['digest']
    token = uuid.uuid4().hex
    name = 'screen-soak-' + token[:12]
    session = 'persistent-check'
    work = home / 'work'
    work.mkdir()
    marker = work / 'soak-state'
    (home / '.screen_layout').write_text('screen -t probe 0 /bin/bash --noprofile --norc\nselect 0\n')
    make = ['make', '--no-print-directory', '-C', str(smoke.REPO), 'engine=apple', 'target=workbench',
            'auto_install=n', 'ssh_agent=n', 'ssh_files=n', 'docker_socket=n', 'autorm=n',
            'work_dir=' + str(home), 'creater=' + creator, 'tag=' + tag, 'cname=' + name]

    def screen(*options):
        result = subprocess.run(['container', 'exec', name, '/usr/local/bin/exec_user.sh', 'screen', *options],
                                env=env, capture_output=True, text=True, timeout=10)
        return result.stdout if result.returncode == 0 else ''

    versions = {}
    records = []
    pid = None
    started = time.monotonic()
    try:
        while True:
            verify_endpoint()
            index = len(records)
            rows, cols = SIZES[index % len(SIZES)]
            dimensions = SIZES[(index + 1) % len(SIZES)]
            command = ['cmd=exec screen -S ' + session] if index == 0 else ['attach', 'cmd=exec screen -r ' + session]
            with smoke.terminal(make + command, env, rows=rows, columns=cols) as (process, master):
                smoke.wait_for(lambda: '(Attached)' in screen('-ls') and 'probe' in screen('-S', session, '-Q', 'windows'),
                               process)
                current_pid, initial_rows, initial_cols = shell_state(master, marker, token, initialize=pid is None)
                if pid is None:
                    pid = current_pid
                    started = time.monotonic()
                    for binary, option in (('screen', '-v'), ('vim', '--version'), ('bash', '--version')):
                        version = subprocess.check_output(['container', 'exec', name, binary, option],
                                                          env=env, text=True, timeout=10)
                        versions[binary] = version.splitlines()[0][:160]
                if current_pid != pid or initial_cols != cols or not rows - 3 <= initial_rows <= rows:
                    raise RuntimeError(f'Unexpected shell identity or initial guest geometry {initial_rows}x{initial_cols}')
                actual_size = resized(master, process, dimensions, marker, token, pid)
                elapsed = time.monotonic() - started
                records.append(dict(elapsedSeconds=round(elapsed, 3), attached=[rows, cols],
                                    initialGuestSize=[initial_rows, initial_cols], resized=list(dimensions),
                                    resizedGuestSize=actual_size, sameShell=True, statePreserved=True))
                print(f'checkpoint {index}, elapsed {elapsed:.1f}s, guest {initial_rows}x{initial_cols} -> '
                      f'{actual_size[0]}x{actual_size[1]}', flush=True)
                done = elapsed >= args.seconds
                if done:
                    os.write(master, b"trap 'touch \"$HOME/work/shell-exited\"' EXIT; exit\r")
                    smoke.wait_for(lambda: (work / 'shell-exited').exists(), process)
                    # The shipped zombie setting may keep the exited window visible.
                    screen('-S', session, '-X', 'quit')
                else:
                    os.write(master, b'\x14d')
            if done:
                break
            if '(Detached)' not in screen('-ls'):
                raise RuntimeError('Expected the same Screen session to remain detached')
            time.sleep(min(args.interval, max(0, started + args.seconds - time.monotonic())))
    finally:
        verify_endpoint()
        subprocess.run(make + ['stop'], env=env, capture_output=True, check=True, timeout=90)
    if subprocess.run(['container', 'inspect', name], env=env, capture_output=True).returncode == 0:
        raise RuntimeError('The private named guest remained after stop')
    if native_record('image', 'inspect', args.image, env=env)[0]['configuration']['descriptor']['digest'] != digest:
        raise RuntimeError('The local Workbench reference changed during the soak')
    return dict(imageIndex=digest, guestVersions=versions, requestedSeconds=args.seconds, intervalSeconds=args.interval,
                observedSeconds=records[-1]['elapsedSeconds'], terminal='xterm-256color', sizesAreRowsByColumns=True,
                checkpoints=records, reconnects=len(records)-1, cleanShellExit=True, namedGuestRemoved=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Installed Workbench reference with an explicit tag')
    parser.add_argument('--seconds', type=int, default=1800)
    parser.add_argument('--interval', type=int, default=300, help='Detached seconds between reattachments')
    parser.add_argument('--output', type=Path, help='Write the final JSON receipt to a new file')
    options = parser.parse_args()
    if options.seconds < 1 or options.interval < 1:
        parser.error('Use positive durations in seconds')
    with tempfile.TemporaryDirectory(prefix='screen-soak-') as fixture:
        home = Path(fixture).resolve()
        env = dict(PATH=os.environ['PATH'], HOME=str(home), TERM='xterm-256color', LC_ALL='C')
        for key in ('XDG_CONFIG_HOME', 'CONTAINER_APP_ROOT'):
            if key in os.environ:
                env[key] = os.environ[key]
        result = exercise(options, home, env)
    payload = json.dumps(result, indent=2) + '\n'
    if options.output:
        with options.output.open('x') as output:
            output.write(payload)
    print(payload, end='')
