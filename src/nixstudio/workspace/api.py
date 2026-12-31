"""Connection point of ``nixstudio.workspace``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from arche.core import Connector, Health, ModuleSpec, SettingsSwitch
from arche.ext.redis.protocols import RedisProtocol
from arche.logging.protocols import LoggerProtocol
from arche.telemetry import TelemetryProtocol
from nixstudio.workspace._meta import NAME, VERSION
from nixstudio.workspace.adapters.redis_store import RedisCoordinationStore
from nixstudio.workspace.adapters.worker import RemoteWorkerSandbox
from nixstudio.workspace.docker import DockerSandbox
from nixstudio.workspace.properties import WorkspaceConfig
from nixstudio.workspace.protocols import WorkspaceProtocol, WorkspaceSettings
from nixstudio.workspace.service import WorkspaceService


class WorkspaceApi(Connector):
    spec = ModuleSpec(
        name=NAME,
        version=VERSION,
        provides=(WorkspaceProtocol,),
        optional=(WorkspaceSettings, LoggerProtocol, TelemetryProtocol, RedisProtocol),
    )
    sections = ((WorkspaceConfig, WorkspaceSettings),)

    def __init__(self, settings: object | None = None, *, sandbox: Any = None) -> None:
        self._explicit = settings is not None
        self._switch = SettingsSwitch(settings)
        self._sandbox = sandbox
        self._logger: LoggerProtocol | None = None
        self._telemetry: TelemetryProtocol | None = None
        self._redis: RedisProtocol | None = None
        self._service: WorkspaceService | None = None

    @property
    def service(self) -> WorkspaceService:
        if self._service is None:
            config = WorkspaceConfig(self._switch)
            sandbox = self._sandbox
            if sandbox is None:
                sandbox = (
                    RemoteWorkerSandbox(config)
                    if config.mode == "worker"
                    else DockerSandbox(config)
                )
            service = WorkspaceService(config, sandbox)
            if self._logger is not None:
                service.attach_logger(self._logger.child("workspace"))
            if self._telemetry is not None:
                service.use_telemetry(self._telemetry)
            if self._redis is not None:
                coord = RedisCoordinationStore(self._redis)
                if self._logger is not None:
                    coord.attach_logger(self._logger.child("workspace.coord"))
                service.use_coordinator(coord)
            self._service = service
        return self._service

    def provided(self) -> Mapping[type, object]:
        return {WorkspaceProtocol: self.service}

    def connect(self, dependencies: Mapping[type, object]) -> None:
        settings = dependencies.get(WorkspaceSettings)
        if settings is not None and not self._explicit:
            self._switch.point_to(settings)
        logger = dependencies.get(LoggerProtocol)
        if logger is not None:
            self._logger = cast(LoggerProtocol, logger)
            if self._service is not None:
                self._service.attach_logger(self._logger.child("workspace"))
        telemetry = dependencies.get(TelemetryProtocol)
        if telemetry is not None:
            self._telemetry = cast(TelemetryProtocol, telemetry)
            if self._service is not None:
                self._service.use_telemetry(self._telemetry)
        redis = dependencies.get(RedisProtocol)
        if redis is not None:
            self._redis = cast(RedisProtocol, redis)
            if self._service is not None:
                coord = RedisCoordinationStore(self._redis)
                if self._logger is not None:
                    coord.attach_logger(self._logger.child("workspace.coord"))
                self._service.use_coordinator(coord)

    def health(self) -> Health:
        service = self.service
        return Health.ok(
            mode=service.config.mode,
            docker=service.sandbox.available(),
            sessions=len(service.shells),
            running=len(service.running),
            coordinated="redis" if self._redis is not None else "memory",
        )

    async def start(self) -> None:
        self.service.watch_disk()

    async def stop(self) -> None:
        if self._service is not None:
            await self._service.shutdown()
