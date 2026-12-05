#pragma once

#include <cstddef>
#include <cstdint>

// Experimental, single-owner interface. No background task owns these objects.
// The application reaches this backend only through HalDisplay.
namespace xuesuPulseLab {

enum class Phase : uint8_t { Stopped, Idle, PoweringOn, Driving, PoweringOff, Fault };
enum class BudgetMode : uint8_t { Legacy, History, Quality };
enum class FrontloadMode : uint8_t { Off, Black, White };
enum class Error : uint8_t {
  None,
  NotReady,
  InvalidConfig,
  InvalidFrame,
  NoMemory,
  BaselineFailed,
  BusyTimeout,
  BusyNotAsserted,
  SessionLimit,
  DriveLimit,
  Interrupted
};

struct Config {
  BudgetMode budgetMode = BudgetMode::Legacy;  // History requires equal black/white budgets.
  uint8_t activeFrames = 1;
  uint8_t blackBudget = 8;
  uint8_t whiteBudget = 8;
  uint8_t returnBlackFrames = 0;  // Quality only: zero or one configured batch, independent of linear position.
  uint8_t returnWhiteFrames = 0;
  uint16_t returnStartByteInRow = 0;  // Native 50-byte rows: 0=full, 25=normal Portrait's lower half.
  // Quality 6 @ 200 Hz only: native columns 0..199 (normal Portrait's upper half)
  // receive two additional white scans after the common six-scan phase.
  bool splitWhiteBoost = false;
  // Local photo comparison only: every native row must contain identical 25-byte
  // halves. Enable immediately after Begin; counters still describe the full panel.
  bool mirroredInput = false;
  // Explicit local-photo opt-in, only with mirroredInput's validated settings.
  // Pulse playback runs until Stop/fault; ordinary and stock-reference caps remain.
  bool continuousPhotoLoop = false;
  // Mirrored photo only: both halves use white8; the lower half's first successful
  // white pulse after actual black drive receives white10. No voltage change.
  bool firstWhitePhotoBoost = false;
  uint16_t scanHz = 50;        // Datasheet nominal rate; not a measured optical frame rate.
  bool holdPower = true;       // Keep HV between pending pulses; power off when settled.
  uint32_t spiHz = 4'000'000;  // Lab allowlist: 4, 8, or 10 MHz. Begin's white baseline uses 4 MHz.
  uint32_t maxSessionMs = 30'000;
  uint32_t maxDrives = 512;
  // Calibration only. Each explicit step selects physical doses from a fixed ten-scan LUT.
  bool doseChart = false;
  // Local mirrored A/B movie. The caller supplies both validated controller planes.
  FrontloadMode frontloadMode = FrontloadMode::Off;
};

struct Status {
  Phase phase = Phase::Stopped;
  Error error = Error::None;
  Config config{};
  bool active = false;
  bool stopRequested = false;
  bool powered = false;
  uint32_t submittedGeneration = 0;
  uint32_t drivenGeneration = 0;  // Source generation of the last successful physical drive.
  uint32_t settledGeneration = 0;
  uint32_t pendingPixels = 0;
  uint32_t remainingFrames = 0;
  uint32_t drives = 0;           // Successful activations, modulo 2^32; compare with unsigned differences.
  uint32_t chartLastDoneMs = 0;  // millis() at a direct chart/movie DRF completion, before POF.
  uint32_t frontloadDrives = 0;  // Successful movie DRFs containing a first-pulse extension.
  uint8_t lastActiveFrames = 0;  // Successfully delivered baseline scans; excludes split-white extension.
  uint64_t totalActiveFrames = 0;
  uint64_t returnBlackPixelFrames = 0;  // Successfully delivered extra pixel x scan units, not full-screen frames.
  uint64_t returnWhitePixelFrames = 0;
  uint64_t boostWhitePixelFrames = 0;  // Successful white6->8 pixel x 2 scans (both halves in first-white mode).
  uint32_t boostWhiteDrives = 0;       // Successful activations containing that extension; a subset of drives.
  uint64_t firstWhitePixelFrames = 0;  // Successful lower-half white8->10 pixel x 2 scans.
  uint32_t firstWhiteDrives = 0;
  uint8_t lastWaveformFrames = 0;   // Last successful pulse's LUT duration; excludes controller-mandated end frames.
  uint32_t busyPreviewCommits = 0;  // Successful completion bookkeeping prepared during BUSY and then committed.
  uint32_t targetPreviewHits = 0;   // Forecasts adopted by a matching, later real target submission.
  uint32_t duplicateSubmissions = 0;
  uint32_t busSpiHz = 4'000'000;  // Current bus setting; restored to 4 MHz on Stop/fault.
  uint32_t lastPrepareUs = 0;     // Pulse selector generation, excluding LUT/PLL and transfers.
  uint32_t lastCompleteUs = 0;    // Budget/baseline bookkeeping after observing drive completion.
  uint32_t lastSubmitUs = 0;      // Valid target's budget update/copy; includes duplicate submissions.
  uint32_t lastPowerOnUs = 0;     // Separate PON command -> poll observes completion.
  uint32_t lastPowerOffUs = 0;    // Separate POF command -> poll observes completion.
  uint32_t lastWaveformUs = 0;    // Pulse PLL/LUT writes; stock reset/register/LUT preparation.
  uint32_t lastTransferUs = 0;
  // DRF -> poll observes completion, before budget bookkeeping. No ISR/edge timestamp.
  // Auto-power/stock mode includes its PON/DRF/POF cycle; separate power metrics stay unused there.
  uint32_t lastBusyUs = 0;
  // Pulse-only diagnostics. Trigger time is the DRF/auto-refresh command write,
  // already included in BusyUs; it excludes the auto-refresh command's data byte.
  uint32_t lastTriggerUs = 0;
  // Longest gap between drive BUSY polls, starting after the command returns.
  // These describe polling granularity, not GPIO edge timestamps or exact latency.
  uint32_t lastBusyPollGapUs = 0;
  uint32_t maxBusyPollGapUs = 0;
  uint32_t elapsedMs = 0;     // Milliseconds modulo 2^32; never a continuous-photo stop condition.
  uint32_t firstDriveUs = 0;  // Submit -> first completed drive consuming this target's budget.
  uint32_t settledUs = 0;     // Submit -> exhausted software budget, not optical convergence.
  uint64_t totalTransferUs = 0;
  uint64_t totalBusyUs = 0;
  uint64_t totalTriggerUs = 0;  // Includes attempts that fault before BusyUs can be accumulated.
  uint64_t totalPrepareUs = 0;
  uint64_t totalCompleteUs = 0;
  uint64_t totalSubmitUs = 0;
  uint64_t totalPowerOnUs = 0;
  uint64_t totalPowerOffUs = 0;
  uint64_t totalWaveformUs = 0;
};

}  // namespace xuesuPulseLab

#if FREEINK_DEVICE_XUESU_300 && CROSSMUX_XUESU_PULSE_LAB
namespace freeink {
// Begin allocates the session storage and establishes a stock full-white baseline.
// Its cold full refresh is blocking. Submit copies the caller's complete native
// framebuffer; the caller may reuse it immediately. Poll never waits for BUSY.
bool xuesuPulseLabBegin();
bool xuesuPulseLabConfigure(const xuesuPulseLab::Config& config);
// Queue the next numbered chart step. Poll counts it only after DRF BUSY completes.
bool xuesuPulseLabChartStep(uint8_t step);
// Borrow two 15,000-byte wire planes from the active direct movie session until Stop/fault.
bool xuesuPulseLabFrontloadPlanes(uint8_t*& oldWire, uint8_t*& newWire);
// Transfers the planes synchronously while Idle. Poll counts the activation at BUSY completion.
bool xuesuPulseLabFrontloadStep(const uint8_t* oldWire, const uint8_t* newWire, size_t bytes, bool boosted);
bool xuesuPulseLabSubmit(const uint8_t* framebuffer, size_t bytes, uint32_t* generation = nullptr);
// Optional CPU work for a future local photo. A preview never submits a target,
// transfers panel data or accounts for a drive. Submit is still required.
bool xuesuPulseLabPreviewTarget(const uint8_t* framebuffer, size_t bytes);
void xuesuPulseLabPoll();
// Stop performs a bounded drain of the in-flight operation, powers off, and frees
// session storage. It never starts a new refresh or drains the remaining target
// budget. PON without DRF is followed only by POF. Stop must precede destruction
// of the application's framebuffer, including when freezing continuous photos.
void xuesuPulseLabStop();
xuesuPulseLab::Status xuesuPulseLabStatus();
// Blocking stock reference path, valid only with no pending pulse budget/drive.
// A pulse-invalidated native baseline forces the first reference frame to FULL.
bool xuesuPulseLabStockRefresh(const uint8_t* framebuffer, size_t bytes, bool full);
}  // namespace freeink
#endif
