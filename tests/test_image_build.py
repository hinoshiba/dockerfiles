import sys
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
from image_build import IMAGES, affected, build_args, build_layout, changed_paths


class ImageBuildTests(unittest.TestCase):
    def test_composites_use_checkout_versions(self):
        for image in ('workbench', 'claude-codex'):
            args = dict(value.split('=', 1) for value in build_args(REPO, image))
            for argument, language in [('RUST_VERSION', 'rust'), ('GO_VERSION', 'golang'),
                                       ('PYTHON_VERSION', 'python'), ('NODE_VERSION', 'node')]:
                self.assertEqual(args[argument], (REPO / 'version' / language / 'strict').read_text().strip())
                self.assertTrue(affected(REPO, image, [f'version/{language}/strict']))
            self.assertNotIn('raw.githubusercontent.com/hinoshiba/dockerfiles/master/version',
                             (REPO / 'dockerfiles' / image / 'Dockerfile').read_text())

    def test_base_image_dependencies_and_unrelated_changes(self):
        self.assertTrue(affected(REPO, 'research', ['version/ubuntu/strict']))
        self.assertTrue(affected(REPO, 'cvemaker', ['version/python/major']))
        self.assertFalse(affected(REPO, 'research', ['version/node/strict']))
        self.assertFalse(affected(REPO, 'workbench', ['docs/README.md']))
        self.assertFalse(affected(REPO, 'node', ['dockerfiles/node-other/Dockerfile']))
        self.assertTrue(affected(REPO, 'node', ['dockerfiles/node/Dockerfile']))
        self.assertTrue(affected(REPO, 'node', ['scripts/image_build.py']))

    def test_builds_select_the_context_and_stage_for_each_image(self):
        for image in IMAGES:
            context, dockerfile, stage = build_layout(REPO, image)
            self.assertTrue(dockerfile.is_file())
            if image in ('workbench', 'claude-codex'):
                self.assertEqual(context, REPO / 'dockerfiles')
                self.assertEqual(dockerfile, context / 'shared/Dockerfile')
                self.assertFalse(dockerfile.is_symlink())
                self.assertEqual(stage, image)
                self.assertIn(' AS ' + stage + '\n', dockerfile.read_text())
                self.assertTrue((context / 'shared/guest-init.sh').is_file())
            else:
                self.assertEqual(context, dockerfile.parent)
                self.assertEqual(stage, '')

    def test_invalid_version_fails_before_build(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / 'dockerfiles/test').mkdir(parents=True)
            (repo / 'version/node').mkdir(parents=True)
            (repo / 'dockerfiles/test/Dockerfile').write_text('FROM node:${strict}\n')
            (repo / 'version/node/strict').write_text('26.1; unexpected\n')
            with self.assertRaises(ValueError):
                build_args(repo, 'test')

    def test_image_plan_matches_dependency_sets(self):
        cases = [
            (['docs/options.md'], set()),
            (['dockerfiles/node/Dockerfile'], {'node'}),
            (['version/node/strict'], {'node', 'workbench', 'claude-codex'}),
            (['scripts/build_apple_rootfs.py'], {'workbench', 'claude-codex'}),
            (['scripts/publish_apple_rootfs.py'], {'workbench', 'claude-codex'}),
            (['tests/apple-rootfs-metadata-smoke.py'], {'workbench'}),
            (['tests/composite-image-smoke.sh'], {'workbench', 'claude-codex'}),
            (['tests/ai-toolchains-smoke.sh'], {'claude-codex'}),
            (['tests/ai-on-demand-smoke.sh'], {'claude-codex'}),
            (['dockerfiles/shared/guest-init.sh'], {'workbench', 'claude-codex'}),
            (['dockerfiles/.dockerignore'], {'workbench', 'claude-codex'}),
            (['tests/ai-on-demand-smoke.sh'], {'claude-codex'}),
            (['.github/workflows/image_plan.yml'], set(IMAGES)),
        ]
        for paths, expected in cases:
            with self.subTest(paths=paths):
                self.assertEqual({name for name in IMAGES if affected(REPO, name, paths)}, expected)

    def test_plan_output_distinguishes_full_and_empty_build(self):
        for extra, expected in (([], list(IMAGES)), (['--base', '0' * 40], list(IMAGES)),
                                (['--base', 'HEAD'], [])):
            output = subprocess.check_output([sys.executable, 'scripts/image_build.py', '--plan', *extra],
                                             cwd=REPO, text=True)
            key, value = output.strip().split('=', 1)
            self.assertEqual(key, 'images')
            self.assertEqual(json.loads(value), expected)

    def test_rename_counts_both_paths_and_missing_base_falls_back_to_full_build(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            def git(*args):
                subprocess.run(['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid',
                                '-c', 'commit.gpgsign=false', *args], cwd=repo, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            git('init')
            (repo / 'old').write_text('sample')
            git('add', '.')
            git('commit', '-m', 'base')
            git('mv', 'old', 'new with space')
            git('commit', '-m', 'rename')
            self.assertCountEqual(changed_paths(repo, 'HEAD^'), ['old', 'new with space'])
            self.assertIsNone(changed_paths(repo, '1' * 40))
