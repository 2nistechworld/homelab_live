# homelab live

A live 3D map of a home network in the browser. Your devices sit on an isometric three.js scene, joined by the cables you draw, and the traffic moves along them as particles in real time:

- what Jellyfin and Plex are streaming, and to which device (LAN, internet or VPN);
- internet and Ethernet-port traffic, Wi-Fi devices with their signal, and VPN clients (Freebox; UniFi, untested);
- Proxmox VMs and LXC containers, with CPU, RAM and traffic;
- NAS CPU, RAM, temperature, network card, disks and Docker containers (Glances), plus ZFS pool health, the ZFS cache, NVMe temperatures and container image updates (Beszel);
- the apps published by a Traefik reverse proxy: the domain in front of each container, whether it answers through the proxy, and when its TLS certificate expires;
- each app's private backends (database, cache) grouped behind it, and which containers share which Docker network, read through a read-only Docker socket proxy;
- torrents (Transmission), the Sonarr / Radarr download queue, and DNS stats (AdGuard Home);
- the UPS: on mains or on battery, charge, runtime and power draw (NUT);
- alerts and 24 h history charts.

Every integration is optional: list the ones you have in `config.toml`. Each one is a small Python module, so adding
your own router, NAS or service is one file ([guide](docs/integrations.md)).

![The 3D live view: Internet, Freebox, switch, NAS and Proxmox with traffic particles on the cables, a Jellyfin stream to a tablet, and status cards on the left](docs/screenshot.png)

![Animated: traffic particles flowing along the cables between the Internet, Freebox, switch, NAS and Proxmox, and to a tablet playing a Jellyfin stream](docs/network.gif)

![Docker containers of the NAS shown as whales around it: Traefik as a gold hub with a cable to each app it publishes, the apps' private backends as small violet whales behind them, small shared networks as thin coloured cables](docs/screenshot-docker.png)

*Demo data: names, addresses and titles are anonymised. [Full-resolution video](docs/network.mp4).*

## How it works

```
 Jellyfin  Plex  Freebox/UniFi  Proxmox  Glances  Transmission  Sonarr/Radarr  AdGuard  NUT
     \       \        |           |        |          |             /           /      /
      +-- homelab/integrations/: one module per service, returning "roles" --+
                 | exporter.py (one Python process, standard library only)
                 | polls each integration listed in config.toml every few seconds
                 | keeps 24 h of 1-minute averages (history.json)
                 |
       http://<host>:9877
        /viz/             the 3D page (viz/index.html + vendored three.js r160, works offline)
        /api/state        everything live, as JSON (the page reads it every 3 s)
        /api/history      24 h series for the charts
        /api/topology     your layout (GET, POST from the editor)
        /api/alerts       {"status": "ok|warn|crit", "count": n, "alerts": [...]}
```

- **One process does everything.** `exporter.py` collects the data and serves the page; the browser does the rendering. You don't need a database, a build step, or any pip packages.
- **The page knows roles, not products.** An integration returns roles such as `gateway`, `lan_devices`, `hypervisor`, `host` or `media_server`; the page draws roles. A new integration needs no change to the page.
- **API keys stay on the server.** Credentials live only in the env file; `config.toml` refers to them as `${VAR}`. The page never sees them: posters, for example, are proxied through `/api/poster/...`.
- **The layout is yours to draw.** Click **Edit** in the page to add devices (server, NAS, Proxmox, LXC, VM, switch, router, Wi-Fi AP, PC…), drag them around, connect them with cables and set their roles (internet gateway, Internet…).
  - Streams follow the shortest path along your cables.
  - Save writes `topology.json` into the state directory. Delete that file to go back to the default layout, `viz/topology.json`.
- **You choose which device shows which data.** Select a device in the editor and tick integrations under **Data from**: Jellyfin on the NAS, Transmission on a VM, UniFi on the router…
  - Integrations you don't place are matched automatically: a server by its IP in a device's details, router integrations to the internet gateway, a hypervisor to the hypervisor device.
  - A hypervisor's guests appear in its glass tray, matched by VMID, then by name.

## What the particles mean

Every particle comes from real data polled every few seconds; nothing is random decoration. There are two kinds of
particle flows.

**Media streams.** Each Jellyfin or Plex session that is playing creates a flow. It runs from the device the media
server is placed on to the device watching, along the shortest path over your cables. The flow's speed and density
come from the stream's bitrate.

- **Orange:** a LAN viewer.
- **Blue:** an internet viewer; the flow goes out through the router and the globe.
- **Yellow:** a VPN client; the flow goes through the globe to the client's device.

**Measured traffic.** Measured rates become particles on a cable, moving in the direction with more traffic. They are
green unless noted.

| Flow | Data (role) | Drawn on |
|---|---|---|
| Internet line | `gateway`: WAN download / upload | router ↔ globe |
| Router Ethernet ports | `switch_ports`: port counters | router ↔ the cable leading to the devices seen behind that port |
| Server network card | `host`: NIC rates (Glances) | server ↔ its first cable |
| Hypervisor network card | `hypervisor`: node rates (Proxmox, 1-minute average) | hypervisor ↔ its cable |
| VMs / LXC containers | `hypervisor`: each guest's rates | guest ↔ its host, inside the glass tray |
| Wi-Fi devices | `lan_devices`: each device's rates | router ↔ the device in the Wi-Fi ring |
| Docker containers (light blue) | `containers`: each container's rates (Glances) | whale ↔ server, along the dashed line |
| Torrents (purple) | `torrents`: download / upload (Transmission) | torrent client's device → … → globe |
| Remote access (pink) | `remote_access`: the tunnel container's traffic | server → … → globe |

All flows follow the same rules, so equal traffic looks the same everywhere:

- **Speed:** about 5 + 0.25 per Mb/s, capped at 60 Mb/s.
- **Density:** the particles per length of cable grow the same way, with at least 3 and at most 160 particles per flow.
- **Below 1 Mb/s:** speed and density shrink with the square root of the rate, so a few kb/s crawl instead of racing.
- **Thresholds:** a flow disappears below about 50 kb/s on cables, 20 kb/s for Wi-Fi devices and containers, and
  10 kb/s for VMs.

## Requirements

- Linux with Python 3.11 or newer (tested with 3.13). No packages to install.
- Network access from that machine to the services you want to show.
- A browser with WebGL.

## Install (systemd)

```sh
git clone https://github.com/2nistechworld/homelab_live.git
cd homelab_live
sudo useradd --system --no-create-home --shell /usr/sbin/nologin homelab-live
sudo mkdir -p /opt/homelab-live
sudo cp -r exporter.py freebox_pair.py homelab viz /opt/homelab-live/
sudo install -d /etc/homelab-live.d
sudo install -m 640 -g homelab-live config.example.toml /etc/homelab-live.d/config.toml
sudo install -m 640 -g homelab-live homelab-live.env.example /etc/homelab-live.env
sudo nano /etc/homelab-live.d/config.toml   # keep the integrations you have (see Configuration)
sudo nano /etc/homelab-live.env              # their passwords, tokens and API keys
sudo cp deploy/homelab-live.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now homelab-live
```

Then open **http://&lt;host&gt;:9877/viz/**.

- **Logs:** `journalctl -u homelab-live -f`
- **After changing the config or the env file:** `sudo systemctl restart homelab-live`. Mistakes are reported in the log.
- **To update:** run `git pull`, copy `exporter.py`, `homelab/` and `viz/` to `/opt/homelab-live/` again (remove the old `homelab/` first), then restart.
- **Saved data:** your layout and the 24 h history are kept in `/var/lib/homelab-live/` and survive updates.

## Install (Docker)

```sh
cp config.example.toml config.toml              # keep the integrations you have
cp homelab-live.env.example homelab-live.env   # their secrets
docker compose up -d --build
```

The layout and history go to `./data`. The Docker files have not been tested yet; the systemd install is the one in daily use.

## Configuration

Two files:

- **`/etc/homelab-live.d/config.toml`** lists the integrations to run and their settings. Start from
  [`config.example.toml`](config.example.toml): every integration and setting is in it, with comments.
- **`/etc/homelab-live.env`** holds the secrets. `config.toml` refers to them as `"${NAME}"`, so the config file can
  be shared or kept in git without any credential in it.

```toml
[general]
listen = "0.0.0.0:9877"
interval = 5

[[integration]]
type = "jellyfin"
url = "http://192.168.1.10:8096"
api_key = "${JELLYFIN_API_KEY}"      # JELLYFIN_API_KEY=... in the env file

[[integration]]
type = "adguard"                     # the same type twice: give each an id
id = "dns-primary"
url = "http://192.168.1.2"
user = "admin"
password = "${ADGUARD_1_PASS}"
```

Any block also takes `name` (title in the page), `interval` (seconds) and `enabled = false`. A block with an unknown
setting, a missing required setting or an unset `${VAR}` is skipped and explained in the log; the others keep running.

| Type | Settings | Notes |
|---|---|---|
| `jellyfin` | `url`, `api_key` | Dashboard → API keys. |
| `plex` | `url`, `token` | Plex reports each session's bitrate and whether it is LAN or WAN. |
| `proxmox` | `url`, `token_id` (`user@realm!name`), `token_secret`, `fingerprint` | Use a read-only API token. The fingerprint is the SHA-256 of the node certificate; update it when Proxmox renews the certificate. Host traffic comes from the node RRD (1-minute averages). |
| `glances` | `url` (e.g. `http://nas:61208`), `iface` (auto if empty), `tunnel_container` | Glances in web-server mode (REST API v4) on the NAS / Docker host: see [Glances](#glances) for a compose file. |
| `linux_traffic` | `node`, `token`, `stale_after` | Accepts host telemetry sent by a Linux or macOS reporter. See [the upload protocol](docs/integrations.md#receiving-host-telemetry). |
| `freebox` | `host`, `api_domain`, `ca`, `app_id`, `app_token` | See below. |
| `unifi` | `url`, `username`, `password`, `fingerprint`, `site`, `ports_of` | **Untested on real hardware** (written against the controller API, tested with a mock). Use a local "View only" admin. Get the fingerprint with `openssl s_client -connect <console>:443 </dev/null 2>/dev/null \| openssl x509 -noout -fingerprint -sha256`. |
| `beszel` | `url`, `username`, `password`, `system` | Adds to Glances: see [Beszel](#beszel). |
| `traefik` | `url`, `username`, `password`, `container`, `probe`, `probe_host`, `cert_warn_days` | The containers behind a Traefik reverse proxy: see [Traefik](#traefik). |
| `docker` | `url` | Docker networks and compose dependencies, through a read-only socket proxy: see [Docker networks](#docker-networks). |
| `transmission` | `url` (`…/transmission/rpc`), `user`, `password` | |
| `sonarr`, `radarr` | `url`, `api_key` | Download queue and the upcoming calendar. |
| `adguard` | `url`, `user`, `password` | Read-only API. One block per instance. |
| `nut` | `host`, `port` (3493), `ups` (all if empty), `username`, `password` | A UPS through a NUT server: see [UPS (NUT)](#ups-nut). |
| `netflow` | (none) | Measured throughput of Jellyfin streams (bytes actually sent to the client, from conntrack). The exporter must run on the Docker host with `conntrack`, root / NET_ADMIN and `/var/run/docker.sock`. |

`[general]` takes `listen` (default `0.0.0.0:9877`), `interval` (seconds, default 5), `lan_cidrs` (extra networks
counted as LAN, e.g. your IPv6 prefix) and `edit_password` (the page can't send it yet, so setting it stops the
editor from saving at all).

**Upgrading from an env-file-only install.** Without `config.toml`, the old environment variables still work. To
switch, run `sudo python3 /opt/homelab-live/exporter.py migrate-env /etc/homelab-live.env`: it writes `config.toml`
from your settings, leaves only the secrets in the env file (a backup is kept as `.pre-config`) and prints variable
names, never values.

### Writing an integration

See [docs/integrations.md](docs/integrations.md) and the commented [template](docs/integration_template.py): a class
with a `poll()` that returns roles, dropped into `homelab/integrations/`.

### Glances

Glances runs on the NAS / Docker host and gives the host stats, disks, volumes and Docker containers. A compose file
for it, API only:

```yaml
services:
  glances:
    image: nicolargo/glances:4.5.9-full
    container_name: glances
    restart: unless-stopped
    network_mode: host                      # sees the real network interfaces
    pid: host                               # sees host processes / load
    environment:
      # -w                 web server (REST API) on :61208
      # --disable-webui    API only, no web interface
      # --disable-plugin   don't expose the process list (command lines can contain secrets)
      # -t 5               refresh every 5 s (lower CPU than the default 2 s)
      GLANCES_OPT: "-w --disable-webui --disable-plugin processlist -t 5"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro   # per-container CPU/RAM/network
      - /etc/os-release:/etc/os-release:ro
      # each pool / disk whose space you want to see, read-only, at the same path:
      - /mnt/media:/mnt/media:ro
      - /mnt/downloads:/mnt/downloads:ro
```

Then add it to `config.toml`:

```toml
[[integration]]
type = "glances"
url = "http://<nas-ip>:61208"
```

The API has no password, so keep port 61208 on your LAN. In the editor, tick **Glances** under **Data from** on
the device it runs on (it is also matched automatically when that device's details contain the NAS IP).

### Beszel

If the server is also monitored by a [Beszel](https://beszel.dev) hub, homelab live adds what Glances doesn't give:

- **ZFS pool health** next to each pool in the storage bars (✓ when ONLINE), the scrub status when Beszel has it,
  and a critical alert as soon as a pool leaves ONLINE (DEGRADED, FAULTED…);
- the **ZFS cache (ARC)**: how much of the RAM in use is ZFS cache;
- **NVMe temperatures** next to the CPU one;
- a **⬆ mark on containers with an image update**, and the count on the server card.

Beszel stores a sample every minute, so it is read every 30 s; the live 5 s data still comes from Glances.

1. In the hub's admin panel (`http://<hub>:8090/_/`), add a record to **users** with the **readonly** role.
2. Share the server with it: in **systems**, add that user to the server's `users` field.
3. Put the login in the env file (`BESZEL_USER=…`, `BESZEL_PASS=…`) and add:

```toml
[[integration]]
type = "beszel"
url = "http://<hub-ip>:8090"
username = "${BESZEL_USER}"
password = "${BESZEL_PASS}"
# system = "NAS"      # needed only when several systems are shared with the account
```

The data goes on the server (matched by the system's IP, otherwise the device showing Glances).

### Traefik

If the server's containers are published by a [Traefik](https://traefik.io) reverse proxy (domain names, TLS),
homelab live shows which container is behind each domain:

- in the **Docker view**, the Traefik container is drawn bigger and in gold, in the middle of the containers it
  publishes, with a gold cable to each of them (red when that app does not answer); those containers get a lock mark;
- a **Reverse proxy** section in the server's details: each domain, the container behind it, the HTTP status and
  response time, and the days left on its certificate;
- **alerts** when an app answers 502/503/504 or not at all through the proxy, when a router has a configuration
  error, or when a certificate is invalid or expires in less than 14 days.

Containers are matched by name (router `radarr` or service `radarr-compose` → container `radarr`; `transmission` →
`transmission-openvpn`). Every minute, each domain is requested once through Traefik itself (on its IP, with the
domain as the TLS name), which also reads the certificate actually served; set `probe = false` to only read the API.

Turn the API on (read-only): `--api.insecure=true` publishes it on port 8080 of the Traefik container; or route
`api@internal` behind basic auth and set `username` / `password` (`${TRAEFIK_PASS}` in the env file).

```toml
[[integration]]
type = "traefik"
url = "http://<traefik-ip>:8080"
# container = "traefik"   # its container name, if different
```

### Docker networks

With a read-only [Docker socket proxy](https://github.com/Tecnativa/docker-socket-proxy) on the server, the Docker
view groups each app with its private backends:

- a container that shares an **internal** network (`internal: true`, no internet) with a single published app, or
  a compose `depends_on` target used by one container only, is drawn as a small violet whale behind that app, on a
  violet cable (red when it is stopped); hovering shows "backend of …" and the container's networks;
- containers only on internal networks get a shield mark (no internet access, not reachable from the LAN);
- small shared networks (a mail relay, a notification service) are drawn as thin cables in their own colour, from
  the container that is only on that network to each container using it;
- an **alert** names the app when one of its dependencies is stopped.

Only the two list endpoints are read (`/containers/json`, `/networks`). Never point it at the Docker socket itself,
and allow nothing else on the proxy: a container's "inspect" returns its environment variables (passwords).

```yaml
  docker-socket-proxy:
    image: tecnativa/docker-socket-proxy
    environment:
      CONTAINERS: 1
      NETWORKS: 1
      POST: 0                 # read-only
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    tmpfs:
      - /run
      - /tmp
    read_only: true
    ports:
      - "2375:2375"           # restrict it to the homelab live host with a firewall rule
```

```toml
[[integration]]
type = "docker"
url = "http://<server-ip>:2375"
```

### UPS (NUT)

The UPS is plugged into a machine by USB, and that machine runs a NUT server (`upsd`) that homelab live reads over
the network (TCP 3493):

- **OpenMediaVault:** install the **nut** plugin, select your UPS, and turn on **Remote monitoring**.
- **Synology:** Control Panel → Hardware & Power → UPS → **Enable network UPS server**, and add this host's IP.
- **TrueNAS, Proxmox, Debian:** the `nut` package, with `LISTEN 0.0.0.0 3493` in `upsd.conf`.

```toml
[[integration]]
type = "nut"
host = "<nas-ip>"
```

Reading the values needs no login on a default `upsd`. If yours asks for one, add `username` and
`password = "${NUT_PASS}"` (the monitor user from `upsd.users`). Check it from this host with `upsc ups@<nas-ip>`.

**Put it on the map.** In the editor, add a device of type **UPS** and connect it to the machine it is plugged into:
a cable from a UPS is a thin **USB** cable that carries no network traffic (any cable can be switched between Network
and USB in its settings). The UPS then shows its charge as a 5-segment gauge on its front: green on mains, amber and
blinking on battery, red when low. Its label gives the state, charge and power, and clicking it opens the details:
charge, runtime, load, voltages and 24 h charts. The NAS card on the left gets a UPS line too.

Without a UPS device on the map, the UPS data goes on the device the NUT server runs on (matched by IP, otherwise the
server); **Data from** moves it anywhere.
Most small UPS only report the load in %; the power shown is then that % of the nominal power, marked `≈`.

Alerts: **on battery (power cut)** with the charge and minutes left, battery low, overloaded, replace the battery,
and UPS off.

### Freebox

1. **Set the address.** Add a `freebox` block to `config.toml` with `host` (the box's LAN IP).
2. **Set the API domain.** Open `http://<freebox>/api_version` and copy its `api_domain` value into `api_domain`.
3. **Save the certificate.** HTTPS to the box is checked against the *Freebox ECC Intermediate CA*. Save that certificate to the path in `ca` (default `/etc/homelab-live.d/freebox-ca.pem`).
   - Free publishes its CAs in the [Freebox OS SDK docs](https://dev.freebox.fr/sdk/os/).
   - You can also read it from the box: `openssl s_client -connect <freebox>:443 -showcerts`.
4. **Pair the app.** Run `sudo python3 freebox_pair.py /etc/homelab-live.env` and approve the request on the Freebox screen. The token is written into the env file as `FREEBOX_APP_TOKEN`; add the `app_id` it prints and `app_token = "${FREEBOX_APP_TOKEN}"` to the block.
5. **Trim permissions.** In Freebox OS → Access management, remove what the app doesn't need, then restart the service.

The exporter never calls `/vpn/user/`, because that endpoint returns WireGuard private keys. VPN clients come from `/vpn/connection/` and the IP pool instead.

## Monitoring it

`GET /api/alerts` returns `{"status": "ok|warn|crit", "count": n, "alerts": [...]}`: point an Uptime Kuma keyword
monitor at it, looking for `"count": 0`.

## Security notes

- **No login.** Anyone who can reach port 9877 can see what is playing, the device list and the layout, and can edit the layout. Keep the port on your LAN, or put it behind a reverse proxy with authentication.
- **Protect the env file.** Keep `/etc/homelab-live.env` readable only by root and the service (mode 640, group `homelab-live`): it holds every API key.

## License

[MIT](LICENSE): free to use, modify and redistribute, including commercially, as long as the copyright notice is kept.

`viz/vendor/` contains [three.js](https://github.com/mrdoob/three.js) r160 (`three.module.min.js`, `OrbitControls.js`,
`CSS2DRenderer.js`), Copyright 2010-2023 three.js authors, also under the MIT License.
