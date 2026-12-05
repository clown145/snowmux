#pragma once

#include <cstdint>

// Stored in the existing xuesuAdaptiveFastRefresh JSON field. Old off/on values select stock/rapid.
enum class XuesuRefreshProfile : uint8_t { Stock = 0, Rapid = 1, Clear = 2 };
