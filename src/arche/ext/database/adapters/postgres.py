"""Postgres adapter implementing ``DatabaseProtocol`` via optional ``psycopg`` dependency.

Provides dialect-adapted queries (``?`` -> ``%s``), hybrid rows supporting both
``row["col"]`` and ``row[0]`` indexing (matching ``sqlite3.Row``), nested savepoints,
and advisory-locked migrations safe across concurrent replicas.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from arche.core import DeferredLogger, Health, LogTarget
from arche.ext.database.dialect import adapt_ddl, adapt_placeholders
from arche.ext.database.errors import (
    DatabaseBusyError,
    DatabaseError,
    DatabaseNotStartedError,
    MigrationError,
)
from arche.ext.database.models import AppliedMigration, Migration, split_statements
from arche.ext.database.properties import DatabaseConfig
from arche.pool.errors import PoolClosedError, PoolFullError
from arche.pool.protocols import PoolProtocol

_MIGRATION_LOCK_ID = 0x61726368655F6D69  # "arche_mi"
_TABLE = """
CREATE TABLE IF NOT EXISTS arche_migrations (
    module     TEXT             NOT NULL,
    version    INTEGER          NOT NULL,
    name       TEXT             NOT NULL,
    checksum   TEXT             NOT NULL,
    applied_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (module, version)
)
"""


def _redact_url(url: str) -> str:
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    _, _, host = parts.netloc.rpartition("@")
    user = parts.username or ""
    netloc = f"{user}:***@{host}" if user else f"***@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


class HybridRow:
    """Row supporting both column-name (``row["id"]``) and positional (``row[0]``) lookup."""

    __slots__ = ("_index", "_values")

    def __init__(self, columns: Sequence[str], values: Sequence[Any]) -> None:
        self._values = tuple(values)
        self._index = {col: i for i, col in enumerate(columns)}

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._values[self._index[key]]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list[str]:
        return list(self._index)


class _CursorAdapter:
    def __init__(self, raw_cursor: Any) -> None:
        self._raw = raw_cursor

    def _columns(self) -> list[str]:
        desc = getattr(self._raw, "description", None) or ()
        return [col[0] if isinstance(col, tuple) else col.name for col in desc]

    def _wrap(self, row: Any) -> Any:
        if row is None or isinstance(row, HybridRow):
            return row
        if isinstance(row, dict):
            return HybridRow(list(row.keys()), list(row.values()))
        cols = self._columns()
        return HybridRow(cols, row) if cols else row

    @property
    def rowcount(self) -> int:
        return int(getattr(self._raw, "rowcount", -1))

    def fetchone(self) -> Any:
        return self._wrap(self._raw.fetchone())

    def fetchall(self) -> list[Any]:
        return [self._wrap(row) for row in self._raw.fetchall()]

    def __iter__(self) -> Iterator[Any]:
        return iter(self.fetchall())


class _ConnectionAdapter:
    """Adapts a DB-API Postgres connection so ``conn.execute(sql, params)`` matches sqlite3."""

    def __init__(self, raw_conn: Any) -> None:
        self._raw = raw_conn

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _CursorAdapter:
        adapted = adapt_placeholders(sql, "postgres")
        cur = self._raw.cursor()
        if params:
            cur.execute(adapted, tuple(params))
        else:
            cur.execute(adapted)
        return _CursorAdapter(cur)

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> _CursorAdapter:
        cur = self._raw.cursor()
        cur.executemany(adapt_placeholders(sql, "postgres"), [tuple(row) for row in rows])
        return _CursorAdapter(cur)

    def executescript(self, sql: str) -> None:
        for statement in split_statements(adapt_ddl(sql, "postgres")):
            self.execute(statement)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()


def _default_connector(url: str, timeout: float) -> Any:
    try:
        import psycopg  # type: ignore[import-not-found, unused-ignore]
    except ImportError as exc:
        raise DatabaseError(
            "Postgres backend requires psycopg: install with `pip install 'Arche[postgres]'`"
        ) from exc
    return psycopg.connect(url, connect_timeout=max(1, int(timeout)), autocommit=True)


class PostgresDatabaseService:
    """Implements ``DatabaseProtocol`` over Postgres (optional ``psycopg`` driver)."""

    def __init__(
        self,
        config: DatabaseConfig,
        *,
        connector: Callable[[str, float], Any] | None = None,
        logger: LogTarget | None = None,
        pool: PoolProtocol | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._config = config
        self._connector = connector or _default_connector
        self._pool = pool
        self._clock = clock
        self._log = DeferredLogger()
        if logger is not None:
            self._log.attach(logger)
        self._lock = threading.RLock()
        self._conn: _ConnectionAdapter | None = None
        self._depth = 0
        self._registry: dict[str, tuple[Migration, ...]] = {}
        self._redacted_url = _redact_url(config.url)

    def attach_logger(self, logger: LogTarget) -> None:
        self._log.attach(logger)

    def use_pool(self, pool: PoolProtocol | None) -> None:
        self._pool = pool

    @property
    def dialect(self) -> str:
        return "postgres"

    def sql(self, query: str) -> str:
        return adapt_placeholders(query, "postgres")

    @property
    def path(self) -> str:
        return self._redacted_url or "postgres://"

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            url = self._config.url.strip()
            if not url:
                raise DatabaseError("db_url is required when db_backend is 'postgres'")
            self._redacted_url = _redact_url(url)
            raw = self._connector(url, self._config.busy_timeout)
            adapter = _ConnectionAdapter(raw)
            try:
                adapter.execute(_TABLE)
            except Exception as exc:
                with contextlib.suppress(Exception):
                    adapter.close()
                raise DatabaseError(f"could not initialize postgres database: {exc}") from exc
            self._conn = adapter
        self._log.info("database opened", dialect="postgres", url=self._redacted_url)

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
            if conn is None:
                return
            with contextlib.suppress(Exception):
                conn.close()
        self._log.info("database closed", dialect="postgres", url=self._redacted_url)

    def _need(self) -> _ConnectionAdapter:
        conn = self._conn
        if conn is None:
            raise DatabaseNotStartedError(
                "the database is not open (is the extension in the engine?)"
            )
        return conn

    @contextlib.contextmanager
    def read(self) -> Iterator[_ConnectionAdapter]:
        with self._lock:
            yield self._need()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[_ConnectionAdapter]:
        with self._lock:
            conn = self._need()
            if self._depth == 0:
                conn.execute("BEGIN")
                self._depth = 1
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(Exception):
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    self._depth = 0
            else:
                savepoint = f"arche_sp_{self._depth}"
                conn.execute(f"SAVEPOINT {savepoint}")
                self._depth += 1
                try:
                    yield conn
                    conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                except BaseException:
                    with contextlib.suppress(Exception):
                        conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                    raise
                finally:
                    self._depth -= 1

    async def run(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        pool = self._pool
        if pool is not None and not pool.closed:
            try:
                view = pool.with_options(name="database", timeout=0, retries=0)
                return await view.run(fn, *args, **kwargs)
            except PoolFullError as exc:
                raise DatabaseBusyError("the task pool is full; try again in a moment") from exc
            except PoolClosedError:
                pass
        call = functools.partial(fn, *args, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(None, call)

    def ping(self) -> float:
        started = time.perf_counter()
        with self.read() as conn:
            conn.execute("SELECT 1").fetchone()
        return time.perf_counter() - started

    def register_migrations(self, module: str, migrations: Sequence[Migration]) -> None:
        if not module:
            raise ValueError("a module name is required")
        ordered = tuple(sorted(migrations, key=lambda m: m.version))
        versions = [m.version for m in ordered]
        if any(v < 1 for v in versions) or len(set(versions)) != len(versions):
            raise MigrationError(f"{module}: versions must be unique and start at 1")
        for migration in ordered:
            try:
                split_statements(adapt_ddl(migration.sql, "postgres"))
            except ValueError as exc:
                raise MigrationError(f"{module}: migration {migration.version}: {exc}") from exc
        with self._lock:
            existing = self._registry.get(module)
            if existing == ordered:
                return
            if existing is not None:
                raise MigrationError(f"{module}: migrations were already registered differently")
            self._registry[module] = ordered
            started = self._conn is not None
        if started and self._config.auto_migrate:
            self.migrate()

    def schema_version(self, module: str) -> int:
        with self.read() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM arche_migrations WHERE module = ?", (module,)
            ).fetchone()
        return int(row[0])

    def applied_migrations(self) -> tuple[AppliedMigration, ...]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT module, version, name, checksum, applied_at FROM arche_migrations "
                "ORDER BY module, version"
            ).fetchall()
        return tuple(AppliedMigration(*tuple(row)) for row in rows)

    def pending(self) -> tuple[tuple[str, Migration], ...]:
        with self.read() as conn:
            found: list[tuple[str, Migration]] = []
            for module, migrations in self._registry.items():
                found += [(module, m) for m in self._unapplied(conn, module, migrations)]
        return tuple(found)

    def verify(self) -> None:
        waiting = self.pending()
        if waiting:
            names = ", ".join(f"{module} #{m.version} ({m.name})" for module, m in waiting)
            raise MigrationError(
                f"the schema is out of date and db_auto_migrate is off; pending: {names}"
            )

    def migrate(self) -> tuple[AppliedMigration, ...]:
        applied: list[AppliedMigration] = []
        with self._lock:
            for module, migrations in list(self._registry.items()):
                with self.read() as conn:
                    todo = self._unapplied(conn, module, migrations)
                for migration in todo:
                    if (record := self._apply(module, migration)) is not None:
                        applied.append(record)
        return tuple(applied)

    @staticmethod
    def _unapplied(
        conn: _ConnectionAdapter, module: str, migrations: Sequence[Migration]
    ) -> list[Migration]:
        rows = conn.execute(
            "SELECT version, name, checksum FROM arche_migrations WHERE module = ?", (module,)
        ).fetchall()
        done = {int(row["version"]): row for row in rows}
        known = {m.version: m for m in migrations}
        for version, row in done.items():
            migration = known.get(version)
            if migration is None:
                raise MigrationError(
                    f"{module}: the database has migration {version} ({row['name']}) that this "
                    "code does not know"
                )
            if migration.checksum != row["checksum"]:
                raise MigrationError(
                    f"{module}: migration {version} ({migration.name}) was edited after it was "
                    "applied; add a new migration instead"
                )
        newest = max(done, default=0)
        todo = [m for m in migrations if m.version not in done]
        for migration in todo:
            if migration.version < newest:
                raise MigrationError(
                    f"{module}: migration {migration.version} ({migration.name}) is older than "
                    f"the applied {newest}"
                )
        return todo

    def _apply(self, module: str, migration: Migration) -> AppliedMigration | None:
        started = time.perf_counter()
        record = AppliedMigration(
            module, migration.version, migration.name, migration.checksum, self._clock()
        )
        try:
            with self.transaction() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(?)", (_MIGRATION_LOCK_ID,))
                row = conn.execute(
                    "SELECT checksum FROM arche_migrations WHERE module = ? AND version = ?",
                    (module, migration.version),
                ).fetchone()
                if row is not None:
                    if row["checksum"] != migration.checksum:
                        raise MigrationError(
                            f"{module}: migration {migration.version} ({migration.name}) was "
                            "applied by another process with different contents"
                        )
                    return None
                for statement in split_statements(adapt_ddl(migration.sql, "postgres")):
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO arche_migrations (module, version, name, checksum, applied_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        module,
                        migration.version,
                        migration.name,
                        migration.checksum,
                        record.applied_at,
                    ),
                )
        except MigrationError:
            raise
        except Exception as exc:
            self._log.error(
                "migration failed", module=module, version=migration.version, error=str(exc)
            )
            raise MigrationError(
                f"{module}: migration {migration.version} ({migration.name}) failed: {exc}"
            ) from exc
        self._log.info(
            "migration applied",
            module=module,
            version=migration.version,
            name=migration.name,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
        )
        return record

    def health(self) -> Health:
        if self._conn is None:
            return Health.down("not open", dialect="postgres", path=self.path)
        try:
            latency = self.ping()
            versions = {module: self.schema_version(module) for module in list(self._registry)}
            waiting = len(self.pending())
        except Exception as exc:
            return Health.down(str(exc), dialect="postgres", path=self.path)
        data: dict[str, object] = {
            "dialect": "postgres",
            "path": self.path,
            "latency_ms": round(latency * 1000, 3),
            "schema": versions,
        }
        if waiting:
            return Health.degraded(f"{waiting} migration(s) pending", **data)
        return Health.ok("", **data)
