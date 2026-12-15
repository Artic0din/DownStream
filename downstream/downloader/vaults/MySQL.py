from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pymysql
from pymysql.cursors import DictCursor

from downstream.downloader.core.config import config
from downstream.downloader.core.vault import Vault, escape_identifier, is_null_key, quote_identifier


class MySQL(Vault):
    """Key Vault using a remotely-accessed mysql database connection."""

    bulk_writes = True
    has_tables = True

    def __init__(
        self, name: str, host: str, database: str, username: str, no_push: bool = False, **kwargs: Any
    ) -> None:
        """
        All extra arguments given through **kwargs will be sent to pymysql.connect.
        Use this to give more specific connection information.
        """
        super().__init__(name, no_push)
        self.slug = f"{host}:{database}:{username}"
        for timeout in ("connect_timeout", "read_timeout", "write_timeout"):
            kwargs.setdefault(timeout, config.vault_timeout or 10)
        kwargs["autocommit"] = True
        self.conn_factory = ConnectionFactory(
            dict(host=host, db=database, user=username, cursorclass=DictCursor, **kwargs)
        )

        try:
            self.permissions = self.get_permissions()
            if not self.has_permission("SELECT"):
                raise PermissionError(f"MySQL vault {self.slug} has no SELECT permission.")
        except Exception:
            self.close()
            raise

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        if isinstance(kid, UUID):
            kid = kid.hex

        table = self.resolve_table(service)
        if not table:
            return None

        quoted = escape_identifier(table)
        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                f"SELECT `id`, `key_` FROM {quoted} WHERE `kid`=%s AND `key_`!=%s",
                (kid, "0" * 32),
            )
            cek = cursor.fetchone()
        return cek["key_"] if cek else None

    def get_keys(self, service: str) -> Iterator[tuple[str, str]]:
        table = self.resolve_table(service)
        if not table:
            return None

        quoted = escape_identifier(table)
        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                f"SELECT `kid`, `key_` FROM {quoted} WHERE `key_`!=%s",
                ("0" * 32,),
            )
            rows = cursor.fetchall()
        for row in rows:
            yield row["kid"], row["key_"]

    def add_key(self, service: str, kid: UUID | str, key: str) -> bool:
        if is_null_key(key):
            raise ValueError("You cannot add a NULL Content Key to a Vault.")

        existing = self.resolve_table(service)
        if existing:
            service = existing
            quoted = escape_identifier(service)
        else:
            quoted = quote_identifier(service)

        if not self.has_permission("INSERT", table=service):
            raise PermissionError(f"MySQL vault {self.slug} has no INSERT permission.")

        if not existing:
            try:
                self.create_table(service)
            except PermissionError:
                return False

        if isinstance(kid, UUID):
            kid = kid.hex

        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                f"SELECT `id` FROM {quoted} WHERE `kid`=%s AND `key_`=%s",
                (kid, key),
            )
            if not cursor.fetchone():
                cursor.execute(
                    f"INSERT INTO {quoted} (kid, key_) VALUES (%s, %s)",
                    (kid, key),
                )
        return True

    def add_keys(self, service: str, kid_keys: dict[UUID | str, str]) -> int:
        for key in kid_keys.values():
            if is_null_key(key):
                raise ValueError("You cannot add a NULL Content Key to a Vault.")

        existing = self.resolve_table(service)
        if existing:
            service = existing
            quoted = escape_identifier(service)
        else:
            quoted = quote_identifier(service)

        if not self.has_permission("INSERT", table=service):
            raise PermissionError(f"MySQL vault {self.slug} has no INSERT permission.")

        if not existing:
            try:
                self.create_table(service)
            except PermissionError:
                return 0

        if not isinstance(kid_keys, dict):
            raise ValueError(f"The kid_keys provided is not a dictionary, {kid_keys!r}")
        if not all(isinstance(kid, (str, UUID)) and isinstance(key_, str) for kid, key_ in kid_keys.items()):
            raise ValueError("Expecting dict with Key of str/UUID and value of str.")

        if any(isinstance(kid, UUID) for kid, key_ in kid_keys.items()):
            kid_keys = {kid.hex if isinstance(kid, UUID) else kid: key_ for kid, key_ in kid_keys.items()}

        if not kid_keys:
            return 0

        with self.conn_factory.cursor() as cursor:
            existing_kids: set[str] = set()
            kid_list = list(kid_keys)
            for i in range(0, len(kid_list), 10000):
                batch = kid_list[i : i + 10000]
                placeholders = ",".join(["%s"] * len(batch))
                cursor.execute(f"SELECT kid FROM {quoted} WHERE kid IN ({placeholders})", batch)
                existing_kids.update(row["kid"].lower() for row in cursor.fetchall())

            new_keys = {
                (str(kid).lower(), key.lower()): (kid, key)
                for kid, key in kid_keys.items()
                if str(kid).lower() not in existing_kids
            }
            if not new_keys:
                return 0

            cursor.executemany(
                f"INSERT INTO {quoted} (kid, key_) VALUES (%s, %s)",
                new_keys.values(),
            )
        return len(new_keys)

    def get_services(self) -> Iterator[str]:
        with self.conn_factory.cursor() as cursor:
            cursor.execute("SHOW TABLES")
            tables = cursor.fetchall()
        for table in tables:
            # each entry has a key named `Tables_in_<db name>`
            yield list(table.values())[0]

    def resolve_table(self, name: str) -> str | None:
        """
        Get the actual Table name matching `name` case-insensitively, if it exists.

        The UPPER() comparison is explicit so the result does not depend on the server's
        `lower_case_table_names` setting. Where both spellings exist, exact case wins.
        """
        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                "SELECT TABLE_NAME FROM information_schema.TABLES"
                " WHERE TABLE_SCHEMA=%s AND UPPER(TABLE_NAME)=UPPER(%s)",
                (cursor.connection.db, name),
            )
            names = [list(row.values())[0] for row in cursor.fetchall()]

        if name in names:
            return name
        return names[0] if names else None

    def has_table(self, name: str) -> bool:
        """Return True if the Vault has a Table with the specified name."""
        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                "SELECT count(TABLE_NAME) FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
                (cursor.connection.db, name),
            )
            row = cursor.fetchone()
        assert row is not None  # COUNT() always returns one row
        return list(row.values())[0] == 1

    def create_table(self, name: str) -> None:
        """Make a Table with the specified name if it does not exist yet."""
        quoted = quote_identifier(name)
        if self.has_table(name):
            return

        if not self.has_permission("CREATE"):
            raise PermissionError(f"MySQL vault {self.slug} has no CREATE permission.")

        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {quoted} (
                  id          int AUTO_INCREMENT PRIMARY KEY,
                  kid         VARCHAR(64) NOT NULL,
                  key_        VARCHAR(64) NOT NULL,
                  UNIQUE(kid, key_)
                );
                """
            )

    def get_permissions(self) -> list[tuple[list[str], list[str]]]:
        """Get and parse Grants to a more usable list tuple array."""
        with self.conn_factory.cursor() as cursor:
            cursor.execute("SHOW GRANTS")
            rows = [next(iter(x.values())) for x in cursor.fetchall()]
        parsed: list[tuple[list[str], list[str]]] = []
        for grant in rows:
            if not isinstance(grant, str) or not grant.upper().startswith("GRANT "):
                continue
            target = grant[6:].split(" TO ", 1)[0]
            if " ON " not in target:
                continue
            perms, location = target.split(" ON ", 1)
            location_parts = location.replace("`", "").strip().split(".")
            if len(location_parts) < 2:
                continue
            parsed.append(
                (
                    [p.strip().upper() for p in perms.replace("ALL PRIVILEGES", "*").split(",") if p.strip()],
                    location_parts[:2],
                )
            )
        return parsed

    def has_permission(self, operation: str, database: str | None = None, table: str | None = None) -> bool:
        """Return True if the current connection has a specific permission."""
        grants = [x for x in self.permissions if x[0] == ["*"] or operation.upper() in x[0]]
        if grants and database:
            grants = [x for x in grants if x[1][0] in (database, "*")]
        if grants and table:
            grants = [x for x in grants if x[1][1] in (table, "*")]
        return bool(grants)

    def close(self) -> None:
        """Close the underlying MySQL connection."""
        self.conn_factory.close()


class ConnectionFactory:
    """One connection per vault, shared by every thread, because a vault lookup runs on a new thread each time.

    A pymysql connection is not thread-safe, so each cursor holds the lock until it closes. The cursor pings a
    connection idle for PING_AFTER seconds since its last query that worked, since a NAT or VPN can drop it
    silently, and drops a connection whose query lost the link. A failed connect raises ConnectionError, so Vaults
    skips the vault for the rest of the run.
    """

    PING_AFTER = 10.0

    def __init__(self, con: dict) -> None:
        self._con = con
        self._conn: pymysql.Connection[DictCursor] | None = None
        self._lock = threading.RLock()
        self._used = 0.0

    @contextmanager
    def cursor(self) -> Iterator[DictCursor]:
        with self._lock:
            try:
                if self._conn is None:
                    self._conn = pymysql.connect(**self._con)
                elif time.monotonic() - self._used > self.PING_AFTER:
                    self._conn.ping(reconnect=True)
            except pymysql.err.OperationalError as e:
                raise ConnectionError(str(e)) from e
            try:
                with self._conn.cursor() as cursor:
                    yield cursor
            except (pymysql.err.OperationalError, pymysql.err.InterfaceError):
                with contextlib.suppress(pymysql.err.Error):
                    self._conn.close()
                self._conn = None
                raise
            self._used = time.monotonic()

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(pymysql.err.Error, OSError):
                conn.close()
