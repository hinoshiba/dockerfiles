"""Fetch short-lived, public Git sources for an empty AI plugin home."""

import contextlib
import os
from pathlib import Path
import re
import resource
import signal
import subprocess
import sys
import tempfile
import time


SOURCES = {
    'openai': 'https://github.com/openai/codex-plugin-cc.git',
    'official': 'https://github.com/anthropics/claude-plugins-official.git',
    'ecc': 'https://github.com/affaan-m/ECC.git',
}
ECC_TAG = 'v2.2.3'
ECC_REVISION = 'c05b2d6614f62f6db0047669aa4eefb223d478f9'
TIME_LIMIT = 18
MAX_PACK = 72 * 1024**2
TRANSPORT = r'^(http\.|https\.|credential\.|url\.|protocol\.|core\.(gitproxy|sshcommand|askpass)$|remote\..*\.proxy|include(if)?\.)'


def custom_network():
    """Ordinary identity settings can coexist with an anonymous public fetch."""
    keys = {k.lower() for k, value in os.environ.items() if value}
    if any(k.startswith('git_') for k in keys) or keys & {
        'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'ssl_cert_file', 'ssl_cert_dir',
        'curl_ca_bundle', 'ssh_askpass',
    } or any(os.path.lexists(Path.home() / name) for name in ('.netrc', '.git-credentials')):
        return True
    directory = os.environ.get('DF_WORK_DIR') or os.getcwd()

    def query(*args):
        return subprocess.run(['/usr/bin/git', 'config', '--show-scope', *args], cwd=directory,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1)

    try:
        policy = query('--name-only', '--get-regexp', TRANSPORT)
        if policy.returncode == 1:
            return False
        # Apple Git supplies osxkeychain in its bundled config (scope "unknown"
        # in Xcode). The isolated download cannot use it. Explicit user/local
        # helpers still select the user's normal Git transport.
        builtin_keys = {'unknown\tcredential.helper', 'system\tcredential.helper'}
        if (sys.platform != 'darwin' or policy.returncode
                or not set(policy.stdout.splitlines()).issubset(builtin_keys)):
            return True
        helpers = query('--get-all', 'credential.helper')
        builtin_values = {'unknown\tosxkeychain', 'system\tosxkeychain'}
        return helpers.returncode != 0 or not set(helpers.stdout.splitlines()).issubset(builtin_values)
    except (OSError, subprocess.TimeoutExpired):
        return True



def clone(name, destination):
    # Bound individual packs even on a slow connection or rapidly growing upstream.
    os.umask(0o022)
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_PACK, MAX_PACK))
    flags = ['--bare', '--depth=1', '--no-tags', '--template=', '--no-recurse-submodules']
    if name == 'ecc':
        flags.extend(['--branch', ECC_TAG])
    git = '/usr/bin/git'
    os.execv(git, [git, '-c', 'core.hooksPath=/dev/null', '-c', 'credential.helper=',
                   '-c', 'http.followRedirects=false', '-c', 'transfer.fsckObjects=true',
                   'clone', *flags, '--', SOURCES[name], str(destination)])


def valid_revision(name, path, environment):
    head = subprocess.check_output(['/usr/bin/git', '--git-dir', str(path), 'rev-parse', '--verify', 'HEAD^{commit}'],
                                   cwd=path.parent, env=environment, stderr=subprocess.DEVNULL, text=True, timeout=1)
    return head.strip() == ECC_REVISION if name == 'ecc' else bool(re.fullmatch('[0-9a-f]{40}', head.strip()))


def prepare(directory, cancelled):
    """Only complete, bounded clones are exposed through the read-only mount."""
    with tempfile.TemporaryDirectory(prefix='plugin-download-', dir=directory.parent) as tmp:
        workspace = Path(tmp)
        environment = {'HOME': tmp, 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C',
                       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
                       'GIT_TERMINAL_PROMPT': '0', 'GIT_ALLOW_PROTOCOL': 'https'}
        pending = {}
        deadline = time.monotonic() + TIME_LIMIT
        try:
            for name in SOURCES:
                if cancelled.is_set():
                    break
                pending[name] = subprocess.Popen(
                    [sys.executable, '-I', str(Path(__file__).resolve()), name, str(workspace / name)],
                    cwd=workspace, env=environment, start_new_session=True, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            while pending and not cancelled.is_set() and time.monotonic() < deadline:
                for name, process in list(pending.items()):
                    status = process.poll()
                    if status is None:
                        continue
                    del pending[name]
                    path = workspace / name
                    if status == 0 and valid_revision(name, path, environment):
                        path.rename(directory / (name + '.git'))
                if pending:
                    cancelled.wait(0.05)
        except (OSError, subprocess.SubprocessError):
            # Other completed sources remain available. Claude fetches all misses itself.
            pass
        finally:
            for process in pending.values():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()


if __name__ == '__main__':
    clone(sys.argv[1], Path(sys.argv[2]))
