#!/usr/bin/env python3
"""Report the compressed arm64 OCI layers needed to pull both composite images."""
import argparse
import json
from pathlib import PurePosixPath
import subprocess
import tarfile


def layers(image):
    inspected = json.loads(subprocess.check_output(['container', 'image', 'inspect', image]))[0]
    variant = next(entry for entry in inspected['variants']
                   if entry['platform']['os'] == 'linux' and entry['platform']['architecture'] == 'arm64')
    algorithm, digest = variant['digest'].split(':', 1)
    manifest_path = PurePosixPath('blobs', algorithm, digest)
    command = ['container', 'image', 'save', '--platform', 'linux/arm64', image]
    manifest = None
    with subprocess.Popen(command, stdout=subprocess.PIPE) as export:
        with tarfile.open(fileobj=export.stdout, mode='r|') as archive:
            for member in archive:
                if PurePosixPath(member.name) == manifest_path:
                    manifest = json.load(archive.extractfile(member))
        if export.wait():
            raise RuntimeError(f'Could not export {image}')
    if manifest is None:
        raise ValueError(f'Manifest missing for {image}')
    return {entry['digest']: entry['size'] for entry in manifest['layers']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workbench')
    parser.add_argument('ai')
    args = parser.parse_args()
    workbench, ai = layers(args.workbench), layers(args.ai)
    shared = sum(ai[digest] for digest in workbench.keys() & ai.keys())
    print(json.dumps({
        'workbench_bytes': sum(workbench.values()),
        'ai_bytes': sum(ai.values()),
        'shared_bytes': shared,
        'ai_after_workbench_bytes': sum(ai.values()) - shared,
        'unique_pair_bytes': sum(workbench.values()) + sum(ai.values()) - shared,
    }, indent=2))


if __name__ == '__main__':
    main()
