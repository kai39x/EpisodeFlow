"""A folder's TV choice must never change another folder with the same name."""
import json
import os

import episodeflow as ef
import episodeflow_gui as gui
import tvmaze


POSTER = "https://static.tvmaze.com/uploads/images/medium_portrait/504/1262352.jpg"


def example():
    return {"name": "Dark", "status": "Running", "image": {"medium": POSTER}, "_embedded": {"episodes": [
        {"season": 1, "number": 1, "name": "Pilot: Part II", "airstamp": "2020-01-01T12:00:00+00:00"},
        {"season": 1, "number": 2, "name": "Later", "airstamp": "2020-02-01T12:00:00+00:00"},
        {"season": 1, "number": 3, "name": "Future", "airstamp": "2099-02-01T12:00:00+00:00"}]}}


def test_switch_and_undo(tmp_path, monkeypatch):
    tv = tmp_path / "Series" / "Dark"
    anime = tmp_path / "Anime" / "Dark"
    tv.mkdir(parents=True)
    anime.mkdir(parents=True)
    monkeypatch.setattr(ef, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(ef, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ef, "HISTORY_FILE", str(tmp_path / "history.json"))
    monkeypatch.setattr(ef, "TEMPLATE", ef.DEFAULT_TEMPLATE)
    monkeypatch.setattr(ef, "ORGANIZE", False)
    name = "Dark.S01E01"
    for ext in (".mkv", ".ar.srt"):
        (tv / (name + ext)).touch()
    calls = []
    def fetch(path):
        calls.append(path)
        if path.startswith("/search/"):
            return [{"show": {"id": n, "name": "Dark", "premiered": year}} for n, year in
                    [(18, "2017-12-01"), (20, "2020-10-10")]]
        return example()
    monkeypatch.setattr(tvmaze, "fetch", fetch)
    state = gui.State()
    monkeypatch.setattr(gui, "STATE", state)
    show = gui.Show(0, str(tv))
    state.shows = [show]
    base = {"id": 0, "folder": str(tv)}
    matches = gui.act("/api/tv_search", {**base, "query": "Dark"})["choices"]
    assert [m["year"] for m in matches] == ["2017", "2020"]
    assert ef.folder_provider(str(tv))["source"] == "anime"
    view = gui.act("/api/provider", {**base, "source": "tv", "tv_id": 18, "name": "Dark", "titles": True})["show"]
    assert view["cover"] == POSTER
    # The icon flow downloads the same poster picked for the preview.
    monkeypatch.setattr(gui, "download_cover", lambda url: (url.encode("ascii"), "image/jpeg"))
    handler = object.__new__(gui.Handler)
    handler.path = "/api/cover?id=0"
    handler.headers = {"X-Token": gui.TOKEN}
    responses = []
    handler._send = lambda *response: responses.append(response)
    handler.do_GET()
    assert responses == [(200, POSTER.encode("ascii"), "image/jpeg")]
    assert view["anilist"] is None and view["provider"]["id"] == 18
    assert ef.folder_provider(str(anime))["source"] == "anime"
    assert ef.folder_provider(str(tv / "Season 01"))["id"] == 18
    assert view["seasons"][0]["missing"] == view["seasons"][0]["new"] == [2]
    target = "Dark - S01E01 - Pilot Part II"
    assert view["rows"][0]["target"] == target + ".mkv"
    assert gui.act("/api/apply", base)["renamed"] == 2
    assert sorted(os.listdir(tv)) == [target + ".ar.srt", target + ".mkv"]
    assert not ef.plan_pairs(ef.analyze(str(tv), online=False))
    assert gui.act("/api/undo", base)["restored"] == 2
    assert calls == ["/search/shows?q=Dark", "/shows/18?embed=episodes"]
    monkeypatch.setattr(ef.AniListLookup, "_load", lambda self: setattr(self, "_done", True))
    assert gui.act("/api/provider", {**base, "source": "anime"})["show"]["provider"] == {"source": "anime"}
    assert not ef.plan_pairs(ef.analyze(str(anime), online=False))


def test_stale_cache_and_unknown_airtime(tmp_path, monkeypatch):
    monkeypatch.setattr(tvmaze, "fetch", lambda _: example())
    saved = tvmaze.catalogue(11, tmp_path)
    os.utime(tmp_path / "tvmaze" / "11.json", (0, 0))
    def offline(_):
        raise OSError("offline")
    monkeypatch.setattr(tvmaze, "fetch", offline)
    assert tvmaze.catalogue(11, tmp_path) == saved
    assert tvmaze.catalogue(12, tmp_path) is None
    saved["episodes"][1]["airstamp"] = None
    result = tvmaze.season_view(saved, 1, [1])
    assert result["missing"] == [] and result["next"]["episode"] == 3



def test_refresh_legacy_catalogue_for_poster(tmp_path, monkeypatch):
    legacy = tmp_path / "tvmaze" / "11.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"name": "Dark", "status": "Running", "episodes": []}), encoding="utf-8")
    monkeypatch.setattr(tvmaze, "fetch", lambda _: example())
    assert tvmaze.catalogue(11, tmp_path)["poster"] == POSTER
    assert tvmaze.catalogue(11, tmp_path, online=False)["poster"] == POSTER
    assert tvmaze.poster_url(None) is None
