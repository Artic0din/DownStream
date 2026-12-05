"""The beta UI's config round trip and size budget (#447), xfail(strict=True) until the issue that delivers each."""
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page, expect

import unshacklarr
from beta_harness import configured, wait_until

STATIC = Path(unshacklarr.__file__).parent / "static"
OWN_CODE = {".html", ".css", ".js", ".json"}  # as #447 counts; the catalogs it deletes count until then
MAX_LINES = 1_800
MAX_FIRST_LOAD = 100 * 1024
DROPPED_BY_THE_SERVER = {("settings", "unshackle_temp_dir")}  # check_settings drops it on every save (web.py)


def rich(data: Path) -> dict:
    """A config.yaml with a key in every unit the UI saves, the secrets the browser never gets among them."""
    config = configured(data)
    config["settings"].update({
        "sonarr_public_url": "https://sonarr.example.com", "tmdb_api_key": "tmdb-secret", "sync_every_hours": 3,
        "auto_days": 21, "leftovers_days": 7, "history_keep": 200, "backup_every_days": 1, "backup_keep": 9,
        "backup_remote": "webdav", "backup_remote_url": "https://dav.example.com/backups", "backup_remote_user": "beta",
        "backup_remote_secret": "dav-secret", "backup_passphrase": "backup-secret", "audio_accept": "en, fr",
        "download_from": "01:00", "download_to": "07:00", "spoiler_free": True, "unshackle_temp_dir": "/tmp/unshackle",
    })
    config["series"][900001].update({"season_offset": 1, "season_offset_from": 2, "release_day": 3, "release_time": "21:00",
                                     "parts": 2, "options": {"--quality": "2160"}, "spoiler_free": False})
    config.update({"defaults": {"--quality": "1080", "--sub-format": "srt"},
                   "service_defaults": {"ATVP": {"service_options": {"--region": "us"}}},
                   "notifications": {"targets": [{"url": "ntfys://ntfy.sh/beta-topic", "levels": ["error"]}],
                                     "quiet": {"from": "23:00", "to": "07:30"}},
                   "tmdb_countries": ["US", "FR"], "hidden_series": [900002]})
    return config


def leaves(value, path=()) -> dict:
    """Every leaf of a config, by its path of keys."""
    if isinstance(value, dict):
        return {p: v for k, child in value.items() for p, v in leaves(child, (*path, k)).items()}
    return {path: value}


def saved(server, before: int) -> bool:
    return (server.data / "config.yaml").stat().st_mtime_ns != before


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="#451 delivers the series and settings saves")
def test_saving_a_series_then_settings_loses_no_key(downstream, tmp_path, page: Page):
    server = downstream(rich(tmp_path))
    expected = {p: v for p, v in leaves(server.config()).items() if p[:2] not in DROPPED_BY_THE_SERVER and p[0] != "auth"}
    server.log_in(page)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(server.url)
    expect(page.get_by_role("heading", name="Managed", exact=True)).to_be_visible()  # the new UI's Series screen first
    page.get_by_role("link", name=re.compile("Harbor Lights")).click()
    before = (tmp_path / "config.yaml").stat().st_mtime_ns
    page.get_by_role("button", name=re.compile("^Service")).click()
    page.get_by_role("button", name=re.compile("^(Save|Manage Series)$")).click()
    wait_until(lambda: saved(server, before))
    page.get_by_role("navigation").get_by_role("link", name="Settings", exact=True).click()
    before = (tmp_path / "config.yaml").stat().st_mtime_ns
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: saved(server, before))
    text = (tmp_path / "config.yaml").read_text()
    after = leaves(server.config())
    assert not {p for p in expected if p not in after}, "keys lost"
    assert not {p: (v, after[p]) for p, v in expected.items() if after[p] != v}, "values changed"
    assert "•••" not in text  # a secret is left out of the save, never sent masked


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="#449 delivers the new UI's files")
def test_the_new_ui_is_at_most_1800_lines():
    lines = {p.relative_to(STATIC).as_posix(): len(p.read_text(encoding="utf8").splitlines())
             for p in STATIC.rglob("*") if p.suffix in OWN_CODE}
    largest = sorted(lines.items(), key=lambda item: -item[1])[:5]
    assert sum(lines.values()) <= MAX_LINES, f"{sum(lines.values())} lines; the largest: {largest}"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="#449 delivers the new UI's files")
def test_the_first_load_is_at_most_100_kb(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    sizes = {}
    # the page's own files, not its API answers (one is a stream that never ends)
    page.on("response", lambda r: sizes.setdefault(urlsplit(r.url).path, r)
            if r.url.startswith(server.url) and not urlsplit(r.url).path.startswith("/api/") else None)
    page.goto(server.url, wait_until="load")
    total = {path: len(r.body()) for path, r in list(sizes.items())}  # decoded: what the browser has to parse
    assert sum(total.values()) <= MAX_FIRST_LOAD, f"{sum(total.values())} bytes: {total}"
