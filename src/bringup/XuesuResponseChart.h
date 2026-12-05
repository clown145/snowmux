#pragma once

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string_view>

// Per-patch optical histories on the lab's native portrait panel (USB on the
// right). The photo analyzer compiles this same description to locate samples
// and recover the actual stimulus that preceded each final gray level.
namespace freeink::xuesuResponseChart {
constexpr char kChartId[] = "response_v2";
constexpr unsigned kColumns = 6;
constexpr unsigned kRows = 8;
constexpr unsigned kPatchCount = kRows * kColumns;
constexpr uint8_t kStepCount = 20;
constexpr size_t kWireStride = 50;
constexpr size_t kPlaneBytes = 300 * kWireStride;
constexpr unsigned kSampleOffsetX = 10;
constexpr unsigned kSampleWidth = 24;
constexpr unsigned kSampleHeight = 24;
constexpr unsigned kWhiteOffsetX = 37;
constexpr unsigned kReferenceWidth = 7;

constexpr unsigned cellX(unsigned patch) { return 12 + (patch % kColumns) * 46; }
constexpr unsigned cellY(unsigned patch) { return 40 + (patch / kColumns) * 40; }

// The common full-white optical baseline precedes step 0. Strings end at the
// last physical step; omitted leading slots are HOLD. Each character is one
// BUSY completion: b = B6, B = B12, w = W8, . = HOLD. A white command in a
// frame with B12 still supplies only its normal eight white scans.
constexpr std::string_view kHistories[] = {
    // Black response and equal-dose comparisons with B12 at the start or after
    // one/two/three B6 drives. The position of B12 influences the predicted gray.
    "", "b", "bb", "bbb", "bbbb", "bbbbb", "B", "Bbb", "bB", "bbB", "bbbB", "Bbbb",
    // Black-to-white with independent black dose and hold length.
    "bbw", "bb.w", "bb...w", "bbbbbw", "bbbbb...w", "bbbbb........w",
    // White-to-black after one, two or five W8 drives, with or without dwell.
    "bbbbbwb", "bbbbbwwb", "bbbbbwwwwwb", "bbbbbwwwww.b", "bbbbbwwwww...b", "bbbbbwwwww........b",
    "bbbbbwwwww", "bbbbbww", "bbbbbwwwwwB", "bbbbbwwB",
    // Resume the same direction after a short or long HOLD; two controls end
    // in HOLD to detect any brightness drift while the directional dose is fixed.
    "bb.b", "bb........b", "bbbbbww.w", "bbbbbww........w", "bbbbb........", "bbbbbwwwww........",
    "b.B.....B", "bb........B",
    // Six validation sequences with unseen combinations/reversals.
    "bbbbbwwbB", "bb.....w", "bbbbbwww.....b", "bbbwbw", "BwwBb", "bbbbbww.....ww",
    // Six spatial repeats to measure within-photo variability.
    "b", "bbbbb", "bbbbbw", "bB", "bbbbbwwwwwb", "B",
};
static_assert(sizeof(kHistories) / sizeof(kHistories[0]) == kPatchCount);

// Interleave scenario families and validation patches across the panel rather
// than mapping dose/dwell monotonically to the lighting gradient of the photo.
constexpr unsigned historyIndex(unsigned patch) { return (patch * 13) % kPatchCount; }
constexpr bool heldOut(unsigned patch) { return historyIndex(patch) >= 36 && historyIndex(patch) < 42; }
constexpr char actionAt(unsigned patch, unsigned step) {
  if (patch >= kPatchCount || step >= kStepCount) return '.';
  const auto history = kHistories[historyIndex(patch)];
  const size_t start = kStepCount - history.size();
  return step < start ? '.' : history[step - start];
}

namespace detail {
// The addressed bit for portrait (x,y) is x*400 + 399-y (wire MSB first).
inline void clearRect(uint8_t* plane, unsigned x, unsigned y, unsigned width, unsigned height) {
  const unsigned end = y + height;
  while (y < end) {
    const unsigned offset = y % 8;
    const unsigned count = std::min(8U - offset, end - y);
    const uint8_t keep = static_cast<uint8_t>(~(((1U << count) - 1) << offset));
    const size_t byte = kWireStride - 1 - y / 8;
    for (unsigned col = x; col < x + width; ++col) plane[col * kWireStride + byte] &= keep;
    y += count;
  }
}

inline void drawFinder(uint8_t* newWire, unsigned x, unsigned y) {
  // 7x7 modules: black border, white ring, 3x3 black center.
  clearRect(newWire, x, y, 21, 3);
  clearRect(newWire, x, y + 18, 21, 3);
  clearRect(newWire, x, y + 3, 3, 15);
  clearRect(newWire, x + 18, y + 3, 3, 15);
  clearRect(newWire, x + 6, y + 6, 9, 9);
}

inline void drawGuides(uint8_t* newWire) {
  drawFinder(newWire, 6, 6);
  drawFinder(newWire, 273, 6);
  drawFinder(newWire, 273, 373);
  drawFinder(newWire, 6, 373);
  clearRect(newWire, 32, 12, 8, 8);  // Orientation key next to the top-left finder.
  clearRect(newWire, 48, 12, 8, 8);  // Second key identifies the response_v2 stimulus in a photograph.
  clearRect(newWire, 7, 32, 286, 1);
  clearRect(newWire, 7, 349, 286, 1);
  clearRect(newWire, 7, 33, 1, 316);
  clearRect(newWire, 292, 33, 1, 316);
}
}  // namespace detail

// Supply the occupied fourth code (01 = B12) to the direct-plane driver only
// when a test patch actually uses it. Both caller-owned buffers are fully
// overwritten. There is no extra framebuffer or per-step allocation.
inline bool encodeStep(uint8_t step, uint8_t* oldWire, uint8_t* newWire) {
  std::memset(oldWire, 0xff, kPlaneBytes);
  std::memset(newWire, 0xff, kPlaneBytes);
  if (step >= kStepCount) return false;

  const bool referenceBlack = step < 5;
  if (referenceBlack) detail::drawGuides(newWire);
  bool extended = false;
  for (unsigned patch = 0; patch < kPatchCount; ++patch) {
    const unsigned x = cellX(patch);
    const unsigned y = cellY(patch);
    if (referenceBlack) detail::clearRect(newWire, x, y, kReferenceWidth, kSampleHeight);
    const char action = actionAt(patch, step);
    if (action == 'B' || action == 'w') detail::clearRect(oldWire, x + kSampleOffsetX, y, kSampleWidth, kSampleHeight);
    if (action == 'b' || action == 'w') detail::clearRect(newWire, x + kSampleOffsetX, y, kSampleWidth, kSampleHeight);
    extended |= action == 'B';
    // The white reference at (x + kWhiteOffsetX, y) retains its white baseline.
  }
  // A small accumulating bar supplies a step index when recording video. Each
  // tick receives at most five B6 pulses and remains visible after driving ends.
  const unsigned firstTick = step >= 4 ? step - 4 : 0;
  for (unsigned tick = firstTick; tick <= step; ++tick) detail::clearRect(newWire, 21 + 13 * tick, 356, 7, 8);
  return extended;
}
}  // namespace freeink::xuesuResponseChart
