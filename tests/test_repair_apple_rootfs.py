from pathlib import Path
import sys
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
from publish_apple_rootfs import INDEX, MANIFEST, descriptor, encode, find_volume
from repair_apple_rootfs import preflight, repair_plan


class AppleReleaseRepairTests(unittest.TestCase):
    def test_plan_only_accepts_pinned_original_digests_and_week(self):
        digest = 'sha256:' + 'a' * 64
        self.assertEqual(repair_plan('202648', digest, ''), {'target': {'workbench': {
            'tags': ['hinoshiba/workbench:latest', 'hinoshiba/workbench:202648']}}})
        self.assertEqual(set(repair_plan('202600', digest, digest)['target']), {'workbench', 'claude-codex'})
        for week, workbench, ai in [('202654', digest, ''), ('latest', digest, digest),
                                    ('202648', 'latest', digest), ('202648', digest, 'x'),
                                    ('202648', '', digest)]:
            with self.subTest(week=week, workbench=workbench, ai=ai), self.assertRaises(ValueError):
                repair_plan(week, workbench, ai)

    def test_preflight_rejects_foreign_tags_before_accessing_registry(self):
        digest = 'sha256:' + 'a' * 64
        plan = repair_plan('202648', digest, '')
        plan['target']['workbench']['tags'][0] = 'example.test/workbench:latest'
        with patch('repair_apple_rootfs.recipe_digest') as recipe, self.assertRaises(ValueError):
            preflight(plan, {'workbench': {'containerimage.digest': digest}})
        recipe.assert_not_called()

    def test_checks_both_targets_and_stops_on_a_stale_second_tag_before_any_writes(self):
        manifests = {}
        tags = {}
        metadata = {}
        subjects = {}
        for name in ('workbench', 'claude-codex'):
            subject = dict(descriptor(name.encode(), MANIFEST), platform={'os': 'linux', 'architecture': 'arm64'})
            data = encode({'mediaType': INDEX, 'manifests': [subject]})
            digest = descriptor(data, INDEX)['digest']
            repository = 'docker.io/hinoshiba/' + name
            manifests[repository + '@' + digest] = data
            subjects[repository + '@' + subject['digest']] = subject['digest']
            metadata[name] = {'containerimage.digest': digest}
            for tag in ('latest', '202648'):
                tags[f'{repository}:{tag}'] = digest
        plan = repair_plan('202648', metadata['workbench']['containerimage.digest'],
                           metadata['claude-codex']['containerimage.digest'])

        def read_only_registry(*command):
            if command[:3] == ('manifest', 'fetch', '--descriptor'):
                return encode({'digest': tags[command[-1]]})
            if command[:2] == ('manifest', 'fetch'):
                return manifests[command[-1]]
            if command[0] == 'discover':
                return encode({'digest': subjects[command[-1]], 'referrers': []})
            self.fail(f'Unexpected registry command during preflight: {command}')

        with patch('repair_apple_rootfs.recipe_digest', return_value='test-recipe'), \
                patch('publish_apple_rootfs.oras', side_effect=read_only_registry) as registry, \
                patch('repair_apple_rootfs.find_volume', wraps=find_volume) as inspect_volume:
            preflight(plan, metadata)
            self.assertEqual([call.kwargs for call in inspect_volume.call_args_list], [{'allow_compact': True}] * 2)
            self.assertTrue(all(any(call.args[-1] == tag for call in registry.call_args_list) for tag in tags))
            stale = encode({'mediaType': INDEX, 'manifests': []})
            other = descriptor(stale, INDEX)['digest']
            tags['docker.io/hinoshiba/claude-codex:202648'] = other
            manifests['docker.io/hinoshiba/claude-codex@' + other] = stale
            with self.assertRaisesRegex(RuntimeError, 'changed since'):
                preflight(plan, metadata)
