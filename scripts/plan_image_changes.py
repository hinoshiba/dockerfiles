#!/usr/bin/env python3
"""Select PR validation images and the groups to publish on a master push."""
import argparse
import json
from pathlib import Path

from image_build import APPLE_PUBLISH_ACTION, COMPOSITES, IMAGES, affected, changed_paths, publish_groups


# These files can change the contents, platforms, or tags that reach a registry.
PUBLISH_INPUTS = {
    'scripts/image_build.py',
    'scripts/release_images.py',
    'scripts/build_apple_rootfs.py',
    'scripts/publish_apple_rootfs.py',
    '.github/workflows/publish_group.yml',
}
SCREEN_FIXTURES = {'tests/screen-vim-grid.sh', 'tests/screen-vim-grid.vim'}
NATIVE_RELEASE = {'scripts/native_composite_release.py', '.github/workflows/publish_native_composites.yml'}


def plan(repo, paths):
    if paths is None:
        return list(IMAGES), publish_groups(IMAGES)

    publish_paths = [path for path in paths
                     if path.startswith(('dockerfiles/', 'version/', APPLE_PUBLISH_ACTION)) or path in PUBLISH_INPUTS]
    validate_all = not {'scripts/plan_image_changes.py', '.github/workflows/publish_selected_group.yml'}.isdisjoint(paths)
    screen_changed = not SCREEN_FIXTURES.isdisjoint(paths)
    release_targets = set(COMPOSITES) if not NATIVE_RELEASE.isdisjoint(paths) else set()
    if 'scripts/apple_rootfs_xz.py' in paths:
        release_targets.add('claude-codex')
    composite_tests = any(path.startswith('.github/actions/verify-composite-image/') for path in paths)
    validate = [image for image in IMAGES
                if validate_all or (composite_tests and image in COMPOSITES) or (image == 'workbench' and screen_changed)
                or image in release_targets or affected(repo, image, paths)]
    publish = [image for image in IMAGES if image in release_targets
               or (publish_paths and affected(repo, image, publish_paths))]
    return validate, publish_groups(publish)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='Revision to compare with HEAD; omit to select all images')
    options = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    images, groups = plan(repo, changed_paths(repo, options.base))
    print('images=' + json.dumps(images, separators=(',', ':')))
    print('validation_groups=' + json.dumps(publish_groups(images), separators=(',', ':')))
    print('publish_groups=' + json.dumps(groups, separators=(',', ':')))
