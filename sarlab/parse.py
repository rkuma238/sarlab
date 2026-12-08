"""Read `sadf -j` output into columnar series.

On the sysstat host:
    sadf -j -- -A /var/log/sa/sa15 > day.json

Everything downstream works off the dict this returns: scalar series keyed by a short
name, plus per-entity series (per CPU, per block device, per interface) so a panel can
be drilled into. Stdlib only."""
import json
import re
from pathlib import Path

# short name -> (sadf block, field). Scalars only; entity blocks are handled separately.
SCALARS = {
    "user": ("cpu-load", "user"), "nice": ("cpu-load", "nice"), "system": ("cpu-load", "system"),
    "iowait": ("cpu-load", "iowait"), "steal": ("cpu-load", "steal"), "idle": ("cpu-load", "idle"),
    "ld1": ("queue", "ldavg-1"), "ld5": ("queue", "ldavg-5"), "ld15": ("queue", "ldavg-15"),
    "runq": ("queue", "runq-sz"), "plist": ("queue", "plist-sz"), "blocked": ("queue", "blocked"),
    "memused_pct": ("memory", "memused-percent"), "commit_pct": ("memory", "commit-percent"),
    "memused": ("memory", "memused"), "memfree": ("memory", "memfree"),
    "cached": ("memory", "cached"), "buffers": ("memory", "buffers"),
    "dirty": ("memory", "dirty"), "swpused_pct": ("memory", "swpused-percent"),
    "pgpgin": ("paging", "pgpgin"), "pgpgout": ("paging", "pgpgout"),
    "fault": ("paging", "fault"), "majflt": ("paging", "majflt"),
    "pgscank": ("paging", "pgscank"), "pgscand": ("paging", "pgscand"), "pgsteal": ("paging", "pgsteal"),
    "pswpin": ("swap-pages", "pswpin"), "pswpout": ("swap-pages", "pswpout"),
    "tps": ("io", "tps"), "rtps": ("io", "rtps"), "wtps": ("io", "wtps"),
    "bread": ("io", "bread"), "bwrtn": ("io", "bwrtn"),
    "proc": ("process-and-context-switch", "proc"), "cswch": ("process-and-context-switch", "cswch"),
    "dentunusd": ("ktables", "dentunusd"), "file_nr": ("ktables", "file-nr"), "inode_nr": ("ktables", "inode-nr"),
    # promoted from "parsed but dropped": each answers a question nothing else on the page can
    "irq": ("cpu-load", "irq"), "soft": ("cpu-load", "soft"),
    "avail": ("memory", "avail"),              # what is actually reclaimable, unlike memfree
    "vmeff": ("paging", "vmeff"),              # page-reclaim efficiency, 0-100 with a real denominator
    "pgfree": ("paging", "pgfree"),
    "totsck": ("net-sock", "totsck"), "tcpsck": ("net-sock", "tcpsck"),
    "udpsck": ("net-sock", "udpsck"), "tcp_tw": ("net-sock", "tcp-tw"),
    "retrans": ("net-etcp", "retrans"), "estres": ("net-etcp", "estres"),
    "atmptf": ("net-etcp", "atmptf"),
    "tcp_active": ("net-tcp", "active"), "tcp_passive": ("net-tcp", "passive"),
    "hugused_pct": ("hugepages", "hugused-percent"),
}

# Rare-event counters from `sar -n EDEV`. Deliberately NOT in META: they are zero almost everywhere and
# carry no magnitude, so they get their own event graph instead of a row on a shared value scale.
EVENTS = [("rxdrop", "rxdrop"), ("txdrop", "txdrop"), ("rxerr", "rxerr"), ("txerr", "txerr"),
          ("coll", "coll"), ("rxfifo", "rxfifo"), ("txfifo", "txfifo"), ("rxfram", "rxfram"),
          ("txcarr", "txcarr")]
EVENT_LABEL = {"rxdrop": "rxdrop", "txdrop": "txdrop", "rxerr": "rxerr", "txerr": "txerr",
               "coll": "collisions", "rxfifo": "rxfifo overrun", "txfifo": "txfifo overrun",
               "rxfram": "frame errors", "txcarr": "carrier errors"}

# label, unit, decimals, "higher is worse" — drives the UI's metric picker and axis formatting
META = {
    "busy": ("CPU busy", "%", 1, True), "user": ("%user", "%", 1, True), "system": ("%system", "%", 1, True),
    "iowait": ("%iowait", "%", 1, True), "steal": ("%steal", "%", 1, True), "idle": ("%idle", "%", 1, False),
    "ld1": ("ldavg-1", "", 2, True), "ld5": ("ldavg-5", "", 2, True), "ld15": ("ldavg-15", "", 2, True),
    "runq": ("runq-sz", "", 0, True), "plist": ("plist-sz", "", 0, False), "blocked": ("blocked", "", 0, True),
    "memused_pct": ("%memused", "%", 1, True), "commit_pct": ("%commit", "%", 1, True),
    "swpused_pct": ("%swpused", "%", 1, True), "cached": ("kbcached", "kB", 0, False),
    "dirty": ("kbdirty", "kB", 0, True),
    "pgpgin": ("pgpgin/s", "/s", 0, True), "pgpgout": ("pgpgout/s", "/s", 0, True),
    "fault": ("fault/s", "/s", 0, False), "majflt": ("majflt/s", "/s", 0, True),
    "pgscank": ("pgscank/s", "/s", 0, True), "pgsteal": ("pgsteal/s", "/s", 0, True),
    "pswpin": ("pswpin/s", "/s", 0, True), "pswpout": ("pswpout/s", "/s", 0, True),
    "tps": ("tps", "", 1, True), "bread": ("bread/s", "/s", 0, True), "bwrtn": ("bwrtn/s", "/s", 0, True),
    "proc": ("proc/s", "/s", 1, False), "cswch": ("cswch/s", "/s", 0, True),
    "disk_util": ("%util (busiest)", "%", 1, True), "await": ("await (busiest)", "ms", 2, True),
    "rxkB": ("rxkB/s", "kB/s", 1, False), "txkB": ("txkB/s", "kB/s", 1, False),
    "file_nr": ("file-nr", "", 0, True), "inode_nr": ("inode-nr", "", 0, True),
    "dentunusd": ("dentunusd", "", 0, False),
    "irq": ("%irq", "%", 2, True), "soft": ("%soft", "%", 2, True),
    "avail": ("kbavail", "kB", 0, False), "vmeff": ("%vmeff", "%", 1, False),
    "pgfree": ("pgfree/s", "/s", 0, False),
    "totsck": ("totsck", "", 0, True), "tcpsck": ("tcpsck", "", 0, True),
    "udpsck": ("udpsck", "", 0, True), "tcp_tw": ("tcp-tw", "", 0, True),
    "retrans": ("retrans/s", "/s", 2, True), "estres": ("estres/s", "/s", 2, True),
    "atmptf": ("atmptf/s", "/s", 2, True),
    "tcp_active": ("active/s", "/s", 1, False), "tcp_passive": ("passive/s", "/s", 1, False),
    "hugused_pct": ("%hugused", "%", 1, True),
    "fsused_pct": ("%fsused", "%", 1, True), "Iused_pct": ("%Iused", "%", 1, True),
    "mhz": ("MHz", "MHz", 0, False),
}


def num(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def load(path):
    doc = json.loads(Path(path).read_text())
    return parse(doc)


def parse(doc):
    host = doc["sysstat"]["hosts"][0]
    stats = host.get("statistics", [])
    n = len(stats)
    S = {k: [None] * n for k in SCALARS}
    S["t"] = []
    cpus, disks, ifaces, edev, fs = {}, {}, {}, {}, {}
    interval = 0

    for i, s in enumerate(stats):
        ts = s.get("timestamp", {})
        S["t"].append((ts.get("time") or "")[:5])
        interval = interval or int(ts.get("interval") or 0) or 600
        for short, (blk, field) in SCALARS.items():
            b = s.get(blk)
            if blk == "cpu-load":
                b = next((c for c in (b or []) if c.get("cpu") in ("all", "-1")), None)
            if isinstance(b, dict):
                S[short][i] = num(b.get(field))

        for c in s.get("cpu-load", []) or []:
            name = str(c.get("cpu"))
            if name in ("all", "-1"):
                continue
            d = cpus.setdefault(name, {k: [None] * n for k in ("user", "system", "iowait", "steal", "idle", "busy")})
            for k in ("user", "system", "iowait", "steal", "idle"):
                d[k][i] = num(c.get(k))
            d["busy"][i] = None if d["idle"][i] is None else round(100 - d["idle"][i], 2)

        for dv in s.get("disk", []) or []:
            name = dv.get("disk-device")
            if not name:
                continue
            d = disks.setdefault(name, {k: [None] * n for k in ("tps", "rkB", "wkB", "areq", "aqu", "await", "util")})
            for k, j in (("tps", "tps"), ("rkB", "rkB"), ("wkB", "wkB"), ("areq", "areq-sz"),
                         ("aqu", "aqu-sz"), ("await", "await"), ("util", "util-percent")):
                d[k][i] = num(dv.get(j))

        for f in s.get("filesystems", []) or []:
            name = f.get("filesystem")
            if not name:
                continue
            d = fs.setdefault(name, {k: [None] * n for k in
                                     ("fsused_pct", "Iused_pct", "MBfsfree", "MBfsused", "Ifree")})
            for k, j in (("fsused_pct", "fsused-percent"), ("Iused_pct", "Iused-percent"),
                         ("MBfsfree", "MBfsfree"), ("MBfsused", "MBfsused"), ("Ifree", "Ifree")):
                d[k][i] = num(f.get(j))

        for cf in s.get("cpu-frequency", []) or []:
            name = str(cf.get("cpu", "all"))
            d = cpus.setdefault(name, {k: [None] * n for k in
                                       ("user", "system", "iowait", "steal", "idle", "busy")})
            d.setdefault("mhz", [None] * n)[i] = num(cf.get("mhz"))

        for ed in s.get("net-edev", []) or []:
            name = ed.get("iface")
            if not name:
                continue
            d = edev.setdefault(name, {k: [None] * n for k, _ in EVENTS})
            for k, j in EVENTS:
                d[k][i] = num(ed.get(j))

        for nd in s.get("net-dev", []) or []:
            name = nd.get("iface")
            if not name:
                continue
            d = ifaces.setdefault(name, {k: [None] * n for k in ("rxpck", "txpck", "rxkB", "txkB", "ifutil")})
            for k, j in (("rxpck", "rxpck"), ("txpck", "txpck"), ("rxkB", "rxkB"),
                         ("txkB", "txkB"), ("ifutil", "ifutil-percent")):
                d[k][i] = num(nd.get(j))

    # derived: total CPU busy, and the busiest device/interface promoted to top-level series
    # Prefer 100 - %idle. Summing the five busy states adds up five separate 2-dp roundings, which
    # lets the total drift past 100 - impossible for a share of CPU time, and it would be the one
    # value on the fixed 0-100 axis that could not be true. Fall back to the sum only if %idle is
    # missing from the capture, and clamp it for the same reason.
    S["busy"] = [round(100 - idle, 2) if idle is not None
                 else (None if S["user"][i] is None else
                       min(100.0, round(sum(x or 0 for x in (S["user"][i], S["nice"][i], S["system"][i],
                                                             S["iowait"][i], S["steal"][i])), 2)))
                 for i, idle in enumerate(S["idle"])]
    # %vmeff is pages-freed / pages-scanned. sar prints 0.00 when nothing was scanned, but an
    # undefined ratio is not "0% efficient" - charting it as zero turns idle periods into a sawtooth
    # that buries the real collapses. Treat it as absent instead.
    if S.get("vmeff") and S.get("pgscank"):
        S["vmeff"] = [None if (sc is None or sc <= 0) else v
                      for v, sc in zip(S["vmeff"], S["pgscank"])]
    S["disk_util"] = [_maxat(disks, "util", i) for i in range(n)]
    S["fsused_pct"] = [_maxat(fs, "fsused_pct", i) for i in range(n)]     # the fullest filesystem
    S["Iused_pct"] = [_maxat(fs, "Iused_pct", i) for i in range(n)]
    S["mhz"] = [_avgat(cpus, "mhz", i) for i in range(n)]
    S["await"] = [_maxat(disks, "await", i) for i in range(n)]
    top_if = _busiest(ifaces, ("rxkB", "txkB"))
    for k in ("rxkB", "txkB"):
        S[k] = ifaces.get(top_if, {}).get(k, [None] * n)

    out = {"meta": {"nodename": host.get("nodename", "?"), "sysname": host.get("sysname", ""),
                     "release": host.get("release", ""), "machine": host.get("machine", ""),
                     "ncpu": int(host.get("number-of-cpus") or 1), "date": host.get("file-date", ""),
                     "timezone": host.get("timezone", ""), "samples": n,
                     "window": [S["t"][0], S["t"][-1]] if n else ["", ""],
                     "iface": top_if, "disks": sorted(disks), "ifaces": sorted(ifaces),
                     "cpus": sorted(cpus, key=lambda x: int(x) if x.isdigit() else 0),
                     "restarts": [r.get("boot", {}) for r in host.get("restarts", [])]},
            "series": S, "cpus": cpus, "disks": disks, "ifaces": ifaces, "edev": edev, "fs": fs}
    out["meta"]["interval"] = interval
    out["meta"]["edev_ifaces"] = sorted(edev)
    out["meta"]["filesystems"] = sorted(fs)
    out["meta"]["dates"] = [host.get("file-date", "")]
    out["series"]["date"] = [host.get("file-date", "")] * n
    return out


def _avgat(entities, key, i):
    vals = [d[key][i] for d in entities.values() if key in d and d[key][i] is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


def _maxat(entities, key, i):
    vals = [d[key][i] for d in entities.values() if key in d and d[key][i] is not None]
    return max(vals) if vals else None


def _busiest(entities, keys):
    best, bn = -1, None
    for name, d in entities.items():
        if name == "lo":
            continue
        tot = sum(v or 0 for k in keys for v in d[k])
        if tot > best:
            best, bn = tot, name
    return bn


def load_days(path):
    """Load one `sadf -j` file, or every *.json in a directory, and splice them into one capture.
    sar keeps a file per day, so "all days" means many files; everything downstream sees one series."""
    path = Path(path)
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    if not files:
        raise FileNotFoundError(f"no .json files in {path}")
    # sysstat names files saDD by day-of-month, so a filename sort splices a month boundary
    # backwards (sa01 of this month before sa30 of last). Order by the date inside instead.
    loaded = []
    for f in files:
        d = load(f)
        d["meta"]["file"] = f.name
        loaded.append(d)
    days = sorted(loaded, key=lambda d: d["meta"]["dates"][0] or "")
    base = days[0]
    if len(days) == 1:
        base["meta"]["days"] = [{"date": base["meta"]["dates"][0], "i0": 0,
                                 "i1": base["meta"]["samples"] - 1}]
        return base

    S = {k: [] for k in base["series"]}
    buckets = {b: {} for b in ("cpus", "disks", "ifaces", "edev", "fs")}
    index, off = [], 0
    for d in days:
        n = d["meta"]["samples"]
        for k in S:
            S[k] += d["series"].get(k, [None] * n)
        for b in buckets:
            for name, ser in d[b].items():
                tgt = buckets[b].setdefault(name, {})
                for key, vals in ser.items():
                    tgt.setdefault(key, [])
                    tgt[key] += [None] * (off - len(tgt[key])) + vals
        index.append({"date": d["meta"]["dates"][0], "i0": off, "i1": off + n - 1})
        off += n
    for b in buckets:                       # pad entities that vanished partway through the fortnight
        for ser in buckets[b].values():
            for key, vals in ser.items():
                ser[key] = vals + [None] * (off - len(vals))

    m = dict(base["meta"])
    m.update({"samples": off, "window": [S["t"][0], S["t"][-1]],
              "dates": [d["meta"]["dates"][0] for d in days], "days": index,
              "disks": sorted(buckets["disks"]), "ifaces": sorted(buckets["ifaces"]),
              "edev_ifaces": sorted(buckets["edev"]),
              "cpus": sorted(buckets["cpus"], key=lambda x: int(x) if x.isdigit() else 0),
              "files": [d["meta"]["file"] for d in days]})
    return {"meta": m, "series": S, **buckets}


# ---------------------------------------------------------------- UTC normalisation
# Hosts in different timezones cannot share an hour-of-day axis until their clocks agree.
# Every sample is converted to UTC once, here, and nothing downstream thinks about zones again.

def _offset_seconds(tz, when):
    """Seconds to ADD to local time to reach UTC, for a zone name or a +HHMM literal."""
    if not tz or tz.upper() in ("UTC", "GMT", "Z", "UCT"):
        return 0
    m = re.match(r"^([+-])(\d{2}):?(\d{2})$", tz.strip())
    if m:
        sign = -1 if m.group(1) == "+" else 1       # +0530 local -> subtract to get UTC
        return sign * (int(m.group(2)) * 3600 + int(m.group(3)) * 60)
    try:
        from zoneinfo import ZoneInfo
        import datetime as _dt
        naive = _dt.datetime.combine(when, _dt.time())
        return -int(naive.replace(tzinfo=ZoneInfo(tz)).utcoffset().total_seconds())
    except Exception:
        return 0


def to_utc(doc, assume_tz=None):
    """Rewrite a sadf-shaped doc so every timestamp is UTC. Returns (doc, tz_used, was_converted)."""
    import datetime as _dt
    host = doc["sysstat"]["hosts"][0]
    stats = host.get("statistics") or []
    if not stats:
        return doc, "UTC", False
    tz = (host.get("timezone") or "").strip() or (assume_tz or "")
    already = all(int((s.get("timestamp") or {}).get("utc", 0) or 0) == 1 for s in stats)
    off = 0 if already else _offset_seconds(tz, _dt.date.fromisoformat(host.get("file-date") or "1970-01-01"))
    if off == 0:
        for s in stats:
            s.setdefault("timestamp", {})["utc"] = 1
        host["timezone"] = tz or "UTC"
        return doc, tz or "UTC", False
    for s in stats:
        ts = s.setdefault("timestamp", {})
        try:
            base = _dt.datetime.fromisoformat(f"{ts.get('date')}T{(ts.get('time') or '00:00:00')}")
        except ValueError:
            continue
        u = base + _dt.timedelta(seconds=off)
        ts["date"], ts["time"], ts["utc"] = u.date().isoformat(), u.strftime("%H:%M:%S"), 1
    host["timezone"] = tz
    return doc, tz, True


def load_collection(src, assume_tz=None, log=print):
    """A tarball, directory or file of sar data from ANY number of hosts -> one structure.

    Accepts `sar -A` text, `sadf -j` JSON and binary saDD alike, normalises every clock to UTC,
    and groups the result per host so a row's identity is host + entity + day."""
    from . import ingest
    found = ingest.collect(src, log)
    if not found:
        raise FileNotFoundError(f"no sar data found in {src}")

    per_host, skipped = {}, 0
    for name, doc in found:
        try:
            doc, tz, conv = to_utc(doc, assume_tz)
            d = parse(doc)
        except Exception as e:
            log(f"skip {name}: {type(e).__name__} {e}")
            skipped += 1
            continue
        if not d["meta"]["samples"]:
            skipped += 1
            continue
        d["meta"]["file"] = name
        d["meta"]["tz"] = tz
        d["meta"]["tz_converted"] = conv
        per_host.setdefault(d["meta"]["nodename"], []).append(d)

    if not per_host:
        raise ValueError(f"found files in {src} but none parsed as sar data")

    hosts = {}
    for name, days in per_host.items():
        hosts[name] = _splice(sorted(days, key=lambda x: x["meta"]["dates"][0] or ""))
    dates = sorted({dt for h in hosts.values() for dt in h["meta"]["dates"]})
    tzs = sorted({h["meta"].get("tz") or "UTC" for h in hosts.values()})
    log(f"{len(hosts)} host(s), {sum(len(h['meta']['dates']) for h in hosts.values())} host-days, "
        f"{dates[0]} → {dates[-1]} (UTC){', ' + str(skipped) + ' skipped' if skipped else ''}")
    return {"hosts": hosts, "meta": {
        "hostnames": sorted(hosts), "dates": dates, "timezones": tzs,
        "samples": sum(h["meta"]["samples"] for h in hosts.values()),
        "interval": next(iter(hosts.values()))["meta"].get("interval", 600),
        "files": [m for h in hosts.values() for m in h["meta"].get("files", [])],
        "ncpu": {n: h["meta"]["ncpu"] for n, h in hosts.items()},
        "disks": sorted({d for h in hosts.values() for d in h["meta"]["disks"]}),
        "ifaces": sorted({i for h in hosts.values() for i in h["meta"]["ifaces"]}),
        "cpus": sorted({c for h in hosts.values() for c in h["meta"]["cpus"]},
                       key=lambda x: int(x) if str(x).isdigit() else 0)}}


def _splice(days):
    """Concatenate one host's day-files into a single continuous capture."""
    base = days[0]
    if len(days) == 1:
        base["meta"]["days"] = [{"date": base["meta"]["dates"][0], "i0": 0,
                                 "i1": base["meta"]["samples"] - 1}]
        base["meta"]["files"] = [base["meta"].get("file", "")]
        return base
    S = {k: [] for k in base["series"]}
    buckets = {b: {} for b in ("cpus", "disks", "ifaces", "edev", "fs")}
    index, off = [], 0
    for d in days:
        n = d["meta"]["samples"]
        for k in S:
            S[k] += d["series"].get(k, [None] * n)
        for b in buckets:
            for nm, ser in d[b].items():
                tgt = buckets[b].setdefault(nm, {})
                for key, vals in ser.items():
                    tgt.setdefault(key, [])
                    tgt[key] += [None] * (off - len(tgt[key])) + vals
        index.append({"date": d["meta"]["dates"][0], "i0": off, "i1": off + n - 1})
        off += n
    for b in buckets:
        for ser in buckets[b].values():
            for key, vals in ser.items():
                ser[key] = vals + [None] * (off - len(vals))
    m = dict(base["meta"])
    m.update({"samples": off, "window": [S["t"][0], S["t"][-1]],
              "dates": [d["meta"]["dates"][0] for d in days], "days": index,
              "files": [d["meta"].get("file", "") for d in days],
              "disks": sorted(buckets["disks"]), "ifaces": sorted(buckets["ifaces"]),
              "edev_ifaces": sorted(buckets["edev"]), "filesystems": sorted(buckets["fs"]),
              "cpus": sorted(buckets["cpus"], key=lambda x: int(x) if str(x).isdigit() else 0)})
    return {"meta": m, "series": S, **buckets}
