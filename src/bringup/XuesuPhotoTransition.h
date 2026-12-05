#pragma once

#include <array>
#include <cstddef>
#include <cstdint>

namespace freeink::xuesuPhotoTransition {
constexpr size_t kNativeRows = 300;
constexpr size_t kRowBytes = 50;
constexpr size_t kHalfBytes = kRowBytes / 2;
constexpr size_t kPlaneBytes = kNativeRows * kRowBytes;
constexpr size_t kPhotoFrames = 17;
constexpr size_t kMinimumChangedPixels = kNativeRows * kHalfBytes * 8 / 12;
constexpr size_t kMinimumHistoryWhitePixels = kNativeRows * kHalfBytes * 8 / 12;

namespace detail {
constexpr auto kReversed = [] {
  std::array<uint8_t, 256> table{};
  for (size_t i = 1; i < table.size(); ++i) table[i] = (table[i / 2] >> 1) | ((i & 1) << 7);
  return table;
}();
constexpr auto kWhite = [] {
  std::array<uint8_t, kRowBytes> row{};
  for (auto& value : row) value = 0xff;
  return row;
}();

enum class Profile { BoostBlack, BoostWhite, CalibratedBlack, BlackHistoryWhite, FullBlackHistoryWhite };

inline uint8_t firstWhiteAfterLongBlack(uint8_t white, uint8_t prior1, uint8_t prior2, uint8_t prior3) {
  return white & ~(prior1 | prior2 | prior3);
}

inline bool hasLargeHistoryWhiteArea(const uint8_t* const (&targets)[6], size_t sourceRowBytes) {
  // A missing history slot represents initial white; no black run can yet qualify.
  if (!targets[1] || !targets[2] || !targets[3]) return false;
  size_t pixels = 0;
  for (size_t r = 0; r < kNativeRows; ++r) {
    const size_t offset = r * kRowBytes + (kRowBytes - sourceRowBytes);
    const uint8_t* now = targets[0] ? targets[0] + offset : kWhite.data();
    for (size_t b = 0; b < sourceRowBytes; ++b) {
      const size_t i = offset + b;
      const uint8_t selected = firstWhiteAfterLongBlack(now[b], targets[1][i], targets[2][i], targets[3][i]);
      pixels += __builtin_popcount(selected);
      if (pixels >= kMinimumHistoryWhitePixels) return true;
    }
  }
  return false;
}

template <Profile profile>
inline bool encode(const uint8_t* const (&targets)[6], uint8_t* wireOld, uint8_t* wireNew, uint8_t eligibleSlots,
                   const uint8_t* future1 = nullptr, const uint8_t* future2 = nullptr) {
  constexpr bool boostBlack = profile == Profile::BoostBlack || profile == Profile::CalibratedBlack;
  constexpr bool fullFrame = profile == Profile::FullBlackHistoryWhite;
  constexpr size_t sourceRowBytes = fullFrame ? kRowBytes : kHalfBytes;
  const bool boostNow = (eligibleSlots & 1) != 0;
  const bool boostedFourSlotsAgo = (eligibleSlots & 0x10) != 0;
  const bool haveLookahead = profile == Profile::CalibratedBlack && future1 && future2 && targets[1] && targets[2];
  uint8_t anyBoost = 0;
  for (size_t r = 0; r < kNativeRows; ++r) {
    const size_t offset = (kNativeRows - 1 - r) * kRowBytes + (kRowBytes - sourceRowBytes);
    const uint8_t* rows[6];
    for (size_t h = 0; h < 6; ++h) rows[h] = targets[h] ? targets[h] + offset : kWhite.data();
    const uint8_t* next = haveLookahead ? future1 + offset : kWhite.data();
    const uint8_t* afterNext = haveLookahead ? future2 + offset : kWhite.data();

    // The controller traverses each source row from the last pixel to the first.
    for (size_t i = 0; i < sourceRowBytes; ++i) {
      const size_t b = sourceRowBytes - 1 - i;
      const uint8_t now = rows[0][b];
      const uint8_t previous = rows[1][b];
      const uint8_t anyWhite4 = previous | rows[2][b] | rows[3][b] | rows[4][b];
      const uint8_t allWhite4 = previous & rows[2][b] & rows[3][b] & rows[4][b];
      const uint8_t black = ~now & (anyWhite4 | rows[5][b]);
      const uint8_t white = now & ~(allWhite4 & rows[5][b]);
      uint8_t boost;
      uint8_t candidateBlack = black;
      uint8_t candidateWhite = white;
      if constexpr (profile == Profile::BlackHistoryWhite || fullFrame) {
        boost = boostNow ? firstWhiteAfterLongBlack(now, previous, rows[2][b], rows[3][b]) : 0;
        // Withhold a second W8 only for pixels actually extended on the preceding frame.
        if (eligibleSlots & 2) {
          candidateWhite &= ~firstWhiteAfterLongBlack(previous, rows[2][b], rows[3][b], rows[4][b]);
        }
      } else {
        const uint8_t first = boostBlack ? (~now & previous) : (now & ~previous);
        boost = boostNow ? first : 0;
        // A doubled first pulse replaces the fifth ordinary pulse of the same run.
        if (boostedFourSlotsAgo) {
          if constexpr (boostBlack) {
            candidateBlack = ~now & anyWhite4;
          } else {
            candidateWhite = now & ~allWhite4;
          }
        }
      }
      wireOld[i] = kReversed[static_cast<uint8_t>(~(candidateWhite | boost))];
      wireNew[i] = kReversed[static_cast<uint8_t>(~(candidateBlack | candidateWhite) | boost)];
      if constexpr (profile == Profile::CalibratedBlack) {
        // The reference half reproduces the previous version's lower half.
        // Reserve the first two W8 pulses of each white run. When black is
        // imminent, later optional W8 pulses can be omitted on the candidate.
        wireOld[i + kHalfBytes] = wireOld[i];
        wireNew[i + kHalfBytes] = wireNew[i];
        const uint8_t omitWhite = candidateWhite & previous & rows[2][b] & ~(next[b] & afterNext[b]);
        const uint8_t hold = kReversed[omitWhite];
        wireOld[i] |= hold;
        wireNew[i] |= hold;
      } else if constexpr (!fullFrame) {
        wireOld[i + kHalfBytes] = kReversed[static_cast<uint8_t>(~white)];
        wireNew[i + kHalfBytes] = kReversed[static_cast<uint8_t>(~(black | white))];
      }
      anyBoost |= boost;
    }
    wireOld += kRowBytes;
    wireNew += kRowBytes;
  }
  return anyBoost != 0;
}
}  // namespace detail

// Count actual transitions toward the candidate color in the displayed crop only.
inline bool eligibleTransition(bool boostBlack, const uint8_t* previous, const uint8_t* current) {
  size_t count = 0;
  for (size_t row = 0; row < kNativeRows && count < kMinimumChangedPixels; ++row) {
    for (size_t i = row * kRowBytes + kHalfBytes; i < (row + 1) * kRowBytes; ++i) {
      const uint8_t selected = boostBlack ? previous[i] & ~current[i] : current[i] & ~previous[i];
      count += __builtin_popcount(selected);
    }
  }
  return count >= kMinimumChangedPixels;
}

// Each source pointer addresses a 15,000-byte native frame; both displayed
// halves use its right 25 bytes per row. Slot 0 is the new target, slots 1..5
// are the five most recent physically displayed targets (null = initial white).
// An individual pixel gets at most 30 black or 40 white scans in one run.
// Bit j of eligibleSlots allows a doubled first pulse for the target in slot j.
// Outputs are disjoint controller-order planes, OLD/NEW: 11 hold, 10 B6, 00 W8,
// 01 first B12 or W16. The return value tells the driver whether 01 occurs.
inline bool encode(bool boostBlack, const uint8_t* const (&targets)[6], uint8_t* wireOld, uint8_t* wireNew,
                   uint8_t eligibleSlots = 0x3f) {
  return boostBlack ? detail::encode<detail::Profile::BoostBlack>(targets, wireOld, wireNew, eligibleSlots)
                    : detail::encode<detail::Profile::BoostWhite>(targets, wireOld, wireNew, eligibleSlots);
}

// Long movie: upper = original B12 reference, lower = measured white-dose
// lookahead. Pass null successors during warmup to drive both halves identically.
inline bool encodeCalibrated(const uint8_t* const (&targets)[6], const uint8_t* future1, const uint8_t* future2,
                             uint8_t* wireOld, uint8_t* wireNew, uint8_t eligibleSlots) {
  return detail::encode<detail::Profile::CalibratedBlack>(targets, wireOld, wireNew, eligibleSlots, future1, future2);
}

// The upper half uses B6/W8. On the lower half a black run of at least three displayed
// targets changes the next W8, W8 pair to W16, HOLD. Both halves cap each white run at 40 scans.
inline bool encodeBlackHistoryWhite(const uint8_t* const (&targets)[6], uint8_t* wireOld, uint8_t* wireNew) {
  return detail::encode<detail::Profile::BlackHistoryWhite>(targets, wireOld, wireNew, 3);
}

// Apply W16 only when enough qualifying pixels share this refresh. Pass the return value
// from the preceding submitted refresh so its pixels can repay the second W8.
inline bool encodeAreaBlackHistoryWhite(const uint8_t* const (&targets)[6], uint8_t* wireOld, uint8_t* wireNew,
                                        bool previousExtended) {
  const uint8_t slots = (previousExtended << 1) | detail::hasLargeHistoryWhiteArea(targets, kHalfBytes);
  return detail::encode<detail::Profile::BlackHistoryWhite>(targets, wireOld, wireNew, slots);
}

// Render each native pixel once. Count the v22 threshold across both native halves together.
inline bool encodeFullAreaBlackHistoryWhite(const uint8_t* const (&targets)[6], uint8_t* wireOld, uint8_t* wireNew,
                                            bool previousExtended) {
  const uint8_t slots = (previousExtended << 1) | detail::hasLargeHistoryWhiteArea(targets, kRowBytes);
  return detail::encode<detail::Profile::FullBlackHistoryWhite>(targets, wireOld, wireNew, slots);
}
}  // namespace freeink::xuesuPhotoTransition
