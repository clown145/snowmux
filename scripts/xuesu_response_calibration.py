"""Read the frozen XPL1 CALIBRATE chart and fit a camera-scale pixel-response model."""

import argparse
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import cv2
import numpy as np

from xuesu_response_model import fit_response


ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 300, 400
MARKERS = np.float32([[16, 16], [283, 16], [283, 383], [16, 383]])


def chart_layout():
    # Import the very same geometry, split and per-step sequencer as the firmware.
    compiler = shutil.which("g++") or shutil.which("clang++")
    bundled = ROOT / ".pio/xuesu-host/w64devkit/bin/g++.exe"
    if not compiler and bundled.is_file():
        compiler = str(bundled)
    if not compiler:
        raise ValueError("a C++17 host compiler (g++ or clang++) is required to read the chart specification")
    probe = r'''
#include "XuesuResponseChart.h"
#include <cstdio>
namespace c = freeink::xuesuResponseChart;
int main() {
  static_assert(std::string_view(c::kChartId) == "response_v2", "analyzer expects the v2 optical layout");
  for (unsigned i=0; i<c::kPatchCount; ++i) {
    std::printf("%d %d %d %d %d %d %d %d ", c::cellX(i), c::cellY(i),
      int(c::kSampleOffsetX), int(c::kSampleWidth), int(c::kSampleHeight),
      int(c::kWhiteOffsetX), int(c::kReferenceWidth), int(c::heldOut(i)));
    for (unsigned s=0; s<c::kStepCount; ++s) std::putchar(c::actionAt(i,s));
    std::putchar('\n');
  }
}'''
    with tempfile.TemporaryDirectory(prefix="xuesu-chart-") as directory:
        src, exe = Path(directory) / "layout.cpp", Path(directory) / "layout.exe"
        src.write_text(probe, encoding="utf-8")
        env = dict(os.environ, PATH=str(Path(compiler).parent) + os.pathsep + os.environ.get("PATH", ""))
        subprocess.run([compiler, "-std=c++17", "-I", str(ROOT / "src/bringup"), str(src), "-o", str(exe)],
                       check=True, env=env)
        lines = subprocess.check_output([str(exe)], text=True, env=env).splitlines()
    out = []
    for line in lines:
        *dims, actions = line.split()
        x, y, off, w, h, woff, rw, held = map(int, dims)
        out.append(dict(sample=(x+off, y, w, h), black=(x, y, rw, h), white_ref=(x+woff, y, rw, h),
                        held_out=bool(held), actions=actions))
    return out


def _warp(gray, corners):
    # Sample at 2x native resolution with centers aligned to panel pixel centers.
    h = cv2.getPerspectiveTransform(np.float32(corners), MARKERS * 2)
    return cv2.warpPerspective(gray, h, (2*WIDTH, 2*HEIGHT), flags=cv2.INTER_LINEAR)


def _interior(rect, box):
    x, y, w, h = box
    dx, dy = max(1, w // 4), max(1, h // 4)
    return rect[(y+dy)*2:(y+h-dy)*2, (x+dx)*2:(x+w-dx)*2]


def _roi(rect, x, y):
    return float(np.median(rect[2*y-2:2*y+3, 2*x-2:2*x+3]))


def _orientation(rect):
    # The extra black tag beside the canonical top-left locator distinguishes all
    # eight rotations/reflections. An independent check uses black/white ring bands.
    tag = _roi(rect, 35, 16)
    adjacent = [_roi(rect, x, y) for x, y in ((35, 24), (35, 8), (44, 16))]
    rings = []
    for x, y in MARKERS.astype(int):
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            rings.append(_roi(rect, x+6*dx, y+6*dy) - _roi(rect, x, y))
    return min(float(np.median(adjacent)) - tag, float(np.median(rings)))


def _finder_candidates(gray):
    scale = min(1.0, 1600.0 / max(gray.shape))
    reduced = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    contours, links = cv2.findContours(cv2.adaptiveThreshold(reduced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                                             cv2.THRESH_BINARY_INV, 63, 6),
                                       cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    if links is None:
        return []
    links = links[0]
    # A dust spot can be the first hole in the outer band. The white ring
    # and the dark core each occupy the largest child of their parent.
    areas = [cv2.contourArea(contour) for contour in contours]
    largest_child = {}
    for index, parent in enumerate(links[:, 3]):
        if parent >= 0 and (parent not in largest_child or areas[index] > areas[largest_child[parent]]):
            largest_child[parent] = index
    candidates = []
    for i, outer in enumerate(contours):
        middle = largest_child.get(i)
        inner = largest_child.get(middle)
        if inner is None:
            continue
        area = areas[i]
        if not 60 < area < reduced.size * 0.025:
            continue
        ratio_mid = areas[middle] / area
        ratio_in = areas[inner] / area
        if not (0.30 < ratio_mid < 0.76 and 0.08 < ratio_in < 0.33):
            continue
        poly = cv2.approxPolyDP(outer, cv2.arcLength(outer, True) * 0.045, True)
        if len(poly) != 4 or not cv2.isContourConvex(poly):
            continue
        # Diagonal intersection remains the center under projective distortion.
        pts = np.c_[poly[:, 0, :], np.ones(4)]
        intersect = np.cross(np.cross(pts[0], pts[2]), np.cross(pts[1], pts[3]))
        if abs(intersect[2]) > 1e-8:
            score = abs(ratio_mid - 25/49) + abs(ratio_in - 9/49)
            candidates.append((score, intersect[:2] / intersect[2] / scale, area))
    return sorted(candidates, key=lambda c: c[0])[:10]


def rectify(gray, corners=None):
    if corners is not None:
        if len(corners) != 4 or not cv2.isContourConvex(np.float32(corners)):
            raise ValueError("give four finder centers clockwise from the orientation tag")
        best = _warp(gray, corners)
        if _orientation(best) < 18:
            raise ValueError("locator rings or orientation tag do not match this chart")
        return best, corners
    candidates = _finder_candidates(gray)
    viable = []
    for group in itertools.combinations(candidates, 4):
        areas = [c[2] for c in group]
        if max(areas) > 5 * min(areas):
            continue
        pts = np.float32([c[1] for c in group])
        center = np.mean(pts, axis=0)
        pts = pts[np.argsort(np.arctan2(pts[:, 1] - center[1], pts[:, 0] - center[0]))]
        coverage = cv2.contourArea(pts) / gray.size
        if coverage > 0.045 and cv2.isContourConvex(pts):
            viable.append((coverage, pts))
    best_score = -1
    best_corners = None
    for _, points in sorted(viable, key=lambda v: -v[0])[:6]:
        for ring in (points, points[::-1]):
            for i in range(4):
                arranged = np.roll(ring, i, axis=0)
                score = _orientation(_warp(gray, arranged))
                if score > best_score:
                    best_corners, best_score = arranged, score
    if best_score < 18:
        raise ValueError("four finder centers not detected; specify --corners TL TR BR BL relative to the extra tag")
    return _warp(gray, best_corners), best_corners.tolist()


def sample_chart(image, layout, corners=None):
    rect, corners = rectify(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), corners)
    # V1 used the same finders, orientation tag and geometry, with different histories.
    # The second black square was added together with the v2 firmware sequences.
    reference = _roi(rect, 35, 16)
    mark = _roi(rect, 51, 16)
    surrounding = [_roi(rect, x, y) for x, y in ((44, 16), (60, 16), (51, 8), (51, 24))]
    span = float(np.median(surrounding)) - reference
    if span < 25 or min(surrounding) - mark < .50*span or abs(mark-reference) > .35*span:
        raise ValueError("response_v2 optical identifier missing or unreadable; capture the new chart")
    last_tick = _roi(rect, 21+13*19+3, 360)
    near_tick = _roi(rect, 21+13*19+3, 370)
    if near_tick - last_tick < 8:
        raise ValueError("final step marker is missing or too faint; photograph the completed chart")
    # Color coordinates here are camera JPEG code values, not calibrated reflectance.
    # Use one dark and one white reference adjacent to every sample.
    patches = []
    for index, entry in enumerate(layout):
        sample, black, white = [_interior(rect, entry[key]) for key in ("sample", "black", "white_ref")]
        dark, light, value = (float(np.median(v)) for v in (black, white, sample))
        span = light - dark
        if span < 28 or np.mean(white >= 254) > .25 or np.mean(black <= 1) > .25:
            raise ValueError(f"patch {index}: clipped or low-contrast local references; retake in diffuse light")
        if any(np.percentile(v, 90) - np.percentile(v, 10) > max(12, span*.22) for v in (black, white)):
            raise ValueError(f"patch {index}: uneven reference or misregistration")
        if np.mean(sample >= 254) > .25 or np.mean(sample <= 1) > .25:
            raise ValueError(f"patch {index}: clipped sample; retake in diffuse light")
        # The dark reference receives five early B6 drives followed by 15 HOLDs.
        # A sample driven more recently or more strongly can finish darker.
        whiteness = (value - dark) / span
        patches.append(dict(index=index, actions=entry["actions"], held_out=entry["held_out"],
                            black_code=dark, white_code=light, sample_code=value, white=whiteness))
    quality = {
        "final_tick_contrast_codes": near_tick - last_tick,
        "minimum_local_reference_span_codes": min(p["white_code"] - p["black_code"] for p in patches),
        "samples_below_local_black": sum(p["white"] < 0 for p in patches),
        "samples_above_local_white": sum(p["white"] > 1 for p in patches),
    }
    return {"chart": "response_v2", "corner_centers": corners, "capture_quality": quality, "patches": patches}


def analyze(image, layout, corners=None):
    chart = sample_chart(image, layout, corners)
    chart["model"], chart["validation"] = fit_response(chart["patches"])
    return chart


def analyze_video(path, layout, corners=None):
    """Read two matching completed endpoints near the end, after the tick sequence."""
    cap = cv2.VideoCapture(str(path))
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if not cap.isOpened() or not 0 < fps <= 1000 or count < 2:
            raise ValueError("cannot read video timing or frame count; supply a still of the final chart")
        last = None
        # Up to six seconds of sparse end samples, independent of video resolution.
        spacing = max(1, round(fps * .35))
        for index in range(count-1, max(-1, count-1-18*spacing), -spacing):
            cap.set(cv2.CAP_PROP_POS_FRAMES, index)
            ok, frame = cap.read()
            if not ok:
                continue
            try:
                chart = sample_chart(frame, layout, corners)
            except ValueError:
                continue
            if last is not None:
                previous, previous_index = last
                delta = np.abs([a["white"] - b["white"] for a, b in zip(chart["patches"], previous["patches"])])
                if np.max(delta) <= .05:
                    previous["model"], previous["validation"] = fit_response(previous["patches"])
                    previous["video"] = {"endpoint_frames": [index, previous_index], "source_fps": fps,
                                         "endpoint_max_difference": float(np.max(delta))}
                    return previous
            last = chart, index
        raise ValueError("no stable completed chart in video tail; hold the camera on the final chart for a second")
    finally:
        cap.release()


def point_pair(value):
    try:
        x, y = map(float, value.split(","))
    except ValueError as err:
        raise argparse.ArgumentTypeError("expected image pixel coordinates x,y") from err
    return x, y


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="finished chart photo or video ending on it, all four finders visible")
    parser.add_argument("--corners", type=point_pair, nargs=4, metavar=("TL", "TR", "BR", "BL"),
                        help="optional finder CENTER coordinates x,y; TL is next to the separate square tag")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.resolve() == args.capture.resolve():
        parser.error("capture and report must be different files")
    try:
        layout = chart_layout()
        if args.capture.suffix.lower() in {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}:
            report = analyze_video(args.capture, layout, args.corners)
            with args.capture.open("rb") as stream:
                digest = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024*1024), b""):
                    digest.update(chunk)
            report["video_sha256"] = digest.hexdigest()
        else:
            data = args.capture.read_bytes()
            image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError("capture is not a supported photo")
            report = analyze(image, layout, args.corners)
            report["photo_sha256"] = hashlib.sha256(data).hexdigest()
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8")
    except (OSError, ValueError, cv2.error, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    print(f"Model validation={'pass' if report['model']['validated'] else 'fail'}; "
          f"holdout mean absolute error={report['validation']['heldout_mae']:.3f} of local reference span.")


if __name__ == "__main__":
    main()
