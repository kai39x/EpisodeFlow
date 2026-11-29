"""TVmaze public API. Show choices are explicit; cached data is licensed CC BY-SA."""
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit


def fetch(path):
    request = urllib.request.Request("https://api.tvmaze.com" + path,
                                     headers={"User-Agent": "EpisodeFlow (github.com/kai39x/EpisodeFlow)"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt:
                raise
            time.sleep(2)


def search(query):
    matches = []
    for row in fetch("/search/shows?" + urlencode({"q": query}))[:10]:
        show = row["show"]
        channel = show.get("network") or show.get("webChannel") or {}
        matches.append({"id": show["id"], "name": show["name"], "year": (show.get("premiered") or "")[:4],
                        "channel": channel.get("name", ""), "image": poster_url(show.get("image"))})
    return matches


def poster_url(image):
    """Accept only image links from TVmaze's HTTPS CDN."""
    url = (image or {}).get("medium")
    if isinstance(url, str):
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.netloc == "static.tvmaze.com":
            return url
    return None


def catalogue(show_id, directory, online=True):
    """Return a show and its numbered regular episodes, with stale fallback when offline."""
    path = Path(directory, "tvmaze", f"{int(show_id)}.json")
    saved = None
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        # Old caches have episode data only. Refresh once to discover the poster.
        if not online or ("poster" in saved and time.time() - path.stat().st_mtime < 3600):
            return saved
    except (OSError, ValueError):
        pass
    if not online:
        return saved
    try:
        show = fetch(f"/shows/{int(show_id)}?embed=episodes")
        data = {"name": show["name"], "status": show.get("status"),
                "poster": poster_url(show.get("image")), "episodes": [
            {k: e.get(k) for k in ("season", "number", "name", "airstamp")}
            for e in show["_embedded"]["episodes"] if e.get("number") and e.get("season")]}
    except (OSError, ValueError, KeyError):
        return saved
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            tmp = stream.name
            json.dump(data, stream, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)
    return data


def season_view(data, season, have):
    episodes = [e for e in data["episodes"] if e["season"] == season]
    if not episodes:
        return None
    aired, upcoming = set(), []
    now = time.time()
    for e in episodes:
        if not e["airstamp"]:
            continue
        at = datetime.fromisoformat(e["airstamp"].replace("Z", "+00:00")).timestamp()
        if at <= now:
            aired.add(e["number"])
        else:
            upcoming.append((at, e["number"]))
    missing = sorted(aired.difference(have))
    airing = bool(upcoming) or (data["status"] == "Running" and season == max(e["season"] for e in data["episodes"]))
    nxt = min(upcoming) if upcoming else None
    return {"season": season, "source": "tvmaze", "have": have, "parts": None,
            "total": max(max(have), max(e["number"] for e in episodes)), "aired": max(aired, default=0),
            "released": sorted(aired), "missing": missing, "airing": airing,
            "new": [n for n in missing if airing and n > max(have)],
            "next": {"at": nxt[0], "episode": nxt[1]} if nxt else None}
