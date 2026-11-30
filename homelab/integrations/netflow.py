"""Netflow (advanced, ENABLE_NETFLOW=1): bits/s actually sent to each peer IP, from conntrack byte counters.

Gives the measured throughput of media streams. Must run on the Docker host, as root (or with NET_ADMIN), with
the `conntrack` and `ip` commands and /var/run/docker.sock."""
import http.client
import json
import os
import socket
import subprocess

from ..core import INTERVAL, Integration, log

DOCKER_SOCK = "/var/run/docker.sock"


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self._path)


def docker_containers():
    """{ip: container name} for the containers' IPs."""
    ipmap = {}
    try:
        c = UnixHTTPConnection(DOCKER_SOCK)
        c.request("GET", "/containers/json")
        data = json.loads(c.getresponse().read())
        c.close()
    except Exception as e:
        log("docker query failed:", e)
        return ipmap
    for ct in data:
        name = ct["Names"][0].lstrip("/") if ct.get("Names") else ct["Id"][:12]
        for net in (ct.get("NetworkSettings") or {}).get("Networks", {}).values():
            for key in ("IPAddress", "GlobalIPv6Address"):
                if net.get(key):
                    ipmap[net[key]] = name
    return ipmap


def host_ips():
    ips = set()
    try:
        out = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=5).stdout
        for iface in json.loads(out):
            for a in iface.get("addr_info", []):
                ips.add(a["local"])
    except Exception as e:
        log("ip addr failed:", e)
    return ips


def parse_conntrack():
    """Yield (key, orig dict, reply dict) from `conntrack -L -o extended`."""
    out = subprocess.run(["conntrack", "-L", "-o", "extended"], capture_output=True, text=True, timeout=20).stdout
    for line in out.splitlines():
        parts = line.split()
        orig, reply, cur = {}, {}, None
        for p in parts:
            if "=" not in p:
                continue
            k, v = p.split("=", 1)
            if k == "src":
                cur = orig if not orig else reply
            if cur is not None and k not in cur:
                cur[k] = v
        if "bytes" not in orig or "src" not in reply:
            continue
        proto = parts[2] if len(parts) > 2 else "?"
        yield (proto, orig.get("src"), orig.get("dst"), orig.get("sport"), orig.get("dport")), orig, reply


def attribute(orig, reply, ipmap, hostset):
    """(container, peer_ip, container_is_originator) for a flow, or None if it doesn't involve this host."""
    o_src, o_dst, r_src = orig["src"], orig["dst"], reply["src"]
    if o_src in ipmap:                       # container initiated (outbound, maybe SNAT/masquerade)
        return ipmap[o_src], o_dst, True
    if r_src in ipmap:                       # inbound DNAT to a container (published port)
        return ipmap[r_src], o_src, False
    if o_src in hostset:                     # host (or host-network container) initiated
        return "host", o_dst, True
    if o_dst in hostset or r_src in hostset:  # inbound to the host itself
        return "host", o_src, False
    return None


class Netflow(Integration):
    kind = "netflow"
    title = "Netflow (conntrack)"
    roles = ("flow_meter",)
    order = 0          # before the media servers, which read the measured rates

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.prev = {}   # flow key -> (orig_bytes, reply_bytes)

    @classmethod
    def from_env(cls, env=os.environ):
        return [cls({})] if env.get("ENABLE_NETFLOW", "0").lower() in ("1", "true", "yes") else []

    def poll(self):
        ipmap, hostset = docker_containers(), host_ips()
        seen, peer_tx = {}, {}
        for key, orig, reply in parse_conntrack():
            att = attribute(orig, reply, ipmap, hostset)
            if not att:
                continue
            _, peer, originator = att
            ob, rb = int(orig.get("bytes", 0)), int(reply.get("bytes", 0))
            seen[key] = (ob, rb)
            pob, prb = self.prev.get(key, (0, 0))
            d_o = ob - pob if ob >= pob else ob
            d_r = rb - prb if rb >= prb else rb
            tx = d_o if originator else d_r      # originator: orig bytes = container tx
            if tx:
                peer_tx[peer] = peer_tx.get(peer, 0) + tx
        self.prev = seen
        return {"flow_meter": {"peer_tx_bps": {ip: n * 8 / INTERVAL for ip, n in peer_tx.items()}}}
