import json
from pathlib import Path
import subprocess
import sys
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
from image_build import IMAGES, build_args, publish_groups
from release_images import release_plan


class ReleaseImagesTests(unittest.TestCase):
    def test_images_with_shared_stages_use_one_publisher(self):
        cases = [
            ([], []),
            (['workbench'], [{'lock': 'composites', 'images': ['workbench']}]),
            (['claude-codex'], [{'lock': 'composites', 'images': ['claude-codex']}]),
            (['workbench', 'node', 'claude-codex'], [
                {'lock': 'composites', 'images': ['workbench', 'claude-codex']},
                {'lock': 'node', 'images': ['node']},
            ]),
        ]
        for selected, expected in cases:
            with self.subTest(selected=selected):
                self.assertEqual(publish_groups(selected), expected)

    def test_release_targets_keep_paths_pins_platforms_and_both_tags(self):
        for batch in publish_groups(IMAGES):
            plan = release_plan(REPO, batch['images'], 'fixture', '202648')
            self.assertEqual(plan['group']['default']['targets'], batch['images'])
            for image in batch['images']:
                target = plan['target'][image]
                dockerfile = REPO / target['context'] / target['dockerfile']
                self.assertTrue(dockerfile.is_file())
                self.assertFalse(dockerfile.is_symlink())
                self.assertEqual(target.get('target'), image if batch['lock'] == 'composites' else None)
                self.assertEqual(target['tags'], [f'fixture/{image}:latest', f'fixture/{image}:202648'])
                self.assertEqual(target['platforms'], ['linux/amd64', 'linux/arm64'])
                self.assertEqual(target['args'], dict(arg.split('=', 1) for arg in build_args(REPO, image)))

    def test_unchanged_checkout_has_no_publish_jobs(self):
        output = subprocess.check_output(
            [sys.executable, 'scripts/image_build.py', '--plan', '--publish-groups', '--base', 'HEAD'],
            cwd=REPO, text=True)
        self.assertEqual(dict(line.split('=', 1) for line in output.splitlines()),
                         {'images': '[]', 'publish_groups': '[]'})

    def test_cli_can_publish_a_single_image(self):
        selected = ['claude-codex']
        plan = subprocess.check_output(
            [sys.executable, 'scripts/release_images.py', '--images', json.dumps(selected)], cwd=REPO, text=True)
        self.assertEqual(list(json.loads(plan)['target']), selected)
