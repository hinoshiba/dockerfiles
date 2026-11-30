#!/usr/bin/env python3
"""Exercise the launcher's read-only overlays with a local POSIX shell image."""
import argparse
import os
from pathlib import Path
import shlex
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from container_runtime import Runtime
from launch import Launcher, Options


GUEST_CHECK = """
set -eu
for path in a.env b.env; do
    test -f "$path"
    test ! -s "$path"
    if (echo writable > "$path") 2>/dev/null; then exit 1; fi
done
for path in private-a private-b; do
    test -d "$path"
    test -z "$(ls -A "$path")"
    if touch "$path/writable" 2>/dev/null; then exit 1; fi
done
test -f "/home/$LOCAL_WHOAMI/.ssh/ignored.conf"
test ! -s "/home/$LOCAL_WHOAMI/.ssh/ignored.conf"
test "$(cat visible)" = fixture
test -z "${SSH_AUTH_SOCK:-}"
test ! -e /var/run/docker.sock
printf '%s' checked > result
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('engine', choices=('apple', 'docker'))
    parser.add_argument('image', help='local image with no entrypoint and /bin/sh, cat, ls, touch (e.g. alpine:3.22)')
    args = parser.parse_args()
    runtime = Runtime(args.engine, False)
    runtime.ensure()
    if not runtime.image_exists(args.image):
        parser.error('the test image must be available locally: ' + args.image)
    with tempfile.TemporaryDirectory(prefix='dockerfiles-mask-smoke-') as directory:
        home = Path(directory).resolve()
        project = home / 'project'
        project.mkdir()
        (project / '.codex-build').write_text('exit 19\n')
        files = ('a.env', 'b.env', 'visible', 'private-a/hidden', 'private-b/hidden')
        for name in files:
            fixture = project / name
            fixture.parent.mkdir(exist_ok=True)
            fixture.write_text('fixture')
        (home / '.ssh').mkdir()
        aliased = home / '.ssh' / 'ignored.conf'
        aliased.write_text('fixture')
        (home / '.ai-ignore').write_text('*.env\nprivate-*\na.env\nprivate-a/hidden\n' + str(aliased) + '\n')
        with patch.dict(os.environ, dict(HOME=str(home), DF_TARGET='codex', DF_ENGINE=args.engine,
                                         DF_DOCKER_SOCKET='n', DF_SSH_AGENT='n', DF_AI_BUILD='n', DF_WORK_DIR=str(project),
                                         DF_ARGS=shlex.join(['-c', GUEST_CHECK])), clear=True):
            options = Options()
        options.image = args.image
        # Only the engine client needs the real host's runtime configuration.
        with patch.dict(os.environ, {'DF_CODEX_CMD': '/bin/sh'}):
            Launcher(options, runtime).start(testing=True)
        if (project / 'result').read_text() != 'checked':
            raise RuntimeError('Guest write did not reach the workspace')
        if aliased.read_text() != 'fixture' or any((project / name).read_text() != 'fixture' for name in files):
            raise RuntimeError('Guest modified a host fixture')
        if any((home / '.shared_cache').iterdir()):
            raise RuntimeError('Temporary masks survived the run')
    print(args.engine + ': file and directory masks, writable workspace and cleanup passed')


if __name__ == '__main__':
    main()
