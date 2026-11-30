#!/usr/bin/env python3
"""Run a generated read-only project check against an installed official language image."""
import argparse
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
WORKBENCH = ROOT / 'dockerfiles/workbench'
FIXTURES = {
    'go': {
        'go.mod': 'module example.com/probe\n\ngo 1.26\n',
        'probe_test.go': '''package probe
import ("os/exec"; "testing")
func TestIsolation(t *testing.T) {
    if output, err := exec.Command("sh", "check.sh").CombinedOutput(); err != nil {
        t.Fatalf("%v: %s", err, output)
    }
}
''',
    },
    'node': {'test/probe.test.js': """require('node:test')('offline', () => {
    require('node:child_process').execFileSync('sh', ['check.sh']);
});\n"""},
    'rust': {
        'Cargo.toml': '[package]\nname="probe"\nversion="0.1.0"\nedition="2021"\n',
        'Cargo.lock': 'version=4\n[[package]]\nname="probe"\nversion="0.1.0"\n',
        'src/lib.rs': '''#[test]
fn isolation() {
    assert!(std::process::Command::new("sh").arg("check.sh").status().unwrap().success());
}
''',
    },
    'python': {'tests/test_probe.py': '''import subprocess
import unittest

class ProjectTest(unittest.TestCase):
    def test_isolation(self):
        subprocess.run(["sh", "check.sh"], check=True)
'''},
}
CHECK = '''
set -eux
test "$PWD" = /workspace
grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
grep -Eq '^CapBnd:[[:space:]]+0+$' /proc/self/status
test "$(id -u):$(id -g)" = "$(cat identity)"
# Docker Desktop may expose inactive kernel tunnel devices with network=none.
for device in /sys/class/net/*; do
    [ -f "$device/operstate" ] || continue
    [ "${device##*/}" = lo ] || test "$(cat "$device/operstate")" != up
done
test "$(wc -l < /proc/net/route)" -eq 1
test -z "${SSH_AUTH_SOCK:-}"
test ! -e /run/dockerfiles-native.sock
test ! -e /var/run/docker.sock
if touch /workspace/unexpected 2>/dev/null || touch /unexpected 2>/dev/null; then exit 1; fi
test ! -e /tmp/prior-run
touch /tmp/prior-run
if [ -f fail-next ]; then echo intentional-fixture-failure >&2; exit 23; fi
'''
RUN = '''
set -eu
project=$1 language=$2 image=$3 engine=$4 generator=$5
cd "$project"
if [ "$engine" = apple ]; then test -S /run/dockerfiles-native.sock; test ! -e /var/run/docker.sock; fi
if [ "$generator" = image ]; then
    template "$language"
else
    DOCKERFILES_TEMPLATES="$HOME/work/templates" bash "$HOME/work/template.sh" "$language"
fi
printf '%s:%s\n' "$(id -u)" "$(id -g)" > identity
trap 'rm -f fail-next identity' EXIT
make d-test-offline TARGET="${image%:*}" VERSION="${image##*:}"
touch fail-next
if make d-test-offline TARGET="${image%:*}" VERSION="${image##*:}" > "$HOME/work/failure-log" 2>&1; then exit 1; fi
grep -q intentional-fixture-failure "$HOME/work/failure-log"
'''


def fingerprint(project):
    return {p.relative_to(project): hashlib.sha256(p.read_bytes()).digest() for p in project.rglob('*')
            if p.is_file() and p.name not in ('.gitignore', 'Makefile')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('language', choices=FIXTURES)
    parser.add_argument('--engine', choices=['apple', 'docker'], default='apple')
    parser.add_argument('--workbench', default='hinoshiba/workbench:latest', help='installed native workbench image')
    parser.add_argument('--source-templates', action='store_true',
                        help='test checkout templates when the Apple workbench predates the change')
    parser.add_argument('--tool-image', help='installed image:tag (defaults to the checkout pin)')
    options = parser.parse_args()
    target = 'golang' if options.language == 'go' else options.language
    version = (ROOT / 'version' / target / 'strict').read_text().strip()
    image = options.tool_image or target + ':' + version
    with tempfile.TemporaryDirectory(prefix='df-offline-', dir='/private/tmp') as directory:
        home = Path(directory)
        work = home / 'work'
        project = work / 'project with spaces'
        project.mkdir(parents=True)
        for name, data in {**FIXTURES[options.language], 'check.sh': CHECK}.items():
            path = project / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(data)
        before = fingerprint(project)
        source_templates = options.source_templates or options.engine == 'docker'
        if source_templates:
            shutil.copytree(WORKBENCH / 'templates', work / 'templates')
            template_dir = work / 'templates' / options.language
            template_dir.mkdir(exist_ok=True)
            (template_dir / 'version').write_text(version + '\n')
            shutil.copyfile(WORKBENCH / 'scripts/template.sh', work / 'template.sh')
        (work / 'run.sh').write_text(RUN)
        env = dict(PATH=os.environ['PATH'], HOME=str(home))
        run = ['bash', str(work / 'run.sh'), str(project), options.language, image, options.engine,
               'source' if source_templates else 'image']
        command = run
        if options.engine == 'apple':
            creator, workbench = options.workbench.rsplit('/', 1)
            name, tag = workbench.rsplit(':', 1)
            if name != 'workbench':
                parser.error('--workbench expects namespace/workbench:tag')
            command = ['make', 'native-workbench', 'engine=apple', 'auto_install=n', 'ssh_files=n', 'ssh_agent=n',
                       'docker_socket=n', 'cname=df-offline-' + uuid.uuid4().hex[:12], 'work_dir=' + str(project),
                       'native_project=' + str(project), 'native_images=' + image, 'creater=' + creator, 'tag=' + tag,
                       'native_memory=' + ('1G' if options.language == 'go' else '256M'), 'cmd=' + shlex.join(run)]
        else:
            address = os.environ.get('DOCKER_HOST') or subprocess.check_output(
                ['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], text=True).strip()
            if not address.startswith('unix://'):
                parser.error('Docker check needs a local Unix-socket daemon with access to the temporary project')
            env['DOCKER_HOST'] = address
        started = time.monotonic()
        subprocess.run(command, env=env, cwd=ROOT, check=True, timeout=300)
        if before != fingerprint(project):
            raise RuntimeError('The project source or generated test artifacts changed')
        print(f'{options.engine} {image}: passing and failing cold checks verified in {time.monotonic()-started:.1f}s')


if __name__ == '__main__':
    main()
