"""Compare the live-page v22 selectors with independent pixel and elapsed-time histories."""

import unittest

from test_reading_ui_regressions import ROOT, run_cpp


class XuesuFastPageTest(unittest.TestCase):
    def test_threshold_dwell_reset_and_irregular_page_sequence(self):
        run_cpp(r'''
#include "XuesuFastPage.h"
#include "XuesuPhotoTransition.h"
#include <algorithm>
#include <array>
#include <cassert>
#include <cstdint>
#include <vector>

namespace page = freeink::xuesuFastPage;
constexpr size_t pixels = page::kPlaneBytes * 8;
using Plane = std::array<uint8_t, page::kPlaneBytes>;
using Storage = std::array<uint8_t, page::kHistoryBytes>;

bool bit(const Plane& frame, size_t i) { return frame[i/8] & (0x80 >> (i%8)); }
void set(Plane& frame, size_t i) { frame[i/8] |= 0x80 >> (i%8); }
int selector(const page::Transition& t, size_t i) {
  const uint8_t mask = 0x80 >> (i%8);
  return 2 * bool(t.oldByte(i/8) & mask) + bool(t.newByte(i/8) & mask);
}

int main() {
  static_assert(page::kMinimumHistoryWhitePixels == freeink::xuesuPhotoTransition::kMinimumHistoryWhitePixels);
  static_assert(pixels == 120000 && page::kHistoryBytes == 30000);
  Storage storage;
  page::History history;
  // Seed with black just before a millis() wrap. Retried and abandoned plans
  // do not advance its age or count as committed pages.
  const uint32_t start = UINT32_MAX - 110;
  history.reset(storage.data(),start);
  Plane old{}, target{};
  for (size_t i=0;i<4999;++i) set(target,(i*17)%pixels);
  assert(!history.plan(old.data(),target.data(),start+300).extended);
  set(target,119999);
  assert(!history.plan(old.data(),target.data(),start+299).extended);
  const auto exact=history.plan(old.data(),target.data(),start+300);
  assert(exact.extended && selector(exact,119999)==1 && selector(exact,1)==3);
  assert(history.plan(old.data(),nullptr,start+600).extended);
  history.reset(storage.data(),start+700);
  assert(!history.plan(old.data(),nullptr,start+701).extended);

  // Mix newly black/continuously black regions in interleaved byte lanes.
  // Seed with white; 3/8 of the panel goes black, then a further 1/8.
  history.reset(storage.data(),0);
  old.fill(0xff);
  target.fill(0x1f);
  history.commit(old.data(),10); old=target;
  target.fill(0x0f);
  history.commit(old.data(),165); old=target;
  // Same hardware history but all pixels less than 300 ms old and only two pages.
  assert(!history.plan(old.data(),nullptr,309).extended);
  auto mixed=history.plan(old.data(),nullptr,311);
  assert(mixed.extended && mixed.oldByte(0)==0x0f && mixed.newByte(0)==0xef);

  // Independent scalar oracle. Seed, complete, change, retry, and reset the
  // baseline at irregular times. No page sequence or target is known in advance.
  uint32_t tick=UINT32_MAX-1100;
  old.fill(0);
  std::vector<unsigned> blackPages(pixels,1);
  std::vector<uint32_t> blackSince(pixels,tick);
  history.reset(storage.data(),tick);
  const uint32_t gaps[]={17,299,2,105,330,35,80,8,17,40};
  for (unsigned n=0;n<75;++n) {
    tick+=gaps[n%10];
    target.fill(0);
    const bool useWhiteTarget=n%17==8;
    size_t eligible=0;
    for(size_t i=0;i<pixels;++i) {
      if (useWhiteTarget || ((n+i%11)/(2+i%6)%2) || ((i/101+n*7)%19==1)) set(target,i);
      if(bit(target,i) && blackPages[i] && (blackPages[i]>=3 || tick-blackSince[i]>=300)) ++eligible;
    }
    // An uncommitted attempt at displaying another page must have no effect.
    (void)history.plan(old.data(),nullptr,tick-1);
    const auto tr=history.plan(old.data(),useWhiteTarget ? nullptr : target.data(),tick);
    assert(tr.extended==(eligible>=5000));
    for(size_t i=0;i<pixels;++i) {
      const bool from=bit(old,i), to=bit(target,i);
      const bool mature=blackPages[i]>=3 || (blackPages[i] && tick-blackSince[i]>=300);
      const int expected=from==to ? 3 : (!to ? 2 : (tr.extended && mature));
      assert(selector(tr,i)==expected);
    }
    if(n%11==5 || old==target) continue; // rejected operation / redundant redraw
    tick+=n%5; // physical completion may lag planning
    if(n%13==12) {
      history.reset(storage.data(),tick); // full refresh establishes a new baseline
    } else {
      history.commit(old.data(),tick);
    }
    for(size_t i=0;i<pixels;++i) {
      if(bit(target,i)) {blackPages[i]=0;continue;}
      if(!blackPages[i] || n%13==12) {blackSince[i]=tick;blackPages[i]=0;}
      ++blackPages[i];
    }
    old=target;
  }
}
''', include_dirs=[ROOT / 'include', ROOT / 'src/bringup'])
