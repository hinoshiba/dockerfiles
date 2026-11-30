#!/usr/bin/env python3
"""Time complete Apple VM launches with real AI CLIs and an isolated user cache."""
import argparse
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import time


REPO = Path(__file__).resolve().parents[1]
GUEST_CHECK = '''
set -eu
test "$(id -u)" != 0
test -f "$HOME/.codex/skills/readable-code/SKILL.md"
test -f "$HOME/.claude/skills/verify-deliverables/SKILL.md"
if [ "${DISABLE_AUTOUPDATER:-}" = 1 ]; then
    cached="$HOME/.claude/.dockerfiles-tools/$(uname -m)/claude"
    test "$(readlink -f "$(command -v claude)")" = "$cached"
    test "$(stat -c '%a:%u' "$cached")" = "700:$(id -u)"
fi
codex --version
claude --version
'''


def prepare_workspace(home):
    project = home / 'workspace with spaces'
    project.mkdir(parents=True)
    (project / 'check.sh').write_text(GUEST_CHECK)
    # Measure tool startup with plugin downloads already satisfied.
    for name, marker in (('.claude', '.standard-skills.bootstrap'), ('.codex', '.cc-plugin-codex.bootstrap')):
        path = home / '.shared_ai_cache' / name
        path.mkdir(parents=True, mode=0o700)
        (path / marker).touch()
    return project


def measure(mode, checkout, namespace, tag, home, project):
    env = dict(HOME=str(home), PATH=os.environ['PATH'], SKILLS_BOOTSTRAP='1', ECC_BOOTSTRAP='0')
    command = ['make', 'test', 'target=codex', 'engine=apple', 'auto_install=n',
               'docker_socket=n', 'creater=' + namespace, 'tag=' + tag,
               'work_dir=' + str(project), 'CODEX_CMD=bash check.sh', 'AI_TOOLS=' + mode]
    started = time.perf_counter()
    subprocess.run(command, cwd=checkout, env=env, check=True)
    return time.perf_counter() - started


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--creater', default='hinoshiba', help='repository namespace for claude-codex')
    parser.add_argument('--tag', default='latest', help='locally loaded candidate image tag')
    parser.add_argument('--baseline-checkout', type=Path, default=REPO, help='checkout for the latest-on-launch run')
    parser.add_argument('--baseline-namespace', help='baseline image namespace, defaults to --creater')
    parser.add_argument('--baseline-tag', help='baseline image tag, defaults to --tag')
    parser.add_argument('--samples', type=int, default=3)
    options = parser.parse_args()
    if options.samples < 1:
        parser.error('--samples must be positive')

    with tempfile.TemporaryDirectory(prefix='dockerfiles-ai-tools-') as directory:
        original = Path(directory) / 'original home'
        candidate = Path(directory) / 'candidate home'
        runs = {
            'latest': (options.baseline_checkout, options.baseline_namespace or options.creater,
                       options.baseline_tag or options.tag, original, prepare_workspace(original)),
            'cached': (REPO, options.creater, options.tag, candidate, prepare_workspace(candidate)),
        }
        cold = measure('cached', *runs['cached'])
        cache = list((candidate / '.shared_ai_cache/.claude/.dockerfiles-tools').glob('*/claude'))
        if len(cache) != 1 or not os.access(cache[0], os.X_OK):
            raise RuntimeError('Select an image with AI_TOOLS=cached support')
        samples = {'latest': [], 'cached': []}
        for index in range(options.samples):
            order = ('latest', 'cached') if index % 2 == 0 else ('cached', 'latest')
            for mode in order:
                samples[mode].append(measure(mode, *runs[mode]))
        latest, cached = (statistics.median(samples[mode]) for mode in ('latest', 'cached'))
        print(f'First cached launch {cold:.2f} s')
        print(f'{options.samples} paired launches, median latest {latest:.2f} s, cached {cached:.2f} s')
        print(f'Time reduction {(1 - cached / latest) * 100:.1f}%')


if __name__ == '__main__':
    main()
