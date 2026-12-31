"""Persistent build/action job schema for ``nixstudio.project``."""

from __future__ import annotations

from arche.ext.database import Migration

MODULE = "nixstudio.project"

MIGRATIONS = (
    Migration(
        1,
        "project build and action job records",
        """
        CREATE TABLE project_builds (
            id          TEXT    PRIMARY KEY,
            owner       TEXT    NOT NULL,
            sandbox     TEXT    NOT NULL,
            project     TEXT    NOT NULL,
            action      TEXT    NOT NULL,
            output      TEXT    NOT NULL DEFAULT 'default',
            session_id  TEXT    NOT NULL DEFAULT '',
            command     TEXT    NOT NULL,
            status      TEXT    NOT NULL CHECK (status IN (
                            'queued', 'running', 'succeeded', 'failed', 'cancelled'
                        )),
            started_at  REAL    NOT NULL,
            finished_at REAL,
            exit_code   INTEGER,
            log_tail    TEXT    NOT NULL DEFAULT '',
            store_path  TEXT    NOT NULL DEFAULT '',
            error       TEXT    NOT NULL DEFAULT ''
        );
        CREATE INDEX project_builds_lookup
            ON project_builds (owner, sandbox, project, started_at DESC);
        CREATE INDEX project_builds_owner_status
            ON project_builds (owner, status);
        """,
    ),
)
