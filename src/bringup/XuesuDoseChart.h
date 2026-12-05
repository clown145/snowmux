#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>

// Physical stimulus for the lab-only 300 x 400 portrait chart. Each controller
// plane is already in transfer order. Pixel (x,y) maps to wire bit x*400+399-y.
namespace freeink::xuesuDoseChart {
constexpr uint8_t kStepCount = 15;
constexpr size_t kWireStride = 50;
constexpr size_t kPlaneBytes = 300 * kWireStride;

// All vertical intervals used by filled rectangles start and end on byte boundaries.
inline void clearRectangle(uint8_t* plane, int x, int y, int width, int height) {
  const size_t first = kWireStride - (y + height) / 8;
  for (int column = x; column < x + width; ++column) {
    std::memset(plane + column * kWireStride + first, 0, height / 8);
  }
}

inline void drawGuide(uint8_t* newPlane, int x, int y) {
  constexpr int width = 64;
  constexpr int height = 96;
  clearRectangle(newPlane, x, y, 1, height);
  clearRectangle(newPlane, x + width - 1, y, 1, height);
  for (int column = x + 1; column < x + width - 1; ++column) {
    uint8_t* row = newPlane + column * kWireStride;
    row[kWireStride - 1 - y / 8] &= 0xfe;         // y is a multiple of eight.
    row[kWireStride - (y + height) / 8] &= 0x7f;  // y + height - 1 ends in bit seven.
  }
}

inline void encodeStep(uint8_t step, uint8_t* oldPlane, uint8_t* newPlane) {
  std::memset(oldPlane, 0xff, kPlaneBytes);
  std::memset(newPlane, 0xff, kPlaneBytes);  // 11 = HOLD everywhere, including the local white references.
  if (step >= kStepCount) return;

  constexpr int blackDrives[] = {2, 5, 10};  // Six active black scans per drive.
  constexpr int whiteStart[] = {14, 14, 13, 11};
  for (int row = 0; row < 3; ++row) {
    const int y = 16 + 136 * row;
    for (int column = 0; column < 4; ++column) {
      const int x = 8 + 72 * column;
      if (step < 10) drawGuide(newPlane, x, y);
      const int start = whiteStart[column] - 10;
      const bool black = step >= start && step < start + blackDrives[row];
      const bool white = column != 0 && step >= whiteStart[column];
      if (black || white) clearRectangle(newPlane, x + 10, y + 16, 44, 64);
      if (white) clearRectangle(oldPlane, x + 10, y + 16, 44, 64);  // 00 = eight active white scans.
    }
  }
}
}  // namespace freeink::xuesuDoseChart
