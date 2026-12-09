"""Authenticated telemetry reported by a Linux or macOS endpoint."""
from ipaddress import IPv4Address
import re
from threading import Lock
from time import monotonic, time

from ..core import Integration


# Optional fields keep older reporters compatible.
METRIC_RANGES = {
    "cpu_percent": (0, 100),
    "ram_used": (0, 2**64 - 1),
    "ram_total": (1, 2**64 - 1),
    "wifi_signal": (-150, 0),
    "wifi_frequency": (1, 100000),
    "wifi_rx_mbps": (0, 100000),
    "wifi_tx_mbps": (0, 100000),
}


class LinuxTraffic(Integration):
    kind = "linux_traffic"
    title = "Host traffic"
    roles = ("linux_traffic",)
    env = {"node": "LINUX_TRAFFIC_NODE", "token": "LINUX_TRAFFIC_TOKEN",
           "stale_after": ("LINUX_TRAFFIC_STALE_AFTER", "35")}
    required = ("node", "token")
    secrets = ("token",)

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        try:
            self.stale_after = int(cfg["stale_after"])
        except (TypeError, ValueError) as error:
            raise ValueError("stale_after must be a whole number of seconds") from error
        if not 5 <= self.stale_after <= 900:
            raise ValueError("stale_after must be between 5 and 900 seconds")
        self.info = {"node": cfg["node"]}
        self.sample_lock = Lock()  # HTTP uploads and polling run in separate threads
        self.previous = None
        self.current = None

    def accept(self, body):
        iface = body.get("interface") if isinstance(body, dict) else None
        if not isinstance(iface, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", iface):
            raise ValueError("invalid interface")
        ipv4 = body.get("ipv4")
        if ipv4 is not None:
            if not isinstance(ipv4, str):
                raise ValueError("invalid IPv4 address")
            ipv4 = str(IPv4Address(ipv4))
        rx, tx = body.get("rx_bytes"), body.get("tx_bytes")
        if not all(type(value) is int and 0 <= value < 2**64 for value in (rx, tx)):
            raise ValueError("invalid byte counters")
        metrics = {}
        for key, (low, high) in METRIC_RANGES.items():
            value = body.get(key)
            if type(value) in (int, float) and low <= value <= high:
                metrics[key] = value
        if not 0 <= metrics.get("ram_used", -1) <= metrics.get("ram_total", -1):
            metrics.pop("ram_used", None)
            metrics.pop("ram_total", None)
        with self.sample_lock:
            now = monotonic()
            down = up = None
            if self.previous:
                last, old_iface, old_rx, old_tx = self.previous
                elapsed = now - last
                if old_iface == iface and 1 <= elapsed <= self.stale_after and old_rx <= rx and old_tx <= tx:
                    down, up = (rx - old_rx) * 8 / elapsed, (tx - old_tx) * 8 / elapsed
            self.previous = now, iface, rx, tx
            self.current = {"node": self.cfg["node"], "interface": iface, "ipv4": ipv4,
                            "rx_bps": down, "tx_bps": up, "received_at": time(), **metrics}

    def poll(self):
        with self.sample_lock:
            if not self.previous or monotonic() - self.previous[0] > self.stale_after:
                return {}
            return {"linux_traffic": dict(self.current)}
