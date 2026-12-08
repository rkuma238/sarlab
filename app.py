#!/usr/bin/env python3
"""SAR Lab: a deep-dive dashboard for Unix system activity data.

Point it at whatever you have. A tarball of sar files collected from a fleet, a directory, or a
single file; `sar -A` plain text, `sadf -j` JSON, or binary saDD (decoded with sadf if present).
Any number of hosts. Every clock is normalised to UTC so the hosts share one hour-of-day axis.

    python3 app.py collection.tar.gz
    python3 app.py /var/log/sa
    python3 app.py day.json
    python3 app.py bundle.tar.gz --tz Asia/Kolkata    # for text captures that carry no zone

Everything is computed locally. Nothing is uploaded."""
import json
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sarlab import analyze as A, parse as P   # noqa: E402

ROOT = Path(__file__).resolve().parent
PORT = 8820
DATA = {"doc": None, "path": None, "error": None, "label": ""}
LOCK = threading.Lock()


def load(path, label="", tz=None, log=print):
    with LOCK:
        try:
            DATA["doc"] = P.load_collection(path, assume_tz=tz, log=log)
            DATA["path"], DATA["label"], DATA["error"] = str(path), label, None
        except Exception as e:
            DATA["doc"], DATA["error"] = None, f"{type(e).__name__}: {e}"
    return DATA["error"]


def doc():
    if DATA["doc"] is None:
        raise RuntimeError(DATA["error"] or "no sar data loaded")
    return DATA["doc"]


def ints(q, n):
    """Window bounds from the query string, defaulting to the whole capture."""
    try:
        i0 = int(q.get("i0", [0])[0])
    except ValueError:
        i0 = 0
    try:
        i1 = int(q.get("i1", [n - 1])[0])
    except ValueError:
        i1 = n - 1
    return i0, i1


def _host(q):
    """Endpoints that work on one capture take ?host=; default to the first."""
    c = doc()
    name = q.get("host", [""])[0]
    hosts = c["hosts"]
    return hosts.get(name) or next(iter(hosts.values()))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT / "web"), **k)

    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/export":
                # A standalone copy: the same page, with everything it fetches on boot inlined so
                # the file works with no server, no network and no sar tooling at the other end.
                c = doc()
                m = dict(c["meta"])
                m["hosts"] = {h: {"ncpu": d["meta"]["ncpu"], "release": d["meta"]["release"],
                                  "sysname": d["meta"]["sysname"], "machine": d["meta"]["machine"],
                                  "days": len(d["meta"]["dates"]), "samples": d["meta"]["samples"],
                                  "tz": d["meta"].get("tz", "UTC"),
                                  "tz_converted": d["meta"].get("tz_converted", False),
                                  "disks": d["meta"]["disks"], "ifaces": d["meta"]["ifaces"]}
                              for h, d in c["hosts"].items()}
                embed = {"status": {"ok": True, "meta": m, "source": Path(DATA["path"]).name,
                                    "components": list(A.COMPONENT), "label": DATA["label"]},
                         "panels": A.panels(c), "top": A.top(c, limit=300),
                         "trend": A.trend(c), "events": A.events(c, cols=m["samples"])}
                page = (ROOT / "web" / "index.html").read_text()
                tag = ("<script>window.__SAR_EMBED__="
                       + json.dumps(embed, default=str).replace("</", "<\\/")
                       + ";</script>\n")
                page = page.replace("<body>", "<body>\n" + tag, 1)
                body = page.encode()
                stamp = (m["dates"][0] + "_" + m["dates"][-1]) if m.get("dates") else "export"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="sarlab-{stamp}.html"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if u.path == "/api/status":
                if DATA["doc"] is None:
                    return self.send_json({"ok": False, "error": DATA["error"] or "no data loaded"})
                c = doc()
                m = dict(c["meta"])
                m["hosts"] = {h: {"ncpu": d["meta"]["ncpu"], "release": d["meta"]["release"],
                                  "sysname": d["meta"]["sysname"], "machine": d["meta"]["machine"],
                                  "days": len(d["meta"]["dates"]), "samples": d["meta"]["samples"],
                                  "tz": d["meta"].get("tz", "UTC"),
                                  "tz_converted": d["meta"].get("tz_converted", False),
                                  "disks": d["meta"]["disks"], "ifaces": d["meta"]["ifaces"],
                                  "files": d["meta"].get("files", [])}
                              for h, d in c["hosts"].items()}
                return self.send_json({"ok": True, "meta": m, "source": Path(DATA["path"]).name,
                                       "components": list(A.COMPONENT), "label": DATA["label"]})
            if u.path == "/api/series":
                d = _host(q)
                return self.send_json({"t": d["series"]["t"],
                                       "series": {k: v for k, v in d["series"].items() if k != "t"}})
            if u.path == "/api/window":
                d = _host(q)
                i0, i1 = ints(q, d["meta"]["samples"])
                return self.send_json(A.window(d, i0, i1))
            if u.path == "/api/breakdown":
                d = _host(q)
                i0, i1 = ints(q, d["meta"]["samples"])
                return self.send_json(A.breakdown(d, q.get("kind", ["cpus"])[0], i0, i1))
            if u.path == "/api/entity":
                d = _host(q)
                i0, i1 = ints(q, d["meta"]["samples"])
                kind, name = q.get("kind", ["cpus"])[0], q.get("name", [""])[0]
                metric = q.get("metric", ["busy"])[0]
                ent = d.get(kind, {}).get(name)
                if ent is None:
                    return self.send_json({"error": f"no {kind} named {name}"}, 404)
                return self.send_json({"name": name, "metric": metric,
                                       "t": d["series"]["t"][i0:i1 + 1],
                                       "v": ent.get(metric, [])[i0:i1 + 1]})
            if u.path == "/api/heat":
                d = _host(q)
                i0, i1 = ints(q, d["meta"]["samples"])
                comps = [c for c in q.get("comp", [""])[0].split(",") if c]
                return self.send_json(A.heat(d, i0, i1, mode=q.get("mode", ["pct"])[0],
                                             cols=int(q.get("cols", [A.TARGET_COLS])[0]),
                                             comps=comps or None, entity=q.get("entity", [""])[0] or None))
            if u.path == "/api/instances":
                dates = [x for x in q.get("dates", [""])[0].split(",") if x]
                ents = [x for x in q.get("entities", [""])[0].split(",") if x]
                hs = [x for x in q.get("hosts", [""])[0].split(",") if x]
                return self.send_json(A.instances(doc(), q.get("metric", ["cpus:busy"])[0],
                                                  mode=q.get("mode", ["pct"])[0],
                                                  dates=dates or None, entities=ents or None,
                                                  hosts=hs or None))
            if u.path == "/api/top":
                dates = [x for x in q.get("dates", [""])[0].split(",") if x]
                hs = [x for x in q.get("hosts", [""])[0].split(",") if x]
                fams = [x for x in q.get("families", [""])[0].split(",") if x]
                return self.send_json(A.top(doc(), limit=int(q.get("limit", [40])[0]),
                                            dates=dates or None, hosts=hs or None,
                                            families=fams or None))
            if u.path == "/api/trend":
                return self.send_json(A.trend(doc()))
            if u.path == "/api/panels":
                return self.send_json(A.panels(doc(), q.get("family", [""])[0] or None))
            if u.path == "/api/metrics":
                return self.send_json({"choices": [{"key": "all", "label": "All percentage metrics", "comp": "overview"}]
                                       + [{"key": k, "label": l, "comp": c} for k, l, c in A.METRIC_CHOICES]})
            if u.path == "/api/events":
                return self.send_json(A.events(doc(), cols=int(q.get("cols", [A.TARGET_COLS])[0])))
            if u.path == "/api/chain":
                d = _host(q)
                i0, i1 = ints(q, d["meta"]["samples"])
                return self.send_json({"chain": A.chain(d, i0, i1)})
            if u.path == "/api/row":
                d = _host(q)
                i0, i1 = ints(q, d["meta"]["samples"])
                key = q.get("key", [""])[0]
                if ":" in key:
                    bucket, name, metric = key.split(":", 2)
                    vals = d.get(bucket, {}).get(name, {}).get(metric, [])
                else:
                    vals = d["series"].get(key, [])
                lab = P.META.get(key, (key, "", 1, True))
                return self.send_json({"key": key, "label": lab[0], "unit": lab[1], "dp": lab[2],
                                       "t": d["series"]["t"][i0:i1 + 1],
                                       "date": d["series"].get("date", [])[i0:i1 + 1],
                                       "v": vals[i0:i1 + 1]})
            if u.path == "/api/correlate":
                d = _host(q)
                i0, i1 = ints(q, d["meta"]["samples"])
                return self.send_json(A.correlate(d, q.get("x", ["iowait"])[0], q.get("y", ["ld1"])[0], i0, i1))
        except Exception as e:
            import traceback
            traceback.print_exc()
            return self.send_json({"error": str(e)}, 500)
        return super().do_GET()


if __name__ == "__main__":
    argv = sys.argv[1:]
    tz = None
    if "--tz" in argv:
        i = argv.index("--tz")
        tz = argv[i + 1] if i + 1 < len(argv) else None
        del argv[i:i + 2]
    args = [a for a in argv if not a.startswith("-")]
    path = Path(args[0]) if args else ROOT / "data" / "collection.tar.gz"
    label = "SAMPLE DATA" if ("sample" in str(path) or path.name == "collection.tar.gz"
                              or path.name == "days") else ""
    if not path.exists():
        sys.exit(f"no such path: {path}\n\n"
                 f"Build the sample collection:  python3 make_tar.py\n"
                 f"Or point it at real data:     python3 app.py /var/log/sa\n"
                 f"                              python3 app.py bundle.tar.gz")
    print(f"reading {path} ...", flush=True)
    err = load(path, label, tz, log=lambda m: print("  " + str(m), flush=True))
    if err:
        sys.exit(f"could not read {path}: {err}")
    m = doc()["meta"]
    print(f"\nSAR Lab: http://localhost:{PORT}", flush=True)
    for h, d in doc()["hosts"].items():
        hm = d["meta"]
        print(f"  {h:<14} {hm['sysname']} {hm['release']:<26} {hm['ncpu']:>3} CPU  "
              f"{len(hm['dates']):>3} days  {hm['samples']:>6} samples  tz={hm.get('tz', 'UTC')}"
              + ("  (converted to UTC)" if hm.get("tz_converted") else ""), flush=True)
    print(f"  {len(m['dates'])} days {m['dates'][0]} → {m['dates'][-1]} UTC · "
          f"{m['samples']:,} samples total" + (f"  [{label}]" if label else ""), flush=True)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
                return                    # a browser tab closed or reloaded: nothing to report
            super().handle_error(request, client_address)
    Server(("127.0.0.1", PORT), Handler).serve_forever()
