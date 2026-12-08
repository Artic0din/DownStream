"""Embedded Engine implementation for CDM device inspection, testing, and reprovisioning."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from downstream.downloader.core.api import cdm_devices
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.engine.runtime import EngineRuntime
from downstream.downloader.core.engine.types import CdmReprovisionResult, CdmTestResult


class EmbeddedCdm:
    """In-process Widevine and PlayReady CDM device operations."""

    def __init__(self, runtime: EngineRuntime) -> None:
        self._runtime = runtime

    async def list_devices(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]:
        async def _op(eff_policy: KeyPolicy) -> list[dict[str, Any]]:
            return await cdm_devices.list_cdm_devices_for(eff_policy)

        return await self._runtime.run("list_cdm_devices", _op, policy=policy)

    async def inventory(
        self,
        wvds: Path | None = None,
        prds: Path | None = None,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]:
        async def _op(eff_policy: KeyPolicy) -> list[dict[str, Any]]:
            return await cdm_devices.scan_cdm_inventory_for(eff_policy, wvds=wvds, prds=prds)

        return await self._runtime.run("cdm_inventory", _op, policy=policy)

    async def test_device(
        self,
        kind: str,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
    ) -> CdmTestResult:
        async def _op(eff_policy: KeyPolicy) -> CdmTestResult:
            verdict = await cdm_devices.test_cdm_device_for(kind, name, eff_policy, wvds=wvds, prds=prds)
            return CdmTestResult(
                ok=bool(verdict.get("ok")),
                revoked=bool(verdict.get("revoked", False)),
                error=str(verdict["error"]) if verdict.get("error") is not None else None,
                keys=int(verdict["keys"]) if verdict.get("keys") is not None else None,
            )

        return await self._runtime.run("test_cdm_device", _op, policy=policy)

    async def reprovision_playready(
        self,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
    ) -> CdmReprovisionResult:
        async def _op(eff_policy: KeyPolicy) -> CdmReprovisionResult:
            res = await cdm_devices.reprovision_cdm_device_for(name, eff_policy, wvds=wvds, prds=prds)
            return CdmReprovisionResult(backup=str(res["backup"]), device=dict(res["device"]))

        return await self._runtime.run("reprovision_cdm_device", _op, policy=policy)
