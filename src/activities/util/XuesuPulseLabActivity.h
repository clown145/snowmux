#pragma once

#if FREEINK_DEVICE_XUESU_300 && CROSSMUX_XUESU_PULSE_LAB

#include <HalMemory.h>
#include <XuesuPulseLab.h>

#include "activities/Activity.h"
#include "bringup/XuesuResponseChart.h"

// A lab-only player and serial diagnostic. No reader refresh policy is changed.
class XuesuPulseLabActivity final : public Activity {
 public:
  XuesuPulseLabActivity(GfxRenderer& renderer, MappedInputManager& mappedInput, bool local = false);
  static bool ownsConsole();
  static bool takeSerialActivity();
  static bool launch(GfxRenderer& renderer, MappedInputManager& mappedInput, bool local = false);

  void onEnter() override;
  void onExit() override;
  void loop() override;
  void render(RenderLock&&) override;
  void prepareForSleep() override;
  bool handleForcedRefresh() override;
  bool handleHomeGesture() override;
  bool allowsXuesuQuickPanel() const override { return false; }
  bool skipLoopDelay() override { return true; }
  bool preventAutoSleep() override;

 private:
  enum class Mode : uint8_t { Pulse, StockFast, StockFull };
  enum class ReceiveState : uint8_t { Command, Frame, DiscardUntilQuiet };
  enum class FramePurpose : uint8_t { StreamTarget, ClipStore };
  enum class PlaybackState : uint8_t { Stopped, Playing, Settling };
  enum class PlaybackSource : uint8_t { Clip, Comparison, PhotoComparison, DoseChart, Frontload, ResponseChart };
  enum class PhotoClip : uint8_t { Reference, Extended };
  enum class SourceGate : uint8_t { ProfileDefault, AllSources, WhiteReturnArea, FullscreenWhiteReturnArea };
  // Fixed native wire geometry, checked against the live HAL geometry before START.
  static constexpr uint16_t kNativeWidth = 400;
  static constexpr uint16_t kNativeHeight = 300;
  static constexpr size_t kFrameBytes = kNativeWidth / 8 * kNativeHeight;
  static constexpr size_t kCommandBytes = 160;
  // A 2 KiB quota drains a 15,000-byte target in eight passes instead of thirty, reducing
  // repeated input-poll overhead while still bounding serial work before buttons/BUSY are polled again.
  static constexpr size_t kBytesPerLoop = 2048;
  static constexpr uint32_t kReceiveTimeoutMs = 2'000;
  static constexpr uint32_t kMaxClipFrames = 300;
  static constexpr uint32_t kComparisonFrames = 140;
  static constexpr uint32_t kPhotoFrames = 17;
  static constexpr uint32_t kPhotoPresteadyMs = 1200;
  // Leave room for the 285,000-byte pulse engine (including return compensation)
  // and a further 256 KiB PSRAM reserve.
  static constexpr size_t kClipPsramReserve = 285'000 + 256 * 1024;

  static bool consoleOwned;
  static bool serialActivityObserved;
  HalMemory::PsramBuffer receiveBuffer;
  HalMemory::PsramBuffer clipBuffer;
  uint32_t clipFrames = 0;
  uint32_t clipLoadedFrames = 0;
  uint32_t clipFpsNum = 0;
  uint32_t clipFpsDen = 0;
  uint32_t clipDurationMs = 0;
  uint32_t clipRunningCrc = 0xffffffff;
  PlaybackState playbackState = PlaybackState::Stopped;
  PlaybackSource playbackSource = PlaybackSource::Clip;
  uint32_t playbackStartedMs = 0;
  uint32_t playbackStoppedMs = 0;
  uint32_t clipSelectedFrames = 0;
  uint32_t clipSkippedFrames = 0;
  uint32_t clipLastFrame = UINT32_MAX;
  bool playbackComplete = false;
  bool localEntry = false;
  bool showIntro = false;
  bool builtinClipLoaded = false;
  PhotoClip residentPhotoClip = PhotoClip::Reference;
  bool localPlayback = false;
  uint32_t lastDriveSlot = UINT32_MAX;
  uint32_t photoLastLaunchMs = 0;
  uint32_t photoPreparedSource = UINT32_MAX;
  uint32_t photoTargetPreviewDrive = 0;
  bool photoTargetPreviewed = false;
  bool photoHaveLaunched = false;
  bool photoTargetLaunched = false;
  bool photoTargetCompleted = false;
  bool photoPresteady = true;
  bool photoFrozen = false;
  uint32_t photoTargetGeneration = 0;
  uint32_t photoObservedDrives = 0;
  uint32_t photoLoopCount = 0;
  uint32_t photoLastCompletedSource = UINT32_MAX;
  uint32_t photoFrozenSource = UINT32_MAX;
  bool dynamicHaveCompletion = false;
  bool dynamicHaveGap = false;
  uint32_t dynamicCompletedFrames = 0;
  uint32_t dynamicFirstDoneMs = 0;
  uint32_t dynamicLastDoneMs = 0;
  uint32_t dynamicGapMinMs = 0;
  uint32_t dynamicGapMaxMs = 0;
  uint32_t dynamicFirstSource = UINT32_MAX;
  uint32_t dynamicLastSource = UINT32_MAX;
  // Accepted target history; a prepared successor can launch only after the previous DRF completes.
  static constexpr uint8_t kFrontloadWarmup = 5;
  const uint8_t* previousTargets[5]{};
  uint32_t frontloadFrames = kPhotoFrames;
  uint32_t eligibleSourceBits[(kMaxClipFrames + 31) / 32]{};
  uint32_t eligibleSourceCount = 0;
  uint32_t frontloadDueMs = 0;
  uint8_t previousEligibility = 0;
  SourceGate sourceGate = SourceGate::ProfileDefault;
  uint8_t warmupLeft = 0;
  bool preparedEligible = false;
  bool preparedBoost = false;
  uint32_t freezeOnSource = UINT32_MAX;
  uint8_t chartCompletedSteps = 0;
  uint32_t chartLastLaunchMs = 0;
  uint32_t chartFirstDoneMs = 0;
  uint32_t chartLastDoneMs = 0;
  uint32_t chartGapMinMs = 0;
  uint32_t chartGapMaxMs = 0;
  uint32_t calibrationDoneMs[freeink::xuesuResponseChart::kStepCount]{};
  char command[kCommandBytes + 1]{};
  size_t commandBytes = 0;
  bool commandOverflow = false;
  ReceiveState receiveState = ReceiveState::Command;
  FramePurpose framePurpose = FramePurpose::StreamTarget;
  Mode mode = Mode::Pulse;
  bool sessionStarted = false;
  bool notifySession = true;
  bool exitRequested = false;
  uint16_t entryHeldButtons = 0;
  bool backPressed = false;
  bool confirmPressed = false;
  bool compareButtonPressed = false;
  uint32_t receiveStartedMs = 0;
  uint32_t lastReceivedMs = 0;
  size_t receivedBytes = 0;
  uint32_t frameSequence = 0;
  uint32_t expectedCrc = 0;
  uint32_t runningCrc = 0xffffffff;
  uint32_t lastSequence = 0;
  bool haveSequence = false;

  static const char* modeName(Mode value);
  void printInfo() const;
  void replyStatus(const char* kind, bool frameAck = false) const;
  void error(const char* reason) const;
  void stop(bool reply);
  void abandonFrame();
  void exitLab();
  bool handleButtons();
  bool claimLocalDriveSlot();
  void consumeByte(uint8_t value);
  void handleCommand();
  void startSession(char* const* tokens, size_t count, bool play = false);
  bool beginSession(const xuesuPulseLab::Config& config, Mode requestedMode, bool play, bool notify = true,
                    PlaybackSource source = PlaybackSource::Clip);
  bool startLocalPlayback(PhotoClip clip, xuesuPulseLab::FrontloadMode profile, bool notify = true,
                          uint32_t freezeAt = UINT32_MAX, SourceGate gate = SourceGate::ProfileDefault);
  void pollFrontload();
  void recordFrontloadCompletion(const xuesuPulseLab::Status& state);
  void recordDynamicCompletion(uint32_t elapsed);
  void startComparison(bool notify = true);
  bool isChart() const;
  void startChart(PlaybackSource source, bool notify = true);
  void pollChart();
  void recordChartCompletion(const xuesuPulseLab::Status& state);
  void drawComparisonFrame(uint32_t frame);
  void drawPhotoFrame(uint32_t frame);
  void prepareNextPhotoFrame();
  void recordPhotoCompletion();
  const char* photoPhaseName() const;
  uint32_t sourceFrameCount() const;
  bool loadBuiltinClip(PhotoClip clip);
  bool allocateClip(uint32_t frames, uint32_t numerator, uint32_t denominator);
  void createClip(char* const* tokens, size_t count);
  void beginFrame(char* const* tokens, size_t count, FramePurpose purpose = FramePurpose::StreamTarget);
  void finishFrame();
  void resetPlaybackDiagnostics();
  void freezePlayback();
  void pollPlayback();
  void pollVideoDriver();
  uint32_t playbackElapsedMs() const;
};

#endif
