"""Owner-only NTFS files for SessionStore on Windows, through stdlib ctypes.

POSIX gets these guarantees from O_NOFOLLOW, fstat ownership and mode 0o600. On Windows a
new file gets a protected owner-only DACL as it is created, every open uses
FILE_FLAG_OPEN_REPARSE_POINT so a link is opened as itself, and the owner and DACL are read
from the opened handle, so no other path lookup sits between the check and the use.
"""

from __future__ import annotations

import ctypes
import functools
import struct
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any

__all__ = ["create_new", "foreign_owner_or_access", "open_existing", "open_lock", "restrict_to_owner"]

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_WRITE_DAC = 0x00040000
_SHARE_ALL = 0x1 | 0x2 | 0x4  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, as os.replace needs
_CREATE_NEW = 1
_OPEN_EXISTING = 3
_OPEN_ALWAYS = 4
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x1
_DACL_SECURITY_INFORMATION = 0x4
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SDDL_REVISION_1 = 1
_TOKEN_QUERY = 0x8
_TOKEN_USER = 1

_SE_DACL_PRESENT = 0x0004
_SE_SELF_RELATIVE = 0x8000
_ACCESS_ALLOWED_ACE_TYPE = 0x0
_ACCESS_DENIED_ACE_TYPE = 0x1
_INHERIT_ONLY_ACE = 0x08
# Rights that read or change the bytes, or rewrite the DACL or owner to gain them.
_EXPOSING_RIGHTS = (
    0x1  # FILE_READ_DATA
    | 0x2  # FILE_WRITE_DATA
    | 0x4  # FILE_APPEND_DATA
    | 0x00040000  # WRITE_DAC
    | 0x00080000  # WRITE_OWNER
    | 0x10000000  # GENERIC_ALL
    | 0x40000000  # GENERIC_WRITE
    | 0x80000000  # GENERIC_READ
)
# SYSTEM and Administrators read any file through their privileges, and profile folders grant them
# by inheritance; OWNER RIGHTS applies to the owner, which is checked separately.
_TRUSTED_SIDS = frozenset({"S-1-5-18", "S-1-5-32-544", "S-1-3-4"})

_kernel32: Any = None
_advapi32: Any = None
_msvcrt: Any = None

if sys.platform == "win32":
    import msvcrt as _msvcrt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _pointer = ctypes.POINTER(ctypes.c_void_p)
    for _function, _argtypes, _restype in (
        (
            _kernel32.CreateFileW,
            (
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ),
            wintypes.HANDLE,
        ),
        (_kernel32.CloseHandle, (wintypes.HANDLE,), wintypes.BOOL),
        (_kernel32.LocalFree, (ctypes.c_void_p,), ctypes.c_void_p),
        (_kernel32.GetCurrentProcess, (), wintypes.HANDLE),
        (_advapi32.OpenProcessToken, (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)), wintypes.BOOL),
        (
            _advapi32.GetTokenInformation,
            (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)),
            wintypes.BOOL,
        ),
        (_advapi32.GetLengthSid, (ctypes.c_void_p,), wintypes.DWORD),
        (
            _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW,
            (wintypes.LPCWSTR, wintypes.DWORD, _pointer, ctypes.POINTER(wintypes.ULONG)),
            wintypes.BOOL,
        ),
        (
            _advapi32.GetSecurityInfo,
            (wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, _pointer, _pointer, _pointer, _pointer, _pointer),
            wintypes.DWORD,
        ),
        (_advapi32.GetSecurityDescriptorLength, (ctypes.c_void_p,), wintypes.DWORD),
        (
            _advapi32.GetSecurityDescriptorDacl,
            (ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), _pointer, ctypes.POINTER(wintypes.BOOL)),
            wintypes.BOOL,
        ),
        (
            _advapi32.SetSecurityInfo,
            (
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.DWORD,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ),
            wintypes.DWORD,
        ),
    ):
        _function.argtypes = _argtypes
        _function.restype = _restype


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_uint32),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


def _winerror(code: int | None = None, path: Path | None = None) -> OSError:
    """OSError for a Win32 error code; on Windows its winerror picks the subclass, such as FileNotFoundError."""
    code = ctypes.get_last_error() if code is None else code  # type: ignore[attr-defined]
    return OSError(None, ctypes.FormatError(code), None if path is None else str(path), code)  # type: ignore[attr-defined]


def _sid_at(blob: bytes, offset: int) -> str:
    revision, count = struct.unpack_from("<BB", blob, offset)
    authority = int.from_bytes(blob[offset + 2 : offset + 8], "big")
    return "-".join(["S", str(revision), str(authority), *map(str, struct.unpack_from(f"<{count}I", blob, offset + 8))])


def _foreign_owner_or_access(descriptor: bytes, user: str) -> tuple[bool, bool]:
    """Read a self-relative security descriptor: is the owner, or any read/write grant, someone else?"""
    trusted = _TRUSTED_SIDS | {user}
    try:
        _, _, control, owner_at, _, _, dacl_at = struct.unpack_from("<BBHIIII", descriptor)
        if not control & _SE_SELF_RELATIVE:
            return True, True
        foreign_owner = not owner_at or _sid_at(descriptor, owner_at) not in trusted
        if not control & _SE_DACL_PRESENT or not dacl_at:
            return foreign_owner, True  # a NULL DACL grants everyone full access
        (ace_count,) = struct.unpack_from("<H", descriptor, dacl_at + 4)
        ace_at = dacl_at + 8
        for _ in range(ace_count):
            ace_type, flags, size, mask = struct.unpack_from("<BBHI", descriptor, ace_at)
            sid_at, ace_at = ace_at + 8, ace_at + size
            if ace_type == _ACCESS_DENIED_ACE_TYPE or flags & _INHERIT_ONLY_ACE or not mask & _EXPOSING_RIGHTS:
                continue
            # Object and callback ACEs keep their SID elsewhere; a grant this code cannot attribute is foreign.
            if ace_type != _ACCESS_ALLOWED_ACE_TYPE or _sid_at(descriptor, sid_at) not in trusted:
                return foreign_owner, True
        return foreign_owner, False
    except struct.error:
        return True, True


@functools.cache
def _user_sid() -> str:
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise _winerror()
    try:
        size = wintypes.DWORD()
        _advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not _advapi32.GetTokenInformation(token, _TOKEN_USER, buffer, size, ctypes.byref(size)):
            raise _winerror()
    finally:
        _kernel32.CloseHandle(token)
    sid = ctypes.c_void_p.from_buffer(buffer).value  # TOKEN_USER starts with the user's PSID
    return _sid_at(ctypes.string_at(sid, _advapi32.GetLengthSid(sid)), 0)


@contextmanager
def _owner_only_descriptor() -> Iterator[int]:
    user = _user_sid()
    descriptor = ctypes.c_void_p()
    sddl = f"O:{user}D:P(A;;FA;;;{user})"  # owner and sole full-access grant: this user; P blocks inheritance
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, _SDDL_REVISION_1, ctypes.byref(descriptor), None
    ):
        raise _winerror()
    if descriptor.value is None:
        raise OSError("Windows returned no security descriptor for a private file")
    try:
        yield descriptor.value
    finally:
        _kernel32.LocalFree(descriptor)


def _create_file(path: Path, access: int, disposition: int, security: int | None) -> int:
    attributes = None if security is None else _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), security, 0)
    handle = _kernel32.CreateFileW(
        str(path),
        access,
        _SHARE_ALL,
        None if attributes is None else ctypes.byref(attributes),
        disposition,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle is None or handle == _INVALID_HANDLE_VALUE:
        raise _winerror(path=path)
    try:
        return int(_msvcrt.open_osfhandle(handle, 0))
    except BaseException:
        _kernel32.CloseHandle(handle)
        raise


def create_new(path: Path) -> int:
    """Create ``path`` exclusively with an owner-only protected DACL; return a read-write descriptor."""
    with _owner_only_descriptor() as security:
        return _create_file(path, _GENERIC_READ | _GENERIC_WRITE, _CREATE_NEW, security)


def open_existing(path: Path) -> int:
    """Open an existing file read-only; a reparse point is opened as itself, never followed."""
    return _create_file(path, _GENERIC_READ, _OPEN_EXISTING, None)


def open_lock(path: Path) -> int:
    """Open or create a lock file without following a reparse point; a new one is owner-only."""
    with _owner_only_descriptor() as security:
        return _create_file(path, _GENERIC_READ | _GENERIC_WRITE | _WRITE_DAC, _OPEN_ALWAYS, security)


def foreign_owner_or_access(fd: int) -> tuple[bool, bool]:
    """Return (foreign owner, foreign read/write grant) for the file open on ``fd``, read from its handle."""
    descriptor = ctypes.c_void_p()
    error = _advapi32.GetSecurityInfo(
        _msvcrt.get_osfhandle(fd),
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if error:
        raise _winerror(error)
    try:
        blob = ctypes.string_at(descriptor.value, _advapi32.GetSecurityDescriptorLength(descriptor))
    finally:
        _kernel32.LocalFree(descriptor)
    return _foreign_owner_or_access(blob, _user_sid())


def restrict_to_owner(fd: int) -> None:
    """Replace the DACL of the file open on ``fd`` (opened with WRITE_DAC) with a protected owner-only one."""
    with _owner_only_descriptor() as security:
        present, dacl, defaulted = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
        if not _advapi32.GetSecurityDescriptorDacl(
            security, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ):
            raise _winerror()
        error = _advapi32.SetSecurityInfo(
            _msvcrt.get_osfhandle(fd),
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            dacl,
            None,
        )
    if error:
        raise _winerror(error)
