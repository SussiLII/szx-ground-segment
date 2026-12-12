"""SQLite persistence: every stream packet, cursor, gaps, telemetry snapshots,
and an audit log of every action the daemon decided (sent or dry-run)."""
import json
import os
import sqlite3
import time
from pathlib import Path

DEFAULT_DB = Path(os.environ.get("GS_DB", Path(__file__).resolve().parent.parent / "data" / "ground.db"))

SCHEMA = """
create table if not exists packets(
  epoch text not null, seq integer not null, tick integer not null,
  kind text not null, data text not null, received_at real not null,
  primary key(epoch, seq));
create index if not exists packets_kind_tick on packets(kind, tick);
create table if not exists meta(key text primary key, value text);
create table if not exists gaps(
  id integer primary key, epoch text, from_seq integer, to_seq integer,
  evicted_before_tick integer, noted_at real);
create table if not exists snapshots(
  tick integer, kind text, data text, taken_at real, primary key(tick, kind));
create table if not exists decisions(
  id integer primary key, tick integer, mode text, actions text,
  reason text, response text, created_at real);
"""


class DB:
    def __init__(self, path=DEFAULT_DB):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.con.execute("pragma journal_mode=wal")
        self.con.executescript(SCHEMA)

    # meta / cursor
    def get_meta(self, key, default=None):
        row = self.con.execute("select value from meta where key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        self.con.execute("insert into meta values(?,?) on conflict(key) do update set value=excluded.value",
                         (key, json.dumps(value)))

    @property
    def epoch(self):
        return self.get_meta("epoch", "e0")

    def cursor(self):
        return self.get_meta("cursor", 0)

    # packets
    def insert_packets(self, packets):
        epoch, now, n = self.epoch, time.time(), 0
        cur = self.cursor()
        for p in packets:
            if "seq" not in p:
                continue
            c = self.con.execute("insert or ignore into packets values(?,?,?,?,?,?)",
                                 (epoch, p["seq"], p.get("tick", -1), p.get("kind", "?"),
                                  json.dumps(p.get("data")), now))
            n += c.rowcount
            cur = max(cur, p["seq"])
        self.set_meta("cursor", cur)
        return n

    def note_gap(self, from_seq, to_seq, evicted_tick):
        self.con.execute("insert into gaps(epoch,from_seq,to_seq,evicted_before_tick,noted_at) values(?,?,?,?,?)",
                         (self.epoch, from_seq, to_seq, evicted_tick, time.time()))

    def new_epoch(self, label):
        self.set_meta("epoch", label)
        self.set_meta("cursor", 0)

    def latest(self, kind, n=1):
        rows = self.con.execute(
            "select seq,tick,data from packets where kind=? order by tick desc, seq desc limit ?", (kind, n)).fetchall()
        return [{"seq": s, "tick": t, "kind": kind, "data": json.loads(d)} for s, t, d in rows]

    def since(self, tick, kinds=None):
        q = "select seq,tick,kind,data from packets where tick>=?"
        args = [tick]
        if kinds:
            q += f" and kind in ({','.join('?' * len(kinds))})"
            args += list(kinds)
        rows = self.con.execute(q + " order by seq", args).fetchall()
        return [{"seq": s, "tick": t, "kind": k, "data": json.loads(d)} for s, t, k, d in rows]

    # snapshots & decisions
    def snapshot(self, tick, kind, data):
        self.con.execute("insert or replace into snapshots values(?,?,?,?)",
                         (tick, kind, json.dumps(data), time.time()))

    def latest_snapshot(self, kind):
        row = self.con.execute("select tick,data from snapshots where kind=? order by tick desc limit 1",
                               (kind,)).fetchone()
        return (row[0], json.loads(row[1])) if row else (None, None)

    def log_decision(self, tick, mode, actions, reason, response=None):
        self.con.execute("insert into decisions(tick,mode,actions,reason,response,created_at) values(?,?,?,?,?,?)",
                         (tick, mode, json.dumps(actions), reason, json.dumps(response), time.time()))
