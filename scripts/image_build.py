#!/usr/bin/env python3
"""Use checkout versions for local builds and CI, including composite images."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess


TOOLCHAINS = {
    'RUST_VERSION': ('rust', 'strict'),
    'GO_VERSION': ('golang', 'strict'),
    'PYTHON_VERSION': ('python', 'strict'),
    'PYTHON_MAJOR': ('python', 'major'),
    'NODE_VERSION': ('node', 'strict'),
}

# Only these images are published by the PR and push workflows.
IMAGES = ('workbench', 'golang', 'rust', 'python', 'node', 'research', 'cvemaker', 'claude-codex')


COMPOSITES = ('workbench', 'claude-codex')
APPLE_PUBLISH_ACTION = '.github/actions/publish-apple-rootfs/'
BUILDER_ACTION = '.github/actions/setup-image-builder/action.yml'


def build_layout(repo, image):
    directory = repo / 'dockerfiles' / image
    if image in COMPOSITES:
        return directory.parent, directory.parent / 'shared/Dockerfile', image
    return directory, directory / 'Dockerfile', ''


def version_inputs(repo, image):
    _, path, _ = build_layout(repo, image)
    dockerfile = path.read_text()
    base = next(line for line in dockerfile.splitlines() if line.startswith('FROM ')).split()[1]
    match = re.fullmatch(r'([^:]+):\$\{([^}]+)\}', base)
    inputs = {match[2]: (match[1], match[2])} if match else {}
    for argument, source in TOOLCHAINS.items():
        if re.search(r'^ARG ' + argument + r'(?:=|$)', dockerfile, re.MULTILINE):
            inputs[argument] = source
    return inputs


def build_args(repo, image):
    result = []
    for argument, (language, kind) in version_inputs(repo, image).items():
        value = (repo / 'version' / language / kind).read_text().strip()
        if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)*', value):
            raise ValueError(f'Invalid version/{language}/{kind}: {value!r}')
        result.append(f'{argument}={value}')
    return result


def affected(repo, image, paths):
    versions = {f'version/{language}/{kind}' for language, kind in version_inputs(repo, image).values()}
    shared = {BUILDER_ACTION, 'scripts/image_build.py', '.github/workflows/build_test.yml',
              '.github/workflows/build_pr.yml', '.github/workflows/build_cron.yml',
              '.github/workflows/image_plan.yml', '.github/workflows/publish_group.yml',
              'scripts/release_images.py'}
    if image in COMPOSITES:
        if any(path.startswith(('dockerfiles/shared/', APPLE_PUBLISH_ACTION)) for path in paths):
            return True
        shared.update(('tests/composite-image-smoke.sh', 'dockerfiles/.dockerignore',
                       'scripts/build_apple_rootfs.py', 'scripts/publish_apple_rootfs.py'))
    if image in ('golang', 'rust'):
        shared.add('tests/language-image-smoke.sh')
    if image == 'node':
        shared.add('tests/node-image-smoke.sh')
    if image == 'workbench':
        shared.update(('tests/workbench-image-smoke.sh', 'tests/apple-rootfs-metadata-smoke.py'))
    if image == 'claude-codex':
        shared.update(('tests/ai-user-smoke.sh', 'tests/ai-on-demand-smoke.sh', 'tests/ai-toolchains-smoke.sh'))
    return any(path.startswith(f'dockerfiles/{image}/') or path in versions | shared for path in paths)


def publish_groups(images):
    composites = [image for image in images if image in COMPOSITES]
    groups = [{'lock': 'composites', 'images': composites}] if composites else []
    groups.extend({'lock': image, 'images': [image]} for image in images if image not in COMPOSITES)
    return groups


def changed_paths(repo, base):
    if not base or base == '0' * 40:
        return None
    # A force push can make the previous commit unreachable from a fresh checkout.
    # Rebuild all images when dependency comparison is unavailable.
    exists = subprocess.run(['git', 'cat-file', '-e', base + '^{commit}'], cwd=repo,
                            stderr=subprocess.DEVNULL)
    if exists.returncode:
        return None
    paths = subprocess.check_output(['git', 'diff', '--no-renames', '--name-only', '-z',
                                     base, 'HEAD', '--'], cwd=repo)
    return [os.fsdecode(path) for path in paths.split(b'\0') if path]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', nargs='?')
    parser.add_argument('--plan', action='store_true', help='Emit the CI matrix as a JSON image list')
    parser.add_argument('--publish-groups', action='store_true', help='Also group the selected images by release builder')
    parser.add_argument('--base', help='Git revision to compare with HEAD; omit to build unconditionally')
    options = parser.parse_args()
    if bool(options.image) == options.plan:
        parser.error('specify one image or --plan')
    repo = Path(__file__).resolve().parents[1]
    paths = changed_paths(repo, options.base)
    if options.plan:
        images = [image for image in IMAGES if paths is None or affected(repo, image, paths)]
        print('images=' + json.dumps(images, separators=(',', ':')))
        if options.publish_groups:
            print('publish_groups=' + json.dumps(publish_groups(images), separators=(',', ':')))
        return
    context, dockerfile, target = build_layout(repo, options.image)
    print('context=' + str(context.relative_to(repo)))
    print('dockerfile=' + str(dockerfile.relative_to(repo)))
    print('target=' + target)
    changed = paths is None or affected(repo, options.image, paths)
    print('changed=' + str(changed).lower())
    print('build_args<<DOCKERFILES_BUILD_ARGS')
    print('\n'.join(build_args(repo, options.image)))
    print('DOCKERFILES_BUILD_ARGS')


if __name__ == '__main__':
    main()
