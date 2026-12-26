#!/usr/bin/env python3
"""Regression tests for `checleaner.html`, the phone app.

`tests/test_pipeline.py` pins `checleaner.py`; this pins the port. It builds the
same synthetic fixtures, pushes them through the *real page* under Playwright
(`tools/webdetect.py`), and asserts on what comes back -- classification, crop
geometry, the colour targets measured on the app's own output, the glare rescue,
and orientation.

Two things make this worth having as assertions rather than the by-hand sweep
diffing `webdetect.py --compare` already supports:

- The app's thresholds are calibrated separately from Python's (`MULTI_WINDOWS`,
  `CARD_EDGE_SHARP`; see docs/PIPELINE.md § 3), so "the Python tests pass" says
  nothing about it. Its segmentation doesn't even always produce the same blob
  from the same photo -- a 43-px close bridges a sheen on one decoder's pixels
  and not on the other's.
- A sweep diff only reports what *moved*. It cannot tell you the app was already
  wrong, and it has been blind three separate times to changes that moved no
  field it tracked.

Where the two implementations legitimately differ, the test says so and pins the
difference, so that closing the gap fails here and gets the note updated rather
than leaving a stale claim in the docs.

Needs Playwright (`pip install playwright && playwright install chromium`).
Skips cleanly without it, so it is safe in a default `pytest tests/` run --
though it costs a browser launch and one page load per fixture, a few seconds
each, unlike test_pipeline.py which is pure numpy.

    python3 tests/test_web.py          # standalone
    pytest tests/test_web.py           # or under pytest
"""
import io
import os
import sys
import cv2
import piexif
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import numpy as np

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PIL import Image

from checleaner import measure, orient, to_srgb, ASPECT, build_parser
from _harness import skip, Skip, run_tests
from test_pipeline import (_photo, REAL_REORIENT, REAL_UPRIGHT,
                           make_single, make_single_with_glare,
                           make_single_crushed_black,
                           make_single_with_welded_glare, make_card_on_pale_desk,
                           make_single_on_shiny_wood, make_pair_one_in_shade,
                           make_row, make_signed_row, make_staggered_pile, make_grid,
                           make_flush_grid, add_glare)

# The app's own output canvas is a fixed size; checleaner.py reaches the same
# one through --width, so take it from the CLI's default rather than restating it.
OUT_W = build_parser().parse_args(["."]).width
OUT_H = round(OUT_W * ASPECT)

# a HEAD-ish probe of the pinned runtime, so a missing network skips the face
# tests rather than failing them
ORT_PROBE = "https://cdn.jsdelivr.net/npm/onnxruntime-web@1.17.3/dist/ort.min.js"

try:
    from tools.webdetect import run as drive_page
except ImportError:                                    # dev-only dependency
    drive_page = None


def make_keystoned(frame_w=1200):
    """The plain card seen at an angle, its far end 2.5% narrower than its near one.
    Much past that CARD_OPP_MIN stops believing it is one card."""
    img = make_single(frame_w)
    h, w = img.shape[:2]
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dx = w * 0.02
    dst = np.float32([[dx, 0], [w - dx, 0], [w, h], [0, h]])
    return cv2.warpPerspective(img, cv2.getPerspectiveTransform(src, dst), (w, h),
                               borderMode=cv2.BORDER_REPLICATE)


def make_single_busy_picture(frame_w=1200):
    """A pale picture with dark clothes across the middle of its lower half. The
    clothes' edge is far stronger than the picture's own but covers only part of
    the width, which is what stood 022950306 on its head."""
    img = make_single(frame_w).astype(np.float32)
    h, w = img.shape[:2]
    card_h = int(h * 0.62)
    card_w = int(card_h / ASPECT)
    y0, x0 = (h - card_h) // 2, (w - card_w) // 2
    top, bottom = y0 + int(card_h * 0.05), y0 + card_h - int(card_h * 0.16)
    img[top:bottom, x0 + int(card_w * 0.06):x0 + card_w - int(card_w * 0.06)] = (190, 192, 196)
    img[y0 + int(card_h * 0.40):bottom,
        x0 + int(card_w * 0.25):x0 + int(card_w * 0.70)] = (14, 15, 17)
    return img.astype(np.uint8)


def grainy(img):
    """The same frame with a little sensor noise. Paper that is one flat value *is*
    its own 80th percentile, so nothing in it is brighter than that and there is no
    white to measure."""
    noise = np.random.default_rng(4).normal(0, 2, img.shape)
    return np.clip(img + noise, 0, 255).astype(np.uint8)


def make_grid_against_the_edge():
    """The grid cut off flush with its top row, so every crop is lopsided and the
    page has to leave the photo whole."""
    img = make_grid()
    rows = np.where((img.min(axis=2) > 180).mean(axis=1) > 0.05)[0]
    return img[rows[0] + 2:]


# One frame each, named by what it is testing. `make_row` sizes its cards off
# the frame *height*, so two is as many as fit -- three would run off the edge.
WEB_FIXTURES = {
    "single":            lambda: make_single(),
    "single_upsidedown": lambda: make_single(upside_down=True),
    "single_glare":      lambda: make_single_with_glare(),
    "crushed_black":     lambda: make_single_crushed_black(),
    "welded_glare":      lambda: make_single_with_welded_glare(),
    "pale_desk":         lambda: make_card_on_pale_desk()[0],
    "keystoned":         lambda: make_keystoned(),
    "busy_picture":      lambda: make_single_busy_picture(),
    "shiny_wood":        lambda: grainy(make_single_on_shiny_wood()),
    "shade_pair":        lambda: grainy(make_pair_one_in_shade()),
    "blank_pair":        lambda: grainy(make_pair_one_in_shade(light=1.0, picture=False,
                                                             glare=60)),
    "row2":              lambda: make_row(cols=2),
    "row2_glare":        lambda: add_glare(make_row(cols=2)),
    "signed_row":        lambda: make_signed_row(),
    "staggered_pile":    lambda: make_staggered_pile(),
    "grid":              lambda: make_grid(),
    "flush_grid":        lambda: make_flush_grid(),
    "edge_grid":         lambda: make_grid_against_the_edge(),
}

_RESULTS = {}


def results():
    """Every fixture through the page once, cached: {name: (row, output_rgb)}.

    One browser and one page load per fixture is the whole cost of this module,
    so it is paid once here rather than per test. `output_rgb` is the corrected
    frame pulled straight off the canvas, which is what the colour assertions
    measure -- the app's own pixels, not a re-run of the maths.
    """
    if _RESULTS:
        return _RESULTS
    if drive_page is None:
        skip("Playwright not installed (pip install playwright && "
             "playwright install chromium)")
    tmp = tempfile.mkdtemp(prefix="checleaner-web-")
    out = os.path.join(tmp, "out")
    paths = []
    for name, build in WEB_FIXTURES.items():
        path = os.path.join(tmp, name + ".png")
        cv2.imwrite(path, cv2.cvtColor(build(), cv2.COLOR_RGB2BGR),
                    [cv2.IMWRITE_PNG_COMPRESSION, 1])      # quick to write, same pixels
        paths.append(path)
    try:
        rows, errs = drive_page(paths, save=out, quiet=True)
    except Exception as exc:                           # no browser downloaded, etc.
        skip(f"could not drive checleaner.html: {exc}")
    # Page errors are the finding, not a footnote: the app swallows exceptions
    # and still shows a result, so a thrown error looks like a clean run.
    assert not errs, "page errors: " + "; ".join(dict.fromkeys(errs))
    for row in rows:
        name = os.path.splitext(row["file"])[0]
        saved = os.path.join(out, name + ".jpg")
        rgb = np.asarray(Image.open(saved).convert("RGB")) if os.path.exists(saved) else None
        _RESULTS[name] = (row, rgb)
    return _RESULTS


def row(name):
    return results()[name][0]


def output(name):
    rgb = results()[name][1]
    assert rgb is not None, f"{name}: the page produced no output canvas"
    return rgb


# ------------------------------------------------- content reorientation

_HOSTED = {}


def hosted(stamps):
    """Real photos through the app **served over http**, cached: {stamp: row}.

    Content reorientation is the one thing that can't be tested over `file://`:
    an opaque origin can fetch neither the face runtime nor the model, so the
    app declines by design and every turn comes back "-". `webdetect.py --serve`
    assembles the same `_site` the Pages workflow builds and drives that, which
    is also the only way this suite covers what actually ships.
    """
    missing = [s for s in stamps if s not in _HOSTED]
    if missing:
        folder = os.path.join(REPO, "chekis", "main")
        if not os.path.isdir(folder):
            skip("chekis/main not present (photos are gitignored)")
        if drive_page is None:
            skip("Playwright not installed")
        try:                                  # the runtime is a pinned CDN download
            urllib.request.urlopen(ORT_PROBE, timeout=10).read(1)
        except Exception as exc:
            skip(f"onnxruntime CDN unreachable, so the face path can't run: {exc}")
        paths = [_photo(folder, s) for s in missing]
        if any(p is None for p in paths):
            skip("some reorientation reference photos are missing")
        rows, errs = drive_page(paths, quiet=True, serve=True)
        assert not errs, "page errors: " + "; ".join(dict.fromkeys(errs))
        for stamp, row in zip(missing, rows):
            _HOSTED[stamp] = row
    return {s: _HOSTED[s] for s in stamps}


def test_web_stands_sideways_frames_upright():
    """The app's own port of content_rotation(), on the frames whose correct
    turn is known. Same model, same thresholds, same scoring as
    `checleaner.py` -- so the numbers to match are its numbers."""
    rows = hosted([*REAL_REORIENT, *REAL_UPRIGHT])      # all at once: one browser
    for stamp, want in REAL_REORIENT.items():
        got = rows[stamp]["turn"]
        assert got == str(want * 90), \
            f"{stamp}: app turned {got}, checleaner.py turns {want * 90}"


def test_web_leaves_upright_frames_alone():
    """The half that matters more. A frame already upright must not be touched:
    missing a rotation costs one look, inventing one corrupts a photo that was
    right, which is why content_rotation() only turns on a decisive margin."""
    rows = hosted([*REAL_REORIENT, *REAL_UPRIGHT])
    for stamp in REAL_UPRIGHT:
        got = rows[stamp]["turn"]
        assert got in ("-", "0"), f"{stamp}: app turned an upright frame by {got}"


# ------------------------------------------------------------ classification

# What the page's own captions mean, per fixture. `single?` is the near-miss
# band: roughly card-shaped, not confidently one card, so it is levelled rather
# than cropped -- a refusal to warp, not a failure.
WEB_KINDS = {
    "single":            "single",
    "single_upsidedown": "single",
    "single_glare":      "single",          # glare as its own blob, filtered out
    "crushed_black":     "single",          # was no-blob: no black point at all
    "welded_glare":      "single",          # glare welded on, trimmed off
    "pale_desk":         "single?",         # see test_pale_desk_is_not_croppable
    "keystoned":         "single",
    "busy_picture":      "single",
    "shiny_wood":        "single",          # only the brightest-paper look finds it
    "shade_pair":        "multi-aligned",
    "blank_pair":        "multi-aligned",
    "row2":              "multi-aligned",
    "row2_glare":        "multi-aligned",
    "signed_row":        "multi-aligned",
    "staggered_pile":    "multi-aligned",
    "grid":              "single?",
    "flush_grid":        "multi-aligned",    # shape says card; only windows disagree
    "edge_grid":         "single?",
}


def test_web_classifies_every_fixture():
    for name, want in WEB_KINDS.items():
        got = row(name)["kind"]
        assert got == want, f"{name}: page said {got!r}, want {want!r}"


def test_web_never_warps_several_prints_into_one_card():
    """The expensive mistake. A row, a pile or a grid cropped as a single card
    comes out mangled with nothing flagged, so no fixture holding more than one
    print may reach the crop path.

    Asserted on the output's *size*, not on the caption. Every cropped single
    warps to the same canvas, so the size is the fact; the caption is not --
    dropping the solidity gate on purpose warped the grid into a card and the
    page labelled it only "orientation uncertain", which sailed past an earlier
    version of this test that read the verdict.
    """
    for name in ("row2", "row2_glare", "signed_row", "staggered_pile", "grid",
                 "flush_grid", "shade_pair", "blank_pair"):
        r = row(name)
        assert r["kind"] != "single", f"{name} was cropped as one card"
        assert r["size"] != f"{OUT_W}x{OUT_H}", \
            f"{name} came out card-shaped ({r['size']}) whatever the caption said"


def test_web_flush_grid_is_caught_only_by_its_windows():
    """The arrangement that beats every shape test: nine cards laid flush read
    aspect ~1.6, fill 1.0 and solidity 1.0, exactly a clean card's numbers. The
    photo-window count is the only thing between it and being warped into one
    print, so assert both halves -- that the shape really does pass, and that
    the count really does overrule it."""
    r = row("flush_grid")
    assert r["kind"] != "single", "nine flush cards were warped into one print"
    assert (1.53 <= float(r["aspect"]) <= 1.65 and float(r["fill"]) >= 0.93
            and float(r["solidity"]) >= 0.97), \
        (f"fixture no longer beats the shape gate (aspect {r['aspect']}, fill "
         f"{r['fill']}, solidity {r['solidity']}) -- it tests nothing like this")
    # the page prints the count only on the paths that consult it, so a bare "-"
    # here means the crop path was taken -- which the assertion above has ruled out
    assert r["windows"] != "-" and int(r["windows"]) >= 6, \
        f"window count came back {r['windows']!r}; the backstop cannot fire on that"


def test_web_rotation_inverse_actually_inverts():
    """`alignMulti()` maps candidate crops back through the inverse of its own
    rotation to check they stay inside the photo. That inverse had the sign of
    `b` wrong in both the matrix and the offset -- it applied the rotation a
    second time instead of undoing it.

    It hid for months because every tilt in the library is under 2 degrees,
    where the round-trip error is ~14 px and `place()`'s slack absorbs it. A 90
    degree content turn makes it 3605 px and every crop candidate fails to
    place. Checked here as arithmetic rather than through a fixture, because the
    only input that exposes it is one the fixtures don't produce.
    """
    import math
    for deg in (0.216, 45.0, 90.216, 180.0):
        rad = math.radians(deg)
        a, b = math.cos(rad), math.sin(rad)
        w, h = 3072.0, 4080.0
        cx, cy = w / 2, h / 2
        tx = (1 - a) * cx - b * cy
        ty = b * cx + (1 - a) * cy
        nw = round(h * abs(b) + w * abs(a))
        nh = round(h * abs(a) + w * abs(b))
        tx += nw / 2 - cx
        ty += nh / 2 - cy
        fx, fy = a * 1000 + b * 1500 + tx, -b * 1000 + a * 1500 + ty   # forward
        dx, dy = fx - tx, fy - ty
        bx, by = a * dx - b * dy, b * dx + a * dy                       # invMap
        assert math.hypot(bx - 1000, by - 1500) < 1e-6, \
            f"{deg} deg: round trip landed {bx:.1f},{by:.1f}"


def test_web_solidity_is_a_real_ratio():
    """A shape's area over its own convex hull's cannot exceed 1. The old
    approximation could -- it divided a pixel *count* by a polygon area, and
    three photos in the library measured over 1.0 -- which meant the number it
    reported was not the quantity the threshold was set on. Cheap to assert, and
    it fails the moment anyone reaches for a stand-in again."""
    for name in WEB_KINDS:
        sol = float(row(name)["solidity"])
        assert 0 < sol <= 1.0 + 1e-6, f"{name}: solidity {sol}"


def test_web_grid_is_caught_by_solidity():
    """The app's solidity is approximated (closedArea / hullArea, no
    findContours), and the open question is how much it can still do. Here it
    does the job outright: the grid's aspect sits inside the single-card band
    and its bounding box is well filled, so only the notched outer boundary
    betrays it."""
    r = row("grid")
    assert 1.53 <= float(r["aspect"]) <= 1.65, "fixture no longer tests solidity"
    assert float(r["fill"]) >= 0.93, "fixture no longer tests solidity"
    assert float(r["solidity"]) < 0.97, f"grid solidity {r['solidity']} no longer caught"


# -------------------------------------------------------------- crop geometry

def test_web_single_crops_are_instax_shaped():
    """Every cropped single warps to the same canvas, at the real card's aspect
    -- 54 x 86 mm. Both implementations must agree on this or the two halves of
    the library stop matching."""
    for name in ("single", "single_upsidedown", "single_glare", "welded_glare"):
        r = row(name)
        assert r["size"] == f"{OUT_W}x{OUT_H}", f"{name}: output {r['size']}"
        assert abs(float(r["aspect"]) - ASPECT) < 0.02, \
            f"{name}: fitted aspect {r['aspect']}, want {ASPECT:.4f}"


def border_bands(rgb):
    """(top, bottom) paper band above and below the print's picture area, as a
    fraction of the crop's height.

    An instax mini has a narrow border at the top and a wide signature border at
    the bottom -- 4 mm against 20 mm -- which is the only thing in the frame that
    says which way up it is. Measured on the largest *run* of window rows rather
    than the first and last: one stray dark row at a crop's edge is a resampling
    artefact, and taking it literally reported a correctly turned card as
    upside down.
    """
    h, w = rgb.shape[:2]
    lab = cv2.cvtColor(cv2.GaussianBlur(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), (9, 9), 0),
                       cv2.COLOR_BGR2LAB).astype(np.float32)
    paper = ((lab[:, :, 0] > 0.62 * np.percentile(lab[:, :, 0], 99))
             & (np.hypot(lab[:, :, 1] - 128, lab[:, :, 2] - 128) < 16))
    window = paper[:, int(0.2 * w):int(0.8 * w)].mean(axis=1) < 0.5
    best = run = start = best_start = 0
    for i, inside in enumerate(window):
        if not inside:
            run = 0
            continue
        start = i if run == 0 else start
        run += 1
        if run > best:
            best, best_start = run, start
    assert best, "no picture area found in the crop"
    return best_start / h, (h - 1 - (best_start + best - 1)) / h


def test_web_orientation_puts_the_wide_border_at_the_bottom():
    """The fixture is generated wide-border-down, and again upside down; both
    must come back the same way up. Measured on the crop itself rather than on a
    caption, because getting this wrong moves the pixels and nothing else --
    size, aspect and verdict are identical either way."""
    for name in ("single", "single_upsidedown", "single_glare", "welded_glare"):
        top, bottom = border_bands(output(name))
        assert bottom > 2 * top, (f"{name}: border {top:.3f} above the picture and "
                                  f"{bottom:.3f} below -- upside down")
        # the fixture's own geometry: 5% narrow end, 16% wide end
        assert abs(top - 0.05) < 0.02 and abs(bottom - 0.16) < 0.02, \
            f"{name}: bands {top:.3f}/{bottom:.3f}, want about 0.05/0.16"


def test_web_a_strong_edge_inside_the_picture_does_not_flip_the_crop():
    top, bottom = border_bands(output("busy_picture"))
    # its pale picture segments as paper, so the bands run to the dark clothes: the
    # crop is the right way up when they reach nearer the bottom than the top
    assert top > bottom, f"bands {top:.3f}/{bottom:.3f} -- upside down"


def test_web_an_angled_card_is_cropped_to_its_corners():
    """Cropped by its own corners, a keystoned card comes out square: the picture's
    sides run straight down. Cropped by a rectangle round it, it stays a trapezoid,
    and either desk shows at the narrow end or the trim eats border to hide it."""
    rgb = output("keystoned").astype(np.float32)
    h, w = rgb.shape[:2]

    def side(y, flip):                    # where the picture starts, in from one edge
        line = rgb[int(y * h) - 5:int(y * h) + 5].mean(axis=(0, 2))
        line = line[::-1] if flip else line
        return int(np.argmax(line[w // 50:] < 160)) + w // 50

    for flip in (False, True):
        top, bottom = side(0.10, flip), side(0.80, flip)
        assert abs(top - bottom) < 0.004 * w, \
            f"picture's side slants {abs(top - bottom)} px of {w}: keystone left in"


def test_web_a_glare_blob_leaves_the_crop_untouched():
    """A patch of desk glare that segments as its own blob must be filtered out
    before it can reach the crop, so the result is the *same picture* as the
    clean card -- not merely one that still passes the shape gate. Compared on
    the page's 8x8 thumbprint of the output, since a crop dragged a few pixels
    by the glare would keep its size, aspect and verdict."""
    clean = row("single")["sig"].split(".")
    glared = row("single_glare")["sig"].split(".")
    assert clean != ["-"], "no thumbprint recorded"
    worst = max(abs(int(a) - int(b)) for a, b in zip(clean, glared))
    assert worst <= 2, f"glare moved the crop: thumbprints differ by up to {worst}/64"


# --------------------------------------------------------------------- colour

def white_slack(name):
    """How far a fixture's white may land from 238.8. Two get more. The solve itself
    ends on 238.8 for both, but read back off the saved frame checleaner.py's own
    output is as far out: 241 on the pale desk, 237 on the edge grid."""
    return 3.0 if name in ("pale_desk", "edge_grid") else 1.6


def test_web_level_solve_keeps_its_closest_pass():
    """On some photos the black reading never settles, because the photo is bytes and
    it steps from one side of the tolerance to the other. No synthetic frame drifts
    like that, so the page's solve is handed the drift as a script of readings, the
    first of them nearly right. The white reading is one an uneven border gives
    (224): re-aiming at that is what brightened borders twice."""
    if drive_page is None:
        skip("Playwright not installed")
    from playwright.sync_api import sync_playwright
    from tools.webdetect import PAGE
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f"file://{PAGE}")
        got = page.evaluate("""async () => {
          const at = v => [v, v, v].map(toLinear), bt = toLinear(BLACK_TARGET);
          const script = [0.0005, 0.002, 0.004, 0.004, 0.004, 0.004], real = measure;
          let k = 0;
          measure = () => {
            const b = bt + script[k++];
            return { white: at(224), black: [b, b, b], clipped: 0 };
          };
          const { gain, off } = await solveLevels(null, { white: at(200), black: at(4) });
          measure = real;
          const want = (toLinear(WHITE_TARGET) - bt) / (toLinear(200) - toLinear(4));
          return { gain: gain[0], off: off[0], want, wantOff: bt - want * toLinear(4) };
        }""")
        browser.close()
    assert abs(got["gain"] / got["want"] - 1) < 1e-6, \
        f"gain {got['gain']:.4f}, want the first pass's {got['want']:.4f}"
    assert abs(got["off"] - got["wantOff"]) < 1e-7, \
        f"offset {got['off']:.6f}, want the first pass's {got['wantOff']:.6f}"


def test_web_unevenly_lit_border_is_not_brightened_twice():
    """The border first measured must end on 238.8 however unevenly it is lit: the
    failure test_pipeline.py's test of this name guards, through the page's own
    solve. The light falls off steadily here, because the page measures a smaller
    copy and that test's step does not hide any border from it."""
    if drive_page is None:
        skip("Playwright not installed")
    from playwright.sync_api import sync_playwright
    from tools.webdetect import PAGE, DONE
    rgb = make_single().astype(np.float32)
    rgb *= np.linspace(0.8, 1, rgb.shape[0], dtype=np.float32)[:, None, None]
    with sync_playwright() as p, tempfile.TemporaryDirectory() as tmp:
        shot = os.path.join(tmp, "uneven.png")
        Image.fromarray(np.uint8(np.round(rgb))).save(shot)
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f"file://{PAGE}")
        page.evaluate("""() => {
          const real = solveLevels;
          solveLevels = async (frame, m0) => {
            const got = await real(frame, m0);
            const seen = await measure(frame, curves(got.gain, got.off));
            window.solved = { landed: m0.white.map((v, c) => toSRGB(v * got.gain[c] + got.off[c])),
                              seen: seen.white.map(toSRGB) };
            return got;
          };
        }""")
        page.set_input_files("#pick", shot)
        page.wait_for_function(DONE, timeout=60000)
        solved = page.evaluate("() => window.solved")
        browser.close()
    assert np.all(np.abs(np.array(solved["landed"]) - 238.8) < 0.5), \
        f"border landed {np.round(solved['landed'], 1)}, want 238.8"
    # the premise: a re-read of the corrected frame really does come out dark
    assert max(solved["seen"]) < 237, \
        f"fixture is lit too evenly to test this: {np.round(solved['seen'], 1)}"


def test_web_output_hits_the_colour_targets():
    """White 238.8, black 2.2 -- the library-wide anchors, measured on the
    frames the app itself produced. These are what make a photo corrected on the
    phone sit next to one corrected on the desktop, so they are the single most
    important thing to pin about the port.

    White only on the multi-print frames: their crops are mostly desk and print
    content, so the darkest 0.5% is not a black *point* in any meaningful sense
    (it ranges 0.0-8.4 across them). On a cropped single the frame is one card
    and the reading is real.
    """
    # its flat sheen is the smoothest bright patch in the frame, so both
    # implementations read white off it: geometry only
    names = [n for n in WEB_KINDS if n != "shiny_wood"]
    with ThreadPoolExecutor(4) as pool:
        read = dict(zip(names, pool.map(measure, map(output, names))))
    for name in names:
        white = to_srgb(read[name].white)
        assert np.all(np.abs(white - 238.8) < white_slack(name)), \
            f"{name}: white landed {np.round(white, 1).tolist()}, want 238.8"
    for name in ("single", "single_upsidedown", "single_glare", "welded_glare"):
        black = to_srgb(read[name].black)
        assert np.all(np.abs(black - 2.2) < 1.0), \
            f"{name}: black landed {np.round(black, 2).tolist()}, want 2.2"


def test_web_crushed_black_is_balanced_not_refused():
    """A frame with enough pure black to *be* the 0.5th percentile. The page
    used `lum < p0.5` where checleaner.py has `<=`, found no black pixels, and
    refused the photo as "couldn't find a white border" -- 082626201 in
    chekis/main, and the two files docs/PIPELINE.md § 3 had put down to
    segmentation. The message was never about the border."""
    assert row("crushed_black")["kind"] != "no-blob", "page refused the photo"
    black = to_srgb(measure(output("crushed_black")).black)
    assert np.all(np.abs(black - 2.2) < 1.0), \
        f"black landed {np.round(black, 2).tolist()}, want 2.2"


def test_web_a_pale_background_does_not_drag_the_white_anchor():
    """A card on a surface *brighter than its own border* still lands on target.

    What this does not do is isolate the paper-confined anchor
    (docs/PIPELINE.md § 1): disabling that confinement in the app on purpose
    leaves this fixture inside tolerance, because the card fills enough of the
    frame that the brightest band is mostly paper either way. It is the plain
    `single` fixture that moves (to 241.0). So read this as "a bright backdrop
    doesn't break the correction", and reach for the Python tests, which compare
    the two gains directly, for the confinement itself.
    """
    white = to_srgb(measure(output("pale_desk")).white)
    assert np.all(np.abs(white - 238.8) < white_slack("pale_desk")), \
        f"pale desk pulled white to {np.round(white, 1).tolist()}"


# ----------------------------------------------------------------- glare trim

def test_web_glare_rescue_fires_only_where_it_should():
    """Glare welded onto a card by the segmentation close distorts the fitted
    rectangle, and the sheen-free reading of the blob stands in for it. It must
    not fire on a clean card, and must not launder anything holding several
    prints into a single (see single_fit in checleaner.py)."""
    assert row("welded_glare")["glare"] == "trimmed", "glare rescue did not fire"
    for name in ("single", "single_glare", "row2", "signed_row", "grid",
                 "staggered_pile"):
        assert row(name)["glare"] != "trimmed", f"{name}: glare rescue fired"


def test_web_glare_running_into_a_card_is_told_apart_by_being_dimmer():
    """The sheen trim can't part glare that touches the card, so the last look
    does, by brightness. That it must not crop to the best-lit print of a pair is
    test_web_never_warps_several_prints_into_one_card's job."""
    assert row("shiny_wood")["glare"] == "brightest"
    for name in WEB_KINDS:
        if name != "shiny_wood":
            assert row(name)["glare"] != "brightest", f"{name}: brightest-paper look fired"


def test_web_a_levelled_near_miss_is_not_warned_about():
    """It only needs a look when nothing could be done with it. Warned about every
    time, the note was on 23 of 288 photos and wrong on 20."""
    for name in ("grid", "pale_desk"):
        assert row(name)["kind"] == "single?"
        assert "fit one card" not in row(name)["flags"], f"{name}: {row(name)['flags']}"
    left = row("edge_grid")
    assert left["kind"] == "single?" and left["crop"] == "-", f"fixture was cropped: {left}"
    assert "fit one card" in left["flags"], "left whole without saying so"


def test_web_real_photos_match_the_desktop():
    """The photos that showed each gap: two cards on shiny or pale desk, one that
    came out upside down, one at twice the brightness."""
    folder = os.path.join(REPO, "chekis", "main")
    stamps = ("161418878", "154128792", "022950306", "022356313")
    paths = [_photo(folder, s) for s in stamps] if os.path.isdir(folder) else [None]
    if any(p is None for p in paths):
        skip("reference photos not present (photos are gitignored)")
    if drive_page is None:
        skip("Playwright not installed")
    out = tempfile.mkdtemp(prefix="checleaner-web-")
    rows, errs = drive_page(paths, save=out, quiet=True)
    assert not errs, "page errors: " + "; ".join(errs)
    for stamp, r in zip(stamps, rows):
        assert r["kind"] == "single", f"{stamp}: {r['kind']}"
    gain = [float(v) for v in rows[3]["gain"].split(",")]
    assert max(gain) < 1.8, f"022356313: gain ran away to {gain}"
    crop = os.path.join(out, os.path.splitext(os.path.basename(paths[2]))[0] + ".jpg")
    bgr = cv2.imread(crop)
    assert np.array_equal(orient(bgr)[0], bgr), "022950306: upside down"


def test_web_a_stray_glare_blob_does_not_drag_an_aligned_crop():
    """align() crops around the union of every blob it was given, so one bright
    patch of desk off in a corner would pull the crop out to cover it. The
    fill-and-area filter on secondary blobs is what stops that, and the proof is
    that the same row with and without the patch crops identically."""
    plain, glared = row("row2"), row("row2_glare")
    assert plain["size"] == glared["size"], \
        f"glare changed the crop: {plain['size']} -> {glared['size']}"
    a, b = plain["sig"].split("."), glared["sig"].split(".")
    worst = max(abs(int(x) - int(y)) for x, y in zip(a, b))
    assert worst <= 3, f"glare moved the aligned crop: thumbprints differ by {worst}/64"


# --------------------------------------------------- known port divergences

def test_web_levels_a_staggered_pile_by_its_cards():
    """Three level prints dealt corner to corner. The blob's fitted rectangle
    follows the staircase -- aspect 2.23 -- so a tilt taken from it turns the
    frame by an angle no card in the photo has, which opens blank corners no
    crop fits inside; the app used to decline outright and leave the frame whole.
    Reading the tilt off the outline's straight runs instead, which are all card
    borders, it now crops to the same 1008 x 1344 `checleaner.py` produces.

    This was a pinned divergence until the contour tracer landed. Keep it
    asserting on the *shape*, not just on "it cropped": the failure it guards
    against is a plausible-looking crop at the staircase's angle.
    """
    r = row("staggered_pile")
    assert r["kind"] == "multi-aligned", f"pile came back {r['kind']!r}"
    assert float(r["aspect"]) > 2.0, \
        "fixture no longer staggers enough for the blob rectangle to mislead"
    assert abs(float(r["tilt"])) < 0.5, \
        f"levelled by {r['tilt']}deg -- that is the staircase's angle, not a card's"
    assert r["size"] == "1008x1344", f"crop came out {r['size']}, want 1008x1344"


def test_pale_desk_is_not_croppable_by_either_implementation():
    """A card on a desk brighter than its own border: the desk segments as paper
    and merges with the card, so the blob is the whole frame and no card shape
    fits it. Both implementations decline to crop it, and the fixture exists for
    the colour anchor rather than the geometry -- pinned here so a change that
    silently starts cropping it gets noticed."""
    assert row("pale_desk")["kind"] == "single?"


# ------------------------------------------------------------------- saving

EXIF_STAMP = b"2019:03:14 09:26:53"
_SAVED = {}


def _save_through_page(names):
    """Fixtures through the real page and out through its **Save** button.

    `webdetect.py --save` pulls the pixels off the canvas instead, which is the
    right thing for a geometry sweep and no use at all here: the EXIF splice
    lives in the save handler, so only a real download exercises it. Returns
    {name: (saved path, the status line the page finished on)}.
    """
    missing = [n for n in names if n not in _SAVED]
    if not missing:
        return {n: _SAVED[n] for n in names}
    if drive_page is None:
        skip("Playwright not installed")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:                                # pragma: no cover
        skip("Playwright not installed")
    from tools.webdetect import PAGE, DONE

    tmp = tempfile.mkdtemp(prefix="checleaner-save-")
    paths = {n: SAVE_FIXTURES[n](os.path.join(tmp, n)) for n in missing}
    errs = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(accept_downloads=True)
            page.on("pageerror", lambda e: errs.append(str(e)))
            for name in missing:
                page.goto(f"file://{PAGE}")
                page.set_input_files("#pick", paths[name])
                page.wait_for_function(DONE, timeout=180_000)
                with page.expect_download() as dl:
                    page.click("#save")
                dst = os.path.join(tmp, dl.value.suggested_filename)
                dl.value.save_as(dst)
                # the download fires on the anchor click, which is *before* the
                # handler's own setStatus -- read too early and the status line
                # is still the one from processing
                page.wait_for_function(
                    "document.getElementById('status').textContent.startsWith('saved')",
                    timeout=30_000)
                _SAVED[name] = (dst, page.text_content("#status"))
            browser.close()
    except Skip:
        raise
    except Exception as exc:                           # no browser downloaded, etc.
        skip(f"could not drive checleaner.html: {exc}")
    assert not errs, "page errors: " + "; ".join(dict.fromkeys(errs))
    return {n: _SAVED[n] for n in names}


def _with_exif(stem):
    """A single card carrying the three tags the splice has to get right: a
    capture date to preserve, an orientation to reset (the pixels are already
    turned by the time they reach the canvas, so a surviving tag would turn the
    saved photo a second time), and a thumbnail whose IFD has to be severed --
    a file browser preferring it would show the uncropped original."""
    path = stem + ".jpg"
    rgb = make_single()
    cv2.imwrite(path, cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
    thumb = io.BytesIO()
    Image.fromarray(rgb).resize((80, 60)).save(thumb, "JPEG")
    piexif.insert(piexif.dump({
        "0th": {piexif.ImageIFD.Orientation: 6,
                piexif.ImageIFD.DateTime: EXIF_STAMP,
                piexif.ImageIFD.Make: b"Fixture"},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: EXIF_STAMP,
                 piexif.ExifIFD.PixelXDimension: rgb.shape[1],
                 piexif.ExifIFD.PixelYDimension: rgb.shape[0]},
        "GPS": {}, "1st": {}, "Interop": {},
        "thumbnail": thumb.getvalue()}), path)
    return path


def _without_exif(stem):
    path = stem + ".png"
    cv2.imwrite(path, cv2.cvtColor(make_single(), cv2.COLOR_RGB2BGR))
    return path


SAVE_FIXTURES = {"exif": _with_exif, "no_exif": _without_exif}


def test_web_save_keeps_the_capture_date():
    """The whole point of the splice. Canvas drops EXIF, so without it every
    phone-cleaned photo sorts to the day it was cleaned -- and the failure is
    invisible until someone looks at the dates weeks later, which is how it was
    actually found."""
    path, _ = _save_through_page(["exif"])["exif"]
    exif = piexif.load(path)
    assert exif["Exif"].get(piexif.ExifIFD.DateTimeOriginal) == EXIF_STAMP, \
        "DateTimeOriginal did not survive the save"
    assert exif["0th"].get(piexif.ImageIFD.DateTime) == EXIF_STAMP
    assert exif["0th"].get(piexif.ImageIFD.Make) == b"Fixture", \
        "the rest of the segment should come through byte-for-byte too"


def test_web_save_resets_orientation_and_drops_the_thumbnail():
    """The two tags that must *not* come through unchanged, and the crop's own
    dimensions, which must."""
    path, _ = _save_through_page(["exif"])["exif"]
    exif = piexif.load(path)
    assert exif["0th"].get(piexif.ImageIFD.Orientation) == 1, \
        "a surviving orientation turns the saved photo a second time"
    assert not exif["1st"] and not exif["thumbnail"], \
        "the thumbnail still shows the uncropped original"
    assert exif["Exif"].get(piexif.ExifIFD.PixelXDimension) == OUT_W
    assert exif["Exif"].get(piexif.ExifIFD.PixelYDimension) == OUT_H
    assert Image.open(path).size == (OUT_W, OUT_H), \
        "the spliced file must still decode as the crop it claims to be"


def test_web_save_says_so_when_there_is_no_date_to_copy():
    """A saved photo quietly missing its capture date is exactly the failure the
    splice exists to prevent, so when there is nothing to splice the save says
    which -- silence reads identically to success."""
    path, status = _save_through_page(["no_exif"])["no_exif"]
    assert Image.open(path).size == (OUT_W, OUT_H), "the file must still save"
    assert not piexif.load(path)["Exif"], "there was no EXIF to invent"
    assert "EXIF" in status, f"the save said nothing about the missing date: {status!r}"


if __name__ == "__main__":
    sys.exit(run_tests(globals(), shared=[("row", "output", "results"), ("hosted",),
                                          ("_save_through_page",)]))
