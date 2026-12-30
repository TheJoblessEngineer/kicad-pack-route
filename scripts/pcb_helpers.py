"""Placement helpers for pcbnew board-building scripts.

Core idea: measure every footprint's real courtyard edges directly via
pcbnew, after rotation, rather than assuming a symmetric offset from its
nominal center - many common footprints anchor at pin 1, not their
geometric center. See references/pitfalls.md section 1 for why this
matters and what breaks without it. Copy the functions you need into your
board-building script; this file isn't meant to be imported as-is (it has
no `design`/`fps` context of its own), it's a source of correct
implementations to reuse.

Usage pattern in a board script:

    fps = {}      # ref -> pcbnew FOOTPRINT, loaded and added to `board`
    placements = {}  # ref -> (x, y, angle_deg), filled in by place_edge

    def put(ref, x, y, angle=0):
        placements[ref] = (x, y, angle)

    # ... then use place_row/place_col/place_grid to lay things out, and at
    # the end apply `placements` to each footprint's actual position/rotation
    # and add it to the board (see hand_place pattern: set position, set
    # orientation, THEN re-measure real_offs for the board-outline bbox -
    # measuring at angle=0 and reusing that for a rotated part silently
    # mismeasures it).
"""
import pcbnew

MM = pcbnew.FromMM
TOMM = pcbnew.ToMM

GAP = 2.5        # default clear gap (mm) for 1D row/col chains
GRID_GAP_X = 8.0  # default clear gap (mm) for 2D grid tiling - see
GRID_GAP_Y = 6.0  # references/pitfalls.md #3 for why this needs to be bigger


def courtyard_offsets(fp):
    """Real (left, top, right, bottom) mm offsets of fp's courtyard from its
    anchor, in fp's CURRENT orientation. Falls back to pad bounding box if
    the footprint has no courtyard layer items, and to a fixed 5x5mm box if
    it somehow has neither (should not happen for a real KiCad footprint)."""
    anchor = fp.GetPosition()
    xs, ys = [], []
    for item in fp.GraphicalItems():
        if item.GetLayer() in (pcbnew.F_CrtYd, pcbnew.B_CrtYd):
            bb = item.GetBoundingBox()
            xs += [bb.GetLeft(), bb.GetRight()]
            ys += [bb.GetTop(), bb.GetBottom()]
    if not xs:
        for p in fp.Pads():
            bb = p.GetBoundingBox()
            xs += [bb.GetLeft(), bb.GetRight()]
            ys += [bb.GetTop(), bb.GetBottom()]
    if not xs:
        return -2.5, -2.5, 2.5, 2.5
    return (TOMM(min(xs) - anchor.x), TOMM(min(ys) - anchor.y),
            TOMM(max(xs) - anchor.x), TOMM(max(ys) - anchor.y))


def make_rot_offs(fps):
    """Returns a rot_offs(ref, angle) closure bound to a {ref: footprint}
    dict. rot_offs measures the REAL courtyard edges AFTER rotating to
    `angle`, then restores the footprint's previous orientation - this is
    what makes place_edge/place_row/place_col safe to use on any footprint
    without hand-deriving rotated dimensions yourself."""
    def rot_offs(ref, angle):
        fp = fps[ref]
        saved = fp.GetOrientationDegrees()
        if angle:
            fp.SetOrientationDegrees(angle)
        o = courtyard_offsets(fp)
        fp.SetOrientationDegrees(saved)
        return o
    return rot_offs


def make_place_edge(rot_offs, put):
    """Returns a place_edge(ref, angle, left, top) closure. `put` is your
    own put(ref, x, y, angle) that records the placement; place_edge figures
    out what (x, y) makes the part's real left/top courtyard edges land
    exactly at (left, top), and returns the real (left, top, right, bottom)
    edges so callers can chain off them."""
    def place_edge(ref, angle, left, top):
        l, t, r, b = rot_offs(ref, angle)
        x, y = left - l, top - t
        put(ref, x, y, angle)
        return left, top, x + r, y + b
    return place_edge


def make_row_col(place_edge):
    """Returns (place_row, place_col) closures bound to a place_edge."""

    def place_row(items, x0, top, gap=GAP):
        """items: (ref, angle) list, laid out left-to-right, each part's top
        edge aligned to `top`. Returns (edges_by_ref, right_edge, max_bottom)."""
        x = x0
        edges = {}
        bottoms = []
        for ref, angle in items:
            l, t, r, b = place_edge(ref, angle, x, top)
            edges[ref] = (l, t, r, b)
            bottoms.append(b)
            x = r + gap
        return edges, x - gap, max(bottoms)

    def place_col(items, left, y0, gap=GAP):
        """items: (ref, angle) list, laid out top-to-bottom, each part's left
        edge aligned to `left`. Returns (edges_by_ref, max_right, bottom_edge)."""
        y = y0
        edges = {}
        rights = []
        for ref, angle in items:
            l, t, r, b = place_edge(ref, angle, left, y)
            edges[ref] = (l, t, r, b)
            rights.append(r)
            y = b + gap
        return edges, max(rights), y - gap

    return place_row, place_col


def ipc2221_trace_width_mm(current_a, temp_rise_c=10.0, copper_oz=1.0,
                            internal_layer=True):
    """Conservative copper trace width (mm) for a given current, via the
    standard IPC-2221 formula: area_mil2 = (I / (k * dT^0.44))^(1/0.725).

    Defaults are deliberately conservative, not "typical": `internal_layer
    =True` (Freerouting picks the layer, not you, and an internal layer
    needs ~2x the cross-section of an outer one for the same rise) and
    `temp_rise_c=10.0` (lower = wider = safer). See references/
    trace_widths.md for why and validated real numbers. `copper_oz` is
    copper weight (1.0 = 1oz/35um). Returns a WIDTH - plug it into a DSN
    net-class rule or `TRACK.SetWidth(MM(...))`."""
    k = 0.024 if internal_layer else 0.048
    b, c = 0.44, 0.725
    area_mil2 = (current_a / (k * temp_rise_c ** b)) ** (1 / c)
    thickness_mil = 1.378 * copper_oz  # 1oz copper ~= 1.378 mil (35um)
    width_mil = area_mil2 / thickness_mil
    return width_mil * 0.0254  # mil -> mm


def _footprint_area_mm2(fp):
    x1, y1, x2, y2 = courtyard_offsets(fp)
    return (x2 - x1) * (y2 - y1)


def _gravity_settle(fps, corner, clearance_mm, step_mm, max_passes):
    """Core gravity-settle loop, operating on `fps` in the ORDER GIVEN -
    shared by `compact_board` (which builds that order from its `order`
    string) and `compact_board_best` (which also tries random orders).
    Not meant to be called directly - use `compact_board`."""
    sx = -1 if corner in ("min_min", "min_max") else 1
    sy = -1 if corner in ("min_min", "max_min") else 1

    def edges(fp):
        x1, y1, x2, y2 = courtyard_offsets(fp)
        p = fp.GetPosition()
        px, py = TOMM(p.x), TOMM(p.y)
        return px + x1, py + y1, px + x2, py + y2

    def overlaps(a, b):
        ax1, ay1, ax2, ay2 = a
        bx1, by1, bx2, by2 = b
        return not (ax2 + clearance_mm <= bx1 or bx2 + clearance_mm <= ax1 or
                    ay2 + clearance_mm <= by1 or by2 + clearance_mm <= ay1)

    all_edges = [edges(fp) for fp in fps]
    floor_x = (min(e[0] for e in all_edges) if sx < 0
               else max(e[2] for e in all_edges))
    floor_y = (min(e[1] for e in all_edges) if sy < 0
               else max(e[3] for e in all_edges))

    passes = 0
    moved = True
    while moved and passes < max_passes:
        moved = False
        passes += 1
        for fp in fps:
            others = [edges(o) for o in fps if o is not fp]
            for axis in ("x", "y"):
                while True:
                    pos = fp.GetPosition()
                    if axis == "x":
                        trial = pcbnew.VECTOR2I(pos.x + sx * MM(step_mm), pos.y)
                    else:
                        trial = pcbnew.VECTOR2I(pos.x, pos.y + sy * MM(step_mm))
                    fp.SetPosition(trial)
                    te = edges(fp)
                    if axis == "x":
                        floor_hit = (te[0] < floor_x - 0.01 if sx < 0
                                     else te[2] > floor_x + 0.01)
                    else:
                        floor_hit = (te[1] < floor_y - 0.01 if sy < 0
                                     else te[3] > floor_y + 0.01)
                    if floor_hit or any(overlaps(te, o) for o in others):
                        fp.SetPosition(pos)
                        break
                    moved = True
    return passes


def compact_board(board, clearance_mm=0.3, step_mm=0.5, max_passes=60,
                   corner="min_min", order="default"):
    """Post-placement 'gravity settle' pass: nudge every footprint toward
    one corner of the board's own existing extent (`corner`, default
    "min_min" = toward -x/-y), one small step at a time, stopping a part
    the instant moving it further would bring its real courtyard within
    `clearance_mm` of another part's (or past the floor). Repeats full
    passes over every footprint until nothing moves or `max_passes` is hit.

    Why this exists: place_row/place_col/place_grid group parts correctly
    but still tile them with fixed margins and sequential cascades, which
    never reclaims space a neighboring cluster left unused. See references/
    compaction.md for validated before/after numbers on 5 real boards and
    the honest limitation this heuristic has (single-direction gravity can
    get stuck short of optimal on a dense, mutually-blocking board) - use
    `compact_board_best` instead of calling this directly if you want that
    limitation addressed rather than just documented.

    `corner` is one of "min_min"/"min_max"/"max_min"/"max_max" (x/y gravity
    direction); `order` is "default" (board's own footprint order, usually
    reference order), "largest_first", or "smallest_first" (by courtyard
    area) - both exist so `compact_board_best` can retry every combination;
    "min_min"/"default" is the only one validated on its own in
    compaction.md.

    `clearance_mm` only adds margin on top of each footprint's own
    courtyard - it does not know your board's real copper/mechanical
    clearance rules. Always re-verify with `verify_board` after routing
    rather than assuming a given value is universally safe; see references/
    gnd_plane.md for why a GND-planed board may need a looser value than
    bare routing does."""
    fps = list(board.GetFootprints())
    if order == "largest_first":
        fps.sort(key=_footprint_area_mm2, reverse=True)
    elif order == "smallest_first":
        fps.sort(key=_footprint_area_mm2)
    return _gravity_settle(fps, corner, clearance_mm, step_mm, max_passes)


def compact_board_best(board, clearance_mm=0.3, step_mm=0.5, max_passes=60,
                        corners=("min_min", "min_max", "max_min", "max_max"),
                        orders=("default", "largest_first", "smallest_first"),
                        n_random=0, random_seed=0):
    """Runs `compact_board` for every (corner, order) combination
    (restoring every footprint's pre-compaction position between
    attempts), and leaves `board` compacted via whichever combo produced
    the smallest final footprint bounding-box area - this IS the "run the
    pass from multiple starting corners/orders and keep whichever result
    is smallest" experiment references/compaction.md Limitation 1 flagged
    as worth trying but not yet attempted.

    `compact_board` is a single-direction, order-dependent local heuristic:
    on a dense, mutually-blocking board, a part that would shrink the
    board if it moved toward a DIFFERENT corner (or got its turn earlier)
    never gets that chance from one fixed corner/order alone - the same
    reason "largest item first" beats arbitrary order in classic bin-
    packing heuristics. Validated directly on the 6 boards in this skill's
    test set: the 12-combo search beat plain "min_min"/"default" on 5 of 6
    (10-33% smaller - board4's H-bridge improved the most, 2069->1376mm2,
    33%) and tied it exactly on the 6th (the boost converter, where
    "min_min"/"default" was already the best of all 12). See
    references/compaction.md for the full per-board table.

    Costs ~12x `compact_board`'s own runtime (sub-second to low seconds
    per attempt on every board tested here, so a few seconds total even
    on the densest board) for a real area reduction with no downside case
    found.

    `n_random` (default 0, off) adds this many EXTRA attempts, each with a
    uniformly-random footprint order and a random corner (not just the 2
    deterministic orders above), seeded by `random_seed` for
    reproducibility. Validated directly to find further real improvements
    the 12 deterministic combos miss - but only on the denser/larger
    boards in this skill's test set, and not reliably: with
    `n_random=20`, the 43-part SCR controller got a further 8.6% smaller
    (17.5% total vs plain `compact_board`), the 38-part Class-D amp a
    further 7.2% (25.0% total), the 47-part power-supply power stage a
    further 1.4% (21.9% total) - but the 3 smaller/simpler boards tested
    (16-27 parts) got ZERO further improvement, having already reached
    their local optimum via the 12 deterministic combos. This is
    stochastic, not guaranteed: a different `random_seed`, or fewer
    random attempts, can find a smaller (or no) further improvement - at
    `n_random=10` on the same seed, the SCR controller still found its
    full improvement but the Class-D amp found none of it (the lucky
    attempt was #13). It also costs real, non-negligible wall-clock time
    that scales with board complexity, NOT a flat per-attempt cost like
    the 12 deterministic combos: `n_random=20` took 5.4s total on a
    15-part board but 79s on a 47-part one.

    MORE IMPORTANTLY, on a board that also gets a GND plane
    (`add_gnd_plane`/`route_with_gnd_plane`), a smaller board from
    `n_random` is not a free win if you just freeze and reuse its
    positions - it can directly cost the GND plane the room it needs to
    reach every pad. Tested directly: the SCR controller's `n_random=20`
    result (5,165mm², 17.5% smaller than plain `compact_board`), reused
    AS-IS, left real GND island splits at 0.3mm, 0.6mm, AND 0.9mm, where
    the SAME board reached `clean: True` on the very first attempt
    without `n_random`. This is why `compact_board_best` itself does NOT
    use `n_random` by default, and why you should not call it with
    `n_random` set and then just route the result directly.

    The safe way to use `n_random` on a GND-planed board is `route_with_
    gnd_plane(n_random=N, max_extra_candidates=K)` instead of calling
    this function directly - it uses `compact_board_candidates`/
    `apply_candidate` (below) to RE-compact each random candidate's
    (corner, order) at every clearance it tries, rather than freezing one
    attempt's positions, and falls back to this function's own safe
    default if none of the random candidates survive. Re-tested that way,
    the same SCR controller candidate came back `clean: True` at
    5,139mm² once re-compacted at 0.6mm instead of reused frozen from
    0.3mm - see references/compaction.md for the full story. If you are
    not going through `route_with_gnd_plane`, or the board has no GND
    plane at all, `n_random` on this function directly is still fine -
    just don't assume a smaller board from it is automatically routable.

    Returns (corner_used, order_used, passes, area_mm2, width_mm,
    height_mm) - `order_used` is "random#<i>" for a winning random
    attempt, matching one of the `orders` strings otherwise."""
    import random

    fps = list(board.GetFootprints())
    original_positions = [fp.GetPosition() for fp in fps]

    def restore(positions):
        for fp, pos in zip(fps, positions):
            fp.SetPosition(pos)

    def bbox_wh():
        xs1, ys1, xs2, ys2 = [], [], [], []
        for fp in fps:
            x1, y1, x2, y2 = courtyard_offsets(fp)
            p = fp.GetPosition()
            px, py = TOMM(p.x), TOMM(p.y)
            xs1.append(px + x1); ys1.append(py + y1)
            xs2.append(px + x2); ys2.append(py + y2)
        return max(xs2) - min(xs1), max(ys2) - min(ys1)

    best = None
    for corner in corners:
        for order in orders:
            restore(original_positions)
            passes = compact_board(board, clearance_mm, step_mm, max_passes,
                                    corner=corner, order=order)
            w, h = bbox_wh()
            area = w * h
            if best is None or area < best[3]:
                best = (corner, order, passes, area, w, h,
                        [fp.GetPosition() for fp in fps])

    if n_random:
        rng = random.Random(random_seed)
        for i in range(n_random):
            corner = rng.choice(corners)
            shuffled = list(fps)
            rng.shuffle(shuffled)
            restore(original_positions)
            passes = _gravity_settle(shuffled, corner, clearance_mm, step_mm,
                                      max_passes)
            w, h = bbox_wh()
            area = w * h
            if area < best[3]:
                best = (corner, f"random#{i}", passes, area, w, h,
                        [fp.GetPosition() for fp in fps])

    corner, order, passes, area, w, h, positions = best
    restore(positions)
    return corner, order, passes, area, w, h


def compact_board_candidates(board, clearance_mm=0.3, step_mm=0.5, max_passes=60,
                              corners=("min_min", "min_max", "max_min", "max_max"),
                              orders=("default", "largest_first", "smallest_first"),
                              n_random=0, random_seed=0):
    """Like `compact_board_best`, but returns EVERY candidate explored
    (not just the smallest), as a list of dicts sorted ascending by
    area_mm2: {"corner", "order_name", "order_refs", "area_mm2",
    "width_mm", "height_mm"} - the last two are there so a caller can
    also judge aspect ratio, not just area, before picking one (see
    Limitation 2 in references/compaction.md - area-only selection can
    pick a smaller but more strip-shaped board).
    `order_refs` is None for the 12 deterministic combos, or the exact
    list of footprint reference strings a random attempt used (saved so
    `apply_candidate` can replay that SAME shuffle at a different
    `clearance_mm` later - re-shuffling randomly again would not
    reproduce this candidate's area at a new clearance).

    Exists for exactly one reason: `n_random`'s extra candidates can be
    smaller but LESS likely to leave room for a GND plane to route clean
    (see the `n_random` section of `compact_board_best`'s docstring and
    references/compaction.md) - picking blindly by area alone is risky.
    This function hands back the ranked list so a caller (`route_with_
    gnd_plane`'s own `n_random` option) can try a few of the smallest
    ones against a real clearance-escalation-and-DRC schedule and fall
    back to a larger, safer candidate if they don't survive it, instead
    of committing to the single smallest one and hoping.

    Leaves `board`'s footprints at their ORIGINAL (pre-compaction)
    positions when it returns - unlike `compact_board_best`, which
    leaves the board compacted to its winning candidate. Call
    `apply_candidate` to actually compact the board to one of the
    returned candidates."""
    import random

    fps = list(board.GetFootprints())
    original_positions = [fp.GetPosition() for fp in fps]
    ref_to_fp = {fp.GetReference(): fp for fp in fps}

    def restore():
        for fp, pos in zip(fps, original_positions):
            fp.SetPosition(pos)

    def bbox_wh():
        xs1, ys1, xs2, ys2 = [], [], [], []
        for fp in fps:
            x1, y1, x2, y2 = courtyard_offsets(fp)
            p = fp.GetPosition()
            px, py = TOMM(p.x), TOMM(p.y)
            xs1.append(px + x1); ys1.append(py + y1)
            xs2.append(px + x2); ys2.append(py + y2)
        return max(xs2) - min(xs1), max(ys2) - min(ys1)

    candidates = []
    for corner in corners:
        for order in orders:
            restore()
            compact_board(board, clearance_mm, step_mm, max_passes,
                           corner=corner, order=order)
            w, h = bbox_wh()
            candidates.append({"corner": corner, "order_name": order,
                                "order_refs": None, "area_mm2": w * h,
                                "width_mm": w, "height_mm": h})

    if n_random:
        rng = random.Random(random_seed)
        for i in range(n_random):
            corner = rng.choice(corners)
            shuffled_refs = [fp.GetReference() for fp in fps]
            rng.shuffle(shuffled_refs)
            restore()
            _gravity_settle([ref_to_fp[r] for r in shuffled_refs], corner,
                             clearance_mm, step_mm, max_passes)
            w, h = bbox_wh()
            candidates.append({"corner": corner, "order_name": f"random#{i}",
                                "order_refs": shuffled_refs, "area_mm2": w * h,
                                "width_mm": w, "height_mm": h})

    restore()
    candidates.sort(key=lambda c: c["area_mm2"])
    return candidates


def pick_candidate(candidates, max_aspect_ratio=None):
    """Picks the smallest-area candidate from `compact_board_candidates`'s
    (already area-sorted) list - the plain "smallest wins" rule every
    other picker in this file uses - UNLESS `max_aspect_ratio` is given,
    in which case it picks the smallest-area candidate whose long/short
    side ratio is no worse than that bound, falling back to the plain
    smallest-area candidate if none meet it (so a bound too strict for
    this particular board can't leave you with nothing).

    Exists because area-only selection can pick a smaller but far more
    strip-shaped board than a slightly larger, much more square
    alternative sitting just a little further down the same ranked list
    - this is Limitation 2 in references/compaction.md addressed
    directly, not just left as an opportunistic side effect. Validated
    directly on the Class-D amp's 32 explored candidates: the pure-area
    winner was 8,452mm² at a 5.65:1 strip; `max_aspect_ratio=4.5` instead
    picked 9,110mm² at 4.46:1 - only 8% bigger than the area-only pick,
    but STILL 19% smaller than the plain `compact_board` baseline
    (11,275mm² at 4.96:1) and noticeably more square than either."""
    if max_aspect_ratio is not None:
        in_bound = [
            c for c in candidates
            if max(c["width_mm"], c["height_mm"]) /
               min(c["width_mm"], c["height_mm"]) <= max_aspect_ratio]
        if in_bound:
            return min(in_bound, key=lambda c: c["area_mm2"])
    return candidates[0]


def apply_candidate(board, candidate, clearance_mm=0.3, step_mm=0.5, max_passes=60):
    """Compacts `board` (assumed at its ORIGINAL, pre-compaction
    positions, as `compact_board_candidates` leaves it) using one
    candidate dict from `compact_board_candidates` - possibly at a
    DIFFERENT `clearance_mm` than the candidate was originally ranked
    at, which is the whole point: it lets a caller retry the SAME
    candidate at a looser clearance (e.g. `route_with_gnd_plane`'s
    escalation schedule) instead of only the deterministic default.
    Returns the number of gravity-settle passes used."""
    if candidate["order_refs"] is not None:
        ref_to_fp = {fp.GetReference(): fp for fp in board.GetFootprints()}
        fps = [ref_to_fp[r] for r in candidate["order_refs"]]
        return _gravity_settle(fps, candidate["corner"], clearance_mm,
                                step_mm, max_passes)
    return compact_board(board, clearance_mm, step_mm, max_passes,
                          corner=candidate["corner"],
                          order=candidate["order_name"])


def add_gnd_plane(board, gnd_net_name="GND", margin_mm=0.5,
                   thermal_gap_mm=0.25, thermal_spoke_width_mm=0.3):
    """Add a full-board GND copper pour: on a 1-copper-layer board, pour
    the whole (only) layer as GND; on a 2-layer board, pour ONLY the
    bottom layer (B.Cu), leaving the top free for routed traces. KiCad's
    own zone fill clears copper around every non-GND pad/track using the
    board's normal clearance/thermal-relief rules.

    Call ONCE on the PLACED (pre-route) board, before route_freerouting.
    route() (which re-fills every zone after importing routed tracks).
    Freerouting DOES see this zone (as a Specctra "plane" block in the
    DSN) and skips routing an explicit track to any pad already inside
    it, trusting the later pour to cover it - so a pad inside the plane's
    outline is NOT necessarily connected just because Freerouting didn't
    flag it incomplete. See references/gnd_plane.md for the three real
    failure modes this creates on a tightly-compacted board and how to
    tell them apart (`force_solid_gnd_pads`, `fix_gnd_connectivity`).

    Assumes a rectangular board outline (true for every board this skill
    builds) - uses the Edge.Cuts bounding box inset by `margin_mm`.

    Only handles 1 or 2 copper layers on purpose - for 4+ layers, which
    internal layer(s) should be GND is a real per-board decision, see
    references/pitfalls.md section 4 first."""
    layer_count = board.GetCopperLayerCount()
    if layer_count not in (1, 2):
        raise NotImplementedError(
            f"add_gnd_plane only handles 1 or 2 copper layers (board has "
            f"{layer_count}) - for more layers, which layer(s) should be "
            f"GND needs per-board judgment, see pitfalls.md section 4")

    net = None
    all_names = []
    for n in board.GetNetInfo().NetsByName().values():
        if n.GetNetname():
            all_names.append(n.GetNetname())
        if n.GetNetname() == gnd_net_name:
            net = n
            break
    if net is None:
        # "GND" is a guess, not a universal convention - a real board can
        # just as easily call its return net "Earth", "0V", "AGND", etc.
        # (found directly: a real board used "Earth"). Suggest likely
        # candidates instead of just failing blind.
        hints = [n for n in all_names if any(
            w in n.lower() for w in ("gnd", "ground", "earth", "0v", "vss"))]
        msg = f"net {gnd_net_name!r} not found on this board."
        if hints:
            msg += f" Maybe one of these: {hints}"
        raise RuntimeError(msg)

    bb = board.GetBoardEdgesBoundingBox()
    m = MM(margin_mm)
    x1, y1 = bb.GetLeft() + m, bb.GetTop() + m
    x2, y2 = bb.GetRight() - m, bb.GetBottom() - m

    layer = pcbnew.F_Cu if layer_count == 1 else pcbnew.B_Cu

    zone = pcbnew.ZONE(board)
    zone.SetLayer(layer)
    zone.SetNetCode(net.GetNetCode())
    zone.SetIsFilled(False)
    # Tighter than KiCad's 0.5mm/0.5mm defaults, to fit a compact_board-
    # tight layout without giving up thermal relief - see gnd_plane.md.
    zone.SetThermalReliefGap(MM(thermal_gap_mm))
    zone.SetThermalReliefSpokeWidth(MM(thermal_spoke_width_mm))
    outline = zone.Outline()
    outline.NewOutline()
    for x, y in [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]:
        outline.Append(int(x), int(y))
    board.Add(zone)
    return zone


def force_solid_gnd_pads(board, pad_refs):
    """Override specific pads to a SOLID (not thermal-relief) connection to
    their zone - `pad_refs` is a list of (ref, pad_number) tuples, e.g.
    [("R2", "1"), ("U2", "7")]. Use on pads `verify_board`/`kicad-cli pcb
    drc` flags as `starved_thermal`, at zero cost to board area or
    compaction. Does NOT fix every GND-plane defect - see references/
    gnd_plane.md for the room-constrained failure modes (island splits, a
    pad with truly zero copper reaching it) this can't address, and
    `fix_gnd_connectivity` for telling them apart automatically."""
    targets = set(pad_refs)
    found = set()
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        for pad in fp.Pads():
            key = (ref, pad.GetNumber())
            if key in targets:
                pad.SetLocalZoneConnection(pcbnew.ZONE_CONNECTION_FULL)
                found.add(key)
    missing = targets - found
    if missing:
        raise RuntimeError(f"pad_refs not found on this board: {missing}")


def make_place_grid(place_row):
    """Returns a place_grid(cell_rows, x0, y0, gap_x, gap_y) closure for
    tiling a repeated sub-circuit in BOTH rows and columns (for just one
    row/column, place_row/place_col alone with the smaller GAP are fine).

    cell_rows: a list of rows, each row a list of "cell item lists" (each
    an `items` list in place_row's sense - e.g. a resistor+LED pair). All
    cells assumed the same size; pitch is measured from the first cell
    placed, then reused for every other. Use gap_x/gap_y noticeably larger
    than GAP - GRID_GAP_X/GRID_GAP_Y above are a starting point, not a hard
    floor. See references/pitfalls.md section 3 for why interior cells
    need more room than a 1D chain's."""
    def place_grid(cell_rows, x0, y0, gap_x=GRID_GAP_X, gap_y=GRID_GAP_Y):
        pitch_x = pitch_y = None
        all_edges = {}
        y = y0
        max_right = 0
        for row in cell_rows:
            x = x0
            row_bottom = y
            for cell_items in row:
                edges, cell_right, cell_bottom = place_row(cell_items, x, y)
                all_edges.update(edges)
                if pitch_x is None:
                    pitch_x = (cell_right - x) + gap_x
                    pitch_y = (cell_bottom - y) + gap_y
                row_bottom = max(row_bottom, cell_bottom)
                max_right = max(max_right, cell_right)
                x += pitch_x
            y += pitch_y
        return all_edges, max_right, y - gap_y

    return place_grid


def verify_board(board_path, gnd_net_name=None):
    """Run `kicad-cli pcb drc --severity-all` independently and return a
    single, structured, honest report - this IS step 10's verification
    checklist as one function, shelling out to a fresh real DRC pass every
    call rather than trusting any script's self-report (including this
    one's caller). See references/gnd_plane.md and references/pitfalls.md
    for the full story behind each category:

    - `unconnected_pads`: (ref, pad_number) genuinely isolated - a real
      defect. May still be fixable (`force_solid_gnd_pads`) or a room
      problem; this function only reports current DRC state, see
      `fix_gnd_connectivity` for the version that tells those apart.
    - `unconnected_islands`: count of zone-vs-zone entries (no pad) - the
      pour split apart, a room problem.
    - `starved_thermal`: connected, just with fewer spokes than ideal -
      usually fine to leave.
    - `track_width_violations`: (net, length_mm) for any segment thinner
      than the board's configured minimum - a real manufacturing risk,
      not cosmetic, and invisible in Freerouting's own run log.
    - `zero_area_zones`: (net_name, layer_name) for any zone that filled
      to 0mm² - DRC alone never catches this, only checked if
      `gnd_net_name` is given (loading the board via pcbnew costs more
      than parsing DRC JSON alone).
    - `clean`: True only if every category above is empty. Cosmetic
      categories (silk overlaps, library metadata) are deliberately
      excluded - inspect the raw DRC file yourself if you need those."""
    import json
    import os
    import re
    import subprocess

    drc_path = board_path + ".verify_drc.json"
    subprocess.run(
        ["kicad-cli", "pcb", "drc", "--severity-all", "--format", "json",
         "-o", drc_path, board_path],
        capture_output=True, text=True)
    with open(drc_path) as f:
        drc = json.load(f)
    os.remove(drc_path)

    pad_pattern = re.compile(r"pad (\S+) \[.*?\] of (\S+)")
    track_pattern = re.compile(r"actual ([\d.]+)\s*mm")

    unconnected_pads, unconnected_islands = [], 0
    for u in drc.get("unconnected_items", []):
        items = u.get("items", [])
        descs = [it.get("description", "") for it in items]
        m = next((pad_pattern.search(d) for d in descs
                  if pad_pattern.search(d)), None)
        if m:
            unconnected_pads.append((m.group(2), m.group(1)))  # (ref, pad)
        else:
            unconnected_islands += 1

    starved_thermal = 0
    track_width_violations = []
    for v in drc.get("violations", []):
        if v.get("type") == "starved_thermal":
            starved_thermal += 1
        elif v.get("type") == "track_width":
            for it in v.get("items", []):
                desc = it.get("description", "")
                net_m = re.search(r"\[(\S+)\]", desc)
                len_m = track_pattern.search(desc) or re.search(
                    r"length ([\d.]+)\s*mm", desc)
                track_width_violations.append((
                    net_m.group(1) if net_m else desc,
                    float(len_m.group(1)) if len_m else None))

    zero_area_zones = []
    if gnd_net_name is not None:
        board = pcbnew.LoadBoard(board_path)
        for zone in board.Zones():
            if zone.GetFilledArea() == 0:
                layer = zone.GetLayer()
                zero_area_zones.append(
                    (zone.GetNetname(), board.GetLayerName(layer)))

    clean = (not unconnected_pads and unconnected_islands == 0
              and not track_width_violations and not zero_area_zones)

    return {
        "clean": clean,
        "unconnected_pads": unconnected_pads,
        "unconnected_islands": unconnected_islands,
        "starved_thermal": starved_thermal,
        "track_width_violations": track_width_violations,
        "zero_area_zones": zero_area_zones,
    }


def auto_net_currents(board, default_current_a=0.1, net_currents=None):
    """Fills in a nominal `default_current_a` for every real net on `board`
    that isn't already a key in `net_currents`, and returns the merged
    dict - your own explicit values always win, this only fills gaps.

    NOT a substitute for setting real currents on real power/switch nets
    (step 8) - a 2A rail left at the 0.1A default would compute a width
    far too narrow for its actual current. What this IS for: giving every
    OTHER net its own DSN width class instead of Freerouting's shared
    `kicad_default` class, which sidesteps the tight-compaction neck-down
    defect in references/pitfalls.md section 5 (a net sharing that default
    class can get routed narrower than the board's own minimum near a
    congested large pad; a net with its own class, even at a nominal
    current, has not been observed to). Validated directly: giving every
    net on a known-affected board (not just the specific ones found to
    neck down) a 0.1A nominal default, with no other change, took
    `track_width_violations` from 4 to 0 - same result as manually listing
    only the affected nets, without having to find them via DRC first.

    Pass the result as `route()`'s `net_currents` (set your real power
    nets' currents in the `net_currents` dict you pass in here FIRST, then
    call this to fill in the rest)."""
    net_currents = dict(net_currents or {})
    for net in board.GetNetInfo().NetsByName().values():
        name = net.GetNetname()
        if name and name not in net_currents:
            net_currents[name] = default_current_a
    return net_currents
