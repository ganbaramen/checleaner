#!/usr/bin/env python3
"""Merge several shots of the *same, unmoved* layout into one that is straight-on
and free of reflections.

Prints are glossy and the lamp is somewhere, so a shot taken from directly above
usually has a streak of light across a print, and one taken from the side to
avoid it has the desk leaning away. But a reflection belongs to the camera
position, not to the print: move the phone and it lands somewhere else. So a few
shots from different places hold, between them, a clean view of every spot.

    python3 tools/glaremerge.py <shot*>.jpg -o merged.jpg
    python3 tools/glaremerge.py <shot*>.jpg --check                # report only

A side tool like focusmerge, for the same reasons and used the same way: it has
to be told the files are one arrangement, and it runs *before* checleaner, whose
colour pass then treats the result as an ordinary photo. It shares focusmerge's
alignment and none of its blend, because they want opposite things from a
reflection: lit-up gloss is the sharpest thing in the frame, so picking the
sharper shot picks the glare.

Shots can be at any angle and any way up. The one nearest to straight-on becomes
the reference (`--ref` overrides), gets its remaining tilt taken out, and gives
the output its framing and EXIF. docs/PIPELINE.md § Removing reflections has the
method and where the constants came from.
"""
import functools
import os
import sys
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from checleaner import to_srgb, _copy_exif
from tools.focusmerge import (
    align, register, resample, find_features, look_through,
    covered, _homography, Reference, FrameReport, WRITABLE, srgb8,
    map_nodes, sample_at, MAP_PAD, COARSE, FRAMES_AT_ONCE, DETAIL_REACH,
    linear_table, to_srgb8, shrink, shrink_linear, enlarge, enlarge_rows,
    _tile_shifts, _in_strips)


# ------------------------------------------------------------------ constants

# Every decision (flow, lighting, glare, weights) is made on copies this long and
# applied to the full-size frames. All of them are regional, and holding every
# frame's working maps at 12 MP swaps a laptop to a crawl. Pixel sizes below are
# at this scale.
ANALYSIS = 2000
# Half of focusmerge's: these shots are all in focus somewhere, and the flow has the last
# word. It finds as many matches to within a tenth (1270 for 1412, 675 for 668), in a
# quarter of the time and memory.
MATCH_SIZE = 1024

# Straightening.
DEFAULT_F35 = 24.0          # no EXIF focal length: a phone's main lens
PAPER_EDGE = 0.7            # a line counts if one side is at least this bright...
PAPER_STEP = 0.25           # ...and the other this much darker (x the paper white).
                            # Leaves card borders; drops wood grain, which is
                            # plentiful, dead straight, and not parallel to cards
MIN_LINES = 12
MIN_LEVEL = 0.6             # share of lines that must end up square to the frame.
                            # Real shots reach 0.74-0.88
REF_TIE = 1.5               # degrees; shots this close in tilt are equally good, so
                            # the first one given wins and picks which way is up

# Parallax. Overlapping prints sit at different heights, so off-axis they shift
# against each other by a few px that no homography or smooth field can hold.
FLOW_MAX = 8.0
FLOW_MARGIN = 33            # px; the flow is wrong for some way *around* a blown streak
FLOW_SMOOTH = 12.0
# Leftover per-tile shift after that, on glare-free tiles, before calling it a
# print that moved.
MOVE_TOL = 4.0
MOVE_TILES = 5              # touching tiles, of a 20 x 20 grid

# Glare. A reflection adds light, so the darkest shot of a spot is normally the
# clean one, and anything off it by more than FLOOR + TOL x is reflection. See
# _excess for when it isn't.
GLARE_FLOOR = 0.015         # linear light
GLARE_TOL = 0.12
GLARE_TOL_ROUGH = 0.25      # first pass, before the lighting has been evened out
BLOWN = 0.9                 # two shots this bright agree only because both clipped
EDGE_SLACK = 11             # px across; how far out of place an edge may be
CRACK = 21                  # px across; a dark line thinner than this is not a clean view
AGREE_MIN = 25              # px across; agreement narrower than this is coincidence
AGREE_RIM = 61              # px across; how far round a dark patch it loses its vote
REGION = 10.0               # blur that swallows defocus
STRONG = 2.5                # x tolerance; more than sharp-against-soft can explain
GLARE_GROW = 25             # a streak's soft fringe goes with it
GLARE_COST = 6.0
GLARE_CAP = 4.0             # COST x CAP must stay above FOCUS_CAP + GLITTER_CAP: a
                            # blown streak is perfectly smooth, so on anything pale
                            # the glitter rule votes *for* it and has to lose
HALO_FROM = 1.5             # x tolerance, over a patch at least...
HALO_MIN = 21               # ...this many px across
HALO_REACH = 120.0          # px
HALO_COST = 8.0             # off the border only, where GLITTER_COST doesn't apply, so the
                            # two never add up past the glare cap
DESK_SMOOTH = 80.0          # px
DESK_COST = 3.0
DESK_MIN_PRINT = 0.004      # share of the frame; smaller pale things are on the desk
DESK_CLEAR = 41             # px
DESK_REACH = 100            # px; wood is sampled this near the prints. Further out is
                            # floor, which taught it that black is a colour of wood
DESK_SIGMA = 2.0
DESK_SLACK = 0.1            # log units; the wood's hue is steadier than its measurement
DESK_TRIMS = 7
DESK_SAMPLE = 50000         # px of wood are plenty to describe it by
DESK_ALIKE = 0.7            # share of a gap that is wood-coloured; the two real gaps
                            # have 0.99, and no picture this size in eight sets passes 0.31
DESK_GAP_MIN = 5000         # px; slivers of a picture can match by chance
LIGHT_ORDER = 3             # polynomial surface for a shot's lighting
LIGHT_SCATTER = 0.08        # log units; further off the surface than this fades out

# Focus is the tie-break between clean shots, never a reason to accept glare.
FOCUS_WEIGHT = 4.0
FOCUS_SIGMA = 30.0
FOCUS_CAP = 8.0

# Bare paper, where detail means glitter (see merge()).
BARE = 0.55                 # x the paper white
GLITTER_SIGMA = 8.0
WHITE_REACH = 200.0         # px to look for paper; past a picture's half-width
WHITE_MIN = 0.4             # x the brightest paper; wood on its own has none to go by
INK_CHROMA = 0.3            # linear (max - min) / max, relative to the paper
INK_MARGIN = 15             # px kept clear of it; strokes are detail worth having
GLITTER_FLOOR = 0.03        # clean paper measures 0.003-0.03, sharp or soft; glitter 0.1-1.7
GLITTER_COST = 6.0
GLITTER_CAP = 12.0          # on glitter and sparkle together
SPARKLE_FROM = 1.12         # x the paper round it; pen strokes make 1.08 of clean paper
SPARKLE_LEVEL = 20.0
SPARKLE_COST = 600.0        # steep: averaged over a caption, glitter anyone would see is 0.02


@dataclass
class ShotReport:
    """What happened to one shot. Printed per file, and asserted on."""
    name: str
    tilt: float = 0.0            # degrees off straight-on
    level: float = 0.0           # share of card edges the fit squares up
    straightened: bool = False   # False: too few edges to trust, left as shot
    reference: bool = False
    align: FrameReport = None
    glare: float = 0.0           # share of this shot lost to reflections
    share: float = 0.0           # share of the output that came from it
    moved: int = 0               # tiles that still don't line up
    failed: str = ""


# Whole shots at once. Separate from focusmerge's pool of leaf work, which these wait on.
_SHOTS = ThreadPoolExecutor(FRAMES_AT_ONCE)


# Set where there are no threads: the phone page runs the whole merge in several workers
# at once, each with a memory of its own. They go through the same steps on the same
# numbers, so nothing needs handing out; each does its share of a step and they swap
# results. Needs `size`, `rank` and `swap(parts)`, which gives part i to worker i and
# returns what each of them gave this one.
TEAM = None


def _mine(fn, who, *work) -> list:
    """fn over the shots, each on the worker that has it: `who` is their numbers. None
    for the others' results, which stay where they are."""
    if TEAM is None:
        return list(_SHOTS.map(fn, *work))
    return [fn(*w) if i % TEAM.size == TEAM.rank else None for i, *w in zip(who, *work)]


def _each(fn, who, *work) -> list:
    """The same, with everyone given every result."""
    out = _mine(fn, who, *work)
    if TEAM is None:
        return out
    got = TEAM.swap([[o for o, i in zip(out, who) if i % TEAM.size == TEAM.rank]] * TEAM.size)
    got = [iter(g) for g in got]
    return [next(got[i % TEAM.size]) for i in who]


def _blocks(height: int) -> list:
    """The rows each worker answers for: whole strips, about as many each."""
    size = TEAM.size if TEAM else 1
    cuts = [min(round(height * i / size / 120) * 120, height) for i in range(size)] + [height]
    return [slice(a, b) for a, b in zip(cuts, cuts[1:])]


def _each_rows(fn, who, height: int, *work) -> tuple:
    """_each() where fn gives maps `height` rows tall and a worker only needs its own rows
    of them: (first of those rows, a stack of the shots' maps for each thing fn gives)."""
    out = _mine(fn, who, *work)
    if TEAM is None:
        return 0, [np.stack(m) for m in zip(*out)]
    blocks = _blocks(height)
    got = TEAM.swap([[tuple(m[b] for m in o) for o, i in zip(out, who)
                      if i % TEAM.size == TEAM.rank] for b in blocks])
    got = [iter(g) for g in got]
    return (blocks[TEAM.rank].start,
            [np.stack(m) for m in zip(*[next(got[i % TEAM.size]) for i in who])])


def _by_rows(fn, height: int, *outs) -> None:
    """_in_strips(), shared out. `fn` fills rows of the arrays `outs`, whose rows are the
    last axis but one, or the first of three if the last is a colour."""
    if TEAM is None:
        return _in_strips(fn, height)
    blocks = _blocks(height)
    b = blocks[TEAM.rank]
    _in_strips(lambda s: fn(slice(s.start + b.start, s.stop + b.start)), b.stop - b.start)

    def rows(out, s):
        return out[s] if out.shape[0] == height else out[:, s]
    for d, got in zip(blocks, TEAM.swap([[rows(o, b) for o in outs]] * TEAM.size)):
        for o, x in zip(outs, got):
            rows(o, d)[:] = x


def _blur(x, sigma):
    """Gaussian blur. A wide one is done on a smaller copy: what is left after it has
    no detail the small copy lacks, and its cost otherwise grows with its width."""
    k = int(sigma / 4)
    if k < 2:
        return cv2.GaussianBlur(x, (0, 0), sigma)
    return enlarge(cv2.GaussianBlur(shrink(x, k), (0, 0), sigma / k), k, x.shape)


def _scale(shape) -> int:
    """How many times smaller the copy that decisions are made on is."""
    return max(1, round(max(shape[:2]) / ANALYSIS))


@functools.cache
def _boxes(k):
    """A disc `k` px across as the boxes it is made of: (width, height) each."""
    wide = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)).sum(1)
    return [(int(w), int((wide >= w).sum())) for w in np.unique(wide)]


def _each_box(op, pick, x, k, **kw):
    """Dilate or erode by a disc, a box at a time. The answer is the same to the bit,
    but cv2 takes a box in one pass whatever its size and a disc pixel by pixel. That
    was half of the whole merge in a browser, where it has no vector instructions."""
    x = np.asarray(x)
    out = None
    for box in _boxes(k):
        part = op(x, np.ones(box[::-1], np.uint8), **kw)
        out = part if out is None else pick(out, part, dst=out)
    return out


def _dilate(x, k):
    return _each_box(cv2.dilate, cv2.max, x, k)


def _erode(x, k, **kw):
    return _each_box(cv2.erode, cv2.min, x, k, **kw)


def _open(x, k):
    """Drop whatever a disc `k` px across doesn't fit into."""
    return _dilate(_erode(x, k), k)


def _close(x, k):
    """Fill whatever gaps a disc `k` px across doesn't fit into."""
    return _erode(_dilate(x, k), k)


def _luma(lin):
    return cv2.cvtColor(lin, cv2.COLOR_BGR2GRAY)


# --------------------------------------------------------------- straightening

def focal_35mm(path: str):
    """The 35 mm-equivalent focal length from EXIF, or None. Zoom is already in
    it, so it stays right for a shot taken at 2x."""
    try:
        import piexif
        return float(piexif.load(path)["Exif"][piexif.ExifIFD.FocalLengthIn35mmFilm]) or None
    except Exception:
        return None                       # missing or malformed EXIF is ordinary


def _card_lines(img: np.ndarray):
    """Straight segments with paper on one side: (N x 4 endpoints, lengths)."""
    k = _scale(img.shape)
    g = shrink(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), k)
    # Not LSD_REFINE_ADV: same lines, but it can take a minute over a noisy frame
    found = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD).detect(g)[0]
    if found is None:
        return np.zeros((0, 4)), np.zeros(0)
    L = found.reshape(-1, 4).astype(float)
    d = L[:, 2:] - L[:, :2]
    ln = np.hypot(d[:, 0], d[:, 1])
    L, d, ln = L[ln > 60], d[ln > 60], ln[ln > 60]
    if not len(L):
        return L, ln
    n = np.c_[-d[:, 1], d[:, 0]] / ln[:, None]
    soft = _blur(g.astype(np.float32), 1.5)

    def side(offset):
        p = (L[None, :, :2] + np.linspace(.1, .9, 9)[:, None, None] * d
             + offset * n).astype(np.float32)
        return np.median(cv2.remap(soft, p[..., 0], p[..., 1], cv2.INTER_LINEAR), 0)

    a, b, paper = side(5), side(-5), np.percentile(g, 95)
    ok = (np.maximum(a, b) > PAPER_EDGE * paper) & (np.abs(a - b) > PAPER_STEP * paper)
    return L[ok] * k, ln[ok]


def _descend(cost, at, xtol=1e-6, ftol=1e-3, rounds=2000):
    """The minimum near `at`, by Nelder-Mead. Written out, and step for step what scipy
    does, because it was all this used scipy for and the phone page would have to
    download that: 14 MB, two thirds as much again as everything else it needs."""
    at = np.asarray(at, float)
    pts = [at]
    for i in range(len(at)):
        p = at.copy()
        p[i] = p[i] * 1.05 if p[i] else 0.00025
        pts.append(p)
    pts, cs = np.array(pts), np.array([cost(p) for p in pts])
    for _ in range(rounds):
        order = np.argsort(cs)
        pts, cs = pts[order], cs[order]
        if np.abs(pts[1:] - pts[0]).max() <= xtol and np.abs(cs[1:] - cs[0]).max() <= ftol:
            break
        mid = pts[:-1].sum(0) / (len(pts) - 1)

        def along(t):
            p = (1 + t) * mid - t * pts[-1]
            return cost(p), p
        best = across = along(1)
        if across[0] < cs[0]:
            best = min(across, along(2), key=lambda t: t[0])
        elif across[0] >= cs[-2]:
            best = along(0.5) if across[0] < cs[-1] else along(-0.5)
            if best[0] > min(across[0], cs[-1]):
                pts[1:] = pts[0] + 0.5 * (pts[1:] - pts[0])
                cs[1:] = [cost(p) for p in pts[1:]]
                continue
        cs[-1], pts[-1] = best
    return pts[np.argmin(cs)]


def straighten(img: np.ndarray, f35: float = None):
    """The homography that undoes the camera's tilt, as (H, tilt degrees, level).

    Fits a camera *rotation* -- three angles -- so that card edges come out
    horizontal or vertical. Fitting vanishing points and mapping them to infinity
    does the same job with a leftover: nothing then fixes the ratio of height to
    width. A rotation has no such freedom, which keeps prints 54 x 86, at the
    price of needing the focal length. `level` is the length-weighted share of
    edges the fit squares to within a degree; H is None when that is too low, or
    the edges too few, to believe.
    """
    h, w = img.shape[:2]
    f = (f35 or DEFAULT_F35) * np.hypot(h, w) / 43.27      # 43.27 mm: 35 mm film diagonal
    K = np.array([[f, 0, w / 2], [0, f, h / 2], [0, 0, 1.0]])
    Ki = np.linalg.inv(K)
    L, ln = _card_lines(img)
    if len(L) < MIN_LINES:
        return None, 0.0, 0.0
    p = Ki @ np.c_[L[:, :2], np.ones(len(L))].T
    q = Ki @ np.c_[L[:, 2:], np.ones(len(L))].T

    def off_axis(v):
        R = cv2.Rodrigues(np.asarray(v, float))[0]
        a, b = R @ p, R @ q
        a, b = a[:2] / a[2], b[:2] / b[2]
        return (np.degrees(np.arctan2(b[1] - a[1], b[0] - a[0])) + 45) % 90 - 45

    def cost(v, scale):
        # saturating, so a sleeve or a signature stroke costs the same however
        # wrong it is and can't pull the fit
        return float((ln * (1 - np.exp(-(off_axis(v) / scale) ** 2))).sum())

    grid = np.radians(np.arange(-35, 36, 5))
    v = min(((x, y, z) for x in grid for y in grid
             for z in np.radians(np.arange(-12, 13, 4))), key=lambda v: cost(v, 3.0))
    for scale in (3.0, 1.0, 0.5):
        v = _descend(lambda v: cost(v, scale), v)
    R = cv2.Rodrigues(np.asarray(v, float))[0]
    level = float(ln[np.abs(off_axis(v)) < 1].sum() / ln.sum())
    if level < MIN_LEVEL:
        return None, 0.0, level
    return K @ R @ Ki, float(np.degrees(np.arccos(np.clip(R[2, 2], -1, 1)))), level


def _level_canvas(shape, H):
    """H moved onto a canvas that holds the whole result: (the warp, canvas width and height)."""
    h, w = shape[:2]
    if H is None:
        return np.eye(3), (w, h)
    c = cv2.perspectiveTransform(np.float32([[[0, 0], [w, 0], [w, h], [0, h]]]), H)[0]
    lo = c.min(0)
    size = tuple(int(x) for x in np.ceil(c.max(0) - lo))
    return np.array([[1, 0, -lo[0]], [0, 1, -lo[1]], [0, 0, 1]]) @ H, size


def _apply_level(img, H):
    """Warp by H onto that canvas: (image, valid, the warp)."""
    if H is None:
        return img, np.ones(img.shape[:2], bool), np.eye(3)
    H, size = _level_canvas(img.shape, H)
    out = cv2.warpPerspective(img, H, size, flags=cv2.INTER_CUBIC)
    return out, covered(H, img.shape, size[::-1]), H


# ------------------------------------------------------------------- the merge

def _excess(Y, V, tol, ink=None, who=None, px=1):
    """How far each shot sits from the clean view of each spot, in units of the
    tolerance: past 1 it is a reflection. Also returns that clean view.

    Clean is the *darkest* shot, not the median: with three shots, two of them
    glaring at one spot is ordinary, and then the median is glare. But not always
    the darkest. The phone reflects too, as a dark patch where it blocks the room,
    and an embossed border lit from the side is dimmer between its sparkles; in
    both, one shot is wrongly dark while the others agree. So when the next two up
    match each other, they are believed and the dark one is left out. Two streaks
    don't match like that unless both are blown, which BLOWN rules out.

    That vote, and any faint excess, is judged on a blur wider than defocus. Up
    close a sharp shot differs from soft ones exactly as if it were at fault --
    its pen strokes are darker, the paper between them brighter -- and three soft
    shots outvoted the sharp one stroke by stroke. Defocus moves light around
    without adding any, so at REGION scale it vanishes. Only a strong excess is
    taken at face value up close, which is what keeps thin streaks.

    `px` is how many times smaller than the usual copy this one is.
    """
    def odd(size):
        return size // px | 1
    n, h = len(Y), Y.shape[1]
    who = who or range(n)

    def widen(y, v):
        out = (_blur(y * v, REGION / px)
               / np.maximum(_blur(v.astype(np.float32), REGION / px), 1e-3))
        out[~v] = np.inf
        return out
    # Things are dropped as soon as they are done with all through here and merge(). On the
    # phone every worker holds its own, and three of them have to fit.
    wide = np.stack(_each(widen, who, Y, V))
    dark = np.zeros_like(Y)
    voters = V.copy()
    if n > 2:
        order = np.empty(Y.shape, np.uint8)
        gap = np.empty(Y.shape[1:], np.float32)
        agree = np.empty(Y.shape[1:], np.uint8)

        def rank(s):
            order[:, s] = o = np.argsort(wide[:, s], 0)
            first, second, third = np.take_along_axis(wide[:, s], o[:3], 0)
            ok = np.isfinite(third)
            first, second, third = (np.where(ok, r, 0) for r in (first, second, third))
            agree[s] = ok & (second < BLOWN) & (third - second < GLARE_FLOOR + GLARE_TOL * second)
            gap[s] = (second - first) / (GLARE_FLOOR + tol * second)
        _by_rows(rank, h, order, gap, agree)
        # Two streaks that cross in brightness match too, along a thin line
        agree = _open(agree, odd(AGREE_MIN)) > 0
        np.put_along_axis(dark, order[:1].astype(np.intp), np.where(agree, gap, 0)[None], 0)

        # It loses its vote out to the rim of the patch as well. There it falls
        # just short of being too dark, and as the baseline it would turn the
        # clean shots into glare all the way round.
        def unseat(d, v):
            d = d >= 1
            if d.any():
                return v & ~((_dilate(d.astype(np.uint8), odd(AGREE_RIM)) > 0) & agree)
            return v
        voters = np.stack(_each(unseat, who, dark, voters))
        del order, gap, agree

    def darkest(x):
        out = np.empty(x.shape[1:], np.float32)

        def strip(s):
            m = np.where(voters[:, s], x[:, s], np.inf).min(0)
            out[s] = np.where(np.isfinite(m), m, 0)
        _in_strips(strip, h)
        return out

    # Grown by EDGE_SLACK first: a few px off at a card edge and one shot reads dark.
    # At 7 across, one that sat 6 px out of place left desk along a print's border.
    # Closed first of all, because the crack between two prints is wider or narrower
    # from each side: whichever shot saw into it made the rest look lit, and the one
    # that really was, with its crack filled in by glare, won the spot. Not where
    # there is `ink`, which is as thin and dark, and which glare does wash out.
    def grow(y):
        y = _blur(y, 2 / px)
        shut = y if ink is None else np.where(
            ink, y, _close(y, odd(CRACK)))
        return y, _dilate(shut, odd(EDGE_SLACK))
    lo, grown = map(np.stack, zip(*_each(grow, who, Y)))
    base, base_wide = darkest(grown), darkest(wide)
    del grown
    E = np.empty_like(Y)

    def score(s):
        near = np.maximum(lo[:, s] - base[s], 0) / (GLARE_FLOOR + tol * base[s])
        far = (np.maximum(np.where(V[:, s], wide[:, s], 0) - base_wide[s], 0)
               / (GLARE_FLOOR + tol * base_wide[s]))
        bright = np.where(near > STRONG, near, np.minimum(near, far))
        E[:, s] = np.maximum(bright, dark[:, s]) * V[:, s]
    _by_rows(score, h, E)
    return E, base


def _typical(x, V):
    """The median over the shots that cover each spot; 0 where none does."""
    out = np.empty(x.shape[1:], np.float32)

    def strip(s):
        v = V[:, s]
        if x.ndim > v.ndim:
            v = v[..., None]
        got = np.sort(np.where(v, x[:, s], np.inf), 0)
        n = v.sum(0)
        mid = [np.take_along_axis(got, np.broadcast_to(i, got.shape[1:])[None], 0)[0]
               for i in (np.maximum(n - 1, 0) // 2, np.minimum(n // 2, len(got) - 1))]
        out[s] = np.where(n > 0, (mid[0] + mid[1]) / 2, 0)
    _by_rows(strip, x.shape[1], out)
    return out


def _paper_white(typical):
    """What white paper measures around each spot. One figure for the whole frame
    isn't enough: where the light falls off, a print's border dropped below it, and
    with its outline broken the picture inside passed for open desk."""
    top = float(np.percentile(typical, 97))
    s = cv2.resize(typical, None, fx=0.125, fy=0.125, interpolation=cv2.INTER_AREA)
    s = _blur(_dilate(s, int(WHITE_REACH / 4) | 1), WHITE_REACH / 16)
    s = cv2.resize(s, typical.shape[1::-1], interpolation=cv2.INTER_LINEAR)
    return np.clip(s, WHITE_MIN * top, top)


def _detail(lin):
    """Fine-detail energy: focus where there is something to see, glitter on paper."""
    lap = cv2.Laplacian(_blur(cv2.log(cv2.max(_luma(lin), 1e-3)), 1), cv2.CV_32F, ksize=3)
    return cv2.multiply(lap, lap)


def _halo(E):
    """1 at a shot's own large reflections, fading to 0 over `HALO_REACH`.

    A lamp doesn't reflect alone: the phone and hand holding it are beside it, as
    bands too faint to be called glare. Nothing about the band gives it away. It is
    darker than the clean shot, so the clean shot is the one that looks veiled, and
    where the merge crossed from one to the other the band's outline was left on a
    plain backdrop. What does give it away is where it is.
    """
    big = _open((E > HALO_FROM).astype(np.uint8), HALO_MIN)
    if not big.any():
        return np.zeros(E.shape, np.float32)
    return np.clip(1 - cv2.distanceTransform(1 - big, cv2.DIST_L2, 5) / HALO_REACH, 0, 1)


def _desk(pale, colour):
    """1 on the desk, 0 on the prints: whatever paper doesn't enclose, plus any gap
    it does enclose that is the colour of the wood outside. By shape alone a gap
    with prints all round it is a picture, and it was blotched for being one.

    Worked out at half size, as `colour` already is: it is only ever used blurred."""
    full = pale.shape
    pale = shrink(pale.astype(np.uint8), 2, cv2.INTER_NEAREST)
    clear = DESK_CLEAR // 2 | 1
    gap_min = DESK_GAP_MIN // 4
    shut = _close(pale, INK_MARGIN // 2 | 1)
    outer = cv2.findContours(shut, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0]
    big = [c for c in outer if cv2.contourArea(c) > DESK_MIN_PRINT * pale.size]
    prints = cv2.drawContours(np.zeros(pale.shape, np.uint8), big, -1, 1, cv2.FILLED)
    desk = 1 - prints

    # What the wood looks like, from the desk clear of the paper and of any corner
    # no shot covers, less what isn't wood: a floor past the desk's edge, or a few
    # pixels blurred into black, stretch the spread until pictures pass too. Trimming
    # alone can't save a sample that is a third floor, so none is taken far from the
    # prints, which do lie on the desk.
    c = cv2.log(np.maximum(_blur(colour, 3), 1e-4))
    open_desk = desk & (colour.max(-1) > 0)
    near = cv2.distanceTransform(1 - prints, cv2.DIST_L2, 5) < DESK_REACH / 2
    wood = c[near & (_erode(open_desk.astype(np.uint8), clear, borderValue=1) > 0)]
    if len(wood) < gap_min:
        return enlarge(desk.astype(np.float32), 2, full)
    wood = wood[::len(wood) // DESK_SAMPLE + 1]
    keep = np.ones(len(wood), bool)
    for _ in range(DESK_TRIMS):
        mid = np.median(wood[keep], 0)
        spread = np.cov((wood[keep] - mid).T) + 1e-3 * np.eye(3)
        keep = np.einsum("ni,ij,nj->n", wood - mid, np.linalg.inv(spread), wood - mid) < 9
    # allowed only now: any slack while trimming lets the floor stay in the sample
    inv = np.linalg.inv(spread + DESK_SLACK ** 2 * np.eye(3))
    like = np.empty(pale.shape, bool)

    def strip(s):
        d = c[s] - mid
        like[s] = ((d @ inv) * d).sum(-1) < DESK_SIGMA ** 2
    _in_strips(strip, len(like))
    hole = prints & (1 - shut)
    core = _erode(hole, clear) > 0
    n, label = cv2.connectedComponents(hole)
    size = np.bincount(label[core], minlength=n)
    match = np.bincount(label[core & like], minlength=n)
    gap = (size > gap_min) & (match > DESK_ALIKE * size)
    gap[0] = False
    return enlarge(np.maximum(desk, gap[label]).astype(np.float32), 2, full)


def _even_weights(E, V, desk, who):
    """Weights for the desk, which has to look even rather than be reflection-free.

    Wood carries a broad sheen that differs from shot to shot. Choosing the best
    shot of each spot, as on the prints, stitched those together with an outline
    round every patch, and the desk came out blotched as if it were wet though no
    shot had a mark on it. So the choice here varies over `DESK_SMOOTH`, and a shot
    fades out well before its own edge. Returns (weights, where there are any).
    """
    under = _blur(desk, DESK_SMOOTH) + 1e-3

    def weigh(e, v):
        sheen = _blur(np.minimum(e, GLARE_CAP) * desk, DESK_SMOOTH) / under
        inside = np.ones(v.shape, np.float32) if v.all() else np.clip(
            cv2.distanceTransform(v.astype(np.uint8), cv2.DIST_L2, 5) / (2 * DESK_SMOOTH), 0, 1)
        return np.exp(-DESK_COST * sheen) * inside * inside * (3 - 2 * inside)
    wt = _each(weigh, who, E, V)
    wt = np.stack(wt)
    total = wt.sum(0)
    return wt / np.maximum(total, 1e-9), (total > 1e-6).astype(np.float32)


def _parallax(ref_y, y, clean):
    """A dense, smooth flow from the reference to this shot, from glare-free
    pixels only.

    Under a reflection there is nothing to measure, so the flow is carried in
    from the sides, at ever wider scales until something is in reach. Letting it
    fall to zero there instead put waves in the straight edge of a print's
    picture wherever a streak crossed it.
    """
    fl = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM).calc(
        to_srgb8(ref_y), to_srgb8(y), None)
    # The wide margin is for blown streaks only. Around every faint veil it cost
    # the edges of dark pictures their only evidence, and one bulged by 2 px.
    blown = np.maximum(ref_y, y) > BLOWN
    m = cv2.erode(clean.astype(np.float32), np.ones((9, 9)))
    m *= cv2.erode((~blown).astype(np.float32), np.ones((FLOW_MARGIN, FLOW_MARGIN)))
    m *= np.hypot(fl[..., 0], fl[..., 1]) < FLOW_MAX
    if not m.any():
        return np.zeros_like(fl)
    # No scale here is finer than FLOW_SMOOTH, so nor is the grid it is worked out on
    seen, moved = shrink(m, 3), shrink(fl * m[..., None], 3)
    out = np.tile(np.float32([np.median(fl[::3, ::3, c][m[::3, ::3] > 0]) for c in (0, 1)]),
                  (*seen.shape, 1))
    for sigma in (FLOW_SMOOTH * 8, FLOW_SMOOTH * 4, FLOW_SMOOTH * 2, FLOW_SMOOTH):
        # each finer scale is pulled toward the coarser by its lack of evidence
        den = _blur(seen, sigma / 3)[..., None]
        out = (_blur(moved, sigma / 3) + 0.1 * out) / (den + 0.1)
    return enlarge(out, 3, m.shape)


def _shift(where: tuple, flow, k: int, shape: tuple) -> tuple:
    """A shot's map into its photo, moved by the flow over a copy `k` times smaller. Moving the
    map and not the picture means the photo is still resampled only once."""
    x, y = map_nodes(*shape)
    f = sample_at(flow, x, y, 1 / k, 1 / k)
    x, y = x + f[..., 0] * k, y + f[..., 1] * k
    pad = MAP_PAD * COARSE             # the first node is this far outside the frame
    return tuple(sample_at(m, x + pad, y + pad, 1 / COARSE, 1 / COARSE) for m in where)


def _lighting(ref_y, y, both):
    """The slow drift in illumination between two shots, as a gain field for the
    second: a cubic surface in log ratio, fitted so that outliers don't count.

    It has to be stiff. Matching locally (an 80 px blur) was tried and took a
    whole print's worth of sheen for lighting, evened it out, and left the glare
    test nothing to see -- the pebbled border then won on sharpness although the
    other three shots were clean there. Falloff and the phone's own shadow span
    the desk; sheen spans a print.
    """
    a, b = (shrink(_blur(v, 6), 8) for v in (ref_y, y))
    m = shrink(both.astype(np.float32), 8) > 0.99
    # card edges carry the misalignment, near-black carries nothing but noise
    m &= (a > 0.004) & (b > 0.004)

    hh, ww = a.shape
    gy, gx = np.mgrid[0:hh, 0:ww].astype(np.float32)
    gx, gy = gx / max(ww - 1, 1) - 0.5, gy / max(hh - 1, 1) - 0.5
    A = basis = np.stack([gx ** (p - q) * gy ** q
                          for p in range(LIGHT_ORDER + 1) for q in range(p + 1)], -1)
    if m.sum() < 10 * A.shape[-1]:
        return np.ones_like(y)
    # a cubic surface needs a sample, not every pixel
    A, r = A[m][::3], np.log(a[m] / b[m])[::3]
    c = np.zeros(A.shape[1], np.float32)
    c[0] = np.median(r)
    for _ in range(15):
        wt = np.exp(-0.5 * ((r - A @ c) / LIGHT_SCATTER) ** 2) + 1e-6
        # the ridge keeps the surface from diving where a shot has no coverage
        c = np.linalg.solve((A * wt[:, None]).T @ A + 1e-5 * wt.sum() * np.eye(len(c)),
                            (A * wt[:, None]).T @ r).astype(np.float32)
    lo, hi = np.percentile(A @ c, (0, 100))
    return enlarge(np.exp(np.clip(basis @ c, lo, hi)).astype(np.float32), 8, y.shape)


def _inner(valid: np.ndarray) -> np.ndarray:
    """A little in from a shot's edge, where the last pixels are part blank."""
    return cv2.erode(valid.astype(np.uint8), np.ones((15, 15)), borderValue=0) > 0


def _biggest_rect(ok: np.ndarray):
    """Largest all-True axis-aligned rectangle, (x0, y0, x1, y1). Straightening
    leaves slanted blank corners; this is what's left once they're cut off."""
    best, area = (0, 0, ok.shape[1], ok.shape[0]), 0
    run = np.zeros(ok.shape[1] + 1, int)
    for y, row in enumerate(ok):
        run[:-1] = np.where(row, run[:-1] + 1, 0)
        stack = []
        for x, r in enumerate(run):
            start = x
            while stack and stack[-1][1] >= r:
                start, tall = stack.pop()
                if tall * (x - start) > area:
                    area, best = tall * (x - start), (start, y - tall + 1, x, y + 1)
            stack.append((start, r))
    return best


def merge(shots: list, names: list = None, f35s: list = None, ref: int = None,
          level: bool = True, tell=lambda step: None):
    """Merge shots of one layout. Returns (uint8 BGR, reports, stats).

    `tell` is called with a few words as each step starts. The phone page shows them,
    since a merge there is minutes of nothing otherwise.

    `stats` says what the merge could not vouch for: `one_shot`, the share of the
    output only one shot covers, where a reflection has nothing to be compared
    with; and `stuck`, the share blown out in every shot that covers it.

    In a TEAM, each worker needs only its own shots and passes None for the rest, and the
    first one alone gets the answer.
    """
    names = names or [f"shot {i}" for i in range(len(shots))]
    f35s = f35s or [None] * len(shots)
    shots = list(shots)                # let go of as each is done with
    reports = [ShotReport(name=n) for n in names]

    tell("finding the prints")
    everyone = range(len(shots))
    shapes = _each(np.shape, everyone, shots)
    features = _each(lambda s: find_features(s, MATCH_SIZE), everyone, shots)
    fits = _each(straighten, everyone, shots, f35s)
    for r, (H, r.tilt, r.level) in zip(reports, fits):
        r.straightened = H is not None
    if ref is None:
        tilts = [r.tilt if r.straightened else np.inf for r in reports]
        low = min(tilts)
        ref = 0 if np.isinf(low) else next(i for i, t in enumerate(tilts)
                                           if t <= low + REF_TIE)
    reports[ref].reference = True
    tell("lining the shots up")
    others = [i for i in everyone if i != ref]
    upright = fits[ref][0] if level else None
    at, desc = features[ref]
    if len(at):
        at = cv2.perspectiveTransform(at[:, None], _level_canvas(shapes[ref], upright)[0])[:, 0]
    # Asked before the reference is levelled, so that in a TEAM neither waits for the other
    matched = dict(zip(others, _mine(lambda i: _homography((at, desc), features[i]),
                                     others, others)))
    ref_img, ref_valid, _ = _each(lambda s: _apply_level(s, upright), [ref], [shots[ref]])[0]
    target = Reference(ref_img, ref_valid, (at, desc))
    target.tone                        # worked out before the threads all ask for it
    maps = {ref: None}

    def line_up(i):
        _, _, maps[i], rep = register(target, shots[i], names[i], features=features[i],
                                      frame=False, matched=matched[i])
        return rep
    for i, rep in zip(others, _each(line_up, others, others)):
        reports[i].align, reports[i].failed = rep, rep.failed

    # The shots in use, reference first: `idx` has their numbers, and everything below is
    # in that order. Each is held as 8-bit pixels, the table that makes them linear and the
    # map to resample them through; linear frames would be four times the size.
    idx = [ref] + [i for i in others if not reports[i].failed]
    n = len(idx)
    tables = [linear_table(reports[i].align.gains if i != ref else (1, 1, 1)) for i in idx]
    H, W = ref_img.shape[:2]
    k = _scale((H, W))
    frames, valids, C = [None] * n, [None] * n, [None] * n
    frames[0], valids[0] = ref_img, ref_valid
    del ref_img, target.bgr

    def small(p):
        """A frame's copy for deciding on: colour, which its worker keeps, brightness
        and coverage."""
        C[p] = shrink_linear(frames[p], tables[p], k)
        return _luma(C[p]), shrink(valids[p].astype(np.uint8), k, cv2.INTER_NEAREST) > 0

    def glance(p):
        # Not resampled in full yet. The flow is about to move it.
        if not p:
            return small(0)
        c, v = look_through(shots[idx[p]], maps[idx[p]], k, (H, W))
        return _luma(c * tables[p][0, 255]), _inner(v)
    Y, V = map(np.stack, zip(*_each(glance, idx, range(n))))
    h, w = Y.shape[1:]

    # --- parallax between stacked prints
    tell("matching the prints' heights")
    # Half size will do: this only says where not to trust the flow
    E, _ = _excess(np.stack([shrink(y, 2) for y in Y]),
                   np.stack([shrink(v.astype(np.uint8), 2, cv2.INTER_NEAREST) > 0 for v in V]),
                   GLARE_TOL_ROUGH, who=idx, px=2)
    lit = [enlarge(e, 2, (h, w)) >= 1 for e in E]

    def settle(p):
        if not p:
            return Y[0], V[0]
        i = idx[p]
        flow = _parallax(Y[0], Y[p], V[0] & V[p] & ~lit[0] & ~lit[p])
        frames[p], valid = resample(shots[i], _shift(maps.pop(i), flow, k, (H, W)), (H, W))
        shots[i] = None
        valids[p] = _inner(valid)
        return small(p)
    Y, V = map(np.stack, zip(*_each(settle, idx, range(n))))
    del lit, E, features, matched, target

    # --- even out the lighting, shot by shot, so what is left above the darkest
    # is reflection. Moving the phone moves its shadow and the falloff: up to 20%
    # on bare paper, which hides sheen and shows as patches where shots meet.
    light = np.stack(_each(lambda p: _lighting(Y[0], Y[p], V[0] & V[p]) if p
                           else np.ones_like(Y[0]), idx, range(n)))
    Y *= light

    tell("finding the reflections")
    # Pen strokes are thin enough to blur into the paper in what follows, and then
    # the sharp shot's handwriting is what gets punished. Ink has a colour (or is
    # black) in whichever shot shows it best; glitter is as white as paper.
    def find_ink(c, y, v):
        c = _blur(c, 1)
        few = np.s_[::3, ::3]            # enough to know the paper's colour by
        cs, ys, vs = c[few], y[few], v[few]
        bright = vs & (ys > 0.8 * np.percentile(ys[vs], 97)) if vs.any() else vs
        if bright.any():
            c = c * np.float32(1 / np.maximum(np.median(cs[bright], 0), 1e-4))
        r, g, b = cv2.split(c)
        top = cv2.max(cv2.max(r, g), b)
        tint = top - cv2.min(cv2.min(r, g), b) > INK_CHROMA * top
        return v & (tint | (top < 0.4)), v & tint & (top >= 0.4)
    ink, coloured = (np.any(m, 0) for m in zip(*_each(find_ink, idx, C, Y, V)))
    E, base = _excess(Y, V, GLARE_TOL, _dilate(coloured.astype(np.uint8), 5) > 0, idx)

    # --- did anything move? Asked last, because before the flow parallax looks
    # exactly like a nudged print. Glare can't be masked out here: a print that
    # moved differs from itself as much as a streak does, and would be masked with
    # it. But a streak correlates with nothing, so it upsets a tile or two at
    # most (3 on the real shots) where a print takes a whole patch of them.
    def nudged(p):
        if not p:
            return 0
        d, ok, _ = _tile_shifts(*(to_srgb(y).astype(np.float32) for y in (Y[0], Y[p])), 20,
                                V[0] & V[p])
        off = ok & (np.hypot(d[..., 0], d[..., 1]) > MOVE_TOL)
        size = cv2.connectedComponentsWithStats(off.astype(np.uint8))[2][1:, cv2.CC_STAT_AREA]
        return int(size[size >= MOVE_TILES].sum())
    for i, moved in zip(idx, _each(nudged, idx, range(n))):
        reports[i].moved = moved

    tell("choosing the clean view of each spot")
    # --- choose: least reflection first, best focus among those
    # On bare paper the focus rule runs backwards. The border is embossed, and lit
    # at a low angle it glitters without getting much brighter on average, so the
    # test above lets it by and the focus test would then pick it for its detail.
    # Paper has none: whichever shot is smoothest there is the clean one.
    # Paper is judged on the typical shot: a glittering border can be *darker* than
    # a clean one between its sparkles, so the darkest view alone doesn't look
    # like paper there. It still has to be half-way so, or a black jacket glaring
    # in two shots of three would pass.
    typical = _typical(Y, V)
    white = _paper_white(typical)
    pale = (_blur(typical, 2) > BARE * white) & (base > BARE / 2 * white)
    paper = _erode((pale & ~ink).astype(np.float32), INK_MARGIN)
    bare = _blur(paper, GLITTER_SIGMA)
    # The border with its handwriting filled back in: captions want the sharp shot
    border = np.maximum(bare, _blur(_close(pale.astype(np.float32), INK_MARGIN), 3))
    # Handwriting is left out of `paper`, so glitter over a caption went uncounted.
    # But a sparkle is brighter than the paper round it and ink never is.
    written = _close(pale.astype(np.uint8), INK_MARGIN)
    written = _erode(written, 9).astype(np.float32)
    blank = (pale & ~ink).astype(np.float32)
    under, over_written = _blur(blank, SPARKLE_LEVEL) + 1e-3, _blur(written, GLITTER_SIGMA) + 1e-2

    def detail(i):
        y = Y[i]
        glare = _dilate(np.minimum(E[i], GLARE_CAP), GLARE_GROW)
        clean = (glare < 1) & V[i]
        level = _blur(y * blank, SPARKLE_LEVEL) / under
        over = np.maximum(y / np.maximum(level, 0.05) - SPARKLE_FROM, 0) * written
        sparkle = _blur(over, GLITTER_SIGMA) / over_written * written
        # at full size -- defocus does not survive the shrink -- and over clean
        # pixels only, or the hard rim of a streak counts as detail
        lap = shrink_linear(frames[i], tables[i], k, _detail, DETAIL_REACH)
        glitter = np.log(_blur(lap * paper, GLITTER_SIGMA) / (bare + 1e-3) + GLITTER_FLOOR)
        c = clean.astype(np.float32) * (1 - paper)
        focus = np.log((_blur(lap * c, FOCUS_SIGMA) + 1e-7) / (_blur(c, FOCUS_SIGMA) + 1e-3))
        return (sparkle, focus, glitter,
                HALO_COST * (1 - border) * _halo(E[i]) + GLARE_COST * _blur(glare, 5))
    top, (sparkle, focus, glitter, lit) = _each_rows(detail, idx, h, range(n))
    wt = np.empty(Y.shape, np.float32)

    def choose(s):
        here = slice(s.start - top, s.stop - top)
        v, f, g = V[:, s], focus[:, here], glitter[:, here]
        g = g - np.where(v.any(0), np.where(v, g, np.inf).min(0), 0)
        g[~v] = 0
        score = (np.maximum(FOCUS_WEIGHT * (f - f.max(0)), -FOCUS_CAP)
                 - np.minimum(GLITTER_COST * bare[s] * g + SPARKLE_COST * sparkle[:, here], GLITTER_CAP)
                 - lit[:, here])
        score[~v] = -1e6
        x = np.exp(score - score.max(0))
        wt[:, s] = x / x.sum(0)
    _by_rows(choose, h, wt)
    del sparkle, focus, glitter, lit, border, bare, paper, under
    del over_written, written, blank, typical, base, Y
    # half size: it is only ever looked at blurred
    colour = _typical(
        np.stack(_each(lambda c, g: shrink(c * g[..., None], 2), idx, C, light)),
        np.stack([shrink(v.astype(np.uint8), 2, cv2.INTER_NEAREST) > 0 for v in V]))
    desk = _blur(_desk(pale, colour), 2)
    even, some = _even_weights(E, V, desk, idx)
    wt += desk * some * (even - wt)
    E = E > 1
    del C, desk, even, some, colour, pale, ink, coloured

    tell("putting it together")
    # Every shot is needed at every spot now, so workers swap rows of them for rows
    blocks, own = _blocks(H), TEAM.rank if TEAM else 0
    rows = blocks[own]
    if TEAM:
        got = TEAM.swap([[(frames[p][b], valids[p][b]) if frames[p] is not None else None
                          for p in range(n)] for b in blocks])
        frames, valids = zip(*[got[i % TEAM.size][p] for p, i in enumerate(idx)])
        del got
    tall = rows.stop - rows.start
    out = np.empty((tall, W, 3), np.uint8)
    seen, stuck = np.empty((tall, W), bool), np.empty((tall, W), bool)

    def blend(s):
        total, acc, bad = 0, 0, True
        full = slice(s.start + rows.start, s.stop + rows.start)
        for p in range(n):
            lin, v = cv2.LUT(frames[p][s], tables[p]), valids[p][s]
            a = enlarge_rows(wt[p], k, full, W) * v
            total = total + a
            acc = acc + (a * enlarge_rows(light[p], k, full, W))[..., None] * lin
            # judged before the lighting match, on the shot's own terms
            bad = bad & (~v | (_luma(lin) / _gain(reports[idx[p]]) > 0.97))
        seen[s], stuck[s] = total > 1e-6, bad
        out[s] = srgb8(acc / np.maximum(total, 1e-6)[..., None])
    _in_strips(blend, tall)
    if TEAM:
        got = TEAM.swap([(out, seen, stuck)] + [None] * (TEAM.size - 1))
        if own:
            return None
        out, seen, stuck = map(np.concatenate, zip(*got))

    sk = min(1.0, 400 / max(H, W))
    cover = cv2.resize(seen.astype(np.float32), None, fx=sk, fy=sk, interpolation=cv2.INTER_AREA)
    x0, y0, x1, y1 = (int(round(c / sk)) for c in _biggest_rect(cover > 0.999))
    crop = np.s_[y0:min(y1, H), x0:min(x1, W)]
    small_crop = np.s_[y0 // k:y1 // k, x0 // k:x1 // k]
    for i, r in enumerate(idx):
        v = V[i][small_crop]
        reports[r].glare = float(E[i][small_crop][v].mean()) if v.any() else 0.0
        reports[r].share = float(wt[i][small_crop].mean())
    stats = dict(one_shot=float((V[(slice(None),) + small_crop].sum(0) < 2).mean()),
                 stuck=float((stuck & seen)[crop].mean()))
    return out[crop].copy(), reports, stats


def _gain(rep: ShotReport) -> float:
    return float(np.mean(rep.align.gains)) if rep.align else 1.0


# ------------------------------------------------------------------------ CLI

def describe(r: ShotReport) -> str:
    tilt = f"tilt={r.tilt:4.1f}°" if r.straightened else "tilt=   ? "
    if r.failed:
        return f"{r.name:<34} {tilt}  SKIPPED: {r.failed}"
    how = ("reference" if r.reference
           else f"{r.align.inliers}/{r.align.matches} inliers")
    return (f"{r.name:<34} {tilt}  {how:<18}  glare={r.glare:5.1%}  share={r.share:4.0%}"
            + (f"  MOVED: {r.moved} regions" if r.moved else ""))


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", help="shots of the same layout, in any order")
    ap.add_argument("-o", "--out", help="output file (required unless --check)")
    ap.add_argument("--check", action="store_true", help="report, write nothing")
    ap.add_argument("--ref", help="which of the files sets the framing (default: the "
                                  "one nearest straight-on)")
    ap.add_argument("--no-level", action="store_true",
                    help="keep the reference's own perspective")
    ap.add_argument("--quality", type=int, default=96, help="JPEG quality")
    args = ap.parse_args()

    # A merge kept beside its shots is caught by the next `*.jpg`, and would win:
    # it is the straightest and has no glare, old mistakes included.
    old = [f for f in args.files if ".merge." in os.path.basename(f).lower()]
    if old:
        print(f"leaving out {', '.join(map(os.path.basename, old))}: already a merge",
              file=sys.stderr)
        args.files = [f for f in args.files if f not in old]
    if len(args.files) < 2:
        print("need at least two shots to merge", file=sys.stderr)
        return 2
    if not args.out and not args.check:
        print("give -o OUT, or --check to report without writing", file=sys.stderr)
        return 2
    if args.ref and args.ref not in args.files:
        print(f"--ref {args.ref} is not one of the files given", file=sys.stderr)
        return 2
    # All checked before the work, not after it: see focusmerge.
    if args.out:
        ext = os.path.splitext(args.out)[1].lower()
        if ext not in WRITABLE:
            print(f"can't write '{ext or args.out}' -- use one of: "
                  f"{', '.join(sorted(WRITABLE))}", file=sys.stderr)
            return 2
        if os.path.realpath(args.out) in map(os.path.realpath, args.files):
            print(f"{args.out} is one of the shots; source photos are never "
                  f"overwritten", file=sys.stderr)
            return 2

    shots = []
    for path in args.files:
        img = cv2.imread(path)
        if img is None:
            print(f"can't read {path}", file=sys.stderr)
            return 1
        shots.append(img)
    names = [os.path.basename(p) for p in args.files]
    f35s = [focal_35mm(p) for p in args.files]

    out, reports, stats = merge(shots, names, f35s, level=not args.no_level,
                                ref=args.files.index(args.ref) if args.ref else None)
    for r in reports:
        print(describe(r))
    sys.stdout.flush()

    ref = next(i for i, r in enumerate(reports) if r.reference)
    used = [r for r in reports if not r.failed]
    if len(used) < 2:
        print("\nNothing lined up with the reference; there is nothing to merge.",
              file=sys.stderr)
        return 1
    if not args.no_level:
        if not reports[ref].straightened:
            print("\nCouldn't find enough card edges to straighten by, so the "
                  "perspective is as shot.", file=sys.stderr)
        elif f35s[ref] is None:
            print(f"\nNo focal length in {names[ref]}; assumed {DEFAULT_F35:.0f} mm. "
                  f"Edges will be square, but proportions may be slightly off.",
                  file=sys.stderr)
    if any(r.moved for r in used):
        print("\nSomething still doesn't line up between shots -- a print that was "
              "nudged? Check for ghosting, or drop the offending shot.", file=sys.stderr)
    if stats["stuck"] > 0.0005:
        print(f"\n{stats['stuck']:.2%} of the frame is blown out in every shot that "
              f"covers it; there was no clean view to take. Another angle would fix "
              f"it.", file=sys.stderr)
    if stats["one_shot"] > 0.02:
        print(f"\n{stats['one_shot']:.0%} of the frame is in only one shot, so a "
              f"reflection there can't be told apart.", file=sys.stderr)

    size = f"{out.shape[1]}x{out.shape[0]}"
    if args.check:
        print(f"\n--check: {size} merge not written")
        return 0
    if not cv2.imwrite(args.out, out, [cv2.IMWRITE_JPEG_QUALITY, args.quality]):
        print(f"couldn't write {args.out}", file=sys.stderr)
        return 1
    _copy_exif(args.files[ref], args.out, out.shape[1], out.shape[0])
    print(f"\n-> {args.out}  ({size}, framing and EXIF from {names[ref]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
