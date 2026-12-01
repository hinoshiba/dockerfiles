#!/usr/bin/env python3
"""Select PR validation images and the groups to publish on a master push."""
import argparse
import json
from pathlib import Path

from image_build import APPLE_PUBLISH_ACTION, IMAGES, affected, changed_paths, publish_groups


# These files can change the contents, platforms, or tags that reach a registry.
PUBLISH_INPUTS = {
    'scripts/image_build.py',
    'scripts/release_images.py',
    'scripts/build_apple_rootfs.py',
    'scripts/publish_apple_rootfs.py',
    '.github/workflows/publish_group.yml',
}
SCREEN_FIXTURES = {'tests/screen-vim-grid.sh', 'tests/screen-vim-grid.vim'}


def plan(repo, paths):
    if paths is None:
        return list(IMAGES), publish_groups(IMAGES)

    publish_paths = [path for path in paths
                     if path.startswith(('dockerfiles/', 'version/', APPLE_PUBLISH_ACTION)) or path in PUBLISH_INPUTS]
    validate_all = 'scripts/plan_image_changes.py' in paths
    screen_changed = not SCREEN_FIXTURES.isdisjoint(paths)
    compact_ai_changed = 'scripts/apple_rootfs_xz.py' in paths
    validate = [image for image in IMAGES
                if validate_all or (image == 'workbench' and screen_changed)
                or (image == 'claude-codex' and compact_ai_changed) or affected(repo, image, paths)]
    publish = [image for image in IMAGES if (image == 'claude-codex' and compact_ai_changed)
               or (publish_paths and affected(repo, image, publish_paths))]
    return validate, publish_groups(publish)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='Revision to compare with HEAD; omit to select all images')
    options = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    images, groups = plan(repo, changed_paths(repo, options.base))
    print('images=' + json.dumps(images, separators=(',', ':')))
    print('publish_groups=' + json.dumps(groups, separators=(',', ':')))
