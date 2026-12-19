"""Saved season qualities hold only for the options, seasons and engine they were read with (#277).

Every test goes through the app's own entry points (the hourly pass, the sync's listing, the page's routes) against a
fake Engine and Sonarr.
"""

import asyncio
import importlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.engine import EngineConfig, FakeEngine, TrackList
from downstream.downloader.core.remote_protocol import APIErrorCode

TVDB = 7
SERIE = {"id": 8, "tvdbId": TVDB, "title": "Show"}
EPISODES = {1: 101, 2: 201}  # Sonarr's season: the id of its one episode
PROXY = "http://viewer:hunter2@proxy.example:8080"

# One service; a season with a page of its own on another; two sources that each have both seasons.
SINGLE = {"service": "STAN", "title": "stan-show"}
PAGED = {**SINGLE, "season_pages": {2: {"url": "nf-show", "service": "NF", "season": 2}}}
MULTI = {"sources": [{"service": "STAN", "title": "stan-show"}, {"service": "NF", "title": "nf-show"}]}


class Install:
    """A DownStream with one series, its services' listings and tracks in the test's hands."""

    def __init__(self, folder, monkeypatch, show):
        monkeypatch.setenv("DOWNSTREAM_DATA", str(folder))
        import downstream.web.sync
        import downstream.web.web

        importlib.reload(downstream.web.sync)
        self.web = web = importlib.reload(downstream.web.web)
        self.sync = sync = web.sonarr_sync
        self.folder = folder
        self.now = datetime.now(timezone.utc)
        self.height = 1080
        self.asked: list[str] = []  # "STAN S01E01", one for each season asked for its tracks
        self.down: set[str] = set()  # the same, or a service: its tracks or its listing fail
        self.after_answer = None  # run once, between a service's answer and its use
        self.fake = FakeEngine(services=[{"tag": tag, "cli_params": []} for tag in ("STAN", "NF")])
        self.fake.on_call("catalogue.list_tracks", self._tracks)
        self.fake.on_call("catalogue.list_titles", self._titles)
        sync.set_engine(self.fake)
        self.listed = {"STAN": [1, 2], "NF": [1, 2]}
        episodes = [
            {"id": i, "seasonNumber": s, "episodeNumber": 1, "title": f"Episode {s}"} for s, i in EPISODES.items()
        ]
        monkeypatch.setattr(sync, "sonarr_get", lambda path, **q: episodes if path == "episode" else {})
        monkeypatch.setattr(sync, "sonarr_series", lambda ids=None: {TVDB: dict(SERIE)})
        monkeypatch.setattr(web, "seasons_elsewhere", lambda *a: {})
        monkeypatch.setattr(web, "tmdb_key", lambda: "")
        monkeypatch.setattr(web.time, "sleep", lambda s: None)
        real = sync.list_tracks

        def list_tracks(*args, **kwargs):
            answer = real(*args, **kwargs)
            if then := self.after_answer:
                self.after_answer = None
                then()
            return answer

        monkeypatch.setattr(sync, "list_tracks", list_tracks)
        self.save(lambda config: config["series"].update({TVDB: json.loads(json.dumps(show))}))

    def _tracks(self, service, title_id, *, wanted=None, **_):
        asked = f"{service} {wanted[0]}"
        self.asked.append(asked)
        if {service, asked} & self.down:
            raise EngineError(APIErrorCode.SERVICE_ERROR, "timed out")
        video = {"height": self.height, "codec": "HEVC", "range": "SDR", "bitrate": 5_000_000}
        return TrackList(raw={"episodes": [{"video": [video], "audio": [{"codec_display": "AAC", "channels": "2.0"}]}]})

    def _titles(self, service, title_id, **_):
        from downstream.downloader.core.engine import TitlesResult

        if f"{service} listing" in self.down:
            raise EngineError(APIErrorCode.SERVICE_ERROR, "timed out")
        return TitlesResult(
            titles=[{"type": "episode", "season": s, "number": 1, "name": f"Episode {s}"} for s in self.listed[service]]
        )

    def save(self, change):
        config = self.web.read_config()
        change(config)
        self.web.write_config(config)

    def options(self, where, values):
        """Set these options, and no other, at this level: what saving that settings page does."""

        def change(config):
            show = config["series"][TVDB]
            if where == "series":
                show["options"] = values
            elif where == "defaults":
                config["defaults"] = values
            elif where == "service defaults":
                config["service_defaults"] = {"STAN": {"options": values}}
            elif where == "service's own defaults":
                config["service_defaults"] = {"STAN": {"service_options": values}}
            elif where == "series' own for the service":
                (show["sources"][0] if "sources" in show else show)["service_options"] = values

        if where == "downstream.yaml":
            self.fake.system.config_data = EngineConfig(dl=values)
        else:
            self.save(change)

    def hourly_pass(self, hours=0):
        """The seasons this hour's pass asked for their tracks."""
        self.asked.clear()
        self.web.refresh_service_lists(self.now + timedelta(hours=hours))
        return sorted(self.asked)

    def sync_lists(self, source=None):
        """The listing the sync asks for before a download, of the series or of one of its sources."""
        show = source or self.web.read_config()["series"][TVDB]
        self.web.title_matches(show, {"seriesId": SERIE["id"], "series": SERIE})

    def row(self):
        return self.web._read_service_list_entry(TVDB)

    def seasons(self):
        """Each season's saved height, as the page reads it. The listing itself must be there."""
        listing = self.get()
        assert listing["available"], "the listing was dropped too"
        return {s: q["video"].split("p ")[0] for s, q in (listing.get("qualities") or {}).items()}

    def get(self):
        return self._call(self.web.service_list, match_info={"tvdb": str(TVDB)})

    def page_show(self):
        """The series as the browser holds it: proxy credentials masked."""
        return {**SINGLE, **self.web.public_config(self.web.read_config())["series"][TVDB]}

    def ask_page(self, **body):
        """What the series page shows after it asks for qualities."""
        self.asked.clear()
        asked = {"tvdbId": TVDB, "seriesId": 8, "title": "Show", "show": self.page_show(), **body}
        return self._call(self.web.probe_qualities, asked)

    def check_episodes(self):
        """The page's Check Episodes button."""
        asked = {"tvdbId": TVDB, "seriesId": 8, "title": "Show", "show": self.page_show()}
        return self._call(self.web.probe, asked)

    def _call(self, handler, body=None, match_info=None):
        class Request:
            async def json(self):
                return body

        Request.match_info = match_info or {}
        return json.loads(asyncio.run(handler(Request())).text)


@pytest.fixture
def install(tmp_path, monkeypatch):
    def make(show, name="data"):
        folder = tmp_path / name
        folder.mkdir()
        return Install(folder, monkeypatch, show)

    return make


ONE_OF_EACH = [
    {"--profile": "second"},
    {"--proxy": PROXY},
    {"--proxy": PROXY.replace("hunter2", "hunter3")},
    {"--no-proxy": True},
    {"--cdm-type": "playready"},
    {"--server": "attic"},
    {"--remote": True},
    {},
]


@pytest.mark.parametrize("show", [SINGLE, MULTI], ids=["single", "multi"])
@pytest.mark.parametrize(
    ("where", "changes"),
    [
        ("series", ONE_OF_EACH),
        ("defaults", ONE_OF_EACH),
        ("service defaults", ONE_OF_EACH),
        ("series' own for the service", [{"--region": "au"}, {"--region": "nz"}, {}]),
        ("service's own defaults", [{"--region": "au"}, {"--region": "nz"}, {}]),
        ("downstream.yaml", [{"profile": "second"}, {"proxy": "http://proxy.example:1"}, {"no_proxy": True}, {}]),
    ],
)
def test_a_changed_track_option_drops_the_qualities_not_the_listing(install, show, where, changes):
    app = install(show)
    assert app.hourly_pass()
    heights = {"1": "1080", "2": "1080"}
    assert app.seasons() == heights
    for number, values in enumerate(changes):
        app.options(where, values)
        assert app.seasons() == {}, values
        app.height = (720, 2160)[number % 2]
        app.hourly_pass()
        # A series whose every copy is on a remote server has none to show. The second source is not one of them.
        remote = "--remote" in values and (show is SINGLE or where != "service defaults")
        assert app.seasons() == ({} if remote else {"1": str(app.height), "2": str(app.height)}), values
        assert app.hourly_pass(1) == [], values  # asked once, then kept for the week as before


@pytest.mark.parametrize("show", [SINGLE, MULTI], ids=["single", "multi"])
def test_an_unrelated_option_or_another_order_keeps_the_qualities(install, show):
    app = install(show)
    app.options("series", {"--profile": "second", "--proxy": PROXY})
    app.hourly_pass()
    heights = {"1": "1080", "2": "1080"}
    app.options("series", {"--proxy": PROXY, "--profile": "second", "--a-lang": "en", "--workers": "4"})
    assert app.seasons() == heights
    app.options("defaults", {"--no-subs": True, "--proxy": ""})
    app.options("downstream.yaml", {"workers": 2, "no_proxy": False})
    assert app.seasons() == heights
    assert app.hourly_pass(1) == []


def test_only_the_seasons_a_change_touches_lose_their_quality(install):
    app = install(PAGED)
    assert app.hourly_pass() == ["NF S02E01", "STAN S01E01"]
    app.save(lambda config: config["service_defaults"].update({"NF": {"options": {"--profile": "second"}}}))
    assert app.seasons() == {"1": "1080"}
    assert app.hourly_pass(1) == ["NF S02E01", "STAN S01E01"]
    assert app.seasons() == {"1": "1080", "2": "1080"}


def test_a_service_moved_to_a_worker_drops_its_qualities_without_asking_the_worker(install, monkeypatch):
    app = install(SINGLE)
    app.hourly_pass()
    monkeypatch.setattr(app.web.JobCoordinator, "resolve_engine", lambda *a, **k: pytest.fail("asked the worker"))
    app.save(lambda config: config["service_defaults"].update({"STAN": {"worker": "box"}}))
    assert app.seasons() == {}


def test_a_refused_option_value_stops_neither_the_page_nor_the_pass(install):
    app = install(SINGLE)
    app.hourly_pass()
    app.options("series", {"--proxy": {"clear": True}})  # only by hand: a download refuses it
    assert app.seasons() == {}
    assert app.hourly_pass(1) == []
    app.options("series", {})  # nothing was saved meanwhile: the qualities hold again
    assert app.seasons() == {"1": "1080", "2": "1080"}


def test_a_downloader_that_gives_no_settings_stops_neither_the_page_nor_the_pass(install, monkeypatch):
    app = install(SINGLE)
    app.hourly_pass()

    def refuse(*_, **__):
        raise EngineError(APIErrorCode.SERVICE_ERROR, "no settings")

    monkeypatch.setattr(app.fake.system, "config", refuse)
    assert app.seasons() == {"1": "1080", "2": "1080"}
    assert app.hourly_pass(1) == []


def test_the_options_of_a_fallback_service_do_not_count(install):
    app = install({**SINGLE, "fallback": {"service": "NF", "title": "nf-show"}})
    app.hourly_pass()
    app.save(lambda config: config["service_defaults"].update({"NF": {"options": {"--profile": "second"}}}))
    assert app.seasons() == {"1": "1080", "2": "1080"}  # they are read from the series' own service only


@pytest.mark.parametrize("show", [SINGLE, MULTI], ids=["single", "multi"])
def test_no_option_value_reaches_the_database_the_browser_or_the_log(install, show, capsys):
    import hashlib

    values = {"--proxy": PROXY, "--profile": "kitchen"}
    service_values = {"--token": "tok-5f1c"}
    rows = []
    for name in ("one", "two"):
        app = install(show, name)
        app.options("series", values)
        app.options("series' own for the service", service_values)
        app.hourly_pass()
        app.ask_page(refresh=True)
        rows.append(app.row())
        files = b"".join(p.read_bytes() for p in app.folder.glob("state.db*"))
        out = capsys.readouterr()
        seen = files.decode("latin-1") + json.dumps([app.get(), app.check_episodes()]) + out.out + out.err
        secrets = [PROXY, "hunter2", "viewer:hunter2", "kitchen", "tok-5f1c"]
        for secret in secrets:
            assert secret not in seen
            for plain in (hashlib.sha256, hashlib.sha1, hashlib.md5):
                assert plain(secret.encode()).hexdigest() not in seen
        key = (app.folder / "quality_stamps.key").read_bytes()
        assert (app.folder / "quality_stamps.key").stat().st_mode & 0o077 == 0
        assert key not in files and key.hex() not in seen
        assert "qualities_stamps" not in app.get()
        assert not {"qualities_stamps", "_seasons"} & app.check_episodes().keys()
    # The same options, another install: another stamp. One worked out from the options alone could be guessed at.
    assert rows[0]["qualities_stamps"].keys() == rows[1]["qualities_stamps"].keys()
    assert not set(rows[0]["qualities_stamps"].values()) & set(rows[1]["qualities_stamps"].values())


def test_a_full_disk_does_not_have_every_quality_asked_each_hour(install, monkeypatch):
    app = install(SINGLE)
    app.options("series", {"--proxy": PROXY})
    real = app.web.write_atomic

    def full(path, *args, **kwargs):
        if path.name == "quality_stamps.key":
            raise OSError("disk full")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(app.web, "write_atomic", full)
    assert app.hourly_pass()
    assert app.seasons() == {"1": "1080", "2": "1080"}
    assert app.hourly_pass(1) == []


@pytest.mark.parametrize("show", [SINGLE, MULTI], ids=["single", "multi"])
def test_a_season_that_leaves_the_listing_loses_its_quality_and_is_asked_again_when_it_returns(install, show):
    app = install(show)
    app.hourly_pass()
    app.listed = {"STAN": [1], "NF": [1]}
    app.sync_lists()
    assert app.seasons() == {"1": "1080"}
    app.listed = {"STAN": [1, 2], "NF": [1, 2]}
    app.height = 2160
    app.sync_lists()
    assert app.seasons() == {"1": "1080"}  # not the old one
    app.ask_page()
    assert {a.split()[1] for a in app.asked} == {"S02E01"}
    assert app.seasons() == {"1": "1080", "2": "2160"}


def test_a_season_that_leaves_its_only_source_loses_its_quality(install):
    app = install(MULTI)
    app.listed = {"STAN": [1, 2], "NF": [1]}
    app.hourly_pass()
    app.listed = {"STAN": [1], "NF": [1]}
    app.sync_lists(dict(MULTI["sources"][1]))  # one source's listing says nothing of the other's
    assert app.seasons() == {"1": "1080", "2": "1080"}
    app.sync_lists(dict(MULTI["sources"][0]))
    assert app.seasons() == {"1": "1080"}


@pytest.mark.parametrize("first", ["hourly_pass", "sync_lists"], ids=["a saved quality", "none yet"])
def test_an_answer_from_before_a_season_left_does_not_bring_it_back(install, first):
    app = install(SINGLE)

    def leaves():
        app.listed = {"STAN": [1], "NF": [1]}
        app.sync_lists()

    getattr(app, first)()
    before = app.seasons()
    app.after_answer = leaves
    app.ask_page(seasons=[2], refresh=True)
    assert app.seasons() == {season: height for season, height in before.items() if season != "2"}


@pytest.mark.parametrize("show", [SINGLE, MULTI], ids=["single", "multi"])
def test_a_failed_listing_clears_nothing(install, show):
    app = install(show)
    app.hourly_pass()
    before = app.row()
    app.down = {"STAN listing", "NF listing"}
    assert app.hourly_pass(24 * 8) == []
    with pytest.raises(EngineError):
        app.sync_lists()
    assert app.row() == before


def test_a_listing_with_a_failed_part_clears_nothing(install):
    app = install(MULTI)
    app.listed = {"STAN": [1], "NF": [1, 2]}
    app.hourly_pass()
    app.down = {"NF listing"}
    app.sync_lists()
    assert app.seasons() == {"1": "1080", "2": "1080"}
    app.hourly_pass(24 * 8)  # a whole pass, with one source missing
    assert app.seasons() == {"1": "1080", "2": "1080"}


def test_a_listing_with_a_failed_season_page_clears_nothing(install):
    app = install(PAGED)
    app.hourly_pass()
    app.down = {"NF listing"}
    app.sync_lists()
    assert app.seasons() == {"1": "1080", "2": "1080"}


# Season 1 is on Stan and season 2 on Netflix, as a page of its own or as the only source that has it.
SPLIT = [(PAGED, {"STAN": [1], "NF": [2]}), (MULTI, {"STAN": [1], "NF": [2]})]


@pytest.mark.parametrize(("show", "listed"), SPLIT, ids=["single", "multi"])
@pytest.mark.parametrize("seen_in", ["its options", "its answer only"])
def test_a_season_now_remote_loses_its_quality_though_every_other_season_fails(
    install, monkeypatch, show, listed, seen_in
):
    app = install(show)
    app.listed = listed
    app.hourly_pass()
    checked = app.row()["qualities_checked"]
    if seen_in == "its options":
        app.save(lambda config: config["service_defaults"].update({"NF": {"options": {"--remote": True}}}))
    else:  # a worker's own downstream.yaml can say so: nothing here shows it before the season is asked
        real = app.sync.download_request
        monkeypatch.setattr(
            app.sync,
            "download_request",
            lambda page, *a, **k: {**real(page, *a, **k), **({"remote": True} if page["service"] == "NF" else {})},
        )
    app.down = {"STAN"}
    week = 24 * 8
    assert app.hourly_pass(week) == ["STAN S01E01"]
    assert app.seasons() == {"1": "1080"}
    assert app.row().get("qualities_checked") in (None, checked)  # the pass is not complete
    assert app.hourly_pass(week + 1) == ["STAN S01E01"]  # so it is asked again the next hour
    app.down, app.height = set(), 2160
    assert app.hourly_pass(week + 2) == ["STAN S01E01"]
    assert app.seasons() == {"1": "2160"}


def test_an_incomplete_first_pass_stays_incomplete(install):
    app = install(PAGED)
    app.save(lambda config: config["service_defaults"].update({"NF": {"options": {"--remote": True}}}))
    app.down = {"STAN"}
    for hour in range(2):
        assert app.hourly_pass(hour) == ["STAN S01E01"]
    assert "qualities_checked" not in app.row()


@pytest.mark.parametrize("show", [SINGLE, MULTI], ids=["single", "multi"])
def test_every_season_remote_is_reported_as_remote_and_clears_the_qualities(install, monkeypatch, show):
    app = install(show)
    app.hourly_pass()
    real = app.sync.download_request
    monkeypatch.setattr(app.sync, "download_request", lambda *a, **k: {**real(*a, **k), "remote": True})
    saved = app.web.read_config()["series"][TVDB]
    found = app.web.probe_series(saved, SERIE["id"], "Show")
    outcomes: dict = {}
    assert app.web.season_qualities(saved, SERIE, found, app.row()["qualities"], outcomes=outcomes) == {}
    assert outcomes == {"1": "remote", "2": "remote"}
    assert app.ask_page(seasons=[1], refresh=True)["qualities"].keys() == {"2"}
    app.hourly_pass(24 * 8)
    assert app.seasons() == {}


@pytest.mark.parametrize("show", [SINGLE, MULTI], ids=["single", "multi"])
@pytest.mark.parametrize("source", ["database", "old JSON file"])
@pytest.mark.parametrize(("options", "asked_again"), [({}, False), ({"--proxy": PROXY}, True)], ids=["plain", "proxy"])
def test_a_row_from_before_the_stamps_loads_and_is_asked_once_more_at_most(install, show, source, options, asked_again):
    app = install(show, "before")
    app.options("series", options)
    app.hourly_pass()
    old = {k: v for k, v in app.row().items() if k != "qualities_stamps"}
    if source == "database":
        app.web._write_service_list_entry(TVDB, old)
    else:
        app = install(show, "after")
        app.options("series", options)
        (app.folder / "service_lists.json").write_text(json.dumps({str(TVDB): old}))
        assert app.row() == old
    assert app.seasons() == ({} if asked_again else {"1": "1080", "2": "1080"})
    assert bool(app.hourly_pass(1)) == asked_again
    assert app.seasons() == {"1": "1080", "2": "1080"}
    assert app.hourly_pass(2) == []


CHANGES_WHILE_ASKED = {
    "the series": lambda app: app.options("series", {"--proxy": PROXY}),
    "the defaults": lambda app: app.options("defaults", {"--profile": "second"}),
    "the service defaults": lambda app: app.options("service defaults", {"--cdm-type": "playready"}),
    "downstream.yaml": lambda app: app.options("downstream.yaml", {"profile": "second"}),
}


@pytest.mark.parametrize("show", [SINGLE, MULTI], ids=["single", "multi"])
@pytest.mark.parametrize("what", CHANGES_WHILE_ASKED)
@pytest.mark.parametrize("asker", ["hourly pass", "page"])
def test_an_answer_that_comes_after_its_options_changed_is_not_saved(install, show, what, asker):
    app = install(show)
    app.after_answer = lambda: CHANGES_WHILE_ASKED[what](app)
    if asker == "page":
        app.sync_lists()
        assert app.ask_page()["qualities"] == {}
    else:
        assert app.hourly_pass()
    assert app.seasons() == {}
    app.height = 2160
    assert app.hourly_pass(1)  # not complete: asked with the new options the next hour
    assert app.seasons() == {"1": "2160", "2": "2160"}


def test_a_late_answer_leaves_the_newer_one_alone(install):
    app = install(SINGLE)
    app.hourly_pass()

    def newer():
        app.options("series", {"--proxy": PROXY})
        app.height = 2160
        app.hourly_pass(1)

    app.after_answer = newer
    app.ask_page(refresh=True)
    assert app.seasons() == {"1": "2160", "2": "2160"}
    assert app.hourly_pass(2) == []


def test_a_page_loaded_before_a_change_saves_nothing_over_the_new_qualities(install):
    app = install(SINGLE)
    old = app.page_show()
    app.options("series", {"--proxy": PROXY})
    app.hourly_pass()
    app.height = 2160
    assert app.ask_page(show=old, refresh=True)["qualities"].keys() == {"1", "2"}
    assert app.asked and app.seasons() == {"1": "1080", "2": "1080"}


def test_one_season_refreshed_after_a_change_leaves_the_others_due(install):
    app = install(SINGLE)
    app.hourly_pass()
    app.options("series", {"--proxy": PROXY})
    app.height = 2160
    assert app.ask_page(seasons=[1], refresh=True)["qualities"].keys() == {"1"}
    assert app.asked == ["STAN S01E01"]
    assert app.seasons() == {"1": "2160"}
    assert app.hourly_pass(1) == ["STAN S01E01", "STAN S02E01"]
    assert app.seasons() == {"1": "2160", "2": "2160"}
    assert app.ask_page(seasons=[2], refresh=True)["qualities"].keys() == {"1", "2"}
    assert app.asked == ["STAN S02E01"]
    assert app.hourly_pass(2) == []


def test_the_page_asks_for_every_missing_season_once(install):
    app = install(SINGLE)
    app.hourly_pass()
    app.options("series", {"--proxy": PROXY})
    assert "qualities" not in app.check_episodes() or app.check_episodes()["qualities"] == {}
    app.ask_page()
    assert app.asked == ["STAN S01E01", "STAN S02E01"]
    assert app.hourly_pass(1) == []  # every season answered: as good as a pass
