"""Build the unpublished Workbench benchmark inventory without writing to a remote registry."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

parser = argparse.ArgumentParser()
parser.add_argument('checkout', type=Path)
parser.add_argument('directory', type=Path)
parser.add_argument('step', choices=('fetch', 'encode'))
opts = parser.parse_args()
directory = opts.directory.absolute()
blobs = directory / 'blobs'
blobs.mkdir(mode=0o700, exist_ok=True)
sys.path[:0] = [str(opts.checkout / 'scripts'), str(opts.checkout / 'tests')]
import publish_apple_rootfs as publisher
from cold_public_registry import PublicImage
from oci_registry import digest

pin = 'sha256:fd95d00aa6aad3de5dd4ebcee067e70a7d94a137e65a5cbb43e7601fd400b7c3'
release = 'hinoshiba/workbench:latest@' + pin
legacy_ref = 'localhost/workbench:bgzf'
compact_ref = 'localhost/workbench:xz'
legacy_path = directory / 'legacy-inventory.json'


def location(desc):
    return blobs / digest(desc['digest'])[7:]


def sha_file(path):
    checksum = hashlib.sha256()
    with path.open('rb') as source:
        while block := source.read(2**20):
            checksum.update(block)
    return 'sha256:' + checksum.hexdigest()


def fetch():
    public = PublicImage(opts.checkout, release)
    image = public.inventory(pin)
    if image['archive']['digest'] != 'sha256:c00b06cec21d77eae4c4b3386a6bc944a086942c0521464db07959e8e1780060':
        raise ValueError('The immutable release has a different compatibility disk')
    for field, endpoint in (('index', 'manifests'), ('manifest', 'manifests'), ('config', 'blobs'),
                            ('artifact', 'manifests'), ('empty', 'blobs'), ('archive', 'blobs')):
        desc = image[field]
        path = location(desc)
        if path.exists():
            if path.stat().st_size != desc['size'] or sha_file(path) != desc['digest']:
                raise ValueError('Invalid cached source descriptor')
            continue
        with tempfile.NamedTemporaryFile(dir=blobs) as pending:
            public.client.copy(endpoint, desc, pending, 4 * 2**30)
            pending.flush()
            os.link(pending.name, path)
    image['reference'] = legacy_ref
    legacy_path.write_text(json.dumps(image))
    print('Verified current public index, source manifest, config, original BGZF archive', flush=True)


def encode():
    legacy = json.loads(legacy_path.read_bytes())
    index = json.loads(location(legacy['index']).read_bytes())
    artifact = json.loads(location(legacy['artifact']).read_bytes())
    subject = publisher.arm64(index)
    recipe = artifact['annotations'][publisher.RECIPE]
    annotations = legacy['archive']['annotations']
    geometry = {key: int(annotations[publisher.GEOMETRY + key + '-bytes']) for key in ('logical', 'allocated')}
    output = directory / 'output'
    output.mkdir(exist_ok=True)
    (output / 'geometry.json').write_text(json.dumps(geometry))
    os.link(location(legacy['archive']), output / 'snapshot.tar.gz')

    def store_archive(repository, path, media_type):
        desc = dict(digest=sha_file(path), size=path.stat().st_size, mediaType=media_type)
        if not location(desc).exists():
            os.link(path, location(desc))
        return desc

    def store_manifest(repository, content, folder):
        data = publisher.encode(content)
        desc = publisher.descriptor(data, content['mediaType'])
        path = location(desc)
        with path.open('xb') as file:
            file.write(data)
        return desc, path

    start = time.monotonic()
    # Store exactly what the producer would upload in the benchmark's local registry.
    with patch.object(publisher, 'push_manifest', side_effect=store_manifest), \
            patch.object(publisher, 'push_archive', side_effect=store_archive):
        volumes = publisher.publish_volumes('unpublished', subject, recipe, directory, output, compact=True)
    changed = publisher.supplemented(index, subject, volumes.bgzf,
                                    index['annotations'][publisher.CANONICAL], volumes.compact)
    new_index, _ = store_manifest(None, changed, directory)
    compact = dict(legacy, reference=compact_ref, index=new_index,
                   artifact=changed['manifests'][-2], compactArtifact=changed['manifests'][-1],
                   compactArchive=json.loads(location(volumes.compact).read_bytes())['layers'][0])
    (directory / 'inventory.json').write_text(json.dumps({legacy_ref: legacy, compact_ref: compact}))
    (directory / 'frames.json').write_text(compact['compactArchive']['annotations'][publisher.FRAME_SIZES])
    for key in ('index', 'manifest', 'archive', 'compactArchive'):
        print(key, compact[key]['digest'], compact[key]['size'])
    print('encodeVerifySeconds', time.monotonic() - start)


if opts.step == 'fetch':
    fetch()
else:
    encode()
