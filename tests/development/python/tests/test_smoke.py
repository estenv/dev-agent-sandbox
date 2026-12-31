import unittest

from development_smoke import marker  # ty: ignore[import-not-found]


class MarkerTest(unittest.TestCase):
    def test_formats_smoke_marker(self):
        self.assertEqual(marker("python"), "python-smoke")
        self.assertEqual(marker("other"), "other-smoke")
