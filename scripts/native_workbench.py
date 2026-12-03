"""Mac-side capability for bounded, foreground children in one Apple workbench."""
import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import struct
import sys
import subprocess
import tempfile
import threading
from typing import NamedTuple
import uuid

HEADER = struct.Struct('!cI')
CHUNK = 32768
MAX_IO = 16 * 1024 * 1024
RUN_SECONDS = 120


class Project(NamedTuple):
    requested: Path
    source: Path


# Docker's default tmpfs is nosuid,nodev,noexec. Apple 1.0 only exposes a
# path-only executable tmpfs. Translate this explicit project profile only:
# exact read-only bind, non-root caller, no capabilities, no new privileges.
PROJECT_PROFILE = ['run', '--rm', '--pull=never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                   '--label', 'io.github.hinoshiba.native-tmpfs=private-test']


def offline_project_command(argv, images, project):
    if not project or os.getuid() == 0:
        return None
    arguments = argv[len(PROJECT_PROFILE):]
    if len(arguments) < 14:
        return None
    scratch, user, image = arguments[1], arguments[3], images.get(arguments[10])
    if scratch not in ('/tmp', '/tmp:exec') or not image:
        return None
    if user not in (f'{os.getuid()}:{os.getgid()}', f'{os.getuid()}:{os.getuid()}'):
        return None
    requested = str(project.requested)
    if ',' in requested or '"' in requested:
        return None
    mount = f'type=bind,src={requested},dst=/workspace,readonly'
    required = ['--tmpfs', scratch, '--user', user, '--mount', mount, '-w', '/workspace', '-e', 'HOME=/tmp']
    if arguments[:10] != required or arguments[11:13] != ['/bin/setpriv', '--no-new-privs']:
        return None
    return False, ['--read-only', '--cap-drop', 'ALL', '--tmpfs', '/tmp', '--user', user,
                   '--volume', f'{project.source}:/workspace:ro', '--workdir', '/workspace', '--env', 'HOME=/tmp',
                   '--', image, *arguments[11:]]


def native_command(argv, images, project, writable=False):
    """Rebuild trusted Apple options. Guest argv after the image stays inside its VM."""
    if not isinstance(argv, list) or not argv or argv[0] != 'run':
        return None
    if not all(isinstance(word, str) and '\x00' not in word for word in argv):
        return None
    if argv[:len(PROJECT_PROFILE)] == PROJECT_PROFILE:
        return offline_project_command(argv, images, project)
    options = []
    flags = set()
    index = 1
    while index < len(argv) and argv[index].startswith('-'):
        option, equal, value = argv[index].partition('=')
        index += 1
        if option in ('--rm', '--read-only', '-i', '--interactive') and not equal:
            flags.add('--interactive' if option == '-i' else option)
            continue
        if option == '--pull' and equal and value == 'never':
            continue
        if option not in ('--network', '-v', '--volume', '-w', '--workdir', '-e', '--env'):
            return None
        if not equal:
            if index >= len(argv):
                return None
            value = argv[index]
            index += 1
        if option == '--network' and value == 'none':
            flags.add('--network=none')
        elif option in ('-v', '--volume') and project and value == f'{project.requested}:/workspace:ro':
            options.extend(['--volume', f'{project.source}:/workspace:ro'])
        elif option in ('-w', '--workdir') and value.startswith('/'):
            options.extend(['--workdir', value])
        elif option in ('-e', '--env') and re.match(r'^[a-zA-Z_][a-zA-Z_0-9]*=', value):
            options.extend(['--env', value])
        else:
            return None
    if index >= len(argv) or not {'--rm', '--network=none'} <= flags:
        return None
    if '--read-only' in flags:
        options.append('--read-only')
    elif not writable:
        return None
    image = images.get(argv[index])
    if not image:
        return None
    interactive = '--interactive' in flags
    if interactive:
        options.append('--interactive')
    return interactive, [*options, '--', image, *argv[index + 1:]]


def automatic_probe(command):
    # A generic script can exceed the bridge's output, memory or time bounds.
    # Use Docker for those commands unless the host chose an explicit session.
    if command[:1] == ['echo']:
        return True
    if len(command) == 2 and command[0] == 'sleep':
        return command[1] in ('1', '2', '3', '4', '5')
    return command in (['pwd'], ['true'], ['false'], ['uname', '-m'], ['arch'], ['cat', '/etc/os-release'],
                       ['go', 'version'], ['rustc', '--version'], ['cargo', '--version'],
                       ['python', '--version'], ['python3', '--version'], ['node', '--version'])


def send(writer, kind, data=b''):
    writer.write(HEADER.pack(kind, len(data)) + data)


async def receive(reader):
    kind, size = HEADER.unpack(await reader.readexactly(HEADER.size))
    if size > CHUNK:
        raise ValueError('Frame exceeds 32 KiB')
    return kind, await reader.readexactly(size)


class Session:
    def __init__(self, binary, images, project=None, *, writable=False, memory='256M', automatic=False):
        self.automatic = automatic
        self.pinned = {}
        if memory not in ('256M', '512M', '1G'):
            raise ValueError('native_memory must be 256M, 512M or 1G')
        self.memory = memory
        executable = shutil.which(binary)
        if not executable:
            raise RuntimeError('Apple container CLI is missing')
        self.binary = str(Path(executable).resolve(strict=True))
        self.writable = writable
        self.sources = list(dict.fromkeys(images))
        if not self.sources or len(self.sources) > 16:
            raise ValueError('native_images must specify 1 to 16 local Apple image references')
        self.project_path = Path(project).resolve(strict=True) if project else None
        self.project = None
        if self.project_path and (not self.project_path.is_dir() or ':' in str(self.project_path)):
            raise ValueError('native_project must be a directory without a colon in its path')
        self.images = {}
        self.busy = False
        self.clients = set()

    def cli(self, *args, **kwargs):
        return subprocess.run([self.binary, *args], timeout=20, capture_output=True, check=True, **kwargs)

    def unique_index_member(self, descriptor, manifest):
        # Inspect omits variants whose manifest/config is missing locally. The
        # complete content-addressed index is required to accept an index-only Docker digest.
        index_types = ('application/vnd.oci.image.index.v1+json',
                       'application/vnd.docker.distribution.manifest.list.v2+json')
        image_types = ('application/vnd.oci.image.manifest.v1+json',
                       'application/vnd.docker.distribution.manifest.v2+json')
        digest = descriptor.get('digest')
        if not isinstance(digest, str) or not re.fullmatch('sha256:[a-f0-9]{64}', digest):
            return False
        size = descriptor.get('size')
        if descriptor.get('mediaType') not in index_types or type(size) is not int or not 0 < size <= 8 * 1024**2:
            return False
        try:
            status = json.loads(self.cli('system', 'status', '--format', 'json').stdout)
            if not isinstance(status, dict) or status.get('status') != 'running':
                return False
            paths = status.get('paths', status)
            if not isinstance(paths, dict):
                return False
            root = paths.get('appRoot')
            if not isinstance(root, str) or not os.path.isabs(root) or status.get('appRoot', root) != root:
                return False
            flags = os.O_RDONLY | os.O_NOFOLLOW
            directory = os.O_DIRECTORY | flags
            with contextlib.ExitStack() as files:
                fd = os.open(root, directory)
                files.callback(os.close, fd)
                for name in ('content', 'blobs', 'sha256'):
                    fd = os.open(name, directory, dir_fd=fd)
                    files.callback(os.close, fd)
                fd = os.open(digest[7:], flags | os.O_NONBLOCK, dir_fd=fd)
                files.callback(os.close, fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    return False
                with os.fdopen(fd, 'rb', closefd=False) as blob:
                    data = blob.read(size + 1)
            if len(data) != size or 'sha256:' + hashlib.sha256(data).hexdigest() != digest:
                return False
            index = json.loads(data)
            if index['mediaType'] != descriptor['mediaType'] or index['schemaVersion'] != 2:
                return False
            candidates = []
            for entry in index['manifests']:
                platform = entry['platform']
                if entry['mediaType'] not in image_types or not all(isinstance(platform[key], str) and platform[key]
                                                                   for key in ('os', 'architecture')):
                    return False
                # Docker containerd accepts these equivalent platform spellings.
                if platform['os'].lower() == 'linux' and platform['architecture'].lower() in ('arm64', 'aarch64'):
                    candidates.append(entry['digest'])
            return candidates == [manifest]
        except (KeyError, TypeError, ValueError, OSError, RecursionError, subprocess.SubprocessError):
            return False

    def pin(self, source):
        if source in self.pinned:
            return self.pinned[source]
        if source.startswith('-') or not source:
            raise ValueError('Invalid native image reference')
        try:
            image = json.loads(self.cli('image', 'inspect', source).stdout)[0]
        except (IndexError, subprocess.CalledProcessError) as error:
            raise ValueError(f'native image is not installed: {source}') from error
        descriptor = image['configuration']['descriptor']
        digest = descriptor['digest']
        variants = [v for v in image['variants'] if v['platform']['os'] == 'linux'
                    and v['platform']['architecture'] == 'arm64']
        if self.automatic and len(variants) > 1:
            raise ValueError(f'Ambiguous local linux/arm64 variants for automatic routing: {source}')
        if not variants or not re.fullmatch('sha256:[a-f0-9]{64}', digest):
            raise ValueError(f'native image requires a local linux/arm64 variant: {source}')
        manifest = variants[0].get('digest', '')
        if self.automatic and not re.fullmatch('sha256:[a-f0-9]{64}', manifest):
            raise ValueError('Native arm64 manifest has no digest')
        if self.automatic and digest != manifest and not self.unique_index_member(descriptor, manifest):
            # Execution stays pinned to the index even if more variants are loaded during this session.
            raise ValueError('Native index does not prove a unique linux/arm64 manifest')
        pinned = f'localhost/df-native-{self.session_id.encode().hex()}-{self.sources.index(source)}@{digest}'
        self.cli('image', 'tag', source, pinned)
        self.cleanup.callback(self.cli, 'image', 'delete', pinned)
        actual = json.loads(self.cli('image', 'inspect', pinned).stdout)[0]['configuration']['descriptor']['digest']
        if actual != digest:
            raise ValueError(f'native image reference changed while pinning: {source}')
        self.pinned[source] = pinned, digest, manifest
        return self.pinned[source]

    @contextlib.contextmanager
    def open(self):
        with contextlib.ExitStack() as cleanup:
            if self.project_path:
                # The guest may rename the project through a separate writable
                # workbench mount. A held fd and macOS's inode path keep the grant
                # attached to the original directory for the entire session.
                fd = os.open(self.project_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                cleanup.callback(os.close, fd)
                info = os.fstat(fd)
                pinned = Path('/.vol') / str(info.st_dev) / str(info.st_ino)
                try:
                    valid = os.path.samestat(info, pinned.stat())
                except OSError:
                    valid = False
                if not valid:
                    raise ValueError('native_project requires a macOS volume with a stable /.vol directory reference')
                self.project = Project(self.project_path, pinned)
            # macOS sockaddr_un is limited to 104 bytes, including the terminator.
            directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix='df-native-', dir='/tmp'))
            self.session_id = Path(directory).name
            self.cleanup = cleanup
            if self.automatic:
                self.images = {source: source for source in self.sources}
            else:
                for source in self.sources:
                    self.images[source] = self.pin(source)[0]

            path = Path(directory) / 'bridge.sock'
            listener = cleanup.enter_context(socket.socket(socket.AF_UNIX))
            listener.bind(str(path))
            os.chmod(path, 0o600)
            listener.listen(4)
            loop = asyncio.new_event_loop()
            stop = loop.create_future()
            thread = threading.Thread(target=loop.run_until_complete, args=(self.serve(listener, stop),))
            thread.start()
            try:
                yield path
            finally:
                loop.call_soon_threadsafe(stop.set_result, None)
                thread.join()
                loop.close()

    async def serve(self, listener, stop):
        async with await asyncio.start_unix_server(self.handle, sock=listener) as server:
            await stop
            server.close()
            await server.wait_closed()
            tasks = list(self.clients)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        owns_slot = False
        try:
            if len(self.clients) > 4:
                return
            kind, data = await asyncio.wait_for(receive(reader), 3)
            if kind != (b'D' if self.automatic else b'Q'):
                send(writer, b'F')
                return
            parsed = native_command(json.loads(data), self.images, self.project, self.writable or self.automatic)
            if not parsed:
                send(writer, b'F')
                return
            if self.busy:
                if self.automatic:
                    send(writer, b'F')
                    return
                send(writer, b'B', b'Native session is busy')
                return
            self.busy = owns_slot = True
            interactive, command = parsed
            if self.automatic:
                boundary = command.index('--') + 1
                source = command[boundary]
                options = command[:boundary - 1]
                if interactive or options not in ([], ['--read-only']) or not automatic_probe(command[boundary + 1:]):
                    send(writer, b'F')
                    return
                try:
                    pinned, index, manifest = self.pin(source)
                except (OSError, ValueError, subprocess.SubprocessError):
                    send(writer, b'F')
                    return
                send(writer, b'V', json.dumps([source, index, manifest]).encode())
                await writer.drain()
                reply, payload = await asyncio.wait_for(receive(reader), 6)
                if (reply, payload) != (b'M', b''):
                    send(writer, b'F')
                    return
                command[boundary] = pinned
            send(writer, b'A', b'i' if interactive else b'')
            await writer.drain()
            try:
                result = await asyncio.wait_for(self.execute(reader, writer, interactive, command), RUN_SECONDS)
            except (OSError, ValueError, asyncio.TimeoutError) as error:
                send(writer, b'R', f'docker: native child stopped ({type(error).__name__}: {error})\n'.encode())
                result = 125
            send(writer, b'X', bytes([result]))
            await writer.drain()
        except (OSError, ValueError, RecursionError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        finally:
            if owns_slot:
                self.busy = False
            self.clients.discard(task)
            writer.close()

    async def execute(self, reader, writer, interactive, command):
        name = 'df-native-' + uuid.uuid4().hex
        # The offline child uses a pinned local image and explicit guest variables.
        # An older Apple CLI must never resolve image environment entries from the Mac shell.
        process = await asyncio.create_subprocess_exec(
            self.binary, 'run', '--progress', 'none', '--rm', '--network', 'none',
            '--label', f'io.github.hinoshiba.native-session={self.session_id}',
            '--platform', 'linux/arm64', '--cpus', '1', '--memory', self.memory, '--name', name, *command,
            stdin=asyncio.subprocess.PIPE if interactive else subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env={})
        output_bytes = 0
        output_lock = asyncio.Lock()

        async def output(pipe, kind):
            nonlocal output_bytes
            while data := await pipe.read(CHUNK):
                output_bytes += len(data)
                if output_bytes > MAX_IO:
                    raise ValueError('output exceeds 16 MiB')
                # macOS system Python allows a single drain waiter per connection.
                async with output_lock:
                    send(writer, kind, data)
                    await writer.drain()

        async def input_stream():
            received = 0
            ended = not interactive
            while True:
                kind, data = await receive(reader)
                if not ended and kind == b'E' and not data:
                    ended = True
                    process.stdin.close()
                elif not ended and kind == b'L' and not data:
                    raise ValueError('stdin exceeds 16 MiB')
                elif not ended and kind == b'I':
                    received += len(data)
                    if received > MAX_IO:
                        raise ValueError('stdin exceeds 16 MiB')
                    try:
                        process.stdin.write(data)
                        await process.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                else:
                    raise ValueError('invalid stdin frame')

        outputs = [asyncio.create_task(output(process.stdout, b'O')), asyncio.create_task(output(process.stderr, b'R'))]
        wait = asyncio.create_task(process.wait())
        streams = asyncio.gather(*outputs, wait)
        incoming = asyncio.create_task(input_stream())
        finished = False
        try:
            done, _ = await asyncio.wait([streams, incoming], return_when=asyncio.FIRST_COMPLETED)
            if incoming in done:
                await incoming
            await streams
            finished = True
            return process.returncode if process.returncode >= 0 else 128 - process.returncode
        finally:
            for task in (incoming, *outputs):
                task.cancel()
            await asyncio.gather(incoming, *outputs, return_exceptions=True)
            if not finished:
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                # The VM can outlive the CLI after a broken client or time limit.
                remove = await asyncio.create_subprocess_exec(
                    self.binary, 'delete', '--force', name, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    await asyncio.wait_for(remove.wait(), 10)
                except asyncio.TimeoutError:
                    remove.kill()
                    await remove.wait()
                # A full pipe can otherwise keep asyncio's process transport open.
                await asyncio.gather(process.stdout.read(), process.stderr.read(), process.wait())
            if process.stdin:
                process.stdin.close()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    await process.stdin.wait_closed()
            await asyncio.gather(incoming, streams, return_exceptions=True)


def serve_workbench():
    # The launcher's private control fd owns the listener until the VM exists.
    # An exec waiting on the VM then keeps detached start/attach event-driven.
    control_fd, binary, name, *images = sys.argv[1:]
    with socket.socket(fileno=int(control_fd)) as control, control.makefile('rwb', buffering=0) as pipe:
        session = Session(binary, images, automatic=True)
        with session.open() as path:
            pipe.write(os.fsencode(path) + b'\n')
            if pipe.readline(32) != b'detached\n':
                return
            # The name can be reused. Only monitor the VM with our private label.
            result = session.cli('inspect', name)
            config = json.loads(result.stdout)[0]['configuration']
            if config.get('labels', {}).get('io.github.hinoshiba.native-session') != session.session_id:
                return
            subprocess.run([session.binary, 'exec', '--user', '65534:65534', name, '/bin/sh', '-c',
                            'test "$DOCKERFILES_NATIVE_SESSION" = "$1" && exec /bin/sleep infinity',
                            'workbench', session.session_id], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    serve_workbench()
