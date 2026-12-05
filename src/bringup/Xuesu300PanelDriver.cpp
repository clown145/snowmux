#if FREEINK_DEVICE_XUESU_300

#include <Logging.h>
#include <Memory.h>
#include <PanelDriver.h>
#include <Xuesu300StockLut.generated.h>

#include <algorithm>
#include <array>
#include <cstring>

#include "XuesuFastPage.h"
#include "boards/Xuesu300Board.h"
#include "boards/XuesuRefreshProfile.h"

#if CROSSMUX_XUESU_PULSE_LAB
#include <XuesuPulseLab.h>

#include "XuesuDoseChart.h"
#include "XuesuPulseEngine.h"
#endif

namespace freeink {
namespace {

constexpr uint16_t kWidthBytes = xuesu300::panelWidth / 8;
constexpr uint16_t kHeight = xuesu300::panelHeight;
constexpr size_t kPlaneBytes = kWidthBytes * kHeight;
using PageWaveform = std::array<std::array<uint8_t, 42>, 5>;
constexpr uint8_t kPagePll200Hz = 0x1f;
enum class GrayPass { Main, DarkAdjustment };
enum class GrayUpdate { Absolute, Differential };

// One UC8276C activation settles a stationary target through all five v22
// slots. The third group repeats three times. The frame counts are common to
// every bank, including VCOM; only the voltage selections differ.
constexpr PageWaveform makeFastPageWaveform(bool extended) {
  PageWaveform lut{};
  for (size_t bank = 0; bank < lut.size(); ++bank) {
    const bool turnsWhite = bank == 2 || bank == 4;
    const uint8_t hold = stockFastLut[bank == 0 ? 0 : 1][1] & 0xc0;
    const uint8_t drive = stockFastLut[turnsWhite ? 2 : bank][1] & 0xc0;
    for (size_t group = 0; group < 3; ++group) {
      uint8_t* slot = lut[bank].data() + group * 7;
      // The eligible (01) bank gets its second W8 early, then skips slot 2.
      const bool repay = extended && bank == 2 && group == 1;
      slot[0] = group == 2 ? 3 : 1;
      slot[1] = (repay ? hold : drive) | 6;
      slot[2] = (turnsWhite && !repay ? drive : hold) | 2;
      slot[5] = 1;
      if (extended && group == 0) {
        slot[3] = (bank == 2 ? drive : hold) | 8;
        slot[6] = 1;
      }
    }
  }
  return lut;
}

constexpr auto kFastPageWaveform = makeFastPageWaveform(false);
constexpr auto kExtendedPageWaveform = makeFastPageWaveform(true);

enum class RapidDose { Reading8, Standard12, Extended16 };

// The longest transition sets each group's duration. Ordinary returns get W8.
// Use all eight scans for black on a short text page, or B12 when the group
// has room. Only a history-qualified return takes the full W16.
constexpr PageWaveform makeRapidPageWaveform(RapidDose dose) {
  PageWaveform lut{};
  for (size_t bank = 0; bank < lut.size(); ++bank) {
    const uint8_t hold = stockFastLut[bank == 0 ? 0 : 1][1] & 0xc0;
    const uint8_t drive = stockFastLut[bank == 4 ? 2 : bank][1] & 0xc0;
    auto& group = lut[bank];
    group[0] = group[5] = 1;
    group[1] = drive | 8;
    if (dose != RapidDose::Reading8) {
      const bool keepDriving = bank == 3 || (dose == RapidDose::Extended16 && bank == 2);
      group[2] = (keepDriving ? drive : hold) | 4;
    }
    if (dose == RapidDose::Extended16) {
      group[3] = (bank == 2 ? drive : hold) | 4;
      group[6] = 1;
    }
  }
  return lut;
}

constexpr auto kReadingPageWaveform = makeRapidPageWaveform(RapidDose::Reading8);
constexpr auto kRapidPageWaveform = makeRapidPageWaveform(RapidDose::Standard12);
constexpr auto kRapidExtendedPageWaveform = makeRapidPageWaveform(RapidDose::Extended16);

uint8_t changedGrayPixels(const uint8_t* previous, size_t index, uint8_t low, uint8_t high) {
  if (!previous) return ~(low & high);  // Compare against the white page established by the clean refresh.
  return (low ^ previous[index]) | (high ^ previous[kPlaneBytes + index]);
}

constexpr uint8_t reverseBits(uint8_t value) {
  value = ((value & 0x55) << 1) | ((value & 0xaa) >> 1);
  value = ((value & 0x33) << 2) | ((value & 0xcc) >> 2);
  return (value << 4) | (value >> 4);
}

constexpr auto kReversedBytes = [] {
  std::array<uint8_t, 256> table{};
  for (size_t n = 0; n < table.size(); ++n) table[n] = reverseBits(static_cast<uint8_t>(n));
  return table;
}();

template <size_t chunkBytes = 128, typename Source>
void writeComputedPlane(EpdBus& bus, uint8_t command, Source sourceByte) {
  // The panel's native portrait direction is opposite the renderer's default.
  // Fast transfers can cross row boundaries. Pad the stock 50-byte row so
  // Arduino SPI can read its last word; send only the requested bytes.
  bus.cmd(command);
  auto transaction = bus.beginTxn();
  constexpr size_t padded = (chunkBytes + 3) / 4 * 4;
  alignas(uint32_t) std::array<uint8_t, padded> chunk{};
  for (size_t remaining = kPlaneBytes; remaining;) {
    const size_t length = std::min(remaining, chunkBytes);
    for (size_t i = 0; i < length; ++i) chunk[i] = kReversedBytes[sourceByte(remaining - 1 - i)];
    transaction.writeBytes(chunk.data(), length);
    remaining -= length;
  }
}

void writePlane(EpdBus& bus, uint8_t command, const uint8_t* buffer) {
  writeComputedPlane<kWidthBytes>(bus, command, [buffer](size_t i) { return buffer[i]; });
}

bool waitPanel(EpdBus& bus, bool busy, uint32_t timeoutMs) {
  const uint32_t start = millis();
  while (bus.isBusy() != busy) {
    if (millis() - start >= timeoutMs) return false;
    delay(1);
  }
  return true;
}

void writePanelRegisters(EpdBus& bus, uint8_t pllOverride) {
  for (const auto& write : xuesu300::observedPanelInit) {
    bus.cmd(write.command);
    if (write.command == 0x30 && pllOverride) {
      bus.data(pllOverride);
    } else {
      bus.data(write.data, write.length);
    }
  }
}

template <typename Lut>
void writePanelLut(EpdBus& bus, const Lut& lut) {
  for (uint8_t i = 0; i < 5; ++i) {
    bus.cmd(0x20 + i);
    bus.data(&lut[i][0], sizeof(lut[i]));
  }
}

template <typename Lut>
bool preparePanel(EpdBus& bus, const Lut& lut, uint8_t pllOverride = 0, bool reset = true) {
  if (reset) bus.reset(40);
  if (!waitPanel(bus, false, 300)) {
    LOG_ERR("UC8276C", "Panel busy after reset");
    return false;
  }
  writePanelRegisters(bus, pllOverride);
  writePanelLut(bus, lut);
  return true;
}

// EpdBus::begin updates SPISettings without resetting the panel. This board
// has no switched display rail, co-resident chip-select, or MISO connection.
void setPanelSpiHz(EpdBus& bus, uint32_t hz) {
  if (bus.spiHz() == hz) return;
  const EpdPins pins = bus.pins();
  bus.begin(pins, hz, bus.busyPolarity(), xuesu300::panelPins.miso);
}

// A failed PON or DRF may leave the booster on. Reset releases the outputs;
// the UC accepts an explicit POF only if BUSY has returned to idle.
void resetAfterFault(EpdBus& bus, bool explicitlyPowered) {
  bus.reset(40);
  if (!explicitlyPowered || bus.isBusy()) return;
  bus.cmd(0x02);
  delay(5);
  if (!waitPanel(bus, false, 100)) bus.reset(40);
}

bool powerDownPanel(EpdBus& bus, bool explicitlyPowered) {
  bus.cmd(0x02);
  delay(2);
  if (waitPanel(bus, false, 1000)) return true;
  LOG_ERR("UC8276C", "Panel power-off timed out");
  resetAfterFault(bus, explicitlyPowered);
  return false;
}

bool activatePanel(EpdBus& bus, const char* kind, bool alreadyPowered = false) {
  bus.cmd(0x50);
  bus.data(0xd7);
  const uint32_t start = millis();
  if (alreadyPowered) {
    bus.cmd(0x12);
  } else {
    bus.cmd(0x17);
    bus.data(0xa5);
  }
  if (!waitPanel(bus, true, 300) || !waitPanel(bus, false, xuesu300::panelBusyTimeoutMs)) {
    LOG_ERR("UC8276C", "%s refresh timed out", kind);
    resetAfterFault(bus, alreadyPowered);
    return false;
  }
  if (!powerDownPanel(bus, alreadyPowered)) return false;
  LOG_DBG("UC8276C", "Refresh %s in %lu ms", kind, static_cast<unsigned long>(millis() - start));
  return true;
}

#if CROSSMUX_XUESU_PULSE_LAB
constexpr auto kPulseBitCounts = [] {
  std::array<uint8_t, 256> table{};
  for (size_t value = 1; value < table.size(); ++value) table[value] = table[value >> 1] + (value & 1);
  return table;
}();
constexpr uint8_t kSplitWhiteFrames = 2;

void writePulsePlane(EpdBus& bus, uint8_t command, const uint8_t* buffer) {
  // One reusable 128-byte stack block replaces row-sized writes without a heap
  // allocation or full-plane copy. Reverse the entire byte stream and each byte
  // exactly as writePlane does, allowing chunks to cross the 50-byte row boundary.
  // Pinned Arduino SPI reads 32-bit words: align the block and require a word-sized
  // tail (15,000 bytes leaves 24 bytes after the full 128-byte chunks).
  alignas(uint32_t) std::array<uint8_t, 128> chunk;
  static_assert(kPlaneBytes % sizeof(uint32_t) == 0);
  bus.cmd(command);
  auto transaction = bus.beginTxn();
  for (size_t remaining = kPlaneBytes; remaining != 0;) {
    const auto length = static_cast<uint16_t>(std::min(remaining, chunk.size()));
    // Both full blocks and the final 24 bytes are multiples of four. Grouping
    // these byte-safe lookups shares the source index and reduces loop overhead;
    // the wire order remains identical, including across native row boundaries.
    for (size_t i = 0; i < length; i += 4) {
      const uint8_t* source = buffer + remaining - i - 4;
      chunk[i] = kReversedBytes[source[3]];
      chunk[i + 1] = kReversedBytes[source[2]];
      chunk[i + 2] = kReversedBytes[source[1]];
      chunk[i + 3] = kReversedBytes[source[0]];
    }
    transaction.writeBytes(chunk.data(), length);
    remaining -= length;
  }
}

uint32_t writeBoostedWhitePlane(EpdBus& bus, const uint8_t* oldPlane, const uint8_t* newPlane) {
  // Keep the engine's OLD/NEW selectors immutable: its 01 remains white. Only
  // the wire NEW plane maps selected white to 00 (LUTKK) in native columns
  // 0..199. This is the upper half in normal Portrait, before wire rotation.
  // A second aligned 128-byte stack block is used sequentially, never alongside
  // writePulsePlane's block. No framebuffer copy or additional PSRAM is needed.
  alignas(uint32_t) std::array<uint8_t, 128> chunk;
  uint32_t whitePixels = 0;
  size_t remaining = kPlaneBytes;
  uint16_t columnRemaining = kWidthBytes;
  bus.cmd(0x13);
  auto transaction = bus.beginTxn();
  while (remaining) {
    const auto length = static_cast<uint16_t>(std::min(remaining, chunk.size()));
    size_t output = 0;
    while (output < length) {
      const bool nativeRightHalf = columnRemaining > kWidthBytes / 2;
      const bool boostedHalf = !nativeRightHalf;
      const size_t span =
          std::min<size_t>(length - output, nativeRightHalf ? columnRemaining - kWidthBytes / 2 : columnRemaining);
      // Traversal boundaries are independent of which half receives the pulse:
      // every span remains positive, including exactly at the 25-byte boundary.
      for (size_t i = 0; i < span; ++i) {
        const size_t source = remaining - output - 1;
        const uint8_t next = newPlane[source];
        if (boostedHalf) {
          const uint8_t old = oldPlane[source];
          whitePixels += kPulseBitCounts[static_cast<uint8_t>(next & ~old)];
          chunk[output++] = kReversedBytes[next & old];
        } else {
          chunk[output++] = kReversedBytes[next];
        }
      }
      columnRemaining -= span;
      if (!columnRemaining) columnRemaining = kWidthBytes;
    }
    transaction.writeBytes(chunk.data(), length);
    remaining -= length;
  }
  return whitePixels;
}

struct PhotoWhiteCounts {
  uint32_t white = 0;
  uint32_t firstWhite = 0;
};

struct PhotoWireCursor {
  size_t sourceRemaining = kPlaneBytes / 2;
  uint16_t columnRemaining = kWidthBytes;
};

template <bool NewPlane, bool PredictLastBlack = false>
PhotoWhiteCounts encodePhotoChunk(uint8_t* output, size_t length, const uint8_t* oldPlane, const uint8_t* newPlane,
                                  const uint8_t* lastBlack, const uint8_t* currentOld, const uint8_t* currentNew,
                                  PhotoWireCursor& cursor) {
  PhotoWhiteCounts counts;
  size_t written = 0;
  while (written < length) {
    const bool lowerHalf = cursor.columnRemaining > kWidthBytes / 2;
    const size_t span = std::min<size_t>(length - written,
                                         lowerHalf ? cursor.columnRemaining - kWidthBytes / 2 : cursor.columnRemaining);
    size_t copied = 0;
    if constexpr (!NewPlane) {
      // Keep the byte-safe four-byte lookup optimization on OLD. The cursor
      // carries half-row boundaries across both live and prepared chunks.
      for (; copied + 4 <= span; copied += 4) {
        output[written++] = kReversedBytes[oldPlane[--cursor.sourceRemaining]];
        output[written++] = kReversedBytes[oldPlane[--cursor.sourceRemaining]];
        output[written++] = kReversedBytes[oldPlane[--cursor.sourceRemaining]];
        output[written++] = kReversedBytes[oldPlane[--cursor.sourceRemaining]];
      }
    }
    for (; copied < span; ++copied) {
      const size_t source = --cursor.sourceRemaining;
      const uint8_t old = oldPlane[source];
      if constexpr (NewPlane) {
        const uint8_t next = newPlane[source];
        const uint8_t white = next & static_cast<uint8_t>(~old);
        uint8_t first = 0;
        if (lowerHalf) {
          uint8_t black = lastBlack[source];
          if constexpr (PredictLastBlack) {
            black = (black & currentOld[source]) | static_cast<uint8_t>(~currentNew[source]);
          }
          first = white & black;
        }
        counts.white += kPulseBitCounts[white];
        counts.firstWhite += kPulseBitCounts[first];
        // Internal 01 stays immutable white. Wire 00 gives white8 on either
        // half; only lower-half first white retains 01, selecting white10.
        output[written++] = kReversedBytes[(next & old) | first];
      } else {
        output[written++] = kReversedBytes[old];
      }
    }
    cursor.columnRemaining -= span;
    if (cursor.columnRemaining == kWidthBytes / 2) {
      cursor.sourceRemaining += kWidthBytes / 2;  // Repeat this compact row for the upper half.
    } else if (!cursor.columnRemaining) {
      cursor.columnRemaining = kWidthBytes;
    }
  }
  return counts;
}

template <bool NewPlane>
PhotoWhiteCounts writePhotoPlane(EpdBus& bus, const uint8_t* oldPlane, const uint8_t* newPlane,
                                 const uint8_t* lastBlack) {
  // Live fallback uses exactly the offline mapping, with no predicted update.
  // Pinned Arduino SPI reads words; preserve the aligned 128-byte staging block.
  alignas(uint32_t) std::array<uint8_t, 128> chunk;
  PhotoWhiteCounts counts;
  PhotoWireCursor cursor;
  bus.cmd(NewPlane ? 0x13 : 0x10);
  auto transaction = bus.beginTxn();
  for (size_t remaining = kPlaneBytes; remaining != 0;) {
    const auto length = static_cast<uint16_t>(std::min(remaining, chunk.size()));
    const auto part =
        encodePhotoChunk<NewPlane>(chunk.data(), length, oldPlane, newPlane, lastBlack, nullptr, nullptr, cursor);
    counts.white += part.white;
    counts.firstWhite += part.firstWhite;
    transaction.writeBytes(chunk.data(), length);
    remaining -= length;
  }
  return counts;
}

PhotoWhiteCounts preparePhotoWire(const uint8_t* oldPlane, const uint8_t* newPlane, const uint8_t* lastBlack,
                                  const uint8_t* currentOld, const uint8_t* currentNew, uint8_t* wireOld,
                                  uint8_t* wireNew) {
  // Pure memory work during BUSY: inputs are immutable compact 7,500-byte planes;
  // caller-owned 15,000-byte outputs must not overlap each other or any input.
  // The predicted direction is usable only if the current physical drive succeeds.
  PhotoWhiteCounts counts;
  PhotoWireCursor oldCursor, newCursor;
  for (size_t offset = 0; offset < kPlaneBytes;) {
    const size_t length = std::min<size_t>(128, kPlaneBytes - offset);
    encodePhotoChunk<false>(wireOld + offset, length, oldPlane, newPlane, lastBlack, nullptr, nullptr, oldCursor);
    const auto part = encodePhotoChunk<true, true>(wireNew + offset, length, oldPlane, newPlane, lastBlack, currentOld,
                                                   currentNew, newCursor);
    counts.white += part.white;
    counts.firstWhite += part.firstWhite;
    offset += length;
  }
  return counts;
}

void writePreparedPhotoPlane(EpdBus& bus, uint8_t command, const uint8_t* wire) {
  // Copy PSRAM into a bounded, aligned internal staging block. Neither its
  // alignment nor a partial source cache line is exposed to Arduino's word reads.
  alignas(uint32_t) std::array<uint8_t, 128> chunk;
  static_assert(kPlaneBytes % sizeof(uint32_t) == 0);
  bus.cmd(command);
  auto transaction = bus.beginTxn();
  for (size_t offset = 0; offset < kPlaneBytes;) {
    const auto length = static_cast<uint16_t>(std::min(kPlaneBytes - offset, chunk.size()));
    std::memcpy(chunk.data(), wire + offset, length);
    transaction.writeBytes(chunk.data(), length);
    offset += length;
  }
}

// Lab-only controller owner. The Activity calls every method from one loop;
// Submit changes host memory only, including while the panel asserts BUSY.
class XuesuPulseSession {
 public:
  using Phase = xuesuPulseLab::Phase;
  using Error = xuesuPulseLab::Error;
  using Config = xuesuPulseLab::Config;
  using FrontloadMode = xuesuPulseLab::FrontloadMode;

  bool begin(EpdBus& panelBus) {
    stop();
    state = {};
    lastBlackReturned = lastWhiteReturned = 0;
    forecastAllocationAttempted = false;
    invalidateTargetPreview();
    bus = &panelBus;
    setSpiHz(kBaselineSpiHz);
    // 180 KB linear engine + 60 KB independent four-bit return counters + three
    // 15 KB return-history/ready/in-flight masks. This cannot fit on an Activity
    // stack; one PSRAM-only 285 KB block avoids internal/C3 RAM and is reused until Stop.
    constexpr size_t bytes = xuesuPulse::BudgetEngine::storageBytes(kPlaneBytes);
    if (memory::psramHasHeadroom(bytes, bytes, 0)) {
      storage = memory::makePsramByteBufferUninitializedNoThrow(bytes);
    }
    if (!storage) {
      state.error = Error::NoMemory;
      state.phase = Phase::Fault;
      LOG_ERR("PULSE", "OOM: PSRAM session (%zu bytes)", bytes);
      return false;
    }
    engine.bind(storage.get(), kPlaneBytes);
#if defined(ARDUINO) && defined(CONFIG_PM_ENABLE) && CONFIG_PM_ENABLE
    // EpdBus owns its private transaction locks. A session lock additionally
    // keeps automatic light sleep out of the gaps between nonblocking polls.
    if (esp_pm_lock_create(ESP_PM_NO_LIGHT_SLEEP, 0, "pulse-lab", &noSleep) != ESP_OK ||
        esp_pm_lock_acquire(noSleep) != ESP_OK) {
      state.error = Error::NotReady;
      finish();
      return false;
    }
    noSleepHeld = true;
#endif
    if (!preparePanel(*bus, stockFullLut)) {
      fail(Error::BaselineFailed);
      return false;
    }
    bus->fillPlane(0x10, 0xff, kHeight, kWidthBytes);
    bus->fillPlane(0x13, 0xff, kHeight, kWidthBytes);
    if (!activatePanel(*bus, "pulse baseline")) {
      fail(Error::BaselineFailed);
      return false;
    }
    startedMs = millis();
    state.active = true;
    state.phase = Phase::Idle;
    loadedFrames = 0;
    loadedHz = 0;
    pristineBaseline = true;
    return true;
  }

  bool configure(const Config& config) {
    invalidateTargetPreview();
    if (!state.active || state.phase != Phase::Idle || engine.pendingPixels() || state.powered || bus->isBusy()) {
      return reject(Error::NotReady);
    }
    const uint8_t maxBudget = config.budgetMode == xuesuPulseLab::BudgetMode::Quality ? 60 : 31;
    if (config.activeFrames < 1 || config.activeFrames > 8 || config.blackBudget < 1 ||
        config.blackBudget > maxBudget || config.whiteBudget < 1 || config.whiteBudget > maxBudget ||
        !pllCode(config.scanHz) || config.maxSessionMs < 1 || config.maxSessionMs > 30'000 || config.maxDrives < 1 ||
        config.maxDrives > 512 ||
        (config.spiHz != 4'000'000 && config.spiHz != 8'000'000 && config.spiHz != 10'000'000)) {
      return reject(Error::InvalidConfig);
    }
    switch (config.budgetMode) {
      case xuesuPulseLab::BudgetMode::Legacy:
        break;
      case xuesuPulseLab::BudgetMode::History:
        // This first dose estimate assumes symmetric, reversible scan units.
        // Unequal endpoint doses need a calibrated model, not integer scaling.
        if (config.blackBudget != config.whiteBudget) return reject(Error::InvalidConfig);
        break;
      case xuesuPulseLab::BudgetMode::Quality:
        // Fixed dose granularity survives retargeting and every completed pulse.
        // No one-scan tail can shorten all pixels' next drive.
        if (config.frontloadMode == FrontloadMode::Off &&
            (config.blackBudget != config.whiteBudget || config.blackBudget % config.activeFrames != 0)) {
          return reject(Error::InvalidConfig);
        }
        break;
      default:
        return reject(Error::InvalidConfig);
    }
    if ((config.returnBlackFrames || config.returnWhiteFrames) &&
        (config.budgetMode != xuesuPulseLab::BudgetMode::Quality ||
         (config.returnBlackFrames && config.returnBlackFrames != config.activeFrames) ||
         (config.returnWhiteFrames && config.returnWhiteFrames != config.activeFrames))) {
      return reject(Error::InvalidConfig);
    }
    if (config.returnStartByteInRow != 0 && config.returnStartByteInRow != kWidthBytes / 2) {
      return reject(Error::InvalidConfig);
    }
    if (config.splitWhiteBoost &&
        (config.budgetMode != xuesuPulseLab::BudgetMode::Quality || config.activeFrames != 6 || config.scanHz != 200)) {
      return reject(Error::InvalidConfig);
    }
    if (config.mirroredInput &&
        (!config.splitWhiteBoost || config.budgetMode != xuesuPulseLab::BudgetMode::Quality ||
         config.activeFrames != 6 || config.blackBudget != 60 || config.whiteBudget != 60 || config.scanHz != 200 ||
         config.returnBlackFrames != 6 || config.returnWhiteFrames != 6 || config.returnStartByteInRow != 0)) {
      return reject(Error::InvalidConfig);
    }
    if (config.continuousPhotoLoop && !config.mirroredInput) return reject(Error::InvalidConfig);
    if (config.firstWhitePhotoBoost && !config.mirroredInput) return reject(Error::InvalidConfig);
    if (config.frontloadMode != FrontloadMode::Off &&
        ((config.frontloadMode != FrontloadMode::Black && config.frontloadMode != FrontloadMode::White) ||
         config.budgetMode != xuesuPulseLab::BudgetMode::Quality || config.activeFrames != 6 ||
         config.blackBudget != 30 || config.whiteBudget != 40 || config.scanHz != 200 || config.spiHz != 10'000'000 ||
         !config.holdPower || config.doseChart || config.splitWhiteBoost || config.mirroredInput ||
         config.returnBlackFrames || config.returnWhiteFrames || config.returnStartByteInRow)) {
      return reject(Error::InvalidConfig);
    }
    if (config.doseChart &&
        (config.budgetMode != xuesuPulseLab::BudgetMode::Quality || config.activeFrames != 6 ||
         config.blackBudget != 60 || config.whiteBudget != 60 || config.scanHz != 200 || config.spiHz != 10'000'000 ||
         !config.holdPower || config.splitWhiteBoost || config.mirroredInput || config.returnBlackFrames ||
         config.returnWhiteFrames || config.returnStartByteInRow)) {
      return reject(Error::InvalidConfig);
    }
    if (config.continuousPhotoLoop != state.config.continuousPhotoLoop && !pristineBaseline) {
      return reject(Error::NotReady);
    }
    if (config.firstWhitePhotoBoost != state.config.firstWhitePhotoBoost && !pristineBaseline) {
      return reject(Error::NotReady);
    }
    if (config.mirroredInput != state.config.mirroredInput || config.doseChart != state.config.doseChart ||
        config.frontloadMode != state.config.frontloadMode) {
      // Rebinding resets the dose estimate. It is safe only at Begin's untouched
      // white baseline, never merely because a later target has settled.
      if (!pristineBaseline) return reject(Error::NotReady);
      if (usesWirePlanes(config)) {
        engine.bind(nullptr, 0);  // These sources supply the controller's actual selectors.
      } else {
        engine.bind(storage.get(), config.mirroredInput ? kMirroredPlaneBytes : kPlaneBytes);
      }
    }
    if (config.firstWhitePhotoBoost && pristineBaseline) {
      std::memset(photoLastBlack(), 0, kMirroredPlaneBytes);
      completionPreview.bindCompletionScratch(photoLastBlack() + kMirroredPlaneBytes, kMirroredPlaneBytes);
    }
    if (config.firstWhitePhotoBoost && !forecastAllocationAttempted) {
      forecastAllocationAttempted = true;
      // Optional, photo-only PSRAM: an independent compact engine and two wire
      // planes survive BUSY until a matching formal Submit. Allocate once; OOM
      // retains the existing v15 path, without using stack/internal RAM or
      // changing the session error. All storage is freed together at Stop.
      if (memory::psramHasHeadroom(kForecastBytes, kForecastBytes, 0)) {
        forecastStorage = memory::makePsramByteBufferUninitializedNoThrow(kForecastBytes);
      }
      if (forecastStorage) {
        targetForecast.bind(forecastStorage.get(), kMirroredPlaneBytes);
      } else {
        LOG_ERR("PULSE", "Optional target forecast unavailable (%zu PSRAM bytes)", kForecastBytes);
      }
    }
    state.config = config;
    if (!usesWirePlanes(config)) {
      engine.configure(config.budgetMode, config.blackBudget, config.activeFrames);
      engine.configureReturns(config.returnBlackFrames, config.returnWhiteFrames, config.returnStartByteInRow,
                              config.mirroredInput ? kWidthBytes / 2 : kWidthBytes);
    }
    setSpiHz(config.spiHz);
    state.error = Error::None;
    return true;
  }

  bool submit(const uint8_t* frame, size_t bytes, uint32_t* generation) {
    if (!state.active || state.stopRequested || usesWirePlanes(state.config)) return reject(Error::NotReady);
    if (!frame || bytes != kPlaneBytes) {
      invalidateTargetPreview();
      return reject(Error::InvalidFrame);
    }
    const uint32_t submitStarted = micros();
    const uint8_t* input = compactInput(frame);
    if (!input) {
      invalidateTargetPreview();
      return reject(Error::InvalidFrame);
    }
    pristineBaseline = false;
    bool changed;
    if (targetPreviewReady && targetPreviewCompleted && state.phase == Phase::Idle &&
        state.submittedGeneration == targetPreviewGeneration && state.drives == targetPreviewDrives &&
        targetForecast.matchesTarget(input)) {
      // Rotate owners without rebinding: the former live engine becomes the
      // next forecast destination. The completion scratch borrows the new live
      // selectors only when it predicts the following physical completion.
      std::swap(engine, targetForecast);
      changed = targetPreviewChanged;
      preparedTargetFrames = targetPreviewFrames;
      preparedTargetReady = preparedTargetFrames != 0;
      preparedPhotoCounts = targetPreviewCounts;
      preparedWireReady = preparedTargetReady;
      targetPreviewReady = targetPreviewCompleted = false;
      ++state.targetPreviewHits;
    } else {
      targetPreviewReady = targetPreviewCompleted = false;
      changed = engine.submit(input, state.config.blackBudget, state.config.whiteBudget);
      if (changed) preparedTargetReady = preparedWireReady = false;
    }
    state.lastSubmitUs = micros() - submitStarted;
    state.totalSubmitUs += state.lastSubmitUs;
    if (changed) {
      previewReady = false;
      ++state.submittedGeneration;
      submittedUs = micros();
      state.firstDriveUs = state.settledUs = 0;
    } else {
      ++state.duplicateSubmissions;
    }
    syncBudget();
    // History can cancel an undriven excursion entirely. Only Idle has no
    // in-flight pulse that could recreate debt after this submission.
    if (!state.pendingPixels && state.phase == Phase::Idle && changed) {
      state.settledGeneration = state.submittedGeneration;
      state.settledUs = micros() - submittedUs;
    }
    if (generation) *generation = state.submittedGeneration;
    return true;
  }

  bool chartStep(uint8_t step) {
    static_assert(kPlaneBytes == xuesuDoseChart::kPlaneBytes);
    if (!state.active || state.stopRequested || !state.config.doseChart || state.phase != Phase::Idle) {
      return reject(Error::NotReady);
    }
    if (step != state.drives || step >= xuesuDoseChart::kStepCount) return reject(Error::InvalidFrame);
    if (millis() - startedMs >= state.config.maxSessionMs || state.drives >= state.config.maxDrives) {
      requestStop(state.drives >= state.config.maxDrives ? Error::DriveLimit : Error::SessionLimit);
      powerOffOrFinish();
      return false;
    }
    if (!beginWireStep()) return false;
    // Reuse the session's two full selector planes. The chart produces controller
    // wire order directly, with no image or forecast engine.
    xuesuDoseChart::encodeStep(step, mirroredOld(), mirroredNew());
    // Always run 6+2+2, even for steps without a white selector. The chart never
    // selects first-white10 (01). Its last two scans use stock HOLD on every patch.
    launchWireStep(mirroredOld(), mirroredNew(), true);
    return true;
  }

  bool frontloadStep(const uint8_t* oldWire, const uint8_t* newWire, size_t bytes, bool boosted) {
    if (!state.active || state.stopRequested || state.config.frontloadMode == FrontloadMode::Off ||
        state.phase != Phase::Idle)
      return reject(Error::NotReady);
    if (!oldWire || !newWire || bytes != kPlaneBytes) return reject(Error::InvalidFrame);
    if (!beginWireStep()) return false;
    launchWireStep(oldWire, newWire, boosted);
    return true;
  }

  bool frontloadPlanes(uint8_t*& oldWire, uint8_t*& newWire) {
    oldWire = newWire = nullptr;
    if (!state.active || state.stopRequested || state.config.frontloadMode == FrontloadMode::Off) return false;
    oldWire = mirroredOld();
    newWire = mirroredNew();
    return true;
  }

  bool previewTarget(const uint8_t* frame, size_t bytes) {
    // Optional hint only. Failed attempts stay constant-time until completion
    // has been predicted during BUSY. Never change real generations, budgets,
    // telemetry, error state or panel registers while preparing this candidate.
    if (!state.active || state.stopRequested || !state.config.firstWhitePhotoBoost || !forecastStorage ||
        state.phase != Phase::Driving || !sawBusy || !previewReady || targetPreviewReady || !bus->isBusy()) {
      return false;
    }
    if (!frame || bytes != kPlaneBytes) return false;
    const uint8_t* input = compactInput(frame);
    if (!input) return false;
    targetForecast.copyForForecastFrom(completionPreview);
    targetPreviewChanged = targetForecast.submit(input, state.config.blackBudget, state.config.whiteBudget);
    targetPreviewFrames = targetForecast.prepare(state.config.activeFrames);
    targetPreviewCounts = {};
    if (targetPreviewFrames) {
      targetPreviewCounts =
          preparePhotoWire(targetForecast.oldSelectors(), targetForecast.newSelectors(), photoLastBlack(),
                           engine.oldSelectors(), engine.newSelectors(), forecastWireOld(), forecastWireNew());
    }
    targetPreviewGeneration = state.submittedGeneration;
    targetPreviewDrives = state.drives + 1;  // Wrap-safe equality for this one-activation lifetime.
    targetPreviewReady = true;
    targetPreviewCompleted = false;
    return true;
  }

  void poll() {
    if (!state.active) return;
    state.elapsedMs = millis() - startedMs;
    // Only the explicitly validated local-photo mode is unbounded. BUSY/Stop
    // deadlines still use short unsigned deltas, and stock references keep caps.
    if (!state.config.continuousPhotoLoop && state.config.frontloadMode == FrontloadMode::Off && !state.stopRequested &&
        state.elapsedMs >= state.config.maxSessionMs) {
      requestStop(Error::SessionLimit);
    }
    switch (state.phase) {
      case Phase::Idle:
        if (state.stopRequested) {
          powerOffOrFinish();
          return;
        }
        if (usesWirePlanes(state.config)) return;  // A direct source must explicitly launch its next frame.
        if (!engine.pendingPixels()) {
          // A target cancellation may remove the last debt between drives.
          // It must release retained HV even though no new DRF is necessary.
          if (state.powered) powerOffOrFinish();
          return;
        }
        if (!state.config.continuousPhotoLoop && state.drives >= state.config.maxDrives) {
          requestStop(Error::DriveLimit);
          powerOffOrFinish();
          return;
        }
        if (bus->isBusy()) {
          fail(Error::BusyTimeout);
          return;
        }
        launch();
        return;
      case Phase::PoweringOn:
        if (!operationFinished(false)) return;
        state.lastPowerOnUs = micros() - operationUs;
        state.totalPowerOnUs += state.lastPowerOnUs;
        state.powered = true;
        if (state.stopRequested) {
          powerOffOrFinish();
        } else {
          startOperation(Phase::Driving, 0x12);
        }
        return;
      case Phase::Driving:
        if (!operationFinished(true)) {
          if (state.active && state.config.firstWhitePhotoBoost && sawBusy && !state.stopRequested &&
              !previewAttempted) {
            previewAttempted = true;
            previewHelped = completionPreview.previewCompletionFrom(engine, inFlightFrames);
            previewReady = true;
          }
          return;
        }
        {
          const uint32_t completionObservedUs = micros();
          state.lastBusyUs = completionObservedUs - operationUs;
          state.totalBusyUs += state.lastBusyUs;
          if (usesWirePlanes(state.config)) {
            ++state.drives;
            state.chartLastDoneMs = millis();
            state.drivenGeneration = state.settledGeneration = state.submittedGeneration;
            state.firstDriveUs = state.settledUs = completionObservedUs - submittedUs;
            state.lastActiveFrames = state.config.activeFrames;
            state.totalActiveFrames += state.lastActiveFrames;
            state.lastWaveformFrames = state.lastActiveFrames + kSplitWhiteFrames;
            if (inFlightWireExtension) {
              state.lastWaveformFrames += extensionFrames(state.config.frontloadMode);
              if (state.config.frontloadMode != FrontloadMode::Off) ++state.frontloadDrives;
            }
            state.phase = Phase::Idle;
            if (state.stopRequested) powerOffOrFinish();
            return;
          }
          bool helpedTarget;
          if (previewReady) {
            std::swap(engine, completionPreview);
            helpedTarget = previewHelped;
            ++state.busyPreviewCommits;
          } else {
            helpedTarget = engine.complete(inFlightFrames);
          }
          if (state.config.firstWhitePhotoBoost) completePhotoDirections();
          if (targetPreviewReady) {
            targetPreviewCompleted = previewReady && state.submittedGeneration == targetPreviewGeneration &&
                                     state.drives + 1 == targetPreviewDrives;
            if (!targetPreviewCompleted) targetPreviewReady = false;
          }
          state.lastCompleteUs = micros() - completionObservedUs;
          state.totalCompleteUs += state.lastCompleteUs;
          // An A -> B -> A submission can use the already-running A pulse.
          // Record its completion for the latest target when it actually
          // consumed that target's budget, even if its source generation is older.
          // History may simultaneously add debt for other, reversed pixels;
          // a net sum comparison would miss this useful delivered pulse.
          if (helpedTarget && !state.firstDriveUs) {
            state.firstDriveUs = micros() - submittedUs;
          }
        }
        ++state.drives;
        state.lastActiveFrames = inFlightFrames;
        state.totalActiveFrames += inFlightFrames;
        state.lastWaveformFrames = inFlightFrames + (inFlightBoostPixels ? kSplitWhiteFrames : 0) +
                                   (inFlightFirstWhitePixels ? kSplitWhiteFrames : 0);
        if (inFlightBoostPixels) {
          state.boostWhitePixelFrames += inFlightBoostPixels * kSplitWhiteFrames;
          ++state.boostWhiteDrives;
        }
        if (inFlightFirstWhitePixels) {
          state.firstWhitePixelFrames += inFlightFirstWhitePixels * kSplitWhiteFrames;
          ++state.firstWhiteDrives;
        }
        state.drivenGeneration = inFlightGeneration;
        state.powered = state.config.holdPower;
        syncBudget();
        if (!state.pendingPixels) {
          state.settledGeneration = state.submittedGeneration;
          state.settledUs = micros() - submittedUs;
        }
        state.phase = Phase::Idle;
        if (state.stopRequested || !state.pendingPixels) powerOffOrFinish();
        return;
      case Phase::PoweringOff:
        if (!operationFinished(false)) return;
        state.lastPowerOffUs = micros() - operationUs;
        state.totalPowerOffUs += state.lastPowerOffUs;
        state.powered = false;
        state.phase = Phase::Idle;
        // Serial FRAME may cancel an undriven excursion while POF is pending.
        // Once POF completes there is no in-flight dose left to revive it.
        if (!usesWirePlanes(state.config) && !engine.pendingPixels() &&
            state.settledGeneration != state.submittedGeneration) {
          state.settledGeneration = state.submittedGeneration;
          state.settledUs = micros() - submittedUs;
        }
        if (state.stopRequested) finish();
        return;
      case Phase::Stopped:
      case Phase::Fault:
        return;
    }
  }

  void stop() {
    if (!state.active) {
      if (bus) setSpiHz(kBaselineSpiHz);
      return;
    }
    requestStop(Error::None);
    const uint32_t stopStarted = millis();
    while (state.active && millis() - stopStarted < kOperationTimeoutMs + 100) {
      poll();
      if (state.active) delay(1);
    }
    if (state.active) fail(Error::BusyTimeout);
  }

  bool prepareStock(const uint8_t* frame, size_t bytes) {
    invalidateTargetPreview();
    if (!state.active || state.stopRequested || usesWirePlanes(state.config) || state.phase != Phase::Idle ||
        engine.pendingPixels()) {
      return reject(Error::NotReady);
    }
    if (!frame || bytes != kPlaneBytes) return reject(Error::InvalidFrame);
    if (state.drives >= state.config.maxDrives) return reject(Error::DriveLimit);
    if (millis() - startedMs >= state.config.maxSessionMs) return reject(Error::SessionLimit);
    if (state.powered || bus->isBusy()) return reject(Error::NotReady);
    if (!compactInput(frame)) return reject(Error::InvalidFrame);
    pristineBaseline = false;
    return true;
  }

  void completeStock(const uint8_t* frame, bool physicallyDriven, uint32_t transferUs, uint32_t busyUs,
                     uint32_t waveformUs, uint32_t durationUs) {
    const uint32_t submitStarted = micros();
    const uint8_t* input = state.config.mirroredInput ? mirroredFrame() : frame;
    const bool changed = engine.submit(input, state.config.blackBudget, state.config.whiteBudget);
    state.lastSubmitUs = micros() - submitStarted;
    state.totalSubmitUs += state.lastSubmitUs;
    if (changed) {
      ++state.submittedGeneration;
    } else {
      ++state.duplicateSubmissions;
    }
    const uint32_t completeStarted = micros();
    engine.resetTo(input);
    if (state.config.firstWhitePhotoBoost) {
      for (size_t byte = 0; byte < kMirroredPlaneBytes; ++byte) photoLastBlack()[byte] = ~input[byte];
    }
    state.lastCompleteUs = micros() - completeStarted;
    state.totalCompleteUs += state.lastCompleteUs;
    state.drivenGeneration = state.settledGeneration = state.submittedGeneration;
    if (physicallyDriven) ++state.drives;
    state.lastTransferUs = transferUs;
    state.lastBusyUs = busyUs;
    state.totalTransferUs += transferUs;
    state.totalBusyUs += busyUs;
    state.lastWaveformUs = waveformUs;
    state.totalWaveformUs += waveformUs;
    state.firstDriveUs = state.settledUs = durationUs;
    loadedFrames = 0;
    loadedHz = 0;
    syncBudget();
  }

  void stockFailed() { fail(Error::BaselineFailed); }
  bool active() const { return state.active; }
  xuesuPulseLab::Status status() const {
    auto snapshot = state;
    if (snapshot.active) snapshot.elapsedMs = millis() - startedMs;
    return snapshot;
  }

 private:
  static constexpr uint32_t kBaselineSpiHz = 4'000'000;
  static constexpr uint32_t kOperationTimeoutMs = 2000;
  static constexpr uint32_t kAssertTimeoutMs = 300;
  static constexpr size_t kMirroredPlaneBytes = kPlaneBytes / 2;
  static constexpr size_t kMirroredEngineBytes = xuesuPulse::BudgetEngine::storageBytes(kMirroredPlaneBytes);
  static constexpr size_t kForecastBytes = kMirroredEngineBytes + 2 * kPlaneBytes;
  // Direct mirrored transfer leaves room for the next budget state in the
  // existing session arena, after the input and last-black bitmaps.
  static_assert(kMirroredEngineBytes + 2 * kMirroredPlaneBytes +
                    xuesuPulse::BudgetEngine::completionScratchBytes(kMirroredPlaneBytes) <=
                xuesuPulse::BudgetEngine::storageBytes(kPlaneBytes));
  // Reuse the original 285 KB allocation: 142.5 KB compact engine, 7.5 KB
  // compact input and two 15 KB expanded selector planes = 180 KB. No new heap
  // allocation, stack plane or overlapping engine/immutable in-flight storage.
  static_assert(kMirroredEngineBytes + kMirroredPlaneBytes + 2 * kPlaneBytes <=
                xuesuPulse::BudgetEngine::storageBytes(kPlaneBytes));

  uint8_t* mirroredFrame() { return storage.get() + kMirroredEngineBytes; }
  uint8_t* mirroredOld() { return mirroredFrame() + kMirroredPlaneBytes; }
  uint8_t* mirroredNew() { return mirroredOld() + kPlaneBytes; }
  // First-white mode uploads compact selectors directly. Reuse the first 7.5 KB
  // of its otherwise-unused OLD expansion region for actual delivered direction:
  // engine 0..142499, input 142500..149999, lastBlack 150000..157499. The ordinary
  // mirrored path still owns both expansion regions; mode changes require Begin.
  uint8_t* photoLastBlack() { return mirroredOld(); }
  uint8_t* forecastWireOld() { return forecastStorage.get() + kMirroredEngineBytes; }
  uint8_t* forecastWireNew() { return forecastWireOld() + kPlaneBytes; }

  void invalidateTargetPreview() {
    targetPreviewReady = targetPreviewCompleted = false;
    preparedTargetReady = preparedWireReady = false;
  }

  void completePhotoDirections() {
    const uint8_t* old = engine.oldSelectors();
    const uint8_t* next = engine.newSelectors();
    uint8_t* black = photoLastBlack();
    for (size_t byte = 0; byte < kMirroredPlaneBytes; ++byte) {
      // HOLD preserves history; successful white clears it and successful black
      // sets it, including return pulses. Submit/ABA/fault never changes this bit.
      const uint8_t delivered = (black[byte] & old[byte]) | static_cast<uint8_t>(~next[byte]);
      if (delivered != black[byte]) black[byte] = delivered;
    }
  }

  const uint8_t* compactInput(const uint8_t* frame) {
    if (!state.config.mirroredInput) return frame;
    // Validate all full-sized caller input before changing the engine. Scratch
    // bytes from an invalid frame never become a target or an in-flight selector.
    for (size_t row = 0; row < kHeight; ++row) {
      const uint8_t* source = frame + row * kWidthBytes;
      if (std::memcmp(source, source + kWidthBytes / 2, kWidthBytes / 2) != 0) return nullptr;
      std::memcpy(mirroredFrame() + row * (kWidthBytes / 2), source, kWidthBytes / 2);
    }
    return mirroredFrame();
  }

  static void expandMirroredPlane(const uint8_t* compact, uint8_t* full) {
    for (size_t row = 0; row < kHeight; ++row) {
      const uint8_t* source = compact + row * (kWidthBytes / 2);
      uint8_t* destination = full + row * kWidthBytes;
      std::memcpy(destination, source, kWidthBytes / 2);
      std::memcpy(destination + kWidthBytes / 2, source, kWidthBytes / 2);
    }
  }

  static uint8_t pllCode(uint16_t hz) {
    switch (hz) {
      case 50:
        return 0x09;
      case 65:
        return 0x0c;
      case 100:
        return 0x13;
      case 200:
        return 0x1f;
      default:
        return 0;
    }
  }

  void setSpiHz(uint32_t hz) {
    setPanelSpiHz(*bus, hz);
    state.busSpiHz = bus->spiHz();
  }

  bool reject(Error error) {
    // A sender may still have queued frames after an automatic stop. Preserve
    // the terminal cause instead of replacing a BUSY/session fault with NotReady.
    if (state.active || state.error == Error::None) state.error = error;
    return false;
  }

  static bool usesWirePlanes(const Config& config) {
    return config.doseChart || config.frontloadMode != FrontloadMode::Off;
  }

  static uint8_t extensionFrames(FrontloadMode mode) {
    switch (mode) {
      case FrontloadMode::Off:
        return kSplitWhiteFrames;  // Legacy chart/photo first white: 8+2.
      case FrontloadMode::Black:
        return 4;  // First black: 6+2+4.
      case FrontloadMode::White:
        return 8;  // First white: 6+2+8.
    }
    return 0;
  }

  bool beginWireStep() {
    if (bus->isBusy()) {
      fail(Error::BusyTimeout);
      return false;
    }
    pristineBaseline = false;
    state.error = Error::None;
    submittedUs = micros();
    state.firstDriveUs = state.settledUs = 0;
    return true;
  }

  void launchWireStep(const uint8_t* oldWire, const uint8_t* newWire, bool extend) {
    state.lastPrepareUs = micros() - submittedUs;
    state.totalPrepareUs += state.lastPrepareUs;
    const uint32_t transferStarted = micros();
    writePreparedPhotoPlane(*bus, 0x10, oldWire);
    writePreparedPhotoPlane(*bus, 0x13, newWire);
    state.lastTransferUs = micros() - transferStarted;
    state.totalTransferUs += state.lastTransferUs;
    const uint32_t waveformStarted = micros();
    loadWaveform(state.config.activeFrames, true, extend);
    state.lastWaveformUs = micros() - waveformStarted;
    state.totalWaveformUs += state.lastWaveformUs;
    inFlightWireExtension = extend;
    ++state.submittedGeneration;
    triggerDrive();
  }

  void syncBudget() {
    const uint32_t scale = state.config.mirroredInput ? 2 : 1;
    state.pendingPixels = engine.pendingPixels() * scale;
    state.remainingFrames = engine.pendingFrames() * scale;
    // The engine's counters are uint32 telemetry, not dose-control state. Sample
    // them after every completed drive, where even a full-panel pulse is far
    // below 2^32, and accumulate their modular deltas into long-running totals.
    // Stock reset/configure retain engine totals; Begin resets both ledgers.
    const uint32_t black = engine.returnedBlackPixelFrames();
    const uint32_t white = engine.returnedWhitePixelFrames();
    state.returnBlackPixelFrames += static_cast<uint64_t>(static_cast<uint32_t>(black - lastBlackReturned)) * scale;
    state.returnWhitePixelFrames += static_cast<uint64_t>(static_cast<uint32_t>(white - lastWhiteReturned)) * scale;
    lastBlackReturned = black;
    lastWhiteReturned = white;
  }

  void requestStop(Error error) {
    invalidateTargetPreview();
    state.stopRequested = true;
    if (error != Error::None) state.error = error;
  }

  void loadWaveform(uint8_t frames, bool splitWhite = false, bool extended = false) {
    if (loadedHz != state.config.scanHz) {
      bus->cmd(0x30);
      bus->data(pllCode(state.config.scanHz));
      loadedHz = state.config.scanHz;
    }
    const auto mode = state.config.frontloadMode;
    if (loadedFrames == frames && loadedSplitWhite == splitWhite && loadedExtension == extended &&
        loadedFrontloadMode == mode)
      return;
    // UC8276C B/W LUT: six 7-byte groups. One group, one state-1
    // repetition, one baseline phase. Keep each stock FAST voltage selector;
    // controller-mandated neutral end frames are not active-frame budget.
    // With DDX=01, wire OLD/NEW 00 selects bank 0x24's white8. First-white mode
    // additionally selects 01/bank 0x22 for white10. Direct A/B movie remaps
    // just that bank to black12 or white16. All other banks use stock HOLD
    // during phase three. VCOM always uses its own stock VCOM_DC selector.
    std::array<uint8_t, 42> lut{};
    lut[0] = lut[5] = 1;
    // State 1 contains phases 1/2 (6+2 scans). State 2 is enabled only for the
    // extension; its unused fourth phase has length zero.
    lut[6] = extended ? 1 : 0;
    const uint8_t extensionBank = mode == FrontloadMode::Black ? 3 : 2;
    for (uint8_t bank = 0; bank < 5; ++bank) {
      uint8_t firstBank = splitWhite && bank == 4 ? 2 : bank;
      if (extended && bank == 2) firstBank = extensionBank;
      lut[1] = (stockFastLut[firstBank][1] & 0xc0) | frames;
      const uint8_t holdBank = bank == 0 ? 0 : 1;
      uint8_t tailBank = bank == 4 ? 2 : holdBank;
      if (extended && bank == 2) tailBank = extensionBank;
      lut[2] = splitWhite ? (stockFastLut[tailBank][1] & 0xc0) | kSplitWhiteFrames : 0;
      const uint8_t thirdBank = bank == 2 ? extensionBank : holdBank;
      lut[3] = extended ? (stockFastLut[thirdBank][1] & 0xc0) | extensionFrames(mode) : 0;
      bus->cmd(0x20 + bank);
      bus->data(lut.data(), lut.size());
    }
    loadedFrames = frames;
    loadedSplitWhite = splitWhite;
    loadedExtension = extended;
    loadedFrontloadMode = mode;
  }

  void launch() {
    targetPreviewReady = targetPreviewCompleted = false;
    previewReady = previewAttempted = false;
    const uint32_t prepareStarted = micros();
    const bool usePreparedWire = preparedTargetReady && preparedWireReady;
    inFlightFrames = preparedTargetReady ? preparedTargetFrames : engine.prepare(state.config.activeFrames);
    preparedTargetReady = preparedWireReady = false;
    const uint8_t* oldPlane = engine.oldSelectors();
    const uint8_t* newPlane = engine.newSelectors();
    if (state.config.mirroredInput && !state.config.firstWhitePhotoBoost) {
      expandMirroredPlane(oldPlane, mirroredOld());
      expandMirroredPlane(newPlane, mirroredNew());
      oldPlane = mirroredOld();
      newPlane = mirroredNew();
    }
    state.lastPrepareUs = micros() - prepareStarted;
    state.totalPrepareUs += state.lastPrepareUs;
    inFlightGeneration = state.submittedGeneration;
    inFlightBoostPixels = 0;
    inFlightFirstWhitePixels = 0;
    // Preserve the ordinary path's ordering. The split path counts actual white
    // selections while uploading, then loads its LUT while idle, before PON/DRF.
    // This avoids a separate whole-plane scan and skips the two-scan extension
    // altogether when no boosted white pixels are selected.
    if (!state.config.splitWhiteBoost) {
      const uint32_t waveformStarted = micros();
      loadWaveform(inFlightFrames);
      state.lastWaveformUs = micros() - waveformStarted;
      state.totalWaveformUs += state.lastWaveformUs;
    }
    const uint32_t transferStarted = micros();
    if (usePreparedWire) {
      writePreparedPhotoPlane(*bus, 0x10, forecastWireOld());
      writePreparedPhotoPlane(*bus, 0x13, forecastWireNew());
      inFlightBoostPixels = preparedPhotoCounts.white;
      inFlightFirstWhitePixels = preparedPhotoCounts.firstWhite;
    } else if (state.config.firstWhitePhotoBoost) {
      writePhotoPlane<false>(*bus, oldPlane, newPlane, photoLastBlack());
      const auto counts = writePhotoPlane<true>(*bus, oldPlane, newPlane, photoLastBlack());
      inFlightBoostPixels = counts.white;
      inFlightFirstWhitePixels = counts.firstWhite;
    } else if (state.config.splitWhiteBoost) {
      writePulsePlane(*bus, 0x10, oldPlane);
      inFlightBoostPixels = writeBoostedWhitePlane(*bus, oldPlane, newPlane);
    } else {
      writePulsePlane(*bus, 0x10, oldPlane);
      writePulsePlane(*bus, 0x13, newPlane);
    }
    state.lastTransferUs = micros() - transferStarted;
    state.totalTransferUs += state.lastTransferUs;
    if (state.config.splitWhiteBoost) {
      const uint32_t waveformStarted = micros();
      loadWaveform(inFlightFrames, inFlightBoostPixels != 0, inFlightFirstWhitePixels != 0);
      state.lastWaveformUs = micros() - waveformStarted;
      state.totalWaveformUs += state.lastWaveformUs;
    }
    triggerDrive();
  }

  void triggerDrive() {
    bus->cmd(0x50);
    bus->data(0xd7);
    if (!state.config.holdPower) {
      startOperation(Phase::Driving, 0x17);
      bus->data(0xa5);  // UC cycle: PON -> DRF -> POF, unlike SSD1681.
      sawBusy = bus->isBusy();
    } else if (!state.powered) {
      startOperation(Phase::PoweringOn, 0x04);
    } else {
      startOperation(Phase::Driving, 0x12);
    }
  }

  void startOperation(Phase phase, uint8_t command) {
    state.phase = phase;
    operationUs = micros();
    operationMs = millis();
    const uint32_t commandStartedUs = micros();
    bus->cmd(command);
    if (phase == Phase::Driving) {
      lastBusyPollUs = micros();
      state.lastTriggerUs = lastBusyPollUs - commandStartedUs;
      state.totalTriggerUs += state.lastTriggerUs;
      state.lastBusyPollGapUs = 0;
    }
    sawBusy = bus->isBusy();
  }

  bool operationFinished(bool requireBusyEdge) {
    if (requireBusyEdge) {
      const uint32_t observedUs = micros();
      const uint32_t gapUs = observedUs - lastBusyPollUs;
      state.lastBusyPollGapUs = std::max(state.lastBusyPollGapUs, gapUs);
      state.maxBusyPollGapUs = std::max(state.maxBusyPollGapUs, gapUs);
      lastBusyPollUs = observedUs;
    }
    const uint32_t elapsed = millis() - operationMs;
    if (bus->isBusy()) {
      sawBusy = true;
      if (elapsed >= kOperationTimeoutMs) fail(Error::BusyTimeout);
      return false;
    }
    if (sawBusy) return true;
    // PON/POF may finish before the next loop iteration; give these control
    // commands a conservative idle settling interval. DRF must assert BUSY:
    // an absent edge never counts as delivered optical dose.
    if (!requireBusyEdge && elapsed >= 5) return true;
    if (elapsed >= kAssertTimeoutMs) fail(Error::BusyNotAsserted);
    return false;
  }

  void powerOffOrFinish() {
    if (state.powered) {
      startOperation(Phase::PoweringOff, 0x02);
    } else if (state.stopRequested) {
      finish();
    }
  }

  void fail(Error error) {
    state.error = error;
    state.stopRequested = true;
    LOG_ERR("PULSE", "Session fault %u", static_cast<unsigned>(error));
    setSpiHz(kBaselineSpiHz);
    // RAM/register commands are forbidden while BUSY. Reset is the bounded
    // abort path; only send POF after reset has actually returned to idle.
    bus->reset(40);
    if (!bus->isBusy()) {
      bus->cmd(0x02);
      delay(5);
      waitPanel(*bus, false, 100);
    }
    state.powered = false;
    finish();
  }

  void finish() {
    invalidateTargetPreview();
    if (state.active) state.elapsedMs = millis() - startedMs;
    state.active = false;
    state.phase = state.error == Error::None ? Phase::Stopped : Phase::Fault;
    setSpiHz(kBaselineSpiHz);
    storage.reset();
    engine.bind(nullptr, 0);
    completionPreview = {};
    targetForecast = {};
    forecastStorage.reset();
    previewReady = previewAttempted = false;
#if defined(ARDUINO) && defined(CONFIG_PM_ENABLE) && CONFIG_PM_ENABLE
    if (noSleep) {
      if (noSleepHeld) esp_pm_lock_release(noSleep);
      esp_pm_lock_delete(noSleep);
      noSleep = nullptr;
      noSleepHeld = false;
    }
#endif
  }

  EpdBus* bus = nullptr;
  memory::ByteBuffer storage;
  memory::ByteBuffer forecastStorage;
  xuesuPulse::BudgetEngine engine;
  xuesuPulse::BudgetEngine completionPreview;
  xuesuPulse::BudgetEngine targetForecast;
  PhotoWhiteCounts targetPreviewCounts;
  PhotoWhiteCounts preparedPhotoCounts;
  uint32_t targetPreviewGeneration = 0;
  uint32_t targetPreviewDrives = 0;
  uint8_t targetPreviewFrames = 0;
  uint8_t preparedTargetFrames = 0;
  bool forecastAllocationAttempted = false;
  bool targetPreviewChanged = false;
  bool targetPreviewReady = false;
  bool targetPreviewCompleted = false;
  bool preparedTargetReady = false;
  bool preparedWireReady = false;
  bool previewAttempted = false;
  bool previewReady = false;
  bool previewHelped = false;
  xuesuPulseLab::Status state;
  uint32_t startedMs = 0;
  uint32_t operationMs = 0;
  uint32_t operationUs = 0;
  uint32_t lastBusyPollUs = 0;
  uint32_t submittedUs = 0;
  uint32_t inFlightGeneration = 0;
  uint32_t inFlightBoostPixels = 0;
  uint32_t inFlightFirstWhitePixels = 0;
  uint32_t lastBlackReturned = 0;
  uint32_t lastWhiteReturned = 0;
  uint16_t loadedHz = 0;
  uint8_t loadedFrames = 0;
  uint8_t inFlightFrames = 0;
  bool loadedSplitWhite = false;
  bool loadedExtension = false;
  FrontloadMode loadedFrontloadMode = FrontloadMode::Off;
  bool inFlightWireExtension = false;
  bool pristineBaseline = false;
  bool sawBusy = false;
#if defined(ARDUINO) && defined(CONFIG_PM_ENABLE) && CONFIG_PM_ENABLE
  esp_pm_lock_handle_t noSleep = nullptr;
  bool noSleepHeld = false;
#endif
};
#endif

class Xuesu300PanelDriver final : public PanelDriver {
 public:
  const char* controllerName() const override { return "UC8276C"; }
  uint32_t spiHz() const override { return 4'000'000; }
  BusyPolarity busyPolarity() const override { return BusyPolarity::UcIdleHigh; }
  PanelGeometry geometry() const override { return {xuesu300::panelWidth, kHeight, kWidthBytes, kPlaneBytes}; }
  void begin(EpdBus& bus) override {
    cancelPagePrecharge();
    panelBus = &bus;
#if CROSSMUX_XUESU_PULSE_LAB
    pulse.stop();
#endif
    clearGrayHistory();
    releaseFastHistory();
    bwRegistersReady = false;
    optical = OpticalState::Unknown;
    committed = false;
  }
  void deepSleep(EpdBus&) override {
    cancelPagePrecharge();
    bwRegistersReady = false;
#if CROSSMUX_XUESU_PULSE_LAB
    pulseStop();
#endif
  }
  bool displayCommitted() const override { return committed; }
  OpticalState opticalState() const override { return optical; }

  void setRefreshProfile(XuesuRefreshProfile profile) {
    if (profile == refreshProfile) return;
    cancelPagePrecharge();
    refreshProfile = profile;
    releaseFastHistory();
  }

  bool beginPagePrecharge() {
    if (!panelBus || precharging || !bwRegistersReady || optical != OpticalState::Bw ||
        refreshProfile != XuesuRefreshProfile::Rapid || panelBus->isBusy()) return false;
#if CROSSMUX_XUESU_PULSE_LAB
    if (pulse.active()) return false;
#endif
    if (!ensureFastHistory()) return false;
    writePanelRegisters(*panelBus, kPagePll200Hz);
    panelBus->cmd(0x04);
    if (!waitPanel(*panelBus, true, 20)) {
      LOG_ERR("UC8276C", "Reader power-on did not assert BUSY");
      resetAfterFault(*panelBus, true);
      bwRegistersReady = false;
      return false;
    }
    precharging = true;
    return true;
  }

  void cancelPagePrecharge() {
    if (!precharging) return;
    if (!joinPagePrecharge() || !powerDownPanel(*panelBus, true)) bwRegistersReady = false;
  }

  void seedBaseline(const uint8_t* framebuffer) {
    cancelPagePrecharge();
#if CROSSMUX_XUESU_PULSE_LAB
    if (pulse.active()) pulseStop();
#endif
    clearGrayHistory();
    bwRegistersReady = false;
    std::memcpy(previous.data(), framebuffer, previous.size());
    resetFastBaseline();
    optical = OpticalState::Bw;
    committed = true;
  }

  void display(EpdBus& bus, const uint8_t* framebuffer, const uint8_t*, RefreshMode mode, bool) override {
#if CROSSMUX_XUESU_PULSE_LAB
    if (pulse.active()) pulseStop();
#endif
    clearGrayHistory();
    refreshBw(bus, framebuffer, mode);
  }

  GrayscaleCapabilities grayscaleCapabilities(GrayscaleMode mode) const override {
    if (mode != GrayscaleMode::Absolute) return {};
    return {.encoding = GrayscaleEncoding::AbsolutePlanes, .base = GrayscaleBase::Combined};
  }

  void beginGrayscale(EpdBus& bus, const uint8_t* framebuffer, GrayscaleMode mode, RefreshMode fallback,
                      bool) override {
    cancelPagePrecharge();
#if CROSSMUX_XUESU_PULSE_LAB
    if (pulse.active()) pulseStop();
#endif
    bwRegistersReady = false;
    grayUpdate = GrayUpdate::Absolute;
    committed = false;
    lsbReady = msbReady = false;
    cleanBeforeGray = fallback != RefreshMode::Fast;
    if (mode != GrayscaleMode::Absolute) return;
    if (grayPlanes) return;
    // The two selector planes are reused for both stock passes. Only 50 bytes
    // at a time are sent to SPI, so the full staging buffer can live in PSRAM.
    if (fastStorage && !memory::psramHasHeadroom(2 * kPlaneBytes, 2 * kPlaneBytes, 0)) releaseFastHistory();
    if (memory::psramHasHeadroom(2 * kPlaneBytes, 2 * kPlaneBytes, 0)) {
      grayPlanes = memory::makePsramByteBufferUninitializedNoThrow(2 * kPlaneBytes);
    }
    if (!grayPlanes) {
      LOG_ERR("UC8276C", "OOM: grayscale selectors (%zu bytes)", 2 * kPlaneBytes);
      previousGray.reset();
      // The B/W proxy is still intact here. Later uploads reuse that buffer.
      if (framebuffer) refreshBw(bus, framebuffer, fallback);
    }
  }

  void useDifferentialGray() { grayUpdate = GrayUpdate::Differential; }

  void copyGrayscaleLsb(EpdBus&, const uint8_t* lsb) override {
    if (!grayPlanes || !lsb) return;
    std::memcpy(grayPlanes.get(), lsb, kPlaneBytes);
    lsbReady = true;
  }

  void copyGrayscaleMsb(EpdBus&, const uint8_t* msb) override {
    if (!grayPlanes || !msb || !lsbReady) return;
    std::memcpy(grayPlanes.get() + kPlaneBytes, msb, kPlaneBytes);
    msbReady = true;
  }

  void displayGray(EpdBus& bus, const uint8_t*, bool, const uint8_t*, bool) override {
    if (!grayPlanes || !lsbReady || !msbReady) return;
    if (grayUpdate == GrayUpdate::Differential) {
      displayDifferentialGray(bus);
      return;
    }
    previousGray.reset();
    const auto planes = std::move(grayPlanes);

    // The stock first pass can leave unchanged white pixels alone. Start
    // from known white so that is also correct after a gray page or a menu.
    if (!establishWhite(bus)) return;

    committed = false;
    optical = OpticalState::Unknown;
    const auto* lsb = planes.get();
    const auto* msb = lsb + kPlaneBytes;
    if (!refreshGray(bus, lsb, msb, GrayPass::Main, GrayUpdate::Absolute, nullptr)) return;
    const bool needsDarkPass =
        !std::equal(lsb, lsb + kPlaneBytes, msb, [](uint8_t low, uint8_t high) { return (low & ~high) == 0; });
    if (needsDarkPass && !refreshGray(bus, lsb, msb, GrayPass::DarkAdjustment, GrayUpdate::Absolute, nullptr)) return;

    optical = OpticalState::Gray;
    committed = true;
  }

  void cleanupGrayscaleBuffers(EpdBus&, const uint8_t* bw) override {
    lsbReady = msbReady = false;
    if (!bw || optical != OpticalState::Gray || !previousGray) clearGrayHistory();
  }

#if CROSSMUX_XUESU_PULSE_LAB
  bool pulseBegin() {
    cancelPagePrecharge();
    bwRegistersReady = false;
    clearGrayHistory();
    releaseFastHistory();
    optical = OpticalState::Unknown;
    committed = false;
    if (!panelBus || !pulse.begin(*panelBus)) return false;
    // Begin physically established this stock baseline. The first pulse
    // submission invalidates it; stock references can compare from white.
    previous.fill(0xff);
    resetFastBaseline();
    optical = OpticalState::Bw;
    committed = true;
    return true;
  }
  bool pulseConfigure(const xuesuPulseLab::Config& config) { return pulse.configure(config); }
  bool pulseChartStep(uint8_t step) {
    if (!pulse.chartStep(step)) return false;
    optical = OpticalState::Unknown;
    committed = false;
    return true;
  }
  bool pulseFrontloadPlanes(uint8_t*& oldWire, uint8_t*& newWire) { return pulse.frontloadPlanes(oldWire, newWire); }
  bool pulseFrontloadStep(const uint8_t* oldWire, const uint8_t* newWire, size_t bytes, bool boosted) {
    if (!pulse.frontloadStep(oldWire, newWire, bytes, boosted)) return false;
    optical = OpticalState::Unknown;
    committed = false;
    return true;
  }
  bool pulsePreviewTarget(const uint8_t* frame, size_t bytes) { return pulse.previewTarget(frame, bytes); }
  bool pulseSubmit(const uint8_t* frame, size_t bytes, uint32_t* generation) {
    const bool accepted = pulse.submit(frame, bytes, generation);
    if (accepted && pulse.status().pendingPixels) {
      optical = OpticalState::Unknown;
      committed = false;
    }
    return accepted;
  }
  void pulsePoll() {
    const bool wasActive = pulse.active();
    pulse.poll();
    if (wasActive && !pulse.active()) {
      optical = OpticalState::Unknown;
      committed = false;
    }
  }
  void pulseStop() {
    pulse.stop();
    optical = OpticalState::Unknown;
    committed = false;
  }
  xuesuPulseLab::Status pulseStatus() const { return pulse.status(); }
  bool pulseStockRefresh(const uint8_t* frame, size_t bytes, bool full) {
    if (!pulse.prepareStock(frame, bytes)) return false;
    const bool physicallyDriven =
        full || optical != OpticalState::Bw || std::memcmp(previous.data(), frame, previous.size()) != 0;
    const uint32_t startedUs = micros();
    stockTransferUs = stockBusyUs = stockWaveformUs = 0;
    if (!refreshBw(*panelBus, frame, full ? RefreshMode::Full : RefreshMode::Fast, false)) {
      pulse.stockFailed();
      return false;
    }
    pulse.completeStock(frame, physicallyDriven, stockTransferUs, stockBusyUs, stockWaveformUs, micros() - startedUs);
    return true;
  }
#endif

 private:
  bool joinPagePrecharge() {
    precharging = false;
    if (waitPanel(*panelBus, false, 300)) return true;
    LOG_ERR("UC8276C", "Reader power-on timed out");
    resetAfterFault(*panelBus, true);
    return false;
  }

  void releaseFastHistory() {
    fastHistory.reset(nullptr, 0);
    fastStorage.reset();
    fastAllocationAttempted = false;
  }

  void resetFastBaseline() {
    bwCommittedMs = millis();
    fastHistory.reset(fastStorage.get(), bwCommittedMs);
  }

  bool ensureFastHistory() {
    if (fastStorage) return true;
    if (fastAllocationAttempted) return false;
    fastAllocationAttempted = true;
    // Keep two prior 15 KB BW targets in PSRAM; the existing OLD plane is the
    // third. Reuse them across page turns, stream both selectors a row at a time.
    constexpr size_t bytes = xuesuFastPage::kHistoryBytes;
    if (memory::psramHasHeadroom(bytes, bytes, 0)) {
      fastStorage = memory::makePsramByteBufferUninitializedNoThrow(bytes);
    }
    if (!fastStorage) {
      LOG_ERR("UC8276C", "OOM: adaptive fast history (%zu bytes), using stock fast", bytes);
      return false;
    }
    fastHistory.reset(fastStorage.get(), bwCommittedMs);
    return true;
  }

  void clearGrayHistory() {
    grayPlanes.reset();
    previousGray.reset();
    lsbReady = msbReady = false;
  }

  bool establishWhite(EpdBus& bus) {
    const bool alreadyWhite = optical == OpticalState::Bw &&
                              std::all_of(previous.begin(), previous.end(), [](uint8_t byte) { return byte == 0xff; });
    return (!cleanBeforeGray && alreadyWhite) || refreshBw(bus, nullptr, RefreshMode::Full);
  }

  void displayDifferentialGray(EpdBus& bus) {
    const uint8_t* baseline = nullptr;
    if (!cleanBeforeGray && optical == OpticalState::Gray && previousGray) {
      baseline = previousGray.get();
    } else if (!establishWhite(bus)) {
      return;
    }

    const auto* lsb = grayPlanes.get();
    const auto* msb = lsb + kPlaneBytes;
    bool changed = false;
    bool needsDarkPass = false;
    for (size_t index = 0; index < kPlaneBytes; ++index) {
      const uint8_t delta = changedGrayPixels(baseline, index, lsb[index], msb[index]);
      changed |= delta != 0;
      needsDarkPass |= (delta & lsb[index] & ~msb[index]) != 0;
    }

    if (changed) {
      committed = false;
      optical = OpticalState::Unknown;
      if (!refreshGray(bus, lsb, msb, GrayPass::Main, GrayUpdate::Differential, baseline)) return;
      if (needsDarkPass && !refreshGray(bus, lsb, msb, GrayPass::DarkAdjustment, GrayUpdate::Differential, baseline)) {
        return;
      }
    }

    // Rotate the staged and committed 30 KB PSRAM buffers to reuse both across page turns.
    previousGray.swap(grayPlanes);
    optical = OpticalState::Gray;
    committed = true;
  }

  bool refreshBw(EpdBus& bus, const uint8_t* framebuffer, RefreshMode mode, bool allowAdaptive = true) {
    const uint32_t startMs = millis();
    const bool previousKnown = optical == OpticalState::Bw;
    // A gray image is not an eligible differential baseline.
    const bool fast = previousKnown && mode == RefreshMode::Fast;
    if (fast && framebuffer && std::memcmp(previous.data(), framebuffer, previous.size()) == 0) {
      cancelPagePrecharge();
      committed = true;
      return true;
    }
    committed = false;
    optical = OpticalState::Unknown;
    const bool needReset = !bwRegistersReady;
    bwRegistersReady = false;
    if (fast && allowAdaptive && refreshProfile != XuesuRefreshProfile::Stock && ensureFastHistory()) {
      const auto page = fastHistory.plan(previous.data(), framebuffer, millis());
      const bool rapid = refreshProfile == XuesuRefreshProfile::Rapid;
      const bool powered = precharging;
      if (powered && !joinPagePrecharge()) return false;
      if (rapid) setPanelSpiHz(bus, 10'000'000);
      const bool ok = driveAdaptivePage(bus, page, rapid, needReset, powered, startMs);
      if (rapid) setPanelSpiHz(bus, spiHz());  // Release the bus at the board default on every path.
      if (!ok) return false;
      bwCommittedMs = millis();
      fastHistory.commit(previous.data(), bwCommittedMs);
    } else {
      cancelPagePrecharge();
      if (!driveStockBw(bus, framebuffer, previousKnown, fast)) return false;
      resetFastBaseline();
      // After an OOM, retry only on a new full/clean baseline or a setting change.
      if (!fast) fastAllocationAttempted = false;
    }
    if (framebuffer) {
      std::memcpy(previous.data(), framebuffer, previous.size());
    } else {
      previous.fill(0xff);
    }
    optical = OpticalState::Bw;
    bwRegistersReady = true;
    committed = true;
    return true;
  }

  static bool driveAdaptivePage(EpdBus& bus, const xuesuFastPage::Transition& page, bool rapid, bool needReset,
                                bool powered, uint32_t startMs) {
    // Precharge already installed the power registers and joined PON. A warm
    // standalone page skips the 70 ms reset; an unknown controller requires it.
    if (powered) {
      writePanelLut(bus, page.extended ? kRapidExtendedPageWaveform : kReadingPageWaveform);
    } else {
      const PageWaveform& lut = rapid ? (page.extended ? kRapidExtendedPageWaveform : kRapidPageWaveform)
                                      : (page.extended ? kExtendedPageWaveform : kFastPageWaveform);
      if (!preparePanel(bus, lut, kPagePll200Hz, !rapid || needReset)) return false;
    }
    const uint32_t transferStart = millis();
    writeComputedPlane(bus, 0x10, [&](size_t i) { return page.oldByte(i); });
    writeComputedPlane(bus, 0x13, [&](size_t i) { return page.newByte(i); });
    const uint32_t trigger = millis();
    const char* kind = rapid ? (page.extended ? "rapid W16" : "rapid W8")
                             : (page.extended ? "adaptive W16" : "adaptive W8");
    if (!activatePanel(bus, kind, powered)) return false;
    if (rapid) {
      const uint32_t done = millis();
      LOG_DBG("UC8276C", "Rapid W%u setup=%lu transfer=%lu panel=%lu total=%lu ms precharged=%u",
              page.extended ? 16U : 8U,
              static_cast<unsigned long>(transferStart - startMs), static_cast<unsigned long>(trigger - transferStart),
              static_cast<unsigned long>(done - trigger), static_cast<unsigned long>(done - startMs), powered ? 1U : 0U);
    }
    return true;
  }

  bool driveStockBw(EpdBus& bus, const uint8_t* framebuffer, bool previousKnown, bool fast) {
#if CROSSMUX_XUESU_PULSE_LAB
    const uint32_t waveformStartedUs = micros();
#endif
    if (!preparePanel(bus, fast ? stockFastLut : stockFullLut)) return false;
#if CROSSMUX_XUESU_PULSE_LAB
    stockWaveformUs = micros() - waveformStartedUs;
    const uint32_t transferStartedUs = micros();
#endif
    if (previousKnown) {
      writePlane(bus, 0x10, previous.data());
    } else {
      bus.fillPlane(0x10, 0xff, kHeight, kWidthBytes);
    }
    if (framebuffer) {
      writePlane(bus, 0x13, framebuffer);
    } else {
      bus.fillPlane(0x13, 0xff, kHeight, kWidthBytes);
    }
#if CROSSMUX_XUESU_PULSE_LAB
    stockTransferUs = micros() - transferStartedUs;
    const uint32_t busyStartedUs = micros();
#endif
    if (!activatePanel(bus, fast ? "differential" : "full")) return false;
#if CROSSMUX_XUESU_PULSE_LAB
    stockBusyUs = micros() - busyStartedUs;
#endif
    return true;
  }

  static bool refreshGray(EpdBus& bus, const uint8_t* lsb, const uint8_t* msb, GrayPass pass, GrayUpdate update,
                          const uint8_t* baseline) {
    const bool darkPass = pass == GrayPass::DarkAdjustment;
    if (!preparePanel(bus, darkPass ? stockGraySecondLut : stockGrayFirstLut)) return false;
    for (const uint8_t command : {0x10, 0x13}) {
      bus.cmd(command);
      auto transaction = bus.beginTxn();
      std::array<uint8_t, kWidthBytes> row;
      for (size_t offset = kPlaneBytes; offset != 0; offset -= kWidthBytes) {
        for (size_t i = 0; i < row.size(); ++i) {
          const size_t index = offset - 1 - i;
          const uint8_t low = lsb[index];
          const uint8_t high = msb[index];
          uint8_t bits;
          if (update == GrayUpdate::Differential) {
            // Stock 1.3.3 displayGrayDiff encoder at 0x4215A2FC. Main writes
            // white=01, light=00, black=10, and leaves dark/unchanged at 11.
            // The second pass selects only changed pixels that end at dark.
            const uint8_t changed = changedGrayPixels(baseline, index, low, high);
            bits = darkPass ? ~(changed & low & ~high) : ~(changed & (command == 0x10 ? high : ~low));
          } else {
            // The absolute encoder starts from white and primes dark pixels in the main pass.
            bits = darkPass ? ~(low & ~high) : (command == 0x10 ? low | ~high : low & high);
          }
          row[i] = reverseBits(bits);
        }
        transaction.writeBytes(row.data(), row.size());
      }
    }
    if (update == GrayUpdate::Differential) {
      return activatePanel(bus, darkPass ? "gray differential dark" : "gray differential");
    }
    return activatePanel(bus, darkPass ? "gray dark adjustment" : "gray main");
  }

  // Single-buffer mode needs a retained OLD plane across the panel's hardware reset.
  std::array<uint8_t, kPlaneBytes> previous;
  memory::ByteBuffer fastStorage;
  xuesuFastPage::History fastHistory;
  uint32_t bwCommittedMs = 0;
  XuesuRefreshProfile refreshProfile = XuesuRefreshProfile::Rapid;
  EpdBus* panelBus = nullptr;
  bool precharging = false;
  bool bwRegistersReady = false;
  bool fastAllocationAttempted = false;
  memory::ByteBuffer grayPlanes;
  memory::ByteBuffer previousGray;
  OpticalState optical = OpticalState::Unknown;
  GrayUpdate grayUpdate = GrayUpdate::Absolute;
  bool committed = false;
  bool lsbReady = false;
  bool msbReady = false;
  bool cleanBeforeGray = false;
#if CROSSMUX_XUESU_PULSE_LAB
  XuesuPulseSession pulse;
  uint32_t stockTransferUs = 0;
  uint32_t stockBusyUs = 0;
  uint32_t stockWaveformUs = 0;
#endif
};

Xuesu300PanelDriver& driverInstance() {
  static Xuesu300PanelDriver driver;
  return driver;
}

}  // namespace

PanelDriver& xuesu300PanelDriver() { return driverInstance(); }

void setXuesu300RefreshProfile(XuesuRefreshProfile profile) { driverInstance().setRefreshProfile(profile); }

bool beginXuesu300PagePrecharge() { return driverInstance().beginPagePrecharge(); }

void cancelXuesu300PagePrecharge() { driverInstance().cancelPagePrecharge(); }

void useXuesu300DifferentialGray() { driverInstance().useDifferentialGray(); }

void seedXuesu300PanelBaseline(const uint8_t* framebuffer) { driverInstance().seedBaseline(framebuffer); }

#if CROSSMUX_XUESU_PULSE_LAB
bool xuesuPulseLabBegin() { return driverInstance().pulseBegin(); }
bool xuesuPulseLabConfigure(const xuesuPulseLab::Config& config) { return driverInstance().pulseConfigure(config); }
bool xuesuPulseLabChartStep(uint8_t step) { return driverInstance().pulseChartStep(step); }
bool xuesuPulseLabFrontloadPlanes(uint8_t*& oldWire, uint8_t*& newWire) {
  return driverInstance().pulseFrontloadPlanes(oldWire, newWire);
}
bool xuesuPulseLabFrontloadStep(const uint8_t* oldWire, const uint8_t* newWire, size_t bytes, bool boosted) {
  return driverInstance().pulseFrontloadStep(oldWire, newWire, bytes, boosted);
}
bool xuesuPulseLabSubmit(const uint8_t* frame, size_t bytes, uint32_t* generation) {
  return driverInstance().pulseSubmit(frame, bytes, generation);
}
bool xuesuPulseLabPreviewTarget(const uint8_t* frame, size_t bytes) {
  return driverInstance().pulsePreviewTarget(frame, bytes);
}
void xuesuPulseLabPoll() { driverInstance().pulsePoll(); }
void xuesuPulseLabStop() { driverInstance().pulseStop(); }
xuesuPulseLab::Status xuesuPulseLabStatus() { return driverInstance().pulseStatus(); }
bool xuesuPulseLabStockRefresh(const uint8_t* frame, size_t bytes, bool full) {
  return driverInstance().pulseStockRefresh(frame, bytes, full);
}
#endif

}  // namespace freeink

#endif
