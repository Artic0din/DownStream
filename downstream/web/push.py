"""Web Push: the installed web app's own notifications, on phones and computers.

Each device that allows them gives a subscription (its push service's endpoint and keys);
DownStream signs its messages with a VAPID key made on first use and kept in its data folder.
"""

import base64
import json
import os
import socket
import threading
from pathlib import Path
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid01
from pywebpush import WebPushException, webpush
from urllib3.exceptions import ConnectTimeoutError

from downstream.downloader.core.tunnel import is_ip_literal, is_public_ip
from downstream.web.files import PRIVATE, no_credentials, read_json, write_atomic

# The VAPID subject: Apple refuses an address it cannot take for real (".invalid": 403 BadJwtToken)
CONTACT = "mailto:" + os.environ.get("PUSH_CONTACT", "downstream@example.com")
_lock = threading.Lock()


def check_endpoint(endpoint: object, strict: bool = True) -> list[str]:
    """Refuse a push endpoint that is not https or whose host is not a public address, so a signed-in page cannot make
    DownStream post to this machine, its network or a cloud metadata address. Self-hosted push servers on a public
    address still work. Returns the addresses it checked, the only ones send connects to. Not strict, a name that does
    not resolve passes with none: send checks it again before it posts."""
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        raise ValueError("Not a push subscription")
    try:
        parts = urlsplit(endpoint)
        host, port = parts.hostname, parts.port or 443
    except ValueError:
        host = None
    if not host:
        raise ValueError("Not a push subscription")
    try:
        addresses = [str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except (OSError, UnicodeError):
        addresses = []
    if not addresses:
        if strict or is_ip_literal(host):
            raise ValueError(f"{host} does not resolve to a public address")
        return []
    if not all(is_public_ip(address) for address in addresses):
        raise ValueError(f"{host} is not a public address")
    return addresses


class PinnedAdapter(requests.adapters.HTTPAdapter):
    """Connects to the addresses check_endpoint passed and nowhere else, so a name that answers differently by the time
    of the post (DNS rebinding) cannot move it. TLS still sends and verifies the endpoint's own name."""

    def __init__(self, addresses: list[str]):
        super().__init__()
        self.addresses, self.address = addresses, ""

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)
        pool_kwargs["server_hostname"] = host_params["host"]  # SNI and the certificate check use the name
        host_params["host"] = self.address
        return host_params, pool_kwargs

    def add_headers(self, request, **kwargs):
        request.headers["Host"] = urlsplit(request.url).netloc.rpartition("@")[2]  # the name, not the address

    def send(self, request, *args, **kwargs):
        *others, last = self.addresses
        for self.address in others:
            try:
                return super().send(request, *args, **kwargs)
            except requests.ConnectionError as e:  # the next address only if this one never connected: never sent twice
                if not isinstance(getattr(e.args[0], "reason", None), ConnectTimeoutError):
                    raise
        self.address = last
        return super().send(request, *args, **kwargs)


class Push:
    def __init__(self, folder: Path):
        self.key_file = folder / "vapid.pem"
        self.subs_file = folder / "push.json"
        self.last_error = ""  # what a push service said when it refused, for the page and the log

    def vapid(self) -> Vapid01:
        with _lock:
            if not self.key_file.exists():
                self.key_file.parent.mkdir(parents=True, exist_ok=True)
                key = Vapid01()
                key.generate_keys()
                write_atomic(
                    self.key_file, key.private_pem(), PRIVATE
                )  # it signs as this server: its owner only, from the start
            return Vapid01.from_file(str(self.key_file))

    def public_key(self) -> str:
        """The key a browser subscribes with (applicationServerKey), base64url."""
        raw = self.vapid().public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    def subscriptions(self, strict: bool = False) -> list[dict]:
        """strict, for a list written back: one it cannot read raises instead of being taken for none."""
        return read_json(self.subs_file, [], strict=strict, invalid_raises=strict)

    def _save(self, subs: list[dict]) -> None:
        write_atomic(self.subs_file, json.dumps(subs), PRIVATE)  # each device's push keys

    def check(self, sub: dict) -> None:
        """Refuse what is not a subscription to a public address. It resolves the endpoint's name: a caller holding a
        lock runs it before taking it."""
        if not (sub.get("keys") or {}).get("p256dh"):
            raise ValueError("Not a push subscription")
        check_endpoint(sub.get("endpoint"), strict=False)

    def add(self, sub: dict, label: str = "") -> None:
        """Keep a subscription check passed, with no lookup: send checks its address again before every post."""
        with _lock:
            subs = [s for s in self.subscriptions(strict=True) if s["endpoint"] != sub["endpoint"]]
            subs.append({"endpoint": sub["endpoint"], "keys": sub["keys"], "label": label[:80]})
            self._save(subs)

    def subscribe(self, sub: dict, label: str = "") -> None:
        self.check(sub)
        self.add(sub, label)

    def unsubscribe_all(self) -> None:
        """Every device forgotten: a new password or "log out other devices" must not leave one listening."""
        with _lock:
            self._save([])

    def unsubscribe(self, endpoint: str) -> None:
        with _lock:
            self._save([s for s in self.subscriptions(strict=True) if s["endpoint"] != endpoint])

    def send(self, title: str, body: str, only: str | None = None) -> int:
        """To every device (or the one given); a device its push service no longer knows is dropped."""
        subs = [s for s in self.subscriptions() if not only or s["endpoint"] == only]
        if not subs:
            return 0
        key, sent, gone = str(self.key_file), 0, []
        self.last_error = ""
        self.vapid()  # made on first use
        for s in subs:
            try:
                addresses = check_endpoint(s.get("endpoint"))
            except ValueError as e:  # saved before the check, or its name now resolves elsewhere
                self.last_error = str(e)
                print(f"Push: {e}", flush=True)
                continue
            session = requests.Session()
            session.max_redirects = 0  # a push service answers itself: a redirect could lead past check_endpoint
            session.mount("https://", PinnedAdapter(addresses))
            try:
                webpush(
                    subscription_info={"endpoint": s["endpoint"], "keys": s["keys"]},
                    data=json.dumps({"title": title, "body": body[:400]}),
                    vapid_private_key=key,
                    vapid_claims={"sub": CONTACT},
                    ttl=86400,
                    timeout=10,
                    requests_session=session,
                )
                sent += 1
            except WebPushException as e:
                if e.response is not None and e.response.status_code in (404, 410):
                    gone.append(s["endpoint"])  # unsubscribed, or the app uninstalled
                    continue
                error_body = e.response.text.strip() if e.response is not None else str(e)
                if error_body.startswith("<"):
                    error_body = "The push service refused the message"
                status = f"HTTP {e.response.status_code}: " if e.response is not None else ""
                said = no_credentials(f"{status}{error_body}")[:200]
                self.last_error = f"{s['endpoint'].split('/')[2]} refused it: {said}"
                print(f"Push: {self.last_error}", flush=True)
            except Exception as e:  # a push service down must not stop the rest
                host = s["endpoint"].split("/")[2]
                self.last_error = f"{host} could not be reached. Check the DownStream log."
                print(f"Push: {host}: {no_credentials(e)}", flush=True)
            finally:
                session.close()
        for endpoint in gone:
            try:
                self.unsubscribe(endpoint)
            except OSError as e:  # the list unreadable now: dropped at a later message
                print(f"Push: could not drop a device: {no_credentials(e)}", flush=True)
        return sent
