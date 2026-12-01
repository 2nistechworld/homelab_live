"""NUT (Network UPS Tools): UPS status, battery charge and runtime, load and power, read from a NUT server (upsd).

The UPS is plugged into a machine by USB and that machine runs the NUT server: on OpenMediaVault, install the
"nut" plugin and turn on "Remote monitoring"; on Synology, "Enable network UPS server" and allow this host's IP;
on TrueNAS / Proxmox / Debian, upsd with LISTEN 0.0.0.0 in upsd.conf. Reading the values needs no login on a
default upsd; set username / password only if your server requires one (the monitor user of upsd.users).

    [[integration]]
    type = "nut"
    host = "192.168.1.10"            # the machine the UPS is plugged into
    # port = 3493
    # ups = "ups"                    # the UPS name on that server; default: every UPS it has
    # username = "monuser"
    # password = "${NUT_PASS}"
"""
import socket

from ..core import Integration

# ups.status flags (several at once, e.g. "OB DISCHRG LB")
FLAGS = {"OL": "on mains", "OB": "on battery", "LB": "battery low", "HB": "battery high", "RB": "replace battery",
         "CHRG": "charging", "DISCHRG": "discharging", "BYPASS": "bypass", "CAL": "calibrating", "OFF": "off",
         "OVER": "overloaded", "TRIM": "trimming voltage", "BOOST": "boosting voltage", "FSD": "shutting down"}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class NUT(Integration):
    kind = "nut"
    title = "UPS"
    roles = ("power",)
    env = {"host": "NUT_HOST", "port": ("NUT_PORT", "3493"), "ups": "NUT_UPS", "username": "NUT_USER", "password": "NUT_PASS"}
    required = ("host",)
    secrets = ("password",)
    order = 60
    keep_stale = True       # a UPS that stops answering is worth seeing with its last values

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.down_alert = ("%s-api" % self.id, "%s: NUT server unreachable" % self.title, 120)

    # ------------------------------------------------------------ protocol (plain text over TCP, one line per answer)
    def _session(self):
        s = socket.create_connection((self.cfg["host"], int(self.cfg["port"] or 3493)), timeout=5)
        f = s.makefile("rw", encoding="utf-8", newline="\n")

        def cmd(line, multi=False):
            f.write(line + "\n")
            f.flush()
            out = []
            while True:
                r = f.readline()
                if not r:
                    raise ConnectionError("NUT server closed the connection")
                r = r.rstrip("\n")
                if r.startswith("ERR "):
                    what = line.split(" ")[0] if line.startswith(("USERNAME", "PASSWORD")) else line   # never log the password
                    raise RuntimeError("NUT %s: %s" % (what, r[4:]))
                if not multi:
                    return r
                if r.startswith("BEGIN "):
                    continue
                if r.startswith("END "):
                    return out
                out.append(r)
        return s, cmd

    @staticmethod
    def _split(line):
        """'VAR ups battery.charge "100"' -> ['VAR', 'ups', 'battery.charge', '100'] (quoted values may hold spaces)."""
        head, _, quoted = line.partition('"')
        parts = head.split()
        if quoted:
            parts.append(quoted.rsplit('"', 1)[0].replace('\\"', '"').replace("\\\\", "\\"))
        return parts

    # ------------------------------------------------------------ roles
    def poll(self):
        s, cmd = self._session()
        try:
            if self.cfg["username"]:
                cmd("USERNAME " + self.cfg["username"])
                cmd("PASSWORD " + (self.cfg["password"] or ""))
            names = {}
            for l in cmd("LIST UPS", True):
                p = self._split(l)
                if len(p) >= 3:
                    names[p[1]] = p[2]
            want = (self.cfg["ups"] or "").strip()
            if want:
                if want not in names:
                    raise RuntimeError("no UPS named %r on the NUT server (it has: %s)" % (want, ", ".join(names) or "none"))
                names = {want: names[want]}
            upses = []
            for name, desc in names.items():
                v = {p[2]: p[3] for p in map(self._split, cmd("LIST VAR " + name, True)) if len(p) >= 4}
                upses.append(self._ups(name, desc, v))
            try:
                cmd("LOGOUT")
            except Exception:
                pass
        finally:
            s.close()
        if upses:
            u = upses[0]
            self.info = {"name": " ".join(x for x in (u["mfr"], u["model"]) if x) or u["id"], "version": u.get("firmware") or ""}
        return {"power": {"ip": self.cfg["host"], "ups": upses}}

    @staticmethod
    def _ups(name, desc, v):
        flags = (v.get("ups.status") or "").split()
        state = ("shutting down" if "FSD" in flags else "battery low" if "LB" in flags else "on battery" if "OB" in flags
                 else "off" if "OFF" in flags else "on mains" if "OL" in flags else "unknown")
        load = _num(v.get("ups.load"))
        nominal = _num(v.get("ups.realpower.nominal"))
        if nominal is None and _num(v.get("ups.power.nominal")) is not None:
            nominal = _num(v["ups.power.nominal"]) * 0.6    # VA -> W, a typical power factor
        power, estimated = _num(v.get("ups.realpower")), False
        if power is None and load is not None and nominal:
            power, estimated = load * nominal / 100, True   # most small UPS only report the load in %
        model = (v.get("ups.model") or v.get("device.model") or "").strip()
        return {
            "id": name, "name": desc if desc and desc != "Description unavailable" else model or name,
            "mfr": (v.get("ups.mfr") or v.get("device.mfr") or "").strip(), "model": model,
            "firmware": (v.get("ups.firmware") or "").strip(),
            "state": state, "on_battery": "OB" in flags, "flags": [FLAGS.get(f, f) for f in flags],
            "charge": _num(v.get("battery.charge")), "charge_low": _num(v.get("battery.charge.low")),
            "runtime": _num(v.get("battery.runtime")), "runtime_low": _num(v.get("battery.runtime.low")),
            "load": load, "power_w": power, "power_estimated": estimated, "power_nominal_w": nominal,
            "input_v": _num(v.get("input.voltage")), "input_nominal_v": _num(v.get("input.voltage.nominal")),
            "output_v": _num(v.get("output.voltage")), "battery_v": _num(v.get("battery.voltage")),
            "battery_type": v.get("battery.type"), "battery_date": v.get("battery.mfr.date") or v.get("battery.date"),
            "transfer_reason": v.get("input.transfer.reason"), "test_result": v.get("ups.test.result"),
            "beeper": v.get("ups.beeper.status"),
        }

    def alerts(self):
        out = []
        for u in (self.data.get("power") or {}).get("ups", []):
            aid, nm = "%s-%s" % (self.id, u["id"]), u["name"]
            left = ""
            if u["charge"] is not None:
                left = " · %.0f%%" % u["charge"]
            if u["runtime"]:
                left += " · %d min left" % (u["runtime"] // 60)
            if u["state"] in ("battery low", "shutting down"):
                out.append((aid + "-lb", "crit", "%s: %s%s" % (nm, u["state"], left), 0))
            elif u["on_battery"]:
                out.append((aid + "-ob", "crit", "%s on battery (power cut)%s" % (nm, left), 5))
            if "overloaded" in u["flags"]:
                out.append((aid + "-over", "crit", "%s overloaded (%s%% load)" % (nm, "%.0f" % u["load"] if u["load"] is not None else "?"), 10))
            if "replace battery" in u["flags"]:
                out.append((aid + "-rb", "warn", "%s: replace the battery" % nm, 60))
            if u["state"] == "off":
                out.append((aid + "-off", "warn", "%s is off" % nm, 60))
        return out
