"""Sonarr / Radarr: the download queue (every 15 s) and the next 14 days of releases (every 10 min), with posters."""
import time
import urllib.request

from ..core import Integration, get_json, log
from .jellyfin import iso_ts

UPCOMING_EVERY = 600


class Arr(Integration):
    """Shared by Sonarr and Radarr (same API v3); the subclasses set the flavour."""
    roles = ("media_manager",)
    required = ("url", "api_key")
    secrets = ("api_key",)
    every = 15
    order = 30
    poster_id = r"\d{1,9}"

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.app = self.kind
        self.url = cfg["url"].rstrip("/")
        self.down_alert = ("arr-" + self.id, "%s unreachable" % self.title, 300)
        self.upcoming, self.upcoming_ts = None, 0.0

    def get(self, path):
        return get_json(self.url + path, {"X-Api-Key": self.cfg["api_key"]})

    def failed(self):
        return {"media_manager": {"queue": [], "upcoming": self.upcoming}}

    def poll(self):
        inc = "includeSeries=true&includeEpisode=true" if self.app == "sonarr" else "includeMovie=true"
        recs = self.get("/api/v3/queue?pageSize=100&" + inc).get("records", [])
        items = []
        for r in recs:
            media = r.get("series") or r.get("movie") or {}
            mid = r.get("seriesId") if self.app == "sonarr" else r.get("movieId")
            ep = r.get("episode") or {}
            size, left = r.get("size") or 0, r.get("sizeleft") or 0
            items.append({
                "app": self.app, "media_id": mid, "title": media.get("title") or r.get("title", ""), "year": media.get("year"),
                "episode": ("S%02dE%02d" % (ep["seasonNumber"], ep["episodeNumber"]) + (" · " + ep["title"] if ep.get("title") else ""))
                if ep.get("seasonNumber") is not None and ep.get("episodeNumber") is not None else "",
                "release": r.get("title", ""), "status": r.get("status", ""), "state": r.get("trackedDownloadState", ""),
                "client": r.get("downloadClient", ""), "size": size, "progress": (1 - left / size) if size else 0,
                "timeleft": r.get("timeleft"),
                "poster": "/api/poster/%s/%s" % (self.id, mid) if mid else None,
                "warnings": [m for x in r.get("statusMessages") or [] for m in x.get("messages") or []][:2],
            })
        if time.time() - self.upcoming_ts >= UPCOMING_EVERY:
            self.upcoming_ts = time.time()
            try:
                self.upcoming = self._upcoming()
            except Exception as e:
                log("%s calendar failed: %s" % (self.app, e))
        return {"media_manager": {"queue": items, "upcoming": self.upcoming}}

    def _upcoming(self):
        """Next 14 days: Sonarr episodes not downloaded yet, Radarr movies whose release falls in the window."""
        now = time.time()
        start, end = time.strftime("%Y-%m-%d", time.gmtime(now - 86400)), time.strftime("%Y-%m-%d", time.gmtime(now + 14 * 86400))
        out = []
        if self.app == "sonarr":
            groups = {}
            for e in self.get("/api/v3/calendar?start=%s&end=%s&unmonitored=false&includeSeries=true" % (start, end)):
                t = iso_ts(e.get("airDateUtc") or "")
                if e.get("hasFile") or t < now - 6 * 3600:
                    continue
                key = (e.get("seriesId"), time.strftime("%Y-%m-%d", time.localtime(t)))
                g = groups.get(key)
                if g is None:
                    g = groups[key] = {"app": "sonarr", "kind": "episode", "title": (e.get("series") or {}).get("title") or "", "when": t, "eps": [],
                                       "poster": "/api/poster/%s/%d" % (self.id, e["seriesId"]) if isinstance(e.get("seriesId"), int) else None}
                    out.append(g)
                g["eps"].append((e.get("seasonNumber"), e.get("episodeNumber"), e.get("title") or ""))
            for g in groups.values():
                eps = sorted(g.pop("eps"), key=lambda x: (x[0] or 0, x[1] or 0))
                g["sub"] = ("S%02dE%02d · %s" % eps[0]) if len(eps) == 1 else "S%02dE%02d–E%02d" % (eps[0][0] or 0, eps[0][1] or 0, eps[-1][1] or 0)
        else:
            for m in self.get("/api/v3/calendar?start=%s&end=%s&unmonitored=false" % (start, end)):
                if m.get("hasFile"):
                    continue
                dates = [(iso_ts(m.get(k) or ""), lbl) for k, lbl in (("digitalRelease", "digital release"),
                                                                      ("physicalRelease", "Blu-ray release"), ("inCinemas", "in cinemas"))]
                dates = [d for d in dates if now - 86400 <= d[0] <= now + 14 * 86400]
                if not dates:
                    continue
                t, lbl = min(dates)
                out.append({"app": "radarr", "kind": "movie", "title": m.get("title") or "", "year": m.get("year"), "when": t, "sub": lbl,
                            "poster": "/api/poster/%s/%d" % (self.id, m["id"]) if isinstance(m.get("id"), int) else None})
        return out

    def poster_request(self, mid):
        return urllib.request.Request("%s/MediaCover/%d/poster-250.jpg" % (self.url, int(mid)), headers={"X-Api-Key": self.cfg["api_key"]})


class Sonarr(Arr):
    kind = "sonarr"
    title = "Sonarr"
    env = {"url": "SONARR_URL", "api_key": "SONARR_API_KEY"}


class Radarr(Arr):
    kind = "radarr"
    order = 31
    title = "Radarr"
    env = {"url": "RADARR_URL", "api_key": "RADARR_API_KEY"}
