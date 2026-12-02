#!/usr/bin/env python3
"""Replay real Workbench Screen redraws in a supplied, signed iTerm2 application."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import uuid


HERE = Path(__file__).resolve().parent
CAPTURE = HERE / 'capture-screen-redraw.py'
ITERM_SIGNER = ('anchor apple generic and identifier "com.googlecode.iterm2" and '
                'certificate leaf[field.1.2.840.113635.100.6.1.13] exists and '
                'certificate leaf[subject.OU] = "H7V7XYVQ7D"')


def run(*args, **kwargs):
    return subprocess.check_output(args, timeout=90, **kwargs)


def tapes(image, width, height):
    name = 'screen-redraw-' + uuid.uuid4().hex
    guest = ('useradd -M screen_fixture && exec setpriv --reuid=screen_fixture --regid=screen_fixture --init-groups '
             f'python3 -I /capture.py {width} {height}')
    try:
        recorded = run('container', 'run', '--rm', '--name', name, '--network', 'none', '--platform', 'linux/arm64',
                       '--volume', str(CAPTURE) + ':/capture.py:ro', '--entrypoint', '/bin/sh', image, '-ec', guest)
    except BaseException:
        subprocess.run(['container', 'delete', '--force', name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30)
        raise
    record = json.loads(recorded)
    before = base64.b64decode(record['before'], validate=True)
    after = before + base64.b64decode(record['redraw'], validate=True)
    return before, after, record['stableVimTitle']


def image_digest(image):
    records = json.loads(run('container', 'image', 'inspect', image))
    if len(records) != 1:
        raise RuntimeError('Select exactly one installed Workbench image')
    return records[0]['configuration']['descriptor']['digest']


def frame(path):
    dimensions = run('magick', 'identify', '-format', '%w %h', str(path))
    width, height = map(int, dimensions.split())
    rgba = run('magick', str(path), '-depth', '8', 'RGBA:-')
    if min(width, height) <= 0 or len(rgba) != width * height * 4:
        raise RuntimeError('Unexpected iTerm2 RGBA size')
    return (width, height), rgba


def redraw(image, app, width, height, root, env, suite):
    before, after, stable_title = tapes(image, width, height)
    case = {'columns': width, 'rows': height, 'stableVimTitle': stable_title}
    directories = []
    for label, tape in (('before', before), ('after', after)):
        escaped = ''.join(f'\\x{byte:02x}' for byte in tape)
        directory = root / f'{width}-{label}'
        directory.mkdir()
        run(app, '-suite', suite, '-moveToApplicationsFolderAlertSuppress', 'YES', '-compare-rendering', escaped,
            '-rows', str(height), '-columns', str(width), cwd=directory, env=env, stderr=subprocess.STDOUT)
        case[label + 'PtySHA256'] = hashlib.sha256(tape).hexdigest()
        directories.append(directory)
    for renderer in ('gpu', 'legacy'):
        first, second = [frame(d / f'iterm2-compare-{renderer}.png') for d in directories]
        if first[0] != second[0]:
            raise RuntimeError('The rendered frame dimensions changed after redraw')
        a, b = first[1], second[1]
        case[renderer + 'ChangedPixels'] = sum(a[i:i+4] != b[i:i+4] for i in range(0, len(a), 4))
    return case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='An installed Workbench image reference in the active Apple runtime')
    parser.add_argument('--iterm-app', required=True, type=Path, help='Official iTerm2 application with -compare-rendering')
    parser.add_argument('--output', type=Path, help='Write a JSON receipt to a new file')
    args = parser.parse_args()
    if not shutil.which('magick'):
        parser.error('ImageMagick 7 (magick) is required for RGBA comparison')
    app = args.iterm_app.resolve()
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    run('/usr/bin/codesign', '--verify', '--strict', '--deep', '-R=' + ITERM_SIGNER, app)
    index = image_digest(args.image)
    with tempfile.TemporaryDirectory(prefix='iterm-screen-') as fixture:
        root = Path(fixture)
        home = root / 'home'
        home.mkdir(mode=0o700)
        env = dict(PATH=os.environ['PATH'], HOME=str(home), CFFIXED_USER_HOME=str(home), TMPDIR=fixture)
        suite = 'org.example.dockerfiles.iterm.' + uuid.uuid4().hex
        cases = [redraw(args.image, app / 'Contents/MacOS/iTerm2', width, height, root, env, suite)
                 for width, height in ((91, 28), (40, 24))]
    if image_digest(args.image) != index:
        raise RuntimeError('The selected image changed during the test')
    result = dict(index=index, iTerm2=info['CFBundleShortVersionString'], cases=cases)
    data = json.dumps(result, indent=2) + '\n'
    if args.output:
        with args.output.open('x') as output:
            output.write(data)
    print(data, end='')
    if any(not row['stableVimTitle'] or row['gpuChangedPixels'] or row['legacyChangedPixels'] for row in cases):
        raise SystemExit('The Screen title or rendered pixels differed from the expected redraw')


if __name__ == '__main__':
    main()
