# Conservative, current-based trace widths

Every version of this method up to this point exported a DSN with a single
default trace width for the entire board, plus an optional manual
`POWER_NETS` list that forced a flat extra-wide width onto whichever nets
you named. That's a real gap: a net not on that list gets the ordinary
default width *no matter how much current it actually carries* — the
opposite of conservative. A high-current switch-node or supply-rail net
that you forgot to add to the list silently ends up no wider than a logic
signal.

## The fix: `net_currents`, not a flat list

`route_freerouting.py`'s `route()` takes `net_currents`: a
`{net_name: worst_case_amps}` dict. For every net in it, the wrapper
computes a width via `pcb_helpers.ipc2221_trace_width_mm` (the standard
IPC-2221 formula) and injects it as a DSN net-class rule — nets you don't
list still get Freerouting's default, but nets you do list get a width
derived from their real current, not a guess.

```python
rf.route(
    backup="my_board_placed.kicad_pcb",
    dsn="work.dsn", ses="work.ses", final="my_board_routed.kicad_pcb",
    net_currents={"VIN_12V": 3.0, "GND_PWR": 3.0, "SW_NODE": 2.0},
)
```

Nets with a similar computed width are automatically grouped into a
handful of DSN width classes (rounded UP to the nearest `WIDTH_STEP_MM`,
0.2mm by default) rather than one class per net — keeps the DSN readable
and keeps the rounding conservative (never rounds a width down).

## Why the defaults are deliberately conservative, not "typical"

`ipc2221_trace_width_mm` defaults to `internal_layer=True` and
`temp_rise_c=10.0`. Both push toward a wider-than-strictly-needed trace:

- Freerouting chooses which copper layer a trace actually lands on, not
  you. An internal layer needs roughly 2x the cross-section of an outer
  layer for the same current and temperature rise (it can't shed heat to
  open air on one side). Unless you *know* a given net can only ever route
  on an outer layer (true on a real 2-layer board), assume the worse case.
- A 10°C rise is already a commonly-cited conservative choice (some
  references allow 20°C+). Lower temperature-rise assumption = wider trace
  = more margin.

The cost of a trace being wider than it strictly needs to be is a few extra
mm² of board area. The cost of one that's too narrow for its real current
is heat buildup and, in the worst case, an open trace under sustained load.
When in doubt, this errs toward safe, per the explicit ask that motivated
this: *"por estar seguros que sí sea conservador con el ancho de las
pistas cuando son de alta potencia."*

## Validated on a real board

Boost converter, with `net_currents = {"D": 2.0, "24V": 1.5, "GND": 2.0,
"9V": 0.1}` (D is the switch node — the highest-stress net in a boost
converter, carries the full inductor current pulse). Routed, then
independently re-measured per-net track width directly from the saved
board (not trusting the script's own log):

| Net | Current | Computed/used width |
|---|---|---|
| D (switch node) | 2.0 A | 2.2 mm |
| GND | 2.0 A | 2.2 mm (one short stub at 1.9mm - a via/pad transition segment, still safely oversized) |
| 24V (output rail) | 1.5 A | 1.4 mm |
| 9V (low-current rail) | 0.1 A | 0.25 mm (the floor, `MIN_TRACK_WIDTH_MM`) |
| PWMOUT (not listed) | n/a | 0.2 mm (Freerouting's own default - untouched) |

`kicad-cli pcb drc --severity-all --format json` afterward: 0 unconnected,
0 real electrical violations (only the same cosmetic silk-overlap warnings
already expected post-compaction, see `references/compaction.md`).

## A second, unrelated reason to use `net_currents`: tight-compaction neck-down violations

Found on a mixed THT/SMD H-bridge board, routed with NO `net_currents` at
all (every net left on Freerouting's `kicad_default` class, width 0.2mm —
already equal to the board's own configured minimum): independent
`kicad-cli pcb drc --severity-all` found 4 real `track_width` violations —
short (0.07-0.28mm) stub segments on two signal nets (`VM`, `GATE_A_L`)
routed at 0.12-0.15mm, narrower than the board's own 0.2mm minimum.
Freerouting's own run summary reported "incomplete connections 0 -> 0,
clearance violations 0 -> 0" the entire time — this category doesn't show
up in its self-report at all, only in an independent DRC pass.

First guess at the cause was "fine-pitch SMD pad" (the board does have one
SOIC-8 gate-driver IC) — **wrong**, checked directly by measuring real pad
sizes near the violations: both affected nets neck down next to large THT
pads (`Q1`/`Q2` TO-220 pins, `R2`'s 0805), not the SOIC-8. The real cause,
confirmed by a controlled comparison: re-running `compact_board` at
`clearance_mm=0.6` instead of the tight default `0.3`, still with no
`net_currents` set, made all 4 violations disappear on its own — the same
mechanism already documented for GND thermal-relief starving in
`references/gnd_plane.md`. `compact_board`'s default clearance was tuned
for bare courtyard-to-courtyard spacing, not the extra room a full-width
track needs to pass a large THT pad squeezed between other parts. Tight
packing of ANY pad type can trigger this, not just fine-pitch SMD.

Reproduced the original failure twice to rule out one-off randomness,
then validated a second, independent, zero-area-cost fix: giving the
exact affected nets — `GATE_A_L`/`GATE_A_H`/`GATE_B_L`/`GATE_B_H`/`VM` —
an entry in `net_currents` (even a modest estimate, 0.1A for the gate
signals, 2.0A for VM) also brought violations to 0 without loosening
compaction. Putting a net in its own explicit DSN width class (rather
than `kicad_default`) is what helped, not the specific current chosen.

**A third option that needs no DRC-and-retry cycle at all:**
`pcb_helpers.auto_net_currents(board, default_current_a=0.1,
net_currents=None)` fills in a nominal default for every net NOT already
in your `net_currents` dict (your real values always win), so every net
gets its own width class up front instead of sharing `kicad_default` —
validated directly: giving ALL 15 real nets on the same board a blind
0.1A default (not knowing in advance which 2 were actually at risk) also
took `track_width_violations` from 4 to 0, same result as hand-picking
the affected nets after seeing them fail DRC once. Use this when you'd
rather not run a board once just to find out which nets neck down.

Takeaway: three independent, validated fixes for this - loosen
`compact_board`'s clearance (costs board area, fixes the whole board at
once), give the specific affected nets their own `net_currents` entry
(costs nothing, but means checking DRC first), or call `auto_net_currents`
proactively (costs nothing, no DRC-first step needed, but gives every net
a real current only if you've also set one - don't rely on it for real
power/switch nets, see below). Either way: check for `track_width` in
step 10's verification - it is real, not cosmetic, and invisible in
Freerouting's own run summary.

## One thing this does NOT do for you

At very high currents (tens of amps), the IPC-2221 formula will compute a
trace many mm wide — at that point you almost certainly want a filled
copper pour/zone for that net, not a single wide routed track. This
mechanism is meant for "this net carries meaningfully more current than a
signal trace, give it real margin," not as a substitute for proper power-
plane design on a board with serious current draw. If a computed width
comes out wider than you're comfortable routing as a single track, that's
the signal to switch that net to a zone instead.
