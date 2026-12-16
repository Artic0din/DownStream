from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
import socket
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer

from downstream.services.DSNP.pairing import DevicePairing
from downstream.services.DSNP.socks import SocksConnector


OPENSSL_FRAME = bytes.fromhex(
    "9771e522160b6724298caae562cfe46088ec161d4960ff89581f01298fa43c71"
    "0000000000000001303132333435363738393a3b3c3d3e3f"
    "78d0a7dcbee349caf9f5acd854a1d4a42d76fbee4763ea24d0217a8cda1c93f2"
    "c4223732721dfa6c55608d0c2587e1c60f"
)


def pairing(proxy: str | None = None) -> DevicePairing:
    return DevicePairing(
        url="wss://disney.connections.edge.bamgrid.com/pair",
        pairing_id="pairing-1",
        verification="verification-1",
        algorithm_parameter=base64.b64encode(bytes(range(48))).decode(),
        session_id="session-1",
        headers={},
        proxy=proxy,
    )


def test_pairing_frames_round_trip_and_reject_replay() -> None:
    client = pairing()
    frame = client._encode({"type": "test", "data": {"approved": True}})

    assert client._decode(frame) == {"type": "test", "data": {"approved": True}}
    with pytest.raises(ValueError, match="repeated device-pairing frame"):
        client._decode(frame)


def test_pairing_frames_match_independent_aes_cfb_vector() -> None:
    payload = {"data": {"challengeCode": "ABC123"}, "type": "test"}

    assert pairing()._decode(OPENSSL_FRAME) == payload
    with patch.object(DevicePairing._encode.__globals__["os"], "urandom", return_value=bytes(range(48, 64))):
        assert pairing()._encode(payload) == OPENSSL_FRAME


def test_pairing_frames_reject_modified_ciphertext() -> None:
    client = pairing()
    frame = bytearray(client._encode({"type": "test"}))
    frame[-1] ^= 1

    with pytest.raises(ValueError, match="invalid device-pairing signature"):
        client._decode(bytes(frame))


def test_pairing_start_publishes_a_cancellable_listener() -> None:
    client = pairing()

    async def pending_listener() -> None:
        client._loop = asyncio.get_running_loop()
        client._task = asyncio.current_task()
        client._ready.set()
        await asyncio.Event().wait()

    with patch.object(client, "_listen", pending_listener):
        client.start()
        client.close()

    assert client._thread is not None
    assert not client._thread.is_alive()


def test_pairing_close_survives_a_loop_that_closed_after_the_check() -> None:
    client = pairing()

    class ClosingLoop:
        def is_closed(self) -> bool:
            return False

        def call_soon_threadsafe(self, *_args: object) -> None:
            raise RuntimeError("Event loop is closed")

    client._loop = ClosingLoop()  # type: ignore[assignment]
    client._task = SimpleNamespace(cancel=lambda: None)  # type: ignore[assignment]

    client.close()


async def socks5_tunnel(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    closed: asyncio.Event,
    destinations: list[str],
    proxy_auth: tuple[str, str] | None = None,
) -> None:
    upstream_writer: asyncio.StreamWriter | None = None
    try:
        version, method_count = await reader.readexactly(2)
        assert version == 5
        methods = await reader.readexactly(method_count)
        if proxy_auth:
            assert 2 in methods
            writer.write(b"\x05\x02")
            await writer.drain()
            assert await reader.readexactly(1) == b"\x01"
            username = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            password = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            assert (username, password) == proxy_auth
            writer.write(b"\x01\x00")
        else:
            writer.write(b"\x05\x00")
        await writer.drain()

        version, command, _, address_type = await reader.readexactly(4)
        assert (version, command) == (5, 1)
        if address_type == 1:
            host = socket.inet_ntoa(await reader.readexactly(4))
        elif address_type == 3:
            host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
        elif address_type == 4:
            host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
        else:
            raise AssertionError(f"Unexpected SOCKS address type {address_type}")
        destinations.append(host)
        port = int.from_bytes(await reader.readexactly(2), byteorder="big")
        upstream_host = "127.0.0.1" if host == "pairing.test" else host
        upstream_reader, upstream_writer = await asyncio.open_connection(upstream_host, port)
        writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        await writer.drain()

        async def forward(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            while data := await source.read(65536):
                target.write(data)
                await target.drain()

        tasks = {
            asyncio.create_task(forward(reader, upstream_writer)),
            asyncio.create_task(forward(upstream_reader, writer)),
        }
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        try:
            if upstream_writer is not None:
                upstream_writer.close()
                with suppress(OSError):
                    await upstream_writer.wait_closed()
        finally:
            try:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
            finally:
                closed.set()


def test_websocket_exchanges_binary_data_through_socks5h() -> None:
    async def run() -> None:
        websocket_closed = asyncio.Event()
        proxy_closed = asyncio.Event()
        destinations: list[str] = []

        async def echo(request: web.Request) -> web.WebSocketResponse:
            websocket = web.WebSocketResponse(protocols=[DevicePairing.PROTOCOL])
            await websocket.prepare(request)
            message = await websocket.receive()
            assert message.type == WSMsgType.BINARY
            await websocket.send_bytes(message.data)
            await websocket.receive()
            await asyncio.wait_for(websocket.close(), timeout=2)
            websocket_closed.set()
            return websocket

        application = web.Application()
        application.router.add_get("/pair", echo)
        websocket_server = TestServer(application)
        await websocket_server.start_server()
        proxy_server = await asyncio.start_server(
            lambda reader, writer: socks5_tunnel(
                reader,
                writer,
                proxy_closed,
                destinations,
                ("proxy-user", "proxy-passcode"),
            ),
            "127.0.0.1",
            0,
        )
        proxy_port = proxy_server.sockets[0].getsockname()[1]
        websocket_url = str(websocket_server.make_url("/pair")).replace("http://127.0.0.1", "ws://pairing.test", 1)

        try:
            connector = SocksConnector(f"socks5h://proxy-user:proxy-passcode@127.0.0.1:{proxy_port}")
            async with ClientSession(connector=connector) as session:
                async with session.ws_connect(
                    websocket_url,
                    protocols=[DevicePairing.PROTOCOL],
                ) as websocket:
                    await websocket.send_bytes(b"pairing-frame")
                    message = await websocket.receive()
                    assert message.type == WSMsgType.BINARY
                    assert message.data == b"pairing-frame"
                    pending_receive = asyncio.create_task(websocket.receive())
                    await asyncio.sleep(0)
                    pending_receive.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending_receive
            await asyncio.wait_for(websocket_closed.wait(), timeout=2)
            await asyncio.wait_for(proxy_closed.wait(), timeout=2)
            assert destinations == ["pairing.test"]
        finally:
            proxy_server.close()
            await proxy_server.wait_closed()
            await websocket_server.close()

    asyncio.run(run())


def test_socks5_tunnel_closes_both_writers_and_sets_closed_on_connection_reset() -> None:
    async def run() -> None:
        class ResettingWriter:
            def __init__(self) -> None:
                self.closed = False
                self.wait_closed_called = False

            def write(self, _data: bytes) -> None:
                pass

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                self.closed = True

            async def wait_closed(self) -> None:
                self.wait_closed_called = True
                raise ConnectionResetError(104, "Connection reset by peer")

        client_reader = asyncio.StreamReader()
        client_reader.feed_data(
            b"\x05\x01\x00"  # SOCKS5, 1 auth method (no-auth)
            b"\x05\x01\x00\x01\x7f\x00\x00\x01\x01\xbb"  # CONNECT 127.0.0.1:443
        )
        client_reader.feed_eof()

        upstream_reader = asyncio.StreamReader()
        upstream_reader.feed_eof()

        client_writer = ResettingWriter()
        upstream_writer = ResettingWriter()
        closed = asyncio.Event()
        destinations: list[str] = []

        async def fake_open_connection(_host: str, _port: int) -> tuple[asyncio.StreamReader, ResettingWriter]:
            return upstream_reader, upstream_writer

        with patch("asyncio.open_connection", fake_open_connection):
            await socks5_tunnel(
                client_reader,
                client_writer,  # type: ignore[arg-type]
                closed,
                destinations,
            )

        assert destinations == ["127.0.0.1"]
        assert upstream_writer.closed is True
        assert upstream_writer.wait_closed_called is True
        assert client_writer.closed is True
        assert client_writer.wait_closed_called is True
        assert closed.is_set() is True

    asyncio.run(run())


def test_pairing_uses_the_runtime_socks_connector() -> None:
    client = pairing("socks5h://proxy.example:1080")

    with (
        patch("downstream.services.DSNP.pairing.SocksConnector", return_value=object()) as connector,
        patch.object(DevicePairing._listen.__globals__["aiohttp"], "ClientSession", side_effect=RuntimeError("stop")),
        pytest.raises(RuntimeError, match="stop"),
    ):
        asyncio.run(client._listen())

    connector.assert_called_once_with("socks5h://proxy.example:1080")


def test_pairing_times_out_a_stalled_websocket_handshake() -> None:
    async def run() -> None:
        release = asyncio.Event()

        async def stall(_: web.Request) -> web.Response:
            await release.wait()
            return web.Response()

        application = web.Application()
        application.router.add_get("/pair", stall)
        server = TestServer(application)
        await server.start_server()
        client = pairing()
        client.url = str(server.make_url("/pair")).replace("http://", "ws://", 1)

        try:
            with patch.object(DevicePairing, "CONNECT_TIMEOUT", 0.01), pytest.raises(TimeoutError):
                await client._listen()
        finally:
            release.set()
            await server.close()

    asyncio.run(run())


@pytest.mark.parametrize("stall_stage", ["hello", "authenticated"])
def test_pairing_times_out_when_handshake_frame_stalls(stall_stage: str) -> None:
    async def run() -> None:
        release = asyncio.Event()
        server_peer = pairing()

        async def handler(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse(protocols=[DevicePairing.PROTOCOL])
            await ws.prepare(request)
            if stall_stage == "authenticated":
                await ws.send_bytes(
                    server_peer._encode(
                        {
                            "type": "urn:dss:event:edge:sdk:pairingChallenge",
                            "data": {"verification": "verification-1", "challengeCode": "chal-1"},
                        }
                    )
                )
                await ws.receive()
            await release.wait()
            await ws.close()
            return ws

        application = web.Application()
        application.router.add_get("/pair", handler)
        server = TestServer(application)
        await server.start_server()
        client = pairing()
        client.url = str(server.make_url("/pair")).replace("http://", "ws://", 1)

        try:
            with patch.object(DevicePairing, "HANDSHAKE_TIMEOUT", 0.05), pytest.raises(TimeoutError):
                await client._listen()
        finally:
            release.set()
            await server.close()

    asyncio.run(run())


def test_pairing_ws_full_handshake_ignores_unrelated_events_and_returns_refresh_payload() -> None:
    async def run() -> None:
        server_peer = pairing()
        received_challenges: list[str] = []

        async def handler(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse(protocols=[DevicePairing.PROTOCOL])
            await ws.prepare(request)
            assert request.query["id"] == "pairing-1"
            await ws.send_bytes(
                server_peer._encode(
                    {
                        "type": "urn:dss:event:edge:sdk:pairingChallenge",
                        "data": {"verification": "verification-1", "challengeCode": "chal-xyz"},
                    }
                )
            )
            client_frame = await ws.receive_bytes()
            decoded = server_peer._decode(client_frame)
            assert decoded["type"] == "urn:dss:event:edge:sdk:pairingClientChallenge"
            assert decoded["subject"] == "sessionId=session-1"
            received_challenges.append(decoded["data"]["challengeCode"])
            await ws.send_bytes(server_peer._encode({"type": "urn:dss:transport:edge:event:authenticated", "data": {}}))
            await ws.send_bytes(server_peer._encode({"type": "urn:dss:event:edge:heartbeat", "data": {"ok": True}}))
            await ws.send_bytes(
                server_peer._encode(
                    {
                        "type": "urn:dss:event:offdevicelogin:refresh",
                        "data": {"refreshToken": "rt-1", "grant": "grant-1"},
                    }
                )
            )
            await ws.close()
            return ws

        application = web.Application()
        application.router.add_get("/pair", handler)
        server = TestServer(application)
        await server.start_server()
        client = pairing()
        client.url = str(server.make_url("/pair")).replace("http://", "ws://", 1)

        try:
            await client._listen()
        finally:
            await server.close()

        assert received_challenges == ["chal-xyz"]
        assert client.poll() == {"refreshToken": "rt-1", "grant": "grant-1"}

    asyncio.run(run())


@pytest.mark.parametrize(
    ("verification", "auth_type", "expected_error"),
    [
        ("wrong-verification", "urn:dss:transport:edge:event:authenticated", "verification did not match"),
        ("verification-1", "urn:dss:transport:edge:event:rejected", "did not authenticate"),
    ],
)
def test_pairing_ws_rejects_bad_verification_or_failed_authentication(
    verification: str, auth_type: str, expected_error: str
) -> None:
    async def run() -> None:
        server_peer = pairing()

        async def handler(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse(protocols=[DevicePairing.PROTOCOL])
            await ws.prepare(request)
            await ws.send_bytes(
                server_peer._encode(
                    {
                        "type": "urn:dss:event:edge:sdk:pairingChallenge",
                        "data": {"verification": verification, "challengeCode": "chal-1"},
                    }
                )
            )
            if verification == "verification-1":
                await ws.receive_bytes()
                await ws.send_bytes(server_peer._encode({"type": auth_type, "data": {}}))
            await ws.close()
            return ws

        application = web.Application()
        application.router.add_get("/pair", handler)
        server = TestServer(application)
        await server.start_server()
        client = pairing()
        client.url = str(server.make_url("/pair")).replace("http://", "ws://", 1)

        try:
            with pytest.raises(ValueError, match=expected_error):
                await client._listen()
        finally:
            await server.close()

    asyncio.run(run())


def test_receive_bytes_handles_binary_text_and_error_frames() -> None:
    async def run() -> None:
        binary_ws = SimpleNamespace(
            receive=lambda: asyncio.sleep(0, result=SimpleNamespace(type=WSMsgType.BINARY, data=b"ok"))
        )
        assert await DevicePairing._receive_bytes(binary_ws) == b"ok"  # type: ignore[arg-type]

        text_ws = SimpleNamespace(
            receive=lambda: asyncio.sleep(0, result=SimpleNamespace(type=WSMsgType.TEXT, data="hi"))
        )
        with pytest.raises(RuntimeError, match="closed the device-pairing connection"):
            await DevicePairing._receive_bytes(text_ws)  # type: ignore[arg-type]

        cause = OSError("boom")
        error_ws = SimpleNamespace(
            receive=lambda: asyncio.sleep(0, result=SimpleNamespace(type=WSMsgType.ERROR, data=cause)),
            exception=lambda: cause,
        )
        with pytest.raises(RuntimeError, match="connection failed") as raised:
            await DevicePairing._receive_bytes(error_ws)  # type: ignore[arg-type]
        assert raised.value.__cause__ is cause

    asyncio.run(run())


def test_socks_connector_validates_proxy_url_and_address_packing() -> None:
    with pytest.raises(ValueError, match="Unsupported Disney\\+ pairing proxy scheme"):
        SocksConnector("http://127.0.0.1:8080")
    with pytest.raises(ValueError, match="requires a host and port"):
        SocksConnector("socks5h://127.0.0.1")

    async def run() -> None:
        remote = SocksConnector("socks5h://127.0.0.1:1080")
        assert await remote._destination_address("example.test", 443) == b"\x03\x0cexample.test"
        assert await remote._destination_address("127.0.0.1", 443) == b"\x01\x7f\x00\x00\x01"
        assert await remote._destination_address("::1", 443) == b"\x04" + b"\x00" * 15 + b"\x01"
        with pytest.raises(ValueError, match="at most 255 bytes"):
            await remote._destination_address(".".join(["a" * 60] * 5), 443)
        await remote.close()

        local = SocksConnector("socks5://127.0.0.1:1080")

        async def fake_v6_getaddrinfo(*_args: object, **_kwargs: object) -> list[object]:
            return [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", 443, 0, 0))]

        with patch.object(local._loop, "getaddrinfo", fake_v6_getaddrinfo):
            packed_v6 = await local._destination_address("pairing.test", 443)
        assert packed_v6 == b"\x04" + b"\x00" * 15 + b"\x01"
        await local.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("proxy_url", "server_bytes", "expected_error"),
    [
        ("socks5h://127.0.0.1:1080", b"\x05\xff", "rejected authentication methods"),
        ("socks5h://127.0.0.1:1080", b"\x05\x03", "unsupported authentication method"),
        ("socks5h://127.0.0.1:1080", b"\x05\x02", "credentials that were not configured"),
        ("socks5h://user:pass@127.0.0.1:1080", b"\x05\x02\x01\x01", "authentication failed"),
        ("socks5h://127.0.0.1:1080", b"\x05\x00\x05\x05\x00\x01", "connection failed with code 5"),
        ("socks5h://127.0.0.1:1080", b"\x05\x00\x05\x00\x00\x09", "unsupported address type 9"),
        ("socks5h://127.0.0.1:1080", b"\x05", "closed the connection"),
    ],
)
def test_socks_connector_negotiation_errors(proxy_url: str, server_bytes: bytes, expected_error: str) -> None:
    async def run() -> None:
        async def fake_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.read(64)
                writer.write(server_bytes[:2])
                await writer.drain()
                if len(server_bytes) > 2:
                    await reader.read(64)
                    writer.write(server_bytes[2:])
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(fake_proxy, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        connector = SocksConnector(proxy_url.replace(":1080", f":{port}"))
        try:
            with pytest.raises(OSError, match="Could not connect to SOCKS5 proxy") as raised:
                await connector._open_tunnel("pairing.test", 443)
            assert expected_error in str(raised.value.__cause__)
        finally:
            await connector.close()
            server.close()
            await server.wait_closed()

    asyncio.run(run())


def test_socks_connector_rejects_oversized_credentials_and_handles_ipv6_bound_reply() -> None:
    async def run() -> None:
        oversized = SocksConnector(f"socks5h://{'u' * 256}:p@127.0.0.1:1080")
        with pytest.raises(ValueError, match="at most 255 bytes"):
            await oversized._authenticate(SimpleNamespace())  # type: ignore[arg-type]
        await oversized.close()

        seen_request: list[bytes] = []

        async def ipv6_bound_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readexactly(3)
                writer.write(b"\x05\x00")
                await writer.drain()
                req = await reader.readexactly(10)
                seen_request.append(req)
                # Reply with IPv6 bound address (atype=4, 16-byte address, 2-byte port)
                writer.write(b"\x05\x00\x00\x04" + b"\x00" * 15 + b"\x01" + b"\x01\xbb")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(ipv6_bound_proxy, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        connector = SocksConnector(f"socks5://127.0.0.1:{port}")
        lookups = iter(
            [
                [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))],
                [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))],
            ]
        )

        async def fake_getaddrinfo(*_args: object, **_kwargs: object) -> list[object]:
            return next(lookups)

        try:
            with patch.object(connector._loop, "getaddrinfo", fake_getaddrinfo):
                tunnel = await connector._open_tunnel("pairing.test", 443)
            tunnel.close()
            assert seen_request == [b"\x05\x01\x00\x01\x7f\x00\x00\x01\x01\xbb"]
        finally:
            await connector.close()
            server.close()
            await server.wait_closed()

    asyncio.run(run())
