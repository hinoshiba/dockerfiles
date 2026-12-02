#!/usr/bin/env python3
"""Compare fresh Apple VMs on a warm public Workbench disk or full AI profile."""
import argparse
from collections import Counter
import importlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

from cold_public_registry import PublicImage

cold = importlib.import_module('benchmark-cold-first-command')
cold.GUEST_PHASES['[runtime] Reused verified npm archives: claude, codex'] = 'hostBothArchivesReused'
TRACE = """
if os.path.normpath(sys.argv[0]).split(os.sep)[-2:] == ['scripts', 'launch.py']:
    def count_request(event, args):
        if event == 'urllib.Request':
            url = args[0].split('?', 1)[0]
            if url.startswith(('https://registry-1.docker.io/v2/hinoshiba/workbench/',
                               'https://registry-1.docker.io/v2/hinoshiba/claude-codex/')):
                kind = 'manifests' if '/manifests/' in url else 'blobs'
            elif url.startswith('https://auth.docker.io/token'):
                kind = 'token'
            else:
                return
            with open(os.environ['DF_TEST_RELEASE_REQUESTS'], 'a') as counted:
                print(kind, file=counted)
    sys.addaudithook(count_request)
"""


def retained_packages(home, image):
    archive = image.get('compactArchive', image['archive'])
    directory = home / 'Library/Caches/dockerfiles/apple-rootfs-v1/images' / archive['digest'][7:] / 'packages'
    names = ('claude.tgz', 'claude-wrapper.tgz', 'codex.tgz', 'codex-wrapper.tgz')
    return {name: (directory / name).stat().st_size for name in names if (directory / name).is_file()}


def measurement(repository, home, project, environment, image, reference, target, directory, *, stock=False):
    env = dict(environment, HOME=str(home))
    requests = directory / 'requests'
    requests.touch()
    env['DF_TEST_RELEASE_REQUESTS'] = str(requests)
    events = cold.phase_trace(directory, env, image)
    with (directory / 'phase-recorder/sitecustomize.py').open('a') as recorder:
        recorder.write(TRACE)
    namespace, tag = cold.public_product_reference(reference)
    ai = target in ('codex', 'claude')
    args = cold.command(target, namespace.rsplit('/', 1)[0], 'latest', project, tag=tag, foreground=ai)
    expected = cold.npm_latest_versions() if ai else None
    milestones = {}
    started = time.monotonic()
    _, tool = cold.first_command(args, env, repository, ai, ai, milestones)
    stages = cold.stage_receipt(events, milestones, started)
    if stock:
        app = Path(env['CONTAINER_APP_ROOT'])
        cold.native_pinned_reference(app, reference, image)
        snapshot = app / 'snapshots' / image['manifest']['digest'][7:] / 'snapshot'
        if 'privateCloneInstalled' in stages or not snapshot.is_file():
            raise RuntimeError('Expected the ordinary local OCI image and snapshot')
    else:
        if 'privateCloneInstalled' not in stages:
            raise RuntimeError('Expected a fresh private clone of the prepared disk')
        cold.prepared_template(home, image, reference, 'compactArchive' in image)
    if ai:
        cold.verify_latest(tool, expected)
        if cold.npm_latest_versions() != expected:
            raise RuntimeError('A vendor changed latest during the run')
        tool['retainedPackageBytes'] = retained_packages(home, image)
    elif len(tool['versions']) != 2:
        raise RuntimeError('Expected Cargo and rustfmt in the real Workbench guest')
    if json.loads(cold.run(['container', 'volume', 'ls', '--format', 'json'], env)):
        raise RuntimeError('A run left a temporary guest volume behind')
    return dict(**tool, stages=stages, launcherHTTPRequestAttempts=dict(Counter(requests.read_text().splitlines())))


def benchmark(options):
    ai = options.target != 'workbench'
    public = PublicImage(options.candidate, options.image)
    digest = options.digest or public.current_index()[0]
    image = public.inventory(digest)
    previous = public.inventory(options.previous_stock_digest) if options.previous_stock_digest else None
    references = {'pin': options.image + '@' + digest}
    if options.steady_mutable:
        references = {'tag': options.image}
    elif not ai and previous is None:
        references = {'tag': options.image, **references}
    sources = {'new': options.candidate.resolve()} if options.steady_mutable else {
        'old': options.baseline.resolve(), 'new': options.candidate.resolve()}
    revisions = {name: cold.run(['git', '-C', str(path), 'rev-parse', 'HEAD']).strip()
                 for name, path in sources.items()}
    rows = []
    priming = []
    baseline_priming = []
    with cold.private_fixture(options, options.target) as (directory, app, home, project, _, env):
        cold.guard_private_start(directory, env)
        homes = dict(new=home, old=home)

        def launch(label, mode):
            if mode == 'tag' and public.current_index()[0] != digest:
                raise RuntimeError('The public tag changed during the comparison')
            stock = label == 'old' and previous is not None
            reference = options.image + '@' + options.previous_stock_digest if stock else references[mode]
            selected = previous if stock else image
            with tempfile.TemporaryDirectory(dir=directory) as bucket:
                result = measurement(sources[label], homes[label], project, env, selected, reference,
                                     options.target, Path(bucket), stock=stock)
            if previous is not None:
                result.update(delivery='stock-oci' if stock else 'prepared-ext4', image=reference,
                              publicIndex=selected['index']['digest'], manifest=selected['manifest']['digest'],
                              makeTarget='test', appleRootfsArgument=None)

            if not cold.owns(app):
                raise RuntimeError('The benchmark no longer owns the Apple endpoint')
            return result

        for mode in references:
            priming.append(launch('new', mode))
        if not ai:
            # Old launchers rewrite their legacy reference. Give each version an
            # independent warm receipt while APFS shares the identical disk blocks.
            homes['old'] = directory / 'previous-home'
            if previous is not None:
                # A historical ordinary launcher needs its own clean HOME and local image.
                homes['old'].mkdir(mode=0o700)
            else:
                caches = Path('Library/Caches/dockerfiles')
                (homes['old'] / caches.parent).mkdir(parents=True)
                subprocess.run(['cp', '-cRp', str(home / caches), str(homes['old'] / caches)], check=True)
        for label in sources:
            for mode in references:
                warmup = launch(label, mode)
                if previous is not None and label == 'old':
                    baseline_priming.append(warmup)
        for pair in range(1, options.samples + 1):
            for mode in references:
                order = list(sources) if pair % 2 else list(reversed(sources))
                for label in order:
                    result = launch(label, mode)
                    rows.append(dict(pair=pair, source=label, reference=mode, **result))
                    print(pair, label, mode, result['commandSeconds'], result['launcherHTTPRequestAttempts'], flush=True)
        if 'tag' in references and public.current_index()[0] != digest:
            raise RuntimeError('The final public tag differs from the initial tag')
    if ai and len({tuple(sorted(row['aiVersions'].items())) for row in rows}) != 1:
        raise RuntimeError('The two vendors changed versions between compared samples')
    report = dict(image=options.image, publicIndex=digest, arm64=image['manifest']['digest'], sources=revisions,
                  target=options.target, samples=rows, candidatePriming=priming, sharedHome=ai,
                  foreground=ai, privateServiceStopped=True, privateStoreRemoved=not directory.exists())
    if options.steady_mutable:
        report['steadyMutable'] = True
    if previous is not None:
        report['baselinePriming'] = baseline_priming
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', choices=('workbench', 'claude', 'codex'), default='workbench')
    parser.add_argument('--image', help='Official mutable repository and tag, defaulting to latest')
    parser.add_argument('--digest', help='Immutable index expected for this comparison')
    parser.add_argument('--previous-stock-digest', help='Compare a previous pinned default OCI Workbench against the prepared candidate')
    series = parser.add_mutually_exclusive_group(required=True)
    series.add_argument('--baseline', type=Path)
    series.add_argument('--steady-mutable', action='store_true',
                        help='Run only the candidate AI launcher repeatedly with the same mutable public tag and HOME')
    parser.add_argument('--candidate', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--scratch', default=Path('/private/tmp'), type=Path)
    parser.add_argument('--samples', default=3, type=int)
    parser.set_defaults(skills='full', min_free_gib=12)
    opts = parser.parse_args()
    opts.verify_both = opts.exercise_plugins = opts.target != 'workbench'
    repository = 'hinoshiba/' + ('claude-codex' if opts.verify_both else 'workbench')
    opts.image = opts.image or repository + ':latest'
    if opts.samples < 1 or '@' in opts.image or cold.public_product_reference(opts.image)[0] != repository:
        parser.error('Use the target’s official public tag and a positive sample count')
    if opts.steady_mutable and opts.target == 'workbench':
        parser.error('--steady-mutable is for a full AI profile')
    if opts.previous_stock_digest:
        if (opts.target != 'workbench' or not opts.digest or opts.previous_stock_digest == opts.digest):
            parser.error('--previous-stock-digest needs two distinct Workbench indexes and --digest')
        for pin in (opts.previous_stock_digest, opts.digest):
            cold.public_product_reference(opts.image + '@' + pin)
    opts.output.write_text(json.dumps(benchmark(opts), indent=2) + '\n')
