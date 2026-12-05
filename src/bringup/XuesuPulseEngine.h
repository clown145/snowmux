#pragma once

#include <XuesuPulseLab.h>

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstring>

namespace freeink::xuesuPulse {

// This lab-only CPU engine runs per-pixel loops; keep its speed optimization
// local so the firmware's size-oriented settings still apply to every caller.
#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC push_options
#pragma GCC optimize("O3")
#endif

// Fixed storage, owned by the lab session: one byte per pixel of remaining
// active-frame budget, one target plane, two immutable in-flight selector
// planes, and a pending-bit cache. Optional return compensation has independent
// four-bit counters plus delivered/ready/in-flight bitmaps; it never changes the
// linear position estimate. All memory belongs to the single lab session.
class BudgetEngine {
 public:
  static constexpr size_t storageBytes(size_t planeBytes) { return planeBytes * 19; }

  void bind(uint8_t* storage, size_t planeBytes) {
    budgetMode = xuesuPulseLab::BudgetMode::Legacy;
    historyLimit = 0;
    fixedBatch = 0;
    returnsEnabled = false;
    returnBlackFrames = returnWhiteFrames = 0;
    returnBlackDelivered = returnWhiteDelivered = 0;
    bytes = planeBytes;
    remaining = storage;
    target = storage ? storage + 8 * bytes : nullptr;
    oldPlane = storage ? target + bytes : nullptr;
    newPlane = storage ? oldPlane + bytes : nullptr;
    pendingPlane = storage ? newPlane + bytes : nullptr;
    returnCounters = storage ? pendingPlane + bytes : nullptr;
    deliveredPlane = storage ? returnCounters + 4 * bytes : nullptr;
    returnReadyPlane = storage ? deliveredPlane + bytes : nullptr;
    inFlightReturnPlane = storage ? returnReadyPlane + bytes : nullptr;
    resetTo(nullptr);
  }

  // The owner may configure only at an idle, settled endpoint. History uses
  // equal black/white budgets, so the existing byte is also the estimated
  // distance to the current target; no second per-pixel ledger is needed.
  // Omitted batch keeps the general path. Only a validated Quality grain can
  // replace the per-pixel minimum scan with the pending-bit cache.
  void configure(xuesuPulseLab::BudgetMode mode, uint8_t equalBudget, uint8_t batch = 0) {
    if (pixelsPending) {
      fixedBatchValid = false;
      return;
    }
    budgetMode = mode;
    historyLimit = equalBudget;
    fixedBatch = mode == xuesuPulseLab::BudgetMode::Quality && batch > 0 && batch <= 8 && equalBudget > 0 &&
                         equalBudget % batch == 0
                     ? batch
                     : 0;
    fixedBatchValid = fixedBatch && !pixelsPending;
    returnsEnabled = false;
    prepared = false;
  }

  bool configureReturns(uint8_t blackFrames, uint8_t whiteFrames, size_t firstByte, size_t rowBytes) {
    if (pixelsPending) return false;
    const bool enabled = blackFrames || whiteFrames;
    if (enabled && (budgetMode != xuesuPulseLab::BudgetMode::Quality || !fixedBatchValid ||
                    (blackFrames && blackFrames != fixedBatch) || (whiteFrames && whiteFrames != fixedBatch) ||
                    !rowBytes || firstByte >= rowBytes || bytes % rowBytes != 0))
      return false;
    returnBlackFrames = blackFrames;
    returnWhiteFrames = whiteFrames;
    returnStartByte = firstByte;
    returnRowBytes = rowBytes;
    returnsEnabled = enabled;
    prepared = false;
    if (remaining) {
      std::memset(deliveredPlane, 0, bytes);
      std::memset(returnReadyPlane, 0, bytes);
      std::memset(inFlightReturnPlane, 0, bytes);
    }
    return true;
  }

  void resetTo(const uint8_t* baseline) {
    pixelsPending = framesRemaining = 0;
    fixedBatchValid = fixedBatch != 0;
    prepared = false;
    lastCompleteFast = false;
    if (!remaining) return;
    std::memset(remaining, 0, 8 * bytes);
    if (baseline) {
      std::memcpy(target, baseline, bytes);
    } else {
      std::memset(target, 0xff, bytes);
    }
    std::memset(oldPlane, 0xff, bytes);
    std::memset(newPlane, 0xff, bytes);
    std::memset(pendingPlane, 0, bytes);
    std::memset(returnCounters, 0, 4 * bytes);
    std::memset(deliveredPlane, 0, bytes);
    std::memset(returnReadyPlane, 0, bytes);
    std::memset(inFlightReturnPlane, 0, bytes);
  }

  bool submit(const uint8_t* frame, uint8_t blackBudget, uint8_t whiteBudget) {
    if (returnsEnabled) return submitWithReturns(frame);
    bool changed = false;
    uint32_t nextPending = pixelsPending;
    uint32_t nextFrames = framesRemaining;
    for (size_t byte = 0; byte < bytes; ++byte) {
      const uint8_t difference = target[byte] ^ frame[byte];
      if (!difference) continue;
      changed = true;
      uint8_t budgets[8];
      uint8_t setPending = 0, clearPending = 0;
      copyBudgets(budgets, remaining + 8 * byte, sizeof(budgets));
      for (uint8_t bit = 0; bit < 8; ++bit) {
        const uint8_t mask = static_cast<uint8_t>(0x80u >> bit);
        if (!(difference & mask)) continue;
        auto& budget = budgets[bit];
        uint8_t next = (frame[byte] & mask) ? whiteBudget : blackBudget;
        switch (budgetMode) {
          case xuesuPulseLab::BudgetMode::Legacy:
            break;
          case xuesuPulseLab::BudgetMode::History:
          case xuesuPulseLab::BudgetMode::Quality:
            // A short excursion owes only its delivered dose on the way back.
            // Submissions never change the estimated physical position.
            next = historyLimit - budget;
            break;
        }
        if (!next)
          clearPending |= mask;
        else if (!budget)
          setPending |= mask;
        replaceBudget(budget, next, nextPending, nextFrames);
      }
      updatePendingByte(byte, setPending, clearPending);
      copyBudgets(remaining + 8 * byte, budgets, sizeof(budgets));
      target[byte] = frame[byte];
    }
    pixelsPending = nextPending;
    framesRemaining = nextFrames;
    if (changed) preparedTargetChanged = true;
    return changed;
  }

  // All selected pixels receive the same number of active frames. Lower the
  // batch to the smallest nonzero budget, so the last pulse never overdrives a
  // pixel whose remaining dose is smaller than the configured batch.
  uint8_t prepare(uint8_t maxFrames) {
    if (!pixelsPending) {
      prepared = false;
      return 0;
    }
    // A changed batch can create non-granular remainders. Once invalidated,
    // stay on the general path until an endpoint configure/reset proves the
    // invariant again, even if a later call restores the original batch.
    if (fixedBatchValid && maxFrames != fixedBatch) fixedBatchValid = false;
    if (fixedBatchValid) {
      for (size_t byte = 0; byte < bytes; ++byte) {
        const uint8_t selected = pendingPlane[byte];
        const uint8_t white = selected & target[byte];
        const uint8_t black = selected & static_cast<uint8_t>(~target[byte]);
        oldPlane[byte] = static_cast<uint8_t>(~white);
        newPlane[byte] = static_cast<uint8_t>(~black);
        inFlightReturnPlane[byte] = returnsEnabled ? returnReadyPlane[byte] : 0;
      }
      recordPrepared(fixedBatch);
      return fixedBatch;
    }
    uint8_t frames = maxFrames;
    // A bounded internal-RAM working set avoids repeated byte access to PSRAM
    // while doing per-pixel arithmetic. No frame-sized temporary or allocation.
    alignas(uint32_t) uint8_t budgets[kBudgetChunkBytes];
    for (size_t base = 0; base < bytes; base += kPlaneChunkBytes) {
      const size_t count = std::min(kPlaneChunkBytes, bytes - base);
      copyBudgets(budgets, remaining + 8 * base, count * 8);
      for (size_t offset = 0; offset < count; ++offset) {
        const size_t byte = base + offset;
        uint8_t selected = 0;
        uint8_t returns = 0;
        for (uint8_t bit = 0; bit < 8; ++bit) {
          uint8_t budget = budgets[8 * offset + bit];
          if (!budget && returnsEnabled) {
            budget = getReturnDebt(returnCounters + 4 * byte, bit);
            if (budget) returns |= static_cast<uint8_t>(0x80u >> bit);
          }
          if (!budget) continue;
          frames = std::min(frames, budget);
          selected |= static_cast<uint8_t>(0x80u >> bit);
        }
        const uint8_t white = selected & target[byte];
        const uint8_t black = selected & static_cast<uint8_t>(~target[byte]);
        oldPlane[byte] = static_cast<uint8_t>(~white);  // OLD=0, NEW=1: white drive.
        newPlane[byte] = static_cast<uint8_t>(~black);  // OLD=1, NEW=0: black drive.
        inFlightReturnPlane[byte] = returns;
      }
    }
    recordPrepared(frames);
    return frames;
  }

  // Only a successful physical activation advances the dose estimate. History
  // also accounts for an in-flight pulse opposite to the latest target: that
  // pulse moved away from the target and increases its remaining distance.
  bool complete(uint8_t frames) {
    // Zero frames preserve the invariant; unexpected partial delivery does
    // not. The cache itself remains exact on both the fast and general paths.
    if (fixedBatchValid && frames % fixedBatch != 0) fixedBatchValid = false;
    lastCompleteFast =
        prepared && !preparedTargetChanged && fixedBatchValid && frames == preparedFrames && frames == fixedBatch;
    prepared = false;
    if (lastCompleteFast) return completeFixedBatch(frames);
    if (returnsEnabled) return completeWithReturns(frames);
    switch (budgetMode) {
      case xuesuPulseLab::BudgetMode::Legacy:
        return completeLegacy(frames);
      case xuesuPulseLab::BudgetMode::History:
      case xuesuPulseLab::BudgetMode::Quality:
        return completeHistory(frames);
    }
    return false;
  }

  // A photo session can calculate a possible completion while the panel scans.
  // Only the five arrays that complete() writes need a second copy. The target
  // and immutable selectors remain shared. The caller discards the prediction
  // on a retarget or fault, and swaps engines only on a successful BUSY edge.
  static constexpr size_t completionScratchBytes(size_t planeBytes) { return 15 * planeBytes; }

  void bindCompletionScratch(uint8_t* scratch, size_t planeBytes) {
    remaining = scratch;
    pendingPlane = remaining + 8 * planeBytes;
    returnCounters = pendingPlane + planeBytes;
    deliveredPlane = returnCounters + 4 * planeBytes;
    returnReadyPlane = deliveredPlane + planeBytes;
  }

  bool previewCompletionFrom(const BudgetEngine& live, uint8_t frames) {
    copyWorkingStateFrom(live, CopyPlanes::ShareSelectors);
    return complete(frames);
  }

  // Once the current dose has been modeled, an independent engine can also
  // submit/prepare the next target. It owns all nine arrays so an abandoned
  // forecast never changes either the live target or the current wire masks.
  void copyForForecastFrom(const BudgetEngine& completed) {
    copyWorkingStateFrom(completed, CopyPlanes::IndependentSelectors);
  }

  bool matchesTarget(const uint8_t* frame) const { return std::memcmp(target, frame, bytes) == 0; }

  const uint8_t* oldSelectors() const { return oldPlane; }
  const uint8_t* newSelectors() const { return newPlane; }
  uint32_t pendingPixels() const { return pixelsPending; }
  uint32_t pendingFrames() const { return framesRemaining; }
  bool pendingCacheEnabled() const { return fixedBatchValid; }
  bool lastCompletionUsedFixedBatch() const { return lastCompleteFast; }
  uint32_t returnedBlackPixelFrames() const { return returnBlackDelivered; }
  uint32_t returnedWhitePixelFrames() const { return returnWhiteDelivered; }

 private:
  static constexpr size_t kPlaneChunkBytes = 16;
  static constexpr size_t kBudgetChunkBytes = kPlaneChunkBytes * 8;
  enum class CopyPlanes { ShareSelectors, IndependentSelectors };

  void copyWorkingStateFrom(const BudgetEngine& source, CopyPlanes planes) {
    BudgetEngine candidate = source;
    candidate.remaining = remaining;
    candidate.pendingPlane = pendingPlane;
    candidate.returnCounters = returnCounters;
    candidate.deliveredPlane = deliveredPlane;
    candidate.returnReadyPlane = returnReadyPlane;
    if (planes == CopyPlanes::IndependentSelectors) {
      candidate.target = target;
      candidate.oldPlane = oldPlane;
      candidate.newPlane = newPlane;
      candidate.inFlightReturnPlane = inFlightReturnPlane;
      copyBudgets(target, source.target, source.bytes);
      copyBudgets(oldPlane, source.oldPlane, source.bytes);
      copyBudgets(newPlane, source.newPlane, source.bytes);
      copyBudgets(inFlightReturnPlane, source.inFlightReturnPlane, source.bytes);
    }
    *this = candidate;
    copyBudgets(remaining, source.remaining, 8 * bytes);
    copyBudgets(pendingPlane, source.pendingPlane, bytes);
    copyBudgets(returnCounters, source.returnCounters, 4 * bytes);
    copyBudgets(deliveredPlane, source.deliveredPlane, bytes);
    copyBudgets(returnReadyPlane, source.returnReadyPlane, bytes);
  }

  void recordPrepared(uint8_t frames) {
    prepared = frames != 0;
    preparedTargetChanged = false;
    preparedFrames = frames;
    preparedPixels = pixelsPending;
  }

  bool returnByteEligible(size_t byte) const {
    return returnsEnabled && (!returnStartByte || byte % returnRowBytes >= returnStartByte);
  }

  static uint8_t getReturnDebt(const uint8_t* packed, uint8_t bit) {
    return (packed[bit / 2] >> ((bit & 1) * 4)) & 0x0f;
  }

  static void setReturnDebt(uint8_t* packed, uint8_t bit, uint8_t value) {
    const uint8_t shift = (bit & 1) * 4;
    packed[bit / 2] = (packed[bit / 2] & static_cast<uint8_t>(~(0x0fu << shift))) | (value << shift);
  }

  static void replaceTotal(uint8_t before, uint8_t after, uint32_t& pending, uint32_t& frames) {
    if (!before && after)
      ++pending;
    else if (before && !after)
      --pending;
    frames = frames - before + after;
  }

  static uint8_t countBits(uint8_t value) {
    value -= (value >> 1) & 0x55;
    value = (value & 0x33) + ((value >> 2) & 0x33);
    return (value + (value >> 4)) & 0x0f;
  }

  void accountReturn(uint8_t frames, bool white) {
    if (white)
      returnWhiteDelivered += frames;
    else
      returnBlackDelivered += frames;
  }

  bool submitWithReturns(const uint8_t* frame) {
    bool changed = false;
    uint32_t nextPending = pixelsPending;
    uint32_t nextFrames = framesRemaining;
    for (size_t byte = 0; byte < bytes; ++byte) {
      const uint8_t difference = target[byte] ^ frame[byte];
      if (!difference) continue;
      changed = true;
      const bool eligible = returnByteEligible(byte);
      uint8_t budgets[8];
      uint8_t extras[4]{};
      copyBudgets(budgets, remaining + 8 * byte, sizeof(budgets));
      if (eligible) copyBudgets(extras, returnCounters + 4 * byte, sizeof(extras));
      const uint8_t delivered = eligible ? deliveredPlane[byte] : 0;
      uint8_t setPending = 0, clearPending = 0;
      bool extraChanged = false;
      for (uint8_t bit = 0; bit < 8; ++bit) {
        const uint8_t mask = static_cast<uint8_t>(0x80u >> bit);
        if (!(difference & mask)) continue;
        auto& budget = budgets[bit];
        const uint8_t oldExtra = getReturnDebt(extras, bit);
        const uint8_t before = budget + oldExtra;
        uint8_t extra = 0;
        // A target-only ABA is not a physical return. Cancel the previous
        // return debt and arm at most one batch only after a partial real move.
        if ((delivered & mask) && budget && budget < historyLimit) {
          extra = frame[byte] & mask ? returnWhiteFrames : returnBlackFrames;
        }
        budget = historyLimit - budget;
        const uint8_t after = budget + extra;
        replaceTotal(before, after, nextPending, nextFrames);
        if (!after)
          clearPending |= mask;
        else if (!before)
          setPending |= mask;
        setReturnDebt(extras, bit, extra);
        extraChanged |= oldExtra != extra;
      }
      if (eligible) {
        if (extraChanged) copyBudgets(returnCounters + 4 * byte, extras, sizeof(extras));
        deliveredPlane[byte] = delivered & static_cast<uint8_t>(~difference);
        returnReadyPlane[byte] &= static_cast<uint8_t>(~difference);
      }
      updatePendingByte(byte, setPending, clearPending);
      copyBudgets(remaining + 8 * byte, budgets, sizeof(budgets));
      target[byte] = frame[byte];
    }
    pixelsPending = nextPending;
    framesRemaining = nextFrames;
    if (changed) preparedTargetChanged = true;
    return changed;
  }

  bool completeWithReturns(uint8_t frames) {
    bool helpedTarget = false;
    uint32_t nextPending = pixelsPending;
    uint32_t nextFrames = framesRemaining;
    alignas(uint32_t) uint8_t budgets[kBudgetChunkBytes];
    for (size_t base = 0; base < bytes; base += kPlaneChunkBytes) {
      const size_t count = std::min(kPlaneChunkBytes, bytes - base);
      uint8_t anySelected = 0;
      for (size_t offset = 0; offset < count; ++offset)
        anySelected |= oldPlane[base + offset] ^ newPlane[base + offset];
      if (!anySelected) continue;
      copyBudgets(budgets, remaining + 8 * base, count * 8);
      for (size_t offset = 0; offset < count; ++offset) {
        const size_t byte = base + offset;
        const uint8_t selected = oldPlane[byte] ^ newPlane[byte];
        if (!selected) continue;
        const bool eligible = returnByteEligible(byte);
        const uint8_t matching = static_cast<uint8_t>(~(target[byte] ^ newPlane[byte]));
        const uint8_t returnPulse = inFlightReturnPlane[byte];
        uint8_t extras[4]{};
        if (eligible) copyBudgets(extras, returnCounters + 4 * byte, sizeof(extras));
        uint8_t delivered = eligible ? deliveredPlane[byte] : 0;
        uint8_t ready = eligible ? returnReadyPlane[byte] : 0;
        uint8_t setPending = 0, clearPending = 0;
        bool extraChanged = false;
        for (uint8_t bit = 0; bit < 8; ++bit) {
          const uint8_t mask = static_cast<uint8_t>(0x80u >> bit);
          if (!(selected & mask)) continue;
          auto& budget = budgets[8 * offset + bit];
          const uint8_t oldExtra = getReturnDebt(extras, bit);
          const uint8_t before = budget + oldExtra;
          uint8_t extra = oldExtra;
          if (returnPulse & mask) {
            // The immutable role matters even after a target reversal cancels
            // its debt. A physical extra pulse never moves the linear estimate.
            accountReturn(frames, newPlane[byte] & mask);
            if (matching & mask) {
              const uint8_t consumed = std::min(extra, frames);
              extra -= consumed;
              helpedTarget |= consumed != 0;
            }
          } else if (matching & mask) {
            const uint8_t consumed = std::min(budget, frames);
            budget -= consumed;
            if (consumed) {
              helpedTarget = true;
              if (eligible) delivered |= mask;
            }
          } else {
            const uint8_t added = std::min<uint8_t>(historyLimit - budget, frames);
            budget += added;
            if (eligible) {
              // A final old-direction pulse can reach the old endpoint after
              // Submit reversed it. That is a full transition, not a partial return.
              if (budget == historyLimit)
                extra = 0;
              else if (added)
                extra = target[byte] & mask ? returnWhiteFrames : returnBlackFrames;
            }
          }
          const uint8_t after = budget + extra;
          replaceTotal(before, after, nextPending, nextFrames);
          if (!after)
            clearPending |= mask;
          else if (!before)
            setPending |= mask;
          if (!budget && extra)
            ready |= mask;
          else
            ready &= static_cast<uint8_t>(~mask);
          setReturnDebt(extras, bit, extra);
          extraChanged |= oldExtra != extra;
        }
        if (eligible) {
          if (extraChanged) copyBudgets(returnCounters + 4 * byte, extras, sizeof(extras));
          deliveredPlane[byte] = delivered;
          returnReadyPlane[byte] = ready;
        }
        updatePendingByte(byte, setPending, clearPending);
      }
      copyBudgets(remaining + 8 * base, budgets, count * 8);
    }
    pixelsPending = nextPending;
    framesRemaining = nextFrames;
    return helpedTarget;
  }

  bool completeFixedBatch(uint8_t frames) {
    uint32_t nextPending = pixelsPending;
    alignas(uint32_t) uint8_t budgets[kBudgetChunkBytes];
    for (size_t base = 0; base < bytes; base += kPlaneChunkBytes) {
      const size_t count = std::min(kPlaneChunkBytes, bytes - base);
      uint8_t anySelected = 0;
      for (size_t offset = 0; offset < count; ++offset) anySelected |= pendingPlane[base + offset];
      if (!anySelected) continue;
      copyBudgets(budgets, remaining + 8 * base, count * 8);
      for (size_t offset = 0; offset < count; ++offset) {
        const size_t byte = base + offset;
        // No target changed since Prepare. Until this byte is settled below,
        // its pending cache is exactly the immutable pulse's selected set.
        const uint8_t selected = pendingPlane[byte];
        if (!selected) continue;
        const uint8_t returnPulse = returnsEnabled ? inFlightReturnPlane[byte] : 0;
        const uint8_t linearPulse = selected & static_cast<uint8_t>(~returnPulse);
        uint8_t reached = 0;
        for (uint8_t bit = 0; bit < 8; ++bit) {
          const uint8_t mask = static_cast<uint8_t>(0x80u >> bit);
          if (!(linearPulse & mask)) continue;
          auto& budget = budgets[8 * offset + bit];
          // Proven by unchanged target + fixed grain + the recorded full batch.
          // Every selected linear budget is at least frames; no clamp or per-pixel
          // total accounting is needed on this path.
          budget -= frames;
          if (!budget) reached |= mask;
        }
        uint8_t clearPending = reached | returnPulse;
        if (returnByteEligible(byte)) {
          deliveredPlane[byte] |= linearPulse;
          if (reached || returnPulse) {
            uint8_t extras[4];
            copyBudgets(extras, returnCounters + 4 * byte, sizeof(extras));
            uint8_t ready = returnReadyPlane[byte];
            for (uint8_t bit = 0; bit < 8; ++bit) {
              const uint8_t mask = static_cast<uint8_t>(0x80u >> bit);
              if (returnPulse & mask) {
                accountReturn(frames, newPlane[byte] & mask);
                setReturnDebt(extras, bit, 0);
                ready &= static_cast<uint8_t>(~mask);
              } else if ((reached & mask) && getReturnDebt(extras, bit)) {
                ready |= mask;
                clearPending &= static_cast<uint8_t>(~mask);
              }
            }
            if (returnPulse) copyBudgets(returnCounters + 4 * byte, extras, sizeof(extras));
            returnReadyPlane[byte] = ready;
          }
        }
        if (clearPending) nextPending -= countBits(clearPending);
        updatePendingByte(byte, 0, clearPending);
      }
      copyBudgets(remaining + 8 * base, budgets, count * 8);
    }
    pixelsPending = nextPending;
    framesRemaining -= preparedPixels * frames;
    return preparedPixels != 0;
  }

  static void copyBudgets(uint8_t* destination, const uint8_t* source, size_t count) {
    // Pinned Arduino uses -fno-builtin-memcpy. Explicit builtins let these small
    // budget working-set copies inline while preserving unaligned byte-copy
    // semantics; no wider pointer casts or additional storage are required.
#if defined(__GNUC__) || defined(__clang__)
    __builtin_memcpy(destination, source, count);
#else
    std::memcpy(destination, source, count);
#endif
  }

  static void replaceBudget(uint8_t& budget, uint8_t next, uint32_t& pending, uint32_t& frames) {
    pending -= budget != 0;
    frames -= budget;
    budget = next;
    pending += budget != 0;
    frames += budget;
  }

  void updatePendingByte(size_t byte, uint8_t set, uint8_t clear) {
    // Budget updates already identify zero crossings. Touch PSRAM at most
    // once per changed byte, and never for bytes whose pending bits stay put.
    if (set | clear) pendingPlane[byte] = (pendingPlane[byte] & static_cast<uint8_t>(~clear)) | set;
  }

  bool completeLegacy(uint8_t frames) {
    const uint32_t before = framesRemaining;
    uint32_t nextPending = pixelsPending;
    uint32_t nextFrames = framesRemaining;
    for (size_t byte = 0; byte < bytes; ++byte) {
      const uint8_t selected = oldPlane[byte] ^ newPlane[byte];
      const uint8_t matching = static_cast<uint8_t>(~(target[byte] ^ newPlane[byte]));
      const uint8_t eligible = selected & matching;
      if (!eligible) continue;
      uint8_t budgets[8];
      uint8_t clearPending = 0;
      copyBudgets(budgets, remaining + 8 * byte, sizeof(budgets));
      for (uint8_t bit = 0; bit < 8; ++bit) {
        if (!(eligible & (0x80u >> bit))) continue;
        auto& budget = budgets[bit];
        if (!budget) continue;
        const uint8_t consumed = std::min(budget, frames);
        budget -= consumed;
        nextFrames -= consumed;
        if (!budget) {
          --nextPending;
          clearPending |= static_cast<uint8_t>(0x80u >> bit);
        }
      }
      updatePendingByte(byte, 0, clearPending);
      copyBudgets(remaining + 8 * byte, budgets, sizeof(budgets));
    }
    pixelsPending = nextPending;
    framesRemaining = nextFrames;
    return framesRemaining < before;
  }

  bool completeHistory(uint8_t frames) {
    bool helpedTarget = false;
    uint32_t nextPending = pixelsPending;
    uint32_t nextFrames = framesRemaining;
    alignas(uint32_t) uint8_t budgets[kBudgetChunkBytes];
    for (size_t base = 0; base < bytes; base += kPlaneChunkBytes) {
      const size_t count = std::min(kPlaneChunkBytes, bytes - base);
      uint8_t anySelected = 0;
      for (size_t offset = 0; offset < count; ++offset)
        anySelected |= oldPlane[base + offset] ^ newPlane[base + offset];
      if (!anySelected) continue;
      copyBudgets(budgets, remaining + 8 * base, count * 8);
      for (size_t offset = 0; offset < count; ++offset) {
        const size_t byte = base + offset;
        const uint8_t selected = oldPlane[byte] ^ newPlane[byte];
        // Mixed chunks can contain entire HOLD bytes. They received no dose,
        // even when an in-flight submission assigned them a new target budget.
        if (!selected) continue;
        const uint8_t matching = static_cast<uint8_t>(~(target[byte] ^ newPlane[byte]));
        uint8_t setPending = 0, clearPending = 0;
        for (uint8_t bit = 0; bit < 8; ++bit) {
          const uint8_t mask = static_cast<uint8_t>(0x80u >> bit);
          if (!(selected & mask)) continue;
          auto& budget = budgets[8 * offset + bit];
          // Only a zero crossing changes the pending count. Account for the
          // delivered delta directly, retaining saturation in both directions.
          if (matching & mask) {
            const uint8_t consumed = std::min(budget, frames);
            if (!consumed) continue;
            budget -= consumed;
            nextFrames -= consumed;
            if (!budget) {
              --nextPending;
              clearPending |= mask;
            }
            helpedTarget = true;
          } else {
            const uint8_t added = std::min<uint8_t>(historyLimit - budget, frames);
            if (!added) continue;
            if (!budget) {
              ++nextPending;
              setPending |= mask;
            }
            budget += added;
            nextFrames += added;
          }
        }
        updatePendingByte(byte, setPending, clearPending);
      }
      copyBudgets(remaining + 8 * base, budgets, count * 8);
    }
    pixelsPending = nextPending;
    framesRemaining = nextFrames;
    return helpedTarget;
  }

  size_t bytes = 0;
  uint8_t* remaining = nullptr;
  uint8_t* target = nullptr;
  uint8_t* oldPlane = nullptr;
  uint8_t* newPlane = nullptr;
  uint8_t* pendingPlane = nullptr;
  uint8_t* returnCounters = nullptr;
  uint8_t* deliveredPlane = nullptr;
  uint8_t* returnReadyPlane = nullptr;
  uint8_t* inFlightReturnPlane = nullptr;
  uint32_t pixelsPending = 0;
  uint32_t framesRemaining = 0;
  xuesuPulseLab::BudgetMode budgetMode = xuesuPulseLab::BudgetMode::Legacy;
  uint8_t historyLimit = 0;
  uint8_t fixedBatch = 0;
  bool fixedBatchValid = false;
  bool returnsEnabled = false;
  uint8_t returnBlackFrames = 0;
  uint8_t returnWhiteFrames = 0;
  size_t returnStartByte = 0;
  size_t returnRowBytes = 0;
  uint32_t returnBlackDelivered = 0;
  uint32_t returnWhiteDelivered = 0;
  bool prepared = false;
  bool preparedTargetChanged = false;
  bool lastCompleteFast = false;
  uint8_t preparedFrames = 0;
  uint32_t preparedPixels = 0;
};

#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC pop_options
#endif

}  // namespace freeink::xuesuPulse
