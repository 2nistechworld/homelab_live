"""Plex Media Server: active sessions (Plex reports each one's bandwidth and LAN / WAN) and recently added, with posters."""
import time
import urllib.parse
import urllib.request

from ..core import Integration, get_json, log, scope_of

RECENT_EVERY = 600


class Plex(Integration):
    kind = "plex"
    title = "Plex"
    roles = ("media_server",)
    env = {"url": "PLEX_URL", "token": "PLEX_TOKEN"}
    required = ("url", "token")
    secrets = ("token",)
    order = 11
    down_alert = ("plex", "Plex unreachable", 120)
    poster_id = r"\d{1,9}"

    def __init__(self, cfg, id=None):
        super().__init__(cfg, id)
        self.url = cfg["url"].rstrip("/")
        self.hdrs = {"X-Plex-Token": cfg["token"], "Accept": "application/json"}
        self.recent, self.recent_ts = None, 0.0

    def get(self, path, timeout=5):
        return get_json(self.url + path, self.hdrs, timeout).get("MediaContainer") or {}

    def failed(self):
        return {"media_server": {"streams": [], "recent": self.recent}}

    def poll(self):
        items = self.get("/status/sessions").get("Metadata") or []
        if not self.info:
            mc = self.get("/")
            self.info = {"name": mc.get("friendlyName", "Plex"), "version": mc.get("version", "")}
        if time.time() - self.recent_ts >= RECENT_EVERY:
            self.recent_ts = time.time()
            try:
                self.recent = self._recent()
            except Exception as e:
                log("plex recently added failed:", e)
        return {"media_server": {"streams": [self._stream(m) for m in items], "recent": self.recent}}

    def _stream(self, m):
        player = m.get("Player") or {}
        sess = m.get("Session") or {}
        ts = m.get("TranscodeSession") or {}
        medias = m.get("Media") or [{}]
        media = next((x for x in medias if x.get("selected")), medias[0])
        title = m.get("title", "?")
        if m.get("type") == "episode":
            title = "%s - S%02dE%02d - %s" % (m.get("grandparentTitle", ""), m.get("parentIndex") or 0, m.get("index") or 0, title)
        elif m.get("type") == "track":
            title = "%s - %s" % (m.get("grandparentTitle", ""), title)
        elif m.get("year"):
            title = "%s (%s)" % (title, m["year"])
        decisions = (ts.get("videoDecision"), ts.get("audioDecision"))
        method = "DirectPlay" if not ts else "Transcode" if "transcode" in decisions else "DirectStream"
        res = str(media.get("videoResolution") or "")
        res = {"4k": "2160p", "sd": "480p"}.get(res.lower(), res + "p" if res.isdigit() else res)
        vcodec = media.get("videoCodec") or ""
        if ts.get("videoDecision") == "transcode":
            vcodec = ts.get("videoCodec") or vcodec
            if ts.get("height"):
                res = "%sp" % ts["height"]
        remote = player.get("address") or ""
        if remote.startswith("::ffff:"):
            remote = remote[7:]
        scope = sess.get("location") or (scope_of(remote) if remote else "unknown")
        if scope not in ("lan", "wan"):
            scope = "lan" if player.get("local") else "wan"
        kbps = sess.get("bandwidth") or media.get("bitrate") or 0
        dur = m.get("duration") or 0
        key = str(m.get("grandparentRatingKey") if m.get("type") in ("episode", "track") and m.get("grandparentRatingKey")
                  else m.get("ratingKey") or "")
        return {
            "session": str(sess.get("id") or m.get("sessionKey", ""))[:12], "user": (m.get("User") or {}).get("title", ""),
            "client": player.get("product", ""), "device": player.get("title") or player.get("device", ""),
            "title": title, "media_type": (m.get("type") or "").capitalize(), "play_method": method,
            "video_codec": vcodec, "resolution": res, "remote_ip": remote, "scope": scope,
            "bitrate": int(kbps) * 1000,
            "progress": max(0.0, min(1.0, (m.get("viewOffset") or 0) / dur)) if dur else 0.0,
            "paused": 1 if player.get("state") == "paused" else 0,
            "measured": 0.0,
            "poster": "/api/poster/plex/%s" % key if key.isdigit() else None,
        }

    def _recent(self):
        items = self.get("/library/recentlyAdded?X-Plex-Container-Start=0&X-Plex-Container-Size=30", timeout=10).get("Metadata") or []
        out, seen = [], {}
        for it in items:
            t = it.get("type")
            if t == "movie":
                out.append({"app": "plex", "kind": "movie", "title": it.get("title") or "", "year": it.get("year"), "added": it.get("addedAt") or 0,
                            "poster": "/api/poster/plex/%s" % it["ratingKey"] if str(it.get("ratingKey", "")).isdigit() else None})
            elif t in ("season", "episode"):
                show = str(it.get("parentRatingKey") if t == "season" else it.get("grandparentRatingKey") or "")
                title = it.get("parentTitle") if t == "season" else it.get("grandparentTitle")
                g = seen.get(show)
                if g is None:
                    g = seen[show] = {"app": "plex", "kind": "series", "title": title or "", "added": it.get("addedAt") or 0, "parts": [],
                                      "poster": "/api/poster/plex/%s" % show if show.isdigit() else None}
                    out.append(g)
                g["parts"].append(it.get("title") or "")
        for g in seen.values():
            g["sub"] = ", ".join(g.pop("parts")[:3])
        return out[:14]

    def poster_request(self, mid):
        return urllib.request.Request("%s/photo/:/transcode?width=200&height=300&minSize=1&upscale=1&url=%s" % (
            self.url, urllib.parse.quote("/library/metadata/%s/thumb" % mid, safe="")), headers={"X-Plex-Token": self.cfg["token"]})
