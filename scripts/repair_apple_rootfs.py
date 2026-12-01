#!/usr/bin/env python3
"""Resume Apple root-volume publication from the original Bake digests and week."""
import argparse
import json
from pathlib import Path
import re

from publish_apple_rootfs import arm64, fetch_manifest, find_volume, qualified_tag, recipe_digest


def repair_plan(week, workbench_digest, ai_digest):
    if not re.fullmatch(r'[0-9]{4}(?:[0-4][0-9]|5[0-3])', week):
        raise ValueError('Supply the original six-digit UTC release week (YYYY00 through YYYY53)')
    digests = {'workbench': workbench_digest}
    if ai_digest:
        digests['claude-codex'] = ai_digest
    targets = {}
    for name, digest in digests.items():
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
            raise ValueError(f'Supply the original immutable Bake index digest for {name}')
        targets[name] = {'tags': [f'hinoshiba/{name}:latest', f'hinoshiba/{name}:{week}']}
    return {'target': targets}


def preflight(plan, metadata):
    targets = plan['target']
    week = targets['workbench']['tags'][1].rsplit(':', 1)[-1]
    workbench = metadata['workbench']['containerimage.digest']
    ai = metadata['claude-codex']['containerimage.digest'] if 'claude-codex' in metadata else ''
    if set(metadata) != set(targets) or plan != repair_plan(week, workbench, ai):
        raise ValueError('Expected only the original Workbench and selected AI release tags')

    # If a later target moved, stop before the publisher uploads anything for an earlier target.
    # find_volume also authenticates a completed or partially repaired tag against this recipe.
    recipe = recipe_digest()
    for name, target in targets.items():
        repository = 'docker.io/hinoshiba/' + name
        tags = [qualified_tag(tag) for tag in target['tags']]
        canonical = metadata[name]['containerimage.digest']
        index = json.loads(fetch_manifest(repository, canonical))
        find_volume(repository, tags, canonical, index, arm64(index), recipe, allow_compact=name == 'claude-codex')
        print(f'Verified the release tags for {name} against {canonical}', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--week', default='')
    parser.add_argument('--workbench-digest', default='')
    parser.add_argument('--ai-digest', default='')
    parser.add_argument('--preflight', action='store_true')
    parser.add_argument('--metadata', type=Path)
    options = parser.parse_args()
    if options.preflight:
        if not options.metadata:
            parser.error('--preflight requires --metadata')
        preflight(json.loads(options.plan.read_bytes()), json.loads(options.metadata.read_bytes()))
    else:
        result = repair_plan(options.week, options.workbench_digest, options.ai_digest)
        options.plan.write_text(json.dumps(result))
