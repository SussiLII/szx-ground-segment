"""Fly flight programs in the local twin against the Starter Lifter blueprint.
usage: uv run python tests/run_twin.py [--seeds N] [--booster flight/booster_asds.py]"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from gs import twin  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--ascent", default="flight/ascent.py")
ap.add_argument("--booster")
ap.add_argument("--standalone-booster", action="store_true")
ap.add_argument("--seeds", type=int, default=0)
ap.add_argument("--payload", type=float, default=0.0)
ap.add_argument("--az", type=float, default=90.0)
ap.add_argument("--shear", type=float, default=6.0)
ap.add_argument("--lat", type=float, default=32.779)
ap.add_argument("--elev", type=float, default=3450.0)
ap.add_argument("--trace", action="store_true")
a = ap.parse_args()

bp = json.load(open(ROOT / "data/telem_full.json"))["blueprints"]["bp_starter_lifter_mk1"]
asc = (ROOT / a.ascent).read_text()
bst = (ROOT / a.booster).read_text() if a.booster else None
for p in twin.lint_vm(asc) + (twin.lint_vm(bst) if bst else []):
    print("LINT:", p)

if a.standalone_booster:
    for seed in [None] + list(range(1, a.seeds + 1)):
        r = twin.fly_booster(bp, bst, lat_deg=a.lat, elevation_m=a.elev, seed=seed)
        print(f"seed={seed}", r.summary())
    sys.exit()

for seed in [None] + list(range(1, a.seeds + 1)):
    r = twin.fly_ascent(bp, asc, bst, payload_t=a.payload, lat_deg=a.lat, elevation_m=a.elev,
                        azimuth_deg=a.az, wind_shear_ms=a.shear, seed=seed)
    print(f"seed={seed}", r.summary())
    if a.trace and seed is None:
        for row in r.trace[::10]:
            print("  t=%6.1f alt=%7.1fkm dr=%7.1fkm vr=%7.1f vt=%7.1f q=%6.0f fuel=%6.1f st=%d p=%5.1f thr=%.2f" %
                  (row[0], row[1] / 1e3, row[2] / 1e3, *row[3:6], row[6], row[7], row[8], row[9]))
        if r.booster:
            for row in r.booster.trace[::10]:
                print("  B t=%6.1f alt=%7.1fkm dr=%7.1fkm vr=%7.1f vt=%7.1f q=%6.0f fuel=%6.1f p=%6.1f thr=%.2f" %
                      (row[0], row[1] / 1e3, row[2] / 1e3, *row[3:6], row[6], row[8], row[9]))
