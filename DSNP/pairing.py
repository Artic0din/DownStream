from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import threading
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .socks import SocksConnector


JsonObject = dict[str, object]


class DevicePairing:
    PROTOCOL = "vnd.dss.edge.paired.enc+json+binary"
    CONNECT_TIMEOUT = 30

    def __init__(
        self,
        *,
        url: str,
        pairing_id: str,
        verification: str,
        algorithm_parameter: str,
        session_id: str,
        headers: dict[str, str],
        proxy: str | None,
    ) -> None:
        material = base64.b64decode(algorithm_parameter, validate=True)
        if len(material) != 48:
            raise ValueError("Disney+ returned invalid device-pairing encryption material")

        self.url = url
        self.pairing_id = pairing_id
        self.verification = verification
        self.session_id = session_id
        self.headers = headers
        self.proxy = proxy
        self._aes_key = material[:16]
        self._hmac_key = material[16:]
        self._send_sequence = 0
        self._receive_sequence = -1
        self._result: JsonObject | None = None
        self._error: Exception | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("Disney+ device pairing is already running")
        self._thread = threading.Thread(target=self._run, name="dsnp-device-pairing", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5):
            self.close()
            raise RuntimeError("Disney+ device-pairing connection did not start")
        self.poll()

    def poll(self) -> JsonObject | None:
        if self._error is not None:
            raise RuntimeError("Disney+ device pairing failed") from self._error
        return self._result

    def close(self) -> None:
        self._stop.set()
        if self._loop is not None and not self._loop.is_closed() and self._task is not None:
            try:
                self._loop.call_soon_threadsafe(self._task.cancel)
            except RuntimeError:
                # The loop closed after the check above: nothing is left to cancel.
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise RuntimeError("Disney+ device-pairing connection did not stop")

    def _run(self) -> None:
        try:
            asyncio.run(self._listen())
        except asyncio.CancelledError:
            if not self._stop.is_set():
                self._error = RuntimeError("Disney+ device pairing was cancelled")
        except Exception as error:
            self._error = error
        finally:
            self._ready.set()

    async def _listen(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        self._ready.set()
        if self._stop.is_set():
            return
        query = urlencode({"id": self.pairing_id})
        proxy_scheme = urlsplit(self.proxy).scheme.lower() if self.proxy else ""
        connector = SocksConnector(self.proxy) if proxy_scheme.startswith("socks") and self.proxy else None
        request_proxy = None if connector else self.proxy
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=None)
        async with aiohttp.ClientSession(headers=self.headers, timeout=timeout, connector=connector) as session:
            websocket = await asyncio.wait_for(
                session.ws_connect(
                    f"{self.url}?{query}",
                    protocols=[self.PROTOCOL],
                    heartbeat=30,
                    proxy=request_proxy,
                ),
                timeout=self.CONNECT_TIMEOUT,
            )
            async with websocket:
                hello = self._decode(await self._receive_bytes(websocket))
                data = self._object(hello.get("data"), "pairing challenge")
                if data.get("verification") != self.verification:
                    raise ValueError("Disney+ device-pairing verification did not match")

                challenge = self._string(data.get("challengeCode"), "pairing challenge code")
                await websocket.send_bytes(self._encode(self._challenge_event(challenge)))
                authenticated = self._decode(await self._receive_bytes(websocket))
                if authenticated.get("type") != "urn:dss:transport:edge:event:authenticated":
                    raise ValueError("Disney+ did not authenticate the device-pairing connection")

                while not self._stop.is_set():
                    try:
                        message = await asyncio.wait_for(self._receive_bytes(websocket), timeout=1)
                    except TimeoutError:
                        continue
                    event = self._decode(message)
                    event_type = self._string(event.get("type"), "device-pairing event type")
                    if "urn:dss:event:offdevicelogin:refresh" in event_type.lower():
                        self._result = self._object(event.get("data"), "device-pairing result")
                        return

    @staticmethod
    async def _receive_bytes(websocket: aiohttp.ClientWebSocketResponse) -> bytes:
        message = await websocket.receive()
        if message.type == aiohttp.WSMsgType.BINARY and isinstance(message.data, bytes):
            return message.data
        if message.type == aiohttp.WSMsgType.ERROR:
            raise RuntimeError("Disney+ device-pairing connection failed") from websocket.exception()
        raise RuntimeError("Disney+ closed the device-pairing connection")

    def _decode(self, frame: bytes) -> JsonObject:
        if len(frame) < 57:
            raise ValueError("Disney+ returned a truncated device-pairing frame")
        signature, signed = frame[:32], frame[32:]
        expected = hmac.new(self._hmac_key, signed, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("Disney+ returned an invalid device-pairing signature")

        sequence = int.from_bytes(signed[:8], byteorder="big")
        if sequence <= self._receive_sequence:
            raise ValueError("Disney+ returned a repeated device-pairing frame")
        self._receive_sequence = sequence
        iv, ciphertext = signed[8:24], signed[24:]
        decryptor = Cipher(algorithms.AES(self._aes_key), modes.CFB(iv)).decryptor()
        payload = json.loads((decryptor.update(ciphertext) + decryptor.finalize()).decode("utf-8"))
        return self._object(payload, "device-pairing frame")

    def _encode(self, payload: JsonObject) -> bytes:
        self._send_sequence += 1
        sequence = self._send_sequence.to_bytes(8, byteorder="big")
        iv = os.urandom(16)
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        encryptor = Cipher(algorithms.AES(self._aes_key), modes.CFB(iv)).encryptor()
        signed = sequence + iv + encryptor.update(plaintext) + encryptor.finalize()
        return hmac.new(self._hmac_key, signed, hashlib.sha256).digest() + signed

    def _challenge_event(self, challenge: str) -> JsonObject:
        return {
            "data": {"challengeCode": challenge},
            "id": str(uuid.uuid4()),
            "type": "urn:dss:event:edge:sdk:pairingClientChallenge",
            "schemaurl": (
                "https://github.bamtech.co/schema-registry/schema-registry/blob/master/"
                "dss/event/edge/1.0.0/sdk/pairingClientChallenge.oas2.yaml"
            ),
            "source": "urn:dss:source:sdk:javascript:browser",
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "datacontenttype": "application/json; charset=utf-8",
            "subject": f"sessionId={self.session_id}",
        }

    @staticmethod
    def _object(value: object, label: str) -> JsonObject:
        if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
            raise ValueError(f"Disney+ returned invalid {label}")
        return value

    @staticmethod
    def _string(value: object, label: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"Disney+ returned invalid {label}")
        return value
