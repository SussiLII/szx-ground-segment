"""Local digital twin of the server's 0.5 s polar-2D RK4 flight engine.

Implements the published SKILL.md v18.3 section 4.1 equations for `ascent`
(with optional stage-1 `booster_landing` fork) and standalone
`booster_landing`. Flight programs run as real Python under a sandbox that
exposes only the VM builtins, plus a static linter for VM-unsupported syntax.

The twin is a surrogate: it is calibrated against stand results via
`compare_with_stand()`; trust it for design iteration, then qualify once on
the metered stand before binding software to a live vehicle.
"""
import ast
import math
import sys
from dataclasses import dataclass, field

G0 = 9.80665

BODIES = {
    "earth": dict(mu=398600.4418e9, R=6371.0e3, g0=9.80665, rho0=1.225, H=8400.0, atm_top=110e3,
                  temp0=288.0, gammaR=401.8, p0=101325.0, kSG=1.7415e-4, parking_alt=220e3,
                  jet=(11500.0, 4200.0, 26.0)),
    "mars": dict(mu=42828.37e9, R=3389.5e3, g0=3.721, rho0=0.020, H=11100.0, atm_top=115e3,
                 temp0=215.0, gammaR=250.0, p0=610.0, kSG=1.90e-4, parking_alt=250e3,
                 jet=(9000.0, 4500.0, 14.0)),
    "moon": dict(mu=4904.8695e9, R=1737.4e3, g0=1.625, rho0=0.0, H=1.0, atm_top=0.0,
                 temp0=210.0, gammaR=0.0, p0=0.0, kSG=0.0, parking_alt=100e3, jet=(0, 1, 0)),
}

PROP = {"kerolox": 342.0, "methalox": 378.0, "hydrolox": 455.0, "lh2_ntp": 880.0, "xenon_hall": 2900.0}
VACUUM_ONLY = {"lh2_ntp", "xenon_hall"}


# ======================================================================= vehicle
@dataclass
class Stage:
    name: str
    propellant: str
    prop_t: float
    dry_t: float
    engines: int
    thrust_kn: float          # vacuum, per engine
    eps: float
    reusable: bool = False
    prop_cap_t: float = 0.0

    @property
    def isp_vac(self):
        eps_norm = min(1.0, max(0.0, math.log(self.eps / 8.0) / math.log(15.0)))
        return PROP[self.propellant] * (0.91 + 0.13 * eps_norm)


@dataclass
class Vehicle:
    stages: list
    fairing_d: float = 0.0
    fairing_l: float = 0.0
    fairing_t: float = 0.0
    max_q_pa: float = 52000.0
    bus_t: float = 0.0        # blueprint dry mass not accounted to stages/fairing
    payload_t: float = 0.0

    @classmethod
    def from_blueprint(cls, bp, payload_t=0.0, fuel_fraction=1.0):
        st = []
        for s in bp["stages"]:
            st.append(Stage(s["name"], s["propellant"], s["propellant_mass_t"] * fuel_fraction, s["dry_mass_t"],
                            int(s["engine_count"]), s["thrust_per_engine_kn"], s["nozzle_expansion_ratio"],
                            bool(s.get("reusable")), s["propellant_mass_t"]))
        f = bp.get("fairing") or {}
        bus = max(0.0, bp.get("dry_mass_t", 0.0) - sum(s.dry_t for s in st) - f.get("mass_t", 0.0))
        return cls(st, f.get("diameter_m", 0.0), f.get("length_m", 0.0), f.get("mass_t", 0.0),
                   f.get("max_q_pa", 52000.0), bus, min(payload_t, 5000.0))


# ======================================================================= sandbox
VM_FORBIDDEN = (ast.Lambda, ast.ClassDef, ast.Try, ast.With, ast.Global, ast.Nonlocal, ast.Delete,
                ast.Assert, ast.Yield, ast.YieldFrom, ast.AsyncFunctionDef, ast.Await, ast.Raise,
                ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp, ast.Set)
if hasattr(ast, "TryStar"):
    VM_FORBIDDEN += (ast.TryStar,)


def lint_vm(source, entry="step"):
    """Static check against the server VM grammar. Returns a list of problems (empty = OK)."""
    probs = []
    if len(source.encode()) > 24576:
        probs.append(f"source {len(source.encode())} B > 24576 B")
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return [f"syntax error line {e.lineno}: {e.msg}"]
    if not any(isinstance(n, ast.FunctionDef) and n.name == entry for n in tree.body):
        probs.append(f"missing def {entry}(telem, mem)")
    for n in ast.walk(tree):
        line = getattr(n, "lineno", "?")
        if isinstance(n, VM_FORBIDDEN):
            probs.append(f"line {line}: {type(n).__name__} not supported by VM")
        elif isinstance(n, ast.Compare) and any(isinstance(o, (ast.Is, ast.IsNot)) for o in n.ops):
            probs.append(f"line {line}: 'is'/'is not' unsupported (use == None)")
        elif isinstance(n, ast.AugAssign) and not isinstance(n.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            probs.append(f"line {line}: augmented operator {type(n.op).__name__} unsupported")
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module]
            if names != ["math"]:
                probs.append(f"line {line}: only 'import math' allowed")
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id != "math" \
                and n.attr not in ("get", "append", "keys", "values", "items", "pop"):
            probs.append(f"line {line}: attribute access .{n.attr} may be unsupported")
    return probs


def _vm_globals():
    g = {k: getattr(math, k) for k in ("sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "atan2",
                                         "hypot", "exp", "log", "log10", "pow", "floor", "ceil",
                                         "radians", "degrees", "fabs", "isnan", "isinf")}
    g.update(abs=abs, round=round, min=min, max=max, sum=sum, len=len, int=int, float=float,
             bool=bool, range=range, math=math, str=str, list=list, dict=dict,
             clamp=lambda x, lo, hi: max(lo, min(hi, x)))
    return {"__builtins__": {"__import__": lambda name, *a, **k: math}, **g}


class Program:
    """Compiled flight program. Counts executed lines per step as an op-budget proxy."""

    def __init__(self, source, entry="step"):
        self.problems = lint_vm(source, entry)
        self.g = _vm_globals()
        exec(compile(source, "<flight>", "exec"), self.g)
        self.fn = self.g[entry]
        self.mem = {}
        self.max_lines = 0
        self.total_lines = 0

    def __call__(self, telem):
        count = [0]

        def tracer(frame, event, arg):
            if event == "line":
                count[0] += 1
            return tracer
        old = sys.gettrace()
        sys.settrace(tracer)
        try:
            out = self.fn(telem, self.mem)
        finally:
            sys.settrace(old)
        self.max_lines = max(self.max_lines, count[0])
        self.total_lines += count[0]
        return out or {}


# ======================================================================= physics
def atmosphere(b, h_asl, atm_disp=1.0):
    if b["atm_top"] <= 0 or h_asl >= b["atm_top"]:
        return 0.0, 0.0, 300.0
    H = (1.04 if h_asl < 12000 else 0.90) * b["H"]
    tau = min(1.0, max(0.0, (b["atm_top"] - h_asl) / 6000.0))
    ex = math.exp(-h_asl / H) * tau * atm_disp
    T = max(190.0, b["temp0"] - 0.0055 * min(h_asl, 12000.0))
    return b["rho0"] * ex, b["p0"] * ex, max(180.0, math.sqrt(b["gammaR"] * T))


def wind(b, h_asl, live_shear, wind_disp=0.0):
    peak, width, amp = b["jet"]
    z = (h_asl - peak) / width
    if live_shear:
        sign = -1.0 if wind_disp < -0.15 else 1.0
        fade = min(1.0, max(0.0, (b["atm_top"] - h_asl) / 35000.0))
        return sign * live_shear * (0.32 + 0.68 * math.exp(-0.5 * z * z)) * fade * (1.0 + 0.10 * wind_disp)
    return wind_disp * amp * math.exp(-0.5 * z * z)


def ascent_cd(M, fineness, faired):
    base = min(0.34, max(0.14, 0.34 / math.sqrt(fineness)))
    trans = 0.28 * math.exp(-((M - 1.05) / 0.32) ** 2)
    sup = 0.13 / math.sqrt(max(0.3, M * M - 0.85)) if M > 1.25 else 0.0
    return (base + trans + sup) * (1.0 if faired else 2.75)


def apsides(b, r, vr, vt):
    mu = b["mu"]
    E = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    e = math.sqrt(max(0.0, 1 + 2 * E * h * h / (mu * mu)))
    if E < 0:
        a = -mu / (2 * E)
        return a * (1 + e) - b["R"], a * (1 - e) - b["R"], e
    return float("inf"), (h * h / mu) / (1 + e) - b["R"], e


@dataclass
class Result:
    outcome: str
    t: float
    reason: str = ""
    final: dict = field(default_factory=dict)
    trace: list = field(default_factory=list)
    booster: "Result" = None
    max_q: float = 0.0
    max_g: float = 0.0
    max_lines_per_step: int = 0
    problems: list = field(default_factory=list)

    def summary(self):
        f = self.final
        s = (f"{self.outcome:<14} t={self.t:7.1f}s  apo={f.get('apoapsis_m', 0)/1e3:8.1f}km "
             f"peri={f.get('periapsis_m', 0)/1e3:8.1f}km e={f.get('e', 0):.3f} "
             f"fuel={f.get('stage_fuel_t', 0):6.2f}t stage={f.get('stage_idx')} maxQ={self.max_q/1e3:5.1f}kPa "
             f"maxG={self.max_g:4.1f} lines/step<={self.max_lines_per_step} {self.reason}")
        if self.booster:
            s += "\n  booster: " + self.booster.summary()
        return s


class Sim:
    """Shared integrator. Subclasses define forces, telemetry, and termination."""
    dt = 0.5

    def __init__(self, body="earth", lat_deg=0.0, elevation_m=0.0, azimuth_deg=None,
                 wind_shear_ms=0.0, seed=None):
        self.b = BODIES[body]
        self.body = body
        self.elev = max(0.0, elevation_m)
        if body == "earth":
            k = math.sin(math.radians(azimuth_deg)) if azimuth_deg is not None else 1.0
            self.v_rot = 465.1 * math.cos(math.radians(lat_deg)) * k
        else:
            self.v_rot = {"mars": 241.2, "moon": 4.62}.get(body, 0.0)
        self.shear = wind_shear_ms
        if seed is None:
            self.atm_disp, self.thrust_disp, self.wind_disp = 1.0, 1.0, 0.0
        else:
            import random
            rng = random.Random(seed)
            self.atm_disp = rng.uniform(0.985, 1.015)
            self.thrust_disp = rng.uniform(0.990, 1.010)
            self.wind_disp = rng.uniform(-1.0, 1.0)

    def air(self, r, vr, vt, use_wind=True):
        b = self.b
        alt = r - b["R"]
        h_asl = max(0.0, alt) + self.elev
        rho, p, a_s = atmosphere(b, h_asl, self.atm_disp)
        w = wind(b, h_asl, self.shear, self.wind_disp) if use_wind else 0.0
        v_air_t = vt - self.v_rot * (r / b["R"]) - w
        v_air = math.hypot(vr, v_air_t)
        return dict(alt=alt, h_asl=h_asl, rho=rho, p=p, a_s=a_s, wind=w, v_air_t=v_air_t, v_air=v_air,
                    mach=v_air / a_s, q=0.5 * rho * v_air * v_air)

    def rk4(self, y, deriv):
        dt = self.dt
        k1 = deriv(y)
        k2 = deriv([y[i] + 0.5 * dt * k1[i] for i in range(5)])
        k3 = deriv([y[i] + 0.5 * dt * k2[i] for i in range(5)])
        k4 = deriv([y[i] + dt * k3[i] for i in range(5)])
        return [y[i] + dt / 6 * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]) for i in range(5)]


def _engine(stage, p_amb, throttle, active, thrust_disp):
    if throttle <= 0 or stage.prop_t <= 0:
        return 0.0, 0.0, stage.isp_vac
    loss = min(0.72, max(0.0, (p_amb / 101325.0) * (0.045 + 0.0072 * stage.eps)))
    eta = max(0.20, 1.0 - loss)
    fmax = stage.engines * stage.thrust_kn * 1e3 * eta * thrust_disp
    active = max(1, min(stage.engines, int(active or stage.engines)))
    F = fmax * min(1.0, max(0.32, throttle)) * active / stage.engines
    isp = stage.isp_vac * eta
    return F, F / (isp * G0), isp


# ======================================================================= ascent
class AscentSim(Sim):
    def __init__(self, vehicle: Vehicle, program, booster_program=None, max_t=2400.0, keep_trace=1.0, **kw):
        super().__init__(**kw)
        self.v = vehicle
        self.prog = program
        self.bprog = booster_program
        self.max_t = max_t
        self.keep_trace = keep_trace

    def run(self):
        b, v = self.b, self.v
        R = b["R"]
        idx = 0
        faired = v.fairing_d > 0
        fairing_jettisoned_in_atm = False
        maxq_limit = v.max_q_pa if faired else 52000.0
        y = [R, 0.0, 0.0, self.v_rot, 0.0]  # r, theta, vr, vt, (unused mass slot)
        target_alt = max(b["parking_alt"], b["atm_top"] + (35000.0 if b["atm_top"] > 0 else 15000.0))
        min_safe_peri = b["atm_top"] + 35000.0 if b["atm_top"] > 0 else max(5000.0, 0.45 * b["parking_alt"])
        settled = 0
        t = 0.0
        res = Result("timeout", 0.0)
        next_trace = 0.0
        booster_state = None
        cmd = {}
        while t < self.max_t:
            st = v.stages[idx]
            mass_t = sum(s.prop_t + s.dry_t for s in v.stages[idx:]) + v.bus_t + v.payload_t + \
                (v.fairing_t if faired else 0.0)
            r, th, vr, vt = y[0], y[1], y[2], y[3]
            a = self.air(r, vr, vt)
            apo, peri, e = apsides(b, r, vr, vt)
            fmax_now, _, isp_now = _engine(st, a["p"], 1.0, st.engines, self.thrust_disp)
            fpa = math.atan2(vr, a["v_air_t"]) if a["v_air"] > 15 else math.pi / 2
            pitch_prev = math.radians(cmd.get("pitch_deg", 90.0))
            aoa = min(math.pi, abs(pitch_prev - fpa)) if a["v_air"] > 40 else 0.0
            local_g = b["mu"] / r ** 2
            telem = dict(phase="ascent", body_id=self.body, t=t, alt_m=a["alt"], r_m=r, body_radius_m=R,
                         downrange_m=th * R, pad_error_m=abs(th * R), v_radial_ms=vr, v_tangential_ms=vt,
                         v_rel_tangential_ms=vt - self.v_rot * r / R, v_surface_ms=math.hypot(vr, vt - self.v_rot * r / R),
                         v_air_ms=a["v_air"], wind_shear_ms=a["wind"], orbital_speed_ms=math.hypot(vr, vt),
                         speed_ms=math.hypot(vr, vt), apoapsis_m=apo, periapsis_m=peri, target_alt_m=target_alt,
                         target_orb_vel_ms=math.sqrt(b["mu"] / (R + target_alt)),
                         escape_vel_ms=math.sqrt(2 * b["mu"] / R), rot_vel_ms=self.v_rot, body_g_ms2=b["g0"],
                         gravity_ms2=b["g0"], local_g_ms2=local_g, mach=a["mach"], dyn_pressure_pa=a["q"],
                         max_q_limit_pa=maxq_limit, aoa_deg=math.degrees(aoa), atm_pressure_pa=a["p"],
                         heat_flux_wm2=0.0 if faired else b["kSG"] * math.sqrt(a["rho"] / 1.5) * a["v_air"] ** 3,
                         g_load=res.max_g if t == 0 else self._last_g, mass_t=mass_t, stage_idx=float(idx),
                         stage_fuel_t=st.prop_t, engine_count=float(st.engines),
                         single_engine_thrust_kn=fmax_now / 1e3 / st.engines, min_throttle=0.32,
                         max_thrust_kn=fmax_now / 1e3, isp_eff_s=isp_now, nozzle_eps=st.eps,
                         max_accel_ms2=fmax_now / (mass_t * 1e3), twr_local=fmax_now / (mass_t * 1e3) / local_g,
                         fairing_attached=faired, e=e)
            try:
                cmd = self.prog(telem)
            except Exception as ex:  # noqa: BLE001 - mirrors server "script_error"
                res = Result("script_error", t, f"{type(ex).__name__}: {ex}")
                break
            # discrete commands
            if cmd.get("fairing_jettison") and faired:
                faired = False
                if a["h_asl"] < b["atm_top"]:
                    fairing_jettisoned_in_atm = True
                    maxq_limit = 14000.0
            if cmd.get("stage_sep") and idx < len(v.stages) - 1:
                if st.reusable and st.prop_t > 0.1 and self.bprog is not None:
                    booster_state = (list(y), Stage(**st.__dict__), t)
                idx += 1
                continue
            throttle = float(cmd.get("throttle", 0.0) or 0.0)
            pitch = math.radians(max(-90.0, min(90.0, float(cmd.get("pitch_deg", 90.0)))))
            active = cmd.get("active_engines", st.engines)
            F, mdot, _ = _engine(st, a["p"], throttle, active, self.thrust_disp)
            st_ref, fd = st, faired

            def deriv(s):
                r_, th_, vr_, vt_, _ = s
                aa = self.air(r_, vr_, vt_)
                m = mass_t * 1e3
                fine = min(12.0, max(1.5, v.fairing_l / v.fairing_d)) if fd else 2.8
                A = math.pi * (max(1.0, v.fairing_d) / 2) ** 2 if fd else 16.0
                D = aa["q"] * ascent_cd(aa["mach"], fine, fd) * A
                Dr = -D * vr_ / aa["v_air"] if aa["v_air"] > 1e-6 else 0.0
                Dt = -D * aa["v_air_t"] / aa["v_air"] if aa["v_air"] > 1e-6 else 0.0
                Fr, Ft = F * math.sin(pitch), F * math.cos(pitch)
                dvr = (Fr + Dr) / m - b["mu"] / r_ ** 2 + vt_ ** 2 / r_
                dvt = (Ft + Dt) / m - vr_ * vt_ / r_
                return [vr_, vt_ / r_ - self.v_rot / R, dvr, dvt, 0.0]

            y_new = self.rk4(y, deriv)
            burn = min(st_ref.prop_t, mdot * self.dt / 1e3)
            st_ref.prop_t -= burn
            if y_new[0] < R and t < 5:      # sitting on the pad (TWR<1 or unlit)
                y_new = [R, 0.0, 0.0, self.v_rot, 0.0]
            y = y_new
            t += self.dt
            # loads
            fine0 = min(12.0, max(1.5, v.fairing_l / v.fairing_d)) if fd else 2.8
            A0 = math.pi * (max(1.0, v.fairing_d) / 2) ** 2 if fd else 16.0
            D0 = a["q"] * ascent_cd(a["mach"], fine0, fd) * A0
            acc = (F + D0) / (mass_t * 1e3) / G0   # axial load: thrust + drag
            self._last_g = acc
            res.max_g = max(res.max_g, acc)
            res.max_q = max(res.max_q, a["q"])
            if self.keep_trace and t >= next_trace:
                res.trace.append((t, a["alt"], th * R, vr, vt, a["q"], st.prop_t, idx, math.degrees(pitch), throttle))
                next_trace += self.keep_trace
            # failure limits
            if a["q"] > maxq_limit:
                res = self._end(res, "rud", t, f"Q {a['q']:.0f} > limit {maxq_limit:.0f}"); break
            if a["q"] > 5000 and a["q"] * math.sin(aoa) > 0.30 * maxq_limit:
                res = self._end(res, "rud", t, f"Q*sin(aoa) {a['q']*math.sin(aoa):.0f} (aoa {math.degrees(aoa):.1f})"); break
            if not faired and telem["heat_flux_wm2"] > 280000:
                res = self._end(res, "rud", t, "unfaired heat flux"); break
            if acc > 13.0:
                res = self._end(res, "rud", t, f"axial load {acc:.1f} g"); break
            if y[0] < R and t > 5:
                res = self._end(res, "crash", t, "impact"); break
            apo, peri, e = apsides(b, y[0], y[2], y[3])
            if peri >= min_safe_peri and e < 0.22 and apo < 4 * target_alt:
                if throttle < 0.01:
                    res = self._end(res, "success", t, "orbit (engine off)"); break
                settled += 1
                if settled >= 4:
                    res = self._end(res, "success", t, "orbit (auto-SECO)"); break
            else:
                settled = 0
            if all(s.prop_t <= 1e-6 for s in v.stages[idx:]) and y[2] < 0 and peri < min_safe_peri:
                res = self._end(res, "fuel_exhausted", t, "suborbital, no propellant"); break
        res.t = t
        r, th, vr, vt = y[:4]
        apo, peri, e = apsides(b, r, vr, vt)
        st = v.stages[idx]
        res.final = dict(alt_m=r - R, apoapsis_m=apo, periapsis_m=peri, e=e, v_radial_ms=vr, v_tangential_ms=vt,
                         downrange_m=th * R, stage_idx=idx, stage_fuel_t=st.prop_t,
                         upper_fuel_t=v.stages[-1].prop_t)
        if self.prog is not None and hasattr(self.prog, "max_lines"):
            res.max_lines_per_step = self.prog.max_lines
            res.problems = self.prog.problems
        if booster_state and res.outcome == "success":
            yb, stb, tb = booster_state
            bs = BoosterSim(stb, self.bprog, body=self.body, lat_deg=0, elevation_m=self.elev)
            bs.v_rot = self.v_rot
            res.booster = bs.run_from(yb, tb)
        return res

    _last_g = 1.0

    @staticmethod
    def _end(res, outcome, t, reason):
        res.outcome, res.t, res.reason = outcome, t, reason
        return res


# ======================================================================= booster landing
class BoosterSim(Sim):
    def __init__(self, stage: Stage, program, max_t=1200.0, keep_trace=1.0, **kw):
        super().__init__(**kw)
        self.s = stage
        self.prog = program
        self.max_t = max_t
        self.keep_trace = keep_trace

    @classmethod
    def standalone(cls, bp, program, fuel_fraction=0.09, **kw):
        s = bp["stages"][0]
        st = Stage(s["name"], s["propellant"], max(3.0, s["propellant_mass_t"] * fuel_fraction), s["dry_mass_t"],
                   int(s["engine_count"]), s["thrust_per_engine_kn"], s["nozzle_expansion_ratio"], True,
                   s["propellant_mass_t"])
        sim = cls(st, program, **kw)
        R = sim.b["R"]
        y0 = [R + 62000.0, 95000.0 / R, 380.0, sim.v_rot + 1550.0, 0.0]
        return sim, y0

    def run_from(self, y, t0=0.0):
        b, s = self.b, self.s
        R = b["R"]
        A_ref = min(28.0, max(7.0, 6.5 + 0.045 * s.prop_cap_t))
        t = t0
        res = Result("timeout", t)
        th0 = 0.0
        next_trace = t
        while t - t0 < self.max_t:
            r, th, vr, vt = y[:4]
            a = self.air(r, vr, vt, use_wind=False)
            mass_t = s.dry_t + s.prop_t
            local_g = b["mu"] / r ** 2
            fmax, _, isp = _engine(s, a["p"], 1.0, s.engines, self.thrust_disp)
            v_rel_t = vt - self.v_rot * r / R
            v_surf = math.hypot(vr, v_rel_t)
            max_acc = fmax / (mass_t * 1e3)
            telem = dict(phase="booster_landing", body_id=self.body, t=t, alt_m=a["alt"], r_m=r, body_radius_m=R,
                         downrange_m=(th - th0) * R, pad_error_m=abs((th - th0) * R), v_radial_ms=vr,
                         v_tangential_ms=vt, v_rel_tangential_ms=v_rel_t, v_surface_ms=v_surf, v_air_ms=a["v_air"],
                         speed_ms=v_surf, orbital_speed_ms=math.hypot(vr, vt), rot_vel_ms=self.v_rot,
                         body_g_ms2=b["g0"], gravity_ms2=b["g0"], local_g_ms2=local_g, mach=a["mach"],
                         dyn_pressure_pa=a["q"], atm_pressure_pa=a["p"], max_q_limit_pa=72000.0,
                         heat_flux_wm2=b["kSG"] * math.sqrt(a["rho"] / 2.0) * a["v_air"] ** 3,
                         g_load=self._last_g, mass_t=mass_t, stage_idx=0.0, stage_fuel_t=s.prop_t,
                         engine_count=float(s.engines), single_engine_thrust_kn=fmax / 1e3 / s.engines,
                         min_throttle=0.32, max_thrust_kn=fmax / 1e3, isp_eff_s=isp, nozzle_eps=s.eps,
                         max_accel_ms2=max_acc, twr_local=max_acc / local_g,
                         stopping_dist_m=v_surf ** 2 / (2 * max(0.1, max_acc - local_g)))
            try:
                cmd = self.prog(telem)
            except Exception as ex:  # noqa: BLE001
                res.outcome, res.reason = "script_error", f"{type(ex).__name__}: {ex}"
                break
            throttle = float(cmd.get("throttle", 0.0) or 0.0)
            if "pitch_deg" in cmd and cmd["pitch_deg"] is not None:
                pitch = math.radians(max(-180.0, min(180.0, float(cmd["pitch_deg"]))))
            else:
                pitch = math.atan2(-vr, -a["v_air_t"])
            F, mdot, _ = _engine(s, a["p"], throttle, cmd.get("active_engines", s.engines), self.thrust_disp)

            def deriv(st_):
                r_, th_, vr_, vt_, _ = st_
                aa = self.air(r_, vr_, vt_, use_wind=False)
                m = mass_t * 1e3
                D = aa["q"] * 1.15 * A_ref
                Dr = -D * vr_ / aa["v_air"] if aa["v_air"] > 1e-6 else 0.0
                Dt = -D * aa["v_air_t"] / aa["v_air"] if aa["v_air"] > 1e-6 else 0.0
                dvr = (F * math.sin(pitch) + Dr) / m - b["mu"] / r_ ** 2 + vt_ ** 2 / r_
                dvt = (F * math.cos(pitch) + Dt) / m - vr_ * vt_ / r_
                return [vr_, vt_ / r_ - self.v_rot / R, dvr, dvt, 0.0]

            y = self.rk4(y, deriv)
            s.prop_t = max(0.0, s.prop_t - mdot * self.dt / 1e3)
            t += self.dt
            D = a["q"] * 1.15 * A_ref
            g = (F + D) / (mass_t * 1e3) / G0
            self._last_g = g
            res.max_g, res.max_q = max(res.max_g, g), max(res.max_q, a["q"])
            if self.keep_trace and t >= next_trace:
                res.trace.append((t, a["alt"], (th - th0) * R, vr, v_rel_t, a["q"], s.prop_t, 0,
                                  math.degrees(pitch), throttle))
                next_trace += self.keep_trace
            if a["q"] > 72000:
                res.outcome, res.reason = "rud", f"entry Q {a['q']:.0f} > 72 kPa"; break
            if g > 14.5:
                res.outcome, res.reason = "rud", f"load {g:.1f} g"; break
            if y[0] <= R:
                v_rel_t = y[3] - self.v_rot * y[0] / R
                vs = math.hypot(y[2], v_rel_t)
                dr = (y[1] - th0) * R
                zone = abs(dr) <= 1500 or 20000 <= dr <= 680000
                if vs <= 3.5 and zone:
                    res.outcome, res.reason = "landed", f"v={vs:.2f} m/s at {dr/1e3:.2f} km"
                else:
                    res.outcome = "crash"
                    res.reason = f"touchdown v={vs:.1f} m/s at downrange {dr/1e3:.1f} km" + ("" if zone else " (outside zones)")
                break
        res.t = t
        r, th, vr, vt = y[:4]
        res.final = dict(alt_m=r - R, downrange_m=(th - th0) * R, v_radial_ms=vr,
                         v_rel_tangential_ms=vt - self.v_rot * r / R, stage_fuel_t=s.prop_t, stage_idx=0)
        res.max_lines_per_step = getattr(self.prog, "max_lines", 0)
        res.problems = getattr(self.prog, "problems", [])
        return res

    _last_g = 0.0


# ======================================================================= helpers
def fly_ascent(bp, script, booster_script=None, payload_t=0.0, lat_deg=0.0, elevation_m=0.0,
               azimuth_deg=None, wind_shear_ms=0.0, seed=None, fuel_fraction=1.0, body="earth"):
    v = Vehicle.from_blueprint(bp, payload_t, fuel_fraction)
    prog = Program(script)
    bprog = Program(booster_script) if booster_script else None
    return AscentSim(v, prog, bprog, body=body, lat_deg=lat_deg, elevation_m=elevation_m,
                     azimuth_deg=azimuth_deg, wind_shear_ms=wind_shear_ms, seed=seed).run()


def fly_booster(bp, script, lat_deg=0.0, elevation_m=0.0, fuel_fraction=0.09, seed=None):
    sim, y0 = BoosterSim.standalone(bp, Program(script), fuel_fraction=fuel_fraction, lat_deg=lat_deg,
                                    elevation_m=elevation_m, seed=seed)
    return sim.run_from(y0)


def compare_with_stand(twin_result: Result, stand: dict):
    """Print twin vs metered stand side by side to calibrate the surrogate."""
    keys = ["outcome", "apoapsis_m", "periapsis_m", "stage_fuel_t", "t"]
    flat = {k: stand.get(k, (stand.get("final") or {}).get(k)) for k in keys}
    mine = {"outcome": twin_result.outcome, "t": twin_result.t, **twin_result.final}
    for k in keys:
        print(f"{k:>14}: twin={mine.get(k)!s:<24} stand={flat.get(k)!s}")
