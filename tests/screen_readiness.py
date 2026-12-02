"""Failure-only observations for the disposable GNU Screen lifecycle fixture."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import uuid


TITLE = b'\x1bkvim\x1b\\'
LOG_STATE = r"""
import hashlib, json, os, sys
from pathlib import Path
previous = json.loads(sys.argv[1])
result = []
for log in sorted((Path.home() / '.shared_cache/screen-log').glob('*.log'))[:32]:
    identity = hashlib.sha256(os.fsencode(log.name)).hexdigest()[:16]
    stat = log.stat()
    offset = previous.get(identity, 0)
    with log.open('rb') as source:
        start = max(0, stat.st_size - 1048576)
        source.seek(start)
        data = source.read(1048576)
    marker = b'\x1bkvim\x1b\\'
    result.append(dict(id=identity, inode=stat.st_ino, size=stat.st_size, previous=offset,
                       tailContainsTitle=marker in data, appendedTitle=marker in data[max(0,offset-start):]))
print(json.dumps(result))
"""
GUEST_STATE = r"""
import fcntl, json, os, re, struct, sys, termios
from pathlib import Path
result = []
for proc in Path('/proc').glob('[0-9]*'):
    try:
        name = (proc / 'comm').read_text().strip()
        if name.lower() not in ('screen','vim','vi','bash'):
            continue
        info = (proc/'status').read_text()
        state = re.search(r'^State:\s*(\w)', info, re.M)[1]
        uid = int(re.search(r'^Uid:\s*(\d+)', info, re.M)[1])
        tty = os.path.basename(os.readlink(proc / 'fd/0'))
        item=dict(name=name, state=state, uid=uid, stdinTTY=tty.isdigit() or tty.startswith('tty'))
        if name.lower() in ('vi','vim','screen') and item['stdinTTY']:
            try:
                with (proc/'fd/0').open('rb', buffering=0) as terminal:
                    item['ttyDimensions']=list(struct.unpack('HHHH', fcntl.ioctl(terminal,termios.TIOCGWINSZ,bytes(8)))[:2])
                item['waitChannel']=(proc/'wchan').read_text().strip()
                try:
                    children=(proc/'task'/proc.name/'children').read_text().split()
                except OSError:
                    children=[]
                commands=[]
                for pid in children[:16]:
                    try:
                        command=(Path('/proc')/pid/'comm').read_text().strip()
                        commands.append(command if command in ('bash','sh','git','curl','vim','screen') else 'other')
                    except FileNotFoundError:
                        pass
                item['children']=commands
                try:
                    call=(proc/'syscall').read_text().split()[0]
                    item['activeSyscall']=int(call) if call.lstrip('-').isdigit() else None
                except OSError:
                    pass
                io=(proc/'io').read_text()
                item['readCalls']=int(re.search(r'^syscr:\s*(\d+)', io, re.M)[1])
                item['writeCalls']=int(re.search(r'^syscw:\s*(\d+)', io, re.M)[1])
            except (FileNotFoundError, PermissionError, OSError):
                pass
        result.append(item)
    except (FileNotFoundError, PermissionError, OSError):
        continue
print(json.dumps(result[:64]))
"""


def runtime_phases(pid):
    phases = set()
    pending = [pid]
    for _ in range(64):
        if not pending:
            break
        parent = pending.pop()
        children = subprocess.run(['pgrep', '-P', str(parent)], capture_output=True, text=True, timeout=2)
        for child in children.stdout.split():
            if not child.isdigit():
                continue
            pending.append(int(child))
            proc = subprocess.run(['ps', '-o', 'command=', '-p', child], capture_output=True, text=True, timeout=2)
            match = re.search(r'(?:^|/)(?:container|docker)\s+(image pull|pull|run|exec|start|inspect)(?:\s|$)', proc.stdout)
            if match:
                phases.add(match[1])
    return sorted(phases)


def vim_pane_visible(display):
    return bool(display and display['nonemptyLines'] > 2 and not display['containsScreenStart']
                and (display['containsVim'] or display['containsEmptyBuffer']))


def initial_display(guest, screen):
    probe = '/tmp/screen-probe-' + uuid.uuid4().hex
    try:
        if screen('-p', '0', '-X', 'hardcopy', probe).returncode:
            return None
        result = guest('python3', '-I', '-c',
                       'import json,sys; b=open(sys.argv[1],"rb").read(16384); '
                       'print(json.dumps({"lines":len(b.splitlines()),"nonemptyLines":sum(bool(l.strip()) for l in b.splitlines()),'
                       '"containsVim":b"VIM" in b,"containsEmptyBuffer":b"~" in b,"containsScreenStart":b":screen (vim)" in b}))', probe)
        return json.loads(result.stdout) if result.returncode == 0 else None
    finally:
        guest('rm', '-f', probe)


def observations(runtime, name, env, home, previous_sizes, process, phase, record, transcript, directory, action):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ValueError('Select a private diagnostics directory owned by the current user')
    prefix = f"pair-{record['pair']}-{record['layout']}-boot-{record['boot']}-{uuid.uuid4().hex[:8]}"
    tail = directory / (prefix + '.pty')
    tail.write_bytes(bytes(transcript))
    tail.chmod(0o600)

    def run(argv):
        try:
            return subprocess.run(argv, env=env, capture_output=True, text=True, errors='replace', timeout=5)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(argv, 124, '', '')

    def guest(*args):
        return run([runtime, 'exec', name, '/usr/local/bin/exec_user.sh', *args])

    def screen(*args):
        return guest('screen', '-S', 'profile-check', *args)

    def parsed(command):
        return json.loads(command.stdout) if command.returncode == 0 else None

    offset = {hashlib.sha256(os.fsencode(path.name)).hexdigest()[:16]: size for path, size in previous_sizes.items()}
    detail = dict(record, phase=phase, makeExit=process.poll(), makeDescendantRuntimePhases=runtime_phases(process.pid),
                  ptyTailBytes=tail.stat().st_size)
    marker = home / 'work/invocations'
    detail['commandInvocations'] = marker.read_text().splitlines().count('run') if marker.is_file() else 0
    detail['containerPresent'] = run([runtime, 'inspect', name]).returncode == 0
    detail['hostLogs'] = parsed(run(['python3', '-I', '-c', LOG_STATE, json.dumps(offset)]))
    if detail['containerPresent']:
        if phase == 'initial' and record['layout'] == 'default':
            # Querying the windows list itself can display a timed Screen message.
            # Use only the mounted files before the first session command.
            time.sleep(7)
            detail['hostLogsAfterQuerySilence'] = parsed(run(['python3', '-I', '-c', LOG_STATE, json.dumps(offset)]))
            detail['windowAfterQuerySilence'] = initial_display(guest, screen)
        listing = guest('screen', '-ls')
        detail['attachedSessions'] = listing.stdout.count('(Attached)')
        detail['detachedSessions'] = listing.stdout.count('(Detached)')
        windows = screen('-Q', 'windows')
        detail['windowTitles'] = re.findall(r'(?:^|  +)\d+\S*\s+(\S+)', windows.stdout)[:8]
        title = screen('-p', '0', '-Q', 'title').stdout.strip()
        detail['windowZeroTitle'] = title if title in ('vim', '[]', 'bash', 'userleft', 'userright') else 'other'
        detail['guestLogs'] = parsed(guest('python3', '-I', '-c', LOG_STATE, json.dumps(offset)))
        detail['guestProcesses'] = parsed(guest('python3', '-I', '-c', GUEST_STATE))
        detail['windowZeroHardcopy'] = initial_display(guest, screen)
        if record['layout'] == 'default' and any(p['name'] in ('vim', 'vi') for p in detail['guestProcesses'] or []):
            # Apply one stimulus after capturing the untouched window. A resize
            # reaches the outer CLI; Ctrl-L reaches the selected window's Vim.
            if action == 'resize':
                os.killpg(process.pid, signal.SIGWINCH)
            else:
                screen('-p', '0', '-X', 'stuff', '\x0c')
            time.sleep(.5)
            detail['controlledAction'] = action
            detail['windowAfterAction'] = initial_display(guest, screen)
            detail['guestLogsAfterAction'] = parsed(guest('python3', '-I', '-c', LOG_STATE, json.dumps(offset)))
            proof = home / 'work/diagnostic-vim'
            cmd = ('\x1b:call writefile(["ready", string(v:vim_did_enter), string(&lines), string(&columns), '
                   '&term], expand("$HOME/work/diagnostic-vim"))\r')
            if screen('-p', '0', '-X', 'stuff', cmd).returncode == 0:
                deadline = time.monotonic() + 3
                while not proof.exists() and time.monotonic() < deadline:
                    time.sleep(.1)
                contents = proof.read_text().splitlines() if proof.exists() else []
                detail['vimCommandReachedHost'] = bool(contents) and contents[0] == 'ready'
                if len(contents) == 5 and all(x.isdigit() for x in contents[1:4]):
                    detail['vimInternal'] = dict(didEnter=contents[1] == '1', rows=int(contents[2]),
                                                 columns=int(contents[3]), screenTerm=contents[4] == 'screen-256color')

    report = directory / (prefix + '.json')
    with report.open('x') as stream:
        json.dump(detail, stream, indent=2)
        stream.write('\n')
    report.chmod(0o600)
    return report.name
