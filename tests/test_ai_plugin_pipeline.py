"""Exercise the eager guest startup functions with separately gated installers and plugins."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


ENTRYPOINT = Path(__file__).resolve().parents[1] / 'dockerfiles/claude-codex/exec_user.sh'
SUDO = r'''
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
if args[:3] == ['-H', '-u', 'fixture']:
    args = args[3:]
elif args[:2] in (['-iu', 'fixture'], ['-u', 'fixture']):
    args = args[2:]
else:
    raise SystemExit('unexpected guest identity: ' + repr(args))
for name in ('DOCKERFILES_AI_PACKAGE_SEEDS', 'DOCKERFILES_AI_DIRECT_SEEDS',
             'DOCKERFILES_AI_DEFAULT_RESOLVER', 'DOCKERFILES_AI_PLUGIN_SEEDS', 'CLAUDE_CODE_PLUGIN_PREFER_HTTPS'):
    os.environ.pop(name, None)
if args[0] == 'env':
    args.pop(0)
    while '=' in args[0] and not args[0].startswith('/'):
        key, value = args.pop(0).split('=', 1)
        os.environ[key] = value
root = Path(os.environ['PIPELINE_ROOT'])
def event(name):
    with (root / 'events').open('a') as out:
        print(name, file=out)
def wait_for(name):
    until = time.monotonic() + 8
    while not (root / name).exists():
        if time.monotonic() > until:
            raise SystemExit('stalled at ' + name)
        time.sleep(.01)
if args[0] == '/usr/local/libexec/install-latest-ai':
    tool = args[1]
    assert args[2] == ('/run/dockerfiles-codex' if tool == 'codex' else str(root / 'home/.local'))
    assert os.environ['DOCKERFILES_AI_PACKAGE_SEEDS'] == os.environ['DOCKERFILES_AI_DIRECT_SEEDS'] == '1'
    assert os.environ['DOCKERFILES_AI_DEFAULT_RESOLVER'] == '1'
    event('install ' + tool)
    wait_for('allow-install-' + tool)
    event('installed ' + tool)
    sys.exit(17 if os.getenv('FAIL_TOOL') == tool else 0)
if args[:2] == ['bash', '/usr/local/bin/setup_skills.sh']:
    scope = args[2]
    assert os.getenv('CLAUDE_CODE_PLUGIN_PREFER_HTTPS') == (os.getenv('EXPECTED_HTTPS') if scope == 'claude' else None)
    assert os.environ['DOCKERFILES_AI_PLUGIN_SEEDS'] == '1'
    assert '/run/dockerfiles-codex/bin' in os.environ['PATH'].split(os.pathsep)
    if os.getenv('SKILLS_BOOTSTRAP') == '0':
        sys.exit(0)
    event('skills ' + scope)
    if scope != 'local':
        wait_for('allow-skills-' + scope)
    event('finished ' + scope)
    sys.exit(21 if os.getenv('FAIL_SKILLS') == scope else 0)
if args[0] == 'tee':
    os.execv('/usr/bin/tee', args)
if args[:2] == ['bash', '-c']:
    event('command')
    sys.exit(0)
raise SystemExit('unexpected command: ' + repr(args))
'''


class EagerPluginPipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.events = self.root / 'events'
        self.events.touch()
        (self.root / 'sudo').write_text('#!' + sys.executable + '\n' + SUDO)
        (self.root / 'sudo').chmod(0o755)
        # Invoke the real setup and command handoff, without creating a guest
        # account, touching a host socket, or invoking a privileged host sudo.
        declarations = ENTRYPOINT.read_text().split('\nuser_home="/home/${LOCAL_WHOAMI}"')[0]
        declarations = declarations.replace('source /usr/local/lib/dockerfiles/guest-init.sh', '')
        declarations = declarations.replace('source /usr/local/lib/dockerfiles/ai-session.sh',
                                            ENTRYPOINT.with_name('ai-session.sh').read_text())
        self.harness = declarations + '''
user_home="$PIPELINE_ROOT/home"
prepare_ai_session
tool_env+=(PIPELINE_FIXTURE=1)
install() { [[ "$*" == '-d -m 700 -o fixture /run/dockerfiles-codex' ]]; }
npm() { exit 1; }
setup_startup_tools
exec_usershell /bin/bash
'''

    def lines(self):
        return self.events.read_text().splitlines()

    def allow(self, phase):
        (self.root / ('allow-' + phase)).touch()

    def expect(self, event):
        deadline = time.monotonic() + 5
        while event not in self.lines():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                self.fail(f'missing {event!r}: {self.lines()}')
            time.sleep(.01)

    def start(self, **extra):
        env = dict(PATH=str(self.root) + ':/usr/bin:/bin', PIPELINE_ROOT=str(self.root),
                   HOME=str(self.home), LOCAL_WHOAMI='fixture', WORK_DIR=str(self.root), AI_TOOLS='latest',
                   DOCKERFILES_AI_PACKAGE_SEEDS='1', DOCKERFILES_AI_DIRECT_SEEDS='1', DOCKERFILES_AI_PLUGIN_SEEDS='1',
                   DOCKERFILES_AI_DEFAULT_RESOLVER='1', **extra)
        self.proc = subprocess.Popen(['bash', '-c', self.harness], env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True)
        def finish():
            for tool in ('claude', 'codex'):
                self.allow('install-' + tool)
                self.allow('skills-' + tool)
            self.proc.communicate(timeout=8)
        self.addCleanup(finish)

    def check_order(self, first, second):
        self.start(FAIL_SKILLS=second, CLAUDE_CODE_PLUGIN_PREFER_HTTPS='0', EXPECTED_HTTPS='0')
        self.expect('install ' + second)
        self.allow('install-' + first)
        self.expect('skills ' + first)
        self.assertNotIn('installed ' + second, self.lines())
        self.assertNotIn('command', self.lines())
        self.allow('install-' + second)
        self.expect('skills ' + second)
        self.allow('skills-' + second)
        self.expect('finished ' + second)
        self.assertNotIn('command', self.lines())
        self.allow('skills-' + first)
        self.assertEqual(self.proc.wait(timeout=5), 0)
        output, _ = self.proc.communicate()
        self.assertEqual(output.count('[skills] Standard skills bootstrap complete.'), 1)
        events = self.lines()
        self.assertEqual(events[-1], 'command')
        self.assertEqual(events.count('skills local'), 1)
        for name in ('.bashrc', '.profile'):
            lines = (self.home / name).read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn('/run/dockerfiles-codex/bin', lines[0])

    def test_claude_plugins_start_while_codex_is_still_installing(self):
        self.check_order('claude', 'codex')

    def test_codex_plugins_start_while_claude_is_still_installing(self):
        self.check_order('codex', 'claude')

    def test_failed_install_skips_its_plugins_and_waits_for_the_other_worker(self):
        self.start(FAIL_TOOL='claude')
        self.allow('install-claude')
        self.allow('install-codex')
        self.expect('skills codex')
        self.expect('installed claude')
        self.assertIsNone(self.proc.poll())
        self.allow('skills-codex')
        self.assertEqual(self.proc.wait(timeout=5), 17)
        events = self.lines()
        self.assertNotIn('skills claude', events)
        self.assertNotIn('command', events)
        self.assertFalse((self.home / '.profile').exists())

    def test_disabled_bootstrap_omits_the_completion_message(self):
        self.allow('install-claude')
        self.allow('install-codex')
        self.start(SKILLS_BOOTSTRAP='0')
        output, _ = self.proc.communicate(timeout=5)
        self.assertEqual(self.proc.returncode, 0, output)
        self.assertNotIn('[skills] Standard skills bootstrap complete.', output)
        self.assertNotIn('skills local', self.lines())
