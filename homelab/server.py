"""The core: polls the configured integrations, keeps alerts and a 24 h history, serves the page and the JSON API."""
import collections
import hashlib
import hmac
import json
import os
import re
import signal
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, integrations
from .core import INTERVAL, lock, log

LISTEN = config.general("listen", "LISTEN", "0.0.0.0:9877")
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.realpath(os.environ.get("STATIC_DIR", os.path.join(APP_DIR, "viz")))
STATE_DIR = os.environ.get("STATE_DIRECTORY") or os.environ.get("STATE_DIR") or STATIC_DIR
EDIT_PASSWORD = config.general("edit_password", "EDIT_PASSWORD", "")   # optional: required to save the layout if set
NODE_KINDS = {"globe", "router", "switch", "server", "nas", "mini", "pc", "ap", "hypervisor", "lxc", "vm", "ups"}
LINK_TYPES = {"usb"}
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".json": "application/json",
        ".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png"}

SOURCES = []           # Integration instances, in poll order
topo_lock = threading.Lock()   # serialises layout saves


# ---------------------------------------------------------------- reading the roles (call with `lock` held)
def role_entries(role, up_only=True):
    """[(source, data)] for every source currently filling `role`."""
    return [(s, s.data[role]) for s in SOURCES if role in s.data and (s.up or not up_only)]


def first_role(role):
    e = role_entries(role)
    return e[0][1] if e else None


def live_streams():
    """Every media server's streams, tagged with the app, measured rate filled from the flow meters."""
    peer = {}
    for _, fm in role_entries("flow_meter"):
        for ip, bps in fm["peer_tx_bps"].items():
            peer[ip] = peer.get(ip, 0.0) + bps
    out = []
    for s, ms in role_entries("media_server", up_only=False):
        for st in ms["streams"]:
            st = dict(st, app=s.kind, source=s.id)
            if st.get("measured") is None:
                st["measured"] = peer.get(st["remote_ip"], 0.0)
            out.append(st)
    return out


def media_lists():
    """Recently added (from the first media server that has it) and coming up (all media managers, by date)."""
    recent = next((ms["recent"] for _, ms in role_entries("media_server", up_only=False) if ms.get("recent") is not None), [])
    upcoming = [x for _, mm in role_entries("media_manager", up_only=False) for x in mm.get("upcoming") or []]
    upcoming.sort(key=lambda x: x["when"])
    return {"recent": list(recent), "upcoming": upcoming[:16]}


# ---------------------------------------------------------------- collector
def poll_due(s):
    now = time.time()
    if now - s.last_poll < (s.every or INTERVAL) - 0.5:
        return
    s.last_poll = now
    try:
        data, up = s.poll(), 1
    except Exception as e:
        log("%s query failed: %s" % (s.id, e))
        data, up = s.failed(), 0
    with lock:
        s.data, s.up = data, up


def loop():
    while True:
        t0 = time.time()
        for s in SOURCES:
            try:
                poll_due(s)
            except Exception as e:
                log("%s collect failed: %s" % (s.id, e))
        try:
            a = compute_alerts()
            with lock:
                alerts_now[:] = a
        except Exception as e:
            log("alerts failed:", e)
        try:
            hist_tick()
        except Exception as e:
            log("history failed:", e)
        time.sleep(max(0.5, INTERVAL - (time.time() - t0)))


# ---------------------------------------------------------------- alerts
alert_seen = {}   # id -> first time the condition was seen
alerts_now = []


def compute_alerts():
    """Conditions worth a look. Each needs to last `grace` seconds before it shows (no alert for a blip)."""
    cands = []   # (id, level, text, target source id, grace)
    with lock:
        for s in SOURCES:
            if not s.up:
                if s.down_alert:
                    i, txt, grace = s.down_alert
                    cands.append((i, "warn", txt, s.id, grace))
                continue
            try:
                cands += [(i, lvl, txt, s.id, grace) for i, lvl, txt, grace in s.alerts()]
            except Exception as e:
                log("%s alerts failed: %s" % (s.id, e))
    now, out, ids = time.time(), [], set()
    for i, lvl, txt, tgt, grace in cands:
        ids.add(i)
        first = alert_seen.setdefault(i, now)
        if now - first >= grace:
            out.append({"id": i, "level": lvl, "text": txt, "target": tgt, "since": int(first)})
    for i in list(alert_seen):
        if i not in ids:
            del alert_seen[i]
    out.sort(key=lambda a: (a["level"] != "crit", a["since"]))
    return out


# ---------------------------------------------------------------- 24 h history (1-minute averages)
HIST_POINTS = 1440
hist = {}              # series -> deque[(minute_ts, value)]
hist_acc = {}          # series -> [sum, count] for the current minute
hist_minute = [0]
hist_saved = [0.0]


def _hist_sample():
    """Current values of every tracked series (None = unknown right now). The first source of each role is used."""
    v = {}
    with lock:
        gw = first_role("gateway")
        if gw:
            v["inet_down"], v["inet_up"] = gw.get("rx_bps"), gw.get("tx_bps")
        h = first_role("host")
        if h:
            v["nas_cpu"], v["nas_temp"] = h.get("cpu"), h.get("temp")
            if h.get("mem_total"):
                v["nas_mem"] = 100.0 * (h.get("mem_used") or 0) / h["mem_total"]
            if h.get("nic"):
                v["nas_rx"], v["nas_tx"] = h["nic"]["rx_bps"], h["nic"]["tx_bps"]
        sto = first_role("storage")
        if sto:
            v["disk_r"] = sum(d["read_bps"] for d in sto["disks"])
            v["disk_w"] = sum(d["write_bps"] for d in sto["disks"])
        tr = first_role("torrents")
        if tr:
            v["tr_dl"], v["tr_ul"] = tr.get("dl_bps"), tr.get("ul_bps")
        vpn = first_role("vpn")
        if vpn:
            v["vpn_bps"] = sum(c["down_bps"] + c["up_bps"] for c in vpn["conns"])
            v["vpn_n"] = len(vpn["conns"])
        tun = first_role("remote_access")
        if tun:
            v["tun_rx"], v["tun_tx"] = tun["rx_bps"], tun["tx_bps"]
        hv = first_role("hypervisor")
        if hv and hv["nodes"]:
            n = hv["nodes"][0]
            v["pve_cpu"] = 100.0 * (n.get("cpu") or 0)
            if n.get("maxmem"):
                v["pve_mem"] = 100.0 * (n.get("mem") or 0) / n["maxmem"]
        pw = first_role("power")
        if pw and pw["ups"]:
            u = pw["ups"][0]
            v["ups_w"], v["ups_charge"] = u.get("power_w"), u.get("charge")
        v["streams_bps"] = sum(st.get("bitrate", 0) for st in live_streams() if not st.get("paused"))
    return {k: float(x) for k, x in v.items() if isinstance(x, (int, float))}


def hist_tick():
    now = time.time()
    minute = int(now // 60) * 60
    if hist_minute[0] and minute != hist_minute[0]:   # close the previous minute
        with lock:
            for k, (sm, n) in hist_acc.items():
                if n:
                    hist.setdefault(k, collections.deque(maxlen=HIST_POINTS)).append((hist_minute[0], round(sm / n, 3)))
        hist_acc.clear()
    hist_minute[0] = minute
    for k, x in _hist_sample().items():
        a = hist_acc.setdefault(k, [0.0, 0])
        a[0] += x
        a[1] += 1
    if now - hist_saved[0] > 600:
        hist_save()


def hist_path():
    return os.path.join(STATE_DIR, "history.json")


def hist_save():
    hist_saved[0] = time.time()
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = hist_path() + ".tmp"
        with lock:
            snap = {k: list(d) for k, d in hist.items()}
        with open(tmp, "w") as f:
            json.dump(snap, f, separators=(",", ":"))
        os.replace(tmp, hist_path())
    except Exception as e:
        log("history save failed:", e)


def hist_load():
    cutoff = time.time() - 86400
    try:
        with open(hist_path()) as f:
            for k, pts in json.load(f).items():
                hist[k] = collections.deque(((int(t), float(v)) for t, v in pts if t >= cutoff), maxlen=HIST_POINTS)
    except FileNotFoundError:
        pass
    except Exception as e:
        log("history load failed:", e)


def hist_backfill():
    """After a restart with little history, fill series from the sources' own history (e.g. the Freebox's 24 h)."""
    for s in SOURCES:
        if not any(len(hist.get(k, ())) < 60 for k in s.backfill_series):
            continue
        try:
            series = s.history_backfill()
        except Exception as e:
            log("%s history failed: %s" % (s.id, e))
            continue
        for name, pts in series.items():
            have = {t for t, _ in hist.get(name, ())}
            merged = sorted([p for p in pts if p[0] not in have] + list(hist.get(name, ())))
            hist[name] = collections.deque(merged[-HIST_POINTS:], maxlen=HIST_POINTS)
        log("history: %s from %s" % (", ".join("%d %s points" % (len(p), k) for k, p in series.items()), s.id))


def history_json(step):
    """All series downsampled to `step`-second averages over the last 24 h."""
    step = max(60, min(3600, step))
    out = {}
    with lock:
        snap = {k: list(d) for k, d in hist.items()}
        hourly = [d["hourly"] for _, d in role_entries("dns") if d.get("hourly")]
    for k, pts in snap.items():
        agg = {}
        for t, v in pts:
            b = agg.setdefault(int(t // step) * step, [0.0, 0])
            b[0] += v
            b[1] += 1
        out[k] = [[t, round(sm / n, 2)] for t, (sm, n) in sorted(agg.items())]
    if hourly:   # DNS: hourly points summed over the instances, oldest first, the last one being the current hour
        end = hourly[0]["end"]
        for name, key in (("dns_q", "queries"), ("dns_blocked", "blocked")):
            tot = [sum(h[key][i] for h in hourly) for i in range(24)]
            out[name] = [[end - (23 - i) * 3600, v] for i, v in enumerate(tot)]
    return json.dumps({"step": step, "now": int(time.time()), "series": out}, separators=(",", ":")).encode()


# ---------------------------------------------------------------- live JSON
def state_json():
    """Live state by role: {sources: [...], roles: {role: [{source, up, ...data}]}, media, alerts}."""
    with lock:
        streams = live_streams()
        roles = {}
        for s in SOURCES:
            for role, data in s.data.items():
                if role == "media_server":
                    data = dict(data, streams=[x for x in streams if x["app"] == s.kind])
                roles.setdefault(role, []).append({"source": s.id, "up": s.up, **data})
        doc = {"ts": time.time(),
               "sources": [{"id": s.id, "kind": s.kind, "title": s.title, "up": s.up, "roles": list(s.roles), "info": s.info}
                           for s in SOURCES],
               "roles": roles, "media": media_lists(), "alerts": list(alerts_now)}
        return json.dumps(doc).encode()


def alerts_json():
    """For Uptime Kuma & co: a keyword monitor on '"count": 0' fires on any alert."""
    with lock:
        a = list(alerts_now)
    status = "crit" if any(x["level"] == "crit" for x in a) else "warn" if a else "ok"
    return json.dumps({"status": status, "count": len(a), "alerts": a}).encode()


# ---------------------------------------------------------------- posters (keeps the API keys server-side)
poster_cache = {}      # (source id, media id) -> (ts, bytes)


def fetch_poster(src, mid):
    """Small poster from the source's cover cache, cached 12 h."""
    key = (src.id, mid)
    hit = poster_cache.get(key)
    if hit and time.time() - hit[0] < 43200:
        return hit[1]
    with urllib.request.urlopen(src.poster_request(mid), timeout=8) as r:
        if not (r.headers.get("Content-Type") or "").startswith("image/"):
            raise ValueError("not an image")
        data = r.read(2_000_000)
    if len(poster_cache) > 300:
        poster_cache.pop(min(poster_cache, key=lambda k: poster_cache[k][0]))
    poster_cache[key] = (time.time(), data)
    return data


def poster_source(sid, mid):
    s = next((s for s in SOURCES if s.id == sid and s.poster_id), None)
    return s if s and re.fullmatch(s.poster_id, mid) else None


# ---------------------------------------------------------------- layout
def topology_path():
    saved = os.path.join(STATE_DIR, "topology.json")
    return saved if os.path.isfile(saved) else os.path.join(STATIC_DIR, "topology.json")


def _num(v, lo=-500.0, hi=500.0):
    v = float(v)
    if v != v or not lo <= v <= hi:
        raise ValueError("coordinate out of range")
    return round(v, 2)


def _str(v, n):
    return str(v if v is not None else "")[:n]


def sanitize_topology(t):
    """Validate a layout posted by the editor; returns a clean copy or raises ValueError."""
    if not isinstance(t, dict) or not isinstance(t.get("nodes"), list) or not isinstance(t.get("links"), list):
        raise ValueError("expected {nodes: [], links: []}")
    if len(t["nodes"]) > 300 or len(t["links"]) > 1000:
        raise ValueError("too many nodes or links")
    nodes, ids = [], set()
    for n in t["nodes"]:
        nid = _str(n.get("id"), 64)
        if not nid or nid in ids:
            raise ValueError("missing or duplicate node id")
        kind = n.get("kind")
        if kind not in NODE_KINDS:
            raise ValueError("unknown kind %r" % kind)
        ids.add(nid)
        nodes.append({"id": nid, "kind": kind, "name": _str(n.get("name"), 80), "sub": _str(n.get("sub"), 120),
                      "x": _num(n.get("x", 0)), "z": _num(n.get("z", 0)), "host": _str(n.get("host"), 64) or None})
        rot = n.get("rot")
        if isinstance(rot, (int, float)) and not isinstance(rot, bool) and abs(rot) < 1e6:   # also rejects NaN / Infinity
            rot = int(round(rot / 90.0) * 90) % 360
            if rot:
                nodes[-1]["rot"] = rot
        if n.get("pve_node"):
            nodes[-1]["pve_node"] = _str(n["pve_node"], 64)
        if str(n.get("vmid", "")).isdigit():
            nodes[-1]["vmid"] = int(n["vmid"])
    # "host" = the node this one runs inside (VM/LXC on a hypervisor). One level only, no self-reference.
    hosts = {n["id"]: n["host"] for n in nodes}
    for n in nodes:
        h = n["host"]
        if h is not None and (h not in ids or h == n["id"] or hosts.get(h)):
            n["host"] = None
    for n in nodes:
        if n["host"] is None:
            del n["host"]
    links, seen = [], set()
    for l in t["links"]:
        a, b = _str(l.get("a"), 64), _str(l.get("b"), 64)
        key = tuple(sorted((a, b)))
        if a not in ids or b not in ids or a == b or key in seen:
            continue
        seen.add(key)
        links.append({"a": a, "b": b, "label": _str(l.get("label"), 40)})
        if l.get("type") in LINK_TYPES:     # "usb": a device cable (UPS...), carries no network traffic
            links[-1]["type"] = l["type"]
    role = lambda v: v if v in ids else None
    # "Data from": source id -> the node it is drawn on (null = on none). Sources not listed are placed automatically.
    src = t.get("sources") if isinstance(t.get("sources"), dict) else {}
    if len(src) > 200:
        raise ValueError("too many sources")
    out = {"nodes": nodes, "links": links, "gateway": role(t.get("gateway")), "internet": role(t.get("internet")),
           "lan_attach": role(t.get("lan_attach")),
           "sources": {_str(k, 64): role(v) for k, v in src.items() if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(k))}}
    # layouts from before "Data from" (still read by the page as a fallback)
    if role(t.get("glances")):
        out["glances"] = t["glances"]
    ms = t.get("media_servers") if isinstance(t.get("media_servers"), dict) else {}
    if any(role(ms.get(a)) for a in ("jellyfin", "plex")):
        out["media_servers"] = {a: role(ms.get(a)) for a in ("jellyfin", "plex")}
    return out


def topology_doc():
    """Current layout plus a revision id (hash of the stored file) for conflict detection."""
    with open(topology_path(), "rb") as f:
        raw = f.read()
    doc = json.loads(raw)
    doc["rev"] = hashlib.sha256(raw).hexdigest()[:16]
    return doc


def save_topology(t):
    os.makedirs(STATE_DIR, exist_ok=True)
    dst = os.path.join(STATE_DIR, "topology.json")
    tmp = dst + ".tmp"
    with open(tmp, "w") as f:
        json.dump(t, f, indent=2)
    os.replace(tmp, dst)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if "Cache-Control" not in (extra or {}):
            self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/state":
            return self._send(200, state_json(), "application/json")
        if path == "/api/topology":
            return self._send(200, json.dumps(topology_doc()).encode(), "application/json")
        if path == "/api/alerts":
            return self._send(200, alerts_json(), "application/json")
        if path == "/api/history":
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            try:
                step = int((q.get("step") or ["300"])[0])
            except ValueError:
                step = 300
            return self._send(200, history_json(step), "application/json")
        m = re.fullmatch(r"/api/poster/([a-z0-9-]{1,32})/([0-9A-Za-z]{1,64})", path)
        src = poster_source(m.group(1), m.group(2)) if m else None
        if src:
            try:
                return self._send(200, fetch_poster(src, m.group(2)), "image/jpeg", {"Cache-Control": "public, max-age=43200"})
            except Exception:
                return self._send(404, b"no poster\n", "text/plain")
        if path in ("/", "/viz"):
            return self._send(302, b"", "text/plain", {"Location": "/viz/"})
        if path.startswith("/viz/"):
            rel = path[len("/viz/"):] or "index.html"
            full = os.path.realpath(os.path.join(STATIC_DIR, rel))
            if full.startswith(STATIC_DIR + os.sep) and os.path.isfile(full):
                with open(full, "rb") as f:
                    return self._send(200, f.read(), MIME.get(os.path.splitext(full)[1], "application/octet-stream"))
        return self._send(404, b"not found\n", "text/plain")

    def accept_linux_traffic(self, source_id):
        source = next((s for s in SOURCES if s.kind == "linux_traffic" and s.id == source_id), None)
        if source is None:
            return self._send(404, b"", "text/plain")
        auth = self.headers.get("Authorization", "").encode()
        expected = ("Bearer " + source.cfg["token"]).encode()
        if not hmac.compare_digest(auth, expected):
            return self._send(401, b"", "text/plain")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024:
                raise ValueError("invalid sample size")
            self.connection.settimeout(5)
            source.accept(json.loads(self.rfile.read(length)))
        except (OSError, ValueError):
            return self._send(400, b"", "text/plain")
        return self._send(204, b"", "text/plain")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        endpoint = re.fullmatch(r"/api/linux-traffic/([A-Za-z0-9_.-]{1,64})", path)
        if endpoint:
            return self.accept_linux_traffic(endpoint.group(1))
        if path != "/api/topology":
            return self._send(404, b"not found\n", "text/plain")
        if EDIT_PASSWORD and not hmac.compare_digest(self.headers.get("X-Edit-Password", ""), EDIT_PASSWORD):
            time.sleep(1)
            return self._send(403, b'{"error":"wrong edit password"}', "application/json")
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 262144:
                raise ValueError("body too large or empty")
            body = json.loads(self.rfile.read(n))
            with topo_lock:
                base = body.get("base_rev") if isinstance(body, dict) else None
                if base != topology_doc()["rev"]:   # stale or old page: refuse instead of overwriting
                    return self._send(409, b'{"error":"conflict"}', "application/json")
                clean = sanitize_topology(body)
                save_topology(clean)
                clean = topology_doc()
        except (ValueError, TypeError, AttributeError) as e:
            return self._send(400, json.dumps({"error": str(e)}).encode(), "application/json")
        except OSError as e:
            log("topology save failed:", e)
            return self._send(500, b'{"error":"could not write layout"}', "application/json")
        return self._send(200, json.dumps({"ok": True, "topology": clean}).encode(), "application/json")

    def log_message(self, *a):
        pass


def main():
    SOURCES[:] = integrations.load()
    log("integrations: %s" % (", ".join(s.id for s in SOURCES) or "none configured"))
    hist_load()
    hist_backfill()
    signal.signal(signal.SIGTERM, lambda *_: (hist_save(), os._exit(0)))   # keep the history across restarts
    threading.Thread(target=loop, daemon=True).start()
    host, port = LISTEN.rsplit(":", 1)
    log("listening on", LISTEN)
    ThreadingHTTPServer((host, int(port)), Handler).serve_forever()
