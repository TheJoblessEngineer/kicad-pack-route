<div align="center">

# kicad-pack-route

### Place and route KiCad PCBs with Claude Code: measure, don't guess.

A [Claude Code](https://claude.com/claude-code) skill that lays out and routes KiCad boards through `pcbnew` scripting and the real [Freerouting](https://github.com/freerouting/freerouting) autorouter, then verifies the result independently instead of trusting its own report.

![KiCad 10](https://img.shields.io/badge/KiCad-10-314cb0?style=flat-square)
![Python](https://img.shields.io/badge/python-pcbnew-5b5bf7?style=flat-square)
![Freerouting](https://img.shields.io/badge/router-Freerouting-22b8e6?style=flat-square)
![License: MIT](https://img.shields.io/badge/license-MIT-5b5bf7?style=flat-square)

<img src="docs/demo-board.png" alt="Sensor buffer breakout placed and routed by the skill" width="520"/>

<sub>The included example: a 2-channel sensor buffer breakout (8 parts, 17 × 18 mm, 2 layers), placed, compacted and routed by the skill. KiCad DRC: 0 errors, 0 unconnected.</sub>

</div>

---

## Why this exists

Ask an LLM to lay out a PCB and it will happily "reason" its way to coordinates: *a SOIC-8 is about 5 mm wide, so put the next part 6 mm over.* That looks fine until DRC runs. Footprints often anchor at pin 1 rather than their center, rotating a pin header swaps its width and height, and a body size remembered from a datasheet is often just wrong.

This skill takes the opposite approach. **Every placement decision comes from a courtyard edge that `pcbnew` actually measured**, after rotation, and every route comes from a real router. Then it checks the board with KiCad's own DRC before calling it done.

On the same 13-part buck converter, tested head to head (details in [`references/gemini_comparison.md`](references/gemini_comparison.md)):

| | This skill (measured placement + Freerouting) | Reasoned coordinates + quick custom router |
|---|---|---|
| Placement | Clean on the first attempt | 11 DRC violations on the first attempt (a package size guessed from memory was wrong) |
| Routing | Clean on the first attempt | 18 of 23 segments routed, **7 of them real shorts** |
| Board area | 2,405 mm² | 4,560 mm² just to get a clean placement |

## What it does

1. **Topology first.** Writes out the circuit's functional stages before touching coordinates, so parts are grouped by what they do, not by reference number.
2. **Measured placement.** Places each stage as a tight cluster from real courtyard edges, chaining every cluster off the edges the previous one returned.
3. **Compaction.** Tries 4 gravity corners × 3 footprint orders and keeps the smallest packing: 10–33% smaller than the single-corner default on 5 of 6 test boards, never worse.
4. **GND plane + trace widths.** Pours a ground plane and sizes power traces from worst-case currents (IPC-2221).
5. **Real routing.** Runs Freerouting headless, with workarounds for its quirks (GUI flag, `.ses` write race, timeouts).
6. **Independent verification.** Re-checks the result for unconnected pads, ground islands, starved thermals and width violations.

`route_with_gnd_plane()` chains steps 3–6 with automatic clearance escalation and a guaranteed fallback, because the smallest packing isn't always routable. That happened on one test board, and the docs say so.

## Install

Requirements: **KiCad 10** with its Python `pcbnew` module (tested on 10.0.9), **Java**, and the **Freerouting KiCad plugin** installed from KiCad's Plugin and Content Manager (tested with Freerouting 2.6.0). Developed on Linux.

```bash
git clone https://github.com/TheJoblessEngineer/kicad-pack-route.git ~/.claude/skills/kicad-pack-route
```

Claude Code picks the skill up automatically. Then just ask for a board:

> *"Design a 2-channel sensor buffer breakout with a voltage divider and op-amp buffer per channel, and lay it out."*

It also triggers in Spanish ("arma esta placa", "rutéalo", "compacta la placa"), since that's how it was used day to day.

### Run the example without Claude

```bash
python3 ~/.claude/skills/kicad-pack-route/examples/sensor_buffer_breakout.py
```

It builds the board in the image above from a scripted netlist, places, compacts, routes and verifies it, and writes the `.kicad_pcb` files to `examples/out/`. Use the system Python that ships `pcbnew`. If your footprints aren't in `/usr/share/kicad/footprints`, set `KICAD_FOOTPRINT_DIR`.

## What's inside

```
SKILL.md                  the workflow Claude follows (10 steps)
scripts/pcb_helpers.py    measured placement, compaction, GND plane, verification
scripts/route_freerouting.py   Freerouting wrapper, GND fixes, route_with_gnd_plane
references/               one doc per step: why it's done this way, with real numbers
evals/                    8 test prompts (basic and complex boards) with graders
examples/                 runnable worked example
```

The reference docs are the interesting part. Each one records what was measured, including what didn't work: CLI tuning that didn't help, a "smarter" compaction that broke ground-plane routing, and a parallel mode that turned out slower.

## Honest limitations

- **A personal engineering tool, not a production flow.** Boards come out DRC-clean as prototypes; they're not a substitute for a reviewed layout.
- **Area-driven, not electrically aware.** Compaction minimizes area, so it doesn't keep a decoupling cap hugging its IC or shorten critical loops. You can see it in the example image: C1 ended up away from U1, and some silkscreen labels overlap.
- **Dense boards get harder.** Freerouting's clean-pass rate drops on large boards, and tight packings can make it time out. The pipeline treats that as a failed attempt and falls back.
- **No differential pairs or length matching.**
- **The 7 boards the method was validated on aren't included**, only the eval prompts and the example. The numbers above come from those runs, documented in `references/`.
- No support is promised. Issues are welcome, but replies aren't guaranteed.

## License

MIT, see [LICENSE](LICENSE). Freerouting is a separate GPL-3.0 project. This skill calls its jar as an external program and doesn't include it.

<div align="center"><sub>Built with Claude Code by <a href="https://github.com/TheJoblessEngineer">TheJoblessEngineer</a>.</sub></div>
