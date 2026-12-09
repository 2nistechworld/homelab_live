"""Traefik: the apps a Traefik reverse proxy publishes (domain name -> container), whether each one answers through
the proxy, and when its TLS certificate expires.

Reads the Traefik API (the dashboard's): turn it on with `--api.insecure=true` (port 8080), or publish the
`api@internal` service behind basic auth and set username / password. Every minute, each domain is requested once
through Traefik itself (on the proxy's own IP, with the domain as TLS SNI and Host header), so a stopped app shows
as "502 Bad Gateway" and the certificate actually served is checked. Set probe = false to only read the API.

    [[integration]]
    type = "traefik"
    url = "http://192.168.1.10:8080"   # the Traefik API
    # username = "admin"               # if the API is behind basic auth
    # password = "${TRAEFIK_PASS}"
    # container = "traefik"            # its container name, to draw it as the entry point among the Docker containers
    # probe = true                     # request each domain through the proxy (status, response time, certificate)
    # probe_host = ""                  # the proxy's IP for those requests; default: the API's host
    # cert_warn_days = 14              # alert when a certificate expires sooner than this
"""
import base64
import json
import re
import socket
import ssl
import threading
import time
import urllib.parse

from ..core import Integration, http_request

PROBE_EVERY = 60     # s between two requests to the same domain (the certificate is read in the same handshake)


def _hosts(rule):
    """Domains named in a router rule: Host(`a.example.com`) || Host(`b`, `c`) -> ['a.example.com', 'b', 'c']."""
    out = []
    for args in re.findall(r"\bHost\(([^)]*)\)", rule or ""):
        out += [h for h in re.findall(r"`([^`]+)`", args) if h not in out]
    return out


def _path(rule):
    m = re.search(r"\bPath(?:Prefix)?\(`([^`]+)`", rule or "")
    return m.group(1) if m else "/"


def _base(name):
    """'radarr-compose@docker' -> 'radarr-compose'."""
    return (name or "").split("@", 1)[0]


class Traefik(Integration):
    kind = "traefik"
    title = "Traefik"
    roles = ("proxy",)
    env = {"url": "TRAEFIK_URL", "username": "TRAEFIK_USER", "password": "TRAEFIK_PASS",
           "container": ("TRAEFIK_CONTAINER", "traefik"), "probe": ("TRAEFIK_PROBE", "true"),
           "probe_host": "TRAEFIK_PROBE_HOST", "cert_warn_days": ("TRAEFIK_CERT_WARN_DAYS", "14")}
    required = ("url",)
    secrets = ("password",)
    every = 15
    order = 56
    keep_stale = True

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.host = (cfg["probe_host"] or urllib.parse.urlsplit(self.url).hostname or "").strip()
        self.do_probe = str(cfg["probe"]).lower() not in ("false", "0", "no", "off")
        try:
            self.warn_days = float(cfg["cert_warn_days"] or 14)
        except ValueError:
            raise ValueError("cert_warn_days must be a number of days")
        self.auth = {}
        if cfg["username"]:
            tok = base64.b64encode(("%s:%s" % (cfg["username"], cfg["password"] or "")).encode()).decode()
            self.auth = {"Authorization": "Basic " + tok}
        self.probes = {}     # domain -> {code, ms, ok, error, at}
        self.certs = {}      # domain -> {expires, issuer, error, at}
        self.prober = None
        self.down_alert = ("%s-api" % self.id, "%s API unreachable" % self.title, 120)

    def _get(self, path):
        st, _, body = http_request(self.url + path, "GET", self.auth, timeout=6)
        if st in (401, 403):
            raise RuntimeError("Traefik API: HTTP %d, check the username and password" % st)
        if st != 200:
            raise RuntimeError("Traefik API %s: HTTP %d" % (path, st))
        return json.loads(body)

    # ------------------------------------------------------------ probes (background thread: they can take seconds)
    def _probe_one(self, domain, port, tls, path):
        now = time.time()
        res, cert = {"code": None, "ms": None, "ok": False, "error": None, "at": now}, None
        for attempt in (0, 1):
            t0 = time.monotonic()
            try:
                s = socket.create_connection((self.host, port), timeout=6)
                try:
                    if tls:
                        ctx = ssl.create_default_context()
                        if attempt:      # the certificate failed to verify: still see whether the app answers
                            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
                        s = ctx.wrap_socket(s, server_hostname=domain)
                        if not attempt:
                            pc = s.getpeercert() or {}
                            issuer = dict(x[0] for x in pc.get("issuer", ()) if x)
                            cert = {"expires": ssl.cert_time_to_seconds(pc["notAfter"]) if pc.get("notAfter") else None,
                                    "issuer": issuer.get("organizationName") or issuer.get("commonName") or "",
                                    "error": None, "at": now}
                    s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: homelab-live\r\nAccept: */*\r\nConnection: close\r\n\r\n"
                               % (path, domain)).encode())
                    s.settimeout(10)
                    line = s.makefile("rb").readline(200).decode("latin-1")
                finally:
                    s.close()
                m = re.match(r"HTTP/\d(?:\.\d)?\s+(\d{3})", line)
                if not m:
                    raise ConnectionError("no HTTP answer")
                code = int(m.group(1))
                res.update(code=code, ms=round((time.monotonic() - t0) * 1000), ok=code < 500)
                break
            except ssl.SSLCertVerificationError as e:
                cert = {"expires": None, "issuer": "", "error": e.verify_message or str(e), "at": now}
                continue
            except (OSError, ConnectionError) as e:
                res["error"] = "timeout" if isinstance(e, socket.timeout) else (str(e) or e.__class__.__name__)
                break
        return res, cert

    def _probe_all(self, targets):
        try:
            for domain, port, tls, path in targets:
                res, cert = self._probe_one(domain, port, tls, path)
                self.probes[domain] = res
                if cert:
                    self.certs[domain] = cert
        finally:
            self.prober = None

    # ------------------------------------------------------------ roles
    def poll(self):
        ver = self._get("/api/version")
        self.info = {"name": "Traefik", "version": ver.get("Version", "")}
        eps = {e["name"]: int(e["address"].rsplit(":", 1)[1]) for e in self._get("/api/entrypoints")
               if re.search(r":\d+$", e.get("address", ""))}
        services = {s["name"]: s for s in self._get("/api/http/services")}
        routes = []
        for r in self._get("/api/http/routers"):
            if r.get("provider") == "internal":
                continue
            svc_name = r.get("service") or ""
            if "@" not in svc_name and "@" in r.get("name", ""):
                svc_name += "@" + r["name"].split("@", 1)[1]
            svc = services.get(svc_name) or {}
            ports = [eps[e] for e in r.get("entryPoints") or [] if e in eps]
            routes.append({
                "name": _base(r.get("name")), "service": _base(svc_name), "provider": r.get("provider", ""),
                "domains": _hosts(r.get("rule")), "path": _path(r.get("rule")), "tls": bool(r.get("tls")),
                "port": ports[0] if ports else (443 if r.get("tls") else 80),
                "status": r.get("status", ""), "errors": (r.get("error") or []) + (svc.get("error") or []),
                "backends": [{"url": u, "status": st} for u, st in (svc.get("serverStatus") or {}).items()],
            })
        routes.sort(key=lambda x: (x["domains"][:1] or [x["name"]])[0])
        now = time.time()
        if self.do_probe and self.host and not self.prober:
            due = [(r["domains"][0], r["port"], r["tls"], r["path"]) for r in routes if r["domains"]
                   and now - self.probes.get(r["domains"][0], {}).get("at", 0) >= PROBE_EVERY]
            if due:
                self.prober = threading.Thread(target=self._probe_all, args=(due,), daemon=True)
                self.prober.start()
        live = {d for r in routes for d in r["domains"][:1]}
        for k in [k for k in self.probes if k not in live]:
            self.probes.pop(k, None)
            self.certs.pop(k, None)
        for r in routes:
            d = (r["domains"] or [None])[0]
            r["probe"] = self.probes.get(d)
            r["cert"] = self.certs.get(d) if r["tls"] else None
        return {"proxy": {"ip": self.host, "name": "Traefik", "version": self.info["version"],
                          "container": (self.cfg["container"] or "").strip(), "routes": routes}}

    def alerts(self):
        out, now = [], time.time()
        for r in (self.data.get("proxy") or {}).get("routes", []):
            d = (r["domains"] or [r["name"]])[0]
            aid = "%s-%s" % (self.id, r["name"])
            if r["errors"] or r["status"] not in ("enabled", ""):
                out.append((aid + "-err", "warn", "Traefik: %s has a configuration error" % d, 60))
            p = r.get("probe")
            if p and not p["ok"]:
                why = "HTTP %d" % p["code"] if p["code"] else (p["error"] or "no answer")
                out.append((aid + "-down", "crit", "%s is down (%s through Traefik)" % (d, why), 120))
            c = r.get("cert")
            if c and c.get("error"):
                out.append((aid + "-cert", "crit", "%s: invalid TLS certificate (%s)" % (d, c["error"]), 0))
            elif c and c.get("expires"):
                days = (c["expires"] - now) / 86400
                if days < self.warn_days:
                    out.append((aid + "-cert", "crit" if days < 3 else "warn",
                                "%s: TLS certificate expires in %s" % (d, "%.0f days" % days if days >= 1 else "less than a day"), 0))
        return out
