#!/usr/bin/env python3
"""Compare mutable and pinned public Workbench launches with two warm private HOME directories."""
import argparse
from collections import Counter
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from cold_public_registry import PublicImage

cold = importlib.import_module('benchmark-cold-first-command')
TRACE = """
if os.path.normpath(sys.argv[0]).split(os.sep)[-2:] == ['scripts', 'launch.py']:
    def count_request(event, args):
        if event == 'urllib.Request':
            url = args[0].split('?', 1)[0]
            if url.startswith('https://registry-1.docker.io/v2/hinoshiba/workbench/'):
                kind = 'manifests' if '/manifests/' in url else 'blobs'
            elif url.startswith('https://auth.docker.io/token'):
                kind = 'token'
            else:
                return
            with open(os.environ['DF_TEST_RELEASE_REQUESTS'], 'a') as counted:
                print(kind, file=counted)
    sys.addaudithook(count_request)
"""


def measurement(repository, home, project, environment, image, reference, directory):
    env = dict(environment, HOME=str(home))
    requests = directory / 'requests'
    requests.touch()
    env['DF_TEST_RELEASE_REQUESTS'] = str(requests)
    events = cold.phase_trace(directory, env, image)
    with (directory / 'phase-recorder/sitecustomize.py').open('a') as recorder:
        recorder.write(TRACE)
    namespace, tag = cold.public_product_reference(reference)
    args = cold.command('workbench', namespace.rsplit('/', 1)[0], 'latest', project, tag=tag)
    milestones = {}
    started = time.monotonic()
    _, tool = cold.first_command(args, env, repository, False, milestones=milestones)
    stages = cold.stage_receipt(events, milestones, started)
    if 'privateCloneInstalled' not in stages or len(tool['versions']) != 2:
        raise RuntimeError('Expected a real prepared guest and both Workbench commands')
    cold.prepared_template(home, image, reference, 'compactArchive' in image)
    if json.loads(cold.run(['container', 'volume', 'ls', '--format', 'json'], env)):
        raise RuntimeError('A run left a temporary guest volume behind')
    return dict(commandSeconds=tool['commandSeconds'], versions=tool['versions'], stages=stages,
                launcherHTTPRequestAttempts=dict(Counter(requests.read_text().splitlines())))


def benchmark(options):
    public = PublicImage(options.candidate, options.image)
    digest = public.current_index()[0]
    image = public.inventory(digest)
    references = {'tag': options.image, 'pin': options.image + '@' + digest}
    sources = {'old': options.baseline.resolve(), 'new': options.candidate.resolve()}
    revisions = {name: cold.run(['git', '-C', str(path), 'rev-parse', 'HEAD']).strip()
                 for name, path in sources.items()}
    rows = []
    with cold.private_fixture(options, 'workbench') as (directory, app, home, project, _, env):
        cold.guard_private_start(directory, env)
        homes = dict(new=home, old=directory / 'previous-home')
        for mode, reference in references.items():
            with tempfile.TemporaryDirectory(dir=directory) as bucket:
                measurement(sources['new'], home, project, env, image, reference, Path(bucket))
        # Separate refs so an older launcher can write its legacy receipt without
        # erasing the newer launcher's warm state. APFS shares the same disk blocks.
        caches = Path('Library/Caches/dockerfiles')
        (homes['old'] / caches.parent).mkdir(parents=True)
        subprocess.run(['cp', '-cRp', str(home / caches), str(homes['old'] / caches)], check=True)
        for label in sources:
            for reference in references.values():
                with tempfile.TemporaryDirectory(dir=directory) as bucket:
                    measurement(sources[label], homes[label], project, env, image, reference, Path(bucket))
        for pair in range(1, options.samples + 1):
            for mode, reference in references.items():
                for label in (('old', 'new') if pair % 2 else ('new', 'old')):
                    if public.current_index()[0] != digest:
                        raise RuntimeError('The public tag changed during the comparison')
                    with tempfile.TemporaryDirectory(dir=directory) as bucket:
                        result = measurement(sources[label], homes[label], project, env, image, reference, Path(bucket))
                    if not cold.owns(app):
                        raise RuntimeError('The benchmark no longer owns the Apple endpoint')
                    rows.append(dict(pair=pair, source=label, reference=mode, **result))
                    print(pair, label, mode, result['commandSeconds'], result['launcherHTTPRequestAttempts'], flush=True)
        if public.current_index()[0] != digest:
            raise RuntimeError('The final public tag differs from the initial tag')
    return dict(image=options.image, publicIndex=digest, arm64=image['manifest']['digest'], sources=revisions,
                samples=rows, guestCommand='cargo --version; rustfmt --version; test -w "$HOME/.vim"',
                privateServiceStopped=True, privateStoreRemoved=not directory.exists())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='hinoshiba/workbench:latest')
    parser.add_argument('--baseline', required=True, type=Path)
    parser.add_argument('--candidate', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--scratch', default=Path('/private/tmp'), type=Path)
    parser.add_argument('--samples', default=3, type=int)
    parser.set_defaults(skills='full', verify_both=False, exercise_plugins=False, min_free_gib=12)
    opts = parser.parse_args()
    if opts.samples < 1 or '@' in opts.image or cold.public_product_reference(opts.image)[0] != 'hinoshiba/workbench':
        parser.error('A mutable public Workbench tag and at least one pair are required')
    opts.output.write_text(json.dumps(benchmark(opts), indent=2) + '\n')
