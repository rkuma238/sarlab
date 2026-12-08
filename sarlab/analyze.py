"""Everything the deep dive computes: window statistics, per-entity breakdowns, threshold
findings, and metric-vs-metric correlation with lead/lag. Pure stdlib arithmetic — every
number here is reproducible from the sar columns it names."""
import math

from .parse import META

# metric -> (warning, critical). Ratios (load) are scaled by CPU count before comparison.
TH = {"busy": (75, 90), "iowait": (10, 20), "steal": (5, 10), "memused_pct": (80, 90),
      "swpused_pct": (20, 50), "disk_util": (75, 90), "await": (20, 50), "pswpin": (1, 100),
      "majflt": (10, 100), "blocked": (1, 5), "commit_pct": (100, 150),
      "fsused_pct": (85, 95), "Iused_pct": (85, 95), "retrans": (0.5, 5), "tcp_tw": (10000, 28000)}

KPIS = ["busy", "iowait", "ld1", "memused_pct", "swpused_pct", "disk_util"]


def state(v, key, ncpu=1):
    if v is None or key not in TH:
        return "none"
    w, c = TH[key]
    return "critical" if v >= c else "warning" if v >= w else "good"


def load_state(ld, ncpu):
    if ld is None:
        return "none"
    r = ld / max(ncpu, 1)
    return "critical" if r >= 2 else "warning" if r >= 1 else "good"


def clean(xs):
    return [x for x in xs if x is not None]


def pct(xs, q):
    v = sorted(clean(xs))
    if not v:
        return None
    k = (len(v) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] if lo == hi else v[lo] + (v[hi] - v[lo]) * (k - lo)


def stats(xs, times):
    v = clean(xs)
    if not v:
        return None
    mx = max(v)
    i = next(i for i, x in enumerate(xs) if x == mx)
    return {"min": min(v), "avg": sum(v) / len(v), "p95": pct(xs, .95), "max": mx,
            "max_at": times[i] if i < len(times) else "", "max_i": i, "n": len(v)}


def slice_window(data, i0, i1):
    """Clamp a requested index range and return the sliced scalar series plus its clock times."""
    n = data["meta"]["samples"]
    i0 = max(0, min(i0, n - 1)) if n else 0
    i1 = max(i0, min(i1, n - 1)) if n else 0
    S = data["series"]
    out = {k: v[i0:i1 + 1] for k, v in S.items()}
    return i0, i1, out


def window(data, i0, i1):
    i0, i1, W = slice_window(data, i0, i1)
    t = W["t"]
    ncpu = data["meta"]["ncpu"]
    rows = []
    for k in META:
        if k not in W:
            continue
        st = stats(W[k], t)
        if not st:
            continue
        label, unit, dp, worse = META[k]
        sv = load_state(st["max"], ncpu) if k.startswith("ld") else state(st["max"], k, ncpu)
        rows.append({"key": k, "label": label, "unit": unit, "dp": dp, "state": sv, **st})
    kpis = []
    for k in KPIS:
        st = stats(W.get(k, []), t)
        label, unit, dp, _ = META[k]
        sv = load_state(st["max"], ncpu) if st and k.startswith("ld") else (state(st["max"], k, ncpu) if st else "none")
        sub = f"{round(st['avg'], dp)}{unit} avg" if st else "no data"
        if k == "ld1" and st:
            sub = f"{round(st['max'] / max(ncpu, 1), 2)}× {ncpu} CPUs"
        kpis.append({"key": k, "label": label, "unit": unit, "dp": dp, "state": sv,
                     "value": st["max"] if st else None, "sub": sub,
                     "at": st["max_at"] if st else "", "i": st["max_i"] if st else 0})
    return {"i0": i0, "i1": i1, "from": t[0] if t else "", "to": t[-1] if t else "",
            "samples": len(t), "kpis": kpis, "rows": rows, "findings": findings(data, i0, i1)}


def findings(data, i0, i1):
    """Threshold crossings in plain language, each carrying the index to jump to."""
    i0, i1, W = slice_window(data, i0, i1)
    t, ncpu, out = W["t"], data["meta"]["ncpu"], []

    def add(key, text, sv, i):
        out.append({"state": sv, "text": text, "i": i0 + i, "at": t[i] if i < len(t) else "", "key": key})

    for k, phrase in (("busy", "CPU busy"), ("iowait", "I/O wait"), ("memused_pct", "Memory used"),
                      ("swpused_pct", "Swap used"), ("disk_util", "Disk utilisation"), ("steal", "Steal time")):
        st = stats(W.get(k, []), t)
        if not st:
            continue
        sv = state(st["max"], k, ncpu)
        if sv in ("warning", "critical"):
            add(k, f"{phrase} peaked at {st['max']:.1f}% at {st['max_at']} "
                   f"(average {st['avg']:.1f}% across the window).", sv, st["max_i"])

    st = stats(W.get("ld1", []), t)
    if st:
        sv = load_state(st["max"], ncpu)
        if sv in ("warning", "critical"):
            add("ld1", f"Run queue peaked at {st['max']:.2f} against {ncpu} CPUs at {st['max_at']} — "
                       f"{st['max'] / max(ncpu, 1):.2f}× saturation.", sv, st["max_i"])

    st = stats(W.get("pswpin", []), t)
    if st and st["max"] > 0:
        add("pswpin", f"Swap-in reached {st['max']:.0f} pages/s at {st['max_at']}. Reading back from swap blocks "
                      f"the faulting process, unlike swap-out which is lazy.",
            "critical" if st["max"] >= 100 else "warning", st["max_i"])

    st = stats(W.get("majflt", []), t)
    if st and st["max"] > 0:
        add("majflt", f"Major faults peaked at {st['max']:.0f}/s at {st['max_at']} — each one is a page served "
                      f"from disk rather than memory.",
            "critical" if st["max"] >= 100 else "warning", st["max_i"])

    st = stats(W.get("await", []), t)
    if st and st["max"] >= TH["await"][0]:
        add("await", f"Worst device service time hit {st['max']:.1f} ms at {st['max_at']}, queueing included.",
            "critical" if st["max"] >= TH["await"][1] else "warning", st["max_i"])

    st = stats(W.get("blocked", []), t)
    if st and st["max"] >= 1:
        add("blocked", f"Up to {st['max']:.0f} task(s) sat in uninterruptible sleep at {st['max_at']} — "
                       f"blocked in the kernel, and still counted in the load average.",
            "critical" if st["max"] >= TH["blocked"][1] else "warning", st["max_i"])

    order = {"critical": 0, "serious": 1, "warning": 2, "good": 3}
    out.sort(key=lambda f: order.get(f["state"], 9))
    if not out:
        out = [{"state": "good", "text": "No threshold was crossed anywhere in this window.", "i": i0, "at": "", "key": ""}]
    return out


def breakdown(data, kind, i0, i1):
    """Rank the constituents behind an aggregate panel: per-CPU, per-device or per-interface."""
    i0, i1, _ = slice_window(data, i0, i1)
    spec = {"cpus": ("cpus", "busy", [("busy", "%busy", "%", 1), ("user", "%user", "%", 1),
                                      ("system", "%system", "%", 1), ("iowait", "%iowait", "%", 1),
                                      ("steal", "%steal", "%", 1)]),
            "disks": ("disks", "util", [("util", "%util", "%", 1), ("tps", "tps", "", 1),
                                        ("rkB", "rkB/s", "kB/s", 0), ("wkB", "wkB/s", "kB/s", 0),
                                        ("await", "await", "ms", 2), ("aqu", "aqu-sz", "", 2)]),
            "ifaces": ("ifaces", "rxkB", [("rxkB", "rxkB/s", "kB/s", 1), ("txkB", "txkB/s", "kB/s", 1),
                                          ("rxpck", "rxpck/s", "/s", 0), ("txpck", "txpck/s", "/s", 0),
                                          ("ifutil", "%ifutil", "%", 1)])}
    if kind not in spec:
        return {"error": "unknown breakdown"}
    bucket, sort_key, fields = spec[kind]
    times = data["series"]["t"][i0:i1 + 1]
    rows = []
    for name, d in data[bucket].items():
        row = {"name": name, "spark": [x for x in d.get(sort_key, [])[i0:i1 + 1]]}
        for key, label, unit, dp in fields:
            st = stats(d.get(key, [])[i0:i1 + 1], times)
            row[key] = {"avg": st["avg"], "max": st["max"], "max_at": st["max_at"]} if st else None
        rows.append(row)
    rows.sort(key=lambda r: (r.get(sort_key) or {}).get("max") or -1, reverse=True)
    return {"kind": kind, "sort": sort_key, "from": times[0] if times else "", "to": times[-1] if times else "",
            "fields": [{"key": k, "label": l, "unit": u, "dp": d} for k, l, u, d in fields], "rows": rows}


def correlate(data, xk, yk, i0, i1, max_lag=6):
    """Pearson r between two sar columns over the window, plus the lag that maximises it.
    A positive best-lag means x leads y by that many samples."""
    i0, i1, W = slice_window(data, i0, i1)
    x, y, t = W.get(xk), W.get(yk), W["t"]
    if not x or not y:
        return {"error": "unknown metric"}
    pts = [{"x": a, "y": b, "t": t[i]} for i, (a, b) in enumerate(zip(x, y)) if a is not None and b is not None]
    r = _pearson([p["x"] for p in pts], [p["y"] for p in pts])
    lags = []
    for L in range(-max_lag, max_lag + 1):
        a, b = (x[L:], y[:len(y) - L]) if L > 0 else (x[:len(x) + L], y[-L:]) if L < 0 else (x, y)
        pair = [(u, v) for u, v in zip(a, b) if u is not None and v is not None]
        rr = _pearson([p[0] for p in pair], [p[1] for p in pair]) if len(pair) > 3 else None
        lags.append({"lag": L, "r": rr})
    best = max((l for l in lags if l["r"] is not None), key=lambda l: abs(l["r"]), default=None)
    xm, ym = META.get(xk, (xk, "", 1, True)), META.get(yk, (yk, "", 1, True))
    return {"x": {"key": xk, "label": xm[0], "unit": xm[1], "dp": xm[2]},
            "y": {"key": yk, "label": ym[0], "unit": ym[1], "dp": ym[2]},
            "r": r, "n": len(pts), "points": pts, "lags": lags, "best": best,
            "from": t[0] if t else "", "to": t[-1] if t else "",
            "reading": _reading(r, best, xm[0], ym[0])}


def _pearson(a, b):
    n = len(a)
    if n < 3:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    sa = math.sqrt(sum((v - ma) ** 2 for v in a))
    sb = math.sqrt(sum((v - mb) ** 2 for v in b))
    if sa == 0 or sb == 0:
        return None
    return sum((u - ma) * (v - mb) for u, v in zip(a, b)) / (sa * sb)


def _reading(r, best, xl, yl):
    if r is None:
        return "Not enough variation in this window to correlate — one of the two columns is flat."
    s = abs(r)
    grade = "moves almost exactly with" if s >= .9 else "tracks" if s >= .7 else \
        "loosely follows" if s >= .4 else "barely relates to"
    sign = "" if r >= 0 else " inversely"
    out = f"{xl} {grade}{sign} {yl} (r = {r:+.2f}) over this window."
    if best and best["lag"] and abs(best["r"]) > s + .05:
        lead, lag = (xl, yl) if best["lag"] > 0 else (yl, xl)
        out += (f" The fit improves to r = {best['r']:+.2f} when shifted {abs(best['lag'])} sample(s), "
                f"which puts {lead} ahead of {lag} — suggestive of cause, not proof of it.")
    return out


# ---------------------------------------------------------------- heat map

from bisect import bisect_left, bisect_right                      # noqa: E402
from .parse import EVENTS, EVENT_LABEL                            # noqa: E402

COMPONENT = {
    "cpu": ["busy", "user", "system", "iowait", "steal", "idle", "ld1", "ld5", "ld15",
            "runq", "plist", "blocked", "proc", "cswch"],
    "memory": ["memused_pct", "commit_pct", "swpused_pct", "cached", "dirty"],
    "paging": ["pgpgin", "pgpgout", "fault", "majflt", "pgscank", "pgsteal", "pswpin", "pswpout"],
    "io": ["tps", "bread", "bwrtn", "disk_util", "await"],
    "network": ["rxkB", "txkB"],
    "kernel": ["dentunusd", "file_nr", "inode_nr", "mhz"],
    "storage": ["fsused_pct", "Iused_pct"],
    "sockets": ["totsck", "tcpsck", "udpsck", "tcp_tw", "retrans", "estres", "atmptf",
                "tcp_active", "tcp_passive"],
}
COMP_OF = {m: c for c, ms in COMPONENT.items() for m in ms}
# one row per entity, on the metric that best represents it
ENTITY_ROW = {"cpus": ("busy", "%busy", "%", 1, "cpu"), "disks": ("util", "%util", "%", 1, "io"),
              "ifaces": ("rxkB", "rxkB/s", "kB/s", 1, "network"),
              "fs": ("fsused_pct", "%fsused", "%", 1, "storage")}
TARGET_COLS = 240                     # cells per row before bucketing kicks in


def _baseline(vals):
    """Sorted non-null history for a row — the distribution percentiles are read against."""
    return sorted(v for v in vals if v is not None)


def _pctrank(base, v):
    """Percentile rank of v within its own history, 0-100. Mid-rank, so a value sitting on a pile of
    identical readings lands in the middle of that pile rather than the top of it."""
    if v is None or not base:
        return None
    lo, hi = bisect_left(base, v), bisect_right(base, v)
    return (lo + hi) / 2 / len(base) * 100


def _rows(data):
    """Every heat-map row: the scalar metrics, then one row per CPU, device and interface."""
    out = []
    for k, (label, unit, dp, _) in META.items():
        if k in data["series"]:
            out.append({"key": k, "label": label, "unit": unit, "dp": dp,
                        "comp": COMP_OF.get(k, "other"), "kind": "metric",
                        "entity": None, "vals": data["series"][k]})
    for bucket, (metric, lab, unit, dp, comp) in ENTITY_ROW.items():
        for name in sorted(data.get(bucket, {})):
            vals = data[bucket][name].get(metric)
            if not vals:
                continue
            out.append({"key": f"{bucket}:{name}:{metric}", "label": f"{name} {lab}", "unit": unit,
                        "dp": dp, "comp": comp, "kind": bucket[:-1], "entity": name, "vals": vals})
    return out


def _abnormal(row, base, ncpu):
    """The line a row has to cross to count as abnormal: its real threshold where sar has one,
    otherwise the 95th percentile of its own history."""
    k = row["key"]
    if k in TH:
        return TH[k][0], "threshold"
    if k.startswith("disks:") and row["label"].endswith("%util"):
        return TH["disk_util"][0], "threshold"
    if k.startswith("cpus:"):
        return TH["busy"][0], "threshold"
    if k in ("ld1", "ld5", "ld15"):
        return float(ncpu), "threshold"
    if not base:
        return None, "none"
    return base[min(len(base) - 1, int(len(base) * .95))], "p95"


def heat(data, i0, i1, mode="pct", cols=TARGET_COLS, comps=None, entity=None):
    """Rows ranked hottest-first, every one on the same 0-100 scale so they can share a column."""
    i0, i1, _ = slice_window(data, i0, i1)
    t, dates = data["series"]["t"], data["series"].get("date", [])
    ncpu = data["meta"]["ncpu"]
    width = i1 - i0 + 1
    step = max(1, -(-width // cols))                      # ceil: how many samples per cell

    labels, spans = [], []
    for a in range(i0, i1 + 1, step):
        b = min(a + step - 1, i1)
        spans.append((a, b))
        labels.append({"t": t[a], "date": dates[a] if a < len(dates) else "",
                       "i0": a, "i1": b})

    out = []
    for row in _rows(data):
        if comps and row["comp"] not in comps:
            continue
        if entity and row["entity"] != entity:
            continue
        vals = row["vals"]
        base = _baseline(vals)                            # baseline is ALL days, not just the window
        if not base:
            continue
        line, line_kind = _abnormal(row, base, ncpu)
        cells, raw = [], []
        for a, b in spans:
            seg = [v for v in vals[a:b + 1] if v is not None]
            peak = max(seg) if seg else None
            raw.append(peak)
            if peak is None:
                cells.append(None)
            elif mode == "th" and row["key"] in TH:
                cells.append(min(200.0, peak / TH[row["key"]][1] * 100))
            else:
                cells.append(_pctrank(base, peak))
        win = [v for v in vals[i0:i1 + 1] if v is not None]
        if not win:
            continue
        med = sorted(win)[len(win) // 2]
        first_i = next((i for i in range(i0, i1 + 1)
                        if vals[i] is not None and line is not None and vals[i] >= line), None)
        above = (sum(1 for v in win if line is not None and v >= line) / len(win) * 100) if line else None
        pk = max(win)
        out.append({"key": row["key"], "label": row["label"], "comp": row["comp"], "kind": row["kind"],
                    "entity": row["entity"], "unit": row["unit"], "dp": row["dp"],
                    "cells": [None if c is None else round(c, 1) for c in cells],
                    "raw": [None if v is None else round(v, row["dp"]) for v in raw],
                    "peak": pk, "peak_pct": round(_pctrank(base, pk) or 0, 1),
                    "avg": sum(win) / len(win), "above_pct": None if above is None else round(above, 1),
                    "burst": round(pk / med, 2) if med else None,
                    "line": line, "line_kind": line_kind,
                    "first_i": first_i, "first_at": t[first_i] if first_i is not None else None,
                    "first_date": dates[first_i] if first_i is not None and first_i < len(dates) else None,
                    "state": "critical" if above and above >= 20 else "warning" if above else "good"})

    # Rank by time spent abnormal, not by percentile: when the window IS the whole history every row
    # peaks at the 100th percentile of itself, and the ordering collapses. Percentile breaks ties.
    out.sort(key=lambda r: (-(r["above_pct"] or 0), -(r["peak_pct"] or 0), -(r["burst"] or 0)))
    comp_heat = {}
    for r in out:
        comp_heat.setdefault(r["comp"], []).append(r["above_pct"] if r["above_pct"] is not None
                                                   else (r["peak_pct"] or 0) / 10)
    comps_out = sorted(({"name": c, "heat": round(max(v), 1), "rows": len(v)}
                        for c, v in comp_heat.items()), key=lambda c: -c["heat"])
    return {"mode": mode, "step": step, "cols": labels, "rows": out, "components": comps_out,
            "from": t[i0], "to": t[i1], "window": [i0, i1],
            "dates": [dates[i0] if i0 < len(dates) else "", dates[i1] if i1 < len(dates) else ""]}


def chain(data, i0, i1, limit=8):
    """Rows that went abnormal inside the window, earliest first — the causal-chain hint."""
    h = heat(data, i0, i1)
    rows = [r for r in h["rows"] if r["first_i"] is not None]
    rows.sort(key=lambda r: r["first_i"])
    return [{"label": r["label"], "comp": r["comp"], "at": r["first_at"], "date": r["first_date"],
             "i": r["first_i"], "peak": round(r["peak"], r["dp"]), "unit": r["unit"],
             "line": round(r["line"], r["dp"]) if r["line"] is not None else None,
             "line_kind": r["line_kind"], "state": r["state"]} for r in rows[:limit]]


def events(coll, i0=0, i1=10**9, cols=TARGET_COLS):
    """Drop/error counters for every host, on the shared hour-of-day axis."""
    allrows, labels, total, iv, res, note = [], [], 0, 600, 3, ""
    for hname, data in _each_host(coll):
        r = _events_one(data, 0, data["meta"]["samples"] - 1, cols)
        for row in r["rows"]:
            row["host"] = hname
            row["label"] = f"{hname} {row['label']}"
        allrows += r["rows"]
        labels = r["cols"] if len(r["cols"]) > len(labels) else labels
        total += r["total"]
        iv, res, note = r["interval"], r["resolution"], r["note"]
    allrows.sort(key=lambda r: -r["total"])
    return {"cols": labels, "rows": allrows, "total": total, "interval": iv,
            "resolution": res, "note": note}


def _events_one(data, i0, i1, cols=TARGET_COLS):
    """The counters that do not belong on a value scale: drops, errors, collisions.

    sar reports these as per-second rates, so a burst smaller than one count per 1/0.005 seconds is
    printed as 0.00 and is simply not in the data. Counts here are rate x interval, and anything below
    that resolution is reported as invisible rather than as zero."""
    i0, i1, _ = slice_window(data, i0, i1)
    t, dates = data["series"]["t"], data["series"].get("date", [])
    iv = data["meta"].get("interval") or 600
    width = i1 - i0 + 1
    step = max(1, -(-width // cols))
    spans = [(a, min(a + step - 1, i1)) for a in range(i0, i1 + 1, step)]
    labels = [{"t": t[a], "date": dates[a] if a < len(dates) else "", "i0": a, "i1": b} for a, b in spans]

    rows, total = [], 0
    for iface, ser in sorted(data.get("edev", {}).items()):
        for key, _ in EVENTS:
            vals = ser.get(key) or []
            win = [v for v in vals[i0:i1 + 1] if v is not None]
            if not win or max(win) <= 0:
                continue
            counts = []
            for a, b in spans:
                seg = [v for v in vals[a:b + 1] if v is not None]
                counts.append(round(sum(seg) * iv) if seg else None)
            hits = [i for i in range(i0, i1 + 1) if (vals[i] or 0) > 0]
            tot = round(sum(win) * iv)
            total += tot
            rows.append({"iface": iface, "key": key, "label": f"{iface} {EVENT_LABEL.get(key, key)}",
                         "counts": counts, "total": tot, "samples_hit": len(hits),
                         "first_at": t[hits[0]] if hits else None,
                         "first_date": dates[hits[0]] if hits and hits[0] < len(dates) else None,
                         "last_at": t[hits[-1]] if hits else None,
                         "peak_rate": max(win), "peak_count": round(max(win) * iv)})
    rows.sort(key=lambda r: -r["total"])
    return {"cols": labels, "rows": rows, "total": total, "interval": iv,
            "resolution": round(0.005 * iv),
            "note": f"sar prints these rates to 2 dp, so at a {iv}s interval any burst smaller than "
                    f"{round(0.005 * iv)} packets is indistinguishable from zero and is not in the capture."}


# ---------------------------------------------------------------- instance rows
# A row's identity is host + entity + day, the way a Smart Money line is one stock on one day.
# Every day is laid on a common time-of-day axis, so 14 days overlay instead of stretching end to end.

def _instance_source(data, metric):
    """metric is either a scalar column ('iowait') or bucket:field ('cpus:busy') meaning one row
    per entity. Returns [(entity_name_or_None, values)]."""
    if ":" in metric:
        bucket, field = metric.split(":", 1)
        return [(name, ser.get(field) or []) for name, ser in sorted(data.get(bucket, {}).items())], field
    return [(None, data["series"].get(metric) or [])], metric


def _each_host(coll):
    """Accept either a single parsed capture or a multi-host collection, uniformly."""
    if "hosts" in coll and isinstance(coll.get("hosts"), dict):
        return list(coll["hosts"].items())
    return [(coll["meta"]["nodename"], coll)]


def instances(coll, metric="cpus:busy", mode="pct", dates=None, entities=None, hosts=None):
    rows, cols, line, line_kind, label, unit, dp = [], [], None, "none", metric, "", 1
    ents, hostnames, baseline_n = set(), [], 0
    for hname, data in _each_host(coll):
        if hosts and hname not in hosts:
            continue
        hostnames.append(hname)
        r = _instances_one(data, metric, mode, dates, entities)
        if not r:
            continue
        rows += r["rows"]
        cols = r["cols"] if len(r["cols"]) > len(cols) else cols
        label, unit, dp = r["label"], r["unit"], r["dp"]
        baseline_n += r["baseline_n"]
        ents |= set(r["entities"])
        # the abnormal line is per host (it can depend on CPU count); keep the strictest
        if r["line"] is not None and (line is None or r["line"] < line):
            line, line_kind = r["line"], r["line_kind"]
    rows.sort(key=lambda r: (-(r["above_pct"] or 0), -(r["peak_pct"] or 0)))
    return {"metric": metric, "label": label, "unit": unit, "dp": dp, "mode": mode,
            "native_pct": unit == "%", "cols": cols, "rows": rows,
            "line": line, "line_kind": line_kind, "hosts": sorted(hostnames),
            "entities": sorted(ents, key=lambda x: (len(str(x)), str(x))),
            "dates": sorted({r["date"] for r in rows}), "baseline_n": baseline_n}


def _instances_one(data, metric="cpus:busy", mode="pct", dates=None, entities=None):
    m = data["meta"]
    src, field = _instance_source(data, metric)
    label, unit, dp, _ = META.get(field if ":" not in metric else
                                  {"busy": "busy", "util": "disk_util", "rxkB": "rxkB",
                                   "txkB": "txkB", "await": "await"}.get(field, field),
                                  (field, "", 1, True))
    days = m.get("days") or [{"date": m.get("dates", [""])[0], "i0": 0, "i1": m["samples"] - 1}]
    slots = max(d["i1"] - d["i0"] + 1 for d in days)
    t0 = data["series"]["t"]
    cols = [t0[days[0]["i0"] + i] if days[0]["i0"] + i <= days[0]["i1"] else ""
            for i in range(slots)]

    base = sorted(v for _, vals in src for v in vals if v is not None)
    line, line_kind = None, "none"
    probe = {"key": field if ":" not in metric else
             ("disk_util" if field == "util" else "busy" if field == "busy" else field), "label": label}
    line, line_kind = _abnormal(probe, base, m["ncpu"])

    rows = []
    for name, vals in src:
        if entities and name not in entities:
            continue
        for d in days:
            if dates and d["date"] not in dates:
                continue
            seg = vals[d["i0"]:d["i1"] + 1]
            seg = seg + [None] * (slots - len(seg))
            win = [v for v in seg if v is not None]
            if not win:
                continue
            pk = max(win)
            pi = seg.index(pk)
            above = (sum(1 for v in win if line is not None and v >= line) / len(win) * 100) if line else None
            med = sorted(win)[len(win) // 2]
            rows.append({
                "host": m["nodename"], "entity": name, "date": d["date"],
                "weekday": _weekday(d["date"]),
                "id": f"{m['nodename']}·{name or label}·{d['date']}",
                "label": (f"{name} " if name else "") + d["date"],
                "ncpu": m["ncpu"],
                "cells": [None if v is None else round(_pctrank(base, v), 1) if mode == "pct"
                          else round(min(200.0, v / line * 100), 1) if line else None for v in seg],
                "raw": [None if v is None else round(v, dp) for v in seg],
                # No percent track for uncapped metrics. A percentage needs a known denominator;
                # majflt/s, tps and await have none, and a percentile rank is a RANK, not a percent
                # of anything. Those metrics stay in their own units, on their own graph.
                "native_pct": unit == "%",
                "peak": round(pk, dp), "peak_at": cols[pi] if pi < len(cols) else "",
                "peak_pct": round(_pctrank(base, pk) or 0, 1),
                "avg": round(sum(win) / len(win), dp), "burst": round(pk / med, 2) if med else None,
                "above_pct": None if above is None else round(above, 1),
                "i0": d["i0"], "i1": d["i1"],
                "state": "critical" if above and above >= 20 else "warning" if above else "good"})
    rows.sort(key=lambda r: (-(r["above_pct"] or 0), -(r["peak_pct"] or 0)))
    return {"metric": metric, "field": field, "label": label, "unit": unit, "dp": dp, "mode": mode,
            "native_pct": unit == "%", "cols": cols, "rows": rows, "line": line, "line_kind": line_kind,
            "hosts": [m["nodename"]], "entities": [n for n, _ in src if n],
            "dates": [d["date"] for d in days],
            "baseline_n": len(base)}


def _weekday(iso):
    try:
        import datetime
        return datetime.date.fromisoformat(iso).strftime("%a")
    except Exception:
        return ""


METRIC_CHOICES = [
    ("cpus:busy", "CPU busy, per CPU", "cpu"), ("busy", "CPU busy, all", "cpu"),
    ("iowait", "I/O wait", "cpu"), ("ld1", "Load average 1m", "cpu"), ("blocked", "Blocked tasks", "cpu"),
    ("memused_pct", "Memory used", "memory"), ("swpused_pct", "Swap used", "memory"),
    ("commit_pct", "Commit", "memory"),
    ("majflt", "Major faults", "paging"), ("pswpin", "Swap-in", "paging"), ("pgscank", "Page scans", "paging"),
    ("disks:util", "Device utilisation, per device", "io"), ("disks:await", "Service time, per device", "io"),
    ("tps", "Transfers", "io"), ("bread", "Blocks read", "io"),
    ("ifaces:rxkB", "Receive, per interface", "network"), ("ifaces:txkB", "Transmit, per interface", "network"),
]


# ---------------------------------------------------------------- unit families
# One graph per unit. A percentage, a millisecond and a packet count share an x axis (hour of day)
# but never a y axis - forcing them onto one scale is what made the earlier version dishonest.

FAMILIES = [
    # Only metrics with a REAL denominator belong here. Each is a share of a capacity sar knows:
    {"id": "percent", "label": "Utilisation — share of a known capacity", "unit": "%", "ymax": 100,
     "metrics": ["busy", "iowait", "memused_pct", "swpused_pct", "disk_util"],
     "denominators": {"busy": "total CPU time", "iowait": "total CPU time",
                      "memused_pct": "installed RAM", "swpused_pct": "configured swap",
                      "disk_util": "device busy time"},
     "why": "The only graph with a fixed 0-100 axis, because every line here is a share of something "
            "sar actually knows the size of: CPU time, installed RAM, configured swap, device busy time. "
            "Nothing without a real denominator is allowed on this axis."},
    {"id": "latency", "label": "Latency", "unit": "ms", "ymax": None,
     "metrics": ["await"],
     "why": "Milliseconds. There is no maximum service time, so there is no percentage to compute - "
            "its own axis, scaled to the data."},
    {"id": "rate", "label": "Fault & I/O rates", "unit": "/s", "ymax": None,
     "metrics": ["majflt", "pswpin", "pswpout", "tps", "pgscank"],
     "why": "Events per second, with no ceiling anywhere. Converting these to a percentage would mean "
            "inventing a capacity that does not exist."},
    {"id": "throughput", "label": "Throughput — disk and network together", "unit": "kB/s", "ymax": None,
     "metrics": ["bread", "bwrtn", "rxkB", "txkB"],
     # sar reports block I/O in 512-byte sectors and network in kB. They only belong on one axis
     # after the sectors are halved into kB - otherwise disk reads look twice their true size.
     "convert": {"bread": (0.5, "disk read kB/s"), "bwrtn": (0.5, "disk write kB/s"),
                 "rxkB": (1.0, "net rx kB/s"), "txkB": (1.0, "net tx kB/s")},
     "why": "Disk and network on one axis, in kB/s. sar reports block I/O in 512-byte sectors, "
            "so bread/bwrtn are halved into kB here - otherwise disk would read twice its real size."},
    {"id": "cpu_irq", "label": "Interrupt time", "unit": "%", "ymax": None,
     "metrics": ["irq", "soft"],
     "why": "%irq and %soft are CPU time inside interrupt handlers. On a network-heavy box this is "
            "where the cost of packets actually lands, and it is invisible in %user and %system."},
    {"id": "cpu_each", "label": "Per-CPU utilisation — is the load balanced?", "unit": "%", "ymax": 100,
     "metrics": ["cpus:busy"],
     "why": "One colour per CPU, 14 days each. A single colour riding above the rest means work is "
            "pinned to one core and the other seven are idle — a different problem from being out of CPU."},
    {"id": "disk_each", "label": "Per-device utilisation — which disk?", "unit": "%", "ymax": 100,
     "metrics": ["disks:util"],
     "why": "Aggregate I/O hides the device that is actually saturated. A share of device busy time, "
            "so a real 0-100 axis applies."},
    {"id": "memory_kb", "label": "Memory composition", "unit": "kB", "ymax": None,
     "metrics": ["cached", "dirty"],
     "why": "Absolute kilobytes, not a share. Page cache collapsing while anonymous memory grows is "
            "the signature of a leak squeezing the cache out."},
    {"id": "ctx", "label": "Context switching & process churn", "unit": "/s", "ymax": None,
     "metrics": ["cswch", "proc"],
     "why": "Two or three orders of magnitude above the fault rates, so it needs its own axis or it "
            "would flatten everything else into the baseline."},
    {"id": "ktables", "label": "Kernel tables", "unit": "count", "ymax": None,
     "metrics": ["file_nr", "inode_nr", "dentunusd"],
     "why": "Open files, inodes and unused dentries. Monotonic growth here outlives any single day "
            "and is often the clearest fingerprint of something never releasing resources."},
    {"id": "storage", "label": "Filesystem space & inodes — share of a known capacity", "unit": "%",
     "ymax": 100, "metrics": ["fs:fsused_pct", "fs:Iused_pct"],
     "why": "The other way a host dies. %util says how busy a device is; this says how full it is. "
            "Inodes exhaust independently of blocks - a filesystem with free space and no inodes is "
            "just as full. Both are a share of a real capacity, so the fixed axis applies."},
    {"id": "reclaim", "label": "Page reclaim efficiency", "unit": "%", "ymax": 100,
     "metrics": ["vmeff"],
     "why": "%vmeff is pages freed as a share of pages scanned. High means reclaim is cheap; a "
            "collapse means the kernel is scanning hard and getting little back - the moment before "
            "swap starts hurting."},
    {"id": "tcp", "label": "TCP health", "unit": "/s", "ymax": None,
     "metrics": ["retrans", "estres", "atmptf", "tcp_active", "tcp_passive"],
     "why": "retrans/s is the single best signal that a network is genuinely unwell - it survives "
            "where throughput graphs look fine. estres/s counts connections reset after being "
            "established; atmptf/s counts ones that never got there."},
    {"id": "sockets", "label": "Sockets", "unit": "count", "ymax": None,
     "metrics": ["totsck", "tcpsck", "udpsck", "tcp_tw"],
     "why": "tcp-tw is TIME_WAIT. A pile-up there exhausts ephemeral ports and starts refusing "
            "connections while every utilisation graph still reads normal."},
    {"id": "clock", "label": "CPU clock", "unit": "MHz", "ymax": None,
     "metrics": ["mhz"],
     "why": "Thermal or power throttling. The one failure where %busy stays flat and everything "
            "still gets slower - the cores are as busy as ever, just running fewer cycles."},
    {"id": "queue", "label": "Run queue", "unit": "", "ymax": None,
     "metrics": ["ld1", "runq", "blocked"],
     "why": "Task counts. Load can exceed the CPU count without limit, so it is a ratio, not a share - "
            "the dashed line marks the CPU count rather than a 100% mark."},
]


def panels(data, family=None):
    """Every family as its own graph: one line per metric per day, overlaid on hour of day."""
    out = []
    for fam in FAMILIES:
        if family and fam["id"] != family:
            continue
        lines, ymax = [], 0
        conv = fam.get("convert", {})
        for k in fam["metrics"]:
            if not _present(data, k):
                continue
            r = instances(data, k)
            factor, label = conv.get(k, (1.0, r["label"]))
            for row in r["rows"]:
                vals = row["raw"] if factor == 1.0 else [None if v is None else round(v * factor, 2)
                                                         for v in row["raw"]]
                pk = row["peak"] if factor == 1.0 else (None if row["peak"] is None
                                                        else round(row["peak"] * factor, 2))
                ymax = max(ymax, pk or 0)
                ent = row["entity"]
                lines.append({"id": f"{row['host']}·{k}·{ent or ''}·{row['date']}",
                              "metric": f"{k}:{ent}" if ent else k,
                              "label": f"{ent} {label}" if ent else label,
                              "host": row["host"], "entity": row["entity"], "date": row["date"],
                              "weekday": row["weekday"], "v": vals, "peak": pk,
                              "peak_at": row["peak_at"], "avg": row["avg"],
                              "above_pct": row["above_pct"], "state": row["state"]})
        if not lines:
            continue
        lines.sort(key=lambda l: -(l["peak"] or 0))
        out.append({**fam, "ymax": fam["ymax"] or (ymax * 1.08 if ymax else 1),
                    "metrics_present": sorted({l["metric"] for l in lines}),
                    "dates": sorted({l["date"] for l in lines}), "lines": lines})
    cols = instances(data, FAMILIES[0]["metrics"][0])["cols"]
    hosts = [h for h, _ in _each_host(data)]
    return {"cols": cols, "families": out, "hosts": sorted(hosts),
            "utc": True}


def _present(coll, key):
    """Is this metric available on any host in the collection?"""
    for _, d in _each_host(coll):
        if ":" in key:
            if d.get(key.split(":")[0]):
                return True
        elif key in d["series"]:
            return True
    return False


# ---------------------------------------------------------------- day-over-day trend
# Every other graph folds the days on top of each other, which is exactly what you want for
# "what does a day look like" and exactly wrong for "is this getting worse". This one keeps
# the date on the x axis: one point per day, so a slow leak reads as a slope.

TREND = [("memused_pct", "%"), ("swpused_pct", "%"), ("busy", "%"), ("disk_util", "%"),
         ("fsused_pct", "%"), ("Iused_pct", "%"), ("vmeff", "%"), ("majflt", "/s"),
         ("pswpin", "/s"), ("await", "ms"), ("retrans", "/s"), ("tcp_tw", ""),
         ("file_nr", ""), ("mhz", "MHz"), ("ld1", "")]


def trend(coll):
    out = []
    for hname, data in _each_host(coll):
        for item in _trend_one(data, hname):
            out.append(item)
    out.sort(key=lambda x: -(abs(x["change_pct"] or 0)))
    dates = sorted({p["date"] for x in out for p in x["points"]})
    return {"dates": dates, "metrics": out,
            "why": "One point per day, per host. Everything else overlays the days; this keeps them "
                   "apart, because a leak is invisible in a 24-hour overlay and obvious as a slope."}


def _trend_one(data, hname):
    m = data["meta"]
    days = m.get("days") or []
    out = []
    for key, unit in TREND:
        vals = data["series"].get(key)
        if not vals:
            continue
        label = META[key][0]
        pts = []
        for d in days:
            seg = [v for v in vals[d["i0"]:d["i1"] + 1] if v is not None]
            if not seg:
                continue
            srt = sorted(seg)
            pts.append({"date": d["date"], "weekday": _weekday(d["date"]),
                        "weekend": _weekday(d["date"]) in ("Sat", "Sun"),
                        "peak": round(max(seg), 2), "avg": round(sum(seg) / len(seg), 2),
                        "p95": round(srt[int(len(srt) * .95)], 2), "med": round(srt[len(srt) // 2], 2)})
        if len(pts) < 2:
            continue
        half = max(1, len(pts) // 3)
        early = sum(p["avg"] for p in pts[:half]) / half
        late = sum(p["avg"] for p in pts[-half:]) / half
        out.append({"key": key, "host": hname, "label": label, "unit": unit, "points": pts,
                    "early": round(early, 2), "late": round(late, 2),
                    "change_pct": round((late - early) / early * 100, 1) if early else None,
                    "direction": "rising" if late > early * 1.08 else
                                 "falling" if late < early * .92 else "flat"})
    return out


# ---------------------------------------------------------------- the leaderboard
# `top` for a fortnight of sar: every host x entity x metric x day ranked against each other.
# The ranking number is share-of-day-above-its-own-line, which is the only thing that compares
# across units - you cannot rank 15,000 cswch/s against 93 %swpused, but you can rank
# "abnormal for 62% of the day" against "abnormal for 4% of the day".

def top(coll, limit=40, dates=None, hosts=None, families=None):
    P = panels(coll)
    rows = []
    for fam in P["families"]:
        if families and fam["id"] not in families:
            continue
        for l in fam["lines"]:
            if dates and l["date"] not in dates:
                continue
            if hosts and l["host"] not in hosts:
                continue
            if l.get("above_pct") is None:
                continue
            rows.append({"host": l["host"], "entity": l["entity"], "date": l["date"],
                         "weekday": l["weekday"], "metric": l["label"], "family": fam["label"].split("—")[0].strip(),
                         "fam_id": fam["id"], "unit": fam["unit"], "above_pct": l["above_pct"],
                         "peak": l["peak"], "peak_at": l["peak_at"], "avg": l["avg"],
                         "state": l["state"], "id": l["id"]})
    rows.sort(key=lambda r: (-(r["above_pct"] or 0), -(r["peak"] or 0)))
    worst_host, worst_day = {}, {}
    for r in rows:
        worst_host[r["host"]] = max(worst_host.get(r["host"], 0), r["above_pct"] or 0)
        worst_day[r["date"]] = max(worst_day.get(r["date"], 0), r["above_pct"] or 0)
    return {"rows": rows[:limit], "total": len(rows),
            "hosts": sorted(({"host": h, "worst": round(v, 1)} for h, v in worst_host.items()),
                            key=lambda x: -x["worst"]),
            "days": sorted(({"date": d, "worst": round(v, 1)} for d, v in worst_day.items()),
                           key=lambda x: -x["worst"])[:10],
            "why": "Ranked by share of the day spent above that metric's own abnormal line - the one "
                   "quantity comparable across units. A percentage, a millisecond and a packet count "
                   "cannot be ranked against each other; their time-spent-abnormal can."}
