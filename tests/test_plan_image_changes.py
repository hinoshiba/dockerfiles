import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
from image_build import COMPOSITES, IMAGES, changed_paths, publish_groups
from plan_image_changes import EVENT_PLANNERS, NATIVE_PUBLISH_CONTRACT, plan, pull_request_base, push_generation


class ImageChangePlanTests(unittest.TestCase):
    def assert_plan(self, paths, validation, published):
        images, groups = plan(REPO, paths)
        self.assertCountEqual(images, validation)
        self.assertEqual(groups, publish_groups([image for image in IMAGES if image in published]))

    def test_validation_changes_do_not_publish(self):
        cases = {
            '.github/workflows/build_test.yml': IMAGES,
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

    def test_every_native_publish_contract_change_enqueues_both_composites(self):
        for path in NATIVE_PUBLISH_CONTRACT:
            with self.subTest(path=path):
                validation = COMPOSITES if path.endswith('/publish_native_composites.yml') else IMAGES
                published = IMAGES if path == 'scripts/image_build.py' else COMPOSITES
                self.assert_plan([path], validation, published)

    def test_composite_smoke_edits_only_validate_the_two_composites(self):
        self.assert_plan(['.github/actions/verify-composite-image/action.yml'], ['workbench', 'claude-codex'], [])

    def test_build_and_publisher_inputs_select_all_their_dependents(self):
        composites = ['workbench', 'claude-codex']
        cases = {
            '.github/actions/setup-image-builder/action.yml': list(IMAGES),
            'dockerfiles/workbench/dotfiles/screenrc': ['workbench'],
            'dockerfiles/node/Dockerfile': ['node'],
            'version/node/strict': ['node', *composites],
            'dockerfiles/shared/guest-init.sh': composites,
            'dockerfiles/.dockerignore': composites,
            'scripts/build_apple_rootfs.py': composites,
            'scripts/apple_rootfs_xz.py': composites,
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

    def test_pr_merge_excludes_new_base_changes_and_keeps_every_pr_change(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / 'checkout'
            checkout.mkdir()

            def git(*args):
                return subprocess.check_output(['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid',
                                                '-c', 'commit.gpgsign=false', '-c', 'advice.detachedHead=false', *args],
                                               cwd=checkout, text=True).strip()

            def commit_file(path):
                file = checkout / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
                git('add', path)
                git('commit', '-qm', path)
                return git('rev-parse', 'HEAD')

            git('init', '-q', '-b', 'main')
            event_base = commit_file('README.md')
            git('checkout', '-qb', 'feature')
            docs_head = commit_file('docs/host.md')
            git('checkout', '-q', 'main')
            actual_base = commit_file('.github/workflows/build_test.yml')
            git('checkout', '--detach', '-q', actual_base)
            git('merge', '-q', '--no-ff', '--no-edit', docs_head)
            merge = git('rev-parse', 'HEAD')
            self.assertCountEqual(plan(REPO, changed_paths(checkout, event_base))[0], IMAGES)
            self.assertEqual(pull_request_base(checkout, merge, docs_head), actual_base)
            self.assertEqual(plan(REPO, changed_paths(checkout, actual_base))[0], [])
            for checkout_sha, pr_head in [(event_base, docs_head), (merge, event_base), (merge, '')]:
                self.assertIsNone(pull_request_base(checkout, checkout_sha, pr_head))

            git('checkout', '-q', 'feature')
            image_head = commit_file('dockerfiles/node/Dockerfile')
            self.assertIsNone(pull_request_base(checkout, image_head, image_head))
            git('checkout', '--detach', '-q', actual_base)
            git('merge', '-q', '--no-ff', '--no-edit', image_head)
            new_merge = git('rev-parse', 'HEAD')
            base = pull_request_base(checkout, new_merge, image_head)
            self.assertCountEqual(changed_paths(checkout, base), ['docs/host.md', 'dockerfiles/node/Dockerfile'])
            self.assertEqual(plan(REPO, changed_paths(checkout, base))[0], ['node'])

            shallow = Path(temporary) / 'shallow'
            git('clone', '--quiet', '--depth=1', checkout.as_uri(), str(shallow))
            self.assertEqual(subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=shallow, text=True).strip(),
                             new_merge)
            self.assertIsNone(pull_request_base(shallow, new_merge, image_head))

    def test_generation_distinguishes_event_planners_actions_and_workflows(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary)

            def git(*args):
                return subprocess.check_output(['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid',
                                                '-c', 'commit.gpgsign=false', *args], cwd=checkout, text=True).strip()

            def update(path, content):
                file = checkout / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(content)
                git('add', path)

            git('init', '-q', '-b', 'master')
            workflow = '.github/workflows/publish_native_composites.yml'
            for path in (workflow, *EVENT_PLANNERS):
                update(path, 'original')
            git('commit', '-qm', 'initial')
            original = git('rev-parse', 'HEAD')
            first_generation = previous = push_generation(checkout, original)
            for path in (*EVENT_PLANNERS, '.github/actions/setup-image-builder/action.yml', workflow):
                update(path, 'replacement')
                git('commit', '-qm', path)
                current = push_generation(checkout, git('rev-parse', 'HEAD'))
                self.assertNotEqual(current, previous, path)
                previous = current
            git('update-index', '--chmod=+x', EVENT_PLANNERS[0])
            git('commit', '-qm', 'executable mode')
            current = push_generation(checkout, git('rev-parse', 'HEAD'))
            self.assertNotEqual(current, previous)
            previous = current
            update('dockerfiles/workbench/README.md', 'new guest context')
            git('commit', '-qm', 'guest')
            self.assertEqual(push_generation(checkout, git('rev-parse', 'HEAD')), previous)
            self.assertEqual(push_generation(checkout, original), first_generation)

    def test_workflow_command_emits_empty_and_unconditional_plans(self):
        for base, expected in [('HEAD', []), ('0' * 40, list(IMAGES))]:
            with self.subTest(base=base):
                output = subprocess.check_output([sys.executable, 'scripts/plan_image_changes.py',
                                                  '--base', base], cwd=REPO, text=True)
                values = dict(line.split('=', 1) for line in output.splitlines())
                self.assertEqual(json.loads(values['images']), expected)
                self.assertEqual(json.loads(values['validation_groups']), publish_groups(expected))
                self.assertEqual(json.loads(values['publish_groups']), publish_groups(expected))
