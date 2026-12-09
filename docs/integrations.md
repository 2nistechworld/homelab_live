# Writing an integration

An integration is one Python file in `homelab/integrations/`. It polls a device or service and returns its data in
**roles**. The 3D page only knows roles, never products, so a new router, NAS or hypervisor shows up in the page
without changing the page or the core.

Start from [`integration_template.py`](integration_template.py): copy it to `homelab/integrations/<name>.py`, rename
the class, and fill in `poll()`. The existing integrations are good examples: `unifi.py` (router, Wi-Fi clients,
switch ports), `glances.py` (server), `proxmox.py` (hypervisor), `jellyfin.py` (media server), `nut.py` (UPS, a plain TCP protocol).

## The class

```python
from ..core import Integration, get_json, http_request, Rates, scope_of, log

class MyRouter(Integration):
    kind = "myrouter"                       # the type name in config.toml; also the default id
    title = "My Router"                     # shown in the page
    roles = ("gateway", "lan_devices")      # the roles poll() can return
    env = {"url": "MYROUTER_URL", "token": "MYROUTER_TOKEN", "site": ("MYROUTER_SITE", "default")}
    required = ("url", "token")             # without these the integration is not started
    secrets = ("token",)                    # credentials: kept in the env file, ${VAR} in config.toml
    every = None                            # poll interval in seconds (None = the global interval, 5 s)
    keep_stale = False                      # on a failed poll: keep the last data (True) or drop it
    down_alert = ("myrouter-api", "My Router unreachable", 120)   # (id, text, seconds before it shows)

    def poll(self):
        st = get_json(self.cfg["url"] + "/api/status", {"Authorization": "Bearer " + self.cfg["token"]})
        return {"gateway": {...}, "lan_devices": {"devices": [...]}}
```

- **Settings.** The keys of `env` are the setting names used in `config.toml`; the values are the environment
  variable names used when there is no config file (`(VAR, default)` for a default). They arrive in `self.cfg`, as
  strings.
- **`poll()`** runs in the collector thread. Return `{role: data}`; raise on any error and the source is marked down
  (its `down_alert` shows after the grace time). Keep sessions, tokens and previous counters on `self`.
- **`self.info = {"name": ..., "version": ...}`** (optional) is shown next to the source in the page.
- **One file can hold several classes** (see `arr.py`: Sonarr and Radarr share a base class with `kind = ""`, which
  is not loaded on its own).

Optional hooks:

| Hook | What for |
|---|---|
| `alerts(self)` | Extra conditions while up: list of `(id, level, text, grace_seconds)`, level `"warn"` or `"crit"`. Read `self.data` (your last poll). The alert points at your source. |
| `poster_id` + `poster_request(self, mid)` | Posters for media: `poster_id` is a regex for the ids; return a `urllib.request.Request`. The page loads `/api/poster/<source id>/<mid>`. |
| `backfill_series` + `history_backfill(self)` | Fill the 24 h history after a restart from the device's own history: `{series: [(minute_ts, value)]}`. |
| `failed(self)` | Data to keep after a failed poll (default: none, or the last data with `keep_stale`). |
| `from_env(cls, env)` | Only for unusual environment layouts (numbered variables, see `adguard.py`). |

Helpers in `homelab/core.py`:

| Helper | |
|---|---|
| `get_json(url, headers, timeout, data)` | GET (or POST with `data`) and decode JSON. |
| `http_request(url, method, headers, body, timeout, fingerprint)` | Any status, response headers (cookies), raw body. A dict / list body is sent as JSON. `fingerprint` pins a self-signed HTTPS certificate (SHA-256). |
| `Rates()` | Bits/s from byte counters that only move every few seconds: `rx_bps, tx_bps = self.rates.update(key, rx_bytes, tx_bytes, time.time())`, then `self.rates.keep(seen_keys)`. |
| `scope_of(ip)` | `"lan"`, `"wan"` or `"local"` (uses `lan_cidrs`). |
| `log(...)` | Print to the journal. |

Never put a secret in a log message or in the returned data: everything `poll()` returns is visible in `/api/state`.

## Roles

Rates are **bits per second**. Sizes are bytes. The fields in **bold** are what the page needs at least; every other
field can be `None` or left out, and the page hides what it doesn't get.

### gateway: the internet link (one value)

`{`**`state`**` ("up" or anything else = down), `**`rx_bps`**` (download), `**`tx_bps`**` (upload), ipv4, media ("ftth" shows "Fibre"),
type, bw_down, bw_up (line speed, bits/s), system: {model, firmware, uptime (text), sensors: [{name, value °C}], fans: [{name, value rpm}]}}`

### lan_devices: devices on the network (merged over all sources)

`{"devices": [{`**`mac`**`, `**`name`**`, `**`ips`**` (IPv4 list), `**`conn`**` ("wifi" / "ethernet"), `**`down_bps`**`, `**`up_bps`**`, addrs (all addresses, IPv6 too),
type (`smartphone`, `tablet`, `watch`, `laptop`, `tv`… picks the 3D model), vendor, band ("2d4g", "5g", "6g"), signal (dBm), ssid,
standard, phy_down_mbps, phy_up_mbps}]}`

Wi-Fi devices are drawn around the device your source is placed on, active ones first.

### switch_ports: Ethernet ports of one device

`{"ports": [{`**`id`**`, name, `**`link`**` ("up" / "down"), speed (Mb/s), duplex, `**`macs`**` (MACs seen behind the port),
`**`rx_bps`**` (from the device behind it), `**`tx_bps`**` (to it)}]}`

### vpn: a VPN server

`{"servers": [{name, type, state ("started")}], "users": [{login, ip}], "conns": [{id, user, vpn, src_ip, local_ip, since, auth, down_bps, up_bps, down_bytes, up_bytes}]}`

### hypervisor

`{"nodes": [{`**`node`**`, `**`status`**` ("online"), cpu (0-1), maxcpu, mem, maxmem, uptime, rx_bps, tx_bps}],
"guests": [{`**`id`**` (unique), `**`vmid`**`, `**`name`**`, `**`type`**` ("qemu" / "lxc"), `**`node`**`, `**`status`**` ("running"), cpu (0-1), maxcpu, mem, maxmem, uptime, rx_bps, tx_bps, ips}]}`

### host, storage, containers, remote_access: a server

- `host`: `{`**`cpu`**` (%), `**`mem_used`**`, `**`mem_total`**`, ip (matches the device's details), hostname, os, cpu_name, cores, load1, temp (°C), uptime (text), nic: {name, rx_bps, tx_bps, speed}}`
- `storage`: `{"volumes": [{name, mnt, type, size, used, free, percent}], "disks": [{name, read_bps, write_bps}]}`
- `containers`: `{"containers": [{`**`name`**`, `**`status`**` ("running", "healthy", "unhealthy", "exited"…), image, cpu (%), mem, uptime, rx_bps, tx_bps, host_net}]}`
- `remote_access`: `{name, running, status, uptime, rx_bps, tx_bps}`, a tunnel to the internet (drawn to the globe)

### media_server, media_manager

- `media_server`: `{"streams": [{`**`session`**`, `**`title`**`, `**`remote_ip`**`, `**`scope`**` ("lan" / "wan"), `**`bitrate`**`, `**`paused`**` (0/1), user, client, device,
  media_type, play_method, video_codec, resolution, progress (0-1), poster, measured (None)}], "recent": [{app, kind ("movie" / "series"), title, year, sub, added (epoch), poster}]}`
- `media_manager`: `{"queue": [{app, title, year, episode, release, status, state, client, size, progress, timeleft, poster, warnings}], "upcoming": [{app, kind, title, year, sub, when (epoch), poster}]}`

### pools, sensors, container_info: extras for a server

Shown on the server node, next to its `host` / `storage` / `containers` data (`ip` places them):

- `pools`: `{ip, arc (ZFS cache, bytes), "pools": [{`**`name`**`, `**`health`**` ("ONLINE"…), type, size, used, free, percent, scrub, status}]}`, matched to the storage volumes by name
- `sensors`: `{ip, "temps": [{name, value °C, kind ("cpu" / "nvme" / "other"), drive (true: one figure per drive)}]}`
- `container_info`: `{ip, "containers": [{`**`name`**`, update (image update available), health, image, status}]}`, matched to the containers by name

### proxy: reverse proxy

Shown on the server node and its Docker view (`ip` places it): `{ip, name, version, container (the proxy's own
container name), "routes": [{`**`name`**`, `**`service`**`, `**`domains`**`, tls, port, status, errors, backends: [{url, status}],
probe: {code, ms, ok, error} (a request through the proxy), cert: {expires (epoch), issuer, error}}]}`. Routes are
matched to the containers by `name`, then `service` (without a `-compose` suffix), then by prefix.

### container_net: Docker networks

Shown in the server's Docker view (`ip` places it): `{ip, "networks": [{`**`name`**`, driver, `**`internal`**`, subnet}],
"containers": [{`**`name`**`, state, project, service, `**`networks`**` (names), mode ("host" / "none" / "container:…" or ""),
`**`depends`**` (container names, from the compose depends_on label)}]}`. Never include environment variables.

### power: UPS

`{ip (the NUT server, to place it on a device), "ups": [{`**`id`**`, `**`name`**`, `**`state`**` ("on mains", "on battery", "battery low", "off"…), `**`on_battery`**`, `**`charge`**` (%), runtime (s),
load (%), power_w, power_estimated (from load × nominal), power_nominal_w, input_v, battery_v, flags (texts), battery_date, transfer_reason, test_result, model, mfr}]}`

### torrents, dns, flow_meter

- `torrents`: `{`**`dl_bps`**`, `**`ul_bps`**`, ip, total, downloading, seeding, stopped, errors, transferring, torrents: [{name, status, pct, dl_bps, ul_bps, peers, ratio, eta, size}]}`
- `dns`: `{host, protection, version, queries, blocked, avg_ms, clients: {ip: {q, b}}, top_blocked: {domain: n}, hourly: {queries: [24], blocked: [24], end}, blocked_since}`
- `flow_meter`: `{"peer_tx_bps": {ip: bits/s}}`, the measured rate of streams to that IP

A role that the page doesn't draw yet can still be returned: it appears in `/api/state` for other tools.

## Trying it

```sh
cat > /tmp/test.toml <<'EOF'
[general]
listen = "127.0.0.1:9879"
[[integration]]
type = "myrouter"
url = "https://192.168.1.1"
token = "${MYROUTER_TOKEN}"
EOF
MYROUTER_TOKEN=... HOMELAB_CONFIG=/tmp/test.toml STATE_DIR=/tmp/hl python3 -u exporter.py
curl -s localhost:9879/api/state | python3 -m json.tool | less
```

Open `http://127.0.0.1:9879/viz/`, click **Edit**, select the device your integration belongs to and tick it under
**Data from**. A setting with a typo, a missing required setting or an unset `${VAR}` is reported in the log and the
integration is skipped; the others keep running.


## Receiving host telemetry

The `linux_traffic` integration accepts samples from a reporting host. Set the source ID used in the
upload URL and the topology node ID used to display telemetry on that device. The sidebar shows
live rates and available CPU, RAM, and Wi-Fi metrics. Click the card or device in the map to see
its details.

```toml
[[integration]]
type = "linux_traffic"
id = "laptop"
node = "laptop-node"
token = "${LAPTOP_TRAFFIC_TOKEN}"
stale_after = 35
```

Store a separate random token for each reporter in the environment file. For uploads across the network,
terminate HTTPS at a trusted proxy and forward the `Authorization` header to Homelab Live.

Send JSON to `POST /api/linux-traffic/laptop` with `Authorization: Bearer <token>`. Include `interface`
and cumulative byte counts `rx_bytes` and `tx_bytes`. Optional fields are `ipv4`, `cpu_percent`,
`ram_used`, `ram_total`, `wifi_signal` (dBm), `wifi_frequency` (MHz), and `wifi_rx_mbps` and
`wifi_tx_mbps` (negotiated link rates). Successful uploads return HTTP 204.

Each `linux_traffic` entry in `/api/state` includes the configured node, interface, `received_at` as a
Unix timestamp, and `rx_bps` and `tx_bps`. Rates need two samples from the same interface. Changing
interfaces or resetting counters starts a new baseline. Samples expire after `stale_after` seconds
(default 35). Use a timeout longer than the reporter's sampling interval.
