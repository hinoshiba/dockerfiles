#!/usr/local/bin/python3
"""Guest client for an Apple workbench Docker bridge."""
import csv
import io
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import threading
import time

SOCKET = '/run/dockerfiles-native.sock'
HEADER = struct.Struct('!cI')
CHUNK = 32768
MAX_INPUT = 16 * 1024 * 1024
HANDSHAKE_SECONDS = 5


def docker_flags(command, path_options):
    # Use the installed client's flag arities. A value that begins with "-v"
    # may belong to a preceding option, or to the image's own command.
    try:
        help_text = subprocess.check_output(['/usr/bin/docker', command, '--help'], text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError('cannot read local Docker options; use an explicit daemon bind with /usr/bin/docker') from error
    # Persistent flags and Docker's hidden aliases are absent from subcommand help.
    flags = {'--debug': False, '-D': False, '--log-level': True}
    if command != 'compose':
        flags.update({'--net': True, '--net-alias': True})
    for short, long, value in re.findall(r'^ *(?:(-\w), )?(--[\w-]+)(?: ([\w-]+))? {2,}', help_text, re.MULTILINE):
        flags[long] = bool(value)
        if short:
            flags[short] = bool(value)
    if not all(flags.get(key) for key in path_options):
        raise ValueError('cannot read Docker mount options; use an explicit daemon bind with /usr/bin/docker')
    return flags


def docker_path_options(argv):
    index = 1 if argv[:1] == ['container'] else 0
    if argv[index:index + 1] not in (['run'], ['create'], ['compose']):
        return []
    command = argv[index]
    if len(argv) == index + 1 or not argv[index + 1].startswith('-'):
        return []
    path_options = ('-f', '--file', '--project-directory', '--env-file') if command == 'compose' else ('--mount', '--volume', '-v')
    flags = docker_flags(command, path_options)
    index += 1
    mounts = []
    while index < len(argv):
        argument = argv[index]
        if argument in ('-', '--') or not argument.startswith('-'):
            break
        position = index
        index += 1
        if argument.startswith('--'):
            option, equal, value = argument.partition('=')
            prefix = option + equal
            attached = bool(equal)
        else:
            for offset, letter in enumerate(argument[1:], 2):
                option = '-' + letter
                value = argument[offset:]
                if flags.get(option) is not False or value.startswith('='):
                    break
            prefix = argument[:offset]
            attached = bool(value)
            if value.startswith('='):
                prefix += '='
                value = value[1:]
        if option in ('--context', '--host', '-H', '--config', '--help') or option.startswith('--tls'):
            return None
        if option not in flags:
            raise ValueError('unknown Docker option ' + option + '; use an explicit daemon bind with /usr/bin/docker')
        if not flags[option]:
            continue
        if not attached:
            if index == len(argv):
                break
            position, value, prefix = index, argv[index], ''
            index += 1
        if option in path_options:
            mounts.append((position, prefix, option, value))
    return mounts


def workbench_bind_source(source, alias):
    if not alias or not source.startswith(alias + '/'):
        return source
    relative = Path(source[len(alias) + 1:])
    if not relative.parts or relative.parts[0] not in ('work', 'git'):
        return source
    home = os.environ.get('LOCAL_HOME', '')
    if not os.path.isabs(home) or not os.path.islink(alias) or os.readlink(alias) != home:
        return source
    target = Path(home)
    for part in relative.parts:
        target /= part
        if part == '..' or target.is_symlink():
            raise ValueError('a workbench bind crosses a symlink or ".."; pass the shared physical source explicitly')
    return str(target)


def translate_mount(option, value, source_path):
    if option != '--mount':
        source, separator, target = value.partition(':')
        if not separator or not target.startswith('/'):
            return value
        replacement = source_path(source)
        if replacement == source:
            return value
        if ':' in replacement:
            raise ValueError('use --mount for a Docker bind source containing a colon')
        return replacement + ':' + target
    try:
        fields = next(csv.reader([value], strict=True))
    except (csv.Error, StopIteration):
        return value
    types = [field.lower() for field in fields if field.lower().startswith('type=')]
    sources = [i for i, field in enumerate(fields) if field.partition('=')[0].lower() in ('source', 'src')]
    if types != ['type=bind'] or len(sources) != 1:
        return value
    index = sources[0]
    key, _, source = fields[index].partition('=')
    replacement = source_path(source)
    if replacement == source:
        return value
    fields[index] = key + '=' + replacement
    output = io.StringIO()
    csv.writer(output).writerow(fields)
    return output.getvalue()[:-2]


def default_context(settings):
    return all(k.lower() != 'currentcontext' or v in ('', 'default') for k, v in settings.items())


def docker_settings():
    config = Path.home() / '.docker/config.json'
    try:
        with config.open() as stream:
            return json.load(stream)
    except FileNotFoundError:
        return {}


def docker_argv(argv):
    guest = os.environ.get('DOCKERFILES_GUEST_SSH_SOCK', '')
    daemon = os.environ.get('DOCKERFILES_DOCKER_SSH_SOCK', '')
    home_alias = os.environ.get('DOCKERFILES_WORKBENCH_HOME_ALIAS', '')
    if any(os.environ.get(key) for key in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG', 'DOCKER_TLS',
                                           'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH')):
        return argv
    compose = argv[:1] == ['compose']
    sockets = set()
    if guest and daemon and os.environ.get('DOCKERFILES_SSH_AGENT_DISABLED') != '1':
        sockets.add(guest)
        alias = os.environ.get('SSH_AGENT_ALIAS')
        if alias:
            sockets.add(alias)
            protected = str(Path.home() / '.host.ssh') + '/'
            if alias.startswith(protected) and os.path.realpath(Path.home() / '.ssh') == os.path.realpath(protected):
                sockets.add(str(Path.home() / '.ssh' / alias[len(protected):]))
        sockets.discard(daemon)
    paths = list(sockets)
    if home_alias:
        paths.extend((home_alias + '/work', home_alias + '/git'))
    arguments = argv
    if compose:
        arguments = [*argv, os.environ.get('PWD', ''), os.environ.get('COMPOSE_FILE', '')]
    if not any(path in arg or path.replace('"', '""') in arg for path in paths for arg in arguments):
        return argv
    # A saved currentContext also overrides the workbench's default Docker socket.
    try:
        if not default_context(docker_settings()):
            return argv
    except (OSError, ValueError, AttributeError) as error:
        raise ValueError('cannot identify the Docker context; use an explicit daemon bind with /usr/bin/docker') from error

    def source_path(source):
        if source not in sockets:
            return workbench_bind_source(source, home_alias)
        if os.environ.get('DOCKERFILES_DOCKER_SSH_EXPLICIT') != '1':
            raise ValueError('the guest SSH socket has no confirmed bind source on this Docker daemon; start workbench with '
                             'docker_ssh_agent=<agent path on the Docker daemon> to forward it to a Docker child')
        return daemon

    options = docker_path_options(argv)
    if options is None:
        return argv
    translated = list(argv)
    if compose:
        for index, prefix, _, value in options:
            translated[index] = prefix + workbench_bind_source(value, home_alias)
        compose_files = os.environ.get('COMPOSE_FILE')
        if compose_files and not any(option in ('-f', '--file') for _, _, option, _ in options):
            separator = os.environ.get('COMPOSE_PATH_SEPARATOR') or os.pathsep
            files = (workbench_bind_source(path, home_alias) for path in compose_files.split(separator))
            os.environ['COMPOSE_FILE'] = separator.join(files)
        # Go's os.Getwd prefers a valid logical PWD. Compose uses it as the
        # base for discovered projects and relative files, including "." binds.
        pwd = os.environ.get('PWD', '')
        if pwd.startswith(home_alias + '/') and os.path.isdir(pwd) and os.path.samefile(pwd, '.'):
            os.environ['PWD'] = workbench_bind_source(pwd, home_alias)
        return translated

    for index, prefix, option, value in options:
        translated[index] = prefix + translate_mount(option, value, source_path)
    return translated


def fallback(argv=None):
    command = ('/usr/local/bin/docker-with-make-config.sh'
               if os.environ.get('DOCKERFILES_MAKE_DOCKER_CONFIG') else '/usr/bin/docker')
    try:
        args = docker_argv(sys.argv[1:] if argv is None else argv)
    except ValueError as error:
        print('docker: ' + str(error), file=sys.stderr)
        sys.exit(125)
    os.execv(command, [command, *args])


def receive(read):
    header = read(HEADER.size)
    if len(header) != HEADER.size:
        raise OSError('native bridge disconnected')
    kind, size = HEADER.unpack(header)
    if size > CHUNK:
        raise OSError('invalid native bridge frame')
    data = read(size)
    if len(data) != size:
        raise OSError('incomplete native bridge frame')
    return kind, data


def send_input(connection):
    sent = 0
    try:
        while data := os.read(0, CHUNK):
            if sent + len(data) > MAX_INPUT:
                connection.sendall(HEADER.pack(b'L', 0))
                return
            sent += len(data)
            connection.sendall(HEADER.pack(b'I', len(data)) + data)
        connection.sendall(HEADER.pack(b'E', 0))
    except OSError:
        return


def matches_docker(source, index, manifest):
    try:
        settings = docker_settings()
        if not default_context(settings) or any(k.lower() in ('proxies', 'httpheaders') and v
                                                for k, v in settings.items()):
            return False
        # Docker may resolve the same mutable tag differently on the two engines.
        reply = subprocess.run(['/usr/bin/docker', 'image', 'inspect', '--format',
                                '{{.Os}}/{{.Architecture}} {{json .RepoDigests}}', source],
                               capture_output=True, text=True, timeout=4)
        platform, _, digests = reply.stdout.strip().partition(' ')
        return (reply.returncode == 0 and platform == 'linux/arm64' and
                any(ref.rsplit('@', 1)[-1] in (index, manifest) for ref in json.loads(digests) or []))
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return False


def matching_offer(connection, request):
    deadline = time.monotonic() + HANDSHAKE_SECONDS

    def read(size):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('native offer timed out')
            connection.settimeout(remaining)
            part = connection.recv(size - len(data))
            if not part:
                break
            data.extend(part)
        return bytes(data)

    try:
        connection.sendall(HEADER.pack(b'D', len(request)) + request)
        kind, data = receive(read)
        if kind != b'V':
            return False
        identity = json.loads(data)
        if not isinstance(identity, list) or len(identity) != 3 or not all(isinstance(v, str) for v in identity):
            return False
        source, index, manifest = identity
        return not source.startswith('-') and matches_docker(source, index, manifest)
    except (OSError, ValueError, RecursionError):
        return False


def main():
    request = json.dumps(sys.argv[1:]).encode()
    if len(request) > CHUNK or (sys.stdin.isatty() and any(
            flag in sys.argv[2:] for flag in ('-i', '--interactive'))):
        fallback()
    automatic = os.environ.get('DOCKERFILES_DOCKER_ROUTING') == 'auto'
    with socket.socket(socket.AF_UNIX) as connection:
        if automatic:
            connection.settimeout(HANDSHAKE_SECONDS)
        try:
            connection.connect(SOCKET)
        except OSError:
            fallback()
        if automatic:
            if not matching_offer(connection, request):
                fallback()
            # As soon as we try to send M the host may start the command.
            # An interrupted write or acknowledgement must never replay it on Docker.
            connection.settimeout(HANDSHAKE_SECONDS)
            connection.sendall(HEADER.pack(b'M', 0))
        else:
            connection.sendall(HEADER.pack(b'Q', len(request)) + request)
        with connection.makefile('rb') as stream:
            kind, data = receive(stream.read)
            if not automatic and kind == b'F':
                fallback()
            if kind != b'A':
                raise OSError(data.decode(errors='replace') or 'native bridge unavailable')
            connection.settimeout(None)
            if data == b'i':
                threading.Thread(target=send_input, args=(connection,), daemon=True).start()
            while True:
                kind, data = receive(stream.read)
                if kind == b'X' and len(data) == 1:
                    return data[0]
                if kind not in (b'O', b'R'):
                    raise OSError('unexpected native bridge response')
                output = sys.stdout.buffer if kind == b'O' else sys.stderr.buffer
                output.write(data)
                output.flush()


if __name__ == '__main__':
    try:
        if sys.argv[1:2] == ['--docker-fallback']:
            fallback(sys.argv[2:])
        sys.exit(main())
    except (OSError, KeyboardInterrupt) as error:
        print(f'docker: native session interrupted: {error}', file=sys.stderr)
        sys.exit(125)
