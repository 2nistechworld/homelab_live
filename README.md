# homelab live

A live 3D map of a home network in the browser. Your devices sit on an isometric three.js scene, joined by the cables you draw, and the traffic moves along them as particles in real time:

- what Jellyfin and Plex are streaming, and to which device (LAN, internet or VPN);
- internet and Ethernet-port traffic, Wi-Fi devices with their signal, and VPN clients (Freebox);
- Proxmox VMs and LXC containers, with CPU, RAM and traffic;
- NAS CPU, RAM, temperature, network card, disks and Docker containers (Glances);
- torrents (Transmission), the Sonarr / Radarr download queue, and DNS stats (AdGuard Home);
- alerts, 24 h history charts, and Prometheus metrics for Grafana.

Every integration is optional. Fill in the ones you have and the others are skipped.

![The 3D live view: Internet, Freebox, switch, NAS and Proxmox with traffic particles on the cables, a Jellyfin stream to a tablet, and status cards on the left](docs/screenshot.png)

![Animated: traffic particles flowing along the cables between the Internet, Freebox, switch, NAS and Proxmox, and to a tablet playing a Jellyfin stream](docs/network.gif)

![Docker containers of the NAS shown as whales around it, each linked to the NAS by a dashed line, the busiest ones named](docs/screenshot-docker.png)

*Demo data: names, addresses and titles are anonymised. [Full-resolution video](docs/network.mp4).*

## How it works

```
 Jellyfin  Plex  Freebox  Proxmox  Glances  Transmission  Sonarr/Radarr  AdGuard
     \       \      |        |        |          |             /           /
      +------ exporter.py (one Python process, standard library only) ----+
                 | polls each service every few seconds
                 | keeps 24 h of 1-minute averages (history.json)
                 |
       http://<host>:9877
        /viz/             the 3D page (viz/index.html + vendored three.js r160, works offline)
        /api/state        everything live, as JSON (the page reads it every 3 s)
        /api/history      24 h series for the charts
        /api/topology     your layout (GET, POST from the editor)
        /api/alerts       {"status": "ok|warn|crit", "count": n, "alerts": [...]}
        /metrics          Prometheus (jellyfin_*, plex_*, homelab_*)
```

- **One process does everything.** `exporter.py` collects the data and serves the page; the browser does the rendering. You don't need a database, a build step, or any pip packages.
- **API keys stay on the server.** Credentials live only in the env file. The page never sees them: posters, for example, are proxied through `/api/poster/...`.
- **The layout is yours to draw.** Click **Edit** in the page to add devices (server, NAS, Proxmox, LXC, VM, switch, router, Wi-Fi AP, PC…), drag them around, connect them with cables and set their roles (runs Jellyfin / Plex, internet gateway…).
  - Streams follow the shortest path along your cables.
  - Save writes `topology.json` into the state directory. Delete that file to go back to the default layout, `viz/topology.json`.
- **Services are matched to devices automatically.**
  - A device gets the Glances / Transmission data when its details contain that service's IP. You can also tick "Metrics from Glances" in the editor.
  - A hypervisor gets its Proxmox node. Its guests appear in its glass tray, matched by VMID, then by name.

## Requirements

- Linux with Python 3 (tested with 3.13). No packages to install.
- Network access from that machine to the services you want to show.
- A browser with WebGL.

## Install (systemd)

```sh
git clone https://github.com/2nistechworld/homelab_live.git
cd homelab_live
sudo useradd --system --no-create-home --shell /usr/sbin/nologin homelab-live
sudo mkdir -p /opt/homelab-live
sudo cp -r exporter.py freebox_pair.py viz /opt/homelab-live/
sudo install -m 600 homelab-live.env.example /etc/homelab-live.env
sudo nano /etc/homelab-live.env          # fill in what you have (see Configuration)
sudo cp deploy/homelab-live.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now homelab-live
```

Then open **http://&lt;host&gt;:9877/viz/**.

- **Logs:** `journalctl -u homelab-live -f`
- **After changing the env file:** `sudo systemctl restart homelab-live`
- **To update:** run `git pull`, copy `exporter.py` and `viz/` to `/opt/homelab-live/` again, then restart.
- **Saved data:** your layout and the 24 h history are kept in `/var/lib/homelab-live/` and survive updates.

## Install (Docker)

```sh
cp homelab-live.env.example homelab-live.env   # fill it in
docker compose up -d --build
```

The layout and history go to `./data`. The Docker files have not been tested yet; the systemd install is the one in daily use.

## Configuration

All settings are environment variables. `homelab-live.env.example` lists every one of them with comments.

| Integration | Variables | Notes |
|---|---|---|
| General | `LISTEN` (default `0.0.0.0:9877`), `INTERVAL` (seconds, default 5), `LAN_CIDRS` | `LAN_CIDRS`: extra networks counted as LAN, e.g. your IPv6 prefix. |
| Jellyfin | `JELLYFIN_URL`, `JELLYFIN_API_KEY` | Dashboard → API keys. |
| Plex | `PLEX_URL`, `PLEX_TOKEN` | Plex reports each session's bitrate and whether it is LAN or WAN. |
| Proxmox VE | `PVE_URL`, `PVE_TOKEN_ID` (`user@realm!name`), `PVE_TOKEN_SECRET`, `PVE_FINGERPRINT` | Use a read-only API token. The fingerprint is the SHA-256 of the node certificate; update it when Proxmox renews the certificate. Host traffic comes from the node RRD (1-minute averages). |
| Glances | `GLANCES_URL` (e.g. `http://nas:61208`), `GLANCES_IFACE` (auto if empty), `TUNNEL_CONTAINER` | Run Glances in web-server mode (`glances -w`, REST API v4) on the NAS / Docker host. It provides host stats, disks, volumes and Docker containers. Bind-mount pools read-only into the Glances container to see their space. |
| Freebox | `FREEBOX_HOST`, `FREEBOX_API_DOMAIN`, `FREEBOX_CA`, `FREEBOX_APP_ID`, `FREEBOX_APP_TOKEN` | See below. |
| Transmission | `TRANSMISSION_URL` (`…/transmission/rpc`), `TRANSMISSION_USER`, `TRANSMISSION_PASS` | |
| Sonarr / Radarr | `SONARR_URL`, `SONARR_API_KEY`, `RADARR_URL`, `RADARR_API_KEY` | Download queue and the upcoming calendar. |
| AdGuard Home | `ADGUARD_n_URL`, `ADGUARD_n_USER`, `ADGUARD_n_PASS` (n = 1..5) | Read-only API. |
| Netflow (advanced) | `ENABLE_NETFLOW=1` | Per-container LAN / WAN traffic from conntrack. The exporter must run on the Docker host with `conntrack`, root / NET_ADMIN and `/var/run/docker.sock`. Leave it at `0` otherwise. |
| Editor lock | `EDIT_PASSWORD` | The page can't send this password yet, so setting it stops the editor from saving at all. |

### Freebox

1. **Set the address.** Put `FREEBOX_HOST` (the box's LAN IP) in the env file.
2. **Set the API domain.** Open `http://<freebox>/api_version` and copy its `api_domain` value into `FREEBOX_API_DOMAIN`.
3. **Save the certificate.** HTTPS to the box is checked against the *Freebox ECC Intermediate CA*. Save that certificate to the path in `FREEBOX_CA` (default `/etc/homelab-live.d/freebox-ca.pem`).
   - Free publishes its CAs in the [Freebox OS SDK docs](https://dev.freebox.fr/sdk/os/).
   - You can also read it from the box: `openssl s_client -connect <freebox>:443 -showcerts`.
4. **Pair the app.** Run `sudo python3 freebox_pair.py /etc/homelab-live.env` and approve the request on the Freebox screen. The token is written into the env file.
5. **Trim permissions.** In Freebox OS → Access management, remove what the app doesn't need, then restart the service.

The exporter never calls `/vpn/user/`, because that endpoint returns WireGuard private keys. VPN clients come from `/vpn/connection/` and the IP pool instead.

## Prometheus and Grafana

Add a scrape job:

```yaml
scrape_configs:
  - job_name: homelab-live
    scrape_interval: 5s
    static_configs:
      - targets: ["<host>:9877"]
```

- **Metrics:** `jellyfin_*` and `plex_*` cover streams. `homelab_*` covers everything shown on the page: internet, LAN devices, Wi-Fi, ports, VPN, NAS host / containers / volumes / disks, Proxmox nodes and guests, torrents, downloads, AdGuard, streams by path, and alerts.
- **Uptime Kuma:** point a keyword monitor at `/api/alerts`, looking for `"count": 0`.

## Security notes

- **No login.** Anyone who can reach port 9877 can see what is playing, the device list and the layout, and can edit the layout. Keep the port on your LAN, or put it behind a reverse proxy with authentication.
- **Protect the env file.** Keep `/etc/homelab-live.env` at mode 600: it holds every API key.

## License

[MIT](LICENSE): free to use, modify and redistribute, including commercially, as long as the copyright notice is kept.

`viz/vendor/` contains [three.js](https://github.com/mrdoob/three.js) r160 (`three.module.min.js`, `OrbitControls.js`,
`CSS2DRenderer.js`), Copyright 2010-2023 three.js authors, also under the MIT License.
