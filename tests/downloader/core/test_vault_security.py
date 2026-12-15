"""Security and resilience regression tests for SQLite, MySQL, and API key vaults."""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import requests

from tests.downloader.core.key_resolver import fake_response
from downstream.downloader.vaults.API import API
from downstream.downloader.vaults.MySQL import MySQL
from downstream.downloader.vaults.SQLite import SQLite

KID = "1" * 32
KEY = "a" * 32


@pytest.mark.parametrize(
    "bad_service",
    [
        "",
        "SVC`; DROP TABLE victim; --",
        "bad`name",
        "bad;name",
        "bad'name",
        'bad"name',
        "bad\x00name",
        "bad\nname",
        "has space",
    ],
)
def test_sqlite_rejects_unsafe_table_identifiers(tmp_path: Path, bad_service: str) -> None:
    vault = SQLite("local", tmp_path / "vault.db")
    vault.add_key("victim", KID, KEY)

    with pytest.raises(ValueError, match="Invalid vault table identifier"):
        vault.create_table(bad_service)
    with pytest.raises(ValueError, match="Invalid vault table identifier"):
        vault.add_key(bad_service, KID, KEY)
    with pytest.raises(ValueError, match="Invalid vault table identifier"):
        vault.add_keys(bad_service, {KID: KEY})

    assert vault.get_key(KID, "victim") == KEY


@pytest.mark.parametrize("table_name", ["Disney Plus", "evil`name"])
def test_sqlite_safely_escapes_preexisting_unusual_table_names_on_read(tmp_path: Path, table_name: str) -> None:
    db_path = tmp_path / "preexisting.db"
    conn = sqlite3.connect(db_path)
    escaped = table_name.replace('"', '""')
    conn.execute(f'CREATE TABLE "{escaped}" (id INTEGER PRIMARY KEY, kid TEXT, key_ TEXT)')
    conn.execute(f'INSERT INTO "{escaped}" (kid, key_) VALUES (?, ?)', (KID, KEY))
    conn.commit()
    conn.close()

    vault = SQLite("local", db_path)
    assert vault.get_key(KID, table_name) == KEY
    assert list(vault.get_keys(table_name)) == [(KID, KEY)]


def test_sqlite_get_key_succeeds_on_query_only_db_without_bad_keys_table(tmp_path: Path) -> None:
    db_path = tmp_path / "ro_query_only.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE `SVC` (id INTEGER PRIMARY KEY, kid TEXT, key_ TEXT)")
    conn.execute("INSERT INTO `SVC` (kid, key_) VALUES (?, ?)", (KID, KEY))
    conn.commit()
    conn.close()

    vault = SQLite("ro", db_path)
    vault.conn_factory.get().execute("PRAGMA query_only = ON")

    assert vault.get_key(KID, "SVC") == KEY
    assert list(vault.get_keys("SVC")) == [(KID, KEY)]
    assert vault.is_bad_key(KID, KEY) is False
    assert vault.has_table("bad_keys") is False


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: -1)() == 0,
    reason="requires POSIX readonly permissions as non-root",
)
def test_sqlite_get_key_succeeds_on_readonly_file_without_creating_tables(tmp_path: Path) -> None:
    ro_dir = tmp_path / "ro_dir"
    ro_dir.mkdir()
    db_path = ro_dir / "keys.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE `SVC` (id INTEGER PRIMARY KEY, kid TEXT, key_ TEXT)")
    conn.execute("INSERT INTO `SVC` (kid, key_) VALUES (?, ?)", (KID, KEY))
    conn.commit()
    conn.close()

    db_path.chmod(0o444)
    ro_dir.chmod(0o555)
    try:
        vault = SQLite("ro", db_path)
        assert vault.get_key(KID, "SVC") == KEY
        assert list(vault.get_keys("SVC")) == [(KID, KEY)]
        assert vault.is_bad_key(KID, KEY) is False
        assert vault.has_table("bad_keys") is False
    finally:
        ro_dir.chmod(0o755)
        db_path.chmod(0o644)


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: -1)() == 0,
    reason="requires POSIX readonly permissions as non-root",
)
def test_sqlite_get_key_succeeds_on_readonly_wal_vault_without_creating_tables(tmp_path: Path) -> None:
    ro_dir = tmp_path / "ro_wal_dir"
    ro_dir.mkdir()
    db_path = ro_dir / "keys.db"
    writer = SQLite("writer", db_path)
    writer.add_key("SVC", KID, KEY)
    # Remove bad_keys if present so lookup must handle a WAL-mode vault with no bad_keys table.
    writer_conn = writer.conn_factory.get()
    writer_conn.execute("DROP TABLE IF EXISTS `bad_keys`")
    writer_conn.commit()
    writer_conn.close()

    db_path.chmod(0o444)
    ro_dir.chmod(0o555)
    try:
        vault = SQLite("ro", db_path)
        assert vault.get_key(KID, "SVC") == KEY
        assert list(vault.get_keys("SVC")) == [(KID, KEY)]
        assert vault.is_bad_key(KID, KEY) is False
        assert vault.has_table("bad_keys") is False
    finally:
        ro_dir.chmod(0o755)
        db_path.chmod(0o644)


def test_sqlite_get_key_falls_back_to_immutable_on_cantopen_wal_pragma(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ro_mount.db"
    writer = SQLite("writer", db_path)
    writer.add_key("SVC", KID, KEY)
    writer_conn = writer.conn_factory.get()
    writer_conn.execute("DROP TABLE IF EXISTS `bad_keys`")
    writer_conn.commit()
    writer_conn.close()

    real_connect = sqlite3.connect
    seen_uris: list[tuple[Any, bool]] = []

    class CantOpenWalConnection:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            if sql == "PRAGMA journal_mode=WAL":
                err = sqlite3.OperationalError("unable to open database file")
                err.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
                raise err
            return self._inner.execute(sql, *args, **kwargs)

        def close(self) -> None:
            self._inner.close()

    def fake_connect(target: Any, *args: Any, uri: bool = False, **kwargs: Any) -> Any:
        seen_uris.append((target, uri))
        inner = real_connect(target, *args, uri=uri, **kwargs)
        if not uri:
            return CantOpenWalConnection(inner)
        return inner

    from downstream.downloader.vaults import SQLite as sqlite_vault_module

    monkeypatch.setattr(sqlite_vault_module.sqlite3, "connect", fake_connect)

    vault = SQLite("ro", db_path)
    assert vault.get_key(KID, "SVC") == KEY
    assert seen_uris[-1][1] is True
    assert "mode=ro&immutable=1" in str(seen_uris[-1][0])


class FakeMySQLCursor:
    def __init__(self, grants: list[str], tables: list[str] | None = None) -> None:
        self.grants = grants
        self.tables = list(tables or [])
        self.executed: list[tuple[str, Any]] = []
        self._result: list[dict[str, Any]] = []
        self.connection = type("Conn", (), {"db": "vaultdb"})()

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        if sql == "SHOW GRANTS":
            self._result = [{"Grants for user@%": g} for g in self.grants]
        elif "information_schema.TABLES" in sql and "count(TABLE_NAME)" in sql:
            exists = 1 if params and params[1] in self.tables else 0
            self._result = [{"count": exists}]
        elif "information_schema.TABLES" in sql:
            matches = [t for t in self.tables if params and t.upper() == str(params[1]).upper()]
            self._result = [{"TABLE_NAME": t} for t in matches]
        else:
            self._result = []

    def executemany(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._result)

    def fetchone(self) -> dict[str, Any] | None:
        return self._result[0] if self._result else None


class FakeMySQLConnFactory:
    def __init__(self, cursor: FakeMySQLCursor) -> None:
        self._cursor = cursor

    @contextmanager
    def cursor(self):  # type: ignore[no-untyped-def]
        yield self._cursor


def _make_mysql(grants: list[str], tables: list[str] | None = None) -> tuple[MySQL, FakeMySQLCursor]:
    cursor = FakeMySQLCursor(grants, tables=tables)
    vault = object.__new__(MySQL)
    vault.name = "mysql"
    vault.no_push = False
    vault.slug = "localhost:vaultdb:user"
    vault.conn_factory = FakeMySQLConnFactory(cursor)  # type: ignore[assignment]
    vault.permissions = vault.get_permissions()
    return vault, cursor


def test_mysql_get_permissions_handles_mysql8_role_and_proxy_grants() -> None:
    vault, _ = _make_mysql(
        [
            "GRANT USAGE ON *.* TO `vaultuser`@`%`",
            "GRANT SELECT, INSERT, CREATE ON `vaultdb`.* TO `vaultuser`@`%`",
            "GRANT `vault_rw`@`%` TO `vaultuser`@`%`",
            "GRANT `role_a`@`%`, `role_b`@`%` TO `vaultuser`@`%`",
            "GRANT PROXY ON ''@'' TO 'vaultuser'@'%' WITH GRANT OPTION",
        ]
    )

    assert vault.has_permission("SELECT")
    assert vault.has_permission("INSERT", database="vaultdb", table="SVCA")
    assert vault.has_permission("CREATE", database="vaultdb")
    assert not vault.has_permission("DELETE", database="vaultdb", table="SVCA")


@pytest.mark.parametrize(
    "bad_service",
    [
        "",
        "SVC`; DROP TABLE victim; --",
        "bad`name",
        "bad;name",
        "bad\x00name",
        "has space",
    ],
)
def test_mysql_rejects_unsafe_new_table_identifiers_before_sql_execution(bad_service: str) -> None:
    vault, cursor = _make_mysql(["GRANT ALL PRIVILEGES ON *.* TO `user`@`%`"])
    cursor.executed.clear()

    with pytest.raises(ValueError, match="Invalid vault table identifier"):
        vault.create_table(bad_service)
    with pytest.raises(ValueError, match="Invalid vault table identifier"):
        vault.add_key(bad_service, KID, KEY)
    with pytest.raises(ValueError, match="Invalid vault table identifier"):
        vault.add_keys(bad_service, {KID: KEY})

    # Only parameterized information_schema lookups may have run; never any interpolated DML/DDL.
    assert all("information_schema.TABLES" in sql for sql, _ in cursor.executed)


def test_mysql_safely_escapes_preexisting_table_identifiers_on_read() -> None:
    vault, cursor = _make_mysql(["GRANT ALL PRIVILEGES ON *.* TO `user`@`%`"], tables=["evil`name", "Disney Plus"])
    cursor.executed.clear()

    vault.get_key(KID, "evil`name")
    list(vault.get_keys("Disney Plus"))

    queries = [sql for sql, _ in cursor.executed if "information_schema.TABLES" not in sql]
    assert queries == [
        "SELECT `id`, `key_` FROM `evil``name` WHERE `kid`=%s AND `key_`!=%s",
        "SELECT `kid`, `key_` FROM `Disney Plus` WHERE `key_`!=%s",
    ]


@pytest.mark.parametrize("status_code", [401, 403, 404, 422, 500, 502, 503])
def test_api_vault_add_keys_does_not_retry_non_retryable_http_errors(
    status_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = API("api", "https://api.example/", "tok")
    calls: list[int] = []

    def fail(*args: object, json: dict[str, Any], **kw: object) -> requests.Response:
        calls.append(len(json["content_keys"]))
        return fake_response(status_code, b'{"message": "error"}', "application/json")

    monkeypatch.setattr(vault.session, "post", fail)
    keys = {f"{i:032x}": f"{i + 1:032x}" for i in range(10)}

    with pytest.raises(requests.HTTPError):
        vault.add_keys("SVC", keys)

    assert calls == [10]
    assert vault.batch_size == 500


def test_api_vault_add_keys_does_not_resend_identical_small_batch_on_400(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = API("api", "https://api.example/", "tok")
    calls: list[int] = []

    def fail(*args: object, json: dict[str, Any], **kw: object) -> requests.Response:
        calls.append(len(json["content_keys"]))
        return fake_response(400, b'{"message": "bad request"}', "application/json")

    monkeypatch.setattr(vault.session, "post", fail)
    keys = {f"{i:032x}": f"{i + 1:032x}" for i in range(10)}

    with pytest.raises(requests.HTTPError):
        vault.add_keys("SVC", keys)

    assert calls == [10, 1]
    assert vault.batch_size == 500


def test_api_vault_add_keys_rounds_batch_shrink_down_to_hundreds(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = API("api", "https://api.example/", "tok")
    calls: list[int] = []

    def capped(*args: object, json: dict[str, Any], **kw: object) -> requests.Response:
        size = len(json["content_keys"])
        calls.append(size)
        if size > 100:
            return fake_response(413, b'{"message": "too large"}', "application/json")
        return fake_response(200, f'{{"code": 0, "added": {size}}}'.encode(), "application/json")

    monkeypatch.setattr(vault.session, "post", capped)
    keys = {f"{i:032x}": f"{i + 1:032x}" for i in range(102)}

    assert vault.add_keys("SVC", keys) == 102
    assert calls == [102, 100, 2]
    assert vault.batch_size == 100
