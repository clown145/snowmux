#!/usr/bin/env python3
"""Preload a bounded XPL clip into S3 PSRAM, then time device-local playback.

Uploads finish before PLAY starts the session. Reports distinguish input slots,
physical drives and human optical observations. This tool does not flash firmware.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import struct
import sys
import zlib

import xuesu_pulse_lab as lab


def clip_identity(clip: lab.Clip) -> str:
    """CRC32 of the ordered little-endian per-frame CRC32 values, not a security hash."""
    checksum = 0
    for index in range(clip.count):
        checksum = zlib.crc32(struct.pack("<I", lab.crc32(clip.frame(index))), checksum)
    return f"{checksum & 0xffffffff:08x}"


def validate(clip: lab.Clip, profile: dict, settle_seconds: float) -> dict:
    profile = lab.validate_profile(profile)
    if profile["mode"] != "pulse":
        raise ValueError("preloaded playback supports pulse mode only")
    if profile.get("spi_hz", 4_000_000) not in (4_000_000, 8_000_000, 10_000_000):
        raise ValueError("spi_hz must be 4000000, 8000000 or 10000000")
    profile.setdefault("spi_hz", 4_000_000)
    if not 1 <= clip.count <= 300 or clip.count / clip.fps > 10:
        raise ValueError("preloaded clip must contain at most 300 frames and 10 seconds")
    if not math.isfinite(settle_seconds) or not 1 <= settle_seconds <= 10:
        raise ValueError("settle reserve must be between 1 and 10 seconds")
    return profile


def store_frame(protocol: lab.Protocol, sequence: int, payload: bytes) -> dict:
    checksum = lab.crc32(payload)
    protocol.send(f"XPL1 STORE {sequence} {lab.FRAME_BYTES} {checksum:08x}")
    if protocol.wait("READY") != str(sequence):
        raise lab.ProtocolError("STORE READY sequence mismatch")
    protocol.transport.write(payload)
    fields = protocol.wait("STORED").split(" ", 2)
    if len(fields) != 3 or int(fields[0]) != sequence or int(fields[1], 16) != checksum:
        raise lab.ProtocolError("STORED sequence/CRC mismatch")
    metrics = json.loads(fields[2])
    if not isinstance(metrics, dict):
        raise lab.ProtocolError("STORED metrics are not an object")
    return metrics


def verify_loaded(clip: lab.Clip, identity: str, info: dict) -> None:
    expected = {"clip_frames": clip.count, "clip_loaded_frames": clip.count,
                "clip_fps_num": clip.fps.numerator, "clip_fps_den": clip.fps.denominator,
                "clip_crc32": identity}
    for key, value in expected.items():
        if info.get(key) != value:
            raise lab.ProtocolError(f"preloaded clip mismatch: {key}: {info.get(key)!r} != {value!r}")


def completed(status: dict) -> bool:
    return (status.get("error") == "none" and status.get("active") is False
            and status.get("powered") is False and status.get("pending_pixels") == 0
            and status.get("remaining_frames") == 0 and status.get("playback_complete") is True)


def run(clip: lab.Clip, protocol: lab.Protocol, profile: dict, *, reuse_clip: bool = False,
        already_open: bool = False, settle_seconds: float = 3) -> dict:
    profile = validate(clip, profile, settle_seconds)
    identity = clip_identity(clip)
    duration_ms = max(1000, math.ceil((clip.count / float(clip.fps) + settle_seconds) * 1000))
    report = {"schema": 2, "kind": "device_local_preloaded_playback",
              "created_utc": datetime.now(timezone.utc).isoformat(),
              "clip": clip.description(), "clip_crc32": identity, "profile": profile,
              "duration_limit_ms": duration_ms, "reuse_clip": reuse_clip,
              "mock": isinstance(protocol.transport, lab.MockTransport), "uploads": [], "statuses": [],
              "telemetry_errors": [],
              "timing_semantics": "device session excludes preload and cold baseline; BUSY includes polling delay",
              "visual_review": {"reviewer": "", "notes": "", "contrast_1_to_5": None,
                                "ghosting_1_to_5": None, "motion_1_to_5": None},
              "stop_confirmed": False, "completed": False, "error": None}
    try:
        protocol.send("XPL1 HELLO" if already_open else "PULSE_LAB")
        report["device_info"] = protocol.object("INFO", 5)
        lab.require_budget_support(report["device_info"], profile)
        protocol.send("XPL1 STOP")
        report["preload_stop"] = protocol.object("STOPPED", 3)
        upload_started = protocol.clock()
        if not reuse_clip:
            protocol.send(f"XPL1 CLIP {clip.count} {clip.fps.numerator} {clip.fps.denominator}")
            report["allocation"] = protocol.object("CLIP_READY", 5)
            for sequence in range(clip.count):
                start = protocol.clock()
                metrics = store_frame(protocol, sequence, clip.frame(sequence))
                report["uploads"].append({"sequence": sequence, "upload_ms": (protocol.clock() - start) * 1000,
                                          "device": metrics})
        report["preload_host_s"] = protocol.clock() - upload_started
        protocol.send("XPL1 STATUS")
        report["loaded_status"] = protocol.object("STATUS")
        verify_loaded(clip, identity, report["loaded_status"])
        values = " ".join(str(profile[key]) for key in
                          ("mode", "active_frames", "black_budget", "white_budget", "scan_hz", "hold_power"))
        baseline_started = protocol.clock()
        suffix = " history" if profile["budget_mode"] == "history" else ""
        protocol.send(f"XPL1 PLAY {values} {duration_ms} {profile['spi_hz']}{suffix}")
        report["play_reply"] = protocol.object("PLAYING", 8)
        lab.verify_budget_reply(report["play_reply"], profile)
        report["baseline_handshake_s"] = protocol.clock() - baseline_started
        started = protocol.clock()
        deadline = started + duration_ms / 1000 + 3
        consecutive_telemetry_errors = 0
        while protocol.clock() < deadline:
            if not consecutive_telemetry_errors:
                protocol.sleep(min(0.25, max(0, deadline - protocol.clock())))
            remaining = deadline - protocol.clock()
            if remaining <= 0:
                report["error"] = "host deadline exceeded"
                break
            protocol.send("XPL1 STATUS")
            try:
                status = protocol.object("STATUS", min(3, remaining))
            except json.JSONDecodeError as error:
                # Background logs can split a telemetry line. Only this read-only
                # query is retried; control ACKs and the loaded identity stay strict.
                consecutive_telemetry_errors += 1
                report["telemetry_errors"].append({
                    "host_elapsed_s": protocol.clock() - started,
                    "error": f"{type(error).__name__}: {error}",
                    "consecutive": consecutive_telemetry_errors,
                })
                if consecutive_telemetry_errors >= 3:
                    raise lab.ProtocolError("three consecutive malformed playback telemetry responses") from error
                continue
            except lab.DeviceStopped as stopped:
                status = stopped.metrics
                report["stop_reply"] = status
                report["stop_confirmed"] = True
            consecutive_telemetry_errors = 0
            report["statuses"].append({"host_elapsed_s": protocol.clock() - started, "device": status})
            if not status.get("active", True):
                report["completed"] = completed(status)
                if not report["completed"]:
                    report["error"] = "playback stopped before natural completion: " + str(status.get("error"))
                break
        else:
            report["error"] = "host deadline exceeded"
        report["playback_host_s"] = protocol.clock() - started
    except KeyboardInterrupt:
        report["error"] = "interrupted by user"
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
    finally:
        # A partial binary upload requires quiet recovery before STOP can be parsed.
        for attempt in range(2):
            try:
                protocol.send("XPL1 STOP")
                report["stop_reply"] = protocol.object("STOPPED", 3)
                report["stop_confirmed"] = True
                break
            except (Exception, KeyboardInterrupt) as error:
                report["stop_error"] = f"{type(error).__name__}: {error}"
                if attempt == 0:
                    protocol.sleep(2.1)
        report["events"] = protocol.events
    return report


def save_report(report: dict, prefix: Path) -> None:
    json_path, csv_path = Path(str(prefix) + ".json"), Path(str(prefix) + ".csv")
    if json_path.exists() or csv_path.exists():
        raise ValueError("report output exists; select a new --output prefix")
    prefix.parent.mkdir(parents=True, exist_ok=True)
    with json_path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    fields = ["host_elapsed_s", "device_json"]
    with csv_path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in report["statuses"]:
            writer.writerow({"host_elapsed_s": row["host_elapsed_s"],
                             "device_json": json.dumps(row["device"], sort_keys=True)})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clip", type=Path)
    parser.add_argument("--port", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--already-open", action="store_true")
    parser.add_argument("--reuse-clip", action="store_true")
    parser.add_argument("--active-frames", type=int, default=6)
    parser.add_argument("--budget-mode", choices=("legacy", "history"), default="legacy")
    parser.add_argument("--black-budget", type=int, default=8)
    parser.add_argument("--white-budget", type=int, default=8)
    parser.add_argument("--scan-hz", type=int, default=50)
    parser.add_argument("--spi-hz", type=int, choices=(4_000_000, 8_000_000, 10_000_000), default=4_000_000)
    parser.add_argument("--settle-seconds", type=float, default=3)
    args = parser.parse_args(argv)
    try:
        clip = lab.Clip(args.clip)
        profile = dict(mode="pulse", hold_power=1, **{key: getattr(args, key) for key in
                       ("active_frames", "black_budget", "white_budget", "scan_hz", "spi_hz", "budget_mode")})
        validate(clip, profile, args.settle_seconds)
        if any(Path(str(args.output) + suffix).exists() for suffix in (".json", ".csv")):
            raise ValueError("report output exists; select a new --output prefix")
        transport = lab.SerialTransport(args.port, 921600)
        try:
            report = run(clip, lab.Protocol(transport), profile, reuse_clip=args.reuse_clip,
                         already_open=args.already_open, settle_seconds=args.settle_seconds)
            save_report(report, args.output)
            print(json.dumps({"output": str(args.output), "completed": report["completed"],
                              "stop_confirmed": report["stop_confirmed"], "error": report["error"],
                              "stop_reply": report.get("stop_reply")}, ensure_ascii=False))
        finally:
            transport.close()
        return 0 if report["completed"] and report["stop_confirmed"] and not report["error"] else 1
    except (ValueError, OSError, lab.ProtocolError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
