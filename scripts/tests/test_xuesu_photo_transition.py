"""Check panel pulse selectors against independent per-pixel dose histories."""

from pathlib import Path
import unittest

from test_reading_ui_regressions import ROOT, run_cpp


BRINGUP = ROOT / 'src/bringup'

COMMON = r'''
#include "XuesuPhotoTransition.h"
#include <algorithm>
#include <array>
#include <cassert>
#include <cstdint>
#include <vector>
namespace tr = freeink::xuesuPhotoTransition;
using Bytes = std::vector<uint8_t>;
static bool at(const uint8_t* data, int bit) { return (data[bit/8] & (0x80 >> (bit%8))) != 0; }
'''

HARNESS = COMMON + r'''
static uint32_t eligiblePhotoMask(bool black, const uint8_t* clip) {
  uint32_t mask = 0;
  for (unsigned f = 0; f < 17; ++f) {
    if (tr::eligibleTransition(black, clip + ((f + 16) % 17) * 15000, clip + f * 15000)) mask |= 1u << f;
  }
  return mask;
}

static void verify(const Bytes& clip, bool boostBlack, uint32_t eligible, bool realClip) {
  Bytes previous(60000, 1), upperDose(60000, 40), lowerDose(60000, 40);
  const uint8_t* history[6]{};
  uint8_t slots = 0;
  Bytes old(15000, 0), next(15000, 0);
  int crownBlack = 0, crownWhite = 0;
  for (int step = 0; step < 39; ++step) {
    const bool warmup = step < 5;
    const int frame = warmup ? 0 : (step - 4) % 17;
    for (int i = 5; i; --i) history[i] = history[i-1];
    history[0] = clip.data() + frame * 15000;
    const bool allowed = !warmup && ((eligible >> frame) & 1);
    slots = static_cast<uint8_t>((slots << 1) | allowed);
    const bool hasBoost = tr::encode(boostBlack, history, old.data(), next.data(), slots);
    bool expectedBoost = false;
    for (int y = 0; y < 200; ++y) {
      for (int x = 0; x < 300; ++x) {
        const int pixel = y * 300 + x;
        const bool white = at(history[0], (299-x) * 400 + 200 + y);
        const bool changed = previous[pixel] != white;
        if (changed) upperDose[pixel] = lowerDose[pixel] = 0;
        previous[pixel] = white;
        const int limit = white ? 40 : 30;
        const int ordinary = white ? 8 : 6;
        for (int lower = 0; lower <= 1; ++lower) {
          const int bit = x*400 + 399 - (200*lower + y);
          const int selector = 2*at(old.data(), bit) + at(next.data(), bit);
          uint8_t& charged = (lower ? lowerDose : upperDose)[pixel];
          const bool doubled = lower && allowed && changed && (white != boostBlack);
          const int expected = charged == limit ? 3 : doubled ? 1 : white ? 0 : 2;
          assert(selector == expected);
          if (selector != 3) charged += ordinary * (1 + doubled);
          assert(charged <= limit);
          expectedBoost |= doubled;
          if (lower && selector == 1 && step == 21 && x >= 115 && x < 260 && y < 95) ++crownBlack;
          if (lower && selector == 1 && step == 20 && x >= 130 && x < 260 && y < 75) ++crownWhite;
        }
      }
    }
    assert(hasBoost == expectedBoost);
  }
  if (realClip && boostBlack) assert(crownBlack == 7564);
  if (realClip && !boostBlack) assert(crownWhite == 4609);
}

struct PixelHistory {
  bool white = true;
  bool boosted = false;
  bool suppressed = false;
  int age = 5, referenceDose = 40, candidateDose = 40;
};
struct LoopCounts {
  unsigned suppressed = 0, affectedBlack = 0, firstBlack = 0, extendedFrames = 0, doubled = 0;
};

static void verifyCalibrated(const Bytes& clip, int frames, bool realMovie) {
  const auto source = [&](int f) { return clip.data() + f * 15000; };
  std::vector<PixelHistory> pixels(60000);
  Bytes old(15000), next(15000);
  const uint8_t* targets[6]{};
  uint8_t eligibleSlots = 0;
  std::array<LoopCounts, 3> counts{};
  for (int step = 0; step < 5 + 2 * frames; ++step) {
    const bool warmup = step < 5;
    const int frame = warmup ? 0 : (step - 4) % frames;
    const uint8_t* future1 = warmup ? nullptr : source((frame+1) % frames);
    const uint8_t* future2 = warmup ? nullptr : source((frame+2) % frames);
    for (int h = 5; h > 0; --h) targets[h] = targets[h-1];
    targets[0] = source(frame);

    LoopCounts& count = counts[warmup ? 0 : 1+(step-5)/frames];
    unsigned firstBlack = 0;
    for (int pos = 0; pos < 60000; ++pos) {
      const int native = (299-pos%300)*400 + 200 + pos/300;
      firstBlack += pixels[pos].white && !at(targets[0], native);
    }
    const bool extended = !warmup && firstBlack >= 5000;
    eligibleSlots = static_cast<uint8_t>((eligibleSlots << 1) | extended);
    assert(tr::encodeCalibrated(targets, future1, future2, old.data(), next.data(), eligibleSlots) == extended);
    count.firstBlack += firstBlack;
    count.extendedFrames += extended;
    for (int pos = 0; pos < 60000; ++pos) {
      const int x = pos%300, y = pos/300;
      const int native = (299-x)*400 + 200+y;
      const bool white = at(targets[0], native);
      auto& state = pixels[pos];
      if (white != state.white) {
        count.affectedBlack += !white && state.suppressed;
        state = {white, !white && extended, false, 0, 0, 0};
      }
      // The old v18 lower half received up to 30 black or 40 white scans in a run.
      // Use its delivered dose to predict the new upper plane independently of the encoder.
      const int limit = white ? 40 : 30;
      const bool doubled = state.boosted && state.age == 0;
      const int reference = state.referenceDose == limit ? 3 : doubled ? 1 : white ? 0 : 2;
      const bool suppress = reference == 0 && state.age >= 2 && !warmup &&
                            (!at(future1, native) || !at(future2, native));
      state.suppressed |= suppress;
      for (int half = 0; half < 2; ++half) {
        const int wire = x*400 + 399 - (200*half + y);
        const int selector = 2*at(old.data(),wire) + at(next.data(),wire);
        assert(selector == (half == 1 && suppress ? 3 : reference));
        int& dose = half == 1 ? state.candidateDose : state.referenceDose;
        if (selector != 3) dose += doubled ? 12 : white ? 8 : 6;
        assert(dose <= limit);
      }
      count.suppressed += suppress;
      count.doubled += doubled;
      ++state.age;
    }
  }
  assert(counts[0].suppressed == 0 && counts[0].doubled == 0);
  assert(counts[1].suppressed && counts[2].suppressed);
  if (realMovie) {
    // Independent counts over the SHA-verified 300 native frames, including seam lookahead.
    assert(counts[0].firstBlack == 43358);
    assert(counts[1].suppressed == 277470 && counts[2].suppressed == 278163);
    assert(counts[1].affectedBlack == 189850 && counts[2].affectedBlack == 190473);
    for (int i = 1; i <= 2; ++i) {
      assert(counts[i].firstBlack == 723928 && counts[i].extendedFrames == 47 && counts[i].doubled == 425583);
    }
  }
}

static void verifyBlackHistoryWhite(const Bytes& clip, int frames, bool realMovie, bool areaGate = false) {
  // Decode both physical halves and advance a scalar previous-color/run-length
  // model independently from the five packed bitplanes used by the firmware.
  struct Pixel { bool white = true, doubled = false; int run = 5; };
  std::vector<Pixel> pixels(60000);
  const uint8_t* targets[6]{};
  Bytes old(15000), next(15000);
  unsigned boosted[3]{}, repaid[3]{}, extendedFrames[3]{}, reversals[3]{};
  std::array<unsigned, 5> priorBlack{};
  bool previousExtended = false;
  for (int step = 0; step < 5 + 2*frames; ++step) {
    const int frame = step < 5 ? 0 : (step-4) % frames;
    const int loop = step < 5 ? 0 : 1 + (step-5)/frames;
    for (int i = 5; i; --i) targets[i] = targets[i-1];
    targets[0] = clip.data() + frame*15000;
    unsigned candidates = 0;
    if (areaGate) {
      for (int pos = 0; pos < 60000; ++pos) {
        if (!pixels[pos].white && pixels[pos].run >= 3 && at(targets[0], (299-pos%300)*400 + 200 + pos/300))
          ++candidates;
      }
    }
    const bool gateOpen = !areaGate || candidates >= tr::kMinimumHistoryWhitePixels;
    const bool extended = areaGate ? tr::encodeAreaBlackHistoryWhite(targets, old.data(), next.data(), previousExtended)
                                   : tr::encodeBlackHistoryWhite(targets, old.data(), next.data());
    previousExtended = extended;
    unsigned extendedPixels = 0;
    for (int y = 0; y < 200; ++y) {
      for (int x = 0; x < 300; ++x) {
        auto& pixel = pixels[y*300+x];
        const bool white = at(targets[0], (299-x)*400+200+y);
        if (white != pixel.white) {
          pixel.doubled = gateOpen && white && pixel.run >= 3;
          if (white) {
            ++priorBlack[std::min(pixel.run, 4)];
            ++reversals[loop];
          }
          pixel.white = white;
          pixel.run = 0;
        }
        const int base = pixel.run >= 5 ? 3 : white ? 0 : 2;
        const bool first = pixel.doubled && pixel.run == 0;
        const bool second = pixel.doubled && pixel.run == 1;
        for (int half = 0; half < 2; ++half) {
          const int bit = x*400 + 399 - 200*half - y;
          const int selector = 2*at(old.data(),bit) + at(next.data(),bit);
          const int expected = half == 1 && first ? 1 : half == 1 && second ? 3 : base;
          assert(selector == expected);
        }
        extendedPixels += first;
        repaid[loop] += second;
        ++pixel.run;
      }
    }
    assert(extended == (extendedPixels != 0));
    extendedFrames[loop] += extended;
    boosted[loop] += extendedPixels;
    if (realMovie && frame == 18) assert(extendedPixels == 5927);
  }
  assert(extendedFrames[0] == 0 && repaid[0] == 0);
  for (int blackRun = 1; blackRun <= 4; ++blackRun) assert(priorBlack[blackRun] > 0);
  if (realMovie) {
    for (int loop : {1, 2}) {
      assert(reversals[loop] == 723928 && extendedFrames[loop] == (areaGate ? 28 : 264));
    }
    if (areaGate) {
      assert(boosted[1] == 276490 && boosted[2] == 276490);
      assert(repaid[1] == 242632 && repaid[2] == 248161);
    } else {
      assert(boosted[1] == 487256 && boosted[2] == 486744);
      assert(repaid[1] == 413239 && repaid[2] == 418274);
    }
  }
}

static void verifyFullArea(const Bytes& clip, int frames) {
  constexpr int pixelCount = 400*300;
  // Source coordinates are native landscape. The physical transport reverses
  // the complete bitstream, including rows, bytes and individual pixels.
  Bytes blackRun(pixelCount), whiteRun(pixelCount, 5), priorW16(pixelCount);
  Bytes old(15000), next(15000);
  const uint8_t* targets[6]{};
  bool previousExtended = false;
  for (int step = 0; step < 5 + 2*frames; ++step) {
    const int frame = step < 5 ? 0 : (step-4) % frames;
    for (int i = 5; i; --i) targets[i] = targets[i-1];
    targets[0] = clip.data() + frame*15000;
    unsigned candidates = 0;
    for (int pos = 0; pos < pixelCount; ++pos)
      if (blackRun[pos] >= 3 && at(targets[0],pos)) ++candidates;
    const bool gate = candidates >= 5000;
    const bool extended = tr::encodeFullAreaBlackHistoryWhite(targets,old.data(),next.data(),previousExtended);
    assert(extended == gate);
    for (int pos = 0; pos < pixelCount; ++pos) {
      const bool white = at(targets[0],pos);
      const bool doubled = gate && white && blackRun[pos] >= 3;
      int selector = 3;
      if (doubled) selector = 1;
      else if (white && whiteRun[pos] < 5 && !priorW16[pos]) selector = 0;
      else if (!white && blackRun[pos] < 5) selector = 2;
      const int wire = pixelCount-1-pos;
      assert((2*at(old.data(),wire) + at(next.data(),wire)) == selector);
      priorW16[pos] = doubled;
      whiteRun[pos] = white ? std::min<int>(whiteRun[pos]+1,5) : 0;
      blackRun[pos] = white ? 0 : std::min<int>(blackRun[pos]+1,5);
    }
    previousExtended = extended;
  }
}
'''


class PhotoTransitionTests(unittest.TestCase):
    def test_per_pixel_dose_and_crop_ignore_unselected_half(self):
        run_cpp(HARNESS + r'''
int main() {
  Bytes clip(17 * 15000, 0);
  for (int f = 0; f < 17; ++f) {
    for (int y = 0; y < 300; ++y) {
      for (int x = 0; x < 400; ++x) {
        // The left half deliberately disagrees; mixed run lengths cross byte boundaries.
        const bool white = x < 200 ? (f & 1) : (f + y / 9 + x / 7) % (3 + (x + y) % 13) < 6;
        if (white) clip[f*15000 + y*50 + x/8] |= 0x80 >> (x%8);
      }
    }
  }
  for (bool black : {false, true}) {
    for (uint32_t mask : {0u, 0x1ffffu, 0x1249u}) verify(clip, black, mask, false);
  }
  verifyCalibrated(clip, 17, false);
  verifyBlackHistoryWhite(clip, 17, false);
  verifyBlackHistoryWhite(clip, 17, false, true);
  verifyFullArea(clip, 17);
  // Exactly one transition at threshold in the cropped area, with an opposite full seam transition.
  std::fill(clip.begin(),clip.end(), 0xff);
  for (int px = 0; px < 5000; ++px) clip[(px/200)*50 + 25 + (px%200)/8] &= ~(0x80 >> (px%8));
  assert(eligiblePhotoMask(true, clip.data()) == 1);
  assert(eligiblePhotoMask(false, clip.data()) == 2);
  clip[25] |= 0x80;
  assert(eligiblePhotoMask(true, clip.data()) == 0);
  assert(eligiblePhotoMask(false, clip.data()) == 0);
}
''', include_dirs=[BRINGUP])

    def test_full_area_threshold_and_controller_corners(self):
        run_cpp(COMMON + r'''
int main() {
  static_assert(tr::kMinimumHistoryWhitePixels == 5000);
  Bytes black(15000), first(15000), old(15000), next(15000);
  // 2,499 in the left half and 2,500 in the right, including opposite corners.
  for (int i = 0; i < 4999; ++i) {
    const int offset = (i/2)/200*400 + (i/2)%200;
    const int pos = i%2 ? offset : 119999-offset;
    first[pos/8] |= 0x80 >> (pos%8);
  }
  const uint8_t* targets[6] = {first.data(),black.data(),black.data(),black.data(),black.data(),black.data()};
  auto encode = [&](bool previous) {
    return tr::encodeFullAreaBlackHistoryWhite(targets,old.data(),next.data(),previous);
  };
  auto selector = [&](int source) {
    return 2*at(old.data(),119999-source) + at(next.data(),119999-source);
  };
  assert(!encode(false) && selector(0)==0 && selector(119999)==0);
  first[49] |= 1;  // top right native corner, only this pixel crosses the threshold
  targets[3] = nullptr;
  assert(!encode(false) && selector(399)==0);
  targets[3] = black.data();
  assert(encode(false) && selector(0)==1 && selector(399)==1 && selector(119999)==1);
  assert(selector(299*400)==3);
  targets[1] = first.data(); // second white bypasses W8 only after a delivered W16
  assert(!encode(true) && selector(399)==3);
  assert(!encode(false) && selector(399)==0);
}
''', include_dirs=[BRINGUP])

    def test_area_gate_needs_three_black_frames_and_repays_only_delivered_extensions(self):
        run_cpp(r'''
#include "XuesuPhotoTransition.h"
#include <algorithm>
#include <cassert>
#include <vector>
namespace tr = freeink::xuesuPhotoTransition;
using Bytes = std::vector<uint8_t>;
int main() {
  const size_t gate = tr::kMinimumHistoryWhitePixels;
  Bytes black(15000, 0), first(15000, 0), old(15000), next(15000);
  // Every ignored native pixel also turns white; none may contribute to the threshold.
  for (size_t row = 0; row < 300; ++row) std::fill_n(first.begin() + row*50, 25, 0xff);
  auto whiten = [&](size_t pos) { first[(pos/200)*50 + 25 + (pos%200)/8] |= 0x80 >> (pos%8); };
  for (size_t pos = 0; pos < gate-1; ++pos) whiten(pos);
  const uint8_t* targets[6] = {first.data(), black.data(), black.data(), black.data(), black.data(), black.data()};
  auto encode = [&](bool previous) { return tr::encodeAreaBlackHistoryWhite(targets, old.data(), next.data(), previous); };
  auto lower = [&]() {
    const int wire = 299*400+199;  // first selected native pixel in lower physical half
    const uint8_t mask = 0x80 >> (wire%8);
    return 2*bool(old[wire/8] & mask) + bool(next[wire/8] & mask);
  };
  assert(!encode(false) && lower() == 0);  // threshold minus one: regular first W8
  targets[1] = first.data();
  assert(!encode(false) && lower() == 0);  // regular second W8 was not prepaid
  targets[1] = black.data();
  whiten(gate-1);
  targets[3] = nullptr;
  assert(!encode(false) && lower() == 0);  // 2 black frames with white initial history
  targets[3] = black.data();
  assert(encode(false) && lower() == 1);   // exact threshold: W16
  targets[1] = first.data();
  assert(!encode(true) && lower() == 3);   // actual W16 followed by eligible-area count zero
  targets[2] = first.data();
  assert(!encode(false) && lower() == 0);  // third white goes back to W8
}
''', include_dirs=[BRINGUP])

    def test_bundled_photo_profiles_and_crown_against_real_clip_when_available(self):
        local = ROOT / '.pio/xuesu-local-include'
        if not all((local / name).is_file()
                   for name in ('XuesuPulseBuiltinClip.generated.h', 'XuesuPulseClipTail.generated.h')):
            self.skipTest('local Bad Apple fixture unavailable')
        run_cpp(HARNESS + r'''
#include "XuesuPulseBuiltinClip.h"
int main() {
  namespace clip = freeink::xuesuPulseClip;
  Bytes frames(clip::frameCount * clip::frameBytes);
  assert(clip::decode(frames.data(), frames.size()));
  for (bool black : {false, true}) {
    const uint32_t mask = eligiblePhotoMask(black, frames.data());
    assert(mask == (black ? 0x1c001u : 0x18001u));
    verify(frames, black, mask, true);
  }
  frames.resize(clip::longFrameCount * clip::frameBytes);
  assert(clip::decodeLong(frames.data(), frames.size()));
  unsigned eligible = 0;
  for (size_t f = 0; f < clip::longFrameCount; ++f) {
    const size_t previous = (f + clip::longFrameCount - 1) % clip::longFrameCount;
    eligible += tr::eligibleTransition(true, frames.data() + previous * clip::frameBytes,
                                       frames.data() + f * clip::frameBytes);
  }
  assert(eligible == 47);
  verifyCalibrated(frames, clip::longFrameCount, true);
  verifyBlackHistoryWhite(frames, clip::longFrameCount, true);
  verifyBlackHistoryWhite(frames, clip::longFrameCount, true, true);
  verifyFullArea(frames, clip::longFrameCount);
}
''', include_dirs=[BRINGUP, local], defines=['FREEINK_DEVICE_XUESU_300=1', 'CROSSMUX_XUESU_PULSE_LAB=1'],
                extra_sources=[BRINGUP / 'XuesuPulseBuiltinClip.cpp'])
