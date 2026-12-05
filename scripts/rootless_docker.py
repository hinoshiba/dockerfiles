"""Recognize a bind source served directly by the current user's Linux dockerd."""
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys

PARENT_SOCKET = 'DOCKERFILES_ROOTLESS_DOCKER_SOCKET'
GUEST_SOCKET_PATHS = ('/var/run/docker.sock', '/run/docker.sock')


def daemon_socket(docker):
    inherited = os.environ.get(PARENT_SOCKET, '')
    if sys.platform != 'linux' or (not inherited and not os.getuid()):
        return ''
    context = os.environ.get('DOCKER_CONTEXT')
    endpoint = None if context else os.environ.get('DOCKER_HOST')
    if not endpoint and not inherited:
        directory = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
        try:
            if context in (None, '', 'default') and not (directory / 'docker.sock').is_socket():
                return ''
        except OSError:
            return ''
    if not endpoint:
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
    if path in GUEST_SOCKET_PATHS:
        if not os.path.isabs(inherited) or inherited in GUEST_SOCKET_PATHS:
            return ''
        return bound_daemon_socket(path, inherited=inherited)
    return bound_daemon_socket(path) if os.getuid() else ''


def mapped_root_uid(process):
    mappings = (process / 'uid_map').read_text().splitlines()
    first = mappings[0].split() if mappings else []
    if len(first) == 3 and first[0] == '0' and first[2] == '1':
        return int(first[1])
    return 0


def bound_daemon_socket(path, *, inherited=''):
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(0.5)
            connection.connect(path)
            credentials = struct.Struct('iII')
            pid, uid, _ = credentials.unpack(connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
            # The bind mount changes the guest filename, but the listener's
            # kernel address still identifies the original daemon-side socket.
            bound = connection.getpeername()
            if inherited:
                # dockerd lives outside the guest PID namespace. Its mapped
                # UID is guest root; verify our own namespace and the peer.
                if uid == 0 and bound == inherited and mapped_root_uid(Path('/proc/self')):
                    return inherited
                return ''
            if not pid or uid != os.getuid():
                return ''
            process = Path('/proc') / str(pid)
            if (process / 'comm').read_text().strip() != 'dockerd':
                return ''
            if mapped_root_uid(process) != uid:
                return ''
            return bound if isinstance(bound, str) and os.path.isabs(bound) else ''
    except OSError:
        return ''
