#!/usr/bin/env python3
"""Make's portable launcher; deliberately not a Docker CLI emulation layer."""
import contextlib
import grp
import glob
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time

from container_runtime import (DOCKER_SERVER_VERSION, GPG_MOUNT_LABEL, GPG_POLICY_MOUNT, GPG_POLICY_PREFIX,
                               Runtime, apple_run_platform, image_repository)


AI_PACKAGE_MOUNT = Path('/run/dockerfiles-ai-packages')
AI_PLUGIN_MOUNT = Path('/run/dockerfiles-ai-plugins')
SSH_SOURCE_LABEL = 'io.github.hinoshiba.ssh-agent-path-sha256'
DOCKER_SOCKET_LABEL = 'io.github.hinoshiba.docker-socket-path-sha256'
DOCKER_SOCKET_PATH = '/var/run/docker.sock'
DESKTOP_PROXY_PATH = '/run/host-services/docker.proxy.sock'


def guest_gpg_policy_mount():
    if sys.platform != 'linux':
        return False
    # An old image's sudo can clear the environment even on first entry.
    # Each opt-out guest gets its own empty mount so no existing directory is hidden.
    return any(GPG_POLICY_MOUNT.fullmatch(str(path)) and path.is_mount()
               for path in Path('/run').glob(Path(GPG_POLICY_PREFIX).name + '*'))


class Options:
    def __init__(self):
        for key in ('target', 'tag', 'mount', 'root', 'autorm', 'creater', 'port',
                    'cname', 'daemon', 'cmd', 'autorebuild', 'nocache', 'work_dir',
                    'localimg', 'args', 'ai_build', 'ssh_agent', 'docker_socket', 'docker_ssh_agent'):
            setattr(self, key, os.environ.get('DF_' + key.upper(), ''))
        if not self.docker_socket and os.environ.get('DOCKER_SOCKET_DISABLED') == '1':
            self.docker_socket = 'n'
        self.repo = Path(os.environ.get('DF_REPO') or Path(__file__).resolve().parents[1])
        self.home = Path.home()
        self.engine = os.environ.get('DF_ENGINE') or 'auto'
        self.docker_backend = os.environ.get('DF_DOCKER_BACKEND') or 'auto'
        if self.docker_backend not in ('auto', 'docker'):
            raise ValueError('docker_backend must be auto or docker')
        self.ssh_files_disabled = (os.environ.get('DF_SSH_FILES') == 'n'
                                   or os.environ.get('DOCKERFILES_SSH_FILES_DISABLED') == '1')
        self.gpg_files_disabled = (os.environ.get('DF_GPG_FILES') == 'n'
                                   or os.environ.get('DOCKERFILES_GPG_FILES_DISABLED') == '1'
                                   or guest_gpg_policy_mount())
        self.auto_install = os.environ.get('DF_AUTO_INSTALL', 'y') != 'n'
        self.explicit_work_dir = bool(self.work_dir)
        self.work_dir = str(Path(self.work_dir or os.getcwd()).absolute())
        if self.mount:
            self.mount = os.path.abspath(self.mount)
        self.image_target = 'claude-codex' if self.target in ('claude', 'codex') else self.target
        self.creater = 'localhost' if self.localimg else (self.creater or 'hinoshiba')
        self.name = 'localhost' if self.localimg else (self.cname or self.target)
        self.image = self.creater + '/' + self.image_target + ':' + (self.tag or 'latest')
        self.uid = os.getuid()
        self.gid = self.uid if platform.system() == 'Darwin' else os.getgid()
        self.user = pwd.getpwuid(os.geteuid()).pw_name
        self.group = grp.getgrgid(os.getegid()).gr_name
        self.ai = self.target in ('codex', 'claude')
        repository = image_repository(self.image)
        public_ai = (self.ai and repository == 'docker.io/hinoshiba/claude-codex'
                     and os.environ.get('AI_TOOLS') in (None, '', 'latest'))
        public_workbench = (self.target == 'workbench' and repository == 'docker.io/hinoshiba/workbench'
                            and self.engine != 'docker' and apple_run_platform() == 'linux/arm64')
        self.apple_rootfs = os.environ.get('DF_APPLE_ROOTFS') or ('auto' if public_ai or public_workbench else 'n')


def is_socket(path):
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


def ssh_agent_listens(path):
    if not path or not is_socket(path):
        return False
    import socket

    # An agent that exited can leave a socket inode. Connect without issuing
    # any agent protocol request, so no identities or signatures are requested.
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.25)
            client.connect(path)
        return True
    except OSError:
        return False


class Launcher:
    def __init__(self, options=None, runtime=None):
        self.o = options or Options()
        self.runtime = runtime or Runtime(self.o.engine, self.o.auto_install)
        self.mount_sources = {}
        self.workbench_starts_as_root = False
        self.initial_image_lookup = None
        self.native_ai = None
        self.rootless_socket = ''

    def check_target(self):
        if not self.o.target:
            raise RuntimeError('not set target. usage: make <operation> target=<your target>')

    def install(self):
        for name in ('work', 'git', 'Downloads'):
            (self.o.home / name).mkdir(parents=True, exist_ok=True)
        for name in ('.shared_cache', '.shared_ai_cache',
                     '.shared_ai_cache/.claude', '.shared_ai_cache/.codex'):
            (self.o.home / name).mkdir(mode=0o700, exist_ok=True)
        # Repeated launches must preserve the contents and mtime of the user's state.
        with contextlib.suppress(FileExistsError):
            (self.o.home / '.shared_ai_cache/.claude.json').touch(mode=0o600, exist_ok=False)

    def uninstall(self):
        # Remove only empty directories; never erase authentication or user data.
        for name in ('work', 'git', '.shared_cache', 'Downloads',
                     '.shared_ai_cache/.claude', '.shared_ai_cache/.codex',
                     '.shared_ai_cache/.claude-cstm', '.shared_ai_cache/.codex-cstm',
                     '.shared_ai_cache'):
            with contextlib.suppress(OSError):
                (self.o.home / name).rmdir()

    def mount(self, args, source, destination=None, readonly=False):
        source, destination = str(source), str(destination or source)
        if self.runtime.engine == 'apple':
            # --mount accepts directories only. --volume also forwards files and
            # Unix sockets. publish-socket forwards in the opposite direction.
            if ':' in source or ':' in destination:
                raise RuntimeError("Apple volume paths cannot contain ':': " + source)
            args.extend(['--volume', source + ':' + destination + (':ro' if readonly else '')])
        else:
            if ',' in source or ',' in destination:
                raise RuntimeError("Docker bind paths cannot contain ',': " + source)
            args.extend(['--mount', 'type=bind,src=' + source + ',dst=' + destination + (',readonly' if readonly else '')])
        self.mount_sources[Path(os.path.normpath(destination))] = Path(os.path.normpath(source))

    @staticmethod
    def env(args, key, value):
        args.extend(['--env', key + '=' + str(value)])

    def ssh_disabled(self):
        inherited_opt_out = os.environ.get('DOCKERFILES_SSH_AGENT_DISABLED') == '1'
        return self.o.ssh_agent == 'n' or (inherited_opt_out and not self.o.ssh_agent)

    def host_ssh_agent(self):
        configured = ''
        if shutil.which('ssh') and (self.o.home / '.ssh/config').is_file():
            result = subprocess.run(['ssh', '-F', str(self.o.home / '.ssh/config'), '-G', 'github.com'], text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            for line in result.stdout.splitlines():
                if line.lower().startswith('identityagent '):
                    value = line.split(' ', 1)[1]
                    if value not in ('none', 'SSH_AUTH_SOCK', '$SSH_AUTH_SOCK'):
                        configured = os.path.expandvars(os.path.expanduser(value))
                    break
        if self.o.ssh_agent:
            source = self.o.ssh_agent
        elif configured and ssh_agent_listens(configured):
            return (os.path.abspath(configured) if self.runtime.engine == 'apple' else configured), configured
        else:
            source = os.environ.get('SSH_AUTH_SOCK', '')
            # An enclosing guest may have established this alias for a daemon
            # endpoint which cannot be inspected from the current namespace.
            parent_daemon = os.environ.get('DOCKERFILES_DOCKER_SSH_SOCK')
            if (self.runtime.engine != 'docker' or not parent_daemon
                    or (self.o.docker_ssh_agent and self.o.docker_ssh_agent != parent_daemon)
                    or configured != os.environ.get('SSH_AGENT_ALIAS')):
                configured = ''
        if source and self.runtime.engine == 'apple':
            source = os.path.abspath(source)
            self.require_apple_agent(source)
        return source, configured

    @staticmethod
    def require_apple_agent(source):
        if not ssh_agent_listens(source):
            raise RuntimeError('SSH agent socket not found or not accepting connections; set ssh_agent to a live host agent socket')

    @staticmethod
    def use_apple_agent(source):
        if not source:
            raise RuntimeError('SSH agent socket not found; set ssh_agent to a live host agent socket')
        # Apple reads this variable from the caller on every run or start.
        os.environ['SSH_AUTH_SOCK'] = source

    @staticmethod
    def docker_agent_source(source, daemon_source):
        if daemon_source:
            return daemon_source
        if source and platform.system() == 'Darwin':
            return '/run/host-services/ssh-auth.sock'
        return source

    def ssh(self, args, *, retained=False):
        if self.o.ssh_files_disabled:
            self.env(args, 'DOCKERFILES_SSH_FILES_DISABLED', '1')
        if self.ssh_disabled():
            self.env(args, 'DOCKERFILES_SSH_AGENT_DISABLED', '1')
            return
        source, configured = self.host_ssh_agent()
        daemon_source = self.o.docker_ssh_agent or os.environ.get('DOCKERFILES_DOCKER_SSH_SOCK', '')
        if daemon_source and not os.path.isabs(daemon_source):
            raise RuntimeError('docker_ssh_agent must be an absolute path visible to the Docker daemon')
        if (self.runtime.engine == 'apple' and (self.o.target == 'workbench' or self.o.ai)
                and self.o.docker_socket != 'n' and (source or self.o.docker_ssh_agent)):
            # An explicit Docker agent can also be selected for children alone.
            # Without a parent agent, never introduce Desktop's default identity.
            self.env(args, 'DOCKERFILES_DOCKER_SSH_SOCK', daemon_source or '/run/host-services/ssh-auth.sock')
            if self.o.docker_ssh_agent:
                self.env(args, 'DOCKERFILES_DOCKER_SSH_EXPLICIT', '1')
        if self.runtime.engine == 'docker':
            source = self.docker_agent_source(source, daemon_source)
        if not source:
            return
        if self.runtime.engine == 'apple':
            self.use_apple_agent(source)
            args.append('--ssh')
            # A retained VM can select a new ambient agent on each boot. Its
            # immutable creation label cannot attest to a later selection.
            if not retained or self.o.ssh_agent or configured:
                fingerprint = hashlib.sha256(os.fsencode(source)).hexdigest()
                args.extend(['--label', SSH_SOURCE_LABEL + '=' + fingerprint])
        else:
            # The daemon source may belong to another VM and need not exist locally.
            if not daemon_source and platform.system() != 'Darwin' and not is_socket(source):
                raise RuntimeError('SSH agent socket not found: ' + source)
            # Docker Desktop exposes its agent bridge as root:root 0660.
            # Generic images run with --user and have no guest setup entrypoint.
            if (source == '/run/host-services/ssh-auth.sock' and self.o.target != 'workbench'
                    and not self.o.ai and not self.o.root and self.o.uid and os.getgid() != 0
                    and self.runtime.is_docker_desktop()):
                args.extend(['--group-add', '0'])
            # A host agent can live inside ~/.ssh. Keep the forwarded socket
            # outside the guest's SSH directory when sharing files is disabled.
            guest_socket = '/run/dockerfiles-ssh-agent.sock' if self.o.ssh_files_disabled else source
            self.mount(args, source, guest_socket)
            self.env(args, 'SSH_AUTH_SOCK', guest_socket)
            self.env(args, 'DOCKERFILES_DOCKER_SSH_SOCK', source)
            if (self.o.target == 'workbench' and self.o.docker_socket != 'n'
                    and (guest_socket != source or (configured and self.o.docker_ssh_agent))):
                # A raw nested Docker bind resolves on the daemon. Record which
                # parent-only paths alias the agent already mounted from it.
                self.env(args, 'DOCKERFILES_GUEST_SSH_SOCK', guest_socket)
                if self.o.docker_socket in ('', DOCKER_SOCKET_PATH, self.rootless_socket) or self.o.docker_ssh_agent:
                    self.env(args, 'DOCKERFILES_DOCKER_SSH_EXPLICIT', '1')
        if not self.o.ssh_files_disabled and configured and os.path.isabs(configured):
            destination = configured
            if self.o.ai and destination.startswith(str(self.o.home) + '/'):
                destination = '/home/' + self.o.user + destination[len(str(self.o.home)):]
            if self.o.target == 'workbench' and destination.startswith(str(self.o.home / '.ssh') + '/'):
                destination = str(self.o.home / '.host.ssh') + destination[len(str(self.o.home / '.ssh')):]
            # Docker already mounted source at this destination above. Native
            # runtimes reject duplicate mount targets, even for the same socket.
            if self.runtime.engine == 'apple' or destination != source:
                self.mount(args, source, destination)
            self.env(args, 'SSH_AGENT_ALIAS', destination)
            if self.o.target == 'workbench' and self.o.docker_socket != 'n' and self.o.docker_ssh_agent:
                self.env(args, 'DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE', daemon_source)

    def docker_socket(self, args):
        if self.o.docker_socket == 'n':
            self.env(args, 'DOCKER_SOCKET_DISABLED', '1')
            return
        source = self.o.docker_socket or DOCKER_SOCKET_PATH
        if self.runtime.engine == 'apple':
            # Nested Docker/Compose/devcontainers still require the Docker API.
            docker = shutil.which('docker')
            desktop = Path('/Applications/Docker.app')
            desktop_cli = desktop / 'Contents/Resources/bin/docker'
            if not docker and desktop_cli.is_file():
                docker = str(desktop_cli)
            if not docker and self.o.auto_install and shutil.which('brew'):
                subprocess.run(['brew', 'install', '--cask', 'docker-desktop'], check=True)
                docker = shutil.which('docker') or (str(desktop_cli) if desktop_cli.is_file() else None)
            if not docker:
                suffix = ' (auto_install=n)' if not self.o.auto_install else ''
                raise RuntimeError("Docker is required for workbench's Docker/Compose commands" + suffix + ". Install/start Docker or explicitly use docker_socket=n.")
            if not self.o.docker_socket:
                # DOCKER_CONTEXT overrides DOCKER_HOST in the Docker CLI. Use
                # the same endpoint, not an unrelated default daemon's socket.
                context = os.environ.get('DOCKER_CONTEXT', '')
                endpoint = '' if context else os.environ.get('DOCKER_HOST', '')
                if not endpoint:
                    command = [docker, 'context', 'inspect'] + ([context] if context else [])
                    data = json.loads(subprocess.check_output(command, text=True))
                    endpoint = data[0]['Endpoints']['docker']['Host']
                if not endpoint.startswith('unix://'):
                    raise RuntimeError('Apple workbench needs a local Docker socket; select a local Docker context or set docker_socket=<path>.')
                source = endpoint[len('unix://'):]
            source = str(Path(source).expanduser().resolve())
            # Probe the socket actually being forwarded. This also makes an
            # explicit docker_socket independent of the current Docker context.
            probe_env = os.environ.copy()
            for key in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'):
                probe_env.pop(key, None)
            def ready():
                try:
                    return subprocess.run([docker, '--host', 'unix://' + source, *DOCKER_SERVER_VERSION],
                                          env=probe_env, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, timeout=5).returncode == 0
                except subprocess.TimeoutExpired:
                    return False
            if not ready():
                desktop_sockets = [self.o.home / '.docker/run/docker.sock',
                                   self.o.home / 'Library/Containers/com.docker.docker/Data/docker.sock']
                uses_desktop = any(str(path.resolve()) == source for path in desktop_sockets)
                uses_desktop = uses_desktop or (not self.o.docker_socket and source in (
                    '/var/run/docker.sock', '/private/var/run/docker.sock'))
                # Starting Desktop is useful only for its own socket. Never
                # launch it to repair a Colima/remote/custom Docker endpoint.
                if desktop.exists() and uses_desktop:
                    subprocess.run(['open', '-a', 'Docker'], check=True)
                    deadline = time.monotonic() + 60
                    while time.monotonic() < deadline and not ready():
                        time.sleep(1)
                if not ready():
                    raise RuntimeError('Docker daemon is unavailable at ' + source + '. Start that daemon to preserve nested Docker/Compose, or explicitly use docker_socket=n.')
            if not is_socket(source):
                raise RuntimeError('Docker socket not found: ' + source)
            # Desktop can create the /var/run symlink during its first launch.
            source = str(Path(source).resolve())
        else:
            selected = hashlib.sha256(os.fsencode(source)).hexdigest()
            args.extend(['--label', DOCKER_SOCKET_LABEL + '=' + selected])
            if self.rootless_socket and self.o.target == 'workbench':
                from rootless_docker import PARENT_SOCKET
                self.env(args, PARENT_SOCKET, self.rootless_socket)
        self.mount(args, source, DOCKER_SOCKET_PATH)

    def user_environment(self, args):
        docker_gid = ''
        if self.runtime.engine == 'docker' and platform.system() != 'Darwin':
            with contextlib.suppress(KeyError):
                docker_gid = grp.getgrnam('docker').gr_gid
        for key, value in (('LOCAL_UID', self.o.uid), ('LOCAL_GID', self.o.gid),
                           ('DOCKERFILES_ENGINE', self.runtime.engine),
                           ('LOCAL_WHOAMI', self.o.user), ('LOCAL_GROUP', self.o.group),
                           ('LOCAL_HOME', self.o.home), ('LOCAL_HOSTNAME', platform.node()),
                           ('LOCAL_DOCKER_GID', docker_gid), ('PATH_DOCKERFILES', self.o.repo)):
            self.env(args, key, value)

    def ssh_files(self, args, destination, writable_known_hosts=False, masked=()):
        if self.o.ssh_files_disabled:
            return
        source = self.o.home / '.ssh'
        if not source.is_dir() or any(parent in masked for parent in (destination, *destination.parents)):
            return

        def writable(entry, info):
            # A writable link would grant write access to another host path.
            return (writable_known_hosts and entry.name == 'known_hosts'
                    and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)

        if self.runtime.engine != 'apple':
            self.mount(args, source, destination, readonly=True)
            if writable_known_hosts:
                known_hosts = source / 'known_hosts'
                with contextlib.suppress(FileNotFoundError):
                    if writable(known_hosts, known_hosts.lstat()):
                        self.mount(args, known_hosts, destination / known_hosts.name)
            return

        # Apple uses a file's parent as a virtiofs holding share. Binding the
        # whole ~/.ssh as well would silently hide the read-only directory.
        # The first file also sets the host share's write permission. Its
        # siblings still get individual read-only bind mounts in the container.
        entries = sorted(source.iterdir(), key=lambda path: (path.name != 'known_hosts', path.name))
        links = {}
        for entry in entries:
            if destination / entry.name in masked:
                continue
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode):
                links[entry.name] = os.readlink(entry)
            elif stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                self.mount(args, entry, destination / entry.name, readonly=not writable(entry, info))
        self.env(args, 'DOCKERFILES_APPLE_SSH_LINKS', json.dumps(links))

    def workbench_options(self, args):
        self.install()
        self.user_environment(args)
        guest_home = Path('/home') / self.o.user
        if self.runtime.engine == 'docker' and self.o.home != guest_home:
            self.env(args, 'DOCKERFILES_WORKBENCH_HOME_ALIAS', guest_home)
        if self.o.root:
            self.env(args, 'WORKBENCH_ROOT', '1')
        for name in ('work', 'git', '.shared_cache', '.shared_ai_cache'):
            self.mount(args, self.o.home / name)
        self.mount(args, self.o.home / 'Downloads', readonly=True)
        if (self.o.home / '.ai-ignore').exists():
            self.mount(args, self.o.home / '.ai-ignore')
        if self.runtime.engine != 'apple':
            for name in ('.codex', '.codex-cstm', '.claude', '.claude.json'):
                source = self.o.home / '.shared_ai_cache' / name
                if source.exists():
                    self.mount(args, source, self.o.home / name)
        self.ssh_files(args, self.o.home / '.host.ssh', writable_known_hosts=True)
        if not self.o.gpg_files_disabled:
            for name in ('.gnupg/openpgp-revocs.d', '.gnupg/private-keys-v1.d', '.gnupg/pubring.kbx',
                         '.gnupg/pubring.kbx~', '.gnupg/trustdb.gpg', '.docker.credential.gpg'):
                source = self.o.home / name
                if source.exists():
                    self.mount(args, source, readonly=True)
        elif self.o.mount:
            # The opt-out applies to automatic shares. A retained VM can still
            # have a project path which the caller deliberately shared with mount=.
            digest = hashlib.sha256(os.fsencode(self.o.mount)).hexdigest()
            args.extend(['--label', GPG_MOUNT_LABEL + '=' + digest])
        for source, dest in (('.gitconfig', '.gitconfig.add'), ('.screen_layout', '.screen_layout')):
            path = self.o.home / source
            if not path.exists():
                continue
            # The workbench creates this fallback inside its VM. A nested
            # Docker daemon can bind only the original host's custom layout.
            if (source == '.screen_layout' and self.runtime.engine == 'docker'
                    and platform.system() == 'Linux' and os.environ.get('PATH_DOCKERFILES')
                    and path.is_symlink() and os.readlink(path) == '/etc/dotfiles/screen_layout'):
                continue
            self.mount(args, path, self.o.home / dest, readonly=True)
        self.docker_socket(args)

    def ai_options(self, args):
        self.user_environment(args)
        self.mount(args, self.o.work_dir)
        home = Path('/home') / self.o.user
        for name in ('.codex', '.claude', '.claude.json', '.codex-cstm', '.claude-cstm'):
            source = self.o.home / '.shared_ai_cache' / name
            if source.exists():
                self.mount(args, source, home / name, readonly=name.endswith('-cstm'))
        gitconfig = self.o.home / '.gitconfig'
        if gitconfig.exists():
            self.mount(args, gitconfig, home / '.gitconfig', readonly=True)
        self.env(args, 'WORK_DIR', self.o.work_dir)
        for key in ('AI_TOOLS', 'SKILLS_BOOTSTRAP', 'SKILLS_REFRESH', 'ECC_BOOTSTRAP'):
            self.env(args, key, os.environ.get(key, ''))
        self.docker_socket(args)

    def unshared_ssh_path(self, path):
        if not self.o.ssh_files_disabled or not path.is_relative_to(self.o.home / '.ssh'):
            return False
        # An absolute ignore pattern must not recreate the names of unshared
        # SSH files. Explicit workspaces and extra mounts still need their masks.
        shares = [Path(self.o.work_dir)]
        if self.o.mount:
            shares.append(Path(os.path.abspath(self.o.mount)))
        return not any(path.is_relative_to(share) or share.is_relative_to(path) for share in shares)

    def ai_mask_targets(self, ssh_home):
        ignore = self.o.home / '.ai-ignore'
        if not ignore.is_file():
            return {}
        matches = set()
        for line in ignore.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            # pathlib includes dotfiles even on macOS's Python 3.9.
            pattern = Path(line)
            base = Path(pattern.anchor) if pattern.is_absolute() else Path(self.o.work_dir)
            relative = str(pattern.relative_to(pattern.anchor)) if pattern.is_absolute() else line
            paths = (base,) if Path(relative) == Path('.') else base.glob(relative)
            for path in paths:
                normalized = Path(os.path.normpath(path))
                if not self.unshared_ssh_path(normalized) and path.exists():
                    matches.add(normalized)
        if not matches:
            return {}
        # A nested bind could expose part of a masked directory. Reject the
        # conflict before handing an order-dependent mount list to an engine.
        # Plan SSH aliases before emitting the individual Apple file mounts so
        # an ignored SSH file is never mounted at its unmasked guest path.
        aliases = {} if self.o.ssh_files_disabled else {self.o.home / '.ssh': [ssh_home]}
        for destination, source in self.mount_sources.items():
            if matches.intersection((source, *source.parents)):
                raise RuntimeError('Mount conflicts with .ai-ignore at ' + str(destination))
            if source != destination:
                aliases.setdefault(source, []).append(destination)
        targets = {path: path for path in matches}
        for path in matches:
            for source in aliases.keys() & {path, *path.parents}:
                for destination in aliases[source]:
                    targets[destination / path.relative_to(source)] = path
        for destination in self.mount_sources:
            if any(path in targets for path in (destination, *destination.parents)):
                raise RuntimeError('Mount conflicts with .ai-ignore at ' + str(destination))
        return targets

    def ai_masks(self, args, temporary, targets):
        if not targets:
            return
        directory_mask = Path(temporary) / 'directory'
        file_mask = Path(temporary) / 'file'
        directory_mask.mkdir()
        file_mask.touch()
        for target, source in sorted(targets.items()):
            if not any(parent in targets for parent in target.parents):
                self.mount(args, directory_mask if source.is_dir() else file_mask, target, readonly=True)

    def command(self, attach=False):
        if self.o.target == 'workbench':
            # Preserve workbench's existing shell-command semantics, including
            # pipes/redirects, while retaining quotes rather than joining argv.
            command = ['/bin/bash', '-c', self.o.cmd] if self.o.cmd else []
            if self.o.explicit_work_dir:
                # Published user entrypoints change to HOME after the engine applies
                # --workdir. Enter an explicitly selected directory as the guest user.
                command = ['/bin/bash', '-c', 'cd -- "$1" && shift && exec "$@"',
                           'workbench', self.o.work_dir, *(command or ['/bin/bash'])]
            return (['/usr/local/bin/exec_user.sh'] if attach else []) + command
        command = shlex.split(self.o.cmd) if self.o.cmd else []
        command = command or ['/bin/bash']
        if attach and self.o.ai and not self.o.root:
            # Engine exec bypasses the image entrypoint. The host supplies just
            # its session handoff so published images need no new guest helper.
            helper = Path(__file__).resolve().parents[1] / 'dockerfiles/claude-codex/ai-session.sh'
            script = (helper.read_text() + '\nset -eu\nuser_home="/home/${LOCAL_WHOAMI:?}"\n'
                      'prepare_ai_session\nexec_usershell "$@"')
            return ['/bin/bash', '-c', script, 'ai-attach', *command]
        return command

    @staticmethod
    def terminal_options(interactive=True):
        return (['--interactive'] if interactive else []) + (['--tty'] if interactive and sys.stdin.isatty() else [])

    def pull(self, *, for_run=False):
        if not self.o.localimg:
            try:
                self.runtime.pull(self.o.image, for_run=for_run)
                return True
            except subprocess.CalledProcessError:
                self.runtime.inspect_image_entrypoint(self.o.image)
                print('[warn] Pull failed; using cached image ' + self.o.image, file=sys.stderr)
        return False

    def build_stamp_prefix(self, repository):
        if self.runtime.engine == 'apple':
            return 'apple-registry.' + hashlib.sha256(repository.encode()).hexdigest()
        return self.runtime.engine + '.' + self.o.image_target + '.' + self.o.creater.replace('/', '_')

    def build(self):
        import datetime
        from image_build import build_args as image_build_args, build_layout

        context, dockerfile, target = build_layout(self.o.repo, self.o.image_target)
        lines = dockerfile.read_text().splitlines()
        build_args = image_build_args(self.o.repo, self.o.image_target)
        for key in ('http_proxy', 'https_proxy'):
            if os.environ.get(key):
                build_args.append(key + '=' + os.environ[key])
        if platform.system() != 'Darwin' and any(re.match(r'^ARG local_docker_gid(?:=|$)', line) for line in lines):
            with contextlib.suppress(KeyError):
                build_args.append('local_docker_gid=' + str(grp.getgrnam('docker').gr_gid))
        version = 'latest' if self.o.autorebuild else datetime.date.today().strftime('%Y%U')
        requested = self.o.creater + '/' + self.o.image_target
        repository = self.runtime.resolved_repository(requested) if self.runtime.engine == 'apple' else requested
        # A native build still works with an unknown registry; no stamp can attest which repository received it.
        marker = self.o.repo / '.mtx' / (self.build_stamp_prefix(repository) + '.' + version) if repository else None
        build_name = repository or requested
        image = build_name + ':' + version
        source_dirs = [dockerfile.parent]
        if target:
            source_dirs.append(context / target)
        sources = [path for directory in source_dirs for path in directory.rglob('*') if not path.name.endswith('.swp')]
        sources.extend(directory for directory in source_dirs if directory.exists())
        if (context / '.dockerignore').is_file():
            sources.append(context / '.dockerignore')
        sources += list((self.o.repo / 'version').glob('*/*'))
        built_at = marker.stat().st_mtime if marker and marker.exists() else None
        fresh = built_at is not None and all(p.stat().st_mtime <= built_at for p in sources)
        latest = build_name + ':latest'
        aliases = [latest]
        if self.o.tag:
            aliases.append(build_name + ':' + self.o.tag)
        aliases = list(dict.fromkeys(alias for alias in aliases if alias != image))
        if fresh and self.runtime.image_exists(image):
            # Build stamps belong to the source/version, not every possible
            # requested tag. Recreate missing aliases without a needless build.
            for alias in aliases:
                if not self.runtime.image_exists(alias):
                    self.runtime.tag(image, alias)
            return
        self.runtime.build(str(context), image, build_args, not bool(self.o.nocache), dockerfile=dockerfile, target=target)
        for alias in aliases:
            self.runtime.tag(image, alias)
        if marker:
            marker.parent.mkdir(exist_ok=True)
            marker.touch()

    @staticmethod
    def covering_mount(entries, destination_key, path):
        # A nearer mount hides its parent. Duplicate destinations cannot identify one effective source.
        mounts = {}
        for entry in entries or []:
            if entry.get(destination_key):
                mount_path = Path(entry[destination_key])
                mounts[mount_path] = None if mount_path in mounts else entry
        for parent in (path, *path.parents):
            if parent in mounts:
                return mounts[parent]
        return None

    @staticmethod
    def apple_shares_path(config, path):
        mount = Launcher.covering_mount(config.get('mounts'), 'destination', path)
        if not mount or 'virtiofs' not in (mount.get('type') or ()) or not mount.get('source'):
            return False
        host_path = Path(mount['source']) / path.relative_to(mount['destination'])
        return host_path.resolve() == path.resolve()

    def matches_docker_socket(self, record):
        requested = self.o.docker_socket
        mounts = [entry for entry in record.get('Mounts') or [] if entry.get('Destination') == DOCKER_SOCKET_PATH]
        if len(mounts) != 1 or mounts[0].get('Type') != 'bind' or not mounts[0].get('Source'):
            return False
        effective = Path(mounts[0]['Source'])
        selected = ((record.get('Config') or {}).get('Labels') or {}).get(DOCKER_SOCKET_LABEL)
        if selected is not None and selected != hashlib.sha256(os.fsencode(requested)).hexdigest():
            return False
        if effective != Path(DESKTOP_PROXY_PATH):
            return effective == Path(requested)
        if requested == DESKTOP_PROXY_PATH:
            # An old Desktop record can look identical for a request to the default socket.
            return selected is not None
        if requested != DOCKER_SOCKET_PATH or selected is None:
            return False
        # Desktop can rewrite both its creation request and effective bind to this one proxy.
        specs = [entry for entry in (record.get('HostConfig') or {}).get('Mounts') or []
                 if entry.get('Target') == DOCKER_SOCKET_PATH]
        return (len(specs) == 1 and specs[0].get('Type') == 'bind'
                and specs[0].get('Source') in (DOCKER_SOCKET_PATH, DESKTOP_PROXY_PATH)
                and self.runtime.is_docker_desktop())

    def check_docker_binds(self, record, agent, *, check_socket, work_dir=None):
        # Docker resolves bind sources on its daemon, which may live on another host.
        # A local realpath could identify an entirely different socket or directory.
        def bind_source(destination):
            entries = [entry for entry in record.get('Mounts') or [] if entry.get('Destination') == str(destination)]
            if len(entries) == 1 and entries[0].get('Type') == 'bind' and entries[0].get('Source'):
                return Path(entries[0]['Source'])
            return None

        def shares_project(project):
            entry = self.covering_mount(record.get('Mounts'), 'Destination', project)
            if not entry or entry.get('Type') != 'bind' or not entry.get('Source'):
                return False
            source, parent = Path(entry['Source']), Path(entry['Destination'])
            if source == parent:
                return True
            # Only Docker Desktop maps a host project through this VM prefix.
            desktop_path = Path('/host_mnt') / parent.relative_to('/')
            return source == desktop_path and self.runtime.is_docker_desktop()

        if work_dir and not shares_project(work_dir):
            raise RuntimeError('Existing container does not share the requested work_dir; use a new cname')
        if self.o.mount and not shares_project(Path(self.o.mount)):
            raise RuntimeError('Existing container does not include the requested mount; use a new cname')
        if check_socket and not self.matches_docker_socket(record):
            raise RuntimeError('Existing container does not match docker_socket; use a new cname')
        if agent:
            env = dict(item.split('=', 1) for item in record['Config']['Env'] or [] if '=' in item)
            destination = env.get('SSH_AUTH_SOCK', '')
            if (not destination or bind_source(Path(destination)) != Path(agent)
                    or env.get('DOCKERFILES_DOCKER_SSH_SOCK') != agent):
                raise RuntimeError('Existing container does not match the requested Docker SSH agent; '
                                   'use the same docker_ssh_agent or a new cname')

    def check_ai_work_dir(self, record, work_dir):
        if self.runtime.engine == 'apple':
            config = record.get('configuration') or {}
            process = config.get('initProcess') or {}
            cwd, env = process.get('workingDirectory'), process.get('environment')
            if not self.apple_shares_path(config, work_dir):
                raise RuntimeError('Existing container does not share the requested work_dir; use a new cname')
        else:
            config = record.get('Config') or {}
            cwd, env = config.get('WorkingDir'), config.get('Env')
        # Root exec inherits the engine cwd; the ordinary AI shell also changes to WORK_DIR.
        projects = [entry[len('WORK_DIR='):] for entry in env or [] if entry.startswith('WORK_DIR=')]
        if not cwd or Path(cwd) != work_dir or len(projects) != 1 or Path(projects[0]) != work_dir:
            raise RuntimeError('Existing container does not match work_dir; use a new cname')

    def check_reuse(self, record=None, *, running=True):
        ssh_disabled = self.ssh_disabled()
        uses_docker = self.o.ai or self.o.target == 'workbench'
        docker_disabled = self.o.docker_socket == 'n' and uses_docker
        gpg_files_disabled = self.o.gpg_files_disabled and self.o.target == 'workbench'
        disabled = ssh_disabled or docker_disabled or self.o.ssh_files_disabled or gpg_files_disabled
        check_gpg_children = self.o.gpg_files_disabled and uses_docker
        work_dir = Path(self.o.work_dir) if self.o.ai and self.o.explicit_work_dir else None
        if work_dir:
            if record is None:
                record = self.runtime.inspect_container(self.o.name)
            self.check_ai_work_dir(record, work_dir)
        if self.runtime.engine == 'docker':
            agent = ''
            if not ssh_disabled and (self.o.docker_ssh_agent or self.o.ssh_agent):
                daemon_source = self.o.docker_ssh_agent or os.environ.get('DOCKERFILES_DOCKER_SSH_SOCK')
                agent = self.docker_agent_source(self.o.ssh_agent, daemon_source)
            check_socket = uses_docker and bool(self.o.docker_socket) and not docker_disabled
            check_binds = self.o.mount or agent or check_socket or work_dir
            if not (disabled or check_binds or check_gpg_children):
                return record['Id'] if record and self.o.target == 'workbench' else self.o.name
            if record is None:
                record = self.runtime.inspect_container(self.o.name)
            if check_binds:
                self.check_docker_binds(record, agent, check_socket=check_socket, work_dir=work_dir)
        if disabled:
            self.runtime.require_disabled_integrations(self.o.name, ssh_agent=ssh_disabled, docker_socket=docker_disabled,
                                                       ssh_files=self.o.ssh_files_disabled, gpg_files=gpg_files_disabled,
                                                       record=record)
        if check_gpg_children:
            self.runtime.require_gpg_inheritance(record, running=running)
        if self.runtime.engine == 'docker':
            return record['Id']
        if not record:
            return self.o.name
        config = record['configuration']
        if self.o.mount and not self.apple_shares_path(config, Path(self.o.mount)):
            raise RuntimeError('Existing container does not include the requested mount; use a new cname')
        if uses_docker and self.o.docker_socket and not docker_disabled:
            requested = Path(self.o.docker_socket).expanduser().resolve()
            if not any(m['destination'] == '/var/run/docker.sock' and Path(m['source']).resolve() == requested
                       for m in config['mounts']):
                raise RuntimeError('Existing container does not match docker_socket; use a new cname')
        if uses_docker and self.o.docker_ssh_agent and not ssh_disabled and not docker_disabled:
            env = dict(item.split('=', 1) for item in config['initProcess']['environment'] if '=' in item)
            if (env.get('DOCKERFILES_DOCKER_SSH_SOCK') != self.o.docker_ssh_agent
                    or env.get('DOCKERFILES_DOCKER_SSH_EXPLICIT') != '1'):
                raise RuntimeError('Existing container does not match docker_ssh_agent; use a new cname')
        if self.o.ssh_agent and not ssh_disabled:
            if not config['ssh']:
                raise RuntimeError('Existing container was created without an SSH agent; use a new cname')
            self.check_saved_agent(config, os.path.abspath(self.o.ssh_agent), explicit=True)
            if running:
                self.require_apple_agent(os.path.abspath(self.o.ssh_agent))
        return self.o.name

    @staticmethod
    def check_saved_agent(config, source, *, explicit=False):
        expected = (config.get('labels') or {}).get(SSH_SOURCE_LABEL)
        if expected:
            matches = source and hashlib.sha256(os.fsencode(source)).hexdigest() == expected
        else:
            # Older images recorded the source of the forwarded IdentityAgent alias.
            env = dict(item.split('=', 1) for item in config['initProcess']['environment'] if '=' in item)
            alias = env.get('SSH_AGENT_ALIAS')
            if not alias:
                if explicit:
                    raise RuntimeError('Existing container has no recorded SSH agent source; use a new cname to select ssh_agent')
                # No source was pinned. Apple selects the host agent anew on restart.
                return
            sources = [m['source'] for m in config['mounts'] if m['destination'] == alias]
            matches = len(sources) == 1 and source and os.path.realpath(sources[0]) == os.path.realpath(source)
        if not matches:
            raise RuntimeError('Set ssh_agent to the socket selected for this retained container, or use a new cname')

    @contextlib.contextmanager
    def automatic_socket(self, detached):
        import socket

        binary = shutil.which(self.runtime.binary)
        if not binary:
            yield None
            return
        images = ['alpine:3.22']
        for name in ('golang', 'node', 'python', 'rust'):
            version = (self.o.repo / 'version' / name / 'strict').read_text().strip()
            if re.fullmatch(r'[0-9]+(?:\.[0-9]+)*', version):
                images.append(f'{name}:{version}')
        helper = Path(__file__).with_name('native_workbench.py')
        parent, child = socket.socketpair()
        with parent, child:
            try:
                process = subprocess.Popen([sys.executable, '-I', str(helper), str(child.fileno()), binary,
                                            self.o.name, *images], pass_fds=(child.fileno(),), start_new_session=True,
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                yield None
                return
            child.close()
            handed_off = False
            try:
                parent.settimeout(5)
                try:
                    with parent.makefile('rb') as stream:
                        line = stream.readline(128)
                except OSError:
                    line = b''
                if not line.endswith(b'\n'):
                    yield None
                    return
                path = Path(os.fsdecode(line.rstrip(b'\n')))
                yield path
                if detached:
                    try:
                        parent.sendall(b'detached\n')
                        handed_off = True
                    except BrokenPipeError:
                        pass
            finally:
                parent.close()
                if not handed_off:
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()

    def lookup_session(self, *, attaching):
        if not attaching or self.o.target != 'workbench' or self.o.explicit_work_dir:
            return self.runtime.lookup_container(self.o.name)
        if self.runtime.engine == 'docker':
            state, record = self.runtime.lookup_docker_workbench(self.o.name)
            env = ((record or {}).get('Config') or {}).get('Env')
        else:
            state, record = self.runtime.lookup_container(self.o.name)
            config = (record or {}).get('configuration') or {}
            env = (config.get('initProcess') or {}).get('environment')
        self.workbench_starts_as_root = 'WORKBENCH_ROOT=1' in (env or [])
        return state, record

    def start(self, testing=False, native_socket=None, *, command_on_attach=False):
        if not testing and not self.o.ai:
            state, record = self.lookup_session(attaching=command_on_attach)
            if state:
                if native_socket:
                    raise RuntimeError('This name already exists; attach to it or choose a fresh cname for the native session')
                container = self.check_reuse(record, running=state == 'running')
                if state == 'running':
                    return container
                if self.runtime.engine == 'apple' and record['configuration']['ssh']:
                    source, _ = self.host_ssh_agent()
                    self.check_saved_agent(record['configuration'], source)
                    self.use_apple_agent(source)
                self.runtime.start(container)
                return None
        with contextlib.ExitStack() as resources:
            prepared = self.prepared_root(resources)
            self.launch_guest(testing, native_socket, prepared, command_on_attach, resources=resources)

    def prepared_root(self, resources):
        self.native_ai = None
        mode = getattr(self.o, 'apple_rootfs', 'n')
        if mode not in ('y', 'n', 'auto'):
            raise ValueError('apple_rootfs must be y, n or auto')
        if (mode == 'n' or self.runtime.engine != 'apple' or self.o.localimg
                or self.o.image_target not in ('workbench', 'claude-codex')):
            return None
        from apple_rootfs import Delivery, NativeAI, PreparedGuest, cache_lock, cache_path, guest_volume, reclaim
        from http.client import HTTPException
        attempt = contextlib.ExitStack()
        try:
            if apple_run_platform() != 'linux/arm64':
                raise ValueError('A prepared release requires the native linux/arm64 platform')
            cache = cache_path(self.o.home)
            early = False
            first_boot = getattr(self.runtime, 'new_apple_init', None)
            if self.initial_image_lookup is not None and first_boot:
                from apple_kernel import active_root
                if active_root(self.runtime) != first_boot[0]:
                    raise ValueError('The active Apple service uses a different application root')
                # A successful empty inventory proves that no native application
                # image is preferred. A failed inspect cannot establish this.
                images = self.runtime.call(['image', 'list', '--quiet'], capture=True, check=False)
                if images.returncode and mode == 'auto':
                    return None
                early = images.returncode == 0 and not images.stdout.strip()
            if mode == 'auto' and not early and self.runtime.image_exists(self.o.image):
                return None
            if not self.runtime.apple_registry_matches_reference(self.o.image):
                if mode == 'auto':
                    return None
                raise ValueError('Specify a fully qualified image name for apple_rootfs=y '
                                 'when the native default registry is custom or unavailable')
            with cache_lock(cache):
                delivery = Delivery.for_image(self.o.image, cache, initial_lookup=self.initial_image_lookup)
                if isinstance(delivery, NativeAI):
                    if mode == 'auto' and early and not os.path.lexists(self.o.home / '.shared_ai_cache'):
                        self.native_ai = delivery
                    delivery = None
                if delivery is None:
                    if mode == 'auto':
                        return None
                    raise ValueError('This release has no verified Apple root filesystem')
                if self.o.mount:
                    mount = Path(os.path.normpath(self.o.mount))
                    if any(path == mount or mount in path.parents for path in
                           (Path('/etc/hosts'), Path('/etc/resolv.conf'), Path('/usr/local/bin/python3'))):
                        raise ValueError('An explicit mount overlaps prepared root initialization')
                domain = shim = None
                staging = None

                def start_ai_downloads(*, warm=False):
                    nonlocal staging
                    packages, plugins = self.ai_prefetch_options(delivery)
                    direct = packages and delivery.supports_direct_ai_seeds
                    keep_packages = direct and os.environ.get('DF_APPLE_AI_CACHE') != 'n'
                    if warm and not keep_packages:
                        return
                    if not (packages or plugins):
                        return
                    from apple_ai_packages import prefetch
                    staging = attempt.enter_context(prefetch(
                        packages=packages, plugins=plugins and not warm, direct=direct,
                        cache=cache, rootfs_bytes=0 if warm else delivery.allocated_size,
                        disk_digest=delivery.layer['digest'] if keep_packages else None, warm=warm))

                def configure_guest(*, downloading=False):
                    nonlocal domain, shim
                    domain = delivery.network_domain(self.runtime)
                    if downloading:
                        start_ai_downloads()
                    shim = delivery.shim(self.runtime, cache)

                if early:
                    guest = guest_volume(self.runtime, cache, delivery, on_download=lambda: configure_guest(downloading=True),
                                         on_cached=configure_guest)
                else:
                    configure_guest()
                    guest = guest_volume(self.runtime, cache, delivery, on_download=start_ai_downloads)
                volume = attempt.enter_context(guest)
                if staging is None:
                    start_ai_downloads(warm=True)
                delivery.remember(self.o.image, cache)
            # A different download can collect orphans when its own clone is ready.
            reclaim(cache, wait=False)
            packages, plugins = staging.ready() if staging else (None, None)
            resources.enter_context(attempt.pop_all())
            return PreparedGuest(shim, volume, delivery, domain, packages, plugins)
        except (OSError, ValueError, HTTPException, subprocess.CalledProcessError) as error:
            if mode != 'auto':
                raise
            print(f'[runtime] Using the canonical OCI image after Apple root filesystem preparation failed ({error})',
                  file=sys.stderr)
            return None
        finally:
            attempt.close()

    def ai_prefetch_options(self, delivery):
        if (not self.o.ai or self.o.daemon or os.environ.get('AI_TOOLS') not in (None, '', 'latest')
                or image_repository(self.o.image) != 'docker.io/hinoshiba/claude-codex'):
            return False, False
        labels = delivery.config.get('config', {}).get('Labels') or {}
        packages = labels.get('io.hinoshiba.apple-ai-package-prefetch') == '1'
        plugins = labels.get('io.hinoshiba.apple-ai-plugin-prefetch') == '1'
        # Explicit mounts and the project must keep their original contents.
        for path in filter(None, (self.o.mount, self.o.work_dir)):
            target = Path(os.path.normpath(path))
            if target.is_relative_to(AI_PACKAGE_MOUNT) or AI_PACKAGE_MOUNT.is_relative_to(target):
                packages = False
            if target.is_relative_to(AI_PLUGIN_MOUNT) or AI_PLUGIN_MOUNT.is_relative_to(target):
                plugins = False
        if plugins:
            enabled = os.environ.get('SKILLS_BOOTSTRAP', '').lower() not in ('0', 'no', 'false', 'off')
            refresh = os.environ.get('SKILLS_REFRESH', '').lower() in ('1', 'yes', 'true', 'on')
            config = self.o.home / '.shared_ai_cache' / '.claude'
            ecc = os.environ.get('ECC_BOOTSTRAP', '').lower() not in ('0', 'no', 'false', 'off')
            project = Path(self.o.work_dir) / '.claude'
            state = config.with_name('.claude.json')
            try:
                plugins = (enabled and ecc and not refresh and not config.is_symlink()
                           and not any(os.path.lexists(project / name) for name in ('settings.json', 'settings.local.json'))
                           and (not os.path.lexists(state) or (state.is_file() and state.stat().st_size == 0))
                           and (not config.exists() or (config.is_dir() and not any(config.iterdir()))))
            except OSError:
                plugins = False
        return packages, plugins

    def native_ai_pull(self, resources):
        from http.client import HTTPException
        from apple_ai_packages import prefetch

        image = self.o.image
        candidate = self.native_ai
        with contextlib.ExitStack() as attempt:
            staging = None
            try:
                packages, plugins = self.ai_prefetch_options(candidate)
                if packages or plugins:
                    labels = candidate.config['config'].get('Labels') or {}
                    direct = packages and labels.get('io.hinoshiba.apple-ai-direct-seeds') == '1'
                    # Reserve space for the native layer store and expanded root
                    # when the staging and Apple service share a filesystem.
                    staging = attempt.enter_context(prefetch(
                        packages, plugins, direct=direct, cache=self.runtime.new_apple_init[0], rootfs_bytes=8 * 1024**3))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, HTTPException):
                pass

            if not self.pull(for_run=True) or staging is None or staging.process is None:
                return image, None
            try:
                packages_path, plugins_path = staging.ready(wait=False)
                if not (packages_path or plugins_path):
                    return image, None
                pinned = image
                if '@' not in image:
                    pinned = 'localhost/df-native-ai-' + os.urandom(16).hex() + '@' + candidate.index
                    # Register cleanup before tagging in case Apple completes
                    # the request while the caller is interrupted.
                    attempt.callback(self.runtime.call, ['image', 'delete', pinned], check=False, capture=True)
                    self.runtime.call(['image', 'tag', image, pinned], capture=True)
                command = self.runtime.call(['image', 'inspect', pinned], capture=True)
                [record] = json.loads(command.stdout)
                if not candidate.matches(record):
                    return image, None
            except (OSError, KeyError, TypeError, ValueError, AttributeError, subprocess.SubprocessError):
                return image, None
            resources.enter_context(attempt.pop_all())
            return pinned, (packages_path, plugins_path, direct)

    def launch_guest(self, testing, native_socket, prepared, command_on_attach, *, resources):
        import tempfile

        image = prepared.image if prepared else self.o.image
        seeds = None
        args = ['--volume', prepared.volume + ':/'] if prepared else []
        if not testing and not prepared:
            if self.native_ai is not None:
                image, seeds = self.native_ai_pull(resources)
            elif self.o.localimg:
                self.build()
            elif not native_socket or not self.runtime.image_exists(self.o.image):
                platform = None
                if self.o.target == 'workbench' and self.runtime.engine == 'docker':
                    platform = self.runtime.cached_docker_workbench_platform(image)
                if platform:
                    # Docker's create/pull-if-missing resolves the exact pin and
                    # requested platform if the cache changes after inspection.
                    args.extend(['--pull=missing', '--platform', platform])
                else:
                    self.pull(for_run=True)
        if prepared and self.o.ai:
            seeds = (prepared.ai_packages, prepared.ai_plugins, prepared.ai_packages and prepared.delivery.supports_direct_ai_seeds)
        self.mount_sources.clear()
        if self.o.gpg_files_disabled:
            self.env(args, 'DOCKERFILES_GPG_FILES_DISABLED', '1')
            if self.o.ai or self.o.target == 'workbench':
                args.extend(['--mount', 'type=tmpfs,dst=' + GPG_POLICY_PREFIX + os.urandom(16).hex() + ',readonly'])
        if not testing and (not self.o.ai or self.o.cname):
            args += ['--name', self.o.name]
        args += self.terminal_options(not testing)
        retained = bool(self.o.autorm) and not (native_socket or testing or self.o.ai)
        if not retained:
            args.append('--rm')
        if not native_socket and not testing and not self.o.daemon and not self.o.ai:
            args.append('--detach')
            # A detached shell needs its own terminal even when Make is run
            # from a pipe/CI. Without it Apple's stdin closes and PID 1 exits,
            # terminating an immediately following attach during startup.
            if '--tty' not in args:
                args.append('--tty')
        temporary_parent = None
        if self.o.ai:
            self.install()
            # Docker bind sources are resolved by its daemon. When Make runs
            # inside Apple workbench, only this shared absolute path (not the
            # guest's /tmp) exists on the host too.
            temporary_parent = str(self.o.home / '.shared_cache')
        with contextlib.ExitStack() as resources:
            temporary = resources.enter_context(tempfile.TemporaryDirectory(prefix='dockerfiles-ai-', dir=temporary_parent))
            if self.o.target == 'workbench':
                self.workbench_options(args)
                if (not native_socket and self.runtime.engine == 'apple' and self.o.docker_backend == 'auto'
                        and self.o.docker_socket != 'n' and not self.o.autorm
                        and not os.environ.get('DOCKER_HOST') and not os.environ.get('DOCKER_CONTEXT')):
                    native_socket = resources.enter_context(self.automatic_socket('--detach' in args))
                    if native_socket:
                        self.env(args, 'DOCKERFILES_DOCKER_ROUTING', 'auto')
                        self.env(args, 'DOCKERFILES_NATIVE_SESSION', native_socket.parent.name)
                if self.o.docker_backend == 'docker':
                    self.env(args, 'WORKBENCH_DOCKER_BACKEND', 'docker')
                if native_socket:
                    self.mount(args, native_socket, '/run/dockerfiles-native.sock')
                    args.extend(['--label', 'io.github.hinoshiba.native-session=' + native_socket.parent.name])
            elif self.o.ai:
                self.ai_options(args)
                if seeds:
                    packages, plugins, direct = seeds
                    if packages:
                        self.mount(args, packages, AI_PACKAGE_MOUNT, readonly=True)
                        self.env(args, 'DOCKERFILES_AI_PACKAGE_SEEDS', '1')
                        if direct:
                            self.env(args, 'DOCKERFILES_AI_DIRECT_SEEDS', '1')
                    if plugins:
                        self.mount(args, plugins, AI_PLUGIN_MOUNT, readonly=True)
                        self.env(args, 'DOCKERFILES_AI_PLUGIN_SEEDS', '1')
            elif not self.o.root:
                args.extend(['--user', str(self.o.uid) + ':' + str(os.getgid())])
                self.env(args, 'HOME', '/tmphome')
            self.ssh(args, retained=retained)
            if self.o.mount:
                destination = Path(self.o.mount)
                existing = self.mount_sources.get(destination)
                if existing is None:
                    self.mount(args, destination)
                elif existing != destination:
                    raise RuntimeError('Extra mount conflicts with existing mount at ' + str(destination))
            masks = {}
            if self.o.ai:
                ssh_home = Path('/home') / self.o.user / '.ssh'
                masks = self.ai_mask_targets(ssh_home)
                self.ssh_files(args, ssh_home, masked=masks)
                self.ai_masks(args, temporary, masks)
            args.extend(['--workdir', self.o.work_dir])
            if self.o.port:
                args.extend(['--publish', '127.0.0.1:' + self.o.port + ':' + self.o.port])
            if self.o.ai:
                command = shlex.split(os.environ.get('DF_' + self.o.target.upper() + '_CMD') or self.o.target)
                command += shlex.split(self.o.args)
                build_file = '.' + self.o.target + '-build'
                if self.o.ai_build != 'n' and (Path(self.o.work_dir) / build_file).is_file():
                    entrypoint = self.runtime.inspect_image_entrypoint(image)
                    args.extend(['--entrypoint', '/bin/bash'])
                    command = ['-lc', 'set -euo pipefail; build_file="$1"; shift; bash "$build_file"; exec "$@"', '--', build_file] + entrypoint + command
            elif command_on_attach:
                # A detached workbench owns a shell. Screen and other interactive
                # commands belong to the caller's terminal and must run once.
                command = []
            else:
                command = self.command()
            if prepared:
                command = prepared.delivery.guest_command(args, command, prepared.domain, masks)
            self.runtime.run(args, image, command)

    def native_workbench(self, native_only):
        import sysconfig
        from native_workbench import Session as NativeSession

        if self.runtime.engine != 'apple' or self.o.target != 'workbench':
            raise ValueError('native_images requires target=workbench and engine=apple')
        if self.o.daemon or self.o.autorm:
            raise ValueError('Native workbenches run in the foreground with automatic removal')
        session = NativeSession(self.runtime.binary, os.environ.get('DF_NATIVE_IMAGES', '').split(),
                                os.environ.get('DF_NATIVE_PROJECT'), memory=os.environ.get('DF_NATIVE_MEMORY') or '256M',
                                writable=os.environ.get('DF_NATIVE_WRITABLE') == 'y')
        if native_only and not self.o.docker_socket:
            self.o.docker_socket = 'n'

        def terminate(signum, frame):
            raise SystemExit(128 + signum)

        previous = signal.signal(signal.SIGTERM, terminate)
        if getattr(self.o, 'apple_rootfs', 'n') != 'n':
            import apple_rootfs  # Load trusted repository code before constraining the import path.
            import apple_kernel
            with contextlib.suppress(ImportError):  # lzma is optional; BGZF works without it.
                import apple_rootfs_macos_xz

        # All repository modules are loaded. Late stdlib imports while the guest
        # is running must only consult the host's Python installation.
        original_binary = self.runtime.binary
        self.runtime.binary = session.binary
        original_paths = sys.path[:]
        stdlib = Path(sysconfig.get_path('stdlib'))
        sys.path[:] = [str(stdlib), str(stdlib / 'lib-dynload')]
        try:
            with session.open() as socket:
                try:
                    self.start(native_socket=socket)
                except (SystemExit, KeyboardInterrupt):
                    record = self.runtime.call(['inspect', self.o.name], capture=True, check=False, timeout=10)
                    if record.returncode == 0:
                        labels = json.loads(record.stdout)[0]['configuration'].get('labels') or {}
                        if labels.get('io.github.hinoshiba.native-session') == socket.parent.name:
                            removed = self.runtime.call(['delete', '--force', self.o.name], capture=True, check=False)
                            if removed.returncode and self.runtime.container_state(self.o.name):
                                raise RuntimeError(f'Could not remove interrupted workbench {self.o.name}')
                    raise
        finally:
            self.runtime.binary = original_binary
            sys.path[:] = original_paths
            signal.signal(signal.SIGTERM, previous)

    def attach(self, *, checked_container=None):
        if checked_container is None:
            state, record = self.lookup_session(attaching=True)
            if state != 'running':
                return
            checked_container = self.check_reuse(record)
        options = self.terminal_options()
        if self.o.ai and self.o.gpg_files_disabled:
            self.env(options, 'DOCKERFILES_GPG_FILES_DISABLED', '1')
        if self.o.target == 'workbench':
            # User setup can replace /home/<user>, including the engine's stored cwd.
            # Root-created guests skip that setup and keep their original cwd on attach.
            if self.o.explicit_work_dir or not self.workbench_starts_as_root:
                options.extend(['--workdir', '/'])
            if self.o.root:
                self.env(options, 'WORKBENCH_ROOT', '1')
            if self.o.docker_backend == 'docker':
                self.env(options, 'WORKBENCH_DOCKER_BACKEND', 'docker')
        self.runtime.exec(options, [checked_container, *self.command(attach=True)])

    def ensure_runtime(self, action):
        if self.runtime.engine == 'docker' and self.o.target == 'workbench' and action in ('all', 'start', 'attach'):
            # Named lookup checks connectivity before starting or attaching to the guest.
            self.runtime.ensure(probe_docker=False)
            return
        compact_kernel = (self.runtime.engine == 'apple' and action in ('install', 'all', 'start', 'test', 'check_health', 'native-workbench')
                          and self.o.apple_rootfs in ('y', 'auto') and not self.o.localimg
                          and self.o.image_target in ('workbench', 'claude-codex')
                          and image_repository(self.o.image) == 'docker.io/hinoshiba/' + self.o.image_target
                          and apple_run_platform() == 'linux/arm64')
        self.initial_image_lookup = None
        ordinary_workbench = self.o.target == 'workbench' and not os.environ.get('DF_NATIVE_IMAGES')
        starts_guest = action in ('all', 'start', 'test') and (self.o.ai or ordinary_workbench)
        if compact_kernel and starts_guest and shutil.which('container'):
            from apple_kernel import new_store, store_path
            from apple_rootfs import Delivery, cache_path
            if new_store(store_path(os.environ.get('CONTAINER_APP_ROOT'))) and not os.path.lexists(cache_path(self.o.home)):
                from concurrent.futures import ThreadPoolExecutor, wait
                # Only metadata is read until Apple confirms the native store.
                # The config fetch may continue during the disk response setup.
                pool = ThreadPoolExecutor(max_workers=2)

                def begin_lookup(settings):
                    if not self.runtime.apple_registry_matches_reference(self.o.image, settings=settings):
                        return
                    try:
                        self.initial_image_lookup = pool.submit(Delivery.resolve, self.o.image, config_pool=pool,
                                                                cold_public_ai=self.o.ai)
                    except (RuntimeError, OSError):
                        # A missing worker leaves the usual foreground resolution available.
                        pass

                try:
                    self.runtime.ensure(compact_kernel=True, on_new_store=begin_lookup)
                    if self.initial_image_lookup is not None:
                        wait([self.initial_image_lookup])
                except BaseException:
                    pool.shutdown(wait=True, cancel_futures=True)
                    raise
                pool.shutdown(wait=False)
                return
        self.runtime.ensure(compact_kernel=compact_kernel)

    def dispatch(self, action):
        if action in ('install', 'uninstall'):
            getattr(self, action)()
            if action == 'install':
                self.ensure_runtime(action)
            return
        if action == 'check_target':
            self.check_target()
            return
        if action not in ('allclean', 'allrm', 'allrmi', 'allrmo', 'check_health'):
            self.check_target()
        self.ensure_runtime(action)
        if (action in ('all', 'start', 'attach', 'test') and self.runtime.engine == 'docker'
                and (self.o.target == 'workbench' or self.o.ai) and not self.o.docker_socket
                and platform.system() == 'Linux'):
            from rootless_docker import daemon_socket
            self.rootless_socket = daemon_socket(self.runtime.binary)
            self.o.docker_socket = self.rootless_socket
        if action == 'native-workbench' and self.o.docker_backend == 'docker':
            if self.o.docker_socket in ('', 'n'):
                raise ValueError('Docker-only native-workbench requires docker_socket=<path>; '
                                 'make target=workbench docker_backend=docker uses the normal Docker socket')
            action = 'all'
        if self.o.docker_backend != 'docker' and (action == 'native-workbench' or
                (action == 'all' and os.environ.get('DF_NATIVE_IMAGES'))):
            self.native_workbench(native_only=action == 'native-workbench')
        elif self.o.docker_backend != 'docker' and os.environ.get('DF_NATIVE_IMAGES') and action in ('start', 'test'):
            raise ValueError('Use make native-workbench for a foreground native session')
        elif action == 'all':
            checked_container = self.start(command_on_attach=self.o.target == 'workbench' and not self.o.daemon)
            if not self.o.daemon and not self.o.ai:
                self.attach(checked_container=checked_container)
        elif action == 'test':
            self.start(testing=True)
        elif action in ('start', 'attach', 'build', 'pull'):
            getattr(self, action)()
        elif action == 'stop':
            if self.runtime.container_state(self.o.name):
                self.runtime.remove(self.o.name)
            if self.runtime.engine == 'apple':
                from apple_rootfs import cache_path, reap
                reap(self.runtime, cache_path(self.o.home))
        elif action == 'clean':
            repository = self.runtime.cleanup_repository(self.o.creater + '/' + self.o.image_target)
            if self.runtime.engine == 'apple':
                from apple_rootfs import cache_path, reap, reclaim
                cache = cache_path(self.o.home)
                reap(self.runtime, cache)
                # Prepared references use the OCI reader's namespace. A native-only
                # hostname cannot own references the reader recorded under Docker Hub.
                reclaim(cache, repository if self.runtime.apple_registry_matches_reference(repository) else None)
            self.runtime.remove_images(repository)
            prefix = self.build_stamp_prefix(repository)
            for marker in (self.o.repo / '.mtx').glob(glob.escape(prefix) + '.*'):
                version = marker.name[len(prefix) + 1:]
                if version == 'latest' or re.fullmatch(r'[0-9]{6}', version):
                    marker.unlink()
        elif action in ('allrm', 'allrmi', 'allrmo', 'allclean'):
            if action in ('allrm', 'allclean'):
                self.runtime.prune_containers()
            if action in ('allrmi', 'allclean'):
                self.runtime.prune_images()
            if action in ('allrmo', 'allclean'):
                self.runtime.prune_system()
            if self.runtime.engine == 'apple':
                from apple_rootfs import cache_path, reap, reclaim
                cache = cache_path(self.o.home)
                reap(self.runtime, cache)
                if action in ('allrmi', 'allclean'):
                    reclaim(cache, all_images=True)
        elif action != 'check_health':
            raise RuntimeError('Unknown operation: ' + action)


if __name__ == '__main__':
    try:
        Launcher().dispatch(sys.argv[1] if len(sys.argv) > 1 else 'all')
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode if error.returncode > 0 else 128 - error.returncode)
    except (RuntimeError, ValueError, OSError) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
