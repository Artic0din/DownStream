import pytest
from playwright.sync_api import expect

from beta_harness import SERIES, SETTLED, assert_accessible, configured, jobs_for, on_screen, wait_until
from downstream.web.profiles import templates
from downstream.web.sources import listing_id


def second_listing(server, service):
    """A distinct Harbor Lights listing with explicit access to the episodes under review."""
    server.downloader.titles_by_source[service, "harbor"] = [
        {"type": "episode", "season": 1, "number": n, "availability": {"access": "granted"}} for n in (1, 2, 3)
    ]


def server_with_tracks(downstream, tmp_path, page, route, *, active=False):
    cfg = configured(tmp_path)
    if active:
        cfg.update(templates())
        cfg["settings"]["quality_ladder"] = "1080p Quality HDR"
    server = downstream(cfg)
    server.downloader.tracks_payload_by_source["ATVP", SERIES[0][3]] = {
        "video": [{"codec": "HEVC", "range": "HDR10", "height": 1080, "width": 1920, "bitrate": 9000}],
        "audio": [
            {"language": "en", "is_original": True, "channels": "5.1", "atmos": True, "codec": "EC3", "bitrate": 768}
        ],
        "subtitles": [{"language": "en"}],
    }
    server.log_in(page)
    page.goto(f"{server.url}/#/{route}")
    return server


def test_download_profiles_from_settings(downstream, tmp_path, screen):
    page = screen
    server = server_with_tracks(downstream, tmp_path, page, "settings")
    main = page.get_by_role("main")
    writes = []
    page.on("request", lambda r: writes.append(r.post_data_json) if r.method == "PUT" else None)
    main.get_by_role("link", name="Automation").click()
    page.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    expect(main.get_by_role("link", name="Automation")).to_contain_text("Unsaved")
    main.get_by_role("link", name="Download Profiles").click()
    expect(page).to_have_url(f"{server.url}/#/settings/profiles")
    presets = main.get_by_role("region", name="Presets")
    expect(presets.get_by_role("link")).to_have_text([p["name"] for p in templates()["quality_ladders"]])
    expect(on_screen(page, "No Saved Profiles")).to_be_visible()
    page.wait_for_function(SETTLED)
    assert_accessible(page)
    preset = presets.get_by_role("link", name="1080p Quality HDR")
    preset.click()
    name = page.get_by_label("Name", exact=True)
    expect(name).to_have_value("1080p Quality HDR")
    main.get_by_role("link", name="Download Profiles").click()
    preset.click()
    name.fill("Living Room")
    assert not writes and not server.downloader.jobs
    page.get_by_role("button", name="Create", exact=True).click()
    saved = main.get_by_role("region", name="Saved Profiles")
    saved.get_by_role("link", name="Living Room").click()
    expect(name).to_have_value("Living Room")
    expect(page.get_by_role("button", name="Duplicate")).to_be_visible()
    assert len(writes) == 1 and set(writes[0]["changed"]) == {"quality_ladders", "scoring_rules"}
    assert server.config()["quality_ladders"][-1]["profile"] and not server.downloader.jobs
    main.get_by_role("link", name="Download Profiles").click()
    main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name="Automation").click()
    expect(page.get_by_label("Late Warning (hours)")).to_have_value("37")


def test_profile_actions_return_to_download_profiles(downstream, tmp_path, page):
    server_with_tracks(downstream, tmp_path, page, "settings/profiles", active=True)
    saved = page.get_by_role("region", name="Saved Profiles")
    saved.get_by_role("link", name="1080p Balanced").click()
    name = page.get_by_label("Name", exact=True)
    name.fill("TV")
    page.get_by_role("button", name="Save", exact=True).click()
    saved.get_by_role("link", name="TV").click()
    page.get_by_role("button", name="Duplicate").click()
    expect(name).to_have_value("TV Copy")
    page.get_by_role("button", name="Delete Profile").click()
    page.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    expect(saved.get_by_role("link", name="TV", exact=True)).to_be_visible()
    expect(saved.get_by_role("link", name="TV Copy")).to_have_count(0)
    page.get_by_role("link", name="Quality Assignments").click()
    expect(page.get_by_label("Default", exact=True)).to_have_value("1080p Quality HDR")


def test_legacy_conversion_stays_in_quality_until_saved(downstream, tmp_path, page):
    server = server_with_tracks(downstream, tmp_path, page, "settings/quality/0")
    page.get_by_role("button", name="Convert to Download Profile").click()
    expect(page.get_by_role("button", name="Test Profile", exact=True)).to_be_visible()
    page.get_by_role("link", name="Quality", exact=True).click()
    expect(page.get_by_role("link", name="New Quality Priority")).to_be_visible()
    assert not server.config().get("quality_ladders")


def test_try_profile_and_save(downstream, tmp_path, screen):
    page = screen
    server = server_with_tracks(downstream, tmp_path, page, "settings/quality/new")
    page.get_by_label("Start from").select_option(label="1080p Quality HDR")
    expect(page.get_by_role("button", name="Test Profile", exact=True)).to_be_disabled()
    page.get_by_label("H.265 points", exact=True).fill("150")
    page.get_by_label("Test title").select_option(label="Harbor Lights")
    page.get_by_label("Test episode").select_option(value="1003")
    with page.expect_request("**/api/profiles/preview") as preview:
        page.get_by_role("button", name="Test Profile").click()
    assert preview.value.post_data_json["episodeIds"] == [1003]
    assert "sonarr" not in preview.value.post_data_json
    expect(on_screen(page, "1,650 points", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="Test Profile", exact=True)).to_be_enabled()
    page.get_by_label("H.265 points", exact=True).fill("100")
    page.get_by_role("button", name="Test Profile", exact=True).click()
    expect(on_screen(page, "1,600 points", exact=False)).to_be_visible()
    assert not server.downloader.jobs and not server.config().get("scoring_rules")
    page.get_by_role("button", name="Create", exact=True).click()
    wait_until(lambda: bool(server.config().get("scoring_rules")))
    page.get_by_label("Movies", exact=True).select_option(label="1080p Quality HDR")
    page.get_by_role("button", name="Save", exact=True).click()
    wait_until(lambda: server.config()["settings"].get("movie_quality_ladder") == "1080p Quality HDR")


def test_editing_profile_points_preserves_the_exact_audio_codec(downstream, tmp_path, page):
    cfg = {**configured(tmp_path), **templates()}
    rule = next(r for r in cfg["scoring_rules"] if r["id"] == "plus")
    rule.update(name="Custom DD mix", value="E-AC-3")
    server = downstream(cfg)
    server.log_in(page)
    page.goto(f"{server.url}/#/settings/profiles")
    profile = page.get_by_role("region", name="Saved Profiles").get_by_role("link", name="1080p Balanced")
    profile.click()
    video = page.get_by_role("listitem").filter(has=page.get_by_label("H.265 points"))
    video.get_by_text("Shared rule settings").click()
    expect(video.get_by_label("Rule name")).to_have_value("H.265")
    row = page.get_by_role("listitem").filter(has=page.get_by_label("Custom DD mix points"))
    row.get_by_text("Shared rule settings").click()
    expect(row.get_by_label("Value", exact=True)).to_have_value("Dolby Digital+")
    row.get_by_label("Custom DD mix points").fill("250")
    page.get_by_role("button", name="Save", exact=True).click()
    wait_until(lambda: any(r["id"] == "plus" and r["points"] == 250 for r in server.config()["scoring_rules"]))
    assert next(r for r in server.config()["scoring_rules"] if r["id"] == "plus") == {**rule, "points": 250}
    assert next(r["name"] for r in server.config()["scoring_rules"] if r["id"] == "hevc") == "HEVC"

    profile.click()
    row.get_by_text("Shared rule settings").click()
    row.get_by_label("Value", exact=True).fill("Dolby Digital")
    row.get_by_label("Rule name").fill("Dolby Digital")
    page.get_by_role("button", name="Save", exact=True).click()
    wait_until(lambda: any(r["id"] == "plus" and r["value"] == "AC3" for r in server.config()["scoring_rules"]))
    assert next(r["name"] for r in server.config()["scoring_rules"] if r["id"] == "plus") == "Dolby Digital"


def test_preview_and_queue_agree(downstream, tmp_path, page):
    server = server_with_tracks(downstream, tmp_path, page, "series/900001/episodes", active=True)
    page.locator('.tick[value="1003"]').check()
    page.locator("[data-get]").click()
    dialog = page.get_by_role("dialog", name="Review Download")
    expect(dialog.get_by_text("1,600 points", exact=False)).to_be_visible()
    expect(dialog).to_contain_text("H.265")
    expect(dialog).to_contain_text("Dolby Digital+ 5.1 Atmos")
    expect(dialog).not_to_contain_text("EC3")
    expect(dialog).not_to_contain_text("HEVC")
    assert not server.downloader.jobs
    dialog.get_by_role("button", name="Download", exact=True).click()
    wait_until(lambda: jobs_for(server, "S01E03"), 15)
    job = server.downloader.job_options[jobs_for(server, "S01E03")[0]["job_id"]]
    assert job["vbitrate"] == 9000 and job["acodec"] == ["EC3"] and job["a_lang"] == ["en"]


@pytest.mark.parametrize("alternatives", ["", "different", "same"])
def test_same_tier_audio_upgrade_waits_for_approval(downstream, tmp_path, page, monkeypatch, alternatives):
    import beta_harness

    monkeypatch.setattr(
        beta_harness,
        "FILE_MEDIA",
        {
            "sourceService": "ATVP",
            "resolution": "1920x1080",
            "videoCodec": "HEVC",
            "videoDynamicRangeType": "HDR10",
            "videoBitrate": 9000000,
            "audioStreams": [{"language": "en", "codec": "EC3", "channels": "5.1", "isOriginal": True, "atmos": False}],
            "subtitleStreams": [{"language": "en"}],
        },
    )
    if alternatives:
        cfg = {**configured(tmp_path), **templates()}
        same = alternatives == "same"
        cfg["series"][900001]["sources"] = [
            {"service": "ATVP", "title": SERIES[0][3], "ladder": "1080p Balanced"},
            {"service": "ATVP" if same else "DSNP", "title": "harbor", "ladder": "1080p Quality HDR"},
        ]
        if same:
            for ladder in cfg["quality_ladders"]:
                ladder["profile"]["audio_upgrades"] = False
        server = downstream(cfg)
        second_listing(server, "ATVP" if same else "DSNP")
        for src in cfg["series"][900001]["sources"]:
            hdr = same and src["title"] == "harbor"
            server.downloader.tracks_payload_by_source[src["service"], src["title"]] = {
                "video": [
                    {
                        "codec": "HEVC",
                        "range": "HDR10P" if hdr else "HDR10",
                        "height": 1080,
                        "width": 1920,
                        "bitrate": 9000,
                    }
                ],
                "audio": [{"language": "en", "is_original": True, "channels": "5.1", "atmos": not hdr, "codec": "EC3"}],
                "subtitles": [{"language": "en"}],
            }
        server.log_in(page)
        page.goto(f"{server.url}/#/downloads/upgrades")
    else:
        server = server_with_tracks(downstream, tmp_path, page, "downloads/upgrades", active=True)
    server.web.UPGRADE_PAUSE = 0
    page.get_by_role("button", name="Check for Upgrades").click()
    gain = "Quality improvement · +300 points" if alternatives == "same" else "Audio improvement · +500 points"
    expect(on_screen(page, gain, exact=False).first).to_be_visible(timeout=6000)
    if alternatives == "same":
        expect(page.locator(".scard .sc-n").first).to_contain_text("1080p Quality HDR")
    assert not server.downloader.jobs
    page.locator(".tick").first.check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    dialog = page.get_by_role("dialog", name="Review Redownload")
    expect(dialog.get_by_text("On disk", exact=False).first).to_be_visible()
    if alternatives == "different":
        dialog.get_by_label("Source").select_option(label="Disney+")
    if alternatives == "same":
        expect(dialog.get_by_text("Audio upgrades disabled", exact=False)).to_be_visible()
        expect(dialog.get_by_text("Recommended · Tier 1 · 1,400 points")).to_be_visible()
    assert not server.downloader.jobs
    with page.expect_request("**/api/ui/download") as sent:
        dialog.get_by_role("button", name="Redownload", exact=True).click()
    target = "DSNP" if alternatives == "different" else "ATVP"
    body = sent.value.post_data_json
    assert body["profile_upgrade"] is True and body["replace"] is True
    assert body["episodeFileIds"] == {"1001": 1501}
    assert body["service"] == target
    assert body["listing_id"] == listing_id({"service": target, "title": "harbor" if alternatives else SERIES[0][3]})
    wait_until(lambda: bool(server.downloader.jobs), 10)
    job_id = next(iter(server.downloader.jobs))
    assert server.downloader.jobs[job_id]["service"] == target
    if alternatives == "same":
        assert server.downloader.job_options[job_id]["range"] == ["HDR10P"]


def test_movie_manual_choice_rechecks_tracks(downstream, tmp_path, page):
    from beta_harness import FILM, FILM_PAGES, with_radarr

    cfg = {**with_radarr(tmp_path), **templates()}
    cfg["settings"]["movie_quality_ladder"] = "1080p Quality HDR"
    server = downstream(cfg)
    server.sonarr.radarr = [FILM]
    for tag, title in FILM_PAGES.items():
        server.downloader.films[tag] = [
            {"codec": "HEVC", "range": "HDR10", "width": 1920, "height": 1080, "bitrate": 5000}
        ]
        server.downloader.tracks_payload_by_source[tag, title] = {
            "audio": [{"language": "fr", "is_original": True, "channels": "5.1", "atmos": False, "codec": "EC3"}],
        }
    server.log_in(page)
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    page.get_by_role("button", name="Search Services").first.click()
    expect(on_screen(page, "Recommended · Tier 1 · 950 points")).to_be_visible()
    pick = page.get_by_role("button", name="Download from Disney+")
    server.downloader.films["DSNP"][0]["bitrate"] = 4200
    pick.click()
    page.get_by_role("button", name="Review", exact=True).click()
    page.locator("[data-confirm-download]").click()
    expect(on_screen(page, "Selected tracks changed", exact=False).first).to_be_visible()
    assert not server.downloader.jobs
    page.get_by_role("button", name="Check Again").click()
    expect(on_screen(page, "4200 kbps", exact=False)).to_be_visible()
    pick.click()
    page.get_by_role("button", name="Review", exact=True).click()
    page.locator("[data-confirm-download]").click()
    wait_until(lambda: bool(server.downloader.jobs))
    key = next(iter(server.downloader.jobs))
    assert server.downloader.jobs[key]["service"] == "DSNP"
    assert server.downloader.job_options[key]["vbitrate"] == 4200


@pytest.mark.parametrize(("second", "rate"), [("DSNP", 5000), ("ATVP", 4200), ("ATVP", 5000)])
def test_manual_episode_source_survives_revalidation(downstream, tmp_path, page, second, rate):
    cfg = {**configured(tmp_path), **templates()}
    cfg["settings"]["quality_ladder"] = "1080p Quality HDR"
    cfg["series"][900001]["sources"] = [
        {"service": "ATVP", "title": SERIES[0][3]},
        {"service": second, "title": "harbor"},
    ]
    server = downstream(cfg)
    second_listing(server, second)
    saved = server.config()["series"][900001]
    started = []
    start = server.downloader._start_job

    def record(service, title_id, **kwargs):
        started.append((service, title_id))
        return start(service, title_id, **kwargs)

    server.downloader.engine.on_call("jobs.start", record)
    for tag, title in (("ATVP", SERIES[0][3]), (second, "harbor")):
        server.downloader.tracks_payload_by_source[tag, title] = {
            "video": [
                {"codec": "HEVC", "range": "HDR10", "height": 1080, "bitrate": rate if title == "harbor" else 5000}
            ],
            "audio": [{"language": "en", "is_original": True, "channels": "5.1", "atmos": False, "codec": "EC3"}],
            "subtitles": [{"language": "en"}],
        }
    server.log_in(page)
    page.goto(f"{server.url}/#/series/900001/episodes")
    page.locator('.tick[value="1003"]').check()
    page.locator("[data-get]").click()
    dialog = page.get_by_role("dialog", name="Review Download")
    expect(dialog.get_by_text("Recommended · Tier 1 · 950 points")).to_be_visible()
    dialog.get_by_label("Source").select_option(label="Disney+" if second == "DSNP" else "Apple TV+ · Listing 2")
    with page.expect_request("**/api/ui/download") as sent:
        dialog.get_by_role("button", name="Download", exact=True).click()
    assert sent.value.post_data_json["service"] == second
    assert sent.value.post_data_json["listing_id"] == listing_id({"service": second, "title": "harbor"})
    wait_until(lambda: jobs_for(server, "S01E03"), 10)
    job = jobs_for(server, "S01E03")[0]
    assert job["service"] == second and started == [(second, "harbor")]
    assert server.downloader.job_options[job["job_id"]]["vbitrate"] == rate
    assert server.config()["series"][900001] == saved


def test_manual_redownload_explains_unknown_disk_without_claiming_an_upgrade(downstream, tmp_path, page):
    import re

    server = server_with_tracks(downstream, tmp_path, page, "series/900001", active=True)
    page.locator("[data-ep-pick]").first.click()
    picker = page.get_by_role("dialog")
    picker.get_by_role("button", name=re.compile(r"^Replace")).click()
    picker.get_by_role("button", name="Review", exact=True).click()
    picker.locator("[data-quick-confirm]").click()
    dialog = page.get_by_role("dialog", name="Review Redownload")
    expect(dialog.get_by_text("On disk · Score unknown")).to_be_visible()
    expect(dialog.get_by_text("Insufficient evidence")).to_be_visible()
    assert not server.downloader.jobs
    dialog.get_by_role("button", name="Redownload", exact=True).click()
    wait_until(lambda: bool(server.downloader.jobs), 5)


def test_rename_moves_season_service_and_movie_references_together(downstream, tmp_path, page):
    cfg = {**configured(tmp_path), **templates()}
    old, new = "1080p Balanced", "Balanced TV"
    cfg["settings"].update(quality_ladder=old, movie_quality_ladder=old)
    cfg["movies"] = {777: {"ladder": old}}
    cfg["series"][900001].update(ladder=old, season_ladders={"1": old})
    cfg["service_defaults"] = {"ATVP": {"ladder": old}}
    server = downstream(cfg)
    server.log_in(page)
    page.goto(f"{server.url}/#/settings/quality/3")
    page.get_by_label("Name", exact=True).fill(new)
    page.get_by_role("button", name="Save", exact=True).click()
    wait_until(lambda: server.config()["settings"].get("quality_ladder") == new, 6)
    saved = server.config()
    assert saved["settings"]["movie_quality_ladder"] == new
    assert saved["movies"][777]["ladder"] == new
    assert saved["series"][900001]["season_ladders"]["1"] == new
    assert saved["series"][900001]["ladder"] == new
    assert saved["service_defaults"]["ATVP"]["ladder"] == new
    page.get_by_role("link", name="Balanced TV", exact=False).first.click()
    page.get_by_role("button", name="Duplicate").click()
    wait_until(lambda: server.config()["quality_ladders"][-1]["name"] == "Balanced TV Copy", 6)
    assert server.config()["settings"]["quality_ladder"] == new


def test_unsaved_movie_rule_does_not_change_the_saved_search(downstream, tmp_path, page):
    from beta_harness import FILM, FILM_PAGES, with_radarr

    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [FILM]
    for tag, title in FILM_PAGES.items():
        server.downloader.films[tag] = [
            {"codec": "HEVC", "range": "HDR10", "width": 1920, "height": 1080, "bitrate": 5000}
        ]
        server.downloader.tracks_payload_by_source[tag, title] = {
            "audio": [{"language": "fr", "is_original": True, "channels": "5.1", "atmos": False, "codec": "EC3"}],
        }
    server.log_in(page)
    page.goto(f"{server.url}/#/settings/quality/new")
    page.get_by_label("Start from").select_option(label="1080p Quality HDR")
    page.get_by_label("Apple TV+ points").fill("-300")
    page.get_by_label("Test title").select_option(label="The Long Harbor")
    page.get_by_role("button", name="Test Profile").click()
    expect(page.locator("[data-results] h3").first).to_have_text("Disney+")
    expect(page.get_by_role("button", name="Test Profile", exact=True)).to_be_enabled()
    page.get_by_label("Apple TV+ points", exact=True).fill("100")
    page.get_by_role("button", name="Test Profile", exact=True).click()
    expect(page.locator("[data-results] h3").first).to_have_text("Apple TV+")
    assert not server.downloader.jobs and not server.config().get("scoring_rules")
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    expect(page.get_by_role("button", name="Search Services")).to_be_visible()
    expect(page.get_by_role("heading", name="Not Checked Yet")).to_be_visible()
    expect(page.locator("[data-found] [role='listitem']")).to_have_count(0)


def test_incomplete_profile_check_is_distinct_from_no_match(downstream, tmp_path, page):
    server_with_tracks(downstream, tmp_path, page, "series/900001/episodes", active=True)
    page.route(
        "**/api/profiles/preview",
        lambda route: route.fulfill(
            json=[
                {
                    "id": 1003,
                    "code": "S01E03",
                    "matches": [],
                    "failures": [{"service": "ATVP", "reason": "Timeout"}],
                    "complete": False,
                }
            ]
        ),
    )
    page.locator('.tick[value="1003"]').check()
    page.locator("[data-get]").click()
    dialog = page.get_by_role("dialog", name="Review Download")
    expect(dialog.get_by_text("Check incomplete")).to_be_visible()
    expect(dialog.get_by_text("No eligible source")).to_have_count(0)


def test_changed_automatic_selection_requires_new_review(downstream, tmp_path, page):
    server = server_with_tracks(downstream, tmp_path, page, "series/900001/episodes", active=True)
    page.locator('.tick[value="1003"]').check()
    page.locator("[data-get]").click()
    dialog = page.get_by_role("dialog", name="Review Download")
    expect(dialog.get_by_text("1,600 points", exact=False)).to_be_visible()
    server.downloader.tracks_payload_by_source["ATVP", SERIES[0][3]]["video"][0]["bitrate"] = 5000
    with page.expect_response("**/api/ui/download") as result:
        dialog.get_by_role("button", name="Download", exact=True).click()
    assert result.value.status == 409 and not server.downloader.jobs


@pytest.mark.parametrize("mode", ["automatic", "manual", "distinct", "season", "season_default"])
def test_saved_fallback_and_source_profiles_agree_with_review(downstream, tmp_path, page, mode):
    cfg = {**configured(tmp_path), **templates()}
    show = cfg["series"][900001]
    alt = {"service": "DSNP", "title": "harbor"}
    if mode.startswith("season"):
        cfg["settings"]["quality_ladder"] = "1080p Quality HDR"
        show["season_ladders"] = {"1": "1080p Quality HDR"}
        show["sources"] = [{"service": "ATVP", "title": SERIES[0][3]}, alt]
        next(l for l in cfg["quality_ladders"] if l["name"] == "1080p Balanced")["profile"]["require_subs"] = ["fr"]
        if mode == "season":
            show["sources"][0]["ladder"] = "1080p Balanced"
        else:
            cfg["service_defaults"] = {"ATVP": {"ladder": "1080p Balanced"}}
    elif mode == "distinct":
        show["sources"] = [{"service": "ATVP", "title": SERIES[0][3]}, alt]
        cfg["service_defaults"] = {"ATVP": {"ladder": "1080p Balanced"}, "DSNP": {"ladder": "1080p Quality HDR"}}
    else:
        cfg["settings"]["quality_ladder"] = "1080p Quality HDR"
        show["fallback"] = alt
    server = downstream(cfg)
    second_listing(server, "DSNP")
    for service, title in (("ATVP", SERIES[0][3]), ("DSNP", "harbor")):
        server.downloader.tracks_payload_by_source[service, title] = {
            "video": [{"codec": "HEVC", "range": "HDR10", "height": 1080, "bitrate": 5000}],
            "audio": [
                {
                    "language": "en",
                    "is_original": True,
                    "channels": "5.1",
                    "atmos": mode.startswith("season") or service == "DSNP",
                    "codec": "EC3",
                }
            ],
            "subtitles": [{"language": "en"}],
        }
    server.log_in(page)
    page.goto(f"{server.url}/#/series/900001/episodes")
    page.locator('.tick[value="1003"]').check()
    page.locator("[data-get]").click()
    dialog = page.get_by_role("dialog", name="Review Download")
    expect(dialog.get_by_text("Recommended · Tier 1 · 1,350 points")).to_be_visible()
    if mode.startswith("season"):
        expect(dialog.get_by_text("Required subtitles unavailable", exact=False)).to_be_visible()
    if mode == "manual":
        dialog.get_by_label("Source").select_option(label="Disney+")
    with page.expect_request("**/api/ui/download") as sent:
        dialog.get_by_role("button", name="Download", exact=True).click()
    body = sent.value.post_data_json
    if mode == "manual":
        assert body["service"] == "DSNP" and body["listing_id"] == listing_id(alt)
    else:
        assert "service" not in body and "listing_id" not in body
    wait_until(lambda: jobs_for(server, "S01E03"), 10)
    assert jobs_for(server, "S01E03")[0]["service"] == "DSNP"


def test_movie_replacement_requires_the_reviewed_file(downstream, tmp_path, page):
    from beta_harness import FILM, FILM_PAGES, with_radarr

    cfg = {**with_radarr(tmp_path), **templates()}
    cfg["settings"]["movie_quality_ladder"] = "1080p Quality HDR"
    server = downstream(cfg)
    server.sonarr.radarr = [{**FILM, "hasFile": True, "movieFile": {"id": 5}}]
    for tag, title in FILM_PAGES.items():
        server.downloader.films[tag] = [
            {"codec": "HEVC", "range": "HDR10", "width": 1920, "height": 1080, "bitrate": 5000}
        ]
        server.downloader.tracks_payload_by_source[tag, title] = {
            "audio": [{"language": "fr", "is_original": True, "channels": "5.1", "atmos": False, "codec": "EC3"}],
        }
    server.log_in(page)
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    page.get_by_role("button", name="Search Services").first.click()
    pick = page.get_by_role("button", name="Replace from Disney+")
    expect(pick).to_be_enabled()
    server.sonarr.radarr[0]["movieFile"] = {"id": 6}
    pick.click()
    with page.expect_response("**/download") as result:
        page.get_by_role("button", name="Review", exact=True).click()
        page.locator("[data-confirm-download]").click()
    assert result.value.status == 409 and not server.downloader.jobs
    with page.expect_response("**/api/movies"):
        page.get_by_role("button", name="Check Again").click()
    expect(pick).to_be_enabled()
    pick.click()
    page.get_by_role("button", name="Review", exact=True).click()
    page.locator("[data-confirm-download]").click()
    wait_until(lambda: bool(server.downloader.jobs))


@pytest.mark.parametrize("origin", ["movies", "upgrades"])
def test_movie_upgrade_uses_eligible_improvement_after_search(downstream, tmp_path, page, origin):
    from beta_harness import FILM, FILM_PAGES, with_radarr

    cfg = {**with_radarr(tmp_path), **templates()}
    cfg["settings"]["movie_quality_ladder"] = "1080p Quality HDR"
    cfg["quality_ladders"][2]["profile"]["audio_upgrades"] = False
    server = downstream(cfg)
    info = {
        "sourceService": "ATVP",
        "resolution": "1920x1080",
        "videoCodec": "HEVC",
        "videoDynamicRangeType": "HDR10",
        "videoBitrate": 5000000,
        "audioStreams": [{"language": "en", "codec": "EC3", "channels": "5.1", "atmos": False, "isOriginal": True}],
        "subtitleStreams": [{"language": "en"}],
    }
    server.sonarr.radarr = [{**FILM, "hasFile": True, "movieFile": {"id": 5, "mediaInfo": info}}]
    for tag, title in FILM_PAGES.items():
        server.downloader.films[tag] = [
            {
                "codec": "HEVC",
                "range": "HDR10P" if tag == "DSNP" else "HDR10",
                "width": 1920,
                "height": 1080,
                "bitrate": 5000,
            }
        ]
        server.downloader.tracks_payload_by_source[tag, title] = {
            "audio": [
                {"language": "en", "is_original": True, "channels": "5.1", "atmos": tag == "ATVP", "codec": "EC3"}
            ],
            "subtitles": [{"language": "en"}],
        }
    server.log_in(page)
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    page.get_by_role("button", name="Search Services").first.click()
    expect(on_screen(page, "Audio upgrades disabled", exact=False)).to_be_visible()
    expect(on_screen(page, "Recommended · Tier 1 · 1,150 points")).to_be_visible()
    assert not server.downloader.jobs
    if origin == "upgrades":
        page.goto(f"{server.url}/#/downloads/upgrades")
        page.get_by_role("checkbox", name="The Long Harbor", exact=False).check()
        page.get_by_role("button", name="Review 1").click()
        with page.expect_request("**/api/movies/*/download") as sent:
            page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
        assert sent.value.post_data_json["profile_upgrade"] is True
        assert sent.value.post_data_json["movieFileId"] == 5
    else:
        page.get_by_role("button", name="Upgrade from Disney+", exact=True).click()
        page.get_by_role("button", name="Review", exact=True).click()
        page.locator("[data-confirm-download]").click()
    wait_until(lambda: bool(server.downloader.jobs))
    assert next(iter(server.downloader.jobs.values()))["service"] == "DSNP"
