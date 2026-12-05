from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import xuesu_response_policy as policy
from xuesu_response_model import State


def simple_response(model, state, command):
    change = {".": 0.0, "b": -0.28, "B": -0.50, "w": 0.30}[command]
    return State(white=max(0.0, min(1.0, state.white + change)))


class ResponsePolicyTest(unittest.TestCase):
    def test_lookahead_requires_two_measured_white_drives_and_retains_signed_black(self):
        model = {"validated": True, "hold": "relax_to_reference", "gain": {"b": .32, "B": .63, "w": .58},
                 "latent_target": {"black": -.48, "white": 1.41}, "relaxation_per_hold": .15}
        self.assertEqual(policy.white_drives_to_saturation(model), 2)
        self.assertLess(policy.optical_error(model, -.20, False), policy.optical_error(model, 0., False))
        white, black = bytes([255])*15000, bytes(15000)
        frames = [black, white, white, white, black, black]
        result = policy.compare_lookahead(model, frames)
        for lap in result["cold_and_second_loop"]:
            self.assertEqual(lap["skipped_white_pixel_drives"], 60000)
            self.assertEqual(lap["affected_reversals"], 60000)
            self.assertGreater(lap["mean_first_black_gain_on_affected"], 0)
        model["gain"]["w"] = .39
        with self.assertRaisesRegex(ValueError, "deployed profile"):
            policy.compare_lookahead(model, frames)

    def test_reference_history_and_total_dose(self):
        targets = [1, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1]
        self.assertEqual("".join(policy.reference_actions(targets, [True] * len(targets))), ".Bbbb..wwwww.")

    @patch.object(policy, "advance", simple_response)
    @patch.object(policy, "supported", return_value=True)
    def test_only_allowed_drive_within_slot_and_budget(self, _):
        for extension in (False, True):
            for goal in (False, True):
                for spent in (0, 24, 30) if not goal else (0, 32, 40):
                    for level in (0.0, 0.4, 1.0):
                        state = State(white=level)
                        base = "w" if goal else "b"
                        action, ok = policy.choose({"validated": True}, state, spent,
                                                   [goal, not goal, goal], [extension] * 3, [base] * 3)
                        self.assertTrue(ok)
                        self.assertIn(action, (".w" if goal else (".bB" if extension else ".b")))
                        self.assertLessEqual(spent + policy.SCANS[action], policy.LIMIT[goal])
                        safe = base if spent + policy.SCANS[base] <= policy.LIMIT[goal] else "."
                        self.assertLessEqual(abs(simple_response({}, state, action).white - goal),
                                             abs(simple_response({}, state, safe).white - goal))

    @patch.object(policy, "advance", simple_response)
    @patch.object(policy, "supported", return_value=True)
    def test_saturated_pixel_can_stop_early(self, _):
        action, ok = policy.choose({"validated": True}, State(white=0), 12, [0, 1, 1],
                                   [False] * 3, ["b", "w", "w"])
        self.assertEqual((action, ok), (".", True))

    @patch.object(policy, "advance", simple_response)
    @patch.object(policy, "supported", return_value=True)
    def test_already_available_boost_can_correct_an_underdriven_pixel(self, _):
        # A different region has already enabled the longer global waveform.
        # This pixel, still too light on its second black frame, can share it.
        self.assertEqual(policy.choose({"validated": True}, State(white=0.7), 6, [0, 0, 0],
                                       [True, False, False], ["b", "b", "b"]), ("B", True))

    @patch.object(policy, "supported", return_value=False)
    def test_unsupported_state_uses_bounded_reference(self, _):
        for validated in (True, False):
            self.assertEqual(policy.choose({"validated": validated}, State(), 24, [0], [True], ["B"]),
                             (".", False))
            self.assertEqual(policy.choose({"validated": validated}, State(), 0, [0], [True], ["B"]),
                             ("B", False))

    def test_later_in_range_action_does_not_restore_an_unmeasured_state(self):
        def next_state(model, state, command):
            if command == ".":
                return state
            direction = "white" if command == "w" else "black"
            return State(white=simple_response(model, state, command).white, direction=direction)

        def has_measurement(model, state, command):
            return not (state.direction == "black" and command == "w")

        white = bytes([255]) * 15000
        with patch.object(policy, "advance", next_state), patch.object(policy, "supported", has_measurement):
            result = policy.compare({"validated": True}, [white, bytes(15000), white, white], 200)
        self.assertEqual(result["pixel_slots"], 4)
        self.assertEqual(result["unsupported_steps"], 1)
        self.assertEqual(result["steps_excluded_for_history"], 3)
