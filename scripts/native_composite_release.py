#!/usr/bin/env python3
"""Build native composite indexes independently and promote their verified union under the release lock."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.error import HTTPError

from oci_registry import INDEX, JSON_LIMIT, MANIFEST, Registry, digest, validated_execution_config
from plan_image_changes import NATIVE_PUBLISH_CONTRACT
from publish_apple_rootfs import descriptor, encode, oras, push_manifest
from release_images import release_plan


ROOT = Path(__file__).resolve().parents[1]
NAMESPACE = 'hinoshiba'
REGISTRY = 'docker.io/' + NAMESPACE + '/'
SOURCE = 'https://github.com/hinoshiba/dockerfiles'
IMAGES = ('workbench', 'claude-codex')
ARCHES = ('amd64', 'arm64')
PREDICATES = {'https://slsa.dev/provenance/v0.2', 'https://slsa.dev/provenance/v1'}


def selection(source, week, images):
    if not re.fullmatch(r'[0-9a-f]{40}', source) or not re.fullmatch(r'20[0-9]{2}(?:[0-4][0-9]|5[0-3])', week):
        raise ValueError('Invalid source commit or UTC release week')
    if (not isinstance(images, list) or not images or any(name not in IMAGES for name in images)
            or len(set(images)) != len(images)):
        raise ValueError('Select each composite image at most once')
    return {'source': source, 'week': week, 'images': [name for name in IMAGES if name in images]}


def identity(args):
    group = selection(args.source, args.week, json.loads(args.images))
    if subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip() != args.source:
        raise ValueError('Checkout differs from selected release commit')
    if args.command != 'plan':
        if not re.fullmatch(r'[1-9][0-9]{0,19}', args.run):
            raise ValueError('Invalid workflow run ID')
        group['run'] = args.run
    return group


def plan(group, arch):
    result = release_plan(ROOT, group['images'], NAMESPACE, group['week'])
    for name, target in result['target'].items():
        del target['tags']
        target.update(platforms=['linux/' + arch], attest=['type=provenance,mode=max'],
                      labels={'org.opencontainers.image.source': SOURCE,
                              'org.opencontainers.image.revision': group['source']},
                      output=[{'type': 'image', 'name': NAMESPACE + '/' + name, 'push-by-digest': 'true',
                               'name-canonical': 'true', 'push': 'true', 'oci-mediatypes': 'true'}])
    return result


def current_tag(repository, tag):
    registry = Registry(repository + ':' + tag)
    resource = 'manifests/' + tag
    try:
        with registry.open(resource) as response:
            data = response.read(JSON_LIMIT + 1)
            if len(data) > JSON_LIMIT:
                raise ValueError('Oversized tagged image index')
            actual = 'sha256:' + hashlib.sha256(data).hexdigest()
            advertised = response.headers.get('Docker-Content-Digest')
            if advertised is not None and digest(advertised) != actual:
                raise ValueError('Incorrect tagged image digest')
            return actual
    except HTTPError as error:
        # An auth failure, missing repository, proxy 404, or transport error is
        # not permission to create a new mutable tag.
        with error:
            if error.code != 404 or error.geturl() != registry.prefix + resource:
                raise
            data = error.read(65537)
            if len(data) > 65536 or [e.get('code') for e in json.loads(data).get('errors', [])] != ['MANIFEST_UNKNOWN']:
                raise
        return None


def verify_publisher_contract(repo, event, source):
    if not re.fullmatch(r'[0-9a-f]{40}', event):
        raise ValueError('Cannot identify the workflow revision for publication')
    if event == source:
        return
    if subprocess.run(['git', 'cat-file', '-e', event + '^{commit}'], cwd=repo, stderr=subprocess.DEVNULL).returncode:
        # Older workflow checkouts contain only the selected default branch tip.
        subprocess.run(['git', 'fetch', '--no-tags', '--no-write-fetch-head', '--depth=1', 'origin', event],
                       cwd=repo, check=True)
    result = subprocess.run(['git', 'diff', '--quiet', '--no-ext-diff', '--no-textconv', event, source, '--',
                             *sorted(NATIVE_PUBLISH_CONTRACT)], cwd=repo)
    if result.returncode == 1:
        raise RuntimeError('The native publication workflow changed while this run waited. '
                           'Run the build_cron workflow on the current default branch to publish with its configuration.')
    result.check_returncode()


def snapshot(group):
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        verify_publisher_contract(ROOT, os.environ.get('GITHUB_SHA', ''), group['source'])
    return dict(group, tags={name: {tag: current_tag(REGISTRY + name, tag) for tag in ('latest', group['week'])}
                             for name in group['images']})


def record(group, arch, values):
    indexes = {}
    for name, value in zip(IMAGES, values):
        if name in group['images']:
            indexes[name] = digest(value)
        elif value:
            raise ValueError('Unexpected result for an unselected image')
    return dict(group, arch=arch, indexes=indexes)


def receipt(path, expected, field):
    if path.stat().st_size > 8192:
        raise ValueError('Oversized release receipt')
    document = json.loads(path.read_bytes())
    if not isinstance(document, dict):
        raise ValueError('Invalid release receipt')
    value = document.pop(field, None)
    if document != expected or not isinstance(value, dict) or set(value) != set(expected['images']):
        raise ValueError('Release receipts have different source, week, run, images or architecture')
    return value


def manifests(registry, arch, source):
    index = registry.tagged_index()
    if index.get('schemaVersion') != 2 or index.get('mediaType') != INDEX:
        raise ValueError('Expected an attested OCI platform index')
    children = index.get('manifests', [])
    images = [child for child in children if child.get('platform', {}).get('os') == 'linux']
    if len(images) != 1 or len(children) < 2 or images[0]['platform'].get('architecture') != arch:
        raise ValueError('Native index does not have exactly the requested Linux image')
    image = images[0]
    actual = registry.json('manifests', image)
    if image.get('mediaType') != MANIFEST or actual.get('mediaType') != MANIFEST or actual.get('schemaVersion') != 2:
        raise ValueError('Unexpected native image manifest')
    config = registry.json('blobs', actual['config'])
    labels = validated_execution_config(config).get('Labels', {})
    if ((config.get('os'), config.get('architecture')) != ('linux', arch)
            or labels.get('org.opencontainers.image.source') != SOURCE
            or labels.get('org.opencontainers.image.revision') != source):
        raise ValueError('Platform configuration differs from the requested release')
    provenance = False
    for child in children:
        if child is image:
            continue
        hints = child.get('annotations', {})
        platform = child.get('platform', {})
        if (child.get('mediaType') != MANIFEST or (platform.get('os'), platform.get('architecture')) != ('unknown', 'unknown')
                or hints.get('vnd.docker.reference.type') != 'attestation-manifest'
                or hints.get('vnd.docker.reference.digest') != image['digest']):
            raise ValueError('Unbound or unexpected platform index child')
        attestation = registry.json('manifests', child)
        if attestation.get('schemaVersion') != 2 or attestation.get('mediaType') != MANIFEST:
            raise ValueError('Invalid attestation manifest')
        if 'subject' in attestation and any(attestation['subject'].get(k) != image[k] for k in ('mediaType', 'size', 'digest')):
            raise ValueError('Unexpected attestation manifest subject')
        for layer in attestation['layers']:
            kind = layer.get('annotations', {}).get('in-toto.io/predicate-type')
            if kind not in PREDICATES:
                continue
            statement = registry.json('blobs', layer)
            subjects = statement.get('subject', [])
            if (layer.get('mediaType') != 'application/vnd.in-toto+json'
                    or statement.get('_type') not in ('https://in-toto.io/Statement/v0.1', 'https://in-toto.io/Statement/v1')
                    or statement.get('predicateType') != kind or not isinstance(statement.get('predicate'), dict) or not subjects
                    or any(subject.get('digest', {}).get('sha256') != image['digest'][7:] for subject in subjects)):
                raise ValueError('Provenance does not attest the selected native image')
            provenance = True
    if not provenance:
        raise ValueError('Native image has no BuildKit SLSA provenance')
    return children


def assemble(repository, indexes, source):
    children = []
    for arch in ARCHES:
        registry = Registry(repository + '@' + digest(indexes[arch]))
        children.extend(manifests(registry, arch, source))
    if len({child['digest'] for child in children}) != len(children):
        raise ValueError('Duplicate image or attestation across native results')
    return {'schemaVersion': 2, 'mediaType': INDEX, 'manifests': children}


def promote(group, expected, receipts, folder):
    contents = {}
    canonical = {}
    for name in group['images']:
        tags = expected[name]
        if not isinstance(tags, dict) or set(tags) != {'latest', group['week']}:
            raise ValueError('Missing required prior tag state')
        for prior in tags.values():
            if prior is not None:
                digest(prior)
        repository = REGISTRY + name
        content = assemble(repository, {arch: receipts[arch][name] for arch in ARCHES}, group['source'])
        contents[name] = content
        canonical[name] = descriptor(encode(content), INDEX)['digest']

    def check(name, tag):
        head = current_tag(REGISTRY + name, tag)
        if head not in (expected[name][tag], canonical[name]):
            raise RuntimeError(f'{name}:{tag} moved since this release started')
        return head

    # Prepare and validate all index digests and all aliases before changing
    # any alias. A retry accepts a canonical tag already written by this run.
    for name in group['images']:
        for tag in expected[name]:
            check(name, tag)
    paths = {}
    for name, content in contents.items():
        _, paths[name] = push_manifest(REGISTRY + name, content, folder)
    for name in group['images']:
        for tag in expected[name]:
            if check(name, tag) != canonical[name]:
                oras('manifest', 'push', '--media-type', INDEX, REGISTRY + name + ':' + tag, paths[name])
                if current_tag(REGISTRY + name, tag) != canonical[name]:
                    raise RuntimeError(f'{name}:{tag} did not resolve to the assembled index')
    return canonical


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('plan', 'snapshot', 'record', 'promote'))
    parser.add_argument('--arch', choices=ARCHES)
    for key in ('source', 'week', 'images'):
        parser.add_argument('--' + key, required=True)
    parser.add_argument('--run', default='')
    parser.add_argument('--workbench-digest', default='')
    parser.add_argument('--ai-digest', default='')
    for key in ('amd64', 'arm64', 'expected', 'out'):
        parser.add_argument('--' + key, type=Path, required=key == 'out')
    args = parser.parse_args()
    group = identity(args)
    if args.command in ('plan', 'record') and not args.arch:
        parser.error('--arch is required')
    if args.command == 'plan':
        result = plan(group, args.arch)
    elif args.command == 'snapshot':
        result = snapshot(group)
    elif args.command == 'record':
        result = record(group, args.arch, (args.workbench_digest, args.ai_digest))
    else:
        if not all((args.expected, args.amd64, args.arm64)):
            parser.error('promotion requires a prior tag snapshot and both architecture receipts')
        expected = receipt(args.expected, group, 'tags')
        indexes = {arch: receipt(getattr(args, arch), dict(group, arch=arch), 'indexes') for arch in ARCHES}
        with tempfile.TemporaryDirectory(prefix='native-composite-') as directory:
            result = promote(group, expected, indexes, Path(directory))
        with args.out.open('a') as output:
            for name, label in zip(IMAGES, ('workbench-digest', 'ai-digest')):
                print(label + '=' + result.get(name, ''), file=output)
        return
    args.out.write_bytes(encode(result) + b'\n')


if __name__ == '__main__':
    main()
