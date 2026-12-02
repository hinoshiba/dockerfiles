"""Capture a Japanese file-pane redraw from a disposable Workbench Screen session."""
import base64
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time


SCREENRC = """startup_message off
msgwait 0
msgminwait 0
term screen-256color
termcapinfo xterm* ti@:te@
defutf8 on
defencoding utf8
encoding utf8 utf8
caption always "CAP<%t>|"
hardstatus alwayslastline "HST<%t>|"
"""
VIMRC = """source /etc/dotfiles/vimrc
function! PrepareRedraw(timer)
  execute 'NERDTree ' . fnameescape($PROJECT)
  wincmd p
  redraw!
  call writefile([expand('%:t'), string(winnr('$'))], $HOME . '/ready')
endfunction
nnoremap <silent> Q :redraw!<Bar>call writefile(['ok'], $HOME . '/redrawn')<CR>
autocmd VimEnter * call timer_start(100, function('PrepareRedraw'))
"""


def capture_until_quiet(master, marker):
    tape = bytearray()
    deadline = time.monotonic() + 15
    last_output = time.monotonic()
    while time.monotonic() < deadline:
        if select.select([master], [], [], 0.05)[0]:
            packet = os.read(master, 65536)
            if not packet or len(tape) + len(packet) > 25600:
                raise RuntimeError('Unexpected Screen PTY output size')
            tape.extend(packet)
            last_output = time.monotonic()
        if marker.exists() and time.monotonic() - last_output > 0.3:
            return bytes(tape)
    raise TimeoutError('Vim did not finish the requested drawing operation')


def controlling_terminal():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def capture(home, width, height):
    project = home / 'project'
    sockets = home / 'sockets'
    project.mkdir()
    sockets.mkdir(mode=0o700)
    (home / '.shared_cache/vim').mkdir(parents=True)
    (home / '.vim').symlink_to('/var/dotfiles/.vim')
    filename = '資' * 22 + '.txt'
    (project / filename).write_text('BODY<本文>X\n二行目の日本語\n')
    (project / '隣の資料.txt').touch()
    (home / 'screenrc').write_text(SCREENRC)
    (home / 'vimrc').write_text(VIMRC)
    env = dict(HOME=str(home), PATH=os.environ['PATH'], PROJECT=str(project), SCREENDIR=str(sockets),
               TERM='xterm-256color', LC_ALL='C.UTF-8')
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', height, width, 0, 0))
    cmd = ['screen', '-U', '-S', 'fixture', '-c', str(home / 'screenrc'), '-t', 'initial',
           'vim', '-Nu', str(home / 'vimrc'), '-N', '-n', '-i', 'NONE', '--', filename]
    process = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, preexec_fn=controlling_terminal,
                               cwd=project, env=env)
    os.close(slave)
    try:
        before = capture_until_quiet(master, home / 'ready')
        if (home / 'ready').read_text().splitlines() != [filename, '2']:
            raise RuntimeError('Expected the Japanese file to have focus beside NERDTree')
        os.write(master, b'Q')
        redraw = capture_until_quiet(master, home / 'redrawn')
        title = subprocess.check_output(['screen', '-S', 'fixture', '-p', '0', '-Q', 'title'], env=env)
        if not redraw:
            raise RuntimeError('Screen produced no data for the requested redraw')
        return dict(before=base64.b64encode(before).decode('ascii'), redraw=base64.b64encode(redraw).decode('ascii'),
                    stableVimTitle=title.strip() == b'vim')
    finally:
        subprocess.run(['screen', '-S', 'fixture', '-X', 'quit'], env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        os.close(master)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


if __name__ == '__main__':
    if os.getuid() == 0:
        raise SystemExit('Run this capture as the disposable guest user')
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(capture(Path(directory), int(sys.argv[1]), int(sys.argv[2]))))
