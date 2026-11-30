"""config.toml: the integrations to run and the general settings.

    [general]
    listen = "0.0.0.0:9877"
    interval = 5
    lan_cidrs = ["2001:db8:42::/64"]

    [[integration]]
    type = "glances"            # which integration (a module in homelab/integrations/)
    id = "nas"                  # optional, default = type (type-1, type-2... when a type is used more than once)
    name = "NAS"                # optional, shown in the page
    url = "http://192.168.1.10:61208"

    [[integration]]
    type = "jellyfin"
    url = "http://192.168.1.10:8096"
    api_key = "${JELLYFIN_API_KEY}"   # ${VAR}: taken from the environment (the env file), so secrets stay out of this file

Path: $HOMELAB_CONFIG, default /etc/homelab-live.d/config.toml. Without the file, everything comes from environment
variables as before (see homelab-live.env.example)."""
import os
import re
import tomllib

PATH = os.environ.get("HOMELAB_CONFIG") or "/etc/homelab-live.d/config.toml"
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _load():
    if not os.path.isfile(PATH):
        return None
    try:
        with open(PATH, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise SystemExit("cannot read %s: %s" % (PATH, e))


CONFIG = _load()          # None = no config file: environment variables only


def expand(v):
    """Replace ${VAR} in strings with the environment variable (a missing variable is an error)."""
    if isinstance(v, list):
        return [expand(x) for x in v]
    if not isinstance(v, str):
        return v

    def sub(m):
        if m.group(1) not in os.environ:
            raise ValueError("environment variable %s is not set" % m.group(1))
        return os.environ[m.group(1)]
    return _VAR.sub(sub, v)


def general(key, env_name, default):
    """A [general] setting, else the environment variable, else the default."""
    g = (CONFIG or {}).get("general") or {}
    if key in g:
        return expand(g[key])
    return os.environ.get(env_name, default)


def integrations():
    """The [[integration]] tables, or None without a config file."""
    return None if CONFIG is None else list(CONFIG.get("integration") or [])
