#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>

#include "boards/Xuesu300Board.h"

namespace freeink::xuesuFastPage {
constexpr size_t kPlaneBytes = xuesu300::panelWidth / 8 * xuesu300::panelHeight;
constexpr size_t kHistoryBytes = 2 * kPlaneBytes;
constexpr unsigned kMinimumHistoryWhitePixels = 5000;
constexpr uint32_t kBlackDwellMs = 300;  // Three nominal 10 fps slots in the v22 movie.

// Buffers use renderer order (1 = white). The driver rotates the selected
// bytes while streaming them, exactly as it does for ordinary BW planes.
struct Transition {
  const uint8_t* previous;
  const uint8_t* target;   // nullptr requests an all-white page.
  const uint8_t* twoBack;  // nullptr omits this history test after sufficient dwell.
  const uint8_t* threeBack;
  bool extended = false;

  uint8_t targetByte(size_t i) const { return target ? target[i] : 0xff; }

  uint8_t longBlackReturn(size_t i, uint8_t returningWhite) const {
    if (twoBack) returningWhite &= ~twoBack[i];
    if (threeBack) returningWhite &= ~threeBack[i];
    return returningWhite;
  }

  // OLD/NEW selectors: 11 HOLD, 10 black, 00 ordinary white, 01 extended white.
  uint8_t oldByte(size_t i) const { return previous[i] | ~targetByte(i); }
  uint8_t newByte(size_t i) const {
    const uint8_t now = targetByte(i);
    const uint8_t hold = ~(now ^ previous[i]);
    return extended ? hold | longBlackReturn(i, now & ~previous[i]) : hold;
  }
};

class History {
 public:
  // Borrow two packed target masks from the device's reusable PSRAM workspace.
  // A full refresh/known seed starts a new epoch. Older states are unknown, so
  // initialize them to white to avoid counting black time before the seed.
  void reset(uint8_t* storage, uint32_t completedMs) {
    twoBack = storage;
    threeBack = storage ? storage + kPlaneBytes : nullptr;
    previousMs = twoBackMs = completedMs;
    if (storage) std::memset(storage, 0xff, kHistoryBytes);
  }

  // Called for a known BW baseline with a bound workspace. Page changes occur
  // at commit, not on submission or on redundant redraw requests. Pixels black
  // in three consecutive committed targets qualify immediately. For a shorter
  // run the first black commit is one of the last two, so its time is known.
  Transition plan(const uint8_t* previous, const uint8_t* target, uint32_t nowMs) const {
    const bool previousMature = nowMs - previousMs >= kBlackDwellMs;
    const bool twoBackMature = nowMs - twoBackMs >= kBlackDwellMs;
    Transition result{previous, target, previousMature ? nullptr : twoBack,
                      previousMature || twoBackMature ? nullptr : threeBack};
    if (!twoBack) return result;
    unsigned eligible = 0;
    for (size_t i = 0; i < kPlaneBytes; ++i) {
      eligible += __builtin_popcount(result.longBlackReturn(i, result.targetByte(i) & ~previous[i]));
      if (eligible >= kMinimumHistoryWhitePixels) {
        result.extended = true;
        break;
      }
    }
    return result;
  }

  // The driver calls this after BUSY completes and before replacing its OLD
  // target. Rotate the two masks so only one plane is copied per accepted page.
  void commit(const uint8_t* previous, uint32_t completedMs) {
    if (!twoBack) return;
    uint8_t* spare = threeBack;
    threeBack = twoBack;
    twoBack = spare;
    std::memcpy(twoBack, previous, kPlaneBytes);
    twoBackMs = previousMs;
    previousMs = completedMs;
  }

 private:
  uint8_t* twoBack = nullptr;
  uint8_t* threeBack = nullptr;
  uint32_t previousMs = 0;
  uint32_t twoBackMs = 0;
};
}  // namespace freeink::xuesuFastPage
