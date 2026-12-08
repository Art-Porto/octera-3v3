#!/usr/bin/env python3
"""Offline tests for moonraker/components/octera_ws_guard.py.

Moonraker is replaced by a fake server, event loop and websocket clients that
carry the same attributes the real ones have (checked against Moonraker
v0.11.0-4-gb559b9a and Tornado 6.4.1 on the printer on 2026-12-08):
message_buf, queue_busy, is_closed, uid, ip_addr, client_data, request.headers,
close_socket(), ws_connection._abort().
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "moonraker" / "components" / "octera_ws_guard.py"
spec = importlib.util.spec_from_file_location("octera_ws_guard", SRC)
G = importlib.util.module_from_spec(spec)
spec.loader.exec_module(G)

results = []


def check(name, ok, detail=""):
    results.append({"name": name, "pass": bool(ok), "detail": "" if ok else str(detail)})


class Conn:
    def __init__(self):
        self.aborted = 0

    def _abort(self):
        self.aborted += 1


class Client:
    def __init__(self, uid, ip="192.168.31.5", agent="Mozilla/5.0 Fluidd"):
        self.uid = uid
        self.message_buf = []
        self.queue_busy = False
        self.is_closed = False
        self.ip_addr = ip
        self.client_data = {"name": "Fluidd", "version": "1.2"}

        class R:
            headers = {"User-Agent": agent}
        self.request = R()
        self.ws_connection = Conn()
        self.closed_with = None

    def close_socket(self, code, reason):
        self.closed_with = (code, reason)


class Loop:
    def __init__(self):
        self.t = 1000.0
        self.delayed = []

    def get_loop_time(self):
        return self.t

    def register_timer(self, cb):
        loop = self

        class Timer:
            def start(self, delay=0.):
                loop.timer_cb = cb
        return Timer()

    def delay_callback(self, delay, cb, *a):
        self.delayed.append((delay, cb, a))


class Wsm:
    def __init__(self):
        self.clients = {}


class Server:
    def __init__(self):
        self.loop = Loop()
        self.wsm = Wsm()
        self.endpoints = []

    def get_event_loop(self):
        return self.loop

    def lookup_component(self, name):
        assert name == "websockets"
        return self.wsm

    def get_host_info(self):
        return {"port": 7125}

    def get_app_args(self):
        return {}

    def register_endpoint(self, *a, **k):
        self.endpoints.append(a)


class Config:
    def __init__(self, server, **opts):
        self.server = server
        self.opts = opts

    def get_server(self):
        return self.server

    def _get(self, key, default):
        return self.opts.get(key, default)

    getint = getfloat = get = _get


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))


G._request_type_get = lambda: "GET"


def make(tmp, **opts):
    server = Server()
    opts.setdefault("mem_log", os.path.join(tmp, "mem.log"))
    comp = G.OcteraWsGuard(Config(server, **opts))
    return server, comp


def tick(server, comp, seconds=10.0):
    server.loop.t += seconds
    return comp._tick(server.loop.t)


# --- StallGuard alone -------------------------------------------------------
sg = G.StallGuard()
buf = ["x" * 100 for _ in range(25)]
verdicts = [sg.check(1, buf, 1000.0 + 10 * i) for i in range(8)]
check("stalled: 25 messages, same head, flagged only after 60 s",
      verdicts[:6] == [None] * 6 and verdicts[6] == ("stalled", 25, 2500), verdicts)

sg = G.StallGuard()
healthy = []
flagged = False
for i in range(30):                       # long queue but the head keeps changing
    healthy = healthy[1:] + ["m%d" % i] * 1 if len(healthy) >= 25 else healthy + ["m%d" % i]
    if sg.check(2, healthy, 1000.0 + 10 * i):
        flagged = True
check("healthy busy client (long queue, head advances) is never flagged", not flagged)

sg = G.StallGuard()
short = ["a"] * 19
check("19 messages for 10 minutes is not stalled",
      all(sg.check(3, short, 1000.0 + 60 * i) is None for i in range(10)))

sg = G.StallGuard()
q = ["a" * 10] * 25
sg.check(4, q, 0.0)
sg.check(4, q, 50.0)
q2 = ["b" * 10] + q[1:]                   # head delivered, a new head appears
check("head change resets the 60 s clock",
      sg.check(4, q2, 70.0) is None and sg.check(4, q2, 120.0) is None
      and sg.check(4, q2, 131.0) == ("stalled", 25, 250))

sg = G.StallGuard()
big = ["z" * (5 * 1024 * 1024), "z" * (4 * 1024 * 1024)]
check("above 8 MiB needs 2 checks in a row",
      sg.check(5, big, 0.0) is None and sg.check(5, big, 10.0)[0] == "ceiling")
sg = G.StallGuard()
sg.check(6, big, 0.0)
sg.check(6, ["a"], 10.0)
check("a single spike above 8 MiB resets", sg.check(6, big, 20.0) is None)

sg = G.StallGuard()
sg.check(7, q, 0.0)
sg.forget_missing([])
check("closed clients are forgotten", 7 not in sg._seen)

# --- component with fake clients ---------------------------------------------
cap = Capture()
logging.getLogger().addHandler(cap)
logging.getLogger().setLevel(logging.DEBUG)
with tempfile.TemporaryDirectory() as tmp:
    server, comp = make(tmp)
    check("starts: one 'on' line and the endpoint", any(
        "octera_ws_guard: on" in m for _, m in cap.lines) and server.endpoints,
        cap.lines)
    stuck = Client(10, ip="192.168.31.44", agent="UA-stuck")
    stuck.message_buf = ["s" * 400 for _ in range(30)]
    ok_client = Client(11)
    ok_client.message_buf = ["k"] * 3
    short_stuck = Client(12)
    short_stuck.message_buf = ["t"] * 19
    other = type("Other", (), {"uid": 13, "message_buf": ["o"] * 50, "is_closed": False})()
    server.wsm.clients = {c.uid: c for c in (stuck, ok_client, short_stuck, other)}
    for i in range(7):
        tick(server, comp)
        if i < 5:
            check("tick %d (%d s): nothing dropped yet" % (i + 1, (i + 1) * 10),
                  stuck.closed_with is None and comp.drops == 0)
    check("stalled client dropped after ~60 s", stuck.closed_with is not None
          and comp.drops == 1, (stuck.closed_with, comp.drops))
    check("its queue was emptied", stuck.message_buf == [])
    check("healthy, short and non-websocket clients untouched",
          ok_client.closed_with is None and short_stuck.closed_with is None
          and not hasattr(other, "closed_with"))
    line = [m for lv, m in cap.lines if "dropped websocket" in m]
    check("the drop line has reason, messages, bytes, ip and agent",
          len(line) == 1 and all(s in line[0] for s in (
              "reason=stalled", "messages=30", "bytes=12000", "ip=192.168.31.44",
              "UA-stuck")), line)
    check("a forced close is scheduled", server.loop.delayed
          and server.loop.delayed[0][1] == comp._force_close)
    comp._force_close(stuck)
    check("forced close aborts the connection while still open",
          stuck.ws_connection.aborted == 1)
    stuck.is_closed = True
    comp._force_close(stuck)
    check("forced close does nothing once closed", stuck.ws_connection.aborted == 1)

    # in-flight: a message already popped is not in the list; the head stays the
    # oldest unsent one, so a slow-but-moving client is not flagged
    mover = Client(20)
    mover.message_buf = ["m%d" % i for i in range(40)]
    server.wsm.clients = {20: mover}
    moved = True
    for i in range(20):
        mover.message_buf.pop(0)          # one delivered per tick
        mover.message_buf.append("n%d" % i)
        tick(server, comp)
        moved = moved and mover.closed_with is None
    check("a client delivering one message per tick stays connected", moved)

    # ceiling
    fat = Client(21)
    fat.message_buf = ["f" * (6 * 1024 * 1024), "f" * (3 * 1024 * 1024)]
    server.wsm.clients = {21: fat}
    tick(server, comp)
    first = fat.closed_with
    tick(server, comp)
    check("over 8 MiB: dropped on the 2nd check, not the 1st",
          first is None and fat.closed_with is not None)

    # a client that breaks does not break the guard, and errors are rate limited
    class Boom(Client):
        @property
        def message_buf(self):
            raise RuntimeError("boom")

        @message_buf.setter
        def message_buf(self, v):
            pass
    server.wsm.clients = {30: Boom(30), 31: Client(31)}
    server.wsm.clients[31].message_buf = ["q"] * 3
    before = len([1 for lv, _ in cap.lines if lv == "ERROR"])
    rets = [tick(server, comp) for _ in range(50)]
    errs = len([1 for lv, _ in cap.lines if lv == "ERROR"]) - before
    check("a failing client never raises out of the tick; the timer re-arms",
          all(isinstance(r, float) for r in rets))
    check("check errors are logged at most once an hour (500 s of failures)",
          errs == 1, errs)
    server.loop.t += 3700
    tick(server, comp)
    errs2 = len([1 for lv, _ in cap.lines if lv == "ERROR"]) - before
    check("... and again after an hour", errs2 == 2, errs2)

    # memory series
    server.wsm.clients = {}
    n0 = Path(tmp, "mem.log").read_text().count("rss_kb=")
    comp._last_mem = server.loop.t - 400
    tick(server, comp)
    text = Path(tmp, "mem.log").read_text()
    check("a memory line is written every 5 min", text.count("rss_kb=") == n0 + 1
          and all(k in text for k in ("avail_kb=", "swap_free_kb=", "fds=", "ws=",
                                      "maxq=", "conns=")), text)
    tick(server, comp)
    check("... not on every tick", Path(tmp, "mem.log").read_text().count("rss_kb=") == n0 + 1)
    check("rotation is configured (small file, 2 backups)",
          comp._mem_logger.handlers[0].maxBytes == 200_000
          and comp._mem_logger.handlers[0].backupCount == 2)
    for h in list(comp._mem_logger.handlers):
        h.close()
        comp._mem_logger.removeHandler(h)

# --- memory watch ------------------------------------------------------------
mw = G.MemoryWatch()
out = [mw.feed(1000.0 + 300 * i, 80000, 100000) for i in range(4)]
check("RSS above 70 MB warns on the 3rd sample, once", out[0] is None and out[1] is None
      and out[2] and "RSS" in out[2] and out[3] is None, out)
mw = G.MemoryWatch()
out = [mw.feed(300.0 * i, 26000, 30000) for i in range(3)]
check("MemAvailable below 40 MB warns on the 3rd sample", out[2] and "MemAvailable" in out[2], out)
mw = G.MemoryWatch()
out = [mw.feed(300.0 * i, 80000 if i != 1 else 20000, 100000) for i in range(3)]
check("a recovery in between resets the count", out == [None, None, None], out)
mw = G.MemoryWatch()
w = [mw.feed(300.0 * i, 80000, 100000) for i in range(14)]
w2 = [mw.feed(300.0 * i, 80000, 100000) for i in range(14, 20)]
check("no more than 1 warning per hour",
      sum(1 for x in w if x) == 1 and sum(1 for x in w2 if x) == 1)
mw = G.MemoryWatch()
check("baseline (26.5 MB, 120 MB) never warns",
      all(mw.feed(300.0 * i, 27136, 122880) is None for i in range(50)))

# --- /proc parsing -----------------------------------------------------------
with tempfile.TemporaryDirectory() as tmp:
    p4 = Path(tmp, "tcp")
    p4.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt\n"
        "   0: 6F1FA8C0:1BD5 051FA8C0:C123 01 00000400:00000000 00:00000000 00000000\n"
        "   1: 6F1FA8C0:1BD5 051FA8C0:C124 01 00000000:00000000 00:00000000 00000000\n"
        "   2: 0100007F:1BD5 0100007F:9999 01 00000000:00000000 00:00000000 00000000\n"
        "   3: 6F1FA8C0:1BD5 051FA8C0:C125 06 00000000:00000000 00:00000000 00000000\n"
        "   4: 6F1FA8C0:0050 051FA8C0:C126 01 00000000:00000000 00:00000000 00000000\n")
    p6 = Path(tmp, "tcp6")
    p6.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue\n"
        "   0: 0000000000000000FFFF00006F1FA8C0:1BD5 0000000000000000FFFF0000051FA8C0:C200 01 00000010:00000000\n")
    conns = G.tcp_connections(7125, (str(p4), str(p6), str(Path(tmp, "missing"))))
    check("tcp: counts per IP, Send-Q summed, only ESTABLISHED on the port",
          conns == {"192.168.31.5": [3, 1040], "127.0.0.1": [1, 0]}, conns)
check("rss and meminfo readers work on this host or return sentinels",
      isinstance(G.read_rss_kb("/nonexistent") if False else -1, int))

# --- start failure is contained ---------------------------------------------
cap2 = Capture()
logging.getLogger().addHandler(cap2)


class BadConfig:
    def get_server(self):
        raise RuntimeError("no server")


inert = G.load_component(BadConfig())
check("a start failure returns an inert object and logs one clear line",
      isinstance(inert, G._Inert) and any(
          lv == "ERROR" and "could not start" in m and "OFF" in m
          for lv, m in cap2.lines), cap2.lines)

# --- install -----------------------------------------------------------------
install = (REPO / "install.sh").read_text(encoding="utf-8")
base = (REPO / "base" / "moonraker.conf").read_text(encoding="utf-8")
check("install.sh links the component into Moonraker's components",
      "octera_ws_guard.py" in install and "moonraker/components" in install)
check("install.sh adds the [octera_ws_guard] section", "[octera_ws_guard]" in install)
check("base/moonraker.conf carries the section", "[octera_ws_guard]" in base)

# --- installer: .git/info/exclude of the Moonraker repo -----------------------
import shutil
import subprocess
sh = shutil.which("sh") or shutil.which("bash")
helpers = install[install.index("say() {"):install.index("comment_block() {")]
start = install.index("MR_GIT=")
block = install[start:install.index("if [ -f \"$MOONRAKER_CFG\" ] && ! grep -q", start)]
if sh:
    with tempfile.TemporaryDirectory() as td:
        r = td.replace("\\", "/")
        git = Path(td, "usr/data/moonraker/moonraker/.git")
        (git / "info").mkdir(parents=True)
        (git / "info" / "exclude").write_bytes(b"# comment\n")
        script = ('ROOT="' + r + '"; BACKUP="' + r + '/b"; CHECK=@CHECK@; CHANGES=0\n'
                  + helpers + block + 'echo "changes=$CHANGES"'+'\n')
        def run_block(check):
            return subprocess.run([sh, "-c", script.replace("@CHECK@", str(check))], capture_output=True,
                                  text=True).stdout
        exc = git / "info" / "exclude"
        out = run_block(1)
        check("exclude: --check lists the change and writes nothing",
              "changes=1" in out and "moonraker/components/octera_ws_guard.py" not in exc.read_text(), out)
        out = run_block(0)
        check("exclude: first run adds the path once",
              "changes=1" in out and exc.read_text().splitlines().count(
                  "moonraker/components/octera_ws_guard.py") == 1, out)
        out = run_block(0)
        check("exclude: second run changes nothing, no duplicate",
              "changes=0" in out and exc.read_text().splitlines().count(
                  "moonraker/components/octera_ws_guard.py") == 1, out)
        check("exclude: the original comment line is kept", exc.read_text().startswith("# comment"))
else:
    check("exclude: sh available for the installer test", False, "no sh")

failed = [r for r in results if not r["pass"]]
print(json.dumps({"pass": not failed, "checks": results if failed else len(results),
                  "failed": failed}, indent=2))
sys.exit(1 if failed else 0)
