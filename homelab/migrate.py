"""exporter.py migrate-env ENV_FILE [CONFIG]: write config.toml from an env file (the settings that used to be
environment variables), then keep only the secrets in the env file. A copy of the env file is kept as
ENV_FILE.pre-config. Secret values are never printed or copied into config.toml: it references them as ${VAR}."""
import json
import os
import re
import shutil
import sys

GENERAL = {"LISTEN": "listen", "INTERVAL": "interval", "LAN_CIDRS": "lan_cidrs"}


def read_env(path):
    env, lines = {}, open(path).read().splitlines()
    for line in lines:
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if m:
            v = m.group(2)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            env[m.group(1)] = v
    return env, lines


def q(v):
    return json.dumps(v)   # a JSON string is a valid TOML basic string


def toml_value(key, v):
    if key == "interval":
        return str(float(v)).rstrip("0").rstrip(".")
    if key == "lan_cidrs":
        return "[%s]" % ", ".join(q(c.strip()) for c in v.split(",") if c.strip())
    return q(v)


def main(argv):
    from .integrations import integration_classes
    if not argv or argv[0] in ("-h", "--help"):
        sys.exit(__doc__)
    env_path = argv[0]
    cfg_path = argv[1] if len(argv) > 1 else "/etc/homelab-live.d/config.toml"
    if os.path.exists(cfg_path):
        sys.exit("%s already exists: not overwriting it" % cfg_path)
    env, lines = read_env(env_path)
    used, keep = set(), set()     # env vars now in config.toml / still needed in the env file (secrets)

    out = ["# homelab live: which integrations to run and their settings (see homelab/config.py and README.md).",
           "# Secrets stay in the env file; \"${VAR}\" takes the value of that environment variable.", "", "[general]"]
    for var, key in GENERAL.items():
        if env.get(var):
            out.append("%s = %s" % (key, toml_value(key, env[var])))
            used.add(var)
    if env.get("EDIT_PASSWORD"):
        out.append('edit_password = "${EDIT_PASSWORD}"')
        keep.add("EDIT_PASSWORD")

    insts = [i for c in integration_classes() for i in c.from_env(env)]
    multi = {i.kind for i in insts if sum(1 for j in insts if j.kind == i.kind) > 1}
    for i in insts:
        out += ["", "[[integration]]", "type = %s" % q(i.kind)]
        if i.kind in multi or i.id != i.kind:
            out.append("id = %s" % q(i.id))
        if i.kind == "netflow":
            used.add("ENABLE_NETFLOW")
        defaults = type(i).defaults()
        for k, var in i.env_vars.items():
            if var not in env or env[var] == "":
                if defaults.get(k):
                    out.append("# %s = %s   (default)" % (k, q(defaults[k])))
                continue
            if k in i.secrets:
                out.append('%s = "${%s}"' % (k, var))
                keep.add(var)
            else:
                out.append("%s = %s" % (k, q(env[var])))
                used.add(var)
    if "ENABLE_NETFLOW" in env:
        used.add("ENABLE_NETFLOW")

    os.makedirs(os.path.dirname(cfg_path) or ".", exist_ok=True)
    with open(cfg_path, "w") as f:
        f.write("\n".join(out) + "\n")
    st = os.stat(env_path)
    os.chmod(cfg_path, 0o640)
    try:
        os.chown(cfg_path, st.st_uid, st.st_gid)
    except PermissionError:
        pass
    # the env file keeps the secrets and anything this program does not use; the moved settings are dropped
    shutil.copy2(env_path, env_path + ".pre-config")
    var = lambda l: (m := re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", l)) and m.group(1)
    kept, i = [], 0
    while i < len(lines):
        if lines[i].lstrip().startswith("#"):   # a comment block goes when all the variables under it moved
            j = i
            while j < len(lines) and lines[j].lstrip().startswith("#"):
                j += 1
            k = j
            while k < len(lines) and var(lines[k]):
                k += 1
            if not (k > j and all(var(l) in used for l in lines[j:k])):
                kept += lines[i:j]
            i = j
            continue
        if not var(lines[i]) in used:
            if lines[i].strip() or (kept and kept[-1].strip()):   # no double blank lines
                kept.append(lines[i])
        i += 1
    with open(env_path, "w") as f:
        f.write("\n".join(kept) + "\n")
    print("wrote %s: %d integrations (%s)" % (cfg_path, len(insts), ", ".join(i.id for i in insts)))
    print("moved to config.toml: %s" % (", ".join(sorted(used)) or "nothing"))
    print("still in %s (secrets, referenced as ${VAR}): %s" % (env_path, ", ".join(sorted(keep)) or "none"))
    others = sorted(v for v in env if v not in used and v not in keep)
    if others:
        print("left untouched in %s (not read by homelab live): %s" % (env_path, ", ".join(others)))
    print("backup of the old env file: %s.pre-config" % env_path)
