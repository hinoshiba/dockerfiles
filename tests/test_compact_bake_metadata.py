"""Keep the supplemental publisher input within the Linux per-environment-string limit."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ACTION = Path(__file__).resolve().parents[1] / '.github/actions/publish-apple-rootfs'
WORKBENCH = 'sha256:' + 'a' * 64
AI = 'sha256:' + 'b' * 64


class CompactMetadataTests(unittest.TestCase):
    def run_action_input(self, plan, workbench='', ai=''):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / 'release-plan.json'
            file.write_text(json.dumps({'target': dict.fromkeys(plan, {})}))
            return subprocess.run([sys.executable, ACTION / 'metadata.py', file], text=True, capture_output=True,
                                  env=dict(os.environ, WORKBENCH_DIGEST=workbench, AI_DIGEST=ai))

    def test_large_multi_target_bake_provenance_is_not_an_environment_input(self):
        result = {name: {'containerimage.digest': digest, 'buildx.build.provenance': 'x' * 100_000}
                  for name, digest in (('workbench', WORKBENCH), ('claude-codex', AI))}
        self.assertGreater(len(json.dumps(result)), 131_072)
        response = self.run_action_input(result, result['workbench']['containerimage.digest'],
                                         result['claude-codex']['containerimage.digest'])
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(json.loads(response.stdout), {name: {'containerimage.digest': data['containerimage.digest']}
                                                       for name, data in result.items()})
        self.assertLess(len(response.stdout), 256)

    def test_release_workflow_projects_only_digest_fields_before_starting_a_process(self):
        workflow = ACTION.parents[1] / 'workflows/publish_group.yml'
        references = [line.strip() for line in workflow.read_text().splitlines()
                      if 'steps.bake.outputs.metadata' in line]
        self.assertCountEqual(references, [
            "workbench-digest: ${{ fromJSON(steps.bake.outputs.metadata)['workbench']['containerimage.digest'] }}",
            "ai-digest: ${{ fromJSON(steps.bake.outputs.metadata)['claude-codex']['containerimage.digest'] }}",
        ])

    def test_individual_or_invalid_selections(self):
        for targets, workbench, ai, ok in (
                (['workbench'], WORKBENCH, '', True), (['claude-codex'], '', AI, True),
                (['workbench', 'claude-codex'], WORKBENCH, '', False),
                (['workbench', 'claude-codex'], WORKBENCH, AI + '\n', False),
                (['workbench'], WORKBENCH, AI, False), (['python'], '', '', False)):
            with self.subTest(targets=targets, ai=ai):
                response = self.run_action_input(targets, workbench, ai)
                self.assertEqual(response.returncode == 0, ok, response.stderr)
                if not ok:
                    self.assertEqual(response.stdout, '')
