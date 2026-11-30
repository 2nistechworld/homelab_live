"""Proxmox VE: nodes (CPU, RAM, network card) and guests (VMs / LXC with CPU, RAM, traffic and IPs).

Use a read-only API token (e.g. user monitor@pve with role PVEAuditor). TLS is pinned to PVE_FINGERPRINT, the
SHA-256 of the node's self-signed certificate, when it is set."""
import hashlib
import hmac
import http.client
import json
import ssl
import time
import urllib.parse

from ..core import Integration, Rates, log


class Proxmox(Integration):
    kind = "proxmox"
    title = "Proxmox"
    roles = ("hypervisor",)
    env = {"url": "PVE_URL", "token_id": "PVE_TOKEN_ID", "token_secret": "PVE_TOKEN_SECRET", "fingerprint": "PVE_FINGERPRINT"}
    required = ("url", "token_id", "token_secret")
    secrets = ("token_secret",)
    order = 45
    down_alert = ("pve", "Proxmox API unreachable", 120)

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.fingerprint = cfg["fingerprint"].replace(":", "").lower()
        self.guest_rates = Rates()   # guest id -> netin / netout
        self.node_net = {}           # node -> {"ts", "rx_bps", "tx_bps"} from the node RRD (1-minute averages)
        self.ips, self.ips_ts = {}, 0.0

    def get(self, path):
        u = urllib.parse.urlsplit(self.url)
        ctx = ssl.create_default_context()
        if self.fingerprint:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE        # identity is checked by the pin below instead
        conn = http.client.HTTPSConnection(u.hostname, u.port or 8006, context=ctx, timeout=6)
        try:
            conn.connect()
            if self.fingerprint:
                got = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
                if not hmac.compare_digest(got, self.fingerprint):
                    raise ssl.SSLError("Proxmox certificate fingerprint mismatch (got %s)" % got)
            conn.request("GET", "/api2/json" + path,
                         headers={"Authorization": "PVEAPIToken=%s=%s" % (self.cfg["token_id"], self.cfg["token_secret"])})
            r = conn.getresponse()
            body = r.read()
            if r.status != 200:
                raise RuntimeError("HTTP %d on %s" % (r.status, path))
            return json.loads(body).get("data")
        finally:
            conn.close()

    def _guest_ips(self, g):
        """Best effort: LXC interfaces always, QEMU only with the guest agent."""
        try:
            if g["type"] == "lxc":
                data = self.get("/nodes/%s/lxc/%s/interfaces" % (g["node"], g["vmid"])) or []
                addrs = [i.get("inet", "") for i in data if i.get("name") != "lo"]
            else:
                data = (self.get("/nodes/%s/qemu/%s/agent/network-get-interfaces" % (g["node"], g["vmid"])) or {}).get("result", [])
                addrs = [a.get("ip-address", "") + "/" for i in data if i.get("name") != "lo"
                         for a in i.get("ip-addresses", []) if a.get("ip-address-type") == "ipv4"]
            return [a.split("/")[0] for a in addrs if a and not a.startswith("127.")]
        except Exception:
            return None

    def poll(self):
        res = self.get("/cluster/resources") or []
        now = time.time()
        nodes, guests, seen = [], [], set()
        for r in res:
            if r.get("type") == "node":
                nodes.append({k: r.get(k) for k in ("node", "status", "cpu", "maxcpu", "mem", "maxmem", "uptime")})
            elif r.get("type") in ("lxc", "qemu") and not r.get("template"):
                gid = r["id"]
                seen.add(gid)
                # pvestatd refreshes counters every ~10 s: rates only change when they do
                rx_bps, tx_bps = self.guest_rates.update(gid, r.get("netin") or 0, r.get("netout") or 0, now)
                guests.append({"id": gid, "vmid": r.get("vmid"), "name": r.get("name", ""), "type": r["type"],
                               "node": r.get("node"), "status": r.get("status"), "cpu": r.get("cpu") or 0,
                               "maxcpu": r.get("maxcpu"), "mem": r.get("mem") or 0, "maxmem": r.get("maxmem"),
                               "uptime": r.get("uptime") or 0, "rx_bps": rx_bps, "tx_bps": tx_bps})
        self.guest_rates.keep(seen)
        # host network card: Proxmox only keeps it in the node RRD (bytes/s, averaged per minute); refresh every 30 s
        for nd in nodes:
            c = self.node_net.get(nd["node"])
            if nd["status"] == "online" and (c is None or now - c["ts"] > 30):
                c = self.node_net[nd["node"]] = {"ts": now, "rx_bps": c and c["rx_bps"], "tx_bps": c and c["tx_bps"]}
                try:
                    rows = self.get("/nodes/%s/rrddata?timeframe=hour&cf=AVERAGE" % nd["node"]) or []
                    last = next((r for r in reversed(rows) if r.get("netin") is not None and r.get("netout") is not None), None)
                    if last:
                        c.update(rx_bps=last["netin"] * 8.0, tx_bps=last["netout"] * 8.0)
                except Exception as e:
                    log("proxmox rrddata failed:", e)
            if c and nd["status"] == "online" and c["rx_bps"] is not None:
                nd["rx_bps"], nd["tx_bps"] = c["rx_bps"], c["tx_bps"]
        if now - self.ips_ts > 60:
            self.ips_ts = now
            for g in guests:
                if g["status"] == "running":
                    ips = self._guest_ips(g)
                    if ips is not None:
                        self.ips[g["id"]] = ips
        for g in guests:
            g["ips"] = self.ips.get(g["id"], [])
        guests.sort(key=lambda g: g["vmid"] or 0)
        return {"hypervisor": {"nodes": nodes, "guests": guests}}

    def alerts(self):
        out = []
        for n in (self.data.get("hypervisor") or {}).get("nodes") or []:
            if n.get("maxmem") and n.get("mem", 0) / n["maxmem"] >= .9:
                out.append(("pve-mem-" + n["node"], "warn", "Proxmox %s RAM %.0f%% used" % (n["node"], 100.0 * n["mem"] / n["maxmem"]), 300))
            if (n.get("cpu") or 0) >= .9:
                out.append(("pve-cpu-" + n["node"], "warn", "Proxmox %s CPU %.0f%%" % (n["node"], 100.0 * n["cpu"]), 300))
        return out
