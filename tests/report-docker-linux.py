"""Summarize same-runner pairs from the Docker cold-start workflow."""
import json
from pathlib import Path
from statistics import median
import sys


def report(directory):
    pairs = []
    for pair in sorted(directory.glob('timing-pair-*')):
        pairs.append([json.loads((pair / (source + '.json')).read_text())
                      for source in ('historical', 'current')])
    if not pairs:
        raise ValueError('no paired measurements found')
    print(f'Linux/amd64 Docker Workbench, {len(pairs)} fresh runners, seconds. '
          'Each runner measured both releases. Negative time change means faster.')
    print()
    print('| Image / user HOME | Historical median | Current median | Median paired change |')
    print('|---|---:|---:|---:|')
    for key, label in [('emptyImageEmptyHome', 'Empty / empty'), ('cachedImageEmptyHome', 'Cached / empty'),
                       ('cachedImageReusedHome', 'Cached / reused')]:
        samples = [(old[key]['totalSeconds'], new[key]['totalSeconds']) for old, new in pairs]
        changes = [new / old - 1 for old, new in samples]
        print(f'| {label} | {median(old for old, _ in samples):.3f} | '
              f'{median(new for _, new in samples):.3f} | {median(changes):+.1%} |')


if __name__ == '__main__':
    report(Path(sys.argv[1]))
