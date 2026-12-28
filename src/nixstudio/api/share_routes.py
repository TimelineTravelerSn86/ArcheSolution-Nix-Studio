"""Share links. Every route needs a signed-in account, the reading ones too."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter
from pydantic import BaseModel

from arche.hosts.fastapi import Provide
from nixstudio.api.deps import Owner
from nixstudio.api.limits import rate_limited
from nixstudio.share import ShareProtocol

router = APIRouter(tags=["share"])
Service = Annotated[ShareProtocol, Provide(ShareProtocol)]


class LinkOut(BaseModel):
    token: str


class SharedCellOut(BaseModel):
    kind: str
    source: str
    mode: str
    json_output: bool


class SharedOut(BaseModel):
    title: str
    cells: list[SharedCellOut]


class CopyOut(BaseModel):
    notebook_id: str


@router.post(
    "/notebooks/{notebook_id}/share",
    status_code=201,
    response_model=LinkOut,
    summary="Make a link to a notebook (replaces the earlier one)",
)
async def create_link(notebook_id: str, owner: Owner, shares: Service) -> dict[str, str]:
    return {"token": await shares.create(owner, notebook_id)}


@router.delete("/notebooks/{notebook_id}/share", status_code=204, summary="Turn the link off")
async def revoke_link(notebook_id: str, owner: Owner, shares: Service) -> None:
    await shares.revoke(owner, notebook_id)


@router.get("/shared/{token}", response_model=SharedOut, summary="Read a shared notebook")
async def read_shared(token: str, shares: Service) -> dict[str, Any]:
    return asdict(await shares.view(token))


@router.post(
    "/shared/{token}/copy",
    status_code=201,
    response_model=CopyOut,
    summary="Copy a shared notebook into your own",
    dependencies=[rate_limited("run")],
)
async def copy_shared(token: str, owner: Owner, shares: Service) -> dict[str, str]:
    return {"notebook_id": await shares.copy(token, owner)}
