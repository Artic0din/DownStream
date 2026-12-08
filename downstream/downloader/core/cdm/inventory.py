"""Unified CDM device inventory, certificate inspection, and ``cdm:`` route resolution.

This deep module owns the single canonical source of truth for:
- local device discovery and path resolution (``PRDs/*.prd`` -> ``WVDs/*.prd``, ``WVDs/*.wvd``),
- path-traversal and symlink-containment validation,
- real ``pywidevine`` / ``pyplayready`` certificate inspection (never exposing private keys),
- ``cdm:`` route parsing and device-name winner resolution across remote and local devices.

Keep imports light at module import time: ``pywidevine`` and ``pyplayready`` are imported lazily
when inspecting certificates so callers that only need path or route helpers pay zero startup cost.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

KINDS: tuple[str, str] = ("widevine", "playready")
SYSTEM_LABELS: dict[str, str] = {"widevine": "Widevine", "playready": "PlayReady"}
NAME_MAX = 255  # bytes: the per-component filename limit on ext4, APFS and NTFS
NO_CDM = "none"  # a service set to "none" uses no CDM at all (no DRM)
DrmSystem = Literal["widevine", "playready"]


class InvalidDeviceNameError(ValueError):
    """A device name is unusable, too long, or escapes its device directory."""


class DeviceNotFoundError(FileNotFoundError):
    """No local device file exists for the requested kind and name."""


@dataclass(frozen=True)
class CdmRoute:
    """Structured view of one service's ``cdm:`` config entry."""

    service: str
    widevine: str | None = None
    playready: str | None = None
    preferred: DrmSystem | None = None
    advanced: bool = False
    no_cdm: bool = False
    devices: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "widevine": self.widevine,
            "playready": self.playready,
            "preferred": self.preferred,
            "advanced": self.advanced,
            "no_cdm": self.no_cdm,
            "devices": list(self.devices),
        }


def normalize_kind(kind: str) -> DrmSystem:
    """Normalize ``widevine`` / ``playready`` (in any case) or raise ``InvalidDeviceNameError``."""
    lowered = str(kind or "").lower()
    if lowered == "widevine":
        return "widevine"
    if lowered == "playready":
        return "playready"
    raise InvalidDeviceNameError("kind must be widevine or playready")


def device_suffix(kind: str) -> str:
    """Canonical lowercase file extension for *kind* (``.wvd`` or ``.prd``)."""
    return ".prd" if normalize_kind(kind) == "playready" else ".wvd"


def system_label(kind: str) -> str:
    """Display label for *kind* (``Widevine`` or ``PlayReady``)."""
    return SYSTEM_LABELS[normalize_kind(kind)]


def device_search_folders(kind: str, wvds: Path, prds: Path) -> tuple[Path, ...]:
    """Canonical folder search order for *kind*: ``PRDs`` then ``WVDs`` for PlayReady; ``WVDs`` for Widevine."""
    if normalize_kind(kind) == "playready":
        return (prds, wvds)
    return (wvds,)


def validate_device_name(name: str, suffix: str) -> None:
    """Ensure *name* is a single safe path component within filesystem byte limits."""
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise InvalidDeviceNameError(f"Not a usable device name: {name!r}")
    try:
        oversized = len(os.fsencode(f"{name}{suffix}")) > NAME_MAX
    except UnicodeEncodeError:  # lone surrogates are not a filesystem name
        raise InvalidDeviceNameError(f"Not a usable device name: {name!r}") from None
    if oversized:
        raise InvalidDeviceNameError(f"Device name is too long: {name!r}")


def _is_contained(path: Path, folder: Path) -> bool:
    """Return True when *path* resolves directly inside *folder* (never escaping via symlink)."""
    try:
        return path.resolve().parent == folder.resolve()
    except (OSError, ValueError):
        return False


def resolve_device_path(kind: str, name: str, wvds: Path, prds: Path) -> Path:
    """Resolve *kind* + *name* across canonical folders (``PRDs/*.prd`` then ``WVDs/*.prd``, ``WVDs/*.wvd``).

    Raises :class:`InvalidDeviceNameError` for invalid names or symlinks escaping their folder,
    and :class:`DeviceNotFoundError` when no matching file exists.
    """
    normalized = normalize_kind(kind)
    suffix = device_suffix(normalized)
    validate_device_name(name, suffix)
    for folder in device_search_folders(normalized, wvds, prds):
        candidate = folder / f"{name}{suffix}"
        try:
            if candidate.resolve().parent != folder.resolve():
                raise InvalidDeviceNameError(f"Not a usable device name: {name!r}")
            if candidate.is_file():
                return candidate
        except InvalidDeviceNameError:
            raise
        except (OSError, ValueError):
            raise InvalidDeviceNameError(f"Not a usable device name: {name!r}") from None
    raise DeviceNotFoundError(f"No {normalized} device called {name!r}")


def describe_widevine(path: Path) -> dict[str, Any]:
    """Read public certificate metadata from a ``.wvd`` via ``pywidevine``; unreadable files still list."""
    found: dict[str, Any] = {"kind": "widevine", "name": path.stem}
    try:
        from pywidevine.device import Device as WidevineDevice
        from pywidevine.device import DeviceTypes

        device = WidevineDevice.load(path)
        info = (
            {entry.name: entry.value for entry in device.client_id.client_info} if device.client_id is not None else {}
        )
        found |= {
            "system_id": device.system_id,
            "level": f"L{device.security_level}",
            "type": {DeviceTypes.CHROME: "Chrome", DeviceTypes.ANDROID: "Android"}.get(device.type, str(device.type)),
            # the FileHashes message exists even when empty; its payload is what matters (as `wvd parse` reads it)
            "vmp": bool(device.client_id.vmp_data) if device.client_id is not None else False,
        }
        for key, field in (
            ("company_name", "company"),
            ("model_name", "model"),
            ("product_name", "product"),
            ("architecture", "architecture"),
            ("widevine_cdm_version", "cdm_version"),
            ("security_patch_level", "patch_level"),
            ("build_info", "build"),
        ):
            if info.get(key):
                found[field] = info[key]
    except Exception as e:  # a corrupt or v1 file: listed, but nothing the API can say about it
        found |= {"unreadable": True, "error": str(e)}
    return found


def describe_playready(path: Path) -> dict[str, Any]:
    """Read public certificate metadata from a ``.prd`` via ``pyplayready``; unreadable files still list."""
    found: dict[str, Any] = {"kind": "playready", "name": path.stem}
    try:
        from pyplayready.device import Device as PlayReadyDevice
        from pyplayready.device.structs import DeviceStructs

        device = PlayReadyDevice.load(path)
        found |= {
            "level": f"SL{device.security_level}",
            "company": device.group_certificate.get_name(),
            "certificates": device.group_certificate.count(),
            "reprovisionable": device.group_key is not None,
        }
        try:
            found["version"] = DeviceStructs.prd.parse(path.read_bytes())["version"]
        except Exception:
            pass  # version is nice to have; the chain above already loaded
    except Exception as e:
        found |= {"unreadable": True, "error": str(e)}
    return found


def describe_device(path: Path, kind: str) -> dict[str, Any]:
    """Inspect a local Widevine or PlayReady device file using its real DRM library."""
    if normalize_kind(kind) == "playready":
        return describe_playready(path)
    return describe_widevine(path)


def list_devices(
    wvds: Path,
    prds: Path,
    *,
    widevine_scope: frozenset[str] | None = None,
    playready_scope: frozenset[str] | None = None,
    describe_wv: Callable[[Path], dict[str, Any]] | None = None,
    describe_pr: Callable[[Path], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Describe routable Widevine (``WVDs/*.wvd``) and PlayReady (``PRDs/*.prd``, ``WVDs/*.prd``) files.

    PlayReady stems are deduplicated with ``PRDs/`` taking precedence over ``WVDs/``, matching
    :func:`downstream.downloader.core.cdm.loader.find_device`. Symlinks escaping their folder are skipped.
    """
    wv_inspector = describe_wv or describe_widevine
    pr_inspector = describe_pr or describe_playready
    devices: list[dict[str, Any]] = []
    for kind, scope, inspector in (
        ("widevine", widevine_scope, wv_inspector),
        ("playready", playready_scope, pr_inspector),
    ):
        suffix = device_suffix(kind)
        stems: dict[str, None] = {}
        for folder in device_search_folders(kind, wvds, prds):
            if not folder.is_dir():
                continue
            for path in folder.iterdir():
                # exact suffix: what serve itself globs, and no recovery copies (.bak)
                if path.suffix != suffix or (scope is not None and path.stem not in scope):
                    continue
                stems.setdefault(path.stem, None)
        for stem in sorted(stems, key=str.lower):
            try:
                resolved = resolve_device_path(kind, stem, wvds, prds)
            except (InvalidDeviceNameError, DeviceNotFoundError):
                # what test and reprovision refuse, such as a symlink out of the folder
                continue
            devices.append(inspector(resolved))
    return devices


def _resolves_canonically(kind: str, name: str, wvds: Path, prds: Path) -> bool:
    """Return True when *kind* + *name* resolves cleanly through :func:`resolve_device_path`.

    Because :func:`loader.find_device` resolves PlayReady before Widevine and stops on an escaping
    symlink, Widevine names shadowed by an escaping PlayReady symlink are rejected here too.
    """
    normalized = normalize_kind(kind)
    if normalized == "widevine":
        try:
            resolve_device_path("playready", name, wvds, prds)
        except InvalidDeviceNameError:
            return False
        except DeviceNotFoundError:
            pass
    try:
        resolve_device_path(normalized, name, wvds, prds)
    except (InvalidDeviceNameError, DeviceNotFoundError):
        return False
    return True


def describe_local_entry(
    path: Path,
    kind: str,
    *,
    folder: Path | None = None,
    wvds: Path | None = None,
    prds: Path | None = None,
    inspect: bool = True,
    inspector: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build one local inventory record for UI and route resolution.

    Regular files are inspected via ``pywidevine`` / ``pyplayready`` when *inspect* is True;
    PlayReady certificate folders carry empty metadata and ``routable=False``.
    """
    normalized = normalize_kind(kind)
    label = SYSTEM_LABELS[normalized]
    suffix = device_suffix(normalized)
    is_dir = path.is_dir()
    contained = folder is None or _is_contained(path, folder)
    info: dict[str, Any] | None = None
    level = ""
    kind_of = ""
    if not is_dir and inspect and contained:
        fn = inspector or (describe_playready if normalized == "playready" else describe_widevine)
        info = fn(path)
        if not info.get("unreadable"):
            level = str(info.get("level") or "")
            kind_of = str(info.get("type") or "")
    routable = not is_dir and contained and path.with_suffix(suffix).is_file()
    if routable and wvds is not None and prds is not None:
        routable = _resolves_canonically(normalized, path.stem, wvds, prds)
    return {
        "name": path.stem if not is_dir else path.name,
        "kind": label,
        "level": level,
        "type": kind_of,
        "folder": is_dir,
        "size": path.stat().st_size if not is_dir else None,
        "routable": routable,
        "info": info,
    }


def scan_local_devices(
    wvds: Path,
    prds: Path,
    *,
    include_folders: bool = True,
    inspect: bool = True,
    widevine_scope: frozenset[str] | None = None,
    playready_scope: frozenset[str] | None = None,
    describe_wv: Callable[[Path], dict[str, Any]] | None = None,
    describe_pr: Callable[[Path], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Scan local CDM devices in canonical order (``WVDs/*.wvd``, ``PRDs/*.prd``, ``WVDs/*.prd``).

    Includes unroutable mixed-case files and (when *include_folders* is True) PlayReady certificate
    directories in ``PRDs/`` so management UIs can display and delete them. Only a routable primary
    ``PRDs/*.prd`` shadows a ``WVDs/*.prd`` fallback of the same stem.
    """
    wv_inspector = describe_wv or describe_widevine
    pr_inspector = describe_pr or describe_playready
    found: dict[tuple[str, bool, str], dict[str, Any]] = {}
    for folder, kind, suffix, scope, inspector in (
        (wvds, "widevine", ".wvd", widevine_scope, wv_inspector),
        (prds, "playready", ".prd", playready_scope, pr_inspector),
        (wvds, "playready", ".prd", playready_scope, pr_inspector),
    ):
        if not folder.is_dir():
            continue
        for path in sorted(folder.iterdir(), key=lambda p: (p.name.lower(), p.suffix != suffix)):
            is_device_file = path.is_file() and path.suffix.lower() == suffix
            is_prd_folder = (
                include_folders
                and kind == "playready"
                and folder == prds
                and path.is_dir()
                and not path.name.startswith(".")
            )
            if not (is_device_file or is_prd_folder):
                continue
            item_name = path.stem if is_device_file else path.name
            if scope is not None and item_name not in scope:
                continue
            try:
                device = describe_local_entry(
                    path,
                    kind,
                    folder=folder,
                    wvds=wvds,
                    prds=prds,
                    inspect=inspect,
                    inspector=inspector,
                )
            except FileNotFoundError:
                continue
            key = (device["kind"], bool(device["folder"]), device["name"])
            # Only a resolvable primary PRD can shadow the fallback in WVDs.
            if key not in found or (device["routable"] and not found[key]["routable"]):
                found[key] = device
    return list(found.values())


def list_routable_device_names(
    wvds: Path,
    prds: Path,
    remote_cdm: Sequence[Any] = (),
) -> list[str]:
    """Canonical deduplicated list of routable device names (``WVDs/*.wvd``, ``PRDs/*.prd``, ``WVDs/*.prd``, ``remote_cdm``)."""
    names: list[str] = []
    for folder, kind, suffix in ((wvds, "widevine", ".wvd"), (prds, "playready", ".prd"), (wvds, "playready", ".prd")):
        if not folder.is_dir():
            continue
        for path in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            if path.is_file() and path.suffix == suffix and _resolves_canonically(kind, path.stem, wvds, prds):
                names.append(path.stem)
    for entry in remote_cdm or ():
        if isinstance(entry, dict) and entry.get("name"):
            names.append(str(entry["name"]))
    return list(dict.fromkeys(names))


def names_in(value: Any) -> set[str]:
    """The device names referenced in a ``cdm:`` entry (scalar or nested rule mapping)."""
    if isinstance(value, str):
        return {value} if value else set()
    if isinstance(value, dict):
        return set().union(*(names_in(v) for v in value.values())) if value else set()
    return set()


def remote_system(entry: dict[str, Any]) -> str:
    """Display DRM system label (``PlayReady`` or ``Widevine``) for a ``remote_cdm`` entry."""
    from downstream.downloader.core.cdm.loader import entry_system

    return "PlayReady" if entry_system(entry) == "playready" else "Widevine"


def resolve_inventory_winners(
    local: Sequence[dict[str, Any]],
    remote: Sequence[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, set[str]]]:
    """Resolve name-to-device precedence matching :func:`loader.find_device`.

    Order: ``remote_cdm`` -> local PlayReady files -> local Widevine files -> local folders.
    Non-routable entries are excluded from name resolution.
    """
    prd_files = [d for d in local if d["kind"] == "PlayReady" and not d.get("folder")]
    other_local = sorted(
        (d for d in local if d["kind"] == "Widevine" or d.get("folder")),
        key=lambda d: bool(d.get("folder")),
    )
    winners: dict[str, dict[str, Any]] = {}
    all_kinds: dict[str, set[str]] = {}
    for device in [*remote, *prd_files, *other_local]:
        if not device.get("routable", True):
            continue
        winners.setdefault(device["name"], device)
        all_kinds.setdefault(device["name"], set()).add(device["kind"])
    kinds = {name: d["kind"] for name, d in winners.items()}
    return winners, kinds, all_kinds


def resolve_route(service: str, raw_value: Any, kind_by_name: Mapping[str, str]) -> CdmRoute:
    """Parse one service's ``cdm:`` entry into a structured :class:`CdmRoute`.

    Scalar device names resolve their DRM system strictly from *kind_by_name* (built from the real
    inventory + ``remote_cdm``), defaulting to Widevine when the named device does not exist.
    """
    if raw_value is None or raw_value == "":
        return CdmRoute(service)
    if raw_value == NO_CDM:
        return CdmRoute(service, no_cdm=True)
    if isinstance(raw_value, str):
        kind = kind_by_name.get(raw_value)
        if isinstance(kind, str) and kind.lower() == "playready":
            return CdmRoute(
                service,
                playready=raw_value,
                preferred="playready",
                devices=(raw_value,),
            )
        return CdmRoute(service, widevine=raw_value, preferred="widevine", devices=(raw_value,))
    if isinstance(raw_value, dict) and all(isinstance(k, str) for k in raw_value):
        slots = {k.lower(): v for k, v in raw_value.items()}
        if (
            slots
            and len(slots) == len(raw_value)
            and slots.keys() <= {"widevine", "playready"}
            and all(v is None or isinstance(v, str) and v != NO_CDM for v in slots.values())
        ):
            active = tuple(v for v in slots.values() if v)
            if active:
                first = next(iter(slots))
                if first == "playready" and not slots["playready"]:
                    return CdmRoute(service, widevine=slots["widevine"], devices=active)
                return CdmRoute(
                    service,
                    slots.get("widevine") or None,
                    slots.get("playready") or None,
                    "widevine" if first == "widevine" and slots.get("widevine") else "playready",
                    devices=active,
                )
            return CdmRoute(service)
    return CdmRoute(service, advanced=True, devices=tuple(sorted(names_in(raw_value))))
