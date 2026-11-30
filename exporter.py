#!/usr/bin/env python3
"""
homelab live: exporter + 3D live view of a home network (Python 3 standard library only).

Polls the services configured in the environment (Jellyfin, Plex, Freebox, Proxmox, Glances, Transmission,
Sonarr / Radarr, AdGuard Home), serves the three.js page in ./viz at /viz/, the live JSON at /api/state,
/api/history, /api/alerts, the layout at /api/topology and Prometheus metrics at /metrics.
Every integration is optional: leave its variables empty and it is skipped. See README.md.

Optional netflow mode (ENABLE_NETFLOW=1, Linux host with conntrack + docker socket): per-container
LAN / WAN / internal traffic and the measured throughput of Jellyfin streams.
"""
import hashlib
import hmac
import ssl
import http.client
import ipaddress
import base64
import collections
import calendar
import json
import signal
import re
import os
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN = os.environ.get("LISTEN", "0.0.0.0:9877")
INTERVAL = float(os.environ.get("INTERVAL", "5"))
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "").rstrip("/")
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "")
PLEX_URL = os.environ.get("PLEX_URL", "").rstrip("/")
PLEX_TOKEN = os.environ.get("PLEX_TOKEN", "")
# Proxmox VE (read-only API token, e.g. user monitor@pve with role PVEAuditor)
PVE_URL = os.environ.get("PVE_URL", "").rstrip("/")                  # https://<proxmox-ip>:8006
PVE_TOKEN_ID = os.environ.get("PVE_TOKEN_ID", "")                     # monitor@pve!viz
PVE_TOKEN_SECRET = os.environ.get("PVE_TOKEN_SECRET", "")
FREEBOX_HOST = os.environ.get("FREEBOX_HOST", "")                    # Freebox LAN IP, e.g. 192.168.1.254
FREEBOX_API_DOMAIN = os.environ.get("FREEBOX_API_DOMAIN", "")        # cert name, e.g. xxxx.fbxos.fr
FREEBOX_CA = os.environ.get("FREEBOX_CA", "")                        # Freebox intermediate CA (pem)
FREEBOX_APP_ID = os.environ.get("FREEBOX_APP_ID", "")
FREEBOX_APP_TOKEN = os.environ.get("FREEBOX_APP_TOKEN", "")
TRANSMISSION_URL = os.environ.get("TRANSMISSION_URL", "")           # http://host:9091/transmission/rpc
TRANSMISSION_USER = os.environ.get("TRANSMISSION_USER", "")
TRANSMISSION_PASS = os.environ.get("TRANSMISSION_PASS", "")
ARR = {app: (os.environ.get(app.upper() + "_URL", "").rstrip("/"), os.environ.get(app.upper() + "_API_KEY", ""))
       for app in ("sonarr", "radarr")}
ARR = {app: v for app, v in ARR.items() if v[0] and v[1]}
ADGUARD = [(os.environ.get("ADGUARD_%d_URL" % i, "").rstrip("/"), os.environ.get("ADGUARD_%d_USER" % i, ""),
            os.environ.get("ADGUARD_%d_PASS" % i, "")) for i in range(1, 6)]
ADGUARD = [a for a in ADGUARD if a[0]]
TUNNEL_CONTAINER = os.environ.get("TUNNEL_CONTAINER", "pangolin-site")   # remote-access tunnel (Pangolin site)
GLANCES_URL = os.environ.get("GLANCES_URL", "").rstrip("/")         # http://<nas-ip>:61208
GLANCES_IFACE = os.environ.get("GLANCES_IFACE", "")                  # main NIC; auto-detected if empty
PVE_FINGERPRINT = os.environ.get("PVE_FINGERPRINT", "").replace(":", "").lower()   # sha256 of the node cert
# Extra networks to treat as LAN (e.g. your IPv6 GUA prefix), comma separated.
LAN_CIDRS = [ipaddress.ip_network(c.strip(), strict=False)
             for c in os.environ.get("LAN_CIDRS", "").split(",") if c.strip()]
DOCKER_SOCK = "/var/run/docker.sock"
# Set ENABLE_NETFLOW=0 to run Jellyfin-only (no conntrack/docker needed, can run on any machine).
ENABLE_NETFLOW = os.environ.get("ENABLE_NETFLOW", "1") not in ("0", "false", "no")

lock = threading.Lock()
topo_lock = threading.Lock()   # serialises layout saves
counters = {}          # (container, direction, scope) -> bytes
conn_gauge = {}        # (container, scope) -> count
flows_prev = {}        # flow key -> (orig_bytes, reply_bytes)
peer_tx_rate = {}      # peer ip -> bytes/s sent to that peer (by any container/host)
jf_streams = []        # list of (labels dict, values dict)
jf_up = 0
jf_info = {}           # server name/version from /System/Info/Public
jf_info_ts = 0.0
plex_streams = []      # same shape as jf_streams
plex_up = 0
plex_info = {}
pve_state = {"up": 0}
gl_state = {"up": 0}
tr_state = {"up": 0}
adg_state = {"ts": 0.0}
arr_state = {"ts": 0.0, "items": [], "up": {}}
poster_cache = {}      # (app, id) -> (ts, bytes)
tr_session = {"id": "", "full_ts": 0.0, "torrents": []}
fbx_state = {"up": 0}
fbx_session = {"token": None}
fbx_ts = {}            # endpoint -> last fetch time (slow endpoints are polled less often)
gl_net = {}            # container name -> (rx_bytes, tx_bytes, ts, rx_bps, tx_bps)
gl_slow = {}           # system/uptime, refreshed every 60 s
gl_slow_ts = 0.0
gl_disk = {}           # disk name -> (read_bytes, write_bytes, ts, read_bps, write_bps)
WHOLE_DISK = re.compile(r"^(sd[a-z]+|nvme\d+n\d+|vd[a-z]+|hd[a-z]+)$")
pve_net = {}           # guest id -> {"in": bytes, "out": bytes, "ts": t, "rx_bps": .., "tx_bps": ..}
pve_ips = {}           # guest id -> [ips]
pve_ips_ts = 0.0
pve_node_net = {}      # node -> {"ts": fetch time, "rx_bps": .., "tx_bps": ..} from the node RRD (1-minute averages)
STATIC_DIR = os.path.realpath(os.environ.get("STATIC_DIR", os.path.join(os.path.dirname(__file__), "viz")))
STATE_DIR = os.environ.get("STATE_DIRECTORY") or os.environ.get("STATE_DIR") or STATIC_DIR
EDIT_PASSWORD = os.environ.get("EDIT_PASSWORD", "")   # optional: required to save the layout if set
NODE_KINDS = {"globe", "router", "switch", "server", "nas", "mini", "pc", "ap", "hypervisor", "lxc", "vm"}
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".json": "application/json",
        ".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png"}


# ---------------------------------------------------------------- helpers
class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self._path)


def docker_containers():
    """Return {ip: name} for container IPs, and set of host-network containers."""
    ipmap = {}
    try:
        c = UnixHTTPConnection(DOCKER_SOCK)
        c.request("GET", "/containers/json")
        data = json.loads(c.getresponse().read())
        c.close()
    except Exception as e:
        print("docker query failed:", e, flush=True)
        return ipmap
    for ct in data:
        name = ct["Names"][0].lstrip("/") if ct.get("Names") else ct["Id"][:12]
        for net in (ct.get("NetworkSettings") or {}).get("Networks", {}).values():
            for key in ("IPAddress", "GlobalIPv6Address"):
                ip = net.get(key)
                if ip:
                    ipmap[ip] = name
    return ipmap


def host_ips():
    ips = set()
    try:
        out = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=5).stdout
        for iface in json.loads(out):
            for a in iface.get("addr_info", []):
                ips.add(a["local"])
    except Exception as e:
        print("ip addr failed:", e, flush=True)
    return ips


def classify(ip, ipmap, hostset):
    if ip in ipmap or ip in hostset:
        return "internal"
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "wan"
    if addr.is_loopback:
        return "local"
    if any(addr in n for n in LAN_CIDRS):
        return "lan"
    if addr.is_private or addr.is_link_local:
        return "lan"
    return "wan"


def parse_conntrack():
    """Yield (key, orig dict, reply dict) from `conntrack -L -o extended`."""
    out = subprocess.run(["conntrack", "-L", "-o", "extended"], capture_output=True,
                         text=True, timeout=20).stdout
    for line in out.splitlines():
        parts = line.split()
        orig, reply, cur = {}, {}, None
        for p in parts:
            if "=" not in p:
                continue
            k, v = p.split("=", 1)
            if k == "src":
                cur = orig if not orig else reply
            if cur is not None and k not in cur:
                cur[k] = v
        if "bytes" not in orig or "src" not in reply:
            continue
        proto = parts[2] if len(parts) > 2 else "?"
        key = (proto, orig.get("src"), orig.get("dst"), orig.get("sport"), orig.get("dport"))
        yield key, orig, reply


def attribute(orig, reply, ipmap, hostset):
    """
    Work out (container, peer_ip, container_is_originator) for a flow.
    Returns None if the flow doesn't involve this host.
    """
    o_src, o_dst, r_src = orig["src"], orig["dst"], reply["src"]
    # Container initiated (outbound, maybe SNAT/masquerade)
    if o_src in ipmap:
        return ipmap[o_src], o_dst, True
    # Inbound DNAT to a container (published port): reply comes from the container
    if r_src in ipmap:
        return ipmap[r_src], o_src, False
    # Host (or host-network container) initiated
    if o_src in hostset:
        return "host", o_dst, True
    # Inbound to the host itself / host-network container
    if o_dst in hostset or r_src in hostset:
        return "host", o_src, False
    return None


# ---------------------------------------------------------------- collectors
def collect_conntrack():
    ipmap = docker_containers()
    hostset = host_ips()
    seen = {}
    conns = {}
    peer_tx = {}
    deltas = {}
    for key, orig, reply in parse_conntrack():
        att = attribute(orig, reply, ipmap, hostset)
        if not att:
            continue
        container, peer, originator = att
        ob, rb = int(orig.get("bytes", 0)), int(reply.get("bytes", 0))
        seen[key] = (ob, rb)
        pob, prb = flows_prev.get(key, (0, 0))
        d_o = ob - pob if ob >= pob else ob
        d_r = rb - prb if rb >= prb else rb
        # originator: orig bytes = container tx; else orig bytes = container rx
        tx, rx = (d_o, d_r) if originator else (d_r, d_o)
        scope = classify(peer, ipmap, hostset)
        for direction, n in (("tx", tx), ("rx", rx)):
            if n:
                k = (container, direction, scope)
                deltas[k] = deltas.get(k, 0) + n
        conns[(container, scope)] = conns.get((container, scope), 0) + 1
        if tx:
            peer_tx[peer] = peer_tx.get(peer, 0) + tx
    with lock:
        for k, n in deltas.items():
            counters[k] = counters.get(k, 0) + n
        conn_gauge.clear()
        conn_gauge.update(conns)
        flows_prev.clear()
        flows_prev.update(seen)
        peer_tx_rate.clear()
        for ip, n in peer_tx.items():
            peer_tx_rate[ip] = n / INTERVAL


def _ticks_ratio(pos, total):
    try:
        return max(0.0, min(1.0, float(pos) / float(total))) if total else 0.0
    except (TypeError, ValueError):
        return 0.0


def collect_jellyfin():
    global jf_up, jf_info_ts
    if not (JELLYFIN_URL and JELLYFIN_API_KEY):
        return
    if time.time() - jf_info_ts > 60:
        try:
            with urllib.request.urlopen(JELLYFIN_URL + "/System/Info/Public", timeout=5) as r:
                info = json.loads(r.read())
            jf_info.update(name=info.get("ServerName", ""), version=info.get("Version", ""))
            jf_info_ts = time.time()
        except Exception as e:
            print("jellyfin info failed:", e, flush=True)
    try:
        req = urllib.request.Request(JELLYFIN_URL + "/Sessions",
                                     headers={"Authorization": 'MediaBrowser Token="%s"' % JELLYFIN_API_KEY})
        with urllib.request.urlopen(req, timeout=5) as r:
            sessions = json.loads(r.read())
        up = 1
    except Exception as e:
        print("jellyfin query failed:", e, flush=True)
        sessions, up = [], 0
    ipmap = {}
    streams = []
    for s in sessions:
        item = s.get("NowPlayingItem")
        if not item:
            continue
        ps = s.get("PlayState") or {}
        ti = s.get("TranscodingInfo") or {}
        remote = (s.get("RemoteEndPoint") or "").strip()
        if remote.startswith("::ffff:"):
            remote = remote[7:]
        title = item.get("Name", "?")
        if item.get("SeriesName"):
            se = "S%02dE%02d" % (item.get("ParentIndexNumber") or 0, item.get("IndexNumber") or 0)
            title = "%s - %s - %s" % (item["SeriesName"], se, title)
        elif item.get("ProductionYear"):
            title = "%s (%s)" % (title, item["ProductionYear"])
        video = next((m for m in item.get("MediaStreams", []) if m.get("Type") == "Video"), {})
        src_bitrate = item.get("Bitrate") or sum(
            (m.get("BitRate") or 0) for m in item.get("MediaStreams", [])
            if m.get("Type") in ("Video", "Audio"))
        play_method = ps.get("PlayMethod") or ("Transcode" if ti else "DirectPlay")
        if ti and not ti.get("IsVideoDirect", True):
            res = "%sp" % ti.get("Height") if ti.get("Height") else ""
            vcodec = ti.get("VideoCodec") or video.get("Codec", "")
        else:
            res = "%sp" % video.get("Height") if video.get("Height") else ""
            vcodec = video.get("Codec", "")
        labels = {
            "session": s.get("Id", "")[:12],
            "user": s.get("UserName", ""),
            "client": s.get("Client", ""),
            "device": s.get("DeviceName", ""),
            "title": title,
            "media_type": item.get("Type", ""),
            "play_method": play_method,
            "video_codec": vcodec or "",
            "resolution": res,
            "remote_ip": remote,
            "scope": classify(remote, ipmap, set()) if remote else "unknown",
        }
        values = {
            "bitrate": ti.get("Bitrate") or src_bitrate or 0,
            "progress": _ticks_ratio(ps.get("PositionTicks"), item.get("RunTimeTicks")),
            "paused": 1 if ps.get("IsPaused") else 0,
        }
        img = item.get("SeriesId") if item.get("SeriesId") and item.get("SeriesPrimaryImageTag") else item.get("Id")
        values["poster"] = "/api/poster/jellyfin/%s" % img if img and re.fullmatch(r"[0-9a-f]{32}", img) else None
        streams.append((labels, values))
    with lock:
        jf_up = up
        jf_streams.clear()
        for labels, values in streams:
            values["measured"] = peer_tx_rate.get(labels["remote_ip"], 0.0) * 8
            jf_streams.append((labels, values))


def collect_plex():
    """Active sessions from Plex Media Server /status/sessions."""
    global plex_up
    if not (PLEX_URL and PLEX_TOKEN):
        return
    hdrs = {"X-Plex-Token": PLEX_TOKEN, "Accept": "application/json"}
    try:
        req = urllib.request.Request(PLEX_URL + "/status/sessions", headers=hdrs)
        with urllib.request.urlopen(req, timeout=5) as r:
            items = (json.loads(r.read()).get("MediaContainer") or {}).get("Metadata") or []
        up = 1
        if not plex_info:
            req = urllib.request.Request(PLEX_URL + "/", headers=hdrs)
            with urllib.request.urlopen(req, timeout=5) as r:
                mc = json.loads(r.read()).get("MediaContainer") or {}
            plex_info.update(name=mc.get("friendlyName", "Plex"), version=mc.get("version", ""))
    except Exception as e:
        print("plex query failed:", e, flush=True)
        items, up = [], 0
    streams = []
    for m in items:
        player = m.get("Player") or {}
        sess = m.get("Session") or {}
        ts = m.get("TranscodeSession") or {}
        medias = m.get("Media") or [{}]
        media = next((x for x in medias if x.get("selected")), medias[0])
        title = m.get("title", "?")
        if m.get("type") == "episode":
            title = "%s - S%02dE%02d - %s" % (m.get("grandparentTitle", ""), m.get("parentIndex") or 0,
                                              m.get("index") or 0, title)
        elif m.get("type") == "track":
            title = "%s - %s" % (m.get("grandparentTitle", ""), title)
        elif m.get("year"):
            title = "%s (%s)" % (title, m["year"])
        decisions = (ts.get("videoDecision"), ts.get("audioDecision"))
        if not ts:
            method = "DirectPlay"
        elif "transcode" in decisions:
            method = "Transcode"
        else:
            method = "DirectStream"
        res = str(media.get("videoResolution") or "")
        res = {"4k": "2160p", "sd": "480p"}.get(res.lower(), res + "p" if res.isdigit() else res)
        vcodec = media.get("videoCodec") or ""
        if ts.get("videoDecision") == "transcode":
            vcodec = ts.get("videoCodec") or vcodec
            if ts.get("height"):
                res = "%sp" % ts["height"]
        remote = player.get("address") or ""
        if remote.startswith("::ffff:"):
            remote = remote[7:]
        scope = sess.get("location") or (classify(remote, {}, set()) if remote else "unknown")
        if scope not in ("lan", "wan"):
            scope = "lan" if player.get("local") else "wan"
        kbps = sess.get("bandwidth") or media.get("bitrate") or 0
        labels = {
            "session": str(sess.get("id") or m.get("sessionKey", ""))[:12],
            "user": (m.get("User") or {}).get("title", ""),
            "client": player.get("product", ""),
            "device": player.get("title") or player.get("device", ""),
            "title": title,
            "media_type": (m.get("type") or "").capitalize(),
            "play_method": method,
            "video_codec": vcodec,
            "resolution": res,
            "remote_ip": remote,
            "scope": scope,
        }
        dur = m.get("duration") or 0
        values = {
            "bitrate": int(kbps) * 1000,
            "progress": max(0.0, min(1.0, (m.get("viewOffset") or 0) / dur)) if dur else 0.0,
            "paused": 1 if player.get("state") == "paused" else 0,
            "measured": 0.0,
        }
        key = str(m.get("grandparentRatingKey") if m.get("type") in ("episode", "track") and m.get("grandparentRatingKey")
                  else m.get("ratingKey") or "")
        values["poster"] = "/api/poster/plex/%s" % key if key.isdigit() else None
        streams.append((labels, values))
    with lock:
        plex_up = up
        plex_streams[:] = streams


def pve_get(path):
    """GET a Proxmox API path. TLS is pinned to PVE_FINGERPRINT (self-signed node cert) when set."""
    u = urllib.parse.urlsplit(PVE_URL)
    if PVE_FINGERPRINT:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE        # identity is checked by the pin below instead
    else:
        ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(u.hostname, u.port or 8006, context=ctx, timeout=6)
    try:
        conn.connect()
        if PVE_FINGERPRINT:
            got = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
            if not hmac.compare_digest(got, PVE_FINGERPRINT):
                raise ssl.SSLError("Proxmox certificate fingerprint mismatch (got %s)" % got)
        conn.request("GET", "/api2/json" + path,
                     headers={"Authorization": "PVEAPIToken=%s=%s" % (PVE_TOKEN_ID, PVE_TOKEN_SECRET)})
        r = conn.getresponse()
        body = r.read()
        if r.status != 200:
            raise RuntimeError("HTTP %d on %s" % (r.status, path))
        return json.loads(body).get("data")
    finally:
        conn.close()


def _guest_ips(g):
    """Best effort: LXC interfaces always, QEMU only with the guest agent."""
    try:
        if g["type"] == "lxc":
            data = pve_get("/nodes/%s/lxc/%s/interfaces" % (g["node"], g["vmid"])) or []
            addrs = [i.get("inet", "") for i in data if i.get("name") != "lo"]
        else:
            data = (pve_get("/nodes/%s/qemu/%s/agent/network-get-interfaces" % (g["node"], g["vmid"])) or {}).get("result", [])
            addrs = [a.get("ip-address", "") + "/" for i in data if i.get("name") != "lo"
                     for a in i.get("ip-addresses", []) if a.get("ip-address-type") == "ipv4"]
        return [a.split("/")[0] for a in addrs if a and not a.startswith("127.")]
    except Exception:
        return None


def _fbx_ctx():
    c = ssl.create_default_context(cafile=FREEBOX_CA)
    c.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN     # trust anchor = Freebox intermediate CA
    c.verify_flags &= ~ssl.VERIFY_X509_STRICT           # the box's leaf cert has no AKI extension
    return c


def _fbx_call(method, path, body=None, auth=True):
    conn = http.client.HTTPSConnection(FREEBOX_API_DOMAIN, context=_fbx_ctx(), timeout=8)
    conn.sock = _fbx_ctx().wrap_socket(socket.create_connection((FREEBOX_HOST, 443), 8), server_hostname=FREEBOX_API_DOMAIN)
    headers = {"Content-Type": "application/json", "Host": FREEBOX_API_DOMAIN}
    if auth and fbx_session["token"]:
        headers["X-Fbx-App-Auth"] = fbx_session["token"]
    try:
        conn.request(method, "/api/v16" + path, body=json.dumps(body) if body else None, headers=headers)
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


def fbx_get(path):
    """GET with automatic (re)login: session password = hmac-sha1(app_token, challenge)."""
    for attempt in (0, 1):
        if not fbx_session["token"]:
            ch = _fbx_call("GET", "/login/", auth=False)["result"]["challenge"]
            pw = hmac.new(FREEBOX_APP_TOKEN.encode(), ch.encode(), hashlib.sha1).hexdigest()
            r = _fbx_call("POST", "/login/session/", {"app_id": FREEBOX_APP_ID, "password": pw}, auth=False)
            if not r.get("success"):
                raise RuntimeError("freebox login failed: %s" % r.get("error_code"))
            fbx_session["token"] = r["result"]["session_token"]
        r = _fbx_call("GET", path)
        if r.get("success"):
            return r.get("result")
        if r.get("error_code") in ("auth_required", "invalid_session") and attempt == 0:
            fbx_session["token"] = None
            continue
        raise RuntimeError("freebox %s: %s" % (path, r.get("error_code")))


def _fbx_due(key, every):
    now = time.time()
    if now - fbx_ts.get(key, 0) >= every:
        fbx_ts[key] = now
        return True
    return False


fbx_vpn_prev = {}   # connection id -> (rx_bytes, tx_bytes, ts, rx_bps, tx_bps)


def _fbx_vpn():
    """VPN server: which servers run, who may connect (from the IP reservations - never /vpn/user/, which holds
    the WireGuard private keys) and the live connections with rates from their byte counters."""
    if _fbx_due("vpn_cfg", 30):
        fbx_state["_vpn_servers"] = [{"name": v.get("name"), "type": v.get("type"), "state": v.get("state")} for v in fbx_get("/vpn/") or []]
        pool = fbx_get("/vpn/ip_pool/") or {}
        fbx_state["_vpn_users"] = [{"login": r.get("login"), "ip": r.get("ip")} for r in pool.get("reservations") or []]
    servers = fbx_state.get("_vpn_servers") or []
    if not any(v["state"] == "started" for v in servers):
        fbx_vpn_prev.clear()
        return {"servers": servers, "users": fbx_state.get("_vpn_users") or [], "conns": []}
    now, conns, seen = time.time(), [], set()
    for c in fbx_get("/vpn/connection/") or []:
        cid, rx, tx = c.get("id"), c.get("rx_bytes") or 0, c.get("tx_bytes") or 0
        seen.add(cid)
        prev = fbx_vpn_prev.get(cid)
        if prev is None or rx < prev[0] or tx < prev[1]:
            fbx_vpn_prev[cid] = (rx, tx, now, 0.0, 0.0)
        elif rx != prev[0] or tx != prev[1]:
            dt = max(now - prev[2], 1.0)
            fbx_vpn_prev[cid] = (rx, tx, now, (rx - prev[0]) * 8 / dt, (tx - prev[1]) * 8 / dt)
        elif now - prev[2] > 30:
            fbx_vpn_prev[cid] = (rx, tx, prev[2], 0.0, 0.0)
        r = fbx_vpn_prev[cid]
        # seen from the box: rx = from the client (its upload), tx = to the client (its download)
        conns.append({"id": cid, "user": c.get("user") or "?", "vpn": c.get("vpn"), "src_ip": c.get("src_ip"),
                      "local_ip": c.get("local_ip"), "since": c.get("auth_time"), "auth": bool(c.get("authenticated")),
                      "down_bps": r[4], "up_bps": r[3], "down_bytes": tx, "up_bytes": rx})
    for cid in list(fbx_vpn_prev):
        if cid not in seen:
            del fbx_vpn_prev[cid]
    return {"servers": servers, "users": fbx_state.get("_vpn_users") or [], "conns": conns}


def collect_freebox():
    if not (FREEBOX_HOST and FREEBOX_APP_TOKEN):
        return
    try:
        c = fbx_get("/connection/")
        conn = {"state": c.get("state"), "media": c.get("media"), "type": c.get("type"), "ipv4": c.get("ipv4"),
                "rx_bps": (c.get("rate_down") or 0) * 8, "tx_bps": (c.get("rate_up") or 0) * 8,
                "bw_down": c.get("bandwidth_down"), "bw_up": c.get("bandwidth_up")}
        update = {"up": 1, "connection": conn}
        if _fbx_due("system", 30):
            sy = fbx_get("/system/")
            update["system"] = {"firmware": sy.get("firmware_version"), "uptime": "%dd %dh" % divmod((sy.get("uptime_val") or 0) // 3600, 24),
                                "model": (sy.get("model_info") or {}).get("pretty_name"),
                                "sensors": [{"name": x.get("name"), "value": x.get("value")} for x in sy.get("sensors", [])],
                                "fans": [{"name": x.get("name"), "value": x.get("value")} for x in sy.get("fans", [])]}
        if _fbx_due("hosts", 10):
            hosts = []
            for h in fbx_get("/lan/browser/pub/") or []:
                if not h.get("active"):
                    continue
                ap = h.get("access_point") or {}
                wi = ap.get("wifi_information") or {}
                hosts.append({
                    "mac": (h.get("l2ident") or {}).get("id"), "name": h.get("primary_name") or "",
                    "type": h.get("host_type") or "", "vendor": h.get("vendor_name") or "",
                    "ips": [x["addr"] for x in h.get("l3connectivities", []) if x.get("af") == "ipv4" and x.get("active")],
                    "addrs": [x["addr"] for x in h.get("l3connectivities", []) if x.get("addr")],
                    "conn": ap.get("connectivity_type") or "",
                    "band": wi.get("band"), "signal": wi.get("signal"), "ssid": wi.get("ssid"), "standard": wi.get("standard"),
                    "phy_down_mbps": (wi.get("phy_tx_rate") or 0) / 10, "phy_up_mbps": (wi.get("phy_rx_rate") or 0) / 10,
                    # rates are seen from the box: its tx = the device's download
                    "down_bps": (ap.get("tx_rate") or 0) * 8, "up_bps": (ap.get("rx_rate") or 0) * 8,
                })
            update["hosts"] = hosts
        if _fbx_due("switch", 10):
            fbx_state["_ports"] = [{"id": p.get("id"), "name": p.get("name") or "Ethernet %s" % p.get("id"),
                                    "link": p.get("link"), "speed": p.get("speed"), "duplex": p.get("duplex"),
                                    "macs": [m.get("mac") for m in p.get("mac_list") or []]}
                                   for p in fbx_get("/switch/status/") or []]
        ports = []
        for p in fbx_state.get("_ports", []):
            p = dict(p, rx_bps=0, tx_bps=0)
            if p["link"] == "up":
                try:
                    st = fbx_get("/switch/port/%s/stats" % p["id"])
                    # seen from the box: rx = from the device, tx = to the device
                    p["rx_bps"], p["tx_bps"] = (st.get("rx_bytes_rate") or 0) * 8, (st.get("tx_bytes_rate") or 0) * 8
                except Exception as e:
                    print("freebox port stats failed:", e, flush=True)
            ports.append(p)
        update["ports"] = sorted(ports, key=lambda p: p["id"])
        try:
            update["vpn"] = _fbx_vpn()
        except Exception as e:
            print("freebox vpn failed:", e, flush=True)
    except Exception as e:
        print("freebox query failed:", e, flush=True)
        fbx_session["token"] = None
        with lock:
            fbx_state["up"] = 0
        return
    with lock:
        fbx_state.update(update)


def tr_call(method, args=None):
    """Transmission RPC with the X-Transmission-Session-Id handshake (409 -> retry with the new id)."""
    headers = {"Content-Type": "application/json"}
    if TRANSMISSION_USER:
        headers["Authorization"] = "Basic " + base64.b64encode(
            ("%s:%s" % (TRANSMISSION_USER, TRANSMISSION_PASS)).encode()).decode()
    body = json.dumps({"method": method, "arguments": args or {}}).encode()
    for _ in range(2):
        headers["X-Transmission-Session-Id"] = tr_session["id"]
        try:
            with urllib.request.urlopen(urllib.request.Request(TRANSMISSION_URL, body, headers), timeout=8) as r:
                res = json.loads(r.read())
            if res.get("result") != "success":
                raise RuntimeError("transmission %s: %s" % (method, res.get("result")))
            return res.get("arguments") or {}
        except urllib.error.HTTPError as e:
            if e.code == 409:
                tr_session["id"] = e.headers.get("X-Transmission-Session-Id", "")
                continue
            raise RuntimeError("transmission HTTP %d" % e.code)
    raise RuntimeError("transmission session handshake failed")


TR_STATUS = {0: "stopped", 1: "check wait", 2: "checking", 3: "queued", 4: "downloading", 5: "queued seed", 6: "seeding"}


def collect_transmission():
    if not TRANSMISSION_URL:
        return
    now = time.time()
    try:
        st = tr_call("session-stats")
        if now - tr_session["full_ts"] >= 10:   # the torrent list is bigger: every 10 s
            tr_session["torrents"] = tr_call("torrent-get", {"fields": [
                "id", "name", "status", "percentDone", "rateDownload", "rateUpload", "peersConnected",
                "uploadRatio", "eta", "totalSize", "error"]}).get("torrents", [])
            tr_session["full_ts"] = now
    except Exception as e:
        print("transmission query failed:", e, flush=True)
        with lock:
            tr_state.clear()
            tr_state["up"] = 0
        return
    ts = tr_session["torrents"]
    busy = sorted((t for t in ts if t.get("rateDownload") or t.get("rateUpload") or t.get("status") == 4),
                  key=lambda t: -((t.get("rateDownload") or 0) + (t.get("rateUpload") or 0)))
    count = lambda code: sum(1 for t in ts if t.get("status") == code)
    with lock:
        tr_state.clear()
        tr_state.update(
            up=1, ip=urllib.parse.urlsplit(TRANSMISSION_URL).hostname,
            dl_bps=(st.get("downloadSpeed") or 0) * 8, ul_bps=(st.get("uploadSpeed") or 0) * 8,
            total=len(ts), downloading=count(4), seeding=count(6), stopped=count(0),
            errors=sum(1 for t in ts if t.get("error")), transferring=len(busy),
            torrents=[{"name": t.get("name", ""), "status": TR_STATUS.get(t.get("status"), "?"),
                       "pct": t.get("percentDone") or 0, "dl_bps": (t.get("rateDownload") or 0) * 8,
                       "ul_bps": (t.get("rateUpload") or 0) * 8, "peers": t.get("peersConnected") or 0,
                       "ratio": t.get("uploadRatio"), "eta": t.get("eta"), "size": t.get("totalSize") or 0}
                      for t in busy[:10]])


def arr_get(app, path):
    url, key = ARR[app]
    with urllib.request.urlopen(urllib.request.Request(url + path, headers={"X-Api-Key": key}), timeout=8) as r:
        return json.loads(r.read())


def collect_arr():
    """Sonarr/Radarr download queues (every 15 s): what is being downloaded, with its poster."""
    if not ARR or time.time() - arr_state["ts"] < 15:
        return
    items, up = [], {}
    for app in ARR:
        try:
            inc = "includeSeries=true&includeEpisode=true" if app == "sonarr" else "includeMovie=true"
            recs = arr_get(app, "/api/v3/queue?pageSize=100&" + inc).get("records", [])
            up[app] = 1
        except Exception as e:
            print("%s queue failed: %s" % (app, e), flush=True)
            up[app] = 0
            continue
        for r in recs:
            media = r.get("series") or r.get("movie") or {}
            mid = r.get("seriesId") if app == "sonarr" else r.get("movieId")
            ep = r.get("episode") or {}
            size, left = r.get("size") or 0, r.get("sizeleft") or 0
            items.append({
                "app": app, "media_id": mid, "title": media.get("title") or r.get("title", ""), "year": media.get("year"),
                "episode": ("S%02dE%02d" % (ep["seasonNumber"], ep["episodeNumber"]) + (" · " + ep["title"] if ep.get("title") else ""))
                if ep.get("seasonNumber") is not None and ep.get("episodeNumber") is not None else "",
                "release": r.get("title", ""), "status": r.get("status", ""), "state": r.get("trackedDownloadState", ""),
                "client": r.get("downloadClient", ""), "size": size, "progress": (1 - left / size) if size else 0,
                "timeleft": r.get("timeleft"),
                "poster": "/api/poster/%s/%s" % (app, mid) if mid else None,
                "warnings": [m for x in r.get("statusMessages") or [] for m in x.get("messages") or []][:2],
            })
    with lock:
        arr_state.update(ts=time.time(), items=items, up=up)


# ---------------------------------------------------------------- new & upcoming media
media_state = {"ts": 0.0, "recent": [], "upcoming": []}


def _jf_get(path):
    req = urllib.request.Request(JELLYFIN_URL + path, headers={"Authorization": 'MediaBrowser Token="%s"' % JELLYFIN_API_KEY})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def _iso_ts(v):
    """'2026-11-27T15:23:05.6606837Z' -> epoch seconds (fractions dropped)."""
    try:
        return calendar.timegm(time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0


def _recent_jellyfin():
    """Newest movies/episodes; episodes of the same series are grouped into one entry."""
    items = _jf_get("/Items?SortBy=DateCreated&SortOrder=Descending&IncludeItemTypes=Movie,Episode&Recursive=true"
                    "&Limit=120&Fields=DateCreated,ProductionYear").get("Items") or []
    out, by_series = [], {}
    for it in items:
        added = _iso_ts(it.get("DateCreated") or "")
        if it.get("Type") == "Episode" and it.get("SeriesId"):
            g = by_series.get(it["SeriesId"])
            if g is None:
                pid = it["SeriesId"] if it.get("SeriesPrimaryImageTag") else None
                g = by_series[it["SeriesId"]] = {"app": "jellyfin", "kind": "series", "title": it.get("SeriesName") or "", "added": added,
                                                "eps": [], "poster": "/api/poster/jellyfin/%s" % pid if pid and re.fullmatch(r"[0-9a-f]{32}", pid) else None}
                out.append(g)
            g["eps"].append((it.get("ParentIndexNumber"), it.get("IndexNumber"), it.get("Name") or ""))
        elif it.get("Type") == "Movie":
            iid = it.get("Id") or ""
            out.append({"app": "jellyfin", "kind": "movie", "title": it.get("Name") or "", "year": it.get("ProductionYear"), "added": added,
                        "poster": "/api/poster/jellyfin/%s" % iid if (it.get("ImageTags") or {}).get("Primary") and re.fullmatch(r"[0-9a-f]{32}", iid) else None})
    for g in by_series.values():
        eps = g.pop("eps")
        if len(eps) == 1 and eps[0][0] is not None and eps[0][1] is not None:
            g["sub"] = "S%02dE%02d · %s" % eps[0]
        else:
            seasons = sorted({e[0] for e in eps if e[0] is not None})
            g["sub"] = "%d new episodes%s" % (len(eps), " · season %s" % ", ".join(map(str, seasons)) if seasons else "")
    return out[:14]


def _recent_plex():
    hdrs = {"X-Plex-Token": PLEX_TOKEN, "Accept": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(PLEX_URL + "/library/recentlyAdded?X-Plex-Container-Start=0&X-Plex-Container-Size=30",
                                                       headers=hdrs), timeout=10) as r:
        items = (json.loads(r.read()).get("MediaContainer") or {}).get("Metadata") or []
    out, seen = [], {}
    for it in items:
        t = it.get("type")
        if t == "movie":
            out.append({"app": "plex", "kind": "movie", "title": it.get("title") or "", "year": it.get("year"), "added": it.get("addedAt") or 0,
                        "poster": "/api/poster/plex/%s" % it["ratingKey"] if str(it.get("ratingKey", "")).isdigit() else None})
        elif t in ("season", "episode"):
            show = str(it.get("parentRatingKey") if t == "season" else it.get("grandparentRatingKey") or "")
            title = it.get("parentTitle") if t == "season" else it.get("grandparentTitle")
            g = seen.get(show)
            if g is None:
                g = seen[show] = {"app": "plex", "kind": "series", "title": title or "", "added": it.get("addedAt") or 0, "parts": [],
                                  "poster": "/api/poster/plex/%s" % show if show.isdigit() else None}
                out.append(g)
            g["parts"].append(it.get("title") or "")
    for g in seen.values():
        g["sub"] = ", ".join(g.pop("parts")[:3])
    return out[:14]


def _upcoming():
    """Next 14 days: Sonarr episodes not downloaded yet, Radarr movies whose release falls in the window."""
    now = time.time()
    start, end = time.strftime("%Y-%m-%d", time.gmtime(now - 86400)), time.strftime("%Y-%m-%d", time.gmtime(now + 14 * 86400))
    out = []
    if "sonarr" in ARR:
        eps = arr_get("sonarr", "/api/v3/calendar?start=%s&end=%s&unmonitored=false&includeSeries=true" % (start, end))
        groups = {}
        for e in eps:
            t = _iso_ts(e.get("airDateUtc") or "")
            if e.get("hasFile") or t < now - 6 * 3600:
                continue
            key = (e.get("seriesId"), time.strftime("%Y-%m-%d", time.localtime(t)))
            g = groups.get(key)
            if g is None:
                g = groups[key] = {"app": "sonarr", "kind": "episode", "title": (e.get("series") or {}).get("title") or "", "when": t, "eps": [],
                                   "poster": "/api/poster/sonarr/%d" % e["seriesId"] if isinstance(e.get("seriesId"), int) else None}
                out.append(g)
            g["eps"].append((e.get("seasonNumber"), e.get("episodeNumber"), e.get("title") or ""))
        for g in groups.values():
            eps = sorted(g.pop("eps"), key=lambda x: (x[0] or 0, x[1] or 0))
            g["sub"] = ("S%02dE%02d · %s" % eps[0]) if len(eps) == 1 else "S%02dE%02d–E%02d" % (eps[0][0] or 0, eps[0][1] or 0, eps[-1][1] or 0)
    if "radarr" in ARR:
        for m in arr_get("radarr", "/api/v3/calendar?start=%s&end=%s&unmonitored=false" % (start, end)):
            if m.get("hasFile"):
                continue
            dates = [(_iso_ts(m.get(k) or ""), lbl) for k, lbl in (("digitalRelease", "digital release"), ("physicalRelease", "Blu-ray release"), ("inCinemas", "in cinemas"))]
            dates = [d for d in dates if now - 86400 <= d[0] <= now + 14 * 86400]
            if not dates:
                continue
            t, lbl = min(dates)
            out.append({"app": "radarr", "kind": "movie", "title": m.get("title") or "", "year": m.get("year"), "when": t, "sub": lbl,
                        "poster": "/api/poster/radarr/%d" % m["id"] if isinstance(m.get("id"), int) else None})
    out.sort(key=lambda x: x["when"])
    return out[:16]


def collect_media():
    """Recently added (Jellyfin, else Plex) and coming up (Sonarr/Radarr calendars), every 10 min."""
    if time.time() - media_state["ts"] < 600:
        return
    media_state["ts"] = time.time()
    recent, upcoming = None, None
    try:
        if JELLYFIN_URL and JELLYFIN_API_KEY:
            recent = _recent_jellyfin()
        elif PLEX_URL and PLEX_TOKEN:
            recent = _recent_plex()
    except Exception as e:
        print("recently added failed:", e, flush=True)
    try:
        if ARR:
            upcoming = _upcoming()
    except Exception as e:
        print("calendar failed:", e, flush=True)
    with lock:
        if recent is not None:
            media_state["recent"] = recent
        if upcoming is not None:
            media_state["upcoming"] = upcoming


# ---------------------------------------------------------------- alerts
alert_seen = {}   # id -> first time the condition was seen


def compute_alerts():
    """Conditions worth a look. Each needs to last `grace` seconds before it shows (no alert for a blip)."""
    cands = []   # (id, level, text, target, grace)
    def add(i, lvl, txt, tgt=None, grace=60):
        cands.append((i, lvl, txt, tgt, grace))
    with lock:
        if FREEBOX_HOST:
            if not fbx_state.get("up"):
                add("fbx-api", "warn", "Freebox API unreachable", "fbx", 120)
            else:
                c = fbx_state.get("connection") or {}
                if c.get("state") and c["state"] != "up":
                    add("inet", "crit", "Internet connection %s" % c["state"], "fbx", 30)
        if GLANCES_URL:
            if not gl_state.get("up"):
                add("glances", "warn", "NAS metrics (Glances) unreachable", "nas", 120)
            else:
                h = gl_state.get("host") or {}
                if h.get("temp") is not None and h["temp"] >= 75:
                    add("nas-temp", "crit" if h["temp"] >= 85 else "warn", "NAS CPU at %.0f°C" % h["temp"], "nas", 120)
                if h.get("mem_total") and h.get("mem_used", 0) / h["mem_total"] >= .9:
                    add("nas-mem", "warn", "NAS RAM %.0f%% used" % (100.0 * h["mem_used"] / h["mem_total"]), "nas", 300)
                for v in (gl_state.get("storage") or {}).get("volumes") or []:
                    if v["percent"] >= 85:
                        add("vol-" + v["name"], "crit" if v["percent"] >= 95 else "warn",
                            "%s %.0f%% full (%s free)" % (v["name"], v["percent"], _human(v["free"])), "nas", 0)
                for c in gl_state.get("containers") or []:
                    st = (c.get("status") or "").lower()
                    if st == "unhealthy":
                        add("ctr-" + c["name"], "crit", "%s unhealthy" % c["name"], "nas", 60)
                    elif st not in ("running", "healthy", "starting"):
                        # 10 min grace: the nightly backup stops and restarts containers
                        add("ctr-" + c["name"], "warn", "%s %s" % (c["name"], st or "stopped"), "nas", 600)
        if PVE_URL:
            if not pve_state.get("up"):
                add("pve", "warn", "Proxmox API unreachable", "pve", 120)
            else:
                for n in pve_state.get("nodes") or []:
                    if n.get("maxmem") and n.get("mem", 0) / n["maxmem"] >= .9:
                        add("pve-mem-" + n["node"], "warn", "Proxmox %s RAM %.0f%% used" % (n["node"], 100.0 * n["mem"] / n["maxmem"]), "pve", 300)
                    if (n.get("cpu") or 0) >= .9:
                        add("pve-cpu-" + n["node"], "warn", "Proxmox %s CPU %.0f%%" % (n["node"], 100.0 * n["cpu"]), "pve", 300)
        if JELLYFIN_URL and not jf_up:
            add("jellyfin", "warn", "Jellyfin unreachable", None, 120)
        if PLEX_URL and not plex_up:
            add("plex", "warn", "Plex unreachable", None, 120)
        for i in adg_state.get("instances") or []:
            if not i.get("up"):
                add("adg-" + i["host"], "warn", "AdGuard %s unreachable" % i["host"], "fbx", 120)
            elif not i.get("protection"):
                add("adg-prot-" + i["host"], "warn", "AdGuard %s protection off" % i["host"], "fbx", 60)
        if TRANSMISSION_URL:
            if not tr_state.get("up"):
                add("tr", "warn", "Transmission unreachable", "nas", 300)
            elif tr_state.get("errors"):
                add("tr-err", "warn", "%d torrent%s in error" % (tr_state["errors"], "s" if tr_state["errors"] > 1 else ""), "nas", 300)
        for app, ok in (arr_state.get("up") or {}).items():
            if not ok:
                add("arr-" + app, "warn", "%s unreachable" % app.capitalize(), None, 300)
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


def _human(b):
    for unit, n in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6)):
        if b >= n:
            return "%.1f %s" % (b / n, unit)
    return "%d B" % b


alerts_now = []


def fetch_poster(app, mid):
    """Small poster from the app's local cover cache (keeps the API key server-side), cached 12 h."""
    key = (app, mid)
    hit = poster_cache.get(key)
    if hit and time.time() - hit[0] < 43200:
        return hit[1]
    if app == "jellyfin":
        req = urllib.request.Request("%s/Items/%s/Images/Primary?maxHeight=300&quality=85" % (JELLYFIN_URL, mid),
                                     headers={"Authorization": 'MediaBrowser Token="%s"' % JELLYFIN_API_KEY})
    elif app == "plex":
        req = urllib.request.Request("%s/photo/:/transcode?width=200&height=300&minSize=1&upscale=1&url=%s" % (
            PLEX_URL, urllib.parse.quote("/library/metadata/%s/thumb" % mid, safe="")), headers={"X-Plex-Token": PLEX_TOKEN})
    else:
        url, apikey = ARR[app]
        req = urllib.request.Request("%s/MediaCover/%d/poster-250.jpg" % (url, int(mid)), headers={"X-Api-Key": apikey})
    with urllib.request.urlopen(req, timeout=8) as r:
        if not (r.headers.get("Content-Type") or "").startswith("image/"):
            raise ValueError("not an image")
        data = r.read(2_000_000)
    if len(poster_cache) > 300:
        poster_cache.pop(min(poster_cache, key=lambda k: poster_cache[k][0]))
    poster_cache[key] = (time.time(), data)
    return data


def adg_get(inst, path):
    url, user, pw = inst
    auth = "Basic " + base64.b64encode(("%s:%s" % (user, pw)).encode()).decode()
    with urllib.request.urlopen(urllib.request.Request(url + path, headers={"Authorization": auth}), timeout=8) as r:
        return json.loads(r.read())


def collect_adguard():
    """AdGuard Home instances (every 60 s): totals, hourly series, per-client queries, recent blocks."""
    if not ADGUARD or time.time() - adg_state["ts"] < 60:
        return
    instances, clients, blocked_dom, hourly_q, hourly_b = [], {}, {}, None, None
    win_start = None
    for inst in ADGUARD:
        host = urllib.parse.urlsplit(inst[0]).hostname
        try:
            t0 = time.time()
            st = adg_get(inst, "/control/status")
            ms = (time.time() - t0) * 1000
            stats = adg_get(inst, "/control/stats")
            log = adg_get(inst, "/control/querylog?response_status=blocked&limit=500").get("data") or []
        except Exception as e:
            print("adguard %s failed: %s" % (host, e), flush=True)
            instances.append({"host": host, "up": 0})
            continue
        instances.append({"host": host, "up": 1, "protection": bool(st.get("protection_enabled")), "version": st.get("version"),
                          "queries": stats.get("num_dns_queries") or 0, "blocked": stats.get("num_blocked_filtering") or 0,
                          "avg_ms": round((stats.get("avg_processing_time") or 0) * 1000, 1), "api_ms": round(ms, 1)})
        for d in stats.get("top_clients") or []:
            for ip, n in d.items():
                clients.setdefault(ip, {"q": 0, "b": 0})["q"] += n
        for d in stats.get("top_blocked_domains") or []:
            for dom, n in d.items():
                blocked_dom[dom] = blocked_dom.get(dom, 0) + n
        q, b = stats.get("dns_queries") or [], stats.get("blocked_filtering") or []
        if stats.get("time_units") == "hours" and len(q) == 24:
            hourly_q = [x + y for x, y in zip(hourly_q or [0] * 24, q)]
            hourly_b = [x + y for x, y in zip(hourly_b or [0] * 24, b if len(b) == 24 else [0] * 24)]
        for e in log:
            c = e.get("client")
            if c:
                clients.setdefault(c, {"q": 0, "b": 0})["b"] += 1
        if log:
            oldest = min(e.get("time", "") for e in log)
            win_start = oldest if win_start is None or oldest > win_start else win_start   # the shorter window of the two
    up = [i for i in instances if i.get("up")]
    with lock:
        adg_state.update(
            ts=time.time(), instances=instances, up=1 if up else 0,
            queries=sum(i["queries"] for i in up), blocked=sum(i["blocked"] for i in up),
            avg_ms=round(sum(i["avg_ms"] for i in up) / len(up), 1) if up else None,
            clients=clients, top_blocked=sorted(blocked_dom.items(), key=lambda x: -x[1])[:10],
            hourly={"queries": hourly_q, "blocked": hourly_b, "end": int(time.time() // 3600) * 3600} if hourly_q else None,
            blocked_since=win_start)


def gl_get(plugin):
    with urllib.request.urlopen("%s/api/4/%s" % (GLANCES_URL, plugin), timeout=5) as r:
        return json.loads(r.read())


VIRTUAL_IF = ("lo", "veth", "br-", "docker", "virbr", "tun", "tap", "wg", "zt", "tailscale", "cni", "flannel")


def collect_glances():
    """Host + Docker metrics from a Glances 4.x REST API (media server)."""
    global gl_slow_ts
    if not GLANCES_URL:
        return
    now = time.time()
    try:
        ql, mem, load, nets, sensors, ctrs = (gl_get(p) for p in ("quicklook", "mem", "load", "network", "sensors", "containers"))
        diskio = gl_get("diskio")
        if now - gl_slow_ts > 60:
            gl_slow.update(system=gl_get("system"), uptime=gl_get("uptime"))
        if now - gl_slow.get("fs_ts", 0) > 30:
            gl_slow.update(fs=gl_get("fs"), fs_ts=now)
            gl_slow_ts = now
    except Exception as e:
        print("glances query failed:", e, flush=True)
        with lock:
            gl_state.clear()
            gl_state["up"] = 0
        return
    phys = [n for n in nets if not n.get("interface_name", "").startswith(VIRTUAL_IF)]
    nic = next((n for n in phys if n["interface_name"] == GLANCES_IFACE), None) or \
        max(phys, key=lambda n: (n.get("bytes_recv") or 0) + (n.get("bytes_sent") or 0), default=None)
    temps = [x for x in sensors if x.get("type") == "temperature_core" and isinstance(x.get("value"), (int, float))]
    pkg = next((x for x in temps if (x.get("label") or "").lower().startswith("package")), None)
    temp = pkg["value"] if pkg else max((x["value"] for x in temps), default=None)
    containers = []
    seen = set()
    for c in ctrs:
        name = c.get("name", "?")
        key = (name, c.get("id"))   # a recreated container (new id) starts from fresh counters
        seen.add(key)
        net = c.get("network") or {}
        rx, tx = net.get("cumulative_rx"), net.get("cumulative_tx")
        rx_bps = tx_bps = None
        if rx is not None and tx is not None:
            # Glances refreshes its counters every few seconds: only compute a rate when they move,
            # otherwise keep the last one (and drop to 0 after 30 s without change).
            # counters going backwards = the container restarted (e.g. nightly backup): new baseline, no spike
            prev = gl_net.get(key)
            if prev is None or rx < prev[0] or tx < prev[1]:
                gl_net[key] = (rx, tx, now, 0.0, 0.0)
            elif rx != prev[0] or tx != prev[1]:
                dt = max(now - prev[2], 1.0)
                gl_net[key] = (rx, tx, now, (rx - prev[0]) * 8 / dt, (tx - prev[1]) * 8 / dt)
            elif now - prev[2] > 30:
                gl_net[key] = (rx, tx, prev[2], 0.0, 0.0)
            rx_bps, tx_bps = gl_net[key][3], gl_net[key][4]
        containers.append({"name": name, "status": c.get("status", ""), "image": (c.get("image") or [""])[0],
                           "cpu": c.get("cpu_percent") or 0.0, "mem": c.get("memory_usage") or 0,
                           "uptime": c.get("uptime") or "", "rx_bps": rx_bps, "tx_bps": tx_bps,
                           "host_net": rx is None})
    for key in list(gl_net):
        if key not in seen:
            del gl_net[key]
    tc = next((c for c in containers if c["name"] == TUNNEL_CONTAINER), None)
    tunnel = {"name": TUNNEL_CONTAINER, "running": bool(tc and tc["status"] == "running"),
              "status": tc["status"] if tc else "missing", "uptime": tc["uptime"] if tc else "",
              "rx_bps": (tc or {}).get("rx_bps") or 0.0, "tx_bps": (tc or {}).get("tx_bps") or 0.0} if TUNNEL_CONTAINER else None
    # storage: ZFS pools/datasets mounted into the Glances container + the system disk, once per device
    volumes, seen_dev = [], set()
    for f in gl_slow.get("fs") or []:
        dev = f.get("device_name", "")
        if dev in seen_dev or not f.get("size"):
            continue
        seen_dev.add(dev)
        zfs = f.get("fs_type") == "zfs"
        volumes.append({"name": dev if zfs else "System disk", "mnt": f.get("mnt_point") if zfs else "/",
                        "type": f.get("fs_type"), "size": f["size"], "used": f.get("used") or 0,
                        "free": f.get("free") or 0, "percent": f.get("percent") or 0})
    volumes.sort(key=lambda v: (v["type"] != "zfs", -v["size"]))
    disks = []
    for d in diskio:
        name = d.get("disk_name", "")
        if not WHOLE_DISK.match(name):
            continue
        rb, wb = d.get("read_bytes_gauge"), d.get("write_bytes_gauge")
        if rb is None or wb is None:
            continue
        prev = gl_disk.get(name)
        if prev is None or rb < prev[0] or wb < prev[1]:
            gl_disk[name] = (rb, wb, now, 0.0, 0.0)
        elif rb != prev[0] or wb != prev[1]:
            dt = max(now - prev[2], 1.0)
            gl_disk[name] = (rb, wb, now, (rb - prev[0]) * 8 / dt, (wb - prev[1]) * 8 / dt)
        elif now - prev[2] > 30:
            gl_disk[name] = (rb, wb, prev[2], 0.0, 0.0)
        disks.append({"name": name, "read_bps": gl_disk[name][3], "write_bps": gl_disk[name][4]})
    sysinfo = gl_slow.get("system") or {}
    host = {"ip": urllib.parse.urlsplit(GLANCES_URL).hostname, "hostname": sysinfo.get("hostname", ""), "os": sysinfo.get("linux_distro") or sysinfo.get("os_name", ""),
            "cpu_name": ql.get("cpu_name", ""), "cpu": ql.get("cpu") or 0.0, "cores": load.get("cpucore"),
            "load1": load.get("min1"), "mem_used": mem.get("used"), "mem_total": mem.get("total"),
            "temp": temp, "uptime": gl_slow.get("uptime", "")}
    if nic:
        host["nic"] = {"name": nic["interface_name"], "rx_bps": (nic.get("bytes_recv_rate_per_sec") or 0) * 8,
                       "tx_bps": (nic.get("bytes_sent_rate_per_sec") or 0) * 8, "speed": nic.get("speed")}
    with lock:
        gl_state.clear()
        gl_state.update(up=1, host=host, containers=containers, storage={"volumes": volumes, "disks": disks}, tunnel=tunnel)


def collect_proxmox():
    global pve_ips_ts
    if not (PVE_URL and PVE_TOKEN_ID and PVE_TOKEN_SECRET):
        return
    try:
        res = pve_get("/cluster/resources") or []
    except Exception as e:
        print("proxmox query failed:", e, flush=True)
        with lock:
            pve_state.clear()
            pve_state["up"] = 0
        return
    now = time.time()
    nodes, guests = [], []
    for r in res:
        if r.get("type") == "node":
            nodes.append({k: r.get(k) for k in ("node", "status", "cpu", "maxcpu", "mem", "maxmem", "uptime")})
        elif r.get("type") in ("lxc", "qemu") and not r.get("template"):
            gid = r["id"]
            # pvestatd refreshes counters every ~10 s: compute rates only when they change
            n = pve_net.get(gid)
            nin, nout = r.get("netin") or 0, r.get("netout") or 0
            if n is None or nin < n["in"] or nout < n["out"]:
                n = pve_net[gid] = {"in": nin, "out": nout, "ts": now, "rx_bps": 0.0, "tx_bps": 0.0}
            elif nin != n["in"] or nout != n["out"]:
                dt = max(now - n["ts"], 1.0)
                n.update(rx_bps=(nin - n["in"]) * 8 / dt, tx_bps=(nout - n["out"]) * 8 / dt, **{"in": nin, "out": nout, "ts": now})
            elif now - n["ts"] > 30:
                n.update(rx_bps=0.0, tx_bps=0.0)
            guests.append({"id": gid, "vmid": r.get("vmid"), "name": r.get("name", ""), "type": r["type"],
                           "node": r.get("node"), "status": r.get("status"), "cpu": r.get("cpu") or 0,
                           "maxcpu": r.get("maxcpu"), "mem": r.get("mem") or 0, "maxmem": r.get("maxmem"),
                           "uptime": r.get("uptime") or 0, "rx_bps": n["rx_bps"], "tx_bps": n["tx_bps"]})
    # host network card: Proxmox only keeps it in the node RRD (bytes/s, averaged per minute); refresh every 30 s
    for nd in nodes:
        c = pve_node_net.get(nd["node"])
        if nd["status"] == "online" and (c is None or now - c["ts"] > 30):
            c = pve_node_net[nd["node"]] = {"ts": now, "rx_bps": c and c["rx_bps"], "tx_bps": c and c["tx_bps"]}
            try:
                rows = pve_get("/nodes/%s/rrddata?timeframe=hour&cf=AVERAGE" % nd["node"]) or []
                last = next((r for r in reversed(rows) if r.get("netin") is not None and r.get("netout") is not None), None)
                if last:
                    c.update(rx_bps=last["netin"] * 8.0, tx_bps=last["netout"] * 8.0)
            except Exception as e:
                print("proxmox rrddata failed:", e, flush=True)
        if c and nd["status"] == "online" and c["rx_bps"] is not None:
            nd["rx_bps"], nd["tx_bps"] = c["rx_bps"], c["tx_bps"]
    if now - pve_ips_ts > 60:
        pve_ips_ts = now
        for g in guests:
            if g["status"] == "running":
                ips = _guest_ips(g)
                if ips is not None:
                    pve_ips[g["id"]] = ips
    for g in guests:
        g["ips"] = pve_ips.get(g["id"], [])
    guests.sort(key=lambda g: g["vmid"] or 0)
    with lock:
        pve_state.clear()
        pve_state.update(up=1, nodes=nodes, guests=guests)


# ---------------------------------------------------------------- 24 h history (1-minute averages)
HIST_POINTS = 1440
hist = {}              # series -> deque[(minute_ts, value)]
hist_acc = {}          # series -> [sum, count] for the current minute
hist_minute = [0]
hist_saved = [0.0]


def _hist_sample():
    """Current values of every tracked series (None = unknown right now)."""
    v = {}
    with lock:
        c = fbx_state.get("connection") if fbx_state.get("up") else None
        if c:
            v["inet_down"], v["inet_up"] = c.get("rx_bps"), c.get("tx_bps")
        if gl_state.get("up"):
            h = gl_state.get("host") or {}
            v["nas_cpu"], v["nas_temp"] = h.get("cpu"), h.get("temp")
            if h.get("mem_total"):
                v["nas_mem"] = 100.0 * (h.get("mem_used") or 0) / h["mem_total"]
            if h.get("nic"):
                v["nas_rx"], v["nas_tx"] = h["nic"]["rx_bps"], h["nic"]["tx_bps"]
            disks = (gl_state.get("storage") or {}).get("disks") or []
            v["disk_r"] = sum(d["read_bps"] for d in disks)
            v["disk_w"] = sum(d["write_bps"] for d in disks)
        if tr_state.get("up"):
            v["tr_dl"], v["tr_ul"] = tr_state.get("dl_bps"), tr_state.get("ul_bps")
        vpn = fbx_state.get("vpn") if fbx_state.get("up") else None
        if vpn:
            v["vpn_bps"] = sum(c["down_bps"] + c["up_bps"] for c in vpn["conns"])
            v["vpn_n"] = len(vpn["conns"])
        tun = gl_state.get("tunnel") if gl_state.get("up") else None
        if tun:
            v["tun_rx"], v["tun_tx"] = tun["rx_bps"], tun["tx_bps"]
        nodes = pve_state.get("nodes") or [] if pve_state.get("up") else []
        if nodes:
            v["pve_cpu"] = 100.0 * (nodes[0].get("cpu") or 0)
            if nodes[0].get("maxmem"):
                v["pve_mem"] = 100.0 * (nodes[0].get("mem") or 0) / nodes[0]["maxmem"]
        v["streams_bps"] = sum(vals.get("bitrate", 0) for _, vals in jf_streams + plex_streams if not vals.get("paused"))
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
        print("history save failed:", e, flush=True)


def hist_load():
    cutoff = time.time() - 86400
    try:
        with open(hist_path()) as f:
            for k, pts in json.load(f).items():
                hist[k] = collections.deque(((int(t), float(v)) for t, v in pts if t >= cutoff), maxlen=HIST_POINTS)
    except FileNotFoundError:
        pass
    except Exception as e:
        print("history load failed:", e, flush=True)


def hist_backfill_freebox():
    """Fill the internet series from the Freebox's own 24 h history when we have less than an hour."""
    if not (FREEBOX_HOST and FREEBOX_APP_TOKEN) or len(hist.get("inet_down", ())) >= 60:
        return
    try:
        now = int(time.time())
        data = (fbx_get("/rrd/?db=net&date_start=%d&date_end=%d" % (now - 86400, now)) or {}).get("data") or []
    except Exception as e:
        print("freebox history failed:", e, flush=True)
        return
    buckets = {}
    for d in data:
        m = int(d["time"] // 60) * 60
        b = buckets.setdefault(m, [0.0, 0.0, 0])
        b[0] += (d.get("rate_down") or 0) * 8
        b[1] += (d.get("rate_up") or 0) * 8
        b[2] += 1
    have = {t for t, _ in hist.get("inet_down", ())}
    for name, i in (("inet_down", 0), ("inet_up", 1)):
        pts = sorted([(m, round(b[i] / b[2], 1)) for m, b in buckets.items() if m not in have] + list(hist.get(name, ())))
        hist[name] = collections.deque(pts[-HIST_POINTS:], maxlen=HIST_POINTS)
    print("history: %d internet points from the Freebox" % len(buckets), flush=True)


def history_json(step):
    """All series downsampled to `step`-second averages over the last 24 h."""
    step = max(60, min(3600, step))
    out = {}
    with lock:
        snap = {k: list(d) for k, d in hist.items()}
    for k, pts in snap.items():
        agg = {}
        for t, v in pts:
            b = agg.setdefault(int(t // step) * step, [0.0, 0])
            b[0] += v
            b[1] += 1
        out[k] = [[t, round(sm / n, 2)] for t, (sm, n) in sorted(agg.items())]
    with lock:
        hr = adg_state.get("hourly")
    if hr:   # hourly points, oldest first, the last one being the current hour
        for name, key in (("dns_q", "queries"), ("dns_blocked", "blocked")):
            out[name] = [[hr["end"] - (23 - i) * 3600, v] for i, v in enumerate(hr[key])]
    return json.dumps({"step": step, "now": int(time.time()), "series": out}, separators=(",", ":")).encode()


def loop():
    while True:
        t0 = time.time()
        if ENABLE_NETFLOW:
            try:
                collect_conntrack()
            except Exception as e:
                print("conntrack collect failed:", e, flush=True)
        try:
            collect_jellyfin()
        except Exception as e:
            print("jellyfin collect failed:", e, flush=True)
        try:
            collect_plex()
        except Exception as e:
            print("plex collect failed:", e, flush=True)
        try:
            collect_freebox()
        except Exception as e:
            print("freebox collect failed:", e, flush=True)
        try:
            collect_adguard()
        except Exception as e:
            print("adguard collect failed:", e, flush=True)
        try:
            collect_arr()
        except Exception as e:
            print("arr collect failed:", e, flush=True)
        try:
            collect_transmission()
        except Exception as e:
            print("transmission collect failed:", e, flush=True)
        try:
            collect_glances()
        except Exception as e:
            print("glances collect failed:", e, flush=True)
        try:
            collect_proxmox()
        except Exception as e:
            print("proxmox collect failed:", e, flush=True)
        try:
            collect_media()
        except Exception as e:
            print("media collect failed:", e, flush=True)
        try:
            a = compute_alerts()
            with lock:
                alerts_now[:] = a
        except Exception as e:
            print("alerts failed:", e, flush=True)
        try:
            hist_tick()
        except Exception as e:
            print("history failed:", e, flush=True)
        time.sleep(max(0.5, INTERVAL - (time.time() - t0)))


# ---------------------------------------------------------------- exposition
def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", " ").replace('"', '\\"')


def fmt_labels(d):
    return "{" + ",".join('%s="%s"' % (k, esc(v)) for k, v in d.items()) + "}"


def render_app(out, app, up, streams, measured):
    out.append("# TYPE %s_up gauge" % app)
    out.append("%s_up %d" % (app, up))
    out.append("# TYPE %s_active_streams gauge" % app)
    out.append("%s_active_streams %d" % (app, len(streams)))
    gauges = [("bitrate_bps", "bitrate", "Declared stream bitrate (transcode target or source)."),
              ("progress_ratio", "progress", "Playback position 0..1."),
              ("paused", "paused", "1 if paused.")]
    if measured:
        gauges.append(("measured_bps", "measured", "Measured bits/s sent to the client IP (conntrack)."))
    for suffix, key, help_ in gauges:
        metric = "%s_stream_%s" % (app, suffix)
        out.append("# HELP %s %s" % (metric, help_))
        out.append("# TYPE %s gauge" % metric)
        for labels, values in streams:
            out.append("%s%s %s" % (metric, fmt_labels(labels), values[key]))


def _g(out, name, help_, rows, kind="gauge"):
    """One metric family; rows = [(labels dict, value)], None values skipped."""
    rows = [(l, v) for l, v in rows if isinstance(v, (int, float))]
    if not rows:
        return
    out.append("# HELP homelab_%s %s" % (name, help_))
    out.append("# TYPE homelab_%s %s" % (name, kind))
    for labels, v in rows:
        out.append("homelab_%s%s %s" % (name, fmt_labels(labels) if labels else "", float(v)))


def render_homelab(out):
    """Everything the 3D view knows, as Prometheus gauges (caller holds `lock`)."""
    up = lambda x: 1 if x else 0
    # --- Freebox: internet, LAN devices, Wi-Fi, switch ports, VPN
    if FREEBOX_HOST:
        F = fbx_state
        _g(out, "freebox_up", "Freebox API reachable.", [({}, up(F.get("up")))])
        c = F.get("connection") if F.get("up") else None
        if c:
            _g(out, "internet_up", "Internet connection state is up.", [({"media": c.get("media") or ""}, up(c.get("state") == "up"))])
            _g(out, "internet_rate_bps", "Internet traffic (bit/s).", [({"direction": "down"}, c["rx_bps"]), ({"direction": "up"}, c["tx_bps"])])
            _g(out, "internet_bandwidth_bps", "Line speed (bit/s).", [({"direction": "down"}, c.get("bw_down")), ({"direction": "up"}, c.get("bw_up"))])
            sy = F.get("system") or {}
            _g(out, "freebox_temperature_celsius", "Freebox sensors.", [({"sensor": x["name"] or "?"}, x["value"]) for x in sy.get("sensors") or []])
            _g(out, "freebox_fan_rpm", "Freebox fans.", [({"fan": x["name"] or "?"}, x["value"]) for x in sy.get("fans") or []])
            hosts = F.get("hosts") or []
            _g(out, "lan_devices_online", "Devices online by connection type.",
               [({"conn": k or "other"}, sum(1 for h in hosts if (h["conn"] or "other") == (k or "other"))) for k in sorted({h["conn"] or "other" for h in hosts})])
            dev = lambda h: {"name": h["name"] or h["mac"], "mac": h["mac"] or "", "ip": (h["ips"] or [""])[0], "conn": h["conn"] or ""}
            _g(out, "lan_device_rate_bps", "Traffic per LAN device as seen by the Freebox (bit/s).",
               [(dict(dev(h), direction="down"), h["down_bps"]) for h in hosts] + [(dict(dev(h), direction="up"), h["up_bps"]) for h in hosts])
            wifi = [h for h in hosts if h["conn"] == "wifi"]
            _g(out, "wifi_signal_dbm", "Wi-Fi signal per device.", [(dict(dev(h), band=h.get("band") or ""), h.get("signal")) for h in wifi])
            _g(out, "wifi_link_mbps", "Wi-Fi PHY rate per device.", [(dict(dev(h), direction="down"), h.get("phy_down_mbps")) for h in wifi])
            ports = F.get("ports") or []
            _g(out, "switch_port_up", "Freebox Ethernet port link up.", [({"port": str(p["id"]), "name": p["name"]}, up(p["link"] == "up")) for p in ports])
            _g(out, "switch_port_rate_bps", "Freebox Ethernet port traffic, seen from the box (bit/s).",
               [({"port": str(p["id"]), "direction": "to_device"}, p["tx_bps"]) for p in ports] + [({"port": str(p["id"]), "direction": "from_device"}, p["rx_bps"]) for p in ports])
            v = F.get("vpn")
            if v:
                _g(out, "vpn_server_up", "VPN server started.", [({"server": x["name"], "type": x["type"]}, up(x["state"] == "started")) for x in v["servers"]])
                conns = {x["user"]: x for x in v["conns"]}
                _g(out, "vpn_user_connected", "VPN user connected.", [({"user": u["login"]}, up(u["login"] in conns)) for u in v["users"]])
                _g(out, "vpn_rate_bps", "VPN client traffic (bit/s).", [({"user": x["user"], "direction": "down"}, x["down_bps"]) for x in v["conns"]]
                   + [({"user": x["user"], "direction": "up"}, x["up_bps"]) for x in v["conns"]])
                _g(out, "vpn_session_bytes", "Bytes transferred in the current VPN session.", [({"user": x["user"], "direction": "down"}, x["down_bytes"]) for x in v["conns"]]
                   + [({"user": x["user"], "direction": "up"}, x["up_bytes"]) for x in v["conns"]])
                _g(out, "vpn_session_start_seconds", "Unix time the VPN session started.", [({"user": x["user"], "src_ip": x.get("src_ip") or ""}, x.get("since")) for x in v["conns"]])
    # --- NAS (Glances): host, containers, storage, disks, tunnel
    if GLANCES_URL:
        G = gl_state
        _g(out, "nas_up", "Glances reachable.", [({}, up(G.get("up")))])
        if G.get("up"):
            h = G.get("host") or {}
            _g(out, "nas_cpu_percent", "NAS CPU usage.", [({}, h.get("cpu"))])
            _g(out, "nas_load1", "NAS 1-minute load.", [({}, h.get("load1"))])
            _g(out, "nas_memory_bytes", "NAS memory.", [({"kind": "used"}, h.get("mem_used")), ({"kind": "total"}, h.get("mem_total"))])
            _g(out, "nas_temperature_celsius", "NAS CPU package temperature.", [({}, h.get("temp"))])
            if h.get("nic"):
                _g(out, "nas_nic_rate_bps", "NAS network card traffic (bit/s).", [({"iface": h["nic"]["name"], "direction": "rx"}, h["nic"]["rx_bps"]),
                                                                                 ({"iface": h["nic"]["name"], "direction": "tx"}, h["nic"]["tx_bps"])])
            cs = G.get("containers") or []
            st = lambda c: (c.get("status") or "").lower()
            _g(out, "container_running", "Docker container running (1) or not (0).", [({"name": c["name"], "status": st(c), "image": c.get("image") or ""},
                                                                                       up(st(c) in ("running", "healthy", "unhealthy", "starting"))) for c in cs])
            _g(out, "container_healthy", "Docker healthcheck: 1 healthy, 0 unhealthy (only containers with a healthcheck).",
               [({"name": c["name"]}, up(st(c) == "healthy")) for c in cs if st(c) in ("healthy", "unhealthy")])
            _g(out, "container_cpu_percent", "Container CPU.", [({"name": c["name"]}, c.get("cpu")) for c in cs])
            _g(out, "container_memory_bytes", "Container memory.", [({"name": c["name"]}, c.get("mem")) for c in cs])
            _g(out, "container_rate_bps", "Container network traffic (bit/s); absent for host-network containers.",
               [({"name": c["name"], "direction": "rx"}, c.get("rx_bps")) for c in cs] + [({"name": c["name"], "direction": "tx"}, c.get("tx_bps")) for c in cs])
            _g(out, "container_host_network", "1 when the container uses the host network (no traffic counters of its own).",
               [({"name": c["name"]}, up(c.get("host_net"))) for c in cs])
            # host-network Plex / Jellyfin: estimate their outgoing traffic from the bitrates of the streams they are playing
            est = []
            for c in cs:
                app = next((a for a in ("plex", "jellyfin") if a in c["name"].lower()), None) if c.get("host_net") else None
                if app and st(c) in ("running", "healthy", "unhealthy", "starting"):
                    ss = jf_streams if app == "jellyfin" else plex_streams
                    est.append(({"name": c["name"], "direction": "tx"}, sum(0 if v.get("paused") else v.get("bitrate", 0) for _, v in ss)))
            _g(out, "container_rate_estimated_bps", "Estimated traffic of host-network media containers, from their playing streams (bit/s).", est)
            sto = G.get("storage") or {}
            vols = sto.get("volumes") or []
            _g(out, "volume_bytes", "Storage volume size / used / free.", [({"volume": x["name"], "type": x["type"] or "", "kind": k}, x[k]) for x in vols for k in ("size", "used", "free")])
            _g(out, "volume_used_ratio", "Storage volume fill 0..1.", [({"volume": x["name"], "type": x["type"] or ""}, x["percent"] / 100.0) for x in vols])
            disks = sto.get("disks") or []
            _g(out, "disk_rate_bytes", "Disk throughput (bytes/s).", [({"disk": d["name"], "direction": "read"}, d["read_bps"] / 8) for d in disks]
               + [({"disk": d["name"], "direction": "write"}, d["write_bps"] / 8) for d in disks])
            t = G.get("tunnel")
            if t:
                _g(out, "tunnel_up", "Remote-access tunnel container running.", [({"name": t["name"]}, up(t["running"]))])
                _g(out, "tunnel_rate_bps", "Remote-access tunnel traffic (bit/s).", [({"name": t["name"], "direction": "to_visitors"}, t["tx_bps"]),
                                                                                    ({"name": t["name"], "direction": "from_visitors"}, t["rx_bps"])])
    # --- Proxmox
    if PVE_URL:
        P = pve_state
        _g(out, "proxmox_up", "Proxmox API reachable.", [({}, up(P.get("up")))])
        if P.get("up"):
            ns = P.get("nodes") or []
            _g(out, "proxmox_node_cpu_ratio", "Node CPU 0..1.", [({"node": n["node"]}, n.get("cpu")) for n in ns])
            _g(out, "proxmox_node_memory_bytes", "Node memory.", [({"node": n["node"], "kind": "used"}, n.get("mem")) for n in ns] + [({"node": n["node"], "kind": "total"}, n.get("maxmem")) for n in ns])
            _g(out, "proxmox_node_uptime_seconds", "Node uptime.", [({"node": n["node"]}, n.get("uptime")) for n in ns])
            _g(out, "proxmox_node_rate_bps", "Node network traffic (bit/s, 1-minute average from the node RRD).",
               [({"node": n["node"], "direction": d}, n.get(d + "_bps")) for n in ns for d in ("rx", "tx") if n.get(d + "_bps") is not None])
            gs = P.get("guests") or []
            gl = lambda g: {"vmid": str(g["vmid"]), "name": g["name"] or str(g["vmid"]), "type": "vm" if g["type"] == "qemu" else "lxc", "node": g.get("node") or ""}
            _g(out, "proxmox_guest_running", "Guest running.", [(gl(g), up(g["status"] == "running")) for g in gs])
            run = [g for g in gs if g["status"] == "running"]
            _g(out, "proxmox_guest_cpu_ratio", "Guest CPU 0..1 of its cores.", [(gl(g), g["cpu"]) for g in run])
            _g(out, "proxmox_guest_memory_bytes", "Guest memory.", [(dict(gl(g), kind="used"), g["mem"]) for g in run] + [(dict(gl(g), kind="total"), g.get("maxmem")) for g in run])
            _g(out, "proxmox_guest_rate_bps", "Guest network traffic (bit/s).", [(dict(gl(g), direction="rx"), g["rx_bps"]) for g in run] + [(dict(gl(g), direction="tx"), g["tx_bps"]) for g in run])
            _g(out, "proxmox_guest_uptime_seconds", "Guest uptime.", [(gl(g), g.get("uptime")) for g in run])
    # --- Transmission
    if TRANSMISSION_URL:
        T = tr_state
        _g(out, "torrent_up", "Transmission reachable.", [({}, up(T.get("up")))])
        if T.get("up"):
            _g(out, "torrent_rate_bps", "Torrent traffic (bit/s).", [({"direction": "down"}, T["dl_bps"]), ({"direction": "up"}, T["ul_bps"])])
            _g(out, "torrents", "Torrents by state.", [({"state": k}, T.get(k)) for k in ("total", "downloading", "seeding", "stopped", "errors", "transferring")])
    # --- Sonarr / Radarr queue
    if ARR:
        _g(out, "arr_up", "Sonarr / Radarr reachable.", [({"app": a}, up((arr_state.get("up") or {}).get(a))) for a in ARR])
        items = arr_state.get("items") or []
        _g(out, "download_progress_ratio", "Download queue progress 0..1.",
           [({"app": d["app"], "title": d["title"], "episode": d["episode"], "status": d["state"] or d["status"]}, d["progress"]) for d in items])
        _g(out, "downloads_queued", "Items in the download queue.", [({"app": a}, sum(1 for d in items if d["app"] == a)) for a in ARR])
    # --- AdGuard Home
    if ADGUARD:
        A = adg_state
        ins = A.get("instances") or []
        _g(out, "adguard_up", "AdGuard instance reachable.", [({"instance": i["host"]}, up(i.get("up"))) for i in ins])
        ok = [i for i in ins if i.get("up")]
        _g(out, "adguard_protection_enabled", "AdGuard protection on.", [({"instance": i["host"]}, up(i.get("protection"))) for i in ok])
        _g(out, "adguard_queries_24h", "DNS queries over AdGuard's 24 h window.", [({"instance": i["host"]}, i["queries"]) for i in ok])
        _g(out, "adguard_blocked_24h", "Blocked DNS queries over 24 h.", [({"instance": i["host"]}, i["blocked"]) for i in ok])
        _g(out, "adguard_processing_ms", "Average DNS processing time.", [({"instance": i["host"]}, i["avg_ms"]) for i in ok])
        names = {}
        for h in fbx_state.get("hosts") or []:
            for a in (h.get("addrs") or []) + h.get("ips", []):
                names[a] = h["name"] or a
        for x in (fbx_state.get("vpn") or {}).get("users") or []:
            names.setdefault(x["ip"], x["login"] + " (VPN)")
        per = {}
        for ip, cv in (A.get("clients") or {}).items():
            n = names.get(ip, ip)
            o = per.setdefault(n, [0, 0]); o[0] += cv["q"]; o[1] += cv["b"]
        top = sorted(per.items(), key=lambda x: -x[1][0])[:25]
        _g(out, "dns_client_queries_24h", "DNS queries per device over 24 h (top 25, IPv4 + IPv6 merged).", [({"device": n}, q) for n, (q, b) in top])
        _g(out, "dns_client_blocked_recent", "Blocked queries per device in the recent query log.", [({"device": n}, b) for n, (q, b) in per.items() if b])
        _g(out, "dns_top_blocked_hits_24h", "Top blocked domains over 24 h.", [({"domain": d}, n) for d, n in A.get("top_blocked") or []])
    # --- streams by where they go (LAN / internet / VPN)
    vpn_ips = {u["ip"] for u in ((fbx_state.get("vpn") or {}).get("users") or [])} | {c["local_ip"] for c in ((fbx_state.get("vpn") or {}).get("conns") or [])}
    rows = {}
    for app, ss in (("jellyfin", jf_streams), ("plex", plex_streams)):
        for labels, values in ss:
            where = "vpn" if labels.get("remote_ip") in vpn_ips else ("wan" if labels.get("scope") == "wan" else "lan")
            k = (app, where)
            r = rows.setdefault(k, [0, 0.0])
            r[0] += 1
            r[1] += 0 if values.get("paused") else values.get("bitrate", 0)
    keys = [(a, w) for a in ("jellyfin", "plex") for w in ("lan", "wan", "vpn")]
    _g(out, "streams", "Active streams by app and path.", [({"app": a, "path": w}, rows.get((a, w), [0, 0])[0]) for a, w in keys])
    _g(out, "streams_bitrate_bps", "Bitrate of playing streams by app and path.", [({"app": a, "path": w}, rows.get((a, w), [0, 0])[1]) for a, w in keys])
    # --- alerts & media
    _g(out, "alerts", "Active alerts by level.", [({"level": l}, sum(1 for a in alerts_now if a["level"] == l)) for l in ("crit", "warn")])
    _g(out, "alert_active", "One series per active alert.", [({"id": a["id"], "level": a["level"], "text": a["text"]}, 1) for a in alerts_now])
    if media_state["recent"] or media_state["upcoming"]:
        now = time.time()
        _g(out, "media_added_24h", "Library entries added in the last 24 h.", [({}, sum(1 for x in media_state["recent"] if now - x["added"] < 86400))])
        _g(out, "media_upcoming_7d", "Episodes / movies expected in the next 7 days.", [({}, sum(1 for x in media_state["upcoming"] if x["when"] - now < 7 * 86400))])


def render():
    out = []
    with lock:
        if ENABLE_NETFLOW:
            out.append("# HELP netflow_bytes_total Bytes per container by direction and peer scope (conntrack).")
            out.append("# TYPE netflow_bytes_total counter")
            for (c, d, s), n in sorted(counters.items()):
                out.append("netflow_bytes_total%s %d" % (fmt_labels({"container": c, "direction": d, "scope": s}), n))
            out.append("# HELP netflow_connections Current tracked connections per container and scope.")
            out.append("# TYPE netflow_connections gauge")
            for (c, s), n in sorted(conn_gauge.items()):
                out.append("netflow_connections%s %d" % (fmt_labels({"container": c, "scope": s}), n))
        if JELLYFIN_URL:
            render_app(out, "jellyfin", jf_up, jf_streams, ENABLE_NETFLOW)
        if PLEX_URL:
            render_app(out, "plex", plex_up, plex_streams, False)
        try:
            render_homelab(out)
        except Exception as e:
            print("homelab metrics failed:", e, flush=True)
    return ("\n".join(out) + "\n").encode()


def state_json():
    """Live state for the 3D view."""
    with lock:
        streams = [{**labels, **values, "app": "jellyfin"} for labels, values in jf_streams]
        streams += [{**labels, **values, "app": "plex"} for labels, values in plex_streams]
        apps = {}
        if JELLYFIN_URL:
            apps["jellyfin"] = {"up": jf_up, **jf_info}
        if PLEX_URL:
            apps["plex"] = {"up": plex_up, **plex_info}
        state = {"ts": time.time(), "apps": apps, "streams": streams}
        if PVE_URL:
            state["proxmox"] = json.loads(json.dumps(pve_state))
        if TRANSMISSION_URL:
            state["transmission"] = json.loads(json.dumps(tr_state))
        if ADGUARD:
            state["adguard"] = json.loads(json.dumps({k: v for k, v in adg_state.items() if k not in ("ts", "hourly")}))
        if ARR:
            state["downloads"] = {"up": arr_state["up"], "items": json.loads(json.dumps(arr_state["items"]))}
        if GLANCES_URL:
            state["glances"] = json.loads(json.dumps(gl_state))
        if FREEBOX_HOST:
            state["freebox"] = json.loads(json.dumps({k: v for k, v in fbx_state.items() if not k.startswith("_")}))
        state["alerts"] = list(alerts_now)
        if media_state["recent"] or media_state["upcoming"]:
            state["media"] = {"recent": list(media_state["recent"]), "upcoming": list(media_state["upcoming"])}
        return json.dumps(state).encode()


def alerts_json():
    """For Uptime Kuma & co: a keyword monitor on '"count": 0' fires on any alert."""
    with lock:
        a = list(alerts_now)
    status = "crit" if any(x["level"] == "crit" for x in a) else "warn" if a else "ok"
    return json.dumps({"status": status, "count": len(a), "alerts": a}).encode()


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
    role = lambda v: v if v in ids else None
    ms = t.get("media_servers") if isinstance(t.get("media_servers"), dict) else {}
    return {"nodes": nodes, "links": links, "gateway": role(t.get("gateway")), "internet": role(t.get("internet")),
            "lan_attach": role(t.get("lan_attach")), "glances": role(t.get("glances")),
            "media_servers": {app: role(ms.get(app)) for app in ("jellyfin", "plex")}}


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
        if path.startswith("/metrics"):
            return self._send(200, render(), "text/plain; version=0.0.4")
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
        m = re.fullmatch(r"/api/poster/(sonarr|radarr|plex)/(\d{1,9})|/api/poster/(jellyfin)/([0-9a-f]{32})", path)
        app, mid = (m.group(1), m.group(2)) if m and m.group(1) else (m.group(3), m.group(4)) if m else (None, None)
        if app and (app in ARR or (app == "jellyfin" and JELLYFIN_URL) or (app == "plex" and PLEX_URL)):
            try:
                return self._send(200, fetch_poster(app, mid), "image/jpeg",
                                  {"Cache-Control": "public, max-age=43200"})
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

    def do_POST(self):
        path = self.path.split("?", 1)[0]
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
            print("topology save failed:", e, flush=True)
            return self._send(500, b'{"error":"could not write layout"}', "application/json")
        return self._send(200, json.dumps({"ok": True, "topology": clean}).encode(), "application/json")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    hist_load()
    hist_backfill_freebox()
    signal.signal(signal.SIGTERM, lambda *_: (hist_save(), os._exit(0)))   # keep the history across restarts
    threading.Thread(target=loop, daemon=True).start()
    host, port = LISTEN.rsplit(":", 1)
    print("listening on", LISTEN, flush=True)
    ThreadingHTTPServer((host, int(port)), Handler).serve_forever()
