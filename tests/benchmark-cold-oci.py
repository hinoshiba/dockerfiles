"""Measure Apple arm64 fetch and EXT4 unpack through a private, read-only OCI source."""
import argparse
import collections
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time


def digest_path(directory, digest):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError(f'Expected an OCI sha256 digest, got {digest!r}')
    return directory / digest[7:]


def image_inventory(ref, source):
    record = json.loads(subprocess.check_output(['container', 'image', 'inspect', ref]))[0]
    root = record['configuration']['descriptor']
    index = json.loads(digest_path(source, root['digest']).read_bytes())
    if 'manifests' in index:
        variants = {item['digest'] for item in record['variants'] if item['platform']['os'] == 'linux'
                    and item['platform']['architecture'] == 'arm64'}
        manifests = [item for item in index['manifests'] if item['digest'] in variants]
        if len(manifests) != 1:
            raise ValueError(f'{ref} requires exactly one installed linux/arm64 manifest')
        selected = manifests[0]
    else:
        selected = root
    manifest = json.loads(digest_path(source, selected['digest']).read_bytes())
    return {'reference': ref, 'index': root, 'manifest': selected, 'config': manifest['config'], 'layers': manifest['layers']}


def objects(image):
    for role in ('index', 'manifest', 'config'):
        yield image[role]
    yield from image['layers']


class SourceRegistry(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, images, source):
        self.routes = {}
        for image in images.values():
            self.add_image(image, source, image['index']['digest'][7:])
        self.events = []
        self.lock = threading.Lock()
        super().__init__(('127.0.0.1', 0), BlobHandler)

    def add_image(self, image, source, repository, tag=None):
        for desc in objects(image):
            resource = 'manifests' if desc in (image['index'], image['manifest']) else 'blobs'
            path = digest_path(source, desc['digest'])
            if path.stat().st_size != desc['size']:
                raise ValueError(f'Unexpected source size for {desc["digest"]}')
            self.routes[f'/v2/{repository}/{resource}/{desc["digest"]}'] = (desc, path)
        if tag is not None:
            self.routes[f'/v2/{repository}/manifests/{tag}'] = (image['index'], digest_path(source, image['index']['digest']))

    def send_body(self, handler, desc, path):
        with path.open('rb') as content:
            return handler.connection.sendfile(content)

    def record(self, method, digest, size, started):
        with self.lock:
            self.events.append((method, digest, size))

    def snapshot(self):
        with self.lock:
            return list(self.events)


class BlobHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self.transfer(False)

    def do_GET(self):
        self.transfer(True)

    def transfer(self, body):
        if self.path == '/v2/':
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        entry = self.server.routes.get(self.path)
        if not entry:
            self.send_error(404)
            return
        started = time.monotonic()
        desc, path = entry
        self.send_response(200)
        self.send_header('Docker-Content-Digest', desc['digest'])
        self.send_header('Content-Type', desc['mediaType'])
        self.send_header('Content-Length', str(desc['size']))
        self.end_headers()
        size = 0
        if body:
            size = self.server.send_body(self, desc, path)
        self.server.record(self.command, desc['digest'], size, started)


def verify_blobs(directory, images):
    descriptors = {desc['digest']: desc['size'] for image in images for desc in objects(image)}
    for digest, size in descriptors.items():
        path = digest_path(directory, digest)
        if path.stat().st_size != size:
            raise RuntimeError(f'Destination size mismatch for {digest}')
        checksum = hashlib.sha256()
        with path.open('rb') as blob:
            for block in iter(lambda: blob.read(2**20), b''):
                checksum.update(block)
        if checksum.hexdigest() != digest[7:]:
            raise RuntimeError(f'Destination digest mismatch for {digest}')


def require_space(destination, minimum_bytes):
    if shutil.disk_usage(destination).free < minimum_bytes:
        raise RuntimeError(f'Available disk space fell below {minimum_bytes / 2**30:g} GiB')


def fetch(binary, destination, ref, minimum_bytes):
    require_space(destination, minimum_bytes)
    # Unpacker may stage decompressed zstd layers in the process temp directory.
    temporary = destination / 'tmp'
    temporary.mkdir(exist_ok=True)
    with tempfile.TemporaryFile(mode='w+b') as errors:
        with subprocess.Popen([str(binary), str(destination), ref], stdout=subprocess.PIPE, stderr=errors,
                              env=dict(os.environ, TMPDIR=str(temporary))) as proc:
            try:
                while proc.poll() is None:
                    require_space(destination, minimum_bytes)
                    time.sleep(0.25)
                if proc.returncode:
                    errors.seek(0)
                    raise RuntimeError(errors.read().decode(errors='replace')[:2000])
                return json.load(proc.stdout)
            finally:
                if proc.poll() is None:
                    proc.kill()


def measure(registry, pair, images, args):
    condition, *refs = pair
    measurements = []
    with tempfile.TemporaryDirectory(prefix='cold-oci-', dir=args.scratch) as directory:
        destination = Path(directory)
        present = set()
        for ref in refs:
            digest = images[ref]['index']['digest']
            remote = f'127.0.0.1:{registry.server_port}/{digest[7:]}@{digest}'
            before = len(registry.snapshot())
            timings = fetch(args.binary, destination, remote, args.min_free_gib * 2**30)
            del timings['reference']
            events = registry.snapshot()[before:]
            requested = {digest for method, digest, _ in events if method == 'GET'}
            needed = {desc['digest'] for desc in objects(images[ref])}
            if (needed - present) - requested:
                raise RuntimeError('A fresh destination acquired blobs outside the measured source')
            present.update(needed)
            received = sum(size for _, _, size in events)
            methods = collections.Counter(method for method, _, _ in events)
            measurements.append({'image': ref, **timings, 'responseBodyBytes': received, 'requests': dict(methods)})
            print(f'{condition} {ref}: {received:,} bytes; fetch {timings["fetchSeconds"]:.3f}s, '
                  f'unpack {timings["unpackSeconds"]:.3f}s', flush=True)
        verify_blobs(destination / 'images/content/blobs/sha256', [images[ref] for ref in refs])
    return {'condition': condition, 'images': measurements}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pair', nargs=3, metavar=('CONDITION', 'WORKBENCH', 'AI'), action='append', required=True)
    parser.add_argument('--binary', type=Path, required=True, help='built tests/cold-oci ColdOCI executable')
    parser.add_argument('--source-blobs', type=Path, default=Path.home() / 'Library/Application Support/com.apple.container/content/blobs/sha256')
    parser.add_argument('--scratch', type=Path, help='parent directory for fresh destination stores')
    parser.add_argument('--trials', type=int, default=3)
    parser.add_argument('--min-free-gib', type=float, default=6)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.trials < 1 or args.min_free_gib < 0 or len({pair[0] for pair in args.pair}) != len(args.pair):
        parser.error('supply positive trials, nonnegative free space and distinct condition names')
    refs = dict.fromkeys(ref for pair in args.pair for ref in pair[1:])
    images = {ref: image_inventory(ref, args.source_blobs) for ref in refs}
    results = {'platform': 'linux/arm64', 'containerization': '0.33.3',
               'macOS': platform.mac_ver()[0], 'architecture': platform.machine(),
               'appleCLI': subprocess.check_output(['container', '--version'], text=True).strip(),
               'images': images, 'trials': []}
    with SourceRegistry(images, args.source_blobs) as registry, contextlib.ExitStack() as cleanup:
        thread = threading.Thread(target=registry.serve_forever)
        thread.start()
        cleanup.callback(thread.join)
        cleanup.callback(registry.shutdown)
        for trial in range(args.trials):
            for pair in (args.pair if trial % 2 == 0 else reversed(args.pair)):
                result = measure(registry, pair, images, args)
                results['trials'].append({'trial': trial + 1, **result})
                args.output.write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    main()
