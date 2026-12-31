"""Connection point of ``nixstudio.worker``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from arche.core import Connector, Health, ModuleSpec, SettingsSwitch
from arche.logging.protocols import LoggerProtocol
from nixstudio.worker._meta import NAME, VERSION
from nixstudio.worker.properties import WorkerConfig
from nixstudio.worker.protocols import WorkerProtocol, WorkerSettings
from nixstudio.worker.service import WorkerService
from nixstudio.workspace.properties import WorkspaceConfig


class WorkerApi(Connector):
    spec = ModuleSpec(
        name=NAME,
        version=VERSION,
        provides=(WorkerProtocol,),
        optional=(WorkerSettings, LoggerProtocol),
    )
    sections = ((WorkerConfig, WorkerSettings),)

    def __init__(self, settings: object | None = None, *, sandbox: Any = None) -> None:
        self._explicit = settings is not None
        self._switch = SettingsSwitch(settings)
        self._sandbox = sandbox
        self._logger: LoggerProtocol | None = None
        self._service: WorkerService | None = None

    @property
    def service(self) -> WorkerService:
        if self._service is None:
            service = WorkerService(
                WorkerConfig(self._switch),
                workspace_config=WorkspaceConfig(self._switch),
                sandbox=self._sandbox,
            )
            if self._logger is not None:
                service.attach_logger(self._logger.child("worker"))
            self._service = service
        return self._service

    def connect(self, dependencies: Mapping[type, object]) -> None:
        settings = dependencies.get(WorkerSettings)
        if settings is not None and not self._explicit:
            self._switch.point_to(settings)
        logger = dependencies.get(LoggerProtocol)
        if logger is not None:
            self._logger = cast(LoggerProtocol, logger)
            if self._service is not None:
                self._service.attach_logger(self._logger.child("worker"))

    def provided(self) -> Mapping[type, object]:
        return {WorkerProtocol: self.service}

    def health(self) -> Health:
        service = self.service
        return Health.ok(
            docker=service.sandbox.available(),
            sessions=len(service.shells),
            auth_enabled=bool(service.config.token),
        )

    async def stop(self) -> None:
        if self._service is not None:
            await self._service.shutdown()
