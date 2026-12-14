"""#187: Push never posts to this machine, its network or a cloud metadata address, whatever endpoint a page sends."""

import base64
import json
import os
import socket

import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from downstream.web import push

KEYS = {"p256dh": "k", "auth": "a"}
ANSWERS = {
    "fcm.googleapis.com": ["142.250.70.234", "2404:6800:4006:80f::200a"],
    "rebind.example": ["10.0.0.5"],
    "mixed.example": ["142.250.70.234", "127.0.0.1"],
    "metadata.example": ["169.254.169.254"],
    "ula.example": ["fd00::1"],
}


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    """Names answered from ANSWERS, a .invalid name never resolves; IP literals go to the real resolver, which reads
    them without a lookup."""
    real = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host in ANSWERS:
            return [
                (
                    socket.AF_INET6 if ":" in ip else socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    (ip, port),
                )
                for ip in ANSWERS[host]
            ]
        if str(host).endswith(".invalid"):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return ANSWERS


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://127.0.0.1/x",  # loopback
        "https://[::1]/x",
        "https://localhost/x",
        "https://10.0.0.1/x",  # private
        "https://172.16.5.4/x",
        "https://192.168.1.10/x",
        "https://[fd00::1]/x",
        "https://100.64.0.1/x",  # shared (CGNAT, tailnets)
        "https://169.254.169.254/latest/meta-data/",  # link-local: cloud metadata
        "https://[fe80::1]/x",
        "https://[fe80::1%25eth0]/x",
        "https://224.0.0.1/x",  # multicast
        "https://[ff02::1]/x",
        "https://0.0.0.0/x",  # unspecified
        "https://[::]/x",
        "https://240.0.0.1/x",  # reserved
        "https://255.255.255.255/x",
        "https://192.0.2.1/x",  # documentation
        "https://[2001:db8::1]/x",
        "https://[::ffff:169.254.169.254]/x",  # IPv4 inside IPv6 counts as itself
        "https://[64:ff9b::a9fe:a9fe]/x",
        "https://[2002:a9fe:a9fe::1]/x",  # 6to4
        "https://2130706433/x",  # 127.0.0.1 as one number
        "https://0x7f.0.0.1/x",
        "https://10.1/x",  # 10.0.0.1 in short form
        "https://rebind.example/x",  # names that resolve to such addresses
        "https://metadata.example:443/x",
        "https://ula.example/x",
        "https://mixed.example/x",  # one local answer is enough to refuse
    ],
)
def test_subscribe_refuses_a_non_public_endpoint(tmp_path, endpoint):
    p = push.Push(tmp_path)
    with pytest.raises(ValueError, match="not a public address|does not resolve to a public address"):
        p.subscribe({"endpoint": endpoint, "keys": KEYS})
    assert p.subscriptions() == []


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://142.250.70.234/x",
        "https://",
        "https://:443/x",
        "https://fcm.googleapis.com:99999/x",
        "ftp://fcm.googleapis.com/x",
        "",
    ],
)
def test_subscribe_refuses_what_is_not_an_https_endpoint(tmp_path, endpoint):
    p = push.Push(tmp_path)
    with pytest.raises(ValueError, match="^Not a push subscription$"):
        p.subscribe({"endpoint": endpoint, "keys": KEYS})
    assert p.subscriptions() == []


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://142.250.70.234/x",
        "https://[2606:4700:4700::1111]/x",
        "https://fcm.googleapis.com:8443/up/abc",  # a self-hosted UnifiedPush server on its own port
        "https://not-yet.invalid/x",  # send checks it again before it posts
    ],
)
def test_subscribe_keeps_a_public_endpoint(tmp_path, endpoint):
    p = push.Push(tmp_path)
    p.subscribe({"endpoint": endpoint, "keys": KEYS})
    assert [s["endpoint"] for s in p.subscriptions()] == [endpoint]


def test_send_posts_only_to_public_endpoints(tmp_path, monkeypatch, dns):
    p = push.Push(tmp_path)
    p.subscribe({"endpoint": "https://not-yet.invalid/x", "keys": KEYS})
    dns["rebind.example"] = ["142.250.70.234"]
    p.subscribe({"endpoint": "https://rebind.example/x", "keys": KEYS})
    dns["rebind.example"] = ["10.0.0.5"]  # public when it subscribed, local when it is sent to
    p.subscribe({"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": KEYS})
    saved = json.loads((tmp_path / "push.json").read_text())
    saved.append({"endpoint": "https://169.254.169.254/latest/meta-data/", "keys": KEYS, "label": ""})  # before #187
    (tmp_path / "push.json").write_text(json.dumps(saved))
    posted = []
    monkeypatch.setattr(push, "webpush", lambda subscription_info, **kw: posted.append(subscription_info["endpoint"]))

    assert p.send("Downloaded", "Show S01E01") == 1
    assert posted == ["https://fcm.googleapis.com/fcm/send/abc"]
    assert p.last_error == "169.254.169.254 is not a public address"
    assert len(p.subscriptions()) == 4  # refused, not forgotten: a name can resolve again


@pytest.mark.parametrize(
    ("endpoint", "error"),
    [
        ("https://rebind.example/x", "rebind.example is not a public address"),
        ("https://not-yet.invalid/x", "not-yet.invalid does not resolve to a public address"),
    ],
)
def test_a_test_message_to_a_refused_device_says_why(tmp_path, monkeypatch, dns, endpoint, error):
    p = push.Push(tmp_path)
    dns["rebind.example"] = ["142.250.70.234"]
    p.subscribe({"endpoint": endpoint, "keys": KEYS})
    dns["rebind.example"] = ["10.0.0.5"]
    posted = []
    monkeypatch.setattr(push, "webpush", lambda subscription_info, **kw: posted.append(subscription_info["endpoint"]))

    assert p.send("DownStream test", "body", only=endpoint) == 0
    assert posted == [] and p.last_error == error


class Answer(requests.adapters.BaseAdapter):
    """A push service that answers every request with ``status``, sending a redirect to cloud metadata."""

    def __init__(self, status: int):
        super().__init__()
        self.status, self.urls = status, []

    def send(self, request, **kwargs):
        self.urls.append(request.url)
        response = requests.Response()
        response.status_code, response.url, response.request = self.status, request.url, request
        response.headers["Location"] = "https://169.254.169.254/latest/meta-data/"
        response._content, response._content_consumed = b"", True
        return response

    def close(self):
        pass


def browser_keys() -> dict:
    """A real subscription's keys, so pywebpush encrypts and posts as it does for a browser."""
    public = ec.generate_private_key(ec.SECP256R1()).public_key()
    raw = public.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    return {"p256dh": b64(raw), "auth": b64(os.urandom(16))}


@pytest.mark.parametrize(("status", "sent"), [(201, 1), (307, 0), (308, 0), (302, 0)])
def test_send_never_follows_a_redirect(tmp_path, monkeypatch, status, sent):
    endpoint = "https://fcm.googleapis.com/fcm/send/abc"
    p = push.Push(tmp_path)
    p.subscribe({"endpoint": endpoint, "keys": browser_keys()})
    service, real = Answer(status), push.webpush

    def webpush(**kwargs):
        kwargs["requests_session"].mount("https://", service)  # the session send gives pywebpush, no network
        return real(**kwargs)

    monkeypatch.setattr(push, "webpush", webpush)

    assert p.send("Test", "body") == sent
    assert service.urls == [endpoint]  # the metadata address was never asked
    assert p.last_error == ("" if sent else "fcm.googleapis.com could not be reached. Check the DownStream log.")
