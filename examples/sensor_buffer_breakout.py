"""Worked example: a 2-channel sensor buffer breakout, placed and routed end to end.
Run from anywhere:  python3 examples/sensor_buffer_breakout.py   (uses the system Python with pcbnew)
Outputs go to examples/out/. Mirrors evals/sensor-buffer-breakout-basic.
Topology (step 1):
  IN  : J1 1x04 header (VCC, GND, SIG_A, SIG_B)
  CH A: R1 SIG_A->DIV_A, R2 DIV_A->GND  -> U1A buffer (IN+=DIV_A, OUT_A=IN-)
  CH B: R3 SIG_B->DIV_B, R4 DIV_B->GND  -> U1B buffer (IN+=DIV_B, OUT_B=IN-)
  PWR : U1 dual op-amp SOIC-8 (LM358 pinout), C1 100n VCC-GND decoupling
        (compaction optimizes area, not proximity: C1 may not end up next to U1)
  OUT : J2 1x03 header (OUT_A, OUT_B, GND)
Signal flow left -> right: J1 | dividers | U1+C1 | J2
"""
import os, sys
import pcbnew

SK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")
sys.path.insert(0, SK)
import pcb_helpers as H
import route_freerouting as RF

W = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
os.makedirs(W, exist_ok=True)
FPLIB = os.environ.get("KICAD_FOOTPRINT_DIR", "/usr/share/kicad/footprints")  # adjust for your KiCad install
MM = pcbnew.FromMM

board = pcbnew.BOARD()
board.SetCopperLayerCount(2)
io = pcbnew.PCB_IO_MGR.FindPlugin(pcbnew.PCB_IO_MGR.KICAD_SEXP)

nets = {}
def net(name):
    if name not in nets:
        n = pcbnew.NETINFO_ITEM(board, name)
        board.Add(n)
        nets[name] = n
    return nets[name]

fps = {}
def add(ref, lib, name, value, pinnets):
    fp = io.FootprintLoad(f"{FPLIB}/{lib}.pretty", name)
    fp.SetReference(ref)
    fp.SetValue(value)
    board.Add(fp)
    for pad in fp.Pads():
        n = pinnets.get(pad.GetNumber())
        if n:
            pad.SetNet(net(n))
    fps[ref] = fp

R = ("Resistor_SMD", "R_0805_2012Metric")
add("J1", "Connector_PinHeader_2.54mm", "PinHeader_1x04_P2.54mm_Vertical", "IN",
    {"1": "VCC", "2": "GND", "3": "SIG_A", "4": "SIG_B"})
add("R1", *R, "10k", {"1": "SIG_A", "2": "DIV_A"})
add("R2", *R, "10k", {"1": "DIV_A", "2": "GND"})
add("R3", *R, "10k", {"1": "SIG_B", "2": "DIV_B"})
add("R4", *R, "10k", {"1": "DIV_B", "2": "GND"})
add("U1", "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", "LM358",
    {"1": "OUT_A", "2": "OUT_A", "3": "DIV_A", "4": "GND",
     "5": "DIV_B", "6": "OUT_B", "7": "OUT_B", "8": "VCC"})
add("C1", "Capacitor_SMD", "C_0805_2012Metric", "100n", {"1": "VCC", "2": "GND"})
add("J2", "Connector_PinHeader_2.54mm", "PinHeader_1x03_P2.54mm_Vertical", "OUT",
    {"1": "OUT_A", "2": "OUT_B", "3": "GND"})

# --- step 3/4: place from real courtyard edges, chaining off returned edges
placements = {}
def put(ref, x, y, angle=0):
    placements[ref] = (x, y, angle)
rot_offs = H.make_rot_offs(fps)
place_edge = H.make_place_edge(rot_offs, put)
place_row, place_col = H.make_row_col(place_edge)

x0, y0 = 100.0, 100.0
_, j1_r, j1_b = place_col([("J1", 0)], x0, y0)
_, div_r, div_b = place_col([("R1", 90), ("R2", 90), ("R3", 90), ("R4", 90)], j1_r + 2.5, y0, gap=1.5)
_, u_r, u_b = place_col([("U1", 0), ("C1", 0)], div_r + 2.5, y0, gap=1.5)
_, j2_r, j2_b = place_col([("J2", 0)], u_r + 2.5, y0)

for ref, (x, y, a) in placements.items():
    fp = fps[ref]
    fp.SetOrientationDegrees(a)
    fp.SetPosition(pcbnew.VECTOR2I(MM(x), MM(y)))

# --- step 6: compaction (best of 12)
H.compact_board_best(board, clearance_mm=0.3)

# outline: tight rectangle around the real courtyards (+1.5 mm)
xs, ys = [], []
for fp in fps.values():
    l, t, r, b = H.courtyard_offsets(fp)
    px, py = pcbnew.ToMM(fp.GetPosition().x), pcbnew.ToMM(fp.GetPosition().y)
    xs += [px + l, px + r]; ys += [py + t, py + b]
m = 1.5
x1, y1, x2, y2 = min(xs) - m, min(ys) - m, max(xs) + m, max(ys) + m
rect = pcbnew.PCB_SHAPE(board)
rect.SetShape(pcbnew.SHAPE_T_RECT)
rect.SetLayer(pcbnew.Edge_Cuts)
rect.SetStart(pcbnew.VECTOR2I(MM(x1), MM(y1)))
rect.SetEnd(pcbnew.VECTOR2I(MM(x2), MM(y2)))
rect.SetWidth(MM(0.1))
board.Add(rect)
print(f"board outline: {x2-x1:.1f} x {y2-y1:.1f} mm = {(x2-x1)*(y2-y1):.0f} mm^2")

# --- step 7: GND plane on B.Cu
H.add_gnd_plane(board, gnd_net_name="GND")
placed = os.path.join(W, "sensor_buffer_placed.kicad_pcb")
pcbnew.SaveBoard(placed, board)

# --- step 8/9: route with real Freerouting (signal-level currents only)
routed = os.path.join(W, "sensor_buffer_routed.kicad_pcb")
RF.route(backup=placed, dsn=os.path.join(W, "work.dsn"), ses=os.path.join(W, "work.ses"),
         final=routed, net_currents={"VCC": 0.1, "GND": 0.1})
RF.fix_gnd_connectivity(routed, gnd_net_name="GND")

# --- step 10: independent verification
report = H.verify_board(routed, gnd_net_name="GND")
print("verify:", report)
