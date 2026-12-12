"""Monotonic stream ingestor: WebSocket primary, HTTP cursor poll fallback.

- Resumes at after_seq = max(cursor, min_available_seq - 1) and logs any gap.
- Detects a server epoch reset (stream_epoch change, or latest_seq < cursor)
  and restarts the cursor at 0.
- Exponential backoff 0.5 s -> 5 s; never crashes on transient errors.
"""
import asyncio
import json
import logging
import time

import websockets

from .client import ApiError, Client
from .db import DB

log = logging.getLogger("ingest")


class Ingestor:
    def __init__(self, client: Client, db: DB, on_packet=None):
        self.c, self.db, self.on_packet = client, db, on_packet
        self.backoff = 0.5

    # ---- shared cursor logic ------------------------------------------
    def _check_window(self, latest_seq, min_available_seq, evicted_seq, evicted_tick, stream_epoch=None):
        cur = self.db.cursor()
        if stream_epoch and stream_epoch != self.db.get_meta("server_epoch"):
            if self.db.get_meta("server_epoch") is not None:
                log.warning("server stream_epoch changed -> resetting cursor")
                self.db.new_epoch(str(stream_epoch))
                cur = 0
            self.db.set_meta("server_epoch", stream_epoch)
        if latest_seq is not None and cur and latest_seq < cur:
            log.warning("latest_seq %s < cursor %s: server restarted into a new epoch", latest_seq, cur)
            self.db.new_epoch(f"e{int(time.time())}")
            cur = 0
        if min_available_seq and cur and cur < min_available_seq - 1:
            log.warning("GAP: cursor %s behind window start %s (evicted before tick %s)",
                        cur, min_available_seq, evicted_tick)
            self.db.note_gap(cur + 1, min_available_seq - 1, evicted_tick)
            cur = min_available_seq - 1
            self.db.set_meta("cursor", cur)
        return cur

    def _store(self, packets):
        n = self.db.insert_packets(packets)
        if self.on_packet:
            for p in packets:
                self.on_packet(p)
        return n

    # ---- HTTP poll ------------------------------------------------------
    def poll_once(self):
        cur = self.db.cursor()
        r = self.c.stream(after_seq=cur)
        self._check_window(r.get("latest_seq"), r.get("min_available_seq"),
                           r.get("buffer_evicted_before_seq"), r.get("buffer_evicted_before_tick"),
                           r.get("stream_epoch"))
        n = self._store(r.get("packets", []))
        while r.get("has_more"):
            r = self.c.stream(after_seq=self.db.cursor())
            n += self._store(r.get("packets", []))
        return n, r.get("current_tick")

    def run_poll(self, interval=2.0):
        while True:
            try:
                n, tick = self.poll_once()
                if n:
                    log.info("poll +%d packets (tick %s, cursor %s)", n, tick, self.db.cursor())
                self.backoff = 0.5
                time.sleep(interval)
            except (ApiError, OSError) as e:
                log.warning("poll error: %s (retry in %.1fs)", e, self.backoff)
                time.sleep(self.backoff)
                self.backoff = min(5.0, self.backoff * 2)

    # ---- WebSocket --------------------------------------------------------
    async def run_ws(self):
        base = self.c.base.replace("https://", "wss://").replace("http://", "ws://")
        while True:
            try:
                # Catch up over HTTP first so the WS replay is short and gaps are logged.
                self.poll_once()
                ticket = self.c.ws_ticket()
                url = f"{base}/ws/company/stream?ticket={ticket}&after_seq={self.db.cursor()}"
                async with websockets.connect(url, max_size=2**24, ping_interval=20) as ws:
                    log.info("ws connected (cursor %s)", self.db.cursor())
                    self.backoff = 0.5
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("kind") == "hello" and "seq" not in msg:
                            self._check_window(msg.get("latest_seq"), msg.get("min_available_seq"),
                                               msg.get("buffer_evicted_before_seq"),
                                               msg.get("buffer_evicted_before_tick"), msg.get("stream_epoch"))
                            log.info("hello: tick %s latest_seq %s", msg.get("current_tick"), msg.get("latest_seq"))
                            continue
                        if "seq" in msg:
                            cur = self.db.cursor()
                            if cur and msg["seq"] > cur + 1:
                                log.warning("ws seq jump %s -> %s; backfilling via HTTP", cur, msg["seq"])
                                self.poll_once()
                            self._store([msg])
            except (ApiError, OSError, websockets.WebSocketException, asyncio.TimeoutError) as e:
                log.warning("ws error: %s (reconnect in %.1fs)", e, self.backoff)
                await asyncio.sleep(self.backoff)
                self.backoff = min(5.0, self.backoff * 2)
