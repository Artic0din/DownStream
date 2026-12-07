from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Any
from urllib.parse import unquote, urlsplit

import aiohttp


class _NoResolver(aiohttp.abc.AbstractResolver):
    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[aiohttp.abc.ResolveResult]:
        return [{"hostname": host, "host": host, "port": port, "family": family, "proto": 0, "flags": 0}]

    async def close(self) -> None:
        pass


# shortcut: overrides private aiohttp methods (_wrap_create_connection, _wrap_existing_connection, _loop), and
# DownStream only bounds aiohttp to >=3.14,<4. test_websocket_exchanges_binary_data_through_socks5h (a fake SOCKS5h proxy) catches a
# signature change; replace this connector if a newer aiohttp breaks that test.
class SocksConnector(aiohttp.TCPConnector):
    def __init__(self, proxy_url: str) -> None:
        proxy = urlsplit(proxy_url)
        scheme = proxy.scheme.lower()
        if scheme not in {"socks5", "socks5h"}:
            raise ValueError(f"Unsupported Disney+ pairing proxy scheme: {scheme}")
        if not proxy.hostname or not proxy.port:
            raise ValueError("Disney+ pairing proxy requires a host and port")

        self._proxy_host = proxy.hostname
        self._proxy_port = proxy.port
        self._proxy_username = unquote(proxy.username) if proxy.username else None
        self._proxy_password = unquote(proxy.password) if proxy.password else None
        self._remote_dns = scheme == "socks5h"
        super().__init__(resolver=_NoResolver())

    async def _wrap_create_connection(
        self,
        *args: Any,
        addr_infos: list[Any],
        req: aiohttp.ClientRequest,
        timeout: aiohttp.ClientTimeout,
        client_error: type[Exception] = aiohttp.ClientConnectorError,
        **kwargs: Any,
    ) -> tuple[asyncio.Transport, Any]:
        destination_host = str(addr_infos[0][4][0])
        destination_port = int(addr_infos[0][4][1])
        tunnel = await self._open_tunnel(destination_host, destination_port)
        try:
            return await self._wrap_existing_connection(
                *args,
                req=req,
                timeout=timeout,
                client_error=client_error,
                sock=tunnel,
                **kwargs,
            )
        except BaseException:
            tunnel.close()
            raise

    async def _open_tunnel(self, destination_host: str, destination_port: int) -> socket.socket:
        proxy_addresses = await self._loop.getaddrinfo(
            self._proxy_host,
            self._proxy_port,
            type=socket.SOCK_STREAM,
        )
        last_error: OSError | None = None
        for family, socket_type, protocol, _, address in proxy_addresses:
            tunnel = socket.socket(family, socket_type, protocol)
            tunnel.setblocking(False)
            try:
                await self._loop.sock_connect(tunnel, address)
                await self._negotiate(tunnel, destination_host, destination_port)
                return tunnel
            except OSError as error:
                last_error = error
                tunnel.close()
            except BaseException:
                tunnel.close()
                raise
        raise OSError(f"Could not connect to SOCKS5 proxy {self._proxy_host}:{self._proxy_port}") from last_error

    async def _negotiate(self, tunnel: socket.socket, destination_host: str, destination_port: int) -> None:
        methods = b"\x00\x02" if self._proxy_username is not None else b"\x00"
        await self._loop.sock_sendall(tunnel, b"\x05" + bytes([len(methods)]) + methods)
        version, method = await self._read_exactly(tunnel, 2)
        if version != 5 or method == 0xFF:
            raise OSError("SOCKS5 proxy rejected authentication methods")
        if method == 2:
            await self._authenticate(tunnel)
        elif method != 0:
            raise OSError(f"SOCKS5 proxy selected unsupported authentication method {method}")

        address = await self._destination_address(destination_host, destination_port)
        await self._loop.sock_sendall(tunnel, b"\x05\x01\x00" + address + destination_port.to_bytes(2, "big"))
        version, reply, _, address_type = await self._read_exactly(tunnel, 4)
        if version != 5 or reply != 0:
            raise OSError(f"SOCKS5 proxy connection failed with code {reply}")
        if address_type == 1:
            await self._read_exactly(tunnel, 4)
        elif address_type == 3:
            await self._read_exactly(tunnel, (await self._read_exactly(tunnel, 1))[0])
        elif address_type == 4:
            await self._read_exactly(tunnel, 16)
        else:
            raise OSError(f"SOCKS5 proxy returned unsupported address type {address_type}")
        await self._read_exactly(tunnel, 2)

    async def _authenticate(self, tunnel: socket.socket) -> None:
        if self._proxy_username is None:
            raise OSError("SOCKS5 proxy requested credentials that were not configured")
        username = self._proxy_username.encode()
        password = (self._proxy_password or "").encode()
        if len(username) > 255 or len(password) > 255:
            raise ValueError("SOCKS5 proxy credentials must be at most 255 bytes")
        await self._loop.sock_sendall(
            tunnel,
            b"\x01" + bytes([len(username)]) + username + bytes([len(password)]) + password,
        )
        version, status = await self._read_exactly(tunnel, 2)
        if version != 1 or status != 0:
            raise OSError("SOCKS5 proxy authentication failed")

    async def _destination_address(self, host: str, port: int) -> bytes:
        if not self._remote_dns:
            addresses = await self._loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            host = str(addresses[0][4][0])
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            encoded = host.encode("idna")
            if len(encoded) > 255:
                raise ValueError("SOCKS5 destination hostname must be at most 255 bytes") from None
            return b"\x03" + bytes([len(encoded)]) + encoded
        return (b"\x01" if address.version == 4 else b"\x04") + address.packed

    async def _read_exactly(self, tunnel: socket.socket, length: int) -> bytes:
        data = bytearray()
        while len(data) < length:
            chunk = await self._loop.sock_recv(tunnel, length - len(data))
            if not chunk:
                raise OSError("SOCKS5 proxy closed the connection")
            data.extend(chunk)
        return bytes(data)
