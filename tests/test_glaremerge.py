#!/usr/bin/env python3
"""Regression tests for tools/glaremerge.py, which merges several shots of one
unmoved layout into one that is straight-on and free of reflections.

    python3 tests/test_glaremerge.py      # standalone: PASS/FAIL/SKIP, nonzero on fail
    pytest tests/                          # also works; skips register natively

The scene is test_focusmerge's drawn deskful of cards, photographed here by a
tilted camera with streaks of light laid on top. Drawing it is what makes the
clean picture known, so "the reflection is gone" can be measured against it.
Several of these pin a rule that looked fine until a real photo broke it; the
story of each is in docs/HISTORY.md, 2026-12-25.
"""
import os
import sys
import glob
import functools
import subprocess
import tempfile

import numpy as np
import cv2

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tests"))

from checleaner import to_linear, to_srgb
from tools import glaremerge as gm
from tools.focusmerge import Reference, linear_table, to_srgb8
from _harness import skip, run_tests
from test_focusmerge import _cards, CARD_W, CARD_H, GAP

F35 = 48.0


@functools.lru_cache(None)
def _scene(moved=None, seed=4):
    pad = 120
    return cv2.copyMakeBorder(_cards(np.random.default_rng(seed), moved), pad, pad, pad, pad,
                              cv2.BORDER_REFLECT)


def _tilt(shape, pitch=0.0, yaw=0.0, roll=0.0):
    """The homography a camera rotated by these degrees sees the scene through."""
    h, w = shape[:2]
    f = F35 * np.hypot(h, w) / 43.27
    K = np.array([[f, 0, w / 2], [0, f, h / 2], [0, 0, 1.0]])
    R = cv2.Rodrigues(np.radians([pitch, yaw, roll]))[0]
    return K @ R @ np.linalg.inv(K)


def _shoot(scene, H=None, streaks=(), dark=(), gain=1.0):
    """Photograph the scene. `streaks` and `dark` are (x, y, rx, ry, strength)
    ellipses in *scene* coordinates: added light, and light held back."""
    lin = cv2.LUT(scene, linear_table()) * np.float32(gain)
    for spots, sign in ((streaks, 1), (dark, -1)):
        for x, y, rx, ry, s in spots:
            m = np.zeros(scene.shape[:2], np.float32)
            cv2.ellipse(m, (x, y), (rx, ry), 20, 0, 360, 1.0, -1)
            m = cv2.GaussianBlur(m, (0, 0), 2)[..., None]
            lin = lin + s * m if sign > 0 else lin * (1 - s * m)
    img = to_srgb8(lin)
    return img if H is None else cv2.warpPerspective(
        img, H, img.shape[1::-1], flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)


def _card(r, c):
    """Centre of a card's picture, in scene coordinates."""
    return (120 + GAP + c * (CARD_W + GAP) + CARD_W // 2,
            120 + GAP + r * (CARD_H + GAP) + int(CARD_H * 0.38))


_LANDED = []


def _onto(scene, img):
    """gm.align(scene, img), remembering the last few: finding points to match is most
    of the work here, and the same scene and merge are asked about again and again."""
    for a, b, landed in _LANDED:
        if a is scene and b is img:
            return landed
    ref = next((r for a, r in _SCENES if a is scene), None)
    if ref is None:
        ref = Reference(scene)
        _SCENES.append((scene, ref))
    landed = gm.align(ref, img, "", refine=False)
    _LANDED.append((scene, img, landed))
    del _LANDED[:-4], _SCENES[:-2]
    return landed


_SCENES = []


def _error(out, scene, x, y, half=45):
    """Mean error of `out` against the clean scene around a scene point, after
    registering the two -- a crop and a sub-pixel level are not errors."""
    lin, valid, rep = _onto(scene, out)
    assert not rep.failed, rep.failed
    a = cv2.GaussianBlur(to_srgb(np.clip(lin, 0, 1)), (0, 0), 3)
    b = cv2.GaussianBlur(scene.astype(np.float32), (0, 0), 3)
    sl = np.s_[y - half:y + half, x - half:x + half]
    assert valid[sl].all(), "the spot being checked was cropped away"
    return float(np.abs(a[sl] - b[sl]).mean())


# ---------------------------------------------------------------- straightening

def test_a_known_tilt_is_recovered_and_cards_keep_their_shape():
    s = _scene()
    for pitch, yaw in ((12, 0), (0, -14), (-9, 8)):
        T = _tilt(s.shape, pitch, yaw, 1.0)
        H, tilt, level = gm.straighten(_shoot(s, T), F35)
        assert H is not None and level > 0.8, (pitch, yaw, level)
        true = np.degrees(np.arccos(np.cos(np.radians(pitch)) * np.cos(np.radians(yaw))))
        assert abs(tilt - true) < 1.0, f"tilt {tilt:.1f}, camera was at {true:.1f}"
        x, y = _card(0, 0)[0] - CARD_W // 2, 120 + GAP
        for dx, dy in ((0, 0), (4 * (CARD_W + GAP), 2 * (CARD_H + GAP))):
            c = np.float32([[[x + dx, y + dy], [x + dx + CARD_W, y + dy],
                             [x + dx + CARD_W, y + dy + CARD_H], [x + dx, y + dy + CARD_H]]])
            q = cv2.perspectiveTransform(c, H @ T)[0]
            top, side = q[1] - q[0], q[3] - q[0]
            assert abs(np.degrees(np.arctan2(top[1], top[0]))) < 0.3
            assert abs(np.degrees(np.arctan2(side[0], side[1]))) < 0.3
            ratio = np.hypot(*side) / np.hypot(*top) / (CARD_H / CARD_W)
            assert abs(ratio - 1) < 0.015, f"card stretched by {ratio:.3f}"


def test_a_frame_with_no_cards_is_left_alone():
    grain = np.random.default_rng(1).normal(60, 6, (900, 1200, 3)).clip(0, 255).astype(np.uint8)
    H, _, _ = gm.straighten(grain, F35)
    assert H is None


# ------------------------------------------------------------- the reference

@functools.lru_cache(None)
def _three_glaring():
    """Three shots: two of them glare on the *same* spot, at different strengths,
    which is what set2 does and what a median can't survive."""
    s = _scene()
    x, y = _card(1, 2)
    x2, y2 = _card(0, 0)
    shots = [_shoot(s, _tilt(s.shape, 10, 0), [(x, y, 90, 40, 0.9)]),
             _shoot(s, None, [(x, y, 70, 60, 0.35), (x2, y2, 80, 40, 0.9)]),
             cv2.rotate(_shoot(s, _tilt(s.shape, 0, 8), [(*_card(2, 4), 80, 40, 0.9)], gain=0.9),
                        cv2.ROTATE_180)]
    return shots, gm.merge(shots, f35s=[F35] * 3)


def test_the_straightest_shot_is_the_reference():
    _, (_, reports, _) = _three_glaring()
    assert [r.reference for r in reports] == [False, True, False]


@functools.lru_cache(None)
def _two_glaring_alike():
    """All but equally straight, and blown out in the same place."""
    s = _scene()
    spot = [(*_card(1, 2), 70, 50, 3.0)]
    return gm.merge([_shoot(s, _tilt(s.shape, 0.8, 0), spot), _shoot(s, None, spot)], f35s=[F35] * 2)


def test_near_ties_go_to_the_first_shot_given():
    _, reports, _ = _two_glaring_alike()
    assert reports[0].tilt > reports[1].tilt, "the second has to be the straighter one"
    assert reports[0].reference


# ------------------------------------------------------------------ reflections

def test_glare_goes_even_where_two_shots_of_three_have_it():
    s = _scene()
    shots, (out, reports, stats) = _three_glaring()
    assert not any(r.failed for r in reports)
    for spot in (_card(1, 2), _card(0, 0), _card(2, 4)):
        e = _error(out, s, *spot)
        assert e < 8, f"{e:.1f}/255 off the clean picture at {spot}"
    # and the fixture does put something there to remove
    assert _error(shots[1], s, *_card(1, 2)) > 25
    assert stats["stuck"] < 0.0005


def test_the_phones_own_dark_reflection_is_not_taken_for_the_clean_view():
    s = _scene()
    x, y = _card(1, 1)
    shots = [_shoot(s), _shoot(s, _tilt(s.shape, 7, 0), dark=[(x, y, 60, 60, 0.5)]),
             _shoot(s, _tilt(s.shape, 0, 7)), _shoot(s, _tilt(s.shape, -7, 0))]
    out, _, _ = gm.merge(shots, f35s=[F35] * 4)
    e = _error(out, s, x, y)
    assert e < 6, f"{e:.1f}/255: the dark patch came through"


def test_handwriting_comes_from_the_shot_that_has_it_sharp():
    """Strokes are the only detail on a border, and two different rules took that
    for a fault: the glitter rule, and the vote of three soft shots against one."""
    s = _scene().copy()
    rng = np.random.default_rng(3)
    spots = [(_card(r, c)[0], 120 + GAP + r * (CARD_H + GAP) + int(CARD_H * 0.86))
             for r in range(3) for c in range(4)]       # the sharp shot leans away from the fifth
    for x, y in spots:
        # sparse and thin, so that out of focus they all but melt into the paper
        for dx in (-60, 0, 60):
            a = np.int32([x + dx, y - 10])
            cv2.line(s, a.tolist(), (a + rng.integers((-9, 14), (10, 22))).tolist(),
                     (200, 160, 30), 3, cv2.LINE_AA)
    soft = cv2.GaussianBlur(s, (0, 0), 4)
    shots = [_shoot(soft), _shoot(soft, _tilt(s.shape, 6, 0)), _shoot(s, _tilt(s.shape, 0, 6)),
             _shoot(soft, _tilt(s.shape, -6, 0))]
    out, _, _ = gm.merge(shots, f35s=[F35] * 4)

    def detail(img):
        lin, _, rep = _onto(s, img)
        g = to_srgb(np.clip(lin, 0, 1)).astype(np.float32).mean(-1)
        lap = cv2.Laplacian(cv2.GaussianBlur(g, (0, 0), 1.5), cv2.CV_32F, ksize=3)
        return np.array([lap[y - 25:y + 25, x - 90:x + 90].std() for x, y in spots])
    r = detail(out) / detail(shots[2])
    assert r.min() > 0.75, f"captions keep {r.min():.0%} of the sharp shot's detail at worst"


def test_glitter_over_handwriting_loses_to_a_clean_shot():
    """The border's emboss sparkles between the strokes, where no paper is bare
    enough for the glitter rule to look. The glittering shot is the sharp one.

    Faint glitter: at 0.5 it is bright enough to lose at almost any price, and a caption
    in 20261226_set2 was left speckled by a rule this test passed."""
    # paper at the brightness it is photographed at, so a sparkle has room above it
    s = to_srgb(to_linear(_scene()) * 0.6).round().astype(np.uint8)
    x, y = _card(1, 2)[0] - CARD_W // 2, 120 + GAP + CARD_H + GAP + int(CARD_H * 0.78)
    w, h = CARD_W, int(CARD_H * 0.17)
    for i in range(12, w - 14, 16):
        cv2.line(s, (x + i, y + 6), (x + i + 8, y + h - 6), (200, 160, 40), 3, cv2.LINE_AA)
    lit = to_linear(s).astype(np.float32)
    gy, gx = np.mgrid[0:h, 0:w]
    spark = 0.2 * ((gx % 9 < 3) & (gy % 9 < 3)).astype(np.float32)
    lit[y:y + h, x:x + w] += cv2.GaussianBlur(spark, (0, 0), 0.7)[..., None]
    lit = to_srgb(np.clip(lit, 0, 1)).round().astype(np.uint8)
    soft = cv2.GaussianBlur(s, (0, 0), 1.2)
    out, _, _ = gm.merge([lit, soft, _shoot(soft, _tilt(s.shape, 5, 0))], f35s=[F35] * 3)
    lin, _, rep = _onto(s, out)
    assert not rep.failed
    got = to_srgb(np.clip(lin, 0, 1)).astype(np.float32)[y + 8:y + h - 8, x + 14:x + w - 14].mean(-1)
    was = lit[y + 8:y + h - 8, x + 14:x + w - 14].astype(np.float32).mean(-1)
    clean = s[y + 8:y + h - 8, x + 14:x + w - 14].astype(np.float32).mean(-1)
    top = lambda a: np.percentile(a, 97) - np.percentile(clean, 97)
    assert top(got) < 0.25 * top(was), f"{top(got):.1f} levels of sparkle left of {top(was):.1f}"


def test_a_shot_is_trusted_less_beside_its_own_reflection():
    """The phone reflects next to the lamp, as a band darker than the clean shot
    but too faint to be glare, and the shot that has it is the sharper one."""
    s = _scene().copy()
    x, y = _card(1, 2)
    cv2.rectangle(s, (x - 64, y - 78), (x + 64, y + 78), (96, 84, 62), -1)      # plain backdrop
    lamp, band = (x + 45, y, 28, 70, 0.9), (x - 25, y, 14, 60, 0.13)
    shots = [_shoot(s, None, [lamp], [band]),
             _shoot(cv2.GaussianBlur(s, (0, 0), 0.4), _tilt(s.shape, 6, 0))]
    out, _, _ = gm.merge(shots, f35s=[F35] * 2)
    lin, _, rep = _onto(s, out)
    v = to_srgb(np.clip(lin, 0, 1)).astype(np.float32).mean(-1)
    step = abs(v[y - 25:y + 25, x - 30:x - 20].mean() - v[y - 25:y + 25, x - 58:x - 48].mean())
    assert step < 2, f"the band's outline is there, {step:.1f} levels deep"


def test_the_desk_is_not_left_blotched():
    """Each shot has its own broad sheen on the wood and no edge anywhere in it, so
    any edge on the merged desk is one the merge drew."""
    cards, pad = _cards(np.random.default_rng(4)), 260
    s = cv2.copyMakeBorder(cards, pad, pad, pad, pad, cv2.BORDER_CONSTANT,
                           value=cards[2, 2].tolist())
    h, w = s.shape[:2]
    gy, gx = np.mgrid[0:h, 0:w].astype(np.float32)
    shots = []
    for i, T in enumerate((None, _tilt(s.shape, 5, 0), _tilt(s.shape, 0, 5))):
        sheen = sum(0.05 * np.exp(-((gx - w * x) ** 2 + (gy - h * y) ** 2) / (2 * 170 ** 2))
                    for x, y in (((0.1 + 0.3 * i) % 1, 0.06), ((0.9 - 0.35 * i) % 1, 0.95)))
        lin = to_linear(s).astype(np.float32) + sheen[..., None].astype(np.float32)
        img = to_srgb(np.clip(lin, 0, 1)).round().astype(np.uint8)
        shots.append(img if T is None else cv2.warpPerspective(
            img, T, (w, h), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE))
    out, _, _ = gm.merge(shots, f35s=[F35] * 3)

    def steepest(img):
        lin, valid, _ = _onto(s, img)
        g = cv2.GaussianBlur(to_srgb(np.clip(lin, 0, 1)).astype(np.float32).mean(-1), (0, 0), 6)
        slope = np.hypot(cv2.Sobel(g, cv2.CV_32F, 1, 0) / 8, cv2.Sobel(g, cv2.CV_32F, 0, 1) / 8)
        desk = np.zeros((h, w), bool)
        desk[70:pad - 40, 70:-70] = desk[40 - pad:-70, 70:-70] = True
        return np.percentile(slope[desk & (cv2.erode(valid.astype(np.uint8), np.ones((41, 41))) > 0)], 99.5)
    worst = max(map(steepest, shots))
    assert steepest(out) < 1.3 * worst, f"{steepest(out):.2f} levels/px; the shots reach {worst:.2f}"


def test_wood_enclosed_by_prints_is_desk_and_a_dark_picture_is_not():
    """Set1 has a gap in the middle with prints on every side. Its outline is a
    picture's, so the colour of the wood has to tell the two apart."""
    rng = np.random.default_rng(2)
    wood, backdrop = np.float32([0.012, 0.018, 0.035]), np.float32([0.035, 0.03, 0.025])
    scene = np.empty((700, 900, 3), np.float32)
    scene[:] = wood
    scene[150:550, 150:750] = 0.7
    gap, picture, jacket = np.s_[200:500, 190:340], np.s_[200:500, 380:530], np.s_[200:500, 570:710]
    scene[gap] = wood * 1.15
    scene[picture] = backdrop
    scene[jacket] = wood * 0.3              # black cloth in the same warm light
    grain = cv2.GaussianBlur(rng.normal(0, 1, scene.shape[:2]).astype(np.float32), (0, 0), 6)
    scene *= np.exp(0.3 * grain / grain.std())[..., None]
    scene[:, -80:] *= (backdrop / wood) ** 2        # past the edge of the desk
    scene[:60, :300] = scene[-60:, :300] = 0        # corners no shot covers
    desk = gm._desk(scene.mean(-1) > 0.3, scene[::2, ::2])
    assert desk[:100].all() and not desk[160:190, 160:740].any()
    assert desk[gap][20:-20, 20:-20].all(), "the gap was taken for a picture"
    assert not desk[picture].any() and not desk[jacket].any(), "a picture was taken for desk"


def test_a_wide_floor_does_not_teach_it_that_black_is_wood():
    """20261226_set1 has black floor down one side. So much of the "wood" was
    floor that trimming could not get rid of it, and pictures with a black backdrop
    were blended as desk, which let a blown streak through as a grey patch."""
    rng = np.random.default_rng(3)
    wood, floor = np.float32([0.02, 0.028, 0.04]), np.float32([0.004, 0.005, 0.009])
    scene = np.empty((700, 1850, 3), np.float32)
    scene[:] = wood
    scene[:, :1000] = floor
    scene[150:550, 1150:1750] = 0.7
    gap, picture = np.s_[200:500, 1200:1380], np.s_[200:500, 1500:1680]
    scene[gap], scene[picture] = wood * 1.1, np.float32([0.009, 0.011, 0.014])
    grain = cv2.GaussianBlur(rng.normal(0, 1, scene.shape[:2]).astype(np.float32), (0, 0), 6)
    scene *= np.exp(0.3 * grain / grain.std())[..., None]
    # things lie about on a floor, in every dark shade
    mess = np.dstack([cv2.GaussianBlur(rng.normal(0, 1, (700, 1000)).astype(np.float32), (0, 0), 25)
                      for _ in range(3)])
    scene[:, :1000] *= np.exp(0.9 * mess / mess.std())
    desk = gm._desk(scene.mean(-1) > 0.3, scene[::2, ::2])
    assert desk[gap][20:-20, 20:-20].all(), "the gap was taken for a picture"
    assert not desk[picture].any(), "a black backdrop was taken for desk"


def test_an_edge_a_little_out_of_place_does_not_win_by_being_dark():
    """The prints' edges never line up exactly. Where one shot has desk and the others
    paper, it is the darkest and they look lit, and a strip of desk was left along the
    border of a print in 20261226_set2."""
    desk_to = lambda x: np.where(np.arange(300) < x, 0.03, 0.6).astype(np.float32)[None].repeat(300, 0)
    for off in (3, 5):
        E, _ = gm._excess(*_stack(desk_to(100), desk_to(100 + off)), gm.GLARE_TOL, np.zeros((300, 300), bool))
        assert E[0].max() < 1, f"{off} px out, the shot with paper there scored {E[0].max():.1f}"
    # but not so far that a streak beside the print is excused
    lit = desk_to(100)
    lit[100:200, 60:90] = 0.6
    E, _ = gm._excess(*_stack(lit, desk_to(100)), gm.GLARE_TOL, np.zeros((300, 300), bool))
    assert E[0, 150, 75] > 1


def _stack(*frames):
    Y = np.stack([np.float32(f) for f in frames])
    return Y, np.ones(Y.shape, bool)


def test_excess_believes_two_that_agree_over_one_that_is_dark():
    flat = np.full((200, 200), 0.4, np.float32)
    dim, streak, blown = flat.copy(), flat.copy(), flat.copy()
    dim[60:140, 60:140], streak[60:140, 60:140], blown[60:140, 60:140] = 0.2, 0.7, 1.0
    E, base = gm._excess(*_stack(flat, flat * 1.02, dim), gm.GLARE_TOL)
    assert E[2, 100, 100] > 1 > E[0, 100, 100] and abs(base[100, 100] - 0.4) < 0.02
    # two streaks that differ, or that match only by both clipping: still glare
    for other in (streak, blown):
        E, base = gm._excess(*_stack(flat, blown, other), gm.GLARE_TOL)
        assert E[1, 100, 100] > 1 and E[2, 100, 100] > 1 > E[0, 100, 100]


def test_a_crack_seen_from_one_side_does_not_make_the_other_shots_glare():
    paper = np.full((300, 300), 0.6, np.float32)
    into = paper.copy()
    into[146:154] = 0.05
    E, _ = gm._excess(*_stack(into, into, paper), gm.GLARE_TOL, np.zeros((300, 300), bool))
    assert E[2].max() < 1, f"the shot that can't see in scored {E[2].max():.1f}"
    # A pen stroke is as thin and dark, and there the bright shot has lost it
    ink = np.zeros((300, 300), bool)
    ink[140:160] = True
    E, _ = gm._excess(*_stack(into, into, paper), gm.GLARE_TOL, ink)
    assert E[2, 150].min() > 1, "a washed-out stroke was forgiven as a crack"


def test_a_print_in_dim_light_keeps_its_outline():
    """The 25 December shots fall off toward the top. One white for the whole frame
    lost the border there, and the picture inside was blended as if it were wood."""
    scene = np.full((900, 700), 0.04, np.float32)
    for y in (60, 480):
        scene[y:y + 360, 150:550] = 0.65
        scene[y + 40:y + 280, 180:520] = 0.02
    scene *= np.linspace(0.35, 1, 900, dtype=np.float32)[:, None]
    pale = scene > gm.BARE * gm._paper_white(scene)
    assert not pale[:, :130].any() and not pale[:, 570:].any(), "wood was taken for paper"
    desk = gm._desk(pale, (np.dstack([scene] * 3) * np.float32([0.5, 0.8, 1.7]))[::2, ::2])
    assert not desk[110:330, 200:500].any(), "the picture in the dim corner was taken for desk"


def test_the_rim_of_a_dark_patch_does_not_turn_the_clean_shots_into_glare():
    flat = np.full((300, 300), 0.6, np.float32)
    dim = np.ones_like(flat)
    dim[120:180, 60:240] = 0.55
    dim = flat * cv2.GaussianBlur(dim, (0, 0), 8)
    E, _ = gm._excess(*_stack(flat, dim, flat, flat), gm.GLARE_TOL)
    assert E[1].max() > 1
    assert E[[0, 2, 3]].max() < 0.5, f"clean shots marked {E[[0, 2, 3]].max():.1f}"


def test_a_patch_of_sheen_is_not_evened_out_as_lighting():
    rng = np.random.default_rng(0)
    ref = cv2.GaussianBlur(rng.uniform(0.2, 0.7, (800, 1000)).astype(np.float32), (0, 0), 3)
    gx = np.linspace(-0.15, 0.15, 1000, dtype=np.float32)
    y = ref * np.exp(gx)[None]                    # falloff across the desk
    y[200:600, 300:750] *= 1.3                    # sheen over a big print
    g = gm._lighting(ref, y, np.ones(ref.shape, bool)) * np.exp(gx)[None]
    assert abs(g[100, 100] - 1) < 0.02 and abs(g[700, 900] - 1) < 0.02
    assert abs(g[400, 525] - 1) < 0.06, "the sheen was divided out"


def test_no_other_preference_can_outvote_a_reflection():
    assert gm.GLARE_COST * gm.GLARE_CAP > gm.FOCUS_CAP + max(gm.GLITTER_CAP, gm.HALO_COST)


def test_flow_is_carried_under_a_reflection_not_dropped():
    s = to_linear(_scene())[..., 1].astype(np.float32)[200:900, 200:1100]
    shifted = cv2.warpAffine(s, np.float32([[1, 0, 3], [0, 1, 0]]), s.shape[::-1],
                             borderMode=cv2.BORDER_REPLICATE)
    clean = np.ones(s.shape, bool)
    clean[200:450, 300:650] = False
    shifted[~clean] = 1.0
    f = gm._parallax(s, shifted, clean)
    off = np.hypot(f[210:440, 310:640, 0] - 3, f[210:440, 310:640, 1]).max()
    assert off < 2, f"up to {off:.2f} px out under the streak"


def test_glare_in_every_shot_is_owned_up_to():
    _, _, stats = _two_glaring_alike()
    assert stats["stuck"] > 0.001, stats


# ---------------------------------------------------------------- what's refused

def test_a_nudged_print_is_reported_and_a_still_desk_is_not():
    s = _scene()
    assert not any(r.moved for r in _three_glaring()[1][1])
    nudged = _scene(moved=((1, 2), (22, 14)))
    _, reports, _ = gm.merge([_shoot(s), _shoot(nudged, _tilt(s.shape, 5, 0))], f35s=[F35] * 2)
    assert reports[1].moved, "a print moved 26 px and nothing was said"


def test_a_different_layout_is_left_out():
    s, other = _scene(), _scene(seed=99)
    _, reports, _ = gm.merge([_shoot(s), _shoot(other), _shoot(s, _tilt(s.shape, 5, 0))],
                             f35s=[F35] * 3)
    assert reports[1].failed and not reports[2].failed


def test_a_view_no_camera_could_have_is_refused():
    from tools.focusmerge import _plausible
    shape = (3000, 4000)
    turned = np.array([[0, -1, 3000], [1, 0, 0], [0, 0, 1.0]])      # a quarter turn
    for H in (np.eye(3), -np.eye(3), _tilt(shape, 25, -15, 8), turned, np.diag([2, 2, 1.0])):
        assert _plausible(H, shape, shape), H
    folded = np.array([[1, 0, 0], [0, 1, 0], [-4e-4, 0, 1.0]])      # horizon in the frame
    for H in (np.diag([-1, 1, 1.0]), folded, np.diag([5, 5, 1.0]), np.diag([1, 0.05, 1.0])):
        assert not _plausible(H, shape, shape), H


def test_a_disc_made_of_boxes_is_the_same_disc():
    rng = np.random.default_rng(0)
    x = cv2.GaussianBlur(rng.random((200, 240), np.float32), (0, 0), 2)
    for k in (5, 9, 11, 15, 21, 25, 41, 51, 61):
        disc = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
        for y in (x, (x > 0.52).astype(np.uint8)):
            assert np.array_equal(gm._dilate(y, k), cv2.dilate(y, disc)), k
            assert np.array_equal(gm._erode(y, k), cv2.erode(y, disc)), k
            assert np.array_equal(gm._erode(y, k, borderValue=1),
                                  cv2.erode(y, disc, borderValue=1)), k
            assert np.array_equal(gm._close(y, k), cv2.morphologyEx(y, cv2.MORPH_CLOSE, disc)), k
            assert np.array_equal(gm._open(y, k), cv2.morphologyEx(y, cv2.MORPH_OPEN, disc)), k


def test_descend_takes_the_steps_scipy_does():
    from scipy.optimize import minimize
    rng = np.random.default_rng(0)
    for i in range(20):
        A, b = rng.normal(size=(40, 3)), rng.normal(size=40)
        start = rng.normal(size=3) * (i % 3 > 0)       # some from exactly zero

        def cost(v):
            return float((1 - np.exp(-(A @ np.asarray(v) - b) ** 2)).sum())
        want = minimize(cost, start, method="Nelder-Mead",
                        options=dict(xatol=1e-6, fatol=1e-3, maxiter=2000)).x
        assert np.allclose(gm._descend(cost, start), want, atol=1e-9)


def test_biggest_rect():
    ok = np.zeros((20, 30), bool)
    ok[3:17, 5:25] = True
    ok[0:20, 10:12] = True
    assert gm._biggest_rect(ok) == (5, 3, 25, 17)
    assert gm._biggest_rect(np.ones((4, 6), bool)) == (0, 0, 6, 4)


# -------------------------------------------------------------------------- CLI

def _cli(*args):
    return subprocess.run([sys.executable, os.path.join(REPO, "tools", "glaremerge.py"), *args],
                          capture_output=True, text=True)


def test_cli_never_overwrites_a_shot_and_checks_the_output_first():
    with tempfile.TemporaryDirectory() as d:
        a, b = os.path.join(d, "a.jpg"), os.path.join(d, "b.jpg")
        for p in (a, b):
            cv2.imwrite(p, np.zeros((40, 40, 3), np.uint8))
        before = open(a, "rb").read()
        r = _cli(a, b, "-o", a)
        assert r.returncode == 2 and "never" in r.stderr, r.stderr
        assert open(a, "rb").read() == before
        r = _cli(a, b, "-o", os.path.join(d, "out.jpy"))
        assert r.returncode == 2 and ".jpy" in r.stderr


def test_cli_leaves_out_an_earlier_merge():
    with tempfile.TemporaryDirectory() as d:
        a, m = os.path.join(d, "a.jpg"), os.path.join(d, "a.MERGE.jpg")
        for p in (a, m):
            cv2.imwrite(p, np.zeros((40, 40, 3), np.uint8))
        r = _cli(a, m, "--check")
        assert r.returncode == 2 and "already a merge" in r.stderr, r.stderr


def test_cli_writes_a_file():
    s = _scene()
    with tempfile.TemporaryDirectory() as d:
        a, b, out = (os.path.join(d, n) for n in ("a.jpg", "b.jpg", "out.jpg"))
        cv2.imwrite(a, _shoot(s))
        cv2.imwrite(b, _shoot(s, _tilt(s.shape, 5, 0)))
        r = _cli(a, b, "-o", out)
        assert r.returncode == 0, r.stderr
        assert "No focal length" in r.stderr
        assert cv2.imread(out) is not None


# ------------------------------------------------------------------ real photos

# (reference, shots): two shoots of one evening's prints. set2 is the one where
# two shots of three glare on the same print.
REAL = [("041320313", ("041310624", "041320313", "041326039", "041348188")),
        ("041628200", ("041628200", "041640414", "041652891"))]


def _real(stamps):
    found = [glob.glob(os.path.join(REPO, "chekis", "main", "**", f"PXL_*_{t}*.jpg"),
                       recursive=True) for t in stamps]
    found = [[p for p in f if "MERGE" not in p and "balanced" not in p and "review" not in p]
             for f in found]
    if not all(found):
        skip("the real shots aren't here")
    return [f[0] for f in found]


def _check_real(ref, stamps):
    paths = _real(stamps)
    out, reports, stats = gm.merge([cv2.imread(p) for p in paths], list(stamps),
                                   [gm.focal_35mm(p) for p in paths])
    assert [r.name for r in reports if r.reference] == [ref]
    assert not any(r.failed or r.moved for r in reports), reports
    assert all(r.level > 0.8 for r in reports)
    assert stats["stuck"] < 0.0005
    # every one of these shots has a streak clipped to pure white; paper is not
    blown = (cv2.GaussianBlur(cv2.cvtColor(out, cv2.COLOR_BGR2GRAY), (0, 0), 4) > 250).mean()
    assert blown < 1e-4, f"{blown:.3%} of the merge is still blown out"


def test_real_set_one():
    _check_real(*REAL[0])


def test_real_set_two():
    _check_real(*REAL[1])


if __name__ == "__main__":
    sys.exit(run_tests(globals(), shared=[("_three_glaring",), ("_two_glaring_alike",)], jobs=3))
