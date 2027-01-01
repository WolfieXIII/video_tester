"""Unit tests for video_tester."""

import json
import re
import tempfile
import unittest
from pathlib import Path

import generate_example
import video_tester


class VideoTesterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make_png(self, path: Path, width: int = 16, height: int = 12, color=(40, 80, 120)):
        buf = bytes(color) * (width * height)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(generate_example.encode_png_rgb(width, height, buf))

    def make_frame_scene(self, name: str, candidates: dict[str, list[int]], fps=(24, 1)):
        scene = self.root / "clips" / name
        scene.mkdir(parents=True, exist_ok=True)
        (scene / "timing.json").write_text(json.dumps({"fps_num": fps[0], "fps_den": fps[1]}), encoding="utf-8")
        for idx in range(3):
            self.make_png(scene / "original" / f"{idx:06d}.png")
        for cand, indices in candidates.items():
            for idx in indices:
                self.make_png(scene / cand / f"{idx:06d}.png", color=(60, 70, 80))

    def test_frame_scene_build_and_neutral_assets(self):
        self.make_frame_scene("pan 10", {"alpha@4 Mbps": [0, 1, 2], "beta@4 Mbps": [0, 1, 2]})
        self.make_frame_scene("pan 2", {"alpha": [0, 1, 2]})
        count = video_tester.build(self.root / "clips", self.root / "page", "Which looks closer?")
        self.assertEqual(count, 2)
        html_text = (self.root / "page" / "index.html").read_text(encoding="utf-8")
        data = json.loads(re.search(r"const DATA = (.*);\n", html_text)[1])
        self.assertEqual([(t["scene"], t["setting"]) for t in data["trials"]], [("pan 2", ""), ("pan 10", "4 Mbps")])
        # Neutral asset directories do not contain encoder names
        for trial in data["trials"]:
            for cand in trial["candidates"]:
                self.assertNotIn(cand["encoder"], cand["dir"])
        self.assertNotIn(str(self.root), html_text)

    def test_missing_frame_index_is_rejected(self):
        self.make_frame_scene("fence", {"alpha@4 Mbps": [0, 2]})
        with self.assertRaisesRegex(ValueError, "consecutive"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")

    def test_markup_and_unicode_names_are_escaped(self):
        self.make_frame_scene("Übung & Test", {"enc@4 Mbps": [0, 1, 2]})
        video_tester.build(self.root / "clips", self.root / "page", "</title><script>alert(1)</script>")
        html_text = (self.root / "page" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("<script>alert", html_text)
        self.assertIn("Übung", html_text)

    def test_input_contract_errors(self):
        scene = self.root / "clips" / "bad"
        scene.mkdir(parents=True)
        (scene / "alpha@4 Mbps.mp4").write_bytes(b"fake")
        with self.assertRaisesRegex(ValueError, "one file named original"):
            video_tester.build(self.root / "clips", self.root / "page", "Title")


if __name__ == "__main__":
    unittest.main()
