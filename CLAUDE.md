# CLAUDE.md — checleaner

Photos of instax mini prints (chekis) lying on a desk, shot with a Pixel. Two jobs:
make the whites and blacks consistent across the whole collection, and — for photos
holding a single print — deskew, crop and rotate it upright.

Read `docs/PIPELINE.md` before changing any of the maths. Read `docs/HISTORY.md`
for what has already been processed and what the numbers came out at.

## Layout

```
checleaner/
  checleaner.py          batch CLI (desktop) — the reference implementation
  checleaner.html        single-file phone app, same pipeline ported to JS
  focusmerge.html        single-file phone page for tools/focusmerge.py — a
                           separate page, not a mode of the app (see below)
  glaremerge.html        phone page that runs tools/glaremerge.py itself, in the browser
  CLAUDE.md              this file
  README.md              project overview
  docs/PIPELINE.md       the algorithm, why each step is the way it is
  docs/HISTORY.md        every batch processed, with before/after measurements
  tools/detect.py        fast detection-only preview for named files (no colour pass)
  tools/webdetect.py     the same, for checleaner.html — drives the page under Playwright
  tools/orientcheck.py   scores an orientation estimator against report.csv's own answers
  tools/focusmerge.py    merges several shots of one unmoved layout into one, keeping
                           whichever frame is in focus where — run by hand, before a run
  tools/glaremerge.py    merges several shots from different angles into one that is
                           straight-on with no reflections — same idea, by hand
  tools/webfocus.py      the same, for focusmerge.html — drives the page under Playwright
  tools/webglare.py      the same, for glaremerge.html; --desktop measures it against the tool
  tools/build_opencv.sh  builds web/opencv_python-*.whl; only for a new Pyodide
  tests/_harness.py      the skip and standalone runner the suites share
  tests/test_pipeline.py regression tests for checleaner.py
  tests/test_web.py      the same, for checleaner.html — drives the page under Playwright
  tests/test_focusmerge.py  regression tests for tools/focusmerge.py
  tests/test_glaremerge.py  regression tests for tools/glaremerge.py
  tests/test_webfocus.py    the same, for focusmerge.html — drives the page under Playwright
  tests/test_webglare.py    what is glaremerge.html's own: loading, wording, saving, memory
  web/                   PWA assets (manifest, service worker, icons) for the hosted app
  web/face_detection_yunet_2023mar.onnx  the face model, MIT, identical to checleaner.py's
  web/piexif-1.1.3-py2.py3-none-any.whl  EXIF for glaremerge.html, MIT, the wheel from PyPI
  web/opencv_python-4.11.0.86-*.whl  OpenCV for glaremerge.html, Apache 2, fast and small
  .github/workflows/pages.yml  publishes the phone pages to GitHub Pages over HTTPS
  chekis/                source photos, gitignored — never committed
    main/                 most photos land here
      raw/                  shots superseded by a focusmerge output — kept, not run
    <other>/               ad hoc structure for a specific shoot, e.g. rancheki,
                            sova_song_chekis — created as needed, not a fixed set
```

Source photos are never modified in place. Output goes to `balanced/` (and
`review/` for the CLI) inside each batch folder, keeping the original filename.

**A batch is exactly the loose image files in the folder.** `run()` does one
non-recursive `os.listdir`, so `balanced/`, `review/` and `raw/` are invisible to
it — moving a photo into a subfolder is how you take it out of a run without
deleting it. Nothing prunes an output whose source has left, though: the old
`balanced/` copy stays and its `report.csv` row disappears, so delete it by hand
as part of the move.

## Running

```bash
pip install numpy opencv-python pillow scipy piexif
python3 checleaner.py chekis/main/            # -> balanced, review, report.csv inside it
python3 checleaner.py chekis/main/ --dry-run  # measure and report, write nothing
python3 checleaner.py chekis/main/ --force    # reprocess everything, not just new files
```

A file already in `balanced/` or `review/` is skipped, and its `report.csv` row
is reused — the pipeline is deterministic, so redoing it would give the same
bytes. Drop new photos in and rerun; only those get processed (~0.5 s each in
a big batch, a second or so in a small one). `--jobs` sets how many are worked on at
once (default 8) and never changes the output. **Pass `--force` after a code or calibration
change**, or the old outputs stand.

`report.csv` records every measurement and flag, including for files that passed
— check it rather than assuming a clean run means clean output. `dest` says which
folder a file landed in; `review/report.txt` lists just the flagged files and why.
Flags listed in `REVIEW_NOTES` are **notes**: recorded, but the file still goes to
`balanced/`. Read `docs/PIPELINE.md` § 7 before promoting or demoting one — the
answer comes from looking at what actually fired, not from taste.

### Iterating on detection

Don't rerun the batch to see a geometry change. `tools/detect.py <files…>` gives
run()'s single/single?/multi verdict in under a second each, from the same
`classify()` and thresholds:

- `--crop DIR` writes the oriented crop of each single-card hit, to eyeball.
- `--sheen` prints the numbers behind `CARD_EDGE_SHARP`: each paper piece's edge
  sharpness and the trimmed box. A crop can't tell you whether that threshold is
  right — card and sheen both yield a plausible rectangle — so read the gap. It
  is also the ground truth the JS port is calibrated against.

### Driving the phone pages

The pages open directly in a browser; there is no build step.
`tools/webdetect.py` drives `checleaner.html` under Playwright, and
`tools/webfocus.py` and `tools/webglare.py` do the same for the two merge pages. Playwright is dev-only:
`pip install playwright && playwright install chromium`.

```bash
python3 tools/webdetect.py chekis/main/*.jpg              # sweep, one line each
python3 tools/webdetect.py --csv before.csv chekis/main/*.jpg
python3 tools/webdetect.py --csv after.csv --compare before.csv chekis/main/*.jpg
python3 tools/webdetect.py --save /tmp/js <files…>        # write the corrected frames
python3 tools/webdetect.py --serve <files…>              # over http, not file://
```

- **Sweep with `--compare` before and after changing a JS threshold.** They are
  calibrated against the app's own pixels and can't be reasoned about from the
  Python side. It has reported "nothing changed" for deliberate changes more than
  once, which is why it tracks dimensions, white, gain and a luminance thumbprint
  as well as labels. Assume the next blind spot exists.
- **`--serve` is the only way to exercise content reorientation.** `file://` is an
  opaque origin that can fetch neither the face runtime nor the model.
- **The page has three terminal states, not one**: done, "couldn't measure white
  and black levels", and thrown. It also swallows JS exceptions while still
  showing a result. `webdetect.py` waits on all three and reports page errors
  loudly; it only reports, and the assertions live in `tests/test_web.py`.

### Tests

`python3 tests/test_<name>.py` or `pytest tests/`. The first is several times faster:
it runs tests side by side (`-j`), and takes parts of names to run only those. Run one
suite at a time, they are sized to fill the computer. Run the matching suite after any
change to the maths, not just the geometry. Fixtures are synthetic, because the
real photos are personal and gitignored; an opt-in tier also asserts on
`chekis/main/` when it is present and skips otherwise.

- **Passing Python tests say nothing about the pages.** Each page is a separate
  implementation with its own calibration, so each has its own suite. Those need
  Playwright and skip cleanly without it.
- **Where two implementations legitimately differ, the test pins the difference**,
  so closing a gap fails it and gets the note updated.
- **A test nobody has watched fail is not yet a test.** Break the thing it guards
  and confirm it fires (`docs/HISTORY.md`, 2026-08-24).

## Merging several shots

When several shots of the *same, unmoved* layout exist, `tools/focusmerge.py`
combines them into one frame that is in focus everywhere, which then goes through
a normal run as an ordinary input. Method and constants: `docs/PIPELINE.md`
§ Merging several shots.

```bash
python3 tools/focusmerge.py <shot1>.jpg <shot2>.jpg -o merged.jpg
python3 tools/focusmerge.py <shot*>.jpg --check        # align and report, write nothing
```

- Nothing in a folder records that files are the same arrangement, so it has to be
  told, and it has to run **before** the colour pass.
- Its one silent failure is a print that *moved* between shots. That is checked for
  and reported. Believe the warning; it does not fire idly.
- **Adopting a merge** means the batch holds it *instead of* its inputs, or the
  same prints get balanced repeatedly and one shoot gets several votes in the desk
  median. Move the originals to `<batch>/raw/`, delete their old `balanced/`
  copies, and don't reuse an input's filename (`002232944.MERGE.jpg`): done-ness is
  checked by name, so a reused one is skipped in silence.
- Tests that want the originals go through `_merged_source()` in
  `tests/test_focusmerge.py`, which looks in `raw/` first.

**For reflections rather than focus, use `tools/glaremerge.py`** — same CLI, same
adoption steps, shots from *different angles* in any order and any way up. It also
straightens the perspective. `docs/PIPELINE.md` § Removing reflections.

- **Never let sharpness pick between shots that glare.** Lit gloss is the sharpest
  thing in the frame. The order is reflection, glitter, focus, and the caps in the
  constants enforce it.
- It shares focusmerge's `align()`; run both suites after touching that.

`glaremerge.html` is glaremerge on the phone, and **not a port: it runs the same
`.py` files**, in Pyodide. `docs/PIPELINE.md` § On the phone: `glaremerge.html`.

- A change to the tool is a change to the page, live on the next push. Run
  `tests/test_webglare.py` too: OpenCV is older there (4.11), and there are no threads.
- **It runs in three workers at once, each going through all of `merge()`.** Work per shot
  goes through `_each`, work per row through `_by_rows`; what is outside them must come out
  the same in every worker, and `_each`'s function must return what it made, as a side
  effect happens in one worker only.
- **Nothing `glaremerge.py` imports may need more than numpy and OpenCV.** Whatever else
  `checleaner.py` imports at the top is stubbed out in the page.
- Memory is its limit (2.8 GB for four shots), so watch what a change does to the peak.
- It only works over http, so drive it with `tools/webglare.py`, not from `file://`.
- The Pyodide version is pinned in the page and in `web/sw.js`. Change both, and rebuild
  OpenCV for it (`tools/build_opencv.sh`).

`focusmerge.html` is the same job as focusmerge on the phone:

- **It is a separate page on purpose; do not fold it into `checleaner.html`.** The
  app works on a 1100 px copy, and defocus does not survive that.
- **It is a page of the Checleaner PWA, not a second app.** It links the same
  `manifest.webmanifest` and is reached from that manifest's `shortcuts` and a link
  at the foot of each page. A second manifest was tried and declined; see
  `docs/HISTORY.md`, 2026-09-03.
- **It is not the same algorithm** (ORB, not SIFT). Past about a 5× sharpness ratio
  between frames it must *refuse* rather than merge what it could not line up; a
  test pins that. Read `docs/PIPELINE.md` § On the phone before touching it.
- **The EXIF helpers are duplicated** from `checleaner.html`, as there is no build
  step to share them. Change one copy, change both.
- `?debug` on the URL keeps the aligned frames for calibration.

## Hosting

`.github/workflows/pages.yml` publishes `checleaner.html` as the GitHub Pages site
root, with the two merge pages, the Python that `glaremerge.html` runs and the `web/` PWA
assets beside it. **The workflow
copies, it doesn't fork**: edit the files at the repo root, never a published copy.
The PWA parts (install, offline cache, Android share target) disable themselves off
http/https, which is why the tools can drive the local files directly.

## The two implementations

`checleaner.py` is the reference; `checleaner.html` is a nearly complete port.
`MULTI_WINDOWS`, `CARD_EDGE_SHARP` and `TILT_COHERENCE` are calibrated against the
app's own pixels, not copied — canvas decoding isn't `cv2`'s. Two things are
desktop-only:

- **Desk matching never can be ported.** Its target is a folder-wide median and the
  app sees one photo at a time. Not a gap to close.
- **Content reorientation is off on `file://`**, where the app keeps its manual ⟲/⟳
  buttons. Hosted, it works.

**The app's script is in two parts.** `<script id="maths">` is also what its background
threads load, so nothing in it may touch the DOM at load; the page itself is the second
script. The threads hold one photo at a time, which is why `runFile()` queues.

**Two cheaper routes to reorientation failed; don't re-propose them.** The browser's
own `FaceDetector` never shipped unflagged, and per-print border asymmetry is a coin
flip on merged blobs (`tools/orientcheck.py`; `docs/HISTORY.md`, 2026-08-24). The
second becomes worth retrying only if the split-prints next step lands.

## Invariants — do not change casually

- **White target 238.8, black target 2.2** (sRGB, 0–255), absolute rather than
  per-folder, and the same in both implementations. Every batch is calibrated to
  them, so changing them silently de-matches the entire library.
- **The white anchor is measured on the prints' own paper**, not the whole frame
  (§ 1), so detection has to run *before* the colour pass. Otherwise a background
  brighter than the paper silently becomes the white reference. **Black stays
  frame-wide**: the 2.2 calibration depends on the desk's shadow.
- **All colour maths happens in linear light.** Gamma-space gain skews midtones.
- **instax mini is 54 × 86 mm** → aspect 1.5926, output 1800 × 2867.
- **Desk matching is secondary and damped** (§ 2: strength 0.5, `DESK_CLAMP` =
  [0.86, 1.16]) and must never drag the prints' colour around. A background the
  clamped curve can't reach is a different surface and opts out
  (`desk_match=foreign`). Keep that test relative to the batch — never hardcode what
  walnut looks like.
- **Scope is fronts.** Backs were handled once as an exception (`docs/PIPELINE.md`);
  the current code does not support them.
- **Multi-print reorientation is conservative by design** (§ 6). Its whole job is to
  never turn a frame that was already right, so do not loosen `content_rotation()`'s
  margin to catch a few more. It must stay a no-op when the model is missing.
- **`--multi-windows` (7) and `--card-windows` (8) are separate on purpose** (§ 3).
  Overruling a *confident* card fit needs more evidence, because that mistake
  refuses to crop a real print. Do not collapse them. **The app keeps one threshold
  (6) and cannot have the split**: its real rows and genuine singles interleave on
  the count, so raising the bar for confident fits warps a row into a card. Don't
  "finish the port".
- **The sheen-free box is a second opinion in `detect_print`, never a replacement**
  (§ 3). `single_fit()` tries it only when the blob's *aspect* is what failed.
  Loosening that to any failure turned a real 3-print row into a single card.
- **`paper_only` comes after it, and only as a last resort** (§ 3). Its guards (four
  corners, the cut part dim and without a photo window) are what stop it cropping to
  the best-lit print of a pair. Don't drop one because the library never trips it.
- **Frame tilt comes from the prints' own edges** (`_edge_dirs`, § 6), not from a
  rectangle fitted to the blob and not from the photo windows. Both alternatives
  fail silently on real photos, and remain only as fallbacks behind
  `TILT_COHERENCE`.
- **The detection thresholds are calibrated against the real library, not guessed**
  (§ 3) — `PRINT_FILL`, `CARD_OPP_MIN`/`CARD_AREA_MIN`/`CARD_SOLIDITY_MIN`,
  `MULTI_WINDOWS`, `CARD_WINDOWS`, `PAPER_HALO`, `TILT_COHERENCE`, and `--aspect-hi`
  (1.64, with real singles topping out at 1.631). Several gaps are only a few points
  wide. Before moving one, sweep `chekis/main/` and check what reclassifies — the
  failure is silent: a pile cropped as a card comes out mangled, with nothing flagged.

Section numbers are `docs/PIPELINE.md`'s.

## Conventions

- Match the existing docstring style: say *why*, not *what*. Several comments
  record a failure mode that cost real debugging — do not strip them.
- New confidence checks route to `review/` with a human-readable reason. Never
  silently drop or truncate work; if coverage is bounded, say so in the output.
- Verify changes by measuring, not by eyeballing thumbnails. The measurement
  snippet in `docs/PIPELINE.md` reproduces the numbers quoted in `docs/HISTORY.md`.
- When a crop looks wrong, check for mirroring first — see the winding gotcha.
- **Name a photo by the time part of its filename only** — `012024586`, not
  `PXL_YYYYMMDD_012024586.MP.jpg` — in comments, docs and commit messages. The
  time is unique across the whole library, so the date and extension are twenty
  characters of noise in a sentence already dense with numbers. Add the folder
  (`rancheki/053951339`) when the batch matters. Tests resolve these through
  `_photo()` in `tests/test_pipeline.py`; runnable example commands keep a
  `<file>.jpg` placeholder rather than a real dated path.

## Next steps, roughly in order of value

1. **Split multi-print photos into separate crops.** Still balanced as one
   image even after alignment. The detector already returns every blob
   (`detect_all_prints()`); the work is handling prints that touch and merge
   into one blob.
