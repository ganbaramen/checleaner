#!/usr/bin/env python3
"""Merge several shots of the *same, unmoved* layout into one, keeping whichever
frame is in focus at each spot.

A phone shooting a deskful of prints picks one focus distance for the whole
frame, and the desk is not perpendicular to the lens, so a single shot is crisp
in a band and mushy outside it. Two shots seconds apart land that band in
different places: on `002232944` / `002255786` (thirteen prints, three rows) the
first is sharp on row A and B1-B4, the second on B5 and row C, and each has a
print the other renders 2.5x softer. Neither photo is good everywhere; between
them every print is good somewhere.

This is a *side tool*, deliberately not part of the pipeline. It runs before
checleaner, by hand, on a set of files you know are the same arrangement, and
writes one photo -- which then goes through a normal run as an ordinary input.
Nothing about the colour maths changes: the merge is geometry and picking, and
what it emits is just a better-focused photograph of the same desk.

    python3 tools/focusmerge.py <shot1>.jpg <shot2>.jpg -o merged.jpg
    python3 tools/focusmerge.py <shot*>.jpg --check                 # report only

The first file is the reference: the output has its framing, its dimensions and
its EXIF, and the others are warped onto it. Per frame it reports how well the
alignment went and how much of the result came from it, and it refuses to merge
a frame it could not line up rather than blending a mess. It also checks whether
anything on the desk *moved* between shots, which is the one way this can
quietly produce a mangled photo -- see `_moved_tiles`.
"""
import os
import sys
import argparse
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cached_property

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from checleaner import to_linear, to_srgb, _copy_exif


# ------------------------------------------------------------------ constants

# Extensions OpenCV has a writer for, checked before the work rather than after.
# EXIF is only spliced onto the JPEG ones; the rest simply don't carry it.
WRITABLE = {".jpg", ".jpeg", ".jpe", ".png", ".webp", ".tif", ".tiff", ".bmp"}

SIFT_FEATURES = 4000
# Keypoints are found on a copy this long at most. SIFT starts by doubling the
# image, so on a 12 MP frame it was spending most of its time on detail finer than
# the sensor records. The fit averages thousands of points, and what little it loses
# is well inside the residual refine_field() measures at full size afterwards.
MATCH_SIZE = 2048
MATCH_RATIO = 0.75          # Lowe's ratio; 2530 of 8000 survive it on the real pair
RANSAC_PX = 3.0
# Prints lying on each other are at several heights, and RANSAC settles on whichever
# has the most points. The view is then refitted to everything this near it, so that
# seen from the side no print is left further off than glaremerge's flow can reach.
REFIT_PX = 15.0
# Below this many inliers the homography is a guess, not a measurement. The real
# pair reaches 1996; a genuinely different layout should not come close.
MIN_INLIERS = 60
MAX_ZOOM = 3.0              # how much closer one shot may be than the other

# The homography is the right model for prints on a flat desk, and still leaves
# a smooth ~1.4 px residual the projective form cannot absorb (lens distortion,
# mostly: the two shots were framed at slightly different distances). At 1 px the
# blend softens what it touches, which is the exact thing being fixed -- so the
# residual gets measured on a tile grid and warped out.
REFINE_TILES = 10
REFINE_RESP = 0.35          # phase-correlation response below this = no answer
REFINE_MIN_STD = 3.0        # flat desk has nothing to correlate; skip those tiles
SHIFT_MAX = 60.0            # px; past this the correlation peak is not a shift at all

# How far a tile may sit off the smooth field before it is called *moved* rather
# than distorted. On the real pair the field's own scatter -- phase correlation
# on defocused tiles -- tops out at 1.2 px, while a print someone nudged moves by
# tens. The gap is wide, so this sits in the middle. A false alarm here costs a
# look at the photo, not a bad merge; a missed one costs a ghost nobody sees.
MOVE_TOL = 3.0

# Blur applied before the exposure ratio is fitted, in px. Big enough to sit well
# past any plausible defocus, so the fit sees tone and not focus.
GAIN_BLUR = 8.0

# Sharpness and blending.
SHARP_WIN = 41              # px; a print's picture window is ~500, so this is local
BLEND_SIGMA = 25.0          # blur on the decision, not on the image: no seam can
                            # then land on a card edge
BLEND_SHARPNESS = 12.0      # how decisively the better frame wins a tie


# Nothing decided below varies faster than GAIN_BLUR or BLEND_SIGMA, so those two
# steps run on a grid this much coarser. Detail is still *measured* at full size:
# defocus does not survive a downscale.
COARSE = 4

# Whole frames at once: each holds full-size maps, so this is a limit on memory, not
# on cores.
FRAMES_AT_ONCE = 6
_LEAF = ThreadPoolExecutor(os.cpu_count())   # for work that never waits on other work


@dataclass
class FrameReport:
    """What happened to one input frame. Printed per file, and asserted on."""
    name: str
    reference: bool = False
    matches: int = 0
    inliers: int = 0
    reproj: float = 0.0        # median px, after the homography
    residual: float = 0.0      # max px the local refinement had to move
    gains: tuple = (1.0, 1.0, 1.0)
    share: float = 0.0         # fraction of the output that came from this frame
    moved: list = field(default_factory=list)   # (x, y, w, h, px) of moved content
    failed: str = ""           # non-empty means the frame was left out


def _in_strips(fn, height: int, rows: int = 120) -> None:
    """Run fn(slice of rows) over a frame on every core. numpy itself uses one, and
    a strip stays in cache where a 12 MP float frame does not: making those was half
    the time on a computer short of memory. 120 divides by every scale in use."""
    list(_LEAF.map(lambda y: fn(slice(y, min(y + rows, height))), range(0, height, rows)))


def shrink(x: np.ndarray, k: int, interp=cv2.INTER_AREA) -> np.ndarray:
    """A copy exactly `k` times smaller, the last row and column padded out to fill.
    cv2 averages whole pixels ten times faster than fractions of them."""
    if k == 1:
        return x
    h, w = x.shape[:2]
    if h % k or w % k:
        x = cv2.copyMakeBorder(x, 0, -h % k, 0, -w % k, cv2.BORDER_REPLICATE)
    return cv2.resize(x, (x.shape[1] // k, x.shape[0] // k), interpolation=interp)


def enlarge(x: np.ndarray, k: int, shape: tuple) -> np.ndarray:
    """Undo shrink(), for a map with no detail to have lost."""
    if k == 1:
        return x
    return cv2.resize(x, None, fx=k, fy=k, interpolation=cv2.INTER_LINEAR)[:shape[0], :shape[1]]


def enlarge_rows(x: np.ndarray, k: int, rows: slice, width: int) -> np.ndarray:
    """Just those rows of enlarge(x, k, ...), which start on a multiple of `k`."""
    if k == 1:
        return x[rows]
    top = max(rows.start // k - 1, 0)          # one more each side to interpolate from
    part = cv2.resize(x[top:-(-rows.stop // k) + 1], None, fx=k, fy=k,
                      interpolation=cv2.INTER_LINEAR)
    return part[rows.start - top * k:rows.stop - top * k, :width]


def shrink_linear(img: np.ndarray, table: np.ndarray, k: int, measure=None,
                  margin: int = 0) -> np.ndarray:
    """shrink() of a photo in linear light, or of `measure` of it, without ever holding
    that at full size. `measure` sees `margin` rows more on each side than it answers for."""
    h, w = img.shape[:2]
    out = np.empty((-(-h // k), -(-w // k)) + (() if measure else (3,)), np.float32)

    def strip(s):
        top = max(s.start - margin, 0)
        x = cv2.LUT(img[top:s.stop + margin], table)
        if measure:
            x = measure(x)[s.start - top:s.stop - top]
        out[s.start // k:-(-s.stop // k)] = shrink(x, k)
    _in_strips(strip, h)
    return out


def linear_table(gains=(1.0, 1.0, 1.0)) -> np.ndarray:
    """to_linear() as a lookup table, times a gain per channel. A photo has only 256
    values to convert, so this is the same answer without 36 million powers."""
    ramp = to_linear(np.arange(256, dtype=np.uint8))
    return np.stack([ramp * g for g in gains], -1).reshape(1, 256, 3)


# Fine enough that a step is never more than a twentieth of a level, even in the dark
_SRGB8 = to_srgb(np.arange(65536, dtype=np.float32) / 65535).round().astype(np.uint8)


def srgb8(lin: np.ndarray) -> np.ndarray:
    """to_srgb() rounded to 8 bits, looked up. The power it saves is slow in a browser."""
    return _SRGB8[(np.clip(lin, 0, 1) * 65535 + 0.5).astype(np.uint16)]


def to_srgb8(lin: np.ndarray) -> np.ndarray:
    """srgb8() of a whole frame, on every core."""
    out = np.empty(lin.shape, np.uint8)

    def strip(s):
        out[s] = srgb8(lin[s])
    _in_strips(strip, len(lin))
    return out


# -------------------------------------------------------------------- sharpness

def sharpness(lin_bgr: np.ndarray, win: int = SHARP_WIN) -> np.ndarray:
    """Local fine-detail energy: how much of the picture survives at pixel scale.

    On the *log* of luminance, so it measures contrast relative to the local
    tone rather than absolute. Two shots of one desk differ slightly in exposure,
    and without the log the brighter frame wins everywhere on brightness alone --
    which is not what "in focus" means.
    """
    return cv2.boxFilter(_detail(lin_bgr), -1, (win, win))


DETAIL_REACH = 8            # px; how far _detail() looks


def _detail(lin_bgr: np.ndarray) -> np.ndarray:
    """sharpness() before it is averaged over a neighbourhood."""
    g = cv2.log(cv2.max(cv2.cvtColor(lin_bgr, cv2.COLOR_BGR2GRAY), 1e-4))
    lap = cv2.Laplacian(cv2.GaussianBlur(g, (0, 0), 1.0), cv2.CV_32F, ksize=3)
    return cv2.multiply(lap, lap)


# ------------------------------------------------------------------- alignment

# One at a time: it uses every core by itself, and takes 600 MB while it does.
_SIFT = threading.Lock()


def find_features(bgr: np.ndarray, size: int = MATCH_SIZE):
    """SIFT keypoints as (N x 2 positions in full-size px, descriptors)."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    k = max(2, -(-max(gray.shape) // size))            # SIFT starts by doubling it again
    gray = shrink(gray, k)
    with _SIFT:
        kp, d = cv2.SIFT_create(nfeatures=SIFT_FEATURES).detectAndCompute(gray, None)
    # pixel centres, not corners: half a pixel at each scale
    return (np.float32([p.pt for p in kp]).reshape(-1, 2) + 0.5) * k - 0.5, d


class Reference:
    """The frame the others are lined up on, with what every one of them needs from
    it worked out once instead of once per frame."""

    def __init__(self, bgr: np.ndarray, valid: np.ndarray = None, features=None):
        self.bgr, self.valid = bgr, valid
        self.gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        if features is not None:
            self.features = features

    @cached_property
    def features(self):
        return find_features(self.bgr)

    @cached_property
    def tone(self):
        return _tone(self.bgr)


def _tone(bgr: np.ndarray) -> np.ndarray:
    """A frame's linear colour with everything finer than GAIN_BLUR gone."""
    return cv2.GaussianBlur(shrink_linear(bgr, linear_table(), COARSE), (0, 0), GAIN_BLUR / COARSE)


def _homography(ref_features, features):
    """SIFT + RANSAC. A homography is the exact model here -- the prints all lie
    on one plane -- so this is a fit, not an approximation, and its inlier count
    doubles as the "is this the same layout at all?" test."""
    (kr, dr), (k, d) = ref_features, features
    if dr is None or d is None or len(k) < 2 or len(kr) < 2:
        return None, 0, 0, 0.0
    pairs = cv2.BFMatcher().knnMatch(d, dr, k=2)
    # One match per reference point, the nearest. Out of focus, points by the hundred
    # look like the same corner of a card, and if they may all claim it they agree
    # with each other on a view that squashes the frame into that corner.
    best = {}
    for m, n in pairs:
        if m.distance < MATCH_RATIO * n.distance and (
                m.trainIdx not in best or m.distance < best[m.trainIdx].distance):
            best[m.trainIdx] = m
    good = list(best.values())
    if len(good) < 4:
        return None, len(good), 0, 0.0
    src = k[[m.queryIdx for m in good]].reshape(-1, 1, 2)
    dst = kr[[m.trainIdx for m in good]].reshape(-1, 1, 2)
    H, mask = cv2.findHomography(src, dst, cv2.RANSAC, RANSAC_PX)
    if H is None:
        return None, len(good), 0, 0.0
    inl = mask.ravel().astype(bool)

    def misses(H):
        return np.linalg.norm(cv2.perspectiveTransform(src, H) - dst, axis=2).ravel()
    if inl.sum() >= MIN_INLIERS:
        near = misses(H) < REFIT_PX
        H = cv2.findHomography(src[near], dst[near], 0)[0]
        if H is None:
            return None, len(good), 0, 0.0
    res = misses(H)[inl]
    return H, len(good), int(inl.sum()), float(np.median(res)) if inl.any() else 0.0


def _tile_shifts(ref_gray: np.ndarray, gray: np.ndarray, tiles: int,
                 valid: np.ndarray = None):
    """Phase-correlate a grid of tiles: how far this frame's content sits from
    the reference's, tile by tile, after the homography.

    Tiles with nothing to correlate (flat desk), peaks too weak to believe, and
    tiles the other frame does not fully cover are left out entirely -- an answer
    of 0 and no answer at all are different things, and averaging the second into
    the field would drag it toward zero. The coverage test matters more than it
    sounds: a tile hanging off the edge of the other shot correlates its content
    against blank, which is not a small error but an arbitrary one.
    """
    h, w = ref_gray.shape
    th, tw = h // tiles, w // tiles
    d = np.zeros((tiles, tiles, 2), np.float32)
    ok = np.zeros((tiles, tiles), bool)
    win = cv2.createHanningWindow((tw, th), cv2.CV_32F)

    def measure(ij):
        i, j = ij
        sl = (slice(i * th, i * th + th), slice(j * tw, j * tw + tw))
        a = ref_gray[sl].astype(np.float32)
        b = gray[sl].astype(np.float32)
        if a.std() < REFINE_MIN_STD or (valid is not None and not valid[sl].all()):
            return
        (dx, dy), resp = cv2.phaseCorrelate(a, b, win)
        if resp < REFINE_RESP or max(abs(dx), abs(dy)) > SHIFT_MAX:
            return
        d[i, j], ok[i, j] = (dx, dy), True
    list(_LEAF.map(measure, np.ndindex(tiles, tiles)))
    return d, ok, (th, tw)


def _smooth_field(d: np.ndarray, ok: np.ndarray) -> np.ndarray:
    """The tile shifts as a slowly-varying field: grow the measured tiles into
    the unmeasured ones, then smooth. What is being modelled is an optical
    property of the lens, which varies slowly across the frame, so per-tile
    scatter is noise and smoothing it away is not a compromise."""
    out = d.copy()
    for c in range(2):
        arr = out[:, :, c]
        for _ in range(4):
            num = cv2.blur(arr * ok, (3, 3))
            den = np.maximum(cv2.blur(ok.astype(np.float32), (3, 3)), 1e-6)
            arr[~ok] = (num / den)[~ok]
        out[:, :, c] = cv2.GaussianBlur(arr, (0, 0), 0.9)
    return out


def _moved_tiles(d: np.ndarray, ok: np.ndarray, tol: float = MOVE_TOL):
    """Tiles whose shift does not belong to the smooth field the others describe.

    This tool's one silent failure is a print that was nudged between shots: the
    alignment is global, so a moved print lands in two places at once and blends
    into a ghost, with a perfectly ordinary-looking report. Disagreement alone
    can't catch it -- the frames are *supposed* to disagree, that being the focus
    difference this exists to exploit. But a moved print disagrees in a way the
    optics cannot: it sits off the smooth residual field that every other tile
    shares, and by tens of pixels rather than the field's own 1.2.

    The model is a *cubic* surface in x and y, refit twice without its outliers
    so one moved print can't bend it toward itself and hide. Cubic because the
    dominant cause is radial distortion, whose displacement goes as k*r^2 times
    the radius -- third order, not second. On the real pair it earns the extra
    terms: fitting the 84 measured tiles leaves 1.89 px at first order, 1.58 at
    second and 1.22 at third, so `MOVE_TOL` clears the honest scatter by 2.5x.
    """
    tiles = d.shape[0]
    off = np.zeros((tiles, tiles), np.float32)
    gy, gx = np.mgrid[0:tiles, 0:tiles].astype(np.float32) / max(tiles - 1, 1) - 0.5
    A = np.stack([(gx ** (p - q)) * (gy ** q)
                  for p in range(4) for q in range(p + 1)], -1)[ok]
    v = d[ok]
    if A.shape[0] < 2 * A.shape[1]:
        return ok.copy(), off      # too few tiles to model: nothing is vouched for
    keep = np.ones(A.shape[0], bool)
    for _ in range(3):
        c, *_ = np.linalg.lstsq(A[keep], v[keep], rcond=None)
        r = np.linalg.norm(v - A @ c, axis=1)
        if (r <= tol).sum() < 2 * A.shape[1]:
            # No cubic describes even a majority of the tiles. Say so by
            # flagging everything rather than reporting a clean frame -- the one
            # thing this check must never do is stay quiet about not knowing.
            off[ok] = r
            return ok.copy(), off
        keep = r <= tol
    off[ok] = r
    return ok & (off > tol), off


def refine_field(ref_gray: np.ndarray, gray: np.ndarray, tiles: int = REFINE_TILES,
                 valid: np.ndarray = None):
    """The sub-pixel residual the homography leaves, as a dense remap field,
    plus the tiles that don't belong to it. Returns (field, max px, moved).

    Skipping the refinement is not an option that merely costs accuracy: the tie
    band between two focus zones is exactly where both frames contribute, and
    blending two frames a pixel apart there gave back 12% of B4's sharpness in
    testing. With it, the worst print keeps 96.9%.

    A moved print is *excluded* from the field rather than corrected by it. The
    correction is a rubber sheet: bending it to follow one print would drag that
    print's neighbours off alignment to chase something that genuinely isn't
    there any more, turning one bad region into several.
    """
    h, w = ref_gray.shape
    d, ok, (th, tw) = _tile_shifts(ref_gray, gray, tiles, valid)
    if not ok.any():
        return None, 0.0, []
    moved, off = _moved_tiles(d, ok)
    field = _smooth_field(d, ok & ~moved)
    x, y = map_nodes(h, w)
    f = sample_at(field, x, y, tiles / w, tiles / h, cv2.INTER_CUBIC)
    regions = [(int(j * tw), int(i * th), tw, th, float(off[i, j]))
               for i, j in zip(*np.where(moved))]
    return (x + f[..., 0], y + f[..., 1]), float(np.hypot(field[..., 0], field[..., 1]).max()), regions


# A map says where in one picture each pixel of another comes from. Everything that
# goes into one is smooth, so it is kept at a node every COARSE pixels and only drawn
# out to full size in resample(). The nodes run on past the frame by MAP_PAD, which
# keeps its edges interpolated and gives glaremerge's flow somewhere to reach.
MAP_PAD = 6


def map_nodes(h: int, w: int) -> tuple:
    """Where the nodes of a map over an h x w frame sit, in its pixels: (x, y)."""
    def along(n):
        return ((np.arange(-MAP_PAD, -(-n // COARSE) + MAP_PAD, dtype=np.float32) + 0.5)
                * COARSE - 0.5)
    return tuple(np.meshgrid(along(w), along(h)))


def sample_at(small: np.ndarray, x, y, kx: float, ky: float, interp=cv2.INTER_LINEAR):
    """Read a smaller copy of a frame, `kx` by `ky` its size, at full-size positions."""
    return cv2.remap(small, (x + 0.5) * kx - 0.5, (y + 0.5) * ky - 0.5, interp,
                     borderMode=cv2.BORDER_REPLICATE)


def _through(H: np.ndarray, field: tuple) -> tuple:
    """The refinement and the homography as one map into the photo as shot, so that
    it is resampled once. Resampling is what softens: once with a cubic keeps slightly
    more detail than warping and then correcting did, each with Lanczos, and takes a
    tenth of the time."""
    x, y = field
    A = np.linalg.inv(H).astype(np.float32)
    u, v, t = (row[0] * x + row[1] * y + row[2] for row in A / A[2, 2])
    ahead = t > 1e-6                   # the rest is behind the camera, so nowhere
    t = np.where(ahead, t, 1)
    return np.where(ahead, u / t, -1), np.where(ahead, v / t, -1)


def resample(img: np.ndarray, where: tuple, shape: tuple):
    """The photo seen through a map: (frame, where the map lands inside the photo)."""
    h, w = img.shape[:2]
    H, W = shape
    pad = MAP_PAD * COARSE
    out, valid = np.empty((H, W, 3), np.uint8), np.empty((H, W), bool)

    def strip(s):
        x, y = (enlarge_rows(m, COARSE, slice(s.start + pad, s.stop + pad), W + pad)[:, pad:]
                for m in where)
        out[s] = cv2.remap(img, x, y, cv2.INTER_CUBIC)
        # a pixel in from the edge, so the cubic never reaches past it into black
        valid[s] = (x >= 1) & (x <= w - 3) & (y >= 1) & (y <= h - 3)
    _in_strips(strip, H)
    return out, valid


def _plausible(H: np.ndarray, shape, ref_shape) -> bool:
    """Whether a homography could be two photographs of one desk: the frame stays
    in one piece, isn't mirrored, and keeps its size to within `MAX_ZOOM`.

    An inlier count can't tell. Matches crowded onto one repeating feature agree
    with each other perfectly -- 320 of them once, at 0.06 px -- on a view that
    smears the frame into streaks.
    """
    h, w = shape[:2]
    c = np.array([[0, 0, 1], [w, 0, 1], [w, h, 1], [0, h, 1]], float) @ H.T
    if not (c[:, 2] * np.sign(H[2, 2]) > 1e-6).all():
        return False
    q = c[:, :2] / c[:, 2:]
    side, after = np.roll(q, -1, 0) - q, np.roll(q, -2, 0) - np.roll(q, -1, 0)
    if not (side[:, 0] * after[:, 1] - side[:, 1] * after[:, 0] > 0).all():
        return False
    zoom = np.sqrt(cv2.contourArea(q.astype(np.float32)) / (ref_shape[0] * ref_shape[1]))
    return 1 / MAX_ZOOM < zoom < MAX_ZOOM


def covered(H: np.ndarray, shape, size) -> np.ndarray:
    """Where a photo of `shape` lands in a frame of `size`, both (h, w), seen through H."""
    h, w = shape[:2]
    q = cv2.perspectiveTransform(np.float32([[[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]]]), H)
    return cv2.fillConvexPoly(np.zeros(size, np.uint8), np.round(q[0]).astype(np.int32), 1) > 0


def look_through(img: np.ndarray, where: tuple, k: int, shape: tuple):
    """resample() to a frame `k` times smaller, in linear light, without making the full
    one: (linear BGR, where the map lands inside the photo)."""
    h, w = img.shape[:2]
    n = [-(-s // k) for s in shape]
    x, y = np.meshgrid(*[(np.arange(m, dtype=np.float32) + 0.5) * k - 0.5 for m in n[::-1]])
    pad = MAP_PAD * COARSE
    x, y = (sample_at(m, x + pad, y + pad, 1 / COARSE, 1 / COARSE) for m in where)
    small = shrink_linear(img, linear_table(), k)
    return (sample_at(small, x, y, 1 / k, 1 / k),
            (x >= 1) & (x <= w - 3) & (y >= 1) & (y <= h - 3))


def align(ref, img_bgr: np.ndarray, name: str = "",
          refine: bool = True, ref_valid: np.ndarray = None):
    """Put one frame into the reference's pixel grid, in linear light.

    Returns (linear BGR, valid mask, FrameReport). `linear` is gain-matched to
    the reference per channel so the join can't show as a tone step; the match is
    done in linear light like every other colour operation here, and over the
    overlap only, excluding crushed and clipped pixels which carry no ratio.

    `ref` is a frame, or a `Reference` when several are to be aligned to one.
    `ref_valid` marks the part of the reference that is photograph. It matters
    only when the reference has itself been warped (glaremerge straightens it
    first): correlating a frame against the blank corners that opens up gives an
    arbitrary shift, the same trap `_tile_shifts` avoids on the other side.
    """
    if not isinstance(ref, Reference):
        ref = Reference(ref, ref_valid)
    warped, valid, _, rep = register(ref, img_bgr, name, refine)
    if rep.failed:
        return None, None, rep
    return cv2.LUT(warped, linear_table(rep.gains)), valid, rep


def register(ref: Reference, img_bgr: np.ndarray, name: str, refine: bool = True,
             features=None, frame: bool = True, matched=None):
    """align(), stopping short of linear light: (8-bit frame, valid, map, report). Its
    gains are in the report. A quarter of the memory, for callers that hold several,
    and the map lets glaremerge move a frame again without resampling it twice. It has no
    use for the frame before that, so it can do without (`frame=False`). `matched` is
    _homography()'s answer, if that has been asked already."""
    rep = FrameReport(name=name)
    h, w = ref.gray.shape
    H, rep.matches, rep.inliers, rep.reproj = matched or _homography(
        ref.features, features or find_features(img_bgr))
    if H is None or rep.inliers < MIN_INLIERS:
        rep.failed = (f"only {rep.inliers} inliers from {rep.matches} matches "
                      f"(need {MIN_INLIERS}) -- is this the same layout?")
        return None, None, None, rep

    if not _plausible(H, img_bgr.shape, ref.bgr.shape):
        rep.failed = (f"{rep.inliers} matches agree on a view no camera could have had "
                      f"-- too blurred, or not the same layout?")
        return None, None, None, rep

    gray = cv2.warpPerspective(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY), H, (w, h),
                               flags=cv2.INTER_CUBIC)
    valid = covered(H, img_bgr.shape, (h, w))
    both = valid if ref.valid is None else valid & ref.valid
    field, residual, rep.moved = refine_field(ref.gray, gray, valid=both)
    # The movement check is measured either way: --no-refine turns off the
    # correction, not the warning.
    if refine and field is not None:
        rep.residual = residual
    else:
        field = map_nodes(h, w)
    where = _through(H, field)
    if frame:
        warped, valid = resample(img_bgr, where, (h, w))
        b_lp = _tone(warped)
        small, inside = shrink(warped, COARSE, cv2.INTER_NEAREST), shrink(
            valid.astype(np.uint8), COARSE, cv2.INTER_NEAREST) > 0
    else:
        warped = valid = None
        b_lp, inside = look_through(img_bgr, where, COARSE, (h, w))
        small = to_srgb8(b_lp)
        b_lp = cv2.GaussianBlur(b_lp, (0, 0), GAIN_BLUR / COARSE)

    # Fit the ratio on low-passed copies. Straight least squares on the pixels
    # is biased by exactly the thing this tool exists for: where the reference is
    # sharp and this frame is soft the ratio reads high, where it is the other way
    # round it reads low, and the two don't cancel -- the sharp frame carries all
    # the high-frequency energy the sum is weighted by. On a fixture built with a
    # known 1.06 stop between the frames that came out as 0.904 instead of 0.943.
    # Past the defocus scale both frames carry the same picture, so blurring first
    # leaves only the tone difference the gain is meant to describe.
    a_lp = ref.tone

    def sample(x):
        return shrink(x, COARSE, cv2.INTER_NEAREST)
    # A pixel crushed or clipped in *either* frame carries no ratio: one the
    # brighter frame clipped but the reference didn't reads as "this frame is
    # darker here" when it is only flat. Worth 3 points of gain back when the fit
    # ran on the pixels; with the low-pass above it measures as nothing, on a
    # fixture whose middle 36% is deliberately blown. Kept because it is correct
    # and free, not because it is currently doing work.
    ref_gray, warped_gray = sample(ref.gray), cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    if ref.valid is not None:
        inside &= sample(ref.valid.astype(np.uint8)) > 0
    usable = (inside & (ref_gray > 8) & (ref_gray < 248)
              & (warped_gray > 8) & (warped_gray < 248))
    a, b = a_lp[usable].astype(np.float64), b_lp[usable].astype(np.float64)
    rep.gains = tuple(float(g) for g in (a * b).sum(0) / np.maximum((b * b).sum(0), 1e-9))
    return warped, valid, where, rep


# ---------------------------------------------------------------------- merge

def blend_weights(lins: list, valids: list) -> np.ndarray:
    """How much of each aligned frame every pixel takes: a softmax over sharpness,
    computed on a *blurred* copy of that sharpness.

    Blurring the decision and not the image is what keeps a seam off a card edge.
    It is not free, and the trade is worth stating: on the real pair a hard
    per-pixel pick actually measures slightly *sharper* (worst print 97.7% of the
    best frame against 96.3%), because the tie band gets one frame outright
    instead of a mixture. What it also gets is a patchwork -- 2.4% of pixels
    change by more than 4/255, in blobs following pixel-scale noise in the
    sharpness measure rather than anything about the photograph. Sharpness is not
    the only thing being preserved here: which frame a pixel comes from should be
    a property of the region, not of grain, or two frames' noise and whatever
    sub-pixel misalignment remains get interleaved at pixel scale.
    """
    return _weights([_leaning(shrink(_detail(l), COARSE), v) for l, v in zip(lins, valids)],
                    valids, slice(0, len(valids[0])))


def _leaning(s: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """How sharp a frame is around each spot, as the blurred log the softmax takes.
    On the coarse grid, but from detail measured at full size."""
    s = cv2.boxFilter(s, -1, (SHARP_WIN // COARSE | 1,) * 2)
    s[shrink(valid.astype(np.uint8), COARSE, cv2.INTER_NEAREST) == 0] = 0
    return cv2.GaussianBlur(np.log(s + 1e-6), (0, 0), BLEND_SIGMA / COARSE)


def _weights(leanings, valids: list, rows: slice) -> np.ndarray:
    """The softmax over some rows, at full size and cut to where each frame reaches."""
    top, bottom = max(rows.start // COARSE - 1, 0), -(-rows.stop // COARSE) + 1
    L = np.stack([l[top:bottom] for l in leanings])
    small = np.exp((L - L.max(0)) * BLEND_SHARPNESS)
    s = slice(rows.start - top * COARSE, rows.stop - top * COARSE)
    W = np.stack([enlarge_rows(x, COARSE, s, v.shape[1]) * v[rows]
                  for x, v in zip(small, valids)])
    W /= np.maximum(W.sum(0), 1e-9)
    # Nothing valid anywhere but the reference: fall back to it rather than
    # emitting black, which no caller would notice until they looked.
    W[0][W.sum(0) < 1e-6] = 1.0
    return W


def merge(frames: list, names: list = None, refine: bool = True):
    """Focus-stack aligned frames onto the first. Returns (uint8 BGR, reports).

    A frame that could not be lined up is reported and left out rather than
    blended in; see `blend_weights` for how the rest are weighed against each
    other.
    """
    names = names or [f"frame {i}" for i in range(len(frames))]
    ref = Reference(frames[0])

    def lean(img, table, valid):
        return _leaning(shrink_linear(img, table, COARSE, _detail, DETAIL_REACH), valid)

    with ThreadPoolExecutor(FRAMES_AT_ONCE) as pool:
        ready = pool.submit(lambda: (ref.features, ref.tone))

        def run(img, name):
            ready.result()
            warped, valid, _, rep = register(ref, img, name, refine)
            if rep.failed:
                return rep, None
            table = linear_table(rep.gains)
            return rep, (warped, table, valid, lean(warped, table, valid))
        aligned = list(pool.map(run, frames[1:], names[1:]))

    everywhere = np.ones(ref.gray.shape, bool)
    table = linear_table()
    aligned.insert(0, (FrameReport(name=names[0], reference=True),
                       (ref.bgr, table, everywhere, lean(ref.bgr, table, everywhere))))
    reports = [rep for rep, _ in aligned]
    images, tables, valids, leanings = zip(*[kept for _, kept in aligned if kept])
    out = np.empty_like(ref.bgr)
    taken = []

    def strip(s):
        W = _weights(leanings, valids, s)
        taken.append(W.sum((1, 2), dtype=np.float64))
        lin = sum(wt[:, :, None] * cv2.LUT(img[s], t)
                  for wt, img, t in zip(W, images, tables))
        out[s] = to_srgb(lin).round()
    _in_strips(strip, len(out))
    for r, share in zip([r for r in reports if not r.failed], sum(taken) / ref.gray.size):
        r.share = float(share)
    return out, reports


# ------------------------------------------------------------------------ CLI

def describe(rep: FrameReport) -> str:
    if rep.reference:
        return f"{rep.name:<34} reference"
    if rep.failed:
        return f"{rep.name:<34} SKIPPED: {rep.failed}"
    moved = ""
    if rep.moved:
        worst = max(r[4] for r in rep.moved)
        moved = f"  MOVED: {len(rep.moved)} regions, up to {worst:.1f} px"
    return (f"{rep.name:<34} {rep.inliers}/{rep.matches} inliers  "
            f"reproj={rep.reproj:.2f}px  refined={rep.residual:.2f}px  "
            f"gain=({rep.gains[0]:.3f},{rep.gains[1]:.3f},{rep.gains[2]:.3f})  "
            f"share={rep.share:.0%}{moved}")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", help="shots of the same layout; the first is the reference")
    ap.add_argument("-o", "--out", help="output file (required unless --check)")
    ap.add_argument("--check", action="store_true",
                    help="align and report, write nothing")
    ap.add_argument("--quality", type=int, default=96, help="JPEG quality")
    ap.add_argument("--no-refine", action="store_true",
                    help="skip the local residual correction (diagnostic: on the "
                         "reference pair it takes the worst print from 88%% of the "
                         "best single frame to 97%%)")
    args = ap.parse_args()

    if len(args.files) < 2:
        print("need at least two shots to merge", file=sys.stderr)
        return 2
    if not args.out and not args.check:
        print("give -o OUT, or --check to report without writing", file=sys.stderr)
        return 2
    # Checked here rather than left to imwrite: the merge is minutes of work, and
    # cv2 picks its encoder off the extension, so a typo (`merged.jpy`) throws
    # only at the very end -- after every frame has been aligned and blended.
    if args.out:
        ext = os.path.splitext(args.out)[1].lower()
        if ext not in WRITABLE:
            print(f"can't write '{ext or args.out}' -- OpenCV picks its encoder from "
                  f"the extension. Use one of: {', '.join(sorted(WRITABLE))}",
                  file=sys.stderr)
            return 2

    frames, names = [], []
    for path in args.files:
        img = cv2.imread(path)
        if img is None:
            print(f"can't read {path}", file=sys.stderr)
            return 1
        frames.append(img)
        names.append(os.path.basename(path))

    out, reports = merge(frames, names, refine=not args.no_refine)
    for rep in reports:
        print(describe(rep))

    sys.stdout.flush()
    if any(r.moved for r in reports):
        print("\nSomething on the desk moved between shots. The merge blends both "
              "positions there, so those regions will ghost -- reshoot, or drop "
              "the offending frame.", file=sys.stderr)
    skipped = [r for r in reports if r.failed]
    if len(skipped) == len(reports) - 1:
        print("\nNothing lined up with the reference; there is nothing to merge.",
              file=sys.stderr)
        return 1

    if args.check:
        print(f"\n--check: {out.shape[1]}x{out.shape[0]} merge not written")
        return 0

    if not cv2.imwrite(args.out, out, [cv2.IMWRITE_JPEG_QUALITY, args.quality]):
        print(f"couldn't write {args.out}", file=sys.stderr)
        return 1
    _copy_exif(args.files[0], args.out, out.shape[1], out.shape[0])
    print(f"\n-> {args.out}  ({out.shape[1]}x{out.shape[0]}, "
          f"EXIF from {names[0]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
