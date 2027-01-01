"""Makes an offline page for blind side-by-side and synchronized video comparisons.

    python video_tester.py CLIPS [--out PAGE_FOLDER] [--title TEXT] [--open]

Every folder in CLIPS is one scene. It holds either:
  - Direct video files: `original.EXT` and `ENCODER@SETTING.EXT` (e.g. `alpha@4 Mbps.mp4`), or
  - Exact PNG frame sequences: `original/000000.png`, `ENCODER@SETTING/000000.png`, and `timing.json`
    containing `{"fps_num": 30000, "fps_den": 1001}`.

The setting may be omitted. The generated folder works offline by opening `index.html` directly
in a browser, with no server, package installation, or external dependencies.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import sys
import tempfile
import webbrowser
from pathlib import Path
from typing import Any

import media_info

ORIGINAL = "original"
VIDEO_EXTS = {".mp4", ".webm", ".m4v", ".mov", ".mkv", ".ogv"}
TEMPLATE = Path(__file__).with_name("page.html")
PAGE_MARKER = "<!-- video_tester -->"
MANAGED_MARKER = ".video_tester_managed"


def natural(text: str) -> list:
    """Sort embedded integers numerically so 4 Mbps comes before 10 Mbps."""
    return [(0, int(part), "") if part.isdigit() else (1, 0, part.lower()) for part in re.split(r"(\d+)", text)]


def script_text(value: Any) -> str:
    """Serialize JSON safely for embedding inside an HTML <script> tag."""
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def parse_label(raw_name: str, source: Path) -> tuple[str, str]:
    """Parse `ENCODER@SETTING` or `ENCODER` into stripped `(encoder, setting)`."""
    encoder, sep, setting = raw_name.partition("@")
    encoder = encoder.strip()
    setting = setting.strip()
    if not encoder:
        raise ValueError(f"{source}: encoder label cannot be empty")
    if sep and not setting:
        raise ValueError(f"{source}: setting after '@' cannot be empty")
    return encoder, setting


def read_timing(folder: Path) -> dict[str, Any]:
    """Read and validate scene-level `timing.json` for exact frame sequences."""
    timing_path = folder / "timing.json"
    if not timing_path.is_file():
        raise ValueError(f"{folder}: exact frame scenes require a timing.json file")
    try:
        data = json.loads(timing_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{timing_path}: invalid timing.json ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{timing_path}: timing.json must be a JSON object")
    fps_num = data.get("fps_num")
    fps_den = data.get("fps_den")
    if (
        isinstance(fps_num, bool)
        or isinstance(fps_den, bool)
        or not isinstance(fps_num, int)
        or not isinstance(fps_den, int)
        or fps_num <= 0
        or fps_den <= 0
    ):
        raise ValueError(f"{timing_path}: fps_num and fps_den must be positive integers")
    return {"fps_num": fps_num, "fps_den": fps_den}


def inspect_frame_dir(directory: Path) -> dict[str, Any]:
    """Inspect a PNG frame directory and validate consecutive integer indices and dimensions."""
    entries: list[Path] = []
    for entry in sorted(directory.iterdir(), key=lambda p: natural(p.name)):
        if entry.is_symlink() and not entry.exists():
            raise ValueError(f"{entry}: broken symbolic link")
        if entry.is_file() and entry.suffix.lower() == ".png":
            entries.append(entry)
    if not entries:
        raise ValueError(f"{directory}: frame directory contains no PNG files")

    indices: list[int] = []
    frames: list[Path] = []
    width = height = 0
    bit_depth = color_type = 0
    for path in entries:
        if not path.stem.isdigit():
            raise ValueError(f"{path}: frame filenames must be integer indices such as 000000.png")
        idx = int(path.stem)
        png = media_info.read_png_info(path)
        w, h = png["width"], png["height"]
        if width == 0:
            width, height = w, h
            bit_depth, color_type = png["bit_depth"], png["color_type"]
        elif (w, h) != (width, height):
            raise ValueError(f"{path}: frame dimensions {w}x{h} do not match {width}x{height}")
        indices.append(idx)
        frames.append(path)

    paired = sorted(zip(indices, frames), key=lambda item: item[0])
    sorted_indices = [idx for idx, _ in paired]
    if len(set(sorted_indices)) != len(sorted_indices):
        raise ValueError(f"{directory}: duplicate numeric frame index")
    expected = list(range(sorted_indices[0], sorted_indices[0] + len(sorted_indices)))
    if sorted_indices != expected:
        missing = sorted(set(expected) - set(sorted_indices))
        raise ValueError(
            f"{directory}: frame indices must be consecutive (missing index {missing[0] if missing else 'unknown'})"
        )
    return {
        "frames": [p for _, p in paired],
        "indices": sorted_indices,
        "width": width,
        "height": height,
        "bit_depth": bit_depth,
        "color_type": color_type,
    }


def _public_version_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """Return technical metadata kept hidden until reveal (no local paths or filenames)."""
    return {
        "container": meta.get("container"),
        "codec": meta.get("codec"),
        "width": meta.get("width"),
        "height": meta.get("height"),
        "display_aspect": meta.get("display_aspect"),
        "duration": meta.get("duration"),
        "fps_num": meta.get("fps_num"),
        "fps_den": meta.get("fps_den"),
        "vfr": bool(meta.get("vfr")),
        "frame_count": meta.get("frame_count"),
        "color": meta.get("color"),
        "size_bytes": meta.get("size_bytes"),
        "parse_error": meta.get("parse_error"),
    }


def find_scenes(clips: Path) -> list[dict[str, Any]]:
    """Discover and validate scenes under `clips`."""
    if not clips.exists() or not clips.is_dir():
        raise ValueError(f"{clips}: clips folder does not exist or is not a directory")

    scenes: list[dict[str, Any]] = []
    for folder in sorted((p for p in clips.iterdir() if p.is_dir()), key=lambda p: natural(p.name)):
        if folder.name.startswith("."):
            continue
        video_files: list[Path] = []
        frame_dirs: list[Path] = []
        for child in sorted(folder.iterdir(), key=lambda p: natural(p.name)):
            if child.name.startswith("."):
                continue
            if child.is_symlink() and not child.exists():
                raise ValueError(f"{child}: broken symbolic link")
            if child.is_dir():
                frame_dirs.append(child)
            elif child.is_file() and child.suffix.lower() in VIDEO_EXTS:
                video_files.append(child)

        if not video_files and not frame_dirs:
            continue
        if video_files and frame_dirs:
            raise ValueError(f"{folder}: cannot mix video files and frame directories in the same scene")

        if frame_dirs:
            timing = read_timing(folder)
            originals = [p for p in frame_dirs if p.name == ORIGINAL]
            if len(originals) != 1:
                raise ValueError(f"{folder}: expected one directory named {ORIGINAL}, found {len(originals)}")
            orig_info = inspect_frame_dir(originals[0])
            settings: dict[str, dict[str, dict[str, Any]]] = {}
            for sub in frame_dirs:
                if sub.name == ORIGINAL:
                    continue
                encoder, setting = parse_label(sub.name, sub)
                group = settings.setdefault(setting, {})
                if encoder in group:
                    raise ValueError(f"{sub}: duplicate candidate for encoder {encoder!r} and setting {setting!r}")
                info = inspect_frame_dir(sub)
                if (info["width"], info["height"]) != (orig_info["width"], orig_info["height"]):
                    raise ValueError(
                        f"{sub}: dimensions {info['width']}x{info['height']} do not match original "
                        f"{orig_info['width']}x{orig_info['height']}"
                    )
                if info["indices"] != orig_info["indices"]:
                    orig_set = set(orig_info["indices"])
                    cand_set = set(info["indices"])
                    missing = sorted(orig_set - cand_set)
                    extra = sorted(cand_set - orig_set)
                    detail = []
                    if missing:
                        detail.append(f"missing {missing[0]}")
                    if extra:
                        detail.append(f"unexpected {extra[0]}")
                    hint = f" ({', '.join(detail)})" if detail else ""
                    raise ValueError(f"{sub}: frame indices do not match original{hint}")
                group[encoder] = {"path": sub, "info": info}
            if not settings:
                raise ValueError(f"{folder}: no candidates to compare with {ORIGINAL}")
            settings = dict(sorted(settings.items(), key=lambda item: natural(item[0])))
            scenes.append(
                {
                    "name": folder.name,
                    "mode": "frames",
                    "timing": timing,
                    "original": {"path": originals[0], "info": orig_info},
                    "settings": settings,
                }
            )
        else:
            originals = [p for p in video_files if p.stem == ORIGINAL]
            if len(originals) != 1:
                raise ValueError(f"{folder}: expected one file named {ORIGINAL}, found {len(originals)}")
            if originals[0].stat().st_size == 0:
                raise ValueError(f"{originals[0]}: file is empty")
            orig_meta = media_info.inspect_video(originals[0])

            settings_v: dict[str, dict[str, dict[str, Any]]] = {}
            for path in video_files:
                if path.stem == ORIGINAL:
                    continue
                if path.stat().st_size == 0:
                    raise ValueError(f"{path}: file is empty")
                encoder, setting = parse_label(path.stem, path)
                group_v = settings_v.setdefault(setting, {})
                if encoder in group_v:
                    raise ValueError(f"{path}: duplicate candidate for encoder {encoder!r} and setting {setting!r}")
                group_v[encoder] = {"path": path, "meta": media_info.inspect_video(path)}
            if not settings_v:
                raise ValueError(f"{folder}: no candidates to compare with {ORIGINAL}")
            settings_v = dict(sorted(settings_v.items(), key=lambda item: natural(item[0])))
            scenes.append(
                {
                    "name": folder.name,
                    "mode": "video",
                    "original": {"path": originals[0], "meta": orig_meta},
                    "settings": settings_v,
                }
            )

    if not scenes:
        raise ValueError(f"{clips}: no scene folders with comparable videos or frame sequences were found")
    return scenes


def check_output_safety(clips: Path, out: Path) -> None:
    """Prevent overwriting input clips or unrelated files in the target output path."""
    clips_r = clips.resolve()
    out_r = out.resolve()
    if out_r == clips_r or clips_r in out_r.parents or out_r in clips_r.parents:
        raise ValueError(f"{out}: output folder must be separate from clips folder {clips}")
    if out.exists() and not out.is_dir():
        raise ValueError(f"{out}: output path exists and is not a directory")
    if out.exists():
        index = out / "index.html"
        if index.exists():
            if not index.is_file() or PAGE_MARKER not in index.read_text(encoding="utf-8", errors="ignore"):
                raise ValueError(f"{index}: refusing to overwrite an unrelated index.html")
        assets = out / "assets"
        if assets.exists():
            if not assets.is_dir() or (any(assets.iterdir()) and not (assets / MANAGED_MARKER).exists()):
                raise ValueError(f"{assets}: refusing to overwrite an unrelated assets directory")


def build(clips: Path, out: Path, title: str) -> int:
    """Build an offline comparison folder and return the number of trials."""
    scenes = find_scenes(clips)
    check_output_safety(clips, out)

    out_existed = out.exists()
    out.mkdir(parents=True, exist_ok=True)
    stage_root: Path | None = None
    try:
        stage_root = Path(tempfile.mkdtemp(prefix=".video_tester_stage_", dir=out))
        stage_assets = stage_root / "assets"
        stage_assets.mkdir(parents=True, exist_ok=True)
        (stage_assets / MANAGED_MARKER).write_text("managed by video_tester\n", encoding="utf-8")

        trials: list[dict[str, Any]] = []
        for scene_idx, scene in enumerate(scenes, 1):
            scene_tag = f"s{scene_idx:03d}"
            scene_asset_dir = stage_assets / scene_tag
            scene_asset_dir.mkdir(parents=True, exist_ok=True)

            if scene["mode"] == "frames":
                orig_info = scene["original"]["info"]
                orig_rel = f"assets/{scene_tag}/v000"
                orig_dest = scene_asset_dir / "v000"
                orig_dest.mkdir()
                frame_names: list[str] = []
                for idx, src in zip(orig_info["indices"], orig_info["frames"]):
                    fname = f"{idx:06d}.png"
                    shutil.copyfile(src, orig_dest / fname)
                    frame_names.append(fname)

                ver_counter = 1
                for setting, candidates in scene["settings"].items():
                    cand_entries = []
                    for encoder, entry in candidates.items():
                        vtag = f"v{ver_counter:03d}"
                        ver_counter += 1
                        vdest = scene_asset_dir / vtag
                        vdest.mkdir()
                        for idx, src in zip(entry["info"]["indices"], entry["info"]["frames"]):
                            shutil.copyfile(src, vdest / f"{idx:06d}.png")
                        cand_entries.append(
                            {
                                "encoder": encoder,
                                "dir": f"assets/{scene_tag}/{vtag}",
                                "meta": {
                                    "container": "png-sequence",
                                    "codec": "png",
                                    "width": entry["info"]["width"],
                                    "height": entry["info"]["height"],
                                    "frame_count": len(entry["info"]["indices"]),
                                    "bit_depth": entry["info"]["bit_depth"],
                                },
                            }
                        )
                    trials.append(
                        {
                            "scene": scene["name"],
                            "setting": setting,
                            "mode": "frames",
                            "fps_num": scene["timing"]["fps_num"],
                            "fps_den": scene["timing"]["fps_den"],
                            "width": orig_info["width"],
                            "height": orig_info["height"],
                            "indices": orig_info["indices"],
                            "frames": frame_names,
                            "warnings": [],
                            "original": {
                                "dir": orig_rel,
                                "meta": {
                                    "container": "png-sequence",
                                    "codec": "png",
                                    "width": orig_info["width"],
                                    "height": orig_info["height"],
                                    "frame_count": len(orig_info["indices"]),
                                    "bit_depth": orig_info["bit_depth"],
                                },
                            },
                            "candidates": cand_entries,
                        }
                    )
            else:
                orig_src: Path = scene["original"]["path"]
                orig_meta: dict[str, Any] = scene["original"]["meta"]
                orig_name = f"v000{orig_src.suffix.lower()}"
                shutil.copyfile(orig_src, scene_asset_dir / orig_name)

                ver_counter = 1
                for setting, candidates in scene["settings"].items():
                    cand_entries = []
                    cand_metas = []
                    for encoder, entry in candidates.items():
                        src = entry["path"]
                        meta = entry["meta"]
                        vname = f"v{ver_counter:03d}{src.suffix.lower()}"
                        ver_counter += 1
                        shutil.copyfile(src, scene_asset_dir / vname)
                        cand_metas.append(meta)
                        cand_entries.append(
                            {
                                "encoder": encoder,
                                "src": f"assets/{scene_tag}/{vname}",
                                "meta": _public_version_meta(meta),
                            }
                        )
                    warnings = media_info.compare_video_metadata(orig_meta, cand_metas)
                    # Use original nominal timing as reference hint when available
                    trials.append(
                        {
                            "scene": scene["name"],
                            "setting": setting,
                            "mode": "video",
                            "fps_num": orig_meta.get("fps_num"),
                            "fps_den": orig_meta.get("fps_den"),
                            "width": orig_meta.get("width"),
                            "height": orig_meta.get("height"),
                            "duration": orig_meta.get("duration"),
                            "warnings": warnings,
                            "original": {
                                "src": f"assets/{scene_tag}/{orig_name}",
                                "meta": _public_version_meta(orig_meta),
                            },
                            "candidates": cand_entries,
                        }
                    )

        payload = {"title": title, "trials": trials}
        page = TEMPLATE.read_text(encoding="utf-8")
        page = page.replace("<!--TITLE-->", html.escape(title)).replace("/*DATA*/", script_text(payload))
        stage_index = stage_root / "index.html"
        stage_index.write_text(page, encoding="utf-8", newline="\n")

        final_assets = out / "assets"
        backup_assets: Path | None = None
        if final_assets.exists():
            backup_assets = out / f".video_tester_old_{stage_root.name}"
            final_assets.rename(backup_assets)
        try:
            stage_assets.rename(final_assets)
            stage_index.replace(out / "index.html")
        except Exception:
            if final_assets.exists():
                shutil.rmtree(final_assets, ignore_errors=True)
            if backup_assets and backup_assets.exists():
                backup_assets.rename(final_assets)
            raise
        finally:
            if backup_assets and backup_assets.exists():
                shutil.rmtree(backup_assets, ignore_errors=True)
    except Exception:
        if stage_root and stage_root.exists():
            shutil.rmtree(stage_root, ignore_errors=True)
        if not out_existed and out.exists():
            shutil.rmtree(out, ignore_errors=True)
        raise
    finally:
        if stage_root and stage_root.exists():
            shutil.rmtree(stage_root, ignore_errors=True)

    return len(trials)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("clips", type=Path, help="folder containing one subfolder per scene")
    parser.add_argument("--out", type=Path, help="output folder for the offline page; `page` if omitted")
    parser.add_argument("--title", default="Which looks closer to the original?", help="page title")
    parser.add_argument("--open", action="store_true", help="open the generated page in the default browser")
    options = parser.parse_args(argv)
    out = options.out or Path("page")
    try:
        count = build(options.clips, out, options.title)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    page = (out / "index.html").resolve()
    print(f"{count} comparisons: {page}")
    if options.open:
        webbrowser.open(page.as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
