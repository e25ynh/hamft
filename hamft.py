#!/usr/bin/env python3
"""hamft - WSJT-X QSO logger over UDP (receive only; nothing here transmits, no CAT, no PTT).

WSJT-X sends a "Logged ADIF" UDP message when you log a QSO (after RR73 / 73).  hamft listens on
UDP 2237 (and 2338 for the raw ADIF broadcast), stores each QSO in ~/.hamft/log.adi and shows the log
on a small web page: http://127.0.0.1:8737      Standard library only - no pip install needed.
"""
import argparse, datetime, json, math, os, queue, re, socket, struct, sys, threading, time, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

VERSION = "hamft 0.5 (log only)"
HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
DATA = os.path.expanduser("~/.hamft")
LOG_FILE = os.path.join(DATA, "log.adi")
BAND_DIR = os.path.join(DATA, "by_band")
DELETED_FILE = os.path.join(DATA, "deleted.adi")
CTY_FILE = os.path.join(HERE, "cty.dat")
BAND_ORDER = ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m", "2m", "70cm"]
EDGES = [(1.8, 2.0, "160m"), (3.5, 4.0, "80m"), (5.3, 5.5, "60m"), (7.0, 7.3, "40m"), (10.1, 10.15, "30m"),
         (14.0, 14.35, "20m"), (18.068, 18.168, "17m"), (21.0, 21.45, "15m"), (24.89, 24.99, "12m"),
         (28.0, 29.7, "10m"), (50.0, 54.0, "6m"), (144.0, 148.0, "2m"), (430.0, 440.0, "70cm")]


def band_of(mhz):
    for lo, hi, n in EDGES:
        if lo <= mhz <= hi:
            return n
    return ""


def grid_ll(g):
    g = (g or "").upper()
    if not re.fullmatch(r"[A-R]{2}[0-9]{2}([A-X]{2})?", g):
        return None
    lon = (ord(g[0]) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1]) - 65) * 10 - 90 + int(g[3])
    if len(g) >= 6:
        lon += (ord(g[4]) - 65) / 12 + 1 / 24
        lat += (ord(g[5]) - 65) / 24 + 1 / 48
    else:
        lon += 1
        lat += .5
    return lat, lon


def dist_km(g1, g2):
    a, b = grid_ll(g1), grid_ll(g2)
    if not a or not b:
        return None
    k = math.pi / 180
    h = math.sin((b[0] - a[0]) * k / 2) ** 2 + math.cos(a[0] * k) * math.cos(b[0] * k) * math.sin((b[1] - a[1]) * k / 2) ** 2
    return round(2 * 6371 * math.asin(math.sqrt(h)))


# ----------------------------------------------------------------- country (cty.dat by AD1C, country-files.com)
class Cty:
    """call sign -> country.  Longest-prefix match on cty.dat (exact '=CALL' entries win)."""

    def __init__(self, path):
        self.pref, self.exact, self.ent = {}, {}, []
        try:
            txt = open(path, encoding="latin-1").read()
        except OSError:
            return
        for block in txt.split(";"):
            head, _, rest = block.strip().partition("\n")
            parts = [x.strip() for x in head.split(":")]
            if len(parts) < 8:
                continue
            ent = {"name": parts[0], "cq": parts[1], "cont": parts[3]}
            self.ent.append(ent)
            for tok in re.split(r"[,\s]+", (parts[7] and "" or "") + rest.replace("\n", " ")):
                tok = tok.strip()
                if not tok:
                    continue
                e = ent
                m = re.search(r"\((\d+)\)", tok)
                if m:
                    e = dict(ent, cq=m.group(1))
                m = re.search(r"\{([A-Z]{2})\}", tok)
                if m:
                    e = dict(e, cont=m.group(1))
                tok = re.sub(r"[\(\[<{~].*$", "", tok)
                if tok.startswith("="):
                    self.exact[tok[1:]] = e
                elif tok:
                    self.pref[tok] = e
            primary = parts[7].lstrip("*")
            if primary and primary not in self.pref:
                self.pref[primary] = ent

    def _lookup(self, call):
        if call in self.exact:
            return self.exact[call]
        for n in range(len(call), 0, -1):
            e = self.pref.get(call[:n])
            if e:
                return e
        return None

    def find(self, call):
        call = (call or "").upper().strip()
        if not call or not self.pref:
            return None
        if "/" in call:
            parts = [x for x in call.split("/") if x]
            junk = {"P", "M", "MM", "AM", "QRP", "A", "B", "LH", "LGT", "R", "T"}
            parts = [x for x in parts if x not in junk and not x.isdigit() or len(parts) == 1]
            if not parts:
                return None
            if len(parts) > 1:
                parts.sort(key=len)        # the shorter piece is the prefix (DL/W1AW, KH6/W1AW)
                for x in parts:
                    e = self._lookup(x) if (x in self.exact or len(x) <= 4) else None
                    if e:
                        return e
                return self._lookup(parts[-1])
            call = parts[0]
        return self._lookup(call)


CTY = Cty(CTY_FILE)


# ----------------------------------------------------------------- ADIF
def parse_adif(text):
    out = []
    m = re.search(r"<eoh>", text, re.I)
    i = m.end() if m else 0
    cur, has = {}, False
    rx = re.compile(r"<([A-Za-z0-9_]+)(?::(\d+))?(?::[A-Za-z])?>")
    while True:
        m = rx.search(text, i)
        if not m:
            break
        name = m.group(1).upper()
        i = m.end()
        if name == "EOR":
            if has:
                out.append(cur)
            cur, has = {}, False
            continue
        if name == "EOH":
            cur, has = {}, False
            continue
        n = int(m.group(2)) if m.group(2) else 0
        cur[name] = text[i:i + n]
        i += n
        has = True
    return out


def norm_qso(f):
    d = re.sub(r"\D", "", f.get("QSO_DATE", ""))
    t0 = re.sub(r"\D", "", f.get("TIME_ON", ""))
    call = f.get("CALL", "").strip().upper()
    if len(d) != 8 or not call:
        return None
    t = (t0 + "000000")[:6]
    try:
        dt = datetime.datetime(int(d[:4]), int(d[4:6]), int(d[6:8]), int(t[:2]), int(t[2:4]), int(t[4:6]),
                               tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    mode = (f.get("SUBMODE") or f.get("MODE") or "").upper()
    try:
        freq = float(f.get("FREQ", "0"))
    except ValueError:
        freq = 0.0
    band = (f.get("BAND") or band_of(freq)).lower()
    return {"id": "|".join([call, d, t, band, mode]), "t": int(dt.timestamp() * 1000), "call": call,
            "band": band, "mode": mode, "freq": freq, "rs": f.get("RST_SENT", ""), "rr": f.get("RST_RCVD", ""),
            "grid": f.get("GRIDSQUARE", "").upper(), "note": f.get("COMMENT", ""),
            "my": f.get("MY_GRIDSQUARE", "").upper(), "name": f.get("NAME", ""), "raw": f}


def adif_record(f):
    keep = ["CALL", "GRIDSQUARE", "MODE", "SUBMODE", "RST_SENT", "RST_RCVD", "QSO_DATE", "TIME_ON", "QSO_DATE_OFF",
            "TIME_OFF", "BAND", "FREQ", "STATION_CALLSIGN", "MY_GRIDSQUARE", "TX_PWR", "COMMENT", "NAME", "OPERATOR", "COUNTRY"]
    s = ""
    for k in keep:
        v = f.get(k)
        if v:
            s += f"<{k.lower()}:{len(v.encode('utf-8'))}>{v} "
    return s + "<eor>\n"


# ----------------------------------------------------------------- app state
class Hub:
    def __init__(self):
        self.qs, self.lock = [], threading.Lock()

    def add(self):
        q = queue.Queue(maxsize=50)
        with self.lock:
            self.qs.append(q)
        return q

    def remove(self, q):
        with self.lock:
            if q in self.qs:
                self.qs.remove(q)

    def send(self, ev, data):
        m = f"event: {ev}\ndata: {json.dumps(data)}\n\n"
        with self.lock:
            for q in self.qs:
                try:
                    q.put_nowait(m)
                except queue.Full:
                    pass


class App:
    def __init__(self, args):
        os.makedirs(DATA, exist_ok=True)
        self.args = args
        self.hub = Hub()
        self.lock = threading.Lock()
        self.qsos = {}                       # id -> qso
        self.udp = {"packets": 0, "last": 0, "status": None, "logged": 0, "ports": {}}
        self.pstat = {}                      # port -> {"state", "packets", "last"}
        self.my_grid = (args.grid or "").upper()
        if os.path.exists(LOG_FILE):
            for f in parse_adif(open(LOG_FILE, encoding="utf-8", errors="replace").read()):
                q = norm_qso(f)
                if q:
                    self.qsos[q["id"]] = q
        self.write_band_files()

    def ingest_adif(self, txt, src="udp"):
        n = 0
        for f in parse_adif(txt):
            q = norm_qso(f)
            if not q:
                continue
            with self.lock:
                if q["id"] in self.qsos:
                    continue
                self.qsos[q["id"]] = q
                with open(LOG_FILE, "a", encoding="utf-8") as fh:
                    fh.write(adif_record(f))
            n += 1
            self.write_band_files(q["band"])
            self.udp["logged"] += 1
            print(f"[hamft] logged {q['call']} {q['band']} {q['mode']}")
            self.hub.send("qso", {"id": q["id"]})
        return n

    def rewrite_log(self):
        """rewrite the master log from memory (atomic)"""
        tmp = LOG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for q in sorted(self.qsos.values(), key=lambda x: x["t"]):
                fh.write(adif_record(q["raw"]))
        os.replace(tmp, LOG_FILE)

    def delete(self, ids):
        """remove QSOs; they are copied to ~/.hamft/deleted.adi first, and the last batch can be undone"""
        with self.lock:
            gone = [self.qsos[i] for i in ids if i in self.qsos]
            if not gone:
                return 0
            with open(DELETED_FILE, "a", encoding="utf-8") as fh:
                for q in gone:
                    fh.write(adif_record(q["raw"]))
            for q in gone:
                del self.qsos[q["id"]]
            self.rewrite_log()
            self.write_band_files(sorted({q["band"] for q in gone}))
            self.last_deleted = gone
        print(f"[hamft] deleted {len(gone)} QSO(s)")
        self.hub.send("qso", {"id": ""})
        return len(gone)

    def undo(self):
        with self.lock:
            back = getattr(self, "last_deleted", [])
            if not back:
                return 0
            for q in back:
                self.qsos[q["id"]] = q
            self.rewrite_log()
            self.write_band_files(sorted({q["band"] for q in back}))
            self.last_deleted = []
        print(f"[hamft] restored {len(back)} QSO(s)")
        self.hub.send("qso", {"id": ""})
        return len(back)

    def write_band_files(self, only=None):
        """one ADIF file per band in ~/.hamft/by_band/ (rebuilt from the master log)"""
        try:
            os.makedirs(BAND_DIR, exist_ok=True)
            bands = {q["band"] for q in self.qsos.values() if q["band"]}
            for b in ([only] if isinstance(only, str) else only or sorted(bands)):
                if not b:
                    continue
                fp = os.path.join(BAND_DIR, f"{b}.adi")
                if b in bands:
                    with open(fp, "w", encoding="utf-8") as fh:
                        fh.write(self.adif_text(b))
                elif os.path.exists(fp):
                    os.remove(fp)
        except OSError as e:
            print("[hamft] cannot write band files:", e, file=sys.stderr)

    def grid(self):
        st = self.udp["status"] or {}
        return self.my_grid or st.get("grid") or ""

    def rows(self):
        mg = self.grid()
        allq = sorted(self.qsos.values(), key=lambda x: -x["t"])
        seen_call, first = set(), {}
        for q in sorted(self.qsos.values(), key=lambda x: x["t"]):       # first contact with each call
            first.setdefault(q["call"], q["id"])
        out = []
        for q in allq:
            r = dict(q)
            r.pop("raw", None)
            r["km"] = dist_km(q.get("my") or mg, q["grid"]) if q["grid"] else None
            r["new"] = first.get(q["call"]) == q["id"]
            r["n"] = sum(1 for x in self.qsos.values() if x["call"] == q["call"])
            e = CTY.find(q["call"])
            r["country"] = e["name"] if e else ""
            r["cont"] = e["cont"] if e else ""
            out.append(r)
        return out

    def state(self):
        rows = self.rows()
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        nt = sum(1 for r in rows if datetime.datetime.fromtimestamp(r["t"] / 1000, datetime.timezone.utc).strftime("%Y%m%d") == today)
        u = dict(self.udp)
        bands = {}
        for r in rows:
            b = bands.setdefault(r["band"] or "?", {"qso": 0, "calls": set(), "countries": set()})
            b["qso"] += 1
            b["calls"].add(r["call"])
            if r["country"]:
                b["countries"].add(r["country"])
        order = {b: i for i, b in enumerate(BAND_ORDER)}
        blist = [{"band": k, "qso": v["qso"], "calls": len(v["calls"]), "countries": len(v["countries"])}
                 for k, v in sorted(bands.items(), key=lambda kv: order.get(kv[0], 99))]
        return {"version": VERSION, "now": int(time.time() * 1000), "udp": u, "my_grid": self.grid(),
                "total": len(rows), "today": nt, "calls": len({r["call"] for r in rows}),
                "countries": len({r["country"] for r in rows if r["country"]}), "bands": blist,
                "rows": rows[:1000], "log_file": LOG_FILE, "band_dir": BAND_DIR,
                "ports": [self.args.udp_port, self.args.adif_port], "pstat": self.pstat,
                "cty": bool(CTY.pref)}

    def export_adif(self, band=None):
        return self.adif_text(band)

    def adif_text(self, band=None):
        s = "hamft export\n<adif_ver:5>3.1.0\n<programid:5>hamft\n<EOH>\n"
        for q in sorted(self.qsos.values(), key=lambda x: x["t"]):
            if band and q["band"] != band:
                continue
            e = CTY.find(q["call"])
            d = datetime.datetime.fromtimestamp(q["t"] / 1000, datetime.timezone.utc)
            f = {"CALL": q["call"], "GRIDSQUARE": q["grid"], "MODE": "MFSK" if q["mode"] == "FT4" else q["mode"],
                 "SUBMODE": "FT4" if q["mode"] == "FT4" else "", "RST_SENT": q["rs"], "RST_RCVD": q["rr"],
                 "QSO_DATE": d.strftime("%Y%m%d"), "TIME_ON": d.strftime("%H%M%S"), "BAND": q["band"],
                 "FREQ": f"{q['freq']:.6f}" if q["freq"] else "", "COMMENT": q["note"], "MY_GRIDSQUARE": q["my"],
                 "COUNTRY": e["name"] if e else ""}
            s += adif_record(f)
        return s


# ----------------------------------------------------------------- WSJT-X UDP
class QS:
    def __init__(self, b, p=0):
        self.b, self.p = b, p

    def u32(self):
        v = struct.unpack_from(">I", self.b, self.p)[0]
        self.p += 4
        return v

    def u64(self):
        v = struct.unpack_from(">Q", self.b, self.p)[0]
        self.p += 8
        return v

    def bool(self):
        v = self.b[self.p] != 0
        self.p += 1
        return v

    def utf8(self):
        n = self.u32()
        if n == 0xFFFFFFFF:
            return ""
        s = self.b[self.p:self.p + n].decode("utf-8", "replace")
        self.p += n
        return s


def handle_wsjtx_packet(app, data):
    if len(data) < 12 or struct.unpack_from(">I", data, 0)[0] != 0xADBCCBDA:
        return
    q = QS(data, 4)
    q.u32()
    typ = q.u32()
    q.utf8()
    app.udp["packets"] += 1
    app.udp["last"] = int(time.time() * 1000)
    if typ == 1:     # status: shown in the header, also tells us your own locator
        dial = q.u64() / 1e6
        mode = q.utf8()
        dx = q.utf8()
        q.utf8(); q.utf8()
        tx_en = q.bool(); tx = q.bool(); dec = q.bool()
        q.u32(); q.u32()
        de_call = q.utf8(); de_grid = q.utf8()
        dx_grid = q.utf8() if q.p < len(data) else ""
        app.udp["status"] = {"dial": dial, "mode": mode, "band": band_of(dial), "dx": dx, "dx_grid": dx_grid,
                             "tx": tx, "call": de_call, "grid": de_grid}
        app.hub.send("status", app.udp["status"])
    elif typ == 12:  # a QSO was logged in WSJT-X
        adif = q.utf8()
        app.ingest_adif(adif if re.search(r"<eoh>", adif, re.I) else "<EOH>" + adif)


def udp_loop(app, port, kind):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    try:
        s.bind(("127.0.0.1", port))
        app.pstat[str(port)] = {"state": "listening", "packets": 0, "last": 0, "kind": kind}
    except OSError as e:
        app.pstat[str(port)] = {"state": f"error: {e}", "packets": 0, "last": 0, "kind": kind}
        print(f"[hamft] cannot listen on UDP {port}: {e}", file=sys.stderr)
        return
    while True:
        try:
            data, _ = s.recvfrom(65535)
        except OSError:
            return
        ps = app.pstat[str(port)]
        ps["packets"] += 1
        ps["last"] = int(time.time() * 1000)
        try:
            if kind == "wsjtx":
                handle_wsjtx_packet(app, data)
            else:
                txt = data.decode("utf-8", "replace")
                app.udp["packets"] += 1
                app.udp["last"] = int(time.time() * 1000)
                if "<eor>" in txt.lower():
                    app.ingest_adif(txt if re.search(r"<eoh>", txt, re.I) else "<EOH>" + txt)
        except Exception as e:
            print("[hamft] udp parse error:", e, file=sys.stderr)


# ----------------------------------------------------------------- HTTP
def make_handler(app):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, b, ctype, extra=None):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path == "/api/state":
                return self._send(json.dumps(app.state()).encode(), "application/json")
            if path == "/api/export.adi":
                band = re.sub(r"[^0-9a-z]", "", dict(x.split("=", 1) for x in query.split("&") if "=" in x).get("band", ""))
                return self._send(app.export_adif(band or None).encode(), "text/plain; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="hamft{"-" + band if band else ""}.adi"'})
            if path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = app.hub.add()
                try:
                    self.wfile.write(b"retry: 2000\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            s = q.get(timeout=10)
                        except queue.Empty:
                            s = ": ping\n\n"
                        self.wfile.write(s.encode())
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    app.hub.remove(q)
                return
            if path == "/":
                path = "/index.html"
            fp = os.path.normpath(os.path.join(WEB, path.lstrip("/")))
            if not fp.startswith(WEB) or not os.path.isfile(fp):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(open(fp, "rb").read(), "text/html; charset=utf-8" if fp.endswith(".html") else "application/octet-stream")

        def do_POST(self):
            if self.headers.get("X-Hamft") != "1":       # a web page from another site cannot add this header
                return self._send(b'{"error":"forbidden"}', "application/json")
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                d = {}
            if self.path == "/api/delete":
                ids = [i for i in d.get("ids", []) if isinstance(i, str)][:2000]
                return self._send(json.dumps({"deleted": app.delete(ids)}).encode(), "application/json")
            if self.path == "/api/undo":
                return self._send(json.dumps({"restored": app.undo()}).encode(), "application/json")
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return H


def main():
    ap = argparse.ArgumentParser(description="hamft - WSJT-X QSO logger over UDP (receive only)")
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to open from a phone (no password!)")
    ap.add_argument("--port", type=int, default=8737, help="web page port")
    ap.add_argument("--udp-port", type=int, default=2237, help="WSJT-X UDP Server port")
    ap.add_argument("--adif-port", type=int, default=2338, help="WSJT-X 'logged ADIF' broadcast port")
    ap.add_argument("--grid", help="your locator for distances (default: taken from WSJT-X)")
    ap.add_argument("--no-browser", action="store_true", help="do not open the web page automatically")
    args = ap.parse_args()
    page = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}/"
    app = App(args)
    try:
        srv = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    except OSError:
        # port busy: most likely hamft itself is already running -> just show the page
        try:
            import urllib.request
            urllib.request.urlopen(page + "api/state", timeout=2).read(1)
            print(f"hamft is already running: {page}")
            if not args.no_browser:
                webbrowser.open(page)
            return
        except Exception:
            sys.exit(f"web port {args.port} is used by another program (use --port to pick another)")
    threading.Thread(target=udp_loop, args=(app, args.udp_port, "wsjtx"), daemon=True).start()
    threading.Thread(target=udp_loop, args=(app, args.adif_port, "adif"), daemon=True).start()
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(page)).start()
    print(f"{VERSION}\n  web page : http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}\n"
          f"  WSJT-X UDP: {args.udp_port} (status + logged QSO), {args.adif_port} (logged ADIF)\n  log file : {LOG_FILE}\n  per band : {BAND_DIR}\n  Ctrl+C to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("bye")


if __name__ == "__main__":
    main()
