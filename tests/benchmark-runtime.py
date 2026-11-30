#!/usr/bin/env python3
"""Compare the full make check_health path in two checkouts on one host."""

import argparse
from pathlib import Path
import statistics
import subprocess
import time


def measure(checkout, engine):
    command = ["make", "-s", "check_health", "engine=" + engine, "auto_install=n"]
    started = time.perf_counter()
    subprocess.run(command, cwd=checkout, stdout=subprocess.DEVNULL, check=True)
    return (time.perf_counter() - started) * 1000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path, help="original repository checkout")
    parser.add_argument("--candidate", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--engine", choices=("apple", "docker"), default="docker")
    parser.add_argument("--samples", type=int, default=25, help="measured runs per checkout")
    settings = parser.parse_args()
    if settings.samples < 1:
        parser.error("--samples must be positive")

    checkouts = (settings.baseline, settings.candidate)
    for checkout in checkouts:
        measure(checkout, settings.engine)

    timings = ([], [])
    for index in range(settings.samples):
        # Alternate order to distribute CPU warm-up and host load across both checkouts.
        for side in ((0, 1) if index % 2 == 0 else (1, 0)):
            timings[side].append(measure(checkouts[side], settings.engine))

    baseline, candidate = (statistics.median(samples) for samples in timings)
    print(f"make check_health engine={settings.engine} ({settings.samples} warm samples per checkout)")
    print(f"baseline median {baseline:.2f} ms")
    print(f"candidate median {candidate:.2f} ms")
    print(f"time reduction {(1 - candidate / baseline) * 100:.1f}%")


if __name__ == "__main__":
    main()
