#!/usr/bin/env python3
"""Measurements of the brownout / power-on-reset benches.

    python3 measure.py <bench.spi> <bench.dat>

reads the stimulus schedule from the bench's `.param` lines and the waveforms
that its `wrdata` line wrote, and prints every measurement as JSON.

Every level is a fraction of the instantaneous supply V(vdd). A logic output
crosses when it passes 50 % of V(vdd). All reductions propagate NaN strictly.
"""

from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path

EDGE_S = 10e-9                 # every commanded supply edge in the event bench
VALID_VDD_V = 1.0              # below this supply the outputs are not judged
HOLD_MARGIN_V = 0.02           # pgood is judged low from this far below the measured threshold
DEEP_LEVEL_V = 1.1             # dips to this level or lower are "deep" (pgood timing is judged)
RESET_MAX_S = 6e-6             # latest permitted reset release, used to place the level windows
ASSERT_MAX_S = 2e-6            # latest permitted reset assertion, used to place the level windows
SCALE = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}


def _finite(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _nanmin(*vals: float) -> float:
    if not vals or any(not _finite(v) for v in vals):
        return math.nan
    return min(vals)


def _nanmax(*vals: float) -> float:
    if not vals or any(not _finite(v) for v in vals):
        return math.nan
    return max(vals)


def number(token: str) -> float:
    m = re.fullmatch(r"([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|[tgkmunpf])?[a-z]*", token.strip().lower())
    if not m:
        raise ValueError(f"not a number: {token!r}")
    return float(m.group(1)) * SCALE.get(m.group(2) or "", 1.0)


def bench_params(deck: Path) -> dict[str, float]:
    """The numeric `.param name=value` assignments of a bench."""
    params: dict[str, float] = {}
    for line in deck.read_text().splitlines():
        if line.lower().startswith(".param"):
            for name, value in re.findall(r"(\w+)\s*=\s*([^\s{}]+)", line[6:]):
                try:
                    params[name.lower()] = number(value)
                except ValueError:
                    pass
    return params


def read_data(path: Path) -> dict[str, list[float]]:
    """Columns of an ngspice `wrdata` file written with wr_singlescale and wr_vecnames."""
    lines = path.read_text().split("\n")
    names = [n.lower() for n in lines[0].split()]
    if not names:
        raise ValueError(f"empty wrdata header in {path.name}")
    columns: dict[str, list[float]] = {n: [] for n in names}
    for line in lines[1:]:
        words = line.split()
        if len(words) != len(names):
            continue
        vals = [float(w) for w in words]
        if any(not _finite(v) for v in vals):
            raise ValueError(f"non-finite sample in {path.name}")
        for n, v in zip(names, vals):
            columns[n].append(v)
    time_col = columns.pop(names[0])
    if len(time_col) < 2:
        raise ValueError(f"insufficient samples in {path.name}")
    for k in range(1, len(time_col)):
        if time_col[k] < time_col[k - 1]:
            raise ValueError(f"non-monotonic time axis in {path.name}")
    return {"t": time_col, **columns}


class Wave:
    def __init__(self, data: dict[str, list[float]]):
        self.t = data["t"]
        self.vdd = data["v(vdd)"]
        self.pgood = data["v(pgood)"]
        self.reset = data["v(reset_n)"]
        self.idd = [-i for i in data["i(vdd)"]]          # current the supply delivers
        self.viref = data["v(iref)"]
        self.vref_src = data["v(vref_src)"]
        self.vref = data["v(vref)"]

    def index(self, time: float) -> int:
        lo, hi = 0, len(self.t)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.t[mid] < time:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def span(self, a: float, b: float) -> range:
        return range(self.index(a), max(self.index(a), self.index(b)))

    def fraction(self, signal: list[float], k: int) -> float:
        if not (_finite(signal[k]) and _finite(self.vdd[k])):
            return math.nan
        return signal[k] / max(self.vdd[k], 1e-3)

    def crossing(self, signal: list[float], a: float, b: float, rising: bool) -> float | None:
        """First time in [a, b] at which `signal` passes 50 % of V(vdd) in the given direction,
        ignoring samples with V(vdd) below VALID_VDD_V."""
        idx = self.span(a, b)
        for k in idx:
            if k == 0:
                continue
            if not (_finite(self.vdd[k - 1]) and _finite(self.vdd[k]) and _finite(signal[k - 1]) and _finite(signal[k])):
                return None
            if min(self.vdd[k - 1], self.vdd[k]) < VALID_VDD_V - 0.01:
                continue
            before = signal[k - 1] - 0.5 * self.vdd[k - 1]
            after = signal[k] - 0.5 * self.vdd[k]
            if (before < 0 <= after) if rising else (before >= 0 > after):
                frac = before / (before - after) if before != after else 0.0
                return self.t[k - 1] + frac * (self.t[k] - self.t[k - 1])
        return None

    def vdd_at(self, time: float) -> float:
        """V(vdd) at `time`, interpolated."""
        k = min(max(self.index(time), 1), len(self.t) - 1)
        t0, t1 = self.t[k - 1], self.t[k]
        if not (_finite(t0) and _finite(t1) and _finite(self.vdd[k - 1]) and _finite(self.vdd[k])):
            return math.nan
        frac = 0.0 if t1 == t0 else (time - t0) / (t1 - t0)
        return self.vdd[k - 1] + frac * (self.vdd[k] - self.vdd[k - 1])

    def vdd_time(self, level: float, a: float, b: float, rising: bool) -> float | None:
        """First time in [a, b] at which V(vdd) passes `level` in the given direction."""
        for k in self.span(a, b):
            if k == 0:
                continue
            if not (_finite(self.vdd[k - 1]) and _finite(self.vdd[k])):
                return None
            v0, v1 = self.vdd[k - 1] - level, self.vdd[k] - level
            if (v0 < 0 <= v1) if rising else (v0 > 0 >= v1):
                frac = v0 / (v0 - v1) if v0 != v1 else 0.0
                return self.t[k - 1] + frac * (self.t[k] - self.t[k - 1])
        return None

    def first_high(self, signal: list[float], a: float, b: float) -> float | None:
        """First time in [a, b] at which `signal` is above 50 % of V(vdd): the first valid sample
        if it is already above, otherwise its first upward crossing."""
        for k in self.span(a, b):
            if not (_finite(self.vdd[k]) and _finite(signal[k])):
                return None
            if self.vdd[k] >= VALID_VDD_V - 0.01:
                if signal[k] >= 0.5 * self.vdd[k]:
                    return self.t[k]
                break
        return self.crossing(signal, a, b, rising=True)

    def falls(self, signal: list[float], a: float, b: float) -> int | float:
        """Number of downward 50 % crossings of `signal` in [a, b] (NaN if any sample is non-finite)."""
        for k in self.span(a, b):
            if not (_finite(self.t[k]) and _finite(self.vdd[k]) and _finite(signal[k])):
                return math.nan
        count, t = 0, a
        while (t := self.crossing(signal, t, b, rising=False)) is not None:
            count += 1
            k = self.index(t) + 1          # resume after the sample pair of this crossing
            if k >= len(self.t):
                break
            t = self.t[k]
        return count

    def chatter(self, signal: list[float], a: float, b: float) -> int | float:
        """Downward crossings in [a, b] after `signal` first goes high there (NaN if non-finite)."""
        for k in self.span(a, b):
            if not (_finite(self.t[k]) and _finite(self.vdd[k]) and _finite(signal[k])):
                return math.nan
        t = self.first_high(signal, a, b)
        return 0 if t is None else self.falls(signal, t, b)

    def average(self, values: list[float], a: float, b: float) -> float:
        """Time average of `values` over [a, b] (trapezoidal; NaN-propagating)."""
        idx = list(self.span(a, b))
        if len(idx) < 2:
            return math.nan
        dt = self.t[idx[-1]] - self.t[idx[0]]
        if not (_finite(dt) and dt > 0.0):
            return math.nan
        if any(not (_finite(values[k]) and _finite(self.t[k])) for k in idx):
            return math.nan
        area = sum(0.5 * (values[k] + values[k - 1]) * (self.t[k] - self.t[k - 1]) for k in idx[1:])
        return area / dt

    def extreme(self, fn, a: float, b: float, pick) -> float:
        vals = [fn(k) for k in self.span(a, b)]
        if not vals or any(not _finite(v) for v in vals):
            return math.nan
        return pick(vals)


def common(w: Wave, tstop: float) -> dict:
    """Bias inputs: average vref current over the run; iref pin voltage while V(vdd) >= VALID_VDD_V
    (its distance below vdd, and how far it goes below vss)."""
    k = [j for j in range(len(w.t)) if _finite(w.vdd[j]) and w.vdd[j] >= VALID_VDD_V]
    i_vref = [
        abs(w.vref_src[j] - w.vref[j]) / 10e3 if (_finite(w.vref_src[j]) and _finite(w.vref[j])) else math.nan
        for j in range(len(w.t))
    ]
    all_vdd_finite = all(_finite(v) for v in w.vdd)
    if k and all_vdd_finite:
        iref_headroom = _nanmin(*(w.vdd[j] - w.viref[j] for j in k))
        iref_below = _nanmax(*(-w.viref[j] for j in k))
    else:
        iref_headroom = math.nan
        iref_below = math.nan
    end_t = w.t[-1]
    return {
        "simulation_end_s": end_t,
        "complete": _finite(end_t) and end_t >= tstop * (1 - 1e-9),
        "vref_current_avg_a": w.average(i_vref, w.t[0], w.t[-1]),
        "iref_headroom_min_v": iref_headroom,
        "iref_below_vss_max_v": iref_below,
    }


def ramp(deck: Path, data: Path) -> dict:
    p = bench_params(deck)
    w = Wave(read_data(data))
    t0, tup, thold, tdown = p["t0"], p["tup"], p["thold"], p["tdown"]
    vmid, tmid = p.get("vmid", 0.0), p.get("tmid", 0.0)    # optional pause on the way up
    supply = p["supply"]
    t_top = t0 + tup + tmid
    t_fall, t_end = t_top + thold, t_top + thold + tdown
    out = common(w, p["tstop"])

    # Release: on the rising ramp, the first time (from VDD = VALID_VDD_V on) at which pgood is
    # above 50 % of VDD; if it is already high there, the release threshold reads VALID_VDD_V.
    t_valid_up = w.vdd_time(VALID_VDD_V, t0, t_top, rising=True)
    t_valid_down = w.vdd_time(VALID_VDD_V, t_fall, t_end, rising=False)
    t_rel = None if t_valid_up is None else w.first_high(w.pgood, t_valid_up, t_fall)
    out["release_v"] = None if t_rel is None else w.vdd_at(t_rel)
    t_ast = w.crossing(w.pgood, t_fall, t_end, rising=False)
    out["assert_v"] = None if t_ast is None else w.vdd_at(t_ast)
    out["hysteresis_v"] = (None if not (_finite(out["release_v"]) and _finite(out["assert_v"]))
                           else out["release_v"] - out["assert_v"])

    # Power-on hold: with VDD at least VALID_VDD_V and pgood not yet released (rising ramp), or
    # after assertion plus the permitted reset delay (falling ramp), both outputs stay low.
    out["hold_pgood_fraction_max"] = out["hold_reset_fraction_max"] = None
    if t_rel is not None and t_ast is not None and t_valid_down is not None and _finite(out["release_v"]) and _finite(out["assert_v"]):
        def worst(signal, a, b):
            return w.extreme(lambda k: w.fraction(signal, k), a, b, max) if b > a else 0.0
        # pgood is judged with VDD at least HOLD_MARGIN_V below the threshold it is heading for.
        t_up_end = w.vdd_time(out["release_v"] - HOLD_MARGIN_V, t0, t_top, rising=True) or t_valid_up
        t_down_start = w.vdd_time(out["assert_v"] - HOLD_MARGIN_V, t_fall, t_end, rising=False) or t_valid_down
        out["hold_pgood_fraction_max"] = _nanmax(worst(w.pgood, t_valid_up, t_up_end),
                                                 worst(w.pgood, t_down_start, t_valid_down))
        out["hold_reset_fraction_max"] = _nanmax(worst(w.reset, t_valid_up, t_rel),
                                                 worst(w.reset, t_ast + ASSERT_MAX_S, t_valid_down))

    # Reset release after pgood rises on the ramp.
    t_rst = None if t_rel is None else w.crossing(w.reset, t_valid_up, t_fall, rising=True)
    out["ramp_release_delay_s"] = None if t_rst is None else t_rst - t_rel

    # Once released, neither output may fall again before the supply starts to fall.
    out["chatter"] = {"pgood": 0, "reset_n": 0} if t_valid_up is None else {
        "pgood": w.chatter(w.pgood, t_valid_up, t_fall), "reset_n": w.chatter(w.reset, t_valid_up, t_fall)}

    # Steady levels during the hold.
    a, b = t_top + 7e-6, t_fall
    out["pgood_high_min"] = w.extreme(lambda k: w.fraction(w.pgood, k), a, b, min)
    out["reset_high_min"] = w.extreme(lambda k: w.fraction(w.reset, k), a, b, min)

    out["supply_current_a"] = {
        "ramp_up": w.average(w.idd, t0, t_top),
        "hold": w.average(w.idd, t_top, t_fall),
        "ramp_down": w.average(w.idd, t_fall, t_end),
    }
    if tmid > 0:   # the pause below the release threshold, after 2 us to settle
        t_mid = t0 + tup * vmid / supply
        out["supply_current_a"]["pause"] = w.average(w.idd, t_mid + 2e-6, t_mid + tmid)
    return out


def schedule(p: dict[str, float]) -> list[dict]:
    """Supply events of an event bench: <name>_t start, <name>_v level, <name>_w plateau."""
    events = []
    for name in sorted({k[:-2] for k in p if re.fullmatch(r"[gb]\d+_t", k)}):
        start, level, width = p[f"{name}_t"], p[f"{name}_v"], p[f"{name}_w"]
        events.append({"name": name, "kind": "glitch" if name[0] == "g" else "brownout",
                       "start": start, "level": level, "width": width,
                       "back": start + EDGE_S + width})       # the recovery edge starts here
    return sorted(events, key=lambda e: e["start"])


def events(deck: Path, data: Path) -> dict:
    p = bench_params(deck)
    w = Wave(read_data(data))
    ton, tstop, supply = p["ton"], p["tstop"], p["supply"]
    evs = schedule(p)
    out = common(w, tstop)
    pgood_delays: dict[str, float | None] = {}
    release: dict[str, float | None] = {}
    assertion: dict[str, float | None] = {}
    glitch_min: dict[str, float] = {}
    glitch_plateau_min: dict[str, float] = {}
    high_min: dict[str, float] = {}
    low_max: dict[str, float] = {}
    current: dict[str, float] = {}
    chatter: dict[str, int] = {}

    first = evs[0]["start"] if evs else tstop
    t = w.first_high(w.pgood, ton, first)
    pgood_delays["power_on_rise"] = None if t is None else t - ton
    t = w.first_high(w.reset, ton, first)
    release["power_on"] = None if t is None else t - ton

    # Steady stretches at the full supply, each judged after the permitted delays.
    stretches = [("power_on", ton + EDGE_S, first, RESET_MAX_S)]
    for k, e in enumerate(evs):
        nxt = evs[k + 1]["start"] if k + 1 < len(evs) else tstop
        wait = RESET_MAX_S if e["kind"] == "brownout" else 0.0
        stretches.append((f"after_{e['name']}", e["back"] + EDGE_S, nxt, wait))
        deep = e["level"] <= DEEP_LEVEL_V + 1e-9
        if deep:
            t = w.crossing(w.pgood, e["start"], e["back"] + EDGE_S, rising=False)
            pgood_delays[f"{e['name']}_fall"] = None if t is None else t - e["start"]
            t = w.crossing(w.pgood, e["back"], nxt, rising=True)
            pgood_delays[f"{e['name']}_rise"] = None if t is None else t - e["back"]
        # The dip itself, its edges and the 0.5 us before it.
        current[f"{e['name']}_dip"] = w.average(w.idd, e["start"] - 0.5e-6, e["back"] + EDGE_S + 1e-6)
        if e["kind"] == "glitch":
            glitch_min[e["name"]] = w.extreme(lambda j: w.fraction(w.reset, j), e["start"], nxt, min)
            glitch_plateau_min[e["name"]] = w.extreme(
                lambda j: w.fraction(w.reset, j), e["start"] + EDGE_S, e["back"], min)
        else:
            t = w.crossing(w.reset, e["start"], e["back"] + EDGE_S, rising=False)
            assertion[e["name"]] = None if t is None else t - e["start"]
            t = w.first_high(w.reset, e["back"], nxt)
            release[e["name"]] = None if t is None else t - e["back"]
            a, b = e["start"] + ASSERT_MAX_S, e["back"]
            low_max[e["name"]] = _nanmax(w.extreme(lambda j: w.fraction(w.pgood, j), a, b, max),
                                         w.extreme(lambda j: w.fraction(w.reset, j), a, b, max))
            current[f"{e['name']}_plateau"] = w.average(w.idd, e["start"] + EDGE_S, e["back"])
    for name, a, b, wait in stretches:
        # Once an output is back high after the edge, it may not fall again before the next dip.
        chatter[f"{name}_pgood"] = w.chatter(w.pgood, a, b - 0.5e-6)
        chatter[f"{name}_reset_n"] = w.chatter(w.reset, a, b - 0.5e-6)
        if wait:   # the reset timer runs: its supply current counts too
            current[f"{name}_timer"] = w.average(w.idd, a, a + wait + 1e-6)
        lo = a + wait + 1e-6
        hi = b - 0.5e-6
        high_min[name] = _nanmin(w.extreme(lambda j: w.fraction(w.pgood, j), lo, hi, min),
                                 w.extreme(lambda j: w.fraction(w.reset, j), lo, hi, min))
        current[name] = w.average(w.idd, lo, hi)

    out.update({
        "pgood_delay_s": pgood_delays,
        "reset_release_delay_s": release,
        "reset_assert_delay_s": assertion,
        "glitch_reset_fraction_min": glitch_min,
        "glitch_plateau_reset_fraction_min": glitch_plateau_min,
        "high_fraction_min": high_min,
        "low_fraction_max": low_max,
        "supply_current_a": current,
        "chatter": chatter,
    })
    return out


def measure(deck: Path, data: Path) -> dict:
    kind = "events" if "ton" in bench_params(deck) else "ramp"
    return {"bench": kind, **(events(deck, data) if kind == "events" else ramp(deck, data))}


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    result = measure(Path(sys.argv[1]), Path(sys.argv[2]))
    print(json.dumps(result, indent=1, default=lambda v: None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
