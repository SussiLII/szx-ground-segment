def step(telem, mem):
    # SZX stage-1 recovery v1: retro burn to pull the impact point into the
    # ASDS corridor (20..680 km downrange), entry burn to cap Q, then a
    # single-engine suicide burn to <= 3.5 m/s touchdown.
    if mem.get("init") == None:
        mem["init"] = 1
        mem["target_dr"] = 300000.0
        mem["q_entry"] = 52000.0
        mem["retro_done"] = False
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    vh = telem["v_rel_tangential_ms"]
    dr = telem["downrange_m"]
    g = telem["local_g_ms2"]
    q = telem["dyn_pressure_pa"]
    n = telem["engine_count"]
    out = {"throttle": 0.0}
    acc1 = max(telem["max_accel_ms2"] / n, 0.1)
    # engines for burns: keep thrust accel under ~10 g (limit 14.5 g incl. drag)
    k = int(clamp(floor(98.0 / max(acc1, 0.1)), 1.0, n))
    # ballistic (drag-free) impact prediction - conservative long
    tf = (vr + sqrt(max(vr * vr + 2.0 * g * max(alt, 0.0), 0.0))) / g
    pred = dr + vh * tf
    if not mem["retro_done"]:
        if pred > mem["target_dr"] and telem["stage_fuel_t"] > 0.5:
            out["throttle"] = 1.0
            out["active_engines"] = k
            out["pitch_deg"] = 180.0 if vh > 0 else 0.0
            return out
        mem["retro_done"] = True
    vs = telem["v_surface_ms"]
    # entry burn: keep dynamic pressure below the 72 kPa structural limit
    if q > mem["q_entry"] and alt > 8000.0:
        out["throttle"] = 1.0
        out["active_engines"] = min(k, 3)
        return out
    # terminal: single engine, decelerate along the velocity vector
    h = max(alt - 2.0, 0.1)
    need = (vs * vs) / (2.0 * h) + g
    if mem.get("landing") == None:
        if need > 0.80 * acc1 and alt < 15000.0:
            mem["landing"] = 1
        else:
            return out
    if alt < 40.0:
        # final metres: hold a gentle sink rate
        need = g + (-vr - 2.0) * 1.5
    # fewest engines that can supply the needed deceleration with margin
    e = int(clamp(ceil(need / (0.85 * acc1)), 1.0, n))
    out["active_engines"] = e
    out["throttle"] = clamp(need / (e * acc1), 0.32, 1.0) if need > 0.30 * acc1 else 0.0
    if vh * vh > 4.0 or alt > 40.0:
        out["pitch_deg"] = degrees(atan2(-vr, -vh))
    else:
        out["pitch_deg"] = 90.0
    return out
