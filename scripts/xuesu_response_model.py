"""Optical whiteness on the chart's local reference scale, per successful drive."""

from dataclasses import dataclass
import math

import numpy as np


@dataclass(frozen=True)
class State:
    white: float = 1.0
    direction: str = "none"
    held: int = 0
    latent: float | None = None


def advance(model, state, action):
    if model.get("hold") == "relax_to_reference":
        latent = state.white if state.latent is None else state.latent
        if action == ".":
            target = min(1.0, max(0.0, latent))
            latent += model["relaxation_per_hold"] * (target - latent)
            return State(min(1.0, latent), state.direction, state.held + 1, latent)
        direction = "white" if action == "w" else "black"
        latent += model["gain"][action] * (model["latent_target"][direction] - latent)
        return State(min(1.0, latent), direction, 0, latent)
    if action == ".":
        return State(state.white, state.direction, state.held + 1)
    target = {"b": 0.0, "B": 0.0, "w": 1.0}[action]
    direction = "white" if target else "black"
    gain = model["gain"][action]
    if state.direction not in ("none", direction):
        gain *= model["reverse"]
        if state.held:
            gain *= model["reverse_after_hold"]
    gain = min(1.0, max(0.0, gain))
    return State(state.white + gain * (target - state.white), direction, 0)


def _key(state, action):
    return f"{action}/{state.direction}/{int(_hold_count(state) > 0)}"


def _hold_count(state):
    return 0 if state.direction == "none" else state.held


def supported(model, state, action):
    """True inside sampled range only. Callers separately require model['validated']."""
    bounds = model["support"].get(_key(state, action))
    if not bounds:
        return False
    if len(bounds) == 6:
        latent = state.white if state.latent is None else state.latent
        if not bounds[4] - .02 <= latent <= bounds[5] + .02:
            return False
    return bounds[0] - 0.02 <= state.white <= bounds[1] + 0.02 and bounds[2] <= _hold_count(state) <= bounds[3]


def _parameters(p):
    return {"gain": dict(zip("bBw", map(float, p[:3]))),
            "reverse": float(p[3]) if len(p) >= 4 else 1.0,
            "reverse_after_hold": float(p[4]) if len(p) >= 5 else 1.0}


def _encode(histories):
    return np.array([[".bBw".index(c) for c in h] for h in histories], dtype=np.uint8).T


def _predict(p, steps):
    # Vectorize different histories; time still advances one successful drive at a time.
    white = np.ones(steps.shape[1])
    direction = np.zeros(steps.shape[1], dtype=np.int8)
    held = np.zeros(steps.shape[1], dtype=bool)
    gains = np.array([0.0, *p[:3]])
    for actions in steps:
        drive = actions != 0
        toward_white = actions == 3
        sign = np.where(toward_white, 1, -1)
        reverse = drive & (direction != 0) & (direction != sign)
        gain = gains[actions]
        if len(p) >= 4:
            gain = np.where(reverse, gain * p[3], gain)
        if len(p) >= 5:
            gain = np.where(reverse & held, gain * p[4], gain)
        white += np.minimum(gain, 1) * (toward_white - white)
        direction = np.where(drive, sign, direction)
        held = ~drive
    return white


def _predict_relaxation(p, steps):
    # Optical white saturates before additional white pulses lose their ability
    # to delay a later return to black. The latent drive coordinate is unitless.
    gains = np.array([p[5], *p[:3]])
    latent = np.ones(steps.shape[1])
    for actions in steps:
        target = np.where(actions == 3, p[4], p[3])
        target = np.where(actions == 0, np.clip(latent, 0.0, 1.0), target)
        latent += gains[actions] * (target - latent)
    return np.minimum(1.0, latent)


def _jacobian(p, steps, predict):
    base = predict(p, steps)
    return np.column_stack([(predict(p + unit * 1e-5, steps) - base) / 1e-5
                            for unit in np.eye(len(p))])


def _solve(initial, steps, measured, predict, lower, upper):
    p = np.array(initial, dtype=float)
    damping = 1e-3
    for _ in range(65):
        residual = predict(p, steps) - measured
        jacobian = _jacobian(p, steps, predict)
        delta = np.linalg.solve(jacobian.T @ jacobian + damping * np.eye(len(p)), -jacobian.T @ residual)
        candidate = np.clip(p + delta, lower, upper)
        error = predict(candidate, steps) - measured
        if error @ error < residual @ residual:
            if np.max(np.abs(candidate - p)) < 1e-6:
                p = candidate
                break
            p = candidate
            damping = max(1e-8, damping / 3)
        else:
            damping *= 6
            if damping > 1e4:
                break
    return p


def fit_response(patches):
    """Fit train histories only; duplicate endpoints estimate repeatability and carry one vote."""
    by_split = {"train": {}, "holdout": {}}
    for patch in patches:
        split = "holdout" if patch["held_out"] else "train"
        by_split[split].setdefault(patch["actions"], []).append(patch["white"])
    train, test = by_split.values()
    if train.keys() & test.keys():
        raise ValueError("holdout contains a duplicate training history")
    if len(train) < 8 or len(test) < 3:
        raise ValueError("insufficient independent training or holdout histories")
    spreads = [max(values) - min(values) for groups in by_split.values()
               for values in groups.values() if len(values) > 1]
    if not spreads:
        raise ValueError("missing spatial repeats to check measurement quality")
    y = np.array([np.median(vals) for vals in train.values()])
    steps = _encode(train)
    candidates = []
    for n in (3, 4, 5):
        candidates.append((_predict, [0.35, 0.55, 0.55, 1.0, 1.0][:n],
                           [0.01, 0.01, 0.01, 0.20, 0.20][:n], [0.99, 0.99, 0.99, 1.80, 1.80][:n]))
    # Only add a moving black endpoint if distinct training histories actually
    # cross the aged black reference by more than our spatial repeat tolerance.
    if np.count_nonzero(y < -.12) >= 2:
        candidates.append((_predict_relaxation, [.42, .83, .83, -.36, 1.15, .09],
                           [.05, .05, .05, -.80, 1.0, 0.0], [1.0, 1.0, 1.0, -.02, 2.1, .50]))
    best = None
    for predict, initial, lower, upper in candidates:
        p = _solve(initial, steps, y, predict, lower, upper)
        jacobian = _jacobian(p, steps, predict)
        cond = float(np.linalg.cond(jacobian))
        if not math.isfinite(cond) or cond > 1000:
            continue
        residual = predict(p, steps) - y
        # Training-only BIC, with a 1% reference-span noise floor.
        bic = len(y) * math.log(max(1e-4, float(np.mean(residual ** 2)))) + len(p) * math.log(len(y))
        if best is None or bic < best[0]:
            best = (bic, p, cond, predict, initial, lower, upper)
    if best is None:
        raise ValueError("calibration sequences do not identify independent pulse gains")
    _, p, cond, predict, initial, lower, upper = best
    if predict is _predict_relaxation:
        model = dict(schema=2, hold="relax_to_reference", gain=dict(zip("bBw", map(float, p[:3]))),
                     latent_target={"black": float(p[3]), "white": float(p[4])},
                     relaxation_per_hold=float(p[5]))
    else:
        model = dict(_parameters(p), schema=1, hold="constant")
    model.update(state_scale="local_white=1,local_chart_black=0", support={})
    support = model["support"]
    for history in train:
        state = State()
        for action in history:
            key = _key(state, action)
            held = _hold_count(state)
            bounds = support.setdefault(key, [state.white, state.white, held, held])
            bounds[:4] = [min(bounds[0], state.white), max(bounds[1], state.white),
                          min(bounds[2], held), max(bounds[3], held)]
            if model["schema"] == 2:
                latent = state.white if state.latent is None else state.latent
                if len(bounds) == 4:
                    bounds += [latent, latent]
                bounds[4:6] = [min(bounds[4], latent), max(bounds[5], latent)]
            state = advance(model, state, action)
    predicted = predict(p, _encode(test))
    errors = np.abs(predicted - [np.median(v) for v in test.values()])
    # Same actions ending at different times directly test the predicted HOLD response.
    # Report each endpoint even when camera variation makes the difference uncertain.
    hold_matches = {}
    for history, vals in {**train, **test}.items():
        driven = history.lstrip(".")
        if driven:
            last_drive = driven.rstrip(".")
            hold_matches.setdefault(last_drive, {})[len(driven) - len(last_drive)] = float(np.median(vals))
    hold_matches = {history: durations for history, durations in hold_matches.items() if len(durations) > 1}
    if not hold_matches:
        raise ValueError("missing matched endpoints for HOLD drift")
    hold_drift = max(max(v.values()) - min(v.values()) for v in hold_matches.values())
    # One erroneous held-out transition should not be hidden by the mean.
    limits = {"heldout_mae": 0.08, "heldout_max": 0.18, "repeat_max": 0.12, "hold_drift_max": 0.12}
    metrics = {"heldout_mae": float(np.mean(errors)), "heldout_max": float(np.max(errors)),
               "repeat_max": float(max(spreads)), "hold_drift_max": float(hold_drift)}
    extra = {}
    if model["schema"] == 2:
        # Constant HOLD has zero predicted drift. For the relaxation model use
        # the same error limit on drift left unexplained, and publish raw drift.
        residual_drift = []
        for history, durations in hold_matches.items():
            full = [("." * (steps.shape[0] - len(history) - n) + history + "." * n) for n in durations]
            residuals = predict(p, _encode(full)) - list(durations.values())
            residual_drift.append(float(np.ptp(residuals)))
        limits["hold_drift_error_max"] = limits.pop("hold_drift_max")
        metrics["hold_drift_error_max"] = max(residual_drift)
        # Re-fit without each training history, including its spatial repeats.
        # The six unseen histories play no role here or in model selection.
        loo_errors = []
        for i, value in enumerate(y):
            keep = np.arange(len(y)) != i
            fitted = _solve(initial, steps[:, keep], y[keep], predict, lower, upper)
            loo_errors.append(abs(float(predict(fitted, steps[:, i:i+1])[0]) - value))
        extra.update(training_loo_mae=float(np.mean(loo_errors)), training_loo_max=float(max(loo_errors)))
    model["validated"] = all(metrics[k] <= limit for k, limit in limits.items())
    return model, {**metrics, **extra, "limits_reference_fraction": limits,
                   "train_unique": len(train), "heldout_unique": len(test), "jacobian_condition": cond,
                   "heldout_predictions": dict(zip(test, map(float, predicted))),
                   "matched_terminal_hold_endpoints": hold_matches,
                   "training_rmse": float(np.sqrt(np.mean((predict(p, steps) - y) ** 2)))}
