"""Optional sitecustomize for the cold benchmark's isolated host launcher."""
import os
import sys
import time


def install():
    # Only record allowlisted phase names. The hook can observe arbitrary
    # subprocess arguments and URLs, which must never enter a public receipt.
    trace = os.open(os.environ['DF_BENCH_PHASE_FILE'], os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    cache = os.path.join(os.environ['HOME'], 'Library/Caches/dockerfiles/apple-rootfs-v1/images') + '/'
    archives = {os.environ[key]: label for key, label in (('DF_BENCH_BGZF', 'gzipArchiveRequested'),
                ('DF_BENCH_XZ', 'xzArchiveRequested')) if os.environ.get(key)}
    commands = {('system', 'start'): 'systemStartCalled', ('image', 'pull'): 'nativeImagePullCalled',
                ('image', 'load'): 'shimImageLoadCalled', ('volume', 'create'): 'privateVolumeCreateCalled'}
    seen = set()

    def record(name):
        if name and name not in seen:
            seen.add(name)
            os.write(trace, f'{time.time():.9f} {name}\n'.encode('ascii'))

    def audit(event, args):
        if event == 'urllib.Request':
            url = args[0].partition('?')[0]
            if '/blobs/' in url:
                record(archives.get(url.rsplit('/', 1)[-1]))
        elif event == 'subprocess.Popen':
            argv = args[1]
            if isinstance(argv, (tuple, list)) and argv and os.path.basename(argv[0]) == 'container':
                if tuple(argv[1:]) == ('image', 'pull', '--help'):
                    record('nativeImagePullHelpCalled')
                else:
                    record('nativeRunCalled' if tuple(argv[1:2]) == ('run',) else commands.get(tuple(argv[1:3])))
        elif event == 'os.mkdir':
            path = args[0]
            if isinstance(path, str) and path.startswith(cache) and os.path.basename(path).startswith('partial-'):
                record('diskStagingCreated')
        elif event == 'open':
            path, _, flags = args
            if isinstance(path, str) and flags & os.O_CREAT and path.startswith(cache) and path.endswith('/snapshot'):
                record('sparseDiskOpened')
        elif event == 'os.rename':
            source, dest = args[:2]
            if isinstance(dest, str) and dest.startswith(cache) and dest.endswith('/snapshot'):
                record('verifiedTemplatePublished')
            elif isinstance(source, str) and os.path.basename(source).startswith('prepared-'):
                record('privateCloneInstalled')

    sys.addaudithook(audit)
    record('launcherInterpreterStarted')


if os.path.normpath(sys.argv[0]).split(os.sep)[-2:] == ['scripts', 'launch.py'] and os.environ.get('DF_BENCH_PHASE_FILE'):
    install()
