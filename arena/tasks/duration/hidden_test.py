import unittest
from duration import parse_duration


class HiddenDuration(unittest.TestCase):
    def test_all_units(self):
        self.assertEqual(parse_duration("2h15m10s"), 8110)

    def test_days(self):
        self.assertEqual(parse_duration("1d2h"), 93600)

    def test_spaces_and_case(self):
        self.assertEqual(parse_duration(" 1H 5M "), 3900)

    def test_invalid(self):
        for bad in ["", "abc", "10x", "h5"]:
            with self.assertRaises(ValueError):
                parse_duration(bad)


if __name__ == "__main__":
    unittest.main()
