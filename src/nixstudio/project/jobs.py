"""Database repository for persistent ``project_builds`` records (SQLite & Postgres)."""

from __future__ import annotations

import threading
import time
from typing import Any

from arche.ext.database import DatabaseProtocol
from nixstudio.project.models import JobStatus, ProjectJob

_COLS = (
    "id, owner, sandbox, project, action, output, session_id, command, status, "
    "started_at, finished_at, exit_code, log_tail, store_path, error"
)


def _row_to_job(row: Any) -> ProjectJob:
    return ProjectJob(
        id=str(row["id"]),
        owner=str(row["owner"]),
        sandbox=str(row["sandbox"]),
        project=str(row["project"]),
        action=str(row["action"]),
        output=str(row["output"]),
        session=str(row["session_id"]),
        command=str(row["command"]),
        status=JobStatus(str(row["status"])),
        started_at=float(row["started_at"]),
        finished_at=float(row["finished_at"]) if row["finished_at"] is not None else None,
        exit_code=int(row["exit_code"]) if row["exit_code"] is not None else None,
        log_tail=str(row["log_tail"]),
        store_path=str(row["store_path"]),
        error=str(row["error"]),
    )


class ProjectJobStore:
    """Stores ``ProjectJob`` records in ``DatabaseProtocol`` when present, else in memory."""

    def __init__(self, database: DatabaseProtocol | None = None) -> None:
        self._db = database
        self._lock = threading.Lock()
        self._memory: dict[str, ProjectJob] = {}

    def use_database(self, database: DatabaseProtocol | None) -> None:
        self._db = database

    async def create(self, job: ProjectJob) -> None:
        db = self._db
        if db is None:
            with self._lock:
                self._memory[job.id] = job
            return

        def _insert() -> None:
            with db.transaction() as conn:
                conn.execute(
                    db.sql(
                        "INSERT INTO project_builds "  # noqa: S608
                        "(" + _COLS + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    ),
                    (
                        job.id,
                        job.owner,
                        job.sandbox,
                        job.project,
                        job.action,
                        job.output,
                        job.session,
                        job.command,
                        job.status.value,
                        job.started_at,
                        job.finished_at,
                        job.exit_code,
                        job.log_tail,
                        job.store_path,
                        job.error,
                    ),
                )

        await db.run(_insert)

    async def update(
        self,
        job_id: str,
        *,
        status: JobStatus,
        finished_at: float | None = None,
        exit_code: int | None = None,
        log_tail: str | None = None,
        store_path: str | None = None,
        error: str | None = None,
    ) -> ProjectJob | None:
        db = self._db
        if db is None:
            with self._lock:
                existing = self._memory.get(job_id)
                if existing is None:
                    return None
                updated = ProjectJob(
                    id=existing.id,
                    owner=existing.owner,
                    sandbox=existing.sandbox,
                    project=existing.project,
                    action=existing.action,
                    output=existing.output,
                    session=existing.session,
                    command=existing.command,
                    status=status,
                    started_at=existing.started_at,
                    finished_at=finished_at if finished_at is not None else existing.finished_at,
                    exit_code=exit_code if exit_code is not None else existing.exit_code,
                    log_tail=log_tail if log_tail is not None else existing.log_tail,
                    store_path=store_path if store_path is not None else existing.store_path,
                    error=error if error is not None else existing.error,
                )
                self._memory[job_id] = updated
                return updated

        def _update() -> ProjectJob | None:
            with db.transaction() as conn:
                row = conn.execute(
                    db.sql(f"SELECT {_COLS} FROM project_builds WHERE id = ?"),  # noqa: S608
                    (job_id,),
                ).fetchone()
                if row is None:
                    return None
                cur = _row_to_job(row)
                new_finished = finished_at if finished_at is not None else cur.finished_at
                new_exit = exit_code if exit_code is not None else cur.exit_code
                new_log = log_tail if log_tail is not None else cur.log_tail
                new_store = store_path if store_path is not None else cur.store_path
                new_error = error if error is not None else cur.error
                conn.execute(
                    db.sql(
                        "UPDATE project_builds SET status = ?, finished_at = ?, exit_code = ?, "
                        "log_tail = ?, store_path = ?, error = ? WHERE id = ?"
                    ),
                    (
                        status.value,
                        new_finished,
                        new_exit,
                        new_log,
                        new_store,
                        new_error,
                        job_id,
                    ),
                )
                return ProjectJob(
                    id=cur.id,
                    owner=cur.owner,
                    sandbox=cur.sandbox,
                    project=cur.project,
                    action=cur.action,
                    output=cur.output,
                    session=cur.session,
                    command=cur.command,
                    status=status,
                    started_at=cur.started_at,
                    finished_at=new_finished,
                    exit_code=new_exit,
                    log_tail=new_log,
                    store_path=new_store,
                    error=new_error,
                )

        result: ProjectJob | None = await db.run(_update)
        return result

    async def get(self, owner: str, box: str, name: str, job_id: str) -> ProjectJob | None:
        db = self._db
        if db is None:
            with self._lock:
                job = self._memory.get(job_id)
                if job and job.owner == owner and job.sandbox == box and job.project == name:
                    return job
                return None

        def _fetch() -> ProjectJob | None:
            with db.read() as conn:
                row = conn.execute(
                    db.sql(
                        f"SELECT {_COLS} FROM project_builds "  # noqa: S608
                        "WHERE id = ? AND owner = ? AND sandbox = ? AND project = ?"
                    ),
                    (job_id, owner, box, name),
                ).fetchone()
                return None if row is None else _row_to_job(row)

        result: ProjectJob | None = await db.run(_fetch)
        return result

    async def list_for_project(
        self,
        owner: str,
        box: str,
        name: str,
        *,
        status: JobStatus | None = None,
        limit: int = 50,
    ) -> list[ProjectJob]:
        limit = max(1, min(limit, 200))
        db = self._db
        if db is None:
            with self._lock:
                items = [
                    j
                    for j in self._memory.values()
                    if j.owner == owner
                    and j.sandbox == box
                    and j.project == name
                    and (status is None or j.status is status)
                ]
            items.sort(key=lambda j: j.started_at, reverse=True)
            return items[:limit]

        def _query() -> list[ProjectJob]:
            with db.read() as conn:
                if status is not None:
                    rows = conn.execute(
                        db.sql(
                            f"SELECT {_COLS} FROM project_builds "  # noqa: S608
                            "WHERE owner = ? AND sandbox = ? AND project = ? AND status = ? "
                            "ORDER BY started_at DESC LIMIT ?"
                        ),
                        (owner, box, name, status.value, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        db.sql(
                            f"SELECT {_COLS} FROM project_builds "  # noqa: S608
                            "WHERE owner = ? AND sandbox = ? AND project = ? "
                            "ORDER BY started_at DESC LIMIT ?"
                        ),
                        (owner, box, name, limit),
                    ).fetchall()
                return [_row_to_job(r) for r in rows]

        result: list[ProjectJob] = await db.run(_query)
        return result

    async def running(self, owner: str) -> list[ProjectJob]:
        """The owner's jobs that have not been seen to end."""
        db = self._db
        if db is None:
            with self._lock:
                return [
                    j
                    for j in self._memory.values()
                    if j.owner == owner and j.status in (JobStatus.QUEUED, JobStatus.RUNNING)
                ]

        def _query() -> list[ProjectJob]:
            with db.read() as conn:
                rows = conn.execute(
                    db.sql(
                        f"SELECT {_COLS} FROM project_builds "  # noqa: S608
                        "WHERE owner = ? AND status IN ('queued', 'running')"
                    ),
                    (owner,),
                ).fetchall()
                return [_row_to_job(r) for r in rows]

        found: list[ProjectJob] = await db.run(_query)
        return found

    async def erase_owner(self, owner: str) -> int:
        db = self._db
        if db is None:
            with self._lock:
                stale = [jid for jid, j in self._memory.items() if j.owner == owner]
                for jid in stale:
                    del self._memory[jid]
                return len(stale)

        def _delete() -> int:
            with db.transaction() as conn:
                return int(
                    conn.execute(
                        db.sql("DELETE FROM project_builds WHERE owner = ?"), (owner,)
                    ).rowcount
                )

        return int(await db.run(_delete))

    async def mark_cancelled(self, job_id: str) -> ProjectJob | None:
        return await self.update(
            job_id,
            status=JobStatus.CANCELLED,
            finished_at=time.time(),
        )
