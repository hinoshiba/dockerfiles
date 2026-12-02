#!/usr/bin/env python3
"""Prepare a sparse EXT4 disk from a verified, local OCI layout on Linux."""
import argparse
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile


def build(layout, output):
    if os.geteuid() != 0:
        raise ValueError('Run as root on Linux to preserve guest owners, modes, device nodes and xattrs')
    output.mkdir(exist_ok=True)
    owner = output.stat()
    with tempfile.TemporaryDirectory(prefix='apple-rootfs-') as temporary:
        staging = Path(temporary)
        bundle = staging / 'bundle'
        subprocess.run(['umoci', 'unpack', '--image', str(layout) + ':source', str(bundle)], check=True)
        snapshot = staging / 'snapshot'
        with snapshot.open('xb') as disk:
            disk.truncate(512 * 1024**3)
        # A successful hole punch on this new regular file lets mke2fs mark
        # inode tables zeroed, sparing each writable guest a background wipe.
        subprocess.run(['mke2fs', '-F', '-q', '-t', 'ext4', '-b', '4096', '-i', '16384', '-I', '256', '-m', '0', '-O', '^has_journal',
                        '-E', 'discard,lazy_itable_init=1,lazy_journal_init=1',
                        '-d', str(bundle / 'rootfs'), str(snapshot)], check=True)
        if not os.path.lexists(bundle / 'rootfs/lost+found'):
            subprocess.run(['debugfs', '-w', '-R', 'rmdir /lost+found', str(snapshot)], check=True)
        # The populated disk now owns all guest bytes. Relieve disk pressure
        # before the compressed archive and filesystem checker need space.
        shutil.rmtree(bundle)
        subprocess.run(['e2fsck', '-fn', str(snapshot)], check=True)
        stat = snapshot.stat()
        geometry = {'logical': stat.st_size, 'allocated': stat.st_blocks * 512}
        # GNU sparse PAX encodes holes as extents. Reading the whole logical
        # disk through a pipe would turn a 512 GiB sparse file into 512 GiB of IO.
        with (output / 'snapshot.tar.gz').open('xb') as archive:
            with subprocess.Popen(['tar', '--sparse', '--format=pax', '--sparse-version=1.0',
                                   '--pax-option=delete=atime,delete=ctime', '-C', str(staging),
                                   '-cf', '-', 'snapshot'], stdout=subprocess.PIPE) as tar:
                try:
                    # BGZF blocks let the client verify and inflate the sparse tar in parallel.
                    subprocess.run(['bgzip', '--binary', '-l', '4', '-@', '4', '-c'],
                                   stdin=tar.stdout, stdout=archive, check=True)
                finally:
                    tar.stdout.close()
                if tar.wait():
                    raise RuntimeError('Failed to serialize the EXT4 sparse disk')
            os.fchown(archive.fileno(), owner.st_uid, owner.st_gid)
        with (output / 'geometry.json').open('x') as info:
            info.write(json.dumps(geometry) + '\n')
            os.fchown(info.fileno(), owner.st_uid, owner.st_gid)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('layout', type=Path, help='OCI layout with an exact arm64 manifest tagged source')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    build(args.layout, args.output)
