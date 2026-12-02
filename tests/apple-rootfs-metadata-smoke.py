#!/usr/bin/env python3
"""Run on Linux as root (including CAP_SETFCAP) with Python 3, umoci, e2fsprogs, GNU tar and HTSlib bgzip (tabix).

    sudo python3 tests/apple-rootfs-metadata-smoke.py

Use a sparse-file-capable local TMPDIR. The tiny fixture exercises the production
512 GiB logical disk geometry. Only one sparse disk exists at a time. No disk is
mounted, and all fixture, archive and disk files are removed on exit.
"""
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile


PRODUCER = Path(__file__).resolve().parents[1] / 'scripts/build_apple_rootfs.py'
OCI = 'application/vnd.oci.image.'
USER_ID, GROUP_ID = 17421, 19873
PAYLOAD = b'Sparse EXT4 metadata fixture.\n'
ATTRIBUTE = b'preserve this xattr'
# Linux v2 file capability: effective + permitted CAP_NET_BIND_SERVICE.
CAPABILITY = struct.pack('<IIIII', 0x02000001, 1 << 10, 0, 0, 0)


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def add_blob(layout, content, media_type):
    checksum = digest(content)
    (layout / 'blobs/sha256' / checksum[7:]).write_bytes(content)
    return {'mediaType': OCI + media_type, 'digest': checksum, 'size': len(content)}


def encode(record):
    return json.dumps(record, separators=(',', ':')).encode()


def add_entry(layer, name, mode, *, kind=tarfile.REGTYPE, data=b'', link='', attributes=None):
    entry = tarfile.TarInfo('fixture' + ('/' + name if name else ''))
    entry.mode, entry.uid, entry.gid = mode, USER_ID, GROUP_ID
    entry.type, entry.size, entry.linkname = kind, len(data), link
    entry.pax_headers = {'SCHILY.xattr.' + key: value.decode('ascii')
                         for key, value in (attributes or {}).items()}
    layer.addfile(entry, io.BytesIO(data) if data else None)


def make_layout(layout):
    (layout / 'blobs/sha256').mkdir(parents=True)
    (layout / 'oci-layout').write_bytes(encode({'imageLayoutVersion': '1.0.0'}))
    descriptors, diff_ids = [], []
    for base in (True, False):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w', format=tarfile.PAX_FORMAT) as layer:
            if base:
                add_entry(layer, '', 0o755, kind=tarfile.DIRTYPE)
                add_entry(layer, 'program', 0o4751, data=PAYLOAD, attributes={'user.fixture': ATTRIBUTE})
                add_entry(layer, 'hard', 0o4751, kind=tarfile.LNKTYPE, link='fixture/program')
                add_entry(layer, 'symbolic', 0o777, kind=tarfile.SYMTYPE, link='program')
                add_entry(layer, 'capability', 0o755, data=b'inert fixture\n',
                          attributes={'security.capability': CAPABILITY})
                add_entry(layer, 'removed', 0o644, data=b'previous layer\n')
            else:
                add_entry(layer, '.wh.removed', 0)
        raw = buffer.getvalue()
        diff_ids.append(digest(raw))
        descriptors.append(add_blob(layout, gzip.compress(raw, mtime=0), 'layer.v1.tar+gzip'))
    config = add_blob(layout, encode({'architecture': 'arm64', 'os': 'linux',
                                      'rootfs': {'type': 'layers', 'diff_ids': diff_ids}}), 'config.v1+json')
    manifest = add_blob(layout, encode({'schemaVersion': 2, 'mediaType': OCI + 'manifest.v1+json',
                                        'config': config, 'layers': descriptors}), 'manifest.v1+json')
    manifest['annotations'] = {'org.opencontainers.image.ref.name': 'source'}
    (layout / 'index.json').write_bytes(encode({'schemaVersion': 2, 'manifests': [manifest]}))


def verify_disk(directory, disk):
    def debug(command):
        return subprocess.check_output(['debugfs', '-R', command, str(disk)], cwd=directory,
                                       env=dict(os.environ, LC_ALL='C'), text=True)

    report = subprocess.check_output(['dumpe2fs', str(disk)], text=True, env=dict(os.environ, LC_ALL='C'))
    group_headers = re.findall(r'^Group \d+:.*$', report, re.MULTILINE)
    assert len(group_headers) == 4096
    # A backing filesystem without hole punching retains the normal lazy-init path.
    if shutil.which('fallocate'):
        with tempfile.NamedTemporaryFile(dir=directory) as probe:
            probe.truncate(4096)
            punched = subprocess.run(['fallocate', '--punch-hole', '--length', '4096', probe.name], capture_output=True)
        if punched.returncode == 0:
            assert all('ITABLE_ZEROED' in group for group in group_headers), 'Uninitialized inode tables'
    assert re.search(r'^Inode count:\s+33554432$', report, re.MULTILINE)

    program = debug('stat /fixture/program')
    hard = debug('stat /fixture/hard')
    for status in (program, hard):
        assert re.search(r'Type:\s+regular\s+Mode:\s+04751\b', status), status
        assert re.search(rf'User:\s+{USER_ID}\s+Group:\s+{GROUP_ID}\b', status), status
        assert re.search(r'Links:\s+2\b', status), status
    assert re.search(r'Inode:\s+(\d+)', program)[1] == re.search(r'Inode:\s+(\d+)', hard)[1]
    assert 'Fast link dest: "program"' in debug('stat /fixture/symbolic')
    names = {line.split('/')[5] for line in debug('ls -p /fixture').splitlines() if line.startswith('/')}
    assert names == {'.', '..', 'program', 'hard', 'symbolic', 'capability'}, names
    debug('dump /fixture/program payload.bin')
    assert (directory / 'payload.bin').read_bytes() == PAYLOAD
    for filename, attribute, expected in (('program', 'user.fixture', ATTRIBUTE),
                                          ('capability', 'security.capability', CAPABILITY)):
        debug('ea_get -f attribute.bin /fixture/' + filename + ' ' + attribute)
        actual = (directory / 'attribute.bin').read_bytes()
        assert actual == expected, (attribute, actual.hex(), expected.hex())
        (directory / 'attribute.bin').unlink()


def main():
    if sys.platform != 'linux' or os.geteuid() != 0 or not __debug__:
        sys.exit('Use Linux root and Python with assertions enabled.')
    with tempfile.TemporaryDirectory(prefix='apple-rootfs-metadata-') as temporary:
        root = Path(temporary)
        layout, output = root / 'layout', root / 'output'
        make_layout(layout)
        output.mkdir(mode=0o700)
        os.chown(output, USER_ID, GROUP_ID)
        subprocess.run([sys.executable, str(PRODUCER), str(layout), str(output)], check=True, umask=0o077)
        for name in ('snapshot.tar.gz', 'geometry.json'):
            status = (output / name).stat()
            assert (status.st_uid, status.st_gid, status.st_mode & 0o777) == (USER_ID, GROUP_ID, 0o600)
        archive = output / 'snapshot.tar.gz'
        with archive.open('rb') as compressed:
            header = compressed.read(18)
            assert header[:4] == b'\x1f\x8b\x08\x04' and header[10:16] == b'\x06\x00BC\x02\x00'
        subprocess.run(['bgzip', '-t', str(archive)], check=True)
        geometry = json.loads((output / 'geometry.json').read_text())
        assert 0 < geometry['allocated'] < 2 * 1024**3, geometry
        # gzip.GzipFile consumes the concatenated BGZF members on Python 3.12.
        with gzip.open(archive, 'rb') as decoded, tarfile.open(fileobj=decoded, mode='r|') as sparse_tar:
            snapshot = sparse_tar.next()
            assert snapshot and snapshot.name == 'snapshot' and snapshot.isreg()
            assert snapshot.size == geometry['logical'] == 512 * 1024**3
            assert snapshot.sparse and 0 < sum(size for _, size in snapshot.sparse) < 2 * 1024**3
        assert subprocess.check_output(['tar', '-tzf', str(archive)], text=True).splitlines() == ['snapshot']
        subprocess.run(['tar', '-xzf', str(archive), '-C', str(root), 'snapshot'], check=True)
        disk = root / 'snapshot'
        assert disk.stat().st_size == geometry['logical']
        allocated = disk.stat().st_blocks * 512
        assert 0 < allocated < 2 * 1024**3, 'sparse disk lost its holes'
        verify_disk(root, disk)
        print(f'512 GiB logical, {allocated / 1024**2:.1f} MiB allocated after extraction.')
    print('EXT4 bytes, UID/GID, setuid, links, xattrs, capability and OCI whiteout verified.')


if __name__ == '__main__':
    main()
