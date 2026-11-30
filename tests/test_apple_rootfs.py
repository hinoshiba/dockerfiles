import io
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import apple_rootfs as rootfs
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

    def test_process_arguments_and_dns_domain_are_preserved(self):
        delivery = rootfs.Delivery(None, {}, 0, 0, {'config': {'Entrypoint': ['/init', '--flag'], 'Cmd': ['default']}})
        runtime = Mock()
        runtime.call.return_value.stdout = '{"dns":{"domain":"dev.example"}}'
        self.assertEqual(delivery.network_domain(runtime), 'dev.example')
        args = []
        self.assertEqual(delivery.guest_command(args, [], 'x')[2:], ['x', '/init', '--flag', 'default'])
        self.assertEqual(args, ['--entrypoint', '/usr/local/bin/python3'])
        args = ['--entrypoint', '/bin/bash']
        self.assertEqual(delivery.guest_command(args, ['-c', 'x'], '')[2:], ['', '/bin/bash', '-c', 'x'])
        runtime.call.return_value.stdout = '{"dns":{"domain":"invalid domain"}}'
        with self.assertRaises(ValueError):
            delivery.network_domain(runtime)
        delivery.config['config']['User'] = '123'
        with self.assertRaises(ValueError):
            delivery.network_domain(runtime)


class RegistryTests(unittest.TestCase):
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
