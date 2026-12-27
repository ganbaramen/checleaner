# The pipeline

Five stages: **measure → balance → detect → crop → orient**. Each one below gives
the method, the constants, and — where it matters — the approach that was tried
first and why it failed. The failures are the useful part; several are non-obvious
and cost hours.

---

## 1. Measure

Three anchors, taken from a copy of the frame downscaled to 1100 px on the long edge.

**White — the print's paper border.** Pixels that are *bright and smooth*: above the
80th percentile of luminance, below the 25th percentile of local standard deviation
(9×9 window), and unclipped (max channel < 250). Take the per-channel median.

The smoothness test is doing real work. Plain "brightest pixels" grabs white
clothing inside the photo, which is bright but busy; flat paper border is the only
large smooth bright region. The unclipped test matters because a blown highlight
otherwise drags the estimate down and under-corrects.

**Confined to the paper.** The mask is then intersected with the detector's own
blob mask (`paper_mask()`), falling back to the frame-wide reading if that leaves
fewer than 800 pixels or detection found nothing.

This matters because "brightest smooth region" only means "the paper border" as
long as the *background is darker than the border* — which is a property of the
walnut desk, not of the pipeline. Shoot the same prints on a pale table and the
table becomes the white reference: the whole photo then gets balanced so the
furniture is 238.8, and the prints go wherever that leaves them.

The confinement is free on everything already processed. Measured over all 140
photos in the library it produced an **identical** white on 137 of them and moved
the correction's gain by 0.000% at the median, 0.000% at p90 — the walnut simply
never competes. The three it changes are the backs batch, dark cards on a pale
desk, where the frame reads white as (137, 161, 187) against the paper's neutral
(145, 140, 132): a 116% gain error that pushes every print warm.

The limit is the detector, not the anchor. The paper mask is itself
`bright AND near-neutral`, so a genuinely white background could segment *as*
paper and buy nothing. It held on every pale surface in the library — a grey
table stayed out of the mask — but a white tablecloth is the case that would
break it.

**Ported to `checleaner.html`.** `detectPrint()` now returns a `paper` mask and
runs *before* the colour pass — both work on the same uncorrected analysis
frame, so the order between them is free, and no rescaling is needed the way
Python's `paper_mask()` needs it (detection at 1100 px, colour at 1400 px).
Same no-op result: sweeping `chekis/main` through the page moved white by at
most one sRGB unit on 10 of 106 files and gain by ~1%, with no file changing
kind, crop, size, or flags.

**Black is deliberately not confined.** On this desk the darkest 0.5% *is* desk
shadow, and that is baked into every batch calibrated to 2.2; confining it moves
8 files by 2–27%. It also isn't at risk: a background bright enough to break
white leaves the print's own content as the darkest thing anyway.

**Black — the darkest content.** Mean of the pixels at or below the 0.5th
percentile of luminance. Content dependent (dark hair vs. deep shadow vs. the
film's own black), which is why the spread on the black point is always
looser than on the white. Must be *at or below*, not strictly below: a photo
with enough near-pure-black content (several dark-background prints, say) can
pile more than 0.5% of pixels onto the frame's true minimum, making that
minimum the percentile itself — a strict `<` then matches nothing, and a mean
of nothing is a NaN that silently poisons the whole correction.

**Desk — the surface.** Warm (R > B + 12), mid-dark (25 < luminance < 190),
low-texture (below the 45th percentile of local sd). Skin tones and warm clothing
inside a print leak into this mask; that leak is the reason the desk correction is
damped rather than exact.

## 2. Balance

Per channel, a gain and offset in **linear light** mapping white → 238.8 and
black → 2.2:

```
gain = (W_target - B_target) / (W_measured - B_measured)
off  = B_target - gain * B_measured
```

That puts the measured border exactly on target in one pass. Black is a mean, and
pixels clipped at 0 pull it off, so re-measure the corrected frame and nudge the
*black* target until it is within 0.0004 (linear).

**White is never re-aimed from the corrected frame.** `measure()` skips pixels at 250
and over, so on an unevenly lit border the corrected bright end drops out, the rest
reads as too dark, and re-aiming raises the gain, which hides more of the border.
Both implementations did that until 2026-12-26; `checleaner.py` left 42 of 276 photos
at 244–254.

The app keeps the **closest black pass it saw** rather than the last. The photo is
bytes, so on some the reading steps over the tolerance and never settles.

Highlights get a **soft shoulder** (`tanh` above a knee at 0.90 linear) instead of
hard clipping. Without it, brightening a border turns paper texture into a flat
white slab.

The whole transform is a scalar function per channel, so it collapses into three
256-entry lookup tables. That is what makes applying it to a 12 MP frame cheap,
and it is how the phone version stays fast.

### Desk matching (secondary)

After levels, pull the desk toward the folder's median tone with a per-channel
**gamma**, not a second gain. Gamma fixes both endpoints, so the white and black
just set stay exactly where they are:

```
u     = (desk - B_target) / (W_target - B_target)      # normalised
gamma = log(target_u) / log(u), damped 50%, clamped to [0.86, 1.16]
```

Damped and clamped because the desk matters less than the prints, and because the
desk mask leaks skin tones. Disable with `--desk-strength 0`.

**Backgrounds that aren't this batch's desk opt out.** Not every background is
the desk. Pale wood and a grey table are warm and smooth enough to pass the desk
test, and a photo whose prints fill the frame has no desk at all — what it
reports is skin and clothing leaking through the mask. Matched anyway, every one
of them gets dragged toward walnut, and since the gamma is applied to the *whole
frame* it is the prints' midtones that pay for it.

The test is the clamp that was already there: compute the damped curve unclamped
(`desk_gamma(..., clamp=None)`), and if it falls outside [0.86, 1.16] on any
channel, skip desk matching for that file entirely and leave it out of the target
median. A background the damping cannot reach is not this batch's desk, so there
is nothing sensible to pull it toward, and applying the largest correction the
clamp allows is the worst available answer rather than the safest.

Reusing the clamp rather than adding a brightness threshold keeps the rule
**relative to the batch** and free of a second number to calibrate — shoot
everything on a new surface and the median simply follows it. A ratio-of-median
rule was tried first and is strictly worse: at 2× it missed two of the files it
needed to catch, and any cut fine enough to catch them had to be picked out of a
continuum by hand.

Over `chekis/main` this is 6 files of 105, and nothing else comes close — two
pale surfaces, one shot held in the hand, and three frames with no visible desk,
all pinned at 1.16 on at least one channel against 0.94–0.99 for every genuine
desk photo. The target barely moves either way ([60.9, 41.7, 29.6] against
[60.6, 41.5, 29.3]); the point is to stop correcting *those files*, not to
protect the median. One pass, not a loop, for the same reason.

Recorded in `report.csv` as `desk_match` (`matched` / `foreign` / blank when no
desk was visible), and **not** as a flag: skipping the match makes the output
more faithful, not less, so there is nothing for a human to check and no reason
to route the file to `review/`. `--match-foreign-desks` restores the old
behaviour.

**What this cannot fix:** the desk's variation is mostly *lighting*, not colour
cast. Across a batch it typically halves the spread and no more. Two surfaces that
are genuinely different wood will never match — see the pine vs walnut case in
`docs/HISTORY.md`. A whole shoot on a different surface is best given its own
folder, since the target is solved per run: `sova_song_chekis` settles on
[78, 61, 48] against `main`'s [56, 38, 26], and each is right for its own photos.

## 3. Detect the print

Both implementations find the card by its **white paper frame**: bright *and*
near-neutral, `L > 0.62 × p99(L)` and chroma < 16 (CIELAB). Close with r=21 to
bridge the photo window, open with r=8 to shed highlights, take the largest
connected component, convex hull, `minAreaRect`.

An earlier Python version instead segmented "everything that isn't desk" —
modelling the desk in CIELAB from a ring around the frame border and masking
pixels more than 5 normalised units away. It looked reasonable but was worse: a
print's dark photo area is often as dark and as warm as walnut, so that mask
came out as a hollow frame with any bright patch of desk merged into it. On the
same 11 photos the paper-frame method lands aspects at 1.568–1.611 against the
old method's 1.54–1.62 (and one photo the old mask fitted at 1.43). The paper
border is the more distinctive feature — bright and neutral is something desk
never is.

**"One large blob" means one card-shaped blob.** A specular highlight on the
desk is bright and near-neutral enough to survive segmentation as its own
component, and any second component used to break the `n_blobs == 1` test — so
four flawless single cards (aspect 1.577–1.585, fill ≥ 0.99) were being routed
down the multi-print path by a patch of desk glare. Glare is never rectangular
though: those blobs measured fill 0.78–0.82 against a real card's 0.99. Only
secondary blobs at `fill ≥ PRINT_FILL` (0.90) count toward the total, so the
largest blob always counts and a highlight never does.

`detect_all_prints()` has to drop glare too, and more urgently: `align_multi()`
crops around the **union** of every blob it returns, so one bright patch in a
corner drags the crop out to cover it and the photo declines as uncroppable.
Rectangularity alone can't decide it there, because a *pile* of scattered prints
is a single blob that fills its own bounding rect poorly — 0.844 on one photo,
barely above that photo's glare at 0.815. Size alone can't either, since a lone
card really can be small in frame. Together they can: a real card is always
rectangular, and a real pile is never small. A blob is kept if it is either
≥ 25% of the largest blob's area **or** `fill ≥ PRINT_FILL`.

**Glare merged *into* the print blob** is the hardest case: when the
segmentation close bridges a print to an adjacent desk sheen the two become one
blob, so no per-blob filter applies, and every crop drawn from that blob swells
to cover desk. `_sheen_free_bbox()` handles it, and what works is **how each
piece of paper ends**, not what it looks like inside: a card has a crisp edge
against the desk, a sheen fades into it. Splitting the unclosed paper into
pieces and scoring each piece's own boundary by mean Scharr magnitude puts sheen
at 235–350 against a card's 594–1511, so `CARD_EDGE_SHARP` (450) sits in open
space between them.

Three details are load-bearing:

- **Erode to split, then measure grown back.** Pieces often merely touch, and a
  few pixels parts them — but the boundary of an *eroded* piece sits in flat
  paper and scores low whatever it is, so each piece is dilated back to its true
  extent before its edge is judged.
- **Only a bounding box comes out of it.** The rectangle is still fitted to the
  *closed* blob trimmed to that box. Re-fitting it to the raw paper instead
  moves the quad even when nothing is removed, because that mask is fragmented —
  which showed up as two files shifting on a ~0% trim.
- **Distrust a big loss.** A sheen is an appendage, so cutting it leaves most of
  the blob standing; if less than `SHEEN_KEEP_MIN` of the bounding box survives,
  the edge test has rejected real cards and the whole answer is discarded (one
  photo kept a single 0.5% piece and its crop collapsed).
- **The classification path sees it only as a second opinion.**
  `_sheen_free_bbox()` may not simply replace the blob in `detect_print()`:
  feeding the trimmed box straight into the single-vs-multi decision turns a
  3-print pile's box into a 1.88 slab, which reads as a near-miss single instead
  of the 1.30 multi it is. So `single_fit()` tries it only after the blob's own
  measurements have failed, and only when what failed was the **aspect**.

  That condition is the whole safety of it. An appendage of glare distorts the
  fitted rectangle — one real single card read aspect 1.434, fill 0.858 with a
  patch welded to its side, against 1.576 / 0.998 once cut — so a shape failure
  is the signature of something stuck on. A blob that failed on *fill or
  solidity* while its aspect was already card-like failed because its outline is
  ragged, and that is what a pile looks like from outside; trimming a bounding
  box off one would launder a real row into a card and the crop would warp it.
  The library holds one photo of each kind and they separate on exactly this:
  the single at aspect 1.434 (outside the band, rescued), the three-print row
  `153435918` at 1.581 (inside it, refused, fill 0.863). Sweeping every photo,
  the rule promotes that one file and nothing else.

  Four other ways to tell the two apart were measured first and **all failed**:
  photo-window count (1 against 6, but genuine singles reach 6 too), whether the
  trim removes any window (neither loses one), how much of what the box cuts is
  really sheen (38% against 34% — overlapping), and mean chroma per piece (4.4
  against 4.7).

**When the sheen can't be parted from the card**, one last look counts only paper
near the frame's own white: `L > PAPER_STRICT` (0.80) `× p99` instead of 0.62
(`_paper_only_detection`). The edge test above needs sheen to be its own piece with a
soft end. On textured wood it is neither: in `161418878` it runs straight into the card,
and in `161437602` its grain scores 451 against `CARD_EDGE_SHARP`'s 450. In `154128792`
the whole desk is pale and the blob is the entire frame. All three are dimmer than the
card (0.72–0.82 of the frame's white against 0.91+).

It can't be the first look, because a print in poorer light than its neighbours drops
out just as desk does. It stands only when every other fit has failed and:

- the card left has its **four corners** (`_card_quad`), and passes the single gate;
- what was cut is **dim** (`DESK_DIM` = 0.87), and more than a trace (`DESK_CUT_MIN`);
- what was cut holds **no photo window**, so it isn't a print in the shade.

What it cannot see is a blank strip of a second print in deep shade: dim, and no
picture. Sweeping 340 photos it promotes those three and moves nothing else, and any
`PAPER_STRICT` from 0.70 to 0.85 gives the same three. It is exempt from the aspect rule
above because it is not a box trimmed off a blob: `153435918` gets nothing from it.

Ported to `checleaner.html` as `paperOnlyFit()`, with the same three constants. They
are ratios of the frame's own white, so they don't depend on the decoder, and the
sweep in `docs/HISTORY.md` (2026-12-26) bears that out. The app needs it for two of
the three. On `161437602` its sheen trim gets there first (aspect 1.549), at the cost
of a hairline of desk down the left edge that the script's crop doesn't have.

The *sheen-free* rescue is ported: `detectPrint()` returns a `sheenFree` reading of the
largest blob, re-traced clipped to the box so its solidity is measured on what
survives — off the *clipped hull* it would be 1 by construction, since a hull is
convex, and would wave anything through. `153435918` is untouched there because
in the JS it never fails on shape at all: its solidity reads 0.994 and only the
window count holds it back. Watch the winding:
`clipToBox()` can return the opposite one and `polyArea` is signed, so the
clipped points go back through `convexHull()` before being measured, the same
thing the crop outlines already do.

Ported to `checleaner.html` as `sheenFreeBox()`, with two JS-specific notes.
Its `CARD_EDGE_SHARP` is **105**, not 450: the JS Scharr runs on a canvas-decoded
grey at a different blur, and measured against Python's own scores on the same
photos it comes out ~0.23× — sheen 51–70 against a card's 133–356. The scores
must be taken on a *lightly* blurred grey, not on the heavily blurred `L` the
segmentation uses; on that one the two classes ran 53–281 with no gap at all.
And the blob outline is **clipped** against the box (Sutherland-Hodgman) rather
than clamped into it — clamping folds every outlying corner onto the box's sides,
squaring off a tilted pile that the rectangle fit then has to circumscribe.

Six *interior* statistics were measured first and every one of them overlaps —
**don't reach for these again**: brightness (sheen is as bright as paper;
sweeping to `L > 0.85 × p99` barely moved the box), local variance (on a smooth
desk a sheen is as smooth as a border), edge-coverage trim (catches a
7 %-coverage fringe but these run 41–64 %), and three ways of anchoring on photo
windows — enclosed windows (fixes 2 files, trims 20–47 % off 4 others), any dark
region (no fixes, no regressions), photo-shaped dark regions (still trims 305 px
and 325 px off good files). They all fail for the same reason: windows are found
for only some cards, so "paper not near a window" is not "not a card". The
boundary is the one signal that doesn't depend on finding every window.

**Corners, not a bounding rectangle.** A card photographed at an angle is a
trapezoid, and `minAreaRect` can only circumscribe it — so it reads too wide
(real cards measured 1.485 and 1.506 against instax's 1.593, falling out of the
accept band entirely) and, handed to `warp` as the crop source, leaves the
perspective transform nothing to correct: it degenerates to an affine map, the
keystone survives, and desk spills in on the near edge. `_card_quad()` fits the
blob's four actual corners (`approxPolyDP`, loosening ε until it simplifies to
4 points) and those two files then measure 1.600 and 1.604. It is used only
when the fit really looks like one card seen at an angle — convex, opposite
sides within 3%, and filling ≥ 97% of its own bounding rectangle. Merged piles
score 0.52–0.90 on those, so a pile can't be quietly promoted to a card. When
no fit qualifies, the `minAreaRect` quad stands.

Accept the fit only if: exactly one large blob, aspect ∈ [1.53, 1.64], fill
≥ 0.93, **and solidity ≥ 0.97**. Fill is measured on the convex hull, so a
frame with an unfilled middle still scores ~1 — which is also the hole this
leaves open: a tight grid of several cards packed with almost no gaps can
*also* score high on both aspect and fill, since the grid's overall shape can
coincidentally land inside the single-card window. Solidity is the raw
contour area over the hull area, and catches what fill can't: real seams
between cards leave notches in the raw mask that only the hull smooths over,
so a genuine single card (no seams) has solidity essentially = 1.0, while a
merged grid measures noticeably lower — 0.94 on the one that motivated this,
against 0.99+ on every known-good single card checked. See `docs/HISTORY.md`
(2026-08-16) for the numbers.

A card whose four corners fitted (above) gets a slightly gentler solidity floor,
`CARD_SOLIDITY_MIN` = 0.95: shot at an angle its mask edge comes out a little
raggeder, and two real ones measured 0.957 and 0.962. The relaxation is
deliberately small — the overlapping 2-print blob it has to keep out measured
0.916, and that blob *does* pass the corner test, so the corner fit alone is not
enough to admit a card.

Ported to `checleaner.html` (`cardQuad()`, `cardFit()`), with the same limits and the
same solidity relaxation, on the app's own contour tracer.

If the fit fails and the aspect is *far* out of range, that is an ordinary
multi-print photo — balance it, no flag. A near-miss (aspect 1.40–1.90, i.e.
roughly card-shaped but failing the tight test) is worth a human look, because
that is what a genuinely bad fit looks like. That band reads the **blob's
`minAreaRect` aspect**, not the corner fit — it was calibrated against the
former, and switching it pulled photos that were classifying correctly as
multi-print into review for no gain.

A near-miss is still **levelled and cropped** like any other multi-print photo;
only the flag differs. Nothing available can tell a badly-fitted single card
from several prints overlapped into a card-shaped pile — window count, fill and
solidity all overlap between the two (the six near-misses in this library
measured 0–9 windows against genuine singles' 0–5) — and every near-miss here
turned out to be the latter. Leaving them whole was the visible cost: the crop a
multi-print photo deserves was withheld from all six. If the guess is wrong the
result is a levelled frame around one card rather than a mangled one, and the
flag still routes it to review, so the human look this band exists for is
unchanged.

**Overlapping prints** are the hard case, and a photo-window count is the
backstop. Prints laid over each other merge into one blob whose shape stats can
beat a real card's — white border on white border leaves no seam, so fill and
solidity see nothing (one 4-print row measured fill 0.988, solidity 0.991,
cleaner than some genuine singles) — but each print's *picture* stays dark and
separate, an enclosed hole in the paper mask. `count_windows()` counts those
holes: one card encloses one window, fragmented into pieces where bright content
bridges it to the border, while merged multi-print blobs run 7–18. A near-miss
blob with `--multi-windows` (default 7) or more windows can't be one card, so it
is treated as the multi-print shot it is and sent down the align path.

**Two thresholds, because the two mistakes cost different things.** The count
also guards the confident single test — a tidy row can slip right through it
(one real 3-print row landed fill 0.994, solidity 0.992) — but there it needs
`--card-windows` (default 8), not 7. Demoting a near-miss only changes where the
file is filed; demoting a real card stops it being cropped at all.

That gap is not cosmetic. Measured over `main/` + `rancheki/`, of the 45 blobs
that pass the confident single test, **44 are real cards reaching up to 7
windows and the 1 genuine pile among them also sits at 7** — no threshold in
that population separates them. A high-key print is why: its picture is bright
enough to segment *as paper*, so what is left is scattered specks, not one
window. Two rancheki singles counted 7 that way and were refused a crop
entirely. On the near-miss side the count is free: **no genuine single is ever a
near-miss** (0 of 27 in the library), so nothing there is at risk.

What actually separates that pile from the cards is **aspect**: real singles top
out at 1.631, the pile sits at 1.642, which is why `--aspect-hi` is 1.64. Thin,
but it fails safe — a single reading above it becomes a near-miss and gets a
look, while a pile below it would be warped into a card.

Only the high side of the count is evidence — a low count proves nothing
(overlap can hide windows), so a near-miss that *fails* the count stays flagged
for review rather than being forced through. The count lands in `report.csv`'s
`windows` column.

**Both checks are ported to `checleaner.html`** (`detectPrint()`'s `solidity`
and `countWindows()`), but not with identical numbers, because the two
implementations don't decode/downscale a JPEG the same way (`cv2.resize` with
`INTER_AREA` vs a canvas `drawImage`, even with `imageSmoothingQuality:
"high"`).

`solidity` there is now the same quantity Python measures, on the app's own
`traceContour()` — a Moore-neighbourhood walk of the blob's outer boundary,
which is what `cv2.findContours(..., RETR_EXTERNAL)` returns. It replaced an
approximation (`closedArea / hullArea`, reusing `countWindows()`'s hole-fill to
stand in for the contour's enclosed area), and the honest result is that the
approximation was *accurate*: across 126 photos no file moved by more than
0.007. What it could not do was stay in range — being a pixel count over a
polygon area, it read above 1.0 on three files, so the number the threshold was
set on wasn't quite the quantity it named. Worth having exact; not worth
expecting a reclassification from.

On a full sweep
of `chekis/main/`, JS's window counts run a bit lower than Python's for the
same photos, so `MULTI_WINDOWS` is calibrated separately for JS (**6**, not
7) against JS's own worst-genuine-single measurement, not copied from
Python's. One real single card was found where JS's mask has a genuine small
gap Python's doesn't (bright marker writing near the border), dropping its
solidity to ~0.56 and demoting it to a flagged near-miss instead of an
auto-crop — accepted as the safe failure direction (a flag costs a look;
a wrongly-accepted grid costs a mangled photo), not chased further.

**The two-threshold split above is Python-only, and the app cannot have it.** In
Python a staggered row is thrown out by shape before the count is consulted, so
raising the bar for confident fits costs nothing. In JS it isn't, and the reason
is not what it looks like. `153435918`, three prints laid unevenly, reads fill
0.863 / solidity 0.793 to Python and **0.995 / 0.994** to the app — and the app
is not wrong. Its blob for that photo *is* a clean rectangle. Python's is not,
because Python's segmentation welds a patch of desk sheen onto it (the blob's
bbox starts at 0,0; `_sheen_free_bbox` finds one sheen piece of 11 k px at 323
mean Scharr), and it is that appendage, not the staggering, that costs the shape
test. The gap between the two masks is a pixel or two inside a 43-px close: the
same close bridges the sheen on one decoder's pixels and not on the other's.

This was blamed on the app's approximated solidity for a while, and writing a
real contour tracer (2026-08-24) settled it: with `cv2.contourArea(contour) /
cv2.contourArea(hull)` computed literally, the file still measures 0.994. No
solidity, however exact, rejects a blob that is genuinely rectangular.

Measured over `main/` + `rancheki/`, the four files that pass the full JS single
gate interleave completely:

| file | aspect | fill | solidity | windows | truth |
|---|---|---|---|---|---|
| `153435918` | 1.576 | 0.995 | 0.994 | 6 | **multi** |
| `033323480` | 1.579 | 0.997 | 0.996 | 7 | single |
| `073350228` | 1.585 | 0.996 | 0.988 | 6 | single |
| `012024586` | 1.639 | 0.994 | 0.992 | 7 | **multi** |

No threshold on any recorded metric separates those rows, and aspect can't
help either (the multis bracket the singles). So `MULTI_WINDOWS` stays 6 for
both JS gates. The price is that those two singles are levelled rather than
cropped in the app — the photo is kept whole and the user can rotate it by
hand, which is much cheaper than mangling a real row. Closing this properly
means giving the JS a true external-contour area so its solidity sees the
notches, not moving the count.

Six files in `chekis/main/` used to be refused by the phone app ("couldn't
find a white border in this photo") where Python ran them fine. Two of them,
`053032673` and `140740030`, were noted here and put down to segmentation, which
it never was — a missing
blob only sends `measure()` back to the frame-wide white read. The refusal was
the *black* point: both frames hold enough pure black that 0 is their 0.5th
percentile, and the port's strict `lum < lumLo` selected nothing. `082626201`
(1.7 % lum 0) is what exposed it. The page now falls back to `<=` when the
strict mask is empty, which is checleaner.py's own fallback, and all six
balance. See the 2026-10-01 entry in `docs/HISTORY.md`.

## 4. Crop

Perspective-transform the quad onto an 1800 × 2867 canvas. Not a rotated-rectangle
crop: the cards are photographed slightly off-axis and show real keystone. Forcing
the true 54 × 86 aspect corrects it.

### ⚠ Winding — the mirroring trap

The source quad and the destination rectangle must wind the same way. Get it wrong
and every output is horizontally mirrored, which is invisible on a portrait and
glaring the moment you read a signature. **This shipped twice during development.**

Do not hardcode `.reverse()`. Compute the signed area and normalise:

```js
windQuad(q)  // reverse iff signed area > 0; the destination winds negative
```

OpenCV's `boxPoints` and a hand-rolled `minAreaRect` do not agree on corner order,
which is exactly how the bug survived the port.

### Trimming desk out of the crop

Rectify provisionally, then scan each edge inward (capped at 3.5% of the
dimension) for lines that are desk-coloured. Test by projecting chroma onto the
desk's hue direction — shadow keeps the hue while losing lightness, so this
survives the shadow a card casts on its lee side.

**The scan stops at clean paper, and takes the run contiguous with the edge —
not the deepest hit anywhere in the window.** Real desk in a crop is attached to
the edge it came in from. A patch of desk-coloured pixels with clean paper
between it and the edge is something *on the print*, and what that turns out to
be is the signature: black marker is dark, and picks up enough of the desk's
warmth to satisfy both halves of the test. A date written close to the top
border dragged the trim the full 3.5% cap and cut the writing in half.
`TRIM_GAP` (6) rows of clean paper end the run, which still lets a shadow fade
in and out on the way in. Anything from 4 to 10 gives the same answer across the
whole library; at 2, one file's genuine 13-px right-edge trim drops to 0. This
changes exactly one photo — every trim any other file needs is already
contiguous with its edge.

Then **second-guess it with a different test**: a plain warm-and-dark check
(R > B + 12 and mean < 170) on the finished crop. Deliberately not the hue model,
so it does not share that model's blind spots. Skip the outermost 4 px — every
crop has a soft dark rim from the card edge and from resampling, and counting it
flags everything. Flag if desk reaches more than 15 px in.

**The desk's hue direction needs a real colour to point at.** It's derived from
the median colour in a ring around the *original photo's* outer edge, on the
assumption that's desk. When the card fills nearly the whole frame, that ring
can instead sample the card's own white border (or some other near-neutral
region) — the reference colour comes back essentially white, its "hue
direction" is short and arbitrary, and the projection test downstream turns
noise-sensitive enough to flag the border's own ordinary chroma jitter as
desk. Found via two overcropped outputs with the border trimmed to almost
nothing; both had a reference chroma magnitude (`nv`) around 2.0–2.24, while
every other file checked — the whole `chekis/rancheki/` fixture set plus the
rest of that batch — measured 3.6 or higher. Guarded: skip the trim entirely
below `nv = 4`, rather than trust a hue direction that thin. See
`docs/HISTORY.md` (2026-08-16).

## 5. Orient

Rotate so the wide signature border is at the bottom. The photo window sits
off-centre along the card's long axis (~5 mm one end, ~17 mm the other), so
locating the window says which way is up.

**Find the window by its EDGES, not its brightness.** Row-summed |∂/∂y| over the
central 60% of columns; the strongest peak in the top 45% and in the bottom 45%
are the window's two boundaries. Gap ratio comes out at **2.0–2.2** on real cards;
below 1.6, don't trust it and flag.

Two brightness-based attempts failed first, both instructive:

1. *First non-white row from the edge.* Finds the **signature** — dark ink written
   inside the wide border — not the photo. Got all 11 test photos upside down.
2. *Row where the non-paper fraction exceeds 70%.* Fixed the signature, still
   missed 4 of 11: prints whose own content is pale (a white wall behind the
   subject) read as paper.

Edges have neither problem. The window boundary is always a hard full-width line
regardless of what is in the picture or written on the border.

**The row profile is a low percentile across the row, not the mean.** Found via
a genuinely upside-down output with a *confident* wrong border ratio (2.07, well
above the 1.6 trust threshold): a mean row profile can be won by a strong but
partial-width edge inside the photo itself — here, a pale face against dark hair
— which has nothing to do with the border and can out-score the true transition
if the photo's own content is higher-contrast than the border edge at that row.
The 20th percentile across the row only scores high where the gradient is strong
almost everywhere across it, which a same-width content edge can't fake but the
genuine full-width border transition always satisfies. Verified against the true
edge by cropping and looking directly at the row it lands on, and re-verified
against all 12 known-good singles in `chekis/rancheki/` — identical flip decision
on every one, ratios shifting by hundredths.

## 6. Align multi-print photos

A multi-print photo isn't cropped to a card shape, but it can still be
straightened and centred: `align_multi()` in `checleaner.py`.

The **levelling, best-fit crop, and margin recentre** in this section are all
ported to `checleaner.html` (`alignMulti()` + `paperBbox()`, `CROP_ASPECTS`
list, hull-based extent, slack-capped nudge, the lopsided rule and the
rationed margin), as is the glare filter on secondary blobs (`PRINT_FILL`) and
the sheen trim of § 3 (`sheenFreeBox()`), and — since 2026-08-24 — the
**edge-direction tilt**, on the app's own contour tracer (`traceContour()`, a
Moore-neighbourhood walk, then `approxPoly()` and `edgeDirs()`). Measured over
`main/` + `rancheki/`, the app's levelling now agrees with `checleaner.py`'s to
a mean of **0.058°** across the 65 photos both align, worst case 0.16°; before
it was 0.154° mean and 0.51° worst, and a staggered pile was declined outright
because the staircase's angle opened blank corners no crop could fit. The **content reorientation** half
below is desktop-only — it needs a face model the offline single-file app
can't ship — so the phone app instead offers manual ⟲/⟳/180° rotate buttons to
stand a levelled result upright by hand. One consequence: `checleaner.html`
picks the `CROP_ASPECTS` shape for the frame *as levelled*, not the final
orientation, since it doesn't know the eventual turn in advance the way
`checleaner.py` does — tapping a rotate button afterward can turn a 4:3 result
into 3:4 (or the reverse), which is the user's own choice made with the image
in front of them, not a misclassification.

**Rotation.** `detect_all_prints()` runs the same paper-frame segmentation as
single-print detection, but keeps every large blob instead of just the biggest.
A rectangle looks the same every 90°, so every angle here is folded into
[-45°, 45°) before combining — two prints at +44° and −44° are 2° apart, not 88°,
and averaging the raw angles would get that wrong. `_circular_tilt()` does the
folding and the averaging together, by quadrupling the angles, averaging on the
circle and dividing back.

The angle it averages is the direction of the prints' **own edges**
(`_edge_dirs`): trace each blob's outline, reduce it with `approxPolyDP` at 2 px,
and take every straight run of at least `EDGE_MIN_LEN` (8 px) as one vote,
weighted by **length squared**. A card's border is the most direct evidence of
its angle there is, and it survives everything that ruins the alternatives:

- **Staggering.** A merged blob's `minAreaRect` describes the *arrangement's*
  outline, not any card. Deal three level prints half a card apart each way and
  that rectangle sits 32° off — a real photo in the library
  (`073507152`) does exactly this at 33°. Every straight run of
  the same outline is still a card border, lying level.
- **Ink.** Every print in this collection is signed, and the stroke crosses out
  of the photo area into the white border. That merges the window with the ink,
  so its hole in the paper mask stops being rectangular and fails
  `WINDOW_RECT_MIN`, while a closed loop of pen sitting *inside* the border — a
  signature's bowl, a drawn heart — survives as a small clean hole that the
  morphology leaves axis-aligned. Ink is inside the paper, never on its
  silhouette, so edges don't see any of this.
- **Sheen.** A soft desk highlight bridged onto the blob wanders rather than
  running straight, so `approxPolyDP` breaks it into many short runs and the
  length-squared weighting drops it. Squared, specifically: the question is which
  direction the outline *commits* to, and one 400 px card border is better
  evidence of that than fifty 8 px jags with the same total length.

The edge angle is used only when the runs **agree**. `_circular_tilt` returns the
resultant length of its own mean for free — 1 when every run is parallel or
perpendicular, near 0 when they point every which way — and `TILT_COHERENCE`
(0.95) is the bar. Across all 140 photos that number lands either above 0.95 or
below 0.90, never between, and the two sides behave in opposite directions:
above it the edge angle beats what came before on 47 files and loses on 16,
every loss in the fourth decimal of axis-alignment; below it that reverses.
Low agreement means a card keystoned steeply enough that its four borders
genuinely aren't two pairs of parallels any more — a real measurement of
something that isn't a rotation — so the estimate falls through rather than
being acted on.

What it falls through to is the old order: the **photo windows** when at least
`MIN_TILT_WINDOWS` of them are rectangular enough to trust (`_window_tilts`),
and the blob rectangles otherwise.

**Why the ink case isn't fixed by filtering windows instead.** Before the edges
were used, `rancheki/053951339` came out about a degree askew for
exactly the reason above: two ink loops of 2.6 k and 10 k px both reading −0.0°
satisfied `MIN_TILT_WINDOWS`, and beat a blob that said +1.204°. **Five ways to
tell those loops from real windows were measured and all failed** — don't reach
for them again. Closing the hole mask (the fragments aren't adjacent, so no
radius merges them); a per-window area floor (2% moves 19 files, several
catastrophically — one staggered pile falls back to a **−33°** blob tilt); a
minimum rectangle side (real windows go down to 42 px, these are 45 and 95);
window aspect (37% of all real windows are under 1.25, and these are 1.17–1.24);
and total window coverage of the paper (this file is 0.028, *above* a pile at
0.022 that must keep its windows). A relative floor — drop any hole under a
quarter of the biggest one — does isolate the loops, but it moves 81 of 140
files and drops two below `MIN_TILT_WINDOWS` onto blob rectangles that are
themselves wrong (that same −33°, and +13° on another). Every lever inside the
window path trades a degree of error here for tens of degrees elsewhere, which
is what sent the measurement outside it.

**Crop.** After rotating (with the canvas expanded so nothing is clipped),
take the union bounding box of every detected blob in the rotated frame and
crop around it centred at the bounding box's own centre — centring there
makes the equal-margin requirement (top gap = bottom gap, left gap = right
gap) automatic for *any* crop size, not something to solve for separately.

One wrinkle: the detection blob can overshoot the prints at one edge. The
segmentation *close* that bridges each print's photo window (§ 3) will also
bridge a print to a patch of bright desk glare or a shadow just past it, and
that phantom extent slides the bounding box — and so the crop — off the prints,
leaving one margin at zero while the opposite one grows (a real, visible
complaint on roughly one aligned photo in five). The same close can also *clip*
a card's outer border, and then the blob's rect cuts a whole print row off the
crop. So the crop's centre **and size** both come from `_paper_bbox()`: the
actual paper, bright-and-near-neutral, **opened but not closed**, since the
close is exactly what overshot. It is trusted only when that span tracks the
blob's (not much smaller — missed prints; not much larger — grabbed a wall or
blown desk); otherwise the blob bbox stands.

Where it looks matters in both directions, and both failure modes are real.
Searching the whole rotated frame pulls in distant bright patches, over-growing
the crop until it no longer fits and alignment declines outright; searching only
inside the blob can't recover a border the segmentation clipped, so a card row
stays cut off. It searches the blob's bbox plus a `PAPER_HALO` (20%) margin, and
keeps only paper components that reach into the blob's own footprint.

It does **not** trim by edge coverage. A trim like that used to live here, to
shave a sheen fringe hugging one side, but it cannot tell that fringe from the
leading corner of a *tilted* card, whose coverage ramps up just as gently — 1%
rising to 5% over 164 columns on one photo, off which it cut 656 px of a real
print. Sheen is removed from the blob itself instead (§ 3), by how crisply each
piece of paper ends, which a tilted corner passes however thin it is.

The extent it measures comes from each blob's **outline**, not its `minAreaRect`
corners: that rectangle is itself rotated, so on a tilted pile its corners bound
far more than the prints — one 3583 × 2698 frame produced a corner box of
x[−17, 3512] y[−475, 3179], and the crop built on it cut a print in half.
Together these dropped the worst top-vs-bottom margin gap across `chekis/main/`
from 69 px to 6, and stopped a nine-print pile losing its top row.

Finally, `CROP_MARGIN` (4%) adds a little breathing room so prints aren't jammed
against the crop edge. It is applied **after** the aspect is chosen and only if
the grown crop still fits: growing before choosing would let a frame-filling
pile pick a worse-fitting shape merely because the better one no longer fit with
margin added, and a pile with no desk to spare keeps its tight crop rather than
being pushed into declining.

It is also **rationed**, in `CROP_MARGIN_STEPS` (4) steps, and takes only the
largest part that still places on the prints' own centre. Growing widens the
crop on both sides at once, so where the desk is one-sided the full margin
doesn't fit centred and `place()` slides the crop to make it fit — which puts
every new pixel of margin on one side, the exact lopsidedness the margin exists
to avoid. `012024586` is a row lying 36 px from the left edge of
its frame and 330 from the right: the ungrown 4:3 crop sits dead centre on it,
and the fully grown one came out with 36 px of desk on the left against 110 on
the right. Half the margin fits centred and gives it an even 36 px on each side.
The `lopsided()` rule can't catch this on its own — 36 against 110 is inside
`CROP_BALANCE` — and loosening that far enough to catch it would start refusing
crops that are merely tight.

The crop's shape comes from `CROP_ASPECTS` (4:3, 3:4, 1:1, 16:9 — a plain
list, extend it there). For each candidate, the tightest crop at that ratio
containing every print pins one axis (zero margin) and leaves the excess on
the other, so "best fit" — horizontal and vertical margins as close as
possible — reduces to the candidate closest to the prints' own bounding-box
shape. The crop is never grown past tightest to force the margins equal:
that buys symmetry with desk. A candidate that would poke outside the photo
is disqualified; if all four are, the frame's own ratio is the fallback (the
pre-`CROP_ASPECTS` behaviour), so nothing ever cuts a print off. The choice
is recorded in `report.csv`'s `align_crop` column. 9:16 is deliberately not
in the list — an ultra-tall crop of prints on a desk reads as an accident —
which is also why the content turn (below) is folded *into* the alignment
warp rather than applied after: turning a finished 16:9 crop would flip it
into exactly that excluded shape.

**Nudge before bailing out.** The crop must stay inside the photo's real
(unrotated) footprint, checked by mapping its corners back through the inverse
rotation. But a crop whose *size* fits can still sit over one edge — one real
photo missed by 14 px of 4080, another by 1 px — and declining there throws away
a good crop over an offset, so `place()` shifts it back inside instead.

**How far it may shift is exactly its own slack**, `hw - bw2` on each axis: the
margin the crop has beyond the prints. Inside that a print can never leave the
crop; outside it one always does. That is the whole question, so it is the cap —
not a percentage. A crop pinned tight on an axis has zero slack there and cannot
move along it at all, plus the same `pad` of leeway the frame test already allows,
so a fractional tilt costing a pixel or two at the corners doesn't sink it.

An arbitrary cap was tried first (2% of the crop) and is wrong in both
directions: too loose and a crop far wider than the pile "fits" slid hard against
one edge, dumping all the desk on one side (one photo came out 298 px lopsided);
too tight and photos that could be placed safely declined instead. Worse, a cap
unrelated to slack lets the crop slide *past* the prints — three photos came back
with a whole row cut off. Candidates are also scored on how far they had to
slide, so a shape that sits centred beats one that only works jammed against an
edge.

**Refuse a lopsided crop.** A crop that leaves one side of the prints flush
against the edge while the opposite side carries real desk reads worse than not
cropping at all: even margins look deliberate, none anywhere looks deliberate,
one bare edge facing a wide one looks like a mistake. So a candidate whose
smaller margin is under `CROP_BALANCE` (25%) of its larger one, on either axis,
is rejected — and if nothing balanced can be placed, the photo is left whole.
Symmetric zero margins are fine and common; it is the *pairing* that is barred.

**Do not shrink to fit.** A fallback that retried the target a few percent
smaller looks tempting for a frame-filling pile, on the theory that it eats the
leftover sheen. It eats prints: the crop must *contain* them, so shrinking below
their own extent can do nothing else, and three photos came back with a row
missing. A photo left whole is a far better outcome than one with a row cut off.

**Bail out if even that can't place it.** If no candidate and not the fallback
ratio can be placed inside the footprint, `align_multi()` returns `None` and the
photo is left whole — today's existing behaviour. This matters: these photos are
occasionally shot with prints laid out diagonally with barely any desk
margin (see `docs/HISTORY.md`), where a centred crop simply isn't possible
without padding that isn't there.

### What alignment cannot fix: landscape prints

`align_multi()` only rotates and crops the *whole frame*; it never touches an
individual print. That's fine for the frame-level tilt, but it means a photo
where the prints themselves are lying on their side — landscape content on
the (always-portrait) physical card — comes out level and centred but still
sideways, because nothing in this step looks at print content, only card
geometry, and card geometry alone can't tell portrait from landscape: two
landscape cards stacked and two portrait cards side by side land on the
*identical* merged aspect ratio, `86/54 × 2`.

Tried disambiguating this with the blob's long axis: a stack of K cards in
their tall direction should be vertical at `(86/54)·K`, a row of K upright
cards horizontal at `(54/86)·K`; landing on either formula with the *other*
edge direction would mean the cards are on their side. Verified against 3
known-sideways files — matched all 3 — then swept every multi/aligned file in
`chekis/main/` and found it also fired on grids of 10–13 correctly-oriented
cards, coincidentally landing near the same `k=2` ratio for reasons unrelated
to any card's orientation. ~30% precision on real data. Abandoned rather than
shipped even as a review flag — a flag wrong 7 times out of 10 trains you to
ignore it, which defeats the point. See `docs/HISTORY.md` for the numbers.

The lesson was that card *geometry* can't answer this — you have to read the
*content*, which is what the reorientation step below finally does.

### Standing the frame upright from content (faces)

Geometry gives level; it can't give up. So `content_rotation()` reads the
content to choose the remaining quarter or half turn, which is decided *before*
alignment and folded into `align_multi()`'s warp (so the `CROP_ASPECTS` shape is
picked for the final orientation — see the crop paragraph in § 6); when alignment
declines, the whole frame is turned instead. It reads the **uncorrected** frame:
the face model wants a naturally exposed photo, and balancing the whites to 238.8
first costs it detections — one frame scored 2 faces at 1.81 raw but only 1 at
0.64 corrected, and turned the wrong way as a result. Across every
multi-print photo in the library the two inputs agree on all but that one, and
every file with a known correct orientation agrees on both, so this only adds.
Chekis are photographs of people, so the signal is faces: score
each of the four 90° turns by summed face confidence (OpenCV's YuNet detector)
and take the turn that stands the most faces upright. This is the same reason
`orient()` reads a single card's window instead of its geometry — the picture
knows which way is up when the outline doesn't.

Two things keep it from *introducing* errors, which matters because the vast
majority of multi-print frames are already upright and must not be touched:

- **A conservative margin.** A turn only wins over leaving the frame alone when
  the frame as-is has little face evidence *and* another turn is decisively
  better (`min_score` 1.2, `margin` 1.5×). A near-tie — one real file scored
  1.61 upright vs 1.82 for a half turn — is left alone, not flipped. Missing a
  rotation costs one review; inventing one corrupts a photo that was right.
- **Graceful absence.** The detector needs a small model (see below); if it
  can't be loaded, `content_rotation()` returns "no turn" and the frame is left
  exactly as `align_multi()` left it — the pre-face behaviour, never an error.

On `chekis/main/` this turned exactly the five known-sideways frames (four a
quarter turn, one a half turn, including the two-landscape-plus-four-portrait
mixed layout the geometry approach could never have split) and left all 44
other multi/aligned/`single?` frames untouched.

**Model.** YuNet, ~230 KB, cached under `~/.cache/checleaner/` and fetched from
the OpenCV Zoo on first use (override the path with `$CHEKI_FACE_MODEL`, or
disable the whole step with `--no-reorient`). This is the pipeline's one learned
component; everything else is classic CV.

**Ported to `checleaner.html`** (2026-08-25), on onnxruntime-web with the
byte-identical model committed at `web/face_detection_yunet_2023mar.onnx` (MIT,
Shiqi Yu). Same thresholds, same scoring, same conservative margin. Across all
81 multi-print photos in the library the app agrees with `checleaner.py` on 79,
and **both differences are abstentions, not wrong turns** — which is the
direction it has to miss in.

Three things about the port are worth knowing before touching it:

- **The runtime is a pinned CDN download, the model is not.** `onnxruntime-web`
  is ~10.6 MB, too much to keep in git history forever, so it comes from
  jsdelivr at a pinned version and `web/sw.js` precaches it: one online launch,
  offline thereafter. The 232 KB model *is* committed, because it has to stay
  byte-identical to the one `checleaner.py` uses and an LFS-backed URL is a poor
  thing to depend on. The service worker's fetch handler had to grow a
  cross-origin branch — its same-origin guard would otherwise hand the runtime
  to the network and the app would quietly stop working offline.
- **It reads the *corrected* frame**, where `checleaner.py` insists on the raw
  one. Reading the raw one was tried on 2026-12-26, to save time, and left two
  photos on their sides that the corrected one turns upright.
- **The frame is squashed into a fixed 640×640.** `cv2.FaceDetectorYN` reshapes
  the network per frame; the ONNX has a hard-coded `[1,3,640,640]` input and
  onnxruntime-web cannot resize it. Measured on its own before any of this was
  built: 80 of 81 frames decide the same either way, so the constraint is not
  fatal.

None of it works on `file://` — an opaque origin can fetch neither the runtime
nor the model — so the app declines there and keeps its manual ⟲/⟳ buttons,
which is the same "graceful absence" contract `content_rotation()` has always
had. That also means `tools/webdetect.py` can only exercise this with `--serve`,
which assembles the real `_site` and drives it over http.

---

## 7. What goes to review

`review/` is for photos whose *output* is likely to be wrong. Everything the run
measures lands in `report.csv` either way, so the only question for each check is
whether it predicts a bad picture — a check that fires on good ones costs
attention and buys nothing.

Judged against `chekis/main/` (106 photos, every flagged output looked at), three
checks were firing on photos that were fine:

| check | fired on | actually wrong | now |
|---|---|---|---|
| `fit rejected` (near-miss single) | 12 | 2 | narrowed to `left whole (fit rejected: …)` |
| `desk still on … edge` | 4 | 0 | a **note** |
| `white reference … clipped` | 6 | 0 | a **note** |

A **note** (`REVIEW_NOTES`, `_needs_review()`) is written to `report.csv` and
printed on the console like any other flag, but does not move the file. Both of
today's notes measure something real that is nonetheless not a reason to hold a
photo back:

- **Residual desk** is capped by its own probe. `residual_desk()` only looks 2%
  into each edge, deliberately — go deeper and it starts reading the print's own
  picture area, which is dark and often warm (probing 10% instead reports a
  "residual" on 25 of 32 crops, all of it photo). So the four photos that fired
  read 36 px and 57 px, which *are* the probe's ceiling on those axes: the
  measurement is saturated, not graded. Raising `--max-residual` past it would
  disable the check rather than relax it, and every one of those crops is a
  hairline of desk along one edge.
- **A clipped white reference** never actually broke the correction. The worst
  photo in the library blows 69% of its bright pixels and still keeps 103,000
  usable border pixels — 129× the 800 the measurement treats as too few — and
  lands on white 239.0. All six flagged photos landed within a point of target.
  The failure this guards against is real but nothing in the library reaches it,
  and it is a shooting fix (one stop down) rather than a processing one.

The near-miss band is narrowed rather than demoted, because it is the check that
caught both genuine problems. What changed is *when* it fires: a near-miss that
`align_multi()` levelled and cropped is a good multi-print result whether or not
the card guess was right (11 of them, all fine), while a near-miss **left whole**
has had no geometry applied at all — so if it really was one card badly fitted,
nothing downstream recovers it. The app warns by the same rule. `kind` still records `single?` either way, and
`aspect`/`fill`/`solidity` are now written to `report.csv` for near-misses
instead of only appearing inside the flag text.

Between this and the glare rescue in § 3, `chekis/main/` goes from 22 files in
`review/` to 3.

## The backs exception (not in the current code)

One batch contained the *backs* of cards as well as fronts. Documented in case it
comes up again:

- A back has **no white border** — the brightest thing is the silver instax band,
  which is not white. Anchoring on it as if it were blew the images out (desk
  reached 183 on the first attempt).
- There *is* white: a narrow paper sliver at the extreme outer edge, top and
  bottom. Measure it as the p98 of unclipped pixels in the outer 3% of the crop.
- That sliver is often **partly clipped** (3–11% of band pixels). So: cross-
  calibrate the target against the fronts (both are the same paper, measured the
  same way) — it comes out at 1.1333 linear, i.e. above clipping — then **do not
  iterate the white**. It can never reach an unreachable target and the loop
  diverges to 7–13× gains. Solve the white once, iterate the black only.
- Backs have almost no paper margin on their long edges, so those sides run
  straight from film to desk with nothing to crop to. What looks like a desk
  sliver there is usually the card's own film surface — check at pixel level
  before "fixing" it.
- There is no equivalent of the wide-border trick for orienting a back; it would
  need OCR or template matching on the instax band.

---

## Merging several shots of one layout (`tools/focusmerge.py`, *not* the pipeline)

A phone picks one focus distance for the whole frame. The desk is not perpendicular
to the lens, so a deskful of prints comes out crisp in a band and soft outside it,
and which prints land in the band changes shot to shot. On `002232944` /
`002255786` — the same thirteen prints, three rows, photographed twice seconds
apart — the first is sharp on row A and B1–B4, the second on B5 and row C. A1 is
2.5× sharper in the first (0.0402 vs 0.0161), C5 2.5× sharper in the second
(0.0478 vs 0.0193). Keeping either photo throws away a print.

`tools/focusmerge.py` combines them into one frame that is in focus everywhere,
and then a normal run treats that frame as an ordinary input. It is deliberately
**outside** the pipeline: it needs to be told that a set of files is the same
arrangement, which nothing in the folder records, and it must be run before the
colour pass rather than inside it.

```bash
python3 tools/focusmerge.py <shot1>.jpg <shot2>.jpg -o merged.jpg
python3 tools/focusmerge.py <shot*>.jpg --check        # align and report, write nothing
```

Four steps. The first file is the reference and keeps its framing, its dimensions
and its EXIF.

**1. Homography.** SIFT + RANSAC, the others onto the reference. This is the exact
model, not an approximation — the prints all lie on one plane — which is also why
the inlier count doubles as the "is this even the same layout?" test: the real pair
reaches 1996 inliers of 2530 matches at 0.73 px median reprojection, so
`MIN_INLIERS` = 60 refuses a stranger without coming near a real one. (Counted at
full size with 8000 features; the tool now looks for 4000 on a copy up to
`MATCH_SIZE` = 2048 px long.) Each point in the reference may be claimed by one match
only. Out of focus, hundreds of points look like the same corner of a card and agree
with each other on a view squashed into it, which could outvote the real one; with the
rule, three pairs of real strangers fell from 33–123 inliers to 7–8.

Prints lying on each other are not on one plane, and RANSAC settles on whichever height
has the most points. Seen from the side, the others can then be left further off than
glaremerge's flow reaches (`FLOW_MAX`), which reads as a print that moved: `152242224`
did. So the view is refitted by least squares to every match within `REFIT_PX` = 15 of
the first fit, which shares the error out between the heights.

**2. Local refinement.** The homography still leaves a smooth ~1.4 px residual —
lens distortion, which no projective transform can absorb, showing up here because
the two shots were framed at slightly different distances. This matters more than
its size suggests: the changeover between two focus zones is exactly where both
frames contribute, and blending frames a pixel apart *softens what it touches*,
which is the thing being fixed. Phase-correlate a 10×10 grid of tiles, drop the
ones with no answer (flat desk, weak peak, not fully covered by the other shot),
fill from the neighbours, smooth, and remap. The correction and the homography are
applied as one map, so the photo is resampled once (cubic), which keeps slightly more
detail than the two Lanczos passes it replaced. Skipping it costs B4 12% of its
sharpness; with it, the worst of the thirteen prints keeps **96.9%** of the best
single frame and the mean is **100.5%**.

**3. Exposure match**, in linear light, one gain per channel. Fitted on *low-passed*
copies of both frames (`GAIN_BLUR` = 8 px), which is not a detail: plain least
squares on the pixels is biased by the very thing this tool exists for. Where the
reference is sharp and the other frame soft the ratio reads high, where it is the
other way round it reads low, and the two do not cancel — the sharp frame carries
all the high-frequency energy the sum is weighted by. On a fixture built with a
known 1.06 stop between the frames, the pixel fit returned 0.904 where the answer
was 0.943; past the defocus scale both frames carry the same picture, so blurring
first leaves only the tone difference the gain is meant to describe. A pixel
crushed *or clipped in either frame* is dropped as well — one the brighter frame
blew out but the reference didn't reads as "this frame is darker here" when it is
only flat. That was worth three points of gain back while the fit ran on the
pixels; with the low-pass in front of it, it measures as nothing even on a frame
whose middle third is deliberately blown, and it stays only because it is correct
and free.

**4. Blend.** Per-pixel sharpness (`SHARP_WIN` = 41 px box on the squared Laplacian
of **log** luminance — the log makes it contrast-relative, so a small exposure
difference cannot decide which frame is "sharper"), softmaxed with
`BLEND_SHARPNESS` = 12, and then the *decision* is blurred with `BLEND_SIGMA` = 25
before it is applied, so the changeover happens over hundreds of pixels and no seam
can land on a card edge. Checked at 1:1 on the B4/B5 signature ink, where a seam or
a doubled stroke would be obvious.

`BLEND_SIGMA` does cost something, and the trade is worth stating rather than
assuming. A hard per-pixel pick measures *slightly sharper* on the real pair — the
worst print keeps 97.7% of the best frame against 96.3% — because the tie band goes
to one frame outright instead of a mixture. What it also produces is a patchwork:
2.4% of pixels differ by more than 4/255 from the smoothed version, in blobs that
follow pixel-scale noise in the sharpness measure and nothing about the photograph.
Sharpness is not the only thing being preserved. Which frame a pixel comes from
should be a property of the region, and at pixel scale the two frames' grain and
whatever sub-pixel misalignment survives step 2 get interleaved instead.

### The one silent failure: a print that moved

Everything above is a global alignment. A print nudged between shots lands in two
places at once and blends into a ghost — and every other number in the report still
looks fine, because the other twelve prints did line up. So it is checked for.

The check cannot be "where do the frames disagree": they are *supposed* to
disagree, that being the focus difference. Blurring both past their defocus and
measuring the leftover as |ΔI| / |∇I| was tried first and reported five moved
regions on a pair where nothing moved — defocus at this scale is not fully gone at
any blur that leaves the picture intact.

What works is the tile shifts step 2 already measures. A moved print disagrees in a
way the optics cannot: it sits off the smooth residual field every other tile
shares. Fit a **cubic** surface in x and y to the tile shifts, refit twice without
its outliers so one moved print cannot bend the surface toward itself and hide, and
flag whatever is left more than `MOVE_TOL` = 3 px off it. Cubic because the dominant
cause is radial distortion, whose displacement goes as k·r²·r — third order, not
second; fitting the real pair's 84 measured tiles leaves 1.89 px at first order,
1.58 at second and **1.22 at third**, so the tolerance clears the honest scatter by
2.5×. Moved tiles are excluded from the correction field as well as reported: the
correction is a rubber sheet, and bending it to follow one print would drag that
print's neighbours off alignment chasing something that is no longer there.

A false alarm costs a look at the photo; a missed one costs a ghost nobody sees.
That asymmetry is why the tolerance sits where it does.

### Adopting a merge into a batch

A batch is exactly the loose image files in its folder — `run()` does one
non-recursive `os.listdir` — so `balanced/`, `review/` and a `raw/` subfolder are
all invisible to it. That is the mechanism for retiring the originals: move them
into `<batch>/raw/` and the batch holds the merge in their place.

It matters that they *are* retired. Left loose, the same thirteen prints get
balanced three times, and — the part that reaches other files — that one shoot
gets three votes in the folder-wide desk median every subsequent run draws its
target from. On `chekis/main` the swap moved the target from
`[60.8, 41.1, 29.6]` over 117 files to `[60.8, 41.0, 29.6]` over 116: a tenth of
a level on green, which is the size of effect to expect and the reason to keep it
that way.

Two things that do not take care of themselves:

- **Nothing prunes an output whose source has left.** The originals' files stay
  in `balanced/` and their rows vanish from `report.csv`, so delete them by hand
  as part of the move.
- **The merge must not reuse the reference's filename.** `balanced/` is consulted
  by filename to decide what is already done, so a merge named after its
  reference is read as already processed and skipped without a word. `.MERGE.jpg`
  in place of `.MP.jpg` keeps the reference's timestamp — which is also what its
  EXIF now says — while staying a distinct name.

### On the phone: `focusmerge.html`

A page of its own, not a mode inside `checleaner.html`, and the reason is
measured rather than stylistic. That app does all its work on a 1100 px analysis
copy, and **defocus does not survive the trip**. Scaled down, the two shots stop
being distinguishable:

| analysis size | A1 ratio | C5 ratio | median over 13 | prints under a 1.3× ratio |
|---|---|---|---|---|
| 3379 (full) | 2.50 | 2.47 | 1.85 | **1 of 13** |
| 1400 | 1.62 | 1.95 | 1.44 | 5 of 13 |
| **1100 (the app's)** | 1.40 | 1.66 | 1.28 | **7 of 13** |
| 800 | 1.18 | 1.33 | 1.16 | 10 of 13 |

The one thing sharing the app would have bought is the one thing that cannot be
shared. Computing the weights on that frame and upscaling them — the obvious way
to make this affordable on a phone — drops the worst print from 96.3% to 69.8%.

What *can* be cheap is the decision **grid**: measure sharpness at full
resolution, then reduce it. On the desktop tool, computing the weight map at
275 px moves the worst print by 0.2 points. So the expensive half runs on every
pixel and the cheap half does not, which is what keeps a merge inside about
200 MB for two 12 Mpx frames.

**ORB, not SIFT.** SIFT cannot be written in a page of this size; ORB is FAST
corners plus a steered binary descriptor, and on the reference pair it registers
*better* — 0.78 px median residual against SIFT's 0.88, at an eighth of the cost.
Three things about it are worth knowing because each cost a bug:

- FAST-9's compass pre-test needs **two** of the four points to agree, not three.
  Three is the FAST-12 rule, and it rejects the corner of a square outright — a
  drawn square returned no corners at all.
- The sub-pixel peak is a **3×3 weighted centroid**: 0.08 px mean error against
  known shifts, 0.24 px worst. A 5×5 window is more than twice as bad (0.20 /
  0.51) because it reaches into the correlation peak's asymmetric side lobes. A
  parabola is comparable but divides by a curvature that can vanish, and its
  textbook form is easy to write with the sign inverted — which reads as every
  half-pixel shift coming out a whole pixel wrong.
- **ORB tolerates far less defocus difference than SIFT.** It matches a pattern
  of pixel comparisons, and a razor-sharp patch does not produce the same pattern
  as a heavily blurred one. Measured on the fixture, the page registers up to
  about a **5× sharpness ratio** between frames and refuses past it; SIFT still
  merges at 26×. The reference pair sits at 2.5×, so this is head-room rather
  than a wall — and past the limit the page *refuses* rather than merging frames
  it failed to line up, which is the part that matters and is pinned by a test.

**The warp is one pass, not two.** Python warps by the homography and then remaps
by the refinement; a hand-written warp composes them and samples once. It must be
**bicubic**: measured on the reference pair, bilinear throws away **10.8%** of the
sharpness the page exists to preserve, while bicubic sits within 3% of Lanczos.

**The Laplacian needs its pre-blur, and this is the one to remember.** Undefocused,
the pixel-scale term is *noise*, which every frame carries equally — so an
unblurred Laplacian adds a constant to both and squeezes the ratio the blend
decides on toward 1. Worse, it is not even constant: a frame resampled into the
reference's grid has had its noise smoothed away, so the reference wins on grain
alone. Leaving it out put the split at 72/28 where it should be 60/40 and cost
the worst print 22%.

**The movement check needed a rule the desktop tool does not.** Thirteen
near-identical cards give a tile several plausible correlation peaks, and six of
them came back 8–49 px out on a desk where nothing had moved. Response cannot
separate those from good tiles — they scored 8.2–22.6 against 9.9–95.5, which
overlaps far too much to threshold. What separates them is *company*: a print is
582 × 923 px against a 256 px tile, so a moved one takes several adjacent tiles
with it and they all report the same displacement, while a wrong peak is alone
and agrees with nobody. An outlier is movement only if a neighbour is also out
and shifts the same way; otherwise it is merely unreliable, dropped from the
field it would have distorted and not announced as something it isn't.

The result: the page keeps **95.7%** of the best frame on the worst of the
thirteen prints and 99.9% on average, against the desktop tool's 96.9% and
100.5% — on a different feature detector, a different FFT and a different
resampler.

`tools/webfocus.py` drives the page headlessly, the way `tools/webdetect.py`
drives the app. `?debug` on the URL makes it retain the aligned frames and the
decision grid for calibration; without it they are released with the merge,
because they are the largest thing on the page.

### Limits

- **The prints must not move.** The camera may move freely; that is what step 1 is
  for. This is checked, not assumed, but the check is a warning and not a refusal.
- **Merge before balancing, never after.** The colour targets are library-wide and
  the merge is anchored to the reference frame's tone, so the merged file measures
  like any other photo of that desk. Balancing two frames separately and merging
  afterwards would blend two different corrections.
- **N frames, not just two.** The code takes any number; only two have ever been
  shot.
- **Nothing here is ported to `checleaner.html`.** The app sees one photo at a time,
  like desk matching (§ 2).

---

## Removing reflections (`tools/glaremerge.py`, *not* the pipeline)

Prints are glossy, so a shot from straight above usually carries a streak of lamp,
and one from the side that avoids it has the desk leaning away. But a reflection
belongs to the camera position rather than the print: move the phone and it lands
somewhere else. Three or four shots from different places hold a clean view of
every spot between them.

```bash
python3 tools/glaremerge.py <shot*>.jpg -o merged.jpg
python3 tools/glaremerge.py <shot*>.jpg --check        # report, write nothing
```

A side tool for the same reasons as focusmerge, used and adopted the same way. It
borrows focusmerge's `align()` and none of its blend, because they want opposite
things: lit-up gloss is the sharpest thing in the frame, so a sharpness pick
*chooses* the glare. Shots may be at any angle and any way up. If nothing glares
and the point is focus, use focusmerge.

**1. Straighten.** Card borders are found as line segments with paper on one side
(which drops the wood grain: plentiful, dead straight, and not parallel to the
cards) and a camera *rotation* is fitted that makes them horizontal or vertical.
Mapping two vanishing points to infinity does nearly the same, but leaves the ratio
of height to width free; a rotation keeps a print 54 × 86. It needs the focal
length, which EXIF has. Without it 24 mm is assumed and the tool says so. On the
eleven real shots 74–88 % of segments end up within a degree of square.

**2. Reference.** The shot nearest straight-on, so the least is resampled. Shots
within `REF_TIE` = 1.5° are equally good and the first given wins, which also picks
which way is up.

**3. Parallax.** Overlapping prints sit at different heights, so off-axis they slide
against each other by up to ~7 px. That is neither a homography nor a smooth field,
and focusmerge's movement check reads it as nudged prints. Dense optical flow takes
the median residual from as much as 1.6 px to about 0.3. It is measured on
glare-free pixels only and *carried in* under a reflection from ever wider
surroundings; letting it fall to zero there put waves in the straight edges of
pictures. The flow is also wrong for some way *around* a blown streak, so
`FLOW_MARGIN` = 33 px of its surroundings are distrusted too — blown only, since the
same margin round every faint veil left a dark picture's edge no evidence and it bulged (on a drawn 3 px shift, the worst error
under the streak went from 3.8 px at a 9 px margin to 1.6).

**4. Lighting.** One stiff cubic surface per shot, fitted so outliers don't count.
Falloff and the phone's own shadow span the desk; sheen spans a print. An 80 px
local match evened out a whole print's sheen as if it were lighting, and hid it from
the next step.

Whether a print *moved* is asked after this, and cannot be asked of glare-free
pixels only: a moved print differs from itself as much as a streak does, and would be
masked out along with it. Instead the shifted tiles must touch. A nudged print takes
a patch of them (14 in the test); streaks upset 3 at most on the real shots.

**5. What is a reflection.** The *darkest* shot of a spot is the clean one, and
anything more than `GLARE_FLOOR` + `GLARE_TOL` × that away is reflection. Not the
median: with three shots, two glaring on one spot is ordinary. The exception is when
the next two up agree with each other, and then the dark one is the odd one out —
the phone's own reflection blocking the room, or embossed border that is dimmer
between its sparkles. Agreement has to be `AGREE_MIN` px across, since two streaks
that cross in brightness match along a line. The outvoted shot is kept out of the baseline
to `AGREE_RIM` around the patch as well, or at the rim, where it is only just dark
enough to pass, it makes the clean shots look like glare. The vote and any faint excess are judged
on a blur wider than defocus (`REGION`): up close a sharp shot differs from soft ones
just as if it were at fault, and three soft shots outvoted the sharp one's
handwriting stroke by stroke.

**6. Choose.** In strict order: least reflection, then least glitter, then best
focus. *Glitter* is the focus rule run backwards on bare paper: a border lit at a low
angle sparkles without getting much brighter, so step 5 passes it, and clean paper
has no detail to show. Clean paper measures 0.003–0.03 and glitter 0.1–1.7, hence
`GLITTER_FLOOR` = 0.03; set lower, it starts preferring the *blurrier* shot around
handwriting. Ink is masked out by colour for the same reason: in a blurred shot thin
strokes melt into the paper, and then the sharp shot looks like the glittering one.
Inside the pictures a shot is instead trusted less near its *own* large reflections
(`HALO_*`): the phone and hand reflect beside the lamp as bands too faint for step 5,
and where the merge switched shots partway across one, its outline showed on a plain
backdrop. Not on the border, where it cost captions their sharpest shot.
The order is enforced by the caps (`GLARE_COST × GLARE_CAP` >
`FOCUS_CAP` + the larger of `GLITTER_CAP` and `HALO_COST`), because a blown streak is perfectly smooth and the
glitter rule votes for it.

**The desk is the exception to all of step 6.** Wood has a broad sheen that differs
between shots, and picking a winner spot by spot outlined every patch of it, so the
desk looked wet in blotches that no shot has. It needs to look even, not to be
reflection-free, so outside the prints (`_desk`) the shots are blended over
`DESK_SMOOTH` = 80 px (`_even_weights`) and each fades out before its own edge.

Wood with prints on every side has a picture's outline, so there the colour decides:
an enclosed gap is desk if `DESK_ALIKE` = 0.7 of it is within `DESK_SIGMA` = 2 spreads
of the open desk's colour. The two real gaps score 0.99; the highest picture of that
size in eight real sets scores 0.31. That margin depends on a clean sample of wood. It is
taken within `DESK_REACH` = 100 px of the prints and then trimmed (`DESK_TRIMS`): with the
floor past the desk's edge left in, a black shirt scored 0.94, and where the floor was too
much of the frame to trim away, black backdrops scored up to 1.00. It also depends on
every print's outline being whole, so paper is judged against the paper near it (`_paper_white`), not one white for a frame whose light falls off.

Two rules cover what borders do that pictures don't. A dark line thinner than `CRACK`
is not a clean view, unless it is coloured like ink: the crack between two prints is
wider from one side, and made the shots that couldn't see into it look lit. And
`sparkle` counts light *above* the paper's own level, which works through handwriting,
where the glitter rule has no bare paper to look at.

What it cannot vouch for, it says: glare present in every shot, area only one shot
covers, and prints that still don't line up after step 3. What it can't see is a faint
*veil* that all but one shot share. Where that one is usable its true colour comes
through, and where its own streak is in the way the veiled ones fill in, so a dark
backdrop can change shade partway across. More angles are the cure.

Everything is decided on 2000 px copies and applied at full size. Four 12 MP shots
take about 4 s and 2.3 GB at peak.

### On the phone: `glaremerge.html`

Not a port. The page runs `tools/glaremerge.py` itself in Pyodide, which is Python, numpy
and OpenCV built for the browser. focusmerge could be rewritten by hand; this rests on
SIFT, dense optical flow and a line detector, and on some sixty constants that would need
calibrating a second time and then again after every fix. So the page and the tool cannot
drift. What it costs:

- **A 14 MB download**, once. The service worker keeps it, so later merges work offline.
- **Time.** 7–10 s for three or four shots on the Mac that takes 4 s natively, once Python
  has loaded, which starts when the page opens. A phone is slower; it has not been timed
  on one. `tell` in `merge()` is there so the page can say what it is doing.
- **Memory.** Three workers take 2.2 GB between them for three 12.5 Mpx shots, 2.8 for
  four. Past 52 Mpx in total the shots are scaled down together, and the page says so. If
  memory still runs out it goes to the next of `PLANS`: fewer workers first, then fewer
  pixels. A phone may instead close the page without a word, so a note is kept while a
  merge is on screen, and finding it on the next visit moves a plan down for good.

**Its own OpenCV.** Pyodide's is compiled for size, without vector instructions, and on it
a merge takes 2.3 times as long. `tools/build_opencv.sh` builds the one in `web/`: the same
source, optimised, and only the modules needed, so a smaller download too.

**A team of workers.** Python in a browser has no threads, so three web workers each run
the whole of `merge()` on the same numbers. In a `TEAM`, `_each` does only the shots that
are this worker's and `_by_rows` only its rows, and they swap what they made. Code outside
those runs in all of them, so it must not depend on which worker it is in. The photo is
the same to the byte however many there are, and a test pins that. A worker has to stop
mid-Python and wait, which takes Chrome 137; anything older gets one worker. Four were no
faster than three.

Some things in the tool are the way they are for this. A disc is dilated as a set of boxes
(`_each_box`): same bytes, and half the time in a browser went on discs. And `_descend` is
scipy's Nelder-Mead written out, which saves a 14 MB download. Both are pinned to the
originals by tests. Keypoints come from a copy half the size focusmerge uses, and the
rough first look for glare and the desk mask are worked out at half size. Arrays are
dropped as soon as they are finished with, since each worker holds its own.

SIFT in quarters, to share one frame between workers, was tried and dropped: two different
layouts then agreed on 63 points where they had on 47, and 60 passes for the same layout.

The answer is the desktop's but not its bytes, since OpenCV is 4.11 there. On the three
sets of 2026-12-26 the shots' shares agree to a point and the mean difference is 1.2–2.0
levels of 255.

---

## Verifying a change

Measure, don't eyeball. This reproduces the numbers quoted in `docs/HISTORY.md`:

```python
import glob, numpy as np
from PIL import Image
from scipy.ndimage import uniform_filter

def meas(f):
    im = Image.open(f); im.thumbnail((1400, 1400))
    a = np.asarray(im).astype(np.float32)
    lum = a.mean(2)
    m1 = uniform_filter(lum, 9)
    sd = np.sqrt(np.maximum(uniform_filter(lum * lum, 9) - m1 * m1, 0))
    w = (lum > np.percentile(lum, 80)) & (sd < np.percentile(sd, 25)) & (a.max(2) < 250)
    d = lum < np.percentile(lum, 0.5)
    return np.median(a[w], 0), a[d].mean(0)

ws, bs = zip(*(meas(f) for f in sorted(glob.glob('FOLDER/balanced/*.jpg'))))
ws, bs = np.array(ws), np.array(bs)
print('white', np.round(ws.mean(0), 1), 'sd', np.round(ws.std(0), 2))
print('black', np.round(bs.mean(0), 2), 'sd', np.round(bs.std(0), 2))
```

A healthy batch: white ≈ 239–240 on all three channels with sd ≈ 1–2, black ≈ 2–3
with sd < 1. If sd on white exceeds ~3, something regressed.
