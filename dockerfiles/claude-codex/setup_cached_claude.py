#!/usr/bin/env python3
"""Publish a user-installed Claude executable in the shared, architecture-specific cache."""
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile


def prepare(mode):
    if mode not in ('cached', 'refresh'):
        raise ValueError('AI_TOOLS must be cached or refresh')
    if not os.geteuid():
        raise RuntimeError('The Claude cache must be prepared by the guest user')

    os.umask(0o077)
    cache = Path.home() / '.claude' / '.dockerfiles-tools' / platform.machine()
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    installed = cache / 'claude'
    if mode == 'refresh' or not installed.is_file() or not os.access(installed, os.X_OK):
        install(cache, installed, mode)

    # Expose only Claude on PATH. Sibling files from the shared cache must not
    # shadow the image's Codex, shell or plugin commands.
    command = Path.home() / '.local' / 'bin' / 'claude'
    command.parent.mkdir(parents=True, exist_ok=True)
    try:
        command.symlink_to(installed)
    except FileExistsError:
        if not command.is_symlink() or os.readlink(command) != str(installed):
            raise RuntimeError('Cannot use cached Claude with an existing ' + str(command))


def install(cache, installed, mode):
    # Keep npm's downloads and dependency tree in the disposable VM. Only its
    # verified standalone executable needs to cross the host mount.
    with tempfile.TemporaryDirectory(prefix='dockerfiles-npm-') as directory:
        prefix = Path(directory)
        subprocess.run(['npm', 'install', '--global', '--prefix', directory,
                        '--cache', str(prefix / 'cache'), '--registry=https://registry.npmjs.org',
                        '--include=optional', '--allow-scripts=@anthropic-ai/claude-code',
                        '--no-audit', '--no-fund', '@anthropic-ai/claude-code@latest'],
                       cwd=directory, check=True)
        with tempfile.TemporaryDirectory(prefix='.install-', dir=cache) as staging:
            candidate = Path(staging) / 'claude'
            shutil.copyfile(prefix / 'bin' / 'claude', candidate)
            candidate.chmod(0o700)
            subprocess.run([str(candidate), '--version'], cwd=staging, check=True)
            if mode == 'refresh':
                os.replace(candidate, installed)
                return
            # File locks are not shared between all Apple guest VMs. A late
            # initializer must never overwrite another guest's completed refresh.
            try:
                os.link(candidate, installed)
            except FileExistsError:
                if not installed.is_file() or not os.access(installed, os.X_OK):
                    raise RuntimeError('Invalid Claude cache entry; retry with AI_TOOLS=refresh')


if __name__ == '__main__':
    try:
        prepare(sys.argv[1])
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
