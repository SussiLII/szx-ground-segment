"""Astrodynamics toolkit (km, s, km^3/s^2 unless noted), matching SKILL.md v18.3.

- J2000 Kepler propagation of catalog orbital elements (hierarchical parents)
- Universal-variable Lambert solver (Stumpff / Vallado, prograde/retrograde, 0-rev)
- Hohmann, plane change, Oberth departure, Tsiolkovsky
- Launch-site helpers: rotation assist, achieved inclination, best azimuth
- Comms helpers: dish visibility cone, Friis bandwidth, light lag
"""
import math

SEC_PER_TICK = 31104.0
HOURS_PER_TICK = 8.64
AU_KM = 149_597_870.7
C_KMS = 299_792.458
G0 = 9.80665
MU = {"sun": 1.32712440018e11, "earth": 398600.4418, "moon": 4904.8695,
      "mars": 42828.37, "jupiter": 126686534.0}
R_EARTH_KM = 6371.0
EARTH_ROT_DEG_PER_TICK = 129.6

# ----------------------------------------------------------------- vectors
def add(a, b): return [a[i] + b[i] for i in range(3)]
def sub(a, b): return [a[i] - b[i] for i in range(3)]
def scale(a, k): return [x * k for x in a]
def dot(a, b): return sum(a[i] * b[i] for i in range(3))
def norm(a): return math.sqrt(dot(a, a))
def cross(a, b): return [a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0]]


# ----------------------------------------------------------------- Kepler
def solve_kepler(M, e, tol=1e-12):
    M = math.fmod(M, 2 * math.pi)
    E = M if e < 0.8 else math.pi
    for _ in range(60):
        dE = (E - e * math.sin(E) - M) / (1 - e * math.cos(E))
        E -= dE
        if abs(dE) < tol:
            break
    return E


def elements_to_state(a, e, inc_deg, raan_deg, argp_deg, M, mu):
    """Position (km) and velocity (km/s) in the parent frame from classical elements."""
    E = solve_kepler(M, e)
    cE, sE = math.cos(E), math.sin(E)
    b = a * math.sqrt(1 - e * e)
    xp, yp = a * (cE - e), b * sE
    n = math.sqrt(mu / a ** 3)
    rdot = n * a / (1 - e * cE)
    vxp, vyp = -a * sE * rdot / a, b * cE * rdot / a
    i, O, w = map(math.radians, (inc_deg, raan_deg, argp_deg))
    cO, sO, ci, si, cw, sw = math.cos(O), math.sin(O), math.cos(i), math.sin(i), math.cos(w), math.sin(w)
    R = [[cO*cw - sO*sw*ci, -cO*sw - sO*cw*ci, sO*si],
         [sO*cw + cO*sw*ci, -sO*sw + cO*cw*ci, -cO*si],
         [sw*si, cw*si, ci]]
    r = [R[k][0]*xp + R[k][1]*yp for k in range(3)]
    v = [R[k][0]*vxp + R[k][1]*vyp for k in range(3)]
    return r, v


def state_at(el, t_hours, mu=None):
    """Catalog element dict -> state at t_hours. Keys tolerated:
    semi_major_axis_km|a_km, eccentricity|e, inc_deg, lon_asc_node_deg,
    arg_periapsis_deg, mean_anomaly_deg|M0_deg, period_hours."""
    a = el.get("semi_major_axis_km", el.get("a_km", el.get("a")))
    if el.get("parent", "").lower() == "sun" and a < 1000.0:   # catalog gives heliocentric a in AU
        a *= AU_KM
    e = el.get("eccentricity", el.get("e", 0.0))
    M0 = math.radians(el.get("mean_anomaly_0_deg", el.get("mean_anomaly_deg", el.get("M0_deg", 0.0))))
    T = el.get("period_hours")
    if T is None:
        T = 2 * math.pi * math.sqrt(a ** 3 / mu) / 3600.0
    M = M0 + 2 * math.pi * (t_hours / T)
    mu_eff = mu if mu else 4 * math.pi ** 2 * a ** 3 / (T * 3600.0) ** 2
    return elements_to_state(a, e, el.get("inc_deg", 0.0), el.get("lon_asc_node_deg", 0.0),
                             el.get("arg_periapsis_deg", 0.0), M, mu_eff)


# ----------------------------------------------------------------- Lambert
def _stumpff(z):
    if z > 1e-6:
        s = math.sqrt(z)
        return (1 - math.cos(s)) / z, (s - math.sin(s)) / s ** 3
    if z < -1e-6:
        s = math.sqrt(-z)
        return (math.cosh(s) - 1) / -z, (math.sinh(s) - s) / s ** 3
    return 0.5 - z / 24 + z * z / 720, 1 / 6 - z / 120 + z * z / 5040


def lambert(r1, r2, tof, mu, prograde=True, tol=1e-9, max_iter=200):
    """Universal-variable Lambert (single revolution). Returns (v1, v2) in km/s."""
    R1, R2 = norm(r1), norm(r2)
    cz = cross(r1, r2)[2]
    cos_dnu = max(-1.0, min(1.0, dot(r1, r2) / (R1 * R2)))
    dnu = math.acos(cos_dnu)
    if (prograde and cz < 0) or (not prograde and cz >= 0):
        dnu = 2 * math.pi - dnu
    A = math.sin(dnu) * math.sqrt(R1 * R2 / (1 - cos_dnu))
    if abs(A) < 1e-12:
        raise ValueError("Lambert: 180-degree transfer is singular; perturb the geometry")

    def y_of(z):
        C, S = _stumpff(z)
        return R1 + R2 + A * (z * S - 1) / math.sqrt(C), C, S

    def tof_of(z):
        y, C, S = y_of(z)
        if y < 0:
            return None
        x = math.sqrt(y / C)
        return (x ** 3 * S + A * math.sqrt(y)) / math.sqrt(mu)

    # bracket then bisect on z (robust; Newton not needed at these call rates)
    # tof(z) increases monotonically; find the smallest z with y(z) >= 0 as the lower bracket.
    lo, hi = -100.0, 4 * math.pi ** 2 - 1e-6
    while tof_of(lo) is None:
        lo += 0.1
        if lo > hi:
            raise ValueError("Lambert: could not bracket")
    if tof_of(lo) > tof:
        raise ValueError("Lambert: TOF shorter than the minimum hyperbolic transfer")
    for _ in range(max_iter):
        z = 0.5 * (lo + hi)
        t = tof_of(z)
        if t is None or t < tof:
            lo = z
        else:
            hi = z
        if abs(hi - lo) < tol:
            break
    y, C, S = y_of(z)
    f = 1 - y / R1
    g = A * math.sqrt(y / mu)
    gdot = 1 - y / R2
    v1 = scale(sub(r2, scale(r1, f)), 1 / g)
    v2 = scale(sub(scale(r2, gdot), r1), 1 / g)
    return v1, v2


def porkchop(dep_state_fn, arr_state_fn, t0_h, dep_window_h, tof_range_h, mu, step_h=24.0):
    """Grid-search departure time x TOF. state_fn(t_h)->(r,v). Returns best dict by total dv."""
    best = None
    t = t0_h
    while t <= t0_h + dep_window_h:
        r1, vp1 = dep_state_fn(t)
        tof = tof_range_h[0]
        while tof <= tof_range_h[1]:
            r2, vp2 = arr_state_fn(t + tof)
            try:
                v1, v2 = lambert(r1, r2, tof * 3600.0, mu)
            except (ValueError, ZeroDivisionError):
                tof += step_h
                continue
            dv1, dv2 = norm(sub(v1, vp1)), norm(sub(v2, vp2))
            if best is None or dv1 + dv2 < best["dv_total"]:
                best = {"dep_h": t, "tof_h": tof, "v_inf_dep": dv1, "v_inf_arr": dv2, "dv_total": dv1 + dv2}
            tof += step_h
        t += step_h
    return best


# ----------------------------------------------------------------- manoeuvres
def v_circ(mu, r): return math.sqrt(mu / r)


def hohmann(mu, r1, r2):
    a = 0.5 * (r1 + r2)
    dv1 = math.sqrt(mu / r1) * (math.sqrt(2 * r2 / (r1 + r2)) - 1)
    dv2 = math.sqrt(mu / r2) * (1 - math.sqrt(2 * r1 / (r1 + r2)))
    return {"dv1": abs(dv1), "dv2": abs(dv2), "dv": abs(dv1) + abs(dv2),
            "tof_s": math.pi * math.sqrt(a ** 3 / mu)}


def plane_change_dv(v_orb, d_inc_deg):
    return 2 * v_orb * math.sin(math.radians(abs(d_inc_deg)) / 2)


def oberth_dv(v_inf, mu, r_p):
    vc = math.sqrt(mu / r_p)
    return math.sqrt(v_inf ** 2 + 2 * vc ** 2) - vc


def tsiolkovsky_dv(isp_s, m0, mf):
    return isp_s * G0 * math.log(m0 / mf)  # m/s


def propellant_for_dv(dv_ms, isp_s, m0):
    return m0 * (1 - math.exp(-dv_ms / (isp_s * G0)))


def split_propellant(total_t, propellant):
    lox = {"kerolox": 0.72, "methalox": 0.78, "hydrolox": 0.857}.get(propellant, 0.0)
    fuel = {"kerolox": "rp1", "methalox": "lch4", "hydrolox": "lh2",
            "lh2_ntp": "lh2", "xenon_hall": "xenon"}[propellant]
    return {"lox": total_t * lox, fuel: total_t * (1 - lox)}


# ----------------------------------------------------------------- launch site
def rotation_assist(lat_deg, az_deg):
    return 465.1 * math.cos(math.radians(lat_deg)) * math.sin(math.radians(az_deg))


def achieved_inclination(lat_deg, az_deg):
    c = math.cos(math.radians(lat_deg)) * math.sin(math.radians(az_deg))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def best_azimuth(lat_deg, target_inc_deg, az_min, az_max, v_orb_ms=7670.0, step=0.5):
    """Azimuth in corridor minimising (plane-change dv - rotation assist)."""
    best = None
    az = az_min
    while az <= az_max + 1e-9:
        inc = achieved_inclination(lat_deg, az)
        cost = plane_change_dv(v_orb_ms, inc - target_inc_deg) - rotation_assist(lat_deg, az)
        if best is None or cost < best[1]:
            best = (az, cost, inc)
        az += step
    return {"azimuth_deg": best[0], "net_cost_ms": best[1], "inc_achieved_deg": best[2],
            "dv_plane_ms": plane_change_dv(v_orb_ms, best[2] - target_inc_deg),
            "v_rot_ms": rotation_assist(lat_deg, best[0])}


# ----------------------------------------------------------------- comms
def angular_diff(a, b):
    d = (a - b) % 360.0
    return min(d, 360.0 - d)


def dish_visible(dish_lon_deg, tick, target_ecl_lon_deg, half_cone=118.0):
    return angular_diff(dish_lon_deg + EARTH_ROT_DEG_PER_TICK * tick, target_ecl_lon_deg) <= half_cone


def next_pass_tick(dish_lon_deg, tick, target_ecl_lon_deg, horizon=10):
    for k in range(horizon):
        if dish_visible(dish_lon_deg, tick + k, target_ecl_lon_deg):
            return tick + k
    return None


def friis_kbps(dish_mbps, r_au, relay_boost=False):
    raw = max(25.0, dish_mbps) * 1000.0 / (max(0.015, r_au) ** 2 * 400.0)
    floor = 25000.0 if r_au <= 0.02 else 80.0
    return max(floor, min(500000.0, raw * (1.35 if relay_boost else 1.0)))


def light_lag_ticks(r_km):
    return math.ceil(2 * (r_km / C_KMS) / SEC_PER_TICK)
