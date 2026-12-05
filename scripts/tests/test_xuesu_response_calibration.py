"""Test the deployed firmware's patch histories, camera geometry and optical holdout."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import cv2
    import numpy as np
    import xuesu_response_calibration as calibration
    from xuesu_response_model import State, advance, fit_response, supported
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "cv2"):
        raise
    raise unittest.SkipTest("requires numpy and opencv-python") from exc


class CalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.layout = calibration.chart_layout()

    def chart(self):
        panel = np.ones((400, 300), dtype=float)

        def fill(box, val):
            x, y, w, h = box
            panel[y:y+h, x:x+w] = val

        for cx, cy in calibration.MARKERS.astype(int):
            for size, level in ((21, 0), (15, 1), (9, 0)):
                fill((cx-size//2, cy-size//2, size, size), level)
        fill((32, 12, 8, 8), 0)
        fill((48, 12, 8, 8), 0)
        for i in range(20):
            fill((21+13*i, 356, 7, 8), 0.1)
        training_model = {"gain": {"b": 0.37, "B": 0.59, "w": 0.52}, "reverse": 0.74,
                          "reverse_after_hold": 1.27}
        for patch in self.layout:
            state = State()
            for action in patch["actions"]:
                state = advance(training_model, state, action)
            fill(patch["sample"], state.white)
            fill(patch["black"], 0)
        y, x = np.mgrid[:400, :300]
        codes = 41 + .012*x + .024*y + panel * (167 - .018*y)
        return cv2.cvtColor(np.uint8(codes), cv2.COLOR_GRAY2BGR)

    def test_rotated_perspective_uneven_light_and_state_prediction(self):
        src = np.float32([[0, 0], [299, 0], [299, 399], [0, 399]])
        dst = np.float32([[867, 120], [895, 773], [110, 804], [71, 93]])
        h = cv2.getPerspectiveTransform(src, dst)
        image = cv2.warpPerspective(self.chart(), h, (1000, 900), borderValue=(24, 22, 28))
        ok, jpg = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        report = calibration.analyze(cv2.imdecode(jpg, cv2.IMREAD_COLOR), self.layout)
        self.assertTrue(report["model"]["validated"], report["validation"])
        self.assertEqual(report["validation"]["heldout_unique"], 6)
        self.assertLess(report["validation"]["heldout_max"], .036)
        model = report["model"]
        self.assertTrue(supported(model, State(), "b"))
        self.assertFalse(supported(model, State(.45, "white", 17), "w"))
        drift = [dict(p, white=0.70) if p["actions"].lstrip(".") == "bbbbb........" else p
                 for p in report["patches"]]
        unstable, metrics = fit_response(drift)
        self.assertGreater(metrics["hold_drift_max"], metrics["limits_reference_fraction"]["hold_drift_max"])
        self.assertFalse(unstable["validated"])
        # Unseen histories never affect training.
        changed = [dict(p, white=0.0) if p["held_out"] else p for p in report["patches"]]
        bad, _ = fit_response(changed)
        self.assertEqual(bad["gain"], model["gain"])
        self.assertFalse(bad["validated"])
        # Disagreement between nominally identical patches invalidates the model.
        repeated = next(p for p in report["patches"] if p["actions"].lstrip(".") == "bbbbb")
        changed = [dict(p, white=1.0) if p["index"] == repeated["index"] else p for p in report["patches"]]
        self.assertFalse(fit_response(changed)[0]["validated"])

    def test_reject_partial_and_clipped(self):
        corners = calibration.MARKERS.tolist()
        image = self.chart()
        v1 = image.copy()
        v1[12:20, 48:56] = image[12:20, 56:64]
        with self.assertRaisesRegex(ValueError, "response_v2"):
            calibration.analyze(v1, self.layout, corners)
        incomplete = image.copy()
        incomplete[356:364, 268:275] = 210
        with self.assertRaisesRegex(ValueError, "final step"):
            calibration.analyze(incomplete, self.layout, corners)
        x, y, w, h = self.layout[0]["white_ref"]
        image[y:y+h, x:x+w] = 255
        with self.assertRaisesRegex(ValueError, "clipped"):
            calibration.analyze(image, self.layout, corners)
        with self.assertRaisesRegex(ValueError, "finder centers"):
            calibration.analyze(np.zeros_like(image), self.layout)

    def test_small_hole_in_finder_border(self):
        scale = 4
        image = cv2.resize(self.chart(), None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
        # The small bright island is another child of the bottom-left outer band.
        cv2.circle(image, (16*scale, 392*scale+2), 3, (208, 208, 208), -1)
        chart = calibration.sample_chart(image, self.layout)
        expected = calibration.MARKERS * scale + (scale - 1) / 2
        np.testing.assert_allclose(chart["corner_centers"], expected, atol=3)

    def test_signed_sample_below_local_reference_and_sensor_clipping(self):
        image = self.chart()
        corners = calibration.MARKERS.tolist()
        x, y, w, h = self.layout[0]["sample"]
        image[y:y+h, x:x+w] = 6
        chart = calibration.sample_chart(image, self.layout, corners)
        self.assertLess(chart["patches"][0]["white"], -.20)
        self.assertGreaterEqual(chart["capture_quality"]["samples_below_local_black"], 1)
        image[y:y+h, x:x+w] = 0
        with self.assertRaisesRegex(ValueError, "clipped sample"):
            calibration.sample_chart(image, self.layout, corners)

    def test_video_requires_two_matching_finished_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "calibration.avi"
            video = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (300, 400))
            self.assertTrue(video.isOpened())
            try:
                image = self.chart()
                for _ in range(10):
                    video.write(image)
            finally:
                video.release()
            report = calibration.analyze_video(path, self.layout, calibration.MARKERS.tolist())
            self.assertTrue(report["model"]["validated"])
            self.assertEqual(report["video"]["endpoint_frames"], [5, 9])
