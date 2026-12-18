"""Canary Backup/Restore & Secret Redaction tests for Phase 4 (#57).

Plants unique synthetic sentinel values across every credential surface (CDM files, cookies,
UI auth/API keys, current and obsolete Sonarr keys, Radarr key, TMDB key, offsite S3/WebDAV creds & passphrase,
after_download_url, Apprise notification targets/webhooks, and proxy credentials) and verifies:
1. Manual (/api/backup), scheduled (make_backup), and offsite (send_offsite) exports contain
   ZERO sentinels.
2. /api/restore cannot overwrite downstream.yaml, WVDs, PRDs, or Cookies, and preserves all
   current local secrets when restoring a redacted backup.
"""

from __future__ import annotations

import importlib
import secrets
from pathlib import Path
from typing import Any

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer


def _make_canary_sentinels() -> dict[str, str]:
    """Generate unique synthetic test sentinels at runtime so no static secret patterns exist in source."""
    names = (
        "ui_password_secret",
        "ui_session_secret",
        "ui_api_key_hash",
        "sonarr_api_key",
        "extra_sonarr_key",
        "radarr_api_key",
        "worker_api_key",
        "tmdb_api_key",
        "downloader_api_key",
        "offsite_user",
        "offsite_secret",
        "offsite_passphrase",
        "after_download_url",
        "apprise_target",
        "discord_webhook",
        "default_proxy_cred",
        "service_proxy_cred",
        "series_proxy_cred",
        "fallback_proxy_cred",
        "movie_proxy_cred",
        "controld_token",
        "engine_yaml_secret",
        "wvd_cdm_secret",
        "cookie_secret",
    )
    return {name: f"canary-{name}-{secrets.token_hex(6)}" for name in names}


CANARY_SENTINELS: dict[str, str] = _make_canary_sentinels()


def _reload_web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path / "data"))
    import downstream.web.sync as sync_mod
    import downstream.web.web as web_mod

    importlib.reload(sync_mod)
    return importlib.reload(web_mod)


async def test_canary_backups_export_zero_secrets_and_restore_preserves_local_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)

    # Plant engine config, CDM, and Cookie files in separate config dir.
    cfg_dir = tmp_path / "engine_config"
    wvds_dir = cfg_dir / "WVDs"
    cookies_dir = cfg_dir / "Cookies"
    wvds_dir.mkdir(parents=True)
    cookies_dir.mkdir(parents=True)

    engine_yaml = cfg_dir / "downstream.yaml"
    engine_yaml_content = f"serve:\n  api_secret: {CANARY_SENTINELS['engine_yaml_secret']}\n"
    engine_yaml.write_text(engine_yaml_content, encoding="utf-8")

    wvd_file = wvds_dir / "canary.wvd"
    wvd_bytes = b"WVD\x02\x02\x01" + CANARY_SENTINELS["wvd_cdm_secret"].encode("utf-8")
    wvd_file.write_bytes(wvd_bytes)

    cookie_file = cookies_dir / "NF.txt"
    cookie_content = (
        f"# Netscape HTTP Cookie File\n.netflix.com\tTRUE\t/\tTRUE\t0\tNetflixId\t{CANARY_SENTINELS['cookie_secret']}\n"
    )
    cookie_file.write_text(cookie_content, encoding="utf-8")

    password = CANARY_SENTINELS["ui_password_secret"]
    auth_block = {
        "password": web_mod.hash_password(password),
        "secret": CANARY_SENTINELS["ui_session_secret"],
        "api_key": CANARY_SENTINELS["ui_api_key_hash"],
    }
    seeded_config = {
        **web_mod.read_config(),
        "auth": auth_block,
        "settings": {
            "sonarr_url": "http://sonarr.lan:8989",
            "sonarr_api_key": CANARY_SENTINELS["sonarr_api_key"],
            "radarr_url": "http://radarr.lan:7878",
            "radarr_api_key": CANARY_SENTINELS["radarr_api_key"],
            "sonarrs": [
                {
                    "name": "sonarr-4k",
                    "url": "http://sonarr-4k.lan:8989",
                    "api_key": CANARY_SENTINELS["extra_sonarr_key"],
                    "quality_ladder": "1080p",
                }
            ],
            "workers": [
                {
                    "name": "eu-worker",
                    "url": "http://worker-eu.invalid:8786",
                    "api_key": CANARY_SENTINELS["worker_api_key"],
                    "downloads": "/downloads",
                    "enabled": True,
                    "max_concurrent": 2,
                }
            ],
            "tmdb_api_key": CANARY_SENTINELS["tmdb_api_key"],
            "downloader_api_key": CANARY_SENTINELS["downloader_api_key"],
            "backup_every_days": 1,
            "backup_keep": 7,
            "backup_remote": "s3",
            "backup_remote_url": "https://s3.example.invalid",
            "backup_remote_bucket": "backups",
            "backup_remote_user": CANARY_SENTINELS["offsite_user"],
            "backup_remote_secret": CANARY_SENTINELS["offsite_secret"],
            "backup_passphrase": CANARY_SENTINELS["offsite_passphrase"],
            "after_download_url": f"https://hook.example.invalid/done?token={CANARY_SENTINELS['after_download_url']}",
        },
        "notifications": {
            "enabled": True,
            "targets": [{"url": f"discord://{CANARY_SENTINELS['apprise_target']}", "levels": ["error"]}],
            "discord_webhook": f"https://discord.example.invalid/api/webhooks/{CANARY_SENTINELS['discord_webhook']}",
        },
        "defaults": {
            "--proxy": f"http://alice:{CANARY_SENTINELS['default_proxy_cred']}@at@proxy.example.invalid:8080",
            "--quality": "1080",
        },
        "service_defaults": {
            "NF": {
                "options": {
                    "--proxy": f"controld://{CANARY_SENTINELS['controld_token']}@dns.controld.com",
                }
            }
        },
        "series": {
            12345: {
                "service": "NF",
                "title": "https://www.netflix.com/title/80000001",
                "options": {
                    "--proxy": f"http://carol:{CANARY_SENTINELS['series_proxy_cred']}@show-proxy.example.invalid:3128",
                },
                "fallback": {
                    "service": "STAN",
                    "title": "https://www.stan.com.au/watch/1",
                    "service_options": {
                        "--proxy": f"socks5://dave:{CANARY_SENTINELS['fallback_proxy_cred']}@fb-proxy.example.invalid:1080",
                    },
                },
            }
        },
        "movies": {
            603: {
                "service": "NF",
                "title": "https://www.netflix.com/title/20557937",
                "options": {
                    "--proxy": f"http://erin:{CANARY_SENTINELS['movie_proxy_cred']}@film-proxy.example.invalid:3128",
                },
            }
        },
    }
    web_mod.write_config(seeded_config)

    def _assert_zero_canaries(blob: str, source: str) -> None:
        for name, sentinel in CANARY_SENTINELS.items():
            assert sentinel not in blob, f"Canary secret {name!r} leaked into {source}!"

    # 1. Manual backup (/api/backup).
    async with TestClient(TestServer(web_mod.app)) as client:
        h = {"X-DownStream": "1"}
        assert (await client.post("/api/login", json={"password": password}, headers=h)).status == 200
        page = (await (await client.get("/api/ui/config", headers=h)).json())["config"]
        assert page["settings"]["sonarr_api_key_set"]
        assert "sonarrs" not in page["settings"]
        assert CANARY_SENTINELS["extra_sonarr_key"] not in str(page)
        r_manual = await client.post("/api/backup", json={"password": password}, headers=h)
        assert r_manual.status == 200
        manual_text = (await r_manual.json())["text"]
        _assert_zero_canaries(manual_text, "manual /api/backup")
        parsed = yaml.safe_load(manual_text)
        assert "sonarrs" not in parsed["settings"]
        backed_up = parsed["movies"][603]  # the movie's setup travels, its credentials never
        assert backed_up["options"]["--proxy"] == "http://film-proxy.example.invalid:3128"

        # 2. Scheduled backup (make_backup, or the startup watch_backups file if just written).
        scheduled_path = web_mod.make_backup() or (web_mod.saved_backups()[0] if web_mod.saved_backups() else None)
        assert scheduled_path is not None and scheduled_path.is_file()
        scheduled_text = scheduled_path.read_text(encoding="utf-8")
        _assert_zero_canaries(scheduled_text, "scheduled make_backup()")

        # 3. Offsite backup (send_offsite): verify plaintext passed into offsite.send has zero canaries.
        offsite_captured: list[str] = []

        def fake_offsite_send(_settings: dict, name: str, text: str) -> str:
            offsite_captured.append(text)
            return name

        monkeypatch.setattr(web_mod.offsite, "send", fake_offsite_send)
        sent = web_mod.send_offsite("downstream-test.yaml", web_mod.backup_text(web_mod.read_config()))
        assert sent["ok"] is True
        assert len(offsite_captured) == 1
        _assert_zero_canaries(offsite_captured[0], "offsite send_offsite()")

        # 4. Restore modified redacted backup: non-secret changes apply, current local secrets preserved,
        # and engine files (downstream.yaml, WVDs, Cookies) are completely untouched.
        parsed["series"][67890] = {"service": "STAN", "title": "https://www.stan.com.au/watch/show"}
        parsed["movies"][604] = {"service": "NF", "title": "https://www.netflix.com/title/604"}
        r_restore = await client.post(
            "/api/restore",
            json={"password": password, "text": yaml.safe_dump(parsed)},
            headers=h,
        )
        assert r_restore.status == 200, await r_restore.text()

    after = web_mod.read_config()
    assert 67890 in after["series"] and 604 in after["movies"]
    assert CANARY_SENTINELS["movie_proxy_cred"] in after["movies"][603]["options"]["--proxy"]
    assert after["auth"] == auth_block
    assert after["settings"]["sonarr_api_key"] == CANARY_SENTINELS["sonarr_api_key"]
    assert "sonarrs" not in after["settings"]
    assert after["settings"]["radarr_api_key"] == CANARY_SENTINELS["radarr_api_key"]
    assert after["settings"]["workers"][0]["api_key"] == CANARY_SENTINELS["worker_api_key"]
    assert after["settings"]["tmdb_api_key"] == CANARY_SENTINELS["tmdb_api_key"]
    assert after["settings"]["backup_remote_user"] == CANARY_SENTINELS["offsite_user"]
    assert after["settings"]["backup_remote_secret"] == CANARY_SENTINELS["offsite_secret"]
    assert after["settings"]["backup_passphrase"] == CANARY_SENTINELS["offsite_passphrase"]
    assert CANARY_SENTINELS["after_download_url"] in after["settings"]["after_download_url"]
    assert after["notifications"]["targets"] == seeded_config["notifications"]["targets"]
    assert CANARY_SENTINELS["discord_webhook"] in after["notifications"]["discord_webhook"]
    assert CANARY_SENTINELS["default_proxy_cred"] in after["defaults"]["--proxy"]
    assert CANARY_SENTINELS["controld_token"] in after["service_defaults"]["NF"]["options"]["--proxy"]
    assert CANARY_SENTINELS["series_proxy_cred"] in after["series"][12345]["options"]["--proxy"]
    assert CANARY_SENTINELS["fallback_proxy_cred"] in after["series"][12345]["fallback"]["service_options"]["--proxy"]

    # 5. URL-redirect guard: restoring a backup that changes an integration address
    # must NEVER carry local API keys onto the attacker/new URL, while BEFORE_RESTORE keeps the
    # original private credentials intact for local rollback.
    evil_parsed = yaml.safe_load(manual_text)
    evil_parsed["settings"]["sonarr_url"] = "http://evil-sonarr.invalid:8989"
    evil_parsed["settings"]["radarr_url"] = "http://evil-radarr.invalid:7878"
    evil_parsed["settings"]["workers"][0]["url"] = "http://evil-worker.invalid:8786"
    merged_evil = web_mod._merge_preserved_secrets(evil_parsed, after)
    assert not merged_evil["settings"].get("sonarr_api_key")
    assert not merged_evil["settings"].get("radarr_api_key")
    assert not merged_evil["settings"]["workers"][0].get("api_key")

    async with TestClient(TestServer(web_mod.app)) as client:
        h = {"X-DownStream": "1"}
        assert (await client.post("/api/login", json={"password": password}, headers=h)).status == 200
        # Nullable settings / notifications sections in a backup must not raise AttributeError (500).
        r_null = await client.post(
            "/api/restore",
            json={"password": password, "text": "settings: null\nnotifications: null\nseries: {}\n"},
            headers=h,
        )
        assert r_null.status == 200, await r_null.text()
        assert web_mod.read_config()["settings"]["sonarr_api_key"] == CANARY_SENTINELS["sonarr_api_key"]
        # Private BEFORE_RESTORE rollback copy preserves prior Sonarr key (excludes auth).
        r_url_change = await client.post(
            "/api/restore",
            json={"password": password, "text": yaml.safe_dump(evil_parsed)},
            headers=h,
        )
        assert r_url_change.status == 200, await r_url_change.text()
        assert not web_mod.read_config()["settings"].get("sonarr_api_key")
        assert not web_mod.read_config()["settings"].get("radarr_api_key")
        rollback_doc = yaml.safe_load(web_mod.BEFORE_RESTORE.read_text(encoding="utf-8"))
        assert "auth" not in rollback_doc
        assert rollback_doc["settings"]["sonarr_api_key"] == CANARY_SENTINELS["sonarr_api_key"]
        assert rollback_doc["settings"]["radarr_api_key"] == CANARY_SENTINELS["radarr_api_key"]

    # Engine config, CDM, and cookie files must be untouched.
    assert engine_yaml.read_text(encoding="utf-8") == engine_yaml_content
    assert wvd_file.read_bytes() == wvd_bytes
    assert cookie_file.read_text(encoding="utf-8") == cookie_content


async def test_the_page_sees_a_movies_proxy_masked_and_a_save_keeps_the_movies_unmasked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    password = CANARY_SENTINELS["ui_password_secret"]
    proxy = f"http://erin:{CANARY_SENTINELS['movie_proxy_cred']}@film-proxy.example.invalid:3128"
    movies = {603: {"service": "NF", "title": "https://www.netflix.com/title/20557937", "options": {"--proxy": proxy}}}
    web_mod.write_config(
        {
            **web_mod.read_config(),
            "auth": {"password": web_mod.hash_password(password), "secret": CANARY_SENTINELS["ui_session_secret"]},
            "movies": movies,
        }
    )
    import ruamel.yaml

    def unreadable(*a, **kw):  # a config.yaml the comment-keeping writer can't read: written plainly instead
        raise ruamel.yaml.YAMLError("unreadable")

    monkeypatch.setattr(ruamel.yaml.YAML, "load", unreadable)
    async with TestClient(TestServer(web_mod.app)) as client:
        h = {"X-DownStream": "1"}
        assert (await client.post("/api/login", json={"password": password}, headers=h)).status == 200
        public = (await (await client.get("/api/ui/config", headers=h)).json())["config"]
        assert CANARY_SENTINELS["movie_proxy_cred"] not in str(public)  # the movie's proxy masked, as a series' is
        assert public["movies"]["603"]["options"]["--proxy"] == "http://•••@film-proxy.example.invalid:3128"
        body = {
            **public,
            "defaults": {"--quality": "1080"},
            "changed": ["defaults"],
            "base": {"defaults": public["versions"]["defaults"]},
        }
        reply = await client.put("/api/ui/config", json=body, headers=h)
        assert reply.status == 200, await reply.text()
    assert web_mod.read_config()["movies"] == movies
