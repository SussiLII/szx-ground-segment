def step(telem, mem):
    # SZX ascent GNC v1 - gravity turn through max-Q, then closed-loop
    # vertical-velocity guidance to circularise near target_alt_m.
    # Tunables live in mem so the ground can override them per flight.
    if mem.get("init") == None:
        mem["init"] = 1
        mem["kick_v"] = 55.0       # m/s air speed to start pitch-over
        mem["kick_deg"] = 3.5      # initial pitch-over from vertical
        mem["q_soft"] = 36000.0    # throttle back above this dynamic pressure
        mem["s1_reserve"] = 55.0   # t kept for booster recovery (twin: 55 lands with 11.8 t payload to leo_freeflyer, 45 crashes)
        mem["peri_cut"] = 152000.0 # SECO periapsis
        mem["phase"] = 0
    out = {"throttle": 1.0, "pitch_deg": 90.0}
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    vair = telem["v_air_ms"]
    q = telem["dyn_pressure_pa"]
    stage = telem["stage_idx"]
    # flight path angle relative to air
    vat = vt - telem["rot_vel_ms"] * telem["r_m"] / telem["body_radius_m"]
    fpa = degrees(atan2(vr, vat)) if vair > 15.0 else 90.0

    if stage < 0.5:
        if vair < mem["kick_v"]:
            out["pitch_deg"] = 90.0
        elif mem["phase"] == 0:
            out["pitch_deg"] = 90.0 - mem["kick_deg"]
            if fpa < 90.0 - mem["kick_deg"]:
                mem["phase"] = 1
        else:
            # zero-alpha gravity turn, floor keeps lofting until upper stage
            out["pitch_deg"] = max(fpa, 24.0) if alt < 60000.0 else max(fpa - 4.0, 10.0)
        if q > mem["q_soft"]:
            out["throttle"] = clamp(1.0 - (q - mem["q_soft"]) / 12000.0, 0.45, 1.0)
        if telem["stage_fuel_t"] <= mem["s1_reserve"] + 0.05:
            out["stage_sep"] = True
            out["throttle"] = 0.0
        return out

    # ---- upper stage --------------------------------------------------
    if telem["fairing_attached"] and telem["atm_pressure_pa"] < 1.0:
        out["fairing_jettison"] = True
    if telem["periapsis_m"] >= mem["peri_cut"]:
        out["throttle"] = 0.0
        out["pitch_deg"] = 0.0
        return out
    ht = telem["target_alt_m"]
    r = telem["r_m"]
    acc = max(telem["max_accel_ms2"], 0.1)
    # time-to-go from the rocket equation for the remaining horizontal dv
    vorb = sqrt(telem["local_g_ms2"] * r)
    dv = max(vorb - vt, 1.0)
    ve = max(telem["isp_eff_s"], 1.0) * 9.80665
    m = telem["mass_t"]
    tgo = max(m * (1.0 - exp(-dv / ve)) * ve / (acc * m), 8.0)
    vr_des = clamp(2.0 * (ht - alt) / tgo, -120.0, 650.0)
    need = (vr_des - vr) / 20.0 + telem["local_g_ms2"] - vt * vt / r
    s = clamp(need / acc, -0.7, 0.9)
    out["pitch_deg"] = degrees(asin(s))
    # if still in thick air keep alpha small
    # stay inside the structural Q*sin(alpha) < 0.30*maxQ envelope (80% margin)
    if q > 4000.0:
        lim = degrees(asin(clamp(0.24 * telem["max_q_limit_pa"] / q, 0.0, 1.0)))
        out["pitch_deg"] = clamp(out["pitch_deg"], fpa - lim, fpa + lim)
    return out
