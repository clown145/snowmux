"""Exercise the production clock sleep controller across deep-sleep resets."""

import unittest

from test_reading_ui_regressions import ROOT, run_cpp


class XuesuSleepClockTest(unittest.TestCase):
    def test_refresh_rebuilds_the_committed_frame_and_yields_to_confirm(self):
        source = (ROOT / 'src/activities/boot_sleep/XuesuSleepClock.cpp').read_text(encoding='utf-8')
        controller = source[source.index('namespace xuesu_sleep_clock {'):source.rindex('#endif')]
        run_cpp(r'''
#include <cassert>
#include "boards/XuesuRefreshProfile.h"
#include <cstdlib>
#include <optional>
#include <type_traits>
#include <vector>
#include "activities/boot_sleep/XuesuSleepClock.h"
#include "activities/boot_sleep/XuesuSleepClockTiming.h"

#define RTC_NOINIT_ATTR
#define LOG_INF(...) ((void)0)
#define LOG_ERR(...) ((void)0)
enum class Language : uint8_t { EN, ZH, _COUNT };
struct CrossPointSettings {
  enum { COVER = 3, CLOCK_MONTH_GRID = 9, CLOCK_NEWSPAPER, CLOCK_FIREWORKS, CLOCK_SLOPPY, CLOCK_ALMANAC,
         CLOCK_LANDSCAPE };
  uint8_t sleepScreen = CLOCK_MONTH_GRID;
  uint8_t clockDst = 0, clockFormat = 0;
  uint16_t xuesuBatteryFullMv = 4183;
} SETTINGS;
struct { Language language = Language::ZH;
  Language getLanguage() const { return language; }
  void setLanguage(Language next) { language = next; }
} I18N;
namespace TimeUtils {
bool getDateFromDayOrdinal(uint32_t ordinal, int& year, unsigned& month, unsigned& day) {
  const time_t timestamp = static_cast<time_t>(ordinal) * 86400;
  const tm* date = std::gmtime(&timestamp);
  if (!date) return false;
  year = date->tm_year + 1900;
  month = date->tm_mon + 1;
  day = date->tm_mday;
  return true;
}
}
namespace timezones {
uint8_t activeIndex() { return 8; }
void applyToClock(uint8_t zone, uint8_t dst) { assert(zone == 8 && dst == 0); }
}
static time_t epoch = 1704067199; // 2023-12-31 23:59:59 UTC
static int usec = 550000;
struct {
  time_t rtcEpoch = 0;
  unsigned reads = 0;
  bool refreshFromRtc() {
    ++reads;
    if (!rtcEpoch) return false;
    epoch = rtcEpoch;
    usec = 0;
    return true;
  }
  time_t nowUtc() const { return epoch; }
} halClock;
struct FakeTimeval { time_t tv_sec; int tv_usec; };
void fakeGettimeofday(FakeTimeval* out, void*) { *out = {epoch, usec}; }
tm* fakeLocaltime(const time_t* ts, tm* out) { *out = *std::gmtime(ts); return out; }
#define timeval FakeTimeval
#define gettimeofday fakeGettimeofday
#define localtime_r fakeLocaltime
struct HalDisplay {
  enum Refresh { HALF_REFRESH, FAST_REFRESH };
  bool committed = true;
  int begins = 0, seeds = 0, naps = 0;
  void setInverted(bool value) { assert(!value); }
  void setXuesuRefreshProfile(XuesuRefreshProfile profile) { assert(profile == XuesuRefreshProfile::Stock); }
  void begin(bool seamless) { assert(seamless); ++begins; }
  void seedXuesuSleepClockBaseline() { ++seeds; }
  void deepSleep() { ++naps; }
  bool displayCommitted() const { return committed; }
} display;
namespace hal_environment {
int sampleCount = 0;
Reading nextReading{231, 567};
Reading sample() { ++sampleCount; return nextReading; }
}
struct GfxRenderer {
  enum class Orientation { Portrait, LandscapeCounterClockwise };
  enum RenderMode { BW };
  std::vector<HalDisplay::Refresh> updates;
  Orientation orientation = Orientation::Portrait;
  int inversions = 0;
  void begin() {}
  Orientation getOrientation() const { return orientation; }
  void setOrientation(Orientation next) { orientation = next; }
  void setRenderMode(RenderMode) {}
  void invertScreen() { ++inversions; }
  void displayBuffer(HalDisplay::Refresh mode) { updates.push_back(mode); }
} renderer;
struct {
  bool key = false;
  bool charging = false;
  int watchEnds = 0;
  bool xuesuClockWakeKeyPending() const { return key; }
  bool endXuesuClockWakeWatch() { ++watchEnds; return key; }
  bool isUsbConnected() const { return charging; }
} gpio;
struct BatterySample { uint16_t percent; };
struct {
  uint64_t firstDelay = 0, laterDelay = 0;
  int batterySamples = 0;
  std::optional<BatterySample> nextBattery = BatterySample{77};
  unsigned getBatteryPercentage() const { return 77; }
  std::optional<BatterySample> sampleBattery(uint16_t fullReferenceMv) {
    assert(fullReferenceMv == 4183);
    ++batterySamples;
    return nextBattery;
  }
  bool armXuesuClockTimer(uint64_t delay) { firstDelay = delay; return true; }
  void continueXuesuClockSleep(decltype(gpio)& keyWatch, uint64_t delay) {
    if (!keyWatch.endXuesuClockWakeWatch()) laterDelay = delay;
  }
} powerManager;
struct UITheme {
  static inline std::vector<xuesu_sleep_clock::Frame> paints;
  static void drawXuesuSleepClock(const GfxRenderer& gfx, const xuesu_sleep_clock::Frame& frame) {
    const auto expected = frame.layout == xuesu_sleep_clock::Layout::Landscape
                              ? GfxRenderer::Orientation::LandscapeCounterClockwise
                              : GfxRenderer::Orientation::Portrait;
    assert(gfx.getOrientation() == expected);
    paints.push_back(frame);
  }
};
''' + controller + r'''
int main() {
  using namespace xuesu_sleep_clock;
#if defined(_WIN32)
  _putenv_s("TZ", "UTC0");
  _tzset();
#else
  setenv("TZ", "UTC0", 1);
  tzset();
#endif
  static_assert(nextWakeDelayUs(61, 61500000) == 58700000);
  static_assert(nextWakeDelayUs(59, 61000000) == wakeMarginUs);
  static_assert(nextWakeDelayUs(60, 60000000) == 60200000);
  SETTINGS.sleepScreen = CrossPointSettings::COVER;
  assert(!drawBeforeSleep(renderer));
  for (uint8_t i = 0; i < static_cast<uint8_t>(Layout::Count); ++i) {
    clear();
    SETTINGS.sleepScreen = CrossPointSettings::CLOCK_MONTH_GRID + i;
    assert(drawBeforeSleep(renderer));
    assert(UITheme::paints.back().layout == static_cast<Layout>(i));
    assert(UITheme::paints.back().battery == 77);
    assert(UITheme::paints.back().environment.valid() == (i < 3 || i == static_cast<uint8_t>(Layout::Landscape)));
    assert(modeForLayout(UITheme::paints.back().layout) == SETTINGS.sleepScreen);
    assert(renderer.getOrientation() == GfxRenderer::Orientation::Portrait);
  }
  assert(hal_environment::sampleCount == 4);
  clear();
  SETTINGS.sleepScreen = CrossPointSettings::CLOCK_FIREWORKS;
  gpio.charging = true;
  assert(drawBeforeSleep(renderer));
  assert(UITheme::paints.back().charging);
  armFirstTimer();
  assert(powerManager.firstDelay == 650000);
  UITheme::paints.clear();
  renderer.updates.clear();

  // Timer boots must use the retained settings before the SD card is mounted.
  SETTINGS.xuesuBatteryFullMv = 0;
  powerManager.nextBattery = BatterySample{66};
  gpio.charging = false;
  // An early wake in the same minute must not repaint the panel or sample the ADC.
  refreshAfterTimerWake(renderer);
  assert(UITheme::paints.empty() && powerManager.laterDelay == 650000);
  assert(powerManager.batterySamples == 0);
  ++epoch;
  refreshAfterTimerWake(renderer);
  assert(display.begins == 1 && display.seeds == 1 && display.naps == 1);
  assert(UITheme::paints.size() == 2 && renderer.updates.size() == 1);
  assert(renderer.updates.back() == HalDisplay::HALF_REFRESH);
  assert(UITheme::paints[0].date.tm_mday == 31 && UITheme::paints[0].date.tm_min == 59);
  assert(UITheme::paints[1].date.tm_mday == 1 && UITheme::paints[1].date.tm_min == 0);
  assert(UITheme::paints[0].battery == 77 && UITheme::paints[1].battery == 66);
  assert(UITheme::paints[0].charging && !UITheme::paints[1].charging);
  assert(powerManager.batterySamples == 1);
  assert(UITheme::paints[0].environment.temperature == 231 && UITheme::paints[1].environment.temperature == 231);
  assert(powerManager.laterDelay == 59650000);
  // Reconnecting changes the icon even if the ADC read fails.
  gpio.charging = true;
  powerManager.nextBattery = std::nullopt;
  epoch += 60;
  refreshAfterTimerWake(renderer);
  assert(renderer.updates.back() == HalDisplay::FAST_REFRESH);
  assert(UITheme::paints[2].date.tm_min == 0 && UITheme::paints[3].date.tm_min == 1);
  assert(UITheme::paints[2].battery == 66 && UITheme::paints[3].battery == 66);
  assert(!UITheme::paints[2].charging && UITheme::paints[3].charging);
  assert(powerManager.batterySamples == 2);
  assert(hal_environment::sampleCount == 5);

  // A confirm held at boot returns to the calling normal-resume code.
  gpio.key = true;
  powerManager.laterDelay = 0;
  epoch += 60;
  refreshAfterTimerWake(renderer);
  assert(UITheme::paints.size() == 4 && powerManager.laterDelay == 0);
  assert(powerManager.batterySamples == 2);

  // Refresh only when due, preserving exactly the previously displayed numbers
  // for the old plane. A failed measurement becomes missing, not a made-up value.
  gpio.key = false;
  epoch += 180;
  hal_environment::nextReading = {-1, 731};
  refreshAfterTimerWake(renderer);
  assert(hal_environment::sampleCount == 6);
  assert(UITheme::paints[4].environment.temperature == 231 && UITheme::paints[4].environment.humidity == 567);
  assert(UITheme::paints[5].environment.temperature == -1 && UITheme::paints[5].environment.humidity == 731);
  epoch += 300;
  hal_environment::nextReading = {};
  refreshAfterTimerWake(renderer);
  assert(UITheme::paints[6].environment.valid() && !UITheme::paints[7].environment.valid());

  // A failed panel transaction or invalid clock must not arm a new cycle.
  powerManager.laterDelay = 0;
  epoch += 300;
  display.committed = false;
  hal_environment::nextReading = {284, 530};
  powerManager.nextBattery = BatterySample{51};
  gpio.charging = false;
  refreshAfterTimerWake(renderer);
  assert(powerManager.laterDelay == 0);
  assert(retained.humidity == hal_environment::Reading::missing);
  assert(UITheme::paints.back().battery == 51 && retained.battery == 66);
  assert(!UITheme::paints.back().charging && retained.charging);
  clear();
  epoch = 0;
  assert(!drawBeforeSleep(renderer));
  powerManager.firstDelay = 0;
  armFirstTimer();
  assert(powerManager.firstDelay == 0);

  // Almanac schedules only the next civil midnight and ignores minute wakes.
  display.committed = true;
  SETTINGS.sleepScreen = CrossPointSettings::CLOCK_ALMANAC;
  epoch = 1704067140;
  usec = 0;
  assert(drawBeforeSleep(renderer));
  armFirstTimer();
  assert(powerManager.firstDelay == 60200000);
  UITheme::paints.clear();
  epoch += 30;
  refreshAfterTimerWake(renderer);
  assert(UITheme::paints.empty() && powerManager.laterDelay == 30200000);
  epoch += 30;
  refreshAfterTimerWake(renderer);
  assert(UITheme::paints.size() == 2);
  assert(UITheme::paints.back().date.tm_mday == 1);
  assert(powerManager.laterDelay == 86400200000ULL);
  assert(!takeStandbyResume(true));  // Sleep from reading is not an app resume.

  // Manual standby overrides the saved sleep mode for this sleep only. A
  // browsed date is pinned and needs no timer, while confirm restores the app.
  SETTINGS.sleepScreen = CrossPointSettings::COVER;
  const FaceState pinned{.layout=Layout::Almanac, .pinnedDay=19723, .inverse=true};
  ++epoch;
  epoch += 86400;
  assert(drawBeforeSleep(renderer, pinned));
  assert(UITheme::paints.back().date.tm_mday == 1 && renderer.inversions == 1);
  powerManager.firstDelay = 0;
  armFirstTimer();
  assert(powerManager.firstDelay == 0 && SETTINGS.sleepScreen == CrossPointSettings::COVER);
  const auto manual = takeStandbyResume(true);
  assert(manual && manual->layout == Layout::Almanac && manual->pinnedDay == pinned.pinnedDay && manual->inverse);
  assert(!takeStandbyResume(true));

  const FaceState sketch{.layout=Layout::Sloppy, .styleSeed=123456, .inverse=true};
  assert(drawBeforeSleep(renderer, sketch));
  const int firstInversion = renderer.inversions;
  epoch += 60;
  refreshAfterTimerWake(renderer);
  assert(renderer.inversions == firstInversion + 2);
  assert(UITheme::paints.back().styleSeed == sketch.styleSeed);
  assert(powerManager.batterySamples == 5);
  assert(!takeStandbyResume(false));  // An ordinary boot clears retained state.

  // A face selected in the standby app stays authoritative after timer wakes,
  // including reconstruction of the old frame and a fresh sensor sample.
  SETTINGS.sleepScreen = CrossPointSettings::CLOCK_SLOPPY;
  SETTINGS.xuesuBatteryFullMv = 4183;
  hal_environment::nextReading = {247, 402};
  assert(drawBeforeSleep(renderer, FaceState{.layout=Layout::Landscape}));
  UITheme::paints.clear();
  hal_environment::nextReading = {249, 399};
  powerManager.nextBattery = BatterySample{0};
  for (int minute = 1; minute <= 5; ++minute) {
    epoch += 60;
    refreshAfterTimerWake(renderer);
  }
  assert(UITheme::paints.size() == 10);
  for (const auto& paint : UITheme::paints) assert(paint.layout == Layout::Landscape);
  assert(UITheme::paints[0].battery == 77 && UITheme::paints[1].battery == 0);
  assert(UITheme::paints[8].environment.humidity == 402 && UITheme::paints[9].environment.humidity == 399);
  assert(renderer.getOrientation() == GfxRenderer::Orientation::Portrait);
  assert(SETTINGS.sleepScreen == CrossPointSettings::CLOCK_SLOPPY);
  const auto weather = takeStandbyResume(true);
  assert(weather && weather->layout == Layout::Landscape);

  // Even a valid but fast ESP clock must give way to the board on every wake.
  halClock.rtcEpoch = 1704067200;
  epoch = halClock.rtcEpoch + 240;
  assert(drawBeforeSleep(renderer, FaceState{.layout=Layout::Landscape}));
  assert(retained.epoch == halClock.rtcEpoch && epoch == halClock.rtcEpoch);
  assert(UITheme::paints.back().date.tm_min == 0);
  UITheme::paints.clear();
  const unsigned readsBeforeWake = halClock.reads;
  epoch += 300;
  halClock.rtcEpoch += 60;
  refreshAfterTimerWake(renderer);
  assert(halClock.reads == readsBeforeWake + 1);
  assert(UITheme::paints[0].date.tm_min == 0 && UITheme::paints[1].date.tm_min == 1);
  assert(powerManager.laterDelay == 60200000);
  halClock.rtcEpoch -= 120;
  refreshAfterTimerWake(renderer);
  assert(UITheme::paints.back().date.tm_min == 59);

  halClock.rtcEpoch = 0;
  epoch += 60;
  refreshAfterTimerWake(renderer);
  assert(UITheme::paints.back().date.tm_min == 0);

  // An older firmware's retained bytes cannot serve as a differential baseline.
  assert(drawBeforeSleep(renderer, FaceState{.layout=Layout::Newspaper}));
  retained.magic = 0x58534335;
  UITheme::paints.clear();
  powerManager.laterDelay = 0;
  epoch += 60;
  refreshAfterTimerWake(renderer);
  assert(UITheme::paints.empty() && powerManager.laterDelay == 0);
}
''', include_dirs=(ROOT / 'src', ROOT / 'lib/hal', ROOT / 'include'))
