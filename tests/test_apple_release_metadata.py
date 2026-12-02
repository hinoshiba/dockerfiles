from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import apple_rootfs as roots
from oci_registry import CACHED_JSON_LIMIT, Registry


class Response(io.BytesIO):
    headers = {}


class ReleaseCacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = Path(folder.name)
        self.tag = 'hinoshiba/workbench:latest'
        self.bodies = {}
        self.requests = []
        self.logical = 4 * 1024**2
        self.layer = dict(roots.descriptor(b'disk', roots.LAYER), annotations={
            'org.opencontainers.image.title': 'snapshot.tar.gz',
            'io.hinoshiba.apple-rootfs.logical-bytes': str(self.logical),
            'io.hinoshiba.apple-rootfs.allocated-bytes': str(2 * 1024**2)})
        self.index_digest = self.publish('original')
        self.pin = self.tag + '@' + self.index_digest
        self.disk = self.cache / 'images' / self.layer['digest'][7:] / 'snapshot'
        self.disk.parent.mkdir(parents=True)
        block = bytearray(512)
        struct.pack_into('<II', block, 0, 64, self.logical // 1024)
        block[56:58] = b'\x53\xef'
        struct.pack_into('<I', block, 96, 0x40)
        with self.disk.open('wb') as out:
            out.truncate(self.logical)
            out.seek(1024)
            out.write(block)
        fake = patch.object(Registry, 'open', side_effect=self.fetch)
        fake.start()
        self.addCleanup(fake.stop)
        proxy = patch('apple_ai_packages.system_proxy', return_value=True)
        proxy.start()
        self.addCleanup(proxy.stop)

    def publish(self, command):
        def add(kind, payload, media):
            raw = json.dumps(payload, indent=2).encode() + b'\n'
            ref = roots.descriptor(raw, media)
            self.bodies[kind + '/' + ref['digest']] = raw
            return ref

        config = add('blobs', {'os': 'linux', 'architecture': 'arm64', 'config': {'Cmd': [command]}},
                     'application/vnd.oci.image.config.v1+json')
        self.config_key = config['digest']
        canonical = add('manifests', {'config': config}, roots.MANIFEST)
        supplement = add('manifests', {'config': roots.descriptor(b'{}', 'application/vnd.oci.empty.v1+json'),
                                       'schemaVersion': 2, 'mediaType': roots.MANIFEST,
                                       'artifactType': roots.TYPE, 'subject': canonical, 'layers': [self.layer]},
                         roots.MANIFEST)
        canonical.update(platform={'os': 'linux', 'architecture': 'arm64'})
        supplement.update(artifactType=roots.TYPE, annotations={roots.SUBJECT: canonical['digest']})
        index = add('manifests', {'schemaVersion': 2, 'mediaType': roots.INDEX,
                                  'manifests': [canonical, supplement]}, roots.INDEX)
        self.bodies['manifests/latest'] = self.bodies['manifests/' + index['digest']]
        return index['digest']

    def fetch(self, key):
        self.requests.append(key)
        return Response(self.bodies[key])

    def prime(self, ref):
        delivery = roots.Delivery.for_image(ref, self.cache)
        delivery.remember(ref, self.cache)
        self.assertEqual(len(self.requests), 4)
        self.requests.clear()
        return roots.reference_path(self.cache, ref)

    def test_mutable_index_is_revalidated_and_detects_moved_tag(self):
        self.prime(self.tag)
        current = roots.Delivery.for_image(self.tag, self.cache)
        self.assertEqual(current.config['config']['Cmd'], ['original'])
        self.assertEqual(self.requests, ['manifests/latest'])
        self.requests.clear()
        self.publish('updated')
        updated = roots.Delivery.for_image(self.tag, self.cache)
        self.assertEqual(updated.config['config']['Cmd'], ['updated'])
        self.assertEqual(len(self.requests), 4)

    def test_only_previous_mutable_public_reference_uses_direct_scoped_token(self):
        with patch.object(roots, 'public_index', side_effect=lambda registry: registry.tagged_index()) as scoped:
            self.prime(self.tag)
            scoped.assert_not_called()
            roots.Delivery.for_image(self.tag, self.cache)
            scoped.assert_called_once()
            scoped.reset_mock()
            self.requests.clear()
            self.prime(self.pin)
            roots.Delivery.for_image(self.pin, self.cache)
            scoped.assert_not_called()

    def test_pin_requires_usable_snapshot_and_all_authenticated_objects(self):
        record = self.prime(self.pin)
        saved = json.loads(record.read_bytes())
        saved['config'] = {'config': {'Cmd': ['legacy data']}}
        record.write_text(json.dumps(saved))
        restored = roots.Delivery.for_image(self.pin, self.cache)
        self.assertEqual(restored.config['config']['Cmd'], ['original'])
        self.assertEqual(self.requests, [])
        for broken in (None, 'different bytes', 'x' * (CACHED_JSON_LIMIT + 1)):
            with self.subTest(broken=broken and len(broken)):
                obj = dict(saved['metadata'])
                if broken is None:
                    obj.pop(self.config_key)
                else:
                    obj[self.config_key] = broken
                record.write_text(json.dumps(dict(saved, metadata=obj)))
                self.assertEqual(roots.Delivery.for_image(self.pin, self.cache).config['config']['Cmd'], ['original'])
                self.assertEqual(len(self.requests), 4)
                self.requests.clear()
        record.write_text(json.dumps(saved))
        self.disk.unlink()
        roots.Delivery.for_image(self.pin, self.cache)
        self.assertEqual(len(self.requests), 4)

    def test_http_denial_is_authoritative_and_corruption_cannot_enter_offline_fallback(self):
        record = self.prime(self.tag)
        for code in (401, 404):
            with patch.object(Registry, 'open', side_effect=HTTPError('', code, 'denied', {}, None)):
                with self.assertRaises(HTTPError):
                    roots.Delivery.for_image(self.tag, self.cache)
        with patch.object(Registry, 'open', side_effect=URLError('offline')):
            self.assertEqual(roots.Delivery.for_image(self.tag, self.cache).config['config']['Cmd'], ['original'])
            saved = json.loads(record.read_bytes())
            for missing in ('metadata', 'metadataIndex'):
                incomplete = {key: value for key, value in saved.items() if key != missing}
                record.write_text(json.dumps(incomplete))
                with self.assertRaises(URLError):
                    roots.Delivery.for_image(self.tag, self.cache)
            saved['metadata'][self.config_key] = '{}'
            record.write_text(json.dumps(saved))
            with self.assertRaises(URLError):
                roots.Delivery.for_image(self.tag, self.cache)

    def test_pin_reads_from_registry_when_template_ancestry_is_a_symlink(self):
        self.prime(self.pin)
        for directory in (self.disk.parent, self.disk.parent.parent):
            with self.subTest(directory=directory.name):
                other = directory.with_name(directory.name + '-real')
                directory.rename(other)
                directory.symlink_to(other, target_is_directory=True)
                try:
                    roots.Delivery.for_image(self.pin, self.cache)
                    self.assertEqual(len(self.requests), 4)
                    self.requests.clear()
                finally:
                    directory.unlink()
                    other.rename(directory)

    def test_concurrent_cold_config_and_legacy_reference_migrate_on_success(self):
        with ThreadPoolExecutor(2) as workers:
            release = roots.Delivery.resolve(self.pin, config_pool=workers)
            release.remember(self.pin, self.cache)
        record = roots.reference_path(self.cache, self.pin)
        complete = json.loads(record.read_bytes())
        self.assertEqual(len(complete['metadata']), 4)
        record.write_text(json.dumps({k: v for k, v in complete.items() if not k.startswith('metadata')}))
        self.requests.clear()
        resolved = roots.Delivery.for_image(self.pin, self.cache)
        self.assertEqual(len(self.requests), 4)
        self.assertNotIn('metadata', json.loads(record.read_bytes()))
        resolved.remember(self.pin, self.cache)
        self.requests.clear()
        roots.Delivery.for_image(self.pin, self.cache)
        self.assertEqual(self.requests, [])

    def test_moved_tag_without_a_supplement_clears_prior_record(self):
        record = self.prime(self.tag)
        self.bodies['manifests/latest'] = b'{"manifests":[]}'
        self.assertIsNone(roots.Delivery.for_image(self.tag, self.cache))
        self.assertFalse(record.exists())
        self.assertEqual(self.requests, ['manifests/latest'])

    def test_private_reference_symlink_and_unrelated_registry_get_no_shortcut(self):
        record = self.prime(self.pin)
        moved = record.with_suffix('.moved')
        record.rename(moved)
        record.symlink_to(moved)
        roots.Delivery.for_image(self.pin, self.cache)
        self.assertEqual(len(self.requests), 4)
        self.requests.clear()
        local = self.pin.replace('hinoshiba/', '127.0.0.1:5000/')
        self.prime(local)
        roots.Delivery.for_image(local, self.cache)
        self.assertEqual(len(self.requests), 4)
