"""Exercise the BGZF reader without requiring native tools on the host."""
import gzip
import io
from pathlib import Path
import struct
import sys
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from apple_rootfs_gzip import BLOCK_LIMIT, EOF_BLOCK, open_rootfs_gzip


def member(payload):
    compressor = zlib.compressobj(wbits=-15)
    raw = compressor.compress(payload) + compressor.flush()
    return (EOF_BLOCK[:16] + struct.pack('<H', len(raw) + 25) + raw
            + struct.pack('<II', zlib.crc32(payload), len(payload)))


def read(raw):
    with io.BufferedReader(io.BytesIO(raw)) as compressed, open_rootfs_gzip(compressed) as tar:
        return tar.read()


class BlockedGzipTests(unittest.TestCase):
    def test_order_across_batches_and_final_partial_batch(self):
        data = [(b'row %d\n' % i) * 100 for i in range(69)]
        encoded = b''.join(map(member, data)) + EOF_BLOCK
        self.assertEqual(read(encoded), b''.join(data))
        self.assertEqual(read(encoded), gzip.decompress(encoded))
        self.assertEqual(read(gzip.compress(b'x') + gzip.compress(b'y')), b'xy')

    def test_lines_and_large_reads_cross_block_boundaries(self):
        chunks = [b'x' * 32000, b'y\nrest']
        raw = b''.join(map(member, chunks)) + EOF_BLOCK
        with io.BufferedReader(io.BytesIO(raw)) as compressed, open_rootfs_gzip(compressed) as stream:
            self.assertEqual(stream.readline(), chunks[0] + b'y\n')
            self.assertEqual(stream.read(10**6), b'rest')
            self.assertEqual(stream.read(1), b'')

    def test_rejects_bad_trailer_crc_and_expansion_sizes(self):
        valid = member(b'payload')
        bad_crc = valid[:-8] + b'\xff' * 4 + valid[-4:]
        for raw in (valid, valid[:-1], valid + EOF_BLOCK[:-1], valid + EOF_BLOCK + b'x',
                    bad_crc + EOF_BLOCK, member(b'z' * (BLOCK_LIMIT + 1)) + EOF_BLOCK,
                    valid[:16] + b'\x03\x00' + valid[18:] + EOF_BLOCK):
            with self.subTest(length=len(raw)), self.assertRaises((ValueError, zlib.error, EOFError)):
                read(raw)
