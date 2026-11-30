#!/usr/local/bin/python3
"""Guest client for an Apple workbench Docker bridge."""
import json
import os
from pathlib import Path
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


def fallback():
    command = ('/usr/local/bin/docker-with-make-config.sh'
               if os.environ.get('DOCKERFILES_MAKE_DOCKER_CONFIG') else '/usr/bin/docker')
    os.execv(command, [command, *sys.argv[1:]])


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
        config = Path.home() / '.docker/config.json'
        if config.exists():
            with config.open() as stream:
                settings = json.load(stream)
            for key, value in settings.items():
                if key.lower() == 'currentcontext' and value not in ('', 'default'):
                    return False
                if key.lower() in ('proxies', 'httpheaders') and value:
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
        sys.exit(main())
    except (OSError, KeyboardInterrupt) as error:
        print(f'docker: native session interrupted: {error}', file=sys.stderr)
        sys.exit(125)
