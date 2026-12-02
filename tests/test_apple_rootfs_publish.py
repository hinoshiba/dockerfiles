"""Check which immutable image and tags the root-volume publisher extends."""
import base64
import copy
import gzip
import lzma
import json
import tempfile
from unittest.mock import patch
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from publish_apple_rootfs import (BGZF_DIGEST, FRAME_SIZES, XZ_ARTIFACT, XZ_DISK, XZ_MANIFEST, XZ_RECIPE, ARTIFACT, CANONICAL, DISK, INDEX, MANIFEST, SUBJECT, arm64,
                                  artifact_manifest, compact_recipe_digest, descriptor, encode, find_volume, qualified_tag,
                                  publish_volumes, supplemented, validate_layout)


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
                return encode({record['digest']: record for record in (layer, value['config'])}[ref.split('@')[1]])
            return blobs[ref.split('@')[1]]

        with patch('publish_apple_rootfs.oras', side_effect=registry):
            search = ('example.test/qa', tags, self.canonical, self.index, self.source)
            self.assertIsNone(find_volume(*search, 'different recipe'))
            self.assertEqual(find_volume(*search, self.recipe).bgzf, volume)
            existing[tags[0]] = final_digest
            self.assertEqual(find_volume(*search, self.recipe).bgzf, volume)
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

    def test_compact_preserves_raw_bytes_inline_manifest_and_verified_partial_retry(self):
        repository = 'example.test/ai'
        tags = [repository + ':latest', repository + ':week']
        existing = dict.fromkeys(tags, self.canonical)
        stored = {}
        blob_info = {}
        raw = b'sparse tar data' * 1024
        archive = gzip.compress(raw[:2000]) + gzip.compress(raw[2000:])
        empty = descriptor(b'{}', 'application/vnd.oci.empty.v1+json')
        blob_info[empty['digest']] = empty

        def registry(*args):
            if args[:2] in (('manifest', 'push'), ('blob', 'push')):
                content = Path(args[-1]).read_bytes()
                desc = descriptor(content, args[args.index('--media-type') + 1])
                stored[desc['digest']] = content
                if args[0] == 'blob':
                    blob_info[desc['digest']] = dict(desc, mediaType='application/octet-stream')
                return encode(desc)
            ref = args[-1]
            if args[:3] == ('manifest', 'fetch', '--descriptor'):
                return encode({'digest': existing[ref]})
            if args[:3] == ('blob', 'fetch', '--descriptor'):
                return encode(blob_info[ref.split('@')[1]])
            if args[:2] == ('manifest', 'fetch'):
                return stored[ref.split('@')[1]]
            self.fail(f'Unexpected registry request: {args}')

        def store_index(index):
            data = encode(index)
            key = descriptor(data, INDEX)['digest']
            stored[key] = data
            return key

        with tempfile.TemporaryDirectory() as tmp, patch('publish_apple_rootfs.oras', side_effect=registry):
            folder = Path(tmp)
            (folder / 'snapshot.tar.gz').write_bytes(archive)
            (folder / 'geometry.json').write_text(json.dumps({'logical': 512 * 1024**3, 'allocated': 1024**2}))
            volumes = publish_volumes(repository, self.source, self.recipe, folder, folder, compact=True)
            final = supplemented(self.index, self.source, volumes.bgzf, self.canonical, volumes.compact)
            self.assertEqual(final['manifests'][:-2], self.index['manifests'])
            bgzf, xz = final['manifests'][-2:]
            self.assertEqual([bgzf['artifactType'], xz['artifactType']], [ARTIFACT, XZ_ARTIFACT])
            self.assertEqual(bgzf['platform'], xz['platform'])
            self.assertEqual(bgzf['annotations'], xz['annotations'])
            self.assertEqual(base64.b64decode(xz['data'], validate=True), stored[xz['digest']])
            regular = json.loads(stored[bgzf['digest']])
            self.assertEqual(regular['annotations'][XZ_MANIFEST], xz['digest'])
            self.assertEqual(regular['layers'][0]['digest'], descriptor(archive, DISK)['digest'])
            compact = json.loads(stored[xz['digest']])
            layer, = compact['layers']
            self.assertEqual(regular['subject'], compact['subject'])
            self.assertEqual(regular['config'], compact['config'])
            self.assertEqual(layer['annotations'][BGZF_DIGEST], regular['layers'][0]['digest'])
            self.assertEqual(json.loads(layer['annotations'][FRAME_SIZES]), [layer['size']])
            self.assertEqual(lzma.decompress(stored[layer['digest']]), raw)

            final_key = store_index(final)
            def resume():
                return find_volume(repository, tags, self.canonical, self.index, self.source, self.recipe,
                                   allow_compact=True)
            for tag in tags:
                existing[tag] = final_key
                self.assertEqual(resume(), volumes)
            wrong = copy.deepcopy(final)
            wrong['manifests'][-1]['data'] = ''
            existing.update(dict.fromkeys(tags, store_index(wrong)))
            with self.assertRaisesRegex(RuntimeError, 'canonical index'):
                resume()
            wrong = copy.deepcopy(final)
            wrong['manifests'].append(wrong['manifests'][-1])
            existing.update(dict.fromkeys(tags, store_index(wrong)))
            with self.assertRaisesRegex(RuntimeError, 'canonical index'):
                resume()
            existing.update(dict.fromkeys(tags, final_key))
            blob_info[layer['digest']]['size'] += 1
            with self.assertRaisesRegex(RuntimeError, 'blob'):
                resume()

    def test_untouched_ai_tags_require_a_compact_referrer_with_the_current_encoder(self):
        tags = ['example.test/ai:latest', 'example.test/ai:week']
        geometry = {'logical': 2**30, 'allocated': 2**20}
        bgzf = descriptor(b'regular', DISK)
        xz = descriptor(b'x' * 64, XZ_DISK)
        regular = artifact_manifest(self.source, bgzf, geometry, self.recipe)
        compact = artifact_manifest(self.source, xz, geometry, self.recipe, bgzf_digest=bgzf['digest'], frame_sizes=[64])
        manifests = {}
        blobs = {d['digest']: d for d in (regular['config'], bgzf, xz)}
        refs = []

        def store(manifest):
            raw = encode(manifest)
            record = descriptor(raw, MANIFEST)
            manifests[record['digest']] = raw
            return dict(record, artifactType=manifest['artifactType'])

        def pair(encoder):
            representation = copy.deepcopy(compact)
            representation['annotations'][XZ_RECIPE] = encoder
            pointer = store(representation)
            volume = copy.deepcopy(regular)
            volume['annotations'][XZ_MANIFEST] = pointer['digest']
            return store(volume)

        def registry(*args):
            if args[0] == 'discover':
                return encode({'digest': self.source['digest'], 'referrers': refs})
            if args[:3] == ('manifest', 'fetch', '--descriptor'):
                return encode({'digest': self.canonical})
            key = args[-1].split('@')[1]
            if args[:3] == ('blob', 'fetch', '--descriptor'):
                return encode(blobs[key])
            return manifests[key]

        legacy = store(regular)
        stale = pair(descriptor(b'previous encoder', '')['digest'])
        current = pair(compact_recipe_digest())
        with patch('publish_apple_rootfs.oras', side_effect=registry):
            def search():
                return find_volume('example.test/ai', tags, self.canonical, self.index, self.source, self.recipe,
                                   allow_compact=True)
            for discovered in ([legacy], [stale], [legacy, stale]):
                refs[:] = discovered
                self.assertIsNone(search())
            for discovered in ([legacy, stale, current], [current, stale, legacy]):
                refs[:] = discovered
                self.assertEqual(search().bgzf['digest'], current['digest'])
                self.assertIsNotNone(search().compact)
            with patch('publish_apple_rootfs.compact_recipe_digest', return_value=descriptor(b'new policy', '')['digest']):
                self.assertIsNone(search())

    def test_compact_recipe_tracks_codec_source_only(self):
        with patch.object(Path, 'read_bytes', return_value=b'compression policy one'):
            first = compact_recipe_digest()
        with patch.object(Path, 'read_bytes', return_value=b'compression policy two'):
            self.assertNotEqual(first, compact_recipe_digest())

    def test_wrong_or_incomplete_compact_output_is_never_uploaded(self):
        source = b'original sparse tar data' * 100
        def encode_wrong(stream, destination):
            data = stream.read(len(source))
            encoded = lzma.compress(b'X' * len(data))
            destination.write(encoded)
            return [len(encoded)]

        def encode_prefix(stream, destination):
            encoded = lzma.compress(stream.read(1))
            destination.write(encoded)
            return [len(encoded)]

        for encoder, diagnostic in ((encode_wrong, 'differs'), (encode_prefix, 'entire BGZF')):
            with self.subTest(encoder=encoder.__name__), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                archive = folder / 'snapshot.tar.gz'
                archive.write_bytes(gzip.compress(source))
                (folder / 'geometry.json').write_text(json.dumps({'logical': 2**30, 'allocated': 2**20}))
                layer = descriptor(archive.read_bytes(), DISK)
                with patch('apple_rootfs_xz.encode', encoder), \
                        patch('publish_apple_rootfs.push_archive', return_value=layer) as upload, \
                        patch('publish_apple_rootfs.push_manifest') as push:
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        publish_volumes('example.test/ai', self.source, self.recipe, folder, folder, compact=True)
                upload.assert_called_once_with('example.test/ai', archive, DISK)
                push.assert_not_called()

    def test_compact_frame_count_must_fit_the_actual_root_geometry(self):
        with self.assertRaisesRegex(ValueError, 'number of XZ streams'):
            artifact_manifest(self.source, descriptor(b'x' * 64, XZ_DISK),
                              {'logical': 2**30, 'allocated': 2**20}, self.recipe,
                              bgzf_digest=descriptor(b'original', DISK)['digest'], frame_sizes=[32, 32])

    def test_selected_release_targets_use_dual_format_disks(self):
        from publish_apple_rootfs import publish_plan
        for names in (('workbench',), ('claude-codex',), ('workbench', 'claude-codex')):
            with self.subTest(names=names), patch('publish_apple_rootfs.publish') as publish:
                targets = {name: {'tags': [name + ':week']} for name in names}
                builds = {name: {'containerimage.digest': self.canonical} for name in names}
                publish_plan(targets, builds)
                self.assertEqual([call.args[:2] for call in publish.call_args_list],
                                 [([name + ':week'], self.canonical) for name in names])
                self.assertTrue(all(call.kwargs == {'compact': True} for call in publish.call_args_list))

    def test_compatibility_artifact_can_still_be_created_without_xz(self):
        layer = descriptor(b'bgzf', DISK)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'geometry.json').write_text(json.dumps({'logical': 2**30, 'allocated': 2**20}))
            with patch('publish_apple_rootfs.push_archive', return_value=layer) as upload, \
                    patch('publish_apple_rootfs.push_manifest', return_value=(self.source, None)) as manifest:
                volumes = publish_volumes('example.test/workbench', self.source, self.recipe, folder, folder,
                                          compact=False)
            upload.assert_called_once_with('example.test/workbench', folder / 'snapshot.tar.gz', DISK)
            manifest.assert_called_once()
            content = manifest.call_args.args[1]
            self.assertEqual(content['artifactType'], ARTIFACT)
            self.assertNotIn(XZ_MANIFEST, content['annotations'])
            self.assertIsNone(volumes.compact)
            self.assertFalse((folder / 'snapshot.tar.xz').exists())

    def test_legacy_workbench_release_can_finish_without_changing_its_original_index(self):
        layer = descriptor(b'bgzf', DISK)
        manifest = artifact_manifest(self.source, layer, {'logical': 2**30, 'allocated': 2**20}, self.recipe)
        regular = encode(manifest)
        volume = descriptor(regular, MANIFEST)
        final = encode(supplemented(self.index, self.source, volume, self.canonical))
        final_key = descriptor(final, INDEX)['digest']
        tags = ['example.test/workbench:latest', 'example.test/workbench:week']
        records = {record['digest']: record for record in (layer, manifest['config'])}
        def registry(*args):
            if args[:3] == ('manifest', 'fetch', '--descriptor'):
                return encode({'digest': final_key if args[-1] == tags[0] else self.canonical})
            key = args[-1].split('@')[1]
            if args[:3] == ('blob', 'fetch', '--descriptor'):
                return encode(records[key])
            return {final_key: final, volume['digest']: regular}[key]
        with patch('publish_apple_rootfs.oras', side_effect=registry):
            result = find_volume('example.test/ai', tags, self.canonical, self.index, self.source, self.recipe,
                                 allow_compact=True)
        self.assertEqual(result.bgzf, volume)
        self.assertIsNone(result.compact)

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
