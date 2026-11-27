#!/usr/bin/env python3
"""QUIT_MATERIAL override: same extruder moves as stock, plus PAUSE and TEMP.

Regression guard for 2026-11-27: the touchscreen Retract and the stock macro
were measured on the printer (same E and F values, +37.9 mm net); the screen
waits ~0.35 s between steps. The pack macro adds that wait (PAUSE, default 350
ms, 0 = stock timing) and the nozzle temperature (TEMP, else the current
target, else default_extruder_temp). Offline: renders the Jinja body with a
fake printer, and runs the installer's comment_block on a stock-like file.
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


def macro_body() -> str:
    text = CFG.read_text(encoding="utf-8")
    body = text.split("\ngcode:\n", 1)[1]
    return "\n".join(l[2:] if l.startswith("  ") else l for l in body.splitlines())


def render(params: dict, target: float = 0.0, homed: str = "", z: float = 134.6) -> list[str]:
    # Klipper's own delimiters: variables are {name}, blocks are {% %}.
    env = jinja2.Environment(trim_blocks=True, block_start_string="{%", block_end_string="%}",
                             variable_start_string="{", variable_end_string="}",
                             extensions=["jinja2.ext.do"])
    printer = {
        "extruder": {"target": target},
        "custom_macro": {"default_extruder_temp": 240},
        "configfile": {"settings": {"extruder": {"min_extrude_temp": 170.0}}},
        "toolhead": {"homed_axes": homed, "position": {"z": z},
                     "axis_maximum": {"x": 300.0, "y": 300.0, "z": 330.0}},
    }
    out = env.from_string(macro_body()).render(printer=printer, params=params)
    return [l.strip() for l in out.splitlines() if l.strip()]


def moves(lines: list[str]) -> list[tuple[float, int]]:
    return [(float(m.group(1)), int(m.group(2)))
            for l in lines if (m := re.fullmatch(r"G1 E(-?[\d.]+) F(\d+)", l))]


def run() -> dict:
    checks = []

    def check(name, ok, detail=""):
        checks.append({"name": name, "pass": bool(ok), "detail": detail})

    stock = [l.strip() for l in STOCK.split("\n\n")[0].splitlines()[2:]]
    stock_moves = moves(stock)
    pause = render({})
    check("moves equal the stock moves (E and F)", moves(pause) == stock_moves, moves(pause))
    check("net extrusion is +37.9 mm", abs(sum(e for e, _ in moves(pause)) - 37.9) < 1e-6)
    check("default PAUSE: 13 waits of 350 ms", pause.count("G4 P350") == 13, pause.count("G4 P350"))
    check("PAUSE=0 has no waits", not any(l.startswith("G4") for l in render({"PAUSE": "0"})))
    check("PAUSE=500 waits 500 ms", render({"PAUSE": "500"}).count("G4 P500") == 13)
    check("each wait follows a move", all(
        pause[i - 1].startswith("G1 E") for i, l in enumerate(pause) if l.startswith("G4")))
    check("temperature: default_extruder_temp without target", "M109 S240" in render({}))
    check("temperature: current target", "M109 S220" in render({}, target=220.0))
    check("temperature: TEMP wins", "M109 S235" in render({"TEMP": "235"}, target=220.0))
    check("current restored before and lowered after",
          pause.index("RESTORE_E_CURRENT") < pause.index("M109 S240")
          and pause.index("SET_E_MIN_CURRENT") > max(i for i, l in enumerate(pause) if l.startswith("G1 E")))
    check("state saved and restored",
          pause[0].startswith("SAVE_GCODE_STATE") and pause[-1].startswith("RESTORE_GCODE_STATE"))
    check("temperature: a target below min_extrude_temp is ignored",
          "M109 S240" in render({}, target=60.0) and "M109 S240" in render({}, target=169.0))
    check("temperature: a target at min_extrude_temp is used", "M109 S170" in render({}, target=170.0))
    free = render({}, homed="xyz")
    first_e = next(i for i, l in enumerate(free) if l.startswith("G1 E"))
    check("homed: rises 10 mm and goes to X10 Y295 before any E move",
          "G1 Z144.6 F600" in free and "G1 X10 Y295.0 F6000" in free
          and free.index("G1 Z144.6 F600") < free.index("G1 X10 Y295.0 F6000") < first_e
          and free.index("G90") < free.index("G1 Z144.6 F600"), free[:10])
    check("homed: Z never goes past the axis maximum", "G1 Z330.0 F600" in render({}, homed="xyz", z=325.0))
    check("homed: M400 before the purge", free.index("M400") < first_e)
    check("not homed: no move, purges in place", not any(l.startswith(("G1 X", "G1 Z")) for l in render({}, homed="")))
    check("not homed (only xy): no move", not any(l.startswith(("G1 X", "G1 Z")) for l in render({}, homed="xy")))
    sp = (REPO / "config/kamp/Start_Print.cfg").read_text(encoding="utf-8")
    body_sp = sp[sp.index("[gcode_macro START_PRINT]"):]
    after = body_sp.split("gcode:", 1)[1]
    cmds = [l.strip() for l in after.splitlines() if l.strip() and not l.strip().startswith("#")]
    check("START_PRINT restores the extruder current first, before heating and purge",
          cmds[0] == "RESTORE_E_CURRENT" and cmds.index("RESTORE_E_CURRENT") < min(
              i for i, l in enumerate(cmds) if l.startswith(("CX_ROUGH_G28", "M109", "_LINE_PURGE"))), cmds[:3])
    check("included from octera.cfg",
          "[include macros/octera-material.cfg]" in (REPO / "config/octera.cfg").read_text(encoding="utf-8"))

    install = (REPO / "install.sh").read_text(encoding="utf-8")
    check("installer comments the stock block",
          COMMENT_LINE in install)
    sh = shutil.which("sh") or shutil.which("bash")
    helpers = install[install.index("say() {"):install.index("link() {")]
    cb = install[install.index("comment_block() {"):install.index("\n}\n", install.index("comment_block() {")) + 3]
    with tempfile.TemporaryDirectory() as t:
        f = Path(t) / "gcode_macro.cfg"
        f.write_text(STOCK, encoding="utf-8", newline="\n")
        r = str(t).replace("\\", "/")
        script = ('BACKUP="%s/b"; CHECK=0; CHANGES=0; MACROS_CFG="%s/gcode_macro.cfg"\n' % (r, r)
                  + helpers + cb
                  + COMMENT_LINE + "\n")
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
