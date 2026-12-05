"""Verify the calibrated portrait chart at the controller's physical wire positions."""

import unittest

from test_reading_ui_regressions import ROOT, run_cpp


class ResponseChartTests(unittest.TestCase):
    def test_patch_histories_references_and_progress(self):
        run_cpp(r'''
#include "XuesuResponseChart.h"
#include <algorithm>
#include <array>
#include <cassert>
#include <set>
#include <string>
namespace chart = freeink::xuesuResponseChart;

// Independently address each selector as a bit number in the MSB-first OLD/NEW stream.
static unsigned selector(const uint8_t* oldWire, const uint8_t* newWire, unsigned x, unsigned y) {
  const auto bit = x * 400 + 399 - y;
  const uint8_t mask = 0x80 >> (bit % 8);
  return ((oldWire[bit / 8] & mask) ? 2u : 0u) + ((newWire[bit / 8] & mask) ? 1u : 0u);
}

int main() {
  std::array<uint8_t, chart::kPlaneBytes + 2> old{};
  std::array<uint8_t, chart::kPlaneBytes + 2> next{};
  std::array<std::string, chart::kPatchCount> histories;
  std::array<unsigned, chart::kPatchCount> black{}, white{};
  unsigned extendedSteps = 0;
  for (unsigned step = 0; step < chart::kStepCount; ++step) {
    const bool extended = chart::encodeStep(step, old.data() + 1, next.data() + 1);
    auto at = [&](unsigned x, unsigned y){ return selector(old.data() + 1, next.data() + 1, x, y); };
    const unsigned reference = step < 5 ? 2 : 3;
    assert(at(16,16) == reference && at(283,16) == reference &&
           at(16,383) == reference && at(283,383) == reference);
    assert(at(8,8) == reference && at(10,10) == 3 && at(35,16) == reference && at(264,16) == 3);
    assert(at(44,16) == 3 && at(51,16) == reference && at(60,16) == 3);
    assert(at(7,77) == reference && at(100,349) == reference);
    for (unsigned tick = 0; tick < 20; ++tick) {
      assert(at(23+13*tick,361) == ((tick <= step && step < tick + 5) ? 2 : 3));
    }
    bool anyB12 = false;
    for (unsigned patch = 0; patch < chart::kPatchCount; ++patch) {
      const unsigned x = 12 + 46*(patch%6), y = 40 + 40*(patch/6);
      const char action = chart::actionAt(patch, step);
      assert(action == 'b' || action == 'B' || action == 'w' || action == '.');
      histories[patch] += action;
      anyB12 |= action == 'B';
      const unsigned code = action == 'b' ? 2 : action == 'B' ? 1 : action == 'w' ? 0 : 3;
      for (unsigned dy = 0; dy < 24; ++dy) {
        for (unsigned dx = 0; dx < 44; ++dx) {
          assert(at(x+dx,y+dy) == (dx < 7 ? reference : dx >= 10 && dx <= 33 ? code : 3));
        }
      }
      assert(at(x+20,y-1) == 3 && at(x+20,y+24) == 3);
      if (action == 'b' || action == 'B') { black[patch] += action == 'B' ? 12 : 6; white[patch] = 0; }
      if (action == 'w') { white[patch] += 8; black[patch] = 0; }
      assert(black[patch] <= 30 && white[patch] <= 40);
    }
    assert(anyB12 == extended);
    extendedSteps += extended;
    assert(!old.front() && !old.back() && !next.front() && !next.back());
  }
  assert(extendedSteps > 1 && extendedSteps < chart::kStepCount);
  assert(!chart::encodeStep(chart::kStepCount, old.data() + 1, next.data() + 1));
  assert(std::all_of(old.begin()+1, old.end()-1, [](uint8_t v){return v==0xff;}));
  assert(std::all_of(next.begin()+1, next.end()-1, [](uint8_t v){return v==0xff;}));
  std::set<std::string> training, validation;
  for (unsigned i = 0; i < histories.size(); ++i) {
    auto& seq = histories[i];
    seq.erase(0, seq.find_first_not_of('.'));
    (chart::heldOut(i) ? validation : training).insert(seq);
  }
  assert(training.size() == 36 && validation.size() == 6);
  for (auto& seq : validation) assert(training.count(seq) == 0);
  assert(std::string(chart::kChartId) == "response_v2");
  for (auto seq : {"bB","bbB","bbbB","bbb","bbbb","bbbbb","Bbb","Bbbb"}) assert(training.count(seq));
  for (auto seq : {"bbw","bb...w","bbbbbw","bbbbb...w","bbbbb........w"}) assert(training.count(seq));
  for (auto seq : {"bbbbbwb","bbbbbwwb","bbbbbwwwwwb","bbbbbwwwww.b","bbbbbwwwww...b",
                   "bbbbbwwwww........b","bb.b","bb........b","bbbbbww.w","bbbbbww........w",
                   "bbbbb........","bbbbbwwwww........","bb........B"}) assert(training.count(seq));
  for (auto seq : {"bbbbbwwbB","bb.....w","bbbbbwww.....b"}) assert(validation.count(seq));
}
''', include_dirs=[ROOT / 'src/bringup'])
