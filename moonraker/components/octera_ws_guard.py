# Octera websocket guard and memory series for Moonraker (Ender-3 V3 Plus).
#
# Why: Moonraker keeps one outgoing queue per websocket client
# (BaseRemoteConnection.message_buf, a plain list) with no ceiling. Tornado
# below 6.5 sends no websocket ping, so a client that stays connected but
# stops reading (a browser tab asleep, a dead Wi-Fi link) keeps its queue and
# its kernel send buffer growing at ~2 kB/s until the process takes the whole
# memory of the printer (2026-12-08: 140 MB of 214 MB, fork() failing with
# ENOMEM, a 63 MB log in one day).
#
# What it does, in the event loop of Moonraker, every 10 s:
#   1. Drops a client that is stalled: >= 20 queued messages and the same
#      head of queue for 60 s (nothing was delivered). "The queue did not
#      shrink" is not the test: a busy healthy client also keeps a long queue
#      but its head changes. The message in flight was already popped from
#      the list, so the head is the oldest message not yet handed to Tornado.
#   2. Drops a client whose queue is above 8 MiB in 2 checks in a row.
#   3. Every 5 min writes one line to a small rotating file: RSS, available
#      memory, free swap, descriptors, connections per IP with Send-Q,
#      websocket clients and the biggest queue. A warning goes to the log, at
#      most once an hour, when RSS > 70 MB or MemAvailable < 40 MB in 3
#      consecutive samples. Nothing restarts by itself.
#
# A failure here never takes Moonraker down: every tick is wrapped, the error
# is logged at most once an hour, and the timer always re-arms. If the
# component cannot start it logs one clear line and stays inert.
#
# GET /server/octera/ws_guard returns the counters (used by the acceptance
# test). Loaded by the [octera_ws_guard] section of moonraker.conf; the file
# is linked into moonraker/components by install.sh.

from __future__ import annotations

import logging
import os
import socket
import time
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, List, Optional, Tuple

CHECK_INTERVAL = 10.0
STALL_MESSAGES = 20
STALL_SECONDS = 60.0
QUEUE_MAX_BYTES = 8 * 1024 * 1024
CEILING_CHECKS = 2
MEM_INTERVAL = 300.0
RSS_WARN_KB = 70 * 1024
AVAIL_WARN_KB = 40 * 1024
WARN_SAMPLES = 3
LOG_EVERY = 3600.0
MEM_LOG_BYTES = 200_000
MEM_LOG_BACKUPS = 2
DEFAULT_LOG_DIR = "/usr/data/printer_data/logs"
MEM_LOG_NAME = "octera_moonraker_mem.log"
FORCE_CLOSE_DELAY = 8.0


# --- pure logic (no Moonraker imports; tested offline) ------------------------

def queue_size(buf: List[Any]) -> int:
    return sum(len(m) for m in list(buf))


class StallGuard:
    """Per-client verdict from the queue alone."""

    def __init__(self, stall_messages: int = STALL_MESSAGES,
                 stall_seconds: float = STALL_SECONDS,
                 max_bytes: int = QUEUE_MAX_BYTES,
                 ceiling_checks: int = CEILING_CHECKS) -> None:
        self.stall_messages = stall_messages
        self.stall_seconds = stall_seconds
        self.max_bytes = max_bytes
        self.ceiling_checks = ceiling_checks
        # uid -> [head message object, time it was first seen, ceiling hits]
        self._seen: Dict[int, list] = {}

    def check(self, uid: int, buf: List[Any], now: float
              ) -> Optional[Tuple[str, int, int]]:
        """Return (reason, messages, bytes) when the client must be dropped."""
        snapshot = list(buf)
        count = len(snapshot)
        size = sum(len(m) for m in snapshot)
        state = self._seen.get(uid)
        if state is None:
            state = self._seen[uid] = [None, now, 0]
        state[2] = state[2] + 1 if size > self.max_bytes else 0
        if state[2] >= self.ceiling_checks:
            return ("ceiling", count, size)
        if count >= self.stall_messages:
            head = snapshot[0]
            if state[0] is head:
                if now - state[1] >= self.stall_seconds:
                    return ("stalled", count, size)
            else:
                state[0] = head
                state[1] = now
        else:
            state[0] = None
            state[1] = now
        return None

    def forget_missing(self, live: List[int]) -> None:
        alive = set(live)
        for uid in [u for u in self._seen if u not in alive]:
            del self._seen[uid]

    def forget(self, uid: int) -> None:
        self._seen.pop(uid, None)


def read_rss_kb(path: str = "/proc/self/status") -> int:
    try:
        with open(path, "r") as fp:
            for line in fp:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return -1


def read_meminfo_kb(path: str = "/proc/meminfo") -> Dict[str, int]:
    out: Dict[str, int] = {}
    try:
        with open(path, "r") as fp:
            for line in fp:
                parts = line.split()
                if len(parts) >= 2 and parts[0].rstrip(":") in (
                        "MemAvailable", "SwapFree", "MemFree"):
                    out[parts[0].rstrip(":")] = int(parts[1])
    except (OSError, ValueError):
        pass
    return out


def _hex_ip(text: str) -> str:
    raw = bytes.fromhex(text)
    if len(raw) == 4:
        return socket.inet_ntoa(raw[::-1])
    words = [raw[i:i + 4][::-1] for i in range(0, 16, 4)]
    packed = b"".join(words)
    if packed[:12] == b"\x00" * 10 + b"\xff\xff":
        return socket.inet_ntoa(packed[12:])
    return socket.inet_ntop(socket.AF_INET6, packed)


def tcp_connections(port: int, paths: Tuple[str, ...] = (
        "/proc/net/tcp", "/proc/net/tcp6")) -> Dict[str, List[int]]:
    """Established connections to the local port: {ip: [count, send_q bytes]}."""
    result: Dict[str, List[int]] = {}
    want = "%04X" % port
    for path in paths:
        try:
            with open(path, "r") as fp:
                lines = fp.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 5 or parts[3] != "01":
                continue
            local_ip, local_port = parts[1].rsplit(":", 1)
            if local_port.upper() != want:
                continue
            remote = parts[2].rsplit(":", 1)[0]
            try:
                ip = _hex_ip(remote)
            except Exception:
                ip = "?"
            send_q = int(parts[4].split(":")[0], 16)
            entry = result.setdefault(ip, [0, 0])
            entry[0] += 1
            entry[1] += send_q
    return result


def count_fds(path: str = "/proc/self/fd") -> int:
    try:
        return len(os.listdir(path))
    except OSError:
        return -1


def format_sample(now_text: str, rss: int, mem: Dict[str, int], fds: int,
                  clients: int, maxq: int, maxq_bytes: int, drops: int,
                  conns: Dict[str, List[int]]) -> str:
    parts = ",".join("%s:%d/%d" % (ip, c[0], c[1])
                     for ip, c in sorted(conns.items())) or "-"
    return ("%s rss_kb=%d avail_kb=%d swap_free_kb=%d fds=%d ws=%d maxq=%d "
            "maxq_bytes=%d drops=%d conns=%s" % (
                now_text, rss, mem.get("MemAvailable", -1),
                mem.get("SwapFree", -1), fds, clients, maxq, maxq_bytes,
                drops, parts))


class MemoryWatch:
    """RSS / available memory over consecutive samples; at most 1 warning/hour."""

    def __init__(self, rss_warn_kb: int = RSS_WARN_KB,
                 avail_warn_kb: int = AVAIL_WARN_KB,
                 samples: int = WARN_SAMPLES,
                 every: float = LOG_EVERY) -> None:
        self.rss_warn_kb = rss_warn_kb
        self.avail_warn_kb = avail_warn_kb
        self.samples = samples
        self.every = every
        self._rss_hits = 0
        self._avail_hits = 0
        self._last_warn: Optional[float] = None

    def feed(self, now: float, rss_kb: int, avail_kb: int) -> Optional[str]:
        self._rss_hits = self._rss_hits + 1 if rss_kb > self.rss_warn_kb else 0
        self._avail_hits = (self._avail_hits + 1
                            if 0 <= avail_kb < self.avail_warn_kb else 0)
        reasons = []
        if self._rss_hits >= self.samples:
            reasons.append("RSS %d kB > %d kB" % (rss_kb, self.rss_warn_kb))
        if self._avail_hits >= self.samples:
            reasons.append("MemAvailable %d kB < %d kB"
                           % (avail_kb, self.avail_warn_kb))
        if not reasons:
            return None
        if self._last_warn is not None and now - self._last_warn < self.every:
            return None
        self._last_warn = now
        return "; ".join(reasons) + " for %d samples" % self.samples


def _request_type_get() -> Any:
    from ..common import RequestType  # type: ignore  (only inside Moonraker)
    return RequestType.GET


# --- Moonraker component ------------------------------------------------------

class OcteraWsGuard:
    def __init__(self, config: Any) -> None:
        self.server = config.get_server()
        self.eventloop = self.server.get_event_loop()
        self.check_interval = config.getfloat("check_interval", CHECK_INTERVAL)
        self.mem_interval = config.getfloat("mem_interval", MEM_INTERVAL)
        self.guard = StallGuard(
            config.getint("stall_messages", STALL_MESSAGES),
            config.getfloat("stall_seconds", STALL_SECONDS),
            config.getint("queue_max_bytes", QUEUE_MAX_BYTES),
            CEILING_CHECKS)
        self.memwatch = MemoryWatch(
            config.getint("rss_warn_kb", RSS_WARN_KB),
            config.getint("avail_warn_kb", AVAIL_WARN_KB))
        self.port = self._port()
        self.drops = 0
        self.recent: List[Dict[str, Any]] = []
        self.last_maxq = (0, 0)
        self._last_error = -LOG_EVERY
        self._last_mem = self.eventloop.get_loop_time()
        self._mem_logger = self._open_mem_log(config)
        self._register_endpoint()
        self.timer = self.eventloop.register_timer(self._tick)
        self.timer.start(delay=self.check_interval)
        logging.info(
            "octera_ws_guard: on (check %.0fs, stalled = >=%d messages with the "
            "same head for %.0fs, ceiling %d bytes x%d, memory series every "
            "%.0fs)", self.check_interval, self.guard.stall_messages,
            self.guard.stall_seconds, self.guard.max_bytes, CEILING_CHECKS,
            self.mem_interval)

    # setup helpers
    def _port(self) -> int:
        try:
            return int(self.server.get_host_info()["port"])
        except Exception:
            return 7125

    def _open_mem_log(self, config: Any) -> Optional[logging.Logger]:
        directory = DEFAULT_LOG_DIR
        try:
            log_file = self.server.get_app_args().get("log_file")
            if log_file:
                directory = os.path.dirname(str(log_file))
        except Exception:
            pass
        path = config.get("mem_log", os.path.join(directory, MEM_LOG_NAME))
        try:
            logger = logging.getLogger("octera_ws_guard.mem")
            logger.propagate = False
            logger.setLevel(logging.INFO)
            for old in list(logger.handlers):
                logger.removeHandler(old)
            logger.addHandler(RotatingFileHandler(
                path, maxBytes=MEM_LOG_BYTES, backupCount=MEM_LOG_BACKUPS))
            return logger
        except Exception as exc:
            logging.warning("octera_ws_guard: memory series off (%s: %s)",
                            type(exc).__name__, exc)
            return None

    def _register_endpoint(self) -> None:
        try:
            self.server.register_endpoint(
                "/server/octera/ws_guard", _request_type_get(),
                self._handle_status)
        except Exception as exc:
            logging.warning("octera_ws_guard: status endpoint not registered "
                            "(%s: %s)", type(exc).__name__, exc)

    async def _handle_status(self, web_request: Any) -> Dict[str, Any]:
        wsm = self.server.lookup_component("websockets")
        return {
            "clients": len(wsm.clients),
            "drops": self.drops,
            "recent": list(self.recent),
            "max_queue_messages": self.last_maxq[0],
            "max_queue_bytes": self.last_maxq[1],
            "rss_kb": read_rss_kb(),
        }

    # the timer
    def _tick(self, eventtime: float) -> float:
        now = self.eventloop.get_loop_time()
        try:
            self._check_clients(now)
        except Exception as exc:
            self._error("websocket check", exc, now)
        try:
            if now - self._last_mem >= self.mem_interval:
                self._last_mem = now
                self._sample_memory(now)
        except Exception as exc:
            self._error("memory sample", exc, now)
        return now + self.check_interval

    def _error(self, what: str, exc: Exception, now: float) -> None:
        if now - self._last_error >= LOG_EVERY:
            self._last_error = now
            logging.error("octera_ws_guard: %s failed (%s: %s); the guard "
                          "keeps running", what, type(exc).__name__, exc)

    def _check_clients(self, now: float) -> None:
        wsm = self.server.lookup_component("websockets")
        clients = list(wsm.clients.values())
        self.guard.forget_missing([sc.uid for sc in clients])
        biggest = (0, 0)
        for sc in clients:
            if not hasattr(sc, "ws_connection") or sc.is_closed:
                continue
            try:
                verdict = self.guard.check(sc.uid, sc.message_buf, now)
                if verdict is None:
                    count = len(sc.message_buf)
                    if count > biggest[0]:
                        biggest = (count, queue_size(sc.message_buf))
                    continue
                if verdict[1] > biggest[0]:
                    biggest = (verdict[1], verdict[2])
                self._drop(sc, *verdict)
            except Exception as exc:
                self._error("client check", exc, now)
        self.last_maxq = biggest

    def _drop(self, sc: Any, reason: str, count: int, size: int) -> None:
        ip = str(getattr(sc, "ip_addr", "?"))
        agent = ""
        try:
            agent = sc.request.headers.get("User-Agent", "")
        except Exception:
            pass
        name = ""
        try:
            name = "%s %s" % (sc.client_data.get("name", ""),
                              sc.client_data.get("version", ""))
        except Exception:
            pass
        sc.message_buf.clear()
        self.guard.forget(sc.uid)
        self.drops += 1
        entry = {"reason": reason, "messages": count, "bytes": size,
                 "ip": ip, "agent": agent, "client": name.strip(),
                 "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        self.recent = (self.recent + [entry])[-20:]
        logging.warning(
            "octera_ws_guard: dropped websocket %s reason=%s messages=%d "
            "bytes=%d ip=%s agent=%r client=%r", sc.uid, reason, count, size,
            ip, agent, name.strip())
        try:
            sc.close_socket(1013, "Octera: client not reading")
        finally:
            self.eventloop.delay_callback(FORCE_CLOSE_DELAY,
                                          self._force_close, sc)

    def _force_close(self, sc: Any) -> None:
        if sc.is_closed:
            return
        sc.message_buf.clear()
        conn = getattr(sc, "ws_connection", None)
        if conn is not None:
            conn._abort()

    def _sample_memory(self, now: float) -> None:
        wsm = self.server.lookup_component("websockets")
        rss = read_rss_kb()
        mem = read_meminfo_kb()
        maxq = self.last_maxq
        line = format_sample(
            time.strftime("%Y-%m-%dT%H:%M:%S"), rss, mem, count_fds(),
            len(wsm.clients), maxq[0], maxq[1], self.drops,
            tcp_connections(self.port))
        if self._mem_logger is not None:
            self._mem_logger.info(line)
        warning = self.memwatch.feed(now, rss, mem.get("MemAvailable", -1))
        if warning:
            logging.warning("octera_ws_guard: memory high: %s", warning)


class _Inert:
    """Stands in when the guard cannot start; Moonraker keeps running."""


def load_component(config: Any) -> Any:
    try:
        return OcteraWsGuard(config)
    except Exception as exc:
        logging.error("octera_ws_guard: could not start, websocket guard and "
                      "memory series are OFF (%s: %s)", type(exc).__name__, exc)
        return _Inert()
