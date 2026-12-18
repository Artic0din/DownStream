"""Audited live HTTP reads only. No arbitrary URL, browser interception or credential storage."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import platform
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import requests

READS = ("/api/counts", "/api/runs", "/api/inbox", "/api/stats", "/api/cdm")


class Stop(RuntimeError):
    pass


def _base(url):
    parts = urlsplit(url)
    if parts.username or parts.password or parts.path or parts.query or parts.fragment or not parts.hostname:
        raise Stop("Expected only the application origin")
    if parts.scheme != "https":
        if parts.scheme != "http" or not ipaddress.ip_address(parts.hostname).is_private:
            raise Stop("Use HTTPS or the private LAN address")
    return url


class ReadOnly:
    def __init__(self, origin, client):
        self.origin = _base(origin)
        self.client = client
        self.stopped = False
        self.initial = None

    def _get(self, path):
        start = time.perf_counter_ns()
        reply = self.client.get(self.origin + path, timeout=20, allow_redirects=False)
        body = reply.content
        elapsed = (time.perf_counter_ns() - start) / 1_000_000
        if reply.status_code != 200:
            raise Stop(f"Unexpected HTTP status {reply.status_code}")
        return json.loads(body), {"http_ms": elapsed, "decoded_bytes": len(body)}

    def _idle(self):
        value, _ = self._get("/api/busy")
        if not isinstance(value, dict) or any(type(value.get(k)) is not int or value[k] for k in ("running", "queued")):
            raise Stop("Active work or incomplete idle check")
        if any(value.get(k) != [] for k in ("approvals", "authentication", "authentication_setups")):
            raise Stop("Pending activity or incomplete idle check")
        if self.initial is None:
            self.initial = value
        if value != self.initial:
            raise Stop("Workload changed")

    def read(self, path):
        if self.stopped or path not in READS:
            self.stopped = True
            raise Stop("Stopped or unaudited read")
        self.stopped = True
        self._idle()
        data, row = self._get(path)
        self._idle()
        self.stopped = False
        return data, row


def _content(path, value):
    if path == "/api/counts":
        valid = value["running"] == value["queued"] == 0 and type(value["unread"]) is int
    elif path == "/api/runs":
        valid = isinstance(value, list) and bool(value) and all(row.get("id") for row in value)
    elif path == "/api/inbox":
        valid = bool(value["items"]) and type(value["unread"]) is int
    elif path == "/api/stats":
        valid = bool(value["weeks"]) and bool(value["services"])
    elif path == "/api/cdm":
        valid = bool(value["devices"]) and not value.get("error") and not value.get("details_error")
    else:
        raise Stop("Unaudited response")
    if not valid:
        raise Stop("Incomplete or unpopulated response")
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def collect(guard, paths, report):
    fingerprints = {}
    for index in range(report["runs"] + 1):
        for path in paths:
            data, row = guard.read(path)
            key = _content(path, data)
            if fingerprints.setdefault(path, key) != key:
                raise Stop("Response changed during sample collection")
            if index:
                cell = report["cells"].setdefault("warm/api/" + path[5:], {"budget_ms": 30, "samples": []})
                cell["samples"].append({"outcome": "ok", **row})
            time.sleep(0.5)
    report["conditions"]["read_fingerprints"] = fingerprints


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-readonly", required=True, action="store_true")
    parser.add_argument("--origin", required=True)
    parser.add_argument("--build", required=True)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--runs", type=int, default=30, choices=range(1, 31))
    parser.add_argument("--reads", choices=READS, nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if len(set(args.reads)) != len(args.reads) or args.output.resolve().is_relative_to(
        Path(__file__).resolve().parents[2]
    ):
        parser.error("Use unique reads and a private output file outside the checkout")
    report = {
        "build": args.build,
        "digest": args.digest,
        "run_id": uuid.uuid4().hex,
        "runs": args.runs,
        "cells": {},
        "conditions": {
            "schema": 1,
            "mode": "live-readonly-http",
            "system": platform.platform(),
            "paths": args.reads,
            "client": hashlib.sha256(platform.node().encode()).hexdigest(),
        },
    }
    with (
        args.output.open("x", opener=lambda path, flags: os.open(path, flags, 0o600)) as output,
        requests.Session() as client,
    ):
        client.trust_env = False
        guard = ReadOnly(args.origin, client)
        try:
            password = sys.stdin.readline().rstrip("\r\n")
            if not password:
                raise Stop("No password supplied on standard input")
            response = client.post(
                guard.origin + "/api/login",
                headers={"X-DownStream": "1"},
                json={"password": password},
                allow_redirects=False,
                timeout=15,
            )
            if response.status_code != 200 or response.json().get("logged_in") is not True:
                raise Stop("Sign-in failed")
            collect(guard, args.reads, report)
        except (requests.RequestException, ValueError, KeyError, AttributeError, TypeError, Stop) as exc:
            report["aborted"] = type(exc).__name__
            raise SystemExit("Live run aborted. No comparison is valid.") from None
        finally:
            json.dump(report, output, indent=2, allow_nan=False)


if __name__ == "__main__":
    main()
