import tempfile
import unittest
from pathlib import Path

from PIL import Image

from pixcut.image_to_cut import process_images


class LayoutMarginTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.image_path = Path(self.temp_dir.name) / "sticker.png"
        Image.new("RGBA", (80, 80), (220, 40, 40, 255)).save(self.image_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def layout(self, *, left_margin_mm=0, padding_mm=10, margin_mm=5):
        return process_images(
            [self.image_path],
            dpi=100,
            left_margin_mm=left_margin_mm,
            padding_mm=padding_mm,
            margin_mm=margin_mm,
        )[0]

    def test_left_margin_is_applied_as_a_full_horizontal_offset(self):
        baseline = self.layout(left_margin_mm=0).placed[0]
        shifted = self.layout(left_margin_mm=20).placed[0]

        self.assertEqual(shifted.x - baseline.x, int(20 / 25.4 * 100))

    def test_padding_and_cut_margin_remain_outside_the_artwork(self):
        tall_path = Path(self.temp_dir.name) / "tall.png"
        Image.new("RGBA", (100, 2000), (40, 80, 220, 255)).save(tall_path)
        result = process_images(
            [tall_path], dpi=100, left_margin_mm=0, padding_mm=10, margin_mm=5
        )[0]
        placed = result.placed[0]
        cut_xs = [x for contour in placed.contours for x, _y in contour]
        cut_ys = [y for contour in placed.contours for _x, y in contour]

        padding_px = int(10 / 25.4 * 100)
        cut_margin_px = round(5 / 25.4 * 100)
        self.assertGreaterEqual(min(cut_xs), padding_px - 1)
        self.assertGreaterEqual(min(cut_ys), padding_px - 1)
        self.assertAlmostEqual(max(cut_ys), 700 - padding_px, delta=2)
        self.assertAlmostEqual(placed.x - min(cut_xs), cut_margin_px, delta=2)


if __name__ == "__main__":
    unittest.main()
