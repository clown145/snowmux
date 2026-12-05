#include "XuesuPulseLabActivity.h"

#if FREEINK_DEVICE_XUESU_300 && CROSSMUX_XUESU_PULSE_LAB

#include <Arduino.h>
#include <HalDisplay.h>
#include <HalPowerManager.h>
#include <I18n.h>
#include <Logging.h>

#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <limits>

#include "bringup/XuesuDoseChart.h"
#include "bringup/XuesuPhotoTransition.h"
#include "bringup/XuesuPulseBuiltinClip.h"
#include "components/UITheme.h"

namespace {

using xuesuPulseLab::FrontloadMode;

const char* frontloadName(FrontloadMode profile) {
  switch (profile) {
    case FrontloadMode::Off:
      return "off";
    case FrontloadMode::Black:
      return "black";
    case FrontloadMode::White:
      return "white";
  }
  return "unknown";
}

uint32_t updateCrc(uint32_t crc, const uint8_t value) {
  crc ^= value;
  for (uint8_t bit = 0; bit < 8; ++bit) crc = (crc >> 1) ^ ((crc & 1) ? 0xedb88320U : 0);
  return crc;
}

bool appendLine(char* line, size_t capacity, size_t& used, const char* format, ...)
    __attribute__((format(printf, 4, 5)));

bool appendLine(char* line, const size_t capacity, size_t& used, const char* format, ...) {
  if (used >= capacity) return false;
  va_list args;
  va_start(args, format);
  const int length = std::vsnprintf(line + used, capacity - used, format, args);
  va_end(args);
  if (length < 0 || static_cast<size_t>(length) >= capacity - used) return false;
  used += static_cast<size_t>(length);
  return true;
}

const char* phaseName(const xuesuPulseLab::Phase value) {
  using Phase = xuesuPulseLab::Phase;
  switch (value) {
    case Phase::Stopped:
      return "stopped";
    case Phase::Idle:
      return "idle";
    case Phase::PoweringOn:
      return "powering_on";
    case Phase::Driving:
      return "driving";
    case Phase::PoweringOff:
      return "powering_off";
    case Phase::Fault:
      return "fault";
  }
  return "unknown";
}

const char* budgetModeName(const xuesuPulseLab::BudgetMode value) {
  using BudgetMode = xuesuPulseLab::BudgetMode;
  switch (value) {
    case BudgetMode::Legacy:
      return "legacy";
    case BudgetMode::History:
      return "history";
    case BudgetMode::Quality:
      return "quality";
  }
  return "unknown";
}

const char* errorName(const xuesuPulseLab::Error value) {
  using Error = xuesuPulseLab::Error;
  switch (value) {
    case Error::None:
      return "none";
    case Error::NotReady:
      return "not_ready";
    case Error::InvalidConfig:
      return "invalid_config";
    case Error::InvalidFrame:
      return "invalid_frame";
    case Error::NoMemory:
      return "no_memory";
    case Error::BaselineFailed:
      return "baseline_failed";
    case Error::BusyTimeout:
      return "busy_timeout";
    case Error::BusyNotAsserted:
      return "busy_not_asserted";
    case Error::SessionLimit:
      return "session_limit";
    case Error::DriveLimit:
      return "drive_limit";
    case Error::Interrupted:
      return "interrupted";
  }
  return "unknown";
}

// Strict unsigned parsing rejects signs, overflow, partial numbers and empty fields.
bool parseUnsigned(const char* text, uint32_t& value, const uint32_t radix = 10) {
  if (!text || !*text) return false;
  uint32_t parsed = 0;
  for (const char* cursor = text; *cursor; ++cursor) {
    uint32_t digit = radix;
    if (*cursor >= '0' && *cursor <= '9') digit = static_cast<uint32_t>(*cursor - '0');
    if (radix == 16 && *cursor >= 'a' && *cursor <= 'f') digit = static_cast<uint32_t>(*cursor - 'a' + 10);
    if (radix == 16 && *cursor >= 'A' && *cursor <= 'F') digit = static_cast<uint32_t>(*cursor - 'A' + 10);
    if (digit >= radix || parsed > (std::numeric_limits<uint32_t>::max() - digit) / radix) return false;
    parsed = parsed * radix + digit;
  }
  value = parsed;
  return true;
}

size_t tokenize(char* text, char** tokens, const size_t capacity) {
  size_t count = 0;
  while (*text) {
    while (*text == ' ' || *text == '\t') ++text;
    if (!*text) break;
    if (count == capacity) return capacity + 1;
    tokens[count++] = text;
    while (*text && *text != ' ' && *text != '\t') ++text;
    if (*text) *text++ = '\0';
  }
  return count;
}

xuesuPulseLab::Config localPlaybackConfig(const uint16_t returnStartByteInRow) {
  xuesuPulseLab::Config config;
  config.budgetMode = xuesuPulseLab::BudgetMode::Quality;
  config.activeFrames = 6;
  config.blackBudget = config.whiteBudget = 60;
  config.scanHz = 200;
  config.holdPower = true;
  config.spiHz = 10'000'000;
  config.maxSessionMs = 20'000;
  config.maxDrives = 512;
  config.returnBlackFrames = config.returnWhiteFrames = 6;
  config.returnStartByteInRow = returnStartByteInRow;
  return config;
}

}  // namespace

bool XuesuPulseLabActivity::consoleOwned = false;
bool XuesuPulseLabActivity::serialActivityObserved = false;

XuesuPulseLabActivity::XuesuPulseLabActivity(GfxRenderer& renderer, MappedInputManager& mappedInput, const bool local)
    : Activity("XuesuPulseLab", renderer, mappedInput), localEntry(local), showIntro(local) {}

bool XuesuPulseLabActivity::ownsConsole() { return consoleOwned; }

bool XuesuPulseLabActivity::takeSerialActivity() {
  const bool observed = serialActivityObserved;
  serialActivityObserved = false;
  return observed;
}

bool XuesuPulseLabActivity::launch(GfxRenderer& renderer, MappedInputManager& mappedInput, const bool local) {
  if (consoleOwned) return false;
  // Ownership covers the pending push too: main must not consume a following HELLO.
  consoleOwned = true;
  // ActivityManager owns this bounded object across frames; stack storage cannot outlive launch().
  auto activity = makeUniqueNoThrow<XuesuPulseLabActivity>(renderer, mappedInput, local);
  if (!activity) {
    consoleOwned = false;
    LOG_ERR("XPL", "OOM: activity (%u bytes)", static_cast<unsigned>(sizeof(XuesuPulseLabActivity)));
    logSerial.println("XPL1 ERROR no_memory");
    return false;
  }
  activityManager.pushActivity(std::move(activity));
  return true;
}

void XuesuPulseLabActivity::onEnter() {
  Activity::onEnter();
  serialActivityObserved = false;
  for (uint8_t index = 0; index < MappedInputManager::kButtonCount; ++index) {
    if (mappedInput.isPressed(static_cast<MappedInputManager::Button>(index))) entryHeldButtons |= 1U << index;
  }
  // The receiver must coexist with the engine's copied target. Allocate 15,000 bytes once in S3 PSRAM;
  // it is too large for the task stack, and static storage would reserve memory outside this activity.
  receiveBuffer = HalMemory::allocatePsram(kFrameBytes);
  if (!receiveBuffer) LOG_ERR("XPL", "OOM: receive buffer (%u PSRAM bytes)", static_cast<unsigned>(kFrameBytes));
  if (localEntry) {
    loadBuiltinClip(PhotoClip::Extended);
    renderer.requestNextFullRefresh();
    requestUpdateAndWait();
  }
  if (!localEntry) printInfo();
}

void XuesuPulseLabActivity::onExit() {
  stop(false);
  clipBuffer.reset();
  receiveBuffer.reset();
  renderer.requestNextFullRefresh();
  consoleOwned = false;
  serialActivityObserved = false;
  Activity::onExit();
}

void XuesuPulseLabActivity::render(RenderLock&&) {
  // Only the ready card uses the normal renderer. Never repaint over a running
  // pulse or its retained final image; beginSession serializes this with RenderLock.
  if (!showIntro || sessionStarted) return;
  renderer.clearScreen();
  auto& theme = UITheme::getInstance();
  GUI.drawHeader(renderer, theme.getHeaderRect(renderer, true), tr(STR_XUESU_PULSE_VIDEO_TITLE));
  GUI.drawPopupInContent(renderer, UITheme::getContentArea(renderer),
                         builtinClipLoaded ? tr(STR_XUESU_PULSE_VIDEO_HINT) : tr(STR_XUESU_PULSE_VIDEO_LOAD_FAILED));
  const auto labels = mappedInput.mapLabels(tr(STR_BACK), tr(STR_XUESU_PULSE_VIDEO_PLAY), tr(STR_XUESU_PULSE_CALIBRATE),
                                            tr(STR_XUESU_PULSE_COMPARE));
  GUI.drawButtonHints(renderer, labels.btn1, labels.btn2, labels.btn3, labels.btn4);
  renderer.displayBuffer();
}

const char* XuesuPulseLabActivity::modeName(const Mode value) {
  switch (value) {
    case Mode::Pulse:
      return "pulse";
    case Mode::StockFast:
      return "stock-fast";
    case Mode::StockFull:
      return "stock-full";
  }
  return "unknown";
}

void XuesuPulseLabActivity::printInfo() const { replyStatus("INFO"); }

void XuesuPulseLabActivity::replyStatus(const char* kind, const bool frameAck) const {
  // This S3-only activity runs on the 24 KiB main stack. One bounded 4 KiB local avoids heap churn
  // and submits the protocol line in one write. ROM/background logs can still interrupt USB output;
  // the host retries malformed read-only STATUS samples, while command/data acknowledgements stay strict.
  char line[4096];
  size_t used = 0;
  bool valid = frameAck ? appendLine(line, sizeof(line), used, "XPL1 %s %lu %08lx ", kind,
                                     static_cast<unsigned long>(frameSequence), static_cast<unsigned long>(expectedCrc))
                        : appendLine(line, sizeof(line), used, "XPL1 %s ", kind);
  const auto state = display.pulseLabStatus();
  const bool fullscreen =
      playbackSource == PlaybackSource::Frontload && sourceGate == SourceGate::FullscreenWhiteReturnArea;
  valid =
      valid &&
      appendLine(
          line, sizeof(line), used,
          "{\"mode\":\"%s\",\"budget_mode\":\"%s\",\"active\":%s,\"phase\":\"%s\",\"error\":\"%s\","
          "\"powered\":%s,\"stop_requested\":%s,\"drives\":%lu,\"pending_pixels\":%lu,\"remaining_frames\":%lu,"
          "\"submitted_generation\":%lu,\"driven_generation\":%lu,\"settled_generation\":%lu,"
          "\"last_transfer_us\":%lu,\"last_busy_us\":%lu,\"elapsed_ms\":%lu,\"first_drive_us\":%lu,"
          "\"settled_us\":%lu,\"duplicate_submissions\":%lu,\"total_transfer_us\":%llu,\"total_busy_us\":%llu,"
          "\"active_frames\":%u,\"last_active_frames\":%u,\"total_active_frames\":%llu,"
          "\"black_budget\":%u,\"white_budget\":%u,\"scan_hz\":%u,\"hold_power\":%u,"
          "\"max_duration_ms\":%lu,\"spi_hz\":%lu,\"bus_spi_hz\":%lu,",
          modeName(mode), budgetModeName(state.config.budgetMode), state.active ? "true" : "false",
          phaseName(state.phase), errorName(state.error), state.powered ? "true" : "false",
          state.stopRequested ? "true" : "false", static_cast<unsigned long>(state.drives),
          static_cast<unsigned long>(state.pendingPixels), static_cast<unsigned long>(state.remainingFrames),
          static_cast<unsigned long>(state.submittedGeneration), static_cast<unsigned long>(state.drivenGeneration),
          static_cast<unsigned long>(state.settledGeneration), static_cast<unsigned long>(state.lastTransferUs),
          static_cast<unsigned long>(state.lastBusyUs), static_cast<unsigned long>(state.elapsedMs),
          static_cast<unsigned long>(state.firstDriveUs), static_cast<unsigned long>(state.settledUs),
          static_cast<unsigned long>(state.duplicateSubmissions),
          static_cast<unsigned long long>(state.totalTransferUs), static_cast<unsigned long long>(state.totalBusyUs),
          state.config.activeFrames, static_cast<unsigned>(state.lastActiveFrames),
          static_cast<unsigned long long>(state.totalActiveFrames), state.config.blackBudget, state.config.whiteBudget,
          state.config.scanHz, state.config.holdPower ? 1U : 0U, static_cast<unsigned long>(state.config.maxSessionMs),
          static_cast<unsigned long>(state.config.spiHz), static_cast<unsigned long>(state.busSpiHz));
  valid =
      valid &&
      appendLine(
          line, sizeof(line), used,
          "\"last_trigger_us\":%lu,\"total_trigger_us\":%llu,\"last_busy_poll_gap_us\":%lu,"
          "\"max_busy_poll_gap_us\":%lu,\"last_prepare_us\":%lu,\"last_complete_us\":%lu,\"last_submit_us\":%lu,"
          "\"last_power_on_us\":%lu,\"last_power_off_us\":%lu,\"last_waveform_us\":%lu,"
          "\"total_prepare_us\":%llu,\"total_complete_us\":%llu,\"total_submit_us\":%llu,"
          "\"total_power_on_us\":%llu,\"total_power_off_us\":%llu,\"total_waveform_us\":%llu,",
          static_cast<unsigned long>(state.lastTriggerUs), static_cast<unsigned long long>(state.totalTriggerUs),
          static_cast<unsigned long>(state.lastBusyPollGapUs), static_cast<unsigned long>(state.maxBusyPollGapUs),
          static_cast<unsigned long>(state.lastPrepareUs), static_cast<unsigned long>(state.lastCompleteUs),
          static_cast<unsigned long>(state.lastSubmitUs), static_cast<unsigned long>(state.lastPowerOnUs),
          static_cast<unsigned long>(state.lastPowerOffUs), static_cast<unsigned long>(state.lastWaveformUs),
          static_cast<unsigned long long>(state.totalPrepareUs), static_cast<unsigned long long>(state.totalCompleteUs),
          static_cast<unsigned long long>(state.totalSubmitUs), static_cast<unsigned long long>(state.totalPowerOnUs),
          static_cast<unsigned long long>(state.totalPowerOffUs),
          static_cast<unsigned long long>(state.totalWaveformUs));
  valid = valid && appendLine(line, sizeof(line), used,
                              "\"comparison\":%s,\"source_frames\":%lu,\"return_black_frames\":%u,"
                              "\"return_white_frames\":%u,\"return_start_byte_in_row\":%u,"
                              "\"return_black_pixel_frames\":%llu,\"return_white_pixel_frames\":%llu,",
                              playbackSource == PlaybackSource::Comparison ? "true" : "false",
                              static_cast<unsigned long>(sourceFrameCount()), state.config.returnBlackFrames,
                              state.config.returnWhiteFrames, state.config.returnStartByteInRow,
                              static_cast<unsigned long long>(state.returnBlackPixelFrames),
                              static_cast<unsigned long long>(state.returnWhitePixelFrames));
  valid = valid &&
          appendLine(line, sizeof(line), used,
                     "\"photo_compare\":%s,\"fullscreen_video\":%s,\"photo_phase\":\"%s\",\"split_white_boost\":%s,"
                     "\"mirrored_input\":%s,"
                     "\"boost_white_pixel_frames\":%llu,\"boost_white_drives\":%llu,"
                     "\"dynamic_completed_frames\":%lu,\"dynamic_first_done_ms\":%lu,\"dynamic_last_done_ms\":%lu,"
                     "\"dynamic_first_source\":%lu,\"dynamic_last_source\":%lu,\"photo_final_done_ms\":0,"
                     "\"dynamic_gap_min_ms\":%lu,\"dynamic_gap_max_ms\":%lu,",
                     playbackSource == PlaybackSource::PhotoComparison ||
                             (playbackSource == PlaybackSource::Frontload && !fullscreen)
                         ? "true"
                         : "false",
                     fullscreen ? "true" : "false", photoPhaseName(), state.config.splitWhiteBoost ? "true" : "false",
                     state.config.mirroredInput ? "true" : "false",
                     static_cast<unsigned long long>(state.boostWhitePixelFrames),
                     static_cast<unsigned long long>(state.boostWhiteDrives),
                     static_cast<unsigned long>(dynamicCompletedFrames), static_cast<unsigned long>(dynamicFirstDoneMs),
                     static_cast<unsigned long>(dynamicLastDoneMs), static_cast<unsigned long>(dynamicFirstSource),
                     static_cast<unsigned long>(dynamicLastSource), static_cast<unsigned long>(dynamicGapMinMs),
                     static_cast<unsigned long>(dynamicGapMaxMs));
  valid =
      valid &&
      appendLine(line, sizeof(line), used,
                 "\"continuous_photo_loop\":%s,\"photo_loop_count\":%lu,"
                 "\"photo_last_completed_source\":%lu,\"photo_frozen_source\":%lu,",
                 (state.config.continuousPhotoLoop || playbackSource == PlaybackSource::Frontload) ? "true" : "false",
                 static_cast<unsigned long>(photoLoopCount), static_cast<unsigned long>(photoLastCompletedSource),
                 static_cast<unsigned long>(photoFrozenSource));
  valid = valid && appendLine(line, sizeof(line), used,
                              "\"first_white_photo_boost\":%s,\"first_white_pixel_frames\":%llu,"
                              "\"first_white_drives\":%lu,\"last_waveform_frames\":%u,\"busy_preview_commits\":%lu,"
                              "\"target_preview_hits\":%lu,",
                              state.config.firstWhitePhotoBoost ? "true" : "false",
                              static_cast<unsigned long long>(state.firstWhitePixelFrames),
                              static_cast<unsigned long>(state.firstWhiteDrives),
                              static_cast<unsigned>(state.lastWaveformFrames),
                              static_cast<unsigned long>(state.busyPreviewCommits),
                              static_cast<unsigned long>(state.targetPreviewHits));
  const bool extended =
      playbackSource == PlaybackSource::Frontload && builtinClipLoaded && frontloadFrames > kPhotoFrames;
  valid =
      valid &&
      appendLine(
          line, sizeof(line), used,
          "\"clip_frames\":%lu,\"clip_loaded_frames\":%lu,\"clip_fps_num\":%lu,\"clip_fps_den\":%lu,"
          "\"clip_crc32\":\"%08lx\",\"clip_selected_frames\":%lu,\"clip_skipped_frames\":%lu,\"clip_last_frame\":%lu,"
          "\"playback_elapsed_ms\":%lu,\"playing\":%s,\"settling\":%s,\"playback_complete\":%s,",
          static_cast<unsigned long>(extended ? frontloadFrames : clipFrames),
          static_cast<unsigned long>(extended ? frontloadFrames : clipLoadedFrames),
          static_cast<unsigned long>(clipFpsNum), static_cast<unsigned long>(clipFpsDen),
          static_cast<unsigned long>(extended ? freeink::xuesuPulseClip::longClipCrc32
                                              : (clipRunningCrc ^ 0xffffffffU)),
          static_cast<unsigned long>(clipSelectedFrames), static_cast<unsigned long>(clipSkippedFrames),
          static_cast<unsigned long>(clipLastFrame), static_cast<unsigned long>(playbackElapsedMs()),
          playbackState == PlaybackState::Playing ? "true" : "false",
          playbackState == PlaybackState::Settling ? "true" : "false", playbackComplete ? "true" : "false");
  const auto internal = HalMemory::getInternalHeap();
  const auto psram = HalMemory::getPsramHeap();
  if (playbackSource == PlaybackSource::Frontload) {
    valid = valid &&
            appendLine(line, sizeof(line), used, "\"frontload_mode\":\"%s\",\"frontload_drives\":%lu,",
                       frontloadName(state.config.frontloadMode), static_cast<unsigned long>(state.frontloadDrives));
    if (extended && state.config.frontloadMode == FrontloadMode::White) {
      valid = valid && appendLine(line, sizeof(line), used, "\"black_history_white\":true,\"area_gated_white\":%s,",
                                  fullscreen || sourceGate == SourceGate::WhiteReturnArea ? "true" : "false");
    } else {
      valid = valid && appendLine(line, sizeof(line), used, "\"eligible_sources\":%lu,",
                                  static_cast<unsigned long>(eligibleSourceCount));
    }
    if (frontloadFrames == kPhotoFrames) {
      valid = valid && appendLine(line, sizeof(line), used, "\"eligible_source_mask\":%lu,",
                                  static_cast<unsigned long>(eligibleSourceBits[0]));
    }
  }
  if (isChart()) {
    valid =
        valid && appendLine(line, sizeof(line), used,
                            "\"chart_steps\":%u,\"chart_completed_steps\":%u,\"chart_complete\":%s,"
                            "\"chart_first_done_ms\":%lu,\"chart_last_done_ms\":%lu,\"chart_gap_min_ms\":%lu,"
                            "\"chart_gap_max_ms\":%lu,",
                            static_cast<unsigned>(sourceFrameCount()),
                            static_cast<unsigned>(chartCompletedSteps), playbackComplete ? "true" : "false",
                            static_cast<unsigned long>(chartFirstDoneMs), static_cast<unsigned long>(chartLastDoneMs),
                            static_cast<unsigned long>(chartGapMinMs), static_cast<unsigned long>(chartGapMaxMs));
    if (playbackSource == PlaybackSource::ResponseChart) {
      valid = valid && appendLine(line, sizeof(line), used, "\"chart_type\":\"%s\",\"chart_done_ms\":[",
                                  freeink::xuesuResponseChart::kChartId);
      for (uint8_t i = 0; i < chartCompletedSteps && valid; ++i) {
        valid = appendLine(line, sizeof(line), used, "%s%lu", i ? "," : "",
                           static_cast<unsigned long>(calibrationDoneMs[i]));
      }
      valid = valid && appendLine(line, sizeof(line), used, "],");
    }
  }
  valid =
      valid &&
      appendLine(line, sizeof(line), used,
                 "\"internal_free_bytes\":%lu,\"internal_largest_bytes\":%lu,\"psram_free_bytes\":%lu,\"psram_largest_"
                 "bytes\":%lu,",
                 static_cast<unsigned long>(internal.freeBytes), static_cast<unsigned long>(internal.largestBlockBytes),
                 static_cast<unsigned long>(psram.freeBytes), static_cast<unsigned long>(psram.largestBlockBytes));
  if (std::strcmp(kind, "CLIP_READY") == 0) {
    valid = valid &&
            appendLine(line, sizeof(line), used, "\"frames\":%lu,\"fps_num\":%lu,\"fps_den\":%lu,\"bytes\":%lu,",
                       static_cast<unsigned long>(clipFrames), static_cast<unsigned long>(clipFpsNum),
                       static_cast<unsigned long>(clipFpsDen), static_cast<unsigned long>(clipFrames * kFrameBytes));
  }
  if (std::strcmp(kind, "STORED") == 0) {
    valid = valid && appendLine(line, sizeof(line), used, "\"loaded_frames\":%lu,",
                                static_cast<unsigned long>(clipLoadedFrames));
  }
  if (std::strcmp(kind, "INFO") == 0) {
    valid =
        valid && appendLine(line, sizeof(line), used,
                            "\"budget_modes\":[\"legacy\",\"history\"],\"builtin_clip\":true,"
                            "\"local_controls\":true,\"local_replay\":true,\"local_compare\":true,"
                            "\"local_photo_compare\":true,\"local_photo_loop\":true,\"dose_chart_supported\":true,"
                            "\"photo_variant\":\"v22_fullscreen\",\"response_chart_supported\":true,"
                            "\"legacy_photo_prestable_ms\":1200,\"frontload_warmup_drives\":5,\"photo_hold_ms\":0,");
    if (!fullscreen) {
      valid = valid && appendLine(line, sizeof(line), used,
                                  "\"photo_roi_x\":200,\"photo_roi_y\":0,\"photo_roi_w\":200,\"photo_roi_h\":300,");
    }
  }
  valid = valid && appendLine(line, sizeof(line), used,
                              "\"protocol\":1,\"timing_schema\":2,\"width\":400,\"height\":300,\"frame_bytes\":15000,"
                              "\"encoding\":\"row_major_msb_white_1\","
                              "\"max_drives\":512,\"max_clip_frames\":300,\"max_clip_duration_ms\":10000,"
                              "\"receive_timeout_ms\":2000,\"receive_queue_bytes\":16384,\"ready\":%s,\"mock\":false,"
                              "\"ack_semantics\":\"target_accepted_not_optical_completion\"}\n",
                              receiveBuffer ? "true" : "false");
  if (!valid) {
    error("status_overflow");
    return;
  }
  logSerial.write(reinterpret_cast<const uint8_t*>(line), used);
}

void XuesuPulseLabActivity::error(const char* reason) const { logSerial.printf("XPL1 ERROR %s\n", reason); }

void XuesuPulseLabActivity::abandonFrame() {
  // A broken binary packet has no delimiter. Never scan its remaining bytes for commands.
  // Recover only after 2 s of silence; the host retries STOP after this interval.
  receiveState = ReceiveState::DiscardUntilQuiet;
  lastReceivedMs = millis();
  commandBytes = 0;
  commandOverflow = false;
}

void XuesuPulseLabActivity::stop(const bool reply) {
  if (receiveState == ReceiveState::Frame) abandonFrame();
  const bool freezePhoto =
      (playbackSource == PlaybackSource::PhotoComparison || playbackSource == PlaybackSource::Frontload) &&
      playbackState != PlaybackState::Stopped;
  const bool freezeChart = sessionStarted && isChart();
  // Disable the device-side scheduler before draining any in-flight drive.
  freezePlayback();
  display.pulseLabStop();
  // Stop can complete one already-triggered DRF. Read its generation after the
  // synchronous drain, without ever submitting or launching another target.
  recordPhotoCompletion();
  if (freezePhoto && playbackSource == PlaybackSource::Frontload) recordFrontloadCompletion(display.pulseLabStatus());
  if (freezeChart) {
    const auto state = display.pulseLabStatus();
    recordChartCompletion(state);
    playbackComplete = chartCompletedSteps == sourceFrameCount() &&
                       state.error == xuesuPulseLab::Error::None && !state.active && !state.powered;
    playbackStoppedMs = millis() - playbackStartedMs;
  }
  if (freezePhoto) {
    const auto state = display.pulseLabStatus();
    playbackStoppedMs = millis() - playbackStartedMs;
    photoFrozenSource = photoLastCompletedSource;
    photoFrozen = state.error == xuesuPulseLab::Error::None && !state.active && !state.powered;
  }
  sessionStarted = false;
  if (reply) replyStatus("STOPPED");
}

void XuesuPulseLabActivity::exitLab() {
  stop(false);
  exitRequested = true;
  logSerial.println("XPL1 EXITED {}");
  finish();
}

void XuesuPulseLabActivity::prepareForSleep() { stop(false); }

bool XuesuPulseLabActivity::preventAutoSleep() {
  if (sessionStarted || playbackState != PlaybackState::Stopped || receiveState != ReceiveState::Command) return true;
  const auto state = display.pulseLabStatus();
  // A stopped/faulted session retains diagnostic budget counters. Only live
  // engine/HV operations block sleep after the Activity has disarmed its work.
  return state.active || state.powered || state.phase == xuesuPulseLab::Phase::PoweringOn ||
         state.phase == xuesuPulseLab::Phase::Driving || state.phase == xuesuPulseLab::Phase::PoweringOff;
}

bool XuesuPulseLabActivity::handleForcedRefresh() {
  stop(false);
  return true;
}

bool XuesuPulseLabActivity::handleHomeGesture() {
  // The manager owns long-home gestures. Consume their eventual Back release
  // here so one long gesture cannot also trigger the short-release exit action.
  backPressed = false;
  if (mappedInput.isPressed(MappedInputManager::Button::Back)) {
    entryHeldButtons |= 1U << static_cast<uint8_t>(MappedInputManager::Button::Back);
  }
  stop(false);
  return true;
}

bool XuesuPulseLabActivity::handleButtons() {
  using Button = MappedInputManager::Button;
  bool stopPressed = false;
  bool togglePressed = false;
  bool comparePressed = false;
  bool calibrationPressed = false;
  bool exitOnRelease = false;
  // PageBack/PageForward can share a physical key with Up/Down and other logical
  // aliases. Give that gesture one owner so its alias cannot also stop a new run.
  const bool pageGesture = mappedInput.isPressed(Button::PageBack) || mappedInput.isPressed(Button::PageForward) ||
                           mappedInput.wasPressed(Button::PageBack) || mappedInput.wasPressed(Button::PageForward);
  if (!pageGesture) compareButtonPressed = false;
  for (uint8_t index = 0; index < MappedInputManager::kButtonCount; ++index) {
    const auto button = static_cast<MappedInputManager::Button>(index);
    const uint16_t bit = 1U << index;
    if (entryHeldButtons & bit) {
      if (!mappedInput.isPressed(button)) entryHeldButtons &= ~bit;
      continue;  // Includes the inherited release frame.
    }
    if (button == MappedInputManager::Button::Back) {
      if (mappedInput.wasPressed(button)) backPressed = true;
      if (mappedInput.wasReleased(button) && backPressed) {
        backPressed = false;
        exitOnRelease = true;
      }
    } else if (button == MappedInputManager::Button::Confirm) {
      if (mappedInput.wasPressed(button) && !confirmPressed) {
        confirmPressed = true;
        togglePressed = true;
      }
      if (!mappedInput.isPressed(button)) confirmPressed = false;
    } else if (button == Button::PageBack || button == Button::PageForward) {
      if (mappedInput.wasPressed(button) && !compareButtonPressed) {
        compareButtonPressed = true;
        calibrationPressed = button == Button::PageBack;
        comparePressed = !calibrationPressed;
      }
    } else if (!pageGesture && mappedInput.wasPressed(button)) {
      stopPressed = true;
    }
  }
  if (exitOnRelease) {
    exitLab();
    return true;
  }
  if (stopPressed) {
    stop(false);
    return true;
  }
  if (togglePressed) {
    if (sessionStarted && display.pulseLabStatus().active) {
      stop(false);
    } else {
      startLocalPlayback(PhotoClip::Extended, FrontloadMode::White, false, UINT32_MAX,
                         SourceGate::FullscreenWhiteReturnArea);
    }
    return true;
  }
  if (comparePressed || calibrationPressed) {
    if (sessionStarted && display.pulseLabStatus().active) {
      stop(false);
    } else if (calibrationPressed) {
      startChart(PlaybackSource::ResponseChart, false);
    } else {
      startComparison(false);
    }
    return true;
  }
  return false;
}

bool XuesuPulseLabActivity::claimLocalDriveSlot() {
  if (playbackSource == PlaybackSource::PhotoComparison) {
    const uint32_t now = millis();
    if (clipLastFrame == UINT32_MAX) return false;
    if (photoHaveLaunched && now - photoLastLaunchMs < 100) return false;
    // Every motion generation gets one drive. Only the first presteady target
    // can receive repeated doses; wrapping to source 0 never repeats presteady.
    if (!photoPresteady && (photoTargetLaunched || photoTargetCompleted)) return false;
    photoLastLaunchMs = now;
    photoHaveLaunched = true;
    photoTargetLaunched = true;
    return true;
  }
  const uint32_t selectedSlot = clipLastFrame;
  const uint32_t nowSlot = (millis() - playbackStartedMs) / 100;
  // Submitting a target can cross the slot boundary. Never launch that stale
  // target as the newer slot, nor reserve the newer slot before it is selected.
  if (selectedSlot != nowSlot || selectedSlot == lastDriveSlot) return false;
  lastDriveSlot = selectedSlot;
  return true;
}

void XuesuPulseLabActivity::pollVideoDriver() {
  // Local playback is capped at 10 launches/s. Photo motion advances only after
  // each source physically completes; Compare retains its latest-slot policy.
  const auto beforePoll = display.pulseLabStatus();
  bool pollDriver = true;
  if (localPlayback && playbackState == PlaybackState::Playing && beforePoll.phase == xuesuPulseLab::Phase::Idle) {
    pollPlayback();  // Select this slot's latest target before the driver freezes its selectors.
    if (playbackState == PlaybackState::Playing) pollDriver = claimLocalDriveSlot();
  }
  if (pollDriver) {
    display.pulseLabPoll();
    recordPhotoCompletion();
  }
  // A completed BUSY operation returns Idle without launching again. Select the
  // latest target and use an unserved slot now, avoiding another outer-loop wait.
  // This is one extra poll at most; an initially Idle pass cannot take this path.
  if (localPlayback && playbackState == PlaybackState::Playing && beforePoll.phase != xuesuPulseLab::Phase::Idle &&
      display.pulseLabStatus().phase == xuesuPulseLab::Phase::Idle) {
    pollPlayback();  // Includes the fault/stop guards before accepting any target.
    if (playbackState == PlaybackState::Playing && claimLocalDriveSlot()) {
      display.pulseLabPoll();
      recordPhotoCompletion();
    }
  }
  const auto state = display.pulseLabStatus();
  if (sessionStarted && !state.active) {
    sessionStarted = false;
    freezePlayback();
    if (receiveState == ReceiveState::Frame) abandonFrame();
    if (notifySession) replyStatus("STOPPED");
  }
  pollPlayback();
  prepareNextPhotoFrame();
}

void XuesuPulseLabActivity::loop() {
  if (exitRequested || handleButtons()) return;
  if (!isChart() && playbackSource != PlaybackSource::Frontload) pollVideoDriver();
  const uint32_t now = millis();
  if (receiveState == ReceiveState::Frame && now - receiveStartedMs >= kReceiveTimeoutMs) {
    stop(false);
    error("receive_timeout");
  }
  if (receiveState == ReceiveState::DiscardUntilQuiet && now - lastReceivedMs >= kReceiveTimeoutMs &&
      logSerial.available() == 0) {
    receiveState = ReceiveState::Command;
  }
  for (size_t count = 0; count < kBytesPerLoop && logSerial.available() > 0 && !exitRequested; ++count) {
    const int value = logSerial.read();
    if (value < 0) break;
    if (count == 0) {
      // Bytes can arrive after main's idle snapshot. Restore the clock before
      // decoding a command/CRC and keep that consumed activity visible to main.
      powerManager.setPowerSaving(false);
      serialActivityObserved = true;
    }
    consumeByte(static_cast<uint8_t>(value));
  }
  // Process a queued STOP before issuing another physical chart step.
  if (sessionStarted && isChart()) pollChart();
  if (sessionStarted && playbackSource == PlaybackSource::Frontload) pollFrontload();
}

void XuesuPulseLabActivity::consumeByte(const uint8_t value) {
  switch (receiveState) {
    case ReceiveState::DiscardUntilQuiet:
      lastReceivedMs = millis();
      return;
    case ReceiveState::Frame:
      receiveBuffer[receivedBytes++] = value;
      runningCrc = updateCrc(runningCrc, value);
      if (receivedBytes == kFrameBytes) finishFrame();
      return;
    case ReceiveState::Command:
      if (value == '\r') return;
      if (value == '\n') {
        if (commandOverflow) {
          error("command_too_long_or_binary");
        } else if (commandBytes) {
          command[commandBytes] = '\0';
          handleCommand();
        }
        commandBytes = 0;
        commandOverflow = false;
        return;
      }
      if (commandOverflow) return;
      if (commandBytes == kCommandBytes || (value < 32 && value != '\t') || value > 126) {
        commandOverflow = true;
        return;
      }
      command[commandBytes++] = static_cast<char>(value);
      return;
  }
}

void XuesuPulseLabActivity::handleCommand() {
  char* tokens[11]{};
  const size_t count = tokenize(command, tokens, 11);
  if (count < 2 || count > 11 || std::strcmp(tokens[0], "XPL1") != 0) {
    error("invalid_command");
    return;
  }
  const char* verb = tokens[1];
  if (std::strcmp(verb, "START") == 0) {
    startSession(tokens, count);
    return;
  }
  if (std::strcmp(verb, "PLAY") == 0) {
    startSession(tokens, count, true);
    return;
  }
  if (std::strcmp(verb, "CLIP") == 0) {
    createClip(tokens, count);
    return;
  }
  if (std::strcmp(verb, "STORE") == 0) {
    beginFrame(tokens, count, FramePurpose::ClipStore);
    return;
  }
  if (std::strcmp(verb, "FRAME") == 0) {
    beginFrame(tokens, count);
    return;
  }
  const bool blackTest = std::strcmp(verb, "BLACKTEST") == 0 || std::strcmp(verb, "BLACKALL") == 0;
  const bool whiteTest = std::strcmp(verb, "WHITETEST") == 0 || std::strcmp(verb, "WHITEALL") == 0;
  const bool longTest = std::strcmp(verb, "LONGTEST") == 0;
  const bool fullTest = std::strcmp(verb, "FULLTEST") == 0;
  const bool areaTest = fullTest || std::strcmp(verb, "AREATEST") == 0;
  const bool ageTest = areaTest || std::strcmp(verb, "AGETEST") == 0;
  if (blackTest || whiteTest || longTest || ageTest) {
    const bool extended = longTest || ageTest;
    const size_t frames = extended ? freeink::xuesuPulseClip::longFrameCount : kPhotoFrames;
    uint32_t freezeAt = ageTest ? 18 : UINT32_MAX;
    if (count > 3 || (count == 3 && (!parseUnsigned(tokens[2], freezeAt) || freezeAt >= frames))) {
      error("invalid_freeze_source");
      return;
    }
    SourceGate gate = SourceGate::ProfileDefault;
    if (areaTest) gate = fullTest ? SourceGate::FullscreenWhiteReturnArea : SourceGate::WhiteReturnArea;
    if (std::strcmp(verb, "BLACKALL") == 0 || std::strcmp(verb, "WHITEALL") == 0) gate = SourceGate::AllSources;
    startLocalPlayback(extended ? PhotoClip::Extended : PhotoClip::Reference,
                       (whiteTest || ageTest) ? FrontloadMode::White : FrontloadMode::Black, true, freezeAt, gate);
    return;
  }
  if (count != 2) {
    error("unexpected_arguments");
    return;
  }
  if (std::strcmp(verb, "HELLO") == 0) {
    printInfo();
    return;
  }
  if (std::strcmp(verb, "STATUS") == 0) {
    replyStatus("STATUS");
    return;
  }
  if (std::strcmp(verb, "REPLAY") == 0) {
    startLocalPlayback(PhotoClip::Extended, FrontloadMode::Black);
    return;
  }
  if (std::strcmp(verb, "AGEMOTION") == 0) {
    startLocalPlayback(PhotoClip::Extended, FrontloadMode::White);
    return;
  }
  const bool fullscreenMotion = std::strcmp(verb, "FULLMOTION") == 0;
  if (fullscreenMotion || std::strcmp(verb, "AREAMOTION") == 0) {
    startLocalPlayback(PhotoClip::Extended, FrontloadMode::White, true, UINT32_MAX,
                       fullscreenMotion ? SourceGate::FullscreenWhiteReturnArea : SourceGate::WhiteReturnArea);
    return;
  }
  if (std::strcmp(verb, "LEGACYREPLAY") == 0) {
    startLocalPlayback(PhotoClip::Reference, FrontloadMode::Off);
    return;
  }
  if (std::strcmp(verb, "COMPARE") == 0) {
    startComparison();
    return;
  }
  if (std::strcmp(verb, "DOSECHART") == 0) {
    startChart(PlaybackSource::DoseChart);
    return;
  }
  if (std::strcmp(verb, "CALIBRATE") == 0) {
    startChart(PlaybackSource::ResponseChart);
    return;
  }
  if (std::strcmp(verb, "STOP") == 0) {
    stop(true);
    return;
  }
  if (std::strcmp(verb, "EXIT") == 0) {
    exitLab();
    return;
  }
  error("unknown_command");
}

void XuesuPulseLabActivity::startSession(char* const* tokens, const size_t count, const bool play) {
  if (!receiveBuffer) {
    error("no_memory");
    return;
  }
  if (count < 9 || count > 11) {
    error("invalid_start");
    return;
  }
  Mode requestedMode;
  if (std::strcmp(tokens[2], "pulse") == 0) {
    requestedMode = Mode::Pulse;
  } else if (std::strcmp(tokens[2], "stock-fast") == 0) {
    requestedMode = Mode::StockFast;
  } else if (std::strcmp(tokens[2], "stock-full") == 0) {
    requestedMode = Mode::StockFull;
  } else {
    error("invalid_mode");
    return;
  }
  if (play && (requestedMode != Mode::Pulse || !clipBuffer || !clipFrames || clipLoadedFrames != clipFrames)) {
    error(requestedMode != Mode::Pulse ? "play_requires_pulse" : "clip_incomplete");
    return;
  }
  uint32_t values[6]{};
  for (size_t index = 0; index < 6; ++index) {
    if (!parseUnsigned(tokens[index + 3], values[index])) {
      error("invalid_config");
      return;
    }
  }
  if (values[0] < 1 || values[0] > 8 || values[1] < 1 || values[1] > 31 || values[2] < 1 || values[2] > 31 ||
      (values[3] != 50 && values[3] != 65 && values[3] != 100 && values[3] != 200) || values[4] > 1 ||
      values[5] < 1000 || values[5] > 30000) {
    error("invalid_config");
    return;
  }
  uint32_t spiHz = 4'000'000;
  if ((count >= 10 && !parseUnsigned(tokens[9], spiHz)) ||
      (spiHz != 4'000'000 && spiHz != 8'000'000 && spiHz != 10'000'000)) {
    error("invalid_spi_hz");
    return;
  }
  auto budgetMode = xuesuPulseLab::BudgetMode::Legacy;
  if (count == 11) {
    if (std::strcmp(tokens[10], "history") == 0) {
      budgetMode = xuesuPulseLab::BudgetMode::History;
    } else if (std::strcmp(tokens[10], "legacy") != 0) {
      error("invalid_budget_mode");
      return;
    }
  }
  if (budgetMode == xuesuPulseLab::BudgetMode::History && (requestedMode != Mode::Pulse || values[1] != values[2])) {
    error(requestedMode != Mode::Pulse ? "history_requires_pulse" : "history_requires_equal_budgets");
    return;
  }
  if (play && values[5] < clipDurationMs) {
    error("duration_shorter_than_clip");
    return;
  }
  if (renderer.getDisplayWidth() != kNativeWidth || renderer.getDisplayHeight() != kNativeHeight) {
    error("invalid_native_geometry");
    return;
  }
  xuesuPulseLab::Config config;
  config.budgetMode = budgetMode;
  config.activeFrames = static_cast<uint8_t>(values[0]);
  config.blackBudget = static_cast<uint8_t>(values[1]);
  config.whiteBudget = static_cast<uint8_t>(values[2]);
  config.scanHz = static_cast<uint16_t>(values[3]);
  config.holdPower = values[4] != 0;
  config.spiHz = spiHz;
  config.maxSessionMs = values[5];
  config.maxDrives = 512;
  beginSession(config, requestedMode, play);
}

bool XuesuPulseLabActivity::beginSession(const xuesuPulseLab::Config& config, const Mode requestedMode, const bool play,
                                         const bool notify, const PlaybackSource source) {
  // Wait for an in-flight ready-card paint before taking over the physical panel.
  // No rendering is requested again until EXIT, so the stopped frame stays visible.
  RenderLock lock;
  showIntro = false;
  stop(false);
  notifySession = notify;
  resetPlaybackDiagnostics();
  playbackSource = source;
  mode = requestedMode;
  localPlayback = play && config.budgetMode == xuesuPulseLab::BudgetMode::Quality;
  lastDriveSlot = UINT32_MAX;
  // Begin resets engine state and establishes stock white; Configure requires that active session.
  // The engine starts its session clock after the blocking baseline, not before it.
  if (!display.pulseLabBegin()) {
    error(errorName(display.pulseLabStatus().error));
    stop(false);
    return false;
  }
  if (!display.pulseLabConfigure(config)) {
    error("invalid_config");
    stop(false);
    return false;
  }
  sessionStarted = true;
  haveSequence = false;
  if (play) {
    playbackStartedMs = millis();
    playbackState = PlaybackState::Playing;
  }
  // Button playback cannot depend on a USB reader draining CDC. A multi-kilobyte
  // unsolicited reply here would otherwise consume the first source slots.
  if (notifySession) replyStatus(play ? "PLAYING" : "STARTED");
  return true;
}

bool XuesuPulseLabActivity::startLocalPlayback(const PhotoClip clip, const FrontloadMode profile, const bool notify,
                                               const uint32_t freezeAt, const SourceGate gate) {
  if (display.pulseLabStatus().active) {
    error("replay_requires_stopped");
    return false;
  }
  // A fault may precede the next loop's normal freeze path; a fresh Confirm is
  // still allowed to recover through the same cold baseline as serial START.
  freezePlayback();
  sessionStarted = false;
  if (receiveState != ReceiveState::Command) {
    error("receiver_busy");
    return false;
  }
  if (!receiveBuffer) {
    // Retry the Activity-owned 15 KB scratch buffer after an earlier entry OOM.
    // It is reused for every selected photo; no allocation occurs during playback.
    receiveBuffer = HalMemory::allocatePsram(kFrameBytes);
    if (!receiveBuffer) {
      LOG_ERR("XPL", "OOM: photo scratch (%u PSRAM bytes)", static_cast<unsigned>(kFrameBytes));
      error("no_memory");
      return false;
    }
  }
  if (!loadBuiltinClip(clip)) return false;
  if (renderer.getDisplayWidth() != kNativeWidth || renderer.getDisplayHeight() != kNativeHeight) {
    error("invalid_native_geometry");
    return false;
  }
  auto config = localPlaybackConfig(0);
  if (profile != FrontloadMode::Off) {
    config.blackBudget = 30;
    config.whiteBudget = 40;
    config.returnBlackFrames = config.returnWhiteFrames = 0;
    config.frontloadMode = profile;
    sourceGate = gate;
    frontloadFrames = clip == PhotoClip::Extended ? freeink::xuesuPulseClip::longFrameCount : kPhotoFrames;
    std::memset(eligibleSourceBits, 0, sizeof(eligibleSourceBits));
    eligibleSourceCount = 0;
    if (clip == PhotoClip::Reference || profile == FrontloadMode::Black) {
      const uint8_t* previous = clipBuffer.get() + (frontloadFrames - 1) * kFrameBytes;
      for (uint32_t frame = 0; frame < frontloadFrames; ++frame) {
        const uint8_t* current = clipBuffer.get() + frame * kFrameBytes;
        if (gate == SourceGate::AllSources ||
            freeink::xuesuPhotoTransition::eligibleTransition(profile == FrontloadMode::Black, previous, current)) {
          eligibleSourceBits[frame / 32] |= 1U << (frame % 32);
          ++eligibleSourceCount;
        }
        previous = current;
      }
    }
    if (!beginSession(config, Mode::Pulse, true, notify, PlaybackSource::Frontload)) return false;
    freezeOnSource = freezeAt;
    frontloadDueMs = millis();
    warmupLeft = kFrontloadWarmup;
    previousEligibility = 0;
    for (auto& target : previousTargets) target = nullptr;
    return true;
  }
  config.splitWhiteBoost = true;
  config.mirroredInput = true;
  config.continuousPhotoLoop = true;
  config.firstWhitePhotoBoost = true;
  return beginSession(config, Mode::Pulse, true, notify, PlaybackSource::PhotoComparison);
}

void XuesuPulseLabActivity::startComparison(const bool notify) {
  if (display.pulseLabStatus().active) {
    error("compare_requires_stopped");
    return;
  }
  // Comparison reuses the receiver as a generated-frame scratch buffer. Never
  // overwrite an accepted binary packet or reinterpret its undelimited tail.
  if (receiveState != ReceiveState::Command) {
    error("receiver_busy");
    return;
  }
  if (!receiveBuffer) {
    error("no_memory");
    return;
  }
  if (renderer.getDisplayWidth() != kNativeWidth || renderer.getDisplayHeight() != kNativeHeight) {
    error("invalid_native_geometry");
    return;
  }
  // Normal Portrait: native X = portrait Y, native Y = 299 - portrait X.
  // Each 50-byte native row's first 25 bytes are the upper half, last 25 lower.
  beginSession(localPlaybackConfig(kNativeWidth / 16), Mode::Pulse, true, notify, PlaybackSource::Comparison);
}

void XuesuPulseLabActivity::recordFrontloadCompletion(const xuesuPulseLab::Status& state) {
  if (state.drives == photoObservedDrives || clipLastFrame >= frontloadFrames) return;
  photoObservedDrives = state.drives;
  photoLastCompletedSource = clipLastFrame;
  if (!photoPresteady) recordDynamicCompletion(state.chartLastDoneMs - playbackStartedMs);
}

void XuesuPulseLabActivity::pollFrontload() {
  display.pulseLabPoll();
  const auto state = display.pulseLabStatus();
  recordFrontloadCompletion(state);
  if (!state.active || state.stopRequested || state.error != xuesuPulseLab::Error::None) {
    stop(notifySession);
    return;
  }
  if (dynamicHaveCompletion && dynamicLastSource == freezeOnSource) {
    stop(false);
    if (notifySession) replyStatus("STOPPED");
    return;
  }
  // PON is short; wait until the DRF is in progress or the driver is ready before
  // filling the session's reusable wire planes. The preceding transfer is synchronous.
  if (state.phase != xuesuPulseLab::Phase::Idle && state.phase != xuesuPulseLab::Phase::Driving) return;
  uint8_t* oldWire = nullptr;
  uint8_t* newWire = nullptr;
  if (!display.pulseLabFrontloadPlanes(oldWire, newWire)) {
    error("frontload_planes_unavailable");
    stop(notifySession);
    return;
  }
  if (photoPreparedSource == UINT32_MAX) {
    photoPreparedSource = warmupLeft ? 0 : (clipLastFrame + 1) % frontloadFrames;
    const uint8_t* targets[6] = {clipBuffer.get() + photoPreparedSource * kFrameBytes};
    std::memcpy(targets + 1, previousTargets, sizeof(previousTargets));
    preparedEligible =
        !warmupLeft && (eligibleSourceBits[photoPreparedSource / 32] & (1U << (photoPreparedSource % 32)));
    const uint8_t slots = (previousEligibility << 1) | preparedEligible;
    const bool boostBlack = state.config.frontloadMode == FrontloadMode::Black;
    if (frontloadFrames == kPhotoFrames) {
      preparedBoost = freeink::xuesuPhotoTransition::encode(boostBlack, targets, oldWire, newWire, slots);
    } else if (boostBlack) {
      const uint8_t* next = nullptr;
      const uint8_t* afterNext = nullptr;
      if (!warmupLeft) {
        next = clipBuffer.get() + ((photoPreparedSource + 1) % frontloadFrames) * kFrameBytes;
        afterNext = clipBuffer.get() + ((photoPreparedSource + 2) % frontloadFrames) * kFrameBytes;
      }
      preparedBoost =
          freeink::xuesuPhotoTransition::encodeCalibrated(targets, next, afterNext, oldWire, newWire, slots);
    } else if (sourceGate == SourceGate::WhiteReturnArea || sourceGate == SourceGate::FullscreenWhiteReturnArea) {
      const bool previousExtended = (previousEligibility & 1U) != 0;
      preparedBoost =
          sourceGate == SourceGate::FullscreenWhiteReturnArea
              ? freeink::xuesuPhotoTransition::encodeFullAreaBlackHistoryWhite(targets, oldWire, newWire,
                                                                               previousExtended)
              : freeink::xuesuPhotoTransition::encodeAreaBlackHistoryWhite(targets, oldWire, newWire, previousExtended);
      // A second white pulse is withheld only when the previous accepted frame actually used W16.
      preparedEligible = preparedBoost;
    } else {
      preparedBoost = freeink::xuesuPhotoTransition::encodeBlackHistoryWhite(targets, oldWire, newWire);
    }
  }
  if (state.phase != xuesuPulseLab::Phase::Idle) return;
  const uint32_t now = millis();
  const auto lateness = static_cast<int32_t>(now - frontloadDueMs);
  if (lateness < 0) return;
  if (!display.pulseLabFrontloadStep(oldWire, newWire, kFrameBytes, preparedBoost)) {
    error("frontload_step_rejected");
    stop(notifySession);
    return;
  }
  // Aim for 100 ms/source. Recover a small overrun over several subsequent frames
  // (at most 5 ms per frame); never skip sources or accumulate unbounded timing debt.
  frontloadDueMs = lateness > 5 ? now + 95 : frontloadDueMs + 100;
  photoPresteady = warmupLeft != 0;
  if (warmupLeft) --warmupLeft;
  if (!photoPresteady || clipLastFrame == UINT32_MAX) ++clipSelectedFrames;
  clipLastFrame = photoPreparedSource;
  photoPreparedSource = UINT32_MAX;
  std::memmove(previousTargets + 1, previousTargets, sizeof(previousTargets) - sizeof(previousTargets[0]));
  previousTargets[0] = clipBuffer.get() + clipLastFrame * kFrameBytes;
  previousEligibility = static_cast<uint8_t>((previousEligibility << 1) | preparedEligible);
}

bool XuesuPulseLabActivity::isChart() const {
  return playbackSource == PlaybackSource::DoseChart || playbackSource == PlaybackSource::ResponseChart;
}

void XuesuPulseLabActivity::startChart(const PlaybackSource source, const bool notify) {
  if (display.pulseLabStatus().active) {
    error(source == PlaybackSource::DoseChart ? "dose_chart_requires_stopped" : "calibration_requires_stopped");
    return;
  }
  if (receiveState != ReceiveState::Command) {
    error("receiver_busy");
    return;
  }
  if (renderer.getDisplayWidth() != kNativeWidth || renderer.getDisplayHeight() != kNativeHeight) {
    error("invalid_native_geometry");
    return;
  }
  auto config = localPlaybackConfig(0);
  config.returnBlackFrames = config.returnWhiteFrames = 0;
  if (source == PlaybackSource::ResponseChart) {
    config.frontloadMode = FrontloadMode::Black;
    config.blackBudget = 30;
    config.whiteBudget = 40;
  } else {
    config.doseChart = true;
  }
  beginSession(config, Mode::Pulse, true, notify, source);
}

void XuesuPulseLabActivity::recordChartCompletion(const xuesuPulseLab::Status& state) {
  if (state.drives == chartCompletedSteps) return;
  // Chart steps are serialized. Only a successful DRF releases the next step.
  const uint32_t elapsed = state.chartLastDoneMs - playbackStartedMs;
  if (playbackSource == PlaybackSource::ResponseChart && state.drives <= freeink::xuesuResponseChart::kStepCount) {
    calibrationDoneMs[state.drives - 1] = elapsed;
  }
  if (chartCompletedSteps == 0) {
    chartFirstDoneMs = elapsed;
  } else {
    const uint32_t gap = elapsed - chartLastDoneMs;
    if (chartCompletedSteps == 1 || gap < chartGapMinMs) chartGapMinMs = gap;
    if (gap > chartGapMaxMs) chartGapMaxMs = gap;
  }
  chartLastDoneMs = elapsed;
  chartCompletedSteps = static_cast<uint8_t>(state.drives);
}

void XuesuPulseLabActivity::pollChart() {
  display.pulseLabPoll();
  const auto state = display.pulseLabStatus();
  recordChartCompletion(state);
  if (!state.active || state.stopRequested || state.error != xuesuPulseLab::Error::None ||
      chartCompletedSteps >= sourceFrameCount()) {
    stop(notifySession);
    return;
  }
  const bool calibration = playbackSource == PlaybackSource::ResponseChart;
  uint8_t* oldWire = nullptr;
  uint8_t* newWire = nullptr;
  if (calibration) {
    if (state.phase != xuesuPulseLab::Phase::Idle && state.phase != xuesuPulseLab::Phase::Driving) return;
    // The planes are reusable after their synchronous SPI transfer. Prepare the
    // next step during BUSY, but launch only once the previous step succeeded.
    const uint8_t next = chartCompletedSteps + (state.phase == xuesuPulseLab::Phase::Driving ? 1 : 0);
    if (next >= sourceFrameCount()) return;
    if (!display.pulseLabFrontloadPlanes(oldWire, newWire)) {
      error("calibration_planes_unavailable");
      stop(notifySession);
      return;
    }
    if (photoPreparedSource != next) {
      preparedBoost = freeink::xuesuResponseChart::encodeStep(next, oldWire, newWire);
      photoPreparedSource = next;
    }
  }
  if (state.phase != xuesuPulseLab::Phase::Idle) return;
  const uint32_t now = millis();
  const uint32_t intervalMs = calibration ? 100 : 108;
  if (chartCompletedSteps != 0 && now - chartLastLaunchMs < intervalMs) return;
  chartLastLaunchMs = now;
  const bool accepted = calibration ? display.pulseLabFrontloadStep(oldWire, newWire, kFrameBytes, preparedBoost)
                                    : display.pulseLabChartStep(chartCompletedSteps);
  if (!accepted) {
    error("chart_step_rejected");
    stop(notifySession);
  }
}

uint32_t XuesuPulseLabActivity::sourceFrameCount() const {
  switch (playbackSource) {
    case PlaybackSource::Clip:
      return clipFrames;
    case PlaybackSource::Comparison:
      return kComparisonFrames;
    case PlaybackSource::PhotoComparison:
      return kPhotoFrames;
    case PlaybackSource::Frontload:
      return frontloadFrames;
    case PlaybackSource::DoseChart:
      return freeink::xuesuDoseChart::kStepCount;
    case PlaybackSource::ResponseChart:
      return freeink::xuesuResponseChart::kStepCount;
  }
  return 0;
}

void XuesuPulseLabActivity::drawPhotoFrame(const uint32_t frame) {
  // Keep the existing native orientation: the right 200x300 source ROI is the
  // photo's lower half in normal Portrait. Copy it 1:1 into both 25-byte halves
  // of each native row, without resampling or modifying the cached source clip.
  const uint8_t* source = clipBuffer.get() + frame * kFrameBytes;
  auto* output = receiveBuffer.get();
  constexpr size_t rowBytes = kNativeWidth / 8;
  constexpr size_t halfBytes = rowBytes / 2;
  for (size_t row = 0; row < kNativeHeight; ++row) {
    const auto* crop = source + row * rowBytes + halfBytes;
    std::memcpy(output + row * rowBytes, crop, halfBytes);
    std::memcpy(output + row * rowBytes + halfBytes, crop, halfBytes);
  }
  photoPreparedSource = frame;
  photoTargetPreviewed = false;
}

void XuesuPulseLabActivity::prepareNextPhotoFrame() {
  if (playbackSource != PlaybackSource::PhotoComparison || playbackState != PlaybackState::Playing || !sessionStarted ||
      receiveState != ReceiveState::Command || clipLastFrame >= kPhotoFrames)
    return;
  const auto state = display.pulseLabStatus();
  if (!state.active || state.stopRequested || state.error != xuesuPulseLab::Error::None ||
      state.phase != xuesuPulseLab::Phase::Driving)
    return;
  const uint32_t next = (clipLastFrame + 1) % kPhotoFrames;
  // Submit has already copied the current target and the driver froze its
  // selectors. Reuse the existing 15 KB receiver while the panel is BUSY, so
  // projection leaves the next Idle-to-drive path. This never submits early or
  // allocates another frame; FRAME/STORE are rejected while playback owns it.
  if (photoPreparedSource != next) drawPhotoFrame(next);
  if (photoTargetPreviewed && photoTargetPreviewDrive == state.drives) return;
  // Preview is optional scratch work, not an accepted target. The HAL publishes
  // nothing until the current physical drive succeeds and a later Idle Submit
  // matches it. Repeated presteady drives invalidate the previous preview even
  // when their next source index stays the same. A rejection uses normal Submit.
  if (display.pulseLabPreviewTarget(receiveBuffer.get(), kFrameBytes)) {
    photoTargetPreviewed = true;
    photoTargetPreviewDrive = state.drives;
  }
}

void XuesuPulseLabActivity::recordPhotoCompletion() {
  if (playbackSource != PlaybackSource::PhotoComparison || clipLastFrame >= kPhotoFrames) return;
  const auto state = display.pulseLabStatus();
  if (state.drives == photoObservedDrives) return;
  photoObservedDrives = state.drives;
  // Generation equality is the physical-completion contract, including a drive
  // drained by Stop. A selected/submitted target alone is never a frozen frame.
  if (state.drivenGeneration != photoTargetGeneration) return;
  photoLastCompletedSource = clipLastFrame;
  if (photoTargetCompleted) return;
  photoTargetCompleted = true;
  if (photoPresteady) return;
  recordDynamicCompletion(millis() - playbackStartedMs);
}

void XuesuPulseLabActivity::recordDynamicCompletion(const uint32_t elapsed) {
  if (!dynamicHaveCompletion) {
    dynamicFirstDoneMs = elapsed;
    dynamicFirstSource = clipLastFrame;
    dynamicHaveCompletion = true;
  } else {
    const uint32_t gap = elapsed - dynamicLastDoneMs;
    if (!dynamicHaveGap || gap < dynamicGapMinMs) dynamicGapMinMs = gap;
    if (gap > dynamicGapMaxMs) dynamicGapMaxMs = gap;
    dynamicHaveGap = true;
  }
  ++dynamicCompletedFrames;
  dynamicLastDoneMs = elapsed;
  dynamicLastSource = clipLastFrame;
  if (clipLastFrame == sourceFrameCount() - 1) ++photoLoopCount;
}

const char* XuesuPulseLabActivity::photoPhaseName() const {
  if (playbackSource != PlaybackSource::PhotoComparison && playbackSource != PlaybackSource::Frontload) return "none";
  if (display.pulseLabStatus().error != xuesuPulseLab::Error::None) return "fault";
  switch (playbackState) {
    case PlaybackState::Stopped:
      return photoFrozen ? "frozen" : "stopped";
    case PlaybackState::Settling:
      return "settling";
    case PlaybackState::Playing:
      return photoPresteady ? "presteady" : "looping";
  }
  return "unknown";
}

void XuesuPulseLabActivity::drawComparisonFrame(const uint32_t frame) {
  // Lab stimulus, not normal UI rendering. Fixed normal Portrait geometry is
  // intentional and checked before launch. The panel driver alone reverses wire
  // order; adding another rotation here would swap the compensation regions.
  auto* pixels = receiveBuffer.get();
  std::memset(pixels, 0xff, kFrameBytes);
  const auto rectangle = [pixels](const int x, const int y, const int width, const int height, const bool white) {
    // Every vertical edge used below is byte aligned after the Portrait rotation.
    for (int px = x; px < x + width; ++px) {
      const size_t offset = (kNativeHeight - 1 - px) * (kNativeWidth / 8) + y / 8;
      std::memset(pixels + offset, white ? 0xff : 0, height / 8);
    }
  };
  const bool blockVisible = frame >= 20 && frame < 112;
  uint32_t offset = 0;
  if (frame >= 40 && frame < 72) {
    const uint32_t phase = (frame - 40) % 6;
    offset = (phase <= 3 ? phase : 6 - phase) * 16;
  } else if (frame >= 72 && frame < 92) {
    offset = 48;
  } else if (frame >= 92 && frame < 112) {
    // One-slot excursions ensure even a narrow block reverses before its 60-scan
    // endpoint budget is exhausted, exercising both return-to-black and white.
    offset = ((frame - 92) & 1U) ? 64 : 48;
  }
  for (int half = 0; half < 2; ++half) {
    const int top = half * (kNativeWidth / 2);
    rectangle(8, top + 24, 134, 160, false);
    if (blockVisible) {
      rectangle(24 + offset, top + 64, 8, 72, true);
      rectangle(174 + offset, top + 64, 8, 72, false);
    }
  }
}

bool XuesuPulseLabActivity::loadBuiltinClip(const PhotoClip requested) {
  namespace clip = freeink::xuesuPulseClip;
  static_assert(clip::frameBytes == kFrameBytes && clip::frameCount == 100 && clip::fpsNum == 10 && clip::fpsDen == 1);
  static_assert(clip::longFrameCount <= kMaxClipFrames && clip::longFrameCount >= clip::frameCount);
  if (builtinClipLoaded && (residentPhotoClip == PhotoClip::Extended || requested == PhotoClip::Reference)) return true;
  const uint32_t frames = requested == PhotoClip::Extended ? clip::longFrameCount : clip::frameCount;
  if (!allocateClip(frames, clip::fpsNum, clip::fpsDen)) return false;
  const size_t bytes = frames * kFrameBytes;
  const bool decoded = requested == PhotoClip::Extended ? clip::decodeLong(clipBuffer.get(), bytes)
                                                        : clip::decode(clipBuffer.get(), bytes);
  if (!decoded) {
    LOG_ERR("XPL", "Built-in clip decode failed");
    clipBuffer.reset();
    clipFrames = clipLoadedFrames = 0;
    error("builtin_clip_decode");
    return false;
  }
  // The original generic XPL1 PLAY contract uses the identical first 100 full native frames.
  // Frontload can address the extension directly from the same single allocation.
  clipFrames = clipLoadedFrames = clip::frameCount;
  clipDurationMs = clip::frameCount * 1000 * clip::fpsDen / clip::fpsNum;
  clipRunningCrc = clip::clipCrc32 ^ 0xffffffffU;
  builtinClipLoaded = true;
  residentPhotoClip = requested;
  return true;
}

void XuesuPulseLabActivity::createClip(char* const* tokens, const size_t count) {
  if (sessionStarted || display.pulseLabStatus().active || playbackState != PlaybackState::Stopped) {
    error("clip_requires_stopped");
    return;
  }
  uint32_t frames = 0;
  uint32_t numerator = 0;
  uint32_t denominator = 0;
  if (count != 5 || !parseUnsigned(tokens[2], frames) || !parseUnsigned(tokens[3], numerator) ||
      !parseUnsigned(tokens[4], denominator) || frames < 1 || frames > kMaxClipFrames || denominator == 0 ||
      numerator < denominator || static_cast<uint64_t>(numerator) > 60ULL * denominator) {
    error("invalid_clip");
    return;
  }
  const uint64_t durationNumerator = static_cast<uint64_t>(frames) * 1000 * denominator;
  if (durationNumerator > 10'000ULL * numerator) {
    error("clip_too_long");
    return;
  }
  if (!receiveBuffer) {
    error("no_memory");
    return;
  }
  if (!allocateClip(frames, numerator, denominator)) return;
  replyStatus("CLIP_READY");
}

bool XuesuPulseLabActivity::allocateClip(const uint32_t frames, const uint32_t numerator, const uint32_t denominator) {
  const size_t bytes = frames * kFrameBytes;
  // CLIP replaces the previous preload. Release first so old+new multi-megabyte clips never coexist.
  // At most 4.5 MB is retained only by this S3 lab Activity; stack/static or internal-RAM fallback
  // would consume the main stack or permanent reader memory. STOP retains it; onExit releases it.
  clipBuffer.reset();
  builtinClipLoaded = false;
  clipFrames = clipLoadedFrames = clipFpsNum = clipFpsDen = clipDurationMs = 0;
  clipRunningCrc = 0xffffffff;
  const auto heap = HalMemory::getPsramHeap();
  if (heap.freeBytes < kClipPsramReserve || bytes > heap.freeBytes - kClipPsramReserve ||
      bytes > heap.largestBlockBytes) {
    LOG_ERR("XPL", "Insufficient PSRAM for clip (%u bytes, free=%u, largest=%u)", static_cast<unsigned>(bytes),
            static_cast<unsigned>(heap.freeBytes), static_cast<unsigned>(heap.largestBlockBytes));
    error("clip_no_memory");
    return false;
  }
  clipBuffer = HalMemory::allocatePsram(bytes);
  if (!clipBuffer) {
    LOG_ERR("XPL", "OOM: preload clip (%u PSRAM bytes)", static_cast<unsigned>(bytes));
    error("clip_no_memory");
    return false;
  }
  clipFrames = frames;
  clipFpsNum = numerator;
  clipFpsDen = denominator;
  const uint64_t durationNumerator = static_cast<uint64_t>(frames) * 1000 * denominator;
  clipDurationMs = static_cast<uint32_t>((durationNumerator + numerator - 1) / numerator);
  return true;
}

void XuesuPulseLabActivity::beginFrame(char* const* tokens, const size_t count, const FramePurpose purpose) {
  uint32_t sequence = 0;
  uint32_t bytes = 0;
  uint32_t checksum = 0;
  if (playbackState != PlaybackState::Stopped) {
    error("playback_owns_targets");
    return;
  }
  switch (purpose) {
    case FramePurpose::StreamTarget:
      if (!sessionStarted || !display.pulseLabStatus().active) {
        error("not_ready");
        return;
      }
      break;
    case FramePurpose::ClipStore:
      if (sessionStarted || display.pulseLabStatus().active || !clipBuffer || clipLoadedFrames >= clipFrames) {
        error("store_not_ready");
        return;
      }
      break;
  }
  if (count != 5 || !parseUnsigned(tokens[2], sequence) || !parseUnsigned(tokens[3], bytes) || bytes != kFrameBytes ||
      std::strlen(tokens[4]) != 8 || !parseUnsigned(tokens[4], checksum, 16)) {
    error("invalid_frame");
    return;
  }
  if ((purpose == FramePurpose::StreamTarget && haveSequence && sequence <= lastSequence) ||
      (purpose == FramePurpose::ClipStore && sequence != clipLoadedFrames)) {
    error("invalid_sequence");
    return;
  }
  frameSequence = sequence;
  expectedCrc = checksum;
  runningCrc = 0xffffffff;
  receivedBytes = 0;
  framePurpose = purpose;
  receiveStartedMs = millis();
  receiveState = ReceiveState::Frame;
  logSerial.printf("XPL1 READY %lu\n", static_cast<unsigned long>(sequence));
}

void XuesuPulseLabActivity::finishFrame() {
  receiveState = ReceiveState::Command;
  if ((runningCrc ^ 0xffffffffU) != expectedCrc) {
    stop(false);
    error("crc_mismatch");
    return;
  }
  if (framePurpose == FramePurpose::ClipStore) {
    std::memcpy(clipBuffer.get() + frameSequence * kFrameBytes, receiveBuffer.get(), kFrameBytes);
    // Identity = IEEE CRC32 over the accepted frame CRCs, each encoded uint32 little endian.
    for (uint8_t byte = 0; byte < 4; ++byte) {
      clipRunningCrc = updateCrc(clipRunningCrc, static_cast<uint8_t>(expectedCrc >> (byte * 8)));
    }
    ++clipLoadedFrames;
    replyStatus("STORED", true);
    return;
  }
  bool accepted = false;
  switch (mode) {
    case Mode::Pulse:
      accepted = display.pulseLabSubmit(receiveBuffer.get(), kFrameBytes);
      break;
    case Mode::StockFast:
      accepted = display.pulseLabStockRefresh(receiveBuffer.get(), kFrameBytes, false);
      break;
    case Mode::StockFull:
      accepted = display.pulseLabStockRefresh(receiveBuffer.get(), kFrameBytes, true);
      break;
  }
  if (!accepted) {
    error(errorName(display.pulseLabStatus().error));
    stop(false);
    return;
  }
  haveSequence = true;
  lastSequence = frameSequence;
  // ACK is a CRC-checked accepted target. Pulse driving happens in subsequent Poll calls.
  replyStatus("ACK", true);
}

void XuesuPulseLabActivity::resetPlaybackDiagnostics() {
  playbackState = PlaybackState::Stopped;
  playbackStartedMs = playbackStoppedMs = 0;
  clipSelectedFrames = clipSkippedFrames = 0;
  clipLastFrame = UINT32_MAX;
  playbackComplete = false;
  chartCompletedSteps = 0;
  chartLastLaunchMs = chartFirstDoneMs = chartLastDoneMs = chartGapMinMs = chartGapMaxMs = 0;
  photoLastLaunchMs = 0;
  photoPreparedSource = UINT32_MAX;
  photoTargetPreviewDrive = 0;
  photoTargetPreviewed = false;
  photoHaveLaunched = photoTargetLaunched = photoTargetCompleted = photoFrozen = false;
  photoPresteady = true;
  photoTargetGeneration = photoObservedDrives = photoLoopCount = 0;
  photoLastCompletedSource = photoFrozenSource = UINT32_MAX;
  dynamicHaveCompletion = dynamicHaveGap = false;
  dynamicCompletedFrames = dynamicFirstDoneMs = dynamicLastDoneMs = 0;
  dynamicGapMinMs = dynamicGapMaxMs = 0;
  dynamicFirstSource = dynamicLastSource = UINT32_MAX;
}

uint32_t XuesuPulseLabActivity::playbackElapsedMs() const {
  return playbackState == PlaybackState::Stopped ? playbackStoppedMs : millis() - playbackStartedMs;
}

void XuesuPulseLabActivity::freezePlayback() {
  if (playbackState != PlaybackState::Stopped) playbackStoppedMs = millis() - playbackStartedMs;
  playbackState = PlaybackState::Stopped;
}

void XuesuPulseLabActivity::pollPlayback() {
  if (playbackState == PlaybackState::Stopped) return;
  const auto state = display.pulseLabStatus();
  // Never feed another target after a limit, fault, or requested stop, even during its drain.
  if (!sessionStarted || !state.active || state.stopRequested || state.error != xuesuPulseLab::Error::None) {
    stop(notifySession);
    return;
  }
  const uint32_t elapsed = millis() - playbackStartedMs;
  const uint32_t frames = sourceFrameCount();
  const uint32_t duration = playbackSource == PlaybackSource::Comparison ? kComparisonFrames * 100 : clipDurationMs;
  if (playbackState == PlaybackState::Playing) {
    // Select a target only while the driver is ready for another drive;
    // intermediate targets during BUSY would reset pixel budgets without
    // being displayed. Serial FRAME keeps its independent accept-during-BUSY contract.
    if (state.phase != xuesuPulseLab::Phase::Idle) return;
    uint64_t slot = 0;
    switch (playbackSource) {
      case PlaybackSource::DoseChart:
      case PlaybackSource::ResponseChart:
      case PlaybackSource::Frontload:
        return;  // The fixed chart has no video target buffer.
      case PlaybackSource::Clip:
        slot = static_cast<uint64_t>(elapsed) * clipFpsNum / (1000ULL * clipFpsDen);
        break;
      case PlaybackSource::Comparison:
        slot = elapsed / 100;
        break;
      case PlaybackSource::PhotoComparison:
        // Loop only after the current generation physically completes (or was
        // already settled). The seam is a normal submit: no baseline or cleanup.
        slot = clipLastFrame == UINT32_MAX ? 0 : clipLastFrame;
        if (photoPresteady && photoTargetCompleted && elapsed >= kPhotoPresteadyMs + 100) {
          photoPresteady = false;
          slot = 1;
        } else if (!photoPresteady && photoTargetCompleted) {
          slot = (clipLastFrame + 1) % kPhotoFrames;
        }
        break;
    }
    const uint32_t selected = slot >= frames ? frames - 1 : static_cast<uint32_t>(slot);
    if (clipLastFrame == UINT32_MAX || selected > clipLastFrame ||
        (playbackSource == PlaybackSource::PhotoComparison && selected != clipLastFrame)) {
      const uint8_t* pixels = nullptr;
      switch (playbackSource) {
        case PlaybackSource::DoseChart:
        case PlaybackSource::ResponseChart:
        case PlaybackSource::Frontload:
          return;
        case PlaybackSource::Clip:
          pixels = clipBuffer.get() + selected * kFrameBytes;
          break;
        case PlaybackSource::Comparison:
          drawComparisonFrame(selected);
          pixels = receiveBuffer.get();
          break;
        case PlaybackSource::PhotoComparison:
          if (photoPreparedSource != selected) drawPhotoFrame(selected);
          pixels = receiveBuffer.get();
          break;
      }
      uint32_t generation = 0;
      if (!display.pulseLabSubmit(pixels, kFrameBytes, &generation)) {
        error(errorName(display.pulseLabStatus().error));
        stop(notifySession);
        return;
      }
      if (playbackSource != PlaybackSource::PhotoComparison) {
        clipSkippedFrames += clipLastFrame == UINT32_MAX ? selected : selected - clipLastFrame - 1;
      }
      ++clipSelectedFrames;
      clipLastFrame = selected;
      if (playbackSource == PlaybackSource::PhotoComparison) {
        photoTargetGeneration = generation;
        photoTargetLaunched = false;
        const auto submitted = display.pulseLabStatus();
        // A genuinely settled duplicate has no DRF to await. Do not fabricate a
        // physical completion or replace photoLastCompletedSource when skipping it.
        photoTargetCompleted =
            !submitted.pendingPixels && !submitted.remainingFrames && submitted.settledGeneration == generation;
        if (photoTargetCompleted && selected == kPhotoFrames - 1) ++photoLoopCount;
      }
    }
    // BUSY may span the clip end. The first later Idle pass must submit the clamped final frame
    // before entering Settling; the timeline reaching its end alone is not completion.
    if (playbackSource != PlaybackSource::PhotoComparison && elapsed >= duration && clipLastFrame == frames - 1) {
      playbackState = PlaybackState::Settling;
    }
  }
  if (playbackState != PlaybackState::Settling) return;
  const auto finalState = display.pulseLabStatus();
  if (clipLastFrame == frames - 1 && finalState.pendingPixels == 0 && finalState.remainingFrames == 0 &&
      !finalState.powered && finalState.phase == xuesuPulseLab::Phase::Idle) {
    playbackComplete = true;
    stop(notifySession);
  }
}

#endif
