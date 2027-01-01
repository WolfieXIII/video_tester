# Video tester

Compare video encoders **blind**, frame-by-frame or in synchronized playback, directly in a browser.

Give `video_tester.py` a folder of scenes containing each scene's `original` and one or more `ENCODER@SETTING` candidates. It builds a self-contained offline folder (`index.html` plus neutral local assets) that anyone can double-click and run with no server, no network, no installation, and no external codecs or accounts.

![Blind video comparison viewer in split-screen wipe mode](docs/screenshot.png)

## Quick start

Requires Python 3.10+ (standard library only) and a web browser.

```sh
python video_tester.py example --open
```

Build a comparison from your own clips with a custom output folder and title:

```sh
python video_tester.py clips --out review --title "Which looks closer?"
```

To share a test with another reviewer, send them the generated output folder (`page/` or `review/`). They can unzip or copy it anywhere and open `index.html` directly offline.

## Controls

The viewer starts **paused** with **sound off**. Candidate audio remains muted throughout so audio differences cannot bias visual judgments.

| Control / Key | Action |
|---|---|
| `Space` | Play / pause |
| `1` | Switch to **Original** |
| `2` – `9` | Switch to candidate **A** – **H** |
| `Up` / `Down` | Cycle through all versions (reaches candidates beyond `9`) |
| `Left` / `Right` | Step backward / forward one frame (`exact` for PNG sequences, `approx.` for video files) |
| `W` | Toggle draggable split-screen **Wipe** (also keyboard-adjustable via Left/Right when handle is focused) |
| `S` | Toggle synchronized **Side-by-side** view |
| `X` | Swap Left and Right versions in Wipe / Side-by-side |
| `[` / `]` | Set **Loop In** / **Loop Out** points at the current playhead |
| `R` | Reset playhead to start (or Loop In) |
| `0` | Reset pan and zoom to **Fit** |
| `+` / `-` or scroll wheel | Zoom in / out (or use **Fit**, **1:1**, **200%**, **400%**, **800%** presets) |
| Drag on stage | Pan across zoomed views (pan and zoom stay locked across all versions) |
| `F` | Toggle **Fullscreen** (keeps transport, switching, and zoom controls inside fullscreen) |

- **Any pair in Wipe or Side-by-side:** use the **L** and **R** selectors to compare Original against any candidate, or any two candidates against each other.
- **Timestamped observations:** type a note and click **Pin note** (or press `Enter`) to attach it to the current frame/time and comparison mode. Clicking a pinned timestamp jumps the playhead back to that moment.
- **Lock and Delayed reveal:** voting locks the trial before revealing identities. Enable **Delayed reveal** for group sessions to keep all encoder names hidden until you click **Reveal all locked**.

## Input folder layout

One folder per scene inside your `clips` directory. Names are sorted naturally (`4 Mbps` before `10 Mbps`, `pan 2` before `pan 10`) and treated strictly as data. Source files are copied byte-for-byte with neutral asset names; input folders are never modified and unrelated files (such as `notes.txt`) are ignored.

### Mode 1: Direct video files (`.mp4`, `.webm`, `.m4v`, `.mov`, `.mkv`, `.ogv`)

```text
clips/
  pan/
    original.mp4
    alpha@4 Mbps.mp4
    beta@4 Mbps.webm
    alpha@8 Mbps.mp4
```

- Encoders sharing a `SETTING` after `@` form one blind trial (`alpha` vs `beta` at `4 Mbps`).
- An omitted setting (for example `alpha.mp4`) forms its own group.
- Never infer actual codec or bitrate from a filename label; labels are treated as opaque names.
- Built-in container inspection (pure Python, no `ffprobe`) checks MP4 and WebM dimensions, display aspect ratio, duration, frame rate, VFR hints, edit lists, and HDR/color metadata, flagging neutral warnings before scoring without revealing encoder or codec names.

### Mode 2: Exact PNG frame sequences (codec-independent)

```text
clips/
  fence/
    timing.json
    original/
      000000.png
      000001.png
    alpha@4 Mbps/
      000000.png
      000001.png
    beta@4 Mbps/
      000000.png
      000001.png
```

`timing.json` specifies the scene's rational frame rate using positive integers:

```json
{
  "fps_num": 30000,
  "fps_den": 1001
}
```

- Every version in a scene must have identical consecutive integer frame indices (0-based or 1-based), identical PNG dimensions, and valid PNG headers.
- Every view is displayed from one shared frame index, waiting for all visible images to decode before advancing, with a rolling decode cache that releases old scenes when changing trials.
- This route lets reviewers compare H.264, H.265/HEVC, AV1, VP9, and other encoders identically in any browser even when the browser lacks a decoder for one of the codecs.

## Preparing fair comparisons

Use consistent decoding, color conversion, scaling, cropping, and timeline alignment before running a blind test. Exact frame indexing guarantees synchronized display of matching indices, but it **cannot prove** that the preparer aligned the source and encoded timelines.

### Decoding encoded clips to aligned SDR PNG frames with `ffmpeg`

```sh
# 1. Decode the reference and each candidate with identical color matrix, range, and crop
ffmpeg -i original.mp4 -start_number 0 -vf "scale=in_color_matrix=bt709:in_range=tv:out_range=full,format=rgb24" clips/scene/original/%06d.png
ffmpeg -i x264_4m.mp4  -start_number 0 -vf "scale=in_color_matrix=bt709:in_range=tv:out_range=full,format=rgb24" "clips/scene/x264@4 Mbps/%06d.png"
ffmpeg -i x265_4m.mp4  -start_number 0 -vf "scale=in_color_matrix=bt709:in_range=tv:out_range=full,format=rgb24" "clips/scene/x265@4 Mbps/%06d.png"
ffmpeg -i av1_4m.mp4   -start_number 0 -vf "scale=in_color_matrix=bt709:in_range=tv:out_range=full,format=rgb24" "clips/scene/av1@4 Mbps/%06d.png"

# 2. Write timing.json matching the source rational frame rate
printf '{"fps_num": 24000, "fps_den": 1001}\n' > clips/scene/timing.json
```

### Guidance for fair visual comparisons

- **Color conversion and range:** Explicitly tag and decode every version with the same color primaries, transfer, matrix (for example BT.709), and range (limited/TV vs full). A TV-vs-full range mismatch causes obvious contrast shifts that overwhelm real compression differences.
- **HDR treatment:** Browsers differ substantially in HDR (PQ/HLG) tone-mapping across engines and GPUs. For critical comparisons, render all versions through one consistent SDR tone-mapping pipeline before testing.
- **Matching crops and resolution:** Keep matching crops and aspect ratios. When comparing different resolutions intentionally (e.g., 720p vs 1080p), expect a geometry warning; `video_tester` never silently transcodes or alters one candidate behind the scenes.
- **Frame alignment:** Some encoders emit B-frame edit lists (`elst`) or leading delay frames that shift direct playback by 1–2 frames across browsers. Verify cuts and numbered markers after decoding, or use prepared PNG frames for frame-exact alignment.
- **Blinding limit:** Candidates are shuffled independently per trial and hidden from all visible text, tooltips, ARIA labels, and neutral asset paths until reveal. Because the distributed folder runs completely offline on local files, anyone who inspects the packaged files or page source on disk can discover the mapping.

## Known browser limits

- **Direct video seeking and stepping are approximate:** HTML `<video>` seeking depends on browser demuxers and keyframe placement. Direct video mode labels stepping and frame readouts as `approx.`, waits for all active streams to finish seeking before switching, pauses all streams together on stalls, measures displayed frame times with `requestVideoFrameCallback` where supported, and pauses to resynchronize if drift exceeds one known frame interval. If synchronization cannot be recovered—or if a browser cannot decode a codec (for example HEVC in browsers without a system HEVC decoder)—the trial is marked **unscorable (invalid)** and excluded from totals while decodable versions stay inspectable.
- **Offline `file://` clipboard access:** Some browsers restrict `navigator.clipboard.writeText` on `file://` pages. When blocked, clicking **Copy TSV** reveals a pre-selected TSV text box for manual copy.
- **In-memory results:** Answers and observations are kept strictly in browser memory (no cookies, local storage, network calls, or telemetry). A page-close confirmation warns before discarding unsaved results.
- **Platform verification gap:** Automated browser checks have been run on Windows (Edge, Firefox) and Linux (Chrome). macOS / Safari was not available on the test host and should be spot-checked if targeting Safari users directly.

## Result export format

- **Copy TSV** copies tab-separated rows with columns:
  `trial_order`, `scene`, `setting`, `status`, `letter_mapping`, `choice_label`, `choice_encoder`, `note`, `position_s`, `position_frame`, `comparison_mode`, `timing_warnings`.
- **Download JSON** saves a structured report (`schema_version: 1`) containing `summary` totals (globally and `by_setting`) plus per-trial `letter_mapping`, `choice_label`, `choice_encoder`, `observations`, `position`, `comparison_mode`, and `timing_warnings`.
- **Distinct outcome accounting:** `voted` (encoder chosen), `tie` (`No visible difference`), `skip` (`Skip`), and `invalid` (`invalid_excluded`) are always tracked separately. A skip is never counted as a tie, and invalid/unscorable trials are excluded from scored totals.

## The shipped synthetic example

`example/` is generated entirely with the Python standard library via `generate_example.py` and licensed under MIT:

- `pan-fence`: a 36-frame (`24 fps`, `480x270`) panning fine vertical picket fence, fine diagonal/checkerboard test patch, smooth dark gradient sky, sharp lettering, numbered moving alignment marker (`00`–`35`), and a hard scene cut at frame `18` to a dark radial shadow gradient with moving resolution bars.
  - `@low`: three honestly labeled synthetic degradations — `synthetic-blur`, `synthetic-blocks-band` (8×8 block edges + banding), and `synthetic-band` (posterized gradient banding with sharp edges).
  - `@medium`: milder `synthetic-blur` and `synthetic-blocks-band`.
- `alignment-identical`: a 16-frame identical pair (`original` and `identical-copy@check`) spanning a numbered moving marker and hard cut for tie and alignment verification.

Regenerate the example fixtures at any time:

```sh
python generate_example.py
```

## Tests

Run the Python unit test suite (standard library only):

```sh
python -m unittest -v
```

Run the automated headless browser checks (requires Edge, Chrome, or Firefox installed locally):

```sh
python browser_verify.py
```

## License

Everything in this repository—including `video_tester.py`, `media_info.py`, `page.html`, `generate_example.py`, `browser_verify.py`, tests, and the original generated fixtures in `example/`—is licensed under the [MIT License](LICENSE).
