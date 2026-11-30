"""Jellyfin: active sessions (what plays, where, how) and recently added movies / episodes, with posters."""
import calendar
import re
import time
import urllib.request

from ..core import Integration, get_json, log, scope_of

RECENT_EVERY = 600   # recently added: every 10 min


def iso_ts(v):
    """'2026-11-27T15:23:05.6606837Z' -> epoch seconds (fractions dropped)."""
    try:
        return calendar.timegm(time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0


def _ratio(pos, total):
    try:
        return max(0.0, min(1.0, float(pos) / float(total))) if total else 0.0
    except (TypeError, ValueError):
        return 0.0


def _poster_id(i):
    return "/api/poster/jellyfin/%s" % i if i and re.fullmatch(r"[0-9a-f]{32}", i) else None


class Jellyfin(Integration):
    kind = "jellyfin"
    title = "Jellyfin"
    roles = ("media_server",)
    env = {"url": "JELLYFIN_URL", "api_key": "JELLYFIN_API_KEY"}
    required = ("url", "api_key")
    secrets = ("api_key",)
    order = 10
    down_alert = ("jellyfin", "Jellyfin unreachable", 120)
    poster_id = r"[0-9a-f]{32}"

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.info_ts = 0.0
        self.recent, self.recent_ts = None, 0.0

    def get(self, path, timeout=10):
        return get_json(self.url + path, {"Authorization": 'MediaBrowser Token="%s"' % self.cfg["api_key"]}, timeout)

    def failed(self):
        return {"media_server": {"streams": [], "recent": self.recent}}

    def poll(self):
        if time.time() - self.info_ts > 60:
            try:
                info = get_json(self.url + "/System/Info/Public", timeout=5)
                self.info = {"name": info.get("ServerName", ""), "version": info.get("Version", "")}
                self.info_ts = time.time()
            except Exception as e:
                log("jellyfin info failed:", e)
        if time.time() - self.recent_ts >= RECENT_EVERY:
            self.recent_ts = time.time()
            try:
                self.recent = self._recent()
            except Exception as e:
                log("jellyfin recently added failed:", e)
        sessions = self.get("/Sessions", timeout=5)
        return {"media_server": {"streams": [self._stream(s) for s in sessions if s.get("NowPlayingItem")], "recent": self.recent}}

    def _stream(self, s):
        item = s["NowPlayingItem"]
        ps = s.get("PlayState") or {}
        ti = s.get("TranscodingInfo") or {}
        remote = (s.get("RemoteEndPoint") or "").strip()
        if remote.startswith("::ffff:"):
            remote = remote[7:]
        title = item.get("Name", "?")
        if item.get("SeriesName"):
            se = "S%02dE%02d" % (item.get("ParentIndexNumber") or 0, item.get("IndexNumber") or 0)
            title = "%s - %s - %s" % (item["SeriesName"], se, title)
        elif item.get("ProductionYear"):
            title = "%s (%s)" % (title, item["ProductionYear"])
        video = next((m for m in item.get("MediaStreams", []) if m.get("Type") == "Video"), {})
        src_bitrate = item.get("Bitrate") or sum(
            (m.get("BitRate") or 0) for m in item.get("MediaStreams", []) if m.get("Type") in ("Video", "Audio"))
        play_method = ps.get("PlayMethod") or ("Transcode" if ti else "DirectPlay")
        if ti and not ti.get("IsVideoDirect", True):
            res = "%sp" % ti.get("Height") if ti.get("Height") else ""
            vcodec = ti.get("VideoCodec") or video.get("Codec", "")
        else:
            res = "%sp" % video.get("Height") if video.get("Height") else ""
            vcodec = video.get("Codec", "")
        img = item.get("SeriesId") if item.get("SeriesId") and item.get("SeriesPrimaryImageTag") else item.get("Id")
        return {
            "session": s.get("Id", "")[:12], "user": s.get("UserName", ""), "client": s.get("Client", ""),
            "device": s.get("DeviceName", ""), "title": title, "media_type": item.get("Type", ""),
            "play_method": play_method, "video_codec": vcodec or "", "resolution": res,
            "remote_ip": remote, "scope": scope_of(remote) if remote else "unknown",
            "bitrate": ti.get("Bitrate") or src_bitrate or 0,
            "progress": _ratio(ps.get("PositionTicks"), item.get("RunTimeTicks")),
            "paused": 1 if ps.get("IsPaused") else 0,
            "poster": _poster_id(img),
            "measured": None,   # filled from a flow meter (netflow) when there is one
        }

    def _recent(self):
        """Newest movies/episodes; episodes of the same series are grouped into one entry."""
        items = self.get("/Items?SortBy=DateCreated&SortOrder=Descending&IncludeItemTypes=Movie,Episode&Recursive=true"
                         "&Limit=120&Fields=DateCreated,ProductionYear").get("Items") or []
        out, by_series = [], {}
        for it in items:
            added = iso_ts(it.get("DateCreated") or "")
            if it.get("Type") == "Episode" and it.get("SeriesId"):
                g = by_series.get(it["SeriesId"])
                if g is None:
                    pid = it["SeriesId"] if it.get("SeriesPrimaryImageTag") else None
                    g = by_series[it["SeriesId"]] = {"app": "jellyfin", "kind": "series", "title": it.get("SeriesName") or "",
                                                    "added": added, "eps": [], "poster": _poster_id(pid)}
                    out.append(g)
                g["eps"].append((it.get("ParentIndexNumber"), it.get("IndexNumber"), it.get("Name") or ""))
            elif it.get("Type") == "Movie":
                iid = it.get("Id") or ""
                out.append({"app": "jellyfin", "kind": "movie", "title": it.get("Name") or "", "year": it.get("ProductionYear"),
                            "added": added, "poster": _poster_id(iid) if (it.get("ImageTags") or {}).get("Primary") else None})
        for g in by_series.values():
            eps = g.pop("eps")
            if len(eps) == 1 and eps[0][0] is not None and eps[0][1] is not None:
                g["sub"] = "S%02dE%02d · %s" % eps[0]
            else:
                seasons = sorted({e[0] for e in eps if e[0] is not None})
                g["sub"] = "%d new episodes%s" % (len(eps), " · season %s" % ", ".join(map(str, seasons)) if seasons else "")
        return out[:14]

    def poster_request(self, mid):
        return urllib.request.Request("%s/Items/%s/Images/Primary?maxHeight=300&quality=85" % (self.url, mid),
                                      headers={"Authorization": 'MediaBrowser Token="%s"' % self.cfg["api_key"]})
