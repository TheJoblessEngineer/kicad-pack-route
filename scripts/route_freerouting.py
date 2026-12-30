#!/usr/bin/env python3
"""Freerouting invocation wrapper - adapt the CONSTANTS block below for a
new board, the rest should not need changes.

What `route()` handles that a naive `java -jar freerouting.jar ...` call
will not - each found the hard way, see git history/references for detail
if you need the "why", this is deliberately just the "what":

1. Headless mode: forces Freerouting's own persisted `~/.config/
   freerouting/freerouting.json` `gui.enabled` to `false` before every run,
   since a prior interactive session leaving it `true` pops a GUI window
   even with the `-Djava.awt.headless=true` JVM flag set correctly.
2. The SES-file write race: Freerouting's subprocess can return before its
   .ses file is fully flushed, showing up downstream as `ImportSpecctraSES
   ok: False` - not a real routing failure. The wait-loop below catches
   most instances; if it doesn't, just re-run this script once more.
3. Finds the Freerouting jar automatically across installed KiCad versions
   rather than hardcoding a path that breaks on the next KiCad upgrade.
4. Conservative, current-based trace widths via `net_currents` (a
   {net_name: worst_case_amps} dict, see pcb_helpers.ipc2221_trace_width_mm
   and references/trace_widths.md) - nets left off the list keep
   Freerouting's ordinary default width regardless of real current.

Two higher-level helpers built on top of `route()`, both covered in
references/gnd_plane.md:

- `fix_gnd_connectivity` - iteratively closes real GND pad-to-plane
  disconnections after a route, telling a fixable thermal-starved pad
  apart from a genuine room problem rather than retrying forever.
- `route_with_gnd_plane` - runs the full compact->plane->route->fix->
  verify recipe end to end, escalating compaction clearance automatically
  if a tighter attempt leaves a real GND defect.
"""
import glob
import json
import os
import re
import subprocess
import time

import pcbnew

FREEROUTING_CONFIG = os.path.expanduser("~/.config/freerouting/freerouting.json")


def force_headless_config():
    """Freerouting persists a `gui.enabled` flag in its own user config,
    independent of the JVM's -Djava.awt.headless property - if a prior
    interactive session left it `true`, a scripted run still pops a GUI
    window even with the JVM flag set correctly. Force it `false` before
    every run so routing never depends on whatever state was left behind."""
    if not os.path.exists(FREEROUTING_CONFIG):
        return  # nothing to force - Freerouting will create defaults itself
    with open(FREEROUTING_CONFIG) as f:
        cfg = json.load(f)
    if cfg.get("gui", {}).get("enabled"):
        cfg.setdefault("gui", {})["enabled"] = False
        with open(FREEROUTING_CONFIG, "w") as f:
            json.dump(cfg, f, indent=2)
        print(f"Forced gui.enabled=false in {FREEROUTING_CONFIG} "
              "(was true - would have popped a GUI window despite the "
              "headless JVM flag)")

# ---------------------------------------------------------------- CONSTANTS
BACKUP = "/path/to/your_board_placed.kicad_pcb"     # input: placed, unrouted
DSN = "/path/to/freerouting_work.dsn"                # intermediate
SES = "/path/to/freerouting_work.ses"                # intermediate
FINAL = "/path/to/your_board_routed.kicad_pcb"       # output: routed

# Map each high-current net to its worst-case current (amps) - see
# references/trace_widths.md. A net left out keeps Freerouting's ordinary
# default width regardless of real current. Leave empty to skip entirely.
NET_CURRENTS = {}        # e.g. {"VIN_12V": 3.0, "GND_PWR": 3.0, "SW_NODE": 2.0}
MIN_TRACK_WIDTH_MM = 0.25  # floor, matches common fab minimums
WIDTH_STEP_MM = 0.2        # round each computed width UP to this grid
TEMP_RISE_C = 10.0         # IPC-2221 params, see pcb_helpers.
COPPER_OZ = 1.0            # ipc2221_trace_width_mm's docstring
INTERNAL_LAYER = True      # for why these are deliberately conservative

# Legacy manual override - a flat width for an explicit net list, only if
# you already know the right width and don't want it current-derived.
POWER_NETS = []          # e.g. ["BUS_P", "GND_P", "L_OUT_A", "L_OUT_B"]
POWER_WIDTH_UM = 2000    # 2mm; don't assume wider always works
# ---------------------------------------------------------------------------


def find_freerouting_jar():
    # Exclude "...-plugin.vX.Y.Z.bak" variants (a prior-version backup KiCad
    # leaves behind on plugin upgrade) - only the live "...-plugin/" dir.
    candidates = glob.glob(
        os.path.expanduser(
            "~/.local/share/kicad/*/3rdparty/plugins/"
            "app_freerouting_kicad-plugin/jar/freerouting-*.jar"))
    if not candidates:
        raise RuntimeError(
            "no freerouting jar found under ~/.local/share/kicad/*/3rdparty/"
            "plugins/app_freerouting_kicad-plugin/jar/ - is the Freerouting "
            "KiCad plugin installed?")

    def kicad_version_key(path):
        # .../kicad/<version>/3rdparty/... - sort numerically (e.g. "10.0" >
        # "8.0"), not lexicographically (where "10.0" < "8.0" as strings,
        # which would silently pick a stale KiCad install's jar).
        m = re.search(r"/kicad/(\d+)\.(\d+)/", path)
        return tuple(int(g) for g in m.groups()) if m else (0, 0)

    candidates.sort(key=kicad_version_key)
    return candidates[-1]  # highest real KiCad version, sorts last


def net_width_classes(net_currents, min_width_mm=MIN_TRACK_WIDTH_MM,
                       width_step_mm=WIDTH_STEP_MM, temp_rise_c=TEMP_RISE_C,
                       copper_oz=COPPER_OZ, internal_layer=INTERNAL_LAYER):
    """Turns {net_name: worst_case_amps} into {width_um: [net_names]},
    computing each net's width via IPC-2221 (see pcb_helpers.
    ipc2221_trace_width_mm), floored at `min_width_mm` and rounded UP to the
    nearest `width_step_mm` so many slightly-different currents collapse
    into a handful of DSN width classes instead of one per net. Rounding UP
    (never down) keeps the conservative intent - a net never ends up
    narrower than what its current actually needs."""
    import math
    from pcb_helpers import ipc2221_trace_width_mm
    classes = {}
    for net, amps in net_currents.items():
        raw = ipc2221_trace_width_mm(amps, temp_rise_c, copper_oz, internal_layer)
        width_mm = max(min_width_mm, math.ceil(raw / width_step_mm) * width_step_mm)
        width_um = round(width_mm * 1000)
        classes.setdefault(width_um, []).append(net)
    return classes


def route(backup=BACKUP, dsn=DSN, ses=SES, final=FINAL,
          net_currents=NET_CURRENTS, power_nets=POWER_NETS,
          power_width_um=POWER_WIDTH_UM, timeout=300):
    """... (see module docstring for the general contract). `timeout`
    (seconds, default 300) is how long the Freerouting subprocess gets
    before this raises `subprocess.TimeoutExpired` - was hardcoded until
    a tightly-compacted board (from `compact_board_best`/`n_random`) was
    found to sometimes need much longer: the SAME placement that routed
    in 62s before `compact_board_best` tightened it took >300s (timed
    out) after, on a real test board (Class-D amp). Routing time is also
    NOT fully deterministic run to run - the same input has been
    observed to finish in ~210s one run and exceed 300s another. A
    caller that wants to survive this rather than crash should catch
    `subprocess.TimeoutExpired` itself, or go through `route_with_gnd_
    plane` (which does this for you and treats a timeout as "this
    attempt failed", moving on to the next clearance/candidate instead
    of raising)."""
    force_headless_config()
    jar = find_freerouting_jar()

    board = pcbnew.LoadBoard(backup)
    ok = pcbnew.ExportSpecctraDSN(board, dsn)
    print("ExportSpecctraDSN ok:", ok)

    # Merge the current-derived classes with any legacy flat-width nets
    # (kept as its own class so an explicit manual width is never silently
    # overridden by a computed one for the same net).
    classes = net_width_classes(net_currents) if net_currents else {}
    if power_nets:
        classes.setdefault(power_width_um, []).extend(power_nets)
    all_special_nets = [n for nets in classes.values() for n in nets]

    if all_special_nets:
        with open(dsn) as f:
            lines = f.readlines()
        lines[0] = "(pcb freerouting.dsn\n"
        lines = [re.sub("[\u03a9\u00b5]", "", s) for s in lines]
        text = "".join(lines)

        m = re.search(r"\(class kicad_default\b(.*?)\(circuit", text, re.DOTALL)
        assert m, "could not find kicad_default class block"
        members_text = m.group(1)
        # A net name containing anything other than [A-Za-z0-9_.-] (a space,
        # parens, etc - common for schematic-imported or auto-generated
        # names like "A0 ADC1" or "Net-(J1-Pin_2)") comes out of
        # ExportSpecctraDSN "quoted", as ONE token, not split on its
        # internal whitespace - a plain .split() silently breaks those
        # into multiple garbage tokens that never match net_currents.
        members = re.findall(r'"[^"]*"|\S+', members_text)
        member_names = [t[1:-1] if t.startswith('"') else t for t in members]
        missing = [n for n in all_special_nets if n not in member_names]
        assert not missing, f"nets not found in default class: {missing}"
        remaining = [tok for tok, name in zip(members, member_names)
                     if name not in all_special_nets]

        new_default_members = " ".join(remaining)
        old_block = f"(class kicad_default{members_text}(circuit"
        new_block = f"(class kicad_default {new_default_members}\n      (circuit"
        text = text.replace(old_block, new_block, 1)

        def dsn_quote(name):
            return name if re.match(r"^[A-Za-z0-9_.-]+$", name) else f'"{name}"'

        extra_blocks = ""
        for width_um, nets in sorted(classes.items()):
            extra_blocks += (
                f"    (class cls_{width_um}um "
                f"{' '.join(dsn_quote(n) for n in nets)}\n"
                f"      (circuit\n"
                f'        (use_via "Via[0-3]_600:300_um")\n'
                f"      )\n"
                f"      (rule\n"
                f"        (width {width_um})\n"
                f"        (clearance 200)\n"
                f"      )\n"
                f"    )\n"
            )
        anchor = "    )\n  )\n  (wiring"
        assert text.count(anchor) == 1, text.count(anchor)
        text = text.replace(anchor, "    )\n" + extra_blocks + "  )\n  (wiring", 1)

        with open(dsn, "w") as f:
            f.write(text)
        print(f"Injected {len(classes)} width class(es) covering "
              f"{len(all_special_nets)} net(s):",
              {w: len(n) for w, n in sorted(classes.items())})

    r = subprocess.run(
        ["java", "-Djava.awt.headless=true", "-jar", jar,
         "-de", dsn, "-do", ses, "-host", "KiCad"],
        capture_output=True, text=True, timeout=timeout)
    print("freerouting rc:", r.returncode)
    print(r.stdout[-2000:])
    print(r.stderr[-1000:])

    for _ in range(10):
        if os.path.exists(ses) and os.path.getsize(ses) > 0:
            break
        time.sleep(0.5)
    else:
        print("WARNING: SES file still empty after waiting - "
              "re-run this script once before treating it as a real failure")

    board2 = pcbnew.LoadBoard(backup)
    ok2 = pcbnew.ImportSpecctraSES(board2, ses)
    print("ImportSpecctraSES ok:", ok2)
    print("tracks after import:", len(list(board2.GetTracks())))

    filler = pcbnew.ZONE_FILLER(board2)
    filler.Fill(board2.Zones())
    print("zones filled:", len(board2.Zones()))

    pcbnew.SaveBoard(final, board2)
    print("Saved", final)
    return board2


def fix_gnd_connectivity(routed_board_path, gnd_net_name="GND", max_iterations=5):
    """Iteratively close real pad-to-plane disconnections after a GND plane
    + route, using fresh `kicad-cli pcb drc` each loop as ground truth
    rather than trusting the zone filler's own idea of "done": applies
    `pcb_helpers.force_solid_gnd_pads` to whichever pad(s) it finds
    disconnected, re-fills, and checks again. A loop, not a one-shot list,
    because fixing one pad can shift which OTHER pad ends up disconnected
    (zone fill is computed per-layer, not per-pad).

    A pad named in `unconnected_items` does NOT always mean `force_solid_
    gnd_pads` can fix it - sometimes the pad simply has NO copper path to
    the plane at all (the same room-constrained cause as a zone-vs-zone
    island split, see references/gnd_plane.md), and the fix is a genuine
    no-op. This function tells the two apart empirically: it only retries
    a pad it hasn't already tried fixing. If a pad is still unconnected
    the iteration right after being "fixed", it's counted as unfixable by
    this function rather than retried for every remaining iteration.

    Returns (done, remaining_pad_disconnects, remaining_island_splits) -
    `done=True` only when kicad-cli reports zero unconnected items. Any
    nonzero count remaining means the GND pour genuinely doesn't have room
    to reach every pad - this function CANNOT fix that, no matter how many
    iterations; recompact with more room (`compact_board(...,
    clearance_mm=0.5-0.6)` or more) and route again instead."""
    import re
    import pcb_helpers

    pad_pattern = re.compile(r"pad (\S+) \[.*?\] of (\S+)")
    already_tried = set()

    for i in range(max_iterations):
        drc_path = routed_board_path + ".fixgnd_drc.json"
        subprocess.run(
            ["kicad-cli", "pcb", "drc", "--severity-all", "--format", "json",
             "-o", drc_path, routed_board_path],
            capture_output=True, text=True)
        with open(drc_path) as f:
            drc = json.load(f)
        os.remove(drc_path)

        pad_fixes, island_splits = [], 0
        for u in drc.get("unconnected_items", []):
            descs = [it.get("description", "") for it in u.get("items", [])]
            if not any(f"[{gnd_net_name}]" in d or gnd_net_name in d for d in descs):
                continue
            m = next((pad_pattern.search(d) for d in descs
                      if pad_pattern.search(d)), None)
            if m:
                pad_fixes.append((m.group(2), m.group(1)))  # (ref, padnum)
            else:
                island_splits += 1

        new_pads = [p for p in pad_fixes if p not in already_tried]
        stuck_pads = [p for p in pad_fixes if p in already_tried]

        print(f"[fix_gnd_connectivity] iteration {i}: "
              f"{len(new_pads)} new pad disconnect(s), "
              f"{len(stuck_pads)} already-tried-and-still-unconnected, "
              f"{island_splits} island split(s)")

        if stuck_pads:
            print(f"[fix_gnd_connectivity] giving up on {stuck_pads} - "
                  f"force_solid_gnd_pads didn't change their DRC result, "
                  f"so this is a room problem, not a connection-style one")

        if not new_pads:
            return (len(stuck_pads) == 0 and island_splits == 0,
                    len(stuck_pads), island_splits)

        board = pcbnew.LoadBoard(routed_board_path)
        pcb_helpers.force_solid_gnd_pads(board, new_pads)
        already_tried.update(new_pads)
        filler = pcbnew.ZONE_FILLER(board)
        filler.Fill(board.Zones())
        pcbnew.SaveBoard(routed_board_path, board)

    return (False, len(pad_fixes), island_splits)


def _attempt_clearance(args):
    """One clearance_schedule attempt (compact -> plane -> route -> fix ->
    verify), as a module-level function so `multiprocessing.Pool` can
    pickle it for `route_with_gnd_plane(parallel=True)`. Not meant to be
    called directly."""
    (clearance, placed_board_path, gnd_net_name, net_currents, work_dir,
     candidate) = args
    import pcb_helpers

    tag = f"c{str(clearance).replace('.', '_')}"
    placed = os.path.join(work_dir, f"{tag}_placed.kicad_pcb")
    dsn = os.path.join(work_dir, f"{tag}.dsn")
    ses = os.path.join(work_dir, f"{tag}.ses")
    routed = os.path.join(work_dir, f"{tag}_routed.kicad_pcb")

    board = pcbnew.LoadBoard(placed_board_path)
    if candidate is None:
        # compact_board_best tries all 4 gravity corners x 3 footprint
        # orders (12 combos) and keeps the smallest - validated to beat
        # plain compact_board's single "min_min"/"default" combo on 5 of
        # 6 test boards (10-33% smaller, never worse on the 6th), at the
        # cost of ~12x compact_board's own runtime (a few seconds total
        # even on the densest board tested - negligible next to
        # Freerouting's own JVM time). See references/compaction.md.
        pcb_helpers.compact_board_best(board, clearance_mm=clearance)
    else:
        # A specific candidate from compact_board_candidates (route_with_
        # gnd_plane's n_random path) - re-compacted at THIS clearance,
        # not whatever clearance it was originally ranked at.
        pcb_helpers.apply_candidate(board, candidate, clearance_mm=clearance)
    pcb_helpers.add_gnd_plane(board, gnd_net_name=gnd_net_name)
    pcbnew.SaveBoard(placed, board)

    try:
        route(backup=placed, dsn=dsn, ses=ses, final=routed,
              net_currents=net_currents or {})
    except subprocess.TimeoutExpired:
        # A tighter compaction (compact_board_best/n_random/a candidate)
        # can make Freerouting itself take much longer, not just change
        # whether it succeeds - tested directly: the SAME placement that
        # routed in 62s before extra compaction took over 300s (timed
        # out) after. This is a real routing-difficulty cost, not a bug
        # to silently retry - treat it as a failed attempt (not a crash)
        # so the caller's escalation can move on to the next clearance or
        # candidate, same as any other failure. See references/
        # compaction.md.
        print(f"[route_with_gnd_plane] clearance={clearance}mm: "
              f"Freerouting itself timed out - treating as failed, "
              f"not success (no routed board to verify)")
        report = {"clean": False, "unconnected_pads": [],
                   "unconnected_islands": 1, "starved_thermal": 0,
                   "track_width_violations": [], "zero_area_zones": [],
                   "timed_out": True}
        return clearance, placed, report
    fix_gnd_connectivity(routed, gnd_net_name=gnd_net_name)
    report = pcb_helpers.verify_board(routed, gnd_net_name=gnd_net_name)
    return clearance, routed, report


def _is_success(report):
    return not report["unconnected_pads"] and report["unconnected_islands"] == 0


def _run_clearance_schedule(candidate, placed_board_path, gnd_net_name,
                             net_currents, work_dir, clearance_schedule,
                             parallel):
    """Tries every clearance in `clearance_schedule` for ONE compaction
    `candidate` (None = `compact_board_best`'s own default), stopping at
    the first success. Returns (success, clearance_used, report, routed,
    attempts) - `attempts` is this candidate's own (clearance, report)
    list. Shared by `route_with_gnd_plane`'s default (single-candidate)
    path and its `n_random` (multi-candidate) path."""
    task_args = [(c, placed_board_path, gnd_net_name, net_currents, work_dir,
                  candidate) for c in clearance_schedule]

    def log(clearance, report):
        print(f"[route_with_gnd_plane] clearance={clearance}mm: "
              f"unconnected_pads={len(report['unconnected_pads'])}, "
              f"unconnected_islands={report['unconnected_islands']}, "
              f"starved_thermal={report['starved_thermal']}, "
              f"track_width_violations={len(report['track_width_violations'])}")

    attempts = []

    if parallel:
        # Runs every attempt regardless, then picks by schedule order - see
        # docstring for the compute-vs-wall-clock tradeoff this implies.
        # Explicit "fork" context, not the bare default Pool - found by
        # testing, not by inspection: this machine's multiprocessing
        # default start method is "forkserver", which re-imports whatever
        # script called this function in the child process and throws
        # RuntimeError unless that caller script itself is wrapped in
        # `if __name__ == "__main__":` - an easy, surprising way for a
        # plain one-off pcbnew script (the normal way this skill gets
        # used) to crash on `parallel=True` for a reason that has nothing
        # to do with routing. "fork" (always available on Linux) forks
        # the current process image directly instead, so it doesn't care
        # how the caller's script is structured.
        import multiprocessing
        nproc = min(len(clearance_schedule), os.cpu_count() or 4)
        with multiprocessing.get_context("fork").Pool(nproc) as pool:
            results = pool.map(_attempt_clearance, task_args)
        by_clearance = {c: (routed, report) for c, routed, report in results}

        for clearance in clearance_schedule:
            routed, report = by_clearance[clearance]
            attempts.append((clearance, report))
            log(clearance, report)
            if _is_success(report):
                return True, clearance, report, routed, attempts
    else:
        # Stops at the first working clearance - never pays for a looser
        # attempt's compute on a board the tight one already handles.
        for args in task_args:
            clearance, routed, report = _attempt_clearance(args)
            attempts.append((clearance, report))
            log(clearance, report)
            if _is_success(report):
                return True, clearance, report, routed, attempts

    return False, None, report, routed, attempts


def route_with_gnd_plane(placed_board_path, final_path, gnd_net_name="GND",
                          net_currents=None, clearance_schedule=(0.3, 0.6, 0.9),
                          work_dir=None, parallel=False,
                          n_random=0, random_seed=0, max_extra_candidates=3):
    """Orchestrates the full step 6-10 recipe (compact -> GND plane ->
    route -> fix_gnd_connectivity -> verify) in one call, trying
    `clearance_schedule`'s values in order and stopping at the first one
    with no `unconnected_pads`/`unconnected_islands` (ignores `starved_
    thermal` - benign - and does NOT use the stricter `clean` flag, since
    a `track_width` violation needs `net_currents`, not more clearance,
    see references/pitfalls.md section 5). Tries tight first rather than
    always compacting loose, since tight wins real board area when it's
    enough (references/compaction.md) - only the boards that actually need
    it pay the area cost of a looser attempt.

    Each attempt restarts placement from `placed_board_path` fresh (never
    cascades one attempt's compaction onto another's). See references/
    gnd_plane.md's last section for validated results on real boards,
    including the hardest one in this skill's test set.

    If every clearance in the schedule still leaves a real defect, returns
    `success: False` honestly (with every attempt's report) rather than
    picking the least-bad attempt and calling it done - see references/
    known_limitations.md for what that would mean about the board.

    Returns {"success": bool, "clearance_used": float or None, "report":
    verify_board's dict for the stopping attempt, "attempts": [(clearance,
    report), ...] for every attempt tried}.

    `parallel=True` runs every clearance in the schedule at once (each in
    its own OS process, via `multiprocessing` - pcbnew/Freerouting/
    kicad-cli aren't known to be safe to share across threads, so this
    uses real separate processes, not threads) instead of stopping at the
    first success. Still picks the result by `clearance_schedule` order
    (prefers the tightest working one), not by whichever process finishes
    first.

    This is NOT a reliable wall-clock win, measured directly rather than
    assumed: on the hardest real test board (43 parts, needing escalation
    from 0.3mm to 0.6mm), sequential stopped after 2 attempts in 63s;
    parallel ran all 3 scheduled attempts (including the useless 0.9mm
    one, since the result is picked by schedule order regardless) and
    took 74s - slower, not faster, because 3 concurrent Freerouting JVMs
    contending for this machine's 8 cores cost more than the sequential
    version saved by not waiting on each attempt in turn. Only reach for
    `parallel=True` on a machine with clearly idle cores to spare beyond
    `len(clearance_schedule)`, and verify it actually helps on your own
    hardware rather than assuming it will - default (`False`) is the
    safer and, on ordinary hardware, probably faster choice.

    Always ranks `compact_board_candidates` (the plain 12-combo search by
    default, plus `n_random` extra random attempts if asked) and tries
    the smallest-area candidates first (up to `max_extra_candidates` of
    them) before falling back to the single PLAIN `compact_board()`
    baseline (corner="min_min", order="default" - the loosest, least
    clever packing this skill has) as the guaranteed-last attempt.

    This baseline-of-last-resort exists because of a real finding, not
    a theoretical one: the smallest-area candidate from the 12-combo
    search is NOT always actually safe. Tested directly on the Class-D
    amplifier board: its "best of 12" candidate (9,110mm², a real 19%
    area win over the plain baseline) failed clean at every clearance in
    the default schedule (0.3mm: 1 unconnected pad + a zero-area GND
    zone; 0.6mm and 0.9mm: Freerouting itself timed out) - 12 minutes of
    compute ending in honest failure. The SAME board's plain
    `compact_board()` baseline (11,275mm², no fancy search) routed clean
    in 62 seconds. So "smallest area" and "most likely to actually
    route" are NOT the same ordering - tighter packing can starve the
    router of room it needs, and that failure mode doesn't reliably
    announce itself as "a bit slower," it can be total failure or an
    outright timeout. Always keeping the plain baseline as the final
    fallback (not the best-of-12 result) is what makes this function's
    default path actually safe-by-construction rather than merely
    usually-fine. See references/compaction.md for the full writeup.

    Each extra candidate costs its own full clearance_schedule's worth
    of route+DRC cycles, which is NOT cheap - budget for up to
    `max_extra_candidates + 1` times a single attempt's runtime in the
    worst case (every candidate including the final baseline fails).
    In practice this only costs extra when the smallest/tightest
    candidates actually fail - on 5 of this skill's 6 validated test
    boards the smallest candidate succeeds on the very first (0.3mm)
    try, so this never reaches the fallback chain at all.

    `n_random` (default 0, off) additionally asks `compact_board_
    candidates` for extra random-order compaction attempts, which can
    win real further area beyond the 12-combo search (see
    `compact_board_best`'s docstring) but are ranked and tried through
    this SAME smallest-first-then-baseline chain, so they inherit the
    same safety guarantee - turning `n_random` on can only help or tie,
    never leave you worse off than leaving it off, just slower.
    Validated directly on the SCR controller (43 parts): the smallest
    random candidate (ranked 5,165mm² at 0.3mm) failed clean at 0.3mm
    but, when `apply_candidate` re-compacted the SAME candidate at
    0.6mm (the next rung, not just the candidate's frozen 0.3mm
    positions with a looser DRC check), came back `clean: True` at
    5,139mm² - beating the plain baseline's 5,650mm² by a further 9%,
    without ever needing the baseline fallback."""
    import shutil
    import tempfile

    work_dir = work_dir or tempfile.mkdtemp(prefix="route_with_gnd_plane_")

    # Rank candidates once (at the schedule's first/tightest clearance -
    # just for ranking, each is re-compacted fresh at whatever clearance
    # it's actually tried at via apply_candidate), then try the smallest
    # few before falling back to the one candidate proven safe even when
    # the "best" one isn't: the plain, loosest baseline.
    import pcb_helpers
    board = pcbnew.LoadBoard(placed_board_path)
    candidates = pcb_helpers.compact_board_candidates(
        board, clearance_mm=clearance_schedule[0], n_random=n_random,
        random_seed=random_seed)
    baseline = next(c for c in candidates
                     if c["corner"] == "min_min" and c["order_name"] == "default")
    ranked = sorted((c for c in candidates if c is not baseline),
                     key=lambda c: c["area_mm2"])
    try_list = ranked[:max_extra_candidates] + [baseline]

    all_attempts = []
    for i, candidate in enumerate(try_list):
        print(f"[route_with_gnd_plane] trying candidate {i+1}/{len(try_list)}: "
              f"{candidate['corner']}/{candidate['order_name']}, "
              f"area~{candidate['area_mm2']:.0f}mm2 (at ranking clearance)")
        cand_work_dir = os.path.join(work_dir, f"candidate_{i}")
        os.makedirs(cand_work_dir, exist_ok=True)
        success, clearance, report, routed, attempts = _run_clearance_schedule(
            candidate, placed_board_path, gnd_net_name, net_currents,
            cand_work_dir, clearance_schedule, parallel)
        all_attempts.extend(attempts)
        if success:
            shutil.copy(routed, final_path)
            return {"success": True, "clearance_used": clearance,
                    "report": report, "attempts": all_attempts}

    # Every candidate (including the guaranteed-safe plain baseline)
    # failed every clearance - save the last attempt anyway, report
    # failure honestly.
    shutil.copy(routed, final_path)
    return {"success": False, "clearance_used": None,
            "report": report, "attempts": all_attempts}


if __name__ == "__main__":
    route()
