#!/usr/bin/env python3
"""Attach an optional Apple root volume to the exact OCI index produced by Bake."""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile


INDEX = 'application/vnd.oci.image.index.v1+json'
MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
ARTIFACT = 'application/vnd.hinoshiba.apple-rootfs.v1'
DISK = ARTIFACT + '.ext4.tar+gzip'
SUBJECT = 'io.hinoshiba.apple-rootfs.subject'
GEOMETRY = 'io.hinoshiba.apple-rootfs.'
RECIPE = GEOMETRY + 'recipe'
CANONICAL = GEOMETRY + 'source-index'


def encode(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode()


def descriptor(data, media_type):
    return {'mediaType': media_type, 'digest': 'sha256:' + hashlib.sha256(data).hexdigest(), 'size': len(data)}


def arm64(index):
    if index['mediaType'] != INDEX:
        raise ValueError('Expected a multi-platform OCI image index')
    candidates = [m for m in index['manifests'] if m.get('platform', {}).get('os') == 'linux'
                  and m['platform'].get('architecture') == 'arm64' and m['mediaType'] == MANIFEST]
    if len(candidates) != 1:
        raise ValueError('Expected exactly one canonical Linux arm64 image')
    return {field: candidates[0][field] for field in ('digest', 'mediaType', 'size')}


def artifact_manifest(subject, layer, geometry, recipe):
    logical, allocated = geometry['logical'], geometry['allocated']
    if type(logical) is not int or type(allocated) is not int:
        raise ValueError('Expected integer EXT4 geometry')
    if not (1024**2 <= allocated <= 16 * 1024**3 and allocated <= logical <= 1024**4):
        raise ValueError('EXT4 geometry exceeds the supported client bounds')
    if (layer['mediaType'] != DISK or not re.fullmatch(r'sha256:[0-9a-f]{64}', layer['digest'])
            or type(layer['size']) is not int or not 0 < layer['size'] <= 4 * 1024**3):
        raise ValueError('Invalid compressed EXT4 layer')
    layer = dict(layer, annotations={'org.opencontainers.image.title': 'snapshot.tar.gz',
                                    GEOMETRY + 'logical-bytes': str(logical),
                                    GEOMETRY + 'allocated-bytes': str(allocated)})
    return {'schemaVersion': 2, 'mediaType': MANIFEST, 'artifactType': ARTIFACT,
            'subject': subject, 'annotations': {RECIPE: recipe}, 'config': descriptor(b'{}', 'application/vnd.oci.empty.v1+json'), 'layers': [layer]}


def supplemented(index, subject, artifact, canonical):
    disk = dict(artifact, artifactType=ARTIFACT, platform={'os': 'unknown', 'architecture': 'unknown'},
                annotations={SUBJECT: subject['digest']})
    retained = [m for m in index['manifests'] if not (m.get('artifactType') == ARTIFACT and
                m.get('annotations', {}).get(SUBJECT) == subject['digest'])]
    return dict(index, manifests=[*retained, disk], annotations={**index.get('annotations', {}), CANONICAL: canonical})


def oras(*args):
    # A plaintext registry is permitted only on loopback, for offline verification.
    local = ['--plain-http'] if any(str(arg).startswith('127.0.0.1:') for arg in args) else []
    return subprocess.check_output(['oras', *map(str, args), *local])


def push_manifest(repository, content, folder):
    data = encode(content)
    desc = descriptor(data, content['mediaType'])
    path = folder / (desc['digest'][7:] + '.json')
    path.write_bytes(data)
    received = json.loads(oras('manifest', 'push', '--descriptor', '--media-type', desc['mediaType'],
                               repository + '@' + desc['digest'], path))
    if any(received[key] != value for key, value in desc.items()):
        raise RuntimeError('Registry returned a different manifest descriptor')
    return desc, path


def qualified_tag(tag):
    registry = tag.split('/', 1)[0]
    if '.' in registry or ':' in registry or registry == 'localhost':
        return tag
    return 'docker.io/' + tag


def recipe_digest():
    builder = Path(__file__).with_name('build_apple_rootfs.py')
    config = Path('/etc/mke2fs.conf')
    material = {'builder': hashlib.sha256(builder.read_bytes()).hexdigest(),
                'mke2fsConfig': hashlib.sha256(config.read_bytes()).hexdigest() if config.exists() else None}
    for command in (['umoci', '--version'], ['mke2fs', '-V'], ['tar', '--version'], ['bgzip', '--version']):
        material[command[0]] = subprocess.check_output(command, stderr=subprocess.STDOUT,
                                                     env=dict(os.environ, LC_ALL='C')).decode().strip()
    return 'sha256:' + hashlib.sha256(encode(material)).hexdigest()


def validate_layout(layout, subject):
    source, = [item for item in json.loads((layout / 'index.json').read_bytes())['manifests']
               if item.get('annotations', {}).get('org.opencontainers.image.ref.name') == 'source']
    if any(source.get(key) != value for key, value in subject.items()):
        raise ValueError('The local OCI source differs from the selected arm64 manifest')

    def read_blob(record):
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', record['digest']):
            raise ValueError('Invalid OCI blob digest')
        data = (layout / 'blobs/sha256' / record['digest'][7:]).read_bytes()
        if descriptor(data, record['mediaType']) != {k: record[k] for k in ('digest', 'size', 'mediaType')}:
            raise ValueError('Local OCI manifest or configuration does not match its digest')
        return json.loads(data)

    config = read_blob(read_blob(subject)['config'])
    if (config.get('os'), config.get('architecture')) != ('linux', 'arm64'):
        raise ValueError('Selected OCI configuration is not Linux arm64')


def fetch_manifest(repository, digest):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('Invalid registry manifest digest')
    data = oras('manifest', 'fetch', repository + '@' + digest)
    if descriptor(data, MANIFEST)['digest'] != digest:
        raise RuntimeError('The downloaded manifest differs from its requested digest')
    return data


def reusable_volume(repository, digest, subject, recipe):
    data = fetch_manifest(repository, digest)
    value = json.loads(data)
    if (value.get('artifactType') != ARTIFACT or value.get('subject') != subject
            or value.get('annotations', {}).get(RECIPE) != recipe):
        return None
    layer, = value['layers']
    annotations = layer['annotations']
    geometry = {k: int(annotations[GEOMETRY + k + '-bytes']) for k in ('logical', 'allocated')}
    expected = artifact_manifest(subject, {k: layer[k] for k in ('mediaType', 'digest', 'size')}, geometry, recipe)
    if value != expected:
        raise ValueError('A matching root-volume artifact has unexpected metadata')
    available = json.loads(oras('blob', 'fetch', '--descriptor', repository + '@' + layer['digest']))
    if any(available.get(k) != layer[k] for k in ('digest', 'size')):
        raise RuntimeError('The registry does not contain the expected root volume blob')
    return descriptor(data, MANIFEST)


def find_volume(repository, tags, canonical, index, subject, recipe):
    # A successful tag from a partial publication identifies the exact artifact
    # to continue with, including when the registry returns multiple referrers.
    changed = {json.loads(oras('manifest', 'fetch', '--descriptor', tag))['digest'] for tag in tags} - {canonical}
    if changed:
        if len(changed) != 1:
            raise RuntimeError('Release tags no longer refer to the same Bake publication')
        current = fetch_manifest(repository, next(iter(changed)))
        value = json.loads(current)
        if value.get('annotations', {}).get(CANONICAL) != canonical:
            raise RuntimeError('Release tag changed since the canonical Bake publication')
        matches = [item for item in value.get('manifests', []) if item.get('artifactType') == ARTIFACT and
                   item.get('annotations', {}).get(SUBJECT) == subject['digest']]
        if len(matches) == 1:
            volume = reusable_volume(repository, matches[0]['digest'], subject, recipe)
            if volume and current == encode(supplemented(index, subject, volume, canonical)):
                return volume
        raise RuntimeError('Release tag does not match the canonical index, root volume and recipe')

    discovered = json.loads(oras('discover', '--depth', '1', '--artifact-type', ARTIFACT, '--format', 'json',
                                 repository + '@' + subject['digest']))
    if discovered.get('digest') != subject['digest']:
        raise RuntimeError('Registry returned referrers for another subject')
    for item in sorted(discovered.get('referrers', []), key=lambda record: record['digest']):
        if item.get('artifactType') == ARTIFACT and item.get('mediaType') == MANIFEST:
            volume = reusable_volume(repository, item['digest'], subject, recipe)
            if volume:
                return volume
    return None


def build_volume(repository, subject, recipe, directory):
    layout = directory / 'oci'
    local = ['--src-tls-verify=false'] if repository.startswith('127.0.0.1:') else []
    subprocess.run(['skopeo', 'copy', '--preserve-digests', '--retry-times', '3', *local,
                    'docker://' + repository + '@' + subject['digest'], 'oci:' + str(layout) + ':source'], check=True)
    validate_layout(layout, subject)
    output = directory / 'disk'
    # The unprivileged release job removes the root-created archive after upload.
    output.mkdir(mode=0o700)
    builder = ['python3', str(Path(__file__).with_name('build_apple_rootfs.py')), layout, output]
    subprocess.run((['sudo'] if os.geteuid() else []) + builder, check=True)

    empty = directory / 'empty.json'
    empty.write_bytes(b'{}')
    oras('blob', 'push', '--media-type', 'application/vnd.oci.empty.v1+json', repository, empty)
    layer = json.loads(oras('blob', 'push', '--descriptor', '--media-type', DISK, repository, output / 'snapshot.tar.gz'))
    archive = output / 'snapshot.tar.gz'
    content_hash = hashlib.sha256()
    with archive.open('rb') as stream:
        while block := stream.read(1024 * 1024):
            content_hash.update(block)
    if layer['size'] != archive.stat().st_size or layer['digest'] != 'sha256:' + content_hash.hexdigest():
        raise RuntimeError('Registry root volume descriptor differs from the archive')
    manifest = artifact_manifest(subject, layer, json.loads((output / 'geometry.json').read_text()), recipe)
    artifact, _ = push_manifest(repository, manifest, directory)
    return artifact


def publish(tags, digest, directory):
    tags = [qualified_tag(tag) for tag in tags]
    repository = tags[0].rsplit(':', 1)[0]
    if any(tag.rsplit(':', 1)[0] != repository for tag in tags):
        raise ValueError('A Bake target must publish to one repository')
    index = json.loads(fetch_manifest(repository, digest))
    subject = arm64(index)
    recipe = recipe_digest()
    artifact = find_volume(repository, tags, digest, index, subject, recipe)
    if artifact is None:
        artifact = build_volume(repository, subject, recipe, directory)
    else:
        print(f'{repository}: reusing verified root volume {artifact["digest"]}', flush=True)
    final, data = push_manifest(repository, supplemented(index, subject, artifact, digest), directory)
    for tag in tags:
        current = json.loads(oras('manifest', 'fetch', '--descriptor', tag))['digest']
        if current == final['digest']:
            continue
        if current != digest:
            raise RuntimeError(f'{tag} changed since the canonical Bake publication')
        oras('manifest', 'push', '--media-type', INDEX, tag, data)
        actual = json.loads(oras('manifest', 'fetch', '--descriptor', tag))['digest']
        if actual != final['digest']:
            raise RuntimeError(f'{tag} did not resolve to the prepared index')
    print(f'{repository}: {subject["digest"]} + {artifact["digest"]} -> {final["digest"]}', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--metadata', type=Path, required=True)
    args = parser.parse_args()
    targets = json.loads(args.plan.read_text())['target']
    builds = json.loads(args.metadata.read_text())
    for name in ('workbench', 'claude-codex'):
        if name in targets:
            with tempfile.TemporaryDirectory(prefix='apple-release-') as scratch:
                publish(targets[name]['tags'], builds[name]['containerimage.digest'], Path(scratch))
