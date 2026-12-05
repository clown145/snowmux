"""Exercise clip integrity, orientation and serial lifecycle without a real device."""

import csv
from fractions import Fraction
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "xuesu_pulse_lab.py"
SPEC = importlib.util.spec_from_file_location("xuesu_pulse_lab", SCRIPT)
lab = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lab)

PROFILE = {"mode": "pulse", "active_frames": 1, "black_budget": 8,
           "white_budget": 8, "scan_hz": 50, "hold_power": 1, "budget_mode": "legacy"}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.000001)


class SlowTransport(lab.MockTransport):
    def __init__(self, clock, delay=0.24, failure=None):
        super().__init__()
        self.clock, self.delay, self.failure = clock, delay, failure

    def write(self, data):
        binary = self.pending is not None
        if binary:
            self.clock.sleep(self.delay)
        super().write(data)
        if binary and self.failure:
            # The device accepted the bytes; the host sees an interrupted/failed read.
            self.lines.clear()
            if self.failure == "crc":
                self._reply('XPL1 ACK 0 00000000 {}')
            elif self.failure == "interrupt":
                raise KeyboardInterrupt()
            elif self.failure == "timeout":
                pass


class PulseLabHostTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="xuesu-pulse-host-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def clip(self, count=30, fps=15):
        path = self.root / "test.xpl"
        lab.write_clip(path, (lab.pattern_frame("motion", i, Fraction(fps)) for i in range(count)),
                       count, Fraction(fps), {"kind": "test"})
        return lab.Clip(path)

    def test_clip_round_trip_and_exclusive_output(self):
        clip = self.clip(2)
        self.assertEqual(clip.frame(1), lab.pattern_frame("motion", 1, Fraction(15)))
        self.assertEqual(clip.count, 2)
        self.assertEqual(len(clip.sha256), 64)
        with self.assertRaises(FileExistsError):
            lab.write_clip(clip.path, [], 1, Fraction(15), {})
        self.assertTrue(clip.path.exists())

    def test_reject_corrupt_metadata_payload_sequence_and_tail(self):
        original = self.clip(2)
        contents = original.path.read_bytes()
        for name, offset in (("metadata", lab.HEADER.size + 4),
                             ("sequence", original.offset),
                             ("payload", original.offset + lab.RECORD.size)):
            with self.subTest(name=name):
                damaged = bytearray(contents)
                damaged[offset] ^= 1
                path = self.root / (name + ".xpl")
                path.write_bytes(damaged)
                with self.assertRaises((ValueError, json.JSONDecodeError)):
                    lab.Clip(path)
        for name, data in (("truncated", contents[:-1]), ("tail", contents + b"!")):
            path = self.root / (name + ".xpl")
            path.write_bytes(data)
            with self.assertRaises(ValueError):
                lab.Clip(path)

    def test_incomplete_generation_removes_own_output(self):
        path = self.root / "incomplete.xpl"
        with self.assertRaises(ValueError):
            lab.write_clip(path, [b"\xff" * lab.FRAME_BYTES], 2, Fraction(15), {})
        self.assertFalse(path.exists())

    def test_pixels_white_msb_and_pbm_polarity(self):
        gray = bytearray([255] * (lab.WIDTH * lab.HEIGHT))
        gray[0] = gray[7] = gray[-1] = 0
        packed = lab.pack_gray(gray)
        self.assertEqual(packed[0], 0x7E)
        self.assertEqual(packed[-1], 0xFE)
        self.assertEqual(lab.pixel(packed, 0, 0), 0)
        output = self.root / "preview.pbm"
        lab.save_preview(packed, output)
        self.assertEqual(output.read_bytes().split(b"\n", 2)[2][0], 0x81)

    def test_static_text_survives_motion_and_bw_transitions(self):
        first = lab.pattern_frame("mixed", 0, Fraction(15))
        later = lab.pattern_frame("mixed", 25, Fraction(15))
        self.assertNotEqual(first, later)
        self.assertEqual(first[220 * 50:270 * 50], later[220 * 50:270 * 50])
        self.assertEqual(set(lab.pattern_frame("bw", 0, Fraction(15))), {255})
        self.assertEqual(set(lab.pattern_frame("bw", 15, Fraction(15))), {0})

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_real_ffmpeg_portrait_corners_map_clockwise(self):
        # Native-sized, unscaled PGM makes a wrong rotation or polarity observable.
        gray = bytearray([255] * (300 * 400))
        for y in range(10):
            for x in range(10):
                gray[y * 300 + x] = 0
        source = self.root / "corners.pgm"
        source.write_bytes(b"P5\n300 400\n255\n" + gray)
        frames = list(lab.video_frames(source, 1, Fraction(25), "portrait", "letterbox", "cw", 128))
        self.assertEqual(len(frames), 1)
        self.assertEqual(lab.pixel(frames[0], 399, 0), 0)
        self.assertEqual(lab.pixel(frames[0], 0, 0), 1)
        self.assertEqual(lab.pixel(frames[0], 399, 299), 1)

    def test_latest_slot_skips_late_targets_and_does_not_count_optical_fps(self):
        clock = Clock()
        transport = SlowTransport(clock)
        protocol = lab.Protocol(transport, clock, clock.sleep)
        report = lab.run_session(self.clip(), protocol, PROFILE, seconds=1, settle_seconds=0.2)
        self.assertIsNone(report["error"])
        indices = [sample["clip_frame"] for sample in report["rows"]]
        self.assertGreater(indices[1] - indices[0], 1)
        self.assertGreater(report["skipped_clip_frames"], 0)
        self.assertTrue(report["stop_confirmed"])
        self.assertTrue(report["mock"])
        self.assertIsNone(report["visual_review"]["settled_ms"])
        self.assertIsNone(report["visual_review"]["best_profile"])
        self.assertIn("not physical", report["ack_semantics"])
        self.assertEqual(transport.commands[-1], "XPL1 STOP")
        self.assertLessEqual(report["rows"][-1]["host_elapsed_s"], 1)

    def test_crc_error_and_keyboard_interrupt_both_stop(self):
        clip = self.clip()
        for failure in ("crc", "interrupt", "timeout"):
            with self.subTest(failure=failure):
                clock = Clock()
                transport = SlowTransport(clock, failure=failure)
                report = lab.run_session(clip, lab.Protocol(transport, clock, clock.sleep), PROFILE,
                                         seconds=1, settle_seconds=0.2)
                self.assertIsNotNone(report["error"])
                self.assertTrue(report["stop_confirmed"])
                self.assertIn("XPL1 STOP", transport.commands)

    def test_frame_ack_and_ready_are_checked(self):
        class WrongReady(lab.MockTransport):
            def _reply(self, value):
                super()._reply("XPL1 READY 99" if value.startswith("XPL1 READY") else value)
        transport = WrongReady()
        transport.started = True
        clock = Clock()
        with self.assertRaisesRegex(lab.ProtocolError, "READY sequence"):
            lab.Protocol(transport, clock, clock.sleep).frame(1, b"\xff" * lab.FRAME_BYTES)
        with self.assertRaises(ValueError):
            lab.Protocol(transport).frame(1, b"short")

    def test_device_session_limit_is_recorded_and_other_stops_are_errors(self):
        clip = self.clip()
        class StoppedTransport(SlowTransport):
            def write(self, data):
                binary = self.pending is not None
                super().write(data)
                if binary:
                    self.lines.clear()
                    self._reply('XPL1 STOPPED ' + json.dumps({"error": self.reason,
                                                            "pending_pixels": 25, "active": False}))
        for reason in ("session_limit", "drive_limit", "busy_timeout"):
            with self.subTest(reason=reason):
                clock = Clock()
                transport = StoppedTransport(clock)
                transport.reason = reason
                report = lab.run_session(clip, lab.Protocol(transport, clock, clock.sleep),
                                         PROFILE, seconds=1, settle_seconds=0.2)
                self.assertEqual(report["device_stop"]["pending_pixels"], 25)
                self.assertEqual(report["error"] is None, reason == "session_limit")
                self.assertTrue(report["stop_confirmed"])

    def test_invalid_limits_never_start(self):
        clip = self.clip()
        transport = lab.MockTransport()
        for seconds in (0, 0.5, 30.1, float("nan")):
            with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                lab.run_session(clip, lab.Protocol(transport), PROFILE, seconds=seconds)
        for field, value in (("active_frames", 9), ("black_budget", 32), ("scan_hz", 60)):
            with self.assertRaises(ValueError):
                lab.validate_profile(dict(PROFILE, **{field: value}))
        self.assertFalse(transport.commands)

    def test_budget_mode_defaults_keep_legacy_wire_and_history_is_explicit(self):
        clip = self.clip()
        without_mode = {key: value for key, value in PROFILE.items() if key != "budget_mode"}
        self.assertEqual(lab.validate_profile(without_mode)["budget_mode"], "legacy")
        for mode in ("legacy", "history"):
            with self.subTest(mode=mode):
                clock = Clock()
                transport = SlowTransport(clock)
                if mode == "legacy":
                    transport.budget_modes = None  # Missing capability is old firmware, still supported.
                report = lab.run_session(clip, lab.Protocol(transport, clock, clock.sleep),
                                         {**without_mode, "budget_mode": mode}, seconds=1, settle_seconds=0.2)
                self.assertIsNone(report["error"])
                self.assertEqual(report["profile"]["budget_mode"], mode)
                suffix = " 4000000 history" if mode == "history" else ""
                self.assertIn("XPL1 START pulse 1 8 8 50 1 1000" + suffix, transport.commands)
                self.assertEqual(report["start_reply"]["budget_mode"], mode)
        arguments = ["stream", str(clip.path), "--mock", "--output", str(self.root / "cli")]
        self.assertEqual(lab.build_parser().parse_args(arguments).budget_mode, "legacy")
        self.assertEqual(lab.build_parser().parse_args(arguments + ["--budget-mode", "history"]).budget_mode,
                         "history")

    def test_history_preflight_and_reply_prevent_silent_legacy_fallback(self):
        clip = self.clip()
        profile = {**PROFILE, "budget_mode": "history"}
        for capability in (None, ["legacy"], "history"):
            with self.subTest(capability=capability):
                clock = Clock()
                transport = SlowTransport(clock)
                transport.budget_modes = capability
                report = lab.run_session(clip, lab.Protocol(transport, clock, clock.sleep), profile,
                                         seconds=1, settle_seconds=0.2)
                self.assertIn("does not advertise", report["error"])
                self.assertFalse(any(command.startswith("XPL1 START") for command in transport.commands))
                self.assertTrue(report["stop_confirmed"])
        class WrongBudgetReply(SlowTransport):
            def _reply(self, value):
                super()._reply('XPL1 STARTED {"budget_mode":"legacy"}'
                               if value.startswith("XPL1 STARTED") else value)
        clock = Clock()
        transport = WrongBudgetReply(clock)
        report = lab.run_session(clip, lab.Protocol(transport, clock, clock.sleep), profile,
                                 seconds=1, settle_seconds=0.2)
        self.assertIn("does not match", report["error"])
        self.assertFalse(any(command.startswith("XPL1 FRAME") for command in transport.commands))
        self.assertTrue(report["stop_confirmed"])

    def test_invalid_history_profiles_are_rejected_without_device_commands(self):
        clip = self.clip()
        transport = lab.MockTransport()
        for overrides in ({"budget_mode": "unknown"}, {"budget_mode": "history", "white_budget": 9},
                          {"budget_mode": "history", "mode": "stock-fast"},
                          {"budget_mode": "history", "mode": "stock-full"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                lab.run_session(clip, lab.Protocol(transport), {**PROFILE, **overrides}, seconds=1)
        self.assertFalse(transport.commands)

    def test_sweep_is_one_explicit_factor(self):
        profiles = lab.sweep_profiles(PROFILE, "scan_hz=50,65")
        self.assertEqual([p["scan_hz"] for p in profiles], [50, 65])
        for profile in profiles:
            self.assertEqual({k: v for k, v in profile.items() if k != "scan_hz"},
                             {k: v for k, v in PROFILE.items() if k != "scan_hz"})
        for bad in ("scan_hz=50,50", "scan_hz=50;active_frames=2", "scan_hz=60", "mode=pulse"):
            with self.assertRaises(ValueError):
                lab.sweep_profiles(PROFILE, bad)

    def test_report_json_csv_preserve_profile_and_manual_fields(self):
        clock = Clock()
        report = lab.run_session(self.clip(), lab.Protocol(lab.MockTransport(), clock, clock.sleep),
                                 PROFILE, seconds=1, settle_seconds=0.2)
        output = self.root / "trial.01"
        lab.save_report(report, output)
        loaded = json.loads(Path(str(output) + ".json").read_text(encoding="utf-8"))
        self.assertEqual(loaded["profile"], PROFILE)
        self.assertIsNone(loaded["visual_review"]["first_visible_ms"])
        with Path(str(output) + ".csv").open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), len(report["rows"]))
        self.assertEqual(rows[0]["scan_hz"], "50")
        self.assertEqual(rows[0]["phase"], "mock")
        self.assertEqual(rows[0]["budget_mode"], "legacy")
        with self.assertRaises(ValueError):
            lab.save_report(report, output)

    def test_serial_resume_recreates_queue_and_invalidates_shared_readiness_on_oom(self):
        """Run the real clock-wake resume method and helper in separate translation units."""
        from test_reading_ui_regressions import method

        repo = SCRIPT.parents[1]
        compiler = shutil.which("g++")
        bundled = repo / ".pio/xuesu-host/w64devkit/bin/g++.exe"
        if not compiler and bundled.is_file():
            compiler = str(bundled)
        if not compiler:
            self.skipTest("a host C++ compiler is needed for the serial resume regression")
        (self.root / "Logging.h").write_text(r'''
#pragma once
#include <cstddef>
struct SerialFake {
  bool fail = false;
  size_t queueBytes = 0;
  size_t setRxBufferSize(size_t bytes) { queueBytes = fail ? 0 : bytes; return queueBytes; }
  void end() { queueBytes = 0; }
  void begin(unsigned) { if (!queueBytes) queueBytes = 256; }
};
extern SerialFake logSerial;
#define Serial logSerial
''', encoding="utf-8")
        power = (repo / "lib/hal/HalPowerManager.cpp").read_text(encoding="utf-8")
        resume = self.root / "resume.cpp"
        resume.write_text(r'''
#include <XuesuPulseLabSerial.h>
#include <cassert>
#include <cstdint>
struct HalGPIO {
  bool xuesuClockWakeKeyPending() const { return false; }
  bool endXuesuClockWakeWatch() const { return true; } // User presses at the final sleep handoff.
};
struct HalPowerManager {
  bool armXuesuDeepSleep() const { return true; }
  bool armXuesuClockTimer(uint64_t) const { return true; }
  void continueXuesuClockSleep(HalGPIO&, uint64_t) const;
};
namespace freeink {
struct PowerManager {
  static void powerDownRailsForSleep() {}
  static void deepSleep() { assert(false && "the key cancelled deep sleep"); }
};
}
constexpr int ESP_SLEEP_WAKEUP_TIMER = 1;
void esp_sleep_disable_wakeup_source(int) {}
''' + method(power, "void HalPowerManager::continueXuesuClockSleep(") + r'''
void resumeSerial() {
  HalGPIO gpio;
  HalPowerManager power;
  power.continueXuesuClockSleep(gpio, 1000);
}
''', encoding="utf-8")
        harness = self.root / "serial.cpp"
        harness.write_text(r'''
#include <XuesuPulseLabSerial.h>
#include <cassert>
SerialFake logSerial;
void resumeSerial();
int main() {
  assert(!xuesuPulseLab::serialRxReady());
  assert(xuesuPulseLab::prepareSerialRx());
  logSerial.begin(115200);
  assert(logSerial.queueBytes == 16384 && xuesuPulseLab::serialRxReady());
  resumeSerial();
  assert(logSerial.queueBytes == 16384 && xuesuPulseLab::serialRxReady());
  logSerial.fail = true;
  resumeSerial();
  // HWCDC can fall back to its normal queue, but the lab must now refuse entry.
  assert(logSerial.queueBytes == 256 && !xuesuPulseLab::serialRxReady());
  logSerial.fail = false;
  resumeSerial();
  assert(logSerial.queueBytes == 16384 && xuesuPulseLab::serialRxReady());
}
''', encoding="utf-8")
        executable = self.root / "serial_resume.exe"
        command = [compiler, "-std=c++20", "-fno-exceptions", "-Wall", "-Wextra", "-Werror",
                   "-DFREEINK_DEVICE_XUESU_300=1", "-DCROSSMUX_XUESU_PULSE_LAB=1", "-DENABLE_SERIAL_LOG",
                   "-I" + str(self.root), "-I" + str(repo / "lib/hal"),
                   str(harness), str(resume), "-o", str(executable)]
        environment = dict(os.environ, PATH=str(Path(compiler).resolve().parent) + os.pathsep + os.environ.get("PATH", ""))
        compiled = subprocess.run(command, capture_output=True, text=True, timeout=30, env=environment)
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        ran = subprocess.run([str(executable)], capture_output=True, text=True, timeout=10, env=environment)
        self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_lab_boot_waits_for_both_real_home_routes_and_their_own_paint(self):
        """Run production routing/readiness methods; status-bar presence is insufficient."""
        from test_reading_ui_regressions import method, run_cpp

        repo = SCRIPT.parents[1]
        source = (repo / "src/activities/ActivityManager.cpp").read_text(encoding="utf-8")
        methods = "\n".join(method(source, name) for name in (
            "void ActivityManager::goHome(", "void ActivityManager::goToInxRecent(",
            "bool ActivityManager::isForegroundHomeShown(", "bool ActivityManager::isXuesuPulseLabHomeShown(",
            "bool ActivityManager::showsMainTabStatusBar("))
        run_cpp(r'''
#include <atomic>
#include <cassert>
#include <cstdint>
#include <memory>
#include <string>
#include <utility>
#include <vector>
enum class HomeMenuItem { NONE, FILE_BROWSER, RECENTS, LIBRARY, OPDS_BROWSER, FILE_TRANSFER, SETTINGS_MENU, APPS };
enum class MainTabFocus { Tabs, Content };
enum class Language { EN, ZH_CN };
struct CrossPointSettings {
  int onboardingVersion = 1, language = 1;
  static bool requiresOnboarding(int) { return false; }
} SETTINGS;
struct UserGuide { static void installIfPending(bool) {} };
struct UITheme {
  bool tabs = false;
  static UITheme& getInstance() { static UITheme theme; return theme; }
  bool hasMainTabs() const { return tabs; }
};
struct RecentBooks {
  std::vector<int> books;
  const std::vector<int>& getBooks() const { return books; }
} RECENT_BOOKS;
struct Activity {
  std::string name;
  bool statusBar = false;
  virtual ~Activity() = default;
  bool hasMainTabStatusBar() const { return statusBar; }
};
struct HomeActivity : Activity { explicit HomeActivity(HomeMenuItem) { name = "Home"; } };
struct InxRecentActivity : Activity { InxRecentActivity() { name = "InxRecent"; statusBar = true; } };
struct ActivityManager {
  enum class PendingAction { None, Push, Pop, Replace, ReplaceForSleep };
  std::atomic<PendingAction> pendingAction{PendingAction::None};
  std::unique_ptr<Activity> currentActivity, pendingActivity;
  MainTabFocus mainTabFocus = MainTabFocus::Tabs;
  bool mainTabEntryReleasePending = false;
  uint32_t screenVisit = 10;
  std::atomic<uint32_t> paintedVisit{10};
  template<class T, class... Args> void replaceActivityWith(Args&&... args) {
    pendingActivity = std::make_unique<T>(std::forward<Args>(args)...);
    pendingAction = PendingAction::Replace;
  }
  void goToInxRecent();
  void goHome(HomeMenuItem initialMenuItem = HomeMenuItem::NONE);
  bool isForegroundHomeShown() const;
  bool isXuesuPulseLabHomeShown() const;
  bool showsMainTabStatusBar() const;
  void applyPending() {
    currentActivity = std::move(pendingActivity);
    ++screenVisit;
    pendingAction = PendingAction::None;
  }
};
''' + methods + r'''
int main() {
  using Pending = ActivityManager::PendingAction;
  for (const bool tabs : {false, true}) {
    for (const bool hasBooks : {false, true}) {
      UITheme::getInstance().tabs = tabs;
      RECENT_BOOKS.books.assign(hasBooks ? 1 : 0, 1);
      ActivityManager manager;
      assert(!manager.isXuesuPulseLabHomeShown());
      manager.currentActivity = std::make_unique<HomeActivity>(HomeMenuItem::NONE);
      assert(manager.isXuesuPulseLabHomeShown() && manager.isForegroundHomeShown());
      manager.goHome();
      assert(manager.pendingActivity->name == (tabs ? "InxRecent" : "Home"));
      assert(!manager.isXuesuPulseLabHomeShown()); // Even a painted outgoing Home cannot bypass pending replacement.
      manager.applyPending();
      assert(!manager.isXuesuPulseLabHomeShown()); // Old visit's paint must not acknowledge the new page.
      if (tabs) {
        assert(manager.showsMainTabStatusBar()); // This older predicate deliberately lacks a paint guard.
        assert(manager.mainTabFocus == (hasBooks ? MainTabFocus::Content : MainTabFocus::Tabs));
      }
      manager.paintedVisit = manager.screenVisit;
      assert(manager.isXuesuPulseLabHomeShown());
      assert(manager.isForegroundHomeShown() == !tabs); // Ordinary Home/BLE semantics remain unchanged.
      for (const auto action : {Pending::Push, Pending::Pop, Pending::Replace, Pending::ReplaceForSleep}) {
        manager.pendingAction = action;
        assert(!manager.isXuesuPulseLabHomeShown());
      }
      manager.pendingAction = Pending::None;
      ++manager.screenVisit;
      assert(!manager.isXuesuPulseLabHomeShown());
    }
  }
  ActivityManager other;
  other.currentActivity = std::make_unique<Activity>();
  other.currentActivity->statusBar = true;
  for (const char* name : {"Settings", "SettingsList", "FileBrowser", "Apps", "Reader", "Crash", "LanguageSelect"}) {
    other.currentActivity->name = name;
    assert(other.showsMainTabStatusBar());
    assert(!other.isXuesuPulseLabHomeShown());
  }
}
''', defines=("FREEINK_DEVICE_XUESU_300=1", "CROSSMUX_XUESU_PULSE_LAB=1"))

    def test_lab_fast_loop_sleeps_only_after_safe_inactivity(self):
        """Run the real exclusive-loop helper; it must reach system sleep without leaving the lab first."""
        from test_reading_ui_regressions import method, run_cpp

        source = (SCRIPT.parents[1] / "src/main.cpp").read_text(encoding="utf-8")
        self.assertEqual(source.count("if (runXuesuPulseLabLoop(lastActivityTime)) return;"), 2)
        helper = method(source, "static bool runXuesuPulseLabLoop(")
        run_cpp(r'''
#include <cassert>
#include <cstdint>
uint32_t nowMs = 0;
uint32_t millis() { return nowMs; }
unsigned lastDelay = 0, sleeps = 0;
bool lastTimeout = false;
void delay(unsigned ms) { lastDelay = ms; }
void enterDeepSleep(bool timeout = false) { ++sleeps; lastTimeout = timeout; }
struct XuesuPulseLabActivity {
  static inline bool owned = false, serialObserved = false;
  static bool ownsConsole() { return owned; }
  static bool takeSerialActivity() { bool value = serialObserved; serialObserved = false; return value; }
};
struct Input {
  bool pressed = false, released = false;
  bool wasAnyPressed() const { return pressed; }
  bool wasAnyReleased() const { return released; }
} mappedInputManager;
struct Serial { unsigned bytes = 0; unsigned available() const { return bytes; } } logSerial;
struct Settings { uint32_t timeout = 1000; uint32_t getSleepTimeoutMs() const { return timeout; } } SETTINGS;
struct Power {
  unsigned calls = 0, transitions = 0;
  bool lowPower = false;
  void setPowerSaving(bool value) { if (value != lowPower) ++transitions; lowPower = value; ++calls; }
} powerManager;
struct HalPowerManager { static constexpr uint32_t IDLE_POWER_SAVING_MS = 3000; };
namespace pageturner {
struct Hold { bool value = false; bool load() const { return value; } } holdsCpu;
}
struct Manager {
  bool busy = false, finishOnLoop = false, beginOnLoop = false, exitOnLoop = false, request = false;
  bool serialDuringLoop = false;
  unsigned addSerialOnLoop = 0, loops = 0;
  uint32_t loopCost = 0;
  bool preventAutoSleep() const { return busy; }
  bool takeSleepRequest() { const bool value = request; request = false; return value; }
  void loop() {
    ++loops; nowMs += loopCost; logSerial.bytes = addSerialOnLoop;
    if (serialDuringLoop) { powerManager.setPowerSaving(false); XuesuPulseLabActivity::serialObserved = true; }
    if (finishOnLoop) { busy = false; finishOnLoop = false; }
    if (beginOnLoop) { busy = true; beginOnLoop = false; }
    if (exitOnLoop) { XuesuPulseLabActivity::owned = false; exitOnLoop = false; }
  }
} activityManager;
''' + helper + r'''
unsigned long frameworkLastActivity = 0;
bool runXuesuPulseLabLoop() { return runXuesuPulseLabLoop(frameworkLastActivity); }
void enter(uint32_t now) {
  XuesuPulseLabActivity::owned = false;
  assert(!runXuesuPulseLabLoop());
  activityManager = Manager{}; mappedInputManager = Input{}; logSerial.bytes = 0;
  XuesuPulseLabActivity::owned = true; nowMs = now;
  assert(runXuesuPulseLabLoop());
}
int main() {
  enter(100000); assert(sleeps == 0 && lastDelay == 10);
  nowMs += 999; runXuesuPulseLabLoop(); assert(sleeps == 0);
  ++nowMs; runXuesuPulseLabLoop(); assert(sleeps == 1 && lastTimeout);
  SETTINGS.timeout = 0; nowMs += 10000000; runXuesuPulseLabLoop(); assert(sleeps == 1); // Never.
  SETTINGS.timeout = 1000;
  enter(200000); activityManager.busy = true;
  nowMs += 10000; runXuesuPulseLabLoop(); assert(sleeps == 1 && lastDelay == 1);
  activityManager.finishOnLoop = true; nowMs += 5000;
  runXuesuPulseLabLoop(); assert(sleeps == 1); // A long playback starts a fresh idle period at completion.
  nowMs += 999; runXuesuPulseLabLoop(); assert(sleeps == 1);
  ++nowMs; runXuesuPulseLabLoop(); assert(sleeps == 2);
  enter(300000);
  nowMs += 999; logSerial.bytes = 1; runXuesuPulseLabLoop(); assert(sleeps == 2 && lastDelay == 1);
  nowMs += 999; activityManager.addSerialOnLoop = 1;
  runXuesuPulseLabLoop(); assert(sleeps == 2 && lastDelay == 1); // Arrival during Activity work also counts.
  activityManager.addSerialOnLoop = 0; logSerial.bytes = 0;
  nowMs += 999; runXuesuPulseLabLoop(); assert(sleeps == 2);
  ++nowMs; runXuesuPulseLabLoop(); assert(sleeps == 3);
  enter(400000);
  nowMs += 999; mappedInputManager.pressed = true; runXuesuPulseLabLoop();
  mappedInputManager.pressed = false; mappedInputManager.released = true; nowMs += 999;
  runXuesuPulseLabLoop(); mappedInputManager.released = false; assert(sleeps == 3);
  nowMs += 999; runXuesuPulseLabLoop(); assert(sleeps == 3);
  activityManager.beginOnLoop = true; ++nowMs; runXuesuPulseLabLoop();
  assert(sleeps == 3 && lastDelay == 1); // Confirm/host START wins over the expired pre-loop idle state.
  activityManager.request = true; nowMs += 10000; runXuesuPulseLabLoop();
  assert(sleeps == 3 && activityManager.request); // Never consume a sleep request while HV/receive/playback is live.
  activityManager.finishOnLoop = true; runXuesuPulseLabLoop();
  assert(sleeps == 4 && !lastTimeout && !activityManager.request);
  enter(500000); activityManager.exitOnLoop = true; nowMs += 900;
  assert(runXuesuPulseLabLoop() && !XuesuPulseLabActivity::owned);
  assert(frameworkLastActivity == nowMs); // Ordinary Home must not inherit the stale pre-lab clock.
  assert(!runXuesuPulseLabLoop());
  XuesuPulseLabActivity::owned = true; nowMs += 100000;
  runXuesuPulseLabLoop(); assert(sleeps == 4); // No stale epoch after manual Back/EXIT and reentry.
  enter(UINT32_MAX - 500); nowMs = 498; runXuesuPulseLabLoop(); assert(sleeps == 4);
  nowMs = 499; runXuesuPulseLabLoop(); assert(sleeps == 5); // Wrap-safe unsigned elapsed time.
  SETTINGS.timeout = 0; enter(600000);
  const auto beforeLowPower = powerManager.transitions;
  nowMs += 2999; runXuesuPulseLabLoop(); assert(!powerManager.lowPower);
  ++nowMs; runXuesuPulseLabLoop(); assert(powerManager.lowPower);
  for (unsigned i = 0; i < 10; ++i) { nowMs += 10; runXuesuPulseLabLoop(); }
  assert(powerManager.transitions == beforeLowPower + 1); // Idle does not bounce 80/240 MHz each pass.
  pageturner::holdsCpu.value = true; runXuesuPulseLabLoop(); assert(!powerManager.lowPower);
  pageturner::holdsCpu.value = false; runXuesuPulseLabLoop(); assert(powerManager.lowPower);
  mappedInputManager.pressed = true; runXuesuPulseLabLoop(); assert(!powerManager.lowPower);
  mappedInputManager.pressed = false; nowMs += 3000; runXuesuPulseLabLoop(); assert(powerManager.lowPower);
  const auto beforeLateSerial = powerManager.transitions;
  activityManager.serialDuringLoop = true; nowMs += 1; runXuesuPulseLabLoop();
  assert(!powerManager.lowPower && frameworkLastActivity == nowMs && lastDelay == 1);
  activityManager.serialDuringLoop = false; runXuesuPulseLabLoop();
  assert(powerManager.transitions == beforeLateSerial + 1); // Consumed late input prevents an immediate downclock/sleep.
}
''')

    def test_actual_activity_crc_timeout_and_input_lifecycle(self):
        """Compile the production parser with fake HAL/serial; no physical panel is used."""
        repo = SCRIPT.parents[1]
        compiler = shutil.which("g++")
        bundled = repo / ".pio/xuesu-host/w64devkit/bin/g++.exe"
        if not compiler and bundled.is_file():
            compiler = str(bundled)
        if not compiler:
            self.skipTest("a host C++ compiler is needed for the Activity integration test")
        include = self.root / "include"
        (include / "activities").mkdir(parents=True)
        (include / "components").mkdir()
        (include / "bringup").mkdir()
        (include / "Stub.h").write_text(r'''
#pragma once
#include <XuesuPulseLab.h>
#include <cassert>
#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <memory>
#include <new>
#include <string>
#include <utility>
#include <vector>
inline uint32_t nowMs = 0;
inline uint32_t millis() { return nowMs; }
struct FakePowerManager {
  bool lowPower = false;
  unsigned calls = 0;
  void setPowerSaving(bool enabled) { lowPower = enabled; ++calls; }
};
inline FakePowerManager powerManager;
struct FakeSerial {
  std::string incoming, output;
  size_t position = 0;
  unsigned writes = 0;
  size_t largestWrite = 0;
  uint32_t writeCostMs = 0;
  int available() const { return static_cast<int>(incoming.size() - position); }
  int read() { return available() ? static_cast<unsigned char>(incoming[position++]) : -1; }
  void printf(const char* format, ...) {
    char line[4096]; va_list args; va_start(args, format);
    const int bytes = std::vsnprintf(line, sizeof(line), format, args); va_end(args);
    assert(bytes >= 0 && static_cast<size_t>(bytes) < sizeof(line)); output += line;
  }
  void println(const char* line = "") { output += line; output += '\n'; }
  size_t write(const uint8_t* data, size_t bytes) {
    // Each production status is one complete, bounded line with room for its NUL.
    assert(bytes > 0 && bytes < 4096 && data[bytes - 1] == '\n');
    nowMs += writeCostMs;
    if (bytes > largestWrite) largestWrite = bytes;
    ++writes; output.append(reinterpret_cast<const char*>(data), bytes); return bytes;
  }
};
inline FakeSerial logSerial;
#define LOG_ERR(...) ((void)0)
template<class T, class... A> std::unique_ptr<T> makeUniqueNoThrow(A&&... a) {
  return std::unique_ptr<T>(new (std::nothrow) T(std::forward<A>(a)...));
}
class HalMemory {
 public:
  struct HeapStats { size_t freeBytes, totalBytes, minFreeBytes, largestBlockBytes; };
  static inline size_t liveBytes = 0, largest = 8 * 1024 * 1024, capacity = 8 * 1024 * 1024;
  static inline bool fail = false;
  struct Deleter {
    size_t bytes = 0;
    void operator()(uint8_t* pointer) const { delete[] pointer; liveBytes -= bytes; }
  };
  using PsramBuffer = std::unique_ptr<uint8_t[], Deleter>;
  static PsramBuffer allocatePsram(size_t n) {
    auto* buffer = fail ? nullptr : new (std::nothrow) uint8_t[n];
    if (buffer) liveBytes += n;
    return PsramBuffer(buffer, Deleter{buffer ? n : 0});
  }
  static HeapStats getPsramHeap() { return {capacity - liveBytes, capacity, 0, largest}; }
  static HeapStats getInternalHeap() { return {100000, 200000, 90000, 80000}; }
};
class HalDisplay {
 public:
  xuesuPulseLab::Status state;
  unsigned begins = 0, submits = 0, stops = 0, polls = 0, stockRefreshes = 0;
  uint8_t submittedPixels[15000]{};
  const uint8_t* borrowedSourceBuffer = nullptr; // Observe caller scratch after the HAL has copied it.
  uint8_t lastByte = 0;
  bool autoSettle = false;
  bool returnToIdleOnPoll = false;
  bool launchOnIdlePoll = false;
  unsigned idleLaunches = 0;
  uint32_t submitCostMs = 0;
  int settledSource = -1;
  uint8_t lastLaunchedByte = 0;
  uint32_t automaticBusyMs = 0, automaticBusyStartedMs = 0, launchedGeneration = 0;
  bool drainDriveOnStop = false;
  unsigned previewTargetCalls = 0, previewTargetFailures = 0;
  bool rejectTargetPreview = false, targetPreviewValid = false;
  uint8_t previewSource = 0;
  uint32_t previewDrive = 0, previewGeneration = 0;
  std::vector<uint8_t> launchSources, completedSources;
  std::vector<uint32_t> launchTimes;
  uint8_t oldFrontload[15000]{}, newFrontload[15000]{};
  bool frontloadBoost = false;
  uint8_t lastLowerOldSample = 0, lastLowerNewSample = 0, lastUpperOldSample = 0, lastUpperNewSample = 0;
  std::vector<bool> acceptedBoosts;
  bool pulseLabFrontloadPlanes(uint8_t*& old, uint8_t*& next) {
    assert(state.config.frontloadMode != xuesuPulseLab::FrontloadMode::Off && state.active);
    old = oldFrontload; next = newFrontload; return true;
  }
  bool pulseLabFrontloadStep(const uint8_t* old, const uint8_t* next, size_t bytes, bool boosted) {
    assert(old == oldFrontload && next == newFrontload && bytes == 15000 && state.phase == xuesuPulseLab::Phase::Idle);
    frontloadBoost = boosted;
    acceptedBoosts.push_back(boosted);
    lastLowerOldSample = old[2]; lastLowerNewSample = next[2];
    lastUpperOldSample = old[27]; lastUpperNewSample = next[27];
    lastLaunchedByte = static_cast<uint8_t>(state.drives);
    launchSources.push_back(lastLaunchedByte); launchTimes.push_back(nowMs);
    automaticBusyStartedMs = nowMs;
    state.powered = true; state.phase = xuesuPulseLab::Phase::Driving;
    launchedGeneration = ++state.submittedGeneration;
    return true;
  }
  bool pulseLabChartStep(uint8_t step) {
    assert(state.config.doseChart && state.active && state.phase == xuesuPulseLab::Phase::Idle);
    assert(step == state.drives);
    lastLaunchedByte = step;
    launchSources.push_back(step); launchTimes.push_back(nowMs);
    automaticBusyStartedMs = nowMs;
    state.powered = true; state.phase = xuesuPulseLab::Phase::Driving;
    return true;
  }
  bool pulseLabBegin() {
    ++begins; state = {}; targetPreviewValid = false;
    state.active = true; state.phase = xuesuPulseLab::Phase::Idle; return true;
  }
  bool pulseLabConfigure(const xuesuPulseLab::Config& config) {
    assert(state.active); state.config = config; state.busSpiHz = config.spiHz; return true;
  }
  bool pulseLabSubmit(const uint8_t* data, size_t bytes, uint32_t* generation = nullptr) {
    if (targetPreviewValid && previewSource == data[0] && previewGeneration == state.submittedGeneration &&
        static_cast<uint32_t>(previewDrive + 1) == state.drives) ++state.targetPreviewHits;
    targetPreviewValid = false;
    assert(state.active && bytes == 15000); ++submits; ++state.submittedGeneration; lastByte = data[0];
    if (generation) *generation = state.submittedGeneration;
    std::memcpy(submittedPixels, data, bytes);
    borrowedSourceBuffer = data;
    nowMs += submitCostMs;
    if (lastByte == settledSource) {
      state.pendingPixels = state.remainingFrames = 0; state.powered = false;
      state.settledGeneration = state.submittedGeneration; return true;
    }
    state.pendingPixels = 1; state.remainingFrames = 8; state.powered = true; return true;
  }
  bool pulseLabPreviewTarget(const uint8_t* data, size_t bytes) {
    assert(state.active && state.phase == xuesuPulseLab::Phase::Driving && bytes == 15000);
    assert(state.config.firstWhitePhotoBoost);
    ++previewTargetCalls;
    if (rejectTargetPreview) return false;
    if (previewTargetFailures) { --previewTargetFailures; return false; }
    targetPreviewValid = true; previewSource = data[0]; previewDrive = state.drives;
    previewGeneration = state.submittedGeneration;
    return true; // No budget, accepted generation, source pixels or physical counters change here.
  }
  bool pulseLabStockRefresh(const uint8_t* data, size_t bytes, bool) {
    ++stockRefreshes; return pulseLabSubmit(data, bytes);
  }
  void completeAutomaticDrive() {
    ++state.drives; state.drivenGeneration = launchedGeneration;
    if (state.config.doseChart || state.config.frontloadMode != xuesuPulseLab::FrontloadMode::Off) state.chartLastDoneMs = nowMs;
    if (frontloadBoost && state.config.frontloadMode != xuesuPulseLab::FrontloadMode::Off) ++state.frontloadDrives;
    completedSources.push_back(lastLaunchedByte);
    state.phase = xuesuPulseLab::Phase::Idle;
    // Distinct physical counters make dropped or doubled STOP accounting observable.
    state.lastActiveFrames = 6; state.totalActiveFrames += 6;
    state.returnBlackPixelFrames += 120; state.returnWhitePixelFrames += 72;
    state.boostWhitePixelFrames += 34; ++state.boostWhiteDrives;
    if (state.config.firstWhitePhotoBoost) {
      state.firstWhitePixelFrames += 10; ++state.firstWhiteDrives; state.lastWaveformFrames = 10;
    }
  }
  void pulseLabPoll() {
    ++polls;
    if (automaticBusyMs && state.phase == xuesuPulseLab::Phase::Driving &&
        nowMs - automaticBusyStartedMs >= automaticBusyMs) {
      completeAutomaticDrive();
      return;
    }
    if (returnToIdleOnPoll) {
      ++state.drives; state.drivenGeneration = state.submittedGeneration;
      state.phase = xuesuPulseLab::Phase::Idle;
      returnToIdleOnPoll = false;
      return; // Like the real driver, completion returns before a new Idle launch.
    }
    if (autoSettle && state.active) {
      state.phase = xuesuPulseLab::Phase::Idle;
      state.pendingPixels = state.remainingFrames = 0; state.powered = false;
      state.drivenGeneration = state.settledGeneration = state.submittedGeneration;
    }
    if (launchOnIdlePoll && state.active && state.phase == xuesuPulseLab::Phase::Idle && state.pendingPixels) {
      ++idleLaunches; lastLaunchedByte = lastByte; state.phase = xuesuPulseLab::Phase::Driving;
      if (automaticBusyMs) {
        automaticBusyStartedMs = nowMs; launchedGeneration = state.submittedGeneration;
        launchSources.push_back(lastByte); launchTimes.push_back(nowMs);
      }
    }
  }
  void pulseLabStop() {
    // The real HAL Stop synchronously drains an already-issued DRF; it does not
    // launch the submitted next target. A failed/stopped session has no drain.
    if (drainDriveOnStop && state.active && state.phase == xuesuPulseLab::Phase::Driving) {
      const uint32_t elapsed = nowMs - automaticBusyStartedMs;
      if (elapsed < automaticBusyMs) nowMs += automaticBusyMs - elapsed;
      completeAutomaticDrive();
    }
    ++stops; state.active = false; state.powered = false; state.phase = xuesuPulseLab::Phase::Stopped;
    targetPreviewValid = false;
    state.busSpiHz = 4000000;
  }
  xuesuPulseLab::Status pulseLabStatus() const { return state; }
};
inline HalDisplay display;
struct RenderLock {};
struct Rect { int x, y, width, height; };
class GfxRenderer {
 public:
  bool full = false;
  unsigned paints = 0, clears = 0;
  uint16_t getDisplayWidth() const { return 400; }
  uint16_t getDisplayHeight() const { return 300; }
  void requestNextFullRefresh() { full = true; }
  void clearScreen() { ++clears; }
  void displayBuffer() { ++paints; }
};
class MappedInputManager {
 public:
  enum class Button { Back, Confirm, Left, Right, Up, Down, Power, PageBack, PageForward, Count };
  static constexpr uint8_t kButtonCount = static_cast<uint8_t>(Button::Count);
  bool held[kButtonCount]{}, pressed[kButtonCount]{}, released[kButtonCount]{};
  bool isPressed(Button b) const { return held[static_cast<unsigned>(b)]; }
  bool wasPressed(Button b) const { return pressed[static_cast<unsigned>(b)]; }
  bool wasReleased(Button b) const { return released[static_cast<unsigned>(b)]; }
  struct Labels { const char* btn1; const char* btn2; const char* btn3; const char* btn4; };
  Labels mapLabels(const char* a, const char* b, const char* c, const char* d) const { return {a, b, c, d}; }
};
enum class StrId { STR_BACK, STR_XUESU_PULSE_VIDEO_TITLE, STR_XUESU_PULSE_VIDEO_HINT,
                   STR_XUESU_PULSE_VIDEO_PLAY, STR_XUESU_PULSE_VIDEO_LOAD_FAILED, STR_XUESU_PULSE_COMPARE,
                   STR_XUESU_PULSE_CALIBRATE };
class I18n {
 public:
  static I18n& getInstance() { static I18n i18n; return i18n; }
  const char* get(StrId) const { return "translated"; }
};
// Match the production macro: tr(conditional-expression) must fail compilation.
#define tr(id) I18n::getInstance().get(StrId::id)
class UITheme {
 public:
  static UITheme& getInstance() { static UITheme theme; return theme; }
  static Rect getContentArea(const GfxRenderer&) { return {0, 0, 300, 400}; }
  Rect getHeaderRect(const GfxRenderer&, bool) { return {0, 0, 300, 40}; }
  void drawHeader(GfxRenderer&, Rect, const char*) {}
  void drawPopupInContent(GfxRenderer&, Rect, const char*) {}
  void drawButtonHints(GfxRenderer&, const char*, const char*, const char*, const char*) {}
};
#define GUI UITheme::getInstance()
class Activity {
 protected:
  GfxRenderer& renderer;
  MappedInputManager& mappedInput;
 public:
  static inline unsigned finishes = 0;
  Activity(std::string, GfxRenderer& r, MappedInputManager& m) : renderer(r), mappedInput(m) {}
  virtual ~Activity() = default;
  virtual void onEnter() {}
  virtual void onExit() {}
  virtual void loop() {}
  virtual void render(RenderLock&&) {}
  virtual void requestUpdateAndWait() { render(RenderLock{}); }
  virtual void prepareForSleep() {}
  virtual bool handleForcedRefresh() { return false; }
  virtual bool handleHomeGesture() { return false; }
  virtual bool allowsXuesuQuickPanel() const { return true; }
  virtual bool skipLoopDelay() { return false; }
  virtual bool preventAutoSleep() { return false; }
  static void finish() { ++finishes; }
};
struct ActivityManager {
  std::unique_ptr<Activity> owner;
  void pushActivity(std::unique_ptr<Activity>&& activity) { owner = std::move(activity); }
};
inline ActivityManager activityManager;
''', encoding="utf-8")
        for header in ("Arduino.h", "HalDisplay.h", "HalMemory.h", "HalPowerManager.h", "Logging.h", "I18n.h",
                       "components/UITheme.h", "activities/Activity.h"):
            (include / header).write_text('#include "Stub.h"\n', encoding="utf-8")
        (include / "bringup/XuesuPulseBuiltinClip.h").write_text(r'''
#pragma once
#include <cstddef>
#include <cstdint>
#include <cstring>
namespace freeink::xuesuPulseClip {
inline constexpr size_t frameCount = 100, longFrameCount = 300, frameBytes = 15000;
inline constexpr uint32_t fpsNum = 10, fpsDen = 1, clipCrc32 = 0x12345678, longClipCrc32 = 0x98765432;
inline unsigned decodes = 0;
inline bool failDecode = false;
inline bool fillClip(uint8_t* destination, size_t bytes, size_t count) {
  ++decodes;
  if (failDecode || !destination || bytes != count * frameBytes) return false;
  std::memset(destination, 0xff, bytes);
  for (size_t i = 0; i < count; ++i) {
    destination[i * frameBytes] = static_cast<uint8_t>(i);
    for (size_t row = 0; row < 300; ++row) {
      destination[i * frameBytes + row * 50 + 25] = static_cast<uint8_t>(i);
      destination[i * frameBytes + row * 50 + 26] = static_cast<uint8_t>(row);
      destination[i * frameBytes + row * 50 + 49] = static_cast<uint8_t>(~i);
      if ((i >= 120 && i <= 122) || i == 256 || i == 299)
        std::memset(destination + i * frameBytes + row * 50 + 25, 0, 25);
    }
  }
  return true;
}
inline bool decode(uint8_t* destination, size_t bytes) { return fillClip(destination, bytes, frameCount); }
inline bool decodeLong(uint8_t* destination, size_t bytes) { return fillClip(destination, bytes, longFrameCount); }
}
''', encoding="utf-8")
        harness = self.root / "activity_harness.cpp"
        checksum = lab.crc32(b"\xff" * lab.FRAME_BYTES)
        clip_checksums = [lab.crc32(bytes([0x10 + index]) + b"\xff" * (lab.FRAME_BYTES - 1)) for index in range(4)]
        clip_identity = lab.crc32(b"".join(lab.U32.pack(value) for value in clip_checksums))
        harness.write_text(r'''
#include "XuesuPulseLabActivity.h"
#include "bringup/XuesuPulseBuiltinClip.h"
#include "bringup/XuesuDoseChart.h"
#include <iostream>
void feed(XuesuPulseLabActivity& activity, const std::string& bytes) {
  logSerial.incoming += bytes;
  while (logSerial.available()) { activity.loop(); ++nowMs; }
}
std::string status(XuesuPulseLabActivity& activity) {
  feed(activity, "XPL1 STATUS\n");
  return logSerial.output.substr(logSerial.output.rfind("XPL1 STATUS "));
}
uint64_t metric(const std::string& text, const char* name) {
  const auto prefix = std::string("\"") + name + "\":";
  const auto at = text.find(prefix); assert(at != std::string::npos);
  return std::stoull(text.substr(at + prefix.size()));
}
void storeFrame(XuesuPulseLabActivity& activity, unsigned index) {
  const uint32_t crc[] = {CLIPCRCS};
  char command[80]; std::snprintf(command, sizeof(command), "XPL1 STORE %u 15000 %08x\n", index, crc[index]);
  feed(activity, command);
  std::string data(15000, static_cast<char>(0xff)); data[0] = static_cast<char>(0x10 + index);
  feed(activity, data);
}
void widestStatusValues() {
  auto& state = display.state;
  state.phase = xuesuPulseLab::Phase::PoweringOff;
  state.error = xuesuPulseLab::Error::BusyNotAsserted;
  state.submittedGeneration = state.drivenGeneration = state.settledGeneration = UINT32_MAX;
  state.pendingPixels = state.remainingFrames = state.drives = state.duplicateSubmissions = UINT32_MAX;
  state.lastPrepareUs = state.lastCompleteUs = state.lastSubmitUs = UINT32_MAX;
  state.lastPowerOnUs = state.lastPowerOffUs = state.lastWaveformUs = UINT32_MAX;
  state.lastTransferUs = state.lastBusyUs = state.elapsedMs = state.firstDriveUs = state.settledUs = UINT32_MAX;
  state.lastTriggerUs = state.lastBusyPollGapUs = state.maxBusyPollGapUs = UINT32_MAX;
  state.totalTransferUs = state.totalBusyUs = state.totalTriggerUs = UINT64_MAX;
  state.totalPrepareUs = state.totalCompleteUs = state.totalSubmitUs = UINT64_MAX;
  state.totalPowerOnUs = state.totalPowerOffUs = state.totalWaveformUs = UINT64_MAX;
  state.lastActiveFrames = UINT8_MAX;
  state.totalActiveFrames = UINT64_MAX;
  state.returnBlackPixelFrames = state.returnWhitePixelFrames = UINT64_MAX;
  state.boostWhitePixelFrames = UINT64_MAX; state.boostWhiteDrives = UINT32_MAX;
  state.firstWhitePixelFrames = UINT64_MAX; state.firstWhiteDrives = UINT32_MAX;
  state.lastWaveformFrames = UINT8_MAX; state.config.firstWhitePhotoBoost = true;
  state.busyPreviewCommits = UINT32_MAX;
  state.targetPreviewHits = UINT32_MAX;
  state.config.splitWhiteBoost = true;
  state.config.returnBlackFrames = state.config.returnWhiteFrames = 8;
  state.config.returnStartByteInRow = 25;
  state.config.activeFrames = 8;
  state.config.blackBudget = state.config.whiteBudget = 31;
  state.config.scanHz = 200;
  state.config.maxSessionMs = 30000;
  state.config.spiHz = state.busSpiHz = 10000000;
}
int main() {
  GfxRenderer renderer; MappedInputManager input;
  input.held[0] = true;
  assert(XuesuPulseLabActivity::launch(renderer, input));
  auto& activity = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  assert(XuesuPulseLabActivity::ownsConsole()); activity.onEnter();
  assert(display.begins == 0);  // Opening the console never drives a baseline.
  assert(!activity.preventAutoSleep());
  display.state.powered = true; assert(activity.preventAutoSleep()); display.state.powered = false;
  for (const auto phase : {xuesuPulseLab::Phase::PoweringOn, xuesuPulseLab::Phase::Driving,
                           xuesuPulseLab::Phase::PoweringOff}) {
    display.state.phase = phase; assert(activity.preventAutoSleep());
  }
  display.state.phase = xuesuPulseLab::Phase::Fault; display.state.pendingPixels = 17;
  assert(!activity.preventAutoSleep()); // Retained diagnostic debt after a drained fault is not live HV.
  display.state = {};
  powerManager.lowPower = true;
  feed(activity, "XPL1 HELLO\n");
  assert(!powerManager.lowPower && XuesuPulseLabActivity::takeSerialActivity());
  assert(!XuesuPulseLabActivity::takeSerialActivity()); // The main-loop notification is consumed once.
  input.held[0] = false; input.released[0] = true; activity.loop();
  assert(Activity::finishes == 0); input.released[0] = false;
  feed(activity, "XPL1 START pulse 1 8 8 51 1 1000\n"); assert(display.begins == 0);
  feed(activity, "XPL1 START pulse 1 8 8 50 1 1000\n"); assert(display.begins == 1);
  assert(activity.preventAutoSleep());
  assert(display.state.config.maxSessionMs == 1000);
  feed(activity, "XPL1 FRAME 0 15000 CHECKSUM\n");
  logSerial.incoming += std::string(15000, static_cast<char>(0xff));
  activity.loop(); assert(display.submits == 0 && logSerial.available() == 15000 - 2048);
  unsigned receivePasses = 1;
  while (logSerial.available()) { activity.loop(); ++nowMs; ++receivePasses; }
  assert(receivePasses == 8);
  assert(display.submits == 1);
  feed(activity, "XPL1 FRAME 0 15000 CHECKSUM\n"); assert(logSerial.output.find("invalid_sequence") != std::string::npos);
  feed(activity, "XPL1 FRAME 1 15000 00000000\n");
  feed(activity, std::string(15000, static_cast<char>(0xff)));
  assert(display.submits == 1 && !display.state.active);
  assert(logSerial.output.find("crc_mismatch") != std::string::npos);
  feed(activity, "XPL1 START pulse 1 8 8 50 1 1000\n"); assert(display.begins == 2);
  feed(activity, "XPL1 FRAME 0 15000 CHECKSUM\n");
  feed(activity, "partial binary"); nowMs += 2001; activity.loop();
  assert(!display.state.active);
  assert(activity.preventAutoSleep()); // Binary timeout still owns the tail until the quiet drain finishes.
  // A command-shaped tail is still binary after the timeout and must never launch a baseline.
  feed(activity, "XPL1 START pulse 1 8 8 50 1 1000\n"); assert(display.begins == 2);
  nowMs += 2001; activity.loop();
  assert(!activity.preventAutoSleep());
  feed(activity, "XPL1 HELLO\nXPL1 STOP\n");
  feed(activity, std::string(161, 'x') + "\n");
  assert(logSerial.output.find("command_too_long_or_binary") != std::string::npos);
  feed(activity, "XPL1 START stock-fast 1 8 8 50 1 1000\n"); assert(display.begins == 3);
  feed(activity, "XPL1 FRAME 0 15000 CHECKSUM\n");
  feed(activity, std::string(15000, static_cast<char>(0xff))); assert(display.submits == 2);
  // The scheduling gate belongs only to PLAY. Serial targets remain accepted during BUSY.
  feed(activity, "XPL1 START pulse 1 8 8 50 1 1000\n");
  display.state.phase = xuesuPulseLab::Phase::Driving;
  feed(activity, "XPL1 FRAME 0 15000 CHECKSUM\n");
  feed(activity, std::string(15000, static_cast<char>(0xff)));
  assert(display.submits == 3 && display.state.phase == xuesuPulseLab::Phase::Driving);
  using BudgetMode = xuesuPulseLab::BudgetMode;
  assert(display.state.config.budgetMode == BudgetMode::Legacy);
  const unsigned beforeInvalidBudget = display.begins;
  for (const char* command : {
      "XPL1 START pulse 2 8 9 50 1 1000 4000000 history\n",
      "XPL1 START stock-fast 2 8 8 50 1 1000 4000000 history\n",
      "XPL1 START stock-full 2 8 8 50 1 1000 4000000 history\n",
      "XPL1 START pulse 2 8 8 50 1 1000 4000000 unknown\n",
      "XPL1 START pulse 2 8 8 50 1 1000 history\n",
      "XPL1 START pulse 2 8 8 50 1 1000 4000000 legacy extra\n"}) {
    feed(activity, command);
    assert(display.begins == beforeInvalidBudget && display.state.active);
    assert(display.state.phase == xuesuPulseLab::Phase::Driving); // Invalid input never stops or establishes a baseline.
  }
  feed(activity, "XPL1 START pulse 2 8 8 50 1 1000 4000000 legacy\n");
  assert(display.state.config.budgetMode == BudgetMode::Legacy);
  feed(activity, "XPL1 START pulse 2 8 8 50 1 1000 8000000\n");
  assert(display.state.config.budgetMode == BudgetMode::Legacy && display.state.config.spiHz == 8000000);
  feed(activity, "XPL1 START pulse 2 8 8 50 1 1000 4000000 history\n");
  assert(display.state.config.budgetMode == BudgetMode::History && display.begins == beforeInvalidBudget + 3);
  assert(status(activity).find("\"budget_mode\":\"history\"") != std::string::npos);
  feed(activity, "XPL1 CLIP 4 10 1\n"); assert(HalMemory::liveBytes == 15000);
  feed(activity, "XPL1 STOP\n");
  feed(activity, "XPL1 CLIP 301 30 1\nXPL1 CLIP 11 1 1\nXPL1 CLIP 2 30 0\n");
  assert(HalMemory::liveBytes == 15000);
  // Clip admission must leave the full 285 KB engine plus the 256 KiB reserve.
  HalMemory::capacity = 15000 + 4 * 15000 + 285000 + 256 * 1024 - 1;
  feed(activity, "XPL1 CLIP 4 10 1\n"); assert(HalMemory::liveBytes == 15000);
  ++HalMemory::capacity;
  feed(activity, "XPL1 CLIP 4 10 1\n"); assert(HalMemory::liveBytes == 75000);
  HalMemory::capacity = 8 * 1024 * 1024;
  HalMemory::largest = 15000;
  feed(activity, "XPL1 CLIP 4 10 1\n"); assert(HalMemory::liveBytes == 15000);
  HalMemory::largest = 8 * 1024 * 1024; HalMemory::fail = true;
  feed(activity, "XPL1 CLIP 4 10 1\n"); assert(HalMemory::liveBytes == 15000);
  HalMemory::fail = false;
  // Exercise CLIP_READY's extra fields and STORED's longer prefix with full-width
  // counters, not only the easy all-zero INFO snapshot. This is a formatting bound,
  // deliberately broader than counters achievable in a 30-second lab session.
  widestStatusValues();
  feed(activity, "XPL1 CLIP 4 10 1\n"); assert(HalMemory::liveBytes == 75000);
  const unsigned beforeStatusWrite = logSerial.writes;
  feed(activity, "XPL1 STATUS\n"); assert(logSerial.writes == beforeStatusWrite + 1);
  feed(activity, "XPL1 HELLO\n"); assert(logSerial.writes == beforeStatusWrite + 2);
  feed(activity, "XPL1 STORE 1 15000 CHECKSUM\n");
  assert(status(activity).find("\"clip_loaded_frames\":0") != std::string::npos);
  feed(activity, "XPL1 STORE 0 15000 00000000\n");
  feed(activity, std::string(15000, static_cast<char>(0xff)));
  assert(status(activity).find("\"clip_loaded_frames\":0") != std::string::npos);
  storeFrame(activity, 0);
  const auto beforePlay = display.begins;
  feed(activity, "XPL1 PLAY pulse 1 8 8 50 1 1000\n"); assert(display.begins == beforePlay);
  for (unsigned frame = 1; frame < 4; ++frame) storeFrame(activity, frame);
  auto loaded = status(activity);
  assert(loaded.find("\"clip_loaded_frames\":4") != std::string::npos);
  assert(loaded.find("\"clip_crc32\":\"CLIPIDENTITY\"") != std::string::npos);
  feed(activity, "XPL1 PLAY stock-fast 1 8 8 50 1 1000\n"); assert(display.begins == beforePlay);
  feed(activity, "XPL1 PLAY pulse 1 8 8 50 1 1000 6000000\n"); assert(display.begins == beforePlay);
  feed(activity, "XPL1 PLAY pulse 1 8 9 50 1 1000 8000000 history\n"); assert(display.begins == beforePlay);
  feed(activity, "XPL1 PLAY pulse 1 8 8 50 1 1000 8000000 unknown\n"); assert(display.begins == beforePlay);
  feed(activity, "XPL1 PLAY pulse 1 8 8 50 1 1000 8000000 history\n");
  const auto playStart = nowMs - 1, beforeTargets = display.submits;
  assert(display.state.config.spiHz == 8000000);
  assert(display.state.config.budgetMode == BudgetMode::History);
  nowMs = playStart + 150; activity.loop(); // First late pass selects frame 1, never queues frame 0.
  assert(display.submits == beforeTargets + 1 && display.lastByte == 0x11);
  feed(activity, "XPL1 FRAME 0 15000 CHECKSUM\nXPL1 STORE 0 15000 CHECKSUM\nXPL1 CLIP 4 10 1\n");
  assert(display.submits == beforeTargets + 1 && HalMemory::liveBytes == 75000);
  using Phase = xuesuPulseLab::Phase;
  nowMs = playStart + 200;
  for (const auto phase : {Phase::Driving, Phase::PoweringOn, Phase::PoweringOff}) {
    display.state.phase = phase;
    nowMs += 50; activity.loop(); // A later slot is due, but cannot start a physical drive.
    assert(display.submits == beforeTargets + 1 && display.lastByte == 0x11);
  }
  nowMs = playStart + 450;
  for (const auto phase : {Phase::Driving, Phase::PoweringOn, Phase::PoweringOff}) {
    display.state.phase = phase;
    activity.loop(); // Crossing the end while BUSY must not start settling.
    const auto waiting = status(activity);
    assert(display.submits == beforeTargets + 1 && display.lastByte == 0x11);
    assert(waiting.find("\"playing\":true") != std::string::npos);
    assert(waiting.find("\"settling\":false") != std::string::npos);
    assert(waiting.find("\"playback_complete\":false") != std::string::npos);
    assert(waiting.find("\"clip_selected_frames\":1") != std::string::npos);
    assert(waiting.find("\"clip_skipped_frames\":1") != std::string::npos);
    nowMs += 10;
  }
  display.returnToIdleOnPoll = true;
  const auto serialCompletionPolls = display.polls;
  activity.loop(); // Completion observed by Poll permits the latest (final) frame in the same pass.
  assert(display.polls == serialCompletionPolls + 1); // Serial playback keeps its one-poll contract.
  assert(display.submits == beforeTargets + 2 && display.lastByte == 0x13);
  auto settling = status(activity);
  assert(settling.find("\"settling\":true") != std::string::npos);
  assert(settling.find("\"clip_selected_frames\":2") != std::string::npos);
  assert(settling.find("\"clip_skipped_frames\":2") != std::string::npos);
  assert(settling.find("\"playback_complete\":false") != std::string::npos);
  display.autoSettle = true; activity.loop(); display.autoSettle = false;
  assert(!display.state.active && display.state.busSpiHz == 4000000);
  assert(status(activity).find("\"playback_complete\":true") != std::string::npos);
  feed(activity, "XPL1 STOP\n");
  assert(status(activity).find("\"playback_complete\":true") != std::string::npos);
  // Reuse the stored clip, then STOP must permanently disarm the scheduler.
  feed(activity, "XPL1 PLAY pulse 1 8 8 50 1 1000\n"); activity.loop();
  assert(display.state.config.budgetMode == BudgetMode::Legacy);
  feed(activity, "XPL1 STOP\n"); const auto stoppedSubmits = display.submits;
  nowMs += 900; activity.loop(); assert(display.submits == stoppedSubmits);
  auto stopped = status(activity);
  assert(stopped.find("\"playback_complete\":false") != std::string::npos);
  assert(stopped.find("\"clip_loaded_frames\":4") != std::string::npos);
  feed(activity, "XPL1 PLAY pulse 1 8 8 50 1 1000\n");
  activity.prepareForSleep(); nowMs += 900; activity.loop(); assert(display.submits == stoppedSubmits);
  feed(activity, "XPL1 PLAY pulse 1 8 8 50 1 1000\n");
  display.state.error = xuesuPulseLab::Error::BusyTimeout; display.state.active = false;
  activity.loop(); assert(display.submits == stoppedSubmits);
  feed(activity, "XPL1 PLAY pulse 1 8 8 50 1 1000\n");
  input.held[0] = input.pressed[0] = true; activity.loop();
  assert(display.state.active && Activity::finishes == 0); // Back is one exit action on release.
  input.held[0] = input.pressed[0] = false; input.released[0] = true; activity.loop();
  assert(!display.state.active && Activity::finishes == 1);
  activity.onExit(); assert(renderer.full && !XuesuPulseLabActivity::ownsConsole());
  assert(HalMemory::liveBytes == 0);
  assert(logSerial.writes >= 5);
  assert(logSerial.largestWrite > 2000 && logSerial.largestWrite < 4096);
  assert(logSerial.output.find("status_overflow") == std::string::npos);
  // A cold local entry decodes once, displays a ready card, and consumes inherited Confirm.
  activityManager.owner.reset();
  input = MappedInputManager{};
  display = HalDisplay{};
  input.held[1] = input.pressed[1] = true;
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& local = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  const unsigned beforeLocalEntryWrites = logSerial.writes;
  const uint32_t beforeLocalEntryMs = nowMs;
  logSerial.writeCostMs = 200; // Model a connected USB host that is not draining telemetry.
  local.onEnter();
  assert(logSerial.writes == beforeLocalEntryWrites && nowMs == beforeLocalEntryMs);
  assert(HalMemory::liveBytes == 4'515'000 && freeink::xuesuPulseClip::decodes == 1);
  const unsigned readyPaints = renderer.paints;
  assert(readyPaints > 0 && display.begins == 0);
  local.loop(); assert(display.begins == 0);
  input.held[1] = input.pressed[1] = false; input.released[1] = true;
  local.loop(); assert(display.begins == 0); input.released[1] = false;
  logSerial.writeCostMs = 0;
  logSerial.incoming += "XPL1 LEGACYREPLAY\n"; local.loop();
  assert(logSerial.writes == beforeLocalEntryWrites + 1 && nowMs == beforeLocalEntryMs);
  assert(display.begins == 1 && display.state.config.budgetMode == BudgetMode::Quality);
  assert(display.state.config.activeFrames == 6 && display.state.config.blackBudget == 60);
  assert(display.state.config.whiteBudget == 60 && display.state.config.scanHz == 200);
  assert(display.state.config.spiHz == 10000000 && display.state.config.maxSessionMs == 20000);
  assert(display.state.config.returnBlackFrames == 6 && display.state.config.returnWhiteFrames == 6);
  assert(display.state.config.returnStartByteInRow == 0);
  assert(display.state.config.splitWhiteBoost && display.state.config.mirroredInput);
  assert(display.state.config.firstWhitePhotoBoost);
  const uint32_t localStart = nowMs;
  display.launchOnIdlePoll = true;
  local.loop(); // A held Confirm cannot toggle again; first 100 ms slot launches frame 0.
  assert(display.begins == 1 && display.submits == 1 && display.idleLaunches == 1 && display.lastByte == 0);
  assert(logSerial.writes == beforeLocalEntryWrites + 1 && nowMs == beforeLocalEntryMs);
  logSerial.writeCostMs = 0;
  input.pressed[1] = false;
  input.held[1] = false; input.released[1] = true; local.loop(); input.released[1] = false;
  display.returnToIdleOnPoll = true;
  const auto earlyCompletionPolls = display.polls;
  nowMs = localStart + 95; local.loop();
  assert(display.submits == 1 && display.idleLaunches == 1); // No second old-frame launch at 95 ms.
  assert(display.polls == earlyCompletionPolls + 1); // Completing slot 0 cannot start it again.
  nowMs = localStart + 1300; local.loop();
  assert(display.submits == 2 && display.idleLaunches == 2 && display.lastByte == 1);
  nowMs = localStart + 1450; local.loop();
  assert(display.submits == 2 && display.idleLaunches == 2); // BUSY holds immutable selectors.
  display.returnToIdleOnPoll = true;
  const auto lateCompletionPolls = display.polls;
  nowMs = localStart + 1550; local.loop();
  assert(display.submits == 3 && display.idleLaunches == 3 && display.lastByte == 2);
  assert(display.lastLaunchedByte == 2 && display.polls == lateCompletionPolls + 2);
  assert(status(local).find("\"clip_skipped_frames\":0") != std::string::npos);
  nowMs = localStart + 3100; local.loop();
  assert(display.submits == 3 && status(local).find("\"settling\":false") != std::string::npos);
  display.returnToIdleOnPoll = true;
  const auto finalCompletionPolls = display.polls;
  local.loop(); // Even a long BUSY must advance to source 3, never skip to source 16.
  assert(display.lastByte == 3 && display.submits == 4);
  assert(display.polls == finalCompletionPolls + 2);
  for (unsigned frame = 4; frame <= 16; ++frame) {
    nowMs += 108; display.returnToIdleOnPoll = true; local.loop();
    assert(display.lastByte == frame && display.submits == frame + 1);
  }
  display.returnToIdleOnPoll = true;
  nowMs += 108; local.loop(); // Source 16 completes and the same session wraps directly to 0.
  assert(display.state.active && display.lastLaunchedByte == 0 && display.submits == 18);
  assert(display.begins == 1 && display.stockRefreshes == 0 && renderer.paints == readyPaints);
  assert(status(local).find("\"settling\":false") != std::string::npos);
  assert(status(local).find("\"playback_complete\":false") != std::string::npos);
  input.held[1] = input.pressed[1] = true; local.loop(); // A fresh Confirm freezes the loop.
  input.held[1] = input.pressed[1] = false; input.released[1] = true; local.loop(); input.released[1] = false;
  assert(!display.state.active);
  assert(!local.preventAutoSleep());
  local.render(RenderLock{}); assert(renderer.paints == readyPaints); // Freeze preserves the last video frame.
  assert(freeink::xuesuPulseClip::decodes == 1);
  const unsigned beforeToggleWrites = logSerial.writes;
  input.held[1] = input.pressed[1] = true; local.loop();
  assert(display.begins == 2 && logSerial.writes == beforeToggleWrites);
  input.pressed[1] = false; input.held[1] = false; input.released[1] = true; local.loop(); input.released[1] = false;
  input.held[1] = input.pressed[1] = true; local.loop();
  assert(!display.state.active && display.begins == 2 && logSerial.writes == beforeToggleWrites);
  const auto afterButtonStop = display.submits;
  local.loop(); assert(!display.state.active && display.submits == afterButtonStop);
  input.held[1] = input.pressed[1] = false; input.released[1] = true; local.loop(); input.released[1] = false;
  feed(local, "XPL1 REPLAY\n");
  assert(display.begins == 3 && logSerial.writes == beforeToggleWrites + 1); // Explicit REPLAY still replies PLAYING.
  feed(local, "XPL1 REPLAY\n"); assert(display.begins == 3);
  display.state.active = false; display.state.error = xuesuPulseLab::Error::BusyTimeout;
  input.held[1] = input.pressed[1] = true; local.loop(); // Fresh Confirm can recover before normal fault polling.
  assert(display.begins == 4 && display.state.error == xuesuPulseLab::Error::None);
  input.held[1] = input.pressed[1] = false; local.loop();
  input.held[0] = input.pressed[0] = true; local.loop();
  assert(local.handleHomeGesture());
  assert(!display.state.active && Activity::finishes == 1);
  input.held[0] = input.pressed[0] = false; input.released[0] = true; local.loop(); input.released[0] = false;
  assert(Activity::finishes == 1); // The long gesture's release cannot also trigger Back exit.
  feed(local, "XPL1 LEGACYREPLAY\n"); assert(display.begins == 5);
  const uint32_t crossingStart = nowMs - 1;
  const unsigned launchesBeforeCrossing = display.idleLaunches;
  display.launchOnIdlePoll = true;
  local.loop(); assert(display.idleLaunches == launchesBeforeCrossing + 1 && display.lastLaunchedByte == 0);
  display.returnToIdleOnPoll = true;
  display.submitCostMs = 3;
  nowMs = crossingStart + 1398;
  local.loop(); // Selecting source 1 at 1398 ms completes its submit at 1401 ms.
  assert(nowMs == crossingStart + 1401);
  assert(display.idleLaunches == launchesBeforeCrossing + 2 && display.lastLaunchedByte == 1);
  local.loop();
  assert(display.idleLaunches == launchesBeforeCrossing + 2); // No duplicate source while BUSY.
  display.state.phase = Phase::Idle; // An Idle transition alone does not prove successful completion.
  nowMs = crossingStart + 1508; local.loop();
  assert(display.idleLaunches == launchesBeforeCrossing + 2 && display.lastByte == 1);
  display.state.phase = Phase::Driving;
  display.returnToIdleOnPoll = true;
  const auto crossingCompletionPolls = display.polls;
  nowMs = crossingStart + 1509; local.loop(); // 108 ms cycle completes; submit 2 then launch at 1512.
  assert(nowMs == crossingStart + 1512);
  assert(display.polls == crossingCompletionPolls + 2);
  assert(display.idleLaunches == launchesBeforeCrossing + 3 && display.lastLaunchedByte == 2);
  display.state.phase = Phase::Idle;
  nowMs = crossingStart + 1698; local.loop();
  assert(display.idleLaunches == launchesBeforeCrossing + 3 && display.lastByte == 2);
  assert(status(local).find("\"clip_skipped_frames\":0") != std::string::npos);
  display.submitCostMs = 0;
  display.launchOnIdlePoll = false;
  input.held[0] = input.pressed[0] = true; local.loop();
  assert(Activity::finishes == 1 && display.state.active);
  input.held[0] = input.pressed[0] = false; input.released[0] = true; local.loop();
  assert(Activity::finishes == 2 && !display.state.active);
  local.onExit(); assert(HalMemory::liveBytes == 0 && !XuesuPulseLabActivity::ownsConsole());
  // Decode failure releases the replacement; a later Confirm/REPLAY can retry.
  activityManager.owner.reset(); input = MappedInputManager{};
  freeink::xuesuPulseClip::failDecode = true;
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& failed = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  failed.onEnter(); assert(HalMemory::liveBytes == 15000);
  const unsigned beforeRetry = display.begins;
  feed(failed, "XPL1 REPLAY\n"); assert(display.begins == beforeRetry && HalMemory::liveBytes == 15000);
  freeink::xuesuPulseClip::failDecode = false;
  feed(failed, "XPL1 REPLAY\n"); assert(display.begins == beforeRetry + 1);
  failed.onExit(); assert(HalMemory::liveBytes == 0);
  // USB receive allocation failure cannot permanently disable device-local playback.
  activityManager.owner.reset(); input = MappedInputManager{};
  HalMemory::fail = true;
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& lowMemory = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  lowMemory.onEnter(); assert(HalMemory::liveBytes == 0);
  const unsigned beforeMemoryRetry = display.begins;
  input.held[1] = input.pressed[1] = true; lowMemory.loop();
  assert(display.begins == beforeMemoryRetry && HalMemory::liveBytes == 0);
  input.held[1] = input.pressed[1] = false; lowMemory.loop();
  HalMemory::fail = false;
  input.held[1] = input.pressed[1] = true; lowMemory.loop();
  assert(display.begins == beforeMemoryRetry + 1 && HalMemory::liveBytes == 4'515'000);
  input.held[1] = input.pressed[1] = false;
  const unsigned beforeQuietQueries = logSerial.writes;
  feed(lowMemory, "XPL1 HELLO\nXPL1 STATUS\nXPL1 STOP\n");
  assert(logSerial.writes == beforeQuietQueries + 3 && !display.state.active);
  // A fault after another quiet button start also must not emit an unsolicited STOPPED.
  input.held[1] = input.pressed[1] = true; lowMemory.loop();
  input.held[1] = input.pressed[1] = false;
  const unsigned beforeQuietFault = logSerial.writes;
  display.state.active = false; display.state.error = xuesuPulseLab::Error::BusyTimeout;
  lowMemory.loop();
  assert(logSerial.writes == beforeQuietFault);
  feed(lowMemory, "XPL1 REPLAY\n");
  assert(logSerial.writes == beforeQuietFault + 1 && display.state.active);
  display.state.active = false; display.state.error = xuesuPulseLab::Error::BusyTimeout;
  lowMemory.loop();
  assert(logSerial.writes == beforeQuietFault + 2); // Serial REPLAY keeps its asynchronous terminal notification.
  lowMemory.onExit(); assert(HalMemory::liveBytes == 0);
  // Comparison generates into the existing receiver and never replaces the cached clip.
  activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
  const auto pageBack = static_cast<unsigned>(MappedInputManager::Button::PageBack);
  const auto pageForward = static_cast<unsigned>(MappedInputManager::Button::PageForward);
  input.held[pageForward] = input.pressed[pageForward] = input.held[4] = input.pressed[4] = true;
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& comparison = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  comparison.onEnter(); comparison.loop(); assert(display.begins == 0);
  input = MappedInputManager{}; comparison.loop(); assert(display.begins == 0); // Inherited release cannot start.
  const auto compareBytes = HalMemory::liveBytes;
  const auto compareDecodes = freeink::xuesuPulseClip::decodes;
  feed(comparison, "XPL1 COMPARE\n");
  const uint32_t compareStart = nowMs - 1;
  assert(display.begins == 1 && HalMemory::liveBytes == compareBytes);
  assert(display.state.config.activeFrames == 6 && display.state.config.blackBudget == 60);
  assert(display.state.config.returnStartByteInRow == 25);
  assert(display.state.config.returnBlackFrames == 6 && display.state.config.returnWhiteFrames == 6);
  auto compareStatus = status(comparison);
  assert(compareStatus.find("\"comparison\":true") != std::string::npos);
  assert(compareStatus.find("\"source_frames\":140") != std::string::npos);
  assert(compareStatus.find("\"clip_frames\":100") != std::string::npos);
  assert(compareStatus.find("\"clip_crc32\":\"12345678\"") != std::string::npos);
  const auto portraitWhite = [](int x, int y) {
    const auto nativeX = y, nativeY = 299 - x;
    return (display.submittedPixels[nativeY * 50 + nativeX / 8] & (0x80U >> (nativeX % 8))) != 0;
  };
  const auto selectCompareFrame = [&](unsigned frame) {
    nowMs = compareStart + frame * 100; display.state.phase = Phase::Idle; comparison.loop();
    assert(HalMemory::liveBytes == compareBytes);
    // In normal Portrait the lower half is each native row's latter 25 bytes.
    for (unsigned row = 0; row < 300; ++row)
      assert(std::memcmp(display.submittedPixels + row * 50, display.submittedPixels + row * 50 + 25, 25) == 0);
  };
  selectCompareFrame(0);
  for (int half : {0, 200}) {
    assert(!portraitWhite(8, half + 24) && !portraitWhite(141, half + 183));
    assert(portraitWhite(7, half + 24) && portraitWhite(142, half + 183));
    assert(portraitWhite(8, half + 23) && portraitWhite(8, half + 184));
    assert(portraitWhite(174, half + 64)); // Right-hand region is white, not mirrored left/right.
  }
  selectCompareFrame(20);
  assert(portraitWhite(24, 64) && !portraitWhite(23, 64));
  assert(!portraitWhite(174, 64) && portraitWhite(173, 64));
  assert(!portraitWhite(32, 64) && portraitWhite(182, 64)); // Exactly 8 px wide.
  selectCompareFrame(41);
  assert(!portraitWhite(24, 64) && portraitWhite(40, 64));
  assert(portraitWhite(174, 64) && !portraitWhite(190, 64));
  selectCompareFrame(92);
  assert(portraitWhite(72, 64) && !portraitWhite(222, 64));
  selectCompareFrame(93);
  assert(!portraitWhite(72, 64) && portraitWhite(88, 64));
  assert(portraitWhite(222, 64) && !portraitWhite(238, 64));
  selectCompareFrame(94);
  assert(portraitWhite(72, 64) && !portraitWhite(88, 64)); // One-slot return before full endpoint budget.
  const auto comparisonTargets = display.submits;
  feed(comparison, "XPL1 FRAME 0 15000 CHECKSUM\nXPL1 STORE 0 15000 CHECKSUM\n");
  assert(display.submits == comparisonTargets);
  assert(logSerial.output.find("playback_owns_targets") != std::string::npos);
  selectCompareFrame(139);
  assert(!portraitWhite(72, 64) && portraitWhite(222, 64)); // Last frame removes both blocks.
  display.state.returnBlackPixelFrames = 12345; display.state.returnWhitePixelFrames = 67890;
  nowMs = compareStart + 14000; comparison.loop();
  assert(status(comparison).find("\"settling\":true") != std::string::npos);
  display.autoSettle = true; comparison.loop(); display.autoSettle = false;
  compareStatus = status(comparison);
  assert(!display.state.active && compareStatus.find("\"playback_complete\":true") != std::string::npos);
  assert(compareStatus.find("\"clip_last_frame\":139") != std::string::npos);
  assert(compareStatus.find("\"return_black_pixel_frames\":12345") != std::string::npos);
  assert(compareStatus.find("\"return_white_pixel_frames\":67890") != std::string::npos);
  feed(comparison, "XPL1 LEGACYREPLAY\n"); comparison.loop();
  assert(display.lastByte == 0 && freeink::xuesuPulseClip::decodes == compareDecodes);
  assert(display.state.config.returnStartByteInRow == 0);
  assert(status(comparison).find("\"comparison\":false") != std::string::npos);
  feed(comparison, "XPL1 STOP\n");
  const auto beforePageStart = display.begins;
  const auto beforePageWrites = logSerial.writes;
  input.held[pageForward] = input.pressed[pageForward] = input.held[4] = input.pressed[4] = true;
  comparison.loop(); assert(display.begins == beforePageStart + 1);
  comparison.loop(); assert(display.state.active && display.begins == beforePageStart + 1);
  assert(logSerial.writes == beforePageWrites); // A page alias/held edge cannot stop or print twice.
  input = MappedInputManager{}; comparison.loop();
  input.held[pageBack] = input.pressed[pageBack] = true; comparison.loop();
  assert(!display.state.active && display.begins == beforePageStart + 1); // While playing, either page key stops.
  comparison.loop(); assert(display.begins == beforePageStart + 1);
  input = MappedInputManager{}; comparison.loop();
  input.held[pageBack] = input.pressed[pageBack] = true; comparison.loop();
  assert(display.state.active && display.begins == beforePageStart + 2);
  assert(status(comparison).find("\"chart_type\":\"response_v2\"") != std::string::npos);
  input = MappedInputManager{}; comparison.loop();
  input.held[1] = input.pressed[1] = true; comparison.loop(); assert(!display.state.active);
  input = MappedInputManager{}; comparison.loop();
  // A partial STORE owns the scratch buffer until CRC succeeds or bounded discard completes.
  feed(comparison, "XPL1 CLIP 1 10 1\nXPL1 STORE 0 15000 CHECKSUM\n");
  assert(comparison.preventAutoSleep()); // Preloading is live even though no drive session exists.
  const auto beforeBinaryCompare = display.begins;
  input.held[pageForward] = input.pressed[pageForward] = true; comparison.loop();
  assert(display.begins == beforeBinaryCompare && logSerial.output.find("receiver_busy") != std::string::npos);
  input = MappedInputManager{};
  feed(comparison, std::string(15000, static_cast<char>(0xff)));
  assert(!comparison.preventAutoSleep());
  assert(status(comparison).find("\"clip_loaded_frames\":1") != std::string::npos);
  feed(comparison, "XPL1 COMPARE\nXPL1 STOP\nXPL1 REPLAY\n");
  assert(display.state.active && freeink::xuesuPulseClip::decodes == compareDecodes + 1);
  comparison.onExit(); assert(HalMemory::liveBytes == 0);
  // Real Confirm starts a continuous lossless 0..16 loop. The same input update
  // may contain both press and release edges; it must still cause only one action.
  activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& photo = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  photo.onEnter();
  const auto photoBytes = HalMemory::liveBytes;
  const auto photoPaints = renderer.paints;
  const auto photoClears = renderer.clears;
  const auto photoDecodes = freeink::xuesuPulseClip::decodes;
  const uint32_t photoStart = nowMs;
  logSerial.incoming += "XPL1 LEGACYREPLAY\n"; photo.loop();
  assert(display.begins == 1 && display.state.active);
  input = MappedInputManager{};
  display.automaticBusyMs = 108; display.launchOnIdlePoll = true;
  display.submitCostMs = 5; display.drainDriveOnStop = true;
  photo.loop(); assert(display.lastLaunchedByte == 0);
  // Project source 1 into the same receiver while source 0's immutable copy is
  // already Driving. No early Submit/generation update or extra PSRAM is allowed.
  assert(display.state.phase == Phase::Driving && display.submits == 1);
  assert(display.submittedPixels[0] == 0 && display.borrowedSourceBuffer[0] == 1);
  assert(display.state.submittedGeneration == 1 && HalMemory::liveBytes == photoBytes);
  const auto firstPreviewCalls = display.previewTargetCalls;
  assert(firstPreviewCalls == 1 && display.previewSource == 1);
  auto* scratch = const_cast<uint8_t*>(display.borrowedSourceBuffer);
  scratch[0] ^= 0x80; // A bounded test probe detects needless re-projection in later BUSY loops.
  photo.loop();
  assert(scratch[0] == (1 ^ 0x80) && display.submittedPixels[0] == 0 && display.submits == 1);
  assert(display.previewTargetCalls == firstPreviewCalls); // A successful preview is not repeated in this drive.
  scratch[0] ^= 0x80; // Restore the real projected byte before the next Submit.
  nowMs = photoStart + 1398; photo.loop(); // Source 1 submit crosses a 100 ms wall boundary.
  assert(display.lastLaunchedByte == 1 && nowMs == photoStart + 1403);
  const uint32_t photoDeadline = photoStart + 10000;
  while (display.completedSources.size() < 51 && nowMs < photoDeadline) {
    ++nowMs; photo.loop();
    for (unsigned row = 0; row < 300; ++row) {
      const auto* pixels = display.submittedPixels + row * 50;
      assert(std::memcmp(pixels, pixels + 25, 25) == 0);
      assert(pixels[0] == display.lastByte && pixels[1] == static_cast<uint8_t>(row));
      assert(pixels[24] == static_cast<uint8_t>(~display.lastByte));
    }
    assert(HalMemory::liveBytes == photoBytes);
    if (display.state.phase == Phase::Driving) {
      assert(display.borrowedSourceBuffer[0] == (display.lastByte + 1) % 17);
      assert(display.submittedPixels[0] == display.lastByte);
    }
  }
  assert(display.completedSources.size() == 51 && display.launchSources.size() == 52);
  assert(display.lastLaunchedByte == 0 && display.begins == 1 && display.stockRefreshes == 0);
  assert(display.submits == 52 && renderer.paints == photoPaints && renderer.clears == photoClears);
  assert(freeink::xuesuPulseClip::decodes == photoDecodes);
  for (size_t i = 0; i < display.launchSources.size(); ++i) {
    assert(display.launchSources[i] == i % 17);
    if (i < display.completedSources.size()) assert(display.completedSources[i] == i % 17);
    if (i > 1) assert(display.launchTimes[i] - display.launchTimes[i - 1] == 113);
  }
  auto photoStatus = status(photo);
  assert(metric(photoStatus, "dynamic_completed_frames") == 50);
  assert(metric(photoStatus, "clip_selected_frames") == 52 && metric(photoStatus, "clip_skipped_frames") == 0);
  assert(metric(photoStatus, "photo_loop_count") == 3 && metric(photoStatus, "photo_last_completed_source") == 16);
  assert(metric(photoStatus, "dynamic_gap_min_ms") == 113 && metric(photoStatus, "dynamic_gap_max_ms") == 113);
  assert(metric(photoStatus, "photo_final_done_ms") == 0);
  assert(photoStatus.find("\"continuous_photo_loop\":true") != std::string::npos);
  assert(photoStatus.find("\"photo_phase\":\"looping\"") != std::string::npos);
  assert(photoStatus.find("\"settling\":false") != std::string::npos);
  assert(display.state.config.activeFrames == 6 && display.state.config.blackBudget == 60);
  assert(display.state.config.whiteBudget == 60 && display.state.config.scanHz == 200);
  assert(display.state.config.spiHz == 10000000 && display.state.config.holdPower);
  assert(display.state.config.firstWhitePhotoBoost);
  // Freeze during the seam's in-flight source 0. Stop drains that drive, accounts
  // its physical counters, then powers off without launching source 1 or painting.
  const auto freezeLaunches = display.idleLaunches, freezeSubmits = display.submits;
  input.held[1] = input.pressed[1] = true; photo.loop();
  assert(display.completedSources.size() == 52 && !display.state.active && !display.state.powered);
  assert(display.idleLaunches == freezeLaunches && display.submits == freezeSubmits);
  photo.loop(); // A repeated held press edge cannot restart or stop a second time.
  assert(display.begins == 1 && display.idleLaunches == freezeLaunches);
  input.held[1] = input.pressed[1] = false; input.released[1] = true; photo.loop();
  input = MappedInputManager{};
  auto frozen = status(photo);
  assert(metric(frozen, "photo_frozen_source") == 0 && metric(frozen, "photo_last_completed_source") == 0);
  assert(metric(frozen, "dynamic_completed_frames") == 51 && metric(frozen, "photo_loop_count") == 3);
  assert(metric(frozen, "return_black_pixel_frames") == 52 * 120);
  assert(metric(frozen, "return_white_pixel_frames") == 52 * 72);
  assert(metric(frozen, "boost_white_pixel_frames") == 52 * 34 && metric(frozen, "boost_white_drives") == 52);
  assert(metric(frozen, "first_white_pixel_frames") == 52 * 10 && metric(frozen, "first_white_drives") == 52);
  assert(metric(frozen, "last_waveform_frames") == 10);
  assert(metric(frozen, "target_preview_hits") > 0);
  assert(frozen.find("\"photo_phase\":\"frozen\"") != std::string::npos);
  assert(frozen.find("\"playback_complete\":false") != std::string::npos);
  const auto frozenElapsed = metric(frozen, "playback_elapsed_ms");
  nowMs += 777; feed(photo, "XPL1 STOP\nXPL1 STOP\n");
  assert(display.borrowedSourceBuffer[0] == 1); // Frozen source 0 must never submit its prepainted source 1.
  auto repeated = status(photo);
  assert(metric(repeated, "photo_frozen_source") == 0 && metric(repeated, "playback_elapsed_ms") == frozenElapsed);
  assert(metric(repeated, "dynamic_completed_frames") == 51 && display.idleLaunches == freezeLaunches);
  assert(!photo.preventAutoSleep()); photo.render(RenderLock{});
  assert(renderer.paints == photoPaints && renderer.clears == photoClears);
  // A genuinely new Confirm starts again from source 0; it may establish one new
  // baseline, but does not re-decode or retain the previous run's physical counters.
  input.pressed[1] = input.released[1] = true; photo.loop(); input = MappedInputManager{};
  assert(display.begins == 2 && display.state.active); photo.loop();
  assert(display.state.config.frontloadMode == xuesuPulseLab::FrontloadMode::White && freeink::xuesuPulseClip::decodes == photoDecodes);
  photo.prepareForSleep();
  assert(!display.state.active && !display.state.powered && !photo.preventAutoSleep());
  // Ordinary serial PLAY preserves its bounded configuration and unmodified clip.
  feed(photo, "XPL1 PLAY pulse 1 8 8 50 1 15000\n"); photo.loop();
  assert(!display.state.config.splitWhiteBoost && !display.state.config.mirroredInput);
  assert(!display.state.config.firstWhitePhotoBoost);
  assert(!display.state.config.continuousPhotoLoop && display.state.config.maxSessionMs == 15000);
  assert(display.lastByte == 0 && display.submittedPixels[50] == 0xff && display.submittedPixels[76] == 1);
  assert(status(photo).find("\"source_frames\":100") != std::string::npos);
  photo.onExit(); assert(HalMemory::liveBytes == 0);
  // A short drive creates an Idle window where the next source is submitted but
  // unlaunched. Freeze must name the last physically completed source, including
  // both sides of the 16->0->1 seam, never the newer submitted target.
  for (const unsigned freezeSource : {16U, 0U, 1U}) {
    activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
    assert(XuesuPulseLabActivity::launch(renderer, input, true));
    auto& idleFreeze = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
    idleFreeze.onEnter(); feed(idleFreeze, "XPL1 LEGACYREPLAY\n");
    display.automaticBusyMs = 80; display.submitCostMs = 5;
    display.launchOnIdlePoll = display.drainDriveOnStop = true;
    const uint32_t deadline = nowMs + 7000;
    bool sawSeam = false, reachedIdle = false;
    while (!reachedIdle && nowMs < deadline) {
      ++nowMs; idleFreeze.loop();
      if (!display.completedSources.empty()) {
        if (display.completedSources.back() == 16) sawSeam = true;
        reachedIdle = sawSeam && display.completedSources.back() == freezeSource && display.state.phase == Phase::Idle;
      }
    }
    assert(reachedIdle && display.completedSources.back() == freezeSource);
    assert(display.state.phase == Phase::Idle && display.lastByte == (freezeSource + 1) % 17);
    const auto launches = display.idleLaunches, submits = display.submits, paints = renderer.paints;
    input.pressed[1] = input.released[1] = true; idleFreeze.loop(); input = MappedInputManager{};
    auto held = status(idleFreeze);
    assert(metric(held, "photo_frozen_source") == freezeSource);
    assert(metric(held, "photo_last_completed_source") == freezeSource);
    assert(display.idleLaunches == launches && display.submits == submits && !display.state.powered);
    nowMs += 200; idleFreeze.loop(); idleFreeze.render(RenderLock{});
    assert(display.idleLaunches == launches && renderer.paints == paints && display.begins == 1);
    idleFreeze.onExit(); assert(HalMemory::liveBytes == 0);
  }
  // A settled duplicate may advance the selected source without manufacturing
  // a drive, dynamic completion, or physical frozen-source identity.
  for (const unsigned duplicateSource : {5U, 16U}) {
    activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
    assert(XuesuPulseLabActivity::launch(renderer, input, true));
    auto& duplicate = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
    duplicate.onEnter(); feed(duplicate, "XPL1 LEGACYREPLAY\n");
    display.automaticBusyMs = 80; display.submitCostMs = 5; display.settledSource = duplicateSource;
    display.launchOnIdlePoll = display.drainDriveOnStop = true;
    const unsigned nextSource = (duplicateSource + 1) % 17;
    const uint32_t duplicateDeadline = nowMs + 5000;
    while ((display.lastByte != nextSource || display.completedSources.empty() ||
            display.completedSources.back() != duplicateSource - 1) && nowMs < duplicateDeadline) {
      ++nowMs; duplicate.loop();
    }
    assert(display.lastByte == nextSource && display.state.phase == Phase::Idle);
    for (const auto source : display.launchSources) assert(source != duplicateSource);
    input.pressed[1] = input.released[1] = true; duplicate.loop(); input = MappedInputManager{};
    const auto duplicateStatus = status(duplicate);
    assert(metric(duplicateStatus, "photo_frozen_source") == duplicateSource - 1);
    assert(metric(duplicateStatus, "photo_last_completed_source") == duplicateSource - 1);
    assert(metric(duplicateStatus, "dynamic_completed_frames") == duplicateSource - 1);
    assert(metric(duplicateStatus, "photo_loop_count") == (duplicateSource == 16 ? 1 : 0));
    duplicate.onExit(); assert(HalMemory::liveBytes == 0);
  }
  // A rejected optional preview retries without changing the accepted target.
  // Repeated presteady drives need a fresh preview even though next source stays 1.
  activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& retryPreview = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  retryPreview.onEnter(); feed(retryPreview, "XPL1 LEGACYREPLAY\n");
  display.automaticBusyMs = 80; display.launchOnIdlePoll = display.drainDriveOnStop = true;
  display.previewTargetFailures = 1;
  retryPreview.loop();
  assert(display.submits == 1 && display.previewTargetCalls == 1 && !display.targetPreviewValid);
  const uint32_t retryStart = nowMs;
  ++nowMs; retryPreview.loop();
  assert(display.submits == 1 && display.state.submittedGeneration == 1);
  assert(display.previewTargetCalls == 2 && display.targetPreviewValid && display.previewSource == 1);
  ++nowMs; retryPreview.loop(); assert(display.previewTargetCalls == 2);
  nowMs = retryStart + 100; retryPreview.loop();
  assert(display.submits == 1 && display.idleLaunches == 2 && display.lastLaunchedByte == 0);
  assert(display.previewTargetCalls == 3 && display.previewDrive == 1 && display.previewSource == 1);
  const auto retryCallsBeforeStop = display.previewTargetCalls;
  retryPreview.prepareForSleep(); nowMs += 500; retryPreview.loop();
  assert(!display.targetPreviewValid && display.previewTargetCalls == retryCallsBeforeStop && display.submits == 1);
  assert(metric(status(retryPreview), "photo_frozen_source") == 0);
  retryPreview.onExit(); assert(HalMemory::liveBytes == 0);
  // A backend that always declines preview still plays through ordinary Idle Submit.
  activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& fallbackPreview = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  fallbackPreview.onEnter(); feed(fallbackPreview, "XPL1 LEGACYREPLAY\n");
  display.automaticBusyMs = 108; display.launchOnIdlePoll = display.drainDriveOnStop = true;
  display.rejectTargetPreview = true;
  const uint32_t fallbackDeadline = nowMs + 5000;
  while ((display.submits < 4 || display.lastLaunchedByte != 3) && nowMs < fallbackDeadline) {
    ++nowMs; fallbackPreview.loop();
  }
  assert(display.submits == 4 && display.lastLaunchedByte == 3 && display.previewTargetCalls > 4);
  assert(display.state.targetPreviewHits == 0);
  fallbackPreview.prepareForSleep();
  assert(metric(status(fallbackPreview), "photo_frozen_source") == 3);
  fallbackPreview.onExit(); assert(HalMemory::liveBytes == 0);
  // The chart starts only on explicit request. Slow physical completions must
  // delay the next launch, while early completions wait for the 108 ms slot.
  activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& chart = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  chart.onEnter();
  display.automaticBusyMs = 33; display.drainDriveOnStop = true;
  const auto chartBytes = HalMemory::liveBytes;
  const auto chartPaints = renderer.paints;
  const uint32_t chartStart = nowMs;
  feed(chart, "XPL1 DOSECHART\n");
  const auto config = display.state.config;
  assert(config.doseChart && config.activeFrames == 6 && config.budgetMode == xuesuPulseLab::BudgetMode::Quality);
  assert(config.blackBudget == 60 && config.whiteBudget == 60 && config.holdPower && config.scanHz == 200);
  assert(config.spiHz == 10000000 && !config.returnBlackFrames && !config.returnWhiteFrames);
  assert(!config.mirroredInput && !config.firstWhitePhotoBoost && !config.splitWhiteBoost);
  assert(display.launchTimes.size() == 1 && display.launchTimes[0] == chartStart);
  assert(display.begins == 1 && HalMemory::liveBytes == chartBytes);
  feed(chart, "XPL1 DOSECHART\n");
  assert(display.begins == 1 && logSerial.output.find("XPL1 ERROR dose_chart_requires_stopped") != std::string::npos);
  const auto beforeChartDone = logSerial.output.size();
  const unsigned steps = freeink::xuesuDoseChart::kStepCount;
  while (display.state.active && nowMs - chartStart < 4000) {
    display.automaticBusyMs = display.launchTimes.size() == 3 ? 139 : 33;
    chart.loop(); ++nowMs;
  }
  assert(!display.state.active && !display.state.powered && !chart.preventAutoSleep());
  assert(display.submits == 0 && display.stockRefreshes == 0 && renderer.paints == chartPaints);
  assert(display.launchTimes.size() == steps && display.completedSources.size() == steps);
  for (size_t i = 0; i < steps; ++i) {
    assert(display.completedSources[i] == i);
    if (i) assert(display.launchTimes[i] - display.launchTimes[i-1] >= 108);
  }
  const auto chartDone = logSerial.output.substr(beforeChartDone);
  assert(chartDone.starts_with("XPL1 STOPPED ") && chartDone.find("XPL1 ", 1) == std::string::npos);
  assert(metric(chartDone, "chart_completed_steps") == steps && chartDone.find("\"chart_complete\":true") != std::string::npos);
  assert(metric(chartDone, "chart_first_done_ms") == 33 && metric(chartDone, "chart_last_done_ms") == display.state.chartLastDoneMs-chartStart);
  assert(metric(chartDone, "chart_gap_min_ms") == 33 && metric(chartDone, "chart_gap_max_ms") == 214);
  for (int i = 0; i < 300; ++i) { chart.loop(); ++nowMs; }
  assert(display.launchTimes.size() == steps && HalMemory::liveBytes == chartBytes);
  // Stop drains exactly the in-flight step. A replay starts at step zero.
  feed(chart, "XPL1 DOSECHART\nXPL1 STOP\n");
  assert(display.state.drives == 0 && display.launchTimes.size() == steps && !display.state.active);
  feed(chart, "XPL1 DOSECHART\n");
  feed(chart, "XPL1 STOP\n");
  assert(metric(status(chart), "chart_completed_steps") == 1 && !display.state.powered);
  feed(chart, "XPL1 DOSECHART\n");
  input.held[1] = input.pressed[1] = true; chart.loop();
  assert(display.state.drives == 1 && !display.state.powered && !display.state.active);
  chart.loop(); assert(!display.state.active);
  input = MappedInputManager{}; chart.loop();
  const auto chartWrites = logSerial.writes;
  input.pressed[1] = input.released[1] = true; chart.loop(); input = MappedInputManager{};
  assert(display.state.active && display.state.config.frontloadMode == xuesuPulseLab::FrontloadMode::White && !display.state.config.doseChart);
  assert(logSerial.writes == chartWrites);
  chart.onExit(); assert(HalMemory::liveBytes == 0);
  // Calibrate the actual direct B6/W8/B12 wire path. Readbacks and freezes
  // count only physical completions, including the one drained by STOP.
  activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& calibration = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  calibration.onEnter();
  const auto calibrationBytes = HalMemory::liveBytes;
  const auto calibrationPaints = renderer.paints;
  feed(calibration, "XPL1 CALIBRATE invalid\n");
  assert(!display.begins && logSerial.output.find("unexpected_arguments") != std::string::npos);
  feed(calibration, "XPL1 CALIBRATE\nXPL1 STOP\n");
  assert(!display.state.drives && !display.state.active && display.launchTimes.empty());
  display.automaticBusyMs = 130; display.drainDriveOnStop = true;
  const uint32_t calibrationStart = nowMs;
  feed(calibration, "XPL1 CALIBRATE\n");
  feed(calibration, "XPL1 CALIBRATE\n");
  assert(display.begins == 2 && logSerial.output.find("calibration_requires_stopped") != std::string::npos);
  const auto pending = status(calibration);
  assert(metric(pending, "chart_completed_steps") == 0 && pending.find("\"chart_done_ms\":[]") != std::string::npos);
  const auto calSteps = freeink::xuesuResponseChart::kStepCount;
  while (display.state.active && nowMs - calibrationStart < 5000) {
    calibration.loop(); ++nowMs;
  }
  const auto calibrationDone = status(calibration);
  assert(!display.state.active && !display.state.powered && !calibration.preventAutoSleep());
  assert(display.completedSources.size() == calSteps && display.launchTimes.size() == calSteps);
  std::string doneTimes = "\"chart_done_ms\":[";
  for (unsigned i = 0; i < calSteps; ++i) {
    assert(display.completedSources[i] == i);
    if (i) assert(display.launchTimes[i] - display.launchTimes[i-1] == 130);
    if (i) doneTimes += ",";
    doneTimes += std::to_string(display.launchTimes[i] - calibrationStart + 130);
  }
  doneTimes += "]";
  assert(metric(calibrationDone, "chart_steps") == calSteps && metric(calibrationDone, "chart_completed_steps") == calSteps);
  assert(calibrationDone.find(doneTimes) != std::string::npos && calibrationDone.find("\"chart_complete\":true") != std::string::npos);
  assert(HalMemory::liveBytes == calibrationBytes && renderer.paints == calibrationPaints);
  feed(calibration, "XPL1 HELLO\n"); assert(logSerial.output.find("\"response_chart_supported\":true") != std::string::npos);
  feed(calibration, "XPL1 CALIBRATE\nXPL1 STATUS\n");
  feed(calibration, "XPL1 STOP\n");
  const auto interruptedChart = status(calibration);
  assert(metric(interruptedChart, "chart_completed_steps") == 1 && !display.state.powered &&
         interruptedChart.find("\"chart_complete\":false") != std::string::npos);
  calibration.onExit(); assert(HalMemory::liveBytes == 0);
  // Check explicit source-index freezes and physical button ordering with variable
  // BUSY duration. The short warm-up and any in-flight forecast cannot count as a motion frame.
  activityManager.owner.reset(); input = MappedInputManager{}; display = HalDisplay{};
  assert(XuesuPulseLabActivity::launch(renderer, input, true));
  auto& front = static_cast<XuesuPulseLabActivity&>(*activityManager.owner);
  front.onEnter(); display.drainDriveOnStop = true;
  const auto frontBytes = HalMemory::liveBytes;
  const auto frontPaints = renderer.paints;
  feed(front, "XPL1 BLACKTEST 17\n");
  assert(!display.begins && logSerial.output.find("invalid_freeze_source") != std::string::npos);
  for (bool black : {true, false}) {
    const uint32_t last = black ? 0 : 16;
    const unsigned moves = black ? 17 : 16;
    const auto startLaunches = display.launchTimes.size();
    const uint32_t startTime = nowMs;
    feed(front, black ? "XPL1 BLACKALL 0\n" : "XPL1 WHITEALL 16\n");
    assert(display.state.active && display.state.config.blackBudget == 30 && display.state.config.whiteBudget == 40);
    while (display.state.active && nowMs - startTime < 4000) {
      display.automaticBusyMs = display.frontloadBoost ? 140 : 72;
      ++nowMs; front.loop();
    }
    const auto info = status(front);
    assert(metric(info, "photo_frozen_source") == last && metric(info,"dynamic_completed_frames") == moves);
    assert(metric(info, "clip_skipped_frames") == 0 && metric(info,"dynamic_first_source") == 1);
    assert(metric(info, "dynamic_last_source") == last && metric(info,"frontload_drives") > 0);
    assert(metric(info, "eligible_source_mask") == ((1u << 17) - 1));
    assert(metric(info, "drives") == moves + 5 && display.launchTimes.size() == startLaunches + moves + 5);
    for (size_t at = startLaunches + 1; at < display.launchTimes.size(); ++at)
      assert(display.launchTimes[at] - display.launchTimes[at-1] >= 95);
    assert(!display.state.active && !display.state.powered && !front.preventAutoSleep());
    assert(HalMemory::liveBytes == frontBytes && renderer.paints == frontPaints);
  }
  // A short split comparison cannot change the full-screen playback bound to Confirm.
  feed(front, "XPL1 BLACKTEST 1\n");
  const auto exactStart = nowMs;
  while (display.state.active && nowMs - exactStart < 1500) { ++nowMs; front.loop(); }
  assert(!display.state.active && metric(status(front), "photo_frozen_source") == 1);
  feed(front, "XPL1 WHITEALL\nXPL1 STOP\n"); assert(!display.state.active);
  for (unsigned replay = 0; replay < 2; ++replay) {
    const auto writes = logSerial.writes;
    input.pressed[1] = input.held[1] = true; front.loop(); front.loop();
    assert(display.state.active && display.state.config.frontloadMode == xuesuPulseLab::FrontloadMode::White);
    input = MappedInputManager{}; front.loop();
    const auto launchCount = display.launchTimes.size();
    input.pressed[1] = input.held[1] = true; front.loop(); front.loop();
    assert(!display.state.active && !display.state.powered && display.state.drives == 1);
    assert(display.launchTimes.size() == launchCount && logSerial.writes == writes);
    const auto frozenFull = status(front);
    assert(frozenFull.find("\"area_gated_white\":true") != std::string::npos);
    assert(frozenFull.find("\"fullscreen_video\":true") != std::string::npos);
    assert(frozenFull.find("\"photo_compare\":false") != std::string::npos);
    input = MappedInputManager{}; front.loop();
  }
  feed(front, "XPL1 LONGTEST 300\n"); assert(!display.state.active);
  const auto beforeLong = display.acceptedBoosts.size();
  display.automaticBusyMs = 72;
  const uint32_t longStart = nowMs;
  feed(front, "XPL1 LONGTEST 0\n");
  while (display.state.active && nowMs - longStart < 32000) { nowMs += 4; front.loop(); }
  const auto longInfo = status(front);
  assert(metric(longInfo, "source_frames") == 300 && metric(longInfo, "clip_frames") == 300);
  assert(longInfo.find("\"clip_crc32\":\"98765432\"") != std::string::npos);
  assert(metric(longInfo, "dynamic_completed_frames") == 300 && metric(longInfo, "photo_loop_count") == 1);
  assert(metric(longInfo, "photo_frozen_source") == 0 && metric(longInfo, "clip_skipped_frames") == 0);
  assert(metric(longInfo, "eligible_sources") == 3 && metric(longInfo, "frontload_drives") == 3);
  assert(metric(longInfo, "drives") == 305 && display.acceptedBoosts.size() == beforeLong + 305);
  for (unsigned drive = 0; drive < 305; ++drive)
    assert(display.acceptedBoosts[beforeLong + drive] == (drive == 124 || drive == 260 || drive == 303));
  assert(HalMemory::liveBytes == frontBytes && !display.state.powered && renderer.paints == frontPaints);
  feed(front, "XPL1 AGETEST 300\nXPL1 AGEMOTION 18\n"); assert(!display.state.active);
  feed(front, "XPL1 AGEMOTION\n");
  assert(display.state.active && status(front).find("\"black_history_white\":true") != std::string::npos);
  feed(front, "XPL1 STOP\n");
  const auto firstAge = display.acceptedBoosts.size();
  const uint32_t ageStart = nowMs;
  feed(front, "XPL1 AGETEST\n");
  while (display.state.active && nowMs - ageStart < 4000) { ++nowMs; front.loop(); }
  const auto ageInfo = status(front);
  assert(ageInfo.find("\"frontload_mode\":\"white\"") != std::string::npos);
  assert(ageInfo.find("eligible_sources") == std::string::npos);
  assert(ageInfo.find("\"area_gated_white\":false") != std::string::npos);
  assert(metric(ageInfo,"photo_frozen_source") == 18 && metric(ageInfo,"dynamic_completed_frames") == 18);
  assert(metric(ageInfo,"clip_skipped_frames") == 0 && display.acceptedBoosts.size() == firstAge + 23);
  for (unsigned warmup = 0; warmup < 5; ++warmup) assert(!display.acceptedBoosts[firstAge + warmup]);
  // This source has only a small returning patch, black since the first warmup drive.
  assert(display.acceptedBoosts[firstAge + 5] && metric(ageInfo,"frontload_drives") > 0);
  assert(!display.state.active && !display.state.powered && !front.preventAutoSleep());
  feed(front, "XPL1 AREATEST 300\nXPL1 AREAMOTION 18\n"); assert(!display.state.active);
  feed(front, "XPL1 AREAMOTION\n");
  assert(display.state.active && status(front).find("\"area_gated_white\":true") != std::string::npos);
  feed(front, "XPL1 STOP\n");
  const auto firstArea = display.acceptedBoosts.size();
  const auto firstAreaStart = nowMs;
  feed(front, "XPL1 AREATEST\n");
  while (display.state.active && nowMs - firstAreaStart < 4000) { ++nowMs; front.loop(); }
  const auto sparseInfo = status(front);
  assert(sparseInfo.find("\"fullscreen_video\":false") != std::string::npos);
  assert(sparseInfo.find("\"photo_compare\":true") != std::string::npos);
  assert(metric(sparseInfo,"photo_frozen_source") == 18 && metric(sparseInfo,"frontload_drives") == 0);
  assert(display.acceptedBoosts.size() == firstArea + 23 && !display.acceptedBoosts[firstArea + 5]);
  const auto beforeArea = display.acceptedBoosts.size();
  const auto areaStart = nowMs;
  feed(front, "XPL1 AREATEST 124\n");
  while (display.state.active && nowMs - areaStart < 15000) { nowMs += 4; front.loop(); }
  const auto largeInfo = status(front);
  assert(metric(largeInfo,"photo_frozen_source") == 124 && metric(largeInfo,"frontload_drives") == 1);
  assert(metric(largeInfo,"clip_skipped_frames") == 0 && display.acceptedBoosts.size() == beforeArea + 129);
  assert(display.acceptedBoosts[beforeArea + 127] && !display.acceptedBoosts[beforeArea + 128]);
  // Source 123 turned white after three full black frames. On 124 this sample stays white:
  // only the lower half already got the second pulse and must hold (11); the upper writes W8 (00).
  assert(display.lastLowerOldSample == 0xff && display.lastLowerNewSample == 0xff);
  assert(display.lastUpperOldSample == 0 && display.lastUpperNewSample == 0);
  feed(front, "XPL1 FULLTEST 300\nXPL1 FULLMOTION 18\n"); assert(!display.state.active);
  feed(front, "XPL1 FULLMOTION\nXPL1 HELLO\n");
  assert(display.state.active && status(front).find("\"fullscreen_video\":true") != std::string::npos);
  feed(front, "XPL1 STOP\n");
  const auto defaultFullStart = nowMs;
  feed(front, "XPL1 FULLTEST\n");
  while (display.state.active && nowMs - defaultFullStart < 4000) { ++nowMs; front.loop(); }
  assert(metric(status(front), "photo_frozen_source") == 18 && !display.state.active);
  const auto nativeStart = nowMs;
  feed(front, "XPL1 FULLTEST 120\n");
  while (display.state.active && nowMs - nativeStart < 15000) { nowMs += 4; front.loop(); }
  const auto nativeInfo = status(front);
  assert(metric(nativeInfo,"photo_frozen_source") == 120 && metric(nativeInfo,"clip_skipped_frames") == 0);
  // The fixture turns the native right half black while the native left half stays white.
  assert(display.lastLowerOldSample == 0xff && display.lastLowerNewSample == 0);
  assert(display.lastUpperOldSample == 0xff && display.lastUpperNewSample == 0xff);
  assert(!display.state.active && !display.state.powered && !front.preventAutoSleep());
  assert(HalMemory::liveBytes == frontBytes && renderer.paints == frontPaints);
  front.onExit(); assert(HalMemory::liveBytes == 0);
  std::cout << logSerial.output;
}
'''.replace("CHECKSUM", f"{checksum:08x}").replace("CLIPCRCS", ",".join(map(str, clip_checksums))).replace(
            "CLIPIDENTITY", f"{clip_identity:08x}"),
            encoding="utf-8")
        executable = self.root / "activity_harness.exe"
        command = [compiler, "-std=c++20", "-DFREEINK_DEVICE_XUESU_300=1", "-DCROSSMUX_XUESU_PULSE_LAB=1",
                   "-I" + str(include), "-I" + str(SCRIPT.parent.parent / "lib/hal"),
                   "-I" + str(SCRIPT.parent.parent / "src/activities/util"), "-I" + str(SCRIPT.parent.parent / "src"), str(harness),
                   str(SCRIPT.parent.parent / "src/activities/util/XuesuPulseLabActivity.cpp"), "-o", str(executable)]
        environment = dict(os.environ, PATH=str(Path(compiler).resolve().parent) + os.pathsep + os.environ.get("PATH", ""))
        compiled = subprocess.run(command, capture_output=True, text=True, timeout=30, env=environment)
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        ran = subprocess.run([str(executable)], capture_output=True, text=True, timeout=10, env=environment)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        statuses = [json.loads(line[line.index("{"):]) for line in ran.stdout.splitlines() if "{" in line]
        self.assertGreater(len(statuses), 5)
        self.assertIn("target_accepted_not_optical_completion", statuses[0]["ack_semantics"])
        self.assertEqual(statuses[0]["receive_queue_bytes"], 16384)
        self.assertEqual(statuses[0]["timing_schema"], 2)
        self.assertEqual(statuses[0]["budget_modes"], ["legacy", "history"])
        self.assertEqual(statuses[0]["budget_mode"], "legacy")
        self.assertTrue(any(s["playback_complete"] for s in statuses))
        self.assertTrue(all("total_complete_us" in s for s in statuses if s.get("protocol") == 1))
        telemetry = ("last_trigger_us", "total_trigger_us", "last_busy_poll_gap_us", "max_busy_poll_gap_us")
        protocol_statuses = [s for s in statuses if s.get("protocol") == 1]
        self.assertTrue(all(s["budget_mode"] in ("legacy", "history", "quality") for s in protocol_statuses))
        self.assertTrue(any(s["budget_mode"] == "history" for s in protocol_statuses))
        self.assertTrue(any(s["budget_mode"] == "quality" for s in protocol_statuses))
        self.assertTrue(statuses[0]["builtin_clip"] and statuses[0]["local_controls"] and statuses[0]["local_replay"])
        self.assertTrue(statuses[0]["local_compare"])
        self.assertTrue(statuses[0]["local_photo_compare"])
        self.assertEqual(statuses[0]["photo_variant"], "v22_fullscreen")
        full_info = next(s for s in statuses if s.get("photo_variant") and s.get("fullscreen_video"))
        self.assertEqual((full_info["width"], full_info["height"], full_info["source_frames"]), (400, 300, 300))
        self.assertFalse(full_info["photo_compare"] or full_info["mirrored_input"] or full_info["split_white_boost"])
        self.assertNotIn("photo_roi_x", full_info)
        self.assertEqual((statuses[0]["legacy_photo_prestable_ms"], statuses[0]["frontload_warmup_drives"], statuses[0]["photo_hold_ms"]), (1200, 5, 0))
        self.assertTrue(any(s["photo_compare"] and s["source_frames"] == 17 for s in protocol_statuses))
        self.assertTrue(any(s["dynamic_completed_frames"] == 51 and s["photo_frozen_source"] == 0 for s in protocol_statuses))
        self.assertTrue(any(s["mirrored_input"] and s["dynamic_gap_min_ms"] == 113
                            and s["dynamic_gap_max_ms"] == 113 and s["continuous_photo_loop"]
                            for s in protocol_statuses))
        self.assertTrue(any(s["comparison"] and s["source_frames"] == 140 for s in protocol_statuses))
        self.assertTrue(all("return_black_pixel_frames" in s and "return_white_pixel_frames" in s
                            for s in protocol_statuses))
        self.assertTrue(all("last_active_frames" in s and "total_active_frames" in s for s in protocol_statuses))
        self.assertTrue(all("first_white_photo_boost" in s and "first_white_pixel_frames" in s
                            and "first_white_drives" in s and "last_waveform_frames" in s
                            and "busy_preview_commits" in s
                            and "target_preview_hits" in s
                            for s in protocol_statuses))
        self.assertTrue(all(all(key in s for key in telemetry) for s in protocol_statuses))
        widest = [s for s in protocol_statuses if s["total_trigger_us"] == 2**64 - 1]
        self.assertGreaterEqual(len(widest), 4)
        self.assertTrue(all(s["last_trigger_us"] == 2**32 - 1 for s in widest))
        self.assertTrue(all(s["return_black_pixel_frames"] == s["return_white_pixel_frames"] == 2**64 - 1
                            for s in widest))
        self.assertTrue(all(s["boost_white_pixel_frames"] == 2**64 - 1 and s["boost_white_drives"] == 2**32 - 1
                            for s in widest))
        self.assertTrue(all(s["total_active_frames"] == 2**64 - 1 for s in widest))
        self.assertTrue(all(s["first_white_pixel_frames"] == 2**64 - 1 and s["first_white_drives"] == 2**32 - 1
                            and s["last_waveform_frames"] == 2**8 - 1 for s in widest))
        self.assertTrue(all(s["busy_preview_commits"] == 2**32 - 1 for s in widest))
        self.assertTrue(all(s["target_preview_hits"] == 2**32 - 1 for s in widest))
        self.assertTrue(all(s["last_busy_poll_gap_us"] == s["max_busy_poll_gap_us"] == 2**32 - 1
                            for s in widest))
        self.assertTrue(any("frames" in s for s in widest))
        self.assertTrue(any("loaded_frames" in s for s in widest))
        self.assertLess(max(len(line.encode("utf-8")) + 1 for line in ran.stdout.splitlines()), 4096)


if __name__ == "__main__":
    unittest.main()
