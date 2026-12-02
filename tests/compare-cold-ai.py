#!/usr/bin/env python3
"""Score matched, full-plugin Apple cold-start receipts without running a VM."""
import argparse
import json
import math
from pathlib import Path
from statistics import median


METRICS = (
    ('Both binaries', 'bothBinariesFromEmptySeconds'),
    ('Both commands', 'bothCommandsFromEmptySeconds'),
    ('All plugins', 'pluginsReadyFromEmptySeconds'),
)
PLUGINS = {'cc@sendbird', 'codex@openai-codex', 'ecc@dockerfiles-ecc', 'security-guidance@claude-plugins-official'}
COLD_STATE = ('emptyHome', 'emptyApplicationRoot', 'privateStoreRemoved', 'privateServiceStopped')


def compare(report, old, new):
    if old == new or report['mode'] != 'latest' or report['skills'] != 'full' or not report['verifyBoth']:
        raise ValueError('Expected two distinct cases with both latest CLIs and full plugins')
    if report['arch'] != 'arm64' or report['bootstrapSource'] != 'direct-product-selected-kernel':
        raise ValueError('Expected direct public delivery on Apple Silicon')
    trials = report['trials']
    count = len(trials) // 2
    if count < 3 or len(trials) != 2 * count:
        raise ValueError('At least three complete pairs are required')
    reference = trials[0]
    groups = {old: [], new: []}
    expected_versions = report['npmLatestVersions']
    for index, row in enumerate(trials):
        sample = index // 2 + 1
        order = (old, new) if sample % 2 else (new, old)
        if (row['condition'] != order[index % 2] or row['sample'] != sample
                or row['appleRootfsArgument'] is not None or row['publisher'] != 'direct-public-docker-hub'):
            raise ValueError('Expected alternating old/new default launches in matched pairs')
        if row['aiMode'] != 'latest':
            raise ValueError('A launch overrode latest mode')
        image = report['images'][row['image']]
        if (row['confirmedIndex'] != image['index']['digest']
                or row['imageManifest'] != image['manifest']['digest']):
            raise ValueError('The launch does not match the recorded public image')
        if not all(row.get(flag) is True for flag in COLD_STATE):
            raise ValueError('Missing empty-store or cleanup confirmation')
        if any(row[field] != reference[field] for field in ('target', 'makeTarget', 'aiVersions', 'offlinePlugins')):
            raise ValueError('Make entry point, CLI versions or plugin identities changed within comparison')
        if (row['aiVersions'] != {'codex': 'codex-cli ' + expected_versions['codex'],
                                 'claude': expected_versions['claude'] + ' (Claude Code)'}
                or set(row['offlinePlugins']) != PLUGINS):
            raise ValueError('Missing expected current CLI versions or full plugin verification')
        times = [row[key] for _, key in METRICS]
        if not all(math.isfinite(value) and value > 0 for value in times) or times != sorted(times):
            raise ValueError('Invalid completion order or timing')
        case = groups[row['condition']]
        if case and case[0]['confirmedIndex'] != row['confirmedIndex']:
            raise ValueError('Public release index changed within a case')
        case.append(row)
    for label, field in METRICS:
        before, after = ([row[field] for row in groups[case]] for case in (old, new))
        yield label, before, after, 100 * (1 - median(after) / median(before))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    parser.add_argument('--old', default='old-default')
    parser.add_argument('--new', default='new-default')
    parser.add_argument('--minimum-percent', type=float)
    args = parser.parse_args()
    if args.minimum_percent is not None and not 0 <= args.minimum_percent <= 100:
        parser.error('--minimum-percent must be between 0 and 100')
    try:
        scores = list(compare(json.loads(args.report.read_bytes()), args.old, args.new))
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f'Invalid benchmark receipt: {error}\n')
    for label, before, after, reduction in scores:
        print(f'{label:14} {median(before):8.3f}s -> {median(after):8.3f}s  {reduction:6.2f}%  (n={len(before)} pairs)')
    if args.minimum_percent is not None and any(item[3] < args.minimum_percent for item in scores):
        parser.exit(1, 'One or more milestones missed the requested reduction.\n')


if __name__ == '__main__':
    main()
