"""The connector of nixstudio.project: what it provides, needs and reports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from arche.core import Connector, Health, ModuleSpec, SettingsSwitch
from nixstudio.project._meta import NAME, VERSION
from nixstudio.project.properties import ProjectConfig
from nixstudio.project.protocols import ProjectProtocol, ProjectSettings
from nixstudio.project.service import ProjectService
from nixstudio.workspace.protocols import WorkspaceProtocol


class ProjectApi(Connector):
    spec = ModuleSpec(
        name=NAME,
        version=VERSION,
        provides=(ProjectProtocol,),
        optional=(ProjectSettings, WorkspaceProtocol),
        deferred=(WorkspaceProtocol,),  # used when a request arrives
    )
    sections = ((ProjectConfig, ProjectSettings),)

    def __init__(self, settings: object | None = None) -> None:
        self._explicit = settings is not None
        self._switch = SettingsSwitch(settings)
        self._service = ProjectService(ProjectConfig(self._switch))
        self._connected = False

    def connect(self, dependencies: Mapping[type, object]) -> None:
        settings = dependencies.get(ProjectSettings)
        if settings is not None and not self._explicit:
            self._switch.point_to(settings)
        workspaces = dependencies.get(WorkspaceProtocol)
        if workspaces is not None:
            self._service.use_workspaces(cast(WorkspaceProtocol, workspaces))
            self._connected = True

    def provided(self) -> Mapping[type, object]:
        return {ProjectProtocol: self._service}

    def health(self) -> Health:
        return Health.ok(templates=len(self._service.templates()), workspaces=self._connected)
