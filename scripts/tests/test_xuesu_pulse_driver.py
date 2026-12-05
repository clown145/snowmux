"""Exercise the real pulse budget engine and UC8276 lab bus transactions."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_reading_ui_regressions import ROOT, method, run_cpp

DRIVER_ROOT = Path(__file__).resolve().parents[2]

def run_driver(body):
    display = ROOT / 'freeink-sdk/libs/display/FreeInkDisplay'
    with TemporaryDirectory(prefix='xuesu-pulse-') as directory:
        fake = Path(directory)
        (fake / 'Arduino.h').write_text(r'''
#pragma once
#include <cstdint>
inline constexpr int LOW = 0, HIGH = 1;
int digitalRead(int);
uint32_t millis();
uint32_t micros();
void delay(uint32_t);
''')
        (fake / 'SPI.h').write_text('struct SPISettings {};\n')
        (fake / 'Logging.h').write_text(r'''
#pragma once
template <typename... Args> void ignoreLog(const Args&...) {}
#define LOG_ERR(...) ignoreLog(__VA_ARGS__)
#define LOG_DBG(...) ignoreLog(__VA_ARGS__)
#define LOG_INF(...) ignoreLog(__VA_ARGS__)
''')
        (fake / 'esp_timer.h').write_text(r'''
#pragma once
#include <cstdint>
int64_t esp_timer_get_time();
''')
        (fake / 'esp_heap_caps.h').write_text(r'''
#pragma once
#include <cstdlib>
inline constexpr unsigned MALLOC_CAP_SPIRAM = 1, MALLOC_CAP_INTERNAL = 2, MALLOC_CAP_8BIT = 4;
inline size_t heapSize = 8 * 1024 * 1024;
inline bool failAllocation = false;
inline unsigned allocations = 0, lastCaps = 0;
inline size_t lastAllocation = 0;
inline void* lastAllocationPointer = nullptr;
inline size_t heap_caps_get_free_size(unsigned) { return heapSize; }
inline size_t heap_caps_get_largest_free_block(unsigned) { return heapSize; }
inline void* heap_caps_calloc(size_t count, size_t size, unsigned caps) {
  ++allocations; lastCaps = caps; lastAllocation = count * size;
  lastAllocationPointer = failAllocation ? nullptr : std::calloc(count, size);
  return lastAllocationPointer;
}
inline void* heap_caps_malloc(size_t size, unsigned caps) { return heap_caps_calloc(1, size, caps); }
''')
        (fake / 'Xuesu300StockLut.generated.h').write_text(r'''
#include <cstdint>
inline constexpr uint8_t stockFullLut[5][42]{{11}};
inline constexpr uint8_t stockFastLut[5][42]{{22, 0}, {0, 0}, {0, 0x80}, {0, 0x40}, {0, 0}};
inline constexpr uint8_t stockGrayFirstLut[5][42]{{33}};
inline constexpr uint8_t stockGraySecondLut[5][42]{{44}};
''')
        run_cpp(r'''
#include <PanelDriver.h>
#include <XuesuPulseLab.h>
#include <esp_heap_caps.h>
#include <array>
#include <cassert>
#include <vector>
namespace freeink { PanelDriver& xuesu300PanelDriver(); }
using namespace freeink;
using xuesuPulseLab::Phase;
using xuesuPulseLab::Error;
struct WriteChunk { uint16_t bytes; uintptr_t alignment; };
struct Command { uint8_t code; std::vector<uint8_t> bytes; uint32_t spiHz; std::vector<WriteChunk> chunks; };
std::vector<Command> trace;
std::vector<uint32_t> configuredClocks;
uint64_t clockUs = 1000;
uint64_t busyUntil = 0;
uint64_t activatedAt = 0;
uint32_t microsSampleCost = 0;
uint32_t refreshCommandCostUs = 0;
unsigned resets = 0;
enum class Failure { None, NeverAssert, StuckBusy };
Failure failure = Failure::None;
uint8_t failureCommand = 0x12;

uint32_t millis() { return static_cast<uint32_t>(clockUs / 1000); }
uint32_t micros() {
  const auto sampled = static_cast<uint32_t>(clockUs);
  clockUs += microsSampleCost;
  return sampled;
}
int64_t esp_timer_get_time() { return static_cast<int64_t>(clockUs); }
void delay(uint32_t ms) { clockUs += static_cast<uint64_t>(ms) * 1000; }
int digitalRead(int) { return clockUs < busyUntil ? LOW : HIGH; }
void activate(uint8_t command) {
  activatedAt = clockUs;
  if (command == failureCommand && failure == Failure::NeverAssert) busyUntil = clockUs;
  else if (command == failureCommand && failure == Failure::StuckBusy) busyUntil = UINT64_MAX;
  else busyUntil = clockUs + 2000;
}
EpdBus::~EpdBus() = default;
void EpdBus::begin(const EpdPins& pins, uint32_t hz, BusyPolarity polarity, int8_t, int8_t) {
  _pins = pins; _spiHz = hz; _busy = polarity;
  configuredClocks.push_back(hz);
}
void EpdBus::reset(uint16_t) { busyUntil = clockUs; ++resets; }
void EpdBus::cmd(uint8_t value) {
  trace.push_back({value, {}, _spiHz, {}});
  if (value == 0x12 || value == 0x17) clockUs += refreshCommandCostUs;
  if (value == 0x04 || value == 0x12 || value == 0x02) activate(value);
}
void EpdBus::data(uint8_t value) {
  trace.back().bytes.push_back(value);
  if (trace.back().code == 0x17) activate(0x17);
}
void EpdBus::data(const uint8_t* bytes, uint16_t size) {
  const uint64_t beforeUs = (trace.back().bytes.size() * 8'000'000ull + _spiHz - 1) / _spiHz;
  trace.back().bytes.insert(trace.back().bytes.end(), bytes, bytes + size);
  // Accumulate wire time across chunks: rounding each 128 B call at 10 MHz
  // would invent 0.6 us of CPU overhead per call in this deterministic model.
  clockUs += (trace.back().bytes.size() * 8'000'000ull + _spiHz - 1) / _spiHz - beforeUs;
}
void EpdBus::fillPlane(uint8_t command, uint8_t byte, uint16_t rows, uint16_t stride) {
  cmd(command);
  trace.back().bytes.assign(rows * stride, byte);
  clockUs += (static_cast<uint64_t>(rows) * stride * 8'000'000 + _spiHz - 1) / _spiHz;
}
EpdBus::Transaction::Transaction(EpdBus& bus) : _bus(&bus) {}
EpdBus::Transaction::~Transaction() = default;
void EpdBus::Transaction::writeBytes(const uint8_t* bytes, uint16_t size) {
  trace.back().chunks.push_back({size, reinterpret_cast<uintptr_t>(bytes) % alignof(uint32_t)});
  _bus->data(bytes, size);
}
EpdBus::Transaction EpdBus::beginTxn() { return Transaction(*this); }
std::vector<std::vector<uint8_t>> payloads(uint8_t command) {
  std::vector<std::vector<uint8_t>> result;
  for (const auto& event : trace) if (event.code == command) result.push_back(event.bytes);
  return result;
}
void pollOnce() { xuesuPulseLabPoll(); delay(1); }
void settle() {
  for (unsigned tries = 0; tries < 20'000; ++tries) {
    const auto state = xuesuPulseLabStatus();
    if (state.phase == Phase::Fault || (!state.pendingPixels && state.phase == Phase::Idle)) return;
    pollOnce();
  }
  assert(false && "pulse session failed to settle within simulated deadline");
}
int main() {
  auto& driver = xuesu300PanelDriver();
  EpdBus bus;
  bus.begin({}, driver.spiHz(), driver.busyPolarity());
  driver.begin(bus);
  std::array<uint8_t, 15'000> frame;
  frame.fill(0xff);
''' + body + '\n}\n',
                include_dirs=(fake, ROOT / 'include', ROOT / 'lib/Memory', DRIVER_ROOT / 'lib/hal'),
                system_include_dirs=(display / 'include', display / 'src/driver'),
                defines=('FREEINK_DEVICE_XUESU_300=1', 'BOARD_HAS_PSRAM=1', 'CROSSMUX_XUESU_PULSE_LAB=1'),
                extra_sources=(DRIVER_ROOT / 'src/bringup/Xuesu300PanelDriver.cpp',))


class XuesuPulseBudgetTest(unittest.TestCase):
    def run_engine(self, body):
        run_cpp(r'''
#include "XuesuPulseEngine.h"
#include <array>
#include <cassert>
#include <cstdint>
using freeink::xuesuPulse::BudgetEngine;
int main() {
''' + body + '\n}\n', include_dirs=(DRIVER_ROOT / 'src/bringup', DRIVER_ROOT / 'lib/hal'))

    def test_busy_prediction_preserves_live_history_until_success_even_after_swapping_arenas(self):
        self.run_engine(r'''
  constexpr size_t bytes = 29;
  std::array<uint8_t, BudgetEngine::storageBytes(bytes)> primary{}, reference{};
  std::array<uint8_t, BudgetEngine::completionScratchBytes(bytes) + 2> scratch{};
  scratch.front() = 0xf1; scratch.back() = 0xa7;
  BudgetEngine live, oracle, preview;
  live.bind(primary.data(), bytes); oracle.bind(reference.data(), bytes);
  for (auto* engine : {&live, &oracle}) {
    engine->configure(xuesuPulseLab::BudgetMode::Quality, 60, 6);
    assert(engine->configureReturns(6, 6, 0, bytes));
  }
  preview.bindCompletionScratch(scratch.data() + 1, bytes);
  std::array<uint8_t, bytes> target{};
  uint32_t rng = 741;
  for (int step = 0; step != 180; ++step) {
    for (auto& b : target) { rng = rng * 1664525U + 1013904223U; b = rng >> 24; }
    assert(live.submit(target.data(), 60, 60) == oracle.submit(target.data(), 60, 60));
    assert(live.prepare(6) == 6 && oracle.prepare(6) == 6);
    assert(!std::memcmp(live.oldSelectors(), oracle.oldSelectors(), bytes));
    assert(!std::memcmp(live.newSelectors(), oracle.newSelectors(), bytes));
    const auto before = live.pendingFrames();
    const auto helped = preview.previewCompletionFrom(live, 6);
    assert(live.pendingFrames() == before && oracle.pendingFrames() == before);
    if (step % 11 == 3) {  // Retarget before the observed BUSY edge invalidates the draft.
      for (auto& b : target) b ^= 0xf1;
      assert(live.submit(target.data(), 60, 60) && oracle.submit(target.data(), 60, 60));
      assert(live.complete(6) == oracle.complete(6));
    } else {
      assert(helped == oracle.complete(6)); std::swap(live, preview);
    }
    assert(live.pendingPixels() == oracle.pendingPixels() && live.pendingFrames() == oracle.pendingFrames());
    assert(live.returnedBlackPixelFrames() == oracle.returnedBlackPixelFrames());
    assert(live.returnedWhitePixelFrames() == oracle.returnedWhitePixelFrames());
    assert(scratch.front() == 0xf1 && scratch.back() == 0xa7);
  }
''')

    def test_next_target_forecast_survives_arena_rotation_misses_and_discarded_drafts(self):
        self.run_engine(r'''
  constexpr size_t bytes = 43;
  using Storage = std::array<uint8_t, BudgetEngine::storageBytes(bytes)>;
  Storage backing{}, truth{}, forecastBacking{};
  std::array<uint8_t, BudgetEngine::completionScratchBytes(bytes)> spare{};
  BudgetEngine live, completed, forecast, reference;
  live.bind(backing.data(), bytes); reference.bind(truth.data(), bytes);
  for (auto* engine : {&live, &reference}) {
    engine->configure(xuesuPulseLab::BudgetMode::Quality, 60, 6);
    assert(engine->configureReturns(6, 6, 0, bytes));
  }
  completed.bindCompletionScratch(spare.data(), bytes);
  forecast.bind(forecastBacking.data(), bytes);
  std::array<uint8_t, bytes> current{}, predicted{};
  live.submit(current.data(), 60, 60); reference.submit(current.data(), 60, 60);
  uint32_t rng = 4937;
  for (unsigned drive = 0; drive < 120; ++drive) {
    assert(live.prepare(6) == reference.prepare(6));
    assert(live.matchesTarget(current.data()));
    assert(completed.previewCompletionFrom(live, 6) == reference.complete(6));
    for (auto& b : predicted) { rng = rng * 1664525 + 1013904223; b = rng >> 24; }
    forecast.copyForForecastFrom(completed);
    forecast.submit(predicted.data(), 60, 60);
    forecast.prepare(6);
    assert(live.matchesTarget(current.data()) && completed.matchesTarget(current.data()));
    assert(!std::memcmp(live.oldSelectors(), reference.oldSelectors(), bytes));
    assert(!std::memcmp(live.newSelectors(), reference.newSelectors(), bytes));
    std::swap(live, completed);
    assert(live.pendingFrames() == reference.pendingFrames());
    current = predicted;
    if (drive % 7 == 2 || drive % 7 == 3) current[0] ^= 0x7f;
    if (forecast.matchesTarget(current.data())) {
      std::swap(live, forecast);
    } else {
      live.submit(current.data(), 60, 60);
    }
    reference.submit(current.data(), 60, 60);
    assert(live.pendingFrames() == reference.pendingFrames());
    assert(live.pendingPixels() == reference.pendingPixels());
    assert(live.returnedBlackPixelFrames() == reference.returnedBlackPixelFrames());
    assert(live.returnedWhitePixelFrames() == reference.returnedWhitePixelFrames());
  }
''')

    def test_history_and_quality_traces_match_independent_physical_position_coordinates(self):
        self.run_engine(r'''
  // Seventeen plane bytes exercise a full 128-byte budget chunk plus an 8-byte
  // tail. The storage starts unaligned and has canaries immediately on both ends.
  constexpr size_t planeBytes = 17;
  std::array<uint8_t, BudgetEngine::storageBytes(planeBytes) + 2> storage{};
  storage.front() = 0x37;
  storage.back() = 0xa9;
  BudgetEngine engine;
  engine.bind(storage.data() + 1, planeBytes);
  struct Pixel { int position; bool white; int pulse; };
  std::array<Pixel, planeBytes * 8> reference{};
  std::array<uint8_t, planeBytes> frame;
  uint8_t limit = 1;
  uint8_t grain = 0;  // Zero denotes History's deliberately variable pulse size.
  bool useCache = false;
  // A pixel is a position on [black=0, white=limit]. Targets do not move it;
  // only completed pulse directions do. No production remaining-budget algebra
  // or incremental accounting is reused in this independent reference.
  const auto distance = [&](const Pixel& pixel) {
    const int delta = (pixel.white ? limit : 0) - pixel.position;
    return delta < 0 ? -delta : delta;
  };
  const auto check = [&]() {
    uint32_t pending = 0, remaining = 0;
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      const auto& expected = reference[pixel];
      const int dose = distance(expected);
      if (grain) assert(expected.position % grain == 0 && dose % grain == 0);
      pending += dose != 0;
      remaining += dose;
      const uint8_t mask = static_cast<uint8_t>(0x80u >> (pixel % 8));
      // The final plane is the pending-bit cache, independently checked against
      // physical distance after every submit, completion, reset and prepare.
      assert(bool(storage[1 + 11 * planeBytes + pixel / 8] & mask) == (dose != 0));
      assert(bool(engine.oldSelectors()[pixel / 8] & mask) == (expected.pulse != 1));
      assert(bool(engine.newSelectors()[pixel / 8] & mask) == (expected.pulse != 0));
    }
    assert(engine.pendingPixels() == pending && engine.pendingFrames() == remaining);
    assert(storage.front() == 0x37 && storage.back() == 0xa9);
  };
  const auto reset = [&](bool useFrame) {
    if (!useFrame) frame.fill(0xff);
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      const bool white = frame[pixel / 8] & (0x80u >> (pixel % 8));
      reference[pixel] = {white ? limit : 0, white, -1};
    }
    engine.resetTo(useFrame ? frame.data() : nullptr);
    check();
  };
  const auto submit = [&]() {
    bool changed = false;
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      const bool white = frame[pixel / 8] & (0x80u >> (pixel % 8));
      changed |= reference[pixel].white != white;
      reference[pixel].white = white;
    }
    assert(engine.submit(frame.data(), limit, limit) == changed);
    check();
  };
  const auto prepare = [&](uint8_t maximum) {
    int smallest = 256;
    for (const auto& pixel : reference) {
      const int dose = distance(pixel);
      if (dose && dose < smallest) smallest = dose;
    }
    const uint8_t frames = smallest == 256 ? 0 : (smallest < maximum ? smallest : maximum);
    if (grain && frames) assert(frames == grain && maximum == grain);
    if (frames) {
      for (auto& pixel : reference) pixel.pulse = distance(pixel) ? int(pixel.white) : -1;
    }
    assert(engine.prepare(maximum) == frames);
    assert(engine.pendingCacheEnabled() == bool(useCache && grain));
    check();
    return frames;
  };
  const auto complete = [&](uint8_t frames) {
    bool helped = false;
    for (auto& pixel : reference) {
      const int before = distance(pixel);
      if (pixel.pulse == 0) pixel.position -= frames;
      if (pixel.pulse == 1) pixel.position += frames;
      if (pixel.position < 0) pixel.position = 0;
      if (pixel.position > limit) pixel.position = limit;
      helped |= distance(pixel) < before;
    }
    assert(engine.complete(frames) == helped);
    check();
  };
  struct Profile { uint8_t limit; uint8_t grain; };
  for (bool cache : {false, true}) {
    useCache = cache;
  for (const Profile profile : {Profile{1, 0}, {2, 0}, {7, 0}, {31, 0},
                               {30, 6}, {60, 6}, {28, 4}, {30, 3}, {24, 8}, {31, 1}}) {
    limit = profile.limit;
    grain = profile.grain;
    reset(false);
    engine.configure(grain ? xuesuPulseLab::BudgetMode::Quality : xuesuPulseLab::BudgetMode::History,
                     limit, useCache ? grain : 0);
    assert(engine.pendingCacheEnabled() == bool(useCache && grain));
    for (uint32_t seed : {0x12345678u, 0x89abcdefu}) {
      uint32_t randomState = seed;
      const auto next = [&]() {
        randomState ^= randomState << 13;
        randomState ^= randomState >> 17;
        randomState ^= randomState << 5;
        return randomState;
      };
      const auto mutate = [&]() {
        switch (next() % 4) {
          case 0: break;
          case 1: frame[next() % planeBytes] ^= uint8_t(1u << (next() % 8)); break;
          case 2: for (auto& byte : frame) byte = uint8_t(~byte); break;
          case 3: for (auto& byte : frame) byte = uint8_t(next()); break;
        }
      };
      reset(false);
      for (unsigned step = 0; step < 250; ++step) {
        if (step % 37 == 0) {
          mutate();
          reset(step % 74 == 0);  // Includes nonwhite stock baselines.
        }
        mutate();
        submit();
        const uint8_t maximum = grain ? grain : 1 + next() % 8;
        const uint8_t frames = prepare(maximum);
        assert(prepare(maximum) == frames);
        if (!frames || step % 11 == 0) continue;  // Failed activation never moves position.
        const auto previous = frame;
        frame[next() % planeBytes] ^= uint8_t(1u << (next() % 8));
        submit();
        if (step % 2 == 0) {
          frame = previous;  // Target-only ABA must not alter physical position.
          submit();
        }
        const unsigned updates = next() % 4;
        for (unsigned update = 0; update < updates; ++update) {
          mutate();
          submit();
        }
        complete(frames);  // Includes directions opposite to the latest target.
        if (step % 7 == 0) {
          for (unsigned drain = 0; engine.pendingPixels(); ++drain) {
            assert(drain < limit);
            complete(prepare(grain ? grain : 1 + next() % 8));
          }
          assert(prepare(8) == 0);
          submit();  // Duplicate settled targets never refill or move a pixel.
        }
      }
    }
  }
  }
''')

    def test_quality_pending_cache_requires_an_explicit_valid_grain_and_skips_budget_reads(self):
        self.run_engine(r'''
  using xuesuPulseLab::BudgetMode;
  std::array<uint8_t, BudgetEngine::storageBytes(1) + 2> storage{};
  storage.front() = 0x37;
  storage.back() = 0xa9;
  BudgetEngine engine;
  engine.bind(storage.data() + 1, 1);
  const uint8_t black = 0x7f;
  assert(!engine.pendingCacheEnabled());
  engine.configure(BudgetMode::Quality, 60);  // Existing two-argument calls stay generic.
  assert(!engine.pendingCacheEnabled());
  assert(engine.submit(&black, 60, 60));
  assert(engine.prepare(6) == 6 && engine.complete(6));
  for (uint8_t invalidBatch : {0, 7, 9}) {
    engine.resetTo(nullptr);
    engine.configure(BudgetMode::Quality, 60, invalidBatch);
    assert(!engine.pendingCacheEnabled());
    assert(engine.submit(&black, 60, 60));
    assert(engine.prepare(6) == 6 && engine.complete(6));
  }
  engine.resetTo(nullptr);
  engine.configure(BudgetMode::Quality, 31, 6);  // Nonmultiple limit must keep the minimum scan.
  assert(!engine.pendingCacheEnabled());
  assert(engine.submit(&black, 31, 31));
  for (unsigned drive = 0; drive < 5; ++drive) assert(engine.complete(engine.prepare(6)));
  assert(engine.prepare(6) == 1 && engine.complete(1));
  engine.configure(BudgetMode::Quality, 0, 6);
  assert(!engine.pendingCacheEnabled());
  for (const auto mode : {BudgetMode::Legacy, BudgetMode::History}) {
    engine.resetTo(nullptr);
    engine.configure(mode, 30, 6);
    assert(!engine.pendingCacheEnabled());
  }
  engine.resetTo(nullptr);
  engine.configure(BudgetMode::Quality, 60, 6);
  assert(engine.pendingCacheEnabled());
  assert(engine.submit(&black, 60, 60));
  assert(storage[1] == 60 && storage[12] == 0x80);
  // Deliberately poison only the budget while preparing, then restore before
  // delivering any dose. A minimum/selection scan would produce HOLD here;
  // this proves the enabled path actually reads the independent pending plane.
  storage[1] = 0;
  assert(engine.prepare(6) == 6);
  assert(engine.oldSelectors()[0] == 0xff && engine.newSelectors()[0] == black);
  storage[1] = 60;
  assert(engine.complete(6) && engine.pendingFrames() == 54);
  assert(engine.pendingCacheEnabled() && storage[12] == 0x80);
  assert(storage.front() == 0x37 && storage.back() == 0xa9);
''')

    def test_quality_cache_grain_failure_stays_generic_until_endpoint_reconfigure_or_reset(self):
        self.run_engine(r'''
  using xuesuPulseLab::BudgetMode;
  std::array<uint8_t, BudgetEngine::storageBytes(1) + 2> storage{};
  storage.front() = 0x37;
  storage.back() = 0xa9;
  BudgetEngine engine;
  engine.bind(storage.data() + 1, 1);
  const uint8_t black = 0x7f, white = 0xff;
  engine.configure(BudgetMode::Quality, 60, 6);
  assert(engine.submit(&black, 60, 60));
  assert(engine.prepare(4) == 4 && !engine.pendingCacheEnabled());
  assert(engine.complete(4) && engine.pendingFrames() == 56);
  assert(engine.prepare(6) == 6 && !engine.pendingCacheEnabled());
  assert(engine.complete(6) && engine.pendingFrames() == 50);
  assert(engine.submit(&white, 60, 60) && engine.pendingFrames() == 10);
  assert(engine.complete(engine.prepare(6)) && engine.pendingFrames() == 4);
  assert(engine.prepare(6) == 4 && engine.complete(4));
  assert(!engine.pendingCacheEnabled() && storage[12] == 0);
  engine.configure(BudgetMode::Quality, 60, 6);  // An idle endpoint can re-establish the grain.
  assert(engine.pendingCacheEnabled());
  assert(engine.submit(&black, 60, 60) && engine.prepare(6) == 6);
  assert(!engine.complete(0));
  assert(engine.pendingCacheEnabled() && engine.pendingFrames() == 60 && storage[12] == 0x80);
  assert(engine.complete(4));  // Unexpected physical delivery invalidates a prepared fast pulse too.
  assert(!engine.pendingCacheEnabled() && engine.pendingFrames() == 56);
  engine.configure(BudgetMode::Quality, 60, 6);  // Pending state cannot re-arm the shortcut.
  assert(!engine.pendingCacheEnabled());
  for (unsigned drive = 0; drive < 9; ++drive) assert(engine.complete(engine.prepare(6)));
  assert(engine.pendingFrames() == 2 && engine.prepare(6) == 2);
  assert(engine.complete(2) && storage[12] == 0);
  assert(!engine.pendingCacheEnabled());

  engine.resetTo(&black);  // A known nonwhite optical endpoint re-arms the configured grain.
  assert(engine.pendingCacheEnabled());
  assert(engine.submit(&white, 60, 60) && engine.prepare(6) == 6);
  assert(engine.complete(12) && engine.pendingFrames() == 48);  // Any whole multiple is granular.
  assert(engine.pendingCacheEnabled());
  assert(engine.complete(255) && engine.pendingFrames() == 0);  // Saturation remains exact.
  assert(!engine.pendingCacheEnabled() && storage[12] == 0);
  engine.configure(BudgetMode::Quality, 60, 5);
  assert(engine.pendingCacheEnabled());
  assert(engine.submit(&black, 60, 60) && engine.prepare(5) == 5);
  assert(engine.complete(5) && engine.pendingFrames() == 55);
  engine.resetTo(nullptr);
  engine.configure(BudgetMode::Quality, 60);  // Omitting the grain never inherits the old shortcut.
  assert(!engine.pendingCacheEnabled());
  engine.bind(storage.data() + 1, 1);
  assert(!engine.pendingCacheEnabled() && engine.pendingPixels() == 0 && storage[12] == 0);
  assert(storage.front() == 0x37 && storage.back() == 0xa9);
''')

    def test_return_compensation_matches_independent_position_and_extra_dose_model(self):
        self.run_engine(r'''
  using xuesuPulseLab::BudgetMode;
  constexpr size_t planeBytes = 17;
  std::array<uint8_t, BudgetEngine::storageBytes(planeBytes) + 2> storage{};
  storage.front() = 0x37; storage.back() = 0xa9;
  BudgetEngine engine;
  engine.bind(storage.data() + 1, planeBytes);
  struct Pixel { int position; bool white; bool delivered; int extra; int pulse; bool extraPulse; };
  std::array<Pixel, planeBytes * 8> reference{};
  std::array<uint8_t, planeBytes> frame;
  uint8_t limit = 60, grain = 6, blackExtra = 6, whiteExtra = 6;
  size_t firstByte = 0;
  uint32_t blackDelivered = 0, whiteDelivered = 0;
  const auto distance = [&](const Pixel& pixel) {
    const int delta = (pixel.white ? limit : 0) - pixel.position;
    return delta < 0 ? -delta : delta;
  };
  const auto eligible = [&](size_t pixel) { return pixel / 8 >= firstByte; };
  const auto check = [&]() {
    uint32_t pending = 0, remaining = 0;
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      const auto& expected = reference[pixel];
      const int linear = distance(expected);
      const uint8_t mask = uint8_t(0x80u >> (pixel % 8));
      pending += linear + expected.extra != 0;
      remaining += linear + expected.extra;
      assert(storage[1 + pixel] == linear);  // Compensation never changes the linear coordinate.
      const uint8_t packed = storage[1 + 12 * planeBytes + pixel / 2];
      assert(((packed >> (4 * (pixel % 2))) & 15) == expected.extra);
      assert(bool(storage[1 + 11 * planeBytes + pixel / 8] & mask) == bool(linear + expected.extra));
      assert(bool(storage[1 + 17 * planeBytes + pixel / 8] & mask) == bool(!linear && expected.extra));
      assert(bool(engine.oldSelectors()[pixel / 8] & mask) == (expected.pulse != 1));
      assert(bool(engine.newSelectors()[pixel / 8] & mask) == (expected.pulse != 0));
      assert(bool(storage[1 + 18 * planeBytes + pixel / 8] & mask) == expected.extraPulse);
    }
    assert(engine.pendingPixels() == pending && engine.pendingFrames() == remaining);
    assert(engine.returnedBlackPixelFrames() == blackDelivered);
    assert(engine.returnedWhitePixelFrames() == whiteDelivered);
    assert(storage.front() == 0x37 && storage.back() == 0xa9);
  };
  const auto reset = [&](bool useFrame) {
    if (!useFrame) frame.fill(0xff);
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      const bool white = frame[pixel / 8] & (0x80u >> (pixel % 8));
      reference[pixel] = {white ? limit : 0, white, false, 0, -1, false};
    }
    engine.resetTo(useFrame ? frame.data() : nullptr);
    check();
  };
  const auto submit = [&]() {
    bool changed = false;
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      auto& expected = reference[pixel];
      const bool white = frame[pixel / 8] & (0x80u >> (pixel % 8));
      if (expected.white == white) continue;
      changed = true;
      expected.extra = eligible(pixel) && expected.delivered && expected.position > 0 && expected.position < limit
                           ? (white ? whiteExtra : blackExtra) : 0;
      expected.delivered = false;
      expected.white = white;
    }
    assert(engine.submit(frame.data(), limit, limit) == changed);
    check();
  };
  const auto prepare = [&](uint8_t maximum) {
    int minimum = 256;
    for (const auto& pixel : reference) {
      const int owed = distance(pixel) ? distance(pixel) : pixel.extra;
      if (owed && owed < minimum) minimum = owed;
    }
    const uint8_t frames = minimum == 256 ? 0 : uint8_t(std::min<int>(minimum, maximum));
    if (minimum != 256) {
      for (auto& pixel : reference) {
        pixel.pulse = distance(pixel) || pixel.extra ? int(pixel.white) : -1;
        pixel.extraPulse = !distance(pixel) && pixel.extra;
      }
    }
    assert(engine.prepare(maximum) == frames);
    check();
    return frames;
  };
  const auto complete = [&](uint8_t frames) {
    bool helped = false;
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      auto& expected = reference[pixel];
      if (expected.pulse < 0) continue;
      if (expected.extraPulse) {
        if (expected.pulse) whiteDelivered += frames;
        else blackDelivered += frames;
        if (expected.pulse == int(expected.white)) {
          const int consumed = std::min<int>(frames, expected.extra);
          expected.extra -= consumed;
          helped |= consumed != 0;
        }
        continue;
      }
      const int beforePosition = expected.position;
      const int beforeDistance = distance(expected);
      expected.position += expected.pulse ? frames : -int(frames);
      expected.position = std::max(0, std::min<int>(limit, expected.position));
      if (expected.pulse == int(expected.white)) {
        helped |= distance(expected) < beforeDistance;
        if (eligible(pixel) && expected.position != beforePosition) expected.delivered = true;
      } else if (eligible(pixel)) {
        if (distance(expected) == limit) expected.extra = 0;
        else if (expected.position != beforePosition) expected.extra = expected.white ? whiteExtra : blackExtra;
      }
    }
    assert(engine.complete(frames) == helped);
    check();
  };
  struct Profile { uint8_t limit, grain, black, white; size_t firstByte; };
  for (auto profile : {Profile{60, 6, 6, 6, 0}, {60, 6, 0, 6, 8}, {24, 8, 8, 0, 8}}) {
    limit = profile.limit; grain = profile.grain;
    blackExtra = profile.black; whiteExtra = profile.white; firstByte = profile.firstByte;
    reset(false);
    engine.configure(BudgetMode::Quality, limit, grain);
    assert(engine.configureReturns(blackExtra, whiteExtra, firstByte, planeBytes));
    for (uint32_t seed : {0x12345678u, 0x89abcdefu, 0xffffffffu}) {
      uint32_t random = seed;
      const auto next = [&]() {
        random ^= random << 13; random ^= random >> 17; random ^= random << 5;
        return random;
      };
      const auto mutate = [&]() {
        switch (next() % 4) {
          case 0: break;
          case 1: frame[next() % planeBytes] ^= uint8_t(1u << (next() % 8)); break;
          case 2: for (auto& byte : frame) byte = uint8_t(~byte); break;
          case 3: for (auto& byte : frame) byte = uint8_t(next()); break;
        }
      };
      reset(false);
      for (unsigned step = 0; step < 300; ++step) {
        if (step % 43 == 0) { mutate(); reset(step % 86 == 0); }
        mutate(); submit();
        const uint8_t maximum = step % 13 == 0 ? uint8_t(1 + next() % 8) : grain;
        const uint8_t frames = prepare(maximum);
        assert(prepare(maximum) == frames);
        if (!frames || step % 11 == 0) continue;  // A failed/nonexistent activation consumes nothing.
        const auto original = frame;
        if (step % 2 == 0) {
          frame[next() % planeBytes] ^= uint8_t(1u << (next() % 8)); submit();
          frame = original; submit();
        }
        for (unsigned update = 0, updates = next() % 4; update < updates; ++update) { mutate(); submit(); }
        complete(step % 17 == 0 ? 0 : step % 19 == 0 ? std::min<uint8_t>(4, frames) : frames);
        if (step % 7 == 0) {
          for (unsigned drain = 0; engine.pendingPixels(); ++drain) {
            assert(drain < unsigned(limit) + 2);
            complete(prepare(grain));
          }
          submit();  // Identical endpoint targets cannot refill the extra ledger.
        }
      }
    }
  }
''')

    def test_fixed_batch_completion_requires_unchanged_target_and_full_success(self):
        self.run_engine(r'''
  using xuesuPulseLab::BudgetMode;
  constexpr size_t planeBytes = 17;
  std::array<uint8_t, BudgetEngine::storageBytes(planeBytes) + 2> storage{};
  storage.front() = 0x37; storage.back() = 0xa9;
  BudgetEngine engine;
  engine.bind(storage.data() + 1, planeBytes);
  engine.configure(BudgetMode::Quality, 60, 6);
  std::array<uint8_t, planeBytes> frame;
  frame.fill(0xff); frame.front() = frame.back() = 0x7f;
  assert(engine.submit(frame.data(), 60, 60) && engine.prepare(6) == 6);
  assert(!engine.submit(frame.data(), 60, 60));  // Duplicate target leaves the proof intact.
  assert(engine.complete(6) && engine.lastCompletionUsedFixedBatch());
  assert(engine.pendingFrames() == 108);
  assert(engine.prepare(6) == 6);
  frame.front() = 0xff; assert(engine.submit(frame.data(), 60, 60));
  frame.front() = 0x7f; assert(engine.submit(frame.data(), 60, 60));
  assert(engine.complete(6) && !engine.lastCompletionUsedFixedBatch());  // Even ABA uses the guarded path.
  assert(engine.pendingFrames() == 96);
  assert(engine.prepare(6) == 6 && !engine.complete(0));
  assert(!engine.lastCompletionUsedFixedBatch() && engine.pendingFrames() == 96);
  assert(engine.complete(6) && !engine.lastCompletionUsedFixedBatch());  // One prepared shot cannot take fast path twice.
  assert(engine.pendingFrames() == 84);
  assert(engine.prepare(4) == 4 && engine.complete(4));
  assert(!engine.lastCompletionUsedFixedBatch() && !engine.pendingCacheEnabled());
  engine.resetTo(nullptr);
  assert(engine.submit(frame.data(), 60, 60) && engine.prepare(6) == 6);
  assert(engine.complete(6) && engine.lastCompletionUsedFixedBatch());
  assert(storage.front() == 0x37 && storage.back() == 0xa9);
''')

    def test_return_debt_is_bounded_separate_and_survives_partial_extra_delivery(self):
        self.run_engine(r'''
  using xuesuPulseLab::BudgetMode;
  std::array<uint8_t, BudgetEngine::storageBytes(1) + 2> storage{};
  storage.front() = 0x37; storage.back() = 0xa9;
  BudgetEngine engine;
  engine.bind(storage.data() + 1, 1);
  engine.configure(BudgetMode::Quality, 60, 6);
  assert(engine.configureReturns(6, 6, 0, 1));
  const uint8_t black = 0x7f, white = 0xff;
  assert(engine.submit(&black, 60, 60));
  assert(engine.submit(&white, 60, 60));
  assert(engine.pendingFrames() == 0);  // Target-only ABA delivered nothing, so owes no extra.
  assert(engine.submit(&black, 60, 60) && engine.prepare(6) == 6);
  assert(engine.submit(&white, 60, 60) && engine.pendingFrames() == 0);
  assert(!engine.complete(6));  // Only now is that first partial black excursion confirmed.
  assert(engine.pendingFrames() == 12 && storage[1] == 6);
  assert(engine.prepare(6) == 6 && engine.complete(6));
  assert(engine.pendingFrames() == 6 && storage[1] == 0);
  assert(engine.returnedWhitePixelFrames() == 0);
  assert(engine.prepare(6) == 6 && !engine.complete(0));
  assert(engine.pendingFrames() == 6 && engine.returnedWhitePixelFrames() == 0);
  assert(engine.complete(4));
  assert(storage[1] == 0 && engine.pendingFrames() == 2 && engine.returnedWhitePixelFrames() == 4);
  assert(engine.prepare(6) == 2 && engine.complete(2));
  assert(!engine.pendingPixels() && engine.returnedWhitePixelFrames() == 6);
  assert(!engine.submit(&white, 60, 60) && !engine.pendingPixels());

  engine.resetTo(&black);
  assert(engine.submit(&white, 60, 60) && engine.prepare(6) == 6 && engine.complete(6));
  assert(engine.submit(&black, 60, 60) && engine.pendingFrames() == 12);
  assert(engine.complete(engine.prepare(6)) && engine.pendingFrames() == 6);
  assert(engine.complete(engine.prepare(6)) && !engine.pendingPixels());
  assert(engine.returnedBlackPixelFrames() == 6 && engine.returnedWhitePixelFrames() == 6);

  engine.resetTo(nullptr);
  assert(engine.submit(&black, 60, 60));
  for (unsigned i = 0; i < 2; ++i) assert(engine.complete(engine.prepare(6)));
  assert(engine.submit(&white, 60, 60) && engine.pendingFrames() == 18);
  assert(engine.complete(engine.prepare(6)) && engine.pendingFrames() == 12);
  assert(engine.submit(&black, 60, 60));  // Cancel old white extra; the real white return can qualify black once.
  assert(engine.pendingFrames() == 60 && storage[1] == 54);
  assert(!engine.submit(&black, 60, 60) && engine.pendingFrames() == 60);
  assert(engine.submit(&white, 60, 60));  // No new black dose: cancel without stacking another white extra.
  assert(engine.pendingFrames() == 6 && storage[1] == 6);
  assert(engine.complete(engine.prepare(6)) && !engine.pendingPixels());
  assert(engine.returnedBlackPixelFrames() == 6 && engine.returnedWhitePixelFrames() == 6);
  assert(storage.front() == 0x37 && storage.back() == 0xa9);
''')

    def test_inflight_extra_and_last_linear_pulse_keep_distinct_return_roles(self):
        self.run_engine(r'''
  using xuesuPulseLab::BudgetMode;
  std::array<uint8_t, BudgetEngine::storageBytes(1)> storage{};
  BudgetEngine engine;
  engine.bind(storage.data(), 1);
  engine.configure(BudgetMode::Quality, 60, 6);
  assert(engine.configureReturns(6, 6, 0, 1));
  const uint8_t black = 0x7f, white = 0xff;
  assert(engine.submit(&black, 60, 60));
  assert(engine.complete(engine.prepare(6)));
  assert(engine.submit(&white, 60, 60));
  assert(engine.complete(engine.prepare(6)) && engine.pendingFrames() == 6);
  assert(engine.prepare(6) == 6);  // This immutable pulse is extra white, not linear white.
  assert(engine.submit(&black, 60, 60) && engine.pendingFrames() == 60);
  assert(engine.submit(&white, 60, 60) && engine.pendingFrames() == 0);
  assert(!engine.complete(6));
  assert(engine.returnedWhitePixelFrames() == 6 && !engine.pendingPixels() && storage[0] == 0);
  assert(engine.submit(&black, 60, 60));
  assert(engine.prepare(6) == 6 && storage[18] == 0);  // New prepare clears the prior bonus snapshot.
  assert(engine.complete(6) && engine.pendingFrames() == 54);

  engine.resetTo(nullptr);
  assert(engine.submit(&black, 60, 60));
  for (unsigned i = 0; i < 9; ++i) assert(engine.complete(engine.prepare(6)));
  assert(engine.pendingFrames() == 6 && engine.prepare(6) == 6);
  assert(engine.submit(&white, 60, 60) && engine.pendingFrames() == 60);  // 54 linear + 6 provisional extra.
  assert(!engine.complete(6));  // Old-direction success actually reached the black endpoint.
  assert(engine.pendingFrames() == 60 && storage[0] == 60);  // The provisional extra is withdrawn.
  for (unsigned i = 0; i < 10; ++i) assert(engine.complete(engine.prepare(6)));
  assert(!engine.pendingPixels() && engine.returnedWhitePixelFrames() == 6);
  assert(engine.returnedBlackPixelFrames() == 0);
''')

    def test_history_partial_return_aba_and_inflight_hold_are_exact(self):
        self.run_engine(r'''
  std::array<uint8_t, BudgetEngine::storageBytes(1) + 2> storage{};
  storage.front() = 0x37;
  storage.back() = 0xa9;
  BudgetEngine engine;
  engine.bind(storage.data() + 1, 1);
  engine.configure(xuesuPulseLab::BudgetMode::History, 31);
  const uint8_t white = 0xff, firstBlack = 0x7f, secondBlack = 0xbf, twoBlack = 0x3f;
  assert(engine.submit(&firstBlack, 31, 31));
  assert(engine.pendingFrames() == 31 && engine.prepare(2) == 2);
  assert(engine.complete(2));
  assert(engine.pendingFrames() == 29);
  assert(engine.submit(&white, 31, 31));
  assert(engine.pendingFrames() == 2);  // Return only the actually delivered black dose.
  assert(engine.submit(&firstBlack, 31, 31));
  assert(engine.pendingFrames() == 29);  // Unserved ABA does not refill to 31.
  assert(engine.submit(&white, 31, 31));
  assert(engine.prepare(8) == 2 && engine.complete(2));
  assert(engine.pendingPixels() == 0);

  assert(engine.submit(&firstBlack, 31, 31));
  assert(engine.prepare(2) == 2);
  assert(engine.submit(&white, 31, 31));
  assert(engine.pendingPixels() == 0 && engine.pendingFrames() == 0);
  // The selected first pixel still receives black; the second, originally
  // HOLD pixel changes target in flight but receives no dose from this pulse.
  assert(engine.submit(&secondBlack, 31, 31));
  assert(engine.pendingPixels() == 1 && engine.pendingFrames() == 31);
  assert(!engine.complete(2));
  assert(engine.pendingPixels() == 2 && engine.pendingFrames() == 33);
  assert(engine.prepare(8) == 2);
  assert(engine.oldSelectors()[0] == 0x7f && engine.newSelectors()[0] == 0xbf);
  assert(engine.complete(2));
  assert(engine.pendingPixels() == 1 && engine.pendingFrames() == 29);

  engine.resetTo(&twoBlack);
  assert(!engine.submit(&twoBlack, 31, 31));
  assert(engine.submit(&firstBlack, 31, 31));
  assert(engine.pendingFrames() == 31 && engine.prepare(4) == 4);
  assert(engine.complete(4));
  assert(engine.submit(&twoBlack, 31, 31));
  assert(engine.pendingFrames() == 4);  // resetTo retained History, even on a black baseline.
  assert(storage.front() == 0x37 && storage.back() == 0xa9);
''')

    def test_history_directional_accounting_preserves_zero_frames_and_both_saturation_limits(self):
        self.run_engine(r'''
  using xuesuPulseLab::BudgetMode;
  struct Profile { BudgetMode mode; uint8_t limit; };
  for (const auto profile : {Profile{BudgetMode::History, 1}, {BudgetMode::History, 31},
                             {BudgetMode::Quality, 6}, {BudgetMode::Quality, 60}}) {
    std::array<uint8_t, BudgetEngine::storageBytes(1) + 2> storage{};
    storage.front() = 0x37;
    storage.back() = 0xa9;
    BudgetEngine engine;
    engine.bind(storage.data() + 1, 1);
    engine.configure(profile.mode, profile.limit);
    const uint8_t black = 0x7f, white = 0xff;
    assert(engine.submit(&black, profile.limit, profile.limit));
    assert(engine.prepare(1) == 1);
    assert(!engine.complete(0));
    assert(engine.pendingPixels() == 1 && engine.pendingFrames() == profile.limit);
    // Exercise the saturating API beyond normal prepared pulse lengths, so the
    // optimization cannot silently rely on a nonzero, non-saturating delivery.
    assert(engine.complete(255));
    assert(engine.pendingPixels() == 0 && engine.pendingFrames() == 0);
    assert(!engine.complete(0));  // A matching zero budget must not decrement pending again.
    assert(engine.pendingPixels() == 0 && engine.pendingFrames() == 0);

    engine.resetTo(&black);
    assert(engine.submit(&white, profile.limit, profile.limit));
    assert(engine.prepare(1) == 1);
    assert(engine.submit(&black, profile.limit, profile.limit));
    assert(engine.pendingPixels() == 0 && engine.pendingFrames() == 0);
    assert(!engine.complete(0));  // Opposite zero-frame delivery cannot revive a budget.
    assert(engine.pendingPixels() == 0 && engine.pendingFrames() == 0);
    assert(!engine.complete(255));
    assert(engine.pendingPixels() == 1 && engine.pendingFrames() == profile.limit);
    assert(!engine.complete(255));  // Already capped: neither counter can grow again.
    assert(!engine.complete(0));
    assert(engine.pendingPixels() == 1 && engine.pendingFrames() == profile.limit);
    assert(engine.prepare(1) == 1 && engine.complete(255));
    assert(engine.pendingPixels() == 0 && engine.pendingFrames() == 0);
    assert(storage.front() == 0x37 && storage.back() == 0xa9);
  }
''')

    def test_mixed_chunks_preserve_new_hold_byte_budgets_and_account_for_opposite_pulses(self):
        self.run_engine(r'''
  constexpr size_t planeBytes = 17;
  for (auto mode : {xuesuPulseLab::BudgetMode::History, xuesuPulseLab::BudgetMode::Quality}) {
    const uint8_t limit = mode == xuesuPulseLab::BudgetMode::Quality ? 60 : 30;
    std::array<uint8_t, BudgetEngine::storageBytes(planeBytes) + 2> storage{};
    storage.front() = 0x37;
    storage.back() = 0xa9;
    BudgetEngine engine;
    engine.bind(storage.data() + 1, planeBytes);
    engine.configure(mode, limit, 6);
    assert(engine.pendingCacheEnabled() == (mode == xuesuPulseLab::BudgetMode::Quality));
    std::array<uint8_t, planeBytes> frame;
    frame.fill(0xff);
    frame[0] = frame[16] = 0x7f;
    assert(engine.submit(frame.data(), limit, limit));
    assert(engine.prepare(6) == 6);
    for (size_t byte = 1; byte < 16; ++byte)
      assert(engine.oldSelectors()[byte] == 0xff && engine.newSelectors()[byte] == 0xff);

    // Byte 0 and the tail byte reverse while their black scan is in flight.
    // Bytes 1 and 15 were entirely HOLD, but now request black in a mixed chunk.
    frame[0] = frame[16] = 0xff;
    frame[1] = frame[15] = 0x7f;
    assert(engine.submit(frame.data(), limit, limit));
    assert(engine.pendingPixels() == 2 && engine.pendingFrames() == 2u * limit);
    assert(!engine.complete(6));
    assert(engine.pendingPixels() == 4 && engine.pendingFrames() == 2u * limit + 12);
    assert(engine.prepare(6) == 6);
    for (size_t byte : {0u, 16u})
      assert(engine.oldSelectors()[byte] == 0x7f && engine.newSelectors()[byte] == 0xff);
    for (size_t byte : {1u, 15u})
      assert(engine.oldSelectors()[byte] == 0xff && engine.newSelectors()[byte] == 0x7f);
    assert(engine.complete(6));
    assert(engine.pendingPixels() == 2 && engine.pendingFrames() == 2u * limit - 12);
    assert(storage.front() == 0x37 && storage.back() == 0xa9);
  }
''')

    def test_mixed_operation_traces_match_an_independent_pixel_reference(self):
        self.run_engine(r'''
  constexpr size_t planeBytes = 17;
  std::array<uint8_t, BudgetEngine::storageBytes(planeBytes) + 2> storage{};
  storage.front() = 0x37;
  storage.back() = 0xa9;
  BudgetEngine engine;
  engine.bind(storage.data() + 1, planeBytes);
  struct Pixel { bool white = true; uint8_t budget = 0; int pulse = -1; };
  std::array<Pixel, planeBytes * 8> reference{};
  std::array<uint8_t, planeBytes> frame;
  frame.fill(0xff);

  // The reference keeps independent pixel states and derives counts on demand;
  // it neither shares the production packed masks nor its incremental counters.
  const auto check = [&]() {
    uint32_t pending = 0, remaining = 0;
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      const auto& expected = reference[pixel];
      pending += expected.budget != 0;
      remaining += expected.budget;
      const uint8_t mask = static_cast<uint8_t>(0x80u >> (pixel % 8));
      assert(bool(storage[1 + 11 * planeBytes + pixel / 8] & mask) == (expected.budget != 0));
      assert(bool(engine.oldSelectors()[pixel / 8] & mask) == (expected.pulse != 1));
      assert(bool(engine.newSelectors()[pixel / 8] & mask) == (expected.pulse != 0));
    }
    assert(engine.pendingPixels() == pending);
    assert(engine.pendingFrames() == remaining);
    assert(storage.front() == 0x37 && storage.back() == 0xa9);
  };
  const auto reset = [&](bool useFrame) {
    if (!useFrame) frame.fill(0xff);
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      reference[pixel] = {bool(frame[pixel / 8] & (0x80u >> (pixel % 8))), 0, -1};
    }
    engine.resetTo(useFrame ? frame.data() : nullptr);
    check();
  };
  const auto submit = [&](uint8_t blackBudget, uint8_t whiteBudget) {
    bool changed = false;
    for (size_t pixel = 0; pixel < reference.size(); ++pixel) {
      auto& expected = reference[pixel];
      const bool white = frame[pixel / 8] & (0x80u >> (pixel % 8));
      if (white == expected.white) continue;
      expected.white = white;
      expected.budget = white ? whiteBudget : blackBudget;
      changed = true;
    }
    assert(engine.submit(frame.data(), blackBudget, whiteBudget) == changed);
    check();  // Submitting while in flight must leave both selectors unchanged.
  };
  const auto prepare = [&](uint8_t maximum) {
    unsigned smallest = 256;
    for (const auto& pixel : reference) {
      if (pixel.budget && pixel.budget < smallest) smallest = pixel.budget;
    }
    uint8_t frames = 0;
    if (smallest != 256) {
      frames = smallest < maximum ? smallest : maximum;
      for (auto& pixel : reference) pixel.pulse = pixel.budget ? int(pixel.white) : -1;
    }
    assert(engine.prepare(maximum) == frames);
    check();
    return frames;
  };
  const auto complete = [&](uint8_t frames) {
    for (auto& pixel : reference) {
      if (pixel.pulse == int(pixel.white)) {
        const int left = int(pixel.budget) - frames;
        pixel.budget = left > 0 ? left : 0;
      }
    }
    engine.complete(frames);
    check();
  };

  // The very last pixel supplies the global minimum after earlier bytes have
  // already selected a full batch. An entire byte then reverses during flight.
  frame.fill(0);
  submit(31, 31);
  frame.back() = 1;
  submit(31, 1);
  assert(prepare(8) == 1);
  frame.front() = 0xff;
  submit(31, 5);
  complete(1);

  for (uint32_t seed : {1u, 0x12345678u, 0x89abcdefu, 0xffffffffu}) {
    uint32_t randomState = seed;
    const auto next = [&]() {
      randomState ^= randomState << 13;
      randomState ^= randomState >> 17;
      randomState ^= randomState << 5;
      return randomState;
    };
    const auto mutate = [&]() {
      switch (next() % 5) {
        case 0: break;  // Duplicate target, including already-settled pixels.
        case 1: frame[next() % planeBytes] ^= uint8_t(1u << (next() % 8)); break;
        case 2: for (auto& byte : frame) byte = uint8_t(~byte); break;
        case 3: for (auto& byte : frame) byte = uint8_t(next()); break;
        case 4: frame[next() % planeBytes] = uint8_t(next()); break;
      }
    };
    reset(false);
    for (unsigned step = 0; step < 500; ++step) {
      if (step % 41 == 0) {
        mutate();
        reset(step % 82 == 0);
      }
      mutate();
      submit(1 + next() % 31, 1 + next() % 31);
      const uint8_t maximum = 1 + next() % 8;
      const uint8_t frames = prepare(maximum);
      assert(prepare(maximum) == frames);  // Retry without consuming a dose.
      if (!frames) continue;
      if (step % 11 == 0) continue;  // Failed/cancelled activation spends nothing.
      if (step % 3 == 0) {
        const auto previous = frame;
        frame[next() % planeBytes] ^= uint8_t(1u << (next() % 8));
        submit(1 + next() % 31, 1 + next() % 31);
        frame = previous;  // A -> B -> A before the original pulse completes.
        submit(1 + next() % 31, 1 + next() % 31);
      }
      const unsigned updates = next() % 4;
      for (unsigned update = 0; update < updates; ++update) {
        mutate();
        submit(1 + next() % 31, 1 + next() % 31);
      }
      complete(frames);
      if (step % 7 == 0) {
        // Drain sparse tails and then visit a completely settled state.
        for (unsigned drain = 0; engine.pendingPixels(); ++drain) {
          assert(drain < 31);
          complete(prepare(1 + next() % 8));
        }
        assert(prepare(8) == 0);
        submit(31, 31);  // Same target cannot refill even with new dose values.
      }
    }
  }
''')

    def test_twenty_frame_dose_survives_retargeting_and_short_final_batch(self):
        self.run_engine(r'''
  std::array<uint8_t, BudgetEngine::storageBytes(1)> storage{};
  BudgetEngine engine;
  engine.bind(storage.data(), 1);
  const uint8_t twoBlack = 0x3f;
  assert(engine.submit(&twoBlack, 20, 5));
  assert(engine.pendingPixels() == 2 && engine.pendingFrames() == 40);
  assert(engine.prepare(8) == 8);
  assert(engine.oldSelectors()[0] == 0xff && engine.newSelectors()[0] == 0x3f);
  engine.complete(8);
  assert(engine.pendingFrames() == 24);
  assert(!engine.submit(&twoBlack, 20, 5));
  assert(engine.pendingFrames() == 24);

  // Reverse only the first pixel: white gets its own complete dose; the
  // neighboring black pixel keeps the twelve frames it still needs.
  const uint8_t firstWhite = 0xbf;
  assert(engine.submit(&firstWhite, 20, 5));
  assert(engine.pendingPixels() == 2 && engine.pendingFrames() == 17);
  assert(engine.prepare(8) == 5);
  assert(engine.oldSelectors()[0] == 0x7f && engine.newSelectors()[0] == 0xbf);
  engine.complete(5);
  assert(engine.pendingPixels() == 1 && engine.pendingFrames() == 7);
  assert(engine.prepare(8) == 7);
  assert(engine.oldSelectors()[0] == 0xff && engine.newSelectors()[0] == 0xbf);
  engine.complete(7);
  assert(engine.pendingPixels() == 0 && engine.pendingFrames() == 0);
  assert(engine.prepare(8) == 0);
''')

    def test_inflight_selectors_do_not_spend_a_reversed_targets_dose(self):
        self.run_engine(r'''
  std::array<uint8_t, BudgetEngine::storageBytes(1)> storage{};
  BudgetEngine engine;
  engine.bind(storage.data(), 1);
  const uint8_t black = 0x7f, white = 0xff;
  assert(engine.submit(&black, 20, 9));
  assert(engine.prepare(4) == 4);
  // Preparing or an unsuccessful transfer alone never consumes dose.
  assert(engine.pendingFrames() == 20);
  assert(engine.prepare(4) == 4 && engine.pendingFrames() == 20);
  assert(engine.submit(&white, 20, 9));
  assert(engine.oldSelectors()[0] == 0xff && engine.newSelectors()[0] == 0x7f);
  engine.complete(4);
  assert(engine.pendingPixels() == 1 && engine.pendingFrames() == 9);
  assert(engine.prepare(8) == 8);
  assert(engine.oldSelectors()[0] == 0x7f && engine.newSelectors()[0] == 0xff);
  engine.complete(8);
  assert(engine.pendingFrames() == 1);
  assert(engine.prepare(8) == 1);
  engine.complete(1);
  assert(engine.pendingPixels() == 0);

  // Reversing twice before the original scan completes restores its direction.
  assert(engine.submit(&black, 20, 9));
  assert(engine.prepare(4) == 4);
  assert(engine.submit(&white, 20, 9));
  assert(engine.submit(&black, 20, 9));
  engine.complete(4);
  assert(engine.pendingFrames() == 16);
''')

    def test_native_geometry_and_maximum_dose_do_not_overflow_or_overrun(self):
        self.run_engine(r'''
  constexpr size_t planeBytes = 15'000;
  std::array<uint8_t, 285'002> storage{};
  storage.front() = 0x37;
  storage.back() = 0xa9;
  std::array<uint8_t, planeBytes> image;
  image.fill(0);
  BudgetEngine engine;
  assert(BudgetEngine::storageBytes(planeBytes) <= storage.size() - 2);
  engine.bind(storage.data() + 1, planeBytes);
  assert(engine.submit(image.data(), 31, 31));
  assert(engine.pendingPixels() == 120'000 && engine.pendingFrames() == 3'720'000);
  for (int batch = 0; batch < 3; ++batch) {
    assert(engine.prepare(8) == 8);
    engine.complete(8);
  }
  assert(engine.pendingFrames() == 840'000);
  assert(engine.prepare(8) == 7);
  engine.complete(7);
  assert(engine.pendingPixels() == 0 && engine.pendingFrames() == 0);
  assert(storage.front() == 0x37 && storage.back() == 0xa9);
  // A stock reference becomes the new optical origin, including nonwhite data.
  engine.resetTo(image.data());
  assert(!engine.submit(image.data(), 31, 31));
  image.front() = 0x80;
  assert(engine.submit(image.data(), 31, 3));
  assert(engine.pendingPixels() == 1 && engine.pendingFrames() == 3);
''')


class XuesuPulseDriverTest(unittest.TestCase):
    def test_frontloaded_video_keeps_reference_polarities_and_counts_only_completed_pulses(self):
        run_driver(r'''
  using Mode = xuesuPulseLab::FrontloadMode;
  // Decode the UC8276 register groups in scan order, independent of the generator.
  const auto scans = [](const std::vector<uint8_t>& lut) {
    std::vector<uint8_t> result;
    assert(lut.size() == 42);
    for (size_t i = 0; i < lut.size(); i += 7) {
      for (int group = 0; group < lut[i]; ++group) {
        for (int pair = 0; pair < 2; ++pair) {
          for (int rep = 0; rep < lut[i + 5 + pair]; ++rep) {
            for (int half = 0; half < 2; ++half) {
              const auto phase = lut[i + 1 + 2 * pair + half];
              result.insert(result.end(), phase & 63, phase >> 6);
            }
          }
        }
      }
    }
    return result;
  };
  std::array<uint8_t, 15'000> newWire;
  for (const auto mode : {Mode::Black, Mode::White}) {
    assert(xuesuPulseLabBegin());
    xuesuPulseLab::Config cfg;
    cfg.budgetMode = xuesuPulseLab::BudgetMode::Quality;
    cfg.activeFrames = 6; cfg.blackBudget = 30; cfg.whiteBudget = 40;
    cfg.scanHz = 200; cfg.spiHz = 10'000'000; cfg.frontloadMode = mode;
    assert(xuesuPulseLabConfigure(cfg));
    trace.clear();
    assert(!xuesuPulseLabFrontloadStep(nullptr, newWire.data(), newWire.size(), false));
    assert(!xuesuPulseLabFrontloadStep(frame.data(), newWire.data(), newWire.size() - 1, false));
    assert(trace.empty());
    unsigned completed = 0;
    for (const bool boost : {false, true, true, false}) {
      frame.fill(0xff); newWire.fill(0xff);
      frame[42] = boost ? 0x33 : 0x73; newWire[42] = 0x40;  // 01 only on boosted runs.
      assert(xuesuPulseLabFrontloadStep(frame.data(), newWire.data(), newWire.size(), boost));
      assert(xuesuPulseLabStatus().drives == completed);
      settle();
      const unsigned length = boost ? (mode == Mode::Black ? 12 : 16) : 8;
      assert(xuesuPulseLabStatus().drives == ++completed);
      assert(xuesuPulseLabStatus().lastWaveformFrames == length);
      assert(payloads(0x10).back() == std::vector<uint8_t>(frame.begin(), frame.end()));
      assert(payloads(0x13).back() == std::vector<uint8_t>(newWire.begin(), newWire.end()));
      assert(payloads(0x12).size() == completed);
      assert(payloads(0x50).back().at(0) == 0xd7);
      for (int bank = 0; bank < 5; ++bank) {
        if (bank == 2 && !boost) continue;  // No pixel selects this LUT in a normal step.
        const auto actual = scans(payloads(0x20 + bank).back());
        assert(actual.size() == length);
        for (unsigned i = 0; i < length; ++i) {
          unsigned expected = 0;  // Factory common VCOM/HOLD level.
          if (bank == 2) expected = mode == Mode::Black ? 1 : 2;
          if (bank == 3 && i < 6) expected = 1;
          if (bank == 4 && i < 8) expected = 2;
          assert(actual[i] == expected);
        }
      }
    }
    const auto uploads = payloads(0x20).size();
    assert(uploads == 3);  // Normal, boosted, cached boosted, normal.
    xuesuPulseLabStop();
    assert(payloads(0x12).size() == completed && payloads(0x02).size() == 1);
    assert(!xuesuPulseLabStatus().powered && xuesuPulseLabStatus().busSpiHz == 4'000'000);
  }
''')

    def test_dose_chart_wire_selectors_deliver_each_cells_prescribed_history(self):
        run_driver(r'''
  xuesuPulseLab::Config cfg;
  cfg.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  cfg.activeFrames = 6; cfg.blackBudget = cfg.whiteBudget = 60;
  cfg.scanHz = 200; cfg.spiHz = 10'000'000; cfg.doseChart = true;
  assert(xuesuPulseLabBegin() && xuesuPulseLabConfigure(cfg));
  trace.clear();
  for (uint8_t step = 0; step < 15; ++step) {
    assert(xuesuPulseLabChartStep(step)); settle();
  }
  xuesuPulseLabStop();
  assert(xuesuPulseLabStatus().drives == 15 && payloads(0x12).size() == 15);
  const auto old = payloads(0x10), next = payloads(0x13);
  assert(old.size() == 15 && next.size() == 15);
  // Absolute steps from the first guide-only frame through freeze. Dots are physical HOLD.
  constexpr const char* expected[3][4] = {
    {"....BB.........", "....BB........W", "...BB........WW", ".BB........WWWW"},
    {"....BBBBB......", "....BBBBB.....W", "...BBBBB.....WW", ".BBBBB.....WWWW"},
    {"....BBBBBBBBBB.", "....BBBBBBBBBBW", "...BBBBBBBBBBWW", ".BBBBBBBBBBWWWW"}
  };
  for (size_t step = 0; step < 15; ++step) {
    assert(old[step].size() == 15'000 && next[step].size() == 15'000);
    auto selector = [&](int portraitX, int portraitY) {
      const int wireBit = portraitX * 400 + 399 - portraitY;
      const auto mask = 0x80 >> (wireBit % 8);
      const auto index = wireBit / 8;
      const int bank = 2 * bool(old[step][index] & mask) + bool(next[step][index] & mask);
      return "W!B."[bank]; // DDX=01: 00 white8, 01 unused, 10 black6, 11 HOLD.
    };
    for (int row = 0; row < 3; ++row) {
      for (int col = 0; col < 4; ++col) {
        assert(selector(39 + col * 72, 67 + row * 136) == expected[row][col][step]);
        assert(selector(12 + col * 72, 67 + row * 136) == '.'); // Local reference, inside outline.
      }
    }
  }
''')

    def test_dose_chart_requires_pristine_baseline_and_one_completed_drive_per_step(self):
        run_driver(r'''
  xuesuPulseLab::Config cfg;
  cfg.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  cfg.activeFrames = 6; cfg.blackBudget = cfg.whiteBudget = 60;
  cfg.scanHz = 200; cfg.spiHz = 10'000'000; cfg.doseChart = true;
  assert(xuesuPulseLabBegin());
  assert(!xuesuPulseLabChartStep(0));
  const auto ordinary = xuesuPulseLabStatus().config;
  for (const auto option : {0, 1, 2, 3, 4, 5, 6}) {
    auto bad = cfg;
    switch (option) {
      case 0: bad.activeFrames = 5; break;
      case 1: bad.returnWhiteFrames = 6; break;
      case 2: bad.holdPower = false; break;
      case 3: bad.spiHz = 4'000'000; break;
      case 4: bad.scanHz = 100; break;
      case 5: bad.splitWhiteBoost = true; break;
      case 6: bad.continuousPhotoLoop = true; break;
    }
    assert(!xuesuPulseLabConfigure(bad));
    assert(xuesuPulseLabStatus().error == Error::InvalidConfig);
  }
  assert(xuesuPulseLabConfigure(cfg));
  assert(xuesuPulseLabConfigure(ordinary)); // Can change heretofore unused baseline.
  assert(xuesuPulseLabConfigure(cfg));
  trace.clear();
  assert(!xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(!xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  assert(!xuesuPulseLabChartStep(1));
  assert(trace.empty());
  const auto startAllocs = allocations;
  assert(xuesuPulseLabChartStep(0));
  assert(xuesuPulseLabStatus().phase == Phase::PoweringOn);
  assert(xuesuPulseLabStatus().drives == 0);
  assert(payloads(0x12).empty());
  const auto count = trace.size();
  assert(!xuesuPulseLabChartStep(0));
  assert(!xuesuPulseLabChartStep(1));
  assert(trace.size() == count);
  settle();
  auto status = xuesuPulseLabStatus();
  assert(status.powered && status.drives == 1 && status.chartLastDoneMs > 0);
  assert(status.drivenGeneration == 1 && status.settledGeneration == 1);
  assert(status.lastActiveFrames == 6 && status.lastWaveformFrames == 10);
  assert(!xuesuPulseLabConfigure(ordinary));
  assert(!xuesuPulseLabChartStep(0));
  assert(!xuesuPulseLabChartStep(15));
  assert(xuesuPulseLabChartStep(1));
  assert(xuesuPulseLabStatus().phase == Phase::Driving);
  xuesuPulseLabStop(); // Drains the second DRF and powers off without starting a third.
  status = xuesuPulseLabStatus();
  assert(status.phase == Phase::Stopped && !status.powered && status.drives == 2);
  assert(status.drivenGeneration == 2 && status.settledGeneration == 2 && status.totalActiveFrames == 12);
  assert(!status.remainingFrames && !status.busyPreviewCommits && !status.targetPreviewHits);
  assert(payloads(0x04).size() == 1 && payloads(0x12).size() == 2 && payloads(0x02).size() == 1);
  assert(allocations == startAllocs && status.busSpiHz == 4'000'000);
  // Ordinary target submissions invalidate the original chart calibration baseline.
  assert(xuesuPulseLabBegin());
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(!xuesuPulseLabConfigure(cfg));
  assert(xuesuPulseLabStatus().error == Error::NotReady);
  xuesuPulseLabStop();
''')

    def test_dose_chart_stop_fault_and_caps_never_count_undelivered_steps(self):
        run_driver(r'''
  xuesuPulseLab::Config cfg;
  cfg.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  cfg.activeFrames = 6; cfg.blackBudget = cfg.whiteBudget = 60;
  cfg.scanHz = 200; cfg.spiHz = 10'000'000; cfg.doseChart = true;
  auto begin = [&] {
    failure = Failure::None;
    assert(xuesuPulseLabBegin() && xuesuPulseLabConfigure(cfg)); trace.clear();
  };
  begin(); assert(xuesuPulseLabChartStep(0)); xuesuPulseLabStop();
  auto status = xuesuPulseLabStatus();
  assert(status.phase == Phase::Stopped && !status.drives && !status.chartLastDoneMs);
  assert(!status.drivenGeneration && !status.settledGeneration && payloads(0x12).empty());
  for (auto fault : {Failure::NeverAssert, Failure::StuckBusy}) {
    begin(); failure = fault;
    assert(xuesuPulseLabChartStep(0)); settle(); status = xuesuPulseLabStatus();
    assert(status.phase == Phase::Fault && !status.drives && !status.chartLastDoneMs);
    assert(!status.settledGeneration && !status.drivenGeneration && !status.totalActiveFrames);
    assert(status.error == (fault == Failure::NeverAssert ? Error::BusyNotAsserted : Error::BusyTimeout));
    assert(payloads(0x12).size() == 1 && status.busSpiHz == 4'000'000 && !status.powered);
  }
  cfg.maxDrives = 1;
  begin(); assert(xuesuPulseLabChartStep(0)); settle();
  assert(!xuesuPulseLabChartStep(1)); xuesuPulseLabStop();
  assert(xuesuPulseLabStatus().error == Error::DriveLimit && xuesuPulseLabStatus().drives == 1);
  assert(payloads(0x12).size() == 1);
  cfg.maxSessionMs = 50;
  begin(); delay(50); assert(!xuesuPulseLabChartStep(0));
  assert(xuesuPulseLabStatus().error == Error::SessionLimit && !xuesuPulseLabStatus().drives);
  assert(trace.empty());
''')

    def test_target_forecasts_match_unpredicted_wire_and_accounting_through_hits_misses_and_arena_rotations(self):
        run_driver(r'''
  using Snapshot = std::array<uint64_t, 18>;
  auto snapshot = [] {
    const auto s = xuesuPulseLabStatus();
    return Snapshot{s.pendingPixels, s.remainingFrames, s.drives, s.totalActiveFrames,
      s.returnBlackPixelFrames, s.returnWhitePixelFrames, s.boostWhitePixelFrames, s.boostWhiteDrives,
      s.firstWhitePixelFrames, s.firstWhiteDrives, s.lastWaveformFrames,
      s.submittedGeneration, s.drivenGeneration, s.settledGeneration, s.duplicateSubmissions,
      static_cast<uint32_t>(s.phase), static_cast<uint32_t>(s.error), s.powered};
  };
  auto fill = [&](uint32_t seed) {
    for (size_t row = 0; row < 300; ++row) for (size_t col = 0; col < 25; ++col) {
      seed ^= seed << 13; seed ^= seed >> 17; seed ^= seed << 5;
      frame[row * 50 + col] = frame[row * 50 + col + 25] = static_cast<uint8_t>(seed);
    }
  };
  auto actualSeed = [](uint32_t step) { return (step + (step % 5 == 0 ? 100 : 0)) * 0x9e3779b9u; };
  std::vector<Snapshot> referenceStates;
  std::vector<Command> referenceWire;
  for (bool hints : {false, true}) {
    assert(xuesuPulseLabBegin());
    xuesuPulseLab::Config config;
    config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
    config.activeFrames = 6;
    config.blackBudget = config.whiteBudget = 60;
    config.returnBlackFrames = config.returnWhiteFrames = 6;
    config.scanHz = 200;
    config.spiHz = 10'000'000;
    config.splitWhiteBoost = config.mirroredInput = config.firstWhitePhotoBoost = true;
    assert(xuesuPulseLabConfigure(config));
    trace.clear();
    std::vector<Snapshot> states;
    for (uint32_t step = 1; step <= 24; ++step) {
      fill(actualSeed(step));
      assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
      states.push_back(snapshot());
      const auto before = xuesuPulseLabStatus().drives;
      while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
      busyUntil = clockUs + 10'000;
      xuesuPulseLabPoll();  // Build the completion prediction while GPIO is still busy.
      if (hints) {
        const auto observed = snapshot();
        const auto writes = trace.size();
        fill((step + 1) * 0x9e3779b9u);  // Every fifth actual target deliberately misses.
        assert(xuesuPulseLabPreviewTarget(frame.data(), frame.size()));
        assert(snapshot() == observed && trace.size() == writes);
        assert(!xuesuPulseLabPreviewTarget(frame.data(), frame.size()));  // One candidate per source completion.
      }
      while (xuesuPulseLabStatus().drives == before) pollOnce();
      states.push_back(snapshot());
    }
    settle();  // Starting an unpredicted drain activation invalidates the last candidate.
    states.push_back(snapshot());
    const auto hits = xuesuPulseLabStatus().targetPreviewHits;
    assert(hits == (hints ? 19 : 0));
    xuesuPulseLabStop();
    states.push_back(snapshot());
    if (!hints) {
      referenceStates = states;
      referenceWire = trace;
    } else {
      assert(states == referenceStates && trace.size() == referenceWire.size());
      for (size_t i = 0; i < trace.size(); ++i) {
        assert(trace[i].code == referenceWire[i].code && trace[i].bytes == referenceWire[i].bytes);
        assert(trace[i].spiHz == referenceWire[i].spiHz);
      }
    }
  }
''')

    def test_target_forecast_retarget_stop_fault_stock_and_configuration_invalidate_candidates(self):
        run_driver(r'''
  auto config = [] {
    xuesuPulseLab::Config c;
    c.budgetMode = xuesuPulseLab::BudgetMode::Quality;
    c.activeFrames = 6;
    c.blackBudget = c.whiteBudget = 60;
    c.returnBlackFrames = c.returnWhiteFrames = 6;
    c.scanHz = 200;
    c.spiHz = 10'000'000;
    c.splitWhiteBoost = c.mirroredInput = c.firstWhitePhotoBoost = true;
    return c;
  }();
  for (unsigned action = 0; action < 7; ++action) {
    failure = Failure::None;
    assert(xuesuPulseLabBegin());
    assert(xuesuPulseLabConfigure(config));
    frame.fill(0xff); frame[0] = frame[25] = 0x7f;
    assert(!xuesuPulseLabPreviewTarget(frame.data(), frame.size()));  // Idle is never speculative.
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
    busyUntil = clockUs + 10'000;
    assert(!xuesuPulseLabPreviewTarget(frame.data(), frame.size()));  // No completed forecast yet.
    xuesuPulseLabPoll();
    frame[0] = frame[25] = 0xff;
    assert(xuesuPulseLabPreviewTarget(frame.data(), frame.size()));
    const auto issued = payloads(0x12).size();
    if (action == 0) {
      // Real retarget during BUSY invalidates even when the later target is the predicted one.
      assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    } else if (action == 1) {
      xuesuPulseLabStop();
      assert(payloads(0x12).size() == issued && xuesuPulseLabStatus().targetPreviewHits == 0);
      continue;
    } else if (action == 2) {
      busyUntil = UINT64_MAX;
      while (xuesuPulseLabStatus().active) pollOnce();
      assert(xuesuPulseLabStatus().error == Error::BusyTimeout && xuesuPulseLabStatus().targetPreviewHits == 0);
      assert(xuesuPulseLabStatus().drives == 0 && !xuesuPulseLabStatus().powered);
      continue;
    }
    while (xuesuPulseLabStatus().drives == 0) pollOnce();
    if (action == 3) {
      assert(!xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));  // Pending budget; still discards cache.
    } else if (action == 4) {
      assert(!xuesuPulseLabConfigure(config));  // Retained HV/pending budget; still discards cache.
    } else if (action == 5) {
      frame.back() = 0;
      assert(!xuesuPulseLabSubmit(frame.data(), frame.size()));  // Invalid late-row mirror clears the candidate.
      frame.back() = 0xff;
    } else if (action == 6) {
      pollOnce();  // A further real activation invalidates a forecast for the preceding state.
      while (xuesuPulseLabStatus().drives == 1) pollOnce();
    }
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    assert(xuesuPulseLabStatus().targetPreviewHits == 0);
    xuesuPulseLabStop();
    assert(!xuesuPulseLabPreviewTarget(frame.data(), frame.size()));
  }
''')

    def test_target_forecast_optional_psram_oom_preserves_v15_and_does_not_retry_in_the_loop(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  const auto before = allocations;
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.scanHz = 200;
  config.splitWhiteBoost = config.mirroredInput = config.firstWhitePhotoBoost = true;
  failAllocation = true;  // The required primary session already exists; only the optional block fails.
  assert(xuesuPulseLabConfigure(config));
  failAllocation = false;
  assert(allocations == before + 1 && lastAllocation == 172'500);
  assert(xuesuPulseLabStatus().error == Error::None && xuesuPulseLabStatus().active);
  frame[0] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  busyUntil = clockUs + 10'000;
  xuesuPulseLabPoll();
  frame[0] = frame[25] = 0xff;
  const auto writes = trace.size();
  const auto state = xuesuPulseLabStatus();
  for (unsigned i = 0; i < 100; ++i) assert(!xuesuPulseLabPreviewTarget(frame.data(), frame.size()));
  assert(allocations == before + 1 && trace.size() == writes);
  assert(xuesuPulseLabStatus().remainingFrames == state.remainingFrames && xuesuPulseLabStatus().error == Error::None);
  while (xuesuPulseLabStatus().drives == 0) pollOnce();
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  settle();
  assert(xuesuPulseLabStatus().targetPreviewHits == 0 && !xuesuPulseLabStatus().pendingPixels);
  assert(xuesuPulseLabStatus().firstWhiteDrives == 1 && xuesuPulseLabStatus().firstWhitePixelFrames == 2);
  assert(xuesuPulseLabConfigure(config));
  assert(allocations == before + 1);  // A settled reconfiguration does not turn OOM into a hot-loop allocation retry.
  xuesuPulseLabStop();
''')

    def test_first_white_photo_decodes_every_pixel_and_compact_boundary_into_true_six_eight_ten_scans(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  assert(lastAllocation == 285'000);
  auto* allocation = static_cast<uint8_t*>(lastAllocationPointer);
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.scanHz = 200;
  config.spiHz = 10'000'000;
  config.splitWhiteBoost = config.mirroredInput = config.firstWhitePhotoBoost = true;
  assert(xuesuPulseLabConfigure(config));
  assert(lastAllocation == 172'500);
  std::fill(allocation + 270'000, allocation + 285'000, 0xa5);
  std::array<uint8_t, 15'000> baseline;
  for (size_t row = 0; row < 300; ++row) for (size_t col = 0; col < 25; ++col) {
    const uint8_t value = static_cast<uint8_t>((row * 71 + col * 29) ^ (row >> 2));
    frame[row * 50 + col] = frame[row * 50 + col + 25] = value;
  }
  baseline = frame;
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  for (size_t row = 0; row < 300; ++row) for (size_t col = 0; col < 25; ++col) {
    const uint8_t value = static_cast<uint8_t>((row * 17 + col * 67) ^ (col << 1));
    frame[row * 50 + col] = frame[row * 50 + col + 25] = value;
  }
  const auto initial = xuesuPulseLabStatus();
  trace.clear();
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  const auto old = payloads(0x10), next = payloads(0x13);
  assert(old.size() == 1 && next.size() == 1 && old[0].size() == 15'000 && next[0].size() == 15'000);
  std::array<std::vector<uint8_t>, 5> lut;
  for (unsigned bank = 0; bank < 5; ++bank) {
    const auto writes = payloads(0x20 + bank);
    assert(writes.size() == 1 && writes[0].size() == 42);
    lut[bank] = writes[0];
    assert(lut[bank][0] == 1 && lut[bank][5] == 1 && lut[bank][6] == 1);
    assert((lut[bank][1] & 0x3f) == 6 && (lut[bank][2] & 0x3f) == 2 && (lut[bank][3] & 0x3f) == 2);
    assert(lut[bank][4] == 0);
    for (unsigned i = 7; i < 42; ++i) assert(lut[bank][i] == 0);
  }
  for (unsigned phase = 1; phase <= 3; ++phase) assert((lut[0][phase] & 0xc0) == 0);  // Stock VCOM_DC.
  uint32_t whitePixels = 0, firstPixels = 0, changedPixels = 0;
  constexpr unsigned banks[4] = {4, 2, 3, 1};
  for (size_t byte = 0; byte < frame.size(); ++byte) for (unsigned bit = 0; bit < 8; ++bit) {
    const bool fromWhite = (baseline[byte] >> bit) & 1, toWhite = (frame[byte] >> bit) & 1;
    const bool white = !fromWhite && toWhite, black = fromWhite && !toWhite;
    const bool first = white && byte % 50 >= 25;
    const unsigned oldBit = (old[0][14'999 - byte] >> (7 - bit)) & 1;
    const unsigned newBit = (next[0][14'999 - byte] >> (7 - bit)) & 1;
    const unsigned selector = oldBit * 2 + newBit;
    assert(selector == (white ? (first ? 1 : 0) : (black ? 2 : 3)));
    const unsigned bank = banks[selector];
    unsigned whiteScans = 0, blackScans = 0;
    for (unsigned phase = 1; phase <= 3; ++phase) {
      const unsigned level = lut[bank][phase] & 0xc0, frames = lut[bank][phase] & 0x3f;
      whiteScans += level == 0x80 ? frames : 0;
      blackScans += level == 0x40 ? frames : 0;
    }
    assert(whiteScans == (white ? (first ? 10 : 8) : 0));
    assert(blackScans == (black ? 6 : 0));
    whitePixels += white; firstPixels += first; changedPixels += white || black;
  }
  assert(whitePixels == firstPixels * 2 && firstPixels > 0);
  for (const auto& event : trace) {
    if (event.code != 0x10 && event.code != 0x13) continue;
    assert(event.chunks.size() == 118);
    for (size_t i = 0; i < event.chunks.size(); ++i) {
      assert(event.chunks[i].alignment == 0 && event.chunks[i].bytes == (i == 117 ? 24 : 128));
    }
  }
  assert(xuesuPulseLabStatus().firstWhitePixelFrames == 0);
  while (xuesuPulseLabStatus().drives == initial.drives) pollOnce();
  auto state = xuesuPulseLabStatus();
  assert(state.lastWaveformFrames == 10 && state.lastActiveFrames == 6 && state.totalActiveFrames == 6);
  assert(state.firstWhitePixelFrames == firstPixels * 2 && state.firstWhiteDrives == 1);
  assert(state.boostWhitePixelFrames == whitePixels * 2 && state.remainingFrames == changedPixels * 54);
  trace.clear();
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  const auto ordinaryWhiteLut = payloads(0x24);
  assert(ordinaryWhiteLut.size() == 1 && ordinaryWhiteLut[0][3] == 0 && ordinaryWhiteLut[0][6] == 0);
  while (xuesuPulseLabStatus().drives == initial.drives + 1) pollOnce();
  state = xuesuPulseLabStatus();
  assert(state.lastWaveformFrames == 8 && state.firstWhiteDrives == 1);
  assert(state.firstWhitePixelFrames == firstPixels * 2 && state.boostWhitePixelFrames == whitePixels * 4);
  for (size_t i = 270'000; i < 285'000; ++i) assert(allocation[i] == 0xa5);
  xuesuPulseLabStop();
''')

    def test_first_white_history_uses_successful_polarity_not_target_aba_or_duplicate_white(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.scanHz = 200;
  config.splitWhiteBoost = config.mirroredInput = config.firstWhitePhotoBoost = true;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  frame[0] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  frame[0] = frame[25] = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  pollOnce();
  assert(trace.empty() && xuesuPulseLabStatus().firstWhiteDrives == 0);
  frame[0] = frame[25] = 0x7f;
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  auto completeOne = [&] {
    const auto before = xuesuPulseLabStatus().drives;
    while (xuesuPulseLabStatus().drives == before) pollOnce();
  };
  frame[0] = frame[25] = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  frame[0] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  frame[0] = frame[25] = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  completeOne();
  assert(xuesuPulseLabStatus().firstWhiteDrives == 1 && xuesuPulseLabStatus().lastWaveformFrames == 10);
  frame[0] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  frame[0] = frame[25] = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));  // Repeated white cannot rearm the first-white pulse.
  completeOne();
  assert(xuesuPulseLabStatus().firstWhiteDrives == 1 && xuesuPulseLabStatus().lastWaveformFrames == 8);
  frame[0] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  completeOne();  // Only this real black pulse rearms first-white.
  assert(xuesuPulseLabStatus().lastWaveformFrames == 6);
  frame[0] = frame[25] = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  completeOne();
  assert(xuesuPulseLabStatus().firstWhiteDrives == 2 && xuesuPulseLabStatus().firstWhitePixelFrames == 4);
  assert(xuesuPulseLabStatus().lastWaveformFrames == 10);
  xuesuPulseLabStop();
  assert(xuesuPulseLabBegin());
  assert(xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabStatus().firstWhitePixelFrames == 0 && xuesuPulseLabStatus().firstWhiteDrives == 0);
  xuesuPulseLabStop();
''')

    def test_first_white_failure_and_freeze_do_not_charge_undelivered_extra_or_launch_another_drive(self):
        run_driver(r'''
  for (bool hold : {false, true}) for (auto fault : {Failure::None, Failure::NeverAssert, Failure::StuckBusy}) {
    failure = Failure::None;
    assert(xuesuPulseLabBegin());
    xuesuPulseLab::Config config;
    config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
    config.activeFrames = 6;
    config.blackBudget = config.whiteBudget = 60;
    config.returnBlackFrames = config.returnWhiteFrames = 6;
    config.scanHz = 200;
    config.spiHz = 10'000'000;
    config.holdPower = hold;
    config.splitWhiteBoost = config.mirroredInput = config.firstWhitePhotoBoost = true;
    assert(xuesuPulseLabConfigure(config));
    frame.fill(0xff); frame[0] = frame[25] = 0x7f;
    assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
    const auto initialDrives = xuesuPulseLabStatus().drives;
    frame[0] = frame[25] = 0xff;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    failureCommand = hold ? 0x12 : 0x17;
    failure = fault;
    while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
    const auto commands = payloads(failureCommand).size();
    assert(xuesuPulseLabStatus().firstWhitePixelFrames == 0);
    xuesuPulseLabStop();
    const auto state = xuesuPulseLabStatus();
    assert(payloads(failureCommand).size() == commands && !state.active && !state.powered);
    if (fault == Failure::None) {
      assert(state.drives == initialDrives + 1 && state.lastWaveformFrames == 10);
      assert(state.firstWhiteDrives == 1 && state.firstWhitePixelFrames == 2 && state.boostWhitePixelFrames == 4);
      assert(state.remainingFrames == 108);
    } else {
      assert(state.drives == initialDrives && state.lastWaveformFrames == 0);
      assert(state.firstWhiteDrives == 0 && state.firstWhitePixelFrames == 0 && state.boostWhitePixelFrames == 0);
      assert(state.remainingFrames == 120 && state.phase == Phase::Fault);
    }
  }
''')

    def test_first_white_profile_requires_valid_mirrored_fresh_session(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.firstWhitePhotoBoost = true;
  assert(!xuesuPulseLabConfigure(config) && xuesuPulseLabStatus().error == Error::InvalidConfig);
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.scanHz = 200;
  config.splitWhiteBoost = config.mirroredInput = true;
  assert(xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  config.firstWhitePhotoBoost = false;
  assert(!xuesuPulseLabConfigure(config) && xuesuPulseLabStatus().error == Error::NotReady);
  xuesuPulseLabStop();
''')

    def test_continuous_photo_exceeds_both_caps_and_millis_wrap_without_changing_stock_limits(self):
        run_driver(r'''
  clockUs = (static_cast<uint64_t>(UINT32_MAX) - 1000) * 1000;
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.scanHz = 200;
  config.spiHz = 10'000'000;
  config.splitWhiteBoost = config.mirroredInput = config.continuousPhotoLoop = true;
  config.maxSessionMs = 1;
  config.maxDrives = 1;
  assert(xuesuPulseLabConfigure(config));
  clockUs += 35'000'000;  // Cross the millis wrap, and the ordinary 30-second maximum.
  for (unsigned step = 0; step < 520; ++step) {
    trace.clear();
    frame[0] = frame[25] = step % 2 ? 0xff : 0x7f;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    const auto before = xuesuPulseLabStatus().drives;
    for (unsigned tries = 0; xuesuPulseLabStatus().drives == before; ++tries) {
      assert(tries < 100 && xuesuPulseLabStatus().active);
      pollOnce();
    }
    assert(xuesuPulseLabStatus().error == Error::None);
  }
  auto state = xuesuPulseLabStatus();
  assert(state.drives == 520 && state.totalActiveFrames == 3120 && state.active);
  // elapsedMs is telemetry modulo 2^32, never a continuous-mode control timer.
  clockUs += (static_cast<uint64_t>(UINT32_MAX) + 1) * 1000;
  settle();
  assert(xuesuPulseLabStatus().active && xuesuPulseLabStatus().error == Error::None);
  trace.clear();
  assert(!xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  assert(xuesuPulseLabStatus().error == Error::DriveLimit && trace.empty());
  assert(xuesuPulseLabConfigure(config));
  xuesuPulseLabStop();
  assert(xuesuPulseLabStatus().phase == Phase::Stopped && !xuesuPulseLabStatus().powered);

  // The same photo settings without the explicit flag keep both ordinary caps.
  assert(xuesuPulseLabBegin());
  config.continuousPhotoLoop = false;
  config.maxSessionMs = 30'000;
  assert(xuesuPulseLabConfigure(config));
  frame[0] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().active) pollOnce();
  assert(xuesuPulseLabStatus().error == Error::DriveLimit && xuesuPulseLabStatus().drives == 1);
  assert(xuesuPulseLabBegin());
  config.maxDrives = 512;
  config.maxSessionMs = 1;
  assert(xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  clockUs += 2000;
  pollOnce();
  assert(xuesuPulseLabStatus().error == Error::SessionLimit && !xuesuPulseLabStatus().active);
''')

    def test_continuous_photo_freeze_drains_only_existing_operations_and_keeps_busy_faults(self):
        run_driver(r'''
  auto config = [] {
    xuesuPulseLab::Config c;
    c.budgetMode = xuesuPulseLab::BudgetMode::Quality;
    c.activeFrames = 6;
    c.blackBudget = c.whiteBudget = 60;
    c.returnBlackFrames = c.returnWhiteFrames = 6;
    c.scanHz = 200;
    c.spiHz = 10'000'000;
    c.splitWhiteBoost = c.mirroredInput = c.continuousPhotoLoop = true;
    return c;
  }();
  // Freeze before launch, while PON, while DRF, in the retained-HV idle gap,
  // and while POF. No case may send a new DRF after the stop request.
  for (unsigned checkpoint = 0; checkpoint < 5; ++checkpoint) {
    assert(xuesuPulseLabBegin());
    assert(xuesuPulseLabConfigure(config));
    frame.fill(0xff); frame[0] = frame[25] = 0x7f;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    trace.clear();
    if (checkpoint == 1) {
      pollOnce();
      assert(xuesuPulseLabStatus().phase == Phase::PoweringOn);
    } else if (checkpoint == 2) {
      while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
    } else if (checkpoint == 3) {
      while (xuesuPulseLabStatus().drives != 1) pollOnce();
      assert(xuesuPulseLabStatus().phase == Phase::Idle && xuesuPulseLabStatus().powered);
    } else if (checkpoint == 4) {
      while (xuesuPulseLabStatus().phase != Phase::PoweringOff) pollOnce();
    }
    const auto before = xuesuPulseLabStatus();
    const auto drfBefore = payloads(0x12).size();
    const auto ramBefore = payloads(0x13).size();
    const auto start = clockUs;
    xuesuPulseLabStop();
    const auto after = xuesuPulseLabStatus();
    assert(clockUs - start < 2'200'000);
    assert(payloads(0x12).size() == drfBefore && payloads(0x13).size() == ramBefore);
    assert(after.drives == before.drives + (checkpoint == 2 ? 1 : 0));
    assert(after.phase == Phase::Stopped && !after.active && !after.powered && after.busSpiHz == 4'000'000);
    assert(after.remainingFrames == (checkpoint == 4 ? 0 : (checkpoint >= 2 ? 108 : 120)));
    const auto stoppedWrites = trace.size();
    for (unsigned i = 0; i < 10; ++i) pollOnce();
    assert(trace.size() == stoppedWrites);
  }
  for (auto fault : {Failure::NeverAssert, Failure::StuckBusy}) {
    assert(xuesuPulseLabBegin());
    assert(xuesuPulseLabConfigure(config));
    clockUs += 31'000'000;
    frame.fill(0xff); frame[0] = frame[25] = 0x7f;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    failure = fault;
    failureCommand = 0x12;
    while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
    xuesuPulseLabStop();
    const auto state = xuesuPulseLabStatus();
    assert(state.phase == Phase::Fault && !state.powered && !state.active && state.drives == 0);
    assert(state.remainingFrames == 120 && state.totalActiveFrames == 0);
    assert(state.error == (fault == Failure::NeverAssert ? Error::BusyNotAsserted : Error::BusyTimeout));
    failure = Failure::None;
  }
''')

    def test_continuous_photo_opt_in_is_narrow_and_cannot_change_after_an_accepted_target(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.continuousPhotoLoop = true;
  assert(!xuesuPulseLabConfigure(config) && xuesuPulseLabStatus().error == Error::InvalidConfig);
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.scanHz = 200;
  config.splitWhiteBoost = true;
  assert(!xuesuPulseLabConfigure(config));  // Full engine cannot opt into the local mirrored-photo contract.
  config.mirroredInput = true;
  assert(xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));  // Even a white duplicate closes freshness.
  config.continuousPhotoLoop = false;
  assert(!xuesuPulseLabConfigure(config) && xuesuPulseLabStatus().error == Error::NotReady);
  xuesuPulseLabStop();
  assert(xuesuPulseLabBegin());
  assert(xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  config.continuousPhotoLoop = true;
  assert(!xuesuPulseLabConfigure(config) && xuesuPulseLabStatus().error == Error::NotReady);
  xuesuPulseLabStop();
''')

    def test_long_running_return_totals_accumulate_actual_modular_engine_deltas_in_64_bits(self):
        source = (DRIVER_ROOT / 'src/bringup/Xuesu300PanelDriver.cpp').read_text(encoding='utf-8')
        run_cpp(r'''
#include <XuesuPulseLab.h>
#include <cassert>
#include <cstdint>
#include <initializer_list>
struct FakeCounterSource {
  uint32_t black = 0, white = 0;
  uint32_t pendingPixels() const { return 3; }
  uint32_t pendingFrames() const { return 18; }
  uint32_t returnedBlackPixelFrames() const { return black; }
  uint32_t returnedWhitePixelFrames() const { return white; }
};
struct CounterOwner {
  xuesuPulseLab::Status state;
  FakeCounterSource engine;
  uint32_t lastBlackReturned = 0, lastWhiteReturned = 0;
''' + method(source, 'void syncBudget()') + r'''
};
int main() {
  for (bool mirrored : {false, true}) {
    CounterOwner owner;
    owner.state.config.mirroredInput = mirrored;
    const uint64_t scale = mirrored ? 2 : 1;
    owner.state.returnBlackPixelFrames = (1ull << 32) + 17;
    owner.state.returnWhitePixelFrames = (2ull << 32) + 31;
    owner.lastBlackReturned = UINT32_MAX - 5;
    owner.lastWhiteReturned = UINT32_MAX - 11;
    owner.engine.black = 6; owner.engine.white = 18;
    owner.syncBudget();
    assert(owner.state.pendingPixels == 3 * scale && owner.state.remainingFrames == 18 * scale);
    assert(owner.state.returnBlackPixelFrames == (1ull << 32) + 17 + 12 * scale);
    assert(owner.state.returnWhitePixelFrames == (2ull << 32) + 31 + 30 * scale);
    const auto black = owner.state.returnBlackPixelFrames, white = owner.state.returnWhitePixelFrames;
    owner.syncBudget();  // Repeated Submit/status/stock reset with unchanged engine totals adds nothing.
    assert(owner.state.returnBlackPixelFrames == black && owner.state.returnWhitePixelFrames == white);
    owner.engine.black += 6;
    owner.syncBudget();
    assert(owner.state.returnBlackPixelFrames == black + 6 * scale && owner.state.returnWhitePixelFrames == white);
    owner.state.totalActiveFrames = owner.state.boostWhitePixelFrames = UINT32_MAX;
    owner.state.totalActiveFrames += 6;
    owner.state.boostWhitePixelFrames += 120'000;
    assert(owner.state.totalActiveFrames == (1ull << 32) + 5);
    assert(owner.state.boostWhitePixelFrames == (1ull << 32) + 119'999);
  }
}
''', include_dirs=(DRIVER_ROOT / 'lib/hal',))

    def test_mirrored_input_matches_full_engine_wire_and_physical_metrics_through_inflight_traces(self):
        run_driver(r'''
  using Snapshot = std::array<uint64_t, 15>;
  auto snapshot = [] {
    const auto s = xuesuPulseLabStatus();
    return Snapshot{s.pendingPixels, s.remainingFrames, s.drives, s.totalActiveFrames,
      s.returnBlackPixelFrames, s.returnWhitePixelFrames, s.boostWhitePixelFrames, s.boostWhiteDrives,
      s.submittedGeneration, s.drivenGeneration, s.settledGeneration, s.duplicateSubmissions,
      static_cast<uint32_t>(s.phase), static_cast<uint32_t>(s.error), s.powered};
  };
  auto fillMirrored = [&](uint32_t seed) {
    for (size_t row = 0; row < 300; ++row) {
      for (size_t col = 0; col < 25; ++col) {
        seed ^= seed << 13; seed ^= seed >> 17; seed ^= seed << 5;
        frame[row * 50 + col] = frame[row * 50 + col + 25] = static_cast<uint8_t>(seed);
      }
    }
  };
  std::vector<Command> referenceWire;
  std::vector<Snapshot> referenceStates;
  for (bool mirrored : {false, true}) {
    const auto allocationsBefore = allocations;
    assert(xuesuPulseLabBegin());
    xuesuPulseLab::Config config;
    config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
    config.activeFrames = 6;
    config.blackBudget = config.whiteBudget = 60;
    config.returnBlackFrames = config.returnWhiteFrames = 6;
    config.scanHz = 200;
    config.spiHz = 10'000'000;
    config.splitWhiteBoost = true;
    config.mirroredInput = mirrored;
    assert(xuesuPulseLabConfigure(config));
    assert(allocations == allocationsBefore + 1 && lastAllocation == 285'000);
    auto* allocation = static_cast<uint8_t*>(lastAllocationPointer);
    if (mirrored) std::fill(allocation + 180'000, allocation + 285'000, 0x5a);
    trace.clear();
    std::vector<Snapshot> states;
    for (uint32_t step = 1; step <= 24; ++step) {
      fillMirrored(step * 0x9e3779b9u);
      assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
      states.push_back(snapshot());
      const auto before = xuesuPulseLabStatus().drives;
      while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
      if (step % 3 == 0) {
        fillMirrored((step + 100) * 0x9e3779b9u);
        assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
        if (step % 2 == 0) {
          fillMirrored(step * 0x9e3779b9u);  // In-flight ABA.
          assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
        }
        states.push_back(snapshot());
      }
      while (xuesuPulseLabStatus().drives == before) pollOnce();
      states.push_back(snapshot());
    }
    settle();
    states.push_back(snapshot());
    fillMirrored(0xa5a55a5a);
    assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), false));
    states.push_back(snapshot());
    fillMirrored(0x12345678);
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    settle();
    states.push_back(snapshot());
    if (mirrored) for (size_t i = 180'000; i < 285'000; ++i) assert(allocation[i] == 0x5a);
    xuesuPulseLabStop();
    states.push_back(snapshot());
    if (!mirrored) {
      referenceWire = trace;
      referenceStates = states;
    } else {
      assert(states == referenceStates);
      assert(trace.size() == referenceWire.size());
      for (size_t i = 0; i < trace.size(); ++i) {
        assert(trace[i].code == referenceWire[i].code && trace[i].bytes == referenceWire[i].bytes);
        assert(trace[i].spiHz == referenceWire[i].spiHz);
      }
    }
  }
''')

    def test_mirrored_input_validates_entire_frame_before_budget_or_stock_io_and_requires_fresh_baseline(self):
        run_driver(r'''
  auto config = [] {
    xuesuPulseLab::Config c;
    c.budgetMode = xuesuPulseLab::BudgetMode::Quality;
    c.activeFrames = 6;
    c.blackBudget = c.whiteBudget = 60;
    c.returnBlackFrames = c.returnWhiteFrames = 6;
    c.scanHz = 200;
    c.splitWhiteBoost = c.mirroredInput = true;
    return c;
  }();
  assert(xuesuPulseLabBegin());
  for (unsigned badCase = 0; badCase < 7; ++badCase) {
    auto bad = config;
    switch (badCase) {
      case 0: bad.splitWhiteBoost = false; break;
      case 1: bad.blackBudget = bad.whiteBudget = 30; break;
      case 2: bad.returnBlackFrames = 0; break;
      case 3: bad.returnWhiteFrames = 0; break;
      case 4: bad.returnStartByteInRow = 25; break;
      case 5: bad.activeFrames = 4; break;
      case 6: bad.scanHz = 100; break;
    }
    assert(!xuesuPulseLabConfigure(bad) && xuesuPulseLabStatus().error == Error::InvalidConfig);
  }
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  frame.fill(0);
  frame.back() = 1;  // Last row fails only after all earlier scratch rows were copied.
  uint32_t generation = 999;
  assert(!xuesuPulseLabSubmit(frame.data(), frame.size(), &generation));
  assert(generation == 999 && trace.empty());
  auto state = xuesuPulseLabStatus();
  assert(state.pendingPixels == 0 && state.remainingFrames == 0 && state.submittedGeneration == 0);
  assert(!xuesuPulseLabStockRefresh(frame.data(), frame.size(), true) && trace.empty());
  assert(xuesuPulseLabConfigure(config));  // Rejected targets have not destroyed freshness.
  frame.fill(0xff);
  frame[0] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  const auto before = xuesuPulseLabStatus();
  const auto writes = trace.size();
  frame.back() = 0;
  assert(!xuesuPulseLabSubmit(frame.data(), frame.size()));
  state = xuesuPulseLabStatus();
  assert(state.pendingPixels == before.pendingPixels && state.remainingFrames == before.remainingFrames);
  assert(state.submittedGeneration == before.submittedGeneration && trace.size() == writes);
  frame.back() = 0xff;
  settle();
  assert(xuesuPulseLabConfigure(config));
  auto normal = config; normal.mirroredInput = false;
  assert(!xuesuPulseLabConfigure(normal) && xuesuPulseLabStatus().error == Error::NotReady);
  assert(xuesuPulseLabStatus().config.mirroredInput);
  xuesuPulseLabStop();
  assert(xuesuPulseLabBegin());
  assert(xuesuPulseLabConfigure(normal));
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  settle();
  assert(!xuesuPulseLabConfigure(config) && xuesuPulseLabStatus().error == Error::NotReady);
  xuesuPulseLabStop();
  assert(xuesuPulseLabBegin());
  assert(xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabConfigure(normal));  // Untouched fresh baseline can switch either way.
  assert(xuesuPulseLabConfigure(config));
  xuesuPulseLabStop();
''')

    def test_mirrored_input_stop_failure_and_boost_counters_preserve_physical_scale(self):
        run_driver(r'''
  for (bool hold : {false, true}) {
    for (auto fault : {Failure::None, Failure::NeverAssert, Failure::StuckBusy}) {
      failure = Failure::None;
      assert(xuesuPulseLabBegin());
      xuesuPulseLab::Config config;
      config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
      config.activeFrames = 6;
      config.blackBudget = config.whiteBudget = 60;
      config.returnBlackFrames = config.returnWhiteFrames = 6;
      config.scanHz = 200;
      config.spiHz = 10'000'000;
      config.holdPower = hold;
      config.splitWhiteBoost = config.mirroredInput = true;
      assert(xuesuPulseLabConfigure(config));
      frame.fill(0xff);
      frame[0] = frame[25] = 0x7f;
      assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
      const auto before = xuesuPulseLabStatus();
      frame[0] = frame[25] = 0xff;
      assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
      assert(xuesuPulseLabStatus().pendingPixels == 2 && xuesuPulseLabStatus().remainingFrames == 120);
      failureCommand = hold ? 0x12 : 0x17;
      failure = fault;
      while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
      xuesuPulseLabStop();
      const auto after = xuesuPulseLabStatus();
      assert(!after.active && !after.powered && after.busSpiHz == 4'000'000);
      if (fault == Failure::None) {
        assert(after.drives == before.drives + 1 && after.totalActiveFrames == 6);
        assert(after.pendingPixels == 2 && after.remainingFrames == 108);
        assert(after.boostWhiteDrives == 1 && after.boostWhitePixelFrames == 2);  // Upper only, never x2.
      } else {
        assert(after.drives == before.drives && after.totalActiveFrames == 0);
        assert(after.pendingPixels == 2 && after.remainingFrames == 120);
        assert(after.boostWhiteDrives == 0 && after.boostWhitePixelFrames == 0 && after.phase == Phase::Fault);
      }
    }
  }
''')

    def test_split_white_waveform_decodes_all_wire_pixels_into_six_plus_two_scans(self):
        run_driver(r'''
  for (bool mirrored : {false, true}) {
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.scanHz = 200;
  config.spiHz = 10'000'000;
  config.splitWhiteBoost = true;
  config.mirroredInput = mirrored;
  assert(xuesuPulseLabConfigure(config));
  frame.fill(0xaa);
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  const auto before = xuesuPulseLabStatus();
  trace.clear();
  frame.fill(0x66);  // Every byte has black, white and both unchanged cases.
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  assert(xuesuPulseLabStatus().boostWhiteDrives == 0);
  const auto old = payloads(0x10), next = payloads(0x13);
  assert(old.size() == 1 && next.size() == 1);
  std::array<std::vector<uint8_t>, 5> lut;
  for (unsigned bank = 0; bank < 5; ++bank) {
    const auto writes = payloads(0x20 + bank);
    assert(writes.size() == 1);
    lut[bank] = writes[0];
    assert(lut[bank].size() == 42 && lut[bank][0] == 1 && lut[bank][5] == 1);
    assert((lut[bank][1] & 0x3f) == 6 && (lut[bank][2] & 0x3f) == 2);
    for (unsigned i = 3; i < 42; ++i) if (i != 5) assert(lut[bank][i] == 0);
  }
  assert((lut[0][1] & 0xc0) == 0 && (lut[0][2] & 0xc0) == 0);  // Stock VCOM_DC.
  uint32_t boostedPixels = 0;
  // Independent datasheet (OLD,NEW) -> WW/KW/WK/KK decoder, including the
  // complete 180-degree wire transform and every 25/50-byte native boundary.
  constexpr unsigned bankForSelector[4] = {4, 2, 3, 1};
  for (size_t byte = 0; byte < frame.size(); ++byte) {
    for (unsigned bit = 0; bit < 8; ++bit) {
      const unsigned oldBit = (old[0][frame.size() - 1 - byte] >> (7 - bit)) & 1;
      const unsigned nextBit = (next[0][frame.size() - 1 - byte] >> (7 - bit)) & 1;
      const unsigned bank = bankForSelector[oldBit * 2 + nextBit];
      const bool fromWhite = (0xaa >> bit) & 1, toWhite = (0x66 >> bit) & 1;
      const bool white = !fromWhite && toWhite, black = fromWhite && !toWhite;
      const bool boosted = white && byte % 50 < 25;
      const unsigned firstLevel = white ? 0x80 : (black ? 0x40 : 0);
      assert((lut[bank][1] & 0xc0) == firstLevel);
      assert((lut[bank][2] & 0xc0) == (boosted ? 0x80 : 0));  // Others stock source HOLD.
      assert((oldBit == 0 && nextBit == 0) == boosted);
      boostedPixels += boosted;
    }
  }
  assert(boostedPixels == 15'000);
  for (const auto& event : trace) {
    if (event.code != 0x10 && event.code != 0x13) continue;
    assert(event.chunks.size() == 118 && event.chunks.back().bytes == 24);
    for (size_t i = 0; i < event.chunks.size(); ++i) {
      assert(event.chunks[i].alignment == 0);
      assert(event.chunks[i].bytes == (i == 117 ? 24 : 128));
    }
  }
  while (xuesuPulseLabStatus().drives == before.drives) pollOnce();
  const auto done = xuesuPulseLabStatus();
  assert(done.drives == before.drives + 1 && payloads(0x12).size() == 1);
  assert(done.lastActiveFrames == 6 && done.totalActiveFrames == 6);
  assert(done.boostWhiteDrives == 1 && done.boostWhitePixelFrames == 30'000);
  assert(done.remainingFrames == 60'000 * 54 && done.pendingPixels == 60'000);
  assert(done.returnBlackPixelFrames == 0 && done.returnWhitePixelFrames == 0);
  xuesuPulseLabStop();
  assert(xuesuPulseLabStatus().boostWhitePixelFrames == 30'000);
  }
''')

    def test_split_white_lut_cache_switches_on_actual_white_and_config_and_stock_baseline(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 12;
  config.scanHz = 200;
  config.splitWhiteBoost = true;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  auto send = [&](uint8_t value) {
    frame[24] = value;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    settle();
    assert(!xuesuPulseLabStatus().powered);
  };
  send(0x7f);  // No upper white: one ordinary LUT upload, warm second activation.
  assert(payloads(0x24).size() == 1 && payloads(0x24)[0][1] == 6 && payloads(0x24)[0][2] == 0);
  assert(xuesuPulseLabStatus().boostWhiteDrives == 0);
  send(0xff);
  assert(payloads(0x24).size() == 2 && payloads(0x24)[1][1] == 0x86 && payloads(0x24)[1][2] == 0x82);
  assert(xuesuPulseLabStatus().boostWhiteDrives == 2 && xuesuPulseLabStatus().boostWhitePixelFrames == 4);
  config.splitWhiteBoost = false;
  assert(xuesuPulseLabConfigure(config));
  send(0x7f);
  send(0xff);
  assert(payloads(0x24).size() == 3 && payloads(0x24)[2][1] == 6 && payloads(0x24)[2][2] == 0);
  assert(xuesuPulseLabStatus().boostWhitePixelFrames == 4);
  config.splitWhiteBoost = true;
  assert(xuesuPulseLabConfigure(config));
  send(0x7f);
  send(0xff);
  assert(payloads(0x24).size() == 4 && xuesuPulseLabStatus().boostWhitePixelFrames == 8);
  // Stock refresh invalidates the pulse LUT cache even when the next pulse
  // uses the same six scans and the same boosted-white bank.
  frame[24] = 0x7f;
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), false));
  trace.clear();
  send(0xff);
  assert(payloads(0x24).size() == 1 && payloads(0x24)[0][2] == 0x82);
  assert(xuesuPulseLabStatus().boostWhitePixelFrames == 12);
  xuesuPulseLabStop();
  assert(xuesuPulseLabBegin());
  assert(xuesuPulseLabStatus().boostWhiteDrives == 0 && xuesuPulseLabStatus().boostWhitePixelFrames == 0);
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  send(0x7f);
  assert(payloads(0x24).size() == 1 && payloads(0x24)[0][2] == 0);
  xuesuPulseLabStop();
''')

    def test_split_white_keeps_symmetric_return_six_and_freezes_delivered_direction(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.scanHz = 200;
  config.splitWhiteBoost = true;
  assert(xuesuPulseLabConfigure(config));
  frame[24] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().drives < 1) pollOnce();
  frame[24] = frame[25] = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 24);  // Two pixels: linear6 + return6 each.
  settle();
  auto state = xuesuPulseLabStatus();
  assert(state.drives == 3 && state.totalActiveFrames == 18);
  assert(state.returnWhitePixelFrames == 12 && state.returnBlackPixelFrames == 0);
  assert(state.boostWhiteDrives == 2 && state.boostWhitePixelFrames == 4);
  assert(!state.pendingPixels && !state.powered);
  // Start a real white pulse from black, reverse while BUSY, and complete it.
  // The delivered extension remains white even though the latest target is black.
  frame[24] = frame[25] = 0x7f;
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  const auto previous = xuesuPulseLabStatus();
  frame[24] = frame[25] = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  frame[24] = frame[25] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().drives == previous.drives) pollOnce();
  state = xuesuPulseLabStatus();
  assert(state.remainingFrames == 24 && state.pendingPixels == 2);
  assert(state.boostWhitePixelFrames == previous.boostWhitePixelFrames + 2);
  settle();
  state = xuesuPulseLabStatus();
  assert(state.returnBlackPixelFrames == 12 && state.returnWhitePixelFrames == 12);
  assert(state.boostWhitePixelFrames == 6 && state.boostWhiteDrives == 3);
  assert(!state.pendingPixels && !state.powered && state.error == Error::None);
  xuesuPulseLabStop();
''')

    def test_split_white_stop_and_failed_busy_count_only_successful_physical_extensions(self):
        run_driver(r'''
  for (bool hold : {false, true}) {
    for (auto fault : {Failure::None, Failure::NeverAssert, Failure::StuckBusy}) {
      failure = Failure::None;
      assert(xuesuPulseLabBegin());
      xuesuPulseLab::Config config;
      config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
      config.activeFrames = 6;
      config.blackBudget = config.whiteBudget = 60;
      config.scanHz = 200;
      config.holdPower = hold;
      config.spiHz = 10'000'000;
      config.splitWhiteBoost = true;
      assert(xuesuPulseLabConfigure(config));
      frame.fill(0xff);
      frame[24] = 0x7f;
      assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
      const auto before = xuesuPulseLabStatus();
      frame[24] = 0xff;
      assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
      failureCommand = hold ? 0x12 : 0x17;
      failure = fault;
      while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
      assert(xuesuPulseLabStatus().boostWhitePixelFrames == 0);
      const auto stopStarted = clockUs;
      xuesuPulseLabStop();
      const auto after = xuesuPulseLabStatus();
      assert(clockUs - stopStarted < 3'000'000);
      assert(!after.active && !after.powered && after.busSpiHz == 4'000'000);
      if (fault == Failure::None) {
        assert(after.phase == Phase::Stopped && after.drives == before.drives + 1);
        assert(after.totalActiveFrames == 6 && after.boostWhiteDrives == 1 && after.boostWhitePixelFrames == 2);
        assert(after.remainingFrames == 54);
      } else {
        assert(after.phase == Phase::Fault && after.drives == before.drives);
        assert(after.error == (fault == Failure::NeverAssert ? Error::BusyNotAsserted : Error::BusyTimeout));
        assert(after.totalActiveFrames == 0 && after.boostWhiteDrives == 0 && after.boostWhitePixelFrames == 0);
        assert(after.remainingFrames == 60);
      }
    }
  }
''')

    def test_split_white_rejects_unvalidated_modes_scan_rates_and_batch_lengths(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config valid;
  valid.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  valid.activeFrames = 6;
  valid.blackBudget = valid.whiteBudget = 60;
  valid.scanHz = 200;
  valid.splitWhiteBoost = true;
  assert(xuesuPulseLabConfigure(valid));
  for (auto mode : {xuesuPulseLab::BudgetMode::Legacy, xuesuPulseLab::BudgetMode::History}) {
    auto bad = valid; bad.budgetMode = mode; bad.blackBudget = bad.whiteBudget = 30;
    assert(!xuesuPulseLabConfigure(bad) && xuesuPulseLabStatus().error == Error::InvalidConfig);
  }
  for (uint8_t batch : {1, 2, 3, 4, 5, 8}) {
    auto bad = valid; bad.activeFrames = batch; bad.blackBudget = bad.whiteBudget = batch * 6;
    assert(!xuesuPulseLabConfigure(bad) && xuesuPulseLabStatus().error == Error::InvalidConfig);
  }
  for (uint16_t hz : {50, 65, 100}) {
    auto bad = valid; bad.scanHz = hz;
    assert(!xuesuPulseLabConfigure(bad) && xuesuPulseLabStatus().error == Error::InvalidConfig);
  }
  assert(xuesuPulseLabStatus().config.splitWhiteBoost && xuesuPulseLabStatus().config.activeFrames == 6);
  assert(xuesuPulseLabConfigure(valid));
  xuesuPulseLabStop();
''')

    def test_return_compensation_respects_native_half_and_reports_only_delivered_extra(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  assert(lastAllocation == 285'000 && lastCaps == (MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.returnStartByteInRow = 25;
  config.spiHz = 10'000'000;
  assert(xuesuPulseLabConfigure(config));
  const auto finishOne = [&]() {
    const auto before = xuesuPulseLabStatus().drives;
    for (unsigned tries = 0; xuesuPulseLabStatus().drives == before; ++tries) {
      assert(tries < 1000); pollOnce();
    }
    assert(xuesuPulseLabStatus().phase == Phase::Idle);
  };
  // Native x=192 and x=200 straddle normal Portrait's upper/lower boundary.
  // Repeat in another row to rule out a contiguous half-frame interpretation.
  for (size_t byte : {24u, 25u, 74u, 75u}) frame[byte] = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  finishOne();
  frame.fill(0xff);
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 36);  // Four linear returns plus two extra batches.
  settle();
  auto state = xuesuPulseLabStatus();
  assert(state.drives == 3 && state.returnWhitePixelFrames == 12 && state.returnBlackPixelFrames == 0);
  assert(!state.pendingPixels && !state.powered && state.error == Error::None);

  frame.fill(0);
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  assert(xuesuPulseLabStatus().returnWhitePixelFrames == 12);  // A stock endpoint retains session counters.
  for (size_t byte : {24u, 25u, 74u, 75u}) frame[byte] = 0x80;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  finishOne();
  frame.fill(0);
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  settle();
  state = xuesuPulseLabStatus();
  assert(state.returnBlackPixelFrames == 12 && state.returnWhitePixelFrames == 12);
  assert(!state.pendingPixels && !state.remainingFrames && !state.powered);
  xuesuPulseLabStop();
  state = xuesuPulseLabStatus();
  assert(!state.active && state.returnBlackPixelFrames == 12 && state.returnWhitePixelFrames == 12);
''')

    def test_failed_extra_activation_does_not_consume_return_debt_or_increment_counters(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  assert(xuesuPulseLabConfigure(config));
  const auto finishOne = [&]() {
    const auto before = xuesuPulseLabStatus().drives;
    for (unsigned tries = 0; xuesuPulseLabStatus().drives == before; ++tries) {
      assert(tries < 1000); pollOnce();
    }
  };
  frame.front() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  finishOne();
  frame.front() = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  finishOne();
  assert(xuesuPulseLabStatus().remainingFrames == 6);
  assert(xuesuPulseLabStatus().returnWhitePixelFrames == 0);
  failure = Failure::NeverAssert;
  settle();
  const auto state = xuesuPulseLabStatus();
  assert(state.phase == Phase::Fault && state.error == Error::BusyNotAsserted);
  assert(state.drives == 2 && state.pendingPixels == 1 && state.remainingFrames == 6);
  assert(state.returnBlackPixelFrames == 0 && state.returnWhitePixelFrames == 0 && !state.powered);
''')

    def test_return_configuration_rejects_nonquality_nonbatch_and_invalid_region(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  const auto valid = config;
  for (uint8_t invalid : {1, 5, 7, 8, 255}) {
    config = valid; config.returnBlackFrames = invalid;
    assert(!xuesuPulseLabConfigure(config));
    config = valid; config.returnWhiteFrames = invalid;
    assert(!xuesuPulseLabConfigure(config));
  }
  for (uint16_t invalid : {1, 24, 26, 50, 65535}) {
    config = valid; config.returnStartByteInRow = invalid;
    assert(!xuesuPulseLabConfigure(config));
  }
  for (auto mode : {xuesuPulseLab::BudgetMode::Legacy, xuesuPulseLab::BudgetMode::History}) {
    config = valid; config.budgetMode = mode; config.blackBudget = config.whiteBudget = 30;
    assert(!xuesuPulseLabConfigure(config));
  }
  assert(trace.empty());
  assert(xuesuPulseLabStatus().config.returnBlackFrames == 6 && xuesuPulseLabStatus().config.returnWhiteFrames == 6);
  config = valid; config.returnBlackFrames = 0; config.returnStartByteInRow = 25;
  assert(xuesuPulseLabConfigure(config));
  config.returnWhiteFrames = 0;
  assert(xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabStatus().returnBlackPixelFrames == 0 && xuesuPulseLabStatus().returnWhitePixelFrames == 0);
  xuesuPulseLabStop();
''')

    def test_quality_sixty_frame_full_plane_dose_fits_storage_and_counts_every_six_frame_pulse(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.scanHz = 200;
  config.spiHz = 10'000'000;
  assert(xuesuPulseLabConfigure(config));
  assert(lastAllocation == 285'000);
  const unsigned initialAllocations = allocations;
  trace.clear();
  frame.fill(0);
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  auto state = xuesuPulseLabStatus();
  assert(state.pendingPixels == 120'000 && state.remainingFrames == 7'200'000);
  assert(state.drives == 0 && state.totalActiveFrames == 0);
  for (uint32_t completed = 1; completed <= 10; ++completed) {
    for (unsigned tries = 0; xuesuPulseLabStatus().drives < completed; ++tries) {
      assert(tries < 100);
      pollOnce();
    }
    state = xuesuPulseLabStatus();
    assert(state.drives == completed && state.lastActiveFrames == 6);
    assert(state.totalActiveFrames == completed * 6);
    assert(state.remainingFrames == 7'200'000 - completed * 720'000);
    assert(state.pendingPixels == (completed < 10 ? 120'000u : 0u));
    assert(state.error == Error::None && allocations == initialAllocations);
  }
  settle();
  state = xuesuPulseLabStatus();
  assert(!state.powered && state.phase == Phase::Idle && state.totalActiveFrames == 60);
  assert(state.settledGeneration == state.submittedGeneration);
  assert(payloads(0x12).size() == 10 && payloads(0x10).size() == 10 && payloads(0x13).size() == 10);
  const auto luts = payloads(0x20);
  assert(luts.size() == 1 && (luts[0][1] & 0x3f) == 6);
  for (auto mode : {xuesuPulseLab::BudgetMode::Legacy, xuesuPulseLab::BudgetMode::History}) {
    auto rejected = config;
    rejected.budgetMode = mode;
    assert(!xuesuPulseLabConfigure(rejected));  // The old modes retain their 31-frame ceiling.
    assert(xuesuPulseLabStatus().config.budgetMode == xuesuPulseLab::BudgetMode::Quality);
    assert(xuesuPulseLabStatus().config.blackBudget == 60);
  }
  auto rejected = config;
  rejected.blackBudget = rejected.whiteBudget = 66;
  assert(!xuesuPulseLabConfigure(rejected));  // Even an exact multiple cannot exceed Quality's ceiling.
  assert(xuesuPulseLabConfigure(config));
  xuesuPulseLabStop();
''')

    def test_quality_keeps_six_frame_luts_through_mixed_inflight_aba_and_counts_delivered_scans(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 30;
  config.scanHz = 200;
  config.spiHz = 10'000'000;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  frame.back() = 0x3f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  auto state = xuesuPulseLabStatus();
  assert(state.drives == 0 && state.lastActiveFrames == 0 && state.totalActiveFrames == 0);
  for (uint8_t value : {0x7f, 0x3f, 0x7f}) {
    frame.back() = value;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  }
  clockUs = busyUntil;
  xuesuPulseLabPoll();
  state = xuesuPulseLabStatus();
  assert(state.drives == 1 && state.lastActiveFrames == 6 && state.totalActiveFrames == 6);
  assert(state.pendingPixels == 2 && state.remainingFrames == 30);  // 24 black + 6 white.
  assert(state.firstDriveUs > 0);

  xuesuPulseLabPoll();
  assert(xuesuPulseLabStatus().phase == Phase::Driving);
  assert(payloads(0x10).back().front() == 0xfd && payloads(0x13).back().front() == 0xfe);
  for (uint8_t value : {0xbf, 0x7f, 0xbf}) {
    frame.back() = value;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  }
  clockUs = busyUntil;
  xuesuPulseLabPoll();
  state = xuesuPulseLabStatus();
  assert(state.drives == 2 && state.lastActiveFrames == 6 && state.totalActiveFrames == 12);
  assert(state.pendingPixels == 2 && state.remainingFrames == 42);  // Both in-flight directions opposed the new target.
  assert(state.firstDriveUs == 0);
  settle();
  state = xuesuPulseLabStatus();
  assert(state.drives == 7 && state.lastActiveFrames == 6 && state.totalActiveFrames == 42);
  assert(state.pendingPixels == 0 && state.remainingFrames == 0 && state.firstDriveUs > 0);
  assert(state.settledGeneration == state.submittedGeneration && !state.powered && state.error == Error::None);
  assert(payloads(0x12).size() == 7);
  for (uint8_t bank = 0x20; bank <= 0x24; ++bank) {
    const auto luts = payloads(bank);
    assert(luts.size() == 1 && luts[0].size() == 42);  // The LUT never switches to a one-frame tail.
    assert((luts[0][1] & 0x3f) == 6 && luts[0][0] == 1 && luts[0][5] == 1);
  }
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  state = xuesuPulseLabStatus();
  assert(state.drives == 8 && state.lastActiveFrames == 6 && state.totalActiveFrames == 42);
  xuesuPulseLabStop();
''')

    def test_quality_rejects_unequal_or_nonmultiple_doses_without_changing_valid_configuration(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 30;
  config.scanHz = 200;
  config.spiHz = 10'000'000;
  assert(xuesuPulseLabConfigure(config));
  struct Invalid { uint8_t batch, black, white; };
  trace.clear();
  for (const Invalid invalid : {Invalid{6, 30, 24}, {6, 31, 31}, {6, 5, 5}, {0, 30, 30}, {9, 27, 27}}) {
    auto rejected = config;
    rejected.activeFrames = invalid.batch;
    rejected.blackBudget = invalid.black;
    rejected.whiteBudget = invalid.white;
    assert(!xuesuPulseLabConfigure(rejected));
    const auto state = xuesuPulseLabStatus();
    assert(state.error == Error::InvalidConfig && state.config.budgetMode == xuesuPulseLab::BudgetMode::Quality);
    assert(state.config.activeFrames == 6 && state.config.blackBudget == 30 && state.config.whiteBudget == 30);
    assert(state.busSpiHz == 10'000'000 && trace.empty());
  }
  config.budgetMode = xuesuPulseLab::BudgetMode::History;
  config.blackBudget = config.whiteBudget = 31;
  assert(xuesuPulseLabConfigure(config));  // History retains its nonmultiple, variable-tail behavior.
  config.budgetMode = xuesuPulseLab::BudgetMode::Legacy;
  config.whiteBudget = 29;
  assert(xuesuPulseLabConfigure(config));  // Legacy retains independent black/white doses.
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 1;
  config.blackBudget = config.whiteBudget = 31;
  assert(xuesuPulseLabConfigure(config));  // A valid grain of one remains supported explicitly.
  xuesuPulseLabStop();
''')

    def test_actual_active_frame_counters_include_short_final_pulses(self):
        run_driver(r'''
  for (auto mode : {xuesuPulseLab::BudgetMode::Legacy, xuesuPulseLab::BudgetMode::History}) {
    assert(xuesuPulseLabBegin());
    xuesuPulseLab::Config config;
    config.budgetMode = mode;
    config.activeFrames = 6;
    config.blackBudget = config.whiteBudget = 31;
    assert(xuesuPulseLabConfigure(config));
    trace.clear();
    frame.back() = 0x7f;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    settle();
    const auto state = xuesuPulseLabStatus();
    assert(state.drives == 6 && state.lastActiveFrames == 1 && state.totalActiveFrames == 31);
    assert(state.pendingPixels == 0 && state.remainingFrames == 0);
    const auto luts = payloads(0x20);
    assert(luts.size() == 2 && (luts[0][1] & 0x3f) == 6 && (luts[1][1] & 0x3f) == 1);
    xuesuPulseLabStop();
  }
''')

    def test_quality_stop_counts_the_final_inflight_pulse_but_failed_drives_count_nothing(self):
        run_driver(r'''
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 30;
  assert(xuesuPulseLabBegin());
  assert(xuesuPulseLabConfigure(config));
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  assert(xuesuPulseLabStatus().totalActiveFrames == 0);
  xuesuPulseLabStop();
  auto state = xuesuPulseLabStatus();
  assert(!state.active && !state.powered && state.drives == 1);
  assert(state.lastActiveFrames == 6 && state.totalActiveFrames == 6);
  for (const auto fault : {Failure::NeverAssert, Failure::StuckBusy}) {
    failure = Failure::None;
    assert(xuesuPulseLabBegin());
    assert(xuesuPulseLabConfigure(config));
    failure = fault;
    failureCommand = 0x12;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    settle();
    state = xuesuPulseLabStatus();
    assert(state.phase == Phase::Fault && !state.active && !state.powered);
    assert(state.drives == 0 && state.lastActiveFrames == 0 && state.totalActiveFrames == 0);
    assert(state.remainingFrames == 30);
  }
''')

    def test_history_cancellation_waits_for_inflight_dose_and_returns_only_delivered_frames(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::History;
  config.activeFrames = 2;
  config.blackBudget = config.whiteBudget = 31;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  frame.back() = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  auto state = xuesuPulseLabStatus();
  assert(state.pendingPixels == 0 && state.remainingFrames == 0 && state.drives == 0);
  assert(state.submittedGeneration == 2 && state.settledGeneration == 2);
  xuesuPulseLabPoll();
  assert(trace.empty());  // An entirely unserved excursion needs no physical scan.

  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  frame.back() = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  state = xuesuPulseLabStatus();
  assert(state.phase == Phase::Driving && state.pendingPixels == 0 && state.remainingFrames == 0);
  assert(state.submittedGeneration == 4 && state.settledGeneration != 4);
  clockUs = busyUntil;
  xuesuPulseLabPoll();
  state = xuesuPulseLabStatus();
  assert(state.drives == 1 && state.pendingPixels == 1 && state.remainingFrames == 2);
  assert(state.phase == Phase::Idle && state.powered && state.firstDriveUs == 0);
  assert(state.settledGeneration != 4);  // Pending revived after the opposite in-flight pulse.
  settle();
  state = xuesuPulseLabStatus();
  assert(state.drives == 2 && state.pendingPixels == 0 && state.remainingFrames == 0);
  assert(state.phase == Phase::Idle && !state.powered && state.error == Error::None);
  assert(state.settledGeneration == 4 && state.firstDriveUs > 0);
  assert(payloads(0x10).size() == 2 && payloads(0x13).size() == 2);
  assert(payloads(0x10)[0].front() == 0xff && payloads(0x13)[0].front() == 0xfe);
  assert(payloads(0x10)[1].front() == 0xfe && payloads(0x13)[1].front() == 0xff);
  xuesuPulseLabStop();
''')

    def test_history_first_feedback_counts_help_even_when_total_distance_does_not_fall(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::History;
  config.activeFrames = 2;
  config.blackBudget = config.whiteBudget = 31;
  assert(xuesuPulseLabConfigure(config));
  frame.back() = 0x3f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  frame.back() = 0x7f;  // Pixel 0 still wants black; pixel 1 now wants white.
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  auto state = xuesuPulseLabStatus();
  assert(state.pendingPixels == 1 && state.remainingFrames == 31 && state.firstDriveUs == 0);
  clockUs = busyUntil;
  xuesuPulseLabPoll();
  state = xuesuPulseLabStatus();
  assert(state.drives == 1 && state.pendingPixels == 2 && state.remainingFrames == 31);
  // Two frames helped pixel 0 and two hurt pixel 1. The useful first delivery
  // must be recorded despite the zero net change in total remaining distance.
  assert(state.firstDriveUs > 0 && state.submittedGeneration == 2 && state.drivenGeneration == 1);
  xuesuPulseLabStop();
''')

    def test_history_idle_cancellation_powers_off_held_hv_without_an_extra_drive(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::History;
  config.activeFrames = 2;
  config.blackBudget = config.whiteBudget = 2;
  assert(xuesuPulseLabConfigure(config));
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  frame.back() = 0x3f;  // Pixel 1 was HOLD in the prepared scan and has received nothing.
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  clockUs = busyUntil;
  xuesuPulseLabPoll();
  auto state = xuesuPulseLabStatus();
  assert(state.phase == Phase::Idle && state.powered && state.drives == 1);
  assert(state.pendingPixels == 1 && state.remainingFrames == 2);
  trace.clear();
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  state = xuesuPulseLabStatus();
  assert(state.pendingPixels == 0 && state.settledGeneration == state.submittedGeneration);
  xuesuPulseLabPoll();
  assert(xuesuPulseLabStatus().phase == Phase::PoweringOff);
  assert(payloads(0x02).size() == 1 && payloads(0x12).empty() && payloads(0x17).empty());
  settle();
  state = xuesuPulseLabStatus();
  assert(state.drives == 1 && state.phase == Phase::Idle && !state.powered);
  assert(state.pendingPixels == 0 && state.remainingFrames == 0 && state.error == Error::None);
  xuesuPulseLabStop();
''')

    def test_history_aba_during_power_off_settles_only_when_power_off_completes(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::History;
  config.activeFrames = 2;
  config.blackBudget = config.whiteBudget = 2;
  assert(xuesuPulseLabConfigure(config));
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  clockUs = busyUntil;
  xuesuPulseLabPoll();
  auto state = xuesuPulseLabStatus();
  assert(state.phase == Phase::PoweringOff && state.powered && state.drives == 1);
  assert(state.pendingPixels == 0 && state.submittedGeneration == 1 && state.settledGeneration == 1);
  const uint64_t powerOffEnds = busyUntil;
  trace.clear();

  frame.back() = 0x3f;  // Briefly request a second black pixel while POF is busy.
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().pendingPixels == 1);
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  state = xuesuPulseLabStatus();
  assert(state.phase == Phase::PoweringOff && state.powered && state.pendingPixels == 0);
  assert(state.remainingFrames == 0 && state.submittedGeneration == 3 && state.settledGeneration == 1);
  assert(state.firstDriveUs == 0 && state.settledUs == 0);
  clockUs = powerOffEnds - 100;
  xuesuPulseLabPoll();
  assert(xuesuPulseLabStatus().phase == Phase::PoweringOff);
  assert(xuesuPulseLabStatus().settledGeneration == 1);

  clockUs = powerOffEnds;
  xuesuPulseLabPoll();
  state = xuesuPulseLabStatus();
  assert(state.phase == Phase::Idle && !state.powered && state.error == Error::None);
  assert(state.drives == 1 && state.pendingPixels == 0 && state.remainingFrames == 0);
  assert(state.settledGeneration == 3 && state.settledUs > 0 && state.firstDriveUs == 0);
  xuesuPulseLabPoll();
  assert(trace.empty());  // No extra DRF, PON or POF is needed for this unserved ABA.
  xuesuPulseLabStop();
''')

    def test_history_config_validation_settled_mode_switch_and_nonwhite_stock_reset(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::History;
  config.activeFrames = 8;
  config.blackBudget = 31;
  config.whiteBudget = 30;
  assert(!xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabStatus().error == Error::InvalidConfig);
  assert(xuesuPulseLabStatus().config.budgetMode == xuesuPulseLab::BudgetMode::Legacy);
  config.budgetMode = static_cast<xuesuPulseLab::BudgetMode>(255);
  assert(!xuesuPulseLabConfigure(config));
  assert(xuesuPulseLabStatus().config.budgetMode == xuesuPulseLab::BudgetMode::Legacy);
  config.budgetMode = xuesuPulseLab::BudgetMode::History;
  config.blackBudget = config.whiteBudget = 8;
  assert(xuesuPulseLabConfigure(config));
  frame.back() = 0x7f;
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  frame.back() = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 8);
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 0);  // Stock reset preserved History mode.
  config.blackBudget = config.whiteBudget = 31;
  assert(xuesuPulseLabConfigure(config));  // Endpoint state supports a new equal limit.
  frame.back() = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 31);
  settle();

  config.budgetMode = xuesuPulseLab::BudgetMode::Legacy;
  config.blackBudget = 3;
  config.whiteBudget = 5;
  assert(xuesuPulseLabConfigure(config));
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 3);
  frame.back() = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 5);  // Legacy still fully refills on reversal.
  settle();
  config.budgetMode = xuesuPulseLab::BudgetMode::History;
  assert(!xuesuPulseLabConfigure(config));  // Unequal budgets rejected without changing Legacy state.
  assert(xuesuPulseLabStatus().config.budgetMode == xuesuPulseLab::BudgetMode::Legacy);
  config.blackBudget = config.whiteBudget = 2;
  assert(xuesuPulseLabConfigure(config));
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 2);
  frame.back() = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabStatus().remainingFrames == 0);
  xuesuPulseLabStop();
  assert(xuesuPulseLabBegin());
  assert(xuesuPulseLabStatus().config.budgetMode == xuesuPulseLab::BudgetMode::Legacy);
  xuesuPulseLabStop();
''')

    def test_aligned_pulse_chunks_preserve_every_native_byte_and_stock_rows(self):
        run_driver(r'''
  // This reference deliberately uses a per-bit loop, independent of the driver's LUT.
  const auto onWire = [](const std::array<uint8_t, 15'000>& native) {
    std::vector<uint8_t> expected(native.size());
    for (size_t byte = 0; byte < native.size(); ++byte) {
      const uint8_t input = native[native.size() - 1 - byte];
      for (unsigned bit = 0; bit < 8; ++bit)
        expected[byte] |= ((input >> bit) & 1u) << (7 - bit);
    }
    return expected;
  };
  const auto checkPulseChunks = [&]() {
    unsigned planes = 0;
    for (const auto& event : trace) {
      if (event.code != 0x10 && event.code != 0x13) continue;
      ++planes;
      assert(event.bytes.size() == 15'000 && event.chunks.size() == 118);
      for (size_t chunk = 0; chunk < event.chunks.size(); ++chunk) {
        assert(event.chunks[chunk].bytes == (chunk == 117 ? 24 : 128));
        assert(event.chunks[chunk].alignment == 0);
      }
    }
    assert(planes == 2);
  };
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.blackBudget = config.whiteBudget = 1;
  assert(xuesuPulseLabConfigure(config));
  // Vary both row and column, including non-palindromic bytes across every
  // 50 B native row, 128 B transfer boundary, and the final 24 B tail.
  for (size_t i = 0; i < frame.size(); ++i)
    frame[i] = static_cast<uint8_t>((i * 37u) ^ (i / 50u * 53u) ^ (i >> 7u));
  const auto first = frame;
  trace.clear();
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  settle();
  checkPulseChunks();
  assert(payloads(0x10)[0] == std::vector<uint8_t>(15'000, 0xff));
  assert(payloads(0x13)[0] == onWire(first));
  for (auto& byte : frame) byte = static_cast<uint8_t>(~byte);
  trace.clear();
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  settle();
  checkPulseChunks();
  // Every pixel reverses: both selector planes now carry patterned data.
  assert(payloads(0x10)[0] == onWire(first));
  assert(payloads(0x13)[0] == onWire(frame));
  trace.clear();
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
  assert(payloads(0x13).size() == 1 && payloads(0x13)[0] == onWire(frame));
  unsigned stockPlanes = 0;
  for (const auto& event : trace) {
    if ((event.code != 0x10 && event.code != 0x13) || event.chunks.empty()) continue;
    ++stockPlanes;
    assert(event.chunks.size() == 300);
    for (const auto& chunk : event.chunks) assert(chunk.bytes == 50);
  }
  assert(stockPlanes > 0);  // Stock's uniform old plane can use fillPlane.
  xuesuPulseLabStop();
''')

    def test_spi_allowlist_baseline_reconfiguration_and_native_restore(self):
        run_driver(r'''
  for (const uint32_t hz : {4'000'000u, 8'000'000u, 10'000'000u}) {
    trace.clear();
    assert(xuesuPulseLabBegin());
    assert(bus.spiHz() == 4'000'000 && xuesuPulseLabStatus().busSpiHz == 4'000'000);
    for (const auto& event : trace) assert(event.spiHz == 4'000'000);
    const unsigned baselineResets = resets;
    trace.clear();
    xuesuPulseLab::Config config;
    config.spiHz = hz;
    config.blackBudget = 1;
    assert(xuesuPulseLabConfigure(config));
    assert(bus.spiHz() == hz && xuesuPulseLabStatus().config.spiHz == hz);
    assert(xuesuPulseLabStatus().busSpiHz == hz && resets == baselineResets && trace.empty());
    for (const uint32_t invalid : {0u, 1'000'000u, 12'000'000u, 20'000'000u}) {
      config.spiHz = invalid;
      assert(!xuesuPulseLabConfigure(config));
      assert(bus.spiHz() == hz && xuesuPulseLabStatus().config.spiHz == hz && trace.empty());
    }
    config.spiHz = hz;
    assert(xuesuPulseLabConfigure(config));
    frame.back() = 0x7f;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    config.spiHz = hz == 8'000'000 ? 10'000'000 : 8'000'000;
    assert(!xuesuPulseLabConfigure(config));  // Pending targets also prohibit reconfiguration.
    xuesuPulseLabPoll();
    const size_t beforeBusyConfigure = trace.size();
    assert(!xuesuPulseLabConfigure(config));
    assert(bus.spiHz() == hz && trace.size() == beforeBusyConfigure);
    settle();
    assert(xuesuPulseLabStatus().lastTransferUs == 240'000'000'000ull / hz);
    for (const auto& event : trace) assert(event.spiHz == hz);
    xuesuPulseLabStop();
    assert(bus.spiHz() == 4'000'000 && xuesuPulseLabStatus().busSpiHz == 4'000'000);
    assert(xuesuPulseLabStatus().config.spiHz == hz);
    trace.clear();
    driver.display(bus, frame.data(), nullptr, RefreshMode::Fast, false);
    assert(driver.displayCommitted() && payloads(0x20)[0][0] == 11);
    for (const auto& event : trace) assert(event.spiHz == 4'000'000);
  }
  assert(configuredClocks.back() == 4'000'000);
''')

    def test_spi_restores_before_fault_recovery_and_on_repeated_begin(self):
        run_driver(r'''
  for (const auto fault : {Failure::NeverAssert, Failure::StuckBusy}) {
    failure = Failure::None;
    assert(xuesuPulseLabBegin());
    xuesuPulseLab::Config config;
    config.spiHz = 10'000'000;
    assert(xuesuPulseLabConfigure(config));
    failure = fault;
    frame.back() = 0x7f;
    trace.clear();
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    settle();
    assert(xuesuPulseLabStatus().phase == Phase::Fault && bus.spiHz() == 4'000'000);
    assert(xuesuPulseLabStatus().busSpiHz == 4'000'000 && configuredClocks.back() == 4'000'000);
    assert(trace.back().code == 0x02 && trace.back().spiHz == 4'000'000);
  }
  failure = Failure::None;
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.spiHz = 8'000'000;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  assert(xuesuPulseLabBegin());  // Drains/releases the prior session before its cold baseline.
  for (const auto& event : trace) assert(event.spiHz == 4'000'000);
  assert(bus.spiHz() == 4'000'000 && xuesuPulseLabStatus().config.spiHz == 4'000'000);
  xuesuPulseLabStop();
''')

    def test_phase_timing_excludes_completion_work_from_observed_busy(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.blackBudget = 3;
  assert(xuesuPulseLabConfigure(config));
  // Charge time for clock samples so CPU timing windows are distinguishable
  // from the fake hardware's exact 2 ms BUSY interval, without changing engine code.
  microsSampleCost = 25;
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  auto state = xuesuPulseLabStatus();
  assert(state.lastSubmitUs == 25 && state.totalSubmitUs == 50 && state.duplicateSubmissions == 1);
  xuesuPulseLabPoll();
  state = xuesuPulseLabStatus();
  assert(state.lastPrepareUs == 25 && state.totalPrepareUs == 25);
  assert(state.lastWaveformUs > 400 && state.lastTransferUs == 60'025);
  while (xuesuPulseLabStatus().phase != Phase::Driving) pollOnce();
  const uint64_t driveStarted = activatedAt;
  clockUs = busyUntil;
  xuesuPulseLabPoll();
  state = xuesuPulseLabStatus();
  assert(state.drives == 1 && state.lastCompleteUs == 25 && state.totalCompleteUs == 25);
  // Busy includes the two samples before DRF and the poll-observation sample,
  // but still excludes the later completion bookkeeping window.
  assert(state.lastBusyUs == 2000 + 3 * microsSampleCost);
  assert(state.lastBusyUs == (busyUntil - driveStarted) + 3 * microsSampleCost);
  assert(state.lastTriggerUs == microsSampleCost);
  assert(state.lastBusyPollGapUs == 2000 && state.maxBusyPollGapUs == 2000);
  assert(state.totalBusyUs == state.lastBusyUs && state.lastPowerOnUs >= 2000);
  settle();
  state = xuesuPulseLabStatus();
  assert(state.drives == 3 && state.pendingPixels == 0);
  assert(state.totalPrepareUs == 75 && state.totalCompleteUs == 75);
  assert(state.totalSubmitUs == 50 && state.totalTransferUs == 3 * 60'025);
  assert(state.totalWaveformUs >= 3 * 25 + 420 && state.lastWaveformUs == 25);
  assert(state.totalPowerOnUs == state.lastPowerOnUs && state.lastPowerOnUs >= 2000);
  assert(state.totalPowerOffUs == state.lastPowerOffUs && state.lastPowerOffUs >= 2000);
  assert(state.maxBusyPollGapUs == 2000);  // Later prepare/complete/transfer work never joins a poll gap.
  xuesuPulseLabStop();
''')

    def test_trigger_is_busy_subset_and_poll_gaps_restart_after_each_command(self):
        run_driver(r'''
  for (const bool hold : {true, false}) {
    refreshCommandCostUs = 0;
    assert(xuesuPulseLabBegin());
    xuesuPulseLab::Config config;
    config.holdPower = hold;
    config.blackBudget = 2;
    assert(xuesuPulseLabConfigure(config));
    refreshCommandCostUs = 137;
    frame.back() = 0x7f;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    xuesuPulseLabPoll();
    if (hold) {
      assert(xuesuPulseLabStatus().phase == Phase::PoweringOn);
      assert(xuesuPulseLabStatus().totalTriggerUs == 0);
      clockUs = busyUntil;
      xuesuPulseLabPoll();
    }
    auto state = xuesuPulseLabStatus();
    assert(state.phase == Phase::Driving && state.lastTriggerUs == 137);
    assert(state.totalTriggerUs == 137 && state.lastBusyPollGapUs == 0);
    assert(state.maxBusyPollGapUs == 0);
    const uint64_t firstDriveStarted = activatedAt;
    clockUs = firstDriveStarted + 700;
    xuesuPulseLabPoll();
    assert(xuesuPulseLabStatus().lastBusyPollGapUs == 700);
    clockUs = firstDriveStarted + 3100;
    xuesuPulseLabPoll();
    state = xuesuPulseLabStatus();
    assert(state.drives == 1 && state.phase == Phase::Idle);
    assert(state.lastBusyPollGapUs == 2400 && state.maxBusyPollGapUs == 2400);
    assert(state.lastBusyUs == 3237 && state.totalBusyUs == 3237);
    assert(state.totalTriggerUs == 137);  // A subset, never an extra disjoint phase.
    // A long idle gap plus the next full transfer must not enter a drive's poll gap.
    clockUs += 9000;
    xuesuPulseLabPoll();
    state = xuesuPulseLabStatus();
    assert(state.phase == Phase::Driving && state.totalTriggerUs == 274);
    assert(state.lastBusyPollGapUs == 0 && state.maxBusyPollGapUs == 2400);
    const uint64_t secondDriveStarted = activatedAt;
    clockUs = secondDriveStarted + 1200;
    xuesuPulseLabPoll();
    clockUs = secondDriveStarted + 3000;
    xuesuPulseLabPoll();
    state = xuesuPulseLabStatus();
    assert(state.lastBusyPollGapUs == 1800 && state.maxBusyPollGapUs == 2400);
    assert(state.lastBusyUs == 3137 && state.totalBusyUs == 6374);
    settle();
    state = xuesuPulseLabStatus();
    assert(state.drives == 2 && state.lastBusyPollGapUs == 1800 && state.maxBusyPollGapUs == 2400);
    assert(state.totalTriggerUs == 274);  // Separate POF polls do not change either diagnostic.
    xuesuPulseLabStop();
  }
''')

    def test_reversal_back_to_inflight_direction_records_real_first_feedback(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.blackBudget = config.whiteBudget = 1;
  assert(xuesuPulseLabConfigure(config));
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  xuesuPulseLabPoll();
  frame.back() = 0xff;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  frame.back() = 0x7f;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  settle();
  const auto state = xuesuPulseLabStatus();
  assert(state.drives == 1 && state.drivenGeneration == 1 && state.settledGeneration == 3);
  assert(state.pendingPixels == 0 && state.firstDriveUs > 0 && state.firstDriveUs == state.settledUs);
  xuesuPulseLabStop();
''')

    def test_busy_submission_owns_its_frame_and_only_latest_target_is_uploaded(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.activeFrames = 4;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  frame.back() = 0x7f;  // A: first pixel black.
  uint32_t generation = 0;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size(), &generation) && generation == 1);
  xuesuPulseLabPoll();
  assert(xuesuPulseLabStatus().phase == Phase::PoweringOn);
  const size_t commandsWhileBusy = trace.size();
  const uint64_t beforePoll = clockUs;
  xuesuPulseLabPoll();
  assert(clockUs == beforePoll);  // Poll must not wait through active BUSY.
  frame.back() = 0xbf;  // B is superseded without any panel write.
  assert(xuesuPulseLabSubmit(frame.data(), frame.size(), &generation) && generation == 2);
  frame.back() = 0xdf;  // C: third pixel black.
  assert(xuesuPulseLabSubmit(frame.data(), frame.size(), &generation) && generation == 3);
  assert(xuesuPulseLabSubmit(frame.data(), frame.size(), &generation) && generation == 3);
  assert(trace.size() == commandsWhileBusy);
  frame.fill(0);  // Consumer ownership must not rely on this source pointer.
  settle();
  const auto state = xuesuPulseLabStatus();
  assert(state.drives == 3 && state.duplicateSubmissions == 1);
  assert(state.submittedGeneration == 3 && state.drivenGeneration == 3 && state.settledGeneration == 3);
  assert(state.pendingPixels == 0 && state.remainingFrames == 0);
  const auto old = payloads(0x10), next = payloads(0x13);
  assert(next.size() == 3 && next[0][0] == 0xfe);
  assert(old[1][0] == 0xfc && next[1][0] == 0xfb);
  assert(old[2] == old[1] && next[2] == next[1]);
  xuesuPulseLabStop();
''')

    def test_full_native_planes_waveform_dose_and_stock_reference_recovery(self):
        run_driver(r'''
  assert(xuesuPulseLabBegin());
  assert(lastAllocation == 285'000 && lastCaps == (MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  xuesuPulseLab::Config config;
  config.activeFrames = 8;
  config.blackBudget = 20;
  config.whiteBudget = 7;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  const unsigned sessionAllocations = allocations;
  frame.back() = 0x7f;
  uint32_t generation = 0;
  assert(xuesuPulseLabSubmit(frame.data(), frame.size(), &generation) && generation == 1);
  frame.fill(0xff);  // The caller is allowed to reuse its source immediately.
  settle();
  const auto state = xuesuPulseLabStatus();
  assert(state.active && state.phase == Phase::Idle && state.error == Error::None);
  assert(state.pendingPixels == 0 && state.remainingFrames == 0 && state.drives == 3);
  assert(state.drivenGeneration == 1 && state.settledGeneration == 1);
  assert(state.firstDriveUs > 0 && state.settledUs > state.firstDriveUs);
  assert(state.totalTransferUs == 180'000 && state.totalBusyUs >= 6000);
  assert(allocations == sessionAllocations);
  assert(payloads(0x04).size() == 1 && payloads(0x12).size() == 3 && payloads(0x02).size() == 1);
  assert(payloads(0x17).empty());
  const auto old = payloads(0x10), next = payloads(0x13);
  assert(old.size() == 3 && next.size() == 3);
  for (size_t scan = 0; scan < old.size(); ++scan) {
    assert(old[scan] == std::vector<uint8_t>(15'000, 0xff));
    assert(next[scan].size() == 15'000 && next[scan][0] == 0xfe);
    for (size_t byte = 1; byte < next[scan].size(); ++byte) assert(next[scan][byte] == 0xff);
  }
  // An 8+8+4 dose changes only duration, preserving the factory direction.
  constexpr uint8_t voltages[5]{0, 0, 0x80, 0x40, 0};
  for (uint8_t bank = 0; bank < 5; ++bank) {
    const auto luts = payloads(0x20 + bank);
    assert(luts.size() == 2);
    for (size_t load = 0; load < luts.size(); ++load) {
      assert(luts[load].size() == 42);
      assert(luts[load][0] == 1 && luts[load][5] == 1);
      assert(luts[load][1] == (voltages[bank] | (load ? 4 : 8)));
      for (size_t byte = 2; byte < 42; ++byte) if (byte != 5) assert(luts[load][byte] == 0);
    }
  }
  assert(driver.opticalState() == OpticalState::Unknown && !driver.displayCommitted());
  trace.clear();
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), false));
  assert(payloads(0x20).size() == 1 && payloads(0x20)[0][0] == 11);
  assert(driver.opticalState() == OpticalState::Bw && driver.displayCommitted());
  const auto referenceDrives = xuesuPulseLabStatus().drives;
  trace.clear();
  assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), false));
  assert(trace.empty() && xuesuPulseLabStatus().drives == referenceDrives);
  xuesuPulseLabStop();
  assert(!xuesuPulseLabStatus().active && !xuesuPulseLabStatus().powered);
  assert(driver.opticalState() == OpticalState::Unknown);
''')

    def test_failed_busy_edges_are_bounded_and_do_not_consume_dose(self):
        run_driver(r'''
  for (const auto fault : {Failure::NeverAssert, Failure::StuckBusy}) {
    failure = Failure::None;
    assert(xuesuPulseLabBegin());
    xuesuPulseLab::Config config;
    config.blackBudget = 31;
    assert(xuesuPulseLabConfigure(config));
    trace.clear();
    failure = fault;
    frame.back() = 0x7f;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    const auto started = millis();
    settle();
    const auto state = xuesuPulseLabStatus();
    assert(state.phase == Phase::Fault && !state.active && !state.powered);
    assert(state.error == (fault == Failure::NeverAssert ? Error::BusyNotAsserted : Error::BusyTimeout));
    assert(state.drives == 0 && state.drivenGeneration == 0 && state.settledGeneration == 0);
    assert(state.remainingFrames == 31 && state.pendingPixels == 1);
    assert(millis() - started < 2200);
    assert(driver.opticalState() == OpticalState::Unknown && !driver.displayCommitted());
    const auto commands = trace.size();
    assert(!xuesuPulseLabSubmit(frame.data(), frame.size()));
    assert(xuesuPulseLabStatus().error == state.error);  // Preserve the terminal fault cause.
    xuesuPulseLabStop();
    xuesuPulseLabPoll();
    assert(trace.size() == commands);
  }
  failure = Failure::None;
  trace.clear();
  driver.display(bus, frame.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.displayCommitted() && payloads(0x20)[0][0] == 11);
''')

    def test_white_polarity_auto_power_and_pll_configuration(self):
        run_driver(r'''
  constexpr uint16_t rates[]{50, 65, 100, 200};
  constexpr uint8_t codes[]{0x09, 0x0c, 0x13, 0x1f};
  for (size_t index = 0; index < 4; ++index) {
    assert(xuesuPulseLabBegin());
    frame.fill(0xff);
    frame.back() = 0x7f;
    assert(xuesuPulseLabStockRefresh(frame.data(), frame.size(), true));
    xuesuPulseLab::Config config;
    config.activeFrames = 2;
    config.whiteBudget = 3;
    config.scanHz = rates[index];
    config.holdPower = false;
    assert(xuesuPulseLabConfigure(config));
    trace.clear();
    frame.fill(0xff);
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    settle();
    const auto state = xuesuPulseLabStatus();
    assert(state.pendingPixels == 0 && !state.powered && state.phase == Phase::Idle);
    assert(payloads(0x17).size() == 2 && payloads(0x12).empty() && payloads(0x04).empty());
    for (const auto& data : payloads(0x17)) assert(data == std::vector<uint8_t>{0xa5});
    const auto old = payloads(0x10), next = payloads(0x13);
    assert(old.size() == 2 && old[0][0] == 0xfe && old[1][0] == 0xfe);
    assert(next[0] == std::vector<uint8_t>(15'000, 0xff) && next[1] == next[0]);
    assert(payloads(0x30).size() == 1 && payloads(0x30)[0][0] == codes[index]);
    const auto luts = payloads(0x23);
    assert(luts.size() == 2 && luts[0][1] == 0x42 && luts[1][1] == 0x41);
    xuesuPulseLabStop();
  }
''')

    def test_stop_and_resource_limits_never_start_an_extra_drive(self):
        run_driver(r'''
  for (const bool duringDrive : {false, true}) {
    assert(xuesuPulseLabBegin());
    trace.clear();
    frame.back() = 0x7f;
    assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
    xuesuPulseLabPoll();
    if (duringDrive) {
      delay(2);
      xuesuPulseLabPoll();
      assert(xuesuPulseLabStatus().phase == Phase::Driving);
    }
    const auto started = millis();
    xuesuPulseLabStop();
    const auto state = xuesuPulseLabStatus();
    assert(!state.active && !state.powered && state.phase == Phase::Stopped);
    assert(state.drives == (duringDrive ? 1u : 0u));
    assert(state.remainingFrames == (duringDrive ? 7u : 8u));
    assert(payloads(0x12).size() == (duringDrive ? 1u : 0u));
    assert(millis() - started < 10 && driver.opticalState() == OpticalState::Unknown);
  }
  assert(xuesuPulseLabBegin());
  xuesuPulseLab::Config config;
  config.maxDrives = 1;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  assert(xuesuPulseLabSubmit(frame.data(), frame.size()));
  settle();
  auto state = xuesuPulseLabStatus();
  assert(state.phase == Phase::Fault && state.error == Error::DriveLimit && state.drives == 1);
  assert(payloads(0x12).size() == 1 && !state.active && !state.powered);
  assert(driver.opticalState() == OpticalState::Unknown);
  assert(xuesuPulseLabBegin());
  config = {};
  config.maxSessionMs = 5;
  assert(xuesuPulseLabConfigure(config));
  trace.clear();
  delay(5);
  xuesuPulseLabPoll();
  state = xuesuPulseLabStatus();
  assert(state.error == Error::SessionLimit && !state.active && state.drives == 0);
  assert(trace.empty() && driver.opticalState() == OpticalState::Unknown);
''')

    def test_allocation_baseline_and_invalid_input_fail_without_unsafe_io(self):
        run_driver(r'''
  heapSize = 0;
  assert(!xuesuPulseLabBegin());
  assert(xuesuPulseLabStatus().error == Error::NoMemory && allocations == 0 && trace.empty());
  heapSize = 284'999;  // Includes all return ledgers; never try an undersized/internal fallback.
  assert(!xuesuPulseLabBegin());
  assert(xuesuPulseLabStatus().error == Error::NoMemory && allocations == 0 && trace.empty());
  heapSize = 8 * 1024 * 1024;
  failAllocation = true;
  assert(!xuesuPulseLabBegin());
  assert(xuesuPulseLabStatus().error == Error::NoMemory && allocations == 1 && trace.empty());
  assert(lastCaps == (MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  assert(lastAllocation == 285'000);
  failAllocation = false;
  failureCommand = 0x17;
  failure = Failure::NeverAssert;
  assert(!xuesuPulseLabBegin());
  assert(xuesuPulseLabStatus().error == Error::BaselineFailed && !xuesuPulseLabStatus().active);
  failure = Failure::None;
  assert(xuesuPulseLabBegin());
  trace.clear();
  xuesuPulseLab::Config config;
  for (const auto invalid : {0, 32}) {
    config.blackBudget = static_cast<uint8_t>(invalid);
    assert(!xuesuPulseLabConfigure(config));
    assert(xuesuPulseLabStatus().error == Error::InvalidConfig && trace.empty());
  }
  config = {};
  config.activeFrames = 0;
  assert(!xuesuPulseLabConfigure(config));
  config = {};
  config.scanHz = 51;
  assert(!xuesuPulseLabConfigure(config));
  assert(!xuesuPulseLabSubmit(nullptr, frame.size()));
  assert(!xuesuPulseLabSubmit(frame.data(), frame.size() - 1));
  assert(trace.empty());
  config = {};
  assert(xuesuPulseLabConfigure(config));
  xuesuPulseLabStop();
  assert(xuesuPulseLabStatus().phase == Phase::Stopped);
  trace.clear();
  assert(!xuesuPulseLabSubmit(frame.data(), frame.size()) && trace.empty());
  driver.display(bus, frame.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.displayCommitted() && payloads(0x20)[0][0] == 11);
''')


if __name__ == '__main__':
    unittest.main()
