"""UniFi Network (UniFi OS consoles: UDM, UDR, UCG, UX, Cloud Key Gen2+; or a standalone Network application):
internet link, clients with Wi-Fi band / signal / rates, and the Ethernet ports of one device.

Status: written against the UniFi Network controller API (the one the UniFi web app uses), tested against a mock
controller only. Reports from real hardware are welcome.

Use a local, read-only admin account (UniFi OS > Admins > add a local "View only" admin). UniFi consoles have a
self-signed certificate: set `fingerprint` to its SHA-256 so the connection is still verified. To read it:
    openssl s_client -connect 192.168.1.1:443 </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256

    [[integration]]
    type = "unifi"
    url = "https://192.168.1.1"          # the console; a standalone Network application is usually https://host:8443
    username = "homelab-live"
    password = "${UNIFI_PASS}"
    fingerprint = "AB:CD:..."            # optional: SHA-256 of the console's certificate
    # site = "default"                   # the site's short name (in the URL of the Network app)
    # ports_of = "USW Lite 8"            # whose Ethernet ports to show: device name or MAC; default: the gateway
"""
import json

from ..core import Integration, http_request

GATEWAY_TYPES = ("udm", "ugw", "uxg", "ucg")      # device "type" of UniFi gateways
BAND = {"ng": "2d4g", "na": "5g", "6e": "6g"}      # UniFi radio -> the band codes the page uses


def _kind_of(c):
    """A device type the page draws a model for (phone / tablet / laptop / tv), guessed from the client's names."""
    n = " ".join(str(c.get(k) or "") for k in ("name", "hostname", "oui", "os_name")).lower()
    for kind, words in (("tablet", ("ipad", "tablet", "galaxy tab")), ("smartphone", ("iphone", "android", "pixel", "galaxy", "phone")),
                        ("watch", ("watch",)), ("laptop", ("macbook", "laptop", "thinkpad", "notebook")),
                        ("tv", ("tv", "chromecast", "shield", "roku", "apple tv"))):
        if any(w in n for w in words):
            return kind
    return ""


class UniFi(Integration):
    kind = "unifi"
    title = "UniFi"
    roles = ("gateway", "lan_devices", "switch_ports")
    env = {"url": "UNIFI_URL", "username": "UNIFI_USER", "password": "UNIFI_PASS", "site": ("UNIFI_SITE", "default"),
           "fingerprint": "UNIFI_FINGERPRINT", "ports_of": "UNIFI_PORTS_OF"}
    required = ("url", "username", "password")
    secrets = ("password",)
    order = 21
    keep_stale = True

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.cookies = {}
        self.prefix = None          # "/proxy/network" on UniFi OS, "" on a standalone Network application
        self.down_alert = ("%s-api" % self.id, "%s controller unreachable" % self.title, 120)

    # ------------------------------------------------------------ API
    def _req(self, method, path, body=None):
        headers = {"Accept": "application/json"}
        if self.cookies:
            headers["Cookie"] = "; ".join("%s=%s" % kv for kv in self.cookies.items())
        st, hdrs, data = http_request(self.url + path, method, headers, body, timeout=8, fingerprint=self.cfg["fingerprint"])
        for c in hdrs.get_all("Set-Cookie") or []:
            k, _, v = c.split(";", 1)[0].partition("=")
            self.cookies[k.strip()] = v.strip()
        return st, data

    def login(self):
        self.cookies = {}
        creds = {"username": self.cfg["username"], "password": self.cfg["password"]}
        st, _ = self._req("POST", "/api/auth/login", creds)          # UniFi OS
        if st == 200:
            self.prefix = "/proxy/network"
            return
        if st in (404, 405):
            st, _ = self._req("POST", "/api/login", creds)           # standalone Network application
            if st == 200:
                self.prefix = ""
                return
        raise RuntimeError("UniFi login failed (HTTP %d): check the URL, username and password" % st)

    def api(self, what):
        """GET /api/s/<site>/<what> and return its "data" list; logs in (again) when needed."""
        for attempt in (0, 1):
            if self.prefix is None:
                self.login()
            st, data = self._req("GET", "%s/api/s/%s/%s" % (self.prefix, self.cfg["site"], what))
            if st == 401 and attempt == 0:
                self.prefix = None
                continue
            if st != 200:
                raise RuntimeError("UniFi %s: HTTP %d" % (what, st))
            return json.loads(data).get("data") or []

    # ------------------------------------------------------------ roles
    def poll(self):
        health = {h.get("subsystem"): h for h in self.api("stat/health")}
        devices = self.api("stat/device")
        clients = self.api("stat/sta")
        gwdev = next((d for d in devices if d.get("type") in GATEWAY_TYPES), None)
        out = {"lan_devices": {"devices": [self._client(c) for c in clients]}}

        wan = health.get("wan")
        if wan:
            st = wan.get("status")
            out["gateway"] = {
                "state": "up" if st == "ok" else (st or "unknown"), "type": "ethernet", "media": None,
                "ipv4": wan.get("wan_ip"),
                "rx_bps": (wan.get("rx_bytes-r") or 0) * 8, "tx_bps": (wan.get("tx_bytes-r") or 0) * 8,
                "bw_down": None, "bw_up": None,     # the line speed is not known to UniFi
                "system": self._system(gwdev) if gwdev else None}
        if gwdev:
            self.info = {"name": gwdev.get("name") or gwdev.get("model") or "UniFi", "version": gwdev.get("version") or ""}

        want = (self.cfg["ports_of"] or "").lower()
        pdev = next((d for d in devices if want and want in ((d.get("name") or "").lower(), (d.get("mac") or "").lower())), None) \
            if want else gwdev
        if pdev and pdev.get("port_table"):
            out["switch_ports"] = {"ports": self._ports(pdev, devices, clients)}
        self.devices = devices
        return out

    def _client(self, c):
        ip = c.get("ip")
        wifi = not c.get("is_wired", False)
        return {
            "mac": c.get("mac"), "name": c.get("name") or c.get("hostname") or c.get("mac") or "",
            "type": _kind_of(c), "vendor": c.get("oui") or "",
            "ips": [ip] if ip else [], "addrs": [ip] if ip else [],
            "conn": "wifi" if wifi else "ethernet",
            "band": BAND.get(c.get("radio")) if wifi else None, "signal": c.get("signal") if wifi else None,
            "ssid": c.get("essid") if wifi else None, "standard": c.get("radio_proto") if wifi else None,
            "phy_down_mbps": (c.get("tx_rate") or 0) / 1000 if wifi else 0, "phy_up_mbps": (c.get("rx_rate") or 0) / 1000 if wifi else 0,
            # seen from the access point / switch: its tx = the client's download
            "down_bps": (c.get("tx_bytes-r") or 0) * 8, "up_bps": (c.get("rx_bytes-r") or 0) * 8,
        }

    @staticmethod
    def _system(d):
        up = int(d.get("uptime") or 0)
        return {"model": d.get("model_name") or d.get("model") or d.get("name"), "firmware": d.get("version"),
                "uptime": "%dd %dh" % (up // 86400, up % 86400 // 3600),
                "sensors": [{"name": t.get("name"), "value": t.get("value")} for t in d.get("temperatures") or []
                            if isinstance(t.get("value"), (int, float))],
                "fans": []}

    @staticmethod
    def _ports(dev, devices, clients):
        mac = (dev.get("mac") or "").lower()
        behind = {}   # port -> MACs of the wired clients and UniFi devices connected to it
        for c in clients:
            if c.get("is_wired") and (c.get("sw_mac") or "").lower() == mac and c.get("sw_port") is not None:
                behind.setdefault(c["sw_port"], []).append(c.get("mac"))
        for d in devices:
            up = d.get("uplink") or {}
            if (up.get("uplink_mac") or "").lower() == mac and up.get("uplink_remote_port") is not None:
                behind.setdefault(up["uplink_remote_port"], []).append(d.get("mac"))
        ports = []
        for p in dev.get("port_table") or []:
            idx = p.get("port_idx")
            ports.append({"id": idx, "name": p.get("name") or "Port %s" % idx, "link": "up" if p.get("up") else "down",
                          "speed": p.get("speed") or 0, "duplex": "full" if p.get("full_duplex") else "half",
                          "macs": behind.get(idx, []),
                          # seen from the switch: rx = from the device, tx = to the device
                          "rx_bps": (p.get("rx_bytes-r") or 0) * 8, "tx_bps": (p.get("tx_bytes-r") or 0) * 8})
        return sorted(ports, key=lambda p: p["id"] or 0)

    def alerts(self):
        out = []
        st = (self.data.get("gateway") or {}).get("state")
        if st and st != "up":
            out.append(("%s-inet" % self.id, "crit", "Internet connection %s" % st, 30))
        for d in getattr(self, "devices", []):
            if d.get("state") not in (1, None):   # 1 = connected
                out.append(("%s-dev-%s" % (self.id, d.get("mac")), "warn", "%s is offline" % (d.get("name") or d.get("model") or d.get("mac")), 300))
        return out
