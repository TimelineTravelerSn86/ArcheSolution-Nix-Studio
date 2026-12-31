"""Links that let another signed-in person read a notebook and copy it.

A link shows the cells' sources only: outputs can hold private things, and the point is that
the copy gives the same result when it is run. Only a hash of the token is stored.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any

from arche.ext.database import DatabaseProtocol
from nixstudio.notebooks.errors import NotebookNotFoundError
from nixstudio.notebooks.models import CellDraft, CellType
from nixstudio.notebooks.protocols import NotebooksProtocol
from nixstudio.runner import EvalMode
from nixstudio.share.errors import ShareDisabledError, ShareError, ShareNotFoundError
from nixstudio.share.models import Shared, SharedCell
from nixstudio.share.properties import ShareConfig


class ShareService:
    def __init__(self, config: ShareConfig) -> None:
        self._config = config
        self.database: DatabaseProtocol | None = None
        self.notebooks: NotebooksProtocol | None = None

    def _ready(self) -> tuple[DatabaseProtocol, NotebooksProtocol]:
        if not self._config.enabled:
            raise ShareDisabledError("sharing is turned off on this server")
        if self.database is None or self.notebooks is None:
            raise ShareError("sharing is not connected to storage")
        return self.database, self.notebooks

    async def create(self, owner: str, notebook_id: str) -> str:
        """A new link; any earlier link to this notebook stops working."""
        database, notebooks = self._ready()
        await notebooks.get(owner, notebook_id)  # only your own, and only if it exists
        token = secrets.token_urlsafe(24)
        row = (_hash(token), owner, notebook_id, time.time())

        def save() -> None:
            with database.transaction() as conn:
                conn.execute(
                    database.sql("DELETE FROM share_links WHERE owner = ? AND notebook_id = ?"),
                    row[1:3],
                )
                conn.execute(database.sql("INSERT INTO share_links VALUES (?, ?, ?, ?)"), row)

        await database.run(save)
        return token

    async def revoke(self, owner: str, notebook_id: str) -> None:
        await self._delete("owner = ? AND notebook_id = ?", (owner, notebook_id))

    async def erase_owner(self, owner: str) -> int:
        return await self._delete("owner = ?", (owner,))

    async def _delete(self, where: str, values: tuple[str, ...]) -> int:
        database = self.database
        if database is None:
            return 0

        def delete() -> int:
            with database.transaction() as conn:
                return int(
                    conn.execute(
                        database.sql(f"DELETE FROM share_links WHERE {where}"),  # noqa: S608
                        values,
                    ).rowcount
                )

        return int(await database.run(delete))

    async def view(self, token: str) -> Shared:
        database, notebooks = self._ready()

        def find() -> Any:
            with database.read() as conn:
                sql = database.sql(
                    "SELECT owner, notebook_id FROM share_links WHERE token_hash = ?"
                )
                return conn.execute(sql, (_hash(token),)).fetchone()

        row = await database.run(find)
        if row is None:
            raise ShareNotFoundError("this link does not work any more")
        try:
            notebook = await notebooks.get(row["owner"], row["notebook_id"])
        except NotebookNotFoundError:
            raise ShareNotFoundError("this link does not work any more") from None
        cells = tuple(
            SharedCell(c.kind.value, c.source, c.mode.value, c.json_output) for c in notebook.cells
        )
        return Shared(notebook.title, cells)

    async def copy(self, token: str, viewer: str) -> str:
        shared = await self.view(token)
        _, notebooks = self._ready()
        drafts = [
            CellDraft(CellType(c.kind), c.source, mode=EvalMode(c.mode), json_output=c.json_output)
            for c in shared.cells
        ]
        made = await notebooks.create(viewer, title=shared.title, cells=drafts)
        return made.id


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
