# Why measure-then-route, instead of reasoned coordinates + a custom router

Context for why this method insists on real pcbnew measurements and a real
router (Freerouting) rather than the more "direct-feeling" alternative an
LLM might otherwise reach for: writing out coordinates by reasoning about a
footprint's known pin geometry, and/or writing a quick custom autorouter
instead of shelling out to an existing one.

This alternative approach was observed in practice (a separate AI agent's
real KiCad project, not a strawman) and then tested head-to-head against
this method on an identical circuit (a minimal 13-part non-synchronous buck
converter, same netlist both ways) to get real numbers rather than guessing
at the tradeoff.

**Method A (this skill's method - edge-measured placement + real
Freerouting):** 1 placement attempt, clean. 1 routing attempt, clean, no
retry needed. Final board: 73.46 x 32.74mm = 2405 mm². Independently
re-checked with `kicad-cli pcb drc`: 0 violations, 0 unconnected, 71 tracks.

**Method B (hand-reasoned absolute coordinates + a freshly-written custom
A* grid router, replicating the other agent's observed approach):** first
placement attempt failed real DRC with 11 violations - the initial
reasoned-from-memory guess at a TO-263-5's body size was wrong (real left
half-width ~7.65mm vs. ~5.2mm assumed). Fixing it required widening gaps
based on reading the DRC error coordinates, growing the board from 3600 to
4560 mm² (+27%) just to reach a clean *placement* (before any routing).
Routing: 3 different net-ordering heuristics were tried in the custom
router (it had no ripup/reroute capability); the best got 18 of 23 segments
placed, and independent DRC found that **7 of those 18 "successful"
segments were real net-to-net shorts** - i.e. they looked routed and
plausible but were electrically wrong, which is worse than simply being
incomplete, since it isn't visually obvious.

**Takeaway:** on this small test circuit, edge-measured placement + a real
router won decisively - one clean attempt at every stage vs. several failed
attempts, and a 47%-smaller board. The risk in the other approach isn't
hypothetical or exotic: a reasoned-from-memory dimension guess (the same
class of mistake this skill's `courtyard_offsets`/`rot_offs` functions exist
specifically to avoid) was wrong on the very first try, and a quickly-written
router produced actual electrical shorts, not just gaps - the kind of result
that would pass a casual visual check. Both effects would plausibly get
*worse*, not better, on a denser or more complex board, so this isn't
expected to be specific to having picked an easy example.
