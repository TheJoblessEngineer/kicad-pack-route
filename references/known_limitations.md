# Known limitations, from comparing this method against the real market

This method was checked against other public KiCad+AI placement/routing
projects (GitHub, a KiCad-forum thread on a closed-source alternative, and
an academic benchmark paper) to find real gaps rather than just
self-assess. Two are genuine, disclosed limits of this method as it
stands; one is a convergent validation worth knowing about so it isn't
mistaken for over-caution.

## 1. Reliability drops on larger/denser boards - this is Freerouting's limit, not just this method's

An academic benchmark paper evaluating Freerouting directly (PCBRouteAgent,
arXiv 2611.08175) reports its real clean-routing-pass rate as roughly 0.64
on medium boards and only ~0.30 on large boards - i.e. on a large/dense
board, a majority of Freerouting attempts do NOT come back fully clean on
the first pass, independent of anything this skill's placement method
does.

This lines up with two things already found and documented first-hand in
this skill, not just cited secondhand:

- `references/compaction.md`: `compact_board_best`/`n_random` later closed
  most of this gap on area alone (the densest board tested, 43 parts,
  went from "only closing about half its placement gap" with plain
  `compact_board` to beating its own original hand-laid size) - but the
  GND-plane routability risk underneath didn't go away, it just moved:
  the densest board's smallest compaction candidates needed a second
  (sometimes even all three) `route_with_gnd_plane` clearance attempts to
  come back clean, where a small/sparse board usually clears on the
  first. Smaller area was never the actual ceiling here - the GND plane
  genuinely needing more DRC-fix-reroute cycles on a dense board is.
- `references/gnd_plane.md`: loosening `compact_board`'s clearance from
  0.3mm to 0.6mm fully resolved GND-plane disconnection on a 16-part board
  (0 unconnected) but only partially on the 43-part board (3 unconnected
  -> 1, not 0).

**What this means in practice:** on a board in the tens of parts or more
(or with a few hundred nets), budget for more than one DRC-fix-reroute
cycle, and don't be surprised if `fix_gnd_connectivity` or a re-route
doesn't converge to 0 violations in a single pass the way it reliably does
on a small board. That's an honest expectation to set, not a bug in this
method to chase - the fix, when there is one, is almost always "give the
layout more room" (looser `compact_board` clearance), not "try routing
again and hope."

## 1b. Tighter compaction can make Freerouting itself blow up, not just the routing outcome

Beyond the DRC-fix-reroute cycle count in point 1, a second and more
severe cost was found tightening `compact_board_best`'s own default
("best of 12") packing: Freerouting's own wall-clock time can balloon
unpredictably on a hard geometry, sometimes past `route()`'s subprocess
timeout (previously hardcoded at 300s, now a configurable parameter -
but raising the number doesn't fix the underlying problem, since
Freerouting's convergence time on a hard geometry isn't reliably
bounded in the first place).

Measured directly on the Class-D amplifier board: the SAME placement
that routed successfully in 62 seconds under the plain, loose
`compact_board()` baseline (11,275mm²) either took **over 300 seconds**
or (in a different run of the exact same input) 210 seconds under the
tighter "best of 12" candidate (9,110mm², a real 19% area win) - timing
is not deterministic run to run, same as `kicad-pack-route`'s other
timing findings. Worse: in one full end-to-end run, that same tight
candidate failed EVERY clearance in the default schedule (0.3mm: 1
unconnected pad + a zero-area GND zone; 0.6mm and 0.9mm: outright
timeout) - 12 minutes of compute ending in total failure, not just a
slow success.

**Two fixes, both in `scripts/route_freerouting.py`:**
1. A routing timeout no longer crashes the pipeline with an uncaught
   `subprocess.TimeoutExpired` - `_attempt_clearance` catches it and
   reports that attempt as a normal failure, so the existing escalation
   logic can move on instead of taking the whole call down.
2. `route_with_gnd_plane` no longer treats the smallest/"best" compaction
   candidate as a safe default. It always ranks candidates and tries the
   smallest first, but the GUARANTEED final fallback is the plain,
   loosest `compact_board()` baseline specifically - the one candidate
   with an actual track record of being routable even when the tighter
   "winners" aren't. This costs nothing extra on a board where the
   tightest candidate already works (5 of 6 validated test boards), and
   only pays the fallback-chain cost on a board where it doesn't.

**What this still means in practice:** smaller compacted area is not by
itself evidence a board will route well, or quickly, or at all - it's
evidence a board will PACK well. Those are different claims. Never skip
the real routing+DRC check just because a candidate looks good on area
alone.

## 2. No differential-pair or length-matching support

This method's width control (`net_currents` / `net_width_classes`) sets a
*width* per net from current, nothing else. It has no concept of a
matched-impedance pair (USB, HDMI, differential signaling) or of matching
trace lengths across a bus (e.g. DDR address/data lines). Freerouting
itself (the actual router this method calls) does not support either of
these either, so there is no way to bolt this on as a wrapper-level
feature - it would need a genuinely different router.

If a design needs real diff-pair-aware or length-matched routing, don't
use this method for that board - or at minimum, place and route those
specific nets by hand afterward and verify them separately. A real,
purpose-built tool exists for this specific gap on KiCad 10 (GridLess, a
gridless/diff-pair-aware autorouter plugin, found via market research but
not evaluated hands-on here) - if this becomes a recurring need, that is
the honest next thing to go try, not something to attempt to replicate
inside this skill's current scope.

## 3. A convergent validation, not a gap: "never trust self-report" is the right instinct, not over-caution

One independent project (kaushikray2/kicad-ai-router, found via GitHub
search) frames itself as a "gate-verified routing finisher" - using an
LLM only for placement/routing *strategy*, with every actual routing
decision checked by a deterministic, independent verification gate before
being accepted. That is the same discipline this method already follows
(re-run real `kicad-cli pcb drc` yourself, never trust a script's own
"0 violations" - see `SKILL.md` step 10 and essentially every reference
file in this directory). Finding that an independent project converged on
the same principle is a useful confidence check: this isn't this method
being unusually paranoid, it's closer to best practice for anyone
seriously trying to script board layout.
