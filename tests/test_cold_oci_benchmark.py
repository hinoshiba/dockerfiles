import hashlib
import importlib.util
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

spec = importlib.util.spec_from_file_location('cold_oci', Path(__file__).with_name('benchmark-cold-oci.py'))
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


class SourceRegistryTests(unittest.TestCase):
    def test_digest_verification_and_response_body_accounting(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory)
            def descriptor(body, media_type):
                digest = 'sha256:' + hashlib.sha256(body).hexdigest()
                benchmark.digest_path(store, digest).write_bytes(body)
                return {'digest': digest, 'size': len(body), 'mediaType': media_type}

            manifest = descriptor(b'fixture manifest', 'application/vnd.oci.image.manifest.v1+json')
            config = descriptor(b'config', 'application/vnd.oci.image.config.v1+json')
            layer = descriptor(b'sample layer', 'application/vnd.oci.image.layer.v1.tar+gzip')
            image = {'index': manifest, 'manifest': manifest, 'config': config, 'layers': [layer]}
            with benchmark.SourceRegistry({'fixture': image}, store) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    base = f'http://127.0.0.1:{server.server_port}/v2/{manifest["digest"][7:]}'
                    url = base + '/blobs/' + layer['digest']
                    with urlopen(Request(url, method='HEAD')) as response:
                        self.assertEqual(response.headers['Docker-Content-Digest'], layer['digest'])
                        self.assertEqual(response.read(), b'')
                    with urlopen(url) as response:
                        self.assertEqual(response.read(), b'sample layer')
                    with self.assertRaises(HTTPError) as error:
                        urlopen(base + '/blobs/sha256:' + '0' * 64)
                    self.assertEqual(error.exception.code, 404)
                finally:
                    server.shutdown()
                    thread.join()
                self.assertEqual(server.snapshot(), [('HEAD', layer['digest'], 0), ('GET', layer['digest'], 12)])
            benchmark.verify_blobs(store, [image])
            benchmark.digest_path(store, layer['digest']).write_bytes(b'wrong digest')
            with self.assertRaisesRegex(RuntimeError, 'digest mismatch'):
                benchmark.verify_blobs(store, [image])
