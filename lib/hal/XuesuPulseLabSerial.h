#pragma once

#if FREEINK_DEVICE_XUESU_300 && CROSSMUX_XUESU_PULSE_LAB

#include <Logging.h>

namespace xuesuPulseLab {
namespace serialDetail {
inline bool ready = false;
}

// Call only before Serial.begin(), or after Serial.end() removed the USB ISR.
// HWCDC owns this 16 KiB internal queue until end(); a whole 15,000-byte frame
// plus framing slack prevents ISR overflow without allocating during reception.
inline bool prepareSerialRx() {
  constexpr size_t queueBytes = 16 * 1024;
  serialDetail::ready = logSerial.setRxBufferSize(queueBytes) == queueBytes;
  return serialDetail::ready;
}

inline bool serialRxReady() { return serialDetail::ready; }
}  // namespace xuesuPulseLab

#endif
