"""#168: the installable app (manifest, icons, a push-only service worker), Web Push on and off and revoked with the
session secret, notification destinations kept through a save while the page only ever sees them masked, and the inbox."""

import asyncio
import importlib
import json
import secrets
import socket
import struct
import time
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

PAGE = {"X-DownStream": "1"}
SECRET_WORD = "correct-horse-battery"  # the sign-in's
TELEGRAM = "tgram://123456:AAH-secret-token/987654"
DEVICE = {"endpoint": "https://push.example/this-device", "keys": {"p256dh": "k", "auth": "a"}}


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync
    import downstream.web.web

    importlib.reload(downstream.web.sync)
    module = importlib.reload(downstream.web.web)
    auth = {"password": module.hash_password(SECRET_WORD), "secret": secrets.token_hex(16)}
    module.write_config({**module.read_config(), "auth": auth})
    return module


def run(web, steps):
    async def go():
        async with TestClient(TestServer(web.app)) as client:
            return await steps(client)

    return asyncio.run(go())


async def signed_in(client):
    r = await client.post("/api/login", json={"password": SECRET_WORD}, headers=PAGE)
    assert r.status == 200, await r.text()


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_the_app_installs_before_sign_in_and_its_worker_caches_nothing(web):
    async def steps(client):
        got = {}
        for path in ("/", "/manifest.webmanifest", "/icon-192.png", "/icon-512.png", "/sw.js"):
            r = await client.get(path)
            got[path] = (r.status, r.headers["Content-Type"], r.headers.get("Cache-Control"), await r.read())
        return got

    got = run(web, steps)
    assert {path: status for path, (status, *_) in got.items()} == dict.fromkeys(got, 200)  # all public
    page = got["/"][3].decode()
    assert '<link rel="manifest" href="/manifest.webmanifest">' in page
    assert '<meta name="apple-mobile-web-app-capable" content="yes">' in page and 'name="theme-color"' in page
    status, kind, _, body = got["/manifest.webmanifest"]
    assert kind.startswith("application/manifest+json")
    manifest = json.loads(body)
    assert {k: manifest[k] for k in ("name", "short_name", "start_url", "scope", "display")} == {
        "name": "DownStream",
        "short_name": "DownStream",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
    }
    assert {(i["src"], i["sizes"]) for i in manifest["icons"]} == {
        ("/icon-192.png", "192x192"),
        ("/icon-512.png", "512x512"),
    }
    assert png_size(got["/icon-192.png"][3]) == (192, 192) and png_size(got["/icon-512.png"][3]) == (512, 512)
    _, kind, cache, worker = got["/sw.js"]
    worker = worker.decode()
    assert kind.startswith("text/javascript") and cache == "no-cache"  # a browser holding the retired one revalidates
    assert "addEventListener('push'" in worker and "addEventListener('notificationclick'" in worker
    assert "skipWaiting" in worker and "clients.claim" in worker and "unregister" not in worker
    assert "'fetch'" not in worker and "caches" not in worker  # no API answer, page or data is ever cached
    assert got["/icon-192.png"][2] == "max-age=86400"


def test_push_is_on_off_and_revoked_with_a_new_password_or_signing_out_other_devices(web):
    async def subscribed(client):
        r = await client.post("/api/push/status", json={"endpoint": DEVICE["endpoint"]}, headers=PAGE)
        assert r.status == 200, await r.text()
        return (await r.json())["subscribed"]

    async def subscribe(client):
        r = await client.post("/api/push/subscribe", json={"subscription": DEVICE, "label": "iPhone"}, headers=PAGE)
        assert (r.status, await r.json()) == (200, {"devices": 1})

    async def steps(client):
        seen = []
        assert (await client.get("/api/push/key", headers=PAGE)).status == 401
        assert (
            await client.post("/api/push/status", json={"endpoint": DEVICE["endpoint"]}, headers=PAGE)
        ).status == 401
        await signed_in(client)
        r = await client.get("/api/push/key", headers=PAGE)
        assert r.status == 200, await r.text()
        key_body = await r.json()
        assert key_body["key"] and key_body["devices"] == 0
        seen.append(await subscribed(client))
        await subscribe(client)
        seen.append(await subscribed(client))
        r = await client.post("/api/push/unsubscribe", json={"endpoint": DEVICE["endpoint"]}, headers=PAGE)
        assert (r.status, await r.json()) == (200, {"devices": 0})
        seen.append(await subscribed(client))
        await subscribe(client)
        assert (await client.post("/api/logout-others", headers=PAGE)).status == 200
        seen.append(await subscribed(client))  # this session kept, every device's push gone
        await subscribe(client)
        new = {"current": SECRET_WORD, "new": "another-horse-battery"}
        assert (await client.post("/api/password", json=new, headers=PAGE)).status == 200
        seen.append(await subscribed(client))
        return seen

    assert run(web, steps) == [False, True, False, False, False]
    assert web.sonarr_sync.PUSH.subscriptions() == []


def test_a_saved_destination_stays_whole_while_the_page_sees_it_masked(web, monkeypatch):
    web.write_config({**web.read_config(), "notifications": {"targets": [{"url": TELEGRAM, "levels": ["error"]}]}})
    sent = []
    monkeypatch.setattr(web.sonarr_sync, "send_to", lambda url, *a, **kw: sent.append(url) or "")

    async def steps(client):
        await signed_in(client)
        config = (await (await client.get("/api/ui/config", headers=PAGE)).json())["config"]
        masked = config["notifications"]["targets"][0]["url"]
        edit = {
            **config["notifications"],
            "targets": [*config["notifications"]["targets"], {"url": "json://localhost/hook", "levels": ["success"]}],
            "warning": False,
            "quiet": {"from": "23:00", "to": "07:00"},
            "events": {"disk": False},
        }
        body = {"changed": ["notifications"], "base": config["versions"], "notifications": edit}
        r = await client.put("/api/ui/config", json=body, headers=PAGE)
        assert r.status == 200, await r.text()
        saved = (await r.json())["notifications"]
        test = await client.post("/api/notifications/test", json={"urls": [masked]}, headers=PAGE)
        assert test.status == 200, await test.text()
        return masked, saved, await test.json()

    masked, saved, tested = run(web, steps)
    assert "secret-token" not in masked and masked.startswith("tgram://")
    assert "secret-token" not in json.dumps(saved) and saved["targets"][0]["url"] == masked
    kept = web.read_config()["notifications"]
    assert kept["targets"] == [
        {"url": TELEGRAM, "levels": ["error"]},
        {"url": "json://localhost/hook", "levels": ["success"]},
    ]
    assert (kept["warning"], kept["quiet"], kept["events"]["disk"], kept["events"]["down"]) == (
        False,
        {"from": "23:00", "to": "07:00"},
        False,
        True,
    )
    assert sent == [TELEGRAM] and tested == {"results": [{"ok": True, "error": ""}]}


def test_the_inbox_counts_unread_marks_read_and_clears_all_but_what_waits(web):
    web.sonarr_sync.inbox_add("success", "Downloaded: Harbor Lights S01E01", "Aired yesterday")
    web.sonarr_sync.inbox_add(
        "warning", "ATVP asks you something", "Enter the code", action={"kind": "input", "id": "q1", "run": "r1"}
    )

    async def steps(client):
        await signed_in(client)
        unread = [(await (await client.get("/api/counts", headers=PAGE)).json())["unread"]]
        read = await (await client.post("/api/inbox/read", headers=PAGE)).json()
        unread.append((await (await client.get("/api/counts", headers=PAGE)).json())["unread"])
        cleared = await (await client.post("/api/inbox/clear", headers=PAGE)).json()
        return unread, read, cleared

    unread, read, cleared = run(web, steps)
    assert unread == [2, 0] and read["unread"] == 0 and len(read["items"]) == 2
    assert [i["title"] for i in cleared["items"]] == ["ATVP asks you something"]  # the question still waits


def test_single_device_logout_unsubscribes_only_caller_and_requires_login(web):
    other = {"endpoint": "https://push.example/other-device", "keys": {"p256dh": "k", "auth": "a"}}
    web.sonarr_sync.PUSH.subscribe(DEVICE, "This Phone")
    web.sonarr_sync.PUSH.subscribe(other, "Tablet")

    async def steps(client):
        r = await client.post("/api/logout", json={"endpoint": other["endpoint"]}, headers=PAGE)
        assert r.status == 200
        assert len(web.sonarr_sync.PUSH.subscriptions()) == 2  # unauthenticated logout must never remove devices
        await signed_in(client)
        r = await client.post("/api/logout", json={"endpoint": DEVICE["endpoint"]}, headers=PAGE)
        assert r.status == 200
        assert [s["endpoint"] for s in web.sonarr_sync.PUSH.subscriptions()] == [other["endpoint"]]

    run(web, steps)


def test_a_signed_in_page_cannot_subscribe_a_local_address(web):
    # #187: the endpoint is the page's to give, so it must not point the server's own posts at its network
    metadata = {"endpoint": "https://169.254.169.254/latest/meta-data/", "keys": {"p256dh": "k", "auth": "a"}}

    async def steps(client):
        await signed_in(client)
        r = await client.post("/api/push/subscribe", json={"subscription": metadata}, headers=PAGE)
        return r.status, await r.text()

    assert run(web, steps) == (400, "169.254.169.254 is not a public address")
    assert web.sonarr_sync.PUSH.subscriptions() == []


def test_subscribe_resolves_the_endpoint_outside_the_config_lock(web, monkeypatch):
    # #187: a slow resolver must not hold up a Save; the sign-in check and the write stay under the lock
    resolved, saved = [], []
    real_lookup, real_save, push = socket.getaddrinfo, web.sonarr_sync.PUSH._save, web.sonarr_sync.PUSH

    def getaddrinfo(host, *args, **kwargs):
        if host == "push.example":
            resolved.append(web.CONFIG_LOCK.locked())
        return real_lookup(host, *args, **kwargs)

    def save(subs):
        saved.append(web.CONFIG_LOCK.locked())
        real_save(subs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(push, "_save", save)

    async def steps(client):
        await signed_in(client)
        r = await client.post("/api/push/subscribe", json={"subscription": DEVICE}, headers=PAGE)
        return r.status, await r.json()

    assert run(web, steps) == (200, {"devices": 1})
    assert resolved == [False] and saved == [True]
    assert [s["endpoint"] for s in push.subscriptions()] == [DEVICE["endpoint"]]


def test_coordinator_password_change_and_logout_others_scope_push_revocation(web, tmp_path):
    alt_dir = tmp_path / "alt-coord"
    alt_secret_word = "distinct-coord-passphrase"
    coord = web.JobCoordinator(data_dir=alt_dir)
    alt_auth = {"password": web.hash_password(alt_secret_word), "secret": secrets.token_hex(16)}
    coord.config_store.write(
        {"auth": alt_auth, "settings": {}},
        writer=web.write_atomic,
        serializer=web._dump_config_preserving_comments,
    )
    web.sonarr_sync.PUSH.subscribe(DEVICE, "Default Phone")
    coord.push().subscribe({"endpoint": "https://push.example/alt-device", "keys": {"p256dh": "k", "auth": "a"}}, "Alt")

    async def go():
        async with TestClient(TestServer(web.build_app(coordinator=coord, register_loops=False))) as client:
            c1 = {web.SESSION_COOKIE: web.session_value(alt_auth)}
            r1 = await client.post("/api/logout-others", json={}, cookies=c1, headers=PAGE)
            assert r1.status == 200
            assert coord.push().subscriptions() == []
            assert len(web.sonarr_sync.PUSH.subscriptions()) == 1
            coord.push().subscribe(
                {"endpoint": "https://push.example/alt-device", "keys": {"p256dh": "k", "auth": "a"}}, "Alt"
            )
            c2 = {web.SESSION_COOKIE: web.session_value(coord.config_store.read_auth())}
            wrong = {"current": SECRET_WORD, "new": "another-horse-battery"}
            assert (await client.post("/api/password", json=wrong, cookies=c2, headers=PAGE)).status == 403
            assert len(coord.push().subscriptions()) == 1
            new = {"current": alt_secret_word, "new": "another-horse-battery"}
            assert (await client.post("/api/password", json=new, cookies=c2, headers=PAGE)).status == 200
            assert coord.push().subscriptions() == []
            assert len(web.sonarr_sync.PUSH.subscriptions()) == 1

    asyncio.run(go())


def test_coordinator_login_issues_session_signed_with_coordinator_secret(web, tmp_path):
    alt_dir = tmp_path / "alt-login"
    alt_secret_word = "distinct-coord-login"
    coord = web.JobCoordinator(data_dir=alt_dir)
    alt_auth = {"password": web.hash_password(alt_secret_word), "secret": secrets.token_hex(32)}
    coord.config_store.write(
        {"auth": alt_auth, "settings": {}},
        writer=web.write_atomic,
        serializer=web._dump_config_preserving_comments,
    )

    async def go():
        async with TestClient(TestServer(web.build_app(coordinator=coord, register_loops=False))) as alt_client:
            r = await alt_client.post("/api/login", json={"password": alt_secret_word}, headers=PAGE)
            assert r.status == 200
            cookie = r.cookies[web.SESSION_COOKIE].value
            assert (await alt_client.get("/api/counts", headers=PAGE)).status == 200
            assert (
                web.logged_in(
                    type("Req", (), {"cookies": {web.SESSION_COOKIE: cookie}, "headers": {}})(),
                    web.read_auth(),
                )
                is False
            )

    asyncio.run(go())


def test_inbox_clear_drops_expired_unfinished_actions(web):
    past = time.time() - 60
    future = time.time() + 3600
    web.sonarr_sync.inbox_add("success", "Done", "Imported")
    web.sonarr_sync.inbox_add(
        "warning",
        "Expired ask",
        "Too late",
        action={"kind": "input", "id": "exp", "run": "r-exp", "expires_at": past},
    )
    web.sonarr_sync.inbox_add(
        "warning",
        "Fresh ask",
        "Wait",
        action={"kind": "input", "id": "live", "run": "r-live", "expires_at": future},
    )

    async def steps(client):
        await signed_in(client)
        cleared = await (await client.post("/api/inbox/clear", headers=PAGE)).json()
        return cleared

    cleared = run(web, steps)
    assert [i["title"] for i in cleared["items"]] == ["Fresh ask"]


def test_push_revocation_failure_prevents_credential_change_and_subscribe_rechecks_session(web, tmp_path, monkeypatch):
    alt_dir = tmp_path / "alt-rev"
    alt_secret_word = "coord-rev-passphrase"
    coord = web.JobCoordinator(data_dir=alt_dir)
    alt_auth = {"password": web.hash_password(alt_secret_word), "secret": secrets.token_hex(16)}
    coord.config_store.write(
        {"auth": alt_auth, "settings": {}},
        writer=web.write_atomic,
        serializer=web._dump_config_preserving_comments,
    )

    def fail_unsubscribe_all():
        raise OSError("disk read-only")

    monkeypatch.setattr(coord.push(), "unsubscribe_all", fail_unsubscribe_all)

    async def go():
        async with TestClient(TestServer(web.build_app(coordinator=coord, register_loops=False))) as client:
            cookie = {web.SESSION_COOKIE: web.session_value(alt_auth)}
            r1 = await client.post("/api/logout-others", json={}, cookies=cookie, headers=PAGE)
            assert r1.status == 503
            r2 = await client.post(
                "/api/password",
                json={"current": alt_secret_word, "new": "another-horse-battery"},
                cookies=cookie,
                headers=PAGE,
            )
            assert r2.status == 503
            assert coord.config_store.read_auth() == alt_auth

            stale_cookie = {web.SESSION_COOKIE: web.session_value(alt_auth)}
            new_auth = {**alt_auth, "secret": secrets.token_hex(16)}
            coord.config_store.write(
                {"auth": new_auth, "settings": {}},
                writer=web.write_atomic,
                serializer=web._dump_config_preserving_comments,
            )
            fake_req = type(
                "Req",
                (),
                {
                    "app": {"coordinator": coord},
                    "cookies": stale_cookie,
                    "headers": PAGE,
                    "remote": "127.0.0.1",
                    "path": "/api/push/subscribe",
                    "json": AsyncMock(return_value={"subscription": DEVICE, "label": "Phone"}),
                },
            )()
            with pytest.raises(web.web.HTTPUnauthorized):
                await web.push_subscribe(fake_req)
            assert coord.push().subscriptions() == []

    asyncio.run(go())


def test_push_subscribe_allows_proxy_auth_even_with_stale_session_cookie(web, tmp_path):
    alt_dir = tmp_path / "alt-proxy-push"
    coord = web.JobCoordinator(data_dir=alt_dir)
    alt_auth = {"password": web.hash_password("proxy-coord-passphrase"), "secret": secrets.token_hex(16)}
    coord.config_store.write(
        {
            "auth": alt_auth,
            "settings": {"proxy_auth_header": "Remote-User", "proxy_auth_from": "127.0.0.1/32"},
        },
        writer=web.write_atomic,
        serializer=web._dump_config_preserving_comments,
    )
    stale_cookie = {web.SESSION_COOKIE: web.session_value({**alt_auth, "secret": secrets.token_hex(16)})}

    async def go():
        async with TestClient(TestServer(web.build_app(coordinator=coord, register_loops=False))) as client:
            r_no_proxy = await client.post(
                "/api/push/subscribe",
                json={"subscription": DEVICE, "label": "Phone"},
                cookies=stale_cookie,
                headers=PAGE,
            )
            assert r_no_proxy.status == 401
            assert coord.push().subscriptions() == []

            r_with_proxy = await client.post(
                "/api/push/subscribe",
                json={"subscription": DEVICE, "label": "Phone"},
                cookies=stale_cookie,
                headers={**PAGE, "Remote-User": "ryan"},
            )
            assert r_with_proxy.status == 200, await r_with_proxy.text()
            assert [s["endpoint"] for s in coord.push().subscriptions()] == [DEVICE["endpoint"]]

    asyncio.run(go())
