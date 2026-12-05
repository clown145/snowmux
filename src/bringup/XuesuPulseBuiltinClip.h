#pragma once

#include <cstddef>
#include <cstdint>

namespace freeink::xuesuPulseClip {

inline constexpr size_t frameCount = 100;
inline constexpr size_t longFrameCount = 300;
inline constexpr uint32_t fpsNum = 10;
inline constexpr uint32_t fpsDen = 1;
inline constexpr size_t frameBytes = 15'000;
// CRC32 of the ordered little-endian per-frame CRC32 values, as in XPL1 CLIP.
extern const uint32_t clipCrc32;
extern const uint32_t longClipCrc32;

// Lab-only. The caller owns exactly frameCount * frameBytes bytes of PSRAM.
// Decodes directly into that buffer without allocating or using frame-sized
// stack buffers. A failure leaves destination contents unspecified.
bool decode(uint8_t* destination, size_t bytes);
// Same format, including the exact short clip as its prefix. The caller owns
// longFrameCount * frameBytes bytes of PSRAM for the entire comparison loop.
bool decodeLong(uint8_t* destination, size_t bytes);

}  // namespace freeink::xuesuPulseClip
