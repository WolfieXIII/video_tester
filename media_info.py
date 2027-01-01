"""Pure-Python standard library media metadata inspector for PNG, MP4/ISOBMFF, and WebM/Matroska.

Extracts dimensions, display aspect ratio, duration, frame rate / VFR hints, edit lists,
codec identifiers, and color metadata without requiring ffprobe or any external binaries.
"""

from __future__ import annotations

import math
import struct
from pathlib import Path
from typing import Any

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
EBML_MAGIC = b"\x1a\x45\xdf\xa3"

# ISO/IEC 23091-2 / CICP names for common transfer & primaries values
HDR_TRANSFERS = {16: "PQ (SMPTE ST 2084)", 18: "HLG (ARIB STD-B67)"}


def read_png_info(path: Path) -> dict[str, Any]:
    """Read basic header info from a PNG file."""
    with path.open("rb") as fh:
        head = fh.read(29)
    if len(head) < 29 or head[:8] != PNG_SIGNATURE or head[12:16] != b"IHDR":
        raise ValueError(f"{path}: not a valid PNG image")
    width, height, bit_depth, color_type = struct.unpack(">IIBB", head[16:26])
    if width <= 0 or height <= 0:
        raise ValueError(f"{path}: invalid PNG dimensions {width}x{height}")
    return {
        "width": width,
        "height": height,
        "bit_depth": bit_depth,
        "color_type": color_type,
    }


def _reduce_fraction(num: int, den: int) -> tuple[int, int] | None:
    if num <= 0 or den <= 0:
        return None
    g = math.gcd(num, den)
    return num // g, den // g


# ---------------------------------------------------------------------------
# ISOBMFF (MP4 / M4V / MOV) parser
# ---------------------------------------------------------------------------

def _iter_mp4_boxes(fh, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            break
        size, box_type = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size or pos + size > end:
            break
        yield box_type, pos + header_size, pos + size
        pos += size


def _parse_mp4_visual_sample_entry(data: bytes) -> dict[str, Any]:
    info: dict[str, Any] = {}
    if len(data) < 86:
        return info
    codec_bytes = data[4:8]
    try:
        info["codec"] = codec_bytes.decode("ascii").strip()
    except UnicodeDecodeError:
        info["codec"] = codec_bytes.hex()
    # VisualSampleEntry: 8 header + 6 reserved + 2 data_ref_idx + 16 pre_defined/reserved = offset 32
    width, height = struct.unpack(">HH", data[32:36])
    if width > 0 and height > 0:
        info["width"] = width
        info["height"] = height
    # Sub-boxes start at offset 86 (8 bytes entry header + 78 bytes VisualSampleEntry body)
    pos = 86
    end = len(data)
    while pos + 8 <= end:
        sub_size, sub_type = struct.unpack(">I4s", data[pos : pos + 8])
        if sub_size < 8 or pos + sub_size > end:
            break
        body = data[pos + 8 : pos + sub_size]
        if sub_type == b"pasp" and len(body) >= 8:
            h_sp, v_sp = struct.unpack(">II", body[:8])
            if h_sp > 0 and v_sp > 0:
                info["pixel_aspect"] = [h_sp, v_sp]
        elif sub_type == b"colr" and len(body) >= 4:
            colr_type = body[:4]
            if colr_type in (b"nclx", b"nclc") and len(body) >= 10:
                primaries, transfer, matrix = struct.unpack(">HHH", body[4:10])
                full_range = bool(body[10] & 0x80) if colr_type == b"nclx" and len(body) >= 11 else None
                info["color"] = {
                    "primaries": primaries,
                    "transfer": transfer,
                    "matrix": matrix,
                    "full_range": full_range,
                }
        pos += sub_size
    return info


def _parse_mp4(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    result: dict[str, Any] = {
        "container": "mp4",
        "size_bytes": size,
        "width": None,
        "height": None,
        "display_width": None,
        "display_height": None,
        "display_aspect": None,
        "duration": None,
        "fps_num": None,
        "fps_den": None,
        "vfr": False,
        "frame_count": None,
        "codec": None,
        "color": None,
        "has_edit_list_offset": False,
        "parse_error": None,
    }
    saw_ftyp = False
    saw_moov = False
    movie_duration: float | None = None

    with path.open("rb") as fh:
        for btype, bstart, bend in _iter_mp4_boxes(fh, 0, size):
            if btype == b"ftyp":
                saw_ftyp = True
            elif btype == b"moov":
                saw_moov = True
                for mtype, mstart, mend in _iter_mp4_boxes(fh, bstart, bend):
                    if mtype == b"mvhd":
                        fh.seek(mstart)
                        head = fh.read(min(32, mend - mstart))
                        if len(head) >= 20:
                            version = head[0]
                            if version == 0 and len(head) >= 20:
                                timescale, dur = struct.unpack(">II", head[12:20])
                                if timescale > 0 and dur > 0:
                                    movie_duration = dur / timescale
                            elif version == 1 and len(head) >= 32:
                                timescale, dur = struct.unpack(">IQ", head[20:32])
                                if timescale > 0 and dur > 0:
                                    movie_duration = dur / timescale
                    elif mtype == b"trak":
                        trak_info = _parse_mp4_trak(fh, mstart, mend)
                        if trak_info and trak_info.get("handler") == b"vide" and result["width"] is None:
                            for key in (
                                "width",
                                "height",
                                "display_width",
                                "display_height",
                                "pixel_aspect",
                                "duration",
                                "fps_num",
                                "fps_den",
                                "vfr",
                                "frame_count",
                                "codec",
                                "color",
                                "has_edit_list_offset",
                            ):
                                if key in trak_info and trak_info[key] is not None:
                                    result[key] = trak_info[key]

    if not saw_ftyp and not saw_moov:
        result["parse_error"] = "missing MP4 container boxes (ftyp/moov)"
        return result
    if not saw_moov:
        result["parse_error"] = "missing MP4 moov metadata box"
        return result

    if result["duration"] is None and movie_duration is not None:
        result["duration"] = round(movie_duration, 6)

    w = result["width"]
    h = result["height"]
    if w and h:
        pasp = result.get("pixel_aspect")
        if pasp and pasp[0] > 0 and pasp[1] > 0:
            result["display_aspect"] = round((w * pasp[0]) / (h * pasp[1]), 6)
        elif result["display_width"] and result["display_height"]:
            result["display_aspect"] = round(result["display_width"] / result["display_height"], 6)
        else:
            result["display_aspect"] = round(w / h, 6)
    elif result["parse_error"] is None:
        result["parse_error"] = "no video track found in MP4"
    return result


def _parse_mp4_trak(fh, start: int, end: int) -> dict[str, Any]:
    info: dict[str, Any] = {}
    mdhd_timescale = 0
    mdhd_duration = 0
    for btype, bstart, bend in _iter_mp4_boxes(fh, start, end):
        if btype == b"tkhd":
            fh.seek(bstart)
            data = fh.read(min(104, bend - bstart))
            if len(data) >= 84:
                version = data[0]
                off = 88 if version == 1 else 76
                if len(data) >= off + 8:
                    dw_raw, dh_raw = struct.unpack(">II", data[off : off + 8])
                    dw = dw_raw / 65536.0
                    dh = dh_raw / 65536.0
                    if dw > 0 and dh > 0:
                        info["display_width"] = round(dw, 3)
                        info["display_height"] = round(dh, 3)
        elif btype == b"edts":
            for etype, estart, eend in _iter_mp4_boxes(fh, bstart, bend):
                if etype == b"elst":
                    fh.seek(estart)
                    data = fh.read(min(4096, eend - estart))
                    if len(data) >= 8:
                        version = data[0]
                        count = struct.unpack(">I", data[4:8])[0]
                        entry_size = 20 if version == 1 else 12
                        for i in range(min(count, (len(data) - 8) // entry_size)):
                            pos = 8 + i * entry_size
                            if version == 1:
                                _seg_dur, media_time = struct.unpack(">Qq", data[pos : pos + 16])
                            else:
                                _seg_dur, media_time = struct.unpack(">Ii", data[pos : pos + 8])
                            if media_time != 0:
                                info["has_edit_list_offset"] = True
        elif btype == b"mdia":
            for mtype, mstart, mend in _iter_mp4_boxes(fh, bstart, bend):
                if mtype == b"mdhd":
                    fh.seek(mstart)
                    head = fh.read(min(32, mend - mstart))
                    if len(head) >= 20:
                        version = head[0]
                        if version == 0 and len(head) >= 20:
                            mdhd_timescale, mdhd_duration = struct.unpack(">II", head[12:20])
                        elif version == 1 and len(head) >= 32:
                            mdhd_timescale, mdhd_duration = struct.unpack(">IQ", head[20:32])
                        if mdhd_timescale > 0 and mdhd_duration > 0:
                            info["duration"] = round(mdhd_duration / mdhd_timescale, 6)
                elif mtype == b"hdlr":
                    fh.seek(mstart)
                    head = fh.read(min(16, mend - mstart))
                    if len(head) >= 12:
                        info["handler"] = head[8:12]
                elif mtype == b"minf":
                    for itype, istart, iend in _iter_mp4_boxes(fh, mstart, mend):
                        if itype == b"stbl":
                            for stype, sstart, send in _iter_mp4_boxes(fh, istart, iend):
                                if stype == b"stsd":
                                    fh.seek(sstart)
                                    data = fh.read(min(65536, send - sstart))
                                    if len(data) >= 16:
                                        entry_size = struct.unpack(">I", data[8:12])[0]
                                        if 86 <= entry_size <= len(data) - 8:
                                            info.update(_parse_mp4_visual_sample_entry(data[8 : 8 + entry_size]))
                                elif stype == b"stts":
                                    fh.seek(sstart)
                                    data = fh.read(min(1_048_576, send - sstart))
                                    if len(data) >= 8:
                                        entry_count = struct.unpack(">I", data[4:8])[0]
                                        max_entries = min(entry_count, (len(data) - 8) // 8)
                                        total_samples = 0
                                        total_ticks = 0
                                        deltas: dict[int, int] = {}
                                        for i in range(max_entries):
                                            sc, sd = struct.unpack(">II", data[8 + i * 8 : 16 + i * 8])
                                            if sc > 0:
                                                total_samples += sc
                                                total_ticks += sc * sd
                                                if sd > 0:
                                                    deltas[sd] = deltas.get(sd, 0) + sc
                                        if total_samples > 0:
                                            info["frame_count"] = total_samples
                                        if mdhd_timescale > 0 and total_ticks > 0:
                                            info.setdefault("duration", round(total_ticks / mdhd_timescale, 6))
                                            if deltas:
                                                dominant_delta, dom_count = max(deltas.items(), key=lambda kv: kv[1])
                                                vfr = len(deltas) > 1 and (dom_count / max(1, total_samples)) < 0.95
                                                info["vfr"] = vfr
                                                if not vfr:
                                                    frac = _reduce_fraction(mdhd_timescale, dominant_delta)
                                                else:
                                                    frac = _reduce_fraction(total_samples * mdhd_timescale, total_ticks)
                                                if frac:
                                                    info["fps_num"], info["fps_den"] = frac
    return info


# ---------------------------------------------------------------------------
# EBML (WebM / Matroska) parser
# ---------------------------------------------------------------------------

def _read_vint(data: bytes, pos: int, mask_marker: bool = True) -> tuple[int, int] | None:
    if pos >= len(data):
        return None
    first = data[pos]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(data):
        return None
    val = (first & (mask - 1)) if mask_marker else first
    for i in range(1, length):
        val = (val << 8) | data[pos + i]
    return val, pos + length


def _iter_ebml_elements(data: bytes, start: int, end: int):
    pos = start
    while pos < end:
        eid = _read_vint(data, pos, mask_marker=False)
        if not eid:
            break
        elem_id, pos = eid
        esize = _read_vint(data, pos, mask_marker=True)
        if not esize:
            break
        size, pos = esize
        # Unknown size (all 1-bits)
        elem_end = min(end, pos + size)
        if size == (1 << (7 * (pos - eid[1]))) - 1:
            elem_end = end
        yield elem_id, pos, elem_end
        if elem_end <= pos and size != 0:
            break
        pos = elem_end


def _ebml_uint(data: bytes, start: int, end: int) -> int:
    val = 0
    for b in data[start:end]:
        val = (val << 8) | b
    return val


def _ebml_float(data: bytes, start: int, end: int) -> float | None:
    chunk = data[start:end]
    if len(chunk) == 4:
        return struct.unpack(">f", chunk)[0]
    if len(chunk) == 8:
        return struct.unpack(">d", chunk)[0]
    return None


def _parse_webm(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    result: dict[str, Any] = {
        "container": "webm",
        "size_bytes": size,
        "width": None,
        "height": None,
        "display_width": None,
        "display_height": None,
        "display_aspect": None,
        "duration": None,
        "fps_num": None,
        "fps_den": None,
        "vfr": False,
        "frame_count": None,
        "codec": None,
        "color": None,
        "has_edit_list_offset": False,
        "parse_error": None,
    }
    # Read header + up to 2 MB to reach Segment/Info/Tracks (which precede Clusters in standard files).
    with path.open("rb") as fh:
        data = fh.read(min(size, 2 * 1024 * 1024))
    if len(data) < 4 or data[:4] != EBML_MAGIC:
        result["parse_error"] = "missing EBML/WebM header"
        return result

    timecode_scale = 1_000_000
    raw_duration: float | None = None

    for eid, start, end in _iter_ebml_elements(data, 0, len(data)):
        if eid == 0x1A45DFA3:  # EBML Header
            for hid, hs, he in _iter_ebml_elements(data, start, end):
                if hid == 0x4282:  # DocType
                    doc = data[hs:he].rstrip(b"\x00").decode("ascii", errors="ignore")
                    if doc:
                        result["container"] = doc
        elif eid == 0x18538067:  # Segment
            for sid, ss, se in _iter_ebml_elements(data, start, end):
                if sid == 0x1549A966:  # Info
                    for iid, is_, ie in _iter_ebml_elements(data, ss, se):
                        if iid == 0x2AD7B1:  # TimecodeScale
                            timecode_scale = _ebml_uint(data, is_, ie) or 1_000_000
                        elif iid == 0x4489:  # Duration
                            raw_duration = _ebml_float(data, is_, ie)
                elif sid == 0x1654AE6B:  # Tracks
                    for tid, ts, te in _iter_ebml_elements(data, ss, se):
                        if tid != 0xAE:  # TrackEntry
                            continue
                        track_type = 0
                        codec_id = None
                        default_dur = 0
                        vid: dict[str, Any] = {}
                        for fid, fs, fe in _iter_ebml_elements(data, ts, te):
                            if fid == 0x83:
                                track_type = _ebml_uint(data, fs, fe)
                            elif fid == 0x86:
                                codec_id = data[fs:fe].decode("ascii", errors="ignore")
                            elif fid == 0x23E383:
                                default_dur = _ebml_uint(data, fs, fe)
                            elif fid == 0xE0:  # Video
                                for vid_id, vs, ve in _iter_ebml_elements(data, fs, fe):
                                    if vid_id == 0xB0:
                                        vid["width"] = _ebml_uint(data, vs, ve)
                                    elif vid_id == 0xBA:
                                        vid["height"] = _ebml_uint(data, vs, ve)
                                    elif vid_id == 0x54B0:
                                        vid["display_width"] = _ebml_uint(data, vs, ve)
                                    elif vid_id == 0x54BA:
                                        vid["display_height"] = _ebml_uint(data, vs, ve)
                                    elif vid_id == 0x55B0:  # Colour
                                        col: dict[str, Any] = {}
                                        for cid, cs, ce in _iter_ebml_elements(data, vs, ve):
                                            if cid == 0x55B1:
                                                col["matrix"] = _ebml_uint(data, cs, ce)
                                            elif cid == 0x55B9:
                                                rng = _ebml_uint(data, cs, ce)
                                                col["full_range"] = True if rng == 2 else (False if rng == 1 else None)
                                            elif cid == 0x55BA:
                                                col["transfer"] = _ebml_uint(data, cs, ce)
                                            elif cid == 0x55BB:
                                                col["primaries"] = _ebml_uint(data, cs, ce)
                                        if col:
                                            vid["color"] = col
                        if track_type == 1 and result["width"] is None:
                            result["codec"] = codec_id
                            result.update(vid)
                            if default_dur > 0:
                                frac = _reduce_fraction(1_000_000_000, default_dur)
                                if frac:
                                    result["fps_num"], result["fps_den"] = frac
                elif sid == 0x1F43B675:  # First Cluster reached
                    break

    if raw_duration is not None and raw_duration > 0:
        result["duration"] = round((raw_duration * timecode_scale) / 1e9, 6)

    w = result["width"]
    h = result["height"]
    if w and h:
        dw = result.get("display_width")
        dh = result.get("display_height")
        if dw and dh:
            result["display_aspect"] = round(dw / dh, 6)
        else:
            result["display_aspect"] = round(w / h, 6)
    else:
        result["parse_error"] = "no video track found in WebM/Matroska header"
    return result


def inspect_video(path: Path) -> dict[str, Any]:
    """Inspect a direct video file and return container, geometry, timing, and color metadata."""
    size = path.stat().st_size
    with path.open("rb") as fh:
        magic = fh.read(16)
    ext = path.suffix.lower()
    if len(magic) >= 4 and magic[:4] == EBML_MAGIC:
        return _parse_webm(path)
    if len(magic) >= 8 and magic[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"):
        return _parse_mp4(path)
    if ext in (".webm", ".mkv"):
        return _parse_webm(path)
    if ext in (".mp4", ".m4v", ".mov"):
        return _parse_mp4(path)
    return {
        "container": ext.lstrip(".") or "unknown",
        "size_bytes": size,
        "width": None,
        "height": None,
        "display_width": None,
        "display_height": None,
        "display_aspect": None,
        "duration": None,
        "fps_num": None,
        "fps_den": None,
        "vfr": False,
        "frame_count": None,
        "codec": None,
        "color": None,
        "has_edit_list_offset": False,
        "parse_error": "unrecognized video container header",
    }


def compare_video_metadata(original: dict[str, Any], candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Compare container metadata across versions and return neutral, blinded warning entries.

    Warnings never reveal encoder names, filenames, codecs, or file sizes.
    """
    all_meta = [original, *candidates]
    warnings: list[dict[str, str]] = []

    if any(m.get("parse_error") for m in all_meta):
        warnings.append(
            {
                "code": "container_unreadable",
                "severity": "error",
                "message": "Container headers could not be parsed for at least one version; playback may fail.",
            }
        )

    dims = {(m["width"], m["height"]) for m in all_meta if m.get("width") and m.get("height")}
    if len(dims) > 1:
        dim_list = ", ".join(f"{w}x{h}" for w, h in sorted(dims))
        warnings.append(
            {
                "code": "dimensions_mismatch",
                "severity": "warning",
                "message": f"Versions differ in resolution ({dim_list}); inspect scaling carefully.",
            }
        )

    aspects = [m["display_aspect"] for m in all_meta if m.get("display_aspect")]
    if len(aspects) > 1:
        lo, hi = min(aspects), max(aspects)
        if lo > 0 and (hi - lo) / lo > 0.01:
            warnings.append(
                {
                    "code": "aspect_mismatch",
                    "severity": "warning",
                    "message": "Versions differ in display aspect ratio.",
                }
            )

    fps_vals = [
        m["fps_num"] / m["fps_den"]
        for m in all_meta
        if m.get("fps_num") and m.get("fps_den")
    ]
    frame_interval = (1.0 / max(fps_vals)) if fps_vals else (1.0 / 24.0)
    if len(fps_vals) > 1:
        lo_f, hi_f = min(fps_vals), max(fps_vals)
        if lo_f > 0 and (hi_f - lo_f) / lo_f > 0.01:
            warnings.append(
                {
                    "code": "fps_mismatch",
                    "severity": "warning",
                    "message": "Versions differ in nominal frame rate; stepping and playback sync may not align.",
                }
            )

    durations = [m["duration"] for m in all_meta if m.get("duration") is not None]
    if len(durations) > 1:
        diff = max(durations) - min(durations)
        tol = max(0.05, 1.5 * frame_interval)
        if diff > tol:
            warnings.append(
                {
                    "code": "duration_mismatch",
                    "severity": "warning",
                    "message": f"Versions differ in duration by {diff:.3f} s; timelines may drift or end early.",
                }
            )

    if any(m.get("vfr") for m in all_meta):
        warnings.append(
            {
                "code": "vfr_detected",
                "severity": "warning",
                "message": "Variable frame rate timing detected; frame stepping is approximate.",
            }
        )

    if any(m.get("has_edit_list_offset") for m in all_meta):
        warnings.append(
            {
                "code": "edit_list_offset",
                "severity": "warning",
                "message": "Non-zero container edit list detected; browsers may start streams on different frames.",
            }
        )

    colors = [m["color"] for m in all_meta if m.get("color")]
    if any((c.get("transfer") in HDR_TRANSFERS) for c in colors):
        warnings.append(
            {
                "code": "hdr_detected",
                "severity": "warning",
                "message": "HDR transfer metadata detected; browsers may tone-map versions inconsistently. Prefer a common SDR render.",
            }
        )
    if len(colors) > 1:
        sigs = {
            (c.get("primaries"), c.get("transfer"), c.get("matrix"), c.get("full_range"))
            for c in colors
        }
        if len(sigs) > 1:
            warnings.append(
                {
                    "code": "color_mismatch",
                    "severity": "warning",
                    "message": "Color metadata (primaries, transfer, matrix, or range) differs between versions.",
                }
            )

    return warnings
