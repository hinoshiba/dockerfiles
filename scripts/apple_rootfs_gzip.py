"""Decode the release's blocked gzip with bounded concurrency and memory."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
import io
import struct
import zlib


BLOCK_LIMIT = 65536
BLOCKS_PER_BATCH = 16
WORKERS = 4
# The canonical 18-byte htslib BGZF header contains a BC subfield with BSIZE.
MAGIC = b'\x1f\x8b\x08\x04'
EXTRA = b'\x06\x00BC\x02\x00'
EOF_BLOCK = bytes.fromhex('1f8b08040000000000ff0600424302001b0003000000000000000000')


def is_bgzf(header):
    return len(header) >= 18 and header[:4] == MAGIC and header[10:16] == EXTRA


def compressed_batches(stream):
    batch = []
    # The publisher emits ~64 KiB per full block. Bound work even for a
    # malformed stream of tiny members; the supported disk allocation is 16 GiB.
    for _ in range(2**19):
        header = stream.read(18)
        if not is_bgzf(header):
            raise ValueError('Missing or invalid BGZF member header')
        total = struct.unpack_from('<H', header, 16)[0] + 1
        if total < 26:
            raise ValueError('Invalid BGZF member length')
        data = stream.read(total - 18)
        if len(data) != total - 18:
            raise ValueError('Incomplete BGZF member')
        member = header + data
        if member == EOF_BLOCK:
            if stream.read(1):
                raise ValueError('Unexpected bytes after BGZF EOF')
            if batch:
                yield batch
            return
        batch.append(member)
        if len(batch) == BLOCKS_PER_BATCH:
            yield batch
            batch = []
    raise ValueError('Too many BGZF members in the prepared disk')


def inflate(batch):
    parts = []
    for member in batch:
        decoder = zlib.decompressobj(wbits=31)
        part = decoder.decompress(member, BLOCK_LIMIT + 1)
        if not (0 < len(part) <= BLOCK_LIMIT and decoder.eof and not decoder.unused_data):
            raise ValueError('Invalid BGZF payload or expanded block length')
        parts.append(part)
    return b''.join(parts)


def decoded_batches(source, pool):
    pending = deque()
    for batch in compressed_batches(source):
        pending.append(pool.submit(inflate, batch))
        if len(pending) >= WORKERS:
            yield pending.popleft().result()
    while pending:
        yield pending.popleft().result()


class BlockReader(io.RawIOBase):
    def __init__(self, batches):
        super().__init__()
        self.batches = batches
        self.current = memoryview(b'')

    def readable(self):
        return True

    def readinto(self, buffer):
        if not self.current:
            self.current = memoryview(next(self.batches, b''))
        length = min(len(buffer), len(self.current))
        buffer[:length] = self.current[:length]
        self.current = self.current[length:]
        return length


@contextmanager
def open_rootfs_gzip(compressed):
    """Yield an ordered, non-seekable tar stream from a buffered gzip source."""
    if not is_bgzf(compressed.peek(18)):
        with gzip.GzipFile(fileobj=compressed, mode='rb') as source:
            yield source
        return
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        with io.BufferedReader(BlockReader(decoded_batches(compressed, pool))) as source:
            yield source
