"""Unit tests for the unified CDM inventory, certificate inspection, and route resolution module."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from construct import Container, ListContainer
from Cryptodome.PublicKey import RSA
from pyplayready.crypto.ecc_key import ECCKey
from pyplayready.device import Device as PlayReadyDevice
from pyplayready.system.bcert import (
    BCertCertType,
    BCertFlag,
    BCertObjFlag,
    BCertObjType,
    CertificateChain,
    _BCertStructs,
)
from pywidevine.device import Device as WidevineDevice
from pywidevine.device import DeviceTypes
from pywidevine.license_protocol_pb2 import ClientIdentification, DrmCertificate, SignedDrmCertificate

from downstream.downloader.core.cdm import inventory, loader

pytestmark = pytest.mark.unit


def _build_wvd(
    *,
    security_level: int = 3,
    device_type: DeviceTypes = DeviceTypes.ANDROID,
    system_id: int = 22590,
    company: str = "Google",
    model: str = "Pixel 6",
) -> bytes:
    key = RSA.generate(1024)
    cert = DrmCertificate(system_id=system_id)
    signed = SignedDrmCertificate(drm_certificate=cert.SerializeToString())
    cid = ClientIdentification(token=signed.SerializeToString())
    for k, v in (("company_name", company), ("model_name", model)):
        entry = cid.client_info.add()
        entry.name = k
        entry.value = v
    return WidevineDevice(
        type_=device_type,
        security_level=security_level,
        flags=None,
        private_key=key.export_key("DER"),
        client_id=cid.SerializeToString(),
    ).dumps()


def _build_prd(*, security_level: int = 3000, company: str = "TestCo", with_group_key: bool = True) -> bytes:
    group_key, enc_key, sign_key = ECCKey.generate(), ECCKey.generate(), ECCKey.generate()
    basic = Container(
        cert_id=b"\x01" * 16,
        security_level=security_level,
        flags=BCertFlag.EMPTY,
        cert_type=BCertCertType.DEVICE,
        public_key_digest=sign_key.public_sha256_digest(),
        expiration_date=0xFFFFFFFF,
        client_id=b"\x02" * 16,
    )
    basic_attr = Container(
        flags=BCertObjFlag.MUST_UNDERSTAND,
        tag=BCertObjType.BASIC,
        length=len(_BCertStructs.BasicInfo.build(basic)) + 8,
        attribute=basic,
    )
    raw_name = company.encode("utf-8") + b"\x00"
    pad = (4 - len(raw_name) % 4) % 4
    mfr = Container(
        flags=BCertFlag.EMPTY,
        manufacturer_name_length=len(raw_name),
        manufacturer_name=raw_name + b"\x00" * pad,
        model_name_length=0,
        model_name=b"",
        model_number_length=0,
        model_number=b"",
    )
    mfr_attr = Container(
        flags=BCertFlag.EMPTY,
        tag=BCertObjType.MANUFACTURER,
        length=len(_BCertStructs.ManufacturerInfo.build(mfr)) + 8,
        attribute=mfr,
    )
    cert_c = Container(
        signature=b"CERT",
        version=1,
        total_length=0,
        certificate_length=0,
        attributes=ListContainer([basic_attr, mfr_attr]),
    )
    built = _BCertStructs.BCert.build(cert_c)
    cert_c.certificate_length = len(built)
    cert_c.total_length = len(built)
    chain_c = Container(
        signature=b"CHAI",
        version=1,
        total_length=0,
        flags=0,
        certificate_count=1,
        certificates=ListContainer([cert_c]),
    )
    chain_c.total_length = len(_BCertStructs.BCertChain.build(chain_c))
    return PlayReadyDevice(
        group_key=group_key.dumps() if with_group_key else None,
        encryption_key=enc_key.dumps(),
        signing_key=sign_key.dumps(),
        group_certificate=CertificateChain(chain_c).dumps(),
    ).dumps(version=3 if with_group_key else 2)


def test_resolve_device_path_matches_loader_find_device_for_wvds_prd_fallback(tmp_path: Path) -> None:
    wvds, prds = tmp_path / "WVDs", tmp_path / "PRDs"
    wvds.mkdir()
    prds.mkdir()
    (wvds / "only_wvds.prd").write_bytes(b"PRD")
    (wvds / "both.prd").write_bytes(b"fallback")
    (prds / "both.prd").write_bytes(b"primary")
    (wvds / "pixel.wvd").write_bytes(b"WVD")

    app_cfg = SimpleNamespace(remote_cdm=[], directories=SimpleNamespace(wvds=wvds, prds=prds))

    for kind, name, expected in (
        ("playready", "only_wvds", wvds / "only_wvds.prd"),
        ("playready", "both", prds / "both.prd"),
        ("widevine", "pixel", wvds / "pixel.wvd"),
    ):
        resolved = inventory.resolve_device_path(kind, name, wvds, prds)
        found = loader.find_device(name, app_cfg)
        assert resolved == expected
        assert found is not None and found.system == kind and found.source == expected


@pytest.mark.parametrize("bad_name", ["", ".", "..", "../escape", "a/b", "a\\b", "bad\x00name", "x" * 252])
def test_resolve_device_path_rejects_traversal_and_invalid_names(tmp_path: Path, bad_name: str) -> None:
    wvds, prds = tmp_path / "WVDs", tmp_path / "PRDs"
    wvds.mkdir()
    prds.mkdir()
    with pytest.raises(inventory.InvalidDeviceNameError):
        inventory.resolve_device_path("widevine", bad_name, wvds, prds)


def test_resolve_device_path_blocks_escaping_symlink_without_falling_back(tmp_path: Path) -> None:
    wvds, prds = tmp_path / "WVDs", tmp_path / "PRDs"
    wvds.mkdir()
    prds.mkdir()
    outside = tmp_path / "outside.prd"
    outside.write_bytes(b"secret")
    (prds / "shadow.prd").symlink_to(outside)
    (wvds / "shadow.prd").write_bytes(b"valid")
    (wvds / "shadow.wvd").write_bytes(b"WVD")
    app_cfg = SimpleNamespace(remote_cdm=[], directories=SimpleNamespace(wvds=wvds, prds=prds))

    with pytest.raises(inventory.InvalidDeviceNameError):
        inventory.resolve_device_path("playready", "shadow", wvds, prds)
    # Every caller agrees: loader, REST list, UI scan routability, and --cdm picker all reject shadow (across both DRM kinds)
    assert loader.find_device("shadow", app_cfg) is None
    assert loader.find_device("../outside", app_cfg) is None
    assert [d["name"] for d in inventory.list_devices(wvds, prds) if d["kind"] == "playready"] == []
    assert inventory.list_routable_device_names(wvds, prds) == []
    scanned = inventory.scan_local_devices(wvds, prds)
    assert all(not item["routable"] for item in scanned if item["name"] == "shadow")


def test_real_certificate_inspection_replaces_header_and_filename_heuristics(tmp_path: Path) -> None:
    wvds, prds = tmp_path / "WVDs", tmp_path / "PRDs"
    wvds.mkdir()
    prds.mkdir()
    # Real certificates: filenames intentionally omit any level hint
    (wvds / "real_wv.wvd").write_bytes(_build_wvd(security_level=1, device_type=DeviceTypes.CHROME, system_id=4464))
    (wvds / "real_pr_in_wvds.prd").write_bytes(_build_prd(security_level=3000, company="Hisense", with_group_key=True))
    # Synthetic stubs that would fool a 6-byte header parser or filename SL regex
    (wvds / "fake_l1.wvd").write_bytes(b"WVD\x02\x02\x01\x00" + b"x" * 40)
    (prds / "fake_sl3000.prd").write_bytes(b"PRD\x03" + b"x" * 40)
    (prds / "folder_sl2000").mkdir()

    listed = {(d["kind"], d["name"]): d for d in inventory.list_devices(wvds, prds)}
    assert listed[("widevine", "real_wv")]["level"] == "L1"
    assert listed[("widevine", "real_wv")]["type"] == "Chrome"
    assert listed[("widevine", "real_wv")]["system_id"] == 4464
    assert listed[("widevine", "real_wv")]["company"] == "Google"
    assert listed[("widevine", "real_wv")]["model"] == "Pixel 6"
    assert listed[("widevine", "fake_l1")]["unreadable"] is True
    assert "level" not in listed[("widevine", "fake_l1")]

    assert listed[("playready", "real_pr_in_wvds")]["level"] == "SL3000"
    assert listed[("playready", "real_pr_in_wvds")]["reprovisionable"] is True
    assert listed[("playready", "real_pr_in_wvds")]["version"] == 3
    assert listed[("playready", "fake_sl3000")]["unreadable"] is True
    assert "level" not in listed[("playready", "fake_sl3000")]

    scanned = {(d["kind"], d["folder"], d["name"]): d for d in inventory.scan_local_devices(wvds, prds)}
    assert scanned[("Widevine", False, "real_wv")]["level"] == "L1"
    assert scanned[("Widevine", False, "real_wv")]["type"] == "Chrome"
    assert scanned[("Widevine", False, "fake_l1")]["level"] == ""
    assert scanned[("Widevine", False, "fake_l1")]["type"] == ""
    assert scanned[("PlayReady", False, "real_pr_in_wvds")]["level"] == "SL3000"
    assert scanned[("PlayReady", False, "fake_sl3000")]["level"] == ""
    assert scanned[("PlayReady", True, "folder_sl2000")]["level"] == ""
    assert scanned[("PlayReady", True, "folder_sl2000")]["routable"] is False


def test_list_routable_device_names_includes_wvds_prd_and_deduplicates(tmp_path: Path) -> None:
    wvds, prds = tmp_path / "WVDs", tmp_path / "PRDs"
    wvds.mkdir()
    prds.mkdir()
    (wvds / "a.wvd").write_bytes(b"WVD")
    (prds / "b.prd").write_bytes(b"PRD")
    (wvds / "b.prd").write_bytes(b"PRD")
    (wvds / "c_in_wvds.prd").write_bytes(b"PRD")
    outside = tmp_path / "escape.wvd"
    outside.write_bytes(b"WVD")
    (wvds / "escaped.wvd").symlink_to(outside)

    names = inventory.list_routable_device_names(wvds, prds, [{"name": "remote_one"}, {"name": "a"}])
    assert names == ["a", "b", "c_in_wvds", "remote_one"]


def test_resolve_route_uses_inventory_kinds_not_filename_regex() -> None:
    # Unlisted device whose name looks like "sl3000" does NOT get guessed as PlayReady
    unknown = inventory.resolve_route("NF", "missing_sl3000", {})
    assert unknown.widevine == "missing_sl3000" and unknown.playready is None

    # Listed PlayReady device resolves to PlayReady regardless of filename
    known_pr = inventory.resolve_route("NF", "living_room", {"living_room": "PlayReady"})
    assert known_pr.playready == "living_room" and known_pr.preferred == "playready"

    # Malformed custom_api entry stays safely classified as Widevine
    assert loader.entry_system({"type": "custom_api", "device": "not-a-dict"}) == "widevine"
    assert inventory.remote_system({"type": "custom_api", "device": "not-a-dict"}) == "Widevine"


def test_scan_local_devices_skips_file_deleted_mid_scan(tmp_path: Path) -> None:
    wvds, prds = tmp_path / "WVDs", tmp_path / "PRDs"
    wvds.mkdir()
    prds.mkdir()
    gone = wvds / "a_vanishing.wvd"
    kept = wvds / "b_kept.wvd"
    gone.write_bytes(b"WVD")
    kept.write_bytes(_build_wvd(security_level=3))

    def _inspect_and_delete(path: Path) -> dict:
        if path == gone:
            path.unlink()
            return {"kind": "widevine", "name": path.stem, "unreadable": True}
        return inventory.describe_widevine(path)

    scanned = inventory.scan_local_devices(wvds, prds, describe_wv=_inspect_and_delete)
    assert [(d["name"], d["level"]) for d in scanned] == [("b_kept", "L3")]
