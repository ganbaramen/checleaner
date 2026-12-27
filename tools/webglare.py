#!/usr/bin/env python3
"""Drive `glaremerge.html` headlessly: the phone page that runs tools/glaremerge.py.

    python3 tools/webglare.py <shot*>.jpg
    python3 tools/webglare.py <shot*>.jpg --save merged.jpg
    python3 tools/webglare.py <shot*>.jpg --desktop     # and how far off the desktop it is

The page runs the same Python, so there are no thresholds here to calibrate and no
sweep to compare. What can differ is what is under it: an older OpenCV, workers
for threads, 4 GB of memory at the most in each. `--desktop` runs the tool here too and measures the gap.

The page needs http, so it is always driven from an assembled copy of the site. What it
downloads (9 MB, OpenCV being in web/) is kept in ~/.cache/checleaner, and fetched only once.

Needs Playwright (`pip install playwright && playwright install chromium`).
"""
import argparse
import base64
import contextlib
import os
import pathlib
import sys
import time
import urllib.request

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools.webdetect import sync_playwright, NEEDS_PLAYWRIGHT, hosted_site
from tools import glaremerge

CDN = "https://cdn.jsdelivr.net/pyodide/"
CACHE = pathlib.Path.home() / ".cache" / "checleaner"

# The page is finished when the picker works again, however it went
DONE = "() => !document.getElementById('pick').disabled"

READ = """async () => {
  const out = { status: document.getElementById('status').textContent, res: lastMerge,
                flags: Array.from(document.querySelectorAll('#flags .flag'), e => e.textContent),
                name: resultName, jpeg: null };
  if (result) out.jpeg = await new Promise(ok => {
    const r = new FileReader();
    r.onload = () => ok(r.result.split(',')[1]);
    r.readAsDataURL(result);
  });
  return out;
}"""


def _from_cache(route):
    """Answer a request to the CDN from disk, fetching it the first time."""
    kept = CACHE / route.request.url[len(CDN):]
    if not kept.exists():
        kept.parent.mkdir(parents=True, exist_ok=True)
        part = kept.with_name(f"{kept.name}.{os.getpid()}")
        # named, because the CDN turns Python's own user agent away
        ask = urllib.request.Request(route.request.url, headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(ask, timeout=60) as r:
            part.write_bytes(r.read())
        part.replace(kept)            # whole or not at all, with several tests at once
    kind = {".mjs": "text/javascript", ".wasm": "application/wasm",
            ".json": "application/json"}.get(kept.suffix, "application/octet-stream")
    route.fulfill(body=kept.read_bytes(), headers={
        "content-type": kind, "access-control-allow-origin": "*"})


@contextlib.contextmanager
def open_page(errs: list, before: str = ""):
    """The page in a browser, ready for files. `before` is script to run ahead of its own."""
    if sync_playwright is None:
        raise RuntimeError(NEEDS_PLAYWRIGHT)
    with sync_playwright() as p, hosted_site() as url:
        browser = p.chromium.launch()
        # a service worker's requests would go round the cache
        context = browser.new_context(service_workers="block")
        context.route(CDN + "**", _from_cache)
        page = context.new_page()
        page.on("pageerror", lambda e: errs.append(str(e)))
        page.on("console",
                lambda m: errs.append("console: " + m.text) if m.type == "error" else None)
        if before:
            page.add_init_script(before)
        page.goto(url.replace("index.html", "glaremerge.html"))
        yield page
        browser.close()


def merge_on(page, files, timeout=600_000) -> dict:
    """Pick `files` on an open page and wait: READ's answer, its `jpeg` as bytes."""
    page.set_input_files("#pick", [str(pathlib.Path(f).resolve()) for f in files])
    page.wait_for_function(DONE, timeout=timeout)
    out = page.evaluate(READ)
    out["jpeg"] = base64.b64decode(out["jpeg"]) if out["jpeg"] else None
    return out


def gap(a, b) -> str:
    """How far apart two merges are, in levels of 255."""
    if a.shape != b.shape:
        print(f"sizes differ: {a.shape[1]}x{a.shape[0]} and {b.shape[1]}x{b.shape[0]}")
        b = cv2.resize(b, a.shape[1::-1], interpolation=cv2.INTER_AREA)
    d = np.abs(a.astype(np.float32) - b).mean(-1)
    soft = cv2.blur(cv2.absdiff(cv2.blur(a, (41, 41)), cv2.blur(b, (41, 41))), (9, 9)).max(-1)
    return (f"mean {d.mean():.2f}, brightness {b.mean() - a.mean():+.2f}, "
            f"over 10 levels in {(soft > 10).mean():.2%} of it once blurred")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", help="shots of one layout, merged together")
    ap.add_argument("--save", metavar="FILE", help="write the merged photo here")
    ap.add_argument("--desktop", action="store_true", help="merge here too, and compare")
    args = ap.parse_args()
    if sync_playwright is None:
        sys.exit(NEEDS_PLAYWRIGHT)

    errs, files = [], sorted(args.files, key=os.path.basename)
    start = time.time()
    with open_page(errs) as page:
        out = merge_on(page, files)
    print(f"{out['status']}  ({time.time() - start:.0f}s)")
    for r in (out["res"] or {}).get("reports", []):
        print(f"  {r['name']:<34} tilt={r['tilt']:4.1f}  glare={r['glare']:5.1%}  "
              f"share={r['share']:4.0%}  moved={r['moved']}  {r['failed']}"
              + ("  reference" if r["reference"] else ""))
    for line in out["flags"] + [f"PAGE ERROR: {e}" for e in errs]:
        print("  " + line)
    if out["jpeg"] and args.save:
        pathlib.Path(args.save).write_bytes(out["jpeg"])
    if out["jpeg"] and args.desktop:
        here = glaremerge.merge([cv2.imread(f) for f in files],
                                f35s=[glaremerge.focal_35mm(f) for f in files])[0]
        print("  against the desktop: "
              + gap(here, cv2.imdecode(np.frombuffer(out["jpeg"], np.uint8), 1)))
    return 0 if out["jpeg"] and not errs else 1


if __name__ == "__main__":
    sys.exit(main())
