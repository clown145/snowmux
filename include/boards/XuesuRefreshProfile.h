#pragma once

#include <cstdint>

// Stored in the existing xuesuAdaptiveFastRefresh JSON field. Old off/on values select stock/rapid.
enum class XuesuRefreshProfile : uint8_t { Stock = 0, Rapid = 1, Clear = 2 };

constexpr bool xuesuUsesAcceleratedFastRefresh(XuesuRefreshProfile profile) {
  switch (profile) {
    case XuesuRefreshProfile::Rapid:
    case XuesuRefreshProfile::Clear:
      return true;
    case XuesuRefreshProfile::Stock:
      return false;
  }
  return false;
}
