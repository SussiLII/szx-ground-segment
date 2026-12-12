# SZX Ground Segment (Space Race v18.3)

Our own stack for company `co-36921` (home: `earth_ladakh`). The server keeps only a 32-tick buffer; everything durable lives here.

| Piece | File | What it does |
|---|---|---|
| Stream ingestor | `gs/ingest.py` | WebSocket (`/ws/company/stream`, ticketed) with HTTP catch-up; resumes at `max(cursor, min_available_seq-1)`, logs gaps, resets on server epoch change, backoff 0.5→5 s |
| Database | `gs/db.py` → `data/ground.db` | SQLite (WAL): every packet, cursor, gaps, telemetry snapshots, and an audit log of every daemon decision |
| Trajectory solvers | `gs/solvers.py` | Kepler propagation of catalog elements, universal-variable Lambert + porkchop search, Hohmann, plane change, Oberth, Tsiolkovsky, best launch azimuth, dish visibility, Friis bandwidth, light lag |
| Local RK4 twin | `gs/twin.py` | The published 0.5 s polar RK4 engine (atmosphere, jet-stream wind, Mach drag, nozzle backpressure, throttle floor, max-Q / Q·sinα / g limits, auto-SECO, booster recovery) plus a linter for the server's Python subset |
| Flight software | `flight/ascent.py`, `flight/booster_asds.py` | Gravity turn → time-to-go guidance to orbit; stage-1 retro / entry / landing burns to the ASDS corridor |
| Site autonomy | `site/fdir.py` | `step_site` FDIR: thermal, battery, cryo margin + venting, SEL / EDAC, CME, conjunction, dust, glaze |
| Control daemon | `gs/daemon.py` | Each tick: upload missing programs → build / bind / buy propellant / refuel / launch when weather clears → bind FDIR off-Earth. **Dry-run unless `--live`** |

## Use

```sh
uv run gs whoami
uv run gs ingest                     # keep running: persists the stream before 32-tick eviction
uv run gs status                     # cursor, gaps, last pulse, receipts, decisions
uv run gs twin --seeds 4 --payload 13.5 --booster flight/booster_asds.py   # free
uv run gs qualify --phase ascent --booster flight/booster_asds.py --yes    # $2,000
uv run gs azimuth --dest leo_return
uv run gs daemon --mission missions/leo_return_starter.json                # dry run
uv run gs daemon --mission missions/leo_return_starter.json --live         # acts
```

The token is read from `SPACERACE_API_TOKEN` or a gitignored `.env`.

## Live results

- Flight 1: Starter Lifter to `leo_freeflyer` (32.8°→28.5° plane change, 581 m/s), booster recovered, SZX-Beam-B solar-power-transmitter satellite deployed and earning beamed-energy revenue.
- Flight 2: rocket rebuilt on the recovered booster core ($126.7k vs $211k), second satellite deployed, booster recovered again.
- On-orbit FDIR has autonomously isolated coolant-loop leaks and scrubbed radiation upsets.

## Architecture notes

One Python process (`gs daemon`) runs a WebSocket ingestor thread that persists every stream packet to SQLite before the server's 32-tick eviction, and a 1 Hz control loop that reads the newest pulse from the DB (free) plus a quota-aware compact telemetry snapshot. Policies are ordered and idempotent: upload software → build launcher and packed payload → bind GNC → buy propellant in stoichiometric ratio → refuel → launch when weather is clear → deploy kit → bind FDIR. Every action carries an idempotency key, is de-duplicated by wall clock, logged to an audit table, and confirmed through `action_receipt` packets; a flight cap stops it spending beyond what was approved. Flight software is designed in the local RK4 twin (free), which matched the metered server stand to within 0.5 s and 0.4 t of propellant, then qualified on the stand before binding. Payload and orbit were chosen by economics and risk: debris and collision risk per shell, buildable-on-Earth constraints, and live macro-market prices.

## Verification (2026-12-12)

- Twin: ascent succeeded in 24/24 runs (payload 0 and 13.5 t, azimuth 50–165°, shear 6 and 40 m/s, dispersion seeds); booster landed with a 60–75 t stage-1 reserve.
- Server stand, 1 run ($2,000): orbit 160×287 km and booster landed at 1.98 m/s. The twin matched it on SECO time, max-Q, propellant left (16.65 t) and booster fuel left (8.07 t). The server reports apsides 9–13 km lower than the twin does.
