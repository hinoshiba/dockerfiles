#!/usr/bin/env python3
"""Select PR validation images and the groups to publish on a master push."""
import argparse
import json
from pathlib import Path
import subprocess

from image_build import APPLE_PUBLISH_ACTION, BUILDER_ACTION, COMPOSITES, IMAGES, affected, changed_paths, publish_groups


# These files can change the contents, platforms, or tags that reach a registry.
PUBLISH_INPUTS = {
    BUILDER_ACTION,
    'scripts/image_build.py',
    'scripts/release_images.py',
    'scripts/build_apple_rootfs.py',
    'scripts/publish_apple_rootfs.py',
    '.github/workflows/publish_group.yml',
}
SCREEN_FIXTURES = {'tests/screen-vim-grid.sh', 'tests/screen-vim-grid.vim'}
# GitHub reads these workflows at the event revision even when the publisher
# checks out a newer default-branch commit after waiting for the release lock.
NATIVE_PUBLISH_WORKFLOWS = frozenset({
    '.github/workflows/build_pr.yml', '.github/workflows/build_cron.yml', '.github/workflows/image_plan.yml',
    '.github/workflows/publish_selected_group.yml', '.github/workflows/publish_native_composites.yml',
})
COMPOSITE_RELEASE_INPUTS = NATIVE_PUBLISH_WORKFLOWS | {'scripts/apple_rootfs_xz.py', 'scripts/native_composite_release.py'}


def pull_request_base(repo, merge, head):
    # The base branch can advance after the event payload was created. Compare
    # the trees that actually participated in the checked-out GitHub test merge.
    result = subprocess.run(['git', 'rev-list', '--parents', '-1', 'HEAD', '--'], cwd=repo,
                            capture_output=True, text=True)
    if result.returncode:
        return None
    parents = result.stdout.split()
    if len(parents) == 3 and parents[0] == merge and parents[2] == head:
        return parents[1]
    return None


def plan(repo, paths):
    if paths is None:
        return list(IMAGES), publish_groups(IMAGES)

    publish_paths = [path for path in paths
                     if path.startswith(('dockerfiles/', 'version/', APPLE_PUBLISH_ACTION)) or path in PUBLISH_INPUTS]
    validate_all = not {'scripts/plan_image_changes.py', '.github/workflows/publish_selected_group.yml'}.isdisjoint(paths)
    screen_changed = not SCREEN_FIXTURES.isdisjoint(paths)
    release_targets = set(COMPOSITES) if not COMPOSITE_RELEASE_INPUTS.isdisjoint(paths) else set()
    composite_tests = any(path.startswith('.github/actions/verify-composite-image/') for path in paths)
    validate = [image for image in IMAGES
                if validate_all or (composite_tests and image in COMPOSITES) or (image == 'workbench' and screen_changed)
                or image in release_targets or affected(repo, image, paths)]
    publish = [image for image in IMAGES if image in release_targets
               or (publish_paths and affected(repo, image, publish_paths))]
    return validate, publish_groups(publish)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument('--base', help='Revision to compare with HEAD; omit to select all images')
    comparison.add_argument('--pr-merge', nargs=2, metavar=('MERGE_SHA', 'PR_HEAD_SHA'),
                            help='Use the base of this exact checked-out pull request test merge')
    options = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    base = pull_request_base(repo, *options.pr_merge) if options.pr_merge else options.base
    images, groups = plan(repo, changed_paths(repo, base))
    print('images=' + json.dumps(images, separators=(',', ':')))
    print('validation_groups=' + json.dumps(publish_groups(images), separators=(',', ':')))
    print('publish_groups=' + json.dumps(groups, separators=(',', ':')))
