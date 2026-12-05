#!/usr/bin/env python3
"""Offline clips and bounded serial experiments for the opt-in Xuesu pulse lab.

XPLCLP1 format (all integers little endian): header <8sHHIIIIII>, header CRC32
<I>, UTF-8 JSON metadata, then count records <sequence:u32, payload_crc32:u32>
followed by 15000 payload bytes. Header fields: magic, width, height, fps numerator,
fps denominator, count, bytes/frame, metadata length, flags (must be zero).
Header CRC covers the packed header followed by metadata. CRC is IEEE CRC32,
matching zlib.crc32. Pixels are native 400x300, row-major, MSB first, 1=white.

An ACK means the firmware accepted a target, NOT that pixels are optically settled.
Only a single frame is in flight; missed presentation slots are skipped. This tool
does not flash firmware, choose a winning profile, or download video material.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Callable, Iterable
import zlib

WIDTH, HEIGHT = 400, 300
FRAME_BYTES = WIDTH * HEIGHT // 8
MAGIC = b"XPLCLP1\0"
HEADER = struct.Struct("<8sHHIIIIII")
U32 = struct.Struct("<I")
RECORD = struct.Struct("<II")
MAX_SECONDS = 30
MAX_FRAMES = 60 * MAX_SECONDS
MAX_METADATA = 8192
MAX_LINE = 16384
METRIC_FIELDS = (
    "phase", "drives", "pending_pixels", "submitted_generation", "driven_generation",
    "settled_generation", "last_transfer_us", "last_busy_us", "elapsed_ms",
    "remaining_frames", "first_drive_us", "settled_us", "active", "error",
)


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def checked_fps(value: str | int | Fraction) -> Fraction:
    fps = Fraction(value)
    if not 1 <= fps <= 60 or fps.numerator > 1_000_000 or fps.denominator > 1_000_000:
        raise ValueError("fps must be between 1 and 60, with bounded numerator/denominator")
    return fps


def checked_seconds(seconds: float) -> float:
    if not math.isfinite(seconds) or not 0 < seconds <= MAX_SECONDS:
        raise ValueError("duration must be greater than zero and at most 30 seconds")
    return seconds


class Clip:
    """Validate the entire clip before any device is opened; retain only its index."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        with self.path.open("rb") as stream:
            packed = stream.read(HEADER.size)
            if len(packed) != HEADER.size:
                raise ValueError("truncated clip header")
            magic, width, height, num, den, count, size, meta_len, flags = HEADER.unpack(packed)
            if (magic, width, height, size, flags) != (MAGIC, WIDTH, HEIGHT, FRAME_BYTES, 0):
                raise ValueError("unsupported clip format or pixel geometry")
            if not den or not 1 <= count <= MAX_FRAMES or meta_len > MAX_METADATA:
                raise ValueError("invalid clip bounds")
            self.fps = checked_fps(Fraction(num, den))
            self.count = count
            if count / float(self.fps) > MAX_SECONDS:
                raise ValueError("clip exceeds 30 seconds")
            checksum = stream.read(U32.size)
            meta = stream.read(meta_len)
            if len(checksum) != 4 or len(meta) != meta_len or crc32(packed + meta) != U32.unpack(checksum)[0]:
                raise ValueError("clip header/metadata CRC mismatch")
            self.metadata = json.loads(meta)
            if not isinstance(self.metadata, dict):
                raise ValueError("clip metadata must be an object")
            self.offset = stream.tell()
            for seq in range(count):
                self._read_record(stream, seq)
            if stream.read(1):
                raise ValueError("unexpected trailing clip data")
        digest = hashlib.sha256()
        with self.path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        self.sha256 = digest.hexdigest()

    @staticmethod
    def _read_record(stream, seq: int) -> bytes:
        record = stream.read(RECORD.size)
        payload = stream.read(FRAME_BYTES)
        if len(record) != RECORD.size or len(payload) != FRAME_BYTES:
            raise ValueError(f"truncated clip frame {seq}")
        actual, checksum = RECORD.unpack(record)
        if actual != seq or crc32(payload) != checksum:
            raise ValueError(f"clip frame sequence/CRC mismatch at {seq}")
        return payload

    def frame(self, index: int) -> bytes:
        if not 0 <= index < self.count:
            raise IndexError(index)
        with self.path.open("rb") as stream:
            stream.seek(self.offset + index * (FRAME_BYTES + RECORD.size))
            return self._read_record(stream, index)

    def description(self) -> dict:
        return {"path": str(self.path.resolve()), "sha256": self.sha256,
                "width": WIDTH, "height": HEIGHT, "fps": str(self.fps),
                "frames": self.count, "duration_s": self.count / float(self.fps),
                "pixel_format": "1bpp row-major MSB-first white=1", "metadata": self.metadata}


def write_clip(path: Path, frames: Iterable[bytes], count: int, fps: Fraction, metadata: dict) -> None:
    fps = checked_fps(fps)
    if not 1 <= count <= MAX_FRAMES:
        raise ValueError("invalid frame count")
    meta = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(meta) > MAX_METADATA:
        raise ValueError("metadata too long")
    packed = HEADER.pack(MAGIC, WIDTH, HEIGHT, fps.numerator, fps.denominator,
                         count, FRAME_BYTES, len(meta), 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents accidentally replacing a clip used by an earlier experiment.
    with path.open("xb") as stream:
        try:
            stream.write(packed + U32.pack(crc32(packed + meta)) + meta)
            actual = 0
            for actual, frame in enumerate(frames, 1):
                if actual > count or len(frame) != FRAME_BYTES:
                    raise ValueError("frame count/size differs from clip header")
                stream.write(RECORD.pack(actual - 1, crc32(frame)) + frame)
            if actual != count:
                raise ValueError(f"expected {count} frames, received {actual}")
        except BaseException:
            stream.close()
            path.unlink(missing_ok=True)
            raise


def pixel(frame: bytes | bytearray, x: int, y: int) -> int:
    return (frame[y * (WIDTH // 8) + x // 8] >> (7 - (x & 7))) & 1


def rect(frame: bytearray, x: int, y: int, width: int, height: int, white: bool = False) -> None:
    for yy in range(max(0, y), min(HEIGHT, y + height)):
        for xx in range(max(0, x), min(WIDTH, x + width)):
            index, mask = yy * (WIDTH // 8) + xx // 8, 0x80 >> (xx & 7)
            if white:
                frame[index] |= mask
            else:
                frame[index] &= ~mask


# Original compact 3x5 diagnostic lettering; no external fonts needed.
FONT = {
    "A": (2, 5, 7, 5, 5), "B": (6, 5, 6, 5, 6), "C": (3, 4, 4, 4, 3),
    "D": (6, 5, 5, 5, 6), "E": (7, 4, 6, 4, 7), "F": (7, 4, 6, 4, 4),
    "G": (3, 4, 5, 5, 3), "H": (5, 5, 7, 5, 5), "I": (7, 2, 2, 2, 7),
    "J": (1, 1, 1, 5, 2), "K": (5, 5, 6, 5, 5), "L": (4, 4, 4, 4, 7),
    "M": (5, 7, 7, 5, 5), "N": (5, 7, 7, 7, 5), "O": (2, 5, 5, 5, 2),
    "P": (6, 5, 6, 4, 4), "Q": (2, 5, 5, 3, 1), "R": (6, 5, 6, 5, 5),
    "S": (3, 4, 2, 1, 6), "T": (7, 2, 2, 2, 2), "U": (5, 5, 5, 5, 7),
    "V": (5, 5, 5, 5, 2), "W": (5, 5, 7, 7, 5), "X": (5, 5, 2, 5, 5),
    "Y": (5, 5, 2, 2, 2), "Z": (7, 1, 2, 4, 7),
    "0": (7, 5, 5, 5, 7), "1": (2, 6, 2, 2, 7), "2": (6, 1, 2, 4, 7),
    "3": (6, 1, 2, 1, 6), "4": (5, 5, 7, 1, 1), "5": (7, 4, 6, 1, 6),
    "6": (3, 4, 6, 5, 2), "7": (7, 1, 2, 2, 2), "8": (2, 5, 2, 5, 2),
    "9": (2, 5, 3, 1, 6), "-": (0, 0, 7, 0, 0), " ": (0, 0, 0, 0, 0),
}


def text(frame: bytearray, x: int, y: int, value: str, scale: int = 1) -> None:
    for char in value.upper():
        for row, bits in enumerate(FONT.get(char, FONT[" "])):
            for col in range(3):
                if bits & (4 >> col):
                    rect(frame, x + col * scale, y + row * scale, scale, scale)
        x += 4 * scale


def corner_marks(frame: bytearray) -> None:
    # Unequal shapes and labels distinguish all rotations and mirror images.
    for x, y, size, label in ((0, 0, 4, "TL"), (384, 0, 8, "TR"),
                               (0, 284, 12, "BL"), (384, 284, 16, "BR")):
        rect(frame, x, y, size, size)
        text(frame, 20 if x == 0 else 366, 2 if y == 0 else 290, label)


def pattern_frame(kind: str, index: int, fps: Fraction) -> bytes:
    elapsed = index / float(fps)
    if kind == "bw":
        return bytes([0xFF if int(elapsed) % 2 == 0 else 0]) * FRAME_BYTES
    frame = bytearray(b"\xff" * FRAME_BYTES)
    corner_marks(frame)
    if kind == "geometry":
        text(frame, 70, 115, "400 X 300 NATIVE", 3)
        rect(frame, 199, 20, 1, 260)
        rect(frame, 20, 149, 360, 1)
        return bytes(frame)
    # This region stays identical throughout motion clips for ghosting comparison.
    for row in range(5):
        text(frame, 24, 220 + 10 * row, "STATIC TEXT 0123456789 ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    if kind in ("motion", "mixed"):
        phase = int(elapsed * 70) % 632
        x = phase if phase <= 316 else 632 - phase
        rect(frame, 24 + x, 45, 36, 55)
        text(frame, 24, 30, "MOVING BLOCK", 2)
    if kind in ("stripes", "mixed"):
        shift = int(elapsed * 48) % 16
        for x in range(24, 376):
            if (x + shift) % 16 < 8:
                rect(frame, x, 130, 1, 38)
        text(frame, 24, 115, "MOVING STRIPES", 2)
    if kind == "mixed":
        rect(frame, 24, 184, 352, 20, bool(int(elapsed) % 2 == 0))
    return bytes(frame)


def pack_gray(gray: bytes, threshold: int = 128) -> bytes:
    if len(gray) != WIDTH * HEIGHT or not 0 <= threshold <= 255:
        raise ValueError("invalid grayscale frame or threshold")
    packed = bytearray(FRAME_BYTES)
    for index in range(FRAME_BYTES):
        value = 0
        for sample in gray[index * 8:index * 8 + 8]:
            value = (value << 1) | int(sample >= threshold)
        packed[index] = value
    return bytes(packed)


def ffmpeg_filter(fps: Fraction, layout: str, fit: str, rotation: str) -> str:
    width, height = (300, 400) if layout == "portrait" else (WIDTH, HEIGHT)
    mode = "increase" if fit == "crop" else "decrease"
    filters = [f"fps={fps.numerator}/{fps.denominator}",
               f"scale={width}:{height}:force_original_aspect_ratio={mode}:flags=lanczos"]
    filters.append(f"crop={width}:{height}" if fit == "crop" else
                   f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=white")
    filters.append("setsar=1")
    if layout == "portrait":
        filters.append("transpose=1" if rotation == "cw" else "transpose=2")
    filters.append("format=gray")
    return ",".join(filters)


def video_frames(source: Path, count: int, fps: Fraction, layout: str,
                 fit: str, rotation: str, threshold: int, start: float = 0):
    if not source.is_file():
        raise ValueError("video source must be an existing local file")
    executable = shutil.which("ffmpeg")
    if not executable:
        raise ValueError("ffmpeg was not found on PATH")
    command = [executable, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-protocol_whitelist", "file,pipe", "-ss", str(start), "-i", str(source.resolve()), "-an", "-sn",
               "-vf", ffmpeg_filter(fps, layout, fit, rotation), "-frames:v", str(count),
               "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
        try:
            assert process.stdout is not None
            for _ in range(count):
                gray = process.stdout.read(WIDTH * HEIGHT)
                if len(gray) != WIDTH * HEIGHT:
                    break
                yield pack_gray(gray, threshold)
            process.stdout.close()
            if process.wait(timeout=15):
                errors.seek(0)
                raise ValueError("ffmpeg failed: " + errors.read(4000).decode("utf-8", "replace"))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def save_preview(frame: bytes, path: Path) -> None:
    if path.suffix.lower() == ".png":
        try:
            from PIL import Image
        except ImportError as error:
            raise ValueError("PNG previews need Pillow; use a .pbm filename without it") from error
        Image.frombytes("1", (WIDTH, HEIGHT), frame).save(path)
    else:
        # Binary PBM has the opposite polarity: 1=black.
        path.write_bytes(f"P4\n{WIDTH} {HEIGHT}\n".encode("ascii") + bytes(x ^ 0xFF for x in frame))


class ProtocolError(RuntimeError):
    pass


class DeviceStopped(ProtocolError):
    def __init__(self, metrics: dict):
        self.metrics = metrics
        super().__init__(f"device stopped: {metrics.get('error', 'unknown')}")


class SerialTransport:
    def __init__(self, port: str, baud: int):
        try:
            import serial
        except ImportError as error:
            raise ValueError("serial streaming needs pyserial; offline commands and --mock do not") from error
        self.serial = serial.Serial(port=None, baudrate=baud, timeout=0.1, write_timeout=1)
        self.serial.dtr = False
        self.serial.rts = False
        self.serial.port = port
        self.serial.open()

    def write(self, data: bytes) -> None:
        if self.serial.write(data) != len(data):
            raise ProtocolError("short serial write")

    def readline(self) -> bytes:
        return self.serial.read_until(b"\n", MAX_LINE)

    def close(self) -> None:
        self.serial.close()


class MockTransport:
    """Protocol-only simulator. Its timings never represent a real panel."""

    def __init__(self):
        self.lines: list[bytes] = []
        self.commands: list[str] = []
        self.pending: tuple[int, int] | None = None
        self.started = False
        self.accepted = 0
        self.stopped = False
        self.budget_modes = ["legacy", "history"]
        self.budget_mode = "legacy"

    def _reply(self, value: str) -> None:
        self.lines.append((value + "\n").encode("ascii"))

    def metrics(self) -> dict:
        return {"phase": "mock", "drives": 0, "pending_pixels": 0,
                "submitted_generation": self.accepted, "driven_generation": 0,
                "settled_generation": 0, "last_transfer_us": 0, "last_busy_us": 0,
                "elapsed_ms": 0, "simulated": True, "budget_mode": self.budget_mode}

    def write(self, data: bytes) -> None:
        if self.pending is not None:
            seq, checksum = self.pending
            self.pending = None
            if len(data) != FRAME_BYTES or crc32(data) != checksum:
                self._reply("XPL1 ERROR invalid_frame")
                return
            self.accepted += 1
            self._reply(f"XPL1 ACK {seq} {checksum:08x} " + json.dumps(self.metrics()))
            return
        command = data.decode("ascii").strip()
        self.commands.append(command)
        parts = command.split()
        if command in ("PULSE_LAB", "XPL1 HELLO"):
            info = {"protocol": 1, "mock": True, "width": 400, "height": 300}
            if self.budget_modes is not None:
                info["budget_modes"] = self.budget_modes
            self._reply("XPL1 INFO " + json.dumps(info))
        elif parts[:2] == ["XPL1", "START"]:
            self.started = True
            self.accepted = 0
            self.budget_mode = parts[10] if len(parts) == 11 else "legacy"
            self._reply("XPL1 STARTED " + json.dumps({"mock": True, "budget_mode": self.budget_mode}))
        elif parts[:2] == ["XPL1", "FRAME"] and self.started:
            seq, size, checksum = int(parts[2]), int(parts[3]), int(parts[4], 16)
            if size != FRAME_BYTES:
                raise ProtocolError("mock frame size mismatch")
            self.pending = (seq, checksum)
            self._reply(f"XPL1 READY {seq}")
        elif command == "XPL1 STATUS":
            self._reply("XPL1 STATUS " + json.dumps(self.metrics()))
        elif command == "XPL1 STOP":
            self.started = False
            self.stopped = True
            self._reply("XPL1 STOPPED " + json.dumps(self.metrics()))
        elif command == "XPL1 EXIT":
            self._reply('XPL1 EXITED {}')
        else:
            self._reply("XPL1 ERROR unknown_command")

    def readline(self) -> bytes:
        return self.lines.pop(0) if self.lines else b""

    def close(self) -> None:
        pass


class Protocol:
    def __init__(self, transport, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.transport, self.clock, self.sleep = transport, clock, sleep
        self.events: list[dict] = []

    def send(self, command: str) -> None:
        self.transport.write((command + "\n").encode("ascii"))

    def wait(self, kind: str, timeout: float = 2.5) -> str:
        end = self.clock() + timeout
        partial = b""
        while self.clock() < end:
            chunk = self.transport.readline()
            if not chunk:
                self.sleep(0.005)
                continue
            partial += chunk
            if len(partial) > MAX_LINE:
                raise ProtocolError("device response too long")
            if not partial.endswith(b"\n"):
                continue
            line = partial.decode("utf-8", "replace").strip()
            partial = b""
            self.events.append({"host_monotonic_s": self.clock(), "line": line})
            if line.startswith("XPL1 ERROR"):
                raise ProtocolError(line)
            prefix = "XPL1 " + kind
            if line == prefix or line.startswith(prefix + " "):
                return line[len(prefix):].strip()
            if line.startswith("XPL1 STOPPED"):
                metrics = json.loads(line[len("XPL1 STOPPED"):].strip() or "{}")
                if not isinstance(metrics, dict):
                    raise ProtocolError("STOPPED payload is not an object")
                raise DeviceStopped(metrics)
        raise ProtocolError(f"timed out waiting for {kind}")

    def object(self, kind: str, timeout: float = 2.5) -> dict:
        obj = json.loads(self.wait(kind, timeout) or "{}")
        if not isinstance(obj, dict):
            raise ProtocolError(f"{kind} payload is not an object")
        return obj

    def frame(self, sequence: int, payload: bytes, timeout: float = 2.5) -> dict:
        if len(payload) != FRAME_BYTES or not 0 <= sequence <= 0xFFFFFFFF:
            raise ValueError("invalid frame size or sequence")
        checksum = crc32(payload)
        deadline = self.clock() + timeout
        self.send(f"XPL1 FRAME {sequence} {FRAME_BYTES} {checksum:08x}")
        if self.wait("READY", max(0, deadline - self.clock())) != str(sequence):
            raise ProtocolError("READY sequence mismatch")
        self.transport.write(payload)
        ack = self.wait("ACK", max(0, deadline - self.clock())).split(" ", 2)
        if len(ack) != 3 or int(ack[0]) != sequence or int(ack[1], 16) != checksum:
            raise ProtocolError("ACK sequence/CRC mismatch")
        metrics = json.loads(ack[2])
        if not isinstance(metrics, dict):
            raise ProtocolError("ACK metrics are not an object")
        return metrics


def validate_profile(profile: dict) -> dict:
    profile = dict(profile)
    profile.setdefault("budget_mode", "legacy")
    if profile["mode"] not in ("pulse", "stock-fast", "stock-full"):
        raise ValueError("unknown profile mode")
    for key, lower, upper in (("active_frames", 1, 8), ("black_budget", 1, 31),
                              ("white_budget", 1, 31), ("hold_power", 0, 1)):
        if not isinstance(profile[key], int) or not lower <= profile[key] <= upper:
            raise ValueError(f"{key} must be between {lower} and {upper}")
    if profile["scan_hz"] not in (50, 65, 100, 200):
        raise ValueError("scan_hz must be one of 50, 65, 100, 200")
    if profile["budget_mode"] not in ("legacy", "history"):
        raise ValueError("budget_mode must be legacy or history")
    if profile["budget_mode"] == "history":
        if profile["mode"] != "pulse":
            raise ValueError("history budget mode requires pulse mode")
        if profile["black_budget"] != profile["white_budget"]:
            raise ValueError("history budget mode requires equal black and white budgets")
    return profile


def require_budget_support(info: dict, profile: dict) -> None:
    """Old firmware has no capability field and remains usable in legacy mode."""
    supported = info.get("budget_modes")
    if profile["budget_mode"] == "history" and (not isinstance(supported, list) or "history" not in supported):
        raise ProtocolError("device does not advertise history budget mode support")


def verify_budget_reply(reply: dict, profile: dict) -> None:
    # A legacy firmware reply may omit the field; history must be explicitly confirmed.
    if reply.get("budget_mode", "legacy") != profile["budget_mode"]:
        raise ProtocolError("device budget_mode does not match the requested profile")


def run_session(clip: Clip, protocol: Protocol, profile: dict, seconds: float = 10,
                already_open: bool = False, settle_seconds: float = 0.5) -> dict:
    """All cleanup paths try STOP. Caller always persists the returned report."""
    profile = validate_profile(profile)
    checked_seconds(seconds)
    if seconds < 1:
        raise ValueError("device session duration must be at least 1 second")
    if not 0 <= settle_seconds < seconds:
        raise ValueError("settle reserve must be nonnegative and shorter than session duration")
    duration_ms = max(1, int(seconds * 1000))
    report = {"schema": 1, "created_utc": datetime.now(timezone.utc).isoformat(),
              "host_clock": "time.monotonic seconds; UTC wall time only labels the run",
              "clip": clip.description(), "profile": profile, "duration_limit_ms": duration_ms,
              "ack_semantics": "CRC-checked target accepted; not physical or optical completion",
              "mock": isinstance(protocol.transport, MockTransport), "rows": [], "statuses": [],
              "visual_review": {"first_visible_ms": None, "settled_ms": None, "contrast_1_to_5": None,
                                "ghosting_1_to_5": None, "motion_1_to_5": None, "notes": "",
                                "reviewer": "", "best_profile": None},
              "stop_confirmed": False, "error": None, "skipped_clip_frames": 0}
    start = None
    try:
        protocol.send("XPL1 HELLO" if already_open else "PULSE_LAB")
        report["device_info"] = protocol.object("INFO", 5)
        require_budget_support(report["device_info"], profile)
        values = " ".join(str(profile[key]) for key in
                          ("mode", "active_frames", "black_budget", "white_budget", "scan_hz", "hold_power"))
        baseline_start = protocol.clock()
        # Preserve the old nine-token command for legacy. History appends its SPI
        # placeholder because this streaming CLI intentionally uses the original 4 MHz.
        suffix = " 4000000 history" if profile["budget_mode"] == "history" else ""
        protocol.send(f"XPL1 START {values} {duration_ms}{suffix}")
        report["start_reply"] = protocol.object("STARTED", 8)
        verify_budget_reply(report["start_reply"], profile)
        report["baseline_handshake_s"] = protocol.clock() - baseline_start
        start = protocol.clock()
        report["session_start_monotonic_s"] = start
        end = start + seconds
        stream_end = end - settle_seconds
        previous_index = -1
        sequence = 0
        while protocol.clock() < stream_end:
            now = protocol.clock()
            index = int((now - start) * float(clip.fps))
            if index >= clip.count:
                break
            if index <= previous_index:
                due = start + (previous_index + 1) / float(clip.fps)
                protocol.sleep(max(0, min(due, stream_end) - now))
                continue
            skipped = index - previous_index - 1
            report["skipped_clip_frames"] += skipped
            payload = clip.frame(index)
            sent = protocol.clock()
            remaining = end - sent
            if remaining <= 0.05:
                break
            metrics = protocol.frame(sequence, payload, min(2.5, remaining))
            acknowledged = protocol.clock()
            row = {"sequence": sequence, "clip_frame": index, "clip_pts_s": index / float(clip.fps),
                   "host_sent_monotonic_s": sent, "host_ack_monotonic_s": acknowledged,
                   "host_elapsed_s": sent - start, "ack_latency_ms": (acknowledged - sent) * 1000,
                   "skipped_before": skipped, "crc32": f"{crc32(payload):08x}", "device": metrics}
            report["rows"].append(row)
            previous_index = index
            sequence += 1
        # Status has generation counters; no inference about optical settling is made here.
        while protocol.clock() < end - 0.1:
            protocol.send("XPL1 STATUS")
            status = protocol.object("STATUS", min(0.5, end - protocol.clock()))
            report["statuses"].append({"host_monotonic_s": protocol.clock(), "device": status})
            if status.get("pending_pixels") == 0:
                break
            protocol.sleep(min(0.1, max(0, end - protocol.clock() - 0.1)))
    except KeyboardInterrupt:
        report["error"] = "interrupted by user"
    except DeviceStopped as error:
        report["device_stop"] = error.metrics
        # The requested device watchdog is a normal bounded-session end. Preserve
        # its metrics, including any unsettled pixels, without declaring a visual pass.
        if error.metrics.get("error") != "session_limit":
            report["error"] = f"DeviceStopped: {error}"
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
    finally:
        # If a binary write was interrupted, the device may need its 2 s receive timeout
        # before it can parse STOP. The device's own session watchdog remains authoritative.
        for attempt in range(2):
            try:
                protocol.send("XPL1 STOP")
                report["stop_reply"] = protocol.object("STOPPED", 2.5)
                report["stop_confirmed"] = True
                break
            except (Exception, KeyboardInterrupt) as error:
                report["stop_error"] = f"{type(error).__name__}: {error}"
                if attempt == 0:
                    protocol.sleep(2.1)
        report["session_host_elapsed_s"] = None if start is None else protocol.clock() - start
        report["events"] = protocol.events
    return report


def save_report(report: dict, prefix: Path) -> None:
    prefix.parent.mkdir(parents=True, exist_ok=True)
    json_path, csv_path = Path(str(prefix) + ".json"), Path(str(prefix) + ".csv")
    if json_path.exists() or csv_path.exists():
        raise ValueError("report output exists; select a new --output prefix")
    with json_path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    fields = ["mode", "budget_mode", "active_frames", "black_budget", "white_budget", "scan_hz", "hold_power",
              "sequence", "clip_frame", "clip_pts_s", "host_sent_monotonic_s", "host_ack_monotonic_s",
              "host_elapsed_s", "ack_latency_ms", "skipped_before", "crc32", *METRIC_FIELDS, "device_json"]
    with csv_path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for sample in report["rows"]:
            row = {key: value for key, value in sample.items() if key != "device"}
            row.update(report["profile"])
            row.update({key: sample["device"].get(key) for key in METRIC_FIELDS})
            row["device_json"] = json.dumps(sample["device"], sort_keys=True)
            writer.writerow(row)


def sweep_profiles(profile: dict, specification: str | None) -> list[dict]:
    if not specification:
        return [validate_profile(profile)]
    if specification.count("=") != 1:
        raise ValueError("sweep accepts exactly one field=comma,separated,list")
    field, raw = specification.split("=")
    if field not in ("active_frames", "black_budget", "white_budget", "scan_hz", "hold_power"):
        raise ValueError("unsupported sweep field; mode changes need a separate experiment")
    values = [int(value) for value in raw.split(",")]
    if not 1 <= len(values) <= 8 or len(set(values)) != len(values):
        raise ValueError("sweep requires 1 to 8 distinct explicit values")
    return [validate_profile(dict(profile, **{field: value})) for value in values]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("pattern", "video"):
        child = sub.add_parser(command)
        child.add_argument("--output", type=Path, required=True)
        child.add_argument("--fps", default="15")
        child.add_argument("--seconds", type=float, default=10)
        if command == "pattern":
            child.add_argument("--kind", choices=("mixed", "bw", "motion", "stripes", "text", "geometry"), default="mixed")
        else:
            child.add_argument("source", type=Path)
            child.add_argument("--layout", choices=("native", "portrait"), default="portrait")
            child.add_argument("--fit", choices=("letterbox", "crop"), default="letterbox")
            child.add_argument("--rotation", choices=("cw", "ccw"), default="cw")
            child.add_argument("--threshold", type=int, default=128)
            child.add_argument("--start", type=float, default=0)
    inspect = sub.add_parser("inspect")
    inspect.add_argument("clip", type=Path)
    inspect.add_argument("--preview", type=Path)
    inspect.add_argument("--frame", type=int, default=0)
    stream = sub.add_parser("stream")
    stream.add_argument("clip", type=Path)
    destination = stream.add_mutually_exclusive_group(required=True)
    destination.add_argument("--port")
    destination.add_argument("--mock", action="store_true")
    stream.add_argument("--output", type=Path, required=True, help="new result filename prefix")
    stream.add_argument("--baud", type=int, default=921600)
    stream.add_argument("--seconds", type=float, default=10)
    stream.add_argument("--settle-seconds", type=float, default=0.5)
    stream.add_argument("--already-open", action="store_true", help="send HELLO instead of console PULSE_LAB")
    stream.add_argument("--mode", choices=("pulse", "stock-fast", "stock-full"), default="pulse")
    stream.add_argument("--budget-mode", choices=("legacy", "history"), default="legacy")
    stream.add_argument("--active-frames", type=int, default=1)
    stream.add_argument("--black-budget", type=int, default=8)
    stream.add_argument("--white-budget", type=int, default=8)
    stream.add_argument("--scan-hz", type=int, default=50)
    stream.add_argument("--hold-power", type=int, choices=(0, 1), default=1)
    stream.add_argument("--sweep", help="one explicit field=value,value list; asks before each physical run")
    stream.add_argument("--exit", action="store_true", help="leave experiment activity after all STOP commands")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command in ("pattern", "video"):
            fps = checked_fps(args.fps)
            count = max(1, math.floor(checked_seconds(args.seconds) * float(fps)))
            if args.command == "pattern":
                frames = (pattern_frame(args.kind, index, fps) for index in range(count))
                metadata = {"source": "original procedural pattern", "kind": args.kind,
                            "geometry": "native landscape; TL/TR/BL/BR marks except full-screen bw"}
            else:
                if not math.isfinite(args.start) or args.start < 0 or not 0 <= args.threshold <= 255:
                    raise ValueError("invalid start time or threshold")
                frames = video_frames(args.source, count, fps, args.layout, args.fit,
                                      args.rotation, args.threshold, args.start)
                metadata = {"source": str(args.source.resolve()), "layout": args.layout,
                            "fit": args.fit, "rotation": args.rotation, "threshold": args.threshold,
                            "source_start_s": args.start,
                            "mapping": "native identity" if args.layout == "native" else
                                       "native x=399-portrait_y,y=portrait_x" if args.rotation == "cw" else
                                       "native x=portrait_y,y=299-portrait_x",
                            "ffmpeg_filter": ffmpeg_filter(fps, args.layout, args.fit, args.rotation)}
            write_clip(args.output, frames, count, fps, metadata)
            print(json.dumps(Clip(args.output).description(), ensure_ascii=False, indent=2))
            return 0
        clip = Clip(args.clip)
        if args.command == "inspect":
            if args.preview:
                save_preview(clip.frame(args.frame), args.preview)
            print(json.dumps(clip.description(), ensure_ascii=False, indent=2))
            return 0
        profile = {key: getattr(args, key) for key in
                   ("mode", "budget_mode", "active_frames", "black_budget", "white_budget", "scan_hz", "hold_power")}
        profiles = sweep_profiles(profile, args.sweep)
        checked_seconds(args.seconds)
        if args.seconds < 1:
            raise ValueError("device session duration must be at least 1 second")
        if not 0 <= args.settle_seconds < args.seconds:
            raise ValueError("invalid settle reserve")
        if not 9600 <= args.baud <= 3_000_000:
            raise ValueError("invalid baud rate")
        prefixes = [args.output if len(profiles) == 1 else args.output.with_name(args.output.name + f"-{index:02d}")
                    for index in range(len(profiles))]
        for prefix in prefixes:
            if Path(str(prefix) + ".json").exists() or Path(str(prefix) + ".csv").exists():
                raise ValueError("report output exists; select a new --output prefix")
        transport = MockTransport() if args.mock else SerialTransport(args.port, args.baud)
        failed = False
        try:
            for index, selected in enumerate(profiles):
                if args.sweep and not args.mock:
                    print("Next profile:", json.dumps(selected, sort_keys=True))
                    if input("Observe previous result; type RUN to start this step (anything else ends): ").strip() != "RUN":
                        break
                protocol = Protocol(transport)
                report = run_session(clip, protocol, selected, args.seconds,
                                     args.already_open or index > 0, args.settle_seconds)
                save_report(report, prefixes[index])
                print(json.dumps({"output": str(prefixes[index]), "accepted_targets": len(report["rows"]),
                                  "skipped": report["skipped_clip_frames"], "mock": args.mock,
                                  "stop_confirmed": report["stop_confirmed"], "error": report["error"]}))
                if report["error"] or not report["stop_confirmed"]:
                    failed = True
                    break
            if args.exit:
                Protocol(transport).send("XPL1 EXIT")
        finally:
            transport.close()
        return 1 if failed else 0
    except (ValueError, OSError, ProtocolError, subprocess.SubprocessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
