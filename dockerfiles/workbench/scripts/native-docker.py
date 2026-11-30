#!/usr/local/bin/python3
"""Guest client for a single opt-in Apple workbench session."""
import json
import os
import socket
import struct
import sys
import threading

SOCKET = '/run/dockerfiles-native.sock'
HEADER = struct.Struct('!cI')
CHUNK = 32768
MAX_INPUT = 16 * 1024 * 1024


def fallback():
    command = ('/usr/local/bin/docker-with-make-config.sh'
               if os.environ.get('DOCKERFILES_MAKE_DOCKER_CONFIG') else '/usr/bin/docker')
    os.execv(command, [command, *sys.argv[1:]])


def receive(stream):
    header = stream.read(HEADER.size)
    if len(header) != HEADER.size:
        raise OSError('native bridge disconnected')
    kind, size = HEADER.unpack(header)
    if size > CHUNK:
        raise OSError('invalid native bridge frame')
    data = stream.read(size)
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


def main():
    request = json.dumps(sys.argv[1:]).encode()
    if len(request) > CHUNK or (sys.stdin.isatty() and any(
            flag in sys.argv[2:] for flag in ('-i', '--interactive'))):
        fallback()
    with socket.socket(socket.AF_UNIX) as connection:
        try:
            connection.connect(SOCKET)
        except OSError:
            fallback()
        connection.sendall(HEADER.pack(b'Q', len(request)) + request)
        with connection.makefile('rb') as stream:
            kind, data = receive(stream)
            if kind == b'F':
                fallback()
            if kind != b'A':
                raise OSError(data.decode(errors='replace') or 'native bridge unavailable')
            if data == b'i':
                threading.Thread(target=send_input, args=(connection,), daemon=True).start()
            while True:
                kind, data = receive(stream)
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
