"""Flake projects: list, create, import, inspect, and run a command in their terminal."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import asdict
from typing import Annotated, Any, Literal

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from arche.hosts.fastapi import Provide
from nixstudio.api.deps import RUNS_CODE
from nixstudio.api.limits import rate_limited
from nixstudio.api.workspace_routes import Owner
from nixstudio.project import Action, ProjectProtocol

router = APIRouter(tags=["projects"])
Service = Annotated[ProjectProtocol, Provide(ProjectProtocol)]


class Where(BaseModel):
    sandbox: str = "main"


class NewProject(Where):
    name: str = Field(max_length=40)
    template: str = Field(max_length=40)


class Import(Where):
    name: str = Field(max_length=40)
    url: str = Field(max_length=300)


class Run(Where):
    action: Action
    output: str = Field(default="default", max_length=80)


class TemplateOut(BaseModel):
    id: str
    title: str
    summary: str
    files: list[str]


class OutputOut(BaseModel):
    kind: str
    name: str
    title: str


class InputOut(BaseModel):
    name: str
    source: str
    revision: str
    modified: int


class DetailsOut(BaseModel):
    name: str
    path: str
    description: str
    system: str
    outputs: list[OutputOut]
    inputs: list[InputOut]
    formatter: bool


class StartedOut(BaseModel):
    session: str
    command: str


@router.get("/projects/templates", response_model=list[TemplateOut], summary="Starting points")
async def templates(projects: Service) -> list[dict[str, Any]]:
    return [
        {"id": t.id, "title": t.title, "summary": t.summary, "files": [p for p, _ in t.files]}
        for t in projects.templates()
    ]


@router.get("/projects", response_model=list[str], summary="Projects in a sandbox")
async def list_projects(owner: Owner, projects: Service, sandbox: str = "main") -> list[str]:
    return await projects.names(owner, sandbox)


@router.post(
    "/projects",
    status_code=201,
    response_model=list[str],
    summary="Create a project from a template",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("run")],
)
async def create_project(body: NewProject, owner: Owner, projects: Service) -> list[str]:
    await projects.create(owner, body.sandbox, body.name, body.template)
    return await projects.names(owner, body.sandbox)


@router.post(
    "/projects/import",
    status_code=202,
    response_model=StartedOut,
    summary="Clone a Git repository in a terminal",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("run")],
)
async def import_project(body: Import, owner: Owner, projects: Service) -> dict[str, str]:
    return asdict(await projects.clone(owner, body.sandbox, body.name, body.url))


@router.post(
    "/projects/{name}/inspect",
    response_model=DetailsOut,
    summary="Outputs and locked inputs of a flake",
    openapi_extra=RUNS_CODE,  # evaluates Nix code
    dependencies=[rate_limited("run")],
)
async def inspect_project(
    name: str, body: Where, owner: Owner, projects: Service
) -> dict[str, Any]:
    return asdict(await projects.inspect(owner, body.sandbox, name))


@router.post(
    "/projects/{name}/run",
    status_code=202,
    response_model=StartedOut,
    summary="Type a Nix command into the project's terminal",
    openapi_extra=RUNS_CODE,
    dependencies=[rate_limited("run")],
)
async def run_project(name: str, body: Run, owner: Owner, projects: Service) -> dict[str, str]:
    started = await projects.run(owner, body.sandbox, name, body.action, body.output)
    return asdict(started)


class Rename(Where):
    to: str = Field(max_length=40)


class Search(Where):
    kind: Literal["packages", "options"] = "packages"
    term: str = Field(min_length=2, max_length=80)


class MatchOut(BaseModel):
    name: str
    version: str
    description: str


class ProblemOut(BaseModel):
    file: str
    line: int
    column: int
    message: str


@router.delete(
    "/projects/{name}",
    status_code=204,
    summary="Delete a project and its files",
    openapi_extra=RUNS_CODE,
)
async def delete_project(name: str, owner: Owner, projects: Service, sandbox: str = "main") -> None:
    await projects.delete(owner, sandbox, name)


@router.post(
    "/projects/{name}/rename",
    status_code=204,
    summary="Rename a project",
    openapi_extra=RUNS_CODE,
)
async def rename_project(name: str, body: Rename, owner: Owner, projects: Service) -> None:
    await projects.rename(owner, body.sandbox, name, body.to)


@router.post(
    "/projects/{name}/problems",
    response_model=list[ProblemOut],
    summary="Syntax errors and undefined names",
    openapi_extra=RUNS_CODE,
)
async def project_problems(
    name: str, body: Where, owner: Owner, projects: Service
) -> list[dict[str, Any]]:
    return [asdict(p) for p in await projects.problems(owner, body.sandbox, name)]


@router.post(
    "/projects/{name}/search",
    response_model=list[MatchOut],
    summary="Packages or NixOS options of the project's nixpkgs",
    openapi_extra=RUNS_CODE,  # evaluates Nix code
    dependencies=[rate_limited("run")],
)
async def search_project(
    name: str, body: Search, owner: Owner, projects: Service
) -> list[dict[str, Any]]:
    found = await projects.search(owner, body.sandbox, name, body.kind, body.term)
    return [asdict(m) for m in found]


@router.get(
    "/projects/{name}/download",
    response_class=StreamingResponse,
    summary="The source, or the last build's result",
    dependencies=[rate_limited("run")],
)
async def download_project(
    name: str,
    owner: Owner,
    projects: Service,
    what: Literal["source", "result"] = "source",
    sandbox: str = "main",
) -> StreamingResponse:
    filename, stream = await projects.download(owner, sandbox, name, what)
    first = await anext(stream, b"")  # a refusal is answered before the response starts

    async def body() -> AsyncIterator[bytes]:
        try:
            yield first
            async for chunk in stream:
                yield chunk
        finally:  # a client that went away must not keep the sandbox busy
            await stream.aclose()

    return StreamingResponse(
        body(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
