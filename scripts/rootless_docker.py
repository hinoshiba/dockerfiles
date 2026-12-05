"""Recognize a bind source served directly by the current user's Linux dockerd."""
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys


def daemon_socket(docker):
    if sys.platform != 'linux' or not os.getuid():
        return ''
    context = os.environ.get('DOCKER_CONTEXT')
    endpoint = None if context else os.environ.get('DOCKER_HOST')
    if not endpoint:
        directory = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
        try:
            if context in (None, '', 'default') and not (directory / 'docker.sock').is_socket():
                return ''
        except OSError:
            return ''
        # Docker Desktop and SSH contexts can select a daemon outside the
        # client filesystem. A context URI alone is insufficient proof.
        selection = [context] if context else []
        try:
            result = subprocess.run([docker, 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}', *selection],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return ''
        if result.returncode:
            return ''
        endpoint = result.stdout.strip()
    if not endpoint.startswith('unix:///'):
        return ''
    path = endpoint[len('unix://'):]
    if path in ('/var/run/docker.sock', '/run/docker.sock'):
        return ''
    return bound_daemon_socket(path)


def bound_daemon_socket(path):
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(0.5)
            connection.connect(path)
            credentials = struct.Struct('iII')
            pid, uid, _ = credentials.unpack(connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
            if not pid or uid != os.getuid():
                return ''
            process = Path('/proc') / str(pid)
            if (process / 'comm').read_text().strip() != 'dockerd':
                return ''
            mappings = (process / 'uid_map').read_text().splitlines()
            if not mappings or mappings[0].split() != ['0', str(uid), '1']:
                return ''
            # getpeername returns the address bound by dockerd, including
            # when the client reached it through a differently named symlink.
            bound = connection.getpeername()
            return bound if isinstance(bound, str) and os.path.isabs(bound) else ''
    except OSError:
        return ''
