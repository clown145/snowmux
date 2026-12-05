"""Verify the real Flash-asset decoder, bounded failures, and source identity."""

import hashlib
import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import prepare_xuesu_pulse_clip as asset
from xuesu_pulse_lab import Clip, FRAME_BYTES, write_clip
from fractions import Fraction

SOURCE = ROOT / ".pio/badapple-10-20s-30fps.xpl"
if not SOURCE.exists():
    SOURCE = ROOT / ".pio/xuesu-pulse-lab/2026-11-25/badapple-10-20s-30fps.xpl"
VIDEO = SOURCE.with_name("badapple-source.mp4")
DECODER = ROOT / "src/bringup/XuesuPulseBuiltinClip.cpp"


def compile_and_run(program, include_dir, args=(), lab=True):
    compiler = os.environ.get("CXX") or shutil.which("c++")
    if not compiler:
        raise unittest.SkipTest("a host C++ compiler is required")
    with TemporaryDirectory(prefix="pulse-asset-codec-") as directory:
        source = Path(directory) / "check.cpp"
        executable = Path(directory) / "check.exe"
        source.write_text(program, encoding="utf-8")
        defines = ["-DFREEINK_DEVICE_XUESU_300=1", "-DCROSSMUX_XUESU_PULSE_LAB=1"] if lab else []
        # Old-clip unit tests exercise the short decoder without a local movie.
        if lab and not (Path(include_dir) / "XuesuPulseClipTail.generated.h").exists():
            Path(directory, "XuesuPulseClipTail.generated.h").write_text(
                "namespace freeink::xuesuPulseClip::tail {\n"
                "inline constexpr size_t decodedBytes=3000000;\n"
                "inline constexpr uint32_t rawCrc32=0, longClipCrc32=0;\n"
                "inline constexpr uint8_t packed[]={0,0};\n}\n", encoding="ascii")
        subprocess.run([compiler, "-std=c++20", "-Wall", "-Wextra", "-Werror", "-fno-exceptions",
                        *defines, "-I" + str(include_dir), "-I" + directory,
                        str(source), "-o", str(executable)], check=True)
        subprocess.run([str(executable), *map(str, args)], check=True)


def fixture_header(directory, raw_crc=0):
    (Path(directory) / "XuesuPulseBuiltinClip.generated.h").write_text(
        "#include <cstddef>\n#include <cstdint>\n"
        "namespace freeink::xuesuPulseClip::generated {\n"
        "inline constexpr size_t frameCount=100, decodedBytes=1500000;\n"
        f"inline constexpr uint32_t rawCrc32={raw_crc}u, clipCrc32=0;\n"
        "inline constexpr uint8_t packed[]={0,0};\n}\n", encoding="ascii")


class PulseBuiltinClipTests(unittest.TestCase):
    def test_real_codec_rejects_truncation_overflow_padding_and_wrong_size(self):
        with TemporaryDirectory(prefix="pulse-asset-fixture-") as directory:
            fixture_header(directory)
            compile_and_run(f'''
#include <array>
#include <cassert>
#include "{DECODER.as_posix()}"
using namespace freeink::xuesuPulseClip;
int main() {{
  std::array<uint8_t, 132> output;
  output.fill(0xa5);
  const uint8_t repeat[] = {{129, 0x7e}};
  assert(unpack(repeat, sizeof(repeat), output.data()+2, 128));
  for (size_t i=2; i<130; ++i) assert(output[i]==0x7e);
  assert(output[0]==0xa5 && output[1]==0xa5 && output[130]==0xa5 && output[131]==0xa5);
  const uint8_t pair[]={{255,0x23}};
  assert(unpack(pair, sizeof(pair), output.data()+2, 2));
  assert(output[2]==0x23 && output[3]==0x23);
  const uint8_t missingRepeat[]={{129}};
  const uint8_t missingLiteral[]={{2,0x11,0x22}};
  const uint8_t trailing[]={{0,0x11,0,0x22}};
  const uint8_t nop[]={{128}};
  assert(!unpack(missingRepeat, sizeof(missingRepeat), output.data()+2, 128));
  assert(!unpack(missingLiteral, sizeof(missingLiteral), output.data()+2, 3));
  assert(!unpack(repeat, sizeof(repeat), output.data()+2, 127));
  assert(!unpack(repeat, sizeof(repeat), output.data()+2, 129));
  assert(!unpack(trailing, sizeof(trailing), output.data()+2, 1));
  assert(!unpack(nop, sizeof(nop), output.data()+2, 0));
  assert(!unpack(nullptr, 1, output.data(), output.size()));
  assert(!unpack(repeat, sizeof(repeat), nullptr, 128));
  assert(!decode(nullptr, frameCount*frameBytes));
  assert(!decode(output.data(), frameCount*frameBytes-1));
  assert(!decode(output.data(), frameCount*frameBytes+1));
  const uint8_t text[]={{'1','2','3','4','5','6','7','8','9'}};
  assert(checksum(text,sizeof(text))==0xcbf43926u);
}}
''', directory)

    def test_encoded_boundaries_and_seeded_inputs_restore_exact_bytes_in_real_cpp(self):
        rng = random.Random(0x8276)
        cases = [b"", bytes(range(128)), bytes(range(256)), b"a"*2, b"a"*3, b"a"*129,
                 b"a"*255 + b"bc" + b"d"*257, bytes([0,255])*128]
        for size in (1, 2, 3, 127, 128, 129, 255, 256, 4096):
            cases.append(bytes(rng.randrange(256) for _ in range(size)))
            cases.append(bytes(rng.randrange(3) for _ in range(size)))
        with TemporaryDirectory(prefix="pulse-asset-cases-") as directory:
            fixture_header(directory)
            records = Path(directory) / "cases.bin"
            with records.open("wb") as stream:
                for raw in cases:
                    packed = asset.packbits_encode(raw)
                    self.assertEqual(asset.packbits_decode(packed, len(raw)), raw)
                    stream.write(struct.pack("<II", len(raw), len(packed)) + raw + packed)
            compile_and_run(f'''
#include <algorithm>
#include <cassert>
#include <fstream>
#include <vector>
#include "{DECODER.as_posix()}"
using namespace freeink::xuesuPulseClip;
int main(int argc, char** argv) {{
  assert(argc==2);
  std::ifstream input(argv[1], std::ios::binary);
  uint32_t sizes[2];
  while (input.read(reinterpret_cast<char*>(sizes),sizeof(sizes))) {{
    std::vector<uint8_t> raw(sizes[0]), packed(sizes[1]+1), out(sizes[0]+2,0xa5);
    input.read(reinterpret_cast<char*>(raw.data()),raw.size());
    input.read(reinterpret_cast<char*>(packed.data()),sizes[1]);
    assert(input);
    assert(unpack(packed.data(),sizes[1],out.data()+1,raw.size()));
    assert(std::equal(raw.begin(),raw.end(),out.begin()+1));
    assert(out.front()==0xa5 && out.back()==0xa5);
  }}
  assert(input.eof());
}}
''', directory, [records])

    def test_generator_rejects_a_valid_but_unrecognized_clip(self):
        with TemporaryDirectory(prefix="pulse-asset-source-") as directory:
            path = Path(directory) / "other.xpl"
            write_clip(path, [bytes(FRAME_BYTES)], 1, Fraction(10), {})
            with self.assertRaisesRegex(ValueError, "verified"):
                asset.prepare(path)

    @unittest.skipUnless(SOURCE.exists(), "local pinned media fixture is not present")
    def test_source_identity_survives_relocation_but_detects_changed_unselected_frame(self):
        clip = Clip(SOURCE)
        frames = [clip.frame(i) for i in range(clip.count)]
        with TemporaryDirectory(prefix="pulse-asset-relocation-") as directory:
            moved = Path(directory, "moved.xpl")
            write_clip(moved, frames, clip.count, clip.fps, {"source": "other/project/badapple.mp4"})
            self.assertNotEqual(Clip(moved).sha256, clip.sha256)
            self.assertEqual(asset.prepare(moved), asset.prepare(SOURCE))
            frames[1] = bytes([frames[1][0] ^ 1]) + frames[1][1:]
            wrong = Path(directory, "changed.xpl")
            write_clip(wrong, frames, clip.count, clip.fps, {})
            with self.assertRaisesRegex(ValueError, "verified"):
                asset.prepare(wrong)

    @unittest.skipUnless(SOURCE.exists(), "local pinned media fixture is not present")
    def test_full_builtin_clip_restores_source_selection_without_runtime_allocations(self):
        header, summary = asset.prepare(SOURCE)
        self.assertEqual(summary["packed_bytes"], 194034)
        self.assertEqual(summary["clip_crc32"], "894d27c2")
        clip = Clip(SOURCE)
        expected = b"".join(clip.frame(index) for index in range(0, clip.count, 3))
        with TemporaryDirectory(prefix="pulse-asset-full-") as directory:
            Path(directory, "XuesuPulseBuiltinClip.generated.h").write_text(header, encoding="ascii")
            raw_path = Path(directory) / "expected.bin"
            raw_path.write_bytes(expected)
            compile_and_run(f'''
#include <algorithm>
#include <cassert>
#include <cstdlib>
#include <fstream>
#include <new>
#include <vector>
bool forbidAllocation=false;
void* operator new(size_t bytes) {{ if(forbidAllocation) std::abort(); void* p=std::malloc(bytes?bytes:1); if(!p) std::abort(); return p; }}
void* operator new[](size_t bytes) {{ return ::operator new(bytes); }}
void operator delete(void* p) noexcept {{ std::free(p); }}
void operator delete[](void* p) noexcept {{ std::free(p); }}
void operator delete(void* p,size_t) noexcept {{ std::free(p); }}
void operator delete[](void* p,size_t) noexcept {{ std::free(p); }}
#include "{DECODER.as_posix()}"
using namespace freeink::xuesuPulseClip;
int main(int argc, char** argv) {{
  assert(argc==2);
  std::vector<uint8_t> raw(frameCount*frameBytes), output(raw.size()+2,0xa5);
  std::ifstream input(argv[1],std::ios::binary);
  input.read(reinterpret_cast<char*>(raw.data()),raw.size()); assert(input);
  forbidAllocation=true;
  const bool decoded=decode(output.data()+1,raw.size());
  forbidAllocation=false;
  assert(decoded && clipCrc32==0x894d27c2u);
  assert(std::equal(raw.begin(),raw.end(),output.begin()+1));
  assert(output.front()==0xa5 && output.back()==0xa5);
}}
''', directory, [raw_path])
            # A shape-valid asset with a wrong checksum must not be accepted.
            header_path = Path(directory) / "XuesuPulseBuiltinClip.generated.h"
            header_path.write_text(header.replace("rawCrc32 = 0xbba3fe1du", "rawCrc32 = 0u"), encoding="ascii")
            compile_and_run(f'''
#include <cassert>
#include <vector>
#include "{DECODER.as_posix()}"
int main() {{
  std::vector<uint8_t> output(1500000);
  assert(!freeink::xuesuPulseClip::decode(output.data(),output.size()));
}}
''', directory)

    @unittest.skipUnless(SOURCE.exists() and VIDEO.exists() and shutil.which("ffmpeg"),
                         "local pinned video fixtures and ffmpeg are required")
    def test_full_long_comparison_restores_all_300_contiguous_native_frames(self):
        with TemporaryDirectory(prefix="pulse-asset-long-") as directory:
            clip = Clip(SOURCE)
            tail, summary = asset.prepare_tail(VIDEO, clip)
            self.assertEqual(summary["tail_packed_bytes"], 257139)
            Path(directory, "XuesuPulseClipTail.generated.h").write_text(tail, encoding="ascii")
            prefix, _ = asset.prepare(SOURCE)
            Path(directory, "XuesuPulseBuiltinClip.generated.h").write_text(prefix, encoding="ascii")
            output = Path(directory, "decoded.bin")
            compile_and_run(f'''
#include <cassert>
#include <fstream>
#include <vector>
#include "{DECODER.as_posix()}"
using namespace freeink::xuesuPulseClip;
int main(int argc, char** argv) {{
  assert(argc==2 && longClipCrc32==0x911e4f84u);
  const size_t bytes = longFrameCount*frameBytes;
  std::vector<uint8_t> out(bytes+2, 0xa5);
  assert(!decodeLong(nullptr,bytes));
  assert(!decodeLong(out.data()+1,bytes-1) && !decodeLong(out.data()+1,bytes+1));
  assert(decodeLong(out.data()+1,bytes));
  assert(out.front()==0xa5 && out.back()==0xa5);
  std::ofstream file(argv[1],std::ios::binary);
  file.write(reinterpret_cast<const char*>(out.data()+1),bytes);
  assert(file.good());
}}
''', directory, [output])
            decoded = output.read_bytes()
            self.assertEqual(len(decoded), 300 * FRAME_BYTES)
            self.assertEqual(hashlib.sha256(decoded).hexdigest(), asset.LONG_RAW_SHA256)
            self.assertEqual(decoded[:100 * FRAME_BYTES], b"".join(clip.frame(i) for i in range(0, 300, 3)))

    def test_normal_build_does_not_require_generated_asset(self):
        with TemporaryDirectory(prefix="pulse-asset-normal-") as directory:
            compile_and_run(f'#include "{DECODER.as_posix()}"\nint main() {{}}\n', directory, lab=False)


if __name__ == "__main__":
    unittest.main()
