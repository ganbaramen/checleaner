#!/usr/bin/env python3
"""Tests for `glaremerge.html`, the phone page that runs tools/glaremerge.py.

The merge itself is tests/test_glaremerge.py's business: the page runs that same file.
These cover what is the page's own: that the tool still loads and gives the desktop's
answer on the older OpenCV it finds there, what the page says, what it saves, and what it
does when a phone is short of memory.

Needs Playwright, and to have been online once (tools/webglare.py keeps the 9 MB it
downloads). Skips cleanly without either.

    python3 tests/test_webglare.py     # standalone
    pytest tests/test_webglare.py      # or under pytest
"""
import functools
import os
import re
import subprocess
import sys
import tempfile
import urllib.error

import cv2
import numpy as np
import piexif

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tests"))

from tools import glaremerge as gm
from tools import webglare
from _harness import skip, run_tests
from test_glaremerge import F35, _scene, _shoot, _three_glaring, _tilt

TAKEN = b"2026:12:26 20:50:06"

# How many workers the page uses goes by the device. Every test is on the same one
ROOMY = """for (const [k, v] of [["hardwareConcurrency", 8], ["deviceMemory", 8]])
  Object.defineProperty(navigator, k, { get: () => v });"""


def _open(errs, before=""):
    if webglare.sync_playwright is None:
        skip("Playwright not installed")
    return webglare.open_page(errs, before)


def _save(folder, shots, names=None):
    exif = piexif.dump({"0th": {piexif.ImageIFD.Orientation: 1}, "Exif": {
        piexif.ExifIFD.FocalLengthIn35mmFilm: int(F35),
        piexif.ExifIFD.DateTimeOriginal: TAKEN}})
    paths = [os.path.join(folder, n) for n in names or [f"{i}.MP.jpg" for i in range(len(shots))]]
    for p, s in zip(paths, shots):
        cv2.imwrite(p, s, [cv2.IMWRITE_JPEG_QUALITY, 96])
        piexif.insert(exif, p)
    return paths


def _merge(shots, plan=0):
    """(what the page ended up with, the paths' pixels as the desktop reads them)"""
    errs = []
    with tempfile.TemporaryDirectory() as d:
        paths = _save(d, shots)
        try:
            webglare_ready()
        except (urllib.error.URLError, OSError):
            skip("offline, and what the page runs on isn't downloaded yet")
        with _open(errs, ROOMY + f"localStorage.setItem('glaremerge-plan', {plan});") as page:
            out = webglare.merge_on(page, paths)
        assert not errs, errs
        return out, [cv2.imread(p) for p in paths]


@functools.lru_cache(None)
def webglare_ready():
    """Raise if the page's downloads are neither kept nor reachable."""
    if not list(webglare.CACHE.glob("v*/full/numpy*.whl")):
        import urllib.request
        ask = urllib.request.Request(webglare.CDN + "v314.0.8/full/pyodide.mjs",
                                     headers={"User-Agent": "curl/8"})
        urllib.request.urlopen(ask, timeout=10).close()


def test_the_page_gives_the_desktops_answer_and_keeps_the_date():
    shots = _three_glaring()[0]
    out, read = _merge(shots)
    assert out["jpeg"], out["status"]
    want, reports, _ = gm.merge(read, f35s=[F35] * len(read))
    ref = next(i for i, r in enumerate(reports) if r.reference)
    assert out["res"]["ref"] == ref
    # tilts, because they come out twice as big or half when the focal length is lost
    tilts = [[r["tilt"] for r in out["res"]["reports"]], [r.tilt for r in reports]]
    assert np.allclose(*tilts, atol=0.5), tilts
    got = cv2.imdecode(np.frombuffer(out["jpeg"], np.uint8), 1)
    h, w = (min(a, b) for a, b in zip(got.shape, want.shape[:2]))
    assert abs(got.shape[0] - want.shape[0]) < 8 and abs(got.shape[1] - want.shape[1]) < 8
    d = cv2.absdiff(cv2.blur(got[:h, :w], (15, 15)), cv2.blur(want[:h, :w], (15, 15)))
    assert d.mean() < 1.5 and np.percentile(d, 99.9) < 12, (d.mean(), np.percentile(d, 99.9))
    # saved under the convention the command line leaves out of a later merge
    assert out["name"] == f"{ref}.MERGE.jpg"
    exif = piexif.load(out["jpeg"])
    assert exif["Exif"][piexif.ExifIFD.DateTimeOriginal] == TAKEN


def test_three_workers_make_the_same_photo_as_one():
    """They share the steps out between them, and a row left out or a shot's turn missed
    shows only there. Three shots of one size on three workers would hide some of it."""
    shots = _three_glaring()[0]
    for some in (shots[:2], shots + [shots[1]]):
        alone, team = (_merge(some, plan)[0] for plan in (2, 0))
        assert alone["res"]["reports"] == team["res"]["reports"]
        assert alone["res"]["stats"] == team["res"]["stats"]
        assert alone["jpeg"] and alone["jpeg"] == team["jpeg"], "not the same photo"


def test_the_page_says_when_a_print_was_nudged():
    s = _scene()
    out, _ = _merge([_shoot(s), _shoot(_scene(moved=((1, 2), (22, 14))), _tilt(s.shape, 4, 0))])
    assert any("nudged" in f for f in out["flags"]), out["flags"]


def test_the_page_offers_nothing_when_nothing_lines_up():
    out, _ = _merge([_shoot(_scene()), _shoot(_scene(seed=99))])
    assert "Nothing lined up" in out["status"], out["status"]
    assert out["jpeg"] is None


# Stands in for the page's workers, to answer at once and in ways real ones rarely do.
# `asked` is how many of them were given how many megapixels, merge by merge.
FAKE = ROOMY + """
  window.asked = [];
  window.fetch = async () => new Response("");
  window.Worker = class {
    postMessage(m) {
      if (m.python) { this.size = m.ports.length; this.rank = m.rank; return; }
      if (this.rank) return;
      asked.push([this.size, m.mpx]);
      setTimeout(() => this.onmessage({ data: (%s)(m, this.size) }));
    }
    terminate() {}
  };
"""


def test_the_page_tries_again_smaller_when_memory_runs_out():
    reply = """m => m.mpx > 30 ? { error: "MemoryError: Unable to allocate 47 MiB" } : { res: {
        ref: 0, scale: 0.7, focal: 48, stats: { stuck: 0, one_shot: 0 }, size: [9, 9],
        reports: m.files.map((f, i) => ({ name: f.name, share: 0.5, glare: 0, moved: 0,
          failed: "", reference: !i, straightened: true })) }, jpeg: new Uint8Array(4) }"""
    errs = []
    with tempfile.TemporaryDirectory() as d, _open(errs, FAKE % reply) as page:
        paths = _save(d, [np.zeros((40, 40, 3), np.uint8)] * 2)
        out = webglare.merge_on(page, paths)
        assert out["status"].startswith("Done"), out["status"]
        assert page.evaluate("asked") == [[3, 52], [2, 52], [1, 52], [1, 26]]
        assert any("scaled to 70%" in f for f in out["flags"]), out["flags"]
        assert page.evaluate("localStorage.getItem('glaremerge-under-way')") is None


def test_the_page_learns_from_being_closed_by_the_phone():
    errs = []
    before = FAKE % "m => ({ error: 'enough' })" + """
      if (!localStorage.getItem('glaremerge-plan')) localStorage.setItem('glaremerge-under-way', 0);"""
    with tempfile.TemporaryDirectory() as d, _open(errs, before) as page:
        assert "ran out of memory" in page.inner_text("#status")
        webglare.merge_on(page, _save(d, [np.zeros((40, 40, 3), np.uint8)] * 2))
        assert page.evaluate("asked") == [[2, 52]]


def test_a_small_phone_is_not_given_three_workers():
    for cores, memory, first in ((8, 8, [3, 52]), (8, 4, [2, 52]), (2, 8, [1, 52])):
        errs = []
        before = (FAKE % "m => ({ error: 'enough' })").replace(
            '"hardwareConcurrency", 8', f'"hardwareConcurrency", {cores}').replace(
            '"deviceMemory", 8', f'"deviceMemory", {memory}')
        with tempfile.TemporaryDirectory() as d, _open(errs, before) as page:
            webglare.merge_on(page, _save(d, [np.zeros((40, 40, 3), np.uint8)] * 2))
            assert page.evaluate("asked") == [first]


def test_the_page_leaves_out_an_earlier_merge():
    errs = []
    with tempfile.TemporaryDirectory() as d, _open(errs, FAKE % "m => ({})") as page:
        paths = _save(d, [np.zeros((40, 40, 3), np.uint8)] * 2, ["a.jpg", "a.MERGE.jpg"])
        assert "at least two" in webglare.merge_on(page, paths)["status"]
        assert page.evaluate("asked") == []


def test_what_is_published_has_everything_the_pages_ask_for():
    """The site is put together by the workflow, which nothing here runs, and one file
    missing from it stops the whole app updating: the service worker installs all or none."""
    def read(name):
        with open(os.path.join(REPO, name)) as fh:
            return fh.read()
    sw, page = read("web/sw.js"), read("glaremerge.html")
    step = read(".github/workflows/pages.yml").split("run: |\n")[1].split("      - uses")[0]
    with tempfile.TemporaryDirectory() as d:
        for name in os.listdir(REPO):
            if name in ("web", "tools") or name.endswith((".html", ".py")):
                os.symlink(os.path.join(REPO, name), os.path.join(d, name))
        subprocess.run(["bash", "-e", "-c", step], cwd=d, check=True)
        shell = re.findall(r'"\./([^"]*)"', sw.split("const SHELL")[1].split("];")[0])
        asked = re.findall(r'"([^"]*\.(?:py|whl))"', page.split("const OPENCV")[1].split("const RUNTIME")[0])
        assert len(asked) == 5 and set(asked) <= set(shell), (asked, shell)
        missing = [f for f in shell if f and not os.path.isfile(os.path.join(d, "_site", f))]
        assert not missing, missing
    where = r'const PYODIDE = "(.*)";'
    assert re.search(where, sw)[1] == re.search(where, page)[1], "kept one version, runs another"


if __name__ == "__main__":
    # each real merge keeps three cores busy
    sys.exit(run_tests(globals(), jobs=3))
