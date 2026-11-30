"""TEMPLATE: copy to homelab/integrations/<name>.py and adapt. See docs/integrations.md for the roles' fields.

An imaginary router with a JSON API: GET /api/status (internet link) and GET /api/clients (connected devices), both
with an "Authorization: Bearer <token>" header.

    [[integration]]
    type = "myrouter"
    url = "http://192.168.1.1"
    token = "${MYROUTER_TOKEN}"     # in the env file: MYROUTER_TOKEN=...
"""
import time

from ..core import Integration, Rates, get_json


class MyRouter(Integration):
    kind = "myrouter"
    title = "My Router"
    roles = ("gateway", "lan_devices")
    env = {"url": "MYROUTER_URL", "token": "MYROUTER_TOKEN"}
    required = ("url", "token")
    secrets = ("token",)
    down_alert = ("myrouter-api", "My Router unreachable", 120)

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.rates = Rates()        # per-client byte counters -> bits/s

    def get(self, path):
        return get_json(self.url + path, {"Authorization": "Bearer " + self.cfg["token"]})

    def poll(self):
        status = self.get("/api/status")
        now, devices, seen = time.time(), [], set()
        for c in self.get("/api/clients"):
            seen.add(c["mac"])
            # the router counts bytes it sent to (tx) and received from (rx) the client
            down, up = self.rates.update(c["mac"], c["tx_bytes"], c["rx_bytes"], now)
            devices.append({"mac": c["mac"], "name": c.get("hostname") or c["mac"], "ips": [c["ip"]],
                            "conn": "wifi" if c.get("wireless") else "ethernet",
                            "band": {"2.4": "2d4g", "5": "5g", "6": "6g"}.get(str(c.get("band"))), "signal": c.get("rssi"),
                            "down_bps": down, "up_bps": up})
        self.rates.keep(seen)
        self.info = {"name": status.get("model", "My Router"), "version": status.get("firmware", "")}
        return {
            "gateway": {"state": "up" if status.get("wan_up") else "down", "ipv4": status.get("wan_ip"),
                        "rx_bps": status.get("wan_rx_bytes_per_s", 0) * 8, "tx_bps": status.get("wan_tx_bytes_per_s", 0) * 8,
                        "system": {"model": status.get("model"), "firmware": status.get("firmware"),
                                   "uptime": "%dd %dh" % divmod(status.get("uptime_s", 0) // 3600, 24)}},
            "lan_devices": {"devices": devices},
        }

    def alerts(self):
        gw = self.data.get("gateway") or {}
        return [("myrouter-inet", "crit", "Internet connection down", 30)] if gw.get("state") not in (None, "up") else []
