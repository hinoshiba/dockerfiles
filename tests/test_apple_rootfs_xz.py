import io
import lzma
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import apple_rootfs_xz as codec
import apple_rootfs_macos_xz as host_codec


class ShortReader(io.BytesIO):
    def read(self, size):
        return super().read(min(size, 7))


class PreparedXZ(unittest.TestCase):
    opener = staticmethod(codec.open_xz)

    def setUp(self):
        part_size = patch.object(codec, 'PART_BYTES', 128)
        part_size.start()
        self.addCleanup(part_size.stop)
        self.source = bytes(range(120)) * 5
        self.destination = io.BytesIO()
        self.sizes = codec.encode(ShortReader(self.source), self.destination)
        self.encoded = self.destination.getvalue()

    def decode(self, data, sizes, limit=None):
        with self.opener(ShortReader(data), sizes, limit or len(self.source)) as stream:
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
                with self.opener(None, sizes, limit):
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

    def test_bounded_extraction_rejects_oversized_expansion_unsupported_check_and_dictionary(self):
        no_check = lzma.compress(b'data', check=lzma.CHECK_NONE)
        large_dictionary = lzma.compress(b'data', filters=[{'id': lzma.FILTER_LZMA2, 'dict_size': 32 * 1024**2}])
        for payload, limit in ((codec.compress(b'z' * 4000), 128), (no_check, 128), (large_dictionary, 128)):
            with self.subTest(length=len(payload)), self.assertRaises(ValueError):
                self.decode(payload, [len(payload)], limit)

    def test_partial_read_cannot_finish_a_successful_install(self):
        with self.assertRaisesRegex(ValueError, 'Unconsumed'):
            with self.opener(ShortReader(self.encoded), self.sizes, len(self.source)) as stream:
                stream.read(4)


@unittest.skipUnless(sys.platform == 'darwin' and host_codec.system_decoder(), 'macOS system XZ decoder')
class MacOSPreparedXZ(PreparedXZ):
    opener = staticmethod(host_codec.open_xz)

    def test_actual_decoder_processes_the_valid_frames(self):
        with patch.object(codec, 'expand', side_effect=AssertionError('Unexpected stdlib fallback')):
            self.assertEqual(self.decode(self.encoded, self.sizes), self.source)


class HostDecoderCompatibility(unittest.TestCase):
    def test_unavailable_library_or_symbol_uses_the_standard_decoder(self):
        expected = b'compatible payload'
        wire = codec.compress(expected)
        for library in (Mock(side_effect=OSError), Mock(return_value=object())):
            with patch.object(sys, 'platform', 'darwin'), patch.object(host_codec.ctypes, 'CDLL', library):
                with host_codec.open_xz(io.BytesIO(wire), [len(wire)], len(expected)) as source:
                    self.assertEqual(source.read(), expected)

    def test_only_unsupported_filters_or_checks_can_retry_the_verified_decoder(self):
        raw = b'data'
        part = codec.compress(raw)
        for status in (host_codec.OPTIONS_ERROR, host_codec.UNSUPPORTED_CHECK):
            self.assertEqual(host_codec.expand(Mock(return_value=status), part, len(raw), True), raw)
        with patch.object(codec, 'expand', side_effect=AssertionError('Unexpected fallback')):
            for status in (6, 9, 10):  # Memory limit, invalid data, output too small.
                with self.assertRaises(ValueError):
                    host_codec.expand(Mock(return_value=status), part, len(raw), True)
            native = Mock()
            for limit in (0, codec.PART_BYTES + 1):
                with self.assertRaises(ValueError):
                    host_codec.expand(native, part, limit, True)
            native.assert_not_called()


class EncoderTests(unittest.TestCase):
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
