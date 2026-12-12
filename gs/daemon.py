"""Control daemon: ingest in the background, decide each tick, act (or dry-run).

Each tick it reads the newest telemetry_pulse from the local DB (free) and a
compact telemetry snapshot at most every SNAPSHOT_EVERY ticks (6 free pulls
per 8 ticks), then runs these policies in order:

  1. software   - upload our flight/site programs if missing by name
  2. mission    - for the configured mission: build the launcher if asked,
                  bind ascent + booster programs, buy propellant in
                  stoichiometric ratio, refuel, then launch when the weather
                  is clear and wind shear is under the limit
  3. fdir bind  - bind site autonomy to any off-Earth assembly without it

Default is DRY RUN: decisions are printed and logged to the `decisions`
table, nothing is sent. Pass --live to submit. Every live action uses an
idempotency key, and outcomes are read back from action_receipt packets.
"""
import asyncio
import json
import logging
import threading
import time
from pathlib import Path

from . import solvers
from .client import ApiError, Client
from .db import DB
from .ingest import Ingestor

log = logging.getLogger("daemon")
ROOT = Path(__file__).resolve().parent.parent

PROGRAMS = {  # name -> (kind, phase, file)
    "szx_ascent_v2": ("flight", "ascent", "flight/ascent.py"),
    "szx_booster_asds_v1": ("flight", "booster_landing", "flight/booster_asds.py"),
    "szx_fdir_v2": ("site", None, "site/fdir.py"),
}
SNAPSHOT_EVERY = 3
SHELL_INC = {"leo_equatorial": 2.5, "leo_return": 51.64, "leo_freeflyer": 28.5, "sso_polar": 97.6}


class Daemon:
    def __init__(self, live=False, mission=None, cash_floor=400_000.0, max_shear=30.0):
        self.c, self.db = Client(), DB()
        self.live = live
        self.mission = mission or {}
        self.cash_floor = cash_floor
        self.max_shear = max_shear
        self.last_snapshot_tick = -99
        self.pending = {}     # tag -> wall time sent (avoid re-sending while waiting for receipts)

    # ------------------------------------------------------------- plumbing
    def start_ingest(self):
        def run():  # sqlite connections are per-thread, so build the DB inside the thread
            asyncio.run(Ingestor(Client(), DB()).run_ws())
        t = threading.Thread(target=run, daemon=True, name="ingest")
        t.start()
        return t

    def snapshot(self, tick):
        if tick - self.last_snapshot_tick < SNAPSHOT_EVERY:
            return self.db.latest_snapshot("telemetry")[1]
        try:
            snap = self.c.telemetry(compact=True)
            self.db.snapshot(snap.get("tick", tick), "telemetry", snap)
            self.last_snapshot_tick = tick
            return snap
        except ApiError as e:
            log.warning("telemetry pull failed: %s", e)
            return self.db.latest_snapshot("telemetry")[1]

    def receipts_since(self, tick):
        return self.db.since(tick, kinds=("action_receipt", "command_queued"))

    def send(self, tick, tag, actions, reason):
        # wall-clock dedupe (ticks are 2.5 s; give receipts ~12 ticks to land before retrying)
        if tag in self.pending and time.time() - self.pending[tag] < 30.0:
            return None
        self.pending[tag] = time.time()
        if not self.live:
            log.info("[dry-run] %s: %s -> %s", tag, reason, json.dumps(actions)[:400])
            self.db.log_decision(tick, "dry", actions, reason)
            return None
        try:
            resp = self.c.actions(actions)
        except ApiError as e:
            resp = {"error": e.status, "body": e.body}
            log.error("actions rejected: %s", e)
        log.info("[LIVE] %s: %s -> %s", tag, reason, resp)
        self.db.log_decision(tick, "live", actions, reason, resp)
        return resp

    # ------------------------------------------------------------- policies
    def policy_software(self, tick, snap):
        have_f = {p["name"] for p in (snap.get("flight_software") or {}).values()}
        have_s = {p["name"] for p in (snap.get("site_autonomy_programs") or {}).values()}
        acts = []
        for name, (kind, phase, f) in PROGRAMS.items():
            src = (ROOT / f).read_text()
            if kind == "flight" and name not in have_f:
                acts.append({"kind": "upload_flight_software", "name": name, "phase": phase, "source": src})
            if kind == "site" and name not in have_s:
                acts.append({"kind": "upload_site_autonomy", "name": name, "source": src})
        if acts:
            self.send(tick, "upload", acts, f"upload {len(acts)} missing program(s)")

    def policy_fdir(self, tick, snap):
        for aid, a in (snap.get("assemblies") or {}).items():
            node = a.get("node_id") or a.get("location") or ""
            if node.startswith("earth_") or a.get("site_autonomy_program_id") or a.get("site_program_id"):
                continue
            if a.get("frame") == "frame_launcher" or a.get("in_transit") or self.db.get_meta(f"fdir:{aid}"):
                continue
            self.send(tick, f"fdir:{aid}", [{"kind": "bind_site_autonomy", "assembly_id": aid,
                                            "program_id": "szx_fdir_v2"}], f"{aid} at {node} has no FDIR bound")
            if self.live:
                self.db.set_meta(f"fdir:{aid}", tick)

    def policy_mission(self, tick, snap, pulse):
        m = self.mission
        if not m:
            return
        home = snap.get("home_spaceport") or {}
        port = m.get("spaceport_id", snap.get("home_spaceport_id"))
        bp_id = m.get("blueprint_id", "bp_starter_lifter_mk1")
        bp = (snap.get("blueprints") or {}).get(bp_id)
        if not bp:
            log.warning("mission blueprint %s not in telemetry", bp_id)
            return
        label = m.get("label", "szx-lifter-1")
        asms = snap.get("assemblies") or {}
        asm_id = next((k for k, a in asms.items()
                       if a.get("label") == label or k == m.get("assembly_id")), None)
        cash = pulse.get("cash", snap.get("cash", 0.0))
        kits = snap.get("payload_kits") or {}
        pl_label = m.get("payload_label")
        kit_id = next((k for k, v in kits.items() if isinstance(v, dict) and v.get("label") == pl_label), None) \
            if pl_label else None

        # 0. payload already delivered to space -> unpack it (FDIR binding follows in policy_fdir)
        if kit_id:
            kn = str(kits[kit_id].get("node_id") or kits[kit_id].get("location") or "")
            if kn and not kn.startswith("earth_") and not kits[kit_id].get("in_transit"):
                self.send(tick, f"deploy:{kit_id}", [{"kind": "deploy_kit", "kit_id": kit_id}],
                          f"deploy {pl_label} at {kn}")
                return

        # 1. build (never beyond the approved number of flights)
        if asm_id is None and self.db.get_meta("flights_launched", 0) >= m.get("flights", 1):
            return
        if asm_id is None:
            if m.get("build") and cash - bp.get("import_cost", 0) * 1.1 > self.cash_floor:
                self.send(tick, "build", [{"kind": "build_assembly", "blueprint_id": bp_id, "node_id": port,
                                           "label": label}], f"build {bp['name']} at {port}")
            return
        asm = asms[asm_id]
        if asm.get("in_transit") or not str(asm.get("node_id", port)).startswith("earth_"):
            return  # already flying / in space

        # 2. bind software (once per assembly; receipts confirm)
        if not self.db.get_meta(f"bound:{asm_id}"):
            acts = [{"kind": "bind_flight_software", "assembly_id": asm_id, "phase": "ascent",
                     "program_id": "szx_ascent_v2"}]
            if bp["stages"] and bp["stages"][0].get("reusable"):
                acts.append({"kind": "bind_flight_software", "assembly_id": asm_id, "phase": "booster_landing",
                             "program_id": "szx_booster_asds_v1"})
            if self.send(tick, f"bind:{asm_id}", acts, "bind ascent + booster programs") is not None or not self.live:
                self.db.set_meta(f"bound:{asm_id}", tick)
            return

        # 2b. payload: packed kit built at the pad + spare parts for in-orbit repair
        if pl_label and not self.db.get_meta(f"launched:{asm_id}"):
            if kit_id is None:
                pbp = next((b for b in (snap.get("blueprints") or {}).values()
                            if b.get("name") == m["payload_blueprint"] or b.get("id") == m["payload_blueprint"]), None)
                if not pbp or pbp.get("vacuum_only"):
                    log.error("payload blueprint %s missing or vacuum_only", m["payload_blueprint"])
                    return
                if cash - pbp.get("import_cost", 0) * 1.2 > self.cash_floor:
                    self.send(tick, "build_kit", [{"kind": "build_assembly", "blueprint_id": pbp["id"], "node_id": port,
                                                   "packed": True, "label": pl_label,
                                                   "insured": bool(m.get("insured", True))}],
                              f"build packed payload {pl_label}")
                return
            inv = (snap.get("inventories") or {}).get(port, {})
            buys = [{"kind": "spot_trade", "node_id": port, "commodity": k, "delta_tonnes": round(v - inv.get(k, 0.0) + 0.01, 2)}
                    for k, v in (m.get("cargo") or {}).items() if inv.get(k, 0.0) < v]
            if buys:
                self.send(tick, "buy_cargo", buys, f"buy cargo {m.get('cargo')}")
                return

        # 3. propellant: need per stage (stoichiometric) vs tanks vs node inventory
        need = {}
        for s in bp["stages"]:
            for k, v in solvers.split_propellant(s["propellant_mass_t"], s["propellant"]).items():
                need[k] = need.get(k, 0.0) + v
        tanks = tank_contents(asm)
        missing = {k: max(0.0, v - tanks.get(k, 0.0)) for k, v in need.items()}
        if any(v > 0.5 for v in missing.values()):
            inv = (snap.get("inventories") or {}).get(port, {})
            buys = []
            for k, v in missing.items():
                short = v - inv.get(k, 0.0)
                while short > 0.05:
                    q = round(min(short, 500.0) + 0.05, 2)
                    buys.append({"kind": "spot_trade", "node_id": port, "commodity": k, "delta_tonnes": q})
                    short -= q
            if buys:
                self.send(tick, f"buy:{asm_id}", buys, f"buy propellant {missing}")
                return
            refuel = {"kind": "refuel_assembly", "assembly_id": asm_id}
            refuel.update({f"{k}_tonnes": round(v, 3) for k, v in missing.items() if v > 0})
            self.send(tick, f"refuel:{asm_id}", [refuel], f"refuel {asm_id}")
            return

        # 4. launch gate
        w = pulse.get("home_weather") or home.get("weather") or {}
        if w.get("clearance") != "clear" or w.get("wind_shear_ms", 99) > self.max_shear:
            log.info("hold: weather %s shear %.1f (next clear in %s)", w.get("clearance"),
                     w.get("wind_shear_ms", -1), w.get("next_clear_eta_ticks"))
            return
        dest = m.get("destination_node", "leo_return")
        lat = home.get("lat_deg", 0.0)
        az = m.get("launch_azimuth_deg")
        if az is None:
            az = solvers.best_azimuth(lat, SHELL_INC.get(dest, lat), home.get("min_azimuth_deg", 0),
                                      home.get("max_azimuth_deg", 180))["azimuth_deg"]
        act = {"kind": "launch_transit", "assembly_id": asm_id, "destination_node": dest,
               "launch_azimuth_deg": az, "weather_override": False}
        for k in ("cargo", "transfer_mode", "tof_hours"):
            if k in m:
                act[k] = m[k]
        if kit_id:
            act["kits"] = [kit_id]
        if self.send(tick, f"launch:{asm_id}", [act], f"launch to {dest} az {az:.1f} (weather clear)") is not None:
            self.db.set_meta(f"launched:{asm_id}", tick)
            self.db.set_meta("flights_launched", self.db.get_meta("flights_launched", 0) + 1)

    # ------------------------------------------------------------- loop
    def tick_once(self):
        pulses = self.db.latest("telemetry_pulse")
        if not pulses:
            return None
        pulse = pulses[0]["data"]
        tick = pulse.get("tick", pulses[0]["tick"])
        snap = self.snapshot(tick)
        if not snap:
            return tick
        for r in self.receipts_since(tick - 2):
            d = r["data"] or {}
            if r["kind"] == "action_receipt" and not d.get("ok", True):
                log.warning("receipt FAILED t%s: %s", r["tick"], d.get("summary"))
        self.policy_software(tick, snap)
        self.policy_mission(tick, snap, pulse)
        self.policy_fdir(tick, snap)
        return tick

    def run(self):
        self.start_ingest()
        log.info("daemon up (%s); mission=%s", "LIVE" if self.live else "dry-run", self.mission or "none")
        last = None
        while True:
            try:
                tick = self.tick_once()
                if tick is not None and tick != last:
                    last = tick
            except Exception:  # noqa: BLE001 - the daemon must keep running
                log.exception("tick failed")
            time.sleep(1.0)


def tank_contents(asm):
    """Best-effort read of propellant already loaded on an assembly."""
    for key in ("propellant", "tanks", "fuel_by_commodity", "propellant_by_commodity"):
        v = asm.get(key)
        if isinstance(v, dict):
            return {k: float(x) for k, x in v.items() if isinstance(x, (int, float))}
    out = {}
    for c in ("lox", "lh2", "lch4", "rp1", "xenon"):
        for k in (f"fuel_{c}_t", f"{c}_t", c):
            if isinstance(asm.get(k), (int, float)):
                out[c] = float(asm[k])
                break
    return out
