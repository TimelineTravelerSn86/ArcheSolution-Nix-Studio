"""Unit tests for Postgres dialect helpers, ``PostgresDatabaseService``, and ``RedisBuckets``."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from arche.ext.database import DatabaseApi, Migration, MigrationError
from arche.ext.database.adapters.postgres import HybridRow, PostgresDatabaseService
from arche.ext.database.dialect import adapt_ddl, adapt_placeholders
from arche.ext.database.properties import DatabaseConfig
from arche.limits.adapters.redis import RedisBuckets


def test_adapt_placeholders_respects_quotes():
    assert (
        adapt_placeholders("SELECT * FROM t WHERE a = ?", "sqlite") == "SELECT * FROM t WHERE a = ?"
    )
    sql = "SELECT '?' AS lit, \"a?b\" FROM t WHERE x = ? AND y = ?"
    assert (
        adapt_placeholders(sql, "postgres")
        == "SELECT '?' AS lit, \"a?b\" FROM t WHERE x = %s AND y = %s"
    )


def test_adapt_ddl_converts_sqlite_clauses():
    ddl = "CREATE TABLE x (id INTEGER PRIMARY KEY AUTOINCREMENT, v REAL) WITHOUT ROWID;"
    adapted = adapt_ddl(ddl, "postgres")
    assert "BIGSERIAL PRIMARY KEY" in adapted
    assert "DOUBLE PRECISION" in adapted
    assert "WITHOUT ROWID" not in adapted


def test_hybrid_row_supports_name_and_index():
    row = HybridRow(["id", "name"], [42, "nix"])
    assert row["id"] == 42 and row[0] == 42
    assert row["name"] == "nix" and row[1] == "nix"
    assert len(row) == 2 and list(row) == [42, "nix"]


class _FakePgCursor:
    def __init__(self, state: dict, sql: str, params: tuple):
        self.rowcount = 1
        self._rows: list[tuple] = []
        self.description: list[tuple[str]] = []
        norm = " ".join(sql.split()).upper()
        if norm == "SELECT 1":
            self.description = [("one",)]
            self._rows = [(1,)]
        elif "FROM ARCHE_MIGRATIONS WHERE MODULE = %S AND VERSION = %S" in norm:
            key = (params[0], params[1])
            if key in state["migrations"]:
                self.description = [("checksum",)]
                self._rows = [(state["migrations"][key]["checksum"],)]
        elif "FROM ARCHE_MIGRATIONS WHERE MODULE = %S" in norm:
            self.description = [("version",), ("name",), ("checksum",)]
            self._rows = [
                (v, m["name"], m["checksum"])
                for (mod, v), m in sorted(state["migrations"].items())
                if mod == params[0]
            ]
        elif "COALESCE(MAX(VERSION), 0)" in norm:
            versions = [v for (mod, v) in state["migrations"] if mod == params[0]]
            self.description = [("v",)]
            self._rows = [(max(versions, default=0),)]
        elif norm.startswith("INSERT INTO ARCHE_MIGRATIONS"):
            mod, ver, name, checksum, applied_at = params
            state["migrations"][(mod, ver)] = {
                "name": name,
                "checksum": checksum,
                "applied_at": applied_at,
            }
        state["log"].append((sql, params))

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakePgConn:
    def __init__(self, state: dict):
        self._state = state
        self.closed = False

    def cursor(self):
        state = self._state

        class _C:
            def __init__(self):
                self._inner = None

            def execute(self, sql, params=()):
                self._inner = _FakePgCursor(state, sql, tuple(params))

            @property
            def description(self):
                return self._inner.description

            @property
            def rowcount(self):
                return self._inner.rowcount

            def fetchone(self):
                return self._inner.fetchone()

            def fetchall(self):
                return self._inner.fetchall()

        return _C()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def test_postgres_service_lifecycle_savepoints_and_advisory_lock_migrations():
    state: dict = {"migrations": {}, "log": []}
    settings = SimpleNamespace(
        db_backend="postgres",
        db_url="postgresql://admin:supersecret@db.internal:5432/nixstudio",
    )
    svc = PostgresDatabaseService(
        DatabaseConfig(settings), connector=lambda url, timeout: _FakePgConn(state)
    )
    assert svc.dialect == "postgres"
    assert "supersecret" not in svc.path
    svc.open()
    assert svc.is_open is True
    assert svc.ping() >= 0.0
    assert svc.health().status.value == "ok"

    m = (Migration(1, "init", "CREATE TABLE items (id INTEGER PRIMARY KEY, score REAL);"),)
    svc.register_migrations("demo", m)
    assert svc.schema_version("demo") == 1
    assert any("pg_advisory_xact_lock" in sql for sql, _ in state["log"])

    # Tampered migration checksum is refused.
    tampered = (Migration(1, "init", "CREATE TABLE items (id INTEGER PRIMARY KEY);"),)
    with pytest.raises(MigrationError):
        svc.register_migrations("demo", tampered)

    # Nested transaction uses savepoints.
    with svc.transaction() as c1, svc.transaction() as c2:
        assert c1 is c2
        c2.execute("SELECT 1")
    executed = [sql for sql, _ in state["log"]]
    assert "SAVEPOINT arche_sp_1" in executed
    assert "RELEASE SAVEPOINT arche_sp_1" in executed
    svc.close()
    assert svc.is_open is False


def test_database_api_selects_postgres_from_url():
    api = DatabaseApi(SimpleNamespace(db_url="postgresql://u:p@host/db"))
    assert isinstance(api.service, PostgresDatabaseService)
    sqlite_api = DatabaseApi(SimpleNamespace(db_path=":memory:"))
    assert sqlite_api.service.dialect == "sqlite"


def test_redis_buckets_adapter():
    class _FakeEval:
        async def eval(self, script, numkeys, key, now, capacity, per_second, cost, ttl):
            return [1, str(float(capacity) - float(cost))]

    buckets = RedisBuckets(SimpleNamespace(client=_FakeEval()))
    taken = buckets.take("run", "u1", capacity=10.0, per_second=1.0, cost=2.0)
    assert taken.admitted is True and taken.tokens == 8.0
    assert asyncio is not None
