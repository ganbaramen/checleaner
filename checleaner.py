#!/usr/bin/env python3
"""
checleaner - batch colour-balance and crop photos of instax mini prints.

Point it at a folder of phone photos of cheki (instax mini) fronts lying on a
desk. For every photo it:

  1. measures the print's white border and the photo's black point,
  2. solves a per-channel curve in linear light so both land on fixed targets,
     making whites and blacks consistent across the whole folder,
  3. nudges the desk toward a common tone (secondary, deliberately damped),
  4. if the photo shows exactly one print, deskews and crops it to true instax
     mini proportions (54 x 86 mm) and rotates it upright,
  5. routes anything it isn't confident about into review/ with a reason.

Photos showing several prints are balanced, levelled, stood upright from their
content (faces), and cropped as one image around the whole group -- not split
into separate prints.

Usage:
    python3 checleaner.py PHOTOS/                 # -> PHOTOS/balanced, PHOTOS/review
    python3 checleaner.py PHOTOS/ -o OUT/         # choose the output root
    python3 checleaner.py PHOTOS/ --no-crop       # colour only, never crop
    python3 checleaner.py PHOTOS/ --dry-run       # measure and report, write nothing

The defaults (white 238.8, black 2.2) are calibrated so separate runs on
separate folders come out matching each other.

Requires: numpy, opencv-python, pillow, scipy, piexif
"""

from __future__ import annotations

import argparse
import ast
import csv
import multiprocessing
import os
import sys
import textwrap
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field

import numpy as np

try:
    import cv2
    from PIL import Image
    from scipy.ndimage import uniform_filter
except ImportError as exc:  # pragma: no cover
    sys.exit(f"missing dependency: {exc}\n"
             "install with: pip install numpy opencv-python pillow scipy piexif")

try:
    import piexif
except ImportError:
    piexif = None

# instax mini card: 54 x 86 mm
ASPECT = 86.0 / 54.0
EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp"}

# A secondary blob counts as a real second print only if it is this rectangular.
# A specular highlight on the desk segments as its own bright, near-neutral blob
# but is never a clean rectangle (fill ~0.8 against a real card's ~0.99), so this
# keeps desk glare from making a lone card read as multi-print. Well below any
# real card, well above the glare actually seen.
PRINT_FILL = 0.90

# How card-like a four-corner fit must be before it is trusted over the blob's
# minAreaRect: opposite sides within this ratio, and the quad filling this much
# of its own bounding rectangle. See _card_quad.
CARD_OPP_MIN = 0.97
CARD_AREA_MIN = 0.97
# Solidity floor for a blob whose four corners fitted (see _card_quad). A card
# shot at an angle loses a little solidity to its own ragged mask edge -- two
# real ones measured 0.957 and 0.962 against the square-on floor of 0.97 -- so
# the corner fit buys a small relaxation, but no more: the overlapping 2-print
# blob this has to keep out measured 0.916.
CARD_SOLIDITY_MIN = 0.95
# How rectangular an enclosed photo window must be before its angle is trusted
# as a card's angle. See _window_tilts.
WINDOW_RECT_MIN = 0.75
# How many trustworthy windows it takes before their angle is used for the
# frame's tilt instead of the blob rectangles'. See _dominant_tilt.
MIN_TILT_WINDOWS = 2
# Shortest straight run of a blob's outline, in detection pixels, that counts as
# a card edge rather than a jag in the mask. See _edge_dirs.
EDGE_MIN_LEN = 8.0
# How much the outline's straight runs must agree on one angle (mod 90) before
# that angle is taken as the frame's tilt: the resultant length of their
# circular mean, 0 (no agreement) to 1 (all parallel or perpendicular). Across
# the library this lands either above 0.95 or below 0.90 with nothing between,
# and the two sides behave completely differently -- see _dominant_tilt.
TILT_COHERENCE = 0.95
# Mean Scharr magnitude along a paper piece's own boundary, above which it ends
# crisply enough to be a card rather than a desk sheen fading out. Sheen scored
# 235-350 across the library against a card's 594-1511. See _sheen_free_bbox.
CARD_EDGE_SHARP = 450
# Erosion (analysis-scale px) used to part pieces of paper that merely touch,
# undone before each is measured. See _sheen_free_bbox.
SHEEN_ERODE = 3
# Smallest paper piece, as a fraction of the frame, worth judging at all.
SHEEN_MIN_AREA = 0.002
# How much of the blob's bounding box must survive the sheen test for its answer
# to be believed at all. See _sheen_free_bbox.
SHEEN_KEEP_MIN = 0.40
# The second look at a photo no single card fitted: paper this bright against the
# frame's own white, where the first look takes 0.62. Anything from 0.70 to 0.85
# gives the same answers across the library. See _paper_only_detection.
PAPER_STRICT = 0.80
# What that look discards must be dimmer than this to be believed as desk. Desk
# measured 0.72-0.82 of the frame's white, prints wrongly discarded 0.92-0.96.
DESK_DIM = 0.87
# Share of the blob below which nothing much was cut, so whatever kept the blob
# from fitting is still there.
DESK_CUT_MIN = 0.02
# How far the damped desk gamma may travel before it is cut off. This does
# double duty: as the backstop it always was, and as the test for whether desk
# matching should run at all. A background the damping cannot reach without
# being clamped is not this batch's desk, and pulling it toward one is
# meaningless -- so a file that would hit the clamp is left unmatched instead
# (see run()). Reusing the clamp rather than adding a brightness threshold keeps
# the rule relative to the batch and free of a second number to calibrate: shoot
# everything on a new surface and the median simply follows it.
DESK_CLAMP = (0.86, 1.16)
# Photo windows needed to overrule a blob that passed the *confident* single-card
# test, as opposed to a near-miss (--multi-windows, 7). The two are separate
# because the counts do not separate the two populations and the costs are not
# symmetric. Measured over main/ + rancheki/: of 45 blobs passing the single
# gate, 44 are real cards and reach 7 windows (a high-key print's picture is
# bright enough to segment *as* paper, leaving scattered specks rather than one
# window), and the single genuine pile among them also sits at 7 -- so no
# threshold in that population tells them apart. Demoting a near-miss only
# changes where the file is filed; demoting a real card stops it being cropped
# at all, which is what a 7 here did to two rancheki singles. What actually
# separates that pile from the cards is aspect (--aspect-hi), not window count.
CARD_WINDOWS = 8


# ---------------------------------------------------------------- colour space

def to_linear(srgb8):
    """sRGB 0-255 -> linear 0-1. All balancing happens in linear light; doing it
    in gamma space skews the midtones."""
    x = np.asarray(srgb8, dtype=np.float32) / 255.0
    return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)


def to_srgb(lin):
    x = np.clip(lin, 0.0, 1.0)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - 0.055) * 255.0


def soft_shoulder(x, knee=0.90):
    """Roll highlights off above `knee` instead of clipping them flat. Without
    this, brightening a print's border turns its paper texture into a white slab."""
    out = x.copy()
    hot = x > knee
    out[hot] = knee + (1 - knee) * np.tanh((x[hot] - knee) / (1 - knee))
    return out


# ------------------------------------------------------------------ measuring

@dataclass
class Measurement:
    white: np.ndarray          # linear RGB of the print's white border
    black: np.ndarray          # linear RGB of the darkest content
    desk: np.ndarray | None    # linear RGB of the desk, None if barely visible
    white_clipped: float       # fraction of border pixels at/over 250
    desk_px: int


def measure(rgb: np.ndarray, min_desk_px: int = 40_000,
            paper: np.ndarray | None = None) -> Measurement:
    """Find the three anchors in a downscaled frame.

    White comes from the *smooth* bright pixels, not simply the brightest: a
    variance filter separates flat paper border from bright busy content like a
    white blouse. Clipped pixels are excluded so a blown highlight can't drag
    the estimate down.

    `paper` (the detector's own blob mask, at this frame's scale) confines the
    white anchor to the prints. Frame-wide, "brightest smooth pixels" only means
    "the paper border" because the desk is darker than the border -- photograph
    the same prints on a pale table and the *table* becomes the white reference,
    and the whole photo gets balanced so the furniture is 238.8. Measured over
    the library this confinement is a no-op (identical white on 137 of 140
    files, since the walnut never competes), which is the point: it costs the
    calibrated batches nothing and removes the dependence on background
    brightness. Where it does bite -- the backs batch, dark cards on a pale desk
    -- the frame reads white as (137,161,187) against the paper's (145,140,132),
    a 116 % gain error that pushes every print warm.

    Only white is confined. Black stays frame-wide: on this desk the darkest
    0.5 % *is* desk shadow, and that is baked into the calibration -- confining
    it moves 8 files by 2-27 %. It is also not at risk, since a background
    bright enough to break white leaves the print's own content as the darkest
    thing anyway.
    """
    lum = rgb.mean(axis=2)
    mean = uniform_filter(lum, 9)
    var = np.maximum(uniform_filter(lum * lum, 9) - mean * mean, 0)
    sd = np.sqrt(var)

    bright = lum > np.percentile(lum, 80)
    smooth = sd < np.percentile(sd, 25)
    unclipped = rgb.max(axis=2) < 250

    white_mask = bright & smooth & unclipped
    if white_mask.sum() < 800:                      # tiny border: relax smoothness
        white_mask = bright & unclipped
    if paper is not None:
        confined = white_mask & paper
        # Fall back rather than trust a sliver: if the detector found only a
        # scrap of paper, a median over it is noisier than the frame-wide read
        # the whole library was calibrated with.
        if confined.sum() >= 800:
            white_mask = confined
    clipped = float((~unclipped)[bright].mean()) if bright.any() else 0.0

    # <=, not <: a photo with a large near-black region (a dark print background,
    # say) can pile enough pixels onto the true minimum that it *is* the 0.5th
    # percentile, and a strict less-than then matches nothing -- an empty mask
    # means a NaN black point, silently poisoning the whole correction.
    black_mask = lum <= np.percentile(lum, 0.5)
    if not black_mask.any():
        black_mask = lum <= lum.min()

    # desk: warm, mid-dark, low-texture. Skin and warm clothing inside a print
    # can leak in, which is why the desk correction stays damped.
    desk_mask = ((rgb[:, :, 0] > rgb[:, :, 2] + 12) & (lum > 25) & (lum < 190)
                 & (sd < np.percentile(sd, 45)))

    # Converted after masking, not before: the masks keep a fraction of the frame,
    # and the power curve is the expensive half of measuring it.
    desk = (np.median(to_linear(rgb[desk_mask]), axis=0)
            if desk_mask.sum() >= min_desk_px else None)
    return Measurement(
        white=np.median(to_linear(rgb[white_mask]), axis=0),
        black=to_linear(rgb[black_mask]).mean(axis=0),
        desk=desk,
        white_clipped=clipped,
        desk_px=int(desk_mask.sum()),
    )


def _curve(rgb: np.ndarray, fn) -> np.ndarray:
    """`fn` over every pixel, where each output channel depends only on its own input.

    An 8-bit channel holds 256 values however many pixels there are, so `fn` is
    evaluated once per value and looked up -- the same numbers as evaluating it on
    the frame, and most of a run's time saved. Float input has no such table and
    is computed directly.
    """
    if rgb.dtype != np.uint8:
        return fn(rgb)
    ramp = np.repeat(np.arange(256, dtype=np.uint8)[:, None, None], 3, axis=2)
    return cv2.LUT(rgb, fn(ramp).reshape(1, 256, 3))


def solve_levels(rgb: np.ndarray, m: Measurement, white_t, black_t, iters=6,
                 paper: np.ndarray | None = None):
    """Per-channel gain+offset in linear light mapping white->white_t, black->black_t.

    White needs one pass: the gain puts the border `m` measured exactly on target.
    Black takes a couple more, because it is a *mean* and the pixels clipped at 0
    pull it off. `paper` must be the same mask `m` was measured with.
    """
    return _solve_and_measure(rgb, m, white_t, black_t, iters, paper)[:2]


def _solve_and_measure(rgb, m: Measurement, white_t, black_t, iters=6, paper=None):
    """solve_levels, plus the corrected frame's own Measurement. The loop has
    already taken it by the time it converges, so the caller needn't repeat it."""
    def corrected():
        return _curve(rgb, lambda x: to_srgb(
            soft_shoulder(np.clip(to_linear(x) * gain + off, 0, None))))

    # Only black is re-aimed. measure() skips pixels at 250 and over, so on the
    # corrected frame it no longer sees the brightest part of an unevenly lit
    # border and reads what is left as too dark. Re-aiming white at that raised the
    # gain, which hid more of the border, and so on: 145802658's ended at 253.
    B = black_t.copy()
    gain = off = None
    for _ in range(iters):
        gain = (white_t - B) / (m.white - m.black)
        off = B - gain * m.black
        got = measure(corrected(), paper=paper)
        err_b = black_t - got.black
        if np.max(np.abs(err_b)) < 0.0004:
            return gain, off, got
        B = B + err_b
    return gain, off, measure(corrected(), paper=paper)


def desk_gamma(desk_lin, target_u, white_t, black_t, strength, clamp=DESK_CLAMP):
    """Per-channel power curve pulling the desk toward the folder's median tone.

    Uses a gamma rather than a second gain because gamma fixes both endpoints:
    the white and black we just set stay exactly where they are. Damped by
    `strength` and clamped, because the desk matters less than the prints and a
    hard match would drag skin tones with it.

    `clamp=None` returns the raw curve, which is how run() asks "would this file
    hit the clamp?" without having to duplicate the arithmetic.
    """
    u = np.clip((desk_lin - black_t) / (white_t - black_t), 1e-4, 0.999)
    gamma = 1 + (np.log(target_u) / np.log(u) - 1) * strength
    return gamma if clamp is None else np.clip(gamma, *clamp)


def apply(rgb8: np.ndarray, gain, off, gamma, white_t, black_t) -> np.ndarray:
    def curve(x):
        u = np.clip((to_linear(x) * gain + off - black_t) / (white_t - black_t), 0, None)
        if gamma is not None and not np.allclose(gamma, 1):
            u = np.power(u, gamma)
        return to_srgb(soft_shoulder(np.clip(black_t + u * (white_t - black_t), 0, None))
                       ).round().astype(np.uint8)
    return _curve(rgb8, curve)


# ------------------------------------------------------------------- geometry

@dataclass
class Detection:
    quad: np.ndarray | None = None   # 4x2 in full-res coords, long edge first
    hull: np.ndarray | None = None   # the blob's outline, full-res -- see _blob_detection
    aspect: float = 0.0              # of `quad`: the corner fit when there is one
    rect_aspect: float = 0.0         # always the blob's minAreaRect -- see detect_print
    fill: float = 0.0                # how rectangular the detected blob is
    solidity: float = 1.0            # raw contour area / hull area -- see _blob_detection
    area: float = 0.0                # full-res px^2, for weighting multi-blob results
    n_blobs: int = 0
    cornered: bool = False           # quad is a real four-corner fit, not a rect
    # (tilt, area) per photo window in this blob, for _dominant_tilt. Filled in
    # by detect_all_prints only -- detect_print has no use for it.
    window_tilts: list = field(default_factory=list)
    # (angle_deg, length) per straight run of this blob's outline, also for
    # _dominant_tilt and also detect_all_prints only. See _edge_dirs.
    edge_dirs: list = field(default_factory=list)
    # The same blob with any bridged-on desk glare cut off, or None when there
    # was none to cut. detect_print only; see single_fit.
    sheen_free: "Detection | None" = None
    # The one card left when only the brightest paper counts, or None when that
    # doesn't leave exactly a card on a dim desk. detect_print only.
    paper_only: "Detection | None" = None


# Decoded frames and segmentations of the photo _measure_job is on, or None outside
# it. Off by default because it is keyed by path alone: a caller that rewrites a
# file and looks again must get the new one.
_MEMO: dict | None = None


def _memo(key, fn):
    if _MEMO is None:
        return fn()
    if key not in _MEMO:
        _MEMO[key] = fn()
    return _MEMO[key]


def _segment_prints(path: str, size: int = 1100):
    """_segment, done once per photo and size: several detectors read the same one."""
    return _memo((path, size), lambda: _segment(path, size))


def _segment(path: str, size: int):
    """Paper-frame segmentation shared by detect_print and detect_all_prints:
    bright *and* near-neutral, which desk never is. See docs/PIPELINE.md § 3
    for why this beats segmenting "everything that isn't desk". Returns None
    if the file can't be read.
    """
    img = _memo(path, lambda: cv2.imread(path))
    if img is None:
        return None
    h, w = img.shape[:2]
    sc = size / max(h, w)
    small = cv2.resize(img, (int(w * sc), int(h * sc)), interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(cv2.GaussianBlur(small, (7, 7), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
    L, A, B = lab[:, :, 0], lab[:, :, 1], lab[:, :, 2]
    H, W = L.shape

    hi = np.percentile(L, 99)
    chroma = np.hypot(A - 128, B - 128)
    mask = ((L > 0.62 * hi) & (chroma < 16)).astype(np.uint8) * 255
    # The same test before the close bridges anything, plus the edge strength of
    # the frame -- both only for _sheen_free_bbox, which needs to see the paper
    # as separate pieces and to judge how crisply each one ends.
    raw = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8)) > 0
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0).astype(np.float32)
    edge = np.hypot(cv2.Scharr(gray, cv2.CV_32F, 1, 0), cv2.Scharr(gray, cv2.CV_32F, 0, 1))
    # close wide enough to bridge the photo window, then open to shed highlights
    labels, stats, big = _paper_blobs(mask)
    return dict(labels=labels, stats=stats, big=big, sc=sc, raw=raw, edge=edge,
                bright=L / max(hi, 1e-6), neutral=chroma < 16)


def _paper_blobs(mask: np.ndarray):
    """(labels, stats, print-sized labels) of a paper mask, photo windows bridged."""
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((43, 43), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((17, 17), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    big = [i for i in range(1, n) if stats[i, cv2.CC_STAT_AREA] > 0.03 * mask.size]
    return labels, stats, big


def paper_mask(path: str, shape) -> np.ndarray | None:
    """The detector's print blobs as a boolean mask at `shape`, or None.

    Bridges the two scales the pipeline works at: detection runs on its own
    1100-px frame, the colour pass on a 1400-px thumbnail. Nearest-neighbour on
    the way over, since this is a label mask and an interpolated edge would be a
    half-paper pixel that is neither.

    None when there is nothing confident to confine to -- no segmentation, or no
    blob big enough to be a print -- so `measure` keeps its frame-wide reading
    rather than confining the anchor to noise.
    """
    seg = _segment_prints(path)
    if seg is None or not seg["big"]:
        return None
    big = np.isin(seg["labels"], seg["big"]).astype(np.uint8)
    h, w = shape
    return cv2.resize(big, (w, h), interpolation=cv2.INTER_NEAREST).astype(bool)


def _largest_blob(seg) -> int:
    """Label of the biggest print-sized blob. `seg["big"]` must not be empty."""
    return max(seg["big"], key=lambda i: seg["stats"][i, cv2.CC_STAT_AREA])


def _paper_pieces(seg, idx: int):
    """Each separate piece of paper in a blob, as (mask, eroded area, sharpness).

    Sharpness is the mean Scharr magnitude around the piece's own rim, which is
    what CARD_EDGE_SHARP judges: a card ends crisply, desk sheen fades out.
    """
    blob = seg["labels"] == idx
    raw = seg["raw"] & blob
    k = np.ones((2 * SHEEN_ERODE + 1,) * 2, np.uint8)
    # Erode to part pieces that merely touch, then measure each piece grown back
    # to its true extent -- the boundary of an eroded piece sits in flat paper
    # and scores low no matter what it is.
    n, lbl, stats, _ = cv2.connectedComponentsWithStats(cv2.erode(raw.astype(np.uint8), k), 8)
    for i in range(1, n):
        area = int(stats[i, cv2.CC_STAT_AREA])
        if area < SHEEN_MIN_AREA * blob.size:
            continue
        grown = ((cv2.dilate((lbl == i).astype(np.uint8), k) > 0) & raw).astype(np.uint8)
        rim = (cv2.dilate(grown, np.ones((3, 3), np.uint8)) - grown) > 0
        if rim.any():
            yield grown > 0, area, float(seg["edge"][rim].mean())


def _sheen_free_bbox(seg, idx: int):
    """The blob's bounding box with any bridged-on desk sheen cut off, or None.

    A sheen beside the prints is bright and near-neutral enough to segment, and
    the 43-px close then welds it to a card, so the blob -- and every crop drawn
    from it -- swells to cover desk. What finally separates the two is how each
    piece *ends*: a card has a crisp edge against the desk, a sheen fades into
    it. Measured across the library, sheen boundaries score 235-350 mean Scharr
    magnitude against a card's 594-1511, so `CARD_EDGE_SHARP` sits in open space
    between them. Six interior statistics were tried first and all overlap --
    brightness, smoothness, coverage, and three ways of anchoring on photo
    windows; see docs/PIPELINE.md § 3 before reaching for another.

    Only a bounding box is returned, deliberately. The rectangle still gets
    fitted to the *closed* blob (trimmed to this box): re-fitting it to the raw
    paper instead moves the quad even when nothing is removed, because that mask
    is fragmented, which showed up as two files shifting on a ~0% trim.
    """
    blob = seg["labels"] == idx
    # Subtract what is *proven* to be sheen rather than keeping what is proven to
    # be card. Building it the other way round silently discarded every piece too
    # small to judge -- including the thin wedge a tilted card makes at a corner,
    # which shrank the box into a real print.
    sheen = np.zeros(blob.shape, bool)
    card = np.zeros(blob.shape, bool)
    for piece, _, sharp in _paper_pieces(seg, idx):
        (card if sharp >= CARD_EDGE_SHARP else sheen)[piece] = True
    if not sheen.any() or not card.any():
        return None                                   # nothing to cut: blob stands

    # Pull a side of the blob in only where the sheen actually sticks out past
    # the cards. Erasing the sheen's own pixels is not enough -- the close also
    # filled the dark gap it was bridged across, and that fill holds the box out
    # at full width by itself -- and trimming to the card pieces outright would
    # cut the thin wedge a tilted card makes at a corner.
    cys, cxs = np.where(card)
    sys_, sxs = np.where(sheen)
    bys, bxs = np.where(blob)
    x0 = int(cxs.min()) if sxs.min() < cxs.min() else int(bxs.min())
    x1 = int(cxs.max()) if sxs.max() > cxs.max() else int(bxs.max())
    y0 = int(cys.min()) if sys_.min() < cys.min() else int(bys.min())
    y1 = int(cys.max()) if sys_.max() > cys.max() else int(bys.max())
    if (x0, x1, y0, y1) == (int(bxs.min()), int(bxs.max()), int(bys.min()), int(bys.max())):
        return None                                   # sheen sits inside the cards

    xs = np.array([x0, x1])
    ys = np.array([y0, y1])
    kept_area = (x1 - x0 + 1) * (y1 - y0 + 1)
    blob_area = (bxs.max() - bxs.min() + 1) * (bys.max() - bys.min() + 1)
    # Sanity: a sheen is an appendage, so cutting it off leaves most of the blob
    # standing. Losing most of it instead means the edge test rejected real cards
    # (one photo kept a single 0.5% piece and its crop collapsed), so distrust
    # the whole answer rather than crop to a fragment.
    if kept_area < SHEEN_KEEP_MIN * blob_area:
        return None
    return int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())


def _sheen_free_labels(seg, idx: int):
    """The blob cut down to its sheen-free box, as a label image where it is
    label 1, or None if there is nothing to cut."""
    box = _sheen_free_bbox(seg, idx)
    if box is None:
        return None
    x0, x1, y0, y1 = box
    blob = seg["labels"] == idx
    trimmed = np.zeros(blob.shape, np.int32)
    trimmed[y0:y1 + 1, x0:x1 + 1] = blob[y0:y1 + 1, x0:x1 + 1]
    return trimmed if trimmed.any() else None


def _card_quad(labels: np.ndarray, idx: int, sc: float):
    """The blob's own four corners as a (possibly keystoned) quad, or None.

    A card photographed at an angle is a trapezoid, not a rotated rectangle, and
    `minAreaRect` can only give the latter -- it circumscribes the trapezoid, so
    it reads too wide (real cards measured 1.485-1.51 against instax's 1.593)
    and, used as the crop source, leaves `warp`'s perspective transform nothing
    to correct: it degenerates to an affine map, so the crop keeps the keystone
    and spills desk on the near edge. Fitting the actual corners fixes both.

    Returns None unless the fit really looks like one card seen at an angle:
    exactly four convex corners, opposite sides within CARD_OPP_MIN of each
    other, and the quad filling CARD_AREA_MIN of its own bounding rectangle.
    Merged multi-print blobs fail these comfortably (0.52-0.90 against a real
    card's 0.98+), so this can't quietly turn a pile into a card.
    """
    comp = (labels == idx).astype(np.uint8)
    contour = max(cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0],
                  key=cv2.contourArea)
    peri = cv2.arcLength(contour, True)
    quad = None
    for frac in np.arange(0.005, 0.10, 0.002):       # loosen until it simplifies to 4 corners
        ap = cv2.approxPolyDP(contour, frac * peri, True)
        if len(ap) == 4:
            quad = ap.reshape(4, 2).astype(np.float32)
            break
    if quad is None or not cv2.isContourConvex(quad):
        return None

    centre = quad.mean(axis=0)                        # order corners by angle
    quad = quad[np.argsort(np.arctan2(quad[:, 1] - centre[1], quad[:, 0] - centre[0]))]
    e = [float(np.linalg.norm(quad[(i + 1) % 4] - quad[i])) for i in range(4)]
    if min(e) < 1:
        return None
    if (min(e[0], e[2]) / max(e[0], e[2]) < CARD_OPP_MIN
            or min(e[1], e[3]) / max(e[1], e[3]) < CARD_OPP_MIN):
        return None
    rect_area = cv2.contourArea(cv2.boxPoints(cv2.minAreaRect(quad)))
    if rect_area < 1 or cv2.contourArea(quad) / rect_area < CARD_AREA_MIN:
        return None

    if (e[0] + e[2]) < (e[1] + e[3]):                 # long edge first, as _blob_detection
        quad = np.roll(quad, -1, axis=0)
        e = [float(np.linalg.norm(quad[(i + 1) % 4] - quad[i])) for i in range(4)]
    return quad / sc, (e[0] + e[2]) / (e[1] + e[3])


def _blob_detection(labels: np.ndarray, idx: int, sc: float) -> Detection | None:
    """minAreaRect + fill for one connected component, scaled to full-res coords."""
    comp = (labels == idx).astype(np.uint8)
    contour = max(cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0],
                  key=cv2.contourArea)
    hull = cv2.convexHull(contour)
    rect = cv2.minAreaRect(hull)
    (rw, rh) = rect[1]
    if min(rw, rh) < 1:
        return None

    box = cv2.boxPoints(rect)
    edges = [np.linalg.norm(box[(i + 1) % 4] - box[i]) for i in range(4)]
    if (edges[0] + edges[2]) < (edges[1] + edges[3]):
        box = np.roll(box, -1, axis=0)               # long edge first
    edges = [np.linalg.norm(box[(i + 1) % 4] - box[i]) for i in range(4)]

    return Detection(
        quad=box / sc,
        # The blob's own outline, for callers that need its true extent. Its
        # minAreaRect is a *rotated* rectangle, so on a tilted pile the corners
        # bound far more than the prints -- one 3583x2698 frame produced a corner
        # bbox of x[-17,3512] y[-475,3179], and the crop built on it cut a print
        # in half. The hull never leaves the prints.
        hull=hull.reshape(-1, 2).astype(np.float32) / sc,
        aspect=(edges[0] + edges[2]) / (edges[1] + edges[3]),
        # fill measured on the hull, so a frame with an unfilled middle still scores ~1
        fill=cv2.contourArea(hull) / (rw * rh),
        # raw contour vs. hull: a tight grid of several cards can fill a rect
        # almost as well as one real card (high `fill`), but the seams between
        # cards leave notches in the raw mask that only the hull smooths over.
        # A real card's border has no seams, so its raw contour already *is*
        # its hull -- solidity lands at 1.0, not just close to it.
        solidity=cv2.contourArea(contour) / cv2.contourArea(hull),
        area=(rw * rh) / (sc * sc),
    )


def _card_detection(labels: np.ndarray, idx: int, sc: float) -> Detection | None:
    """_blob_detection, preferring the blob's real corners when they look like
    one card seen at an angle: minAreaRect circumscribes a keystoned card,
    reading too wide and cropping it off-square. Only detect_print wants this --
    detect_all_prints feeds align_multi, which wants each blob's minAreaRect tilt.

    `rect_aspect` keeps the original measurement so the near-miss band, which
    was calibrated on it, keeps classifying the same photos the same way.
    """
    d = _blob_detection(labels, idx, sc)
    if d is None:
        return None
    d.rect_aspect = d.aspect
    cq = _card_quad(labels, idx, sc)
    if cq is not None:
        d.quad, d.aspect = cq
        d.cornered = True
    return d


def detect_print(path: str, size: int = 1100) -> Detection:
    """Find a single print by its white paper frame: bright *and* near-neutral.

    Ported from checleaner.html, which finds this more reliably than the
    "everything that isn't desk" approach tried first: a print's dark photo
    area is often as dark and as warm as walnut, so that mask comes out as a
    hollow frame and any bright patch of desk merges into it. Bright-and-
    neutral is the more distinctive feature -- desk is never both. On the
    same 11 photos this landed aspects at 1.568-1.611 against the old
    method's 1.54-1.62; see docs/PIPELINE.md.
    """
    seg = _segment_prints(path, size)
    if seg is None:
        return Detection()                            # unreadable
    big = seg["big"]
    if not big:
        return Detection()                            # no print found

    idx = _largest_blob(seg)
    d = _card_detection(seg["labels"], idx, seg["sc"])
    if d is None:
        return Detection(n_blobs=len(big))            # degenerate fit
    # Count card-shaped blobs, not every bright one. The largest is the primary
    # print and always counts; a secondary blob counts only if it is itself
    # rectangular enough to be a real second print (>= PRINT_FILL), so a desk
    # highlight can't make a clean single card read as multi-print.
    n = 1
    for i in big:
        if i == idx:
            continue
        di = _blob_detection(seg["labels"], i, seg["sc"])
        if di is not None and di.fill >= PRINT_FILL:
            n += 1
    d.n_blobs = n
    # A second reading of the same blob, with any bridged-on desk glare cut off.
    # It is an alternative, not a replacement -- see single_fit for when it is
    # allowed to stand, and docs/PIPELINE.md § 3 for why it must not simply
    # replace the first. Built last so it inherits the finished blob count.
    d.sheen_free = _trimmed_detection(seg, idx, d)
    d.paper_only = _paper_only_detection(seg, idx, d)
    return d


def _trimmed_detection(seg, idx: int, raw: Detection):
    """`raw` re-measured on the sheen-free box, or None if there is nothing to cut.

    Desk glare next to a print segments as paper and the 43-px close welds it on,
    so the rectangle fitted to the blob is pulled out to cover desk: one real
    single card read aspect 1.434, fill 0.858 with a glare patch hanging off its
    corner, against 1.576 / 0.998 once cut. `_sheen_free_bbox` already finds the
    right box -- this just measures inside it.
    """
    labels = _sheen_free_labels(seg, idx)
    if labels is None:
        return None
    d = _card_detection(labels, 1, seg["sc"])
    if d is not None:
        d.n_blobs = raw.n_blobs
    return d


def _paper_only_detection(seg, idx: int, raw: Detection):
    """The one card in the blob when only paper as bright as the frame's white
    counts, or None if what that leaves, or what it discards, looks wrong.

    `_sheen_free_bbox` tells sheen from card by how each piece ends, which needs
    them to be separate pieces with soft ends. A sheen on textured wood is neither:
    it runs straight into the card, and its own grain is as crisp as an edge (451
    on one photo, against CARD_EDGE_SHARP's 450). A pale desk is worse, the whole
    frame being one blob. Both are still dimmer than the card lying on them.

    Not usable as the first look: some sheen is as bright as paper, and a print in
    poorer light than its neighbours drops out exactly as desk does. So a card has
    to be left with its four corners, and what was dropped has to be dim and hold
    no photo window.
    """
    mask = ((seg["bright"] > PAPER_STRICT) & seg["neutral"]).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    labels, stats, big = _paper_blobs(mask)
    if not big:
        return None
    d = _card_detection(labels, _largest_blob(dict(stats=stats, big=big)), seg["sc"])
    if d is None or not d.cornered:
        return None

    card = np.zeros(labels.shape, np.uint8)
    cv2.fillConvexPoly(card, np.round(d.quad * seg["sc"]).astype(np.int32), 1)
    card = cv2.dilate(card, np.ones((9, 9), np.uint8)) > 0      # and its soft rim
    blob = np.isin(seg["labels"], seg["big"])
    cut = blob & ~card
    if cut.sum() < DESK_CUT_MIN * blob.sum():
        return None
    paper = cut & seg["raw"]
    if not paper.any() or np.median(seg["bright"][paper]) >= DESK_DIM:
        return None
    # Judged before the close, which fills a window in as readily as a gap
    holes = paper_holes(seg["raw"] | card)
    if (holes[2][1:, cv2.CC_STAT_AREA] > WINDOW_MIN_FRAC * holes[0].size).any():
        return None
    d.n_blobs = raw.n_blobs
    return d


def single_gate(det: Detection, args) -> bool:
    """Is this blob confidently one card? Shape only -- see single_fit."""
    if det is None or det.quad is None:
        return False
    # A fitted four-corner card (det.cornered) has already proved itself
    # rectangular in a way a merged pile can't fake, so it earns a small
    # solidity relaxation -- an angled card's mask edge is slightly raggeder
    # than a square-on one's. See CARD_SOLIDITY_MIN.
    solidity_floor = (min(args.min_solidity, CARD_SOLIDITY_MIN)
                      if det.cornered else args.min_solidity)
    return (args.aspect_lo <= det.aspect <= args.aspect_hi
            and det.fill >= args.min_fill
            and det.solidity >= solidity_floor)


def single_fit(det: Detection, args) -> tuple[bool, Detection]:
    """Whether this photo holds one croppable card, and the fit to crop it by.

    Normally the blob's own measurements decide. If they don't, and the *shape*
    is what failed, the sheen-free reading of the same blob gets one try: an
    appendage of desk glare distorts the fitted rectangle, and cutting it off is
    exactly what `_sheen_free_bbox` is for.

    Only the shape may be rescued this way. A blob that failed on fill or
    solidity while its aspect was already card-like failed because its *outline*
    is ragged, and that is what a pile of prints looks like from the outside --
    trimming a bounding box off one would launder a real row into a card and the
    crop would warp it. The library has one photo of each kind and they separate
    cleanly on this: the single reads aspect 1.434 (outside the band, rescued),
    the three-print row reads 1.581 (inside it, refused, fill 0.863).

    `paper_only` comes last and is held to no such rule, because it isn't a
    trimmed box: it finds the card's own four corners, and gives nothing at all
    unless what it left out was desk.
    """
    if det.quad is None or det.n_blobs != 1:
        return False, det
    if single_gate(det, args):
        return True, det
    if (det.sheen_free is not None
            and not (args.aspect_lo <= det.aspect <= args.aspect_hi)
            and single_gate(det.sheen_free, args)):
        return True, det.sheen_free
    if det.paper_only is not None and single_gate(det.paper_only, args):
        return True, det.paper_only
    return False, det


def classify(det: Detection, args, windows: int | None = None) -> str:
    """The verdict on one photo: "single", "single?" (a near-miss) or "multi".

    One copy, shared by run() and tools/detect.py. There used to be two, and the
    preview lied: the photo-window backstop went into run() and was never
    mirrored, so detect.py reported "single" for two files a real run demoted.

    `windows` is count_windows()'s answer, and not optional in spirit: without
    it this is only the shape half of the decision. run() asks for that half
    first because a "multi" can't be changed by the count, so needn't pay for it.
    """
    single, _ = single_fit(det, args)
    # Near-miss stays on the blob's own minAreaRect aspect, which is what this
    # band was calibrated against; reading it off the corner fit instead pulls in
    # photos that were classifying fine as multi-print.
    near_miss = (det.quad is not None and det.n_blobs == 1
                 and 1.40 <= det.rect_aspect <= 1.90)
    # Photo-window backstop for a single card-shaped blob: several prints in a
    # tidy row merge into one clean rectangle that can pass the tight single test
    # outright (aspect in range, no seams for fill/solidity to catch -- this is
    # exactly how a real 3-print row got cropped as one card) or land just
    # outside it as a near-miss. Either way, a blob enclosing many photo windows
    # can't be one card, so overrule it. Only the high side is evidence: a low
    # count proves nothing (count_windows). Two thresholds, not one: overruling a
    # *confident* card fit needs more evidence than overruling a near-miss,
    # because the two mistakes cost different things (see CARD_WINDOWS). A real
    # card whose picture is bright enough to segment as paper leaves specks
    # rather than one window and can reach 7 of them.
    if (single or near_miss) and windows is not None:
        if windows >= (args.card_windows if single else args.multi_windows):
            return "multi"
    return "single" if single else "single?" if near_miss else "multi"


def detect_all_prints(path: str, size: int = 1100) -> list[Detection]:
    """Every print-sized blob in the photo, not just the largest.

    Used to align a multi-print photo (see align_multi), where every print
    that segmented cleanly should count, not just the biggest one.
    """
    seg = _segment_prints(path, size)
    if seg is None:
        return []
    dets = []
    for idx in seg["big"]:
        # Cut any bridged-on desk sheen off the blob before measuring it, so the
        # crop drawn from these quads frames the prints and not the desk beside
        # them. The blob itself stands when no sheen can be told apart.
        trimmed = _sheen_free_labels(seg, idx)
        d = _blob_detection(trimmed, 1, seg["sc"]) if trimmed is not None else None
        if d is None:
            d = _blob_detection(seg["labels"], idx, seg["sc"])
        if d is None:
            continue
        d.window_tilts = _window_tilts(seg["labels"], idx)
        d.edge_dirs = _edge_dirs(seg["labels"], idx)
        dets.append(d)
    if not dets:
        return []                                     # no print in the frame
    # Desk glare gets its own blob here just as it does in detect_print, and it
    # is worse in this direction: align_multi crops around the *union* of every
    # blob, so one bright patch off in a corner drags the crop out to cover it
    # and the whole photo declines as uncroppable.
    #
    # Rectangularity alone can't sort this out, because a *pile* of scattered
    # prints is one blob that legitimately fills its bounding rect poorly (0.844
    # on one of these -- barely above the glare's 0.815). Size alone can't
    # either, since a lone card really can be small in frame. Together they can:
    # a real card is always rectangular, and a real pile is never small. So keep
    # a blob if it is either substantial next to the biggest one or card-shaped;
    # the glare that started this was 10% of the largest blob at fill 0.815.
    biggest = max(d.area for d in dets)
    return [d for d in dets
            if d.area >= 0.25 * biggest or d.fill >= PRINT_FILL] or dets


# A hole smaller than this fraction of the blob's bounding box is ink or a speck,
# not a print's picture area.
WINDOW_MIN_FRAC = 0.005


def paper_holes(paper: np.ndarray):
    """The holes enclosed by a paper mask -- one per print's picture area.

    Returns (mask cropped to its bounding box, hole labels, stats, centroids),
    the last three as connectedComponentsWithStats gives them.

    The flood fill seeds from a padded border, not the bbox corner: the corner
    of a tilted blob's bbox can be *inside* the blob, and seeding there marks
    the wrong region as exterior (cost a real debugging session in the
    abandoned split_prints work this is salvaged from).
    """
    ys, xs = np.where(paper)
    sub = paper[ys.min():ys.max() + 1, xs.min():xs.max() + 1].astype(np.uint8)
    filled = np.pad(1 - sub, 1, constant_values=1)     # 1 = not paper
    ffmask = np.zeros((filled.shape[0] + 2, filled.shape[1] + 2), np.uint8)
    cv2.floodFill(filled, ffmask, (0, 0), 2)           # 2 = outside; 1 is left = enclosed
    holes = (filled[1:-1, 1:-1] == 1).astype(np.uint8)
    _, lbl, stats, cent = cv2.connectedComponentsWithStats(holes, 8)
    return sub, lbl, stats, cent


def _window_tilts(labels: np.ndarray, idx: int):
    """(tilt, area) for each rectangle-like photo window enclosed by one blob.

    A window is a print's own picture area, so its rectangle is the *card's*
    rectangle -- which is what alignment actually wants. The merged blob's
    minAreaRect is not: on a staggered pile its tilt is a property of the
    arrangement's outline, not of any card (one photo's blob read -2.13 degrees
    while all eight of its windows agreed on roughly level), and a sheen bridged
    onto the blob skews it further. Windows are immune to both -- they sit inside
    the cards, where neither the staggering nor the desk reaches.

    Only windows that are themselves near-rectangular count: a window merged into
    the border by bright print content comes out a ragged blob whose minAreaRect
    tilt means nothing.
    """
    sub, lbl, stats, _ = paper_holes(labels == idx)
    area_min = WINDOW_MIN_FRAC * sub.size

    out = []
    for i in range(1, len(stats)):
        area = stats[i, cv2.CC_STAT_AREA]
        if area <= area_min:
            continue
        cnts = cv2.findContours((lbl == i).astype(np.uint8),
                                cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
        if not cnts:
            continue
        rect = cv2.minAreaRect(max(cnts, key=cv2.contourArea))
        rw, rh = rect[1]
        if min(rw, rh) < 5 or area / max(rw * rh, 1e-6) < WINDOW_RECT_MIN:
            continue
        out.append((_tilt_deg(cv2.boxPoints(rect)), float(area)))
    return out


def count_windows(path: str, size: int = 1400) -> int | None:
    """How many photo windows the largest paper blob encloses.

    Disambiguates a near-miss: prints that overlap merge into one blob whose
    shape statistics can beat a genuine card's (white border on white border
    leaves no seam for fill or solidity to catch), but each print's *picture*
    stays dark and separate -- a hole in the paper mask. One card has one
    window, fragmented at most into a few pieces where bright content (a white
    blouse, a pale wall) bridges it to the border; across the whole library the
    worst genuine single measured 6 fragments, while merged multi-print blobs
    run 7-18. So a high count is proof of several prints, while a low count
    proves nothing -- which is why the caller treats only the high side as
    evidence.
    """
    seg = _segment_prints(path, size)
    if seg is None or not seg["big"]:
        return None
    sub, _, stats, _ = paper_holes(seg["labels"] == _largest_blob(seg))
    return int((stats[1:, cv2.CC_STAT_AREA] > WINDOW_MIN_FRAC * sub.size).sum())


def _edge_dirs(labels: np.ndarray, idx: int) -> list:
    """(angle mod 90, length) for every straight run of this blob's outline.

    A card's own edges are the most direct evidence of its angle there is, and
    unlike a fitted rectangle they survive everything that makes a merged blob's
    rectangle meaningless: staggering a row rotates the pile's *outline* while
    every card edge in it stays put, and prints that overlap add a step to the
    outline without bending either card's border. Ink can't reach them either,
    since it lands inside the paper rather than on its silhouette.

    Lengths are what a run is worth, so `_dominant_tilt` can weight by them --
    a card's long straight border should outvote the short jags where the mask
    turns a corner or a sheen fades out. `approxPolyDP` at 2 px is the point of
    the whole thing: it keeps a straight border as one long run and breaks a
    soft or wandering boundary into many short ones, so the weighting sorts
    real edges from noise on its own without a separate test.
    """
    comp = (labels == idx).astype(np.uint8)
    out = []
    for c in cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0]:
        if cv2.contourArea(c) < 500:
            continue
        poly = cv2.approxPolyDP(c, 2.0, True).reshape(-1, 2).astype(np.float64)
        for i in range(len(poly)):
            v = poly[(i + 1) % len(poly)] - poly[i]
            length = float(np.hypot(v[0], v[1]))
            if length < EDGE_MIN_LEN:
                continue
            out.append((float(np.degrees(np.arctan2(v[1], v[0])) % 90), length))
    return out


def _circular_tilt(angles, weights):
    """Weighted circular mean of angles that live mod 90, and how much they agree.

    Returns (tilt in [-45, 45), resultant length in [0, 1]). The quadrupling is
    the same wraparound fix as _tilt_deg: a rectangle looks identical every 90
    degrees, so +44 and -44 are two degrees apart and a plain mean of them would
    wrongly land on 0. The resultant length falls out of the same arithmetic for
    free, and says how tightly the inputs cluster -- 1 when they are all parallel
    (or perpendicular), near 0 when they point every which way.
    """
    theta4 = np.radians(np.asarray(angles, dtype=float)) * 4
    w = np.asarray(weights, dtype=float)
    sin, cos = np.average(np.sin(theta4), weights=w), np.average(np.cos(theta4), weights=w)
    deg = np.degrees(np.arctan2(sin, cos)) / 4 % 90
    return float(deg - 90 if deg >= 45 else deg), float(np.hypot(sin, cos))


def _tilt_deg(quad: np.ndarray) -> float:
    """A blob's tilt from axis-aligned, folded into [-45, 45).

    A rectangle looks the same every 90 degrees, so its long edge's raw angle
    isn't the right thing to average across blobs -- two prints tilted +44 and
    -44 degrees are actually within 2 degrees of each other, not 88.
    """
    v = quad[1] - quad[0]
    deg = float(np.degrees(np.arctan2(v[1], v[0]))) % 90
    return deg - 90 if deg >= 45 else deg


def _dominant_tilt(dets: list[Detection]) -> float:
    """How far off level the prints in this frame are, mod 90.

    Three sources in order of trust -- the prints' own edges, their photo
    windows, their fitted rectangles -- each falling through to the next when it
    can't be relied on. Everything is weighted (by edge length squared, window
    area, blob area) so that a couple of small false-positive blobs, short jags
    in a mask or specks of ink can't outvote the actual prints, and everything
    is averaged on the circle: mod 90, a plain mean of +44 and -44 would land on
    0 rather than the true answer of roughly +45. See docs/PIPELINE.md § 6.
    """
    # First choice: the prints' own edges, weighted by length squared. Squared
    # rather than plain because the question is which *direction* the outline
    # commits to, and one 400 px card border is far better evidence of that than
    # fifty 8 px jags that happen to add up to the same total -- plain length
    # lets the jags outvote the border on a ragged mask.
    dirs = [e for d in dets for e in d.edge_dirs]
    if dirs:
        tilt, agree = _circular_tilt([a for a, _ in dirs],
                                     [L * L for _, L in dirs])
        if agree >= TILT_COHERENCE:
            return tilt
        # Below the gate the edges disagree, which on this library means a card
        # steeply enough keystoned that its four borders genuinely aren't two
        # pairs of parallels any more. The angle is then a real measurement of
        # something that isn't a rotation, so fall through rather than act on it.
        # Measured on 140 photos: above the gate the edge angle beats what
        # follows on 47 files and loses on 16, and every loss is in the fourth
        # decimal of axis-alignment; below it that reverses. The gate sits in an
        # empty band -- nothing in the library scores between 0.90 and 0.95.

    # Next: the photo windows' own angles, if enough of them are trustworthy. A
    # merged blob's rectangle describes the *pile's outline*, which on a
    # staggered arrangement is tilted even when every card in it is level, and a
    # bridged-on sheen tilts it further. The windows sit inside the cards, out of
    # reach of both. Falls back to the blob rectangles when too few windows are
    # rectangular enough to trust (see _window_tilts).
    windows = [wt for d in dets for wt in d.window_tilts]
    if len(windows) >= MIN_TILT_WINDOWS:
        return _circular_tilt([t for t, _ in windows], [a for _, a in windows])[0]
    return _circular_tilt([_tilt_deg(d.quad) for d in dets],
                          [d.area for d in dets])[0]


# Preferred crop shapes for multi-print photos, tried in addition to the
# frame's own ratio. Order doesn't matter (best fit wins); add new shapes here.
# Deliberately no 9:16 -- an ultra-tall crop of prints on a desk reads as an
# accident, not a composition.
CROP_ASPECTS = [
    ("4:3", 4 / 3),
    ("3:4", 3 / 4),
    ("1:1", 1.0),
    ("16:9", 16 / 9),
]
# Breathing room around the prints in an aligned crop, as a fraction of the
# prints' own extent -- taken only when there's desk to spend on it (see the
# fallback in align_multi), so a frame-filling pile still crops rather than
# leaving prints jammed to the edge or declining outright.
CROP_MARGIN = 0.04
# How finely align_multi may ration that margin when the desk is one-sided and
# the whole of it would only fit off-centre. See align_multi.
CROP_MARGIN_STEPS = 4
# How far past the detection blob to look for the prints' true paper extent,
# as a fraction of the blob's own size. See _paper_bbox.
PAPER_HALO = 0.20
# Least a crop's smaller margin may be as a fraction of its larger one, on the
# same axis, before the crop counts as lopsided and the photo is left whole.
# See align_multi's lopsided().
CROP_BALANCE = 0.25


def _paper_bbox(bgr: np.ndarray, blob_bbox, scale=0.25):
    """Bounding box `(cx, cy, half_w, half_h)` of the bright, near-neutral paper
    inside `blob_bbox`, or None to fall back to the blob's own bbox.

    Used to crop a multi-print frame to the *actual prints* rather than the raw
    detection blob. The segmentation close that bridges each print's photo
    window also reaches past the prints -- into desk glare, a cast shadow, or a
    dark gap between scattered cards -- extending the blob beyond the real paper.
    Cropping to that blob then either lops a margin off one side (the crop slides
    to the blob's phantom centre) or, on a scattered pile, cuts a real card off
    the edge. Paper here is bright-and-neutral *opened but not closed* (the close
    is exactly what overshot), so its bbox is the true card extent -- centre and
    size both come from it.

    Trusted only when it tracks the blob's size: much smaller means the test
    missed prints, much larger means it grabbed a wall or blown desk. Otherwise
    the blob bbox stands.
    """
    x0, y0, x1, y1 = blob_bbox
    # Search the blob's bbox plus a modest halo, not the whole rotated frame.
    # The halo matters in both directions: the segmentation can clip a card's
    # outer border (the blob's rect then cuts a whole print row off the crop),
    # so paper just outside the blob has to be reachable -- but searching the
    # entire frame instead pulls in distant bright patches, over-growing the
    # crop until it no longer fits and align_multi declines outright.
    hx, hy = PAPER_HALO * (x1 - x0), PAPER_HALO * (y1 - y0)
    ix0, iy0 = max(0, int(x0 - hx)), max(0, int(y0 - hy))
    ix1, iy1 = min(bgr.shape[1], int(x1 + hx)), min(bgr.shape[0], int(y1 + hy))
    if ix1 - ix0 < 4 or iy1 - iy0 < 4:
        return None
    region = bgr[iy0:iy1, ix0:ix1]
    small = cv2.resize(region, (0, 0), fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(cv2.GaussianBlur(small, (5, 5), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
    L, A, B = lab[:, :, 0], lab[:, :, 1], lab[:, :, 2]
    pm = ((L > 0.62 * np.percentile(L, 99)) & (np.hypot(A - 128, B - 128) < 16)).astype(np.uint8)
    pm = cv2.morphologyEx(pm, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    if int(pm.sum()) < 200:
        return None

    # Keep only paper that actually belongs to this pile -- components reaching
    # into the blob's own footprint. A card whose border the segmentation clipped
    # is contiguous with the pile and survives; an unrelated bright patch out in
    # the halo does not, which is what kept the crop from ballooning until it no
    # longer fitted (three photos declined outright before this).
    n, lbl, st, _ = cv2.connectedComponentsWithStats(pm, 8)
    bx0, by0 = (x0 - ix0) * scale, (y0 - iy0) * scale
    bx1, by1 = (x1 - ix0) * scale, (y1 - iy0) * scale
    kept = np.zeros_like(pm)
    for i in range(1, n):
        cx0, cy0 = st[i, cv2.CC_STAT_LEFT], st[i, cv2.CC_STAT_TOP]
        cx1 = cx0 + st[i, cv2.CC_STAT_WIDTH]
        cy1 = cy0 + st[i, cv2.CC_STAT_HEIGHT]
        if st[i, cv2.CC_STAT_AREA] < 50:
            continue
        if cx1 > bx0 and cx0 < bx1 and cy1 > by0 and cy0 < by1:
            kept[lbl == i] = 1
    ys, xs = np.where(kept)
    if len(ys) == 0:
        return None
    kx0, kx1, ky0, ky1 = xs.min(), xs.max(), ys.min(), ys.max()

    # No edge-coverage trim here. One used to live at this point, to shave a
    # sheen fringe hugging one side, but it cannot tell that fringe from the
    # leading corner of a *tilted* card, whose coverage ramps up just as gently
    # (1% rising to 5% over 164 columns on one photo) -- and it cut 656 px off a
    # real print doing so. Sheen is now removed from the blob itself, by how
    # crisply each piece of paper ends (`_sheen_free_bbox`), which a tilted
    # corner passes because its edge is sharp whatever its coverage.
    px0 = ix0 + kx0 / scale
    px1 = ix0 + kx1 / scale
    py0 = iy0 + ky0 / scale
    py1 = iy0 + ky1 / scale
    pw, ph, bw, bh = px1 - px0, py1 - py0, x1 - x0, y1 - y0
    if not (0.5 * bw <= pw <= 1.3 * bw and 0.5 * bh <= ph <= 1.3 * bh):
        return None
    return (px0 + px1) / 2, (py0 + py1) / 2, pw / 2, ph / 2


def align_multi(img: np.ndarray, dets: list[Detection], turn: int = 0):
    """Rotate and crop a multi-print photo so the prints sit level and centred.

    Rotates the whole frame by the dominant tilt of the detected prints plus
    `turn` quarter-turns (CCW, from content_rotation -- folded into the same
    warp so the crop shape is chosen for the *final* orientation; cropping
    first and turning after would silently convert a chosen 16:9 into the 9:16
    that CROP_ASPECTS deliberately excludes), then crops around the prints'
    union bounding box with equal margins top/bottom and left/right.

    The crop shape is the best fit from CROP_ASPECTS: for each candidate, the
    tightest crop at that ratio still containing every print pins one axis
    (zero margin) and leaves the excess on the other, so the candidate with the
    most balanced horizontal-vs-vertical margins is simply the one closest to
    the prints' own bounding-box shape. The crop is never grown beyond tightest
    to force the margins equal -- that would buy symmetry with desk. If no
    candidate fits inside the photo, the frame's own ratio is the fallback.

    Returns None -- leave the photo whole, today's existing behaviour --
    rather than force a crop that reaches into the blank corners the rotation
    opens up. These photos usually have generous desk margin, so that should
    be rare, but a photo where the prints already fill the frame edge to edge
    can't be centred without padding that isn't there.
    """
    if not dets:
        return None
    h, w = img.shape[:2]
    tilt = _dominant_tilt(dets)
    angle = tilt + 90.0 * (turn % 4)

    center = (w / 2, h / 2)
    M = cv2.getRotationMatrix2D(center, angle, 1.0)
    cos, sin = abs(M[0, 0]), abs(M[0, 1])
    new_w, new_h = int(h * sin + w * cos), int(h * cos + w * sin)
    M[0, 2] += new_w / 2 - center[0]
    M[1, 2] += new_h / 2 - center[1]
    rotated = cv2.warpAffine(img, M, (new_w, new_h), flags=cv2.INTER_LANCZOS4)

    # Outline, not rectangle corners: a blob's minAreaRect is rotated, so once
    # the frame is turned its corners bound far more than the prints do.
    pts = np.concatenate([d.hull if d.hull is not None else d.quad for d in dets])
    pts = cv2.transform(pts.reshape(-1, 1, 2).astype(np.float32), M).reshape(-1, 2)
    x0, y0 = pts.min(axis=0)
    x1, y1 = pts.max(axis=0)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    bw2, bh2 = (x1 - x0) / 2, (y1 - y0) / 2

    # Crop to the *actual* paper, not the raw blob: the blob can overshoot the
    # prints (desk glare or a dark gap bridged in by the segmentation close),
    # which either slides the crop off centre -- one margin vanishing while the
    # opposite grows -- or, on a scattered pile, cuts a card off the edge. Both
    # centre and size come from the paper bbox when it's trustworthy.
    pb = _paper_bbox(rotated, (x0, y0, x1, y1))
    if pb is not None:
        cx, cy, bw2, bh2 = pb

    # does a crop stay inside the photo's real (unrotated) footprint, or would
    # it reach past an edge into the blank fill the rotation opened up?
    invM = cv2.invertAffineTransform(M)

    # Place a crop of this size so it stays inside the photo's real (unrotated)
    # footprint rather than reaching into the blank the rotation opened up.
    # Returns the centre to use, or None if the size simply cannot fit.
    #
    # Nudging beats refusing: a pile that nearly fills the frame produces a crop
    # whose *size* fits but which sits a few pixels over one edge (one real photo
    # missed by 14 px of 4080, another by 1 px), and declining there throws away
    # a good crop over an offset. Prints stay centred to within that nudge.
    pad = 0.002 * max(w, h)

    def place(hw, hh, iters=8):
        px, py = cx, cy
        # How far the crop may slide off the prints' centre: exactly its own
        # slack, the margin it has beyond them. Inside that a print can never
        # leave the crop, and outside it one always does -- which is the whole
        # question, so this is the cap rather than some fraction. A crop pinned
        # tight on an axis (slack 0) cannot move along it at all.
        # `pad` of leeway on top: the same hair the frame test already allows,
        # so a crop pinned tight on an axis can still absorb the pixel or two a
        # fractional tilt costs it at the corners.
        slack_x, slack_y = max(0.0, hw - bw2) + pad, max(0.0, hh - bh2) + pad
        R = M[:, :2]                                   # original -> rotated, rotation only
        for _ in range(iters):
            if abs(px - cx) > slack_x + 0.5 or abs(py - cy) > slack_y + 0.5:
                return None
            corners = np.array([[px - hw, py - hh], [px + hw, py - hh],
                                [px + hw, py + hh], [px - hw, py + hh]], np.float32)
            b = cv2.transform(corners.reshape(-1, 1, 2), invM).reshape(-1, 2)
            lo_x, hi_x = b[:, 0].min(), b[:, 0].max()
            lo_y, hi_y = b[:, 1].min(), b[:, 1].max()
            if lo_x < -pad and hi_x > w + pad:
                return None                            # too wide to fit at all
            if lo_y < -pad and hi_y > h + pad:
                return None                            # too tall to fit at all
            dx = (-lo_x if lo_x < 0 else 0.0) - (hi_x - w if hi_x > w else 0.0)
            dy = (-lo_y if lo_y < 0 else 0.0) - (hi_y - h if hi_y > h else 0.0)
            if abs(dx) <= 0.5 and abs(dy) <= 0.5:
                return px, py
            shift = R @ np.array([dx, dy], np.float64)
            px += float(shift[0])
            py += float(shift[1])
        return None

    def lopsided(hw, hh, px, py):
        """True if a crop leaves one side of the prints flush against the edge
        while the opposite side carries real desk. That reads worse than not
        cropping at all -- even margins, or none anywhere, both look deliberate;
        one bare edge facing a wide one looks like a mistake."""
        pairs = (((cx - bw2) - (px - hw), (px + hw) - (cx + bw2)),
                 ((cy - bh2) - (py - hh), (py + hh) - (cy + bh2)))
        for a, b in pairs:
            lo, hi = min(a, b), max(a, b)
            if hi > 0.04 * max(hw, hh) and lo < CROP_BALANCE * hi:
                return True
        return False

    def choose(shrink):
        found = None
        for label, r in CROP_ASPECTS:
            hh = max(bh2 * shrink, bw2 * shrink / r)
            hw = hh * r
            at = place(hw, hh)
            if at is None or lopsided(hw, hh, *at):
                continue
            # excess margin (0 on the pinned axis), plus however far the crop had
            # to slide to fit -- so a shape that sits centred beats one that only
            # works jammed against an edge, and the desk stays even where it can.
            score = (abs((hw - bw2) - (hh - bh2))
                     + 2 * (abs(at[0] - cx) + abs(at[1] - cy)))
            if found is None or score < found[0]:
                found = (score, label, hw, hh)
        return found

    # No shrink-to-fit fallback. One used to live here, retrying the target a few
    # percent smaller when nothing placed, on the theory that it would eat the
    # leftover sheen. It ate prints instead -- three photos came back with a whole
    # row cut off -- because the crop must *contain* the prints and shrinking it
    # below their own extent cannot do anything else. A photo left whole is a far
    # better outcome than one with a row missing, and the original-ratio fallback
    # below already rescues most of these.
    best = choose(1.0)
    if best is not None:
        _, crop_label, hw, hh = best
        # A little breathing room so prints aren't jammed against the crop edge
        # on the pinned axis -- but only if there's desk to spend on it, and
        # only *after* the shape is settled: growing before choosing would let
        # a frame-filling pile pick a worse-fitting aspect just because the
        # better one no longer fit with margin added.
        #
        # Take as much of it as can be spent *evenly*, not all of it. Growing
        # widens the crop on both sides at once, so where the desk is one-sided
        # the full margin doesn't fit centred and `place` slides the crop to
        # make it fit -- which puts every new pixel of margin on one side, the
        # exact lopsidedness the margin was meant to avoid. One real frame had
        # its prints 36 px from the left edge and 330 from the right: the
        # ungrown 4:3 crop sat dead centre on them, and the fully grown one came
        # out with 36 px of desk on the left against 110 on the right. Stepping
        # the margin down until it places without sliding gives that frame an
        # even 36 px on both sides instead. `lopsided` doesn't catch this on its
        # own -- 36 against 110 is within CROP_BALANCE -- and loosening it far
        # enough to would start refusing crops that are merely tight.
        for step in range(CROP_MARGIN_STEPS, 0, -1):
            g = 1 + CROP_MARGIN * step / CROP_MARGIN_STEPS
            gw, gh = hw * g, hh * g
            at = place(gw, gh)
            if at is None or lopsided(gw, gh, *at):
                continue
            if abs(at[0] - cx) > pad or abs(at[1] - cy) > pad:
                continue                               # only fits off-centre
            hw, hh = gw, gh
            break
    else:
        # the frame's own shape (as turned) -- exactly the pre-CROP_ASPECTS
        # behaviour, and by construction of new_w/new_h it can only fail the
        # footprint test through the tilt, same as before
        ratio = (w / h) if turn % 2 == 0 else (h / w)
        hh = max(bh2, bw2 / ratio)
        hw = hh * ratio
        at = place(hw, hh)
        if at is None or lopsided(hw, hh, *at):
            return None
        crop_label = "original"

    cx, cy = place(hw, hh)
    x0i, y0i = max(0, int(round(cx - hw))), max(0, int(round(cy - hh)))
    x1i, y1i = min(new_w, int(round(cx + hw))), min(new_h, int(round(cy + hh)))
    crop = rotated[y0i:y1i, x0i:x1i]
    return crop, dict(align_tilt=round(tilt, 2), align_n=len(dets), align_crop=crop_label)


def warp(img: np.ndarray, quad: np.ndarray, out_w: int) -> np.ndarray:
    """Perspective-correct the quad onto a portrait canvas of exact instax shape."""
    out_h = int(round(out_w * ASPECT))
    q = np.asarray(quad, np.float32)
    e = [np.linalg.norm(q[(i + 1) % 4] - q[i]) for i in range(4)]
    if (e[0] + e[2]) < (e[1] + e[3]):
        q = np.roll(q, -1, axis=0)
    q = q[::-1].copy()                               # keep handedness: no mirroring
    dst = np.array([[0, 0], [0, out_h - 1], [out_w - 1, out_h - 1], [out_w - 1, 0]], np.float32)
    return cv2.warpPerspective(img, cv2.getPerspectiveTransform(q, dst), (out_w, out_h),
                               flags=cv2.INTER_LANCZOS4)


# Rows of clean paper that end a run of desk in trim_desk's edge scan. Anything
# from 4 to 10 gives the same answer on the whole library; below that a real
# shadow fringe starts being cut short (one file's 13-px right trim drops to 0).
TRIM_GAP = 6


def trim_desk(img: np.ndarray, quad: np.ndarray, cap=0.035, analysis_w=900):
    """Pull each edge inward past any desk that crept into the crop.

    Works on a provisional rectified crop, where 'is this line desk?' is a 1-D
    question. Returns the tightened quad and the per-edge insets in output pixels.
    """
    lab_full = cv2.cvtColor(cv2.GaussianBlur(cv2.resize(img, (0, 0), fx=0.25, fy=0.25),
                                             (7, 7), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
    H, W = lab_full.shape[:2]
    k = int(0.03 * max(H, W))
    ring = np.zeros((H, W), bool)
    ring[:k, :] = ring[-k:, :] = True
    ring[:, :k] = ring[:, -k:] = True
    mu = np.median(lab_full[ring], axis=0)
    va, vb = mu[1] - 128, mu[2] - 128
    nv = float(np.hypot(va, vb)) + 1e-6
    if nv < 4:
        # The ring is barely coloured at all -- happens when the card fills
        # almost the whole frame, or the backdrop isn't a classic desk, so
        # there's little real desk in that outer 3% to sample. A hue
        # *direction* derived from a near-neutral reference is essentially
        # noise, and the projection test below turns hypersensitive: it can
        # cross threshold on the card's own white border's ordinary chroma
        # jitter. Better to skip the trim than cut into the border on a
        # signal this unreliable. Every known-good file measures >= ~3.6;
        # the break cases measured ~2.0-2.24.
        return np.asarray(quad, np.float32), dict(top=0, bottom=0, left=0, right=0)
    ua, ub = va / nv, vb / nv

    aw = analysis_w
    ah = int(aw * ASPECT)
    crop = warp(img, quad, aw)
    lab = cv2.cvtColor(cv2.GaussianBlur(crop, (5, 5), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
    # project chroma onto the desk's hue direction: shadow keeps the hue, so this
    # survives the shadow the print casts on the side away from the light
    proj = (lab[:, :, 1] - 128) * ua + (lab[:, :, 2] - 128) * ub
    desk = (proj > 0.55 * nv) & (lab[:, :, 0] < 1.25 * mu[0])

    def scan(axis, which):
        """How deep desk reaches in from this edge, in analysis-crop pixels.

        Contiguous from the edge, not the deepest hit anywhere in the window.
        Real desk in a crop is attached to the edge it came in from; a patch of
        desk-coloured pixels with clean paper between it and the edge is
        something *on* the print -- and what that turns out to be is the
        signature. Black marker strokes are dark and pick up enough of the
        desk's warmth to pass both halves of the test, so a date written near
        the top border used to drag the trim the full 3.5% cap and cut the
        writing in half. `TRIM_GAP` rows of clean paper end the run, which still
        lets a shadow fade in and out on the way. Across the library this
        changes exactly that one photo: every trim any other file needs is
        already contiguous with its edge.
        """
        last, clean = -1, 0
        limit = int(cap * (ah if axis == "y" else aw))
        for i in range(limit):
            idx = i if which < 0 else ((ah - 1 - i) if axis == "y" else (aw - 1 - i))
            line = desk[idx, :] if axis == "y" else desk[:, idx]
            core = line[int(0.12 * len(line)):int(0.88 * len(line))]
            if core.mean() > 0.08:
                last, clean = i, 0
            else:
                clean += 1
                if clean > TRIM_GAP:
                    break
        return last + 4 if last >= 0 else 0

    t, b = scan("y", -1), scan("y", 1)
    l, r = scan("x", -1), scan("x", 1)

    q = np.asarray(quad, np.float32)
    e = [np.linalg.norm(q[(i + 1) % 4] - q[i]) for i in range(4)]
    if (e[0] + e[2]) < (e[1] + e[3]):
        q = np.roll(q, -1, axis=0)
    q = q[::-1].copy()
    dst = np.array([[0, 0], [0, ah - 1], [aw - 1, ah - 1], [aw - 1, 0]], np.float32)
    M = cv2.getPerspectiveTransform(q, dst)
    inner = np.array([[l, t], [l, ah - 1 - b], [aw - 1 - r, ah - 1 - b], [aw - 1 - r, t]],
                     np.float32).reshape(-1, 1, 2)
    src = cv2.perspectiveTransform(inner, np.linalg.inv(M)).reshape(-1, 2)
    return src[::-1], dict(top=t, bottom=b, left=l, right=r)


# Flag prefixes that describe an output without condemning it. They are
# recorded in report.csv and printed like any other flag, but they do not move
# the file into review/. The distinction is precision: judged against a batch of
# 106, the flags below this line fired on 10 photos and every one of them was
# fine to look at, which is a check that costs attention and buys nothing. What
# each measures is real and still worth recording -- a hairline of desk left on
# one edge, a paper reference that was partly blown when the shutter fired --
# but neither is a reason to hold the photo back. See docs/PIPELINE.md § 7.
REVIEW_NOTES = ("desk still on", "white reference")


def _needs_review(flags) -> bool:
    """Does anything in `flags` actually warrant pulling the file out?"""
    return any(not f.startswith(REVIEW_NOTES) for f in flags)


def residual_desk(crop_bgr: np.ndarray, skip=4, probe=0.02) -> dict:
    """How deep desk still reaches into each edge of a finished crop, in pixels.

    Deliberately a plain warm-and-dark test rather than the hue model used for
    trimming: the point is to second-guess that model, so it should not share its
    blind spots. A print's border is neither warm nor dark, so this is unambiguous.
    """
    rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB).astype(np.float32)
    warm = (rgb[:, :, 0] > rgb[:, :, 2] + 12) & (rgb.mean(axis=2) < 170)
    H, W = warm.shape
    out = {}
    for name, get, n in (("top", lambda i: warm[i], int(probe * H)),
                         ("bottom", lambda i: warm[H - 1 - i], int(probe * H)),
                         ("left", lambda i: warm[:, i], int(probe * W)),
                         ("right", lambda i: warm[:, W - 1 - i], int(probe * W))):
        depth = 0
        for i in range(skip, n):
            if get(i).mean() > 0.15:
                depth = i + 1
        out[name] = depth
    return out


def orient(crop_bgr: np.ndarray):
    """Rotate a rectified front so the wide signature border is at the bottom.

    An instax mini's photo window sits off-centre along the long axis, leaving a
    ~5mm border at one end and ~17mm at the other, so locating the window says
    which way is up without looking at the picture.

    The window is located by its edges, not its brightness: brightness fails on
    prints whose own content is pale (a white wall reads as paper) and on the
    signature, which is dark ink sitting in the border. The window boundary, by
    contrast, is always a hard full-width horizontal edge.

    That full-width property is why the row profile is a low percentile across
    the row, not the mean: a mean can be won by a strong but partial-width edge
    inside the photo (a pale face against dark hair, say), which has nothing to
    do with the border and can out-score the true transition if the photo's own
    content is higher-contrast than the paper edge at that spot. A percentile
    close to the row's minimum only scores high where the gradient is strong
    almost everywhere across the row, which a same-width content edge can't
    fake but the genuine full-width border transition always satisfies.

    Returns (image, ratio). Ratio is wide gap / narrow gap; on a real instax mini
    it lands near 2.1. Close to 1 means the two ends looked alike and the call is
    untrustworthy.
    """
    gray = cv2.cvtColor(cv2.GaussianBlur(crop_bgr, (5, 5), 0), cv2.COLOR_BGR2GRAY).astype(np.float32)
    H, W = gray.shape
    band = np.abs(cv2.Scharr(gray, cv2.CV_32F, 0, 1))[:, int(0.2 * W):int(0.8 * W)]
    prof = np.percentile(band, 20, axis=1)
    m = int(0.03 * H)
    prof[:m] = 0
    prof[-m:] = 0                                     # ignore the crop's own soft rim

    top = int(np.argmax(prof[:int(0.45 * H)]))
    bottom = int(0.55 * H) + int(np.argmax(prof[int(0.55 * H):]))
    top_gap, bottom_gap = top, H - 1 - bottom
    lo, hi = sorted((top_gap, bottom_gap))
    ratio = hi / max(lo, 1)
    if bottom_gap < top_gap:                          # wide border is up top
        crop_bgr = cv2.rotate(crop_bgr, cv2.ROTATE_180)
    return crop_bgr, ratio


# ------------------------------------------ multi-print content orientation

# align_multi() gets a multi-print photo level but not upright: mod-90 tilt has
# no notion of up-vs-down or a quarter turn, and the frame carries no single
# signature border to read the way orient() reads one card's. The content does
# carry it, though -- these are photos of people, and the turn that stands the
# most faces upright is the way up. A small face detector supplies that; it is
# optional and cached, and if it can't be loaded the frame is just left as
# align_multi left it (the pre-face behaviour), never an error.

_FACE_MODEL_URL = ("https://github.com/opencv/opencv_zoo/raw/main/models/"
                   "face_detection_yunet/face_detection_yunet_2023mar.onnx")
_FACE_MODEL_NAME = "face_detection_yunet_2023mar.onnx"
_FACE_DET = "unset"   # cached detector, or None once a load attempt has failed


def _face_model_path() -> str | None:
    """The YuNet model file, fetched to a user cache on first use. $CHEKI_FACE_MODEL
    overrides the location; a failed download disables the feature, not the run."""
    env = os.environ.get("CHEKI_FACE_MODEL")
    if env:
        return env if os.path.exists(env) else None
    cache = os.path.join(os.path.expanduser("~"), ".cache", "checleaner")
    path = os.path.join(cache, _FACE_MODEL_NAME)
    if os.path.exists(path):
        return path
    try:
        import urllib.request
        os.makedirs(cache, exist_ok=True)
        print(f"fetching face-orientation model (~230 KB) -> {path}", flush=True)
        urllib.request.urlretrieve(_FACE_MODEL_URL, path)
        return path
    except Exception as exc:                          # offline, blocked, etc.
        print(f"  multi-print reorientation off (no model: {exc})", flush=True)
        return None


def _face_detector():
    """Lazily build the detector once; return None (and stay None) if it can't be."""
    global _FACE_DET
    if _FACE_DET != "unset":
        return _FACE_DET
    _FACE_DET = None
    if not hasattr(cv2, "FaceDetectorYN"):
        return None
    path = _face_model_path()
    if not path:
        return None
    try:
        _FACE_DET = cv2.FaceDetectorYN.create(path, "", (320, 320), 0.6, 0.3, 5000)
    except Exception as exc:                          # pragma: no cover
        print(f"  multi-print reorientation off (model load failed: {exc})", flush=True)
        _FACE_DET = None
    return _FACE_DET


def content_rotation(img: np.ndarray, downscale: int = 1400,
                     min_score: float = 1.2, margin: float = 1.5) -> int:
    """Number of 90-degree CCW turns that stand a multi-print frame upright (0-3).

    Each turn is scored by summed face confidence, but a turn only wins over
    leaving the frame alone when the frame as-is holds little face evidence *and*
    the turn is decisively better (min_score / margin). That asymmetry is
    deliberate: a frame already upright, or holding no faces at all, must be left
    exactly as it is -- the cost of missing a rotation is one review, the cost of
    inventing one is corrupting a photo that was already right.
    """
    det = _face_detector()
    if det is None:
        return 0
    h, w = img.shape[:2]
    sc = downscale / max(h, w)
    small = cv2.resize(img, (int(w * sc), int(h * sc))) if sc < 1 else img

    def score(im):
        det.setInputSize((im.shape[1], im.shape[0]))
        _, faces = det.detect(im)
        return 0.0 if faces is None else float(faces[:, -1].sum())

    s = [score(np.ascontiguousarray(np.rot90(small, k))) for k in range(4)]
    best = int(np.argmax(s))
    if best != 0 and s[best] >= min_score and s[best] > margin * s[0]:
        return best
    return 0


# ------------------------------------------------------------------ the driver

@dataclass
class Result:
    name: str
    kind: str = "single"
    flags: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)


def _cached_measurement(row):
    """Parse a prior report.csv row into the five things pass 1 would otherwise
    recompute (white_before, black_before, gain, clipped_pct, desk), or None if
    the row can't supply all of them.

    A missing "desk" *column* (an older report.csv, from before it was tracked)
    is treated the same as unusable -- not just a missing/blank field -- since
    that absence can't be told apart from "no desk was detected", and guessing
    wrong would silently drop a file from the desk median.
    """
    if row is None or "desk" not in row:
        return None
    try:
        white_before = ast.literal_eval(row["white_before"])
        black_before = ast.literal_eval(row["black_before"])
        gain = np.array(ast.literal_eval(row["gain"]), dtype=np.float64)
        clipped_pct = float(row["clipped_pct"])
    except (ValueError, SyntaxError, TypeError, KeyError):
        return None
    desk_cell = row["desk"]
    desk = np.array(ast.literal_eval(desk_cell), dtype=np.float64) if desk_cell else None
    return white_before, black_before, gain, clipped_pct, desk


# The pass-2 stats a rerun carries forward from report.csv for a file it skips.
_CARRIED_STATS = ("aspect", "fill", "solidity", "border_ratio", "align_tilt",
                  "align_n", "align_crop", "reorient", "windows")


def _already_done(files, good_dir, review_dir) -> dict:
    """{name: "balanced" | "review"} for every file that already has an output.

    A file already sitting in balanced/ or review/ produces the identical output
    if reprocessed -- the pipeline is deterministic -- so redoing it is pure
    waste. Existence checks only, made before pass 1 so it can skip *measuring*
    these too, not just pass 2's crop/colour work.
    """
    done = {}
    for name in files:
        in_good = os.path.exists(os.path.join(good_dir, name))
        in_review = os.path.exists(os.path.join(review_dir, name))
        if in_good and not in_review:
            done[name] = "balanced"
        elif in_review and not in_good:
            done[name] = "review"
        # else: present in neither (normal) or both (stale duplicate from
        # before a file got reclassified) -- either way, not cleanly
        # resolved, so fall through and reprocess it. A duplicate gets
        # cleaned up as a side effect of _save's stale-copy removal.
    return done


def _measure_file(path, r: Result, white_t, black_t, max_gain):
    """Pass 1 for one photo: solve its levels, filling in `r`'s stats and flags.
    Returns (gain, off, desk), with desk None when no desk is visible."""
    thumb = Image.open(path)
    thumb.thumbnail((1400, 1400))
    rgb = np.asarray(thumb.convert("RGB"))
    paper = paper_mask(path, rgb.shape[:2])
    m = measure(rgb.astype(np.float32), paper=paper)
    gain, off, after = _solve_and_measure(rgb, m, white_t, black_t, paper=paper)

    r.stats = dict(
        white_before=np.round(to_srgb(m.white), 1).tolist(),
        black_before=np.round(to_srgb(m.black), 2).tolist(),
        gain=np.round(gain, 3).tolist(),
        clipped_pct=round(m.white_clipped * 100, 1),
        desk=np.round(after.desk, 6).tolist() if after.desk is not None else None,
    )
    if m.white_clipped > 0.15:
        r.flags.append(f"white reference {m.white_clipped*100:.0f}% clipped")
    if gain.max() > max_gain or gain.min() < 1 / max_gain:
        r.flags.append(f"extreme correction (gain {np.round(gain,2).tolist()})")
    return gain, off, after.desk


def _desk_target(desks: dict, white_t, black_t, args):
    """The folder-wide desk tone to match, and which files to leave out of it.

    Not every background is this batch's desk. Pale wood and a grey table are
    warm and smooth enough to pass the desk test, and a photo whose prints fill
    the frame has no desk at all -- what it reports is skin and clothing leaking
    in. Matched anyway, all of them get dragged toward walnut, and since `apply`
    raises the *whole* frame to that power it is the prints' midtones that pay
    for it.

    The test for "this isn't the desk" is the clamp that was already there: if
    the damped curve can't reach the target without being cut off, there is
    nothing sensible to match, so skip the gamma entirely rather than apply the
    largest one allowed. Over chekis/main that is 6 files of 105 and no others
    come close -- the two pale surfaces, the hand-held shot, and three frames
    with no visible desk -- against 0.94-0.99 for every genuine desk photo.

    One pass, not a loop: the target is a median, so dropping a handful of
    outliers barely moves it ([60.9,41.7,29.6] -> [60.6,41.7,29.3]), and the
    point is to stop correcting *those files*, not to protect the median.

    `desks` is keyed by name, not a bare list, because the answer has to say
    *which* files are foreign. Returns (target, foreign names); the target is
    None when there is nothing to match or matching is off.
    """
    if not desks or args.desk_strength <= 0:
        return None, set()

    def solve(ds):
        return np.median([np.clip((d - black_t) / (white_t - black_t), 1e-4, 0.999)
                          for d in ds], axis=0)

    target_u, foreign = solve(desks.values()), set()
    if not args.match_foreign_desks:
        for name, d in desks.items():
            raw = desk_gamma(d, target_u, white_t, black_t,
                             args.desk_strength, clamp=None)
            if np.any(raw < DESK_CLAMP[0]) or np.any(raw > DESK_CLAMP[1]):
                foreign.add(name)
        core = [d for n, d in desks.items() if n not in foreign]
        # Everything out of reach of everything else means the batch has no
        # common surface to match to; then none of them is the odd one out.
        if core:
            target_u = solve(core)
        else:
            foreign = set()
    print(f"desk target {np.round(to_srgb(black_t + target_u*(white_t-black_t)),1).tolist()}"
          f" from {len(desks) - len(foreign)} images", flush=True)
    for name in sorted(foreign):
        print(f"  {name:<34} background isn't this batch's desk "
              f"(reads {to_srgb(desks[name]).mean():.0f} against the batch's "
              f"{np.median([to_srgb(d).mean() for d in desks.values()]):.0f})"
              " - desk matching skipped", flush=True)
    return target_u, foreign


def _carry_forward(r: Result, old) -> None:
    """Fill `r` in from a skipped file's previous report.csv row, if it has one."""
    if not old:
        r.kind = "skipped"
        return
    r.kind = old.get("kind") or r.kind
    for flag in (f.strip() for f in old.get("flags", "").split(";")):
        if flag and flag not in r.flags:
            r.flags.append(flag)
    for k in _CARRIED_STATS:
        v = old.get(k)
        if v not in (None, ""):
            r.stats[k] = v


def _crop_single(img: np.ndarray, det: Detection, r: Result, args) -> np.ndarray:
    """Crop, deskew and orient a photo holding one print."""
    r.stats.update(aspect=round(det.aspect, 3), fill=round(det.fill, 3))
    quad, insets = trim_desk(img, det.quad)
    crop, ratio = orient(warp(img, quad, args.width))
    r.stats.update(trim=insets, border_ratio=round(ratio, 2))

    # did the trim actually clear the desk?
    left = residual_desk(crop)
    worst = max(left.values())
    if worst > args.max_residual:
        r.flags.append(f"desk still on {max(left, key=left.get)} edge (~{worst}px)")
    if ratio < args.min_border_ratio:
        r.flags.append(f"orientation uncertain (border ratio {ratio:.2f})")
    return crop


def _level_multi(dets: list[Detection], rgb8: np.ndarray, img: np.ndarray,
                 det: Detection, near_miss: bool, r: Result, args) -> np.ndarray:
    """Level, turn and crop a photo that isn't confidently one print.

    Several prints, or one blob whose shape is nowhere near a single card (two
    prints side by side merge into one wide blob): an ordinary multi-print shot.
    Only a near-miss -- roughly card-shaped but failing the tight test, and not
    overruled by the window backstop -- is worth a human look, because that is
    what a genuinely bad single-card fit looks like.
    """
    r.kind = "multi"
    # align_multi only levels; the content turn (a quarter or half turn so the
    # frame isn't left sideways) is decided *first* and folded into the alignment
    # warp, because the crop shape is picked from CROP_ASPECTS for the final
    # orientation -- turning after cropping would flip a chosen 16:9 into 9:16.
    # It is read off the *uncorrected* frame: the face model wants a naturally
    # exposed photo, and pushing the whites to 238.8 first costs it detections
    # (one frame scored 2 faces at 1.81 raw but only 1 at 0.64 corrected, and so
    # turned the wrong way). Every known-orientation file agrees on both, so this
    # only adds.
    turn = (0 if args.no_reorient else
            content_rotation(cv2.cvtColor(rgb8, cv2.COLOR_RGB2BGR)))
    if near_miss:
        r.kind = "single?"
        r.stats.update(aspect=round(det.aspect, 3), fill=round(det.fill, 3),
                       solidity=round(det.solidity, 3))
    if turn:
        r.stats["reorient"] = turn * 90
    # Level and crop a near-miss too, rather than leaving it whole. Nothing here
    # can tell a badly-fitted single card from several prints overlapped into a
    # card-shaped pile -- windows, fill and solidity all overlap between the two
    # -- and every near-miss in this library turned out to be the latter.
    # Cropping costs little if the guess is wrong: a levelled frame around one
    # card, not a mangled one.
    aligned = align_multi(img, dets, turn=turn)
    if aligned is not None:
        img, align_stats = aligned
        if not near_miss:
            r.kind = "aligned"
        r.stats.update(align_stats)
        return img
    if turn:                                # align declined: turn the frame whole
        img = np.ascontiguousarray(np.rot90(img, turn))
    # A near-miss is only worth a human look when *nothing* could be done with
    # the frame. Levelled and cropped, it is a good multi-print result whether or
    # not the card guess was right -- 11 of them in one batch, every one fine.
    # Left whole, the pipeline has applied no geometry at all, so if it really
    # was one card badly fitted, nothing downstream recovers it. That is the case
    # this band exists to surface, and `kind` records the near-miss either way.
    if near_miss:
        r.flags.append(
            f"left whole (fit rejected: aspect {det.aspect:.3f}, "
            f"fill {det.fill:.3f}, solidity {det.solidity:.3f})")
    return img


@dataclass
class Geometry:
    """What the detectors made of one photo. Found in pass 1, while its decoded
    frame is at hand, and small enough to carry over to pass 2."""
    det: Detection
    verdict: str
    windows: int | None
    dets: list                       # detect_all_prints; empty for a single


def _find_geometry(path, args) -> Geometry:
    det = detect_print(path)
    verdict, windows = classify(det, args), None
    if verdict != "multi":
        windows = count_windows(path)
        if windows is not None:
            verdict = classify(det, args, windows)
    return Geometry(det, verdict, windows,
                    [] if verdict == "single" else detect_all_prints(path))


def _frame(geo: Geometry | None, rgb8: np.ndarray, img: np.ndarray, r: Result,
           args) -> np.ndarray:
    """The geometry half of pass 2: crop to what the photo was found to hold."""
    if geo is None:
        r.kind = "nocrop"
        return img
    if geo.windows is not None:
        r.stats["windows"] = geo.windows
    if geo.verdict == "single":
        # the glare-trimmed fit, if that is what got it accepted
        return _crop_single(img, single_fit(geo.det, args)[1], r, args)
    return _level_multi(geo.dets, rgb8, img, geo.det, geo.verdict == "single?", r, args)


def _save(path, img: np.ndarray, r: Result, good_dir, review_dir, quality) -> str:
    """Write one finished photo to balanced/ or review/. Returns which."""
    dest_dir, other_dir = ((review_dir, good_dir) if _needs_review(r.flags)
                           else (good_dir, review_dir))
    # a reprocess (--force, or a code change) can reclassify a file -- drop any
    # stale copy left in the other directory so it isn't duplicated across both
    stale = os.path.join(other_dir, r.name)
    if os.path.exists(stale):
        os.remove(stale)
    dest = os.path.join(dest_dir, r.name)
    cv2.imwrite(dest, img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    _copy_exif(path, dest, img.shape[1], img.shape[0])
    return os.path.basename(dest_dir)


def _measure_job(job):
    """Pass 1 for one photo, in whichever process it lands. The Result goes back
    with the answer: a worker fills in its own copy."""
    global _MEMO
    path, r, find, white_t, black_t, args = job
    _MEMO = {}
    try:
        gain, off, desk = _measure_file(path, r, white_t, black_t, args.max_gain)
        return r, gain, off, desk, _find_geometry(path, args) if find else None
    finally:
        _MEMO = None


def _finish_job(job):
    """Pass 2 for one photo: colour, crop, save. Returns its Result and folder."""
    path, r, geo, levels, good_dir, review_dir, args = job
    rgb8 = np.asarray(Image.open(path).convert("RGB"))
    img = cv2.cvtColor(apply(rgb8, *levels), cv2.COLOR_RGB2BGR)
    img = _frame(geo, rgb8, img, r, args)
    return r, _save(path, img, r, good_dir, review_dir, args.quality)


def run(args) -> int:
    """_run, over as many processes as --jobs allows. Photos only meet at the desk
    median, so everything either side of it can run side by side."""
    if args.jobs <= 1:
        return _run(args, map)
    # spawn on every platform: forking a process that already holds OpenCV's
    # threads can hang. One OpenCV thread each, or the workers fight over cores.
    pool = ProcessPoolExecutor(args.jobs, multiprocessing.get_context("spawn"),
                               initializer=cv2.setNumThreads, initargs=(1,))

    def pmap(fn, work):
        # starting workers costs more than one photo does
        return pool.map(fn, work) if len(work) > 1 else map(fn, work)

    try:
        return _run(args, pmap)
    finally:
        # after an error, don't sit through the rest of the batch before saying so
        pool.shutdown(cancel_futures=True)


def _run(args, pmap) -> int:
    """Two passes over a folder: measure everything, because the desk target is
    folder-wide, then correct, frame and save each photo."""
    src = args.folder
    files = sorted(f for f in os.listdir(src)
                   if os.path.splitext(f)[1].lower() in EXTS
                   and not f.startswith("."))
    if not files:
        sys.exit(f"no images in {src}")

    white_t = np.full(3, float(to_linear(np.array([args.white]))[0]))
    black_t = np.full(3, float(to_linear(np.array([args.black]))[0]))

    out_root = args.out or src
    good_dir = os.path.join(out_root, "balanced")
    review_dir = os.path.join(out_root, "review")
    report = os.path.join(out_root, "report.csv")

    # --force ignores everything a previous run left and treats every file as new
    prior, already_done, cached = {}, {}, {}
    if not args.force:
        prior = _read_prior_report(report)
        already_done = _already_done(files, good_dir, review_dir)
        cached = {name: c for name in already_done
                  if (c := _cached_measurement(prior.get(name))) is not None}

    # -- pass 1: measure and solve every image not read from cache ----------
    if cached:
        print(f"measuring {len(files) - len(cached)} of {len(files)} images "
              f"({len(cached)} unchanged, reusing prior measurements)", flush=True)
    else:
        print(f"measuring {len(files)} images", flush=True)
    solved, results, desks = {}, {}, {}
    for name in files:
        r = results[name] = Result(name)
        if name in cached:
            white_before, black_before, gain, clipped_pct, desk = cached[name]
            r.stats = dict(white_before=white_before, black_before=black_before,
                           gain=gain.tolist(), clipped_pct=clipped_pct,
                           desk=desk.tolist() if desk is not None else None)
            if desk is not None:
                desks[name] = desk
    crop = not (args.no_crop or args.dry_run)
    for r, gain, off, desk, geo in pmap(_measure_job, [
            (os.path.join(src, name), results[name], crop and name not in already_done,
             white_t, black_t, args) for name in files if name not in cached]):
        results[r.name] = r
        solved[r.name] = (gain, off, geo)
        if desk is not None:
            desks[r.name] = desk

    target_u, foreign = _desk_target(desks, white_t, black_t, args)
    for name, r in results.items():
        r.stats["desk_match"] = (
            "foreign" if name in foreign else "matched" if name in desks else "")

    if args.dry_run:
        for name, r in results.items():
            print(f"  {name}  gain={r.stats['gain']}  {'; '.join(r.flags) or 'ok'}")
        return 0

    os.makedirs(good_dir, exist_ok=True)
    os.makedirs(review_dir, exist_ok=True)

    # -- pass 2: apply, crop, orient ---------------------------------------
    # Fetched here, once, so that the workers don't race to download it
    if not args.no_reorient and any(
            geo is not None and geo.verdict != "single" for _, _, geo in solved.values()):
        _face_model_path()

    work = []
    for name in files:
        if name in already_done:
            continue
        gain, off, geo = solved[name]
        gamma = None
        if target_u is not None and name in desks and name not in foreign:
            gamma = desk_gamma(desks[name], target_u, white_t, black_t, args.desk_strength)
        work.append((os.path.join(src, name), results[name], geo,
                     (gain, off, gamma, white_t, black_t), good_dir, review_dir, args))

    finished = iter(pmap(_finish_job, work))
    for name, r in results.items():
        if name in already_done:
            _carry_forward(r, prior.get(name))
            print(f"  {name:<34} {r.kind:<7} -> {already_done[name]:<8} "
                  "(unchanged, already processed)", flush=True)
            continue

        r, dest = next(finished)
        results[name] = r
        print(f"  {name:<34} {r.kind:<7} -> {dest:<8} {'; '.join(r.flags) or 'ok'}", flush=True)

    _write_report(report, files, results)
    _write_review_notes(review_dir, files, results)
    n_review = sum(1 for r in results.values() if _needs_review(r.flags))
    skip_note = f" ({len(already_done)} unchanged, skipped)" if already_done else ""
    print(f"\n{len(files) - n_review} in balanced/, {n_review} in review/{skip_note}")
    print(f"report: {report}")
    if n_review:
        print(f"review notes: {os.path.join(review_dir, 'report.txt')}")
    return 0


def _copy_exif(src, dest, w, h):
    if piexif is None:
        return
    try:
        ex = piexif.load(src)
        ex.pop("thumbnail", None)
        ex["1st"] = {}
        ex["0th"].pop(piexif.ImageIFD.Orientation, None)
        if piexif.ExifIFD.PixelXDimension in ex["Exif"]:
            ex["Exif"][piexif.ExifIFD.PixelXDimension] = w
        if piexif.ExifIFD.PixelYDimension in ex["Exif"]:
            ex["Exif"][piexif.ExifIFD.PixelYDimension] = h
        piexif.insert(piexif.dump(ex), dest)
    except Exception:
        pass                                          # EXIF is nice to have, not essential


def _write_report(path, files, results):
    with open(path, "w", newline="") as fh:
        wr = csv.writer(fh)
        # dest is derived (review iff flags), not tracked separately, so it can
        # never drift out of sync with where the file actually landed
        # desk is here for reuse, not just record-keeping: a rerun reads it back
        # (see _cached_measurement) to skip re-measuring an unchanged file, so
        # it must stay in lockstep with white_before/black_before/gain/clipped_pct
        # desk_match records whether desk matching actually ran: "matched",
        # "foreign" (background isn't this batch's desk, so no gamma), or blank
        # (no desk visible). It is deliberately *not* a flag -- skipping the
        # match makes the output more faithful, not less, so there is nothing
        # for a human to check and no reason to route the file to review/.
        wr.writerow(["file", "dest", "kind", "white_before", "black_before", "gain",
                     "clipped_pct", "desk", "desk_match", "aspect", "fill", "solidity",
                     "border_ratio", "align_tilt", "align_n", "align_crop",
                     "reorient", "windows", "flags"])
        for name in files:
            r = results[name]
            s = r.stats
            dest = "review" if _needs_review(r.flags) else "balanced"
            wr.writerow([name, dest, r.kind, s.get("white_before"), s.get("black_before"),
                         s.get("gain"), s.get("clipped_pct"), s.get("desk"),
                         s.get("desk_match", ""), s.get("aspect"),
                         s.get("fill"), s.get("solidity"), s.get("border_ratio"),
                         s.get("align_tilt"), s.get("align_n"), s.get("align_crop"),
                         s.get("reorient"), s.get("windows"),
                         "; ".join(r.flags)])


# plain-English gloss per flag prefix, for review/report.txt -- the flag
# string itself (also used in report.csv) stays terse and technical, so this
# is matched by prefix rather than replacing it
_FLAG_EXPLANATIONS = [
    ("white reference",
     "The print's white border was overexposed in the original photo, so the "
     "colour correction is based on a smaller sample than usual. Recorded, "
     "not held back: every photo in the calibrated library that hit this -- up "
     "to 70% of the border blown -- still landed on the 238.8 white target, "
     "because what survives is a hundred thousand pixels rather than the 800 "
     "the measurement needs. If a photo does come out washed out or tinted, "
     "the fix is one stop down next time, not a reprocess."),
    ("extreme correction",
     "This photo needed an unusually large colour correction. Check for "
     "over-saturated colour or noisy shadows, especially in reds."),
    ("left whole (fit rejected",
     "One blob roughly card-shaped, but not confident enough to crop as a "
     "single print -- and levelling couldn't find a crop that fits inside the "
     "frame either, so the photo has been colour-balanced and otherwise left "
     "exactly as shot. If it is genuinely a single print, crop and straighten "
     "it yourself; if it's several prints, it needs nothing further. (A "
     "near-miss that *was* levelled and cropped doesn't come here -- the "
     "result is good either way. `kind` in report.csv still says `single?`.)"),
    ("desk still on",
     "A sliver of desk is still visible on one edge of the crop. Trim it "
     "further by hand if it bothers you. Recorded, not held back."),
    ("orientation uncertain",
     "The two ends of the print's border looked too similar in width to "
     "confidently tell which one is the wide signature border. Check "
     "whether the photo is upside down and rotate 180 degrees if so."),
]


def _explain_flag(flag: str) -> str:
    return next((e for prefix, e in _FLAG_EXPLANATIONS if flag.startswith(prefix)), "")


def _read_prior_report(path):
    """Load a previous run's report.csv, if there is one, so a file that's
    already in balanced/ or review/ can carry forward the pass-2 stats and
    flags that produced it instead of redoing that (expensive) work. Returns
    {} if there's nothing to read yet -- normal on a folder's first run.
    """
    if not os.path.exists(path):
        return {}
    try:
        with open(path, newline="") as fh:
            return {row["file"]: row for row in csv.DictReader(fh)}
    except (OSError, csv.Error, KeyError):
        return {}


def _write_review_notes(review_dir, files, results):
    """Plain-text summary dropped in review/ itself, next to the photos it
    describes, so what needs a look is readable without cross-referencing
    report.csv or console output -- which matters when a run is driven by an
    agent and nobody's watching stdout live."""
    flagged = [(name, results[name]) for name in files
               if _needs_review(results[name].flags)]
    with open(os.path.join(review_dir, "report.txt"), "w") as fh:
        if not flagged:
            fh.write("Nothing needs review.\n")
            return
        fh.write(f"{len(flagged)} file(s) need a look. Full detail in report.csv.\n\n")
        for name, r in flagged:
            fh.write(f"{name}\n")
            for flag in r.flags:
                fh.write(f"  - {flag}\n")
                explanation = _explain_flag(flag)
                if explanation:
                    fh.write(textwrap.fill(explanation, width=76,
                                            initial_indent="      ",
                                            subsequent_indent="      ") + "\n")
            fh.write("\n")


def build_parser() -> argparse.ArgumentParser:
    """Factored out of main() so tools/detect.py can borrow the exact same
    default thresholds -- a detection preview that used different numbers than
    a real run would be worse than useless."""
    p = argparse.ArgumentParser(
        description="Colour-balance and crop photos of instax mini prints.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("folder", help="folder of photos")
    p.add_argument("-o", "--out", help="output root (default: alongside the input)")
    p.add_argument("--white", type=float, default=238.8,
                   help="target for the print's white border, 0-255")
    p.add_argument("--black", type=float, default=2.2, help="target black point, 0-255")
    p.add_argument("--desk-strength", type=float, default=0.5,
                   help="how hard to match the desk, 0 disables")
    p.add_argument("--match-foreign-desks", action="store_true",
                   help="desk-match every photo, even ones whose background the "
                        "damping can't reach (restores the pre-opt-out behaviour)")
    p.add_argument("--width", type=int, default=1800, help="output width for crops")
    p.add_argument("--quality", type=int, default=96, help="JPEG quality")
    p.add_argument("--no-crop", action="store_true", help="colour-balance only")
    p.add_argument("--no-reorient", action="store_true",
                   help="skip standing multi-print photos upright from their "
                        "content (needs the cached YuNet face model)")
    p.add_argument("--dry-run", action="store_true", help="measure and report, write nothing")
    p.add_argument("--force", action="store_true",
                   help="reprocess every file, even ones already in balanced/ or review/ "
                        "(default: skip them and reuse their last result -- the expensive "
                        "part is the full-resolution colour pass, not detection)")
    p.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1),
                   help="photos to work on at once; the output is the same for any "
                        "value, so lower it only to leave the computer free")
    p.add_argument("--aspect-lo", type=float, default=1.53, help="reject fits below this")
    p.add_argument("--aspect-hi", type=float, default=1.64, help="reject fits above this")
    p.add_argument("--min-fill", type=float, default=0.93,
                   help="reject blobs less rectangular than this")
    p.add_argument("--min-solidity", type=float, default=0.97,
                   help="reject blobs whose raw mask has notches the hull "
                        "smooths over -- catches a tight card grid that "
                        "coincidentally fits the single-card aspect/fill window")
    p.add_argument("--multi-windows", type=int, default=7,
                   help="a near-miss blob enclosing at least this many photo "
                        "windows is treated as several merged prints, not a "
                        "suspect single card (no genuine single is ever a "
                        "near-miss, so this side is free)")
    p.add_argument("--card-windows", type=int, default=CARD_WINDOWS,
                   help="windows needed to overrule a blob that passed the "
                        "*confident* single-card test; higher than "
                        "--multi-windows on purpose (see CARD_WINDOWS)")
    p.add_argument("--min-border-ratio", type=float, default=1.6,
                   help="flag orientation when the two end borders look this alike "
                        "(a real instax mini measures ~2.1)")
    p.add_argument("--max-residual", type=int, default=15,
                   help="flag a crop with more than this many output px of desk on an edge")
    p.add_argument("--max-gain", type=float, default=2.2,
                   help="flag corrections stronger than this")
    return p


def main():
    args = build_parser().parse_args()
    if not os.path.isdir(args.folder):
        sys.exit(f"not a folder: {args.folder}")
    sys.exit(run(args))


if __name__ == "__main__":
    main()
