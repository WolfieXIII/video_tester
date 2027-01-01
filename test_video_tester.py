"""Unit tests for video_tester, media_info, and generate_example.

Covers input contracts, metadata inspection, mismatch flagging, safe packaging,
Unicode/markup handling, rollback on failed writes, existing-output protection,
and exact frame validation.
"""

from __future__ import annotations

import json
import re
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import generate_example
import media_info
import video_tester


# ---------------------------------------------------------------------------
# Pure-Python minimal MP4 & WebM synthetic builders for deterministic unit tests
# ---------------------------------------------------------------------------

def mp4_box(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), tag) + payload


def make_synthetic_mp4(
    width: int = 320,
    height: int = 180,
    fps_num: int = 24,
    fps_den: int = 1,
    frame_count: int = 24,
    codec: bytes = b"avc1",
    pasp: tuple[int, int] | None = None,
    color: tuple[int, int, int, bool] | None = None,
    vfr: bool = False,
    edit_offset: int = 0,
) -> bytes:
    """Build a structurally valid ISOBMFF MP4 header for container inspection tests."""
    timescale = fps_num
    if vfr and frame_count >= 4:
        stts_entries = [(frame_count // 2, fps_den), (frame_count - frame_count // 2, fps_den * 2)]
        total_ticks = sum(c * d for c, d in stts_entries)
    else:
        stts_entries = [(frame_count, fps_den)]
        total_ticks = frame_count * fps_den

    ftyp = mp4_box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2avc1mp41")
    # mvhd v0
    mvhd_body = bytearray(100)
    struct.pack_into(">II", mvhd_body, 12, timescale, total_ticks)
    mvhd = mp4_box(b"mvhd", bytes(mvhd_body))

    # tkhd v0
    tkhd_body = bytearray(84)
    struct.pack_into(">I", tkhd_body, 12, 1)  # track id
    struct.pack_into(">I", tkhd_body, 20, total_ticks)
    struct.pack_into(">II", tkhd_body, 76, width << 16, height << 16)
    tkhd = mp4_box(b"tkhd", bytes(tkhd_body))

    edts = b""
    if edit_offset:
        elst_body = struct.pack(">II", 0, 1) + struct.pack(">Iii", total_ticks, edit_offset, 1 << 16)
        edts = mp4_box(b"edts", mp4_box(b"elst", elst_body))

    # mdhd v0
    mdhd_body = bytearray(24)
    struct.pack_into(">II", mdhd_body, 12, timescale, total_ticks)
    mdhd = mp4_box(b"mdhd", bytes(mdhd_body))

    # hdlr
    hdlr = mp4_box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 12 + b"VideoHandler\x00")

    # VisualSampleEntry (78 bytes body + optional sub-boxes)
    vse = bytearray(78)
    struct.pack_into(">HH", vse, 24, width, height)
    sub = b""
    if pasp:
        sub += mp4_box(b"pasp", struct.pack(">II", pasp[0], pasp[1]))
    if color:
        prim, trans, mat, full = color
        sub += mp4_box(b"colr", b"nclx" + struct.pack(">HHHB", prim, trans, mat, 0x80 if full else 0x00))
    entry = mp4_box(codec, bytes(vse) + sub)
    stsd = mp4_box(b"stsd", struct.pack(">II", 0, 1) + entry)

    stts_payload = struct.pack(">II", 0, len(stts_entries)) + b"".join(
        struct.pack(">II", c, d) for c, d in stts_entries
    )
    stts = mp4_box(b"stts", stts_payload)
    stbl = mp4_box(b"stbl", stsd + stts)
    minf = mp4_box(b"minf", stbl)
    mdia = mp4_box(b"mdia", mdhd + hdlr + minf)
    trak = mp4_box(b"trak", tkhd + edts + mdia)
    moov = mp4_box(b"moov", mvhd + trak)
    mdat = mp4_box(b"mdat", b"\x00" * 16)
    return ftyp + moov + mdat


def _ebml_vint_size(n: int) -> bytes:
    if n < 0x7F:
        return bytes([0x80 | n])
    if n < 0x3FFF:
        return struct.pack(">H", 0x4000 | n)
    return struct.pack(">I", 0x10000000 | n)


def _ebml_elem(eid_bytes: bytes, payload: bytes) -> bytes:
    return eid_bytes + _ebml_vint_size(len(payload)) + payload


def make_synthetic_webm(
    width: int = 320,
    height: int = 180,
    duration_s: float = 1.0,
    fps: float = 24.0,
    codec_id: str = "V_VP9",
) -> bytes:
    """Build a structurally valid EBML/WebM header for container inspection tests."""
    ebml_hdr = _ebml_elem(b"\x1a\x45\xdf\xa3", _ebml_elem(b"\x42\x82", b"webm"))
    info_body = (
        _ebml_elem(b"\x2a\xd7\xb1", struct.pack(">I", 1_000_000))
        + _ebml_elem(b"\x44\x89", struct.pack(">f", duration_s * 1000.0))
    )
    info = _ebml_elem(b"\x15\x49\xa9\x66", info_body)
    vid_body = (
        _ebml_elem(b"\xb0", struct.pack(">H", width))
        + _ebml_elem(b"\xba", struct.pack(">H", height))
    )
    default_dur = int(round(1_000_000_000 / fps))
    track_entry = _ebml_elem(
        b"\xae",
        _ebml_elem(b"\x83", b"\x01")
        + _ebml_elem(b"\x86", codec_id.encode("ascii"))
        + _ebml_elem(b"\x23\xe3\x83", struct.pack(">I", default_dur))
        + _ebml_elem(b"\xe0", vid_body),
    )
    tracks = _ebml_elem(b"\x16\x54\xae\x6b", track_entry)
    segment = _ebml_elem(b"\x18\x53\x80\x67", info + tracks)
    return ebml_hdr + segment


class VideoTesterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make_png(self, path: Path, width: int = 16, height: int = 12, color=(40, 80, 120)):
        buf = bytes(color) * (width * height)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(generate_example.encode_png_rgb(width, height, buf))

    def make_frame_scene(
        self,
        name: str,
        candidates: dict[str, list[int]],
        orig_indices: list[int] | None = None,
        fps: tuple[int, int] = (30000, 1001),
        orig_size: tuple[int, int] = (16, 12),
        cand_sizes: dict[str, tuple[int, int]] | None = None,
    ) -> Path:
        scene = self.root / "clips" / name
        scene.mkdir(parents=True, exist_ok=True)
        (scene / "timing.json").write_text(json.dumps({"fps_num": fps[0], "fps_den": fps[1]}), encoding="utf-8")
        orig_indices = [0, 1, 2] if orig_indices is None else orig_indices
        for idx in orig_indices:
            self.make_png(scene / "original" / f"{idx:06d}.png", width=orig_size[0], height=orig_size[1])
        for cand, indices in candidates.items():
            w, h = (cand_sizes or {}).get(cand, orig_size)
            for idx in indices:
                self.make_png(scene / cand / f"{idx:06d}.png", width=w, height=h, color=(60, 70, 80))
        return scene

    def parse_page_data(self, out_dir: Path) -> tuple[str, dict]:
        html_text = (out_dir / "index.html").read_text(encoding="utf-8")
        m = re.search(r"const DATA = (.*);\n", html_text)
        self.assertIsNotNone(m, "DATA manifest missing from generated index.html")
        return html_text, json.loads(m.group(1))

    # --- Grouping, natural sorting, neutral assets, byte preservation ---

    def test_grouping_natural_sort_and_omitted_setting(self):
        clips = self.root / "clips"
        s10 = clips / "pan 10"
        s10.mkdir(parents=True)
        mp4 = make_synthetic_mp4()
        (s10 / "original.mp4").write_bytes(mp4)
        (s10 / "alpha@10 Mbps.mp4").write_bytes(mp4)
        (s10 / "beta@4 Mbps.webm").write_bytes(make_synthetic_webm())
        (s10 / "alpha@4 Mbps.mp4").write_bytes(mp4)
        (s10 / "notes.txt").write_text("unrelated file", encoding="utf-8")

        s2 = clips / "pan 2"
        s2.mkdir(parents=True)
        (s2 / "original.mp4").write_bytes(mp4)
        (s2 / "gamma.mp4").write_bytes(mp4)

        count = video_tester.build(clips, self.root / "page", "Which looks closer?")
        self.assertEqual(count, 3)
        html_text, data = self.parse_page_data(self.root / "page")
        self.assertEqual(
            [(t["scene"], t["setting"]) for t in data["trials"]],
            [("pan 2", ""), ("pan 10", "4 Mbps"), ("pan 10", "10 Mbps")],
        )
        self.assertEqual([c["encoder"] for c in data["trials"][1]["candidates"]], ["alpha", "beta"])

        # Unrelated file not copied; neutral asset names omit encoder labels; no absolute paths
        copied_files = [p.name for p in (self.root / "page" / "assets").rglob("*") if p.is_file()]
        self.assertNotIn("notes.txt", copied_files)
        for name in copied_files:
            for enc in ("alpha", "beta", "gamma"):
                self.assertNotIn(enc, name)
        self.assertNotIn(str(self.root), html_text)

    def test_source_bytes_preserved_verbatim_and_inputs_untouched(self):
        clips = self.root / "clips"
        scene = clips / "clip"
        scene.mkdir(parents=True)
        orig_bytes = make_synthetic_mp4(frame_count=24) + b"UNIQUE-ORIG-BYTES"
        cand_bytes = make_synthetic_mp4(frame_count=24) + b"UNIQUE-CAND-BYTES"
        (scene / "original.mp4").write_bytes(orig_bytes)
        (scene / "encA@4 Mbps.mp4").write_bytes(cand_bytes)

        video_tester.build(clips, self.root / "page", "Test")
        _, data = self.parse_page_data(self.root / "page")
        trial = data["trials"][0]
        self.assertEqual((self.root / "page" / trial["original"]["src"]).read_bytes(), orig_bytes)
        self.assertEqual((self.root / "page" / trial["candidates"][0]["src"]).read_bytes(), cand_bytes)
        self.assertEqual((scene / "original.mp4").read_bytes(), orig_bytes)
        self.assertEqual((scene / "encA@4 Mbps.mp4").read_bytes(), cand_bytes)

    # --- Media inspection & mismatch detection ---

    def test_mp4_and_webm_metadata_inspection(self):
        mp4_path = self.root / "sample.mp4"
        mp4_path.write_bytes(
            make_synthetic_mp4(
                width=1280,
                height=720,
                fps_num=30000,
                fps_den=1001,
                frame_count=60,
                codec=b"hvc1",
                pasp=(4, 3),
                color=(9, 16, 9, False),
                edit_offset=1001,
            )
        )
        m = media_info.inspect_video(mp4_path)
        self.assertIsNone(m["parse_error"])
        self.assertEqual(m["codec"], "hvc1")
        self.assertEqual((m["width"], m["height"]), (1280, 720))
        self.assertEqual((m["fps_num"], m["fps_den"]), (30000, 1001))
        self.assertTrue(m["has_edit_list_offset"])
        self.assertEqual(m["color"]["transfer"], 16)
        self.assertAlmostEqual(m["display_aspect"], (1280 * 4) / (720 * 3), places=4)

        webm_path = self.root / "sample.webm"
        webm_path.write_bytes(make_synthetic_webm(width=640, height=360, duration_s=2.5, fps=25.0, codec_id="V_AV1"))
        w = media_info.inspect_video(webm_path)
        self.assertIsNone(w["parse_error"])
        self.assertEqual(w["container"], "webm")
        self.assertEqual(w["codec"], "V_AV1")
        self.assertEqual((w["width"], w["height"]), (640, 360))
        self.assertAlmostEqual(w["duration"], 2.5, places=3)
        self.assertEqual((w["fps_num"], w["fps_den"]), (25, 1))

    def test_video_mismatch_and_hdr_warnings_are_blinded(self):
        clips = self.root / "clips" / "mismatch"
        clips.mkdir(parents=True)
        (clips / "original.mp4").write_bytes(
            make_synthetic_mp4(width=640, height=360, fps_num=24, fps_den=1, frame_count=48, color=(1, 1, 1, False))
        )
        (clips / "SecretEncoderName@4 Mbps.mp4").write_bytes(
            make_synthetic_mp4(
                width=320,
                height=180,
                fps_num=30,
                fps_den=1,
                frame_count=90,
                vfr=True,
                edit_offset=500,
                color=(9, 16, 9, True),
            )
        )
        video_tester.build(self.root / "clips", self.root / "page", "Mismatch test")
        _, data = self.parse_page_data(self.root / "page")
        warnings = data["trials"][0]["warnings"]
        codes = {w["code"] for w in warnings}
        self.assertTrue(
            {"dimensions_mismatch", "fps_mismatch", "duration_mismatch", "vfr_detected", "edit_list_offset", "hdr_detected", "color_mismatch"}
            .issubset(codes)
        )
        # Ensure warnings never leak encoder name
        for w in warnings:
            self.assertNotIn("SecretEncoderName", w["message"])

    def test_unrecognized_video_container_stays_inspectable_with_warning(self):
        clips = self.root / "clips" / "corrupt"
        clips.mkdir(parents=True)
        (clips / "original.mp4").write_bytes(make_synthetic_mp4())
        (clips / "broken@4 Mbps.mp4").write_bytes(b"not a real mp4 stream at all")
        video_tester.build(self.root / "clips", self.root / "page", "Corrupt check")
        _, data = self.parse_page_data(self.root / "page")
        codes = {w["code"] for w in data["trials"][0]["warnings"]}
        self.assertIn("container_unreadable", codes)

    # --- Exact frame sequence validation ---

    def test_exact_frame_validation_errors(self):
        # Missing frame gap
        self.make_frame_scene("gap", {"alpha@4": [0, 2]})
        with self.assertRaisesRegex(ValueError, "consecutive"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")

        # Mismatched count vs original
        self.setUp()
        self.make_frame_scene("short", {"alpha@4": [0, 1]}, orig_indices=[0, 1, 2])
        with self.assertRaisesRegex(ValueError, "do not match original"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")

        # Mismatched dimensions
        self.setUp()
        self.make_frame_scene("dim", {"alpha@4": [0, 1, 2]}, orig_size=(16, 12), cand_sizes={"alpha@4": (32, 12)})
        with self.assertRaisesRegex(ValueError, "dimensions"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")

        # Missing timing.json
        self.setUp()
        scene = self.make_frame_scene("notiming", {"alpha@4": [0, 1, 2]})
        (scene / "timing.json").unlink()
        with self.assertRaisesRegex(ValueError, "timing.json"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")

        # Invalid timing.json (non-positive / float)
        self.setUp()
        scene = self.make_frame_scene("badtiming", {"alpha@4": [0, 1, 2]})
        (scene / "timing.json").write_text('{"fps_num": 29.97, "fps_den": 1}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "positive integers"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")

        # Corrupt PNG
        self.setUp()
        scene = self.make_frame_scene("badpng", {"alpha@4": [0, 1, 2]})
        (scene / "alpha@4" / "000001.png").write_bytes(b"not a png")
        with self.assertRaisesRegex(ValueError, "not a valid PNG"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")

    def test_one_based_ffmpeg_frame_indices_supported(self):
        self.make_frame_scene("onebased", {"alpha@4": [1, 2, 3]}, orig_indices=[1, 2, 3])
        count = video_tester.build(self.root / "clips", self.root / "page", "Title")
        self.assertEqual(count, 1)
        _, data = self.parse_page_data(self.root / "page")
        self.assertEqual(data["trials"][0]["indices"], [1, 2, 3])

    # --- Safe packaging, Unicode, markup, duplicates, existing output, failed writes ---

    def test_unicode_spaces_and_markup_like_names(self):
        clips = self.root / "clips" / "Café & «Pan» 'test'"
        clips.mkdir(parents=True)
        mp4 = make_synthetic_mp4()
        (clips / "original.mp4").write_bytes(mp4)
        (clips / "enc & 1@4 Mbps (HQ).mp4").write_bytes(mp4)
        video_tester.build(self.root / "clips", self.root / "page", "</title><script>alert(1)</script> & 日本語")
        html_text, data = self.parse_page_data(self.root / "page")
        self.assertNotIn("<script>alert(1)", html_text)
        self.assertIn("Café", data["trials"][0]["scene"])
        self.assertEqual(data["trials"][0]["candidates"][0]["encoder"], "enc & 1")
        self.assertEqual(video_tester.script_text("</script>&"), '"\\u003c/script\\u003e\\u0026"')

    def test_input_contract_error_cases(self):
        mp4 = make_synthetic_mp4()
        cases = [
            ("missing_orig", {"alpha@4.mp4": mp4}, "one file named original"),
            ("dup_orig", {"original.mp4": mp4, "original.webm": make_synthetic_webm(), "a.mp4": mp4}, "one file named original"),
            ("no_cands", {"original.mp4": mp4}, "no candidates"),
            ("empty_enc", {"original.mp4": mp4, "@4 Mbps.mp4": mp4}, "encoder label cannot be empty"),
            ("empty_setting", {"original.mp4": mp4, "alpha@.mp4": mp4}, "setting after '@' cannot be empty"),
            ("dup_cand", {"original.mp4": mp4, "alpha@4.mp4": mp4, "alpha @ 4.webm": make_synthetic_webm()}, "duplicate candidate"),
            ("zero_bytes", {"original.mp4": mp4, "alpha@4.mp4": b""}, "file is empty"),
        ]
        for name, files, pattern in cases:
            with self.subTest(case=name):
                self.setUp()
                folder = self.root / "clips" / name
                folder.mkdir(parents=True)
                for fname, content in files.items():
                    (folder / fname).write_bytes(content)
                with self.assertRaisesRegex(ValueError, pattern):
                    video_tester.build(self.root / "clips", self.root / "page", "Title")

        # Mixed video files and frame dirs in same scene
        self.setUp()
        scene = self.make_frame_scene("mixed", {"alpha@4": [0, 1, 2]})
        (scene / "beta@4.mp4").write_bytes(mp4)
        with self.assertRaisesRegex(ValueError, "cannot mix"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")

    def test_existing_output_protection_and_unrelated_files_preserved(self):
        self.make_frame_scene("scene1", {"alpha@4": [0, 1, 2]})
        out = self.root / "out"
        out.mkdir()
        keep = out / "keep_me.txt"
        keep.write_text("do not delete", encoding="utf-8")

        # First build into existing dir with unrelated file succeeds & preserves keep_me.txt
        video_tester.build(self.root / "clips", out, "Run 1")
        self.assertEqual(keep.read_text(encoding="utf-8"), "do not delete")

        # Rebuilding over our own generated output succeeds & still preserves keep_me.txt
        video_tester.build(self.root / "clips", out, "Run 2")
        self.assertEqual(keep.read_text(encoding="utf-8"), "do not delete")
        self.assertIn("Run 2", (out / "index.html").read_text(encoding="utf-8"))

        # Unrelated index.html is refused
        bad_out = self.root / "unrelated_html"
        bad_out.mkdir()
        (bad_out / "index.html").write_text("<html>my personal site</html>", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unrelated index.html"):
            video_tester.build(self.root / "clips", bad_out, "Title")
        self.assertEqual((bad_out / "index.html").read_text(encoding="utf-8"), "<html>my personal site</html>")

        # Unrelated non-empty assets/ is refused
        bad_assets = self.root / "unrelated_assets"
        (bad_assets / "assets").mkdir(parents=True)
        (bad_assets / "assets" / "photo.jpg").write_bytes(b"jpg")
        with self.assertRaisesRegex(ValueError, "unrelated assets"):
            video_tester.build(self.root / "clips", bad_assets, "Title")
        self.assertTrue((bad_assets / "assets" / "photo.jpg").exists())

        # Overlapping clips and out is refused
        with self.assertRaisesRegex(ValueError, "separate from clips"):
            video_tester.build(self.root / "clips", self.root / "clips" / "subout", "Title")
        with self.assertRaisesRegex(ValueError, "separate from clips"):
            video_tester.build(self.root / "clips", self.root, "Title")

    def test_failed_write_rolls_back_without_corrupting_existing_output(self):
        self.make_frame_scene("scene1", {"alpha@4": [0, 1, 2]})
        out = self.root / "out"
        video_tester.build(self.root / "clips", out, "Good Build")
        good_html = (out / "index.html").read_text(encoding="utf-8")

        # Simulate I/O failure partway through copying assets on rebuild
        real_copy = video_tester.shutil.copyfile
        calls = {"n": 0}

        def failing_copy(src, dst):
            calls["n"] += 1
            if calls["n"] >= 3:
                raise OSError("simulated disk full")
            return real_copy(src, dst)

        with mock.patch.object(video_tester.shutil, "copyfile", side_effect=failing_copy):
            with self.assertRaisesRegex(OSError, "simulated disk full"):
                video_tester.build(self.root / "clips", out, "Broken Build")

        # Existing good build remains intact and no leftover staging directories remain
        self.assertEqual((out / "index.html").read_text(encoding="utf-8"), good_html)
        leftovers = [p.name for p in out.iterdir() if p.name.startswith(".video_tester_")]
        self.assertEqual(leftovers, [])

        # Failed build into a brand-new output path leaves no partial output folder
        fresh_out = self.root / "never_created"
        calls["n"] = 0
        with mock.patch.object(video_tester.shutil, "copyfile", side_effect=failing_copy):
            with self.assertRaisesRegex(OSError, "simulated disk full"):
                video_tester.build(self.root / "clips", fresh_out, "Broken Build")
        self.assertFalse(fresh_out.exists())

    def test_shipped_example_builds_cleanly(self):
        repo_example = Path(__file__).with_name("example")
        if not repo_example.is_dir():
            self.skipTest("example folder not generated")
        out = self.root / "example_out"
        count = video_tester.build(repo_example, out, "Example Check")
        self.assertGreaterEqual(count, 1)
        html_text, data = self.parse_page_data(out)
        self.assertNotIn(str(repo_example.resolve()), html_text)
        self.assertTrue((out / "index.html").is_file())
        for trial in data["trials"]:
            self.assertEqual(trial["mode"], "frames")
            orig_dir = out / trial["original"]["dir"]
            self.assertTrue((orig_dir / trial["frames"][0]).is_file())


if __name__ == "__main__":
    unittest.main()
