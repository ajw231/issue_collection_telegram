import unittest
from high60.market import parse_chart


class PriceTests(unittest.TestCase):
    def test_close_not_high(self):
        self.assertEqual(parse_chart(b'<item data="20261210|100|160|80|110|250|0.15" />'),
                         {"20261210": (110, 250)})

    def test_reject_invalid_chart(self):
        for data in (b"", b"<html>unavailable", b'<item data="20261211|3" />'):
            with self.assertRaises(ValueError):
                parse_chart(data)
