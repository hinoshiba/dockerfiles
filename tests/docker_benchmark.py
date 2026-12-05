"""Common host setup for the Docker Workbench benchmarks."""
import os
from pathlib import Path
import subprocess
import tempfile


REPO = Path(__file__).resolve().parents[1]


def output(command, **kwargs):
    return subprocess.check_output(command, text=True, **kwargs).strip()


def local_endpoint():
    context = os.environ.get('DOCKER_CONTEXT')
    endpoint = os.environ.get('DOCKER_HOST') if not context else None
    if not endpoint:
        endpoint = output(['docker', 'context', 'inspect', *([context] if context else []),
                           '--format', '{{.Endpoints.docker.Host}}'])
    if not endpoint.startswith('unix:///'):
        raise ValueError('This benchmark needs a local Docker daemon for host bind mounts')
    return endpoint


def snapshot(revision, destination):
    sha = output(['git', '-C', str(REPO), 'rev-parse', '--verify', revision + '^{commit}'])
    destination.mkdir()
    with tempfile.TemporaryFile() as archive:
        subprocess.run(['git', '-C', str(REPO), 'archive', sha], stdout=archive, check=True)
        archive.seek(0)
        subprocess.run(['tar', '-xf', '-', '-C', str(destination)], stdin=archive, check=True)
    return sha
