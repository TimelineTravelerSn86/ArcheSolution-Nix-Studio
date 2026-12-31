"""The connector of nixstudio.project: what it provides, needs and reports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from arche.core import Connector, Health, ModuleSpec, SettingsSwitch
from arche.ext.database import DatabaseProtocol
from arche.logging.protocols import LoggerProtocol
from arche.telemetry import TelemetryProtocol
from nixstudio.project._meta import NAME, VERSION
from nixstudio.project.migrations import MIGRATIONS, MODULE
from nixstudio.project.properties import ProjectConfig
from nixstudio.project.protocols import ProjectProtocol, ProjectSettings
from nixstudio.project.service import ProjectService
from nixstudio.workspace.protocols import WorkspaceProtocol


class ProjectApi(Connector):
    spec = ModuleSpec(
        name=NAME,
        version=VERSION,
        provides=(ProjectProtocol,),
        optional=(
            ProjectSettings,
            WorkspaceProtocol,
            DatabaseProtocol,
            LoggerProtocol,
            TelemetryProtocol,
        ),
        deferred=(WorkspaceProtocol,),  # used when a request arrives
    )
    sections = ((ProjectConfig, ProjectSettings),)

    def __init__(self, settings: object | None = None) -> None:
        self._explicit = settings is not None
        self._switch = SettingsSwitch(settings)
        self._service = ProjectService(ProjectConfig(self._switch))
        self._connected = False
        self._database: DatabaseProtocol | None = None

    def connect(self, dependencies: Mapping[type, object]) -> None:
        settings = dependencies.get(ProjectSettings)
        if settings is not None and not self._explicit:
            self._switch.point_to(settings)
        workspaces = dependencies.get(WorkspaceProtocol)
        if workspaces is not None:
            self._service.use_workspaces(cast(WorkspaceProtocol, workspaces))
            self._connected = True
        database = dependencies.get(DatabaseProtocol)
        if database is not None and database is not self._database:
            self._database = cast(DatabaseProtocol, database)
            self._database.register_migrations(MODULE, MIGRATIONS)
            self._service.use_database(self._database)
        logger = dependencies.get(LoggerProtocol)
        if logger is not None:
            self._service.attach_logger(cast(LoggerProtocol, logger).child("project"))
        telemetry = dependencies.get(TelemetryProtocol)
        if telemetry is not None:
            self._service.use_telemetry(cast(TelemetryProtocol, telemetry))

    def provided(self) -> Mapping[type, object]:
        return {ProjectProtocol: self._service}

    def health(self) -> Health:
        return Health.ok(
            templates=len(self._service.templates()),
            workspaces=self._connected,
            job_store="database" if self._database is not None else "memory",
        )
