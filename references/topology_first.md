# Map the topology before you place anything

## Why this is mandatory, not optional

The placement helpers (`place_row`/`place_col`/`place_grid`) guarantee no overlaps and
correct edges - they do NOT know which parts belong together. That decision is made by
whoever calls them, and if it's made by a shortcut (grouping by reference-number prefix,
or by raw net-adjacency with no understanding of what the circuit actually does), the
result is reliably clean but not reliably compact.

This was found empirically, not hypothetically: stress-testing the skill against 4 of the
user's own real, previously-shipped GitHub boards (cloned read-only, netlist/footprints
reused, placement rebuilt from scratch) produced 0 real DRC violations every time - but
lost on board area to the user's own original hand-grouped layout in 3 of those 4 cases:

| Board | Original area | Skill-repacked area | Change |
|---|---|---|---|
| SCR controller (43 parts) | 6,066 mm² | 10,338 mm² | +70% |
| Boost converter (16 parts) | 5,579 mm² | 7,550 mm² | +35% |
| Power supply, power stage (47 parts) | 11,477 mm² | 15,153 mm² | +24% |
| Power supply, control stage (27 parts) | 4,949 mm²* | 8,536 mm² | (*original was never actually routed - 74 unconnected nets - not a fair size comparison) |

In every "lost" case, the actual placement code grouped components by something
mechanical - a reference-number prefix ("all the R's", "all the C's"), or which nets
happened to touch which pads - not by which components form one real functional stage.
The user who designed the original board didn't do that: they grouped by what a stage
*is* (a feedback divider, a gate-drive lane, a filter section), and that's what let their
layout pack tighter even without any measured-edge tooling.

## The fix: write the topology as text, before any placement code

Before calling `place_row`/`place_col` on anything, write a short stage outline. This
costs a few hundred tokens, not a drawing - it's a structured list, not a diagram:

```
STAGE 1 - AC input / rectification
  refs: J1(AC_L,AC_N), F1, D1-D4 (bridge)
  role: convert AC mains to a raw DC bus
  feeds -> STAGE 2 via net DC_BUS_RAW

STAGE 2 - bulk filtering
  refs: C1 (bulk cap), C2 (bypass)
  role: smooth DC_BUS_RAW into DC_BUS
  feeds -> STAGE 3a, STAGE 3b, STAGE 3c (parallel, not series - all three
  regulator stages tap DC_BUS independently)

STAGE 3a - 12V regulator
  refs: U1 (regulator), R1/R2 (feedback div), C3 (adj cap), C4/C5 (in/out caps), LED1+R3
  role: regulate DC_BUS -> RAIL_12V
  feeds -> output header

STAGE 3b - 5V regulator
  refs: U2, R4/R5, C6, C7/C8, LED2+R6
  ... (same shape as 3a)

STAGE 3c - 3.3V regulator
  refs: U3, R7/R8, C9, C10/C11, LED3+R9
  ... (same shape as 3a)

STAGE 4 - output
  refs: J2 (all 3 rails + GND)
```

Rules for writing one of these:

- **One stage = one real functional block**, not "all parts of the same type." A feedback
  divider's two resistors belong in the regulator stage they feed, not in a global
  "resistors" bucket.
- **Note the flow direction** (series: stage A's output net is stage B's input; or
  parallel: several stages all tap the same upstream net independently, like the 3
  regulators above). This tells you whether stages should chain left-to-right in sequence,
  or fan out side-by-side from a shared source.
- **Repeated stages** (3 near-identical regulator rails, 3 motor phase legs, N LED
  channels) are a strong signal to use one `place_row`/`place_col` template function
  parameterized by stage, called once per repeat - not to write out each repeat's
  component list by hand.
- Keep it short. A 15-30 line outline is enough for a board with 10-50 parts; if a single
  stage's own line is getting long, it's probably two stages.

Then place stage-by-stage, each stage as one tight cluster (per the normal
`place_row`/`place_col` workflow), chaining clusters in the order the outline's flow
says, not in reference-number order.
