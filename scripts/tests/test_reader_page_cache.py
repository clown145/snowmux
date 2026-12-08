"""Compile the production cache and render-task loop against small host seams."""
from pathlib import Path
import unittest

from test_reading_ui_regressions import method, run_cpp

ROOT = Path(__file__).resolve().parents[2]
READER = ROOT / 'src/activities/reader/EpubReaderActivity.cpp'


class ReaderPageCacheTest(unittest.TestCase):
    def test_complete_overlay_open_switch_and_stale_frame(self):
        source = READER.read_text()
        program = r"""
#include <algorithm>
#include <cassert>
#include <memory>
#include <Memory.h>
#define LOG_ERR(...) ((void)0)
struct RenderLock { ~RenderLock() {} };
struct Settings {char sdFontFamilyName[32]{};int fontPointSize=12;int sdFontFlashPreload=0;} SETTINGS;
struct Input {int resets=0;void resetHomeButtonInput(){++resets;}bool hasTouch()const{return false;}};
struct GfxRenderer {
  int stores=0,restores=0,cleans=0;
  bool storeBwBuffer(){++stores;return true;}
  void restoreBwBuffer(bool resync){assert(!resync);++restores;}
  void cleanupGrayscaleWithFrameBuffer(){++cleans;}
};
struct ReaderToolbarUi {
  struct Nav {int top=0;void reset(int index=0){top=index;}} value;
  explicit ReaderToolbarUi(GfxRenderer&) {}
  int begins=0;void begin(){++begins;}Nav& nav(){return value;}
};
struct FontPreview {int begins=0;void begin(const char*,int,bool){++begins;}};
struct EpubReaderActivity {
  enum class Overlay {None,Toolbar,Contents,Text,More};
  Overlay overlay=Overlay::None;
  Input mappedInput;GfxRenderer renderer;FontPreview fontPreview;
  std::unique_ptr<ReaderToolbarUi> toolbarUi;
  int focusedTool=-1,panelIndex=-1,more=0,renders=0,pushes=0,requests=0;
  bool section=true,pageBufferStale=false,panelCursorShown=false,panelHoldJumped=true,overlayPageStored=false;
  int currentTocIndex()const{return 3;}
  void buildMoreActions(){++more;}
  void settleOverlayRefresh(){}
  void renderOverlay(){++renders;}
  void pushOverlayRefresh(){++pushes;}
  void requestUpdate(){++requests;}
  void openOverlay(Overlay);
};
""" + method(source, 'void EpubReaderActivity::openOverlay(') + r"""
int main(){
  EpubReaderActivity reader;
  reader.openOverlay(EpubReaderActivity::Overlay::Contents);
  assert(reader.panelIndex==3 && reader.toolbarUi->nav().top==3);
  reader.openOverlay(EpubReaderActivity::Overlay::Text);
  assert(reader.panelIndex==0 && reader.fontPreview.begins==1);
  reader.openOverlay(EpubReaderActivity::Overlay::More);
  assert(reader.panelIndex==0 && reader.more==1);
  reader.openOverlay(EpubReaderActivity::Overlay::Toolbar);
  assert(reader.focusedTool==0 && reader.renders==4 && reader.pushes==4);
  assert(reader.renderer.stores==4 && reader.renderer.restores==3);
  assert(reader.toolbarUi->begins==1 && !reader.panelHoldJumped);
  reader.pageBufferStale=true;
  reader.openOverlay(EpubReaderActivity::Overlay::Text);
  assert(reader.requests==1 && reader.renders==4);
  reader.section=false;
  reader.openOverlay(EpubReaderActivity::Overlay::More);
  assert(reader.requests==2 && reader.renders==4 && reader.mappedInput.resets==6);
}
"""
        for a4 in (0, 1):
            run_cpp(program, include_dirs=(ROOT / 'lib/Memory',), defines=(f'FREEINK_DEVICE_EEGO_A4={a4}',))

    def test_cache_identity_cancellation_and_lifetime(self):
        source = READER.read_text()
        functions = '\n'.join(method(source, name) for name in (
            'bool EpubReaderActivity::pageCacheEligible(',
            'uint32_t EpubReaderActivity::idleRenderDelayMs(',
            'ReaderPageCacheKey EpubReaderActivity::pageCacheKey(',
            'int EpubReaderActivity::findPageCacheSlot(',
            'void EpubReaderActivity::freePageCache(',
            'void EpubReaderActivity::renderIdle(',
            'bool EpubReaderActivity::buildPageCacheSlot(',
        ))
        begin = source.index('  const auto key = pageCacheKey(section ?')
        end = source.index('\n#else', begin)
        consume = source[begin:end]
        render = method(source, 'bool EpubReaderActivity::renderContents(')
        begin = render.index('  const uint32_t missingCodepoint =')
        missing_glyph = render[begin:render.index('\n#else', begin)]
        program = r'''
#include <algorithm>
#include <array>
#include <cassert>
#include <cstring>
#include <memory>
#include <optional>
#include <vector>
#include "ReaderPageCache.h"
#include "CancelCheck.h"
#include "boards/XuesuRefreshProfile.h"
template<class F> struct ScopedCleanup {F fn;~ScopedCleanup(){fn();}};
struct ImageBlock {static void releaseRenderCache() {}};
int imageWarms=0;bool cancelImage=false;
#define ENABLE_CHINESE_VERSION 1
template<class... Args> void log(const char*,const char*,Args...) {}
#define LOG_ERR(...) log(__VA_ARGS__)
#define LOG_DBG(...) log(__VA_ARGS__)
unsigned long millis() { return 0; }
struct Manager {
  bool cancelled=false, switching=false;
  bool isSwitchPending() const {return switching;}
  bool idleRenderCancelled(uint32_t) const {return cancelled || switching;}
} activityManager;
struct Clippings {
  bool present=false;
  bool hasClippings() const { return present; }
} CLIPPINGS;
struct Settings {
  uint8_t textAntiAliasing=1, readingBackgroundEnabled=0, orientation=0, fakeBold=0;
  uint8_t readingGuideLineEnabled=0, readingGuideLineStyle=0;
  int8_t readingGuideLineOffset=0;
  bool grayReadingText=false;
  XuesuRefreshProfile profile=XuesuRefreshProfile::Clear;
  XuesuRefreshProfile xuesuRefreshProfile() const {return profile;}
  ReaderRenderSpec spec;
} SETTINGS;
namespace memory {
int allocations=0, live=0, failAt=0;
bool headroom=true;
size_t chargedBytes=0;
struct Free { void operator()(uint8_t* p) const {delete[] p; --live;} };
using ByteBuffer=std::unique_ptr<uint8_t,Free>;
bool psramHasHeadroom(size_t total,size_t,size_t) {chargedBytes=total; return headroom;}
ByteBuffer makePsramByteBufferUninitializedNoThrow(size_t n) {
  if (++allocations == failAt) return {};
  ++live; return ByteBuffer(new uint8_t[n]);
}
}
struct FontCacheManager {
  int clears=0;
  uint32_t missing=0;
  bool wantsScan=false, scanning=false, prepared=false;
  int scanned=0, prewarms=0, cancels=0, cancelScanAt=0;
  bool needsPrewarmScan(int) const {return wantsScan;}
  struct PrewarmScope {
    FontCacheManager& fonts;
    explicit PrewarmScope(FontCacheManager& f):fonts(f) {fonts.scanning=true; fonts.prepared=false;}
    void cancelScan() {++fonts.cancels; fonts.scanning=false;}
    void endScanAndPrewarm() {
      if(fonts.scanning) {++fonts.prewarms; fonts.prepared=true; fonts.scanning=false;}
    }
    ~PrewarmScope() {endScanAndPrewarm();}
  };
  void clearCache() {++clears;}
  void resetStats() {}
  uint32_t consumeMissingChineseCodepoint() {auto value=missing; missing=0; return value;}
};
struct GfxRenderer {
  enum RenderMode {BW, GRAYSCALE_LSB, GRAYSCALE_MSB};
  RenderMode mode=BW;
  std::array<uint8_t,16> frame;
  FontCacheManager fonts;
  bool inverted=false;
  GfxRenderer() {frame.fill(0xA5);}
  bool hasFrameBuffer() const {return true;}
  bool isInverted() const {return inverted;}
  bool supportsStripGrayscale() const {return false;}
  bool supportsTextOnlyCombinedBase() const {return true;}
  int getScreenWidth() const {return 16;}
  int getScreenHeight() const {return 8;}
  size_t getBufferSize() const {return frame.size();}
  uint8_t* getFrameBuffer() {return frame.data();}
  FontCacheManager* getFontCacheManager() {return &fonts;}
  RenderMode getRenderMode() const {return mode;}
  void setRenderMode(RenderMode m) {mode=m;}
  int getLineHeight(int,float) const {return 1;}
  int getFontAscenderSize(int) const {return 1;}
  struct FrameBufferLoan {explicit FrameBufferLoan(GfxRenderer&) {}};
  struct SyntheticBoldScope {SyntheticBoldScope(GfxRenderer&,uint8_t) {}};
};
constexpr int TAG_PageLine=1, TAG_PageBorderBox=5;
int renders=0, cancelAt=0;
struct Block {bool isEmpty() const {return false;} int getRubyShift(int) const {return 0;}};
struct PageLine {
  int tag=TAG_PageLine;
  int yPos=0;
  Block block;
  uint32_t missing=0;
  int getTag() const {return tag;}
  const Block* getBlock() const {return &block;}
  void render(GfxRenderer& renderer,int,int,int) {
    auto& fonts=renderer.fonts;
    if(fonts.scanning) {
      if(++fonts.scanned==fonts.cancelScanAt) activityManager.cancelled=true;
      return;
    }
    renderer.frame[yPos]=static_cast<uint8_t>(renderer.mode+1+(fonts.prepared ? 16 : 0));
    renderer.fonts.missing=missing;
    if (++renders == cancelAt) activityManager.cancelled=true;
  }
};
namespace readingGuideLine {
bool fitsVertically(uint8_t,int,int,int) {return true;}
void draw(GfxRenderer& renderer,int,int,int,uint8_t) {renderer.frame[15]=0x55;}
}
struct Page {
  bool images=false;
  std::vector<std::unique_ptr<PageLine>> elements;
  Page() {for(int i=0;i<3;++i) {auto p=std::make_unique<PageLine>(); p->yPos=i; elements.push_back(std::move(p));}}
  bool hasImages() const {return images;}
  bool hasImagesNeedingDecode() const {return images;}
  bool warmImages(GfxRenderer& r,int,int,CancelCheck c) {
    ++imageWarms;r.frame.fill(0x11);r.mode=GfxRenderer::GRAYSCALE_MSB;
    if(cancelImage) activityManager.cancelled=true;
    return !c.isCancelled();
  }
};
struct Section {
  int currentPage=4, pageCount=20, loads=0;
  bool building=false, images=false, borderBox=false, fail=false, cancelOnLoad=false;
  bool isBuilding() const {return building;}
  std::unique_ptr<Page> loadPage(int index) {
    ++loads;
    if(cancelOnLoad) activityManager.cancelled=true;
    if(fail) return {};
    auto p=std::make_unique<Page>(); p->images=images;
    if(borderBox) p->elements.back()->tag=TAG_PageBorderBox;
    for(auto& line:p->elements) line->missing=0x4E00+index;
    return p;
  }
};
struct EpubReaderActivity {
  GfxRenderer renderer;
  std::unique_ptr<Section> section=std::make_unique<Section>();
  static constexpr int kPageCacheSlots=2;
#if FREEINK_DEVICE_XUESU_300
  memory::ByteBuffer pageCacheBase_[kPageCacheSlots],pageCacheStash_[1];
#else
  memory::ByteBuffer pageCacheBase_[kPageCacheSlots],pageCacheLsb_[kPageCacheSlots],
      pageCacheMsb_[kPageCacheSlots],pageCacheStash_[kPageCacheSlots];
#endif
  ReaderPageCache pageCache_[kPageCacheSlots];
  int pageCacheLiveSlot_=0;
  ReaderPageCacheKey renderedPageKey_;
  uint32_t sectionGeneration_=1,renderEpoch_=1,pageCacheMissingCodepoint_[kPageCacheSlots]={};
  int currentSpineIndex=2;
  bool pageCacheFailed_=false;
  enum class Overlay {None,Menu}; Overlay overlay=Overlay::None;
  enum class FontPromptState {Idle,Asking}; FontPromptState fontPromptState=FontPromptState::Idle;
  ReaderRenderSpec effectiveRenderSpec(uint16_t w,uint16_t h) const {
    auto spec=SETTINGS.spec; spec.viewportWidth=w; spec.viewportHeight=h; return spec;
  }
  void drawClippingHighlights(const Page&, int, int, int, int pageNumber) const {
    assert(pageNumber >= 0 && pageNumber < static_cast<int>(section->pageCount));
  }
  bool pageCacheEligible() const;
  uint32_t idleRenderDelayMs() const;
  int findPageCacheSlot(const ReaderPageCacheKey&) const;
  ReaderPageCacheKey pageCacheKey(int,int,int,int,int) const;
  void freePageCache();
  void renderIdle(uint32_t);
  bool buildPageCacheSlot(int,const ReaderPageCacheKey&,uint32_t);
  EpubReaderActivity() {renderedPageKey_=pageCacheKey(section->currentPage,1,1,1,1);}
  uint32_t missingGlyph(bool pageCacheHit) {
    auto* fcm=renderer.getFontCacheManager();
''' + missing_glyph + r'''
    return missingCodepoint;
  }
  bool consume(int orientedMarginTop=1,int orientedMarginRight=1,int orientedMarginBottom=1,int orientedMarginLeft=1,
               int direction=1) {
    section->currentPage+=direction;
''' + consume + r'''
    return pageCacheHit;
  }
};
''' + functions + r'''
void reset() {
  assert(memory::live==0);
  memory::allocations=0; memory::failAt=0; memory::headroom=true;
  activityManager={}; CLIPPINGS={}; SETTINGS={}; renders=0; cancelAt=0;
}
int main() {
  constexpr int totalBuffers=FREEINK_DEVICE_XUESU_300 ? 3 : 8;
  constexpr int firstBuffers=FREEINK_DEVICE_XUESU_300 ? 2 : 4;
  constexpr int rendersPerSlot=FREEINK_DEVICE_XUESU_300 ? 3 : 9;
  reset();
  {
    EpubReaderActivity r;
    const auto original=r.renderer.frame;
    r.renderIdle(0);
    for(const auto& slot:r.pageCache_) assert(slot.state==ReaderPageCache::State::Ready);
    assert(r.pageCache_[1].key.page==r.section->currentPage-1);
    assert(r.renderer.frame==original && r.renderer.mode==GfxRenderer::BW);
    assert(r.pageCacheMissingCodepoint_[0]==0x4E05 && r.pageCacheMissingCodepoint_[1]==0x4E03);
    assert(memory::live==totalBuffers && memory::allocations==totalBuffers);
#if FREEINK_DEVICE_XUESU_300
    for(const auto& slot:r.pageCacheBase_) assert(slot.get()[0]==1);
#else
    for(int slot=0;slot<r.kPageCacheSlots;++slot)
      assert(r.pageCacheBase_[slot].get()[0]==1 && r.pageCacheLsb_[slot].get()[0]==2 && r.pageCacheMsb_[slot].get()[0]==3);
#endif
    r.renderIdle(0); assert(r.section->loads==2);
    assert(r.consume() && r.pageCacheLiveSlot_==0 && r.missingGlyph(true)==0x4E05);
    r.renderIdle(0); assert(memory::allocations==totalBuffers);
#if !FREEINK_DEVICE_XUESU_300
    assert(memory::chargedBytes==4*r.renderer.getBufferSize());
#endif
    assert(r.consume(1,1,1,1,-1) && r.pageCacheLiveSlot_==1 && r.missingGlyph(true)==0x4E04);
    r.freePageCache(); assert(memory::live==0);
    for(const auto& slot:r.pageCache_) assert(slot.state==ReaderPageCache::State::Empty);
  }
  reset();
  {EpubReaderActivity r; r.renderIdle(0); assert(r.consume(1,1,1,1,-1) && r.pageCacheLiveSlot_==1);}
  // Every key field matters, including every resolved layout setting.
  reset();
  {
    EpubReaderActivity r; r.renderIdle(0);
    const auto key=r.pageCache_[0].key;
    auto changed=key;
#define CHANGE(field,value) changed=key; changed.field=value; assert(!r.pageCache_[0].ready(changed))
    CHANGE(top,2); CHANGE(right,2); CHANGE(bottom,2); CHANGE(left,2);
    CHANGE(page,0); CHANGE(spine,0); CHANGE(sectionGeneration,2); CHANGE(renderEpoch,2);
    CHANGE(orientation,1); CHANGE(fakeBold,1); CHANGE(antiAliasing,false); CHANGE(inverted,true);
    CHANGE(background,true); CHANGE(guideLine,true); CHANGE(guideStyle,1); CHANGE(guideOffset,1);
    CHANGE(spec.fontId,2); CHANGE(spec.lineCompression,2); CHANGE(spec.extraParagraphSpacing,1);
    CHANGE(spec.firstLineIndent,2); CHANGE(spec.characterSpacing,1); CHANGE(spec.wordSpacingPercent,120);
    CHANGE(spec.paragraphAlignment,2); CHANGE(spec.viewportWidth,2); CHANGE(spec.viewportHeight,2);
    CHANGE(spec.hyphenationEnabled,true); CHANGE(spec.embeddedStyle,false); CHANGE(spec.imageRendering,2);
    CHANGE(spec.focusReadingEnabled,true); CHANGE(spec.collectTouchLinks,true);
#undef CHANGE
    // This failed before the fix: consumption overwrote all cached margins first.
    assert(!r.consume(2,2,2,2));
  }
  reset();
  {EpubReaderActivity r; r.renderIdle(0); ++r.sectionGeneration_; assert(!r.consume());}
  reset();
  {EpubReaderActivity r; r.renderIdle(0); SETTINGS.spec.fontId=99; assert(!r.consume());}
  // Images use one stash, not three unused result planes; failures allocate nothing.
  for(bool fail: {false,true}) {
    reset(); EpubReaderActivity r; r.section->images=!fail; r.section->fail=fail;
    for(int i=0;i<100;++i) r.renderIdle(0);
    assert(r.section->loads==2 && memory::allocations==(fail || FREEINK_DEVICE_XUESU_300 ? 0:1));
    for(const auto& slot:r.pageCache_) assert(slot.state==ReaderPageCache::State::Skipped);
    r.section->images=false; r.section->fail=false;
    assert(!r.consume()); r.renderIdle(0); assert(r.section->loads==4);
  }
  reset();
#if FREEINK_DEVICE_XUESU_300
  {EpubReaderActivity r; auto& fonts=r.renderer.fonts; fonts.wantsScan=true;
   const auto original=r.renderer.frame; r.renderIdle(0);
   assert(fonts.scanned==6 && fonts.prewarms==2 && !fonts.scanning && r.renderer.frame==original);
   for(const auto& slot:r.pageCacheBase_) assert(slot.get()[0]==17);
   assert(r.consume());}
  reset();
  {EpubReaderActivity r; auto& fonts=r.renderer.fonts; fonts.wantsScan=true; fonts.cancelScanAt=2;
   const auto original=r.renderer.frame; r.renderIdle(0);
   assert(fonts.scanned==2 && fonts.cancels==1 && fonts.prewarms==0 && !fonts.scanning);
   assert(renders==0 && r.renderer.frame==original && !r.consume());}
  reset();
  {EpubReaderActivity r; r.section->borderBox=true; r.renderIdle(0);
   assert(!r.consume() && memory::live==0);}
  reset();
  {EpubReaderActivity r; r.section->building=true; CLIPPINGS.present=true; r.renderIdle(0);
   assert(r.section->loads==0 && memory::live==0);}
  reset();
  {EpubReaderActivity r; r.renderIdle(0); SETTINGS.grayReadingText=true; assert(!r.consume() && r.idleRenderDelayMs()==0);}
  for(auto profile: {XuesuRefreshProfile::Clear, XuesuRefreshProfile::Rapid}) {
    reset(); SETTINGS.profile=profile; EpubReaderActivity r;
    assert(r.idleRenderDelayMs()==60);
    r.renderIdle(0); assert(r.consume());
  }
  {reset(); EpubReaderActivity r; r.renderIdle(0); SETTINGS.profile=XuesuRefreshProfile::Stock;
   assert(!r.consume() && r.idleRenderDelayMs()==0);}
#else
  {EpubReaderActivity r; r.section->images=true;auto original=r.renderer.frame;
   imageWarms=0;cancelImage=true;r.renderIdle(0);cancelImage=false;
   assert(imageWarms==1 && r.renderer.frame==original && r.renderer.mode==GfxRenderer::BW);
   assert(memory::live==1 && !r.pageCacheFailed_ && !r.pageCacheBase_[0]);
   r.freePageCache();assert(memory::live==0);}
  reset();
  {EpubReaderActivity r;r.section->images=true;memory::headroom=false;r.renderIdle(0);
   assert(!r.pageCacheFailed_ && memory::live==0);}
  reset();
  {EpubReaderActivity r;r.section->images=true;memory::failAt=1;r.renderIdle(0);
   assert(!r.pageCacheFailed_ && memory::live==0);}
#endif
  // Interrupt in each plane and at every element boundary; scratch never leaks.
  for(int element=1;element<=2*rendersPerSlot;++element) {
    reset(); EpubReaderActivity r; const auto original=r.renderer.frame;
    r.renderer.mode=GfxRenderer::GRAYSCALE_MSB;
    cancelAt=element; r.renderIdle(0);
    assert(r.pageCache_[(element-1)/rendersPerSlot].state!=ReaderPageCache::State::Ready);
    assert(r.renderer.frame==original && r.renderer.mode==GfxRenderer::GRAYSCALE_MSB);
    assert(renders==element);
    assert(r.renderer.fonts.clears==(element<=rendersPerSlot ? 2 : 4));
    activityManager.cancelled=false; r.renderIdle(0);
    for(const auto& slot:r.pageCache_) assert(slot.state==ReaderPageCache::State::Ready);
  }
  reset();
  {EpubReaderActivity r; activityManager.cancelled=true; r.renderIdle(0); assert(r.section->loads==0);}
  reset();
  {EpubReaderActivity r; r.section->cancelOnLoad=true; r.renderIdle(0); assert(memory::allocations==0);}
  for(int fail=1;fail<=totalBuffers;++fail) {
    reset(); EpubReaderActivity r; memory::failAt=fail; r.renderIdle(0);
    assert(r.pageCacheFailed_ && memory::live==0 && !r.pageCacheEligible());
    r.renderIdle(0); assert(r.section->loads==(fail<=firstBuffers ? 1 : 2));
  }
  reset();
  {EpubReaderActivity r; memory::headroom=false; r.renderIdle(0); assert(r.pageCacheFailed_ && memory::live==0);}
  reset();
  {EpubReaderActivity r; r.section->building=true; r.renderIdle(0);
   assert(r.pageCache_[0].state==ReaderPageCache::State::Ready && r.pageCache_[1].state==ReaderPageCache::State::Ready);}
  reset();
  {EpubReaderActivity r; r.section->currentPage=0; r.renderedPageKey_=r.pageCacheKey(0,1,1,1,1);
   r.renderIdle(0); assert(r.section->loads==1 && memory::allocations==firstBuffers);}
  reset();
  {EpubReaderActivity r; r.section->currentPage=19; r.renderedPageKey_=r.pageCacheKey(19,1,1,1,1);
   r.renderIdle(0); assert(r.section->loads==1 && r.pageCache_[1].key.page==18);}
  reset();
  {EpubReaderActivity r; r.overlay=EpubReaderActivity::Overlay::Menu; r.renderIdle(0); assert(r.section->loads==0);}
  reset();
}
'''
        for xuesu in (0, 1):
            with self.subTest(xuesu=xuesu):
                run_cpp(program, (ROOT / 'include', ROOT / 'src/activities/reader', ROOT / 'lib/Epub', ROOT / 'lib/Memory'),
                        defines=(f'FREEINK_DEVICE_XUESU_300={xuesu}', f'FREEINK_DEVICE_READPICO={1-xuesu}'))

    def test_predictive_reader_input_cancellation_on_hardware_and_simulator(self):
        source = (ROOT / 'src/main.cpp').read_text()
        anchor = source.index('  // Cancel before any handler can wait for the framebuffer lock.')
        begin = source.rindex('\n#if ', 0, anchor) + 1
        end = source.index('\n#endif', source.index('    activityManager.cancelIdleRender();', anchor)) + len('\n#endif')
        production = source[begin:end]
        program = r'''
#include <cassert>
#include <cstdint>
struct Input {
  bool press=false, release=false;
  bool wasAnyPressed() const {return press;}
  bool wasAnyReleased() const {return release;}
} mappedInputManager;
struct GPIO {
  bool physical=false, touch=false;
#if CROSSPOINT_EMULATED
  bool wasAnyPressed() const {return physical;}
#else
  uint8_t physicalPressedMask() const {return physical ? 1 : 0;}
#endif
  bool wasTouchActivity() const {return touch;}
} gpio;
struct Manager {int cancellations=0; void cancelIdleRender() {++cancellations;}} activityManager;
void poll() {
''' + production + r'''
}
int main() {
  poll(); assert(activityManager.cancellations==0);
  bool* events[]={&mappedInputManager.press,&mappedInputManager.release,&gpio.physical,&gpio.touch};
  for(auto* event:events) {
    *event=true; poll(); assert(activityManager.cancellations==1 && *event);
    *event=false; activityManager.cancellations=0;
  }
}
'''
        for xuesu in (0, 1):
            for emulated in (0, 1):
                with self.subTest(xuesu=xuesu, emulated=emulated):
                    run_cpp(program, defines=(f'CROSSPOINT_EMULATED={emulated}', f'FREEINK_DEVICE_XUESU_300={xuesu}',
                                              f'FREEINK_DEVICE_READPICO={1-xuesu}'))

    def test_render_task_priorities_and_waiter(self):
        source = (ROOT / 'src/activities/ActivityManager.cpp').read_text()
        loop = method(source, 'void ActivityManager::renderTaskLoop(')
        remote = method(source, 'void ActivityManager::interruptIdleRenderForRemote(')
        header = (ROOT / 'src/activities/ActivityManager.h').read_text()
        cancellation = '\n'.join(method(header, name) for name in (
            'void cancelIdleRender(', 'bool idleRenderCancelled('))
        program = r'''
#include <atomic>
#include <cassert>
#include <cstdint>
#include <memory>
#include <utility>
#include <vector>
using TaskHandle_t=void*;
constexpr unsigned portMAX_DELAY=9999;
#define pdTRUE true
#define pdMS_TO_TICKS(ms) (ms)
#define taskENTER_CRITICAL(x) ((void)0)
#define taskEXIT_CRITICAL(x) ((void)0)
constexpr int eIncrement=0;
struct Stop {};
int notifications=0, cursor=0;
std::vector<int> wakes;
std::vector<unsigned> waits;
struct Settings {int screenInverted=0;} SETTINGS;
struct Display {void setInverted(bool) {}} display;
int locksTaken=0;
struct RenderLock {RenderLock(){++locksTaken;} void unlock(){} ~RenderLock() {}};
struct HalPowerManager {struct Lock {~Lock() {}};};
struct ActivityManager;
ActivityManager* manager;
unsigned ulTaskNotifyTake(bool,unsigned);
void xTaskNotify(TaskHandle_t,int,int) {++notifications;}
struct Activity {
  int renders=0,idles=0;
  bool cancelDuringRender=false,queueWaiterDuringIdle=false;
  unsigned delay=400;
  unsigned idleRenderDelayMs() const {return delay;}
  void render(RenderLock&&);
  void renderIdle(uint32_t);
};
struct ActivityManager {
  enum class PendingAction {None,Push};
  std::atomic<PendingAction> pendingAction{PendingAction::None};
  std::atomic<uint32_t> idleRenderGeneration{0};
  std::atomic<bool> idleRenderActive{false};
  uint32_t screenVisit=0;
  std::atomic<uint32_t> paintedVisit{0};
  std::unique_ptr<Activity> currentActivity=std::make_unique<Activity>();
  TaskHandle_t waitingTaskHandle=0;
  std::atomic<bool> requestedUpdate{false};
  bool isSwitchPending() const {return pendingAction!=PendingAction::None;}
''' + cancellation + r'''
  void renderTaskLoop();
  void interruptIdleRenderForRemote();
};
void Activity::render(RenderLock&&) {++renders; if(cancelDuringRender) ++manager->idleRenderGeneration;}
void Activity::renderIdle(uint32_t) {
  assert(manager->idleRenderActive);
  ++idles;
  if(queueWaiterDuringIdle) {manager->waitingTaskHandle=manager; ++manager->idleRenderGeneration;}
}
unsigned ulTaskNotifyTake(bool,unsigned wait) {
  waits.push_back(wait);
  if(cursor==static_cast<int>(wakes.size())) throw Stop{};
  return wakes[cursor++];
}
''' + loop + '\n' + remote + r'''
void run(ActivityManager& m,std::vector<int> events) {
  manager=&m; wakes=events; waits.clear(); cursor=0; notifications=0;
  try {m.renderTaskLoop();} catch(Stop&) {}
  assert(!m.idleRenderActive);
}
int main() {
  {ActivityManager m; const int before=locksTaken;
   m.interruptIdleRenderForRemote(); assert(m.idleRenderGeneration==1 && locksTaken==before);
   m.idleRenderActive=true; m.interruptIdleRenderForRemote();
   assert(m.idleRenderGeneration==2 && locksTaken==before+1);}
  {ActivityManager m; m.screenVisit=17; run(m,{1,0});
   assert(m.paintedVisit.load()==17);
   assert(m.currentActivity->renders==1 && m.currentActivity->idles==1);
   assert((waits==std::vector<unsigned>{portMAX_DELAY,400,portMAX_DELAY}));}
  {ActivityManager m; run(m,{1,1,0});
   assert(m.currentActivity->renders==2 && m.currentActivity->idles==1);}
  {ActivityManager m; m.currentActivity->cancelDuringRender=true; run(m,{1,0});
   assert(m.currentActivity->idles==0);}
  {ActivityManager m; m.currentActivity->cancelDuringRender=true; run(m,{1,0,0});
   assert(m.currentActivity->idles==1);
   assert((waits==std::vector<unsigned>{portMAX_DELAY,400,400,portMAX_DELAY}));}
  {ActivityManager m; m.currentActivity->queueWaiterDuringIdle=true; run(m,{1,0});
   assert(notifications==0 && m.waitingTaskHandle==&m);}
  {ActivityManager m; m.currentActivity->queueWaiterDuringIdle=true; run(m,{1,0,1});
   assert(notifications==1 && m.waitingTaskHandle==0 && m.currentActivity->renders==2);}
  {ActivityManager m; m.pendingAction=ActivityManager::PendingAction::Push; run(m,{1});
   assert(m.currentActivity->renders==0 && m.currentActivity->idles==0 && waits.back()==portMAX_DELAY);}
  {ActivityManager m; m.currentActivity->delay=0; run(m,{1}); assert(waits.back()==portMAX_DELAY);}
  {ActivityManager m; assert(!m.idleRenderCancelled(0)); m.cancelIdleRender(); assert(m.idleRenderCancelled(0));}
  {ActivityManager m; m.requestedUpdate=true; run(m,{1,0}); assert(m.currentActivity->idles==0);}
}
'''
        run_cpp(program)


    def test_image_stage_cancel_cleanup_and_retry(self):
        page = (ROOT / 'lib/Epub/Epub/Page.cpp').read_text()
        epub = (ROOT / 'lib/Epub/Epub.cpp').read_text()
        cache = (ROOT / 'lib/Epub/Epub/converters/PixelCache.h').read_text()
        program = r"""
#include <algorithm>
#include <cassert>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <string>
#include <vector>
#include "CancelCheck.h"
template<class... Args> void log(const char*,const char*,Args...) {}
#define LOG_DBG(...) log(__VA_ARGS__)
#define LOG_ERR(...) log(__VA_ARGS__)
unsigned long millis(){return 0;}
bool stopped=false;
CancelCheck cancel{nullptr,[](void*){return stopped;}};
struct HalFile {
 bool opened=false, failClose=false;
 int writes=0,stopAfter=0;
 std::vector<uint8_t> bytes;
 size_t write(const void* p,size_t n){
  const auto* b=static_cast<const uint8_t*>(p);bytes.insert(bytes.end(),b,b+n);
  if(stopAfter && ++writes==stopAfter) stopped=true;
  return n;
 }
 bool close(){opened=false;const bool ok=!failClose;failClose=false;return ok;}
 void flush(){}
 bool isOpen()const{return opened;}
};
struct Store {
 bool exists=false;int removes=0;
 bool openFileForWrite(const char*,const std::string&,HalFile& f){exists=true;f.opened=true;return true;}
 bool remove(const char*){exists=false;++removes;return true;}
} Storage;
""" + method(cache, 'struct PixelCache') + ';' + r"""
struct Epub {
 bool stopInStream=false;
 bool readItemContentsToStream(const std::string&,HalFile& f,size_t n,bool,size_t maximum,CancelCheck c)const{
  assert(n==8192 && maximum==16384);f.write("partial",7);
  if(stopInStream) stopped=true;
  return !c.isCancelled();
 }
 bool extractItemToFile(const std::string&,const std::string&,CancelCheck)const;
};
""" + method(epub, 'bool Epub::extractItemToFile(') + r"""
struct GfxRenderer{};
struct Block {
 bool stopExtract=false, stopDecode=false, needed=true;
 int extracts=0,decodes=0;
 bool needsDecode(){return needed;}
 bool ensureExtracted(CancelCheck){++extracts;if(stopExtract)stopped=true;return true;}
 bool cacheDecodedImage(GfxRenderer&,int,int,CancelCheck c){++decodes;if(stopDecode)stopped=true;return !c.isCancelled();}
};
constexpr int TAG_PageImage=1;
struct Element{virtual ~Element()=default;virtual int getTag(){return 0;}};
struct PageImage:Element{Block block;int xPos=0,yPos=0;int getTag()override{return TAG_PageImage;}Block& getImageBlock(){return block;}};
struct Page{
 std::vector<std::unique_ptr<Element>> elements;
 bool warmImages(GfxRenderer&,int,int,CancelCheck);
};
""" + method(page, 'bool Page::warmImages(') + r"""
int main(){
 GfxRenderer renderer;Page page;
 auto a=std::make_unique<PageImage>();auto* first=a.get();page.elements.push_back(std::move(a));
 auto b=std::make_unique<PageImage>();auto* second=b.get();page.elements.push_back(std::move(b));
 first->block.stopExtract=true;
 assert(!page.warmImages(renderer,0,0,cancel));
 assert(first->block.decodes==0 && second->block.extracts==0);
 stopped=false;first->block.stopExtract=false;first->block.stopDecode=true;
 assert(!page.warmImages(renderer,0,0,cancel));assert(second->block.extracts==0);
 stopped=false;first->block.stopDecode=false;
 assert(page.warmImages(renderer,0,0,cancel));assert(second->block.decodes==1);
 Epub epub;epub.stopInStream=true;
 assert(!epub.extractItemToFile("src","dest",cancel));assert(!Storage.exists);
 stopped=false;epub.stopInStream=false;
 assert(epub.extractItemToFile("src","dest",cancel));assert(Storage.exists);
 {
  PixelCache cache;assert(cache.begin("test.pxc",8,32,0,0,1));
  cache.file.stopAfter=3;assert(!cache.finalize(cancel));assert(!Storage.exists && !cache.file.isOpen());
 }
 stopped=false;
 {
  PixelCache cache;assert(cache.begin("test.pxc",8,32,0,0,1));
  cache.file.failClose=true;
  assert(!cache.finalize(cancel));assert(!Storage.exists && !cache.file.isOpen());
 }
 {
  PixelCache cache;assert(cache.begin("test.pxc",8,32,0,0,1));
  assert(cache.finalize(cancel));assert(Storage.exists && cache.file.bytes.size()==4+2*32);
 }
 assert(Storage.exists); // A complete cache survives destruction and can be retried normally.
}
"""
        run_cpp(program, include_dirs=(ROOT / 'lib/Memory',))


if __name__ == '__main__':
    unittest.main()
