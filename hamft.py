#!/usr/bin/env python3
"""hamft - FT8/FT4 receive display (RX only, no PTT, no CAT).

Decoder  : ft8_lib by Karlis Goba (MIT licence, see ft8_lib/LICENSE), run as a subprocess.
Display  : small web page served on http://127.0.0.1:8737
Sources  : built-in decoder (sound card -> ft8_lib)  or  WSJT-X UDP (port 2237)
Log      : wsjtx_log.adi of WSJT-X (read only) + live "logged ADIF" UDP messages
Nothing here transmits.  No WSJT-X / GPL code is used.
"""
import argparse, base64, datetime, glob, json, math, os, queue, random, re, socket, struct
import subprocess, sys, tempfile, threading, time, wave
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import numpy as np

VERSION = "hamft 0.1"
HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
DEC_DIR = os.path.join(HERE, "ft8_lib")
DEC_BIN = os.path.join(DEC_DIR, "decode_ft8")
GEN_BIN = os.path.join(DEC_DIR, "gen_ft8")
DEMO_DIR = os.path.join(HERE, "demo_wav")
DATA = os.path.expanduser("~/.hamft")
SR = 12000

BANDS = ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m"]
DIAL = {  # MHz, usual FT8 / FT4 dial frequencies (USB, data mode)
    "160m": (1.840, 1.840), "80m": (3.573, 3.575), "60m": (5.357, 5.357), "40m": (7.074, 7.0475),
    "30m": (10.136, 10.140), "20m": (14.074, 14.080), "17m": (18.100, 18.104),
    "15m": (21.074, 21.140), "12m": (24.915, 24.919), "10m": (28.074, 28.180), "6m": (50.313, 50.318)}
EDGES = [(1.8, 2.0, "160m"), (3.5, 4.0, "80m"), (5.3, 5.5, "60m"), (7.0, 7.3, "40m"), (10.1, 10.15, "30m"),
         (14.0, 14.35, "20m"), (18.068, 18.168, "17m"), (21.0, 21.45, "15m"), (24.89, 24.99, "12m"),
         (28.0, 29.7, "10m"), (50.0, 54.0, "6m"), (144.0, 148.0, "2m"), (430.0, 440.0, "70cm")]

DEFAULTS = {"call": "E25YNH", "grid": "OK02LT", "band": "20m", "mode": "FT8", "source": "builtin",
            "audio": "", "log_path": "", "udp_port": 2237, "adif_port": 2338}


def band_of(mhz):
    for lo, hi, n in EDGES:
        if lo <= mhz <= hi:
            return n
    return ""


# ----------------------------------------------------------------- locator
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


# ----------------------------------------------------------------- messages
CALL_RE = re.compile(r"^(?:[A-Z0-9]{1,3}/)?[A-Z0-9]{1,2}[0-9][A-Z0-9]{0,3}[A-Z](?:/[A-Z0-9]{1,4})?$")
GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}$")
NOT_CALL = {"CQ", "DX", "RR73", "RRR", "73", "QRZ", "DE"}


def parse_msg(msg):
    """-> dict(call=sender, to=addressee, grid=grid or '', cq=bool)"""
    toks = msg.replace("<", "").replace(">", "").split()
    out = {"call": "", "to": "", "grid": "", "cq": False}
    if not toks:
        return out
    if toks[0] == "CQ":
        out["cq"] = True
        rest = toks[1:]
        if len(rest) >= 2 and re.fullmatch(r"[A-Z]{1,4}|[0-9]{3}", rest[0]) and rest[0] not in NOT_CALL:
            rest = rest[1:]
        elif rest and rest[0] == "DX":
            rest = rest[1:]
        if rest and CALL_RE.match(rest[0]) and rest[0] not in NOT_CALL:
            out["call"] = rest[0]
        if len(rest) > 1 and GRID_RE.match(rest[-1]) and rest[-1] != "RR73":
            out["grid"] = rest[-1]
        return out
    if len(toks) >= 2:
        if CALL_RE.match(toks[0]) and toks[0] not in NOT_CALL:
            out["to"] = toks[0]
        if CALL_RE.match(toks[1]) and toks[1] not in NOT_CALL:
            out["call"] = toks[1]
        if len(toks) >= 3 and GRID_RE.match(toks[2]) and toks[2] != "RR73":
            out["grid"] = toks[2]
    return out


# ----------------------------------------------------------------- ADIF
def parse_adif(text):
    out = []
    m = re.search(r"<eoh>", text, re.I)
    pos = m.end() if m else 0
    cur, has = {}, False
    i = pos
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
    return {"id": "|".join([call, d, t[:4], band, mode]), "t": int(dt.timestamp() * 1000), "call": call,
            "band": band, "mode": mode, "freq": freq, "rs": f.get("RST_SENT", ""), "rr": f.get("RST_RCVD", ""),
            "grid": f.get("GRIDSQUARE", "").upper(), "note": f.get("COMMENT", ""), "my": f.get("MY_GRIDSQUARE", "")}


def default_log_path():
    for p in ("~/Library/Application Support/WSJT-X/wsjtx_log.adi", "~/.local/share/WSJT-X/wsjtx_log.adi",
              "~/AppData/Local/WSJT-X/wsjtx_log.adi"):
        p = os.path.expanduser(p)
        if os.path.exists(p):
            return p
    return ""


# ----------------------------------------------------------------- DSP helpers
def tones_for(msg, mode, freq=1000):
    """re-encode a decoded message with ft8_lib's gen_ft8 -> tone list (None if it cannot be encoded)"""
    if "<" in msg or not os.path.exists(GEN_BIN):
        return None
    fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="hamft_t_")
    os.close(fd)
    try:
        r = subprocess.run([GEN_BIN, msg, tmp, str(freq)] + (["-ft4"] if mode == "FT4" else []),
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    m = re.search(r"FSK tones:\s*([0-7]+)", r.stdout)
    return [int(c) for c in m.group(1)] if m else None


def measure_snr(x, f0, t0, tones, mode):
    """SNR (dB, 2500 Hz reference bandwidth) from the known tone sequence of a decoded message.
    signal: energy in the tone that was sent (frequency/time refined a little);
    noise : energy of neighbouring frequencies (75..250 Hz away) in the same symbol windows.
    Checked against WSJT-X's own SNR on real recordings: mean error about -0.3 dB, spread about 4 dB.
    Returns (snr, f_best, t_best) or None."""
    if mode == "FT8":
        T, nt, k0, k1, nlo, nhi = 0.16, 8, 0, len(tones), (-40, -10), (18, 48)
    else:
        T, nt, k0, k1, nlo, nhi = 0.048, 4, 1, len(tones) - 1, (-12, -4), (8, 16)   # skip the two ramp symbols
    n = int(round(T * SR))
    tn = np.arange(n) / SR
    sym = np.array(tones[k0:k1])
    ns = len(sym)
    best = None
    for df in np.arange(-3.0, 3.01, 1.0):
        f = f0 + df
        ref = np.exp(-2j * np.pi * (f + (1 / T) * np.arange(nt))[:, None] * tn[None, :]).astype(np.complex64)
        for dt in np.arange(-0.08, 0.081, 0.02):
            st0 = t0 + dt + k0 * T
            i0 = max(0, int(math.ceil(-st0 / T)))                        # signal may start before / end after the slot:
            i1 = min(ns, int(math.floor((len(x) / SR - st0) / T)))      # use the symbols that are inside it
            if i1 - i0 < max(20, ns // 2):
                continue
            a = int(round((st0 + i0 * T) * SR))
            seg = x[a:a + (i1 - i0) * n].reshape(i1 - i0, n)
            X = np.abs(seg @ ref.T) ** 2
            sg = X[np.arange(i1 - i0), sym[i0:i1]].mean()
            if best is None or sg > best[0]:
                best = (sg, f, t0 + dt, seg)
    if best is None:
        return None
    sig, f, t, seg = best
    F = np.abs(np.fft.rfft(seg, axis=1)) ** 2
    binw = 1 / T
    b0 = int(round(f / binw))
    lo_b, hi_b = int(300 / binw), int(2800 / binw)
    idx = [b for b in list(range(b0 + nlo[0], b0 + nlo[1])) + list(range(b0 + nhi[0], b0 + nhi[1])) if lo_b <= b <= hi_b]
    if len(idx) < 8:
        return None
    N = float(np.quantile(F[:, idx], 0.3) / (-math.log(1 - 0.3)))
    if N <= 0:
        return None
    ps = max(sig - N, 1e-12)
    snr = 10 * math.log10(ps / N / (2500.0 * T)) + 1.0
    return max(-30, min(30, round(snr))), f, t


class Resampler:
    """streaming resampler to 12 kHz (windowed-sinc low-pass + linear interpolation)"""

    def __init__(self, sr_in):
        self.sr = sr_in
        self.ratio = sr_in / SR
        n = 161
        fc = 5400 / sr_in
        k = np.arange(n) - (n - 1) / 2
        h = np.sinc(2 * fc * k) * 2 * fc * np.hamming(n)
        self.h = (h / h.sum()).astype(np.float32)
        self.tail = np.zeros(n - 1, np.float32)
        self.pos = 0.0

    def feed(self, x):
        if self.sr == SR:
            return x
        z = np.concatenate([self.tail, x])
        y = np.convolve(z, self.h, mode="valid")
        self.tail = z[-(len(self.h) - 1):]
        n_out = int((len(y) - 1 - self.pos) / self.ratio) + 1 if len(y) > 1 else 0
        if n_out <= 0:
            return np.zeros(0, np.float32)
        p = self.pos + np.arange(n_out) * self.ratio
        out = np.interp(p, np.arange(len(y)), y).astype(np.float32)
        self.pos = p[-1] + self.ratio - len(y)
        if self.pos < 0:
            self.pos = 0.0
        return out


# ----------------------------------------------------------------- state / events
class Hub:
    def __init__(self):
        self.lock = threading.RLock()
        self.clients = []

    def add(self):
        q = queue.Queue(maxsize=400)
        with self.lock:
            self.clients.append(q)
        return q

    def remove(self, q):
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)

    def send(self, ev, data):
        s = f"event: {ev}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
        with self.lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(s)
                except queue.Full:
                    self.clients.remove(q)


class App:
    def __init__(self, args):
        os.makedirs(DATA, exist_ok=True)
        self.args = args
        self.hub = Hub()
        self.lock = threading.RLock()
        self.cfg = dict(DEFAULTS)
        self.cfg_path = os.path.join(DATA, "config.json")
        try:
            self.cfg.update(json.load(open(self.cfg_path)))
        except Exception:
            pass
        for k in ("call", "grid", "band", "mode", "source", "audio", "log_path"):
            v = getattr(args, k.replace("log_path", "log"), None)
            if v:
                self.cfg[k] = v
        if args.udp_port:
            self.cfg["udp_port"] = args.udp_port
        if not self.cfg["log_path"]:
            self.cfg["log_path"] = default_log_path()
        self.log = []                # normalised QSOs
        self.log_ids = set()
        self.log_mtime = (0, 0)
        self.worked_calls, self.worked_grids, self.worked_bm = set(), set(), set()
        self.today = []              # decodes of the current UTC day
        self.today_key = ""
        self.recent_ms = 0
        self.udp = {"packets": 0, "last": 0, "decodes": 0, "status": None}
        self.audio = {"name": "", "rate": 0, "error": "", "running": False, "level": -99.0}
        self.slot_stats = {}
        self.dec_ok = os.path.exists(DEC_BIN)
        self.cap = None
        self.load_today()

    # ---- config
    def save_cfg(self):
        try:
            json.dump(self.cfg, open(self.cfg_path, "w"), indent=1)
        except Exception:
            pass

    def set_cfg(self, d):
        with self.lock:
            for k, v in d.items():
                if k not in DEFAULTS:
                    continue
                if k == "call":
                    v = str(v).strip().upper()
                    if not re.fullmatch(r"[A-Z0-9/]{3,12}", v):
                        continue
                if k == "grid":
                    v = str(v).strip().upper()
                    if not re.fullmatch(r"[A-R]{2}[0-9]{2}([A-X]{2})?", v):
                        continue
                if k == "band" and v not in BANDS:
                    continue
                if k == "mode" and v not in ("FT8", "FT4"):
                    continue
                if k == "source" and v not in ("builtin", "wsjtx"):
                    continue
                if k in ("udp_port", "adif_port"):
                    continue
                if k == "log_path":
                    v = os.path.expanduser(str(v))
                old = self.cfg.get(k)
                self.cfg[k] = v
                if k == "audio" and v != old and self.cap:
                    self.cap.restart()
                if k == "log_path" and v != old:
                    self.log_mtime = (0, 0)
        self.save_cfg()
        self.hub.send("cfg", self.public_cfg())

    def public_cfg(self):
        c = dict(self.cfg)
        c["dial"] = DIAL.get(c["band"], (0, 0))[0 if c["mode"] == "FT8" else 1]
        return c

    # ---- log
    def poll_log(self):
        p = self.cfg.get("log_path")
        if not p or not os.path.exists(p):
            return
        try:
            st = os.stat(p)
        except OSError:
            return
        key = (st.st_mtime_ns, st.st_size)
        if key == self.log_mtime:
            return
        self.log_mtime = key
        try:
            txt = open(p, encoding="utf-8", errors="replace").read()
        except OSError:
            return
        self.ingest_adif(txt, quiet=True)
        self.hub.send("log", {"n": len(self.log)})

    def ingest_adif(self, txt, quiet=False):
        added = 0
        with self.lock:
            for f in parse_adif(txt):
                q = norm_qso(f)
                if not q or q["id"] in self.log_ids:
                    continue
                self.log_ids.add(q["id"])
                self.log.append(q)
                added += 1
            if added:
                self.log.sort(key=lambda r: r["t"])
                self.worked_calls = {r["call"] for r in self.log}
                self.worked_grids = {r["grid"][:4] for r in self.log if r["grid"]}
                self.worked_bm = {(r["call"], r["band"], r["mode"]) for r in self.log}
        if added and not quiet:
            self.hub.send("log", {"n": len(self.log), "new": added})
        return added

    # ---- decodes
    def day_key(self, ms=None):
        return datetime.datetime.fromtimestamp((ms or time.time() * 1000) / 1000, datetime.timezone.utc).strftime("%Y%m%d")

    def load_today(self):
        self.today_key = self.day_key()
        p = os.path.join(DATA, f"decodes-{self.today_key}.jsonl")
        self.today = []
        if os.path.exists(p):
            for ln in open(p, encoding="utf-8", errors="replace"):
                try:
                    self.today.append(json.loads(ln))
                except ValueError:
                    pass

    def flag(self, d):
        me = self.cfg["call"]
        pm = parse_msg(d["msg"])
        d["call"], d["grid"], d["cq"] = pm["call"], pm["grid"], pm["cq"]
        d["me"] = bool(me) and (pm["to"] == me or d["msg"].split()[:1] == [me])
        d["km"] = dist_km(self.cfg["grid"], d["grid"]) if d["grid"] else None
        d["newcall"] = bool(d["call"]) and d["call"] not in self.worked_calls
        d["newgrid"] = bool(d["grid"]) and d["grid"][:4] not in self.worked_grids
        d["dup"] = bool(d["call"]) and (d["call"], d["band"], d["mode"]) in self.worked_bm
        return d

    def add_decodes(self, items, slot_start_ms, mode, band, src):
        out = []
        with self.lock:
            if self.day_key() != self.today_key:
                self.load_today()
            for it in items:
                d = {"t": slot_start_ms, "snr": it["snr"], "dt": it["dt"], "hz": it["hz"], "msg": it["msg"],
                     "mode": mode, "band": band, "src": src}
                out.append(self.flag(d))
            self.today.extend(out)
            self.today = self.today[-30000:]
            try:
                with open(os.path.join(DATA, f"decodes-{self.today_key}.jsonl"), "a", encoding="utf-8") as fh:
                    for d in out:
                        fh.write(json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n")
            except OSError:
                pass
        snrs = [d["snr"] for d in out if d["snr"] is not None]
        stats = {"t": slot_start_ms, "n": len(out), "snr": round(sum(snrs) / len(snrs)) if snrs else None,
                 "dt": round(sum(d["dt"] for d in out) / len(out), 1) if out else None}
        self.slot_stats = stats
        self.hub.send("decodes", {"stats": stats, "rows": out})

    def band_counts(self):
        c = {}
        for d in self.today:
            c[d["band"]] = c.get(d["band"], 0) + 1
        return c

    def farthest(self, n=12):
        best = {}
        for d in self.today:
            if d.get("km") and d.get("call"):
                k = (d["call"])
                if k not in best or d["km"] > best[k]["km"]:
                    best[k] = d
        rows = sorted(best.values(), key=lambda d: -d["km"])[:n]
        return [{"call": d["call"], "grid": d["grid"], "band": d["band"], "km": d["km"]} for d in rows]

    def state(self):
        with self.lock:
            now = int(time.time() * 1000)
            day0 = now - now % 86400000
            return {"version": VERSION, "now": now, "cfg": self.public_cfg(), "bands": BANDS,
                    "log": {"total": len(self.log), "today": sum(1 for r in self.log if r["t"] >= day0),
                            "rows": list(reversed(self.log[-300:])), "path": self.cfg.get("log_path"),
                            "exists": bool(self.cfg.get("log_path") and os.path.exists(self.cfg["log_path"]))},
                    "recent": self.today[-60:][::-1], "band_counts": self.band_counts(), "farthest": self.farthest(),
                    "slot": self.slot_stats, "total_today": len(self.today),
                    "audio": self.audio, "udp": {k: v for k, v in self.udp.items()}, "decoder": self.dec_ok,
                    "demo": bool(self.args.demo)}


# ----------------------------------------------------------------- audio capture + slot decoder
class Capture:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.ring = np.zeros(SR * 45, np.float32)
        self.total = 0                # samples written since start
        self.anchor = (0, time.time())  # (total, wall time at that total)
        self.stream = None
        self.rs = None
        self.stop_ev = threading.Event()
        self.pend = np.zeros(0, np.float32)
        self.q = queue.Queue()
        self.gen = 0

    # -- input
    def push(self, x12k):
        """x12k: float32 samples at 12 kHz that were just captured"""
        now = time.time()
        with self.lock:
            n = len(x12k)
            if n >= len(self.ring):
                x12k = x12k[-len(self.ring) + 1:]
                n = len(x12k)
            p = self.total % len(self.ring)
            e = p + n
            if e <= len(self.ring):
                self.ring[p:e] = x12k
            else:
                k = len(self.ring) - p
                self.ring[p:] = x12k[:k]
                self.ring[:e - len(self.ring)] = x12k[k:]
            self.total += n
            self.anchor = (self.total, now)
        self.pend = np.concatenate([self.pend, x12k])
        while len(self.pend) >= 2400:
            blk, self.pend = self.pend[:2400], self.pend[2400:]
            self.wf_row(blk)

    def wf_row(self, blk):
        buf = self.last(4096)
        if buf is None:
            return
        w = np.hanning(4096).astype(np.float32)
        mag = np.abs(np.fft.rfft(buf * w))[:1024]
        db = 20 * np.log10(mag + 1e-9)
        db = db.reshape(512, 2).max(axis=1)
        floor = float(np.percentile(db, 25))
        v = np.clip((db - floor + 4) / 38.0, 0, 1)
        lvl = 20 * math.log10(float(np.sqrt(np.mean(blk ** 2))) + 1e-9)
        self.app.audio["level"] = round(lvl, 1)
        self.app.hub.send("wf", {"r": base64.b64encode((v * 255).astype(np.uint8).tobytes()).decode(), "lv": round(lvl, 1)})

    def last(self, n):
        with self.lock:
            if self.total < n:
                return None
            p = self.total % len(self.ring)
            idx = (np.arange(n) + p - n) % len(self.ring)
            return self.ring[idx].copy()

    def slot_audio(self, start_wall, length_s):
        n = int(length_s * SR)
        with self.lock:
            tot, wall = self.anchor
            end_idx = tot - int((wall - (start_wall + length_s)) * SR)   # sample index just after slot end
            start_idx = end_idx - n
            if start_idx < 0 or end_idx > tot or tot - start_idx > len(self.ring):
                return None
            idx = (np.arange(start_idx, end_idx) % len(self.ring))
            return self.ring[idx].copy()

    # -- device capture
    def start(self):
        self.stop_ev.clear()
        self.gen += 1
        g = self.gen
        if self.app.args.demo:
            threading.Thread(target=self.demo_loop, args=(g,), daemon=True).start()
            self.app.audio.update(name="DEMO (recorded test signals)", rate=SR, error="", running=True)
        else:
            threading.Thread(target=self.open_device, args=(g,), daemon=True).start()
        threading.Thread(target=self.slot_loop, args=(g,), daemon=True).start()
        threading.Thread(target=self.decode_worker, args=(g,), daemon=True).start()

    def restart(self):
        self.stop_ev.set()
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        time.sleep(0.3)
        self.start()

    @staticmethod
    def list_devices():
        try:
            import sounddevice as sd
        except Exception as e:
            return [], f"sounddevice not installed ({e.__class__.__name__}): run  pip3 install sounddevice"
        try:
            return [{"name": d["name"], "rate": int(d["default_samplerate"]), "ch": d["max_input_channels"]}
                    for d in sd.query_devices() if d["max_input_channels"] > 0], ""
        except Exception as e:
            return [], str(e)

    def open_device(self, g):
        a = self.app.audio
        try:
            import sounddevice as sd
        except Exception as e:
            a.update(error="sounddevice not installed: run  pip3 install sounddevice", running=False)
            return
        want = self.app.cfg.get("audio", "").lower()
        devs = [(i, d) for i, d in enumerate(sd.query_devices()) if d["max_input_channels"] > 0]
        pick = None
        if want:
            pick = next(((i, d) for i, d in devs if want in d["name"].lower()), None)
            if not pick:
                a.update(error=f'audio input "{want}" not found', running=False)
                return
        if not pick:
            pick = next(((i, d) for i, d in devs if "usb audio" in d["name"].lower() or "codec" in d["name"].lower()), None)
        if not pick:
            di = sd.default.device[0]
            pick = next(((i, d) for i, d in devs if i == di), devs[0] if devs else None)
        if not pick:
            a.update(error="no audio input device found", running=False)
            return
        idx, info = pick
        last_err = ""
        for rate in (12000, 48000, int(info["default_samplerate"])):
            try:
                self.rs = Resampler(rate)
                blk = int(rate * 0.1)

                def cb(indata, frames, t, status, g=g):
                    if g != self.gen:
                        return
                    x = indata[:, 0].astype(np.float32)
                    self.push(self.rs.feed(x))
                self.stream = sd.InputStream(device=idx, channels=1, samplerate=rate, blocksize=blk, dtype="float32", callback=cb)
                self.stream.start()
                a.update(name=info["name"], rate=rate, error="", running=True)
                return
            except Exception as e:
                last_err = str(e)
        a.update(error=f"cannot open {info['name']}: {last_err}", running=False)

    def demo_loop(self, g):
        files = sorted(glob.glob(os.path.join(DEMO_DIR, "*.wav")))
        rnd = random.Random()
        while g == self.gen and not self.stop_ev.is_set():
            mode = self.app.cfg["mode"]
            L = 15.0 if mode == "FT8" else 7.5
            now = time.time()
            nxt = (math.floor(now / L) + 1) * L
            while time.time() < nxt - 0.001:
                if g != self.gen:
                    return
                time.sleep(min(0.2, max(0, nxt - time.time())))
            if mode == "FT8" and files:
                w = wave.open(rnd.choice(files))
                x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
                w.close()
            else:
                x = self.synth_ft4(L) if mode == "FT4" else np.zeros(int(L * SR), np.float32)
            x = x[:int(L * SR)]
            if len(x) < int(L * SR):
                x = np.pad(x, (0, int(L * SR) - len(x)))
            for i in range(0, len(x), 2400):
                tgt = nxt + i / SR
                d = tgt - time.time()
                if d > 0:
                    time.sleep(d)
                if g != self.gen:
                    return
                self.push(x[i:i + 2400] + np.random.normal(0, 0.0004, len(x[i:i + 2400])).astype(np.float32))

    def synth_ft4(self, L):
        out = np.random.normal(0, 0.01, int(L * SR)).astype(np.float32)
        calls = [("CQ JA1ABC PM95", 1000), ("E25YNH VK2XYZ -08", 1500), ("CQ DX ZL1BBB RF73", 2100), ("HS0ZZZ DU1AAA RR73", 600)]
        for msg, f in random.sample(calls, 3):
            tmp = os.path.join(tempfile.gettempdir(), f"hamft_g_{os.getpid()}.wav")
            try:
                subprocess.run([GEN_BIN, msg, tmp, str(f + random.randint(-30, 30)), "-ft4"], capture_output=True, timeout=10)
                w = wave.open(tmp)
                y = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
                w.close()
                nz = np.nonzero(np.abs(y) > 0.005)[0]
                sig = y[nz[0]:nz[-1] + 1] * random.uniform(0.1, 0.5)
                st = int(0.5 * SR)
                out[st:st + len(sig)] += sig[:len(out) - st]
            except Exception:
                pass
        return out

    # -- slot decode
    def slot_loop(self, g):
        while g == self.gen and not self.stop_ev.is_set():
            L = 15.0 if self.app.cfg["mode"] == "FT8" else 7.5
            now = time.time()
            end = (math.floor(now / L) + 1) * L
            wake = end + 0.25
            while time.time() < wake:
                if g != self.gen or self.stop_ev.is_set():
                    return
                time.sleep(0.05)
            self.q.put((end - L, L, self.app.cfg["mode"], self.app.cfg["band"], self.app.cfg["source"]))

    def decode_worker(self, g):
        while g == self.gen and not self.stop_ev.is_set():
            try:
                start, L, mode, band, source = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            if source != "builtin":
                continue
            x = self.slot_audio(start, L)
            if x is None:
                continue
            try:
                items = run_decoder(x, mode)
            except Exception as e:
                self.app.audio["error"] = f"decoder: {e}"
                continue
            self.app.add_decodes(items, int(start * 1000), mode, band, "HF")


def run_decoder(x, mode):
    """x float32 slot audio at 12 kHz (exact slot length) -> list of dict(snr,dt,hz,msg)"""
    if not os.path.exists(DEC_BIN):
        raise RuntimeError("decode_ft8 not built (run: make -C ft8_lib decode_ft8)")
    L = int((15.0 if mode == "FT8" else 7.5) * SR)
    x = x[:L] if len(x) >= L else np.pad(x, (0, L - len(x)))
    pk = float(np.max(np.abs(x))) or 1.0
    if pk > 0.98:
        x = x * (0.98 / pk)
    pcm = np.clip(x * 32767, -32768, 32767).astype("<i2")
    fd, path = tempfile.mkstemp(suffix=".wav", prefix="hamft_")
    os.close(fd)
    try:
        w = wave.open(path, "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
        w.close()
        cmd = [DEC_BIN] + (["-ft4"] if mode == "FT4" else []) + [path]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    bias = 0.65 if mode == "FT8" else 0.55
    out = []
    for ln in r.stdout.splitlines():
        m = re.match(r"^\d{6}\s+[+-]?[\d.]+\s+([+-]?[\d.]+)\s+(\d+)\s+~\s+(.*?)\s*$", ln)
        if not m:
            continue
        t_dec, hz, msg = float(m.group(1)), int(m.group(2)), m.group(3)
        t_sig = t_dec - (bias - 0.5)
        snr = None          # messages with a hashed call (<...>) cannot be re-encoded -> no SNR shown
        tn = tones_for(msg, mode)
        if tn:
            ms = measure_snr(x, float(hz), t_sig, tn, mode)
            snr = ms[0] if ms else None
        out.append({"snr": snr, "dt": round(t_dec - bias, 1), "hz": hz, "msg": msg})
    out.sort(key=lambda d: -(d["snr"] if d["snr"] is not None else -99))
    return out


# ----------------------------------------------------------------- WSJT-X UDP
class QS:
    """tiny QDataStream reader (big endian)"""

    def __init__(self, b, p=0):
        self.b, self.p = b, p

    def u32(self):
        v = struct.unpack_from(">I", self.b, self.p)[0]
        self.p += 4
        return v

    def i32(self):
        v = struct.unpack_from(">i", self.b, self.p)[0]
        self.p += 4
        return v

    def u64(self):
        v = struct.unpack_from(">Q", self.b, self.p)[0]
        self.p += 8
        return v

    def f64(self):
        v = struct.unpack_from(">d", self.b, self.p)[0]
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
    schema, typ = q.u32(), q.u32()
    q.utf8()  # client id
    app.udp["packets"] += 1
    app.udp["last"] = int(time.time() * 1000)
    if typ == 1:   # status
        dial = q.u64()
        mode = q.utf8()
        q.utf8(); q.utf8(); q.utf8()          # dx call, report, tx mode
        tx_en = q.bool(); transmitting = q.bool(); decoding = q.bool()
        q.u32(); q.u32()                      # rx df, tx df
        de_call = q.utf8(); de_grid = q.utf8()
        app.udp["status"] = {"dial": dial / 1e6, "mode": mode, "tx": transmitting, "tx_enabled": tx_en,
                             "decoding": decoding, "call": de_call, "grid": de_grid, "band": band_of(dial / 1e6)}
        app.hub.send("wsjtx", app.udp["status"])
    elif typ == 2:  # decode
        q.bool()
        ms = q.u32()
        snr = q.i32()
        dt = q.f64()
        df = q.u32()
        mc = q.utf8()
        msg = q.utf8()
        if app.cfg["source"] != "wsjtx":
            return
        st = app.udp["status"] or {}
        now = datetime.datetime.now(datetime.timezone.utc)
        mid = datetime.datetime(now.year, now.month, now.day, tzinfo=datetime.timezone.utc)
        t = mid + datetime.timedelta(milliseconds=ms)
        if t > now + datetime.timedelta(hours=1):
            t -= datetime.timedelta(days=1)
        mode = "FT4" if mc == "+" else "FT8" if mc == "~" else (st.get("mode") or app.cfg["mode"])
        app.udp["decodes"] += 1
        app.add_decodes([{"snr": snr, "dt": round(dt, 1), "hz": df, "msg": msg}], int(t.timestamp() * 1000), mode,
                        st.get("band") or app.cfg["band"], "WX")
    elif typ == 12:  # logged ADIF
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
    except OSError as e:
        print(f"[hamft] cannot listen on UDP {port}: {e}", file=sys.stderr)
        return
    while True:
        try:
            data, _ = s.recvfrom(65535)
        except OSError:
            return
        try:
            if kind == "wsjtx":
                handle_wsjtx_packet(app, data)
            else:   # raw ADIF text datagram (secondary "logged contact ADIF broadcast")
                txt = data.decode("utf-8", "replace")
                if "<eor>" in txt.lower():
                    app.ingest_adif(txt if re.search(r"<eoh>", txt, re.I) else "<EOH>" + txt)
        except Exception as e:
            print("[hamft] udp parse error:", e, file=sys.stderr)


# ----------------------------------------------------------------- HTTP
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".png": "image/png", ".svg": "image/svg+xml"}


def make_handler(app):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/api/state":
                return self._json(app.state())
            if path == "/api/audio":
                devs, err = Capture.list_devices()
                return self._json({"devices": devs, "error": err, "current": app.audio})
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
            b = open(fp, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", MIME.get(os.path.splitext(fp)[1], "application/octet-stream"))
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._json({"error": "bad json"}, 400)
            if self.path == "/api/config":
                app.set_cfg(d)
                return self._json({"ok": True, "cfg": app.public_cfg()})
            return self._json({"error": "not found"}, 404)

    return H


# ----------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="hamft - FT8/FT4 receive display (RX only)")
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to open from a phone (no password!)")
    ap.add_argument("--port", type=int, default=8737)
    ap.add_argument("--demo", action="store_true", help="play recorded test signals instead of a sound card")
    ap.add_argument("--list-audio", action="store_true")
    ap.add_argument("--audio", help="part of the sound-card name, e.g. 'USB Audio'")
    ap.add_argument("--call")
    ap.add_argument("--grid")
    ap.add_argument("--band")
    ap.add_argument("--mode", choices=["FT8", "FT4"])
    ap.add_argument("--source", choices=["builtin", "wsjtx"])
    ap.add_argument("--log", help="path of wsjtx_log.adi")
    ap.add_argument("--udp-port", type=int, default=0)
    args = ap.parse_args()
    if args.list_audio:
        devs, err = Capture.list_devices()
        for d in devs:
            print(f"{d['name']}   ({d['rate']} Hz, {d['ch']} ch)")
        if err:
            print(err)
        return
    app = App(args)
    if not os.path.exists(DEC_BIN):
        print("[hamft] decoder missing. build it once:  make -C ft8_lib decode_ft8 gen_ft8", file=sys.stderr)
    app.cap = Capture(app)
    app.cap.start()
    threading.Thread(target=udp_loop, args=(app, app.cfg["udp_port"], "wsjtx"), daemon=True).start()
    threading.Thread(target=udp_loop, args=(app, app.cfg["adif_port"], "adif"), daemon=True).start()

    def log_loop():
        while True:
            try:
                app.poll_log()
            except Exception as e:
                print("[hamft] log:", e, file=sys.stderr)
            time.sleep(3)
    threading.Thread(target=log_loop, daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    srv.daemon_threads = True
    print(f"[hamft] {VERSION}  open  http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}   (Ctrl+C to quit)")
    print(f"[hamft] call={app.cfg['call']} grid={app.cfg['grid']} source={app.cfg['source']} log={app.cfg['log_path'] or '(not found)'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[hamft] bye")


if __name__ == "__main__":
    main()
