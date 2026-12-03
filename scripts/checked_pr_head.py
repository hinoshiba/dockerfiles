#!/usr/bin/env python3
"""Print the tested head of an open, mergeable PR after checking GitHub's job evidence."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

from image_build import publish_groups
from plan_image_changes import plan


ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = 'hinoshiba/dockerfiles'
WORKFLOWS = {
    'runtime checks': 'runtime_checks.yml',
    'version file check': 'version_file_check.yml',
    'build_test': 'build_test.yml',
    'Apple release repair drill': 'check_apple_release_repair.yml',
}
HOSTED_RUNNERS = {'launcher (macos-15)': 'macos-15', 'launcher (ubuntu-24.04)': 'ubuntu-24.04'}
REQUIRED = {
    *(('runtime checks', name) for name in HOSTED_RUNNERS),
    ('version file check', 'file_check'), ('build_test', 'plan / plan'),
}
SKIPPED_MATRIX = "builder (${{ join(matrix.images, ' + ') }})"
REPAIR_INPUTS = {
    '.github/workflows/check_apple_release_repair.yml', '.github/workflows/repair_apple_rootfs.yml',
    'scripts/publish_apple_rootfs.py', 'scripts/repair_apple_rootfs.py', 'tests/apple-rootfs-repair-smoke.py',
}
JOB_URL = re.compile(r'https://github\.com/hinoshiba/dockerfiles/actions/runs/([1-9][0-9]*)/job/([1-9][0-9]*)')
FIELDS = 'state,isDraft,baseRefName,mergeable,headRefOid,changedFiles,statusCheckRollup'


def read_json(*args):
    if args[0] == 'api':
        args = ('api', '--hostname', 'github.com', *args[1:])
    output = subprocess.check_output(['gh', *args], text=True)
    return json.loads(output)


def expected_jobs(number, changed_count):
    endpoint = f'repos/{REPOSITORY}/pulls/{number}/files?per_page=100'
    lines = subprocess.check_output(['gh', 'api', '--hostname', 'github.com', '--paginate', endpoint, '--jq',
                                     '.[] | {filename, previous_filename} | @json'], text=True)
    files = [json.loads(line) for line in lines.splitlines()]
    if len(files) != changed_count:
        raise ValueError('Incomplete PR file listing')
    paths = {row['filename'] for row in files}
    paths.update(row['previous_filename'] for row in files if row.get('previous_filename'))
    images, _ = plan(ROOT, paths)
    builders = {'builder (' + ' + '.join(group['images']) + ')' for group in publish_groups(images)}
    expected = REQUIRED | {('build_test', name) for name in builders or {SKIPPED_MATRIX}}
    if paths & REPAIR_INPUTS or any(path.startswith('.github/actions/publish-apple-rootfs/') for path in paths):
        expected.add(('Apple release repair drill', 'repair'))
    return expected


def open_head(pr):
    head = pr['headRefOid']
    if (not re.fullmatch(r'[0-9a-f]{40}', head) or pr['state'] != 'OPEN' or pr['isDraft']
            or pr['baseRefName'] != 'master' or pr['mergeable'] != 'MERGEABLE'):
        raise ValueError('Expected an open, non-draft, mergeable PR targeting master')
    return head


def reviewed_jobs(pr, expected_jobs):
    jobs = {}
    runs = {}
    for check in pr['statusCheckRollup']:
        workflow, name = check.get('workflowName'), check.get('name')
        link = JOB_URL.fullmatch(check.get('detailsUrl') or '')
        if check.get('__typename') != 'CheckRun' or workflow not in WORKFLOWS or not link:
            raise ValueError('Unrecognized check or GitHub Actions job location')
        run_id, job_id = link.groups()
        key = (workflow, name)
        if key in jobs or runs.setdefault(workflow, run_id) != run_id:
            raise ValueError(f'Ambiguous jobs or attempts in {workflow}')
        if key not in expected_jobs:
            raise ValueError(f'Unexpected job in {workflow}')
        expected = 'SKIPPED' if key == ('build_test', SKIPPED_MATRIX) else 'SUCCESS'
        if check.get('status') != 'COMPLETED' or check.get('conclusion') != expected:
            raise ValueError(f'{workflow} / {name} requires {expected}')
        jobs[key] = job_id
    if missing := expected_jobs - jobs.keys():
        raise ValueError('Missing required check: ' + ', '.join(name for _, name in sorted(missing)))
    return jobs, runs


def verify_runs(number, head, jobs, runs):
    for workflow, run_id in runs.items():
        path = f'repos/{REPOSITORY}/actions/runs/{run_id}'
        run = read_json('api', path)
        linked = run['pull_requests']
        if (len(linked) != 1 or linked[0]['number'] != number or linked[0]['head']['sha'] != head
                or linked[0]['base']['ref'] != 'master'):
            raise ValueError(f'{workflow} is not unambiguously associated with this PR and target branch')
        if (run['head_sha'] != head or run['event'] != 'pull_request' or run['name'] != workflow
                or run['path'] != '.github/workflows/' + WORKFLOWS[workflow]
                or (run['status'], run['conclusion']) != ('completed', 'success')):
            raise ValueError(f'{workflow} lacks a successful pull request run on this head')
        # Successful jobs from a prior attempt may be reused. Every job in the
        # latest attempt still needs a corresponding completed check on the PR.
        listing = read_json('api', path + '/jobs?filter=latest&per_page=100')
        current = listing['jobs']
        if not current or listing['total_count'] != len(current):
            raise ValueError(f'Incomplete GitHub job listing for {workflow}')
        remaining = {job_id for (group, _), job_id in jobs.items() if group == workflow}

        def verify_job(job, *, retained=False):
            key = (workflow, job['name'])
            expected = 'skipped' if key == ('build_test', SKIPPED_MATRIX) else 'success'
            if retained and job['run_attempt'] >= run['run_attempt']:
                raise ValueError(f'Retained job does not come from an earlier attempt of {workflow}')
            if (not 1 <= job['run_attempt'] <= run['run_attempt'] or job['head_sha'] != head
                    or str(job['run_id']) != run_id or jobs.get(key) != str(job['id'])
                    or (job['status'], job['conclusion']) != ('completed', expected)):
                raise ValueError(f'Job evidence differs from the PR for {workflow}')
            if workflow == 'runtime checks' and (HOSTED_RUNNERS[job['name']] not in job['labels'] or
                                                 not job['runner_name'] or job['runner_group_name'] != 'GitHub Actions'):
                raise ValueError(f'Expected an assigned GitHub-hosted runner for {job["name"]}')

        for job in current:
            verify_job(job)
            remaining.discard(str(job['id']))
        if remaining and run['run_attempt'] == 1:
            raise ValueError(f'Missing jobs in the first attempt of {workflow}')
        for job_id in remaining:
            verify_job(read_json('api', f'repos/{REPOSITORY}/actions/jobs/{job_id}'), retained=True)


def checked_head(number, reviewed=None):
    def pr():
        return read_json('pr', 'view', str(number), '--repo', 'github.com/' + REPOSITORY, '--json', FIELDS)

    first = pr()
    head = open_head(first)
    if reviewed is not None and reviewed != head:
        raise ValueError('The reviewed SHA differs from the current PR head')
    expected = expected_jobs(number, first['changedFiles'])
    jobs, runs = reviewed_jobs(first, expected)
    verify_runs(number, head, jobs, runs)
    last = pr()
    if (open_head(last) != head or last['changedFiles'] != first['changedFiles']
            or reviewed_jobs(last, expected) != (jobs, runs)):
        raise ValueError('The PR head or its checks changed during verification; retry')
    return head


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pr', type=int, help='pull request number in ' + REPOSITORY)
    parser.add_argument('--reviewed-head', help='require this previously reviewed full commit SHA')
    args = parser.parse_args()
    if args.pr < 1:
        parser.error('expected a positive pull request number')
    try:
        print(checked_head(args.pr, args.reviewed_head))
    except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f'PR head unavailable: {error}')


if __name__ == '__main__':
    main()
