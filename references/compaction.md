# Why a compaction pass is needed even when topology grouping is correct

`references/topology_first.md` covers *grouping quality* — cluster by real
circuit stage, not reference-number prefix or raw net-adjacency. That alone
isn't sufficient: re-checking a boost-converter repack whose grouping was
ALREADY stage-correct (power-in/out, linear 9V supply, PWM controller +
timing, gate driver, power stage) still packed at only 20.6% efficiency
(courtyard area ÷ bounding-box area) vs. the original's 43.5% — half the
board was dead space. The root cause is the *tiling* step, not grouping:
`place_row`/`place_col` cascade left-to-right/top-to-bottom with fixed
margins and never reclaim space a neighboring cluster left unused — an
ordinary 2D bin-packing problem sequential tiling doesn't solve by itself,
however well the parts were grouped going in.

## The fix: `compact_board`

A post-placement "gravity settle" pass (`scripts/pcb_helpers.py`): nudge
every footprint toward the board's min-x/min-y corner, one small step at a
time, stopping right before its real courtyard would come within a
clearance margin of another part's — repeated in full passes until nothing
moves. It doesn't replan grouping, only squeezes out what row/col tiling
left behind.

### Validated on 5 real boards (16-47 parts), all independently DRC re-checked after routing

| Board (parts) | Original area | Topology-grouped, pre-compaction | After `compact_board` + route |
|---|---|---|---|
| Boost converter (16) | 5,579 mm² | 7,524 mm² (+35%) | **3,659 mm²** (−34% vs. original) |
| SCR controller (43) | 6,066 mm² | 10,338 mm² (+70%) | **7,978 mm²** (+32% vs. original) |
| Power-supply power stage (47) | 11,477 mm²¹ | 16,407 mm² (+43%) | **11,925 mm²** (+4% vs. original) |
| Class-D amplifier (38) | 13,250 mm² | 20,310 mm² (+53%) | **14,263 mm²** (+8% vs. original, but see aspect-ratio note below) |
| Power-supply control stage (27) | n/a² | 8,536 mm² | **6,570 mm²** (−23% vs. pre-compaction) |

¹ Original is a 2-board panel (power stage + a separate logic board) vs. the
repack's single board — not a perfectly fair comparison, just the closest
baseline available.
² Original was an unrouted WIP snapshot (74 unconnected nets) — no fair
"finished board" baseline exists, so only the before/after compaction change
is reported.

All 5: Freerouting reported 0 unrouted/0 violations, and an independent
`kicad-cli pcb drc --severity-all --format json` run confirmed 0 unconnected
nets and 0 real electrical/mechanical violations in every case. Every
violation found was cosmetic (silkscreen text now overlapping since parts
sit closer, or library metadata warnings) — fix by nudging reference-text,
not a layout problem.

## Limitation 1: closes the gap, doesn't always fully close it

3 of 5 boards landed within ±8% of the original's area, one beat it by a
third. The densest board (43 parts) cut its excess roughly in half (+70% →
+32%) but didn't fully close it — expected, not a sign the pass is broken.
`compact_board` is a single-direction (-x then -y), order-dependent local
heuristic: with few parts it settles close to the true packed optimum; with
many mutually-blocking parts, a part that would shrink the board if it moved
toward a *different* corner first never gets that chance — a known
local-minimum risk of gravity-settle algorithms generally, not unique to
this implementation.

**Tried since, and it works:** `compact_board_best` (`scripts/pcb_helpers.py`)
runs `compact_board` for every combination of 4 corners (-x/-y, -x/+y,
+x/-y, +x/+y) and 3 footprint orders (board's own order, largest-courtyard-
first, smallest-first — the same "process the biggest item first" idea
classic bin-packing heuristics use), 12 combos total, restoring positions
between attempts and keeping whichever gives the smallest final footprint
bounding-box area. Re-tested on the same boards plus board4 (43-part SCR,
38-part Class-D, the power-supply stages, and board4's H-bridge):

| Board | `compact_board` (single corner/order) | `compact_board_best` (best of 12) |
|---|---|---|
| Boost converter | 2,501 mm² (already the winner) | 2,501 mm² (tied — no loss) |
| SCR controller (43 parts) | 6,260 mm² | **5,650 mm²** (−10%, `max_min`/smallest-first) |
| Class-D amplifier | 11,275 mm² | **9,110 mm²** (−19%, `min_min`/largest-first) |
| Power-supply power stage | 9,750 mm² | **7,721 mm²** (−21%, `min_max`/default) |
| Power-supply control stage | 5,028 mm² | **4,134 mm²** (−18%, `max_max`/smallest-first) |
| H-bridge (board4) | 2,069 mm² | **1,376 mm²** (−33%, `max_max`/smallest-first) |

5 of 6 boards improved (10–33% smaller), the 6th tied exactly —
`min_min`/default (the plain `compact_board` default) is always one of
the 12 combos tried, so best-of-12 is never worse, only costs ~12x
`compact_board`'s own runtime (a few seconds total even on the densest
board here, negligible next to Freerouting's own routing time). Re-routed
and independently DRC-verified the H-bridge result (the biggest winner)
end to end with a GND plane via the normal `route_with_gnd_plane` recipe:
`clean: True` at 0.3mm clearance, no escalation needed. (A different,
more aggressive manual test of the *same* tighter packing — different
`net_currents`, bypassing the clearance-escalation schedule — did leave
one pad genuinely disconnected, a reminder that a smaller board is still
subject to the real room-constrained GND risk `references/gnd_plane.md`
already documents; the schedule in `route_with_gnd_plane` exists for
exactly that case.) Still the same single-direction local heuristic
underneath, just given 12 tries instead of 1 — it does not turn
gravity-settle into a true optimum solver, and winning combos vary
unpredictably per board (no single corner or order wins consistently, so
all 12 have to actually be tried, not guessed). `route_with_gnd_plane` now
calls `compact_board_best` internally by default.

### Going further: `n_random` — real extra gains, with a real extra risk

`compact_board_best(..., n_random=20, random_seed=...)` adds that many
extra attempts with a fully random footprint order and random corner, on
top of the 12 deterministic combos — the same "random restart" idea that
escapes local optima in classic bin-packing/placement heuristics. With
`n_random=20`:

| Board | best of 12 | best of 12 + 20 random |
|---|---|---|
| SCR controller (43 parts) | 5,650 mm² | **5,165 mm²** (a further −8.6%, −17.5% total) |
| Class-D amplifier | 9,110 mm² | **8,452 mm²** (a further −7.2%, −25.0% total) |
| Power-supply power stage | 7,721 mm² | **7,613 mm²** (a further −1.4%, −21.9% total) |
| Control stage / boost / H-bridge | — | 0% further (already at local optimum) |

Only the 3 denser/larger boards (38-47 parts) gained anything; the 3
smaller ones (15-27 parts) found nothing further. It's also stochastic —
a different seed, or fewer random attempts, can miss the gain entirely
(at `n_random=10` on the same seed, Class-D found none of its −7.2% —
the winning attempt was #13). And it costs real wall-clock time that
scales with board size, not a flat per-attempt cost: `n_random=20` took
5.4s total on a 15-part board but 79s on the 47-part one.

**The more important finding:** on a board that also gets a GND plane,
a smaller board from `n_random` is not free — it can cost the plane the
room it needs. Re-routing the SCR controller's `n_random=20` result
(5,165 mm²) through the normal GND-plane recipe left real island splits
not just at 0.3mm, but at 0.6mm AND 0.9mm — `route_with_gnd_plane`'s
*entire* default `clearance_schedule` failed to reach `clean: True`,
where the SAME board (packed by the 12-combo search alone, no
`n_random`) reached `clean: True` on the very first 0.3mm attempt. This
is why `n_random` is NOT wired into `compact_board_best`/the default
pipeline directly — it actively trades away the margin that escalation
relies on, and a quick re-check showed why: raising `compact_board`'s
own `clearance_mm` for that SAME frozen random layout (0.5mm and 0.6mm,
tried directly, not through escalation) still left islands — the problem
isn't footprint-to-footprint spacing on that one frozen layout, it's the
*shape* of the gaps a random order happens to create, which a uniform
clearance bump doesn't reliably fix. A cheap pre-routing proxy for "will
this leave islands" was also tried (checking whether a bare pre-route
zone fill splits into multiple outlines) and found useless — before any
tracks exist to create a chokepoint, the fill is always one piece, so
there is no way to screen candidates without actually routing them.

**Fixed properly: `compact_board_candidates` + `apply_candidate` +
`route_with_gnd_plane(n_random=...)`.** Instead of freezing one random
layout's positions, `compact_board_candidates` ranks every corner/order/
random attempt by area and hands back the *recipe* (corner + the exact
footprint order used, not frozen coordinates) for each one.
`apply_candidate` replays that recipe at any `clearance_mm` - so the same
winning random attempt can be re-compacted looser, not just reused as-is
with a hopeful wider DRC check. `route_with_gnd_plane(n_random=N,
max_extra_candidates=K)` uses this to try the K smallest candidates
(deterministic or random, whichever rank smaller), each against the
*full* `clearance_schedule`, before falling back to the plain, loosest
`compact_board()` baseline as the guaranteed-last attempt — so turning
`n_random` on can only help or tie, never leave the board worse than
leaving it off, just slower (up to `K+1` full clearance-schedule's
worth of route+DRC cycles in the worst case).

Note this fallback target changed after a later finding (see "Going
further still" below): it used to be the smallest *deterministic*
("best of 12") candidate, on the assumption that one was always safe
even if a random one wasn't. That assumption turned out to be false —
the plain baseline is now the only candidate this method treats as
guaranteed-safe, for both `n_random=0` and `n_random>0`.

Re-tested the SCR controller this way (`n_random=20, random_seed=42,
max_extra_candidates=3`): the smallest random candidate (ranked
5,165 mm² at 0.3mm) failed clean at 0.3mm as before, but re-compacting
that SAME candidate at 0.6mm via `apply_candidate` (not just reusing its
0.3mm positions) came back `clean: True` at **5,139 mm²** — 9% smaller
than the safe default's 5,650 mm², and the fallback candidate was never
even needed. The lesson isn't "random compaction is unsafe" so much as
"a frozen layout checked at one clearance is unsafe, but the SAME
candidate re-compacted at a looser clearance can be both smaller and
safe" — which is exactly what escalation was already for, just applied
per-candidate instead of only to the single default one.

## Going further still: the "best" candidate isn't always the safe one

`compact_board_best`'s smallest-area result is a packing win, not a
routing guarantee — found the hard way on the Class-D amplifier. Its
"best of 12" candidate (9,110 mm², the same 19% area win reported above)
failed EVERY clearance in `route_with_gnd_plane`'s default schedule: at
0.3mm, a real unconnected pad plus a zero-area GND zone; at 0.6mm and
0.9mm, Freerouting itself timed out rather than finishing in either
success or failure. ~12 minutes of compute, total failure. The SAME
board's plain, loose `compact_board()` baseline (11,275 mm², no fancy
search) routed clean in 62 seconds.

Two consequences, both acted on:

1. **A routing timeout used to crash the whole pipeline** — `route()`'s
   Freerouting subprocess has a timeout (previously hardcoded at 300s,
   now a `timeout=` parameter), and exceeding it raised an uncaught
   `subprocess.TimeoutExpired`. Fixed: `_attempt_clearance` now catches
   this and reports the attempt as a normal failure (DRC-shaped, with a
   `timed_out: True` flag), so the existing clearance/candidate
   escalation logic moves on instead of taking the whole call down.
2. **The "safe fallback" was the wrong candidate** — `route_with_
   gnd_plane` used to treat the smallest deterministic candidate as
   automatically safe (see the `n_random` section above). It isn't.
   `route_with_gnd_plane` now always ranks every candidate by area and
   tries the smallest first (as before), but the one guaranteed-last
   attempt is the plain `compact_board()` baseline specifically — the
   only candidate with an actual track record of routing even when the
   tighter "winners" don't. This applies even with `n_random=0` (the
   default): a board whose best-of-12 candidate fails will now fall
   through smaller/next-best deterministic candidates and finally reach
   the plain baseline, rather than giving up once the "best" one fails.

This costs nothing extra on a board where the tightest candidate already
routes clean on the first try (5 of this skill's 6 validated test
boards) — the fallback chain only runs, and only costs its extra time,
on a board where it's actually needed.

**Confirmed working, not just designed:** re-ran the fixed
`route_with_gnd_plane` end to end on this exact Class-D board
(`max_extra_candidates=1`, so just the best-of-12 candidate then the
plain baseline). The best-of-12 candidate (9,110 mm²) again failed
every clearance — this run via genuine DRC defects rather than a
timeout (1-2 unconnected pads/islands persisting through 0.3/0.6/0.9mm,
confirming the failure isn't only a timeout artifact) — then the
pipeline fell through to the plain baseline (11,275 mm²), which came
back `unconnected_pads: 0, unconnected_islands: 0` on its very first
attempt (0.3mm). No crash anywhere in the ~13.4-minute run. (It still
reported 3 `track_width_violations`, because this test run didn't pass
`net_currents` — a separate, already-known fix, see `references/
pitfalls.md` section 5 — not a routability failure.)

## Limitation 2: minimizes area, not aspect ratio

The Class-D amplifier came out 8% smaller in raw area than the original —
but as a 246.6 × 57.8mm strip, vs. the original's more square 134.64 ×
98.41mm. Gravity settle only pulls toward one corner with no sense of
"stay roughly rectangular," so a long sequential placement cascade going in
can compact into a long thin strip coming out. If the resulting shape
matters (usually does — 4:1 is awkward to panelize or enclosure-fit), check
the final bounding box's aspect ratio, not just its area, before calling a
board done.

`compact_board_best` (above) is picked by area alone, not aspect ratio,
and does NOT reliably fix this — on a re-check, the Class-D amp's actual
best-of-12 winner (`min_min`/largest-first, 9,110 mm², the smallest area
of all 12) came out as a 201.6 × 45.2mm strip, 4.46:1 — a *worse* aspect
ratio than the single-corner `min_min`/default baseline's 4.96:1 is close
to but still strip-shaped, and worse than a different, slightly
larger-area combo (`min_max`/default, 9,566 mm², 196.5 × 48.7mm, 4.04:1)
that happened to also be more square. If aspect ratio specifically
matters for your board, don't assume the smallest-area combo is also the
best-shaped one — check the actual winner's width/height, and consider
picking a combo by a combined area+aspect-ratio score instead of area
alone if shape matters as much as size for your enclosure/panel.

**Fixed, not just documented:** `pick_candidate(candidates,
max_aspect_ratio=None)` takes `compact_board_candidates`'s full ranked
list and picks the smallest-area candidate whose long/short-side ratio
is within `max_aspect_ratio`, falling back to the plain smallest-area
pick if none qualify. Validated on the Class-D amp's 32 explored
candidates (12 deterministic + 20 random, `n_random=20`): the pure-area
winner was 8,452 mm² at a strip-shaped 5.65:1, but
`pick_candidate(candidates, max_aspect_ratio=4.5)` instead picked
9,110 mm² at 4.46:1 — only 8% bigger than the area-only pick but 19%
smaller than the plain baseline (11,275 mm², 4.96:1) and more square
than either.

## One more caveat: the clearance parameter

`compact_board`'s `clearance_mm` (default 0.3mm) only adds margin on top of
each footprint's own courtyard (which already encodes that library's
keepout) — it doesn't know your board's actual copper/mechanical clearance
rules. 0.3mm produced a clean DRC on all 5 boards tested here, but that's
five data points, not a universal guarantee. Always re-run step 8
(independent `kicad-cli pcb drc`) after compacting + routing rather than
assuming this default is safe for a new board's fab/assembly requirements.

## A pitfall this validation run surfaced, unrelated to compaction itself

Two of the five boards' build scripts silently dropped real components
before compaction was ever involved: a `load_fp(lib, name)` helper cached
the loaded footprint **object** by library name and handed back the *same
object* to every reference using that footprint (e.g. every 0603 resistor).
Two refs sharing a footprint silently collapsed onto one physical footprint
on the board — one board lost 6 of 16 real parts, another lost 32 of 47 —
while the script's own printed "board size" still looked plausible, because
the area calculation used the *intended* placements dict, not what actually
got added to the board. Always cache the loaded template but return
`template.Duplicate(False)` per ref, never the cached object itself. More
generally: after building a board from a separate original file, diff the
footprint reference list against the original's — matching DRC and a
plausible-looking area are not proof nothing was lost.
