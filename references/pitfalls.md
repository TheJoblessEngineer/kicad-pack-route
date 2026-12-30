# Pitfalls found while stress-testing this method

Six real bugs/gotchas, each found by building a test board designed to
expose that failure class, then independently verifying with `kicad-cli
pcb drc` (never trusting a script's own self-reported result). Read the
relevant section before you hit the situation it describes.

## 1. Footprints anchor at pin 1, not their geometric center

Many footprints - axial diodes/resistors, polarized radial caps, pin
headers - anchor at pin 1, not their courtyard's geometric center.
Offsets are frequently **asymmetric**: e.g. an axial diode's real offsets
might be `l=-1.4, t=-1.6, r=11.5, b=1.6`. Matters most for rotation: a pin
header's pins can run along Y at angle=0 (not X, as it looks unrotated),
silently turning the "thin horizontal strip" you expected into a "tall"
footprint before you've even rotated it. The failure is quiet - no crash,
just real courtyard-overlap DRC violations that don't show from eyeballing
a render.

**Fix, already in `scripts/pcb_helpers.py`:** never derive a rotated
footprint's half-width/height by hand. Always call `rot_offs(ref, angle)`
(rotates the actual footprint, measures real courtyard, restores prior
orientation) and place from the real returned edges via `place_edge`.
Stress-tested on a board built to include this class (THT/SMD mixed
H-bridge: pin-1-anchored TO-220, axial diode, radial cap, asymmetric
terminal block, a header that flips wide/tall on rotation) and
generalized with zero special-casing needed.

## 2. Don't hand-place clusters relative to each other "by eye"

`place_row`/`place_col` make placing parts WITHIN a cluster safe, but
it's easy to position cluster B relative to A with a coordinate picked
because it "looked about right" instead of chaining off A's real returned
edge. This recreates, in miniature, exactly the blind-coordinate risk
this method exists to avoid - an easy trap precisely because place_row/
place_col feel safe once you're using them. Produced 2 real courtyard
overlaps on a 3-sub-cluster MCU breakout, caught only by DRC.

**Fix:** always chain a new cluster's start off the real edge values the
previous `place_row`/`place_col` call returned, never a number picked
from a render.

## 3. 2D grid tiling needs a bigger gap than a 1D chain

`place_row`/`place_col`'s default `GAP=2.5mm` was tuned on 1D chains (at
most 2 neighbors per part). A repeated sub-circuit tiled in both rows AND
columns gives interior cells 4 neighbors - real congestion a 1D-tuned gap
doesn't account for.

Found on a 16-channel LED grid: the same gap left exactly 1 net
unroutable, reproducibly, in an interior cell. Widening ~25% (6.0/4.0mm →
8.0/6.0mm) fixed it cleanly.

**Fix:** use `place_grid`, which defaults to `GRID_GAP_X=8.0`/`GRID_GAP_Y
=6.0`. If an interior cell still fails to route, widen further rather
than assuming a fluke - congestion scales with neighbor count, so a
denser grid may need even more room.

## 4. A copper zone can silently fill to 0mm² with DRC reporting clean

When multiple independent non-GND nets (several power rails) each get a
*full-board-outline* zone on the *same* inner layer, only the **first**
zone added actually fills with copper - the rest exist as zone objects
filling to exactly 0mm². `kicad-cli pcb drc --severity-all` does **not**
flag this (0 violations reported while 3 of 4 power-rail zones were
empty) - only caught by directly inspecting `zone.GetFilledPolysList(
zone.GetLayer())` for an empty result.

**Fix:** give each net its own LOCAL, non-overlapping zone outline sized
to just that rail's cluster, rather than sharing the full board outline.
A single net with no competition on that layer (typically GND) is fine
with a full-board-outline zone - this only bites when multiple *different*
nets compete for the same inner layer.

**Mandatory whenever a board has >1 non-GND net sharing an inner-layer
pour:** after filling zones, loop `board.Zones()` and check each `GetFilledPolysList(layer).IsEmpty()` is `False`. Don't rely on DRC alone.

## 5. Tight compaction can make Freerouting neck a track below the board's own minimum width

Found on a mixed THT/SMD H-bridge, routed with every net on Freerouting's
default class (0.2mm, = the board's configured minimum): independent DRC
found 4 real `track_width` violations - 0.07-0.28mm stub segments at
0.12-0.15mm. Freerouting's own run summary ("0 incomplete, 0 clearance
violations") never flagged it. Reproduced on a second run, ruling out
one-off randomness.

First guess - "near the board's one fine-pitch SMD IC" - was **wrong**,
checked by measuring real pad sizes: both affected nets neck down next to
large THT pads (TO-220 legs, an 0805), not the SMD IC. Real cause, same as
GND thermal-relief starving (`references/gnd_plane.md`): `compact_board`'s
default `clearance_mm=0.3` leaves too little room for a full-width trace
past a large pad squeezed between others. Recompacting at `0.6` alone
made all 4 violations disappear.

**Three independent, validated fixes:**
1. Loosen `compact_board`'s `clearance_mm` (e.g. 0.5-0.6) - costs area,
   fixes the whole board at once, no need to know affected nets upfront.
2. Give the specific affected net(s) an explicit `net_currents` entry -
   free, but you need to already know which nets (i.e. run DRC once).
3. `pcb_helpers.auto_net_currents(board, net_currents=...)` - fills a
   nominal default into every OTHER net upfront, free, no DRC-first step.

See `references/trace_widths.md` for the full before/after numbers.
Whether or not you fix it proactively, always check for `track_width` in
step 10's DRC pass - real, not cosmetic, and invisible in Freerouting's
own run summary.

**Tried and reverted: making fix 3 unconditional inside `route_with_
gnd_plane` (calling `auto_net_currents` automatically whenever the
caller passes `net_currents=None`), to make the safer behavior the
default instead of opt-in.** This made things WORSE on direct testing,
not better: with no real values supplied, `auto_net_currents` gives
*every* net - including GND and the actual power rails - the same
nominal 0.1A-derived width class, which is narrower than whatever width
Freerouting's own shared `kicad_default` class was already giving those
specific nets. The result traded 3 `track_width_violations` on one
minor net for 10 `unconnected_pads` plus `track_width_violations` on
GND and a real power rail - a straightforwardly worse board. This is
exactly the misuse the function's own docstring already warns against
("NOT a substitute for setting real currents on real power/switch
nets") - it just turns out that warning matters even as an *automatic*
default, not only when a caller manually forgets to pass real values.
`auto_net_currents` stays correct and useful, but only when the caller
has ALREADY put real values into `net_currents` for the nets that
actually need them - it cannot safely be forced on blind.

## 6. `net_currents`/`auto_net_currents` crashed on any net name needing DSN quoting

KiCad's Specctra DSN export wraps a net name in double quotes, as a
SINGLE token, whenever it contains a space or parenthesis - e.g.
`(net "A0 ADC1"` or `(net "Net-(J1-Pin_2)"` - but leaves a plain
alnum name like `GND` unquoted. `route()`'s width-class injection code
used to split a DSN class's member list on plain whitespace
(`members_text.split()`), which silently broke a quoted multi-word net
into multiple garbage tokens that could never match a `net_currents`
dict key. The result was a hard `AssertionError: nets not found in
default class: [...]` any time `auto_net_currents` (which targets
*every* real net) ran on a board with schematic-imported or
auto-generated net names - common, not exotic: `"A0 ADC1"` and
`"Net-(J1-Pin_2)"` both showed up on an ordinary Class-D amplifier test
board.

**Fix, already in `scripts/route_freerouting.py`:** a quote-aware
tokenizer (`re.findall(r'"[^"]*"|\S+', members_text)`) that treats a
quoted segment as one token, plus a `dsn_quote()` helper that applies
the same character-set rule when *writing* new class-member lists.
Verified end-to-end: `auto_net_currents` + `route()` on the same
Class-D board that used to throw now completes cleanly.
