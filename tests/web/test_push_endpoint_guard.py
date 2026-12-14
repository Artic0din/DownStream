"""#187: Push never posts to this machine, its network or a cloud metadata address, whatever endpoint a page sends."""

import base64
import datetime
import json
import os
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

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
        None,
        ["https://fcm.googleapis.com/x"],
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


def test_send_skips_a_saved_device_that_is_not_a_push_subscription(tmp_path, monkeypatch):
    p = push.Push(tmp_path)
    p.subscribe({"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": KEYS})
    saved = [{"endpoint": 42, "keys": KEYS, "label": ""}, *json.loads((tmp_path / "push.json").read_text())]
    (tmp_path / "push.json").write_text(json.dumps(saved))
    posted = []
    monkeypatch.setattr(push, "webpush", lambda subscription_info, **kw: posted.append(subscription_info["endpoint"]))

    assert p.send("Downloaded", "Show S01E01") == 1  # the rest still hear
    assert posted == ["https://fcm.googleapis.com/fcm/send/abc"]
    assert p.last_error == "Not a push subscription"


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


def test_send_connects_only_to_the_addresses_it_checked(tmp_path, monkeypatch, dns):
    # DNS rebinding: public when send checks the name, local a moment later when the post would look it up again
    p = push.Push(tmp_path)
    dns["rebind.example"] = ["142.250.70.234", "2404:6800:4006:80f::200a"]
    p.subscribe({"endpoint": "https://rebind.example/x", "keys": browser_keys()})
    lookups, dialled, real = [], [], socket.getaddrinfo

    def rebinding(host, *args, **kwargs):
        answer = real(host, *args, **kwargs)
        if host == "rebind.example":
            lookups.append(host)
            dns["rebind.example"] = ["10.0.0.5"]
        return answer

    def refused(address, *args, **kwargs):
        dialled.append(address)
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    monkeypatch.setattr(urllib3.util.connection, "create_connection", refused)

    assert p.send("Test", "body") == 0
    assert lookups == ["rebind.example"]  # the check's own lookup, and no other
    assert dialled == [("142.250.70.234", 443), ("2404:6800:4006:80f::200a", 443)]  # each checked address in turn
    assert p.last_error == "rebind.example could not be reached. Check the DownStream log."


class Service(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.asked.append(("Host", self.headers["Host"]))
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(201)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def push_service(tmp_path):
    """Starts a push service on this machine whose certificate names the given host; it notes the name each
    connection asks for (SNI) and the Host each post gives. Returns its port and its certificate, to trust."""
    servers = []

    def start(named: str) -> tuple[int, str]:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, named)])
        now = datetime.datetime.now(datetime.UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(named)]), critical=False)
            .sign(key, hashes.SHA256())
        )
        cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        server.asked = []
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert_file, key_file)
        tls.sni_callback = lambda sock, sni, context: server.asked.append(("SNI", sni))
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1], str(cert_file)

    yield start, servers
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("named", ["push.invalid", "other.invalid"])
def test_a_pinned_post_still_names_and_verifies_the_endpoint_host(monkeypatch, push_service, named):
    start, servers = push_service
    port, certificate = start(named)
    dialled, real = [], urllib3.util.connection.create_connection

    def only_this_machine(address, *args, **kwargs):  # the first checked address is unreachable, the second answers
        dialled.append(address[0])
        if address[0] != "127.0.0.1":
            raise ConnectionRefusedError("refused")
        return real(address, *args, **kwargs)

    monkeypatch.setattr(urllib3.util.connection, "create_connection", only_this_machine)
    session = requests.Session()
    session.mount("https://", push.PinnedAdapter(["142.250.70.234", "127.0.0.1"]))
    url = f"https://push.invalid:{port}/x"  # a name that never resolves: only a pinned address can answer

    if named == "push.invalid":
        assert session.post(url, data=b"message", verify=certificate).status_code == 201
        assert servers[0].asked == [("SNI", "push.invalid"), ("Host", f"push.invalid:{port}")]
    else:  # a certificate for another name is refused, and no other address is tried for it
        with pytest.raises(requests.exceptions.SSLError, match="push.invalid"):
            session.post(url, data=b"message", verify=certificate)
        assert servers[0].asked == [("SNI", "push.invalid")]
    assert dialled == ["142.250.70.234", "127.0.0.1"]
