#!/usr/bin/env python3
"""Measure a ready Workbench command while another prepared guest downloads its disk."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
from pathlib import Path
import sys
import time

from cold_public_registry import PublicImage

cold = importlib.import_module('benchmark-cold-first-command')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from apple_rootfs import cache_path, reclaim


def inventory(checkout, image, expected):
    repository, reference = cold.public_product_reference(image)
    tag, pinned, digest = reference.partition('@')
    if repository != 'hinoshiba/' + expected or not pinned:
        raise ValueError('Supply a digest-pinned public ' + expected + ' image')
    result = PublicImage(checkout, repository + ':' + tag).inventory(digest)
    if 'compactArchive' not in result:
        raise ValueError('Expected an XZ disk for ' + image)
    return result


def prepare_trial(directory, environment, image):
    directory.mkdir()
    env = environment.copy()
    return env, cold.phase_trace(directory, env, image)


def launch(repository, command, env, trace, key):
    started = time.monotonic()
    _, result = cold.first_command(command, env, repository, False, False)
    stages = cold.stage_receipt(trace, {}, started)
    if 'privateCloneInstalled' not in stages or len(result['versions']) != (2 if key == 'workbench' else 1):
        raise RuntimeError('Expected a fresh prepared clone and working guest commands')
    return dict(target=key, commands=result['versions'], seconds=result['commandSeconds'], stages=stages)


def wait_for_download(trace, guest):
    deadline = time.monotonic() + 45
    while 'xzArchiveRequested' not in trace.read_text():
        if guest.done():
            guest.result()
            raise RuntimeError('The second guest did not download its prepared disk')
        if time.monotonic() >= deadline:
            raise RuntimeError('The cold guest did not request its disk in time')
        time.sleep(.025)


def benchmark(options):
    sources = {'old': options.baseline.resolve(), 'new': options.candidate.resolve()}
    refs = {'workbench': options.workbench, 'claude-codex': options.ai}
    images = {key: inventory(sources['new'], image, key) for key, image in refs.items()}
    samples = []
    with cold.private_fixture(options, 'workbench') as (directory, app, home, project, _, environment):
        cold.guard_private_start(directory, environment)
        (project / 'ai-first.sh').write_text(cold.guest_script('codex', options.skills, False))
        commands = {}
        for key, image in refs.items():
            target = 'codex' if key == 'claude-codex' else key
            _, tag = cold.public_product_reference(image)
            args = cold.command(target, 'hinoshiba', 'cached', project, tag=tag, apple_rootfs='y')
            if target == 'codex':
                args[-1] = 'CODEX_CMD=bash ./ai-first.sh'
            commands[key] = args

        def trial(label, key, name):
            env, trace = prepare_trial(directory / name, environment, images[key])
            return launch(sources[label], commands[key], env, trace, key)

        for key in refs:
            trial('old', key, 'prime-' + key)
        if not cold.owns(app):
            raise RuntimeError('The dedicated Apple service is unavailable')
        cache = cache_path(home)
        ai_disk = cache / 'images' / images['claude-codex']['compactArchive']['digest'][7:] / 'snapshot'
        for label in sources:
            result = trial(label, 'workbench', 'serial-' + label)
            samples.append(dict(mode='uncontended', label=label, workbench=result))

        with ThreadPoolExecutor(max_workers=1) as worker:
            for pair in range(1, options.samples + 1):
                for label in (('old', 'new') if pair % 2 else ('new', 'old')):
                    reclaim(cache, refs['claude-codex'])
                    if ai_disk.exists():
                        raise RuntimeError('The AI template must start empty')
                    name = f'{pair}-{label}'
                    env, trace = prepare_trial(directory / ('ai-' + name), environment, images['claude-codex'])
                    guest = worker.submit(launch, sources[label], commands['claude-codex'], env, trace, 'claude-codex')
                    wait_for_download(trace, guest)
                    workbench = trial(label, 'workbench', 'wb-' + name)
                    ai = guest.result(timeout=180)
                    if 'xzArchiveRequested' in workbench['stages'] or not ai_disk.is_file():
                        raise RuntimeError('Workbench must reuse its disk and AI must acquire its own')
                    for args in (['ls', '--all'], ['volume', 'ls']):
                        if json.loads(cold.run(['container', *args, '--format', 'json'], environment)):
                            raise RuntimeError('A temporary guest or volume remained')
                    samples.append(dict(mode='during-ai-download', pair=pair, label=label, workbench=workbench, ai=ai))
                    print(pair, label, workbench['seconds'], ai['seconds'], flush=True)
    revisions = {key: cold.run(['git', '-C', str(path), 'rev-parse', 'HEAD']).strip() for key, path in sources.items()}
    return dict(sources=revisions, refs=refs, samples=samples, emptyPrivateStoreRemoved=not directory.exists(),
                serviceUnregistered=cold.status()['status'] == 'unregistered')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('baseline', 'candidate', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--workbench', required=True, help='Digest-pinned public Workbench tag')
    parser.add_argument('--ai', required=True, help='Digest-pinned public claude-codex tag')
    parser.add_argument('--scratch', type=Path, default=Path('/private/tmp'))
    parser.add_argument('--samples', type=int, default=3, help='Alternating pairs')
    parser.set_defaults(skills='off', verify_both=False, exercise_plugins=False, min_free_gib=12)
    options = parser.parse_args()
    if options.samples < 1:
        parser.error('Supply a positive number of pairs')
    options.output.write_text(json.dumps(benchmark(options), indent=2) + '\n')
