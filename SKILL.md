---
name: kicad-pack-route
description: Place and route a KiCad PCB programmatically via pcbnew + Freerouting, using a measure-don't-guess placement method (real courtyard edges, not eyeballed coordinates) proven across 7 real test boards to beat both force-directed auto-placement and hand-reasoned "blind coordinate" placement. Use this whenever the user wants to lay out components on a new or existing .kicad_pcb, pack a board tighter, route it, fix DRC/zone issues, or build a board from scratch via pcbnew scripting — even if they just say "arma esta placa", "acomoda esto", "rutéalo" or "compacta la placa" without naming KiCad or pcbnew explicitly, as long as a KiCad/pcbnew context is present. Also use it when the user asks to design any new circuit board (buck, boost, driver, breakout, etc.) and wants it physically laid out, not just schematic-level.
---

# KiCad pack + route

A personal methodology for placing and routing KiCad boards via `pcbnew` scripting, empirically validated across 7 real test boards. A personal engineering tool, not validated on production hardware — every board it produces is a real, DRC-clean prototype layout, not a finished product.

Central idea: **measure, don't guess.** Every placement decision comes from a real, pcbnew-measured courtyard edge, never an assumed symmetric size or a hand-reasoned coordinate. See `references/gemini_comparison.md` for why this beats the more "direct-feeling" alternative (reasoned coordinates + a quick custom router) on real numbers.

Don't read every reference file up front — each workflow step below names the one file that matters for that step, read it when you reach that step or hit the situation it describes, not before.

## Workflow

1. **Map the circuit's real topology in text first**, before writing any placement code: a short stage-by-stage outline of what functional blocks exist, which refs belong to each, which stage feeds which (template + why it's mandatory: `references/topology_first.md`).

2. **Build the board.** Create footprints via pcbnew (`PCB_IO_MGR.FindPlugin(...).FootprintLoad(...)`), assign pads to nets (`pad.SetNet(net)`) — a scripted netlist-equivalent board is enough, full schematic capture isn't required. Set the copper layer count up front (`board.SetCopperLayerCount(2 or 4)`).

3. **Place with real measurements**, using step 1's outline to decide grouping and order. Copy `scripts/pcb_helpers.py`'s functions (`courtyard_offsets`, `rot_offs`, `place_edge`, `place_row`, `place_col`, `place_grid`) into the board script; each outline stage becomes one tight cluster, in signal/power-flow order, not reference-number order. Read `references/pitfalls.md` section 1 before placing an asymmetric footprint (axial diodes, polarized caps, pin headers) or an unrotated connector.

4. **Chain clusters off real edges, never eyeball a gap.** Always start the next cluster from the edge values the previous `place_row`/`place_col` call returned. See `references/pitfalls.md` section 2 for why a hand-picked "looks about right" coordinate quietly reintroduces the exact risk this method exists to avoid.

5. **A 2D grid (rows AND columns) needs a bigger gap than a 1D chain.** Use `place_grid`; see `references/pitfalls.md` section 3 for why (interior-cell congestion) and the right gap to start from.

6. **Run `compact_board_best` before routing** — topology-correct grouping alone still leaves real dead space, and trying all 4 gravity corners × 3 footprint orders (12 combos) and keeping the smallest beats the single-corner default on 5 of 6 test boards (10–33% smaller), never worse. Its `n_random` option can squeeze further on a dense board but risks the GND plane's routability if you just freeze and reuse a random candidate's positions — use `route_with_gnd_plane(n_random=...)` instead (see step 9) for the safe version that falls back automatically. **Smaller area is a packing win, not a routing guarantee** — found the hard way when the "best of 12" candidate on one test board failed to route at all (real unconnected pads, and Freerouting itself timing out) while the plain, looser baseline routed clean in under a minute; `route_with_gnd_plane` now always keeps that plain baseline as a guaranteed-last fallback, see step 9. Use `pick_candidate(candidates, max_aspect_ratio=...)` on `compact_board_candidates`'s output if the resulting shape (not just area) matters for your enclosure/panel. See `references/compaction.md` for the full table and remaining known limitations.

7. **Add a GND plane before routing**, unless there's a real reason not to: `add_gnd_plane` (1 copper layer → pour it all; 2 layers → pour just B.Cu). A tightly-compacted board can leave a GND pad genuinely disconnected — `force_solid_gnd_pads` and `fix_gnd_connectivity` are the validated fixes; see `references/gnd_plane.md` for the three distinct failure modes and how to tell them apart before trying anything. For >2 layers, read `references/pitfalls.md` section 4 first.

8. **Set `net_currents`** (`{net_name: worst_case_amps}`) before routing any board with real current on it, rather than leaving every net at the default width — see `references/trace_widths.md` for why the defaults err wide and a congestion-related defect this also happens to fix. `pcb_helpers.auto_net_currents(board, net_currents=...)` fills a nominal default into every OTHER net before routing, without an extra DRC-and-retry cycle — it does NOT replace real values for your actual power/switch nets.

9. **Route with the real Freerouting jar**, never a from-scratch router — `scripts/route_freerouting.py` wraps the known-good invocation (headless flag, SES write-race retry).

10. **Verify independently with `verify_board`** (`scripts/pcb_helpers.py`) — never trust a script's own "0 violations". Returns a structured report (`unconnected_pads`, `unconnected_islands`, `starved_thermal`, `track_width_violations`, `zero_area_zones`, `clean`); see `references/pitfalls.md` and `references/gnd_plane.md` for what each category means and `references/known_limitations.md` for why a larger/denser board may not reach `clean: True` on the first try.

**Steps 6-10 combined, with automatic clearance retry:** `route_with_gnd_plane` (`scripts/route_freerouting.py`) runs compact(best-of-12)→plane→route→fix→verify end to end, escalating the clearance only if a tighter attempt leaves a real GND defect — see `references/gnd_plane.md`'s last section for validated results. Reach for this when you just want the board to come out right; do steps 6-10 by hand when you want a specific clearance or want to inspect each stage. Its `parallel=True` option runs every clearance attempt at once instead of stopping early — measured directly to be SLOWER on an 8-core machine (JVM contention outweighs the saved waiting), so leave it `False` unless you've confirmed otherwise on your own hardware. It always ranks every compaction candidate and tries the smallest first, up to `max_extra_candidates` of them, but the one guaranteed-last attempt is the plain, loosest `compact_board()` baseline — not the "best" one — because the best-of-12 candidate isn't always actually routable (see step 6); this costs nothing extra on the 5 of 6 test boards where the tightest candidate already works. Its `n_random` option additionally tries a few smaller random compactions through that same safe chain (each against the full clearance schedule, re-compacted at each rung, not frozen) — validated to find real extra area (a further 9% on the hardest test board) at the cost of up to `max_extra_candidates+1` times the normal runtime; see `references/compaction.md`. A routing timeout (Freerouting itself, not a DRC failure) is caught and treated as a normal failed attempt rather than crashing the whole call.

## Reference files

- `references/topology_first.md` — step 1's template and why it's mandatory.
- `references/compaction.md` — step 6, `compact_board`/`compact_board_best`'s validated numbers and limits.
- `references/trace_widths.md` — step 8, `net_currents` and why the defaults err wide.
- `references/gnd_plane.md` — step 7, the three GND-plane failure modes and `fix_gnd_connectivity`/`route_with_gnd_plane`.
- `references/pitfalls.md` — 6 real bugs/gotchas found while stress-testing this method.
- `references/gemini_comparison.md` — head-to-head numbers vs. a hand-reasoned-coordinates + custom-router approach.
- `references/known_limitations.md` — gaps vs. real public alternatives (scale ceiling, routing-timeout risk, no diff-pair support).
- `scripts/pcb_helpers.py` — placement helpers, `verify_board`, `add_gnd_plane`, `force_solid_gnd_pads`, `auto_net_currents`, `compact_board_best`, `compact_board_candidates`, `apply_candidate`, `pick_candidate`.
- `scripts/route_freerouting.py` — the Freerouting wrapper, `fix_gnd_connectivity`, `route_with_gnd_plane`.
