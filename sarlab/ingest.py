"""Ingest whatever a real sar collection actually looks like.

Point it at a tarball, a directory or a single file and it finds every sar artefact inside,
from any number of hosts, in any of the three forms these turn up in:

  * `sar -A` plain text        - what support bundles and cron mail contain
  * `sadf -j` JSON             - what you get if someone converted it for you
  * binary saDD / sarDD files  - decoded with sadf if this machine has it

Everything is normalised to the `sadf -j` envelope, so one parser serves the rest of the app.
Stdlib only.
"""
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path

# ---------------------------------------------------------------- text column maps
# sar column heading -> the field name sadf -j uses. Grouped by the activity each block is.
CPU = {"%user": "user", "%usr": "user", "%nice": "nice", "%system": "system", "%sys": "system",
       "%iowait": "iowait", "%steal": "steal", "%idle": "idle", "%irq": "irq", "%soft": "soft",
       "%guest": "guest", "%gnice": "gnice"}
QUEUE = {"runq-sz": "runq-sz", "plist-sz": "plist-sz", "ldavg-1": "ldavg-1", "ldavg-5": "ldavg-5",
         "ldavg-15": "ldavg-15", "blocked": "blocked"}
MEMORY = {"kbmemfree": "memfree", "kbavail": "avail", "kbmemused": "memused",
          "%memused": "memused-percent", "kbbuffers": "buffers", "kbcached": "cached",
          "kbcommit": "commit", "%commit": "commit-percent", "kbactive": "active",
          "kbinact": "inactive", "kbdirty": "dirty", "kbanonpg": "anonpg", "kbslab": "slab",
          "kbkstack": "kstack", "kbpgtbl": "pgtbl", "kbvmused": "vmused"}
SWAP = {"kbswpfree": "swpfree", "kbswpused": "swpused", "%swpused": "swpused-percent",
        "kbswpcad": "swpcad", "%swpcad": "swpcad-percent"}
PAGING = {"pgpgin/s": "pgpgin", "pgpgout/s": "pgpgout", "fault/s": "fault", "majflt/s": "majflt",
          "pgfree/s": "pgfree", "pgscank/s": "pgscank", "pgscand/s": "pgscand",
          "pgsteal/s": "pgsteal", "%vmeff": "vmeff"}
SWAPPG = {"pswpin/s": "pswpin", "pswpout/s": "pswpout"}
IO = {"tps": "tps", "rtps": "rtps", "wtps": "wtps", "dtps": "dtps", "bread/s": "bread",
      "bwrtn/s": "bwrtn", "bdscd/s": "bdscd"}
DISK = {"tps": "tps", "rkB/s": "rkB", "wkB/s": "wkB", "dkB/s": "dkB", "areq-sz": "areq-sz",
        "aqu-sz": "aqu-sz", "await": "await", "%util": "util-percent",
        "rd_sec/s": "rd_sec", "wr_sec/s": "wr_sec", "avgrq-sz": "avgrq-sz", "avgqu-sz": "avgqu-sz"}
NETDEV = {"rxpck/s": "rxpck", "txpck/s": "txpck", "rxkB/s": "rxkB", "txkB/s": "txkB",
          "rxcmp/s": "rxcmp", "txcmp/s": "txcmp", "rxmcst/s": "rxmcst", "%ifutil": "ifutil-percent"}
NETEDEV = {"rxerr/s": "rxerr", "txerr/s": "txerr", "coll/s": "coll", "rxdrop/s": "rxdrop",
           "txdrop/s": "txdrop", "txcarr/s": "txcarr", "rxfram/s": "rxfram",
           "rxfifo/s": "rxfifo", "txfifo/s": "txfifo"}
KTABLES = {"dentunusd": "dentunusd", "file-nr": "file-nr", "inode-nr": "inode-nr", "pty-nr": "pty-nr"}
# sar -F: the only "disk" numbers with a real capacity behind them. Running out of inodes takes a
# host down exactly as hard as running out of blocks, and neither shows up in %util.
FS = {"MBfsfree": "MBfsfree", "MBfsused": "MBfsused", "%fsused": "fsused-percent",
      "%ufsused": "ufsused-percent", "Ifree": "Ifree", "Iused": "Iused", "%Iused": "Iused-percent"}
# sar -n SOCK: socket exhaustion and TIME_WAIT pile-ups
SOCK = {"totsck": "totsck", "tcpsck": "tcpsck", "udpsck": "udpsck", "rawsck": "rawsck",
        "ip-frag": "ip-frag", "tcp-tw": "tcp-tw"}
# sar -n TCP / -n ETCP: retrans/s is the best single signal that a network is actually unwell
TCP = {"active/s": "active", "passive/s": "passive", "iseg/s": "iseg", "oseg/s": "oseg"}
ETCP = {"atmptf/s": "atmptf", "estres/s": "estres", "retrans/s": "retrans",
        "isegerr/s": "isegerr", "orsts/s": "orsts"}
# sar -H hugepages, and sar -m CPU: clock speed catches throttling that %busy cannot show
HUGE = {"kbhugfree": "hugfree", "kbhugused": "hugused", "%hugused": "hugused-percent",
        "kbhugrsvd": "hugrsvd", "kbhugsurp": "hugsurp"}
CPUFREQ = {"MHz": "mhz"}
TEMP = {"degC": "degc", "%temp": "temp-percent"}
PCSW = {"proc/s": "proc", "cswch/s": "cswch"}

# (json block, key column or None, column map, is a list of entities)
BLOCKS = [
    ("cpu-load", "CPU", CPU, True),
    ("filesystems", "FILESYSTEM", FS, True),
    ("cpu-frequency", "CPU", CPUFREQ, True),
    ("temperature", "TEMP", TEMP, True),
    ("hugepages", None, HUGE, False),
    ("net-sock", None, SOCK, False),
    ("net-tcp", None, TCP, False),
    ("net-etcp", None, ETCP, False),
    ("disk", "DEV", DISK, True),
    ("net-edev", "IFACE", NETEDEV, True),      # before net-dev: both key on IFACE
    ("net-dev", "IFACE", NETDEV, True),
    ("queue", None, QUEUE, False),
    ("memory", None, MEMORY, False),
    ("memory", None, SWAP, False),             # sar -S is its own block; folded into memory
    ("paging", None, PAGING, False),
    ("swap-pages", None, SWAPPG, False),
    ("io", None, IO, False),
    ("ktables", None, KTABLES, False),
    ("process-and-context-switch", None, PCSW, False),
]

HDR = re.compile(r"^(\S+)\s+(\S+)\s+\(([^)]+)\)\s+(\S+)\s+_(\S+)_\s+\((\d+)\s+CPU\)")
TIME = re.compile(r"^(\d{1,2}:\d{2}(?::\d{2})?)(?:\s+(AM|PM))?$", re.I)
RESTART = re.compile(r"LINUX RESTART", re.I)


def _num(tok):
    try:
        return float(tok.replace(",", "."))
    except ValueError:
        return None


def _iso_date(raw):
    """sar writes the date in whatever LC_TIME gave it: 12/01/2026, 2026-12-01, 01/12/26..."""
    raw = raw.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", raw)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y += 2000 if y < 100 else 0
        mo, d = (a, b) if a <= 12 else (b, a)      # US mm/dd unless impossible
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return raw


def _hhmmss(tok, ampm):
    h, m, *rest = tok.split(":")
    h, m = int(h), int(m)
    sec = int(rest[0]) if rest else 0
    if ampm:
        up = ampm.upper()
        if up == "PM" and h != 12:
            h += 12
        if up == "AM" and h == 12:
            h = 0
    return f"{h:02d}:{m:02d}:{sec:02d}"


def _split_time(fields):
    """Pull the leading timestamp off a row, returning (hhmmss, remaining fields) or (None, ...)."""
    if not fields:
        return None, fields
    m = TIME.match(fields[0])
    if not m:
        return None, fields
    if len(fields) > 1 and fields[1].upper() in ("AM", "PM"):
        return _hhmmss(fields[0], fields[1]), fields[2:]
    return _hhmmss(fields[0], None), fields[1:]


def _match_block(cols):
    """Decide which sar activity a header row describes, by its column names."""
    cset = set(cols)
    best = None
    for name, key, cmap, is_list in BLOCKS:
        if key and key not in cset:
            continue
        hits = len(cset & set(cmap))
        if not hits:
            continue
        # require the block to explain most of the row, so %util in a disk row never
        # gets claimed by a map that merely shares one column name
        score = hits / max(1, len(cset) - (1 if key else 0))
        if score >= 0.5 and (best is None or score > best[0]):
            best = (score, name, key, cmap, is_list)
    return best[1:] if best else None


def parse_sar_text(text):
    """A `sar -A` capture (one host, usually one day) -> sadf-shaped doc, or None."""
    lines = text.splitlines()
    head = next((l for l in lines[:12] if HDR.match(l)), None)
    if not head:
        return None
    hm = HDR.match(head)
    sysname, release, nodename, date, machine, ncpu = hm.groups()
    date = _iso_date(date)

    samples, restarts = {}, []
    cur = None                      # (block, key, cmap, is_list, [cols])
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            cur = None
            continue
        if HDR.match(line):
            continue
        if RESTART.search(line):
            t, _ = _split_time(line.split())
            restarts.append({"date": date, "time": t or "00:00:00"})
            cur = None
            continue
        fields = line.split()
        if fields[0].rstrip(":").lower() in ("average", "moyenne", "summary"):
            continue
        t, rest = _split_time(fields)
        if t is None or not rest:
            cur = None
            continue
        if any(_num(x) is not None for x in rest[1:] or rest):
            # a data row - needs a header to interpret it
            if not cur:
                continue
            block, key, cmap, is_list, cols = cur
            rec = samples.setdefault(t, {"timestamp": {"date": date, "time": t, "utc": 0}})
            vals = {}
            ent = None
            for col, tok in zip(cols, rest):
                if key and col == key:
                    ent = tok
                    continue
                fld = cmap.get(col)
                if fld is None:
                    continue
                v = _num(tok)
                if v is not None:
                    vals[fld] = v
            if not vals:
                continue
            if is_list:
                if key == "CPU" and ent not in (None,):
                    vals["cpu"] = ent
                elif key == "DEV":
                    vals["disk-device"] = ent
                elif key == "IFACE":
                    vals["iface"] = ent
                elif key == "FILESYSTEM":
                    vals["filesystem"] = ent or (rest[-1] if rest else "")
                elif key == "TEMP":
                    vals["device"] = ent
                rec.setdefault(block, []).append(vals)
            else:
                rec.setdefault(block, {}).update(vals)
        else:
            hit = _match_block(rest)
            cur = (*hit, rest) if hit else None

    if not samples:
        return None
    stats = [samples[k] for k in sorted(samples)]
    if len(stats) > 1:
        a, b = stats[0]["timestamp"]["time"], stats[1]["timestamp"]["time"]
        iv = _secs(b) - _secs(a)
        for s in stats:
            s["timestamp"]["interval"] = iv if iv > 0 else 600
    return {"sysstat": {"hosts": [{
        "nodename": nodename, "sysname": sysname, "release": release, "machine": machine,
        "number-of-cpus": int(ncpu), "file-date": date, "file-utc-time": "00:00:00",
        "timezone": "", "restarts": [{"boot": r} for r in restarts], "statistics": stats}]}}


def _secs(hhmmss):
    p = [int(x) for x in hhmmss.split(":")]
    return p[0] * 3600 + p[1] * 60 + (p[2] if len(p) > 2 else 0)


# ---------------------------------------------------------------- discovery

def _looks_binary(p):
    try:
        with p.open("rb") as fh:
            head = fh.read(8)
        return b"\x00" in head and not head.startswith(b"{")
    except OSError:
        return False


def _from_binary(p, log):
    """Binary saDD only yields to sadf, and sadf must match the file's major version."""
    if not shutil.which("sadf"):
        log(f"skip {p.name}: binary sar file and no sadf on this machine to decode it")
        return None
    try:
        out = subprocess.run(["sadf", "-j", "--", "-A", str(p)], capture_output=True,
                             text=True, timeout=120)
        if out.returncode != 0 or not out.stdout.strip():
            log(f"skip {p.name}: sadf refused it ({(out.stderr or '').strip()[:90]})")
            return None
        return json.loads(out.stdout)
    except Exception as e:
        log(f"skip {p.name}: {type(e).__name__} {e}")
        return None


def read_one(p, log=print):
    """One file -> sadf-shaped doc, whatever form it arrived in."""
    try:
        if p.suffix.lower() == ".json" or (not _looks_binary(p) and p.read_bytes()[:1] == b"{"):
            doc = json.loads(p.read_text())
            return doc if "sysstat" in doc else None
    except Exception:
        pass
    if _looks_binary(p):
        return _from_binary(p, log)
    try:
        return parse_sar_text(p.read_text(errors="replace"))
    except Exception as e:
        log(f"skip {p.name}: {type(e).__name__} {e}")
        return None


SKIP_DIRS = {".git", "__pycache__", "node_modules"}
SKIP_SUFFIX = {".gz", ".bz2", ".xz", ".zst", ".png", ".jpg", ".pdf", ".so", ".ko"}


def walk(root, log=print):
    """Every plausible sar artefact under a directory, cheapest checks first."""
    out = []
    for p in sorted(Path(root).rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        if any(d in SKIP_DIRS for d in p.parts):
            continue
        if p.suffix.lower() in SKIP_SUFFIX:
            continue
        try:
            if p.stat().st_size > 200 * 1024 * 1024 or p.stat().st_size < 64:
                continue
        except OSError:
            continue
        name = p.name.lower()
        likely = (re.match(r"^sar?\d{2}$", name) or name.endswith(".json")
                  or "sar" in name or "sa" == name[:2])
        doc = read_one(p, log)
        if doc:
            out.append((p, doc))
        elif likely:
            log(f"skip {p.name}: did not look like sar output")
    return out


def collect(src, log=print):
    """A tarball, zip, directory or single file -> [(source_name, sadf doc)], any number of hosts."""
    src = Path(src)
    if src.is_dir():
        return [(str(p.relative_to(src)), d) for p, d in walk(src, log)]
    if tarfile.is_tarfile(src):
        with tempfile.TemporaryDirectory() as td:
            with tarfile.open(src) as tf:
                members = [m for m in tf.getmembers() if m.isfile()]
                log(f"{src.name}: {len(members)} files in archive")
                _safe_extract(tf, td, members)
            return [(str(p.relative_to(td)), d) for p, d in walk(td, log)]
    if zipfile.is_zipfile(src):
        with tempfile.TemporaryDirectory() as td:
            with zipfile.ZipFile(src) as zf:
                zf.extractall(td)
            return [(str(p.relative_to(td)), d) for p, d in walk(td, log)]
    doc = read_one(src, log)
    return [(src.name, doc)] if doc else []


def _safe_extract(tf, dest, members):
    """Never write outside the extraction directory, whatever the archive claims."""
    base = Path(dest).resolve()
    safe = []
    for m in members:
        target = (base / m.name).resolve()
        if base in target.parents or target == base:
            safe.append(m)
    tf.extractall(dest, members=safe)
