"""Record the real Snow 3 panel driver and exercise the factory XMPIC raster reader."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_reading_ui_regressions import ROOT, method, run_cpp


class XuesuDisplayTest(unittest.TestCase):
    def test_almanac_absolute_planes_preserve_antialias_and_reversed_text(self):
        gfx = ROOT / 'lib/GfxRenderer'
        source = (gfx / 'GfxRenderer.cpp').read_text(encoding='utf-8')
        header = (gfx / 'GfxRenderer.h').read_text(encoding='utf-8')
        run_cpp(r'''
#include <BitmapHelpers.h>
#include <cassert>
#include <initializer_list>
struct GfxRenderer {
  enum RenderMode { BW, GRAYSCALE_LSB, GRAYSCALE_MSB };
  struct TwoBitPixel { bool draw; bool state; };
  mutable bool ink = false;
  bool grayPlanesAreAbsolute() const { return true; }
  bool antialiasesAbsoluteGrayText() const { return true; }
  void drawPixel(int, int, bool state) const { ink = state; }
''' + method(header, 'static constexpr TwoBitPixel mapTwoBitPixel(') +
            method(header, 'static constexpr TwoBitPixel mapTwoBitGlyphCoverage(') + r'''
};
''' + method(source, 'static void draw2BitGlyphPixel(') + r'''
int main() {
  GfxRenderer renderer;
  for (const bool blackText : {false, true}) {
    for (uint8_t coverage = 0; coverage < 4; ++coverage) {
      renderer.ink = !blackText;
      draw2BitGlyphPixel(renderer, GfxRenderer::GRAYSCALE_LSB, 0, 0, blackText, coverage);
      const int lsb = !renderer.ink;
      renderer.ink = !blackText;
      draw2BitGlyphPixel(renderer, GfxRenderer::GRAYSCALE_MSB, 0, 0, blackText, coverage);
      const int msb = !renderer.ink;
      assert((msb * 2 + lsb) == (blackText ? 3 - coverage : coverage));
    }
  }
}
''', include_dirs=[gfx])

    def run_panel_program(self, body):
        display = ROOT / 'freeink-sdk/libs/display/FreeInkDisplay'
        with TemporaryDirectory(prefix='xuesu-panel-') as directory:
            fake = Path(directory)
            (fake / 'Arduino.h').write_text('''
#pragma once
#include <cstdint>
inline constexpr int LOW = 0, HIGH = 1;
int digitalRead(int);
uint32_t millis();
uint32_t micros();
void delay(uint32_t);
''')
            (fake / 'SPI.h').write_text('struct SPISettings {};\n')
            (fake / 'Logging.h').write_text('''
#define LOG_ERR(...) ((void)0)
inline void recordPanelLog(const char*, const char*, ...) {}
#define LOG_DBG recordPanelLog
''')
            (fake / 'esp_heap_caps.h').write_text('''
#pragma once
#include <cstdlib>
inline constexpr unsigned MALLOC_CAP_SPIRAM = 1, MALLOC_CAP_INTERNAL = 2, MALLOC_CAP_8BIT = 4;
inline size_t heapSize = 8 * 1024 * 1024;
inline size_t heap_caps_get_free_size(unsigned) { return heapSize; }
inline size_t heap_caps_get_largest_free_block(unsigned) { return heapSize; }
inline void* heap_caps_malloc(size_t size, unsigned) { return size <= heapSize ? std::malloc(size) : nullptr; }
inline void* heap_caps_calloc(size_t count, size_t size, unsigned) {
  return count * size <= heapSize ? std::calloc(count, size) : nullptr;
}
''')
            (fake / 'Xuesu300StockLut.generated.h').write_text('''
#include <cstdint>
// Distinct markers to check which generated waveform bank the driver uploads.
inline constexpr uint8_t stockFullLut[5][42]{{11}};
inline constexpr uint8_t stockFastLut[5][42]{{22, 0x14}, {1, 0x14}, {1, 0x94}, {1, 0x54}, {1, 0x14}};
inline constexpr uint8_t stockGrayFirstLut[5][42]{{33}};
inline constexpr uint8_t stockGraySecondLut[5][42]{{44}};
''')
            run_cpp(r'''
#include <PanelDriver.h>
#include <esp_heap_caps.h>
#include "boards/XuesuRefreshProfile.h"
#include <algorithm>
#include <array>
#include <cassert>
#include <vector>

namespace freeink {
PanelDriver& xuesu300PanelDriver();
void useXuesu300DifferentialGray();
void setXuesu300RefreshProfile(XuesuRefreshProfile profile);
void seedXuesu300PanelBaseline(const uint8_t* framebuffer);
bool beginXuesu300PagePrecharge();
void cancelXuesu300PagePrecharge();
}
using namespace freeink;

struct Command { uint8_t code; std::vector<uint8_t> bytes; uint32_t spiHz; bool busy; };
std::vector<Command> trace;
uint32_t now = 0;
uint32_t busyFrom = 0;
uint32_t busyUntil = 0;
uint32_t powerOnLag = 0;
uint32_t powerOnMs = 2;
uint32_t powerOffMs = 2;
bool resetClearsBusy = true;
unsigned resets = 0;
int activations = 0;
int holdBusyAt = 0;
int skipBusyAt = 0;

uint32_t millis() { return now; }
uint32_t micros() { return now * 1000; }
void delay(uint32_t ms) { now += ms; }
int digitalRead(int) { return now >= busyFrom && now < busyUntil ? LOW : HIGH; }

EpdBus::~EpdBus() = default;
void EpdBus::begin(const EpdPins& pins, uint32_t hz, BusyPolarity polarity, int8_t, int8_t) {
  _pins = pins; _spiHz = hz; _busy = polarity;
}
void EpdBus::reset(uint16_t settleMs) { ++resets; now += 30 + settleMs; if (resetClearsBusy) busyUntil = now; }
void activate() {
  ++activations;
  busyFrom = now;
  busyUntil = now + (activations == holdBusyAt ? 20'000 : activations == skipBusyAt ? 0 : 2);
}
void EpdBus::cmd(uint8_t value) {
  trace.push_back({value, {}, _spiHz, digitalRead(0) == LOW});
  if (value == 0x12) activate();
  if (value == 0x04) { busyFrom = now + powerOnLag; busyUntil = busyFrom + powerOnMs; }
  if (value == 0x02) { busyFrom = now; busyUntil = now + powerOffMs; }
}
void EpdBus::data(uint8_t value) {
  trace.back().bytes.push_back(value);
  if (trace.back().code == 0x17) {
    assert(value == 0xa5);
    activate();
  }
}
void EpdBus::data(const uint8_t* data, uint16_t size) {
  trace.back().bytes.insert(trace.back().bytes.end(), data, data + size);
}
void EpdBus::fillPlane(uint8_t code, uint8_t byte, uint16_t rows, uint16_t stride) {
  cmd(code);
  trace.back().bytes.assign(rows * stride, byte);
}
EpdBus::Transaction::Transaction(EpdBus& bus) : _bus(&bus) {}
EpdBus::Transaction::~Transaction() = default;
void EpdBus::Transaction::writeBytes(const uint8_t* bytes, uint16_t size) { _bus->data(bytes, size); }
EpdBus::Transaction EpdBus::beginTxn() { return Transaction(*this); }

std::vector<std::vector<uint8_t>> payloads(uint8_t code) {
  std::vector<std::vector<uint8_t>> result;
  for (const auto& command : trace) if (command.code == code) result.push_back(command.bytes);
  return result;
}

// Decode UC8276C group repeats, paired phase repeats and selector bits in wire
// order. Check the panel's active scan budget without depending on LUT layout.
std::vector<uint8_t> scans(int bank) {
  const auto uploads = payloads(0x20 + bank);
  assert(uploads.size() == 1 && uploads[0].size() == 42);
  const auto& lut = uploads[0];
  std::vector<uint8_t> levels;
  for (size_t group = 0; group < lut.size(); group += 7) {
    for (int repeat = 0; repeat < lut[group]; ++repeat) {
      for (int pair = 0; pair < 2; ++pair) {
        for (int rep = 0; rep < lut[group + 5 + pair]; ++rep) {
          for (int half = 0; half < 2; ++half) {
            const auto phase = lut[group + 1 + 2 * pair + half];
            levels.insert(levels.end(), phase & 63, phase >> 6);
          }
        }
      }
    }
  }
  return levels;
}

int main() {
  auto& driver = xuesu300PanelDriver();
  EpdBus bus;
  bus.begin({}, driver.spiHz(), driver.busyPolarity());
  driver.begin(bus);
''' + body + r'''
}
''', include_dirs=(fake, ROOT / 'include', ROOT / 'lib/Memory'),
                    system_include_dirs=(display / 'include', display / 'src/driver'),
                    defines=('FREEINK_DEVICE_XUESU_300=1', 'BOARD_HAS_PSRAM=1'),
                    extra_sources=(ROOT / 'src/bringup/Xuesu300PanelDriver.cpp',))

    def test_gray_plane_encoding_and_bw_recovery(self):
        self.run_panel_program(r'''
  setXuesu300RefreshProfile(XuesuRefreshProfile::Stock);
  assert(driver.grayscaleCapabilities(GrayscaleMode::Absolute).encoding == GrayscaleEncoding::AbsolutePlanes);
  assert(!driver.grayscaleCapabilities(GrayscaleMode::Overlay).supported());

  std::array<uint8_t, 15'000> white, lsb, msb;
  white.fill(0xff);
  lsb = msb = white;
  // Absolute black, dark, light, white, repeated at the first wire byte.
  lsb.back() = 0xaa;
  msb.back() = 0xcc;
  const auto gray = [&](RefreshMode fallback = RefreshMode::Fast) {
    driver.beginGrayscale(bus, white.data(), GrayscaleMode::Absolute, fallback, false);
    driver.copyGrayscaleLsb(bus, lsb.data());
    driver.copyGrayscaleMsb(bus, msb.data());
    driver.displayGray(bus, white.data(), false, nullptr, true);
  };

  gray();
  assert(driver.displayCommitted() && driver.opticalState() == OpticalState::Gray);
  const auto luts = payloads(0x20);
  const auto old = payloads(0x10);
  const auto next = payloads(0x13);
  assert(luts.size() == 3 && luts[0][0] == 11 && luts[1][0] == 33 && luts[2][0] == 44);
  assert(old.size() == 3 && next.size() == 3);
  assert(old[0] == std::vector<uint8_t>(15'000, 0xff) && next[0] == old[0]);
  assert(old[1].size() == 15'000 && old[1][0] == 0xdd && next[1][0] == 0x11);
  assert(old[2].size() == 15'000 && old[2][0] == 0xbb && old[2] == next[2]);
  assert(old[1][1] == 0xff && next[1].back() == 0xff);

  trace.clear();
  driver.cleanupGrayscaleBuffers(bus, white.data());
  driver.display(bus, white.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.opticalState() == OpticalState::Bw && payloads(0x20)[0][0] == 11);
  trace.clear();
  driver.display(bus, white.data(), nullptr, RefreshMode::Fast, false);
  assert(trace.empty());

  lsb.back() = 0x00;  // no dark pixels, so the second stock pass can be omitted
  gray();
  assert(driver.displayCommitted() && payloads(0x20).size() == 1 && payloads(0x20)[0][0] == 33);
  trace.clear();
  gray(RefreshMode::Full);
  assert(driver.displayCommitted() && payloads(0x20).size() == 2 && payloads(0x20)[0][0] == 11);

  trace.clear();
  heapSize = 0;
  gray();
  assert(driver.displayCommitted() && driver.opticalState() == OpticalState::Bw);
  assert(payloads(0x20).size() == 1 && payloads(0x20)[0][0] == 11);
  heapSize = 8 * 1024 * 1024;
  driver.display(bus, white.data(), nullptr, RefreshMode::Fast, false);
  trace.clear();
  driver.beginGrayscale(bus, white.data(), GrayscaleMode::Absolute, RefreshMode::Fast, false);
  driver.copyGrayscaleLsb(bus, lsb.data());
  driver.cleanupGrayscaleBuffers(bus, nullptr);
  driver.display(bus, white.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.displayCommitted() && trace.empty());

  lsb.back() = 0xaa;
  holdBusyAt = activations + 2;  // timeout on the dark pass
  gray();
  assert(!driver.displayCommitted() && driver.opticalState() == OpticalState::Unknown);
  assert(payloads(0x17).size() == 2 && payloads(0x02).size() == 1);
  trace.clear();
  driver.display(bus, white.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.displayCommitted() && payloads(0x20)[0][0] == 11);
  trace.clear();
  white[0] = 0xfe;
  driver.display(bus, white.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.displayCommitted() && payloads(0x20)[0][0] == 22);

  const auto differential = [&](RefreshMode fallback = RefreshMode::Fast) {
    driver.beginGrayscale(bus, white.data(), GrayscaleMode::Absolute, fallback, false);
    useXuesu300DifferentialGray();
    driver.copyGrayscaleLsb(bus, lsb.data());
    driver.copyGrayscaleMsb(bus, msb.data());
    driver.displayGray(bus, white.data(), false, nullptr, true);
    driver.cleanupGrayscaleBuffers(bus, white.data());
  };
  const auto setLevels = [&](bool previousPage) {
    lsb.fill(0xff);
    msb.fill(0xff);
    for (int pixel = 0; pixel < 16; ++pixel) {
      const int level = previousPage ? pixel / 4 : pixel % 4;
      const auto index = lsb.size() - 1 - pixel / 8;
      const auto bit = static_cast<uint8_t>(1u << (pixel % 8));
      if (!(level & 1)) lsb[index] &= ~bit;
      if (!(level & 2)) msb[index] &= ~bit;
    }
  };

  trace.clear();
  setLevels(true);
  differential();
  assert(driver.displayCommitted() && payloads(0x20).size() == 3 && payloads(0x20)[0][0] == 11);
  trace.clear();
  differential();
  assert(driver.displayCommitted() && trace.empty());

  // Check all sixteen old-to-new pixel transitions in wire order.
  setLevels(false);
  differential();
  assert(driver.displayCommitted());
  const auto diffLuts = payloads(0x20);
  const auto diffOld = payloads(0x10);
  const auto diffNext = payloads(0x13);
  assert(diffLuts.size() == 2 && diffLuts[0][0] == 33 && diffLuts[1][0] == 44);
  for (int pixel = 0; pixel < 16; ++pixel) {
    const int from = pixel / 4, to = pixel % 4;
    constexpr int mainCodes[] = {2, 3, 0, 1};
    const int mainCode = from == to ? 3 : mainCodes[to];
    const int darkCode = from != to && to == 1 ? 0 : 3;
    const int shift = 7 - pixel % 8;
    const int byte = pixel / 8;
    assert(((diffOld[0][byte] >> shift) & 1) == (mainCode >> 1));
    assert(((diffNext[0][byte] >> shift) & 1) == (mainCode & 1));
    assert(((diffOld[1][byte] >> shift) & 1) == (darkCode >> 1));
    assert(((diffNext[1][byte] >> shift) & 1) == (darkCode & 1));
  }
  assert(diffOld[0][2] == 0xff && diffNext[1].back() == 0xff);

  trace.clear();
  differential(RefreshMode::Half);
  assert(driver.displayCommitted() && payloads(0x20).size() == 3 && payloads(0x20)[0][0] == 11);

  trace.clear();
  lsb.fill(0xff);
  msb.fill(0xff);
  differential();
  assert(driver.displayCommitted() && payloads(0x20).size() == 1 && payloads(0x20)[0][0] == 33);

  trace.clear();
  setLevels(true);
  holdBusyAt = activations + 2;
  differential();
  assert(!driver.displayCommitted() && driver.opticalState() == OpticalState::Unknown);
  trace.clear();
  differential();
  assert(driver.displayCommitted() && payloads(0x20).size() == 3 && payloads(0x20)[0][0] == 11);

  trace.clear();
  driver.display(bus, white.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.opticalState() == OpticalState::Bw && payloads(0x20)[0][0] == 11);
''')

    def test_clear_default_waveform_and_warm_bus(self):
        self.run_panel_program(r'''
  // Default profile is Clear (W40/B30 at 200 Hz) with 10 MHz SPI and warm-bus reuse.
  std::array<uint8_t, 15'000> page;
  page.fill(0xff);
  const auto show = [&](RefreshMode mode) {
    trace.clear();
    driver.displayWithContext(bus, page.data(), nullptr, mode, false, RefreshContext::ContinuousReading);
    assert(driver.displayCommitted() && bus.spiHz() == 4'000'000);
  };
  const auto singlePlane = [](int cmd) {
    const auto planes = payloads(cmd);
    assert(planes.size() == 1 && planes[0].size() == 15'000);
    return planes[0];
  };
  const auto checkClear = [&] {
    assert(driver.displayCommitted() && driver.opticalState() == OpticalState::Bw);
    assert(payloads(0x17).size() == 1 && payloads(0x17)[0] == std::vector<uint8_t>{0xa5});
    assert(payloads(0x12).empty() && payloads(0x02).size() == 1);
    assert(payloads(0x30).back() == std::vector<uint8_t>{0x1f});
    assert(payloads(0x50).back() == std::vector<uint8_t>{0xd7});
    assert(scans(0) == std::vector<uint8_t>(40, 0));
    assert(scans(1) == std::vector<uint8_t>(40, 0));
    assert(scans(2) == std::vector<uint8_t>(40, 2));
    assert(scans(4) == std::vector<uint8_t>(40, 0));
    const auto black = scans(3);
    assert(black.size() == 40 && std::count(black.begin(), black.end(), 1) == 30 &&
           std::count(black.begin(), black.end(), 2) == 0);
    for (size_t slot = 0; slot < 5; ++slot) {
      for (size_t i = 0; i < 6; ++i) assert(black[slot * 8 + i] == 1);
      for (size_t i = 6; i < 8; ++i) assert(black[slot * 8 + i] == 0);
    }
    for (const auto& command : trace) {
      if (command.code == 0x10 || command.code == 0x13) {
        assert(command.spiHz == 10'000'000 && command.bytes.size() == 15'000);
      }
    }
  };

  // Unknown optical state first needs a clean baseline. A selected fast turn
  // must settle without a further callback even when the caller is asynchronous.
  show(RefreshMode::Fast);
  assert(payloads(0x20)[0][0] == 11);
  const auto initialResets = resets;
  page[0] = 0x7f;
  page.back() = 0xfe;
  trace.clear();
  assert(!driver.displayStartWithContext(bus, page.data(), nullptr, RefreshMode::Fast, false,
                                         RefreshContext::ContinuousReading));
  checkClear();
  assert(resets == initialResets);
  auto old = singlePlane(0x10), next = singlePlane(0x13);
  assert(old == std::vector<uint8_t>(15'000, 0xff));
  assert(next.front() == 0x7f && next.back() == 0xfe);
  assert(std::all_of(next.begin() + 1, next.end() - 1, [](int p) { return p == 0xff; }));
  trace.clear();
  driver.displayWithContext(bus, page.data(), nullptr, RefreshMode::Fast, false, RefreshContext::ContinuousReading);
  assert(trace.empty() && resets == initialResets);

  // Window refreshes supply the whole current framebuffer. Raw OLD/NEW planes
  // map directly to UC8276C banks: 11 HOLD, 01 W40, 10 B30, 00 HOLD.
  page[0] = 0xbf;
  trace.clear();
  driver.displayWindow(bus, page.data(), nullptr, 0, 0, 8, 1, false);
  checkClear();
  assert(resets == initialResets);
  old = singlePlane(0x10);
  next = singlePlane(0x13);
  assert(old.back() == 0xfe && next.back() == 0xfd);
  assert(old.front() == 0x7f && next.front() == 0x7f);

  // Switching to Stock uses stockFastLut at 4 MHz with hardware reset.
  setXuesu300RefreshProfile(XuesuRefreshProfile::Stock);
  page.back() = 0xff;
  show(RefreshMode::Fast);
  assert(payloads(0x20)[0][0] == 22 && resets > initialResets);
  for (const auto& command : trace) assert(command.spiHz == 4'000'000);

  setXuesu300RefreshProfile(XuesuRefreshProfile::Clear);
  page.back() = 0xfe;
  show(RefreshMode::Half);
  assert(payloads(0x20)[0][0] == 11);
  for (const auto& command : trace) assert(command.spiHz == 4'000'000);
  page.back() = 0xfd;
  holdBusyAt = activations + 1;
  trace.clear();
  driver.displayWithContext(bus, page.data(), nullptr, RefreshMode::Fast, false, RefreshContext::ContinuousReading);
  assert(!driver.displayCommitted() && driver.opticalState() == OpticalState::Unknown && bus.spiHz() == 4'000'000);
  show(RefreshMode::Fast);
  assert(payloads(0x20)[0][0] == 11);
  trace.clear();
  driver.displayWithContext(bus, page.data(), nullptr, RefreshMode::Fast, false, RefreshContext::ContinuousReading);
  assert(trace.empty());
''')

    def test_rapid_promotes_post_stock_turn_then_runs_w28_b20_without_pixel_gate(self):
        self.run_panel_program(r'''
  setXuesu300RefreshProfile(XuesuRefreshProfile::Rapid);
  std::array<uint8_t, 15'000> page;
  page.fill(0xff);
  const auto show = [&](RefreshMode mode) {
    trace.clear();
    driver.displayWithContext(bus, page.data(), nullptr, mode, false, RefreshContext::ContinuousReading);
    assert(driver.displayCommitted() && bus.spiHz() == 4'000'000);
  };
  const auto checkWaveform = [&](bool promotedClear) {
    const size_t n = promotedClear ? 40 : 28;
    assert(scans(0) == std::vector<uint8_t>(n, 0));
    assert(scans(1) == std::vector<uint8_t>(n, 0));
    assert(scans(2) == std::vector<uint8_t>(n, 2));
    assert(scans(4) == std::vector<uint8_t>(n, 0));
    const auto black = scans(3);
    assert(black.size() == n && std::count(black.begin(), black.end(), 2) == 0);
    if (promotedClear) {
      assert(std::count(black.begin(), black.end(), 1) == 30);
    } else {
      assert(std::all_of(black.begin(), black.begin() + 20, [](int s) { return s == 1; }));
      assert(std::all_of(black.begin() + 20, black.end(), [](int s) { return s == 0; }));
    }
    assert(payloads(0x30).back() == std::vector<uint8_t>{0x1f});
    assert(payloads(0x50).back() == std::vector<uint8_t>{0xd7});
    assert(payloads(0x10).size() == 1 && payloads(0x13).size() == 1);
    assert(payloads(0x17).size() == 1 && payloads(0x17)[0] == std::vector<uint8_t>{0xa5});
    assert(payloads(0x12).empty() && payloads(0x02).size() == 1);
    for (const auto& command : trace) {
      if (command.code == 0x10 || command.code == 0x13) {
        assert(command.spiHz == 10'000'000 && command.bytes.size() == 15'000);
      }
    }
  };
  show(RefreshMode::Fast);
  assert(payloads(0x20)[0][0] == 11);
  const auto initialResets = resets;
  // First fast turn immediately after a stock full refresh promotes to Clear (W40/B30).
  page[0] = 0xfe;
  show(RefreshMode::Fast);
  checkWaveform(true);
  assert(resets == initialResets);
  // Subsequent rapid turns run W28/B20 even with a single changed pixel and zero dwell.
  page[0] = 0xff;
  page.back() = 0xfe;
  show(RefreshMode::Fast);
  checkWaveform(false);
  assert(resets == initialResets);
  const auto old = payloads(0x10)[0], next = payloads(0x13)[0];
  assert(old.back() == 0x7f && next.back() == 0xff);
  assert(old.front() == 0xff && next.front() == 0x7f);
  // Identical page skips the bus.
  trace.clear();
  driver.displayWithContext(bus, page.data(), nullptr, RefreshMode::Fast, false, RefreshContext::ContinuousReading);
  assert(trace.empty() && resets == initialResets);
  // A periodic clean page re-arms the single post-stock Clear promotion.
  show(RefreshMode::Half);
  assert(payloads(0x20)[0][0] == 11 && resets > initialResets);
  for (const auto& command : trace) assert(command.spiHz == 4'000'000);
  const auto afterHalfResets = resets;
  page[0] = 0xfc;
  show(RefreshMode::Fast);
  checkWaveform(true);
  assert(resets == afterHalfResets);
  page[0] = 0xff;
  show(RefreshMode::Fast);
  checkWaveform(false);
  assert(resets == afterHalfResets);
''')

    def test_rapid_cold_seed_and_recovery_after_busy_failure(self):
        self.run_panel_program(r'''
  std::array<uint8_t, 15'000> page;
  page.fill(0xff);
  // A retained optical baseline says nothing about the controller registers.
  seedXuesu300PanelBaseline(page.data());
  const auto show = [&] {
    trace.clear();
    driver.display(bus, page.data(), nullptr, RefreshMode::Fast, false);
    assert(bus.spiHz() == 4'000'000);
  };
  auto before = resets;
  page[0] ^= 1;
  show();
  assert(driver.displayCommitted() && resets > before && payloads(0x20)[0][0] != 11);
  // A wake that retains the image still needs to initialize the controller.
  driver.deepSleep(bus);
  before = resets;
  page[1] ^= 2;
  show();
  assert(driver.displayCommitted() && resets > before);
  for (int failure = 0; failure < 2; ++failure) {
    page[1] ^= 4;
    if (failure == 0) skipBusyAt = activations + 1;
    else holdBusyAt = activations + 1;
    show();
    assert(!driver.displayCommitted() && driver.opticalState() == OpticalState::Unknown);
    // Even when asked for precisely the failed frame again, recover with full.
    show();
    assert(driver.displayCommitted() && payloads(0x20)[0][0] == 11);
    show();
    assert(trace.empty());
  }
''')

    def test_precharged_turn_waits_for_power_on_then_drives_exactly_once(self):
        self.run_panel_program(r'''
  std::array<uint8_t, 15'000> page;
  page.fill(0xff);
  assert(!beginXuesu300PagePrecharge() && trace.empty());
  driver.display(bus, page.data(), nullptr, RefreshMode::Full, false);
  assert(driver.displayCommitted());
  const unsigned initialResets = resets;
  powerOnLag = 3;
  powerOnMs = 40;
  for (const auto profile : {XuesuRefreshProfile::Clear, XuesuRefreshProfile::Rapid}) {
    setXuesu300RefreshProfile(profile);
    for (int step = 0; step < 2; ++step) {
      trace.clear();
      assert(beginXuesu300PagePrecharge());
      assert(trace.back().code == 0x04 && trace.back().spiHz == 4'000'000);
      assert(bus.spiHz() == 4'000'000 && digitalRead(0) == LOW);
      assert(payloads(0x10).empty() && payloads(0x13).empty() && payloads(0x12).empty());
      const size_t count = trace.size();
      assert(!beginXuesu300PagePrecharge() && trace.size() == count);
      // An ordinary reader turn can finish rendering before PON releases BUSY,
      // or it can consume the full lead time before handing off the frame.
      delay(step ? 50 : 5);
      std::fill_n(page.begin(), 625, step ? 0xff : 0);
      trace.clear();
      driver.display(bus, page.data(), nullptr, RefreshMode::Fast, false);
      assert(driver.displayCommitted() && driver.opticalState() == OpticalState::Bw);
      assert(bus.spiHz() == 4'000'000 && digitalRead(0) == HIGH && resets == initialResets);
      std::vector<uint8_t> planeAndPower;
      for (const auto& command : trace) {
        assert(!command.busy);
        if (command.code == 0x10 || command.code == 0x13) {
          assert(command.spiHz == 10'000'000 && command.bytes.size() == 15'000);
        }
        if (command.code == 0x10 || command.code == 0x13 || command.code == 0x04 || command.code == 0x12 ||
            command.code == 0x17 || command.code == 0x02) planeAndPower.push_back(command.code);
      }
      assert((planeAndPower == std::vector<uint8_t>{0x10, 0x13, 0x12, 0x02}));
      const bool expectClear = profile == XuesuRefreshProfile::Clear;
      const size_t periods = expectClear ? 40 : 28;
      assert(scans(0) == std::vector<uint8_t>(periods, 0));
      assert(scans(1) == std::vector<uint8_t>(periods, 0));
      assert(scans(2) == std::vector<uint8_t>(periods, 2));
      assert(scans(4) == std::vector<uint8_t>(periods, 0));
      const auto newInk = scans(3);
      assert(newInk.size() == periods && std::count(newInk.begin(), newInk.end(), 1) == (expectClear ? 30 : 20));
      const auto old = payloads(0x10)[0], next = payloads(0x13)[0];
      assert(old.back() == (step ? 0 : 0xff) && next.back() == (step ? 0xff : 0));
      trace.clear();
      cancelXuesu300PagePrecharge();
      assert(trace.empty());
    }
  }
''')

    def test_unused_precharges_power_down_and_preserve_or_recover_baseline(self):
        self.run_panel_program(r'''
  std::array<uint8_t, 15'000> page;
  page.fill(0xff);
  const auto show = [&](RefreshMode mode) { driver.display(bus, page.data(), nullptr, mode, false); };
  const auto warm = [&] {
    setXuesu300RefreshProfile(XuesuRefreshProfile::Rapid);
    show(RefreshMode::Full);
    assert(driver.displayCommitted());
    trace.clear();
    assert(beginXuesu300PagePrecharge());
    trace.clear();
  };
  const auto checkAborted = [&] {
    assert(payloads(0x02).size() == 1 && payloads(0x12).empty() && payloads(0x17).empty());
    assert(bus.spiHz() == 4'000'000 && digitalRead(0) == HIGH);
    for (const auto& command : trace) assert(!command.busy);
    trace.clear();
    cancelXuesu300PagePrecharge();
    assert(trace.empty());
  };
  warm();
  cancelXuesu300PagePrecharge();
  checkAborted();
  warm();
  show(RefreshMode::Fast); // Identical pixels.
  assert(driver.displayCommitted());
  checkAborted();
  warm();
  driver.deepSleep(bus);
  checkAborted();
  assert(!beginXuesu300PagePrecharge());
  warm();
  show(RefreshMode::Half);
  assert(driver.displayCommitted() && trace.front().code == 0x02 && payloads(0x20)[0][0] == 11);
  assert(payloads(0x12).empty() && payloads(0x17).size() == 1);
  for (const auto& command : trace) assert(command.spiHz == 4'000'000 && !command.busy);
  warm();
  setXuesu300RefreshProfile(XuesuRefreshProfile::Stock);
  checkAborted();
  assert(!beginXuesu300PagePrecharge());
  warm();
  driver.beginGrayscale(bus, page.data(), GrayscaleMode::Absolute, RefreshMode::Half, false);
  checkAborted();
  driver.copyGrayscaleLsb(bus, page.data());
  driver.copyGrayscaleMsb(bus, page.data());
  driver.displayGray(bus, page.data(), false, nullptr, true);
  assert(driver.displayCommitted() && driver.opticalState() == OpticalState::Gray);
  driver.cleanupGrayscaleBuffers(bus, page.data());
  trace.clear();
  assert(!beginXuesu300PagePrecharge() && trace.empty());
  warm();
  page[0] ^= 1;
  skipBusyAt = activations + 1;
  show(RefreshMode::Fast);
  assert(!driver.displayCommitted() && driver.opticalState() == OpticalState::Unknown);
  assert(payloads(0x12).size() == 1 && payloads(0x02).size() == 1 && bus.spiHz() == 4'000'000);
  for (const auto& command : trace) assert(!command.busy);
  trace.clear();
  show(RefreshMode::Fast);
  assert(driver.displayCommitted() && payloads(0x20)[0][0] == 11);
  trace.clear();
  powerOnMs = 0;
  assert(!beginXuesu300PagePrecharge() && payloads(0x04).size() == 1 && payloads(0x12).empty());
  assert(payloads(0x02).size() == 1 && bus.spiHz() == 4'000'000);
  trace.clear();
  cancelXuesu300PagePrecharge();
  assert(trace.empty());

  powerOnMs = 2'000;
  warm();
  resetClearsBusy = false;
  page[1] ^= 2;
  auto resetsBefore = resets;
  show(RefreshMode::Fast); // PON asserted but never released before the deadline.
  assert(resets > resetsBefore && !driver.displayCommitted() && driver.opticalState() == OpticalState::Unknown);
  assert(payloads(0x10).empty() && payloads(0x13).empty() && payloads(0x12).empty() && payloads(0x02).empty());
  assert(bus.spiHz() == 4'000'000 && digitalRead(0) == LOW);
  resetClearsBusy = true;
  delay(2'000);
  powerOnMs = 2;
  warm();
  page[1] ^= 4;
  powerOffMs = 2'000;
  resetsBefore = resets;
  show(RefreshMode::Fast); // A completed DRF still needs a confirmed power-down.
  assert(resets > resetsBefore && !driver.displayCommitted() && driver.opticalState() == OpticalState::Unknown);
  assert(payloads(0x12).size() == 1 && payloads(0x02).size() == 2 && bus.spiHz() == 4'000'000);
  for (const auto& command : trace) assert(!command.busy);
  powerOffMs = 2;
  trace.clear();
  show(RefreshMode::Fast);
  assert(driver.displayCommitted() && payloads(0x20)[0][0] == 11);
''')

    def test_accelerated_fast_needs_no_psram_and_recovers_after_gray(self):
        self.run_panel_program(r'''
  // Accelerated Clear/Rapid stream raw OLD/NEW planes without PSRAM history buffers.
  std::array<uint8_t, 15'000> page;
  page.fill(0xff);
  heapSize = 0;
  seedXuesu300PanelBaseline(page.data());
  page[0] = 0x80;
  driver.display(bus, page.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.displayCommitted() && driver.opticalState() == OpticalState::Bw);
  assert(scans(2) == std::vector<uint8_t>(40, 2));
  assert(payloads(0x10)[0].back() == 0xff && payloads(0x13)[0].back() == 0x01);
  trace.clear();
  driver.display(bus, page.data(), nullptr, RefreshMode::Fast, false);
  assert(trace.empty());

  heapSize = 8 * 1024 * 1024;
  trace.clear();
  driver.beginGrayscale(bus, page.data(), GrayscaleMode::Absolute, RefreshMode::Half, false);
  driver.copyGrayscaleLsb(bus, page.data());
  driver.copyGrayscaleMsb(bus, page.data());
  driver.displayGray(bus, page.data(), false, nullptr, true);
  assert(driver.displayCommitted() && driver.opticalState() == OpticalState::Gray);
  assert(payloads(0x20)[0][0] == 11 && payloads(0x20)[1][0] == 33);
  driver.cleanupGrayscaleBuffers(bus, page.data());
  trace.clear();
  driver.display(bus, page.data(), nullptr, RefreshMode::Fast, false);
  assert(driver.displayCommitted() && payloads(0x20).size() == 1 && payloads(0x20)[0][0] == 11);
''')

    def test_xmpic_preview_preserves_factory_bits_and_rejects_bad_sizes(self):
        with TemporaryDirectory(prefix='xuesu-xmpic-') as directory:
            fake = Path(directory)
            (fake / 'Logging.h').write_text('#define LOG_ERR(...) ((void)0)\n')
            (fake / 'HalStorage.h').write_text('''
#pragma once
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <vector>
struct HalFile {
  std::vector<uint8_t>* bytes = nullptr;
  size_t position = 0;
  size_t fileSize64() const { return bytes->size(); }
  int read(void* dst, size_t size) {
    if (position + size > bytes->size()) return 0;
    memcpy(dst, bytes->data() + position, size);
    position += size;
    return static_cast<int>(size);
  }
  size_t write(const void* src, size_t size) {
    const auto* first = static_cast<const uint8_t*>(src);
    bytes->insert(bytes->end(), first, first + size);
    return size;
  }
  bool close() { return true; }
};
struct MockStorage {
  std::vector<uint8_t> source, destination;
  bool openFileForRead(const char*, const char*, HalFile& file) { file.bytes = &source; return true; }
  bool openFileForWrite(const char*, const char*, HalFile& file) { file.bytes = &destination; return true; }
};
extern MockStorage Storage;
''')
            run_cpp(r'''
#include <Bitmap.h>
#include <XuesuXmpic.h>
#include <cassert>
MockStorage Storage;
int main() {
  Storage.source.resize(15'199);
  assert(!xuesu_xmpic::writeBmpPreview("source", "preview") && Storage.destination.empty());
  Storage.source.resize(15'201);
  assert(!xuesu_xmpic::writeBmpPreview("source", "preview") && Storage.destination.empty());
  Storage.source.resize(15'200);
  Storage.source[0] = 0x80;
  Storage.source[37] = 0x10;
  Storage.source[38] = 0x40;
  Storage.source.back() = 0x20;
  assert(xuesu_xmpic::writeBmpPreview("source", "preview"));
  BmpHeader header{};
  memcpy(&header, Storage.destination.data(), sizeof(header));
  assert(header.fileHeader.bfType == 0x4d42 && header.fileHeader.bfSize == sizeof(header) + 16'000);
  assert(header.infoHeader.biWidth == 300 && header.infoHeader.biHeight == -400 && header.infoHeader.biBitCount == 1);
  assert(header.colors[0].rgbRed == 255 && header.colors[1].rgbRed == 0);
  const auto* raster = Storage.destination.data() + sizeof(header);
  assert(raster[0] == 0x80 && raster[37] == 0x10 && raster[38] == 0 && raster[39] == 0 && raster[40] == 0x40);
  assert(raster[399 * 40 + 37] == 0x20);
}
''', include_dirs=(fake, ROOT / 'lib/GfxRenderer', ROOT / 'src/util'), defines=('FREEINK_DEVICE_XUESU_300=1',),
                    extra_sources=(ROOT / 'src/util/XuesuXmpic.cpp', ROOT / 'lib/GfxRenderer/BitmapHelpers.cpp'))


if __name__ == '__main__':
    unittest.main()
