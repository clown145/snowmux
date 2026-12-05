"""Compare a calibrated three-frame pixel policy with the v18 clip drive on the host."""

import argparse
import json
from pathlib import Path

import numpy as np

from prepare_xuesu_pulse_clip import verified_movie_frames
from xuesu_pulse_lab import Clip, WIDTH, HEIGHT, pixel
from xuesu_response_model import State, advance, supported


SCANS = {".": 0, "b": 6, "B": 12, "w": 8}
LIMIT = (30, 40)  # indexed by target colour: black, white
WEIGHTS = (1.0, 0.5, 0.25)
CURRENT_FRAME_MARGIN = 0.02  # fraction of the chart's local white-to-black span


def optical_error(model, level, white):
    # The aged chart bar is zero. Real moving black can be appreciably darker.
    black = model.get("latent_target", {}).get("black", 0.0)
    return max(0.0, 1.0 - level) if white else max(0.0, level - black)


def reference_actions(targets, extended):
    """v18 first drive plus four follow-ups; startup has a settled white screen."""
    previous, run_length, boosted = True, 5, False
    actions = []
    for white, extension in zip(targets, extended, strict=True):
        if white != previous:
            run_length = 0
            boosted = not white and extension
        command = "."
        if run_length < (4 if boosted else 5):
            command = "w" if white else "b"
            if boosted and run_length == 0:
                command = "B"
        actions.append(command)
        run_length += 1
        previous = white
    return actions


def choose(model, state, spent, targets, extended, reference, reference_white=None):
    """Select today's action. All predictions use the same global waveform as v18."""
    safe = reference[0] if SCANS[reference[0]] + spent <= LIMIT[targets[0]] else "."
    if not model["validated"] or not supported(model, state, safe):
        return safe, False
    baseline_error = optical_error(model, advance(model, state, safe).white, targets[0])
    if reference_white is not None:
        baseline_error = min(baseline_error, optical_error(model, reference_white, targets[0]))

    def search(before, used, i):
        white = targets[i]
        options = (".", "w") if white else ((".", "b", "B") if extended[i] else (".", "b"))
        best = (float("inf"), 0, ".")
        for command in options:
            scans = used + SCANS[command]
            if scans > LIMIT[white] or not supported(model, before, command):
                continue
            after = advance(model, before, command)
            error = optical_error(model, after.white, white)
            # Bound the permitted change to today's contrast independently of
            # future gains. Never drive towards a future colour early.
            if i == 0 and error > baseline_error + CURRENT_FRAME_MARGIN:
                continue
            cost = WEIGHTS[i] * error ** 2
            if i + 1 < len(targets):
                next_used = scans if white == targets[i + 1] else 0
                cost += search(after, next_used, i + 1)[0]
            best = min(best, (cost, SCANS[command], command))
        return best

    cost, _, command = search(state, spent, 0)
    return (command, True) if cost < float("inf") else (safe, False)


def compare(model, frames, spacing):
    if not model["validated"]:
        raise ValueError("held-out calibration did not pass; no panel policy comparison")
    if not 1 <= spacing <= WIDTH // 2:
        raise ValueError("sample spacing must be 1..200 native pixels")
    stride = WIDTH // 8
    crop = [int.from_bytes(b"".join(frame[j + stride // 2:j + stride]
                                    for j in range(0, len(frame), stride)), "big") for frame in frames]
    boost = [(crop[i - 1] & ~bits).bit_count() >= 5000 for i, bits in enumerate(crop)]
    # Five source-0 warmup drives, one full loop, then two preview-only frames.
    ids = [0] * 5 + list(range(1, len(frames))) + [0, 1, 2]
    ext = [False] * 5 + [boost[i] for i in ids[5:]]
    cohorts = {key: {"samples": 0, "current_error_sum": 0.0, "planned_error_sum": 0.0}
               for key in ("first_black", "first_white", "held_black", "held_white")}
    total = decisions = changed = unsupported = untrusted_history = 0
    for y in range(spacing // 2, HEIGHT, spacing):
        for x in range(WIDTH // 2 + spacing // 2, WIDTH, spacing):
            goals = [bool(pixel(frames[i], x, y)) for i in ids]
            original = reference_actions(goals, ext)
            current = proposed = State()
            previous, spent = True, 0
            trusted = True  # Both trajectories start at the measured white baseline.
            for i, (goal, original_drive) in enumerate(zip(goals[:-2], original)):
                if goal != previous:
                    spent = 0
                command = original_drive if spent + SCANS[original_drive] <= LIMIT[goal] else "."
                original_next = advance(model, current, original_drive)
                original_supported = supported(model, current, original_drive)
                if i >= 5 and trusted and original_supported:
                    command, planned = choose(model, proposed, spent, goals[i:i+3], ext[i:i+3], original[i:i+3],
                                              original_next.white)
                    decisions += planned
                if i >= 5:
                    changed += command != original_drive
                in_range = original_supported and supported(model, proposed, command)
                # A later in-range command cannot correct a previously unknown
                # starting brightness. Only the next white calibration baseline can.
                trusted = trusted and in_range
                current = original_next
                proposed = advance(model, proposed, command)
                spent += SCANS[command]
                if i >= 5:
                    total += 1
                    unsupported += not in_range
                    untrusted_history += not trusted
                    if trusted:
                        row = cohorts[("held_" if goal == previous else "first_") + ("white" if goal else "black")]
                        row["samples"] += 1
                        row["current_error_sum"] += optical_error(model, current.white, goal)
                        row["planned_error_sum"] += optical_error(model, proposed.white, goal)
                previous = goal
    for result in cohorts.values():
        for mode in ("current", "planned"):
            error = result.pop(mode + "_error_sum")
            result[mode + "_mean_error"] = error / result["samples"] if result["samples"] else None
    return {"measurement": "host model prediction; not optical or timing verification",
            "pixel_slots": total, "grid_spacing": spacing, "model_decisions": decisions,
            "changed_actions": changed, "unsupported_steps": unsupported,
            "steps_excluded_for_history": untrusted_history,
            "physical_frames_per_loop": len(frames), "extended_steps_per_loop": sum(boost),
            "in_range_predicted_errors": cohorts}


def white_drives_to_saturation(model):
    """Use the darkest possible initial latent state to bound every white run."""
    if not model["validated"] or model.get("hold") != "relax_to_reference":
        raise ValueError("the lookahead profile requires a validated saturation and relaxation model")
    state = State(white=model["latent_target"]["black"])
    for count in range(1, LIMIT[True] // SCANS["w"] + 1):
        state = advance(model, state, "w")
        if state.white >= 1.0:
            return count
    raise ValueError("white saturation is outside the existing white dose budget")


def compare_lookahead(model, frames):
    """Simulate the deployed upper/lower selectors for every pixel at cold start and wrap."""
    minimum_white = white_drives_to_saturation(model)
    if minimum_white != 2:
        raise ValueError(f"calibration gives {minimum_white} white drives; deployed profile expects two")
    data = np.frombuffer(b"".join(frames), np.uint8).reshape(len(frames), HEIGHT, WIDTH // 8)
    goals = np.unpackbits(data[:, :, WIDTH // 16:], axis=2).astype(bool)
    boost = [bool(np.count_nonzero(goals[i-1] & ~goal) >= 5000) for i, goal in enumerate(goals)]
    previous = np.ones_like(goals[0])
    white_age = np.full(previous.shape, 5, np.uint8)
    black_age = np.zeros_like(white_age)
    first_boosted = np.zeros_like(previous)
    withheld = np.zeros_like(previous)
    reference = np.ones(previous.shape)
    candidate = reference.copy()
    gain = np.array([model["relaxation_per_hold"], *(model["gain"][a] for a in "bBw")])
    target = np.array([0.0, model["latent_target"]["black"], model["latent_target"]["black"],
                       model["latent_target"]["white"]])

    def propagate(state, actions):
        endpoint = np.where(actions == 0, np.clip(state, 0., 1.), target[actions])
        state += gain[actions] * (endpoint - state)

    loops = []
    steps = [0] * 5 + list(range(1, len(frames))) + [0] + list(range(1, len(frames))) + [0]
    for step, source in enumerate(steps):
        warmup = step < 5
        if step >= 5 and (step-5) % len(frames) == 0:
            loops.append(dict(skipped_white_pixel_drives=0, white_to_black=0, affected_reversals=0,
                              first_black_gain_sum=0., first_white_loss_sum=0., black_to_white=0,
                              white_loss_max=0., best_freeze_source=None,
                              best_freeze_gain_sum=0., best_freeze_pixels=0))
        now = goals[source]
        reversal = previous & ~now
        affected = reversal & withheld
        withheld &= now
        first_boosted = (first_boosted & ~now) | (reversal & (not warmup and boost[source]))
        actions = np.zeros(now.shape, dtype=np.uint8)
        actions[now & (white_age < 5)] = 3
        actions[~now & (black_age < np.where(first_boosted, 4, 5))] = 1
        actions[reversal & first_boosted] = 2
        skip = (actions == 3) & (white_age >= minimum_white) & (not warmup)
        skip &= ~(goals[(source + 1) % len(frames)] & goals[(source + 2) % len(frames)])
        withheld |= skip
        propagate(reference, actions)
        propagate(candidate, np.where(skip, 0, actions))
        if not warmup:
            result = loops[-1]
            diff = np.minimum(1., reference) - np.minimum(1., candidate)
            n = int(affected.sum())
            gain_sum = float(diff[affected].sum())
            result["skipped_white_pixel_drives"] += int(skip.sum())
            result["white_to_black"] += int(reversal.sum())
            result["affected_reversals"] += n
            result["first_black_gain_sum"] += gain_sum
            first_white = ~previous & now
            result["first_white_loss_sum"] += float(diff[first_white].sum())
            result["black_to_white"] += int(first_white.sum())
            result["white_loss_max"] = max(result["white_loss_max"], float(np.max(diff, where=now, initial=0.)))
            # Choose a frame inside the excerpt for a reproducible cold LONGTEST.
            if 2 <= source < len(frames) - 2 and gain_sum > result["best_freeze_gain_sum"]:
                result.update(best_freeze_gain_sum=gain_sum, best_freeze_source=source, best_freeze_pixels=n)
        white_age = np.where(now, np.minimum(white_age + 1, 5), 0)
        black_age = np.where(now, 0, np.minimum(black_age + 1, 5))
        previous = now
    for result in loops:
        n = result["affected_reversals"]
        result["mean_first_black_gain_on_affected"] = result.pop("first_black_gain_sum") / n if n else None
        n = result["black_to_white"]
        result["mean_first_white_loss"] = result.pop("first_white_loss_sum") / n if n else None
    return {"measurement": "selector counts are exact; brightness deltas are model predictions, including unmeasured histories",
            "white_drives_to_saturation": minimum_white, "future_frames": 2, "extended_steps_per_loop": sum(boost),
            "cold_and_second_loop": loops}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="photo fit report containing validated model")
    parser.add_argument("video", type=Path)
    parser.add_argument("reference_xpl", type=Path)
    parser.add_argument("--spacing", type=int, default=32, help="native pixels between sample points")
    parser.add_argument("--lookahead", action="store_true", help="verify the v20 deployed two-frame profile on every pixel")
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
        if report.get("chart") != "response_v2" or "hold_drift_max" not in report["validation"]:
            raise ValueError("refit the response_v2 capture including measured HOLD drift")
        model = report["model"]
        if not model["validated"]:
            raise ValueError("held-out calibration did not pass")
        frames = verified_movie_frames(args.video, Clip(args.reference_xpl))
        result = compare_lookahead(model, frames) if args.lookahead else compare(model, frames, args.spacing)
        hash_key = "video_sha256" if "video_sha256" in report else "photo_sha256"
        result["calibration_" + hash_key] = report[hash_key]
        if "origin" in report:
            result["calibration_origin"] = report["origin"]
        print(json.dumps(result, indent=2, allow_nan=False))
    except (OSError, KeyError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
