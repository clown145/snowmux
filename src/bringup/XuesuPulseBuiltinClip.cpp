#if FREEINK_DEVICE_XUESU_300 && CROSSMUX_XUESU_PULSE_LAB

#include "XuesuPulseBuiltinClip.h"

#include <XuesuPulseBuiltinClip.generated.h>
#include <XuesuPulseClipTail.generated.h>

#include <cstring>

namespace freeink::xuesuPulseClip {
namespace {

// A small table avoids an SDK dependency and keeps CRC work off the stack.
constexpr uint32_t kCrcNibbles[] = {
    0x00000000, 0x1db71064, 0x3b6e20c8, 0x26d930ac, 0x76dc4190, 0x6b6b51f4, 0x4db26158, 0x5005713c,
    0xedb88320, 0xf00f9344, 0xd6d6a3e8, 0xcb61b38c, 0x9b64c2b0, 0x86d3d2d4, 0xa00ae278, 0xbdbdf21c,
};

uint32_t checksum(const uint8_t* data, size_t bytes) {
  uint32_t crc = 0xffffffffu;
  for (size_t index = 0; index < bytes; ++index) {
    crc ^= data[index];
    crc = (crc >> 4) ^ kCrcNibbles[crc & 0x0fu];
    crc = (crc >> 4) ^ kCrcNibbles[crc & 0x0fu];
  }
  return ~crc;
}

bool unpack(const uint8_t* source, size_t sourceBytes, uint8_t* destination, size_t destinationBytes) {
  if (!source || !destination) return false;
  size_t input = 0;
  size_t output = 0;
  while (input < sourceBytes) {
    const uint8_t control = source[input++];
    if (control == 128) return false;  // Strict format: no padding/NOPs.
    const size_t count = control < 128 ? static_cast<size_t>(control) + 1 : 257u - control;
    if (count > destinationBytes - output) return false;
    if (control < 128) {
      if (count > sourceBytes - input) return false;
      std::memcpy(destination + output, source + input, count);
      input += count;
    } else {
      if (input == sourceBytes) return false;
      std::memset(destination + output, source[input++], count);
    }
    output += count;
  }
  return output == destinationBytes;
}

}  // namespace

const uint32_t clipCrc32 = generated::clipCrc32;
const uint32_t longClipCrc32 = tail::longClipCrc32;
static_assert(generated::frameCount == frameCount);
static_assert(generated::decodedBytes == frameCount * frameBytes);
static_assert(tail::decodedBytes == (longFrameCount - frameCount) * frameBytes);

bool decode(uint8_t* destination, size_t bytes) {
  if (!destination || bytes != frameCount * frameBytes) return false;
  return unpack(generated::packed, sizeof(generated::packed), destination, bytes) &&
         checksum(destination, bytes) == generated::rawCrc32;
}

bool decodeLong(uint8_t* destination, size_t bytes) {
  if (!destination || bytes != longFrameCount * frameBytes || !decode(destination, generated::decodedBytes)) {
    return false;
  }
  uint8_t* suffix = destination + generated::decodedBytes;
  if (!unpack(tail::packed, sizeof(tail::packed), suffix, tail::decodedBytes)) return false;
  // The first native scanline is literal. Every subsequent line is XOR'ed
  // with the previous decoded line, including across frame boundaries.
  constexpr size_t rowBytes = 400 / 8;
  for (size_t index = rowBytes; index < tail::decodedBytes; ++index) {
    suffix[index] ^= suffix[index - rowBytes];
  }
  return checksum(suffix, tail::decodedBytes) == tail::rawCrc32;
}

}  // namespace freeink::xuesuPulseClip

#endif
