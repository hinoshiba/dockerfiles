#!/usr/bin/env python3
"""Measure a real public XZ disk in a new process and a new private cache."""
import argparse
import hashlib
import json
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('checkout', type=Path)
parser.add_argument('image', help='Official repository and tag pinned to a complete index digest')
options = parser.parse_args()
if sys.platform != 'darwin' or '@sha256:' not in options.image:
    parser.error('This benchmark requires macOS and an immutable index')
sys.path.insert(0, str(options.checkout.resolve() / 'scripts'))
import apple_rootfs as rootfs

revision = subprocess.check_output(['git', '-C', options.checkout, 'rev-parse', 'HEAD'], text=True).strip()
numbers = []
read_number = rootfs.sparse_number

def record_number(stream):
    value, size = read_number(stream)
    numbers.append(value)
    return value, size

with tempfile.TemporaryDirectory() as private:
    cache = Path(private)
    started = time.monotonic()
    delivery = rootfs.Delivery.for_image(options.image, cache)
    if delivery is None or delivery.layer['mediaType'] != rootfs.XZ_LAYER:
        raise RuntimeError('Expected an official prepared XZ disk')
    transfer = time.monotonic()
    with patch.object(rootfs, 'sparse_number', record_number):
        snapshot = delivery.template(cache)
    finished = time.monotonic()
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    info = snapshot.stat()
    if info.st_size != delivery.logical_size or info.st_mode & 0o777 != 0o400:
        raise RuntimeError('Invalid installed snapshot size or mode')
    count = numbers.pop(0)
    if len(numbers) != count * 2:
        raise RuntimeError('Incomplete sparse extent map')
    extents = list(zip(numbers[::2], numbers[1::2]))
    checksum = hashlib.sha256()
    with snapshot.open('rb') as source:
        for offset, length in extents:
            source.seek(offset)
            while length:
                data = source.read(min(1024**2, length))
                if not data:
                    raise RuntimeError('Truncated installed extent')
                checksum.update(data)
                length -= len(data)
    receipt = dict(revision=revision, image=options.image, archive=delivery.layer['digest'],
                   bytes=delivery.layer['size'], seconds=round(finished - started, 6),
                   templateSeconds=round(finished - transfer, 6), peakRSSBytes=rss,
                   mapSHA256=hashlib.sha256(json.dumps(extents).encode()).hexdigest(),
                   payloadSHA256=checksum.hexdigest(), extents=count)
    print(json.dumps(receipt))
