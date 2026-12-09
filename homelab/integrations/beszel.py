"""Beszel: what a server monitored by a Beszel hub adds to the live data from Glances: ZFS pool health, the ZFS
memory cache (ARC), every temperature sensor (CPU cores, NVMe drives...) and the containers with an image update.

Beszel stores a new sample every minute, so this is polled every 30 s; the live (5 s) host data still comes from
Glances. Use a Beszel user with the "readonly" role that the server is shared with (in the hub's /_/ admin panel:
users > new record, role readonly; then add that user to the server's "users" field under systems).

    [[integration]]
    type = "beszel"
    url = "http://192.168.1.10:8090"
    username = "homelab-live@example.com"   # the account's email
    password = "${BESZEL_PASS}"
    # system = "NAS"                        # the server's name in Beszel; default: the only one shared with the account
"""
import json
import time
import urllib.parse

from ..core import Integration, http_request

GIB = 1073741824


def _temp_name(key):
    """Beszel sensor keys (coretemp_core_4, nvme_composite_3...) -> short names."""
    k = key.lower()
    if k.startswith("coretemp_package"):
        return "CPU"
    if k.startswith("coretemp_core_"):
        return "Core " + k.rsplit("_", 1)[1]
    return key.replace("_", " ")


class Beszel(Integration):
    kind = "beszel"
    title = "Beszel"
    roles = ("pools", "sensors", "container_info")
    env = {"url": "BESZEL_URL", "username": "BESZEL_USER", "password": "BESZEL_PASS", "system": "BESZEL_SYSTEM"}
    required = ("url", "username", "password")
    secrets = ("password",)
    every = 30
    order = 55
    keep_stale = True

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.token, self.token_at = None, 0.0
        self.down_alert = ("%s-api" % self.id, "%s unreachable" % self.title, 300)

    # ------------------------------------------------------------ API (PocketBase)
    def _login(self):
        st, _, body = http_request(self.url + "/api/collections/users/auth-with-password", "POST",
                                   {"Content-Type": "application/json"},
                                   {"identity": self.cfg["username"], "password": self.cfg["password"]}, timeout=8)
        if st != 200:
            raise RuntimeError("Beszel login failed (HTTP %d): check the username and password" % st)
        self.token, self.token_at = json.loads(body)["token"], time.time()

    def records(self, coll, **q):
        """Items of a collection; logs in again when the token is refused or older than 12 h."""
        path = "/api/collections/%s/records?%s" % (coll, urllib.parse.urlencode(q))
        for attempt in (0, 1):
            if not self.token or time.time() - self.token_at > 43200:
                self._login()
            st, _, body = http_request(self.url + path, "GET", {"Authorization": self.token}, timeout=8)
            if st in (401, 403) and attempt == 0:
                self.token = None
                continue
            if st != 200:
                raise RuntimeError("Beszel %s: HTTP %d" % (coll, st))
            return json.loads(body).get("items") or []

    # ------------------------------------------------------------ roles
    def poll(self):
        systems = self.records("systems", perPage=200)
        want = (self.cfg["system"] or "").strip().lower()
        sysrec = next((s for s in systems if want in ((s.get("name") or "").lower(), (s.get("host") or "").lower())), None) \
            if want else (systems[0] if len(systems) == 1 else None)
        if not sysrec:
            names = ", ".join(s.get("name", "?") for s in systems) or "none (share the server with this user)"
            raise RuntimeError("Beszel: %s (systems: %s)" % ("no system %r" % want if want else "set system", names))
        sid = sysrec["id"]
        flt = "system='%s'" % sid
        self.info = {"name": sysrec.get("name") or "", "version": (sysrec.get("info") or {}).get("v", "")}
        if sysrec.get("status") != "up":
            raise RuntimeError("Beszel: %s is %s" % (sysrec.get("name"), sysrec.get("status")))

        stats = (self.records("system_stats", perPage=1, sort="-created", filter=flt + " && type='1m'") or [{}])[0].get("stats") or {}
        pools = []
        for p in self.records("zfs_pools", perPage=200, filter=flt):
            size, used = p.get("size") or 0, p.get("alloc") or 0
            pools.append({"name": p.get("display_name") or p.get("name"), "type": "zfs", "health": p.get("health") or "",
                          "size": size, "used": used, "free": p.get("free") or 0,
                          "percent": 100.0 * used / size if size else None,
                          "scrub": p.get("scrub"), "status": p.get("status") or ""})
        mem = stats.get("mem") or []
        arc = stats["mz"] * GIB if isinstance(stats.get("mz"), (int, float)) else (mem[3] if len(mem) > 3 else None)

        temps = []
        for k, v in sorted((stats.get("t") or {}).items()):
            if isinstance(v, (int, float)):
                kind = "cpu" if k.startswith("coretemp") else "nvme" if k.startswith("nvme") else "other"
                temps.append({"name": _temp_name(k), "key": k, "value": round(v, 1), "kind": kind})
        # one figure per NVMe drive: its "composite" sensor (Beszel numbers duplicates: nvme_composite, nvme_composite_3...)
        drives = [t for t in temps if t["key"].startswith("nvme_composite")]
        for i, t in enumerate(drives):
            t["name"], t["drive"] = "NVMe %d" % (i + 1), True

        conts = [{"name": c.get("name"), "update": bool(c.get("updatable")), "health": c.get("health"),
                  "image": c.get("image") or "", "status": c.get("status") or ""}
                 for c in self.records("containers", perPage=500, filter=flt)]
        return {"pools": {"ip": sysrec.get("host"), "pools": pools, "arc": arc},
                "sensors": {"ip": sysrec.get("host"), "temps": temps},
                "container_info": {"ip": sysrec.get("host"), "containers": conts}}

    def alerts(self):
        out = []
        for p in (self.data.get("pools") or {}).get("pools", []):
            if p["health"] and p["health"] != "ONLINE":     # DEGRADED, FAULTED, UNAVAIL, SUSPENDED...
                out.append(("%s-pool-%s" % (self.id, p["name"]), "crit", "ZFS pool %s is %s" % (p["name"], p["health"]), 0))
        return out
