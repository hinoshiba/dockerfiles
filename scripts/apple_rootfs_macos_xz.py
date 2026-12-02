"""Decode bounded prepared disk frames directly into their final buffers on macOS."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes
from functools import partial
import io
import lzma
import sys

import apple_rootfs_xz as xz


TELL_UNSUPPORTED_CHECK = 0x02
UNSUPPORTED_CHECK = 3
OPTIONS_ERROR = 8


def system_decoder():
    if sys.platform != 'darwin':
        return None
    try:
        decode = ctypes.CDLL('/usr/lib/liblzma.5.dylib').lzma_stream_buffer_decode
    except (OSError, AttributeError):
        return None
    size_pointer = ctypes.POINTER(ctypes.c_size_t)
    decode.argtypes = (ctypes.POINTER(ctypes.c_uint64), ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.c_char_p, size_pointer, ctypes.c_size_t,
                       ctypes.c_void_p, size_pointer, ctypes.c_size_t)
    decode.restype = ctypes.c_int
    return decode


def expand(decode, part, limit, final):
    if not 0 < limit <= xz.PART_BYTES:
        raise ValueError('Invalid expanded XZ stream limit')
    source = bytes(part)
    output = bytearray(limit)
    budget = ctypes.c_uint64(xz.MEM_LIMIT)
    consumed, written = ctypes.c_size_t(), ctypes.c_size_t()
    # Keep both buffers alive and pass their actual lengths to liblzma. The
    # decoder checks the frame CRC and may not allocate more than its budget.
    status = decode(ctypes.byref(budget), TELL_UNSUPPORTED_CHECK, None,
                    source, ctypes.byref(consumed), len(source),
                    ctypes.byref(ctypes.c_char.from_buffer(output)), ctypes.byref(written), len(output))
    if status in (UNSUPPORTED_CHECK, OPTIONS_ERROR) and lzma.is_check_supported(lzma.CHECK_CRC64):
        # A separately installed Python can support more XZ filters than macOS.
        return xz.expand(source, limit, final)
    if status != 0 or consumed.value != len(source) or not 0 < written.value <= len(output):
        raise ValueError('Invalid or unsupported prepared XZ stream')
    if not final and written.value != xz.PART_BYTES:
        raise ValueError('Invalid expanded XZ stream length')
    return memoryview(output)[:written.value]


@contextmanager
def open_xz(compressed, sizes, max_raw):
    decode = system_decoder()
    if decode is None:
        with xz.open_xz(compressed, sizes, max_raw) as stream:
            yield stream
        return
    xz.validate_sizes(sizes, max_raw)
    with ThreadPoolExecutor(xz.DECODERS) as pool:
        frames = xz.compressed_parts(compressed, sizes, max_raw)
        parts = xz.ordered(pool, xz.DECODERS, partial(expand, decode), frames)
        with io.BufferedReader(xz.BlockReader(parts)) as stream:
            yield stream
            if stream.read(1):
                raise ValueError('Unconsumed prepared XZ data')
