"""Glances 4.x REST API (`glances -w`): host CPU / RAM / temperature / NIC, volumes and disk I/O, Docker containers.

A container named TUNNEL_CONTAINER (default pangolin-site) is also reported as the remote-access tunnel."""
import re
import time
import urllib.parse

from ..core import Integration, Rates, get_json

VIRTUAL_IF = ("lo", "veth", "br-", "docker", "virbr", "tun", "tap", "wg", "zt", "tailscale", "cni", "flannel")
WHOLE_DISK = re.compile(r"^(sd[a-z]+|nvme\d+n\d+|vd[a-z]+|hd[a-z]+)$")


class Glances(Integration):
    kind = "glances"
    title = "Glances"
    roles = ("host", "storage", "containers", "remote_access")
    env = {"url": "GLANCES_URL", "iface": "GLANCES_IFACE", "tunnel_container": ("TUNNEL_CONTAINER", "pangolin-site")}
    required = ("url",)
    order = 40
    down_alert = ("glances", "NAS metrics (Glances) unreachable", 120)

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.net = Rates()     # (container name, id) -> rx/tx
        self.disk = Rates()    # disk name -> read/write
        self.slow = {}         # system / uptime every 60 s, fs every 30 s
        self.slow_ts = 0.0

    def get(self, plugin):
        return get_json("%s/api/4/%s" % (self.url, plugin), timeout=5)

    def poll(self):
        now = time.time()
        ql, mem, load, nets, sensors, ctrs = (self.get(p) for p in ("quicklook", "mem", "load", "network", "sensors", "containers"))
        diskio = self.get("diskio")
        if now - self.slow_ts > 60:
            self.slow.update(system=self.get("system"), uptime=self.get("uptime"))
        if now - self.slow.get("fs_ts", 0) > 30:
            self.slow.update(fs=self.get("fs"), fs_ts=now)
            self.slow_ts = now

        phys = [n for n in nets if not n.get("interface_name", "").startswith(VIRTUAL_IF)]
        nic = next((n for n in phys if n["interface_name"] == self.cfg["iface"]), None) or \
            max(phys, key=lambda n: (n.get("bytes_recv") or 0) + (n.get("bytes_sent") or 0), default=None)
        temps = [x for x in sensors if x.get("type") == "temperature_core" and isinstance(x.get("value"), (int, float))]
        pkg = next((x for x in temps if (x.get("label") or "").lower().startswith("package")), None)
        temp = pkg["value"] if pkg else max((x["value"] for x in temps), default=None)

        containers, seen = [], set()
        for c in ctrs:
            name = c.get("name", "?")
            key = (name, c.get("id"))   # a recreated container (new id) starts from fresh counters
            seen.add(key)
            net = c.get("network") or {}
            rx, tx = net.get("cumulative_rx"), net.get("cumulative_tx")
            rx_bps = tx_bps = None
            if rx is not None and tx is not None:
                rx_bps, tx_bps = self.net.update(key, rx, tx, now)
            containers.append({"name": name, "status": c.get("status", ""), "image": (c.get("image") or [""])[0],
                               "cpu": c.get("cpu_percent") or 0.0, "mem": c.get("memory_usage") or 0,
                               "uptime": c.get("uptime") or "", "rx_bps": rx_bps, "tx_bps": tx_bps,
                               "host_net": rx is None})
        self.net.keep(seen)

        tname = self.cfg["tunnel_container"]
        tc = next((c for c in containers if c["name"] == tname), None)
        tunnel = {"name": tname, "running": bool(tc and tc["status"] == "running"),
                  "status": tc["status"] if tc else "missing", "uptime": tc["uptime"] if tc else "",
                  "rx_bps": (tc or {}).get("rx_bps") or 0.0, "tx_bps": (tc or {}).get("tx_bps") or 0.0} if tname else None

        # storage: ZFS pools/datasets mounted into the Glances container + the system disk, once per device
        volumes, seen_dev = [], set()
        for f in self.slow.get("fs") or []:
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
            rb, wb = d.get("read_bytes_gauge"), d.get("write_bytes_gauge")
            if not WHOLE_DISK.match(name) or rb is None or wb is None:
                continue
            r_bps, w_bps = self.disk.update(name, rb, wb, now)
            disks.append({"name": name, "read_bps": r_bps, "write_bps": w_bps})

        sysinfo = self.slow.get("system") or {}
        host = {"ip": urllib.parse.urlsplit(self.url).hostname, "hostname": sysinfo.get("hostname", ""),
                "os": sysinfo.get("linux_distro") or sysinfo.get("os_name", ""),
                "cpu_name": ql.get("cpu_name", ""), "cpu": ql.get("cpu") or 0.0, "cores": load.get("cpucore"),
                "load1": load.get("min1"), "mem_used": mem.get("used"), "mem_total": mem.get("total"),
                "temp": temp, "uptime": self.slow.get("uptime", "")}
        if nic:
            host["nic"] = {"name": nic["interface_name"], "rx_bps": (nic.get("bytes_recv_rate_per_sec") or 0) * 8,
                           "tx_bps": (nic.get("bytes_sent_rate_per_sec") or 0) * 8, "speed": nic.get("speed")}
        self.info = {"name": host["hostname"]}
        out = {"host": host, "storage": {"volumes": volumes, "disks": disks}, "containers": {"containers": containers}}
        if tunnel:
            out["remote_access"] = tunnel
        return out

    def alerts(self):
        out = []
        h = self.data.get("host") or {}
        if h.get("temp") is not None and h["temp"] >= 75:
            out.append(("nas-temp", "crit" if h["temp"] >= 85 else "warn", "NAS CPU at %.0f°C" % h["temp"], 120))
        if h.get("mem_total") and h.get("mem_used", 0) / h["mem_total"] >= .9:
            out.append(("nas-mem", "warn", "NAS RAM %.0f%% used" % (100.0 * h["mem_used"] / h["mem_total"]), 300))
        for v in (self.data.get("storage") or {}).get("volumes") or []:
            if v["percent"] >= 85:
                out.append(("vol-" + v["name"], "crit" if v["percent"] >= 95 else "warn",
                            "%s %.0f%% full (%s free)" % (v["name"], v["percent"], human_bytes(v["free"])), 0))
        for c in (self.data.get("containers") or {}).get("containers") or []:
            st = (c.get("status") or "").lower()
            if st == "unhealthy":
                out.append(("ctr-" + c["name"], "crit", "%s unhealthy" % c["name"], 60))
            elif st not in ("running", "healthy", "starting"):
                # 10 min grace: the nightly backup stops and restarts containers
                out.append(("ctr-" + c["name"], "warn", "%s %s" % (c["name"], st or "stopped"), 600))
        return out


def human_bytes(b):
    for unit, n in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6)):
        if b >= n:
            return "%.1f %s" % (b / n, unit)
    return "%d B" % b
