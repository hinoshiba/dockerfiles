import base64
from concurrent.futures import Future, ThreadPoolExecutor
import copy
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import struct
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import apple_rootfs as rootfs
import apple_guest_network as network
from oci_registry import Registry


def sparse_tar(path, *, name='snapshot', extents=((1000, 2), (8192, 2)), size=65536, extra=False):
    # Both GNU tar and BSD tar use a PAX extended header and a newline-delimited
    # offset map padded to a block boundary before the data.
    offsets = [str(len(extents))]
    for offset, length in extents:
        offsets.extend((str(offset), str(length)))
    block = ('\n'.join(offsets) + '\n').encode().ljust(512, b'\0')
    data = block + b'x' * sum(length for _, length in extents)
    member = tarfile.TarInfo('GNUSparseFile.0/' + name)
    member.size = len(data)
    member.pax_headers = {'GNU.sparse.major': '1', 'GNU.sparse.minor': '0',
                          'GNU.sparse.name': name, 'GNU.sparse.realsize': str(size)}
    with tarfile.open(path, 'w:gz', format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(member, io.BytesIO(data))
        if extra:
            archive.addfile(tarfile.TarInfo('another'))


class SparseFilesystemTests(unittest.TestCase):
    def test_exact_sparse_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / 'archive', Path(tmp) / 'disk'
            sparse_tar(source)
            rootfs.unpack_snapshot(source, target, 65536, 4)
            self.assertEqual(target.stat().st_size, 65536)
            data = target.read_bytes()
            self.assertEqual(data[998:1004], b'\0\0xx\0\0')
            self.assertEqual(data[8191:8196], b'\0xx\0\0')

    def test_disk_has_its_final_sparse_size_before_reading_extent_data(self):
        logical = 256 * 1024**2
        extent = 4096
        with tempfile.TemporaryDirectory() as directory:
            archive, target = Path(directory) / 'archive', Path(directory) / 'snapshot'
            sparse_tar(archive, size=logical, extents=((extent, extent), (logical - extent, extent)))
            with gzip.open(archive, 'rb') as source:
                stream = Mock(wraps=source)
                observed_sizes = []

                def read(length):
                    if length == extent:
                        observed_sizes.append(target.stat().st_size)
                    return source.read(length)

                stream.read.side_effect = read
                rootfs.unpack_from_stream(stream, target, logical, 2 * extent)
            self.assertEqual(observed_sizes, [logical, logical])
            with target.open('rb') as disk:
                disk.seek(logical - extent - 1)
                self.assertEqual(disk.read(2), b'\0x')

    def test_untrusted_names_members_geometry_and_extents_are_rejected(self):
        cases = [dict(name='../escape'), dict(extra=True), dict(size=2048),
                 dict(extents=((2000, 1), (1999, 1))), dict(extents=((65536, 1),)), dict(extents=((1000, 5),))]
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                source, target = Path(tmp) / 'archive', Path(tmp) / 'disk'
                sparse_tar(source, **case)
                with self.assertRaises(ValueError):
                    rootfs.unpack_snapshot(source, target, 65536, 4)
                self.assertFalse((Path(tmp) / 'escape').exists())

    def test_ext4_capacity_must_match_the_sparse_file_descriptor(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'disk'
            data = bytearray(65536)
            base = 1024
            struct.pack_into('<II', data, base, 5, 16)
            struct.pack_into('<I', data, base + 24, 2)
            struct.pack_into('<H', data, base + 56, 0xef53)
            struct.pack_into('<I', data, base + 96, 0x40)
            target.write_bytes(data)
            delivery = rootfs.Delivery(None, {}, len(data), 4096, {})
            delivery.check_snapshot(target)
            struct.pack_into('<I', data, base + 4, 32)
            target.write_bytes(data)
            with self.assertRaisesRegex(ValueError, 'geometry'):
                delivery.check_snapshot(target)

    def test_link_is_rejected(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                source, target = Path(tmp) / 'archive', Path(tmp) / 'disk'
                with tarfile.open(source, 'w:gz') as archive:
                    member = tarfile.TarInfo('snapshot')
                    member.type, member.linkname = kind, '/etc/passwd'
                    archive.addfile(member)
                with self.assertRaises(ValueError):
                    rootfs.unpack_snapshot(source, target, 65536, 4)
                self.assertFalse(target.exists())

    def test_existing_user_template_skips_the_native_download_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            layer = rootfs.descriptor(b'archive', rootfs.LAYER)
            snapshot = cache / 'images' / layer['digest'][7:] / 'snapshot'
            snapshot.parent.mkdir(parents=True)
            snapshot.touch()
            delivery = rootfs.Delivery(Mock(), layer, 65536, 4, {})
            start_init = Mock()
            with patch.object(delivery, 'check_snapshot') as validate:
                self.assertEqual(delivery.template(cache, on_download=start_init), snapshot)
            validate.assert_called_once_with(snapshot)
            start_init.assert_not_called()
            delivery.registry.stream.assert_not_called()

    def test_disk_response_opens_during_guest_setup_and_closes_on_malformed_async_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            archive = cache / 'archive'
            sparse_tar(archive)
            data = archive.read_bytes()
            opened, configured = threading.Event(), threading.Event()
            for invalid in (True, False):
                with self.subTest(invalid=invalid):
                    opened.clear()
                    configured.clear()
                    registry = Registry('hinoshiba/claude-codex:latest')
                    config = Future()
                    delivery = rootfs.Delivery(registry, rootfs.descriptor(data, rootfs.LAYER), 65536, 4, config)
                    response = io.BytesIO(data)

                    def open_response(resource):
                        opened.set()
                        self.assertTrue(configured.wait(3))
                        return response

                    def configure():
                        self.assertTrue(opened.wait(3))
                        if invalid:
                            config.set_exception(KeyError('config'))
                        else:
                            config.set_result({'os': 'linux'})
                        configured.set()
                        self.assertEqual(delivery.config, {'os': 'linux'})

                    with patch.object(registry, 'open', side_effect=open_response) as get, patch.object(delivery, 'check_snapshot'):
                        if invalid:
                            with self.assertRaisesRegex(ValueError, 'Malformed canonical'):
                                delivery.template(cache, configure, overlap_open=True)
                            self.assertFalse(list(cache.rglob('snapshot')))
                        else:
                            result = delivery.template(cache, configure, overlap_open=True)
                            self.assertEqual(result.read_bytes()[1000:1002], b'xx')
                        get.assert_called_once()
                        self.assertTrue(response.closed)
                        self.assertFalse(list(cache.rglob('partial-*')))

    def test_invalid_or_truncated_compressed_bytes_never_publish_a_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            archive = base / 'archive'
            sparse_tar(archive)
            raw = archive.read_bytes()
            registry = Registry('hinoshiba/workbench:latest')
            for incoming in (raw, raw[:-10]):
                with self.subTest(length=len(incoming)):
                    layer = rootfs.descriptor(raw + b'X', rootfs.LAYER)
                    layer['size'] = len(raw)
                    delivery = rootfs.Delivery(registry, layer, 65536, 4, {})
                    with patch.object(registry, 'open', return_value=io.BytesIO(incoming)):
                        with self.assertRaises((ValueError, EOFError)):
                            delivery.template(base)
                    self.assertFalse(list(base.rglob('snapshot')))
                    self.assertFalse(list(base.rglob('partial-*')))

    def test_only_explicit_readonly_virtiofs_masks_override_network_files(self):
        host = Path('/etc/hosts')
        delivery = rootfs.Delivery(None, {}, 0, 0, {'config': {'Entrypoint': ['/init']}})
        self.assertEqual(delivery.guest_command([], ['run'], '', {host: host})[3], str(host))
        self.assertEqual(delivery.guest_command([], ['run'], '', {})[3], '')
        line = '102 48 0:77 /file /etc/hosts ro,relatime - virtiofs files rw\n'
        with patch('builtins.open', return_value=io.StringIO(line)):
            self.assertEqual(network.masked_network_files('/etc/hosts'), {'hosts'})
        for bad in ('', line.replace('ro,relatime', 'rw,relatime'), line.replace('virtiofs', 'ext4')):
            with self.subTest(mount=bad), patch('builtins.open', return_value=io.StringIO(bad)):
                with self.assertRaises(RuntimeError):
                    network.masked_network_files('/etc/hosts')
        self.assertFalse(network.masked_network_files(''))

    def test_only_generated_gateway_resolver_opts_into_short_dns_retries(self):
        marker = 'DOCKERFILES_AI_DEFAULT_RESOLVER'
        command = ['/init', '--flag']
        for direct, mask, overrides, expected in [
            ('1', set(), {}, '1'), ('1', {'hosts'}, {}, '1'), ('1', {'resolv.conf'}, {}, None),
            ('1', {'hosts', 'resolv.conf'}, {}, None), ('', set(), {}, None),
            ('1', set(), {'RES_OPTIONS': ''}, None), ('1', set(), {'RES_OPTIONS': 'rotate timeout:3'}, None),
            ('1', set(), {'LOCALDOMAIN': ''}, None), ('1', set(), {'LOCALDOMAIN': 'example.test'}, None),
        ]:
            files = {'hosts': 'localhost', 'resolv.conf': 'gateway'}
            environment = {marker: '1', 'DOCKERFILES_AI_DIRECT_SEEDS': direct, **overrides}
            with self.subTest(direct=direct, mask=mask, overrides=overrides), \
                    patch.dict(network.os.environ, environment, clear=True), \
                    patch.object(network, 'network_files', return_value=files), \
                    patch.object(network, 'masked_network_files', return_value=mask), \
                    patch.object(network, 'configure') as configure, patch.object(network.os, 'execvpe') as execute:
                network.start('', '', command)
                binary, argv, passed_env = execute.call_args.args
                self.assertEqual((binary, argv), (command[0], command))
                self.assertEqual(passed_env.get(marker), expected)
                for name, value in overrides.items():
                    self.assertEqual(passed_env[name], value)
                if files:
                    configure.assert_called_once_with(files)
                else:
                    configure.assert_not_called()

    def test_process_arguments_and_dns_domain_are_preserved(self):
        delivery = rootfs.Delivery(None, {}, 0, 0, {'config': {'Entrypoint': ['/init', '--flag'], 'Cmd': ['default']}})
        runtime = Mock()
        runtime.call.return_value.stdout = '{"dns":{"domain":"dev.example"}}'
        self.assertEqual(delivery.network_domain(runtime), 'dev.example')
        args = []
        self.assertEqual(delivery.guest_command(args, [], 'x')[2:], ['x', '', '/init', '--flag', 'default'])
        self.assertEqual(args, ['--entrypoint', '/usr/local/bin/python3'])
        args = ['--entrypoint', '/bin/bash']
        self.assertEqual(delivery.guest_command(args, ['-c', 'x'], '')[2:], ['', '', '/bin/bash', '-c', 'x'])
        runtime.call.return_value.stdout = '{"dns":{"domain":"invalid domain"}}'
        with self.assertRaises(ValueError):
            delivery.network_domain(runtime)
        delivery.config['config']['User'] = '123'
        with self.assertRaises(ValueError):
            delivery.network_domain(runtime)


class CompactReleaseTests(unittest.TestCase):
    def setUp(self):
        self.logical = 512 * 1024**3
        self.allocated = 2 * 1024**2
        self.canonical = rootfs.descriptor(b'arm64', rootfs.MANIFEST)
        self.legacy = rootfs.descriptor(b'old disk', rootfs.LAYER)
        self.layer = dict(rootfs.descriptor(b'x' * 64, rootfs.XZ_LAYER), annotations={
            'org.opencontainers.image.title': 'snapshot.tar.xz',
            'io.hinoshiba.apple-rootfs.logical-bytes': str(self.logical),
            'io.hinoshiba.apple-rootfs.allocated-bytes': str(self.allocated),
            rootfs.XZ_FRAMES: '[64]', rootfs.BGZF_DIGEST: self.legacy['digest']})
        self.manifest = {'mediaType': rootfs.MANIFEST, 'artifactType': rootfs.XZ_TYPE, 'schemaVersion': 2,
                         'config': rootfs.descriptor(b'{}', 'application/vnd.oci.empty.v1+json'),
                         'subject': self.canonical, 'layers': [self.layer]}

    def entry(self, value):
        data = rootfs.encoded(value)
        return dict(rootfs.descriptor(data, rootfs.MANIFEST), data=base64.b64encode(data).decode(),
                    artifactType=rootfs.XZ_TYPE, annotations={rootfs.SUBJECT: self.canonical['digest']})

    def select(self, entries, expected):
        return rootfs.compact_layer({'manifests': entries}, self.canonical, self.legacy,
                                    expected, self.logical, self.allocated)

    def test_only_verified_inline_manifest_bound_to_both_release_objects_is_accepted(self):
        entry = self.entry(self.manifest)
        self.assertEqual(self.select([entry], entry['digest']), self.layer)
        self.assertIsNone(self.select([], None))
        sibling = dict(entry, annotations={rootfs.SUBJECT: self.legacy['digest']})
        self.assertIsNone(self.select([sibling], None))
        self.assertEqual(self.select([entry, sibling], entry['digest']), self.layer)
        for entries, expected in (([], entry['digest']), ([entry], None), ([entry, entry], entry['digest']),
                                  ([dict(entry, data=entry['data'].swapcase())], entry['digest'])):
            with self.assertRaises(ValueError):
                self.select(entries, expected)
        for field, wrong in ((rootfs.XZ_FRAMES, '[32]'), (rootfs.BGZF_DIGEST, self.canonical['digest']),
                             ('io.hinoshiba.apple-rootfs.allocated-bytes', '4096')):
            manifest = copy.deepcopy(self.manifest)
            manifest['layers'][0]['annotations'][field] = wrong
            entry = self.entry(manifest)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.select([entry], entry['digest'])

    def test_python_without_optional_xz_support_selects_the_compatibility_disk(self):
        entry = self.entry(self.manifest)
        with patch.dict(sys.modules, {'apple_rootfs_xz': None}):
            self.assertIsNone(self.select([entry], entry['digest']))

    def test_a_verified_legacy_template_can_be_reused_without_an_xz_download(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            saved = cache / 'images' / self.legacy['digest'][7:] / 'snapshot'
            saved.parent.mkdir(parents=True)
            saved.touch()
            delivery = rootfs.Delivery(None, self.layer, self.logical, self.allocated, {})
            delivery.legacy_layer = self.legacy
            with patch.object(rootfs.Delivery, 'resolve', return_value=delivery):
                selected = rootfs.Delivery.for_image('hinoshiba/claude-codex:latest', cache)
                self.assertEqual(selected.layer, self.legacy)
                regular = saved.parent.with_name('redirected')
                saved.parent.rename(regular)
                saved.parent.symlink_to(regular, target_is_directory=True)
                delivery.layer = self.layer
                selected = rootfs.Delivery.for_image('hinoshiba/claude-codex:latest', cache)
                self.assertEqual(selected.layer, self.layer)


class CacheTests(unittest.TestCase):
    def test_failed_release_update_preserves_prior_offline_template(self):
        image = 'hinoshiba/workbench:latest'
        original = rootfs.Delivery(None, rootfs.descriptor(b'old', rootfs.LAYER), 8192, 4096, {})
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            template = cache / 'images' / original.layer['digest'][7:] / 'snapshot'
            template.parent.mkdir(parents=True)
            template.touch()
            original.remember(image, cache)
            new = rootfs.Delivery(None, rootfs.descriptor(b'new', rootfs.LAYER), 8192, 4096, {})
            with patch.object(rootfs.Delivery, 'resolve', return_value=new):
                self.assertIs(rootfs.Delivery.for_image(image, cache), new)
            with patch.object(rootfs.Delivery, 'resolve', side_effect=URLError('offline')):
                self.assertEqual(rootfs.Delivery.for_image(image, cache).layer, original.layer)
                template.unlink()
                with self.assertRaises(URLError):
                    rootfs.Delivery.for_image(image, cache)
            with patch.object(rootfs.Delivery, 'resolve', side_effect=HTTPError('x', 403, 'denied', {}, None)):
                with self.assertRaises(HTTPError):
                    rootfs.Delivery.for_image(image, cache)

    def test_reaping_is_endpoint_local_and_skips_active_spawners(self):
        runtime = Mock()
        status = runtime.call.return_value
        status.stdout = json.dumps({'appRoot': '/private/a', 'status': 'running'})
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            leases = rootfs.lease_directory(runtime, cache)
            leases.mkdir(parents=True)
            a = leases / (rootfs.PREFIX + '1' * 32)
            b = leases / (rootfs.PREFIX + '2' * 32)
            b.touch()
            status.stdout = json.dumps({'paths': {'appRoot': '/private/b'}, 'status': 'running'})
            other = rootfs.lease_directory(runtime, cache)
            other.mkdir(parents=True)
            (other / a.name).touch()
            status.stdout = json.dumps({'paths': {'appRoot': '/private/a/'}, 'status': 'running'})
            with a.open('wb') as starting, patch.object(rootfs, 'delete_lease') as delete:
                fcntl.flock(starting, fcntl.LOCK_EX)
                rootfs.reap(runtime, cache)
            delete.assert_called_once_with(runtime, b)

    def test_targeted_and_global_image_cleanup_preserve_live_leases(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            snapshots = []
            for name in ('workbench', 'claude-codex'):
                layer = rootfs.descriptor(name.encode(), rootfs.LAYER)
                delivery = rootfs.Delivery(None, layer, 8192, 4096, {})
                snapshot = cache / 'images' / layer['digest'][7:] / 'snapshot'
                snapshot.parent.mkdir(parents=True)
                snapshot.touch()
                snapshots.append(snapshot)
                delivery.remember('hinoshiba/' + name + ':latest', cache)
            lease = cache / 'leases' / 'example'
            lease.parent.mkdir()
            lease.touch()
            rootfs.reclaim(cache, 'hinoshiba/workbench')
            self.assertFalse(snapshots[0].exists())
            self.assertTrue(snapshots[1].exists())
            rootfs.reclaim(cache, all_images=True)
            self.assertFalse(snapshots[1].exists())
            self.assertTrue(lease.exists())

    def test_launch_collection_skips_active_acquisition_and_explicit_cleanup_waits(self):
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=1) as pool:
            cache = Path(tmp)
            orphan = cache / 'images' / ('a' * 64) / 'snapshot'
            orphan.parent.mkdir(parents=True)
            orphan.touch()
            cleaning = threading.Event()

            def explicit_cleanup():
                cleaning.set()
                rootfs.reclaim(cache, all_images=True)

            with rootfs.cache_lock(cache):
                pool.submit(rootfs.reclaim, cache, wait=False).result(timeout=2)
                self.assertTrue(orphan.exists())
                requested = pool.submit(explicit_cleanup)
                self.assertTrue(cleaning.wait(timeout=2))
                self.assertFalse(requested.done())
            requested.result(timeout=2)
            self.assertFalse(orphan.exists())
            orphan.parent.mkdir()
            orphan.touch()
            rootfs.reclaim(cache, wait=False)
            self.assertFalse(orphan.exists())

    def test_damaged_reference_keeps_other_launches_and_explicit_cleanup_usable(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            layer = rootfs.descriptor(b'old', rootfs.LAYER)
            delivery = rootfs.Delivery(None, layer, 8192, 4096, {})
            image = 'hinoshiba/workbench:old'
            delivery.remember(image, cache)
            reference = rootfs.reference_path(cache, image)
            disk = cache / 'images' / layer['digest'][7:] / 'snapshot'
            disk.parent.mkdir(parents=True)
            disk.touch()
            reference.write_bytes(b'{"layer":')
            rootfs.reclaim(cache)
            rootfs.reclaim(cache, 'hinoshiba/claude-codex:latest')
            self.assertTrue(disk.is_file())
            self.assertTrue(reference.is_file())
            delivery.remember(image, cache)
            rootfs.reclaim(cache)
            self.assertTrue(disk.is_file())
            reference.write_bytes(b'incomplete')
            rootfs.reclaim(cache, all_images=True)
            self.assertFalse(reference.exists())
            self.assertFalse(disk.exists())

    def test_nonregular_reference_can_be_removed_without_reading_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            references = cache / 'references'
            references.mkdir()
            record = references / ('b' * 64)
            os.mkfifo(record, 0o600)
            rootfs.reclaim(cache)
            self.assertTrue(record.is_fifo())
            rootfs.reclaim(cache, all_images=True)
            self.assertFalse(record.exists())

    def test_cleanup_stays_inside_the_cache_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / 'cache'
            cache.mkdir(mode=0o700)
            elsewhere = Path(tmp) / 'elsewhere'
            elsewhere.mkdir()
            owned = elsewhere / ('a' * 64)
            owned.mkdir()
            (cache / 'images').symlink_to(elsewhere)
            references = cache / 'references'
            references.mkdir()
            rootfs.reclaim(cache)
            rootfs.reclaim(cache, all_images=True)
            self.assertTrue(owned.is_dir())
            (cache / 'images').unlink()
            references.rename(cache / 'saved-references')
            references.symlink_to(elsewhere)
            rootfs.reclaim(cache, all_images=True)
            self.assertTrue(owned.is_dir())

    def test_unowned_or_unlabeled_volume_is_never_deleted(self):
        runtime = Mock()
        name = rootfs.PREFIX + '3' * 32
        record = {'configuration': {'name': name, 'format': 'ext4', 'labels': {}}}
        runtime.call.return_value.returncode = 0
        runtime.call.return_value.stdout = json.dumps([record])
        with self.assertRaises(ValueError):
            rootfs.delete_lease(runtime, Path(name))
        runtime.call.assert_called_once_with(['volume', 'inspect', name], capture=True, check=False)



class RegistryTests(unittest.TestCase):
    def test_cold_disk_metadata_is_ready_before_the_canonical_config(self):
        image = rootfs.descriptor(b'linux manifest', rootfs.MANIFEST)
        image['platform'] = {'architecture': 'arm64', 'os': 'linux'}
        supplemental = dict(rootfs.descriptor(b'root manifest', rootfs.MANIFEST), artifactType=rootfs.TYPE,
                            annotations={rootfs.SUBJECT: image['digest']})
        index = dict(schemaVersion=2, mediaType=rootfs.INDEX, manifests=[image, supplemental])
        layer = dict(rootfs.descriptor(b'bgzf', rootfs.LAYER), annotations={
            'org.opencontainers.image.title': 'snapshot.tar.gz',
            'io.hinoshiba.apple-rootfs.logical-bytes': str(4 * 1024**2),
            'io.hinoshiba.apple-rootfs.allocated-bytes': str(2 * 1024**2)})
        manifest = dict(schemaVersion=2, mediaType=rootfs.MANIFEST, artifactType=rootfs.TYPE, layers=[layer],
                        subject=image, config=rootfs.descriptor(b'{}', 'application/vnd.oci.empty.v1+json'))
        config = rootfs.descriptor(b'config', 'application/vnd.oci.image.config.v1+json')
        reading, allow_config = threading.Event(), threading.Event()

        def get(kind, desc):
            if desc == image:
                reading.set()
                self.assertTrue(allow_config.wait(3))
                return {'config': config}
            if kind == 'blobs' and desc == config:
                return {'os': 'linux', 'architecture': 'arm64'}
            self.assertEqual(desc, supplemental)
            self.assertTrue(reading.wait(3))
            return manifest

        with patch.object(Registry, 'tagged_index', return_value=index), patch.object(Registry, 'json', side_effect=get), \
                ThreadPoolExecutor(2) as pool:
            try:
                disk = rootfs.Delivery.resolve('hinoshiba/claude-codex:latest', config_pool=pool)
                self.assertEqual(disk.layer, layer)
            finally:
                allow_config.set()
            self.assertEqual(disk.config['architecture'], 'arm64')

    def test_digest_pinned_tag_requests_and_verifies_the_immutable_index(self):
        content = b'{"schemaVersion":2}'
        pinned = rootfs.descriptor(content, rootfs.INDEX)['digest']
        for suffix in ('@' + pinned, ':weekly@' + pinned):
            registry = Registry('127.0.0.1:1234/project/ai' + suffix)
            response = io.BytesIO(content)
            response.headers = {}
            with patch.object(registry, 'open', return_value=response) as request:
                self.assertEqual(registry.tagged_index(), {'schemaVersion': 2})
            request.assert_called_once_with('manifests/' + pinned)
            self.assertEqual(registry.repository, 'project/ai')
            moved = io.BytesIO(b'{}')
            moved.headers = {}
            with patch.object(registry, 'open', return_value=moved), self.assertRaises(ValueError):
                registry.tagged_index()
        for reference in ('project/ai:weekly@sha256:123', 'project/ai:bad:tag@' + pinned):
            with self.assertRaises(ValueError):
                Registry(reference)

    def test_descriptor_size_and_sha_are_checked(self):
        registry = Registry('127.0.0.1:1234/project/workbench:verified')
        self.assertEqual(registry.prefix, 'http://127.0.0.1:1234/v2/project/workbench/')
        desc = rootfs.descriptor(b'abc', 'test')
        for data in (b'ab', b'xbc', b'abcd'):
            with self.subTest(data=data), patch.object(registry, 'open', return_value=io.BytesIO(data)):
                with self.assertRaises(ValueError):
                    registry.copy('blobs', desc, io.BytesIO(), 100)
        with patch.object(registry, 'open', return_value=io.BytesIO(b'abc')):
            out = io.BytesIO()
            registry.copy('blobs', desc, out, 100)
            self.assertEqual(out.getvalue(), b'abc')

    def test_native_ai_capabilities_are_read_lazily_from_the_verified_arm64_manifest(self):
        verified = {'schemaVersion': 2, 'mediaType': rootfs.INDEX,
                    'manifests': [{'mediaType': rootfs.MANIFEST, 'digest': 'sha256:' + '1' * 64, 'size': 123,
                                   'platform': {'os': 'linux', 'architecture': 'arm64'}}]}
        registry = Mock()
        registry.metadata = {'index': json.dumps(verified)}
        native = rootfs.NativeAI.from_index(registry, verified)
        self.assertEqual(native.index, 'sha256:' + hashlib.sha256(registry.metadata['index'].encode()).hexdigest())
        registry.json.assert_not_called()
        descriptor = {'digest': 'sha256:' + '2' * 64, 'size': 42, 'mediaType': 'application/vnd.oci.image.config.v1+json'}
        registry.json.side_effect = [{'schemaVersion': 2, 'mediaType': rootfs.MANIFEST, 'config': descriptor}, {'os': 'linux', 'architecture': 'amd64', 'config': {}}]
        with self.assertRaisesRegex(ValueError, 'platform'):
            _ = native.config
        self.assertEqual([call.args for call in registry.json.call_args_list],
                         [('manifests', verified['manifests'][0]), ('blobs', descriptor)])
        with self.assertRaises(ValueError):
            rootfs.NativeAI.from_index(registry, dict(verified, manifests=verified['manifests'] * 2))
        self.assertIsNone(rootfs.NativeAI.from_index(registry, dict(verified, manifests=[{'artifactType': rootfs.XZ_TYPE}])))

    def test_only_index_bound_matching_subject_is_accepted(self):
        original = rootfs.descriptor(b'original', rootfs.MANIFEST)
        candidate = dict(rootfs.descriptor(b'artifact', rootfs.MANIFEST), artifactType=rootfs.TYPE,
                         annotations={rootfs.SUBJECT: original['digest']})
        selected = dict(original, platform={'architecture': 'arm64', 'os': 'linux'})
        with patch.object(Registry, 'tagged_index', return_value={'manifests': [selected]}):
            self.assertIsNone(rootfs.Delivery.resolve('example/workbench:latest'))
        with patch.object(Registry, 'tagged_index', return_value={'schemaVersion': 2, 'mediaType': rootfs.INDEX, 'manifests': [selected, candidate]}):
            with patch.object(Registry, 'json', return_value={'mediaType': rootfs.MANIFEST, 'schemaVersion': 2,
                              'artifactType': rootfs.TYPE, 'subject': candidate, 'config': rootfs.descriptor(b'{}', 'application/vnd.oci.empty.v1+json'), 'layers': [{}]}):
                with self.assertRaises(ValueError):
                    rootfs.Delivery.resolve('example/workbench:latest')


if __name__ == '__main__':
    unittest.main()
