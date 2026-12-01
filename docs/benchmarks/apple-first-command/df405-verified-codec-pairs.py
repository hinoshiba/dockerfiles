"""Verify the two prepared archives locally with the merged macOS product reader."""
import argparse
import datetime
import hashlib
import io
import json
from pathlib import Path
import platform
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

REVISION = '90f9ab33b2175802e05c9dee2f309fd9d12e9cce'
RAW_SHA256 = '1f06d5322775af7a36d1a77e172db5ee57a9c31c3d38f0fd61a1b048784d090a'
RAW_SIZE = 3774074880
LOGICAL = 549755813888
ALLOCATED = 3774136320
ARCHIVES = {'bgzf': ('sha256:37d98a4428d5aeb2b58b0fff4b43037deefd02b4ab4dd0d58a4aeede62c854d4', 984176368),
            'xz': ('sha256:d1a2392d65f5b4e521802550935362625946af22323b84f88db45741c71c668c', 588406640)}


class RawTarHash:
    def __init__(self, decoded):
        self.decoded = decoded
        self.hash = hashlib.sha256()
        self.bytes = 0

    def record(self, data):
        self.hash.update(data)
        self.bytes += len(data)
        return data

    def read(self, length):
        return self.record(self.decoded.read(length))

    def readline(self, length):
        return self.record(self.decoded.readline(length))


def sample(args):
    sys.path.insert(0, str(args.repo / 'scripts'))
    import apple_rootfs
    import apple_rootfs_gzip
    import apple_rootfs_xz
    from oci_registry import VerifiedStream

    codec = args.sample
    path = getattr(args, codec)
    digest, size = ARCHIVES[codec]
    frames = json.loads(args.frames.read_text())
    if platform.system() != 'Darwin' or apple_rootfs_xz.DECODERS != 8:
        raise RuntimeError('This receipt requires macOS with eight default XZ decoder workers')
    if shutil.disk_usage(args.scratch).free < 7 * 1024**3:
        raise RuntimeError('Insufficient scratch space for an isolated disk sample')
    with tempfile.TemporaryDirectory(dir=args.scratch) as private:
        target = Path(private) / 'snapshot'
        started = time.monotonic()
        with path.open('rb') as local:
            checked = VerifiedStream(local, size, digest)
            with io.BufferedReader(checked, buffer_size=1024**2) as compressed:
                if codec == 'xz':
                    decoder = apple_rootfs_xz.open_xz(compressed, frames, apple_rootfs.xz_raw_limit(ALLOCATED))
                else:
                    decoder = apple_rootfs_gzip.open_rootfs_gzip(compressed)
                with decoder as decoded:
                    raw = RawTarHash(decoded)
                    apple_rootfs.unpack_from_stream(raw, target, LOGICAL, ALLOCATED)
                if compressed.read(1) or local.read(1):
                    raise ValueError('Surplus compressed bytes')
                checked.verify()
                if raw.bytes != RAW_SIZE or raw.hash.hexdigest() != RAW_SHA256:
                    raise ValueError('Sparse tar byte count or digest differs')
        apple_rootfs.Delivery(None, {}, LOGICAL, ALLOCATED, {}).check_snapshot(target)
        with target.open('rb') as disk:
            disk.seek(1024+56)
            magic = disk.read(2).hex()
        if target.stat().st_size != LOGICAL or magic != '53ef':
            raise ValueError('Incorrect EXT4 disk')
        elapsed = time.monotonic() - started
        usage = resource.getrusage(resource.RUSAGE_SELF)
        return {'codec': codec, 'elapsedSeconds': round(elapsed, 6), 'maxRSSBytes': usage.ru_maxrss,
                'compressedBytes': size, 'compressedSHA256': digest, 'rawTarBytes': raw.bytes,
                'rawTarSHA256': raw.hash.hexdigest(), 'logicalBytes': target.stat().st_size, 'ext4Magic': magic}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('repo','bgzf','xz','frames','scratch','output'):
        parser.add_argument('--' + arg, type=Path, required=True)
    parser.add_argument('--sample', choices=ARCHIVES)
    args = parser.parse_args()
    if args.sample:
        print(json.dumps(sample(args)))
        return
    source = subprocess.check_output(['git','-C',str(args.repo),'rev-parse','HEAD'], text=True).strip()
    paths = ['scripts/' + name + '.py' for name in ('apple_rootfs','apple_rootfs_gzip','apple_rootfs_xz','oci_registry')]
    subprocess.run(['git','-C',str(args.repo),'diff','--quiet',REVISION,'--',*paths],check=True)
    if source != REVISION:
        raise RuntimeError('Use a checkout of the receipt revision')
    report = {'revision': source, 'command': [sys.executable, *sys.argv], 'scriptSha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'os': platform.platform(), 'python': platform.python_version(),
              'cpu': subprocess.check_output(['sysctl','-n','machdep.cpu.brand_string'],text=True).strip(),
              'cacheState': 'OS file cache unspecified, source files reused; each restore used a fresh process and new sparse output',
              'clock': 'monotonic from compressed file open through digest, restoring/closing sparse file, EXT4 and logical size verification; no fsync, network or VM',
              'startedUtc': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'samples': []}
    for pair, order in enumerate([('bgzf','xz'),('xz','bgzf'),('bgzf','xz')], 1):
        for codec in order:
            run = subprocess.check_output([sys.executable,*sys.argv,'--sample',codec],text=True)
            result = dict(pair=pair, **json.loads(run))
            report['samples'].append(result)
            print(pair, codec, result['elapsedSeconds'], result['maxRSSBytes'], flush=True)
    report['medians'] = {codec: {key:statistics.median(r[key] for r in report['samples'] if r['codec']==codec)
                                for key in ('elapsedSeconds','maxRSSBytes')} for codec in ARCHIVES}
    args.output.write_text(json.dumps(report,indent=2)+'\n')

if __name__=='__main__':
    main()
