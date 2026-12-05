"""Check preloaded playback lifecycle through the real line protocol, without hardware."""

from collections import deque
from fractions import Fraction
import importlib.util
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib


SCRIPTS = Path(__file__).resolve().parents[1]
LAB_SPEC = importlib.util.spec_from_file_location("xuesu_pulse_lab", SCRIPTS / "xuesu_pulse_lab.py")
lab = importlib.util.module_from_spec(LAB_SPEC)
LAB_SPEC.loader.exec_module(lab)
SPEC = importlib.util.spec_from_file_location("xuesu_pulse_preload", SCRIPTS / "xuesu_pulse_preload.py")
preload = importlib.util.module_from_spec(SPEC)
with patch.dict(sys.modules, {"xuesu_pulse_lab": lab}):
    SPEC.loader.exec_module(preload)

PROFILE = {"mode": "pulse", "active_frames": 6, "black_budget": 8,
           "white_budget": 8, "scan_hz": 50, "hold_power": 1, "spi_hz": 4_000_000,
           "budget_mode": "legacy"}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0, seconds)


class FakeSerial:
    """Wire peer with configurable delays/errors; no driver or optical model."""

    def __init__(self, clip, clock, *, upload_seconds=0, baseline_seconds=0,
                 outcome="natural_stop", fault=None, reuse=False, budget_modes=("legacy", "history")):
        self.clip, self.clock = clip, clock
        self.upload_seconds, self.baseline_seconds = upload_seconds, baseline_seconds
        self.outcome, self.fault = outcome, fault
        self.lines = deque()
        self.commands = []
        self.payloads = []
        self.pending = None
        self.frames = {i: clip.frame(i) for i in range(clip.count)} if reuse else {}
        self.count, self.fps = clip.count, clip.fps
        self.played_at = None
        self.play_command_at = None
        self.running = False
        self.finished = False
        self.closed = False
        self.budget_modes = budget_modes
        self.budget_mode = "legacy"

    def reply(self, kind, value):
        value = json.dumps(value) if isinstance(value, dict) else str(value)
        self.lines.append(f"XPL1 {kind} {value}\n".encode())

    def loaded(self):
        ordered = b"".join(struct.pack("<I", zlib.crc32(self.frames[i])) for i in sorted(self.frames))
        identity = f"{zlib.crc32(ordered):08x}"
        return {"clip_frames": self.count, "clip_loaded_frames": len(self.frames),
                "clip_fps_num": self.fps.numerator, "clip_fps_den": self.fps.denominator,
                "clip_crc32": "wrong-identity" if self.fault == "identity" else identity}

    def status(self):
        return {**self.loaded(), "active": self.running, "powered": self.running,
                "error": "none", "pending_pixels": 1 if self.running else 0,
                "remaining_frames": 8 if self.running else 0, "playback_complete": self.finished,
                "budget_mode": self.budget_mode}

    def write(self, data):
        if self.pending is not None:
            sequence, size, declared_crc = self.pending
            self.pending = None
            if len(data) != size or zlib.crc32(data) != declared_crc:
                raise AssertionError("host sent invalid binary payload")
            self.payloads.append(data)
            self.frames[sequence] = data
            self.clock.sleep(self.upload_seconds)
            if self.fault == "upload_interrupt":
                raise KeyboardInterrupt()
            if self.fault == "upload_timeout":
                return
            checksum = declared_crc ^ 1 if self.fault == "crc" else declared_crc
            ack_sequence = sequence + 1 if self.fault == "stored_sequence" else sequence
            self.reply("STORED", f"{ack_sequence} {checksum:08x} " + json.dumps(self.loaded()))
            return
        command = data.decode("ascii").strip()
        self.commands.append(command)
        words = command.split()
        if command in ("PULSE_LAB", "XPL1 HELLO"):
            info = {"protocol": 1, "width": 400, "height": 300, "ready": True}
            if self.budget_modes is not None:
                info["budget_modes"] = self.budget_modes
            self.reply("INFO", info)
        elif command == "XPL1 STOP":
            self.running = False
            self.reply("STOPPED", self.status())
        elif words[:2] == ["XPL1", "CLIP"]:
            self.count, self.fps = int(words[2]), Fraction(int(words[3]), int(words[4]))
            self.frames.clear()
            self.reply("CLIP_READY", self.loaded())
        elif words[:2] == ["XPL1", "STORE"]:
            sequence, size, checksum = int(words[2]), int(words[3]), int(words[4], 16)
            if self.fault == "ready_sequence":
                self.reply("READY", sequence + 1)
            else:
                self.pending = sequence, size, checksum
                self.reply("READY", sequence)
        elif words[:2] == ["XPL1", "PLAY"]:
            self.play_command_at = self.clock()
            self.clock.sleep(self.baseline_seconds)
            self.played_at = self.clock()
            self.running = True
            self.finished = False
            self.budget_mode = words[10] if len(words) == 11 and self.fault != "budget_mode" else "legacy"
            self.reply("PLAYING", self.status())
        elif command == "XPL1 STATUS":
            if self.running:
                if self.outcome == "status_timeout":
                    return
                if self.outcome == "button_stop":
                    self.running = False
                    self.reply("STOPPED", self.status())
                    return
                if (self.outcome != "never_finishes"
                        and self.clock() - self.played_at >= self.count / self.fps + 0.5):
                    self.running = False
                    self.finished = True
                    self.reply("STOPPED" if self.outcome == "natural_stop" else "STATUS", self.status())
                    return
            self.reply("STATUS", self.status())
        else:
            raise AssertionError(f"unexpected host command: {command}")

    def readline(self):
        return self.lines.popleft() if self.lines else b""

    def close(self):
        self.closed = True


class NoisyTelemetrySerial(FakeSerial):
    def __init__(self, *args, corrupt_samples=(), response_seconds=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.corrupt_samples = set(corrupt_samples)
        self.response_seconds = response_seconds
        self.samples = 0

    def write(self, data):
        polling = self.pending is None and data == b"XPL1 STATUS\n" and self.played_at is not None
        super().write(data)
        if polling:
            self.samples += 1
            self.clock.sleep(self.response_seconds)
            if self.samples in self.corrupt_samples:
                original = self.lines.pop()
                prefix = original.split(b" ", 2)[:2]
                self.lines.append(b" ".join(prefix) + b' {"active":false,[582108] [INF] [MEM] Free...\n')


class PulsePreloadTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="xuesu-pulse-preload-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def clip(self, count=4, fps=2):
        path = self.root / f"clip-{count}-{fps}.xpl"
        lab.write_clip(path, (bytes([i % 256]) * lab.FRAME_BYTES for i in range(count)),
                       count, Fraction(fps), {"purpose": "protocol test"})
        return lab.Clip(path)

    def run_fake(self, clip, *, reuse=False, profile=None, **options):
        clock = Clock()
        serial = FakeSerial(clip, clock, reuse=reuse, **options)
        report = preload.run(clip, lab.Protocol(serial, clock, clock.sleep), profile or PROFILE,
                             reuse_clip=reuse, settle_seconds=1)
        return report, serial, clock

    def test_slow_preload_and_cold_baseline_do_not_consume_play_time(self):
        report, serial, clock = self.run_fake(self.clip(20, 10), upload_seconds=1, baseline_seconds=2)
        self.assertEqual(report["preload_host_s"], 20)
        self.assertEqual(report["baseline_handshake_s"], 2)
        self.assertEqual(report["duration_limit_ms"], 3000)
        self.assertEqual(serial.play_command_at, 120)
        self.assertEqual(serial.played_at, 122)
        self.assertEqual([c for c in serial.commands if c.startswith("XPL1 PLAY")],
                         ["XPL1 PLAY pulse 6 8 8 50 1 3000 4000000"])
        self.assertEqual(report["playback_host_s"], 2.5)
        self.assertEqual(clock(), 124.5)
        self.assertTrue(report["completed"])
        self.assertTrue(report["stop_confirmed"])
        self.assertIsNone(report["error"])

    def test_bad_frame_ack_or_clip_identity_never_plays_and_always_stops(self):
        clip = self.clip()
        for fault in ("ready_sequence", "stored_sequence", "crc", "identity"):
            with self.subTest(fault=fault):
                report, serial, _ = self.run_fake(clip, fault=fault)
                self.assertFalse(any(c.startswith("XPL1 PLAY") for c in serial.commands))
                self.assertFalse(report["completed"])
                self.assertIsNotNone(report["error"])
                self.assertTrue(report["stop_confirmed"])
                self.assertEqual(serial.commands[-1], "XPL1 STOP")
                if fault == "ready_sequence":
                    self.assertEqual(serial.payloads, [])

    def test_upload_timeout_or_interrupt_stops_without_play(self):
        clip = self.clip()
        for fault in ("upload_timeout", "upload_interrupt"):
            with self.subTest(fault=fault):
                report, serial, _ = self.run_fake(clip, fault=fault)
                self.assertIsNotNone(report["error"])
                self.assertTrue(report["stop_confirmed"])
                self.assertFalse(any(c.startswith("XPL1 PLAY") for c in serial.commands))
                self.assertEqual(serial.commands[-1], "XPL1 STOP")

    def test_natural_stopped_event_and_terminal_status_both_complete(self):
        clip = self.clip()
        for outcome in ("natural_stop", "natural_status"):
            with self.subTest(outcome=outcome):
                report, serial, _ = self.run_fake(clip, outcome=outcome)
                self.assertTrue(report["completed"])
                self.assertTrue(report["stop_confirmed"])
                self.assertIsNone(report["error"])
                self.assertTrue(report["statuses"][-1]["device"]["playback_complete"])
                self.assertEqual(serial.commands[-1], "XPL1 STOP")

    def test_button_early_stop_with_no_driver_error_is_not_completion(self):
        report, serial, _ = self.run_fake(self.clip(), outcome="button_stop")
        self.assertTrue(report["stop_confirmed"])
        self.assertFalse(report["completed"])
        self.assertIn("before natural completion", report["error"])
        self.assertEqual(report["stop_reply"]["error"], "none")
        self.assertEqual(serial.commands[-1], "XPL1 STOP")

    def test_corrupt_status_or_stopped_telemetry_recovers_without_stopping_playback(self):
        clip = self.clip()
        # Sample 10 is the natural STOPPED event; the next STATUS must recover it.
        for corrupt_samples in ((1,), (10,), (1, 2, 4, 5)):
            with self.subTest(corrupt_samples=corrupt_samples):
                clock = Clock()
                serial = NoisyTelemetrySerial(clip, clock, corrupt_samples=corrupt_samples)
                report = preload.run(clip, lab.Protocol(serial, clock, clock.sleep), PROFILE, settle_seconds=1)
                self.assertTrue(report["completed"])
                self.assertTrue(report["stop_confirmed"])
                self.assertIsNone(report["error"])
                self.assertEqual(len(report["telemetry_errors"]), len(corrupt_samples))
                self.assertTrue(all(e["host_elapsed_s"] >= 0 and "JSONDecodeError" in e["error"]
                                    for e in report["telemetry_errors"]))
                self.assertEqual(serial.commands.count("XPL1 STOP"), 2)
                self.assertEqual(sum("[INF] [MEM]" in e["line"] for e in report["events"]), len(corrupt_samples))
                if corrupt_samples == (1, 2, 4, 5):
                    self.assertEqual([e["consecutive"] for e in report["telemetry_errors"]], [1, 2, 1, 2])

    def test_three_consecutive_corrupt_telemetry_samples_stop_and_report_error(self):
        clip, clock = self.clip(), Clock()
        serial = NoisyTelemetrySerial(clip, clock, corrupt_samples=(1, 2, 3, 4))
        report = preload.run(clip, lab.Protocol(serial, clock, clock.sleep), PROFILE, settle_seconds=1)
        self.assertFalse(report["completed"])
        self.assertTrue(report["stop_confirmed"])
        self.assertIn("three consecutive malformed", report["error"])
        self.assertEqual(len(report["telemetry_errors"]), 3)
        self.assertEqual(serial.samples, 3)
        self.assertEqual(serial.commands[-1], "XPL1 STOP")

    def test_malformed_control_json_is_not_retried_as_telemetry(self):
        clip = self.clip()
        for kind in ("CLIP_READY", "STORED", "PLAYING"):
            with self.subTest(kind=kind):
                class CorruptControlSerial(FakeSerial):
                    def reply(self, reply_kind, value):
                        if reply_kind == kind:
                            prefix = " ".join(value.split(" ", 2)[:2]) + " " if kind == "STORED" else ""
                            value = prefix + '{"bad":[MEM]'
                        super().reply(reply_kind, value)

                clock = Clock()
                serial = CorruptControlSerial(clip, clock)
                report = preload.run(clip, lab.Protocol(serial, clock, clock.sleep), PROFILE, settle_seconds=1)
                self.assertFalse(report["completed"])
                self.assertTrue(report["stop_confirmed"])
                self.assertIn("JSONDecodeError", report["error"])
                self.assertEqual(report["telemetry_errors"], [])
                self.assertEqual(serial.commands[-1], "XPL1 STOP")
                self.assertEqual(sum(c.startswith("XPL1 PLAY") for c in serial.commands), int(kind == "PLAYING"))

    def test_host_deadline_and_silent_status_timeout_both_issue_stop(self):
        clip = self.clip()
        for outcome, message in (("never_finishes", "host deadline exceeded"),
                                 ("status_timeout", "timed out waiting for STATUS")):
            with self.subTest(outcome=outcome):
                report, serial, clock = self.run_fake(clip, outcome=outcome)
                self.assertFalse(report["completed"])
                self.assertIn(message, report["error"])
                self.assertTrue(report["stop_confirmed"])
                self.assertEqual(serial.commands[-1], "XPL1 STOP")
                self.assertLessEqual(clock() - serial.played_at, 6.25)

    def test_reuse_verifies_identity_without_allocating_or_uploading(self):
        report, serial, _ = self.run_fake(self.clip(), reuse=True)
        self.assertTrue(report["completed"])
        self.assertEqual(report["uploads"], [])
        self.assertEqual(serial.payloads, [])
        self.assertFalse(any(c.startswith(("XPL1 CLIP", "XPL1 STORE")) for c in serial.commands))
        self.assertLess(serial.commands.index("XPL1 STATUS"),
                        next(i for i, c in enumerate(serial.commands) if c.startswith("XPL1 PLAY")))

    def test_reuse_wrong_clip_is_rejected_before_play(self):
        report, serial, _ = self.run_fake(self.clip(), reuse=True, fault="identity")
        self.assertIsNotNone(report["error"])
        self.assertFalse(any(c.startswith("XPL1 PLAY") for c in serial.commands))
        self.assertTrue(report["stop_confirmed"])

    def test_spi_profiles_remain_explicit_and_other_settings_identical(self):
        clip = self.clip()
        for spi_hz in (4_000_000, 8_000_000, 10_000_000):
            with self.subTest(spi_hz=spi_hz):
                report, serial, _ = self.run_fake(clip, profile={**PROFILE, "spi_hz": spi_hz})
                self.assertTrue(report["completed"])
                self.assertIn(f"XPL1 PLAY pulse 6 8 8 50 1 3000 {spi_hz}", serial.commands)

    def test_budget_mode_default_preserves_wire_and_history_can_reuse_clip(self):
        clip = self.clip()
        old_profile = {key: value for key, value in PROFILE.items() if key != "budget_mode"}
        report, serial, _ = self.run_fake(clip, profile=old_profile, budget_modes=None)
        self.assertTrue(report["completed"])
        self.assertEqual(report["profile"]["budget_mode"], "legacy")
        self.assertIn("XPL1 PLAY pulse 6 8 8 50 1 3000 4000000", serial.commands)
        report, serial, _ = self.run_fake(clip, reuse=True, profile={**PROFILE, "budget_mode": "history"})
        self.assertTrue(report["completed"])
        self.assertEqual(report["profile"]["budget_mode"], "history")
        self.assertEqual(report["play_reply"]["budget_mode"], "history")
        self.assertIn("XPL1 PLAY pulse 6 8 8 50 1 3000 4000000 history", serial.commands)
        self.assertFalse(any(c.startswith(("XPL1 STORE", "XPL1 CLIP")) for c in serial.commands))

    def test_history_unsupported_or_unconfirmed_never_silently_falls_back(self):
        clip = self.clip()
        profile = {**PROFILE, "budget_mode": "history"}
        for capability in (None, ["legacy"], "history"):
            with self.subTest(capability=capability):
                report, serial, _ = self.run_fake(clip, profile=profile, budget_modes=capability)
                self.assertIn("does not advertise", report["error"])
                self.assertFalse(any(c.startswith(("XPL1 PLAY", "XPL1 STORE", "XPL1 CLIP"))
                                     for c in serial.commands))
                self.assertTrue(report["stop_confirmed"])
                self.assertFalse(report["completed"])
        report, serial, _ = self.run_fake(clip, profile=profile, fault="budget_mode")
        self.assertIn("does not match", report["error"])
        self.assertTrue(report["stop_confirmed"])
        self.assertFalse(report["completed"])

    def test_cli_history_profile_is_validated_before_opening_serial(self):
        clip = self.clip()
        with patch.object(lab, "SerialTransport") as transport, patch("sys.stderr"):
            result = preload.main([str(clip.path), "--port", "NEVER_OPEN", "--output", str(self.root / "history"),
                                   "--budget-mode", "history", "--black-budget", "8", "--white-budget", "9"])
        self.assertEqual(result, 2)
        transport.assert_not_called()

    def test_report_never_overwrites_either_existing_output(self):
        for suffix in (".json", ".csv"):
            with self.subTest(suffix=suffix):
                prefix = self.root / suffix[1:] / "result"
                prefix.parent.mkdir()
                existing = Path(str(prefix) + suffix)
                existing.write_bytes(b"preserve existing evidence")
                with self.assertRaisesRegex(ValueError, "output exists"):
                    preload.save_report({"statuses": []}, prefix)
                self.assertEqual(existing.read_bytes(), b"preserve existing evidence")
                other = Path(str(prefix) + (".csv" if suffix == ".json" else ".json"))
                self.assertFalse(other.exists())

    def test_cli_existing_output_rejects_before_opening_serial(self):
        clip = self.clip()
        prefix = self.root / "existing"
        Path(str(prefix) + ".csv").write_text("retained", encoding="utf-8")
        with patch.object(lab, "SerialTransport") as transport, patch("sys.stderr"):
            result = preload.main([str(clip.path), "--port", "NEVER_OPEN", "--output", str(prefix)])
        self.assertEqual(result, 2)
        transport.assert_not_called()

    def test_resource_and_profile_bounds_fail_before_any_device_command(self):
        clip = self.clip()
        bad_cases = [(clip, {**PROFILE, "spi_hz": 20_000_000}, 1),
                     (clip, {**PROFILE, "mode": "stock-fast"}, 1),
                     (clip, {**PROFILE, "budget_mode": "unknown"}, 1),
                     (clip, {**PROFILE, "budget_mode": "history", "white_budget": 9}, 1),
                     (clip, PROFILE, float("nan")), (clip, PROFILE, 0.5),
                     (self.clip(301, 60), PROFILE, 1), (self.clip(11, 1), PROFILE, 1)]
        for candidate, profile, settle in bad_cases:
            with self.subTest(count=candidate.count, profile=profile, settle=settle):
                clock = Clock()
                serial = FakeSerial(candidate, clock)
                with self.assertRaises(ValueError):
                    preload.run(candidate, lab.Protocol(serial, clock, clock.sleep), profile,
                                settle_seconds=settle)
                self.assertEqual(serial.commands, [])


if __name__ == "__main__":
    unittest.main()
