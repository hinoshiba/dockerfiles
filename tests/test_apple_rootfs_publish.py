"""Check which immutable image and tags the root-volume publisher extends."""
import copy
import json
import tempfile
from unittest.mock import patch
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from publish_apple_rootfs import (ARTIFACT, CANONICAL, DISK, INDEX, MANIFEST, SUBJECT, arm64,
                                  artifact_manifest, descriptor, encode, find_volume, qualified_tag,
                                  supplemented, validate_layout)


class PublishedVolumeTests(unittest.TestCase):
    def setUp(self):
        self.recipe = descriptor(b'recipe', '')['digest']
        self.source = descriptor(b'arm64', MANIFEST)
        self.attest = dict(descriptor(b'provenance', MANIFEST), platform={'os': 'unknown', 'architecture': 'unknown'})
        self.index = {'schemaVersion': 2, 'mediaType': INDEX, 'annotations': {'version': 'test'}, 'manifests': [
            dict(descriptor(b'amd64', MANIFEST), platform={'os': 'linux', 'architecture': 'amd64'}),
            dict(self.source, platform={'os': 'linux', 'architecture': 'arm64'}), self.attest]}

        self.canonical = descriptor(encode(self.index), INDEX)['digest']

    def test_publisher_preserves_platforms_provenance_and_source_identity(self):
        original = copy.deepcopy(self.index)
        source = arm64(self.index)
        self.assertEqual(source, self.source)
        artifact = artifact_manifest(source, descriptor(b'archive', DISK), {'logical': 512 * 1024**3, 'allocated': 1024**2}, self.recipe)
        self.assertEqual(artifact['subject'], self.source)
        self.assertEqual(artifact['config']['digest'], descriptor(b'{}', '')['digest'])
        self.assertEqual(artifact['layers'][0]['annotations']['org.opencontainers.image.title'], 'snapshot.tar.gz')
        digest = descriptor(b'prepared', MANIFEST)
        result = supplemented(self.index, source, digest, self.canonical)
        self.assertEqual(result['manifests'][:-1], original['manifests'])
        last = result['manifests'][-1]
        self.assertEqual(last['artifactType'], ARTIFACT)
        self.assertEqual(last['annotations'][SUBJECT], self.source['digest'])
        self.assertEqual(result['annotations'], dict(original['annotations'], **{CANONICAL: self.canonical}))
        self.assertEqual(supplemented(result, source, digest, self.canonical), result)
        self.assertEqual(self.index, original)

    def test_ambiguous_platform_and_wrong_geometry_are_rejected(self):
        self.index['manifests'].append(self.index['manifests'][1])
        with self.assertRaises(ValueError):
            arm64(self.index)
        with self.assertRaises(ValueError):
            artifact_manifest(self.source, descriptor(b'x', DISK), {'logical': 4096, 'allocated': 1024**2}, self.recipe)

    def test_bake_docker_hub_short_names_and_explicit_registries(self):
        self.assertEqual(qualified_tag('hinoshiba/workbench:latest'), 'docker.io/hinoshiba/workbench:latest')
        self.assertEqual(qualified_tag('127.0.0.1:5000/qa:latest'), '127.0.0.1:5000/qa:latest')

    def test_reuses_exact_subject_and_recipe_across_partial_tag_retries(self):
        layer = descriptor(b'archive', DISK)
        value = artifact_manifest(self.source, layer, {'logical': 512 * 1024**3, 'allocated': 1024**2}, self.recipe)
        volume = descriptor(encode(value), MANIFEST)
        final = encode(supplemented(self.index, self.source, volume, self.canonical))
        final_digest = descriptor(final, INDEX)['digest']
        tags = ['example.test/qa:latest', 'example.test/qa:weekly']
        existing = dict.fromkeys(tags, self.canonical)
        blobs = {volume['digest']: encode(value), final_digest: final}
        discoveries = []

        def registry(*args):
            ref = args[-1]
            if args[0] == 'discover':
                discoveries.append(ref)
                return encode({'digest': self.source['digest'], 'referrers': [dict(volume, artifactType=ARTIFACT)]})
            if args[:3] == ('manifest', 'fetch', '--descriptor'):
                return encode({'digest': existing[ref]})
            if args[:3] == ('blob', 'fetch', '--descriptor'):
                self.assertTrue(ref.endswith('@' + layer['digest']))
                return encode(layer)
            return blobs[ref.split('@')[1]]

        with patch('publish_apple_rootfs.oras', side_effect=registry):
            search = ('example.test/qa', tags, self.canonical, self.index, self.source)
            self.assertIsNone(find_volume(*search, 'different recipe'))
            self.assertEqual(find_volume(*search, self.recipe), volume)
            existing[tags[0]] = final_digest
            self.assertEqual(find_volume(*search, self.recipe), volume)
            self.assertEqual(len(discoveries), 2)
            with self.assertRaisesRegex(RuntimeError, 'canonical index'):
                find_volume(*search, 'different recipe')
            altered = copy.deepcopy(self.index)
            altered['annotations'] = {CANONICAL: self.canonical}
            unrelated = encode(altered)
            existing[tags[0]] = descriptor(unrelated, INDEX)['digest']
            blobs[existing[tags[0]]] = unrelated
            with self.assertRaisesRegex(RuntimeError, 'canonical index'):
                find_volume(*search, self.recipe)

    def test_sudo_input_must_have_the_exact_arm64_manifest_and_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            layout = Path(temporary)
            blobs = layout / 'blobs/sha256'
            blobs.mkdir(parents=True)
            for arch in ('arm64', 'amd64'):
                config = encode({'os': 'linux', 'architecture': arch})
                desc = descriptor(config, 'application/vnd.oci.image.config.v1+json')
                (blobs / desc['digest'][7:]).write_bytes(config)
                manifest = encode({'config': desc})
                subject = descriptor(manifest, MANIFEST)
                (blobs / subject['digest'][7:]).write_bytes(manifest)
                tag = dict(subject, annotations={'org.opencontainers.image.ref.name': 'source'})
                (layout / 'index.json').write_text(json.dumps({'manifests': [tag]}))
                if arch == 'arm64':
                    validate_layout(layout, subject)
                    with self.assertRaisesRegex(ValueError, 'source differs'):
                        validate_layout(layout, self.source)
                else:
                    with self.assertRaisesRegex(ValueError, 'not Linux arm64'):
                        validate_layout(layout, subject)
