"""SessionStore on Windows NTFS, with kernel32, advapi32 and msvcrt replaced by an in-memory fake.

The fake keeps each file's security descriptor by inode, as NTFS keeps a DACL with the file across a
rename, and serves real descriptors as handles, so these tests run on POSIX and Windows alike.
"""

from __future__ import annotations

import ctypes
import functools
import os
import stat
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from downstream.services._common import session_files, windows_files
from downstream.services._common.session_files import SessionStore, UnsafeSessionFileError

USER = "S-1-5-21-1004336348-1177238915-682003330-1001"
OTHER_USER = "S-1-5-21-1004336348-1177238915-682003330-1002"
SYSTEM = "S-1-5-18"
ADMINISTRATORS = "S-1-5-32-544"
USERS = "S-1-5-32-545"
AUTHENTICATED_USERS = "S-1-5-11"
EVERYONE = "S-1-1-0"

FILE_ALL_ACCESS = 0x001F01FF
FILE_GENERIC_READ = 0x00120089
READ_AND_EXECUTE = 0x001200A9
MODIFY = 0x001301BF
READ_ATTRIBUTES_ONLY = 0x00100080  # SYNCHRONIZE | FILE_READ_ATTRIBUTES
INHERITED_ACE = 0x10
INHERIT_ONLY_ACE = 0x08
O_BINARY = getattr(os, "O_BINARY", 0)


def private_file(path: Path, text: str) -> Path:
    """A file POSIX already treats as owner-only, so only its NTFS descriptor decides."""
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def sid(text: str) -> bytes:
    _, revision, authority, *subs = text.split("-")
    return (
        struct.pack("<BB", int(revision), len(subs))
        + int(authority).to_bytes(6, "big")
        + struct.pack(f"<{len(subs)}I", *map(int, subs))
    )


def ace(who: str, mask: int, *, ace_type: int = 0, flags: int = 0) -> bytes:
    body = struct.pack("<I", mask) + sid(who)
    return struct.pack("<BBH", ace_type, flags, 4 + len(body)) + body


def descriptor(owner: str | None, aces: list[bytes] | None, *, self_relative: bool = True) -> bytes:
    """Build a security descriptor as GetSecurityInfo returns it; ``aces=None`` means a NULL DACL."""
    control = 0x8000 if self_relative else 0
    owner_blob = sid(owner) if owner else b""
    dacl_blob = b""
    dacl_at = 0
    if aces is not None:
        control |= 0x0004 | 0x1000  # SE_DACL_PRESENT | SE_DACL_PROTECTED
        body = b"".join(aces)
        dacl_blob = struct.pack("<BBHHH", 2, 0, 8 + len(body), len(aces), 0) + body
        dacl_at = 20 + len(owner_blob)
    return struct.pack("<BBHIIII", 1, 0, control, 20 if owner else 0, 0, 0, dacl_at) + owner_blob + dacl_blob


OWNER_ONLY = descriptor(USER, [ace(USER, FILE_ALL_ACCESS)])
PROFILE_INHERITED = descriptor(
    USER,
    [
        ace(SYSTEM, FILE_ALL_ACCESS, flags=INHERITED_ACE),
        ace(ADMINISTRATORS, FILE_ALL_ACCESS, flags=INHERITED_ACE),
        ace(USER, FILE_ALL_ACCESS, flags=INHERITED_ACE),
    ],
)
SHARED_FOLDER_INHERITED = descriptor(
    USER,
    [
        ace(ADMINISTRATORS, FILE_ALL_ACCESS, flags=INHERITED_ACE),
        ace(USERS, READ_AND_EXECUTE, flags=INHERITED_ACE),
        ace(AUTHENTICATED_USERS, MODIFY, flags=INHERITED_ACE),
    ],
)
OTHER_OWNER = descriptor(OTHER_USER, [ace(USER, FILE_ALL_ACCESS)])  # the owner can always rewrite the DACL


@pytest.mark.parametrize(
    ("security", "expected"),
    [
        (OWNER_ONLY, (False, False)),
        (PROFILE_INHERITED, (False, False)),
        (descriptor(ADMINISTRATORS, [ace(USER, FILE_ALL_ACCESS)]), (False, False)),
        (descriptor(USER, [ace("S-1-3-4", FILE_ALL_ACCESS)]), (False, False)),
        (descriptor(USER, []), (False, False)),
        (SHARED_FOLDER_INHERITED, (False, True)),
        (descriptor(USER, [ace(USER, FILE_ALL_ACCESS), ace(EVERYONE, 0x80000000)]), (False, True)),
        (descriptor(USER, [ace(USER, FILE_ALL_ACCESS), ace(OTHER_USER, 0x00040000)]), (False, True)),
        (descriptor(USER, [ace(USER, FILE_ALL_ACCESS), ace(OTHER_USER, READ_ATTRIBUTES_ONLY)]), (False, False)),
        (descriptor(USER, [ace(EVERYONE, FILE_ALL_ACCESS, ace_type=1), ace(USER, FILE_ALL_ACCESS)]), (False, False)),
        (descriptor(USER, [ace(USERS, FILE_ALL_ACCESS, flags=INHERIT_ONLY_ACE)]), (False, False)),
        (descriptor(USER, [ace(USER, FILE_GENERIC_READ, ace_type=9)]), (False, True)),
        (descriptor(USER, None), (False, True)),
        (OTHER_OWNER, (True, False)),
        (descriptor(None, [ace(USER, FILE_ALL_ACCESS)]), (True, False)),
        (descriptor(USER, [ace(USER, FILE_ALL_ACCESS)], self_relative=False), (True, True)),
        (OWNER_ONLY[:30], (True, True)),
    ],
    ids=[
        "owner-only",
        "profile-inherited",
        "elevated-owner",
        "owner-rights",
        "empty-dacl",
        "shared-folder-users",
        "everyone-generic-read",
        "other-user-write-dac",
        "other-user-attributes-only",
        "deny-everyone",
        "inherit-only-users",
        "callback-ace",
        "null-dacl",
        "other-owner",
        "no-owner",
        "absolute-descriptor",
        "truncated",
    ],
)
def test_foreign_owner_or_access_reads_owner_and_dacl(security: bytes, expected: tuple[bool, bool]) -> None:
    assert windows_files._foreign_owner_or_access(security, USER) == expected


class FakeWin32:
    """kernel32, advapi32 and msvcrt in one object; a handle is a real descriptor of the same number."""

    INVALID = ctypes.c_void_p(-1).value

    def __init__(self, default_security: bytes = SHARED_FOLDER_INHERITED) -> None:
        self.default_security = default_security
        self.security: dict[int, bytes] = {}
        self.created: list[dict[str, Any]] = []
        self.sddl: list[str] = []
        self.freed: list[int | None] = []
        self.closed: list[int] = []
        self.last_error: OSError | None = None
        self.osfhandle_error: OSError | None = None
        self._buffers: dict[int, ctypes.Array[ctypes.c_char]] = {}
        self._user_sid = self._keep(sid(USER))

    def _keep(self, blob: bytes) -> int:
        buffer = ctypes.create_string_buffer(blob, len(blob))
        address = ctypes.addressof(buffer)
        self._buffers[address] = buffer
        return address

    def security_of(self, path: Path) -> bytes:
        return self.security.get(path.stat().st_ino, self.default_security)

    # kernel32
    def CreateFileW(self, path, access, share, attributes, disposition, flags, template):
        security = None if attributes is None else attributes._obj.lpSecurityDescriptor
        self.created.append(
            {"path": path, "access": access, "share": share, "security": security, "disposition": disposition}
        )
        assert flags & 0x00200000, "every open must use FILE_FLAG_OPEN_REPARSE_POINT"
        os_flags = {1: os.O_CREAT | os.O_EXCL | os.O_RDWR, 3: os.O_RDONLY, 4: os.O_CREAT | os.O_RDWR}[disposition]
        existed = os.path.exists(path)
        try:
            handle = os.open(path, os_flags | O_BINARY, 0o600)
        except OSError as error:
            self.last_error = error
            return self.INVALID
        if security is not None and not existed:
            self.security[os.fstat(handle).st_ino] = OWNER_ONLY
        return handle

    def CloseHandle(self, handle):
        self.closed.append(int(handle.value) if isinstance(handle, ctypes.c_void_p) else int(handle))
        return 1

    def LocalFree(self, pointer):
        self.freed.append(pointer.value if isinstance(pointer, ctypes.c_void_p) else pointer)

    def GetCurrentProcess(self):
        return self.INVALID

    # advapi32
    def OpenProcessToken(self, process, access, token):
        assert process == self.INVALID and access == 0x8
        token._obj.value = 4242
        return 1

    def GetTokenInformation(self, token, information_class, buffer, size, needed):
        assert information_class == 1
        if buffer is None:
            needed._obj.value = 16
            return 0
        ctypes.c_void_p.from_buffer(buffer).value = self._user_sid
        return 1

    def GetLengthSid(self, pointer):
        return len(sid(USER)) if pointer == self._user_sid else 0

    def ConvertStringSecurityDescriptorToSecurityDescriptorW(self, sddl, revision, pointer, size):
        assert revision == 1
        self.sddl.append(sddl)
        pointer._obj.value = self._keep(OWNER_ONLY)
        return 1

    def GetSecurityInfo(self, handle, object_type, information, owner, group, dacl, sacl, pointer):
        assert object_type == 1 and information == 0x1 | 0x4
        blob = self.security.get(os.fstat(handle).st_ino, self.default_security)
        pointer._obj.value = self._keep(blob)
        return 0

    def GetSecurityDescriptorLength(self, pointer):
        return len(self._buffers[pointer.value])

    # msvcrt
    def open_osfhandle(self, handle, flags):
        if self.osfhandle_error is not None:
            raise self.osfhandle_error
        return handle

    def get_osfhandle(self, fd):
        return fd


@pytest.fixture
def win32(monkeypatch: pytest.MonkeyPatch) -> FakeWin32:
    fake = FakeWin32()
    for name in ("_kernel32", "_advapi32", "_msvcrt"):
        monkeypatch.setattr(windows_files, name, fake)
    monkeypatch.setattr(windows_files, "_user_sid", functools.cache(windows_files._user_sid.__wrapped__))

    def winerror(code: int | None = None, path: Path | None = None) -> OSError:
        error = fake.last_error if code is None else OSError(f"Windows error {code}")
        assert error is not None
        return error

    monkeypatch.setattr(windows_files, "_winerror", winerror)
    monkeypatch.setattr(session_files, "_WINDOWS", True)
    return fake


def test_user_sid_comes_from_the_process_token(win32: FakeWin32) -> None:
    assert windows_files._user_sid() == USER
    assert win32.closed == [4242]


def test_create_new_sets_a_protected_owner_only_dacl_at_creation(tmp_path: Path, win32: FakeWin32) -> None:
    target = tmp_path / "new.tmp"
    fd = windows_files.create_new(target)
    os.close(fd)

    [created] = win32.created
    assert created["disposition"] == 1  # CREATE_NEW
    assert created["access"] == 0x80000000 | 0x40000000
    assert created["share"] == 0x7
    assert created["security"] is not None
    assert win32.sddl == [f"O:{USER}D:P(A;;FA;;;{USER})"]
    assert win32.freed == [created["security"]]
    assert win32.security_of(target) == OWNER_ONLY
    with pytest.raises(FileExistsError):
        windows_files.create_new(target)


def test_open_existing_opens_the_entry_itself_without_a_new_dacl(tmp_path: Path, win32: FakeWin32) -> None:
    target = tmp_path / "session.json"
    target.write_text("{}", encoding="utf-8")

    os.close(windows_files.open_existing(target))
    with pytest.raises(FileNotFoundError):
        windows_files.open_existing(tmp_path / "missing.json")

    assert [(c["disposition"], c["access"], c["security"]) for c in win32.created] == [
        (3, 0x80000000, None),
        (3, 0x80000000, None),
    ]
    assert win32.sddl == []


def test_open_lock_creates_owner_only(tmp_path: Path, win32: FakeWin32) -> None:
    os.close(windows_files.open_lock(tmp_path / "session.json.lock"))

    [created] = win32.created
    assert created["disposition"] == 4  # OPEN_ALWAYS
    assert created["access"] == 0x80000000 | 0x40000000
    assert win32.security_of(tmp_path / "session.json.lock") == OWNER_ONLY


def test_open_closes_the_handle_when_no_descriptor_wraps_it(tmp_path: Path, win32: FakeWin32) -> None:
    win32.osfhandle_error = OSError("too many open files")
    target = tmp_path / "session.json"
    target.write_text("{}", encoding="utf-8")

    with pytest.raises(OSError, match="too many open files"):
        windows_files.open_existing(target)

    [handle] = win32.closed
    os.close(handle)


def test_foreign_owner_or_access_reads_the_open_handle(tmp_path: Path, win32: FakeWin32) -> None:
    target = tmp_path / "session.json"
    target.write_text("{}", encoding="utf-8")
    fd = os.open(target, os.O_RDONLY | O_BINARY)
    try:
        assert windows_files.foreign_owner_or_access(fd) == (False, True)
        win32.security[os.fstat(fd).st_ino] = OTHER_OWNER
        assert windows_files.foreign_owner_or_access(fd) == (True, False)
    finally:
        os.close(fd)
    assert len(win32.freed) == 2


def test_session_write_creates_the_file_owner_only_and_reads_it_back(tmp_path: Path, win32: FakeWin32) -> None:
    session_path = tmp_path / "provider.json"
    store = SessionStore.for_path(session_path, provider="DEMO")

    assert store.write({"token": "secret"}, strict=True) is True

    temp = [c for c in win32.created if c["disposition"] == 1]
    assert len(temp) == 1
    temp_path = Path(temp[0]["path"])
    assert temp_path.parent == session_path.parent and temp_path.name.startswith(".provider.json.")
    assert temp[0]["security"] is not None
    assert win32.security_of(session_path) == OWNER_ONLY
    assert sorted(p.name for p in tmp_path.iterdir()) == ["provider.json"]
    assert store.read(from_disk=True) == {"token": "secret"}


@pytest.mark.parametrize("security", [SHARED_FOLDER_INHERITED, OTHER_OWNER], ids=["users-can-read", "other-owner"])
def test_session_read_validate_and_write_reject_a_file_open_to_others(
    tmp_path: Path, win32: FakeWin32, security: bytes
) -> None:
    session_path = tmp_path / "provider.json"
    private_file(session_path, '{"token":"old"}')
    win32.security[session_path.stat().st_ino] = security
    store = SessionStore.for_path(session_path, provider="DEMO", recover_corrupt=True)

    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        store.read()
    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        store.validate_existing()
    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        store.write({"token": "new"})

    assert session_path.read_text(encoding="utf-8") == '{"token":"old"}'


def test_session_files_in_a_profile_folder_stay_readable(tmp_path: Path, win32: FakeWin32) -> None:
    session_path = tmp_path / "provider.json"
    private_file(session_path, '{"token":"old"}')
    win32.security[session_path.stat().st_ino] = PROFILE_INHERITED
    store = SessionStore.for_path(session_path, provider="DEMO")

    store.validate_existing()
    assert store.read() == {"token": "old"}


def test_missing_session_file_is_not_an_error(tmp_path: Path, win32: FakeWin32) -> None:
    store = SessionStore.for_path(tmp_path / "provider.json", provider="DEMO")

    store.validate_existing()
    assert store.read() is None


def _report_reparse_point(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Make fstat of one file report what Windows reports for a reparse point opened as itself."""
    inode = path.stat().st_ino
    real_fstat = os.fstat
    real_lstat = os.lstat

    def fstat(fd: int) -> Any:
        result = real_fstat(fd)
        if result.st_ino != inode:
            return result
        return SimpleNamespace(
            st_mode=result.st_mode,
            st_uid=result.st_uid,
            st_ino=result.st_ino,
            st_reparse_tag=0,
            st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
        )

    def lstat(target: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(target) == path:
            raise AssertionError("the check must use the opened handle, not a path lookup")
        return real_lstat(target, *args, **kwargs)

    monkeypatch.setattr(session_files.os, "fstat", fstat)
    monkeypatch.setattr(session_files.os, "lstat", lstat)


def test_session_read_rejects_a_reparse_point_on_the_opened_handle(
    tmp_path: Path, win32: FakeWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "provider.json"
    private_file(session_path, "{}")
    win32.security[session_path.stat().st_ino] = OWNER_ONLY
    store = SessionStore.for_path(session_path, provider="DEMO")
    _report_reparse_point(monkeypatch, session_path)

    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        store.read()


def test_session_lock_creates_an_owner_only_lock(tmp_path: Path, win32: FakeWin32) -> None:
    session_path = tmp_path / "provider.json"
    lock_path = tmp_path / "provider.json.lock"

    with SessionStore.for_path(session_path, provider="DEMO").lock(timeout=0) as locked:
        assert locked == session_path

    [created] = win32.created
    assert Path(created["path"]) == lock_path
    assert created["disposition"] == 4 and created["security"] is not None
    assert win32.security_of(lock_path) == OWNER_ONLY


def test_session_lock_rejects_an_old_lock_open_to_others(
    tmp_path: Path, win32: FakeWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "provider.json"
    lock_path = tmp_path / "provider.json.lock"
    private_file(lock_path, "")
    opened: list[int] = []
    open_lock = windows_files.open_lock
    monkeypatch.setattr(windows_files, "open_lock", lambda path: opened.append(open_lock(path)) or opened[-1])

    with pytest.raises(UnsafeSessionFileError, match="Private lock must be a regular owner-only file"):
        with SessionStore.for_path(session_path, provider="DEMO").lock(timeout=0):
            pass

    assert win32.security_of(lock_path) == SHARED_FOLDER_INHERITED
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_session_lock_rejects_a_lock_owned_by_another_user(tmp_path: Path, win32: FakeWin32) -> None:
    session_path = tmp_path / "provider.json"
    lock_path = tmp_path / "provider.json.lock"
    private_file(lock_path, "")
    win32.security[lock_path.stat().st_ino] = OTHER_OWNER

    with pytest.raises(UnsafeSessionFileError, match="Private lock must be a regular owner-only file"):
        with SessionStore.for_path(session_path, provider="DEMO").lock(timeout=0):
            pass


def test_session_lock_rejects_a_reparse_point_on_the_opened_handle(
    tmp_path: Path, win32: FakeWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "provider.json"
    lock_path = tmp_path / "provider.json.lock"
    private_file(lock_path, "")
    win32.security[lock_path.stat().st_ino] = OWNER_ONLY
    store = SessionStore.for_path(session_path, provider="DEMO")
    _report_reparse_point(monkeypatch, lock_path)

    with pytest.raises(UnsafeSessionFileError, match="Private lock must be a regular owner-only file"):
        with store.lock(timeout=0):
            pass


def test_session_store_publish_creates_owner_only_file_and_rejects_unsafe_replace_on_windows(
    tmp_path: Path, win32: FakeWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(os, "fchmod", raising=False)
    session_path = tmp_path / "stan.json"
    store = SessionStore.for_path(session_path, provider="STAN")

    assert store.publish({"jwToken": "tok-1"}, allow_replace=lambda: True) is True
    assert win32.security_of(session_path) == OWNER_ONLY
    assert store.read(from_disk=True) == {"jwToken": "tok-1"}

    # Replace refuses an existing file whose NTFS DACL became shared.
    win32.security[session_path.stat().st_ino] = SHARED_FOLDER_INHERITED
    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        store.publish({"jwToken": "tok-2"}, allow_replace=lambda: True)
    assert '"tok-1"' in session_path.read_text(encoding="utf-8")
