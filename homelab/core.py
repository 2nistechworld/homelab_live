"""Shared pieces for integrations: the Integration base class, HTTP helpers, rate counters, LAN scope."""
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import ssl
import threading
import time
import urllib.parse
import urllib.request

from . import config

INTERVAL = float(config.general("interval", "INTERVAL", "5"))
# Extra networks to treat as LAN (e.g. your IPv6 GUA prefix): a list in config.toml, comma separated in LAN_CIDRS.
_cidrs = config.general("lan_cidrs", "LAN_CIDRS", "")
LAN_CIDRS = [ipaddress.ip_network(c.strip(), strict=False)
             for c in (_cidrs if isinstance(_cidrs, list) else _cidrs.split(",")) if c.strip()]

lock = threading.Lock()   # guards every integration's data while the HTTP threads read it


def log(*a):
    print(*a, flush=True)


def scope_of(ip):
    """'lan', 'wan' or 'local' for a client address."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "wan"
    if addr.is_loopback:
        return "local"
    if any(addr in n for n in LAN_CIDRS) or addr.is_private or addr.is_link_local:
        return "lan"
    return "wan"


def get_json(url, headers=None, timeout=8, data=None):
    """GET (or POST when `data` is given) a URL and decode its JSON body."""
    req = urllib.request.Request(url, data, headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def http_request(url, method="GET", headers=None, body=None, timeout=8, fingerprint=""):
    """(status, response headers, body bytes) for any HTTP status. HTTPS is verified normally, or pinned to
    `fingerprint` (SHA-256 of the server certificate, hex with or without colons) for self-signed devices."""
    u = urllib.parse.urlsplit(url)
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    pin = fingerprint.replace(":", "").lower()
    if u.scheme == "https":
        ctx = ssl.create_default_context()
        if pin:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE        # identity is checked by the pin below instead
        conn = http.client.HTTPSConnection(u.hostname, u.port or 443, context=ctx, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.connect()
        if pin and u.scheme == "https":
            got = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
            if not hmac.compare_digest(got, pin):
                raise ConnectionError("certificate fingerprint mismatch for %s (got %s)" % (u.hostname, got))
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            headers = dict(headers or {}, **{"Content-Type": "application/json"})
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.msg, r.read()
    finally:
        conn.close()


class Rates:
    """Bits/s from pairs of cumulative byte counters that the source refreshes every few seconds.

    A rate is computed only when a counter moves; otherwise the last rate is kept, and it drops to 0 after
    `stale` seconds without change. Counters going backwards (a restart) start a new baseline, with no spike."""

    def __init__(self, stale=30):
        self.stale = stale
        self.prev = {}   # key -> (a, b, ts, rate_a, rate_b)

    def update(self, key, a, b, now):
        p = self.prev.get(key)
        if p is None or a < p[0] or b < p[1]:
            p = (a, b, now, 0.0, 0.0)
        elif a != p[0] or b != p[1]:
            dt = max(now - p[2], 1.0)
            p = (a, b, now, (a - p[0]) * 8 / dt, (b - p[1]) * 8 / dt)
        elif now - p[2] > self.stale:
            p = (a, b, p[2], 0.0, 0.0)
        self.prev[key] = p
        return p[3], p[4]

    def keep(self, keys):
        """Forget the counters whose key is not in `keys`."""
        for k in list(self.prev):
            if k not in keys:
                del self.prev[k]


# What each role means. An integration fills one or more of them; the page and the alerts read roles, not vendors.
ROLES = {
    "gateway":       "internet link: state, rates, line speed, and the box itself (model, firmware, sensors)",
    "lan_devices":   "devices on the network with Wi-Fi band and signal, and per-device rates",
    "linux_traffic":   "one host reporting network and optional system metrics",
    "switch_ports":  "Ethernet ports: link, speed, rates and the MACs seen on each",
    "vpn":           "VPN servers, allowed users and live connections",
    "hypervisor":    "hypervisor nodes and their VMs / containers",
    "host":          "one machine's CPU, RAM, temperature and network card",
    "storage":       "volumes (space) and disks (I/O)",
    "containers":    "Docker containers with CPU, RAM and traffic",
    "remote_access": "a remote-access tunnel (e.g. a Pangolin / Cloudflare site) and its traffic",
    "media_server":  "what a media server is streaming, and what was added recently",
    "media_manager": "download queue and upcoming releases (Sonarr / Radarr)",
    "torrents":      "a torrent client's rates and busiest torrents",
    "dns":           "a DNS filter's queries, blocks and per-client counts",
    "proxy":         "a reverse proxy: the domains it publishes, the container behind each, whether they answer, certificates",
    "container_net": "Docker networks: which containers share which network, internal (no internet) networks, compose dependencies",
    "flow_meter":    "measured bits/s sent to each peer IP (conntrack)",
}


class Integration:
    """One configured service. Subclasses set the class attributes and implement poll().

    poll() returns {role: data}. It runs in the collector thread every `every` seconds (default INTERVAL);
    raising marks the source down. Keep any state between polls (sessions, counters) on the instance."""

    kind = ""            # short unique name, e.g. "freebox"; also the default instance id
    title = ""           # human name, shown in the page
    roles = ()           # roles this integration can fill
    env = {}             # setting -> ENV_VAR or (ENV_VAR, default). The settings are the keys (config.toml names)
    required = ()        # settings that must be set for the integration to be enabled
    secrets = ()         # settings that hold credentials: kept in the env file, referenced as ${VAR} in config.toml
    every = None         # poll interval in seconds; None = INTERVAL
    order = 50           # poll order (lower first)
    keep_stale = False   # when a poll fails, keep the last data (marked down) instead of dropping it
    down_alert = None    # (alert id, text, grace s) raised while the source is down

    def __init__(self, cfg, id=None):
        self.cfg = cfg
        self.id = id or self.kind
        self.up = 0
        self.data = {}       # role -> data, as returned by the last successful poll
        self.info = {}       # name / version, shown next to the source; survives failed polls
        self.last_poll = 0.0
        self.env_vars = {}   # setting -> environment variable it came from (from_env only; used by migrate-env)

    @classmethod
    def defaults(cls):
        return {k: v[1] if isinstance(v, tuple) else "" for k, v in cls.env.items()}

    @classmethod
    def from_env(cls, env=os.environ):
        """Instances configured by environment variables (none if a required setting is empty)."""
        cfg, names = cls.defaults(), {}
        for k, v in cls.env.items():
            names[k] = v[0] if isinstance(v, tuple) else v
            cfg[k] = env.get(names[k], cfg[k])
        if not all(cfg.get(r) for r in cls.required):
            return []
        inst = cls(cfg)
        inst.env_vars = names
        return [inst]

    @classmethod
    def from_config(cls, table, id):
        """An instance from an [[integration]] table of config.toml. Raises ValueError on a bad table."""
        cfg = cls.defaults()
        for k, v in table.items():
            if k in ("type", "id", "name", "interval", "enabled"):
                continue
            if k not in cfg:
                raise ValueError("unknown setting %r (settings: %s)" % (k, ", ".join(cfg) or "none"))
            v = config.expand(v)
            cfg[k] = v if isinstance(v, (str, list)) else str(v).lower() if isinstance(v, bool) else str(v)
        missing = [r for r in cls.required if not cfg.get(r)]
        if missing:
            raise ValueError("missing setting%s %s" % ("s" if len(missing) > 1 else "", ", ".join(missing)))
        inst = cls(cfg, id)
        if table.get("name"):
            inst.title = str(table["name"])
        if table.get("interval"):
            inst.every = float(table["interval"])
        return inst

    def poll(self):
        raise NotImplementedError

    def failed(self):
        """Data to keep after a failed poll."""
        return self.data if self.keep_stale else {}

    def alerts(self):
        """Extra conditions while up: list of (id, level, text, grace s). The alert targets this source."""
        return []

    poster_id = None     # regex of the media ids it serves posters for (/api/poster/<id>/<media id>); None = none

    def poster_request(self, mid):
        """urllib Request for the poster image of media `mid` (already checked against poster_id)."""
        return None

    backfill_series = ()   # history series history_backfill() can fill

    def history_backfill(self):
        """{series: [(minute_ts, value)]} to fill the 24 h history after a restart; optional."""
        return {}
