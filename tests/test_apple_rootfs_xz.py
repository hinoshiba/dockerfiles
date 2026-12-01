import io
import lzma
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import apple_rootfs_xz as codec


class ShortReader(io.BytesIO):
    def read(self, size):
        return super().read(min(size, 7))


class PreparedXZ(unittest.TestCase):
    def setUp(self):
        part_size = patch.object(codec, 'PART_BYTES', 128)
        part_size.start()
        self.addCleanup(part_size.stop)
        self.source = bytes(range(120)) * 5
        self.destination = io.BytesIO()
        self.sizes = codec.encode(ShortReader(self.source), self.destination)
        self.encoded = self.destination.getvalue()

    def decode(self, data, sizes, limit=None):
        with codec.open_xz(ShortReader(data), sizes, limit or len(self.source)) as stream:
            return stream.read()

    def test_standard_xz_and_nonseekable_short_reads_preserve_every_byte_in_order(self):
        self.assertEqual(len(self.sizes), 5)
        self.assertEqual(sum(self.sizes), len(self.encoded))
        self.assertEqual(lzma.decompress(self.encoded), self.source)
        self.assertEqual(self.decode(self.encoded, self.sizes), self.source)
        self.assertEqual(self.decode(self.encoded, self.sizes, len(self.source) + 1), self.source)

    def test_invalid_descriptor_is_rejected_before_any_read(self):
        for sizes, limit in (([], 1), ([1], 1), ([True], 1), ([10000000], 1),
                             (self.sizes, 128), (self.sizes, codec.MAX_RAW + 1), (self.sizes, True)):
            with self.subTest(sizes=sizes, limit=limit), self.assertRaises(ValueError):
                with codec.open_xz(None, sizes, limit):
                    self.fail('Descriptor was accepted')

    def test_extra_stream_bytes_truncation_checksum_and_wrong_expanded_length(self):
        corrupt = bytearray(self.encoded)
        corrupt[-12] ^= 1
        parts = [codec.compress(self.source[:127]), codec.compress(self.source[:128])]
        for data, sizes, limit in ((self.encoded + b'x', self.sizes, len(self.source)),
                                   (self.encoded[:-1], self.sizes, len(self.source)),
                                   (corrupt, self.sizes, len(self.source)),
                                   (self.encoded, self.sizes, len(self.source) - 1),
                                   (b''.join(parts), list(map(len, parts)), 300),
                                   (self.encoded, [self.sizes[0] + self.sizes[1], *self.sizes[2:]], len(self.source))):
            with self.subTest(length=len(data), limit=limit), self.assertRaises(ValueError):
                self.decode(data, sizes, limit)

    def test_encoder_fails_if_the_destination_cannot_write_a_complete_frame(self):
        class FullDisk:
            def write(self, data):
                return len(data) - 1
        with self.assertRaises(OSError):
            codec.encode(io.BytesIO(b'fixture'), FullDisk())

    def test_encoder_rejects_empty_or_oversized_source(self):
        for raw in (b'', b'input-too-large'):
            with patch.object(codec, 'MAX_RAW', 3), self.assertRaises(ValueError):
                codec.encode(ShortReader(raw), io.BytesIO())

    def test_bounded_extraction_rejects_oversized_expansion_unsupported_check_and_dictionary(self):
        no_check = lzma.compress(b'data', check=lzma.CHECK_NONE)
        large_dictionary = lzma.compress(b'data', filters=[{'id': lzma.FILTER_LZMA2, 'dict_size': 32 * 1024**2}])
        for payload, limit in ((codec.compress(b'z' * 4000), 128), (no_check, 128), (large_dictionary, 128)):
            with self.subTest(length=len(payload)), self.assertRaises(ValueError):
                self.decode(payload, [len(payload)], limit)

    def test_partial_read_cannot_finish_a_successful_install(self):
        with self.assertRaisesRegex(ValueError, 'Unconsumed'):
            with codec.open_xz(ShortReader(self.encoded), self.sizes, len(self.source)) as stream:
                stream.read(4)
