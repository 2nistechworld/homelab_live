#!/usr/bin/env python3
"""
homelab live: a live 3D view of a home network (Python 3 standard library only).

Polls the integrations listed in config.toml, or set by environment variables (homelab/integrations/: Freebox, Proxmox, Glances, Jellyfin,
Plex, Transmission, Sonarr / Radarr, AdGuard Home, netflow) and serves the three.js page in ./viz at /viz/, the
live JSON by role at /api/state, /api/history (24 h of 1-minute averages), /api/alerts and the layout at
/api/topology. Every integration is optional. See README.md.
"""
import sys

if __name__ == "__main__":
    if sys.argv[1:2] == ["migrate-env"]:    # exporter.py migrate-env ENV_FILE [CONFIG]: env file -> config.toml
        from homelab.migrate import main
        main(sys.argv[2:])
    else:
        from homelab.server import main
        main()
