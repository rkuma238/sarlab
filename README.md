# SAR Lab

A forensics dashboard for Unix system activity data (`sar` / sysstat), across a fleet.

Point it at whatever you actually have — a tarball of sar files pulled off a dozen machines, a
directory, or a single file — and it works out the rest. Python 3.10+, **no dependencies**, nothing
leaves your machine.

```bash
python3 app.py collection.tar.gz     # a support bundle from many hosts
python3 app.py /var/log/sa           # this machine's sa directory
python3 app.py day.json              # a single sadf -j export
```

Then open <http://localhost:8820>.

## What it accepts

| Form | How it's read |
|---|---|
| `sar -A` **plain text** | Parsed directly — this is what support bundles and cron mail contain |
| `sadf -j` **JSON** | Used as-is |
| Binary `saDD` / `sarDD` | Decoded with `sadf` if this machine has it; skipped with a reason if not |
| `.tar`, `.tar.gz`, `.zip`, a directory, a single file | Walked recursively; non-sar files ignored |

Any number of hosts, any number of days. A line's identity is **host · entity · day**.

### Timezones

Hosts in different zones cannot share an hour-of-day axis, so **every clock is converted to UTC on
load**. `sadf` JSON carries its zone; plain text does not, so pass one if your capture is not UTC:

```bash
python3 app.py bundle.tar.gz --tz Asia/Kolkata
```

The header shows which hosts were converted.

## The one rule the charts obey

**A percentage needs a known denominator.** Only metrics that are a share of something sar actually
knows the size of go on the fixed 0–100 axis:

| Metric | Share of |
|---|---|
| `%user` `%system` `%iowait` `%steal` | total CPU time |
| `%memused` | installed RAM |
| `%swpused` | configured swap |
| `%util` | device busy time |

Everything else — `await` in ms, `majflt/s`, `tps`, `kB/s`, run queue depth — has **no ceiling**, so
it gets its own graph with its own axis. Converting those to a percentage would mean inventing a
capacity that does not exist, and an earlier version of this tool did exactly that. It no longer does.

Dropped packets and interface errors get a third treatment again: they are counters, zero nearly
everywhere, so they are drawn as ticks rather than lines.

## The charts

**Top** leads: every host × entity × metric × day ranked against each other by share of the day spent
above its own abnormal line — the one quantity that compares across units. Beside it, worst host and
worst days.

Then 16 graphs, **all sharing one x axis: hour of day, UTC**, with every day overlaid so a bad day
separates from the band of normal ones.

| Fixed 0–100 axis (real denominator) | Own axis (no ceiling exists) |
|---|---|
| **Utilisation** — CPU, memory, swap, device busy | **Latency** (ms) |
| **Per-CPU utilisation** — balanced, or pinned to one core? | **Fault & I/O rates** (/s) |
| **Per-device utilisation** — which disk is saturated? | **Throughput** (kB/s, disk + network) |
| **Filesystem space & inodes** — the other way a host dies | **Memory composition** (kB) |
| **Page reclaim efficiency** (`%vmeff`) | **Context switching** (/s) |
| **Interrupt time** (`%irq`, `%soft`) | **TCP health** — `retrans/s`, `estres/s` |
| | **Sockets** — `tcp-tw` pile-ups |
| | **CPU clock** (MHz) — throttling |
| | **Kernel tables**, **Run queue** (count) |

- **Dropped packets & errors** — ticks, not lines, with the resolution caveat stated
- **Day over day** — the one chart with **date** on x, because a slow leak is invisible in a
  24-hour overlay and obvious as a slope

Three of these answer questions nothing else on the page can: a filesystem with free blocks and no
**inodes** is full; **`retrans/s`** shows a sick network while throughput looks fine; and **MHz**
catches throttling, the one failure where `%busy` stays flat and everything still gets slower.

`bread/s` and `bwrtn/s` are 512-byte sectors; they are halved into kB before sharing the throughput
axis with the network, or disk would read twice its true size.

## Filtering

Calendar (click any day), host, CPU0…CPUn, device, interface, subsystem, and free text. They
combine, so `db01 + CPU0 + 2026-12-01` isolates exactly one line. Click any legend entry to isolate
a series; click a line or table row to highlight it everywhere.

## Layout

| Path | What it is |
|---|---|
| `app.py` | server + JSON API, bound to localhost |
| `sarlab/ingest.py` | tar/zip/dir walker, `sar -A` text parser, sadf bridge |
| `sarlab/parse.py` | → columnar series, per-CPU/device/interface, UTC normalisation, multi-host splice |
| `sarlab/analyze.py` | unit families, percentile baselines, thresholds, trend, correlation |
| `web/index.html` | the whole front end — canvas charts, no libraries |
| `make_sample.py`, `make_tar.py` | generate the synthetic sample collection |

Thresholds live in `TH` at the top of `sarlab/analyze.py`. The shipped values are generic — edit
them to match what is normal for your fleet.

## About the sample data

`data/collection.tar.gz` is **modelled, not measured**. `make_tar.py` generates three hosts over 14
days in real `sar -A` text format: `web01` with a memory leak that ends in swap, `db01` with a
heavy nightly batch, `app02` healthy. One night the batch overruns. It exists so the drill-downs
have something true to find; it is not a capture of any real machine. Replace it with a real
collection and it is gone.

The text parser is verified by round trip — a generated day rendered to `sar -A` text and parsed
back recovers every field exactly.
