"""Signed darkness, hidden white saturation and held-out independence."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from xuesu_response_calibration import chart_layout
    from xuesu_response_model import State, advance, fit_response, supported
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "cv2"):
        raise
    raise unittest.SkipTest("requires numpy and opencv-python") from exc


class RelaxationModelTests(unittest.TestCase):
    def test_signed_endpoint_and_hidden_reverse_history(self):
        # Generate independent observations, without using the predictor being tested.
        def endpoint(actions):
            z = 1.0
            for action in actions:
                if action == ".":
                    z += .2 * (min(1, max(0, z)) - z)
                else:
                    target, gain = {"b": (-.4, .35), "B": (-.4, .7), "w": (1.35, .6)}[action]
                    z += gain * (target - z)
            return min(1, z)

        patches = [dict(p, white=endpoint(p["actions"])) for p in chart_layout()]
        model, metrics = fit_response(patches)
        self.assertTrue(model["validated"], metrics)
        self.assertEqual(model["schema"], 2)
        self.assertAlmostEqual(metrics["heldout_max"], 0, places=5)
        self.assertAlmostEqual(metrics["training_loo_mae"], 0, places=5)
        self.assertGreater(metrics["hold_drift_max"], .12)
        self.assertAlmostEqual(metrics["hold_drift_error_max"], 0, places=5)
        for p in patches:
            state = State()
            for action in p["actions"]:
                state = advance(model, state, action)
            self.assertAlmostEqual(state.white, p["white"], places=5)
        self.assertFalse(supported(model, State(white=1.0, latent=8.0), "b"))
        # Changing only withheld values must change validation, never the dynamics.
        wrong = [dict(p, white=.5) if p["held_out"] else p for p in patches]
        bad, _ = fit_response(wrong)
        self.assertFalse(bad["validated"])
        self.assertEqual({**bad, "validated": True}, model)


if __name__ == "__main__":
    unittest.main()
