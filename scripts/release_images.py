#!/usr/bin/env python3
"""Generate the Buildx Bake targets for one group of release images."""
import argparse
import datetime
import json
from pathlib import Path

from image_build import IMAGES, build_args, build_layout


def release_plan(repo, images, namespace, week):
    targets = {}
    for image in images:
        if image not in IMAGES:
            raise ValueError(f'Unknown release image: {image}')
        context, dockerfile, stage = build_layout(repo, image)
        target = {
            'context': str(context.relative_to(repo)),
            'dockerfile': str(dockerfile.relative_to(context)),
            'args': dict(arg.split('=', 1) for arg in build_args(repo, image)),
            'platforms': ['linux/amd64', 'linux/arm64'],
            'tags': [f'{namespace}/{image}:latest', f'{namespace}/{image}:{week}'],
        }
        if stage:
            target['target'] = stage
        targets[image] = target
    return {'group': {'default': {'targets': list(targets)}}, 'target': targets}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--images', required=True, help='JSON array of image names from the release matrix')
    parser.add_argument('--namespace', default='hinoshiba')
    parser.add_argument('--week', default=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%U'))
    args = parser.parse_args()
    images = json.loads(args.images)
    if not isinstance(images, list) or not images:
        parser.error('--images must contain a non-empty JSON array')
    print(json.dumps(release_plan(Path(__file__).resolve().parents[1], images, args.namespace, args.week)))
