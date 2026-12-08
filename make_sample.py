#!/usr/bin/env python3
"""Generate a SYNTHETIC day of sar data in the exact `sadf -j` schema, so SAR Lab can be
driven without access to a sysstat host.

This is modelled data, not a measurement of any real machine. It is shaped to contain the
patterns the deep dive exists to find: a nightly batch window that pins the disks, a slow
memory climb that ends in swap, and a business-hours CPU ramp. Replace it with real data
the moment you have any:

    sadf -j -- -A /var/log/sa/sa15 > day.json && python3 app.py day.json
"""
import json
import math
from pathlib import Path

NCPU, STEP, N = 8, 600, 144          # 8 CPUs, 10-minute sampling, 24 h — sysstat's cron default
DAYS = 14                            # one file per day, the way sadc/sa1 writes them
SEED = 20261208
START = (2026, 11, 22)               # first capture date


class R:
    """Deterministic LCG, so the sample file is byte-identical on every run."""
    def __init__(self, s):
        self.s = s

    def f(self):
        self.s = (self.s * 1103515245 + 12345) & 0x7FFFFFFF
        return self.s / 0x7FFFFFFF

    def j(self, a, b):
        return a + (b - a) * self.f()


r = R(SEED)


def bell(i, centre, width):
    return math.exp(-((i - centre) ** 2) / (2 * width ** 2))


def net_pre(i):
    """The 14:20 replication burst, needed before the main network term is computed."""
    return bell(i, 86, 2.2)


def clock(i):
    m = i * STEP // 60
    return f"{m // 60:02d}:{m % 60:02d}:00"


def day(dnum, date, weekend, leak, incident):
    """One day of records. dnum drives the slow drift; weekend flattens the office curve;
    incident gives one day a runaway batch that never finishes."""
    global r
    r = R(SEED + dnum * 7919)
    recs = []
    for i in range(N):
        hour = i * STEP / 3600
        batch = bell(i, 15, 4.0) * (1.0 if not incident else 1.35)      # 02:30 nightly batch
        if incident:
            batch += 0.78 * bell(i, 34, 11.0)                            # ...that overran into the morning
        office = (max(0.0, math.sin((hour - 7.5) / 11 * math.pi)) if 7.5 <= hour <= 18.5 else 0.0)
        office *= 0.22 if weekend else 1.0
        evening = bell(i, 123, 6.0) * (0.35 if weekend else 1.0)         # 20:30 memory squeeze
        noise = r.j(-1, 1)

        iowait = max(0.0, 1.2 + 46 * batch + 7 * evening + 1.5 * noise)
        system = max(0.3, 2.5 + 9 * office + 7 * batch + 4 * evening + noise)
        user = max(0.4, 2.0 + 58 * office + 5 * batch + 9 * evening + 2 * noise)
        steal = max(0.0, 0.2 + 2.4 * office + r.j(-.2, .5))
        nice = max(0.0, 0.4 * batch + r.j(0, .3))
        tot = user + nice + system + iowait + steal
        if tot > 97:                                     # keep the stack inside 100%
            k = 97 / tot
            user, nice, system, iowait, steal = (v * k for v in (user, nice, system, iowait, steal))
        idle = max(0.0, 100 - (user + nice + system + iowait + steal))

        runq = max(0, round(0.4 + 11 * office + 6 * batch + 4 * evening + r.j(-.6, .9)))
        blocked = round(max(0.0, 5.5 * batch + 1.6 * evening + r.j(-.4, .3)))
        ld1 = max(0.02, 0.25 + 13.5 * office + 9.5 * batch + 5.5 * evening + r.j(-.5, .6))
        ld5 = max(0.02, 0.9 * ld1 + 0.1 * (13.5 * max(0.0, math.sin((hour - 8.1) / 11 * math.pi)) if 8.1 <= hour <= 18.5 else 0))
        ld15 = max(0.02, 0.78 * ld1 + 0.5)

        total_kb = 32 * 1024 * 1024
        creep = min(1.0, leak + (i / 126) * 0.22)        # a service that never gives memory back, fortnight-long
        anon = (5.4 + 16.0 * creep + 3.2 * office) * 1024 * 1024
        cached = max(1.0 * 1024 * 1024, (18.0 - 13.0 * creep) * 1024 * 1024 - 2.0e6 * batch)
        buffers = (0.42 + 0.22 * batch) * 1024 * 1024
        memused = min(total_kb * 0.995, anon + cached + buffers + 1.5 * 1024 * 1024)
        memfree = max(total_kb * 0.004, total_kb - memused)
        commit = anon * 1.52 + 2.0 * 1024 * 1024

        swap_total = 8 * 1024 * 1024
        swpused = swap_total * min(0.93, max(0.0, (creep - 0.52) * 1.75 + 0.55 * evening))
        swap_press = max(0.0, (creep - 0.60)) * 2.5 + evening
        pswpin = max(0.0, 240 * swap_press ** 2 + r.j(-1, 2)) if swap_press > 0 else 0.0
        pswpout = max(0.0, 420 * swap_press ** 1.6 + r.j(-1, 3)) if swap_press > 0 else 0.0
        majflt = max(0.0, 3 + 118 * swap_press ** 2 + 58 * batch + 14 * office + r.j(-2, 6))

        pgpgin = max(0.0, 90 + 14500 * batch + 2400 * swap_press + 220 * office + r.j(-40, 70))
        pgpgout = max(0.0, 160 + 7800 * batch + 3100 * swap_press + 300 * office + r.j(-40, 90))
        pgscank = max(0.0, 22000 * swap_press ** 2 + r.j(-20, 60))
        pgsteal = pgscank * r.j(.55, .78)

        rtps = max(0.0, 4 + 520 * batch + 95 * swap_press + 16 * office + r.j(-2, 5))
        wtps = max(0.0, 9 + 310 * batch + 130 * swap_press + 25 * office + r.j(-2, 7))
        bread = rtps * r.j(26, 44)
        bwrtn = wtps * r.j(22, 38)

        net = bell(i, 86, 2.2)                            # 14:20 replication burst
        # Rare-event counters. These are the ones that do NOT belong on a shared value scale:
        # zero almost everywhere, then a burst when the ring buffer overflows.
        stress = max(0.0, net - .62) + max(0.0, batch - .80) * .5 + (.35 if incident and 30 < i < 40 else 0)
        drop_r = 0.0 if stress <= 0 else round(max(0.0, 0.42 * stress ** 1.8 + r.j(-.004, .02)), 2)
        err_r = 0.0 if (stress <= .18 or r.f() > .30) else round(max(0.0, 0.05 * stress + r.j(0, .01)), 2)
        coll_r = 0.0 if r.f() > .012 else round(r.j(.01, .03), 2)
        rxkB = max(1.0, 42 + 2150 * net + 420 * office + r.j(-6, 14))
        txkB = max(0.8, 28 + 980 * net + 690 * office + r.j(-5, 11))

        # --- the activities sar collects that nothing else on the page can stand in for
        # /var fills with logs across the fortnight; / grows inodes without growing much in size
        fs_var = min(97.5, 44 + creep * 48 + 2.5 * batch + r.j(-.2, .3))
        fs_root = min(92.0, 38 + creep * 9 + r.j(-.2, .3))
        inode_var = min(96.0, 31 + creep * 55 + r.j(-.3, .4))     # small files, inodes go first
        inode_root = min(60.0, 22 + creep * 7 + r.j(-.2, .3))
        # sockets: TIME_WAIT piles up under office load, retransmits spike with the network burst
        tcpsck = int(180 + 1250 * office + 90 * net_pre(i) + r.j(-10, 20))
        tcp_tw = int(40 + 3200 * office ** 1.4 + r.j(-20, 60))
        retrans = max(0.0, 0.04 + 7.5 * max(0.0, net_pre(i) - .45) ** 2 + 0.9 * swap_press + r.j(0, .04))
        # clock drops under sustained load: the CPU is busy AND slower, which %busy cannot show
        mhz = 3600 - 820 * min(1.0, batch * 1.15) - 240 * office + r.j(-18, 18)
        # reclaim efficiency collapses as the leak worsens - pages scanned but not freed
        vmeff = 0.0 if pgscank <= 1 else max(3.0, min(99.0, 96 - 70 * min(1.0, swap_press)) + r.j(-3, 3))
        irq = max(0.0, 0.35 + 1.1 * office + 0.5 * batch + r.j(-.05, .12))
        soft = max(0.0, 0.5 + 2.6 * office + 0.4 * batch + 1.8 * net_pre(i) + r.j(-.05, .15))

        per_cpu = []
        for c in range(NCPU):
            skew = 1.0 + (0.42 if c == 0 else -0.08 * ((c % 3) - 1))      # cpu0 carries the interrupts
            cu = min(97.0, user * skew + r.j(-3, 3))
            cs = min(97.0, system * skew * (1.6 if c == 0 else .9) + r.j(-1, 1.6))
            ci = min(97.0, iowait * (1.5 if c in (0, 1) else .7) + r.j(-1, 1.4))
            cu, cs, ci = max(0.0, cu), max(0.0, cs), max(0.0, ci)
            tot_c = cu + cs + ci + steal
            if tot_c > 98:
                k = 98 / tot_c
                cu, cs, ci = cu * k, cs * k, ci * k
            per_cpu.append({"cpu": str(c), "user": rnd(cu), "nice": rnd(nice), "system": rnd(cs),
                            "iowait": rnd(ci), "steal": rnd(steal), "idle": rnd(max(0.0, 100 - (cu + cs + ci + steal + nice)))})

        disks = []
        for name, share, fast in (("sda", .62, False), ("sdb", .30, False), ("nvme0n1", .08, True)):
            tps = (rtps + wtps) * share
            util = min(99.9, tps * (0.055 if not fast else 0.012) + 92 * batch * share * 1.5 + r.j(0, 1.5))
            aqu = max(0.0, util / 100 * (6.5 if not fast else 1.1) + r.j(-.1, .25))
            await_ms = max(0.05, aqu * (9.5 if not fast else .9) + r.j(0, .6))
            disks.append({"disk-device": name, "tps": rnd(tps), "rkB": rnd(bread * share / 2),
                          "wkB": rnd(bwrtn * share / 2), "areq-sz": rnd(r.j(18, 72)),
                          "aqu-sz": rnd(aqu), "await": rnd(await_ms), "util-percent": rnd(min(99.9, util))})

        recs.append({
            "timestamp": {"date": date, "time": clock(i), "utc": 0, "interval": STEP},
            "cpu-load": [{"cpu": "all", "user": rnd(user), "nice": rnd(nice), "system": rnd(system),
                          "iowait": rnd(iowait), "steal": rnd(steal), "irq": rnd(irq),
                          "soft": rnd(soft), "idle": rnd(max(0.0, idle - irq - soft))}] + per_cpu,
            "cpu-frequency": [{"cpu": "all", "mhz": rnd(mhz, 2)}],
            "filesystems": [
                {"filesystem": "/dev/sda1", "MBfsfree": int(102400 * (1 - fs_root / 100)),
                 "MBfsused": int(102400 * fs_root / 100), "fsused-percent": rnd(fs_root),
                 "ufsused-percent": rnd(fs_root * 1.02), "Ifree": int(6553600 * (1 - inode_root / 100)),
                 "Iused": int(6553600 * inode_root / 100), "Iused-percent": rnd(inode_root)},
                {"filesystem": "/dev/sdb1", "MBfsfree": int(204800 * (1 - fs_var / 100)),
                 "MBfsused": int(204800 * fs_var / 100), "fsused-percent": rnd(fs_var),
                 "ufsused-percent": rnd(min(99.9, fs_var * 1.02)), "Ifree": int(13107200 * (1 - inode_var / 100)),
                 "Iused": int(13107200 * inode_var / 100), "Iused-percent": rnd(inode_var)}],
            "net-sock": {"totsck": tcpsck + 140, "tcpsck": tcpsck, "udpsck": int(18 + 14 * office),
                         "rawsck": 0, "ip-frag": 0, "tcp-tw": tcp_tw},
            "net-tcp": {"active": rnd(2.4 + 46 * office + r.j(0, 1.5)),
                        "passive": rnd(1.9 + 38 * office + r.j(0, 1.5)),
                        "iseg": rnd(rxkB * 1.9), "oseg": rnd(txkB * 2.1)},
            "net-etcp": {"atmptf": rnd(max(0.0, retrans * .22), 2), "estres": rnd(max(0.0, retrans * .08), 2),
                         "retrans": rnd(retrans, 2), "isegerr": 0.0, "orsts": rnd(max(0.0, retrans * .3), 2)},
            "hugepages": {"hugfree": 2097152, "hugused": 0, "hugused-percent": 0.0,
                          "hugrsvd": 0, "hugsurp": 0},
            "process-and-context-switch": {"proc": rnd(1.4 + 16 * office + 9 * batch + r.j(0, 1)),
                                           "cswch": rnd(900 + 14000 * office + 7200 * batch + r.j(-80, 200))},
            "swap-pages": {"pswpin": rnd(pswpin), "pswpout": rnd(pswpout)},
            "paging": {"pgpgin": rnd(pgpgin), "pgpgout": rnd(pgpgout), "fault": rnd(1800 + 26000 * office + r.j(-100, 300)),
                       "majflt": rnd(majflt), "pgfree": rnd(9000 + 52000 * office + 30000 * batch),
                       "pgscank": rnd(pgscank), "pgscand": 0.0, "pgsteal": rnd(pgsteal),
                       "vmeff": rnd(vmeff), "pgprom": 0.0, "pgdem": 0.0},
            "io": {"tps": rnd(rtps + wtps), "rtps": rnd(rtps), "wtps": rnd(wtps),
                   "bread": rnd(bread), "bwrtn": rnd(bwrtn), "dtps": 0.0},
            "memory": {"memfree": int(memfree), "avail": int(memfree + cached * .72), "memused": int(memused),
                       "memused-percent": rnd(memused / total_kb * 100), "buffers": int(buffers),
                       "cached": int(cached), "commit": int(commit),
                       "commit-percent": rnd(commit / (total_kb + swap_total) * 100),
                       "active": int(anon * .82), "inactive": int(cached * .55),
                       "dirty": int(max(2000, 52000 * batch + 9000 * office + r.j(0, 3000))),
                       "anonpg": int(anon), "slab": int(1.1 * 1024 * 1024), "kstack": 28000,
                       "pgtbl": int(92000 + 40000 * creep), "vmused": int(1.4 * 1024 * 1024),
                       "swpfree": int(swap_total - swpused), "swpused": int(swpused),
                       "swpused-percent": rnd(swpused / swap_total * 100),
                       "swpcad": int(swpused * .04), "swpcad-percent": rnd(4.0 if swpused else 0.0)},
            "queue": {"runq-sz": runq, "plist-sz": int(420 + 180 * office + 40 * batch),
                      "ldavg-1": rnd(ld1, 2), "ldavg-5": rnd(ld5, 2), "ldavg-15": rnd(ld15, 2),
                      "blocked": blocked},
            "disk": disks,
            "net-edev": [
                {"iface": "eth0", "rxerr": ev(err_r), "txerr": ev(err_r * .4), "coll": ev(coll_r),
                 "rxdrop": ev(drop_r), "txdrop": ev(drop_r * .25), "txcarr": 0.0, "rxfram": ev(err_r * .2),
                 "rxfifo": ev(drop_r * .15), "txfifo": 0.0},
                {"iface": "lo", "rxerr": 0.0, "txerr": 0.0, "coll": 0.0, "rxdrop": 0.0, "txdrop": 0.0,
                 "txcarr": 0.0, "rxfram": 0.0, "rxfifo": 0.0, "txfifo": 0.0}],
            "ktables": {"dentunusd": int(38000 + 120000 * creep + r.j(0, 4000)),
                        "file-nr": int(2300 + 5200 * office + 900 * creep),
                        "inode-nr": int(41000 + 9000 * creep), "pty-nr": int(6 + 14 * office)},
            "net-dev": [
                {"iface": "eth0", "rxpck": rnd(rxkB * r.j(1.5, 2.4)), "txpck": rnd(txkB * r.j(1.6, 2.6)),
                 "rxkB": rnd(rxkB), "txkB": rnd(txkB), "rxcmp": 0.0, "txcmp": 0.0,
                 "rxmcst": rnd(r.j(0, 2)), "ifutil-percent": rnd(min(99.9, (rxkB + txkB) * 8 / 1e6 / 10 * 100))},
                {"iface": "lo", "rxpck": rnd(120 + 900 * office), "txpck": rnd(120 + 900 * office),
                 "rxkB": rnd(60 + 540 * office), "txkB": rnd(60 + 540 * office), "rxcmp": 0.0,
                 "txcmp": 0.0, "rxmcst": 0.0, "ifutil-percent": 0.0}],
        })
    return recs


def rnd(v, dp=2):
    return round(float(v), dp)


def ev(rate):
    """A rare-event rate. sadf prints 2 dp, so anything under 0.005/s is indistinguishable from zero —
    at a 600 s interval that is any burst smaller than 3 packets. Rounded here the same way, on purpose."""
    return round(float(rate), 2)


def main():
    import datetime
    out = Path(__file__).parent / "data" / "days"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    d0 = datetime.date(*START)
    total = 0
    for dnum in range(DAYS):
        d = d0 + datetime.timedelta(days=dnum)
        date, weekend = d.isoformat(), d.weekday() >= 5
        leak = min(0.62, 0.04 + dnum * 0.052)      # the leak grows across the fortnight
        incident = (dnum == 9)                     # one day the batch overran into the morning
        doc = {"sysstat": {"hosts": [{
            "nodename": "sample-host", "sysname": "Linux", "release": "6.8.0-45-generic",
            "machine": "x86_64", "number-of-cpus": NCPU, "file-date": date,
            "file-utc-time": "00:00:00", "timezone": "UTC",
            "comments": ["SYNTHETIC SAMPLE DATA - modelled, not measured on any real host"],
            "restarts": ([{"boot": {"date": date, "time": "00:00:00"}}] if dnum == 0 else []),
            "statistics": day(dnum, date, weekend, leak, incident)}]}}
        pth = out / f"sa{d.day:02d}-{date}.json"
        pth.write_text(json.dumps(doc, indent=1))
        total += pth.stat().st_size
        print(f"  {pth.name}  {N} samples" + (" [weekend]" if weekend else "")
              + (" [INCIDENT: batch overran]" if incident else ""))
    print(f"\n{DAYS} day files in {out} ({total / 1024 / 1024:.1f} MB), {N} samples each at {STEP}s, {NCPU} CPUs")
    print("SYNTHETIC sample data: modelled patterns, not a measurement of any real machine.")


if __name__ == "__main__":
    main()
