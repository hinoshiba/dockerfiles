import unittest

from apple_runtime_smoke import split_image


class SmokeImageReferenceTests(unittest.TestCase):
    def test_immutable_release_is_preserved_through_make_tag(self):
        digest = 'sha256:' + 'b' * 64
        self.assertEqual(split_image('hinoshiba/workbench:202648@' + digest),
                         ('hinoshiba', 'workbench', '202648@' + digest))
        self.assertEqual(split_image('localhost:5000/org/claude-codex:candidate'),
                         ('localhost:5000/org', 'claude-codex', 'candidate'))
        self.assertEqual(split_image('alpine:3.20'), ('library', 'alpine', '3.20'))

    def test_malformed_pins_and_missing_tags_are_rejected(self):
        for value in ('hinoshiba/workbench@sha256:' + 'c' * 64, 'localhost:5000/org/workbench',
                      'org/workbench:v1@', 'org/workbench:v1@sha256:ab', 'org/workbench:v1@@' + 'b' * 64):
            with self.subTest(value=value), self.assertRaises(ValueError):
                split_image(value)
