"""gs - SZX ground segment command line.

  gs whoami                      handshake ($0)
  gs ingest [--poll]             run the stream ingestor (WS, or HTTP polling)
  gs status                      what the local DB knows: cursor, gaps, last pulse, receipts
  gs twin [run_twin args]        fly programs in the local RK4 twin ($0)
  gs qualify --phase ascent ...  metered flight stand run ($2,000) - needs --yes
  gs azimuth --dest leo_return   best launch azimuth from home
  gs hohmann --r1 6778 --r2 42164 [--mu earth]
  gs daemon [--live] [--mission mission.json]
"""
import argparse
import asyncio
import json
import logging
import runpy
import sys
from pathlib import Path

from . import solvers
from .client import Client
from .db import DB
from .ingest import Ingestor

ROOT = Path(__file__).resolve().parent.parent


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    ap = argparse.ArgumentParser(prog="gs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("whoami")
    p = sub.add_parser("ingest"); p.add_argument("--poll", action="store_true")
    sub.add_parser("status")
    sub.add_parser("twin", add_help=False)
    p = sub.add_parser("qualify")
    p.add_argument("--phase", default="ascent")
    p.add_argument("--script", default="flight/ascent.py")
    p.add_argument("--booster", default=None)
    p.add_argument("--blueprint", default="bp_starter_lifter_mk1")
    p.add_argument("--payload", type=float, default=0.0)
    p.add_argument("--az", type=float, default=None)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--yes", action="store_true", help="confirm the $2,000 charge")
    p = sub.add_parser("azimuth"); p.add_argument("--dest", default="leo_return")
    p = sub.add_parser("hohmann"); p.add_argument("--r1", type=float, required=True)
    p.add_argument("--r2", type=float, required=True); p.add_argument("--mu", default="earth")
    p = sub.add_parser("daemon"); p.add_argument("--live", action="store_true")
    p.add_argument("--mission", help="JSON file describing the mission (see missions/)")
    p.add_argument("--cash-floor", type=float, default=400_000.0)
    p.add_argument("--max-shear", type=float, default=30.0)

    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["twin"]:
        sys.argv = ["run_twin.py"] + argv[1:]
        runpy.run_path(str(ROOT / "tests/run_twin.py"), run_name="__main__")
        return
    a = ap.parse_args(argv)

    if a.cmd == "whoami":
        print(json.dumps(Client().whoami(), indent=1))
    elif a.cmd == "ingest":
        ing = Ingestor(Client(), DB())
        ing.run_poll() if a.poll else asyncio.run(ing.run_ws())
    elif a.cmd == "status":
        db = DB()
        print("epoch", db.epoch, "cursor", db.cursor())
        n = db.con.execute("select count(*), min(tick), max(tick) from packets").fetchone()
        print(f"packets {n[0]} ticks {n[1]}..{n[2]}")
        for g in db.con.execute("select from_seq,to_seq,evicted_before_tick from gaps order by id desc limit 5"):
            print("gap", g)
        p = db.latest("telemetry_pulse")
        if p:
            d = p[0]["data"]
            print(f"tick {d['tick']} cash ${d['cash']:,.0f} assemblies {len(d['assemblies'])} "
                  f"weather {d['home_weather']['clearance']} shear {d['home_weather']['wind_shear_ms']:.1f}")
        for r in db.con.execute("select tick,kind,data from packets where kind!='telemetry_pulse' "
                                "order by seq desc limit 10"):
            print(r[0], r[1], r[2][:200])
        for r in db.con.execute("select tick,mode,reason from decisions order by id desc limit 10"):
            print("decision", r)
    elif a.cmd == "qualify":
        if not a.yes:
            sys.exit("qualify costs $2,000 per completed run; re-run with --yes. Fly it in `gs twin` first.")
        body = {"blueprint_id": a.blueprint, "phase": a.phase, "payload_mass_t": a.payload,
                "script": (ROOT / a.script).read_text()}
        if a.booster:
            body["booster_script"] = (ROOT / a.booster).read_text()
        if a.az is not None:
            body["launch_azimuth_deg"] = a.az
        if a.seed is not None:
            body["dispersion_seed"] = a.seed
        res = Client().flight_stand(body)
        db = DB()
        db.snapshot(res.get("tick", 0) if isinstance(res, dict) else 0, f"stand:{a.phase}", res)
        out = ROOT / "data" / f"stand_{a.phase}.json"
        out.write_text(json.dumps(res, indent=1))
        small = {k: v for k, v in res.items() if not isinstance(v, (list, dict)) or len(json.dumps(v)) < 400}
        print(json.dumps(small, indent=1)[:3000])
        print("full result:", out)
    elif a.cmd == "azimuth":
        me = Client().whoami()["home_spaceport"]
        inc = {"leo_equatorial": 2.5, "leo_return": 51.64, "leo_freeflyer": 28.5, "sso_polar": 97.6}[a.dest]
        print(json.dumps(solvers.best_azimuth(me["lat_deg"], inc, me["min_azimuth_deg"], me["max_azimuth_deg"]), indent=1))
    elif a.cmd == "hohmann":
        print(json.dumps(solvers.hohmann(solvers.MU[a.mu], a.r1, a.r2), indent=1))
    elif a.cmd == "daemon":
        from .daemon import Daemon
        mission = json.loads(Path(a.mission).read_text()) if a.mission else None
        Daemon(live=a.live, mission=mission, cash_floor=a.cash_floor, max_shear=a.max_shear).run()


if __name__ == "__main__":
    main()
