import os
import unittest

import numpy as np

import detect


class LetterboxTest(unittest.TestCase):
    def test_wide_frame_is_scaled_to_width_and_padded_at_bottom(self):
        frame = np.full((720, 1280, 3), 7, dtype=np.uint8)
        out, scale = detect.letterbox(frame, 640, 640)
        self.assertEqual(out.shape, (640, 640, 3))
        self.assertAlmostEqual(scale, 0.5)
        self.assertTrue((out[:360] == 7).all())
        self.assertTrue((out[360:] == detect.PAD_VALUE).all())

    def test_tall_frame_is_padded_at_right(self):
        frame = np.full((1000, 500, 3), 9, dtype=np.uint8)
        out, scale = detect.letterbox(frame, 640, 640)
        self.assertAlmostEqual(scale, 0.64)
        self.assertTrue((out[:, :320] == 9).all())
        self.assertTrue((out[:, 320:] == detect.PAD_VALUE).all())


class DetectionsTest(unittest.TestCase):
    def nms(self, per_class):
        out = [np.zeros((0, 5), dtype=np.float32) for _ in range(80)]
        for class_id, boxes in per_class.items():
            out[class_id] = np.array(boxes, dtype=np.float32)
        return out

    def test_box_maps_back_to_frame_pixels(self):
        # 1280x720 frame, scale 0.5: the frame fills the top 360 rows.
        nms = self.nms({0: [[0.25, 0.5, 0.5, 0.75, 0.9]]})
        dets = detect.to_detections(nms, 640, 640, 0.5, 1280, 720, 0.4)
        self.assertEqual(len(dets), 1)
        class_id, score, x0, y0, x1, y1 = dets[0]
        self.assertEqual(class_id, 0)
        self.assertAlmostEqual(score, 0.9, places=5)
        self.assertAlmostEqual(x0, 640.0)
        self.assertAlmostEqual(y0, 320.0)
        self.assertAlmostEqual(x1, 960.0)
        self.assertAlmostEqual(y1, 640.0)

    def test_low_scores_are_dropped_and_rest_sorted(self):
        nms = self.nms({
            2: [[0.1, 0.1, 0.2, 0.2, 0.5]],
            5: [[0.1, 0.1, 0.3, 0.3, 0.8], [0.1, 0.1, 0.2, 0.2, 0.1]],
        })
        dets = detect.to_detections(nms, 640, 640, 1.0, 640, 640, 0.4)
        self.assertEqual([(d[0], round(d[1], 2)) for d in dets],
                         [(5, 0.8), (2, 0.5)])

    def test_box_in_padding_is_clamped_or_dropped(self):
        # A box entirely in the bottom padding collapses to the frame edge.
        nms = self.nms({0: [[0.8, 0.1, 0.9, 0.2, 0.9]]})
        dets = detect.to_detections(nms, 640, 640, 0.5, 1280, 720, 0.4)
        self.assertEqual(dets, [])

    def test_unknown_class_gets_a_generic_name(self):
        self.assertEqual(detect.class_name(0), "person")
        self.assertEqual(detect.class_name(79), "toothbrush")
        self.assertEqual(detect.class_name(80), "class 80")


class EnvTest(unittest.TestCase):
    def test_out_of_range_values_are_refused(self):
        os.environ["DETECT_PORT"] = "70000"
        try:
            with self.assertRaises(ValueError):
                detect.env_int("DETECT_PORT", 8080, 1, 65535)
        finally:
            del os.environ["DETECT_PORT"]

    def test_default_when_unset(self):
        os.environ.pop("DETECT_SCORE", None)
        self.assertEqual(detect.env_float("DETECT_SCORE", 0.4, 0.0, 1.0), 0.4)


if __name__ == "__main__":
    unittest.main()
