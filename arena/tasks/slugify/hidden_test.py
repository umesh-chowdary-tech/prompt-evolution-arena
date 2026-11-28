import unittest
from slugify import slugify


class HiddenSlugify(unittest.TestCase):
    def test_collapse_spaces(self):
        self.assertEqual(slugify("  Many   spaces  here "), "many-spaces-here")

    def test_existing_hyphens(self):
        self.assertEqual(slugify("Spider-Man -- Far From Home"), "spider-man-far-from-home")

    def test_digits_kept(self):
        self.assertEqual(slugify("Top 10 Tips (2026)"), "top-10-tips-2026")

    def test_empty(self):
        self.assertEqual(slugify("!!!"), "")


if __name__ == "__main__":
    unittest.main()
