"""Quiet watcher over the local DB: prints a line only when something needs attention,
plus a heartbeat summary every HEARTBEAT ticks. Reads nothing from the server ($0)."""
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "ground.db"
SAT, STAGE = "asm-39841", "asm-39804"
HEARTBEAT = 240          # ticks (~10 min)
MIN_RATE = 300.0         # $/tick beamed revenue alarm (market fell to ~$276/MWh at t3716)


def say(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def main():
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    last_seq = con.execute("select coalesce(max(seq),0) from packets").fetchone()[0]
    last_tick_seen, last_tick_wall = None, time.time()
    alarms = {}
    hb_tick = None
    fee0 = None

    def alarm(key, on, msg):
        if on and not alarms.get(key):
            say("ALERT " + msg)
        elif not on and alarms.get(key):
            say("CLEARED " + key)
        alarms[key] = on

    while True:
        try:
            # daemon alive?
            alive = subprocess.run(["pgrep", "-f", "gs daemon --live"], capture_output=True).returncode == 0
            alarm("daemon", not alive, "daemon process is not running")

            rows = con.execute("select tick,data from packets where kind='telemetry_pulse' order by seq desc limit 4").fetchall()
            if rows:
                tick, d = rows[0][0], json.loads(rows[0][1])
                if tick != last_tick_seen:
                    last_tick_seen, last_tick_wall = tick, time.time()
                alarm("stale", time.time() - last_tick_wall > 45, f"stream stale: no new tick for 45s (last {tick})")
                asms = {a["assembly_id"]: a for a in d.get("assemblies", [])}
                s = asms.get(SAT)
                alarm("sat_missing", s is None, f"satellite {SAT} missing from telemetry at tick {tick}")
                if s:
                    alarm("sat_health", s["health"] < 0.95, f"satellite health {s['health']:.3f} at tick {tick}")
                    alarm("sat_fault", bool(s.get("has_fault")), f"satellite fault flag at tick {tick}")
                    alarm("sat_power", s.get("power_ratio", 1) < 0.9, f"satellite power_ratio {s.get('power_ratio')} at tick {tick}")
                    alarm("sat_temp", not (240 <= s.get("bus_temp_k", 290) <= 342),
                          f"satellite bus temp {s.get('bus_temp_k')} K at tick {tick}")
                st = asms.get(STAGE)
                if st:
                    alarm("stage_health", st["health"] < 0.8, f"spent upper stage health {st['health']:.2f} (debris risk) at tick {tick}")
                if len(rows) == 4:
                    r_new = d.get("beamed_power_revenue_usd", 0)
                    r_old = json.loads(rows[3][1]).get("beamed_power_revenue_usd", 0)
                    rate = (r_new - r_old) / max(1, tick - rows[3][0])
                    alarm("rate", rate < MIN_RATE, f"beamed revenue {rate:.0f}/tick (< {MIN_RATE:.0f}) at tick {tick}")
                if hb_tick is None or tick - hb_tick >= HEARTBEAT:
                    if hb_tick is not None:
                        snap = con.execute("select json_extract(data,'$.dsn_downlink_fee_charged') from snapshots "
                                           "where kind='telemetry' order by tick desc limit 1").fetchone()
                        fee = snap[0] if snap else 0
                        fee0 = fee if fee0 is None else fee0
                        say(f"OK tick {tick}: cash ${d['cash']:,.0f}, beamed total ${d.get('beamed_power_revenue_usd', 0):,.0f}, "
                            f"sat health {s['health'] if s else '?'} temp {s.get('bus_temp_k') if s else '?'}K, "
                            f"downlink fees ${fee or 0:,.0f}")
                    hb_tick = tick

            # discrete packets: failed receipts and warning/critical events
            for seq, tick, kind, data in con.execute(
                    "select seq,tick,kind,data from packets where seq>? and kind!='telemetry_pulse' order by seq", (last_seq,)):
                last_seq = seq
                d = json.loads(data) if data else {}
                if kind == "action_receipt" and not d.get("ok", True):
                    say(f"ALERT action failed t{tick}: {d.get('summary')}")
                elif kind == "event" and d.get("severity") in ("warning", "critical", "error", "milestone"):
                    say(f"EVENT t{tick} [{d.get('severity')}] {d.get('message', '')[:240]}")
                elif kind in ("dm_received",):
                    say(f"DM t{tick}: {json.dumps(d)[:200]}")
        except Exception as e:  # noqa: BLE001 - never die quietly
            say(f"watcher error: {e}")
        time.sleep(10)


if __name__ == "__main__":
    main()
