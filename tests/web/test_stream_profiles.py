from copy import deepcopy

from downstream.web import movies, sync


def listing(rate=5000, dynamic="HDR10", atmos=False):
    return [
        {
            "video": [{"height": 1080, "codec": "HEVC", "range": dynamic, "bitrate": rate}],
            "audio": [
                {
                    "codec": "EC3",
                    "channels": "5.1",
                    "language": "fr",
                    "is_original": True,
                    "atmos": atmos,
                    "bitrate": 768,
                }
            ],
            "subtitles": [{"language": "en"}],
        }
    ]


def config_for(name="1080p Quality HDR"):
    from downstream.web.profiles import templates

    return {**deepcopy(templates()), "settings": {"quality_ladder": name}}


def test_worked_example():
    config = config_for()

    def results():
        ladder = movies.movie_ladder({}, config)
        films = [
            movies.judged(movies.MovieCandidate(tag, "1", "Movie", 2000, "id"), ladder, parts, False)
            for tag, parts in [
                ("NF", listing()),
                ("AMZN", listing(7000, "HDR10P")),
                ("ATVP", listing(9000, atmos=True)),
            ]
        ]
        return [
            (film.service, film.to_public()["decision"]["score"])
            for film in sorted(films, key=lambda f: f.rank_for({"NF": 0}, has_ladder=True))
        ]

    assert results() == [("ATVP", 1600), ("AMZN", 1225), ("NF", 900)]
    next(rule for rule in config["scoring_rules"] if rule["id"] == "hdr10plus")["points"] = 676
    assert results()[0] == ("AMZN", 1601)


def test_queue_requests_only_tracks_that_earned_the_score():
    config = config_for()
    ladder = movies.movie_ladder({}, config)
    parts = listing()
    parts[0]["audio"].append(dict(codec="AAC", channels="2.0", language="en", atmos=True, is_original=False))
    request = {"range": ["SDR"], "vbitrate_range": "0-4000", "no_audio": True, "best_available": True}
    assert sync.apply_ladder_tracks({"service": "NF"}, request, ladder, parts) == 1
    assert request["range"] == ["HDR10"] and request["vbitrate"] == 5000
    assert request["a_lang"] == ["fr"] and request["acodec"] == ["EC3"]
    assert request["channels"] == 5.1 and request["abitrate"] == 768 and request["no_atmos"]
    assert not any(request.get(key) for key in ("no_audio", "vbitrate_range", "best_available"))
    assert request["s_lang"] == ["en"]


def test_settings_assignments_and_shared_rules():
    from downstream.web import web
    from aiohttp.web import HTTPBadRequest
    import pytest

    config = config_for()
    config["settings"]["movie_quality_ladder"] = "4K HDR"
    config["series"] = {"42": {"service": "NF", "title": "1", "season_ladders": {"2": "1080p Balanced"}}}
    base = dict(settings={}, hidden_series=[], auth={}, notifications={}, series={})
    saved = web.checked_config(config, base, None)
    show = saved["series"][42]
    assert movies.movie_ladder({}, saved)["name"] == "4K HDR"
    assert movies.movie_ladder({"ladder": "off"}, saved) is None
    assert sync.ladder_of(sync.season_page(show, 2), saved)["name"] == "1080p Balanced"
    assert sync.ladder_of(sync.season_page(show, 1), saved)["name"] == "1080p Quality HDR"
    assert len(saved["scoring_rules"]) == len(config["scoring_rules"])
    stamp = sync.ladder_stamp(sync.ladder_of(show, saved), show, saved)
    saved["scoring_rules"][0]["points"] += 1
    assert stamp != sync.ladder_stamp(sync.ladder_of(show, saved), show, saved)
    for key, value in [("rules", ["absent"]), ("min_gain", -1), ("order", "random"), ("upgrades", "yes")]:
        bad = deepcopy(config)
        bad["quality_ladders"][0]["profile"][key] = value
        with pytest.raises(HTTPBadRequest):
            web.checked_config(bad, base, None)


def test_ranked_episode_sources_enforce_policy_and_priority(monkeypatch, tmp_path):
    config = config_for()
    config["settings"]["service_priority"] = ["NF", "AMZN", "ATVP"]
    show = {"sources": [{"service": tag, "title": tag} for tag in config["settings"]["service_priority"]]}
    ep = {"seasonNumber": 1, "episodeNumber": 1}
    options = {"NF": listing(), "AMZN": listing(7000, "HDR10P"), "ATVP": listing(9000, atmos=True)}
    monkeypatch.setattr(sync, "resolve_worker", lambda *a, **kw: (None, None))
    monkeypatch.setattr(sync, "wrong_number", lambda *a: None)
    monkeypatch.setattr(sync, "download_request", lambda *a: {})
    monkeypatch.setattr(sync, "list_tracks", lambda page, *a: options[page["service"]])

    def ranked(**kw):
        return [c["service"] for c in sync.rank_episode_sources(show, ep, config, tmp_path, **kw)]

    assert ranked() == ["ATVP", "AMZN", "NF"]
    assert ranked(target_service="NF", strict_target=True) == ["NF"]
    show["sources"][2]["ladder"] = "off"
    show["sources"][1]["ladder"] = "1080p Compatibility"
    assert ranked() == ["ATVP", "NF"]
    show["season_ladders"] = {"1": "1080p Quality HDR"}
    assert ranked() == ["ATVP", "NF"]
    show["sources"][1].pop("ladder")
    options["ATVP"][0]["title"] = {"availability": {"access": "denied"}}
    options["AMZN"][0]["subtitles"] = [{"language": "en", "forced": True}]
    config["quality_ladders"][2]["profile"]["require_subs"] = ["en"]
    assert ranked() == ["NF"]
    options["NF"].extend(listing())
    options["NF"][1]["audio"][0]["language"] = "es"
    assert ranked() == []


def test_score_boundaries_and_unknown_disk_metadata():
    from downstream.web import profiles

    config = config_for()
    ladder = movies.movie_ladder({}, config)
    profile = ladder["profile"]
    current = profiles.select(ladder, "NF", listing()).public()
    better = profiles.select(ladder, "NF", listing(atmos=True)).public()
    profile.update(target_tier=1, target_score=1300, min_gain=500)
    assert profiles.compare(ladder, current, better)["upgrade"] == "audio"
    profile["min_gain"] += 1
    assert not profiles.compare(ladder, current, better)["upgrade"]
    profile.update(min_gain=500, target_score=900)
    assert not profiles.compare(ladder, current, better)["upgrade"]
    profile.update(target_score=1300, audio_upgrades=False)
    assert not profiles.compare(ladder, current, better)["upgrade"]
    other = profiles.select(ladder, "AMZN", listing()).public()
    profile.update(min_gain=25)
    assert not profiles.compare(ladder, current, other)["upgrade"]
    profile.update(service_upgrades=True)
    assert profiles.compare(ladder, current, other)["upgrade"] == "service"
    incomplete = listing()
    del incomplete[0]["audio"][0]["is_original"]
    unknown = profiles.select(ladder, "NF", incomplete).public()
    assert unknown["score"] is None and "Original audio" in unknown["unknown"]
    assert profiles.compare(ladder, unknown, better)["gain"] is None


def test_tier_order_rejection_minimum_and_track_defaults():
    from downstream.web import profiles, tracks

    cfg = config_for("Maximum Quality")
    low = listing(9000, "HDR10P")
    low[0]["video"][0]["id"] = "smaller"
    low[0]["video"].append(dict(height=2160, codec="HEVC", range="DV", bitrate=2500, id="larger"))
    show = {"service": "NF", "title": "1"}
    ladder = sync.ladder_of(show, cfg)
    assert profiles.select(ladder, "NF", low).tier == 1
    ladder["profile"]["order"] = "score"
    assert profiles.select(ladder, "NF", low).tier == 2
    data = tracks.build_season_tracks(low, show=show, config=cfg)
    assert data["defaults"]["video"] == "smaller"
    ladder["profile"].update(dv_fallback=True, order="quality")
    assert profiles.select(ladder, "NF", low).tier == 2
    ladder["profile"]["min_score"] = 1351
    assert profiles.select(ladder, "NF", low).reasons
    ladder["profile"]["min_score"] = 1350
    assert profiles.select(ladder, "NF", low).score == 1350
    ladder["_rules"].append(dict(id="bad", field="codec", value="HEVC", name="Unsupported", reject=True))
    assert profiles.select(ladder, "NF", low).reasons


def test_season_estimate_uses_same_policy_and_rescores_cached_evidence():
    from downstream.web import availability

    cfg = config_for()
    rows = [
        {"service": tag, "status": "found", "seasons": {"1": {"quality": {"sample_parts": parts}}}}
        for tag, parts in [("NF", listing()), ("AMZN", listing(7000, "HDR10P"))]
    ]

    def winner():
        return availability.compute_season_winners(rows, ladder=sync.ladder_of({}, cfg), show={}, config=cfg)["1"]

    assert winner()["service"] == "AMZN"
    assert winner()["estimate"]["score"] == 1225
    cfg["scoring_rules"][1]["points"] = -50
    assert winner()["service"] == "NF"


def test_profile_language_requirements_cannot_be_bypassed_or_scored_twice():
    from downstream.web import profiles

    cfg = config_for()
    ladder = movies.movie_ladder({}, cfg)
    ladder["profile"]["require_audio"] = ["en", "fr"]
    parts = listing()
    parts[0]["audio"].append({**parts[0]["audio"][0], "language": "en", "is_original": False})
    assert profiles.select(ladder, "NF", parts, {"a_lang": ["fr"]}).reasons
    decision = profiles.select(ladder, "NF", parts)
    assert not decision.reasons
    assert set(decision.options["a_lang"]) == {"en", "fr"}
    assert decision.score == 900
    ladder["profile"]["require_subs"] = ["en"]
    assert profiles.select(ladder, "NF", parts, {"forced_subs_only": True}).reasons
    assert profiles.select(ladder, "NF", parts, {"a_lang": ["-fr"]}).reasons


def test_metadata_gaps_and_rejections_never_produce_a_verified_zero_or_upgrade():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    missing = listing()
    del missing[0]["video"][0]["bitrate"]
    assert profiles.select(ladder, "NF", missing).score is None
    assert profiles.disk(ladder, {"mediaInfo": {"audioStreams": 2}})["score"] is None
    ladder["steps"][1]["min_kbps"] = 5000
    assert profiles.select(ladder, "NF", missing).reasons
    parts = listing(atmos=16)
    assert profiles.select(ladder, "NF", parts).score == 1400
    ladder["_rules"].append(dict(id="nda", field="atmos", name="No Atmos", value=True, reject=True))
    assert profiles.select(ladder, "NF", parts).reasons


def test_cached_plans_and_season_choices_follow_shared_rule_edits():
    from downstream.web import web

    config = config_for()
    show = {"service": "NF", "title": "123", "season_ladders": {"2": "1080p Balanced"}}
    stamp = web.profile_fingerprint(show, config)
    hit = {"service": "NF", "title": "123", "profile_stamp": stamp}
    assert web.same_listing(hit, show, config)
    config["scoring_rules"][0]["points"] += 5
    assert not web.same_listing(hit, show, config)
    manual = sync.with_options(show, {"options": {"quality": [1080]}, "bypass_ladder": True})
    assert sync.ladder_of(sync.season_page(manual, 2), config)["name"] == "1080p Balanced"


def test_file_uses_media_languages_and_known_source_never_the_release_name():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    movie_file = {
        "relativePath": "Title.ATVP.WEB.REPACK.mkv",
        "mediaInfo": {
            "resolution": "1920x1080",
            "videoCodec": "h265",
            "videoDynamicRangeType": "HDR10",
            "videoBitrate": 5000000,
            "audioStreams": [
                {"language": "fra", "codec": "eac3", "channels": "5.1", "atmos": False, "isOriginal": True}
            ],
            "subtitleStreams": [{"language": "eng"}],
        },
    }
    assert profiles.disk(ladder, movie_file)["score"] is None
    movie_file["sourceService"] = "NF"
    current = profiles.disk(ladder, movie_file)
    assert current["score"] == 900
    assert current["parts"][0]["audio"]["language"] == "fr"
    movie_file["mediaInfo"]["videoBitrate"] = "N/A"
    assert profiles.disk(ladder, movie_file)["score"] is None


def test_reject_or_disambiguate_similar_tracks_before_queue():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    parts = listing(dynamic="DV")
    ladder["profile"]["dv_fallback"] = True
    parts[0]["video"].append({**parts[0]["video"][0], "hdr10_base": True})
    assert profiles.select(ladder, "NF", parts).reasons
    parts[0]["video"][1]["bitrate"] = 4000
    assert profiles.select(ladder, "NF", parts).options["vbitrate"] == 4000
    no_subtitle_evidence = listing()
    del no_subtitle_evidence[0]["subtitles"]
    assert profiles.select(ladder, "NF", no_subtitle_evidence).score is None


def test_movie_preview_expires_after_import_or_a_rule_change():
    from downstream.web import profiles

    cfg = config_for()
    ladder = movies.movie_ladder({}, cfg)
    choice = profiles.select(ladder, "NF", listing()).public()
    saved = {
        "search": {
            "ladder_name": ladder["name"],
            "ladder_stamp": movies.ladder_fingerprint(ladder, cfg),
            "matches": [{"ladder_fit": True, "decision": choice}],
        }
    }
    assert movies.last_search(saved, {}, cfg, {"hasFile": False})
    assert not movies.last_search(saved, {}, cfg, {"hasFile": True, "movieFile": {"id": 123}})
    cfg["settings"]["movie_audio"] = "es"
    assert not movies.last_search(saved, {}, cfg, {"hasFile": False})
    del cfg["settings"]["movie_audio"]
    cfg["scoring_rules"][0]["points"] += 20
    assert not movies.last_search(saved, {}, cfg, {"hasFile": False})


def test_unknown_bitrate_cannot_bypass_exclusions_on_indistinguishable_video():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    ladder["profile"]["dv_fallback"] = True
    parts = listing(dynamic="DV")
    parts[0]["video"].append({"codec": "HEVC", "height": 1080, "range": "DV", "hdr10_base": True})
    assert profiles.select(ladder, "NF", parts).reasons
    parts[0]["video"].pop(0)
    assert profiles.select(ladder, "NF", parts).tier == 1


def test_profile_ties_use_picture_before_unconfigured_service_order(monkeypatch, tmp_path):
    cfg = config_for()
    cfg["quality_ladders"][2]["profile"]["rules"] = []
    show = {"sources": [{"service": svc, "title": svc} for svc in ("NF", "ATVP")]}
    ep = {"seasonNumber": 1, "episodeNumber": 1}
    rates = {"NF": 5000, "ATVP": 6000}
    monkeypatch.setattr(sync, "resolve_worker", lambda *a, **kw: (None, None))
    monkeypatch.setattr(sync, "wrong_number", lambda *a: None)
    monkeypatch.setattr(sync, "download_request", lambda *a: {})
    monkeypatch.setattr(sync, "list_tracks", lambda page, *a: listing(rates[page["service"]]))

    def winner():
        return sync.rank_episode_sources(show, ep, cfg, tmp_path)[0]["service"]

    assert winner() == "ATVP"
    rates["ATVP"] = 5000
    assert winner() == "ATVP"
    cfg["settings"]["service_priority"] = ["NF"]
    assert winner() == "NF"


def test_uncertain_access_and_payment_are_distinct():
    from downstream.web import profiles

    assert profiles.access_error({"availability": {"access": "unknown"}}) == "Needs confirmation: access unknown"
    assert profiles.access_error({"availability": {"paid": True}}) == "Payment required"
    assert profiles.access_error({"availability": {"access": "denied"}}) == "Access denied"
    assert not profiles.access_error({"availability": {"paid": True, "access": "granted"}})


def test_unknown_codec_is_not_a_download_filter():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    for kind in ("audio", "video"):
        parts = listing()
        parts[0][kind][0]["codec"] = "None"
        choice = profiles.select(ladder, "NF", parts)
        assert choice.reasons and not choice.options


def test_manual_forced_tracks_are_kept_but_do_not_satisfy_dialogue():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    parts = listing()
    parts[0]["subtitles"] += [{"language": "en", "forced": True}, {"language": "fr", "forced": True}]
    manual = {"service": "NF", "_manual_profile": True}
    forced = {"forced_subs_only": True, "forced_s_lang": ["en"]}
    request = dict(forced)
    sync.apply_ladder_tracks(manual, request, ladder, parts)
    assert request["forced_subs_only"] and request["forced_s_lang"] == ["en"] and not request.get("no_subs")
    ladder["profile"]["require_subs"] = ["en"]
    assert profiles.select(ladder, "NF", parts, forced, manual).reasons
    request = {"s_lang": ["en"], "forced_subs": True, "forced_s_lang": ["fr"]}
    sync.apply_ladder_tracks(manual, request, ladder, parts)
    assert request["s_lang"] == ["en"] and request["forced_s_lang"] == ["fr"] and request["forced_subs"]


def test_a_manual_choice_of_best_subtitles_needs_no_forced_track():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    manual = {"service": "NF", "_manual_profile": True}
    for key in ("s_lang", "forced_s_lang"):
        expected = profiles.select(ladder, "NF", listing(), {key: ["all"], "forced_subs": True}, manual)
        assert expected.options["s_lang"] == ["en"]
        for every in ("best", "BEST", "ALL"):
            request = {key: [every], "forced_subs": True}
            assert profiles.select(ladder, "NF", listing(), request, manual) == expected
        missing = profiles.select(ladder, "NF", listing(), {key: ["en"], "forced_subs": True}, manual)
        assert missing.reasons == ["Required subtitles unavailable"]


def test_explicit_profile_filters_and_language_choices():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for("Maximum Quality"))
    parts = listing()
    parts[0]["video"].append(dict(height=2160, codec="AVC", range="SDR", bitrate=8000))
    parts[0]["audio"].append({**parts[0]["audio"][0], "language": "en", "is_original": False})
    parts[0]["subtitles"].append({"language": "fr", "is_original_lang": True})
    req = {"a_lang": ["fr", "en"], "s_lang": ["orig"], "quality": [1080], "vcodec": ["HEVC"]}
    d = profiles.select(ladder, "NF", parts, req)
    assert d.options["a_lang"] == ["fr", "en"]
    assert d.options["s_lang"] == ["fr"]
    assert d.options["quality"] == [1080] and d.options["vcodec"] == ["HEVC"]
    assert profiles.select(ladder, "NF", parts, {"a_lang": ["en"]}).options["a_lang"] == ["en"]


def test_unselectable_original_audio_is_not_scored():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    parts = listing()
    parts[0]["audio"].append({**parts[0]["audio"][0], "is_original": False})
    for _ in range(2):
        assert profiles.select(ladder, "NF", parts).reasons
        parts[0]["audio"].reverse()
    parts[0]["audio"][1]["bitrate"] = 384
    assert profiles.select(ladder, "NF", parts).options["abitrate"] == 768


def test_positive_multipart_rule_cannot_match_after_known_mismatch():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    parts = listing() + listing()
    parts[1]["audio"][0].pop("is_original")
    parts[0]["audio"][0]["is_original"] = False
    assert profiles.select(ladder, "NF", parts).score == 600


def test_legacy_season_override_respects_choose_tracks():
    config = config_for()
    config["quality_ladders"].append({"name": "Legacy", "steps": [{"min": 2160}]})
    show = {"service": "NF", "season_ladders": {"1": "Legacy"}}
    manual = sync.with_options(show, {"bypass_ladder": True, "options": {"--quality": "720"}})
    assert sync.ladder_of(sync.season_page(manual, 1), config) is None


def test_per_service_estimates_use_each_sources_own_profile():
    from downstream.web import availability

    cfg = config_for("")
    show = {
        "sources": [
            {"service": "NF", "title": "a", "ladder": "1080p Balanced"},
            {"service": "AMZN", "title": "b", "ladder": "1080p Quality HDR"},
        ]
    }
    rows = [
        {"service": tag, "status": "found", "seasons": {"1": {"quality": {"sample_parts": sample}}}}
        for tag, sample in [("NF", listing()), ("AMZN", listing(7000, "HDR10P"))]
    ]
    winner = availability.compute_season_winners(rows, ladder=None, show=show, config=cfg)["1"]
    assert winner["service"] == "AMZN" and winner["estimate"]["score"] == 1225


def test_missing_required_language_prevents_early_upgrade_cutoff():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    ladder["profile"].update(target_tier=1, min_gain=0, require_audio=["fr"], require_subs=["en"])
    file = {
        "sourceService": "NF",
        "mediaInfo": {
            "resolution": "1920x1080",
            "videoCodec": "HEVC",
            "videoBitrate": 5000000,
            "videoDynamicRangeType": "HDR10",
            "subtitleStreams": [{"language": "en"}],
            "audioStreams": [{"language": "es", "codec": "EC3", "channels": "5.1", "atmos": False, "isOriginal": True}],
        },
    }
    selected = profiles.select(ladder, "NF", listing()).public()
    current = profiles.disk(ladder, file)
    assert profiles.compare(ladder, current, selected)["upgrade"] == "audio"
    ladder["profile"]["min_gain"] = 1
    assert not profiles.compare(ladder, current, selected)["upgrade"]
    file["mediaInfo"]["audioStreams"].append(
        {"language": "fr", "codec": "EC3", "channels": "5.1", "atmos": False, "isOriginal": False}
    )
    file["mediaInfo"]["subtitleStreams"] = [{"language": "de"}]
    assert profiles.compare(ladder, profiles.disk(ladder, file), selected)["upgrade"] == "quality"
    file["mediaInfo"]["subtitleStreams"] = None
    assert not profiles.compare(ladder, profiles.disk(ladder, file), selected)["upgrade"]


def test_manual_language_choices_override_preferences_but_keep_profile_requirements():
    from downstream.web import profiles

    cfg = config_for()
    cfg["settings"].update(audio_accept="de", subs_accept="it")
    ladder = movies.movie_ladder({}, cfg)
    page = {"service": "NF"}
    assert profiles.select(ladder, "NF", listing(), {}, sync.profile_source(page, cfg)).reasons
    manual = sync.with_options(page, {"bypass_ladder": True, "options": {"--a-lang": "fr", "--s-lang": "en"}})
    source = sync.profile_source(manual, cfg)
    req = {"a_lang": ["fr"], "s_lang": ["en"]}
    assert profiles.select(ladder, "NF", listing(), req, source).score == 900
    ladder["profile"]["require_subs"] = ["it"]
    assert profiles.select(ladder, "NF", listing(), req, source).reasons == ["Required subtitles unavailable"]


def test_library_hdr_range_aliases_preserve_unknowns_and_hdr10_plus():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    for alias, expected in (("HDR", "HDR10"), ("PQ", "HDR10"), ("HDR10P", "HDR10P"), ("HDR10+", "HDR10P"), ("", "")):
        result = profiles.disk(ladder, {"mediaInfo": {"videoDynamicRangeType": alias}})
        assert result["parts"][0]["video"]["range"] == expected


def test_all_and_inherited_audio_languages_survive_queue_selection():
    ladder = movies.movie_ladder({}, config_for())
    parts = listing()
    for code in ("en", "fr-CA"):
        parts[0]["audio"].append({**parts[0]["audio"][0], "language": code, "is_original": False})
    all_codes = {"fr", "fr-CA", "en"}
    for params, expected in [
        ({"a_lang": movies.movie_languages({"movie_audio": "all"}, "audio")}, all_codes),
        ({"lang": ["best"]}, all_codes),
        ({"a_lang": ["all", "-en"]}, {"fr", "fr-CA"}),
        ({"lang": ["fr", "en"]}, {"fr", "en"}),
        ({"lang": ["all"], "a_lang": ["en"]}, {"en"}),
    ]:
        sync.apply_ladder_tracks({"service": "NF"}, params, ladder, parts)
        assert set(params["a_lang"]) == expected
        assert params["exact_lang"]


def test_independent_track_scoring_keeps_the_full_decision_and_stamp():
    from downstream.web import profiles

    ladder = movies.movie_ladder({}, config_for())
    parts = listing()
    parts[0]["video"].extend(listing(9000, "HDR10P")[0]["video"])
    parts[0]["audio"].append({**parts[0]["audio"][0], "language": "en", "atmos": True})
    fast = profiles.select(ladder, "NF", parts).public("listing")
    # A non-matching rejection requires checking every combination without changing the result.
    ladder["_rules"].append({"name": "Other service", "field": "service", "value": "AMZN", "reject": True})
    assert profiles.select(ladder, "NF", parts).public("listing") == fast
    assert fast["score"] == 1850
