import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import checked_pr_head as gate


HEAD = 'a' * 40
SKIP = ('build_test', gate.SKIPPED_MATRIX)


def fixture():
    jobs = []
    rows = {}
    runs = {}
    for job_id, (workflow, name) in enumerate(sorted(gate.REQUIRED | {SKIP}), 100):
        run_id = runs.setdefault(workflow, len(runs) + 10)
        result = 'SKIPPED' if name == gate.SKIPPED_MATRIX else 'SUCCESS'
        jobs.append(dict(__typename='CheckRun', workflowName=workflow, name=name, status='COMPLETED', conclusion=result,
                         detailsUrl=f'https://github.com/{gate.REPOSITORY}/actions/runs/{run_id}/job/{job_id}'))
        rows.setdefault(run_id, []).append(dict(name=name, id=job_id, run_id=run_id, run_attempt=1, head_sha=HEAD, status='completed',
                                                 conclusion=result.lower(), labels=[gate.HOSTED_RUNNERS.get(name, 'ubuntu-24.04')],
                                                 runner_name='hosted fixture', runner_group_name='GitHub Actions'))
    pr = dict(state='OPEN', isDraft=False, baseRefName='master', mergeable='MERGEABLE', headRefOid=HEAD,
              changedFiles=1, statusCheckRollup=jobs)
    api = {}
    for workflow, run_id in runs.items():
        path = f'repos/{gate.REPOSITORY}/actions/runs/{run_id}'
        api[path] = dict(name=workflow, path='.github/workflows/' + gate.WORKFLOWS[workflow], head_sha=HEAD,
                         event='pull_request', status='completed', conclusion='success', run_attempt=1,
                         pull_requests=[dict(number=13, head=dict(sha=HEAD), base=dict(ref='master'))])
        api[path + '/jobs?filter=latest&per_page=100'] = dict(total_count=len(rows[run_id]), jobs=rows[run_id])
    return pr, api


class CheckedPRHeadTests(unittest.TestCase):
    def test_planner_derives_named_builders_skips_and_optional_repair(self):
        for file, previous, expected in (
                ('docs/options.md', None, {SKIP}),
                ('docs/options.md', 'dockerfiles/rust/Dockerfile', {('build_test', 'builder (rust)')}),
                ('scripts/publish_apple_rootfs.py', None, {('build_test', 'builder (workbench + claude-codex)'),
                                                            ('Apple release repair drill', 'repair')})):
            listing = json.dumps(dict(filename=file, previous_filename=previous))
            with self.subTest(file=file, previous=previous), patch.object(gate.subprocess, 'check_output', return_value=listing):
                self.assertEqual(gate.expected_jobs(13, 1), gate.REQUIRED | expected)
                with self.assertRaisesRegex(ValueError, 'Incomplete'):
                    gate.expected_jobs(13, 2)

    def test_each_planned_job_requires_the_expected_workflow_and_conclusion(self):
        for defect in ('missing', 'cancelled', 'pending', 'failed', 'unexpected skip', 'spoofed workflow', 'duplicate', 'wrong repo'):
            pr, _ = fixture()
            checks = pr['statusCheckRollup']
            mac = next(c for c in checks if c['name'] == 'launcher (macos-15)')
            if defect == 'missing':
                checks.remove(mac)
            elif defect == 'duplicate':
                checks.append(mac.copy())
            elif defect == 'wrong repo':
                mac['detailsUrl'] = mac['detailsUrl'].replace(gate.REPOSITORY, 'example/other')
            elif defect == 'spoofed workflow':
                mac['workflowName'] = 'build_test'
            elif defect == 'pending':
                mac['status'] = 'QUEUED'
            else:
                mac['conclusion'] = {'failed': 'FAILURE', 'cancelled': 'CANCELLED', 'unexpected skip': 'SKIPPED'}[defect]
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                gate.reviewed_jobs(pr, gate.REQUIRED | {SKIP})
        pr, _ = fixture()
        with self.assertRaises(ValueError):
            gate.reviewed_jobs(pr, gate.REQUIRED | {('build_test', 'builder (rust)')})

    def test_run_evidence_and_final_head_are_bound_to_the_reviewed_commit(self):
        for defect in ('none', 'reviewed SHA', 'new head', 'reopened draft', 'stale run', 'same-named push',
                       'wrong PR', 'unknown PR', 'ambiguous PR', 'other base', 'unfinished run', 'missing REST job',
                       'dropped REST job', 'retained earlier pass', 'retained current job', 'foreign job',
                       'unassigned Mac', 'wrong Mac OS', 'restarted check'):
            pr, api = fixture()
            final = copy.deepcopy(pr)
            first_run = next(iter(api.values()))
            listing = next(item for item in api.values() if 'jobs' in item)
            if defect == 'new head':
                final['headRefOid'] = 'b' * 40
            elif defect == 'reopened draft':
                final['isDraft'] = True
            elif defect == 'stale run':
                first_run['head_sha'] = 'b' * 40
            elif defect == 'same-named push':
                first_run['event'] = 'push'
            elif defect == 'wrong PR':
                first_run['pull_requests'][0]['number'] = 14
            elif defect == 'unknown PR':
                first_run['pull_requests'].clear()
            elif defect == 'ambiguous PR':
                first_run['pull_requests'].append(dict(number=14))
            elif defect == 'other base':
                first_run['pull_requests'][0]['base']['ref'] = 'release'
            elif defect == 'unfinished run':
                first_run['status'] = 'in_progress'
            elif defect == 'missing REST job':
                listing['total_count'] += 1
            elif defect in ('dropped REST job', 'retained earlier pass', 'retained current job'):
                missing_job = listing['jobs'].pop()
                listing['total_count'] -= 1
                if defect != 'dropped REST job':
                    first_run['run_attempt'] = 2
                    missing_job['run_attempt'] = 2 if defect == 'retained current job' else 1
                    api[f'repos/{gate.REPOSITORY}/actions/jobs/{missing_job["id"]}'] = missing_job
            elif defect in ('unassigned Mac', 'wrong Mac OS'):
                mac = next(row for value in api.values() for row in value.get('jobs', []) if row['name'] == 'launcher (macos-15)')
                if defect == 'unassigned Mac':
                    mac['runner_name'] = ''
                else:
                    mac['labels'] = ['ubuntu-24.04']
            elif defect == 'foreign job':
                listing['jobs'][0]['head_sha'] = 'c' * 40
            elif defect == 'restarted check':
                final['statusCheckRollup'][0]['status'] = 'QUEUED'
            views = iter((pr, final))
            def gh(*args):
                return next(views) if args[0] == 'pr' else api[args[1]]
            reviewed = 'c' * 40 if defect == 'reviewed SHA' else HEAD
            with self.subTest(defect=defect), patch.object(gate, 'read_json', side_effect=gh), \
                    patch.object(gate, 'expected_jobs', return_value=gate.REQUIRED | {SKIP}):
                if defect in ('none', 'retained earlier pass'):
                    self.assertEqual(gate.checked_head(13, reviewed), HEAD)
                else:
                    with self.assertRaises(ValueError):
                        gate.checked_head(13, reviewed)


    def test_command_only_emits_a_sha_on_success(self):
        with patch.object(sys, 'argv', ['checked_pr_head', '13']), patch.object(gate, 'checked_head', return_value=HEAD), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            gate.main()
            self.assertEqual(output.getvalue(), HEAD + '\n')
        with patch.object(sys, 'argv', ['checked_pr_head', '13']), patch.object(gate, 'checked_head', side_effect=ValueError('pending')), \
                contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaisesRegex(SystemExit, 'pending'):
            gate.main()
        self.assertEqual(output.getvalue(), '')
