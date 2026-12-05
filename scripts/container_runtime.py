#!/usr/bin/env python3
"""Small native CLI adapter for Docker and Apple container.

This is deliberately not a Docker API shim. Image stores, container lifecycles,
and supported maintenance commands stay specific to the selected engine.
"""

from contextlib import ExitStack
import errno
from functools import cached_property
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import signal
import subprocess
import sys
import termios
from threading import current_thread, main_thread
from typing import List, Optional, Sequence


GPG_POLICY_PREFIX = "/run/.dockerfiles-no-gpg-files-"
GPG_POLICY_MOUNT = re.compile(re.escape(GPG_POLICY_PREFIX) + r"[0-9a-f]{32}")
GPG_MOUNT_LABEL = "io.github.hinoshiba.gpg-files-explicit-mount-sha256"
DOCKER_SERVER_VERSION = ("version", "--format", "{{.Server.Version}}")


def apple_service_root(status) -> Optional[Path]:
    """Identify the running store from legacy and current native status records."""
    if not isinstance(status, dict) or status.get("status") != "running":
        return None
    paths = status.get("paths", status)
    if not isinstance(paths, dict):
        return None
    root = paths.get("appRoot")
    if not isinstance(root, str) or not os.path.isabs(root):
        return None
    if paths is not status and "appRoot" in status and status["appRoot"] != root:
        return None
    return Path(root).resolve()


def apple_supported() -> bool:
    """Only use Apple's supported Apple silicon/macOS 26+ configuration."""
    if platform.system() != "Darwin" or platform.machine().lower() not in (
        "arm64", "aarch64"
    ):
        return False
    try:
        return int(platform.mac_ver()[0].split(".")[0]) >= 26
    except (ValueError, IndexError):
        return False


def apple_run_platform() -> str:
    # The Apple backend is supported only on Apple silicon. Run defaults to the
    # native Linux platform; an unrestricted image pull has a different default.
    return os.environ.get("CONTAINER_DEFAULT_PLATFORM") or "linux/arm64"


def apple_requested_platform_key(requested):
    # Only a request the native CLI accepts can justify an offline cache hit.
    parts = requested.split("/")
    if len(parts) not in (2, 3) or parts[0] not in ("linux", "windows", "darwin") or not all(parts):
        raise RuntimeError("Invalid Apple execution platform: " + requested)
    os_name, arch = parts[:2]
    variant = parts[2] if len(parts) == 3 else None
    aliases = {"aarch64": "arm64", "x86_64": "amd64", "x86-64": "amd64", "armel": "arm", "armhf": "arm"}
    canonical = aliases.get(arch, arch)
    if variant is not None:
        variants = {"arm": ("v5", "v6", "v7", "v8"), "armhf": ("v7",), "armel": ("v6",),
                    "arm64": ("v8", "8"), "amd64": ("v1",)}
        if variant not in variants.get(arch, variants.get(canonical, ())):
            raise RuntimeError("Invalid Apple execution platform: " + requested)
    arch = canonical
    if arch == "arm" and variant is None:
        variant = "v7"
    if arch == "arm64" and variant in (None, "8"):
        variant = "v8"
    if arch == "amd64" and variant == "v1":
        variant = None
    return os_name, arch, variant


def untagged_reference(reference: str) -> str:
    reference = reference.split("@", 1)[0]
    if reference.rfind(":") > reference.rfind("/"):
        return reference.rsplit(":", 1)[0]
    return reference


def apple_reference_domain(reference: str) -> str:
    first, slash, _ = reference.partition("/")
    # Apple's Reference.parseDomain also accepts single-label localhost-prefixed names.
    return first if slash and (first.startswith("localhost") or "." in first or ":" in first) else ""


def image_repository(reference: str) -> str:
    """Normalize registry defaults, without conflating similarly named images."""
    reference = untagged_reference(reference)
    parts = reference.split("/")
    if len(parts) == 1:
        return "docker.io/library/" + reference
    first = parts[0]
    if first in ("docker.io", "index.docker.io"):
        parts[0] = "docker.io"
        if len(parts) == 2:
            parts.insert(1, "library")
        return "/".join(parts)
    if "." not in first and ":" not in first and first != "localhost":
        return "docker.io/" + reference
    return reference


def verify_apple_installer(package):
    try:
        signature = subprocess.run(
            ['/usr/sbin/pkgutil', '--check-signature', package], check=True, text=True,
            capture_output=True, env={**os.environ, 'LC_ALL': 'C'},
        ).stdout
    except subprocess.CalledProcessError as error:
        raise RuntimeError('Apple container installer signature validation failed; installation cancelled') from error

    # pkgutil validates and reports the selected signature. Bind its leaf to the
    # official publisher's team so a certificate renewal can keep the same identity.
    status = 'Status: signed by a developer certificate issued by Apple for distribution'
    _, _, chain = signature.partition('Certificate Chain:\n')
    leaf = chain.lstrip().partition('\n')[0].rstrip()
    if (status not in (line.strip() for line in signature.splitlines())
            or not re.fullmatch(r'1\. Developer ID Installer: .+ \(UPBK2H6LZM\)', leaf)):
        raise RuntimeError('Unexpected Apple container installer signing identity; installation cancelled')


def install_apple_package():
    """Install only the signed package from apple/container's latest release."""
    import hashlib
    import tempfile
    import urllib.request

    request = urllib.request.Request(
        'https://api.github.com/repos/apple/container/releases/latest',
        headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'dockerfiles-runtime-setup'},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        release = json.load(response)
    tag = release.get('tag_name', '')
    if not re.fullmatch(r'v?[0-9]+\.[0-9]+\.[0-9]+', tag):
        raise RuntimeError('Unexpected Apple container release metadata; install the signed package from https://github.com/apple/container/releases')
    name = 'container-' + tag + '-installer-signed.pkg'
    url = 'https://github.com/apple/container/releases/download/' + tag + '/' + name
    assets = [asset for asset in release.get('assets', [])
              if asset.get('name') == name and asset.get('browser_download_url') == url]
    if len(assets) != 1:
        raise RuntimeError('The latest Apple container release has no unique official signed installer; see https://github.com/apple/container/releases')
    digest = assets[0].get('digest')
    if digest and not re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest):
        raise RuntimeError('Unsupported checksum in Apple container release metadata; installation cancelled')
    print('[runtime] Downloading the official signed Apple container installer (' + tag + ')...', file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix='dockerfiles-container-install-') as directory:
        package = os.path.join(directory, 'container-installer-signed.pkg')
        checksum = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=30) as response, open(package, 'wb') as stream:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                checksum.update(chunk)
                stream.write(chunk)
        if digest and checksum.hexdigest() != digest.split(':', 1)[1].lower():
            raise RuntimeError('Apple container installer SHA-256 mismatch; installation cancelled')
        verify_apple_installer(package)
        print('[runtime] Installing the verified package; macOS may request your administrator password.', file=sys.stderr)
        command = ['/usr/sbin/installer', '-pkg', package, '-target', '/']
        if os.geteuid() != 0:
            command.insert(0, '/usr/bin/sudo')
        subprocess.run(command, check=True)


class Runtime:
    def __init__(self, engine: str = "auto", auto_install: bool = True):
        if engine == "container":
            engine = "apple"
        if engine not in ("auto", "apple", "docker"):
            raise RuntimeError("engine must be auto, apple, or docker")
        if engine == "auto":
            engine = "apple" if apple_supported() else "docker"
        elif engine == "apple" and not apple_supported():
            raise RuntimeError("Apple container requires Apple silicon and macOS 26 or later; use engine=docker")
        self.engine = engine
        self.binary = "container" if engine == "apple" else "docker"
        self.auto_install = auto_install
        self._apple_registry_domain = None

    def apple_default_registry(self, *, settings=None):
        if self._apple_registry_domain is None:
            try:
                if settings is None:
                    result = self.call(['system', 'property', 'list', '--format', 'json'],
                                       capture=True, check=False, timeout=2)
                    settings = json.loads(result.stdout) if result.returncode == 0 else {}
                domain = settings['registry']['domain']
                label = r'[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?'
                host = rf'(?:{label}(?:\.{label})*|\[[0-9A-Fa-f:]+\])(?::[0-9]+)?'
                self._apple_registry_domain = domain if isinstance(domain, str) and re.fullmatch(host, domain) else ''
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                self._apple_registry_domain = ''
        return self._apple_registry_domain

    def apple_registry_matches_reference(self, image, *, settings=None):
        domain = apple_reference_domain(image)
        if domain:
            # Docker treats a name such as localhost-registry/team as a Hub namespace.
            return domain == 'localhost' or '.' in domain or ':' in domain
        return self.apple_default_registry(settings=settings) in ('docker.io', 'registry-1.docker.io')

    def resolved_repository(self, reference):
        if self.engine != 'apple':
            return image_repository(reference)
        name = untagged_reference(reference)
        domain = apple_reference_domain(name)
        path = name.split('/', 1)[1] if domain else name
        if not domain:
            domain = self.apple_default_registry()
            if not domain or not apple_reference_domain(domain + '/image'):
                return None
        if domain in ('docker.io', 'registry-1.docker.io') and '/' not in path:
            path = 'library/' + path
        return domain + '/' + path

    def cleanup_repository(self, reference):
        repository = self.resolved_repository(reference)
        if repository is None:
            raise ValueError('Cannot identify the Apple registry for clean; specify a fully qualified creater')
        return repository

    def call(self, args: Sequence[str], capture: bool = False, check: bool = True,
             timeout: Optional[float] = None):
        # No shell: whitespace/metacharacters in mounts, names, or commands must
        # remain ordinary argument contents. Uncaptured calls inherit the TTY.
        return subprocess.run(
            [self.binary, *map(str, args)],
            check=check,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            timeout=timeout,
        )

    def _guest_call(self, args: Sequence[str], options: Sequence[str]):
        flags = set(options)
        interactive = flags.intersection(('-i', '--interactive', '-it', '-ti'))
        tty = flags.intersection(('-t', '--tty', '-it', '-ti'))
        if (self.engine != 'apple' or not interactive or not tty or flags.intersection(('-d', '--detach'))
                or not os.isatty(0) or not os.isatty(1) or os.fstat(0).st_rdev != os.fstat(1).st_rdev):
            return self.call(args)

        original = termios.tcgetattr(1)
        if not original[1] & termios.ONLCR:
            return self.call(args)

        # Apple's interactive client enables OPOST after cfmakeraw(). A second
        # LF-to-CRLF translation here would reset Screen's physical column.
        def terminate(signum, _frame):
            raise SystemExit(128 + signum)

        def restore():
            try:
                termios.tcsetattr(1, termios.TCSANOW, original)
            except termios.error as error:
                # Closing the terminal window can revoke the PTY before cleanup.
                if error.args[0] not in (errno.EIO, errno.ENOTTY, errno.ENXIO):
                    raise

        with ExitStack() as cleanup:
            if current_thread() is main_thread():
                for sig in (signal.SIGTERM, signal.SIGHUP):
                    previous = signal.getsignal(sig)
                    if previous == signal.SIG_DFL:
                        cleanup.callback(signal.signal, sig, previous)
                        signal.signal(sig, terminate)
            # The native client also makes its inherited stdin nonblocking.
            # An interrupted client may exit before resetting that file status flag.
            cleanup.callback(os.set_blocking, 0, os.get_blocking(0))
            guest = original.copy()
            guest[1] &= ~termios.ONLCR
            cleanup.callback(restore)
            termios.tcsetattr(1, termios.TCSANOW, guest)
            return self.call(args)

    def ensure(self, compact_kernel=False, *, on_new_store=None, probe_docker=True):
        if shutil.which(self.binary) is None:
            if self.engine != "apple":
                raise RuntimeError("docker is not installed; install Docker Engine/Docker Desktop, or select engine=apple on a supported Mac")
            if not self.auto_install:
                raise RuntimeError("Apple container is not installed (auto_install=n); install it or use engine=docker")
            if shutil.which("brew") is None:
                install_apple_package()
            else:
                print("[runtime] Installing Apple container with Homebrew...", file=sys.stderr)
                subprocess.run(["brew", "install", "container"], check=True)
            if shutil.which(self.binary) is None:
                raise RuntimeError("Installed container is not on PATH; add its bin directory (/usr/local/bin for Apple's package) to PATH and retry")
        if self.engine == "apple":
            # `system status` can exit zero even when the service is stopped.
            # Asking for IDs only avoids exporting every container's configuration.
            probe = ["list", "--quiet"]
            try:
                available = self.call(probe, capture=True, check=False, timeout=10).returncode == 0
            except subprocess.TimeoutExpired:
                available = False
            explicit_root = os.environ.get('CONTAINER_APP_ROOT')
            app_root = Path(explicit_root).resolve() if explicit_root else None
            if app_root and available:
                from apple_kernel import active_root
                if active_root(self) != app_root:
                    raise RuntimeError('The active Apple service uses a different application root')
            if compact_kernel:
                from apple_kernel import prepare
                if prepare(self, available, app_root, on_new_store=on_new_store):
                    return
            if not available:
                options = ['--app-root', str(app_root)] if app_root else []
                self.call(['system', 'start', *options, '--enable-kernel-install'])
                try:
                    self.call(probe, capture=True, timeout=10)
                except subprocess.TimeoutExpired as error:
                    raise RuntimeError("Apple container services did not become responsive; check container system status/logs") from error
        elif probe_docker:
            try:
                available = self.call(DOCKER_SERVER_VERSION, capture=True, check=False, timeout=10).returncode == 0
            except subprocess.TimeoutExpired:
                available = False
            if not available:
                raise RuntimeError("Cannot connect to Docker; start the configured Docker daemon/Desktop and check docker context/DOCKER_HOST")

    def run(self, options: Sequence[str], image: str, command: Sequence[str]):
        args = [*options, image, *command]
        resources = []
        if self.engine == "apple":
            resources = ["--memory", os.environ.get("CONTAINER_MEMORY") or "4g"]
            if '--detach' in options and '--tty' in options and not sys.stdin.isatty():
                # Apple reads terminal attributes even in detached mode. A
                # short-lived host PTY allows unattended `make start`, while
                # the guest retains its terminal for the long-lived shell.
                import fcntl
                import pty
                import struct
                import termios
                master, slave = pty.openpty()
                try:
                    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))
                    return subprocess.run([self.binary, 'run', *resources, *args],
                                          stdin=slave, check=True, text=True)
                finally:
                    os.close(slave)
                    os.close(master)
        return self._guest_call(["run", *resources, *args], options)

    def exec(self, args: Sequence[str], command: Optional[Sequence[str]] = None):
        if command is None:
            # Legacy callers pass a complete argv: a guest argument may itself be "--tty".
            return self.call(["exec", *args])
        return self._guest_call(["exec", *args, *command], args)

    @cached_property
    def _apple_pull_has_download_limit(self) -> bool:
        # Probe local CLI syntax separately so the real pull keeps its terminal and runs once.
        try:
            help_text = self.call(["image", "pull", "--help"], capture=True, check=False, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return help_text.returncode == 0 and "--max-concurrent-downloads" in help_text.stdout.split()

    def cached_docker_workbench_platform(self, image: str) -> Optional[str]:
        digest = image.partition('@')[2]
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest) or os.environ.get('DOCKER_CONTENT_TRUST'):
            return None
        try:
            fmt = '{{.Server.Os}}/{{.Server.Arch}} {{.Client.APIVersion}} {{.Server.APIVersion}}'
            server = self.call(['version', '--format', fmt], capture=True, check=False, timeout=3)
            if server.returncode:
                return None
            native, client_api, server_api = server.stdout.split()
            api = min(tuple(map(int, version.split('.'))) for version in (client_api, server_api))
            platform = os.environ.get('DOCKER_DEFAULT_PLATFORM') or native
            if api < (1, 48) or platform not in ('linux/amd64', 'linux/arm64', 'linux/arm64/v8'):
                return None
            # API 1.48 inspects the locally selected variant. Its config may be for
            # a different architecture, even when RepoDigests contains the index.
            selection = ['--platform', platform] if api >= (1, 49) else []
            fmt = '{{.Os}}/{{.Architecture}}{{println}}{{.Variant}}{{println}}{{json .RepoDigests}}'
            result = self.call(['image', 'inspect', *selection, '--format', fmt, image],
                               capture=True, check=False, timeout=5)
            if result.returncode:
                return None
            os_arch, variant, refs = result.stdout.splitlines()
            baseline = 'v1' if platform == 'linux/amd64' else 'v8'
            if os_arch != platform.removesuffix('/v8') or variant not in ('', baseline):
                return None
            digests = json.loads(refs)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        if isinstance(digests, list) and any(isinstance(ref, str) and ref.endswith('@' + digest)
                                             and image_repository(ref) == image_repository(image) for ref in digests):
            return platform
        return None

    def pull(self, image: str, *, for_run: bool = False):
        if self.engine == "docker":
            return self.call(["pull", image])
        if not for_run:
            return self.call(["image", "pull", image])
        platform = apple_run_platform()
        selection = ["--platform", platform]
        if platform == "linux/arm64":
            workbench = re.fullmatch(
                r"(?:docker\.io/)?hinoshiba/workbench(?::[\w][\w.-]{0,127})?(?:@(sha256:[0-9a-f]{64}))?",
                image, re.ASCII)
            if workbench:
                if workbench[1] and self._has_installed_workbench_pin(image, workbench[1]):
                    return
                if self.apple_registry_matches_reference(image) and self._apple_pull_has_download_limit:
                    selection.extend(["--max-concurrent-downloads", "6"])
        return self.call(["image", "pull", *selection, image])

    def _has_installed_workbench_pin(self, image: str, digest: str) -> bool:
        # Apple's inspect emits a variant only after reading its local manifest
        # and config. A successful inspect alone can still have zero variants.
        try:
            result = self.call(["image", "inspect", image], capture=True, check=False, timeout=10)
            if result.returncode:
                return False
            [record] = json.loads(result.stdout)
            configuration = record["configuration"]
            descriptor = configuration["descriptor"]
            if (configuration["name"] != "docker.io/hinoshiba/workbench@" + digest
                    or descriptor["mediaType"] != "application/vnd.oci.image.index.v1+json"
                    or descriptor["digest"] != digest):
                return False
            native = {"os": "linux", "architecture": "arm64"}
            [variant] = [item for item in record["variants"]
                         if item["platform"] in (native, dict(native, variant="v8"))]
            config = variant["config"]
            return (re.fullmatch(r"sha256:[0-9a-f]{64}", variant["digest"]) is not None
                    and config["os"] == "linux" and config["architecture"] == "arm64")
        except (KeyError, TypeError, ValueError, subprocess.TimeoutExpired):
            return False

    def build(self, context: str, image: str, build_args: Sequence[str], no_cache: bool, *, dockerfile=None, target=""):
        args = ["build"]
        if dockerfile:
            args += ["--file", str(dockerfile)]
        if target:
            args += ["--target", target]
        if self.engine == "apple":
            args += ["--memory", os.environ.get("CONTAINER_BUILD_MEMORY") or "4g"]
        if no_cache:
            args.append("--no-cache")
        for value in build_args:
            args += ["--build-arg", value]
        return self.call([*args, "-t", image, str(context)])

    def tag(self, source: str, destination: str):
        return self.call(["image", "tag", source, destination])

    def image_exists(self, image: str) -> bool:
        return self.call(["image", "inspect", image], capture=True, check=False).returncode == 0

    def inspect_image_entrypoint(self, image: str) -> List[str]:
        if self.engine == "docker":
            result = self.call(["image", "inspect", "--format", "{{json .Config.Entrypoint}}", image], capture=True)
            entrypoint = json.loads(result.stdout)
        else:
            result = self.call(["image", "inspect", image], capture=True)
            images = json.loads(result.stdout)
            if not images:
                raise RuntimeError("Apple container returned no metadata for " + image)
            variants = images[0].get("variants", [])
            requested = apple_run_platform()
            key = apple_requested_platform_key(requested)
            for variant in variants:
                info = variant.get("platform", {})
                arch = info.get("architecture")
                # Apple image inspect emits canonical architectures; an omitted
                # arm64 variant is equivalent to v8 in its platform matcher.
                version = info.get("variant")
                if arch == "arm64" and version is None:
                    version = "v8"
                if (info.get("os"), arch, version) == key:
                    entrypoint = variant.get("config", {}).get("config", {}).get("Entrypoint")
                    break
            else:
                raise RuntimeError("No loaded image variant matches " + requested + " for " + image)
        if entrypoint is None:
            return []
        if not isinstance(entrypoint, list) or not all(isinstance(value, str) for value in entrypoint):
            raise RuntimeError("Invalid image entrypoint for " + image)
        return entrypoint

    def lookup_container(self, name: str) -> tuple[Optional[str], Optional[dict]]:
        """Return the named container's state and, on Apple, its mount configuration."""
        if self.engine == "apple":
            result = self.call(["inspect", "--", name], capture=True, check=False)
            if result.returncode and result.stderr.strip() == f"Error: container not found: {name}":
                return None, None
            result.check_returncode()
            records = json.loads(result.stdout)
            if len(records) != 1 or records[0]["id"] != name:
                raise RuntimeError(f"Apple container returned unexpected metadata for {name}")
            record = records[0]
            state = "running" if record["status"]["state"] == "running" else "stopped"
            return state, record
        # This is also the daemon readiness check for named Workbench starts/attaches.
        # Match Docker's slash-prefixed API name without listing unrelated containers.
        try:
            result = self.call(["ps", "--all", "--filter", "name=^/" + re.escape(name) + "$",
                                "--format", "{{.Names}}\t{{.State}}"], capture=True, timeout=10)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            raise RuntimeError("Cannot query Docker containers; check docker context/DOCKER_HOST and daemon availability") from error
        for line in result.stdout.splitlines():
            actual, separator, state = line.partition("\t")
            if not separator or not actual or not state:
                raise RuntimeError("Unexpected Docker container metadata")
            if actual == name:
                return ("running" if state == "running" else "stopped"), None
        return None, None

    def container_state(self, name: str) -> Optional[str]:
        return self.lookup_container(name)[0]

    def start(self, name: str):
        return self.call(["start", name])

    def is_docker_desktop(self):
        platform_name = self.call(['version', '--format', '{{.Server.Platform.Name}}'], capture=True).stdout.strip()
        return platform_name == 'Docker Desktop' or platform_name.startswith('Docker Desktop ')

    def lookup_docker_workbench(self, name: str):
        # Workbench needs the persisted user mode on attach. Fetch it with state
        # in one Docker round trip, and reject matches by ID prefix.
        try:
            result = self.call(['container', 'inspect', '--', name], capture=True, check=False, timeout=10)
            missing = f'No such container: {name}'
            if result.returncode and result.stderr.strip() in ('Error: ' + missing, 'Error response from daemon: ' + missing):
                return None, None
            result.check_returncode()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            raise RuntimeError("Cannot query Docker containers; check docker context/DOCKER_HOST and daemon availability") from error
        [record] = json.loads(result.stdout)
        if record['Name'] != '/' + name:
            return None, None
        return ('running' if record['State']['Status'] == 'running' else 'stopped'), record

    def inspect_container(self, name: str):
        command = ['inspect', '--', name] if self.engine == 'apple' else ['container', 'inspect', '--', name]
        return json.loads(self.call(command, capture=True).stdout)[0]

    def require_disabled_integrations(self, name: str, *, ssh_agent: bool, docker_socket: bool, ssh_files: bool,
                                      gpg_files=False, record=None):
        """Named containers retain their original mounts and environment on reuse."""
        if record is None:
            record = self.inspect_container(name)
        if self.engine == 'apple':
            config = record['configuration']
            environment = config['initProcess']['environment']
            destinations = {mount['destination'] for mount in config['mounts']}
            native_ssh = config['ssh']
        else:
            environment = record['Config']['Env'] or []
            destinations = {mount['Destination'] for mount in record['Mounts']}
            native_ssh = False
        env = dict(item.split('=', 1) for item in environment if '=' in item)
        if gpg_files:
            if self.engine == 'apple':
                bindings = [(mount['destination'], mount.get('source', ''),
                             any(kind in mount.get('type', {}) for kind in ('block', 'volume', 'tmpfs')))
                            for mount in config['mounts']]
                labels = config.get('labels')
            else:
                bindings = [(mount['Destination'], mount.get('Source', ''), mount.get('Type') in ('volume', 'tmpfs', 'image'))
                            for mount in record['Mounts']]
                labels = record['Config'].get('Labels')
            self.check_gpg_files_disabled(env, bindings, (labels or {}).get(GPG_MOUNT_LABEL))
        if ssh_files:
            # Generic images have no launcher-created home aliases and can
            # still carry an explicitly requested project mount of their own.
            homes = []
            if env.get('LOCAL_HOME'):
                homes.append(PurePosixPath(env['LOCAL_HOME']))
            if env.get('LOCAL_WHOAMI'):
                homes.append(PurePosixPath('/home') / env['LOCAL_WHOAMI'])
            reserved = {home / name for home in homes for name in ('.ssh', '.host.ssh')}
            has_ssh_mounts = any(PurePosixPath(os.path.normpath(path)).is_relative_to(directory)
                                 for path in destinations for directory in reserved)
            if (env.get('DOCKERFILES_SSH_FILES_DISABLED') != '1' or has_ssh_mounts
                    or env.get('DOCKERFILES_APPLE_SSH_LINKS') or env.get('SSH_AGENT_ALIAS')):
                raise RuntimeError('Existing container does not match ssh_files=n; use a new cname or recreate it')
        if ssh_agent:
            forwards_ssh = native_ssh or any(env.get(key) for key in (
                'SSH_AUTH_SOCK', 'SSH_AGENT_ALIAS', 'DOCKERFILES_DOCKER_SSH_SOCK'))
            bridges = {'/run/host-services/ssh-auth.sock', '/var/host-services/ssh-auth.sock'}
            if env.get('DOCKERFILES_SSH_AGENT_DISABLED') != '1' or forwards_ssh or destinations & bridges:
                raise RuntimeError('Existing container does not match ssh_agent=n; use a new cname or recreate it')
        if docker_socket:
            if env.get('DOCKER_SOCKET_DISABLED') != '1' or destinations & {'/run/docker.sock', '/var/run/docker.sock'}:
                raise RuntimeError('Existing container does not match docker_socket=n; use a new cname or recreate it')

    def require_gpg_inheritance(self, record, *, running):
        if self.engine == 'apple':
            config = record['configuration']
            environment = config['initProcess']['environment']
            name = record['id']
            mounted = any('tmpfs' in mount.get('type', {}) and 'ro' in mount.get('options', ())
                          and GPG_POLICY_MOUNT.fullmatch(mount['destination']) for mount in config['mounts'])
        else:
            environment = record['Config']['Env'] or []
            name = record['Id']
            mounted = any(mount.get('Type') == 'tmpfs' and mount.get('RW') is False
                          and GPG_POLICY_MOUNT.fullmatch(mount['Destination']) for mount in record['Mounts'])
        if mounted:
            return
        # Older guests have no policy mount. Check both of the actual sudo
        # transitions without updating timestamps, opening a login shell or changing sudoers.
        user = next((item.partition('=')[2] for item in environment if item.startswith('LOCAL_WHOAMI=')), '')
        if running and user:
            marker = 'DOCKERFILES_GPG_FILES_DISABLED'
            try:
                probe = self.call(['exec', '--user', '0', '--env', marker + '=1', name,
                                   '/usr/bin/sudo', '-n', '-k', '-u', user, '--',
                                   '/usr/bin/sudo', '-n', '-k', '--', '/usr/bin/printenv', marker],
                                  capture=True, check=False, timeout=15)
            except subprocess.TimeoutExpired:
                pass
            else:
                if probe.returncode == 0 and probe.stdout.strip() == '1':
                    return
        raise RuntimeError('Cannot verify gpg_files=n through sudo in this retained guest; '
                           'use a new cname with gpg_files=n')

    def check_gpg_files_disabled(self, env, bindings, explicit_mount):
        home = PurePosixPath(env.get('LOCAL_HOME', ''))
        if env.get('DOCKERFILES_GPG_FILES_DISABLED') != '1' or not home.is_absolute():
            raise RuntimeError('Existing container does not match gpg_files=n; use a new cname or recreate it')
        homes = [home]
        if env.get('LOCAL_WHOAMI'):
            homes.append(PurePosixPath('/home') / env['LOCAL_WHOAMI'])
        reserved = [location / name for location in homes for name in ('.gnupg', '.docker.credential.gpg')]
        for destination, source, managed_filesystem in bindings:
            target = PurePosixPath(os.path.normpath(destination))
            origin = PurePosixPath(os.path.normpath(source or ''))
            if self.engine == 'docker' and origin.is_relative_to('/host_mnt'):
                origin = PurePosixPath('/') / origin.relative_to('/host_mnt')
            if explicit_mount and hashlib.sha256(os.fsencode(destination)).hexdigest() == explicit_mount:
                if origin == target or (self.engine == 'apple' and Path(origin).resolve() == Path(target).resolve()):
                    continue
            # The image's managed root covers every guest path. A host bind at
            # or from / instead exposes the host's filesystem and must be checked.
            paths = (origin,) if managed_filesystem and target == PurePosixPath('/') else (origin, target)
            for path in paths:
                if not path.is_absolute():
                    continue
                if any(path.is_relative_to(item) or item.is_relative_to(path) for item in reserved):
                    raise RuntimeError('Existing container shares host GPG files; use a new cname or recreate it')

    def remove(self, name: str):
        return self.call(["delete" if self.engine == "apple" else "rm", "--force", name])

    def remove_images(self, reference: str):
        repository = self.cleanup_repository(reference)
        if self.engine == "apple":
            rows = json.loads(self.call(["image", "list", "--format", "json"], capture=True).stdout)
            names = [row.get("configuration", {}).get("name", "") for row in rows]
            # Only fully qualified native records bind the repository to a registry.
            names = [name for name in names if isinstance(name, str) and untagged_reference(name) == repository]
        else:
            result = self.call(["image", "ls", "--format", "{{json .}}"], capture=True)
            rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            names = [row["Repository"] + ":" + row["Tag"] for row in rows if row.get("Repository") != "<none>" and row.get("Tag") != "<none>"]
            names = [name for name in names if image_repository(name) == repository]
        names = sorted(set(names))
        if names:
            return self.call(["image", "delete" if self.engine == "apple" else "rm", "--force", *names])
        return None

    def prune_containers(self):
        if self.engine == "docker":
            return self.call(["container", "prune", "--force"])
        rows = json.loads(self.call(["list", "--all", "--format", "json"], capture=True).stdout)
        names = [row["id"] for row in rows if row.get("status", {}).get("state") == "stopped"]
        if names:
            return self.call(["delete", *names])
        return None

    def prune_images(self):
        # This backs the existing allrmi target, which removes every image.
        if self.engine == "apple":
            return self.call(["image", "delete", "--all"])
        result = self.call(["image", "ls", "--all", "--quiet"], capture=True)
        ids = sorted(set(result.stdout.split()))
        if ids:
            return self.call(["image", "rm", "--force", *ids])
        return None

    def prune_system(self):
        if self.engine == "docker":
            return self.call(["system", "prune", "--volumes", "--force"])
        self.prune_containers()
        self.call(["image", "prune"])
        self.call(["network", "prune"])
        return self.call(["volume", "prune"])
