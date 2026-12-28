"""The connector of nixstudio.share: what it provides, needs and reports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from arche.core import Connector, Health, ModuleSpec, SettingsSwitch
from arche.ext.database import DatabaseProtocol
from nixstudio.notebooks.protocols import NotebooksProtocol
from nixstudio.share._meta import NAME, VERSION
from nixstudio.share.migrations import MIGRATIONS, MODULE
from nixstudio.share.properties import ShareConfig
from nixstudio.share.protocols import ShareProtocol, ShareSettings
from nixstudio.share.service import ShareService


class ShareApi(Connector):
    spec = ModuleSpec(
        name=NAME,
        version=VERSION,
        provides=(ShareProtocol,),
        requires=(DatabaseProtocol,),
        optional=(ShareSettings, NotebooksProtocol),
        deferred=(NotebooksProtocol,),  # used when a request arrives
    )
    sections = ((ShareConfig, ShareSettings),)

    def __init__(self, settings: object | None = None) -> None:
        self._explicit = settings is not None
        self._switch = SettingsSwitch(settings)
        self._service = ShareService(ShareConfig(self._switch))

    def connect(self, dependencies: Mapping[type, object]) -> None:
        settings = dependencies.get(ShareSettings)
        if settings is not None and not self._explicit:
            self._switch.point_to(settings)
        database = dependencies.get(DatabaseProtocol)
        if database is not None and database is not self._service.database:
            self._service.database = cast(DatabaseProtocol, database)
            self._service.database.register_migrations(MODULE, MIGRATIONS)
        notebooks = dependencies.get(NotebooksProtocol)
        if notebooks is not None:
            self._service.notebooks = cast(NotebooksProtocol, notebooks)

    def provided(self) -> Mapping[type, object]:
        return {ShareProtocol: self._service}

    def health(self) -> Health:
        return Health.ok(connected=self._service.notebooks is not None)
