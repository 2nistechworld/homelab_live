"""Docker networks: which containers share which networks, which networks are internal (no internet), and the
compose `depends_on` links. The page uses it to group each app with its private backends (database, cache...).

Reads the Docker API through a read-only socket proxy (e.g. tecnativa/docker-socket-proxy with CONTAINERS=1,
NETWORKS=1, POST=0). Never expose the Docker socket itself. Only the two list endpoints are used: per-container
"inspect" would return the containers' environment variables (passwords), so it is never called.

    [[integration]]
    type = "docker"
    url = "http://192.168.1.10:2375"   # the socket proxy
"""
import json
import urllib.parse

from ..core import Integration, http_request

# compose labels read from the container list (nothing else is kept)
L_PROJECT, L_SERVICE, L_DEPENDS = "com.docker.compose.project", "com.docker.compose.service", "com.docker.compose.depends_on"


class Docker(Integration):
    kind = "docker"
    title = "Docker"
    roles = ("container_net",)
    env = {"url": "DOCKER_PROXY_URL"}
    required = ("url",)
    every = 30
    order = 57
    keep_stale = True

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.host = urllib.parse.urlsplit(self.url).hostname or ""
        self.down_alert = ("%s-api" % self.id, "%s socket proxy unreachable" % self.title, 120)

    def _get(self, path):
        st, _, body = http_request(self.url + path, "GET", timeout=6)
        if st != 200:
            raise ConnectionError("%s: HTTP %d" % (path, st))
        return json.loads(body)

    def poll(self):
        ver = self._get("/version")
        self.info = {"name": "Docker", "version": ver.get("Version", "")}
        nets = []
        for n in self._get("/networks"):
            if n.get("Driver") in ("host", "null"):
                continue
            subnets = [c.get("Subnet") for c in (n.get("IPAM") or {}).get("Config") or [] if c.get("Subnet")]
            nets.append({"name": n["Name"], "driver": n.get("Driver", ""), "internal": bool(n.get("Internal")),
                         "subnet": subnets[0] if subnets else ""})
        raw = self._get("/containers/json?all=1")
        # depends_on names compose services; map them to container names within the same project
        by_svc = {}
        for c in raw:
            lb = c.get("Labels") or {}
            if lb.get(L_SERVICE):
                by_svc[(lb.get(L_PROJECT), lb[L_SERVICE])] = c["Names"][0].lstrip("/")
        cs = []
        for c in raw:
            lb = c.get("Labels") or {}
            deps = []
            for d in (lb.get(L_DEPENDS) or "").split(","):
                svc = d.split(":", 1)[0].strip()   # "database:service_started:false" -> "database"
                name = by_svc.get((lb.get(L_PROJECT), svc))
                if name and name not in deps:
                    deps.append(name)
            hn = (c.get("HostConfig") or {}).get("NetworkMode", "")
            cs.append({"name": c["Names"][0].lstrip("/"), "state": c.get("State", ""),
                       "project": lb.get(L_PROJECT, ""), "service": lb.get(L_SERVICE, ""),
                       "networks": sorted((c.get("NetworkSettings") or {}).get("Networks") or {}),
                       "mode": hn if hn in ("host", "none") or hn.startswith("container:") else "",
                       "depends": deps})
        cs.sort(key=lambda x: x["name"])
        return {"container_net": {"ip": self.host, "networks": nets, "containers": cs}}

    def alerts(self):
        """A running app whose backend (a compose dependency) is stopped: name the app, not only the container."""
        d = self.data.get("container_net") or {}
        state = {c["name"]: c["state"] for c in d.get("containers", [])}
        out = []
        for c in d.get("containers", []):
            if c["state"] != "running":
                continue
            for dep in c["depends"]:
                if state.get(dep) not in ("running", None):
                    out.append(("%s-dep-%s-%s" % (self.id, c["name"], dep), "crit",
                                "%s: %s, which it depends on, is %s" % (c["name"], dep, state[dep]), 60))
        return out
