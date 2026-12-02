import json
from pathlib import Path
import subprocess
import sys
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
from image_build import IMAGES, publish_groups
from plan_image_changes import plan


class ImageChangePlanTests(unittest.TestCase):
    def assert_plan(self, paths, validation, published):
        images, groups = plan(REPO, paths)
        self.assertCountEqual(images, validation)
        self.assertEqual(groups, publish_groups([image for image in IMAGES if image in published]))

    def test_validation_changes_do_not_publish(self):
        cases = {
            '.github/workflows/build_test.yml': IMAGES,
            '.github/workflows/image_plan.yml': IMAGES,
            '.github/workflows/build_pr.yml': IMAGES,
            '.github/workflows/build_cron.yml': IMAGES,
            '.github/workflows/publish_selected_group.yml': IMAGES,
            'scripts/plan_image_changes.py': IMAGES,
            'tests/screen-vim-grid.sh': ['workbench'],
            'tests/screen-vim-grid.vim': ['workbench'],
            'tests/language-image-smoke.sh': ['golang', 'rust'],
            'tests/composite-image-smoke.sh': ['workbench', 'claude-codex'],
            'tests/ai-user-smoke.sh': ['claude-codex'],
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assert_plan([path], expected, [])

    def test_screen_workflow_and_packaged_profiles_together_publish_only_workbench(self):
        self.assert_plan(['.github/workflows/build_test.yml',
                          'dockerfiles/workbench/dotfiles/screenrc', 'dockerfiles/workbench/dotfiles/vimrc',
                          'docs/workbench/setup.md', 'tests/screen-vim-grid.sh', 'tests/screen-vim-grid.vim'],
                         IMAGES, ['workbench'])

    def test_native_release_rollout_only_republishes_the_two_composites(self):
        self.assert_plan(['.github/workflows/build_pr.yml', '.github/workflows/build_cron.yml',
                          '.github/workflows/publish_selected_group.yml', '.github/workflows/publish_native_composites.yml',
                          'scripts/plan_image_changes.py', 'scripts/native_composite_release.py'],
                         IMAGES, ['workbench', 'claude-codex'])

    def test_composite_smoke_edits_only_validate_the_two_composites(self):
        self.assert_plan(['.github/actions/verify-composite-image/action.yml'], ['workbench', 'claude-codex'], [])

    def test_build_and_publisher_inputs_select_all_their_dependents(self):
        composites = ['workbench', 'claude-codex']
        cases = {
            'dockerfiles/workbench/dotfiles/screenrc': ['workbench'],
            'dockerfiles/node/Dockerfile': ['node'],
            'version/node/strict': ['node', *composites],
            'dockerfiles/shared/guest-init.sh': composites,
            'dockerfiles/.dockerignore': composites,
            'scripts/build_apple_rootfs.py': composites,
            'scripts/apple_rootfs_xz.py': ['claude-codex'],
            'scripts/publish_apple_rootfs.py': composites,
            'scripts/native_composite_release.py': composites,
            '.github/workflows/publish_native_composites.yml': composites,
            '.github/actions/publish-apple-rootfs/action.yml': composites,
            '.github/actions/publish-apple-rootfs/metadata.py': composites,
            '.github/workflows/repair_apple_rootfs.yml': [],
            'scripts/repair_apple_rootfs.py': [],
            'tests/test_compact_bake_metadata.py': [],
            '.github/workflows/publish_group.yml': IMAGES,
            'scripts/release_images.py': IMAGES,
            'scripts/image_build.py': IMAGES,
            'docs/workbench/setup.md': [],
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assert_plan([path], expected, expected)

    def test_workflow_command_emits_empty_and_unconditional_plans(self):
        for base, expected in [('HEAD', []), ('0' * 40, list(IMAGES))]:
            with self.subTest(base=base):
                output = subprocess.check_output([sys.executable, 'scripts/plan_image_changes.py',
                                                  '--base', base], cwd=REPO, text=True)
                values = dict(line.split('=', 1) for line in output.splitlines())
                self.assertEqual(json.loads(values['images']), expected)
                self.assertEqual(json.loads(values['validation_groups']), publish_groups(expected))
                self.assertEqual(json.loads(values['publish_groups']), publish_groups(expected))
