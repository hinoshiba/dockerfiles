#!/usr/bin/env python3
"""Exercise the actual repair preflight and publisher using private OCI storage."""
import argparse
from collections import Counter
from contextlib import ExitStack
import gzip
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import publish_apple_rootfs as publisher
import repair_apple_rootfs as repair

NAMES = ('workbench', 'claude-codex')
WEEK = '202648'
RECIPE = publisher.descriptor(b'repair drill', '')['digest']


def seed_index(repository, directory):
    empty = directory / 'empty.json'
    empty.write_bytes(b'{}')
    config = publisher.push_archive(repository, empty, 'application/vnd.oci.empty.v1+json')
    children = []
    for arch in ('amd64', 'arm64'):
        image = dict(schemaVersion=2, mediaType=publisher.MANIFEST, config=config, layers=[],
                     annotations={'fixture.image': repository, 'fixture.arch': arch})
        child, _ = publisher.push_manifest(repository, image, directory)
        children.append(dict(child, platform=dict(os='linux', architecture=arch)))
        evidence = dict(image, annotations={'fixture.attestation.subject': child['digest']})
        attestation, _ = publisher.push_manifest(repository, evidence, directory)
        children.append(dict(attestation, platform=dict(os='unknown', architecture='unknown'),
                             annotations={'vnd.docker.reference.type': 'attestation-manifest',
                                          'vnd.docker.reference.digest': child['digest']}))
    index = dict(schemaVersion=2, mediaType=publisher.INDEX, manifests=children)
    canonical, file = publisher.push_manifest(repository, index, directory)
    for tag in ('latest', WEEK):
        publisher.oras('manifest', 'push', '--media-type', publisher.INDEX, repository + ':' + tag, file)
    return index, canonical['digest']


def drill(folder, port):
    namespace = 'repair-' + uuid.uuid4().hex
    repositories = {name: 'docker.io/hinoshiba/' + name for name in NAMES}
    calls = Counter()
    real_oras = publisher.oras
    interrupt = False

    def private_oras(*args):
        nonlocal interrupt
        mapped = list(args)
        matches = []
        for i, argument in enumerate(args):
            ref = re.fullmatch(r'docker\.io/hinoshiba/(workbench|claude-codex)([:@].+)?', str(argument))
            if ref:
                matches.append((i, ref[1], ref[2] or ''))
        if len(matches) != 1:
            raise ValueError('This drill only writes to its private fixture repositories')
        index, name, suffix = matches[0]
        if interrupt and args[:2] == ('manifest', 'push') and name == 'workbench' and suffix == ':' + WEEK:
            interrupt = False
            raise InterruptedError('Stopped before the Workbench week tag was updated')
        if port:
            mapped[index] = f'127.0.0.1:{port}/{namespace}/{name}' + suffix
        else:
            mapped[index] = str(folder / name) + suffix
            mapped.append('--oci-layout')
        return real_oras(*mapped)

    def tiny_volume(repository, subject, recipe, directory, compact):
        calls[repository] += 1
        output = directory / 'fixture'
        output.mkdir()
        (output / 'geometry.json').write_text(json.dumps(dict(logical=2**20, allocated=2**20)))
        # Only OCI metadata, content hashes and alias recovery are under test.
        (output / 'snapshot.tar.gz').write_bytes(gzip.compress(bytes(10240), mtime=0))
        return publisher.publish_volumes(repository, subject, recipe, directory, output, compact)

    def current(repository, tag):
        result = publisher.oras('manifest', 'fetch', '--descriptor', repository + ':' + tag)
        return json.loads(result)['digest']

    with ExitStack() as resources:
        resources.enter_context(patch.dict(os.environ, HOME=str(folder), DOCKER_CONFIG=str(folder / 'docker'),
                                           XDG_CONFIG_HOME=str(folder / 'config')))
        resources.enter_context(patch.object(publisher, 'oras', private_oras))
        resources.enter_context(patch.object(publisher, 'build_volume', tiny_volume))
        for module in (publisher, repair):
            resources.enter_context(patch.object(module, 'recipe_digest', return_value=RECIPE))
        indexes, digests = {}, {}
        for name, repository in repositories.items():
            indexes[name], digests[name] = seed_index(repository, folder)
        plan = repair.repair_plan(WEEK, digests['workbench'], digests['claude-codex'])
        metadata = {name: {'containerimage.digest': value} for name, value in digests.items()}

        def publish():
            repair.preflight(plan, metadata)
            publisher.publish_plan(plan['target'], metadata)

        interrupt = True
        try:
            publish()
        except InterruptedError:
            pass
        else:
            raise AssertionError('Expected the drill to interrupt between the two aliases')

        workbench, ai = (repositories[name] for name in NAMES)
        partial = current(workbench, 'latest')
        assert partial != digests['workbench'] and current(workbench, WEEK) == digests['workbench']
        assert current(ai, 'latest') == current(ai, WEEK) == digests['claude-codex']

        stale = dict(indexes['claude-codex'], annotations={'fixture.release': 'later'})
        _, later = publisher.push_manifest(ai, stale, folder)
        publisher.oras('manifest', 'push', '--media-type', publisher.INDEX, ai + ':' + WEEK, later)
        try:
            publish()
        except RuntimeError as error:
            if 'changed since' not in str(error):
                raise
        else:
            raise AssertionError('Expected the preflight to reject the later AI release')
        assert current(workbench, WEEK) == digests['workbench']
        # Reset only the later release injected into our private fixture.
        publisher.oras('manifest', 'push', '--media-type', publisher.INDEX, ai + ':' + WEEK,
                       folder / (digests['claude-codex'][7:] + '.json'))
        publish()
        expected = {name: current(repository, 'latest') for name, repository in repositories.items()}
        assert expected['workbench'] == partial
        publish()
        for name, repository in repositories.items():
            assert current(repository, WEEK) == current(repository, 'latest') == expected[name]
            final = json.loads(publisher.fetch_manifest(repository, expected[name]))
            assert final['manifests'][:-2] == indexes[name]['manifests']
            assert [d['artifactType'] for d in final['manifests'][-2:]] == [publisher.ARTIFACT, publisher.XZ_ARTIFACT]
        assert calls == Counter({workbench: 1, ai: 1})
        print('Verified mixed aliases, group refusal on a stale tag, exact repeat, retained children and both formats.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry-port', type=int, help='Use a disposable registry at 127.0.0.1:PORT (default: OCI layouts)')
    args = parser.parse_args()
    if args.registry_port is not None and not 0 < args.registry_port <= 65535:
        parser.error('Expected a valid loopback TCP port')
    with tempfile.TemporaryDirectory() as private:
        drill(Path(private), args.registry_port)
