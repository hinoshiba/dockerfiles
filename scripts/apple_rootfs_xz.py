"""Independent XZ streams for an ordered, bounded prepared rootfs download."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import io
import lzma
import os

from apple_rootfs_gzip import BlockReader


PART_BYTES = 16 * 1024**2
MAX_RAW = 16 * 1024**3
ENCODERS = 4
DECODERS = min(8, os.cpu_count() or 1)
# Preset 5 uses an 8 MiB LZMA2 dictionary. Leave room for decoder state.
MEM_LIMIT = 24 * 1024**2
MAGIC = b'\xfd7zXZ\x00\x00\x04'


def validate_sizes(sizes, max_raw):
    if type(max_raw) is not int or not 0 < max_raw <= MAX_RAW:
        raise ValueError('Invalid expanded XZ limit')
    if not isinstance(sizes, (list, tuple)) or not sizes or len(sizes) > (max_raw + PART_BYTES - 1) // PART_BYTES:
        raise ValueError('Invalid number of XZ streams')
    # Incompressible LZMA2 chunks cost a few header bytes per 64 KiB.
    if any(type(length) is not int or not 32 <= length <= PART_BYTES + 65536 for length in sizes):
        raise ValueError('Invalid compressed XZ stream length')
    return sum(sizes)


def read_part(source, length):
    data = source.read(length)
    if len(data) == length or not data:
        return data
    # Unbuffered process pipes and network streams may return short reads.
    pieces = bytearray(data)
    while len(pieces) < length:
        chunk = source.read(length - len(pieces))
        if not chunk:
            break
        pieces.extend(chunk)
    return pieces


def ordered(pool, workers, work, inputs):
    pending = deque()
    for arguments in inputs:
        pending.append(pool.submit(work, *arguments))
        if len(pending) == workers:
            yield pending.popleft().result()
    while pending:
        yield pending.popleft().result()


def raw_parts(source):
    total = 0
    while part := read_part(source, PART_BYTES):
        total += len(part)
        if total > MAX_RAW:
            raise ValueError('Prepared XZ input exceeds the supported size')
        yield (part,)
    if not total:
        raise ValueError('Empty prepared XZ input')


def compress(part):
    return lzma.compress(part, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=5)


def encode(source, destination):
    """Write concatenated standard XZ streams and return their compressed sizes."""
    sizes = []
    with ThreadPoolExecutor(ENCODERS) as pool:
        for part in ordered(pool, ENCODERS, compress, raw_parts(source)):
            if destination.write(part) != len(part):
                raise OSError('Incomplete prepared XZ stream write')
            sizes.append(len(part))
    return sizes


def compressed_parts(source, sizes, max_raw):
    for index, length in enumerate(sizes):
        part = read_part(source, length)
        if len(part) != length or not part.startswith(MAGIC):
            raise ValueError('Missing or incomplete prepared XZ stream')
        final = index == len(sizes) - 1
        limit = min(PART_BYTES, max_raw - index * PART_BYTES)
        yield part, limit, final
    if source.read(1):
        raise ValueError('Unexpected bytes after the last XZ stream')


def expand(part, limit, final):
    try:
        decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=MEM_LIMIT)
        raw = decoder.decompress(part, max_length=limit + 1)
    except lzma.LZMAError as error:
        raise ValueError('Invalid or unsupported prepared XZ stream') from error
    if (not decoder.eof or decoder.unused_data or not 0 < len(raw) <= limit
            or (not final and len(raw) != PART_BYTES)):
        raise ValueError('Invalid expanded XZ stream length')
    return raw


@contextmanager
def open_xz(compressed, sizes, max_raw):
    """Read the entire verified stream before making any caller-owned disk visible."""
    validate_sizes(sizes, max_raw)
    with ThreadPoolExecutor(DECODERS) as pool:
        parts = ordered(pool, DECODERS, expand, compressed_parts(compressed, sizes, max_raw))
        with io.BufferedReader(BlockReader(parts)) as decoded:
            yield decoded
            if decoded.read(1):
                raise ValueError('Unconsumed prepared XZ data')
