import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError

from cold_public_registry import PublicImage


REPO = Path(__file__).resolve().parents[1]
IMAGE = 'hinoshiba/claude-codex:weekly'


def raw(value):
    return json.dumps(value, indent=2).encode() + b'\n'


def descriptor(body):
    return dict(digest='sha256:' + hashlib.sha256(body).hexdigest(), size=len(body))


class PublicMetadataTests(unittest.TestCase):
    def setUp(self):
        self.gets = []
        self.failures = {}
        layer = descriptor(b'never requested')
        config = descriptor(b'{}')
        self.arm = raw(dict(config=config, layers=[layer]))
        arm = dict(descriptor(self.arm), platform=dict(os='linux', architecture='arm64'))
        artifact = raw(dict(subject=arm, config=config, layers=[layer]))
        supplement = dict(descriptor(artifact), artifactType='application/vnd.hinoshiba.apple-rootfs.v1',
                          annotations={'io.hinoshiba.apple-rootfs.subject': arm['digest']})
        self.index = raw(dict(mediaType='application/vnd.oci.image.index.v1+json', manifests=[arm, supplement]))
        self.pin = descriptor(self.index)['digest']
        self.bodies = {descriptor(item)['digest']: item for item in (self.index, self.arm, artifact)}
        self.bodies['weekly'] = self.index
        fixture = self

        class Registry(BaseHTTPRequestHandler):
            def do_GET(self):
                name = self.path.rsplit('/', 1)[1]
                fixture.gets.append(name)
                if name in fixture.failures:
                    self.send_error(fixture.failures[name])
                    return
                body = fixture.bodies[name]
                self.send_response(200)
                self.send_header('Docker-Content-Digest', descriptor(body)['digest'])
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Registry)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name) / 'verified'

    def source(self, *, pin=True, cache=True):
        ref = IMAGE + '@' + self.pin if pin else IMAGE
        source = PublicImage(REPO, ref, metadata_cache=self.cache if cache else None)
        source.client.prefix = f'http://127.0.0.1:{self.server.server_port}/v2/hinoshiba/claude-codex/'
        return source

    def test_two_complete_preflights_reuse_only_untimed_immutable_bytes(self):
        def preflight(cache):
            reader = self.source(cache=cache)
            inventory = reader.inventory()
            for _ in range(6):  # Before and after each of three real product invocations.
                self.assertEqual(reader.current_index(), (self.pin, self.index))
            return inventory

        expected = preflight(False)
        self.assertEqual(preflight(False), expected)
        self.assertEqual(len(self.gets), 18)
        self.gets.clear()
        self.assertEqual(preflight(True), expected)
        self.assertEqual(preflight(True), expected)
        self.assertCountEqual(self.gets, [digest for digest in self.bodies if digest != 'weekly'])

    def test_cached_index_and_child_are_rehashed_and_tampering_fails(self):
        self.source().inventory()
        for body in (self.index, self.arm):
            with self.subTest(digest=descriptor(body)['digest']):
                file, = self.cache.glob('*' + descriptor(body)['digest'][7:])
                self.assertEqual(file.read_bytes(), body)
                file.write_bytes(b'x' + body[1:])
                self.gets.clear()
                with self.assertRaisesRegex(ValueError, 'SHA-256'):
                    self.source().inventory()
                self.assertEqual(self.gets, [])
                file.write_bytes(body)

    def test_descriptor_size_and_private_regular_file_are_required(self):
        reader = self.source()
        reader.inventory()
        child = descriptor(self.arm)
        with self.assertRaisesRegex(ValueError, 'size'):
            reader.object_json('manifests', dict(child, size=child['size'] + 1))
        path, = self.cache.glob('*' + child['digest'][7:])
        other = path.with_name('fixture')
        path.rename(other)
        path.symlink_to(other)
        with self.assertRaises(OSError):
            reader.inventory()
        path.unlink()
        os.mkfifo(path)
        with self.assertRaisesRegex(ValueError, 'regular'):
            reader.inventory()
        self.cache.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'private'):
            self.source()

    def test_mutable_tags_still_observe_change_and_necessary_rate_limits_propagate(self):
        self.source().inventory()
        self.gets.clear()
        mutable = self.source(pin=False)
        self.assertIsNone(mutable.metadata)
        self.assertEqual(mutable.current_index(), (self.pin, self.index))
        newer = self.index + b'\n'
        self.bodies['weekly'] = newer
        self.assertEqual(mutable.current_index(), (descriptor(newer)['digest'], newer))
        self.failures['weekly'] = 429
        with self.assertRaises(HTTPError) as rejected:
            mutable.current_index()
        self.assertEqual(rejected.exception.code, 429)
        rejected.exception.close()
        self.assertEqual(self.gets, ['weekly'] * 3)
        self.failures[self.pin] = 429
        self.cache = self.cache.with_name('fresh')
        with self.assertRaises(HTTPError) as missing:
            self.source().inventory()
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertEqual(missing.exception.code, 429)
        missing.exception.close()
