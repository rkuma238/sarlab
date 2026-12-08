#!/usr/bin/env python3
"""Build a realistic multi-host sar collection as a tarball, in PLAIN TEXT `sar -A` form -
the shape support bundles actually arrive in.

    python3 make_tar.py              # -> data/collection.tar.gz

Three hosts with different personalities, 14 days each, laid out the way a real collection
looks (host/var/log/sa/sarDD). SYNTHETIC: modelled, not measured on any machine.
"""
import datetime
import io
import json
import tarfile
from pathlib import Path

import make_sample as MS

HOSTS = [
    # name,      cpus, release,              profile scaling,                      story
    ("web01", 8, "6.8.0-45-generic", dict(office=1.0, batch=1.0, leak=1.0), "memory leak into swap"),
    ("db01", 16, "5.14.0-427.el9.x86_64", dict(office=0.6, batch=2.1, leak=0.15), "I/O heavy nightly batch"),
    ("app02", 4, "6.8.0-45-generic", dict(office=0.8, batch=0.3, leak=0.05), "healthy baseline"),
]
DAYS = 14
START = (2026, 11, 22)

# column order exactly as sar -A prints each activity
LAYOUT = [
    ("cpu-load", "CPU", ["%user", "%nice", "%system", "%iowait", "%steal", "%irq", "%soft", "%idle"],
     ["user", "nice", "system", "iowait", "steal", "irq", "soft", "idle"]),
    ("cpu-frequency", "CPU", ["MHz"], ["mhz"]),
    ("process-and-context-switch", None, ["proc/s", "cswch/s"], ["proc", "cswch"]),
    ("swap-pages", None, ["pswpin/s", "pswpout/s"], ["pswpin", "pswpout"]),
    ("paging", None, ["pgpgin/s", "pgpgout/s", "fault/s", "majflt/s", "pgfree/s",
                      "pgscank/s", "pgscand/s", "pgsteal/s", "%vmeff"],
     ["pgpgin", "pgpgout", "fault", "majflt", "pgfree", "pgscank", "pgscand", "pgsteal", "vmeff"]),
    ("io", None, ["tps", "rtps", "wtps", "bread/s", "bwrtn/s"],
     ["tps", "rtps", "wtps", "bread", "bwrtn"]),
    ("memory", None, ["kbmemfree", "kbavail", "kbmemused", "%memused", "kbbuffers", "kbcached",
                      "kbcommit", "%commit", "kbactive", "kbinact", "kbdirty"],
     ["memfree", "avail", "memused", "memused-percent", "buffers", "cached",
      "commit", "commit-percent", "active", "inactive", "dirty"]),
    ("memory", None, ["kbswpfree", "kbswpused", "%swpused", "kbswpcad", "%swpcad"],
     ["swpfree", "swpused", "swpused-percent", "swpcad", "swpcad-percent"]),
    ("ktables", None, ["dentunusd", "file-nr", "inode-nr", "pty-nr"],
     ["dentunusd", "file-nr", "inode-nr", "pty-nr"]),
    ("queue", None, ["runq-sz", "plist-sz", "ldavg-1", "ldavg-5", "ldavg-15", "blocked"],
     ["runq-sz", "plist-sz", "ldavg-1", "ldavg-5", "ldavg-15", "blocked"]),
    ("disk", "DEV", ["tps", "rkB/s", "wkB/s", "areq-sz", "aqu-sz", "await", "%util"],
     ["tps", "rkB", "wkB", "areq-sz", "aqu-sz", "await", "util-percent"]),
    ("net-dev", "IFACE", ["rxpck/s", "txpck/s", "rxkB/s", "txkB/s", "rxcmp/s", "txcmp/s",
                          "rxmcst/s", "%ifutil"],
     ["rxpck", "txpck", "rxkB", "txkB", "rxcmp", "txcmp", "rxmcst", "ifutil-percent"]),
    ("net-sock", None, ["totsck", "tcpsck", "udpsck", "rawsck", "ip-frag", "tcp-tw"],
     ["totsck", "tcpsck", "udpsck", "rawsck", "ip-frag", "tcp-tw"]),
    ("net-tcp", None, ["active/s", "passive/s", "iseg/s", "oseg/s"],
     ["active", "passive", "iseg", "oseg"]),
    ("net-etcp", None, ["atmptf/s", "estres/s", "retrans/s", "isegerr/s", "orsts/s"],
     ["atmptf", "estres", "retrans", "isegerr", "orsts"]),
    ("hugepages", None, ["kbhugfree", "kbhugused", "%hugused"],
     ["hugfree", "hugused", "hugused-percent"]),
    ("filesystems", "FILESYSTEM", ["MBfsfree", "MBfsused", "%fsused", "%ufsused", "Ifree", "Iused", "%Iused"],
     ["MBfsfree", "MBfsused", "fsused-percent", "ufsused-percent", "Ifree", "Iused", "Iused-percent"]),
    ("net-edev", "IFACE", ["rxerr/s", "txerr/s", "coll/s", "rxdrop/s", "txdrop/s", "txcarr/s",
                           "rxfram/s", "rxfifo/s", "txfifo/s"],
     ["rxerr", "txerr", "coll", "rxdrop", "txdrop", "txcarr", "rxfram", "rxfifo", "txfifo"]),
]
KEYFIELD = {"CPU": "cpu", "DEV": "disk-device", "IFACE": "iface", "FILESYSTEM": "filesystem"}


def fmt(v):
    return f"{v:.2f}" if isinstance(v, float) else str(v)


def render(doc):
    """sadf-shaped doc -> the plain text `sar -A` would have printed."""
    h = doc["sysstat"]["hosts"][0]
    stats = h["statistics"]
    d = datetime.date.fromisoformat(h["file-date"])
    out = [f"Linux {h['release']} ({h['nodename']}) \t{d.month:02d}/{d.day:02d}/{d.year} "
           f"\t_{h['machine']}_\t({h['number-of-cpus']} CPU)", ""]
    t0 = stats[0]["timestamp"]["time"]
    for block, key, cols, fields in LAYOUT:
        rows, any_row = [], False
        for s in stats:
            b = s.get(block)
            if b is None:
                continue
            t = s["timestamp"]["time"]
            items = b if isinstance(b, list) else [b]
            for it in items:
                if not any(f in it for f in fields):
                    continue
                cells = [fmt(it.get(f, 0)) for f in fields]
                if key == "FILESYSTEM":
                    rows.append(f"{t:<12}" + "".join(f"{c:>12}" for c in cells)
                                + " " + str(it.get("filesystem", "")))
                else:
                    lead = f"{t}" + (f"{it.get(KEYFIELD[key], ''):>10}" if key else "")
                    rows.append(f"{lead:<20}" + "".join(f"{c:>10}" for c in cells))
                any_row = True
        if not any_row:
            continue
        if key == "FILESYSTEM":
            out.append(f"{t0:<12}" + "".join(f"{c:>12}" for c in cols) + " FILESYSTEM")
        else:
            hdr = f"{t0}" + (f"{key:>10}" if key else "")
            out.append(f"{hdr:<20}" + "".join(f"{c:>10}" for c in cols))
        out += rows
        out.append("")
    return "\n".join(out) + "\n"


def main():
    out = Path(__file__).parent / "data" / "collection.tar.gz"
    out.parent.mkdir(exist_ok=True)
    d0 = datetime.date(*START)
    n = 0
    with tarfile.open(out, "w:gz") as tf:
        for name, ncpu, release, prof, story in HOSTS:
            MS.NCPU = ncpu
            for dn in range(DAYS):
                day = d0 + datetime.timedelta(days=dn)
                date = day.isoformat()
                weekend = day.weekday() >= 5
                leak = min(0.62, (0.04 + dn * 0.052) * prof["leak"])
                incident = (dn == 9 and name == "web01")
                MS.r = MS.R(MS.SEED + dn * 7919 + abs(hash(name)) % 9973)
                stats = MS.day(dn, date, weekend, leak, incident)
                if prof["batch"] != 1.0 or prof["office"] != 1.0:
                    _scale(stats, prof)
                doc = {"sysstat": {"hosts": [{
                    "nodename": name, "sysname": "Linux", "release": release, "machine": "x86_64",
                    "number-of-cpus": ncpu, "file-date": date, "file-utc-time": "00:00:00",
                    "timezone": "UTC",
                    "restarts": ([{"boot": {"date": date, "time": "00:00:00"}}] if dn == 0 else []),
                    "statistics": stats}]}}
                text = render(doc).encode()
                info = tarfile.TarInfo(f"{name}/var/log/sa/sar{day.day:02d}")
                info.size = len(text)
                info.mtime = int(datetime.datetime.combine(day, datetime.time()).timestamp())
                tf.addfile(info, io.BytesIO(text))
                n += 1
            print(f"  {name:<7} {ncpu:>2} CPU  {DAYS} days  — {story}")
    print(f"\nwrote {out} — {n} sar text files, {len(HOSTS)} hosts "
          f"({out.stat().st_size / 1024 / 1024:.1f} MB)")
    print("SYNTHETIC: modelled patterns, not a measurement of any real machine.")


def _scale(stats, prof):
    """Give each host its own character without re-running the whole simulation."""
    k = prof["batch"]
    for s in stats:
        for dv in s.get("disk", []):
            for f in ("tps", "rkB", "wkB", "util-percent", "await", "aqu-sz"):
                if f in dv:
                    dv[f] = round(min(99.9, dv[f] * k) if f == "util-percent" else dv[f] * k, 2)
        io = s.get("io", {})
        for f in ("tps", "rtps", "wtps", "bread", "bwrtn"):
            if f in io:
                io[f] = round(io[f] * k, 2)
        for c in s.get("cpu-load") or []:
            if "iowait" not in c:
                continue
            # Scaling iowait alone would push user+system+iowait+steal past 100, which is not a
            # thing a CPU can do. Give iowait its extra share by taking it from the busy states
            # proportionally, then let idle absorb what is left.
            want = min(95.0, c["iowait"] * k)
            extra = want - c["iowait"]
            busy_other = sum(c.get(x, 0.0) for x in ("user", "nice", "system", "steal"))
            idle = c.get("idle", 0.0)
            take_idle = min(extra, idle)
            take_busy = extra - take_idle
            if busy_other > 0 and take_busy > 0:
                f = max(0.0, 1 - take_busy / busy_other)
                for x in ("user", "nice", "system", "steal"):
                    if x in c:
                        c[x] = round(c[x] * f, 2)
            c["iowait"] = round(want, 2)
            c["idle"] = round(max(0.0, 100 - sum(c.get(x, 0.0) for x in
                              ("user", "nice", "system", "iowait", "steal"))), 2)


if __name__ == "__main__":
    main()
