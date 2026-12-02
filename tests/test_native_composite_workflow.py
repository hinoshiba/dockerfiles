"""Keep release coordination across reusable workflows and failed-job retries."""
from pathlib import Path
import unittest


WORKFLOWS = Path(__file__).resolve().parents[1] / '.github/workflows'


class NativeWorkflowTests(unittest.TestCase):
    def test_composites_share_one_queue_with_repairs_and_legacy_releases(self):
        router = (WORKFLOWS / 'publish_selected_group.yml').read_text()
        for entry in ('build_pr.yml', 'build_cron.yml'):
            self.assertIn('uses: ./.github/workflows/publish_selected_group.yml', (WORKFLOWS / entry).read_text())
        self.assertIn("if: inputs.lock == 'composites'\n    uses: ./.github/workflows/publish_native_composites.yml", router)
        self.assertIn("if: inputs.lock != 'composites'\n    uses: ./.github/workflows/publish_group.yml", router)
        self.assertNotIn('concurrency:', router)

        native = (WORKFLOWS / 'publish_native_composites.yml').read_text()
        self.assertIn('\nconcurrency:\n  group: publish-composites\n  queue: max\n', native.split('\njobs:\n')[0])
        self.assertIn('group: publish-composites', (WORKFLOWS / 'repair_apple_rootfs.yml').read_text())
        self.assertIn('group: publish-${{ inputs.lock }}', (WORKFLOWS / 'publish_group.yml').read_text())

    def test_failed_jobs_can_reuse_exact_outputs_from_an_earlier_attempt(self):
        native = (WORKFLOWS / 'publish_native_composites.yml').read_text()
        select, rest = native.split('\n  build:\n')
        build, rest = rest.split('\n  promote:\n')
        promote, volumes = rest.split('\n  volumes:\n')
        self.assertIn('needs: select', build)
        self.assertIn('needs: [select, build]', promote)
        self.assertIn('needs: [select, promote]', volumes)
        self.assertEqual(native.count('date -u +%Y%U'), 1)
        self.assertIn('date -u +%Y%U', select)
        for job in (build, promote, volumes):
            self.assertIn('ref: ${{ needs.select.outputs.source }}', job)
            self.assertIn('WEEK: ${{ needs.select.outputs.week }}', job)
        self.assertIn('name: native-composite-${{ github.run_id }}-${{ matrix.arch }}\n', build)
        self.assertIn('overwrite: true', build)
        self.assertIn('pattern: native-composite-${{ github.run_id }}-*\n', promote)
        self.assertIn('PREVIOUS: ${{ needs.select.outputs.previous }}', promote)
        self.assertIn('--out "$RUNNER_TEMP/canonical-digests"', promote)
        self.assertIn('"$RUNNER_TEMP/canonical-digests" >> "$GITHUB_OUTPUT"', promote)
        self.assertIn('Canonical indexes for source', promote)
        self.assertIn('"$GITHUB_STEP_SUMMARY"', promote)
        for field in ('workbench-digest', 'ai-digest'):
            self.assertIn(field + ': ${{ needs.promote.outputs.' + field + ' }}', volumes)
        self.assertNotIn('docker/bake-action', volumes)

    def test_native_bake_receipts_project_only_two_immutable_digest_fields(self):
        native = (WORKFLOWS / 'publish_native_composites.yml').read_text()
        for arch, runner in [('amd64', 'ubuntu-24.04'), ('arm64', 'ubuntu-24.04-arm')]:
            self.assertIn(f'arch: {arch}\n            runner: {runner}\n', native)
        self.assertNotIn('setup-qemu', native)
        self.assertEqual(native.count('uses: docker/bake-action'), 1)
        references = [line.strip() for line in native.splitlines() if 'steps.bake.outputs.metadata' in line]
        self.assertCountEqual(references, [
            "WORKBENCH_DIGEST: ${{ fromJSON(steps.bake.outputs.metadata || '{}')['workbench']['containerimage.digest'] }}",
            "AI_DIGEST: ${{ fromJSON(steps.bake.outputs.metadata || '{}')['claude-codex']['containerimage.digest'] }}",
        ])
