#!/usr/bin/env python3
"""Measure a real detached Workbench start and first attach in a new Apple store."""
import argparse
import importlib.util
import json
from pathlib import Path
import time
from types import SimpleNamespace
import uuid

from cold_public_registry import PublicImage


def cold_fixture():
    path = Path(__file__).with_name('benchmark-cold-first-command.py')
    spec = importlib.util.spec_from_file_location('cold_first_command', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def index_objects(source, index_digest):
    _, data = source.current_index(index_digest)
    index = json.loads(data)
    sizes = {index_digest: len(data)}
    by_manifest = {}
    for desc in index['manifests']:
        manifest = source.client.json('manifests', desc)
        objects = [desc, manifest['config'], *manifest['layers']]
        by_manifest[desc['digest']] = {item['digest'] for item in objects}
        sizes.update({item['digest']: item['size'] for item in objects})
    return index, sizes, by_manifest


def measure(opts):
    fixture = cold_fixture()
    sources = {'ghcr.io', 'docker.io', 'index.docker.io', 'registry-1.docker.io'}
    if sources.intersection(fixture.run(['container', 'registry', 'ls', '--quiet']).splitlines()):
        raise RuntimeError('This public benchmark requires anonymous access to Docker Hub and GHCR')
    source = PublicImage(opts.checkout, opts.image)
    if source.current_index()[0] != opts.index:
        raise RuntimeError('Public tag has moved before the trial')
    index, sizes, by_manifest = index_objects(source, opts.index)
    arm, = [item['digest'] for item in index['manifests'] if item.get('platform', {}).get('os') == 'linux'
            and item['platform']['architecture'] == 'arm64']
    name = 'df-start-' + uuid.uuid4().hex
    namespace, tag = opts.image.rsplit(':', 1)
    owner, target = namespace.rsplit('/', 1)
    if target != 'workbench':
        raise ValueError('This acceptance test runs the Workbench user entrypoint')
    settings = SimpleNamespace(scratch=opts.scratch, skills='full', verify_both=False, min_free_gib=18)
    report = dict(checkout=fixture.run(['git', 'rev-parse', 'HEAD'], checkout=opts.checkout).strip(),
                  image=opts.image, index=opts.index, arm64=arm, appleCLI=fixture.run(['container', '--version']).strip())
    with fixture.reserve_login(), fixture.private_fixture(settings, target) as (directory, app, home, project, _, env):
        fixture.guard_private_start(directory, env)
        env.pop('CONTAINER_DEFAULT_PLATFORM', None)
        args = fixture.command(target, owner, 'latest', project, tag=tag + '@' + opts.index)
        make, _, *arguments = args
        options = [arg for arg in arguments if not arg.startswith('cmd=')] + ['cname=' + name, 'apple_rootfs=n']
        command, = [arg for arg in arguments if arg.startswith('cmd=')]
        started = time.monotonic()
        boot = fixture.run([make, 'start', *options], env, opts.checkout)
        detached = time.monotonic()
        if not fixture.owns(app):
            raise RuntimeError('The native launcher did not start our private store')
        first, tool = fixture.first_command([make, 'attach', *options, command], env, opts.checkout, False)
        if len(tool['versions']) != 2:
            raise RuntimeError('First exec did not verify both genuine Workbench tools')
        store = app / 'content/blobs/sha256'
        stored = {'sha256:' + path.name: path.stat().st_size for path in store.iterdir() if path.is_file()}
        present = set(stored).intersection(sizes)
        for digest in present:
            path = fixture.oci.digest_path(store, digest)
            if sizes[digest] != stored[digest] or fixture.hash_file(path) != digest:
                raise RuntimeError('Downloaded OCI content differs from public descriptor: ' + digest)
        expected = set(sizes) if opts.expect == 'all' else by_manifest[arm] | {opts.index}
        if present != expected:
            raise RuntimeError(f'{opts.expect} pull stored {len(present)} publisher objects, expected {len(expected)}; '
                               f'missing {sorted(expected - present)}, extra {sorted(present - expected)}')
        init = fixture.stored_image(fixture.INIT, app)
        fixture.oci.verify_blobs(store, [init])
        report.update(detachedSeconds=round(detached-started, 6), firstExecSeconds=round(first-started, 6),
                      nativePullLog=boot.splitlines(), tools=tool['versions'],
                      publisherBytes=sum(stored[key] for key in present), publisherObjects=len(present),
                      storeBytes=sum(stored.values()), storeObjects=len(stored), manifestCoverage={
                          key: {'objects': len(items), 'present': len(items & present)} for key, items in by_manifest.items()},
                      kernel=fixture.kernel_descriptor(app / 'kernels/default.kernel-arm64'), initManifest=init['manifest']['digest'])
        fixture.run([make, 'stop', *options], env, opts.checkout)
    if source.current_index()[0] != opts.index:
        raise RuntimeError('Public tag moved during the trial')
    report['privateStoreRemoved'] = not directory.exists()
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Published Docker Hub Workbench with explicit tag')
    parser.add_argument('--index', required=True, help='Immutable full public index digest for both trials')
    parser.add_argument('--checkout', type=Path, required=True)
    parser.add_argument('--expect', choices=['arm64', 'all'], default='arm64',
                        help='Require precisely the arm64 closure or the entire published index in the fresh store')
    parser.add_argument('--scratch', type=Path, default=Path('/private/tmp'))
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    if options.output.exists():
        parser.error('Choose a new result file')
    options.output.write_text(json.dumps(measure(options), indent=2) + '\n')
