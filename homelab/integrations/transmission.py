"""Transmission: overall rates, counts by status and the busiest torrents (RPC with the session-id handshake)."""
import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from ..core import Integration

TR_STATUS = {0: "stopped", 1: "check wait", 2: "checking", 3: "queued", 4: "downloading", 5: "queued seed", 6: "seeding"}


class Transmission(Integration):
    kind = "transmission"
    title = "Transmission"
    roles = ("torrents",)
    env = {"url": "TRANSMISSION_URL", "user": "TRANSMISSION_USER", "password": "TRANSMISSION_PASS"}
    required = ("url",)
    secrets = ("password",)
    order = 35
    down_alert = ("tr", "Transmission unreachable", 300)

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.session_id = ""
        self.torrents, self.full_ts = [], 0.0

    def call(self, method, args=None):
        """RPC with the X-Transmission-Session-Id handshake (409 -> retry with the new id)."""
        headers = {"Content-Type": "application/json"}
        if self.cfg["user"]:
            headers["Authorization"] = "Basic " + base64.b64encode(
                ("%s:%s" % (self.cfg["user"], self.cfg["password"])).encode()).decode()
        body = json.dumps({"method": method, "arguments": args or {}}).encode()
        for _ in range(2):
            headers["X-Transmission-Session-Id"] = self.session_id
            try:
                with urllib.request.urlopen(urllib.request.Request(self.cfg["url"], body, headers), timeout=8) as r:
                    res = json.loads(r.read())
                if res.get("result") != "success":
                    raise RuntimeError("transmission %s: %s" % (method, res.get("result")))
                return res.get("arguments") or {}
            except urllib.error.HTTPError as e:
                if e.code == 409:
                    self.session_id = e.headers.get("X-Transmission-Session-Id", "")
                    continue
                raise RuntimeError("transmission HTTP %d" % e.code)
        raise RuntimeError("transmission session handshake failed")

    def poll(self):
        now = time.time()
        st = self.call("session-stats")
        if now - self.full_ts >= 10:   # the torrent list is bigger: every 10 s
            self.torrents = self.call("torrent-get", {"fields": [
                "id", "name", "status", "percentDone", "rateDownload", "rateUpload", "peersConnected",
                "uploadRatio", "eta", "totalSize", "error"]}).get("torrents", [])
            self.full_ts = now
        ts = self.torrents
        busy = sorted((t for t in ts if t.get("rateDownload") or t.get("rateUpload") or t.get("status") == 4),
                      key=lambda t: -((t.get("rateDownload") or 0) + (t.get("rateUpload") or 0)))
        count = lambda code: sum(1 for t in ts if t.get("status") == code)
        return {"torrents": {
            "ip": urllib.parse.urlsplit(self.cfg["url"]).hostname,
            "dl_bps": (st.get("downloadSpeed") or 0) * 8, "ul_bps": (st.get("uploadSpeed") or 0) * 8,
            "total": len(ts), "downloading": count(4), "seeding": count(6), "stopped": count(0),
            "errors": sum(1 for t in ts if t.get("error")), "transferring": len(busy),
            "torrents": [{"name": t.get("name", ""), "status": TR_STATUS.get(t.get("status"), "?"),
                          "pct": t.get("percentDone") or 0, "dl_bps": (t.get("rateDownload") or 0) * 8,
                          "ul_bps": (t.get("rateUpload") or 0) * 8, "peers": t.get("peersConnected") or 0,
                          "ratio": t.get("uploadRatio"), "eta": t.get("eta"), "size": t.get("totalSize") or 0}
                         for t in busy[:10]]}}

    def alerts(self):
        n = (self.data.get("torrents") or {}).get("errors")
        return [("tr-err", "warn", "%d torrent%s in error" % (n, "s" if n > 1 else ""), 300)] if n else []
