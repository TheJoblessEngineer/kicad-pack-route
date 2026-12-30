# GND planes: 1-layer pours the layer, 2-layer pours the bottom

Contents:
- [Tight compaction starves thermal spokes](#tight-compaction-starves-thermal-spokes)
- [A better fix for starved pads: force solid fill on just that pad](#a-better-fix-for-starved-pads-force-solid-fill-on-just-that-pad)
- [What solid-fill does NOT fix: islands split off from the main pour](#what-solid-fill-does-not-fix-islands-split-off-from-the-main-pour)
- [Always verify which category you actually have](#always-verify-which-category-you-actually-have)
- [Automating the pad-level fix: `fix_gnd_connectivity`](#automating-the-pad-level-fix-fix_gnd_connectivity)
- [A community-reported failure mode: checked directly, doesn't need its own fix here](#a-community-reported-failure-mode-checked-directly-doesnt-need-its-own-fix-here)
- [Automating the whole recipe: `route_with_gnd_plane`](#automating-the-whole-recipe-route_with_gnd_plane)

Automated via `add_gnd_plane` in `scripts/pcb_helpers.py`:

- 1 copper layer → pour the whole (only) layer as GND.
- 2 copper layers → pour **only B.Cu** as GND, leave the top free for
  routing. KiCad's zone fill clears copper around every non-GND pad/track
  automatically using the board's clearance/thermal-relief rules.
- More than 2 layers isn't handled on purpose — which internal layer(s)
  should be GND vs. another power rail is a real per-board decision. Read
  `references/pitfalls.md` section 4 first: multiple power nets sharing
  an inner layer can silently fill one to 0mm² with DRC reporting clean.

Call once on the placed (post-compaction, pre-route) board, before
`route_freerouting.route()`.

**Correction to an earlier version of this doc:** `pcbnew.
ExportSpecctraDSN` DOES serialize this zone — a real generated `.dsn`
contains `(plane GND (polygon B.Cu 0  -4575 4575  70815 4575 ...))`.
Freerouting sees this and deliberately skips routing an explicit track to
any pad already inside that polygon, trusting the pour to cover it. Free
most of the time, but it means no routed-track fallback for a pad whose
thermal relief can't actually reach it during the real post-import fill
(next section) — that pad gets **zero** copper, and Freerouting's own run
log will NOT flag it, since it correctly believed the plane covered it.

## Tight compaction starves thermal spokes

KiCad's zone defaults (0.5mm gap, 0.5mm spoke width) assume ordinary
spacing; `compact_board`'s default `clearance_mm=0.3` was tuned for bare
routing only (`references/compaction.md`), never against a plane's needs.

Found on the boost converter (16 parts, 0.3mm clearance): pad `R2` ended
up with **zero** connected thermal spokes (a real `unconnected_items`
entry, not cosmetic). Two more (`U1`/`U2`, inner DIP pins) showed
`starved_thermal` (1 spoke connected, KiCad wants 2).

| Change | Unconnected | `starved_thermal` |
|---|---|---|
| Baseline (0.3mm clearance, default 0.5mm gap/spoke) | 1 | 2 |
| Tighter thermal defaults alone (0.25mm/0.3mm) | 1 | 1 |
| Compact at 0.6mm instead, default thermal settings | 0 | 2 |
| Both | 0 | 2 |

**Compaction clearance fixes real disconnection; thermal-relief tuning
barely moves the needle.** Planning a GND plane → compact at
`clearance_mm≈0.5-0.6`, not 0.3. The residual `starved_thermal` (both
inner DIP pins, hemmed in by their own package) never fully resolved
either way — expected: it means a pad kept at least one working
connection with less redundancy, mostly a hand-soldering concern, not
electrical correctness. Chase `unconnected_items` to zero; an isolated
`starved_thermal` on a dense IC pin is normal.

## A better fix for starved pads: force solid fill on just that pad

Loosening clearance fixes real disconnection but costs board area —
overkill if only 1-2 pads are flagged. `force_solid_gnd_pads` (`scripts/
pcb_helpers.py`) overrides ONLY the flagged pad(s) to a solid (not
thermal-relief) connection, leaving everything else untouched.

Validated: the SAME 0.3mm boost board, `force_solid_gnd_pads(board,
[("R2","1"), ("U2","7")])` before routing → `starved_thermal` 2→0, area
unchanged. Use this first for `starved_thermal` — strictly better than
loosening clearance when that's the only problem, since it's free.

## What solid-fill does NOT fix: islands split off from the main pour

The same run still showed 1 `unconnected_items` entry, but between **two
zone fill polygons**, not a pad and a zone. Checking the real filled
outlines confirmed it: the pour split into 3 pieces — one ~2,735mm² main
plane and two ~15-25mm² islands (both above KiCad's 10mm² auto-removal
threshold, so kept as real disconnected copper, not deleted).

A genuinely different failure mode: no free space anywhere along that
island's boundary for copper to legally connect without violating
clearance to another net in between — a room problem, not per-pad.

**Tried and explicitly rejected**: auto-bridging — a short explicit GND
track between the island's and main plane's nearest points. Triggered 2
NEW `clearance` violations and the island was *still* unconnected
afterward. Forcing a connection through a gap too tight to hold one just
adds a defect on top of the old one — don't script around this.

The only fix that worked: give `compact_board` more room where a plane
is planned (`clearance_mm≈0.5-0.6`). No way to keep full 0.3mm compaction
AND guarantee one contiguous plane on geometry this tight — a real
trade-off, not a tooling gap.

## Always verify which category you actually have

`kicad-cli pcb drc --severity-all --format json` reports these as
different shapes — don't conflate them:

- `unconnected_items` naming a **pad** (paired with a track or zone) →
  try `force_solid_gnd_pads` first (free), then re-check. **Verify it
  worked** rather than assuming:
  - Now connected → really was thermal-starved, done.
  - Still unconnected, identically → never a connection-*style* problem;
    the real zone fill has zero room to reach that pad at all, regardless
    of style — same cause as the next case, affecting one pad instead of
    a region. `fix_gnd_connectivity` detects this by checking whether its
    own fix changed anything, rather than retrying forever.
- `unconnected_items` naming **two zone entries** (no pad) → the pour
  split into islands — a room problem solid-fill can't fix.
- Either room-constrained case → loosen `compact_board`'s `clearance_mm`
  to ~0.5-0.6 and re-run place→compact→plane→route. The only fix that's
  worked for a true room problem — don't script around it per-pad.
- `starved_thermal` → connected (at least one spoke), just fewer than
  ideal. Fine to leave; `force_solid_gnd_pads` removes it at no cost.

## Automating the pad-level fix: `fix_gnd_connectivity`

Fixing one pad and re-filling can surface a *different* pad as newly
disconnected — zone fill is recomputed per-layer, not per-pad. Found on
the SCR controller (43 parts, 0.6mm clearance): fixing flagged pad `R9`
made previously-clean `C3` show up disconnected on the next check.

`fix_gnd_connectivity(routed_board_path, gnd_net_name="GND",
max_iterations=5)` (`scripts/route_freerouting.py`) automates the
drc→fix→refill→recheck loop: runs real `kicad-cli pcb drc` each
iteration, applies `force_solid_gnd_pads` to whichever pads it hasn't
already tried, re-fills, repeats. Returns `(done, remaining_pad_
disconnects, remaining_island_splits)`.

Validated end-to-end (SCR board, 0.6mm): converged in 3 iterations to
`(False, 0, 1)` — identical to the manual result, confirmed by a separate
independent `kicad-cli pcb drc` call (1 unconnected `Zone <-> Zone` entry,
no pad named).

**A second, harder test (SCR board at the tighter default 0.3mm) found a
real bug in the first version**, since fixed: it classified every pad
named in `unconnected_items` as fixable, with no way to tell a thermal-
starved pad apart from one with genuinely zero copper reaching it (the
third failure mode, next section) — a true no-op for `force_solid_gnd_
pads`. The first version ground through all 5 iterations with no further
progress after iteration 1. Fixed by tracking which pads have already
been tried: a pad still unconnected right after being "fixed" is counted
separately and not retried (now converges to `(False, 3, 1)` in 3
iterations instead of grinding through 5 for nothing).

`done=False` with pads or splits remaining is correct, not a bug to
chase — a room problem, and the docstring says more iterations won't fix
it, only recompacting with a larger `clearance_mm` will.

## A community-reported failure mode: checked directly, doesn't need its own fix here

Freerouting's issue tracker (#152, "ground plane is not connected to
itself") and another KiCad+LLM routing project document Freerouting
skipping a connection it shouldn't, leaving a pad never actually joined
to the plane. The cited workaround: proactively stitch a via next to
every GND/power pad before routing.

Tested directly on two real boards, after confirming (above) that
Freerouting really is told about the plane and really does skip routing
to pads already inside it:

- Mixed THT/SMD H-bridge (3 of 10 GND pads genuinely SMD-only — `C2`/
  `U1`/`C3`, via `pad.HasHole()`): 0 unconnected, 0 starved, no stitching
  needed.
- SCR controller at 0.3mm: 3 pads (`C1`, `R9`, `U5`) with **zero** copper
  connection — `force_solid_gnd_pads` changed nothing (identical DRC
  before/after). All 3 are THT.

That last point rules out via-stitching: a THT pad already touches every
copper layer through its own plated hole, so this was never a layer-
reachability problem. The real cause is the same as island splits: the
real zone fill genuinely cannot route copper of *any* kind to that pad,
because other nets' copper is packed too close at this compaction
setting. A via wouldn't help — it's itself a copper feature needing the
same missing clearance room.

**A third way the same root cause (not enough room) surfaces** — beyond
thermal starving (free fix) and island splits (room problem) — a single
pad with truly zero connection, also a room problem, but worth telling
apart since `force_solid_gnd_pads` is a genuine no-op on it.
`fix_gnd_connectivity` tells these apart empirically rather than assuming
every named pad is equally fixable. Don't add automatic via stitching:
checked against two real failure classes on two real boards and didn't
explain either one. If you ever find a *true* SMD-layer-reachability case
(confirmed not thermal-starving via the same before/after test),
stitching a via there specifically would be the right move.

## Automating the whole recipe: `route_with_gnd_plane`

Every real room-constrained fix above is the same lever: recompact at a
looser `clearance_mm`. Doing that by hand means re-running compact→
plane→route→`fix_gnd_connectivity`→verify at a guessed looser value —
exactly the manual loop this skill's automation exists to remove.

`route_with_gnd_plane(placed_board_path, final_path, gnd_net_name="GND",
net_currents=None, clearance_schedule=(0.3, 0.6, 0.9), parallel=False,
n_random=0, random_seed=0, max_extra_candidates=3)`
(`scripts/route_freerouting.py`) runs the whole sequence, starting at the
tightest (most area-efficient) clearance and only escalating if `verify_
board` still shows `unconnected_pads`/`unconnected_islands` (`starved_
thermal` alone does NOT trigger escalation — benign). Each attempt
restarts placement fresh from `placed_board_path` rather than compacting
an already-compacted board further.

Validated on two real boards, each independently re-checked via a
separate `kicad-cli pcb drc` call:

- **Boost converter (16 parts):** 0.3mm → 1 island split (room problem,
  `fix_gnd_connectivity` correctly left it alone). Escalated to 0.6mm →
  0 unconnected, `success: True`.
- **SCR controller (43 parts, the hardest board in this document):**
  0.3mm → 2 unconnected pads + 2 island splits even after `fix_gnd_
  connectivity`. Escalated to 0.6mm → 0 unconnected, `success: True`,
  independently confirmed clean. Better than an earlier manual attempt at
  this same board (1 remaining island split at 0.6mm) — routing isn't
  perfectly deterministic run to run, so don't treat either result as a
  permanent ceiling; what matters is automatic escalation found a working
  clearance without being told one in advance.

`parallel=True` runs every clearance attempt at once (separate processes)
instead of stopping at the first success. Measured directly on the SCR
board: SLOWER than sequential (74s vs 63s) — 3 concurrent Freerouting
JVMs contending for this machine's 8 cores cost more than the sequential
version saved. Leave it `False` unless you've confirmed otherwise on your
own hardware with cores to spare.

Even with `n_random=0` (the default), `route_with_gnd_plane` ranks every
candidate `compact_board_best` explored and tries the smallest first,
but the ONE guaranteed-last attempt is the plain, loosest
`compact_board()` baseline — not the smallest/"best of 12" candidate.
This changed after a real finding, not a theoretical one: on the Class-D
amplifier, the best-of-12 candidate (9,110mm², a genuine 19% area win)
failed EVERY clearance in the default schedule — 0.3mm left a real
unconnected pad and a zero-area GND zone, and 0.6mm/0.9mm each made
Freerouting itself time out rather than finish. The SAME board's plain
baseline (11,275mm²) routed clean in 62 seconds. So this skill no longer
treats "smallest area" as "safe default" for any board — the plain
baseline is the only candidate with that status, tried last specifically
because it's the one proven to route even when a tighter one doesn't.
This costs nothing extra on a board where the tightest candidate already
routes clean (5 of 6 validated test boards) — the fallback chain, and
its extra time, only kicks in on a board that actually needs it.

`n_random=N` additionally asks for up to `max_extra_candidates` smaller
random compactions (on top of the default 12-combo search), ranked and
tried through this SAME smallest-first-then-plain-baseline chain — each
candidate against the FULL `clearance_schedule`, re-compacted at every
rung rather than reused as one frozen layout. Validated on the SCR
board: its smallest random candidate failed clean at 0.3mm, but
re-compacting that SAME candidate at 0.6mm (not reusing its 0.3mm
positions) came back `clean: True` at 5,139mm² — 9% smaller than the
plain baseline's 5,650mm², without ever needing the baseline fallback.
See `references/compaction.md` for the full story, including the naive
version of this (freezing one random layout and just loosening the DRC
check around it) that does NOT work.

A routing timeout used to crash the whole pipeline with an uncaught
`subprocess.TimeoutExpired` — fixed: it's now caught and reported as a
normal failed attempt (flagged `timed_out: True` in that attempt's
report), so escalation moves on instead of taking the call down. See
`references/known_limitations.md` point 1b.

**The honest limit, not papered over:** if every candidate and every
clearance still leaves a defect, returns `success: False` and copies the
last attempt anyway (something to inspect), rather than picking the
best-of-a-bad-lot and calling it done. Check `result["attempts"]` for
the full history. This WAS observed on a real test board under the old
fallback design (Class-D's best-of-12 candidate, before the plain
baseline became the guaranteed-last attempt) — see `references/
compaction.md`'s "Going further still" section.
