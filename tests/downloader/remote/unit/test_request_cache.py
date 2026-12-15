"""List and search requests on a --remote-only server run on a per-request cache directory.

The directory holds only what the client sent, goes back to the client when it logged in
itself, and is always removed when the request ends.
"""

import asyncio
import base64
import json
import types
import zlib

import click
import pytest

from downstream.downloader.core.api import (
    auth_policy,
    key_policy,
    service_launch,
    service_options,
    session_handlers,
    session_licensing,
)
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.stats import stats
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.config import config
from downstream.downloader.core.engine import EmbeddedEngine
from downstream.downloader.core.services import Services


class _CacheService:
    fail_titles = False

    def __init__(self, ctx, title):
        self.seen = _CacheService.seen
        self.seen["parent_params"] = ctx.parent.params
        self.cache = Cacher("EXAMPLE")

    def authenticate(self, cookies, credential):
        self.seen["seeded"] = self.cache.get("tokens").data
        self.seen["cache_dir"] = self.cache.get("tokens").path.parent
        self.cache.get("tokens").set("new")
        self.cache.get("titles_abc").set("titles")

    def get_titles(self):
        if self.fail_titles:
            raise RuntimeError("boom")
        return []

    def search(self):
        return iter(())


@pytest.fixture
def seen(tmp_path, monkeypatch):
    import types

    _CacheService.seen = {}
    _CacheService.fail_titles = False

    @click.command()
    @click.argument("title")
    @click.pass_context
    def cli(ctx, **kwargs):
        return _CacheService(ctx, **kwargs)

    module = types.SimpleNamespace(cli=cli)
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    monkeypatch.setattr(stats, "mode", "remote_only")
    monkeypatch.setattr(auth_policy, "validate_service", lambda tag, policy=None: tag)
    monkeypatch.setattr(key_policy, "load_service_config", lambda service: {})
    monkeypatch.setattr(auth_policy, "resolve_handler_proxy", lambda *args: (None, []))
    monkeypatch.setattr(auth_policy, "resolve_server_account", lambda *args: None)
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *args: None)
    monkeypatch.setattr(Services, "load", staticmethod(lambda service: module))
    monkeypatch.setattr("downstream.downloader.core.login.get_cookie_jar", lambda service, profile: None)
    monkeypatch.setattr("downstream.downloader.core.login.get_credentials", lambda service, profile: None)
    return _CacheService.seen


def client_cache(tmp_path, value):
    Cacher("SRC").get("tokens").set(value)
    text = (tmp_path / "SRC" / "tokens.json").read_bytes()
    return {"tokens": base64.b64encode(zlib.compress(text)).decode("ascii")}


def request_dirs(tmp_path):
    return list((tmp_path / "_requests").rglob("*")) if (tmp_path / "_requests").exists() else []


CREDENTIALS = {"credentials": {"username": "a@example.com", "password": "pw"}}


@pytest.mark.asyncio
async def test_seeded_cache_is_read_and_returned_then_removed(seen, tmp_path):
    body = (
        await EmbeddedEngine().catalogue.list_titles("EXAMPLE", "t", options={"cache": client_cache(tmp_path, "old")})
    ).to_dict()

    assert seen["seeded"] == "old"
    assert seen["cache_dir"].is_relative_to(tmp_path / "_requests")
    assert set(body["cache"]) == {"tokens"}
    returned = json.loads(zlib.decompress(base64.b64decode(body["cache"]["tokens"])))
    assert returned["data"] == "new"
    assert not seen["cache_dir"].exists()
    assert not request_dirs(tmp_path)


@pytest.mark.asyncio
async def test_search_returns_cache_to_a_client_with_credentials(seen, tmp_path):
    body = (await EmbeddedEngine().catalogue.search("EXAMPLE", "q", options=CREDENTIALS)).to_dict()
    assert body["count"] == 0
    assert set(body["cache"]) == {"tokens"}
    assert not request_dirs(tmp_path)


@pytest.mark.asyncio
async def test_no_cache_returned_without_client_login(seen, tmp_path):
    body = (await EmbeddedEngine().catalogue.search("EXAMPLE", "q")).to_dict()
    assert "cache" not in body
    assert seen["cache_dir"].is_relative_to(tmp_path / "_requests")
    assert not request_dirs(tmp_path)


@pytest.mark.asyncio
async def test_cache_dir_removed_on_error(seen, tmp_path):
    _CacheService.fail_titles = True
    with pytest.raises(APIError) as exc:
        await EmbeddedEngine().catalogue.list_tracks("EXAMPLE", "t", options=CREDENTIALS)
    assert exc.value.http_status >= 400
    assert seen["cache_dir"].is_relative_to(tmp_path / "_requests")
    assert not request_dirs(tmp_path)


@pytest.mark.asyncio
async def test_search_answers_a_service_sys_exit_with_an_error(seen, tmp_path, monkeypatch):
    def search(self):
        raise SystemExit(1)

    monkeypatch.setattr(_CacheService, "search", search)
    with pytest.raises(APIError) as exc:
        await EmbeddedEngine().catalogue.search("EXAMPLE", "q")
    assert exc.value.error_code.value == "SERVICE_ERROR"
    assert not request_dirs(tmp_path)


@pytest.mark.asyncio
async def test_invalid_client_cache_still_removes_the_dir(seen, tmp_path):
    with pytest.raises(APIError):
        await EmbeddedEngine().catalogue.search("EXAMPLE", "q", options={"cache": {"tokens": 1}})
    assert not request_dirs(tmp_path)


@pytest.mark.asyncio
async def test_server_account_uses_its_own_cache_and_returns_none(seen, tmp_path, monkeypatch):
    monkeypatch.setattr(auth_policy, "resolve_server_account", lambda *args: "acct")
    monkeypatch.setattr(auth_policy, "server_account_cookies", lambda *args: None)
    opts = {"cache": client_cache(tmp_path, "old"), **CREDENTIALS}
    body = (await EmbeddedEngine().catalogue.search("EXAMPLE", "q", options=opts)).to_dict()

    assert "cache" not in body
    assert not seen["seeded"]
    assert seen["cache_dir"] == tmp_path / "_accounts" / "EXAMPLE" / "acct"
    assert not (tmp_path / "_requests").exists()


@pytest.mark.asyncio
async def test_anonymous_search_skips_the_login_and_keeps_the_account_cache(seen, tmp_path, monkeypatch):
    def search(self):
        seen["search_cache_dir"] = self.cache.get("tokens").path.parent
        return iter(())

    def no_login_material(*args):
        raise AssertionError("an anonymous search must not read login material")

    Services.load("EXAMPLE").ANONYMOUS_SEARCH = True
    monkeypatch.setattr(_CacheService, "search", search)
    monkeypatch.setattr(auth_policy, "resolve_server_account", lambda *args: "acct")
    monkeypatch.setattr(service_launch, "server_login_material", no_login_material)
    body = (await EmbeddedEngine().catalogue.search("EXAMPLE", "q", options=CREDENTIALS)).to_dict()

    assert body["results"] == []
    assert "seeded" not in seen
    assert seen["parent_params"]["cookies_supplied"] is False
    assert seen["search_cache_dir"] == tmp_path / "_accounts" / "EXAMPLE" / "acct"


@pytest.mark.asyncio
async def test_full_mode_keeps_the_server_cache(seen, tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "mode", "full")
    opts = {"cache": client_cache(tmp_path, "old"), **CREDENTIALS}
    body = (await EmbeddedEngine().catalogue.search("EXAMPLE", "q", options=opts)).to_dict()

    assert "cache" not in body
    assert not seen["seeded"]
    assert seen["cache_dir"] == tmp_path / "EXAMPLE"
    assert not (tmp_path / "_requests").exists()


@pytest.mark.asyncio
async def test_list_tracks_service_sees_dl_params(seen):
    from downstream.downloader.core.tracks import Audio

    with pytest.raises(APIError):
        await EmbeddedEngine().catalogue.list_tracks(
            "EXAMPLE", "t", options={"dl_params": {"a_lang": ["es-419"], "acodec": ["ddp"]}}
        )
    assert seen["parent_params"]["a_lang"] == ["es-419"]
    assert seen["parent_params"]["acodec"] == [Audio.Codec.EC3]
    assert "dl_params" in service_options.LIST_HANDLER_TRANSPORT_KEYS


@pytest.mark.asyncio
async def test_samples_answers_a_service_exit_in_decrypts_samples(monkeypatch):
    class Service:
        def decrypts_samples(self, track):
            raise SystemExit(1)

    session = types.SimpleNamespace(
        tracks={"t": object()}, service_instance=Service(), service_tag="EXAMPLE", lock=asyncio.Lock()
    )

    async def get_session(session_id, policy=None):
        return session

    monkeypatch.setattr(session_handlers, "get_validated_session", get_session)
    monkeypatch.setattr(session_handlers, "require_authenticated", lambda s: None)
    with pytest.raises(APIError) as e:
        await session_licensing.session_samples_handler("sid", "t", "1", b"")
    assert e.value.error_code.value == "SERVICE_ERROR"
