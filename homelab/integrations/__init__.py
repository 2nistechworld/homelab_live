"""Integrations: one module per service. Each defines an Integration subclass (see ../core.py and README).

Every module in this package is imported at start-up. The instances to run come from config.toml ([[integration]]
tables, see ../config.py) or, without that file, from environment variables (each class's from_env())."""
import collections
import importlib
import inspect
import os
import pkgutil

from .. import config
from ..core import Integration, log


def integration_classes():
    classes = []
    for m in pkgutil.iter_modules(__path__):
        try:
            mod = importlib.import_module("%s.%s" % (__name__, m.name))
        except Exception as e:
            log("integration %s failed to load: %s" % (m.name, e))
            continue
        for _, c in inspect.getmembers(mod, inspect.isclass):
            if issubclass(c, Integration) and c.kind and c.__module__ == mod.__name__:
                classes.append(c)
    return sorted(classes, key=lambda c: (c.order, c.kind))


def from_config(tables, classes):
    by_kind = {c.kind: c for c in classes}
    count = collections.Counter(t.get("type") for t in tables)
    seen, out = collections.Counter(), []
    for t in tables:
        kind = t.get("type")
        seen[kind] += 1
        id = str(t.get("id") or (kind if count[kind] == 1 else "%s-%d" % (kind, seen[kind])))
        if kind not in by_kind:
            log("integration %s skipped: unknown type %r (types: %s)" % (id, kind, ", ".join(sorted(by_kind))))
        elif t.get("enabled", True) is not False:
            try:
                out.append(by_kind[kind].from_config(t, id))
            except ValueError as e:
                log("integration %s skipped: %s" % (id, e))
    order = {c: i for i, c in enumerate(classes)}
    return sorted(out, key=lambda s: order[type(s)])   # stable: same-type instances keep the file order


def load(env=os.environ):
    """Instances of every configured integration, in poll order."""
    classes = integration_classes()
    tables = config.integrations()
    if tables is not None:
        out = from_config(tables, classes)
    else:
        out = [inst for c in classes for inst in c.from_env(env)]
    ids = collections.Counter(s.id for s in out)
    dup = [i for i, n in ids.items() if n > 1]
    if dup:
        raise SystemExit("duplicate integration id %s: give each one its own id" % ", ".join(dup))
    return out
