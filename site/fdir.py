def step_site(telem, mem):
    # SZX generic edge FDIR v1 - keeps any off-Earth asset alive first,
    # productive second. Thermal and power envelopes from SKILL.md 4.3.
    out = {"enabled": True, "auto_repair": True, "coolant_loop": 3}
    # coolant: isolate a leaking loop (pressure falling or low) and run the healthy one
    la = telem.get("loop_a_kpa", 240.0)
    lb = telem.get("loop_b_kpa", 240.0)
    pa = mem.get("la", la)
    pb = mem.get("lb", lb)
    mem["la"] = la
    mem["lb"] = lb
    a_bad = la < 160.0 or la < pa - 8.0
    b_bad = lb < 160.0 or lb < pb - 8.0
    if a_bad and not b_bad:
        out["coolant_loop"] = 2
    elif b_bad and not a_bad:
        out["coolant_loop"] = 1
    T = telem.get("bus_temp_k", 290.0)
    batt = telem.get("battery_pct", 1.0)
    rej = telem.get("heat_reject_kw", 0.0)
    gen = telem.get("heat_gen_kw", 0.0)
    duty = mem.get("duty", 1.0)

    # thermal: nominal 238..345 K, runaway damage > 395 K, freeze < 218 K
    # thermal throttle starts at 345 K: hold the bus near 338 K, not far below it
    if T > 360.0 or gen > 1.05 * rej:
        duty = duty * 0.7
    elif T > 342.0:
        duty = duty * 0.9
    elif T < 336.0 and batt > 0.35:
        duty = duty + 0.1
    heater = 0.0
    if T < 245.0:
        heater = clamp((250.0 - T) * 2.0, 0.0, 60.0)
        duty = max(duty, 0.6)  # waste heat helps
    # power: protect the battery through eclipse / lunar night
    if batt < 0.15:
        duty = min(duty, 0.2)
    elif batt < 0.35:
        duty = min(duty, 0.6)
    if telem.get("last_power_ratio", 1.0) < 0.9:
        duty = min(duty, 0.8)
    duty = clamp(duty, 0.0, 1.0)
    mem["duty"] = duty
    out["duty_cycle"] = duty
    out["heater_kw"] = heater

    # cryo: cooler only within radiator margin (1 kW cooler -> 1.15 kW heat)
    margin = rej - gen
    cool = 0.0
    if telem.get("fuel_lh2_t", 0.0) + telem.get("fuel_lox_t", 0.0) + telem.get("fuel_lch4_t", 0.0) > 0.0:
        cool = clamp(margin / 1.15 * 0.6, 0.0, 8.0)
    out["cryocooler_kw"] = cool
    vent = {}
    if telem.get("lh2_ullage_kpa", 0.0) > 260.0 or (T > 380.0 and telem.get("fuel_lh2_t", 0.0) > 0.0):
        vent["lh2"] = min(telem.get("fuel_lh2_t", 0.0), 0.5)
    if telem.get("lox_ullage_kpa", 0.0) > 260.0:
        vent["lox"] = min(telem.get("fuel_lox_t", 0.0), 0.5)
    if len(vent) > 0:
        out["vent"] = vent

    # avionics: single-event latch-up and upsets
    if telem.get("sel_latched", False):
        out["avionics_power_cycle"] = True
    if telem.get("edac_seu_count", 0) > 3 or telem.get("flare_active", False):
        out["edac_scrub"] = True
    cme = telem.get("cme_eta_ticks", None)
    if cme != None and cme >= 0 and cme <= 2:
        out["duty_cycle"] = min(out["duty_cycle"], 0.3)
        out["edac_scrub"] = True

    # debris / conjunction
    if telem.get("in_conjunction", False) or telem.get("collision_risk_pct", 0.0) > 2.0:
        out["evade_conjunction"] = True

    # surface wear: dust and auger glaze
    if telem.get("solar_dust_coat", 0.0) > 0.15 and batt > 0.3:
        out["eds_dust_sweep_kw"] = 10.0
    if telem.get("auger_glaze_mm", 0.0) > 1.5:
        out["drill_rpm"] = -60.0
        out["bakeout_kw"] = 20.0
    if telem.get("stack_fouling", 0.0) > 0.5:
        out["purge_valve_open"] = True
    if telem.get("health", 1.0) < 0.6:
        out["repair_kw"] = 15.0
    return out
