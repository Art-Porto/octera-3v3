#!/usr/bin/env python3
"""Material macros of the pack: QUIT_MATERIAL, OCTERA_LOAD_MATERIAL, START_PRINT.

Regression guard for 2026-11-27. The touchscreen Retract and the stock macro
were measured on the printer (same E and F values, +37.9 mm net); the screen
waits ~0.35 s between steps. A first test print then failed: the stock
LOAD_MATERIAL purged 160 mm in the air, the strand dried on the nozzle and the
homes touched the bed through it (first layer ~20 mm high); LOAD/QUIT also left
the extruder at 0.27 A. Offline: the Jinja bodies are rendered with a fake
printer (Klipper's own delimiters), and the installer's comment_block runs on
a stock-like file.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import jinja2

REPO = Path(__file__).resolve().parents[1]
CFG = REPO / "config/macros/octera-material.cfg"
START = REPO / "config/kamp/Start_Print.cfg"
COMMENT_LINE = 'comment_block "$MACROS_CFG" ' + "'" + "\\[gcode_macro QUIT_MATERIAL\\]" + "'"
STOCK = """[gcode_macro QUIT_MATERIAL]
gcode:
  SAVE_GCODE_STATE NAME=myMoveState
  RESTORE_E_CURRENT
  M109 S{printer.custom_macro.default_extruder_temp}
  M83
  G1 E100 F300
  G1 E-15 F3000
  G1 E-22.4700 F2400
  G1 E-6.4200 F1200
  G1 E-3.2100 F720
  G1 E5.0000 F356
  G1 E-5.0000 F384
  G1 E5.0000 F412
  G1 E-5.0000 F440
  G1 E5.0000 F467
  G1 E-5.0000 F495
  G1 E5.0000 F523
  G1 E-5.0000 F3000
  G1 E-15 F3000
  SET_E_MIN_CURRENT
  RESTORE_GCODE_STATE NAME=myMoveState

[gcode_macro Qmode]
gcode:
  M400
"""


class Raised(Exception):
    pass


def body_of(path: Path, section: str) -> str:
    text = path.read_text(encoding="utf-8")
    block = text[text.index("[gcode_macro %s]" % section):]
    block = re.split(r"\n\[|\n# [A-Z]", block[1:], maxsplit=1)[0]
    body = block.split("gcode:", 1)[1]
    return "\n".join(l[2:] if l.startswith("  ") else l for l in body.splitlines())


def render(path: Path, section: str, params: dict, **kw) -> list[str]:
    env = jinja2.Environment(trim_blocks=True, block_start_string="{%", block_end_string="%}",
                             variable_start_string="{", variable_end_string="}",
                             extensions=["jinja2.ext.do"])

    def action_raise_error(msg):
        raise Raised(msg)

    env.globals["action_raise_error"] = action_raise_error
    env.globals["action_respond_info"] = lambda msg: ""
    printer = {
        "extruder": {"target": kw.get("target", 0.0), "can_extrude": "True"},
        "gcode_macro PAUSE": {"extrude": 5.0},
        "gcode_macro PRINTER_PARAM": {"hotend_temp": kw.get("hotend", 0)},
        "pause_resume": {"is_paused": kw.get("paused", False)},
        "custom_macro": {"default_extruder_temp": 240, "default_bed_temp": 55, "g28_ext_temp": 140},
        "configfile": {"settings": {"extruder": {"min_extrude_temp": 170.0},
                                    "printer": {"max_accel": 5000}}},
        "toolhead": {"homed_axes": kw.get("homed", ""),
                     "axis_maximum": {"x": 304.0, "y": 305.0, "z": 330.0}},
        "gcode_move": {"gcode_position": {"z": kw.get("z", 134.6)},
                       "homing_origin": {"z": kw.get("origin", 0.0)}},
        "print_stats": {"state": kw.get("state", "standby")},
        "save_variables": {"variables": ({} if kw.get("retracted") is None
                                         else {"octera_filament_retracted": kw["retracted"]})},
        "gcode_macro START_PRINT": {"prepare": kw.get("prepare", 0)},
        "output_pin ADAPTIVE_BED_MESH": {"value": 1},
        "output_pin FULL_BED_MESH": {"value": 0},
        "output_pin ADAPTIVE_PURGE_LINE": {"value": 1},
        "bed_mesh": {"profile_name": "default"},
    }
    out = env.from_string(body_of(path, section)).render(printer=printer, params=params)
    return [l.strip() for l in out.splitlines() if l.strip() and not l.strip().startswith("#")]


def quit_(params=None, **kw):
    return render(CFG, "OCTERA_QUIT_MATERIAL", params or {}, **kw)


def load_(params=None, **kw):
    return render(CFG, "OCTERA_LOAD_MATERIAL", params or {}, **kw)


def start(params=None, **kw):
    return render(START, "START_PRINT", params or {}, **kw)


def moves(lines):
    return [(float(m.group(1)), int(m.group(2)))
            for l in lines if (m := re.fullmatch(r"G1 E(-?[\d.]+) F(\d+)", l))]


def run() -> dict:
    checks = []

    def check(name, ok, detail=""):
        checks.append({"name": name, "pass": bool(ok), "detail": detail})

    # --- QUIT_MATERIAL -------------------------------------------------------
    stock = [l.strip() for l in STOCK.split("\n\n")[0].splitlines()[2:]]
    stock_tail = moves(stock)[1:]
    idle = quit_()
    check("idle: purge 100 mm like stock, same retract steps", moves(idle)[0] == (100.0, 300)
          and moves(idle)[1:] == stock_tail, moves(idle)[:3])
    check("idle: net extrusion +37.9 mm", abs(sum(e for e, _ in moves(idle)) - 37.9) < 1e-6)
    inprint = quit_(state="printing")
    check("in a print: purge 100 mm as well", moves(inprint)[0] == (100.0, 300), moves(inprint)[:2])
    check("in a print: the retract is the same 62.1 mm",
          abs(sum(e for e, _ in moves(inprint)) - 37.9) < 1e-6)
    check("paused counts as a print", moves(quit_(state="paused"))[0] == (100.0, 300))
    check("PURGE overrides the state", moves(quit_({"PURGE": "30"}, state="printing"))[0] == (30.0, 300))
    check("default PAUSE: 13 waits of 350 ms", idle.count("G4 P350") == 13, idle.count("G4 P350"))
    check("PAUSE=0 has no waits", not any(l.startswith("G4") for l in quit_({"PAUSE": "0"})))
    check("each wait follows a move", all(
        idle[i - 1].startswith("G1 E") for i, l in enumerate(idle) if l.startswith("G4")))
    check("temperature: default without target", "M109 S240" in idle)
    check("temperature: current target", "M109 S220" in quit_(target=220.0))
    check("temperature: TEMP wins", "M109 S235" in quit_({"TEMP": "235"}, target=220.0))
    check("temperature: a target below min_extrude_temp is ignored",
          "M109 S240" in quit_(target=60.0) and "M109 S240" in quit_(target=169.0))
    check("temperature: a target at min_extrude_temp is used", "M109 S170" in quit_(target=170.0))
    check("current restored before and lowered after", idle.index("RESTORE_E_CURRENT") < idle.index("M109 S240")
          and idle.index("SET_E_MIN_CURRENT") > max(i for i, l in enumerate(idle) if l.startswith("G1 E")))
    check("state saved and restored", idle[0].startswith("SAVE_GCODE_STATE") and idle[-1].startswith("RESTORE_GCODE_STATE"))
    free = quit_(homed="xyz")
    first_e = next(i for i, l in enumerate(free) if l.startswith("G1 E"))
    check("homed: rises 10 mm and goes to X10 Y300 before any E move",
          free.index("G90") < free.index("G1 Z144.6 F600") < free.index("G1 X10 Y300.0 F6000") < first_e
          and free.index("M400") < first_e, free[:8])
    check("homed: Z never goes past the axis maximum", "G1 Z330.0 F600" in quit_(homed="xyz", z=325.0))
    check("homed: the Z limit follows the Z offset (gcode coordinates)",
          "G1 Z329.5 F600" in quit_(homed="xyz", z=325.0, origin=0.5))
    check("not homed: no move, purges in place",
          not any(l.startswith(("G1 X", "G1 Z")) for l in quit_(homed="")) and not any(
              l.startswith(("G1 X", "G1 Z")) for l in quit_(homed="xy")))
    dry = quit_({"DRY": "1"}, homed="xyz")
    check("DRY=1: only the move, no heat, no E, no current change",
          "G1 X10 Y300.0 F6000" in dry and not any(
              l.startswith(("M109", "G1 E", "RESTORE_E", "SET_E", "G4", "M83")) for l in dry), dry)

    # --- OCTERA_LOAD_MATERIAL -----------------------------------------------
    ld = load_(homed="xyz", retracted=1)
    check("load: default 75 mm (62.1 retracted + 12.9) at 3 mm/s after heating",
          ld.index("M109 S240") < ld.index("G1 E75.0 F180"), ld)
    check("load: LENGTH and TEMP", "G1 E70.0 F180" in load_({"LENGTH": "70", "TEMP": "230"}, homed="xyz", retracted=1)
          and "M109 S230" in load_({"LENGTH": "70", "TEMP": "230"}, homed="xyz", retracted=1))
    check("load: never lowers the extruder current", "SET_E_MIN_CURRENT" not in ld and "RESTORE_E_CURRENT" in ld)
    check("load: keeps Z (above 10), goes to the corner, then feeds",
          ld.index("G1 Z134.6 F600") < ld.index("G1 X10 Y300.0 F6000") < ld.index("G1 E75.0 F180"))
    check("load: clears the retracted mark after feeding",
          ld.index("G1 E75.0 F180") < ld.index("SAVE_VARIABLE VARIABLE=octera_filament_retracted VALUE=0"))
    for name, kw in (("mark 0", {"retracted": 0}), ("no mark", {})):
        sk = load_(homed="xyz", **kw)
        check("load: %s skips the load, nothing moves or extrudes" % name,
              not any(l.startswith(("G1", "M109", "RESTORE_E", "SAVE_VARIABLE", "SAVE_GCODE")) for l in sk), sk)
    ldd = load_({"DRY": "1"}, homed="xyz", retracted=0)
    check("load DRY=1: moves only, ignores and keeps the mark", "G1 X10 Y300.0 F6000" in ldd and not any(
        l.startswith(("M109", "G1 E", "RESTORE_E", "SET_E", "SAVE_VARIABLE")) for l in ldd), ldd)
    try:
        load_(homed="xy", retracted=1)
        raised = False
    except Raised:
        raised = True
    check("load: refuses without X, Y and Z homed when it would load", raised)
    skipped = load_(homed="", retracted=0)
    check("load: mark 0 and not homed: no error, no move, no extrusion",
          not any(l.startswith(("G1", "G91", "M109", "SAVE_VARIABLE")) for l in skipped), skipped)
    check("load: no mark and not homed: skips too", not any(l.startswith("G1") for l in load_(homed="")))
    try:
        load_({"DRY": "1"}, homed="", retracted=0)
        raised_dry = False
    except Raised:
        raised_dry = True
    check("load: DRY=1 not homed still refuses", raised_dry)
    check("load: Z=10 but never down: Z3 -> 10, Z30 stays, Z325 with origin 0.5 stays",
          "G1 Z10.0 F600" in load_(homed="xyz", z=3.0, retracted=1)
          and "G1 Z30.0 F600" in load_(homed="xyz", z=30.0, retracted=1)
          and "G1 Z325.0 F600" in load_(homed="xyz", z=325.0, origin=0.5, retracted=1))
    check("quit: a real run marks the filament retracted, after the retract",
          idle.index("SAVE_VARIABLE VARIABLE=octera_filament_retracted VALUE=1") > max(
              i for i, l in enumerate(idle) if l.startswith("G1 E")))
    check("quit: DRY=1 leaves the mark alone", not any(l.startswith("SAVE_VARIABLE") for l in dry))

    # --- START_PRINT ---------------------------------------------------------
    p = {"EXTRUDER_TEMP": "230", "BED_TEMP": "55", "LOAD": "1"}
    s0 = start(p, prepare=0)

    def idx(lines, pre):
        return next(i for i, l in enumerate(lines) if l.startswith(pre))

    check("prepare=0: restore current, bed on, home, nozzle clean, mesh, load, park, purge line, in this order",
          idx(s0, "RESTORE_E_CURRENT") == 0
          and idx(s0, "RESTORE_E_CURRENT") < idx(s0, "M140 S55") < idx(s0, "CX_ROUGH_G28")
          < idx(s0, "CX_NOZZLE_CLEAR") < idx(s0, "ACCURATE_G28") < idx(s0, "OCTERA_MESH_REUSE_OR_CALIBRATE")
          < idx(s0, "OCTERA_LOAD_MATERIAL") < idx(s0, "_SMART_PARK") < idx(s0, "_LINE_PURGE"), s0)
    check("prepare=0: the load gets the print temperature and no length of its own",
          "OCTERA_LOAD_MATERIAL TEMP=230" in s0)
    check("prepare=0: LOAD_LENGTH is passed on",
          "OCTERA_LOAD_MATERIAL LENGTH=70 TEMP=230" in start({**p, "LOAD_LENGTH": "70"}, prepare=0))
    s1 = start(p, prepare=1)
    check("prepare=1: the load comes before the purge line and without homing",
          "CX_ROUGH_G28 EXTRUDER_TEMP=230 BED_TEMP=55" not in s1 and idx(s1, "PRINT_PREPARE_CLEAR")
          < idx(s1, "OCTERA_LOAD_MATERIAL") < idx(s1, "_LINE_PURGE"), s1[:10])
    plain0 = start({"EXTRUDER_TEMP": "230", "BED_TEMP": "55"}, prepare=0)
    plain1 = start({"EXTRUDER_TEMP": "230"}, prepare=1)
    check("no LOAD param still goes through the load macro (it skips by the mark)",
          any(l.startswith("OCTERA_LOAD") for l in plain0 + plain1))
    check("the current is never lowered in START_PRINT", not any("SET_E_MIN_CURRENT" in l for l in s0 + s1))
    check("included from octera.cfg",
          "[include macros/octera-material.cfg]" in (REPO / "config/octera.cfg").read_text(encoding="utf-8"))

    # --- v1.3.3: lift after the last extrusion, default load, stock load -----
    LIFT = ["G91", "G1 Z20.0 F1200", "G90"]

    def has_lift(lines, at):
        return lines[at:at + 3] == LIFT

    qh = quit_(homed="xyz", z=100.0)
    purge_i = qh.index("G1 E100.0 F300")
    first_retract = next(i for i, l in enumerate(qh) if l.startswith("G1 E-"))
    check("quit: lifts 20 mm after the purge and before the first retract",
          has_lift(qh, qh.index("G91")) and purge_i < qh.index("G91") < first_retract, qh[:12])
    check("quit: DRY=1 lifts too, without E", has_lift(quit_({"DRY": "1"}, homed="xyz", z=100.0),
          quit_({"DRY": "1"}, homed="xyz", z=100.0).index("G91")))
    check("quit: the lift is capped at the axis maximum (and at origin offset)",
          "G1 Z10.0 F1200" in quit_(homed="xyz", z=310.0)
          and "G91" not in quit_(homed="xyz", z=325.0))
    qn = quit_(homed="")
    check("quit: not homed, no Z move at all", not any(l.startswith(("G91", "G1 Z")) for l in qn))
    lh = load_(homed="xyz", z=3.0, retracted=1)
    check("load: lifts 20 mm after the feed", has_lift(lh, lh.index("G91"))
          and lh.index("G1 E75.0 F180") < lh.index("M400", lh.index("G1 E75.0 F180")) < lh.index("G91"), lh)
    ld_dry = load_({"DRY": "1"}, homed="xyz", z=3.0, retracted=1)
    check("load: DRY=1 lifts too", has_lift(ld_dry, ld_dry.index("G91")))
    check("load: skipped (mark 0) does not move or lift",
          not any(l.startswith(("G91", "G1")) for l in load_(homed="xyz", retracted=0)))
    sl = render(CFG, "OCTERA_PANEL_LOAD_MATERIAL", {}, homed="xyz", z=50.0)
    check("stock load: feeds 160 mm, clears the mark, then lifts, in this order",
          sl.index("G1 E160 F180") < sl.index("SAVE_VARIABLE VARIABLE=octera_filament_retracted VALUE=0")
          < sl.index("G91") and has_lift(sl, sl.index("G91")), sl)
    check("stock load: state saved and restored, fans handled",
          sl[0] == "LOAD_MATERIAL_CLOSE_FAN2" and any(l.startswith("SAVE_GCODE_STATE") for l in sl)
          and sl[-1].startswith("RESTORE_GCODE_STATE"))
    sn = render(CFG, "OCTERA_PANEL_LOAD_MATERIAL", {}, homed="")
    check("stock load: not homed, still feeds and clears the mark, but no Z move",
          "G1 E160 F180" in sn and "SAVE_VARIABLE VARIABLE=octera_filament_retracted VALUE=0" in sn
          and not any(l.startswith(("G91", "G1 Z")) for l in sn))
    # --- the touchscreen runs the stock names by sending their lines raw ------------
    # (seen 2026-11-28: Jinja blocks and unknown {names} arrive as they are, the
    # screen stuck on RETRACT). Each stock-name body must be plain G-code lines.
    plain = re.compile(r"[A-Z][A-Z0-9_]*( [A-Z_0-9]+=[^\s{}%]+)*")
    for stock, real in (("QUIT_MATERIAL", "OCTERA_QUIT_MATERIAL"), ("LOAD_MATERIAL", "OCTERA_PANEL_LOAD_MATERIAL")):
        raw = body_of(CFG, stock)
        lines = [l.strip() for l in raw.splitlines() if l.strip() and not l.strip().startswith("#")]
        check("screen: %s body is only plain lines (no Jinja blocks, no braces)" % stock,
              lines and not any(c in raw for c in "{}%") and all(plain.fullmatch(l) for l in lines), lines)
        check("screen: %s runs %s" % (stock, real), lines == [real], lines)
    # --- temperature during a pause --------------------------------------------------
    def m109(lines):
        return [l for l in lines if l.startswith("M109")]
    check("pause: quit without TEMP uses the temperature the PAUSE saved",
          m109(quit_(homed="xyz", paused=True, hotend=225, target=140)) == ["M109 S225"])
    check("pause: quit with the saved temperature below min_extrude_temp falls back to 240",
          m109(quit_(homed="xyz", paused=True, hotend=150, target=140)) == ["M109 S240"])
    check("pause: quit with nothing saved falls back to 240",
          m109(quit_(homed="xyz", paused=True, hotend=0, target=140)) == ["M109 S240"])
    check("pause: explicit TEMP wins",
          m109(quit_({"TEMP": "200"}, homed="xyz", paused=True, hotend=225)) == ["M109 S200"])
    check("no pause: quit keeps the target (>= min) and the 240 default, ignoring a stale saved value",
          m109(quit_(homed="xyz", target=220, hotend=225)) == ["M109 S220"]
          and m109(quit_(homed="xyz", target=0, hotend=225)) == ["M109 S240"])
    check("pause: load uses the saved temperature; stale value outside a pause is ignored",
          m109(load_(homed="xyz", retracted=1, paused=True, hotend=225, target=140)) == ["M109 S225"]
          and m109(load_(homed="xyz", retracted=1, hotend=225, target=0)) == ["M109 S240"])
    check("pause: panel load uses the saved temperature, else the 240 default",
          m109(render(CFG, "OCTERA_PANEL_LOAD_MATERIAL", {}, homed="xyz", z=50.0, paused=True, hotend=225)) == ["M109 S225"]
          and m109(render(CFG, "OCTERA_PANEL_LOAD_MATERIAL", {}, homed="xyz", z=50.0, hotend=225)) == ["M109 S240"])
    d0 = start({"EXTRUDER_TEMP": "230", "BED_TEMP": "55"}, prepare=0)
    d1 = start({"EXTRUDER_TEMP": "230"}, prepare=1)
    check("start: no LOAD param loads by default (before the park)",
          idx(d0, "OCTERA_LOAD_MATERIAL") < idx(d0, "_SMART_PARK") and any(l.startswith("OCTERA_LOAD") for l in d1))
    check("start: LOAD=0 skips it",
          not any(l.startswith("OCTERA_LOAD") for l in start({"EXTRUDER_TEMP": "230", "LOAD": "0"}, prepare=0)
                  + start({"EXTRUDER_TEMP": "230", "LOAD": "0"}, prepare=1)))

    tl1 = render(CFG, "END_PRINT_POINT_WITHOUT_LIFTING", {}, homed="xyz", z=11.8, retracted=1)
    check("timelapse hook: mark 1 (after QUIT) -> only M400", tl1 == ["M400"], tl1)
    stock_seq = ["G91", "G1 E-1.0 F180", "G1 E-5.0 F4000", "G1 Z2.0 F600", "G90", "G1 X294.0 Y152.5 F12000"]
    for name, kw in (("mark 0", {"retracted": 0}), ("no mark", {})):
        t = render(CFG, "END_PRINT_POINT_WITHOUT_LIFTING", {}, homed="xyz", z=11.8, **kw)
        check("timelapse hook: %s -> the stock sequence, in order" % name, t == stock_seq, t)
    check("timelapse hook: not homed and no mark -> no move",
          not any(l.startswith("G1") for l in render(CFG, "END_PRINT_POINT_WITHOUT_LIFTING", {}, homed="")))
    import configparser
    cp = configparser.RawConfigParser(strict=False, interpolation=None)
    try:
        cp.read_string(CFG.read_text(encoding="utf-8"))
        parsed = all(("gcode_macro " + n) in cp.sections() for n in (
            "QUIT_MATERIAL", "OCTERA_QUIT_MATERIAL", "OCTERA_LOAD_MATERIAL", "LOAD_MATERIAL",
            "OCTERA_PANEL_LOAD_MATERIAL", "END_PRINT_POINT_WITHOUT_LIFTING"))
    except configparser.Error as err:
        parsed = False
        print(err)
    check("octera-material.cfg parses like Klipper's config reader (no stray lines)", parsed)
    # --- installer -----------------------------------------------------------
    install = (REPO / "install.sh").read_text(encoding="utf-8")
    check("installer comments the stock block", COMMENT_LINE in install)
    check("installer comments the stock timelapse hook",
          'comment_block "$MACROS_CFG" ' + "'" + "\[gcode_macro END_PRINT_POINT_WITHOUT_LIFTING\]" + "'" in install)
    check("installer comments the stock LOAD_MATERIAL too",
          'comment_block "$MACROS_CFG" ' + "'" + "\[gcode_macro LOAD_MATERIAL\]" + "'" in install)
    sh = shutil.which("sh") or shutil.which("bash")
    helpers = install[install.index("say() {"):install.index("link() {")]
    cb = install[install.index("comment_block() {"):install.index("\n}\n", install.index("comment_block() {")) + 3]
    with tempfile.TemporaryDirectory() as t:
        f = Path(t) / "gcode_macro.cfg"
        f.write_text(STOCK, encoding="utf-8", newline="\n")
        r = str(t).replace("\\", "/")
        script = ('BACKUP="%s/b"; CHECK=0; CHANGES=0; MACROS_CFG="%s/gcode_macro.cfg"\n' % (r, r)
                  + helpers + cb + COMMENT_LINE + "\n")
        done = subprocess.run([sh, "-ec", script], capture_output=True, text=True)
        left = f.read_text(encoding="utf-8")
        active = [l for l in left.splitlines() if l.startswith("[gcode_macro QUIT_MATERIAL]")]
        check("stock block commented, the next macro untouched",
              not active and "[gcode_macro Qmode]" in left and "#[gcode_macro QUIT_MATERIAL]" in left,
              done.stdout[-200:] + done.stderr[-200:])
    return {"pass": all(c["pass"] for c in checks), "checks": checks}


if __name__ == "__main__":
    outcome = run()
    print(json.dumps(outcome, indent=2))
    sys.exit(0 if outcome["pass"] else 1)
