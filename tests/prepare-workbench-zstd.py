#!/usr/bin/env python3
"""Prepare equivalent local gzip and zstd Workbench publishers for the cold CLI benchmark."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from oci_registry import JSON_LIMIT, digest, validated_execution_config
from publish_apple_rootfs import INDEX, MANIFEST, arm64, descriptor, encode

LAYER = 'application/vnd.oci.image.layer.v1.tar+'
CHUNK = 1024 * 1024


def fingerprint(stream, copy_to=None):
    size = 0
    checksum = hashlib.sha256()
    for block in iter(lambda: stream.read(CHUNK), b''):
        size += len(block)
        checksum.update(block)
        if copy_to is not None:
            copy_to.write(block)
    return 'sha256:' + checksum.hexdigest(), size


def blob(cas, checksum):
    return cas / digest(checksum)[7:]


def json_bytes(path):
    if path.stat().st_size > JSON_LIMIT:
        raise ValueError('OCI metadata exceeds the supported size')
    return path.read_bytes()


def verified(source, entry):
    path = blob(source, entry['digest'])
    with path.open('rb') as stream:
        if fingerprint(stream) != (entry['digest'], entry['size']):
            raise ValueError('Source descriptor does not match local bytes')
    return path


def link_source(path, target):
    if target.exists():
        return
    # The loopback publisher reads the original bytes in place, even across
    # volumes. Source blobs must live through the benchmark.
    target.symlink_to(path.resolve(strict=True))


def write_document(cas, document):
    data = encode(document)
    entry = descriptor(data, document['mediaType'])
    target = blob(cas, entry['digest'])
    if not target.exists():
        target.write_bytes(data)
    return entry


def recompress(cas, source, expected):
    with tempfile.NamedTemporaryFile(dir=cas, delete=False) as output:
        partial = Path(output.name)
    try:
        with gzip.open(source, 'rb') as original, partial.open('wb') as destination:
            with subprocess.Popen(['zstd', '-q', '-3', '-T2', '-c'], stdin=subprocess.PIPE, stdout=destination) as encoder:
                with encoder.stdin as writer:
                    actual, size = fingerprint(original, writer)
                if encoder.wait():
                    raise RuntimeError('zstd encoding failed')
        if actual != expected:
            raise ValueError('Published gzip tar does not match its ordered config DiffID')
        with subprocess.Popen(['zstd', '-q', '-d', '-c', str(partial)], stdout=subprocess.PIPE) as decoder:
            recovered = fingerprint(decoder.stdout)
            if decoder.wait() or recovered != (expected, size):
                raise ValueError('Encoded zstd layer does not reproduce the published tar')
        with partial.open('rb') as stream:
            checksum, compressed = fingerprint(stream)
        target = blob(cas, checksum)
        if not target.exists():
            partial.rename(target)
        return {'mediaType': LAYER + 'zstd', 'size': compressed, 'digest': checksum}, size
    finally:
        partial.unlink(missing_ok=True)


def prepare(source, root, output):
    root_data = json_bytes(blob(source, root))
    if descriptor(root_data, INDEX)['digest'] != root:
        raise ValueError('Source index bytes disagree with the requested digest')
    gzip_manifest = arm64(json.loads(root_data))
    path = verified(source, gzip_manifest)
    manifest = json.loads(json_bytes(path))
    if manifest['mediaType'] != MANIFEST:
        raise ValueError('Expected an OCI image manifest')
    cas = output / 'blobs/sha256'
    cas.mkdir(parents=True)
    link_source(path, blob(cas, gzip_manifest['digest']))
    config_path = verified(source, manifest['config'])
    config = json.loads(json_bytes(config_path))
    validated_execution_config(config)
    if (config['os'], config['architecture'], config['rootfs']['type']) != ('linux', 'arm64', 'layers'):
        raise ValueError('Expected a Linux arm64 image with ordered layer DiffIDs')
    link_source(config_path, blob(cas, manifest['config']['digest']))
    layers, diffs = manifest['layers'], config['rootfs']['diff_ids']
    if not layers or len(layers) != len(diffs) or any(layer['mediaType'] != LAYER + 'gzip' for layer in layers):
        raise ValueError('Expected a gzip descriptor for every DiffID')
    converted, receipts = [], []
    for position, (layer, diff_id) in enumerate(zip(layers, diffs), 1):
        path = verified(source, layer)
        link_source(path, blob(cas, layer['digest']))
        alternate, size = recompress(cas, path, digest(diff_id))
        converted.append(alternate)
        receipts.append(dict(position=position, diffID=diff_id, tarBytes=size, gzip=layer, zstd=alternate))
    candidate = write_document(cas, dict(manifest, layers=converted))
    images = {}
    for codec, selected, encoded_layers in [('gzip', gzip_manifest, layers), ('zstd', candidate, converted)]:
        platform_entry = dict(selected, platform={'os': 'linux', 'architecture': 'arm64'})
        index = write_document(cas, dict(schemaVersion=2, mediaType=INDEX, manifests=[platform_entry]))
        reference = 'local/workbench:' + codec
        images[reference] = dict(reference=reference, index=index, manifest=selected,
                                 config=manifest['config'], layers=encoded_layers)
    (output / 'inventory.json').write_text(json.dumps(images, indent=2) + '\n')
    receipt = dict(publishedIndex=root, publishedManifest=gzip_manifest['digest'], config=manifest['config']['digest'],
                   zstdVersion=subprocess.check_output(['zstd', '--version'], text=True).strip(),
                   encoderArguments=['-3', '-T2'], layers=receipts)
    (output / 'encoding.json').write_text(json.dumps(receipt, indent=2) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-blobs', type=Path, required=True)
    parser.add_argument('--index', required=True, help='published SHA-256 index digest')
    parser.add_argument('--output', type=Path, required=True, help='new private publisher directory')
    args = parser.parse_args()
    args.output.mkdir(mode=0o700)
    try:
        prepare(args.source_blobs, args.index, args.output)
    except BaseException:
        shutil.rmtree(args.output)
        raise


if __name__ == '__main__':
    main()
