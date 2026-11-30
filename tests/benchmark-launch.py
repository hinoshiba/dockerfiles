#!/usr/bin/env python3
"""Time AI mount planning and cleanup on a generated workspace, without a daemon."""
import argparse
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time


class CaptureRun:
    engine = 'apple'

    def run(self, options, *image_and_command):
        self.options = options


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, default=Path(__file__).resolve().parents[1],
                        help='path to a checkout or an extracted tree containing scripts/launch.py')
    parser.add_argument('--files', type=int, default=1000)
    parser.add_argument('--samples', type=int, default=11)
    args = parser.parse_args()
    if args.files < 1 or args.samples < 1:
        parser.error('--files and --samples must be positive')
    sys.path.insert(0, str(args.checkout.resolve() / 'scripts'))
    from launch import Launcher, Options

    with tempfile.TemporaryDirectory(prefix='dockerfiles-launch-bench-') as directory:
        home = Path(directory)
        project = home / 'project'
        project.mkdir()
        expected = set()
        for index in range(args.files):
            path = project / f'{index}.env'
            path.touch()
            expected.add(str(path))
        (home / '.ai-ignore').write_text('*.env\n')
        os.environ.clear()
        os.environ.update(HOME=directory, PATH=os.defpath, DF_TARGET='codex',
                          DF_WORK_DIR=str(project), DF_DOCKER_SOCKET='n', DF_ENGINE='apple')
        runtime = CaptureRun()
        elapsed = []
        for sample in range(args.samples + 1):
            start = time.perf_counter()
            Launcher(Options(), runtime).start(testing=True)
            seconds = time.perf_counter() - start
            if sample:
                elapsed.append(seconds)
            sources = {}
            for index, arg in enumerate(runtime.options[:-1]):
                if arg == '--volume':
                    source, target, *access = runtime.options[index + 1].split(':')
                    if target in expected and access == ['ro']:
                        if target in sources:
                            raise RuntimeError('Duplicate mask at ' + target)
                        sources[target] = source
            if set(sources) != expected:
                raise RuntimeError('Missing read-only mask')
            if any((home / '.shared_cache').iterdir()):
                raise RuntimeError('Temporary masks survived guest exit')
    print(json.dumps(dict(platform=platform.platform(), files=args.files, samples=args.samples,
                          mask_sources=len(set(sources.values())), median_ms=round(statistics.median(elapsed) * 1000, 3))))


if __name__ == '__main__':
    main()
