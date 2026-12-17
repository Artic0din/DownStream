import json
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp.test_utils import make_mocked_request

import downstream.downloader.core.config as config_module
from downstream.downloader.core.api import catalogue_handlers, cdm_devices
from downstream.downloader.core.api.errors import APIError, APIErrorCode


@pytest.fixture
def device_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    wvds, prds = tmp_path / "wvds", tmp_path / "prds"
    wvds.mkdir()
    prds.mkdir()
    for folder, extension in ((wvds, "wvd"), (prds, "prd")):
        for name in ("shared", "other"):
            path = folder / f"{name}.{extension}"
            path.write_bytes(b"synthetic device")
            path.chmod(0o600)
    # Route modules read the process config at call time. Patch that object, not a
    # binding captured when this module was imported.
    live = config_module.config
    monkeypatch.setattr(live.directories, "wvds", wvds)
    monkeypatch.setattr(live.directories, "prds", prds)
    monkeypatch.setattr(
        live,
        "serve",
        {
            "users": {
                "scoped": {"server_cdm": True, "devices": ["shared"], "playready_devices": ["other"]},
                "maintenance": {"admin": True, "playready_devices": ["shared"]},
                "denied": {},
            }
        },
    )
    return prds


@pytest.mark.asyncio
async def test_inventory_lists_only_devices_in_each_kind_scope(device_paths: Path) -> None:
    request = make_mocked_request("GET", "/api/cdm/devices", headers={"X-Secret-Key": "scoped"})
    response = await catalogue_handlers.list_cdm_devices(request)
    assert {(row["kind"], row["name"]) for row in json.loads(response.body)["devices"]} == {
        ("widevine", "shared"),
        ("playready", "other"),
    }


@pytest.mark.asyncio
async def test_inventory_skips_an_allowed_symlink_out_of_the_device_folder(device_paths: Path) -> None:
    allowed = config_module.config.directories.wvds / "shared.wvd"
    outside = device_paths.parent / "outside.wvd"
    outside.write_bytes(b"synthetic device")
    allowed.unlink()
    allowed.symlink_to(outside)
    request = make_mocked_request("GET", "/api/cdm/devices", headers={"X-Secret-Key": "scoped"})

    response = await catalogue_handlers.list_cdm_devices(request)

    assert {(row["kind"], row["name"]) for row in json.loads(response.body)["devices"]} == {("playready", "other")}


@pytest.mark.asyncio
async def test_inventory_keeps_its_scope_when_config_reloads(
    device_paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run_after_reload(function, *args):
        monkeypatch.setattr(config_module.config, "serve", {"users": {}})
        return function(*args)

    monkeypatch.setattr(cdm_devices.asyncio, "to_thread", run_after_reload)
    request = make_mocked_request("GET", "/api/cdm/devices", headers={"X-Secret-Key": "scoped"})

    response = await catalogue_handlers.list_cdm_devices(request)

    assert {(row["kind"], row["name"]) for row in json.loads(response.body)["devices"]} == {
        ("widevine", "shared"),
        ("playready", "other"),
    }


@pytest.mark.asyncio
async def test_inventory_requires_server_cdm_grant(device_paths: Path) -> None:
    request = make_mocked_request("GET", "/api/cdm/devices", headers={"X-Secret-Key": "denied"})
    with pytest.raises(APIError) as error:
        await catalogue_handlers.list_cdm_devices(request)
    assert error.value.error_code == APIErrorCode.FORBIDDEN


@pytest.mark.asyncio
async def test_device_test_accepts_an_allowed_widevine_device(
    device_paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body() -> dict[str, str]:
        return {"kind": "widevine", "name": "shared"}

    request = make_mocked_request("POST", "/api/cdm/devices/test", headers={"X-Secret-Key": "scoped"})
    monkeypatch.setattr(request, "json", body)
    monkeypatch.setattr(cdm_devices, "test_widevine", lambda path: {"ok": path.name == "shared.wvd"})

    response = await catalogue_handlers.test_cdm_device(request)

    assert json.loads(response.body)["ok"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "name"), [("widevine", "other"), ("playready", "shared")])
async def test_device_test_refuses_devices_outside_the_kind_scope(
    device_paths: Path, monkeypatch: pytest.MonkeyPatch, kind: str, name: str
) -> None:
    async def body() -> dict[str, str]:
        return {"kind": kind, "name": name}

    request = make_mocked_request("POST", "/api/cdm/devices/test", headers={"X-Secret-Key": "scoped"})
    monkeypatch.setattr(request, "json", body)
    vendor_test = Mock()
    monkeypatch.setattr(cdm_devices, "test_widevine", vendor_test)
    monkeypatch.setattr(cdm_devices, "test_playready", vendor_test)

    with pytest.raises(APIError) as error:
        await catalogue_handlers.test_cdm_device(request)

    assert error.value.error_code == APIErrorCode.FORBIDDEN
    vendor_test.assert_not_called()


@pytest.mark.asyncio
async def test_listed_admin_reprovision_requires_playready_scope(
    device_paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body() -> dict[str, str]:
        return {"name": "other"}

    request = make_mocked_request("POST", "/api/cdm/devices/reprovision", headers={"X-Secret-Key": "maintenance"})
    monkeypatch.setattr(request, "json", body)
    monkeypatch.setattr(cdm_devices, "reprovision_playready", lambda _: {"ok": True})

    with pytest.raises(APIError) as error:
        await catalogue_handlers.reprovision_cdm_device(request)
    assert error.value.error_code == APIErrorCode.FORBIDDEN


@pytest.mark.asyncio
async def test_maintenance_reprovision_keeps_a_private_backup(
    device_paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body() -> dict[str, str]:
        return {"name": "shared"}

    request = make_mocked_request("POST", "/api/cdm/devices/reprovision", headers={"X-Secret-Key": "maintenance"})
    monkeypatch.setattr(request, "json", body)
    chain = Mock()
    chain.get.return_value.get_type.return_value = cdm_devices.BCertCertType.DEVICE
    device = SimpleNamespace(
        group_key=object(),
        group_certificate=chain,
        dumps=lambda: b"replacement device",
    )
    monkeypatch.setattr(cdm_devices.PlayReadyDevice, "load", lambda _: device)
    monkeypatch.setattr(cdm_devices.ECCKey, "generate", lambda: object())
    monkeypatch.setattr(cdm_devices.Certificate, "new_leaf_cert", lambda **_: object())
    monkeypatch.setattr(cdm_devices, "describe_playready", lambda path: {"name": path.stem})

    response = await catalogue_handlers.reprovision_cdm_device(request)

    restored = device_paths / json.loads(response.body)["backup"]
    current = device_paths / "shared.prd"
    assert restored.read_bytes() == b"synthetic device"
    assert current.read_bytes() == b"replacement device"
    assert S_IMODE(restored.stat().st_mode) == S_IMODE(current.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_wvds_prd_fallback_is_listed_tested_and_reprovisioned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit Must-fix #4: .prd files in WVDs/ work identically across list, test, reprovision, and EmbeddedEngine."""
    from downstream.downloader.core.cdm.loader import find_device
    from downstream.downloader.core.engine import EmbeddedEngine

    wvds, prds = tmp_path / "WVDs", tmp_path / "PRDs"
    wvds.mkdir()
    prds.mkdir()
    fallback_prd = wvds / "fallback_tv.prd"
    fallback_prd.write_bytes(b"wvds prd")
    fallback_prd.chmod(0o600)
    # Primary in PRDs shadows duplicate stem in WVDs
    (prds / "dup.prd").write_bytes(b"prds dup")
    (wvds / "dup.prd").write_bytes(b"wvds dup")

    monkeypatch.setattr(config_module.config.directories, "wvds", wvds)
    monkeypatch.setattr(config_module.config.directories, "prds", prds)
    monkeypatch.setattr(config_module.config, "remote_cdm", [], raising=False)
    monkeypatch.setattr(config_module.config, "serve", {"users": {}})

    # Canonical discovery parity with loader.find_device
    loaded = find_device("fallback_tv")
    assert loaded is not None and loaded.system == "playready" and loaded.source == fallback_prd
    assert cdm_devices.device_path("playready", "fallback_tv") == fallback_prd
    assert cdm_devices.device_path("playready", "dup") == prds / "dup.prd"

    # GET /api/cdm/devices lists WVDs/*.prd and deduplicates dup.prd
    request = make_mocked_request("GET", "/api/cdm/devices")
    response = await catalogue_handlers.list_cdm_devices(request)
    names = [(row["kind"], row["name"]) for row in json.loads(response.body)["devices"]]
    assert names == [("playready", "dup"), ("playready", "fallback_tv")]

    # POST /api/cdm/devices/test resolves WVDs/*.prd instead of 404
    seen_paths: list[Path] = []
    monkeypatch.setattr(cdm_devices, "test_playready", lambda path: seen_paths.append(path) or {"ok": True, "keys": 1})
    engine = EmbeddedEngine()
    verdict = await engine.cdm.test_device("playready", "fallback_tv")
    assert verdict.ok is True and verdict.keys == 1
    assert seen_paths == [fallback_prd]

    # POST /api/cdm/devices/reprovision resolves WVDs/*.prd and writes 0600 backup next to it in WVDs/
    chain = Mock()
    chain.get.return_value.get_type.return_value = cdm_devices.BCertCertType.DEVICE
    device = SimpleNamespace(
        group_key=object(),
        group_certificate=chain,
        dumps=lambda: b"reprovisioned wvds prd",
    )
    monkeypatch.setattr(cdm_devices.PlayReadyDevice, "load", lambda _: device)
    monkeypatch.setattr(cdm_devices.ECCKey, "generate", lambda: object())
    monkeypatch.setattr(cdm_devices.Certificate, "new_leaf_cert", lambda **_: object())
    monkeypatch.setattr(cdm_devices, "describe_playready", lambda path: {"kind": "playready", "name": path.stem})

    reprov = await engine.cdm.reprovision_playready("fallback_tv")
    backup_file = wvds / reprov.backup
    assert backup_file.read_bytes() == b"wvds prd"
    assert fallback_prd.read_bytes() == b"reprovisioned wvds prd"
    assert S_IMODE(backup_file.stat().st_mode) == S_IMODE(fallback_prd.stat().st_mode) == 0o600
    # Backup (.bak) stays out of device discovery
    listed_after = await engine.cdm.list_devices()
    assert [row["name"] for row in listed_after] == ["dup", "fallback_tv"]


@pytest.mark.asyncio
async def test_denied_key_follows_a_config_installed_after_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routes read the process config at call time, including one installed after import."""
    wvds, prds = tmp_path / "wvds", tmp_path / "prds"
    wvds.mkdir()
    prds.mkdir()
    device = wvds / "shared.wvd"
    device.write_bytes(b"synthetic device")
    device.chmod(0o600)
    fresh = config_module.Config()
    fresh.directories.wvds = wvds
    fresh.directories.prds = prds
    fresh.serve = {"users": {"denied": {}}}
    monkeypatch.setattr(config_module, "config", fresh)

    request = make_mocked_request("GET", "/api/cdm/devices", headers={"X-Secret-Key": "denied"})
    with pytest.raises(APIError) as error:
        await catalogue_handlers.list_cdm_devices(request)

    assert error.value.error_code == APIErrorCode.FORBIDDEN
