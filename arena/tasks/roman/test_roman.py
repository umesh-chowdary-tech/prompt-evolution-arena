import unittest
from roman import to_roman


class TestRoman(unittest.TestCase):
    def test_three(self):
        self.assertEqual(to_roman(3), "III")

    def test_ten(self):
        self.assertEqual(to_roman(10), "X")


if __name__ == "__main__":
    unittest.main()
