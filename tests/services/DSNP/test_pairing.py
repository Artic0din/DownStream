from __future__ import annotations

import asyncio
import base64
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
        if upstream_writer is not None:
            upstream_writer.close()
            await upstream_writer.wait_closed()
        writer.close()
        await writer.wait_closed()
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
