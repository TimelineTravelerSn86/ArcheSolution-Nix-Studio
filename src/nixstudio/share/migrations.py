"""The share schema. Never edit a migration that has shipped: add the next version."""

from __future__ import annotations

from arche.ext.database import Migration

MODULE = "nixstudio.share"

MIGRATIONS = (
    Migration(
        1,
        "links to notebooks",
        """
        CREATE TABLE share_links (
            token_hash  TEXT PRIMARY KEY,
            owner       TEXT NOT NULL,
            notebook_id TEXT NOT NULL,
            created_at  REAL NOT NULL,
            UNIQUE (owner, notebook_id)
        );
        """,
    ),
)
