#!/usr/bin/env python3
"""Measure the first real AI commands on Apple using a new empty home per run."""
import argparse
import json
import os
from pathlib import Path
import signal
import statistics
import subprocess
import tempfile
import threading
import time

REPO = Path(__file__).resolve().parents[1]

# Verify the actual installed plugin payloads before accepting a timing. The
# bootstrap is best-effort during normal interactive use and can exit zero
# after a transient marketplace failure.
GUEST = r'''
import json
from pathlib import Path
import os
import subprocess
import sys

home = Path.home()
target, skills = sys.argv[1:]
assert os.geteuid() != 0
if skills == 'full':
    for client in ('.agents', '.claude', '.codex'):
        assert (home / client / 'skills/readable-code/SKILL.md').is_file()

def verify_plugins(tool):
    if skills == 'minimal':
        assert not (home / '.claude/.standard-skills.bootstrap').exists()
        assert not (home / '.codex/.cc-plugin-codex.bootstrap').exists()
    elif tool == 'claude':
        records = json.loads((home / '.claude/plugins/installed_plugins.json').read_text())['plugins']
        for name in ('codex@openai-codex', 'security-guidance@claude-plugins-official', 'ecc@dockerfiles-ecc'):
            record = next(entry for entry in records[name] if entry['scope'] == 'user')
            assert Path(record['installPath']).is_dir(), name
        assert (home / '.claude/dockerfiles-ecc/bootstrapped').is_file()
    else:
        assert (home / '.codex/.cc-plugin-codex.bootstrap').is_file()
        assert (home / '.codex/config.toml').is_file()
        assert any((home / '.codex/plugins/cache').rglob('.codex-plugin/plugin.json'))

for tool in (target, 'claude' if target == 'codex' else 'codex'):
    version = subprocess.check_output([tool, '--version'], text=True).strip()
    verify_plugins(tool)
    received = sum(int((device / 'statistics/rx_bytes').read_text())
                   for device in Path('/sys/class/net').iterdir() if device.name != 'lo' and device.is_dir())
    print('DF_AI_RESULT ' + json.dumps(dict(tool=tool, version=version, rx=received)), flush=True)
'''


def run(options, target, scope):
    with tempfile.TemporaryDirectory(prefix='first-ai-home-', dir='/private/tmp') as directory:
        home = Path(directory)
        project = home / 'workspace with spaces'
        project.mkdir()
        (project / 'verify.py').write_text(GUEST)
        env = dict(HOME=directory, PATH=os.environ['PATH'], SKILLS_BOOTSTRAP='1' if scope == 'full' else '0')
        command = ['make', 'test', 'engine=apple', 'auto_install=n', 'docker_socket=n', 'ssh_agent=n',
                   'ssh_files=n', 'ai_build=n', 'target=' + target, 'AI_TOOLS=' + options.mode,
                   'creater=' + options.namespace, 'tag=' + options.tag, 'work_dir=' + str(project),
                   target.upper() + '_CMD=python3 verify.py ' + target + ' ' + scope]
        events = []
        start = time.monotonic()
        with subprocess.Popen(command, cwd=options.checkout, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, start_new_session=True) as process:
            expired = threading.Event()

            def stop_on_timeout():
                if process.poll() is None:
                    expired.set()
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

            timer = threading.Timer(options.timeout, stop_on_timeout)
            timer.start()
            try:
                for line in process.stdout:
                    if line.startswith('DF_AI_RESULT '):
                        event = json.loads(line.removeprefix('DF_AI_RESULT '))
                        event['seconds'] = round(time.monotonic() - start, 3)
                        events.append(event)
                    elif options.verbose:
                        print(line, end='', flush=True)
                    elif any(word in line.lower() for word in ('warn', 'error', 'failed', 'traceback')):
                        print(line, end='', flush=True)
                status = process.wait()
            finally:
                timer.cancel()
                timer.join()
            if expired.is_set():
                # A killed CLI may leave its guest running. Match only this
                # unique workspace before removing the benchmark's VM.
                listing = subprocess.check_output(['container', 'ls', '--all', '--format', 'json'], text=True)
                for item in json.loads(listing):
                    config = item['configuration']
                    if (config['initProcess'].get('workingDirectory') == str(project)
                            and any(mount.get('source') == str(project) for mount in config['mounts'])):
                        subprocess.run(['container', 'rm', '--force', item['id']], check=True)
                raise TimeoutError(f'{target}/{scope} exceeded {options.timeout} seconds')
        if status or [event['tool'] for event in events] != [target, 'claude' if target == 'codex' else 'codex']:
            raise RuntimeError(f'Incomplete {target}/{scope} measurements (make returned {status}); rerun with --verbose')
        return dict(mode=options.mode, target=target, scope=scope, first=events[0], both=events[1],
                    complete=round(time.monotonic() - start, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', required=True, help='locally loaded Linux arm64 claude-codex tag')
    parser.add_argument('--namespace', default='localhost', help='image repository namespace')
    parser.add_argument('--checkout', type=Path, default=REPO, help='launcher checkout matching the image')
    parser.add_argument('--mode', choices=('latest', 'cached', 'on-demand', 'on-demand-latest'), default='latest')
    parser.add_argument('--target', choices=('codex', 'claude', 'both'), default='both')
    parser.add_argument('--skills', choices=('minimal', 'full', 'both'), default='both')
    parser.add_argument('--samples', type=int, default=3)
    parser.add_argument('--timeout', type=int, default=300, help='wall-clock limit for one VM launch, in seconds')
    parser.add_argument('--verbose', action='store_true', help='include the complete guest bootstrap log')
    options = parser.parse_args()
    if options.samples < 1 or options.timeout < 1:
        parser.error('--samples and --timeout must be positive')
    targets = ['codex', 'claude'] if options.target == 'both' else [options.target]
    scopes = ['minimal', 'full'] if options.skills == 'both' else [options.skills]
    for scope in scopes:
        for target in targets:
            runs = []
            for _ in range(options.samples):
                record = run(options, target, scope)
                print(json.dumps(record), flush=True)
                runs.append(record)
            for phase in ('first', 'both'):
                elapsed = statistics.median(run[phase]['seconds'] for run in runs)
                mib = statistics.median(run[phase]['rx'] for run in runs) / 2**20
                print(f'{options.mode}/{scope}/{target}: {phase} median {elapsed:.2f} s, {mib:.1f} MiB received', flush=True)


if __name__ == '__main__':
    main()
