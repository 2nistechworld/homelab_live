"""AdGuard Home (read-only API), up to 5 instances: totals, hourly series, per-client queries and recent blocks."""
import base64
import os
import time
import urllib.parse

from ..core import Integration, get_json


class AdGuard(Integration):
    kind = "adguard"
    title = "AdGuard Home"
    roles = ("dns",)
    env = {"url": "ADGUARD_URL", "user": "ADGUARD_USER", "password": "ADGUARD_PASS"}   # numbered ADGUARD_n_* without config.toml
    required = ("url",)
    secrets = ("password",)
    every = 60
    order = 25

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.host = urllib.parse.urlsplit(self.url).hostname
        self.auth = "Basic " + base64.b64encode(("%s:%s" % (cfg["user"], cfg["password"])).encode()).decode()
        self.info = {"name": self.host}
        self.down_alert = ("adg-" + self.host, "AdGuard %s unreachable" % self.host, 120)

    @classmethod
    def from_env(cls, env=os.environ):
        out = []
        for i in range(1, 6):
            url = env.get("ADGUARD_%d_URL" % i, "")
            if url:
                inst = cls({"url": url, "user": env.get("ADGUARD_%d_USER" % i, ""),
                            "password": env.get("ADGUARD_%d_PASS" % i, "")}, id="adguard-%d" % i)
                inst.env_vars = {k: "ADGUARD_%d_%s" % (i, v.split("_")[-1]) for k, v in cls.env.items()}
                out.append(inst)
        return out

    def get(self, path):
        return get_json(self.url + path, {"Authorization": self.auth})

    def poll(self):
        t0 = time.time()
        st = self.get("/control/status")
        ms = (time.time() - t0) * 1000
        stats = self.get("/control/stats")
        log = self.get("/control/querylog?response_status=blocked&limit=500").get("data") or []
        self.info = {"name": self.host, "version": st.get("version") or ""}
        clients, blocked = {}, {}
        for d in stats.get("top_clients") or []:
            for ip, n in d.items():
                clients.setdefault(ip, {"q": 0, "b": 0})["q"] += n
        for d in stats.get("top_blocked_domains") or []:
            for dom, n in d.items():
                blocked[dom] = blocked.get(dom, 0) + n
        for e in log:
            c = e.get("client")
            if c:
                clients.setdefault(c, {"q": 0, "b": 0})["b"] += 1
        q, b = stats.get("dns_queries") or [], stats.get("blocked_filtering") or []
        hourly = None
        if stats.get("time_units") == "hours" and len(q) == 24:
            hourly = {"queries": q, "blocked": b if len(b) == 24 else [0] * 24, "end": int(time.time() // 3600) * 3600}
        return {"dns": {
            "host": self.host, "protection": bool(st.get("protection_enabled")), "version": st.get("version"),
            "queries": stats.get("num_dns_queries") or 0, "blocked": stats.get("num_blocked_filtering") or 0,
            "avg_ms": round((stats.get("avg_processing_time") or 0) * 1000, 1), "api_ms": round(ms, 1),
            "clients": clients, "top_blocked": blocked, "hourly": hourly,
            "blocked_since": min(e.get("time", "") for e in log) if log else None}}   # start of the blocked-log window

    def alerts(self):
        d = self.data.get("dns")
        return [("adg-prot-" + self.host, "warn", "AdGuard %s protection off" % self.host, 60)] if d and not d["protection"] else []
