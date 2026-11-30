"""Freebox (Free, France): internet link, LAN devices with Wi-Fi signal, switch ports and the VPN server.

Uses the Freebox OS API v16 over HTTPS, checked against the Freebox intermediate CA. Pair the app once with
freebox_pair.py. Never calls /vpn/user/: that endpoint returns WireGuard private keys."""
import hashlib
import hmac
import http.client
import json
import socket
import ssl
import time

from ..core import Integration, Rates, log


class Freebox(Integration):
    kind = "freebox"
    title = "Freebox"
    roles = ("gateway", "lan_devices", "switch_ports", "vpn")
    env = {"host": "FREEBOX_HOST", "api_domain": "FREEBOX_API_DOMAIN", "ca": "FREEBOX_CA",
           "app_id": "FREEBOX_APP_ID", "app_token": "FREEBOX_APP_TOKEN"}
    required = ("host", "app_token")
    secrets = ("app_token",)
    order = 20
    keep_stale = True
    down_alert = ("fbx-api", "Freebox API unreachable", 120)
    backfill_series = ("inet_down", "inet_up")

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.token = None
        self.due_ts = {}          # endpoint -> last fetch time (slow endpoints are polled less often)
        self.vpn_rates = Rates()
        self.cache = {}           # slower endpoints, kept between polls

    # ------------------------------------------------------------ API
    def _ctx(self):
        c = ssl.create_default_context(cafile=self.cfg["ca"] or None)
        c.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN     # trust anchor = Freebox intermediate CA
        c.verify_flags &= ~ssl.VERIFY_X509_STRICT           # the box's leaf cert has no AKI extension
        return c

    def _call(self, method, path, body=None, auth=True):
        dom = self.cfg["api_domain"]
        conn = http.client.HTTPSConnection(dom, context=self._ctx(), timeout=8)
        conn.sock = self._ctx().wrap_socket(socket.create_connection((self.cfg["host"], 443), 8), server_hostname=dom)
        headers = {"Content-Type": "application/json", "Host": dom}
        if auth and self.token:
            headers["X-Fbx-App-Auth"] = self.token
        try:
            conn.request(method, "/api/v16" + path, body=json.dumps(body) if body else None, headers=headers)
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    def get(self, path):
        """GET with automatic (re)login: session password = hmac-sha1(app_token, challenge)."""
        for attempt in (0, 1):
            if not self.token:
                ch = self._call("GET", "/login/", auth=False)["result"]["challenge"]
                pw = hmac.new(self.cfg["app_token"].encode(), ch.encode(), hashlib.sha1).hexdigest()
                r = self._call("POST", "/login/session/", {"app_id": self.cfg["app_id"], "password": pw}, auth=False)
                if not r.get("success"):
                    raise RuntimeError("freebox login failed: %s" % r.get("error_code"))
                self.token = r["result"]["session_token"]
            r = self._call("GET", path)
            if r.get("success"):
                return r.get("result")
            if r.get("error_code") in ("auth_required", "invalid_session") and attempt == 0:
                self.token = None
                continue
            raise RuntimeError("freebox %s: %s" % (path, r.get("error_code")))

    def _due(self, key, every):
        now = time.time()
        if now - self.due_ts.get(key, 0) >= every:
            self.due_ts[key] = now
            return True
        return False

    # ------------------------------------------------------------ roles
    def _vpn(self):
        """Which servers run, who may connect (from the IP reservations) and the live connections."""
        if self._due("vpn_cfg", 30):
            self.cache["vpn_servers"] = [{"name": v.get("name"), "type": v.get("type"), "state": v.get("state")}
                                         for v in self.get("/vpn/") or []]
            pool = self.get("/vpn/ip_pool/") or {}
            self.cache["vpn_users"] = [{"login": r.get("login"), "ip": r.get("ip")} for r in pool.get("reservations") or []]
        servers, users = self.cache.get("vpn_servers") or [], self.cache.get("vpn_users") or []
        if not any(v["state"] == "started" for v in servers):
            self.vpn_rates.keep(())
            return {"servers": servers, "users": users, "conns": []}
        now, conns, seen = time.time(), [], set()
        for c in self.get("/vpn/connection/") or []:
            cid, rx, tx = c.get("id"), c.get("rx_bytes") or 0, c.get("tx_bytes") or 0
            seen.add(cid)
            rx_bps, tx_bps = self.vpn_rates.update(cid, rx, tx, now)
            # seen from the box: rx = from the client (its upload), tx = to the client (its download)
            conns.append({"id": cid, "user": c.get("user") or "?", "vpn": c.get("vpn"), "src_ip": c.get("src_ip"),
                          "local_ip": c.get("local_ip"), "since": c.get("auth_time"), "auth": bool(c.get("authenticated")),
                          "down_bps": tx_bps, "up_bps": rx_bps, "down_bytes": tx, "up_bytes": rx})
        self.vpn_rates.keep(seen)
        return {"servers": servers, "users": users, "conns": conns}

    def poll(self):
        try:
            return self._poll()
        except Exception:
            self.token = None
            raise

    def _poll(self):
        c = self.get("/connection/")
        gw = {"state": c.get("state"), "media": c.get("media"), "type": c.get("type"), "ipv4": c.get("ipv4"),
              "rx_bps": (c.get("rate_down") or 0) * 8, "tx_bps": (c.get("rate_up") or 0) * 8,
              "bw_down": c.get("bandwidth_down"), "bw_up": c.get("bandwidth_up")}
        if self._due("system", 30):
            sy = self.get("/system/")
            self.cache["system"] = {
                "firmware": sy.get("firmware_version"), "uptime": "%dd %dh" % divmod((sy.get("uptime_val") or 0) // 3600, 24),
                "model": (sy.get("model_info") or {}).get("pretty_name"),
                "sensors": [{"name": x.get("name"), "value": x.get("value")} for x in sy.get("sensors", [])],
                "fans": [{"name": x.get("name"), "value": x.get("value")} for x in sy.get("fans", [])]}
            self.info = {"name": self.cache["system"]["model"] or "Freebox", "version": self.cache["system"]["firmware"] or ""}
        gw["system"] = self.cache.get("system")
        if self._due("hosts", 10):
            hosts = []
            for h in self.get("/lan/browser/pub/") or []:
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
            self.cache["hosts"] = hosts
        if self._due("switch", 10):
            self.cache["ports"] = [{"id": p.get("id"), "name": p.get("name") or "Ethernet %s" % p.get("id"),
                                    "link": p.get("link"), "speed": p.get("speed"), "duplex": p.get("duplex"),
                                    "macs": [m.get("mac") for m in p.get("mac_list") or []]}
                                   for p in self.get("/switch/status/") or []]
        ports = []
        for p in self.cache.get("ports", []):
            p = dict(p, rx_bps=0, tx_bps=0)
            if p["link"] == "up":
                try:
                    st = self.get("/switch/port/%s/stats" % p["id"])
                    # seen from the box: rx = from the device, tx = to the device
                    p["rx_bps"], p["tx_bps"] = (st.get("rx_bytes_rate") or 0) * 8, (st.get("tx_bytes_rate") or 0) * 8
                except Exception as e:
                    log("freebox port stats failed:", e)
            ports.append(p)
        out = {"gateway": gw, "switch_ports": {"ports": sorted(ports, key=lambda p: p["id"])}}
        if "hosts" in self.cache:
            out["lan_devices"] = {"devices": self.cache["hosts"]}
        try:
            out["vpn"] = self._vpn()
        except Exception as e:
            log("freebox vpn failed:", e)
            if "vpn" in self.data:
                out["vpn"] = self.data["vpn"]
        return out

    def alerts(self):
        st = (self.data.get("gateway") or {}).get("state")
        return [("inet", "crit", "Internet connection %s" % st, 30)] if st and st != "up" else []

    def history_backfill(self):
        """The box keeps 24 h of internet rates: use them for inet_down / inet_up."""
        now = int(time.time())
        data = (self.get("/rrd/?db=net&date_start=%d&date_end=%d" % (now - 86400, now)) or {}).get("data") or []
        buckets = {}
        for d in data:
            m = int(d["time"] // 60) * 60
            b = buckets.setdefault(m, [0.0, 0.0, 0])
            b[0] += (d.get("rate_down") or 0) * 8
            b[1] += (d.get("rate_up") or 0) * 8
            b[2] += 1
        return {"inet_down": [(m, round(b[0] / b[2], 1)) for m, b in buckets.items()],
                "inet_up": [(m, round(b[1] / b[2], 1)) for m, b in buckets.items()]}
