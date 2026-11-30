"""Produce the existing publisher's metadata file from two bounded workflow inputs."""
import json
import os
from pathlib import Path
import re
import sys


def build_metadata(targets, workbench, ai):
    metadata = {}
    for name, digest in (('workbench', workbench), ('claude-codex', ai)):
        if name not in targets:
            if digest:
                raise ValueError(f'Unexpected canonical index digest for unselected {name}')
            continue
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
            raise ValueError(f'Missing or invalid canonical index digest for {name}')
        metadata[name] = {'containerimage.digest': digest}
    if not metadata:
        raise ValueError('Expected at least one selected composite image')
    return metadata


if __name__ == '__main__':
    targets = json.loads(Path(sys.argv[1]).read_text())['target']
    print(json.dumps(build_metadata(targets, os.environ['WORKBENCH_DIGEST'], os.environ['AI_DIGEST'])))
