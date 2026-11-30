#!/usr/bin/env python3
"""One-time pairing with the Freebox: request an app token, wait for approval on the box, save it.

Usage: python3 freebox_pair.py [/etc/homelab-live.env]

Reads the box's address, API domain and CA file from the freebox entry of config.toml ($HOMELAB_CONFIG, default
/etc/homelab-live.d/config.toml) or, without it, from FREEBOX_HOST / FREEBOX_API_DOMAIN / FREEBOX_CA in the
environment or the env file (see README.md, "Freebox"). The app token is written into the env file.
"""
import json
import os
import re
import socket
import ssl
import sys
import time
import tomllib
import http.client

ENV_FILE = sys.argv[1] if len(sys.argv) > 1 else "/etc/homelab-live.env"
CONFIG = os.environ.get("HOMELAB_CONFIG") or "/etc/homelab-live.d/config.toml"
FBX = None   # the [[integration]] table with type = "freebox", when config.toml has one
if os.path.isfile(CONFIG):
    with open(CONFIG, "rb") as f:
        FBX = next((t for t in tomllib.load(f).get("integration") or [] if t.get("type") == "freebox"), None)
CONFIG_KEYS = {"FREEBOX_HOST": "host", "FREEBOX_API_DOMAIN": "api_domain", "FREEBOX_CA": "ca"}


def setting(name, default=""):
    if FBX is not None and FBX.get(CONFIG_KEYS.get(name, "")):
        return str(FBX[CONFIG_KEYS[name]])
    if os.environ.get(name):
        return os.environ[name]
    if os.path.exists(ENV_FILE):
        for line in open(ENV_FILE):
            m = re.match(r"^\s*%s\s*=\s*(.*?)\s*$" % name, line)
            if m and m.group(1):
                return m.group(1).strip("'\"")
    return default


HOST_IP = setting("FREEBOX_HOST", "192.168.1.254")
API_DOMAIN = setting("FREEBOX_API_DOMAIN")        # certificate name: "api_domain" from http://<freebox>/api_version
CA_FILE = setting("FREEBOX_CA", "/etc/homelab-live.d/freebox-ca.pem")
if not API_DOMAIN:
    sys.exit("Set FREEBOX_API_DOMAIN (the api_domain field of http://%s/api_version) in config.toml (or the env file) first." % HOST_IP)
API = "/api/v16"
APP = {"app_id": "fr.homelab.liveview", "app_name": "Homelab live view", "app_version": "1.0",
       "device_name": socket.gethostname()}


def ctx():
    c = ssl.create_default_context(cafile=CA_FILE)
    c.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN     # trust the Freebox intermediate CA directly
    c.verify_flags &= ~ssl.VERIFY_X509_STRICT           # Freebox leaf cert lacks an AKI extension
    return c


class Conn(http.client.HTTPSConnection):
    def connect(self):
        sock = socket.create_connection((HOST_IP, 443), 8)
        self.sock = self._context.wrap_socket(sock, server_hostname=API_DOMAIN)


def call(method, path, body=None):
    c = Conn(API_DOMAIN, context=ctx(), timeout=8)
    c.request(method, API + path, body=json.dumps(body) if body else None,
              headers={"Content-Type": "application/json", "Host": API_DOMAIN})
    r = json.loads(c.getresponse().read())
    c.close()
    if not r.get("success"):
        raise SystemExit("Freebox error: %s %s" % (r.get("error_code"), r.get("msg")))
    return r["result"]


def save(token):
    lines = open(ENV_FILE).read().splitlines() if os.path.exists(ENV_FILE) else []
    if FBX is not None:   # config.toml holds the settings: only the token goes into the env file
        lines = [l for l in lines if not l.startswith("FREEBOX_APP_TOKEN=")] + ["FREEBOX_APP_TOKEN=%s" % token]
        with open(ENV_FILE, "w") as f:
            f.write("\n".join(lines) + "\n")
        print('In %s, the freebox entry needs: app_id = "%s" and app_token = "${FREEBOX_APP_TOKEN}"' % (CONFIG, APP["app_id"]))
        return
    lines = [l for l in lines if not re.match(r"^(FREEBOX_[A-Z_]+=|# Freebox)", l)]
    lines += ["# Freebox (app token from freebox_pair.py; trim its permissions in Freebox OS > Access management)",
              "FREEBOX_HOST=%s" % HOST_IP, "FREEBOX_API_DOMAIN=%s" % API_DOMAIN, "FREEBOX_CA=%s" % CA_FILE,
              "FREEBOX_APP_ID=%s" % APP["app_id"], "FREEBOX_APP_TOKEN=%s" % token]
    with open(ENV_FILE, "w") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    res = call("POST", "/login/authorize/", APP)
    token, track = res["app_token"], res["track_id"]
    print("Request sent. Approve \"%s\" on the Freebox now (screen / buttons)..." % APP["app_name"], flush=True)
    deadline = time.time() + 180
    while time.time() < deadline:
        st = call("GET", "/login/authorize/%d" % track)["status"]
        if st == "granted":
            save(token)
            print("Granted. Token saved to", ENV_FILE)
            sys.exit(0)
        if st in ("denied", "timeout", "unknown"):
            sys.exit("Pairing %s." % st)
        time.sleep(2)
    sys.exit("No answer within 3 minutes.")
