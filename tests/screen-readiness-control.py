#!/usr/bin/env python3
"""Run inside a disposable Workbench guest to compare frequent and passive GNU Screen observation."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pty
import re
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
import uuid


TITLE = b'\x1bkvim\x1b\\'
ORDER = ('poll', 'passive', 'passive', 'poll', 'poll', 'passive')


def run(*command):
    return subprocess.check_output(command, text=True, timeout=5)


@contextlib.contextmanager
def screen_session(config, name):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 38, 116, 0, 0))
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            for target in (0, 1, 2):
                os.dup2(slave, target)
            os.close(master)
            os.close(slave)
            os.chdir('/tmp')
            os.environ.pop('STY', None)
            os.environ['TERM'] = 'xterm-256color'
            os.execlp('screen', 'screen', '-c', str(config), '-S', name)
        finally:
            os._exit(1)
    os.close(slave)

    def drain():
        try:
            while os.read(master, 8192):
                pass
        except OSError:
            pass  # Linux closes the slave when the Screen client exits.

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        yield lambda *args: run('screen', '-S', name, *args)
    finally:
        subprocess.run(['screen', '-S', name, '-X', 'quit'], capture_output=True, timeout=5)
        deadline = time.monotonic() + 3
        while not os.waitpid(pid, os.WNOHANG)[0]:
            if time.monotonic() >= deadline:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                break
            time.sleep(.03)
        os.close(master)
        reader.join(timeout=1)


def wait_for(ready):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if ready():
            return
        time.sleep(.01)
    raise TimeoutError('GNU Screen did not complete the fixture operation')


def passive_frame(directory, screen):
    hardcopy = directory / ('screen-' + uuid.uuid4().hex)
    screen('-p', '0', '-X', 'hardcopy', str(hardcopy))
    wait_for(lambda: hardcopy.exists() and hardcopy.stat().st_size > 0)
    lines = hardcopy.read_bytes().splitlines()
    log = (directory / 'window-0.log').read_bytes()
    return dict(vimLogBytes=len(log), vimTitle=TITLE in log, nonemptyLines=sum(bool(line.strip()) for line in lines),
                welcome=any(b'VIM' in line for line in lines), emptyBuffer=any(b'~' in line for line in lines))


def trial(directory, policy):
    layout = Path('/etc/dotfiles/screen_layout').read_text()
    screenrc = Path('/etc/dotfiles/screenrc').read_text()
    gate = directory / 'begin'
    start = directory / 'start-vim'
    start.write_text(f'#!/bin/sh\nwhile [ ! -f "{gate}" ]; do sleep .01; done\nexec vim\n')
    start.chmod(0o700)
    expected = 'screen -t "vim" 0 vim'
    if layout.count(expected) != 1 or screenrc.count('source "$HOME/.screen_layout"') != 1:
        raise RuntimeError('Expected the standard three-window Workbench layout')
    (directory / 'layout').write_text(layout.replace(expected, f'screen -t "vim" 0 {start}'))
    config = directory / 'screenrc'
    config.write_text(re.sub(r'^logfile /[^\n]+$', f'logfile {directory}/window-%n.log',
                             screenrc, flags=re.MULTILINE).replace('source "$HOME/.screen_layout"',
                                                                  f'source "{directory}/layout"'))

    def rendered(frame):
        return frame['vimTitle'] and frame['welcome'] and frame['emptyBuffer'] and frame['nonemptyLines'] > 2

    with screen_session(config, 'query-' + uuid.uuid4().hex[:12]) as screen:
        wait_for(lambda: len(list(directory.glob('window-*.log'))) == 3)
        # Both paths start the same released Vim after the same layout is assembled.
        time.sleep(.15)
        queries = 0
        if policy == 'poll':
            screen('-Q', 'windows')
            queries += 1
        gate.touch()
        until = time.monotonic() + 5
        while time.monotonic() < until:
            if policy == 'poll':
                screen('-Q', 'windows')
                queries += 1
            time.sleep(.15)
        during = passive_frame(directory, screen)
        time.sleep(7)  # GNU Screen 4.9.1's default status lifetime is five seconds.
        after = passive_frame(directory, screen)
        titles = re.findall(r'(?:^|  +)\d+\S*\s+(\S+)', screen('-Q', 'windows'))
        if titles != ['vim', 'bash', 'bash'] or not rendered(after):
            raise RuntimeError('Vim did not render without user input or the normal windows changed')
        if policy == 'passive' and not rendered(during):
            raise RuntimeError('The passive control did not observe the initial Vim frame')
        if policy == 'poll' and (during['vimTitle'] or during['vimLogBytes'] or during['welcome']):
            raise RuntimeError('Frequent queries did not reproduce the GNU Screen 4.9.1 startup condition')
        return dict(policy=policy, queriesDuringFirstFiveSeconds=queries, during=during, afterSevenQuietSeconds=after,
                    windowTitles=titles)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path, help='Write a new JSON receipt')
    args = parser.parse_args()
    if os.getuid() == 0 or not Path('/etc/dotfiles/screenrc').is_file():
        parser.error('Run as the normal user of a disposable Workbench guest')
    with args.output.open('x') as output:
        records = []
        for policy in ORDER:
            with tempfile.TemporaryDirectory(prefix='screen-query-', dir='/tmp') as case:
                records.append(trial(Path(case), policy))
        json.dump(dict(screen=run('screen', '-v').strip(), vim=run('vim', '--version').splitlines()[0],
                       runnerSHA256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), trials=records),
                  output, indent=2)
        output.write('\n')
